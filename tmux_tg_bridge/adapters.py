"""Pluggable outbound reply adapters for Antigravity (agy), Pi, and generic tmux panes."""

from __future__ import annotations

import difflib
import errno
import hashlib
import json
import os
import re
import stat
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal

from .state import BridgeState
from .tmux_io import (
    TmuxError,
    _capture_pane_lines_with_history,
    capture_pane_lines,
    get_pane_info,
    inspect_pane,
    sanitize_paste_text,
)

_DEFAULT_CAPTURE_PANE_LINES = capture_pane_lines

CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}\Z")
MAX_TRACKED_OFFSETS = 64
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_ECHO_PREFIX_RE = re.compile(r"^(?:[>$❯›»│┃|%#↳↪]+|>>>|\.\.\.)\s*")
_SHELL_PROMPT_PREFIX_RE = re.compile(r"^[^\s]{1,64}\s*[>$❯›%#]\s+")
_BARE_PROMPT_GLYPHS = frozenset({">", "$", "❯", "›", "%", "│", ">>>", "..."})
_STATUS_CHROME_RE = re.compile(r"[:|%$\[\]•·─━│┃/()]|\d")
_STATUS_SKELETON_STRIP_RE = re.compile(r"[0-9\s⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏◐◓◑◒|/\\\-*·•◦]+")


@dataclass
class PollBatch:
    """Replies read from an adapter paired with a commit callback invoked only after delivery succeeds."""

    replies: list[str]
    commit: Callable[[], None]
    auto_send_eligible: list[bool] = field(default_factory=list)


def _safe_stat_regular(path: Path) -> os.stat_result | None:
    """Stat a regular non-symlink file, returning None if missing, symlinked, or unreadable."""
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st


def _parse_iso_timestamp(ts: object) -> float | None:
    """Parse an ISO-8601 timestamp string (Python 3.10 compatible, handling trailing `Z`) to Unix seconds."""
    if not isinstance(ts, str):
        return None
    cleaned = ts.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _line_sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _open_regular_file_rb(path: Path) -> tuple[BinaryIO, os.stat_result]:
    """Open a regular non-symlink file in binary mode and return `(fh, fstat_result)`."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", str(path))
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    return fh, st


def _split_complete_lines_with_offsets(data: bytes) -> tuple[list[tuple[bytes, int]], bool]:
    """
    Split `data` into complete LF-terminated `(line_bytes, end_byte_offset)` tuples.
    Returns `(complete_lines, has_trailing_incomplete_bytes)`.
    """
    if not data:
        return [], False
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], True
    has_trailing = (last_nl + 1) < len(data)
    complete = data[: last_nl + 1]
    out: list[tuple[bytes, int]] = []
    pos = 0
    for raw in complete.split(b"\n")[:-1]:
        pos += len(raw) + 1
        out.append((raw, pos))
    return out, has_trailing


def _read_appended_complete_lines(path: Path, offset: int) -> tuple[list[bytes], int]:
    """
    Open `path` in binary mode (refusing symlinks), seek to `offset`, and read only complete
    `b'\\n'`-terminated lines. Incomplete trailing bytes (mid-flush writes) are left unread
    so the next poll picks them up cleanly with zero data loss and O(delta) cost.
    """
    fh, st = _open_regular_file_rb(path)
    with fh:
        if st.st_size < offset:
            offset = 0
        if st.st_size == offset:
            return [], offset
        fh.seek(offset)
        data = fh.read()

    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        # Writer has not finished terminating the line with \n yet; wait for next poll.
        return [], offset
    complete = data[: last_nl + 1]
    new_offset = offset + len(complete)
    return complete.split(b"\n")[:-1], new_offset


def _read_all_complete_lines_with_offsets(path: Path) -> tuple[int, list[tuple[bytes, int]]]:
    """Read every complete LF-terminated line in `path` as `(inode, [(line_bytes, end_byte_offset), ...])`."""
    fh, st = _open_regular_file_rb(path)
    with fh:
        data = fh.read()
        ino = st.st_ino
    lines, _ = _split_complete_lines_with_offsets(data)
    return ino, lines


def _count_lf_lines_size_and_last_hash(path: Path) -> tuple[int, int, int, str | None]:
    """Return `(inode, byte_offset_end_of_last_lf, line_count, last_line_sha256)` for a regular file."""
    ino, lines = _read_all_complete_lines_with_offsets(path)
    if not lines:
        return ino, 0, 0, None
    last_raw, last_offset = lines[-1]
    return ino, last_offset, len(lines), _line_sha256(last_raw)


def _extract_pi_entry_meta(raw: bytes) -> tuple[str | None, str | None]:
    """Extract `(id, timestamp)` metadata from a single Pi JSONL line if present."""
    try:
        entry = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None, None
    if not isinstance(entry, dict):
        return None, None
    eid = entry.get("id")
    ts = entry.get("timestamp")
    return (
        eid if isinstance(eid, str) and eid else None,
        ts if isinstance(ts, str) and ts else None,
    )


def _extract_pi_tail_meta(
    lines: list[tuple[bytes, int]],
) -> tuple[int, int, str | None, str | None, int, str | None]:
    """Return `(end_offset, line_count, last_id, last_ts, last_line_start, last_line_hash)` for non-empty `lines`."""
    if not lines:
        return 0, 0, None, None, 0, None
    last_id: str | None = None
    last_ts: str | None = None
    for raw, _off in reversed(lines):
        eid, ets = _extract_pi_entry_meta(raw)
        if last_id is None and eid is not None:
            last_id = eid
        if last_ts is None and ets is not None:
            last_ts = ets
        if last_id is not None and last_ts is not None:
            break
    last_raw, end_offset = lines[-1]
    last_line_start = end_offset - len(last_raw) - 1
    return end_offset, len(lines), last_id, last_ts, last_line_start, _line_sha256(last_raw)


def _seed_pi_file_meta(path: Path) -> tuple[int, int, int, str | None, str | None, int, str | None]:
    """Return `(inode, offset, line_count, last_id, last_ts, last_line_start, last_line_hash)` for a Pi JSONL file."""
    ino, lines = _read_all_complete_lines_with_offsets(path)
    end_offset, line_count, last_id, last_ts, last_line_start, last_line_hash = _extract_pi_tail_meta(lines)
    return ino, end_offset, line_count, last_id, last_ts, last_line_start, last_line_hash


@dataclass(frozen=True)
class _PiFilePollResult:
    """Result of a single-fd atomic Pi JSONL poll (`fstat` + anchor check + read/recovery on one handle)."""

    action: Literal["noop", "defer", "seed_eof", "lines", "jumped_to_eof"]
    inode: int = 0
    raw_lines: list[bytes] = field(default_factory=list)
    new_offset: int = 0
    start_line: int = 0
    new_line_total: int = 0
    last_id: str | None = None
    last_ts: str | None = None
    last_line_start: int = 0
    last_line_hash: str | None = None


def _poll_pi_file_single_fd(
    path: Path,
    *,
    saved: dict[str, Any] | None,
    start_threshold: float,
) -> _PiFilePollResult:
    """
    Atomically inspect, anchor-verify, and read or recover a Pi JSONL session file using ONE open file handle.

    Eliminates rotation TOCTOU races between `stat`, anchor-hash verification, and appended reads:
    - Unseen files with incomplete or truncated line-1 headers defer (`action="defer"`) instead of seeding EOF.
    - Tracked files verify the saved last-line hash and read appended bytes on the exact same `fh`.
    - Replaced/truncated files with incomplete writes defer until complete lines exist; missing `last_id` jumps to EOF.
    """
    try:
        fh, st = _open_regular_file_rb(path)
    except OSError:
        return _PiFilePollResult(action="noop")

    with fh:
        if saved is None:
            data = fh.read()
            nl = data.find(b"\n")
            if nl == -1:
                return _PiFilePollResult(action="defer")
            first_line = data[:nl]
            header_ts: float | None = None
            try:
                first_entry = json.loads(first_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                first_entry = None
            if isinstance(first_entry, dict) and first_entry.get("type") == "session":
                header_ts = _parse_iso_timestamp(first_entry.get("timestamp"))

            all_lines, _ = _split_complete_lines_with_offsets(data)
            if not all_lines:
                return _PiFilePollResult(action="defer")
            end_offset, line_count, last_id, last_ts, last_line_start, last_line_hash = _extract_pi_tail_meta(all_lines)
            if header_ts is None or header_ts < start_threshold:
                return _PiFilePollResult(
                    action="seed_eof",
                    inode=st.st_ino,
                    new_offset=end_offset,
                    new_line_total=line_count,
                    last_id=last_id,
                    last_ts=last_ts,
                    last_line_start=last_line_start,
                    last_line_hash=last_line_hash,
                )
            return _PiFilePollResult(
                action="lines",
                inode=st.st_ino,
                raw_lines=[raw for raw, _off in all_lines],
                new_offset=end_offset,
                start_line=0,
                new_line_total=line_count,
                last_id=last_id,
                last_ts=last_ts,
                last_line_start=last_line_start,
                last_line_hash=last_line_hash,
            )

        saved_ino = int(saved.get("inode") or 0)
        saved_offset = int(saved.get("offset") or 0)
        saved_line = int(saved.get("last_line") or 0)
        saved_last_id = saved.get("last_id") if isinstance(saved.get("last_id"), str) else None
        saved_last_ts = saved.get("last_ts") if isinstance(saved.get("last_ts"), str) else None
        saved_last_line_start = int(saved.get("last_line_start") or 0)
        saved_last_line_hash = saved.get("last_line_hash") if isinstance(saved.get("last_line_hash"), str) else None

        rotated_or_shrunk = (saved_ino != 0 and st.st_ino != saved_ino) or st.st_size < saved_offset
        if not rotated_or_shrunk and saved_offset > 0 and saved_last_line_hash is not None:
            expected_len = saved_offset - saved_last_line_start
            if expected_len <= 0 or saved_last_line_start < 0:
                rotated_or_shrunk = True
            else:
                fh.seek(saved_last_line_start)
                anchor_data = fh.read(expected_len)
                if (
                    len(anchor_data) != expected_len
                    or not anchor_data.endswith(b"\n")
                    or _line_sha256(anchor_data[:-1]) != saved_last_line_hash
                ):
                    rotated_or_shrunk = True

        if not rotated_or_shrunk:
            if st.st_ino == saved_ino and st.st_size == saved_offset:
                return _PiFilePollResult(
                    action="noop",
                    inode=saved_ino,
                    new_offset=saved_offset,
                    new_line_total=saved_line,
                    last_id=saved_last_id,
                    last_ts=saved_last_ts,
                    last_line_start=saved_last_line_start,
                    last_line_hash=saved_last_line_hash,
                )
            fh.seek(saved_offset)
            appended = fh.read()
            last_nl = appended.rfind(b"\n")
            if last_nl == -1:
                return _PiFilePollResult(action="defer")
            complete = appended[: last_nl + 1]
            raw_lines = complete.split(b"\n")[:-1]
            new_offset = saved_offset + len(complete)
            new_last_line_start = new_offset - len(raw_lines[-1]) - 1 if raw_lines else saved_last_line_start
            new_last_line_hash = _line_sha256(raw_lines[-1]) if raw_lines else saved_last_line_hash
            return _PiFilePollResult(
                action="lines",
                inode=st.st_ino,
                raw_lines=raw_lines,
                new_offset=new_offset,
                start_line=saved_line,
                new_line_total=saved_line + len(raw_lines),
                last_id=saved_last_id,
                last_ts=saved_last_ts,
                last_line_start=new_last_line_start,
                last_line_hash=new_last_line_hash,
            )

        # Safe recovery on the exact same open handle (never replays history blindly from byte 0).
        fh.seek(0)
        data = fh.read()
        all_lines, has_trailing_incomplete = _split_complete_lines_with_offsets(data)
        if not all_lines:
            # Partially written or empty replacement with no complete lines yet: defer so cursor stays anchored.
            return _PiFilePollResult(action="defer")

        match_idx: int | None = None
        used_ts_fallback = False
        saved_ts_val: float | None = None
        if saved_last_id is not None:
            for idx in range(len(all_lines) - 1, -1, -1):
                eid, _ets = _extract_pi_entry_meta(all_lines[idx][0])
                if eid == saved_last_id:
                    match_idx = idx
                    break
            # When saved_last_id was recorded and is absent, NEVER fall back to timestamp matching.
        elif saved_last_ts is not None:
            saved_ts_val = _parse_iso_timestamp(saved_last_ts)
            if saved_ts_val is not None:
                last_leq_idx: int | None = None
                for idx, (raw, _off) in enumerate(all_lines):
                    _eid, ets = _extract_pi_entry_meta(raw)
                    ts_val = _parse_iso_timestamp(ets)
                    if ts_val is None:
                        continue
                    if ts_val <= saved_ts_val:
                        last_leq_idx = idx
                if last_leq_idx is not None:
                    match_idx = last_leq_idx
                    used_ts_fallback = True

        end_offset, line_count, tail_id, tail_ts, new_last_line_start, new_last_line_hash = _extract_pi_tail_meta(
            all_lines
        )
        new_last_id = tail_id if tail_id is not None else saved_last_id
        new_last_ts = tail_ts if tail_ts is not None else saved_last_ts

        if match_idx is not None:
            if used_ts_fallback and saved_ts_val is not None:
                remaining: list[bytes] = []
                for raw, _off in all_lines[match_idx + 1 :]:
                    _eid, ets = _extract_pi_entry_meta(raw)
                    ts_val = _parse_iso_timestamp(ets)
                    if ts_val is not None and ts_val > saved_ts_val:
                        remaining.append(raw)
            else:
                remaining = [raw for raw, _off in all_lines[match_idx + 1 :]]
            return _PiFilePollResult(
                action="lines",
                inode=st.st_ino,
                raw_lines=remaining,
                new_offset=end_offset,
                start_line=line_count - len(remaining),
                new_line_total=line_count,
                last_id=new_last_id,
                last_ts=new_last_ts,
                last_line_start=new_last_line_start,
                last_line_hash=new_last_line_hash,
            )

        if has_trailing_incomplete:
            # Replacement file is still mid-write and saved anchor has not appeared yet: defer cleanly.
            return _PiFilePollResult(action="defer")

        return _PiFilePollResult(
            action="jumped_to_eof",
            inode=st.st_ino,
            new_offset=end_offset,
            new_line_total=line_count,
            last_id=new_last_id,
            last_ts=new_last_ts,
            last_line_start=new_last_line_start,
            last_line_hash=new_last_line_hash,
        )


def _check_pane_exists(target: str) -> bool | None:
    """Return True if pane exists, False if permanently gone (`not_found`), or None on transient error."""
    try:
        inspect_pane(target)
        return True
    except TmuxError as exc:
        if exc.kind == "not_found":
            return False
        return None
    except Exception:
        return None


class ReplyAdapter(ABC):
    """Watches an agent's output surface and yields newly completed assistant replies."""

    name: str

    @abstractmethod
    def initialize(self) -> None:
        """Seed initial cursor/EOF position so startup does not replay historical messages."""

    @abstractmethod
    def poll_batch(self) -> PollBatch:
        """Read newly completed replies without advancing persistent cursors until `batch.commit()` runs."""

    def poll_replies(self) -> list[str]:
        """Convenience helper that polls and immediately commits (useful for simple callers/tests)."""
        batch = self.poll_batch()
        batch.commit()
        return batch.replies

    @abstractmethod
    def status_summary(self) -> str:
        """Short human-readable status line for /status."""

    def rebind(self, ref: str | None = None) -> str:
        """Optional rebinding to a new conversation/session reference."""
        return f"adapter {self.name} does not require rebinding"

    def notify_user_input(self, sent_text: str | None = None) -> None:  # noqa: B027
        """Hook called before forwarding a user message into tmux."""

    def cancel_user_input(self) -> None:  # noqa: B027
        """Hook called if forwarding a user message into tmux raised an error."""


