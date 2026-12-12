"""Server-side persistent *terminal* sessions — the real agent TUI in the browser.

loom runs the **actual** interactive CLI (`claude`, `grok`, or `codex`) under a PTY and streams
its raw bytes to xterm.js, so every slash command / permission prompt / feature works
with zero reimplementation. This is the only chat surface loom exposes (see
docs/ARCHITECTURE.md). Agent choice is per-chat (`agent` in the sessions overlay).

A detached host keeps the agent alive across browser disconnects *and* loom restarts
(there's no hot-reload — every backend edit restarts the server; a bare PTY would die
with it):

- **pty** ("smooth scroll") — the only host loom starts: agent under a detached
  `loom.core.pty_server` daemon on a Unix socket, using the *inline* renderer. No
  alternate screen, so xterm.js owns a real scrollback — native wheel scroll,
  drag-select/copy, and none of the three-emulator (Ink↔tmux↔xterm) width desync that
  garbled the tmux mode.
- **tmux** ("classic", legacy): the original fullscreen-pinned mode — agent inside a tmux
  session (`loomx-<chat_id>`), loom attached via one PTY. loom no longer starts these; it
  only keeps driving one that is still alive (see `terminal_backend()`), until it exits.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import functools
import os
import pty
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

from loom.core import agents
from loom.core import events as events_mod
from loom.core.draft import DraftTracker
from loom.core import sessions as sessions_mod
from loom.core.config import LOGS_DIR, LOOM_HOME
from loom.core.pty_server import (
    CMD_SNAPSHOT,
    ESCAPE,
    encode_resize,
    encode_snapshot_request,
    is_session_alive,
    kill_session,
)
from loom.core.runtime import _RESILIENCE_ENV, _loom_runtime

_registry: dict[str, "_SessionBase"] = {}
# chat_id → the close_chat() currently stopping that chat's agent. Stopping one takes seconds
# (the daemon waits on its child to exit), and callers no longer sit through it (archive replies
# at once); re-opening the chat must wait that out, or the dying daemon's last act — unlinking
# its socket files — would delete the new daemon's.
_closing: dict[str, "asyncio.Task[bool]"] = {}

_SEND_TIMEOUT = 5.0          # max seconds to push a frame to one subscriber before dropping it
_BACKLOG_MAX = 256 * 1024    # bytes of recent output kept for replay-on-attach
_READ_CHUNK = 65536
_SOCK_DIR = LOOM_HOME / "pty-sockets"   # one AF_UNIX socket per pty-backed session
# "I'm running inside Claude Code" markers — scrub them from the child so a nested
# `claude` doesn't inherit auto-approve (see CLAUDE.md). Auth/API-key vars are untouched.
_SCRUB = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")

DEFAULT_BACKEND = "pty"


def _tmux() -> str | None:
    return shutil.which("tmux")


def session_name(chat_id: str) -> str:
    """Stable slug for a chat — the tmux session name (how a native terminal attaches the
    same session) and the pty socket filename base."""
    return "loomx-" + re.sub(r"[^a-zA-Z0-9_-]", "-", chat_id)[:60]


def _socket_path(chat_id: str) -> str:
    return str(_SOCK_DIR / (session_name(chat_id) + ".sock"))


NEEDS_DIR = agents.NEEDS_DIR  # per-chat "needs you" markers (written/cleared by agent hooks)


def _marker_path(chat_id: str) -> Path:
    """File whose existence means 'this chat is waiting on you'. Set by Stop/Notification
    hooks, cleared by UserPromptSubmit; read by list_active()."""
    return agents._marker_path(chat_id)


def _agent_for(chat_id: str) -> agents.AgentId:
    """Locked agent for this chat (overlay); defaults to claude for legacy chats."""
    return agents.normalize_agent(sessions_mod.get_overlay(chat_id).get("agent"))


def _codex_claimed_ids() -> set[str]:
    """Codex session ids already owned by some chat — its own id (an external codex
    session surfaced under its native uuid) or an `agent_session_id` binding."""
    claimed: set[str] = set()
    for cid, ov in sessions_mod.overlay_all().items():
        claimed.add(cid)
        asid = ov.get("agent_session_id")
        if asid:
            claimed.add(str(asid))
    return claimed


def _codex_session_id(chat_id: str, cwd: str | None, *, fresh_after: float | None = None) -> str | None:
    """Resolve (and persist) the native codex session id behind a loom chat.

    Codex mints its own uuid at launch — loom can't pre-set it like claude/grok's
    --session-id — so the id is bound after the fact: chat id itself (external codex
    chat) → overlay binding → the notify-hook file (exact: carries thread-id) → a
    rollout cwd-scan (heuristic; sound because worktree↔chat is 1:1). `fresh_after`
    is passed by the post-launch watcher so a just-created chat only scans rollouts
    being written now; the pre-launch recovery path (lost binding) passes None and
    takes the worktree's newest. Blocking (file IO) — call off the event loop."""
    if agents.find_codex_rollout(chat_id) is not None:
        return chat_id  # the chat id IS the native uuid — no binding needed
    asid = sessions_mod.get_overlay(chat_id).get("agent_session_id")
    if asid:
        return str(asid)
    asid = agents.codex_notify_binding(chat_id)
    if not asid and cwd:
        asid = agents.discover_codex_session(cwd, _codex_claimed_ids(), after_ts=fresh_after)
    if asid:
        sessions_mod.set_overlay(chat_id, {"agent_session_id": asid})
    return asid


def _agent_argv(chat_id: str, cwd: str | None, *, fullscreen: bool, initial_prompt: str | None = None) -> list[str]:
    """Build argv for the chat's locked agent (resume if transcript exists, else mint id), on its
    pinned model / effort if it has them (overlay — set by `loom chats spawn`).
    `initial_prompt` = the first message for a brand-new session (headless spawn)."""
    agent = _agent_for(chat_id)
    ov = sessions_mod.get_overlay(chat_id)
    asid = _codex_session_id(chat_id, cwd) if agent == "codex" else (
        ov.get("agent_session_id") if agent == "claude" else None  # a claude chat whose session has another id
    )
    return agents.build_argv(
        agent, chat_id, cwd, fullscreen=fullscreen, agent_session_id=asid, initial_prompt=initial_prompt,
        model=ov.get("model"), effort=ov.get("effort"),
    )


def _prepare_claude_launch(chat_id: str, cwd: str | None) -> None:
    """Before starting a claude chat that isn't already running: (1) if it has no transcript under
    its own id, look for its conversation under another session id and bind it, so it RESUMES
    instead of starting blank (sessions.repair_binding); (2) if claude's daemon is hosting that
    session in the background, stop it when idle (agents.ensure_not_in_background — raises
    SessionBusy when it's busy). Blocking."""
    if process_alive(chat_id):
        return
    sessions_mod.repair_binding(chat_id)
    asid = sessions_mod.get_overlay(chat_id).get("agent_session_id") or chat_id
    if agents.find_claude_transcript(asid) is not None:
        agents.ensure_not_in_background(asid, cwd)


def chat_settings(chat_id: str, cwd: str | None) -> dict:
    """A chat's agent and the model / effort it runs on. model/effort = what its session files
    say it's using now (so a mid-chat /model counts), else what loom launches it with: its pin,
    else the CLI's default model (None) and loom's default effort. `pinned_*` = the pin alone."""
    agent = _agent_for(chat_id)
    ov = sessions_mod.get_overlay(chat_id)
    live = agents.live_settings(agent, chat_id, cwd, ov.get("agent_session_id") if agent in ("codex", "claude") else None)
    return {
        "agent": agent,
        "model": live["model"] or ov.get("model"),
        "effort": live["effort"] or ov.get("effort") or agents.DEFAULT_EFFORT,
        "pinned_model": ov.get("model"),
        "pinned_effort": ov.get("effort"),
    }


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    with contextlib.suppress(Exception):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(rows, 1), max(cols, 1), 0, 0))


