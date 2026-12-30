"""D50: agents that know and can change themselves — notes in SQLite (provenance, stale-write refusal, atomic append), the Q&A port, the one-object profile.

Run:  uv run python tests/test_selfmanage.py        (PASS/FAIL per check, exit 1 on failure)
Isolated: its own HOME and LOOM_HOME in a temp dir; never touches ~/.claude or ~/.loom.
"""
import os, pathlib, shutil, sys, tempfile, threading, time
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="lxself-")).resolve(); (ROOT / "h").mkdir(); (ROOT / "home").mkdir()
os.environ.update(LOOM_HOME=str(ROOT / "h"), HOME=str(ROOT / "home")); sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from fastapi import HTTPException
from loom.core import artifacts, categories, db, inbox, notes, qa, selfview, sessions
from loom.server import self_api as api
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, (f"[{str(extra)[:300]}]" if (extra and not cond) else ""), flush=True)
    if not cond: fails.append(name)
def chat(cid, name=None, **ov): sessions.set_overlay(cid, {"opened_at": time.time(), "mode": "terminal", "agent": "claude", **({"name": name} if name else {}), **ov})
A, B, M = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002", "mmmmmmmm-0000-0000-0000-000000000003"
chat(A, "writer"); chat(B, "reviewer"); chat(M, "boss")

# ---- 1. notes: SQLite, provenance, monotonic stamps -----------------------------------------------------------------------------------------------------------
with db.connect() as con: tables = {r["name"] for r in con.execute("select name from sqlite_master where type='table'")}
check("the tables exist in loom.db: chat_notes, memory_kept, memory_seen", {"chat_notes", "memory_kept", "memory_seen"} <= tables, tables)
check("no note yet", notes.get(A) is None and notes.all_notes() == [])
n1 = notes.put(A, "goal: ship the draft", by="user")
check("put stores text, a timestamp and who wrote it", n1["text"] == "goal: ship the draft" and n1["updated_by"] == "user" and n1["updated_ms"] > 0 and notes.get(A)["text"] == n1["text"])
n2 = notes.put(A, "goal: ship the draft\nstatus: half done", by=A)
check("a later write is strictly newer (monotonic even within the same millisecond) and records the AGENT as author", n2["updated_ms"] > n1["updated_ms"] and notes.get(A)["updated_by"] == A)
same = notes.put(A, n2["text"], by="user")
check("saving identical text changes nothing (the author and time stay)", same["updated_ms"] == n2["updated_ms"] and notes.get(A)["updated_by"] == A)
check("empty text deletes the note", notes.put(B, "temp") and notes.put(B, "   ") is None and notes.get(B) is None)

# ---- 2. stale-write refusal (the memory editor's lesson, applied to notes) ----------------------------------------------------------------------------------
seen = notes.get(A)["updated_ms"]
notes.append(A, "agent added a line", by=A)                               # the note moves on while the user's editor is open
try: notes.put(A, "the user's draft built on the old text", base_updated=seen, by="user"); ok = False; cur = None
except notes.Conflict as e: ok = True; cur = e.current
check("a save quoting an OLD updated_ms is refused with Conflict, carrying the current note", ok and "agent added a line" in cur["text"], cur)
check("…and nothing was overwritten", "agent added a line" in notes.get(A)["text"] and "the user's draft" not in notes.get(A)["text"])
fresh = notes.get(A)["updated_ms"]
check("a save quoting the CURRENT updated_ms succeeds", notes.put(A, "rewritten by the user", base_updated=fresh, by="user")["text"] == "rewritten by the user")
check("quoting an old value is fine when the text already equals what is stored (idempotent retry)", notes.put(A, "rewritten by the user", base_updated=1, by="user") is not None)
check("no base_updated = an explicit overwrite (what `loom notes set` does)", notes.put(A, "explicit overwrite", by=A)["text"] == "explicit overwrite")

