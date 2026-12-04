import json
import logging
from datetime import datetime, timedelta, timezone

import config
from todos import write_json_atomic

TZ = timezone(timedelta(hours=8))
SETTINGS_FILE = config.DATA_DIR / "summary_settings.json"
AUDIT_FILE = config.DATA_DIR / "summary_settings_audit.jsonl"
DEBOUNCE_MIN, DEBOUNCE_MAX = 0, 3600
INTERVAL_MIN, INTERVAL_MAX = 0, 1440
log = logging.getLogger("wechat_summary_settings")


def _now_iso():
    return datetime.now(TZ).isoformat()


def get_summary_settings():
    return {
        "debounce_seconds": int(config.SUMMARY_DEBOUNCE_SECONDS),
        "min_interval_minutes": int(config.SUMMARY_MIN_INTERVAL_MINUTES),
    }


def _validate(value, label, low, high):
    if type(value) is not int:
        raise ValueError("%s必须是整数" % label)
    if not low <= value <= high:
        raise ValueError("%s必须在 %d–%d 之间" % (label, low, high))
    return value


def _append_audit(event):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": _now_iso()}
    record.update(event)
    with open(AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


def save_summary_settings(debounce_seconds, min_interval_minutes, source="ui"):
    debounce = _validate(
        debounce_seconds, "安静等待秒数", DEBOUNCE_MIN, DEBOUNCE_MAX)
    interval = _validate(
        min_interval_minutes, "最短间隔分钟数", INTERVAL_MIN, INTERVAL_MAX)
    old = get_summary_settings()
    config.SUMMARY_DEBOUNCE_SECONDS = debounce
    config.SUMMARY_MIN_INTERVAL_MINUTES = interval
    write_json_atomic(SETTINGS_FILE, {
        "version": 1,
        "debounce_seconds": debounce,
        "min_interval_minutes": interval,
        "source": source,
        "updated_at": _now_iso(),
    })
    _append_audit({
        "event": "save",
        "by": source,
        "from": old,
        "to": get_summary_settings(),
    })
    log.info("摘要节奏已更新: 安静 %ds, 最短间隔 %d 分钟", debounce, interval)
    return get_summary_settings()


def apply_persisted():
    if not SETTINGS_FILE.exists():
        return get_summary_settings()
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("设置文件不是对象")
        debounce = _validate(
            data.get("debounce_seconds"), "安静等待秒数",
            DEBOUNCE_MIN, DEBOUNCE_MAX)
        interval = _validate(
            data.get("min_interval_minutes"), "最短间隔分钟数",
            INTERVAL_MIN, INTERVAL_MAX)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log.warning("摘要设置读取失败，使用 .env 默认值: %r", exc)
        return get_summary_settings()
    config.SUMMARY_DEBOUNCE_SECONDS = debounce
    config.SUMMARY_MIN_INTERVAL_MINUTES = interval
    log.info("摘要节奏已应用: 安静 %ds, 最短间隔 %d 分钟", debounce, interval)
    return get_summary_settings()
