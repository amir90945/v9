from __future__ import annotations

import csv
import io
import secrets
from datetime import timedelta
from typing import Any

from core.db import next_id
from core.utils import parse_dt, utc_iso, utc_now

ALERT_ASSETS = {"dollar": "دلار آزاد", "tether": "تتر", "gold18": "طلای ۱۸ عیار"}
SIGNAL_RESULTS = {"target": "تارگت", "stop": "استاپ", "cancelled": "کنسل‌شده"}


def record_user_reward(
    db: dict[str, Any],
    user_id: int | str,
    title: str,
    *,
    reward_type: str,
    detail: str = "",
    source: str = "system",
    status: str = "delivered",
    reference_id: str | int | None = None,
) -> dict[str, Any]:
    item = {
        "id": next_id(db, "user_reward"),
        "user_id": str(user_id),
        "title": str(title)[:200],
        "type": str(reward_type)[:40],
        "detail": str(detail)[:1000],
        "source": str(source)[:80],
        "status": status if status in {"pending", "delivered", "cancelled"} else "delivered",
        "reference_id": str(reference_id or ""),
        "created_at": utc_iso(),
        "delivered_at": utc_iso() if status == "delivered" else None,
    }
    db.setdefault("user_rewards", []).append(item)
    db["user_rewards"] = db["user_rewards"][-5000:]
    return item


def rewards_for_user(db: dict[str, Any], user_id: int | str, *, limit: int = 50) -> list[dict[str, Any]]:
    uid = str(user_id)
    rows = [row for row in db.get("user_rewards", []) if isinstance(row, dict) and str(row.get("user_id")) == uid]
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return rows[: max(1, limit)]


def update_reward_status(db: dict[str, Any], reference_id: str | int, status: str) -> None:
    ref = str(reference_id)
    for row in reversed(db.get("user_rewards", [])):
        if isinstance(row, dict) and str(row.get("reference_id") or "") == ref:
            row["status"] = status
            if status == "delivered":
                row["delivered_at"] = utc_iso()
            return


def set_reward_points(db: dict[str, Any], reward_id: int | str, points: int) -> dict[str, Any]:
    value = int(points)
    if value < 1 or value > 1_000_000:
        raise ValueError("امتیاز جایزه باید بین ۱ تا ۱٬۰۰۰٬۰۰۰ باشد")
    target = int(reward_id)
    for item in db.setdefault("settings", {}).setdefault("rewardItems", []):
        if isinstance(item, dict) and int(item.get("id", 0) or 0) == target:
            item["points"] = value
            item["updated_at"] = utc_iso()
            return item
    raise ValueError("جایزه پیدا نشد")


def create_price_alert(
    db: dict[str, Any],
    user_id: int | str,
    asset: str,
    condition: str,
    target_price: float,
) -> dict[str, Any]:
    if asset not in ALERT_ASSETS:
        raise ValueError("دارایی نامعتبر است")
    if condition not in {"above", "below"}:
        raise ValueError("شرط هشدار نامعتبر است")
    price = float(target_price)
    if price <= 0:
        raise ValueError("قیمت هدف باید بیشتر از صفر باشد")
    uid = str(user_id)
    active_count = sum(
        1
        for row in db.get("price_alerts", [])
        if isinstance(row, dict) and row.get("status") == "active" and str(row.get("user_id")) == uid
    )
    if active_count >= 20:
        raise ValueError("حداکثر ۲۰ هشدار فعال می‌توانید داشته باشید")
    alert = {
        "id": next_id(db, "price_alert"),
        "user_id": uid,
        "asset": asset,
        "condition": condition,
        "target_price": price,
        "status": "active",
        "created_at": utc_iso(),
        "triggered_at": None,
    }
    db.setdefault("price_alerts", []).append(alert)
    db["price_alerts"] = db["price_alerts"][-5000:]
    return alert


