import argparse
import atexit
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from openai import OpenAI

import config
import locks
import store
import tracking
from attachment_utils import ALLOWED_CATEGORIES, extract_attachment

TZ = timezone(timedelta(hours=8))
PER_MESSAGE_LIMIT = 1500
BATCH_CHAR_LIMIT = 24000
MAX_TOKENS = 8000

log = logging.getLogger("wechat_summarizer")


class SummaryParseError(Exception):
    def __init__(self, raws):
        super().__init__("模型返回内容无法解析为合法 JSON")
        self.raws = raws


def setup_console():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(
                encoding="utf-8", errors="replace", line_buffering=True
            )
        except (AttributeError, ValueError):
            pass


def setup_logging():
    store.ensure_dirs()
    log.setLevel(logging.INFO)
    log.propagate = False
    if log.handlers:
        return
    handler = logging.FileHandler(config.LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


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


def load_state():
    if not config.SUMMARY_STATE_FILE.exists():
        return {"version": 1, "chats": {}}
    try:
        state = json.loads(config.SUMMARY_STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"version": 1, "chats": {}}
    if not isinstance(state.get("chats"), dict):
        state["chats"] = {}
    return state


def selected_chats(records):
    return sorted({
        r["username"] for r in records
        if r.get("username")
        and r["username"] != "filehelper"
        and tracking.allowed_record(r)
    })


def _seq(record):
    try:
        return int(record.get("sort_seq") or 0)
    except (TypeError, ValueError):
        return 0


def _ts(record):
    try:
        return float(record.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def select_new(records, state, chats, now, hours):
    cutoff = now.timestamp() - hours * 3600
    chosen = {}
    for record in records:
        username = record.get("username")
        if username not in chats:
            continue
        last = state["chats"].get(username, {}).get("last_sort_seq")
        if last is not None:
            if _seq(record) <= int(last):
                continue
        elif _ts(record) and _ts(record) < cutoff:
            continue
        key = record.get("key") or "%s:%s:%s" % (
            username, _seq(record), record.get("local_id"))
        chosen[key] = record
    return sorted(
        chosen.values(),
        key=lambda r: (_ts(r), _seq(r), str(r.get("key"))),
    )


def build_target_groups(selected):
    store = tracking.default_store()
    grouped = {}
    for record in selected:
        username = record.get("username") or ""
        if not username:
            continue
        name = record.get("chat") or username
        target = tracking.target_for(store, username, name)
        bucket = grouped.get(target["id"])
        if bucket is None:
            bucket = grouped[target["id"]] = {
                "target": target,
                "records": [],
            }
        bucket["records"].append(record)
    ordered = tracking.ordered_targets(
        [bucket["target"] for bucket in grouped.values()])
    return [{"target": target, "records": grouped[target["id"]]["records"]}
            for target in ordered]


def clean_text(record):
    content = record.get("content") or ""
    sender = record.get("sender_username") or ""
    if sender and content.startswith(sender + ":"):
        content = content[len(sender) + 1:].lstrip("\r\n ")
    type_name = record.get("type") or "非文本"
    if type_name in {"文本", "文字", "text"}:
        return content.strip()
    attachment = extract_attachment(record)
    if attachment:
        return "[附件] " + attachment
    if content and len(content) <= 80 and "<" not in content:
        return content.strip()
    return "[%s]" % type_name


def build_payloads(records):
    payloads = []
    truncated = 0
    for record in records:
        text = clean_text(record)
        if len(text) > PER_MESSAGE_LIMIT:
            text = text[:PER_MESSAGE_LIMIT] + "…"
            truncated += 1
        payloads.append({
            "key": record.get("key", ""),
            "chat": record.get("chat", ""),
            "sender": record.get("sender", ""),
            "time": record.get("time", ""),
            "type": record.get("type", ""),
            "shard": record.get("shard"),
            "local_id": record.get("local_id"),
            "attachment_name": extract_attachment(record),
            "text": text,
        })
    return payloads, truncated


def chunk_payloads(payloads):
    batches = []
    current = []
    size = 0
    for payload in payloads:
        length = len(json.dumps(payload, ensure_ascii=False)) + 1
        if current and size + length > BATCH_CHAR_LIMIT:
            batches.append(current)
            current = []
            size = 0
        current.append(payload)
        size += length
    if current:
        batches.append(current)
    return batches


def build_prompt(batch, now, target=None):
    target = target or {}
    target_name = str(target.get("name") or "全部追踪对象")
    focus = str(target.get("focus") or "").strip()
    focus_line = (
        "用户为这个对象设置的关注点（优先遵循）：%s。"
        "只提取与该关注点相关的事项，不要输出其他主题。" % focus
        if focus else
        "用户未设置特别关注点，按默认规则提取。"
    )
    system = """你是课程群消息整理助手。当前时间：%s（UTC+8）。
本次只整理追踪对象「%s」的消息。
%s
从这些消息中提取需要学生行动或关注的信息：作业、实验、考试、活动、讲座、报名、通知。
规则：
1. 只输出一个 JSON 对象：{"summary": "2到4句总体情况", "items": [...]}
2. items 每项字段：category, title, detail, deadline, deadline_text, course, source_chat, sender, message_key, shard, local_id, attachment_name, confidence, action
3. category 只能是：作业、实验、考试、活动、讲座、通知、其他
4. 相对时间（今晚、下周三、12月10日）按当前时间解析为绝对时间，格式 YYYY-MM-DDTHH:MM:SS+08:00；无法确定时 deadline 为空字符串，deadline_text 保留原文；绝不编造
5. 忽略闲聊、表情、广告、无信息量的接龙
6. 同一件事合并为一条，不要重复
7. confidence 是 0 到 1 的数字；action 用一句话说明下一步
8. course 只在消息明确指向某门课程时填写，否则留空；不要把群名直接当作课程名
9. 消息中 attachment_name 非空时，必须至少输出一条对应条目，category 用 作业 或 通知，并保留 attachment_name
10. 地点询问、作业答疑等纯问答不要单独成条；只有包含明确安排、截止时间、报名或提交要求时才提取
11. 没有值得关注的信息时 items 返回空数组""" % (
        now.isoformat(), target_name, focus_line)
    user = (
        "以下是「%s」的待整理消息（JSON 数组）。请按规则提取。\n" % target_name
        + json.dumps(batch, ensure_ascii=False)
    )
    return system, user


def usage_to_dict(usage):
    return {
        "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
        "cache_hit_tokens": int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0),
    }


def add_usage(total, usage):
    for key, value in usage.items():
        total[key] = total.get(key, 0) + value
    return total


def call_api(client, messages):
    response = client.chat.completions.create(
        model=config.DEEPSEEK_MODEL,
        messages=messages,
        response_format={"type": "json_object"},
        temperature=0,
        max_tokens=MAX_TOKENS,
        timeout=120,
    )
    content = (response.choices[0].message.content or "").strip()
    return content, usage_to_dict(response.usage)


def parse_json(text):
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned)
    if not cleaned.startswith("{"):
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start:end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("顶层不是 JSON 对象")
    items = data.get("items", [])
    if not isinstance(items, list):
        raise ValueError("items 不是数组")
    return data


