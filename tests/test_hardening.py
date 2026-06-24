from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, ImageDraw
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ConversationHandler

import bot
import scripts.preflight as preflight
from core.db import DatabaseLoadError, JsonStore, migrate_db
from core.domain import (
    claim_vip_order_approval,
    finalize_vip_order_approval,
    payment_settings_ready,
    recover_stale_order_claim,
    stale_vip_order_claims,
    store_vip_order_processing_invite,
)
from core.heartbeat import heartbeat_age_seconds, read_heartbeat, write_heartbeat
from core.utils import parse_dt, utc_iso, utc_now
from modules.calculator import calculate_position_size
from modules.contest import (
    mark_deadline_notification_result,
    refresh_all_contests,
    start_price_contest,
)
from modules.signal import normalize_signal_risk, validate_signal_targets
from modules.signal_image import _exact_symbol_layout

ROOT = Path(__file__).resolve().parents[1]


def fresh_db() -> dict:
    return migrate_db({})


def test_database_corruption_fails_closed_and_keeps_original_file(tmp_path) -> None:
    path = tmp_path / "database.json"
    original = '{"settings": []}'
    path.write_text(original, encoding="utf-8")
    store = JsonStore(path, tmp_path / "backups")

    with pytest.raises(DatabaseLoadError):
        store._read()

    assert path.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_preflight_http_error_never_leaks_token(monkeypatch) -> None:
    secret = "123456789:TOP_SECRET_TOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    monkeypatch.setattr(preflight, "SETTINGS", replace(preflight.SETTINGS, bot_token=secret))

    class Response:
        status_code = 401

        @staticmethod
        def json() -> dict:
            return {"ok": False, "description": "Unauthorized"}

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @staticmethod
        def post(*args, **kwargs):
            return Response()

    monkeypatch.setattr(httpx, "Client", Client)
    with pytest.raises(RuntimeError) as caught:
        preflight._telegram_call("getMe")
    assert secret not in str(caught.value)
    assert "TOP_SECRET" not in str(caught.value)


def test_signal_targets_must_be_unique_and_strictly_ordered() -> None:
    validate_signal_targets("100", ["110", "120", "130"], "buy")
    validate_signal_targets("100", ["90", "80", "70"], "sell")
    with pytest.raises(ValueError, match="تکراری"):
        validate_signal_targets("100", ["110", "110"], "buy")
    with pytest.raises(ValueError, match="صعودی"):
        validate_signal_targets("100", ["120", "110"], "buy")
    with pytest.raises(ValueError, match="نزولی"):
        validate_signal_targets("100", ["80", "90"], "sell")


def test_signal_risk_and_calculator_reject_extreme_values() -> None:
    assert normalize_signal_risk("1.2500%") == "1.25"
    with pytest.raises(ValueError):
        normalize_signal_risk("20.0001")
    with pytest.raises(ValueError, match="موجودی"):
        calculate_position_size("EURUSD", "1e30", "1", "1.1", "1.09", "1.1")
    with pytest.raises(ValueError, match="قیمت"):
        calculate_position_size("EURUSD", "10000", "1", "1e30", "1", "1")


def test_maximum_wide_symbol_is_preserved_exactly() -> None:
    image = Image.new("RGB", (1080, 400))
    draw = ImageDraw.Draw(image)
    symbol = "W" * 24
    lines, _ = _exact_symbol_layout(draw, symbol, 560)
    assert "".join(lines) == symbol
    assert "…" not in "".join(lines)


def test_order_claim_tracks_temporary_invite_and_recovers_safely() -> None:
    db = fresh_db()
    db["vip_orders"].append({"order_id": "ORDER1", "user_id": 7, "status": "pending"})
    claimed = claim_vip_order_approval(db, "ORDER1", 99)
    assert claimed and claimed["status"] == "approving"
    assert store_vip_order_processing_invite(db, "ORDER1", 99, "https://t.me/+temporary")
    order = db["vip_orders"][0]
    order["processing_started_at"] = utc_iso(utc_now() - timedelta(minutes=16))
    assert stale_vip_order_claims(db)[0]["processing_invite_link"] == "https://t.me/+temporary"
    assert recover_stale_order_claim(db, "ORDER1", "recovered")
    assert order["status"] == "pending"
    assert order["processing_invite_link"] is None


