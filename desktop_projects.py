"""Register locally created projects only while the desktop is fully closed."""
import csv
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parent
QUEUE = ROOT / ".shared-runtime" / "project-sync"
BRIDGE = "app-server-project-id-by-legacy-project-id-by-host"


def owner(state):
    return state["electron-renderer-content-owner"]


def enqueue(home, pid, launch=True):
    if os.name != "nt" or not (home / "state_5.sqlite").is_file():
        return False
    state = json.loads((home / ".codex-global-state.json").read_bytes())
    if "local:" + str(home) not in state.get(BRIDGE, {}):
        return False
    QUEUE.mkdir(parents=True, exist_ok=True)
    ticket = QUEUE / (str(UUID(pid)) + ".pending")
    ticket.write_text(owner(state), encoding="utf-8")
    if launch:
        resume(home)
    return True


def resume(home):
    if os.name == "nt" and any(QUEUE.glob("*.pending")):
        subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")), __file__, str(home)],
                         creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
                         close_fds=True)


def merge(state, home, db, sections, ids):
    projects = state["local-projects"]
    aliases = state[BRIDGE]["local:" + str(home)]
    layouts = state["electron-owner-atoms:" + owner(state)]["sidebar-custom-sections-v3"]
    if len(layouts) != 1:
        raise ValueError("ambiguous desktop layout")
    groups = {g["id"]: g for g in next(iter(layouts.values()))["sections"]}
    added = []
    for pid in ids:
        row = db.execute("SELECT name,metadata,created_at_ms,updated_at_ms FROM projects WHERE id=?", (pid,)).fetchone()
        roots = [r[0] for r in db.execute("SELECT path FROM project_roots WHERE project_id=? ORDER BY position", (pid,))]
        if not row or len(roots) != 1 or not Path(roots[0]).is_dir():
            continue
        if any(k.startswith("codex.") for k in json.loads(row[1])):
            continue
        if pid in aliases.values() or pid in aliases or pid in projects:
            continue
        if any(Path(p) == Path(roots[0]) for v in projects.values() for p in v["rootPaths"]):
            continue
        section = sections.get(pid)
        if section is None or (section and section not in groups):
            continue
        projects[pid] = dict(id=pid, name=row[0], rootPaths=roots, createdAt=row[2], updatedAt=row[3])
        aliases[pid] = pid
        if pid not in state["project-order"]:
            state["project-order"].append(pid)
        key = "codex:project:" + pid
        if section and not any(key in g["itemKeys"] for g in groups.values()):
            groups[section]["itemKeys"].append(key)
        for (tid,) in db.execute("SELECT id FROM threads WHERE project_id=? AND archived=0 AND source IN ('vscode','cli')", (pid,)):
            if tid in state["projectless-thread-ids"] or tid in state["thread-project-assignments"]:
                continue
            if state["thread-project-membership-host-ids"].get(tid, "local") == "local":
                state["thread-project-assignments"][tid] = dict(projectKind="local", projectId=pid)
                state["thread-project-membership-host-ids"][tid] = "local"
        added.append(pid)
    return added


def desktop_open():
    result = subprocess.check_output([str(Path(os.environ["SystemRoot"]) / "System32/tasklist.exe"),
                                      "/FO", "CSV", "/NH"], creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
    names = {row[0].lower() for row in csv.reader(result.decode("mbcs", "replace").splitlines()) if row}
    return "system" not in names or bool(names & {"chatgpt.exe", "codexdesktop.exe"})


def sync(home, preview=False):
    path = home / ".codex-global-state.json"
    raw = path.read_bytes()
    state = json.loads(raw)
    tickets = {p.stem:p for p in QUEUE.glob("*.pending") if p.read_text(encoding="utf-8") == owner(state)}
    sections = json.loads((ROOT / ".ui-state.json").read_bytes())["project_sections"]
    db = sqlite3.connect((home / "state_5.sqlite").as_uri() + "?mode=ro", uri=True)
    try:
        added = merge(state, home, db, sections, tickets)
    finally:
        db.close()
    if preview:
        return added
    if added:
        data = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
        if json.loads(data) != state:
            raise ValueError("serialization mismatch")
        tmp = path.with_suffix("." + uuid4().hex + ".tmp")
        backup = path.with_suffix("." + uuid4().hex + ".pre-project-sync")
        try:
            tmp.write_bytes(data)
            if desktop_open() or path.read_bytes() != raw:
                raise RuntimeError("desktop busy")
            backup.write_bytes(raw)
            if desktop_open() or backup.read_bytes() != raw or path.read_bytes() != raw:
                raise RuntimeError("snapshot changed")
            tmp.replace(path)
            if path.read_bytes() != data:
                raise RuntimeError("verification failed")
        finally:
            tmp.unlink(missing_ok=True)
    for pid, ticket in tickets.items():
        if pid in added:
            ticket.write_text(json.dumps(sections[pid]), encoding="utf-8")
        ticket.replace(ticket.with_suffix(".done" if pid in added else ".skipped"))
    return added


def run(home):
    import msvcrt
    with (QUEUE / "sync.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        log = QUEUE / "status.txt"
        for attempt in range(3):
            try:
                log.write_text("waiting for desktop exit")
                while desktop_open():
                    time.sleep(6)
                time.sleep(2)
                count = len(sync(home))
                log.write_text(f"registered {count}, pending {len(list(QUEUE.glob('*.pending')))}")
                return
            except Exception as error:
                log.write_text(f"attempt {attempt+1}: {type(error).__name__}")
                time.sleep(3)


if __name__ == "__main__" and os.environ.get("CODEX_LIGHT_PROJECT_SYNC") == "1":
    run(Path(sys.argv[1]))
