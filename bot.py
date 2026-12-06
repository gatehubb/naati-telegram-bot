علت خطا

پیام خطا این بود: Executable doesn't exist at /opt/render/.cache/ms-playwright/...

دستور playwright install در زمان build مرورگر را در /opt/render/.cache نصب می‌کند. Render فقط پوشه‌ی /opt/render/project/src را به زمان اجرا می‌برد، پس ربات موقع اجرا مرورگری پیدا نمی‌کند.

تغییرات این نسخه

• مسیر نصب مرورگر به پوشه‌ی .pw-browsers داخل خود پروژه منتقل شد. این کار با PLAYWRIGHT_BROWSERS_PATH و قبل از ایمپورت Playwright انجام می‌شود.
• ربات هنگام روشن شدن Chromium را بررسی می‌کند و اگر نصب نباشد، خودش نصبش می‌کند. اولین بار حدود ۱ تا ۲ دقیقه طول می‌کشد و دفعه‌های بعد چند ثانیه.
• اگر وسط کار خطای «Executable doesn't exist» پیش بیاید، ربات مرورگر را دوباره نصب می‌کند و یک بار دیگر امتحان می‌کند.
• برای وقتی که مرورگر هنوز در حال نصب است، پیام خطای مخصوص «مرورگر در حال آماده‌سازی» اضافه شد.

تنظیم Render (یک بار)

1. در Settings، مقدار Build Command را این بگذار:
   pip install -r requirements.txt && python -m playwright install chromium
   از --with-deps استفاده نکن، چون روی Render دسترسی root نداری و build شکست می‌خورد.
2. در Environment این متغیر را اضافه کن:
   PLAYWRIGHT_BROWSERS_PATH = /opt/render/project/src/.pw-browsers
   با این متغیر، مرورگری که در build نصب می‌شود همان‌جایی می‌رود که ربات دنبالش می‌گردد. اگر این مرحله را انجام ندهی هم ربات کار می‌کند، ولی بعد از هر ری‌استارت مرورگر را از نو دانلود می‌کند.
3. گزینه‌ی Manual Deploy و بعد Clear build cache & deploy را بزن.

کد کامل bot.py

# -*- coding: utf-8 -*-
"""
╔══════════════════════════════════════════════════════════════════╗
║  ربات پایش ظرفیت آزمون NAATI CCL (فارسی)  |  تک‌فایل ماژولار        ║
╚══════════════════════════════════════════════════════════════════╝

فهرست بخش‌ها:
 [SECTION 1]  ایمپورت‌ها و مسیر مرورگر
 [SECTION 2]  تنظیمات و متغیرهای محیطی
 [SECTION 3]  آبجکت‌های اصلی
 [SECTION 4]  وب‌سرور Flask
 [SECTION 5]  ابزار تاریخ
 [SECTION 6]  دیتابیس
 [SECTION 7]  نصب خودکار مرورگر + اسکرپر NAATI
 [SECTION 8]  متن‌ها و کیبوردها
 [SECTION 9]  هندلرهای کاربر
 [SECTION 10] پنل ادمین
 [SECTION 11] موتور پایش دوره‌ای
 [SECTION 12] هندلر خطای عمومی
 [SECTION 13] نقطه شروع برنامه
"""

# ══════════════════════════════════════════════════════════════════
# [SECTION 1] ایمپورت‌ها و مسیر مرورگر
#   مسیر مرورگر باید قبل از ایمپورت Playwright تنظیم شود.
#   Render فقط پوشه‌ی پروژه را در زمان اجرا نگه می‌دارد.
# ══════════════════════════════════════════════════════════════════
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
logging.info(f"PLAYWRIGHT_BROWSERS_PATH = {os.environ['PLAYWRIGHT_BROWSERS_PATH']}")

