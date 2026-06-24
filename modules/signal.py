from __future__ import annotations

import asyncio
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import Any

from telegram.constants import ParseMode
from telegram.error import TelegramError

from config import SETTINGS
from core.utils import esc
from modules.signal_image import create_signal_image

logger = logging.getLogger(__name__)

_IMAGE_RENDER_EXECUTOR = ThreadPoolExecutor(
    max_workers=SETTINGS.image_render_concurrency,
    thread_name_prefix="signal-image",
)

_SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./:_-]{1,23}$")
_PRICE_PATTERN = re.compile(r"^(?:0|[1-9]\d{0,11})(?:\.\d{1,10})?$")
_RISK_PATTERN = re.compile(r"^(?:0|[1-9]\d?)(?:\.\d{1,4})?$")


def normalize_signal_symbol(symbol: str) -> str:
    """Return a safe broker symbol while preserving the exact instrument identity."""
    value = (symbol or "").strip()
    if not _SYMBOL_PATTERN.fullmatch(value):
        raise ValueError("نماد باید ۲ تا ۲۴ کاراکتر و فقط شامل حروف، عدد، /، -، _، : یا نقطه باشد.")
    return value




def normalize_signal_price(value: str, field: str = "قیمت") -> str:
    """Validate a display-safe positive decimal without scientific notation."""
    text = str(value or "").strip().replace(",", "")
    if not _PRICE_PATTERN.fullmatch(text):
        raise ValueError(f"{field} باید عدد مثبت معمولی با حداکثر ۱۲ رقم صحیح و ۱۰ رقم اعشار باشد.")
    number = _decimal(text, field)
    if number <= 0:
        raise ValueError(f"{field} باید بزرگ‌تر از صفر باشد.")
    return text

def normalize_signal_side(side: str) -> str:
    value = (side or "").strip().lower()
    if value not in {"buy", "sell"}:
        raise ValueError("نوع سیگنال باید BUY یا SELL باشد.")
    return value


def _decimal(value: str, field: str) -> Decimal:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} عدد معتبر نیست.") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{field} باید عددی مثبت و محدود باشد.")
    return number



def normalize_signal_risk(value: str) -> str:
    text = str(value or "").strip().replace("%", "")
    if not _RISK_PATTERN.fullmatch(text):
        raise ValueError("درصد ریسک باید عدد معمولی مثبت با حداکثر ۴ رقم اعشار باشد.")
    number = _decimal(text, "درصد ریسک")
    if number > Decimal("20"):
        raise ValueError("درصد ریسک نباید بیشتر از ۲۰ باشد.")
    normalized = format(number.normalize(), "f")
    return normalized.rstrip("0").rstrip(".") if "." in normalized else normalized

def validate_signal_targets(entry: str, targets: list[str], side: str) -> None:
    normalized_side = normalize_signal_side(side)
    entry_value = _decimal(entry, "قیمت ورود")
    target_values = [_decimal(value, f"هدف {index}") for index, value in enumerate(targets, start=1)]
    if not target_values:
        raise ValueError("حداقل یک هدف وارد کنید.")
    if len(set(target_values)) != len(target_values):
        raise ValueError("هدف‌های تکراری مجاز نیستند.")
    if normalized_side == "buy":
        if any(target <= entry_value for target in target_values):
            raise ValueError("در سیگنال BUY، همه اهداف باید بالاتر از قیمت ورود باشند.")
        if any(next_value <= current for current, next_value in zip(target_values, target_values[1:], strict=False)):
            raise ValueError("در سیگنال BUY، هدف‌ها باید به‌ترتیب صعودی وارد شوند.")
    else:
        if any(target >= entry_value for target in target_values):
            raise ValueError("در سیگنال SELL، همه اهداف باید پایین‌تر از قیمت ورود باشند.")
        if any(next_value >= current for current, next_value in zip(target_values, target_values[1:], strict=False)):
            raise ValueError("در سیگنال SELL، هدف‌ها باید به‌ترتیب نزولی وارد شوند.")


def validate_signal_stop(entry: str, stop: str, side: str) -> None:
    normalized_side = normalize_signal_side(side)
    entry_value = _decimal(entry, "قیمت ورود")
    stop_value = _decimal(stop, "حد ضرر")
    if normalized_side == "buy" and stop_value >= entry_value:
        raise ValueError("در سیگنال BUY، حد ضرر باید پایین‌تر از قیمت ورود باشد.")
    if normalized_side == "sell" and stop_value <= entry_value:
        raise ValueError("در سیگنال SELL، حد ضرر باید بالاتر از قیمت ورود باشد.")


def validate_signal_levels(entry: str, targets: list[str], stop: str, side: str) -> None:
    """Validate that SL/TP levels agree with the selected BUY/SELL direction."""
    validate_signal_targets(entry, targets, side)
    validate_signal_stop(entry, stop, side)


