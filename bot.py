```python
# -*- coding: utf-8 -*-
"""
╔══════════════════════════════════════════════════════════════════╗
║  ربات پایش ظرفیت آزمون NAATI CCL (فارسی)  |  تک‌فایل ماژولار        ║
╚══════════════════════════════════════════════════════════════════╝

فهرست بخش‌ها (برای پیدا کردن سریع کد: Ctrl+F و جستجوی "[SECTION n]")

 [SECTION 1]  ایمپورت‌ها
 [SECTION 2]  تنظیمات و متغیرهای محیطی
 [SECTION 3]  آبجکت‌های اصلی (bot, dp)
 [SECTION 4]  وب‌سرور Flask (فقط health check)
 [SECTION 5]  ابزار تاریخ: سیدنی ← تهران و تاریخ شمسی
 [SECTION 6]  دیتابیس (کاربران، پایش‌ها، شمارش خطا)
 [SECTION 7]  اسکرپر NAATI (Playwright) با گزارش مرحله‌ای
 [SECTION 8]  متن‌ها و کیبوردها
 [SECTION 9]  هندلرهای کاربر
 [SECTION 10] پنل ادمین (دسترسی فقط با ADMIN_IDS، آمار، فایل کاربران، پیام همگانی، پاکسازی)
 [SECTION 11] موتور پایش دوره‌ای
 [SECTION 12] هندلر خطای عمومی
 [SECTION 13] نقطه شروع برنامه
"""

# ══════════════════════════════════════════════════════════════════
# [SECTION 1] ایمپورت‌ها
# ══════════════════════════════════════════════════════════════════
import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import jdatetime
from flask import Flask
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logging.getLogger("werkzeug").setLevel(logging.ERROR)

# ══════════════════════════════════════════════════════════════════
# [SECTION 2] تنظیمات و متغیرهای محیطی
#   همه‌ی موارد محرمانه فقط از Environment Variable خوانده می‌شوند.
# ══════════════════════════════════════════════════════════════════
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
# آیدی عددی ادمین‌ها (با ویرگول جدا شود). مثال: 123456789,987654321
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ADMIN_IDS", "")) if x.isdigit()}
DB_PATH = os.environ.get("DB_PATH", "monitors.db")
PORT = int(os.environ.get("PORT", "10000"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))

NAATI_URL = "https://www.naati.com.au/test-date/"
TEST_LABEL = "Credentialed Community Language Test"
LANGUAGE_LABEL = "Persian"
SCRAPE_TIMEOUT_MS = 60_000

MAX_WATCHED_DATES = 4
MAX_LIST_ITEMS = 30
ERROR_LIMIT = 7
ERROR_WINDOW = 3600
SESSION_TTL = 900

CHANNEL_USERNAME = "@free_naati"
CHANNEL_LINK = "https://t.me/free_naati"

if not BOT_TOKEN:
    raise RuntimeError("Environment variable BOT_TOKEN is not set")
if not ADMIN_IDS:
    raise RuntimeError("Environment variable ADMIN_IDS is not set")

# ══════════════════════════════════════════════════════════════════
# [SECTION 3] آبجکت‌های اصلی
# ══════════════════════════════════════════════════════════════════
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

background_tasks = set()
sessions = {}                    # chat_id -> {"ts", "items", "mode", "selected"}
scrape_lock = asyncio.Lock()     # فقط یک صفحه‌ی NAATI در هر لحظه


def esc(value):
    return html.escape(str(value))


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


class AdminStates(StatesGroup):
    waiting_broadcast = State()


# ══════════════════════════════════════════════════════════════════
# [SECTION 4] وب‌سرور Flask (health check برای هاستینگ)
# ══════════════════════════════════════════════════════════════════
flask_app = Flask(__name__)


@flask_app.route("/")
def health_check():
    return "NAATI Monitor Bot is running", 200


def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False)


# ══════════════════════════════════════════════════════════════════
# [SECTION 5] ابزار تاریخ: سیدنی ← تهران و تاریخ شمسی
# ══════════════════════════════════════════════════════════════════
PERSIAN_WEEKDAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه", "شنبه", "یکشنبه"]
PERSIAN_MONTHS = [
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
]
SYDNEY_DATE_FORMATS = ("%d-%m-%Y %I:%M %p", "%d-%m-%Y %I:%M%p", "%d-%m-%Y %H:%M")


def parse_sydney(raw):
    clean = re.sub(r"\s+", " ", raw.strip()).upper()
    for fmt in SYDNEY_DATE_FORMATS:
        try:
            return datetime.strptime(clean, fmt).replace(tzinfo=ZoneInfo("Australia/Sydney"))
        except ValueError:
            continue
    return None


def to_tehran_label(raw):
    dt = parse_sydney(raw)
    if not dt:
        return "ساعت تهران نامشخص"
    local = dt.astimezone(ZoneInfo("Asia/Tehran"))
    jd = jdatetime.date.fromgregorian(date=local.date())
    weekday = PERSIAN_WEEKDAYS[local.weekday()]
    return f"{weekday} {jd.day} {PERSIAN_MONTHS[jd.month - 1]} {jd.year} - ساعت {local:%H:%M} (تهران)"


# ══════════════════════════════════════════════════════════════════
# [SECTION 6] دیتابیس
#   جدول‌ها: users, monitors
# ══════════════════════════════════════════════════════════════════
def db():
    return closing(sqlite3.connect(DB_PATH, timeout=30))


def init_db():
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                full_name  TEXT,
                joined_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS monitors (
                chat_id         INTEGER PRIMARY KEY,
                mode            TEXT NOT NULL,
                dates_json      TEXT NOT NULL,
                known_json      TEXT NOT NULL,
                error_count     INTEGER DEFAULT 0,
                first_error_at  REAL DEFAULT 0
            )
        """)
        conn.commit()


# ---------- کاربران ----------
def register_user(user):
    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
            (user.id, user.username or "", user.full_name or ""),
        )
        conn.commit()


def count_users():
    with db() as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def list_users(limit=None):
    sql = "SELECT user_id, username, full_name, joined_at FROM users ORDER BY joined_at DESC"
    with db() as conn:
        if limit:
            return conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
        return conn.execute(sql).fetchall()


def all_user_ids():
    with db() as conn:
        return [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]


def is_admin(user_id):
    return user_id in ADMIN_IDS


# ---------- پایش‌ها ----------
def _row_to_monitor(chat_id, row):
    return {"chat_id": chat_id, "mode": row[0], "dates": json.loads(row[1]), "known": json.loads(row[2])}


def get_monitor(chat_id):
    with db() as conn:
        row = conn.execute(
            "SELECT mode, dates_json, known_json FROM monitors WHERE chat_id = ?", (chat_id,)
        ).fetchone()
    return _row_to_monitor(chat_id, row) if row else None


def list_monitors():
    with db() as conn:
        rows = conn.execute("SELECT chat_id, mode, dates_json, known_json FROM monitors").fetchall()
    return [_row_to_monitor(r[0], r[1:]) for r in rows]


def save_monitor(chat_id, mode, dates, known):
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO monitors (chat_id, mode, dates_json, known_json, error_count, first_error_at) "
            "VALUES (?, ?, ?, ?, 0, 0)",
            (chat_id, mode, json.dumps(dates, ensure_ascii=False), json.dumps(known, ensure_ascii=False)),
        )
        conn.commit()


def update_monitor(chat_id, dates, known):
    with db() as conn:
        conn.execute(
            "UPDATE monitors SET dates_json = ?, known_json = ? WHERE chat_id = ?",
            (json.dumps(dates, ensure_ascii=False), json.dumps(known, ensure_ascii=False), chat_id),
        )
        conn.commit()


def delete_monitor(chat_id):
    with db() as conn:
        conn.execute("DELETE FROM monitors WHERE chat_id = ?", (chat_id,))
        conn.commit()


def clear_all_monitors():
    with db() as conn:
        conn.execute("DELETE FROM monitors")
        conn.commit()


def monitor_rows():
    with db() as conn:
        return conn.execute("SELECT chat_id, mode, dates_json FROM monitors").fetchall()


def reset_errors(chat_id):
    with db() as conn:
        conn.execute("UPDATE monitors SET error_count = 0, first_error_at = 0 WHERE chat_id = ?", (chat_id,))
        conn.commit()


def register_error(chat_id):
    """اگر ERROR_LIMIT خطا در ERROR_WINDOW رخ دهد، پایش حذف و True برمی‌گرداند."""
    now = time.time()
    with db() as conn:
        row = conn.execute("SELECT error_count, first_error_at FROM monitors WHERE chat_id = ?", (chat_id,)).fetchone()
        if not row:
            return False
        count, first = row
        if not first or now - first > ERROR_WINDOW:
            count, first = 0, now
        count += 1
        if count >= ERROR_LIMIT:
            conn.execute("DELETE FROM monitors WHERE chat_id = ?", (chat_id,))
            cancelled = True
        else:
            conn.execute(
                "UPDATE monitors SET error_count = ?, first_error_at = ? WHERE chat_id = ?",
                (count, first, chat_id),
            )
            cancelled = False
        conn.commit()
    return cancelled


# ══════════════════════════════════════════════════════════════════
# [SECTION 7] اسکرپر NAATI (Playwright) با گزارش مرحله‌ای
# ══════════════════════════════════════════════════════════════════
class ScrapeError(Exception):
    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind = kind
        self.detail = str(detail)[:200]


SCRAPE_ERROR_HINTS = {
    "timeout": "سایت NAATI در زمان مقرر پاسخ نداد.",
    "network": "ارتباط با مرورگر یا سایت NAATI برقرار نشد.",
    "structure": "ساختار صفحه‌ی NAATI تغییر کرده یا جدول تاریخ‌ها خالی است.",
    "unknown": "خطای نامشخص در دریافت اطلاعات.",
}


class BrowserManager:
    def __init__(self):
        self._pw = None
        self._browser = None

    async def get(self):
        if self._browser and self._browser.is_connected():
            return self._browser
        if self._pw is None:
            self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        return self._browser

    async def close(self):
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()


browser_mgr = BrowserManager()


async def fetch_naati_dates(progress=None):
    """
    progress یک تابع async است: await progress(index, status)
    status یکی از "in_progress" یا "success" است.
    """
    async def step(i, status):
        if progress:
            await progress(i, status)

    async with scrape_lock:
        await step(0, "in_progress")
        try:
            browser = await browser_mgr.get()
            context = await browser.new_context()
        except Exception as err:
            raise ScrapeError("network", err) from err

        try:
            page = await context.new_page()
            await page.goto(NAATI_URL, wait_until="domcontentloaded", timeout=SCRAPE_TIMEOUT_MS)
            await page.wait_for_load_state("networkidle", timeout=SCRAPE_TIMEOUT_MS)
            await step(0, "success")

            await step(1, "in_progress")
            selects = page.locator("select")
            await selects.nth(0).wait_for(timeout=15_000)
            await selects.nth(0).select_option(label=TEST_LABEL)
            await page.wait_for_timeout(1000)
            await selects.nth(1).select_option(label=LANGUAGE_LABEL)
            await page.wait_for_timeout(1500)
            await step(1, "success")

            await step(2, "in_progress")
            await page.wait_for_selector("table tbody tr", timeout=15_000)
            rows = await page.query_selector_all("table tbody tr")
            items = []
            for row in rows:
                cells = await row.query_selector_all("td")
                if len(cells) < 5:
                    continue
                texts = [(await cell.inner_text()).strip() for cell in cells[:5]]
                items.append({
                    "location": texts[2],
                    "date": re.sub(r"\s+", " ", texts[3]),
                    "seats": texts[4],
                })
            if not items:
                raise ScrapeError("structure", "جدول تاریخ‌ها خالی بود")
            await step(2, "success")
            return items
        except ScrapeError:
            raise
        except PlaywrightTimeout as err:
            raise ScrapeError("timeout", err) from err
        except PlaywrightError as err:
            raise ScrapeError("network", err) from err
        except Exception as err:
            raise ScrapeError("unknown", err) from err
        finally:
            await context.close()


def scrape_error_text(err):
    return (
        "❌ <b>خطا در دریافت اطلاعات از NAATI</b>\n\n"
        f"{SCRAPE_ERROR_HINTS.get(err.kind, SCRAPE_ERROR_HINTS['unknown'])}\n"
        f"<i>جزئیات: {esc(err.detail)}</i>"
    )


# ══════════════════════════════════════════════════════════════════
# [SECTION 8] متن‌ها و کیبوردها
# ══════════════════════════════════════════════════════════════════
MAIN_TEXT = (
    "🤖 <b>دستیار هوشمند پایش آزمون NAATI CCL</b>\n\n"
    "<b>امکانات ربات:</b>\n"
    "• دریافت زنده‌ی تاریخ‌های فعال آزمون فارسی\n"
    "• پایش یک تاریخ خاص (حالت تکی)\n"
    "• پایش همزمان تا ۴ تاریخ (حالت چندتایی)\n"
    "• اعلام فوری تغییر ظرفیت و باز شدن تاریخ‌های جدید\n\n"
    "برای شروع، روی دکمه‌ی زیر بزنید:"
)

CHANNEL_PROMO = (
    "📢 <b>کانال Free Naati</b>\n"
    "در این کانال تمامی مطالب رایگان و به‌صورت جامع قرار داده شده است، "
    "تا داوطلبان کاملاً از هیچ‌گونه مطلب دیگری بی‌نیاز شوند.\n"
    f"👈 {CHANNEL_USERNAME}"
)

SCRAPE_STEPS = [
    "شروع فرآیند بررسی",
    "برقراری اتصال پایدار",
    "تحلیل داده‌های موجود",
]


async def build_main_menu(chat_id):
    has_monitor = (await asyncio.to_thread(get_monitor, chat_id)) is not None
    rows = []
    if has_monitor:
        rows.append([btn("📊 وضعیت پایش فعال", "status")])
        rows.append([btn("⛔ لغو پایش", "stop")])
    rows.append([btn("🔍 دریافت تاریخ‌ها از NAATI", "list")])
    return kb(rows)


def back_kb():
    return kb([[btn("🏠 منوی اصلی", "home")]])


def retry_kb():
    return kb([
        [btn("🔄 تلاش مجدد", "list")],
        [btn("🏠 منوی اصلی", "home")],
    ])


def list_kb():
    return kb([
        [btn("🎯 انتخاب تکی", "mode:single")],
        [btn(f"📌 انتخاب چندتایی (حداکثر {MAX_WATCHED_DATES})", "mode:multi")],
        [InlineKeyboardButton(text="📢 عضویت در کانال Free Naati", url=CHANNEL_LINK)],
        [btn("🏠 منوی اصلی", "home")],
    ])


def list_text(items):
    lines = ["🗓️ <b>تاریخ‌های فعال آزمون CCL فارسی:</b>\n"]
    for i, it in enumerate(items[:MAX_LIST_ITEMS], 1):
        lines.append(f"{i}. 📍 {esc(it['location'])} | 📅 {esc(it['date'])} | 💺 {esc(it['seats'])}")
    if len(items) > MAX_LIST_ITEMS:
        lines.append(f"\n… و {len(items) - MAX_LIST_ITEMS} تاریخ دیگر")
    lines.append("\n👇 <b>نحوه‌ی پایش را انتخاب کنید:</b>")
    lines.append("\n" + CHANNEL_PROMO)
    return "\n".join(lines)


def picker_text(mode):
    if mode == "single":
        return "🎯 <b>یک تاریخ را برای پایش انتخاب کنید:</b>"
    return (
        f"📌 <b>حداکثر {MAX_WATCHED_DATES} تاریخ را انتخاب کنید</b>\n"
        "با هر بار زدن، تاریخ تیک می‌خورد یا برداشته می‌شود. در آخر دکمه‌ی «ثبت پایش» را بزنید."
    )


def picker_kb(session):
    rows = []
    selected = session["selected"]
    for i, it in enumerate(session["items"][:MAX_LIST_ITEMS]):
        label = f"{i + 1}. {it['date']} | 💺 {it['seats']}"
        if session["mode"] == "single":
            rows.append([btn(label, f"pick:{i}")])
        else:
            mark = "✅ " if i in selected else "▫️ "
            rows.append([btn(mark + label, f"tog:{i}")])
    if session["mode"] == "multi":
        n = len(selected)
        rows.append([btn(f"💾 ثبت پایش ({n} تاریخ)", "save")] if n else [btn("💾 ابتدا یک تاریخ انتخاب کنید", "noop")])
    rows.append([btn("🏠 منوی اصلی", "home")])
    return kb(rows)


def format_status(monitor):
    if not monitor:
        return "ℹ️ شما در حال حاضر هیچ پایش فعالی ندارید."
    title = "🎯 <b>پایش تکی فعال است</b>" if monitor["mode"] == "single" else "📌 <b>پایش چندتایی فعال است</b>"
    blocks = [
        f"📅 <b>{esc(d)}</b>\n⏰ {esc(to_tehran_label(d))}\n💺 آخرین ظرفیت: {esc(seats)}"
        for d, seats in monitor["dates"].items()
    ]
    return f"{title}\n\n" + "\n\n".join(blocks) + "\n\n🔔 هشدار در صورت تغییر ظرفیت یا باز شدن تاریخ جدید."


def admin_panel_kb():
    return kb([
        [btn("📊 آمار و لیست کاربران", "adm:stats")],
        [btn("👥 لیست کاربران (فایل)", "adm:users_file")],
        [btn("📢 ارسال نوتیفیکیشن همگانی", "adm:broadcast")],
        [btn("🗑 پاکسازی همه‌ی پایش‌ها", "adm:clear")],
        [btn("🚪 خروج از پنل", "adm:exit")],
    ])


def admin_back_kb():
    return kb([[btn("🔙 بازگشت به پنل", "adm:panel")]])


def get_session(chat_id):
    session = sessions.get(chat_id)
    if not session or time.time() - session["ts"] > SESSION_TTL:
        sessions.pop(chat_id, None)
        return None
    return session


async def show(message: Message, text, markup=None):
    """ویرایش پیام فعلی؛ اگر نشد، پیام جدید ارسال می‌شود."""
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as err:
        if "not modified" not in str(err).lower():
            await message.answer(text, reply_markup=markup)


# ══════════════════════════════════════════════════════════════════
# [SECTION 9] هندلرهای کاربر
# ══════════════════════════════════════════════════════════════════
@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await asyncio.to_thread(register_user, message.from_user)
    sessions.pop(message.chat.id, None)
    await message.answer(MAIN_TEXT, reply_markup=await build_main_menu(message.chat.id))


@dp.callback_query(F.data == "home")
async def cb_home(cq: CallbackQuery):
    await cq.answer()
    sessions.pop(cq.message.chat.id, None)
    await show(cq.message, MAIN_TEXT, await build_main_menu(cq.message.chat.id))


@dp.callback_query(F.data == "noop")
async def cb_noop(cq: CallbackQuery):
    await cq.answer("ابتدا حداقل یک تاریخ انتخاب کنید.", show_alert=True)


@dp.callback_query(F.data == "status")
async def cb_status(cq: CallbackQuery):
    await cq.answer()
    monitor = await asyncio.to_thread(get_monitor, cq.message.chat.id)
    await show(cq.message, format_status(monitor), back_kb())


@dp.callback_query(F.data == "stop")
async def cb_stop(cq: CallbackQuery):
    await cq.answer()
    chat_id = cq.message.chat.id
    await asyncio.to_thread(delete_monitor, chat_id)
    sessions.pop(chat_id, None)
    await show(
        cq.message,
        "✅ <b>پایش شما با موفقیت متوقف شد.</b>\n\n" + MAIN_TEXT,
        await build_main_menu(chat_id),
    )


def progress_text(state):
    lines = []
    for i, label in enumerate(SCRAPE_STEPS):
        icon = {"done": "✅", "run": "⏳", "fail": "❌", "wait": "▫️"}[state[i]]
        lines.append(f"{icon} {label}")
    return (
        "⚙️ <b>وضعیت پردازش:</b>\n"
        "<i>(این عملیات ممکن است حدود ۱ دقیقه زمان ببرد، لطفاً منتظر بمانید...)</i>\n\n"
        + "\n".join(lines)
    )


@dp.callback_query(F.data == "list")
async def cb_list(cq: CallbackQuery):
    await cq.answer()
    chat_id = cq.message.chat.id
    state = {i: "wait" for i in range(len(SCRAPE_STEPS))}
    wait_msg = await cq.message.answer(progress_text(state))

    async def progress(i, status):
        state[i] = "run" if status == "in_progress" else "done"
        try:
            await wait_msg.edit_text(progress_text(state))
        except TelegramBadRequest:
            pass

    try:
        items = await fetch_naati_dates(progress)
    except ScrapeError as err:
        logging.warning(f"manual fetch failed: {err.kind} - {err.detail}")
        for i in state:
            if state[i] == "run":
                state[i] = "fail"
        try:
            await wait_msg.edit_text(progress_text(state) + "\n\n" + scrape_error_text(err), reply_markup=retry_kb())
        except TelegramBadRequest:
            await wait_msg.answer(scrape_error_text(err), reply_markup=retry_kb())
        return

    for i in state:
        state[i] = "done"
    sessions[chat_id] = {"ts": time.time(), "items": items, "mode": None, "selected": []}
    await show(wait_msg, list_text(items), list_kb())


@dp.callback_query(F.data.startswith("mode:"))
async def cb_mode(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session:
        await cq.answer("لیست منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
        await show(cq.message, "⚠️ اطلاعات این لیست منقضی شده است.", retry_kb())
        return
    session["mode"] = cq.data.split(":", 1)[1]
    session["selected"] = []
    await cq.answer()
    await show(cq.message, picker_text(session["mode"]), picker_kb(session))


@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick_single(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session:
        await cq.answer("لیست منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
        return
    try:
        chosen = session["items"][int(cq.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        await cq.answer("انتخاب نامعتبر است.", show_alert=True)
        return
    await cq.answer()
    await activate_monitor(cq, session, "single", [chosen])


@dp.callback_query(F.data.startswith("tog:"))
async def cb_toggle_multi(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session:
        await cq.answer("لیست منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
        return
    try:
        idx = int(cq.data.split(":", 1)[1])
    except ValueError:
        await cq.answer()
        return

    selected = session["selected"]
    if idx in selected:
        selected.remove(idx)
        await cq.answer("حذف شد")
    elif len(selected) >= MAX_WATCHED_DATES:
        await cq.answer(f"حداکثر {MAX_WATCHED_DATES} تاریخ می‌توانید انتخاب کنید.", show_alert=True)
        return
    else:
        selected.append(idx)
        await cq.answer("اضافه شد")
    await show(cq.message, picker_text("multi"), picker_kb(session))


@dp.callback_query(F.data == "save")
async def cb_save_multi(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session or not session["selected"]:
        await cq.answer("لیست منقضی شده یا تاریخی انتخاب نشده.", show_alert=True)
        return
    chosen = [session["items"][i] for i in session["selected"]]
    await cq.answer()
    await activate_monitor(cq, session, "multi", chosen)


async def activate_monitor(cq: CallbackQuery, session, mode, chosen):
    chat_id = cq.message.chat.id
    dates = {it["date"]: it["seats"] for it in chosen}
    known = [it["date"] for it in session["items"]]
    await asyncio.to_thread(save_monitor, chat_id, mode, dates, known)
    sessions.pop(chat_id, None)

    blocks = [
        f"📅 <b>{esc(d)}</b>\n⏰ {esc(to_tehran_label(d))}\n💺 ظرفیت فعلی: {esc(seats)}"
        for d, seats in dates.items()
    ]
    text = (
        "✅ <b>پایش با موفقیت فعال شد!</b>\n\n"
        + "\n\n".join(blocks)
        + "\n\n🔔 هر تغییر ظرفیت یا باز شدن تاریخ جدید، بلافاصله برایتان ارسال می‌شود."
    )
    await show(cq.message, text, back_kb())


# ══════════════════════════════════════════════════════════════════
# [SECTION 10] پنل ادمین
#   دسترسی فقط برای آیدی‌های موجود در ADMIN_IDS (بدون رمز)
# ══════════════════════════════════════════════════════════════════
@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id):
        await message.answer("⛔ شما دسترسی ادمین ندارید.")
        return
    await message.answer("🛠 <b>پنل ادمین</b>", reply_markup=admin_panel_kb())


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("لغو شد.", reply_markup=await build_main_menu(message.chat.id))


async def _admin_guard(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ دسترسی ندارید.", show_alert=True)
        return False
    return True


@dp.callback_query(F.data == "adm:panel")
async def adm_panel(cq: CallbackQuery, state: FSMContext):
    if not await _admin_guard(cq):
        return
    await state.clear()
    await cq.answer()
    await show(cq.message, "🛠 <b>پنل ادمین</b>", admin_panel_kb())


@dp.callback_query(F.data == "adm:exit")
async def adm_exit(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    await cq.answer()
    await show(cq.message, MAIN_TEXT, await build_main_menu(cq.message.chat.id))


@dp.callback_query(F.data == "adm:stats")
async def adm_stats(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await cq.answer()
    users_total = await asyncio.to_thread(count_users)
    recent = await asyncio.to_thread(list_users, 20)
    monitors = await asyncio.to_thread(monitor_rows)

    lines = [
        "📊 <b>آمار ربات</b>",
        f"👥 کل کاربرانی که /start زده‌اند: <b>{users_total}</b>",
        f"🔔 پایش‌های فعال: <b>{len(monitors)}</b>",
        "\n<b>۲۰ کاربر آخر:</b>",
    ]
    for uid, username, full_name, joined in recent:
        name = f"@{username}" if username else (full_name or "بدون نام")
        lines.append(f"• {esc(name)} | <code>{uid}</code> | {esc(str(joined)[:16])}")
    if users_total > len(recent):
        lines.append("\n<i>برای لیست کامل روی «لیست کاربران (فایل)» بزنید.</i>")
    await show(cq.message, "\n".join(lines), admin_back_kb())


@dp.callback_query(F.data == "adm:users_file")
async def adm_users_file(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await cq.answer("در حال ساخت فایل...")
    rows = await asyncio.to_thread(list_users)
    if not rows:
        await cq.message.answer("هنوز کاربری ثبت نشده است.", reply_markup=admin_back_kb())
        return
    lines = [f"{i}. {uid} | @{username or '-'} | {full_name or '-'} | {joined}"
             for i, (uid, username, full_name, joined) in enumerate(rows, 1)]
    content = f"لیست کاربرانی که ربات را استارت زده‌اند (کل: {len(rows)})\n\n" + "\n".join(lines)
    doc = BufferedInputFile(content.encode("utf-8"), filename="users.txt")
    await cq.message.answer_document(doc, caption=f"👥 کل کاربران: {len(rows)}", reply_markup=admin_back_kb())


@dp.callback_query(F.data == "adm:clear")
async def adm_clear_ask(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await cq.answer()
    await show(
        cq.message,
        "⚠️ همه‌ی پایش‌های فعال کاربران حذف می‌شوند. مطمئن هستید؟",
        kb([
            [btn("✅ بله، پاک شود", "adm:clear_yes")],
            [btn("🔙 انصراف", "adm:panel")],
        ]),
    )


@dp.callback_query(F.data == "adm:clear_yes")
async def adm_clear_yes(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await asyncio.to_thread(clear_all_monitors)
    await cq.answer("پاک شد")
    await show(cq.message, "✅ همه‌ی پایش‌ها پاک شدند.", admin_back_kb())


@dp.callback_query(F.data == "adm:broadcast")
async def adm_broadcast_ask(cq: CallbackQuery, state: FSMContext):
    if not await _admin_guard(cq):
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await cq.answer()
    await show(
        cq.message,
        "📢 متن نوتیفیکیشن همگانی را بفرستید.\n<i>برای لغو: /cancel</i>",
        admin_back_kb(),
    )


@dp.message(AdminStates.waiting_broadcast, F.text)
async def adm_broadcast_send(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        await message.answer("⛔ دسترسی ندارید.")
        return
    text = message.text
    await state.clear()
    status = await message.answer("⏳ در حال ارسال به همه‌ی کاربران...")

    ok, failed = 0, 0
    for uid in await asyncio.to_thread(all_user_ids):
        try:
            await bot.send_message(uid, f"🔔 <b>اطلاعیه</b>\n\n{esc(text)}")
            ok += 1
        except TelegramForbiddenError:
            failed += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)   # رعایت محدودیت سرعت تلگرام

    await status.edit_text(
        f"✅ ارسال انجام شد.\n📬 موفق: {ok}\n❌ ناموفق (بلاک یا خطا): {failed}",
        reply_markup=admin_back_kb(),
    )


# ══════════════════════════════════════════════════════════════════
# [SECTION 11] موتور پایش دوره‌ای
#   هر CHECK_INTERVAL ثانیه: سایت یک‌بار خوانده می‌شود و برای همه‌ی پایش‌ها مقایسه می‌شود.
# ══════════════════════════════════════════════════════════════════
def build_alert_text(changes, new_items):
    parts = ["🔔 <b>تغییر در پایش شما</b>"]
    for d, old, new in changes:
        parts.append(
            f"📅 <b>{esc(d)}</b>\n⏰ {esc(to_tehran_label(d))}\n"
            f"💺 {esc(old)} ⬅️ <b>{esc(new)}</b>"
        )
    if new_items:
        parts.append("🆕 <b>تاریخ‌های جدید در سایت:</b>")
        for it in new_items[:10]:
            parts.append(f"• {esc(it['date'])} | 💺 {esc(it['seats'])}\n  ⏰ {esc(to_tehran_label(it['date']))}")
    return "\n\n".join(parts)


async def process_monitor(monitor, current):
    chat_id = monitor["chat_id"]
    dates = dict(monitor["dates"])
    changes = []
    for d, old_seats in dates.items():
        if d in current and current[d]["seats"] != old_seats:
            changes.append((d, old_seats, current[d]["seats"]))
            dates[d] = current[d]["seats"]

    known = set(monitor["known"])
    new_items = [it for d, it in current.items() if d not in known]
    if not changes and not new_items:
        return

    try:
        await bot.send_message(chat_id, build_alert_text(changes, new_items))
    except TelegramForbiddenError:
        logging.info(f"user {chat_id} blocked the bot; monitor removed")
        await asyncio.to_thread(delete_monitor, chat_id)
        return
    except Exception as err:
        logging.error(f"send alert to {chat_id} failed: {err}")
        return

    await asyncio.to_thread(update_monitor, chat_id, dates, list(current.keys()))


async def run_monitor_cycle():
    monitors = await asyncio.to_thread(list_monitors)
    if not monitors:
        return

    try:
        items = await fetch_naati_dates()
    except ScrapeError as err:
        logging.warning(f"monitor cycle failed: {err.kind} - {err.detail}")
        for m in monitors:
            cancelled = await asyncio.to_thread(register_error, m["chat_id"])
            if cancelled:
                try:
                    await bot.send_message(
                        m["chat_id"],
                        f"⚠️ <b>پایش شما لغو شد.</b>\n\nبه دلیل {ERROR_LIMIT} خطای متوالی در ارتباط با سایت NAATI "
                        "در یک ساعت گذشته، پایش متوقف شد.\nبرای فعال‌سازی دوباره از منوی اصلی اقدام کنید.",
                        reply_markup=back_kb(),
                    )
                except Exception:
                    pass
        return

    current = {it["date"]: it for it in items}
    for m in monitors:
        await asyncio.to_thread(reset_errors, m["chat_id"])
        await process_monitor(m, current)


async def monitor_loop():
    await asyncio.sleep(20)
    while True:
        try:
            await run_monitor_cycle()
        except Exception:
            logging.exception("monitor cycle crashed")
        await asyncio.sleep(CHECK_INTERVAL)


# ══════════════════════════════════════════════════════════════════
# [SECTION 12] هندلر خطای عمومی
# ══════════════════════════════════════════════════════════════════
@dp.error()
async def on_error(event: ErrorEvent):
    logging.exception(f"Unhandled error: {event.exception}")
    return True


# ══════════════════════════════════════════════════════════════════
# [SECTION 13] نقطه شروع برنامه
# ══════════════════════════════════════════════════════════════════
async def main():
    init_db()
    threading.Thread(target=run_flask, daemon=True).start()
    logging.info("Flask health server started.")

    await bot.delete_webhook(drop_pending_updates=True)

    task = asyncio.create_task(monitor_loop())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)

    try:
        await dp.start_polling(bot)
    finally:
        await browser_mgr.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
```# -*- coding: utf-8 -*-
"""
╔══════════════════════════════════════════════════════════════════╗
║  ربات پایش ظرفیت آزمون NAATI CCL (فارسی)  |  تک‌فایل ماژولار        ║
╚══════════════════════════════════════════════════════════════════╝

فهرست بخش‌ها (برای پیدا کردن سریع کد: Ctrl+F و جستجوی "[SECTION n]")

 [SECTION 1]  ایمپورت‌ها
 [SECTION 2]  تنظیمات و متغیرهای محیطی
 [SECTION 3]  آبجکت‌های اصلی (bot, dp, مرورگر مشترک)
 [SECTION 4]  وب‌سرور Flask (فقط health check)
 [SECTION 5]  ابزار تاریخ: سیدنی ← تهران و تاریخ شمسی
 [SECTION 6]  دیتابیس (کاربران، ادمین‌ها، پایش‌ها، شمارش خطا)
 [SECTION 7]  اسکرپر NAATI (Playwright)
 [SECTION 8]  متن‌ها و کیبوردها
 [SECTION 9]  هندلرهای کاربر
 [SECTION 10] پنل ادمین (ورود با رمز، آمار، لیست کاربران، پیام همگانی، پاکسازی)
 [SECTION 11] موتور پایش دوره‌ای
 [SECTION 12] هندلر خطای عمومی
 [SECTION 13] نقطه شروع برنامه
"""

