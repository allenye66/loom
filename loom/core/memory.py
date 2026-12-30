"""Memory management (D49): see, audit and prune what Claude remembers about each project.

Claude keeps per-project "auto-memory" under `~/.claude/projects/<project path with every non-alphanumeric char → ->/memory/`: a `MEMORY.md` INDEX that is loaded into
every session of that project, plus topic files (`*.md`, YAML frontmatter: name / description / type) that agents reach only through the index. Beside it the always-on
instructions: `~/.claude/CLAUDE.md` and rules, and the repo's `CLAUDE.md` / `.claude/rules/`. Nothing prunes any of it, and on the user's machine it had grown to 519 files for
one project with 71% of them NOT in the index — invisible to agents, never reviewed, many citing files that no longer exist.

This module is the audit side, deliberately conservative:
  * the memory files stay Claude's — loom writes none of its own state into them. "Kept" marks live in `~/.loom/memory_review.json`, bound to the file's content hash
    (an agent editing a kept memory un-keeps it: it shows as "changed");
  * every removal is reversible: archive / delete MOVE the file into `~/.loom/memory-trash/` (with the index line it had) and `restore` puts both back;
  * writes check the hash the user saw, so an agent writing the same file meanwhile is never silently overwritten;
  * the repo's CLAUDE.md files are shown, never edited here (they are checked-in code — change them in your editor, review them in git).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from loom.core import db, registry, repos, sessions
from loom.core.config import LOOM_HOME, ensure_dirs

CLAUDE_HOME = Path.home() / ".claude"
LEGACY_REVIEW_PATH = LOOM_HOME / "memory_review.json"  # the first version kept review marks here; imported into SQLite once (D50)
TRASH_DIR = LOOM_HOME / "memory-trash"

OLD_DAYS = 90  # a memory this long untouched is worth a second look
BIG_BYTES = 20_000  # ~5k tokens: a document, not a memory
DEAD_MIN = 3  # cites at least this many repo paths that no longer exist, and at least half of what it cites
_lock = threading.Lock()


class MemoryProblem(ValueError):
    """A refused operation; the message is shown to the user as-is."""


class Conflict(MemoryProblem):
    """The file changed since the user looked at it."""


# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
# small helpers
# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _projects_root() -> Path:
    return Path.home() / ".claude" / "projects"


def sha_of(data: bytes | str) -> str:
    return hashlib.sha1(data if isinstance(data, bytes) else data.encode("utf-8", "replace")).hexdigest()[:16]


def tokens(nbytes: int) -> int:
    return max(0, round(nbytes / 4))  # the usual rule of thumb; only ever shown as "~"


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def _write_atomic(p: Path, data: str | bytes) -> None:
    tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        if isinstance(data, str):
            tmp.write_text(data)
        else:
            tmp.write_bytes(data)
        with contextlib.suppress(OSError):
            shutil.copymode(p, tmp)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


_legacy_done = False


def _import_legacy() -> None:
    """The first version of this feature kept its marks in memory_review.json; fold them into SQLite once and set the file aside."""
    global _legacy_done
    if _legacy_done:
        return
    _legacy_done = True
    d = _read_json(LEGACY_REVIEW_PATH, None)
    if not isinstance(d, dict):
        return
    with db.connect() as con:
        for path, k in (d.get("kept") or {}).items():
            con.execute("INSERT OR IGNORE INTO memory_kept (path, sha, at) VALUES (?,?,?)", (path, k.get("sha", ""), k.get("at", 0)))
        for key, ts in (d.get("first_seen") or {}).items():
            con.execute("INSERT OR IGNORE INTO memory_seen (dir_key, first_seen) VALUES (?,?)", (key, ts))
    with contextlib.suppress(OSError):
        LEGACY_REVIEW_PATH.rename(LEGACY_REVIEW_PATH.with_suffix(".json.migrated"))


def _kept_all() -> dict[str, dict]:
    _import_legacy()
    with db.connect() as con:
        return {r["path"]: {"sha": r["sha"], "at": r["at"]} for r in con.execute("SELECT * FROM memory_kept")}


def _set_kept(path: str, sha: str | None) -> None:
    """Mark a file kept (bound to `sha`), or clear the mark (None)."""
    _import_legacy()
    with db.connect() as con:
        if sha is None:
            con.execute("DELETE FROM memory_kept WHERE path = ?", (path,))
        else:
            con.execute("INSERT INTO memory_kept (path, sha, at) VALUES (?,?,?) ON CONFLICT(path) DO UPDATE SET sha = excluded.sha, at = excluded.at", (path, sha, time.time()))


def _first_seen(key: str, now: float) -> float:
    """When loom first looked at this memory dir ("new" means: written after that)."""
    _import_legacy()
    with db.connect() as con:
        con.execute("INSERT OR IGNORE INTO memory_seen (dir_key, first_seen) VALUES (?,?)", (key, now))
        return con.execute("SELECT first_seen FROM memory_seen WHERE dir_key = ?", (key,)).fetchone()["first_seen"]


# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
# frontmatter + index
# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
_FM = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)


def frontmatter(text: str) -> dict:
    m = _FM.match(text)
    out = {"name": None, "description": None, "type": None}
    if not m:
        return out
    block = m.group(1)

    def pick(key: str, anchored: bool) -> str | None:
        mm = re.search(rf"^{'' if anchored else r'[ \t]*'}{key}:[ \t]*(.+?)[ \t]*$", block, re.M)
        if not mm:
            return None
        v = mm.group(1).strip()
        return v[1:-1] if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" else v

    out["name"] = pick("name", True)
    out["description"] = pick("description", True)
    out["type"] = pick("type", False)  # `metadata:\n  type: project` — never matches `node_type:`
    return out


_LINK = re.compile(r"\]\(([^)#\s]+\.md)\)")


def index_entries(text: str) -> list[dict]:
    """The topic files MEMORY.md points to: [{file, line (0-based), raw}]."""
    out = []
    for i, line in enumerate(text.splitlines()):
        for m in _LINK.finditer(line):
            out.append({"file": m.group(1), "line": i, "raw": line})
    return out


# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
# scopes: global, each registered project, and memory dirs that belong to neither
# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _instruction_files(root: Path | None) -> list[Path]:
    out: list[Path] = []
    base = CLAUDE_HOME if root is None else root
    for rel in (("CLAUDE.md",), ("CLAUDE.local.md",)):
        p = base.joinpath(*rel)
        if p.is_file():
            out.append(p)
    rules = CLAUDE_HOME / "rules" if root is None else root / ".claude" / "rules"
    if rules.is_dir():
        out += sorted(p for p in rules.rglob("*.md") if p.is_file())
    return out


def _memory_dir_for(root: str) -> Path | None:
    for r in (root, os.path.realpath(root)):
        d = sessions.claude_project_dir(r) / "memory"
        if d.is_dir():
            return d
    return None


def scopes() -> list[dict]:
    """[{id, name, kind: global|project|stray, root, memory_dir, note}] — global first, then projects (registered order), then strays."""
    out: list[dict] = [{"id": "global", "name": "Global", "kind": "global", "root": None, "memory_dir": None, "note": "your user-level instructions (~/.claude)"}]
    claimed: set[Path] = set()
    for r in repos.list_repos(include_hidden=True):
        md = _memory_dir_for(r["root"])
        if md:
            claimed.add(md.resolve())
        out.append({"id": f"project:{r['name']}", "name": r["name"], "kind": "project", "root": r["root"], "memory_dir": str(md) if md else None, "note": None})
    # memory dirs of a loom worktree (a chat in it wrote memory under ITS path) — invisible to the project's other chats
    wt = {}
    for t in registry.list_tasks():
        if t.worktree_path:
            wt[sessions.claude_project_dir(t.worktree_path).resolve()] = t
    root = _projects_root()
    if root.is_dir():
        for d in sorted(root.iterdir()):
            m = d / "memory"
            if not m.is_dir() or m.resolve() in claimed or not any(m.glob("*.md")):
                continue
            t = wt.get(d.resolve())
            if t:
                out.append({"id": f"dir:{d.name}", "name": f"{t.repo} · worktree {t.id}", "kind": "stray", "root": t.worktree_path, "memory_dir": str(m),
                            "note": f"written from the worktree '{t.id}' — the project's other chats never see these"})
            else:
                out.append({"id": f"dir:{d.name}", "name": d.name, "kind": "stray", "root": None, "memory_dir": str(m), "note": "belongs to no registered project"})
    return out


def scope(scope_id: str) -> dict:
    for s in scopes():
        if s["id"] == scope_id:
            return s
    raise KeyError(scope_id)


# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
# repo paths a memory cites (to find the ones that no longer exist)
# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
_REF = re.compile(r"`([A-Za-z0-9_./@-]+\.(?:py|ts|tsx|js|jsx|md|yaml|yml|json|sh|zsh|sql|css|html|toml)|[A-Za-z0-9_.@-]+/[A-Za-z0-9_./@-]+)`")
_tracked: dict[str, tuple[float, set[str]]] = {}


def _tracked_suffixes(root: str) -> set[str] | None:
    """Every `/`-suffix of every git-tracked path ('a/b/c.py' → 'a/b/c.py', 'b/c.py', 'c.py'), so a memory's `backend/api/x.py` or just `api/x.py` both resolve."""
    now = time.time()
    hit = _tracked.get(root)
    if hit and now - hit[0] < 120:
        return hit[1]
    try:
        out = subprocess.run(["git", "-C", root, "ls-files"], capture_output=True, text=True, timeout=15, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    suf: set[str] = set()
    for line in out.splitlines():
        parts = line.split("/")
        for i in range(len(parts)):
            suf.add("/".join(parts[i:]))
        for n in range(1, len(parts)):  # the directories on the way too (a memory may cite `backend/api`)
            d = parts[:n]
            for i in range(len(d)):
                suf.add("/".join(d[i:]))
    _tracked[root] = (now, suf)
    return suf


def cited_paths(text: str) -> list[str]:
    toks = set()
    for m in _REF.findall(text):
        if "/" not in m or m.startswith(("http", "~", "/", ".", "-")) or any(c in m for c in "*<>{}$") or m.endswith("/") and len(m) < 4:
            continue
        toks.add(m.rstrip("/"))
    return sorted(toks)


def dead_refs(text: str, root: str | None) -> tuple[int, int]:
    """(paths cited, of those how many no longer exist in the repo). (0, 0) when there is no repo to check against."""
    if not root:
        return 0, 0
    tracked = _tracked_suffixes(root)
    if tracked is None:
        return 0, 0
    cited = cited_paths(text)
    return len(cited), sum(1 for c in cited if c not in tracked and not os.path.exists(os.path.join(root, c)))


# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
# the inventory
# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _file_info(f: Path, indexed: set[str], root: str | None, kept_all: dict, first_seen: float, now: float) -> dict:
    data = f.read_bytes()
    text = data.decode("utf-8", "replace")
    st = f.stat()
    fm = frontmatter(text)
    sha = sha_of(data)
    age = (now - st.st_mtime) / 86400
    cited, dead = dead_refs(text, root)
    kept = kept_all.get(str(f))
    kept_valid = bool(kept and kept.get("sha") == sha)
    flags = []
    if f.name not in indexed:
        flags.append("orphan")
    if age > OLD_DAYS:
        flags.append("old")
    if dead >= DEAD_MIN and dead * 2 >= cited:
        flags.append("dead-refs")
    if st.st_size > BIG_BYTES:
        flags.append("big")
    if kept and not kept_valid:
        flags.append("changed")  # you kept it, an agent edited it since
    elif not kept and first_seen and st.st_mtime > first_seen:
        flags.append("new")
    return {
        "path": str(f), "file": f.name, "title": fm["name"] or f.stem, "description": fm["description"], "type": fm["type"] or "?",
        "size": st.st_size, "tokens": tokens(st.st_size), "mtime": st.st_mtime, "age_days": round(age, 1), "sha": sha,
        "indexed": f.name in indexed, "cited": cited, "dead_refs": dead, "flags": flags, "kept": kept_valid,
        "needs_review": bool(flags) and not kept_valid,
    }


def inventory(scope_id: str) -> dict:
    sc = scope(scope_id)
    now = time.time()
    instr = _instruction_files(None) if sc["kind"] == "global" else _instruction_files(Path(sc["root"])) if sc["root"] and sc["kind"] == "project" else []
    instructions = []
    for p in instr:
        with contextlib.suppress(OSError):
            n = p.stat().st_size
            instructions.append({"path": str(p), "name": _display(p, sc), "bytes": n, "tokens": tokens(n), "sha": sha_of(p.read_bytes()), "editable": False})
    # the global instructions are always on for every project, so a project's "always on" total includes them (they are listed once, under Global)
    glob_bytes = 0 if sc["kind"] == "global" else sum(p.stat().st_size for p in _instruction_files(None) if p.exists())
    out = {**sc, "instructions": instructions, "files": [], "index": None, "always_on": None}
    md = Path(sc["memory_dir"]) if sc.get("memory_dir") else None
    idx_bytes = idx_lines = 0
    if md and md.is_dir():
        first_seen = _first_seen(md.parent.name, now)
        kept_all = _kept_all()
        idx_path = md / "MEMORY.md"
        idx_text = idx_path.read_text(errors="replace") if idx_path.exists() else ""
        entries = index_entries(idx_text)
        idx_bytes, idx_lines = len(idx_text.encode()), len(idx_text.splitlines())
        indexed = {e["file"] for e in entries}
        files = [_file_info(f, indexed, sc["root"], kept_all, first_seen, now) for f in sorted(md.glob("*.md")) if f.name != "MEMORY.md"]
        names = {f["file"] for f in files}
        out["files"] = files
        out["index"] = {
            "path": str(idx_path), "exists": idx_path.exists(), "bytes": idx_bytes, "lines": idx_lines, "tokens": tokens(idx_bytes),
            "sha": sha_of(idx_text) if idx_path.exists() else None,
            "dangling": [{"file": e["file"], "line": e["line"], "raw": e["raw"]} for e in entries if e["file"] not in names],
        }
    instr_bytes = sum(i["bytes"] for i in instructions)
    out["always_on"] = {"index_bytes": idx_bytes, "index_lines": idx_lines, "instruction_bytes": instr_bytes, "global_bytes": glob_bytes,
                        "tokens": tokens(idx_bytes + instr_bytes + glob_bytes)}
    c = {"files": len(out["files"]), "indexed": sum(f["indexed"] for f in out["files"]), "needs_review": sum(f["needs_review"] for f in out["files"]),
         "kept": sum(f["kept"] for f in out["files"]), "bytes": sum(f["size"] for f in out["files"])}
    for fl in ("orphan", "old", "dead-refs", "big", "new", "changed"):
        c[fl] = sum(1 for f in out["files"] if fl in f["flags"] and not f["kept"])
    c["dangling"] = len((out["index"] or {}).get("dangling", []))
    out["counts"] = c
    return out


def _display(p: Path, sc: dict) -> str:
    base = CLAUDE_HOME if sc["kind"] == "global" else Path(sc["root"])
    try:
        rel = str(p.relative_to(base))
    except ValueError:
        rel = p.name
    return ("~/.claude/" if sc["kind"] == "global" else "") + rel


def overview() -> list[dict]:
    """Every scope with just its numbers (what the panel's left column shows)."""
    out = []
    for s in scopes():
        inv = inventory(s["id"])
        out.append({k: inv[k] for k in ("id", "name", "kind", "root", "memory_dir", "note", "counts", "always_on")})
    return out


# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
# which paths loom will touch
# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _is_memory_path(p: Path) -> bool:
    try:
        rp = p.resolve()
        root = _projects_root().resolve()
        return rp.suffix == ".md" and rp.is_relative_to(root) and rp.parent.name == "memory" and rp.parent.parent.parent == root
    except OSError:
        return False


def _instruction_paths() -> set[str]:
    out = {str(p) for p in _instruction_files(None)}
    for s in scopes():
        if s["kind"] == "project" and s["root"]:
            out |= {str(p) for p in _instruction_files(Path(s["root"]))}
    return out


def read_file(path: str) -> dict:
    p = Path(path)
    if _is_memory_path(p):
        editable, kind = True, ("index" if p.name == "MEMORY.md" else "memory")
    elif str(p) in _instruction_paths():
        editable, kind = False, "instructions"
    else:
        raise MemoryProblem("not a memory or instructions file loom manages")
    try:
        data = p.read_bytes()
    except OSError as e:
        raise MemoryProblem(f"can't read it: {e.strerror or e}") from e
    text = data.decode("utf-8", "replace")
    st = p.stat()
    return {"path": str(p), "kind": kind, "editable": editable, "content": text, "sha": sha_of(data), "size": st.st_size, "mtime": st.st_mtime, "tokens": tokens(st.st_size),
            **({"frontmatter": frontmatter(text)} if kind == "memory" else {})}


def write_file(path: str, content: str, expect_sha: str) -> dict:
    p = Path(path)
    if not _is_memory_path(p):
        raise MemoryProblem("only memory files can be edited here (the repo's CLAUDE.md files are code: change them in your editor)")
    with _lock:
        try:
            cur = p.read_bytes()
        except OSError as e:
            raise MemoryProblem(f"can't read it: {e.strerror or e}") from e
        if sha_of(cur) != expect_sha:
            raise Conflict("this file changed since you opened it (an agent may have just written it) — reopen it and apply your edit again")
        _write_atomic(p, content)
        return {"sha": sha_of(content), "size": len(content.encode())}


# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
# actions
# ------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _require_memory_file(path: str) -> Path:
    p = Path(path)
    if not _is_memory_path(p) or p.name == "MEMORY.md":
        raise MemoryProblem("not a memory topic file")
    if not p.is_file():
        raise MemoryProblem("that file is gone")
    return p


def keep(path: str, on: bool = True) -> dict:
    p = _require_memory_file(path)
    _set_kept(str(p), sha_of(p.read_bytes()) if on else None)
    return {"kept": on}


def _drop_index_lines(md: Path, filename: str) -> list[str]:
    """Remove every MEMORY.md line that points at `filename`; returns the removed lines (so a restore can put them back)."""
    idx = md / "MEMORY.md"
    if not idx.exists():
        return []
    text = idx.read_text(errors="replace")
    keep_lines, removed = [], []
    for line in text.splitlines():
        if any(m.group(1) == filename for m in _LINK.finditer(line)):
            removed.append(line)
        else:
            keep_lines.append(line)
    if removed:
        _write_atomic(idx, "\n".join(keep_lines) + ("\n" if text.endswith("\n") or keep_lines else ""))
    return removed


def _add_index_line(md: Path, line: str) -> None:
    idx = md / "MEMORY.md"
    text = idx.read_text(errors="replace") if idx.exists() else ""
    if line in text.splitlines():
        return
    _write_atomic(idx, text + ("" if not text or text.endswith("\n") else "\n") + line + "\n")


def _move_out(path: str, kind: str) -> dict:
    p = _require_memory_file(path)
    md = p.parent
    with _lock:
        removed = _drop_index_lines(md, p.name)
        tid = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        d = TRASH_DIR / tid
        d.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(d / p.name))
        (d / "meta.json").write_text(json.dumps({"orig": str(p), "kind": kind, "index_lines": removed, "at": time.time(), "name": p.name, "memory_dir": str(md)}))
        _set_kept(str(p), None)
    return {"trash_id": tid, "removed_index_lines": len(removed)}


