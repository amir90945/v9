from __future__ import annotations

from datetime import timedelta

import pytest

from core.db import DEFAULT_DB, migrate_db
from core.domain import (
    activate_vip,
    apply_referral,
    consume_discount,
    create_discount,
    ensure_referral,
    is_vip,
    release_discount,
    reserve_discount,
    validate_discount,
)
from core.utils import parse_dt, utc_now
from modules.calculator import calculate_position_size
from modules.contest import (
    add_candle_guess,
    add_chart_answer,
    add_price_guess,
    end_candle_contest,
    end_chart_contest,
    end_price_contest,
    start_candle_contest,
    start_chart_contest,
    start_price_contest,
)


def fresh_db() -> dict:
    return migrate_db({})


def test_legacy_database_migrates_discount_and_vip() -> None:
    old = {
        "discount_codes": {"OFF10": 10},
        "discount_pools": {"20": [{"code": "POOL20", "used": False}]},
        "vip_users": {"12": {"expire": (utc_now() + timedelta(days=5)).isoformat()}},
    }
    db = migrate_db(old)
    assert db["schema_version"] >= 3
    assert db["discount_codes"]["OFF10"]["percent"] == 10
    assert db["discount_codes"]["POOL20"]["status"] == "active"
    assert db["discount_codes"]["POOL20"]["pool"] is True
    assert is_vip(db, 12)


def test_discount_reservation_release_and_consume() -> None:
    db = fresh_db()
    code = create_discount(db, 30, assigned_to=42)
    ok, _, item = validate_discount(db, code["code"], 42)
    assert ok and item
    reserve_discount(item, "ORDER1")
    assert item["status"] == "reserved"
    release_discount(db, {"order_id": "ORDER1", "coupon": code["code"]})
    assert item["status"] == "active"
    reserve_discount(item, "ORDER2")
    consume_discount(db, {"order_id": "ORDER2", "coupon": code["code"], "user_id": 42})
    assert item["status"] == "used"
    assert item["used_by"] == "42"


def test_assigned_discount_cannot_be_used_by_other_user() -> None:
    db = fresh_db()
    code = create_discount(db, 20, assigned_to=10)
    ok, message, _ = validate_discount(db, code["code"], 11)
    assert not ok
    assert "کاربر دیگری" in message


def test_vip_extension_starts_from_current_expiry() -> None:
    db = fresh_db()
    first = activate_vip(db, 5, 10)
    first_expiry = parse_dt(first["expires_at"])
    second = activate_vip(db, 5, 7)
    second_expiry = parse_dt(second["expires_at"])
    assert first_expiry and second_expiry
    assert 6.99 <= (second_expiry - first_expiry).total_seconds() / 86400 <= 7.01


@pytest.mark.parametrize(
    "symbol,entry,stop",
    [
        ("EURUSD", 1.1, 1.09),
        ("USDJPY", 155.0, 154.0),
        ("XAUUSD", 2400.0, 2390.0),
        ("XAGUSD", 30.0, 29.5),
        ("US100", 20000.0, 19950.0),
        ("BTCUSD", 100000.0, 99000.0),
    ],
)
def test_calculator_supports_menu_symbols(symbol: str, entry: float, stop: float) -> None:
    result = calculate_position_size(symbol, 10_000, 1, entry, stop, entry)
    assert result["raw_lot"] > 0
    assert result["lot"] >= 0


def test_price_contest_rejects_duplicate_and_scores_one_user_once() -> None:
    db = fresh_db()
    contest = start_price_contest(db, "XAUUSD", 60)
    assert add_price_guess(db, 1, 2400) == "OK"
    assert add_price_guess(db, 1, 2401) == "ALREADY"
    assert add_price_guess(db, 2, 2410) == "OK"
    _, results = end_price_contest(db, 2401)
    assert results[0]["uid"] == "1"
    assert db["user_points"]["1"] == 15  # 5 contest + 10 win mission
    assert db["user_points"].get("2", 0) == 0
    assert contest["status"] == "closed"