# ---- 3. atomic append -----------------------------------------------------------------------------------------------------------------------------------------
notes.put(M, "base", by="user")
def add(i): notes.append(M, f"line-{i}", by=f"agent{i}")
ts = [threading.Thread(target=add, args=(i,)) for i in range(20)]; [t.start() for t in ts]; [t.join() for t in ts]
lines = notes.get(M)["text"].splitlines()
check("20 concurrent appends from different writers: every line is there, nothing lost, 'base' kept", lines[0] == "base" and sorted(lines[1:]) == sorted(f"line-{i}" for i in range(20)), lines)
try: notes.append(M, "  "); ok = False
except ValueError: ok = True
check("appending nothing is refused", ok)
check("append to a chat with no note creates it", notes.append(B, "first line")["text"] == "first line")

# ---- 4. one-time import from a browser's localStorage -----------------------------------------------------------------------------------------------------
before = notes.get(A)["text"]
cnt = notes.import_local([{"id": A, "text": "OLD browser note for A", "updated": 5}, {"id": "cccccccc-0000-0000-0000-000000000004", "text": "browser-only note", "updated": 7}, {"id": "x", "text": "  "}])
check("import adds notes the server doesn't have, never overwrites one it does, skips blanks", cnt == 1 and notes.get(A)["text"] == before and notes.get("cccccccc-0000-0000-0000-000000000004")["text"] == "browser-only note", cnt)
check("…and a second import adds nothing", notes.import_local([{"id": "cccccccc-0000-0000-0000-000000000004", "text": "browser-only note", "updated": 7}]) == 0)

# ---- 5. the HTTP layer --------------------------------------------------------------------------------------------------------------------------------------------
r = api.put_note(A, api.NoteIn(text="via the API", base_updated=None), x_loom_chat=A)
check("PUT from an agent (X-Loom-Chat) is attributed to that agent", r["note"]["updated_by"] == A and api.get_note(A)["note"]["text"] == "via the API")
r = api.put_note(A, api.NoteIn(text="dashboard edit"), x_loom_chat=None)
check("PUT with no header (the dashboard) is attributed to 'user'", r["note"]["updated_by"] == "user")
try: api.put_note(A, api.NoteIn(text="stale", base_updated=1)); code, detail = None, None
except HTTPException as e: code, detail = e.status_code, e.detail
check("PUT with a stale base_updated → 409 whose detail has the current note (so the UI can offer it)", code == 409 and detail["current"]["text"] == "dashboard edit" and detail["current"]["updated"] > 1, (code, detail))
try: api.put_note("nope-nope-nope", api.NoteIn(text="x")); code = None
except HTTPException as e: code = e.status_code
check("PUT to an unknown chat → 404", code == 404, code)
check("append endpoint adds a line and returns the note", api.append_note(A, api.NoteAppend(text="appended"), x_loom_chat=B)["note"]["text"].endswith("\nappended"))
lst = {n["id"]: n for n in api.all_notes()["notes"]}
check("the notes list is enriched with the chat's title / agent for the dashboard", lst[A]["title"] == "writer" and lst[A]["agent"] == "claude" and lst[A]["updated_by"] == B and "updated" in lst[A], lst.get(A))

# ---- 6. Q&A port ----------------------------------------------------------------------------------------------------------------------------------------------
U = lambda t, **k: {"kind": "user", "text": t, **k}
S = lambda t, tools=0: {"kind": "assistant", "text": t, "tools": [{}] * tools}
LONG = ("This is the real, complete answer to the question, with enough detail to count as one. " * 3).strip()
items = [U("first question"), S("Looking into it…", 2), S(LONG, 1), U("second question"), S("short answer"),
         U("<command-name>/clear</command-name>"), U("[Request interrupted by user]"), U("This session is being continued from a previous conversation that ran out of context"),
         U("third question"), S(LONG), S("Done.")]
