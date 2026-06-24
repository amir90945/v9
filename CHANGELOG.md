## 3.5.0
- Added role-based limited administrators managed directly by the primary admin using numeric Telegram user IDs.
- Added independent permissions for signal publishing/result management and education management.
- Limited administrators see only the sections explicitly granted to them and cannot access other admin callbacks, including through old buttons.
- Added in-bot admin listing, permission toggles, editing and complete access removal.
- Added schema version 9 migration for persistent delegated-admin permissions without deleting existing data.
- Added regression tests for permission isolation, primary-admin protection and access revocation.

## 3.4.0
- Added a persistent "My Rewards" ledger for discounts, contest prizes, store rewards and admin-delivered prizes.
- Added admin reward browsing and configurable point costs for every reward-shop item.
- Added complete signal outcome tracking (target, stop, cancelled), per-channel statistics and channel report publishing.
- Signal creation now asks the admin for timeframe, analysis, volatility, strategy, confidence and notes; all values render dynamically in the image.
- Added personal price alerts for Iranian dollar, Tether and 18K gold with automatic background checks.
- Added a Tether-to-toman converter using the current market snapshot.
- Added admin user search/profile, point adjustments with reasons, temporary/permanent bans, segmented broadcasts and CSV exports.
- Added random discount-code distribution to a selected number of unique registered users from a chosen discount tier.
- Signal statistics now count actual successful channel deliveries when a multi-channel send partially fails.
- Expanded the admin dashboard with reward, alert, ticket, ban and open-signal metrics.
- Added database schema migration and regression tests for all new data structures and workflows.

## 3.3.3
- Added Iran market prices for free-market dollar, Tether in toman, and 18K gold per gram.
- Uses optional BrsApi exact data when BRS_API_KEY is configured.
- Works without any API key using public Nobitex/Wallex Tether feeds plus global gold pricing.
- Added 60-second in-memory caching, persistent stale-cache fallback, refresh controls, source labels, and estimate warnings.
- Added automated parser, fallback, cache, and invalid-key regression tests.

## 3.3.2
- Rebuilt the signal image theme to match the approved cinematic purple-blue tornado reference.
- Dynamic BUY/SELL direction, symbol, entry, stop-loss, up to 10 take-profits, risk, market chart, momentum, date/time, timeframe, trend, analysis, volatility, strategy, confidence and notes are now rendered into the image.
- BUY charts render upward in cyan/green and SELL charts render downward in red.
- Added the approved theme asset to the deployment package and refreshed preview images.

## 3.3.1
- Fixed stale/expired inline-button behavior across user and admin flows.
- Back buttons now terminate active conversations instead of leaving hidden states behind.
- Enabled safe re-entry for every conversation flow.
- Added automatic recovery for old callback buttons by reopening the nearest live menu.
- Added regression tests for re-entry, back navigation and stale-button recovery.

## 3.3.0
- Rebuilt discount management around five fixed tiers: 10%, 20%, 30%, 40% and 50%.
- Added one-time initial stock generation with five secure codes per tier and admin-confirmed five-code refills.
- Added discount assignment by numeric Telegram ID or registered username.
- Reward-shop discount prizes now allocate and deliver a matching code automatically, with safe fallback generation when a tier is empty.
- Prevented unassigned stock codes from being redeemed and added stock/issuance history plus low-stock admin warnings.
- Added regression tests for stock initialization, restart behavior, refill, assignment, username resolution and reward fallback.

## 3.2.9
- Added a complete in-bot support ticket system; users open and reply to tickets and admins answer, close or reopen them from the admin panel.
- Added admin management for frequently asked questions, including adding and deleting FAQ entries with stable IDs.
- Added configurable contest rewards for price, chart and candle contests; each active contest stores a snapshot of its reward settings.
- Migrated legacy FAQ and ticket records into schema version 6 without data loss.
- Made SUPPORT_USERNAME optional because support is now handled inside the bot.
- Added regression tests for tickets, FAQ administration, migration and custom contest scoring.

## 3.2.8
- Moved signal image creation to a bounded dedicated ThreadPool so Telegram's event loop stays responsive during Pillow rendering.
- Added IMAGE_RENDER_CONCURRENCY configuration with a safe range of 1-4 workers.
- Corrected README installation commands to match the exact final ZIP and directory names.
- Removed pytest, Ruff, Python bytecode caches and the unused pre-filled signal template from the production package.
- Added a regression test proving image creation runs outside the main thread.

