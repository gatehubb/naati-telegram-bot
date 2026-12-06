import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.join(BASE_DIR, ".pw-browsers"))

import asyncio
import html
import json
import logging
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
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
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
logging.info("PLAYWRIGHT_BROWSERS_PATH = %s", os.environ.get("PLAYWRIGHT_BROWSERS_PATH"))

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
DB_PATH = os.environ.get("DB_PATH", "monitors.db")
PORT = int(os.environ.get("PORT", "10000"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))

NAATI_URL = "https://www.naati.com.au/test-date/"
TEST_LABEL = "Credentialed Community Language Test"
LANGUAGE_LABEL = "Persian"

GOTO_TIMEOUT_MS = 45_000
SELECT_TIMEOUT_MS = 10_000
TABLE_TIMEOUT_MS = 10_000
INSTALL_TIMEOUT = 600

MAX_WATCHED_DATES = 4
MAX_LIST_ITEMS = 20
TELEGRAM_LIMIT = 3900

ERROR_LIMIT = 15
ERROR_WINDOW = 3600
SESSION_TTL = 900
MAX_ADMIN_ATTEMPTS = 3

CACHE_TTL = 60
_scrape_cache = {"ts": 0.0, "items": None}

CHANNEL_USERNAME = "@free_naati"
CHANNEL_LINK = "https://t.me/free_naati"

_missing = [k for k, v in {"BOT_TOKEN": BOT_TOKEN, "ADMIN_PASSWORD": ADMIN_PASSWORD}.items() if not v]
if _missing:
    raise RuntimeError(f"Environment variable(s) not set: {', '.join(_missing)}")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

background_tasks = set()
sessions = {}

scrape_lock = asyncio.Lock()
install_lock = asyncio.Lock()
_browser_installed = False

def esc(value):
    return html.escape(str(value))

def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)

def clip(text, limit=TELEGRAM_LIMIT):
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n<i>…ادامه‌ی لیست به دلیل محدودیت تلگرام نمایش داده نشد.</i>"

class AdminStates(StatesGroup):
    waiting_password = State()
    waiting_broadcast = State()

flask_app = Flask(__name__)

@flask_app.route("/")
def health_check():
    return "NAATI Monitor Bot is Active and Running!", 200

def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False)

PERSIAN_WEEKDAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه", "شنبه", "یکشنبه"]

PERSIAN_MONTHS = [
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
]

SYDNEY_DATE_FORMATS = (
    "%d-%m-%Y %I:%M %p",
    "%d-%m-%Y %I:%M%p",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y %I:%M %p",
    "%d/%m/%Y %I:%M%p",
    "%d/%m/%Y %H:%M",
)

def parse_sydney(raw):
    clean = re.sub(r"\s+", " ", str(raw).strip()).upper()
    for fmt in SYDNEY_DATE_FORMATS:
        try:
            return datetime.strptime(clean, fmt).replace(tzinfo=ZoneInfo("Australia/Sydney"))
        except ValueError:
            continue
    return None

def convert_sydney_str_to_tehran_info(sydney_date_str):
    dt = parse_sydney(sydney_date_str)
    if not dt:
        logging.warning("Could not parse Sydney date: %s", sydney_date_str)
        return "ساعت تهران نامشخص"

    local = dt.astimezone(ZoneInfo("Asia/Tehran"))
    jd = jdatetime.date.fromgregorian(date=local.date())
    weekday_name = PERSIAN_WEEKDAYS[local.weekday()]
    month_name = PERSIAN_MONTHS[jd.month - 1]
    time_str = local.strftime("%H:%M")

    return f"{weekday_name} {jd.day} {month_name} {jd.year} - ساعت {time_str} (تهران)"

def db():
    return closing(sqlite3.connect(DB_PATH, timeout=30))

