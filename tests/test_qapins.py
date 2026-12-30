"""D52: Q&A you mark — ★ / q: (and `$` in the dashboard) mark a question, the hook tells the agent, the agent logs its answer through the API, loom falls back to the agent's last message.

Run:  uv run python tests/test_qapins.py        (PASS/FAIL per check, exit 1 on failure)
Isolated: its own HOME and LOOM_HOME in a temp dir; never touches ~/.claude or ~/.loom.
"""
import asyncio, os, pathlib, shutil, sys, tempfile, time
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="lxqa-")).resolve(); (ROOT / "h").mkdir(); (ROOT / "home").mkdir()
os.environ.update(LOOM_HOME=str(ROOT / "h"), HOME=str(ROOT / "home")); sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from fastapi import HTTPException
from loom.core import qapins, selfview, sessions, workspace
from loom.server import self_api as api
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, (f"[{str(extra)[:300]}]" if (extra and not cond) else ""), flush=True)
    if not cond: fails.append(name)
def chat(cid, name): sessions.set_overlay(cid, {"opened_at": time.time(), "mode": "terminal", "agent": "claude", "name": name})
A, B = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
chat(A, "writer"); chat(B, "reviewer")

# ---- 1. what counts as marked ---------------------------------------------------------------------------------------------------------------------------------------------
sm = qapins.split_marker
check("★ at the start marks it; the marker is stripped", sm("★ why is the sky blue?") == "why is the sky blue?" and sm("  ★why") == "why")
check("`q:` marks it too (any case, needs a space)", sm("q: what is D50?") == "what is D50?" and sm("Q:   a\nb") == "a\nb" and sm("q:nospace") is None)
check("an ordinary message is not marked — not even one with a ★ or 'q:' later on", sm("yea push") is None and sm("what does ★ mean") is None and sm("faq: stuff") is None)
check("a bare ★ is not a question", sm("★") is None and sm("★   ") is None)
check("a message from another agent / from loom itself is never a marked question", sm("[message from another agent in loom — chat x] ★ do this") is None and sm("[message from loom] ★ continue") is None)

# ---- 2. the hook: a marked message becomes a pin and the agent is told how to answer it --------------------------------------------------------------
ctx = workspace.prompt_context(A, "★ what is the overlay migration?")
pins = qapins.list_pins(A)
check("prompt_context files the question as a pin (without the ★)", len(pins) == 1 and pins[0]["question"] == "what is the overlay migration?" and pins[0]["answer"] is None and pins[0]["n"] == 1, pins)
check("…and attaches a <loom-qa> note naming the pin and the command", "<loom-qa>" in ctx and f"loom qa answer {pins[0]['id']}" in ctx and "<loom-context>" in ctx, ctx)
check("an ordinary message attaches nothing and files nothing", workspace.prompt_context(A, "yea push") == "" and len(qapins.list_pins(A)) == 1)
workspace.prompt_context(A, "★ what is the overlay migration?")
check("the same submit seen twice files ONE pin", len(qapins.list_pins(A)) == 1)
check("another agent's ★ message files nothing", workspace.prompt_context(A, "[message from another agent in loom — chat bbbbbbbb] ★ q") == "" and len(qapins.list_pins(A)) == 1)

workspace.prompt_context(B, "q: how do I rotate the keys")
check("a `q:` message in another chat files its own pin there (pins are per chat)", [p["question"] for p in qapins.list_pins(B)] == ["how do I rotate the keys"] and len(qapins.list_pins(A)) == 1)

# ---- 3. the agent logs its answer (the API an agent calls) -------------------------------------------------------------------------------------------------------
pid = qapins.list_pins(A)[0]["id"]
r = api.qa_answer(A, api.QaAnswerIn(text="It moves chats.json into SQLite.\n\n- atomic writes\n- indexed", pin=pid), x_loom_chat=A)
check("answer from the agent itself (X-Loom-Chat = this chat) is stored as 'agent'", r["pin"]["answered_by"] == "agent" and "atomic writes" in r["pin"]["answer"] and r["pin"]["answered_at"])
r2 = api.qa_answer(A, api.QaAnswerIn(text="a better answer"), x_loom_chat=A)
check("with no pin given it goes to the newest pin (here replacing the agent's own earlier answer)", r2["pin"]["id"] == pid and r2["pin"]["answer"] == "a better answer")
api.qa_add(A, api.QaPinIn(question="second question"), x_loom_chat=A); api.qa_add(A, api.QaPinIn(question="third question"), x_loom_chat=A)
r3 = api.qa_answer(A, api.QaAnswerIn(text="answer to the newest waiting one"), x_loom_chat=A)
check("with no pin given it prefers the newest pin still WAITING", r3["pin"]["question"] == "third question")
check("a pin of another chat can't be answered through this chat", qapins.list_pins(B)[0]["id"] != pid and not any(p["id"] == qapins.list_pins(B)[0]["id"] for p in qapins.list_pins(A)))
try: api.qa_answer(A, api.QaAnswerIn(text="x", pin=qapins.list_pins(B)[0]["id"]), x_loom_chat=A); bad = False
except HTTPException as e: bad = e.status_code == 404
check("…404", bad)
try: api.qa_answer(A, api.QaAnswerIn(text="   "), x_loom_chat=A); bad = False
except HTTPException as e: bad = e.status_code == 400
check("an empty answer is refused (400)", bad)
try: api.qa_answer("cccccccc-0000-0000-0000-000000000009", api.QaAnswerIn(text="x"), x_loom_chat=None); bad = False
except HTTPException as e: bad = e.status_code in (404, 400)
check("a chat that doesn't exist is refused", bad)
C = "cccccccc-0000-0000-0000-000000000003"; chat(C, "empty")
try: api.qa_answer(C, api.QaAnswerIn(text="x"), x_loom_chat=C); bad = False
except HTTPException as e: bad = e.status_code == 404 and "★" in str(e.detail)
check("answering when nothing was marked says how a question gets marked (404)", bad)

