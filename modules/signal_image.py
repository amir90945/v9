from __future__ import annotations

import hashlib
import math
import os
import tempfile
import textwrap
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from PIL import Image, ImageDraw, ImageFilter, ImageFont

WIDTH = 1080
REFERENCE_HEIGHT = 1350
WHITE = (246, 248, 255)
MUTED = (169, 179, 205)
CYAN = (34, 198, 255)
BLUE = (64, 108, 255)
PURPLE = (166, 74, 255)
GREEN = (50, 238, 131)
RED = (255, 62, 90)
GOLD = (255, 186, 55)
DARK = (3, 8, 23)
CARD = (5, 12, 29, 239)
CARD_SOFT = (8, 16, 36, 230)


@dataclass(frozen=True, slots=True)
class InstrumentVisual:
    display: str
    primary: str
    secondary: str | None
    category: str


@dataclass(frozen=True, slots=True)
class SignalMeta:
    timeframe: str
    analysis: str
    volatility: str
    strategy: str
    confidence: str
    trend: str
    notes: tuple[str, ...]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class SignalLayout:
    height: int
    signal_box: tuple[int, int, int, int]
    symbol_box: tuple[int, int, int, int]
    entry_box: tuple[int, int, int, int]
    stop_box: tuple[int, int, int, int]
    target_strip_box: tuple[int, int, int, int]
    target_start_y: int
    risk_box: tuple[int, int, int, int]
    details_box: tuple[int, int, int, int]
    notes_box: tuple[int, int, int, int]
    footer_box: tuple[int, int, int, int]


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates: list[str] = []
    if os.name == "nt":
        win = os.environ.get("WINDIR", "C:/Windows")
        candidates.extend(
            [
                os.path.join(win, "Fonts", "segoeuib.ttf" if bold else "segoeui.ttf"),
                os.path.join(win, "Fonts", "arialbd.ttf" if bold else "arial.ttf"),
            ]
        )
    else:
        candidates.extend(
            [
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
                if bold
                else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"
                if bold
                else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
            ]
        )
    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _fit_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int = 14,
    *,
    bold: bool = True,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for size in range(start_size, min_size - 1, -2):
        font = _load_font(size, bold=bold)
        bounds = draw.textbbox((0, 0), text, font=font)
        if bounds[2] - bounds[0] <= max_width:
            return font
    return _load_font(min_size, bold=bold)


def _fit_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int = 12,
    *,
    bold: bool = True,
) -> tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]:
    clean = str(text)
    font = _fit_font(draw, clean, max_width, start_size, min_size, bold=bold)
    if draw.textbbox((0, 0), clean, font=font)[2] <= max_width:
        return clean, font
    while clean:
        candidate = clean[:-1] + "…"
        if draw.textbbox((0, 0), candidate, font=font)[2] <= max_width:
            return candidate, font
        clean = clean[:-1]
    return "…", font


def _center_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int],
    *,
    y_offset: int = 0,
) -> None:
    bounds = draw.textbbox((0, 0), text, font=font)
    width = bounds[2] - bounds[0]
    height = bounds[3] - bounds[1]
    x = box[0] + (box[2] - box[0] - width) / 2
    y = box[1] + (box[3] - box[1] - height) / 2 - bounds[1] + y_offset
    draw.text((x, y), text, font=font, fill=fill)




def _exact_symbol_layout(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
) -> tuple[list[str], ImageFont.FreeTypeFont | ImageFont.ImageFont]:
    clean = str(text)
    for size in range(64, 17, -2):
        font = _load_font(size, bold=True)
        bounds = draw.textbbox((0, 0), clean, font=font)
        if bounds[2] - bounds[0] <= max_width:
            return [clean], font

    midpoint = len(clean) // 2
    candidates = [index + 1 for index, char in enumerate(clean) if char in "/-_:."]
    candidates.extend(range(1, len(clean)))
    for split_at in sorted(set(candidates), key=lambda idx: abs(idx - midpoint)):
        lines = [clean[:split_at], clean[split_at:]]
        if not all(lines):
            continue
        for size in range(40, 11, -2):
            font = _load_font(size, bold=True)
            widths = [draw.textbbox((0, 0), line, font=font)[2] for line in lines]
            if max(widths) <= max_width:
                return lines, font
    raise ValueError("symbol is too wide to render safely")

