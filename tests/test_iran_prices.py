from __future__ import annotations

import asyncio

import pytest

from modules import iran_prices


def test_brs_symbol_parser_and_unit_conversion(monkeypatch) -> None:
    payload = {
        "gold": [
            {
                "symbol": "IR_GOLD_18K",
                "price": 8_000_000,
                "unit": "تومان",
                "change_percent": 1.2,
            }
        ],
        "currency": [
            {"symbol": "USD", "price": 900_000, "unit": "ریال", "change_percent": -0.5},
            {"symbol": "USDT_IRT", "price": 91_000, "unit": "تومان", "change_percent": 0.2},
        ],
    }

    async def fake_get_json(url: str):
        assert "Gold_Currency.php" in url
        return payload

    monkeypatch.setenv("BRS_API_KEY", "test-key")
    monkeypatch.setattr(iran_prices, "_get_json", fake_get_json)
    snapshot = asyncio.run(iran_prices._fetch_brs_snapshot())
    assert snapshot is not None
    assert snapshot.dollar.price == 90_000
    assert snapshot.tether.price == 91_000
    assert snapshot.gold18.price == 8_000_000
    assert not snapshot.dollar.estimated


def test_fallback_uses_iran_tether_median_and_global_gold(monkeypatch) -> None:
    async def fake_nobitex():
        return 90_000.0, 1.0, "Nobitex"

    async def fake_wallex():
        return 92_000.0, 3.0, "Wallex"

    async def fake_gold():
        return 3_000.0, "Gold-API"

    monkeypatch.setattr(iran_prices, "_fetch_nobitex_usdt", fake_nobitex)
    monkeypatch.setattr(iran_prices, "_fetch_wallex_usdt", fake_wallex)
    monkeypatch.setattr(iran_prices, "_fetch_global_gold_ounce", fake_gold)
    snapshot = asyncio.run(iran_prices._fetch_fallback_snapshot())

    assert snapshot.tether.price == 91_000
    assert snapshot.tether.change_percent == 2.0
    assert snapshot.dollar.price == 91_000
    assert snapshot.dollar.estimated
    expected_gold = 3_000 * 91_000 * 0.75 / 31.1034768
    assert snapshot.gold18.price == pytest.approx(expected_gold)
    assert snapshot.gold18.estimated


def test_fetch_uses_stale_persistent_cache_when_sources_fail(monkeypatch, tmp_path) -> None:
    iran_prices.clear_iran_price_cache_for_tests()
    monkeypatch.setattr(iran_prices, "_CACHE_FILE", tmp_path / "iran_market_cache.json")

    quote = iran_prices.IranMarketQuote(
        symbol="USD",
        title="دلار آزاد",
        price=90_000,
        unit="تومان",
        change_percent=1.0,
        source="test",
        estimated=False,
        updated_at="2026-06-24T00:00:00+00:00",
    )
    snapshot = iran_prices.IranMarketSnapshot(
        dollar=quote,
        tether=quote,
        gold18=quote,
        fetched_at="2026-06-24T00:00:00+00:00",
    )
    iran_prices._write_persistent_cache(snapshot)

    async def no_brs():
        raise RuntimeError("offline")

    monkeypatch.setattr(iran_prices, "_fetch_brs_snapshot", no_brs)
    stale = asyncio.run(iran_prices.fetch_iran_market_snapshot(force=True))
    assert stale.stale
    assert stale.dollar.price == 90_000
    iran_prices.clear_iran_price_cache_for_tests()


def test_invalid_optional_brs_key_falls_back_to_public_sources(monkeypatch, tmp_path) -> None:
    iran_prices.clear_iran_price_cache_for_tests()
    monkeypatch.setattr(iran_prices, "_CACHE_FILE", tmp_path / "iran_market_cache.json")

    async def broken_brs():
        raise RuntimeError("bad key")

    async def fallback():
        quote = iran_prices.IranMarketQuote(
            symbol="USDT_IRT",
            title="تتر",
            price=95_000,
            unit="تومان",
            change_percent=0.5,
            source="public",
            estimated=False,
            updated_at="2026-06-24T00:00:00+00:00",
        )
        return iran_prices.IranMarketSnapshot(
            dollar=quote,
            tether=quote,
            gold18=quote,
            fetched_at="2026-06-24T00:00:00+00:00",
        )

    monkeypatch.setattr(iran_prices, "_fetch_brs_snapshot", broken_brs)
    monkeypatch.setattr(iran_prices, "_fetch_fallback_snapshot", fallback)
    snapshot = asyncio.run(iran_prices.fetch_iran_market_snapshot(force=True))
    assert snapshot.tether.price == 95_000
    assert not snapshot.stale
    iran_prices.clear_iran_price_cache_for_tests()
