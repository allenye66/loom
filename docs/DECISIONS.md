# loom — Design Decisions

Why loom is the way it is. Read before reversing a direction. Newest context at
the bottom of each entry. (Dates are when decided.)

## D1 — Build strategy: hybrid, then a full client (2026-05-31)
Started as "adopt an existing session tool (Conductor/Claude Squad/native CC
worktrees) + build only the env-orchestrator." Evolved: the user wanted
loom to **fully replace the Claude Code terminal UI**, so loom now also includes
its own in-browser Claude client (live chat). The worktree/test orchestration and
the chat client are the two pillars.
**Why:** the session layer is commodity, but a clean web chat that's unified with
worktrees + history is the differentiator the user actually wanted.

## D2 — Database: shared dev RDS only (2026-05-31)
Worktree tasks all point at the **one shared dev RDS**; no per-worktree DBs.
**Why:** the user primarily wants to see real data; cloning/seeding per-branch DBs
isn't worth the infra. **Accepted risk:** concurrent destructive testing shares
data; a human-run migration is global. Tests are unaffected (they use Docker PG
`:7432`, not the RDS), so per-worktree **test** isolation is still in scope.

## D3 — Interface: web dashboard first (2026-05-31)
A FastAPI + React dashboard, not a CLI/TUI. The Typer CLI exists underneath.

## D4 — First milestone: test isolation (2026-05-31)
Phase-1 = worktrees + isolated test runs (so `/address-comments` etc. run across
PRs). Isolation via a **serialize file-lock** by default (works today, no target-repo
change); `db-suffix`/`db-port` modes need the test suite to read the injected env var.

## D5 — Chat manager = read-only index + local overlay (2026-05-31)
loom never edits Claude's transcripts. It indexes `~/.claude/projects/**` and
keeps user state (star/archive/hide/name/tags/description) in `~/.loom/chats.json`.
Delete = soft-trash. Search depth = metadata + prompts. Replaces `/resume` +
`/find-session`. See `SESSIONS_DESIGN.md`.

## D6 — Live chat via the Python Claude Agent SDK (2026-06-04)
Considered three routes for the in-browser client:
- **Embedded PTY terminal** (xterm.js) — fast, full-fidelity, but "a terminal in a
  tab," not clean. Rejected as the primary.
- **Remote Control** (`claude remote-control`) — **rejected**: it's a closed relay
  to Anthropic's *own* clients (claude.ai/code, mobile), exposes no local API.
- **Python Agent SDK** (`claude-agent-sdk`) — **chosen**: in-process streaming
  (`include_partial_messages`), `cwd`=worktree, `resume`, and a `can_use_tool`
  callback for in-UI approvals. Sessions persist to `~/.claude` → unified with the
  chat manager. Facts in `CLAUDE_AGENT_SDK_NOTES.md`.

## D7 — Tool permissions: mirror the terminal; special-case AskUserQuestion (2026-06-04)
Read-only tools (`Read/Grep/Glob/LS/NotebookRead`) auto-allow; everything else
routes through `can_use_tool` → an in-UI Allow/Deny. `AskUserQuestion` is always
allowed and rendered as a real question card (returns `{questions, answers}`).
**Gotcha discovered:** the Python `can_use_tool` callback only fires with a
`PreToolUse` keepalive hook; and a `claude` spawned *inside another Claude Code
session* inherits env that auto-approves. So run loom from a plain terminal.
**Open:** a `plan`/read-only permission-mode toggle is still TODO.

## D8 — Sessions run at effort="max" (2026-06-04)
`ClaudeAgentOptions.effort` defaults to `None` (SDK default, not max), so loom sets
`effort="max"` explicitly (overridable per session via the `start` message).
**2026-11-01:** terminal launches now default to `xhigh` (claude `--effort xhigh`, grok
`--effort xhigh`, codex `model_reasoning_effort="xhigh"`) — Allen's preference over max.

## D9 — Assistant messages render as markdown (2026-06-04)
react-markdown + remark-gfm + rehype-highlight. Raw text read as broken.

## D10 — Resume renders transcript history (2026-06-04)
SDK `resume` loads context but does **not** re-emit prior messages. So loom
reconstructs the transcript (`sessions.get_transcript`) and seeds it before the
live stream continues — otherwise a resumed chat looked empty / "lost."

## D11 — Sessions move server-side (decided 2026-06-04, in progress)
The WS currently owns the SDK session, so refresh/close kills the agent and only
one chat is viewable. Decision: make sessions **server-side persistent** (a
registry that keeps `ClaudeSDKClient`s alive, buffers events, tracks status), with
the WS as an attach/detach viewer. Unlocks refresh-safety, multi-chat sidebar +
"needs you" status, and URL deep-links. See `ARCHITECTURE.md` § Roadmap.

## D12 — In-browser client = the real terminal, not the SDK chat (2026-06-20)
The structured **Agent-SDK chat** (D6–D11: `core/chat_sessions.py` + a React
`ChatView`/`useChat` that reimplemented Claude Code's UI from SDK events) was
**removed** in favor of terminal mode alone — the *actual* `claude` TUI hosted in a
server-side tmux session and bridged to xterm.js (`core/terminals.py`).
**Why:** the real TUI gets every slash command / permission prompt / feature for free
(zero reimplementation) and survives loom restarts via tmux, whereas the SDK chat was
a large surface that always lagged the CLI. The chat **manager** (`sessions.py`,
read-only index + overlay) and the worktree/test core are unchanged. Supersedes D6–D11.

## D13 — Terminal host: pty daemon by default; tmux demoted to fallback (2026-07-07)
The tmux-hosted terminal garbled text on scroll / wrap / resize: tmux enters the
**alternate screen** on attach, so xterm never owns scrollback, and three emulators
(Ink, tmux, xterm) each track width and desync. New default host is a small detached
**`pty_server` daemon** (`core/pty_server.py`, stdlib-only, AF_UNIX socket) running
claude's **inline** renderer — xterm owns a real scrollback (smooth wheel scroll,
drag-select/copy), and the daemon provides the same restart-persistence tmux did
(that was tmux's only real job). Non-obvious load-bearing pieces: alt-screen
filtering of the replay ring, DA1/DA2 query interception, settle-aware snapshots
(bracketed to the browser as `snapshot-start/end`; the client resets + applies
atomically), and partial-frame reassembly on the socket. tmux stays as a per-chat
fallback (`terminal_backend` overlay field; switch = kill + `--resume`) and for
native `tmux attach`; pre-existing live tmux chats stay tmux until switched, so one
session id never runs two claudes. Remove tmux once pty is proven.

## D14 — Dev stacks are reaped when their chat is done (2026-07-08)
Archiving a chat now stops its task's dev stack (`PATCH /chats` → `monitor.stop_for_archived_chat`),
and a **reaper** pass in `core/monitor.py` (startup + every 10 min) stops any task holding services
that has no live terminal session and whose chat is archived — or whose worktree has had no chat
activity for 12h (`LOOM_REAP=0` to disable, `LOOM_REAP_IDLE_HOURS` to tune). **Why:** nothing ever
stopped a stack except the explicit stop button and worktree deletion, so archived/abandoned tasks
kept Django+Vite running for weeks — ~37 leaked stacks (on top of a health-probe restart loop)
exhausted 48 GB RAM + swap into a machine-wide OOM (2026-07-07). A reaped task lands on state
`stopped` like a user stop, so the supervisor won't resurrect it; reopening the chat needs a manual
start from the task card. Teardown safety: `stop_task` now group-kills only pids spawned by THIS
loom process (`process.spawned_this_run`) — a pid recorded by an earlier run may have been *reused*
by an unrelated process — and otherwise tears down by current port listeners, the same
current-state-not-remembered-pid policy `start_task` already used.

## D15 — Supervisor probes tolerate busy servers; vite caches are per-worktree (2026-07-08)
Two amplifiers behind the 121 GB vite-cache / OOM incident. (1) The supervisor treated one missed
1s health probe as "down" and killed the service — but a busy-but-alive vite (mid dep-optimization,
or a loaded machine) routinely misses 1s, so healthy servers were killed in a loop (4k+ restarts
per task), each kill stranding a `deps_temp_*` staging dir in the cache. Now: 5s probe timeout +
`_DOWN_STREAK` consecutive failed sweeps (~45s) before a restart; a crashed port still refuses
instantly and comes back within ~1 min. (2) Kalendir worktrees symlink `node_modules` to the main
checkout, so every worktree's vite shared ONE `node_modules/.vite` — concurrent servers clobbered
each other's dep cache (stale-chunk Lazy/Suspense errors), and Kalendir's config also set
`optimizeDeps.force` for all of development (full ~1 GB esbuild re-scan on every start). Fix lives
mostly repo-side (that's the right layer — loom stays generic): `vite.config.ts` honors
`VITE_CACHE_DIR`, `.loom.yaml` points it at `~/.loom/cache/{slug}/vite` and its start command
sweeps stale `deps_temp_*` (age-gated) from the shared cache for branches that predate the hook.
loom's part: `remove_task` wipes `~/.loom/cache/<task_id>/`, so per-task caches die with the task.

## D16 — Transcripts are sacred: overlay-only trash, and loom never forwards /clear (2026-07-09)
Five /clears silently executed against a live session via a stale-rendering tab whose INPUT
path was still alive (the nastiest freeze variant), each spawning a junk "<local-command-
caveat…" chat: /clear hops to a NEW session id whose transcript starts with the local-command
marker, and the indexer leaked that into first_prompt. Three rules now hold: (1) `trash_chat`
sets an overlay flag ONLY — loom never moves/deletes/modifies anything under
~/.claude/projects (the old behavior moved the jsonl to ~/.loom/trash; restore keeps a legacy
path for files already there). (2) The terminal input funnel (`_SessionBase.write` →
`_guard_input`) swallows the Enter that would submit `/clear` — exact-line match tracked from
the keystroke stream incl. backspace edits and bracketed paste; unknown composer states
(cursor keys / history recall) fail OPEN so real work is never false-blocked; a BEL beeps the
terminal instead. Native `tmux attach` / `⧉ terminal` bypass loom and are out of scope.
(3) The indexer skips local-command noise when deriving first_prompt, so command-headed
sessions can never render as junk chats again.

## D17 — Codex support: bind the native session id post-launch, never pre-mint it (2026-10-02)
Codex CLI (verified on 0.160.0) has no `--session-id`: it mints its own uuid at launch and
only `codex resume <uuid>` reattaches it. So the claude/grok invariant "loom chat id == agent
session id" can't hold. Rather than re-keying live chats (which would break the pty/tmux
session keyed on chat id, WS attaches, and `?chat=` deep links mid-flight), the loom chat id
stays authoritative and the native id is **bound** into the chat overlay as
`agent_session_id`, discovered two ways (first one wins, claim-once):
1. **notify hook** (exact): loom passes `-c notify=["~/.loom/codex-notify.sh"]`; codex invokes
   it on agent-turn-complete / approval-requested / async-question with a JSON arg carrying
   `thread-id`. The env-guarded script (`LOOM_CODEX_NOTIFY_FILE`) drops that JSON per chat;
   it also touches `LOOM_NEEDS_MARK` — codex's analogue of claude's Stop/Notification hooks
   for the sidebar "needs you" dot (cleared from the input stream on real typing, since codex
   has no UserPromptSubmit equivalent).
2. **rollout cwd-scan** (early/fallback): `~/.codex/sessions/YYYY/MM/DD/rollout-*-<uuid>.jsonl`
   first line is `session_meta` with `cwd` — and worktree↔chat is strict 1:1, so the newest
   unclaimed rollout in the chat's worktree is this chat's. A fresh launch's watcher
   (`_codex_bind_watch`, 15 min) only scans rollouts written since open; the pre-launch
   recovery path (lost binding) takes the worktree's newest.
**Sub-agent rollouts are not chats**: codex multi-agent v2 gives every spawned sub-agent its
own rollout file in the same store (session_meta: `thread_source:"subagent"` +
`parent_thread_id`) — in the parent's cwd, i.e. the chat's worktree — and refuses to resume
one directly ("resume the parent first", -32600). The indexer flags them (`subagent`),
list_chats drops them, and the bind scan skips them (else a fresh chat's watcher could claim
its own session's sub-agent thread). Found live 2026-10-02: a resumed worktree session
spawned a review sub-agent whose rollout surfaced as a ghost bare-uuid chat.
The indexer re-keys claimed codex rows to their loom chat id (and titles them from codex's
own `session_index.jsonl` thread names); unclaimed rollouts surface under their native uuid,
so externally-created codex sessions list/resume like claude ones. The binding doubles as an
**adoption** mechanism: writing `agent` + `agent_session_id` into any task's chat overlay
pulls a natively-started session into that task — the chat resolver treats the `task.chat_id`
link as authoritative over transcript-cwd inference and homes the chat in the task's worktree
(sidebar, terminal cwd, dev stack). First used 2026-10-02 to adopt two codex chats started in
`~` into kalendir worktree tasks. Codex writes no rollout
until the first prompt (verified) — same pending-row UX as claude. Zero-content rollouts that
no loom chat opened are hidden as junk (codex writes env-wrapper records even for untyped
sessions). Launch flags mirror the claude posture: `model_reasoning_effort="xhigh"` (≈
`--effort xhigh`), `--dangerously-bypass-approvals-and-sandbox` (≈ `bypassPermissions`, D-adj
to taste: `-s workspace-write -a on-request`), `--search`, `--no-alt-screen` on the pty host.

## D18 — Status briefs: loom summarizes the transcript; the agent doesn't self-report (2026-10-11)
Problem: you give a worktree agent freedom, it runs for hours, and you lose the high-level
picture. Per-tool-call "now" lines don't help at hour three. Asking the agent to keep a
progress file was rejected: it costs tool calls, and it goes stale exactly when the agent is
deep in a long run. Instead loom reads the transcript (already the source of truth, D16) and
has **Haiku** write a brief: goal as it stands now, status, working vs idle time, phase
timeline, decisions attributed you/agent, unasked work, needs-you.
- **Input matters more than the model.** Prototype on real sessions found each of these made
  the brief wrong until fixed: mid-turn messages are `queued_command` attachments (not user
  records); AskUserQuestion answers are tool_results; `isMeta` records are harness noise
  (except cross-session handoffs); idle time must be **computed** from timestamps (a 2h48m
  outage after an API error was described as "testing" until gap markers were injected).
  Tool outputs are dropped, so the prompt forbids numbers not in the text.
- **Transport:** headless `claude -p --model haiku` on the user's own login (no API key;
  counts toward plan usage) with `--no-session-persistence` (no transcript for the chat index
  to adopt), `--setting-sources ""`, `--tools ""`, `--json-schema` for a structured brief.
- **Cost:** measured 1.5¢ list price for a 9 h session (~65k tokens in, ~25 s); 0.6¢ for 70
  min. One-shot over the whole compressed timeline (capped ~180k chars: tool lines dropped
  oldest-first) — no incremental folding, so no error accumulation.
- **Refresh only while watched:** the panel's polls pass `auto`; the server regenerates when
  the transcript grew and the turn ended (needs-you marker newer than the brief) or 10 min
  passed. Closed panels read the cache only.
Claude transcripts only for now; codex/grok need their own timeline builders.

## D19 — A chat's PRs are the ones it created, proven by GitHub's createdAt (2026-10-16)
Claude's `pr-link` records were the only PR source, and they're a "current PR" pointer, not
a ledger: one script that opened #2006 and #2007 got a pr-link for #2006 only. Scanning the
transcript for any PR URL would fix that but also register every old link the user pastes or
the agent looks up. The rule instead: **a PR belongs to a chat iff its URL appeared on the
agent's side (tool output, task notification, subagent transcript, pr-link — never user text)
AND GitHub's `createdAt` falls inside a window when one of the chat's tool calls was running**
(±2 min). Background calls stay open until their `<task-notification>` (it names the
tool-use-id). The parsers store sightings + merged windows in the index (`pr_seen`,
`tool_windows`; windows kept only when something was sighted); `github.created_prs` checks
them with one cached GraphQL call per repo (`~/.loom/pr_created.json` — createdAt is
immutable). Over all local chats: 565 sightings → 448 PRs. The 21 pr-link PRs this drops were
all created before the chat or by someone else while it was idle (a chat that picked up an
existing PR). For those, `+ pr` pins one (`prs_pinned`), and × hides a wrong one (`prs_hidden`).
Offline (gh can't answer), pr-link PRs are still trusted. Grok: no tool output seen yet to parse.

## D20 — loom is self-aware: agents drive loom through the `loom chats` CLI (2026-11-06)
Goal: tell the agent in any chat "close and archive these", "hand this off to a new loom
session", "break down every active chat in category X" — loom as a tool the agents use, not
only a UI around them. Decisions:
- **Interface = a CLI + a system-prompt note, not MCP.** `loom chats ls|show|brief|archive|
  unarchive|close|star|rename|categorize|spawn|send|open`, `loom categories ls|add|rm|rename`,
  `loom whoami` (`loom/harness.py`). It works the same in claude, grok and codex (all have a
  shell), from a Claude outside loom, and by hand. Every chat gets a short `<loom-harness>` note
  (`runtime.HARNESS_NOTE`, appended to the worktree note) plus `LOOM_CHAT_ID` (who `self` is),
  `LOOM_API_URL` (set by `loom serve`, so a chat reaches the server that launched it) and loom's
  venv bin on PATH. An MCP wrapper can come later if typed tools are wanted.
- **The CLI is a thin HTTP client of the running server**, never the JSON files: the server owns
  the live agent processes, and one writer avoids racing the dashboard. Output is plain text
  (chat titles contain `[brackets]` that rich would eat as markup), `--json` for scripting,
  `ls --ids | xargs …` for bulk. Chat refs: id, unique prefix, name, branch, task, or `self`.
- **Project-scoped by default.** The user runs several projects at once, and "archive all the
  idle chats" said inside a Payments-repo chat means that project's chats. So `ls`, `spawn` and
  `categories` default to the caller chat's project (else the repo containing the cwd; `spawn`
  with neither asks which). `--project NAME` picks another, `-A` means every project, and
  `loom projects` lists them. Chat refs resolve across projects (an id names one chat
  anywhere); categories stay per project, so filing a chat uses its own project's categories.
- **A spawned chat matches its spawner's model and effort** unless told otherwise (`--model`,
  `--effort`). "Match" means what the spawner is running *now*, read from its own session files
  (`agents.live_settings`: claude transcript `requestedModel` + `effort` on each assistant
  record, so a mid-chat `/model` counts; grok `summary.json`; codex `turn_context`, unverified),
  else its pin, else the CLI's default model and xhigh. The model carries over only to the same
  CLI (model names don't cross CLIs); the effort carries over when the new CLI has that level.
  The result is **pinned** in the new chat's overlay (`model`, `effort`) and passed on every
  launch, resume included, so it never silently drifts to a different global default. Chats
  without a pin launch exactly as before. Efforts are validated per CLI (400 before any worktree
  is made); models aren't (no list exists) — claude only rejects a bad one on its first request,
  so spawn watches for that error and reports it.
- **Categories moved server-side** (`~/.loom/categories.json`, `core/categories.py`). They lived
  in localStorage, invisible to any agent. The dashboard store keeps its API (optimistic update →
  adopt the server's response, 4 s poll so agent edits appear), imports a browser's legacy
  localStorage categories once (idempotent merge: missing ids appended, a chat's assignment only
  if the server has none; the old key is left as a backup), and shows the legacy ones read-only
  if the server is older than the dashboard (rebuilt, not yet restarted).
- **Archive stops the agent.** Archiving already stopped the dev stack and freed ports; the agent
  process kept running behind an archived chat. Now `PATCH archived:true` also closes it (the
  sidebar ⊘ too) — except when the caller is that chat itself (`X-Loom-Chat` header), which would
  kill the turn asking. `close` = stop the agent but stay active. Transcripts stay (D16); reopening
  or `send` resumes. Open tabs get `{type:"exit"}` ("exited — close and reopen").
- **Headless start.** A chat's agent used to start only when a browser attached. `start_chat`
  launches it with no subscriber; `spawn` = `create_task` + category + `start_chat`. The first
  message rides as the CLI's trailing positional prompt (claude `[prompt]`, grok `[PROMPT]`,
  codex `[PROMPT]`; brand-new sessions only) — no typing into a TUI that's still booting. Verified:
  a headless claude answers in ~5 s, and opening it later in the browser shows the full exchange.
- **`send` types through the normal input funnel** (bracketed paste so multi-line stays one
  message, 0.3 s, then Enter), so the /clear guard still applies and a busy agent queues it. A
  stopped chat is resumed first (wait until its output goes quiet). It refuses (409) to splice into
  someone's draft: the composer line is known non-empty, or unknown (cursor keys since the last
  submit) within 2 min of real keystrokes. Testing this found that **focus reports (`ESC[I`/`ESC[O`,
  sent on every click into the terminal) tainted the line tracker** — the /clear guard (D16)
  failed open from the first click. They're now transparent, like mouse reports.
