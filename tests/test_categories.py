"""D54: categories (+ which chat is filed where) and the project list in SQLite — the same get_state()/list_repos() shapes the old JSON files had, atomic writes, ordering, one-time
non-destructive import, a way back.

Run:  uv run python tests/test_categories.py        (PASS/FAIL per check, exit 1 on failure)
Isolated: its own HOME and LOOM_HOME in a temp dir (and scratch git repos); never touches ~/.claude or ~/.loom.
"""
import json, os, pathlib, subprocess, sys, tempfile, threading, time
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="lxcat-")).resolve(); (ROOT / "h").mkdir(); (ROOT / "home").mkdir()
REPO = pathlib.Path(__file__).resolve().parents[1]
os.environ.update(LOOM_HOME=str(ROOT / "h"), HOME=str(ROOT / "home")); sys.path.insert(0, str(REPO))
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, (f"[{str(extra)[:300]}]" if (extra and not cond) else ""), flush=True)
    if not cond: fails.append(name)

# legacy files shaped like the real ones: repo-less category, archived ones (with archived_with), a malformed entry, a duplicate id, an assignment to a missing category
LEGACY_CATS = {
    "categories": [
        {"id": "c1", "name": "Payments", "repo": "kalendir"},
        {"id": "c2", "name": "Old launch", "repo": "kalendir", "archived": True, "archived_at": 1793600000.5, "archived_with": ["chat-a", "chat-b", 7]},
        {"id": "c3", "name": "No project"},
        {"id": "c4", "name": "ünïcode — name", "repo": "loom"},
        {"name": "no id"}, {"id": "c5"}, {"id": "c1", "name": "dup of c1"},
    ],
    "assign": {"chat-a": "c2", "chat-b": "c2", "chat-c": "c1", "chat-d": "gone", "chat-e": 5},
}
LEGACY_REPOS = {"zeta": {"name": "zeta", "root": "/r/zeta", "base_branch": "main"}, "alpha": {"name": "alpha", "root": "/r/alpha", "base_branch": "develop", "hidden": True}, "mid": {"name": "mid", "root": "/r/mid", "base_branch": "main"}, "junk": {"nope": 1}}
(ROOT / "h" / "categories.json").write_text(json.dumps(LEGACY_CATS)); (ROOT / "h" / "repos.json").write_text(json.dumps(LEGACY_REPOS))
from loom.core import categories as cat, db, repos
def one(q, *a):
    with db.connect() as con: return con.execute(q, a).fetchone()
def rows(q, *a):
    with db.connect() as con: return [tuple(r) for r in con.execute(q, a)]

# ======================================== categories ========================================
st = cat.get_state()
check("import: valid categories in the SAME ORDER, the malformed ones and the duplicate id dropped, archived fields kept (non-str archived_with entries cleaned)",
      [c["id"] for c in st["categories"]] == ["c1", "c2", "c3", "c4"] and st["categories"][1] == {"id": "c2", "name": "Old launch", "repo": "kalendir", "archived": True, "archived_at": 1793600000.5, "archived_with": ["chat-a", "chat-b"]}
      and st["categories"][0] == {"id": "c1", "name": "Payments", "repo": "kalendir"} and st["categories"][2] == {"id": "c3", "name": "No project"} and st["categories"][3]["name"] == "ünïcode — name", st["categories"])
check("import: assignments kept only for chats whose category exists", st["assign"] == {"chat-a": "c2", "chat-b": "c2", "chat-c": "c1"}, st["assign"])
check("the old files are left exactly as they were", json.loads((ROOT / "h" / "categories.json").read_text()) == LEGACY_CATS and json.loads((ROOT / "h" / "repos.json").read_text()) == LEGACY_REPOS)
before = cat.get_state(); cat.reset_for_tests(); (ROOT / "h" / "categories.json").write_text(json.dumps({"categories": [{"id": "stray", "name": "stray"}], "assign": {}}))
check("the import runs once: edits to categories.json afterwards (an old loom still writing it) are ignored", cat.get_state() == before and cat.find("stray") is None)
(ROOT / "h" / "categories.json").write_text(json.dumps(LEGACY_CATS))

