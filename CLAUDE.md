# CLAUDE.md — loom

Orientation for any AI agent (or human) picking up work in this repo. Read this
first, then the deeper docs in `docs/`.

## What loom is

A **local-first orchestrator for working on many agent coding tasks at once**.
Two halves:
1. **Worktree tasks** — each task = a git worktree on its own branch, with
   deterministic ports + isolated test runs, so you can work/test several
   branches in parallel without checkout conflicts.
2. **In-browser agent TUI client** — the **real** interactive `claude`, `grok`,
   or `codex` CLI (chosen at task/session create, locked per chat), hosted
   server-side (a detached `pty_server` daemon, "smooth scroll") and bridged to
   xterm.js over a WebSocket (so every slash command / permission prompt / feature works with zero
   reimplementation), plus a chat manager that indexes `~/.claude`,
   `~/.grok/sessions`, and `~/.codex/sessions` history. The goal is to **replace the agent terminal as a
   UI** and let you run/▸switch between multiple chats.

A personal tool, shared as-is. Repo: `github.com/allenye66/loom`.

## Run / dev

- **Python** via `uv`, **JS** via `bun`. Prereqs checked by `loom doctor`.
- Run the app: `uv run loom serve` (from the repo root) → http://127.0.0.1:8787
  (serves the built dashboard + the API/WS).
- **Two critical gotchas when iterating:**
  - **Backend (Python) changes need a server restart** — there is no hot-reload
    (`Ctrl+C`, re-run `uv run loom serve`).
  - **Frontend (dashboard) changes need `bun run --cwd dashboard build`** and a
    **browser hard-refresh** (`Cmd+Shift+R`) — the server serves `dashboard/dist`,
    and the browser aggressively caches the hashed bundle.
- Typecheck/build the dashboard: `bun run --cwd dashboard typecheck && bun run --cwd dashboard build`
- **Run loom from a plain terminal, not from inside a Claude Code session** —
  a nested `claude` inherits `CLAUDECODE`/`CLAUDE_CODE_*` env and auto-approves
  tools (see `docs/CLAUDE_AGENT_SDK_NOTES.md`).

## Architecture at a glance

- **Backend** (`loom/`): FastAPI + Typer. `cli.py` (commands), `server/`
  (HTTP + `/api/ws/term` WebSocket), `core/` (the logic). State lives in
  `~/.loom/` (JSON registries + logs), never committed.
- **Frontend** (`dashboard/`): React + Vite + Tailwind v4 (bun). TanStack Query
  for REST, a raw WebSocket for the live terminal.
- **Live terminal** (`loom/core/terminals.py` ↔ `dashboard/src/term/`): each chat
  is a real agent CLI (`claude` | `grok` | `codex`, from overlay `agent` via
  `core/agents.py`) hosted so it survives browser disconnects *and* loom restarts —
  **pty**: a detached `loom/core/pty_server.py` daemon on `~/.loom/pty-sockets/`,
  inline renderer, xterm owns scrollback (smooth scroll/select). It's the only host
  loom starts; the legacy **tmux** host (fullscreen agent in `loomx-<chat_id>`) is
  used only for a classic session that is still alive, until it exits.
  `/api/ws/term` attaches as a subscriber, fanning raw bytes to xterm.js.
  Per-worktree ports/logs are injected via `core/runtime.py`.

Full code map + data flow + the WS protocol: **`docs/ARCHITECTURE.md`**.

## Key conventions / gotchas (don't relearn these the hard way)

- **Never trust or signal a `.pid` sidecar's PID on its own** — PIDs get recycled and macOS has no `/proc`; `pty_server.daemon_state` proves a PID is *this socket's* daemon from its argv (D41), and `kill_session` signals nothing it can't prove.
- **Terminal sessions run on the pty host** — it needs no tmux (a detached
  `pty_server` daemon keeps `claude` alive across loom restarts); the legacy **classic
  tmux** host only drives a still-live old session. Both scrub `CLAUDECODE`/`CLAUDE_CODE_*`
  from the child so the nested `claude` doesn't inherit auto-approve (see
  `docs/CLAUDE_AGENT_SDK_NOTES.md`).
