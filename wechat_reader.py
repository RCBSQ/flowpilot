import hashlib
import threading
from dataclasses import dataclass
from datetime import datetime

try:
    from wechatauto import WeChatDB
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "未安装 wechatauto-replica，请先执行: pip install -r requirements.txt"
    ) from exc

import tracking

TYPE_NAMES = {
    1: "文本",
    3: "图片",
    34: "语音",
    43: "视频",
    47: "动画表情",
    48: "位置",
    49: "文件/链接/卡片",
    50: "音视频通话",
    10000: "系统消息",
    11000: "动画表情",
}
TEXT_TYPES = {"文本", "文字", "text"}


class ReaderError(Exception):
    pass


@dataclass
class Chat:
    name: str
    username: str


def _to_ts(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return float(text)
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                return datetime.strptime(text, fmt).timestamp()
            except ValueError:
                continue
    return 0.0


def _type_name(raw_type):
    if isinstance(raw_type, int):
        return TYPE_NAMES.get(raw_type, "type_%d" % raw_type)
    return str(raw_type or "unknown")


class WeChatReader:
    def __init__(self, whitelist, db_dir=None):
        self.whitelist = list(whitelist)
        self.db_dir = db_dir
        self.db = None
        self.chats = []
        self.unresolved = []
        self._nickname_cache = {}
        self._self_username = ""
        self._self_name = "我"
        self._lock = threading.RLock()

    def open(self):
        with self._lock:
            self._open_locked()
        return self

    def _open_locked(self):
        try:
            self.db = WeChatDB(db_dir=self.db_dir) if self.db_dir else WeChatDB()
            info = self.db.get_self_info() or {}
            self._self_username = str(info.get("username") or "")
            self._self_name = "我"
        except Exception as exc:
            raise ReaderError("无法打开微信数据库：%s" % exc) from exc

        self.db_dir = (
            getattr(self.db, "account_dir", None)
            or getattr(self.db, "db_dir", None)
            or self.db_dir
            or "自动探测"
        )
        self._sessions = self._load_sessions()
        self.chats = []
        self.unresolved = []
        for name in self.whitelist:
            username = self._resolve(name)
            if username:
                self.chats.append(Chat(name, username))
            else:
                self.unresolved.append(name)

        store = tracking.default_store()
        removed = store.removed()
        if removed:
            self.chats = [
                chat for chat in self.chats
                if chat.username not in removed
            ]
        existing = {chat.username for chat in self.chats}
        for username, entry in store.added().items():
            if username in removed or username in existing:
                continue
            display = entry.get("name") or self._nickname(username) or username
            self.chats.append(Chat(display, username))

    def lock(self):
        return self._lock

    def snapshot_chats(self):
        with self._lock:
            return list(self.chats)

    def add_chat(self, name, username):
        with self._lock:
            if any(chat.username == username for chat in self.chats):
                return False
            display = name or self._nickname(username) or username
            self.chats.append(Chat(display, username))
            return True

    def remove_chat(self, username):
        with self._lock:
            before = len(self.chats)
            self.chats = [
                chat for chat in self.chats if chat.username != username
            ]
            return len(self.chats) != before

    def resolve_candidates(self, query):
        with self._lock:
            if self.db is None:
                raise ReaderError("微信数据库尚未打开")
            return tracking.resolve_candidates(self.db, query)

    def _load_sessions(self):
        try:
            return self.db.get_sessions(limit=1000) or []
        except Exception:
            return []

    def _nickname(self, username):
        if username in self._nickname_cache:
            return self._nickname_cache[username]
        try:
            value = self.db.get_nickname(username) or ""
        except Exception:
            value = ""
        self._nickname_cache[username] = value
        return value

    def _resolve(self, name):
        name = name.strip()
        if not name:
            return None

        for session in self._sessions:
            if session.get("username") == name:
                return name

        try:
            exact_username = self.db.username_by_nickname(name)
        except Exception:
            exact_username = None
        if exact_username:
            return exact_username

        try:
            hits = self.db.search_contact(name) or []
        except Exception:
            hits = []

        exact = set()
        for hit in hits:
            username = hit.get("username")
            if not username:
                continue
            labels = {
                username,
                hit.get("nick_name") or "",
                hit.get("nickname") or "",
                hit.get("remark") or "",
            }
            if name in labels:
                exact.add(username)
        if len(exact) == 1:
            return exact.pop()
        if len(hits) == 1 and hits[0].get("username"):
            return hits[0]["username"]

        matches = set()
        for session in self._sessions:
            username = session.get("username")
            if not username:
                continue
            labels = {
                username,
                str(session.get("nick_name") or ""),
                str(session.get("remark") or ""),
                self._nickname(username),
            }
            labels.discard("")
            if name in labels:
                matches.add(username)
        if len(matches) == 1:
            return matches.pop()
        return None

    def read_recent(self, chat, limit=300):
        try:
            raw = self.db.get_messages(chat.username, limit=limit) or []
        except Exception as exc:
            raise ReaderError("读取会话「%s」失败：%s" % (chat.name, exc)) from exc
        return self._normalize_all(chat, raw)

    def read_new(self, chat, since_seq, limit=200):
        try:
            raw = self.db.get_new_messages(
                chat.username, since_seq=since_seq, limit=limit
            ) or []
        except Exception as exc:
            raise ReaderError("读取会话「%s」新消息失败：%s" % (chat.name, exc)) from exc
        return self._normalize_all(chat, raw)

    def _normalize_all(self, chat, raw):
        records = [self._normalize(chat, message) for message in raw]
        records.sort(key=lambda item: (item["sort_seq"], item["key"]))
        return records

    def _normalize(self, chat, message):
        timestamp = _to_ts(
            message.get("create_time")
            or message.get("timestamp")
            or message.get("time")
        )
        shard = message.get("shard")
        local_id = message.get("local_id")
        sender_username = (
            message.get("sender_username")
            or message.get("sender_wxid")
            or ""
        )
        sender_id = message.get("sender_id")
        if not sender_username and sender_id is not None:
            try:
                sender_username = self.db.sender_username(shard, sender_id) or ""
            except Exception:
                sender_username = ""

        is_self = bool(message.get("is_self")) or (
            bool(self._self_username) and sender_username == self._self_username
        )
        if is_self:
            sender = self._self_name
        elif sender_username:
            sender = self._nickname(sender_username) or sender_username
        else:
            sender = str(sender_id) if sender_id is not None else "?"

        type_name = _type_name(message.get("type") or message.get("local_type"))
        raw_content = message.get("content")
        content = raw_content if isinstance(raw_content, str) else str(raw_content or "")
        if (
            chat.username.endswith("@chatroom")
            and sender_username
            and content.startswith(sender_username + ":")
        ):
            content = content[len(sender_username) + 1:].lstrip("\r\n ")
        if len(content) > 4000:
            content = content[:4000] + "…"
        display = content if type_name in TEXT_TYPES else "[%s]" % type_name

        sort_seq = message.get("sort_seq")
        try:
            sort_seq = int(sort_seq or 0)
        except (TypeError, ValueError):
            sort_seq = 0

        if local_id is not None:
            key = "%s:%s" % (shard if shard is not None else "", local_id)
        else:
            digest = hashlib.md5(
                ("%s|%s|%s" % (chat.username, content, sender_username)).encode("utf-8")
            ).hexdigest()[:12]
            key = "%s:%s" % (sort_seq, digest)

        return {
            "chat": chat.name,
            "username": chat.username,
            "sender": sender,
            "sender_username": sender_username,
            "is_self": is_self,
            "type": type_name,
            "content": content,
            "display": display,
            "ts": timestamp,
            "time": (
                datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
                if timestamp else ""
            ),
            "sort_seq": sort_seq,
            "key": key,
            "shard": shard,
            "local_id": local_id,
        }
