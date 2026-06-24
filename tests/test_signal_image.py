from __future__ import annotations

import asyncio
import hashlib
import os
import threading

import pytest
from PIL import Image

from modules.signal import (
    create_signal,
    create_signal_async,
    normalize_signal_side,
    normalize_signal_symbol,
    validate_signal_levels,
    validate_signal_stop,
    validate_signal_targets,
)
from modules.signal_image import _instrument_visual, create_signal_image


def _digest(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def test_manual_symbol_is_normalized_and_keeps_broker_identity() -> None:
    assert normalize_signal_symbol(" nas100.cash ") == "nas100.cash"
    assert normalize_signal_symbol("BTC/USDT") == "BTC/USDT"
    with pytest.raises(ValueError):
        normalize_signal_symbol("XAU USD")


def test_instrument_badges_are_derived_from_actual_symbol() -> None:
    gold = _instrument_visual("XAUUSD")
    assert (gold.primary, gold.secondary, gold.category, gold.display) == ("XAU", "USD", "METAL", "XAUUSD")

    crypto = _instrument_visual("BTCUSDT")
    assert (crypto.primary, crypto.secondary, crypto.category) == ("BTC", "USDT", "CRYPTO")

    index = _instrument_visual("NAS100.cash")
    assert index.display == "NAS100.cash"
    assert index.primary == "NAS100"
    assert index.secondary is None
    assert index.category == "INDEX"


def test_direction_is_strict_and_never_falls_back_to_buy() -> None:
    assert normalize_signal_side("BUY") == "buy"
    assert normalize_signal_side("sell") == "sell"
    with pytest.raises(ValueError):
        normalize_signal_side("hold")
    with pytest.raises(ValueError):
        create_signal_image("XAUUSD", "2400", ["2410"], "2390", "hold")


def test_signal_levels_must_match_selected_direction() -> None:
    validate_signal_levels("2400", ["2410", "2420"], "2390", "buy")
    validate_signal_levels("2400", ["2390", "2380"], "2410", "sell")
    validate_signal_targets("2400", ["2410"], "buy")
    validate_signal_stop("2400", "2410", "sell")

    with pytest.raises(ValueError, match="BUY"):
        validate_signal_levels("2400", ["2410"], "2410", "buy")
    with pytest.raises(ValueError, match="SELL"):
        validate_signal_levels("2400", ["2410"], "2410", "sell")


def test_buy_and_sell_images_are_valid_and_visually_distinct() -> None:
    buy = create_signal_image("XAUUSD", "2400", ["2410", "2420"], "2390", "buy", "1", "@VordexFX")
    sell = create_signal_image("BTCUSDT", "100000", ["99000", "98000"], "101000", "sell", "1.5", "@VordexFX")
    try:
        with Image.open(buy) as image:
            assert image.format == "PNG"
            assert image.width == 1080
            assert image.height >= 1200
        with Image.open(sell) as image:
            assert image.format == "PNG"
            assert image.width == 1080
            assert image.height >= 1200
        assert _digest(buy) != _digest(sell)
    finally:
        os.remove(buy)
        os.remove(sell)


def test_same_input_produces_deterministic_image() -> None:
    first = create_signal_image("EUR/USD", "1.0850", ["1.0800"], "1.0900", "sell", "1", "@VordexFX")
    second = create_signal_image("EUR/USD", "1.0850", ["1.0800"], "1.0900", "sell", "1", "@VordexFX")
    try:
        assert _digest(first) == _digest(second)
    finally:
        os.remove(first)
        os.remove(second)


def test_create_signal_uses_exact_normalized_symbol_side_and_brand() -> None:
    signal = create_signal(
        "nas100.cash",
        "21000",
        ["21100", "21200"],
        "20900",
        "BUY",
        "0.5",
        brand_handle="@MySignals",
    )
    try:
        assert signal["symbol"] == "nas100.cash"
        assert signal["side"] == "buy"
        assert "nas100.cash" in signal["text"]
        assert os.path.exists(signal["image_path"])
    finally:
        os.remove(signal["image_path"])


def test_overlong_or_scientific_signal_prices_are_rejected() -> None:
    from modules.signal import normalize_signal_price

    assert normalize_signal_price("100,000.25") == "100000.25"
    with pytest.raises(ValueError):
        normalize_signal_price("1e10")
    with pytest.raises(ValueError):
        normalize_signal_price("1234567890123.1")
    with pytest.raises(ValueError):
        create_signal("XAUUSD", "9" * 100, ["10" + "0" * 100], "1", "buy", "1")


def test_custom_brand_name_and_max_handle_render_without_failure() -> None:
    path = create_signal_image(
        "CUSTOM1234567890.pro",
        "123456789012.1234567890",
        ["123456789012.2234567890"],
        "123456789011.1234567890",
        "buy",
        "1",
        "@" + "A" * 32,
        brand_name="MY SIGNAL DESK",
    )
    try:
        with Image.open(path) as image:
            assert image.width == 1080
            assert image.height > 1200
    finally:
        os.remove(path)


def test_async_signal_render_runs_in_dedicated_thread(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from modules import signal as signal_module

    observed_threads: list[str] = []

    def fake_image(**kwargs) -> str:
        observed_threads.append(threading.current_thread().name)
        output = tmp_path / "threaded.png"
        Image.new("RGB", (8, 8)).save(output)
        return str(output)

    monkeypatch.setattr(signal_module, "create_signal_image", fake_image)
    result = asyncio.run(
        create_signal_async(
            "XAUUSD",
            "2400",
            ["2410"],
            "2390",
            "buy",
            "1",
            brand_handle="@VordexFX",
        )
    )
    try:
        assert observed_threads
        assert observed_threads[0].startswith("signal-image")
        assert observed_threads[0] != threading.current_thread().name
    finally:
        if os.path.exists(result["image_path"]):
            os.remove(result["image_path"])


def test_admin_controlled_signal_metadata_reaches_renderer(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from modules import signal as signal_module

    captured: dict = {}

    def fake_image(**kwargs) -> str:
        captured.update(kwargs)
        output = tmp_path / "meta.png"
        Image.new("RGB", (8, 8)).save(output)
        return str(output)

    monkeypatch.setattr(signal_module, "create_signal_image", fake_image)
    result = signal_module.create_signal(
        "XAUUSD",
        "2400",
        ["2410"],
        "2390",
        "buy",
        "1",
        timeframe="4H",
        analysis="HYBRID",
        volatility="HIGH",
        strategy="BREAKOUT",
        confidence="MEDIUM",
        notes=["Wait for confirmation"],
    )
    try:
        assert captured["timeframe"] == "4H"
        assert captured["analysis"] == "HYBRID"
        assert captured["volatility"] == "HIGH"
        assert captured["strategy"] == "BREAKOUT"
        assert captured["confidence"] == "MEDIUM"
        assert captured["notes"] == ["Wait for confirmation"]
        assert result["meta"]["timeframe"] == "4H"
    finally:
        os.remove(result["image_path"])


def test_one_and_ten_targets_render_without_overflow() -> None:
    one = create_signal_image("XAUUSD", "2400", ["2410"], "2390", "buy", "1")
    ten_targets = [str(2410 + index * 10) for index in range(10)]
    ten = create_signal_image("XAUUSD", "2400", ten_targets, "2390", "buy", "1")
    try:
        with Image.open(one) as image:
            one_height = image.height
            assert image.width == 1080
        with Image.open(ten) as image:
            assert image.width == 1080
            assert image.height > one_height
    finally:
        os.remove(one)
        os.remove(ten)