- Terminal sessions launch with xhigh effort and the CLI's default model (plus
  agent-specific flags from `core/agents.py`), unless the chat pins its own
  (overlay `model` / `effort`, set by `loom chats spawn` — default: the spawning
  chat's). Agent is chosen when creating a task (`agent: claude|grok|codex`) and
  stored sticky in the chat overlay — never switch mid-session.
- The chat manager treats agent transcripts as **read-only** truth
  (`~/.claude/projects/**/*.jsonl`, `~/.grok/sessions/**`,
  `~/.codex/sessions/**`) and keeps user state (star/archive/tags/name/agent)
  in the chat overlay (`chat_overlay` table of `~/.loom/loom.db`, D51 — it was `chats.json`).
- **Codex has no `--session-id`** — it mints its own uuid, so the chat overlay
  binds the discovered native id as `agent_session_id` post-launch (notify hook
  → rollout cwd-scan) and resume goes through `codex resume <that id>`. See
  `docs/DECISIONS.md` D17 before touching that flow.
- **loom is self-aware (D20)**: every chat's agent is told (system-prompt `<loom-harness>` note)
  it can drive loom with `loom chats …` / `loom categories …` / `loom whoami` / `loom projects`
  (`loom/harness.py`, a thin client of the running server), scoped to the chat's own project
  unless told `--project` / `-A`. Categories are server-side (SQLite, D54).
  Archiving a chat also stops its agent.
- **A chat's loom id and its claude session id can differ** (claude's background daemon can hand a chat
  another session — D23). `sessions.bind_session` records the real one (`agent_session_id`), the index
  re-keys that transcript to the loom id, and resume uses it. Don't assume transcript filename == chat id.
- Match the existing code style; keep Python imports at top of file.

## Docs

- `docs/ARCHITECTURE.md` — modules, data flow, WS protocol, state files.
- `docs/DECISIONS.md` — design decisions + rationale (read before changing direction).
- `docs/CLAUDE_AGENT_SDK_NOTES.md` — **verified** SDK/CLI/transcript facts (with sources). Trust this over training data.
- `docs/SESSIONS_DESIGN.md` — chat manager / session indexing design.
- `README.md` — install + quickstart.

## Status

**Working today:**
- **Worktree tasks** — worktree + deterministic ports + isolated test runs per branch
  (from the CLI, or `+ new` in the sidebar).
- **In-browser terminal** — the real `claude` / `grok` / `codex` TUI on the pty host,
  surviving browser disconnects + loom restarts; `?chat=<id>` deep links.
