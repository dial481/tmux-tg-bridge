"""Safe, injection-resistant tmux subprocess wrappers."""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# Strict tmux target syntax: `session` or `session:window` or `session:window.pane`.
# Uses \Z (not $) and rejects leading '-', whitespace, quotes, slashes, and shell metacharacters.
TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(?::\d{1,4}(?:\.\d{1,4})?)?\Z")
# Strip CSI, OSC (BEL or ST terminated), and charset selection escape sequences.
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]")
# Bracketed paste markers (7-bit CSI and 8-bit C1 CSI) — stripped before C0/C1 control filtering too.
BRACKETED_PASTE_RE = re.compile(r"(?:\x1b\[|\x9b)20[01]~")
# Strip C0 control chars (except \t and \n), DEL (\x7f), and C1 control chars (\x80-\x9f).
DISALLOWED_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

INTERACTIVE_SHELLS: frozenset[str] = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "fish",
        "dash",
        "ash",
        "ksh",
        "mksh",
        "csh",
        "tcsh",
        "nu",
        "xonsh",
        "pwsh",
        "login",
    }
)

_NOT_FOUND_MARKERS = (
    "can't find session",
    "can't find window",
    "can't find pane",
    "no server running",
)

_INSPECT_FORMAT = (
    "#{pane_active}|"
    "#{session_name}:#{window_index}.#{pane_index}|"
    "#{pane_in_mode}|"
    "#{history_size}|"
    "#{history_limit}|"
    "#{pane_tty}|"
    "#{pane_current_command}|"
    "#{pane_current_path}"
)


