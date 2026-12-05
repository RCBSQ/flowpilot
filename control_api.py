import hmac
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import commands
import config
import digest_format
import digest_pending
import summary_settings
import tracking
from todos import TodoStore

log = logging.getLogger("wechat_control_api")
MAX_BODY = 256 * 1024


@dataclass
class AppContext:
    reader: object
    archiver: object
    todo_store: TodoStore
    chat_manager: object
    scheduler: object
    command_worker: object = None
    qq_channel: object = None
    qq_notifier: object = None
    started_at: float = field(default_factory=time.time)
    control_lock: threading.RLock = field(default_factory=threading.RLock)


def ensure_token():
    path = Path(config.CONTROL_TOKEN_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        token = secrets.token_urlsafe(32)
        path.write_text(token + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        log.info("控制 API token 已生成: %s", path)
    return path.read_text(encoding="utf-8").strip()


def _json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _error(code, message):
    return {"ok": False, "code": code, "error": message}


def _compact_message(record):
    return {
        "time": record.get("time", ""),
        "chat": record.get("chat", ""),
        "sender": record.get("sender", ""),
        "is_self": bool(record.get("is_self")),
        "type": record.get("type", ""),
        "content": record.get("content", ""),
        "display": record.get("display", ""),
        "key": record.get("key", ""),
    }


def make_handler(ctx, token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "WechatControl/1.0"

        def log_message(self, fmt, *args):
            log.debug("control api: " + fmt, *args)

        def _host_ok(self):
            host = (self.headers.get("Host") or "").strip().lower()
            if host.startswith("["):
                host = host.split("]")[0] + "]"
            else:
                host = host.split(":")[0]
            return host in {"127.0.0.1", "localhost", "::1"}

        def _authorized(self):
            header = self.headers.get("Authorization") or ""
            if header.startswith("Bearer "):
                value = header[7:].strip()
                if hmac.compare_digest(value, token):
                    return True
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie") or "")
            except Exception:  # noqa: BLE001
                return False
            morsel = cookie.get("control_token")
            return bool(morsel and hmac.compare_digest(morsel.value, token))

        def _send(self, status, body, content_type="application/json",
                  extra_headers=None):
            if isinstance(body, (dict, list)):
                body = _json_bytes(body)
            elif isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra_headers or []):
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, status, obj, extra_headers=None):
            self._send(status, obj, "application/json", extra_headers)

        def _serve_ui(self, query):
            token_param = (query.get("token") or [""])[0]
            if token_param:
                if not hmac.compare_digest(token_param, token):
                    self._send_json(401, _error(401, "无效 token"))
                    return
                cookie = (
                    "control_token=%s; HttpOnly; SameSite=Strict; Path=/; "
                    "Max-Age=86400" % token
                )
                self.send_response(302)
                self.send_header("Location", "/ui")
                self.send_header("Set-Cookie", cookie)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self._authorized():
                self._send_json(401, _error(401, "需要控制 token"))
                return
            ui = Path(config.CONTROL_UI_FILE)
            if not ui.exists():
                self._send_json(500, _error(500, "控制面板文件不存在"))
                return
            csp = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; "
                "frame-ancestors 'self' http://127.0.0.1:* http://localhost:* "
                "dsh-app: dsh-app://app"
            )
            self._send(200, ui.read_text(encoding="utf-8"), "text/html; charset=utf-8",
                       [("Content-Security-Policy", csp),
                        ("X-Content-Type-Options", "nosniff")])

        def do_HEAD(self):
            if not self._host_ok():
                self._send_json(403, _error(403, "Host 不被允许"))
                return
            self.do_GET()

        def do_GET(self):
            if not self._host_ok():
                self._send_json(403, _error(403, "Host 不被允许"))
                return
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path == "/ui":
                self._serve_ui(query)
                return
            if parsed.path != "/api/flowpilot":
                self._send_json(404, _error(404, "未找到"))
                return
            if not self._authorized():
                self._send_json(401, _error(401, "需要控制 token"))
                return
            op = (query.get("op") or [""])[0]
            if op == "ui":
                self._serve_ui(query)
                return
            try:
                data = dispatch(ctx, op, "GET", query, None)
            except KeyError as exc:
                self._send_json(404, _error(404, str(exc)))
                return
            except ValueError as exc:
                self._send_json(400, _error(400, str(exc)))
                return
            except Exception as exc:  # noqa: BLE001
                log.exception("控制 API GET 失败: %r", exc)
                self._send_json(500, _error(500, "内部错误"))
                return
            self._send_json(200, {"ok": True, "data": data})

        def do_POST(self):
            if not self._host_ok():
                self._send_json(403, _error(403, "Host 不被允许"))
                return
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path != "/api/flowpilot":
                self._send_json(404, _error(404, "未找到"))
                return
            if not self._authorized():
                self._send_json(401, _error(401, "需要控制 token"))
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > MAX_BODY:
                self._send_json(413, _error(413, "请求体过大"))
                return
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, _error(400, "JSON 无效"))
                return
            if not isinstance(body, dict):
                self._send_json(400, _error(400, "请求体必须是对象"))
                return
            op = (query.get("op") or [""])[0]
            try:
                data = dispatch(ctx, op, "POST", query, body)
            except KeyError as exc:
                self._send_json(404, _error(404, str(exc)))
                return
            except ValueError as exc:
                self._send_json(400, _error(400, str(exc)))
                return
            except Exception as exc:  # noqa: BLE001
                log.exception("控制 API POST 失败: %r", exc)
                self._send_json(500, _error(500, "内部错误"))
                return
            self._send_json(200, {"ok": True, "data": data})

    return Handler


