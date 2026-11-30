"""The artifact registry — find what an agent produced without searching the conversation (D34).

An agent's real output is often not the diff: an HTML report, a published claude.ai artifact or doc, a deck, a PDF, a preview URL. Weeks later you
remember "the churn report from that chat" but not where it went. This logs each artifact against the chat that made it — like PRs are — in SQLite
(`artifacts` + an FTS5 `artifacts_fts`), and keeps a durable copy of every file under `~/.loom/artifacts/` (agents write reports to scratch
directories that get purged). Three ways in, best information wins when they overlap (user > agent > haiku > tool):

  user   you add one in the dashboard (paste a URL or path).
  agent  the agent declares it: `loom artifact add <path-or-url> --title … --note …` (the harness note asks agents to, for anything you may want later).
  tool   found for free in the transcript's tool calls — an `Artifact` publish (with the claude.ai URL its result carries), the claude-artifacts MCP
         publish, a Claude Docs creation, and report-like files written by `Write` (any pdf/pptx/docx/xlsx; html/htm outside the worktree or with a
         report-ish name inside it — a web app's own templates aren't deliverables). Scanned incrementally from a saved byte offset, so polling is cheap.
  haiku  the session-summary pass (core/sessindex.py) lists deliverables it saw; each claim is VERIFIED — the URL or path must really appear in
         the transcript or exist on disk — before it's kept.

Files are served only from the stored copy, by id, sandboxed (see server/api.py). Credential-looking files are never logged or copied.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path

from loom.core import db, github, sessions
from loom.core.config import LOOM_HOME

STORE = LOOM_HOME / "artifacts"
MAX_COPY = 25 * 1024 * 1024
SOURCE_RANK = {"user": 3, "agent": 2, "haiku": 1, "tool": 0}
KINDS = {"html", "claude-artifact", "doc", "slides", "sheet", "pdf", "image", "markdown", "data", "design", "link", "file", "other"}
_EXT_KIND = {".html": "html", ".htm": "html", ".pdf": "pdf", ".pptx": "slides", ".key": "slides", ".docx": "doc", ".doc": "doc", ".xlsx": "sheet",
             ".csv": "sheet", ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".webp": "image", ".svg": "image",
             ".md": "markdown", ".json": "data", ".zip": "file"}
_SCAN_EXTS = {".html", ".htm", ".pdf", ".pptx", ".docx", ".xlsx"}
_ALWAYS_EXTS = {".pdf", ".pptx", ".docx", ".xlsx"}
_REPORT_WORDS = re.compile(r"report|summary|analysis|dashboard|mockup|prototype|preview|deck|slides|audit|review|results|qa-runs|findings|postmortem|"
                           r"writeup|proposal|walkthrough|diagram", re.I)
# "Open" hands a file to the OS default app, so only document-like types are allowed: an agent-chosen .command/.app/.sh must never be launched by a click.
OPENABLE = {".html", ".htm", ".pdf", ".pptx", ".key", ".docx", ".doc", ".xlsx", ".csv", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".md", ".txt", ".json"}
_NOISE_DIRS = {"node_modules", ".git", "site-packages", "__pycache__", "dist", "build", ".next", "coverage", ".venv"}
# Build inputs, not deliverables: component/partial html (`B-front.dc.html`, `index.fragment.html`, `x.tmpl.html`) and anything under a source-ish dir.
_PARTIAL_NAME = re.compile(r"\.(?:page|fragment|frag|tmpl|template|partial|dc|component|layout)\.html?$", re.I)
_SOURCE_DIRS = {"src", "components", "partials", "fragments", "templates", "layouts", "static", "public", "assets"}
_BASH_FILE = r"(?:/|~/)[^\s\"'<>|;&()`]+?\.(?:html?|pdf|pptx|docx|xlsx)"
_BASH_OPEN = re.compile(r"(?:^|[;&|(]|\n)\s*(?:open|xdg-open)\b([^;&|\n]*)")
_BASH_REDIRECT = re.compile(r">\s*[\"']?(" + _BASH_FILE + r")")
_BASH_PATH = re.compile(r"[\"']?(" + _BASH_FILE + r")")
_CODE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".rb", ".sh", ".c", ".h", ".cpp", ".sql", ".yml", ".yaml", ".toml", ".lock", ".css"}
_ARTIFACT_URL = re.compile(r"https://claude\.ai/(?:code/)?artifact/[A-Za-z0-9_-]+")
_PUBLISH_TOOLS = {"Artifact", "mcp__claude-artifacts__publish_files"}
_DOCS_TOOLS = ("mcp__claude_ai_Claude_Docs__batch", "mcp__claude_ai_Claude_Docs__create")


# --- classification & hygiene ---------------------------------------------------------------
def _clean_url(u: str) -> str:
    return u.strip().rstrip(".,;:)]}'\"*>")


def kind_of(ref: str) -> str:
    low = ref.lower()
    if re.match(r"https?://", low):
        if "claude.ai/artifact/" in low or "claude.ai/code/artifact/" in low:
            return "claude-artifact"
        if "docs.google.com/spreadsheets" in low:
            return "sheet"
        if "docs.google.com/presentation" in low:
            return "slides"
        if "docs.google.com/document" in low or "notion.so" in low:
            return "doc"
        if "figma.com" in low:
            return "design"
        return "link"
    return _EXT_KIND.get(Path(low.split("?")[0]).suffix, "file")


def _secret(p: Path) -> bool:
    """Credential-looking paths are never logged or copied."""
    parts = {x.lower() for x in p.parts}
    name = p.name.lower()
    return bool(parts & {".ssh", ".aws", ".gnupg", ".kube", "gcloud"}) or name.startswith(".env") or name in {"id_rsa", "id_ed25519", "credentials", ".netrc"} \
        or name.endswith((".pem", ".key", ".p12", ".pfx"))


def openable(p: str | Path) -> bool:
    return Path(p).suffix.lower() in OPENABLE


def _html_title(p: Path) -> str:
    try:
        head = p.read_bytes()[:6000].decode("utf-8", "ignore")
    except OSError:
        return ""
    m = re.search(r"<title[^>]*>(.*?)</title>", head, re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip()[:140] if m else ""


def looks_like_artifact(fp: str, cwd: str | None) -> bool:
    """Is a file the agent wrote a deliverable (vs. source)? See the module note for the rule."""
    p = Path(fp)
    ext = p.suffix.lower()
    if ext not in _SCAN_EXTS or (set(p.parts) & _NOISE_DIRS) or _secret(p):
        return False
    if ext in _ALWAYS_EXTS:
        return True
    if _PARTIAL_NAME.search(p.name) or (set(p.parts[:-1]) & _SOURCE_DIRS):
        return False
    root = (cwd or "").rstrip("/")
    if not root or not fp.startswith(root + "/"):
        return True  # outside the worktree: /tmp, a scratchpad, ~/Desktop …
    return bool(_REPORT_WORDS.search(fp[len(root):]))


# --- rows -------------------------------------------------------------------------------------
def _out(r) -> dict:
    d = {k: r[k] for k in r.keys()}
    d["hidden"] = bool(d["hidden"])
    if d["ref_type"] == "file":
        d["missing"] = not ((d["stored"] and Path(d["stored"]).exists()) or Path(d["ref"]).exists())
        d["has_copy"] = bool(d["stored"] and Path(d["stored"]).exists())
    else:
        d["missing"], d["has_copy"] = False, False
    return d


def get(artifact_id: int) -> dict | None:
    with db.connect() as con:
        r = con.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
    return _out(r) if r else None


def list_chat(chat_id: str) -> list[dict]:
    with db.connect() as con:
        rs = con.execute("SELECT * FROM artifacts WHERE chat_id = ? AND hidden = 0 ORDER BY created DESC, id DESC", (chat_id,)).fetchall()
    return [_out(r) for r in rs]


def counts() -> dict[str, int]:
    """{chat_id: how many artifacts} — for badges."""
    with db.connect() as con:
        rs = con.execute("SELECT chat_id, COUNT(*) AS n FROM artifacts WHERE hidden = 0 GROUP BY chat_id").fetchall()
    return {r["chat_id"]: r["n"] for r in rs}


def _fts_query(terms: list[str]) -> str:
    toks: list[str] = []
    for t in terms:
        for w in re.findall(r"[A-Za-z0-9]+", t.lower()):
            if len(w) >= 2 and w not in toks:
                toks.append(w)
    return " OR ".join(f'"{w}"*' for w in toks[:24])


def search(query: str, *, kind: str | None = None, limit: int = 200) -> list[dict]:
    """Artifacts matching free text (title, description, kind, file name, location), best first; no query → newest first."""
    with db.connect() as con:
        if query.strip():
            q = _fts_query(query.split())
            if not q:
                return []
            try:
                rs = con.execute(
                    "SELECT a.* FROM artifacts_fts JOIN artifacts a ON a.id = artifacts_fts.rowid WHERE artifacts_fts MATCH ? AND a.hidden = 0 "
                    + ("AND a.kind = ? " if kind else "") + "ORDER BY bm25(artifacts_fts) LIMIT ?", ([q, kind, limit] if kind else [q, limit])).fetchall()
            except Exception:  # noqa: BLE001
                return []
        else:
            rs = con.execute("SELECT * FROM artifacts WHERE hidden = 0 " + ("AND kind = ? " if kind else "") + "ORDER BY created DESC, id DESC LIMIT ?",
                             ([kind, limit] if kind else [limit])).fetchall()
    return [_out(r) for r in rs]


def search_chats(terms: list[str], limit: int = 60) -> dict[str, float]:
    """{chat_id: relevance} for chats that have an artifact matching the terms (for Find a session)."""
    q = _fts_query(terms)
    if not q:
        return {}
    try:  # (bm25 can't run inside an aggregate: rank the rows, keep each chat's best)
        with db.connect() as con:
            rs = con.execute("SELECT a.chat_id AS cid, bm25(artifacts_fts) AS s FROM artifacts_fts JOIN artifacts a ON a.id = artifacts_fts.rowid "
                             "WHERE artifacts_fts MATCH ? AND a.hidden = 0 ORDER BY s LIMIT ?", (q, limit * 4)).fetchall()
    except Exception:  # noqa: BLE001
        return {}
    best: dict[str, float] = {}
    for r in rs:
        best.setdefault(r["cid"], -float(r["s"]))  # rows arrive best-first
    return dict(list(best.items())[:limit])


def stats() -> dict:
    with db.connect() as con:
        r = con.execute("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS b FROM artifacts WHERE hidden = 0").fetchone()
    return {"count": int(r["n"]), "bytes": int(r["b"])}


def _body(r: dict) -> str:
    p = Path(r["ref"])
    return " ".join([r["title"], r["description"], r["kind"].replace("-", " "), p.stem.replace("_", " ").replace("-", " ") if r["ref_type"] == "file" else r["ref"]])


def _reindex(con, rid: int) -> None:
    r = con.execute("SELECT * FROM artifacts WHERE id = ?", (rid,)).fetchone()
    con.execute("DELETE FROM artifacts_fts WHERE rowid = ?", (rid,))
    if r and not r["hidden"]:
        con.execute("INSERT INTO artifacts_fts (rowid, body) VALUES (?, ?)", (rid, _body({k: r[k] for k in r.keys()})))


# --- storing a durable copy -------------------------------------------------------------------
def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _store(rid: int, p: Path, prev_sha: str, prev_stored: str) -> tuple[str, int, str]:
    """Copy a file into ~/.loom/artifacts/<id>/ unless it's unchanged or too big. → (stored path, size, sha)."""
    try:
        size = p.stat().st_size
        if size > MAX_COPY:
            return "", size, ""
        sha = _sha(p)
        if sha == prev_sha and prev_stored and Path(prev_stored).exists():
            return prev_stored, size, sha
        d = STORE / str(rid)
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
        dest = d / p.name
        shutil.copy2(p, dest)
        return str(dest), size, sha
    except OSError:
        return "", 0, ""


