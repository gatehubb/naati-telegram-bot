import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault(
    "PLAYWRIGHT_BROWSERS_PATH",
    os.path.join(BASE_DIR, ".pw-browsers"),
)

import asyncio
import html
import json
import logging
import re
import secrets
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
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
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

# ══════════════════════════════════════════════════════════════════
# لاگینگ
# ══════════════════════════════════════════════════════════════════
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logging.getLogger("werkzeug").setLevel(logging.ERROR)

# ══════════════════════════════════════════════════════════════════
# تنظیمات و متغیرهای محیطی
# ══════════════════════════════════════════════════════════════════
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()

RENDER_DISK_PATH = os.environ.get("RENDER_DISK_PATH", "").strip()

DEFAULT_DB_PATH = (
    os.path.join(RENDER_DISK_PATH, "monitors.db")
    if RENDER_DISK_PATH
    else os.path.join(BASE_DIR, "monitors.db")
)

DB_PATH = os.environ.get("DB_PATH", DEFAULT_DB_PATH).strip()

PORT = int(os.environ.get("PORT", "10000"))

# فاصله‌ی بررسی سایت بر حسب ثانیه
# مقدار پیش‌فرض: ۳۰۰ ثانیه، یعنی ۵ دقیقه
CHECK_INTERVAL = max(
    60,
    int(os.environ.get("CHECK_INTERVAL", "300")),
)

# اولین پایش چند ثانیه پس از اجرای ربات انجام شود
MONITOR_START_DELAY = max(
    5,
    int(os.environ.get("MONITOR_START_DELAY", "20")),
)

NAATI_URL = "https://www.naati.com.au/test-date/"
TEST_LABEL = "Credentialed Community Language Test"
LANGUAGE_LABEL = "Persian"

GOTO_TIMEOUT_MS = 45_000
SELECT_TIMEOUT_MS = 15_000
TABLE_TIMEOUT_MS = 20_000
INSTALL_TIMEOUT_SECONDS = 600

MAX_WATCHED_DATES = 4
MAX_LIST_ITEMS = 20
MAX_NEW_ITEMS_IN_ALERT = 10
SESSION_TTL = 900
MAX_ADMIN_ATTEMPTS = 3

ERROR_LIMIT = 15
ERROR_WINDOW = 3600

CACHE_TTL = 60

CHANNEL_USERNAME = "@free_naati"
CHANNEL_LINK = "https://t.me/free_naati"

UNAVAILABLE_VALUE = "__UNAVAILABLE__"

_missing_variables = [
    key
    for key, value in {
        "BOT_TOKEN": BOT_TOKEN,
        "ADMIN_PASSWORD": ADMIN_PASSWORD,
    }.items()
    if not value
]

if _missing_variables:
    raise RuntimeError(
        "Environment variable(s) not set: "
        + ", ".join(_missing_variables)
    )

_db_directory = os.path.dirname(os.path.abspath(DB_PATH))
os.makedirs(_db_directory, exist_ok=True)

logging.info("Database path: %s", DB_PATH)
logging.info(
    "Playwright browsers path: %s",
    os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
)
logging.info(
    "Monitoring interval: %s seconds",
    CHECK_INTERVAL,
)

# ══════════════════════════════════════════════════════════════════
# آبجکت‌های اصلی
# ══════════════════════════════════════════════════════════════════
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)

dp = Dispatcher(storage=MemoryStorage())

background_tasks = set()
sessions = {}

scrape_lock = asyncio.Lock()
install_lock = asyncio.Lock()

_scrape_cache = {
    "ts": 0.0,
    "items": None,
}

_browser_installed = False

monitor_runtime = {
    "last_started_at": None,
    "last_success_at": None,
    "last_error": "",
    "last_duration": 0.0,
}

# ══════════════════════════════════════════════════════════════════
# ابزارهای عمومی
# ══════════════════════════════════════════════════════════════════
def esc(value):
    return html.escape(str(value))

def btn(text, callback_data):
    return InlineKeyboardButton(
        text=text,
        callback_data=callback_data,
    )

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)

def now_tehran_text():
    now = datetime.now(ZoneInfo("Asia/Tehran"))
    return now.strftime("%Y-%m-%d %H:%M:%S")

def format_runtime_time(value):
    if not value:
        return "هنوز اجرا نشده"

    return datetime.fromtimestamp(
        value,
        tz=ZoneInfo("Asia/Tehran"),
    ).strftime("%Y-%m-%d %H:%M:%S")

def normalize_space(value):
    return re.sub(r"\s+", " ", str(value).strip())

def start_background_task(coroutine):
    task = asyncio.create_task(coroutine)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task

class AdminStates(StatesGroup):
    waiting_password = State()
    waiting_broadcast = State()

# ══════════════════════════════════════════════════════════════════
# وب‌سرور Flask برای UptimeRobot و Render
# ══════════════════════════════════════════════════════════════════
flask_app = Flask(__name__)

@flask_app.route("/")
def health_check():
    return {
        "status": "ok",
        "service": "NAATI Monitor Bot",
        "check_interval_seconds": CHECK_INTERVAL,
        "last_monitor_started": monitor_runtime["last_started_at"],
        "last_monitor_success": monitor_runtime["last_success_at"],
    }, 200

@flask_app.route("/health")
def detailed_health_check():
    return {
        "status": "ok",
        "database": DB_PATH,
        "check_interval_seconds": CHECK_INTERVAL,
        "last_started_at": monitor_runtime["last_started_at"],
        "last_success_at": monitor_runtime["last_success_at"],
        "last_error": monitor_runtime["last_error"],
        "last_duration": monitor_runtime["last_duration"],
    }, 200

def run_flask():
    flask_app.run(
        host="0.0.0.0",
        port=PORT,
        use_reloader=False,
    )

# ══════════════════════════════════════════════════════════════════
# تبدیل تاریخ سیدنی به تهران و شمسی
# ══════════════════════════════════════════════════════════════════
PERSIAN_WEEKDAYS = [
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنج‌شنبه",
    "جمعه",
    "شنبه",
    "یکشنبه",
]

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
    clean = normalize_space(raw).upper()

    for date_format in SYDNEY_DATE_FORMATS:
        try:
            parsed = datetime.strptime(clean, date_format)
            return parsed.replace(
                tzinfo=ZoneInfo("Australia/Sydney"),
            )
        except ValueError:
            continue

    return None

def convert_sydney_str_to_tehran_info(sydney_date_str):
    parsed = parse_sydney(sydney_date_str)

    if not parsed:
        logging.warning(
            "Could not parse Sydney date: %s",
            sydney_date_str,
        )
        return "ساعت تهران نامشخص"

    local = parsed.astimezone(
        ZoneInfo("Asia/Tehran"),
    )

    jalali_date = jdatetime.date.fromgregorian(
        date=local.date(),
    )

    weekday_name = PERSIAN_WEEKDAYS[local.weekday()]
    month_name = PERSIAN_MONTHS[jalali_date.month - 1]

    return (
        f"{weekday_name} "
        f"{jalali_date.day} "
        f"{month_name} "
        f"{jalali_date.year} - "
        f"ساعت {local:%H:%M} (تهران)"
    )

# ══════════════════════════════════════════════════════════════════
# دیتابیس
# ══════════════════════════════════════════════════════════════════
def db():
    connection = sqlite3.connect(
        DB_PATH,
        timeout=30,
    )

    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA busy_timeout=30000")

    return closing(connection)

def table_columns(connection, table_name):
    rows = connection.execute(
        f"PRAGMA table_info({table_name})"
    ).fetchall()

    return {row[1] for row in rows}

def table_exists(connection, table_name):
    row = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = ?
        """,
        (table_name,),
    ).fetchone()

    return bool(row)

def create_monitors_table(connection):
    connection.execute(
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

def migrate_old_monitors_table(connection):
    required_columns = {
        "chat_id",
        "mode",
        "dates_json",
        "known_json",
        "error_count",
        "first_error_at",
    }

    if not table_exists(connection, "monitors"):
        create_monitors_table(connection)
        return

    existing_columns = table_columns(
        connection,
        "monitors",
    )

    if required_columns.issubset(existing_columns):
        return

    backup_table_name = (
        "monitors_legacy_"
        + str(int(time.time()))
    )

    logging.warning(
        "Old monitors table detected. Renaming to %s",
        backup_table_name,
    )

    connection.execute(
        f"ALTER TABLE monitors RENAME TO {backup_table_name}"
    )

    create_monitors_table(connection)

def init_db():
    with db() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                full_name  TEXT,
                joined_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS admins (
                user_id         INTEGER PRIMARY KEY,
                failed_attempts INTEGER DEFAULT 0,
                is_blocked      INTEGER DEFAULT 0,
                is_admin        INTEGER DEFAULT 0
            )
            """
        )

        migrate_old_monitors_table(connection)
        connection.commit()

