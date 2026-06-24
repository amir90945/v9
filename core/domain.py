from __future__ import annotations

import secrets
import string
from datetime import datetime, timedelta
from typing import Any

from config import SETTINGS
from core.db import next_id
from core.utils import parse_dt, utc_iso, utc_now

DISCOUNT_TIERS = (10, 20, 30, 40, 50)
DEFAULT_DISCOUNT_POOL_SIZE = 5
DISCOUNT_REWARD_POINTS = {10: 60, 20: 120, 30: 180, 40: 240, 50: 300}


def register_user(db: dict[str, Any], user: Any) -> dict[str, Any]:
    uid = str(user.id)
    record = db.setdefault("users", {}).setdefault(uid, {})
    record.update({
        "id": int(user.id),
        "username": user.username or "",
        "first_name": user.first_name or "",
        "last_name": user.last_name or "",
        "last_seen_at": utc_iso(),
    })
    record.setdefault("created_at", utc_iso())
    db.setdefault("user_points", {}).setdefault(uid, 0)
    return record


def add_points(db: dict[str, Any], user_id: int | str, amount: int, reason: str) -> int:
    uid = str(user_id)
    points = db.setdefault("user_points", {})
    points[uid] = max(0, int(points.get(uid, 0)) + int(amount))
    db.setdefault("point_history", []).append({
        "user_id": uid,
        "amount": int(amount),
        "reason": reason,
        "created_at": utc_iso(),
    })
    db["point_history"] = db["point_history"][-2000:]
    return points[uid]


def audit(db: dict[str, Any], admin_id: int | str, action: str, details: str = "") -> None:
    db.setdefault("admin_logs", []).append({
        "admin_id": str(admin_id),
        "action": action,
        "details": details,
        "created_at": utc_iso(),
    })
    db["admin_logs"] = db["admin_logs"][-1000:]


def generate_code(length: int = 10) -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def create_discount(
    db: dict[str, Any],
    percent: int,
    *,
    assigned_to: int | str | None = None,
    expires_days: int = 30,
    code: str | None = None,
    source: str = "manual",
    pool: bool = False,
) -> dict[str, Any]:
    if not 1 <= int(percent) <= 100:
        raise ValueError("درصد تخفیف نامعتبر است")
    all_codes = db.setdefault("discount_codes", {})
    candidate = (code or generate_code()).upper()
    while candidate in all_codes:
        candidate = generate_code()
    item = {
        "code": candidate,
        "percent": int(percent),
        "status": "active",
        "assigned_to": str(assigned_to or ""),
        "expires_at": utc_iso(utc_now() + timedelta(days=max(1, int(expires_days)))),
        "reserved_order_id": None,
        "created_at": utc_iso(),
        "used_at": None,
        "used_by": "",
        "source": str(source or "manual"),
        "pool": bool(pool),
        "assigned_at": utc_iso() if assigned_to is not None else None,
    }
    all_codes[candidate] = item
    return item



def normalize_discount_tier(percent: int | str) -> int:
    try:
        value = int(percent)
    except (TypeError, ValueError) as exc:
        raise ValueError("دسته تخفیف نامعتبر است") from exc
    if value not in DISCOUNT_TIERS:
        raise ValueError("دسته تخفیف باید یکی از ۱۰، ۲۰، ۳۰، ۴۰ یا ۵۰ درصد باشد")
    return value


def _discount_is_expired(item: dict[str, Any]) -> bool:
    expiry = parse_dt(item.get("expires_at"))
    return bool(expiry and expiry <= utc_now())


def discount_pool_items(db: dict[str, Any], percent: int | str) -> list[dict[str, Any]]:
    tier = normalize_discount_tier(percent)
    result: list[dict[str, Any]] = []
    for item in db.setdefault("discount_codes", {}).values():
        if not isinstance(item, dict) or int(item.get("percent", 0) or 0) != tier:
            continue
        if item.get("status") == "active" and _discount_is_expired(item):
            item["status"] = "disabled"
        if item.get("status") != "active":
            continue
        if str(item.get("assigned_to") or ""):
            continue
        if not bool(item.get("pool")):
            continue
        result.append(item)
    result.sort(key=lambda row: str(row.get("created_at") or ""))
    return result


