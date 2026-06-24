from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from config import is_admin as is_primary_admin
from core.utils import utc_iso

PERMISSION_SIGNALS = "signals"
PERMISSION_EDUCATION = "education"
ALL_PERMISSIONS = (PERMISSION_SIGNALS, PERMISSION_EDUCATION)
PERMISSION_LABELS = {
    PERMISSION_SIGNALS: "ارسال و مدیریت سیگنال",
    PERMISSION_EDUCATION: "مدیریت آموزش",
}


def normalize_admin_id(user_id: int | str) -> str:
    try:
        value = int(str(user_id).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("آیدی ادمین باید فقط عدد باشد.") from exc
    if value <= 0:
        raise ValueError("آیدی ادمین باید یک عدد مثبت باشد.")
    return str(value)


def _clean_permissions(values: Iterable[Any]) -> list[str]:
    requested = {str(value).strip() for value in values}
    return [permission for permission in ALL_PERMISSIONS if permission in requested]


def normalize_delegated_admins(db: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = db.get("delegated_admins", {})
    if not isinstance(raw, dict):
        raw = {}
    normalized: dict[str, dict[str, Any]] = {}
    for raw_uid, raw_row in raw.items():
        try:
            uid = normalize_admin_id(raw_uid)
        except ValueError:
            continue
        if is_primary_admin(uid) or not isinstance(raw_row, dict):
            continue
        permissions = raw_row.get("permissions", [])
        if not isinstance(permissions, list):
            permissions = []
        normalized[uid] = {
            "user_id": int(uid),
            "permissions": _clean_permissions(permissions),
            "active": bool(raw_row.get("active", True)),
            "created_by": str(raw_row.get("created_by") or ""),
            "created_at": str(raw_row.get("created_at") or utc_iso()),
            "updated_at": str(raw_row.get("updated_at") or raw_row.get("created_at") or utc_iso()),
        }
    db["delegated_admins"] = normalized
    return normalized


def delegated_admins(db: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = db.get("delegated_admins", {})
    return raw if isinstance(raw, dict) else {}


def get_delegated_admin(db: dict[str, Any], user_id: int | str) -> dict[str, Any] | None:
    try:
        uid = normalize_admin_id(user_id)
    except ValueError:
        return None
    return delegated_admins(db).get(uid)


def is_any_admin(db: dict[str, Any], user_id: int | str) -> bool:
    if is_primary_admin(user_id):
        return True
    row = get_delegated_admin(db, user_id)
    return bool(row and row.get("active", True) and row.get("permissions"))


def has_permission(db: dict[str, Any], user_id: int | str, permission: str) -> bool:
    if is_primary_admin(user_id):
        return True
    if permission not in ALL_PERMISSIONS:
        return False
    row = get_delegated_admin(db, user_id)
    return bool(row and row.get("active", True) and permission in row.get("permissions", []))


def upsert_delegated_admin(
    db: dict[str, Any],
    user_id: int | str,
    permissions: Iterable[str],
    created_by: int | str,
) -> dict[str, Any]:
    uid = normalize_admin_id(user_id)
    if is_primary_admin(uid):
        raise ValueError("این آیدی از قبل ادمین اصلی است و نیازی به افزودن ندارد.")
    admins = delegated_admins(db)
    now = utc_iso()
    existing = admins.get(uid, {})
    row = {
        "user_id": int(uid),
        "permissions": _clean_permissions(permissions),
        "active": True,
        "created_by": str(existing.get("created_by") or created_by),
        "created_at": str(existing.get("created_at") or now),
        "updated_at": now,
    }
    admins[uid] = row
    return row


def toggle_permission(
    db: dict[str, Any],
    user_id: int | str,
    permission: str,
    changed_by: int | str,
) -> dict[str, Any]:
    if permission not in ALL_PERMISSIONS:
        raise ValueError("مجوز انتخاب‌شده معتبر نیست.")
    uid = normalize_admin_id(user_id)
    row = get_delegated_admin(db, uid)
    if row is None:
        row = upsert_delegated_admin(db, uid, [], changed_by)
    permissions = set(row.get("permissions", []))
    if permission in permissions:
        permissions.remove(permission)
    else:
        permissions.add(permission)
    return upsert_delegated_admin(db, uid, permissions, row.get("created_by") or changed_by)


def remove_delegated_admin(db: dict[str, Any], user_id: int | str) -> bool:
    uid = normalize_admin_id(user_id)
    if is_primary_admin(uid):
        raise ValueError("ادمین اصلی از داخل ربات قابل حذف نیست.")
    return delegated_admins(db).pop(uid, None) is not None
