import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
from digest_format import attachment_stats, build_receipt
from todos import origin_key, store_path, write_json_atomic

TZ = timezone(timedelta(hours=8))
log = logging.getLogger("wechat_digest_pending")


def iso(moment=None):
    return (moment or datetime.now(TZ)).isoformat()


def load_pending():
    path = Path(config.QQ_PENDING_FILE)
    if not path.exists():
        return {"status": "none"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"status": "none"}
    return data if isinstance(data, dict) else {"status": "none"}


def save_pending(pending):
    pending["updated_at"] = iso()
    write_json_atomic(config.QQ_PENDING_FILE, pending)


def append_audit(event):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": iso()}
    record.update(event)
    with open(config.QQ_AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


def expire(pending):
    try:
        expires = datetime.fromisoformat(pending.get("expires_at"))
    except (TypeError, ValueError, AttributeError):
        return pending
    if datetime.now(TZ) >= expires and pending.get("status") == "pending":
        pending["status"] = "expired"
        save_pending(pending)
        append_audit({"event": "expired"})
    return pending


def merge_pending_items(carried, new, limit=100):
    merged = {}
    for item in list(carried or []) + list(new or []):
        if not isinstance(item, dict):
            continue
        key = origin_key(item)
        if key in merged:
            del merged[key]
        merged[key] = item
    values = list(merged.values())
    if limit and len(values) > limit:
        values = values[-limit:]
    return values


def _target_fields(item):
    target_name = (item.get("target_name")
                   or item.get("source_chat")
                   or "待确认事项")
    try:
        target_order = int(item.get("target_order") or 0)
    except (TypeError, ValueError):
        target_order = 0
    item["target_id"] = str(item.get("target_id") or "legacy:%s" % target_name)
    item["target_name"] = str(target_name)
    item["group_id"] = str(item.get("group_id") or "")
    item["target_focus"] = str(item.get("target_focus") or "")
    item["target_order"] = target_order
    return item


def prepare_items(items):
    prepared = []
    for position, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        prepared.append((position, _target_fields(dict(item))))
    prepared.sort(key=lambda pair: (
        0 if pair[1]["group_id"] else 1,
        pair[1]["target_order"],
        pair[1]["target_name"].casefold(),
        pair[0],
    ))
    values = [item for _, item in prepared]
    for index, item in enumerate(values, 1):
        item["index"] = index
    return values


def ensure_prepared(pending):
    items = pending.get("items") or []
    if items and all(isinstance(item, dict) and "index" in item
                     for item in items):
        return items
    prepared = prepare_items(items)
    if prepared != items:
        pending["items"] = prepared
        save_pending(pending)
    return prepared


def build_pending_text(items, carried=0):
    now = datetime.now(TZ)
    lines = [
        "【微信工作摘要 %s】待确认 %d 条" % (
            now.strftime("%m-%d %H:%M"), len(items)),
    ]
    archived, missing, unknown = attachment_stats(items)
    if archived or missing or unknown:
        lines.append("附件：已归档 %d，缺失 %d，待处理 %d" % (
            archived, missing, unknown))
    if carried:
        lines.append("含 %d 条此前未确认的事项；编号以本条摘要为准。" % carried)
    lines.append("")

    limit = max(1, int(config.NOTIFY_MAX_ITEMS))
    shown = 0
    current_target = None
    for item in items:
        if shown >= limit:
            break
        target_name = item.get("target_name") or "未分组"
        if target_name != current_target:
            current_target = target_name
            lines.append("【%s】" % target_name)
            focus = str(item.get("target_focus") or "").strip()
            if focus:
                lines.append("关注：%s" % (focus[:60] + ("…" if len(focus) > 60 else "")))
        title = str(item.get("title") or "未命名事项")[:60]
        line = "%d. [%s] %s" % (
            item.get("index", shown + 1),
            item.get("category") or "其他",
            title,
        )
        deadline = item.get("deadline") or item.get("deadline_text")
        if deadline:
            line += "｜截止 %s" % str(deadline)[:24]
        lines.append(line)
        shown += 1
    if len(items) > shown:
        lines.append("…另有 %d 条，请在控制台确认页选择。" % (len(items) - shown))
    lines.append("")
    if len(items) == 1:
        lines.append("回复：/确认 或 /确认 1")
    else:
        lines.append("回复：/确认 全部 或 /确认 1,3")
    return "\n".join(lines)


def parse_selection(text):
    raw = str(text or "").strip().strip("。！!. ")
    if not raw or raw.casefold() in {"全部", "所有", "all", "*"}:
        return None
    normalized = (raw.replace("，", ",").replace("、", ",")
                  .replace("；", ",").replace(";", ",")
                  .replace(" ", ","))
    tokens = [token for token in normalized.split(",") if token]
    if not tokens:
        return None
    result = set()
    for token in tokens:
        match = re.fullmatch(r"(\d+)\s*[-–—~]\s*(\d+)", token)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start < 1 or end < start:
                raise ValueError("编号范围无效：%s" % token)
            if end - start > 1000:
                raise ValueError("编号范围过大：%s" % token)
            result.update(range(start, end + 1))
        elif token.isdigit():
            value = int(token)
            if value < 1:
                raise ValueError("编号必须从 1 开始")
            result.add(value)
        else:
            raise ValueError("无法识别编号：%s" % token)
    return sorted(result)


def _view_item(item):
    return {
        "index": item.get("index"),
        "title": item.get("title") or "未命名事项",
        "category": item.get("category") or "其他",
        "deadline": item.get("deadline") or "",
        "deadline_text": item.get("deadline_text") or "",
        "detail": item.get("detail") or "",
        "action": item.get("action") or "",
        "attachment_name": item.get("attachment_name") or "",
        "source_chat": item.get("source_chat") or "",
        "sender": item.get("sender") or "",
        "target_id": item.get("target_id") or "",
        "target_name": item.get("target_name") or "未分组",
        "group_id": item.get("group_id") or "",
        "target_focus": item.get("target_focus") or "",
    }


def pending_view():
    pending = load_pending()
    if pending.get("status") == "pending":
        pending = expire(pending)
    if pending.get("status") != "pending":
        return {
            "status": pending.get("status", "none"),
            "sent_at": pending.get("sent_at", ""),
            "expires_at": pending.get("expires_at", ""),
            "count": 0,
            "items": [],
            "sections": [],
        }
    items = ensure_prepared(pending)
    sections = []
    current = None
    for item in items:
        target_name = item.get("target_name") or "未分组"
        if current is None or current["target_name"] != target_name:
            current = {
                "target_id": item.get("target_id") or "",
                "target_name": target_name,
                "group_id": item.get("group_id") or "",
                "focus": item.get("target_focus") or "",
                "items": [],
            }
            sections.append(current)
        current["items"].append(_view_item(item))
    return {
        "status": "pending",
        "sent_at": pending.get("sent_at", ""),
        "expires_at": pending.get("expires_at", ""),
        "count": len(items),
        "confirmed_indexes": pending.get("confirmed_indexes") or [],
        "items": [_view_item(item) for item in items],
        "sections": sections,
    }


def confirm(store, indexes=None, source="qq", message_id=None, record_ts=None):
    pending = load_pending()
    if pending.get("status") == "pending":
        pending = expire(pending)
    if pending.get("status") != "pending":
        return {"ok": False, "status": pending.get("status", "none"),
                "error": "当前没有待确认的摘要"}
    items = ensure_prepared(pending)
    if not items:
        return {"ok": False, "status": "pending",
                "error": "当前没有待确认事项"}
    sent_at = pending.get("sent_at")
    if record_ts is not None and sent_at:
        try:
            if float(record_ts) < datetime.fromisoformat(sent_at).timestamp() - 5:
                append_audit({"event": "confirm_before_send"})
                return {"ok": False, "status": "pending", "silent": True,
                        "error": "确认早于摘要发送时间"}
        except (TypeError, ValueError):
            pass

    available = {int(item["index"]) for item in items}
    if indexes is None:
        selected = items
    else:
        wanted = sorted({int(index) for index in indexes})
        invalid = [index for index in wanted if index not in available]
        if invalid:
            return {
                "ok": False,
                "status": "pending",
                "error": "编号不存在：%s。当前可选编号：%s" % (
                    ", ".join(str(x) for x in invalid),
                    ", ".join(str(x) for x in sorted(available))),
            }
        if not wanted:
            return {"ok": False, "status": "pending", "error": "未选择任何事项"}
        selected = [item for item in items if int(item["index"]) in wanted]

    merged = store.merge_digest_items(selected)
    selected_indexes = sorted(int(item["index"]) for item in selected)
    selected_set = set(selected_indexes)
    remaining = [item for item in items
                 if int(item["index"]) not in selected_set]
    todo_path = store_path(config.TODO_RENDER_FILE)
    pending["confirmed_indexes"] = sorted(
        set(pending.get("confirmed_indexes") or []) | selected_set)
    pending["last_confirm_at"] = iso()
    if remaining:
        pending["items"] = remaining
        pending["status"] = "pending"
        save_pending(pending)
        remaining_indexes = sorted(int(item["index"]) for item in remaining)
        prefix = "已确认 %d 条（编号 %s）" % (
            len(selected), ", ".join(str(x) for x in selected_indexes))
        base = build_receipt(todo_path, merged.get("total", 0), prefix=prefix)
        receipt = "%s\n剩余 %d 条待确认：编号 %s。回复 /确认 %s 或 /确认 全部。" % (
            base, len(remaining),
            ", ".join(str(x) for x in remaining_indexes),
            ", ".join(str(x) for x in remaining_indexes),
        )
        append_audit({
            "event": "partial_confirm", "source": source,
            "message_id": message_id, "selected": selected_indexes,
            "remaining": remaining_indexes,
        })
        return {
            "ok": True, "status": "pending", "receipt": receipt,
            "confirmed_indexes": selected_indexes,
            "remaining_indexes": remaining_indexes,
            "remaining": len(remaining),
            "todo_total": merged.get("total", 0),
        }

    pending["items"] = []
    pending["status"] = "confirmed"
    pending["confirmed_at"] = iso()
    pending["confirm_key"] = message_id
    save_pending(pending)
    prefix = "已确认 %d 条（编号 %s）" % (
        len(selected), ", ".join(str(x) for x in selected_indexes))
    receipt = build_receipt(todo_path, merged.get("total", 0), prefix=prefix)
    append_audit({
        "event": "confirmed", "source": source, "message_id": message_id,
        "selected": selected_indexes,
    })
    return {
        "ok": True, "status": "confirmed", "receipt": receipt,
        "confirmed_indexes": selected_indexes,
        "remaining_indexes": [], "remaining": 0,
        "todo_total": merged.get("total", 0),
    }