def test_final_approval_preserves_concurrent_extension() -> None:
    db = fresh_db()
    db["vip_settings"]["duration_days"] = 30
    db["vip_users"]["7"] = {
        "status": "active",
        "expires_at": utc_iso(utc_now() + timedelta(days=60)),
    }
    db["vip_orders"].append({"order_id": "ORDER2", "user_id": 7, "status": "pending", "coupon": ""})
    assert claim_vip_order_approval(db, "ORDER2", 99)
    initial_projection = utc_now() + timedelta(days=30)
    result = finalize_vip_order_approval(
        db,
        "ORDER2",
        99,
        "https://t.me/+validinvite",
        initial_projection,
    )
    assert result
    expiry = parse_dt(result["expires_at"])
    assert expiry and expiry > utc_now() + timedelta(days=89)


def test_payment_settings_are_disabled_until_real_card_is_configured() -> None:
    db = fresh_db()
    assert not payment_settings_ready(db)
    db["vip_settings"].update(
        {
            "price": 100_000,
            "duration_days": 30,
            "card_number": "6037-9912-3456-7890",
            "owner_name": "Test Owner",
        }
    )
    assert payment_settings_ready(db)


def test_deadline_notification_retries_only_after_failed_delivery_window() -> None:
    db = fresh_db()
    contest = start_price_contest(db, "XAUUSD", 60)
    contest["ends_at"] = utc_iso(utc_now() - timedelta(seconds=1))
    candidates = refresh_all_contests(db)
    assert len(candidates) == 1
    mark_deadline_notification_result(db, "price", contest["id"], success=False, error="offline")
    assert refresh_all_contests(db) == []
    contest["deadline_notification_next_retry_at"] = utc_iso(utc_now() - timedelta(seconds=1))
    assert len(refresh_all_contests(db)) == 1
    mark_deadline_notification_result(db, "price", contest["id"], success=True)
    assert refresh_all_contests(db) == []


def test_heartbeat_roundtrip_and_age(tmp_path) -> None:
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, status="running", details={"test": True})
    payload = read_heartbeat(path)
    assert payload["status"] == "running"
    assert payload["pid"] == os.getpid()
    assert heartbeat_age_seconds(path) < 5
    assert path.stat().st_mode & 0o777 == 0o600


def test_conversation_back_buttons_are_registered(monkeypatch) -> None:
    monkeypatch.setattr(
        bot,
        "SETTINGS",
        replace(
            bot.SETTINGS,
            bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijk",
            admin_ids=(1,),
            public_channel_id=-1001111111111,
            private_channel_id=-1002222222222,
        ),
    )
    application = bot.build_application()
    conversations = [
        handler
        for handlers in application.handlers.values()
        for handler in handlers
        if isinstance(handler, ConversationHandler)
    ]

    def patterns(conversation: ConversationHandler, attr: str) -> set[str]:
        return {
            getattr(handler.pattern, "pattern", str(handler.pattern))
            for handler in getattr(conversation, attr)
            if isinstance(handler, CallbackQueryHandler)
        }

    by_entry = {next(iter(patterns(conv, "entry_points")), ""): conv for conv in conversations}
    calc = by_entry["^u_calc$"]
    signal = by_entry["^a_signal$"]
    vip_settings = by_entry["^a_vip_settings$"]
    assert "^u_calc$" in patterns(calc, "fallbacks") and calc.allow_reentry
    assert "^a_signal$" in patterns(signal, "fallbacks") and signal.allow_reentry
    assert "^a_vip_settings$" in patterns(vip_settings, "fallbacks") and vip_settings.allow_reentry


def test_stale_approval_job_revokes_temporary_invite(monkeypatch) -> None:
    db = fresh_db()
    db["vip_orders"].append(
        {
            "order_id": "STALE1",
            "user_id": 7,
            "status": "approving",
            "processing_by": "99",
            "processing_started_at": utc_iso(utc_now() - timedelta(minutes=20)),
            "processing_invite_link": "https://t.me/+stale",
            "receipt_file_id": None,
            "price": 100,
        }
    )

    class FakeBot:
        def __init__(self):
            self.revoked: list[str] = []

        async def revoke_chat_invite_link(self, *, chat_id, invite_link):
            self.revoked.append(invite_link)

        async def send_message(self, *args, **kwargs):
            return None

    fake = FakeBot()
    monkeypatch.setattr(bot, "SETTINGS", replace(bot.SETTINGS, admin_ids=(1,), private_channel_id=-1002222222222))
    monkeypatch.setattr(bot, "with_db", lambda fn: fn(db))
    asyncio.run(bot.check_order_notifications(SimpleNamespace(bot=fake)))
    assert fake.revoked == ["https://t.me/+stale"]
    assert db["vip_orders"][0]["status"] == "pending"
    assert db["vip_orders"][0]["processing_invite_link"] is None