class TmuxError(RuntimeError):
    """Structured, human-readable tmux failure (never exposes raw subprocess command lists)."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "error",
        target: str | None = None,
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.target = target
        self.stderr = stderr


@dataclass(frozen=True)
class PaneInfo:
    """Resolved metadata for a single tmux pane."""

    canonical_target: str
    command: str
    cwd: str
    in_mode: bool
    history_size: int | None = None
    history_limit: int | None = None
    tty: str = ""


def is_shell_command(command: str) -> bool:
    """Return True when `command` names an interactive shell (handles paths and login `-bash` prefix)."""
    if not isinstance(command, str):
        return False
    cleaned = command.strip()
    if not cleaned:
        return False
    base = cleaned.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lstrip("-").lower()
    return base in INTERACTIVE_SHELLS


def _foreground_tty_has_non_shell(tty: str) -> bool:
    """
    Return True ONLY when the pane's TTY foreground process group (`pgid == tpgid`) is led by a
    non-interactive shell (e.g. `sh -c ...`, `bash -c ...`, or a `#!/bin/sh` wrapper script) AND
    contains another non-shell process (`pid != leader_pid`, e.g. an actively running agent).

    Requires Linux `/proc/{leader_pid}/cmdline` and fails closed (`False`) on interactive shells
    (even with `.bashrc` background helpers like `sleep &`, `tee`, or `coproc`), on fallback shells
    after an agent exits, on macOS (no `/proc`), or on any `ps`/parse/OSError.
    """
    if not isinstance(tty, str):
        return False
    cleaned_tty = tty.strip()
    if not cleaned_tty:
        return False
    tty_arg = cleaned_tty[5:] if cleaned_tty.startswith("/dev/") else cleaned_tty
    if not tty_arg or tty_arg.startswith("-"):
        return False
    try:
        res = subprocess.run(
            ["ps", "-o", "pid=,pgid=,tpgid=,comm=", "-t", tty_arg],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
    except Exception:
        return False

    stdout = res.stdout if isinstance(res.stdout, str) else ""
    fg_rows: list[tuple[int, int, str]] = []
    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 3)
        if len(parts) != 4:
            return False
        try:
            pid = int(parts[0])
            pgid = int(parts[1])
            tpgid = int(parts[2])
        except ValueError:
            return False
        comm = parts[3].strip()
        if pid > 0 and pgid > 0 and pgid == tpgid:
            fg_rows.append((pid, pgid, comm))

    # 1. Exactly one process-group leader (`pid == pgid == tpgid`) in the foreground group.
    leaders = [pid for pid, pgid, _comm in fg_rows if pid == pgid]
    if len(leaders) != 1:
        return False
    leader_pid = leaders[0]

    # 2. Read `/proc/{leader_pid}/cmdline` and verify the leader is a shell invoked with >= 2 args.
    try:
        raw_cmdline = Path(f"/proc/{leader_pid}/cmdline").read_bytes()
    except OSError:
        return False
    if not raw_cmdline:
        return False
    raw_args = raw_cmdline.split(b"\x00")
    if raw_args and raw_args[-1] == b"":
        raw_args = raw_args[:-1]
    argv = [part.decode("utf-8", errors="replace") for part in raw_args]
    if len(argv) < 2 or not is_shell_command(argv[0]):
        return False

    # 3. Leader must be non-interactive (script path or `-c` flag without `-i`).
    a = argv[1]
    if not a:
        return False
    if a.startswith("-") and not re.fullmatch(r"-[a-hj-z]*c[a-hj-z]*", a):
        return False

    # 4. Another process in that foreground group (`pid != leader_pid`) must be a non-shell.
    return any(pid != leader_pid and comm and not is_shell_command(comm) for pid, _pgid, comm in fg_rows)


def validate_target(raw: str) -> str:
    """Validate and trim a tmux target string (`session`, `session:window`, or `session:window.pane`)."""
    cleaned = raw.strip()
    if not cleaned or ".." in cleaned or not TARGET_RE.match(cleaned):
        raise ValueError(f"Invalid tmux target {raw!r} (expected session or session:window.pane)")
    return cleaned


def exact_tmux_target(norm: str) -> str:
    """Build an internal exact-match tmux `-t` selector (`=sess:` or `=sess:w[.p]`)."""
    return f"={norm}" if ":" in norm else f"={norm}:"


def _decode_stderr(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return raw.strip()


def _tmux_error_from_called_process(
    exc: subprocess.CalledProcessError,
    *,
    target: str | None = None,
) -> TmuxError:
    stderr_text = _decode_stderr(exc.stderr)
    low = stderr_text.lower()
    if any(marker in low for marker in _NOT_FOUND_MARKERS):
        if target:
            msg = f"Session/pane {target!r} not found — try /ls"
        elif "no server running" in low:
            msg = "No tmux server running"
        else:
            msg = stderr_text or "Session/pane not found — try /ls"
        return TmuxError(msg, kind="not_found", target=target, stderr=stderr_text)
    msg = stderr_text or f"tmux command failed (exit {exc.returncode})"
    return TmuxError(msg, kind="error", target=target, stderr=stderr_text)


def _run_tmux(
    args: list[str],
    *,
    target: str | None = None,
    timeout: float = 10,
    tmux_cmd: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = list(tmux_cmd) if tmux_cmd is not None else ["tmux"]
    cmd.extend(args)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
    except subprocess.CalledProcessError as exc:
        raise _tmux_error_from_called_process(exc, target=target) from None
    except subprocess.TimeoutExpired as exc:
        stderr_text = _decode_stderr(exc.stderr)
        suffix = f" for {target!r}" if target else ""
        raise TmuxError(
            f"tmux command timed out{suffix}",
            kind="timeout",
            target=target,
            stderr=stderr_text,
        ) from None
    except FileNotFoundError:
        raise TmuxError(
            "tmux binary not found on PATH",
            kind="unavailable",
            target=target,
        ) from None
    except OSError as exc:
        raise TmuxError(
            f"tmux execution failed: {exc.strerror or exc}",
            kind="unavailable",
            target=target,
        ) from None


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def sanitize_paste_text(text: str) -> str:
    """
    Sanitize text before pasting into a tmux pane:
    - Normalize CRLF / CR line endings to LF.
    - Strip bracketed-paste breakout markers (`\\x1b[200~`, `\\x1b[201~`, `\\x9b200~`, `\\x9b201~`).
    - Strip all C0/C1 control characters and DEL (preserving only `\\t` and `\\n`).
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    no_bp = BRACKETED_PASTE_RE.sub("", normalized)
    return DISALLOWED_CONTROL_RE.sub("", no_bp)