# ══════════════════════════════════════════════════════════════════
# [SECTION 2] تنظیمات و متغیرهای محیطی
# ══════════════════════════════════════════════════════════════════
BOT_TOKEN      = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
DB_PATH        = os.environ.get("DB_PATH", "monitors.db")
PORT           = int(os.environ.get("PORT", "10000"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))

NAATI_URL         = "https://www.naati.com.au/test-date/"
TEST_LABEL        = "Credentialed Community Language Test"
LANGUAGE_LABEL    = "Persian"
SCRAPE_TIMEOUT_MS = 45_000
INSTALL_TIMEOUT   = 600  # حداکثر زمان نصب مرورگر (ثانیه)

MAX_WATCHED_DATES  = 4
MAX_LIST_ITEMS     = 30
ERROR_LIMIT        = 15
ERROR_WINDOW       = 3600
SESSION_TTL        = 900
MAX_ADMIN_ATTEMPTS = 3

# کش نتیجه‌ی اسکرپ برای جلوگیری از فشار روی سایت
_scrape_cache: dict = {"ts": 0.0, "items": None}
CACHE_TTL = 60  # ثانیه

CHANNEL_USERNAME = "@free_naati"
CHANNEL_LINK     = "https://t.me/free_naati"

_missing = [k for k, v in {"BOT_TOKEN": BOT_TOKEN, "ADMIN_PASSWORD": ADMIN_PASSWORD}.items() if not v]
if _missing:
    raise RuntimeError(f"Environment variable(s) not set: {', '.join(_missing)}")

# ══════════════════════════════════════════════════════════════════
# [SECTION 3] آبجکت‌های اصلی
# ══════════════════════════════════════════════════════════════════
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp  = Dispatcher(storage=MemoryStorage())

background_tasks: set = set()
sessions: dict = {}
scrape_lock  = asyncio.Lock()
install_lock = asyncio.Lock()
_browser_installed = False

def esc(value):
    return html.escape(str(value))

def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)

class AdminStates(StatesGroup):
    waiting_password  = State()
    waiting_broadcast = State()

# ══════════════════════════════════════════════════════════════════
# [SECTION 4] وب‌سرور Flask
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
PERSIAN_MONTHS   = [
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
    local   = dt.astimezone(ZoneInfo("Asia/Tehran"))
    jd      = jdatetime.date.fromgregorian(date=local.date())
    weekday = PERSIAN_WEEKDAYS[local.weekday()]
    return f"{weekday} {jd.day} {PERSIAN_MONTHS[jd.month - 1]} {jd.year} - ساعت {local:%H:%M} (تهران)"

# ══════════════════════════════════════════════════════════════════
# [SECTION 6] دیتابیس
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
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM admins WHERE user_id = ? AND is_admin = 1 AND is_blocked = 0", (user_id,)
        ).fetchone()
    return bool(row)

def is_blocked_admin(user_id):
    with db() as conn:
        row = conn.execute("SELECT is_blocked FROM admins WHERE user_id = ?", (user_id,)).fetchone()
    return bool(row and row[0])

def check_admin_password(user_id, password):
    with db() as conn:
        row    = conn.execute("SELECT failed_attempts FROM admins WHERE user_id = ?", (user_id,)).fetchone()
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

# ---------- پایش‌ها ----------
def _row_to_monitor(chat_id, row):
    return {
        "chat_id": chat_id,
        "mode":    row[0],
        "dates":   json.loads(row[1]),
        "known":   json.loads(row[2]),
    }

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
            "INSERT OR REPLACE INTO monitors "
            "(chat_id, mode, dates_json, known_json, error_count, first_error_at) "
            "VALUES (?, ?, ?, ?, 0, 0)",
            (chat_id, mode,
             json.dumps(dates, ensure_ascii=False),
             json.dumps(known,  ensure_ascii=False)),
        )
        conn.commit()