def _clean_symbol(symbol: str) -> str:
    value = (symbol or "").strip()
    if not value:
        raise ValueError("symbol is required")
    return value


def _compact_symbol(symbol: str) -> str:
    return "".join(ch for ch in symbol.upper() if ch.isalnum())


def _instrument_visual(symbol: str) -> InstrumentVisual:
    display = _clean_symbol(symbol)
    analysis_symbol = display.split(".", 1)[0]
    compact = _compact_symbol(analysis_symbol)
    known_pairs = (
        "USDT",
        "USDC",
        "USD",
        "EUR",
        "GBP",
        "JPY",
        "AUD",
        "CAD",
        "CHF",
        "NZD",
        "BTC",
        "ETH",
        "XAU",
        "XAG",
    )
    secondary: str | None = None
    primary = compact[:6] or display[:6]

    for separator in ("/", "-", ":", "_"):
        if separator in display:
            parts = [part.strip().upper() for part in display.split(separator) if part.strip()]
            if len(parts) >= 2:
                primary, secondary = parts[0][:6], parts[1][:6]
                break

    if secondary is None:
        for quote in known_pairs:
            quote_at = compact.rfind(quote)
            suffix_length = len(compact) - (quote_at + len(quote)) if quote_at >= 0 else 999
            if quote_at > 0 and suffix_length <= 4:
                primary = compact[:quote_at][:6]
                secondary = quote
                break

    if compact.startswith(("XAU", "XAG")):
        category = "METAL"
    elif compact.startswith(("BTC", "ETH", "SOL", "XRP", "DOGE", "ADA")):
        category = "CRYPTO"
    elif any(key in compact for key in ("US100", "NAS100", "USTEC", "US30", "SPX", "GER40", "DAX", "UK100")):
        category = "INDEX"
    elif any(key in compact for key in ("OIL", "WTI", "BRENT", "BRN", "NGAS")):
        category = "ENERGY"
    elif secondary and primary in known_pairs and secondary in known_pairs:
        category = "FOREX"
    else:
        category = "MARKET"

    return InstrumentVisual(display=display, primary=primary or "MARKET", secondary=secondary, category=category)


def _instrument_description(instrument: InstrumentVisual) -> str:
    descriptions = {
        "XAU": "GOLD",
        "XAG": "SILVER",
        "BTC": "BITCOIN",
        "ETH": "ETHEREUM",
        "US100": "NASDAQ 100",
        "NAS100": "NASDAQ 100",
        "US30": "DOW JONES",
    }
    base = descriptions.get(instrument.primary, instrument.primary)
    if instrument.secondary:
        return f"{base} / {instrument.secondary}"
    return f"{base} • {instrument.category}"


def _hex_seed(*values: str) -> int:
    digest = hashlib.sha256("|".join(values).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _theme_asset_path() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "signal_theme_reference.png")


def _layout(target_count: int) -> SignalLayout:
    signal_box = (398, 312, 1052, 456)
    symbol_box = (398, 470, 1052, 614)
    entry_box = (398, 628, 1052, 700)
    stop_box = (398, 712, 1052, 784)
    targets_top = 798
    row_step = 72
    strip_bottom = targets_top + target_count * row_step - 8
    target_strip_box = (398, targets_top, 474, strip_bottom)
    risk_top = strip_bottom + 18
    risk_box = (486, risk_top, 1052, risk_top + 74)
    details_top = max(1128, risk_box[3] + 22)
    details_box = (28, details_top, 1052, details_top + 146)
    notes_box = (28, details_box[3] + 18, 1052, details_box[3] + 148)
    footer_box = (28, notes_box[3] + 18, 1052, notes_box[3] + 118)
    height = footer_box[3] + 28
    return SignalLayout(
        height=height,
        signal_box=signal_box,
        symbol_box=symbol_box,
        entry_box=entry_box,
        stop_box=stop_box,
        target_strip_box=target_strip_box,
        target_start_y=targets_top,
        risk_box=risk_box,
        details_box=details_box,
        notes_box=notes_box,
        footer_box=footer_box,
    )