# ══════════════════════════════════════════════════════════════════
# [SECTION 1] ایمپورت‌ها
# ══════════════════════════════════════════════════════════════════
import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import jdatetime
from flask import Flask
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logging.getLogger("werkzeug").setLevel(logging.ERROR)

# ══════════════════════════════════════════════════════════════════
# [SECTION 2] تنظیمات و متغیرهای محیطی
#   همه‌ی موارد محرمانه فقط از Environment Variable خوانده می‌شوند.
# ══════════════════════════════════════════════════════════════════
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
# آیدی عددی ادمین‌ها (با ویرگول جدا شود). مثال: 123456789,987654321
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ADMIN_IDS", "")) if x.isdigit()}
DB_PATH = os.environ.get("DB_PATH", "monitors.db")
PORT = int(os.environ.get("PORT", "10000"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))

NAATI_URL = "https://www.naati.com.au/test-date/"
TEST_LABEL = "Credentialed Community Language Test"
LANGUAGE_LABEL = "Persian"
SCRAPE_TIMEOUT_MS = 45_000

MAX_WATCHED_DATES = 4
MAX_LIST_ITEMS = 30
ERROR_LIMIT = 7
ERROR_WINDOW = 3600
SESSION_TTL = 900
MAX_ADMIN_ATTEMPTS = 3

