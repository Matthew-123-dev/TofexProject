import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app import seed
from app.api import webhook_whatsapp
from app.config import settings
from app.models import (
    DeliveryArea,
    FulfillmentStage,
    MenuItem,
    Order,
    OrderItem,
    OrderStatus,
    PaymentBatch,
    ReceiptImage,
    User,
)
from app.schemas import IncomingMessage
from app.services import order_parser, order_service, state_machine, whatsapp


def _capture_whatsapp(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    async def _send_text(to: str, text: str, *args, **kwargs) -> bool:
        sent.append({"kind": "text", "to": to, "text": text})
        return True

    async def _send_buttons(to: str, body: str, buttons: list[tuple[str, str]], *args, **kwargs) -> bool:
        sent.append({"kind": "buttons", "to": to, "text": body, "buttons": list(buttons)})
        return True

    async def _send_list(to: str, body: str, button_label: str, section_title: str, rows: list[dict], *args, **kwargs) -> bool:
        sent.append({"kind": "list", "to": to, "text": body, "rows": list(rows)})
        return True

    monkeypatch.setattr(whatsapp, "send_text", _send_text)
    monkeypatch.setattr(whatsapp, "send_buttons", _send_buttons)
    monkeypatch.setattr(whatsapp, "send_list", _send_list)
    return sent


async def _seed_menu_and_area(db) -> tuple[dict[str, MenuItem], DeliveryArea]:
    existing = (await db.execute(select(MenuItem))).scalars().all()
    if not existing:
        for name, description, price, category, stock, threshold in seed.MENU:
            db.add(
                MenuItem(
                    name=name,
                    description=description or None,
                    price=Decimal(price),
                    category=category,
                    is_available=True,
                    stock_quantity=stock,
                    low_stock_threshold=threshold,
                )
            )
        await db.flush()
    items = {m.name: m for m in (await db.execute(select(MenuItem))).scalars().all()}
    area = (await db.execute(select(DeliveryArea).where(DeliveryArea.name == "Akute"))).scalar_one_or_none()
    if area is None:
        area = DeliveryArea(name="Akute", fee=Decimal("500.00"), expected_minutes=30, is_active=True, sort_order=1)
        db.add(area)
        await db.flush()
    await db.commit()
    return items, area


@pytest.mark.asyncio
async def test_evolution_webhook_secret_enforcement(client, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_provider", "evolution")
    monkeypatch.setattr(settings, "dry_run", False)
    monkeypatch.setattr(settings, "evolution_webhook_secret", "evo-hook-123")
    monkeypatch.setattr(webhook_whatsapp, "process_payload", AsyncMock())

    payload = {"event": "messages.upsert", "data": {"key": {"id": "k1", "remoteJid": "2348011112222@s.whatsapp.net"}, "message": {"conversation": "hi"}}}

    assert (await client.post("/webhook/whatsapp", json=payload)).status_code == 403
    assert (await client.post("/webhook/whatsapp", json=payload, headers={"x-webhook-secret": "wrong"})).status_code == 403
    assert (await client.post("/webhook/whatsapp", json=payload, headers={"x-webhook-secret": "evo-hook-123"})).status_code == 200
    assert (await client.post("/webhook/whatsapp", json=payload, headers={"apikey": "evo-hook-123"})).status_code == 200
    assert (await client.post("/webhook/whatsapp?secret=evo-hook-123", json=payload)).status_code == 200

    # Empty secret keeps backwards compatibility for existing deployments
    monkeypatch.setattr(settings, "evolution_webhook_secret", "")
    assert (await client.post("/webhook/whatsapp", json=payload)).status_code == 200


@pytest.mark.asyncio
async def test_store_hours_and_manual_kitchen_toggle(db, client, monkeypatch):
    sent = _capture_whatsapp(monkeypatch)
    items, _area = await _seed_menu_and_area(db)
    monkeypatch.setattr(settings, "store_hours_enabled", True)
    monkeypatch.setattr(settings, "store_open_hour", 7)
    monkeypatch.setattr(settings, "store_close_hour", 21)

    # WAT = UTC+1
    assert (await order_service.check_store_open(db, datetime(2026, 12, 21, 5, 59, tzinfo=timezone.utc)))[0] is False  # 6:59 AM
    assert (await order_service.check_store_open(db, datetime(2026, 12, 21, 6, 0, tzinfo=timezone.utc)))[0] is True    # 7:00 AM
    assert (await order_service.check_store_open(db, datetime(2026, 12, 21, 19, 59, tzinfo=timezone.utc)))[0] is True  # 8:59 PM
    assert (await order_service.check_store_open(db, datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)))[0] is False # 9:00 PM

    # Staff pauses kitchen manually via API
    await client.post(
        "/login",
        data={"username": settings.staff_username, "password": settings.staff_password},
        follow_redirects=False,
    )
    resp = await client.patch(
        "/api/staff/store-status",
        json={"manual_closed": True, "closed_note": "Restocking the grill right now!"},
    )
    assert resp.status_code == 200
    assert resp.json()["is_open"] is False
    assert resp.json()["manual_closed"] is True

    phone = "2348011112001"
    await state_machine.handle_incoming(db, IncomingMessage(id="cl-1", sender=phone, type="text", text="hi"))
    assert "currently closed" in sent[-1]["text"].lower()
    assert "restocking the grill" in sent[-1]["text"].lower()

    # HELP escalation still works while kitchen is closed
    await state_machine.handle_incoming(db, IncomingMessage(id="cl-help", sender=phone, type="text", text="help"))
    await db.commit()
    u = (await db.execute(select(User).where(User.phone_number == phone))).scalar_one()
    assert state_machine.is_bot_paused(u) is True

    # Already-confirmed AWAITING_PAYMENT order still accepts receipt upload while closed
    phone2 = "2348011112002"
    u2 = User(phone_number=phone2, name="Active Buyer")
    db.add(u2)
    await db.flush()
    cart2 = await order_service.get_or_create_cart(db, u2.id)
    await order_service.add_to_cart(db, u2.id, items["Coke"].id, 1, cart_id=cart2.id)
    batch = await order_service.create_orders_from_carts(db, u2, [cart2.id])
    assert batch is not None
    batch.fulfillment.stage = FulfillmentStage.AWAITING_PAYMENT
    await db.commit()

    monkeypatch.setattr(whatsapp, "download_media", AsyncMock(return_value=(b"\x89PNGfake", "image/png")))
    await state_machine.handle_incoming(
        db, IncomingMessage(id="cl-rcpt", sender=phone2, type="image", media_id="img-while-closed")
    )
    await db.commit()
    await db.refresh(batch.fulfillment)
    assert batch.fulfillment.stage == FulfillmentStage.AWAITING_APPROVAL


@pytest.mark.asyncio
async def test_pdf_receipt_end_to_end_and_unsupported_media_reply(db, client, monkeypatch):
    sent = _capture_whatsapp(monkeypatch)
    items, _area = await _seed_menu_and_area(db)
    monkeypatch.setattr(settings, "dry_run", False)
    monkeypatch.setattr(settings, "whatsapp_provider", "evolution")

    # 1. Voice note during browsing gets a warm reply instead of silence
    phone = "2348011112003"
    voice_msgs = whatsapp.parse_incoming({
        "event": "messages.upsert",
        "data": {
            "key": {"id": "vn-1", "remoteJid": f"{phone}@s.whatsapp.net", "fromMe": False},
            "message": {"audioMessage": {"ptt": True}},
        },
    })
    assert len(voice_msgs) == 1 and voice_msgs[0].type == "unsupported_media"
    await state_machine.handle_incoming(db, voice_msgs[0])
    assert "voice note" in sent[-1]["text"].lower()

    # 2. PDF receipt uploaded via Evolution documentMessage transitions order & previews in dashboard
    u = (await db.execute(select(User).where(User.phone_number == phone))).scalar_one()
    cart = await order_service.get_or_create_cart(db, u.id)
    await order_service.add_to_cart(db, u.id, items["Jollof rice"].id, 2, cart_id=cart.id)
    batch = await order_service.create_orders_from_carts(db, u, [cart.id])
    assert batch is not None
    batch.fulfillment.stage = FulfillmentStage.AWAITING_PAYMENT
    await db.commit()

    # Voice note during AWAITING_PAYMENT asks for screenshot or PDF
    vn2 = whatsapp.parse_incoming({
        "event": "messages.upsert",
        "data": {
            "key": {"id": "vn-2", "remoteJid": f"{phone}@s.whatsapp.net", "fromMe": False},
            "message": {"audioMessage": {"ptt": True}},
        },
    })[0]
    await state_machine.handle_incoming(db, vn2)
    assert "pdf" in sent[-1]["text"].lower()

    pdf_bytes = b"%PDF-1.4\n%test receipt\n%%EOF"
    pdf_b64 = base64.b64encode(pdf_bytes).decode()
    pdf_msgs = whatsapp.parse_incoming({
        "event": "messages.upsert",
        "data": {
            "key": {"id": "pdf-rcpt-1", "remoteJid": f"{phone}@s.whatsapp.net", "fromMe": False},
            "message": {
                "documentMessage": {
                    "mimetype": "application/pdf",
                    "fileName": "opay-receipt.pdf",
                    "base64": pdf_b64,
                }
            },
        },
    })
    assert len(pdf_msgs) == 1 and pdf_msgs[0].type == "document"
    await state_machine.handle_incoming(db, pdf_msgs[0])
    await db.commit()

    await db.refresh(batch.fulfillment)
    assert batch.fulfillment.stage == FulfillmentStage.AWAITING_APPROVAL
    stored = (
        await db.execute(select(ReceiptImage).where(ReceiptImage.payment_batch_id == batch.id))
    ).scalar_one()
    assert stored.mime_type == "application/pdf"
    assert stored.content == pdf_bytes

    await client.post(
        "/login",
        data={"username": settings.staff_username, "password": settings.staff_password},
        follow_redirects=False,
    )
    dl = await client.get(f"/api/staff/orders/{batch.id}/receipt")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/pdf"
    assert "inline" in dl.headers.get("content-disposition", "")
    assert dl.content == pdf_bytes


@pytest.mark.asyncio
async def test_get_last_order_ignores_cancelled_drafts(db, monkeypatch):
    sent = _capture_whatsapp(monkeypatch)
    items, _area = await _seed_menu_and_area(db)
    phone = "2348011112004"
    u = User(phone_number=phone, name="First Timer")
    db.add(u)
    await db.flush()

    cancelled_batch = PaymentBatch(
        user_id=u.id, delivery_fee=Decimal("0"), packaging_fee=Decimal("200"), total_amount=Decimal("600"), status=OrderStatus.CANCELLED
    )
    db.add(cancelled_batch)
    await db.flush()
    cancelled_order = Order(
        user_id=u.id,
        payment_batch_id=cancelled_batch.id,
        subtotal=Decimal("400"),
        delivery_fee=Decimal("0"),
        packaging_fee=Decimal("200"),
        total_amount=Decimal("600"),
        status=OrderStatus.CANCELLED,
    )
    db.add(cancelled_order)
    await db.flush()
    jollof = items["Jollof rice"]
    db.add(OrderItem(order_id=cancelled_order.id, item_id=jollof.id, item_name=jollof.name, unit_price=jollof.price, quantity=1, subtotal=jollof.price))
    await db.commit()

    assert await order_service.get_last_order(db, u.id) is None
    await state_machine.handle_incoming(db, IncomingMessage(id="lo-1", sender=phone, type="text", text="hi"))
    row_ids = [r["id"] for r in sent[-1]["rows"]]
    assert "repeat:last" not in row_ids
    assert len(row_ids) == 5

    # Once a PAID order exists, user gets 6 options starting with repeat:last
    paid_batch = PaymentBatch(
        user_id=u.id, delivery_fee=Decimal("0"), packaging_fee=Decimal("200"), total_amount=Decimal("600"), status=OrderStatus.PAID
    )
    db.add(paid_batch)
    await db.flush()
    paid_order = Order(
        user_id=u.id,
        payment_batch_id=paid_batch.id,
        subtotal=Decimal("400"),
        delivery_fee=Decimal("0"),
        packaging_fee=Decimal("200"),
        total_amount=Decimal("600"),
        status=OrderStatus.PAID,
    )
    db.add(paid_order)
    await db.flush()
    db.add(OrderItem(order_id=paid_order.id, item_id=jollof.id, item_name=jollof.name, unit_price=jollof.price, quantity=1, subtotal=jollof.price))
    await db.commit()

    assert (await order_service.get_last_order(db, u.id)).id == paid_order.id
    await state_machine.handle_incoming(db, IncomingMessage(id="lo-2", sender=phone, type="text", text="hi"))
    row_ids2 = [r["id"] for r in sent[-1]["rows"]]
    assert row_ids2[0] == "repeat:last"
    assert len(row_ids2) == 6


@pytest.mark.asyncio
async def test_takeaway_packs_in_typed_orders(db):
    _items, _area = await _seed_menu_and_area(db)
    catalog = list((await db.execute(select(MenuItem))).scalars().all())

    d1 = order_parser.parse_typed_order("2 jollof rice, 1 chicken 3000, takeaway pack", catalog)
    assert d1.unmatched == [] and d1.is_high_confidence is True
    assert [(m.name, m.quantity) for m in d1.matched] == [("Jollof rice", 2), ("Chicken (2)", 1)]

    d2 = order_parser.parse_typed_order("2 jollof rice in a big takeaway pack, 1 coke", catalog)
    assert d2.unmatched == [] and d2.is_high_confidence is True
    assert [(m.name, m.quantity) for m in d2.matched] == [("Jollof rice", 2), ("Coke", 1)]

    d3 = order_parser.parse_typed_order("2 jollof, 1 beef, big pack 300", catalog)
    assert d3.unmatched == [] and d3.is_high_confidence is True
    assert [(m.name, m.quantity) for m in d3.matched] == [("Jollof rice", 2), ("Beef", 1)]

    d4 = order_parser.parse_typed_order("1 pack of jollof rice", catalog)
    assert d4.unmatched == [] and d4.is_high_confidence is True
    assert [(m.name, m.quantity) for m in d4.matched] == [("Jollof rice", 1)]


@pytest.mark.asyncio
async def test_launch_promo_first_order_free_delivery(db, client, monkeypatch):
    sent = _capture_whatsapp(monkeypatch)
    items, akute = await _seed_menu_and_area(db)
    monkeypatch.setattr(settings, "promo_enabled", True)
    monkeypatch.setattr(settings, "promo_min_subtotal", Decimal("1000.00"))
    monkeypatch.setattr(settings, "promo_end_date", "")

    # 1. Below N1,000 minimum -> pays normal N500 delivery fee
    phone_low = "2348011112005"
    await state_machine.handle_incoming(db, IncomingMessage(id="p1", sender=phone_low, type="interactive", reply_id=f"add:{items['Coke'].id}"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p2", sender=phone_low, type="interactive", reply_id="checkout"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p3", sender=phone_low, type="interactive", reply_id="fulfillment:delivery"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p4", sender=phone_low, type="interactive", reply_id=f"area:{akute.id}"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p5", sender=phone_low, type="text", text="10 Unity Street, Akute"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p6", sender=phone_low, type="interactive", reply_id="address:confirm"))
    await db.commit()
    u_low = (await db.execute(select(User).where(User.phone_number == phone_low))).scalar_one()
    b_low = (await db.execute(select(PaymentBatch).where(PaymentBatch.user_id == u_low.id))).scalar_one()
    assert b_low.delivery_fee == Decimal("500.00")
    assert b_low.delivery_discount == Decimal("0.00")
    assert b_low.promo_label is None
    assert b_low.total_amount == Decimal("1000.00")

    # 2. Eligible 1st order (>= N1,000): 3x Jollof (1200) + Big pack (300) + FREE delivery (discount 500) = 1500
    phone = "2348011112006"
    await state_machine.handle_incoming(db, IncomingMessage(id="p10", sender=phone, type="text", text="hi"))
    assert "free 1st delivery" in sent[-1]["text"].lower()
    await state_machine.handle_incoming(db, IncomingMessage(id="p11", sender=phone, type="interactive", reply_id=f"add:{items['Jollof rice'].id}"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p12", sender=phone, type="interactive", reply_id=f"qtyset:{items['Jollof rice'].id}:3"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p13", sender=phone, type="interactive", reply_id="checkout"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p14", sender=phone, type="interactive", reply_id="fulfillment:delivery"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p15", sender=phone, type="interactive", reply_id=f"area:{akute.id}"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p16", sender=phone, type="text", text="14 Balogun Street, Akute"))
    assert "FREE" in "\n".join(m["text"] for m in sent[-2:])

    # Cancel unpaid promo order (even after confirming to AWAITING_PAYMENT) -> does NOT burn redemption
    await state_machine.handle_incoming(db, IncomingMessage(id="p16b", sender=phone, type="interactive", reply_id="address:confirm"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p17", sender=phone, type="interactive", reply_id="cancel"))
    await db.commit()

    # Reorder -> saved address fast-forwards to summary AND STILL gets free delivery!
    await state_machine.handle_incoming(db, IncomingMessage(id="p21", sender=phone, type="interactive", reply_id=f"add:{items['Jollof rice'].id}"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p22", sender=phone, type="interactive", reply_id=f"qtyset:{items['Jollof rice'].id}:3"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p23", sender=phone, type="interactive", reply_id="checkout"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p24", sender=phone, type="interactive", reply_id="address:confirm"))
    await db.commit()
    u = (await db.execute(select(User).where(User.phone_number == phone))).scalar_one()
    batches = (await db.execute(select(PaymentBatch).where(PaymentBatch.user_id == u.id).order_by(PaymentBatch.id.desc()))).scalars().all()
    first_promo_batch = batches[0]
    assert first_promo_batch.delivery_fee == Decimal("0.00")
    assert first_promo_batch.delivery_discount == Decimal("500.00")
    assert first_promo_batch.packaging_fee == Decimal("300.00")
    assert first_promo_batch.total_amount == Decimal("1500.00")
    assert first_promo_batch.promo_label is not None

    # Mark first promo order PAID -> 2nd order must pay full N500 delivery fee
    first_promo_batch.status = OrderStatus.PAID
    first_promo_batch.fulfillment = (await order_service.get_batch(db, first_promo_batch.id)).fulfillment
    first_promo_batch.fulfillment.stage = FulfillmentStage.DELIVERED
    for o in (await order_service.get_batch(db, first_promo_batch.id)).orders:
        o.status = OrderStatus.PAID
    await db.commit()

    await state_machine.handle_incoming(db, IncomingMessage(id="p31", sender=phone, type="interactive", reply_id=f"add:{items['Jollof rice'].id}"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p32", sender=phone, type="interactive", reply_id=f"qtyset:{items['Jollof rice'].id}:3"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p33", sender=phone, type="interactive", reply_id="checkout"))
    await state_machine.handle_incoming(db, IncomingMessage(id="p34", sender=phone, type="interactive", reply_id="address:confirm"))
    await db.commit()
    second_batch = (
        await db.execute(select(PaymentBatch).where(PaymentBatch.user_id == u.id).order_by(PaymentBatch.id.desc()).limit(1))
    ).scalar_one()
    assert second_batch.delivery_fee == Decimal("500.00")
    assert second_batch.delivery_discount == Decimal("0.00")
    assert second_batch.promo_label is None
    assert second_batch.total_amount == Decimal("2000.00")

    # Dashboard store-status reports 1 redemption and can pause promo
    await client.post(
        "/login",
        data={"username": settings.staff_username, "password": settings.staff_password},
        follow_redirects=False,
    )
    status_res = await client.get("/api/staff/store-status")
    assert status_res.status_code == 200
    assert status_res.json()["promo_redemptions"] == 1

    # Custom "Other" area stays AWAITING_FEE_QUOTE even for eligible first-time user
    phone_other = "2348011112007"
    await state_machine.handle_incoming(db, IncomingMessage(id="po1", sender=phone_other, type="interactive", reply_id=f"add:{items['Jollof rice'].id}"))
    await state_machine.handle_incoming(db, IncomingMessage(id="po2", sender=phone_other, type="interactive", reply_id=f"qtyset:{items['Jollof rice'].id}:3"))
    await state_machine.handle_incoming(db, IncomingMessage(id="po3", sender=phone_other, type="interactive", reply_id="checkout"))
    await state_machine.handle_incoming(db, IncomingMessage(id="po4", sender=phone_other, type="interactive", reply_id="area:other"))
    await state_machine.handle_incoming(db, IncomingMessage(id="po5", sender=phone_other, type="text", text="Magboro"))
    await state_machine.handle_incoming(db, IncomingMessage(id="po6", sender=phone_other, type="text", text="12 Custom Street, Magboro"))
    await state_machine.handle_incoming(db, IncomingMessage(id="po7", sender=phone_other, type="interactive", reply_id="address:confirm"))
    await db.commit()
    u_other = (await db.execute(select(User).where(User.phone_number == phone_other))).scalar_one()
    b_other = await order_service.get_batch(
        db,
        (await db.execute(select(PaymentBatch.id).where(PaymentBatch.user_id == u_other.id))).scalar_one(),
    )
    assert b_other.fulfillment.stage == FulfillmentStage.AWAITING_FEE_QUOTE
    assert b_other.promo_label is None

    # Disabling promo or expiring promo_ends_at stops eligibility
    off_res = await client.patch("/api/staff/store-status", json={"promo_active": False})
    assert off_res.status_code == 200
    assert (await order_service.is_first_order_free_delivery_eligible(db, u_other.id, Decimal("2000")))[0] is False

    store = await order_service.get_or_create_store_settings(db)
    store.promo_active = True
    store.promo_ends_at = datetime.now(timezone.utc) - timedelta(days=1)
    await db.commit()
    assert (await order_service.is_first_order_free_delivery_eligible(db, u_other.id, Decimal("2000")))[0] is False
