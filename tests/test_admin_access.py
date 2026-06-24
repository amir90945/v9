from __future__ import annotations

from dataclasses import replace

import bot
from core.db import migrate_db
from modules.admin_access import (
    PERMISSION_EDUCATION,
    PERMISSION_SIGNALS,
    has_permission,
    is_any_admin,
    remove_delegated_admin,
    toggle_permission,
    upsert_delegated_admin,
)


def test_delegated_admin_permissions_are_independent(monkeypatch) -> None:
    monkeypatch.setattr(bot, "SETTINGS", replace(bot.SETTINGS, admin_ids=(1,)))
    # admin_access uses config.is_admin; patch the source-of-truth tuple there too.
    import config

    monkeypatch.setattr(config, "SETTINGS", replace(config.SETTINGS, admin_ids=(1,)))
    db = migrate_db({})

    upsert_delegated_admin(db, 200, [PERMISSION_SIGNALS], 1)
    assert is_any_admin(db, 200)
    assert has_permission(db, 200, PERMISSION_SIGNALS)
    assert not has_permission(db, 200, PERMISSION_EDUCATION)

    toggle_permission(db, 200, PERMISSION_EDUCATION, 1)
    assert has_permission(db, 200, PERMISSION_SIGNALS)
    assert has_permission(db, 200, PERMISSION_EDUCATION)

    toggle_permission(db, 200, PERMISSION_SIGNALS, 1)
    assert not has_permission(db, 200, PERMISSION_SIGNALS)
    assert has_permission(db, 200, PERMISSION_EDUCATION)


def test_delegated_admin_removal_revokes_all_access(monkeypatch) -> None:
    import config

    monkeypatch.setattr(config, "SETTINGS", replace(config.SETTINGS, admin_ids=(1,)))
    db = migrate_db({})
    upsert_delegated_admin(db, 300, [PERMISSION_SIGNALS, PERMISSION_EDUCATION], 1)
    assert remove_delegated_admin(db, 300)
    assert not is_any_admin(db, 300)
    assert not has_permission(db, 300, PERMISSION_SIGNALS)


def test_primary_admin_cannot_be_added_as_limited(monkeypatch) -> None:
    import pytest

    import config

    monkeypatch.setattr(config, "SETTINGS", replace(config.SETTINGS, admin_ids=(10,)))
    db = migrate_db({})
    with pytest.raises(ValueError, match="ادمین اصلی"):
        upsert_delegated_admin(db, 10, [PERMISSION_SIGNALS], 10)


def test_limited_admin_menu_contains_only_granted_sections(monkeypatch) -> None:
    db = migrate_db({})
    db["delegated_admins"]["500"] = {
        "user_id": 500,
        "permissions": [PERMISSION_SIGNALS],
        "active": True,
        "created_by": "1",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    monkeypatch.setattr(bot, "load_db", lambda: db)
    monkeypatch.setattr(bot, "is_admin", lambda _uid: False)

    callbacks = {
        button.callback_data
        for row in bot.admin_menu(500)
        for button in row
        if button.callback_data
    }
    assert "a_signal" in callbacks
    assert "a_signal_results" in callbacks
    assert "a_edu" not in callbacks
    assert "a_pending" not in callbacks
    assert "a_admins" not in callbacks
