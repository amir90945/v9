from __future__ import annotations

import asyncio
import io
import logging
import re
import uuid
import warnings
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from config import SETTINGS, is_admin
from core.db import load_db, next_id, with_db
from core.domain import (
    DISCOUNT_TIERS,
    activate_vip,
    add_points,
    apply_referral,
    assign_discount_from_pool,
    audit,
    claim_vip_order_approval,
    complete_mission,
    create_reward_request,
    discount_stock_snapshot,
    ensure_discount_system,
    ensure_referral,
    finalize_vip_order_approval,
    find_vip_order,
    is_vip,
    payment_settings_ready,
    projected_vip_expiry,
    record_event,
    recover_stale_order_claim,
    refill_discount_pool,
    register_user,
    release_discount,
    release_vip_order_approval,
    reserve_discount,
    resolve_registered_user_id,
    return_discount_to_pool,
    stale_vip_order_claims,
    store_vip_order_processing_invite,
    validate_discount,
)
from core.heartbeat import write_heartbeat
from core.process_lock import acquire_single_instance
from core.rate_limit import allow as rate_limit_allow
from core.utils import (
    chunk_text,
    configure_logging,
    display_dt,
    esc,
    parse_dt,
    parse_finite_float,
    parse_positive_int,
    utc_iso,
    utc_now,
)
from modules.admin_access import (
    PERMISSION_EDUCATION,
    PERMISSION_SIGNALS,
    delegated_admins,
    get_delegated_admin,
    normalize_admin_id,
    remove_delegated_admin,
    toggle_permission,
    upsert_delegated_admin,
)
from modules.admin_access import (
    has_permission as delegated_has_permission,
)
from modules.admin_access import (
    is_any_admin as db_is_any_admin,
)
from modules.advanced_features import (
    ALERT_ASSETS,
    SIGNAL_RESULTS,
    active_ban,
    create_price_alert,
    delete_price_alert,
    find_registered_user,
    random_reward_recipients,
    record_user_reward,
    register_signal_record,
    rewards_for_user,
    set_reward_points,
    set_signal_result,
    set_user_ban,
    signal_channel_stats,
    transactions_csv,
    triggered_price_alerts,
    unban_user,
    update_reward_status,
    user_price_alerts,
    user_segments,
    users_csv,
)
from modules.calculator import calculate_position_size
from modules.contest import (
    add_candle_guess,
    add_chart_answer,
    add_price_guess,
    end_candle_contest,
    end_chart_contest,
    end_price_contest,
    get_open_candle_contest,
    get_open_chart_contest,
    get_open_price_contest,
    get_unsettled_price_contest,
    mark_deadline_notification_result,
    refresh_all_contests,
    start_candle_contest,
    start_chart_contest,
    start_price_contest,
)
from modules.iran_prices import IranMarketQuote, fetch_iran_market_snapshot
from modules.league import get_league, get_level
from modules.prices import fetch_price
from modules.support import (
    admin_tickets,
    append_ticket_message,
    create_faq,
    create_ticket,
    delete_faq,
    find_faq,
    find_ticket,
    set_ticket_status,
    user_tickets,
)
from modules.vip import check_expired_vips, restore_vip_channel_access

logger = logging.getLogger(__name__)
warnings.filterwarnings("ignore", message="If 'per_message=False'.*", category=PTBUserWarning)

(
    BUY_COUPON,
    BUY_RECEIPT,
    CALC_SYMBOL,
    CALC_BALANCE,
    CALC_RISK,
    CALC_ENTRY,
    CALC_SL,
    PRICE_GUESS,
    CANDLE_GUESS,
    SIG_SYMBOL,
    SIG_TYPE,
    SIG_ENTRY,
    SIG_TP,
    SIG_SL,
    SIG_RISK,
    SIG_TARGET,
    VIP_FIELD_VALUE,
    DISC_PERCENT,
    DISC_SEND_UID,
    DISC_SEND_PERCENT,
    LESSON_INPUT,
    PRICE_CONTEST_SYMBOL,
    PRICE_CONTEST_MEDIA,
    PRICE_CONTEST_DURATION,
    PRICE_CONTEST_FINAL,
    CHART_CONTEST_INPUT,
    CHART_CONTEST_FINAL,
    CANDLE_CONTEST_FINAL,
    MISSION_INPUT,
    VIP_EXT_UID,
    VIP_EXT_DAYS,
    CHART_CONTEST_DURATION,
    CANDLE_CONTEST_DURATION,
    MISSION_MANUAL_UID,
    MISSION_MANUAL_ID,
    TICKET_NEW_MESSAGE,
    TICKET_USER_REPLY,
    TICKET_ADMIN_REPLY,
    FAQ_ADD_QUESTION,
    FAQ_ADD_ANSWER,
    CONTEST_REWARD_INPUT,
    PRICE_ALERT_ASSET,
    PRICE_ALERT_CONDITION,
    PRICE_ALERT_VALUE,
    USDT_CONVERT_AMOUNT,
    ADMIN_USER_SEARCH,
    ADMIN_USER_POINTS,
    ADMIN_USER_BAN_REASON,
    BROADCAST_SEGMENT,
    BROADCAST_MESSAGE,
    DISC_RANDOM_PERCENT,
    DISC_RANDOM_COUNT,
    REWARD_POINTS_INPUT,
    SIG_TIMEFRAME,
    SIG_ANALYSIS,
    SIG_VOLATILITY,
    SIG_STRATEGY,
    SIG_CONFIDENCE,
    SIG_NOTES,
    ADMIN_ADD_ID,
) = range(60)

SYMBOLS = ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "XAGUSD", "US100", "BTCUSD"]


def back(callback: str) -> list[list[InlineKeyboardButton]]:
    return [[InlineKeyboardButton("🔙 بازگشت", callback_data=callback)]]


