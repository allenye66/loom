"""D53: the task registry in SQLite — same Task semantics as registry.json, atomic row writes, a port offset chosen INSIDE the insert, one-time non-destructive import, a way back.

Run:  uv run python tests/test_registry.py        (PASS/FAIL per check, exit 1 on failure)
Isolated: its own HOME and LOOM_HOME in a temp dir (and a scratch git repo); never touches ~/.claude or ~/.loom.
"""
import json, os, pathlib, subprocess, sys, tempfile, threading, time
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="lxrgt-")).resolve(); (ROOT / "h").mkdir(); (ROOT / "home").mkdir()
REPO = pathlib.Path(__file__).resolve().parents[1]
os.environ.update(LOOM_HOME=str(ROOT / "h"), HOME=str(ROOT / "home")); sys.path.insert(0, str(REPO))
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, (f"[{str(extra)[:300]}]" if (extra and not cond) else ""), flush=True)
    if not cond: fails.append(name)

# a legacy registry.json shaped like the real one: no ports / ports, services, a note, a missing chat, unicode, every state, plus one malformed entry
def entry(tid, **kw):
    d = dict(id=tid, repo="demo", repo_root="/r/demo", branch=tid, base_branch="main", worktree_path=f"/w/demo/{tid}", state="stopped", ports=None, services=[], created_at="2026-08-12T05:11:04.987139+00:00",
             updated_at="2026-12-24T23:28:51.148177+00:00", pr=None, note=None, chat_id=f"chat-{tid}")
    d.update(kw); return d
LEGACY = {
    "a": entry("a", state="running", ports={"offset": 2, "backend": 8002, "frontend": 3002}, services=[{"name": "frontend", "pid": 12151, "port": 3002, "healthy": False, "health_url": "http://127.0.0.1:3002/x"}]),
    "b": entry("b", state="ready", note="déjà vu — ünïcode\nline two", chat_id=None),
    "c": entry("c", state="error", ports={"offset": 9, "backend": 8009, "frontend": 3009}, note="worktree failed"),
    "d": entry("d", pr=2140, ports=None),
    "bad": {"id": "bad", "oops": True},
}
(ROOT / "h" / "registry.json").write_text(json.dumps(LEGACY))
from loom.core import db, manager, ports as ports_mod, registry, sessions
from loom.core.config import RepoConfig, ServiceConfig
from loom.models import Ports, Task, TaskState
def dump(t): return t.model_dump(mode="json")
def one(q, *a):
    with db.connect() as con: return con.execute(q, a).fetchone()

# ---- 1. the one-time import -------------------------------------------------------------------------------------------------------------------------------------------
got = {t.id: t for t in registry.list_tasks()}
check("every valid legacy task comes through identical (ports, services, notes, unicode, pr, chat_id None)", set(got) == {"a", "b", "c", "d"} and all(dump(got[k]) == dump(Task(**LEGACY[k])) for k in got), {k: dump(got[k]) for k in got if dump(got[k]) != dump(Task(**LEGACY[k]))})
check("a malformed legacy entry is skipped (and counted) — it doesn't brick the import", "bad" not in got and one("select value from tasks_meta where key='imported'")["value"].endswith(":4:1"))
check("the old file is left exactly as it was", json.loads((ROOT / "h" / "registry.json").read_text()) == LEGACY)
before = [dump(t) for t in registry.list_tasks()]
registry.reset_for_tests(); (ROOT / "h" / "registry.json").write_text(json.dumps({"stray": entry("stray")}))
check("the import runs once: edits to registry.json afterwards (an old loom still writing it) are ignored", registry.get_task("stray") is None and [dump(t) for t in registry.list_tasks()] == before)
(ROOT / "h" / "registry.json").write_text(json.dumps(LEGACY))