CHANNEL_USERNAME = "@free_naati"
CHANNEL_LINK = "https://t.me/free_naati"

_missing = [k for k, v in {"BOT_TOKEN": BOT_TOKEN, "ADMIN_PASSWORD": ADMIN_PASSWORD}.items() if not v]
if _missing:
    raise RuntimeError(f"Environment variable(s) not set: {', '.join(_missing)}")

# ══════════════════════════════════════════════════════════════════
# [SECTION 3] آبجکت‌های اصلی
# ══════════════════════════════════════════════════════════════════
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

background_tasks = set()
sessions = {}                    # chat_id -> {"ts", "items", "mode", "selected"}
scrape_lock = asyncio.Lock()     # فقط یک صفحه‌ی NAATI در هر لحظه
ADMIN_SESSIONS = set()           # ادمین‌هایی که در همین اجرا با رمز وارد شده‌اند


def esc(value):
    return html.escape(str(value))


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


class AdminStates(StatesGroup):
    waiting_password = State()
    waiting_broadcast = State()


# ══════════════════════════════════════════════════════════════════
# [SECTION 4] وب‌سرور Flask (health check برای هاستینگ)
# ══════════════════════════════════════════════════════════════════
flask_app = Flask(__name__)


@flask_app.route("/")
def health_check():
    return "NAATI Monitor Bot is running", 200