def _load_theme_canvas(height: int) -> Image.Image:
    with Image.open(_theme_asset_path()) as source:
        source = source.convert("RGBA")
        base = source.resize((WIDTH, REFERENCE_HEIGHT), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (WIDTH, height), DARK + (255,))
    canvas.paste(base, (0, 0))

    if height > REFERENCE_HEIGHT:
        extension = Image.new("RGBA", (WIDTH, height - REFERENCE_HEIGHT), DARK + (255,))
        ed = ImageDraw.Draw(extension, "RGBA")
        for y in range(extension.height):
            t = y / max(1, extension.height - 1)
            color = (4 + int(4 * t), 8 + int(8 * t), 22 + int(15 * t), 255)
            ed.line((0, y, WIDTH, y), fill=color)
        for x in range(0, WIDTH, 64):
            ed.line((x, 0, x, extension.height), fill=(31, 48, 89, 46), width=1)
        for y in range(0, extension.height, 64):
            ed.line((0, y, WIDTH, y), fill=(31, 48, 89, 40), width=1)
        glow = Image.new("RGBA", extension.size, (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow, "RGBA")
        gd.ellipse((-180, -180, 420, 360), fill=PURPLE + (46,))
        gd.ellipse((620, -140, 1180, 380), fill=BLUE + (36,))
        extension.alpha_composite(glow.filter(ImageFilter.GaussianBlur(80)))
        canvas.paste(extension, (0, REFERENCE_HEIGHT))

    # Remove every fixed value from the source image while preserving the tornado and top logo.
    mask = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    md = ImageDraw.Draw(mask, "RGBA")
    md.rounded_rectangle((382, 292, 1072, min(height - 12, 1120)), radius=26, fill=(2, 7, 22, 255))
    md.rounded_rectangle((20, 714, 382, min(height - 12, 1120)), radius=30, fill=(2, 7, 22, 255))
    if height > 1090:
        md.rectangle((0, 1090, WIDTH, height), fill=(2, 7, 22, 255))
    canvas.alpha_composite(mask)
    return canvas


def _glow_card(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    outline: tuple[int, int, int],
    *,
    fill: tuple[int, int, int, int] = CARD,
    radius: int = 22,
    width: int = 2,
) -> None:
    x1, y1, x2, y2 = box
    for step, alpha in ((9, 16), (5, 30), (2, 46)):
        draw.rounded_rectangle((x1 - step, y1 - step, x2 + step, y2 + step), radius=radius + step, outline=outline + (alpha,), width=2)
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline + (238,), width=width)


def _draw_signal_type(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], side: str) -> None:
    color = GREEN if side == "BUY" else RED
    _glow_card(draw, box, PURPLE, fill=(4, 12, 26, 242), radius=24)
    _center_text(draw, (box[0], box[1] + 8, box[2], box[1] + 40), "SIGNAL TYPE", _load_font(17, bold=True), WHITE)
    inner = (box[0] + 18, box[1] + 42, box[2] - 18, box[3] - 14)
    draw.rounded_rectangle(inner, radius=18, fill=(4, 17, 24, 238), outline=color + (220,), width=2)
    font = _fit_font(draw, side, inner[2] - inner[0] - 160, 76, 30)
    _center_text(draw, inner, side, font, color, y_offset=-2)
    for edge in (inner[0] + 28, inner[2] - 76):
        for idx in range(3):
            y = inner[1] + 14 + idx * 23
            if side == "BUY":
                points = [(edge, y + 15), (edge + 18, y), (edge + 36, y + 15)]
            else:
                points = [(edge, y), (edge + 18, y + 15), (edge + 36, y)]
            draw.line(points, fill=color + (255,), width=5, joint="curve")