# ---- 2. the Task semantics callers rely on ----------------------------------------------------------------------------------------------------------------------------------
check("get_task of an unknown id is None", registry.get_task("nope") is None)
t = registry.get_task("a"); t.note = "mutated locally"
check("get_task returns an independent copy: mutating it changes nothing stored", registry.get_task("a").note is None)
check("ports and services come back as models", isinstance(registry.get_task("a").ports, Ports) and registry.get_task("a").services[0].name == "frontend" and registry.get_task("a").state == TaskState.running)
n = Task(**entry("n1", state="created")); out = registry.upsert(n)
check("upsert inserts, stamps updated_at, returns the task", registry.get_task("n1") is not None and out.updated_at > "2026-12-30" and registry.get_task("n1").updated_at == out.updated_at, out.updated_at)
n.note = "changed"; registry.upsert(n)
check("upsert on an existing id replaces it", registry.get_task("n1").note == "changed" and len([t for t in registry.list_tasks() if t.id == "n1"]) == 1)
r = registry.update("n1", lambda t: setattr(t, "note", "via update"))
check("update applies fn and returns the task as it is afterwards", r.note == "via update" and registry.get_task("n1").note == "via update")
ver = lambda: one("select value from tasks_meta where key='version'")["value"]
v0 = ver(); r = registry.update("n1", lambda t: False)
check("fn returning False changes nothing — and doesn't bump the change counter (no pointless reloads elsewhere)", r.note == "via update" and ver() == v0)
check("update of a missing task is None (and writes nothing)", registry.update("ghost", lambda t: None) is None and ver() == v0)
cnt = registry.update_many(["a", "b", "ghost"], lambda t: False if t.id == "b" else setattr(t, "note", "many"))
check("update_many changes the ones fn accepts, skips False and missing, in one go", cnt == 1 and registry.get_task("a").note == "many" and registry.get_task("b").note != "many")
registry.delete("n1"); registry.delete("n1")
check("delete removes it (twice is fine)", registry.get_task("n1") is None and "n1" not in [t.id for t in registry.list_tasks()])
check("taken_offsets excludes error-state tasks and tasks without ports", registry.taken_offsets() == {2}, registry.taken_offsets())

# ---- 3. important attributes are real, indexed columns -------------------------------------------------------------------------------------------------------------------
with db.connect() as con:
    cols = {r["name"] for r in con.execute("pragma table_info(tasks)")}
    p1 = con.execute("explain query plan select id from tasks where chat_id = 'x'").fetchone()[3]
    p2 = con.execute("explain query plan select id from tasks where port_offset = 3").fetchone()[3]
    holder = [r["id"] for r in con.execute("select id from tasks where port_offset = 2")]
check("state, chat_id, pr, note, the port offset … are columns", {"state", "chat_id", "pr", "note", "port_offset", "port_backend", "port_frontend", "services", "worktree_path"} <= cols, cols)
check("'which task is linked to this chat' and 'who holds offset N' are index lookups", "tasks_chat" in p1 and "tasks_offset" in p2, (p1, p2))
check("SQL sees the same data (offset 2 is held by task a)", holder == ["a"], holder)

# ---- 4. atomic writes ---------------------------------------------------------------------------------------------------------------------------------------------------------
for i in range(12): registry.upsert(Task(**entry(f"t{i}", chat_id=None)))
N, M = 12, 25
def hammer(i):
    for j in range(M):
        registry.update("shared-note", lambda t: setattr(t, "note", (t.note or "") + "x"))   # many writers, ONE task, read-modify-write of the same field
        registry.update(f"t{i}", lambda t: setattr(t, "note", f"n{j}"))                      # and a task of its own
