from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from config import SETTINGS

logger = logging.getLogger(__name__)
_CACHE: dict[str, tuple[float, float]] = {}
_CACHE_SECONDS = 20


async def _get_json(url: str) -> Any:
    timeout = httpx.Timeout(SETTINGS.request_timeout_seconds)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers={"User-Agent": "VordexFXBot/3.1"}) as client:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = await client.get(url)
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.4)
        raise RuntimeError("سرویس قیمت در دسترس نیست") from last_error


async def fetch_price(symbol: str) -> float:
    symbol = symbol.upper().replace("/", "").strip()
    cached = _CACHE.get(symbol)
    if cached and time.monotonic() - cached[1] < _CACHE_SECONDS:
        return cached[0]

    if symbol == "XAUUSD":
        payload = await _get_json("https://api.gold-api.com/price/XAU")
        value = payload.get("price") if isinstance(payload, dict) else None
    elif symbol in {"EURUSD", "GBPUSD", "USDJPY"}:
        base, quote = symbol[:3], symbol[3:]
        payload = await _get_json(f"https://api.frankfurter.dev/v1/latest?base={base}&symbols={quote}")
        value = payload.get("rates", {}).get(quote) if isinstance(payload, dict) else None
    else:
        raise ValueError("این نماد در بخش قیمت بازار پشتیبانی نمی‌شود")

    try:
        price = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("پاسخ سرویس قیمت نامعتبر بود") from exc
    if price <= 0:
        raise RuntimeError("قیمت دریافت‌شده نامعتبر بود")
    _CACHE[symbol] = (price, time.monotonic())
    return price