## 3.2.7
- Rebuilt signal image generation from scratch using a procedural cinematic tornado theme instead of a pre-filled template.
- Fixed SELL chart direction, dynamic footer/layout height, target overflow, and placeholder/template bleed-through.
- Cleared Ruff issues and refreshed BUY/SELL preview assets.

## 3.2.6
- Integrated the approved cinematic tornado trading-signal artwork as the default signal template.
- Signal images now fill the approved storm design with dynamic side, symbol, entry, stop loss, take profits, risk and handle values.
- Updated BUY and SELL preview images to match the new default template.

## 3.2.5
- Rebuilt the signal-image theme from scratch with a stronger tornado/chaos visual identity.
- Added multiple purple-blue storm vortex elements behind the content.
- Reworked the full layout for symbol, entry, stop loss, risk and stacked TP rows.
- Refreshed BUY and SELL preview assets.

## 3.2.4
- Reworked the signal image background into a visible purple-blue tornado / chaos scene behind the content.
- Increased storm energy in the backdrop while preserving readability of text and pricing cards.
- Refreshed BUY and SELL preview assets.

## 3.2.3
- Replaced the weather-like signal background with a cleaner premium trading-style theme.
- Removed storm-style motifs from the background and switched to a modern abstract market look.
- Updated BUY and SELL preview assets.

## 3.2.2
- Full signal-image theme redesign with a storm-inspired visual system.
- Added wind and storm motifs as part of the core design language, not just small icons.
- Refreshed BUY and SELL preview assets.


## 3.2.1
- Updated signal image design to include wind and storm symbols in the generated artwork.
- Refreshed preview images for BUY and SELL signal cards.

# Changelog

## 3.2.0 — 2026-06-23

- توقف امن Startup در دیتابیس خراب یا ساختار ناسازگار؛ بدون Reset خودکار
- Sanitization کامل خطاهای Preflight و جلوگیری از افشای Token
- اصلاح دکمه بازگشت Conversationهای ماشین‌حساب، سیگنال و تنظیمات VIP
- تأیید تراکنشی VIP پس از ساخت موفق لینک ورود
- قفل هم‌زمانی تأیید سفارش و بازیابی Claimهای نیمه‌تمام
- ثبت و لغو لینک دعوت موقت عملیات Crashشده
- Retry و Backoff اعلان سفارش به ادمین و نتیجه به کاربر
- صفحه‌بندی سفارش‌های معلق و نمایش مجدد تصویر فیش
- تمدید تراکنشی VIP با Unban و لینک تازه
- حفظ تمدید هم‌زمان در Finalize سفارش
- اعتبارسنجی سخت‌گیرانه ساختار دیتابیس و سفارش‌ها
- ترتیب یکتا و سخت‌گیرانه TPها برای BUY/SELL
- پشتیبانی کامل نماد ۲۴کاراکتری بدون Ellipsis در تصویر
- محدودیت ورودی‌های افراطی ماشین‌حساب و Risk
- Retry امن اعلان پایان مسابقات و Prune تاریخچه
- Heartbeat واقعی برای Docker Healthcheck
- سخت‌سازی Systemd و Read-only شدن سورس و Secret برای User سرویس
- حذف Username ثابت از WebApp
- افزایش تست‌ها به ۶۴ سناریو

## 3.1.0 — 2026-06-23

- رفع خطای اعشاری ماشین‌حساب با Decimal
- Retry پایدار و مرحله‌ای حذف VIP منقضی
- ساخت لینک ورود تازه و Unban هنگام تمدید دستی
- مهاجرت داده‌های نسخه‌های قدیمی
- بازطراحی تصویر سیگنال و محدودیت قالب قیمت
- مسابقات زمان‌بندی‌شده و مأموریت دستی
- Docker Named Volume، Systemd و بکاپ Timer
- افزایش تست‌ها به ۴۳ سناریو

## 3.0.1 — 2026-06-23

- بازطراحی تصویر سیگنال براساس نماد واقعی و BUY/SELL
- افزودن نماد دستی بروکر
- اعتبارسنجی جهت Entry، TP و SL

## 3.0.0 — 2026-06-23

- بازسازی جریان اجرا و استقرار
- یکپارچه‌سازی هسته VIP، مسابقات، جوایز و Referral
- افزودن Docker، Systemd، WebApp، تست و Preflight
