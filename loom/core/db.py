"""loom's SQLite database (`~/.loom/loom.db`) — shared state that needs real transactions.

Today: the per-category message boards (core/board.py), the per-chat "what have I already told
this agent" markers (core/workspace.py), the agent lifecycle event ledger (core/events.py), the user's
inbox of agent-pushed notifications (core/inbox.py), the PR scout's per-chat bookkeeping
(core/prscout.py), the session index (core/sessindex.py), the artifact registry (core/artifacts.py) and
quotes copied from one chat to paste into another (core/quotes.py), per-chat notes (core/notes.py, D50) and the
memory manager's review marks (core/memory.py).

THE RULE (D50): data lives here, in SQLite — transactional, queryable, one place agents and the dashboard both read and write. The browser's localStorage is for UI
PREFERENCES only (which categories are folded, the active project, the sidebar's manual order). Still in JSON files and due to move, because they predate this
rule: what is still JSON is the sidebar's manual order and the caches (the chat overlay moved in D51, the task registry in D53, categories and projects in D54) — see docs/DECISIONS.md D50 for the plan.

WAL mode, one short-lived autocommit connection per call (cheap, and safe across the server's
threadpool and the CLI's separate processes); writers that must read-then-write take
`BEGIN IMMEDIATE` themselves. Standard library only.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading

from loom.core.config import LOOM_HOME

DB_PATH = LOOM_HOME / "loom.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS board_posts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    board       TEXT    NOT NULL,
    seq         INTEGER NOT NULL,
    ts          REAL    NOT NULL,
    author      TEXT    NOT NULL,
    author_name TEXT    NOT NULL,
    recipients  TEXT    NOT NULL DEFAULT '[]',
    text        TEXT    NOT NULL,
    reply_to    INTEGER,
    UNIQUE (board, seq)
);
CREATE TABLE IF NOT EXISTS board_cursors (
    reader TEXT    NOT NULL,
    board  TEXT    NOT NULL,
    seq    INTEGER NOT NULL,
    PRIMARY KEY (reader, board)
);
CREATE TABLE IF NOT EXISTS board_settings (
    board      TEXT PRIMARY KEY,
    enabled    INTEGER NOT NULL DEFAULT 0,
    enabled_at REAL
);
CREATE TABLE IF NOT EXISTS chat_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    TEXT NOT NULL,
    ts         REAL NOT NULL,
    event      TEXT NOT NULL,
    session_id TEXT
);
CREATE INDEX IF NOT EXISTS chat_events_chat ON chat_events (chat_id, id);
CREATE TABLE IF NOT EXISTS inbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id      TEXT NOT NULL,
    text         TEXT NOT NULL,
    created      REAL NOT NULL,
    status       TEXT NOT NULL DEFAULT 'open',   -- open | answered | dismissed
    resolved     REAL,
    resolved_via TEXT,                           -- panel | chat | dismiss
    reply        TEXT
);
CREATE INDEX IF NOT EXISTS inbox_status ON inbox (status, chat_id);
CREATE TABLE IF NOT EXISTS pr_scout (
    chat_id    TEXT PRIMARY KEY,
    scanned    REAL NOT NULL DEFAULT 0,          -- last scan (throttle)
    haiku_at   REAL NOT NULL DEFAULT 0,          -- last Haiku read (cost gate)
    haiku_day  TEXT NOT NULL DEFAULT '',         -- YYYY-MM-DD of the daily counter below
    haiku_n    INTEGER NOT NULL DEFAULT 0,       -- Haiku reads today
    judged     TEXT NOT NULL DEFAULT '{}'        -- {"owner/repo#n": verdict} — candidates already judged
);
CREATE TABLE IF NOT EXISTS session_index (
    chat_id    TEXT PRIMARY KEY,
    facts_size INTEGER NOT NULL DEFAULT 0,     -- transcript bytes the deterministic scan covered (-1: nothing to scan)
    facts_at   REAL    NOT NULL DEFAULT 0,
    facts      TEXT    NOT NULL DEFAULT '{}',  -- files edited, commit messages, PR titles, first/last user messages
    src_size   INTEGER NOT NULL DEFAULT 0,     -- transcript bytes Haiku summarized
    summarized REAL    NOT NULL DEFAULT 0,
    goal       TEXT    NOT NULL DEFAULT '',
    summary    TEXT    NOT NULL DEFAULT '',
    keywords   TEXT    NOT NULL DEFAULT '',
    done       TEXT    NOT NULL DEFAULT '[]',
    outcome    TEXT    NOT NULL DEFAULT '',
    cost       REAL    NOT NULL DEFAULT 0,
    error      TEXT    NOT NULL DEFAULT '',
    error_at   REAL    NOT NULL DEFAULT 0
);
CREATE VIRTUAL TABLE IF NOT EXISTS session_fts USING fts5(body, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS artifacts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     TEXT NOT NULL,
    ref         TEXT NOT NULL,                -- https URL, or the file's absolute path where it was made
    ref_type    TEXT NOT NULL,                -- url | file
    kind        TEXT NOT NULL DEFAULT 'other',
    title       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL,                -- user | agent | haiku | tool  (who logged it)
    created     REAL NOT NULL,                -- when it was made
    updated     REAL NOT NULL,
    stored      TEXT NOT NULL DEFAULT '',     -- durable copy under ~/.loom/artifacts/ (files only)
    size        INTEGER NOT NULL DEFAULT 0,
    sha         TEXT NOT NULL DEFAULT '',
    hidden      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (chat_id, ref)
);
CREATE INDEX IF NOT EXISTS artifacts_chat ON artifacts (chat_id, created);
CREATE VIRTUAL TABLE IF NOT EXISTS artifacts_fts USING fts5(body, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS artifact_scan (
    chat_id TEXT PRIMARY KEY,
    offset  INTEGER NOT NULL DEFAULT 0,       -- transcript bytes already scanned for artifacts
    scanned REAL    NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    val TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ctx_state (
    key     TEXT PRIMARY KEY,
    ws_hash TEXT NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS quotes (
    id      TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL,            -- the loom chat the text was copied from
    created REAL NOT NULL,
    text    TEXT NOT NULL,            -- the selection as copied
    alnum   TEXT NOT NULL,            -- its letters and digits, lowercased: what a message is matched on
    ctx     TEXT NOT NULL DEFAULT '{}' -- where it sits in that chat (core/quotes.context_for), computed at copy time
);
CREATE INDEX IF NOT EXISTS quotes_created ON quotes (created);
CREATE TABLE IF NOT EXISTS recovery (
    chat_id TEXT PRIMARY KEY,
    state   TEXT NOT NULL,                       -- JSON: the chat's API-error recovery state (core/recovery.py, D45)
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_notes (          -- the user's (and the agent's) notes about a chat (core/notes.py, D50): free text, readable and writable by both
    chat_id    TEXT PRIMARY KEY,
    text       TEXT    NOT NULL,
    updated_ms INTEGER NOT NULL,                 -- monotonic per note: a save quotes the value it started from and is refused if the note moved on
    updated_by TEXT    NOT NULL DEFAULT 'user'   -- 'user' (the dashboard) | the chat id of the agent that wrote it
);
CREATE TABLE IF NOT EXISTS memory_kept (         -- memory files the user reviewed and kept (core/memory.py): bound to the content hash, so an edit un-keeps
    path TEXT PRIMARY KEY,
    sha  TEXT NOT NULL,
    at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_overlay (        -- everything loom or an agent has set about a chat (core/overlay.py, D51); replaces chats.json
    chat_id          TEXT PRIMARY KEY,
    name             TEXT,
    starred          INTEGER,                    -- NULL = never set; 0 / 1 once set (readers treat 0 and NULL alike)
    muted            INTEGER,
    hidden           INTEGER,
    archived         INTEGER,
    archived_at      REAL,
    deleted          INTEGER,
    mode             TEXT,
    agent            TEXT,
    model            TEXT,
    effort           TEXT,
    terminal_backend TEXT,
    opened_at        REAL,
    description      TEXT,
    pr               INTEGER,                    -- a PR pinned to the chat
    tags             TEXT,                       -- JSON list
    spawned_by       TEXT,
    reports_to       TEXT,                       -- the lead (D48)
    lead             INTEGER,
    last_report      TEXT,                       -- JSON {at, status, text}
    turn_at          REAL,
    agent_session_id TEXT,
    orig_dir         TEXT,
    extra            TEXT NOT NULL DEFAULT '{}', -- every other attribute (prs_scouted / prs_hidden / prs_pinned …) as JSON: a new attribute needs no migration
    updated          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_overlay_reports_to ON chat_overlay (reports_to) WHERE reports_to IS NOT NULL;
CREATE INDEX IF NOT EXISTS chat_overlay_archived   ON chat_overlay (archived);
CREATE TABLE IF NOT EXISTS overlay_meta (        -- the overlay's change counter (other processes notice a write by it) and the one-time import marker
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (               -- worktree tasks (core/registry.py, D53); replaces registry.json
    id            TEXT PRIMARY KEY,              -- the branch slug
    repo          TEXT NOT NULL,
    repo_root     TEXT NOT NULL,
    branch        TEXT NOT NULL,
    base_branch   TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    state         TEXT NOT NULL,                 -- created | ready | running | stopped | archived | error
    chat_id       TEXT,                          -- the task's single linked chat (1:1)
    pr            INTEGER,
    note          TEXT,
    port_offset   INTEGER,                       -- NULL = holds no offset (archived / never allocated); the pool is bounded, so "who holds offset N" is a query
    port_backend  INTEGER,
    port_frontend INTEGER,
    services      TEXT NOT NULL DEFAULT '[]',    -- JSON: the running dev-stack processes (transient)
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_chat   ON tasks (chat_id) WHERE chat_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS tasks_offset ON tasks (port_offset) WHERE port_offset IS NOT NULL;
CREATE INDEX IF NOT EXISTS tasks_state  ON tasks (state);
CREATE TABLE IF NOT EXISTS tasks_meta (          -- the registry's change counter (other processes notice a write by it) and the one-time import marker
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (                -- change counters ('<domain>.version': other processes notice a write by it) and one-time import markers ('<domain>.imported')
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS categories (          -- the sidebar's groups (core/categories.py, D54); replaces categories.json
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    repo          TEXT,                          -- the project it belongs to (NULL = made before projects existed)
    position      INTEGER NOT NULL,              -- display order, top to bottom (new ones go first: MIN - 1)
    archived      INTEGER NOT NULL DEFAULT 0,
    archived_at   REAL,
    archived_with TEXT NOT NULL DEFAULT '[]'     -- JSON: the chats the archive itself archived (so restoring revives exactly those)
);
CREATE INDEX IF NOT EXISTS categories_repo ON categories (repo);
CREATE TABLE IF NOT EXISTS category_assign (     -- which category a chat is filed under (none = Uncategorized)
    chat_id     TEXT PRIMARY KEY,
    category_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS category_assign_cat ON category_assign (category_id);
CREATE TABLE IF NOT EXISTS repos (               -- the projects loom knows (core/repos.py, D54); replaces repos.json
    name        TEXT PRIMARY KEY,
    root        TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    hidden      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS qa_pins (             -- the questions the user marked with ★ and the answers the agent logged (core/qapins.py, D52)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     TEXT NOT NULL,
    question    TEXT NOT NULL,                   -- what the user asked, without the ★
    asked_at    REAL NOT NULL,
    answer      TEXT,                            -- what the agent logged (markdown); NULL until it does
    answered_at REAL,
    answered_by TEXT,                            -- 'agent' | 'auto' (loom took the agent's last message because it logged none) | 'user' (edited / written by hand)
    turn_ts     TEXT                             -- the question's transcript timestamp, to jump to it
);
CREATE INDEX IF NOT EXISTS qa_pins_chat ON qa_pins (chat_id, id);
CREATE TABLE IF NOT EXISTS memory_seen (         -- when loom first looked at a project's memory dir: files written after it are "new"
    dir_key    TEXT PRIMARY KEY,
    first_seen REAL NOT NULL
);
"""

