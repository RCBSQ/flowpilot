import argparse
import hashlib
import json
import logging
import os
import queue
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import attachment_utils as au
import config
import locks
import tracking

TZ = timezone(timedelta(hours=8))
log = logging.getLogger("wechat_archiver")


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


def now_iso():
    return datetime.now(TZ).isoformat()


def store_path(path):
    try:
        return Path(path).relative_to(config.BASE_DIR).as_posix()
    except ValueError:
        return str(Path(path))


def resolve_path(value):
    path = Path(value)
    return path if path.is_absolute() else config.BASE_DIR / path


def write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.tmp.%d" % (path.name, os.getpid()))
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class ManifestStore:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.data = self._load()

    def _load(self):
        if not self.path.exists():
            return {"version": 1, "items": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"version": 1, "items": {}}
        if not isinstance(data.get("items"), dict):
            data["items"] = {}
        return data

    def get(self, key):
        with self._lock:
            entry = self.data["items"].get(key)
            return dict(entry) if entry else None

    def update(self, key, **fields):
        with self._lock:
            entry = self.data["items"].setdefault(key, {})
            entry.update(fields)
            entry["updated_at"] = now_iso()
            self._save_locked()

    def items(self):
        with self._lock:
            return [
                (key, dict(entry))
                for key, entry in self.data["items"].items()
            ]

    def _save_locked(self):
        write_atomic(
            self.path,
            json.dumps(self.data, ensure_ascii=False, indent=2),
        )


