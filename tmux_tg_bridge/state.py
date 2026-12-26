"""Atomic 0600 state persistence and kernel-enforced single-instance flock locking."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any


def _prune_mapping_entries(mapping: dict[str, Any], max_entries: int) -> tuple[dict[str, Any], int]:
    """Return `(pruned_dict, removed_count)` keeping the newest `max_entries` items."""
    if max_entries < 0:
        raise ValueError(f"max_entries must be >= 0 (got {max_entries})")
    if len(mapping) <= max_entries:
        return dict(mapping), 0
    if max_entries == 0:
        return {}, len(mapping)

    items = list(mapping.items())
    has_updated_at = any(
        isinstance(val, dict)
        and isinstance(val.get("updated_at"), (int, float))
        and not isinstance(val.get("updated_at"), bool)
        for _k, val in items
    )
    if has_updated_at:
        indexed = list(enumerate(items))
        indexed.sort(
            key=lambda pair: (
                float(pair[1][1]["updated_at"])
                if isinstance(pair[1][1], dict)
                and isinstance(pair[1][1].get("updated_at"), (int, float))
                and not isinstance(pair[1][1].get("updated_at"), bool)
                else float("-inf"),
                pair[0],
            )
        )
        kept = [item for _idx, item in indexed[-max_entries:]]
    else:
        kept = items[-max_entries:]
    return dict(kept), len(items) - len(kept)


class InstanceLock:
    """
    Exclusive single-instance lock backed by `fcntl.flock(LOCK_EX | LOCK_NB)`.
    Kernel automatically releases the lock on process exit or SIGKILL — immune to
    stale lock files, PID reuse, and rename TOCTOU races.
    """

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.lock_path.parent, 0o700)
        except OSError:
            pass

        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.lock_path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = self._read_fd_info(fd)
            os.close(fd)
            raise RuntimeError(
                f"Another tmux-tg-bridge instance is already running ({self.lock_path}: {holder})"
            ) from None
        except Exception:
            os.close(fd)
            raise

        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            payload = json.dumps({"pid": os.getpid(), "started_at": time.time()}).encode("utf-8")
            os.write(fd, payload)
            os.fsync(fd)
        except OSError:
            pass
        self._fd = fd

    @staticmethod
    def _read_fd_info(fd: int) -> str:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 256).decode("utf-8", errors="replace").strip()
            return raw or "locked"
        except OSError:
            return "locked"

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


class BridgeState:
    """Thread-safe atomic 0600 JSON state store with corrupt-file preservation."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.data = self._load()

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
            raise ValueError("state root is not a JSON object")
        except Exception as exc:
            backup = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}")
            try:
                os.replace(self.path, backup)
                print(
                    f"[tmux-tg-bridge] warning: corrupt state file backed up to {backup} ({exc})",
                    file=sys.stderr,
                    flush=True,
                )
            except OSError:
                print(
                    f"[tmux-tg-bridge] warning: unreadable state file {self.path} ({exc}); starting fresh",
                    file=sys.stderr,
                    flush=True,
                )
            return {}

    def get(self, key: str, default: object = None) -> object:
        with self.lock:
            return self.data.get(key, default)

    def update(self, **kwargs: object) -> None:
        with self.lock:
            candidate = dict(self.data)
            candidate.update(kwargs)
            self._save_locked(candidate)
            self.data = candidate

    def update_if(self, expected: dict[str, object], **kwargs: object) -> bool:
        """Atomically update keys only if every (k, v) in `expected` still matches."""
        with self.lock:
            for k, v in expected.items():
                if self.data.get(k) != v:
                    return False
            candidate = dict(self.data)
            candidate.update(kwargs)
            self._save_locked(candidate)
            self.data = candidate
            return True

    def get_dict_entry(self, key: str, entry_key: str, default: Any = None) -> Any:
        """Read a single entry from a nested dict key (returns a shallow copy when the entry is a dict)."""
        with self.lock:
            mapping = self.data.get(key)
            if not isinstance(mapping, dict) or entry_key not in mapping:
                return default
            val = mapping[entry_key]
            return dict(val) if isinstance(val, dict) else val

    def set_dict_entry(
        self,
        key: str,
        entry_key: str,
        value: Any,
        *,
        max_entries: int = 64,
        expected: dict[str, object] | None = None,
    ) -> bool:
        """
        Atomically set `state[key][entry_key] = value`, prune to `max_entries`, and persist.
        If `expected` is provided, aborts and returns False if any `(k, v)` no longer matches.
        """
        if max_entries < 1:
            raise ValueError(f"max_entries must be >= 1 (got {max_entries})")
        with self.lock:
            if expected is not None:
                for k, v in expected.items():
                    if self.data.get(k) != v:
                        return False
            existing = self.data.get(key)
            mapping = dict(existing) if isinstance(existing, dict) else {}
            # Re-insert so updated key moves to the newest insertion position
            mapping.pop(entry_key, None)
            mapping[entry_key] = dict(value) if isinstance(value, dict) else value
            pruned, _ = _prune_mapping_entries(mapping, max_entries)
            candidate = dict(self.data)
            candidate[key] = pruned
            self._save_locked(candidate)
            self.data = candidate
            return True

    def prune_dict_entries(self, key: str, max_entries: int = 64) -> int:
        """Prune a nested dict key (e.g. `pi_offsets` or `agy_offsets`) to at most `max_entries`."""
        if max_entries < 0:
            raise ValueError(f"max_entries must be >= 0 (got {max_entries})")
        with self.lock:
            existing = self.data.get(key)
            if not isinstance(existing, dict) or len(existing) <= max_entries:
                return 0
            pruned, removed = _prune_mapping_entries(existing, max_entries)
            candidate = dict(self.data)
            candidate[key] = pruned
            self._save_locked(candidate)
            self.data = candidate
            return removed

    def _save_locked(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
            view = memoryview(payload)
            offset = 0
            while offset < len(payload):
                written = os.write(fd, view[offset:])
                if written <= 0:
                    raise OSError("short write while persisting state file")
                offset += written
            os.fsync(fd)
        except Exception:
            os.close(fd)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.close(fd)
        try:
            os.replace(tmp, self.path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            dir_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