def update_monitor(chat_id, dates, known):
    with db() as conn:
        conn.execute(
            "UPDATE monitors SET dates_json = ?, known_json = ? WHERE chat_id = ?",
            (json.dumps(dates, ensure_ascii=False),
             json.dumps(known,  ensure_ascii=False),
             chat_id),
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
    """پایش حذف نمی‌شود؛ فقط خطا ثبت و در صورت عبور از حد True برمی‌گرداند."""
    now = time.time()
    with db() as conn:
        row = conn.execute(
            "SELECT error_count, first_error_at FROM monitors WHERE chat_id = ?", (chat_id,)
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

# ══════════════════════════════════════════════════════════════════
# [SECTION 7] نصب خودکار مرورگر + اسکرپر NAATI (Playwright)
# ══════════════════════════════════════════════════════════════════
class ScrapeError(Exception):
    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind   = kind
        self.detail = str(detail)[:200]

SCRAPE_ERROR_HINTS = {
    "timeout":   "سایت NAATI در زمان مقرر پاسخ نداد.",
    "network":   "ارتباط با مرورگر یا سایت NAATI برقرار نشد.",
    "structure": "ساختار صفحه‌ی NAATI تغییر کرده یا جدول تاریخ‌ها خالی است.",
    "browser":   "مرورگر سرور در حال آماده‌سازی است. چند دقیقه‌ی دیگر دوباره تلاش کنید.",
    "unknown":   "خطای نامشخص در دریافت اطلاعات.",
}

async def ensure_browser_installed(force=False):
    """
    اگر Chromium نصب نباشد، با همان نسخه‌ی Playwright نصبش می‌کند.
    اگر از قبل نصب باشد، دستور در چند ثانیه تمام می‌شود.
    """
    global _browser_installed
    async with install_lock:
        if _browser_installed and not force:
            return True
        logging.info("Installing / verifying Playwright Chromium ...")
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "playwright", "install", "chromium",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except Exception as err:
            logging.error(f"could not start playwright install: {err}")
            return False

        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=INSTALL_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            logging.error("playwright install timed out")
            return False

        tail = (out or b"").decode("utf-8", "ignore")[-800:]
        if proc.returncode == 0:
            _browser_installed = True
            logging.info("Chromium is ready.")
            return True
        logging.error(f"playwright install failed (code {proc.returncode}): {tail}")
        return False

class BrowserManager:
    def __init__(self):
        self._pw      = None
        self._browser = None

    async def _launch(self):
        return await self._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )

    async def get(self):
        if self._browser and self._browser.is_connected():
            return self._browser
        if self._pw is None:
            self._pw = await async_playwright().start()
        try:
            self._browser = await self._launch()
        except PlaywrightError as err:
            if "Executable doesn't exist" not in str(err):
                raise
            logging.warning("Chromium missing; installing now ...")
            ok = await ensure_browser_installed(force=True)
            if not ok:
                raise ScrapeError("browser", "نصب مرورگر ناموفق بود") from err
            self._browser = await self._launch()
        return self._browser

    async def close(self):
        try:
            if self._browser:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass

browser_mgr = BrowserManager()

def _make_key(it):
    """کلید یکتا از مکان + تاریخ تا تداخل شهرها برطرف شود."""
    return f"{it['location']}|{it['date']}"

async def fetch_naati_dates():
    global _scrape_cache
    now = time.time()
    if _scrape_cache["items"] and now - _scrape_cache["ts"] < CACHE_TTL:
        return _scrape_cache["items"]

    async with scrape_lock:
        now = time.time()
        if _scrape_cache["items"] and now - _scrape_cache["ts"] < CACHE_TTL:
            return _scrape_cache["items"]

        try:
            browser = await browser_mgr.get()
            context = await browser.new_context()
        except ScrapeError:
            raise
        except Exception as err:
            raise ScrapeError("network", err) from err

        try:
            page = await context.new_page()
            await page.goto(NAATI_URL, wait_until="domcontentloaded", timeout=SCRAPE_TIMEOUT_MS)

            selects = page.locator("select")
            await selects.nth(0).wait_for(timeout=15_000)
            await selects.nth(0).select_option(label=TEST_LABEL)
            await page.wait_for_timeout(1000)
            await selects.nth(1).select_option(label=LANGUAGE_LABEL)

            await page.wait_for_selector("table tbody tr", timeout=20_000)
            await page.wait_for_timeout(1500)

            items = []
            for row in await page.query_selector_all("table tbody tr"):
                cells = await row.query_selector_all("td")
                if len(cells) < 5:
                    continue
                texts = [(await cell.inner_text()).strip() for cell in cells[:5]]
                items.append({
                    "location": texts[2],
                    "date":     re.sub(r"\s+", " ", texts[3]),
                    "seats":    texts[4],
                })

            if not items:
                raise ScrapeError("structure", "جدول تاریخ‌ها خالی بود")

            _scrape_cache = {"ts": time.time(), "items": items}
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
            try:
                await context.close()
            except Exception:
                pass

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
    "در این کانال تمامی مطالب رایگان و به‌صورت جامع قرار داده شده است.\n"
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
        lines.append(
            f"{i}. 📍 {esc(it['location'])} | 📅 {esc(it['date'])} | 💺 {esc(it['seats'])}"
        )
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
        "با هر بار زدن، تاریخ تیک می‌خورد یا برداشته می‌شود. "
        "در آخر دکمه‌ی «ثبت پایش» را بزنید."
    )