def _draw_symbol(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], instrument: InstrumentVisual) -> None:
    _glow_card(draw, box, PURPLE, fill=(13, 9, 29, 242), radius=24)
    _center_text(draw, (box[0], box[1] + 8, box[2], box[1] + 38), "SYMBOL", _load_font(17, bold=True), WHITE)
    symbol_font = _fit_font(draw, instrument.display, box[2] - box[0] - 54, 65, 22)
    _center_text(draw, (box[0] + 20, box[1] + 36, box[2] - 20, box[3] - 28), instrument.display, symbol_font, GOLD, y_offset=-5)
    description, desc_font = _fit_text(draw, _instrument_description(instrument), box[2] - box[0] - 100, 17, 11)
    _center_text(draw, (box[0] + 40, box[3] - 34, box[2] - 40, box[3] - 8), description, desc_font, WHITE)


def _draw_icon_badge(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], label: str, color: tuple[int, int, int]) -> None:
    draw.ellipse(box, fill=(4, 13, 31, 245), outline=color + (245,), width=2)
    _center_text(draw, box, label, _load_font(15, bold=True), WHITE)


def _draw_value_row(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    label: str,
    value: str,
    color: tuple[int, int, int],
    icon: str,
    *,
    fill: tuple[int, int, int, int] = CARD,
) -> None:
    _glow_card(draw, box, color, fill=fill, radius=18)
    icon_box = (box[0] + 14, box[1] + 9, box[0] + 66, box[3] - 9)
    _draw_icon_badge(draw, icon_box, icon, color)
    draw.text((box[0] + 84, box[1] + 19), label, font=_load_font(19, bold=True), fill=color if label == "STOP LOSS" else WHITE)
    value_font = _fit_font(draw, value, box[2] - box[0] - 245, 42, 14)
    bounds = draw.textbbox((0, 0), value, font=value_font)
    draw.text((box[2] - 22 - (bounds[2] - bounds[0]), box[1] + (box[3] - box[1] - (bounds[3] - bounds[1])) / 2 - bounds[1]), value, font=value_font, fill=WHITE)