class _SessionBase:
    """Common surface both hosts implement: subscriber fan-out, write buffering, and the
    async queue that serializes output to N WebSockets. Subclasses provide the transport
    (`_write_fd`), lifecycle (`open`/`close`), `resize`, `repaint`, and `subscribe`."""

    backend = "?"  # "tmux" | "pty" — mirrored to the browser so it picks the right wheel path

    def __init__(self, chat_id: str, cwd: str | None) -> None:
        self.key = chat_id
        self.chat_id = chat_id
        self.cwd = cwd
        self.cols, self.rows = 120, 32
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wbuf = bytearray()  # pending input writes — drained completely (big pastes short-write)
        self._writer_on = False
        # /clear guard (see _guard_input): reconstruction of the composer's current line.
        # bytearray = known contents; None = unknowable (cursor keys / history recall) → fail open.
        self._line_buf: bytearray | None = bytearray()
        self._paste_depth = 0        # inside bracketed paste (ESC[200~ … ESC[201~)
        self._guard_carry = b""      # partial paste marker split across write() chunks
        # "The user typed/submitted something" (set by _guard_input on real keystrokes —
        # mouse reports and bare escape sequences don't count). Codex has no
        # UserPromptSubmit-style hook to clear the needs-you marker, so loom clears it
        # from the input stream instead (clear_needs_on_typing, set by open_terminal).
        self._typed = False
        self.clear_needs_on_typing = False
        self.last_input = 0.0  # monotonic time of the last input written (keystrokes or loom's own)
        self.draft = DraftTracker()  # is there unsent text in the input box? (core/draft.py — the sidebar's draft marker)
        # First message for a brand-new session, passed as the CLI's startup prompt (headless
        # spawn — see start_chat). Consumed by the launch; never reused on a relaunch.
        self.initial_prompt: str | None = None
        self.subscribers: set = set()
        self.backlog = bytearray()
        self.outq: asyncio.Queue = asyncio.Queue()
        self._pump: asyncio.Task | None = None
        self._closed = False
        # Wall-clock of the last PTY output. claude's TUI animates (~1/sec) while it's
        # working, so "no output for a few seconds" ≈ idle/waiting-on-you. Powers the
        # sidebar's working-pulse vs "needs you" indicator. Starts "now" so a freshly
        # opened session reads as active until it actually goes quiet.
        self.last_output = time.monotonic()

    def _reset_input_state(self) -> None:
        """Forget what we knew about the composer — a freshly (re)started agent has an empty input box."""
        self._line_buf = bytearray()
        self._paste_depth = 0
        self._guard_carry = b""
        self._typed = False
        self.draft = DraftTracker()

    # --- transport hooks -------------------------------------------------------
    @property
    def attached(self) -> bool:
        raise NotImplementedError

    def _write_fd(self) -> int | None:
        """fd input is flushed to (PTY master for tmux, AF_UNIX socket for pty)."""
        raise NotImplementedError

    def _frame_input(self, data: bytes) -> bytes:
        """Transport framing for terminal input (pty escapes \\x1c; tmux is raw)."""
        return data

    # Submissions loom must NEVER forward to the CLI. /clear is client-side in claude: it
    # wipes the conversation and hops to a NEW session id, orphaning loom's chat↔task
    # mapping — and the only way it ever arrived through loom was keystrokes typed into a
    # stale-rendering tab (2026-07-09: five /clears silently executed against a live
    # session mid-work). Exact-line match on submit; prose merely containing "/clear"
    # is unaffected.
    _BLOCKED_SUBMITS = (b"/clear",)
    _PASTE_ON, _PASTE_OFF = b"\x1b[200~", b"\x1b[201~"
    _GUARD_LINE_CAP = 256  # longer lines can't equal a blocked command — stop tracking

    @staticmethod
    def _mouse_seq_end(data: bytes, i: int) -> int | None:
        """If a terminal MOUSE report starts at data[i] (== ESC), return its end index (exclusive);
        else None; or -1 if it starts like one but is truncated at the buffer end (caller carries).

        claude enables mouse tracking (?1000/1002/1003/1006h), so these stream constantly as you
        move/click over the terminal:
            SGR (1006):    ESC [ < digits ; digits ; digits (M|m)
            legacy (1000): ESC [ M  <btn> <col> <row>            (3 bytes after M)
        They are NOT composer input. Letting them null _line_buf makes the /clear guard fail OPEN
        (mouse mode = permanent taint), which is how /clear kept sailing through. Match them so the
        caller passes them through WITHOUT tainting line-tracking."""
        n = len(data)
        if i + 1 >= n or data[i + 1] != 0x5B:      # need "ESC ["
            return None
        if i + 2 >= n:
            return -1
        c = data[i + 2]
        if c == 0x4D:                              # legacy: ESC [ M + 3 bytes
            end = i + 6
            return end if end <= n else -1
        if c == 0x3C:                              # SGR: ESC [ < params (M|m)
            j = i + 3
            while j < n and (0x30 <= data[j] <= 0x39 or data[j] == 0x3B):  # digit / ';'
                j += 1
                if j - (i + 3) > 24:               # far longer than any real report → not mouse
                    return None
            if j >= n:
                return -1                          # truncated mid-params
            return j + 1 if data[j] in (0x4D, 0x6D) else None
        return None

    def _guard_input(self, data: bytes) -> bytes:
        """Swallow the Enter that would submit a blocked local command (today: /clear).

        Tracks the composer's current line from the raw keystroke stream: printable
        bytes append, backspace trims, ^C/^U reset, Enter submits. Bracketed-paste
        payload counts as typed text (so paste-then-Enter is guarded); any OTHER
        escape sequence makes the line unknowable (cursor moves, history recall) and
        the guard fails OPEN — never false-block real work. On a blocked submit the
        Enter is dropped and a BEL is fanned to subscribers: the terminal beeps, the
        typed text stays put unsent.
        """
        data = self._guard_carry + data
        self._guard_carry = b""
        out = bytearray()
        i, n = 0, len(data)
        while i < n:
            b = data[i]
            if b == 0x1B:
                rest = data[i:i + 6]
                if data.startswith(self._PASTE_ON, i):
                    self._paste_depth += 1
                    out += self._PASTE_ON
                    i += 6
                    continue
                if data.startswith(self._PASTE_OFF, i):
                    self._paste_depth = max(0, self._paste_depth - 1)
                    out += self._PASTE_OFF
                    i += 6
                    continue
                # Split paste marker at chunk end? Hold ≥2-byte prefixes for the next
                # chunk. A LONE trailing ESC is forwarded immediately — it's claude's
                # interrupt key and must never be delayed (costs us: taint, fail open).
                if 2 <= len(rest) < 6 and (self._PASTE_ON.startswith(rest) or self._PASTE_OFF.startswith(rest)):
                    self._guard_carry = bytes(data[i:])
                    return bytes(out)
                # Mouse reports flood in while claude has mouse tracking on. Pass them through
                # verbatim WITHOUT tainting _line_buf, else the guard fails open (see below) and
                # /clear sails through — the confirmed cause of stray /clear-offspring sessions.
                mend = self._mouse_seq_end(data, i)
                if mend == -1:                      # truncated mouse report → carry the tail
                    self._guard_carry = bytes(data[i:])
                    return bytes(out)
                if mend is not None:                # complete mouse report → transparent
                    out += data[i:mend]
                    i = mend
                    continue
                # Focus reports (ESC[I / ESC[O — the agents enable ?1004h, so xterm sends one every
                # time the terminal gains/loses focus, i.e. on the click before you type) aren't
                # composer edits either. Tainting on them made the line unknowable from the first
                # click — the /clear guard failed open and `loom chats send` couldn't see a draft.
                if data[i + 1:i + 3] in (b"[I", b"[O"):
                    out += data[i:i + 3]
                    i += 3
                    continue
                self._line_buf = None  # real (non-mouse) escape sequence → composer state unknowable
                out.append(b)
                i += 1
                continue
            if b in (0x0D, 0x0A):
                self._typed = True
                if self._paste_depth:  # literal newline inside a paste → composer newline
                    self._line_buf = bytearray()
                elif self._line_buf is not None and bytes(self._line_buf).strip() in self._BLOCKED_SUBMITS:
                    # Swallow the Enter AND erase the command from claude's composer, so it can't
                    # linger and fire later. Just dropping the Enter left "/clear" sitting in the
                    # composer; a reconnect/loom-restart resets _line_buf, and the next Enter on
                    # that still-present "/clear" sailed through the guard (empty buf → fail open)
                    # and executed — spawning the stray /clear-offspring chats. Backspaces == the
                    # exact tracked length; the cursor is known at end (any cursor escape → None).
                    out += b"\x7f" * len(self._line_buf)
                    self._line_buf = bytearray()
                    with contextlib.suppress(Exception):  # beep, best-effort
                        self.outq.put_nowait(("data", b"\x07"))
                    i += 1
                    continue  # swallow the Enter; composer is now cleared of the blocked command
                else:
                    self._line_buf = bytearray()  # normal submit → fresh line
                out.append(b)
                i += 1
                continue
            if b in (0x7F, 0x08) and not self._paste_depth:  # backspace
                self._typed = True
                if self._line_buf:
                    del self._line_buf[-1:]
                out.append(b)
                i += 1
                continue
            if b in (0x03, 0x15) and not self._paste_depth:  # ^C / ^U clear the line
                self._line_buf = bytearray()
                out.append(b)
                i += 1
                continue
            if self._line_buf is not None:
                if b >= 0x20:  # printable ASCII + any UTF-8 continuation
                    # Composer-trackable printable = real typing (escape-sequence bodies
                    # never get here — the ESC branch nulls _line_buf first; Enter above
                    # still marks typing while untracked, so a clear lands on submit).
                    self._typed = True
                    self._line_buf.append(b)
                    if len(self._line_buf) > self._GUARD_LINE_CAP:
                        self._line_buf = None
                else:
                    self._line_buf = None  # other control byte → unknowable
            out.append(b)
            i += 1
        return bytes(out)

    # --- I/O from the browser ------------------------------------------------
    def write(self, data: bytes) -> None:
        if self._write_fd() is None or not data:
            return
        self.last_input = time.monotonic()
        with contextlib.suppress(Exception):  # a status hint must never break typing
            self.draft.feed(data)
        data = self._guard_input(data)
        if self._typed:
            self._typed = False
            if self.clear_needs_on_typing:  # codex: no prompt-submit hook → clear on typing
                with contextlib.suppress(OSError):
                    _marker_path(self.chat_id).unlink(missing_ok=True)
        if not data:
            return
        self._wbuf += self._frame_input(data)
        self._flush_writes()

    def _raw_send(self, framed_bytes: bytes) -> None:
        """Queue already-framed bytes (control frames bypass _frame_input)."""
        if self._write_fd() is None or not framed_bytes:
            return
        self._wbuf += framed_bytes
        self._flush_writes()

    def _flush_writes(self) -> None:
        # Drain pending input. os.write on a non-blocking fd can SHORT-write (a large
        # paste exceeds the buffer); ignoring the return value silently dropped the tail —
        # that's why a big paste arrived as only ~12 lines. Loop to write everything; if it
        # can't all go now, finish via an add_writer callback once the fd is writable again.
        fd = self._write_fd()
        if fd is None:
            return
        while self._wbuf:
            try:
                n = os.write(fd, self._wbuf)
            except BlockingIOError:
                break  # buffer full — wait for writable
            except OSError:
                self._wbuf.clear()
                break
            if n <= 0:
                break
            del self._wbuf[:n]
        loop = self._loop
        if loop is None:
            return
        if self._wbuf and not self._writer_on:
            with contextlib.suppress(Exception):
                loop.add_writer(fd, self._flush_writes)
                self._writer_on = True
        elif not self._wbuf and self._writer_on:
            with contextlib.suppress(Exception):
                loop.remove_writer(fd)
                self._writer_on = False

    # --- fan-out ---------------------------------------------------------------
    async def _drain(self) -> None:
        # Single writer → bytes reach every subscriber in order (a slow socket can't
        # reorder another's stream).
        while True:
            kind, payload = await self.outq.get()
            if kind == "data":
                await self._broadcast(payload)
            else:  # "snapshot" (pty only)
                await self._broadcast_snapshot(payload)

    def unsubscribe(self, ws) -> None:
        self.subscribers.discard(ws)

    async def _broadcast(self, data: bytes) -> None:
        dead = []
        for ws in list(self.subscribers):
            try:
                await asyncio.wait_for(ws.send_bytes(data), timeout=_SEND_TIMEOUT)
            except Exception:  # noqa: BLE001 — slow/half-open socket → drop it; backlog covers replay
                dead.append(ws)
        for ws in dead:
            self.subscribers.discard(ws)

    async def _broadcast_snapshot(self, payload: bytes) -> None:
        """Deliver a settled daemon snapshot to all subscribers, bracketed with JSON
        markers so the client buffers it and applies it atomically (reset + one write —
        flicker-free, and idempotent: the snapshot IS the full authoritative state)."""
        await self._broadcast_json({"type": "snapshot-start"})
        # \x1b[2J\x1b[H = clear screen + home cursor (clean canvas for the repaint).
        await self._broadcast(b"\x1b[2J\x1b[H" + payload)
        await self._broadcast_json({"type": "snapshot-end"})

    async def _broadcast_json(self, obj: dict) -> None:
        for ws in list(self.subscribers):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.send_json(obj), timeout=_SEND_TIMEOUT)


