import hashlib
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config

TZ = timezone(timedelta(hours=8))
_RLOCK = threading.RLock()
EDITABLE_FIELDS = {
    "title", "detail", "deadline", "deadline_text",
    "category", "course", "action",
}
ITEM_FIELDS = (
    "category", "title", "detail", "deadline", "deadline_text",
    "course", "source_chat", "sender", "message_key", "shard",
    "local_id", "attachment_name", "confidence", "action",
)


def iso(moment=None):
    return (moment or datetime.now(TZ)).isoformat()


def store_path(path):
    try:
        return Path(path).relative_to(config.BASE_DIR).as_posix()
    except ValueError:
        return str(Path(path))


def load_json(path, default):
    path = Path(path)
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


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


def write_text_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.tmp.%d" % (path.name, os.getpid()))
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def append_audit(event):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": iso()}
    record.update(event)
    with open(config.TODO_AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


def _origin(item):
    if item.get("origin_key"):
        return str(item["origin_key"])
    if item.get("message_key"):
        return str(item["message_key"])
    if item.get("_key"):
        return str(item["_key"])
    raw = "%s|%s|%s" % (
        item.get("title"), item.get("deadline"), item.get("source_chat"))
    return "h:%s" % hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def origin_key(item):
    return _origin(item)


def _confidence(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class TodoStore:
    def __init__(self, path=None):
        self.path = Path(path or config.TODO_STORE_FILE)
        self.data = None

    def _ensure(self):
        if self.data is not None:
            return
        data = None
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                backup = self.path.with_name(
                    "%s.corrupt.%s" % (self.path.name,
                                       datetime.now(TZ).strftime("%Y%m%d%H%M%S")))
                try:
                    os.replace(self.path, backup)
                except OSError:
                    pass
                data = None
        if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
            data = self._migrate()
        data.setdefault("version", 1)
        data.setdefault("next_id", len(data["items"]) + 1)
        self.data = data

    def _migrate(self):
        collected = {}
        for sidecar in sorted(config.TODO_DIR.glob("*.items.json")):
            payload = load_json(sidecar, {})
            if not isinstance(payload, dict):
                continue
            for key, item in payload.items():
                if not isinstance(item, dict):
                    continue
                origin = _origin(item) if item.get("message_key") else str(
                    item.get("_key") or key)
                candidate = dict(item)
                candidate["origin_key"] = origin
                try:
                    confidence = float(candidate.get("confidence") or 0)
                except (TypeError, ValueError):
                    confidence = 0.0
                old = collected.get(origin)
                old_conf = -1.0
                if old:
                    try:
                        old_conf = float(old.get("confidence") or 0)
                    except (TypeError, ValueError):
                        old_conf = -1.0
                if old is None or confidence >= old_conf:
                    collected[origin] = candidate
        tasks = load_json(config.TASKS_FILE, {})
        for item in tasks.get("items", []):
            if not isinstance(item, dict):
                continue
            origin = _origin(item)
            if origin not in collected:
                collected[origin] = dict(item, origin_key=origin)

        ordered = sorted(
            collected.values(),
            key=lambda x: (x.get("deadline") or "9999", x.get("title") or ""),
        )
        items = {}
        for index, item in enumerate(ordered, 1):
            todo_id = "T%d" % index
            items[todo_id] = self._new_item_record(item, todo_id)
        data = {
            "version": 1,
            "next_id": len(items) + 1,
            "updated_at": iso(),
            "items": items,
        }
        write_json_atomic(self.path, data)
        append_audit({"event": "migrated", "count": len(items)})
        self._render_markdown(data)
        return data

    def _new_item_record(self, item, todo_id):
        record = {"id": todo_id}
        for field in ITEM_FIELDS:
            record[field] = item.get(field, "")
        record["confidence"] = _confidence(item.get("confidence"))
        record["status"] = item.get("status")
        if record["status"] not in {"open", "done"}:
            record["status"] = "open"
        record["created_at"] = item.get("created_at") or item.get(
            "confirmed_at") or iso()
        record["updated_at"] = iso()
        record["done_at"] = item.get("done_at") or ""
        record["done_by"] = item.get("done_by") or ""
        record["origin_key"] = _origin(item)
        record["manual_edit"] = bool(item.get("manual_edit", False))
        return record

    def _save(self):
        self.data["updated_at"] = iso()
        write_json_atomic(self.path, self.data)
        self._render_markdown(self.data)

    def _render_markdown(self, data):
        manifest = load_json(config.ARCHIVE_MANIFEST, {"items": {}}).get(
            "items", {})
        open_items = sorted(
            (x for x in data["items"].values() if x["status"] == "open"),
            key=lambda x: (x.get("deadline") or "9999", x.get("id") or ""),
        )
        done_items = sorted(
            (x for x in data["items"].values() if x["status"] == "done"),
            key=lambda x: x.get("done_at") or "",
            reverse=True,
        )
        lines = [
            "# 待办清单",
            "",
            "- 更新时间：%s" % datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "- 未完成：%d，已完成：%d" % (len(open_items), len(done_items)),
            "",
            "## 未完成",
            "",
        ]
        if not open_items:
            lines.append("（无）")
        for item in open_items:
            lines.extend(self._markdown_item(item, manifest, done=False))
        lines += ["", "## 已完成", ""]
        if not done_items:
            lines.append("（无）")
        for item in done_items:
            lines.extend(self._markdown_item(item, manifest, done=True))
        lines.append("")
        write_text_atomic(config.TODO_RENDER_FILE, "\n".join(lines))

    def _markdown_item(self, item, manifest, done):
        box = "x" if done else " "
        lines = ["- [%s] **[%s] %s**（%s）" % (
            box, item.get("category") or "其他", item.get("title") or "未命名",
            item.get("id"))]
        if item.get("deadline") or item.get("deadline_text"):
            lines.append("  - 截止：%s" % (
                item.get("deadline") or item.get("deadline_text")))
        if item.get("detail"):
            lines.append("  - 详情：%s" % item["detail"])
        if item.get("action"):
            lines.append("  - 下一步：%s" % item["action"])
        source = item.get("source_chat") or ""
        if item.get("sender"):
            source = "%s / %s" % (source, item["sender"])
        if source:
            lines.append("  - 来源：%s" % source)
        if item.get("attachment_name"):
            entry = manifest.get(item.get("message_key"), {})
            if entry.get("status") == "archived" and entry.get("archived_path"):
                lines.append("  - 附件：%s" % entry["archived_path"])
            elif entry.get("status") in {"missing", "error"}:
                lines.append("  - 附件：%s（未归档）" % item["attachment_name"])
            else:
                lines.append("  - 附件：%s" % item["attachment_name"])
        if done and item.get("done_at"):
            lines.append("  - 完成于：%s" % item["done_at"])
        return lines

    def list(self, status=None):
        with _RLOCK:
            self._ensure()
            items = list(self.data["items"].values())
            if status:
                items = [x for x in items if x.get("status") == status]
            items.sort(key=lambda x: (
                x.get("status") != "open",
                x.get("deadline") or "9999",
                x.get("id") or "",
            ))
            return [dict(x) for x in items]

    def get(self, todo_id):
        with _RLOCK:
            self._ensure()
            if not todo_id:
                return None
            record = self.data["items"].get(str(todo_id).upper())
            return dict(record) if record else None

    def stats(self):
        with _RLOCK:
            self._ensure()
            open_count = sum(
                1 for x in self.data["items"].values() if x["status"] == "open")
            done_count = len(self.data["items"]) - open_count
            return {"open": open_count, "done": done_count}

    def find(self, query):
        with _RLOCK:
            self._ensure()
            query = (query or "").strip()
            if not query:
                return None, []
            item = self.data["items"].get(query.upper())
            if item:
                return dict(item), []
            normalized = query.casefold()
            exact = [
                x for x in self.data["items"].values()
                if (x.get("title") or "").casefold() == normalized
            ]
            if len(exact) == 1:
                return dict(exact[0]), []
            if len(exact) > 1:
                return None, [dict(x) for x in exact]
            matches = [
                x for x in self.data["items"].values()
                if normalized in (x.get("title") or "").casefold()
            ]
            if len(matches) == 1:
                return dict(matches[0]), []
            return None, [dict(x) for x in matches]

    def add(self, fields, source="user", manual=True):
        with _RLOCK:
            self._ensure()
            title = str(fields.get("title") or "").strip()
            if not title:
                raise ValueError("标题不能为空")
            todo_id = "T%d" % int(self.data["next_id"])
            self.data["next_id"] = int(self.data["next_id"]) + 1
            record = {field: fields.get(field, "") for field in ITEM_FIELDS}
            record["title"] = title
            record["category"] = record.get("category") or "其他"
            record["confidence"] = _confidence(
                fields.get("confidence"), default=1.0)
            record["id"] = todo_id
            record["status"] = "open"
            record["created_at"] = iso()
            record["updated_at"] = iso()
            record["done_at"] = ""
            record["done_by"] = ""
            record["origin_key"] = (
                str(fields.get("message_key"))
                if fields.get("message_key")
                else "manual:%s" % todo_id
            )
            record["manual_edit"] = manual
            self.data["items"][todo_id] = record
            self._save()
            append_audit({"event": "add", "id": todo_id, "by": source,
                          "title": title})
            return dict(record)

    def update(self, todo_id, source="user", **fields):
        with _RLOCK:
            self._ensure()
            key = str(todo_id).upper()
            record = self.data["items"].get(key)
            if not record:
                raise KeyError("待办不存在：%s" % todo_id)
            changes = {}
            for field in EDITABLE_FIELDS:
                if field in fields and fields[field] is not None:
                    value = str(fields[field]).strip()
                    if value != record.get(field):
                        changes[field] = (record.get(field), value)
                        record[field] = value
            if not changes:
                return dict(record), changes
            record["manual_edit"] = True
            record["updated_at"] = iso()
            self._save()
            append_audit({"event": "update", "id": key, "by": source,
                          "changes": {k: v[1] for k, v in changes.items()}})
            return dict(record), changes

    def mark_done(self, todo_id, source="user"):
        with _RLOCK:
            self._ensure()
            key = str(todo_id).upper()
            record = self.data["items"].get(key)
            if not record:
                raise KeyError("待办不存在：%s" % todo_id)
            if record["status"] == "done":
                return dict(record)
            record["status"] = "done"
            record["done_at"] = iso()
            record["done_by"] = source
            record["updated_at"] = iso()
            self._save()
            append_audit({"event": "done", "id": key, "by": source})
            return dict(record)

    def reopen(self, todo_id, source="user"):
        with _RLOCK:
            self._ensure()
            key = str(todo_id).upper()
            record = self.data["items"].get(key)
            if not record:
                raise KeyError("待办不存在：%s" % todo_id)
            record["status"] = "open"
            record["done_at"] = ""
            record["done_by"] = ""
            record["updated_at"] = iso()
            record["manual_edit"] = True
            self._save()
            append_audit({"event": "reopen", "id": key, "by": source})
            return dict(record)

    def delete(self, todo_id, source="user"):
        with _RLOCK:
            self._ensure()
            key = str(todo_id).upper()
            record = self.data["items"].pop(key, None)
            if not record:
                raise KeyError("待办不存在：%s" % todo_id)
            deleted = load_json(config.TODO_DELETED_FILE, {"items": []})
            if not isinstance(deleted.get("items"), list):
                deleted["items"] = []
            deleted["items"].append({
                "item": record,
                "deleted_at": iso(),
                "deleted_by": source,
            })
            write_json_atomic(config.TODO_DELETED_FILE, deleted)
            self._save()
            append_audit({"event": "delete", "id": key, "by": source})
            return dict(record)

    def merge_digest_items(self, items):
        added = updated = 0
        with _RLOCK:
            self._ensure()
            deleted = load_json(config.TODO_DELETED_FILE, {"items": []})
            deleted_origins = {
                _origin(entry.get("item") or {})
                for entry in deleted.get("items", [])
                if isinstance(entry, dict) and entry.get("item")
            }
            by_origin = {
                record.get("origin_key"): record
                for record in self.data["items"].values()
                if record.get("origin_key")
            }
            for item in items:
                if not isinstance(item, dict):
                    continue
                origin = _origin(item)
                if origin in deleted_origins:
                    continue
                existing = by_origin.get(origin)
                if existing:
                    changed = False
                    if existing.get("manual_edit") or existing.get("status") == "done":
                        for field in ("attachment_name", "source_chat", "sender",
                                      "detail", "category", "course"):
                            if not existing.get(field) and item.get(field):
                                existing[field] = item[field]
                                changed = True
                    else:
                        for field in (
                            "category", "title", "detail", "deadline",
                            "deadline_text", "course", "source_chat", "sender",
                            "message_key", "shard", "local_id",
                            "attachment_name", "action",
                        ):
                            value = item.get(field)
                            if value not in (None, ""):
                                existing[field] = value
                                changed = True
                        confidence = _confidence(item.get("confidence"))
                        if confidence >= _confidence(existing.get("confidence")):
                            existing["confidence"] = confidence
                    if changed:
                        existing["updated_at"] = iso()
                        updated += 1
                    continue
                todo_id = "T%d" % int(self.data["next_id"])
                self.data["next_id"] = int(self.data["next_id"]) + 1
                record = {field: item.get(field, "") for field in ITEM_FIELDS}
                record["title"] = record.get("title") or "未命名事项"
                record["category"] = record.get("category") or "其他"
                record["confidence"] = _confidence(item.get("confidence"))
                record["id"] = todo_id
                record["status"] = "open"
                record["created_at"] = iso()
                record["updated_at"] = iso()
                record["done_at"] = ""
                record["done_by"] = ""
                record["origin_key"] = origin
                record["manual_edit"] = False
                self.data["items"][todo_id] = record
                by_origin[origin] = record
                added += 1
            if added or updated:
                self._save()
                append_audit({"event": "merge_digest", "added": added,
                              "updated": updated})
            return {"added": added, "updated": updated,
                    "total": len(self.data["items"])}

    def render_open_text(self, include_done=False, max_items=20):
        with _RLOCK:
            self._ensure()
            items = self.list("open")
            if include_done:
                items += self.list("done")
            if not items:
                return "当前没有未完成待办。"
            lines = ["当前待办（%d）：" % len(items)]
            for item in items[:max_items]:
                line = "%s [%s] %s" % (
                    item["id"], item.get("category") or "其他",
                    item.get("title") or "未命名")
                if item.get("status") == "done":
                    line += "（已完成）"
                elif item.get("deadline") or item.get("deadline_text"):
                    line += " ｜ 截止：%s" % (
                        item.get("deadline") or item.get("deadline_text"))
                lines.append(line)
            if len(items) > max_items:
                lines.append("…另有 %d 条" % (len(items) - max_items))
            lines.append("回复 /done T1 完成，/do T1 让 AI 执行，/help 查看命令")
            return "\n".join(lines)