def _draw_targets(
    draw: ImageDraw.ImageDraw,
    img: Image.Image,
    strip_box: tuple[int, int, int, int],
    start_y: int,
    targets: list[str],
    side: str,
) -> None:
    accent = GREEN if side == "BUY" else RED
    _glow_card(draw, strip_box, PURPLE, fill=(21, 12, 47, 240), radius=18)
    label = f"{len(targets)} TARGET{'S' if len(targets) != 1 else ''}"
    temp = Image.new("RGBA", (strip_box[3] - strip_box[1], strip_box[2] - strip_box[0]), (0, 0, 0, 0))
    td = ImageDraw.Draw(temp)
    _center_text(td, (0, 0, temp.width, temp.height), label, _fit_font(td, label, temp.width - 18, 25, 10), WHITE)
    rotated = temp.rotate(90, expand=True)
    img.alpha_composite(rotated, (strip_box[0] + (strip_box[2] - strip_box[0] - rotated.width) // 2, strip_box[1] + (strip_box[3] - strip_box[1] - rotated.height) // 2))

    for idx, value in enumerate(targets, start=1):
        y = start_y + (idx - 1) * 72
        row = (486, y, 1052, y + 64)
        _glow_card(draw, row, accent, fill=(3, 23, 25, 239) if side == "BUY" else (29, 7, 17, 239), radius=16)
        bubble = (row[0] + 14, row[1] + 10, row[0] + 58, row[1] + 54)
        _draw_icon_badge(draw, bubble, str(idx), accent)
        draw.text((row[0] + 72, row[1] + 17), f"TAKE PROFIT {idx}", font=_load_font(17, bold=True), fill=accent)
        value_font = _fit_font(draw, value, 200, 36, 13)
        bounds = draw.textbbox((0, 0), value, font=value_font)
        draw.text((row[2] - 20 - (bounds[2] - bounds[0]), row[1] + (row[3] - row[1] - (bounds[3] - bounds[1])) / 2 - bounds[1]), value, font=value_font, fill=WHITE)


def _draw_market_chart(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], side: str, seed: int) -> None:
    color = CYAN if side == "BUY" else RED
    _glow_card(draw, box, PURPLE, fill=(3, 10, 27, 242), radius=30)
    x1, y1, x2, y2 = box
    chart = (x1 + 20, y1 + 18, x2 - 20, y2 - 92)
    cx = (chart[0] + chart[2]) // 2
    cy = (chart[1] + chart[3]) // 2
    radius = min(chart[2] - chart[0], chart[3] - chart[1]) // 2 - 8
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(1, 10, 28, 232), outline=PURPLE + (220,), width=4)
    for frac in (0.25, 0.5, 0.75):
        y = cy - radius + int(2 * radius * frac)
        draw.line((cx - radius + 14, y, cx + radius - 14, y), fill=(85, 118, 184, 62), width=1)
        x = cx - radius + int(2 * radius * frac)
        draw.line((x, cy - radius + 14, x, cy + radius - 14), fill=(85, 118, 184, 54), width=1)

    points: list[tuple[int, int]] = []
    for idx in range(9):
        t = idx / 8
        base = chart[3] - 48 - int(t * (chart[3] - chart[1] - 105)) if side == "BUY" else chart[1] + 48 + int(t * (chart[3] - chart[1] - 105))
        jitter = (((seed >> (idx * 3)) & 7) - 3) * 8 + int(math.sin(t * math.pi * 3) * 15)
        points.append((chart[0] + 28 + int(t * (chart[2] - chart[0] - 56)), base + jitter))
    draw.line([(x, y + 8) for x, y in points], fill=color + (55,), width=15)
    draw.line(points, fill=color + (245,), width=5)

    candle_count = 12
    for idx in range(candle_count):
        x = chart[0] + 34 + int(idx * (chart[2] - chart[0] - 68) / max(1, candle_count - 1))
        t = idx / max(1, candle_count - 1)
        center = chart[3] - 42 - int(t * 125) if side == "BUY" else chart[1] + 42 + int(t * 125)
        swing = ((seed >> (idx * 2)) & 7) - 3
        top = center - 14 - abs(swing) * 2
        bottom = center + 14 + abs(swing) * 2
        body_top = center - 8
        body_bottom = center + 8
        draw.line((x, top, x, bottom), fill=WHITE + (150,), width=2)
        draw.rectangle((x - 4, body_top, x + 4, body_bottom), fill=color + (210,))

    sentiment = "BULLISH" if side == "BUY" else "BEARISH"
    footer = (x1 + 18, y2 - 78, x2 - 18, y2 - 18)
    draw.rounded_rectangle(footer, radius=16, fill=(3, 12, 29, 244), outline=color + (235,), width=2)
    _center_text(draw, (footer[0], footer[1] + 2, footer[2], footer[1] + 28), "MARKET MOMENTUM", _load_font(14, bold=True), WHITE)
    _center_text(draw, (footer[0], footer[1] + 26, footer[2], footer[3]), sentiment, _load_font(24, bold=True), color)


def _default_meta(side: str, risk: str, created_at: datetime | None) -> SignalMeta:
    timestamp = created_at or datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    risk_value = float(str(risk).strip().rstrip("%") or "1")
    if risk_value <= 0.75:
        volatility = "LOW"
    elif risk_value <= 2:
        volatility = "MEDIUM"
    else:
        volatility = "HIGH"
    trend = "BULLISH" if side == "BUY" else "BEARISH"
    direction = "higher highs and higher lows" if side == "BUY" else "lower highs and lower lows"
    action = "continuation above entry" if side == "BUY" else "continuation below entry"
    notes = (
        f"Price structure supports {trend.lower()} momentum with {direction}.",
        f"Look for {action} and respect the stop-loss level.",
        "Wait for confirmation and keep position size within the selected risk.",
    )
    return SignalMeta(
        timeframe="1H",
        analysis="TECHNICAL",
        volatility=volatility,
        strategy="TREND FOLLOWING",
        confidence="HIGH",
        trend=trend,
        notes=notes,
        created_at=timestamp,
    )