def discount_stock_snapshot(db: dict[str, Any]) -> dict[int, int]:
    return {tier: len(discount_pool_items(db, tier)) for tier in DISCOUNT_TIERS}


def ensure_discount_reward_items(db: dict[str, Any]) -> list[dict[str, Any]]:
    settings = db.setdefault("settings", {})
    source = settings.get("rewardItems", [])
    existing = [item for item in source if isinstance(item, dict)] if isinstance(source, list) else []
    tier_items: dict[int, dict[str, Any]] = {}
    non_discount: list[dict[str, Any]] = []
    max_id = 0
    for item in existing:
        try:
            max_id = max(max_id, int(item.get("id", 0) or 0))
        except (TypeError, ValueError):
            pass
        try:
            discount = int(item.get("discountPct", 0) or 0)
        except (TypeError, ValueError):
            discount = 0
        if discount <= 0:
            non_discount.append(dict(item))
            continue
        if discount in DISCOUNT_TIERS and discount not in tier_items:
            normalized = dict(item)
            normalized["discountPct"] = discount
            normalized["name"] = f"کد تخفیف {discount}٪ اشتراک"
            try:
                points = int(normalized.get("points", DISCOUNT_REWARD_POINTS[discount]) or DISCOUNT_REWARD_POINTS[discount])
            except (TypeError, ValueError):
                points = DISCOUNT_REWARD_POINTS[discount]
            normalized["points"] = max(1, points)
            tier_items[discount] = normalized

    for tier in DISCOUNT_TIERS:
        if tier in tier_items:
            continue
        max_id += 1
        tier_items[tier] = {
            "id": max_id,
            "name": f"کد تخفیف {tier}٪ اشتراک",
            "points": DISCOUNT_REWARD_POINTS[tier],
            "discountPct": tier,
        }

    used_ids: set[int] = set()
    normalized_items: list[dict[str, Any]] = []
    for item in [tier_items[tier] for tier in DISCOUNT_TIERS] + non_discount:
        try:
            item_id = int(item.get("id", 0) or 0)
        except (TypeError, ValueError):
            item_id = 0
        if item_id <= 0 or item_id in used_ids:
            max_id += 1
            item_id = max_id
        item["id"] = item_id
        used_ids.add(item_id)
        normalized_items.append(item)
    settings["rewardItems"] = normalized_items
    return normalized_items


def refill_discount_pool(
    db: dict[str, Any],
    percent: int | str,
    *,
    count: int = DEFAULT_DISCOUNT_POOL_SIZE,
    expires_days: int = 90,
) -> list[dict[str, Any]]:
    tier = normalize_discount_tier(percent)
    amount = max(1, min(100, int(count)))
    created = [
        create_discount(
            db,
            tier,
            expires_days=expires_days,
            source="stock",
            pool=True,
        )
        for _ in range(amount)
    ]
    return created


def ensure_discount_system(
    db: dict[str, Any],
    *,
    target_per_tier: int = DEFAULT_DISCOUNT_POOL_SIZE,
) -> dict[int, int]:
    ensure_discount_reward_items(db)
    settings = db.setdefault("settings", {})
    system = settings.setdefault("discountSystem", {})
    if not bool(system.get("initialized")):
        target = max(1, min(50, int(target_per_tier)))
        for tier in DISCOUNT_TIERS:
            missing = target - len(discount_pool_items(db, tier))
            if missing > 0:
                refill_discount_pool(db, tier, count=missing)
        system.update({"initialized": True, "initial_stock": target, "initialized_at": utc_iso()})
    return discount_stock_snapshot(db)


def assign_discount_from_pool(
    db: dict[str, Any],
    percent: int | str,
    user_id: int | str,
    *,
    issued_via: str = "admin",
    allow_auto_create: bool = True,
) -> tuple[dict[str, Any], bool]:
    tier = normalize_discount_tier(percent)
    uid = str(user_id).strip()
    if not uid.isdigit() or int(uid) <= 0:
        raise ValueError("شناسه کاربر نامعتبر است")
    available = discount_pool_items(db, tier)
    auto_created = False
    if available:
        item = available[0]
        item["assigned_to"] = uid
        item["assigned_at"] = utc_iso()
        item["source"] = str(item.get("source") or "stock")
    elif allow_auto_create:
        item = create_discount(
            db,
            tier,
            assigned_to=uid,
            expires_days=90,
            source=f"auto:{issued_via}",
            pool=True,
        )
        auto_created = True
    else:
        raise ValueError(f"موجودی کد {tier}٪ تمام شده است")
    item["issued_via"] = issued_via
    db.setdefault("discount_history", []).append(
        {
            "action": "issued",
            "code": item["code"],
            "percent": tier,
            "user_id": uid,
            "issued_via": issued_via,
            "auto_created": auto_created,
            "created_at": utc_iso(),
        }
    )
    db["discount_history"] = db["discount_history"][-2000:]
    return item, auto_created