- **Claude's folder-trust prompt is reported, never answered.** A repo Claude has never trusted (a
  worktree inherits its main repo's trust) opens on "Is this a project you trust?", defaulting to
  "No, exit"; a headless first message waits behind it. `waiting_on()` spots it in the output tail,
  `spawn` warns, `ls`/`show` say `blocked`, and `send` refuses (its Enter would pick "No, exit").
  Answering a security prompt for the user is not loom's call. (In the browser the prompt can paint
  blank until you click into the pane — the focus report makes claude redraw it.)
- Guard rails: an agent can't `close` or `send` to itself without `--force`; bulk verbs take
  `--dry-run`; the note says "only act on other chats when the user asks"; spawned chats record
  `spawned_by` (shown by `show`).

## D21 — Archive / delete answer at once; the slow part runs after the reply (2026-11-17)

Archiving a chat with a live agent took ~5 s (measured 5.2 s ×3): `PATCH /chats` waited for
`terminals.close_chat` — the pty daemon SIGTERMs its child and waits for it to exit, and on macOS
a `claude` can sit in the exit state for a long time — then the dev-stack stop and port release.
Deleting a 30k-file worktree took ~1.9 s (real ones with `node_modules` far more). Now:
- **Server.** `PATCH /chats` replies right after the overlay write (~2 ms); stop-agent / stop-dev-stack /
  release-ports (and, on unarchive, re-allocate-ports) run in `_archive_followup`, one chat's
  follow-ups strictly in request order, each acting on the chat's *current* archived flag — so
  archive→unarchive in quick succession ends unarchived with ports, however they interleave.
  Failures are logged (`[loom archive] …`), never raised. `terminals.close_chat` is now joinable
  (`_closing`) and `open_terminal` / `start_chat` wait out an in-flight close: the dying daemon's
  last act is unlinking its socket files, which would otherwise delete a re-opened chat's new ones.
  `DELETE /tasks/{id}?force=true` is split (`manager.detach_task` — registry, instant — then
  `finish_removal` — stop stack, rm caches + worktree — in the background; a force removal never
  failed anyway); re-creating the same branch meanwhile is refused until it finishes. A plain
  (non-force) delete stays synchronous, since it can be refused. A crash between the two halves
  leaves an orphan worktree directory, not a half-registered task.
- **Client.** Archive / unarchive / delete-worktree update the cached lists optimistically and roll
  back with an inline error if the request fails (`useChatActions().patch`, `useTaskActions().remove`).
- **Creating a chat** shows a placeholder sidebar row + a "creating…" pane from submit, then the
  terminal pane's own "starting <agent>…" until the first output. The real row only appears once an
  agent attaches (`opened_at`), so the placeholder stays until then.
- D20's semantics are unchanged: archiving still stops the agent (never the caller's own) and the
  dev stack — just not on the request path.

## D22 — Category message boards, per-message context injection, `@@` mentions (2026-11-17)
**Update (11-18): boards are opt-in.** A category's board is **off by default**; the user turns it on
(the ▤ on the category header → "enable message board"; or `loom board enable --category X` in their
own shell). Only the user can: a request carrying an agent's `X-Loom-Chat` gets 403, and `loom board
enable` refuses inside a chat. There is no off switch for now. While off, `post`/`read`/`wait` answer
with what to do ("only the user can turn it on… message chats with `loom chats send`"), a categorised
chat still gets its roster ("this category has no message board — the user can enable one"), and
`loom whoami` says `board: off`. Switching it on re-sends the roster block ("the user just ENABLED
this category's board") on each chat's next message, so every chat learns the state without being
nudged; `whoami` / `board ls` always show it. The flag lives in `loom.db` (`board_settings`).
Goal: let the chats in one category work *together* — try three designs then reconvene; an
orchestrator spawns QA chats and collects their reports — without the user pasting chat URLs
between them. Decisions:
- **A board per category, in SQLite.** `loom board post|read|wait|ls` + a dashboard modal. Posts are
  an append-only log with per-reader read cursors (`core/board.py`, `loom.db`, WAL). SQLite rather
  than another JSON file because `seq` assignment and cursor moves are single transactions (verified
  with 8 threads / 6 processes posting at once: no lost or duplicate seq), "posts since N" is an
  index lookup, and it is the natural home for shared state that agents and the dashboard both
  write. Existing JSON state (`chats.json`, `categories.json`, `registry.json`) is *not* migrated:
  it has one writer (the server) and works. Chats outside any category have no board — every
  existing workflow is unchanged. The user's notes/chat order still live in the browser's
  localStorage; moving them server-side (so agents can read them) is a separate job.
- **Context arrives per message, not in the system prompt.** A `UserPromptSubmit` hook (a tiny
  `curl`, not the Python CLI — startup would add ~250 ms to every message) POSTs claude's hook
  JSON to `/api/chats/{id}/prompt-context`; the answer is attached to that turn, or nothing.
  Returned only when there is something to say: the category roster (first message of a Claude
  session, again only if the roster changes), unread board posts (then marked read), and resolved
  `@mentions`. A chat with nothing new — and every uncategorised chat — adds **zero tokens**.
  Baking the category and siblings into the system prompt was rejected: it goes stale the moment
  the user drags a chat to another category. Only claude has this hook; grok/codex get the harness
  note and resolve `@name` through the CLI (`loom chats show @name`).
- **Update (11-19): `#` is the primary mention trigger; `@@` still works.** Probed against a real
  claude 2.1.328 TUI: `@` makes claude draw its big file picker (MCP resources included), and `@@`'s
  take-back Backspace then tears it down — a visible flicker, which is why `@@` felt unreliable. Claude
  does nothing with `#` (no memory mode in this version), so `#` at the start of a word is *swallowed*
  and opens loom's picker with nothing to undo. Real uses of `#` stay typeable: Space on an empty query
  types `# ` (heading), `##` types `##`, and `#123` / `#foo` with no match commit literally on
  Space/Enter/punctuation; mid-word `#` (`C#`) never triggers. Verified in the real TUI via the browser.
- **`@@` triggers the mention picker** (claude's own `@` is its file picker). The first `@` has
  reached the TUI before the second arrives, so the picker sends a Backspace to take it back out,
  swallows keystrokes while open, and pastes `@chat-slug ` (bracketed, so claude's picker doesn't
  open on it). The visible text stays a plain `@name`; the hook resolves it server-side — slug of
  the chat's name, then id prefix, then a unique slug prefix, same-category first, and only chats
  that exist (so `@README.md` is left alone). Escape hatches: Esc cancels, Backspace on an empty
  query leaves one `@`, Space on an empty query types a literal `@@ `. Mid-word `@@` never triggers.
- **Nudges push, the hook delivers.** `loom board post --to <chat>` types a one-line heads-up into
  a *running* target (never launches a stopped chat; refuses over an unsent draft; ≤5 per
  author→target per minute so two agents can't ping-pong forever). The content isn't repeated in
  the nudge: the target's hook attaches the unread posts to that very message.
  **Update (11-22): tagging `@chat-name` in the post text nudges exactly like `--to`** (server-side, any author —
  agents and the dashboard alike): the tagged chat is nudged and the post is addressed to it ("→ you" in its digest).
  Only the category's own members can be tagged (they're the ones who can read the board), never yourself; an `@token`
  that matches nobody (a typo, an `@decorator` in a snippet) is reported back to the poster instead of failing silently.
  A *stopped* chat still isn't launched unless the poster passes `--wake` (the user closed it). Verified with real
  agents: a lead tagged `@worker-b` with no `--to`, the nudge reached worker-b's input, it answered on the board.
- **Measured** (real agents in an isolated loom; 3 workers + a coordinator implementing `slugify`
  three ways; board vs `loom chats send`; n=2 per arm, so *indicative, not significant*): both
  mechanisms delivered 3/3 reports with verbatim-correct tables and picked the true winner every
  time; wall clock ≈ equal (96 s vs 91 s); the coordinator made 4.0 vs 7.5 API calls and re-read about
  half the cached tokens (178k vs 364k, means) in the board arm (it blocks on `wait -n 3` instead of
  taking a new turn per message). The overhead the board adds: ~150 tokens of static harness note per chat, one
  ~110–180-token roster block per chat session, ~13 ms (`curl`) + 5–35 ms (server) per message.
  The board's real advantages here are structural (a durable, human-readable record; broadcast;
  late joiners; no input-box collisions), not raw speed on a one-shot task.
- **Trust boundary:** a board post is text from a peer agent, injected into another agent's
  context — the same boundary `loom chats send` already crosses. Posts are labelled by author and
  nothing in the digest is phrased as an instruction; treat the board like any other tool output.

## D23 — A chat follows its conversation when claude gives it a different session id (2026-11-18)
Problem: loom keys everything it owns by the chat id it launches claude with (`--session-id`): the
terminal socket, the hooks, `$LOOM_CHAT_ID`, categories, the board. Claude 2.1.x's background daemon can
hand a chat a pre-warmed session instead (`claimed-spare` in `~/.claude/daemon.log`), so the transcript
is named by *another* id. Loom then saw "no transcript" for its own id, showed a blank duplicate row,
launched an empty claude on an old link, lost the chat's category/board, and `--resume <real id>`
was refused while the daemon still hosted the session. Fix = the pattern codex already used (D17):
- **Bind, then re-key.** `agent_session_id` (overlay) names the real session; `build_index` presents
  that transcript's row under the loom chat id, so the sidebar, categories, board, terminal, deep links
  and `self` agree with no alias handling. On the first bind, the session row's own overlay (name, star,
  archive, tags) and category are adopted by the loom id. Resume uses `--resume <agent_session_id>`.
- **Detection (both exact, neither a guess).** (1) The `UserPromptSubmit` hook receives claude's real
  `session_id` with every message; if it isn't the chat's id, `sessions.bind_session` binds it. (2) For
  chats that diverged before this (or while the hook was absent), `repair_binding` finds the transcript
  in the chat's worktree that contains loom's own hook command for it (`needs/<chat id>` — loom bakes
  it into every session it launches; a session someone ran by hand never has it). Runs at server start,
  about once a minute, when a diverged chat is opened by id, and just before launching a claude chat
  that isn't running — so it resumes instead of starting blank. Negative scans are memoised.
- **Never rebound** when the chat has a transcript under its own id (a `/clear` continuation stays its
  own row) or the session already belongs to another chat. Old links/notes keyed by the session id
  still resolve (`canonical_id`; `GET /api/chats/{id}` returns the loom id the dashboard adopts).
- **Background-hosted sessions.** Before launching, if claude's daemon roster hosts the session,
  `agents.ensure_not_in_background` runs `claude agents --json`: idle + done → `claude stop` (the
  conversation is kept) and resume; busy → `SessionBusy` with how to attach/stop, never interrupting work.
  Cost when the daemon isn't involved: one small file read.
- Verified with real claude: a conversation run under a different session id, then asked by its loom
  id — resumed (`--resume <real id>`, the agent remembered a secret word) via both detection paths, and
  a real `claude --bg` session was stopped and resumed. Your actual affected chat is found in 4 ms.

## D24 — The attention layer: lifecycle events, notifications with per-chat mute, conflict radar (2026-11-19)
Goal: cut the human's attention cost across dozens of chats (the research round's top asks). Decisions:
- **Exact agent state from the agent's own hooks.** Claude `Stop` / `Notification` / `SessionStart` /
  `SessionEnd` (plus `UserPromptSubmit`, already posted for the context hook) POST to
  `/api/chats/{id}/event` → `chat_events` in `loom.db` (`core/events.py`, 300 newest per chat). `/api/terminals`
  gains `turn` (running | waiting | idle | ended) + `turn_since` — exact, survives loom restarts, and unlike
  `idle_sec` is not inferred from output silence. The `needs/<id>` marker files stay (they also serve
  grok/codex, which have no such hooks). The event hook discards curl's output (a SessionStart hook's stdout
  is injected into the conversation); verified against real claude that the extra hook events are accepted.
- **Desktop notifications, per-chat mute.** *(Superseded by D28: notifications are now explicit, pushed by the
  agent — not inferred from "the turn ended". The mute flag and the `(N) loom` tab badge remain.)* The first version fired on every
  `Stop` / `Notification` hook event, which cannot tell "done" from "I need your decision".
- **Conflict radar, scoped to a category.** *(Reworked by D28: PR-based, and invisible to the user.)* The first version
  showed a ⚠ badge/modal for any two chats changing the same files — noise for independent chats.
- **`⌘Z` / `Ctrl+Z` undo the input box.** Claude's input has its own undo on Ctrl+_ (word-granular; it
  restores Backspace-deleted text; no redo; its first step is sometimes a no-op) and a kill-ring (Ctrl+Y
  restores text removed with Ctrl+U/W). The terminal maps ⌘Z to Ctrl+_, retrying once if the screen didn't
  change, instead of reimplementing an undo model. Ctrl+Z is mapped too, since forwarding it would SUSPEND
  the agent. Verified in the real TUI.

