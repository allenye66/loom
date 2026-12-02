"""Open PR branches → local worktrees (D37): the chat header's `⧉ terminal` can open a shell on any open PR's branch.

You have many PRs in flight and want a terminal *on that branch* (to run it, poke at it, rebase it) without disturbing the worktree a chat
is using. `list_open` asks GitHub for the repo's open PRs and marks which ones already have a local worktree (a loom task's, or any other
`git worktree`); `open_branch` returns that worktree, or creates one — fetching the branch first — next to loom's other worktrees
(`<worktree_base>/<slug>`, honouring the repo's `.loom.yaml` `worktree_base`). The worktree is a plain `git worktree`, not a loom task: no
chat, no ports, nothing for loom to track or reap. Nothing is checked out in, or changed about, any existing worktree.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from loom.core import github, worktree as wt
from loom.core.config import DEFAULT_WORKTREE_BASE, load_repo_config

TTL = 45.0  # seconds a PR listing is reused (the picker is opened and closed repeatedly)
_cache: dict[tuple[str, bool], tuple[float, list[dict]]] = {}
_GH_FIELDS = "number,title,headRefName,isCrossRepository,isDraft,author,url,updatedAt"


class PrBranchError(ValueError):
    """Something the user can act on (not a git repo, branch gone from the remote, …) — the message is shown as-is."""


def _git(args: list[str], cwd: str | Path, timeout: float = 120.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise PrBranchError(f"git {args[0]} timed out") from e
    except OSError as e:  # git missing, or the directory is gone
        raise PrBranchError(f"couldn't run git in {cwd}: {e.strerror or e}") from e


def repo_root_of(cwd: str) -> Path:
    """The main checkout of the repo a directory (a worktree, usually) belongs to."""
    p = Path(cwd).expanduser()
    if not p.is_dir():
        raise PrBranchError(f"no such directory: {cwd}")
    cp = _git(["rev-parse", "--git-common-dir"], p)
    if cp.returncode != 0:
        raise PrBranchError(f"{cwd} isn't inside a git repository")
    common = (p / cp.stdout.strip()).resolve()
    if common.name != ".git":
        raise PrBranchError("bare repositories aren't supported here")
    return common.parent


def _slug(root: Path, cwd: str) -> str | None:
    """"owner/repo" on GitHub: from `gh` (as everywhere else), else from the origin URL."""
    slug = github.repo_for_dir(cwd)
    if slug:
        return slug
    cp = _git(["remote", "get-url", "origin"], root)
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", cp.stdout.strip()) if cp.returncode == 0 else None
    return m.group(1) if m else None


def worktrees(root: Path) -> dict[str, str]:
    """{branch: path} for every existing worktree of the repo that has a branch checked out (the main checkout included)."""
    cp = _git(["worktree", "list", "--porcelain"], root)
    out: dict[str, str] = {}
    for block in cp.stdout.split("\n\n"):
        path = branch = None
        prunable = False
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):]
            elif line.startswith("branch refs/heads/"):
                branch = line[len("branch refs/heads/"):]
            elif line.startswith("prunable"):
                prunable = True
        if path and branch and not prunable and Path(path).is_dir():
            out[branch] = path
    return out


def _same(a: str | None, b: str | None) -> bool:
    return bool(a and b and os.path.realpath(a) == os.path.realpath(b))


def list_open(cwd: str, mine: bool = True) -> dict:
    """The repo's open PRs, newest activity first, each with the local worktree already on its branch (or None).
    → {repo, slug, mine, here: {branch, path}, prs: [...], note?}"""
    root = repo_root_of(cwd)
    slug = _slug(root, cwd)
    cur = _git(["branch", "--show-current"], cwd).stdout.strip()
    out: dict = {"repo": root.name, "slug": slug, "mine": mine, "here": {"branch": cur or None, "path": cwd}, "prs": []}
    if not slug:
        out["note"] = "couldn't tell which GitHub repo this is (no `gh` login, or no github.com origin)"
        return out
    key = (slug, mine)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < TTL:
        raw = hit[1]
    else:
        args = ["pr", "list", "--repo", slug, "--state", "open", "--limit", "100", "--json", _GH_FIELDS]
        if mine:
            args += ["--author", "@me"]
        data = github._gh_json(args)
        if data is None:
            out["note"] = "couldn't read the PR list from GitHub (is `gh` installed and signed in?)"
            return out
        raw = data if isinstance(data, list) else []
        _cache[key] = (time.monotonic(), raw)
    wts = worktrees(root)
    for p in sorted(raw, key=lambda x: x.get("updatedAt") or "", reverse=True):
        cross = bool(p.get("isCrossRepository"))
        local = f"pr-{p['number']}" if cross else p.get("headRefName") or ""
        path = wts.get(local)
        out["prs"].append({
            "number": p["number"], "title": p.get("title") or "", "branch": p.get("headRefName") or "", "url": p.get("url"),
            "draft": bool(p.get("isDraft")), "author": (p.get("author") or {}).get("login"), "cross_repo": cross,
            "updated": github._iso(p.get("updatedAt")), "worktree": path, "current": _same(path, cwd),
        })
    return out


def _free_path(base: Path, slug: str, number: int) -> Path:
    for cand in (base / slug, base / f"{slug}-pr{number}"):
        if not cand.exists():
            return cand
    raise PrBranchError(f"{base / slug} already exists and isn't a worktree of this repo — move it, or open the branch yourself")


def open_branch(cwd: str, number: int, branch: str, cross_repo: bool = False) -> dict:
    """The worktree to open for a PR's branch: the existing one, else a new one (fetching the branch first).
    → {path, branch, created, behind}. `behind` = how many commits the local branch is behind origin (it's left untouched)."""
    if number <= 0:
        raise PrBranchError("bad PR number")
    root = repo_root_of(cwd)  # validates the directory first
    if not branch or _git(["check-ref-format", "--branch", branch], root).returncode != 0:
        raise PrBranchError(f"'{branch}' isn't a valid branch name")
    local = f"pr-{number}" if cross_repo else branch  # a fork's branch name could clash with ours — its checkout is `pr-<N>`
    remote_ref = f"refs/remotes/origin/pr-{number}" if cross_repo else f"refs/remotes/origin/{branch}"
    existing = worktrees(root).get(local)
    if existing:
        return {"path": existing, "branch": local, "created": False, "behind": _behind(root, local, remote_ref)}

    refspec = f"+refs/pull/{number}/head:{remote_ref}" if cross_repo else f"+refs/heads/{branch}:{remote_ref}"
    f = _git(["fetch", "origin", refspec], root, timeout=180)
    if f.returncode != 0:
        raise PrBranchError(f"couldn't fetch {'PR #' + str(number) if cross_repo else branch} from origin: {(f.stderr or f.stdout).strip()[-300:]}")
    cfg = load_repo_config(root)
    base = Path(cfg.worktree_base).expanduser() if cfg.worktree_base else DEFAULT_WORKTREE_BASE / cfg.name
    base.mkdir(parents=True, exist_ok=True)
    path = _free_path(base, wt.slugify(local), number)
    _git(["worktree", "prune"], root)  # a registered-but-deleted worktree dir would block the add
    if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{local}"], root).returncode == 0:
        cp = _git(["worktree", "add", str(path), local], root)  # the local branch exists (but isn't checked out anywhere): take it as it is
    else:
        cp = _git(["worktree", "add", "-b", local, str(path), remote_ref[len("refs/remotes/"):]], root)
        if cp.returncode == 0 and not cross_repo:
            _git(["branch", "--set-upstream-to", f"origin/{branch}", local], root)
    if cp.returncode != 0:
        raise PrBranchError(f"git worktree add failed: {(cp.stderr or cp.stdout).strip()[-300:]}")
    return {"path": str(path), "branch": local, "created": True, "behind": _behind(root, local, remote_ref)}


def _behind(root: Path, local: str, remote_ref: str) -> int:
    cp = _git(["rev-list", "--count", f"refs/heads/{local}..{remote_ref}"], root)
    try:
        return int(cp.stdout.strip()) if cp.returncode == 0 else 0
    except ValueError:
        return 0
