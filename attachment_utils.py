import html
import re
from pathlib import Path

DEFAULT_CATEGORY = "未分类"
ALLOWED_CATEGORIES = {"作业", "实验", "考试", "活动", "讲座", "通知", "其他"}

FILE_EXTS = (
    "pdf|docx?|pptx?|xlsx?|zip|rar|7z|tar|gz|txt|md|csv|"
    "py|ipynb|jpg|jpeg|png|gif|webp|bmp|mp4|mov|avi|"
    "mp3|wav|m4a|silk|amr"
)
INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    "COM%d" % i for i in range(1, 10)
} | {"LPT%d" % i for i in range(1, 10)}


def _xml_tag(content, tag):
    match = re.search(r"<%s>(.*?)</%s>" % (tag, tag), content, re.S | re.I)
    if not match:
        return ""
    return html.unescape(match.group(1)).strip()


def extract_attachment(record):
    content = record.get("content") or ""
    if record.get("type") != "文件/链接/卡片":
        return ""
    title = _xml_tag(content, "title")
    if not title:
        return ""
    if "拍了拍" in title or "拍一拍" in title:
        return ""
    if re.search(r"<type>\s*62\s*</type>", content):
        return ""

    fileext = _xml_tag(content, "fileext")
    total_text = _xml_tag(content, "totallen")
    has_attach_id = bool(re.search(r"<attachid>", content, re.I))
    has_ext = bool(re.search(r"\.(?:%s)$" % FILE_EXTS, title, re.I))
    try:
        total_ok = bool(total_text) and int(total_text) > 0
    except ValueError:
        total_ok = False
    fileext_ok = bool(fileext) and fileext.lower() not in {"", "undefined"}

    if not (fileext_ok or total_ok or (has_attach_id and has_ext) or has_ext):
        return ""
    return title.replace("/", "_").replace("\\", "_")[:200]


def normalize_category(value):
    category = str(value or "").strip()
    return category if category in ALLOWED_CATEGORIES else DEFAULT_CATEGORY


def sanitize_component(value, fallback=DEFAULT_CATEGORY, max_len=120):
    name = INVALID_CHARS.sub("_", str(value or "")).strip()
    name = name.strip(". ")
    if not name:
        return fallback
    if Path(name).stem.upper() in RESERVED_NAMES:
        name = "_" + name
    if len(name) > max_len:
        stem, dot, suffix = name.rpartition(".")
        if dot and 0 < len(suffix) <= 12:
            keep = max(1, max_len - len(suffix) - 1)
            name = stem[:keep] + "." + suffix
        else:
            name = name[:max_len]
    name = name.rstrip(". ")
    return name or fallback


def unique_path(path):
    path = Path(path)
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    index = 2
    while True:
        candidate = path.with_name("%s (%d)%s" % (stem, index, suffix))
        if not candidate.exists():
            return candidate
        index += 1


def ensure_within(root, path):
    root = Path(root).resolve()
    target = Path(path).resolve()
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False