class AgyAdapter(ReplyAdapter):
    """Tails Antigravity CLI (`agy`) `transcript.jsonl` via O(1) byte offsets (+ `transcript_full.jsonl` fallback)."""

    name = "agy"

    def __init__(
        self,
        *,
        brain_dir: Path,
        conv_id: str | None,
        state: BridgeState,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.brain_dir = brain_dir
        self.initial_conv_id = conv_id
        self._pinned_conv_id = conv_id
        self.state = state
        self._clock = clock_fn or time.time
        self._lock = threading.Lock()
        self._epoch = 0
        self._next_prompt_id = 0
        self._pending_prompts: list[tuple[int, str, float]] = []
        self._notified_pinned_switches: set[str] = set()

    def _transcript_paths(self, conv_id: str) -> tuple[Path, Path]:
        base = self.brain_dir / conv_id / ".system_generated" / "logs"
        return base / "transcript.jsonl", base / "transcript_full.jsonl"

    def _all_conv_ids_locked(self) -> list[str]:
        if not self.brain_dir.is_dir():
            return []
        ids: list[str] = []
        for p in self.brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
            cid = p.parent.parent.parent.name
            if CONV_ID_RE.match(cid):
                ids.append(cid)
        return ids

    def _display_conv_id_locked(self, cid: str, all_cids: list[str] | None = None) -> str:
        """Return `cid[:8]` when unique across known conversations, else full `cid` so `/rebind` is unambiguous."""
        prefix = cid[:8]
        pool = all_cids if all_cids is not None else self._all_conv_ids_locked()
        if sum(1 for other in pool if other.startswith(prefix)) <= 1:
            return prefix
        return cid

    def _latest_conv_id(self) -> str | None:
        best_id: str | None = None
        best_mtime = -1.0
        for p in self.brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                st = p.lstat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_mtime > best_mtime:
                    cid = p.parent.parent.parent.name
                    if CONV_ID_RE.match(cid):
                        best_mtime = st.st_mtime
                        best_id = cid
            except OSError:
                continue
        return best_id

    @staticmethod
    def _read_full_line(full_path: Path, line_no_1based: int) -> dict[str, Any] | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(full_path, flags)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                for idx, raw in enumerate(fh, start=1):
                    if idx == line_no_1based:
                        if not raw.endswith(b"\n"):
                            return None
                        parsed = json.loads(raw.decode("utf-8", errors="replace"))
                        return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        return None

    def _get_saved_cursor(self, conv_id: str) -> tuple[int, int, int, str | None]:
        entry = self.state.get_dict_entry("agy_offsets", conv_id)
        if isinstance(entry, dict):
            return (
                int(entry.get("inode") or 0),
                int(entry.get("offset") or 0),
                int(entry.get("line_count") or 0),
                entry.get("last_line_hash") if isinstance(entry.get("last_line_hash"), str) else None,
            )
        if self.state.get("agy_conv_id") == conv_id and self.state.get("agy_offset") is not None:
            return (
                int(self.state.get("agy_inode") or 0),
                int(self.state.get("agy_offset") or 0),
                int(self.state.get("agy_last_line") or 0),
                None,
            )
        return 0, 0, 0, None

    def _save_cursor_locked(
        self,
        conv_id: str,
        *,
        inode: int,
        offset: int,
        line_count: int,
        last_line_hash: str | None,
    ) -> None:
        self.state.set_dict_entry(
            "agy_offsets",
            conv_id,
            {
                "inode": inode,
                "offset": offset,
                "line_count": line_count,
                "last_line_hash": last_line_hash,
                "updated_at": self._clock(),
            },
            max_entries=MAX_TRACKED_OFFSETS,
        )
        self.state.update(
            agy_conv_id=conv_id,
            agy_inode=inode,
            agy_offset=offset,
            agy_last_line=line_count,
        )

    def _seed_locked(self, conv_id: str) -> tuple[int, int, int]:
        t_path, _ = self._transcript_paths(conv_id)
        try:
            ino, offset, line_count, last_hash = _count_lf_lines_size_and_last_hash(t_path)
        except OSError:
            ino, offset, line_count, last_hash = 0, 0, 0, None
        self._save_cursor_locked(
            conv_id,
            inode=ino,
            offset=offset,
            line_count=line_count,
            last_line_hash=last_hash,
        )
        return ino, offset, line_count

    def initialize(self) -> None:
        with self._lock:
            saved_conv = self.state.get("agy_conv_id")
            conv_id = self.initial_conv_id or (str(saved_conv) if saved_conv else None)
            if not conv_id:
                return
            if not CONV_ID_RE.match(conv_id):
                raise ValueError(f"Invalid Antigravity conversation ID: {conv_id!r}")
            has_saved_entry = self.state.get_dict_entry("agy_offsets", conv_id) is not None
            if str(saved_conv) != conv_id or (not has_saved_entry and self.state.get("agy_offset") is None):
                self._seed_locked(conv_id)

    def notify_user_input(self, sent_text: str | None = None, sent_at: float | None = None) -> None:
        if not isinstance(sent_text, str):
            return
        cleaned = sanitize_paste_text(sent_text).strip()
        if not cleaned:
            return
        ts = self._clock() if sent_at is None else float(sent_at)
        with self._lock:
            self._next_prompt_id += 1
            pid = self._next_prompt_id
            self._pending_prompts = [item for item in self._pending_prompts if (ts - item[2]) <= 300.0][-7:]
            self._pending_prompts.append((pid, cleaned, ts))

    @staticmethod
    def _normalize_prompt_body(text: str) -> str:
        return text.replace("\r\n", "\n").replace("\r", "\n").strip()

    @classmethod
    def _user_input_matches_prompt(cls, entry: dict[str, Any], prompt_text: str, sent_at: float) -> bool:
        if entry.get("type") != "USER_INPUT":
            return False
        content = entry.get("content")
        if not isinstance(content, str) or not content.strip():
            return False
        raw_ts = entry.get("created_at") if "created_at" in entry else entry.get("timestamp")
        parsed_ts = _parse_iso_timestamp(raw_ts)
        if parsed_ts is None or parsed_ts < (sent_at - 10.0):
            return False
        norm_prompt = cls._normalize_prompt_body(prompt_text)
        if not norm_prompt:
            return False
        norm_content = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        req_matches = list(_USER_REQUEST_RE.finditer(norm_content))
        if req_matches:
            return any(cls._normalize_prompt_body(m.group(1)) == norm_prompt for m in req_matches)
        return cls._normalize_prompt_body(norm_content) == norm_prompt

    def _extract_planner_replies(
        self,
        raw_lines: list[bytes],
        *,
        start_line: int,
        full_path: Path,
        pending_prompts: list[tuple[int, str, float]],
    ) -> tuple[list[str], list[bool], int, set[int]]:
        replies: list[str] = []
        eligible: list[bool] = []
        cur_line = start_line
        matched_prompt_ids: set[int] = set()
        for raw in raw_lines:
            cur_line += 1
            try:
                entry = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            if pending_prompts and entry.get("type") == "USER_INPUT":
                for pid, p_text, p_ts in pending_prompts:
                    if pid not in matched_prompt_ids and self._user_input_matches_prompt(entry, p_text, p_ts):
                        matched_prompt_ids.add(pid)
            if (
                entry.get("type") == "PLANNER_RESPONSE"
                and entry.get("status") == "DONE"
                and isinstance(entry.get("content"), str)
                and entry["content"].strip()
            ):
                content = entry["content"]
                is_complete = True
                trunc = entry.get("truncated_fields") or []
                if isinstance(trunc, list) and "content" in trunc:
                    full_entry = self._read_full_line(full_path, cur_line)
                    if full_entry and isinstance(full_entry.get("content"), str) and full_entry["content"].strip():
                        content = full_entry["content"]
                    else:
                        is_complete = False
                replies.append(content)
                eligible.append(is_complete)
        return replies, eligible, cur_line, matched_prompt_ids

    def _remove_pending_prompt_ids_locked(self, prompt_ids: set[int]) -> None:
        if not prompt_ids:
            return
        self._pending_prompts = [item for item in self._pending_prompts if item[0] not in prompt_ids]

    def _find_prompt_in_other_conversation_locked(
        self,
        *,
        current_conv_id: str | None,
        now: float,
        epoch: int,
    ) -> PollBatch | None:
        self._pending_prompts = [item for item in self._pending_prompts if (now - item[2]) <= 300.0]
        # When unbound (e.g. empty brain dir at startup), match immediately so fast first replies are never lost.
        min_delay = 0.0 if current_conv_id is None else 1.5
        due = [item for item in self._pending_prompts if (now - item[2]) >= min_delay]
        if not due:
            return None
        earliest_sent_at = min(item[2] for item in due)

        candidates: list[tuple[float, str, Path]] = []
        for p in self.brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
            st = _safe_stat_regular(p)
            if st is None or st.st_mtime < (earliest_sent_at - 5.0):
                continue
            cid = p.parent.parent.parent.name
            if cid == current_conv_id or not CONV_ID_RE.match(cid):
                continue
            candidates.append((st.st_mtime, cid, p))

        candidates.sort(key=lambda item: item[0], reverse=True)
        matched_convs: list[tuple[str, int, list[tuple[bytes, int]], int, set[int]]] = []
        for _mtime, cid, t_path in candidates:
            try:
                cand_ino, all_lines = _read_all_complete_lines_with_offsets(t_path)
            except OSError:
                continue
            if not all_lines:
                continue
            parsed_user_inputs: list[tuple[int, dict[str, Any]]] = []
            for idx, (raw, _off) in enumerate(all_lines):
                try:
                    entry = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "USER_INPUT":
                    parsed_user_inputs.append((idx, entry))
            if not parsed_user_inputs:
                continue

            # Match pending prompts newest-first against distinct USER_INPUT entries (latest match
            # first) so a single repeated prompt selects only the latest turn, while multiple
            # identical pending prompts match distinct turns instead of collapsing onto the same one.
            per_prompt_match_indices: list[int] = []
            conv_matched_ids: set[int] = set()
            used_indices: set[int] = set()
            for pid, p_text, p_ts in reversed(due):
                for idx, entry in reversed(parsed_user_inputs):
                    if idx in used_indices:
                        continue
                    if self._user_input_matches_prompt(entry, p_text, p_ts):
                        used_indices.add(idx)
                        per_prompt_match_indices.append(idx)
                        conv_matched_ids.add(pid)
                        break
            if per_prompt_match_indices:
                matched_convs.append((cid, cand_ino, all_lines, min(per_prompt_match_indices), conv_matched_ids))

        if not matched_convs:
            return None

        all_cids = self._all_conv_ids_locked()

        if len(matched_convs) > 1:
            shown_ids = ", ".join(
                self._display_conv_id_locked(cid, all_cids) for cid, _ino, _lines, _idx, _pids in matched_convs[:4]
            )
            ambig_matched_ids: set[int] = set()
            for _cid, _ino, _lines, _idx, pids in matched_convs:
                ambig_matched_ids.update(pids)
            notice = (
                f"[agy] Ambiguous prompt match across multiple conversations ({shown_ids}); "
                "not switching automatically — send /rebind <id> to choose."
            )

            def _commit_ambiguous(_pids: set[int] = ambig_matched_ids) -> None:
                with self._lock:
                    if self._epoch != epoch:
                        return
                    self._remove_pending_prompt_ids_locked(_pids)

            return PollBatch([notice], _commit_ambiguous, auto_send_eligible=[False])

        cid, cand_ino, all_lines, match_idx, matched_ids = matched_convs[0]
        display_id = self._display_conv_id_locked(cid, all_cids)
        if self._pinned_conv_id is None:
            _, full_path = self._transcript_paths(cid)
            after_lines = [raw for raw, _off in all_lines[match_idx + 1 :]]
            new_replies, new_eligible, new_line, _ = self._extract_planner_replies(
                after_lines,
                start_line=match_idx + 1,
                full_path=full_path,
                pending_prompts=[],
            )
            new_offset = all_lines[-1][1]
            new_hash = _line_sha256(all_lines[-1][0])
            replies = [f"[agy] Switched to new conversation {display_id}."] + new_replies
            eligible = [False] + new_eligible

            def _commit_switch(
                _cid: str = cid,
                _ino: int = cand_ino,
                _off: int = new_offset,
                _line: int = new_line,
                _hash: str = new_hash,
                _pids: set[int] = matched_ids,
            ) -> None:
                with self._lock:
                    if self._epoch != epoch:
                        return
                    self._save_cursor_locked(
                        _cid,
                        inode=_ino,
                        offset=_off,
                        line_count=_line,
                        last_line_hash=_hash,
                    )
                    self._remove_pending_prompt_ids_locked(_pids)

            return PollBatch(replies, _commit_switch, auto_send_eligible=eligible)

        # Explicitly pinned: emit a one-time notice instead of silently overriding the pin
        if cid in self._notified_pinned_switches:
            self._remove_pending_prompt_ids_locked(matched_ids)
            return None
        old_display = self._display_conv_id_locked(current_conv_id or self._pinned_conv_id, all_cids)
        notice = (
            f"[agy] Prompt appeared in newer conversation {display_id} "
            f"(pinned to {old_display}); send /rebind {display_id} to switch."
        )

        def _commit_notice(_cid: str = cid, _pids: set[int] = matched_ids) -> None:
            with self._lock:
                if self._epoch != epoch:
                    return
                self._notified_pinned_switches.add(_cid)
                self._remove_pending_prompt_ids_locked(_pids)

        return PollBatch([notice], _commit_notice, auto_send_eligible=[False])

    def poll_batch(self) -> PollBatch:
        with self._lock:
            epoch = self._epoch
            now = self._clock()
            conv_id = self.state.get("agy_conv_id")
            if not isinstance(conv_id, str) or not conv_id:
                switched = self._find_prompt_in_other_conversation_locked(
                    current_conv_id=None,
                    now=now,
                    epoch=epoch,
                )
                if switched is not None:
                    return switched
                # Stay unbound until a matching USER_INPUT or explicit /rebind binds a conversation
                # (never seed a brand-new transcript at EOF before its first reply is delivered).
                return PollBatch([], lambda: None)

            t_path, full_path = self._transcript_paths(conv_id)
            st = _safe_stat_regular(t_path)
            if st is None:
                switched = self._find_prompt_in_other_conversation_locked(
                    current_conv_id=conv_id,
                    now=now,
                    epoch=epoch,
                )
                return switched if switched is not None else PollBatch([], lambda: None)

            saved_ino, saved_offset, saved_line, saved_hash = self._get_saved_cursor(conv_id)

            # O(1) fast path when file is unchanged
            if st.st_ino == saved_ino and st.st_size == saved_offset:
                switched = self._find_prompt_in_other_conversation_locked(
                    current_conv_id=conv_id,
                    now=now,
                    epoch=epoch,
                )
                return switched if switched is not None else PollBatch([], lambda: None)

            # Safe recovery on inode rotation or file shrink (never replay blindly from byte 0)
            rotated_or_shrunk = (saved_ino != 0 and st.st_ino != saved_ino) or st.st_size < saved_offset
            if rotated_or_shrunk:
                cur_ino, all_lines = _read_all_complete_lines_with_offsets(t_path)
                match_idx: int | None = None
                if saved_hash:
                    if (
                        saved_line > 0
                        and len(all_lines) >= saved_line
                        and _line_sha256(all_lines[saved_line - 1][0]) == saved_hash
                    ):
                        match_idx = saved_line - 1
                    else:
                        for idx in range(len(all_lines) - 1, -1, -1):
                            if _line_sha256(all_lines[idx][0]) == saved_hash:
                                match_idx = idx
                                break
                new_offset = all_lines[-1][1] if all_lines else 0
                new_line_total = len(all_lines)
                new_hash = _line_sha256(all_lines[-1][0]) if all_lines else None
                if match_idx is None:
                    notice = "[agy] Transcript file was replaced; resumed at end to avoid replaying history."

                    def _commit_eof() -> None:
                        with self._lock:
                            if self._epoch != epoch or self.state.get("agy_conv_id") != conv_id:
                                return
                            self._save_cursor_locked(
                                conv_id,
                                inode=cur_ino,
                                offset=new_offset,
                                line_count=new_line_total,
                                last_line_hash=new_hash,
                            )

                    return PollBatch([notice], _commit_eof, auto_send_eligible=[False])

                raw_lines = [raw for raw, _off in all_lines[match_idx + 1 :]]
                start_line = match_idx + 1
                new_ino = cur_ino
            else:
                raw_lines, new_offset = _read_appended_complete_lines(t_path, saved_offset)
                if not raw_lines and new_offset == saved_offset:
                    switched = self._find_prompt_in_other_conversation_locked(
                        current_conv_id=conv_id,
                        now=now,
                        epoch=epoch,
                    )
                    return switched if switched is not None else PollBatch([], lambda: None)
                start_line = saved_line
                new_ino = st.st_ino
                new_hash = _line_sha256(raw_lines[-1]) if raw_lines else saved_hash

            replies, eligible, new_line, matched_prompt_ids = self._extract_planner_replies(
                raw_lines,
                start_line=start_line,
                full_path=full_path,
                pending_prompts=list(self._pending_prompts),
            )

            if not replies and not matched_prompt_ids:
                switched = self._find_prompt_in_other_conversation_locked(
                    current_conv_id=conv_id,
                    now=now,
                    epoch=epoch,
                )
                if switched is not None:
                    return switched

            def _commit(_matched_ids: set[int] = matched_prompt_ids) -> None:
                with self._lock:
                    if self._epoch != epoch or self.state.get("agy_conv_id") != conv_id:
                        return
                    self._save_cursor_locked(
                        conv_id,
                        inode=new_ino,
                        offset=new_offset,
                        line_count=new_line,
                        last_line_hash=new_hash,
                    )
                    self._remove_pending_prompt_ids_locked(_matched_ids)

            return PollBatch(replies, _commit, auto_send_eligible=eligible)

    def _resolve_conv_ref_locked(self, ref: str) -> str:
        cleaned = ref.strip()
        if not CONV_ID_RE.match(cleaned):
            raise ValueError(f"Invalid conversation ID: {cleaned!r}")
        direct_t, _ = self._transcript_paths(cleaned)
        if direct_t.exists():
            return cleaned
        # Allow unambiguous short-ID prefix match (e.g. `/rebind <8-char-prefix>`)
        matches: list[str] = []
        if self.brain_dir.is_dir():
            for p in self.brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
                cid = p.parent.parent.parent.name
                if cid.startswith(cleaned) and CONV_ID_RE.match(cid):
                    matches.append(cid)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous conversation ID prefix {cleaned!r} ({len(matches)} matches)")
        return cleaned

    def rebind(self, ref: str | None = None) -> str:
        with self._lock:
            if ref:
                new_id = self._resolve_conv_ref_locked(ref)
            else:
                new_id = self._latest_conv_id()
                if not new_id:
                    return "no Antigravity transcripts found"
            self._epoch += 1
            if ref:
                if self._pinned_conv_id is not None:
                    self._pinned_conv_id = new_id
            else:
                self._pinned_conv_id = None
            self._pending_prompts.clear()
            self._notified_pinned_switches.clear()
            _, _, line_count = self._seed_locked(new_id)
            return f"rebound agy -> {new_id} (line {line_count})"

    def status_summary(self) -> str:
        with self._lock:
            cid = self.state.get("agy_conv_id")
            if not isinstance(cid, str) or not cid:
                return "adapter=agy conv=unbound (waiting for first message)"
            ll = self.state.get("agy_last_line")
            off = self.state.get("agy_offset")
            return f"adapter=agy conv={cid} line={ll} byte={off}"


def encode_pi_session_dirname(cwd: str) -> str:
    """Compute Pi's exact per-cwd directory basename (`--<encoded>--`)."""
    resolved = os.path.abspath(cwd)
    cleaned = re.sub(r"^[/\\]+", "", resolved)
    encoded = re.sub(r"[/\\:]", "-", cleaned)
    return f"--{encoded}--"


def encode_pi_session_dir(cwd: str, sessions_root: Path | None = None) -> Path:
    """Compute Pi's per-cwd sessions directory (`<sessions_root>/--<encoded-cwd>--`) with confinement."""
    root = (sessions_root or (Path.home() / ".pi" / "agent" / "sessions")).resolve()
    dirname = encode_pi_session_dirname(cwd)
    candidate = (root / dirname).resolve()
    if not candidate.is_relative_to(root) or candidate == root:
        raise ValueError(f"Encoded Pi session directory escaped sessions root: {cwd!r}")
    return candidate


class PiAdapter(ReplyAdapter):
    """Tails Pi JSONL session files in O(1) via per-file byte offsets, scoped strictly to the target project."""

    name = "pi"

    def __init__(
        self,
        *,
        session_path: Path | None,
        state: BridgeState,
        sessions_root: Path | None = None,
        target: str | None = None,
        pane_info_fn: Callable[[str], tuple[str, str] | None] | None = None,
        bridge_started_at: float | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self._pinned_path: Path | None = session_path.resolve() if session_path is not None else None
        if sessions_root is not None:
            self._sessions_root = sessions_root.resolve()
        elif self._pinned_path is not None:
            self._sessions_root = (
                self._pinned_path if self._pinned_path.is_dir() else self._pinned_path.parent
            ).resolve()
        else:
            self._sessions_root = (Path.home() / ".pi" / "agent" / "sessions").resolve()
        self.state = state
        self._target = target
        self._pane_info_fn = pane_info_fn if pane_info_fn is not None else get_pane_info
        self._clock = clock_fn or time.time
        self._bridge_started_at = self._clock() if bridge_started_at is None else float(bridge_started_at)
        self._lock = threading.Lock()
        self._epoch = 0

    @staticmethod
    def _newest_jsonl_in_dir(directory: Path) -> Path | None:
        """Find the newest regular `*.jsonl` file directly inside `directory` (non-recursive)."""
        if not directory.is_dir():
            return None
        best_path: Path | None = None
        best_mtime = -1.0
        for p in directory.glob("*.jsonl"):
            st = _safe_stat_regular(p)
            if st is None:
                continue
            if st.st_mtime > best_mtime:
                best_mtime = st.st_mtime
                best_path = p
        return best_path

    def _project_session_dir_locked(self) -> Path | None:
        if not self._target:
            return self._sessions_root
        info = self._pane_info_fn(self._target)
        if info is None:
            return None
        _cmd, cwd = info
        if not cwd:
            return None
        dirname = encode_pi_session_dirname(cwd)
        if self._sessions_root.name == dirname:
            return self._sessions_root
        try:
            candidate = encode_pi_session_dir(cwd, sessions_root=self._sessions_root)
        except ValueError:
            return None
        if not candidate.is_relative_to(self._sessions_root):
            return None
        return candidate

    def _resolve_session_file_locked(self) -> Path | None:
        if self._pinned_path is not None:
            st = _safe_stat_regular(self._pinned_path)
            if st is not None:
                return self._pinned_path
            if self._pinned_path.is_dir():
                return self._newest_jsonl_in_dir(self._pinned_path)
            return None
        project_dir = self._project_session_dir_locked()
        if project_dir is None:
            return None
        return self._newest_jsonl_in_dir(project_dir)

    @staticmethod
    def _extract_assistant_text(entry: dict[str, Any]) -> str | None:
        if entry.get("type") != "message":
            return None
        msg = entry.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            return None
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = [
                blk["text"]
                for blk in content
                if isinstance(blk, dict)
                and blk.get("type") == "text"
                and isinstance(blk.get("text"), str)
                and blk["text"].strip()
            ]
            if parts:
                return "\n\n".join(parts)
        return None

    @staticmethod
    def _is_final_stop_reply(entry: dict[str, Any]) -> bool:
        """Return True only for final Pi assistant replies (`stopReason == 'stop'`, no tool calls)."""
        if entry.get("type") != "message":
            return False
        msg = entry.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            return False
        if msg.get("stopReason") != "stop":
            return False
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") in ("toolCall", "tool_use"):
                    return False
        return True

    def _get_saved_file_cursor(self, path_str: str) -> dict[str, Any] | None:
        entry = self.state.get_dict_entry("pi_offsets", path_str)
        if isinstance(entry, dict) and entry.get("offset") is not None:
            return entry
        if self.state.get("pi_session_file") == path_str and self.state.get("pi_offset") is not None:
            return {
                "offset": int(self.state.get("pi_offset") or 0),
                "inode": int(self.state.get("pi_inode") or 0),
                "last_line": int(self.state.get("pi_last_line") or 0),
                "last_id": None,
                "last_ts": None,
            }
        return None

    def _save_file_cursor_locked(
        self,
        path_str: str,
        *,
        inode: int,
        offset: int,
        last_line: int,
        last_id: str | None,
        last_ts: str | None,
        last_line_start: int = 0,
        last_line_hash: str | None = None,
    ) -> None:
        self.state.set_dict_entry(
            "pi_offsets",
            path_str,
            {
                "offset": offset,
                "inode": inode,
                "last_line": last_line,
                "last_id": last_id,
                "last_ts": last_ts,
                "last_line_start": last_line_start,
                "last_line_hash": last_line_hash,
                "updated_at": self._clock(),
            },
            max_entries=MAX_TRACKED_OFFSETS,
        )
        self.state.update(
            pi_session_file=path_str,
            pi_inode=inode,
            pi_offset=offset,
            pi_last_line=last_line,
        )

    def _seed_locked(self, path: Path) -> tuple[int, int, int]:
        resolved_str = str(path.resolve())
        try:
            ino, offset, line_count, last_id, last_ts, last_line_start, last_line_hash = _seed_pi_file_meta(path)
        except OSError:
            ino, offset, line_count, last_id, last_ts, last_line_start, last_line_hash = 0, 0, 0, None, None, 0, None
        self._save_file_cursor_locked(
            resolved_str,
            inode=ino,
            offset=offset,
            last_line=line_count,
            last_id=last_id,
            last_ts=last_ts,
            last_line_start=last_line_start,
            last_line_hash=last_line_hash,
        )
        return ino, offset, line_count

    def initialize(self) -> None:
        with self._lock:
            path = self._resolve_session_file_locked()
            if not path:
                return
            path_str = str(path.resolve())
            saved = self._get_saved_file_cursor(path_str)
            if saved is None:
                # Single-fd header check: defer if header is incomplete/truncated; leave post-bridge
                # files unseeded so poll_batch() reads them from byte 0; seed pre-bridge files atomically.
                res = _poll_pi_file_single_fd(path, saved=None, start_threshold=self._bridge_started_at)
                if res.action == "seed_eof":
                    self._save_file_cursor_locked(
                        path_str,
                        inode=res.inode,
                        offset=res.new_offset,
                        last_line=res.new_line_total,
                        last_id=res.last_id,
                        last_ts=res.last_ts,
                        last_line_start=res.last_line_start,
                        last_line_hash=res.last_line_hash,
                    )

    def poll_batch(self) -> PollBatch:
        with self._lock:
            epoch = self._epoch
            path = self._resolve_session_file_locked()
            if not path:
                return PollBatch([], lambda: None)

            target_str = str(path.resolve())
            saved = self._get_saved_file_cursor(target_str)
            res = _poll_pi_file_single_fd(path, saved=saved, start_threshold=self._bridge_started_at)

            if res.action == "defer":
                return PollBatch([], lambda: None)

            if res.action == "seed_eof":
                self._save_file_cursor_locked(
                    target_str,
                    inode=res.inode,
                    offset=res.new_offset,
                    last_line=res.new_line_total,
                    last_id=res.last_id,
                    last_ts=res.last_ts,
                    last_line_start=res.last_line_start,
                    last_line_hash=res.last_line_hash,
                )
                return PollBatch([], lambda: None)

            if res.action == "noop":
                if saved is not None and res.inode and self.state.get("pi_session_file") != target_str:
                    self._save_file_cursor_locked(
                        target_str,
                        inode=res.inode,
                        offset=res.new_offset,
                        last_line=res.new_line_total,
                        last_id=res.last_id,
                        last_ts=res.last_ts,
                        last_line_start=res.last_line_start,
                        last_line_hash=res.last_line_hash,
                    )
                return PollBatch([], lambda: None)

            if res.action == "jumped_to_eof":
                notice = "[pi] Session file rotated/truncated; jumped to end to avoid replaying history."

                def _commit_eof() -> None:
                    with self._lock:
                        if self._epoch != epoch:
                            return
                        self._save_file_cursor_locked(
                            target_str,
                            inode=res.inode,
                            offset=res.new_offset,
                            last_line=res.new_line_total,
                            last_id=res.last_id,
                            last_ts=res.last_ts,
                            last_line_start=res.last_line_start,
                            last_line_hash=res.last_line_hash,
                        )

                return PollBatch([notice], _commit_eof, auto_send_eligible=[False])

            raw_lines = res.raw_lines
            new_ino = res.inode
            new_offset = res.new_offset
            cur_line = res.start_line
            new_last_id = res.last_id
            new_last_ts = res.last_ts
            new_last_line_start = res.last_line_start
            new_last_line_hash = res.last_line_hash

            replies: list[str] = []
            eligible: list[bool] = []
            for raw in raw_lines:
                cur_line += 1
                try:
                    entry = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    eid = entry.get("id")
                    ets = entry.get("timestamp")
                    if isinstance(eid, str) and eid:
                        new_last_id = eid
                    if isinstance(ets, str) and ets:
                        new_last_ts = ets
                    txt = self._extract_assistant_text(entry)
                    if txt:
                        replies.append(txt)
                        eligible.append(self._is_final_stop_reply(entry))

            new_line = cur_line

            def _commit() -> None:
                with self._lock:
                    if self._epoch != epoch:
                        return
                    self._save_file_cursor_locked(
                        target_str,
                        inode=new_ino,
                        offset=new_offset,
                        last_line=new_line,
                        last_id=new_last_id,
                        last_ts=new_last_ts,
                        last_line_start=new_last_line_start,
                        last_line_hash=new_last_line_hash,
                    )

            return PollBatch(replies, _commit, auto_send_eligible=eligible)

    def rebind(self, ref: str | None = None) -> str:
        with self._lock:
            if not ref:
                # Resolve and verify readability BEFORE clearing self._pinned_path so a failed /rebind
                # never breaks a working pin.
                project_dir = self._project_session_dir_locked()
                path = self._newest_jsonl_in_dir(project_dir) if project_dir is not None else None
                if not path:
                    return f"no Pi .jsonl session files found under {project_dir or self._sessions_root}"
                ino, offset, line_count, last_id, last_ts, last_line_start, last_line_hash = _seed_pi_file_meta(path)
                self._pinned_path = None
                self._epoch += 1
                self._save_file_cursor_locked(
                    str(path.resolve()),
                    inode=ino,
                    offset=offset,
                    last_line=line_count,
                    last_id=last_id,
                    last_ts=last_ts,
                    last_line_start=last_line_start,
                    last_line_hash=last_line_hash,
                )
                return f"rebound pi (latest) -> {path.name} (line {line_count})"

            raw_path = Path(ref.strip()).expanduser()
            candidate = raw_path if raw_path.is_absolute() else (self._sessions_root / raw_path)
            # Refuse symlinks directly on candidate before resolving
            try:
                lst = candidate.lstat()
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    raise ValueError(f"Pi session path not found: {candidate}") from None
                raise ValueError(f"Cannot inspect Pi session path: {candidate}") from None
            if stat.S_ISLNK(lst.st_mode):
                raise ValueError(f"Refusing symlinked Pi session path: {candidate}")

            resolved = candidate.resolve()
            if not resolved.is_relative_to(self._sessions_root):
                raise ValueError(f"Refusing path outside Pi sessions root ({self._sessions_root}): {ref}")

            if stat.S_ISDIR(lst.st_mode):
                found = self._newest_jsonl_in_dir(resolved)
                if not found:
                    raise ValueError(f"No .jsonl session files found under {resolved}")
                new_pin = resolved
                target = found
            elif stat.S_ISREG(lst.st_mode):
                if resolved.suffix.lower() != ".jsonl":
                    raise ValueError(f"Pi session file must end in .jsonl: {resolved.name}")
                new_pin = resolved
                target = resolved
            else:
                raise ValueError(f"Pi session path must be a regular .jsonl file or directory: {candidate}")

            ino, offset, line_count, last_id, last_ts, last_line_start, last_line_hash = _seed_pi_file_meta(target)
            self._pinned_path = new_pin
            self._epoch += 1
            self._save_file_cursor_locked(
                str(target.resolve()),
                inode=ino,
                offset=offset,
                last_line=line_count,
                last_id=last_id,
                last_ts=last_ts,
                last_line_start=last_line_start,
                last_line_hash=last_line_hash,
            )
            return f"rebound pi -> {target.name} (line {line_count})"

    def status_summary(self) -> str:
        with self._lock:
            sf = self.state.get("pi_session_file") or "(none)"
            ll = self.state.get("pi_last_line")
            return f"adapter=pi session={Path(str(sf)).name if sf != '(none)' else sf} line={ll}"


class PiOneShotWatcher:
    """One-shot structured Pi JSONL reply watcher for `/to <pi-session>` (zero thinking/TUI noise)."""

    def __init__(
        self,
        *,
        session_dir: Path,
        max_wait_s: float = 300.0,
        target: str | None = None,
        pane_exists_fn: Callable[[str], bool | None] | None = None,
        clock_fn: Callable[[], float] | None = None,
        wall_clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.session_dir = session_dir.resolve()
        self.max_wait_s = max(5.0, float(max_wait_s))
        self.target = target
        self._pane_exists_fn = pane_exists_fn if pane_exists_fn is not None else _check_pane_exists
        self._clock = clock_fn or time.monotonic
        self._wall_clock = wall_clock_fn or time.time
        self._lock = threading.Lock()
        self._awaiting = False
        self._pending_inputs = 0
        self._deadline = 0.0
        self._watch_started_at = 0.0
        self._known_files: dict[str, dict[str, Any]] = {}
        self._reset_epoch = 0
        self._input_epoch = 0

    @property
    def awaiting(self) -> bool:
        with self._lock:
            return self._awaiting

    def _snapshot_existing_files_locked(self) -> dict[str, dict[str, Any]]:
        snap: dict[str, dict[str, Any]] = {}
        if not self.session_dir.is_dir():
            return snap
        for p in self.session_dir.glob("*.jsonl"):
            st = _safe_stat_regular(p)
            if st is None:
                continue
            try:
                ino, offset, line_count, last_id, last_ts, last_line_start, last_line_hash = _seed_pi_file_meta(p)
            except OSError:
                continue
            if line_count == 0:
                continue
            snap[str(p.resolve())] = {
                "inode": ino,
                "offset": offset,
                "last_id": last_id,
                "last_ts": last_ts,
                "last_line_start": last_line_start,
                "last_line_hash": last_line_hash,
            }
        return snap

    def notify_user_input(self, sent_text: str | None = None) -> None:
        del sent_text
        now = self._clock()
        with self._lock:
            self._input_epoch += 1
            if self._awaiting:
                # Rapid 2nd message: preserve snapshots & _reset_epoch so an in-flight Reply 1 commit still advances.
                self._pending_inputs += 1
                self._deadline = now + self.max_wait_s
                return
            self._reset_epoch += 1
            self._watch_started_at = self._wall_clock()
            self._known_files = self._snapshot_existing_files_locked()
            self._pending_inputs = 1
            self._awaiting = True
            self._deadline = now + self.max_wait_s

    def cancel_user_input(self) -> None:
        with self._lock:
            self._input_epoch += 1
            if self._pending_inputs > 1:
                self._pending_inputs -= 1
                return
            self._reset_epoch += 1
            self._pending_inputs = 0
            self._awaiting = False

    def _timeout_notice(self) -> str:
        mins = max(1, round(self.max_wait_s / 60.0))
        if self.target:
            return f"No reply from {self.target} after {mins} min — use /peek {self.target}"
        return f"No reply from {self.session_dir.name} after {mins} min"

    def poll_batch(self) -> PollBatch:
        with self._lock:
            if not self._awaiting:
                return PollBatch([], lambda: None)
            reset_epoch = self._reset_epoch
            input_epoch = self._input_epoch
            pending_at_poll = self._pending_inputs
            target = self.target
            deadline = self._deadline

        if target:
            exists = self._pane_exists_fn(target)
            if exists is False:
                notice = f"Pane {target} disappeared while waiting for a reply — use /ls"

                def _commit_gone() -> None:
                    with self._lock:
                        if self._reset_epoch != reset_epoch or self._input_epoch != input_epoch:
                            return
                        self._reset_epoch += 1
                        self._pending_inputs = 0
                        self._awaiting = False

                return PollBatch([notice], _commit_gone)

        if self._clock() > deadline:
            notice = self._timeout_notice()

            def _commit_timeout() -> None:
                with self._lock:
                    if self._reset_epoch != reset_epoch or self._input_epoch != input_epoch:
                        return
                    self._reset_epoch += 1
                    self._pending_inputs = 0
                    self._awaiting = False

            return PollBatch([notice], _commit_timeout)

        with self._lock:
            if not self._awaiting or self._reset_epoch != reset_epoch:
                return PollBatch([], lambda: None)
            if not self.session_dir.is_dir():
                return PollBatch([], lambda: None)

            candidates: list[tuple[float, Path]] = []
            for p in self.session_dir.glob("*.jsonl"):
                st = _safe_stat_regular(p)
                if st is not None:
                    candidates.append((st.st_mtime, p))
            candidates.sort(key=lambda item: item[0])

            replies: list[str] = []
            updates: dict[str, dict[str, Any]] = {}
            final_stops = 0

            for _mtime, path in candidates:
                key = str(path.resolve())
                saved = self._known_files.get(key)
                res = _poll_pi_file_single_fd(path, saved=saved, start_threshold=self._watch_started_at)
                if res.action in ("noop", "defer"):
                    continue
                if res.action == "seed_eof":
                    updates[key] = {
                        "inode": res.inode,
                        "offset": res.new_offset,
                        "last_id": res.last_id,
                        "last_ts": res.last_ts,
                        "last_line_start": res.last_line_start,
                        "last_line_hash": res.last_line_hash,
                    }
                    continue
                if res.action == "jumped_to_eof":
                    updates[key] = {
                        "inode": res.inode,
                        "offset": res.new_offset,
                        "last_id": res.last_id,
                        "last_ts": res.last_ts,
                        "last_line_start": res.last_line_start,
                        "last_line_hash": res.last_line_hash,
                    }
                    replies.append("[pi] Session file rotated/truncated; jumped to end to avoid replaying history.")
                    continue

                new_last_id = res.last_id
                new_last_ts = res.last_ts
                for raw in res.raw_lines:
                    try:
                        entry = json.loads(raw.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    eid = entry.get("id")
                    ets = entry.get("timestamp")
                    if isinstance(eid, str) and eid:
                        new_last_id = eid
                    if isinstance(ets, str) and ets:
                        new_last_ts = ets
                    txt = PiAdapter._extract_assistant_text(entry)
                    if txt:
                        replies.append(txt)
                        msg = entry.get("message")
                        stop_reason = msg.get("stopReason") if isinstance(msg, dict) else None
                        if stop_reason != "toolUse":
                            final_stops += 1

                updates[key] = {
                    "inode": res.inode,
                    "offset": res.new_offset,
                    "last_id": new_last_id,
                    "last_ts": new_last_ts,
                    "last_line_start": res.last_line_start,
                    "last_line_hash": res.last_line_hash,
                }

            if not updates and not replies:
                return PollBatch([], lambda: None)

            committed = False

            def _commit() -> None:
                nonlocal committed
                with self._lock:
                    if committed or self._reset_epoch != reset_epoch:
                        return
                    committed = True
                    self._known_files.update(updates)
                    if final_stops > 0:
                        consumed = min(final_stops, pending_at_poll)
                        self._pending_inputs = max(0, self._pending_inputs - consumed)
                        if self._pending_inputs > 0:
                            self._deadline = self._clock() + self.max_wait_s
                            self._awaiting = True
                        else:
                            self._awaiting = False

            return PollBatch(replies, _commit)


class TmuxIdleAdapter(ReplyAdapter):
    """
    Thread-safe universal adapter for Codex, OpenCode, Claude Code, Aider, or any TUI in tmux.
    After user input is forwarded, watches `capture-pane` scrollback until output changes and
    remains stable for `settle_s` seconds (or expires after `max_wait_s`), emitting only new non-echo lines.
    """

    name = "tmux"

    def __init__(
        self,
        *,
        target: str,
        settle_s: float = 3.5,
        max_wait_s: float = 600.0,
        followup_window_s: float = 90.0,
        max_capture_lines: int = 800,
        capture_fn: Callable[[str], str] | None = None,
        capture_lines_fn: Callable[[str], tuple[list[str], bool]] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.target = target
        self.settle_s = settle_s
        self.max_wait_s = max_wait_s
        self.followup_window_s = max(0.0, float(followup_window_s))
        self.max_capture_lines = max(20, int(max_capture_lines))
        self._capture_fn = capture_fn
        self._capture_lines_fn = capture_lines_fn
        self._clock = clock_fn or time.monotonic
        self._lock = threading.Lock()
        self._reset_gen = 0
        self._input_gen = 0
        self._baseline: list[str] = []
        self._baseline_history_size: int | None = None
        self._last_seen: list[str] = []
        self._sent_prompt_groups: list[list[str]] = []
        self._pending_inputs = 0
        self._delivered_since_last_input = False
        self._in_followup = False
        self._followup_deadline = 0.0
        self._started_wait_at = 0.0
        self._deadline = 0.0
        self._last_change_at = 0.0
        self._awaiting_reply = False

    def _capture_snapshot_with_history(self, target: str) -> tuple[list[str], bool, int | None]:
        if self._capture_lines_fn is not None:
            lines, truncated = self._capture_lines_fn(target)
            return lines, truncated, None
        if self._capture_fn is not None:
            return self._capture_fn(target).splitlines(), False, None
        if capture_pane_lines is _DEFAULT_CAPTURE_PANE_LINES:
            return _capture_pane_lines_with_history(target, max_lines=self.max_capture_lines)
        lines, truncated = capture_pane_lines(target, max_lines=self.max_capture_lines)
        return lines, truncated, None

    def _capture_snapshot(self, target: str) -> tuple[list[str], bool]:
        lines, truncated, _history_size = self._capture_snapshot_with_history(target)
        return lines, truncated

    @staticmethod
    def _normalize_prompt_lines(sent_text: str | None) -> list[str]:
        if not isinstance(sent_text, str):
            return []
        cleaned = sanitize_paste_text(sent_text)
        return [ln.strip() for ln in cleaned.splitlines() if ln.strip()]

    def initialize(self) -> None:
        try:
            snap_lines, _, snap_hsize = self._capture_snapshot_with_history(self.target)
        except Exception:
            snap_lines = []
            snap_hsize = None
        with self._lock:
            self._reset_gen += 1
            self._input_gen += 1
            self._baseline = snap_lines
            self._baseline_history_size = snap_hsize
            self._last_seen = snap_lines
            self._sent_prompt_groups.clear()
            self._pending_inputs = 0
            self._delivered_since_last_input = False
            self._in_followup = False
            self._followup_deadline = 0.0
            self._deadline = 0.0
            self._awaiting_reply = False

    def notify_user_input(self, sent_text: str | None = None) -> None:
        prompt_lines = self._normalize_prompt_lines(sent_text)
        now = self._clock()
        with self._lock:
            if self._awaiting_reply:
                # Rapid 2nd message or input during follow-up: preserve baseline & _reset_gen so any
                # in-flight commit still advances cleanly and undelivered output is never discarded!
                self._input_gen += 1
                self._sent_prompt_groups.append(prompt_lines)
                self._pending_inputs += 1
                self._delivered_since_last_input = False
                self._in_followup = False
                self._followup_deadline = 0.0
                self._started_wait_at = now
                self._deadline = now + self.max_wait_s
                self._last_change_at = now
                return

        try:
            snap_lines, _, snap_hsize = self._capture_snapshot_with_history(self.target)
        except Exception:
            snap_lines = []
            snap_hsize = None
        now = self._clock()
        with self._lock:
            self._input_gen += 1
            if self._awaiting_reply:
                self._sent_prompt_groups.append(prompt_lines)
                self._pending_inputs += 1
                self._delivered_since_last_input = False
                self._in_followup = False
                self._followup_deadline = 0.0
                self._started_wait_at = now
                self._deadline = now + self.max_wait_s
                self._last_change_at = now
                return
            self._reset_gen += 1
            self._baseline = snap_lines
            self._baseline_history_size = snap_hsize
            self._last_seen = snap_lines
            self._sent_prompt_groups = [prompt_lines]
            self._pending_inputs = 1
            self._delivered_since_last_input = False
            self._in_followup = False
            self._followup_deadline = 0.0
            self._started_wait_at = now
            self._deadline = now + self.max_wait_s
            self._last_change_at = now
            self._awaiting_reply = True

    def cancel_user_input(self) -> None:
        with self._lock:
            self._input_gen += 1
            if self._pending_inputs > 1:
                self._pending_inputs -= 1
                if self._sent_prompt_groups:
                    self._sent_prompt_groups.pop()
                return
            self._reset_gen += 1
            self._pending_inputs = 0
            self._delivered_since_last_input = False
            self._in_followup = False
            self._followup_deadline = 0.0
            self._deadline = 0.0
            self._sent_prompt_groups.clear()
            self._awaiting_reply = False

    @property
    def awaiting(self) -> bool:
        with self._lock:
            return self._awaiting_reply

    @staticmethod
    def _strip_echo_prefix(line: str) -> tuple[str, bool]:
        """Strip an optional leading prompt marker (`> `, `$ `, `❯ `, `│ `, shell prompt) and report if stripped."""
        stripped = line.strip()
        if not stripped:
            return "", False
        no_prefix = _ECHO_PREFIX_RE.sub("", stripped)
        if no_prefix != stripped:
            return no_prefix, True
        no_shell_prefix = _SHELL_PROMPT_PREFIX_RE.sub("", stripped)
        if no_shell_prefix != stripped:
            return no_shell_prefix, True
        return stripped, False

    @staticmethod
    def _classify_prompt_echo(line: str, prompt_line: str) -> str | None:
        """Return `'bare'`, `'prefixed'`, or `None` depending on how `line` echoes `prompt_line`."""
        stripped = line.strip()
        if not stripped or not prompt_line:
            return None
        if stripped == prompt_line:
            return "bare"
        no_prefix = _ECHO_PREFIX_RE.sub("", stripped)
        if no_prefix == prompt_line:
            return "prefixed"
        no_shell_prefix = _SHELL_PROMPT_PREFIX_RE.sub("", stripped)
        if no_shell_prefix == prompt_line:
            return "prefixed"
        return None

    @classmethod
    def _match_wrapped_prompt_span(
        cls,
        lines: list[str],
        start_idx: int,
        candidates: list[str],
    ) -> tuple[int, int] | None:
        """
        Check if `lines[start_idx : end_idx]` (spanning >= 2 lines) is a wrapped multi-line echo
        of one of `candidates`. Returns `(candidate_idx, end_idx)` or `None`.
        """
        first_body, _ = cls._strip_echo_prefix(lines[start_idx])
        first_nows = "".join(first_body.split())
        if not first_nows:
            return None
        max_end = len(lines)
        for cand_idx, prompt_line in enumerate(candidates):
            target_ws = " ".join(prompt_line.split())
            target_nows = "".join(prompt_line.split())
            if not target_nows or len(first_nows) >= len(target_nows) or not target_nows.startswith(first_nows):
                continue
            acc_parts = [first_body]
            acc_nows = first_nows
            for j in range(start_idx + 1, max_end):
                cont_body, _ = cls._strip_echo_prefix(lines[j])
                cont_nows = "".join(cont_body.split())
                if not cont_nows:
                    break
                acc_parts.append(cont_body)
                acc_nows += cont_nows
                if acc_nows == target_nows:
                    if " ".join(acc_parts) == target_ws or len(target_nows) >= 4:
                        return cand_idx, j + 1
                    break
                if not target_nows.startswith(acc_nows):
                    break
        return None

    @staticmethod
    def _looks_like_status_chrome(line: str) -> bool:
        stripped = line.strip()
        return bool(stripped) and len(stripped) <= 120 and bool(_STATUS_CHROME_RE.search(stripped))

    @classmethod
    def _consume_echo_at(
        cls,
        lines: list[str],
        start: int,
        sent_prompts: list[str],
        *,
        allow_bare_wrapped: bool = True,
    ) -> tuple[int, bool]:
        remaining_bare = list(sent_prompts)
        remaining_prefixed = list(sent_prompts)
        i = start
        had_prefixed = False
        while i < len(lines) and (remaining_bare or remaining_prefixed):
            line = lines[i]

            matched_pref_idx: int | None = None
            for idx, prompt_line in enumerate(remaining_prefixed):
                if cls._classify_prompt_echo(line, prompt_line) == "prefixed":
                    matched_pref_idx = idx
                    break
            if matched_pref_idx is not None:
                matched_prompt = remaining_prefixed.pop(matched_pref_idx)
                if matched_prompt in remaining_bare:
                    remaining_bare.remove(matched_prompt)
                had_prefixed = True
                i += 1
                continue

            matched_bare_idx: int | None = None
            for idx, prompt_line in enumerate(remaining_bare):
                if cls._classify_prompt_echo(line, prompt_line) == "bare":
                    matched_bare_idx = idx
                    break
            if matched_bare_idx is not None:
                remaining_bare.pop(matched_bare_idx)
                i += 1
                continue

            # Check for multi-line wrapped prompt echoes (e.g. narrow tmux panes or TUI input boxes)
            if i + 1 < len(lines):
                _, had_prefix = cls._strip_echo_prefix(line)
                if had_prefix and remaining_prefixed:
                    wrapped = cls._match_wrapped_prompt_span(lines, i, remaining_prefixed)
                    if wrapped is not None:
                        cidx, end_idx = wrapped
                        matched_prompt = remaining_prefixed.pop(cidx)
                        if matched_prompt in remaining_bare:
                            remaining_bare.remove(matched_prompt)
                        had_prefixed = True
                        i = end_idx
                        continue
                elif allow_bare_wrapped and not had_prefix and remaining_bare:
                    wrapped = cls._match_wrapped_prompt_span(lines, i, remaining_bare)
                    if wrapped is not None:
                        cidx, end_idx = wrapped
                        remaining_bare.pop(cidx)
                        i = end_idx
                        continue

            # Strip echoes from the leading prefix only so legitimate answer lines are never removed.
            break
        return i, had_prefixed

    @classmethod
    def _filter_echoed_prompts(cls, lines: list[str], sent_prompts: list[str]) -> list[str]:
        if not sent_prompts or not lines:
            return lines
        end_at_zero, _ = cls._consume_echo_at(lines, 0, sent_prompts, allow_bare_wrapped=True)
        if end_at_zero > 0:
            return lines[end_at_zero:]

        # Leading-prefix pass did not match at line 0: check if 1..4 leading lines
        # (e.g. changed status chrome or late prior output) precede the echoed prompt.
        max_scan = min(len(lines), 5)
        for k in range(1, max_scan):
            prefix = lines[:k]
            end_k, had_prefixed = cls._consume_echo_at(lines, k, sent_prompts, allow_bare_wrapped=False)
            if end_k <= k:
                continue
            if end_k == len(lines):
                # Only short status/chrome lines + echoed prompt so far, zero answer lines after it.
                if all(len(ln.strip()) <= 120 for ln in prefix) and (had_prefixed or k <= 3):
                    return []
            elif k <= 3 and (had_prefixed or all(cls._looks_like_status_chrome(ln) for ln in prefix)):
                # Real output follows the echoed prompt: strip ONLY the echo span `lines[k:end_k]`
                # and preserve `lines[:k]` so late output before a follow-up prompt is never lost.
                return lines[:k] + lines[end_k:]
        return lines

    @staticmethod
    def _is_status_only_update(old_lines: list[str], new_lines: list[str]) -> bool:
        """
        Return True when `new_lines` differs from `old_lines` solely by in-place counter/spinner
        ticks on existing lines (no inserted lines, no non-empty deleted lines, and every 1-for-1
        replaced line matches after stripping digits, spinner glyphs, and whitespace).
        """
        if old_lines == new_lines:
            return True
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            if tag == "insert":
                return False
            if tag == "delete":
                if any(ln.strip() for ln in old_lines[i1:i2]):
                    return False
                continue
            if tag == "replace":
                if (i2 - i1) != (j2 - j1):
                    return False
                for old_ln, new_ln in zip(old_lines[i1:i2], new_lines[j1:j2], strict=True):
                    old_skel = _STATUS_SKELETON_STRIP_RE.sub("", old_ln)
                    new_skel = _STATUS_SKELETON_STRIP_RE.sub("", new_ln)
                    if old_skel != new_skel:
                        return False
                    if not old_skel and (old_ln.strip() or new_ln.strip()):
                        return False
        return True

    @classmethod
    def _diff_new_lines_list(
        cls,
        old_lines: list[str],
        new_lines: list[str],
        *,
        sent_prompts: list[str] | None = None,
        history_truncated: bool = False,
        history_grew: bool = False,
    ) -> str:
        """
        Extract only newly added/changed non-echo lines using SequenceMatcher so TUI panes with
        fixed bottom status bars do not dump unchanged scrolled history. Prepends a truncation
        notice whenever earlier output scrolled beyond the capture or tmux history buffer.
        """
        if new_lines == old_lines:
            return ""
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        added: list[str] = []
        first_added_j: int | None = None
        has_matched_before_added = False

        for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal" and j2 > j1:
                if first_added_j is None and any(ln.strip() for ln in new_lines[j1:j2]):
                    has_matched_before_added = True
            elif tag in ("insert", "replace"):
                for j_idx in range(j1, j2):
                    line = new_lines[j_idx]
                    stripped = line.strip()
                    # Skip blank lines, bare prompt glyphs, and pure box-drawing dividers
                    if not stripped or stripped in _BARE_PROMPT_GLYPHS or all(ch in "─━═-_" for ch in stripped):
                        continue
                    if first_added_j is None:
                        first_added_j = j_idx
                    added.append(line)

        filtered = cls._filter_echoed_prompts(added, sent_prompts or [])
        if not filtered:
            return ""

        body = "\n".join(filtered)
        if not body.strip():
            return ""

        has_old_anchor = any(
            ln.strip() and ln.strip() not in _BARE_PROMPT_GLYPHS and not all(ch in "─━═-_" for ch in ln.strip())
            for ln in old_lines
        )
        if (history_truncated or (history_grew and has_old_anchor)) and not has_matched_before_added:
            return f"[showing last {len(filtered)} lines, earlier output omitted]\n{body}"
        return body

    @classmethod
    def _diff_new_lines(cls, old: str, new: str) -> str:
        """Backwards-compatible string wrapper around `_diff_new_lines_list`."""
        return cls._diff_new_lines_list(old.splitlines(), new.splitlines())

    def _timeout_notice(self) -> str:
        mins = max(1, round(self.max_wait_s / 60.0))
        return f"No reply from {self.target} after {mins} min — use /peek {self.target}"

    def _disarm_locked(self) -> None:
        self._reset_gen += 1
        self._pending_inputs = 0
        self._delivered_since_last_input = False
        self._in_followup = False
        self._followup_deadline = 0.0
        self._deadline = 0.0
        self._sent_prompt_groups.clear()
        self._awaiting_reply = False

    def poll_batch(self) -> PollBatch:
        with self._lock:
            if not self._awaiting_reply:
                return PollBatch([], lambda: None)
            reset_gen = self._reset_gen
            input_gen = self._input_gen
            in_followup_at_start = self._in_followup
            target = self.target
        try:
            snap_lines, history_truncated, snap_hsize = self._capture_snapshot_with_history(target)
        except TmuxError as exc:
            if exc.kind == "not_found":
                replies_gone = (
                    [] if in_followup_at_start else [f"Pane {target} disappeared while waiting for a reply — use /ls"]
                )

                def _commit_gone() -> None:
                    with self._lock:
                        if self._reset_gen != reset_gen or self._input_gen != input_gen:
                            return
                        self._disarm_locked()

                return PollBatch(replies_gone, _commit_gone)
            now = self._clock()
            with self._lock:
                if (
                    self._reset_gen == reset_gen
                    and self._input_gen == input_gen
                    and self._awaiting_reply
                    and (now >= self._deadline or (self._in_followup and now >= self._followup_deadline))
                ):
                    delivered_already = self._delivered_since_last_input or self._in_followup
                    replies_out = [] if delivered_already else [self._timeout_notice()]

                    def _commit_err_timeout() -> None:
                        with self._lock:
                            if self._reset_gen != reset_gen or self._input_gen != input_gen:
                                return
                            self._disarm_locked()

                    return PollBatch(replies_out, _commit_err_timeout)
            return PollBatch([], lambda: None)
        except Exception:
            return PollBatch([], lambda: None)

        now = self._clock()
        with self._lock:
            if self._reset_gen != reset_gen or not self._awaiting_reply:
                return PollBatch([], lambda: None)
            if (self._in_followup and now >= self._followup_deadline) or now >= self._deadline:
                cur_input_gen = self._input_gen
                delivered_already = self._delivered_since_last_input or self._in_followup
                replies_out: list[str]
                if (
                    self._in_followup
                    and snap_lines != self._baseline
                    and not self._is_status_only_update(self._baseline, snap_lines)
                ):
                    flat_prompts = [ln for grp in self._sent_prompt_groups for ln in grp]
                    history_grew = (
                        snap_hsize is not None
                        and self._baseline_history_size is not None
                        and snap_hsize > self._baseline_history_size
                    )
                    pending_diff = self._diff_new_lines_list(
                        self._baseline,
                        snap_lines,
                        sent_prompts=flat_prompts,
                        history_truncated=history_truncated,
                        history_grew=history_grew,
                    )
                    replies_out = [pending_diff] if pending_diff else []
                else:
                    replies_out = [] if delivered_already else [self._timeout_notice()]

                def _commit_timeout() -> None:
                    with self._lock:
                        if self._reset_gen != reset_gen:
                            return
                        if replies_out:
                            self._baseline = snap_lines
                            self._baseline_history_size = snap_hsize
                            self._last_seen = snap_lines
                        if self._input_gen != cur_input_gen:
                            return
                        self._disarm_locked()

                return PollBatch(replies_out, _commit_timeout)
            if (
                self._in_followup
                and snap_lines != self._baseline
                and self._is_status_only_update(self._baseline, snap_lines)
            ):
                self._baseline = snap_lines
                self._baseline_history_size = snap_hsize
                self._last_seen = snap_lines
                return PollBatch([], lambda: None)
            if snap_lines != self._last_seen:
                if self._in_followup and self._is_status_only_update(self._last_seen, snap_lines):
                    # Substantive output is already pending vs baseline; only a clock/counter/spinner
                    # ticked on an existing line, so keep _last_change_at intact so output settles!
                    self._last_seen = snap_lines
                else:
                    self._last_seen = snap_lines
                    self._last_change_at = now
                    return PollBatch([], lambda: None)
            if snap_lines != self._baseline and (now - self._last_change_at) >= self.settle_s:
                flat_prompts = [ln for grp in self._sent_prompt_groups for ln in grp]
                history_grew = (
                    snap_hsize is not None
                    and self._baseline_history_size is not None
                    and snap_hsize > self._baseline_history_size
                )
                diff = self._diff_new_lines_list(
                    self._baseline,
                    snap_lines,
                    sent_prompts=flat_prompts,
                    history_truncated=history_truncated,
                    history_grew=history_grew,
                )
                if not diff:
                    # Only echoed prompt (or dividers/status chrome) appeared so far — stay awaiting!
                    return PollBatch([], lambda: None)

                input_gen_at_poll = self._input_gen
                was_followup = self._in_followup
                committed = False

                def _commit() -> None:
                    nonlocal committed
                    with self._lock:
                        if committed or self._reset_gen != reset_gen:
                            return
                        committed = True
                        self._baseline = snap_lines
                        self._baseline_history_size = snap_hsize
                        self._last_seen = snap_lines
                        if not was_followup:
                            self._pending_inputs = max(0, self._pending_inputs - 1)
                        now_commit = self._clock()
                        if self._pending_inputs > 0:
                            if len(self._sent_prompt_groups) > self._pending_inputs:
                                self._sent_prompt_groups = self._sent_prompt_groups[-self._pending_inputs :]
                            if self._input_gen == input_gen_at_poll:
                                self._delivered_since_last_input = True
                            self._in_followup = False
                            self._followup_deadline = 0.0
                            self._started_wait_at = now_commit
                            self._deadline = now_commit + self.max_wait_s
                            self._last_change_at = now_commit
                            self._awaiting_reply = True
                        else:
                            self._sent_prompt_groups.clear()
                            if self.followup_window_s > 0.0 and now_commit < self._deadline:
                                self._delivered_since_last_input = True
                                self._in_followup = True
                                self._followup_deadline = min(
                                    now_commit + self.followup_window_s,
                                    self._deadline,
                                )
                                self._last_change_at = now_commit
                                self._awaiting_reply = True
                            else:
                                self._delivered_since_last_input = False
                                self._in_followup = False
                                self._followup_deadline = 0.0
                                self._deadline = 0.0
                                self._awaiting_reply = False

                return PollBatch([diff], _commit)
        return PollBatch([], lambda: None)

    def status_summary(self) -> str:
        with self._lock:
            if self._in_followup:
                return f"adapter=tmux target={self.target} awaiting=followup"
            return f"adapter=tmux target={self.target} awaiting={self._awaiting_reply}"
