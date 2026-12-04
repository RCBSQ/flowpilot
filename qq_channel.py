import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    import botpy
    from botpy.errors import ApiError, RateLimitError, TransportError
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "未安装 qq-botpy-sdk，请先执行 pip install -r requirements.txt"
    ) from exc

import config

TZ = timezone(timedelta(hours=8))
log = logging.getLogger("wechat_qq_channel")
PROACTIVE_DENIED = {40034102, 40034105}
FRIEND_OR_BLOCKED = {40054004, 40054013}
RATE_LIMIT_CODE = 40034100


def iso():
    return datetime.now(TZ).isoformat()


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


def append_jsonl(path, record):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


def mask_openid(value):
    value = str(value or "")
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:4] + "***" + value[-4:]


def split_text(text, limit):
    text = text or ""
    chunks = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    return chunks or [""]


class _QQClient(botpy.Client):
    def __init__(self, channel):
        super().__init__(
            intents=botpy.Intents(public_messages=True, direct_message=True),
            is_sandbox=config.QQ_SANDBOX,
        )
        self.channel = channel

    async def on_ready(self):
        self.channel.ready.set()
        log.info("QQ 机器人已连接")

    async def on_c2c_message_create(self, message):
        await self.channel._on_c2c(message)

    async def on_error(self, *args, **kwargs):
        log.error("QQ 机器人事件错误: %s %s", args, kwargs)