s = cat.get_state(); s["categories"][0]["name"] = "mutated"; s["assign"]["x"] = "y"
check("get_state returns copies: mutating one changes nothing stored", cat.get_state()["categories"][0]["name"] == "Payments" and "x" not in cat.get_state()["assign"])
new = cat.add("Launch", "proj")
check("add: goes FIRST in the display order, gets a cat_… id, keeps its repo", cat.get_state()["categories"][0] == new and new["id"].startswith("cat_") and new["repo"] == "proj", new)
a1 = cat.add("Dashboard-minted", None, cat_id="cat_mine_1"); a2 = cat.add("ignored second name", None, cat_id="cat_mine_1")
check("add with an id the dashboard minted: idempotent (the second call returns the first, no duplicate)", a1 == a2 and [c["id"] for c in cat.get_state()["categories"]].count("cat_mine_1") == 1 and "repo" not in a1)
try: cat.add("   "); bad = False
except ValueError: bad = True
check("an empty name is refused", bad)
check("find: by id; by name case-insensitively; a project filter hides other projects' categories but still finds unfiled ones",
      cat.find("c1")["name"] == "Payments" and cat.find("PAYMENTS")["id"] == "c1" and cat.find("payments", "loom") is None and cat.find("no project", "loom")["id"] == "c3" and cat.find("") is None and cat.find("zzz") is None)
upd = cat.update("c1", name="  Billing  ", repo="kalendir2")
check("update renames (trimmed) and re-homes; returns the category", upd["name"] == "Billing" and upd["repo"] == "kalendir2" and cat.find("c1")["name"] == "Billing")
try: cat.update("nope", name="x"); bad = False
except KeyError: bad = True
check("update of an unknown id is a KeyError", bad)
cat.update("c1", name="  ")
check("a blank new name leaves the name alone", cat.find("c1")["name"] == "Billing")

cat.assign(["chat-x", "chat-y"], "c3"); cat.assign(["chat-c"], "c4")
check("assign files chats; filing again MOVES them", cat.get_state()["assign"]["chat-x"] == "c3" and cat.get_state()["assign"]["chat-c"] == "c4")
cat.assign(["chat-x"], None)
check("assign(None) puts them back to Uncategorized", "chat-x" not in cat.get_state()["assign"] and cat.category_of("chat-x") is None)
try: cat.assign(["chat-z"], "nope"); bad = False
except KeyError: bad = True
check("assigning to an unknown category is a KeyError (and files nothing)", bad and "chat-z" not in cat.get_state()["assign"])
check("category_of: from the live state, and from a state you pass in", cat.category_of("chat-y")["id"] == "c3" and cat.category_of("chat-y", {"categories": [{"id": "q", "name": "Q"}], "assign": {"chat-y": "q"}})["id"] == "q" and cat.category_of("nobody") is None)

ar = cat.archive("c3", ["chat-y", "chat-y", "chat-w"])
check("archive marks it, stamps the time, remembers which chats the archive archived (deduped) — and KEEPS the assignments", ar["archived"] is True and ar["archived_at"] > 1e9 and ar["archived_with"] == ["chat-y", "chat-w"] and cat.get_state()["assign"]["chat-y"] == "c3", ar)
check("restore returns exactly those chats and clears the archive fields", cat.restore("c3") == ["chat-y", "chat-w"] and "archived" not in cat.find("c3") and "archived_with" not in cat.find("c3") and cat.restore("c3") == [])
try: cat.archive("nope", []); bad = False
except KeyError: bad = True
check("archive / restore of an unknown id is a KeyError", bad)
cat.remove("c4")
check("remove drops the category and its assignments (those chats are Uncategorized again)", cat.find("c4") is None and "chat-c" not in cat.get_state()["assign"])

