"""D51: the chat overlay in SQLite — same dict semantics as the old chats.json, atomic writes, one-time import, a way back.

Run:  uv run python tests/test_overlay.py        (PASS/FAIL per check, exit 1 on failure)
Isolated: its own HOME and LOOM_HOME in a temp dir; never touches ~/.claude or ~/.loom.
"""
import json, os, pathlib, subprocess, sys, tempfile, threading, time
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="lxovt-")).resolve(); (ROOT / "h").mkdir(); (ROOT / "home").mkdir()
REPO = pathlib.Path(__file__).resolve().parents[1]
os.environ.update(LOOM_HOME=str(ROOT / "h"), HOME=str(ROOT / "home")); sys.path.insert(0, str(REPO))
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, (f"[{str(extra)[:300]}]" if (extra and not cond) else ""), flush=True)
    if not cond: fails.append(name)

# a legacy chats.json shaped like a real one: every field kind, a None, a False, attributes that are not columns, odd types
LEGACY = {
    "c1": {"name": "writer", "mode": "terminal", "agent": "claude", "opened_at": 1794463961.011969, "archived": False, "starred": True, "tags": ["a", "b"], "reports_to": "boss",
           "last_report": {"at": 1.5, "auto": False, "status": None, "text": "done"}, "prs_pinned": ["o/r#1"], "prs_scouted": ["o/r#2"], "prs_hidden": [], "future_attr": {"x": [1, 2]}},
    "c2": {"name": None, "pr": None, "archived": True, "archived_at": 1793600623.115296, "turn_at": 1798615500.365149, "model": "opus", "effort": "xhigh", "agent_session_id": "s-1"},
    "boss": {"name": "boss", "lead": True, "hidden": False, "muted": True, "deleted": False, "description": "line one\nline two — ünïcode", "spawned_by": "c1", "pr": 2140},
    "c3": {},
}
(ROOT / "h" / "chats.json").write_text(json.dumps(LEGACY))
from loom.core import db, overlay, sessions
def norm(d): return {k: v for k, v in d.items() if v is not None}

# ---- 1. the one-time import --------------------------------------------------------------------------------------------------------------------------------------
got = overlay.overlay_all()
check("every legacy chat comes through identical (None means absent, False/[]/{} are kept, unknown attributes survive)", all(got.get(c) == norm(d) for c, d in LEGACY.items()) and set(got) == set(LEGACY),
      {c: (norm(d), got.get(c)) for c, d in LEGACY.items() if got.get(c) != norm(d)})
check("the old file is left exactly as it was (a still-running older loom must not find it gone)", json.loads((ROOT / "h" / "chats.json").read_text()) == LEGACY and not (ROOT / "h" / "chats.json.migrated").exists())
check("False stays False (not dropped), an empty list stays a list", got["c1"]["archived"] is False and got["c1"]["prs_hidden"] == [] and got["boss"]["hidden"] is False)
check("floats survive exactly", got["c2"]["archived_at"] == 1793600623.115296 and got["c1"]["opened_at"] == 1794463961.011969)
check("unicode + newlines survive", got["boss"]["description"] == "line one\nline two — ünïcode")
before = overlay.overlay_all()
overlay.reset_for_tests(); (ROOT / "h" / "chats.json").write_text(json.dumps({"stray": {"name": "must not appear"}}))
check("the import runs once: edits to chats.json afterwards (an old loom still writing it) are ignored", "stray" not in overlay.overlay_all() and overlay.overlay_all() == before)
(ROOT / "h" / "chats.json").unlink()