def test_manual_vip_extension_does_not_commit_when_channel_access_fails(monkeypatch) -> None:
    calls = {"db": 0}

    class Query:
        data = "vip_days:30"
        from_user = SimpleNamespace(id=1)

        async def answer(self, *args, **kwargs):
            return None

    update = SimpleNamespace(callback_query=Query())
    context = SimpleNamespace(user_data={"vip_extend_uid": "7", "vip_extend_all": False}, bot=SimpleNamespace())
    snapshot = fresh_db()
    snapshot["users"]["7"] = {"id": 7}

    async def allowed(_update):
        return True

    async def fail_access(*args, **kwargs):
        raise TelegramError("temporary")

    async def fake_edit(*args, **kwargs):
        return None

    monkeypatch.setattr(bot, "require_admin", allowed)
    monkeypatch.setattr(bot, "load_db", lambda: snapshot)
    monkeypatch.setattr(bot, "restore_vip_channel_access", fail_access)
    monkeypatch.setattr(bot, "edit", fake_edit)
    monkeypatch.setattr(bot, "with_db", lambda fn: calls.__setitem__("db", calls["db"] + 1))

    asyncio.run(bot.vip_extend_days(update, context))
    assert calls["db"] == 0
    assert "7" not in snapshot["vip_users"]


def test_deployment_hardening_and_webapp_have_no_unsafe_defaults() -> None:
    bot_service = (ROOT / "systemd/vordex-bot.service").read_text(encoding="utf-8")
    installer = (ROOT / "scripts/install-systemd.sh").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    webapp = (ROOT / "webapp/index.html").read_text(encoding="utf-8")
    database = json.loads((ROOT / "data/database.json").read_text(encoding="utf-8"))

    assert "PrivateDevices=true" in bot_service
    assert "ProtectKernelModules=true" in bot_service
    assert "chown -R root:root" in installer
    assert "chown -R \"$SERVICE_USER:$SERVICE_USER\" \"$APP_DIR/data\" \"$APP_DIR/logs\"" in installer
    assert "scripts/healthcheck.py" in dockerfile
    assert 'data-bot-username="VordexFX_bot"' not in webapp
    assert database["vip_settings"]["card_number"] == ""
    assert database["discount_codes"] == {}

@pytest.mark.parametrize(
    "payload",
    [
        {"users": []},
        {"user_points": []},
        {"vip_orders": [{"order_id": "BAD", "user_id": 7, "status": "pending", "price": "oops"}]},
        {"vip_orders": [{"order_id": "BAD", "user_id": 7, "status": "mystery", "price": 10}]},
    ],
)
def test_database_validation_rejects_runtime_crash_shapes(payload) -> None:
    from core.db import validate_database_payload

    with pytest.raises((TypeError, ValueError, AttributeError)):
        validate_database_payload(payload)


def test_admin_approval_is_atomic_and_activates_only_with_invite(monkeypatch) -> None:
    db = fresh_db()
    db["vip_settings"].update({"duration_days": 30})
    db["vip_orders"].append(
        {
            "order_id": "APPROVE1",
            "user_id": 7,
            "status": "pending",
            "coupon": "",
            "price": 100,
            "base_price": 100,
            "discount_percent": 0,
        }
    )

    class Query:
        data = "approve:APPROVE1"
        from_user = SimpleNamespace(id=99)
        message = SimpleNamespace(photo=[], text="order", text_html="order")

        async def answer(self, *args, **kwargs):
            return None

    class FakeBot:
        async def send_message(self, *args, **kwargs):
            return None

        async def revoke_chat_invite_link(self, *args, **kwargs):
            raise AssertionError("successful approval must not revoke its invite")

    async def allowed(_update):
        return True

    async def access(*args, **kwargs):
        return "https://t.me/+approved-link"

    async def marked(*args, **kwargs):
        return None

    monkeypatch.setattr(bot, "require_admin", allowed)
    monkeypatch.setattr(bot, "load_db", lambda: db)
    monkeypatch.setattr(bot, "with_db", lambda fn: fn(db))
    monkeypatch.setattr(bot, "restore_vip_channel_access", access)
    monkeypatch.setattr(bot, "mark_callback_message", marked)

    update = SimpleNamespace(callback_query=Query())
    context = SimpleNamespace(bot=FakeBot())
    asyncio.run(bot.admin_approve(update, context))

    order = db["vip_orders"][0]
    assert order["status"] == "approved"
    assert order["invite_link"] == "https://t.me/+approved-link"
    assert db["vip_users"]["7"]["status"] == "active"
    assert db["vip_users"]["7"]["invite_link"] == "https://t.me/+approved-link"


