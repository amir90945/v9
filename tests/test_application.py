from __future__ import annotations

from dataclasses import replace

import bot


def test_application_builds_without_network(monkeypatch) -> None:
    monkeypatch.setattr(
        bot,
        "SETTINGS",
        replace(
            bot.SETTINGS,
            bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijk",
            admin_ids=(1,),
            public_channel_id=-1001,
            private_channel_id=-1002,
        ),
    )
    application = bot.build_application()
    assert application.bot.token == "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijk"
    assert len(application.handlers) > 0


def test_settings_validation_rejects_placeholder_values() -> None:
    from dataclasses import replace

    import pytest

    with pytest.raises(RuntimeError):
        replace(
            bot.SETTINGS,
            bot_token="CHANGE_ME",
            admin_ids=(),
            public_channel_id=0,
            private_channel_id=0,
        ).validate()


def test_settings_validation_accepts_deployment_shape() -> None:
    from dataclasses import replace

    replace(
        bot.SETTINGS,
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijk",
        admin_ids=(123456789,),
        public_channel_id=-1001111111111,
        private_channel_id=-1002222222222,
        webapp_url="https://app.example.com",
        timezone="Asia/Tehran",
    ).validate()