# ---- 2. the dict semantics callers rely on --------------------------------------------------------------------------------------------------------------------
check("get_overlay of an unknown chat is {}", sessions.get_overlay("nope") == {})
r = sessions.set_overlay("c9", {"name": "x", "starred": True, "note_attr": 3})
check("set_overlay creates a chat and returns the merged overlay", r == {"name": "x", "starred": True, "note_attr": 3} and sessions.get_overlay("c9") == r)
sessions.set_overlay("c9", {"name": "y"})
check("a patch MERGES: other keys are kept", sessions.get_overlay("c9") == {"name": "y", "starred": True, "note_attr": 3})
sessions.set_overlay("c9", {"starred": False})
check("an explicit False is kept (not the same as never set)", sessions.get_overlay("c9")["starred"] is False)
sessions.set_overlay("c9", {"name": None, "note_attr": None})
check("None clears a key — it reads back as absent", sessions.get_overlay("c9") == {"starred": False})
g = sessions.get_overlay("c1"); g["name"] = "mutated"
check("get_overlay returns a copy: mutating it changes nothing stored", sessions.get_overlay("c1")["name"] == "writer")
check("sessions.overlay_all / get_overlay / set_overlay are the same functions callers always used", sessions.overlay_all is overlay.overlay_all and sessions.set_overlay is overlay.set_overlay)
sessions.set_overlay("c1", {"tags": ["x"], "last_report": {"at": 2.0, "text": "new"}, "prs_scouted": ["o/r#9"]})
c1 = sessions.get_overlay("c1")
check("list/dict columns and extra attributes update and round-trip", c1["tags"] == ["x"] and c1["last_report"]["text"] == "new" and c1["prs_scouted"] == ["o/r#9"] and c1["future_attr"] == {"x": [1, 2]})
sessions.trash_chat("c3"); check("trash_chat / restore_chat flags still work", sessions.get_overlay("c3")["deleted"] is True)
sessions.restore_chat("c3"); check("…restore clears it", sessions.get_overlay("c3")["deleted"] is False)

# ---- 3. important attributes are real columns, indexed -----------------------------------------------------------------------------------------------------------
with db.connect() as con:
    cols = {r["name"] for r in con.execute("pragma table_info(chat_overlay)")}
    plan = con.execute("explain query plan select chat_id from chat_overlay where reports_to = 'boss'").fetchone()[3]
    workers = [r["chat_id"] for r in con.execute("select chat_id from chat_overlay where reports_to = 'boss'")]
    arch = con.execute("select count(*) c from chat_overlay where archived = 1").fetchone()["c"]
check("name, starred, muted, hidden, archived, reports_to, lead, tags, description, pr … are columns", {"name", "starred", "muted", "hidden", "archived", "reports_to", "lead", "tags", "description", "pr", "agent", "model", "effort", "spawned_by"} <= cols, cols)
check("'who reports to X' is an index lookup, not a scan", "chat_overlay_reports_to" in plan, plan)
check("SQL sees the same data as the dict (workers of boss; archived count)", workers == ["c1"] and arch == 1, (workers, arch))

# ---- 4. atomic writes: concurrent writers never lose each other's changes ------------------------------------------------------------------------------
N = 12
def hammer(i):
    for j in range(25):
        sessions.set_overlay("shared", {f"k{i}": j})            # different keys of ONE chat from many threads
        sessions.set_overlay(f"own{i}", {"n": j, "name": f"t{i}"})  # and a chat of its own
ts = [threading.Thread(target=hammer, args=(i,)) for i in range(N)]
[t.start() for t in ts]; [t.join() for t in ts]
sh = sessions.get_overlay("shared")
check(f"{N} threads x 25 writes to different keys of one chat: every key survived with its last value", all(sh.get(f"k{i}") == 24 for i in range(N)), sh)
check("…and every thread's own chat is complete", all(sessions.get_overlay(f"own{i}") == {"n": 24, "name": f"t{i}"} for i in range(N)))
overlay.reset_for_tests(); overlay._imported = True
check("…also after a cold reload from the database", all(overlay.overlay_all()["shared"].get(f"k{i}") == 24 for i in range(N)))

# ---- 5. another process's write is noticed -------------------------------------------------------------------------------------------------------------------------
sessions.get_overlay("c1")
code = "import os,sys; sys.path.insert(0, %r); from loom.core import overlay; overlay.set_overlay('c1', {'name': 'from another process'})" % str(REPO)
subprocess.run([sys.executable, "-c", code], check=True, env=os.environ, capture_output=True)
time.sleep(overlay.CHECK_EVERY_S + 0.2)
check("a write by ANOTHER process shows up here within a second or so", sessions.get_overlay("c1")["name"] == "from another process", sessions.get_overlay("c1"))
sessions.set_overlay("c1", {"name": "back"})
check("…and our own write shows up immediately", sessions.get_overlay("c1")["name"] == "back")

# ---- 6. the way back ---------------------------------------------------------------------------------------------------------------------------------------------------------
out = ROOT / "export.json"; n = overlay.export_json(out); ex = json.loads(out.read_text())
check("export_json writes a pre-D51 style chats.json of every chat", n == len(overlay.overlay_all()) and ex["boss"] == overlay.overlay_all()["boss"] and ex["c1"]["name"] == "back")

import shutil; shutil.rmtree(ROOT, ignore_errors=True)
print("\nALL PASS" if not fails else f"\nFAILED: {fails}")
sys.exit(1 if fails else 0)