def archive(path: str) -> dict:
    """Out of Claude's memory dir and out of the index — but kept (loom's archive), and restorable. For "still true, but not worth loading every session"."""
    return _move_out(path, "archive")


def delete(path: str) -> dict:
    """Into loom's trash (restorable) — never `rm`."""
    return _move_out(path, "delete")


def restore(trash_id: str) -> dict:
    d = TRASH_DIR / trash_id
    meta = _read_json(d / "meta.json", None)
    if not meta or ".." in trash_id or "/" in trash_id:
        raise MemoryProblem("nothing to restore (already restored, or never existed)")
    dest = Path(meta["orig"])
    if dest.exists():
        raise MemoryProblem(f"{dest.name} exists again in that project's memory — rename or remove it first")
    if not _is_memory_path(dest):
        raise MemoryProblem("that location is no longer a memory dir")
    with _lock:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(d / meta["name"]), str(dest))
        for line in meta.get("index_lines") or []:
            _add_index_line(dest.parent, line)
        shutil.rmtree(d, ignore_errors=True)
    return {"restored": str(dest)}


def add_to_index(path: str) -> dict:
    """Give an orphan a line in MEMORY.md (from its frontmatter) — making it always-on. A deliberate, per-file choice: bulk-indexing would multiply every session's cost."""
    p = _require_memory_file(path)
    fm = frontmatter(p.read_text(errors="replace"))
    title = (fm["name"] or p.stem).replace("]", ")").replace("[", "(")
    hook = (fm["description"] or "").strip().replace("\n", " ")
    hook = hook if len(hook) <= 160 else hook[:157] + "…"
    line = f"- [{title}]({p.name})" + (f" — {hook}" if hook else "")
    with _lock:
        if any(m.group(1) == p.name for m in _LINK.finditer((p.parent / "MEMORY.md").read_text(errors="replace") if (p.parent / "MEMORY.md").exists() else "")):
            return {"added": False, "line": line}
        _add_index_line(p.parent, line)
    return {"added": True, "line": line}


def trash_list(limit: int = 50) -> list[dict]:
    out = []
    if TRASH_DIR.is_dir():
        for d in sorted(TRASH_DIR.iterdir(), reverse=True)[:limit]:
            m = _read_json(d / "meta.json", None)
            if m:
                out.append({"id": d.name, "name": m.get("name"), "kind": m.get("kind"), "orig": m.get("orig"), "at": m.get("at"), "had_index_line": bool(m.get("index_lines"))})
    return out
