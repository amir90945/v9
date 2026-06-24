from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any, TypeVar

from config import SETTINGS

logger = logging.getLogger(__name__)
T = TypeVar("T")
_LOCK = RLock()
_CACHE: dict[str, Any] | None = None
_LAST_BACKUP_DATE: str | None = None
SCHEMA_VERSION = 9


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


DEFAULT_DB: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "users": {},
    "vip_settings": {
        "price": 150000,
        "card_number": "",
        "owner_name": "",
        "duration_days": 30,
    },
    "vip_users": {},
    "vip_orders": [],
    "discount_codes": {},
    "discount_history": [],
    "user_points": {},
    "user_referrals": {},
    "reward_requests": [],
    "user_rewards": [],
    "price_alerts": [],
    "user_bans": {},
    "broadcasts": [],
    "lessons": [],
    "faq": [],
    "tickets": [],
    "contests": [],
    "chart_contest": {},
    "candle_contest": {},
    "contest_history": [],
    "missions": [
        {"id": 1, "title": "استفاده از ماشین‌حساب ریسک", "reward": 5, "event": "risk_calculator"},
        {"id": 2, "title": "شرکت در مسابقه چارت", "reward": 5, "event": "join_chart_contest"},
        {"id": 3, "title": "برنده‌شدن در مسابقه", "reward": 10, "event": "win_contest"},
    ],
    "user_missions": {},
    "signals": [],
    "admin_logs": [],
    "delegated_admins": {},
    "settings": {
        "rewardItems": [
            {"id": 1, "name": "کد تخفیف ۱۰٪ اشتراک", "points": 60, "discountPct": 10},
            {"id": 2, "name": "کد تخفیف ۲۰٪ اشتراک", "points": 120, "discountPct": 20},
            {"id": 3, "name": "کد تخفیف ۳۰٪ اشتراک", "points": 180, "discountPct": 30},
            {"id": 4, "name": "کد تخفیف ۴۰٪ اشتراک", "points": 240, "discountPct": 40},
            {"id": 5, "name": "کد تخفیف ۵۰٪ اشتراک", "points": 300, "discountPct": 50},
            {"id": 6, "name": "بررسی سبک معاملاتی", "points": 30, "discountPct": 0},
        ],
        "levels": [
            {"name": "🥉 برنزی", "minPoints": 0},
            {"name": "🥈 نقره‌ای", "minPoints": 100},
            {"name": "🥇 طلایی", "minPoints": 200},
            {"name": "💎 الماسی", "minPoints": 500},
        ],
        "contestRewards": {"price": 5, "chart": 5, "candle1": 5, "candle2": 3, "candle3": 1},
    },
    "next_ids": {"lesson": 1, "mission": 4, "reward_request": 1, "faq": 1, "ticket": 1, "user_reward": 1, "price_alert": 1, "signal": 1},
}