# Columns added after a table first shipped: CREATE TABLE IF NOT EXISTS leaves an existing table as it was, so these are added by hand (once).
_ADD_COLUMNS = (
    ("inbox", "kind", "TEXT NOT NULL DEFAULT 'question'"),  # question (an agent asks you) | alert (loom tells you something went wrong)
    ("inbox", "meta", "TEXT"),                              # JSON, e.g. {"retry": true}
)


def _migrate(con: sqlite3.Connection) -> None:
    for table, col, decl in _ADD_COLUMNS:
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            try:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            except sqlite3.OperationalError:  # another connection added it between the check and now
                pass

_init_lock = threading.Lock()
_initialised: set[str] = set()


@contextlib.contextmanager
def connect():
    """A short-lived connection in autocommit mode (we BEGIN explicitly where a write needs it)."""
    path = str(DB_PATH)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=15, isolation_level=None)
    try:
        con.row_factory = sqlite3.Row
        if path not in _initialised:
            with _init_lock:
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript(SCHEMA)
                _migrate(con)
                _initialised.add(path)
        con.execute("PRAGMA synchronous=NORMAL")
        yield con
    finally:
        con.close()


def meta_version(con, key: str) -> int:
    """The change counter of one domain (`<domain>.version`): bumped by every write, so another process (or a cache) can tell the data moved."""
    r = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return int(r["value"]) if r else 0


def meta_bump(con, key: str) -> int:
    con.execute("INSERT INTO meta (key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1", (key,))
    return meta_version(con, key)