class TmuxTerminalSession(_SessionBase):
    """The classic fullscreen host: `claude` inside tmux, loom attached via one PTY.
    tmux owns the screen (xterm only sees its alternate buffer), so scroll is forwarded
    as SGR wheel events and repaints are `refresh-client` redraws."""

    backend = "tmux"

    def __init__(self, chat_id: str, cwd: str | None) -> None:
        super().__init__(chat_id, cwd)
        self.session = session_name(chat_id)
        self.master_fd: int | None = None
        self.client_tty: str | None = None  # our tmux client id, for clean refresh-client repaints
        self.proc: subprocess.Popen | None = None

    @property
    def attached(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _write_fd(self) -> int | None:
        return self.master_fd

    # --- tmux session ----------------------------------------------------------
    def _ensure_tmux(self) -> None:
        tm = _tmux()
        if not tm:
            raise RuntimeError("tmux not found — install tmux to use terminal mode")
        has = subprocess.run([tm, "has-session", "-t", self.session], capture_output=True)
        if has.returncode != 0:  # not alive yet → create it (else just re-apply options + re-attach)
            cwd = self.cwd or os.path.expanduser("~")
            agent = _agent_for(self.chat_id)
            env, _ = _loom_runtime(self.cwd)
            # Claude-only resilience knobs; grok ignores unknown vars but keep env clean.
            res = _RESILIENCE_ENV if agent == "claude" else {}
            full_env = agents.child_env(agent, self.chat_id, {**res, **env})
            scrub = "unset " + " ".join(_SCRUB) + " 2>/dev/null"
            # Grow scrollback BEFORE creating the pane — history-limit only applies to NEW
            # windows, so setting it after (as before) was a no-op and left it at tmux's
            # 2000-line default. 1,000,000 is effectively "infinite" for a chat; tmux stores
            # lines lazily, so memory scales with actual output, not this cap.
            subprocess.run([tm, "set-option", "-g", "history-limit", "1000000"], capture_output=True)
            # `exec <agent>` so the pane IS the CLI (no extra shell layer); `sh -c` (not a login
            # shell) avoids sourcing ~/.zshrc, whose guarded auto-`claude` would double-launch.
            argv = _agent_argv(self.chat_id, self.cwd, fullscreen=True)
            pane = f"{scrub}; exec {' '.join(shlex.quote(a) for a in argv)}"
            cmd = [tm, "new-session", "-d", "-s", self.session, "-x", str(self.cols), "-y", str(self.rows), "-c", cwd]
            for k, v in full_env.items():
                cmd += ["-e", f"{k}={v}"]
            cmd += ["sh", "-c", pane]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"tmux new-session failed: {r.stderr.strip() or r.stdout.strip()}")
        # Session options — re-applied every open (idempotent) so a session created before a
        # config change still picks them up on reconnect. `mouse on` is the key one: tmux owns
        # the screen (xterm only sees its alternate buffer), so without it the scroll wheel
        # hits xterm's empty scrollback instead of tmux's history. set-clipboard routes copies
        # to the browser clipboard via OSC 52; status off / aggressive-resize keep it clean.
        # `window-size latest` = the pane follows the most-recently-active client (the browser PTY
        # while you type), so a stale/smaller second client (e.g. a native `tmux attach`) can't pin
        # the width and desync it from xterm — a width mismatch is what garbles the input line.
        for opt in (["status", "off"], ["destroy-unattached", "off"], ["mouse", "on"],
                    ["set-clipboard", "on"], ["window-size", "latest"]):
            subprocess.run([tm, "set-option", "-t", self.session, *opt], capture_output=True)
        subprocess.run([tm, "setw", "-t", self.session, "aggressive-resize", "on"], capture_output=True)

    # --- lifecycle -----------------------------------------------------------
    async def open(self) -> None:
        if self.proc and self.proc.poll() is None:
            return  # already attached and alive
        loop = asyncio.get_running_loop()
        self._loop = loop
        await loop.run_in_executor(None, self._ensure_tmux)
        master, slave = pty.openpty()
        with contextlib.suppress(Exception):
            self.client_tty = os.ttyname(slave)  # how tmux identifies this client (for refresh-client)
        _set_winsize(master, self.rows, self.cols)
        # `attach -d` detaches any stale client (e.g. a dead PTY from before a loom restart)
        # so this PTY is the sole driver of the session's size.
        self.proc = subprocess.Popen(
            [_tmux(), "attach-session", "-d", "-t", self.session],
            stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True, close_fds=True,
            env={**os.environ, "TERM": "xterm-256color"},
        )
        os.close(slave)
        os.set_blocking(master, False)
        self.master_fd = master
        loop.add_reader(master, self._on_readable)
        self._pump = asyncio.create_task(self._drain())
        # Force claude to re-read the terminal width once it's up — see _resync_size.
        loop.call_later(2.5, self._resync_size)

    def _resync_size(self) -> None:
        """Nudge the PTY winsize by one column (→ two SIGWINCHes via tmux) so claude's Ink TUI
        recomputes line-wrap at the *current* width. A resize that lands before claude installs its
        SIGWINCH handler at startup is silently lost, leaving Ink laying out for a stale width — the
        cause of the input line wrapping at the wrong column. A plain repaint can't fix that; only a
        real size change makes Ink recompute. Cheap + idempotent; safe to call on every attach."""
        fd = self.master_fd
        if fd is None or self._closed:
            return
        _set_winsize(fd, self.rows, max(self.cols - 1, 1))  # shrink 1 col → SIGWINCH
        if self._loop:
            self._loop.call_later(0.15, self._restore_size)  # then restore → second SIGWINCH

    def _restore_size(self) -> None:
        if self.master_fd is not None and not self._closed:
            _set_winsize(self.master_fd, self.rows, self.cols)

    def _on_readable(self) -> None:
        try:
            data = os.read(self.master_fd, _READ_CHUNK)  # type: ignore[arg-type]
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:  # EOF — tmux attach exited (session ended / claude quit)
            self._detach_pty()
            asyncio.create_task(self._on_eof())
            return
        self.last_output = time.monotonic()  # bytes flowing → claude is working
        self.backlog += data
        if len(self.backlog) > _BACKLOG_MAX:
            del self.backlog[: len(self.backlog) - _BACKLOG_MAX]
        self.outq.put_nowait(("data", data))

    def _detach_pty(self) -> None:
        if self.master_fd is not None:
            with contextlib.suppress(Exception):
                loop = self._loop or asyncio.get_running_loop()
                loop.remove_reader(self.master_fd)
                if self._writer_on:
                    loop.remove_writer(self.master_fd)
            with contextlib.suppress(OSError):
                os.close(self.master_fd)
            self.master_fd = None
        self._writer_on = False
        self._wbuf.clear()
        if self._pump:
            self._pump.cancel()
            self._pump = None
        if self.proc and self.proc.poll() is None:
            with contextlib.suppress(Exception):
                self.proc.terminate()

    async def _on_eof(self) -> None:
        # The tmux session is gone (user ran /exit or it was killed). Tell attached tabs
        # and drop from the registry so the next open recreates a fresh session.
        await self._broadcast_json({"type": "exit"})
        with contextlib.suppress(Exception):
            _marker_path(self.chat_id).unlink(missing_ok=True)
        _registry.pop(self.key, None)

    async def close(self) -> None:
        """Hard stop: kill the tmux session + PTY (used on delete / backend switch)."""
        self._closed = True
        await self._broadcast_json({"type": "exit"})
        self._detach_pty()
        tm = _tmux()
        if tm:
            with contextlib.suppress(Exception):
                subprocess.run([tm, "kill-session", "-t", self.session], capture_output=True)
        with contextlib.suppress(Exception):
            _marker_path(self.chat_id).unlink(missing_ok=True)
        _registry.pop(self.key, None)

    def resize(self, cols: int, rows: int) -> None:
        # Ignore degenerate sizes: a collapsed/hidden browser pane can propose e.g. 11x6, and
        # applying it makes claude's Ink TUI reflow to a few columns — corruption that persists
        # even after the pane grows back. Keep the last good size instead. (The browser guards this
        # too, but native `tmux attach` clients and startup races come through here as well.)
        if cols < 20 or rows < 5:
            return
        self.cols, self.rows = cols, rows
        if self.master_fd is not None:
            # SIGWINCH to the tmux client → with aggressive-resize the window follows it.
            _set_winsize(self.master_fd, rows, cols)

    # --- subscribers ---------------------------------------------------------
    def _repaint(self) -> None:
        """Force tmux to FULLY redraw the current screen to our PTY (→ all subscribers). A full
        redraw overwrites every cell, so it clears display corruption from claude's torn
        re-renders (rapid scroll / resize) — what a browser refresh does, but without reconnecting.

        Waits for the TUI to go briefly quiet first: a refresh-client fired *mid* Ink re-render
        re-captures a torn frame, so we poll last_output until it's been idle ~40ms (2×20ms),
        capped at 300ms so a continuously-animating TUI still eventually repaints."""
        tm = _tmux()
        if not (self.client_tty and tm):
            return
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            if time.monotonic() - self.last_output >= 0.04:
                break
            time.sleep(0.02)
        with contextlib.suppress(Exception):
            subprocess.run([tm, "refresh-client", "-t", self.client_tty], capture_output=True)

    async def repaint(self) -> None:
        if self.client_tty and _tmux():
            await asyncio.get_running_loop().run_in_executor(None, self._repaint)

    async def subscribe(self, ws) -> None:
        # Paint the current screen for the newcomer via a tmux redraw (re-emits the exact current
        # frame), avoiding the garbling from replaying raw history bytes mid-stream. Fall back to
        # the byte backlog only if we have no client id yet.
        self.subscribers.add(ws)
        if self.client_tty and _tmux():
            await self.repaint()
        elif self.backlog:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.send_bytes(b"\x1b[H\x1b[2J" + bytes(self.backlog)), timeout=_SEND_TIMEOUT)