cat.reset_for_tests(); cat._imported = True
for i in range(5): cat.add(f"o{i}", "p")          # display order is now o4 o3 o2 o1 o0 <older ones…>
ids_now = [c["id"] for c in cat.get_state()["categories"]]
o = {c["name"]: c["id"] for c in cat.get_state()["categories"] if c["name"].startswith("o")}
cat.set_order([o["o0"], o["o4"]])                  # swap the two ends of the group: the OTHER categories must keep their slots
after = [c["id"] for c in cat.get_state()["categories"]]
exp = list(ids_now); i4, i0 = exp.index(o["o4"]), exp.index(o["o0"]); exp[i4], exp[i0] = exp[i0], exp[i4]
check("set_order re-deals the slots the moved categories held; everything else keeps its place", after == exp, (ids_now, after))
cat.set_order([o["o1"], "ghost", o["o1"]])
check("unknown / repeated ids in set_order are ignored", [c["id"] for c in cat.get_state()["categories"]] == after)

res = cat.import_state([{"id": "ls1", "name": " From browser ", "repo": "p"}, {"id": "c1", "name": "already there"}, {"id": "ls2", "name": "   "}, {"bad": 1}], {"chat-new": "ls1", "chat-y": "ls1", "chat-q": "nope"})
check("import_state merges: adds missing categories (trimmed, appended LAST), skips existing / blank / malformed", [c["id"] for c in res["categories"]][-1] == "ls1" and cat.find("c1")["name"] == "Billing" and cat.find("ls2") is None, [c["id"] for c in res["categories"]][-3:])
check("…takes an assignment only if the chat has none yet (and only into a category that exists)", res["assign"]["chat-new"] == "ls1" and res["assign"]["chat-y"] == "c3" and "chat-q" not in res["assign"], res["assign"])
check("…and is idempotent", cat.import_state([{"id": "ls1", "name": "x"}], {"chat-new": "c1"}) == res)

# ---- storage / atomicity ----
cols = {r[1] for r in rows("pragma table_info(categories)")}
plan = one("explain query plan select chat_id from category_assign where category_id = 'c1'")[3]
check("position, archived, archived_at, archived_with, repo are columns; 'who is filed under X' is an index lookup", {"id", "name", "repo", "position", "archived", "archived_at", "archived_with"} <= cols and "category_assign_cat" in plan, (cols, plan))
before_n = len(cat.get_state()["categories"])
def hammer(i):
    for j in range(15): cat.add(f"t{i}-{j}", "p")
    for j in range(30): cat.assign([f"bulk{i}-{j}"], "c1")
ts = [threading.Thread(target=hammer, args=(i,)) for i in range(8)]; [t.start() for t in ts]; [t.join() for t in ts]
stt = cat.get_state()
check("8 threads x (15 adds + 30 assigns): nothing lost, no duplicate ids", len(stt["categories"]) == before_n + 120 and len({c["id"] for c in stt["categories"]}) == len(stt["categories"]) and sum(1 for k in stt["assign"] if k.startswith("bulk")) == 240, (len(stt["categories"]), before_n))
barrier = threading.Barrier(12); got = []
def foa(): barrier.wait(); got.append(cat.find_or_add("Launch Crew", "proj")["id"])
ts = [threading.Thread(target=foa) for _ in range(12)]; [t.start() for t in ts]; [t.join() for t in ts]
check("12 agents find_or_add 'Launch Crew' at the same instant -> exactly ONE category", len(set(got)) == 1 and sum(1 for c in cat.get_state()["categories"] if c["name"] == "Launch Crew") == 1, len(set(got)))
cat.reset_for_tests(); cat._imported = True
check("…also after a cold reload from the database", sum(1 for c in cat.get_state()["categories"] if c["name"] == "Launch Crew") == 1 and len(cat.get_state()["categories"]) == before_n + 121)

code = "import sys; sys.path.insert(0, %r); from loom.core import categories; categories.add('from another process', 'p')" % str(REPO)
cat.get_state(); subprocess.run([sys.executable, "-c", code], check=True, env=os.environ, capture_output=True)
time.sleep(cat.CHECK_EVERY_S + 0.3)
check("a category added by ANOTHER process shows up within a second or so", cat.find("from another process") is not None)
check("our own write shows up at once", (cat.add("mine now", "p"), cat.find("mine now") is not None)[1])
out = ROOT / "cats-export.json"; n = cat.export_json(out); ex = json.loads(out.read_text())
check("export_json writes a categories.json-format file with the same order and assignments", n == len(cat.get_state()["categories"]) and [c["id"] for c in ex["categories"]] == [c["id"] for c in cat.get_state()["categories"]] and ex["assign"] == cat.get_state()["assign"])

