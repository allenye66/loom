# loom — Architecture

How the pieces fit, where the code lives, and how data flows. Pair with
`DECISIONS.md` (why) and `CLAUDE_AGENT_SDK_NOTES.md` (verified external facts).

## System overview

```
Browser (React dashboard)
  │  REST (TanStack Query)        WebSocket (/api/ws/term)
  ▼                               ▼
FastAPI app (loom/server)  ──────────────────────────────┐
  ├── REST API (tasks, repos, chats, transcript, doctor)  │
  └── one session per chat, on the pty host:              │
        pty ── AF_UNIX ── pty_server daemon ── agent CLI (inline renderer)
        (legacy: a still-live classic tmux `loomx-<id>` session keeps tmux)
        │
loom/core (logic)                      ~/.loom/ (state, gitignored)
  ├── manager  → worktree, ports,        ├── registry.json     (old task registry — imported once into loom.db, D53; the backup)
  │             process, tests           ├── chats.json        (old chat overlay — imported once into loom.db, D51; the backup)
  ├── sessions → agent transcripts      ├── sessions_index.json(chat index cache)
  ├── terminals → pty/tmux bridge        ├── repos.json        (old project list — imported once into loom.db, D54; the backup)
  └── registry/repos → JSON stores       ├── trash/ logs/ worktrees/ pty-sockets/
```

loom manages two things: **worktree tasks** (isolated dev/test stacks) and
**chats** (real `claude` / `grok` / `codex` CLI sessions, indexed from `~/.claude`,
`~/.grok`, and `~/.codex`).

## Backend code map (`loom/`)

