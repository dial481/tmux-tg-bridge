"""Disk-backed two-way attachment storage, quota enforcement, and symlink-safe I/O."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

MIB = 1024 * 1024
CHUNK_SIZE = 64 * 1024

DEFAULT_MAX_IN_MB = 16
HARD_MAX_IN_MB = 20
HARD_MAX_IN_BYTES = HARD_MAX_IN_MB * MIB

DEFAULT_MAX_OUT_MB = 32
HARD_MAX_OUT_MB = 50
HARD_MAX_OUT_BYTES = HARD_MAX_OUT_MB * MIB

DEFAULT_MAX_INBOX_MB = 128
HARD_MAX_INBOX_MB = 2048
DEFAULT_MAX_INBOX_FILES = 64
DEFAULT_MAX_OUTBOX_MB = 128
DEFAULT_MAX_OUTBOX_FILES = 64
DEFAULT_MIN_FREE_MB = 2048
DEFAULT_ATTACHMENT_TTL_HOURS = 24
DEFAULT_ATTACHMENT_TTL_S = DEFAULT_ATTACHMENT_TTL_HOURS * 3600
STALE_PART_MAX_AGE_S = 3600

MAX_AUTO_SEND_FILES = 4
MAX_TELEGRAM_PHOTO_BYTES = 10 * MIB
INLINE_PHOTO_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})

# Strict ASCII basename for flat outbox/ reads (no slashes, no leading dot/dash, no "..", no ".part").
OUTBOX_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
# Standalone column-zero directive line (CRLF normalized before matching; trailing ASCII spaces only).
SEND_FILE_DIRECTIVE_RE = re.compile(r"^\[\[send_file:([A-Za-z0-9][A-Za-z0-9_.-]{0,127})\]\][ ]*\Z")
# CommonMark fenced code block openers/closers (up to 3 leading spaces, >=3 backticks or tildes).
FENCE_BACKTICK_OPEN_RE = re.compile(r"^ {0,3}(`{3,})[^`\n]*\Z")
FENCE_TILDE_OPEN_RE = re.compile(r"^ {0,3}(~{3,})[^\n]*\Z")
EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")

SAFE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".json",
        ".csv",
        ".tsv",
        ".yaml",
        ".yml",
        ".xml",
        ".html",
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".mp3",
        ".ogg",
        ".oga",
        ".wav",
        ".m4a",
        ".mp4",
        ".mov",
        ".webm",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".log",
        ".py",
        ".ts",
        ".js",
        ".sh",
        ".patch",
        ".diff",
    }
)

MIME_EXTENSION_MAP: dict[str, str] = {
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "application/x-yaml": ".yaml",
    "text/yaml": ".yaml",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "text/html": ".html",
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "application/zip": ".zip",
    "application/x-tar": ".tar",
    "application/gzip": ".gz",
}


class AttachmentError(RuntimeError):
    """User-facing error raised when an attachment violates policy, quota, or safety checks."""


class AttachmentCancelledError(AttachmentError):
    """Raised when an attachment transfer is cancelled cooperatively by shutdown."""


@dataclass(frozen=True)
class SavedAttachment:
    kind: str
    filename: str
    path: Path
    size_bytes: int


@dataclass(frozen=True)
class StagedOutboxFile:
    name: str
    size_bytes: int
    fileobj: BinaryIO


@dataclass(frozen=True)
class FileEntry:
    name: str
    size_bytes: int
    ctime: float
    is_partial: bool = False

    @property
    def mtime(self) -> float:
        """Backwards-compatible alias for arrival-time `ctime`."""
        return self.ctime


@dataclass(frozen=True)
class CleanupResult:
    files_removed: int
    bytes_reclaimed: int


@dataclass(frozen=True)
class AttachmentStatus:
    inbox_files: int
    inbox_bytes: int
    max_inbox_bytes: int
    max_inbox_files: int
    outbox_files: int
    outbox_bytes: int
    max_outbox_bytes: int
    max_outbox_files: int
    free_bytes: int
    min_free_bytes: int
    max_in_bytes: int
    max_out_bytes: int
    ttl_s: int


def format_bytes(size: int) -> str:
    """Format a byte count into a compact human-readable binary unit string."""
    val = float(max(0, size))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(size)} B"


def format_age(seconds: float) -> str:
    """Format an elapsed duration in seconds into a compact human-readable age."""
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def validate_outbox_filename(filename: str) -> str:
    """Validate a flat ASCII basename for `outbox/` access (rejects paths, `..`, and `.part`)."""
    if not isinstance(filename, str):
        raise AttachmentError("Invalid outbox filename")
    if ".." in filename or filename.lower().endswith(".part") or not OUTBOX_FILENAME_RE.match(filename):
        raise AttachmentError(
            f"Invalid outbox filename {filename!r} (must be a flat ASCII basename without paths, '..', or '.part')"
        )
    return filename


def extract_send_file_directives(
    raw_text: str,
    *,
    max_files: int = MAX_AUTO_SEND_FILES,
) -> tuple[str, list[str], list[str]]:
    """
    Parse standalone column-zero `[[send_file:<filename>]]` directives from raw reply text
    outside backtick/tilde fenced code blocks.

    Returns `(cleaned_text, filenames, warnings)`:
    - Tracks 3+ backtick/tilde fences (up to 3 leading spaces, optional info string, matching
      closing char with length >= opener; unclosed fences suppress through EOF).
    - Validates names with `validate_outbox_filename()` (invalid names stay literal).
    - Deduplicates preserving encounter order and caps accepted files at `max_files`
      (stripping overflow directives and recording a warning).
    """
    if max_files < 1:
        raise ValueError("max_files must be >= 1")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    kept_lines: list[str] = []
    filenames: list[str] = []
    seen: set[str] = set()
    warnings: list[str] = []
    overflow_count = 0
    stripped_any = False

    fence_char: str | None = None
    fence_len = 0

    for line in lines:
        if fence_char is not None:
            kept_lines.append(line)
            if re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\Z", line):
                fence_char = None
                fence_len = 0
            continue

        bt_open = FENCE_BACKTICK_OPEN_RE.match(line)
        if bt_open:
            fence_char = "`"
            fence_len = len(bt_open.group(1))
            kept_lines.append(line)
            continue

        tl_open = FENCE_TILDE_OPEN_RE.match(line)
        if tl_open:
            fence_char = "~"
            fence_len = len(tl_open.group(1))
            kept_lines.append(line)
            continue

        match = SEND_FILE_DIRECTIVE_RE.match(line)
        if match:
            candidate = match.group(1)
            try:
                validated = validate_outbox_filename(candidate)
            except AttachmentError:
                kept_lines.append(line)
                continue
            stripped_any = True
            if validated in seen:
                continue
            if len(filenames) >= max_files:
                overflow_count += 1
                continue
            seen.add(validated)
            filenames.append(validated)
            continue

        kept_lines.append(line)

    if overflow_count > 0:
        warnings.append(
            f"Skipped {overflow_count} extra auto-send directive(s) (limit is {max_files} files per reply)."
        )

    if not stripped_any:
        return raw_text, filenames, warnings

    joined = "\n".join(kept_lines)
    cleaned = EXCESS_BLANK_LINES_RE.sub("\n\n", joined).strip()
    return cleaned, filenames, warnings


def is_inline_photo(name: str, fileobj: BinaryIO, size_bytes: int) -> bool:
    """
    Return True only when an open seekable outbox file is eligible for Telegram `sendPhoto`:
    - Extension in `{.png, .jpg, .jpeg, .webp}`
    - `0 < size_bytes <= 10 MiB`
    - Leading 12 magic bytes match the declared image format (PNG / JPEG / WebP)
    Always rewinds `fileobj` to offset 0 before returning.
    """
    if not isinstance(name, str) or not (0 < size_bytes <= MAX_TELEGRAM_PHOTO_BYTES):
        return False
    _, ext = os.path.splitext(name)
    low_ext = ext.lower()
    if low_ext not in INLINE_PHOTO_EXTENSIONS:
        return False
    try:
        if not fileobj.seekable():
            return False
        fileobj.seek(0)
        header = fileobj.read(12)
    except OSError:
        return False
    finally:
        try:
            fileobj.seek(0)
        except OSError:
            pass

    if low_ext == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if low_ext in (".jpg", ".jpeg"):
        return header.startswith(b"\xff\xd8\xff")
    if low_ext == ".webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    return False


def pick_safe_extension(
    *,
    file_name: str | None = None,
    file_path: str | None = None,
    mime_type: str | None = None,
) -> str:
    """Select an allowlisted lowercase extension or fall back to `.bin`."""
    if isinstance(file_name, str) and file_name.strip():
        _, ext = os.path.splitext(file_name.strip())
        low = ext.lower()
        if low:
            return low if low in SAFE_EXTENSIONS else ".bin"

    if isinstance(file_path, str) and file_path.strip():
        _, ext = os.path.splitext(file_path.strip())
        low = ext.lower()
        if low in SAFE_EXTENSIONS:
            return low

    if isinstance(mime_type, str) and mime_type.strip():
        base_mime = mime_type.split(";", 1)[0].strip().lower()
        mapped = MIME_EXTENSION_MAP.get(base_mime)
        if mapped and mapped in SAFE_EXTENSIONS:
            return mapped

    return ".bin"


def generate_inbox_filename(ext: str, *, now: float | None = None) -> str:
    """Generate a collision-resistant bridge-owned filename with an allowlisted extension."""
    safe_ext = ext.lower() if isinstance(ext, str) and ext.lower() in SAFE_EXTENSIONS else ".bin"
    ts = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{ts}_{secrets.token_hex(8)}{safe_ext}"


class AttachmentStore:
    """
    Disk-backed attachment manager for `<state_dir>/inbox` and `<state_dir>/outbox`.

    Enforces:
    - Single concurrent transfer via `threading.Lock`
    - Hard per-file, aggregate inbox, file-count, TTL, and `statvfs` free-space guards
    - Exclusive `O_CREAT | O_EXCL | O_NOFOLLOW` `0600` `.part` streaming + atomic rename
    - Pinned `dir_fd` + `O_NOFOLLOW | O_NONBLOCK` + `fstat()` verification for `outbox/` reads
    """

    def __init__(
        self,
        state_dir: Path,
        *,
        max_in_bytes: int = DEFAULT_MAX_IN_MB * MIB,
        max_out_bytes: int = DEFAULT_MAX_OUT_MB * MIB,
        max_inbox_bytes: int = DEFAULT_MAX_INBOX_MB * MIB,
        max_inbox_files: int = DEFAULT_MAX_INBOX_FILES,
        max_outbox_bytes: int = DEFAULT_MAX_OUTBOX_MB * MIB,
        max_outbox_files: int = DEFAULT_MAX_OUTBOX_FILES,
        min_free_bytes: int = DEFAULT_MIN_FREE_MB * MIB,
        ttl_s: int = DEFAULT_ATTACHMENT_TTL_S,
        statvfs_fn: Callable[[Path], os.statvfs_result] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        if not (1 <= max_in_bytes <= HARD_MAX_IN_BYTES):
            raise ValueError(f"max_in_bytes must be between 1 and {HARD_MAX_IN_BYTES} (got {max_in_bytes})")
        if not (1 <= max_out_bytes <= HARD_MAX_OUT_BYTES):
            raise ValueError(f"max_out_bytes must be between 1 and {HARD_MAX_OUT_BYTES} (got {max_out_bytes})")
        if max_inbox_bytes < 1:
            raise ValueError(f"max_inbox_bytes must be >= 1 (got {max_inbox_bytes})")
        if max_inbox_files < 1:
            raise ValueError(f"max_inbox_files must be >= 1 (got {max_inbox_files})")
        if max_outbox_bytes < 1:
            raise ValueError(f"max_outbox_bytes must be >= 1 (got {max_outbox_bytes})")
        if max_outbox_files < 1:
            raise ValueError(f"max_outbox_files must be >= 1 (got {max_outbox_files})")
        if min_free_bytes < 0:
            raise ValueError(f"min_free_bytes must be >= 0 (got {min_free_bytes})")
        if ttl_s <= 0:
            raise ValueError(f"ttl_s must be > 0 (got {ttl_s})")

        self.state_dir = state_dir
        self.inbox_dir = state_dir / "inbox"
        self.outbox_dir = state_dir / "outbox"
        self.max_in_bytes = max_in_bytes
        self.max_out_bytes = max_out_bytes
        self.max_inbox_bytes = max_inbox_bytes
        self.max_inbox_files = max_inbox_files
        self.max_outbox_bytes = max_outbox_bytes
        self.max_outbox_files = max_outbox_files
        self.min_free_bytes = min_free_bytes
        self.ttl_s = ttl_s
        self._statvfs_fn = statvfs_fn
        self._clock_fn = clock_fn or time.time
        self._transfer_lock = threading.Lock()

    def _free_bytes(self, target_dir: Path) -> int:
        statvfs = self._statvfs_fn or os.statvfs
        probe = target_dir
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        vfs = statvfs(probe)
        return int(vfs.f_bavail * vfs.f_frsize)

    def _open_pinned_dir(self, path: Path, *, create: bool) -> int:
        if create:
            if path.is_symlink():
                raise AttachmentError(f"Refusing symlinked attachment directory: {path}")
            self.state_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.state_dir, 0o700)
            except OSError:
                pass
            path.mkdir(mode=0o700, exist_ok=True)

        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            dir_fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP or (exc.errno == errno.ENOTDIR and path.is_symlink()):
                raise AttachmentError(f"Refusing symlinked attachment directory: {path}") from None
            if exc.errno == errno.ENOTDIR:
                raise AttachmentError(f"Attachment path is not a directory: {path}") from None
            if exc.errno == errno.ENOENT:
                raise AttachmentError(f"Attachment directory not found: {path}") from None
            raise AttachmentError(f"Cannot open attachment directory {path}: {exc.strerror or exc}") from None

        try:
            st = os.fstat(dir_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise AttachmentError(f"Attachment path is not a directory: {path}")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise AttachmentError(f"Attachment directory is not owned by current user: {path}")
            if create:
                try:
                    os.fchmod(dir_fd, 0o700)
                    st = os.fstat(dir_fd)
                except OSError:
                    pass
            if (st.st_mode & 0o022) != 0:
                raise AttachmentError(
                    f"Attachment directory has overly permissive mode {oct(st.st_mode & 0o777)}: {path}"
                )
        except Exception:
            os.close(dir_fd)
            raise
        return dir_fd

    def _scan_dir_fd(self, dir_fd: int) -> list[FileEntry]:
        entries: list[FileEntry] = []
        try:
            names = os.listdir(dir_fd)
        except OSError:
            return entries
        for name in names:
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            # Use st_ctime (inode status-change time) rather than st_mtime for arrival-time
            # expiry and eviction: `mv` and `cp -p` update ctime on POSIX while preserving
            # old mtimes, preventing moved/copied files from expiring immediately.
            entries.append(
                FileEntry(
                    name=name,
                    size_bytes=st.st_size,
                    ctime=st.st_ctime,
                    is_partial=name.endswith(".part"),
                )
            )
        return entries

    def _unlink_entry(self, dir_fd: int, entry: FileEntry) -> tuple[int, int]:
        try:
            os.unlink(entry.name, dir_fd=dir_fd)
            return (1, entry.size_bytes)
        except FileNotFoundError:
            return (0, 0)
        except OSError:
            return (0, 0)

    def _prune_expired_dir_fd(
        self,
        dir_fd: int,
        *,
        now: float,
        remove_partials: bool = False,
        remove_stale_partials: bool = True,
    ) -> CleanupResult:
        removed = 0
        reclaimed = 0
        part_ttl_s = min(self.ttl_s, STALE_PART_MAX_AGE_S)
        for entry in self._scan_dir_fd(dir_fd):
            if entry.is_partial:
                should_remove = remove_partials or (remove_stale_partials and (now - entry.ctime >= part_ttl_s))
            else:
                should_remove = (now - entry.ctime) >= self.ttl_s
            if should_remove:
                r, b = self._unlink_entry(dir_fd, entry)
                removed += r
                reclaimed += b
        return CleanupResult(removed, reclaimed)

    def _evict_inbox_for_capacity(
        self,
        inbox_fd: int,
        *,
        reserve_bytes: int,
        reserve_files: int,
        now: float,
    ) -> CleanupResult:
        res = self._prune_expired_dir_fd(inbox_fd, now=now, remove_partials=False)
        removed = res.files_removed
        reclaimed = res.bytes_reclaimed

        entries = self._scan_dir_fd(inbox_fd)
        total_bytes = sum(e.size_bytes for e in entries)
        completed = sorted((e for e in entries if not e.is_partial), key=lambda e: (e.ctime, e.name))
        file_count = len(completed)

        idx = 0
        while (total_bytes + reserve_bytes > self.max_inbox_bytes) or (
            file_count + reserve_files > self.max_inbox_files
        ):
            if idx >= len(completed):
                break
            victim = completed[idx]
            idx += 1
            r, b = self._unlink_entry(inbox_fd, victim)
            if r:
                removed += r
                reclaimed += b
                total_bytes = max(0, total_bytes - b)
                file_count = max(0, file_count - r)

        return CleanupResult(removed, reclaimed)

    def _evict_outbox_overflow_dir_fd(self, outbox_fd: int) -> CleanupResult:
        """
        Evict oldest completed files in `outbox/` when completed bytes or file count exceed quota.
        Abandoned `.part` files are cleaned by expiry sweeps and never force eviction of valid completed files.
        """
        entries = self._scan_dir_fd(outbox_fd)
        completed = sorted((e for e in entries if not e.is_partial), key=lambda e: (e.ctime, e.name))
        completed_bytes = sum(e.size_bytes for e in completed)
        file_count = len(completed)
        removed = 0
        reclaimed = 0
        idx = 0
        while (completed_bytes > self.max_outbox_bytes) or (file_count > self.max_outbox_files):
            if idx >= len(completed):
                break
            victim = completed[idx]
            idx += 1
            r, b = self._unlink_entry(outbox_fd, victim)
            if r:
                removed += r
                reclaimed += b
                completed_bytes = max(0, completed_bytes - b)
                file_count = max(0, file_count - r)
        return CleanupResult(removed, reclaimed)

    def startup_sweep(self) -> CleanupResult:
        """Initialize inbox/outbox (`0700`), remove orphaned `.part` files, and prune expired/overflow files."""
        with self._transfer_lock:
            now = self._clock_fn()
            removed = 0
            reclaimed = 0

            inbox_fd = self._open_pinned_dir(self.inbox_dir, create=True)
            try:
                r1 = self._prune_expired_dir_fd(inbox_fd, now=now, remove_partials=True)
                r2 = self._evict_inbox_for_capacity(inbox_fd, reserve_bytes=0, reserve_files=0, now=now)
                removed += r1.files_removed + r2.files_removed
                reclaimed += r1.bytes_reclaimed + r2.bytes_reclaimed
            finally:
                os.close(inbox_fd)

            outbox_fd = self._open_pinned_dir(self.outbox_dir, create=True)
            try:
                r3 = self._prune_expired_dir_fd(outbox_fd, now=now, remove_partials=False)
                r4 = self._evict_outbox_overflow_dir_fd(outbox_fd)
                removed += r3.files_removed + r4.files_removed
                reclaimed += r3.bytes_reclaimed + r4.bytes_reclaimed
            finally:
                os.close(outbox_fd)

            return CleanupResult(removed, reclaimed)

    def _prune_expired_locked(self) -> CleanupResult:
        now = self._clock_fn()
        removed = 0
        reclaimed = 0
        if self.inbox_dir.exists():
            inbox_fd = self._open_pinned_dir(self.inbox_dir, create=False)
            try:
                r = self._prune_expired_dir_fd(inbox_fd, now=now, remove_partials=False)
                removed += r.files_removed
                reclaimed += r.bytes_reclaimed
            finally:
                os.close(inbox_fd)
        if self.outbox_dir.exists():
            outbox_fd = self._open_pinned_dir(self.outbox_dir, create=False)
            try:
                r1 = self._prune_expired_dir_fd(outbox_fd, now=now, remove_partials=False)
                r2 = self._evict_outbox_overflow_dir_fd(outbox_fd)
                removed += r1.files_removed + r2.files_removed
                reclaimed += r1.bytes_reclaimed + r2.bytes_reclaimed
            finally:
                os.close(outbox_fd)
        return CleanupResult(removed, reclaimed)

    def prune_expired(self) -> CleanupResult:
        """Prune expired TTL files in `inbox/` and `outbox/` without touching active `.part` files."""
        with self._transfer_lock:
            return self._prune_expired_locked()

    def prune_expired_if_idle(self) -> CleanupResult | None:
        """Non-blocking expired-TTL prune; returns `None` immediately if a transfer holds the lock."""
        if not self._transfer_lock.acquire(blocking=False):
            return None
        try:
            return self._prune_expired_locked()
        finally:
            self._transfer_lock.release()

    def cleanup(self, scope: str = "inbox") -> CleanupResult:
        """Immediately delete stored files in `inbox`, `outbox`, or `all`."""
        if scope not in ("inbox", "outbox", "all"):
            raise AttachmentError(f"Invalid cleanup scope {scope!r}; expected inbox, outbox, or all")
        targets: list[Path] = []
        if scope in ("inbox", "all"):
            targets.append(self.inbox_dir)
        if scope in ("outbox", "all"):
            targets.append(self.outbox_dir)

        with self._transfer_lock:
            removed = 0
            reclaimed = 0
            for d in targets:
                if not d.exists():
                    continue
                dir_fd = self._open_pinned_dir(d, create=False)
                try:
                    for entry in self._scan_dir_fd(dir_fd):
                        r, b = self._unlink_entry(dir_fd, entry)
                        removed += r
                        reclaimed += b
                finally:
                    os.close(dir_fd)
            return CleanupResult(removed, reclaimed)

    def receive_incoming(
        self,
        *,
        kind: str,
        file_name: str | None,
        file_path: str | None,
        mime_type: str | None,
        declared_size: int | None,
        download_fn: Callable[[Callable[[bytes], None], int], int],
        stop_event: threading.Event | None = None,
    ) -> SavedAttachment:
        """
        Enforce quotas/free-space non-destructively, stream into an exclusive `0600` `.part` file,
        verify integrity, and only then evict oldest inbox files if needed before atomic rename.

        `download_fn(write_chunk, max_bytes)` must stream chunks to `write_chunk`, enforce `max_bytes`,
        and return total bytes written.
        """
        if stop_event is not None and stop_event.is_set():
            raise AttachmentCancelledError("Attachment download cancelled by shutdown")

        if declared_size is not None:
            if not isinstance(declared_size, int) or isinstance(declared_size, bool) or declared_size < 0:
                raise AttachmentError("Invalid declared attachment size")
            if declared_size > self.max_in_bytes:
                raise AttachmentError(
                    f"Attachment is too large ({format_bytes(declared_size)} > limit {format_bytes(self.max_in_bytes)})"
                )

        reserve_bytes = declared_size if (declared_size is not None and declared_size > 0) else self.max_in_bytes
        if reserve_bytes > self.max_inbox_bytes:
            raise AttachmentError(
                f"Attachment reservation ({format_bytes(reserve_bytes)}) "
                f"exceeds inbox quota ({format_bytes(self.max_inbox_bytes)})"
            )

        ext = pick_safe_extension(file_name=file_name, file_path=file_path, mime_type=mime_type)

        with self._transfer_lock:
            if stop_event is not None and stop_event.is_set():
                raise AttachmentCancelledError("Attachment download cancelled by shutdown")

            now = self._clock_fn()
            inbox_fd = self._open_pinned_dir(self.inbox_dir, create=True)
            part_fd = -1
            part_name = ""
            try:
                # Non-destructive admission: prune expired TTL files only; never evict valid
                # existing files until the new download completes and passes integrity checks.
                self._prune_expired_dir_fd(inbox_fd, now=now, remove_partials=False)

                entries = self._scan_dir_fd(inbox_fd)
                existing_part_bytes = sum(e.size_bytes for e in entries if e.is_partial)

                if existing_part_bytes + reserve_bytes > self.max_inbox_bytes:
                    raise AttachmentError(
                        f"Insufficient inbox quota ({format_bytes(existing_part_bytes)} in active partials "
                        f"of {format_bytes(self.max_inbox_bytes)})"
                    )

                free_now = self._free_bytes(self.inbox_dir)
                if free_now - reserve_bytes < self.min_free_bytes:
                    raise AttachmentError(
                        f"Insufficient free disk space ({format_bytes(free_now)} free; "
                        f"floor is {format_bytes(self.min_free_bytes)})"
                    )

                final_name = generate_inbox_filename(ext, now=now)
                part_name = f"{final_name}.part"
                open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
                part_fd = os.open(part_name, open_flags, 0o600, dir_fd=inbox_fd)
                try:
                    os.fchmod(part_fd, 0o600)
                except OSError:
                    pass

                written_bytes = 0

                def _write_chunk(chunk: bytes) -> None:
                    nonlocal written_bytes
                    if stop_event is not None and stop_event.is_set():
                        raise AttachmentCancelledError("Attachment download cancelled by shutdown")
                    if not chunk:
                        return
                    next_total = written_bytes + len(chunk)
                    if next_total > self.max_in_bytes:
                        raise AttachmentError(
                            f"Attachment exceeded per-file limit ({format_bytes(self.max_in_bytes)}) during download"
                        )
                    if existing_part_bytes + next_total > self.max_inbox_bytes:
                        raise AttachmentError(
                            f"Attachment exceeded inbox quota ({format_bytes(self.max_inbox_bytes)}) during download"
                        )
                    free_during = self._free_bytes(self.inbox_dir)
                    if free_during - len(chunk) < self.min_free_bytes:
                        raise AttachmentError(
                            f"Free disk space dropped below floor ({format_bytes(self.min_free_bytes)}) during download"
                        )
                    view = memoryview(chunk)
                    offset = 0
                    while offset < len(chunk):
                        n = os.write(part_fd, view[offset:])
                        if n <= 0:
                            raise AttachmentError("Short write while saving attachment")
                        offset += n
                    written_bytes = next_total

                reported_bytes = download_fn(_write_chunk, self.max_in_bytes)
                if stop_event is not None and stop_event.is_set():
                    raise AttachmentCancelledError("Attachment download cancelled by shutdown")
                if (
                    not isinstance(reported_bytes, int)
                    or isinstance(reported_bytes, bool)
                    or reported_bytes != written_bytes
                ):
                    raise AttachmentError(
                        f"Attachment download size mismatch (reported {reported_bytes}, wrote {written_bytes})"
                    )
                if written_bytes <= 0:
                    raise AttachmentError("Attachment download produced 0 bytes (empty or truncated)")
                if declared_size is not None and declared_size > 0 and written_bytes != declared_size:
                    raise AttachmentError(
                        f"Attachment download truncated or size mismatch "
                        f"(expected {declared_size} bytes, wrote {written_bytes})"
                    )

                os.fsync(part_fd)
                os.close(part_fd)
                part_fd = -1

                # Verify active partials still leave room before publishing the new file.
                pre_entries = self._scan_dir_fd(inbox_fd)
                other_part_bytes = sum(e.size_bytes for e in pre_entries if e.is_partial and e.name != part_name)
                if other_part_bytes + written_bytes > self.max_inbox_bytes:
                    raise AttachmentError(
                        f"Insufficient inbox quota ({format_bytes(other_part_bytes)} in partials "
                        f"of {format_bytes(self.max_inbox_bytes)})"
                    )

                # Publish BEFORE evicting older completed files so a failed os.replace()
                # never destroys previously retained inbox attachments.
                os.replace(part_name, final_name, src_dir_fd=inbox_fd, dst_dir_fd=inbox_fd)
                part_name = ""

                post_entries = self._scan_dir_fd(inbox_fd)
                post_part_bytes = sum(e.size_bytes for e in post_entries if e.is_partial)
                completed = sorted(
                    (e for e in post_entries if not e.is_partial),
                    key=lambda e: (e.ctime, e.name),
                )
                completed_bytes = sum(e.size_bytes for e in completed)
                completed_count = len(completed)
                for victim in completed:
                    if (post_part_bytes + completed_bytes <= self.max_inbox_bytes) and (
                        completed_count <= self.max_inbox_files
                    ):
                        break
                    if victim.name == final_name:
                        continue
                    r, b = self._unlink_entry(inbox_fd, victim)
                    if r:
                        completed_bytes = max(0, completed_bytes - b)
                        completed_count = max(0, completed_count - r)

                try:
                    os.fsync(inbox_fd)
                except OSError:
                    pass

                return SavedAttachment(
                    kind=kind,
                    filename=final_name,
                    path=self.inbox_dir / final_name,
                    size_bytes=written_bytes,
                )
            except Exception:
                if part_fd >= 0:
                    try:
                        os.close(part_fd)
                    except OSError:
                        pass
                    part_fd = -1
                if part_name:
                    try:
                        os.unlink(part_name, dir_fd=inbox_fd)
                    except OSError:
                        pass
                raise
            finally:
                if part_fd >= 0:
                    try:
                        os.close(part_fd)
                    except OSError:
                        pass
                os.close(inbox_fd)

    @contextmanager
    def open_outbox_file(self, filename: str) -> Iterator[StagedOutboxFile]:
        """
        Securely open a flat regular file inside `outbox/` using a pinned `dir_fd`, `O_NOFOLLOW | O_NONBLOCK`,
        and `fstat()` verification. Yields a `StagedOutboxFile` while holding the transfer lock.
        """
        clean_name = validate_outbox_filename(filename)

        with self._transfer_lock:
            if not self.outbox_dir.exists() and not self.outbox_dir.is_symlink():
                raise AttachmentError(f"Outbox file not found: {clean_name}")
            dir_fd = self._open_pinned_dir(self.outbox_dir, create=False)
            fd = -1
            try:
                open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                try:
                    fd = os.open(clean_name, open_flags, dir_fd=dir_fd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise AttachmentError(f"Refusing symlink in outbox: {clean_name}") from None
                    if exc.errno == errno.ENOENT:
                        raise AttachmentError(f"Outbox file not found: {clean_name}") from None
                    if exc.errno == errno.EISDIR:
                        raise AttachmentError(f"Outbox path is not a regular file: {clean_name}") from None
                    raise AttachmentError(f"Cannot open outbox file {clean_name}: {exc.strerror or exc}") from None
            finally:
                os.close(dir_fd)

            fh: BinaryIO | None = None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise AttachmentError(f"Outbox path is not a regular file: {clean_name}")
                if hasattr(os, "getuid") and st.st_uid != os.getuid():
                    raise AttachmentError(f"Outbox file is not owned by current user: {clean_name}")
                if st.st_nlink != 1:
                    raise AttachmentError(f"Refusing hardlinked outbox file: {clean_name}")
                if (st.st_mode & 0o002) != 0:
                    raise AttachmentError(
                        f"Refusing world-writable outbox file {clean_name} (mode {oct(st.st_mode & 0o777)})"
                    )
                if st.st_size <= 0:
                    raise AttachmentError(f"Outbox file is empty: {clean_name}")
                if st.st_size > self.max_out_bytes:
                    raise AttachmentError(
                        f"Outbox file is too large ({format_bytes(st.st_size)} > "
                        f"limit {format_bytes(self.max_out_bytes)})"
                    )

                # Clear O_NONBLOCK after confirming regular file so reads block normally if needed.
                try:
                    cur_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
                    nonblock = getattr(os, "O_NONBLOCK", 0)
                    if nonblock and (cur_flags & nonblock):
                        fcntl.fcntl(fd, fcntl.F_SETFL, cur_flags & ~nonblock)
                except OSError:
                    pass

                fh = os.fdopen(fd, "rb")
                fd = -1  # ownership transferred to fh
                yield StagedOutboxFile(name=clean_name, size_bytes=st.st_size, fileobj=fh)
            finally:
                if fh is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def list_files(self) -> tuple[list[FileEntry], list[FileEntry], AttachmentStatus]:
        """Return `(inbox_entries, outbox_entries, status_snapshot)`."""
        inbox_entries: list[FileEntry] = []
        outbox_entries: list[FileEntry] = []
        inbox_all_bytes = 0
        outbox_all_bytes = 0

        if self.inbox_dir.exists() or self.inbox_dir.is_symlink():
            dir_fd = self._open_pinned_dir(self.inbox_dir, create=False)
            try:
                all_in = self._scan_dir_fd(dir_fd)
                inbox_all_bytes = sum(e.size_bytes for e in all_in)
                inbox_entries = sorted((e for e in all_in if not e.is_partial), key=lambda e: (-e.ctime, e.name))
            finally:
                os.close(dir_fd)

        if self.outbox_dir.exists() or self.outbox_dir.is_symlink():
            dir_fd = self._open_pinned_dir(self.outbox_dir, create=False)
            try:
                all_out = self._scan_dir_fd(dir_fd)
                outbox_entries = sorted((e for e in all_out if not e.is_partial), key=lambda e: (-e.ctime, e.name))
                outbox_all_bytes = sum(e.size_bytes for e in outbox_entries)
            finally:
                os.close(dir_fd)

        status = AttachmentStatus(
            inbox_files=len(inbox_entries),
            inbox_bytes=inbox_all_bytes,
            max_inbox_bytes=self.max_inbox_bytes,
            max_inbox_files=self.max_inbox_files,
            outbox_files=len(outbox_entries),
            outbox_bytes=outbox_all_bytes,
            max_outbox_bytes=self.max_outbox_bytes,
            max_outbox_files=self.max_outbox_files,
            free_bytes=self._free_bytes(self.inbox_dir),
            min_free_bytes=self.min_free_bytes,
            max_in_bytes=self.max_in_bytes,
            max_out_bytes=self.max_out_bytes,
            ttl_s=self.ttl_s,
        )
        return inbox_entries, outbox_entries, status

    def status_snapshot(self) -> AttachmentStatus:
        _, _, status = self.list_files()
        return status
