from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select

from app.config import settings
from app.models import FulfillmentStage, MenuItem, Order, OrderItem, OrderStatus, PaymentBatch, User
from app.services import moniebook_service, scheduler


class _FakeResp:
    def __init__(self, status_code: int = 200, data: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text
        self.content = b"{}" if data is not None else text.encode()

    def json(self) -> dict:
        return self._data


def _configure_moniebook(monkeypatch, *, branch_id: str = "", staff_id: str = "", pm_id: str = "") -> None:
    monkeypatch.setattr(settings, "dry_run", False)
    monkeypatch.setattr(settings, "moniebook_api_url", "https://api-moniebook.moniepoint.com")
    monkeypatch.setattr(settings, "moniebook_api_key", "mb-key-123")
    monkeypatch.setattr(settings, "moniebook_api_secret", "mb-secret-xyz")
    monkeypatch.setattr(settings, "moniebook_branch_id", branch_id)
    monkeypatch.setattr(settings, "moniebook_staff_id", staff_id)
    monkeypatch.setattr(settings, "moniebook_payment_method_id", pm_id)
    monkeypatch.setattr(settings, "moniebook_push_sales", True)
    moniebook_service.reset_runtime_cache()


def _patch_moniebook_http(monkeypatch, *, post_fn=None, request_fn=None) -> None:
    orig_post = httpx.AsyncClient.post
    orig_request = httpx.AsyncClient.request

    async def _post(self, url, *args, **kwargs):
        if post_fn is not None and "api-moniebook.moniepoint.com" in str(url):
            return await post_fn(self, url, *args, **kwargs)
        return await orig_post(self, url, *args, **kwargs)

    async def _request(self, method, url, *args, **kwargs):
        if request_fn is not None and "api-moniebook.moniepoint.com" in str(url):
            return await request_fn(self, method, url, *args, **kwargs)
        return await orig_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    monkeypatch.setattr(httpx.AsyncClient, "request", _request)


async def _login(client) -> None:
    r = await client.post(
        "/login",
        data={"username": settings.staff_username, "password": settings.staff_password},
        follow_redirects=False,
    )
    assert r.status_code == 303


@pytest.mark.asyncio
async def test_moniebook_auth_token_caching_and_401_retry(monkeypatch):
    _configure_moniebook(monkeypatch, branch_id="br-akute")
    calls: list[tuple[str, str, str | None]] = []
    items_attempts = {"count": 0}

    async def fake_post(self, url, *, json=None, **kwargs):
        calls.append(("POST", url, None))
        tok = f"tok-{len([c for c in calls if '/api-key/auth' in c[1]])}"
        return _FakeResp(200, {"accessToken": tok, "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        auth = (headers or {}).get("Authorization")
        calls.append((method, url, auth))
        if "/external/branch/list" in url:
            return _FakeResp(200, {"content": [{"id": "br-akute", "name": "Akute"}], "last": True})
        if "/external/items" in url:
            items_attempts["count"] += 1
            if items_attempts["count"] == 1:
                return _FakeResp(401, text="expired")
            return _FakeResp(200, {"content": [], "last": True})
        return _FakeResp(200, {"content": [], "last": True})

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)

    t1 = await moniebook_service.get_access_token()
    t2 = await moniebook_service.get_access_token()
    assert t1 == t2 == "tok-1"

    res = await moniebook_service._request("GET", "/product/api/v1/external/items", params={"branchId": "br-akute"})
    assert res == {"content": [], "last": True}
    auth_calls = [c for c in calls if "/api-key/auth" in c[1]]
    assert len(auth_calls) == 2
    assert calls[-1][2] == "Bearer tok-2"


@pytest.mark.asyncio
async def test_moniebook_branch_auto_discovery_prefers_akute(monkeypatch):
    _configure_moniebook(monkeypatch)

    async def fake_post(self, url, *, json=None, **kwargs):
        return _FakeResp(200, {"accessToken": "tok-1", "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        return _FakeResp(
            200,
            {
                "content": [
                    {"id": "br-ikeja", "name": "Ikeja Branch", "address": "10 Allen Ave"},
                    {"id": "br-akute", "name": "Tofex Grill", "address": "No 8 Ishashi Rd, Akute"},
                ],
                "last": True,
            },
        )

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)

    branch_id = await moniebook_service.resolve_branch_id()
    assert branch_id == "br-akute"


@pytest.mark.asyncio
async def test_moniebook_items_sync_autolinks_updates_and_skips_unlinked(db, monkeypatch):
    _configure_moniebook(monkeypatch, branch_id="br-akute")

    jollof = MenuItem(name="Jollof rice", category="Food", price=Decimal("400.00"), stock_quantity=5, low_stock_threshold=0, is_available=True)
    coke = MenuItem(name="Coke", category="Drinks", price=Decimal("500.00"), stock_quantity=10, low_stock_threshold=0, is_available=True)
    db.add_all([jollof, coke])
    await db.commit()

    async def fake_post(self, url, *, json=None, **kwargs):
        return _FakeResp(200, {"accessToken": "tok-1", "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        if "/external/items" in url:
            return _FakeResp(
                200,
                {
                    "content": [
                        {
                            "id": "mb-item-jollof",
                            "name": "Jollof Rice",
                            "isActive": True,
                            "trackItem": True,
                            "variants": [
                                {
                                    "id": "mb-var-jollof",
                                    "name": "Default",
                                    "availableForSale": True,
                                    "deleted": False,
                                    "sellPrice": 450.00,
                                    "costPrice": 250.00,
                                    "stockDetail": {"currentStock": "22.000", "status": "IN_STOCK"},
                                }
                            ],
                        },
                        {
                            "id": "mb-item-coke",
                            "name": "Coke",
                            "isActive": True,
                            "trackItem": True,
                            "variants": [
                                {
                                    "id": "mb-var-coke",
                                    "name": "Default",
                                    "availableForSale": True,
                                    "deleted": False,
                                    "sellPrice": 500.00,
                                    "costPrice": 350.00,
                                    "stockDetail": {"currentStock": "0.000", "status": "OUT_OF_STOCK"},
                                }
                            ],
                        },
                        {
                            "id": "mb-item-oil",
                            "name": "Cooking Oil 25L",
                            "isActive": True,
                            "trackItem": True,
                            "variants": [
                                {
                                    "id": "mb-var-oil",
                                    "name": "Default",
                                    "availableForSale": True,
                                    "deleted": False,
                                    "sellPrice": 45000.00,
                                    "costPrice": 40000.00,
                                    "stockDetail": {"currentStock": "3.000", "status": "IN_STOCK"},
                                }
                            ],
                        },
                    ],
                    "last": True,
                },
            )
        return _FakeResp(200, {"content": [], "last": True})

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)

    summary = await moniebook_service.sync_items_from_moniebook(db)
    await db.commit()
    assert summary["auto_linked"] == 2
    assert summary["updated"] == 2
    assert summary["unlinked_count"] == 1
    assert summary["unlinked"][0]["name"] == "Cooking Oil 25L"

    # Raw ingredient must NOT be auto-inserted into the WhatsApp menu
    assert await db.scalar(select(func.count()).select_from(MenuItem)) == 2

    await db.refresh(jollof)
    await db.refresh(coke)
    assert jollof.moniebook_item_id == "mb-item-jollof"
    assert jollof.moniebook_variant_id == "mb-var-jollof"
    assert jollof.price == Decimal("450.00")
    assert jollof.moniebook_cost_price == Decimal("250.00")
    assert jollof.stock_quantity == 22
    assert jollof.is_available is True

    assert coke.moniebook_variant_id == "mb-var-coke"
    assert coke.stock_quantity == 0
    assert coke.is_available is False


@pytest.mark.asyncio
async def test_moniebook_fast_stock_sync_updates_linked_items(db, monkeypatch):
    _configure_moniebook(monkeypatch, branch_id="br-akute")

    linked = MenuItem(
        name="Spaghetti",
        category="Food",
        price=Decimal("600.00"),
        stock_quantity=10,
        low_stock_threshold=0,
        is_available=True,
        moniebook_item_id="mb-item-spag",
        moniebook_variant_id="mb-var-spag",
    )
    unlinked = MenuItem(name="Fanta", category="Drinks", price=Decimal("500.00"), stock_quantity=15, is_available=True)
    db.add_all([linked, unlinked])
    await db.commit()

    async def fake_post(self, url, *, json=None, **kwargs):
        return _FakeResp(200, {"accessToken": "tok-1", "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        assert "/external/item-stocks" in url
        return _FakeResp(
            200,
            {
                "content": [
                    {
                        "id": "mb-item-spag",
                        "name": "Spaghetti",
                        "isActive": True,
                        "trackItem": True,
                        "variants": [
                            {
                                "id": "mb-var-spag",
                                "name": "Default",
                                "availableForSale": True,
                                "deleted": False,
                                "stockDetail": {"currentStock": "4.000", "status": "LOW_STOCK"},
                            }
                        ],
                    }
                ],
                "last": True,
            },
        )

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)

    res = await moniebook_service.sync_stock_from_moniebook(db)
    await db.commit()
    assert res["updated"] == 1
    await db.refresh(linked)
    await db.refresh(unlinked)
    assert linked.stock_quantity == 4
    assert linked.is_available is True
    assert unlinked.stock_quantity == 15


@pytest.mark.asyncio
async def test_moniebook_two_way_approve_order_and_idempotency(db, client, user, batch, order, menu_item, monkeypatch):
    _configure_moniebook(monkeypatch, branch_id="br-akute", staff_id="st-01", pm_id="pm-transfer")
    menu_item.moniebook_item_id = "mb-i-1"
    menu_item.moniebook_variant_id = "mb-v-1"
    menu_item.moniebook_cost_price = Decimal("600.00")
    await db.commit()

    posted_sales: list[dict] = []

    async def fake_post(self, url, *, json=None, **kwargs):
        return _FakeResp(200, {"accessToken": "tok-1", "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        if method == "POST" and "/order/api/v1/external/register/sale" in url:
            assert params == {"branchId": "br-akute"}
            posted_sales.append(json)
            return _FakeResp(200, {"id": "mb-sale-999", "orderNumber": json["orderNumber"], "status": "COMPLETED"})
        return _FakeResp(200, {"content": [], "last": True})

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)

    await _login(client)
    resp = await client.post(f"/api/staff/orders/{batch.id}/approve")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "paid"
    assert body["moniebook_sale_id"] == "mb-sale-999"
    assert body["moniebook_sync_error"] is None
    assert len(posted_sales) == 1
    sale = posted_sales[0]
    assert sale["orderNumber"] == f"TOFEX-WA-{batch.id}"
    assert sale["status"] == "COMPLETED"
    assert sale["staffId"] == "st-01"
    assert sale["payments"] == [{"paymentMethodId": "pm-transfer", "amount": sale["total"]}]
    assert sale["items"][0]["variantId"] == "mb-v-1"

    # Calling register_batch_sale again is idempotent (no second POST)
    db.expunge_all()
    reloaded = await db.get(PaymentBatch, batch.id)
    assert reloaded.moniebook_sale_id == "mb-sale-999"
    idem = await moniebook_service.register_batch_sale(db, reloaded)
    assert idem == {"id": "mb-sale-999", "already_synced": True}
    assert len(posted_sales) == 1


@pytest.mark.asyncio
async def test_moniebook_auto_discovers_staff_and_transfer_payment_method(monkeypatch):
    _configure_moniebook(monkeypatch, branch_id="br-akute")

    async def fake_post(self, url, *, json=None, **kwargs):
        return _FakeResp(200, {"accessToken": "tok-1", "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        if "/order/api/v1/external/register/sale" in url:
            return _FakeResp(
                200,
                {
                    "content": [
                        {
                            "branchId": "br-akute",
                            "staffId": "staff-auto-42",
                            "payments": [
                                {"paymentMethodId": "pm-cash", "paymentMethodType": "CASH"},
                                {"paymentMethodId": "pm-transfer-77", "paymentMethodType": "MONIEPOINT_TRANSFER"},
                            ],
                        }
                    ],
                    "last": True,
                },
            )
        return _FakeResp(200, {"content": [], "last": True})

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)

    staff_id, pm_id = await moniebook_service.resolve_sale_defaults("br-akute")
    assert staff_id == "staff-auto-42"
    assert pm_id == "pm-transfer-77"


@pytest.mark.asyncio
async def test_moniebook_resilient_failure_and_manual_retry(db, client, batch, menu_item, monkeypatch):
    _configure_moniebook(monkeypatch, branch_id="br-akute", staff_id="st-01", pm_id="pm-transfer")
    menu_item.moniebook_item_id = "mb-i-1"
    menu_item.moniebook_variant_id = "mb-v-1"
    await db.commit()

    should_fail = {"flag": True}

    async def fake_post(self, url, *, json=None, **kwargs):
        return _FakeResp(200, {"accessToken": "tok-1", "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        if method == "POST" and "/order/api/v1/external/register/sale" in url:
            if should_fail["flag"]:
                return _FakeResp(500, text="Moniebook temporarily unavailable")
            return _FakeResp(200, {"id": "mb-sale-retry-1"})
        return _FakeResp(200, {"content": [], "last": True})

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)

    await _login(client)
    resp = await client.post(f"/api/staff/orders/{batch.id}/approve")
    assert resp.status_code == 200
    assert resp.json()["status"] == "paid"
    assert resp.json()["moniebook_sale_id"] is None
    assert "500" in resp.json()["moniebook_sync_error"]

    # Retry succeeds and clears error
    should_fail["flag"] = False
    retry = await client.post(f"/api/staff/orders/{batch.id}/sync-moniebook")
    assert retry.status_code == 200
    assert retry.json()["status"] == "synced"
    assert retry.json()["moniebook_sale_id"] == "mb-sale-retry-1"

    db.expunge_all()
    reloaded = await db.get(PaymentBatch, batch.id)
    assert reloaded.moniebook_sale_id == "mb-sale-retry-1"
    assert reloaded.moniebook_sync_error is None


@pytest.mark.asyncio
async def test_moniebook_manual_link_and_scheduler_hook(db, client, menu_item, monkeypatch):
    _configure_moniebook(monkeypatch, branch_id="br-akute")
    other = MenuItem(name="Beef", category="Protein 1", price=Decimal("500.00"), is_available=True)
    db.add(other)
    await db.commit()

    await _login(client)
    r1 = await client.patch(
        f"/api/staff/menu/{menu_item.id}/moniebook-link",
        json={"moniebook_item_id": "item-x", "moniebook_variant_id": "var-unique"},
    )
    assert r1.status_code == 200
    assert r1.json()["moniebook_variant_id"] == "var-unique"

    # Duplicate variant id returns 409 Conflict
    r_dup = await client.patch(
        f"/api/staff/menu/{other.id}/moniebook-link",
        json={"moniebook_item_id": "item-y", "moniebook_variant_id": "var-unique"},
    )
    assert r_dup.status_code == 409

    # Scheduler calls full sync first, then skips when throttled
    called: list[str] = []

    async def fake_post(self, url, *, json=None, **kwargs):
        return _FakeResp(200, {"accessToken": "tok-1", "expiresIn": 3600})

    async def fake_request(self, method, url, *, headers=None, params=None, json=None, **kwargs):
        called.append(url)
        return _FakeResp(200, {"content": [], "last": True})

    _patch_moniebook_http(monkeypatch, post_fn=fake_post, request_fn=fake_request)
    scheduler._last_moniebook_full_sync = 0.0
    scheduler._last_moniebook_stock_sync = 0.0

    await scheduler._process_moniebook_sync(datetime.now(timezone.utc))
    assert any("/external/items" in u for u in called)
    called.clear()

    await scheduler._process_moniebook_sync(datetime.now(timezone.utc))
    assert called == []

    # Manual sync endpoint & status endpoint
    sync_res = await client.post("/api/staff/moniebook/sync")
    assert sync_res.status_code == 200
    status_res = await client.get("/api/staff/moniebook/status")
    assert status_res.status_code == 200
    assert status_res.json()["configured"] is True
    assert status_res.json()["linked_items"] == 1
