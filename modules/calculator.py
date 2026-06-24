from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from typing import Final


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    symbol: str
    contract_size: Decimal
    min_lot: Decimal = Decimal("0.01")
    lot_step: Decimal = Decimal("0.01")
    max_lot: Decimal = Decimal("100")
    quote_mode: str = "forex"  # forex | usd
    note: str = ""


SPECS: Final[dict[str, InstrumentSpec]] = {
    "EURUSD": InstrumentSpec("EURUSD", Decimal("100000")),
    "GBPUSD": InstrumentSpec("GBPUSD", Decimal("100000")),
    "USDJPY": InstrumentSpec("USDJPY", Decimal("100000")),
    "XAUUSD": InstrumentSpec("XAUUSD", Decimal("100"), note="هر لات استاندارد برابر ۱۰۰ اونس طلا در نظر گرفته شده است."),
    "GOLD": InstrumentSpec("XAUUSD", Decimal("100"), note="هر لات استاندارد برابر ۱۰۰ اونس طلا در نظر گرفته شده است."),
    "XAGUSD": InstrumentSpec("XAGUSD", Decimal("5000"), note="هر لات استاندارد برابر ۵۰۰۰ اونس نقره در نظر گرفته شده است."),
    "SILVER": InstrumentSpec("XAGUSD", Decimal("5000"), note="هر لات استاندارد برابر ۵۰۰۰ اونس نقره در نظر گرفته شده است."),
    "US100": InstrumentSpec(
        "US100",
        Decimal("1"),
        min_lot=Decimal("0.01"),
        max_lot=Decimal("1000"),
        quote_mode="usd",
        note="ارزش هر پوینت برای یک لات برابر ۱ دلار فرض شده؛ مشخصات بروکر را بررسی کنید.",
    ),
    "NAS100": InstrumentSpec(
        "US100",
        Decimal("1"),
        min_lot=Decimal("0.01"),
        max_lot=Decimal("1000"),
        quote_mode="usd",
        note="ارزش هر پوینت برای یک لات برابر ۱ دلار فرض شده؛ مشخصات بروکر را بررسی کنید.",
    ),
    "BTCUSD": InstrumentSpec(
        "BTCUSD",
        Decimal("1"),
        min_lot=Decimal("0.001"),
        lot_step=Decimal("0.001"),
        max_lot=Decimal("100"),
        quote_mode="usd",
        note="هر لات برابر ۱ بیت‌کوین فرض شده؛ اندازه قرارداد بروکر را بررسی کنید.",
    ),
}


def _decimal(value: object, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} عدد معتبر نیست.") from exc
    if not number.is_finite():
        raise ValueError(f"{field} باید محدود و معتبر باشد.")
    return number


MAX_BALANCE = Decimal("1000000000000")
MAX_PRICE = Decimal("1000000000000000")
MAX_CONTRACT_SIZE = Decimal("1000000000000")


def _safe_float(value: Decimal, field: str) -> float:
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{field} خارج از محدوده قابل نمایش است.") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} خارج از محدوده قابل نمایش است.")
    return result


def normalize_symbol(symbol: str) -> str:
    return "".join(ch for ch in str(symbol).upper().strip() if ch.isalnum())


def infer_spec(symbol: str) -> InstrumentSpec:
    normalized = normalize_symbol(symbol)
    if normalized in SPECS:
        return SPECS[normalized]
    if len(normalized) == 6 and normalized.isalpha():
        return InstrumentSpec(normalized, Decimal("100000"))
    raise ValueError("نماد پشتیبانی نمی‌شود.")


def quote_to_usd_rate(spec: InstrumentSpec, current_price: object, cross_rate: object | None = None) -> Decimal:
    current = _decimal(current_price, "قیمت فعلی")
    if spec.quote_mode == "usd" or spec.symbol.endswith("USD"):
        return Decimal("1")
    if len(spec.symbol) != 6:
        raise ValueError("ساختار نماد برای تبدیل ارز معتبر نیست.")
    base, quote = spec.symbol[:3], spec.symbol[3:]
    if quote == "USD":
        return Decimal("1")
    if base == "USD":
        if current <= 0:
            raise ValueError("قیمت فعلی باید مثبت باشد.")
        return Decimal("1") / current
    if cross_rate is None:
        raise ValueError("برای نمادهای کراس، نرخ تبدیل ارز مظنه به دلار لازم است.")
    cross = _decimal(cross_rate, "نرخ تبدیل")
    if cross <= 0:
        raise ValueError("برای نمادهای کراس، نرخ تبدیل ارز مظنه به دلار لازم است.")
    return cross