def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False)


# ══════════════════════════════════════════════════════════════════
# [SECTION 5] ابزار تاریخ: سیدنی ← تهران و تاریخ شمسی
# ══════════════════════════════════════════════════════════════════
PERSIAN_WEEKDAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه", "شنبه", "یکشنبه"]
PERSIAN_MONTHS = [
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
]
SYDNEY_DATE_FORMATS = ("%d-%m-%Y %I:%M %p", "%d-%m-%Y %I:%M%p", "%d-%m-%Y %H:%M")


def parse_sydney(raw):
    clean = re.sub(r"\s+", " ", raw.strip()).upper()
    for fmt in SYDNEY_DATE_FORMATS:
        try:
            return datetime.strptime(clean, fmt).replace(tzinfo=ZoneInfo("Australia/Sydney"))
        except ValueError:
            continue
    return None


def to_tehran_label(raw):
    dt = parse_sydney(raw)
    if not dt:
        return "ساعت تهران نامشخص"
    local = dt.astimezone(ZoneInfo("Asia/Tehran"))
    jd = jdatetime.date.fromgregorian(date=local.date())
    weekday = PERSIAN_WEEKDAYS[local.weekday()]
    return f"{weekday} {jd.day} {PERSIAN_MONTHS[jd.month - 1]} {jd.year} - ساعت {local:%H:%M} (تهران)"