def load_messages():
    records = []
    if not config.MESSAGES_FILE.exists():
        return records
    with open(config.MESSAGES_FILE, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("key"):
                records.append(record)
    return records


def monitored_groups(records):
    return set(tracking.allowed_usernames(records))


def classify(record):
    if record.get("local_id") is None:
        return None
    if record.get("type") == "图片" and config.ARCHIVE_IMAGES:
        return "image", ""
    name = au.extract_attachment(record)
    if name:
        return "file", name
    return None


def slim_record(record, kind, attachment_name):
    return {
        "key": record.get("key"),
        "kind": kind,
        "chat": record.get("chat", ""),
        "username": record.get("username", ""),
        "sender": record.get("sender", ""),
        "time": record.get("time", ""),
        "ts": record.get("ts", 0),
        "type": record.get("type", ""),
        "shard": record.get("shard"),
        "local_id": record.get("local_id"),
        "attachment_name": attachment_name,
    }


class ArchiveWorker(threading.Thread):
    def __init__(self, manifest=None):
        super().__init__(daemon=True, name="wechat-archiver")
        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self.manifest = manifest or ManifestStore(config.ARCHIVE_MANIFEST)
        self.monitored = set()
        self.db = None
        self.media = None
        self._queued = set()
        self._queued_lock = threading.Lock()
        self.counters = {"archived": 0, "missing": 0, "error": 0}

    def set_monitored(self, usernames):
        self.monitored = set(usernames)

    def submit(self, records, force=False):
        for record in records:
            if record.get("username") not in self.monitored:
                continue
            classified = classify(record)
            if not classified:
                continue
            key = record.get("key")
            entry = self.manifest.get(key)
            if not force and entry and entry.get("status") == "archived":
                continue
            with self._queued_lock:
                if key in self._queued:
                    continue
                self._queued.add(key)
            kind, attachment = classified
            self.queue.put(("archive", slim_record(record, kind, attachment)))

    def request_reclassify(self, mapping):
        if mapping:
            self.queue.put(("reclassify", mapping))

    def stop(self):
        self.stop_event.set()
        self.queue.put(None)

    def run(self):
        retry_seconds = config.ARCHIVE_RETRY_MINUTES * 60
        while not self.stop_event.is_set():
            try:
                job = self.queue.get(timeout=retry_seconds)
            except queue.Empty:
                self.retry_scan()
                self.write_missing()
                continue
            if job is None:
                self.queue.task_done()
                break
            action, payload = job
            try:
                if action == "archive":
                    self.archive_one(payload)
                elif action == "retry":
                    self.archive_one(payload)
                elif action == "reclassify":
                    self.reclassify(payload)
            except Exception as exc:  # noqa: BLE001
                log.exception("归档任务失败: %r", exc)
            finally:
                key = payload.get("key") if isinstance(payload, dict) else None
                if key:
                    with self._queued_lock:
                        self._queued.discard(key)
                self.queue.task_done()

    def _ensure_media(self):
        from wechatauto import MediaDownloader, WeChatDB

        if self.media is not None:
            return
        self.db = WeChatDB()
        self.media = MediaDownloader(
            self.db, save_dir=str(config.ARCHIVE_STAGING_DIR))

    def _entry_record(self, item):
        return {
            "key": item["key"],
            "kind": item["kind"],
            "chat": item.get("chat", ""),
            "username": item.get("username", ""),
            "sender": item.get("sender", ""),
            "time": item.get("time", ""),
            "ts": item.get("ts", 0),
            "type": item.get("type", ""),
            "shard": item.get("shard"),
            "local_id": item.get("local_id"),
            "attachment_name": item.get("attachment_name", ""),
            "preferred_category": item.get("preferred_category", ""),
        }

    def archive_one(self, item):
        key = item["key"]
        entry = self.manifest.get(key) or {}
        if entry.get("status") == "archived":
            return
        staging = config.ARCHIVE_STAGING_DIR / hashlib.md5(
            key.encode("utf-8")).hexdigest()[:16]
        staging.mkdir(parents=True, exist_ok=True)
        try:
            self._ensure_media()
            if item["kind"] == "file":
                source = self.media.download_file(
                    item["username"], item["local_id"],
                    save_dir=str(staging), shard=item.get("shard"))
            else:
                source = self.media.download_image(
                    item["username"], item["local_id"],
                    save_dir=str(staging), shard=item.get("shard"),
                    tier="best")
        except Exception as exc:  # noqa: BLE001
            self._mark(key, item, "error", str(exc)[:500])
            shutil.rmtree(staging, ignore_errors=True)
            return

        if not source:
            self._mark(key, item, "missing", "微信本地没有该附件")
            shutil.rmtree(staging, ignore_errors=True)
            return

        source = Path(source)
        if not source.exists() or not au.ensure_within(staging, source):
            self._mark(key, item, "error", "下载结果路径异常")
            shutil.rmtree(staging, ignore_errors=True)
            return

        ts = float(item.get("ts") or 0)
        date_text = (
            datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")
            if ts else datetime.now(TZ).strftime("%Y-%m-%d")
        )
        chat = au.sanitize_component(item.get("chat") or "未知群")
        preferred = entry.get("preferred_category") or entry.get("category")
        category = au.normalize_category(preferred)
        if item["kind"] == "image":
            suffix = source.suffix or ".jpg"
            filename = "image_%s%s" % (item["local_id"], suffix)
            fidelity = "best"
        else:
            filename = item.get("attachment_name") or source.name
            fidelity = ""
        filename = au.sanitize_component(filename, fallback="附件")
        target_dir = config.ATTACHMENTS_DIR / date_text / chat / category
        target_dir.mkdir(parents=True, exist_ok=True)
        target = au.unique_path(target_dir / filename)
        if not au.ensure_within(config.ATTACHMENTS_DIR, target):
            self._mark(key, item, "error", "目标路径越界")
            shutil.rmtree(staging, ignore_errors=True)
            return
        try:
            shutil.move(str(source), str(target))
        except OSError as exc:
            self._mark(key, item, "error", "移动失败: %s" % exc)
            shutil.rmtree(staging, ignore_errors=True)
            return
        shutil.rmtree(staging, ignore_errors=True)
        self.manifest.update(
            key,
            status="archived",
            record=self._entry_record(item),
            kind=item["kind"],
            chat=item.get("chat", ""),
            sender=item.get("sender", ""),
            time=item.get("time", ""),
            date=date_text,
            category=category,
            preferred_category=entry.get("preferred_category", ""),
            archived_path=store_path(target),
            size=target.stat().st_size,
            fidelity=fidelity,
            attempts=int(entry.get("attempts", 0)) + 1,
            last_error="",
        )
        self.counters["archived"] += 1
        log.info("已归档 %s -> %s", key, target)

    def _mark(self, key, item, status, reason):
        entry = self.manifest.get(key) or {}
        preferred = (
            item.get("preferred_category")
            or entry.get("preferred_category", "")
        )
        self.manifest.update(
            key,
            status=status,
            record=self._entry_record(item),
            kind=item["kind"],
            chat=item.get("chat", ""),
            sender=item.get("sender", ""),
            time=item.get("time", ""),
            category=entry.get("category") or au.DEFAULT_CATEGORY,
            preferred_category=preferred,
            archived_path=entry.get("archived_path", ""),
            attempts=int(entry.get("attempts", 0)) + 1,
            last_error=reason,
        )
        self.counters[status] = self.counters.get(status, 0) + 1
        log.warning("附件 %s 状态=%s: %s", key, status, reason)

    def reclassify(self, mapping):
        changed = 0
        for key, value in mapping.items():
            category = au.normalize_category(value)
            entry = self.manifest.get(key)
            if not entry:
                continue
            entry["preferred_category"] = category
            if entry.get("status") != "archived":
                self.manifest.update(key, preferred_category=category)
                continue
            if entry.get("category") == category:
                self.manifest.update(key, preferred_category=category)
                continue
            old_rel = entry.get("archived_path")
            if not old_rel:
                self.manifest.update(key, preferred_category=category)
                continue
            old_path = resolve_path(old_rel)
            if not old_path.exists():
                self.manifest.update(key, preferred_category=category)
                continue
            date_text = entry.get("date") or datetime.now(TZ).strftime("%Y-%m-%d")
            chat = au.sanitize_component(entry.get("chat") or "未知群")
            target_dir = config.ATTACHMENTS_DIR / date_text / chat / category
            target = au.unique_path(target_dir / old_path.name)
            if not au.ensure_within(config.ATTACHMENTS_DIR, target):
                continue
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_path), str(target))
            except OSError as exc:
                log.warning("移动分类失败 %s: %s", key, exc)
                continue
            self.manifest.update(
                key,
                category=category,
                preferred_category=category,
                archived_path=store_path(target),
            )
            changed += 1
            log.info("已归类 %s -> %s", key, category)
        return changed

    def retry_scan(self):
        for key, entry in self.manifest.items():
            if entry.get("status") not in {"missing", "error"}:
                continue
            record = entry.get("record")
            if not record:
                continue
            with self._queued_lock:
                if key in self._queued:
                    continue
                self._queued.add(key)
            item = dict(record)
            item["key"] = key
            item["preferred_category"] = entry.get("preferred_category", "")
            self.queue.put(("retry", item))

    def write_missing(self):
        lines = ["# 未归档附件", ""]
        for key, entry in self.manifest.items():
            if entry.get("status") not in {"missing", "error"}:
                continue
            record = entry.get("record") or {}
            lines.append(
                "- [%s] %s / %s（%s）：%s" % (
                    entry.get("status"),
                    entry.get("chat") or "?",
                    record.get("sender") or "?",
                    record.get("time") or "",
                    entry.get("archived_path") or record.get("attachment_name")
                    or "图片",
                )
            )
            reason = entry.get("last_error")
            if reason:
                lines.append("  - 原因：%s" % reason)
        lines += [
            "",
            "在微信里打开对应文件/图片后，重新运行归档即可重试。",
            "",
        ]
        write_atomic(config.ARCHIVE_MISSING_FILE, "\n".join(lines))

    def backlog_scan(self, records=None):
        records = records if records is not None else load_messages()
        groups = monitored_groups(records)
        self.set_monitored(groups)
        self.submit(records)
        return len(groups)