class _SnapshotStreamDecoder:
    """Pull CMD_SNAPSHOT frames out of the daemon's \\x1c-escaped byte stream.

    The daemon escapes live output (\\x1c -> \\x1c\\x1c) and delivers snapshots as
    \\x1c\\x02 <len:u32> <payload> (payload NOT escaped). This decoder walks the
    incoming bytes and yields ("data", bytes) for normal (unescaped) output and
    ("snapshot", bytes) for a complete snapshot frame. It buffers partial frames
    across recv() boundaries.

    Yields are emitted in order so a snapshot that interrupts live output is
    surfaced at the right point in the stream.
    """

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data: bytes):
        self._buf.extend(data)
        out = []
        i = 0
        n = len(self._buf)
        pending = bytearray()   # accumulates unescaped normal output

        def flush_pending():
            if pending:
                out.append(("data", bytes(pending)))
                pending.clear()

        while i < n:
            b = self._buf[i]
            if b != ESCAPE:
                # Fast span of normal bytes up to the next ESCAPE.
                nxt = self._buf.find(bytes([ESCAPE]), i)
                if nxt == -1:
                    pending.extend(self._buf[i:n])
                    i = n
                    break
                pending.extend(self._buf[i:nxt])
                i = nxt
                continue
            # b == ESCAPE
            if i + 1 >= n:
                break                      # need the next byte
            nb = self._buf[i + 1]
            if nb == ESCAPE:
                pending.append(ESCAPE)     # \x1c\x1c -> literal \x1c
                i += 2
                continue
            if nb == CMD_SNAPSHOT:
                if i + 6 > n:
                    break                  # need the 4-byte length
                (length,) = struct.unpack('>I', self._buf[i + 2:i + 6])
                if i + 6 + length > n:
                    break                  # need the full payload
                flush_pending()            # emit output before the snapshot
                out.append(("snapshot", bytes(self._buf[i + 6:i + 6 + length])))
                i += 6 + length
                continue
            # Unknown escape — treat the ESCAPE as a literal byte and move on.
            pending.append(ESCAPE)
            i += 1

        flush_pending()
        del self._buf[:i]
        return out