# ══════════════════════════════════════════════════════════════════
# [SECTION 6] دیتابیس
#   جدول‌ها: users, admins, monitors
# ══════════════════════════════════════════════════════════════════
def db():
    return closing(sqlite3.connect(DB_PATH, timeout=30))


def init_db():
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                full_name  TEXT,
                joined_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id         INTEGER PRIMARY KEY,
                failed_attempts INTEGER DEFAULT 0,
                is_blocked      INTEGER DEFAULT 0,
                is_admin        INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS monitors (
                chat_id         INTEGER PRIMARY KEY,
                mode            TEXT NOT NULL,
                dates_json      TEXT NOT NULL,
                known_json      TEXT NOT NULL,
                error_count     INTEGER DEFAULT 0,
                first_error_at  REAL DEFAULT 0
            )
        """)
        conn.commit()


# ---------- کاربران ----------
def register_user(user):
    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
            (user.id, user.username or "", user.full_name or ""),
        )
        conn.commit()


def count_users():
    with db() as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def list_users(limit=None):
    sql = "SELECT user_id, username, full_name, joined_at FROM users ORDER BY joined_at DESC"
    with db() as conn:
        if limit:
            return conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
        return conn.execute(sql).fetchall()


def all_user_ids():
    with db() as conn:
        return [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]


# ---------- ادمین ----------
def is_admin(user_id):
    """
    ادمین بودن: اول آیدی‌های ثابت ADMIN_IDS، بعد ادمین‌های واردشده در همین اجرا،
    و در آخر دیتابیس. این‌طوری با ری‌استارت یا پاک شدن دیتابیس هم دسترسی قطع نمی‌شود.
    """
    if user_id in ADMIN_IDS or user_id in ADMIN_SESSIONS:
        return True
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM admins WHERE user_id = ? AND is_admin = 1 AND is_blocked = 0", (user_id,)
        ).fetchone()
    return bool(row)


def is_blocked_admin(user_id):
    if user_id in ADMIN_IDS:
        return False
    with db() as conn:
        row = conn.execute("SELECT is_blocked FROM admins WHERE user_id = ?", (user_id,)).fetchone()
    return bool(row and row[0])


def check_admin_password(user_id, password):
    """True اگر رمز درست باشد. با MAX_ADMIN_ATTEMPTS بار اشتباه، دسترسی مسدود می‌شود."""
    with db() as conn:
        row = conn.execute("SELECT failed_attempts FROM admins WHERE user_id = ?", (user_id,)).fetchone()
        failed = row[0] if row else 0
        if password == ADMIN_PASSWORD:
            conn.execute(
                "INSERT OR REPLACE INTO admins (user_id, failed_attempts, is_blocked, is_admin) VALUES (?, 0, 0, 1)",
                (user_id,),
            )
            conn.commit()
            ADMIN_SESSIONS.add(user_id)
            return True
        failed += 1
        blocked = 1 if failed >= MAX_ADMIN_ATTEMPTS else 0
        conn.execute(
            "INSERT OR REPLACE INTO admins (user_id, failed_attempts, is_blocked, is_admin) VALUES (?, ?, ?, 0)",
            (user_id, failed, blocked),
        )
        conn.commit()
        return False


def admin_attempts_left(user_id):
    with db() as conn:
        row = conn.execute("SELECT failed_attempts FROM admins WHERE user_id = ?", (user_id,)).fetchone()
    return MAX_ADMIN_ATTEMPTS - (row[0] if row else 0)


# ---------- پایش‌ها ----------
def _row_to_monitor(chat_id, row):
    return {"chat_id": chat_id, "mode": row[0], "dates": json.loads(row[1]), "known": json.loads(row[2])}


def get_monitor(chat_id):
    with db() as conn:
        row = conn.execute(
            "SELECT mode, dates_json, known_json FROM monitors WHERE chat_id = ?", (chat_id,)
        ).fetchone()
    return _row_to_monitor(chat_id, row) if row else None


def list_monitors():
    with db() as conn:
        rows = conn.execute("SELECT chat_id, mode, dates_json, known_json FROM monitors").fetchall()
    return [_row_to_monitor(r[0], r[1:]) for r in rows]


def save_monitor(chat_id, mode, dates, known):
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO monitors (chat_id, mode, dates_json, known_json, error_count, first_error_at) "
            "VALUES (?, ?, ?, ?, 0, 0)",
            (chat_id, mode, json.dumps(dates, ensure_ascii=False), json.dumps(known, ensure_ascii=False)),
        )
        conn.commit()


def update_monitor(chat_id, dates, known):
    with db() as conn:
        conn.execute(
            "UPDATE monitors SET dates_json = ?, known_json = ? WHERE chat_id = ?",
            (json.dumps(dates, ensure_ascii=False), json.dumps(known, ensure_ascii=False), chat_id),
        )
        conn.commit()


def delete_monitor(chat_id):
    with db() as conn:
        conn.execute("DELETE FROM monitors WHERE chat_id = ?", (chat_id,))
        conn.commit()


def clear_all_monitors():
    with db() as conn:
        conn.execute("DELETE FROM monitors")
        conn.commit()


def monitor_rows():
    with db() as conn:
        return conn.execute("SELECT chat_id, mode, dates_json FROM monitors").fetchall()


def reset_errors(chat_id):
    with db() as conn:
        conn.execute("UPDATE monitors SET error_count = 0, first_error_at = 0 WHERE chat_id = ?", (chat_id,))
        conn.commit()


def register_error(chat_id):
    """اگر ERROR_LIMIT خطا در ERROR_WINDOW رخ دهد، پایش حذف و True برمی‌گرداند."""
    now = time.time()
    with db() as conn:
        row = conn.execute("SELECT error_count, first_error_at FROM monitors WHERE chat_id = ?", (chat_id,)).fetchone()
        if not row:
            return False
        count, first = row
        if not first or now - first > ERROR_WINDOW:
            count, first = 0, now
        count += 1
        if count >= ERROR_LIMIT:
            conn.execute("DELETE FROM monitors WHERE chat_id = ?", (chat_id,))
            cancelled = True
        else:
            conn.execute(
                "UPDATE monitors SET error_count = ?, first_error_at = ? WHERE chat_id = ?",
                (count, first, chat_id),
            )
            cancelled = False
        conn.commit()
    return cancelled


# ══════════════════════════════════════════════════════════════════
# [SECTION 7] اسکرپر NAATI (Playwright)
# ══════════════════════════════════════════════════════════════════
class ScrapeError(Exception):
    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind = kind
        self.detail = str(detail)[:200]


SCRAPE_ERROR_HINTS = {
    "timeout": "سایت NAATI در زمان مقرر پاسخ نداد.",
    "network": "ارتباط با مرورگر یا سایت NAATI برقرار نشد.",
    "structure": "ساختار صفحه‌ی NAATI تغییر کرده یا جدول تاریخ‌ها خالی است.",
    "unknown": "خطای نامشخص در دریافت اطلاعات.",
}


class BrowserManager:
    def __init__(self):
        self._pw = None
        self._browser = None

    async def get(self):
        if self._browser and self._browser.is_connected():
            return self._browser
        if self._pw is None:
            self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        return self._browser

    async def close(self):
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()


browser_mgr = BrowserManager()


async def fetch_naati_dates():
    async with scrape_lock:
        browser = await browser_mgr.get()
        context = await browser.new_context()
        try:
            page = await context.new_page()
            await page.goto(NAATI_URL, wait_until="networkidle", timeout=SCRAPE_TIMEOUT_MS)

            selects = page.locator("select")
            await selects.nth(0).wait_for(timeout=15_000)
            await selects.nth(0).select_option(label=TEST_LABEL)
            await page.wait_for_timeout(1000)
            await selects.nth(1).select_option(label=LANGUAGE_LABEL)
            await page.wait_for_timeout(1500)
            await page.wait_for_selector("table tbody tr", timeout=15_000)

            items = []
            for row in await page.query_selector_all("table tbody tr"):
                cells = await row.query_selector_all("td")
                if len(cells) < 5:
                    continue
                texts = [(await cell.inner_text()).strip() for cell in cells[:5]]
                items.append({
                    "location": texts[2],
                    "date": re.sub(r"\s+", " ", texts[3]),
                    "seats": texts[4],
                })

            if not items:
                raise ScrapeError("structure", "جدول تاریخ‌ها خالی بود")
            return items
        except ScrapeError:
            raise
        except PlaywrightTimeout as err:
            raise ScrapeError("timeout", err) from err
        except PlaywrightError as err:
            raise ScrapeError("network", err) from err
        except Exception as err:
            raise ScrapeError("unknown", err) from err
        finally:
            await context.close()


def scrape_error_text(err):
    return (
        "❌ <b>خطا در دریافت اطلاعات از NAATI</b>\n\n"
        f"{SCRAPE_ERROR_HINTS.get(err.kind, SCRAPE_ERROR_HINTS['unknown'])}\n"
        f"<i>جزئیات: {esc(err.detail)}</i>"
    )


# ══════════════════════════════════════════════════════════════════
# [SECTION 8] متن‌ها و کیبوردها
# ══════════════════════════════════════════════════════════════════
MAIN_TEXT = (
    "🤖 <b>دستیار هوشمند پایش آزمون NAATI CCL</b>\n\n"
    "<b>امکانات ربات:</b>\n"
    "• دریافت زنده‌ی تاریخ‌های فعال آزمون فارسی\n"
    "• پایش یک تاریخ خاص (حالت تکی)\n"
    "• پایش همزمان تا ۴ تاریخ (حالت چندتایی)\n"
    "• اعلام فوری تغییر ظرفیت و باز شدن تاریخ‌های جدید\n\n"
    "برای شروع، روی دکمه‌ی زیر بزنید:"
)

CHANNEL_PROMO = (
    "📢 <b>کانال Free Naati</b>\n"
    "در این کانال تمامی مطالب رایگان و به‌صورت جامع قرار داده شده است، "
    "تا داوطلبان کاملاً از هیچ‌گونه مطلب دیگری بی‌نیاز شوند.\n"
    f"👈 {CHANNEL_USERNAME}"
)


async def build_main_menu(chat_id):
    has_monitor = (await asyncio.to_thread(get_monitor, chat_id)) is not None
    rows = []
    if has_monitor:
        rows.append([btn("📊 وضعیت پایش فعال", "status")])
        rows.append([btn("⛔ لغو پایش", "stop")])
    rows.append([btn("🔍 دریافت تاریخ‌ها از NAATI", "list")])
    return kb(rows)


def back_kb():
    return kb([[btn("🏠 منوی اصلی", "home")]])


def retry_kb():
    return kb([
        [btn("🔄 تلاش مجدد", "list")],
        [btn("🏠 منوی اصلی", "home")],
    ])


def list_kb():
    return kb([
        [btn("🎯 انتخاب تکی", "mode:single")],
        [btn(f"📌 انتخاب چندتایی (حداکثر {MAX_WATCHED_DATES})", "mode:multi")],
        [InlineKeyboardButton(text="📢 عضویت در کانال Free Naati", url=CHANNEL_LINK)],
        [btn("🏠 منوی اصلی", "home")],
    ])


def list_text(items):
    lines = ["🗓️ <b>تاریخ‌های فعال آزمون CCL فارسی:</b>\n"]
    for i, it in enumerate(items[:MAX_LIST_ITEMS], 1):
        lines.append(f"{i}. 📍 {esc(it['location'])} | 📅 {esc(it['date'])} | 💺 {esc(it['seats'])}")
    if len(items) > MAX_LIST_ITEMS:
        lines.append(f"\n… و {len(items) - MAX_LIST_ITEMS} تاریخ دیگر")
    lines.append("\n👇 <b>نحوه‌ی پایش را انتخاب کنید:</b>")
    lines.append("\n" + CHANNEL_PROMO)
    return "\n".join(lines)


def picker_text(mode):
    if mode == "single":
        return "🎯 <b>یک تاریخ را برای پایش انتخاب کنید:</b>"
    return (
        f"📌 <b>حداکثر {MAX_WATCHED_DATES} تاریخ را انتخاب کنید</b>\n"
        "با هر بار زدن، تاریخ تیک می‌خورد یا برداشته می‌شود. در آخر دکمه‌ی «ثبت پایش» را بزنید."
    )


def picker_kb(session):
    rows = []
    selected = session["selected"]
    for i, it in enumerate(session["items"][:MAX_LIST_ITEMS]):
        label = f"{i + 1}. {it['date']} | 💺 {it['seats']}"
        if session["mode"] == "single":
            rows.append([btn(label, f"pick:{i}")])
        else:
            mark = "✅ " if i in selected else "▫️ "
            rows.append([btn(mark + label, f"tog:{i}")])
    if session["mode"] == "multi":
        n = len(selected)
        rows.append([btn(f"💾 ثبت پایش ({n} تاریخ)", "save")] if n else [btn("💾 ابتدا یک تاریخ انتخاب کنید", "noop")])
    rows.append([btn("🏠 منوی اصلی", "home")])
    return kb(rows)


def format_status(monitor):
    if not monitor:
        return "ℹ️ شما در حال حاضر هیچ پایش فعالی ندارید."
    title = "🎯 <b>پایش تکی فعال است</b>" if monitor["mode"] == "single" else "📌 <b>پایش چندتایی فعال است</b>"
    blocks = [
        f"📅 <b>{esc(d)}</b>\n⏰ {esc(to_tehran_label(d))}\n💺 آخرین ظرفیت: {esc(seats)}"
        for d, seats in monitor["dates"].items()
    ]
    return f"{title}\n\n" + "\n\n".join(blocks) + "\n\n🔔 هشدار در صورت تغییر ظرفیت یا باز شدن تاریخ جدید."


def admin_panel_kb():
    return kb([
        [btn("📊 آمار و لیست کاربران", "adm:stats")],
        [btn("👥 لیست کاربران (فایل)", "adm:users_file")],
        [btn("📢 ارسال نوتیفیکیشن همگانی", "adm:broadcast")],
        [btn("🗑 پاکسازی همه‌ی پایش‌ها", "adm:clear")],
        [btn("🚪 خروج از پنل", "adm:exit")],
    ])


def admin_back_kb():
    return kb([[btn("🔙 بازگشت به پنل", "adm:panel")]])


def get_session(chat_id):
    session = sessions.get(chat_id)
    if not session or time.time() - session["ts"] > SESSION_TTL:
        sessions.pop(chat_id, None)
        return None
    return session


async def show(message: Message, text, markup=None):
    """ویرایش پیام فعلی؛ اگر نشد، پیام جدید ارسال می‌شود."""
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as err:
        if "not modified" not in str(err).lower():
            await message.answer(text, reply_markup=markup)


# ══════════════════════════════════════════════════════════════════
# [SECTION 9] هندلرهای کاربر
# ══════════════════════════════════════════════════════════════════
@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await asyncio.to_thread(register_user, message.from_user)
    sessions.pop(message.chat.id, None)
    await message.answer(MAIN_TEXT, reply_markup=await build_main_menu(message.chat.id))


@dp.callback_query(F.data == "home")
async def cb_home(cq: CallbackQuery):
    await cq.answer()
    sessions.pop(cq.message.chat.id, None)
    await show(cq.message, MAIN_TEXT, await build_main_menu(cq.message.chat.id))


@dp.callback_query(F.data == "noop")
async def cb_noop(cq: CallbackQuery):
    await cq.answer("ابتدا حداقل یک تاریخ انتخاب کنید.", show_alert=True)


@dp.callback_query(F.data == "status")
async def cb_status(cq: CallbackQuery):
    await cq.answer()
    monitor = await asyncio.to_thread(get_monitor, cq.message.chat.id)
    await show(cq.message, format_status(monitor), back_kb())


@dp.callback_query(F.data == "stop")
async def cb_stop(cq: CallbackQuery):
    await cq.answer()
    chat_id = cq.message.chat.id
    await asyncio.to_thread(delete_monitor, chat_id)
    sessions.pop(chat_id, None)
    await show(
        cq.message,
        "✅ <b>پایش شما با موفقیت متوقف شد.</b>\n\n" + MAIN_TEXT,
        await build_main_menu(chat_id),
    )


@dp.callback_query(F.data == "list")
async def cb_list(cq: CallbackQuery):
    await cq.answer()
    chat_id = cq.message.chat.id
    wait_msg = await cq.message.answer(
        "⏳ در حال دریافت تاریخ‌ها از سایت NAATI...\n<i>ممکن است تا یک دقیقه طول بکشد.</i>"
    )
    try:
        items = await fetch_naati_dates()
    except ScrapeError as err:
        logging.warning(f"manual fetch failed: {err.kind} - {err.detail}")
        await show(wait_msg, scrape_error_text(err), retry_kb())
        return

    sessions[chat_id] = {"ts": time.time(), "items": items, "mode": None, "selected": []}
    await show(wait_msg, list_text(items), list_kb())


@dp.callback_query(F.data.startswith("mode:"))
async def cb_mode(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session:
        await cq.answer("لیست منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
        await show(cq.message, "⚠️ اطلاعات این لیست منقضی شده است.", retry_kb())
        return
    session["mode"] = cq.data.split(":", 1)[1]
    session["selected"] = []
    await cq.answer()
    await show(cq.message, picker_text(session["mode"]), picker_kb(session))


@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick_single(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session:
        await cq.answer("لیست منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
        return
    try:
        chosen = session["items"][int(cq.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        await cq.answer("انتخاب نامعتبر است.", show_alert=True)
        return
    await cq.answer()
    await activate_monitor(cq, session, "single", [chosen])


@dp.callback_query(F.data.startswith("tog:"))
async def cb_toggle_multi(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session:
        await cq.answer("لیست منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
        return
    try:
        idx = int(cq.data.split(":", 1)[1])
    except ValueError:
        await cq.answer()
        return

    selected = session["selected"]
    if idx in selected:
        selected.remove(idx)
        await cq.answer("حذف شد")
    elif len(selected) >= MAX_WATCHED_DATES:
        await cq.answer(f"حداکثر {MAX_WATCHED_DATES} تاریخ می‌توانید انتخاب کنید.", show_alert=True)
        return
    else:
        selected.append(idx)
        await cq.answer("اضافه شد")
    await show(cq.message, picker_text("multi"), picker_kb(session))


@dp.callback_query(F.data == "save")
async def cb_save_multi(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)
    if not session or not session["selected"]:
        await cq.answer("لیست منقضی شده یا تاریخی انتخاب نشده.", show_alert=True)
        return
    chosen = [session["items"][i] for i in session["selected"]]
    await cq.answer()
    await activate_monitor(cq, session, "multi", chosen)


async def activate_monitor(cq: CallbackQuery, session, mode, chosen):
    chat_id = cq.message.chat.id
    dates = {it["date"]: it["seats"] for it in chosen}
    known = [it["date"] for it in session["items"]]
    await asyncio.to_thread(save_monitor, chat_id, mode, dates, known)
    sessions.pop(chat_id, None)

    blocks = [
        f"📅 <b>{esc(d)}</b>\n⏰ {esc(to_tehran_label(d))}\n💺 ظرفیت فعلی: {esc(seats)}"
        for d, seats in dates.items()
    ]
    text = (
        "✅ <b>پایش با موفقیت فعال شد!</b>\n\n"
        + "\n\n".join(blocks)
        + "\n\n🔔 هر تغییر ظرفیت یا باز شدن تاریخ جدید، بلافاصله برایتان ارسال می‌شود."
    )
    await show(cq.message, text, back_kb())


# ══════════════════════════════════════════════════════════════════
# [SECTION 10] پنل ادمین
#   ورود: /admin ← رمز (پیام رمز پاک می‌شود) ← ۳ اشتباه = مسدود
# ══════════════════════════════════════════════════════════════════
@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    user_id = message.from_user.id
    if await asyncio.to_thread(is_blocked_admin, user_id):
        await message.answer("❌ دسترسی شما به پنل ادمین مسدود شده است.")
        return
    if await asyncio.to_thread(is_admin, user_id):
        await state.clear()
        await message.answer("🛠 <b>پنل ادمین</b>", reply_markup=admin_panel_kb())
        return
    await state.set_state(AdminStates.waiting_password)
    await message.answer("🔐 رمز عبور پنل ادمین را وارد کنید:\n<i>برای لغو: /cancel</i>")


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("لغو شد.", reply_markup=await build_main_menu(message.chat.id))


@dp.message(AdminStates.waiting_password, F.text)
async def admin_password_input(message: Message, state: FSMContext):
    user_id = message.from_user.id
    try:
        await message.delete()   # پیام حاوی رمز پاک شود
    except Exception:
        pass

    ok = await asyncio.to_thread(check_admin_password, user_id, message.text.strip())
    if ok:
        await state.clear()
        await message.answer("✅ ورود موفق.")
        await message.answer("🛠 <b>پنل ادمین</b>", reply_markup=admin_panel_kb())
        return

    left = await asyncio.to_thread(admin_attempts_left, user_id)
    if left <= 0:
        await state.clear()
        await message.answer("❌ رمز ۳ بار اشتباه وارد شد. دسترسی شما مسدود شد.")
    else:
        await message.answer(f"❌ رمز اشتباه است. {left} تلاش باقی مانده.")


async def _admin_guard(cq: CallbackQuery):
    if not await asyncio.to_thread(is_admin, cq.from_user.id):
        await cq.answer("دسترسی ندارید. دوباره /admin بزنید.", show_alert=True)
        return False
    return True


@dp.callback_query(F.data == "adm:panel")
async def adm_panel(cq: CallbackQuery, state: FSMContext):
    if not await _admin_guard(cq):
        return
    await state.clear()
    await cq.answer()
    await show(cq.message, "🛠 <b>پنل ادمین</b>", admin_panel_kb())


@dp.callback_query(F.data == "adm:exit")
async def adm_exit(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    await cq.answer()
    await show(cq.message, MAIN_TEXT, await build_main_menu(cq.message.chat.id))


@dp.callback_query(F.data == "adm:stats")
async def adm_stats(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await cq.answer()
    users_total = await asyncio.to_thread(count_users)
    recent = await asyncio.to_thread(list_users, 20)
    monitors = await asyncio.to_thread(monitor_rows)

    lines = [
        "📊 <b>آمار ربات</b>",
        f"👥 کل کاربرانی که /start زده‌اند: <b>{users_total}</b>",
        f"🔔 پایش‌های فعال: <b>{len(monitors)}</b>",
        "\n<b>۲۰ کاربر آخر:</b>",
    ]
    for uid, username, full_name, joined in recent:
        name = f"@{username}" if username else (full_name or "بدون نام")
        lines.append(f"• {esc(name)} | <code>{uid}</code> | {esc(str(joined)[:16])}")
    if users_total > len(recent):
        lines.append("\n<i>برای لیست کامل روی «لیست کاربران (فایل)» بزنید.</i>")
    await show(cq.message, "\n".join(lines), admin_back_kb())


@dp.callback_query(F.data == "adm:users_file")
async def adm_users_file(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await cq.answer("در حال ساخت فایل...")
    rows = await asyncio.to_thread(list_users)
    if not rows:
        await cq.message.answer("هنوز کاربری ثبت نشده است.", reply_markup=admin_back_kb())
        return
    lines = [f"{i}. {uid} | @{username or '-'} | {full_name or '-'} | {joined}"
             for i, (uid, username, full_name, joined) in enumerate(rows, 1)]
    content = f"لیست کاربرانی که ربات را استارت زده‌اند (کل: {len(rows)})\n\n" + "\n".join(lines)
    doc = BufferedInputFile(content.encode("utf-8"), filename="users.txt")
    await cq.message.answer_document(doc, caption=f"👥 کل کاربران: {len(rows)}", reply_markup=admin_back_kb())


@dp.callback_query(F.data == "adm:clear")
async def adm_clear_ask(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await cq.answer()
    await show(
        cq.message,
        "⚠️ همه‌ی پایش‌های فعال کاربران حذف می‌شوند. مطمئن هستید؟",
        kb([
            [btn("✅ بله، پاک شود", "adm:clear_yes")],
            [btn("🔙 انصراف", "adm:panel")],
        ]),
    )


@dp.callback_query(F.data == "adm:clear_yes")
async def adm_clear_yes(cq: CallbackQuery):
    if not await _admin_guard(cq):
        return
    await asyncio.to_thread(clear_all_monitors)
    await cq.answer("پاک شد")
    await show(cq.message, "✅ همه‌ی پایش‌ها پاک شدند.", admin_back_kb())


@dp.callback_query(F.data == "adm:broadcast")
async def adm_broadcast_ask(cq: CallbackQuery, state: FSMContext):
    if not await _admin_guard(cq):
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await cq.answer()
    await show(
        cq.message,
        "📢 متن نوتیفیکیشن همگانی را بفرستید.\n<i>برای لغو: /cancel</i>",
        admin_back_kb(),
    )


@dp.message(AdminStates.waiting_broadcast, F.text)
async def adm_broadcast_send(message: Message, state: FSMContext):
    if not await asyncio.to_thread(is_admin, message.from_user.id):
        await state.clear()
        await message.answer("❌ دسترسی ندارید. دوباره /admin بزنید.")
        return
    text = message.text
    await state.clear()
    status = await message.answer("⏳ در حال ارسال به همه‌ی کاربران...")

    ok, failed = 0, 0
    for uid in await asyncio.to_thread(all_user_ids):
        try:
            await bot.send_message(uid, f"🔔 <b>اطلاعیه</b>\n\n{esc(text)}")
            ok += 1
        except TelegramForbiddenError:
            failed += 1      # کاربر ربات را بلاک کرده
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)   # رعایت محدودیت سرعت تلگرام

    await status.edit_text(
        f"✅ ارسال انجام شد.\n📬 موفق: {ok}\n❌ ناموفق (بلاک یا خطا): {failed}",
        reply_markup=admin_back_kb(),
    )


# ══════════════════════════════════════════════════════════════════
# [SECTION 11] موتور پایش دوره‌ای
#   هر CHECK_INTERVAL ثانیه: سایت یک‌بار خوانده می‌شود و برای همه‌ی پایش‌ها مقایسه می‌شود.
# ══════════════════════════════════════════════════════════════════
def build_alert_text(changes, new_items):
    parts = ["🔔 <b>تغییر در پایش شما</b>"]
    for d, old, new in changes:
        parts.append(
            f"📅 <b>{esc(d)}</b>\n⏰ {esc(to_tehran_label(d))}\n"
            f"💺 {esc(old)} ⬅️ <b>{esc(new)}</b>"
        )
    if new_items:
        parts.append("🆕 <b>تاریخ‌های جدید در سایت:</b>")
        for it in new_items[:10]:
            parts.append(f"• {esc(it['date'])} | 💺 {esc(it['seats'])}\n  ⏰ {esc(to_tehran_label(it['date']))}")
    return "\n\n".join(parts)


async def process_monitor(monitor, current):
    chat_id = monitor["chat_id"]
    dates = dict(monitor["dates"])
    changes = []
    for d, old_seats in dates.items():
        if d in current and current[d]["seats"] != old_seats:
            changes.append((d, old_seats, current[d]["seats"]))
            dates[d] = current[d]["seats"]

    known = set(monitor["known"])
    new_items = [it for d, it in current.items() if d not in known]
    if not changes and not new_items:
        return

    try:
        await bot.send_message(chat_id, build_alert_text(changes, new_items))
    except TelegramForbiddenError:
        logging.info(f"user {chat_id} blocked the bot; monitor removed")
        await asyncio.to_thread(delete_monitor, chat_id)
        return
    except Exception as err:
        logging.error(f"send alert to {chat_id} failed: {err}")
        return

    await asyncio.to_thread(update_monitor, chat_id, dates, list(current.keys()))


async def run_monitor_cycle():
    monitors = await asyncio.to_thread(list_monitors)
    if not monitors:
        return

    try:
        items = await fetch_naati_dates()
    except ScrapeError as err:
        logging.warning(f"monitor cycle failed: {err.kind} - {err.detail}")
        for m in monitors:
            cancelled = await asyncio.to_thread(register_error, m["chat_id"])
            if cancelled:
                try:
                    await bot.send_message(
                        m["chat_id"],
                        f"⚠️ <b>پایش شما لغو شد.</b>\n\nبه دلیل {ERROR_LIMIT} خطای متوالی در ارتباط با سایت NAATI "
                        "در یک ساعت گذشته، پایش متوقف شد.\nبرای فعال‌سازی دوباره از منوی اصلی اقدام کنید.",
                        reply_markup=back_kb(),
                    )
                except Exception:
                    pass
        return

    current = {it["date"]: it for it in items}
    for m in monitors:
        await asyncio.to_thread(reset_errors, m["chat_id"])
        await process_monitor(m, current)


async def monitor_loop():
    await asyncio.sleep(20)
    while True:
        try:
            await run_monitor_cycle()
        except Exception:
            logging.exception("monitor cycle crashed")
        await asyncio.sleep(CHECK_INTERVAL)


# ══════════════════════════════════════════════════════════════════
# [SECTION 12] هندلر خطای عمومی
# ══════════════════════════════════════════════════════════════════
@dp.error()
async def on_error(event: ErrorEvent):
    logging.exception(f"Unhandled error: {event.exception}")
    return True


# ══════════════════════════════════════════════════════════════════
# [SECTION 13] نقطه شروع برنامه
# ══════════════════════════════════════════════════════════════════
async def main():
    init_db()
    threading.Thread(target=run_flask, daemon=True).start()
    logging.info("Flask health server started.")

    await bot.delete_webhook(drop_pending_updates=True)

    task = asyncio.create_task(monitor_loop())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)

    try:
        await dp.start_polling(bot)
    finally:
        await browser_mgr.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
