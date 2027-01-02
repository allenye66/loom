"""D55: machine vitals — the parsers, who a process is charged to, the endpoint, and one live measurement.

Run:  uv run python tests/test_sysstat.py        (PASS/FAIL per check, exit 1 on failure)
Isolated: its own HOME and LOOM_HOME in a temp dir; never touches ~/.claude or ~/.loom. The live checks read this
machine's process list and counters, nothing else.
"""
import os, pathlib, sys, tempfile, time
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="lxsys-")).resolve(); (ROOT / "h").mkdir(); (ROOT / "home").mkdir()
os.environ.update(LOOM_HOME=str(ROOT / "h"), HOME=str(ROOT / "home")); sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from loom.core import process, registry, sessions, sysstat
from loom.models import ServiceProc, Task
from loom.server import api
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, (f"[{str(extra)[:300]}]" if (extra and not cond) else ""), flush=True)
    if not cond: fails.append(name)
GB = 1 << 30

# ---- 1. vm_stat, swap and CPU ticks → numbers ---------------------------------------------------------------------------------------------------------
VM = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                   571440.
Pages active:                                 792954.
Pages inactive:                               790914.
Pages speculative:                               945.
Pages wired down:                             356235.
Pages purgeable:                                1846.
"Translation faults":                    69096090088.
File-backed pages:                            446438.
Anonymous pages:                             1138375.
Pages stored in compressor:                  1147792.
Pages occupied by compressor:                 577492.
"""
vm = sysstat.parse_vm_stat(VM)
check("app memory = anonymous − purgeable pages", vm["app"] == (1138375 - 1846) * 16384, vm)
check("wired and compressed come straight from their own lines (the compressor's PHYSICAL size, not what it stores)",
      vm["wired"] == 356235 * 16384 and vm["compressed"] == 577492 * 16384, vm)
check("used = app + wired + compressed — file cache is not used memory", vm["used"] == vm["app"] + vm["wired"] + vm["compressed"] and round(vm["used"] / GB, 1) == 31.6, vm["used"] / GB)
check("cached = file-backed + purgeable", vm["cached"] == (446438 + 1846) * 16384, vm)
check("swap in M", sysstat.parse_swap("total = 10240.00M  used = 8715.56M  free = 1524.44M  (encrypted)") == (int(8715.56 * (1 << 20)), 10240 << 20))
check("swap in G, and none at all", sysstat.parse_swap("total = 2.00G  used = 1.50G  free = 0.50G") == (int(1.5 * GB), 2 * GB)
      and sysstat.parse_swap("total = 0.00M  used = 0.00M  free = 0.00M  (encrypted)") == (0, 0))
check("CPU busy % is the share of ticks that were not idle", sysstat.busy_pct((100, 50, 800, 0), (657, 420, 1261, 0)) == 66.8)
check("no ticks between two samples is 0, not a division error", sysstat.busy_pct((1, 2, 3, 0), (1, 2, 3, 0)) == 0.0)

# ---- 2. which chat a daemon is, and what an app is called ---------------------------------------------------------------------------------------------
CID = "f23f3249-3b83-4d2e-9d3e-a703ba2179b7"
DAEMON = f"/Users/x/.venvs/loom/bin/python3 -m loom.core.pty_server /Users/x/.loom/pty-sockets/loomx-{CID}.sock --rows 32 --cols 120 --cwd /w -- claude --append-system-prompt about loom"
check("a pty_server daemon names its chat through its socket", sysstat.chat_of_daemon(DAEMON) == CID)
check("an agent whose PROMPT mentions pty_server and a socket is not a daemon",
      sysstat.chat_of_daemon(f"/Users/x/.local/bin/claude --effort xhigh --settings {{}} --append-system-prompt run python3 -m loom.core.pty_server /p/loomx-{CID}.sock") is None)
check("an unrelated process is not a daemon", sysstat.chat_of_daemon("/usr/bin/python3 -m http.server") is None)
check("everything inside an .app bundle is that app, helpers included",
      sysstat.app_name("/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Framework.framework/Versions/1/Helpers/Google Chrome Helper (Renderer).app/Contents/MacOS/Google Chrome Helper (Renderer) --type=renderer") == "Google Chrome"
      and sysstat.app_name("/Applications/Docker.app/Contents/MacOS/com.docker.backend run") == "Docker")
check("outside a bundle it is the executable's name", sysstat.app_name("/opt/homebrew/bin/node /x/vite.js --port 3000") == "node" and sysstat.app_name("watchman") == "watchman")
check("the virtualization service gets a name a person recognises",
      "Virtual machine" in sysstat.app_name("/System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine"))

# ---- 3. every process is charged to a chat (agent side or dev servers), to loom's other dev servers, or to its app ------------------------------------------
B, GONE = "bbbbbbbb-0000-0000-0000-000000000002", "cccccccc-0000-0000-0000-000000000003"
PROCS = [  # pid, parent, cpu %, command
    (50, 1, 1.0, "/Users/x/.venvs/loom/bin/python3 /Users/x/.venvs/loom/bin/loom serve"),
    (10, 50, 0.0, DAEMON),                                      # a daemon is the server's child while the server lives
    (11, 10, 2.5, "/Users/x/.local/bin/claude --effort xhigh"),
    (12, 11, 0.5, "npm exec chrome-devtools-mcp@1.6.0"),
    (13, 12, 0.0, "node /x/chrome-devtools-mcp --isolated"),
    (20, 1, 0.0, DAEMON.replace(CID, B)),                      # a daemon whose agent already exited
    (51, 50, 3.0, "zsh -c source dev-shell.zsh && bedw 8218"),  # this chat's backend…
    (52, 51, 4.0, "/opt/conda/bin/python manage.py runserver 127.0.0.1:8218"),
    (53, 50, 0.0, "zsh -c npm run start -- --port 3218"),       # …and its frontend
    (54, 53, 6.0, "node /w/node_modules/.bin/vite --port 3218"),
    (55, 54, 0.0, "/w/node_modules/@esbuild/darwin-arm64/bin/esbuild --service=0.21.5 --ping"),
    (56, 50, 0.0, "zsh -c bedw 8300"),                          # a stack whose chat was closed
    (57, 50, 0.0, "gh api graphql"),                            # something else the server runs
    (60, 1, 9.0, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    (61, 60, 1.0, "/Applications/Google Chrome.app/Contents/Frameworks/x/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper --type=gpu"),
    (70, 1, 0.0, "/usr/libexec/rootd"),                         # another user's: unreadable
    (80, 81, 0.0, "/bin/loop-a"), (81, 80, 0.0, "/bin/loop-b"),  # parents that point at each other
]
MEM = {50: 250, 10: 20, 11: 300, 12: 90, 13: 110, 20: 25, 51: 5, 52: 360, 53: 4, 54: 700, 55: 1200, 56: 40, 57: 30, 60: 500, 61: 700, 80: 1, 81: 2}
who = sysstat.attribute(PROCS, lambda pid: MEM[pid] if pid in MEM else None, server_pid=50, service_chat={51: CID, 53: CID, 56: GONE})
rows = {r["chat_id"]: r for r in who["chats"]["top"]}
check("a chat's agent side is its daemon, its agent and everything below the agent — even though the daemon hangs off the server",
      rows[CID]["agent_mem"] == 520, rows[CID])
check("its dev servers (backend, vite and vite's esbuild) are charged to it too, separately", rows[CID]["stack_mem"] == 2269 and rows[CID]["mem"] == 2789 and rows[CID]["procs"] == 9, rows[CID])
check("cpu is summed over both sides", rows[CID]["cpu_pct"] == 16.0, rows[CID])
check("a chat whose agent is gone still shows, with just its daemon", rows[B] == {"chat_id": B, "running": True, "mem": 25, "agent_mem": 25, "stack_mem": 0, "cpu_pct": 0.0, "procs": 1}, rows[B])
check("a stack that outlived its chat's agent gets a row marked not running", rows[GONE]["running"] is False and rows[GONE]["stack_mem"] == 40 and rows[GONE]["agent_mem"] == 0, rows[GONE])
check("chats come biggest first", [r["chat_id"] for r in who["chats"]["top"]] == [CID, GONE, B], who["chats"]["top"])
check("the chats line counts running agents and only their agent side, so no byte is in two lines", who["chats"]["count"] == 2 and who["chats"]["mem"] == 545, who["chats"])
check("dev servers = everything the server spawned that is not an agent: the stacks and the rest; the server itself is not", who["dev_servers"] == {"mem": 2339, "procs": 7}, who["dev_servers"])
apps = {a["name"]: a for a in who["apps"]}
check("the rest is grouped by app, biggest first", who["apps"][0]["name"] == "Google Chrome" and apps["Google Chrome"]["mem"] == 1200 and apps["Google Chrome"]["procs"] == 2, who["apps"])
check("the loom server is charged to itself", any(a["mem"] == 250 for a in who["apps"]), who["apps"])
check("a process we may not read is left out, not counted as zero", "rootd" not in apps)
check("a loop in the parent chain ends", apps["loop-a"]["mem"] == 1 and apps["loop-b"]["mem"] == 2, apps)
plain = sysstat.attribute(PROCS, lambda pid: MEM.get(pid), server_pid=50)
check("without the pid → chat map the stacks are still dev servers, just not on a chat's row", plain["dev_servers"] == {"mem": 2339, "procs": 7} and {r["chat_id"]: r["stack_mem"] for r in plain["chats"]["top"]} == {CID: 0, B: 0}, plain)
many = sysstat.attribute([(100 + i, 1, 0.0, f"/bin/app{i}") for i in range(30)], lambda pid: pid, server_pid=1)
check("only the biggest apps are listed", len(many["apps"]) == 8 and many["apps"][0]["name"] == "app29", many["apps"])

# ---- 4. chat titles for the endpoint: a given name wins, and covers a chat with no transcript yet ----------------------------------------------------------
sessions.set_overlay(CID, {"opened_at": time.time(), "mode": "terminal", "agent": "claude", "name": "Parallel testing"})
sessions.set_overlay(B, {"opened_at": time.time(), "mode": "terminal", "agent": "claude"})
title = api._chat_titles()
check("a named chat is found by its name even before it has a transcript", title(CID) == "Parallel testing", title(CID))
check("an unnamed chat with no transcript, and an unknown id, have no title", title(B) is None and title("nope") is None)

# …and which dev-service pid serves which chat: only pids this loom run spawned are believed
def task(tid, chat, pids):
    return Task(id=tid, repo="r", repo_root="/r", branch=tid, base_branch="main", worktree_path=f"/w/{tid}", created_at="2027-01-01", updated_at="2027-01-01",
                chat_id=chat, services=[ServiceProc(name=f"s{p}", pid=p) for p in pids])
registry.upsert(task("t-mine", CID, [4101, 4102])); registry.upsert(task("t-old", B, [4201])); registry.upsert(task("t-nochat", None, [4301]))
process._spawned_this_run.update({4101, 4102, 4301})
check("a service this run spawned maps to its task's chat; one from an earlier run (pid may be reused) and a task without a chat do not",
      api._service_chats() == {4101: CID, 4102: CID}, api._service_chats())

# ---- 5. off macOS it says so and measures nothing ----------------------------------------------------------------------------------------------------------
was = sysstat.SUPPORTED
sysstat.SUPPORTED = False
check("off macOS: supported is False and nothing else", sysstat.snapshot() == {"supported": False})
sysstat.SUPPORTED = was

# ---- 6. one live measurement of this machine, through the endpoint ------------------------------------------------------------------------------------------
if sysstat.SUPPORTED:
    t0 = time.monotonic(); d = api.system(); first = time.monotonic() - t0
    m, c, k = d["memory"], d["cpu"], d["disk"]
    check("it answers with every section", d["supported"] and {"cpu", "memory", "disk", "chats", "dev_servers", "apps", "at"} <= set(d), list(d))
    check("CPU busy is a percentage and the core count is this machine's", 0 <= c["busy_pct"] <= 100 and c["cores"] == os.cpu_count() and len(c["load"]) == 3, c)
    check("memory adds up and fits in the machine", m["used"] == m["app"] + m["wired"] + m["compressed"] and 0 < m["used"] <= m["total"] and m["swap_used"] <= m["swap_total"], m)
    check("pressure is one of the kernel's three levels", m["pressure"] in ("normal", "warn", "critical"), m["pressure"])
    check("disk free is within the disk", 0 < k["free"] <= k["total"], k)
    check("this process's own memory is the kernel's figure for it (more than 5 MB, less than 2 GB)", 5 << 20 < sysstat.footprint(os.getpid()) < 2 * GB, sysstat.footprint(os.getpid()))
    check("a process we may not read gives None", sysstat.footprint(1) is None)
    check("the biggest apps are listed biggest first", [a["mem"] for a in d["apps"]] == sorted((a["mem"] for a in d["apps"]), reverse=True) and d["apps"][0]["mem"] > 0, d["apps"][:2])
    check("what this process spawned counts as its dev servers (nothing, here)", d["dev_servers"] == {"mem": 0, "procs": 0}, d["dev_servers"])
    t0 = time.monotonic(); again = api.system(); cached = time.monotonic() - t0
    check("a second poll within a few seconds reuses the measurement", again is d and cached < 0.01, f"first {first:.3f}s, second {cached:.4f}s")
    check("one measurement takes well under a second", first < 1.0, first)

print(("\nALL PASS" if not fails else f"\n{len(fails)} FAILED: {fails}"), flush=True)
sys.exit(1 if fails else 0)
