import argparse
import hashlib
import json
import logging
import os
import queue
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
import locks
from todos import TodoStore

TZ = timezone(timedelta(hours=8))
TARGET = "filehelper"
TOKEN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CONFIRM_RE = re.compile(r"确认\s*([0-9A-Za-z]{4})")
log = logging.getLogger("wechat_notifier")


def setup_console():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(
                encoding="utf-8", errors="replace", line_buffering=True
            )
        except (AttributeError, ValueError):
            pass


def setup_logging():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.propagate = False
    if log.handlers:
        return
    handler = logging.FileHandler(config.LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)


def iso(moment=None):
    return (moment or datetime.now(TZ)).isoformat()


def _normalize(text):
    return (text or "").replace("\r\n", "\n").strip()


def store_path(path):
    try:
        return Path(path).relative_to(config.BASE_DIR).as_posix()
    except ValueError:
        return str(Path(path))


def write_json_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.tmp.%d" % (path.name, os.getpid()))
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_json(path, default):
    path = Path(path)
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def append_audit(event):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": iso()}
    record.update(event)
    with open(config.NOTIFY_AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


def load_pending():
    return load_json(config.PENDING_NOTIFY_FILE, {"status": "none"})


def save_pending(pending):
    pending["updated_at"] = iso()
    write_json_atomic(config.PENDING_NOTIFY_FILE, pending)


def load_manifest():
    return load_json(config.ARCHIVE_MANIFEST, {"items": {}})


def attachment_stats(items):
    manifest = load_manifest().get("items", {})
    archived = missing = unknown = 0
    for item in items:
        name = item.get("attachment_name")
        if not name:
            continue
        entry = manifest.get(item.get("message_key"))
        if not entry:
            unknown += 1
        elif entry.get("status") == "archived":
            archived += 1
        elif entry.get("status") in {"missing", "error"}:
            missing += 1
        else:
            unknown += 1
    return archived, missing, unknown


def new_token(previous=""):
    while True:
        token = "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(4))
        if token != previous:
            return token


def build_digest_text(items, token=None, carried=0):
    archived, missing, unknown = attachment_stats(items)
    lines = [
        "【微信工作摘要 %s】共 %d 条" % (
            datetime.now(TZ).strftime("%m-%d %H:%M"), len(items)),
    ]
    for index, item in enumerate(items[:config.NOTIFY_MAX_ITEMS], 1):
        title = str(item.get("title") or "未命名事项")[:60]
        category = item.get("category") or "其他"
        line = "%d. [%s] %s" % (index, category, title)
        deadline = item.get("deadline") or item.get("deadline_text")
        if deadline:
            line += "｜截止 %s" % str(deadline)[:24]
        lines.append(line)
    if len(items) > config.NOTIFY_MAX_ITEMS:
        lines.append("…另有 %d 条，见摘要文件" % (
            len(items) - config.NOTIFY_MAX_ITEMS))
    if archived or missing or unknown:
        lines.append("附件：已归档 %d，缺失 %d，待处理 %d" % (
            archived, missing, unknown))
    if carried:
        lines.append("另有 %d 条此前未确认，本次确认会一并写入待办。" % carried)
    lines.append("回复：确认 %s" % token if token else "回复：/确认")
    return "\n".join(lines)


def build_receipt(todo_path, total_count, prefix="已确认"):
    manifest = load_manifest().get("items", {})
    archived = sum(
        1 for entry in manifest.values()
        if entry.get("status") == "archived")
    missing = sum(
        1 for entry in manifest.values()
        if entry.get("status") in {"missing", "error"})
    lines = [
        "%s，待办已更新：%s（当前 %d 条）" % (
            prefix, todo_path, total_count),
        "附件：已归档 %d，缺失 %d" % (archived, missing),
    ]
    if missing:
        lines.append("缺失附件请在微信打开后再归档。")
    return "\n".join(lines)


def text_hash(text):
    return hashlib.sha256(_normalize(text).encode("utf-8")).hexdigest()


def load_outbox():
    data = load_json(config.OUTBOX_FILE, {"items": []})
    if not isinstance(data.get("items"), list):
        data["items"] = []
    return data


def record_outbound(text, result):
    data = load_outbox()
    digest = text_hash(text)
    key = None
    if result.get("shard") is not None and result.get("local_id") is not None:
        key = "%s:%s" % (result.get("shard"), result.get("local_id"))
    entry = next(
        (item for item in data["items"] if item.get("hash") == digest), None)
    if entry is None:
        entry = {"hash": digest, "key": None, "seq": 0,
                 "preview": _normalize(text)[:80]}
        data["items"].append(entry)
    entry["ts"] = iso()
    if key:
        entry["key"] = key
    if result.get("verified") and result.get("seq"):
        entry["seq"] = int(result.get("seq") or 0)
    data["items"] = data["items"][-100:]
    write_json_atomic(config.OUTBOX_FILE, data)


def is_outbound_record(record):
    data = load_outbox()
    content = _normalize(record.get("content") or "")
    digest = text_hash(content)
    record_key = record.get("key")
    record_seq = int(record.get("sort_seq") or 0)
    for item in data["items"]:
        if item.get("hash") == digest:
            return True
        if record_key and item.get("key") == record_key:
            return True
        if record_seq and int(item.get("seq") or 0) == record_seq:
            return True
    return False


class Notifier(threading.Thread):
    def __init__(self, todo_store=None):
        super().__init__(daemon=True, name="wechat-notifier")
        setup_logging()
        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self.db = None
        self.gui = None
        self.self_username = ""
        self.todo_store = todo_store

    def send_digest(self, tasks):
        self.queue.put(("digest", tasks))

    def send_reply(self, text):
        self.queue.put(("reply", text))

    def handle_messages(self, records):
        rows = [r for r in records if r.get("username") == TARGET]
        if rows:
            self.queue.put(("messages", rows))

    def stop(self):
        self.stop_event.set()
        self.queue.put(None)

    def run(self):
        try:
            self._reconcile_startup()
        except Exception as exc:  # noqa: BLE001
            log.exception("启动恢复失败: %r", exc)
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
                elif kind == "messages":
                    self._handle_messages(payload)
                elif kind == "reply":
                    self._send_reply(payload)
            except Exception as exc:  # noqa: BLE001
                log.exception("通知任务失败: %r", exc)
            finally:
                self.queue.task_done()

    def _ensure_db(self):
        from wechatauto import WeChatDB

        if self.db is None:
            self.db = WeChatDB()
            info = self.db.get_self_info() or {}
            self.self_username = str(info.get("username") or "")

    def _ensure_gui(self):
        from wechatauto import WeChatGUI

        if self.gui is None:
            self.gui = WeChatGUI()

    def _filehelper_seq(self):
        messages = self.db.get_messages(TARGET, limit=5) or []
        return max(
            (int(m.get("sort_seq") or 0) for m in messages), default=0)

    def _send_text(self, text, before_seq=None):
        self._ensure_db()
        before = (
            int(before_seq) if before_seq is not None
            else self._filehelper_seq()
        )
        record_outbound(text, {"seq": before})
        try:
            self._ensure_gui()
            response = self.gui.send_msg(text, who=TARGET, verify=False)
            if isinstance(response, dict):
                log.info("发送返回 status=%s message=%s",
                         response.get("status"), response.get("message"))
            else:
                log.info("发送返回: %r", response)
        except Exception as exc:  # noqa: BLE001
            log.error("发送异常: %r", exc)
            result = {
                "verified": False, "seq": before, "before_seq": before,
                "error": str(exc)[:300],
            }
            record_outbound(text, result)
            return result
        deadline = time.time() + config.NOTIFY_VERIFY_SECONDS
        found = None
        while time.time() < deadline:
            try:
                new_rows = self.db.get_new_messages(
                    TARGET, since_seq=before, limit=200) or []
            except Exception:  # noqa: BLE001
                new_rows = []
            for message in new_rows:
                content = message.get("content") or ""
                if isinstance(content, str) and _normalize(content) == _normalize(text):
                    found = message
                    break
            if found:
                break
            time.sleep(1)
        if found:
            result = {
                "verified": True,
                "seq": int(found.get("sort_seq") or before),
                "before_seq": before,
                "shard": found.get("shard"),
                "local_id": found.get("local_id"),
                "error": "",
            }
            record_outbound(text, result)
            return result
        result = {
            "verified": False, "seq": before, "before_seq": before,
            "error": "数据库未确认（可能已发送）",
        }
        record_outbound(text, result)
        return result

    def _send_reply(self, text):
        if not config.NOTIFY_ENABLED:
            append_audit({"event": "reply_skipped_disabled"})
            return
        text = (text or "").strip()
        if not text:
            return
        if not text.startswith("【助手】"):
            text = "【助手】" + text
        result = self._send_text(text)
        append_audit({
            "event": "reply_sent" if result.get("verified")
            else "reply_unverified",
            "error": result.get("error", ""),
        })
        if not result.get("verified"):
            log.warning("助手回复未确认: %s", result.get("error"))

    def _send_digest(self, tasks):
        if not config.NOTIFY_ENABLED:
            append_audit({"event": "skip_disabled"})
            return
        items = tasks.get("items") or []
        if config.NOTIFY_SKIP_EMPTY and not items:
            append_audit({"event": "skip_empty"})
            return
        previous = load_pending()
        if previous.get("status") in {"pending", "sending"}:
            previous["status"] = "superseded"
            save_pending(previous)
            append_audit({"event": "superseded",
                          "token": previous.get("token")})
        token = new_token(previous.get("token", ""))
        text = build_digest_text(items, token)
        try:
            self._ensure_db()
            before = self._filehelper_seq()
        except Exception as exc:  # noqa: BLE001
            log.error("读取文件传输助手水位失败: %r", exc)
            append_audit({"event": "send_failed", "reason": str(exc)[:300]})
            return
        pending = {
            "version": 1,
            "status": "sending",
            "token": token,
            "digest_path": tasks.get("digest", ""),
            "items": items,
            "sent_text": text,
            "created_at": iso(),
            "expires_at": iso(
                datetime.now(TZ) + timedelta(hours=config.CONFIRM_EXPIRES_HOURS)),
            "before_seq": before,
            "sent_seq": before,
            "verified": False,
            "sent_at": "",
            "todo_path": "",
            "receipt_attempted": False,
        }
        save_pending(pending)
        append_audit({"event": "send_start", "token": token,
                      "items": len(items)})
        result = self._send_text(text, before_seq=before)
        pending["status"] = "pending"
        pending["verified"] = result.get("verified", False)
        pending["sent_seq"] = result.get("seq", before)
        pending["sent_shard"] = result.get("shard")
        pending["sent_local_id"] = result.get("local_id")
        pending["sent_at"] = iso()
        pending["last_error"] = result.get("error", "")
        save_pending(pending)
        append_audit({
            "event": "send_done" if result.get("verified") else "send_unverified",
            "token": token,
            "sent_seq": pending["sent_seq"],
            "error": result.get("error", ""),
        })
        if result.get("verified"):
            log.info("摘要已发送并确认 token=%s", token)
        else:
            log.warning("摘要发送未确认 token=%s: %s",
                        token, result.get("error"))

    def _expire_pending(self, pending):
        try:
            expires = datetime.fromisoformat(pending.get("expires_at"))
        except (TypeError, ValueError, AttributeError):
            return pending
        if datetime.now(TZ) >= expires and pending.get("status") == "pending":
            pending["status"] = "expired"
            save_pending(pending)
            append_audit({"event": "expired", "token": pending.get("token")})
        return pending

    def _handle_messages(self, records):
        pending = load_pending()
        if pending.get("status") != "pending":
            return
        pending = self._expire_pending(pending)
        if pending.get("status") != "pending":
            return
        threshold = max(
            int(pending.get("sent_seq") or 0),
            int(pending.get("before_seq") or 0),
        )
        for record in sorted(records, key=lambda r: int(r.get("sort_seq") or 0)):
            if record.get("username") != TARGET or not record.get("is_self"):
                continue
            if record.get("type") not in {"文本", "文字", "text"}:
                continue
            content = (record.get("content") or "").strip()
            match = CONFIRM_RE.fullmatch(content)
            if not match:
                continue
            if int(record.get("sort_seq") or 0) <= threshold:
                continue
            token = match.group(1).upper()
            if token != pending.get("token"):
                append_audit({"event": "confirm_wrong_token"})
                continue
            pending["status"] = "confirmed"
            pending["confirmed_at"] = iso()
            pending["confirm_key"] = record.get("key")
            save_pending(pending)
            append_audit({"event": "confirmed", "token": token})
            try:
                store = self.todo_store or TodoStore()
                merged = store.merge_digest_items(pending.get("items") or [])
                todo_path = store_path(config.TODO_RENDER_FILE)
                receipt = build_receipt(todo_path, merged.get("total", 0))
                pending["todo_path"] = todo_path
            except Exception as exc:  # noqa: BLE001
                log.exception("生成待办失败: %r", exc)
                receipt = "已确认，但待办生成失败，请查看日志。"
                pending["todo_path"] = ""
            pending["receipt_attempted"] = True
            save_pending(pending)
            if config.NOTIFY_ENABLED:
                result = self._send_text(receipt)
                append_audit({
                    "event": "receipt_sent" if result.get("verified")
                    else "receipt_unverified",
                    "token": token,
                    "error": result.get("error", ""),
                })
            return

    def _expire_tick(self):
        pending = load_pending()
        if pending.get("status") == "pending":
            self._expire_pending(pending)

    def _reconcile_startup(self):
        pending = load_pending()
        if pending.get("status") == "sending":
            self._ensure_db()
            before = int(pending.get("before_seq") or 0)
            text = pending.get("sent_text") or ""
            try:
                rows = self.db.get_new_messages(
                    TARGET, since_seq=before, limit=50) or []
            except Exception:  # noqa: BLE001
                rows = []
            found = next(
                (m for m in rows
                 if _normalize(m.get("content") or "") == _normalize(text)),
                None)
            pending["status"] = "pending"
            pending["verified"] = bool(found)
            if found:
                pending["sent_seq"] = int(found.get("sort_seq") or before)
                pending["sent_shard"] = found.get("shard")
                pending["sent_local_id"] = found.get("local_id")
            save_pending(pending)
            append_audit({"event": "reconciled",
                          "verified": bool(found)})
        if pending.get("status") == "pending":
            self._expire_pending(pending)


def ensure_service_stopped():
    if locks.lock_active(config.SERVICE_LOCK_FILE, stale_seconds=21600):
        print("后台服务正在运行，请先停止服务再发送。", file=sys.stderr)
        return False
    return True


def main(argv=None):
    setup_console()
    setup_logging()
    parser = argparse.ArgumentParser(description="微信摘要发送与确认")
    parser.add_argument("--test-send", metavar="TEXT",
                        help="向文件传输助手发送一条测试文本")
    parser.add_argument("--show-pending", action="store_true",
                        help="显示待确认状态")
    parser.add_argument("--resend-pending", action="store_true",
                        help="人工重发待确认摘要")
    parser.add_argument("--send-current", action="store_true",
                        help="按当前 tasks.json 发送摘要并等待确认")
    args = parser.parse_args(argv)

    if args.show_pending:
        pending = load_pending()
        pending.pop("items", None)
        pending.pop("sent_text", None)
        print(json.dumps(pending, ensure_ascii=False, indent=2))
        return 0

    if not ensure_service_stopped():
        return 3

    if args.test_send:
        if not config.NOTIFY_ENABLED:
            print("NOTIFY_ENABLED=false，已禁用发送。", file=sys.stderr)
            return 2
        notifier = Notifier()
        result = notifier._send_text(args.test_send)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("verified") else 1

    if args.send_current:
        if not config.NOTIFY_ENABLED:
            print("NOTIFY_ENABLED=false，已禁用发送。", file=sys.stderr)
            return 2
        tasks = load_json(config.TASKS_FILE, {})
        if not tasks.get("items"):
            print("tasks.json 没有事项，未发送。", file=sys.stderr)
            return 2
        notifier = Notifier()
        notifier._send_digest(tasks)
        pending = load_pending()
        print(json.dumps({
            "status": pending.get("status"),
            "token": pending.get("token"),
            "verified": pending.get("verified"),
            "expires_at": pending.get("expires_at"),
        }, ensure_ascii=False, indent=2))
        return 0 if pending.get("status") == "pending" else 1

    if args.resend_pending:
        if not config.NOTIFY_ENABLED:
            print("NOTIFY_ENABLED=false，已禁用发送。", file=sys.stderr)
            return 2
        pending = load_pending()
        if pending.get("status") != "pending":
            print("没有待确认的摘要。", file=sys.stderr)
            return 2
        notifier = Notifier()
        result = notifier._send_text(pending.get("sent_text") or "")
        pending["verified"] = result.get("verified", False)
        pending["sent_seq"] = result.get("seq", pending.get("sent_seq"))
        pending["sent_shard"] = result.get("shard")
        pending["sent_local_id"] = result.get("local_id")
        pending["sent_at"] = iso()
        pending["last_error"] = result.get("error", "")
        save_pending(pending)
        append_audit({"event": "manual_resend",
                      "verified": bool(result.get("verified"))})
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("verified") else 1

    print("请指定 --test-send / --show-pending / --resend-pending")
    return 2


if __name__ == "__main__":
    sys.exit(main())