def create_signal(
    symbol: str,
    entry: str,
    targets: list[str],
    stop: str,
    side: str,
    risk: str,
    *,
    brand_handle: str | None = None,
    timeframe: str = "1H",
    analysis: str = "TECHNICAL",
    volatility: str = "MEDIUM",
    strategy: str = "TREND FOLLOWING",
    confidence: str = "HIGH",
    notes: list[str] | None = None,
) -> dict[str, Any]:
    clean_symbol = normalize_signal_symbol(symbol)
    clean_side = normalize_signal_side(side)
    clean_entry = normalize_signal_price(entry, "قیمت ورود")
    clean_targets = [normalize_signal_price(value, f"هدف {index}") for index, value in enumerate(targets, start=1)]
    clean_stop = normalize_signal_price(stop, "حد ضرر")
    clean_risk = normalize_signal_risk(risk)
    validate_signal_levels(clean_entry, clean_targets, clean_stop, clean_side)

    label = "🟢 BUY" if clean_side == "buy" else "🔴 SELL"
    target_lines = "\n".join(f"🎯 TP{index}: <code>{esc(value)}</code>" for index, value in enumerate(clean_targets, start=1))
    text = (
        f"<b>{label} SIGNAL</b>\n\n"
        f"📌 <b>{esc(clean_symbol)}</b>\n"
        f"📍 Entry: <code>{esc(clean_entry)}</code>\n"
        f"{target_lines}\n"
        f"🛑 SL: <code>{esc(clean_stop)}</code>\n"
        f"⚡ Risk: <b>{esc(clean_risk)}%</b>\n"
        f"⏱ Timeframe: <b>{esc(timeframe)}</b>\n"
        f"📊 Analysis: <b>{esc(analysis)}</b> | Volatility: <b>{esc(volatility)}</b>\n"
        f"🧭 Strategy: <b>{esc(strategy)}</b> | Confidence: <b>{esc(confidence)}</b>\n\n"
        "<i>مدیریت سرمایه را رعایت کنید.</i>"
    )
    image_path = create_signal_image(
        symbol=clean_symbol,
        entry=clean_entry,
        tp_values=clean_targets,
        sl=clean_stop,
        signal_type=clean_side,
        risk=clean_risk,
        channel_id=brand_handle or SETTINGS.signal_brand_handle,
        brand_name=SETTINGS.signal_brand_name,
        timeframe=timeframe,
        analysis=analysis,
        volatility=volatility,
        strategy=strategy,
        confidence=confidence,
        notes=notes,
        created_at=datetime.now(UTC),
    )
    return {
        "text": text,
        "image_path": image_path,
        "symbol": clean_symbol,
        "side": clean_side,
        "meta": {"timeframe": timeframe, "analysis": analysis, "volatility": volatility, "strategy": strategy, "confidence": confidence, "notes": notes or []},
    }


async def create_signal_async(
    symbol: str,
    entry: str,
    targets: list[str],
    stop: str,
    side: str,
    risk: str,
    *,
    brand_handle: str | None = None,
    timeframe: str = "1H",
    analysis: str = "TECHNICAL",
    volatility: str = "MEDIUM",
    strategy: str = "TREND FOLLOWING",
    confidence: str = "HIGH",
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Build a signal in the dedicated image-render thread pool.

    Pillow rendering is CPU-bound and synchronous. Running the complete signal
    build in this bounded executor keeps the Telegram event loop responsive and
    prevents an unbounded number of concurrent image renders.
    """
    loop = asyncio.get_running_loop()
    job = partial(
        create_signal,
        symbol,
        entry,
        targets,
        stop,
        side,
        risk,
        brand_handle=brand_handle,
        timeframe=timeframe,
        analysis=analysis,
        volatility=volatility,
        strategy=strategy,
        confidence=confidence,
        notes=notes,
    )
    return await loop.run_in_executor(_IMAGE_RENDER_EXECUTOR, job)


async def send_signal(bot, signal: dict[str, Any], target: str, public_channel_id: int, private_channel_id: int) -> list[str]:
    destinations: list[tuple[str, int]] = []
    if target in {"public", "both"}:
        destinations.append(("عمومی", public_channel_id))
    if target in {"private", "both"}:
        destinations.append(("خصوصی", private_channel_id))

    errors: list[str] = []
    image_path = signal.get("image_path")
    try:
        for label, chat_id in destinations:
            try:
                if image_path and os.path.exists(image_path):
                    with open(image_path, "rb") as photo:
                        await bot.send_photo(chat_id, photo, caption=signal["text"], parse_mode=ParseMode.HTML)
                else:
                    await bot.send_message(chat_id, signal["text"], parse_mode=ParseMode.HTML)
            except TelegramError:
                logger.exception("Signal send failed for %s", label)
                errors.append(f"{label}: ارسال ناموفق")
    finally:
        if image_path and os.path.exists(image_path):
            try:
                os.remove(image_path)
            except OSError:
                logger.warning("Could not delete generated signal image %s", image_path)
    return errors


def shutdown_signal_executor() -> None:
    _IMAGE_RENDER_EXECUTOR.shutdown(wait=True, cancel_futures=False)