def _deep_merge(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def _normalize_discount(code: str, payload: Any, percent_hint: int | None = None) -> dict[str, Any] | None:
    code = str(code).strip().upper()
    if not code:
        return None
    if isinstance(payload, (int, float)):
        payload = {"percent": int(payload)}
    if not isinstance(payload, dict):
        payload = {}
    try:
        percent = int(payload.get("percent", payload.get("discount", percent_hint or 0)))
    except (TypeError, ValueError):
        return None
    if not 1 <= percent <= 100:
        return None
    status = str(payload.get("status", "active")).lower()
    if payload.get("used") is True:
        status = "used"
    if status not in {"active", "reserved", "used", "disabled"}:
        status = "active"
    return {
        "code": code,
        "percent": percent,
        "status": status,
        "assigned_to": str(payload.get("assigned_to") or payload.get("user_id") or ""),
        "expires_at": payload.get("expires_at") or payload.get("expire_at"),
        "reserved_order_id": payload.get("reserved_order_id"),
        "created_at": payload.get("created_at") or utc_now_iso(),
        "used_at": payload.get("used_at"),
        "used_by": str(payload.get("used_by") or ""),
        "source": str(payload.get("source") or "legacy"),
        "pool": bool(payload.get("pool") or payload.get("is_pool")),
        "assigned_at": payload.get("assigned_at"),
        "issued_via": payload.get("issued_via"),
    }


def _put_newest_vip(vip_users: dict[str, dict[str, Any]], uid: Any, payload: dict[str, Any], source: str) -> None:
    uid_text = str(uid or payload.get("user_id") or payload.get("id") or "").strip()
    if not uid_text:
        return
    expiry_raw = payload.get("expires_at") or payload.get("expire") or payload.get("expiry") or payload.get("end_date")
    expiry = _parse_dt(expiry_raw)
    if not expiry:
        return
    current = vip_users.get(uid_text)
    current_expiry = _parse_dt(current.get("expires_at")) if current else None
    if current_expiry and current_expiry >= expiry:
        return
    now = datetime.now(UTC)
    status = "active" if expiry > now else "expired"
    vip_users[uid_text] = {
        "status": status,
        "expires_at": expiry.isoformat(),
        "invite_link": payload.get("invite_link") or payload.get("invite_url"),
        "source_order_id": payload.get("source_order_id") or payload.get("order_id") or source,
        "updated_at": payload.get("updated_at") or utc_now_iso(),
        "channel_removed_at": payload.get("channel_removed_at"),
        "channel_removal_status": payload.get("channel_removal_status"),
        "channel_removal_phase": payload.get("channel_removal_phase"),
        "channel_removal_attempts": int(payload.get("channel_removal_attempts", 0) or 0),
        "channel_removal_next_retry_at": payload.get("channel_removal_next_retry_at"),
        "channel_removal_last_error": payload.get("channel_removal_last_error"),
    }


def _legacy_lessons(value: Any) -> list[dict[str, Any]]:
    lessons: list[dict[str, Any]] = []
    if isinstance(value, list):
        entries = [("عمومی", item) for item in value]
    elif isinstance(value, dict):
        entries = []
        for category, items in value.items():
            if isinstance(items, list):
                entries.extend((str(category), item) for item in items)
            elif isinstance(items, dict):
                entries.append((str(category), items))
            elif isinstance(items, str):
                entries.append((str(category), {"title": str(category), "text": items}))
    else:
        entries = []
    for category, item in entries:
        if isinstance(item, str):
            item = {"title": item, "text": item}
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "درس قدیمی").strip()
        text = str(item.get("text") or item.get("content") or item.get("body") or "").strip()
        if not text:
            continue
        lessons.append({
            "id": item.get("id"),
            "title": title[:150],
            "category": str(item.get("category") or category or "عمومی")[:60],
            "text": text,
            "vip": bool(item.get("vip") or item.get("is_vip") or item.get("premium")),
            "views": int(item.get("views", 0) or 0),
            "created_at": item.get("created_at") or utc_now_iso(),
        })
    return lessons


