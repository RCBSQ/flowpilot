import json
from pathlib import Path

import config


def load_manifest():
    path = Path(config.ARCHIVE_MANIFEST)
    if not path.exists():
        return {"items": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"items": {}}
    return data if isinstance(data, dict) else {"items": {}}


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
        lines.append("缺失附件请在微信中打开后再归档。")
    return "\n".join(lines)