def return_discount_to_pool(db: dict[str, Any], code: str, user_id: int | str) -> bool:
    item = db.get("discount_codes", {}).get(str(code).strip().upper())
    if not isinstance(item, dict):
        return False
    if item.get("status") != "active" or str(item.get("assigned_to") or "") != str(user_id):
        return False
    if not bool(item.get("pool")):
        return False
    item["assigned_to"] = ""
    item["assigned_at"] = None
    item["issued_via"] = None
    db.setdefault("discount_history", []).append(
        {
            "action": "returned_to_pool",
            "code": item["code"],
            "percent": int(item.get("percent", 0) or 0),
            "user_id": str(user_id),
            "created_at": utc_iso(),
        }
    )
    db["discount_history"] = db["discount_history"][-2000:]
    return True


def resolve_registered_user_id(db: dict[str, Any], value: str) -> int:
    raw = str(value or "").strip()
    if raw.startswith("@"):
        raw = raw[1:]
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    username = raw.casefold()
    if not username:
        raise ValueError("آیدی عددی یا نام کاربری را وارد کنید")
    for uid, user in db.get("users", {}).items():
        if not isinstance(user, dict):
            continue
        if str(user.get("username") or "").strip().lstrip("@").casefold() == username:
            return int(uid)
    raise ValueError("این نام کاربری در ربات پیدا نشد؛ کاربر باید حداقل یک‌بار /start را زده باشد")

def validate_discount(db: dict[str, Any], code: str, user_id: int | str) -> tuple[bool, str, dict[str, Any] | None]:
    item = db.get("discount_codes", {}).get(str(code).strip().upper())
    if not item:
        return False, "کد تخفیف پیدا نشد.", None
    if item.get("status") != "active":
        return False, "این کد تخفیف فعال نیست.", None
    assigned = str(item.get("assigned_to") or "")
    if bool(item.get("pool")) and not assigned:
        return False, "این کد هنوز برای کاربری صادر نشده است.", None
    if assigned and assigned != str(user_id):
        return False, "این کد برای کاربر دیگری صادر شده است.", None
    expiry = parse_dt(item.get("expires_at"))
    if expiry and expiry <= utc_now():
        item["status"] = "disabled"
        return False, "مهلت استفاده از این کد تمام شده است.", None
    return True, "OK", item


def reserve_discount(item: dict[str, Any], order_id: str) -> None:
    item["status"] = "reserved"
    item["reserved_order_id"] = order_id


def release_discount(db: dict[str, Any], order: dict[str, Any]) -> None:
    code = str(order.get("coupon") or "").upper()
    item = db.get("discount_codes", {}).get(code)
    if item and item.get("status") == "reserved" and item.get("reserved_order_id") == order.get("order_id"):
        item["status"] = "active"
        item["reserved_order_id"] = None


def consume_discount(db: dict[str, Any], order: dict[str, Any]) -> None:
    code = str(order.get("coupon") or "").upper()
    item = db.get("discount_codes", {}).get(code)
    if not item:
        return
    if item.get("reserved_order_id") not in {None, order.get("order_id")}:
        raise ValueError("کد تخفیف توسط سفارش دیگری رزرو شده است")
    item.update({
        "status": "used",
        "reserved_order_id": None,
        "used_at": utc_iso(),
        "used_by": str(order.get("user_id")),
    })