| File | Responsibility |
|---|---|
| `models.py` | Pydantic models: `Task`, `TaskState`, `Ports`, `ServiceProc`. |
| `cli.py` | Typer CLI: `doctor, serve, repo-add, new, ls, rm, test, start, stop, claude` + the harness groups (`chats`, `categories`, `whoami`). `serve` runs uvicorn and exports `LOOM_API_URL` for the chats it launches. |
| `harness.py` | **The agent-facing harness** (D20): `loom chats ls/show/brief/archive/unarchive/close/star/rename/categorize/spawn/send/open`, `loom categories ls/add/rm/rename`, `loom board read/post/wait/ls` (D22), `loom whoami`, `loom projects`. Project-scoped: commands default to the caller chat's project (else the repo containing the cwd); `--project` / `-A` widen it; chat refs resolve across projects. A thin HTTP client of the running server (`LOOM_API_URL`); `self` = `$LOOM_CHAT_ID`; plain-text output, `--json` everywhere, `ls --ids` for piping. |
| `server/app.py` | `create_app()`: FastAPI, permissive CORS (localhost tool), mounts the router under `/api`, serves `dashboard/dist` at `/`. |
| `server/api.py` | All REST endpoints + the `/api/ws/term` WebSocket route. |
| `core/config.py` | `~/.loom` paths, `LOOM_API_PORT` (8787), and the per-repo **`.loom.yaml`** loader (`RepoConfig`). The file is optional: without one a repo is a plain project (no services/setup/ports) and `base_branch` defaults to git's default branch (`default_branch`: origin/HEAD, else local `main`/`master`, else the checked-out branch). |
| `core/registry.py` | Atomic JSON task registry (tempfile + `os.replace`). |
| `core/ports.py` | Deterministic `hash(branch)`→offset port allocation, collision-checked. |
| `core/worktree.py` | `git worktree` add/remove/status; `slugify`. |
| `core/process.py` | Process-group spawn (`start_new_session`), liveness, `kill_group`, port-scoped `kill_port`, `health_check`. |
| `core/manager.py` | Task lifecycle: `create_task` (worktree+alloc+setup), `start_task`/`stop_task` (Phase-2 dev servers), `remove_task`, `refresh_status`. |
| `core/tests.py` | Isolated test runs: `build_test_run` (render cmd/env from `.loom.yaml`), `serialize_lock` (file lock so concurrent runs don't clash on one shared test resource). |
| `core/doctor.py` | Preflight checks (git/uv/node + agent CLIs claude/grok/codex, one required; optional bun/tmux/gh/docker). |
| `core/repos.py` | **Projects**: the `repos` table in loom.db (name→root; D54, was `repos.json`). `register` takes any git repo (stored at its top level) and refuses a second repo with an existing name. | A project can be **hidden** (`hidden` flag, `set_hidden`; D26) — out of the dashboard, nothing deleted.
| `core/agents.py` | **Agent adapters** (claude \| grok \| codex): argv/env construction per CLI, transcript discovery, needs-you hooks. Codex extras: it mints its own session id (no `--session-id`), so loom binds the discovered native id into the overlay (`agent_session_id`) via the `notify` hook file / a rollout cwd-scan, and resumes with `codex resume <that id>`. |
| `core/sessions.py` | **Chat manager**: index `~/.claude/projects/**/*.jsonl` + `~/.grok/sessions/**` + `~/.codex/sessions/**` rollouts (mtime-cached), merge a local overlay, search, soft-trash, and `get_transcript()` (reconstruct a session into render items; claude + codex formats). Codex rows claimed by an `agent_session_id` binding are re-keyed to their loom chat id. Chat→task resolution: the `task.chat_id` link wins (homes adopted chats in their task's worktree), then worktree/repo cwd-prefix inference. |
| `core/runtime.py` | Per-worktree runtime context: if a session's cwd is inside a worktree, build its `LOOM_*` env (ports/log dir) + the `<loom-runtime>` system-prompt note. Project-agnostic. Also the `<loom-harness>` note every chat gets (`HARNESS_NOTE`, via `agent_note`) and `harness_env` (`LOOM_API_URL` + loom's bin on PATH). |
| `core/categories.py` | **Chat categories** (the sidebar groups), server-side in SQLite (`categories` + `category_assign`, D54 — was `categories.json`) so agents see them: add/rename/remove/order/assign, `find` by id or name within a project, and `import_state` (idempotent merge of a browser's legacy localStorage categories). |
| `core/sessindex.py` | **Session index** (D33): per-session facts (files, commits, PR titles, your messages) + Haiku summaries in `loom.db` (`session_index`, FTS5 `session_fts`); a background worker; `search()` (first pass), `snippets()` (raw-log excerpts); `/api/index/*`, `loom index`. |
| `core/artifacts.py` · `artifacts/*` | **Artifact registry** (D34): per-chat log of what a chat produced (HTML reports, published claude.ai artifacts/docs, decks, PDFs, preview URLs) in `loom.db` (`artifacts`, FTS5 `artifacts_fts`, `artifact_scan`); sources user > agent (`loom artifact add`) > haiku (verified claims from the D33 summary) > tool (incremental transcript scan); durable copies in `~/.loom/artifacts/`; sandboxed file serving by id; the chat's `▦` drawer + the sidebar's cross-chat finder; feeds Find a session |
| `core/findpr.py` · `findpr/*` | **Find a session** (D31/D33): describe it → Haiku understand → session index (FTS) + GitHub PRs → rank → verify with log excerpts; `POST /api/find-pr` job + poll; the sidebar "⌕ find a session" modal; `loom find`. |
| `core/draft.py` | **Unsent-draft tracker** (D32): per terminal session, is there text in the input box? Fed every byte written; surfaces as `draft*` in `/api/terminals` and the sidebar pencil. |
| `core/prlink.py` | **PR → chat** (D27): which loom chats created / were pinned to / are on the head branch of a PR (`chats_for_pr`), behind `GET /api/prs/chats`; used by `loom chats pr` / `loom chats ask`. |
| `core/events.py` | The agent lifecycle ledger fed by claude's hooks (`record`, `since`, `turn_states`) → `turn` in `/api/terminals`, and what `loom chats ask` waits on. |
| `core/inbox.py` · `server/inbox_api.py` | **Agent-pushed notifications** (D28): `loom notify` → the `inbox` table; list/reply/dismiss endpoints; the SSE stream also carries new items; `workspace._answer_note` tells an agent which question the user's message answers. |
| `core/setuprun.py` | **A worktree's `.loom.yaml` `setup:`, run safely and off the critical path** (D42): one thread per task runs the commands in order, each under `setup_timeout` (process-group kill), output teed to `logs/<task>-setup.log` (the log drawer's `setup` stream); `create_task` waits ≤ `GRACE_S` (10 s) or, with `setup_blocking: true`, for all of it. Status in `setup/<task>.json` (not the registry) with a heartbeat → a dead loom becomes `interrupted`, never "installing…" forever. `SetupRunning` / `wait_done` gate whatever needs a finished install (dev-stack start → 409, test runs wait, the supervisor skips). |
| `core/apierr.py` · `core/recovery.py` | **API-error recovery** (D45). `apierr.classify` reads the error text Claude printed (the record's `error` field can't separate a usage limit from server-side rate-limiting) → transient / usage / auth / model / context / other / unknown, with a label and advice; `last_error` is the newest conversation record in the transcript's tail if it's an `isApiErrorMessage` one. `recovery` turns a `StopFailure`/`Stop` hook, an unplanned process exit (`terminals.exit_hooks`) or a startup scan into an incident (saved in `loom.db`): a transient error gets a tagged "continue" nudge with exponential backoff (15 s ×2, cap 10 min, 8 tries ≈ 36 min; 3 for an unknown error; a crash 10/30/90 s), anything else an immediate `alert` in the inbox. Decisions are logged to `logs/recovery.log`. |
| `core/setupnote.py` | **Setup → agents** (D42): `note` (called from `workspace.prompt_context` for every chat) tells an agent once that deps are still installing (with the log path, and "that is not a broken repo"), once when it finishes, and always when it failed; a setup that finished before the agent ever heard of it is never mentioned. |
| `core/prnote.py` | **PR status → agents** (D40): `note` (called from `workspace.prompt_context` for *every* chat) attaches a changed GitHub status of the chat's own PRs to its next message — cache-only, never waits on `gh`; `live_statuses` behind `GET /api/prs/status` / `loom pr status`; `describe` renders one line. Reads `github.pr_status` (enriched with `review`, `failing`/`pending` check names, `checked_at`) via `github.peek` + `refresh_soon`. |
| `core/quotes.py` · `server/quotes_api.py` · `term/quotes.ts` | **Quoting one chat in another** (D44): ⌘C of a selection in a chat's terminal (or its copy-text panel) → `POST /api/quotes` → `record` finds the passage in that chat's transcript (`locate`: the selection's rows as letters-and-digits, the item holding most of them; the `❯` count after the selection, or the copy panel's exact item, tells repeated text apart) and stores it in `loom.db` (`quotes`) with the context computed now (chat, turn, the prompt that opened it, an excerpt). `note` (called from `workspace.prompt_context` for *every* chat) recognises a pasted quote from another chat in the next message and attaches where it came from, once per quote per agent session. grok/codex (no prompt hook): `term/quotes.ts` appends a one-line reference to the paste. `loom chats show <id> --around N` reads around it. |
| `core/radar.py` | **PR-conflict awareness** (D28, no UI): open PRs by a category's chats, `git merge-tree` per pair, cached ~40 s by the sweeper; `overlap_note` feeds each agent's context. |
| `core/prbranches.py` · `term/ShellMenu.tsx` | **Open PR branches → local worktrees** (D37): `list_open` (the repo's open PRs via `gh`, each with the local worktree already on its branch) and `open_branch` (reuse that worktree, else fetch the branch and `git worktree add` next to loom's others); `GET /api/pr-branches`, `POST /api/pr-branches/open`; the header's `⧉ terminal` picker. |
| `core/prscout.py` | **PR scout** (D29): per-chat scan — branch→PR via `gh`, then a gated Haiku read of the conversation; stored as `prs_scouted`. |
| `core/db.py` · `core/board.py` · `core/workspace.py` · `core/mentions.py` | **Category message boards (on by default, switchable off per category — D36) + workspace context** (D22). `db.py`: loom's SQLite file `loom.db` (WAL; one short-lived connection per call). `board.py`: append-only per-category posts + per-reader read cursors (seq assigned in a `BEGIN IMMEDIATE` transaction; `unread`, `summary`). `workspace.py`: what a chat is told about its loom workspace per message — a roster block (category + who else is in it; re-sent only when it changes), the unread board digest, and resolved `@mentions` — returned as `<loom-context>` text, or nothing. `mentions.py`: `@slug` parsing/resolution (exact slug → id prefix → unique slug prefix; only real chats match, so claude's `@file` is left alone). |
| `core/claude_session.py` | Native launcher (`open_session`/`resume_session` via tmux/Terminal.app). Powers the `loom claude` CLI and the `⧉ terminal` (plain shell in the worktree) button. |
| `core/terminals.py` | **The chat surface** (+ the harness's headless control: `start_chat` launches an agent with no browser — a brand-new session takes a startup prompt; `send_text` types a message through the input funnel, refusing over a draft; `close_chat`; `waiting_on` spots a startup prompt like Claude's folder trust). The surface: the *real* agent TUI (claude/grok/codex via `core/agents.py`) in the browser, bridged to WebSocket subscribers as raw bytes (xterm.js renders them). Host: `PtyTerminalSession` ("smooth scroll" — a detached `pty_server` daemon, inline renderer, xterm owns scrollback) is the only one loom starts; `TmuxTerminalSession` ("classic", legacy — fullscreen `claude` in `loomx-<chat_id>`) only drives a still-live old tmux session until it exits. Both survive loom restarts + browser disconnects. Uses `core/runtime.py` for the worktree env + system-prompt note. |
| `core/pty_server.py` | The pty backend's **persistence daemon**: runs one command under a PTY on an AF_UNIX socket, detached (`start_new_session`) so it outlives loom. Escape-protocol relay (`\x1c` framing: resize / snapshot / literal), 1 MB replay ring (alt-screen-filtered on replay), DA1/DA2 interception (answers device-attribute queries itself so xterm's auto-reply can't echo as garbage), and settle-aware snapshots (waits for the TUI to go quiescent before capturing). Stdlib-only; runnable standalone as `python -m loom.core.pty_server`. A daemon is *identified by its argv* (macOS: `sysctl` via ctypes; Linux: `/proc`) — `daemon_state` — before loom trusts or signals a `.pid` sidecar's PID (D41). |
| `core/monitor.py` | Dev-stack **supervisor + reaper** (background loop): keeps an open chat's task services up (restarts any that probe down, unless explicitly stopped) and reaps stacks whose chat is done. |
| `core/logs.py` | Per-task service/test logs under `~/.loom/logs/`: end-of-file tail + byte-offset incremental follow (never loads whole files). |
| `core/briefs.py` | **Status briefs**: compress a Claude transcript into a timeline (your messages incl. mid-turn `queued_command`s and question answers, agent prose, one line per tool call, computed idle gaps; tool outputs dropped), then one headless `claude -p --model haiku --no-session-persistence --json-schema` call → `~/.loom/briefs/<chat>.json` (brief + running cost). Refreshes only while the panel is open: on turn end (needs-you marker) or after 10 min of new work; ↻ forces. See D18. |
| `core/github.py` | PR state via the `gh` CLI with a short TTL cache (`GET /api/chats/{id}/prs`); never raises (`unknown` when gh is missing/unauthed). `created_prs` decides which PRs a chat created (transcript sightings × tool windows × GitHub `createdAt`, D19). |
| `core/perf.py` | Opt-in (`LOOM_PERF=1`) perf tracing to `~/.loom/perf.log`: slow requests + event-loop lag, for root-causing terminal lag. |
| `core/sysstat.py` | **Machine vitals** (D55, macOS): CPU busy % (host tick deltas), memory as Activity Monitor counts it + swap + the kernel's pressure level (`vm_stat`, `sysctl`), disk free, and every process's `phys_footprint` (`proc_pid_rusage`) charged to a chat (walk up to its `pty_server` daemon → the agent side; a dev-service pid this run spawned → that chat's stack), to loom's other dev servers, or to its app. One measurement per 5 s serves every poller; imports no loom state. |

## Frontend code map (`dashboard/src/`)

| File | Responsibility |
|---|---|
| `main.tsx` | Entry: React root + the TanStack Query client (5 s default poll; the terminal has its own WS). |
| `App.tsx` | The whole app: the always-present `ChatSidebar` beside the content pane — the open chat's `TerminalView`, or an empty state (first-run repo add, open-branch-in-editor, notes, doctor badge). No separate home/Tasks/Chats pages. Wrapped in `ChatProvider`. |
| `api.ts` | REST types + TanStack Query hooks (`useTasks`, `useRepos`, `useDoctor`, `useChats`, `useTrash`, `useUsage`, `useBrief`, `useTaskActions`, `useChatActions`). |
| `chat/ChatContext.tsx` · `chat/openChat.ts` | `ChatProvider`: the active chat (`open`/`close`), `?chat=<id>` sync (restored on load via `GET /api/chats/{id}`), and the global `NotesModal`. `openChat.ts` holds the contexts + `useOpenChat` / `useChatShell`. |
| `chat/ChatSidebar.tsx` | The chat rail, scoped to one **project**: the header's `ProjectMenu` switches projects (each with its chat count; remembered in localStorage `loom.activeProject`; opening a chat from another project switches to it) and adds any git repo. Lists that project's task chats (task link or a task-worktree cwd — not your whole history), active/archived tabs, search, drag-to-reorder (shift-click chats to select several — `N selected ✕`, esc clears — and dragging any one moves them all, in on-screen order), categories (Uncategorized pinned first, new categories just below it; click a header to collapse, drag it to move the category; double-click its name (or ✎) to rename, ✕ delete; drag a chat onto a group to file it), per-row needs-you / working status (`GET /api/terminals`), archive, `+ new` task + chat. Also exports the in-chat `DevStackBar` (dev-stack start/stop) and `OpenInIde`. |
| `board/*` | The category message board UI (D22): `boardApi.ts` (queries + post/seen + the open-board store), `BoardModal.tsx` (posts, post as you, "nudge" chips), `BoardButtons.tsx` (`BoardButton` on a category header with an unread badge; `BoardChip` in an open chat's header). |
| `term/MentionPicker.tsx` | Chat mentions (D22): `#` (swallowed — claude ignores it) or `@@` at a word start opens a picker (same-category chats first) and pastes `@chat-slug ` on Enter; literal `#`/`# `/`#123` stay typeable. |
| `notify/*` | The attention UI (D28): `inbox.tsx` (`NotifyBell` with count badge + `NotifyPanel` — reply inline / open chat / dismiss), `attention.tsx` (`AttentionNotifier` — tab badge + desktop notifications from the SSE `inbox` frames), `enabled.ts` (permission toggle), `mute.tsx` (per-chat mute). |
| `ui/toast.tsx` · `ui/icons.tsx` | Minimal toasts (`toast()`, `toastAction()` — a pending → ok/err note that replaces itself by `id`; used by the dev-stack start/stop so the click says what it is doing) and the small stroke icons (bell / slashed bell — no emoji in controls). |
| `notes/*` · `chat/activeProject.ts` | Per-chat notes (browser localStorage). The "all notes" modal and its count are scoped to the project the sidebar shows (`activeProject.ts` publishes it; `useProjectNotes` resolves each note's project from its chat/task/cwd and remembers it on the note; notes of unknown project stay visible; a toggle shows other projects'). Each note also shows whether its chat is **active / archived / gone** (resolved from the sidebar's active + archived chat lists; the archived list is fetched only while the modal is open) with filter chips; a deleted chat's note has no "open chat". |
| `chat/usePrScout.ts` | While you're on a chat: `POST /chats/{id}/pr-scout` every minute (D29); toasts what it linked. |
| `chat/CommandPalette.tsx` · `chat/shortcuts.ts` | ⌘K: jump to any task chat in any project (live + archived), multi-term search, ↑↓/Enter/Esc; the shortcut + shared constants. |
| `categories/categoriesStore.ts` | Sidebar categories + chat→category assignments, server-side (`/api/categories`, D20): optimistic updates that adopt the server's state, a 4 s poll so agents' edits appear, a one-time import of the legacy localStorage `loom.chatCategories`. Each category belongs to one project (`repo`; pre-project ones are filed under the project most of their chats are in). Collapsed groups stay in localStorage (`loom.sidebarCollapsedCats`). |
| `status/StatusPanel.tsx` | The chat's status brief drawer (`GET/POST /api/chats/{id}/brief`): status pill, goal, working vs idle time, phase timeline, decisions tagged you/agent, unasked work, needs-you; cost footer. Docked above the notes drawer in the same right-hand column. |
| `notes/*` | Per-chat notes in localStorage (`notesStore`): `NotesPanel` (drawer beside the terminal), `NotesModal` (all notes; reopen a chat from one), `NotesButton`. |
| `term/TerminalView.tsx` | The terminal pane (beside the sidebar): xterm.js bound to `/api/ws/term`. Branches on the server-reported backend — pty: smooth wheel scroll over xterm's own scrollback, snap-to-bottom on real input only (xterm's `scrollOnUserInput` — not on focus reports), `snapshot-start/end` bracketed repaints (reset + atomic rewrite, requested only after a real resize); tmux: wheel→SGR forwarding + tmux redraws. Plus image drop, transcript search, selectable copy-text panel, status + notes drawers (one right-hand column), PR badges, usage chip, `⧉ terminal` (opens a plain shell in the worktree), `↑ my msg ↓` / ⌘↑⌘↓ message jumps; hosts the chat's `DevStackBar` + `ServiceLogsPanel`. The header is **responsive to the pane** (Tailwind v4 container query: `@container` on the `<header>`; the sidebar and open drawers change the pane, not just the window): it wraps onto a second row instead of overlapping (it used to push `⧉ terminal`, mute, `↻` and `✕` outside the pane below ~700 px), the agent chip and three labels (`↑ my msg`, `copy text`, `⧉ terminal`) drop out below 56rem / 48rem, and the two popovers pick the side with room (`term/useMenuAlign.ts`). `search` → `term/SearchPanel.tsx` (list + scope chips) / `JumpBar`, with the matching in `term/searchModel.ts` (transcript hit → place in xterm's scrollback; D39). For an archived chat the header leads with an `archived · unarchive` button (`GET /api/chats/{id}` carries `archived`; the raw index row doesn't). The header's `⧉ terminal` (`ShellMenu.tsx`) opens a native shell on this worktree or on any open PR's branch (D37). The header's `↻` (`ReloadMenu.tsx`): **redraw** (refit + force-resync the pty size + repaint) or **restart** the agent in place (D35). |
| `term/messageNav.ts` | Jump between the prompts you sent (pty + claude only): finds claude's inline-rendered prompts in xterm's scrollback (`❯` in column 0 on a grey row; skips the input box and still-queued prompts), steps older/newer from the last jump or the current view, highlights the landing row. `⌘↑/⌘↓` skip the `❯` rows other agents sent (`skipPeers`; locating a message by position still counts them — D43). |
| `qa/QaPanel.tsx` · `qa/qaPins.ts` | **Q&A you mark** (D52): the `★ Q&A` side panel — only the questions you marked (a message starting with ★ — `$` at the start of a message types it, handled in `term/MentionPicker.tsx` next to `#`/`@@` — or `q:`), each with the answer the agent logged (`answered_by` agent / auto / you), jump / copy / edit / remove; `useQaPins` polls `GET /api/chats/{id}/qa/pins` (3 s open, 8 s closed). (The old transcript-derived Q&A mode and `qaModel.ts` were removed.) |
| `term/readingPosition.ts` | Keeps a scrolled-up reader's place across a resize reflow or a snapshot rebuild (anchored on the text of the view's top logical lines; distance-from-bottom fallback), plus `scrollToLineExact` for xterm 6's post-reflow scroll lag. |
| `components/ServiceLogsPanel.tsx` | Live FE/BE/test log drawer in the terminal chat (SSE follow, filter, resize, clear). |
| `components/PrBadges.tsx` · `components/AgentIcon.tsx` | PR state badges (`GET /api/chats/{id}/prs`; `+ pr` pins, × hides via POST/DELETE) · claude/grok/codex icons. |
| `usage/UsageChip.tsx` | Claude subscription usage (5 h / 7 d) in the chat header, from `GET /api/usage`. |
| `system/SystemChip.tsx` | `cpu · mem · disk` in the chat header, color-coded, from `GET /api/system` (D55); its popover shows the three meters, what holds the memory (chats, dev servers, biggest apps) and the chats by memory with their dev servers counted in — click one to go to it. Hidden off macOS or against a server without the endpoint. |
| `components/TasksView.tsx` · `TaskCard.tsx` · `ChatsView.tsx` | **Not mounted** — the old Tasks/Chats pages from before the sidebar-first shell; nothing imports them (`TaskCard` only via `TasksView`). |

## Data flows

### Worktree task
`loom new <branch>` / `POST /api/tasks` → `manager.create_task`: allocate ports
(`ports.allocate`), `git worktree add` off the repo's base branch, run `.loom.yaml`
`setup` (symlink node_modules), state→`ready`. `test` runs the suite in the
worktree via the serialize lock. Config always read from the **registered repo
root**, never from inside the worktree (so an untracked `.loom.yaml` is fine).

### Memory manager (D49)
`core/memory.py` — scopes (global / each registered project / stray memory dirs, mapped with `sessions.claude_project_dir`), the per-scope **inventory** (frontmatter, index parsing, flags: orphan / old / dead-refs via `git ls-files` suffixes / big / new / changed), hash-bound review marks (SQLite `memory_kept` / `memory_seen`), checked writes, and reversible archive / delete (`~/.loom/memory-trash/<id>/` + `meta.json` with the removed index lines). `server/memory_api.py`: `GET /api/memory`, `GET /api/memory/scope?id=`, `GET|PUT /api/memory/file`, `POST /api/memory/action` (keep | unkeep | archive | delete | index | restore), `GET /api/memory/trash`.
Dashboard `memory/`: `MemoryModal` (scopes, filters, bulk, list), `MemoryFileView` (viewer/editor — saves quote the hash the draft started from), `MemoryAudit` (stepper), `useMemoryActions` (toast + undo), `memoryStore` (open state).

### Categories and projects (D54)
`core/categories.py` — SQLite `categories` (`id`, `name`, `repo`, explicit `position`, `archived` / `archived_at` / `archived_with` JSON) + `category_assign` (`chat_id` → `category_id`, indexed by category). `get_state()` keeps the `{"categories": […], "assign": {…}}` shape; `find_or_add` is atomic (two agents creating the same category get one); `set_order` re-deals the slots the moved categories held. `core/repos.py` — SQLite `repos` (`name`, `root`, `base_branch`, `hidden`; listed alphabetically). Both read from an in-process snapshot (own writes drop it at once; other processes within a second, via `categories.version` / `repos.version` in the `meta` table, helpers `db.meta_version/meta_bump`), import their old JSON once and leave it in place; `loom categories-export` / `loom repos-export` write the old format back.

### Task registry (D53)
`core/registry.py` — SQLite `tasks` (real columns: `state`, `chat_id`, `port_offset`/`port_backend`/`port_frontend`, paths, timestamps; `services` JSON) + `tasks_meta` (change counter, import marker). API: `list_tasks(fresh=False)`, `get_task`, `upsert` (whole row), **`update(id, fn)`** (atomic read-modify-write on the current record), `update_many`, **`insert(task, allocate=fn)` / `allocate_ports(id, fn)`** (offset chosen inside the transaction), `taken_offsets()`, `delete`, `export_json`. In-process cache refreshed by our own writes and by the counter for other processes; `get_task` falls back to the database. One-time non-destructive import of `registry.json`; `loom registry-export`.

### Chat overlay (D51) and marked Q&A (D52)
`core/overlay.py` — SQLite `chat_overlay` (real columns for the important attributes, JSON `extra` for the rest; `reports_to` indexed) behind `overlay_all` / `get_overlay` / `set_overlay` (re-exported by `core/sessions.py`): atomic `BEGIN IMMEDIATE` merge, in-process cache + `overlay_meta.version` change counter for other processes, one-time non-destructive import of `chats.json`, `export_json` (`loom overlay-export`). `core/qapins.py` — SQLite `qa_pins` (question, asked_at, answer, answered_by agent|auto|user): `split_marker` / `on_prompt` (the `UserPromptSubmit` hook, via `workspace._qa_note` → a `<loom-qa>` block), `answer` (default: newest waiting; never replaces a user edit), `auto_answer` (the Stop fallback, `api.qa_stop`). Routes in `server/self_api.py`: `GET /chats/{id}/qa/pins`, `POST …/qa/answer`, `POST …/qa/pins`, `PUT|DELETE …/qa/pins/{pin}`. CLI: `loom qa [ls|answer|add|rm]`; `loom whoami` shows the Q&A line.

### Agent self-management (D50)
`core/notes.py` (SQLite `chat_notes`: text + monotonic `updated_ms` + `updated_by`; `put` refuses a stale `base_updated` with `Conflict`, `append` is atomic, `import_local` adopts a browser's old notes), `core/qa.py` (the D43 Q&A in Python), `core/selfview.py` (`profile(sid)`: everything about a chat in one object). `server/self_api.py`: `GET /api/notes`, `GET|PUT /api/chats/{id}/notes`, `POST …/notes/append`, `POST /api/notes/import`, `GET /api/chats/{id}/qa`, `GET /api/chats/{id}/profile`. CLI (`harness.py`): `loom notes`, `loom chats tag|describe|hide|unhide|pin-pr|qa`, and `loom whoami` built on the profile; the harness note (`runtime.py`) tells every agent what it can see and change about itself. Dashboard: `notes/notesStore.ts` is server-backed (debounced saves quoting the base stamp, polling, a conflict state, a one-time localStorage import); `NotesPanel` shows agent edits and the conflict choice.

### Teams (D48)
`core/teams.py` — leads and the workers that report to them. State is two overlay fields (`lead`, `reports_to`) plus a worker's `last_report` and `turn_at`; chat rows carry them (`sessions._merge`). `PATCH /chats/{id}` takes `lead` / `reports_to` (validated: no loops, ≤ 4 levels);
`POST /spawn` takes `worker` / `report_to` / `independent`; `POST /chats/{id}/report` (`api.send_report`) types a tagged message into the lead's chat — also what a worker's `loom notify` is routed through (`inbox_api.notify`) and what the Stop-hook relay (`api.relay_stop`, called from `board_api.chat_event`) uses when a worker ended its
turn on a question. `workspace.prompt_context` attaches `teams.note` (the worker/lead instructions) once per session. Dashboard: `chat/teamModel.ts` (pure: nesting, roll-up, report freshness), `chat/teamFold.ts` (one persisted store of which leaders' teams are folded — read by the sidebar row's eye button and the header strip), `ChatSidebar` (nested rows, per-leader button, the global workers switch), `chat/TeamStrip.tsx` (header chip + roster + fold button).

### Chat manager (read-only index + overlay)
`sessions.build_index()` scans `~/.claude/projects/*/*.jsonl`, `~/.grok/sessions/**`
and `~/.codex/sessions/**`, parsing only metadata (title/branch/PRs/prompts). **It never parses on a request
(D46):** one background refresher (singleflight, ≤ every 2 s) keeps an in-memory index fresh, a call returns what
is there at once (stale-while-revalidate; only `force=True` and the very first call on a machine with no
persisted cache block), a transcript that grew is *resumed* from the byte offset the last scan reached
(`_ClaudeScan` — append-only, verified by a head + tail fingerprint, any rewrite → full re-parse), and the
compact `sessions_index.json` is written at most every 15 s. The overlay post-pass (claims → re-key, codex thread
names) runs per call on copies, so a new binding shows immediately. `list_chats()` merges each with the chat overlay (`chat_overlay` in loom.db, D51)
(star/archive/hide/name/tags/description/agent), links it to a task (the task's chat
link, else `cwd`), filters/searches, sorts. Delete = soft-trash: an overlay flag that
unlists the chat — the transcript is never moved or modified (files an older version
moved into `~/.loom/trash/` are still restorable). See `SESSIONS_DESIGN.md`.

### Harness — agents driving loom (`loom chats …` ↔ REST, D20)
Every chat's agent knows it's in loom (`<loom-harness>` system-prompt note, `LOOM_CHAT_ID`,
`LOOM_API_URL`, `loom` on PATH) and drives loom through `loom/harness.py`, a thin client of the
REST API: `GET /api/chats` (rows carry `category`/`category_name`), `GET /api/categories`,
`GET /api/terminals?detached=1` (status: working / needs-you / idle / blocked / running / stopped).
`spawn` → `POST /api/spawn` (`create_task` + category + `terminals.start_chat` with the first
message as the CLI's startup prompt; records `spawned_by`; pins model + effort — the caller's
unless named, read live from its transcript by `agents.live_settings`). `send` → `POST /api/chats/{id}/send`
(resume if stopped, bracketed paste + Enter, 409 over a draft or a blocking prompt). `close` →
`POST /api/chats/{id}/close`; `archive` = `PATCH archived:true`, which now also closes the agent
(unless the caller is that chat — `X-Loom-Chat`) — after replying: the stop/cleanup runs in the
background, ordered per chat (D21).

### Terminal chat (`/api/ws/term` ↔ `core/terminals.py`)

The in-browser chat is the **actual** interactive agent CLI (claude | grok | codex,
locked per chat), so every slash command / permission prompt / feature works with
zero reimplementation. A claude chat runs

```
claude --effort <xhigh|pinned> --permission-mode bypassPermissions --settings '{...theme,hooks[,tui]}'
       [--model <pinned>] [--append-system-prompt <loom-runtime note>] (--resume|--session-id <chat_id>)
```

(model / effort: a chat's overlay pin — `loom chats spawn` sets one — else the CLI's default
model and xhigh; grok gets `--effort`/`--model`, codex `-c model_reasoning_effort=`/`-c model=`.)

(grok: `--effort xhigh --permission-mode acceptEdits [--no-alt-screen --minimal]`;
codex: `[resume <bound id>] -c model_reasoning_effort="xhigh"
--dangerously-bypass-approvals-and-sandbox --search -c notify=[<needs-hook>]
[--no-alt-screen]` — argv per agent built in `core/agents.py`)

under the pty host — the only one loom starts:

- **pty** ("smooth scroll"): a detached `core/pty_server.py` daemon owns the PTY on
  `~/.loom/pty-sockets/loomx-<id>.sock` and outlives loom restarts. claude uses its
  default **inline** renderer (no `tui:fullscreen`, no alt-screen), so xterm.js owns a
  real scrollback — native smooth scroll and drag-select/copy, and no Ink↔tmux↔xterm
  width desync to garble text. Repaint/reconnect use the daemon's **settled snapshot**,
  which loom brackets to the browser as `snapshot-start`/`snapshot-end` (the client
  resets and applies it atomically).
- **tmux** ("classic"): fullscreen `claude` inside `loomx-<chat_id>`, loom attached via
  one PTY. tmux owns the screen (xterm only sees the alt buffer), so the browser
  forwards the wheel as SGR mouse events and repaints are `refresh-client` redraws.
  Legacy: loom no longer starts these; it only keeps driving one that is still alive.

The host is the persistence layer (the loom server has no hot-reload → every
backend edit restarts it). A chat whose classic tmux session is still alive keeps
tmux until that session exits (never two claudes on one session id); a
`terminal_backend` left in the overlay by the old renderer picker is ignored.
The chat's `cwd` and worktree ports/logs come from `core/runtime.py`;
the chat id is the stable agent-native session id (`~/.claude` / `~/.grok`), so
terminal output and the indexed transcript are the same conversation. Codex is the
exception — it mints its own uuid at launch, so the loom chat id stays and the
native id is **bound** into the overlay (`agent_session_id`) post-launch
(`terminals._codex_bind_watch`: notify-hook file, else rollout cwd-scan; see D17);
indexed codex rows claimed by a binding are re-keyed to the loom chat id.

WS protocol (`/api/ws/term`):

| dir | frame | payload |
|---|---|---|
| browser → loom | first msg (JSON) | `{chat_id, cwd?, cols, rows}` — attach + initial size |
| browser → loom | JSON | `{type:"input", data}` · `{type:"resize", cols, rows}` · `{type:"repaint"}` · `{type:"reload", cols, rows, force?}` (restart the agent in place — D35) · `{type:"ping"}` |
| loom → browser | JSON (on open) | `{type:"backend", backend:"pty"\|"tmux"}` — client picks its wheel/repaint path |
| loom → browser | **binary** | raw terminal output (xterm writes it) |
| loom → browser | JSON | `{type:"snapshot-start"}` / `{type:"snapshot-end"}` (pty repaint bracket — binary frames between them are one atomic settled snapshot) · `{type:"exit"}` (claude quit) · `{type:"reloading"}` (the agent is being restarted — the client resets its screen) · `{type:"reload-blocked", working, draft}` (a restart was refused: mid-turn / unsent text — resend with `force`) · `{type:"error", message}` · `{type:"pong"}` |

Live status comes from hooks, not byte-scraping: each session's needs-you marker
(`~/.loom/needs/<chat>`) is set by the agent's Stop/Notification hooks (codex: its
`notify` hook) and cleared on prompt submit (codex: on typing); `GET /api/terminals`
reports it with seconds-since-output, which the sidebar shows as needs-you / working.
Claude subscription usage (5 h / 7 d) comes from the statusLine hook
(`~/.loom/statusline-usage.sh` → `~/.loom/usage.json` → `GET /api/usage`). Per-turn
cost/token readouts are not surfaced.

### Session binding — a chat whose conversation has another session id (D23)
`sessions.bind_session` / `repair_binding` / `find_bound_session` record `agent_session_id` in the
overlay; `build_index` re-keys that transcript's row to the loom chat id (as it did for codex), the
hook binds from claude's `session_id`, `terminals._prepare_claude_launch` repairs + runs
`agents.ensure_not_in_background` before starting a claude chat, `build_argv` resumes the bound id, and
the API entry points translate an old session id with `sessions.canonical_id`.

### Category boards + per-message context (D22)
A chat filed in a category shares that category's **message board**: `loom board post/read/wait`
(CLI) or the dashboard's board modal. Posts live in SQLite (`core/board.py`); a post may *nudge*
chats (`to`): if the target is running, `board_api._nudge` types a one-line heads-up into it
(never launches a stopped chat; ≤5 nudges per author→target per minute). Context reaches Claude
chats through a `UserPromptSubmit` hook (`agents._claude_settings`): a tiny `curl` POSTs claude's
hook JSON to `POST /api/chats/{id}/prompt-context`, and `workspace.prompt_context` answers with
`<loom-context>` text (roster block, unread board posts — marked read, resolved `@mentions`, and — for
every chat — a `loom notify` answer, a PR-status change (D40) and pasted quotes from other chats (D44)) or an
empty body, which adds nothing. A chat with nothing new costs no tokens; nothing stale is baked
into the system prompt. grok/codex have no such hook: they get the harness note and resolve
`@name` themselves (`loom chats show @name`).

## REST + WS endpoints (`server/api.py`)
```
GET  /api/health, /api/doctor, /api/usage, /api/system
GET/POST  /api/repos[?include_hidden] · PATCH /api/repos/{name} {hidden}
GET/POST/DELETE  /api/tasks ;  POST /api/tasks/{id}/{start,stop,test} ;  GET /api/tasks/{id}/{test,logs,chat}
GET  /api/tasks/{id}/logs?kind=  (efficient tail: backend|frontend|test|…)
GET  /api/tasks/{id}/logs/kinds · /logs/since · SSE /logs/stream ;  DELETE /logs?kind=
GET  /api/chats ;  GET/PATCH/DELETE /api/chats/{id} ;  POST /api/chats/{id}/restore   (PATCH archived:true also stops the agent, in the background — D22)
POST /api/chats/{id}/{start,send,close} ;  POST /api/spawn                            (headless control — the harness, D20)
GET  /api/chats/{id}/settings                                                       (agent + the model / effort it runs on, and its pin)
GET /api/prs/chats?ref=  (PR → chat, D27) ;  POST /api/categories/{id}/archive|restore · DELETE /api/categories/{id} (purges the board) (D30) ;  POST /api/tasks {category?} ;  POST /api/chats/{id}/notify · GET /api/inbox · POST /api/inbox/{id}/reply|dismiss · /dismiss-all (D28) ;  POST /api/chats/{id}/pr-scout (D29) ;  POST /api/chats/{id}/event ;  GET /api/events[?since] · /api/events/stream (SSE) ;  GET /api/categories/{id}/pr-conflicts   (diagnostics, D28)
GET /api/boards ;  GET/POST /api/boards/{category_id} ;  GET /api/boards/{id}/wait ;  POST /api/boards/{id}/seen   (D22, `server/board_api.py`)
GET  /api/chats/{id}/workspace ;  POST /api/chats/{id}/prompt-context                  (category roster / the UserPromptSubmit hook, D22)
POST /api/quotes {chat_id, text, prompts_after?, item?}                               (a passage copied from a chat, D44 — `server/quotes_api.py`)
GET/POST /api/categories ;  PATCH/DELETE /api/categories/{id} ;  PUT /api/categories-{order,assign} ;  POST /api/categories-import
GET  /api/chats-trash ;  POST /api/chats/reindex ;  GET /api/chats/{id}/{transcript,prs}
GET  /api/chats/{id}/brief[?auto=1] ;  POST /api/chats/{id}/brief   (status brief; auto = regenerate if due)
POST /api/ide ;  POST /api/shell ;  GET /api/terminals[?detached=1] ;  POST /api/terminals/{chat_id}/upload
WS   /api/ws/term      (terminal mode — raw PTY bytes; core/terminals.py)
```

## State files (`~/.loom/`, gitignored)
`loom.db` (SQLite — D50: **the chat overlay (D51), the task registry (D53), categories and projects (D54)**, chat notes, marked Q&A (D52), memory review marks, message boards, read cursors, per-chat context state, copied quotes; D22/D44) ·
`sessions_index.json` (index cache) · `pr_created.json` (PR createdAt cache, D19) · `usage.json` (statusLine usage) ·
`needs/` (needs-you markers) · `briefs/` (status briefs + cost) · `trash/` (legacy: transcripts the old hard delete moved) ·
`logs/` (`<task>-<service>.log`, `<task>-test.log`, `loomx-<chat>-pty.log`) ·
`setup/` (`<task>.json`: the worktree's `setup:` status, D42; plus `logs/<task>-setup.log`) · `logs/recovery.log` (API-error recovery decisions, D45; incidents live in `loom.db`'s `recovery` table) ·
`worktrees/` (default base) · `pty-sockets/` (pty daemon sockets + PID sidecars).

## Ports / isolation model
Per task: backend `<base>+offset`, frontend `<base>+offset` (`ports.py`; bases come
from the repo's `.loom.yaml`). `{offset}` is also exposed as a template variable so a
repo can derive any other per-worktree index (e.g. a DB number) in its own config.
loom's own API: `8787`. Test isolation is the repo's choice (`serialize` lock by
default — see `DECISIONS.md`).

## Roadmap
✅ **Worktree tasks** — isolated worktree/ports/test runs per branch.
✅ **In-browser terminal** — the real claude/grok/codex TUI (`terminals.py`) on the pty
host (`pty_server.py` daemon, inline renderer: native xterm scrollback/select/copy),
surviving browser disconnects + loom restarts, with `?chat=<id>` deep links.
✅ **Projects** — the sidebar shows one registered repo at a time (header switcher); add any
git repo from the dashboard or `loom repo-add` — a `.loom.yaml` is optional.
✅ **Sidebar-first shell** — the chat rail is the app: tabs, search, reorder,
collapsible categories, notes; dev-stack start/stop + logs live in each chat's
`DevStackBar` (supervised by `monitor.py`).
✅ **Live status** — needs-you / working per chat from agent hooks + output idle time;
Claude subscription usage from the statusLine hook.
✅ **Harness** — every chat's agent can see and drive loom's chats through the `loom chats` CLI
(list/read/brief, archive/close, categorize, spawn a handoff, send a message); categories are
server-side.

**Open cleanup:** delete the legacy tmux host (`TmuxTerminalSession`) once no classic
sessions remain; remove the unmounted `TasksView` / `TaskCard` / `ChatsView`.
