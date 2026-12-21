"""Two-way integration with the official Moniebook REST API (Moniepoint)."""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import MenuItem, PaymentBatch
from app.services import menu_service, order_parser

logger = logging.getLogger(__name__)

_TOKEN_REFRESH_BUFFER_SECONDS = 120
_PAGE_SIZE = 500

# Runtime cache (cleared cleanly in tests via reset_runtime_cache)
_access_token: str | None = None
_token_expires_at: float = 0.0
_resolved_branch_id: str | None = None
_resolved_staff_id: str | None = None
_resolved_payment_method_id: str | None = None
_last_sync_at: datetime | None = None
_last_stock_sync_at: datetime | None = None
_last_sync_error: str | None = None
_last_unlinked: list[dict] = []


class MoniebookError(RuntimeError):
    """Raised when Moniebook API authentication, lookup, or sync fails."""


def reset_runtime_cache() -> None:
    """Clear in-memory auth tokens, discovered IDs, and sync timestamps."""
    global _access_token, _token_expires_at
    global _resolved_branch_id, _resolved_staff_id, _resolved_payment_method_id
    global _last_sync_at, _last_stock_sync_at, _last_sync_error, _last_unlinked
    _access_token = None
    _token_expires_at = 0.0
    _resolved_branch_id = None
    _resolved_staff_id = None
    _resolved_payment_method_id = None
    _last_sync_at = None
    _last_stock_sync_at = None
    _last_sync_error = None
    _last_unlinked = []


def _base_url() -> str:
    return settings.moniebook_api_url.rstrip("/")


def _norm_name(text: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").strip().lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, TypeError, ValueError):
        return None


async def get_access_token(force_refresh: bool = False) -> str:
    """Authenticate with Moniebook using API key & secret, caching the 1-hour Bearer token."""
    global _access_token, _token_expires_at
    if not settings.moniebook_configured:
        raise MoniebookError("Moniebook API key and secret are not configured.")

    now = time.monotonic()
    if not force_refresh and _access_token and now < (_token_expires_at - _TOKEN_REFRESH_BUFFER_SECONDS):
        return _access_token

    url = f"{_base_url()}/integration/api/v1/api-key/auth"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                url,
                json={"apiKey": settings.moniebook_api_key.strip(), "secret": settings.moniebook_api_secret.strip()},
            )
    except httpx.HTTPError as exc:
        raise MoniebookError(f"Could not reach Moniebook auth endpoint: {exc}") from exc

    if resp.status_code >= 400:
        raise MoniebookError(f"Moniebook auth failed ({resp.status_code}): {resp.text[:250]}")

    data = resp.json() if resp.content else {}
    token = data.get("accessToken")
    if not token:
        raise MoniebookError("Moniebook auth response did not include accessToken.")

    expires_in = int(data.get("expiresIn") or 3600)
    _access_token = str(token)
    _token_expires_at = time.monotonic() + max(expires_in, _TOKEN_REFRESH_BUFFER_SECONDS + 10)
    return _access_token