def webapp_row() -> list[InlineKeyboardButton] | None:
    if not SETTINGS.has_webapp:
        return None
    parsed = urlparse(SETTINGS.webapp_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["bot"] = SETTINGS.bot_username
    url = urlunparse(parsed._replace(query=urlencode(query)))
    return [InlineKeyboardButton("🚀 ورود به اپ حرفه‌ای", web_app=WebAppInfo(url=url))]


def with_webapp(rows: list[list[InlineKeyboardButton]]) -> list[list[InlineKeyboardButton]]:
    row = webapp_row()
    return ([row] if row else []) + rows


def _is_any_admin(user_id: int | str) -> bool:
    return db_is_any_admin(load_db(), user_id)


def _has_admin_permission(user_id: int | str, permission: str) -> bool:
    return delegated_has_permission(load_db(), user_id, permission)


def main_menu(user_id: int | str) -> list[list[InlineKeyboardButton]]:
    rows = [
        [InlineKeyboardButton("💎 خرید اشتراک VIP", callback_data="u_vip"), InlineKeyboardButton("📚 آموزش", callback_data="u_edu")],
        [
            InlineKeyboardButton("🧮 ماشین‌حساب ریسک", callback_data="u_calc"),
            InlineKeyboardButton("💹 قیمت بازار", callback_data="u_price"),
        ],
        [
            InlineKeyboardButton("🏆 امتیاز و لیگ من", callback_data="u_score"),
            InlineKeyboardButton("🎯 مسابقه‌ها", callback_data="u_contests"),
        ],
        [
            InlineKeyboardButton("👥 لینک معرف", callback_data="u_referral"),
            InlineKeyboardButton("🎁 فروشگاه جوایز", callback_data="u_rewards"),
        ],
        [
            InlineKeyboardButton("✅ مأموریت‌ها", callback_data="u_missions"),
            InlineKeyboardButton("🏅 لیدربورد", callback_data="u_leaderboard"),
        ],
        [InlineKeyboardButton("🎫 پشتیبانی", callback_data="u_support"), InlineKeyboardButton("❓ سوالات متداول", callback_data="u_faq")],
        [InlineKeyboardButton("🎁 جایزه‌های من", callback_data="u_my_rewards")],
    ]
    if _is_any_admin(user_id):
        rows.append([InlineKeyboardButton("🛠 پنل ادمین", callback_data="admin_home")])
    return with_webapp(rows)


def admin_menu(user_id: int | str) -> list[list[InlineKeyboardButton]]:
    if not is_admin(user_id):
        rows: list[list[InlineKeyboardButton]] = []
        if _has_admin_permission(user_id, PERMISSION_SIGNALS):
            rows.append([
                InlineKeyboardButton("📡 ارسال سیگنال", callback_data="a_signal"),
                InlineKeyboardButton("📈 نتایج سیگنال", callback_data="a_signal_results"),
            ])
        if _has_admin_permission(user_id, PERMISSION_EDUCATION):
            rows.append([InlineKeyboardButton("📚 مدیریت آموزش", callback_data="a_edu")])
        rows.append([InlineKeyboardButton("🔙 منوی اصلی", callback_data="home")])
        return rows

    return [
        [
            InlineKeyboardButton("📡 ارسال سیگنال", callback_data="a_signal"),
            InlineKeyboardButton("📥 پرداخت‌های معلق", callback_data="a_pending"),
        ],
        [
            InlineKeyboardButton("💳 تنظیمات VIP", callback_data="a_vip_settings"),
            InlineKeyboardButton("🎟 مدیریت تخفیف", callback_data="a_disc"),
        ],
        [InlineKeyboardButton("📚 مدیریت آموزش", callback_data="a_edu"), InlineKeyboardButton("🎯 مسابقه‌ها", callback_data="a_contest")],
        [InlineKeyboardButton("✅ مأموریت‌ها", callback_data="a_missions"), InlineKeyboardButton("👑 تمدید VIP", callback_data="a_vip_ext")],
        [
            InlineKeyboardButton("🎁 درخواست جوایز", callback_data="a_reward_requests"),
            InlineKeyboardButton("📊 داشبورد", callback_data="a_dashboard"),
        ],
        [InlineKeyboardButton("📜 لاگ ادمین", callback_data="a_logs"), InlineKeyboardButton("🏆 لیدربورد", callback_data="a_leaderboard")],
        [InlineKeyboardButton("🎫 مدیریت تیکت‌ها", callback_data="a_tickets"), InlineKeyboardButton("❓ مدیریت سوالات", callback_data="a_faq")],
        [InlineKeyboardButton("📊 آمار مسابقه‌ها", callback_data="a_contest_stats"), InlineKeyboardButton("📈 نتایج سیگنال", callback_data="a_signal_results")],
        [InlineKeyboardButton("👥 مدیریت کاربران", callback_data="a_users"), InlineKeyboardButton("📣 ارسال همگانی", callback_data="a_broadcast")],
        [InlineKeyboardButton("🎁 جوایز کاربران", callback_data="a_user_rewards"), InlineKeyboardButton("⚙️ امتیاز جوایز", callback_data="a_reward_points")],
        [InlineKeyboardButton("👮 مدیریت ادمین‌ها", callback_data="a_admins")],
        [InlineKeyboardButton("📥 خروجی CSV", callback_data="a_export_csv")],
        [InlineKeyboardButton("🔙 منوی اصلی", callback_data="home")],
    ]


async def require_admin(
    update: Update,
    permission: str | None = None,
    *,
    allow_limited: bool = False,
) -> bool:
    user = update.effective_user
    allowed = False
    if user:
        if is_admin(user.id):
            allowed = True
        elif permission:
            allowed = _has_admin_permission(user.id, permission)
        elif allow_limited:
            allowed = _is_any_admin(user.id)
    if allowed:
        return True
    if update.callback_query:
        await update.callback_query.answer("❌ شما به این بخش دسترسی ندارید.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("❌ شما به این بخش دسترسی ندارید.")
    return False


async def edit(query, text: str, rows: list[list[InlineKeyboardButton]] | None = None) -> None:
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=InlineKeyboardMarkup(rows) if rows else None,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            logger.warning("Could not edit Telegram message: %s", exc)
    except TelegramError:
        logger.exception("Could not edit Telegram message")


async def reply(update: Update, text: str, rows: list[list[InlineKeyboardButton]] | None = None) -> None:
    await update.effective_message.reply_text(
        text=text,
        reply_markup=InlineKeyboardMarkup(rows) if rows else None,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def mark_callback_message(query, suffix: str) -> None:
    """Update either a text message or a photo caption after an admin action."""
    try:
        if query.message.photo:
            base = query.message.caption_html or esc(query.message.caption or "")
            await query.edit_message_caption(caption=base + suffix, parse_mode=ParseMode.HTML, reply_markup=None)
        else:
            base = query.message.text_html or esc(query.message.text or "")
            await query.edit_message_text(text=base + suffix, parse_mode=ParseMode.HTML, reply_markup=None)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            logger.warning("Could not mark callback message: %s", exc)
    except TelegramError:
        logger.exception("Could not mark callback message")


def register_current_user(update: Update) -> None:
    if not update.effective_user:
        return
    with_db(lambda db: register_user(db, update.effective_user))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return

    def mutate(db: dict) -> tuple[bool, int | None]:
        was_new = str(user.id) not in db.setdefault("users", {})
        register_user(db, user)
        inviter: int | None = None
        if was_new and context.args:
            ok, _, inviter = apply_referral(db, user.id, context.args[0])
            if not ok:
                inviter = None
        return was_new, inviter

    _, inviter = with_db(mutate)
    if inviter:
        try:
            await context.bot.send_message(inviter, "🎉 یک کاربر جدید با لینک معرف شما وارد ربات شد.")
        except TelegramError:
            logger.info("Could not notify referrer %s", inviter)

    destination = context.args[0].lower() if context.args else ""
    web_destinations = {
        "web_calc": ("🧮 برای شروع ماشین‌حساب روی دکمه زیر بزنید.", "u_calc", "شروع ماشین‌حساب"),
        "web_vip": ("💎 برای مشاهده وضعیت و گزینه‌های VIP روی دکمه زیر بزنید.", "u_vip", "مشاهده VIP"),
        "web_edu": ("📚 برای ورود به کتابخانه آموزشی روی دکمه زیر بزنید.", "u_edu", "ورود به آموزش"),
        "web_contests": ("🎯 برای مشاهده مسابقات روی دکمه زیر بزنید.", "u_contests", "مشاهده مسابقات"),
    }
    if destination in web_destinations:
        text, callback, label = web_destinations[destination]
        await reply(
            update,
            text,
            [[InlineKeyboardButton(label, callback_data=callback)], [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")]],
        )
        return

    await reply(
        update,
        "🏠 <b>به VordexFX PRO خوش آمدی</b>\nاز منوی زیر یک گزینه را انتخاب کن:",
        main_menu(user.id),
    )


async def home_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    register_current_user(update)
    await edit(query, "🏠 <b>منوی اصلی</b>", main_menu(query.from_user.id))
    return ConversationHandler.END


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await reply(update, "عملیات لغو شد.", main_menu(update.effective_user.id))
    return ConversationHandler.END


def _ascii_digits(value: str) -> str:
    table = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return str(value).translate(table)


def _normalize_card_number(value: str) -> str:
    digits = "".join(ch for ch in _ascii_digits(value) if ch.isdigit())
    if len(digits) != 16:
        raise ValueError("شماره کارت باید دقیقاً ۱۶ رقم باشد.")
    return "-".join(digits[index : index + 4] for index in range(0, 16, 4))


def _payment_unavailable_text() -> str:
    return (
        "⚠️ <b>خرید VIP موقتاً غیرفعال است.</b>\n"
        "ادمین باید قیمت، شماره کارت ۱۶رقمی، نام صاحب کارت و مدت اشتراک را کامل کند."
    )


def _order_caption(order: dict[str, Any]) -> str:
    status_labels = {
        "pending": "⏳ در انتظار بررسی",
        "approving": "🔄 در حال تأیید",
        "approved": "✅ تأییدشده",
        "rejected": "❌ ردشده",
    }
    username = str(order.get("username") or "").strip()
    user_label = f"@{esc(username)}" if username else "بدون یوزرنیم"
    return (
        "💳 <b>سفارش VIP</b>\n"
        f"👤 {esc(order.get('first_name') or 'کاربر')} — {user_label}\n"
        f"🆔 کاربر: <code>{esc(order.get('user_id'))}</code>\n"
        f"💰 مبلغ پایه: <b>{int(order.get('base_price', order.get('price', 0)) or 0):,} تومان</b>\n"
        f"💵 مبلغ نهایی: <b>{int(order.get('price', 0) or 0):,} تومان</b>\n"
        f"🎟 تخفیف: <b>{int(order.get('discount_percent', 0) or 0)}٪</b> — "
        f"<code>{esc(order.get('coupon') or '—')}</code>\n"
        f"📦 سفارش: <code>{esc(order.get('order_id'))}</code>\n"
        f"📌 وضعیت: <b>{status_labels.get(str(order.get('status')), esc(order.get('status') or '—'))}</b>\n"
        f"🕒 ثبت: <b>{display_dt(order.get('created_at'))}</b>"
    )


def _order_keyboard(order: dict[str, Any], *, page: int | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if order.get("status") == "pending":
        rows.append(
            [
                InlineKeyboardButton("✅ تأیید امن", callback_data=f"approve:{order['order_id']}"),
                InlineKeyboardButton("❌ رد", callback_data=f"reject:{order['order_id']}"),
            ]
        )
    if page is not None:
        rows.append([InlineKeyboardButton("🔙 فهرست سفارش‌ها", callback_data=f"a_pending:{max(0, page)}")])
    return InlineKeyboardMarkup(rows)


async def _notify_admins_about_order(bot, order: dict[str, Any]) -> bool:
    caption = _order_caption(order)
    keyboard = _order_keyboard(order)
    success = False
    for admin_id in SETTINGS.admin_ids:
        try:
            if order.get("receipt_file_id"):
                await bot.send_photo(
                    admin_id,
                    order["receipt_file_id"],
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            else:
                await bot.send_message(admin_id, caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
            success = True
        except TelegramError:
            logger.exception("Could not notify admin %s about order %s", admin_id, order.get("order_id"))
    return success


def _notification_retry_at(attempts: int) -> str:
    delay_seconds = min(21_600, 60 * (2 ** min(max(1, attempts), 8)))
    return utc_iso(utc_now() + timedelta(seconds=delay_seconds))


def _notification_due(order: dict[str, Any], prefix: str) -> bool:
    retry_at = parse_dt(order.get(f"{prefix}_notification_next_retry_at"))
    return retry_at is None or retry_at <= utc_now()


def _mark_order_admin_notified(db: dict[str, Any], order_id: str) -> None:
    order = find_vip_order(db, order_id)
    if order:
        order["admin_notified_at"] = utc_iso()
        order["admin_notification_last_error"] = None
        order["admin_notification_next_retry_at"] = None


def _mark_order_admin_notify_failed(db: dict[str, Any], order_id: str) -> None:
    order = find_vip_order(db, order_id)
    if order:
        attempts = int(order.get("admin_notification_attempts", 0) or 0) + 1
        order["admin_notification_attempts"] = attempts
        order["admin_notification_last_error"] = "all admin notifications failed"
        order["admin_notification_next_retry_at"] = _notification_retry_at(attempts)


async def _notify_order_user(bot, order: dict[str, Any]) -> bool:
    status = order.get("status")
    if status == "approved":
        text = (
            "✅ <b>پرداخت شما تأیید شد.</b>\n"
            f"اشتراک تا <b>{display_dt(order.get('expires_at'))}</b> فعال است."
        )
        if order.get("invite_link"):
            text += f"\n\n🔗 لینک یک‌بارمصرف ورود به کانال VIP:\n{esc(order['invite_link'])}"
    elif status == "rejected":
        text = "❌ سفارش VIP شما تأیید نشد. برای پیگیری با پشتیبانی تماس بگیرید."
    else:
        return False
    try:
        await bot.send_message(int(order["user_id"]), text, parse_mode=ParseMode.HTML)
        return True
    except TelegramError:
        logger.exception("Could not notify order user %s for %s", order.get("user_id"), order.get("order_id"))
        return False


def _mark_order_user_notification(db: dict[str, Any], order_id: str, success: bool) -> None:
    order = find_vip_order(db, order_id)
    if not order:
        return
    if success:
        order["user_notified_at"] = utc_iso()
        order["user_notification_last_error"] = None
        order["user_notification_next_retry_at"] = None
    else:
        attempts = int(order.get("user_notification_attempts", 0) or 0) + 1
        order["user_notification_attempts"] = attempts
        order["user_notification_last_error"] = "telegram delivery failed"
        order["user_notification_next_retry_at"] = _notification_retry_at(attempts)


# ───────────────────────────────── VIP purchase ──────────────────────────────
async def u_vip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    register_current_user(update)
    db = load_db()
    settings = db.get("vip_settings", {})
    price = int(settings.get("price", 0) or 0)
    vip = db.get("vip_users", {}).get(str(query.from_user.id), {})
    status_line = ""
    if is_vip(db, query.from_user.id):
        status_line = f"\n✅ اشتراک فعال تا: <b>{display_dt(vip.get('expires_at'))}</b>\n"
    pending = next(
        (
            order
            for order in reversed(db.get("vip_orders", []))
            if str(order.get("user_id")) == str(query.from_user.id)
            and order.get("status") in {"pending", "approving"}
        ),
        None,
    )
    if pending:
        status_line += f"\n⏳ یک سفارش در حال بررسی دارید: <code>{esc(pending.get('order_id'))}</code>\n"
    ready = payment_settings_ready(db)
    purchase_rows = (
        [
            [
                InlineKeyboardButton("✅ کوپن دارم", callback_data="buy_has_coupon"),
                InlineKeyboardButton("❌ بدون کوپن", callback_data="buy_no_coupon"),
            ],
            back("home")[0],
        ]
        if ready
        else [back("home")[0]]
    )
    guidance = "پس از پرداخت، فقط تصویر فیش را ارسال کنید." if ready else _payment_unavailable_text()
    await edit(
        query,
        "💎 <b>اشتراک VIP</b>\n\n"
        f"💰 مبلغ: <b>{price:,} تومان</b>\n"
        f"💳 شماره کارت: <code>{esc(settings.get('card_number') or 'تنظیم نشده')}</code>\n"
        f"👤 به نام: <b>{esc(settings.get('owner_name') or 'تنظیم نشده')}</b>\n"
        f"🗓 مدت اشتراک: <b>{int(settings.get('duration_days', 30) or 30)} روز</b>\n"
        f"{status_line}\n{guidance}",
        with_webapp(purchase_rows),
    )
    return ConversationHandler.END



async def buy_has_coupon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if not payment_settings_ready(load_db()):
        await edit(query, _payment_unavailable_text(), back("u_vip"))
        return ConversationHandler.END
    await edit(query, "🎟 کد تخفیف را ارسال کنید:", back("u_vip"))
    return BUY_COUPON



async def buy_no_coupon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if not payment_settings_ready(load_db()):
        await edit(query, _payment_unavailable_text(), back("u_vip"))
        return ConversationHandler.END
    context.user_data["buy_coupon"] = None
    await edit(query, "📸 تصویر فیش پرداخت را ارسال کنید:", back("u_vip"))
    return BUY_RECEIPT



async def buy_coupon_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    code = (update.message.text or "").strip().upper()

    def validate(db: dict):
        return validate_discount(db, code, update.effective_user.id)

    valid, message, item = with_db(validate)
    if not valid or not item:
        await reply(update, f"❌ {esc(message)}\nدوباره کد را وارد کنید یا /cancel بزنید.")
        return BUY_COUPON
    context.user_data["buy_coupon"] = code
    context.user_data["buy_discount_percent"] = int(item["percent"])
    price = int(load_db().get("vip_settings", {}).get("price", 0) or 0)
    final_price = max(0, round(price * (100 - int(item["percent"])) / 100))
    if final_price == 0:
        await reply(update, "✅ کوپن ۱۰۰٪ معتبر است؛ سفارش برای تأیید ادمین ثبت می‌شود.")
        await submit_vip_order(update, context, receipt_file_id=None)
        return ConversationHandler.END
    await reply(
        update, f"✅ کوپن <b>{item['percent']}٪</b> اعمال شد. مبلغ نهایی: <b>{final_price:,} تومان</b>\nاکنون تصویر فیش را ارسال کنید."
    )
    return BUY_RECEIPT


def _create_pending_order(
    db: dict,
    user: Any,
    coupon_code: str | None,
    receipt_file_id: str | None,
) -> tuple[dict | None, str | None]:
    if not payment_settings_ready(db):
        return None, "تنظیمات پرداخت VIP کامل نیست."
    existing = next(
        (
            order
            for order in db.setdefault("vip_orders", [])
            if str(order.get("user_id")) == str(user.id)
            and order.get("status") in {"pending", "approving"}
        ),
        None,
    )
    if existing:
        return None, "یک سفارش در حال بررسی دارید."

    price = int(db.get("vip_settings", {}).get("price", 0) or 0)
    discount = None
    if coupon_code:
        valid, message, discount = validate_discount(db, coupon_code, user.id)
        if not valid or not discount:
            return None, message

    percent = int(discount.get("percent", 0)) if discount else 0
    final_price = max(0, round(price * (100 - percent) / 100))
    if final_price > 0 and not receipt_file_id:
        return None, "برای این سفارش باید تصویر فیش ارسال شود."

    order_id = uuid.uuid4().hex[:10].upper()
    order = {
        "order_id": order_id,
        "user_id": int(user.id),
        "username": user.username or "",
        "first_name": user.first_name or "",
        "base_price": price,
        "discount_percent": percent,
        "price": final_price,
        "coupon": coupon_code or "",
        "receipt_file_id": receipt_file_id,
        "status": "pending",
        "created_at": utc_iso(),
        "admin_notified_at": None,
        "admin_notification_attempts": 0,
        "user_notified_at": None,
        "user_notification_attempts": 0,
    }
    if discount:
        reserve_discount(discount, order_id)
    db["vip_orders"].append(order)
    return order, None



async def submit_vip_order(update: Update, context: ContextTypes.DEFAULT_TYPE, receipt_file_id: str | None) -> bool:
    coupon = context.user_data.get("buy_coupon")
    order, error = with_db(lambda db: _create_pending_order(db, update.effective_user, coupon, receipt_file_id))
    if not order:
        await reply(update, f"❌ {esc(error or 'ثبت سفارش انجام نشد.')}", main_menu(update.effective_user.id))
        return False

    notified = await _notify_admins_about_order(context.bot, order)
    with_db(
        lambda db: _mark_order_admin_notified(db, order["order_id"])
        if notified
        else _mark_order_admin_notify_failed(db, order["order_id"])
    )
    note = "" if notified else "\n⚠️ اعلان ادمین موقتاً ناموفق بود و ربات خودکار دوباره تلاش می‌کند."
    await reply(
        update,
        f"✅ سفارش <code>{order['order_id']}</code> ثبت شد و در انتظار بررسی است.{note}",
        main_menu(update.effective_user.id),
    )
    context.user_data.pop("buy_coupon", None)
    context.user_data.pop("buy_discount_percent", None)
    return True



async def buy_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    photo = update.message.photo[-1] if update.message and update.message.photo else None
    if not photo:
        await reply(update, "❌ لطفاً فیش را به‌صورت تصویر ارسال کنید.")
        return BUY_RECEIPT
    await submit_vip_order(update, context, photo.file_id)
    return ConversationHandler.END


async def buy_receipt_invalid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await reply(update, "❌ فقط تصویر فیش قابل قبول است. تصویر را ارسال کنید یا /cancel بزنید.")
    return BUY_RECEIPT


async def admin_approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer("در حال تأیید امن…")
    order_id = query.data.split(":", 1)[1]
    admin_id = int(query.from_user.id)

    claimed = with_db(lambda db: claim_vip_order_approval(db, order_id, admin_id))
    if not claimed:
        await mark_callback_message(query, "\n\n⚠️ <b>این سفارش قبلاً پردازش شده یا در حال پردازش است.</b>")
        return

    days = int(load_db().get("vip_settings", {}).get("duration_days", 30) or 30)
    expiry = projected_vip_expiry(load_db(), claimed["user_id"], days)
    invite_url: str | None = None
    try:
        invite_url = await restore_vip_channel_access(context.bot, int(claimed["user_id"]), utc_iso(expiry))
        stored = with_db(
            lambda db: store_vip_order_processing_invite(db, order_id, admin_id, invite_url or "")
        )
        if not stored:
            if invite_url:
                await context.bot.revoke_chat_invite_link(
                    chat_id=SETTINGS.private_channel_id,
                    invite_link=invite_url,
                )
            with_db(
                lambda db: release_vip_order_approval(
                    db, order_id, admin_id, "approval claim changed before finalization"
                )
            )
            await mark_callback_message(query, "\n\n⚠️ <b>سفارش توسط عملیات دیگری تغییر کرده است.</b>")
            return
    except Exception as exc:
        logger.exception("Could not prepare VIP channel access for order %s", order_id)
        error_text = str(exc)
        with_db(lambda db, error=error_text: release_vip_order_approval(db, order_id, admin_id, error))
        await mark_callback_message(
            query,
            "\n\n❌ <b>تأیید انجام نشد؛ ساخت لینک یا دسترسی کانال ناموفق بود. سفارش همچنان معلق است.</b>",
        )
        return

    try:
        approved = with_db(
            lambda db: finalize_vip_order_approval(db, order_id, admin_id, invite_url or "", expiry)
        )
    except Exception as exc:
        logger.exception("Could not finalize approved order %s", order_id)
        error_text = str(exc)
        with_db(lambda db, error=error_text: release_vip_order_approval(db, order_id, admin_id, error))
        try:
            if invite_url:
                await context.bot.revoke_chat_invite_link(
                    chat_id=SETTINGS.private_channel_id,
                    invite_link=invite_url,
                )
        except TelegramError:
            logger.exception("Could not revoke unused invite link for order %s", order_id)
        await mark_callback_message(query, "\n\n❌ <b>ثبت نهایی تأیید ناموفق بود؛ سفارش معلق باقی ماند.</b>")
        return

    if not approved:
        try:
            if invite_url:
                await context.bot.revoke_chat_invite_link(
                    chat_id=SETTINGS.private_channel_id,
                    invite_link=invite_url,
                )
        except TelegramError:
            logger.exception("Could not revoke unused invite link for order %s", order_id)
        await mark_callback_message(query, "\n\n⚠️ <b>سفارش توسط عملیات دیگری پردازش شده است.</b>")
        return

    notified = await _notify_order_user(context.bot, approved)
    with_db(lambda db: _mark_order_user_notification(db, order_id, notified))
    suffix = "\n\n✅ <b>تأیید شد و لینک ورود ساخته شد.</b>"
    if not notified:
        suffix += "\n⚠️ ارسال پیام به کاربر ناموفق بود؛ ربات خودکار دوباره تلاش می‌کند."
    await mark_callback_message(query, suffix)



async def admin_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    order_id = query.data.split(":", 1)[1]

    def reject(db: dict) -> tuple[dict | None, str | None]:
        order = find_vip_order(db, order_id)
        if not order or order.get("status") != "pending":
            return None, "سفارش قبلاً پردازش شده، در حال تأیید است یا وجود ندارد."
        release_discount(db, order)
        order.update(
            {
                "status": "rejected",
                "rejected_at": utc_iso(),
                "rejected_by": int(query.from_user.id),
                "user_notified_at": None,
                "user_notification_attempts": 0,
            }
        )
        audit(db, query.from_user.id, "reject_vip", order_id)
        return dict(order), None

    rejected, error = with_db(reject)
    if not rejected:
        await mark_callback_message(query, f"\n\n⚠️ <b>{esc(error or 'رد سفارش انجام نشد.')}</b>")
        return
    notified = await _notify_order_user(context.bot, rejected)
    with_db(lambda db: _mark_order_user_notification(db, order_id, notified))
    suffix = "\n\n❌ <b>رد شد</b>"
    if not notified:
        suffix += "\n⚠️ پیام کاربر در صف تلاش مجدد قرار گرفت."
    await mark_callback_message(query, suffix)



# ───────────────────────────── Risk calculator ────────────────────────────────
async def u_calc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    rows = with_webapp([[InlineKeyboardButton(symbol, callback_data=f"calc:{symbol}")] for symbol in SYMBOLS] + back("home"))
    await edit(query, "🧮 <b>ماشین‌حساب مدیریت ریسک</b>\nنماد را انتخاب کنید:", rows)
    return CALC_SYMBOL


async def calc_symbol(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data["calc"] = {"symbol": query.data.split(":", 1)[1]}
    await edit(query, "💰 موجودی حساب به دلار را وارد کنید؛ مثال: <code>1000</code>", back("u_calc"))
    return CALC_BALANCE


async def calc_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["calc"]["balance"] = parse_finite_float(update.message.text, positive=True, maximum=1_000_000_000)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}\nعدد معتبر وارد کنید:")
        return CALC_BALANCE
    rows = [
        [
            InlineKeyboardButton("۰.۵٪", callback_data="risk:0.5"),
            InlineKeyboardButton("۱٪", callback_data="risk:1"),
            InlineKeyboardButton("۲٪", callback_data="risk:2"),
            InlineKeyboardButton("۳٪", callback_data="risk:3"),
        ],
        [InlineKeyboardButton("✏️ ورود دستی", callback_data="risk:manual")],
    ]
    await reply(update, "📉 درصد ریسک را انتخاب کنید:", rows)
    return CALC_RISK


async def calc_risk_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]
    if value == "manual":
        await edit(query, "📉 درصد ریسک را وارد کنید؛ حداکثر ۲۰:", back("u_calc"))
        return CALC_RISK
    context.user_data["calc"]["risk"] = float(value)
    await edit(query, "📍 قیمت ورود را وارد کنید:", back("u_calc"))
    return CALC_ENTRY


async def calc_risk_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["calc"]["risk"] = parse_finite_float(update.message.text, positive=True, maximum=20)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return CALC_RISK
    await reply(update, "📍 قیمت ورود را وارد کنید:")
    return CALC_ENTRY


async def calc_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["calc"]["entry"] = parse_finite_float(update.message.text, positive=True, maximum=1_000_000_000_000_000)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return CALC_ENTRY
    await reply(update, "🛑 قیمت حد ضرر را وارد کنید:")
    return CALC_SL


async def calc_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not rate_limit_allow(update.effective_user.id, "risk_calculation", 2):
        await reply(update, "⏳ لطفاً دو ثانیه صبر کنید و دوباره ارسال کنید.")
        return CALC_SL
    try:
        stop = parse_finite_float(update.message.text, positive=True, maximum=1_000_000_000_000_000)
        data = context.user_data["calc"]
        result = calculate_position_size(
            symbol=data["symbol"],
            balance_usd=data["balance"],
            risk_percent=data["risk"],
            entry_price=data["entry"],
            stop_price=stop,
            current_price=data["entry"],
        )
    except (ValueError, KeyError) as exc:
        await reply(update, f"❌ {esc(exc)}", [[InlineKeyboardButton("🔁 شروع دوباره", callback_data="u_calc")]])
        return ConversationHandler.END
    except Exception:
        logger.exception("Risk calculator failed")
        await reply(update, "❌ محاسبه انجام نشد. دوباره تلاش کنید.", [[InlineKeyboardButton("🔁 شروع دوباره", callback_data="u_calc")]])
        return ConversationHandler.END

    with_db(lambda db: record_event(db, update.effective_user.id, "risk_calculator"))
    text = (
        "📊 <b>نتیجه مدیریت ریسک</b>\n\n"
        f"📌 نماد: <b>{esc(result['symbol'])}</b>\n"
        f"💰 موجودی: <b>${data['balance']:,.2f}</b>\n"
        f"📉 مبلغ ریسک: <b>${result['risk_amount']:,.2f}</b>\n"
        f"📏 فاصله ورود تا حد ضرر: <b>{result['distance']:,.6f}</b>\n"
        f"📦 حجم پیشنهادی: <b>{result['lot']:.3f} Lot</b>"
    )
    if result["below_minimum"]:
        text += f"\n⚠️ حجم محاسبه‌شده از حداقل {result['min_lot']} لات کمتر است."
    if result.get("note"):
        text += f"\n\nℹ️ {esc(result['note'])}"
    text += "\n\n<i>این ابزار آموزشی است؛ مشخصات قرارداد بروکر خود را بررسی کنید.</i>"
    await reply(
        update,
        text,
        [[InlineKeyboardButton("🔁 محاسبه دوباره", callback_data="u_calc"), InlineKeyboardButton("🏠 خانه", callback_data="home")]],
    )
    return ConversationHandler.END


# ─────────────────────────────── Market prices ─────────────────────────────────
async def u_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    rows = [
        [InlineKeyboardButton("🇮🇷 دلار، تتر و طلای ایران", callback_data="iran_prices")],
        [InlineKeyboardButton("🔔 هشدار قیمت شخصی", callback_data="price_alerts"), InlineKeyboardButton("🪙 تبدیل تتر به تومان", callback_data="usdt_convert")],
        [InlineKeyboardButton("🥇 GOLD", callback_data="price:XAUUSD"), InlineKeyboardButton("EUR/USD", callback_data="price:EURUSD")],
        [InlineKeyboardButton("GBP/USD", callback_data="price:GBPUSD"), InlineKeyboardButton("USD/JPY", callback_data="price:USDJPY")],
        back("home")[0],
    ]
    await edit(query, "💹 بازار موردنظر را انتخاب کنید:", with_webapp(rows))


async def price_fetch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    symbol = query.data.split(":", 1)[1]
    if not rate_limit_allow(query.from_user.id, f"price:{symbol}", 3):
        await query.answer("لطفاً چند ثانیه صبر کنید.", show_alert=False)
        return
    await query.answer("در حال دریافت…")
    try:
        price = await fetch_price(symbol)
        decimals = 2 if symbol == "XAUUSD" else 5 if symbol != "USDJPY" else 3
        text = f"💹 <b>{esc(symbol)}</b>: <code>{price:,.{decimals}f}</code>"
    except ValueError as exc:
        text = f"❌ {esc(exc)}"
    except Exception:
        logger.exception("Price fetch failed for %s", symbol)
        text = "❌ دریافت قیمت ممکن نشد. کمی بعد دوباره تلاش کنید."
    await edit(
        query,
        text,
        [
            [
                InlineKeyboardButton("🔄 تازه‌سازی", callback_data=f"price:{symbol}"),
                InlineKeyboardButton("🔙 بازگشت", callback_data="u_price"),
            ]
        ],
    )


def _format_iran_quote(icon: str, quote: IranMarketQuote) -> str:
    change = ""
    if quote.change_percent is not None:
        arrow = "🟢" if quote.change_percent >= 0 else "🔴"
        change = f"  {arrow} <b>{quote.change_percent:+.2f}%</b>"
    estimate = " <i>(برآوردی)</i>" if quote.estimated else ""
    return f"{icon} <b>{esc(quote.title)}</b>: <code>{quote.price:,.0f}</code> {esc(quote.unit)}{change}{estimate}"


async def iran_prices(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not rate_limit_allow(query.from_user.id, "iran_prices", 4):
        await query.answer("لطفاً چند ثانیه صبر کنید.", show_alert=False)
        return
    await query.answer("در حال دریافت قیمت‌های ایران…")
    force = str(query.data or "") == "iran_prices_refresh"
    try:
        snapshot = await fetch_iran_market_snapshot(force=force)
        updated = display_dt(snapshot.fetched_at)
        lines = [
            "🇮🇷 <b>قیمت بازار ایران</b>",
            "",
            _format_iran_quote("💵", snapshot.dollar),
            _format_iran_quote("🪙", snapshot.tether),
            _format_iran_quote("🥇", snapshot.gold18),
            "",
            f"🕒 آخرین به‌روزرسانی: <b>{esc(updated)}</b>",
            f"📡 منبع: <code>{esc(' | '.join(snapshot.sources))}</code>",
        ]
        if snapshot.stale:
            lines.append("⚠️ سرویس زنده موقتاً قطع است؛ آخرین قیمت ذخیره‌شده نمایش داده می‌شود.")
        if snapshot.dollar.estimated or snapshot.gold18.estimated:
            lines.append("ℹ️ موارد برآوردی از قیمت زنده تتر ایران و انس جهانی محاسبه شده‌اند.")
        lines.append("<i>قیمت‌ها صرفاً اطلاع‌رسانی هستند و ممکن است با بازار لحظه‌ای اختلاف داشته باشند.</i>")
        text = "\n".join(lines)
    except Exception:
        logger.exception("Iran market prices failed")
        text = "❌ دریافت قیمت دلار، تتر و طلای ایران ممکن نشد. کمی بعد دوباره تلاش کنید."
    await edit(
        query,
        text,
        [[
            InlineKeyboardButton("🔄 تازه‌سازی", callback_data="iran_prices_refresh"),
            InlineKeyboardButton("🔙 بازگشت", callback_data="u_price"),
        ]],
    )




async def price_alerts_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    rows = [
        [InlineKeyboardButton("➕ هشدار جدید", callback_data="price_alert_new")],
        [InlineKeyboardButton("📋 هشدارهای من", callback_data="price_alert_list")],
        back("u_price")[0],
    ]
    await edit(query, "🔔 <b>هشدار قیمت شخصی</b>\nهنگامی که قیمت دلار، تتر یا طلای ۱۸ عیار به عدد موردنظر برسد، ربات پیام می‌دهد.", rows)
    return ConversationHandler.END


async def price_alert_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    rows = [
        [InlineKeyboardButton("💵 دلار آزاد", callback_data="pa_asset:dollar")],
        [InlineKeyboardButton("🪙 تتر", callback_data="pa_asset:tether")],
        [InlineKeyboardButton("🥇 طلای ۱۸ عیار", callback_data="pa_asset:gold18")],
        back("price_alerts")[0],
    ]
    await edit(query, "دارایی موردنظر را انتخاب کنید:", rows)
    return PRICE_ALERT_ASSET


async def price_alert_asset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    asset = query.data.split(":", 1)[1]
    if asset not in ALERT_ASSETS:
        await query.answer("دارایی نامعتبر است", show_alert=True)
        return ConversationHandler.END
    context.user_data["price_alert"] = {"asset": asset}
    rows = [[
        InlineKeyboardButton("بالاتر یا مساوی", callback_data="pa_cond:above"),
        InlineKeyboardButton("پایین‌تر یا مساوی", callback_data="pa_cond:below"),
    ], back("price_alerts")[0]]
    await edit(query, f"شرط هشدار برای <b>{ALERT_ASSETS[asset]}</b> را انتخاب کنید:", rows)
    return PRICE_ALERT_CONDITION


async def price_alert_condition(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    condition = query.data.split(":", 1)[1]
    context.user_data.setdefault("price_alert", {})["condition"] = condition
    await edit(query, "قیمت هدف را به تومان وارد کنید؛ مثال: <code>85000</code>", back("price_alerts"))
    return PRICE_ALERT_VALUE


async def price_alert_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.effective_message.text or "").replace(",", "").strip()
    try:
        target = float(raw)
        data = context.user_data.get("price_alert") or {}
        alert = with_db(lambda db: create_price_alert(db, update.effective_user.id, data["asset"], data["condition"], target))
    except (ValueError, KeyError) as exc:
        await reply(update, f"❌ {esc(exc)}")
        return PRICE_ALERT_VALUE
    context.user_data.pop("price_alert", None)
    relation = "بالاتر از" if alert["condition"] == "above" else "پایین‌تر از"
    await reply(update, f"✅ هشدار ثبت شد.\n{ALERT_ASSETS[alert['asset']]} {relation} <b>{alert['target_price']:,.0f}</b> تومان", back("price_alerts"))
    return ConversationHandler.END


async def price_alert_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError:
        pass
    alerts = user_price_alerts(load_db(), query.from_user.id, active_only=True)
    lines = ["📋 <b>هشدارهای فعال من</b>"]
    rows: list[list[InlineKeyboardButton]] = []
    for row in alerts[:20]:
        relation = "≥" if row.get("condition") == "above" else "≤"
        lines.append(f"• #{row['id']} | {ALERT_ASSETS.get(row.get('asset'), row.get('asset'))} {relation} {float(row.get('target_price',0)):,.0f} تومان")
        rows.append([InlineKeyboardButton(f"🗑 حذف هشدار #{row['id']}", callback_data=f"pa_delete:{row['id']}")])
    if not alerts:
        lines.append("هشدار فعالی ندارید.")
    rows.append(back("price_alerts")[0])
    await edit(query, "\n".join(lines), rows)


async def price_alert_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    alert_id = int(query.data.split(":", 1)[1])
    ok = with_db(lambda db: delete_price_alert(db, query.from_user.id, alert_id))
    await query.answer("حذف شد" if ok else "هشدار پیدا نشد", show_alert=True)
    await price_alert_list(update, context)


async def usdt_convert_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await edit(query, "🪙 مقدار تتر را وارد کنید؛ مثال: <code>125.5</code>", back("u_price"))
    return USDT_CONVERT_AMOUNT


async def usdt_convert_amount(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.effective_message.text or "").replace(",", "").strip()
    try:
        amount = float(raw)
        if amount <= 0 or amount > 1_000_000_000:
            raise ValueError("مقدار تتر نامعتبر است")
        snapshot = await fetch_iran_market_snapshot()
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return USDT_CONVERT_AMOUNT
    except Exception:
        logger.exception("USDT converter failed")
        await reply(update, "❌ دریافت قیمت تتر ممکن نشد؛ کمی بعد دوباره تلاش کنید.", back("u_price"))
        return ConversationHandler.END
    toman = amount * snapshot.tether.price
    await reply(
        update,
        f"🪙 <b>{amount:,.4f} USDT</b>\n≈ <b>{toman:,.0f} تومان</b>\n\nقیمت هر تتر: <code>{snapshot.tether.price:,.0f}</code> تومان\nمنبع: {esc(snapshot.tether.source)}",
        [[InlineKeyboardButton("🔁 تبدیل دوباره", callback_data="usdt_convert"), InlineKeyboardButton("🔙 بازار", callback_data="u_price")]],
    )
    return ConversationHandler.END


async def check_price_alerts_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    db = load_db()
    if not any(isinstance(row, dict) and row.get("status") == "active" for row in db.get("price_alerts", [])):
        return
    try:
        snapshot = await fetch_iran_market_snapshot()
        prices = {"dollar": snapshot.dollar.price, "tether": snapshot.tether.price, "gold18": snapshot.gold18.price}
        rows = with_db(lambda database: triggered_price_alerts(database, prices))
    except Exception:
        logger.exception("Price alert check failed")
        return
    for row in rows:
        try:
            relation = "بالاتر از" if row.get("condition") == "above" else "پایین‌تر از"
            await context.bot.send_message(
                int(row["user_id"]),
                f"🔔 <b>هشدار قیمت فعال شد</b>\n{ALERT_ASSETS.get(row.get('asset'), row.get('asset'))} به {float(row.get('trigger_price',0)):,.0f} تومان رسید.\nشرط شما: {relation} {float(row.get('target_price',0)):,.0f} تومان",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            logger.warning("Could not deliver price alert %s", row.get("id"))
            def restore(database: dict[str, Any], alert_id: int = int(row.get("id", 0) or 0)) -> None:
                for item in database.get("price_alerts", []):
                    if isinstance(item, dict) and int(item.get("id", 0) or 0) == alert_id:
                        item["status"] = "active"
                        item["triggered_at"] = None
                        item.pop("trigger_price", None)
                        break
            with_db(restore)

# ─────────────────────── Score, referrals, rewards, missions ─────────────────
async def u_score(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    db = load_db()
    points = int(db.get("user_points", {}).get(str(query.from_user.id), 0))
    vip = db.get("vip_users", {}).get(str(query.from_user.id), {})
    vip_text = f"فعال تا {display_dt(vip.get('expires_at'))}" if is_vip(db, query.from_user.id) else "غیرفعال"
    await edit(
        query,
        "🏆 <b>وضعیت حساب شما</b>\n\n"
        f"⭐ امتیاز: <b>{points}</b>\n"
        f"🎖 سطح: <b>{esc(get_level(points, db))}</b>\n"
        f"🏅 لیگ: <b>{esc(get_league(points))}</b>\n"
        f"💎 VIP: <b>{esc(vip_text)}</b>",
        back("home"),
    )


async def u_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    db = load_db()
    top = sorted(db.get("user_points", {}).items(), key=lambda item: (-int(item[1]), item[0]))[:10]
    lines = ["🏆 <b>لیدربورد TOP 10</b>", ""]
    medals = ["🥇", "🥈", "🥉"]
    for index, (uid, points) in enumerate(top):
        user = db.get("users", {}).get(str(uid), {})
        name = user.get("username") or user.get("first_name") or uid
        prefix = medals[index] if index < 3 else f"{index + 1}."
        lines.append(f"{prefix} {esc(name)} — <b>{int(points)}</b>")
    if not top:
        lines.append("هنوز امتیازی ثبت نشده است.")
    await edit(query, "\n".join(lines), back("home"))


async def u_referral(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = with_db(lambda db: ensure_referral(db, query.from_user.id))
    link = f"https://t.me/{SETTINGS.bot_username}?start={data['code']}"
    await edit(
        query,
        "👥 <b>لینک معرفی شما</b>\n\n"
        f"🔗 <code>{esc(link)}</code>\n\n"
        f"👤 دعوت‌های ثبت‌شده: <b>{len(data.get('invited', []))}</b>\n"
        f"⭐ امتیاز دریافت‌شده: <b>{int(data.get('points_awarded', 0))}</b>\n\n"
        f"هر {SETTINGS.referral_batch_size} دعوت معتبر، {SETTINGS.referral_batch_points} امتیاز دارد.",
        back("home"),
    )


async def u_rewards(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    with_db(ensure_discount_system)
    db = load_db()
    points = int(db.get("user_points", {}).get(str(query.from_user.id), 0))
    rows: list[list[InlineKeyboardButton]] = []
    for item in db.get("settings", {}).get("rewardItems", []):
        icon = "✅" if points >= int(item.get("points", 0)) else "🔒"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{icon} {item.get('name')} ({int(item.get('points', 0))} امتیاز)", callback_data=f"redeem:{item.get('id')}"
                )
            ]
        )
    rows += back("home")
    await edit(query, f"🎁 <b>فروشگاه جوایز</b>\n⭐ امتیاز شما: <b>{points}</b>", with_webapp(rows))


async def redeem_reward(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        reward_id = int(query.data.split(":", 1)[1])
    except ValueError:
        await query.answer("جایزه نامعتبر است.", show_alert=True)
        return

    def redeem(db: dict) -> tuple[str, dict | None, str | None]:
        ensure_discount_system(db)
        uid = str(query.from_user.id)
        item = next((item for item in db.get("settings", {}).get("rewardItems", []) if int(item.get("id", -1)) == reward_id), None)
        if not item:
            return "error", None, "جایزه پیدا نشد."
        points = int(db.get("user_points", {}).get(uid, 0))
        cost = int(item.get("points", 0))
        if points < cost:
            return "error", None, f"امتیاز کافی ندارید ({points}/{cost})."
        add_points(db, uid, -cost, f"reward:{reward_id}")
        discount = int(item.get("discountPct", 0) or 0)
        if discount > 0:
            try:
                code, auto_created = assign_discount_from_pool(
                    db,
                    discount,
                    uid,
                    issued_via=f"reward:{reward_id}",
                    allow_auto_create=True,
                )
            except ValueError as exc:
                add_points(db, uid, cost, f"reward_refund:{reward_id}")
                return "error", None, str(exc)
            remaining = discount_stock_snapshot(db).get(discount, 0)
            reward = record_user_reward(
                db,
                uid,
                item["name"],
                reward_type="discount",
                detail=f"{code['percent']}% | {code['code']}",
                source="reward_shop",
                status="delivered",
                reference_id=code["code"],
            )
            return "discount", {"item": item, "code": code, "remaining": remaining, "auto_created": auto_created, "reward": reward}, None
        request = create_reward_request(db, uid, item)
        reward = record_user_reward(
            db,
            uid,
            item["name"],
            reward_type="manual",
            detail="در انتظار تحویل ادمین",
            source="reward_shop",
            status="pending",
            reference_id=request["id"],
        )
        return "request", {"item": item, "request": request, "reward": reward}, None

    kind, payload, error = with_db(redeem)
    if kind == "error" or not payload:
        await query.answer(error or "دریافت جایزه انجام نشد.", show_alert=True)
        return
    if kind == "discount":
        code = payload["code"]
        await edit(
            query,
            f"✅ جایزه به‌صورت خودکار تحویل شد.\n\n🎟 کد اختصاصی <b>{code['percent']}٪</b> شما:\n<code>{code['code']}</code>\nمهلت: {display_dt(code['expires_at'])}",
            back("u_rewards"),
        )
        if int(payload.get("remaining", 0)) <= 1:
            for admin_id in SETTINGS.admin_ids:
                try:
                    await context.bot.send_message(
                        admin_id,
                        f"⚠️ موجودی کد تخفیف {code['percent']}٪ به {int(payload.get('remaining', 0))} رسیده است. از پنل تخفیف موجودی را شارژ کنید.",
                    )
                except TelegramError:
                    logger.exception("Could not send discount low-stock warning")
        return

    request_data = payload["request"]
    for admin_id in SETTINGS.admin_ids:
        try:
            await context.bot.send_message(
                admin_id,
                "🎁 <b>درخواست جایزه جدید</b>\n"
                f"🆔 درخواست: <code>{request_data['id']}</code>\n"
                f"👤 کاربر: <code>{query.from_user.id}</code>\n"
                f"🎁 جایزه: <b>{esc(request_data['reward_name'])}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("✅ انجام شد", callback_data=f"reward_done:{request_data['id']}")]]
                ),
            )
        except TelegramError:
            logger.exception("Could not notify admin about reward request")
    await edit(query, "✅ درخواست جایزه ثبت شد. ادمین پس از بررسی با شما تماس می‌گیرد.", back("u_rewards"))



async def u_my_rewards(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    rows = rewards_for_user(load_db(), query.from_user.id, limit=15)
    lines = ["🎁 <b>جایزه‌های من</b>", ""]
    status_text = {"pending": "⏳ در انتظار", "delivered": "✅ تحویل‌شده", "cancelled": "❌ لغوشده"}
    for item in rows:
        lines.append(
            f"• #{item['id']} | <b>{esc(item.get('title'))}</b>\n"
            f"  {status_text.get(item.get('status'), esc(item.get('status')))} | {display_dt(item.get('created_at'))}"
            + (f"\n  <code>{esc(str(item.get('detail') or '')[:120])}</code>" if item.get('detail') else "")
        )
    if not rows:
        lines.append("هنوز جایزه‌ای برای شما ثبت نشده است.")
    await edit(query, "\n".join(lines), back("home"))


async def a_user_rewards(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    uid = None
    if ":" in str(query.data):
        uid = query.data.split(":", 1)[1]
    rows = load_db().get("user_rewards", [])
    if uid:
        rows = [row for row in rows if str(row.get("user_id")) == str(uid)]
    rows = list(reversed(rows))[:15]
    lines = ["🎁 <b>جوایز کاربران</b>", ""]
    for item in rows:
        lines.append(
            f"• #{item.get('id')} | کاربر <code>{esc(item.get('user_id'))}</code> | {esc(item.get('title'))} | {esc(item.get('status'))}"
            + (f" | <code>{esc(str(item.get('detail') or '')[:120])}</code>" if item.get('detail') else "")
        )
    if not rows:
        lines.append("جایزه‌ای ثبت نشده است.")
    await edit(query, "\n".join(lines), back("admin_home"))


async def a_reward_points(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    items = load_db().get("settings", {}).get("rewardItems", [])
    rows = [[InlineKeyboardButton(f"{item.get('name')} — {int(item.get('points',0))} امتیاز", callback_data=f"reward_points:{item.get('id')}")] for item in items]
    rows.append(back("admin_home")[0])
    await edit(query, "⚙️ جایزه‌ای را برای تغییر امتیاز انتخاب کنید:", rows)
    return ConversationHandler.END


async def reward_points_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data["reward_points_id"] = int(query.data.split(":", 1)[1])
    await edit(query, "امتیاز جدید جایزه را وارد کنید:", back("a_reward_points"))
    return REWARD_POINTS_INPUT


async def reward_points_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        points = int((update.effective_message.text or "").replace(",", "").strip())
        reward_id = int(context.user_data.get("reward_points_id"))
        item = with_db(lambda db: set_reward_points(db, reward_id, points))
        with_db(lambda db: audit(db, update.effective_user.id, "reward_points_change", f"{reward_id}:{points}"))
    except (ValueError, TypeError) as exc:
        await reply(update, f"❌ {esc(exc)}")
        return REWARD_POINTS_INPUT
    context.user_data.pop("reward_points_id", None)
    await reply(update, f"✅ امتیاز «{esc(item.get('name'))}» به <b>{points}</b> تغییر کرد.", back("a_reward_points"))
    return ConversationHandler.END


async def u_missions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    db = load_db()
    completed = db.get("user_missions", {}).get(str(query.from_user.id), {})
    lines = ["✅ <b>مأموریت‌های شما</b>", ""]
    for mission in db.get("missions", []):
        done = completed.get(str(mission.get("id")), {}).get("completed")
        icon = "✅" if done else "⏳"
        lines.append(f"{icon} {esc(mission.get('title'))} — <b>{int(mission.get('reward', 0))} امتیاز</b>")
    if not db.get("missions"):
        lines.append("مأموریتی تعریف نشده است.")
    await edit(query, "\n".join(lines), back("home"))


# ───────────────────────────── Education / FAQ ───────────────────────────────
def _categories(db: dict) -> list[str]:
    return sorted({str(item.get("category", "")).strip() for item in db.get("lessons", []) if str(item.get("category", "")).strip()})


async def u_edu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    db = load_db()
    categories = _categories(db)
    if not categories:
        await edit(query, "📚 هنوز درسی اضافه نشده است.", back("home"))
        return
    rows = [[InlineKeyboardButton(f"📂 {category}", callback_data=f"edu_cat:{index}")] for index, category in enumerate(categories)]
    rows += back("home")
    await edit(query, "📚 <b>کتابخانه آموزشی</b>\nدسته را انتخاب کنید:", with_webapp(rows))


async def edu_category(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    db = load_db()
    categories = _categories(db)
    try:
        index = int(query.data.split(":", 1)[1])
        category = categories[index]
    except (ValueError, IndexError):
        await query.answer("دسته پیدا نشد؛ دوباره وارد آموزش شوید.", show_alert=True)
        return
    vip_access = is_vip(db, query.from_user.id)
    lessons = [item for item in db.get("lessons", []) if item.get("category") == category]
    rows = []
    for lesson in lessons:
        locked = bool(lesson.get("vip")) and not vip_access
        rows.append([InlineKeyboardButton(f"{'🔒' if locked else '📖'} {lesson.get('title')}", callback_data=f"lesson:{lesson.get('id')}")])
    rows.append([InlineKeyboardButton("🔙 دسته‌ها", callback_data="u_edu")])
    await edit(query, f"📂 <b>{esc(category)}</b>", rows)


async def edu_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not rate_limit_allow(query.from_user.id, "lesson_open", 1):
        await query.answer("کمی آهسته‌تر لطفاً.", show_alert=False)
        return
    await query.answer()
    try:
        lesson_id = int(query.data.split(":", 1)[1])
    except ValueError:
        await query.answer("درس نامعتبر است.", show_alert=True)
        return

    def fetch(db: dict):
        lesson = next((item for item in db.get("lessons", []) if int(item.get("id", -1)) == lesson_id), None)
        if not lesson:
            return None, False
        allowed = not lesson.get("vip") or is_vip(db, query.from_user.id)
        if allowed:
            lesson["views"] = int(lesson.get("views", 0)) + 1
        return dict(lesson), allowed

    lesson, allowed = with_db(fetch)
    if not lesson:
        await query.answer("درس پیدا نشد.", show_alert=True)
        return
    if not allowed:
        await query.answer("این درس فقط برای کاربران VIP است.", show_alert=True)
        return
    raw_chunks = chunk_text(str(lesson.get("text", "")), limit=3300)
    title = esc(lesson.get("title"))
    first = f"📖 <b>{title}</b>\n\n{esc(raw_chunks[0] if raw_chunks else '')}\n\n👁 {int(lesson.get('views', 0))} بازدید"
    await edit(query, first, [[InlineKeyboardButton("🔙 آموزش", callback_data="u_edu")]])
    for extra in raw_chunks[1:]:
        await query.message.reply_text(esc(extra), parse_mode=ParseMode.HTML)


async def u_support(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    tickets = user_tickets(load_db(), query.from_user.id)
    open_count = sum(1 for item in tickets if item.get("status") == "open")
    rows = [[InlineKeyboardButton("➕ ثبت تیکت جدید", callback_data="ticket_new")]]
    if tickets:
        rows.append([InlineKeyboardButton(f"📋 تیکت‌های من ({len(tickets)})", callback_data="ticket_user_list")])
    rows += back("home")
    await edit(
        query,
        "🎫 <b>پشتیبانی تیکتی</b>\n\n"
        "پیام شما مستقیماً برای ادمین ارسال می‌شود و پاسخ را داخل همین ربات دریافت می‌کنید.\n"
        f"تیکت باز: <b>{open_count}</b>",
        rows,
    )
    return ConversationHandler.END


async def ticket_new_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await edit(
        query,
        "📝 <b>ثبت تیکت جدید</b>\n\nمشکل یا سؤال خود را کامل در یک پیام بنویسید:",
        back("u_support"),
    )
    return TICKET_NEW_MESSAGE


async def ticket_new_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    body = (update.effective_message.text or "").strip()
    try:
        ticket = with_db(
            lambda db: create_ticket(
                db,
                update.effective_user.id,
                body,
                subject=(body.splitlines()[0] if body else "پشتیبانی")[:80],
            )
        )
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}", back("u_support"))
        return ConversationHandler.END

    username = f"@{update.effective_user.username}" if update.effective_user.username else "بدون نام کاربری"
    admin_text = (
        f"🎫 <b>تیکت جدید #{ticket['id']}</b>\n"
        f"کاربر: <code>{update.effective_user.id}</code> — {esc(username)}\n\n"
        f"{esc(body[:3400])}"
    )
    rows = [[InlineKeyboardButton("مشاهده و پاسخ", callback_data=f"ticket_a:{ticket['id']}")]]
    for admin_id in SETTINGS.admin_ids:
        try:
            await context.bot.send_message(admin_id, admin_text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
        except TelegramError:
            logger.warning("Could not notify admin %s about ticket %s", admin_id, ticket["id"])
    await reply(
        update,
        f"✅ تیکت <b>#{ticket['id']}</b> ثبت شد. پاسخ ادمین در همین ربات ارسال می‌شود.",
        [[InlineKeyboardButton("مشاهده تیکت", callback_data=f"ticket_u:{ticket['id']}")], back("home")[0]],
    )
    return ConversationHandler.END


def _ticket_detail_text(ticket: dict[str, Any], *, admin_view: bool = False) -> str:
    status = "🟢 باز" if ticket.get("status") == "open" else "🔴 بسته"
    lines = [
        f"🎫 <b>تیکت #{int(ticket.get('id', 0))}</b>",
        f"وضعیت: <b>{status}</b>",
    ]
    if admin_view:
        lines.append(f"کاربر: <code>{esc(ticket.get('user_id'))}</code>")
    lines.append("")
    messages = ticket.get("messages", [])
    visible = messages[-8:]
    if len(messages) > len(visible):
        lines.append(f"… {len(messages) - len(visible)} پیام قدیمی‌تر نمایش داده نشده است.")
    for item in visible:
        sender = "👨‍💼 ادمین" if item.get("sender") == "admin" else "👤 کاربر"
        body = str(item.get("text") or "")
        if len(body) > 520:
            body = body[:517] + "…"
        lines.append(f"<b>{sender}:</b> {esc(body)}")
    result = "\n\n".join(lines)
    return result[:3900]


async def ticket_user_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    tickets = user_tickets(load_db(), query.from_user.id)
    if not tickets:
        await edit(query, "هنوز تیکتی ثبت نکرده‌اید.", back("u_support"))
        return
    rows = []
    for item in tickets[:30]:
        icon = "🟢" if item.get("status") == "open" else "🔴"
        rows.append([InlineKeyboardButton(f"{icon} تیکت #{item['id']} — {str(item.get('subject', 'پشتیبانی'))[:28]}", callback_data=f"ticket_u:{item['id']}")])
    rows += back("u_support")
    await edit(query, "📋 <b>تیکت‌های من</b>", rows)


async def ticket_user_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    ticket_id = query.data.split(":", 1)[1]
    ticket = find_ticket(load_db(), ticket_id)
    if not ticket or str(ticket.get("user_id")) != str(query.from_user.id):
        await query.answer("تیکت پیدا نشد.", show_alert=True)
        return
    await query.answer()
    rows = []
    if ticket.get("status") == "open":
        rows.append([InlineKeyboardButton("✍️ ارسال پاسخ", callback_data=f"ticket_u_reply:{ticket['id']}")])
    rows += back("ticket_user_list")
    await edit(query, _ticket_detail_text(ticket), rows)


async def ticket_user_reply_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    ticket_id = int(query.data.split(":", 1)[1])
    ticket = find_ticket(load_db(), ticket_id)
    if not ticket or str(ticket.get("user_id")) != str(query.from_user.id) or ticket.get("status") != "open":
        await query.answer("این تیکت برای پاسخ‌دادن در دسترس نیست.", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    context.user_data["ticket_user_reply_id"] = ticket_id
    await edit(query, f"پاسخ خود را برای تیکت <b>#{ticket_id}</b> ارسال کنید:", back(f"ticket_u:{ticket_id}"))
    return TICKET_USER_REPLY


async def ticket_user_reply_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ticket_id = context.user_data.pop("ticket_user_reply_id", None)
    if not ticket_id:
        await reply(update, "❌ فرایند پاسخ منقضی شده است.", back("u_support"))
        return ConversationHandler.END
    body = (update.effective_message.text or "").strip()
    try:
        ticket = with_db(lambda db: append_ticket_message(db, ticket_id, "user", update.effective_user.id, body))
    except (ValueError, PermissionError) as exc:
        await reply(update, f"❌ {esc(exc)}", back("u_support"))
        return ConversationHandler.END
    admin_text = f"💬 <b>پاسخ جدید در تیکت #{ticket_id}</b>\nکاربر: <code>{update.effective_user.id}</code>\n\n{esc(body[:3400])}"
    rows = [[InlineKeyboardButton("مشاهده و پاسخ", callback_data=f"ticket_a:{ticket_id}")]]
    for admin_id in SETTINGS.admin_ids:
        try:
            await context.bot.send_message(admin_id, admin_text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
        except TelegramError:
            logger.warning("Could not notify admin %s about ticket reply %s", admin_id, ticket_id)
    await reply(update, "✅ پاسخ شما ثبت و برای ادمین ارسال شد.", [[InlineKeyboardButton("بازگشت به تیکت", callback_data=f"ticket_u:{ticket['id']}")]])
    return ConversationHandler.END


async def a_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    tickets = admin_tickets(load_db())
    open_rows = [item for item in tickets if item.get("status") == "open"]
    rows = []
    for item in open_rows[:30]:
        rows.append([InlineKeyboardButton(f"🟢 #{item['id']} | کاربر {item.get('user_id')} | {str(item.get('subject', ''))[:22]}", callback_data=f"ticket_a:{item['id']}")])
    if not rows:
        rows.append([InlineKeyboardButton("تیکت بازی وجود ندارد", callback_data="a_tickets")])
    closed_count = len(tickets) - len(open_rows)
    if closed_count:
        rows.append([InlineKeyboardButton(f"🔴 تیکت‌های بسته ({closed_count})", callback_data="a_tickets_closed")])
    rows += back("admin_home")
    await edit(query, f"🎫 <b>مدیریت تیکت‌ها</b>\n\nباز: <b>{len(open_rows)}</b> | کل: <b>{len(tickets)}</b>", rows)
    return ConversationHandler.END


async def ticket_admin_closed_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    closed = admin_tickets(load_db(), status="closed")
    rows = [
        [InlineKeyboardButton(f"🔴 #{item['id']} | کاربر {item.get('user_id')} | {str(item.get('subject', ''))[:22]}", callback_data=f"ticket_a:{item['id']}")]
        for item in closed[:30]
    ]
    rows += back("a_tickets")
    await edit(query, f"🔴 <b>تیکت‌های بسته</b>\n\nتعداد: <b>{len(closed)}</b>", rows)


async def ticket_admin_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    ticket_id = query.data.split(":", 1)[1]
    ticket = find_ticket(load_db(), ticket_id)
    if not ticket:
        await query.answer("تیکت پیدا نشد.", show_alert=True)
        return
    await query.answer()
    rows = []
    if ticket.get("status") == "open":
        rows.append([
            InlineKeyboardButton("✍️ پاسخ", callback_data=f"ticket_a_reply:{ticket['id']}"),
            InlineKeyboardButton("🔒 بستن", callback_data=f"ticket_a_close:{ticket['id']}"),
        ])
    else:
        rows.append([InlineKeyboardButton("🔓 بازکردن دوباره", callback_data=f"ticket_a_open:{ticket['id']}")])
    rows += back("a_tickets")
    await edit(query, _ticket_detail_text(ticket, admin_view=True), rows)


async def ticket_admin_reply_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    ticket_id = int(query.data.split(":", 1)[1])
    ticket = find_ticket(load_db(), ticket_id)
    if not ticket or ticket.get("status") != "open":
        await query.answer("تیکت باز پیدا نشد.", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    context.user_data["ticket_admin_reply_id"] = ticket_id
    await edit(query, f"پاسخ ادمین برای تیکت <b>#{ticket_id}</b> را ارسال کنید:", back(f"ticket_a:{ticket_id}"))
    return TICKET_ADMIN_REPLY


async def ticket_admin_reply_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    ticket_id = context.user_data.pop("ticket_admin_reply_id", None)
    if not ticket_id:
        await reply(update, "❌ فرایند پاسخ منقضی شده است.", back("a_tickets"))
        return ConversationHandler.END
    body = (update.effective_message.text or "").strip()
    try:
        ticket = with_db(lambda db: append_ticket_message(db, ticket_id, "admin", update.effective_user.id, body))
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}", back("a_tickets"))
        return ConversationHandler.END
    with_db(lambda db: audit(db, update.effective_user.id, "ticket_reply", str(ticket_id)))
    try:
        await context.bot.send_message(
            int(ticket["user_id"]),
            f"💬 <b>پاسخ ادمین به تیکت #{ticket_id}</b>\n\n{esc(body[:3400])}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("مشاهده تیکت", callback_data=f"ticket_u:{ticket_id}")]]),
        )
    except TelegramError:
        logger.warning("Could not notify user %s about ticket %s", ticket.get("user_id"), ticket_id)
    await reply(update, "✅ پاسخ ارسال شد.", [[InlineKeyboardButton("بازگشت به تیکت", callback_data=f"ticket_a:{ticket_id}")]])
    return ConversationHandler.END


async def ticket_admin_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    action, ticket_id = query.data.split(":", 1)
    existing = find_ticket(load_db(), ticket_id)
    if not existing:
        await query.answer("تیکت پیدا نشد.", show_alert=True)
        return
    await query.answer()
    status = "closed" if action == "ticket_a_close" else "open"
    ticket = with_db(lambda db: set_ticket_status(db, ticket_id, status))
    with_db(lambda db: audit(db, query.from_user.id, f"ticket_{status}", str(ticket_id)))
    try:
        label = "بسته شد" if status == "closed" else "دوباره باز شد"
        await context.bot.send_message(int(ticket["user_id"]), f"🎫 تیکت #{ticket_id} توسط ادمین {label}.")
    except TelegramError:
        logger.warning("Could not notify user about ticket status %s", ticket_id)
    rows = []
    if ticket.get("status") == "open":
        rows.append([
            InlineKeyboardButton("✍️ پاسخ", callback_data=f"ticket_a_reply:{ticket['id']}"),
            InlineKeyboardButton("🔒 بستن", callback_data=f"ticket_a_close:{ticket['id']}"),
        ])
    else:
        rows.append([InlineKeyboardButton("🔓 بازکردن دوباره", callback_data=f"ticket_a_open:{ticket['id']}")])
    rows += back("a_tickets")
    await edit(query, _ticket_detail_text(ticket, admin_view=True), rows)


async def u_faq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    faqs = load_db().get("faq", [])
    if not faqs:
        await edit(query, "❓ هنوز سؤال متداولی ثبت نشده است.", back("home"))
        return
    rows = [[InlineKeyboardButton(f"❓ {str(item.get('q'))[:45]}", callback_data=f"faq:{item.get('id')}")] for item in faqs[:40]]
    rows += back("home")
    await edit(query, "❓ <b>سؤالات متداول</b>", rows)


async def faq_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    item = find_faq(load_db(), query.data.split(":", 1)[1])
    if not item:
        await query.answer("سؤال پیدا نشد.", show_alert=True)
        return
    await query.answer()
    question = str(item.get("q") or "")[:300]
    answer = str(item.get("a") or "")[:3300]
    await edit(query, f"❓ <b>{esc(question)}</b>\n\n💬 {esc(answer)}", back("u_faq"))


async def a_faq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    faqs = load_db().get("faq", [])
    rows = [[InlineKeyboardButton("➕ افزودن سؤال متداول", callback_data="faq_add")]]
    for item in faqs[:40]:
        rows.append([InlineKeyboardButton(f"🗑 حذف #{item.get('id')} — {str(item.get('q'))[:34]}", callback_data=f"faq_delete:{item.get('id')}")])
    rows += back("admin_home")
    await edit(query, f"❓ <b>مدیریت سوالات متداول</b>\n\nتعداد: <b>{len(faqs)}</b>", rows)
    return ConversationHandler.END


async def faq_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data.pop("faq_question", None)
    await edit(query, "متن سؤال متداول را ارسال کنید:", back("a_faq"))
    return FAQ_ADD_QUESTION


async def faq_add_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    question = (update.effective_message.text or "").strip()
    if not question:
        await reply(update, "❌ سؤال نمی‌تواند خالی باشد.")
        return FAQ_ADD_QUESTION
    context.user_data["faq_question"] = question[:300]
    await reply(update, "حالا پاسخ این سؤال را ارسال کنید:", back("a_faq"))
    return FAQ_ADD_ANSWER


async def faq_add_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    question = context.user_data.pop("faq_question", None)
    if not question:
        await reply(update, "❌ فرایند افزودن سؤال منقضی شده است.", back("a_faq"))
        return ConversationHandler.END
    try:
        item = with_db(lambda db: create_faq(db, question, update.effective_message.text))
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}", back("a_faq"))
        return ConversationHandler.END
    with_db(lambda db: audit(db, update.effective_user.id, "faq_add", str(item["id"])))
    await reply(update, f"✅ سؤال متداول <b>#{item['id']}</b> اضافه شد.", back("a_faq"))
    return ConversationHandler.END


async def faq_delete_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    faq_id = query.data.split(":", 1)[1]
    item = with_db(lambda db: delete_faq(db, faq_id))
    if not item:
        await query.answer("سؤال پیدا نشد.", show_alert=True)
        return
    await query.answer()
    with_db(lambda db: audit(db, query.from_user.id, "faq_delete", str(faq_id)))
    faqs = load_db().get("faq", [])
    rows = [[InlineKeyboardButton("➕ افزودن سؤال متداول", callback_data="faq_add")]]
    for faq in faqs[:40]:
        rows.append([InlineKeyboardButton(f"🗑 حذف #{faq.get('id')} — {str(faq.get('q'))[:34]}", callback_data=f"faq_delete:{faq.get('id')}")])
    rows += back("admin_home")
    await edit(query, f"✅ سؤال حذف شد.\n\nتعداد باقی‌مانده: <b>{len(faqs)}</b>", rows)


# ───────────────────────────── User contests ─────────────────────────────────
async def u_contests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    rows = with_webapp(
        [
            [InlineKeyboardButton("🎯 پیش‌بینی قیمت", callback_data="contest_price")],
            [InlineKeyboardButton("📊 مسابقه چارت", callback_data="contest_chart")],
            [InlineKeyboardButton("🕯 مسابقه کندل", callback_data="contest_candle")],
            back("home")[0],
        ]
    )
    await edit(query, "🎯 <b>مسابقه‌ها</b>", rows)
    return ConversationHandler.END


async def contest_price_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    contest = with_db(get_open_price_contest)
    if not contest:
        await edit(query, "❌ مسابقه قیمت فعالی وجود ندارد.", back("u_contests"))
        return ConversationHandler.END
    caption = (
        "🎯 <b>مسابقه پیش‌بینی قیمت</b>\n"
        f"{esc(contest.get('question')) + chr(10) if contest.get('question') else ''}"
        f"📌 نماد: <b>{esc(contest.get('symbol'))}</b>\n"
        f"⏰ پایان: <b>{display_dt(contest.get('ends_at'))}</b>\n\n"
        f"نزدیک‌ترین پاسخ <b>{int(contest.get('reward_points', 5))}</b> امتیاز دریافت می‌کند. قیمت پیش‌بینی‌شده را ارسال کنید:"
    )
    if contest.get("photo_file_id"):
        await query.message.reply_photo(contest["photo_file_id"], caption=caption, parse_mode=ParseMode.HTML)
        await edit(query, "📩 جزئیات مسابقه ارسال شد؛ اکنون عدد پیش‌بینی را بفرستید.", back("u_contests"))
    else:
        await edit(query, caption, back("u_contests"))
    return PRICE_GUESS


async def contest_price_guess(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not rate_limit_allow(update.effective_user.id, "price_guess", 2):
        await reply(update, "⏳ لطفاً کمی صبر کنید.")
        return PRICE_GUESS
    try:
        guess = parse_finite_float(update.message.text, positive=True)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return PRICE_GUESS
    result = with_db(lambda db: add_price_guess(db, update.effective_user.id, guess))
    messages = {
        "OK": f"✅ پیش‌بینی <b>{guess}</b> ثبت شد.",
        "NO_ACTIVE": "❌ مسابقه فعال نیست یا زمان آن تمام شده است.",
        "ALREADY": "⚠️ قبلاً در این مسابقه پاسخ ثبت کرده‌اید.",
    }
    await reply(update, messages.get(result, "❌ ثبت پاسخ انجام نشد."), back("u_contests"))
    return ConversationHandler.END


async def contest_chart_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    contest = with_db(get_open_chart_contest)
    if not contest:
        await edit(query, "❌ مسابقه چارت فعالی وجود ندارد.", back("u_contests"))
        return ConversationHandler.END
    rows = [
        [
            InlineKeyboardButton("📈 صعودی", callback_data="chart_answer:UP"),
            InlineKeyboardButton("📉 نزولی", callback_data="chart_answer:DOWN"),
            InlineKeyboardButton("➡️ خنثی", callback_data="chart_answer:FLAT"),
        ],
        back("u_contests")[0],
    ]
    text = (
        f"📊 <b>مسابقه چارت</b>\n{esc(contest.get('question'))}\n"
        f"⏰ پایان: {display_dt(contest.get('ends_at'))}\n"
        f"🏆 امتیاز پاسخ صحیح: <b>{int(contest.get('reward_points', 5))}</b>"
    )
    if contest.get("photo_file_id"):
        await query.message.reply_photo(
            contest["photo_file_id"], caption=text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows)
        )
        await edit(query, "📩 سؤال مسابقه ارسال شد.", back("u_contests"))
    else:
        await edit(query, text, rows)
    return ConversationHandler.END


async def chart_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not rate_limit_allow(query.from_user.id, "chart_answer", 2):
        await query.answer("لطفاً کمی صبر کنید.", show_alert=False)
        return
    await query.answer()
    choice = query.data.split(":", 1)[1]
    result = with_db(lambda db: add_chart_answer(db, query.from_user.id, choice))
    messages = {
        "OK": f"✅ پاسخ <b>{esc(choice)}</b> ثبت شد.",
        "ALREADY": "⚠️ قبلاً پاسخ ثبت کرده‌اید.",
        "NO_ACTIVE": "❌ مسابقه فعال نیست یا زمان آن تمام شده است.",
        "INVALID": "❌ پاسخ نامعتبر است.",
    }
    await edit(query, messages.get(result, "❌ ثبت پاسخ انجام نشد."), back("u_contests"))


async def contest_candle_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    contest = with_db(get_open_candle_contest)
    if not contest:
        await edit(query, "❌ مسابقه کندل فعالی وجود ندارد.", back("u_contests"))
        return ConversationHandler.END
    rewards = contest.get("reward_by_rank", {"1": 5, "2": 3, "3": 1})
    await edit(
        query,
        f"🕯 <b>مسابقه کندل</b>\n⏰ پایان: {display_dt(contest.get('ends_at'))}\n"
        f"🏆 امتیازها: اول {int(rewards.get('1', 5))}، دوم {int(rewards.get('2', 3))}، سوم {int(rewards.get('3', 1))}\n"
        "قیمت بسته‌شدن را ارسال کنید:",
        back("u_contests"),
    )
    return CANDLE_GUESS


async def candle_guess(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not rate_limit_allow(update.effective_user.id, "candle_guess", 2):
        await reply(update, "⏳ لطفاً کمی صبر کنید.")
        return CANDLE_GUESS
    try:
        guess = parse_finite_float(update.message.text, positive=True)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return CANDLE_GUESS
    result = with_db(lambda db: add_candle_guess(db, update.effective_user.id, guess))
    messages = {
        "OK": f"✅ پیش‌بینی <b>{guess}</b> ثبت شد.",
        "ALREADY": "⚠️ قبلاً پاسخ ثبت کرده‌اید.",
        "NO_ACTIVE": "❌ مسابقه فعال نیست یا زمان آن تمام شده است.",
    }
    await reply(update, messages.get(result, "❌ ثبت پاسخ انجام نشد."), back("u_contests"))
    return ConversationHandler.END



async def banned_guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or _is_any_admin(user.id):
        return
    ban = active_ban(load_db(), user.id)
    if not ban:
        return
    text = "🚫 دسترسی شما به ربات مسدود شده است."
    if ban.get("reason"):
        text += f"\nدلیل: {esc(ban['reason'])}"
    if ban.get("expires_at"):
        text += f"\nپایان محدودیت: {display_dt(ban['expires_at'])}"
    if update.callback_query:
        await update.callback_query.answer("دسترسی شما مسدود است.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)
    raise ApplicationHandlerStop


async def a_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(query, "👥 آیدی عددی یا نام کاربری کاربر را وارد کنید:", back("admin_home"))
    return ADMIN_USER_SEARCH


def _admin_user_profile_text(db: dict[str, Any], uid: str, user: dict[str, Any]) -> str:
    points = int(db.get("user_points", {}).get(uid, 0))
    vip = db.get("vip_users", {}).get(uid)
    tickets = sum(1 for row in db.get("tickets", []) if str(row.get("user_id")) == uid)
    rewards = len(rewards_for_user(db, uid, limit=5000))
    ban = active_ban(db, uid)
    return (
        "👤 <b>پروفایل کاربر</b>\n\n"
        f"🆔 <code>{uid}</code>\n"
        f"نام: {esc(user.get('first_name') or '-')} {esc(user.get('last_name') or '')}\n"
        f"نام کاربری: @{esc(user.get('username') or '-')}\n"
        f"⭐ امتیاز: <b>{points}</b>\n"
        f"💎 VIP: <b>{'فعال' if vip else 'غیرفعال'}</b>\n"
        f"🎫 تیکت‌ها: <b>{tickets}</b>\n"
        f"🎁 جوایز: <b>{rewards}</b>\n"
        f"🚫 وضعیت مسدودی: <b>{'مسدود' if ban else 'آزاد'}</b>\n"
        f"آخرین فعالیت: {display_dt(user.get('last_seen_at'))}"
    )


async def admin_user_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        uid, user = find_registered_user(load_db(), update.effective_message.text or "")
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return ADMIN_USER_SEARCH
    context.user_data["admin_user_uid"] = uid
    db = load_db()
    rows = [
        [InlineKeyboardButton("➕ افزایش امتیاز", callback_data="admin_user_points:add"), InlineKeyboardButton("➖ کاهش امتیاز", callback_data="admin_user_points:sub")],
        [InlineKeyboardButton("🚫 مسدودی ۷ روزه", callback_data="admin_user_ban:7"), InlineKeyboardButton("⛔ مسدودی دائم", callback_data="admin_user_ban:perm")],
        [InlineKeyboardButton("✅ رفع مسدودی", callback_data="admin_user_unban"), InlineKeyboardButton("🎁 مشاهده جوایز", callback_data=f"a_user_rewards:{uid}")],
        [InlineKeyboardButton("🔎 جستجوی کاربر دیگر", callback_data="a_users"), InlineKeyboardButton("🔙 پنل", callback_data="admin_home")],
    ]
    await reply(update, _admin_user_profile_text(db, uid, user), rows)
    return ConversationHandler.END


async def admin_user_points_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    uid = context.user_data.get("admin_user_uid")
    if not uid:
        await query.answer("ابتدا کاربر را جستجو کنید", show_alert=True)
        return ConversationHandler.END
    context.user_data["admin_points_mode"] = query.data.split(":", 1)[1]
    await edit(query, "مقدار و دلیل را به شکل زیر بفرستید:\n<code>50 | جایزه فعالیت</code>", back("a_users"))
    return ADMIN_USER_POINTS


async def admin_user_points_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        amount_text, reason = [part.strip() for part in (update.effective_message.text or "").split("|", 1)]
        amount = int(amount_text.replace(",", ""))
        if amount <= 0 or amount > 1_000_000:
            raise ValueError("مقدار باید بین ۱ تا ۱٬۰۰۰٬۰۰۰ باشد")
        uid = str(context.user_data["admin_user_uid"])
        mode = context.user_data.get("admin_points_mode")
        signed = amount if mode == "add" else -amount
        total = with_db(lambda db: add_points(db, uid, signed, f"admin:{update.effective_user.id}:{reason}"))
        with_db(lambda db: audit(db, update.effective_user.id, "user_points_change", f"{uid}:{signed}:{reason}"))
    except (ValueError, KeyError) as exc:
        await reply(update, f"❌ {esc(exc)}")
        return ADMIN_USER_POINTS
    await reply(update, f"✅ امتیاز کاربر <code>{uid}</code> تغییر کرد. موجودی جدید: <b>{total}</b>", back("admin_home"))
    return ConversationHandler.END


async def admin_user_ban_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    uid = context.user_data.get("admin_user_uid")
    if not uid:
        await query.answer("ابتدا کاربر را جستجو کنید", show_alert=True)
        return ConversationHandler.END
    value = query.data.split(":", 1)[1]
    context.user_data["admin_ban_days"] = None if value == "perm" else int(value)
    await edit(query, "دلیل مسدودی را بنویسید:", back("a_users"))
    return ADMIN_USER_BAN_REASON


async def admin_user_ban_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    uid = str(context.user_data.get("admin_user_uid") or "")
    reason = (update.effective_message.text or "").strip()
    try:
        row = with_db(lambda db: set_user_ban(db, uid, days=context.user_data.get("admin_ban_days"), reason=reason, admin_id=update.effective_user.id))
        with_db(lambda db: audit(db, update.effective_user.id, "user_ban", f"{uid}:{row.get('expires_at') or 'permanent'}"))
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return ADMIN_USER_BAN_REASON
    await reply(update, f"✅ کاربر <code>{uid}</code> مسدود شد.", back("admin_home"))
    return ConversationHandler.END


async def admin_user_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    uid = context.user_data.get("admin_user_uid")
    if not uid:
        await query.answer("ابتدا کاربر را جستجو کنید", show_alert=True)
        return
    ok = with_db(lambda db: unban_user(db, uid))
    with_db(lambda db: audit(db, query.from_user.id, "user_unban", str(uid)))
    await query.answer("رفع مسدودی انجام شد" if ok else "کاربر مسدود نبود", show_alert=True)
    await edit(query, "✅ عملیات انجام شد.", back("admin_home"))


async def a_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    rows = [
        [InlineKeyboardButton("همه کاربران", callback_data="bcast_segment:all")],
        [InlineKeyboardButton("کاربران عادی", callback_data="bcast_segment:normal"), InlineKeyboardButton("VIPها", callback_data="bcast_segment:vip")],
        [InlineKeyboardButton("غیرفعال‌های ۳۰ روزه", callback_data="bcast_segment:inactive"), InlineKeyboardButton("برندگان", callback_data="bcast_segment:winners")],
        back("admin_home")[0],
    ]
    await edit(query, "📣 گروه دریافت‌کننده را انتخاب کنید:", rows)
    return BROADCAST_SEGMENT


async def broadcast_segment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    segment = query.data.split(":", 1)[1]
    context.user_data["broadcast_segment"] = segment
    count = len(user_segments(load_db(), segment))
    await edit(query, f"پیام همگانی را بفرستید. تعداد دریافت‌کنندگان: <b>{count}</b>", back("admin_home"))
    return BROADCAST_MESSAGE


async def broadcast_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    segment = context.user_data.get("broadcast_segment", "all")
    recipients = user_segments(load_db(), segment)
    message = update.effective_message.text or ""
    sent = 0
    failed = 0
    for uid in recipients:
        try:
            await context.bot.send_message(uid, message)
            sent += 1
        except TelegramError:
            failed += 1
        if (sent + failed) % 25 == 0:
            await asyncio.sleep(0.8)
    def store_broadcast(db: dict[str, Any]) -> None:
        db.setdefault("broadcasts", []).append({"admin_id": str(update.effective_user.id), "segment": segment, "sent": sent, "failed": failed, "created_at": utc_iso()})
        db["broadcasts"] = db["broadcasts"][-500:]

    with_db(store_broadcast)
    with_db(lambda db: audit(db, update.effective_user.id, "broadcast", f"{segment}:{sent}/{failed}"))
    await reply(update, f"✅ ارسال همگانی تمام شد.\nموفق: <b>{sent}</b>\nناموفق: <b>{failed}</b>", back("admin_home"))
    return ConversationHandler.END


async def a_export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer("در حال ساخت خروجی…")
    db = load_db()
    users_file = io.BytesIO(users_csv(db))
    users_file.name = "vordex_users.csv"
    transactions_file = io.BytesIO(transactions_csv(db))
    transactions_file.name = "vordex_transactions.csv"
    await context.bot.send_document(query.from_user.id, users_file, caption="📥 خروجی کاربران")
    await context.bot.send_document(query.from_user.id, transactions_file, caption="📥 خروجی تراکنش‌ها و جوایز")
    await edit(query, "✅ فایل‌های CSV در همین گفتگو ارسال شدند.", back("admin_home"))


# ─────────────────────────────── Admin general ────────────────────────────────
def _delegated_admin_text(uid: str, row: dict[str, Any]) -> str:
    permissions = set(row.get("permissions", []))
    signal_state = "✅ فعال" if PERMISSION_SIGNALS in permissions else "❌ غیرفعال"
    education_state = "✅ فعال" if PERMISSION_EDUCATION in permissions else "❌ غیرفعال"
    return (
        "👮 <b>مدیریت دسترسی ادمین محدود</b>\n\n"
        f"آیدی عددی: <code>{esc(uid)}</code>\n"
        f"📡 سیگنال: <b>{signal_state}</b>\n"
        f"📚 آموزش: <b>{education_state}</b>\n\n"
        "هر مجوز مستقل است. این ادمین به هیچ بخش دیگری از پنل دسترسی نخواهد داشت."
    )


def _delegated_admin_rows(uid: str, row: dict[str, Any]) -> list[list[InlineKeyboardButton]]:
    permissions = set(row.get("permissions", []))
    signal_mark = "✅" if PERMISSION_SIGNALS in permissions else "❌"
    education_mark = "✅" if PERMISSION_EDUCATION in permissions else "❌"
    return [
        [InlineKeyboardButton(f"{signal_mark} دسترسی سیگنال", callback_data=f"admin_perm:{uid}:{PERMISSION_SIGNALS}")],
        [InlineKeyboardButton(f"{education_mark} دسترسی آموزش", callback_data=f"admin_perm:{uid}:{PERMISSION_EDUCATION}")],
        [InlineKeyboardButton("🗑 حذف کامل ادمین", callback_data=f"admin_remove:{uid}")],
        [InlineKeyboardButton("🔙 فهرست ادمین‌ها", callback_data="a_admins")],
    ]


async def a_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    admins = delegated_admins(load_db())
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("➕ افزودن ادمین با آیدی عددی", callback_data="admin_add")]
    ]
    for uid, row in sorted(admins.items(), key=lambda item: int(item[0])):
        permissions = set(row.get("permissions", []))
        badges = []
        if PERMISSION_SIGNALS in permissions:
            badges.append("📡")
        if PERMISSION_EDUCATION in permissions:
            badges.append("📚")
        label = " ".join(badges) if badges else "بدون دسترسی"
        rows.append([InlineKeyboardButton(f"👤 {uid} | {label}", callback_data=f"admin_manage:{uid}")])
    rows.append(back("admin_home")[0])
    text = (
        "👮 <b>مدیریت ادمین‌های محدود</b>\n\n"
        "ادمین‌های اصلی از متغیر <code>ADMIN_IDS</code> خوانده می‌شوند و از این قسمت حذف نمی‌شوند.\n"
        "برای ادمین محدود فقط دسترسی سیگنال و/یا آموزش قابل فعال‌سازی است."
    )
    if not admins:
        text += "\n\nهنوز ادمین محدودی ثبت نشده است."
    await edit(query, text, rows)


async def admin_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(
        query,
        "آیدی عددی تلگرام فرد را وارد کنید.\n\nنمونه: <code>123456789</code>\nفرد می‌تواند با دستور <code>/id</code> آیدی خود را ببیند.",
        back("a_admins"),
    )
    return ADMIN_ADD_ID


async def admin_add_id_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    raw = _ascii_digits(update.effective_message.text or "").strip()
    if not raw.isdigit():
        await reply(update, "❌ آیدی باید فقط شامل عدد باشد. دوباره وارد کنید:", back("a_admins"))
        return ADMIN_ADD_ID
    try:
        uid = normalize_admin_id(raw)
        row = with_db(lambda db: upsert_delegated_admin(db, uid, [], update.effective_user.id))
        with_db(lambda db: audit(db, update.effective_user.id, "delegated_admin_add", uid))
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}", back("a_admins"))
        return ADMIN_ADD_ID
    await reply(
        update,
        _delegated_admin_text(uid, row) + "\n\nاکنون دسترسی‌های موردنظر را فعال کنید.",
        _delegated_admin_rows(uid, row),
    )
    return ConversationHandler.END


async def admin_manage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    uid = query.data.split(":", 1)[1]
    row = get_delegated_admin(load_db(), uid)
    if not row:
        await edit(query, "❌ این ادمین پیدا نشد.", back("a_admins"))
        return
    await edit(query, _delegated_admin_text(uid, row), _delegated_admin_rows(uid, row))


async def admin_permission_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    _, uid, permission = query.data.split(":", 2)
    try:
        row = with_db(lambda db: toggle_permission(db, uid, permission, query.from_user.id))
        with_db(lambda db: audit(db, query.from_user.id, "delegated_admin_permission", f"{uid}:{permission}"))
    except ValueError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await edit(query, _delegated_admin_text(uid, row), _delegated_admin_rows(uid, row))


async def admin_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    uid = query.data.split(":", 1)[1]
    try:
        removed = with_db(lambda db: remove_delegated_admin(db, uid))
        if removed:
            with_db(lambda db: audit(db, query.from_user.id, "delegated_admin_remove", uid))
    except ValueError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await edit(query, "✅ دسترسی ادمین به‌طور کامل حذف شد." if removed else "❌ ادمین پیدا نشد.", back("a_admins"))


async def admin_home(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, allow_limited=True):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(query, "🛠 <b>پنل مدیریت</b>", admin_menu(query.from_user.id))
    return ConversationHandler.END


async def a_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    try:
        page = int(query.data.split(":", 1)[1]) if ":" in query.data else 0
    except (TypeError, ValueError):
        page = 0
    page = max(0, page)
    rows_all = [
        item
        for item in reversed(load_db().get("vip_orders", []))
        if isinstance(item, dict) and item.get("status") in {"pending", "approving"}
    ]
    page_size = 10
    max_page = max(0, (len(rows_all) - 1) // page_size)
    page = min(page, max_page)
    pending = rows_all[page * page_size : (page + 1) * page_size]
    if not pending:
        await edit(query, "📥 سفارش معلقی وجود ندارد.", back("admin_home"))
        return
    rows: list[list[InlineKeyboardButton]] = []
    for order in pending:
        state = "🔄" if order.get("status") == "approving" else "📄"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{state} {order.get('order_id')} | {int(order.get('price', 0) or 0):,}",
                    callback_data=f"pending_detail:{order.get('order_id')}:{page}",
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"a_pending:{page - 1}"))
    if page < max_page:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"a_pending:{page + 1}"))
    if nav:
        rows.append(nav)
    rows += back("admin_home")
    await edit(
        query,
        f"📥 <b>پرداخت‌های در حال بررسی</b>\nتعداد کل: {len(rows_all)}\nصفحه {page + 1} از {max_page + 1}",
        rows,
    )


async def pending_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    order_id = parts[1] if len(parts) > 1 else ""
    try:
        page = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        page = 0
    order = find_vip_order(load_db(), order_id)
    if not order:
        await query.answer("سفارش پیدا نشد.", show_alert=True)
        return
    caption = _order_caption(order)
    markup = _order_keyboard(order, page=page)
    try:
        if order.get("receipt_file_id"):
            await context.bot.send_photo(
                chat_id=query.message.chat.id,
                photo=order["receipt_file_id"],
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        else:
            await context.bot.send_message(
                chat_id=query.message.chat.id,
                text=caption + "\n\nℹ️ این سفارش کوپن ۱۰۰٪ دارد و فیش ندارد.",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
    except TelegramError:
        logger.exception("Could not display pending order %s", order_id)
        await query.answer("نمایش جزئیات ناموفق بود؛ لاگ سرور را بررسی کنید.", show_alert=True)



async def a_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    db = load_db()
    active_vip = sum(1 for uid in db.get("vip_users", {}) if is_vip(db, uid))
    pending_orders = sum(1 for item in db.get("vip_orders", []) if item.get("status") in {"pending", "approving"})
    active_codes = sum(1 for item in db.get("discount_codes", {}).values() if item.get("status") == "active")
    open_rewards = sum(1 for item in db.get("reward_requests", []) if item.get("status") == "pending")
    delivered_rewards = sum(1 for item in db.get("user_rewards", []) if item.get("status") == "delivered")
    active_alerts = sum(1 for item in db.get("price_alerts", []) if item.get("status") == "active")
    open_tickets = sum(1 for item in db.get("support_tickets", []) if item.get("status") == "open")
    banned_users = sum(1 for uid in db.get("users", {}) if active_ban(db, uid))
    open_signals = sum(1 for item in db.get("signals", []) if item.get("status", "open") == "open")
    await edit(
        query,
        "📊 <b>داشبورد</b>\n\n"
        f"👥 کاربران: <b>{len(db.get('users', {}))}</b>\n"
        f"⛔ کاربران مسدود: <b>{banned_users}</b>\n"
        f"💎 VIP فعال: <b>{active_vip}</b>\n"
        f"📥 سفارش معلق: <b>{pending_orders}</b>\n"
        f"🎟 کد فعال: <b>{active_codes}</b>\n"
        f"🎁 درخواست جایزه: <b>{open_rewards}</b>\n"
        f"🏆 جوایز تحویل‌شده: <b>{delivered_rewards}</b>\n"
        f"🎫 تیکت باز: <b>{open_tickets}</b>\n"
        f"🔔 هشدار قیمت فعال: <b>{active_alerts}</b>\n"
        f"📚 درس‌ها: <b>{len(db.get('lessons', []))}</b>\n"
        f"📡 سیگنال‌های ثبت‌شده: <b>{len(db.get('signals', []))}</b>\n"
        f"⏳ سیگنال باز: <b>{open_signals}</b>",
        back("admin_home"),
    )


async def a_logs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    logs = load_db().get("admin_logs", [])[-15:]
    lines = ["📜 <b>آخرین رویدادهای مدیریتی</b>", ""]
    for item in reversed(logs):
        lines.append(
            f"• {display_dt(item.get('created_at'))} | <code>{esc(item.get('admin_id'))}</code> | {esc(item.get('action'))} | {esc(item.get('details', ''))}"
        )
    if not logs:
        lines.append("لاگی ثبت نشده است.")
    await edit(query, "\n".join(lines), back("admin_home"))


async def a_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    db = load_db()
    top = sorted(db.get("user_points", {}).items(), key=lambda item: (-int(item[1]), item[0]))[:20]
    lines = ["🏆 <b>لیدربورد مدیریتی TOP 20</b>", ""]
    for index, (uid, points) in enumerate(top, start=1):
        user = db.get("users", {}).get(str(uid), {})
        name = user.get("username") or user.get("first_name") or uid
        lines.append(f"{index}. {esc(name)} — <code>{esc(uid)}</code> — <b>{int(points)}</b>")
    if not top:
        lines.append("هنوز امتیازی ثبت نشده است.")
    await edit(query, "\n".join(lines), back("admin_home"))


async def a_contest_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    db = load_db()
    price_contests = db.get("contests", [])
    chart = db.get("chart_contest", {})
    candle = db.get("candle_contest", {})
    total_price_participants = sum(len(item.get("participants", {})) for item in price_contests)
    await edit(
        query,
        "📊 <b>آمار مسابقات</b>\n\n"
        f"🎯 مسابقات قیمت: <b>{len(price_contests)}</b>\n"
        f"👥 مجموع شرکت قیمت: <b>{total_price_participants}</b>\n"
        f"📊 وضعیت چارت: <b>{esc(chart.get('status', 'ندارد'))}</b> — {len(chart.get('answers', {}))} پاسخ\n"
        f"🕯 وضعیت کندل: <b>{esc(candle.get('status', 'ندارد'))}</b> — {len(candle.get('answers', {}))} پاسخ",
        back("admin_home"),
    )


async def a_reward_requests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    requests = [item for item in reversed(load_db().get("reward_requests", [])) if item.get("status") == "pending"][:30]
    if not requests:
        await edit(query, "🎁 درخواست جایزه معلقی وجود ندارد.", back("admin_home"))
        return
    rows = [
        [InlineKeyboardButton(f"✅ #{item['id']} | {item['reward_name']} | {item['user_id']}", callback_data=f"reward_done:{item['id']}")]
        for item in requests
    ]
    rows += back("admin_home")
    await edit(query, "🎁 <b>درخواست‌های جایزه</b>", rows)


async def reward_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    try:
        request_id = int(query.data.split(":", 1)[1])
    except ValueError:
        await query.answer("شناسه نامعتبر است.", show_alert=True)
        return

    def done(db: dict):
        item = next((item for item in db.get("reward_requests", []) if int(item.get("id", -1)) == request_id), None)
        if not item or item.get("status") != "pending":
            return None
        item.update({"status": "completed", "completed_at": utc_iso(), "completed_by": query.from_user.id})
        update_reward_status(db, request_id, "delivered")
        audit(db, query.from_user.id, "reward_completed", str(request_id))
        return dict(item)

    item = with_db(done)
    if not item:
        await query.answer("درخواست قبلاً پردازش شده است.", show_alert=True)
        return
    try:
        await context.bot.send_message(int(item["user_id"]), f"✅ درخواست جایزه «{item['reward_name']}» توسط ادمین انجام شد.")
    except TelegramError:
        logger.exception("Could not notify reward user")
    await edit(query, "✅ درخواست جایزه انجام‌شده ثبت شد.", back("a_reward_requests"))


# ───────────────────────────── Admin VIP settings ─────────────────────────────
async def a_vip_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    settings = load_db().get("vip_settings", {})
    rows = [
        [InlineKeyboardButton("💰 تغییر قیمت", callback_data="vip_field:price")],
        [InlineKeyboardButton("💳 تغییر شماره کارت", callback_data="vip_field:card_number")],
        [InlineKeyboardButton("👤 تغییر نام صاحب کارت", callback_data="vip_field:owner_name")],
        [InlineKeyboardButton("🗓 تغییر مدت اشتراک", callback_data="vip_field:duration_days")],
        back("admin_home")[0],
    ]
    await edit(
        query,
        "💳 <b>تنظیمات VIP</b>\n\n"
        f"💰 قیمت: <b>{int(settings.get('price', 0)):,}</b> تومان\n"
        f"💳 کارت: <code>{esc(settings.get('card_number') or '—')}</code>\n"
        f"👤 نام: <b>{esc(settings.get('owner_name') or '—')}</b>\n"
        f"🗓 مدت: <b>{int(settings.get('duration_days', 30))} روز</b>",
        rows,
    )
    return VIP_FIELD_VALUE


async def vip_field_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    field = query.data.split(":", 1)[1]
    if field not in {"price", "card_number", "owner_name", "duration_days"}:
        await query.answer("فیلد نامعتبر است.", show_alert=True)
        return ConversationHandler.END
    context.user_data["vip_field"] = field
    prompts = {
        "price": "💰 قیمت جدید را به تومان وارد کنید:",
        "card_number": "💳 شماره کارت جدید را وارد کنید:",
        "owner_name": "👤 نام صاحب کارت را وارد کنید:",
        "duration_days": "🗓 تعداد روز اشتراک را وارد کنید:",
    }
    await edit(query, prompts[field], back("a_vip_settings"))
    return VIP_FIELD_VALUE


async def vip_field_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    field = context.user_data.get("vip_field")
    raw = (update.message.text or "").strip()
    if field not in {"price", "card_number", "owner_name", "duration_days"}:
        await reply(update, "❌ ابتدا یک فیلد را از پنل انتخاب کنید.")
        return ConversationHandler.END
    try:
        if field == "price":
            value: Any = parse_positive_int(_ascii_digits(raw), maximum=10_000_000_000)
        elif field == "duration_days":
            value = parse_positive_int(_ascii_digits(raw), maximum=3650)
        elif field == "card_number":
            value = _normalize_card_number(raw)
        else:
            if not 2 <= len(raw) <= 60 or any(ord(char) < 32 for char in raw):
                raise ValueError("نام صاحب کارت باید بین ۲ تا ۶۰ کاراکتر معتبر باشد.")
            value = raw
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return VIP_FIELD_VALUE

    def mutate(db: dict) -> None:
        db.setdefault("vip_settings", {})[field] = value
        safe_detail = f"{field}=updated" if field in {"card_number", "owner_name"} else f"{field}={value}"
        audit(db, update.effective_user.id, "vip_setting", safe_detail)

    with_db(mutate)
    context.user_data.pop("vip_field", None)
    await reply(update, "✅ تنظیمات ذخیره شد.", [[InlineKeyboardButton("🔙 تنظیمات VIP", callback_data="a_vip_settings")]])
    return ConversationHandler.END



# ───────────────────────────── Admin discounts ────────────────────────────────
def _discount_stock_text(db: dict[str, Any]) -> str:
    stock = discount_stock_snapshot(db)
    return " | ".join(f"{tier}٪: {stock[tier]}" for tier in DISCOUNT_TIERS)


async def a_disc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    with_db(ensure_discount_system)
    db = load_db()
    rows = [
        [InlineKeyboardButton("📦 شارژ موجودی کدها", callback_data="disc_create")],
        [InlineKeyboardButton("📤 ارسال کد به کاربر", callback_data="disc_send")],
        [InlineKeyboardButton("🎲 ارسال رندوم به چند کاربر", callback_data="disc_random")],
        [InlineKeyboardButton("📋 موجودی و آخرین کدها", callback_data="disc_list")],
        back("admin_home")[0],
    ]
    await edit(
        query,
        "🎟 <b>مدیریت کدهای تخفیف</b>\n\n"
        "پنج دسته ثابت فعال هستند: ۱۰، ۲۰، ۳۰، ۴۰ و ۵۰ درصد.\n"
        f"📦 موجودی فعلی: <code>{_discount_stock_text(db)}</code>",
        rows,
    )
    return ConversationHandler.END


async def disc_create_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    stock = discount_stock_snapshot(load_db())
    rows = [
        [InlineKeyboardButton(f"{tier}٪ — موجودی {stock[tier]}", callback_data=f"disc_percent:{tier}")]
        for tier in DISCOUNT_TIERS
    ]
    rows.append(back("a_disc")[0])
    await edit(query, "دسته را انتخاب کنید. پس از تأیید، ۵ کد جدید به موجودی آن دسته اضافه می‌شود:", rows)
    return DISC_PERCENT


async def disc_percent_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    percent = int(query.data.split(":", 1)[1])
    rows = [
        [InlineKeyboardButton("✅ تأیید و ساخت ۵ کد", callback_data=f"disc_refill_do:{percent}")],
        [InlineKeyboardButton("❌ انصراف", callback_data="a_disc")],
    ]
    await edit(query, f"۵ کد جدید برای دسته <b>{percent}٪</b> ساخته شود؟", rows)
    return DISC_PERCENT


async def disc_refill_do(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    percent = int(query.data.split(":", 1)[1])

    def refill(db: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[int, int]]:
        created = refill_discount_pool(db, percent, count=5)
        audit(db, query.from_user.id, "discount_pool_refill", f"{percent}% x5")
        return created, discount_stock_snapshot(db)

    created, stock = with_db(refill)
    codes = "\n".join(f"<code>{esc(item['code'])}</code>" for item in created)
    await edit(
        query,
        f"✅ پنج کد {percent}٪ ساخته شد.\n\n{codes}\n\n📦 موجودی جدید: <b>{stock[percent]}</b>",
        back("a_disc"),
    )
    return ConversationHandler.END


async def disc_send_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(
        query,
        "👤 آیدی عددی یا نام کاربری کاربر را بفرستید.\n\n"
        "نمونه: <code>123456789</code> یا <code>@username</code>\n"
        "برای ارسال با نام کاربری، کاربر باید حداقل یک‌بار ربات را Start کرده باشد.",
        back("a_disc"),
    )
    return DISC_SEND_UID


async def disc_send_uid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        uid = resolve_registered_user_id(load_db(), update.effective_message.text)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return DISC_SEND_UID
    context.user_data["disc_target_uid"] = uid
    stock = discount_stock_snapshot(load_db())
    rows = [
        [InlineKeyboardButton(f"{tier}٪ — موجودی {stock[tier]}", callback_data=f"disc_send_percent:{tier}")]
        for tier in DISCOUNT_TIERS
    ]
    rows.append(back("a_disc")[0])
    await reply(update, f"کاربر <code>{uid}</code> انتخاب شد. درصد را انتخاب کنید:", rows)
    return DISC_SEND_PERCENT


async def disc_send_percent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    uid = context.user_data.get("disc_target_uid")
    if not uid:
        await query.answer("شناسه کاربر موجود نیست؛ دوباره شروع کنید.", show_alert=True)
        return ConversationHandler.END
    percent = int(query.data.split(":", 1)[1])

    def assign(db: dict[str, Any]) -> tuple[dict[str, Any], bool, int]:
        item, auto_created = assign_discount_from_pool(
            db,
            percent,
            uid,
            issued_via=f"admin:{query.from_user.id}",
            allow_auto_create=True,
        )
        remaining = discount_stock_snapshot(db)[percent]
        record_user_reward(
            db,
            uid,
            f"کد تخفیف {percent}٪",
            reward_type="discount",
            detail=item["code"],
            source="admin_discount",
            status="delivered",
            reference_id=item["code"],
        )
        audit(db, query.from_user.id, "send_discount", f"{item['code']}->{uid}")
        return item, auto_created, remaining

    item, auto_created, remaining = with_db(assign)
    try:
        await context.bot.send_message(
            uid,
            f"🎟 کد تخفیف اختصاصی <b>{percent}٪</b> شما:\n<code>{item['code']}</code>\n"
            f"مهلت: {display_dt(item['expires_at'])}",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        logger.exception("Could not send discount to user %s", uid)
        with_db(lambda db: (return_discount_to_pool(db, item["code"], uid), update_reward_status(db, item["code"], "cancelled")))
        await edit(
            query,
            "⚠️ ارسال تلگرام ناموفق بود و کد دوباره به موجودی برگشت. "
            "کاربر باید ابتدا ربات را Start کند.",
            back("a_disc"),
        )
        return ConversationHandler.END
    source_note = "\nℹ️ موجودی خالی بود و ربات یک کد جدید ساخت." if auto_created else ""
    await edit(
        query,
        f"✅ کد <code>{item['code']}</code> برای کاربر <code>{uid}</code> ارسال شد.\n"
        f"📦 موجودی باقی‌مانده دسته {percent}٪: <b>{remaining}</b>{source_note}",
        back("a_disc"),
    )
    context.user_data.pop("disc_target_uid", None)
    return ConversationHandler.END



async def disc_random_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    stock = discount_stock_snapshot(load_db())
    rows = [[InlineKeyboardButton(f"{tier}٪ — موجودی {stock[tier]}", callback_data=f"disc_random_percent:{tier}")] for tier in DISCOUNT_TIERS]
    rows.append(back("a_disc")[0])
    await edit(query, "🎲 دسته تخفیف برای ارسال تصادفی را انتخاب کنید:", rows)
    return DISC_RANDOM_PERCENT


async def disc_random_percent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data["disc_random_percent"] = int(query.data.split(":", 1)[1])
    eligible = len(random_reward_recipients(load_db(), 10_000))
    await edit(query, f"تعداد برندگان را وارد کنید. کاربران واجد شرایط: <b>{eligible}</b>\nحداکثر ۱۰۰ نفر.", back("a_disc"))
    return DISC_RANDOM_COUNT


async def disc_random_count(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        count = int((update.effective_message.text or "").strip())
        if not 1 <= count <= 100:
            raise ValueError("تعداد باید بین ۱ تا ۱۰۰ باشد")
        percent = int(context.user_data["disc_random_percent"])
    except (ValueError, KeyError) as exc:
        await reply(update, f"❌ {esc(exc)}")
        return DISC_RANDOM_COUNT
    recipients = random_reward_recipients(load_db(), count)
    if not recipients:
        await reply(update, "❌ کاربر واجد شرایطی وجود ندارد.", back("a_disc"))
        return ConversationHandler.END
    sent: list[int] = []
    failed: list[int] = []
    for uid in recipients:
        def assign(db: dict[str, Any], user_id: int = uid):
            item, _ = assign_discount_from_pool(db, percent, user_id, issued_via=f"random:{update.effective_user.id}", allow_auto_create=True)
            record_user_reward(
                db,
                user_id,
                f"کد تخفیف تصادفی {percent}٪",
                reward_type="discount",
                detail=item["code"],
                source="admin_random_discount",
                status="delivered",
                reference_id=item["code"],
            )
            return item
        item = with_db(assign)
        try:
            await context.bot.send_message(
                uid,
                f"🎉 شما به‌صورت تصادفی برنده کد تخفیف <b>{percent}٪</b> شدید!\n<code>{item['code']}</code>\nمهلت: {display_dt(item['expires_at'])}",
                parse_mode=ParseMode.HTML,
            )
            sent.append(uid)
        except TelegramError:
            failed.append(uid)
            with_db(lambda db, code=item["code"], user_id=uid: (return_discount_to_pool(db, code, user_id), update_reward_status(db, code, "cancelled")))
        await asyncio.sleep(0.05)
    with_db(lambda db: audit(db, update.effective_user.id, "random_discount", f"{percent}%:{len(sent)}/{len(failed)}"))
    context.user_data.pop("disc_random_percent", None)
    await reply(
        update,
        f"✅ قرعه‌کشی کد تخفیف تمام شد.\nارسال موفق: <b>{len(sent)}</b>\nارسال ناموفق: <b>{len(failed)}</b>",
        back("a_disc"),
    )
    return ConversationHandler.END


async def disc_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    db = load_db()
    codes = list(db.get("discount_codes", {}).values())
    codes.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    lines = [
        "📋 <b>موجودی کدهای تخفیف</b>",
        f"<code>{_discount_stock_text(db)}</code>",
        "",
        "<b>آخرین کدها</b>",
    ]
    for item in codes[:30]:
        lines.append(
            f"• <code>{esc(item.get('code'))}</code> | {int(item.get('percent', 0))}٪ | "
            f"{esc(item.get('status'))} | کاربر: <code>{esc(item.get('assigned_to') or 'موجودی')}</code>"
        )
    if not codes:
        lines.append("کدی وجود ندارد.")
    await edit(query, "\n".join(lines), back("a_disc"))


# ───────────────────────────── Admin education ────────────────────────────────
async def a_edu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_EDUCATION):
        return
    query = update.callback_query
    await query.answer()
    rows = [
        [InlineKeyboardButton("➕ افزودن درس", callback_data="lesson_add")],
        [InlineKeyboardButton("📋 فهرست و حذف", callback_data="lesson_list")],
        back("admin_home")[0],
    ]
    await edit(query, "📚 <b>مدیریت آموزش</b>", rows)
    return ConversationHandler.END


async def lesson_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_EDUCATION):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(
        query,
        "درس را با این قالب در یک پیام ارسال کنید:\n<code>دسته | عنوان | vip | متن درس</code>\n\nمقدار vip باید 0 یا 1 باشد.",
        back("a_edu"),
    )
    return LESSON_INPUT


async def lesson_add_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_EDUCATION):
        return ConversationHandler.END
    parts = [part.strip() for part in (update.message.text or "").split("|", 3)]
    if len(parts) != 4 or parts[2] not in {"0", "1"}:
        await reply(update, "❌ قالب صحیح نیست. مثال:\n<code>مقدماتی | مدیریت ریسک | 0 | متن کامل درس</code>")
        return LESSON_INPUT
    category, title, vip_raw, text = parts
    if not category or not title or not text:
        await reply(update, "❌ دسته، عنوان و متن نباید خالی باشند.")
        return LESSON_INPUT

    def add(db: dict):
        lesson = {
            "id": next_id(db, "lesson"),
            "category": category[:80],
            "title": title[:150],
            "vip": vip_raw == "1",
            "text": text[:50_000],
            "views": 0,
            "created_at": utc_iso(),
        }
        db.setdefault("lessons", []).append(lesson)
        audit(db, update.effective_user.id, "lesson_add", str(lesson["id"]))
        return lesson

    lesson = with_db(add)
    await reply(
        update,
        f"✅ درس <b>{esc(lesson['title'])}</b> با شناسه <code>{lesson['id']}</code> ثبت شد.",
        [[InlineKeyboardButton("🔙 آموزش", callback_data="a_edu")]],
    )
    return ConversationHandler.END


async def lesson_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update, PERMISSION_EDUCATION):
        return
    query = update.callback_query
    await query.answer()
    lessons = load_db().get("lessons", [])
    if not lessons:
        await edit(query, "درسی ثبت نشده است.", back("a_edu"))
        return
    rows = [
        [InlineKeyboardButton(f"🗑 #{item['id']} | {item['title']}", callback_data=f"lesson_delete:{item['id']}")] for item in lessons[-40:]
    ]
    rows += back("a_edu")
    await edit(query, "📋 برای حذف، درس را انتخاب کنید:", rows)


async def lesson_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update, PERMISSION_EDUCATION):
        return
    query = update.callback_query
    await query.answer()
    try:
        lesson_id = int(query.data.split(":", 1)[1])
    except ValueError:
        return

    def delete(db: dict) -> bool:
        before = len(db.get("lessons", []))
        db["lessons"] = [item for item in db.get("lessons", []) if int(item.get("id", -1)) != lesson_id]
        changed = len(db["lessons"]) != before
        if changed:
            audit(db, query.from_user.id, "lesson_delete", str(lesson_id))
        return changed

    changed = with_db(delete)
    await edit(query, "✅ درس حذف شد." if changed else "❌ درس پیدا نشد.", back("lesson_list"))


# ───────────────────────────── Admin missions ─────────────────────────────────
async def a_missions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    missions = load_db().get("missions", [])
    lines = ["✅ <b>مدیریت مأموریت‌ها</b>", ""]
    for item in missions:
        lines.append(
            f"#{item.get('id')} — {esc(item.get('title'))} | {int(item.get('reward', 0))} امتیاز | <code>{esc(item.get('event'))}</code>"
        )
    rows = [
        [InlineKeyboardButton("➕ افزودن", callback_data="mission_add")],
        [InlineKeyboardButton("🎁 تکمیل دستی برای کاربر", callback_data="mission_manual")],
        [InlineKeyboardButton("🗑 حذف", callback_data="mission_delete_menu")],
        back("admin_home")[0],
    ]
    await edit(query, "\n".join(lines), rows)
    return ConversationHandler.END


async def mission_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(
        query,
        "مأموریت را با قالب زیر ارسال کنید:\n"
        "<code>عنوان | امتیاز | event</code>\n\n"
        "eventهای خودکار: <code>risk_calculator</code>، <code>join_chart_contest</code>، <code>win_contest</code>\n"
        "برای مأموریت نمایشی از <code>manual</code> استفاده کنید.",
        back("a_missions"),
    )
    return MISSION_INPUT


async def mission_add_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    parts = [part.strip() for part in (update.message.text or "").split("|", 2)]
    if len(parts) != 3:
        await reply(update, "❌ قالب صحیح نیست.")
        return MISSION_INPUT
    title, reward_raw, event = parts
    try:
        reward = parse_positive_int(reward_raw, maximum=100_000)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return MISSION_INPUT
    allowed = {"risk_calculator", "join_chart_contest", "win_contest", "manual"}
    if event not in allowed:
        await reply(update, "❌ event معتبر نیست.")
        return MISSION_INPUT

    def add(db: dict):
        item = {"id": next_id(db, "mission"), "title": title[:150], "reward": reward, "event": event, "created_at": utc_iso()}
        db.setdefault("missions", []).append(item)
        audit(db, update.effective_user.id, "mission_add", str(item["id"]))
        return item

    item = with_db(add)
    await reply(update, f"✅ مأموریت #{item['id']} ثبت شد.", [[InlineKeyboardButton("🔙 مأموریت‌ها", callback_data="a_missions")]])
    return ConversationHandler.END


async def mission_manual_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(query, "شناسه عددی کاربر را وارد کنید:", back("a_missions"))
    return MISSION_MANUAL_UID


async def mission_manual_uid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        uid = parse_positive_int(update.message.text)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return MISSION_MANUAL_UID
    context.user_data["mission_manual_uid"] = uid
    manual = [item for item in load_db().get("missions", []) if item.get("event") == "manual"]
    if not manual:
        await reply(update, "❌ مأموریت manual ثبت نشده است.", back("a_missions"))
        return ConversationHandler.END
    rows = [[InlineKeyboardButton(f"#{item['id']} | {item['title']}", callback_data=f"mission_manual_id:{item['id']}")] for item in manual[:40]]
    rows += back("a_missions")
    await reply(update, "مأموریت دستی را انتخاب کنید:", rows)
    return MISSION_MANUAL_ID


async def mission_manual_complete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    uid = context.user_data.get("mission_manual_uid")
    try:
        mission_id = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer("مأموریت نامعتبر است.", show_alert=True)
        return ConversationHandler.END

    def complete(db: dict) -> tuple[dict | None, bool]:
        mission = next((item for item in db.get("missions", []) if int(item.get("id", -1)) == mission_id and item.get("event") == "manual"), None)
        if not mission:
            return None, False
        changed = complete_mission(db, uid, mission)
        if changed:
            audit(db, query.from_user.id, "mission_manual_complete", f"{uid}/{mission_id}")
        return dict(mission), changed

    mission, changed = with_db(complete)
    if not mission:
        await query.answer("مأموریت پیدا نشد.", show_alert=True)
        return ConversationHandler.END
    if not changed:
        await edit(query, "⚠️ این مأموریت قبلاً برای کاربر تکمیل شده است.", back("a_missions"))
        return ConversationHandler.END
    try:
        await context.bot.send_message(int(uid), f"🎁 مأموریت «{mission['title']}» برای شما تکمیل شد و {int(mission.get('reward', 0))} امتیاز گرفتید.")
    except TelegramError:
        logger.info("Could not notify manual mission user %s", uid)
    await edit(query, "✅ مأموریت دستی تکمیل و امتیاز ثبت شد.", back("a_missions"))
    return ConversationHandler.END


async def mission_delete_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    missions = load_db().get("missions", [])
    rows = [[InlineKeyboardButton(f"🗑 #{item['id']} | {item['title']}", callback_data=f"mission_delete:{item['id']}")] for item in missions]
    rows += back("a_missions")
    await edit(query, "مأموریت موردنظر را انتخاب کنید:", rows)


async def mission_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    mission_id = int(query.data.split(":", 1)[1])

    def delete(db: dict) -> bool:
        before = len(db.get("missions", []))
        db["missions"] = [item for item in db.get("missions", []) if int(item.get("id", -1)) != mission_id]
        changed = before != len(db["missions"])
        if changed:
            audit(db, query.from_user.id, "mission_delete", str(mission_id))
        return changed

    await edit(query, "✅ حذف شد." if with_db(delete) else "❌ پیدا نشد.", back("a_missions"))


# ───────────────────────────── Admin VIP extension ────────────────────────────
async def a_vip_ext(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    rows = [
        [InlineKeyboardButton("👤 تمدید یک کاربر", callback_data="vip_extend_one")],
        [InlineKeyboardButton("👥 تمدید همه VIPهای فعال", callback_data="vip_extend_all")],
        back("admin_home")[0],
    ]
    await edit(query, "👑 <b>تمدید اشتراک VIP</b>", rows)
    return ConversationHandler.END


async def vip_extend_one_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data["vip_extend_all"] = False
    await edit(query, "شناسه عددی کاربر را وارد کنید:", back("a_vip_ext"))
    return VIP_EXT_UID


async def vip_extend_all_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data["vip_extend_all"] = True
    rows = [[InlineKeyboardButton(f"{days} روز", callback_data=f"vip_days:{days}") for days in (7, 15, 30, 90)], back("a_vip_ext")[0]]
    await edit(query, "مدت تمدید همه کاربران فعال را انتخاب کنید:", rows)
    return VIP_EXT_DAYS


async def vip_extend_uid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        uid = parse_positive_int(update.message.text)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return VIP_EXT_UID
    context.user_data["vip_extend_uid"] = uid
    rows = [[InlineKeyboardButton(f"{days} روز", callback_data=f"vip_days:{days}") for days in (7, 15, 30, 90)]]
    await reply(update, "مدت تمدید را انتخاب کنید:", rows)
    return VIP_EXT_DAYS


async def vip_extend_days(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    days = int(query.data.split(":", 1)[1])
    extend_all = bool(context.user_data.get("vip_extend_all"))

    if extend_all:

        def extend(db: dict):
            count = 0
            for uid in list(db.get("vip_users", {})):
                if is_vip(db, uid):
                    activate_vip(db, uid, days)
                    count += 1
            audit(db, query.from_user.id, "vip_extend_all", f"{days}d/{count}")
            return count

        count = with_db(extend)
        await edit(query, f"✅ {count} کاربر فعال، {days} روز تمدید شدند.", back("a_vip_ext"))
        return ConversationHandler.END

    uid = context.user_data.get("vip_extend_uid")
    if not uid:
        await query.answer("شناسه کاربر مشخص نیست.", show_alert=True)
        return ConversationHandler.END

    snapshot = load_db()
    if str(uid) not in snapshot.get("users", {}) and str(uid) not in snapshot.get("vip_users", {}):
        await query.answer("کاربر در دیتابیس پیدا نشد.", show_alert=True)
        return ConversationHandler.END
    expiry = projected_vip_expiry(snapshot, uid, days)

    invite_link: str | None = None
    try:
        # Access must be ready before committing the extension. This prevents an
        # active VIP record without a usable way to enter the private channel.
        invite_link = await restore_vip_channel_access(context.bot, int(uid), utc_iso(expiry))
    except TelegramError:
        logger.exception("Could not prepare channel access for VIP extension %s", uid)
        await edit(
            query,
            "❌ تمدید ثبت نشد؛ ساخت لینک ورود یا دسترسی کانال ناموفق بود. دسترسی‌های ربات را بررسی و دوباره تلاش کنید.",
            back("a_vip_ext"),
        )
        return ConversationHandler.END

    def commit_extension(db: dict):
        if str(uid) not in db.get("users", {}) and str(uid) not in db.get("vip_users", {}):
            return None
        record = activate_vip(
            db,
            uid,
            days,
            invite_link=invite_link,
            fixed_expires_at=expiry,
        )
        audit(db, query.from_user.id, "vip_extend_one", f"{uid}/{days}d")
        return record

    try:
        record = with_db(commit_extension)
    except Exception:
        logger.exception("Could not commit VIP extension for %s", uid)
        record = None

    if not record:
        try:
            if invite_link:
                await context.bot.revoke_chat_invite_link(
                    chat_id=SETTINGS.private_channel_id,
                    invite_link=invite_link,
                )
        except TelegramError:
            logger.warning("Could not revoke unused extension invite for %s", uid)
        await edit(query, "❌ ثبت نهایی تمدید انجام نشد؛ هیچ تغییری در اشتراک ثبت نشد.", back("a_vip_ext"))
        return ConversationHandler.END

    user_text = (
        f"✅ اشتراک VIP شما {days} روز تمدید شد. پایان جدید: {display_dt(record['expires_at'])}"
        f"\n🔗 لینک ورود جدید: {invite_link}"
    )
    try:
        await context.bot.send_message(uid, user_text)
    except TelegramError:
        logger.info("Could not notify extended VIP %s", uid)
    await edit(
        query,
        f"✅ کاربر <code>{uid}</code> تا {display_dt(record['expires_at'])} تمدید شد و لینک جدید ساخته شد.",
        back("a_vip_ext"),
    )
    return ConversationHandler.END


# ───────────────────────────── Admin contests ─────────────────────────────────
def _contest_reward_settings(db: dict[str, Any] | None = None) -> dict[str, int]:
    source = (db or load_db()).setdefault("settings", {}).setdefault("contestRewards", {})
    defaults = {"price": 5, "chart": 5, "candle1": 5, "candle2": 3, "candle3": 1}
    result: dict[str, int] = {}
    for key, default in defaults.items():
        try:
            result[key] = min(100_000, max(0, int(source.get(key, default))))
        except (TypeError, ValueError):
            result[key] = default
    return result


def _save_contest_rewards(db: dict[str, Any], values: dict[str, int]) -> dict[str, int]:
    normalized = {key: min(100_000, max(0, int(value))) for key, value in values.items()}
    db.setdefault("settings", {})["contestRewards"] = normalized
    return normalized


async def a_contest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return
    query = update.callback_query
    await query.answer()
    db = load_db()
    price = with_db(get_unsettled_price_contest)
    chart = db.get("chart_contest", {})
    candle = db.get("candle_contest", {})
    rewards = _contest_reward_settings(db)
    text = (
        "🎯 <b>مدیریت مسابقات</b>\n\n"
        f"قیمت: <b>{esc(price.get('status') if price else 'ندارد')}</b> | جایزه: {rewards['price']}\n"
        f"چارت: <b>{esc(chart.get('status', 'ندارد'))}</b> | جایزه: {rewards['chart']}\n"
        f"کندل: <b>{esc(candle.get('status', 'ندارد'))}</b> | رتبه‌ها: "
        f"{rewards['candle1']}/{rewards['candle2']}/{rewards['candle3']}"
    )
    rows = [
        [
            InlineKeyboardButton("▶️ شروع قیمت", callback_data="price_contest_start"),
            InlineKeyboardButton("⏹ پایان قیمت", callback_data="price_contest_end"),
        ],
        [
            InlineKeyboardButton("▶️ شروع چارت", callback_data="chart_contest_start"),
            InlineKeyboardButton("⏹ پایان چارت", callback_data="chart_contest_end"),
        ],
        [
            InlineKeyboardButton("▶️ شروع کندل", callback_data="candle_contest_start"),
            InlineKeyboardButton("⏹ پایان کندل", callback_data="candle_contest_end"),
        ],
        [InlineKeyboardButton("🎖 تنظیم امتیاز مسابقه‌ها", callback_data="contest_rewards_set")],
        back("admin_home")[0],
    ]
    await edit(query, text, rows)
    return ConversationHandler.END


async def contest_rewards_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    rewards = _contest_reward_settings()
    await edit(
        query,
        "🎖 <b>تنظیم امتیاز مسابقه‌ها</b>\n\n"
        "پنج عدد را به این ترتیب ارسال کنید:\n"
        "قیمت | چارت | کندل رتبه اول | رتبه دوم | رتبه سوم\n\n"
        f"مقادیر فعلی: <code>{rewards['price']} | {rewards['chart']} | {rewards['candle1']} | {rewards['candle2']} | {rewards['candle3']}</code>",
        back("a_contest"),
    )
    return CONTEST_REWARD_INPUT


async def contest_rewards_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    parts = [item for item in re.split(r"[,|/\s]+", update.effective_message.text.strip()) if item]
    if len(parts) != 5:
        await reply(update, "❌ دقیقاً پنج عدد بفرستید. مثال: <code>10 | 8 | 10 | 5 | 2</code>")
        return CONTEST_REWARD_INPUT
    try:
        values = [int(item) for item in parts]
    except ValueError:
        await reply(update, "❌ همه مقادیر باید عدد صحیح باشند.")
        return CONTEST_REWARD_INPUT
    if any(value < 0 or value > 100_000 for value in values):
        await reply(update, "❌ هر امتیاز باید بین صفر تا ۱۰۰٬۰۰۰ باشد.")
        return CONTEST_REWARD_INPUT
    payload = dict(zip(("price", "chart", "candle1", "candle2", "candle3"), values, strict=True))
    saved = with_db(lambda db: _save_contest_rewards(db, payload))
    with_db(lambda db: audit(db, update.effective_user.id, "contest_rewards_update", str(saved)))
    await reply(
        update,
        "✅ امتیاز مسابقه‌ها ذخیره شد. این مقادیر برای مسابقه‌های جدید استفاده می‌شوند.",
        [[InlineKeyboardButton("🔙 مسابقه‌ها", callback_data="a_contest")]],
    )
    return ConversationHandler.END


def _contest_duration_rows(prefix: str) -> list[list[InlineKeyboardButton]]:
    values = [(30, "۳۰ دقیقه"), (60, "۱ ساعت"), (360, "۶ ساعت"), (1440, "۲۴ ساعت")]
    default = SETTINGS.default_contest_duration_minutes
    if default not in {item[0] for item in values}:
        values.append((default, f"پیش‌فرض ({default} دقیقه)"))
    return [
        [InlineKeyboardButton(label, callback_data=f"{prefix}:{minutes}") for minutes, label in values[:2]],
        [InlineKeyboardButton(label, callback_data=f"{prefix}:{minutes}") for minutes, label in values[2:]],
        back("a_contest")[0],
    ]


async def price_contest_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    if with_db(get_unsettled_price_contest):
        await query.answer("یک مسابقه قیمت تسویه‌نشده وجود دارد.", show_alert=True)
        return ConversationHandler.END
    rows = [[InlineKeyboardButton(symbol, callback_data=f"pc_symbol:{symbol}")] for symbol in SYMBOLS]
    rows += back("a_contest")
    await edit(query, "نماد مسابقه را انتخاب کنید:", rows)
    return PRICE_CONTEST_SYMBOL


async def price_contest_symbol(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data["price_contest"] = {"symbol": query.data.split(":", 1)[1], "question": "", "photo_file_id": None}
    rows = [[InlineKeyboardButton("⏭ بدون رسانه و سؤال", callback_data="pc_media_skip")], back("a_contest")[0]]
    await edit(query, "در صورت نیاز عکس مسابقه را با سؤال در کپشن ارسال کنید؛ یا فقط سؤال متنی بفرستید.", rows)
    return PRICE_CONTEST_MEDIA


async def price_contest_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    data = context.user_data.get("price_contest")
    if not data:
        await reply(update, "❌ فرایند مسابقه منقضی شده است.")
        return ConversationHandler.END
    if update.message.photo:
        data["photo_file_id"] = update.message.photo[-1].file_id
        data["question"] = (update.message.caption or "").strip()[:500]
    else:
        data["question"] = (update.message.text or "").strip()[:500]
    await reply(update, "مدت مسابقه را انتخاب کنید:", _duration_rows("pc_duration"))
    return PRICE_CONTEST_DURATION


async def price_contest_media_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit(query, "مدت مسابقه را انتخاب کنید:", _duration_rows("pc_duration"))
    return PRICE_CONTEST_DURATION


def _duration_rows(prefix: str) -> list[list[InlineKeyboardButton]]:
    return [
        [
            InlineKeyboardButton("۱ ساعت", callback_data=f"{prefix}:60"),
            InlineKeyboardButton("۶ ساعت", callback_data=f"{prefix}:360"),
            InlineKeyboardButton("۲۴ ساعت", callback_data=f"{prefix}:1440"),
        ],
        back("a_contest")[0],
    ]


async def price_contest_duration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    duration = int(query.data.split(":", 1)[1])
    data = context.user_data.get("price_contest") or {}
    try:
        contest = with_db(
            lambda db: start_price_contest(
                db,
                data["symbol"],
                duration,
                question=data.get("question", ""),
                photo_file_id=data.get("photo_file_id"),
                reward_points=_contest_reward_settings(db)["price"],
            )
        )
    except (ValueError, KeyError) as exc:
        await edit(query, f"❌ {esc(exc)}", back("a_contest"))
        return ConversationHandler.END
    with_db(lambda db: audit(db, query.from_user.id, "price_contest_start", contest["id"]))
    context.user_data.pop("price_contest", None)
    await edit(
        query,
        f"✅ مسابقه {esc(contest['symbol'])} تا {display_dt(contest['ends_at'])} شروع شد. "
        f"جایزه برنده: {int(contest.get('reward_points', 5))} امتیاز.",
        back("a_contest"),
    )
    return ConversationHandler.END


async def price_contest_end(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    contest = with_db(get_unsettled_price_contest)
    if not contest:
        await query.answer("مسابقه تسویه‌نشده‌ای وجود ندارد.", show_alert=True)
        return ConversationHandler.END
    await edit(query, f"قیمت نهایی <b>{esc(contest.get('symbol'))}</b> را وارد کنید:", back("a_contest"))
    return PRICE_CONTEST_FINAL


async def price_contest_final(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        final_price = parse_finite_float(update.message.text, positive=True)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return PRICE_CONTEST_FINAL
    contest, results = with_db(lambda db: end_price_contest(db, final_price))
    if not contest:
        await reply(update, "❌ مسابقه‌ای برای پایان وجود ندارد.")
        return ConversationHandler.END
    winners = [item for item in results if item.get("points")]
    with_db(
        lambda db: [
            record_user_reward(
                db,
                winner["uid"],
                "جایزه مسابقه قیمت",
                reward_type="points",
                detail=f"{winner['points']} امتیاز",
                source="contest:price",
                reference_id=contest["id"],
            )
            for winner in winners
        ]
    )
    for winner in winners:
        try:
            await context.bot.send_message(int(winner["uid"]), f"🏆 شما برنده مسابقه قیمت شدید و {winner['points']} امتیاز دریافت کردید.")
        except TelegramError:
            logger.info("Could not notify price contest winner %s", winner["uid"])
    with_db(lambda db: audit(db, update.effective_user.id, "price_contest_end", contest["id"]))
    lines = [f"✅ مسابقه با قیمت <b>{final_price}</b> پایان یافت.", f"شرکت‌کننده: {len(results)}"]
    for row in results[:5]:
        lines.append(f"#{row['rank']} | <code>{row['uid']}</code> | {row['guess']} | اختلاف {row['diff']:.6f} | +{row['points']}")
    await reply(update, "\n".join(lines), [[InlineKeyboardButton("🔙 مسابقات", callback_data="a_contest")]])
    return ConversationHandler.END


async def chart_contest_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    existing = load_db().get("chart_contest", {})
    if existing.get("status") in {"active", "awaiting_result"}:
        await query.answer("مسابقه چارت تسویه‌نشده وجود دارد.", show_alert=True)
        return ConversationHandler.END
    await edit(
        query, "عکس چارت را با سؤال در کپشن ارسال کنید؛ یا سؤال را فقط به‌صورت متن بفرستید.", back("a_contest")
    )
    return CHART_CONTEST_INPUT


async def chart_contest_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    photo_id = update.message.photo[-1].file_id if update.message.photo else None
    question = (update.message.caption if update.message.photo else update.message.text) or "جهت بعدی بازار؟"
    context.user_data["chart_contest"] = {"question": question[:500], "photo_file_id": photo_id}
    await reply(update, "مدت مسابقه چارت را انتخاب کنید:", _contest_duration_rows("chart_duration"))
    return CHART_CONTEST_DURATION


async def chart_contest_duration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    data = context.user_data.get("chart_contest")
    if not data:
        await query.answer("اطلاعات مسابقه منقضی شده است.", show_alert=True)
        return ConversationHandler.END
    try:
        minutes = int(query.data.split(":", 1)[1])
        contest = with_db(
            lambda db: start_chart_contest(
                db,
                data["question"],
                data.get("photo_file_id"),
                minutes,
                _contest_reward_settings(db)["chart"],
            )
        )
    except (ValueError, KeyError) as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    with_db(lambda db: audit(db, query.from_user.id, "chart_contest_start", f"{contest['id']}:{minutes}m"))
    context.user_data.pop("chart_contest", None)
    await edit(
        query,
        f"✅ مسابقه چارت تا {display_dt(contest['ends_at'])} شروع شد. "
        f"امتیاز هر برنده: {int(contest.get('reward_points', 5))}.",
        back("a_contest"),
    )
    return ConversationHandler.END


async def chart_contest_end(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    contest = load_db().get("chart_contest", {})
    if contest.get("status") not in {"active", "awaiting_result"}:
        await query.answer("مسابقه تسویه‌نشده‌ای وجود ندارد.", show_alert=True)
        return ConversationHandler.END
    rows = [
        [
            InlineKeyboardButton("📈 UP", callback_data="chart_final:UP"),
            InlineKeyboardButton("📉 DOWN", callback_data="chart_final:DOWN"),
            InlineKeyboardButton("➡️ FLAT", callback_data="chart_final:FLAT"),
        ],
        back("a_contest")[0],
    ]
    await edit(query, "پاسخ صحیح را انتخاب کنید:", rows)
    return CHART_CONTEST_FINAL


async def chart_contest_final(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    answer = query.data.split(":", 1)[1]
    try:
        contest, winners = with_db(lambda db: end_chart_contest(db, answer))
    except ValueError as exc:
        await query.answer(str(exc), show_alert=True)
        return CHART_CONTEST_FINAL
    if not contest:
        await query.answer("مسابقه‌ای وجود ندارد.", show_alert=True)
        return ConversationHandler.END
    with_db(
        lambda db: [
            record_user_reward(
                db,
                uid,
                "جایزه مسابقه چارت",
                reward_type="points",
                detail=f"{int(contest.get('reward_points', 5))} امتیاز",
                source="contest:chart",
                reference_id=contest["id"],
            )
            for uid in winners
        ]
    )
    for uid in winners:
        try:
            await context.bot.send_message(
                int(uid),
                f"🏆 پاسخ مسابقه چارت شما صحیح بود و {int(contest.get('reward_points', 5))} امتیاز دریافت کردید.",
            )
        except TelegramError:
            logger.info("Could not notify chart winner %s", uid)
    with_db(lambda db: audit(db, query.from_user.id, "chart_contest_end", f"{contest['id']}:{answer}"))
    await edit(query, f"✅ مسابقه با پاسخ <b>{answer}</b> پایان یافت. برندگان: <b>{len(winners)}</b>", back("a_contest"))
    return ConversationHandler.END


async def candle_contest_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    existing = load_db().get("candle_contest", {})
    if existing.get("status") in {"active", "awaiting_result"}:
        await query.answer("مسابقه کندل تسویه‌نشده وجود دارد.", show_alert=True)
        return ConversationHandler.END
    await edit(query, "مدت مسابقه کندل را انتخاب کنید:", _contest_duration_rows("candle_duration"))
    return CANDLE_CONTEST_DURATION


async def candle_contest_duration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    try:
        minutes = int(query.data.split(":", 1)[1])
        contest = with_db(
            lambda db: start_candle_contest(
                db,
                minutes,
                {
                    1: _contest_reward_settings(db)["candle1"],
                    2: _contest_reward_settings(db)["candle2"],
                    3: _contest_reward_settings(db)["candle3"],
                },
            )
        )
    except ValueError as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    with_db(lambda db: audit(db, query.from_user.id, "candle_contest_start", f"{contest['id']}:{minutes}m"))
    rewards = contest.get("reward_by_rank", {})
    await edit(
        query,
        f"✅ مسابقه کندل تا {display_dt(contest['ends_at'])} فعال شد. "
        f"امتیاز رتبه‌ها: {rewards.get('1', 0)}/{rewards.get('2', 0)}/{rewards.get('3', 0)}.",
        back("a_contest"),
    )
    return ConversationHandler.END


async def candle_contest_end(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    contest = load_db().get("candle_contest", {})
    if contest.get("status") not in {"active", "awaiting_result"}:
        await query.answer("مسابقه تسویه‌نشده‌ای وجود ندارد.", show_alert=True)
        return ConversationHandler.END
    await edit(query, "قیمت نهایی بسته‌شدن کندل را وارد کنید:", back("a_contest"))
    return CANDLE_CONTEST_FINAL


async def candle_contest_final(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update):
        return ConversationHandler.END
    try:
        final_price = parse_finite_float(update.message.text, positive=True)
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return CANDLE_CONTEST_FINAL
    contest, results = with_db(lambda db: end_candle_contest(db, final_price))
    if not contest:
        await reply(update, "❌ مسابقه‌ای وجود ندارد.")
        return ConversationHandler.END
    with_db(
        lambda db: [
            record_user_reward(
                db,
                row["uid"],
                f"رتبه {row['rank']} مسابقه کندل",
                reward_type="points",
                detail=f"{row['points']} امتیاز",
                source="contest:candle",
                reference_id=contest["id"],
            )
            for row in results[:3]
            if int(row.get("points", 0) or 0) > 0
        ]
    )
    for row in results[:3]:
        try:
            await context.bot.send_message(int(row["uid"]), f"🏆 رتبه {row['rank']} مسابقه کندل؛ {row['points']} امتیاز دریافت کردید.")
        except TelegramError:
            logger.info("Could not notify candle winner %s", row["uid"])
    with_db(lambda db: audit(db, update.effective_user.id, "candle_contest_end", contest["id"]))
    lines = [f"✅ مسابقه کندل با قیمت {final_price} پایان یافت."]
    for row in results[:5]:
        lines.append(f"#{row['rank']} | <code>{row['uid']}</code> | {row['guess']} | +{row['points']}")
    await reply(update, "\n".join(lines), [[InlineKeyboardButton("🔙 مسابقات", callback_data="a_contest")]])
    return ConversationHandler.END


# ───────────────────────────── Admin signal flow ──────────────────────────────
async def a_signal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    rows = [[InlineKeyboardButton(symbol, callback_data=f"sig_symbol:{symbol}")] for symbol in SYMBOLS]
    rows.append([InlineKeyboardButton("✏️ وارد کردن نماد دلخواه", callback_data="sig_symbol:manual")])
    rows += back("admin_home")
    await edit(query, "📡 نماد سیگنال را انتخاب کنید یا نماد بروکر را دقیقاً وارد کنید:", rows)
    return SIG_SYMBOL


def _signal_side_rows() -> list[list[InlineKeyboardButton]]:
    return [
        [InlineKeyboardButton("🟢 BUY", callback_data="sig_side:buy"), InlineKeyboardButton("🔴 SELL", callback_data="sig_side:sell")],
        back("a_signal")[0],
    ]


async def signal_symbol(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]
    if value == "manual":
        context.user_data.pop("signal", None)
        await edit(
            query,
            "✏️ نماد را دقیقاً مطابق نام بروکر وارد کنید؛ مثال: <code>XAUUSD</code>، <code>BTCUSDT</code> یا <code>NAS100.cash</code>",
            back("a_signal"),
        )
        return SIG_SYMBOL

    from modules.signal import normalize_signal_symbol

    context.user_data["signal"] = {"symbol": normalize_signal_symbol(value)}
    await edit(query, "نوع سیگنال را انتخاب کنید:", _signal_side_rows())
    return SIG_TYPE


async def signal_symbol_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    from modules.signal import normalize_signal_symbol

    try:
        symbol = normalize_signal_symbol(update.message.text or "")
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return SIG_SYMBOL
    context.user_data["signal"] = {"symbol": symbol}
    await reply(update, f"✅ نماد ثبت شد: <code>{esc(symbol)}</code>\nنوع سیگنال را انتخاب کنید:", _signal_side_rows())
    return SIG_TYPE


async def signal_side(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data["signal"]["side"] = query.data.split(":", 1)[1]
    await edit(query, "📍 قیمت ورود را وارد کنید:", back("a_signal"))
    return SIG_ENTRY


async def signal_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    from modules.signal import normalize_signal_price

    try:
        value = normalize_signal_price(update.message.text or "", "قیمت ورود")
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return SIG_ENTRY
    context.user_data["signal"]["entry"] = value
    await reply(update, "🎯 اهداف را با کاما جدا کنید؛ مثال: <code>1920, 1925, 1930</code>")
    return SIG_TP


async def signal_targets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    values = [part.strip() for part in (update.message.text or "").split(",") if part.strip()]
    if not 1 <= len(values) <= 10:
        await reply(update, "❌ بین ۱ تا ۱۰ هدف وارد کنید.")
        return SIG_TP
    from modules.signal import normalize_signal_price, validate_signal_targets

    try:
        values = [normalize_signal_price(value, f"هدف {index}") for index, value in enumerate(values, start=1)]
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return SIG_TP

    data = context.user_data.get("signal", {})
    try:
        validate_signal_targets(data.get("entry", ""), values, data.get("side", ""))
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}\nاهداف را دوباره وارد کنید:")
        return SIG_TP
    context.user_data["signal"]["targets"] = values
    await reply(update, "🛑 حد ضرر را وارد کنید:")
    return SIG_SL


async def signal_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    from modules.signal import normalize_signal_price, validate_signal_stop

    try:
        value = normalize_signal_price(update.message.text or "", "حد ضرر")
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return SIG_SL

    data = context.user_data.get("signal", {})
    try:
        validate_signal_stop(data.get("entry", ""), value, data.get("side", ""))
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}\nحد ضرر را دوباره وارد کنید:")
        return SIG_SL
    context.user_data["signal"]["stop"] = value
    rows = [
        [
            InlineKeyboardButton("۰.۵٪", callback_data="sig_risk:0.5"),
            InlineKeyboardButton("۱٪", callback_data="sig_risk:1"),
            InlineKeyboardButton("۲٪", callback_data="sig_risk:2"),
        ],
        [InlineKeyboardButton("✏️ دستی", callback_data="sig_risk:manual")],
    ]
    await reply(update, "⚡ درصد ریسک را انتخاب کنید:", rows)
    return SIG_RISK


async def signal_risk_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]
    if value == "manual":
        await edit(query, "درصد ریسک را وارد کنید؛ حداکثر ۲۰:", back("a_signal"))
        return SIG_RISK
    context.user_data["signal"]["risk"] = value
    await edit(query, "⏱ تایم‌فریم را وارد کنید؛ مثال: <code>15M</code>، <code>1H</code> یا <code>4H</code>", back("a_signal"))
    return SIG_TIMEFRAME


async def signal_risk_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    from modules.signal import normalize_signal_risk

    try:
        value = normalize_signal_risk(update.message.text or "")
    except ValueError as exc:
        await reply(update, f"❌ {esc(exc)}")
        return SIG_RISK
    context.user_data["signal"]["risk"] = value
    await reply(update, "⏱ تایم‌فریم را وارد کنید؛ مثال: <code>15M</code>، <code>1H</code> یا <code>4H</code>", back("a_signal"))
    return SIG_TIMEFRAME



async def signal_timeframe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    value = (update.effective_message.text or "").strip().upper()
    if not 1 <= len(value) <= 10:
        await reply(update, "❌ تایم‌فریم باید ۱ تا ۱۰ کاراکتر باشد.")
        return SIG_TIMEFRAME
    context.user_data["signal"]["timeframe"] = value
    await reply(update, "📊 نوع تحلیل را وارد کنید؛ مثال: <code>TECHNICAL</code>، <code>FUNDAMENTAL</code> یا <code>HYBRID</code>")
    return SIG_ANALYSIS


async def signal_analysis(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    value = (update.effective_message.text or "").strip().upper()
    if not 2 <= len(value) <= 18:
        await reply(update, "❌ نوع تحلیل باید ۲ تا ۱۸ کاراکتر باشد.")
        return SIG_ANALYSIS
    context.user_data["signal"]["analysis"] = value
    await reply(update, "⚡ نوسان بازار را وارد کنید؛ مثال: <code>LOW</code>، <code>MEDIUM</code> یا <code>HIGH</code>")
    return SIG_VOLATILITY


async def signal_volatility(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    value = (update.effective_message.text or "").strip().upper()
    if not 2 <= len(value) <= 12:
        await reply(update, "❌ نوسان باید ۲ تا ۱۲ کاراکتر باشد.")
        return SIG_VOLATILITY
    context.user_data["signal"]["volatility"] = value
    await reply(update, "🧭 استراتژی را وارد کنید؛ مثال: <code>TREND FOLLOWING</code> یا <code>BREAKOUT</code>")
    return SIG_STRATEGY


async def signal_strategy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    value = (update.effective_message.text or "").strip().upper()
    if not 2 <= len(value) <= 22:
        await reply(update, "❌ استراتژی باید ۲ تا ۲۲ کاراکتر باشد.")
        return SIG_STRATEGY
    context.user_data["signal"]["strategy"] = value
    await reply(update, "💎 میزان اطمینان را وارد کنید؛ مثال: <code>MEDIUM</code> یا <code>HIGH</code>")
    return SIG_CONFIDENCE


async def signal_confidence(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    value = (update.effective_message.text or "").strip().upper()
    if not 2 <= len(value) <= 12:
        await reply(update, "❌ میزان اطمینان باید ۲ تا ۱۲ کاراکتر باشد.")
        return SIG_CONFIDENCE
    context.user_data["signal"]["confidence"] = value
    await reply(update, "📝 حداکثر سه نکته را با علامت <code>|</code> جدا کنید. برای بدون توضیح، <code>-</code> بفرستید.")
    return SIG_NOTES


async def signal_notes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    notes = [] if raw == "-" else [part.strip()[:180] for part in raw.split("|") if part.strip()][:3]
    context.user_data["signal"]["notes"] = notes
    await reply(update, "مقصد ارسال را انتخاب کنید:", _signal_target_rows())
    return SIG_TARGET


def _signal_target_rows() -> list[list[InlineKeyboardButton]]:
    return [
        [
            InlineKeyboardButton("📢 عمومی", callback_data="sig_target:public"),
            InlineKeyboardButton("🔒 خصوصی", callback_data="sig_target:private"),
            InlineKeyboardButton("🔁 هر دو", callback_data="sig_target:both"),
        ],
        back("a_signal")[0],
    ]


async def signal_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer("در حال ساخت و ارسال…")
    target = query.data.split(":", 1)[1]
    data = context.user_data.get("signal")
    if not data:
        await query.answer("اطلاعات سیگنال منقضی شده است.", show_alert=True)
        return ConversationHandler.END
    from modules.signal import create_signal_async, send_signal

    try:
        signal = await create_signal_async(
            data["symbol"],
            data["entry"],
            data["targets"],
            data["stop"],
            data["side"],
            data["risk"],
            brand_handle=SETTINGS.signal_brand_handle,
            timeframe=data.get("timeframe", "1H"),
            analysis=data.get("analysis", "TECHNICAL"),
            volatility=data.get("volatility", "MEDIUM"),
            strategy=data.get("strategy", "TREND FOLLOWING"),
            confidence=data.get("confidence", "HIGH"),
            notes=data.get("notes") or [],
        )
        data["symbol"] = signal["symbol"]
        data["side"] = signal["side"]
        errors = await send_signal(context.bot, signal, target, SETTINGS.public_channel_id, SETTINGS.private_channel_id)
    except Exception:
        logger.exception("Signal generation failed")
        await edit(query, "❌ ساخت یا ارسال سیگنال انجام نشد. جزئیات در لاگ ثبت شد.", back("admin_home"))
        return ConversationHandler.END

    def store(db: dict) -> dict[str, Any]:
        requested_channels = [name for name in ("public", "private") if target in {name, "both"}]
        failed_channels = set()
        if any(str(item).startswith("عمومی:") for item in errors):
            failed_channels.add("public")
        if any(str(item).startswith("خصوصی:") for item in errors):
            failed_channels.add("private")
        delivered_channels = [name for name in requested_channels if name not in failed_channels]
        record = register_signal_record(
            db,
            {
                **data,
                "target": target,
                "requested_channels": requested_channels,
                "delivered_channels": delivered_channels,
                "created_at": utc_iso(),
                "admin_id": query.from_user.id,
                "errors": errors,
            },
        )
        audit(db, query.from_user.id, "send_signal", f"{record['id']}:{data['symbol']}:{target}")
        return record

    stored_signal = with_db(store)
    context.user_data.pop("signal", None)
    if errors:
        await edit(query, "⚠️ ارسال با خطا انجام شد:\n" + "\n".join(esc(item) for item in errors), back("admin_home"))
    else:
        await edit(query, f"✅ سیگنال با موفقیت ارسال شد.\nشناسه پیگیری: <code>#{stored_signal['id']}</code>", back("admin_home"))
    return ConversationHandler.END



async def a_signal_results(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return
    query = update.callback_query
    await query.answer()
    signals = [
        row
        for row in reversed(load_db().get("signals", []))
        if isinstance(row, dict) and str(row.get("id", "")).isdigit()
    ]
    open_rows = [row for row in signals if row.get("status", "open") == "open"][:30]
    rows: list[list[InlineKeyboardButton]] = []
    for row in open_rows:
        rows.append([
            InlineKeyboardButton(
                f"#{row.get('id')} | {row.get('symbol')} | {str(row.get('side','')).upper()} | {row.get('target')}",
                callback_data=f"sig_result_view:{row.get('id')}",
            )
        ])
    rows.extend([
        [InlineKeyboardButton("📊 آمار کانال عمومی", callback_data="sig_stats:public"), InlineKeyboardButton("🔒 آمار کانال خصوصی", callback_data="sig_stats:private")],
        back("admin_home")[0],
    ])
    text = "📈 <b>نتایج سیگنال‌ها</b>\nسیگنال‌های باز را انتخاب و نتیجه نهایی را ثبت کنید."
    if not open_rows:
        text += "\n\nسیگنال بازی وجود ندارد."
    await edit(query, text, rows)


async def signal_result_view(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return
    query = update.callback_query
    await query.answer()
    signal_id = int(query.data.split(":", 1)[1])
    row = next((item for item in load_db().get("signals", []) if int(item.get("id", 0) or 0) == signal_id), None)
    if not row:
        await query.answer("سیگنال پیدا نشد", show_alert=True)
        return
    lines = [
        f"📡 <b>سیگنال #{signal_id}</b>",
        f"نماد: <b>{esc(row.get('symbol'))}</b>",
        f"نوع: <b>{esc(str(row.get('side','')).upper())}</b>",
        f"ورود: <code>{esc(row.get('entry'))}</code>",
        f"هدف‌ها: <code>{esc(', '.join(row.get('targets', [])))}</code>",
        f"حد ضرر: <code>{esc(row.get('stop'))}</code>",
        f"مقصد: <b>{esc(row.get('target'))}</b>",
        f"وضعیت: <b>{esc(row.get('status','open'))}</b>",
    ]
    rows = [
        [InlineKeyboardButton("✅ تارگت", callback_data=f"sig_result_set:{signal_id}:target"), InlineKeyboardButton("🛑 استاپ", callback_data=f"sig_result_set:{signal_id}:stop")],
        [InlineKeyboardButton("🚫 کنسل‌شده", callback_data=f"sig_result_set:{signal_id}:cancelled")],
        back("a_signal_results")[0],
    ]
    await edit(query, "\n".join(lines), rows)


def _signal_result_message(row: dict[str, Any]) -> str:
    result = row.get("status")
    icon = {"target": "✅", "stop": "🛑", "cancelled": "🚫"}.get(result, "📌")
    label = SIGNAL_RESULTS.get(str(result), str(result))
    return (
        f"{icon} <b>نتیجه سیگنال #{row.get('id')}</b>\n"
        f"نماد: <b>{esc(row.get('symbol'))}</b>\n"
        f"نوع: <b>{esc(str(row.get('side','')).upper())}</b>\n"
        f"نتیجه نهایی: <b>{esc(label)}</b>"
    )


async def signal_result_set_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return
    query = update.callback_query
    await query.answer()
    _, signal_id_text, result = query.data.split(":", 2)
    try:
        row = with_db(lambda db: set_signal_result(db, int(signal_id_text), result, query.from_user.id))
        with_db(lambda db: audit(db, query.from_user.id, "signal_result", f"{signal_id_text}:{result}"))
    except ValueError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    message = _signal_result_message(row)
    destinations: list[int] = []
    delivered_channels = row.get("delivered_channels")
    channels = set(delivered_channels) if isinstance(delivered_channels, list) else {
        name for name in ("public", "private") if row.get("target") in {name, "both"}
    }
    if "public" in channels:
        destinations.append(SETTINGS.public_channel_id)
    if "private" in channels:
        destinations.append(SETTINGS.private_channel_id)
    errors = 0
    for chat_id in destinations:
        try:
            await context.bot.send_message(chat_id, message, parse_mode=ParseMode.HTML)
        except TelegramError:
            errors += 1
    suffix = f"\n⚠️ ارسال نتیجه در {errors} کانال ناموفق بود." if errors else "\n✅ نتیجه در کانال‌های مرتبط ارسال شد."
    await edit(query, message + suffix, back("a_signal_results"))


def _signal_stats_text(db: dict[str, Any], channel: str) -> str:
    stats = signal_channel_stats(db, channel)
    completed = stats["target"] + stats["stop"]
    win_rate = (stats["target"] / completed * 100) if completed else 0
    title = "کانال عمومی" if channel == "public" else "کانال خصوصی"
    return (
        f"📊 <b>آمار سیگنال‌های {title}</b>\n\n"
        f"کل سیگنال‌ها: <b>{stats['total']}</b>\n"
        f"باز: <b>{stats['open']}</b>\n"
        f"✅ تارگت: <b>{stats['target']}</b>\n"
        f"🛑 استاپ: <b>{stats['stop']}</b>\n"
        f"🚫 کنسل‌شده: <b>{stats['cancelled']}</b>\n"
        f"📈 نرخ موفقیت سیگنال‌های بسته‌شده: <b>{win_rate:.1f}%</b>"
    )


async def signal_stats_view(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return
    query = update.callback_query
    await query.answer()
    channel = query.data.split(":", 1)[1]
    text = _signal_stats_text(load_db(), channel)
    rows = [[InlineKeyboardButton("📤 ارسال همین گزارش در کانال", callback_data=f"sig_stats_send:{channel}")], back("a_signal_results")[0]]
    await edit(query, text, rows)


async def signal_stats_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_admin(update, PERMISSION_SIGNALS):
        return
    query = update.callback_query
    await query.answer()
    channel = query.data.split(":", 1)[1]
    text = _signal_stats_text(load_db(), channel)
    chat_id = SETTINGS.public_channel_id if channel == "public" else SETTINGS.private_channel_id
    try:
        await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
    except TelegramError:
        await query.answer("ارسال گزارش ناموفق بود", show_alert=True)
        return
    await query.answer("گزارش ارسال شد", show_alert=True)


# ───────────────────────────── Application setup ──────────────────────────────
async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(update, f"👤 User ID: <code>{update.effective_user.id}</code>\n💬 Chat ID: <code>{update.effective_chat.id}</code>")



async def heartbeat_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    write_heartbeat(
        SETTINGS.heartbeat_file,
        status="running",
        details={"bot_username": SETTINGS.bot_username},
    )


async def post_shutdown(application: Application) -> None:
    try:
        write_heartbeat(
            SETTINGS.heartbeat_file,
            status="stopped",
            details={"bot_username": SETTINGS.bot_username},
        )
    except OSError:
        logger.exception("Could not write shutdown heartbeat")
    try:
        from modules.signal import shutdown_signal_executor
        shutdown_signal_executor()
    except Exception:
        logger.exception("Could not shut down signal image executor")


async def check_order_notifications(context: ContextTypes.DEFAULT_TYPE) -> None:
    # Recover abandoned approval claims. Any one-use invite created before a
    # process crash is revoked best-effort before the order becomes pending.
    stale_rows = with_db(stale_vip_order_claims)
    for order in stale_rows:
        revoke_error = ""
        invite_link = str(order.get("processing_invite_link") or "")
        if invite_link:
            try:
                await context.bot.revoke_chat_invite_link(
                    chat_id=SETTINGS.private_channel_id,
                    invite_link=invite_link,
                )
            except BadRequest:
                # Already revoked/expired/not found is safe for recovery.
                pass
            except TelegramError as exc:
                revoke_error = f"invite revoke failed: {exc.__class__.__name__}"
                logger.warning("Could not revoke stale approval invite for %s", order.get("order_id"))
        stale_order_id = str(order.get("order_id"))
        with_db(
            lambda db, oid=stale_order_id, err=revoke_error: recover_stale_order_claim(db, oid, err)
        )

    def collect(db: dict) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        admin_rows = [
            dict(order)
            for order in db.get("vip_orders", [])
            if isinstance(order, dict)
            and order.get("status") == "pending"
            and not order.get("admin_notified_at")
            and _notification_due(order, "admin")
        ][-20:]
        user_rows = [
            dict(order)
            for order in db.get("vip_orders", [])
            if isinstance(order, dict)
            and order.get("status") in {"approved", "rejected"}
            and not order.get("user_notified_at")
            and _notification_due(order, "user")
        ][-50:]
        return admin_rows, user_rows

    admin_rows, user_rows = with_db(collect)
    for order in admin_rows:
        success = await _notify_admins_about_order(context.bot, order)
        with_db(
            lambda db, oid=order["order_id"], ok=success: _mark_order_admin_notified(db, oid)
            if ok
            else _mark_order_admin_notify_failed(db, oid)
        )
    for order in user_rows:
        success = await _notify_order_user(context.bot, order)
        with_db(lambda db, oid=order["order_id"], ok=success: _mark_order_user_notification(db, oid, ok))


async def check_contest_deadlines(context: ContextTypes.DEFAULT_TYPE) -> None:
    candidates = with_db(refresh_all_contests)
    if not candidates:
        return
    labels = {"price": "قیمت", "chart": "چارت", "candle": "کندل"}
    for item in candidates:
        text = (
            f"⏰ زمان مسابقه {labels.get(item.get('type'), item.get('type'))} پایان یافت.\n"
            f"شناسه: <code>{esc(item.get('id'))}</code>\n"
            "برای ثبت نتیجه وارد پنل مسابقات شوید."
        )
        delivered = False
        errors: list[str] = []
        for admin_id in SETTINGS.admin_ids:
            try:
                await context.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
                delivered = True
            except TelegramError as exc:
                errors.append(exc.__class__.__name__)
                logger.warning("Could not notify admin %s about contest deadline", admin_id)
        error_summary = ",".join(errors)
        with_db(
            lambda db, row=item, ok=delivered, err=error_summary: mark_deadline_notification_result(
                db,
                str(row.get("type")),
                str(row.get("id")),
                success=ok,
                error=err,
            )
        )



async def post_init(application: Application) -> None:
    load_db()  # creates/migrates the database before accepting updates
    if application.job_queue is None:
        raise RuntimeError('JobQueue is unavailable. Install "python-telegram-bot[job-queue]".')
    write_heartbeat(
        SETTINGS.heartbeat_file,
        status="running",
        details={"bot_username": SETTINGS.bot_username},
    )
    application.job_queue.run_repeating(
        heartbeat_job,
        interval=SETTINGS.heartbeat_interval_seconds,
        first=SETTINGS.heartbeat_interval_seconds,
        name="application-heartbeat",
    )
    application.job_queue.run_repeating(
        check_expired_vips,
        interval=SETTINGS.vip_check_interval_seconds,
        first=15,
        name="vip-expiry-check",
    )
    application.job_queue.run_repeating(
        check_contest_deadlines,
        interval=SETTINGS.contest_check_interval_seconds,
        first=30,
        name="contest-deadline-check",
    )
    application.job_queue.run_repeating(
        check_order_notifications,
        interval=SETTINGS.order_notification_interval_seconds,
        first=45,
        name="order-notification-retry",
    )
    application.job_queue.run_repeating(
        check_price_alerts_job,
        interval=120,
        first=60,
        name="personal-price-alerts",
    )
    await application.bot.set_my_commands(
        [
            ("start", "نمایش منوی اصلی"),
            ("id", "نمایش شناسه کاربر و چت"),
            ("cancel", "لغو عملیات جاری"),
        ]
    )
    me = await application.bot.get_me()
    logger.info("VordexFX bot started as @%s", me.username)



async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled update error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("❌ خطای پیش‌بینی‌نشده‌ای رخ داد. دوباره تلاش کنید.")
        except TelegramError:
            pass


async def unknown_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Recover stale buttons by opening their nearest live menu instead of leaving them dead."""
    query = update.callback_query
    data = str(query.data or "")
    context.user_data.clear()

    recovery_routes = (
        (("buy_",), u_vip),
        (("calc:", "risk:"), u_calc),
        (("contest_price", "contest_candle", "chart_answer:"), u_contests),
        (("sig_",), a_signal),
        (("vip_field:",), a_vip_settings),
        (("disc_",), a_disc),
        (("price_alert", "pa_", "usdt_convert"), u_price),
        (("admin_user", "bcast_", "a_users", "a_broadcast"), admin_home),
        (("admin_add", "admin_manage:", "admin_perm:", "admin_remove:", "a_admins"), a_admins),
        (("sig_result", "sig_stats", "a_signal_results"), a_signal_results),
        (("reward_points:", "a_reward_points"), a_reward_points),
        (("lesson_",), a_edu),
        (("mission_",), a_missions),
        (("vip_extend", "vip_days:"), a_vip_ext),
        (("ticket_u",), u_support),
        (("ticket_a",), a_tickets),
        (("faq_add", "faq_delete:"), a_faq),
        (("faq:",), u_faq),
        (("price_contest", "pc_", "chart_contest", "chart_duration:", "chart_final:", "candle_contest", "candle_duration:", "contest_rewards_set"), a_contest),
        (("approve:", "reject:", "pending_detail:", "a_pending:"), a_pending),
        (("reward_done:",), a_reward_requests),
        (("redeem:",), u_rewards),
        (("edu_cat:", "lesson:"), u_edu),
        (("price:", "iran_prices"), u_price),
    )
    for prefixes, callback in recovery_routes:
        if any(data == prefix or data.startswith(prefix) for prefix in prefixes):
            await callback(update, context)
            return

    await query.answer("منوی دکمه قدیمی تازه‌سازی شد.", show_alert=False)
    await edit(query, "🏠 <b>منوی اصلی</b>", main_menu(query.from_user.id))


def build_application() -> Application:
    app = Application.builder().token(SETTINGS.bot_token).post_init(post_init).post_shutdown(post_shutdown).build()

    buy_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(buy_has_coupon, pattern=r"^buy_has_coupon$"),
            CallbackQueryHandler(buy_no_coupon, pattern=r"^buy_no_coupon$"),
        ],
        states={
            BUY_COUPON: [MessageHandler(filters.TEXT & ~filters.COMMAND, buy_coupon_text)],
            BUY_RECEIPT: [
                MessageHandler(filters.PHOTO, buy_receipt),
                MessageHandler(~filters.PHOTO & ~filters.COMMAND, buy_receipt_invalid),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(u_vip, pattern=r"^u_vip$")],
        allow_reentry=True,
        per_message=False,
    )

    calc_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(u_calc, pattern=r"^u_calc$")],
        states={
            CALC_SYMBOL: [CallbackQueryHandler(calc_symbol, pattern=r"^calc:")],
            CALC_BALANCE: [MessageHandler(filters.TEXT & ~filters.COMMAND, calc_balance)],
            CALC_RISK: [
                CallbackQueryHandler(calc_risk_button, pattern=r"^risk:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, calc_risk_text),
            ],
            CALC_ENTRY: [MessageHandler(filters.TEXT & ~filters.COMMAND, calc_entry)],
            CALC_SL: [MessageHandler(filters.TEXT & ~filters.COMMAND, calc_stop)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(u_calc, pattern=r"^u_calc$"),
            CallbackQueryHandler(home_callback, pattern=r"^home$"),
        ],
        allow_reentry=True,
        per_message=False,
    )

    user_contest_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(contest_price_join, pattern=r"^contest_price$"),
            CallbackQueryHandler(contest_candle_join, pattern=r"^contest_candle$"),
        ],
        states={
            PRICE_GUESS: [MessageHandler(filters.TEXT & ~filters.COMMAND, contest_price_guess)],
            CANDLE_GUESS: [MessageHandler(filters.TEXT & ~filters.COMMAND, candle_guess)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(u_contests, pattern=r"^u_contests$")],
        allow_reentry=True,
        per_message=False,
    )

    signal_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(a_signal, pattern=r"^a_signal$")],
        states={
            SIG_SYMBOL: [
                CallbackQueryHandler(signal_symbol, pattern=r"^sig_symbol:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, signal_symbol_text),
            ],
            SIG_TYPE: [CallbackQueryHandler(signal_side, pattern=r"^sig_side:")],
            SIG_ENTRY: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_entry)],
            SIG_TP: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_targets)],
            SIG_SL: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_stop)],
            SIG_RISK: [
                CallbackQueryHandler(signal_risk_button, pattern=r"^sig_risk:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, signal_risk_text),
            ],
            SIG_TIMEFRAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_timeframe)],
            SIG_ANALYSIS: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_analysis)],
            SIG_VOLATILITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_volatility)],
            SIG_STRATEGY: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_strategy)],
            SIG_CONFIDENCE: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_confidence)],
            SIG_NOTES: [MessageHandler(filters.TEXT & ~filters.COMMAND, signal_notes)],
            SIG_TARGET: [CallbackQueryHandler(signal_target, pattern=r"^sig_target:")],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(a_signal, pattern=r"^a_signal$"),
            CallbackQueryHandler(admin_home, pattern=r"^admin_home$"),
        ],
        allow_reentry=True,
        per_message=False,
    )

    vip_settings_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(a_vip_settings, pattern=r"^a_vip_settings$")],
        states={
            VIP_FIELD_VALUE: [
                CallbackQueryHandler(vip_field_select, pattern=r"^vip_field:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, vip_field_value),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(a_vip_settings, pattern=r"^a_vip_settings$"),
            CallbackQueryHandler(admin_home, pattern=r"^admin_home$"),
        ],
        allow_reentry=True,
        per_message=False,
    )

    discount_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(disc_create_start, pattern=r"^disc_create$"),
            CallbackQueryHandler(disc_send_start, pattern=r"^disc_send$"),
            CallbackQueryHandler(disc_random_start, pattern=r"^disc_random$"),
        ],
        states={
            DISC_PERCENT: [
                CallbackQueryHandler(disc_percent_select, pattern=r"^disc_percent:"),
                CallbackQueryHandler(disc_refill_do, pattern=r"^disc_refill_do:"),
            ],
            DISC_SEND_UID: [MessageHandler(filters.TEXT & ~filters.COMMAND, disc_send_uid)],
            DISC_SEND_PERCENT: [CallbackQueryHandler(disc_send_percent, pattern=r"^disc_send_percent:")],
            DISC_RANDOM_PERCENT: [CallbackQueryHandler(disc_random_percent, pattern=r"^disc_random_percent:")],
            DISC_RANDOM_COUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, disc_random_count)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_disc, pattern=r"^a_disc$")],
        allow_reentry=True,
        per_message=False,
    )

    price_alert_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(price_alert_new, pattern=r"^price_alert_new$"),
            CallbackQueryHandler(usdt_convert_start, pattern=r"^usdt_convert$"),
        ],
        states={
            PRICE_ALERT_ASSET: [CallbackQueryHandler(price_alert_asset, pattern=r"^pa_asset:")],
            PRICE_ALERT_CONDITION: [CallbackQueryHandler(price_alert_condition, pattern=r"^pa_cond:")],
            PRICE_ALERT_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, price_alert_value)],
            USDT_CONVERT_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, usdt_convert_amount)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(u_price, pattern=r"^u_price$")],
        allow_reentry=True,
        per_message=False,
    )

    admin_user_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(a_users, pattern=r"^a_users$"),
            CallbackQueryHandler(admin_user_points_start, pattern=r"^admin_user_points:"),
            CallbackQueryHandler(admin_user_ban_start, pattern=r"^admin_user_ban:"),
        ],
        states={
            ADMIN_USER_SEARCH: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_user_search)],
            ADMIN_USER_POINTS: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_user_points_input)],
            ADMIN_USER_BAN_REASON: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_user_ban_reason)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(admin_home, pattern=r"^admin_home$")],
        allow_reentry=True,
        per_message=False,
    )

    admin_access_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(admin_add_start, pattern=r"^admin_add$")],
        states={ADMIN_ADD_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_id_input)]},
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(a_admins, pattern=r"^a_admins$"),
            CallbackQueryHandler(admin_home, pattern=r"^admin_home$"),
        ],
        allow_reentry=True,
        per_message=False,
    )

    broadcast_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(a_broadcast, pattern=r"^a_broadcast$")],
        states={
            BROADCAST_SEGMENT: [CallbackQueryHandler(broadcast_segment, pattern=r"^bcast_segment:")],
            BROADCAST_MESSAGE: [MessageHandler(filters.TEXT & ~filters.COMMAND, broadcast_message)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(admin_home, pattern=r"^admin_home$")],
        allow_reentry=True,
        per_message=False,
    )

    reward_points_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(reward_points_select, pattern=r"^reward_points:")],
        states={REWARD_POINTS_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, reward_points_input)]},
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_reward_points, pattern=r"^a_reward_points$")],
        allow_reentry=True,
        per_message=False,
    )

    lesson_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(lesson_add_start, pattern=r"^lesson_add$")],
        states={LESSON_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, lesson_add_input)]},
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_edu, pattern=r"^a_edu$")],
        allow_reentry=True,
        per_message=False,
    )

    mission_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(mission_add_start, pattern=r"^mission_add$"),
            CallbackQueryHandler(mission_manual_start, pattern=r"^mission_manual$"),
        ],
        states={
            MISSION_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, mission_add_input)],
            MISSION_MANUAL_UID: [MessageHandler(filters.TEXT & ~filters.COMMAND, mission_manual_uid)],
            MISSION_MANUAL_ID: [CallbackQueryHandler(mission_manual_complete, pattern=r"^mission_manual_id:")],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_missions, pattern=r"^a_missions$")],
        allow_reentry=True,
        per_message=False,
    )

    vip_extension_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(vip_extend_one_start, pattern=r"^vip_extend_one$"),
            CallbackQueryHandler(vip_extend_all_start, pattern=r"^vip_extend_all$"),
        ],
        states={
            VIP_EXT_UID: [MessageHandler(filters.TEXT & ~filters.COMMAND, vip_extend_uid)],
            VIP_EXT_DAYS: [CallbackQueryHandler(vip_extend_days, pattern=r"^vip_days:")],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_vip_ext, pattern=r"^a_vip_ext$")],
        allow_reentry=True,
        per_message=False,
    )

    ticket_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(ticket_new_start, pattern=r"^ticket_new$"),
            CallbackQueryHandler(ticket_user_reply_start, pattern=r"^ticket_u_reply:\d+$"),
            CallbackQueryHandler(ticket_admin_reply_start, pattern=r"^ticket_a_reply:\d+$"),
        ],
        states={
            TICKET_NEW_MESSAGE: [MessageHandler(filters.TEXT & ~filters.COMMAND, ticket_new_message)],
            TICKET_USER_REPLY: [MessageHandler(filters.TEXT & ~filters.COMMAND, ticket_user_reply_message)],
            TICKET_ADMIN_REPLY: [MessageHandler(filters.TEXT & ~filters.COMMAND, ticket_admin_reply_message)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(u_support, pattern=r"^u_support$"),
            CallbackQueryHandler(a_tickets, pattern=r"^a_tickets$"),
        ],
        allow_reentry=True,
        per_message=False,
    )

    faq_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(faq_add_start, pattern=r"^faq_add$")],
        states={
            FAQ_ADD_QUESTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, faq_add_question)],
            FAQ_ADD_ANSWER: [MessageHandler(filters.TEXT & ~filters.COMMAND, faq_add_answer)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_faq, pattern=r"^a_faq$")],
        allow_reentry=True,
        per_message=False,
    )

    contest_reward_conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(contest_rewards_start, pattern=r"^contest_rewards_set$")],
        states={CONTEST_REWARD_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, contest_rewards_input)]},
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_contest, pattern=r"^a_contest$")],
        allow_reentry=True,
        per_message=False,
    )

    admin_contest_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(price_contest_start, pattern=r"^price_contest_start$"),
            CallbackQueryHandler(price_contest_end, pattern=r"^price_contest_end$"),
            CallbackQueryHandler(chart_contest_start, pattern=r"^chart_contest_start$"),
            CallbackQueryHandler(chart_contest_end, pattern=r"^chart_contest_end$"),
            CallbackQueryHandler(candle_contest_start, pattern=r"^candle_contest_start$"),
            CallbackQueryHandler(candle_contest_end, pattern=r"^candle_contest_end$"),
        ],
        states={
            PRICE_CONTEST_SYMBOL: [CallbackQueryHandler(price_contest_symbol, pattern=r"^pc_symbol:")],
            PRICE_CONTEST_MEDIA: [
                CallbackQueryHandler(price_contest_media_skip, pattern=r"^pc_media_skip$"),
                MessageHandler((filters.PHOTO | filters.TEXT) & ~filters.COMMAND, price_contest_media),
            ],
            PRICE_CONTEST_DURATION: [CallbackQueryHandler(price_contest_duration, pattern=r"^pc_duration:")],
            PRICE_CONTEST_FINAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, price_contest_final)],
            CHART_CONTEST_INPUT: [MessageHandler((filters.PHOTO | filters.TEXT) & ~filters.COMMAND, chart_contest_input)],
            CHART_CONTEST_DURATION: [CallbackQueryHandler(chart_contest_duration, pattern=r"^chart_duration:")],
            CHART_CONTEST_FINAL: [CallbackQueryHandler(chart_contest_final, pattern=r"^chart_final:")],
            CANDLE_CONTEST_DURATION: [CallbackQueryHandler(candle_contest_duration, pattern=r"^candle_duration:")],
            CANDLE_CONTEST_FINAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, candle_contest_final)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command), CallbackQueryHandler(a_contest, pattern=r"^a_contest$")],
        allow_reentry=True,
        per_message=False,
    )

    app.add_handler(CallbackQueryHandler(banned_guard), group=-1)
    app.add_handler(MessageHandler(filters.ALL, banned_guard), group=-1)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("id", id_command))
    app.add_handler(CommandHandler("cancel", cancel_command))

    for conversation in (
        buy_conversation,
        calc_conversation,
        user_contest_conversation,
        signal_conversation,
        vip_settings_conversation,
        discount_conversation,
        price_alert_conversation,
        admin_user_conversation,
        admin_access_conversation,
        broadcast_conversation,
        reward_points_conversation,
        lesson_conversation,
        mission_conversation,
        vip_extension_conversation,
        ticket_conversation,
        faq_conversation,
        contest_reward_conversation,
        admin_contest_conversation,
    ):
        app.add_handler(conversation)

    simple_handlers = [
        (r"^home$", home_callback),
        (r"^admin_home$", admin_home),
        (r"^a_admins$", a_admins),
        (r"^admin_manage:\d+$", admin_manage),
        (r"^admin_perm:\d+:(?:signals|education)$", admin_permission_toggle),
        (r"^admin_remove:\d+$", admin_remove),
        (r"^u_vip$", u_vip),
        (r"^u_price$", u_price),
        (r"^price:", price_fetch),
        (r"^iran_prices(?:_refresh)?$", iran_prices),
        (r"^price_alerts$", price_alerts_menu),
        (r"^price_alert_list$", price_alert_list),
        (r"^pa_delete:\d+$", price_alert_delete),
        (r"^u_score$", u_score),
        (r"^u_contests$", u_contests),
        (r"^contest_chart$", contest_chart_join),
        (r"^chart_answer:", chart_answer),
        (r"^u_referral$", u_referral),
        (r"^u_rewards$", u_rewards),
        (r"^u_my_rewards$", u_my_rewards),
        (r"^redeem:", redeem_reward),
        (r"^u_missions$", u_missions),
        (r"^u_edu$", u_edu),
        (r"^edu_cat:", edu_category),
        (r"^lesson:", edu_lesson),
        (r"^u_support$", u_support),
        (r"^ticket_user_list$", ticket_user_list),
        (r"^ticket_u:\d+$", ticket_user_detail),
        (r"^u_faq$", u_faq),
        (r"^faq:\d+$", faq_answer),
        (r"^u_leaderboard$", u_leaderboard),
        (r"^approve:", admin_approve),
        (r"^reject:", admin_reject),
        (r"^a_pending(?::\d+)?$", a_pending),
        (r"^pending_detail:[A-Z0-9]+(?::\d+)?$", pending_detail),
        (r"^a_dashboard$", a_dashboard),
        (r"^a_logs$", a_logs),
        (r"^a_tickets$", a_tickets),
        (r"^a_tickets_closed$", ticket_admin_closed_list),
        (r"^ticket_a:\d+$", ticket_admin_detail),
        (r"^ticket_a_(?:close|open):\d+$", ticket_admin_status),
        (r"^a_faq$", a_faq),
        (r"^faq_delete:\d+$", faq_delete_admin),
        (r"^a_leaderboard$", a_leaderboard),
        (r"^a_contest_stats$", a_contest_stats),
        (r"^a_reward_requests$", a_reward_requests),
        (r"^a_user_rewards(?::\d+)?$", a_user_rewards),
        (r"^a_reward_points$", a_reward_points),
        (r"^admin_user_unban$", admin_user_unban),
        (r"^a_export_csv$", a_export_csv),
        (r"^a_signal_results$", a_signal_results),
        (r"^sig_result_view:\d+$", signal_result_view),
        (r"^sig_result_set:\d+:(?:target|stop|cancelled)$", signal_result_set_handler),
        (r"^sig_stats:(?:public|private)$", signal_stats_view),
        (r"^sig_stats_send:(?:public|private)$", signal_stats_send),
        (r"^reward_done:", reward_done),
        (r"^a_disc$", a_disc),
        (r"^disc_list$", disc_list),
        (r"^a_edu$", a_edu),
        (r"^lesson_list$", lesson_list),
        (r"^lesson_delete:", lesson_delete),
        (r"^a_missions$", a_missions),
        (r"^mission_delete_menu$", mission_delete_menu),
        (r"^mission_delete:", mission_delete),
        (r"^a_vip_ext$", a_vip_ext),
        (r"^a_contest$", a_contest),
    ]
    for pattern, callback in simple_handlers:
        app.add_handler(CallbackQueryHandler(callback, pattern=pattern))

    app.add_handler(CallbackQueryHandler(unknown_callback))
    app.add_error_handler(error_handler)
    return app


def main() -> None:
    SETTINGS.validate()
    acquire_single_instance(SETTINGS.db_file.parent / ".vordex-bot.lock")
    configure_logging()
    with_db(ensure_discount_system)
    application = build_application()
    logger.info("Starting polling")
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