t = qa.build_qa(items)
check("turns are the user's real messages only (slash-command wrappers, interrupts and the compaction summary are not questions)", [x["q"] for x in t] == ["first question", "second question", "third question"], [x["q"] for x in t])
check("the answer is the agent's last substantial line; tool calls are counted", t[0]["answer"]["text"] == LONG and t[0]["tools"] == 3 and t[1]["answer"]["text"] == "short answer")
check("a throwaway closing line ('Done.') after a real answer does not become the answer", t[2]["answer"]["text"] == LONG)
check("the newest turn is marked live", t[2]["live"] and not t[0]["live"])
P = "[message from another agent in loom — chat \"planner\" (ab12cd34), not the user]\nplease check the schema"
items = [U("what's the plan?"), S(LONG), U(P, peer=True), S("Noted: schema is fine, thanks."), U("and the deadline?"), S("Friday. " * 12)]
t = qa.build_qa(items)
check("a peer message typed into an idle chat is NOT a question, and its reply is not the answer to the user's message", len(t) == 2 and t[0]["answer"]["text"] == LONG and t[0]["peers"][0]["label"].startswith('chat "planner"') and t[0]["peers"][0]["text"] == "please check the schema" and "Noted" in t[0]["peers"][0]["reply"]["text"], t[0])
items = [U("q"), S("working…"), U(P, peer=True, queued=True), S("Replying to the planner."), S(LONG)]
t = qa.build_qa(items)
check("a QUEUED peer message folds into the running turn: the agent's first line after it is the reply to the peer, the long one stays the answer", t[0]["peers"][0]["reply"]["text"] == "Replying to the planner." and t[0]["answer"]["text"] == LONG, t[0])
check("a transcript with no user message has no turns; None-ish input is safe", qa.build_qa([]) == [] and qa.build_qa([S("hi")]) == [])
check("loom's own retry nudge ('[message from loom') is not a question either", len(qa.build_qa([U("[message from loom — automatic retry]\ncontinue"), S("ok")])) == 0)

# ---- 7. the profile: one object with everything ------------------------------------------------------------------------------------------------------------------
categories.add("Launch", None, "cat-launch"); categories.assign([A], "cat-launch")
sessions.set_overlay(A, {"tags": ["draft", "q4"], "description": "writes the launch post", "starred": True, "pr": 42, "reports_to": M, "spawned_by": M})
sessions.set_overlay(M, {"lead": True})
artifacts.add(A, "https://example.com/launch-post", title="Launch post draft", description="the draft")
inbox.push(A, "Which tone should the post take?")
p = selfview.profile(A)
check("profile: name, tags, description, pinned PR, state flags", p["name"] == "writer" and p["tags"] == ["draft", "q4"] and p["description"] == "writes the launch post" and p["pinned_pr"] == 42 and p["state"]["starred"] and not p["state"]["archived"], {k: p[k] for k in ("name", "tags", "description", "pinned_pr", "state")})
check("profile: category and who it reports to / who spawned it (with names)", p["category"] == {"id": "cat-launch", "name": "Launch"} and p["team"]["reports_to"]["name"] == "boss" and p["spawned_by"]["name"] == "boss", (p["category"], p["team"]))
check("profile: notes (with who last edited), artifacts and the open question to the user", p["notes"]["updated_by"] == B and p["notes"]["lines"] >= 2 and p["artifacts"]["count"] == 1 and p["artifacts"]["recent"] == ["Launch post draft"] and p["notifications"]["open"][0]["text"].startswith("Which tone"), (p["notes"], p["artifacts"], p["notifications"]))
pm = selfview.profile(M)
check("profile of the lead: it is a lead and lists its workers", pm["team"]["lead"] and [w["name"] for w in pm["team"]["workers"]] == ["writer"], pm["team"])
check("profile of a chat that knows nothing about itself is still complete (no notes / artifacts / team)", selfview.profile(B)["team"]["lead"] is False and selfview.profile("zzzzzzzz-0000-0000-0000-00000000dead")["notes"] is None)
shutil.rmtree(ROOT, ignore_errors=True)
print("\nFAILED:" if fails else "\nALL PASS", fails or ""); sys.exit(1 if fails else 0)