# --- adding ------------------------------------------------------------------------------------
def add(chat_id: str, ref: str, *, title: str = "", description: str = "", kind: str = "", source: str = "agent", created: float | None = None,
        cwd: str | None = None) -> dict:
    """Log an artifact for a chat (idempotent per chat+ref). Raises ValueError with a message fit to show the caller."""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("nothing to log: pass a file path or a URL")
    p: Path | None = None
    if re.match(r"https?://", ref, re.I):
        rtype, ref = "url", _clean_url(ref)
    else:
        rtype = "file"
        p = Path(ref).expanduser()
        if not p.is_absolute() and cwd:
            p = Path(cwd) / p
        try:
            p = p.resolve()
        except OSError:
            pass
        if p.is_dir():
            idx = p / "index.html"
            if not idx.exists():
                raise ValueError(f"{p} is a directory — pass the file itself (e.g. its index.html)")
            p = idx
        if _secret(p):
            raise ValueError("refusing to log a credentials-looking file")
        if not p.exists() and source in ("user", "agent"):
            raise ValueError(f"no such file: {p}")
        ref = str(p)
    kind = kind if kind in KINDS else kind_of(ref)
    if not title:
        title = (_html_title(p) if (p and p.exists() and kind == "html") else "") or (p.stem if p else ref.rstrip("/").rsplit("/", 1)[-1])
    now = time.time()
    with db.connect() as con:
        row = con.execute("SELECT * FROM artifacts WHERE chat_id = ? AND ref = ?", (chat_id, ref)).fetchone()
        rank = SOURCE_RANK.get(source, 0)
        if row:
            old = SOURCE_RANK.get(row["source"], 0)
            t = title if (title and (rank >= old or not row["title"])) else row["title"]
            d = description if (description and (rank >= old or not row["description"])) else row["description"]
            hidden = 0 if (row["hidden"] and source in ("user", "agent")) else row["hidden"]  # an automatic re-detection never resurrects a removed one
            con.execute("UPDATE artifacts SET title = ?, description = ?, kind = ?, source = ?, updated = ?, hidden = ? WHERE id = ?",
                        (t, d, kind if rank >= old else row["kind"], source if rank > old else row["source"], now, hidden, row["id"]))
            rid = row["id"]
            prev_sha, prev_stored = row["sha"], row["stored"]
        else:
            cur = con.execute("INSERT INTO artifacts (chat_id, ref, ref_type, kind, title, description, source, created, updated) VALUES (?,?,?,?,?,?,?,?,?)",
                              (chat_id, ref, rtype, kind, title, description, source, created or now, now))
            rid, prev_sha, prev_stored = cur.lastrowid, "", ""
        if p is not None and p.exists():
            stored, size, sha = _store(rid, p, prev_sha, prev_stored)
            con.execute("UPDATE artifacts SET stored = ?, size = ?, sha = ? WHERE id = ?", (stored, size, sha, rid))
        _reindex(con, rid)
    return get(rid)  # type: ignore[return-value]