class QQChannel(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="qq-channel")
        self.loop = None
        self.client = None
        self.ready = threading.Event()
        self.stop_event = threading.Event()
        self.on_message = None
        self.inbound = {}
        self.seen = []
        owner = load_json(config.QQ_OWNER_FILE, {})
        self.owner_openid = (
            config.QQ_OWNER_OPENID
            or str(owner.get("openid") or "")
        )
        self.state = load_json(config.QQ_CHANNEL_STATE_FILE, {})
        try:
            self.next_seq = int(self.state.get("next_seq", 0))
        except (TypeError, ValueError):
            self.next_seq = 0
        self.seen = list(self.state.get("seen", []))[-200:]
        self.blocked_reason = ""

    def set_on_message(self, callback):
        self.on_message = callback

    def stop(self):
        self.stop_event.set()
        if self.loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._close(), self.loop)
            except Exception:  # noqa: BLE001
                pass

    async def _close(self):
        try:
            if self.client is not None and not self.client.is_closed():
                await self.client.close()
        except Exception:  # noqa: BLE001
            pass

    def run(self):
        asyncio.run(self._main())

    async def _main(self):
        if not config.QQ_APPID or not config.QQ_SECRET:
            log.error("缺少 QQ_APPID/QQ_SECRET，QQ 通道未启动")
            return
        self.loop = asyncio.get_running_loop()
        self.ready.set()
        while not self.stop_event.is_set():
            try:
                self.client = _QQClient(self)
                await self.client.start(
                    appid=config.QQ_APPID,
                    secret=config.QQ_SECRET,
                )
            except Exception as exc:  # noqa: BLE001
                log.error("QQ WebSocket 异常: %r", exc)
            if self.stop_event.is_set():
                break
            self.ready.clear()
            await asyncio.sleep(5)
        await self._close()

    def _save_state(self):
        state = {
            "next_seq": self.next_seq,
            "seen": self.seen[-200:],
            "updated_at": iso(),
        }
        write_json_atomic(config.QQ_CHANNEL_STATE_FILE, state)

    def _next_seq(self):
        self.next_seq += 1
        self._save_state()
        return self.next_seq

    def _pair_owner(self, openid, username):
        self.owner_openid = openid
        write_json_atomic(config.QQ_OWNER_FILE, {
            "openid": openid,
            "username": username,
            "paired_at": iso(),
        })
        log.warning("已配对 QQ owner openid=%s，请写入 .env 的 QQ_OWNER_OPENID",
                    mask_openid(openid))

    async def _on_c2c(self, message):
        if self.stop_event.is_set():
            return
        author = getattr(message, "author", None)
        openid = (
            getattr(author, "user_openid", None)
            or getattr(author, "id", None)
        )
        if not openid:
            return
        if getattr(author, "bot", False):
            return
        if not self.owner_openid:
            if not config.QQ_PAIR_ON_FIRST:
                log.warning("未配置 owner，忽略消息 openid=%s",
                            mask_openid(openid))
                return
            self._pair_owner(openid, getattr(author, "username", ""))
        elif openid != self.owner_openid:
            log.warning("忽略非 owner QQ 消息 openid=%s",
                        mask_openid(openid))
            return

        message_id = getattr(message, "id", None)
        if not message_id or message_id in self.seen:
            return
        content = (getattr(message, "content", "") or "").strip()
        if not content:
            return
        self.seen.append(message_id)
        self.seen = self.seen[-200:]
        timestamp = getattr(message, "timestamp", None)
        try:
            ts = float(timestamp)
        except (TypeError, ValueError):
            ts = time.time()
        self.inbound[message_id] = {"at": time.time(), "used": 0}
        record = {
            "channel": "qq",
            "username": "qq_owner",
            "chat": "QQ",
            "is_self": True,
            "type": "文本",
            "content": content,
            "key": "qq:%s" % message_id,
            "message_id": message_id,
            "openid": openid,
            "sort_seq": self._next_seq(),
            "ts": ts,
            "time": datetime.fromtimestamp(ts, TZ).strftime(
                "%Y-%m-%d %H:%M:%S"),
        }
        append_jsonl(config.QQ_INBOX_FILE, record)
        log.info("QQ 收到消息 id=%s len=%d", message_id, len(content))
        if self.pending_delivery():
            try:
                sent = await self._flush_queue(message_id)
                log.info("QQ 入站触发补发 %d 条排队消息", sent)
            except Exception as exc:  # noqa: BLE001
                log.error("QQ 入站补发失败: %r", exc)
        if self.on_message is not None:
            try:
                self.on_message(record)
            except Exception as exc:  # noqa: BLE001
                log.exception("QQ 消息回调失败: %r", exc)

    def _can_passive(self, message_id):
        entry = self.inbound.get(message_id)
        if not entry:
            return False
        window = config.QQ_PASSIVE_WINDOW_MINUTES * 60
        if time.time() - entry["at"] > window:
            return False
        return entry["used"] < config.QQ_MAX_PASSIVE_REPLIES

    def last_passive_msg_id(self):
        for message_id in reversed(list(self.inbound.keys())):
            if self._can_passive(message_id):
                return message_id
        return None

    def _take_passive_seq(self, message_id):
        entry = self.inbound.get(message_id)
        if not entry:
            return None
        entry["used"] += 1
        return entry["used"]

    def send_text(self, text, passive_msg_id=None):
        if self.loop is None or self.client is None:
            self.queue_text(text, "channel_not_ready")
            return {"ok": False, "passive": False, "msg_ids": [],
                    "queued": True, "error_code": None,
                    "error": "QQ channel not ready"}
        future = asyncio.run_coroutine_threadsafe(
            self._send_async(text, passive_msg_id), self.loop)
        try:
            return future.result(timeout=120)
        except Exception as exc:  # noqa: BLE001
            log.error("QQ 发送超时/异常: %r", exc)
            self.queue_text(text, "send_timeout")
            return {"ok": False, "passive": False, "msg_ids": [],
                    "queued": True, "error_code": None, "error": str(exc)}

    async def _send_async(self, text, passive_msg_id=None, allow_queue=True):
        chunks = split_text(text, config.QQ_CHUNK_LIMIT)
        sent_ids = []
        passive_used = False
        error_code = None
        error_text = ""
        for index, chunk in enumerate(chunks):
            passive = (
                passive_msg_id is not None
                and self._can_passive(passive_msg_id)
            )
            if passive:
                seq = self._take_passive_seq(passive_msg_id)
                try:
                    result = await self.client.api.post_c2c_message(
                        openid=self.owner_openid,
                        msg_type=0,
                        content=chunk,
                        msg_id=passive_msg_id,
                        msg_seq=seq,
                    )
                    passive_used = True
                    sent_ids.append(getattr(result, "id", None))
                    continue
                except ApiError as exc:
                    error_code = getattr(exc, "code", None)
                    error_text = str(exc)
                    log.warning("被动回复失败 code=%s，尝试主动发送", error_code)
            result = await self._send_active(chunk)
            if result.get("ok"):
                sent_ids.append(result.get("message_id"))
                continue
            error_code = result.get("error_code")
            error_text = result.get("error", "")
            queued = allow_queue and index < len(chunks)
            if queued:
                remainder = "\n".join(chunks[index:])
                self.queue_text(remainder, "send_failed:%s" % error_code)
            return {
                "ok": False,
                "passive": passive_used,
                "msg_ids": sent_ids,
                "queued": queued,
                "error_code": error_code,
                "error": error_text,
            }
        return {
            "ok": True,
            "passive": passive_used,
            "msg_ids": sent_ids,
            "queued": False,
            "error_code": None,
            "error": "",
        }

    async def _send_active(self, chunk):
        for attempt in range(3):
            try:
                result = await self.client.api.post_c2c_message(
                    openid=self.owner_openid,
                    msg_type=0,
                    content=chunk,
                )
                return {"ok": True,
                        "message_id": getattr(result, "id", None)}
            except RateLimitError as exc:
                wait = getattr(exc, "retry_after", None) or (2 ** attempt)
                log.warning("QQ 主动消息限频，%.1fs 后重试", wait)
                await asyncio.sleep(float(wait))
            except ApiError as exc:
                code = getattr(exc, "code", None)
                if code in FRIEND_OR_BLOCKED:
                    self.blocked_reason = "friend_or_blocked:%s" % code
                    log.error("QQ 主动消息不可用（好友/拒收）code=%s", code)
                    return {"ok": False, "error_code": code,
                            "error": str(exc)}
                if code == RATE_LIMIT_CODE:
                    await asyncio.sleep(2 ** attempt)
                    continue
                log.warning("QQ 主动消息失败 code=%s: %s", code, exc)
                return {"ok": False, "error_code": code, "error": str(exc)}
            except TransportError as exc:
                log.warning("QQ 传输错误: %s", exc)
                await asyncio.sleep(1)
            except Exception as exc:  # noqa: BLE001
                log.exception("QQ 主动消息异常: %r", exc)
                return {"ok": False, "error_code": None, "error": str(exc)}
        return {"ok": False, "error_code": RATE_LIMIT_CODE,
                "error": "rate limited"}

    def queue_text(self, text, reason):
        if not (text or "").strip():
            return
        data = load_json(config.QQ_DELIVERY_FILE, {"items": []})
        if not isinstance(data.get("items"), list):
            data["items"] = []
        data["items"].append({
            "text": text,
            "reason": reason,
            "queued_at": iso(),
        })
        write_json_atomic(config.QQ_DELIVERY_FILE, data)
        log.warning("QQ 消息已排队（%s）", reason)

    def flush_queue(self, passive_msg_id):
        if self.loop is None or self.client is None:
            return 0
        future = asyncio.run_coroutine_threadsafe(
            self._flush_queue(passive_msg_id), self.loop)
        try:
            return future.result(timeout=120)
        except Exception as exc:  # noqa: BLE001
            log.error("QQ 队列补发失败: %r", exc)
            return 0

    async def _flush_queue(self, passive_msg_id):
        data = load_json(config.QQ_DELIVERY_FILE, {"items": []})
        items = data.get("items") if isinstance(data, dict) else []
        if not items:
            return 0
        remaining = []
        sent = 0
        for item in items:
            text = item.get("text") or ""
            result = await self._send_async(
                text, passive_msg_id, allow_queue=False)
            if result.get("queued") or not result.get("ok"):
                remaining.append(item)
            else:
                sent += 1
        write_json_atomic(config.QQ_DELIVERY_FILE, {"items": remaining})
        return sent

    def pending_delivery(self):
        data = load_json(config.QQ_DELIVERY_FILE, {"items": []})
        items = data.get("items") if isinstance(data, dict) else []
        return len(items) if isinstance(items, list) else 0