class PtyTerminalSession(_SessionBase):
    """The smooth-scroll host: `claude` (inline renderer) under a detached
    `loom.core.pty_server` daemon. The daemon owns the PTY on a Unix socket and outlives
    loom restarts — the same persistence tmux gave, minus the alternate screen, so
    xterm.js keeps a real scrollback and there's no reflow desync to garble."""

    backend = "pty"

    def __init__(self, chat_id: str, cwd: str | None) -> None:
        super().__init__(chat_id, cwd)
        self.socket_path = _socket_path(chat_id)
        self.sock: socket.socket | None = None
        self._decoder = _SnapshotStreamDecoder()
        self._reload_lock = asyncio.Lock()  # one restart at a time (a double-click must not kill the agent it just started)

    @property
    def attached(self) -> bool:
        return self.sock is not None

    def _write_fd(self) -> int | None:
        return None if self.sock is None else self.sock.fileno()

    def _frame_input(self, data: bytes) -> bytes:
        # A literal \x1c in user input must not be parsed as a daemon control escape.
        return data.replace(bytes([ESCAPE]), bytes([ESCAPE, ESCAPE]))

    # --- daemon spawn-or-reconnect (the pty analogue of _ensure_tmux) ----------
    def _ensure_daemon(self) -> None:
        """Spawn the detached pty_server if its socket isn't live, else reuse it.

        Blocking; called via run_in_executor. Spawns with start_new_session=True
        so the daemon (and the claude session) outlive loom restarts.
        """
        _SOCK_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        if is_session_alive(self.socket_path):
            return                          # running daemon — just reconnect
        # Stale socket file with no live daemon behind it — clear it.
        with contextlib.suppress(FileNotFoundError, OSError):
            os.unlink(self.socket_path)

        cwd = self.cwd or os.path.expanduser("~")
        agent = _agent_for(self.chat_id)
        env, _ = _loom_runtime(self.cwd)
        res = _RESILIENCE_ENV if agent == "claude" else {}
        child_env = agents.child_env(agent, self.chat_id, {**os.environ, **res, **env})
        for k in _SCRUB:
            child_env.pop(k, None)
        if agent == "claude":
            # Render INLINE on the main screen instead of the alternate screen. The alt screen has
            # no scrollback (by spec), which is why the wheel scrolled nothing under the pty host
            # for claude 2.x; inline, xterm.js keeps its native scrollback (scrollback:12000) so the
            # wheel + drag-select/copy just work, and loom's normal-buffer wheel path handles it.
            # Also dissolves the alt-screen + mouse-tracking interaction that let /clear be
            # mouse-selected into firing. Set AFTER _SCRUB so it can't be stripped. pty host only —
            # the tmux backend keeps the alt screen (tmux owns its own scrollback). Validated
            # 2026-07 (deep-research): claude honors this and emits no scrollback-purging clears.
            child_env["CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN"] = "1"

        full_cmd = [
            sys.executable, "-m", "loom.core.pty_server", self.socket_path,
            "--rows", str(self.rows), "--cols", str(self.cols),
            "--cwd", cwd, "--",
            *_agent_argv(self.chat_id, self.cwd, fullscreen=False, initial_prompt=self.initial_prompt),
        ]
        self.initial_prompt = None  # one launch only — a later relaunch resumes, never re-sends
        # Daemon logs (its stderr) go to a per-session file — with DEVNULL a failed
        # launch would be undiagnosable.
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        logf = open(LOGS_DIR / f"{session_name(self.chat_id)}-pty.log", "ab")
        try:
            subprocess.Popen(
                full_cmd, env=child_env,
                start_new_session=True,          # <-- survives loom restarts
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=logf,
            )
        finally:
            logf.close()
        # Wait (bounded) for the socket + PID sidecar to appear.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if is_session_alive(self.socket_path):
                return
            time.sleep(0.05)
        raise RuntimeError("pty_server daemon did not come up within 5s "
                           f"(see {LOGS_DIR / (session_name(self.chat_id) + '-pty.log')})")

    # --- lifecycle -----------------------------------------------------------
    async def open(self) -> None:
        if self.sock is not None:
            return                           # already connected
        loop = asyncio.get_running_loop()
        self._loop = loop
        await loop.run_in_executor(None, self._ensure_daemon)

        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        await loop.run_in_executor(None, s.connect, self.socket_path)
        s.setblocking(False)
        self.sock = s
        # Seed the daemon with our current size, then reader + pump.
        self._raw_send(encode_resize(self.rows, self.cols))
        loop.add_reader(s.fileno(), self._on_readable)
        self._pump = asyncio.create_task(self._drain())
        # Ask for an authoritative settled snapshot so a reconnect after a loom
        # restart repaints the current screen (not just the raw ring).
        self._raw_send(encode_snapshot_request())

    def _on_readable(self) -> None:
        try:
            data = os.read(self.sock.fileno(), _READ_CHUNK)  # type: ignore[union-attr]
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:                         # daemon gone / socket closed
            self._detach_socket()
            asyncio.create_task(self._on_eof())
            return
        self.last_output = time.monotonic()
        for kind, payload in self._decoder.feed(data):
            if kind == "data":
                self.backlog += payload
                if len(self.backlog) > _BACKLOG_MAX:
                    del self.backlog[: len(self.backlog) - _BACKLOG_MAX]
                self.outq.put_nowait(("data", payload))
            else:  # "snapshot" — bracketed to the browser by _broadcast_snapshot
                self.outq.put_nowait(("snapshot", payload))

    def _detach_socket(self) -> None:
        if self.sock is not None:
            with contextlib.suppress(Exception):
                loop = self._loop or asyncio.get_running_loop()
                loop.remove_reader(self.sock.fileno())
                if self._writer_on:
                    loop.remove_writer(self.sock.fileno())
            with contextlib.suppress(OSError):
                self.sock.close()
            self.sock = None
        self._writer_on = False
        self._wbuf.clear()
        if self._pump:
            self._pump.cancel()
            self._pump = None

    async def _on_eof(self) -> None:
        await self._broadcast_json({"type": "exit"})
        with contextlib.suppress(Exception):
            _marker_path(self.chat_id).unlink(missing_ok=True)
        _registry.pop(self.key, None)
        if not self._closed:  # an exit nobody asked for (close() and reload() detach first, so they never get here)
            for hook in list(exit_hooks):
                with contextlib.suppress(Exception):
                    asyncio.create_task(hook(self.chat_id, self.cwd))

    async def close(self) -> None:
        """Hard stop: kill the daemon (SIGTERM its pgroup) + detach. Used on delete /
        backend switch. A plain browser-tab close is just unsubscribe — the daemon (and
        claude) keep running."""
        self._closed = True
        await self._broadcast_json({"type": "exit"})  # open tabs show "exited — reopen to resume"
        self._detach_socket()
        await asyncio.get_running_loop().run_in_executor(None, kill_session, self.socket_path)
        with contextlib.suppress(Exception):
            _marker_path(self.chat_id).unlink(missing_ok=True)
        _registry.pop(self.key, None)

    def resize(self, cols: int, rows: int) -> None:
        """Send a resize frame to the daemon (which does TIOCSWINSZ + SIGWINCH).
        Same degenerate-size floor as the tmux host — a collapsed pane (e.g. 11x6)
        makes Ink reflow to a few columns; keep the last good size instead."""
        if cols < 20 or rows < 5:
            return
        self.cols, self.rows = cols, rows
        if self.sock is not None:
            self._raw_send(encode_resize(rows, cols))

    # --- reload: restart the agent in place ----------------------------------
    async def reload(self, cols: int, rows: int) -> None:
        """Restart the agent in this session — same conversation, THIS size — without dropping any subscriber.

        Why: an inline renderer hard-wraps what it prints at the width it had at that moment (xterm can't reflow
        that), so text printed while the pane was narrow stays narrow after it's widened, and a browser refresh just
        replays the same bytes. A relaunch (`claude --resume`) reprints the whole conversation at the current width.
        Subscribers get a `reloading` frame (the browser resets its screen), then the new agent's output."""
        async with self._reload_lock:
            await self._broadcast_json({"type": "reloading"})
            loop = asyncio.get_running_loop()
            self._detach_socket()  # before the kill: our reader must not mistake it for an exit (_on_eof)
            await loop.run_in_executor(None, kill_session, self.socket_path)
            with contextlib.suppress(Exception):
                _marker_path(self.chat_id).unlink(missing_ok=True)  # no longer "waiting on you"
            self.backlog.clear()
            self.outq = asyncio.Queue()  # whatever the old pump still held belongs to the old screen
            self._decoder = _SnapshotStreamDecoder()
            self._reset_input_state()
            if cols >= 20 and rows >= 5:  # same degenerate-size floor as resize()
                self.cols, self.rows = cols, rows
            self.last_output = time.monotonic()
            if _agent_for(self.chat_id) == "claude":
                await loop.run_in_executor(None, _prepare_claude_launch, self.chat_id, self.cwd)
            await self.open()  # spawns the daemon at self.cols x self.rows (resumes the conversation) and requests a snapshot

    # --- repaint (replaces tmux refresh-client) ------------------------------
    async def repaint(self) -> None:
        """Request an authoritative settled snapshot from the daemon. The daemon waits
        for the TUI to go quiescent, then sends the alt-screen-aware tail; _on_readable
        surfaces it as a ("snapshot", ...) item and _broadcast_snapshot brackets it to
        subscribers. This is what heals resize/reconnect artifacts without a refresh."""
        if self.sock is not None:
            self._raw_send(encode_snapshot_request())

    # --- subscribers ---------------------------------------------------------
    async def subscribe(self, ws) -> None:
        self.subscribers.add(ws)
        # Seed the newcomer with the byte backlog immediately so there's content on
        # screen, then request a fresh settled snapshot (arrives bracketed via the pump)
        # as the authoritative repaint.
        if self.backlog:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    ws.send_bytes(b"\x1b[H\x1b[2J" + bytes(self.backlog)),
                    timeout=_SEND_TIMEOUT,
                )
        await self.repaint()