def _draw_details(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], meta: SignalMeta) -> None:
    _glow_card(draw, box, PURPLE, fill=(5, 10, 27, 244), radius=22)
    date_text = meta.created_at.astimezone(UTC).strftime("%d/%m/%Y")
    time_text = meta.created_at.astimezone(UTC).strftime("%H:%M")
    items = (
        ("DATE", date_text, CYAN),
        ("TIME (UTC)", time_text, PURPLE),
        ("TIMEFRAME", meta.timeframe, CYAN),
        ("TREND", meta.trend, GREEN if meta.trend == "BULLISH" else RED),
        ("ANALYSIS", meta.analysis, CYAN),
        ("VOLATILITY", meta.volatility, PURPLE),
        ("STRATEGY", meta.strategy, CYAN),
        ("CONFIDENCE", meta.confidence, GREEN),
    )
    col_w = (box[2] - box[0]) // 4
    row_h = (box[3] - box[1]) // 2
    for index, (label, value, color) in enumerate(items):
        row = index // 4
        col = index % 4
        x1 = box[0] + col * col_w
        y1 = box[1] + row * row_h
        y2 = y1 + row_h
        if col:
            draw.line((x1, y1 + 12, x1, y2 - 12), fill=(255, 255, 255, 48), width=1)
        draw.text((x1 + 18, y1 + 13), label, font=_load_font(13, bold=True), fill=color)
        value_text, value_font = _fit_text(draw, value, col_w - 36, 18, 10)
        draw.text((x1 + 18, y1 + 38), value_text, font=value_font, fill=WHITE)


def _draw_notes(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], notes: tuple[str, ...]) -> None:
    _glow_card(draw, box, PURPLE, fill=(5, 10, 27, 244), radius=22)
    draw.text((box[0] + 20, box[1] + 14), "NOTES", font=_load_font(15, bold=True), fill=PURPLE)
    y = box[1] + 42
    for note in notes[:3]:
        wrapped = textwrap.wrap(note, width=88) or [note]
        for line_index, line in enumerate(wrapped[:2]):
            prefix = "• " if line_index == 0 else "  "
            draw.text((box[0] + 24, y), prefix + line, font=_load_font(13, bold=False), fill=WHITE)
            y += 20
        y += 2


def _draw_footer(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], handle: str) -> None:
    _glow_card(draw, box, PURPLE, fill=(5, 10, 27, 246), radius=22)
    principles = (("DISCIPLINE", "OVER EMOTION"), ("STRATEGY", "OVER NOISE"), ("FOCUS", "OVER DISTRACTION"))
    x = box[0] + 22
    for idx, (title, subtitle) in enumerate(principles):
        draw.text((x, box[1] + 20), title, font=_load_font(13, bold=True), fill=WHITE)
        draw.text((x, box[1] + 44), subtitle, font=_load_font(10, bold=True), fill=MUTED)
        if idx < 2:
            draw.line((x + 125, box[1] + 16, x + 125, box[3] - 16), fill=(255, 255, 255, 55), width=1)
        x += 145
    slogan = "RIDE THE VORTEX. OWN THE TREND."
    draw.text((box[0] + 454, box[1] + 27), slogan, font=_fit_font(draw, slogan, 330, 22, 12), fill=WHITE)
    handle_box = (box[2] - 190, box[1] + 18, box[2] - 18, box[3] - 18)
    draw.rounded_rectangle(handle_box, radius=18, fill=(18, 11, 48, 244), outline=PURPLE + (238,), width=2)
    handle_text, handle_font = _fit_text(draw, handle, handle_box[2] - handle_box[0] - 20, 20, 10)
    _center_text(draw, handle_box, handle_text, handle_font, WHITE)