def init_db():
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                full_name  TEXT,
                joined_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS admins (
                user_id         INTEGER PRIMARY KEY,
                failed_attempts INTEGER DEFAULT 0,
                is_blocked      INTEGER DEFAULT 0,
                is_admin        INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS monitors (
                chat_id         INTEGER PRIMARY KEY,
                mode            TEXT NOT NULL,
                dates_json      TEXT NOT NULL,
                known_json      TEXT NOT NULL,
                error_count     INTEGER DEFAULT 0,
                first_error_at  REAL DEFAULT 0
            )
            """
        )
        conn.commit()

def register_user(user):
    if not user:
        return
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
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM admins WHERE user_id = ? AND is_admin = 1 AND is_blocked = 0",
            (user_id,),
        ).fetchone()
    return bool(row)

def is_blocked_admin(user_id):
    with db() as conn:
        row = conn.execute("SELECT is_blocked FROM admins WHERE user_id = ?", (user_id,)).fetchone()
    return bool(row and row[0])

def check_admin_password(user_id, password):
    with db() as conn:
        row = conn.execute("SELECT failed_attempts FROM admins WHERE user_id = ?", (user_id,)).fetchone()
        failed = row[0] if row else 0

        if password == ADMIN_PASSWORD:
            conn.execute(
                "INSERT OR REPLACE INTO admins (user_id, failed_attempts, is_blocked, is_admin) VALUES (?, 0, 0, 1)",
                (user_id,),
            )
            conn.commit()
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

def _row_to_monitor(chat_id, row):
    return {
        "chat_id": chat_id,
        "mode": row[0],
        "dates": json.loads(row[1]),
        "known": json.loads(row[2]),
    }

def get_monitor(chat_id):
    with db() as conn:
        row = conn.execute(
            "SELECT mode, dates_json, known_json FROM monitors WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
    return _row_to_monitor(chat_id, row) if row else None

def list_monitors():
    with db() as conn:
        rows = conn.execute("SELECT chat_id, mode, dates_json, known_json FROM monitors").fetchall()
    return [_row_to_monitor(r[0], r[1:]) for r in rows]

def save_monitor(chat_id, mode, dates, known):
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO monitors "
            "(chat_id, mode, dates_json, known_json, error_count, first_error_at) "
            "VALUES (?, ?, ?, ?, 0, 0)",
            (
                chat_id,
                mode,
                json.dumps(dates, ensure_ascii=False),
                json.dumps(known, ensure_ascii=False),
            ),
        )
        conn.commit()

def update_monitor(chat_id, dates, known):
    with db() as conn:
        conn.execute(
            "UPDATE monitors SET dates_json = ?, known_json = ? WHERE chat_id = ?",
            (
                json.dumps(dates, ensure_ascii=False),
                json.dumps(known, ensure_ascii=False),
                chat_id,
            ),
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
        conn.execute(
            "UPDATE monitors SET error_count = 0, first_error_at = 0 WHERE chat_id = ?",
            (chat_id,),
        )
        conn.commit()

def register_error(chat_id):
    now = time.time()
    with db() as conn:
        row = conn.execute(
            "SELECT error_count, first_error_at FROM monitors WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()

        if not row:
            return False

        count, first = row

        if not first or now - first > ERROR_WINDOW:
            count, first = 0, now

        count += 1

        conn.execute(
            "UPDATE monitors SET error_count = ?, first_error_at = ? WHERE chat_id = ?",
            (count, first, chat_id),
        )
        conn.commit()

    return count >= ERROR_LIMIT

class ScrapeError(Exception):
    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind = kind
        self.detail = str(detail)[:500]

SCRAPE_ERROR_HINTS = {
    "timeout": "سایت NAATI در زمان مقرر پاسخ نداد.",
    "network": "ارتباط با مرورگر یا سایت NAATI برقرار نشد.",
    "structure": "ساختار صفحه‌ی NAATI تغییر کرده یا جدول تاریخ‌ها خالی است.",
    "browser": "مرورگر سرور در حال آماده‌سازی است. چند دقیقه دیگر دوباره تلاش کنید.",
    "unknown": "خطای نامشخص در دریافت اطلاعات.",
}

class StatusTracker:
    """نمایش زنده‌ی مراحل بررسی سایت NAATI داخل یک پیام تلگرام."""

    def __init__(self, message: Message):
        self.message = message
        self.steps = []

    async def update(self, step_text, status="in_progress", error_msg=None):
        if status == "in_progress":
            self.steps.append(f"⏳ {step_text}")
        elif status == "success":
            if self.steps:
                self.steps[-1] = f"✅ {step_text}"
        elif status == "failed":
            if self.steps:
                self.steps[-1] = f"❌ {step_text}"
            if error_msg:
                safe_err = esc(str(error_msg)[:250])
                self.steps.append(f"\n⚠️ علت خطا:\n{safe_err}")

        full_text = (
            "⚙️ <b>وضعیت پردازش:</b>\n"
            "<i>(این عملیات ممکن است حدود ۱ دقیقه زمان ببرد، لطفاً منتظر بمانید...)</i>\n\n"
            + "\n".join(self.steps)
        )

        try:
            await self.message.edit_text(clip(full_text))
        except TelegramBadRequest as err:
            if "not modified" not in str(err).lower():
                logging.error("Error updating tracker message: %s", err)
        except Exception as err:
            logging.error("Error updating tracker message: %s", err)

    async def delete_status_message(self):
        try:
            await self.message.delete()
        except Exception:
            pass

async def ensure_browser_installed(force=False):
    global _browser_installed

    async with install_lock:
        if _browser_installed and not force:
            return True

        logging.info("Installing or verifying Playwright Chromium...")

        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "playwright",
                "install",
                "chromium",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except Exception as err:
            logging.error("Could not start Playwright install: %s", err)
            return False

        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=INSTALL_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            logging.error("Playwright install timed out")
            return False

        output = (out or b"").decode("utf-8", "ignore")

        if proc.returncode == 0:
            _browser_installed = True
            logging.info("Chromium is ready.")
            return True

        logging.error("Playwright install failed with code %s: %s", proc.returncode, output[-1200:])
        return False

def make_key(item):
    location = str(item.get("location", "")).strip()
    date = str(item.get("date", "")).strip()
    return f"{location}|{date}"

def split_key(key):
    if "|" in key:
        location, date = key.split("|", 1)
        return location, date
    return "", key

async def _scrape_once(tracker: StatusTracker = None):
    """
    همان روند اسکرپی که در نسخه‌ی کاری ربات جواب می‌داد:
    مرورگر تازه، networkidle، انتخاب نوع آزمون، انتخاب زبان، خواندن جدول.
    """
    async with async_playwright() as p:
        if tracker:
            await tracker.update("شروع فرآیند بررسی سایت ناتی", "in_progress")

        browser = None
        context = None

        try:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            )
            context = await browser.new_context()
            page = await context.new_page()

            if tracker:
                await tracker.update("شروع فرآیند بررسی سایت ناتی", "success")
                await tracker.update("شروع پردازش", "in_progress")

            await page.goto(NAATI_URL, wait_until="networkidle", timeout=GOTO_TIMEOUT_MS)

            if tracker:
                await tracker.update("شروع پردازش", "success")
                await tracker.update("پردازش ظرفیت‌ها", "in_progress")

            selects = page.locator("select")
            await selects.nth(0).wait_for(timeout=SELECT_TIMEOUT_MS)
            await selects.nth(0).select_option(label=TEST_LABEL)
            await page.wait_for_timeout(1000)

            if tracker:
                await tracker.update("پردازش ظرفیت‌ها", "success")
                await tracker.update("تبدیل تاریخ و فارسی سازی ظرفیت‌ها", "in_progress")

            await selects.nth(1).select_option(label=LANGUAGE_LABEL)
            await page.wait_for_timeout(1500)

            if tracker:
                await tracker.update("تبدیل تاریخ و فارسی سازی ظرفیت‌ها", "success")
                await tracker.update("آماده سازی نتایج جهت نمایش", "in_progress")

            await page.wait_for_selector("table tbody tr", timeout=TABLE_TIMEOUT_MS)
            rows = await page.query_selector_all("table tbody tr")

            all_dates = []

            for row in rows:
                cells = await row.query_selector_all("td")
                if len(cells) < 5:
                    continue

                test_type = (await cells[0].inner_text()).strip()
                lang = (await cells[1].inner_text()).strip()
                loc = (await cells[2].inner_text()).strip()
                raw_date = re.sub(r"\s+", " ", (await cells[3].inner_text()).strip().replace("\n", " "))
                seats = (await cells[4].inner_text()).strip()

                if not raw_date:
                    continue

                all_dates.append(
                    {
                        "test_type": test_type,
                        "language": lang,
                        "location": loc,
                        "date": raw_date,
                        "seats": seats,
                    }
                )

            if not all_dates:
                raise ScrapeError("structure", "جدول تاریخ‌ها خالی بود")

            if tracker:
                await tracker.update("آماده سازی نتایج جهت نمایش", "success")

            return all_dates

        except ScrapeError as err:
            if tracker:
                last_step = tracker.steps[-1].replace("⏳ ", "").replace("❌ ", "") if tracker.steps else "پردازش"
                await tracker.update(last_step, "failed", err.detail)
            raise
        except PlaywrightTimeout as err:
            if tracker:
                last_step = tracker.steps[-1].replace("⏳ ", "").replace("❌ ", "") if tracker.steps else "پردازش"
                await tracker.update(last_step, "failed", str(err))
            raise ScrapeError("timeout", err) from err
        except PlaywrightError as err:
            err_text = str(err)
            if "xecutable doesn't exist" in err_text:
                raise
            if tracker:
                last_step = tracker.steps[-1].replace("⏳ ", "").replace("❌ ", "") if tracker.steps else "پردازش"
                await tracker.update(last_step, "failed", err_text)
            raise ScrapeError("network", err) from err
        except Exception as err:
            logging.error("Error fetching data: %s", err)
            if tracker:
                last_step = tracker.steps[-1].replace("⏳ ", "").replace("❌ ", "") if tracker.steps else "پردازش"
                await tracker.update(last_step, "failed", str(err))
            raise ScrapeError("unknown", err) from err
        finally:
            try:
                if context:
                    await context.close()
            except Exception:
                pass
            try:
                if browser:
                    await browser.close()
            except Exception:
                pass

async def fetch_naati_dates(tracker: StatusTracker = None, use_cache=True):
    global _scrape_cache

    now = time.time()
    if use_cache and _scrape_cache["items"] and now - _scrape_cache["ts"] < CACHE_TTL:
        return _scrape_cache["items"]

    async with scrape_lock:
        now = time.time()
        if use_cache and _scrape_cache["items"] and now - _scrape_cache["ts"] < CACHE_TTL:
            return _scrape_cache["items"]

        try:
            items = await _scrape_once(tracker)
        except PlaywrightError as err:
            if "xecutable doesn't exist" not in str(err):
                raise ScrapeError("network", err) from err

            logging.warning("Chromium executable is missing. Installing now...")
            ok = await ensure_browser_installed(force=True)
            if not ok:
                raise ScrapeError("browser", "Chromium install failed") from err

            items = await _scrape_once(tracker)

        _scrape_cache = {"ts": time.time(), "items": items}
        return items

def scrape_error_text(err: ScrapeError):
    return (
        "❌ <b>خطا در برقراری ارتباط با سایت NAATI!</b>\n\n"
        f"{SCRAPE_ERROR_HINTS.get(err.kind, SCRAPE_ERROR_HINTS['unknown'])}\n\n"
        f"⚠️ علت خطا:\n<i>{esc(err.detail[:250])}</i>"
    )

MAIN_MENU_TEXT = (
    "🤖 <b>دستیار هوشمند پایش آزمون NAATI CCL</b>\n\n"
    "<b>امکانات ربات:</b>\n"
    "• دریافت زنده تاریخ‌های فعال آزمون فارسی\n"
    "• پایش یک تاریخ خاص همراه با اعلام تاریخ‌های جدید\n"
    "• پایش همزمان چندین تاریخ (تا ۴ تاریخ)\n"
    "• پایش اتوماتیک و ارسال آنی هشدار تغییر ظرفیت\n\n"
    "جهت شروع، روی دکمه استخراج و انتخاب تاریخ کلیک کنید:"
)

CHANNEL_PROMO = (
    "📢 <b>کانال Free Naati</b>\n"
    "در این کانال تمامی مطالب رایگان و به‌صورت جامع قرار داده شده است.\n"
    f"👈 {CHANNEL_USERNAME}"
)

PROCESSING_TEXT = (
    "⚙️ <b>وضعیت پردازش:</b>\n"
    "<i>(این عملیات ممکن است حدود ۱ دقیقه زمان ببرد، لطفاً منتظر بمانید...)</i>\n\n"
    "⏳ شروع فرآیند بررسی"
)

async def build_main_menu(chat_id):
    has_monitor = (await asyncio.to_thread(get_monitor, chat_id)) is not None

    rows = []

    if has_monitor:
        rows.append([btn("📊 مشاهده وضعیت پایش فعال", "status")])
        rows.append([btn("⛔ لغو پایش فعلی", "stop")])

    rows.append([btn("🔍 استخراج و انتخاب تاریخ از NAATI", "list")])

    return kb(rows)

def back_kb():
    return kb([[btn("🏠 منوی اصلی", "home")]])

def status_kb():
    return kb(
        [
            [btn("📊 وضعیت پایش من", "status")],
            [btn("🏠 منوی اصلی", "home")],
        ]
    )

def error_retry_kb():
    return kb(
        [
            [btn("🔄 تلاش مجدد بارگذاری درخواست", "list")],
            [btn("🏠 منوی اصلی", "home")],
        ]
    )

def mode_selection_kb():
    return kb(
        [
            [btn("🎯 انتخاب تکی", "mode:single")],
            [btn(f"📌 انتخاب چندتایی (حداکثر {MAX_WATCHED_DATES})", "mode:multi")],
            [InlineKeyboardButton(text="📢 عضویت در کانال Free Naati", url=CHANNEL_LINK)],
            [btn("🏠 منوی اصلی", "home")],
        ]
    )

def results_text(items):
    msg = "🗓️ <b>تاریخ‌های فعال آزمون CCL فارسی در سایت:</b>\n\n"

    for idx, item in enumerate(items[:MAX_LIST_ITEMS], 1):
        tehran_time_info = convert_sydney_str_to_tehran_info(item["date"])
        msg += (
            f"{idx}. 📍 {esc(item['location'])} | "
            f"📅 {esc(item['date'])} | "
            f"💺 {esc(item['seats'])}\n"
            f"    ⏰ <i>{esc(tehran_time_info)}</i>\n\n"
        )

    if len(items) > MAX_LIST_ITEMS:
        msg += f"… و {len(items) - MAX_LIST_ITEMS} تاریخ دیگر\n\n"

    msg += "👇 <b>لطفاً نحوه پایش را مشخص کنید:</b>\n\n"
    msg += CHANNEL_PROMO

    return clip(msg)

def picker_text(mode):
    if mode == "single":
        return "🎯 <b>یک تاریخ را جهت پایش تکی انتخاب کنید:</b>"

    return (
        f"📌 <b>حداکثر {MAX_WATCHED_DATES} تاریخ را انتخاب کنید</b>\n"
        "با هر بار زدن، تاریخ تیک می‌خورد یا برداشته می‌شود. "
        "در پایان دکمه‌ی «ثبت پایش» را بزنید."
    )

def picker_kb(session):
    rows = []
    selected = session["selected"]

    for i, item in enumerate(session["items"][:MAX_LIST_ITEMS]):
        label = f"{i + 1}. {item['location']} | {item['date']} | 💺 {item['seats']}"

        if session["mode"] == "single":
            rows.append([btn(label, f"pick:{i}")])
        else:
            mark = "✅ " if i in selected else "▫️ "
            rows.append([btn(mark + label, f"tog:{i}")])

    if session["mode"] == "multi":
        count = len(selected)
        if count:
            rows.append([btn(f"💾 ثبت پایش ({count} تاریخ)", "save")])
        else:
            rows.append([btn("💾 ابتدا یک تاریخ انتخاب کنید", "noop")])

    rows.append([btn("🏠 منوی اصلی", "home")])

    return kb(rows)

def format_status(monitor):
    if not monitor:
        return "ℹ️ شما در حال حاضر هیچ پایش فعالی ندارید."

    title = (
        "🎯 <b>پایش تکی فعال است:</b>"
        if monitor["mode"] == "single"
        else "📌 <b>پایش چندتایی فعال است:</b>"
    )

    blocks = []

    for key, seats in monitor["dates"].items():
        location, date = split_key(key)
        location_line = f"📍 <b>محل:</b> {esc(location)}\n" if location else ""

        blocks.append(
            f"{location_line}"
            f"📅 <b>تاریخ (سیدنی):</b> {esc(date)}\n"
            f"⏰ <b>معادل تهران:</b> {esc(convert_sydney_str_to_tehran_info(date))}\n"
            f"💺 <b>آخرین ظرفیت ثبت‌شده:</b> {esc(seats)}"
        )

    return clip(
        f"{title}\n\n"
        + "\n\n".join(blocks)
        + "\n\n🔔 <b>شرط هشدار:</b> تغییر ظرفیت این تاریخ‌ها یا باز شدن تاریخ‌های جدید در سایت."
    )

def admin_panel_kb():
    return kb(
        [
            [btn("📊 آمار و لیست کاربران", "adm:stats")],
            [btn("👥 لیست کاربران (فایل)", "adm:users_file")],
            [btn("📢 ارسال نوتیفیکیشن همگانی", "adm:broadcast")],
            [btn("🗑 پاکسازی همه‌ی پایش‌ها", "adm:clear")],
            [btn("🚪 خروج از پنل", "adm:exit")],
        ]
    )

def admin_back_kb():
    return kb([[btn("🔙 بازگشت به پنل", "adm:panel")]])

def get_session(chat_id):
    session = sessions.get(chat_id)

    if not session or time.time() - session["ts"] > SESSION_TTL:
        sessions.pop(chat_id, None)
        return None

    return session

async def show(message, text, markup=None):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as err:
        if "not modified" not in str(err).lower():
            try:
                await message.answer(text, reply_markup=markup)
            except Exception:
                pass
    except Exception:
        try:
            await message.answer(text, reply_markup=markup)
        except Exception:
            pass

async def safe_delete(message):
    try:
        await message.delete()
    except Exception:
        pass

@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await asyncio.to_thread(register_user, message.from_user)
    sessions.pop(message.chat.id, None)
    await message.answer(MAIN_MENU_TEXT, reply_markup=await build_main_menu(message.chat.id))

@dp.callback_query(F.data == "home")
async def cb_home(cq: CallbackQuery):
    await cq.answer()
    sessions.pop(cq.message.chat.id, None)
    await show(cq.message, MAIN_MENU_TEXT, await build_main_menu(cq.message.chat.id))

@dp.callback_query(F.data == "noop")
async def cb_noop(cq: CallbackQuery):
    await cq.answer("ابتدا حداقل یک تاریخ انتخاب کنید.", show_alert=True)

@dp.callback_query(F.data == "status")
async def cb_status(cq: CallbackQuery):
    await cq.answer()
    monitor = await asyncio.to_thread(get_monitor, cq.message.chat.id)
    await show(cq.message, format_status(monitor), status_kb())

@dp.callback_query(F.data == "stop")
async def cb_stop(cq: CallbackQuery):
    await cq.answer()

    chat_id = cq.message.chat.id

    await asyncio.to_thread(delete_monitor, chat_id)
    sessions.pop(chat_id, None)

    await show(
        cq.message,
        "✅ <b>پایش شما با موفقیت متوقف شد.</b>\n\n" + MAIN_MENU_TEXT,
        await build_main_menu(chat_id),
    )

@dp.callback_query(F.data == "list")
async def cb_list(cq: CallbackQuery):
    await cq.answer()

    chat_id = cq.message.chat.id

    status_msg = await cq.message.answer(PROCESSING_TEXT)
    tracker = StatusTracker(status_msg)

    try:
        items = await fetch_naati_dates(tracker, use_cache=False)
    except ScrapeError as err:
        logging.warning("manual fetch failed: %s - %s", err.kind, err.detail)
        await asyncio.sleep(2)
        await tracker.delete_status_message()
        await cq.message.answer(scrape_error_text(err), reply_markup=error_retry_kb())
        return

    await tracker.delete_status_message()
    await safe_delete(cq.message)

    sessions[chat_id] = {
        "ts": time.time(),
        "items": items,
        "mode": None,
        "selected": [],
    }

    await bot.send_message(chat_id, results_text(items), reply_markup=mode_selection_kb())

@dp.callback_query(F.data.startswith("mode:"))
async def cb_mode(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)

    if not session:
        await cq.answer("اطلاعات منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
        await show(cq.message, "⚠️ اطلاعات منقضی شده، لطفاً دوباره دریافت لیست را بزنید.", error_retry_kb())
        return

    session["mode"] = cq.data.split(":", 1)[1]
    session["selected"] = []

    await cq.answer()
    await show(cq.message, picker_text(session["mode"]), picker_kb(session))

@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick_single(cq: CallbackQuery):
    session = get_session(cq.message.chat.id)

    if not session:
        await cq.answer("اطلاعات منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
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
        await cq.answer("اطلاعات منقضی شده؛ دوباره دریافت کنید.", show_alert=True)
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
        await cq.answer("اطلاعات منقضی شده یا تاریخی انتخاب نشده.", show_alert=True)
        return

    chosen = [session["items"][i] for i in session["selected"]]

    await cq.answer()
    await activate_monitor(cq, session, "multi", chosen)

async def activate_monitor(cq: CallbackQuery, session, mode, chosen):
    chat_id = cq.message.chat.id

    dates = {make_key(item): item["seats"] for item in chosen}
    known = [make_key(item) for item in session["items"]]

    await asyncio.to_thread(save_monitor, chat_id, mode, dates, known)
    sessions.pop(chat_id, None)

    title = "✅ <b>پایش تکی با موفقیت فعال شد!</b>" if mode == "single" else "✅ <b>پایش چندتایی با موفقیت فعال شد!</b>"

    blocks = []

    for item in chosen:
        blocks.append(
            f"📍 <b>محل:</b> {esc(item['location'])}\n"
            f"📅 <b>تاریخ:</b> {esc(item['date'])}\n"
            f"⏰ <b>ساعت تهران:</b> {esc(convert_sydney_str_to_tehran_info(item['date']))}\n"
            f"💺 <b>ظرفیت فعلی:</b> {esc(item['seats'])}"
        )

    text = (
        f"{title}\n\n"
        + "\n\n".join(blocks)
        + "\n\n🔔 هر تغییر ظرفیت یا باز شدن تاریخ جدید، بلافاصله برایتان ارسال می‌شود."
    )

    await show(cq.message, clip(text), status_kb())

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
        await message.delete()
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

async def admin_guard(cq: CallbackQuery):
    if not await asyncio.to_thread(is_admin, cq.from_user.id):
        await cq.answer("دسترسی ندارید.", show_alert=True)
        return False
    return True

@dp.callback_query(F.data == "adm:panel")
async def adm_panel(cq: CallbackQuery, state: FSMContext):
    if not await admin_guard(cq):
        return

    await state.clear()
    await cq.answer()
    await show(cq.message, "🛠 <b>پنل ادمین</b>", admin_panel_kb())

@dp.callback_query(F.data == "adm:exit")
async def adm_exit(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    await cq.answer()
    await show(cq.message, MAIN_MENU_TEXT, await build_main_menu(cq.message.chat.id))

@dp.callback_query(F.data == "adm:stats")
async def adm_stats(cq: CallbackQuery):
    if not await admin_guard(cq):
        return

    await cq.answer()

    users_total = await asyncio.to_thread(count_users)
    recent = await asyncio.to_thread(list_users, 20)
    monitors = await asyncio.to_thread(monitor_rows)

    lines = [
        "📊 <b>آمار ربات</b>",
        f"👥 کل کاربران: <b>{users_total}</b>",
        f"🔔 پایش‌های فعال: <b>{len(monitors)}</b>",
        "\n<b>۲۰ کاربر آخر:</b>",
    ]

    for uid, username, full_name, joined in recent:
        name = f"@{username}" if username else (full_name or "بدون نام")
        lines.append(f"• {esc(name)} | <code>{uid}</code> | {esc(str(joined)[:16])}")

    if users_total > len(recent):
        lines.append("\n<i>برای لیست کامل روی «لیست کاربران (فایل)» بزنید.</i>")

    await show(cq.message, clip("\n".join(lines)), admin_back_kb())

@dp.callback_query(F.data == "adm:users_file")
async def adm_users_file(cq: CallbackQuery):
    if not await admin_guard(cq):
        return

    await cq.answer("در حال ساخت فایل...")

    rows = await asyncio.to_thread(list_users)

    if not rows:
        await cq.message.answer("هنوز کاربری ثبت نشده است.", reply_markup=admin_back_kb())
        return

    lines = [
        f"{i}. {uid} | @{username or '-'} | {full_name or '-'} | {joined}"
        for i, (uid, username, full_name, joined) in enumerate(rows, 1)
    ]

    content = f"لیست کاربران (کل: {len(rows)})\n\n" + "\n".join(lines)
    doc = BufferedInputFile(content.encode("utf-8"), filename="users.txt")

    await cq.message.answer_document(doc, caption=f"👥 کل کاربران: {len(rows)}", reply_markup=admin_back_kb())

@dp.callback_query(F.data == "adm:clear")
async def adm_clear_ask(cq: CallbackQuery):
    if not await admin_guard(cq):
        return

    await cq.answer()

    await show(
        cq.message,
        "⚠️ همه‌ی پایش‌های فعال کاربران حذف می‌شوند. مطمئن هستید؟",
        kb(
            [
                [btn("✅ بله، پاک شود", "adm:clear_yes")],
                [btn("🔙 انصراف", "adm:panel")],
            ]
        ),
    )

@dp.callback_query(F.data == "adm:clear_yes")
async def adm_clear_yes(cq: CallbackQuery):
    if not await admin_guard(cq):
        return

    await asyncio.to_thread(clear_all_monitors)
    await cq.answer("پاک شد")
    await show(cq.message, "✅ همه‌ی پایش‌ها پاک شدند.", admin_back_kb())

@dp.callback_query(F.data == "adm:broadcast")
async def adm_broadcast_ask(cq: CallbackQuery, state: FSMContext):
    if not await admin_guard(cq):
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
        return

    text = message.text
    await state.clear()

    status = await message.answer("⏳ در حال ارسال به همه‌ی کاربران...")

    ok = 0
    failed = 0

    for uid in await asyncio.to_thread(all_user_ids):
        try:
            await bot.send_message(uid, f"🔔 <b>اطلاعیه</b>\n\n{esc(text)}")
            ok += 1
        except TelegramForbiddenError:
            failed += 1
        except TelegramRetryAfter as err:
            await asyncio.sleep(err.retry_after)
            try:
                await bot.send_message(uid, f"🔔 <b>اطلاعیه</b>\n\n{esc(text)}")
                ok += 1
            except Exception:
                failed += 1
        except Exception:
            failed += 1

        await asyncio.sleep(0.05)

    await status.edit_text(
        f"✅ ارسال انجام شد.\n📬 موفق: {ok}\n❌ ناموفق: {failed}",
        reply_markup=admin_back_kb(),
    )

def build_alert_text(changes, new_items):
    parts = ["🔔 <b>تغییر در پایش شما</b>"]

    for key, old, new in changes:
        location, date = split_key(key)
        location_line = f"📍 {esc(location)}\n" if location else ""

        parts.append(
            f"{location_line}"
            f"📅 <b>{esc(date)}</b>\n"
            f"⏰ {esc(convert_sydney_str_to_tehran_info(date))}\n"
            f"💺 {esc(old)} ⬅️ <b>{esc(new)}</b>"
        )

    if new_items:
        parts.append("🆕 <b>تاریخ‌های جدید در سایت:</b>")

        for item in new_items[:10]:
            parts.append(
                f"• 📍 {esc(item['location'])} | {esc(item['date'])} | 💺 {esc(item['seats'])}\n"
                f"  ⏰ {esc(convert_sydney_str_to_tehran_info(item['date']))}"
            )

    return clip("\n\n".join(parts))

async def process_monitor(monitor, current):
    chat_id = monitor["chat_id"]
    dates = dict(monitor["dates"])
    changes = []

    for key, old_seats in dates.items():
        if key in current and current[key]["seats"] != old_seats:
            changes.append((key, old_seats, current[key]["seats"]))
            dates[key] = current[key]["seats"]

    known = set(monitor["known"])
    new_items = [item for key, item in current.items() if key not in known]

    if not changes and not new_items:
        return

    try:
        await bot.send_message(chat_id, build_alert_text(changes, new_items))
    except TelegramForbiddenError:
        logging.info("user %s blocked the bot; monitor removed", chat_id)
        await asyncio.to_thread(delete_monitor, chat_id)
        return
    except Exception as err:
        logging.error("send alert to %s failed: %s", chat_id, err)
        return

    await asyncio.to_thread(update_monitor, chat_id, dates, list(current.keys()))

async def run_monitor_cycle():
    monitors = await asyncio.to_thread(list_monitors)

    if not monitors:
        return

    try:
        items = await fetch_naati_dates()
    except ScrapeError as err:
        logging.warning("monitor cycle failed: %s - %s", err.kind, err.detail)

        for monitor in monitors:
            over_limit = await asyncio.to_thread(register_error, monitor["chat_id"])
            if over_limit:
                logging.warning("monitor %s exceeded error limit but kept alive", monitor["chat_id"])

        return

    current = {make_key(item): item for item in items}

    for monitor in monitors:
        await asyncio.to_thread(reset_errors, monitor["chat_id"])
        await process_monitor(monitor, current)

async def monitor_loop():
    await asyncio.sleep(20)

    while True:
        try:
            await run_monitor_cycle()
        except Exception:
            logging.exception("monitor cycle crashed")

        await asyncio.sleep(CHECK_INTERVAL)

@dp.error()
async def on_error(event: ErrorEvent):
    logging.exception("Unhandled error: %s", event.exception)
    return True

def start_task(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task

async def main():
    init_db()

    threading.Thread(target=run_flask, daemon=True).start()
    logging.info("Flask health server started.")

    await bot.delete_webhook(drop_pending_updates=True)

    start_task(ensure_browser_installed())
    start_task(monitor_loop())

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