def picker_kb(session):
    rows     = []
    selected = session["selected"]
    for i, it in enumerate(session["items"][:MAX_LIST_ITEMS]):
        label = f"{i + 1}. {it['location']} | {it['date']} | 💺 {it['seats']}"
        if session["mode"] == "single":
            rows.append([btn(label, f"pick:{i}")])
        else:
            mark = "✅ " if i in selected else "▫️ "
            rows.append([btn(mark + label, f"tog:{i}")])
    if session["mode"] == "multi":
        n = len(selected)
        rows.append(
            [btn(f"💾 ثبت پایش ({n} تاریخ)", "save")]
            if n else
            [btn("💾 ابتدا یک تاریخ انتخاب کنید", "noop")]
        )
    rows.append([btn("🏠 منوی اصلی", "home")])
    return kb(rows)

def format_status(monitor):
    if not monitor:
        return "ℹ️ شما در حال حاضر هیچ پایش فعالی ندارید."
    title = (
        "🎯 <b>پایش تکی فعال است</b>"
        if monitor["mode"] == "single"
        else "📌 <b>پایش چندتایی فعال است</b>"
    )
    blocks = []
    for key, seats in monitor["dates"].items():
        location, date = key.split("|", 1) if "|" in key else ("", key)
        head = f"📍 {esc(location)}\n" if location else ""
        blocks.append(
            f"{head}📅 <b>{esc(date)}</b>\n"
            f"⏰ {esc(to_tehran_label(date))}\n"
            f"💺 آخرین ظرفیت: {esc(seats)}"
        )
    return (
        f"{title}\n\n"
        + "\n\n".join(blocks)
        + "\n\n🔔 هشدار در صورت تغییر ظرفیت یا باز شدن تاریخ جدید."
    )