# ======================================== repos ========================================
check("repos import: alphabetical (as the old sorted file read back), hidden kept, malformed skipped", [r["name"] for r in repos.list_repos()] == ["alpha", "mid", "zeta"] and repos.list_repos()[0] == {"name": "alpha", "root": "/r/alpha", "base_branch": "develop", "hidden": True} and repos.list_repos()[1] == {"name": "mid", "root": "/r/mid", "base_branch": "main"}, repos.list_repos())
check("list_repos(include_hidden=False) is the dashboard's list", [r["name"] for r in repos.list_repos(False)] == ["mid", "zeta"])
x = repos.list_repos(); x[0]["root"] = "mutated"
check("list_repos returns copies", repos.list_repos()[0]["root"] == "/r/alpha")
check("repos.json left exactly as it was", json.loads((ROOT / "h" / "repos.json").read_text()) == LEGACY_REPOS)
repos.set_hidden("mid", True)
check("set_hidden hides (and returns the project); un-hiding drops the flag", repos.set_hidden("mid", True)["hidden"] is True and [r["name"] for r in repos.list_repos(False)] == ["zeta"] and "hidden" not in repos.set_hidden("mid", False))
try: repos.set_hidden("nope", True); bad = False
except ValueError as e: bad = "unknown project" in str(e)
check("hiding an unknown project is a ValueError", bad)
def mkrepo(parent, name):
    d = ROOT / parent / name; d.mkdir(parents=True)
    for c in (["git", "init", "-q", "-b", "trunk"], ["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i"]): subprocess.run(c, cwd=d, check=True)
    return str(d)
r1 = mkrepo("p1", "app1"); info = repos.register(r1)
check("register: any git repo at its top level, name from the directory, base branch detected", info["name"] == "app1" and info["root"] == r1 and info["base_branch"] == "trunk" and any(r["name"] == "app1" for r in repos.list_repos()), info)
repos.set_hidden("app1", True); repos.register(r1)
check("registering again is a deliberate 'I want it': it comes back if it was hidden", "hidden" not in [r for r in repos.list_repos() if r["name"] == "app1"][0])
r2 = mkrepo("p2", "app1")
try: repos.register(r2); bad = False
except ValueError as e: bad = "already registered" in str(e)
check("a DIFFERENT repo with the same name is refused, not silently swapped in", bad and [r for r in repos.list_repos() if r["name"] == "app1"][0]["root"] == r1)
try: repos.register(str(ROOT / "nowhere")); bad = False
except ValueError: bad = True
check("a path that isn't a directory / git repo is a ValueError", bad)
many = [mkrepo("many", f"m{i}") for i in range(10)]
ts = [threading.Thread(target=repos.register, args=(p,)) for p in many]; [t.start() for t in ts]; [t.join() for t in ts]
check("10 threads registering different repos at once: all 10 present", {f"m{i}" for i in range(10)} <= {r["name"] for r in repos.list_repos()})
code = "import sys; sys.path.insert(0, %r); from loom.core import repos; repos.register(sys.argv[1])" % str(REPO)
extra = mkrepo("cli", "from-cli"); repos.list_repos(); subprocess.run([sys.executable, "-c", code, extra], check=True, env=os.environ, capture_output=True)
time.sleep(repos.CHECK_EVERY_S + 0.3)
check("a project registered by ANOTHER process (`loom repo-add`) shows up within a second or so", any(r["name"] == "from-cli" for r in repos.list_repos()))
rexp = ROOT / "repos-export.json"; repos.export_json(rexp)
check("export_json writes a repos.json-format file", json.loads(rexp.read_text())["alpha"]["hidden"] is True and "zeta" in json.loads(rexp.read_text()))

import shutil; shutil.rmtree(ROOT, ignore_errors=True)
print("\nALL PASS" if not fails else f"\nFAILED: {fails}")
sys.exit(1 if fails else 0)