def user_price_alerts(db: dict[str, Any], user_id: int | str, *, active_only: bool = False) -> list[dict[str, Any]]:
    uid = str(user_id)
    rows = [row for row in db.get("price_alerts", []) if isinstance(row, dict) and str(row.get("user_id")) == uid]
    if active_only:
        rows = [row for row in rows if row.get("status") == "active"]
    rows.sort(key=lambda row: int(row.get("id", 0)), reverse=True)
    return rows


def delete_price_alert(db: dict[str, Any], user_id: int | str, alert_id: int | str) -> bool:
    uid = str(user_id)
    target = int(alert_id)
    for row in db.get("price_alerts", []):
        if isinstance(row, dict) and int(row.get("id", 0) or 0) == target and str(row.get("user_id")) == uid:
            row["status"] = "disabled"
            row["disabled_at"] = utc_iso()
            return True
    return False


def triggered_price_alerts(db: dict[str, Any], prices: dict[str, float]) -> list[dict[str, Any]]:
    triggered: list[dict[str, Any]] = []
    for row in db.get("price_alerts", []):
        if not isinstance(row, dict) or row.get("status") != "active":
            continue
        current = prices.get(str(row.get("asset")))
        if current is None:
            continue
        target = float(row.get("target_price", 0) or 0)
        condition = row.get("condition")
        hit = current >= target if condition == "above" else current <= target
        if hit:
            row["status"] = "triggered"
            row["triggered_at"] = utc_iso()
            row["trigger_price"] = current
            triggered.append(dict(row))
    return triggered


def find_registered_user(db: dict[str, Any], value: str) -> tuple[str, dict[str, Any]]:
    raw = str(value or "").strip().lstrip("@")
    if raw.isdigit() and raw in db.get("users", {}):
        return raw, db["users"][raw]
    needle = raw.casefold()
    for uid, user in db.get("users", {}).items():
        if isinstance(user, dict) and str(user.get("username") or "").lstrip("@").casefold() == needle:
            return str(uid), user
    raise ValueError("کاربر در دیتابیس پیدا نشد")


def set_user_ban(db: dict[str, Any], user_id: int | str, *, days: int | None, reason: str, admin_id: int | str) -> dict[str, Any]:
    uid = str(user_id)
    if uid not in db.get("users", {}):
        raise ValueError("کاربر پیدا نشد")
    expires_at = None if days is None else utc_iso(utc_now() + timedelta(days=max(1, int(days))))
    record = {
        "user_id": uid,
        "status": "active",
        "reason": str(reason or "بدون توضیح")[:500],
        "expires_at": expires_at,
        "admin_id": str(admin_id),
        "created_at": utc_iso(),
    }
    db.setdefault("user_bans", {})[uid] = record
    return record


def unban_user(db: dict[str, Any], user_id: int | str) -> bool:
    return db.setdefault("user_bans", {}).pop(str(user_id), None) is not None


def active_ban(db: dict[str, Any], user_id: int | str) -> dict[str, Any] | None:
    row = db.get("user_bans", {}).get(str(user_id))
    if not isinstance(row, dict) or row.get("status") != "active":
        return None
    expiry = parse_dt(row.get("expires_at"))
    if expiry and expiry <= utc_now():
        row["status"] = "expired"
        return None
    return row


def user_segments(db: dict[str, Any], segment: str) -> list[int]:
    users = db.get("users", {})
    now = utc_now()
    winners = {
        str(row.get("user_id") or row.get("uid"))
        for row in db.get("user_rewards", [])
        if isinstance(row, dict) and row.get("source", "").startswith("contest")
    }
    result: list[int] = []
    for uid, user in users.items():
        if not str(uid).isdigit() or active_ban(db, uid):
            continue
        if segment == "vip" and str(uid) not in db.get("vip_users", {}):
            continue
        if segment == "normal" and str(uid) in db.get("vip_users", {}):
            continue
        if segment == "inactive":
            last_seen = parse_dt(user.get("last_seen_at")) if isinstance(user, dict) else None
            if last_seen and (now - last_seen).days < 30:
                continue
        if segment == "winners" and str(uid) not in winners:
            continue
        result.append(int(uid))
    return result