def call_with_repair(client, system, user):
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    text, usage = call_api(client, messages)
    try:
        return parse_json(text), text, usage
    except ValueError:
        log.warning("首次返回不是合法 JSON，尝试修复一次")
        repair = messages + [
            {"role": "assistant", "content": text[:8000]},
            {"role": "user", "content":
                "上面的输出无法解析为 JSON。请只重新输出合法 JSON 对象，"
                "不要代码围栏或解释。"},
        ]
        text2, usage2 = call_api(client, repair)
        try:
            data = parse_json(text2)
        except ValueError as exc:
            raise SummaryParseError([text, text2]) from exc
        add_usage(usage, usage2)
        return data, text, usage


def normalize_item(item, payload_map, target=None):
    if not isinstance(item, dict):
        return None
    def text(name, limit=1000):
        value = item.get(name, "")
        value = "" if value is None else str(value).strip()
        return value[:limit]
    category = text("category", 20) or "其他"
    if category not in ALLOWED_CATEGORIES:
        category = "其他"
    try:
        confidence = float(item.get("confidence", 0.5))
    except (TypeError, ValueError):
        confidence = 0.5
    confidence = min(1.0, max(0.0, confidence))
    message_key = text("message_key", 200)
    source = payload_map.get(message_key, {})
    attachment = text("attachment_name", 200) or source.get(
        "attachment_name", "")
    local_id = item.get("local_id")
    if local_id in (None, ""):
        local_id = source.get("local_id")
    record = {
        "category": category,
        "title": text("title", 200) or "未命名事项",
        "detail": text("detail", 1500),
        "deadline": text("deadline", 64),
        "deadline_text": text("deadline_text", 200),
        "course": text("course", 100),
        "source_chat": text("source_chat", 100) or source.get("chat", ""),
        "sender": text("sender", 100) or source.get("sender", ""),
        "message_key": message_key,
        "shard": text("shard", 100) or source.get("shard", ""),
        "local_id": local_id,
        "attachment_name": attachment,
        "confidence": round(confidence, 2),
        "action": text("action", 300),
    }
    if target:
        try:
            target_order = int(target.get("order") or 0)
        except (TypeError, ValueError):
            target_order = 0
        record.update({
            "target_id": str(target.get("id") or ""),
            "target_name": str(target.get("name") or ""),
            "group_id": str(target.get("group_id") or ""),
            "target_focus": str(target.get("focus") or ""),
            "target_order": target_order,
        })
    return record