- **Projects** — the sidebar shows one registered repo at a time; switch, add, or **hide** (reversible,
  D26 — nothing deleted, undo toast, restore from the "hidden" list) one from
  its header (any git repo — a `.loom.yaml` is optional; without one: no dev services, base
  branch = git's default). Categories are per project.
- **Sidebar-first shell** — the chat rail *is* the app (no separate Tasks/Chats pages):
  loom's task chats with active/archived tabs, search, drag-to-reorder (shift-click several chats to drag them together), collapsible
  categories, per-chat needs-you / working status, notes, double-click-to-rename (sidebar row,
  category name, or the open chat's header title), and a ⌘K palette to jump to any chat in any project.
  Archive / unarchive / delete-worktree are instant (optimistic UI; the agent + dev-stack stop runs in
  the background, D21), and a new chat shows a creating… row + pane, then "starting <agent>…".
- **Category message boards + `@@` mentions** (D22) — chats in one category share a board
  (`loom board post|read|wait`, a dashboard modal with unread badges); each Claude message gets only
  the context that matters via a `UserPromptSubmit` hook (roster, unread posts, resolved `@chat`
  mentions — nothing when there's nothing new); `@@` in the terminal opens a chat picker. Boards are
  **on by default** (D36; the user can turn one off per category from the ▤ on its header, or `loom board disable`); chats are told.
- **Attention layer** (D24 → D28) — **agent-pushed** notifications: an agent that needs the user's decision runs
  `loom notify "<question>"` → desktop notification (opt-in, per-chat mute) + the bell's **notification panel**
  (reply inline or jump to the chat; the agent is told which question the reply answers) + `(N) loom` tab badge.
  **PR-conflict awareness** is for agents only (no UI): open PRs by chats in a category are tested pairwise and each
  agent is told through its per-message context. `⌘Z` undo in the input box; `#` as the chat-mention trigger.
- **Category archive** (D30) — archive a category (⊘ on its header, `loom categories archive`): all its chats are archived,
  its message board and roster are kept, and restoring the category — or any one chat — brings it back; deleting a
  category now purges its board. Chat search matches PR numbers (`#2140`, `PR 2140`, a PR URL); `+ new` can file the chat
  in a category.
- **Find a session** (D31/D33) — the sidebar's "⌕ find a session" (or `loom find "<description>"`): describe work you did (what it did, roughly when)
  and Haiku searches a background-built **session index** (per-session facts + Haiku summaries in SQLite, full-text) plus your PRs on GitHub, then checks the
  finalists' raw logs for quotable evidence — archived chats included. The index fills itself in the background (cheap, capped, pausable: `loom index`).
- **Artifacts** (D34) — what a chat *produced* (HTML reports, published claude.ai artifacts/docs, decks, PDFs, preview URLs) is logged per chat so you can find it
  without searching the conversation: agents run `loom artifact add <path|url> -t … -n …`, loom finds published Artifacts / report-like files in the transcript on its own,
  and the Haiku session summary (D33) adds verified claims. Files get a durable copy in `~/.loom/artifacts/` (served sandboxed, by id). The chat header's `▦ N` opens a
  per-chat drawer; the sidebar's "▦ artifacts" searches across all chats; Find a session matches on them too.
- **API-error recovery** (D45) — when Claude's turn dies on an API error (dropped connection, 529, timeout, "computer went to sleep"…) loom nudges the agent with a tagged "continue" and backs off exponentially (15 s ×2, cap 10 min, 8 tries ≈ 36 min), then alerts you; a usage / weekly / model limit, expired login or too-long conversation is never retried — an alert
  straight away says why and what to do. An agent process that dies mid-turn is restarted and nudged (3 tries). The chat header shows the state (`retry now` / `stop`), the sidebar a chip, the bell an `alert` (no reply box). A retry is only sent while the chat is still stuck on that error and nobody is typing in it; you typing, archiving, or `stop` ends it.
  Only a *recent* error (< 30 min) starts an incident — a restart never wakes abandoned chats. `LOOM_AUTORETRY=0` turns the nudges off (alerts remain); every decision is in `~/.loom/logs/recovery.log`. Agents launched before this need a `↻` restart to pick up the `StopFailure` hook.
- **Fast under load** (D46) — the transcript index (`sessions.build_index`) is read from memory and refreshed by ONE background thread (≤ every 2 s); no request ever parses a transcript, and a transcript that grew is resumed from
  its last byte offset instead of re-parsed (it used to re-read every changed 60–200 MB transcript per request, which froze unrelated endpoints — creating a chat — for a minute with ~50 live agents). `get_chat` catches up on a miss; `force=True` still blocks.
- **Archive frees the dev stack and the ports** (D47) — archiving a chat stops its dev stack and gives back its port offset immediately, even when its agent is still alive (it used to leave the stack up and later re-leak the offset: 180 of 300 were held by chats archived weeks ago,
  so creating a chat failed with "no free port offset"). Starting an archived chat's stack is refused (unarchive first); `manager.reclaim_archived_ports` repairs any miss at startup, after each reaper pass and before every allocation. Active chats with no stack running still hold an offset (open: allocate lazily).
- **Teams: leads and workers** (D48) — a chat can be a **lead** (`loom lead`, or `⚑ make lead` in its header); chats it spawns are its **direct reports** (`loom chats spawn`, `--independent` to opt out; `loom chats adopt|release` for existing ones) — independent of categories, so one category can hold several leaders. Direct reports nest under their lead in the sidebar (⚑ badge and a per-leader eye button that folds just that team — also in the leader's header; rows stay quiet: the button turns amber only when a report is blocked or asking — plus a top-level `workers` switch that hides every team). The user talks to the lead; **workers never need the user**: they report with `loom report`, a worker's `loom notify` goes to its lead (not your bell; `--user` forces it), a worker that ends its turn on a plain question is
  auto-relayed to the lead, and the lead passes your instructions on (`loom team --say`, `loom chats send`). Core in `core/teams.py`.
- **Memory manager** (D49) — the sidebar's `◈ memory`: what Claude remembers per project (`~/.claude/projects/*/memory/`), what is actually loaded into every chat (the index + CLAUDE.md/rules, with a token cost), and an audit of the rest — files not in the index (invisible to agents), old ones, ones citing code that is gone, big ones, new ones agents wrote since you last looked.
  Keep / edit / archive / delete / add-to-index per file or in bulk, an audit stepper (keyboard), undo from the toast; deletes go to `~/.loom/memory-trash/` (restorable), "kept" marks live in SQLite (`memory_kept`) bound to the file's hash, edits refuse to overwrite a file an agent changed meanwhile. CLAUDE.md files are shown read-only. Core `core/memory.py`; tests `tests/test_memory.py`.
- **Agents know and manage themselves; data lives in SQLite** (D50) — the rule: data-backed state is SQLite (`~/.loom/loom.db`), the browser's localStorage is for UI preferences only. Chat **notes** are now in SQLite (`loom notes`, the dashboard's notes panel, `loom whoami` — with who last edited, stale-write refusal and an explicit conflict choice; old browser notes are imported once). `loom whoami` is the whole profile (name, state, tags, description, notes, category, team, artifacts, your open questions, dev stack) and every part has a command
  (`chats rename|star|mute|hide|archive|tag|describe|pin-pr`, `categorize`, `lead`/`adopt`/`release`, `notes`, `chats qa self`); the harness note tells agents to do these themselves when the user says something about them. Still outside SQLite (plan in D50): the sidebar's manual order and the caches.
- **Categories and projects in SQLite** (D54) — `categories` + `category_assign` (display order is an explicit `position`) and `repos` replace `categories.json` / `repos.json`; `get_state()` / `list_repos()` keep their shapes; `find_or_add` is atomic (two agents creating "Launch" get one). Old files imported once and left alone; `loom categories-export` / `loom repos-export` write them back. After D51/D53/D54 all chat / task / category / project state is in `loom.db`; still outside it: the sidebar's manual order (localStorage) and caches. Tests `tests/test_categories.py`. **Test-server rule:** never load a copy of the real `registry.json` into a test server — its reaper/supervisor act on the recorded real ports (see D54).
- **Task registry in SQLite** (D53) — worktree tasks (`state`, `chat_id`, port offset, dev-stack processes…) are the `tasks` table (`core/registry.py`), not `registry.json`: one change = one atomic row write (it used to rewrite all 586 tasks with a racy read-modify-write). Use `registry.update(id, fn)` (applies `fn` to the CURRENT record) instead of get → modify → upsert, and `insert(task, allocate=…)` / `allocate_ports` so a port offset is chosen inside the transaction (two chats created at once can't share one). Old file imported once and left alone; `loom registry-export` writes it back. Tests `tests/test_registry.py`.
- **Chat overlay in SQLite** (D51) — name / star / mute / hide / archive / tags / description / team (`reports_to`, `lead`, `spawned_by`) / agent / model / effort… are columns of `chat_overlay` (`core/overlay.py`), not `chats.json`: one change = one atomic row update (it used to rewrite all 663 chats' 135 KB with a racy read-modify-write). `get_overlay` / `set_overlay` / `overlay_all` are unchanged for callers. The old file is imported once and left untouched (the backup); `loom overlay-export` writes the old format back. Restart `loom serve` once after pulling. Tests `tests/test_overlay.py`.
- **Q&A you mark** (D52, replaces D43's list-everything) — type `$` at the start of a message in the dashboard terminal (like `#` opens the chat picker, it is swallowed and types `★ ` — `$$` is a literal `$`, mid-message `$` is untouched); `★` / `q:` written by hand work anywhere. A hook tells the agent, which answers in chat and then logs a short standalone answer with `loom qa answer <pin>` (an API call; if it forgets, loom uses its last message, labelled `auto`). The header's `★ Q&A` panel lists only these (jump to where you asked, copy, edit — an edit is never overwritten by the agent). `my messages` and `↑ my msg` (⌘↑) skip messages other agents sent. Core `core/qapins.py`; the trigger is in `term/MentionPicker.tsx`; tests `tests/test_qapins.py`. (`loom chats qa` — the agent's view of what it was asked, from the transcript — is separate.)
- **`↻` redraw / restart** (D35) — the chat header's `↻` fixes a terminal that went wonky after a resize: *redraw* (instant, changes nothing) or *restart* the agent in place (same
  conversation, relaunched at the current width — inline text is hard-wrapped at print time, so only a relaunch re-wraps it). It asks first if the agent is mid-turn or you have unsent text.
- **Quote one chat in another** (D44) — select text in a chat (drag; ⌥-drag if the agent captures the mouse) and ⌘C: the clipboard gets
  just the text, and loom records where it came from. Paste it into another chat and send: claude's prompt hook attaches the source chat, the turn,
  the question that opened it and the text around it (once per quote per session); grok/codex get a one-line reference in the paste.
  `loom chats show <id> --around <item#>` reads more. Works from the copy-text panel too (exact position).
- **PR scout** (D29) — while you're on a chat, a per-minute scan links PRs the transcript scraper missed (branch→PR
  via `gh`, plus a gated Haiku read of the conversation).
- **Setup doesn't block chat creation** (D42) — a repo's `.loom.yaml` `setup:` (yarn install, uv sync, …) runs in the background with a timeout and a log (`logs/<task>-setup.log`); creating a chat waits ≤ 10 s for it (a fast setup is done by then — unchanged), a slower one lets the chat open with an
  "installing deps…" strip/chip (log, re-run, dismiss on failure). The agent is told it's still installing; dev-stack start refuses (409) and test runs wait until it's done. `setup_blocking: true` waits for all of it; `setup_timeout` (default 45 min) bounds each command; `loom new` blocks and streams;
  `loom setup [task]` re-runs it. A failed setup never makes the chat unopenable (it isn't `TaskState.error`).
- **PR status → agents** (D40) — loom already syncs each chat's PRs from GitHub (the dashboard chips), so agents are told: the harness note says not to run `gh pr view|checks|status` for state,
  `loom pr status [ref…]` answers instantly from loom's cache (also a line in `loom whoami`), and a *change* (checks fail/pass, review lands, conflict, merge) is attached to the agent's next message — once, from the cache only (a hook never waits on `gh`).
- **PR → author agent** (D27) — `loom chats pr <url|#N>` finds the loom chat that wrote a PR (created / pinned /
  head-branch evidence); `loom chats ask <id> "…"` asks it and prints the reply (read its `brief`/`show` first —
  asking interrupts it); messages an agent sends another chat are tagged as from an agent, not the user.
- **Harness** — agents drive loom themselves: `loom chats ls/show/brief/archive/close/
  categorize/spawn/send`, `loom categories …`, `loom whoami` (spawn = new worktree + chat already
  working on a handoff prompt).
- **In-chat tools** — dev-stack start/stop + FE/BE/test logs, transcript search,
  copy-text panel, ⌘↑/⌘↓ message jumps, image drop, PR badges, Claude usage chip, machine vitals chip (cpu / mem / disk + what holds the memory, per chat — D55),
  an archived chat you open shows `archived · unarchive` first in its header (one click, optimistic, rolls back with a toast on failure; the old `❯ terminal` pill is gone), **search that jumps** (header `search`: click a result and the terminal scrolls to and flashes it, a floating bar steps older/newer; `my messages` lists everything you sent — D39), `⧉ terminal` (a native shell on this worktree, or on the branch of any open PR — D37: it opens the worktree that already has the branch, else creates one). (The empty-state screen still has "open branch in editor"; the chat header's `✎ edit` was removed.)

**Open cleanup:** delete the legacy tmux host once no classic sessions remain, and the
unmounted `TasksView` / `TaskCard` / `ChatsView` components. See
`docs/ARCHITECTURE.md` § Roadmap.