def inspect_pane(target: str, *, tmux_cmd: list[str] | None = None) -> PaneInfo:
    """
    Resolve and verify a tmux target using exact matching (`list-panes -t =...`).

    Raises `TmuxError(..., kind="not_found")` when the session, window, or pane does not exist.
    """
    norm = validate_target(target)
    exact = exact_tmux_target(norm)
    res = _run_tmux(
        ["list-panes", "-t", exact, "-F", _INSPECT_FORMAT],
        target=norm,
        timeout=5,
        tmux_cmd=tmux_cmd,
    )

    rows: list[tuple[bool, PaneInfo]] = []
    stdout = res.stdout if res is not None and isinstance(res.stdout, str) else ""
    for raw_line in stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        parts = line.split("|", 7)
        if len(parts) < 8:
            continue
        active_str, canonical, in_mode_str, raw_hsize, raw_hlimit, tty, command, cwd = parts
        canonical = canonical.strip()
        if not canonical:
            continue
        history_size: int | None = None
        history_limit: int | None = None
        raw_hsize = raw_hsize.strip()
        raw_hlimit = raw_hlimit.strip()
        if raw_hsize.isascii() and raw_hsize.isdigit():
            history_size = int(raw_hsize)
        if raw_hlimit.isascii() and raw_hlimit.isdigit():
            history_limit = int(raw_hlimit)
        info = PaneInfo(
            canonical_target=canonical,
            command=command.strip(),
            cwd=cwd,
            in_mode=in_mode_str.strip() not in ("", "0"),
            history_size=history_size,
            history_limit=history_limit,
            tty=tty.strip(),
        )
        rows.append((active_str.strip() == "1", info))

    if not rows:
        raise TmuxError(f"Session/pane {norm!r} not found — try /ls", kind="not_found", target=norm)

    has_explicit_pane = ":" in norm and "." in norm.split(":", 1)[1]
    if has_explicit_pane:
        for _active, info in rows:
            if info.canonical_target == norm:
                return info
        raise TmuxError(f"Session/pane {norm!r} not found — try /ls", kind="not_found", target=norm)

    for is_active, info in rows:
        if is_active:
            return info
    return rows[0][1]


def get_pane_info(target: str) -> tuple[str, str] | None:
    """Return `(pane_current_command, pane_current_path)` for a tmux target, or None on tmux error."""
    validate_target(target)
    try:
        info = inspect_pane(target)
    except TmuxError:
        return None
    return info.command, info.cwd