def create_signal_image(
    symbol: str,
    entry: str,
    tp_values: Iterable[str],
    sl: str,
    signal_type: str = "BUY",
    risk: str = "1",
    channel_id: str = "@VordexFX",
    brand_name: str = "VORDEXFX",
    *,
    timeframe: str = "1H",
    analysis: str = "TECHNICAL",
    volatility: str = "MEDIUM",
    strategy: str = "TREND FOLLOWING",
    confidence: str = "HIGH",
    notes: Iterable[str] | None = None,
    created_at: datetime | None = None,
) -> str:
    instrument = _instrument_visual(symbol)
    side = (signal_type or "").strip().upper()
    if side not in {"BUY", "SELL"}:
        raise ValueError("signal_type must be BUY or SELL")

    targets = [str(value).strip() for value in (tp_values or []) if str(value).strip()]
    if not targets:
        raise ValueError("at least one take-profit value is required")
    if len(targets) > 10:
        raise ValueError("at most ten take-profit values are supported")

    entry_text = str(entry).strip()
    stop_text = str(sl).strip()
    risk_text = str(risk).strip().rstrip("%") + "%"
    handle = (channel_id or "@VordexFX").strip()[:33]
    if handle and not handle.startswith("@") and " " not in handle:
        handle = "@" + handle
    brand = (brand_name or "VORDEXFX").strip()[:24]

    meta = _default_meta(side, risk, created_at)
    meta = SignalMeta(
        timeframe=(timeframe or meta.timeframe).strip().upper()[:10],
        analysis=(analysis or meta.analysis).strip().upper()[:18],
        volatility=(volatility or meta.volatility).strip().upper()[:12],
        strategy=(strategy or meta.strategy).strip().upper()[:22],
        confidence=(confidence or meta.confidence).strip().upper()[:12],
        trend=meta.trend,
        notes=tuple(str(item).strip() for item in notes if str(item).strip())[:3] if notes else meta.notes,
        created_at=created_at or meta.created_at,
    )
    layout = _layout(len(targets))
    seed = _hex_seed(instrument.display, side, entry_text, stop_text, *targets)
    img = _load_theme_canvas(layout.height)
    draw = ImageDraw.Draw(img, "RGBA")

    if brand.upper() != "VORDEXFX":
        brand_box = (382, 178, 1032, 278)
        draw.rounded_rectangle(brand_box, radius=24, fill=(2, 7, 22, 236), outline=PURPLE + (200,), width=2)
        _center_text(draw, brand_box, brand, _fit_font(draw, brand, brand_box[2] - brand_box[0] - 40, 54, 18), WHITE)

    _draw_signal_type(draw, layout.signal_box, side)
    _draw_symbol(draw, layout.symbol_box, instrument)
    _draw_value_row(draw, layout.entry_box, "ENTRY", entry_text, CYAN, "EN")
    _draw_value_row(draw, layout.stop_box, "STOP LOSS", stop_text, RED, "SL", fill=(31, 5, 16, 242))
    _draw_targets(draw, img, layout.target_strip_box, layout.target_start_y, targets, side)
    _draw_value_row(draw, layout.risk_box, "RISK", risk_text, PURPLE, "RK", fill=(23, 10, 43, 242))
    _draw_market_chart(draw, (28, 742, 374, 1110), side, seed)
    _draw_details(draw, layout.details_box, meta)
    _draw_notes(draw, layout.notes_box, meta.notes)
    _draw_footer(draw, layout.footer_box, handle)

    fd, path = tempfile.mkstemp(prefix="vordex_signal_", suffix=".png")
    os.close(fd)
    img.convert("RGB").save(path, format="PNG", optimize=True)
    return path