def random_reward_recipients(db: dict[str, Any], count: int) -> list[int]:
    eligible = user_segments(db, "all")
    amount = max(1, min(int(count), len(eligible))) if eligible else 0
    return secrets.SystemRandom().sample(eligible, amount) if amount else []


def register_signal_record(db: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    record = dict(payload)
    record.setdefault("id", next_id(db, "signal"))
    record.setdefault("status", "open")
    record.setdefault("result_at", None)
    record.setdefault("created_at", utc_iso())
    db.setdefault("signals", []).append(record)
    db["signals"] = db["signals"][-3000:]
    return record


def set_signal_result(db: dict[str, Any], signal_id: int | str, result: str, admin_id: int | str) -> dict[str, Any]:
    if result not in SIGNAL_RESULTS:
        raise ValueError("نتیجه سیگنال نامعتبر است")
    target = int(signal_id)
    for row in reversed(db.get("signals", [])):
        if isinstance(row, dict) and int(row.get("id", 0) or 0) == target:
            if row.get("status") != "open":
                raise ValueError("نتیجه این سیگنال قبلاً ثبت شده است")
            row["status"] = result
            row["result_at"] = utc_iso()
            row["result_admin_id"] = str(admin_id)
            return row
    raise ValueError("سیگنال پیدا نشد")


def signal_channel_stats(db: dict[str, Any], channel: str) -> dict[str, int]:
    if channel not in {"public", "private"}:
        raise ValueError("کانال نامعتبر است")
    rows = []
    for row in db.get("signals", []):
        if not isinstance(row, dict):
            continue
        delivered = row.get("delivered_channels")
        if isinstance(delivered, list):
            if channel in delivered:
                rows.append(row)
        elif row.get("target") in {channel, "both"}:
            rows.append(row)
    return {
        "total": len(rows),
        "open": sum(1 for row in rows if row.get("status", "open") == "open"),
        "target": sum(1 for row in rows if row.get("status") == "target"),
        "stop": sum(1 for row in rows if row.get("status") == "stop"),
        "cancelled": sum(1 for row in rows if row.get("status") == "cancelled"),
    }


def users_csv(db: dict[str, Any]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["user_id", "username", "first_name", "last_name", "points", "vip", "created_at", "last_seen_at", "banned"])
    for uid, user in sorted(db.get("users", {}).items(), key=lambda pair: int(pair[0]) if str(pair[0]).isdigit() else 0):
        user = user if isinstance(user, dict) else {}
        writer.writerow([
            uid,
            user.get("username", ""),
            user.get("first_name", ""),
            user.get("last_name", ""),
            db.get("user_points", {}).get(str(uid), 0),
            "yes" if str(uid) in db.get("vip_users", {}) else "no",
            user.get("created_at", ""),
            user.get("last_seen_at", ""),
            "yes" if active_ban(db, uid) else "no",
        ])
    return output.getvalue().encode("utf-8-sig")


def transactions_csv(db: dict[str, Any]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["type", "id", "user_id", "status", "amount_or_detail", "created_at"])
    for row in db.get("vip_orders", []):
        if isinstance(row, dict):
            writer.writerow(["vip_order", row.get("order_id"), row.get("user_id"), row.get("status"), row.get("price"), row.get("created_at")])
    for row in db.get("user_rewards", []):
        if isinstance(row, dict):
            writer.writerow(["reward", row.get("id"), row.get("user_id"), row.get("status"), row.get("title"), row.get("created_at")])
    for row in db.get("point_history", []):
        if isinstance(row, dict):
            writer.writerow(["points", "", row.get("user_id"), "done", row.get("amount"), row.get("created_at")])
    return output.getvalue().encode("utf-8-sig")