def _latest_digest():
    folder = Path(config.DIGESTS_DIR)
    files = sorted(folder.glob("*.md"), key=lambda p: p.stat().st_mtime,
                   reverse=True) if folder.exists() else []
    if not files:
        return {"name": "", "content": ""}
    latest = files[0]
    return {"name": latest.name,
            "content": latest.read_text(encoding="utf-8")}


def _missing_info():
    text = ""
    path = Path(config.ARCHIVE_MISSING_FILE)
    if path.exists():
        text = path.read_text(encoding="utf-8")
    manifest = digest_format.load_manifest().get("items", {})
    counts = {"archived": 0, "missing": 0, "error": 0, "other": 0}
    for entry in manifest.values():
        status = entry.get("status")
        if status == "archived":
            counts["archived"] += 1
        elif status == "missing":
            counts["missing"] += 1
        elif status == "error":
            counts["error"] += 1
        else:
            counts["other"] += 1
    return {"text": text, "counts": counts}


def _tracking_overview(ctx):
    store = ctx.chat_manager.store
    groups = store.groups()
    added = store.added()
    items = []
    counts = {group_id: 0 for group_id in groups}
    for chat in ctx.reader.snapshot_chats():
        if chat.username == "filehelper":
            continue
        meta = store.meta_for(chat.username)
        group_id = str(meta.get("group_id") or "")
        group = groups.get(group_id)
        if group:
            counts[group_id] = counts.get(group_id, 0) + 1
            group_name = group.get("name") or group_id
            group_focus = str(group.get("focus") or "")
            focus = group_focus
        else:
            group_id = ""
            group_name = ""
            group_focus = ""
            focus = str(meta.get("focus") or "")
        items.append({
            "name": chat.name,
            "username": chat.username,
            "source": "command" if chat.username in added else "env",
            "group_id": group_id,
            "group_name": group_name,
            "group_focus": group_focus,
            "focus": focus,
            "entity_focus": str(meta.get("focus") or ""),
        })
    items.sort(key=lambda item: (item["name"], item["username"]))
    group_list = []
    for group_id, group in sorted(
            groups.items(),
            key=lambda pair: (
                int(pair[1].get("order") or 0),
                str(pair[1].get("name") or "").casefold(),
            )):
        group_list.append({
            "id": group_id,
            "name": group.get("name") or group_id,
            "focus": str(group.get("focus") or ""),
            "order": int(group.get("order") or 0),
            "count": counts.get(group_id, 0),
        })
    return {"groups": group_list, "items": items}