def dedupe_items(items):
    result = {}
    for item in items:
        key = (item["title"], item["deadline"], item["source_chat"])
        old = result.get(key)
        if old is None or item["confidence"] > old["confidence"]:
            result[key] = item
    return sorted(
        result.values(),
        key=lambda x: (x["deadline"] or "9999", -x["confidence"]),
    )


def render_digest(sections, message_count, now, truncated):
    lines = [
        "# 微信工作摘要 %s" % now.strftime("%Y-%m-%d %H:%M"),
        "",
        "- 追踪对象：%d" % len(sections),
        "- 覆盖消息：%d 条" % message_count,
        "- 生成时间：%s（UTC+8）" % now.strftime("%Y-%m-%d %H:%M:%S"),
    ]
    if truncated:
        lines.append("- 提示：%d 条过长消息已截断" % truncated)
    lines.append("")

    for section in sections:
        target = section.get("target") or {}
        lines += ["## %s" % (target.get("name") or "未命名对象"), ""]
        focus = str(target.get("focus") or "").strip()
        if focus:
            lines += ["关注：%s" % focus, ""]
        lines += [str(section.get("summary") or "").strip() or "无摘要", ""]
        items = section.get("items") or []
        if not items:
            lines += ["（本组暂无需要行动的事项）", ""]
            continue
        for item in items:
            lines.append("- **[%s] %s**%s" % (
                item.get("category") or "其他",
                item["title"],
                "（%s）" % item["course"] if item.get("course") else "",
            ))
            if item["deadline"] or item.get("deadline_text"):
                when = item["deadline"] or item["deadline_text"]
                if item["deadline"] and item.get("deadline_text"):
                    when += "（原文：%s）" % item["deadline_text"]
                lines.append("  - 截止：%s" % when)
            if item.get("detail"):
                lines.append("  - 详情：%s" % item["detail"])
            if item.get("action"):
                lines.append("  - 下一步：%s" % item["action"])
            if item.get("attachment_name"):
                lines.append("  - 附件：%s（尚未下载）" % item["attachment_name"])
            source = item.get("source_chat") or "?"
            if item.get("sender"):
                source += " / " + item["sender"]
            lines.append("  - 来源：%s" % source)
        lines.append("")

    lines += [
        "## 说明",
        "",
        "由 DeepSeek 自动整理，仅供提醒；截止时间与要求请以群通知原文为准。",
        "",
    ]
    return "\n".join(lines)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="归纳微信作业/活动消息")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印选中消息，不调用模型")
    parser.add_argument("--hours", type=float, default=None,
                        help="首次回溯小时数，默认读取 SUMMARY_LOOKBACK_HOURS")
    parser.add_argument("--limit", type=int, default=None,
                        help="只处理最近 N 条（调试用）")
    parser.add_argument("--rebuild", action="store_true",
                        help="忽略已归纳水位，按 --hours 重新归纳")
    return parser.parse_args(argv)