def remove(artifact_id: int) -> bool:
    """Hide an artifact (it won't be re-added by detection) and drop its stored copy."""
    with db.connect() as con:
        r = con.execute("SELECT stored FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
        if not r:
            return False
        con.execute("UPDATE artifacts SET hidden = 1, stored = '', size = 0, sha = '' WHERE id = ?", (artifact_id,))
        _reindex(con, artifact_id)
    shutil.rmtree(STORE / str(artifact_id), ignore_errors=True)
    return True


# --- finding them in a transcript (the "tool" source) --------------------------------------------
_BASH_EXT = re.compile(rb"\.(?:html?|pdf|pptx|docx|xlsx)\b")


def _bash_files(cmd: str, cwd: str | None) -> list[str]:
    """Deliverable files a shell command shows the user (`open /tmp/x/report.html`) or creates (`cat > /tmp/x/report.html <<EOF`)."""
    out: list[str] = []
    for m in _BASH_OPEN.finditer(cmd):
        out += [x.group(1) for x in _BASH_PATH.finditer(m.group(1))]
    out += [m.group(1) for m in _BASH_REDIRECT.finditer(cmd)]
    seen: list[str] = []
    for fp in out:
        fp = str(Path(fp).expanduser()) if fp.startswith("~/") else fp
        if fp not in seen and looks_like_artifact(fp, cwd):
            seen.append(fp)
    return seen[:6]


def _ts(rec: dict) -> float | None:
    return github._iso(rec.get("timestamp"))


def _result_text(b: dict) -> str:
    c = b.get("content")
    return c if isinstance(c, str) else " ".join(x.get("text", "") for x in (c or []) if isinstance(x, dict))


def scan_candidates(path: Path, offset: int = 0, cwd: str | None = None, final: bool = False) -> tuple[list[dict], int]:
    """Artifact candidates in a Claude transcript from byte `offset` on → (candidates, the offset to resume from). A publish whose result hasn't
    been written yet holds the resume point back, so the pair is never split across two scans — unless `final` (the chat has gone quiet: a publish
    still unanswered now never will be)."""
    cands: list[dict] = []
    pending: dict[str, dict] = {}
    pos = offset
    with path.open("rb") as f:
        f.seek(offset)
        for raw in f:
            line_start = pos
            pos += len(raw)
            if not raw.endswith(b"\n"):
                pos = line_start  # a half-written last line: pick it up next time
                break
            is_use = b'"tool_use"' in raw
            bash_file = is_use and b'"Bash"' in raw and _BASH_EXT.search(raw) is not None
            if not (is_use and (b'"Write"' in raw or b"Artifact" in raw or b"publish_files" in raw or b"Claude_Docs" in raw or bash_file)) and not (pending and b'"tool_result"' in raw):
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            c = (rec.get("message") or {}).get("content")
            for b in c if isinstance(c, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    name, inp = b.get("name") or "", b.get("input") or {}
                    if name == "Write":
                        fp = inp.get("file_path") or ""
                        if fp and looks_like_artifact(fp, cwd):
                            cands.append({"ref": fp, "ts": _ts(rec), "title": "", "description": ""})
                    elif name == "Bash":
                        for fp in _bash_files(inp.get("command") or "", cwd):
                            cands.append({"ref": fp, "ts": _ts(rec), "title": "", "description": "", "must_exist": True})
                    elif name in _PUBLISH_TOOLS and (inp.get("action") in (None, "", "publish")):
                        if inp.get("url") and _ARTIFACT_URL.search(str(inp["url"])):  # an in-place update of one already published
                            cands.append({"ref": _ARTIFACT_URL.search(str(inp["url"])).group(0), "ts": _ts(rec), "title": "", "description": inp.get("description") or "",
                                          "src_file": inp.get("file_path")})
                        else:
                            pending[b.get("id")] = {"pos": line_start, "ts": _ts(rec), "description": inp.get("description") or "", "src_file": inp.get("file_path"),
                                                    "title": ""}
                    elif name in _DOCS_TOOLS:
                        cr = ((inp.get("container") or {}).get("create") or {}) if isinstance(inp.get("container"), dict) else {}
                        if cr or name.endswith("__create"):
                            pending[b.get("id")] = {"pos": line_start, "ts": _ts(rec), "description": "", "src_file": None, "title": cr.get("name") or inp.get("name") or ""}
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                    pend = pending.pop(b["tool_use_id"])
                    m = _ARTIFACT_URL.search(_result_text(b))
                    if m:  # (an error result carries no URL — nothing was published)
                        cands.append({"ref": m.group(0), "ts": pend["ts"], "title": pend["title"], "description": pend["description"], "src_file": pend["src_file"]})
    resume = pos if final else min([v["pos"] for v in pending.values()] + [pos])
    return cands, resume


def _scan_state(chat_id: str) -> int:
    with db.connect() as con:
        r = con.execute("SELECT offset FROM artifact_scan WHERE chat_id = ?", (chat_id,)).fetchone()
    return int(r["offset"]) if r else 0


def _save_scan(chat_id: str, offset: int) -> None:
    with db.connect() as con:
        con.execute("INSERT INTO artifact_scan (chat_id, offset, scanned) VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE SET offset = excluded.offset, scanned = excluded.scanned",
                    (chat_id, offset, time.time()))


def scan_chat(chat: dict, *, rescan: bool = False) -> int:
    """Look for new artifacts in a chat's transcript since the last scan and log them (source 'tool'). → how many were added or updated."""
    if (chat.get("agent") or "claude") != "claude":
        return 0
    try:
        path = sessions._find_transcript(chat["id"])
    except Exception:  # noqa: BLE001
        return 0
    if not path or not path.exists():
        _save_scan(chat["id"], int(chat.get("size") or 0))  # nothing to read yet: don't pick this chat again until it grows
        return 0
    size = path.stat().st_size
    off = 0 if rescan else _scan_state(chat["id"])
    if off > size:
        off = 0  # the transcript was rewritten
    quiet = time.time() - float(chat.get("last_active") or 0) > 600
    cands, resume = scan_candidates(path, off, chat.get("cwd"), final=quiet)
    n = 0
    for c in cands:
        try:
            ref = c["ref"]
            if c.get("must_exist") and not Path(ref).is_file():
                continue  # a shell command can mention a path it never made (`open /path/to/report.html` in a how-to)
            title = c.get("title") or ""
            if not title and c.get("src_file"):  # a published file: its own <title> names it best
                sf = Path(c["src_file"])
                title = _html_title(sf) if sf.exists() else ""
            add(chat["id"], ref, title=title, description=c.get("description") or "", source="tool", created=c.get("ts"), cwd=chat.get("cwd"))
            n += 1
        except ValueError:
            continue  # a credentials-looking file, a directory…: skip quietly
    _save_scan(chat["id"], resume)
    refresh_copies(chat["id"])
    return n


def scan_pending(chats: list[dict], limit: int = 4) -> tuple[int, int]:
    """Scan up to `limit` chats (given newest first) that have transcript they haven't been scanned for → (artifacts logged, chats scanned). Never-scanned
    chats come first; a chat that is still growing is re-read at most once a minute."""
    with db.connect() as con:
        seen = {r["chat_id"]: (r["offset"], r["scanned"]) for r in con.execute("SELECT chat_id, offset, scanned FROM artifact_scan").fetchall()}
    now = time.time()
    due = []
    for c in chats:
        if (c.get("agent") or "claude") != "claude" or not (c.get("size") or 0):
            continue
        off, at = seen.get(c["id"], (None, 0))
        if off is None:
            due.append((0, c))
        elif off < (c.get("size") or 0) and now - at > 60:
            due.append((1, c))
    n = scanned = 0
    for _, c in sorted(due, key=lambda x: x[0])[:limit]:
        scanned += 1
        try:
            n += scan_chat(c)
        except Exception:  # noqa: BLE001 — one unreadable transcript must not stop the rest
            _save_scan(c["id"], int(c.get("size") or 0))
    return n, scanned


def refresh_copies(chat_id: str) -> int:
    """Re-copy file artifacts whose source changed since (an agent keeps editing its report). → how many were refreshed."""
    n = 0
    with db.connect() as con:
        rows = con.execute("SELECT id, ref, stored, sha, size FROM artifacts WHERE chat_id = ? AND ref_type = 'file' AND hidden = 0", (chat_id,)).fetchall()
        for r in rows:
            p = Path(r["ref"])
            try:
                if not p.is_file() or (p.stat().st_size == r["size"] and r["stored"] and Path(r["stored"]).exists() and _sha(p) == r["sha"]):
                    continue
            except OSError:
                continue
            stored, size, sha = _store(r["id"], p, r["sha"], r["stored"])
            if sha and sha != r["sha"]:
                con.execute("UPDATE artifacts SET stored = ?, size = ?, sha = ?, updated = ? WHERE id = ?", (stored, size, sha, time.time(), r["id"]))
                n += 1
    return n


# --- Haiku's claims, verified ---------------------------------------------------------------------
def _in_transcript(path: Path | None, needle: str) -> bool:
    if not path or not needle:
        return False
    nb = needle.encode()
    try:
        with path.open("rb") as f:
            tail = b""
            for chunk in iter(lambda: f.read(8 << 20), b""):
                if nb in tail + chunk:
                    return True
                tail = chunk[-len(nb):]
    except OSError:
        return False
    return False


def add_from_summary(chat: dict, items: list, transcript: Path | None) -> int:
    """Log the deliverables the summary pass listed — but only those it can prove: a URL must appear in the transcript, a file must exist on disk or be
    named in the transcript. Source code and credentials are refused. → how many were kept."""
    kept = 0
    for it in (items or [])[:8]:
        if not isinstance(it, dict):
            continue
        ref = _clean_url(str(it.get("ref") or ""))
        if not ref:
            continue
        try:
            if re.match(r"https?://", ref, re.I):
                if not _in_transcript(transcript, ref):
                    continue
            else:
                p = Path(ref).expanduser()
                if not p.is_absolute() and chat.get("cwd"):
                    p = Path(chat["cwd"]) / p
                if p.suffix.lower() in _CODE_EXTS or not (p.exists() or _in_transcript(transcript, ref)):
                    continue
            title = str(it.get("title") or "").strip()[:140]
            leaf = ref.rstrip("/").rsplit("/", 1)[-1].lower()
            if title.lower() in (leaf, Path(leaf).stem):  # a file name isn't a title: keep what the file's own <title> / the scanner gave
                title = ""
            add(chat["id"], ref, title=title, description=str(it.get("description") or "")[:300], kind=str(it.get("kind") or ""),
                source="haiku", cwd=chat.get("cwd"))
            kept += 1
        except ValueError:
            continue
    return kept