## D25 — The API only answers this machine's own pages and tools (2026-11-19)
Problem: CORS was `*` and nothing checked `Host`/`Origin` on REST or the terminal WebSocket, while the API
can type into agents that run with bypassed permissions (`/chats/{id}/send`, `/api/ws/term`, `/shell`).
Verified against the live server: a page on another origin read 3 projects / 260 chat records. Loopback
binding only keeps *other machines* out — the user's own browser will call it for any site it has open.
- `server/guard.py`, a pure-ASGI middleware outside CORS (so it covers WebSocket handshakes and a refused
  request gets no CORS headers): **Host** must be a loopback name (kills DNS rebinding — the browser's
  Host mirrors the attacker's domain) and, if the browser sent an **Origin**, it must be a loopback origin
  on any port (the dashboard, `vite` dev servers, per-worktree frontends). `Origin: null` and foreign
  sites get 403 / WS close 1008. CORS now echoes only loopback origins (`allow_origin_regex`), never `*`.
- Requests with no Origin (the `loom` CLI, `curl`, the agents' hooks) are unaffected — they aren't browsers.
- Off when loom is bound to a non-loopback address (`loom serve --host 0.0.0.0` — you chose the network);
  `LOOM_ALLOWED_HOSTS=a.ts.net,…` adds names deliberately (e.g. reaching loom over Tailscale on loopback).
- **Known gap:** a page served from *another localhost port* is a loopback origin and still allowed — one
  of your own dev servers with an XSS hole or a malicious dependency can still read/drive loom. Closing it
  needs a secret shared by the dashboard and the CLI/hooks (a per-install token in `~/.loom`, sent as a
  header, injected into agents' env); deliberately not done yet — it touches every client.
- Verified in a real browser: a page on a foreign origin can neither read the API nor open the WebSocket
  (403 in the server log, nothing reached an agent); the dashboard works on `localhost` and `127.0.0.1`.

## D26 — Projects can be hidden (reversible), not deleted (2026-11-19)
Want: take a repo out of the way (finished project, accidental add) without losing anything.
- **A `hidden` flag on the project's entry in `repos.json`** (`repos.set_hidden`, `PATCH /api/repos/{name}`
  `{hidden}`; `GET /repos` omits hidden ones unless `include_hidden=true`). Nothing is deleted or stopped:
  worktrees, tasks, chats and running agents are untouched, and internal callers (`sessions` resolving a
  chat's repo from its cwd, spawning into a project, the harness's cwd→project lookup) still see every
  project — so a hidden project's agents keep working and `loom chats …` still resolves from inside it.
- **Out of sight and quiet.** Hidden projects' chats are left out of the sidebar, ⌘K, the `(N) loom` tab
  badge and desktop notifications (a notification for a chat you can't see would be a dead end).
- **UI:** the project menu's hover eye-slash hides instantly with an **undo** toast (no confirm dialog —
  it's reversible); a "hidden (N)" list in the same menu has "show". Hiding the active project falls back
  to the next one; with all hidden the sidebar shows "no project" and the menu keeps the restore list.
  Re-adding a hidden project (`+ add project…`, `loom repo-add`) also un-hides it. CLI: `loom repo-hide /
  repo-unhide <name>`, `loom projects [--hidden]`.
- Not built: truly forgetting a project (deleting its entry / tasks) — hide covers "get it out of my way"
  and can't lose work.

## D27 — An agent can find the chat that wrote a PR, and ask it (2026-11-20)
Want: an agent that must build on / review / debug someone else's PR sometimes needs the *why* the diff
and PR text don't carry — the agent that wrote it has it. Chat → PRs already existed (`/chats/{id}/prs`,
D19); nothing went the other way and nothing let an agent use it.
- **`core/prlink.py` (PR → chat), `GET /prs/chats?ref=`**: a chat is tied to a PR by `created` (its transcript
  shows it opening it, confirmed against GitHub's createdAt — D19), `pinned` (the user attached it) or
  `branch` (the PR's head branch is its task branch — catches PRs opened by hand / by a chat whose
  transcript lost it). Strongest first; a chip the user removed stays removed; only loom task chats.
  `github.pr_status` now carries the head `branch`; `github.parse_pr_ref` takes a URL, `owner/repo#N`, or a
  bare number (resolved against the caller's repo).
- **Harness:** `loom chats pr <ref>` (who wrote it + their status + next steps) and `loom chats ask <id>
  "<question>"` (sends the question, blocks until that agent's turn ends, prints its reply; `--wait` ≤ 100 s
  a call, exit 3 + "read it later" on timeout; refuses an *archived* chat without `--wake`, refuses
  yourself). Completion = Claude's `Stop` event (D24) *and* the question's `[ask <nonce>]` found in the
  transcript, so the old turn's Stop isn't mistaken for the answer when the target was mid-turn; grok/codex
  (no events) fall back to "quiet for a few seconds".
- **Read before you ask.** The HARNESS_NOTE tells agents: look the author up, read `brief` / `show` (free),
  and ask only if that doesn't answer it — asking interrupts that agent (and costs a turn). Verified with
  real Haiku agents: a reviewer whose answer was in the author's transcript read it and did not ask; one
  who needed the author's own knowledge asked and got the reply.
- **Provenance:** `POST /chats/{id}/send` called by another chat (X-Loom-Chat) prepends `[message from
  another agent in loom — chat "name" (id8), not the user]`, and the note tells agents a peer can't authorize
  destructive / out-of-scope actions. Before this, an agent's message was indistinguishable from the user's.
- Limits: needs `gh` for the head-branch / createdAt checks (without it, only transcript evidence);
  chats launched before this keep the old note until relaunched (it's in the system prompt).

## D28 — Explicit agent-pushed notifications; PR-conflict awareness for agents only (2026-11-20)
Feedback on D24: the "needs you" signal was a guess (a turn ending is true for "done" and for "I have a question"),
and the conflict radar was something the user never wanted to look at.
- **Notifications are pushed by the agent.** `loom notify "<question>"` (any agent — claude/codex/grok; no hooks needed)
  writes an item to the user's **inbox** (`core/inbox.py`, SQLite `inbox`), pops a desktop notification (bell on, tab in
  the background, chat not muted; bursts coalesced) and appears in the dashboard's **notification panel** (the bell in
  the sidebar header, with a count badge): each card shows the chat, project/category, age and the question, with an
  inline reply box, "open" (jump to the chat) and dismiss. The HARNESS_NOTE tells agents when to use it (they need the
  user's decision/approval/information and can't decide; never for progress or "done") and to end their turn with the
  question. Guards: identical open text is merged, ≤ 5 open per chat. The tab title `(N) loom` counts unmuted open items.
  The old Stop/Notification-hook desktop pushes are gone; the lifecycle ledger stays (it drives `turn` state and `ask`).
- **The agent knows what the user's message answers.** A panel reply is typed into the chat prefixed
  `[reply to your notification — "<question>"]` (the item is marked answered *before* typing so the hook doesn't
  double-note). If the user instead types in the chat itself, the UserPromptSubmit hook (all chats, categorised or not)
  attaches "The user is replying to what you asked them with `loom notify`: …" and closes the items; a message another
  agent sent (tagged, D27) doesn't count. grok/codex have no hook, so a direct reply there isn't auto-detected — use the
  panel or dismiss.
- **PR-conflict awareness, for agents.** `core/radar.py` now looks at the **open PRs** created by chats in the same category
  (evidence: transcript / PR scout / pinned — `prlink.chat_pr_keys`), tests each pair's heads with `git merge-tree
  --write-tree` (PR head SHA from GitHub; worktrees share one object store; lockfiles ignored), and notes a chat's own
  open PR that GitHub already reports as CONFLICTING with its base. **No dashboard UI.** Each affected agent is told
  once per change through its per-message context ("your PR #1 and PR #2 … would conflict — coordinate with
  `loom chats send`, or plan your rebase"). `GET /api/categories/{id}/pr-conflicts` remains for diagnostics.
  `github.pr_status` carries `head_sha`/`mergeable`/`base_branch`, and caches merged PRs for 6 h (they can't change).

## D29 — The PR scout: catching PRs the transcript scraper missed (2026-11-20)
Linking PRs to chats from the transcript (D19) misses PRs whose URL never appeared in tool output. `core/prscout.py`,
run by the dashboard every minute **while you're on a chat** (`chat/usePrScout.ts`; `POST /chats/{id}/pr-scout`, throttled
45 s server-side; `loom chats scan-prs [chat]` by hand), has two tiers, cheapest first:
1. **branch** — free: `gh pr list --head <branch>` for the chat's task / current / transcript branch. Counted if open, or
   created after the chat's task began (an old merged PR on a reused branch name isn't this chat's).
2. **read** — one cheap Haiku call, only when there's something to read: PRs the recent conversation mentions
   (`owner/repo#N`, URLs, `#N`, "PR N") that nothing links yet. GitHub filters candidates first (must exist and be created
   after the task began), Haiku is asked only "did THIS agent open it, or just mention it?", and its yes is re-checked.
   Gates: new candidates only (verdicts remembered), ≥ 3 min between reads, 40 a day per chat. Claude transcripts only.
Found PRs are stored as `prs_scouted` and show as ordinary chips ("found by loom's PR scout"); × removes one for good.
They also count as evidence for `loom chats pr` (D27) and the conflict awareness above.

## D30 — Archive a category (reversible), delete purges its board; PR-number search; create a chat in a category (2026-11-24)
- **Deleting a category used to strand its board.** `categories.remove` only dropped the record and the assignments;
  the posts / cursors / enabled flag in `loom.db` (keyed by the category id) stayed as unreachable orphans, and
  re-creating a category of the same name gets a new id, so they never came back. Now `DELETE /categories/{id}` purges
  the board (`board.purge`) and reports `purged_posts`; the dashboard's confirm names the post count and points to archive.
- **Archive a category** (`POST /categories/{id}/archive`, `loom categories archive`, the ⊘ on its header): every active
  chat in it is archived the normal way (agents stopped, ports freed, in the background) and the category is flagged
  `archived` with the list of chats *that archive* archived (`archived_with`). The category record keeps its id, so the
  **board (posts, enabled flag, unread cursors) and every chat's assignment survive untouched**. The confirm says how many
  chats / running agents it affects and that the board is kept; a toast offers **undo**.
  Archived categories show in the Archived tab as groups ("archived", with ↺). An archived category's board is read-only
  (409 on post/enable) and it's skipped by the PR-conflict check.
- **Restore:** ↺ on the group (`loom categories restore`) un-archives exactly the chats its archive archived — not ones
  archived on purpose earlier. Un-archiving **any one chat** of an archived category restores the category too (hook in
  `PATCH /chats/{id}`): it reappears with just that chat active, its siblings stay archived inside it, the board is writable
  again, and the roster/unread posts reach the agent through the usual per-message context. Un-archiving never starts an agent.
- **Archived tab order (11-26 fix).** The server already sorted it by archive date (`archived_at`, most recent first; starred on top; chats archived before the stamp existed fall back to last activity), but the sidebar then re-sorted every tab by the saved manual slot order, so a chat kept its old position and the Archived tab wasn't by date. The Archived tab now uses the server's order (drag-reorder only applies to the active list). Within a category group the same order applies; groups themselves stay in category order.
- **Search by PR number.** Two bugs: the haystack only held Claude's own `pr-link` numbers (not PRs found by the transcript
  scraper, pinned, or scouted), and the query was matched as one literal string, so `#2140` / `PR 2140` / a PR URL never matched
  the bare number. Now each row's `prs` = pr-link ∪ created (as far as the on-disk createdAt cache knows — never a network call)
  ∪ scouted ∪ pinned − removed, plus `pr_mentions` (PRs the agent only saw); search is term-wise AND, and a PR term (`#N`,
  `owner/repo#N`, `prN`, a PR URL, "PR N") must be exactly that PR. ⌘K applies the same rules (tied outranks mentioned).
- **Create a chat in a category.** `POST /tasks` takes an optional `category` (id or name in the task's project; unknown /
  archived / another project's → 400 before anything is created), and the dashboard's `+ new` form has a category select
  (the ＋ on a category's header preselects it). Filed at creation, so it never flashes in Uncategorized.
- **Categories remain server-side** (`~/.loom/categories.json`, written by the server; the browser's old localStorage copy
  is only a one-time import). Moving them into SQLite was considered and not done: no behaviour change, some migration risk
  for the data that organises every chat. The one real argument for it is atomicity with boards (delete/archive touch both stores).

## D31 — Find a PR by describing it (2026-11-25)
Want: with hundreds of PRs a week and chats archived afterwards, reference "the PR where I added that button last week"
without scrolling GitHub or searching chats. `core/findpr.py`, `POST /api/find-pr` (a background job; poll `GET
/api/find-pr/{job}` for phase + result), the sidebar's "⌕ find a PR" modal, `loom find-pr "<description>"`.
- **Stages** (deterministic wherever possible; ≈3 small Haiku calls, ~10–20 s, ~a cent): (1) *understand* — the description →
  keywords, synonyms and a date range ("last week" → dates); (2) *retrieve* (no model) — the user's PRs from GitHub in that
  window (`gh pr list --author @me`, one per project repo; when the window overflows a page, keyword searches top it up; cached
  5 min so refinements are instant) and loom's chats **including archived** active in the window; PRs and chats are linked by the
  evidence loom already has (PR numbers in the chat, its branch), and each side is pre-scored on the keywords locally; (3) *rank* —
  Haiku over ≤60 PRs + ≤30 chats, one compact line each; (4) *verify* — for the top few, the PR's changed files + fuller
  description (and, for a chat with no PR linked, the PRs on its branch) → final suggestions with a confidence, a one-line why that
  cites evidence, and one question that would narrow it down.
- **Privacy/cost:** only titles, first prompts, cached brief goals, branch names, PR text and changed paths go to the model — never
  transcripts. Empty window → widened once (×3) and says so. If Haiku fails, it falls back to the local keyword ranking and says so.
- **UI:** describe it, optional look-back (auto / 7 / 30 / 90 days / 1 year) and scope (all projects / this one); results show the
  PR, state, date, size, confidence, why, the chat that wrote it (active/archived; "open chat" resumes an archived one), "open PR",
  and "copy reference" (a one-line PR + link + chat to paste into another ask). Answer the narrowing question — or add any detail — to
  refine (the whole conversation is re-sent). Verified with real Haiku on a corpus with distractors (a print button on the same
  page, an older export button, a crash fix): the right PR first each time.
- Limits: PRs are the user's own (`--author @me`) in projects whose repo `gh` can see; a PR older than the window is only found by a
  wider look-back; a chat with no PR linked is suggested on its own text (and its branch's PR, if one exists).

## D32 — Unsent-draft marker in the sidebar (2026-11-25)
Want: if you start typing in a chat and switch away, see that there's an unsent message waiting. loom already forwards every byte into every
agent's terminal (browser keystrokes, pastes, its own `loom chats send`), so `core/draft.py` (`DraftTracker`, pure, unit-tested) keeps a running
picture of the input box without scraping the screen: printable characters grow it, Backspace / Ctrl+W / Alt+Backspace shrink it, Enter outside a
paste, Ctrl+C and Ctrl+U clear it, and escape sequences (arrow keys, mouse and focus reports, paste markers, Alt+key) are skipped whole — so editing
with the arrow keys doesn't lose the draft and a multi-line paste counts. It counts characters (UTF-8 aware) rather than reconstructing the line,
which is why it's separate from the `/clear` guard's line tracker (that one gives up on cursor keys).
Each terminal session owns a tracker; `/api/terminals` gains `draft`, `draft_since`, `draft_preview`; a sidebar row shows a pencil icon (tooltip: the
draft's end and when it started) for a chat that has one — not the chat you're in. Blind spots: a loom restart forgets a draft still in the box; history
recall (↑) isn't counted; text-killing shortcuts it doesn't model (Ctrl+K) can leave a stale marker until the next Enter.

## D33 — Find a *session*: a background-built session index (SQLite) is the first pass (2026-11-26)
D31 searched GitHub PRs and chat titles; the thing you actually remember is the *work* ("the session where finance wanted to download
invoices"), which is in the conversations — most of your 420 chats are archived with meaningless titles. `core/sessindex.py` keeps, per session,
in `loom.db` (`session_index` + an FTS5 table `session_fts`, porter-stemmed, bm25-ranked):
- **facts** (no model, instant): files edited, commit messages (`-m` and heredoc forms), `gh pr create --title`s, your first and last messages — parsed from
  the transcript's tool calls with cheap pre-filters (most of a 100 MB transcript is tool output we never parse). Alone this finds "the session that touched
  ExportButton.tsx" (camelCase file names are indexed as words too).
- **summary** (one cheap Haiku call per session): goal, 2-4 sentences of what was done, keywords *including synonyms*, "done" bullets, outcome — from a
  compressed timeline (head + tail, tool output dropped; same input as the status briefs), through your own `claude` login. Measured: 0.04–0.11¢ per session
  (6 synthetic sessions: $0.0044), so backfilling ~420 chats is well under a dollar.
- **The worker** (`sessindex.start()` in the server lifespan; `LOOM_INDEXER=0` turns it off): facts for 6 sessions per pass, moving on every 3 s while there's a
  backlog; then at most ONE Haiku summary per pass, newest first, 15 s apart, only for a session quiet ≥ 10 min with ≥ 2 user turns; ≤ `LOOM_INDEX_DAILY` (200) a day;
  re-summarized only after the transcript grew ≥ 25% and ≥ 20 KB and 6 h passed; failures retry after 30 min and five in a row back off for an hour; pausable
  (`loom index pause|resume`, or the modal's "pause summaries"). Sessions not indexed yet are still found through their title / first prompt, and the modal
  says how far along the index is. Test servers run with the indexer off so they never summarize your real sessions.
- **Find** (`core/findpr.py`) now: understand → **index first pass** (FTS over all sessions, all time unless you gave a window) + GitHub PRs → rank (candidate lines
  carry the stored goal / summary / keywords / commits / files) → verify, where the finalists' **raw logs are grepped for quotable excerpts** (your messages and
  the agent's prose, never tool output) and shown as evidence. Results are sessions first — the PR it made is attached when there is one; a session with no PR is
  a result on its own. UI: "⌕ find a session"; `loom find "<description>"` (alias `find-pr`); `loom index status|pause|resume|run <chat>`; `/api/index/*`.
- Privacy note: the first backfill sends compressed conversation timelines of your *old* sessions to Haiku (as the status briefs already do for the chats you open);
  pause it or set `LOOM_INDEXER=0` if you don't want that.
- Verified: unit suite (facts, FTS, stemming, worker policies, caps, backoff, regrowth, log excerpts, index-first find), real Haiku on six sessions with meaningless
  titles found from vague descriptions (4/4), and a real-browser run (PR + session, session-only, status line, paused/off states).

## D34 — An artifact registry: find what a chat *produced* without searching the conversation (2026-11-30)
An agent's real output is often not the diff but a thing you look at: an HTML report, a published claude.ai artifact or doc, a deck, a PDF, a preview URL.
Weeks later you remember "the churn report from that chat" and not where it went — and agents write reports into scratch directories that get purged. Like PRs,
artifacts are now logged against the chat that made them (`core/artifacts.py`; `loom.db` tables `artifacts` + FTS5 `artifacts_fts`, `artifact_scan`):
- **Four sources, best wins when they overlap** (user > agent > haiku > tool; a lower source never overwrites a better title/note):
  **user** — "+ add" in the chat's panel (paste a URL or path); **agent** — `loom artifact add <path|url> -t "<title>" -n "<what it shows>"` (the `<loom-harness>`
  note asks agents to log deliverables, and not source code/throwaway output); **tool** — found for free in the transcript: an `Artifact` publish (with the
  claude.ai URL its *result* carries — a failed publish logs nothing), the claude-artifacts MCP publish, a Claude Docs create, `Write` of a pdf/pptx/docx/xlsx, `Write` of an
  html that is outside the worktree or report-named inside it, and Bash `open <file>` / `cat > file.html` (only if the file exists — `open /path/to/report.html` in a
  how-to must not create a row). Component/partial html (`*.page.html`, `*.dc.html`, `*.tmpl.html`) and anything under `src/`, `components/`… is a build input, not a
  deliverable. Scanned incrementally from a saved byte offset (a half-written line or an unanswered publish holds the offset back); measured on 400 real transcripts (5.5 GB):
  ~30-45 s total cold, slowest single transcript 1.5 s (142 MB), 106 candidates in 54 chats; **haiku** — the session-summary pass (D33) also lists deliverables, and
  each claim is **verified** (a URL must appear in the transcript; a file must exist or be named in it; source code and credentials are refused) before it's kept.
  A file name offered as a title never replaces the file's own `<title>`.
- **Durable copy.** Every file is copied (≤ 25 MB, re-copied when it changes) to `~/.loom/artifacts/<id>/`, because the original is usually in a scratch dir that vanishes;
  the registry says when "original deleted — copy kept". URLs are just stored. Credential-looking paths (`.env`, `.ssh`, `*.pem`…) are never logged or copied.
- **Serving is sandboxed and by id only.** `GET /api/artifacts/{id}/file` reads only the stored copy (a row pointing outside the store 404s) and sends HTML/SVG with
  `Content-Security-Policy: sandbox` (no `allow-same-origin`): an agent-written page runs its scripts but has an opaque origin, no storage, and can't call loom's API
  (verified in a real browser). "open original" / "reveal" use the OS opener and are limited to document-like extensions — a click must never launch a `.command`/`.app`
  an agent chose to log (reveal-in-Finder is always allowed).
- **Where it shows.** The chat header's compact `▦ N` toggle opens a drawer (beside status and notes): newest first, open / go to chat / open original / reveal / copy /
  remove (removing hides it so detection won't bring it back; the agent or you re-logging it does). The sidebar's "▦ artifacts" opens a cross-chat finder (search titles and
  notes, filter by kind and project, archived chats included, jump to the chat). **Find a session** (D33) also searches artifact titles/notes and shows "produced: …" chips, and the
  ranker sees them even for sessions with no index row. CLI: `loom artifact add|ls|rm`; API: `/api/chats/{id}/artifacts`, `/api/artifacts[?q=&kind=&chat=&project=]`.
- **Cost.** The transcript scan is free. The Haiku part rides the existing per-session summary call (one extra field; no new calls). With `LOOM_INDEXER=0` the worker doesn't run, so
  only the open-panel scan, `loom artifact add` and "+ add" feed the registry.
- Limits: files are stored singly (an HTML page's relative images/CSS aren't copied — "open original" while it exists); only Claude transcripts are scanned (codex/grok rely on
  `loom artifact add`); a deliverable made by a script's own `open` of a file the agent never mentions isn't seen; a plain `.md` write isn't treated as a deliverable.
- Verified: unit suite (classification, merge priority, copies, FTS, scanner incl. partial lines / unanswered publishes / orphan publishes, Bash patterns, scan scheduling,
  claim verification, endpoints incl. the sandbox headers, the path-escape guard and the open allowlist), real Haiku on a synthetic session (found the html, pdf and published
  URL, merged with the scanner's rows, invented nothing), the real `loom artifact add` CLI against an isolated server, and a real-browser run (finder, search, kind filter,
  per-chat panel, add / error toast / remove, sandboxed HTML, and Find a session with "produced" chips).

## D35 — "↻": redraw the screen, or restart the agent in place, when the terminal goes wonky after a resize (2026-11-30)
Symptom: after resizing, part of the scrollback is wrapped at ~40 columns while the live area is full width, with overlapping lines; the manual fix was Ctrl-C (kill claude) + a browser
refresh. **Why it happens, and why it can't be prevented outright:** claude's inline renderer hard-wraps what it prints at the width the pane had at that moment (explicit newlines), and
the daemon's replay ring is those raw bytes — so xterm can't reflow them, and a browser refresh (or the settled-snapshot repaint loom already does after every resize) replays the same
wrapped text. Killing claude works because loom relaunches `claude --resume`, which reprints the whole conversation at the *current* width. (Checked: opening a chat with the drawers open
launches claude at the right width — 82 cols for a 642 px pane — so the narrow text came from the pane really being narrow at some point, e.g. a window snap or a drawer, not a first-fit bug.)
- **`↻` in the chat header** opens a small menu: **redraw screen** (refit, force the pty's size back in sync with what xterm really is — a resize is re-sent even if "unchanged" — and repaint;
  instant, touches nothing) and **restart claude** (relaunch in place, same conversation, at the browser's size). A browser refresh isn't needed; the screen resets by itself.
- **Restart in place** (`PtyTerminalSession.reload`, WS `{type:"reload"}`): detach, kill the daemon, clear the ring/queue/composer state, relaunch (`_prepare_claude_launch` + `open()`),
  all under a lock so a double-click or two tabs can't leave two agents. Every subscriber gets `{type:"reloading"}` first (the browser `reset()`s xterm and shows the booting spinner), then the
  new agent's output. It also revives an *exited* agent (the exit line now says "↻ in the header restarts it") — no close-and-reopen.
- **It asks before costing something:** the server refuses (`{type:"reload-blocked", working, draft}`, nothing touched) if the agent is **mid-turn** (claude's hook turn state; for agents with no
  hooks, output in the last 3 s) or the input box holds **unsent text** (DraftTracker); the menu shows what a restart would drop and offers "restart anyway" (`force`). A fresh session's
  composer is empty, so a second restart doesn't ask. Legacy tmux sessions have nothing to restart — they just repaint.
- **A real bug found on the way:** `kill_session` polled `os.kill(pid, 0)` for the old daemon to die, but a daemon loom itself spawned stays a *zombie* until reaped and `kill(pid, 0)` succeeds
  on zombies — so every stop (archive, close, restart) waited out its full 5 s timeout. It now reaps with `waitpid(WNOHANG)` first (still `kill(pid, 0)` for daemons from before a loom restart);
  a restart takes about a second with a trivial agent. **With real claude it's ~5 s** (measured with `sample` on the daemon: it blocks in `waitpid` on claude's own shutdown — ~2 s of graceful exit,
  then ~3 s for the kernel to reclaim a big Node process after SIGKILL). Deliberately not overlapped: starting the new `claude --resume` while the old one is still dying risks two processes on one session.
- **Follow-up (12-02): why `redraw` could not fix the real-world case, reproduced with real claude.** On an isolated server (real `claude`, haiku/low), a long answer followed by one idle window resize
  (1300 → 900 → 1300 px) left a duplicated copy of the last answer in scrollback: **+41 lines and 14 duplicated tags** (+81 lines on a second cycle; a resize *during* streaming did the same to the previous answer).
  Mechanism (from the bytes claude emits on SIGWINCH): it moves the cursor up ~5 rows, erases, then **re-prints the whole last turn** — taller than the viewport — and never removes the old copy above it. That is claude's
  behaviour in any terminal, not something xterm's reflow causes. A redraw replays the daemon's byte ring, which already contains the duplicate (228 lines before, 228 after); Ctrl+L is a no-op (228 → 228);
  only a restart cleans it (**133 → 97 lines, every tag exactly once, history re-printed at the current width, ~4 s**, verified twice incl. at a narrower window). So: the menu now says plainly what redraw can't do, and the `↻`
  shows an accent dot once the width has changed on a session with something on screen ("resizing made claude print its last answer again — restart to clean it"), cleared by a restart.
  **Tried and reverted:** blanking xterm's viewport (`ESC[H ESC[2J`, then refit in the write callback) before a size-changing fit, plus dropping the post-resize snapshot for claude — it did not reduce the ghost
  (+81 lines again), because the reprint is the whole last turn, not just a viewport repaint. Also observed (not fixed): a resize that lands while claude is still *starting* (or at its trust dialog) can leave it
  blank until a keypress — claude clears the screen and never repaints.
- Not done on purpose: auto-restarting after a resize. An idle-looking agent can still own background shells, subagents or a queued message that a restart would kill.
- Verified: an end-to-end test against a real server and real pty daemons with a fake agent that prints its pid and launch size (new process at the new size, old one dead, second tab reset,
  draft / mid-turn refusals and `force`, draft forgotten after a restart, a double restart leaves one agent, an exited agent comes back, connection stays live), and a real-browser run of the menu,
  restart at a narrowed pane (launched at 82 cols to match), the unsent-text confirmation (cancel / restart anyway), redraw, and the exited-agent flow.

## D36 — Message boards are on by default (2026-11-30)
D22's boards were opt-in (off until the user enabled one per category). They're now **on for every category unless the user turns one off**: no `board_settings` row = on
(`board.is_enabled`/`summary`), and a row is written only by an explicit choice. Categories that were enabled before keep their row and stay on; a category whose board is purged (category
deleted) forgets its choice and returns to the default.
- Opting out stays possible (it used to be "never enable it"): `POST /api/boards/{key}/disable` (user only, like enable — an agent's `X-Loom-Chat` gets 403, so a chat can't switch off a channel its
  siblings rely on), `loom board disable --category X`, and a "turn off…" (two-step, no blocking dialog) in the board modal. Posts are kept while it's off; agents can't post or read, and are told
  "turned off — only the user can turn it back on". Turning it back on is `enable` / the modal's button.
- Agent-facing wording fixed to match: a board that is merely on by default no longer says "the user just ENABLED…" (it says it's now on, only after having been off), and the off message says
  the board was turned off rather than never enabled.
- Cost to know about: every chat in a category now gets the roster + board note on its first message of a session and any unread posts attached to later messages (still nothing when there's nothing new,
  and chats outside a category are unaffected).
- Verified: in-process suite (default on, post/read with no enable, whoami data, agent context text, off by the user / refused for an agent, 409 wording, off board reads empty, back on with posts kept,
  legacy row, purge resets, per-category independence, archived category read-only, unknown → 404) and a real-browser run (▤ always visible and opens the board directly; turn off with confirm / cancel; the "turned off"
  view; back on).

## D37 — `⧉ terminal` can open a shell on any open PR's branch (2026-12-01)
With many PRs in flight you often want a terminal *on that branch* (run it, poke at it, rebase it) without disturbing the worktree a chat is using. The chat header's `⧉ terminal` used to open a
native shell on the chat's own worktree; it's now a picker (`term/ShellMenu.tsx`): **this worktree** first (the old one-click behaviour, one click further), then the repo's **open PRs** — yours by
default, "everyone" to include the rest — each marked **● here** (this chat's worktree), **● worktree** (a local worktree already has the branch) or **+ new worktree**; a filter box matches title / branch / # / author.
- **`core/prbranches.py`.** `list_open` asks GitHub via `gh pr list --repo <slug> --state open --json …` (≤100, `--author @me` unless "everyone"; the PR list is cached ~45 s, the worktree mapping is
  recomputed from `git worktree list --porcelain` on every call — the picker refetches each time it opens, so a worktree you just created shows up straight away). `open_branch` returns the existing
  worktree for the branch, else: `git fetch origin +refs/heads/<b>:refs/remotes/origin/<b>`, then `git worktree add -b <b> <worktree_base>/<slug> origin/<b>` (upstream set, so `git pull`/`push` just work) — or, if a
  local branch of that name exists and isn't checked out anywhere, it's used **as it is** (and the UI says how many commits behind origin it is; it is never fast-forwarded behind your back). `<worktree_base>` is
  the repo's `.loom.yaml` `worktree_base`, else `~/.loom/worktrees/<repo>` — next to loom's own, so nothing new to discover. If a non-worktree folder is already at that path it falls back to `<slug>-pr<N>` and never touches it.
- **Fork PRs** (`isCrossRepository`): their branch name is theirs and could clash with ours (a fork's `main`), so they're fetched from `refs/pull/<N>/head` into a local `pr-<N>` branch.
- **A plain `git worktree`, not a loom task:** no chat, ports or setup — nothing for loom to track or reap (verified: no code scans the worktree dirs). No existing worktree is checked out into, fetched into or modified; the
  repo's own main checkout is untouched. Everything goes to git as argv (no shell); the branch name is validated with `git check-ref-format`, the directory first.
- Terminal.app is launched exactly as `/api/shell` does (`claude_session._launch`, with the skip-autoclaude marker). Errors are readable toasts ("couldn't fetch feat-x from origin: couldn't find remote ref") and the picker stays open.
- Bugs found while testing: a nonexistent directory crashed with a 500 (the branch was validated before the directory); and the picker kept showing "+ new worktree" for a worktree it had just created (a 20 s client cache over server data that's computed fresh).
- Not done: listing branches without a PR, deleting the worktrees it creates, or a loom chat on them (use `+ new` for an agent worktree).
- Verified: an end-to-end suite with real git (bare origin + worktrees) and a fake `gh` — list (mine/everyone, ordering, worktree mapping, current), reuse, create (location, commit, upstream, launcher), reopen, slash branches, path collision,
  fork PR, stale local branch, deleted remote branch (no half-made worktree), bad inputs, no-`gh` fallback — and a real-browser run against a scratch repo with the Terminal launcher stubbed (list, filter, everyone,
  create, reuse, this worktree, error toast, the refresh fix).

## D38 — Clicking a link in the terminal opens it; no "WARNING: This link could potentially be dangerous" popup (2026-12-02)
The PR / artifact URLs claude prints are OSC 8 hyperlinks. xterm.js handles clicks on them itself and, by default, calls a blocking `confirm("Do you want to navigate to <url>? WARNING: This link could potentially
be dangerous")` every time — its guard against a link whose visible text differs from its target. loom now sets xterm's `linkHandler` (term/TerminalView.tsx): **http(s) links open straight away** in a new tab with
`noopener,noreferrer` (the tab can't reach loom), **non-http(s) links (e.g. `javascript:`) are ignored** (`allowNonHttpProtocols: false`), and while the pointer is over a link its **real target is shown as the pane's tooltip**
(cleared on leave) — the thing the dialog was protecting: you can see where a click goes before you click it.
- Trade-off: a deceptive link (text says `github.com/acme/real`, target is `example.com/evil`) now opens without a prompt; the tooltip and the new tab's address bar show the real URL. Agent output is untrusted, so if you'd rather keep a prompt
  for hosts other than your own, the allowlist goes in `activate`.
- Verified in a real browser against a fake agent printing three OSC 8 links with `confirm` / `window.open` recorded: the PR link opened with `("https://github.com/…/pull/2353", "_blank", "noopener,noreferrer")` and no dialog;
  the deceptive link's hover tooltip showed `https://example.com/evil`; the `javascript:` link had no pointer cursor, no tooltip and opened nothing. (The test browser had stopped delivering animation frames — occluded window — so the page
  needed `requestAnimationFrame` polyfilled with a timer to attach; unrelated to the change.)

## D39 — Search jumps the terminal to what it finds; a "my messages" filter walks everything you sent (2026-12-04)
The header's `search` used to list read-only snippets of the saved transcript in a full-screen overlay, with no way back into the terminal. Now (`term/searchModel.ts`, `SearchPanel.tsx`):
- **Click a result (or ↑/↓ + Enter) → the terminal scrolls to that message and flashes it** (the same scroll/flash code as ⌘↑/⌘↓ — `messageNav.goTo`, so a following ⌘↑ continues from there). The list closes and a small **floating bar** takes over
  (`‹ older  4 / 7  newer ›  · label · list · ✕`, anchored to the terminal area, not the header) so you can keep stepping while you read; "older/newer" skips results the terminal no longer holds. Newest first in the list.
- **Scope chips: `everything` | `my messages · N`.** "My messages" with an empty box lists every message you typed, newest first, numbered (#n) with its time; typing filters them. It excludes what you didn't type: slash-command wrappers
  (`<command-name>…`), interrupt markers, and the harness's compaction summary. Transcript items now carry the record's `ts` (additive, `core/sessions.get_transcript`) so each row shows when.
- **How a transcript hit is found in xterm's scrollback** — the hard part, because the TUI re-wraps text to the pane width, drops markdown markers, collapses tool output and draws pasted blocks as placeholders. Both sides are reduced to **letters and digits only**
  (`alnum`, any script), which is immune to wrapping, bullets, `**bold**`, backticks and spacing. Your own prompts are matched by their shaded `❯` rows (`findSentMessages`) by text, falling back to position counted from the newest (placeholders). Claude's replies are
  matched by a ±70-char window around the hit (then ±30, then the message's first 80 chars). A hit inside collapsed tool output or thinking lands on the **tool call it belongs to** (matched by its argument — the command or path — since the tool's *name* differs:
  `Edit` in the transcript, `Update(...)` on screen) with a "closest match" note. **Repeated text** (two "ok" messages) is disambiguated by counting occurrences back from the END: the terminal may have dropped the oldest scrollback, so counting forward would land on the wrong
  one; an occurrence that has scrolled out is reported ("older than the scrollback — restart (↻) to bring the whole conversation back") rather than mis-landed. A jump that can't land says why, inline on that row.
- Needs a pty host (xterm owns the scrollback); a legacy tmux session gets a read-only list. Other agents' prompts have no `❯` rows, so they're matched by text.
- Verified against REAL claude (haiku/low) with 7 prompts incl. a 3-row wrapped one, two identical "ok"s, a markdown answer, a 70-line answer pushing history into scrollback, and collapsed Bash output: each of the 6+ prompts landed on the right rows (the two "ok"s on their different replies,
  the wrapped prompt on its first row); `honeydew` landed on the answer's bullet lines (not the prompt that also contains it); short replies ("Noted.", "Got it", "finished") landed on their own rows; `ROW-70` (only in the collapsed output) landed on `Bash(seq 1 80 …)` with "closest match";
  stepping hit both ends; keyboard selection jumped to the selected row; the bar sits below the header and inside the terminal. Not exercised against a real trimmed scrollback (the "older than the scrollback" branch is logic only).

## D40 — loom tells agents the GitHub status of their PRs, so they stop polling `gh` (2026-12-05)
loom already syncs every chat's PRs from GitHub (the dashboard's chips, the radar, the scout — all through the cached `github.pr_status`). Agents didn't know that, so they kept running `gh pr view|checks|status` themselves — the same
answer loom already held, an API call each time. Now they're told, three ways (`core/prnote.py`):
- **The harness note** (`core/runtime.py`) says loom tracks the status of the chat's PRs and not to run `gh pr view|checks|status` just to see where a PR stands — keep `gh` for what loom doesn't hold (a check's log, review comments, the diff).
- **`loom pr status [ref…]`** (`GET /api/prs/status`) answers instantly from the same cache, for this chat's PRs or any PR ref (`--chat` for another chat, `--json`); `loom whoami` prints a `pr status` line. A malformed ref is reported, not dropped.
- **A change is attached to the agent's next message** (`prnote.note`, called from `workspace.prompt_context` for **every** chat — the early return for uncategorised chats used to skip everything but notify-answers): checks failing/passing (with the check
  *names*), a review landing or changes requested, a merge conflict, merged/closed. **Once per change** — the signature is `status | review | failing-check-names`, kept per chat+agent-session in `ctx_state`, so "running → running" isn't news and a restarted
  agent hears the current state again. A merged/closed PR is mentioned once, then never.
- **A hook must never wait on `gh`.** `note` only *peeks* at the cache (`github.peek`) and, if an entry is missing or older than 90 s, refreshes it on a background thread (`github.refresh_soon`, de-duplicated) for the next message. Consequences, deliberately accepted:
  the *first* message after a PR is first seen carries nothing (the note arrives one message later), and a change is only delivered when the user next writes (the hook is `UserPromptSubmit`) — an agent mid-turn isn't pushed anything; it can ask `loom pr status`.
- `pr_status` grew `review` (`reviewDecision`), `failing` / `pending` check names (same classification as the chip's `checks`) and `checked_at`; additive, nothing that read it changed. `prlink.chat_pr_keys(cached_only=True)` is the no-network variant for the hook.
- **No UI, and no promised cadence.** Only chats the dashboard shows and categories the radar covers are refreshed every minute; for everything else the cache fills when a message or `loom pr status` asks (≤ the 60 s TTL). So the agent-facing text says
  loom *tracks* the status, never "once a minute".
- Only the chat's **own** PRs (created / scouted / pinned — `prlink.chat_pr_keys`); other people's PRs the agent is reviewing need `loom pr status <ref>`.
- **Verified.** 52 checks against a fake `gh` (counts calls, can sleep): `note()` returned in <0.4 s while `gh` took 1.5 s; an unchanged state costs nothing and makes no `gh` call; both the categorised, uncategorised and `@@`-mention paths deliver it, and it
  coexists with a `loom notify` answer in one `<loom-context>`; the HTTP endpoint and the CLI (inside/outside a chat, bad ref, loom down) behave. **A/B with REAL claude (haiku/low), same two questions about a pinned PR** (checks failing, then a fix lands):
  old behaviour → the agent ran `gh pr view …` both times (2 calls); with D40 → it ran `loom pr status` both times and **0** `gh` calls, answering "per loom's GitHub sync from 3 seconds ago"; the per-message note reached it on both messages. n = 1 per arm on a cheap model against a
  fake `gh` — it shows the guidance steers an agent, not a rate.
- **Test-harness trap:** an isolated server started with `uvicorn.run(...)` instead of `loom serve` doesn't set `LOOM_API_URL` (`cli.py` does), so the agents' `loom` CLI and hooks fall back to :8787 — the *real* loom — and fail with a 404 for any new endpoint.
  The first A/B run was wasted on that; set `LOOM_API_URL=http://127.0.0.1:<port>` in the server's own environment.

## D41 — A pty daemon is identified by its argv, never by "some process has that PID" (2026-12-05)
`is_session_alive` / `kill_session` (`core/pty_server.py`) decide whether a chat's daemon is running from a `.pid` sidecar. The sidecar outlives its daemon (crash, reboot, `kill -9`) and the OS recycles PIDs; the PID-reuse guard read
`/proc/<pid>/cmdline`, which **macOS doesn't have**, so there it fell through to "a live PID is good enough". Consequences, reproduced with a throwaway `sleep` standing in for the recycled PID: a stale sidecar read as a live daemon (so
`_ensure_daemon` would *attach* to nothing instead of starting the agent), and `kill_session` — archive, ↻ restart — sent SIGTERM then SIGKILL to the unrelated process group. It was not hypothetical: on the real `~/.loom/pty-sockets`
(232 sockets) two stale sidecars pointed at live system processes (`AuthenticationServicesAgent`, a MacinTalk plug-in).
- **`daemon_state(pid, socket)`** reads the process's argv — macOS: `sysctl(KERN_PROCARGS2)` through `ctypes` (stdlib, no `ps` subprocess, no psutil, ~0.1 ms); Linux: `/proc/<pid>/cmdline` — and returns **True** only if it names a `pty_server` and, after it, **this exact socket**
  (compared by `realpath`: `/tmp` vs `/private/tmp`, `//`, `../` must not make a live daemon look foreign — a false "dead" would start a *second* agent on the same session), **False** if readable and something else (including *another chat's* daemon — a stale sidecar can name
  a live pty_server of a different socket), **None** if it can't tell (gone, a zombie, another user's process).
- `is_session_alive` = True only for True. `kill_session` signals **only a proven daemon** (None/False → just clean the files: fail closed), **repeats the proof before the SIGKILL** (the 5 s grace is long enough for the daemon to exit and its PID to be reused), signals the process
  **group only if the daemon leads it** (`pgid == pid`, as `start_new_session` makes it; otherwise just the process), and rejects sidecar PIDs ≤ 1 (`kill(0, …)` would hit loom's own group).
- **A broken reader can't make live sessions look dead:** `_argv_supported()` self-tests the reader on the current process once; if it can't read argv here (no `/proc`, no sysctl, ctypes failure) the old "live PID is enough" behaviour stays. One immediate retry on a failed read.
- **Verified** (real daemons, decoys, a SIGTERM-ignoring fake): 34 checks — a recycled PID that's an unrelated process, another chat's daemon, a zombie, dead/garbage/0/1/negative sidecars, SIGTERM ignored → SIGKILL after ~5 s, PID reused *inside* the grace window → no SIGKILL, a daemon that
  isn't its group's leader, daemons we didn't spawn, the `/proc` parser on a fixture, the legacy fallback, and every real socket on this machine vs `ps` (old logic wrong on 2, new on 0). End to end through the real server: `/start` reuses a live daemon (no duplicate), archive stops a daemon the server
  didn't spawn and removes its files. **Not exercised: a real Linux host** — the `/proc` branch is tested on a fixture only, and the match is now stricter there than the old `b"pty_server" in cmdline` (argv must also name the socket).
- Found by a note Allen left himself ("on macOS, read the process's arguments through sysctl, no new dependency"); that fix wasn't in this tree, so it was sanity-checked first (hazard reproduced) and then built here.

## D42 — A repo's `setup:` no longer blocks chat creation (2026-12-09)
`.loom.yaml` `setup:` is loom's generic per-worktree hook (link/`yarn install`/`uv sync`/codegen…). `create_task` ran it inline — `subprocess.run(..., capture_output=True)`, no timeout, output discarded, exit code ignored — so the dashboard's `creating…` row
(and `loom chats spawn`) sat for 75–105 s on a repo whose install is slow (observed: 23-minute frontend installs, 11-minute venv builds), a hung command held creation forever, and a failed one was silent. Reproduced before changing anything: `setup: [sleep 4, exit 1, touch x]` → `create_task`
blocked 4.1 s, left `state: ready, note: None`, no log, and still ran the third command. Now (`core/setuprun.py`):
- **Safe.** One thread runs the commands in order; each gets `setup_timeout` (default **45 min** — installs really do take 20+, and killing one mid-way can strand a shared store/lock, so the log says so; the whole process group is killed) and its output goes to `~/.loom/logs/<task>-setup.log`,
  which the existing log drawer already lists as the `setup` stream. A failed command is recorded (`failed`, "step 1/3 `cmd` exited 3 (+1 more failed)") and later commands still run, as before; a timeout stops the run. stdin is `/dev/null` (a setup that prompts can't hang on loom's terminal).
- **Off the critical path, without changing what fast setups mean.** `create_task` waits **≤ 10 s** (`GRACE_S`). A fast setup (symlinks, a warm-cache install) is *done* by then, so ordering is exactly today's — Kalendir's three `ln -snf` never race the agent. A slower one lets the chat open and carries on.
  `setup_blocking: true` waits for all of it (each command still bounded); `loom new` always blocks (no server to carry on in) and streams the log. **Why not default-non-blocking** (the original brief): setup has always meant "the tree is ready when create returns" — codegen, a generated `.env`, the allowlist link — so a silent flip would break repos that rely on it; the grace window keeps that for the common case.
- **Status is not `TaskState.error`.** The worktree exists, so the task is `ready` and the chat opens (the dashboard refuses to open a chat whose task is `error`). Status lives in `~/.loom/setup/<task>.json` — deliberately *not* on the `Task` — because registry writers read-modify-write whole tasks, so a concurrent `upsert` from a stale copy could un-finish it.
  It carries a **heartbeat** (every 10 s) and the owner pid: a `running` whose owner is dead, or whose heartbeat is > 45 s old, reads as `interrupted` (also swept at server start), so nothing is ever stuck "installing…" after a restart or crash. No auto-rerun (the brief's `setup_idempotent` flag was dropped: re-running unknown scripts after a crash is a footgun) — `interrupted`/`failed`/`timeout` offer a re-run
  (`POST /api/tasks/{id}/setup`, the strip's `re-run`, `loom setup [task]`).
- **Whatever needs a finished install waits or says so.** `start_task` refuses with `SetupRunning` (HTTP **409**, with the step and the log path) rather than crash-looping servers on a half-installed tree; the supervisor skips such a task (and a refused start must not burn its restart budget); a test run **waits** for setup (before taking the serialize lock, so one install never blocks other worktrees' tests) and notes in its log if setup had failed. `remove_task`/`detach_task` cancel a running setup before deleting the worktree.
- **The agent is told** (`core/setupnote.py`, via `workspace.prompt_context` for every chat, D40's pattern): once while setup is running ("deps may be missing or half-installed … that does NOT mean the repo is broken, don't try to fix it by reinstalling … log: <path>"), once when it finishes, always when it failed; a setup that finished before the agent ever heard of it (the fast case) is never mentioned.
- **Dashboard.** `Task.setup` rides on `/api/tasks`. The terminal header's `SetupStrip` (new, independent of ports) shows `installing deps… step 1/2 · cmd · 41s` + `log` (opens the drawer *on* the `setup` stream), and on `failed`/`timeout`/`interrupted` an amber strip with the message, `log`, `re-run` and a ✕ (per-run dismiss). The sidebar row gets an `installing…` / `setup failed` chip, and a notice when a setup that was running while you watched ends badly.
  The `creating…` tooltip no longer says "creating the worktree" (the wait was never just that), the creating pane explains the grace window and, after 20 s, `setup_blocking`; a placeholder whose create request never answers is dropped after 10 min with a notice (it used to stay forever unless it had a chat id).
- **Two bugs found on the way, both fixed:** the logs drawer reset a deliberately-selected kind to `backend` because it mounts before the kinds list loads (so "log" could never land on `setup`); and `logs.tail()` returned the snapshot *without* its final newline while setting the follow offset to the file size, so the first live chunk was glued onto the last line (`starting-installboom-after-delay`) — it garbles any streamed log, service logs included.
- **Verified.** 63 checks (real git worktrees, real process trees, isolated `LOOM_HOME`): fast/slow/failing/timeout/blocking, the whole process group dies on timeout (no orphaned `sleep`s), owner killed `-9` mid-setup → `interrupted` at once, stale heartbeat, a fresh heartbeat with a live owner stays `running`, the Nov-24 shape (two creates contending for one install lock: both return after the grace window, both finish, the second waited), `remove_task` mid-install, the agent note's once/again/never rules, the HTTP endpoints (409 on start, test run waiting then passing, re-run), and `loom new` blocking + streaming + warning on failure.
  **In a real browser** (isolated server, fake agent): the chat opened ~10 s after clicking go with the strip counting up and the row chip; `log` opened the `setup` stream; a setup failing in view turned the strip amber with a notice; `re-run` restarted it; ✕ hid it; clicking `start` mid-install showed the 409 message as a toast. **Real claude (haiku/low), same question about a marker file the 70 s fake install creates**, asked mid-install: *without* the note the agent concluded the setup "hasn't run in this worktree" and planned to grep the repo for how the marker is produced; *with* it, it read the setup log and concluded the file "is most likely just not created yet", would wait and re-check — and the finished note arrived for the follow-up. n = 1 per arm, a cheap model, fake install: it shows the note changes the conclusion, not a rate.
- **Not done / limits.** Restart recovery marks `interrupted` but doesn't try to adopt an orphaned install that is still running (it keeps running; a re-run is quick when the cache is warm); a setup spans one process lifetime — `setup_blocking` with several long commands can hold `POST /api/tasks` for the sum of their timeouts (the dashboard drops the placeholder after 10 min and the chat still appears when it returns). (The note does reach a `loom chats spawn`ed agent on its very first prompt — it is in the transcript before the agent's first reply.)

## D43 — Q&A: your questions with their answers, without the agents' chatter in between (2026-12-10)
*Superseded in the dashboard by D52 (it listed every message you sent — a hundred rows of "yea push"; the panel now keeps only questions you mark). The transcript-derived turns remain, ported to Python (`core/qa.py`, D50), for an agent's own `loom chats qa`.*
Agents collaborate by typing into each other's chats (`loom chats send`), so a chat you asked a question in fills with `❯ [message from another agent…]` rows, the agent's replies to them, its narration and tool calls — and coming back, the answer is buried; `↑ my msg` kept landing on a peer's message. Built read-only from the transcript (still the source of truth; no new store):
- **`Q&A` in the header** (also a scope in `search`, next to `everything` / `my messages`): one card per message *you* sent, newest first — the question, the answer **readable in place** (collapsed past ~6 lines, `copy`), and the surroundings counted and one click away: "N other lines from the agent", "N messages from other agents" (each with who, what, and the agent's `↳` reply), tool calls. `question ↗` / `answer ↗` scroll the terminal there (the same locate/flash machinery as D39, and the floating ‹ older / newer › bar steps turn by turn). The box filters on question, answers and peer text.
- **Peers are no longer "yours".** The server tags `peer: true` on messages starting `[message from another agent in loom` (`sessions.PEER_PREFIX`); the dashboard's `isMine` = a prompt that isn't a peer's. `my messages`, its count and numbering, `search`'s "you" label, and **`↑ my msg` / `↓` (⌘↑/⌘↓)** now skip them. `isPrompt` (anything the terminal draws as a `❯` row) is unchanged, because locating a message by *position* in the scrollback needs every `❯` row.
- **A gap in the transcript, fixed.** A message that arrives while the agent is busy isn't a user turn in Claude's file: it's a `queued_command` attachment (and a `queue-operation` record), which `get_transcript` ignored — so queued peers, and *your own* messages typed mid-turn, were invisible to search, "my messages" and the copy panel. They're now user items (`queued: true`). Found on this machine's 98 transcripts: Claude re-emits the same delivery (582 duplicate `delivery_id`s → deduped; fallback key timestamp+text), 1,289 of 1,793 queued records are `task-notification` system injections (`commandMode != prompt`, or text starting `<`) → skipped, and a queued prompt is never also a user record (5 of 416 identical-text coincidences, minutes–days apart).
- **Which line is "the answer".** The first rule — "the agent's last line" — was wrong on the first real run: Haiku finished the question in 10 s, six peers then arrived *after* it as turns of their own, each answered "Noted: pipeline 10x is green…", and the last line was a reply to a peer. So lines are attributed by who the agent is talking to: a peer typed into an idle chat starts its own segment (everything until the next message is a reply *to it*); a queued peer's first line after it is its reply; only the rest compete, and the answer is the last of those — unless it is a throwaway (<60 chars) and a substantial (≥200) one came earlier. One ambiguity is resolved by length (a queued peer arriving right at the end, followed by a long line: that line is the answer).
- **Verified.** `get_transcript`: 12 checks on synthetic JSONL shaped like the surveyed records. The model (`qaModel.ts`, run under bun): 37 checks, including a fixture copied from the real shape above. **Real claude (haiku/low), real browser:** (1) peers typed into an idle chat after the answer → 3 cards, `my messages · 3` (not 12), Q1's answer is the real one, 6 peers each with their `↳ Noted…`, 3 tool calls; `answer ↗` scrolled the actual xterm scrollback to the answer line and highlighted it; filtering by an answer, by peer text, and by nothing worked; `everything` labels peer rows "other agent"; from the live bottom, `↑ my msg` landed on "What is 17 times 23?" skipping the three peer rows under it ("your message 2/2"). (2) peers fired *mid-turn* into a 12-tool-call question → all 5 recorded as `peer QUEUED` at the right places (before this they didn't exist for loom), the card's answer is `Longest: loom/core/terminals.py with 1345 lines.`, 12 tool calls, 5 queued peers each with its reply.
- **Not done / limits.** It treats the symptom, not the volume (batching peer messages, a `--no-reply` flag, "don't answer FYIs" in the harness note were deliberately left). No "answered while you were away" chip (it would need the transcript loaded continuously). No reply-to threads. The answer is a heuristic: Claude sometimes writes a peer's attachment record *after* the agent's reply to it, so one stray "Noted…" can land under "other lines" (seen once; it can't displace the answer); a turn whose agent only narrates has the last narration as its "answer". A jump to a queued message uses text matching ("closest match"), not the `❯` row. The classic tmux host has no scrollback to jump in (the list is read-only there). Codex/grok transcripts have no queued form; peers there are recognised by their text prefix only.

## D44 — Quote one chat in another: copy a passage, paste it elsewhere, and that agent learns where it came from (2026-12-09)
Working across many chats, you often want to hand one agent a piece of what another said ("chat B: look at this from the auth chat"). Pasting the text alone loses the
context — which chat, what was being discussed, what came of it — and pasting a chat URL makes the agent go digging. Now (`core/quotes.py`, `term/quotes.ts`):
- **Copy is plain ⌘C.** Select in a chat's terminal (a drag; `macOptionClickForcesSelection` makes ⌥-drag select where an agent has turned mouse reporting on) or in its copy-text panel and copy. xterm
  still puts exactly the selected text on the clipboard — pasting into Slack or an editor is unchanged. A capture-phase `copy` listener also POSTs it to `/api/quotes`. No new gesture, no picker, no marker in the text.
- **The work happens at copy time.** `record` reads the source chat's transcript (they reach 150 MB), finds the passage and stores the quote in `loom.db` (`quotes`) together with what the
  receiving agent will be told: chat (name, project, branch, category, agent), transcript item, turn n of N, the prompt that opened that turn, an excerpt around the passage with the quoted
  part marked `»…«`, and what the user said next if the chat went on. The prompt hook then only does a DB lookup.
- **Finding the passage** uses D39's rule — letters and digits only (`alnum`), immune to the TUI's wrapping, bullets and markdown. The selection is cut into its rows; the transcript item holding most
  of their characters is the anchor (first what the TUI shows: text, prompts, tool-call arguments; tool output and thinking only if that covers < 50 %). **Repeated text** (the same sentence in two turns)
  is told apart by a hint from the terminal: how many of the user's `❯` rows (`messageNav.findSentMessages`) start after the selection — counted from the newest, since the terminal may have dropped
  its oldest scrollback. The server looks in that turn first, then ±1, ±2 turns (a slash command draws a `❯` row but isn't a prompt in the transcript), then everywhere (ties → newest). The copy-text
  panel knows the exact item (`data-idx`) and sends it. A selection with < 12 letters/digits isn't recorded (a word or an id is too likely to be typed anyway).
- **Delivery: claude's `UserPromptSubmit` hook** (`workspace.prompt_context` → `quotes.note`, for every chat, categorised or not). A message containing (by `alnum`) a quote copied from *another* chat in the
  last 24 h gets a "copied from chat X" block in `<loom-context>`, at most 3 per message, **once per quote per agent session** (`ctx_state`); the newest copy wins when the same text was copied twice;
  a quote pasted back into its own chat is ignored (the agent has it). A message that pastes nothing costs one indexed query and adds nothing. The block ends with `loom chats show <id> --around <item>` —
  a new `chats show` option (`-C N` items each side; the anchor item also shows its tool output) — and `loom chats ask`.
- **grok/codex have no prompt hook**, so the dashboard rewrites the paste itself: one bracketed paste of the text plus a line `[quoted from loom chat "X" (id) — \`loom chats show id --around N\` for the context]`.
  A toast says what happened in both cases ("Quote from “X” (turn 2): when you send, the agent is told where it came from"); the first copy ever explains the feature once.
- Recognising the paste client-side uses the last 20 copies kept in `localStorage` (other loom tabs see them); the server, not the browser, decides what the agent is told. Quotes are pruned after 7 days.
  Note the table keeps what you copied out of loom chats for that long (local only, like everything in `~/.loom`).
- Rejected: a marker/token in the clipboard text (it would leak into every paste outside loom); a custom clipboard MIME type (only reaches the paste event, which claude's hook never sees); a "send to chat…"
  picker (the ask was copy-paste; `loom chats send` already exists for agents).
- **Verified** — locator on 12 real transcripts (0.5–26 MB), 40 random rendered selections: 40/40 on the right item, ≤ 17 ms each. **End to end with real claude (haiku/low) in an isolated loom**: a selection
  (3 rows of a bullet in chat A's answer) copied → stored at item #1, turn 1; pasted into chat B → toast, the text went through untouched; on send B's hook attached the block and B answered "an agent's reply from
  the loom chat 'Bloom filter membership explainer' … that turn was a request to explain …" **without running a tool**. A 16-row selection (claude collapses it to `[Pasted text #1 +15 lines]`) still matched —
  claude 2.1.340 gives the hook the expanded text (wrapped in `<pasted_content>`) — and B quoted the other chat's codename and original request. The same sentence in turns 2 and 3: selecting the older one
  resolved to item #3/turn 2 (without the hint it would be #5). The copy-text panel sent the exact item. A codex chat: the paste was intercepted and one bracketed paste carried the reference line
  (captured before it reached codex, which was waiting on its folder-trust prompt — not answered for you, so no codex agent read it). `chats show --around` prints the window with `▶` on the anchor.
  The copy/paste events were synthetic (dispatched `copy`/`paste` ClipboardEvents after a real xterm mouse selection), so the OS clipboard itself wasn't in the loop.

## D45 — When Claude dies on an API error, loom notices, tells you, and nudges the flaky ones back to work with exponential backoff (2026-12-11)
Claude retries an API call itself — in the TUI about 10 times over ~2½ minutes — then gives up: the turn stops, the agent sits at its prompt, the transcript gets an `isApiErrorMessage` record, and **nothing resumes it**. An overnight agent that hit a dropped connection at 2am is still sitting there at 9am; a human types "continue" (137 of the 157 transient errors in this machine's 719 transcripts were followed by exactly that). loom now does that, with the cases where it shouldn't left alone. (`core/apierr.py`, `core/recovery.py`)
- **What was there:** `events.py` already listed `StopFailure` as a turn-ending hook, but `agents._claude_settings` never registered it, so loom never heard about a failed turn. It is registered now (`touch` the needs-you marker + the event POST, like `Stop`). The real payload, captured from a live failure: `{session_id, prompt_id, model, effort, context_window, hook_event_name: "StopFailure", error: "server_error", last_assistant_message: "API Error: 500 Internal Server Error…", transcript_path, cwd}` — a separate event, not a `Stop`.
- **Classify by the message TEXT, not the record's `error` field.** 276 real error records, 36 distinct texts: `rate_limit` is both "You've hit your weekly limit · resets 9pm" (never retry) and "Server is temporarily limiting requests (not your usage limit)" (retry), and some limit messages arrive as `server_error`. So the text decides (usage / auth / model / context / transient), the field is only the fallback, and a message nobody taught us is `unknown`: retried, but with a lower cap (3). Every one of the 36 real texts is a test case.
- **What it does.** *Transient* (connection lost/closed/refused, DNS, timeouts, 5xx/529, "your computer went to sleep", server-side rate-limiting): wait 15 s, then send a tagged message (`[message from loom — automatic retry, not the user]` + "your last turn was cut off by an API error (…) — please continue"); if that turn fails too, 30 s, 1, 2, 4, 8, 10, 10 min (±20 % jitter, 8 tries ≈ 36 min), then **gave up → an alert**. No alert while it is still trying — you don't need 8 notifications for one blip. *Never-retried* (usage/weekly/model limit, credits, expired login, unavailable model, conversation too long): an `alert` at once with the reset time and what to do ("run /login", "switch with /model", "run /compact"). *The agent process dying mid-turn* (`terminals._on_eof` — `close()` and `reload()` detach first, so only an unplanned exit gets there; judged a crash only if the last hook was `UserPromptSubmit`, i.e. no `Stop`/`SessionEnd` said goodbye): resume it and nudge, at 10 / 30 / 90 s, then alert.
- **A nudge is only sent when it is welcome:** the chat is *still* stuck on that same error (the transcript tail, by record uuid); it isn't archived; nobody has unsent text in the input box (`ComposerBusy` → try again in a minute, not counted as an attempt, give up quietly after 10 minutes — they can see the error); and at most 2 per 5 s tick, so an outage ending for 30 chats isn't a stampede. You typing in the chat (`UserPromptSubmit` that isn't loom's own tag), archiving it, or `stop` ends the incident; a peer's message does too (the chat is no longer stuck on the error). **Only a recent error (< 30 min) starts an incident** — otherwise a loom restart would read the tail of every idle chat and wake the 20 abandoned dead-end errors on this machine with a stale "continue" (an incident already under way legitimately outlives that: the backoff alone is ~36 min).
- **UI.** The chat header's `RecoveryStrip` (`retrying in 7s · attempt 1/4`, `sent "continue", waiting to see if it worked`, `gave up after N retries`, or the block reason + advice; `retry now` / `stop`), a sidebar chip, and the bell: the inbox gained a `kind` (`question` | `alert`) and `meta` — an alert has no reply box, just `open` (and `retry now` unless it's a usage limit, which resets by itself); alerts don't count against the 5-open-questions cap and are never mistaken for "the question your message answers". Incidents live in `loom.db` (`recovery`), so a loom restart mid-backoff carries on; every decision (incident, nudge, failed-again, gave-up, resolved, crash, and the raw hook payloads) is a JSON line in `~/.loom/logs/recovery.log`. Loom's nudge is a `peer` item in the transcript (not "yours" in Q&A / `my messages`), `workspace._answer_note` ignores it, and the harness note tells agents it means "carry on". `LOOM_AUTORETRY=0` turns the nudges off (alerts remain); `LOOM_RECOVERY_BASE_S` / `_CAP_S` / `_MAX` tune the schedule.
- **Verified.** 22 checks on the classifier + the transcript-tail reader (including the 36 real texts, a 4 MB transcript read from its tail, truncated last lines); 66 on the state machine with a fake clock and fake send (the exact 15…600 s schedule, give-up and alert, every "don't send" condition, kill switch, restart persistence, the crash path, manual retry, the 2-per-tick spread, freshness). **Real claude (haiku/low) behind a fault-injecting proxy** (`ANTHROPIC_BASE_URL`; it reproduces the real texts — a 529 gives "API Error: 529 Overloaded…", a 401 "Not logged in · Please run /login"): (A) a dropped-connection outage → the `StopFailure` hook fired, incident in 3.4 s, one nudge, the API came back, the agent answered "6 times 7 is 42", incident cleared, no alert; (B) a login error → `blocked` and an alert within 7 s, **0 message requests afterwards (no nudge)**, `retry now` after "fixing" it worked and the alert cleared itself, and typing in a blocked chat closed the incident and its alert; (C) `kill -9` of the agent mid-turn → a crash incident in 3 s, the process restarted (new pid), the nudge delivered, the original 10-file task finished. In the browser: the strip counts down (7s … 1s → "retrying now…"), the chip, the alert card.
- **Not done / limits.** The multi-failure *schedule* is verified with the fake clock, not live (each failed nudge costs Claude's own ~2½ minutes of retrying, so a live 8-step run is ~25 min). Agents launched before this change lack the `StopFailure` hook until restarted (`↻`); the startup scan covers errors that ended in a plain `Stop`. A usage limit is never retried even though it resets at a known time (you said not to bother; the alert carries the reset time). A peer's message into a stuck chat closes its incident without the original task having been resumed. `unknown` errors are retried gently, which may be wrong for something truly permanent.

## D46 — The transcript index is built in the background and read from memory; a growing transcript is resumed, not re-parsed (2026-12-16)
**Symptom:** a new chat sat on "creating…" for 26 s+ (the worktree was ready at 6.9 s), and `GET /api/tasks` / `/api/chats` timed out at 45–60 s while `/api/health` answered in 60 ms. **Cause**, measured on the real
`~/.loom` (773 transcripts, 8.4 GB, ~56 live agents): `sessions.build_index()` re-parsed any transcript whose size/mtime had changed **in full, on the calling request thread** — and ~36 transcripts change every 10 minutes, the
active ones 60–200 MB (0.3–0.7 s each). Every sidebar poll (5–8 s, per open tab) did that again, concurrently (no lock, no sharing), so the GIL and the 40 worker threads saturated and *unrelated* sync endpoints — including
creating a chat — queued behind JSON parsing (cold call 14.3 s of CPU, warm 0.06 s). Not a language problem: the same re-read in a faster language is still re-reading gigabytes that haven't changed.
- **Request paths never parse.** `build_index()` returns the in-memory index. One daemon thread refreshes it (singleflight, at most every `INDEX_TTL_S` = 2 s); a call after the TTL starts that refresh and **still returns at once**
  (stale-while-revalidate). A process starts from the persisted `sessions_index.json` (copied rows, no parsing) and refreshes behind it; only a machine that has never indexed anything scans before answering. `force=True`
  (`POST /chats/reindex`, nobody calls it) is still a blocking full re-parse. `get_chat(id)` that misses while that chat's transcript *exists on disk* catches up with one blocking incremental refresh (≤ 2×/s) — a chat's first
  seconds must not read "no such chat". The overlay post-pass (claims → re-key to the loom chat id, codex thread names) is applied per call on copies, so a new binding shows immediately and the shared rows are never mutated.
- **A transcript that grew costs the growth.** `_ClaudeScan` is the old single pass made resumable: it remembers the byte offset (always just past a complete line) and everything accumulated (counts, first prompt, branch, PR
  sightings, tool-call windows). Append-only is *checked*, not assumed: a CRC of the first 4 KB and the 64 bytes before the offset must still match, else the file was rewritten/truncated → fresh full scan. A half-written last
  line is left for next time (taken only if already valid JSON, as the old parser would have). Subagent transcripts are re-read only when one of them changed (name/size/mtime signature), and their evidence is merged on top
  (`_PrEvidence.merged`), so a PR a subagent opened still counts for the chat. The scan state lives in memory (LRU of 160 — measured ≤ 1.6 MB each for 94–199 MB transcripts); it is not persisted.
- **The persisted cache is compact JSON written at most every 15 s** (it was pretty-printed, ~1 MB, rewritten whenever any file changed — i.e. nearly every poll). Readers accept either format.
- **Verified.** (1) The new full parse equals the old implementation, field for field, on 177 real transcripts (78 with PR evidence, 78 with subagents); (2) *incremental* equals the old full parse on 46 real transcripts grown in
  ~6 steps cut on line boundaries **and mid-line** (522 resumes), plus the three biggest (143/157/199 MB) in thirds; rewritten-larger, truncated, half-written, subagent-opened-a-PR and no-trailing-newline cases; (3) 21 behaviour
  checks (singleflight: 40 concurrent callers → one scan, all return < 100 ms; restart answers from the persisted cache while a 0.5 s scan runs; deleted/vanishing transcripts; throttled persistence loses nothing; binding re-keys
  instantly; `get_chat` catch-up costs no scan for chats without transcripts); (4) old vs new under load — 8 × 40 MB transcripts growing every 100 ms, 12 pollers, 20 s: **old p50 20.0 s / worst 24.1 s / 16 calls / 31 CPU-s;
  new p50 0.02 ms / worst 10 ms / 4,493 calls / 0.9 CPU-s**; (5) an isolated server on this branch, started like a restart (the real persisted index copied in, the real transcripts being written by ~50 live agents), 12
  pollers for 45 s: `/api/chats` p50 14 ms / p95 120 ms / worst 389 ms, `/api/tasks` p50 3 ms / worst 191 ms, no errors (the live server was timing out at 45–60 s on the same calls); (6) old vs new `build_index()` on the real
  data: 784 rows (775 claude, 5 codex, 3 grok), same ids, 0 quiet rows differ (the live cache was already current, so this one checks the post-pass/passthrough, not the parser).
- **Limits.** After a restart each *recently written* transcript is fully re-parsed once, in the background (~10 CPU-s at this volume; requests stayed under 0.4 s meanwhile) because scan state isn't persisted — persisting it
  would add the accumulated windows to the cache file for a one-off saving. The index can be ~2 s + one scan behind (the monitor's reaper, PR linking and the sidebar tolerate that). `/api/chats` still serialises ~740 KB per
  call (≈14 ms; the remaining steady-state CPU) — paging/diffing it is a separate change. I did not compare against older loom versions, so how much of this is a regression versus transcript volume outgrowing the design is unknown.

## D47 — An archived chat holds no port offset: reconciled, not hoped for (2026-12-24)
**Symptom:** an agent could not spawn a chat — "all worktree slots are taken, you have 103 active chats". The pool is `ports.PORT_RANGE` = 300 offsets (backend 8000+N, frontend 3000+N, N from a hash of the branch, shared by every repo), and
`allocate()` raised "No free port offset". It was not 103 chats: **298 of 300 offsets were held** — 18 by chats with a stack running, 100 by active chats with none, **180 by archived chats** (archived Jul 28 → Dec 5). Archiving is meant to free the
offset (`_archive_followup` → `release_ports`, since July); it did for 174 of 340 chats archived since, and **leaked for 166 (49%)**.
- **Why the one-shot release "didn't work": it ran, and worked — and was undone.** (Reproduced end to end with the real `_archive_followup`, supervisor and reaper; scenario = the agent is still alive when its chat is archived.)
  1. Archive: the stack-stop step is skipped while a live terminal session uses the worktree, so the stack stays up — but `release_ports` still runs: **the offset is taken from a task whose stack is still running** (`state=running, ports=None`).
  2. The supervisor (it manages tasks with a live agent) sees a dev server crash/hang and calls `start_task(only=down)`, which *re-allocates* an offset to any task without one — now an archived chat's task holds a fresh one (old code: offset 7 → None → **91**).
  3. The agent eventually exits; the reaper stops the stack (`stop_task`), which never releases — `state=stopped, ports=offset 91` **forever**. Nothing runs after that.
  That is why it looked like the release "never happened": it happened first, and a later restart-then-stop put one back. (My first guess — a step lost to a loom restart — is not what the data shows; a self-archiving agent isn't it either: 2 of 154 leaked chats archived themselves, and self-archivers mostly released fine.)
- **What the data says** (read-only, real `~/.loom`): leaked ⇔ the agent outlived the archive. 148 of 156 leaked chats had their transcript written > 5 min after the archive (median **109 h** later; 140 of 168 properly released ones stopped at the archive); 163 of 166 had dev-stack logs written after it
  (5 of 174 for the released ones). And the leak rate follows when archiving started to stop agents: **Jul–Oct 85–92%** (5/7, 56/61, 32/38, 51/57) — archive did not stop the agent until `a481f04` (Nov 6), so a live session was there at every archive, and the stack-stop was always skipped — **Nov 23%** (20/88), **Dec 2%** (2/89;
  the residue is the same path: an agent that archives itself isn't stopped, `caller == sid`). The 180 leaked tasks were last written in only 25 distinct minutes (33 in one) — the reaper's pass after a loom restart, which is what finally stopped those stacks. Whether it was the supervisor or a hand-pressed Start that re-allocated each one, I can't tell per chat — the supervisor path is the one reproduced.
- **Fix — archive means "stack stopped, ports freed", unconditionally; the rest is a safety net.**
  1. `_archive_followup` now stops the dev stack and releases the offset **first** (fast, and the part that must not be lost — the agent teardown after it takes 5 s to minutes), whatever else is alive. `stop_for_archived_chat` no longer skips when a live
     session uses the worktree (that skip was step 1 of the leak). A self-archiving agent keeps its turn (`caller == sid` → not closed) but its stack and ports go.
  2. `release_ports` refuses while the task's stack is up (`state=running` or `services`) — a failed stop leaves the offset for the next pass instead of taking it from a running stack.
  3. Nothing can hand an offset back to an archived chat: `start_task` raises `ArchivedChat` ("unarchive its chat to start its dev stack"; 409 over HTTP, exit 1 from `loom start`), and the supervisor skips archived chats. Unarchive re-allocates, as before.
  4. The reaper stops an archived chat's stack even with a live session (nothing else would — the supervisor skips it) and frees the offset after every pass.
  5. Safety net: `manager.reclaim_archived_ports()` frees any archived chat's offset when no stack is up — at server start, after every reaper pass, before every allocation (`create_task`, `reallocate_ports`). It writes through
     `registry.update_many` (judged on the *current* record under the registry lock, one write for N tasks — 180 releases = 1 write, 6 ms). The exhaustion message now says what is using the pool, instead of "too many active worktrees?" (which is how the agent came to blame the chat count).
- **Verified.** 18 checks on the real `_archive_followup` (agent alive + stack up → stack stopped and offset freed before the agent is closed; self-archive; a raising agent teardown; release refuses a running stack; reaper with a live session; start → 409 / exit 1; unarchive → offset → stack starts; the supervisor-then-reaper chain that used to end `offset 91` now ends `stopped, None`) and 18 on reclaim/reaper/supervisor/allocation, in an isolated `LOOM_HOME`: frees exactly the dead holders (archived+idle), leaves archived-with-stack, active (running or idle) and legacy chat-less tasks; idempotent; the reaper stops an archived stack **and** frees its offset in the same pass (the old code, same scenario:
  `state=stopped, ports=offset 7 STILL HELD`); the supervisor skips an archived chat's task while still supervising an active one; a pool of 3 offsets all held by archived chats still lets a new chat in, a pool of 3 *active* ones still refuses with the new message; `update_many` re-judges on the current record. On a
  **copy of the real registry + overlay**: held offsets 298 → 118 (180 freed, 6 ms), 182 of 300 free.
- **Not done.** The 100 *active* chats whose stack isn't running still hold an offset each — the pool only holds ~300 active chats. Allocating when a stack (or the agent's `$LOOM_*_URL`) actually needs it would remove the limit; that is a larger change (the offset is what `runtime.py` puts in
  every agent's env). A bigger `PORT_RANGE` is a one-line change but needs the repos' CORS/OAuth origins checked first, and ports stay below macOS's ephemeral range (49152+). A stale-snapshot `upsert` elsewhere (e.g. `stop_task`'s read-modify-write across seconds of teardown) can still put an offset back; the periodic reclaim undoes it.

## D48 — Teams: a lead you talk to, workers that report to it and never need you (2026-12-24)
**Why:** the way the user already works — one main agent that spawns the others and reports back — had no home in loom. `spawned_by` recorded lineage, but every chat stayed a flat row, so with 20+ workers you could not tell who to type to; and worker agents kept ending
turns with questions *for the user* and went green "needs you" in the sidebar, so the user had to dig through the workers to answer them. A lead's word should be enough: whatever the user tells the lead reaches the workers, and a worker's questions go to the lead.
- **State is two explicit overlay fields, not inferred from `spawned_by`:** `lead: true` (marked; also implied by having workers) and `reports_to: <chat id>` (plus the worker's `last_report` = {at, status, text}). Most spawns are hand-offs, not delegation — inferring from lineage would have nested
  hundreds of old chats. A chat spawned by a *marked* lead is its worker by default (`--independent` opts out; `--worker` / `--report-to` make any spawn one; `loom chats adopt|release` re-parents existing chats); a worker sits in its lead's category (shared board). `core/teams.py` owns the rules:
  no self / loops, at most 4 levels, archived leads are never woken.
- **Reporting is a push into the lead's own chat** (`loom report "<text>" [--status done|blocked|progress|question]` → `POST /chats/{id}/report`): a tagged message (`[report from your worker "X" (id) in loom — an agent, not the user · done]`) typed into the lead's terminal (waking it, resuming it if needed);
  if the lead's input box has unsent text it is retried for ~15 min instead of barging in. The dashboard roll-up (counts, who is working / waiting / blocked / done) is the *pull* side and costs the lead no context.
- **A worker never needs the user** (the second round of feedback). (1) Every worker is told, once per session, that its lead speaks for the user, that the user will NOT type into it, to report/ask through the lead and carry on on the safest assumption instead of waiting; destructive/out-of-scope things go through the lead too.
  (2) **A worker's `loom notify` goes to its lead**, not the user's inbox/bell/desktop notifications (`--user` is the escape hatch, and the fallback when the lead is archived) — so workers disappear from the user's attention layer entirely. (3) **Safety net:** a worker whose turn ends on a plain-text question without having reported
  that turn (`turn_at` stamped by the prompt hook; the Stop hook → `relay_stop`) has the question relayed to its lead as `[auto-relay from your worker …]`. Conservative (the question must be in the last ~400 characters), rate-limited (one per 45 s per worker, 8 an hour — a lead and worker answering each other must not loop), and it waits up to ~6 s
  for the transcript to catch up, because **the Stop hook fires before the turn's last message is flushed** (found live: the first version read a stale tail and silently did nothing). (4) The lead is told to answer workers itself from what the user already said, to `loom notify` the user only for what needs their own decision, and to relay the user's words:
  `loom team --say "<text>"` types it into every active worker; a lead's message to a worker is tagged `[message from your lead … — it speaks for the user on this work]` (any other chat's stays "not the user"). (5) In the UI a worker is never "needs you": it is `waiting` (muted), `⚠ blocked` (asked / blocked) or `✓ done`, and a fresh report outranks "idle after its turn" (stale after 90 s of further activity).
- **The primitive is the direct report, and it is independent of categories.** A leader marks the chats it spawns as its direct reports; a category can hold any number of leaders and of workers (two leaders and all their teams can share one), and a worker nests under ITS leader's row wherever its own category is
  (a Platform-category worker reporting to a Growth-category leader shows under the Growth leader, and counts in Growth's total). Categories group by topic and share a board; a team groups by delegation — the two never constrain each other (a worker still *inherits* its leader's category when spawned, as a default).
- **UI:** workers nest under their leader in the sidebar (any depth; a worker whose leader isn't in the list stays an ordinary row, and loops can't hide rows). **Each leader has its own button** — an eye with the number of its direct reports on its row, and a `hide N in sidebar` / `show N in sidebar` button in its own chat header — that folds just that
  leader's team; both read one persisted store (`teamFold.ts`), so they always agree, and other leaders (even in the same category) are unaffected. The top-of-list `workers` switch still hides every team; while it is on, clicking one leader's button reveals just that team. **Rows in a team stay quiet** (the user found the first version clogged — a leader row carried seven things and "working" appeared three times, and per-worker status
  words weren't worth the space): a leader is one line — status dot, name, ⚑, the eye button with its direct-report count — and a worker is a dot and a name. No state words, no roll-up line, no agent icon. The only status signal on a leader is its button turning **amber when a report is blocked or asking**; everything else is in tooltips
  (the button's carries the roll-up, a worker's name carries "reported done: …" / "asking / blocked: …"). The category header counts everyone in it, folded or not; search shows matches flat. The open chat's header has a `⚑ lead · N` / `↑ reports to X` / `⚑ make lead` chip and a strip of its direct reports — a dot (green = reported done, amber = blocked, pulsing = working) and a name each, details in the
  tooltip — with the fold button at its right (click a name to open that worker; `release` on a worker). `teamModel.ts` holds the nesting/roll-up rules as pure functions.
- **Verified.** 78 backend checks (rules incl. loops/depth, rows, PATCH/spawn resolution, report incl. the busy-input retry, notify routing, lead-tagged messages, the question detector, tail reader, stale-transcript handling, relay rate limits, agent notes, the prompt hook) 26 for `teamModel`, 12 for the fold store; typecheck + build; **real Haiku agents in an isolated server**: a lead marked itself, spawned workers through the CLI (reporting by default, `--independent` not), the workers ran
  `loom report`, both tagged reports arrived in the lead and it answered them; `loom team`, `whoami`, `adopt`, `release`, loop refusal; a lead's `chats send` and `loom team --say` reached the workers tagged as from the lead and were acted on; a worker's `loom notify` reached the lead as a `question` with **nothing in the user's inbox** (the bell stayed "nothing waiting on you" with two workers asking); a worker that just asked a plain question was auto-relayed. Browser: nesting, hide/show (persisted), per-lead fold, roll-up, header chip/strip,
  open a worker → release → un-nests, make/unmake a lead; and a scenario with **two leaders in one category** (each folds independently — folding one leaves the other and its count alone), a leader in another category whose direct report is filed under a third, the header button and the sidebar button staying in sync, the global switch plus "reveal just this team", and persistence across a reload. Layout bugs only a browser showed (titles squeezed out by chips in the 223 px sidebar; "needs you" on workers that had reported done) are fixed.
- **Not done / limits.** No cascade: archiving a lead leaves its workers (they show as ordinary rows; reports to an archived lead are refused and a worker's notify falls back to the user). A worker's report to a lead that is itself mid-turn is queued by claude, not summarised. Old spawns are not migrated (adopt them by hand). A `question` report is shown as "blocked". The roll-up counts only workers in the current list/tab.
  Whether workers *comply* with the note is up to the model — the relay and the notify routing are what make non-compliance harmless. Auto-forwarding every worker notification to the lead was rejected as too noisy; reports are explicit (or the question relay).

## D49 — Memory management: see what Claude remembers per project, what is actually loaded, and audit it (2026-12-26)
**Why:** Claude's auto-memory (`~/.claude/projects/<project path>/memory/`: a `MEMORY.md` INDEX plus topic files) grows without bound and is never reviewed. Only the index is loaded into a project's sessions, so a topic file the index doesn't list is invisible to agents. On the user's machine (Dec 25): Kalendir had **521 memory files, 367 of them (71%, 2.2 MB of 2.7 MB) not in the index**; 147 untouched for > 90 days; 66 citing mostly repo paths that no longer exist
(checked against `git ls-files`); 19 over 20 KB (50–72 KB "initiative" status documents); the index alone is 17 KB (~4.4k tokens) in every Kalendir chat; and 78 new orphans were written in December alone. 601 of the 649 project dirs are loom worktrees, but only one had memory of its own (2 files stranded where the project's other chats never see them).
- **What "active" means** (the panel says it): (1) *always loaded* — your global `~/.claude/CLAUDE.md` + rules, the project's `CLAUDE.md` / `CLAUDE.local.md` / `.claude/rules/*`, and the memory **index**; (2) *on demand* — topic files the index points to; (3) *dead* — files nothing points to (orphans) and index lines pointing at missing files. The header shows the always-loaded token cost (bytes/4, shown as "~").
- **`core/memory.py` + `server/memory_api.py` + the sidebar's `◈ memory` panel.** Scopes: Global, every registered project, and stray memory dirs (a worktree's, with a note that the project's other chats never see them). Per file: type, size, age, tokens, indexed or not, and flags — `orphan`, `old` (> 90 d), `dead-refs` (≥ 3 cited repo paths missing and ≥ half of what it cites; only paths containing a `/` count — a bare `README.md` is ambiguous), `big` (> 20 KB), `new` (written after loom first looked: the review queue for agent-written memory), `changed` (you kept it, an agent edited it since).
  Actions: **keep**, **edit**, **archive**, **delete**, **add to index** (single files only; bulk-indexing the orphans would multiply every chat's cost — whether an orphan deserves to be always-on is the audit question), plus an **audit** stepper (keyboard: k/a/d/i/e, space to skip) over everything that needs review, and filters, sorting and bulk select for the 300-orphan case.
- **Safety, by construction.** The memory files stay Claude's: *keep* marks live in loom's SQLite (`memory_kept`; the first version used `memory_review.json`, imported once), **bound to the file's content hash** (an agent edit un-keeps it → `changed`), never inside the memory files. Archive and delete **move** the file (plus the index line it had) into `~/.loom/memory-trash/` — never `rm` — and the toast's **undo** / `restore` puts file and line back (refusing to overwrite a file that now exists). Every path is validated to be a memory file under `~/.claude/projects/*/memory/` (symlinks resolved) or a known instructions file.
  **Edits are optimistic-concurrency checked**: a save quotes the hash of the content the draft started from and is refused (409) if the file changed since — agents write memory too. The repo's `CLAUDE.md` / rules are shown **read-only** (they are checked-in code: edit them in your editor, review them in git).
- **Agent-written memory is reviewable, not gated.** Loom cannot intercept Claude's own writes, so instead of an approval gate (which would block agents) new memories land in a "new" queue you can audit, and everything is reversible. A true gate (hook-based staging) is a possible later step.
- **A bug the browser test caught:** the editor saved with the file's *current* hash, which a silent background refetch had already replaced with an agent's new hash — so a stale save overwrote the agent's line (the server's check was right; the client quoted the wrong hash). The editor now captures the base hash when editing starts, never refetches behind an open editor, and offers an explicit `reload latest`.
- **Verified.** 48 checks in `tests/test_memory.py` (the first test in the repo; standalone, isolated HOME + a real git repo): scopes incl. worktree strays, every flag, keep/changed, read/write rules incl. path escapes and symlinks and stale-hash refusal, archive/delete/restore incl. index lines and name collisions, add-to-index, the HTTP layer. Read-only against the real `~/.claude` (loom state in a temp dir): overview of 9 scopes in 0.3 s, Kalendir 521/367/147/66/19 as above. In the browser on **synthetic memory under a fake HOME** (never the real one): panel, filters, viewer, the edit-vs-agent race (refused, agent's line kept, `reload latest`, then a clean save), bulk archive + undo (verified on disk), the audit stepper by keyboard (kept / archived / indexed / deleted / skipped — each checked on disk), Global and stray scopes.
- **Not done / limits.** Nothing verifies a memory's *claims* beyond cited paths (a Haiku check would be a natural next step, like the PR scout); no duplicate/contradiction detection; no "which memory did this chat see"; no CLI (`loom memory`); the token figure is bytes/4; dead-ref detection needs a git repo; Claude Code's own rules for how much of the index it loads were not verified here — the panel reports sizes, not truncation.

## D50 — Agents know themselves and can change anything about themselves; data lives in SQLite, the browser keeps only preferences (2026-12-29)
**The goal (the user's):** agents deeply integrated with the harness and self-aware — able to act on anything the user tells them about *themselves* ("work with X, they're the manager", "file yourself under Launch", "keep notes on …") without the user clicking anything — and **all data-backed state in SQLite**; localStorage only for UI preferences. Two consequences: what an agent can *see* and *do* about itself must be complete, and nothing an agent needs may live in a browser.
- **Audit before the change (what an agent could do about itself):** see — `whoami` (no name / star / mute / hidden / tags / description / notes / artifacts / its own open questions to the user / dev stack); change — rename, star, mute, archive, categorize, lead, adopt/release (the last two weren't in the agent's instructions, so it didn't know they existed); **no command at all** for tags, description, hidden, pinning a PR; **chat notes lived only in the browser's localStorage** — invisible to agents, lost with the browser's data, different in every browser; Q&A existed only in the dashboard.
- **Notes → SQLite (`chat_notes`, `core/notes.py`).** The dashboard, `loom notes [set|append|clear|ls]` and `loom whoami` read and write one row, which carries `updated_by` ('user' or the agent's chat id — the panel says "edited by the agent") and a monotonic `updated_ms`. **A save quotes the `updated_ms` it started from and is refused (409 + the current note) if the note moved on** — the memory editor's lesson (D49), so an agent appending a line while you type can never be silently overwritten or overwrite you; `append` is one atomic statement (20 concurrent appends → 20 lines). The dashboard's store is server-backed behind the same hooks: debounced saves, a poll so an agent's edits appear, your draft kept when a save is refused and shown as an explicit choice (*use their version* / *keep mine*), and a **one-time import of notes a browser kept in localStorage** (adds only what the server lacks; the old key is set aside as a backup).
  The memory manager's review marks moved from `memory_review.json` to SQLite too (`memory_kept`, `memory_seen`; the old file imported once).
- **Agents are told, and can do it all.** The harness note (every agent's system prompt) now has a paragraph: you can see and change everything about THIS chat — `loom whoami` shows it all, with the command for each part (`rename|star|mute|hide|archive self`, `tag self`, `describe self`, `pin-pr self N`, `categorize self`, `notes`, `lead`, `adopt <manager> self` / `release self`, `chats qa self`) — and *when the user tells you something about yourself, do it yourself; don't ask them to click*. New commands: `loom notes …`, `loom chats tag|describe|hide|unhide|pin-pr|qa`. `loom whoami` is now the whole profile (`GET /api/chats/{id}/profile`, `core/selfview.py`; `--json` for data). `loom chats qa [ref] [-n N|--turn K]` is the D43 Q&A ported to Python (`core/qa.py`) so an agent can recall what it was asked after a restart or compaction.
- **Category membership is visible even when a chat is drawn under its manager elsewhere** (an agent that reports to a manager *and* files itself under "Launch" used to leave "Launch" reading `0 / drop chats here`): the category shows a dim `↳ Launch writer · under Launch manager` pointer and counts it.
- **Verified.** `tests/test_selfmanage.py` — 35 checks (notes: provenance, monotonic stamps, stale-write refusal, 20 concurrent appends, one-time import, the HTTP layer incl. 409 detail; the Q&A port incl. peers and queued messages; the profile) — and `tests/test_memory.py` 49 (now incl. the legacy import). **Real Haiku agents in an isolated server, told things about themselves in plain English with no command hints** (11 checks): one made itself a lead; the other made itself report to it, created and joined a category, renamed itself, tagged itself, set its description, starred itself, wrote to its notes (attributed to the agent), ran `loom whoami` and saw it all, **read a note the user wrote and answered from it**, and recalled its first instruction from its own Q&A. In the browser: the team and category the agents made, an agent's append appearing live ("edited by the agent"), a typed-over note refused with the banner and the draft kept, both ways out of it (verified on the server each time), and the legacy browser note imported.
- **What still violates "data in SQLite" — the migration plan** (not done; each is a separate, riskier job than adding a feature, which is why they were left when the rule did not yet exist):

| state | where it lives now | where it belongs | value / risk |
|---|---|---|---|
| chat overlay (name, star, archive, tags, description, team, spawned_by, last_report…) | `chats.json` | `chat_overlay` table, same `overlay_all/get/set` API | **highest value** (the heart of "agent self-state"; transactional merge, queryable by `reports_to`); touches every overlay reader — import once, keep the file as a backup |
| ~~tasks / worktrees / ports~~ | ~~`registry.json`~~ | **done in D53** — `tasks` | — |
| ~~categories + assignments + order~~ | ~~`categories.json`~~ | **done in D54** — `categories`, `category_assign` | — |
| ~~projects~~ | ~~`repos.json`~~ | **done in D54** — `repos` | — |
| sidebar manual chat order (drag to reorder) | localStorage `loom.sidebarChatOrder` | `chat_order` (it is arrangement DATA: ~800 ids, differs per browser) | medium |
| caches: PR createdAt, session index, usage snapshot, setup status | `pr_created.json`, `sessions_index.json`, `usage.json`, `setup/*.json` | SQLite cache tables | low (rebuildable) |
| UI preferences: folded categories / teams, hide-workers switch, active project, logs panel size, notify opt-in | localStorage | **stay local** | — |
- **Not done / limits.** The migration above. Notes have last-writer-wins *per save* with the conflict choice — no merging of two edits to the same lines. The notes panel polls every 10 s (and on focus), so an agent's edit shows within that. Q&A is read-only. An agent can edit other chats' notes/tags with `--chat`/refs, same as it could already archive or rename them (the harness note says to do that when the user asks).

## D51 — The chat overlay moves from `chats.json` into SQLite (2026-12-29)
The first row of D50's migration table, and the heart of "agent self-state": name, starred / muted / hidden / archived, tags, description, pinned PR, agent / model / effort, `spawned_by`, `reports_to`, `lead`, `last_report`, `turn_at`, `agent_session_id`… for every chat.
- **Why.** Every change rewrote the whole file — 135 KB, 663 chats on the real data — by a read-modify-write nothing locked (two server threads changing different chats at the same instant could lose one; every worker prompt stamps `turn_at`, so it was frequent); "who reports to X" scanned all entries; and it was the same pattern that caused the registry's lost updates (D47/D48).
- **How.** `core/overlay.py`, table `chat_overlay`: **the important attributes are real columns** (name, the booleans, `archived_at`, `reports_to` — indexed, `lead`, `tags`, `description`, `pr`, agent/model/effort, …) and every other attribute lives in a JSON `extra` column, so a new attribute needs no migration. `overlay_all()` / `get_overlay()` / `set_overlay()` keep their signatures (still re-exported by `core/sessions.py`) — a chat's overlay is the same plain dict, a key never set is absent, `None` clears a key, an explicit `False` is kept — so the ~75 call sites in 16 files did not change. `set_overlay` is one `BEGIN IMMEDIATE` transaction (read, merge, write; across threads **and** processes). Reads come from an in-process cache (the hot loops call `get_overlay` per chat); a write by this process refreshes it at once, a write by another is noticed within a second through a change counter in `overlay_meta`.
- **Migration, non-destructive.** The first touch imports `chats.json` in one transaction (marker in `overlay_meta`) and **leaves the file exactly where it is** — loom no longer reads or writes it; it is the backup. (Renaming it was the first version; dropped because a *second* loom still on the old code — your live one while a worktree's dev stack starts the new code on the same `~/.loom` — would find it gone, start a new file with one chat in it, and later lose the rest.) `loom overlay-export [path]` writes the overlay back out in the old format: the way back to an older loom. **Restart `loom serve` once after pulling; do not run old and new loom on the same `~/.loom` for long — the old one keeps writing a file the new one ignores.**
- **Verified.** `tests/test_overlay.py` — 25 checks: the import (None/False/[]/{}/unknown attributes/floats/unicode round-trip; once only; file untouched), the dict semantics (merge, None clears, False kept, copy on read), the columns and the `reports_to` index plan, **12 threads × 25 writes to different keys of one chat → every key survived**, another process's write seen within a second, export. **On a copy of the real `chats.json`: all 663 chats come back identical** (aggregates only), import + first read 14 ms, 13,260 `get_overlay` calls 4 ms, a write ~1 ms (was a full-file rewrite); a real `loom serve` on that copy served 905 chats with the archived flags and names matching the old file.
- **Not done.** The sidebar's manual order and the caches (D50's table; the registry followed in D53, categories and projects in D54). A column added later needs `ALTER TABLE` (the JSON `extra` is the no-migration path).

## D52 — Q&A you mark: ★ a question, the agent logs its answer through the API (2026-12-29)
**What the old Q&A (D43) did.** Header `Q&A` was a mode of the search panel: it read the whole transcript, made one card per message you sent (anything not from another agent) with the agent's "answer" picked by a heuristic (its last line, unless that is a throwaway like "Done." and a long one came earlier), the other lines/peer messages/tool calls collapsed. Nothing was recorded — it was recomputed from the transcript on every open — so it listed **everything**: "yea push", "open the screenshots again", "clean push it" next to the three real questions, and "the answer" was whatever came last. Not useful as something to *find* things in.
**The change (the user's):** you mark the questions worth keeping, **the agent knows** and answers on purpose through a loom API, and the Q&A list contains only those.
- **Marking — `$` (the user's choice, "like how `#` opens a way to link chats").** In the dashboard terminal, `$` typed as the very first character of a message (empty input) is swallowed and types **`★ `** instead — the visible marker the server keeps (`MentionPicker`'s key handler, next to `#`/`@@`; claude's input does nothing with `$`, so nothing flickers). Mid-message `$` (`$HOME`, `US$5`) types normally; **`$$`** takes the `★ ` back out and types one literal `$`; Backspace twice removes the marker and makes `$` live again. Because the marker is in the text, there is no server-side state to arm or expire and it works for every agent (the harness note covers agents with no hook); `★` or `q:` typed by hand work anywhere. A message from another agent / from loom never counts. (First version: ⌥Q armed the *next* message server-side with a 30-min expiry — removed when `$` replaced it: two mechanisms and a stale-arm state were not worth it.) Only these are kept; nothing is inferred.
- **Telling the agent.** The `UserPromptSubmit` hook (`workspace.prompt_context`) files the question in `qa_pins` (SQLite; the ★ stripped) and attaches a `<loom-qa>` note to *that* message: which Q&A it is and the command to log the answer. The harness note tells every agent about ★ in general (and for agents with no hook, `loom qa add`).
- **Answering on purpose.** The agent answers in chat as usual, then at the end of the turn runs `loom qa answer <pin> <<'EOF' … EOF` (`POST /api/chats/{id}/qa/answer`; `X-Loom-Chat` = the chat → stored as the agent's). It is asked for a **standalone, skimmable** version — conclusion first, ~150 words, no narration — so the list is a digest, not a copy of the chat. `loom qa` lists the pins; `loom qa add "<q>" "<a>"` keeps one on its own initiative; `loom whoami` shows how many are kept and which are *waiting* for its answer.
- **If it forgets.** The `Stop` hook starts `qa_stop`: a pin still unanswered gets the agent's last message as its answer — taken once the transcript's last message is the same on two reads (the hook fires before it is flushed) and is newer than the question — **labelled `auto`** in the panel. The list is never a pile of empty questions.
- **The panel.** `★ Q&A` side panel (like notes; persisted open/closed): newest first, `#n`, time, the question, the answer with "show the full answer", who wrote it (*answered by the agent* / *auto: the agent's last message — it logged no answer* / *edited by you*), `jump ↗` (scrolls the terminal to where you asked), copy, edit, remove (the conversation is untouched); polls (3 s open / 8 s closed). **Editing by hand is final:** a user-edited answer is `user` and an agent logging again gets a 409 — it never clobbers it (the D49/D50 stale-write lesson). Emptying an answer puts the pin back to "waiting".
- **Removed:** the search panel's Q&A mode and `qaModel.ts` / `QaList.tsx`. `core/qa.py` (turns from the transcript) stays for the agent's `loom chats qa` — "what was I asked" after a compaction, a different thing.
- **Verified.** `tests/test_qapins.py` — 33 checks (what counts as marked, incl. a later ★ / "faq:" / peer messages; the hook files one pin and attaches the note, even when seen twice; answer defaults and 404/400/409 cases; the user's edit survives the agent; fallback ignores an earlier turn's message, never replaces a logged answer; the Stop task end to end on a transcript file). **Real Haiku agent, real `loom serve`:** `★ What is 17 times 23?` → pin, the agent ran `loom qa answer` (answered_by `agent`, 391); a plain "Say hi" kept nothing; `★ 2 plus 2 … don't run any commands` → answered by the **fallback** (`auto`). **Browser (real terminal, real agent):** typing `$` on an empty input writes `★ ` (also straight after a page load — xterm's own replies to the agent's terminal queries had been marking the input as "touched" and swallowing the trigger until `TERMINAL_REPLY` was ignored; the same bug would have affected `#`); `$ what is 6 times 7?…` + Enter → pin (question without the ★) → the agent ran `loom qa answer 1` → shown in the panel; Backspace ×2 then `$` re-triggers; `$$` types a literal `$`; `$5 budget and $HOME` types as is; the panel shows exactly the kept questions with the right attribution, `jump` scrolls the terminal and flashes "Q&A #1", an edit is stored as `user` and shown "edited by you".
- **Limits.** `$` only exists in the dashboard's terminal (elsewhere write `★` / `q:`); it needs the terminal's input to be empty and untouched since the last Enter / ^C / ^U (paste or cursor moves make the state unknown → `$` types normally, never a false trigger). A marked message sent while the agent is busy is kept when the hook sees it (when claude picks it up). Answers are plain text (no markdown rendering). Another agent that sends you a question doesn't count; to keep one you are asked from an agent, mark your own message. Existing agents only learn about ★ at relaunch — the per-message `<loom-qa>` note works at once for Claude chats.

## D53 — The task registry moves from `registry.json` into SQLite; a port offset is chosen inside the insert (2026-12-30)
Row 2 of D50's migration table, and the file behind the lost updates found in D47/D48.
- **The problem.** `registry.json` (586 tasks, 327 KB on the real data) was rewritten in full on every change by a read-modify-write: a writer holding a stale snapshot of ALL tasks overwrote another's change to a different task (how archived chats got port offsets handed back, D47). And the places that read a task, changed a field and wrote the whole task back (`release_ports`, `stop_task`, adopting a chat, `start_task`'s final write…) could undo a concurrent change to the same task. The port pool is 300 offsets and was allocated as read-what-is-taken → pick → write-later: two chats created at the same instant (a lead spawning workers — D48 — or the CLI and the server) could be given the same offset.
- **How.** `core/registry.py`, table `tasks`: real columns for everything that is queried or changes (`state`, `chat_id` — indexed, `pr`, `note`, `port_offset` — indexed, `port_backend`, `port_frontend`, paths, timestamps), the running dev-stack processes as a JSON column. `list_tasks / get_task / upsert / update_many / delete` keep their shape and return the same `Task` models. **New:** `update(id, fn)` — apply `fn` to the record as it is *now*, in one `BEGIN IMMEDIATE` transaction (across threads and processes; `loom new` in the CLI writes tasks too); `insert(task, allocate=fn)` and `allocate_ports(id, fn)` — the offset is chosen from the offsets taken *inside the same transaction as the write*; `taken_offsets()` straight from SQL. Converted: `create_task` (insert + settle), `release_ports`, `reallocate_ports`, `start_task`/`stop_task`/`stop_services`, the chat-adoption write in `api.py`. Reads come from an in-process cache; our own writes refresh it at once, another process's within a second (change counter in `tasks_meta`), and `get_task` asks the database for an id the cache doesn't know — so a task another process just created is never "missing". A no-op `update` doesn't bump the counter.
- **Migration, non-destructive** (as D51): the first touch imports `registry.json` in one transaction, once (a malformed entry is skipped and counted instead of bricking startup), and **leaves the file where it is** — the backup, never read or written again. `loom registry-export [path]` writes the old format back. Restart `loom serve` once after pulling; don't run an old and a new loom on the same `~/.loom` for long.
- **Verified.** `tests/test_registry.py` — 42 checks: the import (every field kind incl. ports/services/unicode/None, malformed entry skipped, file untouched, once only); the `Task` semantics; columns + index plans; **12 threads × 25 read-modify-writes of the same task → none lost**; **24 threads creating at the same instant: every task gets its own offset — and a control run of the OLD read-then-write pattern under the same load hands the same offset to several, so the test would catch a regression**; allocation failure inserts nothing; a task created by another process is found at once; and the manager flows with real subprocesses — `create_task` on a scratch git repo, `release_ports` / `reallocate_ports` / `reclaim_archived_ports`, `start_task` (two real services) → `stop_services` → `stop_task` (the processes are gone), `ArchivedChat` still refuses. **On a copy of the real `registry.json`: all 586 tasks come back identical**, import + first read 14 ms, 2,000 `get_task` 3 ms, a write ~1 ms (was a 327 KB rewrite). **Real `loom serve` on copies of the real state:** `/api/tasks` serves all 586 with the same branch / worktree / chat link / port offset (strict); **8 concurrent `POST /api/tasks` → 8 distinct offsets, none already held**; archive (`PATCH /chats/{id}`) frees the offset, unarchive hands back a free one; no two tasks share an offset; the data survives a server restart; the old file untouched.
- **Not done.** The sidebar's manual order and the caches (categories and projects followed in D54). A column added to `Task` later needs an `ALTER TABLE`. (A SIGTERM'd server can hang on open websockets — seen in the restart test — `~/.loom/uprev.sh` escalates to SIGKILL after 20 s; everything it holds is in SQLite or written atomically.)

## D54 — Categories (and which chat is filed where) and the project list move into SQLite (2026-12-30)
Rows 3 and 4 of D50's migration table — the last two data stores that were still JSON apart from the sidebar's manual order and the caches. After D51 (chat overlay) and D53 (task registry), every piece of chat / task / category / project STATE an agent can read or change through the loom CLI lives in `~/.loom/loom.db`.
- **Why.** Same pattern as the others: a whole-file read-modify-write (`categories.json` 24 KB / 47 categories / 261 assignments; `repos.json` 5 projects) under one in-process lock — which does not cover the `loom` CLI process or a second server — and agents now create and file categories on their own (D50, D48), so concurrent writers are normal: two agents asked to "file yourself under Launch" at the same moment each found no "Launch" and made one.
- **How.** `core/categories.py`: `categories` (`id`, `name`, `repo`, an explicit **`position`** — display order, new ones go first as MIN-1, `set_order` re-deals the slots the moved categories already held so every other category keeps its place — and `archived` / `archived_at` / `archived_with` JSON) and `category_assign` (`chat_id` PK → `category_id`, indexed). `get_state()` / `find` / `category_of` / `add` / `update` / `archive` / `restore` / `remove` / `set_order` / `assign` / `import_state` keep their signatures and the `{"categories": […], "assign": {…}}` shape (the ~25 call sites did not change); **`find_or_add` is now one transaction** — N agents creating "Launch" at the same instant get one category. `core/repos.py`: `repos` (`name`, `root`, `base_branch`, `hidden`), listed alphabetically as the old sorted file read back; `register` checks the name clash and upserts in one transaction (re-adding un-hides, as before). Reads come from an in-process snapshot that our own writes drop at once and other processes' writes invalidate within a second (a version counter per domain in the new `meta` table; helpers `db.meta_version` / `meta_bump`).
- **Migration, non-destructive** (as D51/D53): each store imports its JSON once, in one transaction (malformed categories, duplicate ids and assignments to missing categories are dropped exactly as the old reader did), and leaves the file where it is — the backup. `loom categories-export [path]` / `loom repos-export [path]` write the old format back. Restart `loom serve` once after pulling; don't run an old and a new loom on the same `~/.loom` for long.
- **Verified.** `tests/test_categories.py` — 45 checks: import fidelity incl. order, archive fields and the malformed/duplicate/orphan entries; get_state copies; add (first, idempotent with a dashboard-minted id); find; update; assign / move / unassign / unknown; archive → `archived_with` deduped, assignments kept → restore returns exactly those; remove; **set_order slot semantics**; `import_state` merge and idempotence; column + index plans; **8 threads × (15 adds + 30 assigns) lose nothing**; **12 threads `find_or_add` the same name → exactly one category**; another process's write seen; export keeps order; and for projects: alphabetical import, hidden, register / re-register / name clash / non-repo, 10 concurrent registrations, another process (`loom repo-add`) seen. **On copies of the real files: 47 categories in the same order with 261 assignments and the 5 projects come back identical** (12 ms import; 2,000 `get_state` 15 ms). **Real `loom serve` on those copies** (strict): `/api/categories` and `/api/repos` equal the old files; POST / PATCH / PUT order / PUT assign / archive (2 real chats) / restore / DELETE through the real routes; hide / re-register / 404 a project; after a server restart the whole state is identical; the old files untouched.
- **A hazard found while testing (not a loom bug, a test-method one).** `monitor._reap_sweep` runs on the first tick at startup and stops any task idle ≥ 12 h (or with an archived chat) that has no open terminal in THIS server — `stop_task` kills whatever listens on the task's recorded ports. A test server started on a COPY of the real `registry.json` (as my D53 end-to-end did) would reap the user's REAL dev servers. I checked afterwards (every reap-eligible real task still had a listener that predates the test: no damage found), and the rule is now: never load a copy of the real registry into a test server (an empty one, tasks created through the API, or `LOOM_REAP=0 LOOM_SUPERVISE=0`); this end-to-end used no registry and had both switched off.
- **Not done.** The sidebar's manual chat order (`loom.sidebarChatOrder`, localStorage — it is arrangement DATA, ~800 ids) and the caches (`sessions_index.json`, `pr_created.json`, `usage.json`, `setup/*.json`) — D50's last rows. A column added later needs an `ALTER TABLE`.

## D55 — Machine vitals in the chat header: CPU, memory, disk, and what holds the memory (2027-01-01)
- **Why.** loom runs dozens of agent CLIs, their helpers and dev servers on one machine, and the thing that runs out is memory — without a sign in loom. On 2027-01-01 a 48 GB Mac carried 81 GB of demand: 26 GB in 56 chats (47 idle for days), 24 GB in one leaking Docker Desktop process. Finding that took an afternoon of `top` and `footprint`; the user asked for loom to show it.
- **What.** A chip next to the usage chip — `cpu 17% · mem 71% · disk 80G`, each part green / amber / red — and a popover: the three meters; **what holds the memory** (loom's chats as one line, the dev servers loom started, then the biggest apps); and **the chats by memory**, each with its own dev servers counted in, a click away. A chat whose agent is closed but whose dev servers still run is listed as such.
- **How.** `core/sysstat.py`, macOS only (`supported: false` elsewhere), kernel figures, nothing estimated: CPU busy % from `host_statistics` tick deltas between polls; memory from `vm_stat` (used = app + wired + compressor, as Activity Monitor counts it — file cache is not "used"), swap from `vm.swapusage`, pressure from `kern.memorystatus_vm_pressure_level`; disk from `shutil.disk_usage`; per process `proc_pid_rusage`'s **`phys_footprint`**, not RSS — RSS leaves out compressed and swapped pages, so the 56 idle chats above read 9 GB by RSS and 26 GB by footprint, and 26 is what closing them gave back. A process is charged to a chat by walking up its parents to that chat's `pty_server` daemon (agent side) or to a dev-service pid (stack side — only pids this loom run spawned, `process.spawned_this_run`, since one read back from the registry may have been reused); the rest of what the server spawned is "dev servers"; everything else is grouped by app (`Foo.app` → "Foo"). `GET /api/system` (sync, so it runs in the threadpool and never blocks the terminal's event loop) measures at most once per 5 s — about 80 ms for ~1,000 processes: one `ps`, one `vm_stat`, one `sysctl`, a syscall per pid.
- **Colors.** CPU amber ≥ 80 % busy, red ≥ 95 %. Memory amber at 80 % used or kernel "warn", red at 92 % or "critical" — both, because on the day above the Mac was unusable at 96 % used while the kernel still reported "normal". Disk amber under 10 % free, red under 5 %.
- **Verified.** `tests/test_sysstat.py` — 43 checks: the `vm_stat` / swap / tick parsers on captured output; daemon detection (an agent whose prompt merely mentions `pty_server` is not a daemon); app naming; attribution on a synthetic tree (agent side, stack side, a stack that outlived its agent, the server's other children, an unreadable process, a parent loop, no double counting between the chats line and the dev-servers line); the pid → chat map trusting only this run's pids; and a live measurement through the endpoint (sections present, memory adds up, second poll cached, under a second). `phys_footprint` was compared with Apple's `footprint` tool on five processes: identical. Seen in the real dashboard (Vite on a spare port, `/api/system` from a side process, everything else proxied to the running server).
- **Not done.** Linux. Dev servers started by an EARLIER loom run (orphaned to launchd) show under their runtime's name (`python`, `node`), not under their chat. No history or alerts — it is a gauge. No `loom system` for agents yet (they could check before starting a heavy run). Disk is the home volume only: not loom's worktrees or Docker's disk image by themselves.

## Non-goals
Rebuilding the agent/session-orchestration commodity layer; running a target repo's
DB migrations (human-only); remote/multi-machine (local-only); per-worktree dev DBs (D2).