def _legacy_orders(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        source = list(value.values())
    elif isinstance(value, list):
        source = value
    else:
        source = []
    result: list[dict[str, Any]] = []
    for index, item in enumerate(source, start=1):
        if not isinstance(item, dict):
            continue
        uid = str(item.get("user_id") or item.get("uid") or item.get("id") or "")
        if not uid:
            continue
        status = str(item.get("status") or "pending").lower()
        status_map = {"waiting": "pending", "paid": "pending", "approve": "approved", "accepted": "approved", "reject": "rejected"}
        status = status_map.get(status, status)
        if status not in {"pending", "approved", "rejected"}:
            status = "pending"
        result.append({
            "order_id": str(item.get("order_id") or item.get("id") or f"LEGACY-{index}"),
            "user_id": uid,
            "status": status,
            "price": int(item.get("price") or item.get("amount") or 0),
            "days": int(item.get("days") or item.get("duration_days") or 30),
            "coupon": str(item.get("coupon") or ""),
            "receipt_file_id": item.get("receipt_file_id") or item.get("file_id"),
            "created_at": item.get("created_at") or utc_now_iso(),
            "expires_at": item.get("expires_at") or item.get("expire"),
            "invite_link": item.get("invite_link") or item.get("invite_url"),
        })
    return result


def migrate_db(raw: dict[str, Any]) -> dict[str, Any]:
    """Convert known v2/v3 layouts into one canonical schema without data loss."""
    raw = raw if isinstance(raw, dict) else {}
    db = _deep_merge(DEFAULT_DB, raw)

    # Legacy VIP settings are imported only when canonical values are absent/empty.
    legacy_settings = raw.get("settings", {}) if isinstance(raw.get("settings"), dict) else {}
    vip_settings = db.setdefault("vip_settings", {})
    if not vip_settings.get("price") and legacy_settings.get("price"):
        vip_settings["price"] = int(legacy_settings["price"])
    if not vip_settings.get("card_number") and legacy_settings.get("cardNumber"):
        vip_settings["card_number"] = legacy_settings["cardNumber"]
    if not vip_settings.get("owner_name") and legacy_settings.get("cardHolder"):
        vip_settings["owner_name"] = legacy_settings["cardHolder"]

    canonical_discounts: dict[str, dict[str, Any]] = {}
    legacy_codes = raw.get("discount_codes", {})
    if isinstance(legacy_codes, dict):
        for code, payload in legacy_codes.items():
            item = _normalize_discount(code, payload)
            if item:
                canonical_discounts[item["code"]] = item
    pools = raw.get("discount_pools", {})
    if isinstance(pools, dict):
        for percent_key, entries in pools.items():
            try:
                percent_hint = int(percent_key)
            except (TypeError, ValueError):
                percent_hint = None
            if not isinstance(entries, list):
                continue
            for entry in entries:
                code = entry.get("code", "") if isinstance(entry, dict) else str(entry)
                item = _normalize_discount(code, entry, percent_hint)
                if item:
                    item["pool"] = True
                    item["source"] = "legacy_pool"
                    canonical_discounts[item["code"]] = item
    settings_codes = legacy_settings.get("discountCodes", {})
    if isinstance(settings_codes, dict):
        for code, payload in settings_codes.items():
            item = _normalize_discount(code, payload)
            if item:
                canonical_discounts[item["code"]] = item
    elif isinstance(settings_codes, list):
        for payload in settings_codes:
            if isinstance(payload, dict):
                item = _normalize_discount(str(payload.get("code", "")), payload)
                if item:
                    canonical_discounts[item["code"]] = item
    db["discount_codes"] = canonical_discounts

    # Normalize the user reward ledger and import previously issued discounts/requests.
    reward_rows = [dict(item) for item in raw.get("user_rewards", []) if isinstance(item, dict)] if isinstance(raw.get("user_rewards"), list) else []
    reward_refs = {str(item.get("reference_id") or "") for item in reward_rows if str(item.get("reference_id") or "")}
    for code, item in canonical_discounts.items():
        assigned = str(item.get("assigned_to") or "").strip()
        if not assigned or code in reward_refs:
            continue
        reward_rows.append({
            "user_id": assigned,
            "title": f"کد تخفیف {int(item.get('percent', 0) or 0)}٪",
            "type": "discount",
            "detail": code,
            "source": str(item.get("issued_via") or item.get("source") or "legacy_discount"),
            "status": "delivered" if item.get("status") != "disabled" else "cancelled",
            "reference_id": code,
            "created_at": item.get("assigned_at") or item.get("created_at") or utc_now_iso(),
            "delivered_at": item.get("assigned_at") or item.get("created_at") or utc_now_iso(),
        })
        reward_refs.add(code)
    for request in db.get("reward_requests", []):
        if not isinstance(request, dict):
            continue
        ref = str(request.get("id") or "")
        if not ref or ref in reward_refs or not str(request.get("user_id") or "").isdigit():
            continue
        completed = str(request.get("status") or "pending") == "completed"
        reward_rows.append({
            "user_id": str(request.get("user_id")),
            "title": str(request.get("reward_name") or "جایزه"),
            "type": "manual",
            "detail": "",
            "source": "legacy_reward_request",
            "status": "delivered" if completed else "pending",
            "reference_id": ref,
            "created_at": request.get("created_at") or utc_now_iso(),
            "delivered_at": request.get("completed_at") if completed else None,
        })
        reward_refs.add(ref)
    used_reward_ids: set[int] = set()
    next_reward_id = 1
    normalized_rewards: list[dict[str, Any]] = []
    for item in reward_rows:
        uid = str(item.get("user_id") or "").strip()
        if not uid.isdigit():
            continue
        try:
            candidate = int(item.get("id", 0) or 0)
        except (TypeError, ValueError):
            candidate = 0
        if candidate <= 0 or candidate in used_reward_ids:
            while next_reward_id in used_reward_ids:
                next_reward_id += 1
            candidate = next_reward_id
        used_reward_ids.add(candidate)
        next_reward_id = max(next_reward_id, candidate + 1)
        normalized_rewards.append({
            "id": candidate,
            "user_id": uid,
            "title": str(item.get("title") or "جایزه")[:200],
            "type": str(item.get("type") or "manual")[:40],
            "detail": str(item.get("detail") or "")[:1000],
            "source": str(item.get("source") or "legacy")[:80],
            "status": str(item.get("status") or "delivered") if str(item.get("status") or "delivered") in {"pending", "delivered", "cancelled"} else "delivered",
            "reference_id": str(item.get("reference_id") or ""),
            "created_at": item.get("created_at") or utc_now_iso(),
            "delivered_at": item.get("delivered_at"),
        })
    db["user_rewards"] = normalized_rewards[-5000:]

    # Import all VIP sources and preserve the newest valid expiry per user.
    vip_users: dict[str, dict[str, Any]] = {}
    if isinstance(raw.get("vip_users"), dict):
        for uid, payload in raw["vip_users"].items():
            if isinstance(payload, dict):
                _put_newest_vip(vip_users, uid, payload, "legacy-vip")
    subscriptions = raw.get("subscriptions", {})
    if isinstance(subscriptions, dict):
        for uid, payload in subscriptions.items():
            if isinstance(payload, dict):
                _put_newest_vip(vip_users, uid, payload, "legacy-subscription")
    elif isinstance(subscriptions, list):
        for payload in subscriptions:
            if isinstance(payload, dict):
                _put_newest_vip(vip_users, payload.get("user_id") or payload.get("id"), payload, "legacy-subscription")

    canonical_orders = [item for item in raw.get("vip_orders", []) if isinstance(item, dict)] if isinstance(raw.get("vip_orders"), list) else []
    legacy_orders = _legacy_orders(raw.get("pending_payments"))
    known_order_ids = {str(item.get("order_id")) for item in canonical_orders}
    for order in legacy_orders:
        if order["order_id"] not in known_order_ids:
            canonical_orders.append(order)
            known_order_ids.add(order["order_id"])
    db["vip_orders"] = canonical_orders
    for order in canonical_orders:
        if str(order.get("status")).lower() == "approved":
            _put_newest_vip(vip_users, order.get("user_id"), order, "approved-order")
    db["vip_users"] = vip_users

    # Import education while retaining canonical lessons and assigning collision-free IDs.
    lessons = [dict(item) for item in raw.get("lessons", []) if isinstance(item, dict)] if isinstance(raw.get("lessons"), list) else []
    lessons.extend(_legacy_lessons(raw.get("education")))
    used_ids: set[int] = set()
    next_lesson_id = 1
    for item in lessons:
        try:
            candidate = int(item.get("id"))
        except (TypeError, ValueError):
            candidate = 0
        if candidate <= 0 or candidate in used_ids:
            while next_lesson_id in used_ids:
                next_lesson_id += 1
            candidate = next_lesson_id
        used_ids.add(candidate)
        next_lesson_id = max(next_lesson_id, candidate + 1)
        item["id"] = candidate
        item.setdefault("category", "عمومی")
        item.setdefault("views", 0)
        item.setdefault("vip", False)
        item.setdefault("created_at", utc_now_iso())
    db["lessons"] = lessons

    refs = copy.deepcopy(raw.get("user_referrals", {})) if isinstance(raw.get("user_referrals"), dict) else {}
    legacy_refs = raw.get("referralLinks", {})
    if isinstance(legacy_refs, dict):
        for uid, payload in legacy_refs.items():
            if isinstance(payload, str):
                payload = {"code": payload}
            if not isinstance(payload, dict):
                continue
            target = refs.setdefault(str(uid), {})
            target.setdefault("code", str(payload.get("code") or payload.get("referral_code") or ""))
            target.setdefault("invited", [str(x) for x in payload.get("invited", payload.get("users", []))] if isinstance(payload.get("invited", payload.get("users", [])), list) else [])
            target.setdefault("awarded_batches", int(payload.get("awarded_batches", 0) or 0))
            target.setdefault("points_awarded", int(payload.get("points_awarded", payload.get("points", 0)) or 0))
    db["user_referrals"] = refs

    # Normalize FAQ records and assign stable IDs for admin management.
    faqs: list[dict[str, Any]] = []
    used_faq_ids: set[int] = set()
    next_faq_id = 1
    source_faq = raw.get("faq", db.get("faq", []))
    if isinstance(source_faq, list):
        for payload in source_faq:
            if not isinstance(payload, dict):
                continue
            question = str(payload.get("q") or payload.get("question") or "").strip()
            answer = str(payload.get("a") or payload.get("answer") or "").strip()
            if not question or not answer:
                continue
            try:
                candidate = int(payload.get("id", 0) or 0)
            except (TypeError, ValueError):
                candidate = 0
            if candidate <= 0 or candidate in used_faq_ids:
                while next_faq_id in used_faq_ids:
                    next_faq_id += 1
                candidate = next_faq_id
            used_faq_ids.add(candidate)
            next_faq_id = max(next_faq_id, candidate + 1)
            faqs.append({
                "id": candidate,
                "q": question[:300],
                "a": answer[:4000],
                "created_at": payload.get("created_at") or utc_now_iso(),
                "updated_at": payload.get("updated_at") or payload.get("created_at") or utc_now_iso(),
            })
    db["faq"] = faqs[-200:]

    # Import current or archived legacy tickets into the canonical ticket system.
    ticket_sources: list[Any] = []
    if isinstance(raw.get("tickets"), list):
        ticket_sources.extend(raw["tickets"])
    archive_tickets = raw.get("legacy_archive", {}).get("tickets") if isinstance(raw.get("legacy_archive"), dict) else None
    if isinstance(archive_tickets, list):
        ticket_sources.extend(archive_tickets)
    tickets: list[dict[str, Any]] = []
    used_ticket_ids: set[int] = set()
    next_ticket_id = 1
    for payload in ticket_sources:
        if not isinstance(payload, dict):
            continue
        uid = str(payload.get("user_id") or payload.get("uid") or "").strip()
        if not uid:
            continue
        try:
            int(uid)
        except ValueError:
            continue
        try:
            candidate = int(payload.get("id", 0) or 0)
        except (TypeError, ValueError):
            candidate = 0
        if candidate <= 0 or candidate in used_ticket_ids:
            while next_ticket_id in used_ticket_ids:
                next_ticket_id += 1
            candidate = next_ticket_id
        used_ticket_ids.add(candidate)
        next_ticket_id = max(next_ticket_id, candidate + 1)
        status = str(payload.get("status") or "open").lower()
        status = status if status in {"open", "closed"} else "open"
        messages = []
        raw_messages = payload.get("messages", [])
        if isinstance(raw_messages, list):
            for item in raw_messages:
                if not isinstance(item, dict):
                    continue
                body = str(item.get("text") or item.get("message") or "").strip()
                if not body:
                    continue
                sender = str(item.get("sender") or item.get("from") or "user").lower()
                messages.append({
                    "sender": "admin" if sender == "admin" else "user",
                    "sender_id": str(item.get("sender_id") or item.get("user_id") or uid),
                    "text": body[:4000],
                    "created_at": item.get("created_at") or utc_now_iso(),
                })
        legacy_body = str(payload.get("text") or payload.get("message") or payload.get("body") or "").strip()
        if legacy_body and not messages:
            messages.append({"sender": "user", "sender_id": uid, "text": legacy_body[:4000], "created_at": payload.get("created_at") or utc_now_iso()})
        if not messages:
            continue
        tickets.append({
            "id": candidate,
            "user_id": uid,
            "subject": str(payload.get("subject") or "پشتیبانی")[:200],
            "status": status,
            "messages": messages[-100:],
            "created_at": payload.get("created_at") or messages[0]["created_at"],
            "updated_at": payload.get("updated_at") or messages[-1]["created_at"],
            "closed_at": payload.get("closed_at"),
        })
    db["tickets"] = tickets[-1000:]
    archive = db.get("legacy_archive")
    if isinstance(archive, dict):
        archive.pop("tickets", None)
        if not archive:
            db.pop("legacy_archive", None)

    next_ids = db.setdefault("next_ids", {})
    lesson_ids = [int(x.get("id", 0)) for x in db.get("lessons", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    mission_ids = [int(x.get("id", 0)) for x in db.get("missions", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    request_ids = [int(x.get("id", 0)) for x in db.get("reward_requests", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    faq_ids = [int(x.get("id", 0)) for x in db.get("faq", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    ticket_ids = [int(x.get("id", 0)) for x in db.get("tickets", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    reward_ids = [int(x.get("id", 0)) for x in db.get("user_rewards", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    alert_ids = [int(x.get("id", 0)) for x in db.get("price_alerts", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    signal_ids = [int(x.get("id", 0)) for x in db.get("signals", []) if isinstance(x, dict) and str(x.get("id", "")).isdigit()]
    next_ids["lesson"] = max(int(next_ids.get("lesson", 1)), max(lesson_ids, default=0) + 1)
    next_ids["mission"] = max(int(next_ids.get("mission", 1)), max(mission_ids, default=0) + 1)
    next_ids["reward_request"] = max(int(next_ids.get("reward_request", 1)), max(request_ids, default=0) + 1)
    next_ids["faq"] = max(int(next_ids.get("faq", 1)), max(faq_ids, default=0) + 1)
    next_ids["ticket"] = max(int(next_ids.get("ticket", 1)), max(ticket_ids, default=0) + 1)
    next_ids["user_reward"] = max(int(next_ids.get("user_reward", 1)), max(reward_ids, default=0) + 1)
    next_ids["price_alert"] = max(int(next_ids.get("price_alert", 1)), max(alert_ids, default=0) + 1)
    next_ids["signal"] = max(int(next_ids.get("signal", 1)), max(signal_ids, default=0) + 1)

    event_map = {
        "win 1 contest": "win_contest",
        "use risk calculator": "risk_calculator",
        "join chart contest": "join_chart_contest",
    }
    allowed_events = {"win_contest", "risk_calculator", "join_chart_contest", "manual"}
    for mission in db.get("missions", []):
        if not isinstance(mission, dict):
            continue
        event = str(mission.get("event") or "").strip()
        if not event:
            event = event_map.get(str(mission.get("title", "")).strip().lower(), "manual")
        mission["event"] = event if event in allowed_events else "manual"

    # Preserve unsupported legacy records in an archive after importing supported data.
    legacy_keys = (
        "subscriptions", "education", "referralLinks", "pending_payments",
        "discount_pools", "used_discount_codes", "saas_config", "user_leagues",
        "broadcast_logs", "symbols", "leaderboard_history",
    )
    archive = db.setdefault("legacy_archive", {})
    for key in legacy_keys:
        value = raw.get(key)
        db.pop(key, None)
        if value not in (None, {}, []):
            archive.setdefault(key, value)
    if not archive:
        db.pop("legacy_archive", None)

    settings = db.setdefault("settings", {})
    for key in ("price", "cardNumber", "cardHolder", "discountCodes"):
        settings.pop(key, None)

    db.setdefault("contest_history", [])
    db.setdefault("user_rewards", [])
    db.setdefault("price_alerts", [])
    db.setdefault("user_bans", {})
    db.setdefault("broadcasts", [])
    from modules.admin_access import normalize_delegated_admins
    normalize_delegated_admins(db)
    db["contest_history"] = db["contest_history"][-500:]
    # Keep only unsettled price contests plus a small recent closed cache; the
    # complete bounded archive lives in contest_history.
    contests = [item for item in db.get("contests", []) if isinstance(item, dict)]
    unsettled = [item for item in contests if item.get("status") in {"active", "awaiting_result"}]
    closed = [item for item in contests if item.get("status") not in {"active", "awaiting_result"}]
    db["contests"] = unsettled + closed[-20:]
    db["schema_version"] = SCHEMA_VERSION
    return db


class DatabaseLoadError(RuntimeError):
    """Raised when the on-disk database cannot be safely loaded or migrated."""


def _validate_canonical_structure(db: dict[str, Any]) -> None:
    dict_sections = (
        "users",
        "vip_settings",
        "vip_users",
        "discount_codes",
        "user_points",
        "user_referrals",
        "user_missions",
        "settings",
        "next_ids",
        "user_bans",
        "delegated_admins",
    )
    list_sections = (
        "vip_orders",
        "discount_history",
        "reward_requests",
        "user_rewards",
        "price_alerts",
        "broadcasts",
        "lessons",
        "faq",
        "tickets",
        "contests",
        "contest_history",
        "missions",
        "signals",
        "admin_logs",
    )
    for key in dict_sections:
        if not isinstance(db.get(key), dict):
            raise ValueError(f"database section {key!r} must be an object")
    for key in list_sections:
        if not isinstance(db.get(key), list):
            raise ValueError(f"database section {key!r} must be an array")

    for uid, user in db["users"].items():
        if not isinstance(user, dict):
            raise ValueError(f"user record {uid!r} must be an object")
    for uid, admin in db["delegated_admins"].items():
        if not isinstance(admin, dict):
            raise ValueError(f"delegated admin record {uid!r} must be an object")
        try:
            if int(uid) <= 0:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValueError(f"delegated admin id {uid!r} is invalid") from exc
        permissions = admin.get("permissions", [])
        if not isinstance(permissions, list):
            raise ValueError(f"delegated admin permissions for {uid!r} must be an array")
    for uid, vip in db["vip_users"].items():
        if not isinstance(vip, dict):
            raise ValueError(f"VIP record {uid!r} must be an object")
    for order in db["vip_orders"]:
        if not isinstance(order, dict):
            raise ValueError("VIP order entries must be objects")
        order_id = str(order.get("order_id") or "").strip()
        user_id = str(order.get("user_id") or "").strip()
        status = str(order.get("status") or "").lower()
        if not order_id or not user_id:
            raise ValueError("VIP orders require order_id and user_id")
        try:
            int(user_id)
            order["price"] = max(0, int(str(order.get("price", 0) or 0).replace(",", "")))
            order["base_price"] = max(0, int(str(order.get("base_price", order["price"]) or 0).replace(",", "")))
            order["discount_percent"] = min(100, max(0, int(order.get("discount_percent", 0) or 0)))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"VIP order {order_id!r} contains invalid numeric fields") from exc
        if status not in {"pending", "approving", "approved", "rejected"}:
            raise ValueError(f"VIP order {order_id!r} has invalid status")
        order["order_id"] = order_id
        order["user_id"] = int(user_id)
        order["status"] = status

    settings = db["vip_settings"]
    try:
        settings["price"] = max(0, int(settings.get("price", 0) or 0))
        settings["duration_days"] = max(1, int(settings.get("duration_days", 30) or 30))
    except (TypeError, ValueError) as exc:
        raise ValueError("vip_settings contains invalid numeric values") from exc

    for uid, value in list(db["user_points"].items()):
        try:
            db["user_points"][str(uid)] = max(0, int(value or 0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"points for user {uid!r} are invalid") from exc
        if str(uid) != uid:
            db["user_points"].pop(uid, None)


def validate_database_payload(raw: Any) -> dict[str, Any]:
    """Return a canonical JSON-safe database or raise without modifying any file."""
    if not isinstance(raw, dict):
        raise ValueError("database root must be an object")
    migrated = migrate_db(raw)
    _validate_canonical_structure(migrated)
    json.dumps(migrated, ensure_ascii=False, allow_nan=False)
    return migrated


class JsonStore:
    def __init__(self, path: Path, backup_dir: Path):
        self.path = path
        self.backup_dir = backup_dir

    def _read(self) -> dict[str, Any]:
        """Read and migrate the database, failing closed on any corruption.

        A production bot must never silently replace malformed user/VIP/order data
        with an empty database. The original file remains untouched so an operator
        can restore a backup or repair it deliberately.
        """
        if not self.path.exists():
            return copy.deepcopy(DEFAULT_DB)
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                raw = json.load(handle)
            return validate_database_payload(raw)
        except Exception as exc:
            logger.exception("Database read or migration failed; startup is blocked to protect existing data")
            raise DatabaseLoadError(
                f"Database validation failed for {self.path}. The file was left unchanged; restore a backup or repair it."
            ) from exc

    def _backup_if_needed(self) -> None:
        global _LAST_BACKUP_DATE
        if not self.path.exists():
            return
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if _LAST_BACKUP_DATE == today:
            return
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        target = self.backup_dir / f"database-{today}.json"
        if not target.exists():
            shutil.copy2(self.path, target)
        _LAST_BACKUP_DATE = today
        backups = sorted(self.backup_dir.glob("database-*.json"), reverse=True)
        for old in backups[7:]:
            old.unlink(missing_ok=True)

    def write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_if_needed()
        fd, temp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


_STORE = JsonStore(SETTINGS.db_file, SETTINGS.backup_dir)


def load_db() -> dict[str, Any]:
    """Return the process-wide read-mostly canonical database object.

    Mutations must go through :func:`with_db`, which uses copy-on-write so a failed
    transaction cannot leak partial changes into the live cache.
    """
    global _CACHE
    with _LOCK:
        if _CACHE is None:
            _CACHE = _STORE._read()
            _STORE.write(_CACHE)
        return _CACHE


def save_db(db: dict[str, Any] | None = None) -> None:
    global _CACHE
    with _LOCK:
        if db is not None and db is not _CACHE:
            _CACHE = db
        if _CACHE is None:
            _CACHE = _STORE._read()
        _STORE.write(_CACHE)


def with_db(fn: Callable[[dict[str, Any]], T]) -> T:
    """Run a synchronous copy-on-write transaction under the process lock.

    The callback must not perform network I/O or ``await``. Its changes become visible
    only after the callback succeeds and the atomic file write completes.
    """
    global _CACHE
    with _LOCK:
        working = copy.deepcopy(load_db())
        result = fn(working)
        _STORE.write(working)
        _CACHE = working
        return result


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return copy.deepcopy(load_db())


def next_id(db: dict[str, Any], namespace: str) -> int:
    ids = db.setdefault("next_ids", {})
    value = int(ids.get(namespace, 1))
    ids[namespace] = value + 1
    return value


def reset_cache_for_tests() -> None:
    global _CACHE, _LAST_BACKUP_DATE
    with _LOCK:
        _CACHE = None
        _LAST_BACKUP_DATE = None