def admin_panel_kb():
    return kb([
        [btn("📊 آمار و لیست کاربران",        "adm:stats")],
        [btn("👥 لیست کاربران (فایل)",         "adm:users_file")],
        [btn("📢 ارسال نوتیفیکیشن همگانی",     "adm:broadcast")],
        [btn("🗑 پاکسازی همه‌ی پایش‌ها",       "adm:clear")],
        [btn("🚪 خروج از پنل",                 "adm:exit")],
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
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as err:
        if "not modified" not in str(err).lower():
            await message.answer(text, reply_markup=markup)
    except Exception:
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
    chat_id  = cq.message.chat.id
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
    session["mode"]     = cq.data.split(":", 1)[1]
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
    dates = {_make_key(it): it["seats"] for it in chosen}
    known = [_make_key(it) for it in session["items"]]
    await asyncio.to_thread(save_monitor, chat_id, mode, dates, known)
    sessions.pop(chat_id, None)

    blocks = []
    for it in chosen:
        blocks.append(
            f"📍 {esc(it['location'])}\n"
            f"📅 <b>{esc(it['date'])}</b>\n"
            f"⏰ {esc(to_tehran_label(it['date']))}\n"
            f"💺 ظرفیت فعلی: {esc(it['seats'])}"
        )
    text = (
        "✅ <b>پایش با موفقیت فعال شد!</b>\n\n"
        + "\n\n".join(blocks)
        + "\n\n🔔 هر تغییر ظرفیت یا باز شدن تاریخ جدید، بلافاصله برایتان ارسال می‌شود."
    )
    await show(cq.message, text, back_kb())

# ══════════════════════════════════════════════════════════════════
# [SECTION 10] پنل ادمین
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

async def _admin_guard(cq: CallbackQuery):
    if not await asyncio.to_thread(is_admin, cq.from_user.id):
        await cq.answer("دسترسی ندارید.", show_alert=True)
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
    recent      = await asyncio.to_thread(list_users, 20)
    monitors    = await asyncio.to_thread(monitor_rows)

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
    lines = [
        f"{i}. {uid} | @{username or '-'} | {full_name or '-'} | {joined}"
        for i, (uid, username, full_name, joined) in enumerate(rows, 1)
    ]
    content = f"لیست کاربران (کل: {len(rows)})\n\n" + "\n".join(lines)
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
            [btn("🔙 انصراف",       "adm:panel")],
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
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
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

# ══════════════════════════════════════════════════════════════════
# [SECTION 11] موتور پایش دوره‌ای
# ══════════════════════════════════════════════════════════════════
def build_alert_text(changes, new_items):
    parts = ["🔔 <b>تغییر در پایش شما</b>"]
    for key, old, new in changes:
        location, date = key.split("|", 1) if "|" in key else ("", key)
        head = f"📍 {esc(location)}\n" if location else ""
        parts.append(
            f"{head}📅 <b>{esc(date)}</b>\n"
            f"⏰ {esc(to_tehran_label(date))}\n"
            f"💺 {esc(old)} ⬅️ <b>{esc(new)}</b>"
        )
    if new_items:
        parts.append("🆕 <b>تاریخ‌های جدید در سایت:</b>")
        for it in new_items[:10]:
            parts.append(
                f"• 📍 {esc(it['location'])} | {esc(it['date'])} "
                f"| 💺 {esc(it['seats'])}\n  ⏰ {esc(to_tehran_label(it['date']))}"
            )
    return "\n\n".join(parts)

async def process_monitor(monitor, current):
    chat_id = monitor["chat_id"]
    dates   = dict(monitor["dates"])
    changes = []
    for key, old_seats in dates.items():
        if key in current and current[key]["seats"] != old_seats:
            changes.append((key, old_seats, current[key]["seats"]))
            dates[key] = current[key]["seats"]

    known     = set(monitor["known"])
    new_items = [it for k, it in current.items() if k not in known]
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
            over_limit = await asyncio.to_thread(register_error, m["chat_id"])
            if over_limit:
                logging.warning(f"monitor {m['chat_id']} exceeded error limit but kept alive")
        return

    current = {_make_key(it): it for it in items}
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
def _start_task(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task

async def main():
    init_db()
    threading.Thread(target=run_flask, daemon=True).start()
    logging.info("Flask health server started.")

    await bot.delete_webhook(drop_pending_updates=True)

    # نصب/بررسی مرورگر در پس‌زمینه؛ ربات همزمان به پیام‌ها جواب می‌دهد
    _start_task(ensure_browser_installed())
    _start_task(monitor_loop())

    try:
        await dp.start_polling(bot)
    finally:
        await browser_mgr.close()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
