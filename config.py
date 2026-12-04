import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _split_env(name, default):
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _int_env(name, default, minimum=1):
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _float_env(name, default):
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _bool_env(name, default):
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "y"}


WHITELIST = _split_env("WHITELIST", "文件传输助手")
POLL_SECONDS = _int_env("POLL_SECONDS", 5)
LOOKBACK_HOURS = _float_env("LOOKBACK_HOURS", 24.0)
DB_DIR = os.getenv("DB_DIR", "").strip() or None

DATA_DIR = BASE_DIR / "data"
MESSAGES_FILE = DATA_DIR / "messages.jsonl"
STATE_FILE = DATA_DIR / "state.json"
LOG_FILE = DATA_DIR / "agent.log"

DIGESTS_DIR = DATA_DIR / "digests"
TASKS_FILE = DATA_DIR / "tasks.json"
SUMMARY_STATE_FILE = DATA_DIR / "summary_state.json"
FAILED_DIR = DATA_DIR / "failed"

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro").strip()
DEEPSEEK_BASE_URL = os.getenv(
    "DEEPSEEK_BASE_URL", "https://api.deepseek.com"
).strip()
SUMMARY_LOOKBACK_HOURS = _float_env("SUMMARY_LOOKBACK_HOURS", 24.0)
SUMMARY_CHATS = _split_env("SUMMARY_CHATS", "")

ATTACHMENTS_DIR = DATA_DIR / "attachments"
ARCHIVE_STAGING_DIR = ATTACHMENTS_DIR / "_staging"
ARCHIVE_MANIFEST = ATTACHMENTS_DIR / "manifest.json"
ARCHIVE_MISSING_FILE = ATTACHMENTS_DIR / "missing.md"
ARCHIVE_RETRY_MINUTES = _int_env("ARCHIVE_RETRY_MINUTES", 10)
ARCHIVE_IMAGES = _bool_env("ARCHIVE_IMAGES", True)

SUMMARY_DEBOUNCE_SECONDS = _int_env("SUMMARY_DEBOUNCE_SECONDS", 30, minimum=0)
SUMMARY_MIN_INTERVAL_MINUTES = _int_env(
    "SUMMARY_MIN_INTERVAL_MINUTES", 2, minimum=0
)
SUMMARY_TARGET_CONCURRENCY = _int_env(
    "SUMMARY_TARGET_CONCURRENCY", 3, minimum=1
)
SUMMARY_TIMEOUT_SECONDS = _int_env("SUMMARY_TIMEOUT_SECONDS", 900)

SERVICE_LOCK_FILE = DATA_DIR / "agent.lock"
SUMMARY_LOCK_FILE = DATA_DIR / "summary.lock"

NOTIFY_ENABLED = _bool_env("NOTIFY_ENABLED", True)
NOTIFY_SKIP_EMPTY = _bool_env("NOTIFY_SKIP_EMPTY", True)
NOTIFY_MAX_ITEMS = _int_env("NOTIFY_MAX_ITEMS", 50)
CONFIRM_EXPIRES_HOURS = _int_env("CONFIRM_EXPIRES_HOURS", 24)
NOTIFY_VERIFY_SECONDS = _int_env("NOTIFY_VERIFY_SECONDS", 15)
PENDING_NOTIFY_FILE = DATA_DIR / "pending_notify.json"
NOTIFY_AUDIT_FILE = DATA_DIR / "notify_audit.jsonl"
TODO_DIR = DATA_DIR / "todo"

TODO_STORE_FILE = DATA_DIR / "todos.json"
TODO_RENDER_FILE = TODO_DIR / "待办.md"
TODO_DELETED_FILE = TODO_DIR / "deleted.json"
TODO_AUDIT_FILE = DATA_DIR / "todo_audit.jsonl"
COMMAND_STATE_FILE = DATA_DIR / "command_state.json"
COMMAND_AUDIT_FILE = DATA_DIR / "command_audit.jsonl"
TRACKED_CHATS_FILE = DATA_DIR / "tracked_chats.json"
TRACK_AUDIT_FILE = DATA_DIR / "track_audit.jsonl"

INTERACTION_CHANNEL = os.getenv("INTERACTION_CHANNEL", "wechat").strip().lower()
QQ_APPID = os.getenv("QQ_APPID", "").strip()
QQ_SECRET = os.getenv("QQ_SECRET", "").strip()
QQ_OWNER_OPENID = os.getenv("QQ_OWNER_OPENID", "").strip()
QQ_SANDBOX = _bool_env("QQ_SANDBOX", True)
QQ_PAIR_ON_FIRST = _bool_env("QQ_PAIR_ON_FIRST", True)
QQ_CHUNK_LIMIT = _int_env("QQ_CHUNK_LIMIT", 1500)
QQ_PASSIVE_WINDOW_MINUTES = _int_env("QQ_PASSIVE_WINDOW_MINUTES", 60)
QQ_MAX_PASSIVE_REPLIES = _int_env("QQ_MAX_PASSIVE_REPLIES", 4)
QQ_PENDING_FILE = DATA_DIR / "qq_pending_notify.json"
QQ_DELIVERY_FILE = DATA_DIR / "qq_delivery.json"
QQ_COMMAND_STATE_FILE = DATA_DIR / "qq_command_state.json"
QQ_AUDIT_FILE = DATA_DIR / "qq_audit.jsonl"
QQ_OWNER_FILE = DATA_DIR / "qq_owner.json"
QQ_CHANNEL_STATE_FILE = DATA_DIR / "qq_channel_state.json"
QQ_INBOX_FILE = DATA_DIR / "qq_inbox.jsonl"

CONTROL_API_ENABLED = _bool_env("CONTROL_API_ENABLED", True)
CONTROL_API_PORT = _int_env("CONTROL_API_PORT", 8765)
CONTROL_TOKEN_FILE = DATA_DIR / "control_token"
CONTROL_UI_FILE = BASE_DIR / "control_ui.html"
OUTBOX_FILE = DATA_DIR / "outbox.json"
DO_DIR = DATA_DIR / "do"
COMMAND_MAX_ROUNDS = _int_env("COMMAND_MAX_ROUNDS", 5)
COMMAND_TIMEOUT_SECONDS = _int_env("COMMAND_TIMEOUT_SECONDS", 120)
COMMAND_REPLY_LIMIT = _int_env("COMMAND_REPLY_LIMIT", 1800)