registry.upsert(Task(**entry("shared-note", chat_id=None)))
ts = [threading.Thread(target=hammer, args=(i,)) for i in range(N)]; [x.start() for x in ts]; [x.join() for x in ts]
check(f"{N} threads x {M} read-modify-writes of the SAME task: none lost", registry.get_task("shared-note").note == "x" * (N * M), len(registry.get_task("shared-note").note or ""))
check("…and every thread's own task ended on its last value", all(registry.get_task(f"t{i}").note == f"n{M-1}" for i in range(N)))
registry.reset_for_tests(); registry._imported = True
check("…also after a cold reload from the database", len(registry.get_task("shared-note").note) == N * M and registry.get_task("t3").note == f"n{M-1}")

# ---- 5. a port offset is chosen INSIDE the insert (the allocation race) --------------------------------------------------------------------------------------------------------
def slow_alloc(slug):
    def alloc(taken):
        time.sleep(0.01)                                                                   # widen the window: everybody has read `taken` before anybody writes
        return ports_mod.allocate(slug, 8000, 3000, taken)
    return alloc
K = 24; barrier = threading.Barrier(K); res = {}
def create(i, atomic):
    barrier.wait()
    t = Task(**entry(f"race{i}", chat_id=None, state="created"))
    if atomic: registry.insert(t, allocate=slow_alloc("same-slug"))                        # the SAME slug everywhere: each thread's first choice is the same offset
    else:
        taken = registry.taken_offsets(); t.ports = slow_alloc("same-slug")(taken); registry.upsert(t)   # the OLD pattern: read what is taken, pick, write
    res[i] = registry.get_task(f"race{i}").ports.offset
ts = [threading.Thread(target=create, args=(i, False)) for i in range(K)]; [x.start() for x in ts]; [x.join() for x in ts]
check(f"(control) the old read-then-write pattern DOES hand the same offset to several of {K} concurrent creates — the test would catch it", len(set(res.values())) < K, len(set(res.values())))
for i in range(K): registry.delete(f"race{i}")
res.clear(); barrier = threading.Barrier(K)
ts = [threading.Thread(target=create, args=(i, True)) for i in range(K)]; [x.start() for x in ts]; [x.join() for x in ts]
check(f"{K} concurrent insert(allocate=…) calls: every task got its OWN offset", len(res) == K and len(set(res.values())) == K, sorted(res.values()))
def full(taken): raise RuntimeError("No free port offset")
try: registry.insert(Task(**entry("nofit", chat_id=None)), allocate=full); raised = False
except RuntimeError: raised = True
check("when allocation fails nothing is inserted", raised and registry.get_task("nofit") is None)
registry.upsert(Task(**entry("late", chat_id=None)))
a1 = registry.allocate_ports("late", lambda taken: Ports(offset=7, backend=8007, frontend=3007))
a2 = registry.allocate_ports("late", lambda taken: Ports(offset=8, backend=8008, frontend=3008))
check("allocate_ports gives a task without ports one, atomically — and leaves one that has ports alone", a1.ports.offset == 7 and a2.ports.offset == 7 and registry.allocate_ports("ghost", lambda t: None) is None)

# ---- 6. another process's writes ---------------------------------------------------------------------------------------------------------------------------------------------
registry.list_tasks()
code = ("import sys; sys.path.insert(0, %r); from loom.core import registry; from loom.models import Task; import json; registry.upsert(Task(**json.loads(sys.argv[1])))" % str(REPO))
subprocess.run([sys.executable, "-c", code, json.dumps(entry("from-cli", chat_id=None))], check=True, env=os.environ, capture_output=True)
check("a task created by ANOTHER process (the `loom` CLI) is found by get_task at once", registry.get_task("from-cli") is not None)
time.sleep(registry.CHECK_EVERY_S + 0.2)
check("…and shows up in list_tasks within a second or so", "from-cli" in [t.id for t in registry.list_tasks()])
check("list_tasks(fresh=True) never waits", "from-cli" in [t.id for t in registry.list_tasks(fresh=True)])