def wait_queue(worker, timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if worker.queue.unfinished_tasks == 0:
            return True
        time.sleep(0.2)
    return False


def main(argv=None):
    setup_console()
    setup_logging()
    parser = argparse.ArgumentParser(description="归档监控群里的文件与图片")
    parser.add_argument("--dry-run", action="store_true", help="只列出待归档项")
    parser.add_argument("--once", action="store_true", help="扫描积压并归档一次")
    parser.add_argument("--retry", action="store_true", help="重试缺失/失败项")
    parser.add_argument("--missing", action="store_true", help="输出未归档清单")
    args = parser.parse_args(argv)

    records = load_messages()
    groups = monitored_groups(records)
    if args.missing:
        worker = ArchiveWorker()
        worker.write_missing()
        print("已更新：%s" % config.ARCHIVE_MISSING_FILE)
        return 0

    if args.dry_run:
        print("监控群：%s" % (", ".join(sorted(groups)) or "(无)"))
        count = 0
        for record in records:
            if record.get("username") not in groups:
                continue
            classified = classify(record)
            if not classified:
                continue
            kind, name = classified
            if kind == "image":
                name = "image_%s" % record.get("local_id")
            print("- [%s] %s / %s: %s" % (
                record.get("time"), record.get("chat"),
                record.get("sender"), name))
            count += 1
        print("共 %d 个待归档附件" % count)
        return 0

    if not (args.once or args.retry):
        print("请指定 --once / --retry / --dry-run / --missing")
        return 2

    if not locks.try_acquire(config.SERVICE_LOCK_FILE, stale_seconds=3600):
        print("后台服务正在运行，请先停止服务再手动归档。", file=sys.stderr)
        return 3
    try:
        worker = ArchiveWorker()
        worker.set_monitored(groups)
        worker.start()
        if args.once:
            worker.submit(records)
        if args.retry:
            worker.retry_scan()
        wait_queue(worker, timeout=600)
        worker.write_missing()
        worker.stop()
        worker.join(timeout=10)
        print("归档完成：archived=%d missing=%d error=%d" % (
            worker.counters.get("archived", 0),
            worker.counters.get("missing", 0),
            worker.counters.get("error", 0),
        ))
        print("清单：%s" % config.ARCHIVE_MANIFEST)
        return 0
    finally:
        locks.release(config.SERVICE_LOCK_FILE)


if __name__ == "__main__":
    sys.exit(main())
