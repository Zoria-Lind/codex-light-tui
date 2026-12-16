import sqlite3,json,tempfile,os
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import desktop_projects as dp
from main import CodexLight

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    dp.ROOT = root
    dp.QUEUE = root / "queue"
    pid = "10000000-0000-4000-8000-000000000001"
    path = root / ".codex-global-state.json"
    state = {"electron-renderer-content-owner":"test","local-projects":{},
             dp.BRIDGE:{"local:"+str(root):{}}, "project-order":[],
             "electron-owner-atoms:test":{"sidebar-custom-sections-v3":{"a":{"sections":[{"id":"x","itemKeys":[]}]}}},
             "thread-project-assignments":{}, "thread-project-membership-host-ids":{}, "projectless-thread-ids":[]}
    path.write_text(json.dumps(state))
    (root / ".ui-state.json").write_text(json.dumps({"project_sections":{pid:"x"}}))
    db = sqlite3.connect(root / "state_5.sqlite")
    db.executescript("create table projects(id,name,metadata,created_at_ms,updated_at_ms); create table project_roots(project_id,path,position); create table threads(id,project_id,archived,source);")
    db.execute("insert into projects values (?, 'sample','{}',1,2)",(pid,))
    db.execute("insert into project_roots values (?,?,0)",(pid,str(root)))
    db.execute("insert into threads values ('t',?,0,'cli')",(pid,))
    db.commit()
    db.close()
    with patch.dict(os.environ,{},clear=True):
        assert not CodexLight.desktop_sync_enabled(SimpleNamespace())
    assert dp.enqueue(root,pid,False)
    path.write_text("{")
    try:
        dp.sync(root)
    except ValueError:
        assert path.read_text()=="{"
    else:
        raise AssertionError
    path.write_text(json.dumps(state))
    with patch.object(dp,"desktop_open",return_value=True):
        try:
            dp.sync(root)
        except RuntimeError:
            assert json.loads(path.read_bytes())==state
        else:
            raise AssertionError
    with patch.object(dp,"desktop_open",return_value=False):
        assert dp.sync(root)==[pid]
        assert json.loads(next(root.glob("*.pre-project-sync")).read_bytes())==state
        out=json.loads(path.read_bytes())
        assert out["local-projects"][pid]["rootPaths"]==[str(root)]
        assert out["thread-project-assignments"]["t"]["projectId"]==pid
        assert dp.enqueue(root,pid,False)
        assert dp.sync(root)==[] and json.loads(path.read_bytes())==out
    print("PASS: opt-in, malformed state, running desktop, backup, registration and duplicate")