def payment_settings_ready(db: dict[str, Any]) -> bool:
    settings = db.get("vip_settings", {})
    if not isinstance(settings, dict):
        return False
    try:
        price = int(settings.get("price", 0) or 0)
        days = int(settings.get("duration_days", 0) or 0)
    except (TypeError, ValueError):
        return False
    card_digits = "".join(ch for ch in str(settings.get("card_number") or "") if ch.isdigit())
    owner = str(settings.get("owner_name") or "").strip()
    return price > 0 and days > 0 and len(card_digits) == 16 and 2 <= len(owner) <= 100


def projected_vip_expiry(db: dict[str, Any], user_id: int | str, days: int) -> datetime:
    current = db.setdefault("vip_users", {}).get(str(user_id), {})
    current_expiry = parse_dt(current.get("expires_at")) if isinstance(current, dict) else None
    start = current_expiry if current_expiry and current_expiry > utc_now() else utc_now()
    return start + timedelta(days=max(1, int(days)))


def find_vip_order(db: dict[str, Any], order_id: str) -> dict[str, Any] | None:
    return next(
        (item for item in db.get("vip_orders", []) if isinstance(item, dict) and item.get("order_id") == order_id),
        None,
    )


def claim_vip_order_approval(db: dict[str, Any], order_id: str, admin_id: int | str) -> dict[str, Any] | None:
    order = find_vip_order(db, order_id)
    if not order or order.get("status") != "pending":
        return None
    order.update(
        {
            "status": "approving",
            "processing_by": str(admin_id),
            "processing_started_at": utc_iso(),
            "processing_invite_link": None,
            "approval_last_error": None,
        }
    )
    return dict(order)


def store_vip_order_processing_invite(
    db: dict[str, Any],
    order_id: str,
    admin_id: int | str,
    invite_link: str,
) -> bool:
    order = find_vip_order(db, order_id)
    if (
        not order
        or order.get("status") != "approving"
        or str(order.get("processing_by")) != str(admin_id)
    ):
        return False
    order["processing_invite_link"] = str(invite_link)
    order["processing_invite_created_at"] = utc_iso()
    return True


def release_vip_order_approval(db: dict[str, Any], order_id: str, admin_id: int | str, error: str) -> None:
    order = find_vip_order(db, order_id)
    if not order:
        return
    if order.get("status") == "approving" and str(order.get("processing_by")) == str(admin_id):
        order.update(
            {
                "status": "pending",
                "processing_by": None,
                "processing_started_at": None,
                "processing_invite_link": None,
                "processing_invite_created_at": None,
                "approval_last_error": str(error)[:500],
                "approval_last_failed_at": utc_iso(),
            }
        )


def stale_vip_order_claims(db: dict[str, Any]) -> list[dict[str, Any]]:
    cutoff = utc_now() - timedelta(minutes=15)
    rows: list[dict[str, Any]] = []
    for order in db.get("vip_orders", []):
        if not isinstance(order, dict) or order.get("status") != "approving":
            continue
        started = parse_dt(order.get("processing_started_at"))
        if started is None or started <= cutoff:
            rows.append(dict(order))
    return rows


def recover_stale_order_claim(db: dict[str, Any], order_id: str, error: str = "") -> bool:
    order = find_vip_order(db, order_id)
    if not order or order.get("status") != "approving":
        return False
    started = parse_dt(order.get("processing_started_at"))
    cutoff = utc_now() - timedelta(minutes=15)
    if started is not None and started > cutoff:
        return False
    order.update(
        {
            "status": "pending",
            "processing_by": None,
            "processing_started_at": None,
            "processing_invite_link": None,
            "processing_invite_created_at": None,
            "processing_recovered_at": utc_iso(),
            "approval_last_error": (error or "stale approval claim recovered automatically")[:500],
            "approval_last_failed_at": utc_iso(),
            "admin_notified_at": None,
        }
    )
    return True