def test_admin_approval_failure_leaves_order_pending_and_vip_inactive(monkeypatch) -> None:
    db = fresh_db()
    db["vip_orders"].append(
        {
            "order_id": "APPROVE2",
            "user_id": 8,
            "status": "pending",
            "coupon": "",
            "price": 100,
            "base_price": 100,
            "discount_percent": 0,
        }
    )

    class Query:
        data = "approve:APPROVE2"
        from_user = SimpleNamespace(id=99)
        message = SimpleNamespace(photo=[], text="order", text_html="order")

        async def answer(self, *args, **kwargs):
            return None

    async def allowed(_update):
        return True

    async def fail_access(*args, **kwargs):
        raise TelegramError("channel unavailable")

    async def marked(*args, **kwargs):
        return None

    monkeypatch.setattr(bot, "require_admin", allowed)
    monkeypatch.setattr(bot, "load_db", lambda: db)
    monkeypatch.setattr(bot, "with_db", lambda fn: fn(db))
    monkeypatch.setattr(bot, "restore_vip_channel_access", fail_access)
    monkeypatch.setattr(bot, "mark_callback_message", marked)

    asyncio.run(bot.admin_approve(SimpleNamespace(callback_query=Query()), SimpleNamespace(bot=SimpleNamespace())))
    assert db["vip_orders"][0]["status"] == "pending"
    assert "8" not in db["vip_users"]


def test_post_init_registers_all_runtime_watchdogs(monkeypatch, tmp_path) -> None:
    jobs: list[str] = []

    class Queue:
        def run_repeating(self, callback, *, interval, first, name):
            jobs.append(name)

    class FakeBot:
        async def set_my_commands(self, commands):
            assert commands

        async def get_me(self):
            return SimpleNamespace(username="VordexFX_bot")

    app = SimpleNamespace(job_queue=Queue(), bot=FakeBot())
    monkeypatch.setattr(bot, "load_db", lambda: fresh_db())
    monkeypatch.setattr(bot, "write_heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(bot, "SETTINGS", replace(bot.SETTINGS, heartbeat_file=tmp_path / "heartbeat.json"))
    asyncio.run(bot.post_init(app))
    assert set(jobs) == {
        "application-heartbeat",
        "vip-expiry-check",
        "contest-deadline-check",
        "order-notification-retry",
        "personal-price-alerts",
    }


def test_all_conversations_allow_safe_reentry(monkeypatch) -> None:
    monkeypatch.setattr(
        bot,
        "SETTINGS",
        replace(
            bot.SETTINGS,
            bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijk",
            admin_ids=(1,),
            public_channel_id=-1001111111111,
            private_channel_id=-1002222222222,
        ),
    )
    application = bot.build_application()
    conversations = [
        handler
        for handlers in application.handlers.values()
        for handler in handlers
        if isinstance(handler, ConversationHandler)
    ]
    assert conversations
    assert all(conversation.allow_reentry for conversation in conversations)


def test_back_menu_callback_ends_active_conversation(monkeypatch) -> None:
    class FakeQuery:
        def __init__(self) -> None:
            self.from_user = SimpleNamespace(id=99)

        async def answer(self, *args, **kwargs) -> None:
            return None

    async def fake_edit(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(bot, "edit", fake_edit)
    monkeypatch.setattr(bot, "register_current_user", lambda update: None)
    monkeypatch.setattr(bot, "load_db", lambda: {"vip_settings": {}, "vip_users": {}, "vip_orders": []})
    monkeypatch.setattr(bot, "is_vip", lambda db, uid: False)
    update = SimpleNamespace(callback_query=FakeQuery(), effective_user=SimpleNamespace(id=99))
    result = asyncio.run(bot.u_vip(update, SimpleNamespace()))
    assert result == ConversationHandler.END


def test_unknown_stale_button_recovers_to_live_menu(monkeypatch) -> None:
    calls: list[str] = []

    async def fake_u_vip(update, context) -> int:
        calls.append("u_vip")
        return ConversationHandler.END

    class FakeQuery:
        data = "buy_has_coupon"

    monkeypatch.setattr(bot, "u_vip", fake_u_vip)
    context = SimpleNamespace(user_data={"buy_coupon": "OLD"})
    update = SimpleNamespace(callback_query=FakeQuery())
    asyncio.run(bot.unknown_callback(update, context))
    assert calls == ["u_vip"]
    assert context.user_data == {}