def send_text(
    target: str,
    text: str,
    *,
    enter_delay_s: float = 0.15,
    temp_dir: Path | None = None,
    allow_shell: bool = False,
) -> None:
    """Send sanitized multiline text safely to a tmux pane via a 0600 temp file + bracketed paste."""
    norm = validate_target(target)
    sanitized = sanitize_paste_text(text)
    if not sanitized.strip():
        return

    info = inspect_pane(norm)
    if not allow_shell and is_shell_command(info.command) and not _foreground_tty_has_non_shell(info.tty):
        raise TmuxError(
            f"Refusing to send to {norm} (running shell {info.command!r}); "
            "start with --allow-shell to allow raw shells",
            kind="shell_refused",
            target=norm,
        )

    exact = exact_tmux_target(info.canonical_target)
    if info.in_mode:
        _run_tmux(["send-keys", "-t", exact, "-X", "cancel"], target=norm, timeout=10)

    paste_dir: str | None = None
    if temp_dir is not None:
        temp_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(temp_dir, 0o700)
        except OSError:
            pass
        paste_dir = str(temp_dir)

    buf_name = f"tgbridge-{os.getpid()}-{secrets.token_hex(4)}"
    fd, tmp_path = tempfile.mkstemp(prefix="tgbridge-", suffix=".txt", dir=paste_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(sanitized)
        _run_tmux(["load-buffer", "-b", buf_name, "--", tmp_path], target=norm, timeout=10)
        _run_tmux(["paste-buffer", "-d", "-p", "-b", buf_name, "-t", exact], target=norm, timeout=10)
        if enter_delay_s > 0:
            time.sleep(enter_delay_s)
        _run_tmux(["send-keys", "-t", exact, "C-m"], target=norm, timeout=10)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        try:
            subprocess.run(
                ["tmux", "delete-buffer", "-b", buf_name],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            pass


def list_panes() -> str:
    """List all tmux panes across active sessions."""
    res = _run_tmux(
        ["list-panes", "-a", "-F", "#{session_name}:#{window_index}.#{pane_index} (#{pane_current_command})"],
        timeout=10,
    )
    return res.stdout.strip() or "(no tmux panes)"


def capture_pane(target: str, *, lines: int = 35, max_lines: int = 120) -> str:
    """Capture the trailing `lines` (clamped 5..max_lines) from a tmux pane with ANSI stripped."""
    norm = validate_target(target)
    upper = max(5, int(max_lines))
    clamped = max(5, min(int(lines), upper))
    info = inspect_pane(norm)
    exact = exact_tmux_target(info.canonical_target)
    res = _run_tmux(
        ["capture-pane", "-t", exact, "-p", "-S", f"-{clamped * 2}"],
        target=norm,
        timeout=10,
    )
    raw_lines = [strip_ansi(line).rstrip() for line in res.stdout.splitlines()]
    while raw_lines and not raw_lines[-1]:
        raw_lines.pop()
    return "\n".join(raw_lines[-clamped:]) or "(empty pane)"


def _capture_pane_lines_with_history(target: str, *, max_lines: int = 800) -> tuple[list[str], bool, int | None]:
    """
    Capture up to `max_lines` cleaned scrollback + visible lines from a tmux pane along with
    `(history_truncated, history_size)`.

    `history_truncated` is True when the pane held more non-trailing-blank lines than `max_lines`
    or when tmux reports `history_size >= history_limit` (with `history_limit > 0`).
    """
    norm = validate_target(target)
    limit = max(1, int(max_lines))
    info = inspect_pane(norm)
    exact = exact_tmux_target(info.canonical_target)
    res = _run_tmux(
        ["capture-pane", "-J", "-t", exact, "-p", "-S", f"-{limit + 64}"],
        target=norm,
        timeout=10,
    )
    raw_lines = [strip_ansi(line).rstrip() for line in res.stdout.splitlines()]
    while raw_lines and not raw_lines[-1]:
        raw_lines.pop()
    history_full = (
        info.history_size is not None
        and info.history_limit is not None
        and info.history_limit > 0
        and info.history_size >= info.history_limit
    )
    if len(raw_lines) > limit:
        return raw_lines[-limit:], True, info.history_size
    return raw_lines, history_full, info.history_size


def capture_pane_lines(target: str, *, max_lines: int = 800) -> tuple[list[str], bool]:
    """
    Capture up to `max_lines` cleaned scrollback + visible lines from a tmux pane.

    Returns `(cleaned_lines, history_truncated)` where `history_truncated` is True when the pane
    held more non-trailing-blank lines than `max_lines` or reached `history_size >= history_limit`.
    """
    lines, truncated, _history_size = _capture_pane_lines_with_history(target, max_lines=max_lines)
    return lines, truncated