def finalize_vip_order_approval(
    db: dict[str, Any],
    order_id: str,
    admin_id: int | str,
    invite_link: str,
    expires_at: datetime,
) -> dict[str, Any] | None:
    order = find_vip_order(db, order_id)
    if not order or order.get("status") != "approving" or str(order.get("processing_by")) != str(admin_id):
        return None
    if not str(invite_link).startswith(("https://t.me/", "https://telegram.me/", "tg://")):
        raise ValueError("لینک دعوت معتبر ساخته نشده است")
    if expires_at <= utc_now():
        raise ValueError("تاریخ پایان VIP باید در آینده باشد")
    duration_days = int(db.get("vip_settings", {}).get("duration_days", 30) or 30)
    # Recalculate against the latest committed VIP state so a concurrent manual
    # extension cannot be overwritten by an older projected timestamp.
    effective_expiry = max(expires_at, projected_vip_expiry(db, order["user_id"], duration_days))
    vip = activate_vip(
        db,
        order["user_id"],
        duration_days,
        invite_link=invite_link,
        source_order_id=order_id,
        fixed_expires_at=effective_expiry,
    )
    consume_discount(db, order)
    order.update(
        {
            "status": "approved",
            "approved_at": utc_iso(),
            "approved_by": int(admin_id),
            "expires_at": vip["expires_at"],
            "invite_link": invite_link,
            "processing_by": None,
            "processing_started_at": None,
            "processing_invite_link": None,
            "processing_invite_created_at": None,
            "user_notified_at": None,
            "user_notification_attempts": 0,
            "user_notification_next_retry_at": None,
        }
    )
    audit(db, admin_id, "approve_vip", order_id)
    return dict(order)

def activate_vip(
    db: dict[str, Any],
    user_id: int | str,
    days: int,
    *,
    invite_link: str | None = None,
    source_order_id: str | None = None,
    fixed_expires_at: datetime | None = None,
) -> dict[str, Any]:
    uid = str(user_id)
    current = db.setdefault("vip_users", {}).get(uid, {})
    expires_at = fixed_expires_at or projected_vip_expiry(db, uid, days)
    record = {
        "status": "active",
        "expires_at": utc_iso(expires_at),
        "invite_link": invite_link or current.get("invite_link"),
        "source_order_id": source_order_id or current.get("source_order_id"),
        "updated_at": utc_iso(),
        "channel_removed_at": None,
        "channel_removal_status": None,
        "channel_removal_phase": None,
        "channel_removal_attempts": 0,
        "channel_removal_next_retry_at": None,
        "channel_removal_last_error": None,
    }
    db["vip_users"][uid] = record
    return record


def vip_record(db: dict[str, Any], user_id: int | str) -> dict[str, Any] | None:
    return db.get("vip_users", {}).get(str(user_id))


def is_vip(db: dict[str, Any], user_id: int | str) -> bool:
    record = vip_record(db, user_id)
    if not record or record.get("status") != "active":
        return False
    expiry = parse_dt(record.get("expires_at"))
    return bool(expiry and expiry > utc_now())


def expire_vips(db: dict[str, Any]) -> list[int]:
    """Mark expired records and return removals that are due for processing.

    Expired users remain retryable until the Telegram channel removal completes.
    Invalid/missing expiry values are treated as expired rather than granting
    accidental indefinite access.
    """
    due: list[int] = []
    now = utc_now()
    for uid, record in db.setdefault("vip_users", {}).items():
        status = str(record.get("status") or "")
        expiry = parse_dt(record.get("expires_at"))

        if status == "active" and (expiry is None or expiry <= now):
            record.update({
                "status": "expired",
                "updated_at": utc_iso(now),
                "channel_removal_status": "pending",
                "channel_removal_phase": record.get("channel_removal_phase") or "ban",
                "channel_removal_next_retry_at": None,
            })
            status = "expired"

        if status != "expired" or record.get("channel_removed_at"):
            continue
        retry_at = parse_dt(record.get("channel_removal_next_retry_at"))
        if retry_at and retry_at > now:
            continue
        record.setdefault("channel_removal_status", "pending")
        record.setdefault("channel_removal_phase", "ban")
        try:
            due.append(int(uid))
        except ValueError:
            record["channel_removal_status"] = "invalid_user_id"
    return due


def mark_vip_removal_phase(db: dict[str, Any], user_id: int | str, phase: str) -> None:
    record = db.get("vip_users", {}).get(str(user_id))
    if not record:
        return
    record.update({
        "channel_removal_status": "processing",
        "channel_removal_phase": phase,
        "updated_at": utc_iso(),
    })


