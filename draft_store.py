"""Main-chat drafts and last-open location, private to this TUI installation."""

import json
import msvcrt
from pathlib import Path


PATH = Path(__file__).with_name(".main-drafts.json")


def read():
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("drafts", {}), dict):
        raise ValueError("本地草稿文件格式无效")
    return data


def key(chat):
    current = chat.current or {}
    if current.get("id"):
        return ("thread", current["id"])
    if current.get("cwd"):
        return ("project", chat.project_id, current["cwd"])
    return None


def encoded(location):
    return json.dumps(location, ensure_ascii=False)


def update(location, record, *, active=False, previous=None):
    with PATH.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            data = read()
            drafts = data.setdefault("drafts", {})
            if record is not None:
                if record["text"] or record["files"]:
                    drafts[encoded(location)] = record
                else:
                    drafts.pop(encoded(location), None)
            if previous:
                drafts.pop(encoded(previous), None)
            if active or (previous and data.get("last") == list(previous)):
                data["last"] = location
            tmp = PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(PATH)
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