# Called (chat_id, cwd) when a pty session's agent process went away on its own — not via close/reload. core/recovery.py listens (D45).
exit_hooks: list = []


# --- registry API -------------------------------------------------------------
def get(key: str) -> _SessionBase | None:
    return _registry.get(key)


def list_active(detached: bool = False) -> list[dict]:
    """Per live terminal session: seconds since last output (`idle_sec`) + whether claude has
    signaled it's waiting on you (`needs`, from the hook marker). The sidebar shows a 'working'
    pulse from `idle_sec` and a 'needs you' dot from `needs`. Only sessions currently
    attached (i.e. opened this loom run) — unless `detached`, which also lists agents whose
    pty daemon is alive but that loom hasn't re-attached since a restart (`attached: false`,
    `idle_sec: null` — loom isn't reading their output, so it can't tell working from idle).
    `turn` / `turn_since` are the agent's own lifecycle (core/events.py: running | waiting | idle |
    ended), from its hooks — exact where `idle_sec` is only an inference, and it survives restarts.
    Blocking (socket-dir scan) when `detached` — call off the event loop."""
    now = time.monotonic()
    try:
        turns = events_mod.turn_states()
    except Exception:  # noqa: BLE001 — a status hint must never break the list
        turns = {}
    out: list[dict] = []
    for ts in list(_registry.values()):
        if not ts.attached:
            continue  # not attached / claude exited
        out.append({
            "chat_id": ts.chat_id,
            "idle_sec": round(now - ts.last_output, 1),
            "needs": _marker_path(ts.chat_id).exists(),
            "attached": True,
            "waiting_on": waiting_on(ts),
            "turn": (turns.get(ts.chat_id) or {}).get("turn"),
            "turn_since": (turns.get(ts.chat_id) or {}).get("since"),
            "draft": ts.draft.active,  # unsent text sitting in the input box
            "draft_since": ts.draft.since or None,
            "draft_preview": ts.draft.preview() if ts.draft.active else "",
        })
    if detached:
        seen = {d["chat_id"] for d in out}
        for cid in _alive_daemon_ids():
            if cid not in seen:
                out.append({
                    "chat_id": cid, "idle_sec": None, "needs": _marker_path(cid).exists(),
                    "attached": False, "waiting_on": None,
                    "turn": (turns.get(cid) or {}).get("turn"), "turn_since": (turns.get(cid) or {}).get("since"),
                })
    return out


