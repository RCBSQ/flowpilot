import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime

import config
import summarizer

log = logging.getLogger("wechat_summary_worker")


def setup_logging():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.propagate = False
    if log.handlers:
        return
    handler = logging.FileHandler(config.LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)


def has_unsummarized():
    records = summarizer.load_messages()
    chats = summarizer.selected_chats(records)
    if not chats:
        return False
    state = summarizer.load_state()
    now = datetime.now(summarizer.TZ)
    selected = summarizer.select_new(records, state, chats, now, hours=999999)
    return bool(selected)


class SummaryScheduler(threading.Thread):
    def __init__(self, archiver, notifier=None):
        super().__init__(daemon=True, name="wechat-summary")
        setup_logging()
        self.archiver = archiver
        self.notifier = notifier
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self.last_msg_at = 0.0
        self.last_attempt = 0.0

    def notify(self):
        self.last_msg_at = time.time()
        self.wake.set()

    def kick(self):
        self.wake.set()

    def stop(self):
        self.stop_event.set()
        self.wake.set()

    def _run_summary(self):
        started = time.time()
        command = [sys.executable, str(config.BASE_DIR / "summarizer.py")]
        try:
            result = subprocess.run(
                command,
                cwd=str(config.BASE_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=config.SUMMARY_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            log.error("摘要子进程超时")
            return None
        output = (result.stdout or "") + (result.stderr or "")
        if output.strip():
            log.info("摘要输出: %s", output.strip()[:4000])
        if result.returncode == 0:
            return started
        if result.returncode == 3:
            log.warning("摘要锁被占用，稍后重试")
        else:
            log.error("摘要失败，退出码 %d", result.returncode)
        return None

    def _reclassify(self, started_at):
        try:
            mtime = config.TASKS_FILE.stat().st_mtime
        except OSError:
            return
        if mtime < started_at - 1:
            return
        try:
            data = json.loads(config.TASKS_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        mapping = {}
        for item in data.get("items", []):
            if not isinstance(item, dict):
                continue
            if not item.get("attachment_name"):
                continue
            key = item.get("message_key")
            category = item.get("category")
            if key and category:
                mapping[key] = category
        if mapping:
            self.archiver.request_reclassify(mapping)

    def _notify_digest(self, started_at):
        if self.notifier is None:
            return
        try:
            mtime = config.TASKS_FILE.stat().st_mtime
            if mtime < started_at - 1:
                return
            data = json.loads(config.TASKS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("读取 tasks.json 失败，跳过发送: %s", exc)
            return
        self.notifier.send_digest(data)

    def run(self):
        if has_unsummarized():
            self.notify()
        while not self.stop_event.is_set():
            self.wake.wait(timeout=10)
            self.wake.clear()
            if self.stop_event.is_set():
                break
            if not self.last_msg_at:
                continue
            quiet_left = (
                config.SUMMARY_DEBOUNCE_SECONDS
                - (time.time() - self.last_msg_at)
            )
            if quiet_left > 0:
                self.stop_event.wait(min(quiet_left, 5))
                continue
            if time.time() - self.last_attempt < (
                    config.SUMMARY_MIN_INTERVAL_MINUTES * 60):
                continue
            if not has_unsummarized():
                self.last_msg_at = 0.0
                continue
            self.last_attempt = time.time()
            started = self._run_summary()
            if started is not None:
                self._reclassify(started)
                self._notify_digest(started)
                log.info("后台摘要完成")
            if has_unsummarized():
                self.last_msg_at = time.time()
            else:
                self.last_msg_at = 0.0