def test_chart_and_candle_contests_are_single_entry_per_user() -> None:
    db = fresh_db()
    start_chart_contest(db, "جهت؟", None, 60)
    assert add_chart_answer(db, 1, "UP") == "OK"
    assert add_chart_answer(db, 1, "DOWN") == "ALREADY"
    _, winners = end_chart_contest(db, "UP")
    assert winners == ["1"]

    start_candle_contest(db, 60)
    assert add_candle_guess(db, 1, 10) == "OK"
    assert add_candle_guess(db, 1, 11) == "ALREADY"
    assert add_candle_guess(db, 2, 12) == "OK"
    _, results = end_candle_contest(db, 10.5)
    assert len(results) == 2
    assert len({row["uid"] for row in results}) == 2


def test_referral_is_one_time_and_self_referral_is_rejected() -> None:
    db = fresh_db()
    owner = ensure_referral(db, 100)
    db.setdefault("users", {})["100"] = {"id": 100}
    ok, _, _ = apply_referral(db, 100, owner["code"])
    assert not ok

    ok, _, inviter = apply_referral(db, 101, owner["code"])
    assert ok and inviter == 100
    ok_again, _, _ = apply_referral(db, 101, owner["code"])
    assert not ok_again


def test_default_database_is_json_safe() -> None:
    import json

    json.dumps(DEFAULT_DB, ensure_ascii=False, allow_nan=False)


def test_copy_on_write_transaction_rolls_back_on_error(monkeypatch, tmp_path) -> None:
    import core.db as db_module

    store = db_module.JsonStore(tmp_path / "database.json", tmp_path / "backups")
    monkeypatch.setattr(db_module, "_STORE", store)
    db_module.reset_cache_for_tests()
    try:
        db_module.with_db(lambda db: db.setdefault("user_points", {}).update({"1": 10}))
        before = db_module.snapshot()

        def broken(db: dict) -> None:
            db["user_points"]["1"] = 999
            db["half_written"] = True
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            db_module.with_db(broken)

        assert db_module.snapshot() == before
        with store.path.open("r", encoding="utf-8") as handle:
            import json

            assert json.load(handle) == before
    finally:
        db_module.reset_cache_for_tests()


def test_calculator_exact_step_is_not_reduced_by_float_noise() -> None:
    result = calculate_position_size("EURUSD", 10_000, 1, 1.10, 1.09, 1.10)
    assert result["raw_lot"] == pytest.approx(0.1)
    assert result["lot"] == pytest.approx(0.1)


def test_full_legacy_migration_imports_supported_sections_and_newest_vip() -> None:
    now = utc_now()
    old = {
        "vip_users": {"7": {"expire": (now + timedelta(days=1)).isoformat()}},
        "subscriptions": {"7": {"end_date": (now + timedelta(days=30)).isoformat()}},
        "vip_orders": [
            {
                "order_id": "APPROVED-1",
                "user_id": "7",
                "status": "approved",
                "expires_at": (now + timedelta(days=20)).isoformat(),
            }
        ],
        "pending_payments": {
            "legacy": {"id": "PAY-1", "uid": 8, "amount": 100, "status": "waiting"}
        },
        "education": {
            "فارکس": [{"title": "درس قدیمی", "content": "متن", "premium": True}]
        },
        "referralLinks": {"9": {"code": "REF999", "users": ["10"]}},
        "settings": {"discountCodes": {"LEGACY15": {"percent": 15}}},
    }
    db = migrate_db(old)
    expiry = parse_dt(db["vip_users"]["7"]["expires_at"])
    assert expiry and expiry > now + timedelta(days=29)
    assert any(order["order_id"] == "PAY-1" and order["status"] == "pending" for order in db["vip_orders"])
    assert any(lesson["title"] == "درس قدیمی" and lesson["vip"] for lesson in db["lessons"])
    assert db["user_referrals"]["9"]["code"] == "REF999"
    assert db["discount_codes"]["LEGACY15"]["percent"] == 15