# ---- 4. the user edits by hand; an agent never clobbers that -------------------------------------------------------------------------------------------------------
e = api.qa_edit(A, pid, api.QaPinPatch(answer="my own wording"))
check("a hand edit is stored as 'user'", e["pin"]["answer"] == "my own wording" and e["pin"]["answered_by"] == "user")
try: api.qa_answer(A, api.QaAnswerIn(text="agent tries again", pin=pid), x_loom_chat=A); locked = False
except HTTPException as ex: locked = ex.status_code == 409
check("the agent logging again does NOT replace it (409)", locked and qapins.get(A, pid)["answer"] == "my own wording")
check("the user (dashboard, no X-Loom-Chat) can replace it", api.qa_answer(A, api.QaAnswerIn(text="v3", pin=pid), x_loom_chat=None)["pin"]["answered_by"] == "user")
e2 = api.qa_edit(A, pid, api.QaPinPatch(answer=""))
check("emptying the answer puts the question back to 'waiting'", e2["pin"]["answer"] is None and e2["pin"]["answered_by"] is None)
check("a question can be reworded", api.qa_edit(A, pid, api.QaPinPatch(question="reworded?"))["pin"]["question"] == "reworded?")
n0 = len(qapins.list_pins(A)); api.qa_delete(A, pid)
check("a pin can be removed", len(qapins.list_pins(A)) == n0 - 1 and qapins.get(A, pid) is None)
try: api.qa_delete(A, pid); bad = False
except HTTPException as ex: bad = ex.status_code == 404
check("…removing it twice is a 404", bad)

# ---- 5. the fallback when the agent forgets -----------------------------------------------------------------------------------------------------------------------------
D = "dddddddd-0000-0000-0000-000000000004"; chat(D, "forgetful")
workspace.prompt_context(D, "★ is the build green?"); pin = qapins.list_pins(D)[0]
check("the last message of an EARLIER turn is not taken as the answer", qapins.auto_answer(D, "old message", pin["asked_at"] - 100) == 0 and qapins.get(D, pin["id"])["answer"] is None)
check("auto_answer takes the agent's last message after the question, labelled 'auto'", qapins.auto_answer(D, "Yes — all 49 checks pass.", time.time()) == 1 and qapins.get(D, pin["id"])["answered_by"] == "auto" and qapins.get(D, pin["id"])["answer"].startswith("Yes"))
check("…and never over an answer that is already there", qapins.auto_answer(D, "something else", time.time()) == 0 and qapins.get(D, pin["id"])["answer"].startswith("Yes"))
E = "eeeeeeee-0000-0000-0000-000000000005"; chat(E, "logged"); workspace.prompt_context(E, "★ q"); qapins.answer(E, "real answer", by="agent")
check("an auto answer never replaces one the agent logged", qapins.auto_answer(E, "last words", time.time()) == 0 and qapins.list_pins(E)[0]["answer"] == "real answer")
# the Stop-hook task end to end, with a transcript file whose last assistant message follows the question
import json
from loom.server import api as server_api
F = "ffffffff-0000-0000-0000-000000000006"; chat(F, "stopper"); workspace.prompt_context(F, "★ will it ship?")
tp = ROOT / "t.jsonl"; asked = qapins.list_pins(F)[0]["asked_at"]
iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(asked + 3)) + ".000Z"
tp.write_text(json.dumps({"type": "assistant", "timestamp": iso, "message": {"content": [{"type": "text", "text": "Yes, tomorrow."}]}}) + "\n")
asyncio.run(server_api.qa_stop(F, {"transcript_path": str(tp)}))
check("the Stop-hook fallback fills a forgotten answer from the transcript's last message (labelled 'auto')", qapins.list_pins(F)[0]["answer"] == "Yes, tomorrow." and qapins.list_pins(F)[0]["answered_by"] == "auto", qapins.list_pins(F))

# ---- 6. whoami / counts -----------------------------------------------------------------------------------------------------------------------------------------------------------
G = "99999999-0000-0000-0000-000000000007"; chat(G, "profile"); workspace.prompt_context(G, "★ one"); workspace.prompt_context(G, "★ two")
qapins.answer(G, "first", qapins.list_pins(G)[0]["id"])
prof = selfview.profile(G)
check("the profile lists how many are kept and which are waiting for the agent", prof["qa"]["kept"] == 2 and [w["question"] for w in prof["qa"]["waiting"]] == ["two"], prof["qa"])
check("counts / counts_all agree", qapins.counts(G) == (2, 1) and qapins.counts_all()[G] == (2, 1))

shutil.rmtree(ROOT, ignore_errors=True)
print("\nALL PASS" if not fails else f"\nFAILED: {fails}")
sys.exit(1 if fails else 0)
