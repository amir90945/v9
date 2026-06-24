#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import SETTINGS  # noqa: E402
from core.db import validate_database_payload  # noqa: E402
from core.domain import payment_settings_ready  # noqa: E402


def _assert_writable(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    fd, probe = tempfile.mkstemp(prefix=".vordex-write-", dir=directory)
    try:
        os.write(fd, b"ok")
        os.fsync(fd)
    finally:
        os.close(fd)
        Path(probe).unlink(missing_ok=True)


def _telegram_call(method: str, payload: dict | None = None) -> dict:
    """Call Telegram without ever including the bot token in an exception."""
    import httpx

    url = f"https://api.telegram.org/bot{SETTINGS.bot_token}/{method}"
    try:
        with httpx.Client(timeout=SETTINGS.request_timeout_seconds) as client:
            response = client.post(url, json=payload or {})
            try:
                data = response.json()
            except (ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Telegram {method} returned an invalid response") from exc
            if response.status_code >= 400:
                description = str(data.get("description") or "request rejected")[:200]
                raise RuntimeError(f"Telegram {method} failed with HTTP {response.status_code}: {description}")
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"Telegram {method} timed out") from exc
    except httpx.RequestError as exc:
        raise RuntimeError(f"Telegram {method} network error ({exc.__class__.__name__})") from exc
    if not isinstance(data, dict) or not data.get("ok"):
        description = str(data.get("description") if isinstance(data, dict) else "unknown error")[:200]
        raise RuntimeError(f"Telegram {method} failed: {description}")
    result = data.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"Telegram {method} returned an unexpected result")
    return result


def _online_checks() -> list[str]:
    warnings: list[str] = []
    me = _telegram_call("getMe")
    actual_username = str(me.get("username") or "")
    if actual_username.lower() != SETTINGS.bot_username.lower():
        raise RuntimeError(f"BOT_USERNAME is @{SETTINGS.bot_username}, but token belongs to @{actual_username}")
    bot_id = int(me["id"])
    for label, chat_id in (
        ("PUBLIC_CHANNEL_ID", SETTINGS.public_channel_id),
        ("PRIVATE_CHANNEL_ID", SETTINGS.private_channel_id),
    ):
        member = _telegram_call("getChatMember", {"chat_id": chat_id, "user_id": bot_id})
        if member.get("status") not in {"administrator", "creator"}:
            raise RuntimeError(f"Bot is not administrator in {label}")
        if label == "PUBLIC_CHANNEL_ID" and member.get("can_post_messages") is False:
            raise RuntimeError("Bot cannot post messages in PUBLIC_CHANNEL_ID")
        if label == "PRIVATE_CHANNEL_ID":
            if member.get("can_invite_users") is False:
                raise RuntimeError("Bot cannot create invite links in PRIVATE_CHANNEL_ID")
            if member.get("can_restrict_members") is False:
                raise RuntimeError("Bot cannot remove expired users from PRIVATE_CHANNEL_ID")
    return warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--online", action="store_true", help="validate token and Telegram channel permissions")
    parser.add_argument(
        "--strict-payment",
        action="store_true",
        help="fail when VIP card/owner/price settings are not configured",
    )
    args = parser.parse_args()
    warnings: list[str] = []
    try:
        SETTINGS.validate()
        db: dict = {}
        if SETTINGS.db_file.exists():
            with SETTINGS.db_file.open("r", encoding="utf-8") as handle:
                raw = json.load(handle)
            db = validate_database_payload(raw)
        _assert_writable(SETTINGS.db_file.parent)
        _assert_writable(SETTINGS.log_dir)
        _assert_writable(SETTINGS.backup_dir)
        _assert_writable(SETTINGS.heartbeat_file.parent)
        if db and not payment_settings_ready(db):
            message = "VIP payment settings are incomplete; purchases stay disabled until configured in the admin panel"
            if args.strict_payment:
                raise RuntimeError(message)
            warnings.append(message)
        if args.online:
            warnings.extend(_online_checks())
    except Exception as exc:
        if not args.quiet:
            print(f"PREFLIGHT FAILED: {exc}", file=sys.stderr)
        return 1
    if not args.quiet:
        print("PREFLIGHT OK")
        for warning in warnings:
            print(f"WARNING: {warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