def mark_vip_removal_failed(db: dict[str, Any], user_id: int | str, error: str) -> None:
    record = db.get("vip_users", {}).get(str(user_id))
    if not record:
        return
    attempts = int(record.get("channel_removal_attempts", 0)) + 1
    delay_minutes = min(24 * 60, 5 * (2 ** min(attempts - 1, 8)))
    record.update({
        "channel_removal_status": "retry",
        "channel_removal_attempts": attempts,
        "channel_removal_next_retry_at": utc_iso(utc_now() + timedelta(minutes=delay_minutes)),
        "channel_removal_last_error": str(error)[:500],
        "updated_at": utc_iso(),
    })


def mark_vip_removed(db: dict[str, Any], user_id: int | str) -> None:
    record = db.get("vip_users", {}).get(str(user_id))
    if not record:
        return
    record.update({
        "channel_removed_at": utc_iso(),
        "channel_removal_status": "done",
        "channel_removal_phase": "done",
        "channel_removal_next_retry_at": None,
        "channel_removal_last_error": None,
        "updated_at": utc_iso(),
    })


def complete_mission(db: dict[str, Any], user_id: int | str, mission: dict[str, Any]) -> bool:
    uid = str(user_id)
    mid = str(mission.get("id"))
    completed = db.setdefault("user_missions", {}).setdefault(uid, {})
    if completed.get(mid, {}).get("completed"):
        return False
    reward = int(mission.get("reward", 0))
    completed[mid] = {"completed": True, "completed_at": utc_iso(), "reward": reward}
    if reward:
        add_points(db, uid, reward, f"mission:{mid}")
    return True


def record_event(db: dict[str, Any], user_id: int | str, event: str) -> list[dict[str, Any]]:
    awarded: list[dict[str, Any]] = []
    for mission in db.get("missions", []):
        if mission.get("event") != event or event == "manual":
            continue
        if complete_mission(db, user_id, mission):
            awarded.append(mission)
    return awarded


def apply_referral(db: dict[str, Any], new_user_id: int, code: str) -> tuple[bool, str, int | None]:
    uid = str(new_user_id)
    user = db.setdefault("users", {}).setdefault(uid, {"id": new_user_id})
    if user.get("referred_by"):
        return False, "این کاربر قبلاً معرف داشته است.", None

    owner_uid: str | None = None
    owner_data: dict[str, Any] | None = None
    for candidate_uid, data in db.setdefault("user_referrals", {}).items():
        if str(data.get("code", "")).upper() == code.strip().upper():
            owner_uid, owner_data = str(candidate_uid), data
            break
    if not owner_uid or owner_data is None:
        return False, "کد معرف معتبر نیست.", None
    if owner_uid == uid:
        return False, "نمی‌توانی معرف خودت باشی.", None

    invited = owner_data.setdefault("invited", [])
    if uid in invited:
        return False, "این دعوت قبلاً ثبت شده است.", int(owner_uid)
    invited.append(uid)
    user["referred_by"] = owner_uid
    user["referred_at"] = utc_iso()

    previous_batches = int(owner_data.get("awarded_batches", 0))
    current_batches = len(invited) // SETTINGS.referral_batch_size
    if current_batches > previous_batches:
        delta = (current_batches - previous_batches) * SETTINGS.referral_batch_points
        add_points(db, owner_uid, delta, "referral")
        owner_data["awarded_batches"] = current_batches
    owner_data["points_awarded"] = int(owner_data.get("awarded_batches", 0)) * SETTINGS.referral_batch_points
    return True, "دعوت ثبت شد.", int(owner_uid)


def ensure_referral(db: dict[str, Any], user_id: int | str) -> dict[str, Any]:
    uid = str(user_id)
    refs = db.setdefault("user_referrals", {})
    if uid not in refs:
        code = generate_code(7)
        used = {str(x.get("code", "")).upper() for x in refs.values()}
        while code in used:
            code = generate_code(7)
        refs[uid] = {"code": code, "invited": [], "awarded_batches": 0, "points_awarded": 0}
    return refs[uid]


def create_reward_request(db: dict[str, Any], user_id: int | str, item: dict[str, Any]) -> dict[str, Any]:
    request = {
        "id": next_id(db, "reward_request"),
        "user_id": str(user_id),
        "reward_id": int(item["id"]),
        "reward_name": item["name"],
        "status": "pending",
        "created_at": utc_iso(),
    }
    db.setdefault("reward_requests", []).append(request)
    return request
