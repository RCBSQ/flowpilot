import json
import logging
import queue
import re
import threading
from datetime import datetime, timedelta, timezone

import config
import digest_pending
from todos import TodoStore, origin_key

TZ = timezone(timedelta(hours=8))
CONFIRM_RE = re.compile(r"^[／/]确认\s*(.*?)\s*[。！!]?$")
LEGACY_CONFIRM_RE = re.compile(r"确认[。！!]?")
log = logging.getLogger("wechat_qq_notifier")

load_pending = digest_pending.load_pending
save_pending = digest_pending.save_pending
merge_pending_items = digest_pending.merge_pending_items


def iso(moment=None):
    return (moment or datetime.now(TZ)).isoformat()


def append_audit(event):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": iso()}
    record.update(event)
    with open(config.QQ_AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


class QQNotifier(threading.Thread):
    def __init__(self, channel, todo_store=None):
        super().__init__(daemon=True, name="qq-notifier")
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        log.setLevel(logging.INFO)
        log.propagate = False
        if not log.handlers:
            handler = logging.FileHandler(config.LOG_FILE, encoding="utf-8")
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            log.addHandler(handler)
        self.channel = channel
        self.todo_store = todo_store
        self.queue = queue.Queue()
        self.stop_event = threading.Event()

    def send_digest(self, tasks):
        self.queue.put(("digest", tasks))

    def send_reply(self, text, passive_msg_id=None):
        self.queue.put(("reply", (text, passive_msg_id)))

    def handle_message(self, record):
        self.queue.put(("message", record))

    def stop(self):
        self.stop_event.set()
        self.queue.put(None)

    def run(self):
        try:
            self._reconcile_startup()
        except Exception as exc:  # noqa: BLE001
            log.exception("QQ 通知启动恢复失败: %r", exc)
        while not self.stop_event.is_set():
            try:
                job = self.queue.get(timeout=30)
            except queue.Empty:
                self._expire_tick()
                continue
            if job is None:
                self.queue.task_done()
                break
            kind, payload = job
            try:
                if kind == "digest":
                    self._send_digest(payload)
                elif kind == "reply":
                    text, passive = payload
                    self._send_reply(text, passive)
                elif kind == "message":
                    self._handle_message(payload)
            except Exception as exc:  # noqa: BLE001
                log.exception("QQ 通知任务失败: %r", exc)
            finally:
                self.queue.task_done()

    def _send_text(self, text, passive_msg_id=None):
        return self.channel.send_text(text, passive_msg_id=passive_msg_id)

    def _send_reply(self, text, passive_msg_id=None):
        text = (text or "").strip()
        if not text:
            return
        result = self._send_text(text, passive_msg_id)
        append_audit({
            "event": "reply_sent" if result.get("ok") else "reply_queued",
            "delivery": "passive" if result.get("passive") else (
                "queued" if result.get("queued") else "active"),
            "error": result.get("error", ""),
        })

    def _send_digest(self, tasks):
        if not config.NOTIFY_ENABLED:
            append_audit({"event": "skip_disabled"})
            return
        items = tasks.get("items") or []
        if config.NOTIFY_SKIP_EMPTY and not items:
            append_audit({"event": "skip_empty"})
            return
        previous = load_pending()
        if previous.get("status") == "pending":
            previous = digest_pending.expire(previous)
        carried = []
        if previous.get("status") in {"pending", "sending"}:
            carried = merge_pending_items(previous.get("items") or [], [])
            previous["status"] = "superseded"
            previous["superseded_at"] = iso()
            save_pending(previous)
            append_audit({"event": "superseded", "carried": len(carried)})
        combined = merge_pending_items(carried, items)
        prepared = digest_pending.prepare_items(combined)
        carried_keys = {origin_key(item) for item in carried}
        carried_count = sum(
            1 for item in prepared if origin_key(item) in carried_keys)
        text = digest_pending.build_pending_text(
            prepared, carried=carried_count)
        pending = {
            "version": 1,
            "status": "sending",
            "token": "",
            "digest_path": tasks.get("digest", ""),
            "items": prepared,
            "carried_count": carried_count,
            "sent_text": text,
            "created_at": iso(),
            "expires_at": iso(
                datetime.now(TZ) + timedelta(hours=config.CONFIRM_EXPIRES_HOURS)),
            "sent_at": "",
            "sent_msg_ids": [],
            "delivery": "",
            "last_error": "",
            "receipt_attempted": False,
        }
        save_pending(pending)
        append_audit({
            "event": "send_start",
            "items": len(items),
            "combined": len(prepared),
            "carried": carried_count,
        })
        passive = (
            self.channel.last_passive_msg_id()
            if hasattr(self.channel, "last_passive_msg_id") else None
        )
        result = self._send_text(text, passive)
        pending["status"] = "pending"
        pending["delivery"] = (
            "queued" if result.get("queued")
            else ("passive" if result.get("passive") else "proactive")
        )
        pending["sent_at"] = iso()
        pending["sent_msg_ids"] = result.get("msg_ids") or []
        pending["last_error"] = result.get("error", "")
        save_pending(pending)
        append_audit({
            "event": "send_done" if result.get("ok") else "send_queued",
            "delivery": pending["delivery"],
            "error": pending["last_error"],
        })

    def _expire(self, pending):
        return digest_pending.expire(pending)

    def _expire_tick(self):
        pending = load_pending()
        if pending.get("status") == "pending":
            digest_pending.expire(pending)

    def _handle_message(self, record):
        content = (record.get("content") or "").strip()
        match = CONFIRM_RE.fullmatch(content)
        slash = bool(match)
        legacy = bool(LEGACY_CONFIRM_RE.fullmatch(content))
        if not slash and not legacy:
            return
        if record.get("openid") and self.channel.owner_openid and \
                record.get("openid") != self.channel.owner_openid:
            append_audit({"event": "confirm_foreign_openid"})
            return
        if not slash:
            pending = load_pending()
            if pending.get("status") == "pending":
                pending = digest_pending.expire(pending)
            if pending.get("status") == "pending":
                append_audit({"event": "legacy_confirm_hint"})
                self._send_reply(
                    "确认请发送 /确认（可带编号，如 /确认 1,3）",
                    record.get("message_id"))
            return
        selection_text = match.group(1) if match else ""
        try:
            indexes = digest_pending.parse_selection(selection_text)
        except ValueError as exc:
            append_audit({"event": "confirm_bad_selection",
                          "error": str(exc)})
            self._send_reply(
                "确认格式有误：%s。示例：/确认 1,3 或 /确认 全部。" % exc,
                record.get("message_id"))
            return
        try:
            store = self.todo_store or TodoStore()
            result = digest_pending.confirm(
                store,
                indexes,
                source="qq",
                message_id=record.get("message_id"),
                record_ts=record.get("ts"),
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("QQ 确认失败: %r", exc)
            self._send_reply("确认失败，请稍后重试。", record.get("message_id"))
            return
        if not result.get("ok"):
            if result.get("silent"):
                return
            append_audit({"event": "confirm_failed",
                          "error": result.get("error", "")})
            self._send_reply(result.get("error") or "确认失败",
                             record.get("message_id"))
            return
        sent = self._send_text(
            result.get("receipt") or "已确认", record.get("message_id"))
        append_audit({
            "event": "receipt_sent" if sent.get("ok") else "receipt_queued",
            "error": sent.get("error", ""),
        })

    def _reconcile_startup(self):
        pending = load_pending()
        if pending.get("status") == "sending":
            pending["status"] = "pending"
            pending["delivery"] = pending.get("delivery") or "unknown"
            save_pending(pending)
            append_audit({"event": "reconciled"})
        if pending.get("status") == "pending":
            self._expire(pending)
