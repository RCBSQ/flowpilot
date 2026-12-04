import json
import os

import config


def ensure_dirs():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_state():
    if not config.STATE_FILE.exists():
        return {"chats": {}}
    try:
        state = json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"chats": {}}
    if not isinstance(state.get("chats"), dict):
        state["chats"] = {}
    return state


def save_state(state):
    ensure_dirs()
    tmp = config.STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, config.STATE_FILE)


def append_messages(records):
    if not records:
        return
    ensure_dirs()
    with open(config.MESSAGES_FILE, "a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()