def test_expired_vip_removal_remains_retryable() -> None:
    from core.domain import (
        expire_vips,
        mark_vip_removal_failed,
        mark_vip_removal_phase,
        mark_vip_removed,
    )

    db = fresh_db()
    db["vip_users"]["12"] = {
        "status": "active",
        "expires_at": (utc_now() - timedelta(minutes=1)).isoformat(),
        "channel_removed_at": None,
    }
    assert expire_vips(db) == [12]
    assert db["vip_users"]["12"]["status"] == "expired"
    mark_vip_removal_failed(db, 12, "temporary")
    assert expire_vips(db) == []
    db["vip_users"]["12"]["channel_removal_next_retry_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
    assert expire_vips(db) == [12]
    mark_vip_removal_phase(db, 12, "unban")
    assert db["vip_users"]["12"]["channel_removal_phase"] == "unban"
    mark_vip_removed(db, 12)
    assert db["vip_users"]["12"]["channel_removal_status"] == "done"
    assert expire_vips(db) == []


def test_invalid_vip_expiry_is_treated_as_expired() -> None:
    from core.domain import expire_vips

    db = fresh_db()
    db["vip_users"]["21"] = {"status": "active", "expires_at": "broken", "channel_removed_at": None}
    assert expire_vips(db) == [21]
    assert db["vip_users"]["21"]["status"] == "expired"


def test_candle_ties_receive_same_rank_and_points() -> None:
    db = fresh_db()
    start_candle_contest(db, 60)
    assert add_candle_guess(db, 10, 9) == "OK"
    assert add_candle_guess(db, 20, 11) == "OK"
    assert add_candle_guess(db, 30, 14) == "OK"
    _, results = end_candle_contest(db, 10)
    by_uid = {row["uid"]: row for row in results}
    assert by_uid["10"]["rank"] == by_uid["20"]["rank"] == 1
    assert by_uid["10"]["points"] == by_uid["20"]["points"] == 5
    assert by_uid["30"]["rank"] == 3
    assert by_uid["30"]["points"] == 1


def test_contest_deadlines_refresh_once_and_history_is_kept() -> None:
    from modules.contest import refresh_all_contests

    db = fresh_db()
    price = start_price_contest(db, "XAUUSD", 1)
    price["ends_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
    chart = start_chart_contest(db, "جهت؟", None, 1)
    chart["ends_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
    changed = refresh_all_contests(db)
    assert {item["type"] for item in changed} == {"price", "chart"}
    assert refresh_all_contests(db) == []
    end_price_contest(db, 2400)
    end_chart_contest(db, "UP")
    assert {item["type"] for item in db["contest_history"]} >= {"price", "chart"}


def test_manual_mission_completion_is_one_time() -> None:
    from core.domain import complete_mission

    db = fresh_db()
    mission = {"id": 99, "title": "دستی", "reward": 7, "event": "manual"}
    db["missions"].append(mission)
    assert complete_mission(db, 5, mission)
    assert not complete_mission(db, 5, mission)
    assert db["user_points"]["5"] == 7


def test_vip_removal_resumes_from_unban_after_temporary_failure(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from telegram.error import TelegramError

    import modules.vip as vip_module

    db = fresh_db()
    db["vip_users"]["77"] = {
        "status": "active",
        "expires_at": (utc_now() - timedelta(minutes=1)).isoformat(),
        "channel_removed_at": None,
    }
    monkeypatch.setattr(vip_module, "with_db", lambda fn: fn(db))
    monkeypatch.setattr(vip_module, "load_db", lambda: db)

    class Bot:
        def __init__(self) -> None:
            self.bans = 0
            self.unbans = 0
            self.fail_unban = True

        async def ban_chat_member(self, **kwargs) -> None:
            self.bans += 1

        async def unban_chat_member(self, **kwargs) -> None:
            self.unbans += 1
            if self.fail_unban:
                raise TelegramError("temporary")

    bot = Bot()
    context = SimpleNamespace(bot=bot)
    asyncio.run(vip_module.check_expired_vips(context))
    record = db["vip_users"]["77"]
    assert record["channel_removal_phase"] == "unban"
    assert record["channel_removal_status"] == "retry"
    assert bot.bans == 1 and bot.unbans == 1

    record["channel_removal_next_retry_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
    bot.fail_unban = False
    asyncio.run(vip_module.check_expired_vips(context))
    assert record["channel_removal_status"] == "done"
    assert record["channel_removed_at"]
    assert bot.bans == 1  # ban was not repeated
    assert bot.unbans == 2


def test_restore_vip_access_creates_fresh_one_use_link() -> None:
    import asyncio
    from types import SimpleNamespace

    from modules.vip import restore_vip_channel_access

    class Bot:
        def __init__(self) -> None:
            self.unban_kwargs = None
            self.invite_kwargs = None

        async def unban_chat_member(self, **kwargs) -> None:
            self.unban_kwargs = kwargs

        async def create_chat_invite_link(self, **kwargs):
            self.invite_kwargs = kwargs
            return SimpleNamespace(invite_link="https://t.me/+fresh")

    bot = Bot()
    expiry = (utc_now() + timedelta(days=5)).isoformat()
    link = asyncio.run(restore_vip_channel_access(bot, 99, expiry))
    assert link == "https://t.me/+fresh"
    assert bot.unban_kwargs["only_if_banned"] is True
    assert bot.invite_kwargs["member_limit"] == 1
    assert bot.invite_kwargs["expire_date"] is not None


def test_starting_new_timed_contest_preserves_closed_history() -> None:
    db = fresh_db()
    old_chart = start_chart_contest(db, "قدیمی", None, 60)
    end_chart_contest(db, "UP")
    old_chart_id = old_chart["id"]
    start_chart_contest(db, "جدید", None, 60)
    assert any(item.get("id") == old_chart_id for item in db["contest_history"])

    old_candle = start_candle_contest(db, 60)
    end_candle_contest(db, 10)
    old_candle_id = old_candle["id"]
    start_candle_contest(db, 60)
    assert any(item.get("id") == old_candle_id for item in db["contest_history"])


def test_discount_system_creates_five_fixed_tiers_with_initial_stock() -> None:
    from core.domain import DISCOUNT_TIERS, ensure_discount_system

    db = fresh_db()
    stock = ensure_discount_system(db)
    assert tuple(stock) == DISCOUNT_TIERS
    assert stock == {10: 5, 20: 5, 30: 5, 40: 5, 50: 5}
    discounts = [int(item.get("discountPct", 0)) for item in db["settings"]["rewardItems"] if int(item.get("discountPct", 0)) > 0]
    assert discounts == [10, 20, 30, 40, 50]


def test_discount_pool_assignment_refill_and_return() -> None:
    from core.domain import (
        assign_discount_from_pool,
        discount_stock_snapshot,
        ensure_discount_system,
        refill_discount_pool,
        return_discount_to_pool,
    )

    db = fresh_db()
    ensure_discount_system(db)
    item, auto_created = assign_discount_from_pool(db, 30, 42, issued_via="test")
    assert not auto_created
    assert item["assigned_to"] == "42"
    assert item["percent"] == 30
    assert discount_stock_snapshot(db)[30] == 4
    assert return_discount_to_pool(db, item["code"], 42)
    assert discount_stock_snapshot(db)[30] == 5
    refill_discount_pool(db, 30, count=5)
    assert discount_stock_snapshot(db)[30] == 10


def test_discount_pool_auto_creates_when_reward_stock_is_empty() -> None:
    from core.domain import assign_discount_from_pool, discount_stock_snapshot

    db = fresh_db()
    item, auto_created = assign_discount_from_pool(db, 50, 99, issued_via="reward:5")
    assert auto_created
    assert item["assigned_to"] == "99"
    assert item["percent"] == 50
    assert discount_stock_snapshot(db)[50] == 0


def test_discount_user_resolution_accepts_numeric_id_and_registered_username() -> None:
    from core.domain import resolve_registered_user_id

    db = fresh_db()
    db["users"]["123"] = {"id": 123, "username": "MyUser"}
    assert resolve_registered_user_id(db, "123") == 123
    assert resolve_registered_user_id(db, "@myuser") == 123
    assert resolve_registered_user_id(db, "MYUSER") == 123
    with pytest.raises(ValueError, match="پیدا نشد"):
        resolve_registered_user_id(db, "unknown_user")


def test_discount_system_does_not_refill_consumed_stock_on_restart() -> None:
    from core.domain import assign_discount_from_pool, discount_stock_snapshot, ensure_discount_system

    db = fresh_db()
    ensure_discount_system(db)
    assign_discount_from_pool(db, 10, 77)
    assert discount_stock_snapshot(db)[10] == 4
    ensure_discount_system(db)
    assert discount_stock_snapshot(db)[10] == 4


def test_unassigned_pool_code_cannot_be_redeemed_directly() -> None:
    from core.domain import discount_pool_items, ensure_discount_system

    db = fresh_db()
    ensure_discount_system(db)
    code = discount_pool_items(db, 20)[0]["code"]
    ok, message, _ = validate_discount(db, code, 123)
    assert not ok
    assert "صادر نشده" in message