async def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Send an authenticated request to Moniebook, retrying once on HTTP 401."""
    url = f"{_base_url()}{path}"
    for attempt in range(2):
        token = await get_access_token(force_refresh=(attempt == 1))
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=25) as client:
                resp = await client.request(method, url, headers=headers, params=params, json=json_body)
        except httpx.HTTPError as exc:
            raise MoniebookError(f"Moniebook network error on {method} {path}: {exc}") from exc

        if resp.status_code == 401 and attempt == 0:
            continue
        if resp.status_code >= 400:
            raise MoniebookError(f"Moniebook {method} {path} failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json() if resp.content else {}
    raise MoniebookError(f"Moniebook {method} {path} failed after token refresh.")


async def resolve_branch_id() -> str:
    """Return configured MONIEBOOK_BRANCH_ID or auto-discover (preferring Akute branch)."""
    global _resolved_branch_id
    configured = settings.moniebook_branch_id.strip()
    if configured:
        _resolved_branch_id = configured
        return configured
    if _resolved_branch_id:
        return _resolved_branch_id

    data = await _request("GET", "/business/api/v1/external/branch/list", params={"page": 0, "size": 20})
    branches = data.get("content") or []
    if not branches:
        raise MoniebookError("No branches returned by Moniebook.")

    chosen = next(
        (
            b for b in branches
            if "akute" in f"{b.get('name', '')} {b.get('address', '')}".lower()
        ),
        branches[0],
    )
    branch_id = str(chosen.get("id") or "").strip()
    if not branch_id:
        raise MoniebookError("Moniebook branch entry is missing an id.")
    _resolved_branch_id = branch_id
    return branch_id


async def resolve_sale_defaults(branch_id: str) -> tuple[str | None, str | None]:
    """Return `(staff_id, payment_method_id)`, auto-discovering from recent sales when env vars are blank."""
    global _resolved_staff_id, _resolved_payment_method_id
    staff_id = settings.moniebook_staff_id.strip() or _resolved_staff_id
    payment_method_id = settings.moniebook_payment_method_id.strip() or _resolved_payment_method_id
    if staff_id and payment_method_id:
        return staff_id, payment_method_id

    try:
        data = await _request("GET", "/order/api/v1/external/register/sale", params={"page": 0, "size": 20})
    except MoniebookError:
        logger.warning("Could not fetch recent Moniebook sales to auto-discover staff/paymentMethod IDs", exc_info=True)
        return staff_id, payment_method_id

    sales = data.get("content") or []
    branch_sales = [s for s in sales if not s.get("branchId") or s.get("branchId") == branch_id] or sales

    for sale in branch_sales:
        if not staff_id and sale.get("staffId"):
            staff_id = str(sale["staffId"])
        if not payment_method_id:
            payments = sale.get("payments") or []
            transfer = next(
                (p for p in payments if str(p.get("paymentMethodType") or "").upper() == "MONIEPOINT_TRANSFER" and p.get("paymentMethodId")),
                None,
            )
            if transfer:
                payment_method_id = str(transfer["paymentMethodId"])
            elif payments and payments[0].get("paymentMethodId"):
                payment_method_id = str(payments[0]["paymentMethodId"])
            elif sale.get("paymentMethodId"):
                payment_method_id = str(sale["paymentMethodId"])
        if staff_id and payment_method_id:
            break

    if staff_id:
        _resolved_staff_id = staff_id
    if payment_method_id:
        _resolved_payment_method_id = payment_method_id
    return staff_id, payment_method_id


def _build_name_lookup(local_items: list[MenuItem]) -> dict[str, MenuItem]:
    by_exact_name = {m.name: m for m in local_items}
    lookup: dict[str, MenuItem] = {}
    for m in local_items:
        lookup.setdefault(_norm_name(m.name), m)
        lookup.setdefault(_norm_name(menu_service.friendly_item_name(m.name)), m)
    for alias, canonical_name in order_parser.ITEM_ALIASES.items():
        target = by_exact_name.get(canonical_name)
        if target is not None:
            lookup.setdefault(_norm_name(alias), target)
    return lookup


def _apply_stock_and_availability(menu_item: MenuItem, item: dict[str, Any], variant: dict[str, Any]) -> None:
    stock_detail = variant.get("stockDetail")
    track_item = bool(item.get("trackItem", True))
    stock_status = ""
    if isinstance(stock_detail, dict):
        stock_status = str(stock_detail.get("status") or "").strip().upper()
        if track_item and stock_detail.get("currentStock") is not None:
            qty_dec = _to_decimal(stock_detail.get("currentStock"))
            if qty_dec is not None:
                menu_item.stock_quantity = max(0, int(qty_dec))

    is_active = bool(item.get("isActive", True))
    deleted = bool(variant.get("deleted", False))
    available_for_sale = bool(variant.get("availableForSale", True))
    above_threshold = menu_item.stock_quantity is None or menu_item.stock_quantity > menu_item.low_stock_threshold
    menu_item.is_available = is_active and not deleted and available_for_sale and stock_status != "OUT_OF_STOCK" and above_threshold
    menu_service._touch(menu_item)


async def sync_items_from_moniebook(session: AsyncSession, *, include_inactive: bool = True) -> dict[str, Any]:
    """Pull full catalog, prices, cost prices, and stock counts from Moniebook and update linked/matched menu items."""
    global _last_sync_at, _last_stock_sync_at, _last_sync_error, _last_unlinked
    try:
        branch_id = await resolve_branch_id()
        all_items: list[dict[str, Any]] = []
        page = 0
        while True:
            params: dict[str, Any] = {"branchId": branch_id, "page": page, "size": _PAGE_SIZE}
            if not include_inactive:
                params["isActive"] = "true"
            data = await _request("GET", "/product/api/v1/external/items", params=params)
            batch_items = data.get("content") or []
            if not batch_items:
                break
            all_items.extend(batch_items)
            if data.get("last") is True or len(batch_items) < _PAGE_SIZE:
                break
            page += 1
            if page >= 20:
                break

        local_items = list((await session.execute(select(MenuItem))).scalars().all())
        by_variant = {m.moniebook_variant_id: m for m in local_items if m.moniebook_variant_id}
        by_item_single: dict[str, MenuItem] = {}
        for m in local_items:
            if m.moniebook_item_id and m.moniebook_item_id not in by_item_single:
                by_item_single[m.moniebook_item_id] = m
        name_lookup = _build_name_lookup(local_items)

        claimed_local_ids: set[int] = set()
        auto_linked = 0
        updated = 0
        unlinked: list[dict[str, Any]] = []

        for item in all_items:
            item_id = str(item.get("id") or "").strip()
            item_name = str(item.get("name") or "").strip()
            variants = item.get("variants") or []
            if not item_id or not variants:
                continue
            is_single_variant = len(variants) == 1

            for variant in variants:
                variant_id = str(variant.get("id") or "").strip()
                variant_name = str(variant.get("name") or "").strip()
                if not variant_id:
                    continue

                target = by_variant.get(variant_id)
                was_linked = target is not None

                if target is None and is_single_variant:
                    cand = by_item_single.get(item_id)
                    if cand is not None and (not cand.moniebook_variant_id or cand.moniebook_variant_id == variant_id):
                        target = cand

                if target is None:
                    candidates: list[str] = []
                    if is_single_variant or variant_name.lower() == "default":
                        candidates.append(_norm_name(item_name))
                    if variant_name and variant_name.lower() != "default":
                        candidates.append(_norm_name(f"{item_name} {variant_name}"))
                        candidates.append(_norm_name(variant_name))
                    for key in candidates:
                        cand = name_lookup.get(key)
                        if (
                            cand is not None
                            and cand.id not in claimed_local_ids
                            and (not cand.moniebook_variant_id or cand.moniebook_variant_id == variant_id)
                        ):
                            target = cand
                            break

                if target is None:
                    if bool(item.get("isActive", True)) and not bool(variant.get("deleted", False)):
                        sd = variant.get("stockDetail") if isinstance(variant.get("stockDetail"), dict) else {}
                        unlinked.append({
                            "item_id": item_id,
                            "variant_id": variant_id,
                            "name": item_name,
                            "variant_name": variant_name,
                            "sell_price": str(variant.get("sellPrice")) if variant.get("sellPrice") is not None else None,
                            "current_stock": str(sd.get("currentStock")) if sd.get("currentStock") is not None else None,
                            "status": sd.get("status"),
                        })
                    continue

                claimed_local_ids.add(target.id)
                target.moniebook_item_id = item_id
                target.moniebook_variant_id = variant_id
                by_variant[variant_id] = target

                sell_price = _to_decimal(variant.get("sellPrice"))
                if sell_price is not None and sell_price >= 0:
                    target.price = sell_price
                cost_price = _to_decimal(variant.get("costPrice"))
                if cost_price is not None and cost_price >= 0:
                    target.moniebook_cost_price = cost_price

                _apply_stock_and_availability(target, item, variant)
                if not was_linked:
                    auto_linked += 1
                updated += 1

        await session.flush()
        now = datetime.now(timezone.utc)
        _last_sync_at = now
        _last_stock_sync_at = now
        _last_sync_error = None
        _last_unlinked = unlinked

        return {
            "branch_id": branch_id,
            "synced_count": len(all_items),
            "auto_linked": auto_linked,
            "updated": updated,
            "unlinked_count": len(unlinked),
            "unlinked": unlinked,
        }
    except MoniebookError as exc:
        _last_sync_error = str(exc)
        raise


async def sync_stock_from_moniebook(session: AsyncSession) -> dict[str, Any]:
    """Fast stock-level sync calling GET /product/api/v1/external/item-stocks for linked items."""
    global _last_stock_sync_at, _last_sync_error
    try:
        branch_id = await resolve_branch_id()
        all_items: list[dict[str, Any]] = []
        page = 0
        while True:
            params: dict[str, Any] = {"branchId": branch_id, "page": page, "size": _PAGE_SIZE}
            data = await _request("GET", "/product/api/v1/external/item-stocks", params=params)
            batch_items = data.get("content") or []
            if not batch_items:
                break
            all_items.extend(batch_items)
            if data.get("last") is True or len(batch_items) < _PAGE_SIZE:
                break
            page += 1
            if page >= 20:
                break

        local_items = list((await session.execute(select(MenuItem))).scalars().all())
        by_variant = {m.moniebook_variant_id: m for m in local_items if m.moniebook_variant_id}
        by_item_single: dict[str, MenuItem] = {}
        for m in local_items:
            if m.moniebook_item_id and m.moniebook_item_id not in by_item_single:
                by_item_single[m.moniebook_item_id] = m

        updated = 0
        for item in all_items:
            item_id = str(item.get("id") or "").strip()
            variants = item.get("variants") or []
            if not variants:
                continue
            is_single_variant = len(variants) == 1
            for variant in variants:
                variant_id = str(variant.get("id") or "").strip()
                target = by_variant.get(variant_id)
                if target is None and is_single_variant:
                    target = by_item_single.get(item_id)
                if target is None:
                    continue
                _apply_stock_and_availability(target, item, variant)
                updated += 1

        await session.flush()
        _last_stock_sync_at = datetime.now(timezone.utc)
        _last_sync_error = None
        return {"branch_id": branch_id, "checked_items": len(all_items), "updated": updated}
    except MoniebookError as exc:
        _last_sync_error = str(exc)
        raise


async def register_batch_sale(session: AsyncSession, batch: PaymentBatch) -> dict[str, Any] | None:
    """Push an approved WhatsApp PaymentBatch to Moniebook via POST /order/api/v1/external/register/sale."""
    if getattr(batch, "moniebook_sale_id", None):
        return {"id": batch.moniebook_sale_id, "already_synced": True}
    if not settings.moniebook_configured or not settings.moniebook_push_sales:
        return None

    grouped: dict[str, dict[str, Any]] = {}
    for order in batch.orders:
        for oi in order.items:
            menu_item = oi.item or await session.get(MenuItem, oi.item_id)
            if menu_item is None or not menu_item.moniebook_variant_id:
                continue
            vid = menu_item.moniebook_variant_id
            qty = Decimal(str(oi.quantity))
            unit_price = Decimal(str(oi.unit_price))
            cost_price = Decimal(str(menu_item.moniebook_cost_price or Decimal("0")))
            if vid not in grouped:
                grouped[vid] = {
                    "variantId": vid,
                    "quantity": qty,
                    "itemSellPrice": unit_price,
                    "itemCostPrice": cost_price,
                    "subTotal": Decimal("0"),
                }
            else:
                grouped[vid]["quantity"] += qty
            grouped[vid]["subTotal"] += unit_price * qty

    if not grouped:
        return None

    branch_id = await resolve_branch_id()
    staff_id, payment_method_id = await resolve_sale_defaults(branch_id)
    if not staff_id or not payment_method_id:
        raise MoniebookError(
            "Set MONIEBOOK_STAFF_ID and MONIEBOOK_PAYMENT_METHOD_ID (could not auto-discover from recent Moniebook sales)."
        )

    line_items = []
    subtotal = Decimal("0")
    total_cost = Decimal("0")
    for entry in grouped.values():
        line_total = entry["subTotal"]
        subtotal += line_total
        total_cost += entry["itemCostPrice"] * entry["quantity"]
        line_items.append({
            "variantId": entry["variantId"],
            "quantity": float(entry["quantity"]),
            "itemPriceType": "FIXED_PRICE",
            "itemSellPrice": float(entry["itemSellPrice"]),
            "itemCostPrice": float(entry["itemCostPrice"]),
            "subTotal": float(line_total),
            "total": float(line_total),
            "taxable": False,
        })

    order_number = f"TOFEX-WA-{batch.id}"
    payload: dict[str, Any] = {
        "orderNumber": order_number,
        "status": "COMPLETED",
        "staffId": staff_id,
        "orderDate": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "orderNote": f"WhatsApp Bot Batch #{batch.id}"[:500],
        "subTotal": float(subtotal),
        "totalSellPrice": float(subtotal),
        "totalCostPrice": float(total_cost),
        "total": float(subtotal),
        "collectedAmount": float(subtotal),
        "paymentMode": "REGULAR",
        "items": line_items,
        "payments": [{"paymentMethodId": payment_method_id, "amount": float(subtotal)}],
    }

    resp = await _request(
        "POST",
        "/order/api/v1/external/register/sale",
        params={"branchId": branch_id},
        json_body=payload,
    )
    batch.moniebook_sale_id = str(resp.get("id") or order_number)
    batch.moniebook_sync_error = None
    await session.flush()
    return resp


async def get_sync_status(session: AsyncSession) -> dict[str, Any]:
    """Summarize Moniebook sync health and unlinked items for the staff dashboard."""
    total_items = await session.scalar(select(func.count()).select_from(MenuItem))
    linked_items = await session.scalar(
        select(func.count()).select_from(MenuItem).where(MenuItem.moniebook_variant_id.is_not(None))
    )
    return {
        "configured": settings.moniebook_configured,
        "push_sales_enabled": bool(settings.moniebook_push_sales),
        "branch_id": settings.moniebook_branch_id.strip() or _resolved_branch_id,
        "staff_id_configured": bool(settings.moniebook_staff_id.strip() or _resolved_staff_id),
        "payment_method_id_configured": bool(settings.moniebook_payment_method_id.strip() or _resolved_payment_method_id),
        "linked_items": int(linked_items or 0),
        "total_items": int(total_items or 0),
        "last_sync_at": _last_sync_at.isoformat() if _last_sync_at else None,
        "last_stock_sync_at": _last_stock_sync_at.isoformat() if _last_stock_sync_at else None,
        "last_error": _last_sync_error,
        "unlinked_count": len(_last_unlinked),
        "unlinked": _last_unlinked,
    }