# ---- 7. the manager flows that now go through update / insert / allocate_ports ----------------------------------------------------------------------------------------
scratch = ROOT / "repo"; scratch.mkdir()
for c in (["git", "init", "-q", "-b", "main"], ["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"]): subprocess.run(c, cwd=scratch, check=True)
cfg = RepoConfig(name="scratch", root=str(scratch), base_branch="main", worktree_base=str(ROOT / "wt"), ports={"backend": 8000, "frontend": 3000},
                 services=[ServiceConfig(name="backend", command="sleep 60"), ServiceConfig(name="frontend", command="sleep 60")])
t1 = manager.create_task(cfg, "feat-one", block_setup=False); t2 = manager.create_task(cfg, "feat-two", block_setup=False)
check("create_task: registered, ready, linked to a fresh chat, with distinct port offsets", t1.state == TaskState.ready and t1.chat_id and t1.ports and t2.ports and t1.ports.offset != t2.ports.offset and pathlib.Path(t1.worktree_path).is_dir(), (t1.state, t1.ports, t2.ports))
check("…and the stored rows agree", registry.get_task("feat-one").ports.offset == t1.ports.offset and registry.get_task("feat-two").chat_id == t2.chat_id)
off1 = t1.ports.offset
rel = manager.release_ports("feat-one")
check("release_ports frees the offset of a stopped task", rel.ports is None and registry.get_task("feat-one").ports is None and off1 not in registry.taken_offsets())
check("…and is a no-op when it has none", manager.release_ports("feat-one").ports is None)
re_ = manager.reallocate_ports(cfg, "feat-one")
check("reallocate_ports gives it an offset back (not one another task holds)", re_.ports is not None and re_.ports.offset != t2.ports.offset)
started = manager.start_task(cfg, "feat-two")
pids = [s.pid for s in started.services]
check("start_task: running, both services recorded with pids and the task's ports", started.state == TaskState.running and len(pids) == 2 and all(pids) and {s.name for s in started.services} == {"backend", "frontend"}, started)
check("release_ports refuses while the stack is up", manager.release_ports("feat-two").ports is not None)
manager.stop_services("feat-two", {"backend"})
check("stop_services removes just the named one", [s.name for s in registry.get_task("feat-two").services] == ["frontend"] and registry.get_task("feat-two").state == TaskState.running)
manager.stop_task("feat-two")
st = registry.get_task("feat-two")
check("stop_task: stopped, no services", st.state == TaskState.stopped and st.services == [])
time.sleep(0.5)
def alive(pid):
    try: os.kill(pid, 0); return True
    except OSError: return False
check("…and the processes it started are gone", not any(alive(p) for p in pids), [p for p in pids if alive(p)])
sessions.set_overlay(t2.chat_id, {"archived": True})
check("reclaim_archived_ports frees the offset of an archived chat's idle task — and only that", manager.reclaim_archived_ports() == ["feat-two"] and registry.get_task("feat-two").ports is None and registry.get_task("feat-one").ports is not None)
try: manager.start_task(cfg, "feat-two"); blocked = False
except manager.ArchivedChat: blocked = True
check("start_task still refuses an archived chat's task", blocked)
manager.remove_task("feat-one", force=True); manager.remove_task("feat-two", force=True)
check("remove_task deletes the rows", registry.get_task("feat-one") is None and registry.get_task("feat-two") is None)

# ---- 8. the way back ---------------------------------------------------------------------------------------------------------------------------------------------------------------
out = ROOT / "export.json"; n = registry.export_json(out); ex = json.loads(out.read_text())
check("export_json writes a registry.json-format file of every task", n == len(registry.list_tasks(fresh=True)) and ex["a"] == dump(registry.get_task("a")) and ex["c"]["ports"]["offset"] == 9)
for p in pids: 
    try: os.kill(p, 9)
    except OSError: pass
import shutil; shutil.rmtree(ROOT, ignore_errors=True)
print("\nALL PASS" if not fails else f"\nFAILED: {fails}")
sys.exit(1 if fails else 0)