def _alive_daemon_ids() -> list[str]:
    """Chat ids whose pty daemon is running (whether or not loom is attached to it). A socket
    is named from the chat id (`session_name`), which is the id itself for every uuid chat id."""
    out: list[str] = []
    with contextlib.suppress(OSError):
        for p in _SOCK_DIR.glob("loomx-*.sock"):
            if is_session_alive(str(p)):
                out.append(p.name[len("loomx-"):-len(".sock")])
    return out


def process_alive(chat_id: str) -> bool:
    """Is this chat's agent process running at all (attached or not, pty or legacy tmux)?
    Blocking — call via run_in_executor on the loop."""
    ts = _registry.get(chat_id)
    if ts is not None and ts.attached:
        return True
    if is_session_alive(_socket_path(chat_id)):
        return True
    tm = _tmux()
    return bool(tm) and subprocess.run(
        [tm, "has-session", "-t", session_name(chat_id)], capture_output=True,
    ).returncode == 0


def active_sessions() -> list[_SessionBase]:
    """Live terminal sessions (transport attached) — used by the dev-stack supervisor (monitor.py)."""
    return [ts for ts in list(_registry.values()) if ts.attached]


def terminal_backend(chat_id: str) -> str:
    """Host for a chat: always pty, except when a live legacy tmux session already holds
    this chat — spawning a pty daemon too would run TWO claudes on one session id, so loom
    keeps driving that one until it exits. Any `terminal_backend` still persisted in the
    overlay (from the old renderer picker) is ignored. Blocking (subprocess) — call via
    run_in_executor on the loop."""
    tm = _tmux()
    if tm and subprocess.run([tm, "has-session", "-t", session_name(chat_id)],
                             capture_output=True).returncode == 0:
        return "tmux"
    return DEFAULT_BACKEND


# Live post-launch codex binders (one per chat at most — see _codex_bind_watch).
_codex_watchers: dict[str, asyncio.Task] = {}


async def _codex_bind_watch(chat_id: str, cwd: str | None, launched_at: float) -> None:
    """Bind a freshly-launched codex session's native id to its loom chat.

    Codex picks its own session uuid, so after a fresh launch loom polls until the id
    is discoverable — the notify-hook file (exact, ≈ end of first turn) or the rollout
    cwd-scan (≈ first prompt) — then persists it as the overlay's `agent_session_id`
    (done inside _codex_session_id). That's what lets the indexed transcript row merge
    into this chat in the sidebar and makes resume reattach the same thread. Gives up
    after 15 min or once the live session is gone (an untyped session may never write
    a rollout — the next open just launches fresh again, nothing to resume)."""
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + 900.0
    try:
        while time.monotonic() < deadline:
            resolve = functools.partial(_codex_session_id, chat_id, cwd, fresh_after=launched_at)
            if await loop.run_in_executor(None, resolve):
                return
            ts = _registry.get(chat_id)
            if ts is None or not ts.attached:
                return  # session ended — stop polling
            await asyncio.sleep(5.0)
    finally:
        _codex_watchers.pop(chat_id, None)


async def _after_close(chat_id: str) -> None:
    """Wait out a close_chat() of this chat that's still stopping its agent (see `_closing`)."""
    pending = _closing.get(chat_id)
    if pending is not None:
        await asyncio.wait({pending})


async def open_terminal(
    chat_id: str, cwd: str | None, cols: int = 120, rows: int = 32, *, initial_prompt: str | None = None,
) -> _SessionBase:
    """Attach to (or launch) a chat's agent. `initial_prompt` only takes effect when this call
    actually starts a brand-new session — it becomes the CLI's startup prompt."""
    await _after_close(chat_id)
    loop = asyncio.get_running_loop()
    backend = await loop.run_in_executor(None, terminal_backend, chat_id)
    agent = await loop.run_in_executor(None, _agent_for, chat_id)
    ts = _registry.get(chat_id)
    if ts is not None and ts.backend != backend:
        # The host changed under a registered session (a legacy tmux session exited, so this
        # chat now gets pty) — retire the old host before opening the new one.
        await ts.close()
        ts = None
    if ts is None:
        cls: type[_SessionBase] = PtyTerminalSession if backend == "pty" else TmuxTerminalSession
        ts = cls(chat_id, cwd)
        ts.cols, ts.rows = cols or 120, rows or 32
        _registry[chat_id] = ts
        # Stamp `opened_at` — a wall-clock mark that "loom actually attached a terminal to this
        # chat" (distinct from mode:terminal, which create_task also sets). It's what lets
        # list_chats keep a just-opened, not-yet-typed chat in the sidebar before claude writes any
        # transcript (see _pending_chat_rows).
        await loop.run_in_executor(
            None, sessions_mod.set_overlay, chat_id, {"opened_at": time.time()},
        )
    ts.clear_needs_on_typing = agent == "codex"  # codex has no prompt-submit hook (see write())
    if initial_prompt and not ts.attached:
        ts.initial_prompt = initial_prompt
    if agent == "claude" and not ts.attached:
        try:
            await loop.run_in_executor(None, _prepare_claude_launch, chat_id, cwd)
        except Exception:
            _registry.pop(chat_id, None)  # don't leave a half-registered session behind
            raise
    await ts.open()
    if agent == "codex":
        live = _codex_watchers.get(chat_id)
        if live is None or live.done():
            _codex_watchers[chat_id] = asyncio.create_task(_codex_bind_watch(chat_id, cwd, time.time()))
    return ts


def reload_blockers(chat_id: str) -> dict:
    """What restarting this chat's agent would cost right now: {"working": mid-turn, "draft": unsent text in the input box}."""
    ts = _registry.get(chat_id)
    try:
        turn = (events_mod.turn_states().get(chat_id) or {}).get("turn")
    except Exception:  # noqa: BLE001 — a status hint must never block a restart
        turn = None
    # Claude reports its turns through hooks, so no event = not mid-turn. The other agents have none: their TUIs
    # animate while working, so very recent output is the best signal there is.
    recent = ts is not None and time.monotonic() - ts.last_output < 3.0
    working = turn == "running" or (turn is None and _agent_for(chat_id) != "claude" and recent)
    return {"working": bool(working and ts is not None and ts.attached), "draft": bool(ts is not None and ts.draft.active)}


