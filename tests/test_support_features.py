from __future__ import annotations

import pytest

from core.db import migrate_db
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
from modules.support import (
    append_ticket_message,
    create_faq,
    create_ticket,
    delete_faq,
    find_faq,
    set_ticket_status,
    user_tickets,
)


def fresh_db() -> dict:
    return migrate_db({})


def test_ticket_lifecycle_and_user_ownership() -> None:
    db = fresh_db()
    ticket = create_ticket(db, 101, "مشکل پرداخت دارم")
    assert ticket["id"] == 1
    assert ticket["status"] == "open"
    append_ticket_message(db, ticket["id"], "admin", 999, "بررسی شد")
    append_ticket_message(db, ticket["id"], "user", 101, "ممنون")
    with pytest.raises(PermissionError):
        append_ticket_message(db, ticket["id"], "user", 202, "دسترسی غیرمجاز")
    closed = set_ticket_status(db, ticket["id"], "closed")
    assert closed["status"] == "closed"
    with pytest.raises(ValueError):
        append_ticket_message(db, ticket["id"], "user", 101, "بعد از بسته شدن")
    assert user_tickets(db, 101)[0]["id"] == ticket["id"]


def test_faq_admin_storage_uses_stable_ids() -> None:
    db = fresh_db()
    first = create_faq(db, "چطور VIP بخرم؟", "از منوی خرید VIP استفاده کنید.")
    second = create_faq(db, "چطور تیکت بزنم؟", "از بخش پشتیبانی استفاده کنید.")
    assert first["id"] != second["id"]
    assert find_faq(db, second["id"])["q"] == "چطور تیکت بزنم؟"
    assert delete_faq(db, first["id"])["id"] == first["id"]
    assert find_faq(db, first["id"]) is None


def test_legacy_faq_and_ticket_migrate_without_data_loss() -> None:
    db = migrate_db(
        {
            "faq": [{"q": "سؤال", "a": "پاسخ"}],
            "tickets": [{"user_id": 55, "message": "پیام قدیمی", "status": "open"}],
        }
    )
    assert db["faq"][0]["id"] > 0
    assert db["tickets"][0]["user_id"] == "55"
    assert db["tickets"][0]["messages"][0]["text"] == "پیام قدیمی"


def test_admin_defined_contest_rewards_are_applied() -> None:
    db = fresh_db()
    price = start_price_contest(db, "XAUUSD", 60, reward_points=12)
    add_price_guess(db, 1, 2400)
    _, price_results = end_price_contest(db, 2400)
    assert price["reward_points"] == 12
    assert price_results[0]["points"] == 12

    chart = start_chart_contest(db, "جهت؟", None, 60, reward_points=9)
    add_chart_answer(db, 2, "UP")
    _, winners = end_chart_contest(db, "UP")
    assert chart["reward_points"] == 9
    assert winners == ["2"]

    candle = start_candle_contest(db, 60, {1: 20, 2: 7, 3: 2})
    add_candle_guess(db, 3, 100)
    add_candle_guess(db, 4, 102)
    add_candle_guess(db, 5, 104)
    _, candle_results = end_candle_contest(db, 100)
    assert candle["reward_by_rank"] == {"1": 20, "2": 7, "3": 2}
    assert [row["points"] for row in candle_results[:3]] == [20, 7, 2]
