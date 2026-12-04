import json
import os
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path

import config

TZ = timezone(timedelta(hours=8))
_RLOCK = threading.RLock()
_DEFAULT_STORE = None


def iso(moment=None):
    return (moment or datetime.now(TZ)).isoformat()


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


def append_audit(event):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": iso()}
    record.update(event)
    with open(config.TRACK_AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


def _clean_focus(value):
    text = str(value or "").strip()
    if len(text) > 200:
        raise ValueError("关注点最多 200 字")
    return text


def _clean_group_name(value, groups, current=None):
    name = str(value or "").strip()
    if not name:
        raise ValueError("分组名称不能为空")
    if len(name) > 30:
        raise ValueError("分组名称最多 30 字")
    folded = name.casefold()
    for group_id, group in groups.items():
        if group_id == current:
            continue
        if str(group.get("name") or "").strip().casefold() == folded:
            raise ValueError("分组名称已存在：%s" % name)
    return name


class TrackedChatStore:
    def __init__(self, path=None):
        self.path = Path(path or config.TRACKED_CHATS_FILE)
        self.data = None
        self._mtime = -1.0

    def _ensure(self):
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            mtime = 0.0
        if self.data is not None and mtime == self._mtime:
            return
        data = load_json(self.path, None)
        if not isinstance(data, dict):
            data = {"version": 2, "added": {}, "removed": {}}
        for key in ("added", "removed"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        if not isinstance(data.get("groups"), dict):
            data["groups"] = {}
        if not isinstance(data.get("meta"), dict):
            data["meta"] = {}
        data["version"] = 2
        try:
            next_group_id = int(data.get("next_group_id") or 0)
        except (TypeError, ValueError):
            next_group_id = 0
        if next_group_id < 1:
            used = []
            for group_id in data["groups"]:
                if str(group_id).startswith("g"):
                    try:
                        used.append(int(str(group_id)[1:]))
                    except ValueError:
                        pass
            next_group_id = max(used, default=0) + 1
        data["next_group_id"] = next_group_id
        self.data = data
        self._mtime = mtime

    def _save(self):
        write_json_atomic(self.path, self.data)
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            self._mtime = -1.0

    def added(self):
        with _RLOCK:
            self._ensure()
            return {k: dict(v) for k, v in self.data["added"].items()}

    def removed(self):
        with _RLOCK:
            self._ensure()
            return {k: dict(v) for k, v in self.data["removed"].items()}

    def is_added(self, username):
        with _RLOCK:
            self._ensure()
            return username in self.data["added"]

    def is_removed(self, username):
        with _RLOCK:
            self._ensure()
            return username in self.data["removed"]

    def add(self, username, name, source):
        with _RLOCK:
            self._ensure()
            self.data["added"][username] = {
                "name": name or username,
                "added_at": iso(),
                "source": source,
            }
            self.data["removed"].pop(username, None)
            self.data["updated_at"] = iso()
            self._save()
            append_audit({"event": "track", "username": username,
                          "name": name, "source": source})

    def remove(self, username, name, source):
        with _RLOCK:
            self._ensure()
            self.data["added"].pop(username, None)
            self.data["removed"][username] = {
                "name": name or username,
                "removed_at": iso(),
                "source": source,
            }
            self.data["updated_at"] = iso()
            self._save()
            append_audit({"event": "untrack", "username": username,
                          "name": name, "source": source})

    def groups(self):
        with _RLOCK:
            self._ensure()
            return {key: dict(value)
                    for key, value in self.data["groups"].items()}

    def meta_for(self, username):
        with _RLOCK:
            self._ensure()
            return dict(self.data["meta"].get(str(username or "")) or {})

    def group_add(self, name, focus="", source="ui"):
        with _RLOCK:
            self._ensure()
            clean_name = _clean_group_name(name, self.data["groups"])
            clean_focus = _clean_focus(focus)
            try:
                next_id = int(self.data.get("next_group_id") or 1)
            except (TypeError, ValueError):
                next_id = 1
            group_id = "g%d" % next_id
            self.data["next_group_id"] = next_id + 1
            orders = []
            for group in self.data["groups"].values():
                try:
                    orders.append(int(group.get("order") or 0))
                except (TypeError, ValueError):
                    pass
            self.data["groups"][group_id] = {
                "name": clean_name,
                "focus": clean_focus,
                "order": max(orders, default=0) + 1,
                "created_at": iso(),
            }
            self.data["version"] = 2
            self.data["updated_at"] = iso()
            self._save()
            append_audit({"event": "group_add", "group_id": group_id,
                          "name": clean_name, "source": source})
            return dict({"id": group_id}, **self.data["groups"][group_id])

    def group_update(self, group_id, name=None, focus=None, source="ui"):
        with _RLOCK:
            self._ensure()
            group_id = str(group_id or "").strip()
            group = self.data["groups"].get(group_id)
            if not group:
                raise KeyError("分组不存在：%s" % group_id)
            if name is not None:
                group["name"] = _clean_group_name(
                    name, self.data["groups"], current=group_id)
            if focus is not None:
                group["focus"] = _clean_focus(focus)
            group["updated_at"] = iso()
            self.data["updated_at"] = iso()
            self._save()
            append_audit({"event": "group_update", "group_id": group_id,
                          "name": group.get("name"), "source": source})
            return dict({"id": group_id}, **group)

    def group_delete(self, group_id, source="ui"):
        with _RLOCK:
            self._ensure()
            group_id = str(group_id or "").strip()
            group = self.data["groups"].pop(group_id, None)
            if not group:
                raise KeyError("分组不存在：%s" % group_id)
            moved = 0
            for username, meta in list(self.data["meta"].items()):
                if str(meta.get("group_id") or "") == group_id:
                    meta.pop("group_id", None)
                    moved += 1
                    if not meta:
                        self.data["meta"].pop(username, None)
            self.data["updated_at"] = iso()
            self._save()
            append_audit({"event": "group_delete", "group_id": group_id,
                          "name": group.get("name"), "members_moved": moved,
                          "source": source})
            return {"id": group_id, "name": group.get("name"),
                    "members_moved": moved}

    def set_meta(self, username, group_id=None, focus="", source="ui"):
        with _RLOCK:
            self._ensure()
            username = str(username or "").strip()
            if not username:
                raise ValueError("username 不能为空")
            group_id = str(group_id or "").strip()
            if group_id and group_id not in self.data["groups"]:
                raise ValueError("分组不存在：%s" % group_id)
            clean_focus = _clean_focus(focus)
            meta = self.data["meta"].get(username)
            if not isinstance(meta, dict):
                meta = {}
            if group_id:
                meta["group_id"] = group_id
            else:
                meta.pop("group_id", None)
            if clean_focus:
                meta["focus"] = clean_focus
            else:
                meta.pop("focus", None)
            if meta:
                self.data["meta"][username] = meta
            else:
                self.data["meta"].pop(username, None)
            self.data["updated_at"] = iso()
            self._save()
            append_audit({"event": "meta_update", "username": username,
                          "group_id": group_id or None,
                          "focus": clean_focus, "source": source})
            return {"username": username,
                    "group_id": group_id or None,
                    "focus": clean_focus}


def default_store():
    global _DEFAULT_STORE
    with _RLOCK:
        path = Path(config.TRACKED_CHATS_FILE)
        if _DEFAULT_STORE is None or _DEFAULT_STORE.path != path:
            _DEFAULT_STORE = TrackedChatStore(path)
        return _DEFAULT_STORE


def _nickname(db, username):
    try:
        return (db.get_nickname(username) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def resolve_candidates(db, query):
    query = (query or "").strip()
    if not query:
        return None, [], ""
    lowered = query.casefold()
    try:
        sessions = db.get_sessions(limit=1000) or []
    except Exception:  # noqa: BLE001
        sessions = []
    exact = {}
    substring = {}

    for session in sessions:
        username = session.get("username")
        if not username:
            continue
        name = _nickname(db, username) or username
        labels = {username.casefold(), name.casefold()}
        remark = str(session.get("remark") or "").casefold()
        nick = str(session.get("nick_name") or "").casefold()
        labels.add(remark)
        labels.add(nick)
        labels.discard("")
        if lowered in labels:
            exact[username] = name
        elif lowered in name.casefold() or lowered in username.casefold():
            substring[username] = name

    if query.startswith("wxid_") or query.endswith("@chatroom") or query == "filehelper":
        exact.setdefault(query, _nickname(db, query) or query)

    try:
        hits = db.search_contact(query) or []
    except Exception:  # noqa: BLE001
        hits = []
    for hit in hits:
        username = hit.get("username")
        if not username:
            continue
        name = (hit.get("remark") or hit.get("nick_name") or username)
        labels = {
            username.casefold(),
            str(hit.get("nick_name") or "").casefold(),
            str(hit.get("remark") or "").casefold(),
        }
        labels.discard("")
        if lowered in labels:
            exact[username] = name
        else:
            substring[username] = name

    def candidates(mapping):
        return sorted(
            [(name, username) for username, name in mapping.items()],
            key=lambda x: (x[0], x[1]),
        )[:8]

    if len(exact) == 1:
        username, name = next(iter(exact.items()))
        return username, [], name
    if len(exact) > 1:
        return None, candidates(exact), ""
    if len(substring) == 1:
        username, name = next(iter(substring.items()))
        return username, [], name
    if len(substring) > 1:
        return None, candidates(substring), ""
    return None, [], ""


def allowed_chat(username, name=""):
    username = str(username or "")
    if not username or username == "filehelper":
        return False
    store = default_store()
    if store.is_removed(username):
        return False
    if store.is_added(username):
        return True
    names = (
        set(config.SUMMARY_CHATS) if config.SUMMARY_CHATS
        else set(config.WHITELIST)
    )
    return username in names or name in names


def allowed_record(record):
    return allowed_chat(record.get("username"), record.get("chat") or "")


def allowed_usernames(records):
    return sorted({
        record["username"] for record in records
        if record.get("username")
        and record["username"].endswith("@chatroom")
        and allowed_record(record)
    })


def summary_usernames(records):
    return sorted({
        record["username"] for record in records
        if record.get("username")
        and record["username"] != "filehelper"
        and allowed_record(record)
    })


def target_for(store, username, name=""):
    username = str(username or "")
    meta = store.meta_for(username)
    group_id = str(meta.get("group_id") or "")
    groups = store.groups()
    group = groups.get(group_id)
    if group:
        try:
            order = int(group.get("order") or 0)
        except (TypeError, ValueError):
            order = 0
        return {
            "id": "g:%s" % group_id,
            "name": group.get("name") or group_id,
            "focus": str(group.get("focus") or ""),
            "group_id": group_id,
            "order": order,
        }
    return {
        "id": "u:%s" % username,
        "name": name or username,
        "focus": str(meta.get("focus") or ""),
        "group_id": "",
        "order": 0,
    }


def ordered_targets(targets):
    unique = {}
    for target in targets or []:
        if not isinstance(target, dict):
            continue
        target_id = str(target.get("id") or "")
        if target_id and target_id not in unique:
            unique[target_id] = dict(target)
    return sorted(
        unique.values(),
        key=lambda t: (
            0 if t.get("group_id") else 1,
            int(t.get("order") or 0),
            str(t.get("name") or "").casefold(),
            str(t.get("id") or ""),
        ),
    )


class ChatManager:
    def __init__(self, reader, archiver=None):
        self.reader = reader
        self.archiver = archiver
        self.store = default_store()

    def _effective(self):
        return {
            chat.username: chat.name
            for chat in self.reader.snapshot_chats()
            if chat.username != "filehelper"
        }

    def _refresh_archiver(self):
        if self.archiver is None:
            return
        groups = {
            chat.username for chat in self.reader.snapshot_chats()
            if chat.username.endswith("@chatroom")
            and chat.username != "filehelper"
        }
        self.archiver.set_monitored(groups)

    def track(self, query, source="command"):
        username, candidates, display = self.reader.resolve_candidates(query)
        if not username:
            if candidates:
                lines = ["找到多个会话，请用 username 指定："]
                lines += ["%s（%s）" % (name, uid) for name, uid in candidates]
                return {"ok": False, "message": "\n".join(lines),
                        "candidates": candidates}
            return {"ok": False,
                    "message": "未找到会话：%s。请用完整群名、备注或 username。"
                               % query}
        if username == "filehelper":
            return {"ok": False,
                    "message": "文件传输助手固定用于命令和确认，不能追踪。"}
        name = display or username
        existed = username in self._effective()
        self.store.add(username, name, source)
        self.reader.add_chat(name, username)
        self._refresh_archiver()
        group = username.endswith("@chatroom")
        if existed:
            message = "已在追踪：%s（%s）。" % (name, username)
        elif group:
            message = (
                "已追踪：%s（%s）。下一轮开始收集最近 24 小时消息，"
                "摘要与附件归档已开启。" % (name, username))
        else:
            message = (
                "已追踪：%s（%s）。下一轮开始收集消息；"
                "摘要已开启，附件归档仍仅对群聊生效。" % (name, username))
        return {"ok": True, "message": message, "username": username,
                "name": name}

    def untrack(self, query, source="command"):
        effective = self._effective()
        username, candidates, display = self.reader.resolve_candidates(query)
        if username not in effective:
            lowered = (query or "").strip().casefold()
            matches = {
                uid: name for uid, name in effective.items()
                if lowered and (
                    lowered == uid.casefold()
                    or lowered == str(name).casefold()
                    or lowered in str(name).casefold())
            }
            if username in matches:
                effective_name = matches[username]
            elif len(matches) == 1:
                username, effective_name = next(iter(matches.items()))
            elif len(matches) > 1:
                lines = ["找到多个已追踪会话，请用 username 指定："]
                lines += ["%s（%s）" % (name, uid)
                          for uid, name in sorted(matches.items())]
                return {"ok": False, "message": "\n".join(lines)}
            else:
                return {"ok": False,
                        "message": "未在追踪列表中：%s" % query}
        else:
            effective_name = effective.get(username, display or username)
        if username == "filehelper":
            return {"ok": False,
                    "message": "文件传输助手固定用于命令和确认，不能取消。"}
        name = effective.get(username, effective_name)
        self.store.remove(username, name, source)
        self.reader.remove_chat(username)
        self._refresh_archiver()
        return {"ok": True, "message":
                "已停止追踪：%s（%s）。历史消息、附件和待办保留。"
                % (name, username), "username": username, "name": name}

    def list_tracked(self):
        chats = sorted(
            self.reader.snapshot_chats(),
            key=lambda chat: chat.name,
        )
        added = self.store.added()
        lines = []
        for chat in chats:
            if chat.username == "filehelper":
                continue
            source = "命令" if chat.username in added else "配置"
            lines.append("%s（%s）[%s]" % (
                chat.name, chat.username, source))
        if not lines:
            return {"ok": True, "items": [],
                    "message": "当前没有追踪的会话。"}
        return {
            "ok": True,
            "items": lines,
            "message": "当前追踪（%d）：\n%s" % (len(lines), "\n".join(lines)),
        }