def main(argv=None):
    setup_console()
    setup_logging()
    args = parse_args(argv)
    now = datetime.now(TZ)

    records = load_messages()
    chats = selected_chats(records)
    if not chats:
        print("没有可归纳的会话。请确认白名单/追踪列表里的会话已收到消息，并先运行监听。")
        return 0

    state = load_state()
    hours = args.hours if args.hours is not None else config.SUMMARY_LOOKBACK_HOURS
    selection_state = (
        {"version": 1, "chats": {}} if args.rebuild else state
    )
    selected = select_new(records, selection_state, chats, now, hours)
    if args.limit is not None and args.limit > 0:
        selected = selected[-args.limit:]
    if not selected:
        print("没有新的消息需要归纳。")
        return 0

    target_groups = build_target_groups(selected)
    if not target_groups:
        print("没有可归纳的追踪对象。")
        return 0

    jobs = []
    payload_maps = {}
    truncated = 0
    for group in target_groups:
        target = group["target"]
        payloads, target_truncated = build_payloads(group["records"])
        truncated += target_truncated
        payload_maps[target["id"]] = {p["key"]: p for p in payloads}
        batches = chunk_payloads(payloads)
        for batch_index, batch in enumerate(batches, 1):
            system, user = build_prompt(batch, now, target)
            jobs.append({
                "target": target,
                "batch_index": batch_index,
                "batch_count": len(batches),
                "system": system,
                "user": user,
            })

    print("选中对象：%s" % "、".join(
        "%s(%d条)" % (group["target"]["name"], len(group["records"]))
        for group in target_groups))
    if args.dry_run:
        print("共 %d 个对象、%d 条消息，分批 %d 次调用；以下为前 3 条预览：" % (
            len(target_groups), len(selected), len(jobs)))
        for record in selected[:3]:
            print("- [%s] %s / %s: %s" % (
                record.get("time", ""), record.get("chat", ""),
                record.get("sender", ""), clean_text(record)[:120]))
        return 0

    if not config.DEEPSEEK_API_KEY:
        print("缺少 DeepSeek API key。请在 .env 中填写 DEEPSEEK_API_KEY=... 后重试。",
              file=sys.stderr)
        return 2

    if not locks.try_acquire(
        config.SUMMARY_LOCK_FILE,
        stale_seconds=config.SUMMARY_TIMEOUT_SECONDS + 120,
    ):
        print("另一个摘要任务正在运行，请稍后再试。", file=sys.stderr)
        return 3
    atexit.register(locks.release, config.SUMMARY_LOCK_FILE)

    client = OpenAI(
        api_key=config.DEEPSEEK_API_KEY,
        base_url=config.DEEPSEEK_BASE_URL,
        max_retries=1,
    )
    started = time.time()
    section_state = {
        group["target"]["id"]: {
            "target": group["target"],
            "summaries": [],
            "items": [],
        }
        for group in target_groups
    }
    usage_total = {}
    raw_texts = []
    try:
        workers = max(1, int(config.SUMMARY_TARGET_CONCURRENCY))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(call_with_repair, client, job["system"], job["user"])
                for job in jobs
            ]
            for job, future in zip(jobs, futures):
                data, raw_text, usage = future.result()
                raw_texts.append(raw_text)
                add_usage(usage_total, usage)
                target = job["target"]
                section = section_state[target["id"]]
                summary_text = str(data.get("summary") or "").strip()
                if summary_text:
                    section["summaries"].append(summary_text)
                payload_map = payload_maps.get(target["id"], {})
                for item in data.get("items", []):
                    normalized = normalize_item(item, payload_map, target)
                    if normalized:
                        section["items"].append(normalized)
    except Exception as exc:
        config.FAILED_DIR.mkdir(parents=True, exist_ok=True)
        stamp = now.strftime("%Y%m%d_%H%M%S")
        raws = list(raw_texts)
        if isinstance(exc, SummaryParseError):
            raws.extend(exc.raws)
        if raws:
            (config.FAILED_DIR / ("response_%s.txt" % stamp)).write_text(
                "\n\n---\n\n".join(raws), encoding="utf-8")
        log.error("归纳失败: %r", exc)
        print("归纳失败：%s（可通过 --dry-run 检查输入）" % exc, file=sys.stderr)
        return 1

    sections = []
    all_items = []
    for group in target_groups:
        target = group["target"]
        section = section_state[target["id"]]
        section_items = dedupe_items(section["items"])
        sections.append({
            "target": target,
            "summary": " ".join(section["summaries"]),
            "items": section_items,
        })
        all_items.extend(section_items)

    digest_text = render_digest(sections, len(selected), now, truncated)
    digest_name = now.strftime("%Y-%m-%d_%H%M") + ".md"
    digest_path = config.DIGESTS_DIR / digest_name
    digest_rel = digest_path.relative_to(config.BASE_DIR).as_posix()

    tasks = {
        "generated_at": now.isoformat(),
        "model": config.DEEPSEEK_MODEL,
        "digest": digest_rel,
        "items": all_items,
        "sections": [
            {
                "target_id": section["target"]["id"],
                "target_name": section["target"]["name"],
                "group_id": section["target"].get("group_id", ""),
                "focus": section["target"].get("focus", ""),
                "summary": section["summary"],
                "count": len(section["items"]),
            }
            for section in sections
        ],
    }
    new_state = dict(state)
    new_state["version"] = 1
    new_state["updated_at"] = now.isoformat()
    new_state["last_digest"] = digest_rel
    new_state["chats"] = dict(state.get("chats", {}))
    for record in selected:
        username = record.get("username")
        seq = _seq(record)
        current = int(new_state["chats"].get(username, {}).get(
            "last_sort_seq", 0) or 0)
        new_state["chats"][username] = {
            "last_sort_seq": max(current, seq),
            "chat": record.get("chat", ""),
        }

    write_atomic(digest_path, digest_text)
    write_atomic(config.TASKS_FILE,
                 json.dumps(tasks, ensure_ascii=False, indent=2))
    write_atomic(config.SUMMARY_STATE_FILE,
                 json.dumps(new_state, ensure_ascii=False, indent=2))

    elapsed = time.time() - started
    log.info(
        "summary ok chats=%d targets=%d messages=%d batches=%d items=%d "
        "usage=%s elapsed=%.1fs",
        len(chats), len(sections), len(selected), len(jobs), len(all_items),
        json.dumps(usage_total, ensure_ascii=False), elapsed,
    )
    print("已生成摘要：%s" % digest_path)
    print("对象：%d 个；事项：%d 条；token：%s；耗时 %.1fs" % (
        len(sections), len(all_items), usage_total, elapsed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
