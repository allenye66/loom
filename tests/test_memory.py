"""D49: memory management — scopes, inventory flags, review marks, safe edit / archive / delete / restore.

Run:  uv run python tests/test_memory.py        (prints PASS/FAIL per check, exits 1 on any failure)
Isolated: its own HOME and LOOM_HOME in a temp dir, and a real throwaway git repo — it never touches your ~/.claude or ~/.loom.
"""
import json, os, pathlib, shutil, subprocess, sys, tempfile, time
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="lxmem-")).resolve(); HOME = ROOT / "home"; (ROOT / "h").mkdir(); (HOME / ".claude" / "rules").mkdir(parents=True)
os.environ.update(LOOM_HOME=str(ROOT / "h"), HOME=str(HOME)); sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from fastapi import HTTPException
from loom.core import memory, registry, repos, sessions
from loom.models import Task, TaskState
from loom.server import memory_api as api
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, (f"[{str(extra)[:300]}]" if (extra and not cond) else ""), flush=True)
    if not cond: fails.append(name)
sh = lambda *a, **k: subprocess.run(a, check=True, capture_output=True, text=True, **k)

# --- a repo with tracked files, registered as a loom project --------------------------------------------------------------------------------------------------
REPO = ROOT / "shop"; (REPO / "backend" / "api").mkdir(parents=True); (REPO / ".claude" / "rules").mkdir(parents=True)
(REPO / "backend" / "api" / "views.py").write_text("x"); (REPO / "README.md").write_text("x"); (REPO / "CLAUDE.md").write_text("# project rules\n" * 20); (REPO / ".claude" / "rules" / "style.md").write_text("be nice")
sh("git", "init", "-q", "-b", "main", str(REPO)); sh("git", "-C", str(REPO), "add", "."); sh("git", "-C", str(REPO), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i")
(HOME / ".claude" / "CLAUDE.md").write_text("global rule\n" * 10); (HOME / ".claude" / "rules" / "g.md").write_text("g")
repos.register(str(REPO))
MD = sessions.claude_project_dir(str(REPO)) / "memory"; MD.mkdir(parents=True)
def mem(name, body, type_="project", desc="d", age_days=0):
    p = MD / name; p.write_text(f"---\nname: {name[:-3]}\ndescription: {desc}\nmetadata:\n  node_type: memory\n  type: {type_}\n---\n\n{body}\n")
    if age_days: t = time.time() - age_days * 86400; os.utime(p, (t, t))
    return p
mem("good.md", "uses `backend/api/views.py` and `README.md`", "feedback", "a good one")
mem("rotten.md", "cites `backend/old/a.py`, `backend/old/b.py`, `backend/old/c.py`, `backend/api/views.py`", "project")
mem("ancient.md", "nothing special", "project", age_days=200)
mem("huge.md", "x" * 30000, "reference")
(MD / "MEMORY.md").write_text("- [Good](good.md) — a good one\n- [Ghost](ghost.md) — file is gone\n")
K = lambda n: str(MD / n)

# ---- 1. scopes ---------------------------------------------------------------------------------------------------------------------------------------
wt = ROOT / "wt" / "shop-feature"; wt.mkdir(parents=True)
registry.upsert(Task(id="shop-feature", repo="shop", repo_root=str(REPO), branch="feature", base_branch="main", worktree_path=str(wt), state=TaskState.ready, created_at=registry.now_iso(), updated_at=registry.now_iso()))
WMD = sessions.claude_project_dir(str(wt)) / "memory"; WMD.mkdir(parents=True); (WMD / "stranded.md").write_text("---\nname: stranded\n---\nwritten from a worktree")
OMD = memory._projects_root() / "-Users-someone-else" / "memory"; OMD.mkdir(parents=True); (OMD / "other.md").write_text("---\nname: other\n---\nx")
sc = {s["id"]: s for s in memory.scopes()}
check("scopes: global, the registered project, a worktree-stranded dir, and an unowned dir", "global" in sc and "project:shop" in sc and sc["project:shop"]["memory_dir"] == str(MD) and any(s["kind"] == "stray" and "worktree shop-feature" in s["name"] for s in sc.values()) and "dir:-Users-someone-else" in sc, list(sc))
check("…a worktree's stray names the worktree and explains why it matters", "never see" in next(s for s in sc.values() if "worktree" in s["name"])["note"])

# ---- 2. inventory flags -----------------------------------------------------------------------------------------------------------------------------------
inv = memory.inventory("project:shop"); f = {x["file"]: x for x in inv["files"]}
check("files listed with type / size / tokens / sha, MEMORY.md excluded", set(f) == {"good.md", "rotten.md", "ancient.md", "huge.md"} and f["good.md"]["type"] == "feedback" and f["good.md"]["sha"] and f["good.md"]["tokens"] > 0)
check("indexed vs ORPHAN: only the file MEMORY.md points at is indexed", f["good.md"]["indexed"] and all("orphan" in f[n]["flags"] for n in ("rotten.md", "ancient.md", "huge.md")) and "orphan" not in f["good.md"]["flags"])
check("a dangling index line (points at a missing file) is reported", [d["file"] for d in inv["index"]["dangling"]] == ["ghost.md"], inv["index"])
check("old: untouched > 90 days", "old" in f["ancient.md"]["flags"] and "old" not in f["good.md"]["flags"])
check("big: a document-sized memory", "big" in f["huge.md"]["flags"] and f["huge.md"]["tokens"] > 5000)
check("dead-refs: 3 of 4 cited repo paths no longer exist → flagged; the file whose paths all exist is not", "dead-refs" in f["rotten.md"]["flags"] and f["rotten.md"]["dead_refs"] == 3 and f["rotten.md"]["cited"] == 4 and "dead-refs" not in f["good.md"]["flags"], f["rotten.md"])
check("paths resolve by suffix against git (`backend/api/views.py` is tracked → alive); a bare `README.md` is not counted as a cited path (ambiguous)", f["good.md"]["cited"] == 1 and f["good.md"]["dead_refs"] == 0, f["good.md"])
check("needs_review = flagged and not kept; the clean file needs none", f["rotten.md"]["needs_review"] and not f["good.md"]["needs_review"] and inv["counts"]["needs_review"] == 3, inv["counts"])
check("counts: files 4, indexed 1, orphan 3, dangling 1", (inv["counts"]["files"], inv["counts"]["indexed"], inv["counts"]["orphan"], inv["counts"]["dangling"]) == (4, 1, 3, 1), inv["counts"])
check("instructions: the project's CLAUDE.md and rules are listed read-only; always-on cost counts index + instructions + the global ones",
      {i["name"] for i in inv["instructions"]} == {"CLAUDE.md", ".claude/rules/style.md"} and not any(i["editable"] for i in inv["instructions"]) and inv["always_on"]["global_bytes"] > 0 and inv["always_on"]["tokens"] > 0, inv["always_on"])
g = memory.inventory("global")
check("global scope: ~/.claude/CLAUDE.md and rules, no memory files", {i["name"] for i in g["instructions"]} == {"~/.claude/CLAUDE.md", "~/.claude/rules/g.md"} and g["files"] == [])

# ---- 3. new / kept / changed -------------------------------------------------------------------------------------------------------------------------------
time.sleep(0.05); mem("fresh.md", "written after loom first looked")
f = {x["file"]: x for x in memory.inventory("project:shop")["files"]}
check("a memory written AFTER loom first looked is flagged 'new' (the review queue for agent-written memory)", "new" in f["fresh.md"]["flags"] and "new" not in f["good.md"]["flags"], f["fresh.md"]["flags"])
memory.keep(K("fresh.md")); memory.keep(K("rotten.md"))
f = {x["file"]: x for x in memory.inventory("project:shop")["files"]}
check("keep clears the flags' need for review (file stays flagged but needs_review=False, kept=True)", f["rotten.md"]["kept"] and not f["rotten.md"]["needs_review"] and f["fresh.md"]["kept"] and "new" not in f["fresh.md"]["flags"], f["rotten.md"])
check("kept marks live in loom's SQLite (memory_kept); the memory file's bytes are untouched by keep", K("rotten.md") in memory._kept_all() and memory.sha_of((MD / "rotten.md").read_bytes()) == f["rotten.md"]["sha"])
time.sleep(0.05); (MD / "rotten.md").write_text((MD / "rotten.md").read_text() + "\nan agent added a line\n")
f = {x["file"]: x for x in memory.inventory("project:shop")["files"]}
check("a kept memory that an agent EDITS afterwards is flagged 'changed' and needs review again (the keep was bound to the old content)", "changed" in f["rotten.md"]["flags"] and f["rotten.md"]["needs_review"] and not f["rotten.md"]["kept"], f["rotten.md"])
memory.keep(K("rotten.md"), False); check("unkeep removes the mark", not memory._kept_all().get(K("rotten.md")))

# ---- 4. read / write rules --------------------------------------------------------------------------------------------------------------------------------
r = memory.read_file(K("good.md"))
check("read a memory file: content + sha + editable + parsed frontmatter", r["editable"] and r["kind"] == "memory" and "a good one" in r["content"] and r["frontmatter"]["type"] == "feedback" and r["sha"])
ri = memory.read_file(str(MD / "MEMORY.md")); check("the index is readable and editable (kind 'index')", ri["kind"] == "index" and ri["editable"])
rc = memory.read_file(str(REPO / "CLAUDE.md")); check("a project's CLAUDE.md is readable but NOT editable here", rc["kind"] == "instructions" and not rc["editable"])
for bad, why in ((str(ROOT / "h" / "chats.json"), "a loom state file"), ("/etc/hosts", "an arbitrary file"), (str(HOME / ".claude" / "settings.json"), "claude's settings"), (str(MD / ".." / ".." / "x.md"), "a path walking out")):
    try: memory.read_file(bad); ok = False
    except memory.MemoryProblem: ok = True
    check(f"read refuses {why}", ok)
new = r["content"].replace("a good one", "an edited one")
w = memory.write_file(K("good.md"), new, r["sha"]); check("write with the sha you saw succeeds and returns the new sha", w["sha"] == memory.read_file(K("good.md"))["sha"] and "an edited one" in (MD / "good.md").read_text())
try: memory.write_file(K("good.md"), "clobber", r["sha"]); ok = False
except memory.Conflict as e: ok = "changed since you opened" in str(e)
check("write with a STALE sha is refused (an agent changed it meanwhile) and nothing is overwritten", ok and "clobber" not in (MD / "good.md").read_text())
try: memory.write_file(str(REPO / "CLAUDE.md"), "x", rc["sha"]); ok = False
except memory.MemoryProblem as e: ok = "editor" in str(e)
check("editing a CLAUDE.md is refused with a pointer to your editor", ok)
link = MD / "evil.md"; os.symlink("/etc/hosts", link)
try: memory.read_file(str(link)); ok = False
except memory.MemoryProblem: ok = True
check("a symlink out of the memory dir is refused (resolved before checking)", ok); link.unlink()

# ---- 5. archive / delete / restore -------------------------------------------------------------------------------------------------------------------------
before_idx = (MD / "MEMORY.md").read_text()
a = memory.archive(K("good.md"))
check("archive moves the file out of the memory dir, drops its index line, and returns a trash id", not (MD / "good.md").exists() and "good.md" not in (MD / "MEMORY.md").read_text() and a["removed_index_lines"] == 1 and (memory.TRASH_DIR / a["trash_id"] / "good.md").exists())
check("…the other index line is untouched", "ghost.md" in (MD / "MEMORY.md").read_text())
rs = memory.restore(a["trash_id"])
check("restore puts the file AND its index line back", (MD / "good.md").exists() and "[Good](good.md)" in (MD / "MEMORY.md").read_text() and not (memory.TRASH_DIR / a["trash_id"]).exists(), (MD / "MEMORY.md").read_text())
d = memory.delete(K("ancient.md"))
check("delete of an orphan (no index line) moves it to the trash, not rm", not (MD / "ancient.md").exists() and (memory.TRASH_DIR / d["trash_id"] / "ancient.md").exists() and d["removed_index_lines"] == 0)
(MD / "ancient.md").write_text("a NEW file with the same name")
try: memory.restore(d["trash_id"]); ok = False
except memory.MemoryProblem as e: ok = "exists again" in str(e)
check("restore refuses to overwrite a file that now exists under that name", ok and (MD / "ancient.md").read_text().startswith("a NEW"))
(MD / "ancient.md").unlink(); memory.restore(d["trash_id"]); check("…and works once the name is free", "nothing special" in (MD / "ancient.md").read_text())
try: memory.delete(str(MD / "MEMORY.md")); ok = False
except memory.MemoryProblem: ok = True
check("the index itself can't be deleted or archived", ok and (MD / "MEMORY.md").exists())
try: memory.delete(str(REPO / "CLAUDE.md")); ok = False
except memory.MemoryProblem: ok = True
check("a CLAUDE.md can't be deleted from here", ok and (REPO / "CLAUDE.md").exists())
try: memory.restore("../../etc"); ok = False
except memory.MemoryProblem: ok = True
check("restore ids can't walk out of the trash dir", ok)
tid_probe = memory.delete(K("orph2.md"))["trash_id"] if mem("orph2.md", "probe") else None
check("trash listing shows what can still be restored (name, kind, whether it had an index line)", any(t["id"] == tid_probe and t["name"] == "orph2.md" and t["kind"] == "delete" for t in memory.trash_list()), memory.trash_list()[:2])
check("a kept mark is dropped when the file is archived/deleted", K("fresh.md") in memory._kept_all() and (memory.archive(K("fresh.md")) and K("fresh.md") not in memory._kept_all()))

# ---- 6. add an orphan to the index (a deliberate, single-file act) ------------------------------------------------------------------------------------------
mem("orph.md", "a thing worth always loading", "reference", "the one-line hook for the index")
i = memory.add_to_index(K("orph.md"))
check("add_to_index appends a line built from the file's frontmatter (title + description)", i["added"] and "- [orph](orph.md) — the one-line hook for the index" in (MD / "MEMORY.md").read_text(), (MD / "MEMORY.md").read_text())
check("…idempotent: a second call adds nothing", memory.add_to_index(K("orph.md"))["added"] is False and (MD / "MEMORY.md").read_text().count("orph.md") == 1)
check("…and the file is no longer an orphan", "orphan" not in {x["file"]: x for x in memory.inventory("project:shop")["files"]}["orph.md"]["flags"])

# ---- 7. HTTP layer ----------------------------------------------------------------------------------------------------------------------------------------------
ov = api.memory_overview()["scopes"]
check("overview lists every scope with counts and always-on tokens", {s["id"] for s in ov} >= {"global", "project:shop"} and all("counts" in s and "always_on" in s for s in ov))
try: api.memory_scope("project:nope"); code = None
except HTTPException as e: code = e.status_code
check("unknown scope → 404", code == 404, code)
res = api.memory_action(api.ActionIn(action="keep", paths=[K("orph.md"), "/etc/hosts"]))["results"]
check("bulk action reports per path: ok for a real file, a clear error for a refused one", res[0]["ok"] is True and res[1]["ok"] is False and "not a memory" in res[1]["error"], res)
cur = memory.read_file(K("orph.md"))
try: api.memory_write(api.FileWrite(path=K("orph.md"), content="x", expect_sha="stale")); code = None
except HTTPException as e: code = e.status_code
check("PUT with a stale sha → 409", code == 409, code)
tid = api.memory_action(api.ActionIn(action="delete", paths=[K("orph.md")]))["results"][0]["trash_id"]
check("restore via the action endpoint", api.memory_action(api.ActionIn(action="restore", trash_id=tid))["results"][0]["ok"] and (MD / "orph.md").exists())

# ---- 8. the first version kept marks in memory_review.json: they are imported into SQLite once (D50) -------------------------------------------------------------
legacy_path = str(MD / "good.md")
memory.LEGACY_REVIEW_PATH.write_text(json.dumps({"kept": {legacy_path: {"sha": memory.sha_of((MD / "good.md").read_bytes()), "at": 1.0}}, "first_seen": {"-legacy-key": 5.0}}))
memory._legacy_done = False
check("legacy memory_review.json marks are imported into SQLite (kept + first_seen) and the file is set aside", legacy_path in memory._kept_all() and not memory.LEGACY_REVIEW_PATH.exists() and memory.LEGACY_REVIEW_PATH.with_suffix(".json.migrated").exists() and memory._first_seen("-legacy-key", 99.0) == 5.0)
shutil.rmtree(ROOT, ignore_errors=True)
print("\nFAILED:" if fails else "\nALL PASS", fails or ""); sys.exit(1 if fails else 0)