def _floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("گام لات باید مثبت باشد.")
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def calculate_position_size(
    symbol: str,
    balance_usd: float,
    risk_percent: float,
    entry_price: float,
    stop_price: float,
    current_price: float | None = None,
    cross_rate: float | None = None,
    contract_size: float | None = None,
    min_lot: float | None = None,
    lot_step: float | None = None,
    max_lot: float | None = None,
) -> dict:
    # Decimal is used from the first subtraction onward. This prevents a mathematically
    # exact 0.10 lot result from becoming 0.09 because of binary-float noise.
    balance = _decimal(balance_usd, "موجودی")
    risk_pct = _decimal(risk_percent, "درصد ریسک")
    entry = _decimal(entry_price, "قیمت ورود")
    stop = _decimal(stop_price, "حد ضرر")

    if balance <= 0:
        raise ValueError("موجودی باید بیشتر از صفر باشد.")
    if balance > MAX_BALANCE:
        raise ValueError("موجودی از محدوده پشتیبانی‌شده بیشتر است.")
    if not Decimal("0") < risk_pct <= Decimal("20"):
        raise ValueError("درصد ریسک باید بیشتر از صفر و حداکثر ۲۰ باشد.")
    if entry <= 0 or stop <= 0:
        raise ValueError("قیمت ورود و حد ضرر باید مثبت باشند.")
    if entry > MAX_PRICE or stop > MAX_PRICE:
        raise ValueError("قیمت از محدوده پشتیبانی‌شده بیشتر است.")

    distance = abs(entry - stop)
    if distance <= 0:
        raise ValueError("قیمت ورود و حد ضرر نباید یکسان باشند.")

    spec = infer_spec(symbol)
    size = _decimal(contract_size, "اندازه قرارداد") if contract_size is not None else spec.contract_size
    min_size = _decimal(min_lot, "حداقل لات") if min_lot is not None else spec.min_lot
    step = _decimal(lot_step, "گام لات") if lot_step is not None else spec.lot_step
    maximum = _decimal(max_lot, "حداکثر لات") if max_lot is not None else spec.max_lot
    if size <= 0 or min_size <= 0 or step <= 0 or maximum <= 0:
        raise ValueError("مشخصات قرارداد نامعتبر است.")
    if size > MAX_CONTRACT_SIZE or maximum > MAX_CONTRACT_SIZE:
        raise ValueError("مشخصات قرارداد از محدوده پشتیبانی‌شده بیشتر است.")

    with localcontext() as ctx:
        ctx.prec = 34
        q2usd = quote_to_usd_rate(spec, current_price if current_price is not None else entry, cross_rate)
        risk_amount = balance * risk_pct / Decimal("100")
        loss_per_lot = distance * size * q2usd
        if loss_per_lot <= 0 or not loss_per_lot.is_finite():
            raise ValueError("زیان هر لات قابل محاسبه نیست.")
        raw_lot = risk_amount / loss_per_lot
        rounded_lot = min(_floor_to_step(raw_lot, step), maximum)

    below_minimum = rounded_lot < min_size
    effective_lot = Decimal("0") if below_minimum else rounded_lot

    return {
        "symbol": spec.symbol,
        "risk_amount": _safe_float(risk_amount, "مبلغ ریسک"),
        "distance": _safe_float(distance, "فاصله قیمت"),
        "contract_size": _safe_float(size, "اندازه قرارداد"),
        "quote_to_usd": _safe_float(q2usd, "نرخ تبدیل"),
        "loss_per_lot": _safe_float(loss_per_lot, "زیان هر لات"),
        "raw_lot": _safe_float(raw_lot, "حجم خام"),
        "lot": _safe_float(effective_lot, "حجم نهایی"),
        "below_minimum": below_minimum,
        "min_lot": _safe_float(min_size, "حداقل لات"),
        "lot_step": _safe_float(step, "گام لات"),
        "note": spec.note,
    }