async def reload_terminal(
    chat_id: str, cwd: str | None, cols: int, rows: int, *, force: bool = False,
) -> tuple[_SessionBase | None, dict | None]:
    """Restart a chat's agent in place at the browser's current size (see PtyTerminalSession.reload) → (session,
    blockers). `blockers` is set (and nothing was touched) when the agent is mid-turn or the composer holds an unsent
    draft and `force` wasn't given, or {"unsupported": True} for a legacy tmux host (nothing to restart there).
    If the agent has already exited, starting it again IS the reload."""
    loop = asyncio.get_running_loop()
    ts = _registry.get(chat_id)
    if ts is not None and not isinstance(ts, PtyTerminalSession):
        return ts, {"unsupported": True}
    if ts is None or not ts.attached:
        return await open_terminal(chat_id, cwd, cols, rows), None
    if not force:
        blockers = await loop.run_in_executor(None, reload_blockers, chat_id)
        if blockers["working"] or blockers["draft"]:
            return ts, blockers
    await ts.reload(cols, rows)
    return ts, None


# --- headless control (the agent-facing `loom chats` harness — docs/DECISIONS.md D20) --------
class ComposerBusy(RuntimeError):
    """The chat's input box holds text someone typed but hasn't sent — typing a message into it
    would splice into their draft."""


async def start_chat(chat_id: str, cwd: str | None, *, initial_prompt: str | None = None) -> tuple[_SessionBase, bool]:
    """Make sure a chat's agent is running, with no browser attached. Returns (session,
    launched) — `launched` = this call started a new agent process (vs. attaching to a running
    one). A brand-new session gets `initial_prompt` as its startup prompt; a resumed one does
    not (use send_text)."""
    await _after_close(chat_id)
    ts = _registry.get(chat_id)
    if ts is not None and ts.attached:
        return ts, False
    loop = asyncio.get_running_loop()
    was_alive = await loop.run_in_executor(None, process_alive, chat_id)
    ts = await open_terminal(chat_id, cwd, initial_prompt=None if was_alive else initial_prompt)
    return ts, not was_alive


async def _wait_quiet(ts: _SessionBase, *, quiet: float = 2.0, timeout: float = 45.0) -> None:
    """Wait for a just-launched TUI to finish booting: output silent for `quiet` seconds (an
    idle input box doesn't animate), bounded by `timeout`."""
    start = time.monotonic()
    await asyncio.sleep(0.5)
    while time.monotonic() - start < timeout:
        if time.monotonic() - ts.last_output >= quiet:
            return
        await asyncio.sleep(0.25)


# A startup prompt that blocks the agent before it does anything — the startup message waits
# behind it. Claude's folder-trust check is the one that matters: it appears for a repo Claude
# has never been told to trust (a worktree inherits its main repo's trust), defaults to "No,
# exit", and is a security decision — loom reports it, it never answers it for you.
_ANSI_RE = re.compile(rb"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[78=>]")
_BLOCKERS = ((b"yes,itrustthisfolder", "folder-trust prompt"),)


def waiting_on(ts: _SessionBase) -> str | None:
    """Name of a startup prompt the agent is sitting at (judged from the tail of its output), or
    None. Once answered, the TUI redraws well past it, so it drops out of the tail."""
    tail = _ANSI_RE.sub(b"", bytes(ts.backlog[-8192:]))
    flat = re.sub(rb"\s+", b"", tail).lower()
    return next((name for needle, name in _BLOCKERS if needle in flat), None)


# Errors a freshly launched agent can print that leave it unable to work (judged like _BLOCKERS).
# claude starts fine on a model it doesn't know and fails on its first request with "There's an
# issue with the selected model (X). It may not exist or you may not have access to it."
_LAUNCH_ERRORS = ((b"anissuewiththeselectedmodel", "the agent rejected its model (unknown, or no access)"),)


def launch_error(ts: _SessionBase) -> str | None:
    """A fatal-looking error in the tail of a just-launched agent's output, or None."""
    flat = re.sub(rb"\s+", b"", _ANSI_RE.sub(b"", bytes(ts.backlog[-8192:]))).lower()
    return next((msg for needle, msg in _LAUNCH_ERRORS if needle in flat), None)


async def settle_after_launch(ts: _SessionBase, *, timeout: float = 8.0) -> str | None:
    """After a headless launch, give the TUI a moment to draw: return as soon as it shows a
    blocking startup prompt (its name), or once it has drawn and gone quiet (None)."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        await asyncio.sleep(0.5)
        blocked = waiting_on(ts)
        if blocked:
            return blocked
        if ts.backlog and time.monotonic() - ts.last_output >= 1.5:
            return None
    return waiting_on(ts)


_RECENT_TYPING_S = 120.0
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")  # control chars except \t and \n


async def send_text(chat_id: str, cwd: str | None, text: str, *, submit: bool = True, force: bool = False) -> dict:
    """Type a message into a chat's agent, as if you'd pasted it into its input box and hit
    Enter. Starts/resumes the agent first if it isn't running (and waits for it to boot). Goes
    through the normal input funnel, so the /clear guard (D16) still applies. Mid-turn, the
    agent queues it like any message typed while it works.

    Raises ComposerBusy if the box holds an unsent draft (unless `force`)."""
    ts, launched = await start_chat(chat_id, cwd)
    if launched:
        await _wait_quiet(ts)
    blocked = waiting_on(ts)
    if blocked:
        # Typed text + Enter would land on the prompt (Enter on claude's trust prompt = "No, exit").
        raise ComposerBusy(f"the agent is waiting on its {blocked} — open the chat and answer it first")
    buf = ts._line_buf
    if not force and buf is not None and bytes(buf).strip():
        raise ComposerBusy("the chat's input box has unsent text — someone is typing there (--force to send anyway)")
    if not force and buf is None and time.monotonic() - ts.last_input < _RECENT_TYPING_S:
        # Unknown composer state (cursor keys / history recall since the last submit) right after
        # someone was at the keyboard: assume a draft rather than risk splicing into it.
        raise ComposerBusy("someone was just typing in this chat and its input box may hold a draft (--force to send anyway)")
    body = _CTRL_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).strip("\n")
    tail = bytes(ts.backlog[-65536:])
    # Bracketed paste keeps a multi-line message as ONE message (a bare newline would submit
    # each line). All three CLIs enable it; if this one has visibly turned it off, flatten.
    paste = tail.rfind(b"\x1b[?2004l") <= tail.rfind(b"\x1b[?2004h")
    if paste:
        ts.write(ts._PASTE_ON + body.encode() + ts._PASTE_OFF)
    else:
        ts.write(" ".join(body.split("\n")).encode())
    if submit:
        await asyncio.sleep(0.3)  # let the TUI settle the paste before Enter, or it can land as a newline
        ts.write(b"\r")
    return {"launched": launched, "submitted": submit}


async def close_chat(chat_id: str) -> bool:
    """Stop a chat's agent process (the transcript stays; reopening the chat resumes it).
    Returns whether anything was running. A close already under way is joined, not repeated."""
    task = _closing.get(chat_id)
    if task is None:
        task = _closing[chat_id] = asyncio.ensure_future(_close_chat(chat_id))
        task.add_done_callback(lambda t: _closing.pop(chat_id, None) if _closing.get(chat_id) is t else None)
    return await asyncio.shield(task)


async def _close_chat(chat_id: str) -> bool:
    ts = _registry.get(chat_id)
    if ts is not None:
        await ts.close()
        return True
    loop = asyncio.get_running_loop()
    sock = _socket_path(chat_id)
    if await loop.run_in_executor(None, is_session_alive, sock):
        await loop.run_in_executor(None, kill_session, sock)
        with contextlib.suppress(Exception):
            _marker_path(chat_id).unlink(missing_ok=True)
        return True
    tm = _tmux()
    if tm:
        r = await loop.run_in_executor(
            None, lambda: subprocess.run([tm, "kill-session", "-t", session_name(chat_id)], capture_output=True),
        )
        return r.returncode == 0
    return False
