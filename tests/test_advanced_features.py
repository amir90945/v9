from __future__ import annotations

from types import SimpleNamespace

from core.db import migrate_db
from modules.advanced_features import (
    active_ban,
    create_price_alert,
    record_user_reward,
    register_signal_record,
    rewards_for_user,
    set_reward_points,
    set_signal_result,
    set_user_ban,
    signal_channel_stats,
    transactions_csv,
    triggered_price_alerts,
    unban_user,
    user_price_alerts,
    user_segments,
    users_csv,
)


def fresh_db() -> dict:
    return migrate_db({})


def test_reward_ledger_and_admin_point_setting() -> None:
    db = fresh_db()
    reward = record_user_reward(
        db,
        10,
        "کد تخفیف ۲۰٪",
        reward_type="discount",
        detail="ABC123",
        source="test",
        reference_id="ABC123",
    )
    assert reward["id"] == 1
    assert rewards_for_user(db, 10)[0]["detail"] == "ABC123"
    item = set_reward_points(db, 1, 77)
    assert item["points"] == 77


def test_personal_price_alert_lifecycle() -> None:
    db = fresh_db()
    first = create_price_alert(db, 12, "tether", "above", 90_000)
    second = create_price_alert(db, 12, "gold18", "below", 4_000_000)
    assert len(user_price_alerts(db, 12, active_only=True)) == 2
    triggered = triggered_price_alerts(db, {"tether": 91_000, "gold18": 4_500_000})
    assert [row["id"] for row in triggered] == [first["id"]]
    assert second["status"] == "active"


def test_ban_and_user_segments() -> None:
    db = fresh_db()
    for uid in (1, 2, 3):
        db["users"][str(uid)] = {"id": uid, "username": f"u{uid}", "last_seen_at": "2020-01-01T00:00:00+00:00"}
    db["vip_users"]["2"] = {"status": "active", "expires_at": "2099-01-01T00:00:00+00:00"}
    set_user_ban(db, 3, days=None, reason="test", admin_id=99)
    assert active_ban(db, 3)
    assert user_segments(db, "vip") == [2]
    assert set(user_segments(db, "normal")) == {1}
    assert unban_user(db, 3)
    assert active_ban(db, 3) is None


def test_signal_result_and_separate_channel_stats() -> None:
    db = fresh_db()
    public = register_signal_record(db, {"symbol": "XAUUSD", "side": "buy", "target": "public"})
    both = register_signal_record(db, {"symbol": "BTCUSDT", "side": "sell", "target": "both"})
    set_signal_result(db, public["id"], "target", 1)
    set_signal_result(db, both["id"], "stop", 1)
    public_stats = signal_channel_stats(db, "public")
    private_stats = signal_channel_stats(db, "private")
    assert public_stats["total"] == 2
    assert public_stats["target"] == 1
    assert public_stats["stop"] == 1
    assert private_stats["total"] == 1
    assert private_stats["stop"] == 1


def test_csv_exports_include_users_and_rewards() -> None:
    db = fresh_db()
    user = SimpleNamespace(id=42, username="tester", first_name="Test", last_name="User")
    db["users"]["42"] = {
        "id": user.id,
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "created_at": "2026-01-01T00:00:00+00:00",
        "last_seen_at": "2026-01-01T00:00:00+00:00",
    }
    record_user_reward(db, 42, "هدیه", reward_type="manual")
    assert b"tester" in users_csv(db)
    assert "هدیه" in transactions_csv(db).decode("utf-8-sig")


def test_legacy_assigned_discount_is_visible_in_my_rewards() -> None:
    db = migrate_db(
        {
            "discount_codes": {
                "OLD20": {
                    "percent": 20,
                    "status": "active",
                    "assigned_to": "77",
                    "pool": True,
                }
            }
        }
    )
    rows = rewards_for_user(db, 77)
    assert rows
    assert rows[0]["detail"] == "OLD20"
    assert rows[0]["status"] == "delivered"


def test_signal_stats_use_actual_delivered_channels_when_available() -> None:
    db = fresh_db()
    public_only = register_signal_record(
        db,
        {
            "symbol": "XAUUSD",
            "side": "buy",
            "target": "both",
            "requested_channels": ["public", "private"],
            "delivered_channels": ["public"],
        },
    )
    set_signal_result(db, public_only["id"], "target", 1)
    assert signal_channel_stats(db, "public")["total"] == 1
    assert signal_channel_stats(db, "private")["total"] == 0