def register_user(user):
    if not user:
        return

    with db() as connection:
        connection.execute(
            """
            INSERT INTO users (
                user_id,
                username,
                full_name
            )
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name
            """,
            (
                user.id,
                user.username or "",
                user.full_name or "",
            ),
        )

        connection.commit()

def count_users():
    with db() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

def list_users(limit=None):
    sql = """
        SELECT
            user_id,
            username,
            full_name,
            joined_at
        FROM users
        ORDER BY joined_at DESC
    """

    with db() as connection:
        if limit:
            return connection.execute(
                sql + " LIMIT ?",
                (limit,),
            ).fetchall()

        return connection.execute(sql).fetchall()

def all_user_ids():
    with db() as connection:
        rows = connection.execute(
            "SELECT user_id FROM users"
        ).fetchall()

    return [row[0] for row in rows]

def is_admin(user_id):
    with db() as connection:
        row = connection.execute(
            """
            SELECT 1
            FROM admins
            WHERE
                user_id = ?
                AND is_admin = 1
                AND is_blocked = 0
            """,
            (user_id,),
        ).fetchone()

    return bool(row)

def is_blocked_admin(user_id):
    with db() as connection:
        row = connection.execute(
            """
            SELECT is_blocked
            FROM admins
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    return bool(row and row[0])

def check_admin_password(user_id, password):
    with db() as connection:
        row = connection.execute(
            """
            SELECT failed_attempts
            FROM admins
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

        failed_attempts = row[0] if row else 0

        password_is_correct = secrets.compare_digest(
            password,
            ADMIN_PASSWORD,
        )

        if password_is_correct:
            connection.execute(
                """
                INSERT OR REPLACE INTO admins (
                    user_id,
                    failed_attempts,
                    is_blocked,
                    is_admin
                )
                VALUES (?, 0, 0, 1)
                """,
                (user_id,),
            )

            connection.commit()
            return True

        failed_attempts += 1

        is_blocked = (
            1
            if failed_attempts >= MAX_ADMIN_ATTEMPTS
            else 0
        )

        connection.execute(
            """
            INSERT OR REPLACE INTO admins (
                user_id,
                failed_attempts,
                is_blocked,
                is_admin
            )
            VALUES (?, ?, ?, 0)
            """,
            (
                user_id,
                failed_attempts,
                is_blocked,
            ),
        )

        connection.commit()
        return False

def admin_attempts_left(user_id):
    with db() as connection:
        row = connection.execute(
            """
            SELECT failed_attempts
            FROM admins
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    used_attempts = row[0] if row else 0
    return max(0, MAX_ADMIN_ATTEMPTS - used_attempts)

def row_to_monitor(chat_id, row):
    try:
        dates = json.loads(row[1])
    except (TypeError, json.JSONDecodeError):
        dates = {}

    try:
        known = json.loads(row[2])
    except (TypeError, json.JSONDecodeError):
        known = []

    return {
        "chat_id": chat_id,
        "mode": row[0],
        "dates": dates,
        "known": known,
    }

def get_monitor(chat_id):
    with db() as connection:
        row = connection.execute(
            """
            SELECT
                mode,
                dates_json,
                known_json
            FROM monitors
            WHERE chat_id = ?
            """,
            (chat_id,),
        ).fetchone()

    if not row:
        return None

    return row_to_monitor(chat_id, row)

def list_monitors():
    with db() as connection:
        rows = connection.execute(
            """
            SELECT
                chat_id,
                mode,
                dates_json,
                known_json
            FROM monitors
            """
        ).fetchall()

    return [
        row_to_monitor(row[0], row[1:])
        for row in rows
    ]

def save_monitor(chat_id, mode, dates, known):
    with db() as connection:
        connection.execute(
            """
            INSERT OR REPLACE INTO monitors (
                chat_id,
                mode,
                dates_json,
                known_json,
                error_count,
                first_error_at
            )
            VALUES (?, ?, ?, ?, 0, 0)
            """,
            (
                chat_id,
                mode,
                json.dumps(
                    dates,
                    ensure_ascii=False,
                ),
                json.dumps(
                    known,
                    ensure_ascii=False,
                ),
            ),
        )

        connection.commit()

def update_monitor(chat_id, dates, known):
    with db() as connection:
        connection.execute(
            """
            UPDATE monitors
            SET
                dates_json = ?,
                known_json = ?
            WHERE chat_id = ?
            """,
            (
                json.dumps(
                    dates,
                    ensure_ascii=False,
                ),
                json.dumps(
                    known,
                    ensure_ascii=False,
                ),
                chat_id,
            ),
        )

        connection.commit()

def delete_monitor(chat_id):
    with db() as connection:
        connection.execute(
            """
            DELETE FROM monitors
            WHERE chat_id = ?
            """,
            (chat_id,),
        )

        connection.commit()

def clear_all_monitors():
    with db() as connection:
        connection.execute(
            "DELETE FROM monitors"
        )
        connection.commit()

def monitor_rows():
    with db() as connection:
        return connection.execute(
            """
            SELECT
                chat_id,
                mode,
                dates_json
            FROM monitors
            """
        ).fetchall()

def reset_errors(chat_id):
    with db() as connection:
        connection.execute(
            """
            UPDATE monitors
            SET
                error_count = 0,
                first_error_at = 0
            WHERE chat_id = ?
            """,
            (chat_id,),
        )

        connection.commit()

def register_error(chat_id):
    now = time.time()

    with db() as connection:
        row = connection.execute(
            """
            SELECT
                error_count,
                first_error_at
            FROM monitors
            WHERE chat_id = ?
            """,
            (chat_id,),
        ).fetchone()

        if not row:
            return False

        error_count = row[0] or 0
        first_error_at = row[1] or 0

        if (
            not first_error_at
            or now - first_error_at > ERROR_WINDOW
        ):
            error_count = 0
            first_error_at = now

        error_count += 1

        connection.execute(
            """
            UPDATE monitors
            SET
                error_count = ?,
                first_error_at = ?
            WHERE chat_id = ?
            """,
            (
                error_count,
                first_error_at,
                chat_id,
            ),
        )

        connection.commit()

    return error_count >= ERROR_LIMIT

# ══════════════════════════════════════════════════════════════════
# خطاهای اسکرپر
# ══════════════════════════════════════════════════════════════════
class ScrapeError(Exception):
    def __init__(self, kind, detail):
        super().__init__(str(detail))
        self.kind = kind
        self.detail = str(detail)[:500]

class BrowserExecutableMissing(Exception):
    pass

SCRAPE_ERROR_HINTS = {
    "timeout": "سایت NAATI در زمان مقرر پاسخ نداد.",
    "network": "ارتباط با مرورگر یا سایت NAATI برقرار نشد.",
    "structure": (
        "ساختار صفحه‌ی NAATI تغییر کرده یا "
        "جدول تاریخ‌ها خالی است."
    ),
    "browser": (
        "مرورگر سرور آماده نیست یا نصب Chromium "
        "با خطا مواجه شده است."
    ),
    "unknown": "خطای نامشخص در دریافت اطلاعات.",
}

# ══════════════════════════════════════════════════════════════════
# نمایش مرحله‌به‌مرحله روند بررسی سایت
# ══════════════════════════════════════════════════════════════════
class StatusTracker:
    def __init__(self, message):
        self.message = message
        self.steps = []

    async def render(self):
        full_text = (
            "⚙️ <b>وضعیت پردازش:</b>\n"
            "<i>"
            "این عملیات ممکن است حدود ۱ دقیقه زمان ببرد، "
            "لطفاً منتظر بمانید..."
            "</i>\n\n"
            + "\n".join(self.steps)
        )

        try:
            await self.message.edit_text(full_text)
        except TelegramBadRequest as error:
            if "not modified" not in str(error).lower():
                logging.warning(
                    "Could not update status message: %s",
                    error,
                )
        except Exception as error:
            logging.warning(
                "Could not update status message: %s",
                error,
            )

    async def start(self, step_text):
        self.steps.append(f"⏳ {step_text}")
        await self.render()

    async def success(self, step_text):
        if self.steps:
            self.steps[-1] = f"✅ {step_text}"
        else:
            self.steps.append(f"✅ {step_text}")

        await self.render()

    async def fail_current(self, error_message):
        if self.steps:
            current_step = self.steps[-1]
            current_step = re.sub(
                r"^[⏳✅❌]\s*",
                "",
                current_step,
            )
            self.steps[-1] = f"❌ {current_step}"
        else:
            self.steps.append("❌ پردازش اطلاعات")

        safe_error = esc(
            str(error_message)[:250]
        )

        self.steps.append(
            "\n⚠️ <b>علت خطا:</b>\n"
            f"<code>{safe_error}</code>"
        )

        await self.render()

    async def reset(self):
        self.steps = []
        await self.render()

    async def delete(self):
        try:
            await self.message.delete()
        except Exception:
            pass

# ══════════════════════════════════════════════════════════════════
# نصب و بررسی Chromium
# ══════════════════════════════════════════════════════════════════
async def ensure_browser_installed(force=False):
    global _browser_installed

    async with install_lock:
        if _browser_installed and not force:
            return True

        logging.info(
            "Installing or verifying Playwright Chromium..."
        )

        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "playwright",
                "install",
                "chromium",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except Exception as error:
            logging.error(
                "Could not start Chromium installation: %s",
                error,
            )
            return False

        try:
            output, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=INSTALL_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            try:
                process.kill()
            except Exception:
                pass

            logging.error(
                "Chromium installation timed out."
            )
            return False

        output_text = (
            output or b""
        ).decode(
            "utf-8",
            errors="ignore",
        )

        if process.returncode == 0:
            _browser_installed = True
            logging.info("Chromium is ready.")
            return True

        logging.error(
            "Chromium installation failed with code %s: %s",
            process.returncode,
            output_text[-1500:],
        )

        return False

def executable_missing(error):
    error_text = str(error).lower()

    return (
        "executable doesn't exist" in error_text
        or "executable does not exist" in error_text
        or "browser was not found" in error_text
    )

# ══════════════════════════════════════════════════════════════════
# ابزار کلید یکتای تاریخ و مکان
# ══════════════════════════════════════════════════════════════════
def make_key(item):
    location = normalize_space(
        item.get("location", "")
    )
    date = normalize_space(
        item.get("date", "")
    )

    return f"{location}|{date}"

def split_key(key):
    key = str(key)

    if "|" in key:
        location, date = key.split("|", 1)
        return location, date

    return "", key

def find_current_item(stored_key, current):
    if stored_key in current:
        return stored_key, current[stored_key]

    stored_location, stored_date = split_key(
        stored_key
    )

    possible_matches = []

    for current_key, current_item in current.items():
        current_location, current_date = split_key(
            current_key
        )

        if stored_location:
            if (
                current_location == stored_location
                and current_date == stored_date
            ):
                possible_matches.append(
                    (current_key, current_item)
                )
        elif current_date == stored_date:
            possible_matches.append(
                (current_key, current_item)
            )

    if len(possible_matches) == 1:
        return possible_matches[0]

    return None, None

def item_was_known(item, known_keys):
    item_key = make_key(item)
    item_date = normalize_space(
        item.get("date", "")
    )

    return (
        item_key in known_keys
        or item_date in known_keys
    )

# ══════════════════════════════════════════════════════════════════
# اسکرپر سایت NAATI
# ══════════════════════════════════════════════════════════════════
async def scrape_naati_once(tracker=None):
    if tracker:
        await tracker.start(
            "شروع فرآیند بررسی سایت ناتی"
        )

    browser = None
    context = None

    try:
        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-extensions",
                    ],
                )
            except PlaywrightError as error:
                if executable_missing(error):
                    raise BrowserExecutableMissing(
                        str(error)
                    ) from error

                raise

            context = await browser.new_context(
                locale="en-AU",
            )

            page = await context.new_page()

            if tracker:
                await tracker.success(
                    "شروع فرآیند بررسی سایت ناتی"
                )
                await tracker.start(
                    "شروع پردازش"
                )

            try:
                await page.goto(
                    NAATI_URL,
                    wait_until="networkidle",
                    timeout=GOTO_TIMEOUT_MS,
                )
            except PlaywrightTimeout:
                logging.warning(
                    "networkidle timed out; retrying with domcontentloaded"
                )

                await page.goto(
                    NAATI_URL,
                    wait_until="domcontentloaded",
                    timeout=GOTO_TIMEOUT_MS,
                )

                await page.wait_for_timeout(3000)

            if tracker:
                await tracker.success(
                    "شروع پردازش"
                )
                await tracker.start(
                    "پردازش ظرفیت‌ها"
                )

            selects = page.locator("select")

            await selects.nth(0).wait_for(
                timeout=SELECT_TIMEOUT_MS
            )

            select_count = await selects.count()

            if select_count < 2:
                raise ScrapeError(
                    "structure",
                    "دو فهرست نوع آزمون و زبان در صفحه پیدا نشد.",
                )

            await selects.nth(0).select_option(
                label=TEST_LABEL
            )

            await page.wait_for_timeout(1000)

            if tracker:
                await tracker.success(
                    "پردازش ظرفیت‌ها"
                )
                await tracker.start(
                    "تبدیل تاریخ و فارسی‌سازی ظرفیت‌ها"
                )

            await selects.nth(1).select_option(
                label=LANGUAGE_LABEL
            )

            await page.wait_for_timeout(1500)

            if tracker:
                await tracker.success(
                    "تبدیل تاریخ و فارسی‌سازی ظرفیت‌ها"
                )
                await tracker.start(
                    "آماده‌سازی نتایج جهت نمایش"
                )

            await page.wait_for_selector(
                "table tbody tr",
                timeout=TABLE_TIMEOUT_MS,
            )

            rows = await page.query_selector_all(
                "table tbody tr"
            )

            all_dates = []

            for row in rows:
                cells = await row.query_selector_all("td")

                if len(cells) < 5:
                    continue

                test_type = normalize_space(
                    await cells[0].inner_text()
                )

                language = normalize_space(
                    await cells[1].inner_text()
                )

                location = normalize_space(
                    await cells[2].inner_text()
                )

                raw_date = normalize_space(
                    await cells[3].inner_text()
                )

                seats = normalize_space(
                    await cells[4].inner_text()
                )

                if not raw_date:
                    continue

                if (
                    test_type
                    and TEST_LABEL.lower()
                    not in test_type.lower()
                ):
                    continue

                if (
                    language
                    and LANGUAGE_LABEL.lower()
                    not in language.lower()
                ):
                    continue

                all_dates.append(
                    {
                        "test_type": test_type,
                        "language": language,
                        "location": location,
                        "date": raw_date,
                        "seats": seats,
                    }
                )

            if not all_dates:
                raise ScrapeError(
                    "structure",
                    "هیچ تاریخ معتبری برای آزمون فارسی پیدا نشد.",
                )

            unique_items = {}

            for item in all_dates:
                unique_items[make_key(item)] = item

            final_items = list(
                unique_items.values()
            )

            if tracker:
                await tracker.success(
                    "آماده‌سازی نتایج جهت نمایش"
                )

            return final_items

    except BrowserExecutableMissing:
        raise

    except ScrapeError:
        raise

    except PlaywrightTimeout as error:
        if tracker:
            await tracker.fail_current(error)

        raise ScrapeError(
            "timeout",
            error,
        ) from error

    except PlaywrightError as error:
        if tracker:
            await tracker.fail_current(error)

        raise ScrapeError(
            "network",
            error,
        ) from error

    except Exception as error:
        if tracker:
            await tracker.fail_current(error)

        logging.exception(
            "Unexpected scraping error"
        )

        raise ScrapeError(
            "unknown",
            error,
        ) from error

    finally:
        if context:
            try:
                await context.close()
            except Exception:
                pass

        if browser:
            try:
                await browser.close()
            except Exception:
                pass

async def fetch_naati_dates(
    tracker=None,
    use_cache=True,
):
    global _scrape_cache

    current_time = time.time()

    if (
        use_cache
        and _scrape_cache["items"]
        and current_time - _scrape_cache["ts"]
        < CACHE_TTL
    ):
        return _scrape_cache["items"]

    async with scrape_lock:
        current_time = time.time()

        if (
            use_cache
            and _scrape_cache["items"]
            and current_time - _scrape_cache["ts"]
            < CACHE_TTL
        ):
            return _scrape_cache["items"]

        try:
            items = await scrape_naati_once(
                tracker
            )

        except BrowserExecutableMissing:
            logging.warning(
                "Chromium executable is missing. Installing..."
            )

            install_result = await ensure_browser_installed(
                force=True
            )

            if not install_result:
                error = ScrapeError(
                    "browser",
                    "نصب Chromium روی سرور ناموفق بود.",
                )

                if tracker:
                    await tracker.fail_current(
                        error.detail
                    )

                raise error

            if tracker:
                await tracker.reset()

            try:
                items = await scrape_naati_once(
                    tracker
                )
            except BrowserExecutableMissing as error:
                scrape_error = ScrapeError(
                    "browser",
                    error,
                )

                if tracker:
                    await tracker.fail_current(
                        scrape_error.detail
                    )

                raise scrape_error from error

        _scrape_cache = {
            "ts": time.time(),
            "items": items,
        }

        return items

def scrape_error_text(error):
    error_hint = SCRAPE_ERROR_HINTS.get(
        error.kind,
        SCRAPE_ERROR_HINTS["unknown"],
    )

    return (
        "❌ <b>خطا در برقراری ارتباط با سایت NAATI</b>\n\n"
        f"{error_hint}\n\n"
        "⚠️ <b>جزئیات خطا:</b>\n"
        f"<code>{esc(error.detail[:250])}</code>"
    )

# ══════════════════════════════════════════════════════════════════
# متن‌ها
# ══════════════════════════════════════════════════════════════════
MAIN_MENU_TEXT = (
    "🤖 <b>دستیار هوشمند پایش آزمون NAATI CCL</b>\n\n"
    "<b>امکانات ربات:</b>\n"
    "• دریافت زنده تاریخ‌های فعال آزمون فارسی\n"
    "• پایش یک تاریخ خاص همراه با اعلام تاریخ‌های جدید\n"
    "• پایش همزمان چند تاریخ، حداکثر ۴ تاریخ\n"
    "• بررسی خودکار سایت و ارسال هشدار تغییر ظرفیت\n"
    f"• بررسی دوره‌ای هر {CHECK_INTERVAL // 60} دقیقه\n\n"
    "برای شروع روی دکمه‌ی استخراج و انتخاب تاریخ بزنید:"
)

CHANNEL_PROMO = (
    "━━━━━━━━━━━━━━━━━━\n"
    "📢 <a href=\"https://t.me/free_naati\">"
    "<b>@free_naati</b>"
    "</a>\n"
    "<b>تمام متریال رایگان ناتی از صفر تا صد</b>"
)

INITIAL_PROCESSING_TEXT = (
    "⚙️ <b>وضعیت پردازش:</b>\n"
    "<i>"
    "این عملیات ممکن است حدود ۱ دقیقه زمان ببرد، "
    "لطفاً منتظر بمانید..."
    "</i>\n\n"
    "⏳ شروع فرآیند بررسی"
)

# ══════════════════════════════════════════════════════════════════
# کیبوردها
# ══════════════════════════════════════════════════════════════════
async def build_main_menu(chat_id):
    has_monitor = (
        await asyncio.to_thread(
            get_monitor,
            chat_id,
        )
    ) is not None

    rows = []

    if has_monitor:
        rows.append(
            [
                btn(
                    "📊 مشاهده وضعیت پایش فعال",
                    "status",
                )
            ]
        )

        rows.append(
            [
                btn(
                    "⛔ لغو پایش فعلی",
                    "stop",
                )
            ]
        )

    rows.append(
        [
            btn(
                "🔍 استخراج و انتخاب تاریخ از NAATI",
                "list",
            )
        ]
    )

    return kb(rows)

def back_kb():
    return kb(
        [
            [
                btn(
                    "🏠 منوی اصلی",
                    "home",
                )
            ]
        ]
    )

def status_kb():
    return kb(
        [
            [
                btn(
                    "📊 وضعیت پایش من",
                    "status",
                )
            ],
            [
                btn(
                    "🏠 منوی اصلی",
                    "home",
                )
            ],
        ]
    )

def error_retry_kb():
    return kb(
        [
            [
                btn(
                    "🔄 تلاش مجدد بارگذاری درخواست",
                    "list",
                )
            ],
            [
                btn(
                    "🏠 منوی اصلی",
                    "home",
                )
            ],
        ]
    )

def mode_selection_kb():
    return kb(
        [
            [
                btn(
                    "🎯 انتخاب تکی",
                    "mode:single",
                )
            ],
            [
                btn(
                    f"📌 انتخاب چندتایی، حداکثر {MAX_WATCHED_DATES}",
                    "mode:multi",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📢 عضویت در کانال Free Naati",
                    url=CHANNEL_LINK,
                )
            ],
            [
                btn(
                    "🏠 منوی اصلی",
                    "home",
                )
            ],
        ]
    )

def admin_panel_kb():
    return kb(
        [
            [
                btn(
                    "📊 آمار و وضعیت موتور پایش",
                    "adm:stats",
                )
            ],
            [
                btn(
                    "🔔 ارسال اعلان آزمایشی",
                    "adm:test_notification",
                )
            ],
            [
                btn(
                    "👥 لیست کاربران، فایل",
                    "adm:users_file",
                )
            ],
            [
                btn(
                    "📢 ارسال نوتیفیکیشن همگانی",
                    "adm:broadcast",
                )
            ],
            [
                btn(
                    "🗑 پاکسازی همه‌ی پایش‌ها",
                    "adm:clear",
                )
            ],
            [
                btn(
                    "🚪 خروج از پنل",
                    "adm:exit",
                )
            ],
        ]
    )

def admin_back_kb():
    return kb(
        [
            [
                btn(
                    "🔙 بازگشت به پنل",
                    "adm:panel",
                )
            ]
        ]
    )

# ══════════════════════════════════════════════════════════════════
# ساخت متن نتایج
# ══════════════════════════════════════════════════════════════════
def results_text(items):
    lines = [
        "🗓️ <b>تاریخ‌های فعال آزمون CCL فارسی در سایت:</b>",
        "",
    ]

    visible_items = items[:MAX_LIST_ITEMS]

    for index, item in enumerate(
        visible_items,
        start=1,
    ):
        tehran_info = (
            convert_sydney_str_to_tehran_info(
                item["date"]
            )
        )

        lines.extend(
            [
                (
                    f"{index}. "
                    f"📍 {esc(item['location'])} | "
                    f"📅 {esc(item['date'])} | "
                    f"💺 {esc(item['seats'])}"
                ),
                (
                    f"    ⏰ <i>"
                    f"{esc(tehran_info)}"
                    f"</i>"
                ),
                "",
            ]
        )

    if len(items) > MAX_LIST_ITEMS:
        lines.extend(
            [
                (
                    f"… و "
                    f"{len(items) - MAX_LIST_ITEMS} "
                    f"تاریخ دیگر"
                ),
                "",
            ]
        )

    lines.extend(
        [
            "👇 <b>لطفاً نحوه‌ی پایش را مشخص کنید:</b>",
            "",
            CHANNEL_PROMO,
        ]
    )

    return "\n".join(lines)

def picker_text(mode):
    if mode == "single":
        return (
            "🎯 <b>"
            "یک تاریخ را برای پایش تکی انتخاب کنید:"
            "</b>"
        )

    return (
        f"📌 <b>"
        f"حداکثر {MAX_WATCHED_DATES} تاریخ را انتخاب کنید"
        f"</b>\n"
        "با هر بار زدن، تاریخ انتخاب یا حذف می‌شود. "
        "در پایان دکمه‌ی «ثبت پایش» را بزنید."
    )

def picker_kb(session):
    rows = []
    selected = session["selected"]

    visible_items = session["items"][
        :MAX_LIST_ITEMS
    ]

    for index, item in enumerate(visible_items):
        label = (
            f"{index + 1}. "
            f"{item['location']} | "
            f"{item['date']} | "
            f"💺 {item['seats']}"
        )

        if session["mode"] == "single":
            rows.append(
                [
                    btn(
                        label,
                        f"pick:{index}",
                    )
                ]
            )
        else:
            selection_mark = (
                "✅ "
                if index in selected
                else "▫️ "
            )

            rows.append(
                [
                    btn(
                        selection_mark + label,
                        f"tog:{index}",
                    )
                ]
            )

    if session["mode"] == "multi":
        selected_count = len(selected)

        if selected_count:
            rows.append(
                [
                    btn(
                        (
                            f"💾 ثبت پایش "
                            f"({selected_count} تاریخ)"
                        ),
                        "save",
                    )
                ]
            )
        else:
            rows.append(
                [
                    btn(
                        "💾 ابتدا یک تاریخ انتخاب کنید",
                        "noop",
                    )
                ]
            )

    rows.append(
        [
            btn(
                "🏠 منوی اصلی",
                "home",
            )
        ]
    )

    return kb(rows)

def get_session(chat_id):
    session = sessions.get(chat_id)

    if not session:
        return None

    if time.time() - session["ts"] > SESSION_TTL:
        sessions.pop(chat_id, None)
        return None

    return session

def format_seats_status(seats):
    if seats == UNAVAILABLE_VALUE:
        return "در حال حاضر در سایت موجود نیست"

    return esc(seats)

def format_status(monitor):
    if not monitor:
        return (
            "ℹ️ شما در حال حاضر "
            "هیچ پایش فعالی ندارید."
        )

    title = (
        "🎯 <b>پایش تکی فعال است:</b>"
        if monitor["mode"] == "single"
        else "📌 <b>پایش چندتایی فعال است:</b>"
    )

    blocks = []

    for key, seats in monitor["dates"].items():
        location, date = split_key(key)

        block_lines = []

        if location:
            block_lines.append(
                f"📍 <b>محل:</b> {esc(location)}"
            )

        block_lines.extend(
            [
                (
                    f"📅 <b>تاریخ سیدنی:</b> "
                    f"{esc(date)}"
                ),
                (
                    f"⏰ <b>معادل تهران:</b> "
                    f"{esc(convert_sydney_str_to_tehran_info(date))}"
                ),
                (
                    f"💺 <b>آخرین وضعیت:</b> "
                    f"{format_seats_status(seats)}"
                ),
            ]
        )

        blocks.append(
            "\n".join(block_lines)
        )

    return (
        f"{title}\n\n"
        + "\n\n".join(blocks)
        + "\n\n"
        + (
            "🔔 در صورت تغییر ظرفیت، حذف تاریخ، "
            "بازگشت تاریخ یا اضافه‌شدن تاریخ جدید، "
            "برای شما اعلان ارسال می‌شود."
        )
    )

# ══════════════════════════════════════════════════════════════════
# ابزار ارسال و ویرایش پیام
# ══════════════════════════════════════════════════════════════════
async def show(message, text, markup=None):
    try:
        await message.edit_text(
            text,
            reply_markup=markup,
        )

    except TelegramBadRequest as error:
        if "not modified" in str(error).lower():
            return

        try:
            await message.answer(
                text,
                reply_markup=markup,
            )
        except Exception:
            logging.exception(
                "Could not send fallback message"
            )

    except Exception:
        try:
            await message.answer(
                text,
                reply_markup=markup,
            )
        except Exception:
            logging.exception(
                "Could not send fallback message"
            )

async def safe_delete_message(message):
    try:
        await message.delete()
    except Exception:
        pass

async def send_message_with_retry(
    chat_id,
    text,
    reply_markup=None,
    attempts=3,
):
    last_error = None

    for attempt_number in range(attempts):
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
            )

            return "ok", None

        except TelegramForbiddenError as error:
            return "forbidden", error

        except TelegramRetryAfter as error:
            last_error = error

            wait_seconds = max(
                1,
                int(error.retry_after),
            )

            logging.warning(
                "Telegram rate limit for chat %s. Waiting %s seconds.",
                chat_id,
                wait_seconds,
            )

            await asyncio.sleep(
                wait_seconds
            )

        except Exception as error:
            last_error = error

            if attempt_number < attempts - 1:
                await asyncio.sleep(
                    2 ** attempt_number
                )

    return "failed", last_error

# ══════════════════════════════════════════════════════════════════
# هندلرهای کاربر
# ══════════════════════════════════════════════════════════════════
@dp.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
):
    await state.clear()

    await asyncio.to_thread(
        register_user,
        message.from_user,
    )

    sessions.pop(
        message.chat.id,
        None,
    )

    await message.answer(
        MAIN_MENU_TEXT,
        reply_markup=await build_main_menu(
            message.chat.id
        ),
    )

@dp.callback_query(F.data == "home")
async def cb_home(cq: CallbackQuery):
    await cq.answer()

    chat_id = cq.message.chat.id

    sessions.pop(
        chat_id,
        None,
    )

    await show(
        cq.message,
        MAIN_MENU_TEXT,
        await build_main_menu(chat_id),
    )

@dp.callback_query(F.data == "noop")
async def cb_noop(cq: CallbackQuery):
    await cq.answer(
        "ابتدا حداقل یک تاریخ انتخاب کنید.",
        show_alert=True,
    )

@dp.callback_query(F.data == "status")
async def cb_status(cq: CallbackQuery):
    await cq.answer()

    monitor = await asyncio.to_thread(
        get_monitor,
        cq.message.chat.id,
    )

    await show(
        cq.message,
        format_status(monitor),
        status_kb(),
    )

@dp.callback_query(F.data == "stop")
async def cb_stop(cq: CallbackQuery):
    await cq.answer()

    chat_id = cq.message.chat.id

    await asyncio.to_thread(
        delete_monitor,
        chat_id,
    )

    sessions.pop(
        chat_id,
        None,
    )

    await show(
        cq.message,
        (
            "✅ <b>"
            "پایش شما با موفقیت متوقف شد."
            "</b>\n\n"
            + MAIN_MENU_TEXT
        ),
        await build_main_menu(chat_id),
    )

@dp.callback_query(F.data == "list")
async def cb_list(cq: CallbackQuery):
    await cq.answer()

    chat_id = cq.message.chat.id

    status_message = await cq.message.answer(
        INITIAL_PROCESSING_TEXT
    )

    tracker = StatusTracker(
        status_message
    )

    try:
        items = await fetch_naati_dates(
            tracker=tracker,
            use_cache=False,
        )

    except ScrapeError as error:
        logging.warning(
            "Manual NAATI fetch failed: %s - %s",
            error.kind,
            error.detail,
        )

        await asyncio.sleep(2)
        await tracker.delete()

        await cq.message.answer(
            scrape_error_text(error),
            reply_markup=error_retry_kb(),
        )

        return

    await asyncio.sleep(1)
    await tracker.delete()
    await safe_delete_message(cq.message)

    sessions[chat_id] = {
        "ts": time.time(),
        "items": items,
        "mode": None,
        "selected": [],
    }

    await bot.send_message(
        chat_id=chat_id,
        text=results_text(items),
        reply_markup=mode_selection_kb(),
    )

@dp.callback_query(F.data.startswith("mode:"))
async def cb_mode(cq: CallbackQuery):
    chat_id = cq.message.chat.id
    session = get_session(chat_id)

    if not session:
        await cq.answer(
            "اطلاعات منقضی شده؛ دوباره دریافت کنید.",
            show_alert=True,
        )

        await show(
            cq.message,
            (
                "⚠️ اطلاعات این لیست منقضی شده است. "
                "لطفاً دوباره تاریخ‌ها را دریافت کنید."
            ),
            error_retry_kb(),
        )

        return

    mode = cq.data.split(":", 1)[1]

    if mode not in {"single", "multi"}:
        await cq.answer(
            "حالت انتخاب نامعتبر است.",
            show_alert=True,
        )
        return

    session["mode"] = mode
    session["selected"] = []

    await cq.answer()

    await show(
        cq.message,
        picker_text(mode),
        picker_kb(session),
    )

@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick_single(cq: CallbackQuery):
    session = get_session(
        cq.message.chat.id
    )

    if not session:
        await cq.answer(
            "اطلاعات منقضی شده؛ دوباره دریافت کنید.",
            show_alert=True,
        )
        return

    try:
        index = int(
            cq.data.split(":", 1)[1]
        )

        chosen_item = session["items"][index]

    except (ValueError, IndexError):
        await cq.answer(
            "انتخاب نامعتبر است.",
            show_alert=True,
        )
        return

    await cq.answer()

    await activate_monitor(
        cq=cq,
        session=session,
        mode="single",
        chosen=[chosen_item],
    )

@dp.callback_query(F.data.startswith("tog:"))
async def cb_toggle_multi(cq: CallbackQuery):
    session = get_session(
        cq.message.chat.id
    )

    if not session:
        await cq.answer(
            "اطلاعات منقضی شده؛ دوباره دریافت کنید.",
            show_alert=True,
        )
        return

    try:
        index = int(
            cq.data.split(":", 1)[1]
        )
    except ValueError:
        await cq.answer(
            "انتخاب نامعتبر است.",
            show_alert=True,
        )
        return

    visible_items = session["items"][
        :MAX_LIST_ITEMS
    ]

    if index < 0 or index >= len(visible_items):
        await cq.answer(
            "انتخاب نامعتبر است.",
            show_alert=True,
        )
        return

    selected = session["selected"]

    if index in selected:
        selected.remove(index)
        await cq.answer("حذف شد")

    elif len(selected) >= MAX_WATCHED_DATES:
        await cq.answer(
            (
                f"حداکثر {MAX_WATCHED_DATES} "
                f"تاریخ می‌توانید انتخاب کنید."
            ),
            show_alert=True,
        )
        return

    else:
        selected.append(index)
        await cq.answer("اضافه شد")

    await show(
        cq.message,
        picker_text("multi"),
        picker_kb(session),
    )

@dp.callback_query(F.data == "save")
async def cb_save_multi(cq: CallbackQuery):
    session = get_session(
        cq.message.chat.id
    )

    if not session or not session["selected"]:
        await cq.answer(
            (
                "اطلاعات منقضی شده یا "
                "تاریخی انتخاب نشده است."
            ),
            show_alert=True,
        )
        return

    try:
        chosen_items = [
            session["items"][index]
            for index in session["selected"]
        ]
    except IndexError:
        await cq.answer(
            "یکی از انتخاب‌ها نامعتبر است.",
            show_alert=True,
        )
        return

    await cq.answer()

    await activate_monitor(
        cq=cq,
        session=session,
        mode="multi",
        chosen=chosen_items,
    )

async def activate_monitor(
    cq,
    session,
    mode,
    chosen,
):
    chat_id = cq.message.chat.id

    selected_dates = {
        make_key(item): item["seats"]
        for item in chosen
    }

    known_dates = [
        make_key(item)
        for item in session["items"]
    ]

    await asyncio.to_thread(
        save_monitor,
        chat_id,
        mode,
        selected_dates,
        known_dates,
    )

    sessions.pop(
        chat_id,
        None,
    )

    title = (
        "✅ <b>پایش تکی با موفقیت فعال شد!</b>"
        if mode == "single"
        else "✅ <b>پایش چندتایی با موفقیت فعال شد!</b>"
    )

    blocks = []

    for item in chosen:
        blocks.append(
            "\n".join(
                [
                    (
                        f"📍 <b>محل:</b> "
                        f"{esc(item['location'])}"
                    ),
                    (
                        f"📅 <b>تاریخ:</b> "
                        f"{esc(item['date'])}"
                    ),
                    (
                        f"⏰ <b>ساعت تهران:</b> "
                        f"{esc(convert_sydney_str_to_tehran_info(item['date']))}"
                    ),
                    (
                        f"💺 <b>ظرفیت فعلی:</b> "
                        f"{esc(item['seats'])}"
                    ),
                ]
            )
        )

    activation_text = (
        f"{title}\n\n"
        + "\n\n".join(blocks)
        + "\n\n"
        + (
            "🔔 ربات سایت NAATI را به‌صورت خودکار "
            f"هر {CHECK_INTERVAL // 60} دقیقه بررسی می‌کند.\n"
            "در صورت تغییر ظرفیت، حذف یا بازگشت تاریخ "
            "و اضافه‌شدن تاریخ جدید، برای شما اعلان ارسال می‌شود."
        )
    )

    await show(
        cq.message,
        activation_text,
        status_kb(),
    )

# ══════════════════════════════════════════════════════════════════
# پنل ادمین
# ══════════════════════════════════════════════════════════════════
@dp.message(Command("admin"))
async def cmd_admin(
    message: Message,
    state: FSMContext,
):
    user_id = message.from_user.id

    if await asyncio.to_thread(
        is_blocked_admin,
        user_id,
    ):
        await message.answer(
            "❌ دسترسی شما به پنل ادمین مسدود شده است."
        )
        return

    if await asyncio.to_thread(
        is_admin,
        user_id,
    ):
        await state.clear()

        await message.answer(
            "🛠 <b>پنل ادمین</b>",
            reply_markup=admin_panel_kb(),
        )
        return

    await state.set_state(
        AdminStates.waiting_password
    )

    await message.answer(
        "🔐 رمز عبور پنل ادمین را وارد کنید:\n"
        "<i>برای لغو: /cancel</i>"
    )

@dp.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    state: FSMContext,
):
    await state.clear()

    await message.answer(
        "لغو شد.",
        reply_markup=await build_main_menu(
            message.chat.id
        ),
    )

@dp.message(
    AdminStates.waiting_password,
    F.text,
)
async def admin_password_input(
    message: Message,
    state: FSMContext,
):
    user_id = message.from_user.id
    password = message.text.strip()

    try:
        await message.delete()
    except Exception:
        pass

    password_is_correct = await asyncio.to_thread(
        check_admin_password,
        user_id,
        password,
    )

    if password_is_correct:
        await state.clear()

        await message.answer(
            "✅ ورود موفق."
        )

        await message.answer(
            "🛠 <b>پنل ادمین</b>",
            reply_markup=admin_panel_kb(),
        )

        return

    attempts_left = await asyncio.to_thread(
        admin_attempts_left,
        user_id,
    )

    if attempts_left <= 0:
        await state.clear()

        await message.answer(
            (
                "❌ رمز ۳ بار اشتباه وارد شد. "
                "دسترسی شما مسدود شد."
            )
        )
    else:
        await message.answer(
            (
                f"❌ رمز اشتباه است. "
                f"{attempts_left} تلاش باقی مانده."
            )
        )

async def admin_guard(cq):
    admin_access = await asyncio.to_thread(
        is_admin,
        cq.from_user.id,
    )

    if not admin_access:
        await cq.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return False

    return True

@dp.callback_query(F.data == "adm:panel")
async def adm_panel(
    cq: CallbackQuery,
    state: FSMContext,
):
    if not await admin_guard(cq):
        return

    await state.clear()
    await cq.answer()

    await show(
        cq.message,
        "🛠 <b>پنل ادمین</b>",
        admin_panel_kb(),
    )

@dp.callback_query(F.data == "adm:exit")
async def adm_exit(
    cq: CallbackQuery,
    state: FSMContext,
):
    await state.clear()
    await cq.answer()

    await show(
        cq.message,
        MAIN_MENU_TEXT,
        await build_main_menu(
            cq.message.chat.id
        ),
    )

@dp.callback_query(F.data == "adm:stats")
async def adm_stats(cq: CallbackQuery):
    if not await admin_guard(cq):
        return

    await cq.answer()

    users_total = await asyncio.to_thread(
        count_users
    )

    recent_users = await asyncio.to_thread(
        list_users,
        20,
    )

    active_monitors = await asyncio.to_thread(
        monitor_rows
    )

    lines = [
        "📊 <b>آمار و وضعیت ربات</b>",
        "",
        f"👥 کل کاربران: <b>{users_total}</b>",
        (
            f"🔔 پایش‌های فعال: "
            f"<b>{len(active_monitors)}</b>"
        ),
        (
            f"⏱ فاصله‌ی بررسی سایت: "
            f"<b>{CHECK_INTERVAL} ثانیه</b>"
        ),
        (
            f"▶️ آخرین شروع بررسی: "
            f"<code>"
            f"{esc(format_runtime_time(monitor_runtime['last_started_at']))}"
            f"</code>"
        ),
        (
            f"✅ آخرین بررسی موفق: "
            f"<code>"
            f"{esc(format_runtime_time(monitor_runtime['last_success_at']))}"
            f"</code>"
        ),
        (
            f"⌛ مدت آخرین بررسی: "
            f"<b>{monitor_runtime['last_duration']:.1f} ثانیه</b>"
        ),
    ]

    if monitor_runtime["last_error"]:
        lines.extend(
            [
                "",
                "⚠️ <b>آخرین خطای موتور پایش:</b>",
                (
                    f"<code>"
                    f"{esc(monitor_runtime['last_error'][:300])}"
                    f"</code>"
                ),
            ]
        )

    lines.extend(
        [
            "",
            "<b>۲۰ کاربر آخر:</b>",
        ]
    )

    for user_id, username, full_name, joined_at in recent_users:
        display_name = (
            f"@{username}"
            if username
            else full_name or "بدون نام"
        )

        lines.append(
            (
                f"• {esc(display_name)} | "
                f"<code>{user_id}</code> | "
                f"{esc(str(joined_at)[:16])}"
            )
        )

    await show(
        cq.message,
        "\n".join(lines),
        admin_back_kb(),
    )

@dp.callback_query(
    F.data == "adm:test_notification"
)
async def adm_test_notification(
    cq: CallbackQuery,
):
    if not await admin_guard(cq):
        return

    await cq.answer(
        "در حال ارسال اعلان آزمایشی..."
    )

    test_text = (
        "🔔 <b>اعلان آزمایشی ربات NAATI</b>\n\n"
        "✅ سیستم ارسال نوتیفیکیشن به‌درستی کار می‌کند.\n"
        f"🕒 زمان تست: {esc(now_tehran_text())}\n"
        f"⏱ فاصله‌ی پایش: {CHECK_INTERVAL} ثانیه"
    )

    status, error = await send_message_with_retry(
        chat_id=cq.from_user.id,
        text=test_text,
    )

    if status == "ok":
        await show(
            cq.message,
            (
                "✅ اعلان آزمایشی با موفقیت ارسال شد.\n\n"
                "پیام تست را در گفت‌وگوی ربات بررسی کنید."
            ),
            admin_back_kb(),
        )
    else:
        await show(
            cq.message,
            (
                "❌ ارسال اعلان آزمایشی ناموفق بود.\n\n"
                f"<code>{esc(str(error)[:300])}</code>"
            ),
            admin_back_kb(),
        )

@dp.callback_query(
    F.data == "adm:users_file"
)
async def adm_users_file(
    cq: CallbackQuery,
):
    if not await admin_guard(cq):
        return

    await cq.answer(
        "در حال ساخت فایل..."
    )

    users = await asyncio.to_thread(
        list_users
    )

    if not users:
        await cq.message.answer(
            "هنوز کاربری ثبت نشده است.",
            reply_markup=admin_back_kb(),
        )
        return

    lines = []

    for index, user in enumerate(
        users,
        start=1,
    ):
        user_id, username, full_name, joined_at = user

        lines.append(
            (
                f"{index}. "
                f"{user_id} | "
                f"@{username or '-'} | "
                f"{full_name or '-'} | "
                f"{joined_at}"
            )
        )

    content = (
        f"لیست کاربران، کل: {len(users)}\n\n"
        + "\n".join(lines)
    )

    document = BufferedInputFile(
        content.encode("utf-8"),
        filename="users.txt",
    )

    await cq.message.answer_document(
        document=document,
        caption=f"👥 کل کاربران: {len(users)}",
        reply_markup=admin_back_kb(),
    )

@dp.callback_query(F.data == "adm:clear")
async def adm_clear_ask(
    cq: CallbackQuery,
):
    if not await admin_guard(cq):
        return

    await cq.answer()

    await show(
        cq.message,
        (
            "⚠️ همه‌ی پایش‌های فعال کاربران حذف می‌شوند. "
            "مطمئن هستید؟"
        ),
        kb(
            [
                [
                    btn(
                        "✅ بله، پاک شود",
                        "adm:clear_yes",
                    )
                ],
                [
                    btn(
                        "🔙 انصراف",
                        "adm:panel",
                    )
                ],
            ]
        ),
    )

@dp.callback_query(
    F.data == "adm:clear_yes"
)
async def adm_clear_yes(
    cq: CallbackQuery,
):
    if not await admin_guard(cq):
        return

    await asyncio.to_thread(
        clear_all_monitors
    )

    await cq.answer("پاک شد")

    await show(
        cq.message,
        "✅ همه‌ی پایش‌ها پاک شدند.",
        admin_back_kb(),
    )

@dp.callback_query(
    F.data == "adm:broadcast"
)
async def adm_broadcast_ask(
    cq: CallbackQuery,
    state: FSMContext,
):
    if not await admin_guard(cq):
        return

    await state.set_state(
        AdminStates.waiting_broadcast
    )

    await cq.answer()

    await show(
        cq.message,
        (
            "📢 متن نوتیفیکیشن همگانی را ارسال کنید.\n"
            "<i>برای لغو: /cancel</i>"
        ),
        admin_back_kb(),
    )

@dp.message(
    AdminStates.waiting_broadcast,
    F.text,
)
async def adm_broadcast_send(
    message: Message,
    state: FSMContext,
):
    admin_access = await asyncio.to_thread(
        is_admin,
        message.from_user.id,
    )

    if not admin_access:
        await state.clear()
        return

    broadcast_text = message.text
    await state.clear()

    status_message = await message.answer(
        "⏳ در حال ارسال به همه‌ی کاربران..."
    )

    successful = 0
    failed = 0
    blocked = 0

    user_ids = await asyncio.to_thread(
        all_user_ids
    )

    final_text = (
        "🔔 <b>اطلاعیه</b>\n\n"
        f"{esc(broadcast_text)}"
    )

    for user_id in user_ids:
        status, error = await send_message_with_retry(
            chat_id=user_id,
            text=final_text,
        )

        if status == "ok":
            successful += 1

        elif status == "forbidden":
            blocked += 1

        else:
            failed += 1

            logging.warning(
                "Broadcast failed for %s: %s",
                user_id,
                error,
            )

        await asyncio.sleep(0.05)

    await status_message.edit_text(
        (
            "✅ ارسال همگانی پایان یافت.\n\n"
            f"📬 موفق: <b>{successful}</b>\n"
            f"🚫 ربات مسدود شده: <b>{blocked}</b>\n"
            f"❌ خطای ارسال: <b>{failed}</b>"
        ),
        reply_markup=admin_back_kb(),
    )

# ══════════════════════════════════════════════════════════════════
# ساخت متن هشدار پایش
# ══════════════════════════════════════════════════════════════════
def build_alert_text(
    changes,
    disappeared,
    returned,
    new_items,
):
    parts = [
        "🔔 <b>تغییر جدید در پایش NAATI شما</b>"
    ]

    for key, old_seats, new_seats in changes:
        location, date = split_key(key)

        lines = [
            "🔄 <b>ظرفیت تغییر کرد</b>",
        ]

        if location:
            lines.append(
                f"📍 {esc(location)}"
            )

        lines.extend(
            [
                f"📅 <b>{esc(date)}</b>",
                (
                    f"⏰ "
                    f"{esc(convert_sydney_str_to_tehran_info(date))}"
                ),
                (
                    f"💺 ظرفیت قبلی: "
                    f"<b>{esc(old_seats)}</b>"
                ),
                (
                    f"💺 ظرفیت جدید: "
                    f"<b>{esc(new_seats)}</b>"
                ),
            ]
        )

        parts.append(
            "\n".join(lines)
        )

    for key, old_seats in disappeared:
        location, date = split_key(key)

        lines = [
            "⚠️ <b>تاریخ از فهرست سایت حذف شد</b>",
        ]

        if location:
            lines.append(
                f"📍 {esc(location)}"
            )

        lines.extend(
            [
                f"📅 <b>{esc(date)}</b>",
                (
                    f"⏰ "
                    f"{esc(convert_sydney_str_to_tehran_info(date))}"
                ),
                (
                    f"💺 آخرین ظرفیت ثبت‌شده: "
                    f"<b>{esc(old_seats)}</b>"
                ),
            ]
        )

        parts.append(
            "\n".join(lines)
        )

    for key, new_seats in returned:
        location, date = split_key(key)

        lines = [
            "✅ <b>تاریخ دوباره در سایت فعال شد</b>",
        ]

        if location:
            lines.append(
                f"📍 {esc(location)}"
            )

        lines.extend(
            [
                f"📅 <b>{esc(date)}</b>",
                (
                    f"⏰ "
                    f"{esc(convert_sydney_str_to_tehran_info(date))}"
                ),
                (
                    f"💺 ظرفیت فعلی: "
                    f"<b>{esc(new_seats)}</b>"
                ),
            ]
        )

        parts.append(
            "\n".join(lines)
        )

    if new_items:
        new_lines = [
            "🆕 <b>تاریخ‌های جدید در سایت:</b>"
        ]

        for item in new_items[
            :MAX_NEW_ITEMS_IN_ALERT
        ]:
            new_lines.extend(
                [
                    (
                        f"• 📍 {esc(item['location'])} | "
                        f"📅 {esc(item['date'])} | "
                        f"💺 {esc(item['seats'])}"
                    ),
                    (
                        f"  ⏰ "
                        f"{esc(convert_sydney_str_to_tehran_info(item['date']))}"
                    ),
                ]
            )

        if len(new_items) > MAX_NEW_ITEMS_IN_ALERT:
            new_lines.append(
                (
                    f"… و "
                    f"{len(new_items) - MAX_NEW_ITEMS_IN_ALERT} "
                    f"تاریخ جدید دیگر"
                )
            )

        parts.append(
            "\n".join(new_lines)
        )

    return "\n\n".join(parts)

# ══════════════════════════════════════════════════════════════════
# پردازش پایش هر کاربر
# ══════════════════════════════════════════════════════════════════
async def process_monitor(
    monitor,
    current,
):
    chat_id = monitor["chat_id"]

    stored_dates = dict(
        monitor["dates"]
    )

    previous_known = set(
        monitor["known"]
    )

    updated_dates = {}

    changes = []
    disappeared = []
    returned = []

    resolved_watched_keys = set()

    for stored_key, old_seats in stored_dates.items():
        resolved_key, current_item = find_current_item(
            stored_key,
            current,
        )

        if current_item:
            current_seats = current_item["seats"]
            actual_key = resolved_key

            resolved_watched_keys.add(
                actual_key
            )

            updated_dates[
                actual_key
            ] = current_seats

            if old_seats == UNAVAILABLE_VALUE:
                returned.append(
                    (
                        actual_key,
                        current_seats,
                    )
                )

            elif str(current_seats) != str(old_seats):
                changes.append(
                    (
                        actual_key,
                        old_seats,
                        current_seats,
                    )
                )

        else:
            updated_dates[
                stored_key
            ] = UNAVAILABLE_VALUE

            if old_seats != UNAVAILABLE_VALUE:
                disappeared.append(
                    (
                        stored_key,
                        old_seats,
                    )
                )

    new_items = []

    for current_key, current_item in current.items():
        if current_key in resolved_watched_keys:
            continue

        if not item_was_known(
            current_item,
            previous_known,
        ):
            new_items.append(
                current_item
            )

    new_known_keys = list(
        current.keys()
    )

    has_notification = bool(
        changes
        or disappeared
        or returned
        or new_items
    )

    if not has_notification:
        await asyncio.to_thread(
            update_monitor,
            chat_id,
            updated_dates,
            new_known_keys,
        )
        return

    alert_text = build_alert_text(
        changes=changes,
        disappeared=disappeared,
        returned=returned,
        new_items=new_items,
    )

    send_status, send_error = (
        await send_message_with_retry(
            chat_id=chat_id,
            text=alert_text,
        )
    )

    if send_status == "forbidden":
        logging.info(
            "User %s blocked the bot. Monitor removed.",
            chat_id,
        )

        await asyncio.to_thread(
            delete_monitor,
            chat_id,
        )

        return

    if send_status == "failed":
        logging.error(
            "Could not send monitoring notification to %s: %s",
            chat_id,
            send_error,
        )

        # وضعیت ذخیره نمی‌شود تا در دور بعد دوباره تلاش شود
        return

    await asyncio.to_thread(
        update_monitor,
        chat_id,
        updated_dates,
        new_known_keys,
    )

# ══════════════════════════════════════════════════════════════════
# اجرای یک دور کامل پایش
# ══════════════════════════════════════════════════════════════════
async def run_monitor_cycle():
    cycle_started_monotonic = time.monotonic()
    cycle_started_timestamp = time.time()

    monitor_runtime[
        "last_started_at"
    ] = cycle_started_timestamp

    monitors = await asyncio.to_thread(
        list_monitors
    )

    logging.info(
        "Monitor cycle started. Active monitors: %s",
        len(monitors),
    )

    if not monitors:
        monitor_runtime[
            "last_success_at"
        ] = time.time()

        monitor_runtime[
            "last_error"
        ] = ""

        monitor_runtime[
            "last_duration"
        ] = (
            time.monotonic()
            - cycle_started_monotonic
        )

        logging.info(
            "Monitor cycle finished: no active monitors."
        )

        return

    try:
        items = await fetch_naati_dates(
            tracker=None,
            use_cache=False,
        )

    except ScrapeError as error:
        monitor_runtime[
            "last_error"
        ] = (
            f"{error.kind}: {error.detail}"
        )

        monitor_runtime[
            "last_duration"
        ] = (
            time.monotonic()
            - cycle_started_monotonic
        )

        logging.warning(
            "Monitor cycle scraping failed: %s - %s",
            error.kind,
            error.detail,
        )

        for monitor in monitors:
            reached_limit = await asyncio.to_thread(
                register_error,
                monitor["chat_id"],
            )

            if reached_limit:
                logging.warning(
                    (
                        "Monitor %s exceeded the error limit, "
                        "but it was kept active."
                    ),
                    monitor["chat_id"],
                )

        return

    current = {
        make_key(item): item
        for item in items
    }

    for monitor in monitors:
        try:
            await asyncio.to_thread(
                reset_errors,
                monitor["chat_id"],
            )

            await process_monitor(
                monitor,
                current,
            )

        except Exception:
            logging.exception(
                "Processing monitor %s failed",
                monitor["chat_id"],
            )

    monitor_runtime[
        "last_success_at"
    ] = time.time()

    monitor_runtime[
        "last_error"
    ] = ""

    monitor_runtime[
        "last_duration"
    ] = (
        time.monotonic()
        - cycle_started_monotonic
    )

    logging.info(
        "Monitor cycle completed successfully in %.2f seconds.",
        monitor_runtime["last_duration"],
    )

# ══════════════════════════════════════════════════════════════════
# حلقه‌ی پایش با زمان‌بندی ثابت
# زمان اجرای اسکرپ به فاصله‌ی پایش اضافه نمی‌شود.
# مثال: شروع‌ها در دقیقه‌های 00، 05، 10 و 15 انجام می‌شوند.
# ══════════════════════════════════════════════════════════════════
async def monitor_loop():
    event_loop = asyncio.get_running_loop()

    next_run = (
        event_loop.time()
        + MONITOR_START_DELAY
    )

    while True:
        sleep_time = max(
            0,
            next_run - event_loop.time(),
        )

        await asyncio.sleep(
            sleep_time
        )

        try:
            await run_monitor_cycle()

        except asyncio.CancelledError:
            raise

        except Exception as error:
            monitor_runtime[
                "last_error"
            ] = str(error)[:500]

            logging.exception(
                "Monitor cycle crashed"
            )

        next_run += CHECK_INTERVAL

        current_loop_time = event_loop.time()

        if next_run <= current_loop_time:
            missed_intervals = (
                int(
                    (
                        current_loop_time
                        - next_run
                    )
                    // CHECK_INTERVAL
                )
                + 1
            )

            next_run += (
                missed_intervals
                * CHECK_INTERVAL
            )

# ══════════════════════════════════════════════════════════════════
# پاکسازی نشست‌های منقضی‌شده
# ══════════════════════════════════════════════════════════════════
async def session_cleanup_loop():
    while True:
        await asyncio.sleep(300)

        current_time = time.time()

        expired_chat_ids = [
            chat_id
            for chat_id, session in sessions.items()
            if (
                current_time - session["ts"]
                > SESSION_TTL
            )
        ]

        for chat_id in expired_chat_ids:
            sessions.pop(
                chat_id,
                None,
            )

# ══════════════════════════════════════════════════════════════════
# هندلر خطای عمومی
# ══════════════════════════════════════════════════════════════════
@dp.error()
async def on_error(event: ErrorEvent):
    exception = event.exception

    logging.error(
        "Unhandled error: %s",
        exception,
        exc_info=(
            type(exception),
            exception,
            exception.__traceback__,
        ),
    )

    return True

# ══════════════════════════════════════════════════════════════════
# اجرای اصلی
# ══════════════════════════════════════════════════════════════════
async def main():
    init_db()

    flask_thread = threading.Thread(
        target=run_flask,
        daemon=True,
    )

    flask_thread.start()

    logging.info(
        "Flask health server started on port %s.",
        PORT,
    )

    await bot.delete_webhook(
        drop_pending_updates=True
    )

    # نصب مرورگر در پس‌زمینه شروع می‌شود.
    # اگر تا زمان اولین درخواست نصب نشده باشد،
    # اسکرپر خودش نصب را کامل می‌کند.
    start_background_task(
        ensure_browser_installed()
    )

    start_background_task(
        monitor_loop()
    )

    start_background_task(
        session_cleanup_loop()
    )

    try:
        await dp.start_polling(bot)

    finally:
        tasks = list(background_tasks)

        for task in tasks:
            task.cancel()

        if tasks:
            await asyncio.gather(
                *tasks,
                return_exceptions=True,
            )

        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
