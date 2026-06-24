from __future__ import annotations

from typing import Any

from core.db import next_id
from core.utils import utc_iso

MAX_TICKETS = 1000
MAX_OPEN_PER_USER = 3
MAX_MESSAGES_PER_TICKET = 100
MAX_MESSAGE_LENGTH = 4000
MAX_FAQS = 200


def _clean_text(value: Any, *, max_length: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("متن نمی‌تواند خالی باشد.")
    return text[:max_length]


def create_ticket(db: dict[str, Any], user_id: int | str, text: str, *, subject: str = "پشتیبانی") -> dict[str, Any]:
    uid = str(int(user_id))
    tickets = db.setdefault("tickets", [])
    open_count = sum(1 for item in tickets if isinstance(item, dict) and str(item.get("user_id")) == uid and item.get("status") == "open")
    if open_count >= MAX_OPEN_PER_USER:
        raise ValueError("حداکثر سه تیکت باز می‌توانید داشته باشید.")
    now = utc_iso()
    ticket = {
        "id": next_id(db, "ticket"),
        "user_id": uid,
        "subject": _clean_text(subject, max_length=200),
        "status": "open",
        "messages": [
            {
                "sender": "user",
                "sender_id": uid,
                "text": _clean_text(text, max_length=MAX_MESSAGE_LENGTH),
                "created_at": now,
            }
        ],
        "created_at": now,
        "updated_at": now,
        "closed_at": None,
    }
    tickets.append(ticket)
    db["tickets"] = tickets[-MAX_TICKETS:]
    return ticket


def find_ticket(db: dict[str, Any], ticket_id: int | str) -> dict[str, Any] | None:
    try:
        wanted = int(ticket_id)
    except (TypeError, ValueError):
        return None
    return next((item for item in db.get("tickets", []) if isinstance(item, dict) and int(item.get("id", 0) or 0) == wanted), None)


def append_ticket_message(
    db: dict[str, Any],
    ticket_id: int | str,
    sender: str,
    sender_id: int | str,
    text: str,
) -> dict[str, Any]:
    ticket = find_ticket(db, ticket_id)
    if not ticket:
        raise ValueError("تیکت پیدا نشد.")
    if ticket.get("status") != "open":
        raise ValueError("این تیکت بسته شده است.")
    sender_value = "admin" if str(sender).lower() == "admin" else "user"
    if sender_value == "user" and str(ticket.get("user_id")) != str(int(sender_id)):
        raise PermissionError("این تیکت متعلق به شما نیست.")
    now = utc_iso()
    messages = ticket.setdefault("messages", [])
    messages.append(
        {
            "sender": sender_value,
            "sender_id": str(int(sender_id)),
            "text": _clean_text(text, max_length=MAX_MESSAGE_LENGTH),
            "created_at": now,
        }
    )
    ticket["messages"] = messages[-MAX_MESSAGES_PER_TICKET:]
    ticket["updated_at"] = now
    return ticket


def set_ticket_status(db: dict[str, Any], ticket_id: int | str, status: str) -> dict[str, Any]:
    ticket = find_ticket(db, ticket_id)
    if not ticket:
        raise ValueError("تیکت پیدا نشد.")
    normalized = str(status).lower()
    if normalized not in {"open", "closed"}:
        raise ValueError("وضعیت تیکت نامعتبر است.")
    now = utc_iso()
    ticket["status"] = normalized
    ticket["updated_at"] = now
    ticket["closed_at"] = now if normalized == "closed" else None
    return ticket


def user_tickets(db: dict[str, Any], user_id: int | str) -> list[dict[str, Any]]:
    uid = str(int(user_id))
    rows = [item for item in db.get("tickets", []) if isinstance(item, dict) and str(item.get("user_id")) == uid]
    return sorted(rows, key=lambda item: (item.get("updated_at") or "", int(item.get("id", 0) or 0)), reverse=True)


def admin_tickets(db: dict[str, Any], *, status: str | None = None) -> list[dict[str, Any]]:
    rows = [item for item in db.get("tickets", []) if isinstance(item, dict)]
    if status:
        rows = [item for item in rows if item.get("status") == status]
    return sorted(rows, key=lambda item: (item.get("updated_at") or "", int(item.get("id", 0) or 0)), reverse=True)


def create_faq(db: dict[str, Any], question: str, answer: str) -> dict[str, Any]:
    faqs = db.setdefault("faq", [])
    if len(faqs) >= MAX_FAQS:
        raise ValueError("حداکثر تعداد سوالات متداول ثبت شده است.")
    now = utc_iso()
    item = {
        "id": next_id(db, "faq"),
        "q": _clean_text(question, max_length=300),
        "a": _clean_text(answer, max_length=4000),
        "created_at": now,
        "updated_at": now,
    }
    faqs.append(item)
    return item


def find_faq(db: dict[str, Any], faq_id: int | str) -> dict[str, Any] | None:
    try:
        wanted = int(faq_id)
    except (TypeError, ValueError):
        return None
    return next((item for item in db.get("faq", []) if isinstance(item, dict) and int(item.get("id", 0) or 0) == wanted), None)


def delete_faq(db: dict[str, Any], faq_id: int | str) -> dict[str, Any] | None:
    item = find_faq(db, faq_id)
    if not item:
        return None
    db["faq"] = [row for row in db.get("faq", []) if row is not item]
    return item