def _health(ctx):
    qq_connected = bool(
        ctx.qq_channel is not None
        and ctx.qq_channel.is_alive()
        and getattr(ctx.qq_channel, "ready", None) is not None
        and ctx.qq_channel.ready.is_set()
    )
    pending = digest_pending.load_pending()
    if pending.get("status") == "pending":
        pending = digest_pending.expire(pending)
    pending_count = 0
    if pending.get("status") == "pending":
        pending_count = len(pending.get("items") or [])
    return {
        "uptime_seconds": int(time.time() - ctx.started_at),
        "channel": "qq",
        "qq_connected": qq_connected,
        "todos": ctx.todo_store.stats(),
        "tracked": len(ctx.chat_manager.list_tracked().get("items", [])),
        "qq_pending_status": pending.get("status", "none"),
        "qq_pending_count": pending_count,
    }


def dispatch(ctx, op, method, query, body):
    if not op:
        raise ValueError("缺少 op")
    if op == "health" and method == "GET":
        return _health(ctx)
    if op == "summary_settings" and method == "GET":
        return summary_settings.get_summary_settings()
    if op == "summary_settings" and method == "POST":
        with ctx.control_lock:
            result = summary_settings.save_summary_settings(
                body.get("debounce_seconds"),
                body.get("min_interval_minutes"),
                source="ui",
            )
        if ctx.scheduler is not None and hasattr(ctx.scheduler, "kick"):
            ctx.scheduler.kick()
        return result
    if op == "tracking_overview" and method == "GET":
        with ctx.control_lock:
            return _tracking_overview(ctx)
    if op == "group_add" and method == "POST":
        with ctx.control_lock:
            return ctx.chat_manager.store.group_add(
                body.get("name"), body.get("focus") or "", source="ui")
    if op == "group_update" and method == "POST":
        group_id = body.get("id")
        if not group_id:
            raise ValueError("缺少 id")
        with ctx.control_lock:
            return ctx.chat_manager.store.group_update(
                str(group_id),
                name=body.get("name") if "name" in body else None,
                focus=body.get("focus") if "focus" in body else None,
                source="ui",
            )
    if op == "group_delete" and method == "POST":
        group_id = body.get("id")
        if not group_id:
            raise ValueError("缺少 id")
        with ctx.control_lock:
            return ctx.chat_manager.store.group_delete(
                str(group_id), source="ui")
    if op == "tracking_update" and method == "POST":
        username = str(body.get("username") or "").strip()
        if not username or username == "filehelper":
            raise ValueError("缺少有效的 username")
        tracked = {
            chat.username for chat in ctx.reader.snapshot_chats()
            if chat.username != "filehelper"
        }
        if username not in tracked:
            raise ValueError("未在追踪列表：%s" % username)
        with ctx.control_lock:
            return ctx.chat_manager.store.set_meta(
                username,
                group_id=body.get("group_id") or "",
                focus=body.get("focus") or "",
                source="ui",
            )
    if op == "pending_digest" and method == "GET":
        with ctx.control_lock:
            return digest_pending.pending_view()
    if op == "digest_confirm" and method == "POST":
        if body.get("all"):
            indexes = None
        else:
            raw = body.get("indexes")
            if not isinstance(raw, list) or not raw:
                raise ValueError("请选择要确认的事项")
            try:
                indexes = [int(value) for value in raw]
            except (TypeError, ValueError):
                raise ValueError("编号必须是整数")
        with ctx.control_lock:
            result = digest_pending.confirm(
                ctx.todo_store, indexes, source="ui")
        if not result.get("ok"):
            raise ValueError(result.get("error") or "确认失败")
        return result
    if op == "todos" and method == "GET":
        status = (query.get("status") or ["open"])[0]
        if status not in {"open", "done", "all"}:
            raise ValueError("status 只能是 open/done/all")
        return ctx.todo_store.list(None if status == "all" else status)
    if op == "todo_add" and method == "POST":
        fields = {
            key: body[key] for key in
            ("title", "deadline", "deadline_text", "detail", "category",
             "course", "action")
            if body.get(key)
        }
        return ctx.todo_store.add(fields, source="ui")
    if op == "todo_update" and method == "POST":
        todo_id = body.get("id")
        if not todo_id:
            raise ValueError("缺少 id")
        fields = {
            key: body[key] for key in
            ("title", "deadline", "deadline_text", "detail", "category",
             "course", "action")
            if key in body
        }
        record, changes = ctx.todo_store.update(
            str(todo_id), source="ui", **fields)
        return {"record": record,
                "changes": {k: {"from": v[0], "to": v[1]}
                            for k, v in changes.items()}}
    if op == "todo_do" and method == "POST":
        todo_id = body.get("id")
        if not todo_id:
            raise ValueError("缺少 id")
        worker = ctx.command_worker
        if worker is None or not hasattr(worker, "do_todo"):
            raise ValueError("AI 完成功能未初始化")
        if not ctx.todo_store.get(str(todo_id)):
            raise KeyError("待办不存在：%s" % todo_id)
        message = worker.do_todo(
            str(todo_id), str(body.get("instruction") or ""))
        return {"message": message,
                "item": ctx.todo_store.get(str(todo_id))}
    if op in {"todo_done", "todo_reopen", "todo_delete"} and method == "POST":
        todo_id = body.get("id")
        if not todo_id:
            raise ValueError("缺少 id")
        if op == "todo_done":
            return ctx.todo_store.mark_done(str(todo_id), source="ui")
        if op == "todo_reopen":
            return ctx.todo_store.reopen(str(todo_id), source="ui")
        return ctx.todo_store.delete(str(todo_id), source="ui")
    if op == "tracked" and method == "GET":
        with ctx.control_lock:
            return _tracking_overview(ctx)["items"]
    if op in {"track", "untrack"} and method == "POST":
        search = str(body.get("query") or "").strip()
        if not search:
            raise ValueError("缺少 query")
        with ctx.control_lock:
            if op == "track":
                return ctx.chat_manager.track(search, source="ui")
            return ctx.chat_manager.untrack(search, source="ui")
    if op == "latest_digest" and method == "GET":
        return _latest_digest()
    if op == "tasks" and method == "GET":
        path = Path(config.TASKS_FILE)
        if not path.exists():
            return {"items": []}
        return json.loads(path.read_text(encoding="utf-8"))
    if op == "missing" and method == "GET":
        return _missing_info()
    if op == "messages" and method == "GET":
        chat = (query.get("chat") or [""])[0].strip()
        if not chat:
            raise ValueError("缺少 chat")
        try:
            hours = float((query.get("hours") or ["24"])[0])
        except ValueError:
            hours = 24.0
        try:
            limit = int((query.get("limit") or ["50"])[0])
        except ValueError:
            limit = 50
        limit = max(1, min(limit, 200))
        cutoff = time.time() - hours * 3600
        records = commands.load_messages(config.MESSAGES_FILE)
        rows = []
        for record in records:
            if record.get("username") != chat and record.get("chat") != chat:
                continue
            try:
                ts = float(record.get("ts") or 0)
            except (TypeError, ValueError):
                ts = 0
            if ts and ts < cutoff:
                continue
            if not tracking.allowed_record(record):
                continue
            rows.append(record)
        rows.sort(key=lambda r: float(r.get("ts") or 0), reverse=True)
        return [_compact_message(r) for r in rows[:limit]]
    raise ValueError("未知操作或方法不匹配: %s %s" % (method, op))


class ControlServer(threading.Thread):
    def __init__(self, ctx, host="127.0.0.1", port=None):
        super().__init__(daemon=True, name="control-api")
        self.ctx = ctx
        self.token = ensure_token()
        self.httpd = ThreadingHTTPServer(
            (host, int(port or config.CONTROL_API_PORT)),
            make_handler(ctx, self.token),
        )
        self.httpd.daemon_threads = True

    def run(self):
        log.info("控制 API 监听 http://127.0.0.1:%d",
                 self.httpd.server_address[1])
        self.httpd.serve_forever(poll_interval=0.5)

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
