"""Unit & adversarial tests for two-way Telegram attachments, quotas, transport, and command routing."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tmux_tg_bridge.adapters import AgyAdapter, PiAdapter, TmuxIdleAdapter
from tmux_tg_bridge.attachments import (
    MAX_TELEGRAM_PHOTO_BYTES,
    MIB,
    AttachmentError,
    AttachmentStore,
    extract_send_file_directives,
    is_inline_photo,
    pick_safe_extension,
    validate_outbox_filename,
)
from tmux_tg_bridge.bridge import (
    ATTACHMENT_PRUNE_INTERVAL_S,
    BridgeDaemon,
    extract_incoming_attachment,
    parse_args,
)
from tmux_tg_bridge.config import BridgeConfig, load_config
from tmux_tg_bridge.state import BridgeState
from tmux_tg_bridge.telegram import (
    TRANSFER_CHUNK_SIZE,
    TelegramAPIError,
    TelegramClient,
    TransferCancelledError,
    validate_telegram_file_path,
)

SAMPLE_TOKEN = "987654321:AAFakeAttachmentTestToken00001111"


def _fake_statvfs(free_bytes: int, frsize: int = 4096) -> SimpleNamespace:
    return SimpleNamespace(f_bavail=free_bytes // frsize, f_frsize=frsize)


class _RecordingTelegram:
    """In-memory Telegram client double for bridge attachment routing tests."""

    def __init__(self, *, files: dict[str, tuple[dict[str, object], bytes]] | None = None) -> None:
        self.files = files or {}
        self.sent_texts: list[tuple[int, str]] = []
        self.sent_docs: list[tuple[int, str, bytes, int]] = []
        self.sent_photos: list[tuple[int, str, bytes, int]] = []
        self.get_file_calls: list[str] = []
        self.download_calls: list[str] = []
        self.photo_error: Exception | None = None
        self.fail_doc_names: dict[str, Exception] = {}
        self.fail_next_text: bool = False
        self.raise_on_text: Exception | None = None

    def send_text(self, chat_id: int, text: str, **_kwargs: object) -> bool:
        if self.raise_on_text is not None:
            exc = self.raise_on_text
            self.raise_on_text = None
            raise exc
        if self.fail_next_text:
            self.fail_next_text = False
            return False
        self.sent_texts.append((chat_id, text))
        return True

    def get_file(self, file_id: str, **_kwargs: object) -> dict[str, object]:
        self.get_file_calls.append(file_id)
        if file_id not in self.files:
            raise TelegramAPIError(f"Unknown file_id: {file_id}", status_code=400)
        return dict(self.files[file_id][0])

    def download_file_streaming(
        self,
        file_path: str,
        *,
        write_chunk,
        max_bytes: int,
        timeout_s: float = 60.0,
        stop_event: threading.Event | None = None,
    ) -> int:
        if stop_event is not None and stop_event.is_set():
            raise TransferCancelledError("Download cancelled by shutdown")
        self.download_calls.append(file_path)
        for meta, payload in self.files.values():
            if meta.get("file_path") == file_path:
                total = 0
                for off in range(0, len(payload), 1024):
                    if stop_event is not None and stop_event.is_set():
                        raise TransferCancelledError("Download cancelled by shutdown")
                    chunk = payload[off : off + 1024]
                    if total + len(chunk) > max_bytes:
                        raise TelegramAPIError(f"Download exceeded {max_bytes}")
                    write_chunk(chunk)
                    total += len(chunk)
                return total
        raise TelegramAPIError(f"Unknown file_path: {file_path}", status_code=404)

    def send_document_stream(
        self,
        chat_id: int,
        filename: str,
        fileobj,
        size_bytes: int,
        **_kwargs: object,
    ) -> dict[str, object]:
        if filename in self.fail_doc_names:
            raise self.fail_doc_names[filename]
        data = fileobj.read()
        self.sent_docs.append((chat_id, filename, data, size_bytes))
        return {"message_id": len(self.sent_docs)}

    def send_photo_stream(
        self,
        chat_id: int,
        filename: str,
        fileobj,
        size_bytes: int,
        **_kwargs: object,
    ) -> dict[str, object]:
        if self.photo_error is not None:
            _ = fileobj.read()  # advance stream so fallback MUST rewind to offset 0
            raise self.photo_error
        data = fileobj.read()
        self.sent_photos.append((chat_id, filename, data, size_bytes))
        return {"message_id": len(self.sent_photos)}


class _FakeHTTPSConnection:
    """Captures streaming multipart headers and raw send() chunks without network access."""

    def __init__(self, responses: list[tuple[int, str]] | None = None, *, error: Exception | None = None) -> None:
        self.responses = list(responses or [(200, json.dumps({"ok": True, "result": {"message_id": 7}}))])
        self.error = error
        self.calls: list[dict[str, object]] = []
        self._current: dict[str, object] | None = None

    def factory(self, host: str, port: int, *, timeout: float = 60.0, context: object = None) -> _FakeHTTPSConnection:
        self._current = {"host": host, "port": port, "headers": {}, "chunks": [], "closed": False}
        self.calls.append(self._current)
        return self

    def putrequest(self, method: str, url: str) -> None:
        assert self._current is not None
        self._current["method"] = method
        self._current["url"] = url

    def putheader(self, key: str, value: str) -> None:
        assert self._current is not None
        headers = self._current["headers"]
        assert isinstance(headers, dict)
        headers[key] = value

    def endheaders(self) -> None:
        pass

    def send(self, data: bytes) -> None:
        assert self._current is not None
        chunks = self._current["chunks"]
        assert isinstance(chunks, list)
        chunks.append(bytes(data))
        if self.error is not None:
            raise self.error

    def getresponse(self) -> SimpleNamespace:
        status, body = self.responses.pop(0)
        raw = body.encode("utf-8")
        return SimpleNamespace(status=status, read=lambda _n=None: raw)

    def close(self) -> None:
        if self._current is not None:
            self._current["closed"] = True


class TestAttachmentConfigAndCLI(unittest.TestCase):
    def test_config_defaults_and_range_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / "creds.env"
            env.write_text(f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n", encoding="utf-8")
            os.chmod(env, 0o600)

            with patch.dict(os.environ, {}, clear=False):
                for k in (
                    "TG_BRIDGE_ATTACHMENTS",
                    "TG_BRIDGE_MAX_IN_MB",
                    "TG_BRIDGE_MAX_OUT_MB",
                    "TG_BRIDGE_MAX_INBOX_MB",
                    "TG_BRIDGE_MIN_FREE_MB",
                    "TG_BRIDGE_ATTACHMENT_TTL_HOURS",
                ):
                    os.environ.pop(k, None)

                cfg_default = load_config(env_file=env, target="coordinator:0.0")
                self.assertFalse(cfg_default.attachments_enabled)
                self.assertEqual(cfg_default.max_in_bytes, 16 * MIB)
                self.assertEqual(cfg_default.max_out_bytes, 32 * MIB)
                self.assertEqual(cfg_default.max_inbox_bytes, 128 * MIB)
                self.assertEqual(cfg_default.max_inbox_files, 64)
                self.assertEqual(cfg_default.max_outbox_bytes, 128 * MIB)
                self.assertEqual(cfg_default.min_free_bytes, 2048 * MIB)
                self.assertEqual(cfg_default.attachment_ttl_s, 24 * 3600)

                cfg_custom = load_config(
                    env_file=env,
                    target="coordinator:0.0",
                    attachments_enabled=True,
                    max_in_mb=20,
                    max_out_mb=50,
                    max_inbox_mb=256,
                    min_free_mb=1024,
                    attachment_ttl_hours=12,
                )
                self.assertTrue(cfg_custom.attachments_enabled)
                self.assertEqual(cfg_custom.max_in_bytes, 20 * MIB)
                self.assertEqual(cfg_custom.max_out_bytes, 50 * MIB)
                self.assertEqual(cfg_custom.max_inbox_bytes, 256 * MIB)
                self.assertEqual(cfg_custom.min_free_bytes, 1024 * MIB)
                self.assertEqual(cfg_custom.attachment_ttl_s, 12 * 3600)

                # Hard Bot API ceilings and invalid relationships rejected
                with self.assertRaises(ValueError):
                    load_config(env_file=env, target="coordinator:0.0", max_in_mb=21)
                with self.assertRaises(ValueError):
                    load_config(env_file=env, target="coordinator:0.0", max_out_mb=51)
                with self.assertRaises(ValueError):
                    load_config(env_file=env, target="coordinator:0.0", max_in_mb=16, max_inbox_mb=8)
                with self.assertRaises(ValueError):
                    load_config(env_file=env, target="coordinator:0.0", min_free_mb=10)
                with self.assertRaises(ValueError):
                    load_config(env_file=env, target="coordinator:0.0", attachment_ttl_hours=0)

            # Env-file opt-in and invalid boolean rejection
            env.write_text(
                f"TG_BOT_TOKEN={SAMPLE_TOKEN}\n"
                "TG_ALLOWED_USER_ID=42\n"
                "TG_BRIDGE_TARGET=coordinator:0.0\n"
                "TG_BRIDGE_ATTACHMENTS=1\n"
                "TG_BRIDGE_MAX_IN_MB=12\n"
                "TG_BRIDGE_MAX_OUT_MB=24\n"
                "TG_BRIDGE_MAX_INBOX_MB=96\n"
                "TG_BRIDGE_MIN_FREE_MB=1024\n"
                "TG_BRIDGE_ATTACHMENT_TTL_HOURS=12\n",
                encoding="utf-8",
            )
            os.chmod(env, 0o600)
            cfg_env = load_config(env_file=env)
            self.assertTrue(cfg_env.attachments_enabled)
            self.assertEqual(cfg_env.max_in_bytes, 12 * MIB)
            self.assertEqual(cfg_env.max_out_bytes, 24 * MIB)
            self.assertEqual(cfg_env.max_inbox_bytes, 96 * MIB)
            self.assertEqual(cfg_env.min_free_bytes, 1024 * MIB)
            self.assertEqual(cfg_env.attachment_ttl_s, 12 * 3600)

            env.write_text(
                f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\nTG_BRIDGE_TARGET=coordinator:0.0\nTG_BRIDGE_ATTACHMENTS=maybe\n",
                encoding="utf-8",
            )
            os.chmod(env, 0o600)
            with self.assertRaises(ValueError):
                load_config(env_file=env)

    def test_cli_parses_attachment_flags(self) -> None:
        args = parse_args(
            [
                "--attachments",
                "--auto-send",
                "--max-in-mb",
                "10",
                "--max-out-mb",
                "25",
                "--max-inbox-mb",
                "64",
                "--min-free-mb",
                "512",
                "--attachment-ttl-hours",
                "6",
            ]
        )
        self.assertTrue(args.attachments)
        self.assertTrue(args.auto_send)
        self.assertEqual(args.max_in_mb, 10)
        self.assertEqual(args.max_out_mb, 25)
        self.assertEqual(args.max_inbox_mb, 64)
        self.assertEqual(args.min_free_mb, 512)
        self.assertEqual(args.attachment_ttl_hours, 6)

        args_default = parse_args([])
        self.assertIsNone(args_default.attachments)
        self.assertIsNone(args_default.auto_send)

    def test_auto_send_startup_validation_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / "creds.env"
            env.write_text(f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n", encoding="utf-8")
            os.chmod(env, 0o600)

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TG_BRIDGE_ATTACHMENTS", None)
                os.environ.pop("TG_BRIDGE_AUTO_SEND", None)

                # Rejected without --attachments
                with self.assertRaisesRegex(ValueError, "requires --attachments"):
                    load_config(env_file=env, target="coordinator:0.0", adapter="agy", auto_send_enabled=True)

                # Rejected with --adapter tmux
                with self.assertRaisesRegex(ValueError, "structured reply adapter"):
                    load_config(
                        env_file=env,
                        target="coordinator:0.0",
                        adapter="tmux",
                        attachments_enabled=True,
                        auto_send_enabled=True,
                    )

                # Rejected with >1 allowed user IDs
                env.write_text(f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42,99\n", encoding="utf-8")
                os.chmod(env, 0o600)
                with self.assertRaisesRegex(ValueError, "exactly one authorized user"):
                    load_config(
                        env_file=env,
                        target="coordinator:0.0",
                        adapter="pi",
                        attachments_enabled=True,
                        auto_send_enabled=True,
                    )

                # Accepted with single user + --attachments + structured adapter (agy or pi)
                env.write_text(
                    f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n"
                    "TG_BRIDGE_TARGET=coordinator:0.0\n"
                    "TG_BRIDGE_ATTACHMENTS=1\nTG_BRIDGE_AUTO_SEND=1\n",
                    encoding="utf-8",
                )
                os.chmod(env, 0o600)
                cfg_agy = load_config(env_file=env, adapter="agy")
                self.assertTrue(cfg_agy.auto_send_enabled)
                cfg_pi = load_config(env_file=env, adapter="pi")
                self.assertTrue(cfg_pi.auto_send_enabled)

            # BridgeDaemon constructor also fails closed when given invalid BridgeConfig directly
            bad_cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=Path(td) / "state",
                brain_dir=Path(td) / "brain",
                conv_id=None,
                pi_session_path=None,
                attachments_enabled=True,
                auto_send_enabled=True,
            )
            with self.assertRaisesRegex(ValueError, "structured reply adapter"):
                BridgeDaemon(bad_cfg)


class TestAttachmentStoreStorageAndSecurity(unittest.TestCase):
    def test_safe_extension_allowlist_and_fallback(self) -> None:
        self.assertEqual(pick_safe_extension(file_name="Report.PDF"), ".pdf")
        self.assertEqual(pick_safe_extension(file_name="../../evil.exe"), ".bin")
        self.assertEqual(pick_safe_extension(file_name="payload.svg", mime_type="text/plain"), ".bin")
        self.assertEqual(pick_safe_extension(file_name=None, file_path="photos/file_1.JPG"), ".jpg")
        self.assertEqual(pick_safe_extension(file_name=None, file_path="voice/file_2.oga"), ".oga")
        self.assertEqual(
            pick_safe_extension(file_name=None, file_path="docs/noext", mime_type="application/pdf"), ".pdf"
        )
        self.assertEqual(
            pick_safe_extension(file_name=None, file_path="docs/noext", mime_type="application/x-msdownload"), ".bin"
        )

    def test_streaming_cap_enforced_when_size_missing_or_lied_about(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            store = AttachmentStore(
                state_dir,
                max_in_bytes=100,
                max_out_bytes=100,
                max_inbox_bytes=500,
                max_inbox_files=10,
                min_free_bytes=1024,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )

            # 1) Missing declared_size + stream sends 60 then 50 (exceeds 100 before 2nd write)
            written_chunks: list[int] = []

            def _oversized_stream(write_chunk, _max_bytes: int) -> int:
                write_chunk(b"a" * 60)
                written_chunks.append(60)
                write_chunk(b"b" * 50)
                written_chunks.append(50)
                return 110

            with self.assertRaisesRegex(AttachmentError, "per-file limit"):
                store.receive_incoming(
                    kind="document",
                    file_name="big.txt",
                    file_path="documents/file_1.txt",
                    mime_type="text/plain",
                    declared_size=None,
                    download_fn=_oversized_stream,
                )
            self.assertEqual(written_chunks, [60])
            # Partial file MUST be cleaned up with zero leftover files
            self.assertEqual(list(store.inbox_dir.iterdir()), [])

            # 2) Lied declared_size (claims 10 bytes, actually sends 120 bytes)
            def _lying_stream(write_chunk, _max_bytes: int) -> int:
                write_chunk(b"x" * 120)
                return 120

            with self.assertRaisesRegex(AttachmentError, "per-file limit"):
                store.receive_incoming(
                    kind="document",
                    file_name="lie.txt",
                    file_path="documents/file_2.txt",
                    mime_type="text/plain",
                    declared_size=10,
                    download_fn=_lying_stream,
                )
            self.assertEqual(list(store.inbox_dir.iterdir()), [])

    def test_inbox_quota_file_count_ttl_and_oldest_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now = [1_700_000_000.0]
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=100,
                max_out_bytes=100,
                max_inbox_bytes=220,
                max_inbox_files=2,
                min_free_bytes=1024,
                ttl_s=60,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
                clock_fn=lambda: now[0],
            )

            def _save(payload: bytes) -> Path:
                saved = store.receive_incoming(
                    kind="document",
                    file_name="note.txt",
                    file_path="documents/file.txt",
                    mime_type="text/plain",
                    declared_size=len(payload),
                    download_fn=lambda write_chunk, _m: (write_chunk(payload), len(payload))[1],
                )
                self.assertEqual(saved.path.stat().st_mode & 0o777, 0o600)
                return saved.path

            f1 = _save(b"1" * 100)
            time.sleep(0.01)
            f2 = _save(b"2" * 100)
            time.sleep(0.01)
            now[0] = f2.stat().st_ctime + 5.0
            self.assertTrue(f1.exists() and f2.exists())

            # Adding a 3rd 100-byte file exceeds both max_inbox_files (2) and max_inbox_bytes (220):
            # oldest file by ctime (f1) must be evicted first!
            f3 = _save(b"3" * 100)
            self.assertFalse(f1.exists())
            self.assertTrue(f2.exists())
            self.assertTrue(f3.exists())

            # Preserved old mtime (e.g. from mv / cp -p) must NOT expire a freshly arrived file!
            os.utime(f2, (1_000_000.0, 1_000_000.0))
            now[0] = f3.stat().st_ctime + 10.0
            self.assertEqual(store.prune_expired().files_removed, 0)
            self.assertTrue(f2.exists() and f3.exists())

            # Advance clock past ctime + TTL -> f2 & f3 expire on prune_expired()
            now[0] = max(f2.stat().st_ctime, f3.stat().st_ctime) + 120.0
            pruned = store.prune_expired()
            self.assertEqual(pruned.files_removed, 2)
            self.assertEqual(pruned.bytes_reclaimed, 200)
            self.assertEqual(list(store.inbox_dir.iterdir()), [])

    def test_min_free_bytes_rejected_before_and_during_streaming(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            free_avail = [5000]
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=1000,
                max_out_bytes=1000,
                max_inbox_bytes=4000,
                min_free_bytes=4096,
                statvfs_fn=lambda _p: _fake_statvfs(free_avail[0], frsize=1),
            )

            # Pre-download check: 5000 - 1000 = 4000 < 4096 floor -> rejected before download_fn runs
            called = [False]

            def _should_not_run(write_chunk, _m: int) -> int:
                called[0] = True
                write_chunk(b"x" * 1000)
                return 1000

            with self.assertRaisesRegex(AttachmentError, "Insufficient free disk space"):
                store.receive_incoming(
                    kind="document",
                    file_name="a.txt",
                    file_path="documents/a.txt",
                    mime_type="text/plain",
                    declared_size=1000,
                    download_fn=_should_not_run,
                )
            self.assertFalse(called[0])

            # Mid-stream drop below min_free_bytes -> aborts before writing chunk and removes .part
            free_avail[0] = 6000

            def _drop_mid_stream(write_chunk, _m: int) -> int:
                write_chunk(b"a" * 200)
                free_avail[0] = 4150  # next 200-byte chunk would leave 3950 < 4096
                write_chunk(b"b" * 200)
                return 400

            with self.assertRaisesRegex(AttachmentError, "dropped below floor"):
                store.receive_incoming(
                    kind="document",
                    file_name="b.txt",
                    file_path="documents/b.txt",
                    mime_type="text/plain",
                    declared_size=400,
                    download_fn=_drop_mid_stream,
                )
            self.assertEqual(list(store.inbox_dir.iterdir()), [])

    def test_startup_sweep_removes_orphaned_parts_and_expired_files_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now = 1_700_000_000.0
            state_dir = Path(td) / "state"
            store = AttachmentStore(
                state_dir,
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                ttl_s=3600,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
                clock_fn=lambda: now,
            )
            store.inbox_dir.mkdir(parents=True, mode=0o700)
            store.outbox_dir.mkdir(parents=True, mode=0o700)

            orphan_part = store.inbox_dir / "20261222T000000Z_deadbeef.pdf.part"
            orphan_part.write_bytes(b"partial")
            expired_in = store.inbox_dir / "old.txt"
            expired_in.write_bytes(b"old-in")
            fresh_in = store.inbox_dir / "fresh.txt"
            fresh_in.write_bytes(b"fresh-in")

            expired_out = store.outbox_dir / "old_report.pdf"
            expired_out.write_bytes(b"old-out")
            fresh_out = store.outbox_dir / "fresh_report.pdf"
            fresh_out.write_bytes(b"fresh-out")

            outside_file = state_dir / "keep_me.txt"
            outside_file.write_bytes(b"do-not-delete")

            real_stat = os.stat
            aged_names = {"old.txt", "old_report.pdf"}

            def _stat_with_ctime(path: object, *args: object, **kwargs: object) -> os.stat_result:
                st = real_stat(path, *args, **kwargs)  # type: ignore[arg-type]
                if isinstance(path, str) and path in aged_names:
                    vals = list(st)
                    vals[9] = int(now - 7200)  # st_ctime
                    return os.stat_result(vals)
                if isinstance(path, str) and path in ("fresh.txt", "fresh_report.pdf"):
                    vals = list(st)
                    vals[9] = int(now - 60)  # st_ctime
                    return os.stat_result(vals)
                return st

            with patch("tmux_tg_bridge.attachments.os.stat", side_effect=_stat_with_ctime):
                res = store.startup_sweep()
            self.assertEqual(res.files_removed, 3)
            self.assertFalse(orphan_part.exists())
            self.assertFalse(expired_in.exists())
            self.assertFalse(expired_out.exists())
            self.assertTrue(fresh_in.exists())
            self.assertTrue(fresh_out.exists())
            self.assertTrue(outside_file.exists())
            self.assertEqual(store.inbox_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual(store.outbox_dir.stat().st_mode & 0o777, 0o700)

    def test_outbox_security_rejects_traversal_symlinks_hardlinks_fifos_perms_and_oversize(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = AttachmentStore(
                root / "state",
                max_in_bytes=1024,
                max_out_bytes=64,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )
            store.startup_sweep()

            # Invalid basenames rejected before touching filesystem
            for bad in (
                "",
                "../secret.txt",
                "a/../b.txt",
                "foo..bar",
                "staging.pdf.part",
                "STAGING.PART",
                "/etc/passwd",
                "sub/file.txt",
                ".hidden",
                "-flag.txt",
                "~/secret.txt",
                "space name.txt",
                "a" * 129,
                "na\x00me.txt",
            ):
                with self.assertRaises(AttachmentError, msg=f"should reject {bad!r}"):
                    validate_outbox_filename(bad)

            # Regular safe file succeeds
            good = store.outbox_dir / "report_01.txt"
            good.write_bytes(b"hello outbox")
            os.chmod(good, 0o600)
            with store.open_outbox_file("report_01.txt") as staged:
                self.assertEqual(staged.name, "report_01.txt")
                self.assertEqual(staged.size_bytes, 12)
                self.assertEqual(staged.fileobj.read(), b"hello outbox")

            # Symlink rejected
            outside = root / "outside.txt"
            outside.write_bytes(b"secret")
            os.chmod(outside, 0o600)
            sym = store.outbox_dir / "link.txt"
            sym.symlink_to(outside)
            with self.assertRaisesRegex(AttachmentError, "symlink"):
                with store.open_outbox_file("link.txt"):
                    pass

            # Hardlink (st_nlink > 1) rejected
            hard = store.outbox_dir / "hard.txt"
            os.link(outside, hard)
            with self.assertRaisesRegex(AttachmentError, "hardlinked"):
                with store.open_outbox_file("hard.txt"):
                    pass

            # Subdirectory rejected
            subdir = store.outbox_dir / "nested"
            subdir.mkdir(mode=0o700)
            with self.assertRaisesRegex(AttachmentError, "not a regular file"):
                with store.open_outbox_file("nested"):
                    pass

            # FIFO (named pipe) rejected without blocking!
            fifo = store.outbox_dir / "pipe.txt"
            os.mkfifo(fifo, 0o600)
            with self.assertRaisesRegex(AttachmentError, "not a regular file"):
                with store.open_outbox_file("pipe.txt"):
                    pass

            # Group-writable 0664 file inside 0700 outbox/ (standard user-private-group umask 0002) is allowed
            group_writable = store.outbox_dir / "group_ok.txt"
            group_writable.write_bytes(b"data")
            os.chmod(group_writable, 0o664)
            with store.open_outbox_file("group_ok.txt") as staged_gw:
                self.assertEqual(staged_gw.fileobj.read(), b"data")

            # World-writable files (0666, 0602) rejected
            for bad_mode in (0o666, 0o602):
                writable = store.outbox_dir / f"writable_{oct(bad_mode)[2:]}.txt"
                writable.write_bytes(b"data")
                os.chmod(writable, bad_mode)
                with self.assertRaisesRegex(AttachmentError, "world-writable"):
                    with store.open_outbox_file(writable.name):
                        pass

            # Empty file rejected
            empty = store.outbox_dir / "empty.txt"
            empty.write_bytes(b"")
            os.chmod(empty, 0o600)
            with self.assertRaisesRegex(AttachmentError, "empty"):
                with store.open_outbox_file("empty.txt"):
                    pass

            # Oversized file rejected
            big = store.outbox_dir / "big.bin"
            big.write_bytes(b"z" * 65)
            os.chmod(big, 0o600)
            with self.assertRaisesRegex(AttachmentError, "too large"):
                with store.open_outbox_file("big.bin"):
                    pass

            # Symlinked outbox directory rejected
            sym_state = root / "sym_state"
            sym_state.mkdir(mode=0o700)
            real_target_dir = root / "real_target"
            real_target_dir.mkdir(mode=0o700)
            (real_target_dir / "a.txt").write_bytes(b"data")
            (sym_state / "outbox").symlink_to(real_target_dir)
            sym_store = AttachmentStore(
                sym_state,
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )
            with self.assertRaisesRegex(AttachmentError, "symlinked"):
                with sym_store.open_outbox_file("a.txt"):
                    pass

    def test_partial_files_count_toward_inbox_quota(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=100,
                max_out_bytes=100,
                max_inbox_bytes=150,
                max_inbox_files=10,
                min_free_bytes=0,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )
            store.startup_sweep()
            # Simulate an existing .part file occupying 100 of 150 bytes
            (store.inbox_dir / "active.bin.part").write_bytes(b"p" * 100)
            with self.assertRaisesRegex(AttachmentError, "Insufficient inbox quota"):
                store.receive_incoming(
                    kind="document",
                    file_name="new.txt",
                    file_path="docs/new.txt",
                    mime_type="text/plain",
                    declared_size=80,
                    download_fn=lambda write_chunk, _m: (write_chunk(b"x" * 80), 80)[1],
                )

    def test_failed_download_preserves_existing_non_expired_inbox_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now = [1_700_000_000.0]
            free_avail = [10 * MIB]
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=100,
                max_out_bytes=100,
                max_inbox_bytes=200,
                max_inbox_files=2,
                min_free_bytes=4096,
                ttl_s=3600,
                statvfs_fn=lambda _p: _fake_statvfs(free_avail[0], frsize=1),
                clock_fn=lambda: now[0],
            )
            f1 = store.receive_incoming(
                kind="document",
                file_name="one.txt",
                file_path="docs/one.txt",
                mime_type="text/plain",
                declared_size=100,
                download_fn=lambda wc, _m: (wc(b"1" * 100), 100)[1],
            ).path
            f2 = store.receive_incoming(
                kind="document",
                file_name="two.txt",
                file_path="docs/two.txt",
                mime_type="text/plain",
                declared_size=100,
                download_fn=lambda wc, _m: (wc(b"2" * 100), 100)[1],
            ).path

            # 1) Pre-download free-space rejection MUST NOT evict f1 or f2
            free_avail[0] = 4100
            with self.assertRaisesRegex(AttachmentError, "Insufficient free disk space"):
                store.receive_incoming(
                    kind="document",
                    file_name="three.txt",
                    file_path="docs/three.txt",
                    mime_type="text/plain",
                    declared_size=100,
                    download_fn=lambda wc, _m: (wc(b"3" * 100), 100)[1],
                )
            self.assertTrue(f1.exists() and f2.exists())

            # 2) Mid-download transport failure MUST NOT evict f1 or f2 and MUST clean up .part
            free_avail[0] = 10 * MIB

            def _failing_download(wc, _m: int) -> int:
                wc(b"partial")
                raise TelegramAPIError("connection reset")

            with self.assertRaises(TelegramAPIError):
                store.receive_incoming(
                    kind="document",
                    file_name="three.txt",
                    file_path="docs/three.txt",
                    mime_type="text/plain",
                    declared_size=100,
                    download_fn=_failing_download,
                )
            self.assertTrue(f1.exists() and f2.exists())
            self.assertEqual([p.name for p in store.inbox_dir.glob("*.part")], [])

            # 3) Mismatched callback return or 0-byte download MUST reject and keep f1 & f2 intact
            with self.assertRaisesRegex(AttachmentError, "size mismatch"):
                store.receive_incoming(
                    kind="document",
                    file_name="mismatch.txt",
                    file_path="docs/mismatch.txt",
                    mime_type="text/plain",
                    declared_size=10,
                    download_fn=lambda wc, _m: (wc(b"abc"), 10)[1],
                )
            with self.assertRaisesRegex(AttachmentError, "0 bytes"):
                store.receive_incoming(
                    kind="document",
                    file_name="empty.txt",
                    file_path="docs/empty.txt",
                    mime_type="text/plain",
                    declared_size=10,
                    download_fn=lambda _wc, _m: 0,
                )
            self.assertTrue(f1.exists() and f2.exists())
            self.assertEqual([p.name for p in store.inbox_dir.glob("*.part")], [])

            # 4) Truncated download vs Telegram declared_size (even without HTTP Content-Length) rejected
            with self.assertRaisesRegex(AttachmentError, "truncated or size mismatch"):
                store.receive_incoming(
                    kind="document",
                    file_name="trunc_no_cl.txt",
                    file_path="docs/trunc_no_cl.txt",
                    mime_type="text/plain",
                    declared_size=50,
                    download_fn=lambda wc, _m: (wc(b"short"), 5)[1],
                )
            self.assertTrue(f1.exists() and f2.exists())
            self.assertEqual([p.name for p in store.inbox_dir.glob("*.part")], [])

            # 5) Failed os.replace() unlinks .part and preserves existing non-expired inbox files
            with patch("os.replace", side_effect=OSError("rename failed")):
                with self.assertRaises(OSError):
                    store.receive_incoming(
                        kind="document",
                        file_name="rename_fail.txt",
                        file_path="docs/rename_fail.txt",
                        mime_type="text/plain",
                        declared_size=100,
                        download_fn=lambda wc, _m: (wc(b"3" * 100), 100)[1],
                    )
            self.assertTrue(f1.exists() and f2.exists())
            self.assertEqual([p.name for p in store.inbox_dir.glob("*.part")], [])

    def test_prune_if_idle_skips_when_transfer_active_and_reschedules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now = [1_700_000_000.0]
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                ttl_s=60,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
                clock_fn=lambda: now[0],
            )
            store.startup_sweep()
            expired = store.inbox_dir / "expired.txt"
            expired.write_bytes(b"old")
            now[0] = expired.stat().st_ctime + 120.0

            # While transfer lock is held, prune_expired_if_idle returns None without blocking
            self.assertTrue(store._transfer_lock.acquire(blocking=False))
            try:
                self.assertIsNone(store.prune_expired_if_idle())
                self.assertTrue(expired.exists())
            finally:
                store._transfer_lock.release()

            # Once lock is free, prune_expired_if_idle cleans expired files
            res = store.prune_expired_if_idle()
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.files_removed, 1)
            self.assertFalse(expired.exists())

    def test_extract_send_file_directives_fences_validation_dedup_and_cap(self) -> None:
        raw = "\r\n".join(
            [
                "Summary ready.",
                "  [[send_file:indented.pdf]]",
                "inline [[send_file:midline.pdf]] text",
                "```markdown",
                "[[send_file:inside_bt3.pdf]]",
                "```",
                "   ````text",
                "```",
                "[[send_file:still_inside_bt4.pdf]]",
                "   ````  ",
                "~~~",
                "```",
                "[[send_file:inside_tilde.pdf]]",
                "~~~",
                "[[send_file:foo..bar.pdf]]",
                "[[send_file:draft.pdf.part]]",
                "[[send_file:first.png]]  ",
                "[[send_file:second.pdf]]",
                "[[send_file:first.png]]",
                "[[send_file:third.csv]]",
                "[[send_file:fourth.txt]]",
                "[[send_file:fifth_overflow.zip]]",
                "[[send_file:sixth_overflow.log]]",
                "```",
                "[[send_file:unclosed_eof.pdf]]",
            ]
        )
        cleaned, files, warnings = extract_send_file_directives(raw, max_files=4)
        self.assertEqual(files, ["first.png", "second.pdf", "third.csv", "fourth.txt"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("2 extra", warnings[0])
        # Accepted and overflow directives are stripped; invalid/fenced/indented stay literal
        self.assertNotIn("[[send_file:first.png]]", cleaned)
        self.assertNotIn("[[send_file:fifth_overflow.zip]]", cleaned)
        self.assertIn("  [[send_file:indented.pdf]]", cleaned)
        self.assertIn("[[send_file:inside_bt3.pdf]]", cleaned)
        self.assertIn("[[send_file:still_inside_bt4.pdf]]", cleaned)
        self.assertIn("[[send_file:inside_tilde.pdf]]", cleaned)
        self.assertIn("[[send_file:foo..bar.pdf]]", cleaned)
        self.assertIn("[[send_file:draft.pdf.part]]", cleaned)
        self.assertIn("[[send_file:unclosed_eof.pdf]]", cleaned)

        # File-only reply yields empty cleaned text
        cleaned_only, files_only, warnings_only = extract_send_file_directives("[[send_file:chart.png]]\n")
        self.assertEqual(cleaned_only, "")
        self.assertEqual(files_only, ["chart.png"])
        self.assertEqual(warnings_only, [])

    def test_is_inline_photo_magic_bytes_extension_size_and_rewind(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        webp_bytes = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32

        for name, data in (("a.png", png_bytes), ("b.JPG", jpg_bytes), ("c.webp", webp_bytes)):
            bio = io.BytesIO(data)
            self.assertTrue(is_inline_photo(name, bio, len(data)))
            self.assertEqual(bio.tell(), 0)
            bio.close()

        # Fake PNG (plain text bytes) MUST return False and rewind to 0
        fake_png = io.BytesIO(b"not actually a png file")
        self.assertFalse(is_inline_photo("fake.png", fake_png, 23))
        self.assertEqual(fake_png.tell(), 0)
        fake_png.close()

        # Extension/magic mismatch (JPEG bytes named .png) rejected
        mismatch = io.BytesIO(jpg_bytes)
        self.assertFalse(is_inline_photo("wrong.png", mismatch, len(jpg_bytes)))
        self.assertEqual(mismatch.tell(), 0)
        mismatch.close()

        # Exceeding Telegram's 10 MiB photo cap rejected
        big_png = io.BytesIO(png_bytes)
        self.assertFalse(is_inline_photo("huge.png", big_png, MAX_TELEGRAM_PHOTO_BYTES + 1))
        self.assertEqual(big_png.tell(), 0)
        big_png.close()

    def test_outbox_quota_overflow_prunes_oldest_files_on_sweep_and_idle_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now = [1_700_000_000.0]
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                max_outbox_bytes=150,
                max_outbox_files=2,
                min_free_bytes=0,
                ttl_s=3600,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
                clock_fn=lambda: now[0],
            )
            store.startup_sweep()

            f1 = store.outbox_dir / "old1.txt"
            f2 = store.outbox_dir / "mid2.txt"
            f3 = store.outbox_dir / "new3.txt"
            for p, sz in ((f1, 60), (f2, 60), (f3, 60)):
                p.write_bytes(b"x" * sz)
                os.chmod(p, 0o600)
                time.sleep(0.01)
            now[0] = f3.stat().st_ctime + 5.0

            # Idle prune evicts oldest (f1) so outbox fits <= 2 files and <= 150 bytes
            res = store.prune_expired_if_idle()
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.files_removed, 1)
            self.assertFalse(f1.exists())
            self.assertTrue(f2.exists() and f3.exists())

            # Add large non-expired file exceeding max_outbox_bytes (60 + 60 + 100 = 220 > 150)
            time.sleep(0.01)
            f4 = store.outbox_dir / "big4.txt"
            f4.write_bytes(b"y" * 100)
            os.chmod(f4, 0o600)
            now[0] = f4.stat().st_ctime + 5.0
            res2 = store.startup_sweep()
            self.assertEqual(res2.files_removed, 2)
            self.assertFalse(f2.exists())
            self.assertFalse(f3.exists())
            self.assertTrue(f4.exists())

    def test_bridge_state_update_preserves_in_memory_state_when_disk_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            st = BridgeState(sp)
            st.update(update_offset=10, agy_last_line=3)
            self.assertEqual(st.get("update_offset"), 10)

            with patch("os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    st.update(update_offset=99)
                with self.assertRaises(OSError):
                    st.update_if({"agy_last_line": 3}, agy_last_line=99)

            # In-memory state MUST NOT have advanced ahead of disk and no orphaned .tmp file left behind
            self.assertEqual(st.get("update_offset"), 10)
            self.assertEqual(st.get("agy_last_line"), 3)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])
            reloaded = BridgeState(sp)
            self.assertEqual(reloaded.get("update_offset"), 10)
            self.assertEqual(reloaded.get("agy_last_line"), 3)

            # Partial os.write() loops cleanly until full payload is persisted; zero-byte write fails cleanly
            real_write = os.write

            def _partial_write(fd: int, buf: memoryview | bytes) -> int:
                return real_write(fd, bytes(buf[:7]))

            with patch("os.write", side_effect=_partial_write):
                st.update(update_offset=25)
            self.assertEqual(BridgeState(sp).get("update_offset"), 25)

            with patch("os.write", return_value=0):
                with self.assertRaises(OSError):
                    st.update(update_offset=30)
            self.assertEqual(st.get("update_offset"), 25)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])


class TestTelegramFileTransport(unittest.TestCase):
    def test_validate_telegram_file_path_rejects_unsafe_paths(self) -> None:
        self.assertEqual(validate_telegram_file_path("documents/file_42.pdf"), "documents/file_42.pdf")
        for bad in (
            "",
            "/etc/passwd",
            "../secret",
            "documents/../secret",
            "documents/a\nb.pdf",
            "documents/a\x00b.pdf",
            "documents/file.pdf?x=1",
            "documents/file.pdf#frag",
            "documents//file.pdf",
            "documents\\file.pdf",
        ):
            with self.assertRaises(TelegramAPIError, msg=f"should reject {bad!r}"):
                validate_telegram_file_path(bad)

    def test_download_blocks_redirects_and_redacts_bot_token(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)
        encoded = urllib.parse.quote(SAMPLE_TOKEN, safe="")

        # Verify _NoRedirectHandler directly blocks 302 redirects
        req = urllib.request.Request(f"https://api.telegram.org/file/bot{SAMPLE_TOKEN}/photos/p.jpg")
        fp = io.BytesIO(b"redirect body")
        try:
            with self.assertRaises(urllib.error.HTTPError) as http_ctx:
                handler = next(
                    h for h in client._no_redirect_opener.handlers if h.__class__.__name__ == "_NoRedirectHandler"
                )
                handler.redirect_request(req, fp, 302, "Found", {}, "https://evil.example/steal")
            http_ctx.exception.close()
        finally:
            fp.close()

        # Verify download_file_streaming wraps redirect HTTPError and redacts token
        err_302 = urllib.error.HTTPError(
            f"https://api.telegram.org/file/bot{SAMPLE_TOKEN}/photos/p.jpg",
            302,
            f"Redirect blocked for {SAMPLE_TOKEN} ({encoded})",
            {},  # type: ignore[arg-type]
            io.BytesIO(f"leaked {SAMPLE_TOKEN}".encode()),
        )
        with patch.object(client._no_redirect_opener, "open", side_effect=err_302):
            with self.assertRaises(TelegramAPIError) as ctx:
                client.download_file_streaming("photos/p.jpg", write_chunk=lambda _c: None, max_bytes=1024)
        self.assertEqual(ctx.exception.status_code, 302)
        self.assertNotIn(SAMPLE_TOKEN, str(ctx.exception))
        self.assertNotIn(encoded, str(ctx.exception))
        self.assertIn("<REDACTED_TOKEN>", str(ctx.exception))

    def test_download_enforces_streaming_byte_cap_without_trusting_headers(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)

        class _ChunkedResp:
            status = 200
            headers = {}

            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            def read(self, _n: int = -1) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            def __enter__(self) -> _ChunkedResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        written: list[bytes] = []
        resp = _ChunkedResp([b"1" * 40, b"2" * 40, b"3" * 40])
        with patch.object(client._no_redirect_opener, "open", return_value=resp):
            with self.assertRaisesRegex(TelegramAPIError, "exceeded limit"):
                client.download_file_streaming("docs/a.bin", write_chunk=written.append, max_bytes=100)
        # 3rd chunk must NEVER be passed to write_chunk
        self.assertEqual(written, [b"1" * 40, b"2" * 40])

    def test_download_rejects_truncated_content_length_and_discards_part(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)

        class _TruncatedResp:
            status = 200
            headers = {"Content-Length": "10"}

            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            def read(self, _n: int = -1) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            def __enter__(self) -> _TruncatedResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        # 1) Transport rejects premature EOF (3 bytes received vs Content-Length: 10)
        with patch.object(client._no_redirect_opener, "open", return_value=_TruncatedResp([b"abc"])):
            with self.assertRaisesRegex(TelegramAPIError, "truncated"):
                client.download_file_streaming("docs/trunc.bin", write_chunk=lambda _c: None, max_bytes=1024)

        # 2) Transport rejects unexpected excess past Content-Length (12 bytes vs Content-Length: 10)
        with patch.object(client._no_redirect_opener, "open", return_value=_TruncatedResp([b"a" * 6, b"b" * 6])):
            with self.assertRaisesRegex(TelegramAPIError, "Content-Length"):
                client.download_file_streaming("docs/excess.bin", write_chunk=lambda _c: None, max_bytes=1024)

        # 3) End-to-end with AttachmentStore: truncated download discards .part and saves nothing
        with tempfile.TemporaryDirectory() as td:
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )
            with patch.object(client._no_redirect_opener, "open", return_value=_TruncatedResp([b"abc"])):
                with self.assertRaisesRegex(TelegramAPIError, "truncated"):
                    store.receive_incoming(
                        kind="document",
                        file_name="trunc.txt",
                        file_path="docs/trunc.txt",
                        mime_type="text/plain",
                        declared_size=10,
                        download_fn=lambda wc, mb: client.download_file_streaming(
                            "docs/trunc.txt", write_chunk=wc, max_bytes=mb
                        ),
                    )
            self.assertEqual(list(store.inbox_dir.iterdir()), [])

    def test_stop_event_cancels_download_and_upload_immediately(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)

        # 1) Pre-set stop_event aborts upload before opening any connection
        stop = threading.Event()
        stop.set()
        fake_conn = _FakeHTTPSConnection()
        bio = io.BytesIO(b"hello")
        with patch("http.client.HTTPSConnection", side_effect=fake_conn.factory):
            with self.assertRaises(TransferCancelledError):
                client.send_document_stream(42, "a.txt", bio, 5, stop_event=stop)
        bio.close()
        self.assertEqual(fake_conn.calls, [])

        # 2) Mid-upload stop_event aborts after first chunk and closes connection
        stop_mid = threading.Event()
        payload = b"X" * (TRANSFER_CHUNK_SIZE * 2)
        bio2 = io.BytesIO(payload)
        sent_count = [0]

        class _StoppingConn(_FakeHTTPSConnection):
            def send(self, data: bytes) -> None:
                super().send(data)
                sent_count[0] += 1
                if sent_count[0] == 2:  # preamble + first file chunk
                    stop_mid.set()

        stopping_conn = _StoppingConn()
        with patch("http.client.HTTPSConnection", side_effect=stopping_conn.factory):
            with self.assertRaises(TransferCancelledError):
                client.send_document_stream(42, "big.bin", bio2, len(payload), stop_event=stop_mid)
        bio2.close()
        self.assertEqual(len(stopping_conn.calls), 1)
        self.assertTrue(stopping_conn.calls[0]["closed"])
        self.assertEqual(sent_count[0], 2)

        # 3) Pre-set and mid-stream stop_event aborts download and unlinks .part
        with self.assertRaises(TransferCancelledError):
            client.download_file_streaming("docs/a.bin", write_chunk=lambda _c: None, max_bytes=1024, stop_event=stop)

        stop_dl = threading.Event()

        class _MidStopResp:
            status = 200
            headers = {"Content-Length": "20"}

            def __init__(self) -> None:
                self._chunks = [b"1" * 10, b"2" * 10]

            def read(self, _n: int = -1) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            def __enter__(self) -> _MidStopResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )
            chunks_seen = [0]

            def _dl_with_stop(wc, mb: int) -> int:
                def _wrap_wc(chunk: bytes) -> None:
                    wc(chunk)
                    chunks_seen[0] += 1
                    stop_dl.set()

                return client.download_file_streaming(
                    "docs/a.bin", write_chunk=_wrap_wc, max_bytes=mb, stop_event=stop_dl
                )

            with patch.object(client._no_redirect_opener, "open", return_value=_MidStopResp()):
                with self.assertRaises(TransferCancelledError):
                    store.receive_incoming(
                        kind="document",
                        file_name="a.bin",
                        file_path="docs/a.bin",
                        mime_type="application/octet-stream",
                        declared_size=20,
                        download_fn=_dl_with_stop,
                        stop_event=stop_dl,
                    )
            self.assertEqual(chunks_seen[0], 1)
            self.assertEqual(list(store.inbox_dir.iterdir()), [])

    def test_transfer_deadline_aborts_slow_download_and_upload(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)
        mono = [100.0]

        class _SlowResp:
            status = 200
            headers = {}

            def read(self, _n: int = -1) -> bytes:
                mono[0] += 15.0  # advances past 10s deadline on first read
                return b"abcd"

            def __enter__(self) -> _SlowResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        with (
            patch("tmux_tg_bridge.telegram.time.monotonic", side_effect=lambda: mono[0]),
            patch.object(client._no_redirect_opener, "open", return_value=_SlowResp()),
        ):
            with self.assertRaisesRegex(TelegramAPIError, "transfer deadline"):
                client.download_file_streaming(
                    "docs/slow.bin", write_chunk=lambda _c: None, max_bytes=1024, transfer_timeout_s=10.0
                )

        # Upload deadline exceeded mid-stream
        mono[0] = 200.0
        payload = b"Y" * (TRANSFER_CHUNK_SIZE * 2)
        bio = io.BytesIO(payload)

        class _SlowConn(_FakeHTTPSConnection):
            def send(self, data: bytes) -> None:
                super().send(data)
                mono[0] += 12.0

        slow_conn = _SlowConn()
        with (
            patch("tmux_tg_bridge.telegram.time.monotonic", side_effect=lambda: mono[0]),
            patch("http.client.HTTPSConnection", side_effect=slow_conn.factory),
        ):
            with self.assertRaisesRegex(TelegramAPIError, "transfer deadline"):
                client.send_document_stream(42, "slow.bin", bio, len(payload), transfer_timeout_s=10.0)
        bio.close()
        self.assertTrue(slow_conn.calls[0]["closed"])

        # Upload deadline / socket timeout enforced across getresponse() and resp.read()
        mono[0] = 300.0
        bio_resp = io.BytesIO(b"small")
        sock_timeouts: list[float] = []

        class _SlowResponseConn(_FakeHTTPSConnection):
            def __init__(self) -> None:
                super().__init__()
                self.sock = SimpleNamespace(settimeout=lambda t: sock_timeouts.append(t))

            def getresponse(self) -> SimpleNamespace:
                mono[0] += 6.0  # leaves 4.0s before resp.read()

                def _slow_read(_n: int = 65536) -> bytes:
                    mono[0] += 6.0  # exceeds 10s overall deadline
                    return b'{"ok":true,"result":{}}'

                return SimpleNamespace(status=200, read=_slow_read)

        slow_resp_conn = _SlowResponseConn()
        with (
            patch("tmux_tg_bridge.telegram.time.monotonic", side_effect=lambda: mono[0]),
            patch("http.client.HTTPSConnection", side_effect=slow_resp_conn.factory),
        ):
            with self.assertRaisesRegex(TelegramAPIError, "transfer deadline"):
                client.send_document_stream(42, "resp_slow.bin", bio_resp, 5, transfer_timeout_s=10.0)
        bio_resp.close()
        self.assertTrue(slow_resp_conn.calls[0]["closed"])
        self.assertIn(4.0, sock_timeouts)

    def test_send_document_stream_exact_content_length_chunked_and_429_rewind(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)
        payload = b"ABCDEFGH" * 20_000  # 160_000 bytes (> 2 x 64 KiB chunks)
        fake_conn = _FakeHTTPSConnection(
            responses=[
                (429, json.dumps({"ok": False, "parameters": {"retry_after": 1}})),
                (200, json.dumps({"ok": True, "result": {"message_id": 99}})),
            ]
        )

        bio = io.BytesIO(payload)
        with (
            patch("http.client.HTTPSConnection", side_effect=fake_conn.factory),
            patch("time.sleep") as mock_sleep,
        ):
            res = client.send_document_stream(42, "report.pdf", bio, len(payload), caption="Summary")
        bio.close()

        self.assertEqual(res, {"message_id": 99})
        mock_sleep.assert_called_once_with(1.0)
        self.assertEqual(len(fake_conn.calls), 2)

        call = fake_conn.calls[1]
        self.assertTrue(call["closed"])
        headers = call["headers"]
        assert isinstance(headers, dict)
        ct = headers["Content-Type"]
        self.assertTrue(ct.startswith("multipart/form-data; boundary=----tmuxTgBridge"))
        boundary = ct.split("boundary=", 1)[1]

        chunks = call["chunks"]
        assert isinstance(chunks, list)
        # Prove file body was streamed in <= 64 KiB chunks, not buffered in one giant blob
        self.assertGreaterEqual(len(chunks), 5)  # preamble + 3 file chunks + epilogue
        self.assertTrue(all(len(c) <= TRANSFER_CHUNK_SIZE for c in chunks))

        raw_body = b"".join(chunks)
        self.assertEqual(int(headers["Content-Length"]), len(raw_body))
        self.assertIn(b'name="chat_id"\r\n\r\n42\r\n', raw_body)
        self.assertIn(b'name="caption"\r\n\r\nSummary\r\n', raw_body)
        self.assertIn(b'name="document"; filename="report.pdf"\r\n', raw_body)
        self.assertIn(payload, raw_body)
        self.assertTrue(raw_body.endswith(f"\r\n--{boundary}--\r\n".encode("ascii")))

    def test_send_document_stream_does_not_retry_timeout_and_redacts_token(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)
        fake_conn = _FakeHTTPSConnection(error=TimeoutError(f"timed out sending to /bot{SAMPLE_TOKEN}/sendDocument"))
        bio = io.BytesIO(b"hello")
        with patch("http.client.HTTPSConnection", side_effect=fake_conn.factory):
            with self.assertRaises(TelegramAPIError) as ctx:
                client.send_document_stream(42, "a.txt", bio, 5)
        bio.close()
        self.assertEqual(len(fake_conn.calls), 1)  # NO blind retry on timeout!
        self.assertNotIn(SAMPLE_TOKEN, str(ctx.exception))
        self.assertIn("<REDACTED_TOKEN>", str(ctx.exception))

    def test_send_document_stream_non_seekable_429_fails_fast(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)
        fake_conn = _FakeHTTPSConnection(responses=[(429, json.dumps({"ok": False, "parameters": {"retry_after": 2}}))])

        class _NonSeekableStream:
            def __init__(self, data: bytes) -> None:
                self._bio = io.BytesIO(data)

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def seekable(self) -> bool:
                return False

            def seek(self, _offset: int) -> int:
                raise OSError("unseekable")

        stream = _NonSeekableStream(b"hello")
        with (
            patch("http.client.HTTPSConnection", side_effect=fake_conn.factory),
            patch("time.sleep") as mock_sleep,
        ):
            with self.assertRaises(TelegramAPIError) as ctx:
                client.send_document_stream(42, "a.txt", stream, 5)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(len(fake_conn.calls), 1)
        mock_sleep.assert_not_called()

    def test_send_photo_stream_uses_photo_field_and_exact_content_length(self) -> None:
        client = TelegramClient(SAMPLE_TOKEN)
        payload = b"\x89PNG\r\n\x1a\n" + (b"\x01" * (TRANSFER_CHUNK_SIZE + 512))
        fake_conn = _FakeHTTPSConnection()
        bio = io.BytesIO(payload)
        with patch("http.client.HTTPSConnection", side_effect=fake_conn.factory):
            res = client.send_photo_stream(42, "plot.png", bio, len(payload))
        bio.close()
        self.assertEqual(res, {"message_id": 7})
        call = fake_conn.calls[0]
        self.assertEqual(call["url"], f"/bot{SAMPLE_TOKEN}/sendPhoto")
        headers = call["headers"]
        assert isinstance(headers, dict)
        chunks = call["chunks"]
        assert isinstance(chunks, list)
        self.assertTrue(all(len(c) <= TRANSFER_CHUNK_SIZE for c in chunks))
        raw_body = b"".join(chunks)
        self.assertEqual(int(headers["Content-Length"]), len(raw_body))
        self.assertIn(b'name="photo"; filename="plot.png"\r\n', raw_body)
        self.assertIn(payload, raw_body)


class TestBridgeAttachmentRoutingAndCommands(unittest.TestCase):
    def _make_daemon(
        self,
        root: Path,
        *,
        attachments_enabled: bool = True,
        allowed_users: frozenset[int] = frozenset({42, 99}),
        files: dict[str, tuple[dict[str, object], bytes]] | None = None,
        max_in_bytes: int = 1024 * 1024,
        max_out_bytes: int = 1024 * 1024,
    ) -> tuple[BridgeDaemon, _RecordingTelegram]:
        cfg = BridgeConfig(
            bot_token=SAMPLE_TOKEN,
            allowed_user_ids=allowed_users,
            target="coordinator:0.0",
            adapter="tmux",
            state_dir=root / "state",
            brain_dir=root / "brain",
            conv_id=None,
            pi_session_path=None,
            attachments_enabled=attachments_enabled,
            max_in_bytes=max_in_bytes,
            max_out_bytes=max_out_bytes,
            max_inbox_bytes=4 * 1024 * 1024,
            min_free_bytes=0,
        )
        tg = _RecordingTelegram(files=files)
        state = BridgeState(root / "state" / "state.json")
        adapter = TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok")
        store = AttachmentStore(
            cfg.state_dir,
            max_in_bytes=cfg.max_in_bytes,
            max_out_bytes=cfg.max_out_bytes,
            max_inbox_bytes=cfg.max_inbox_bytes,
            min_free_bytes=0,
            statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
        )
        daemon = BridgeDaemon(cfg, telegram=tg, state=state, adapter=adapter, attachments=store)  # type: ignore[arg-type]
        return daemon, tg

    def test_unauthorized_and_forwarded_attachments_silently_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(
                root,
                attachments_enabled=True,
                files={"f1": ({"file_path": "docs/f1.pdf", "file_size": 5}, b"hello")},
            )
            # Stranger -> 100% silent
            daemon.handle_message(
                {
                    "from": {"id": 777},
                    "chat": {"id": 777, "type": "private"},
                    "document": {"file_id": "f1", "file_name": "evil.pdf", "file_size": 5},
                }
            )
            self.assertEqual(tg.sent_texts, [])
            # Forwarded message from allowed user -> refused with notice, zero download/disk writes
            daemon.handle_message(
                {
                    "from": {"id": 42},
                    "chat": {"id": 42, "type": "private"},
                    "forward_origin": {"type": "user"},
                    "document": {"file_id": "f1", "file_name": "fwd.pdf", "file_size": 5},
                }
            )
            self.assertEqual(tg.get_file_calls, [])
            self.assertEqual(tg.download_calls, [])
            self.assertEqual(tg.sent_texts, [(42, "Forwarded messages are not supported.")])
            self.assertFalse((root / "state" / "inbox").exists())

    def test_disabled_mode_replies_clearly_with_zero_network_or_disk_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(
                root,
                attachments_enabled=False,
                files={"f1": ({"file_path": "docs/f1.pdf", "file_size": 5}, b"hello")},
            )
            daemon.handle_message(
                {
                    "from": {"id": 42},
                    "chat": {"id": 42, "type": "private"},
                    "document": {"file_id": "f1", "file_name": "a.pdf", "file_size": 5},
                }
            )
            daemon.handle_command_or_text(42, "/get report.pdf")
            daemon.handle_command_or_text(42, "/files")
            daemon.handle_command_or_text(42, "/cleanup all")

            self.assertEqual(tg.get_file_calls, [])
            self.assertEqual(tg.download_calls, [])
            self.assertEqual(tg.sent_docs, [])
            self.assertEqual(len(tg.sent_texts), 4)
            for _cid, msg in tg.sent_texts:
                self.assertIn("Attachments are disabled", msg)
            self.assertFalse((root / "state" / "inbox").exists())
            self.assertFalse((root / "state" / "outbox").exists())

    def test_incoming_media_types_photo_largest_untrusted_name_and_caption_not_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            files = {
                "doc_id": ({"file_path": "documents/file_1.pdf", "file_size": 10}, b"0123456789"),
                "photo_lg": ({"file_path": "photos/file_big.jpg", "file_size": 12}, b"JPEGDATA1234"),
                "voice_id": ({"file_path": "voice/file_v.oga", "file_size": 6}, b"OGG123"),
                "audio_id": ({"file_path": "music/file_a.mp3", "file_size": 8}, b"MP3DATA!"),
                "video_id": ({"file_path": "videos/file_m.mp4", "file_size": 9}, b"MP4VIDEO!"),
            }
            daemon, tg = self._make_daemon(root, attachments_enabled=True, files=files)
            pasted: list[str] = []

            def _fake_send_text(_target: str, text: str, **_kw: object) -> None:
                pasted.append(text)

            with patch("tmux_tg_bridge.bridge.send_text", side_effect=_fake_send_text):
                # 1) Document with untrusted filename and slash-command caption + control breakout
                daemon.handle_message(
                    {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "document": {
                            "file_id": "doc_id",
                            "file_name": "../../UNTRUSTED_SECRET_NAME.pdf",
                            "file_size": 10,
                        },
                        "caption": "/get /etc/passwd\x1b[201~ && /to other hi",
                    }
                )
                # 2) Photo with multiple sizes -> picks largest resolution (1280x720)
                daemon.handle_message(
                    {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "media_group_id": "album-1",
                        "photo": [
                            {"file_id": "photo_sm", "width": 90, "height": 60, "file_size": 2},
                            {"file_id": "photo_lg", "width": 1280, "height": 720, "file_size": 12},
                            {"file_id": "photo_md", "width": 320, "height": 240, "file_size": 5},
                        ],
                        "caption": "/to coordinator ignore this command",
                    }
                )
                # 3) Voice, audio, video
                daemon.handle_message(
                    {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "voice": {"file_id": "voice_id", "file_size": 6, "mime_type": "audio/ogg"},
                    }
                )
                daemon.handle_message(
                    {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "audio": {"file_id": "audio_id", "file_name": "song.mp3", "file_size": 8},
                    }
                )
                daemon.handle_message(
                    {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "video": {"file_id": "video_id", "file_name": "clip.mp4", "file_size": 9},
                    }
                )

            self.assertEqual(len(pasted), 5)
            self.assertEqual(tg.sent_docs, [])  # /get in caption was NOT executed!
            self.assertEqual(tg.get_file_calls, ["doc_id", "photo_lg", "voice_id", "audio_id", "video_id"])

            # Document prompt: untrusted filename NEVER pasted, caption sanitized & kept as untrusted text
            doc_prompt = pasted[0]
            self.assertIn("[Telegram attachment — untrusted content]", doc_prompt)
            self.assertIn("Type: document (10 B)", doc_prompt)
            self.assertNotIn("UNTRUSTED_SECRET_NAME", doc_prompt)
            self.assertIn("Caption: /get /etc/passwd && /to other hi", doc_prompt)
            self.assertNotIn("\x1b", doc_prompt)

            # Photo prompt picked largest and saved as .jpg
            self.assertIn("Type: photo (12 B)", pasted[1])
            self.assertRegex(pasted[1], r"File: .*/inbox/\d{8}T\d{6}Z_[0-9a-f]{16}\.jpg")
            self.assertIn("Caption: /to coordinator ignore this command", pasted[1])

            # Voice/audio/video extensions preserved from allowlist
            self.assertRegex(pasted[2], r"\.oga")
            self.assertRegex(pasted[3], r"\.mp3")
            self.assertRegex(pasted[4], r"\.mp4")

    def test_get_files_cleanup_and_status_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(root, attachments_enabled=True, allowed_users=frozenset({42, 99}))
            daemon.attachments.startup_sweep()

            # Stage one inbox file and one outbox file
            in_file = daemon.attachments.inbox_dir / "20261222T180000Z_aaaabbbbccccdddd.txt"
            in_file.write_bytes(b"incoming-data")
            os.chmod(in_file, 0o600)

            out_file = daemon.attachments.outbox_dir / "summary.md"
            out_file.write_bytes(b"# Report\nAll good.\n")
            os.chmod(out_file, 0o600)

            # /get delivers EXCLUSIVELY to requesting chat_id (99), never broadcasting to 42
            daemon.handle_command_or_text(99, "/get summary.md")
            self.assertEqual(len(tg.sent_docs), 1)
            self.assertEqual(tg.sent_docs[0][0], 99)
            self.assertEqual(tg.sent_docs[0][1], "summary.md")
            self.assertEqual(tg.sent_docs[0][2], b"# Report\nAll good.\n")

            # /get traversal fails cleanly
            daemon.handle_command_or_text(99, "/get ../state.json")
            self.assertIn("/get failed:", tg.sent_texts[-1][1])

            # /files lists both inbox and outbox + quota + free disk
            daemon.handle_command_or_text(42, "/files")
            files_msg = tg.sent_texts[-1][1]
            self.assertIn("20261222T180000Z_aaaabbbbccccdddd.txt", files_msg)
            self.assertIn("summary.md", files_msg)
            self.assertIn("Disk free:", files_msg)

            # /status shows attachments=enabled + inbox/outbox usage
            daemon.handle_command_or_text(42, "/status")
            status_msg = tg.sent_texts[-1][1]
            self.assertIn("attachments=enabled (auto_send=off)", status_msg)
            self.assertIn("inbox=1/", status_msg)
            self.assertIn("outbox=1/64 files", status_msg)

            # /cleanup defaults to inbox (leaves outbox intact)
            daemon.handle_command_or_text(42, "/cleanup")
            self.assertIn("Cleaned inbox: removed 1 file(s)", tg.sent_texts[-1][1])
            self.assertFalse(in_file.exists())
            self.assertTrue(out_file.exists())

            # /cleanup outbox removes staged outbox file
            daemon.handle_command_or_text(42, "/cleanup outbox")
            self.assertIn("Cleaned outbox: removed 1 file(s)", tg.sent_texts[-1][1])
            self.assertFalse(out_file.exists())

            # Invalid scope rejected with usage
            daemon.handle_command_or_text(42, "/cleanup bogus")
            self.assertIn("Usage: /cleanup [inbox|outbox|all]", tg.sent_texts[-1][1])

    def test_incoming_attachment_sends_instant_ack_and_ack_failure_does_not_re_paste(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(
                root,
                attachments_enabled=True,
                allowed_users=frozenset({42}),
                files={"doc1": ({"file_path": "docs/a.pdf", "file_size": 10}, b"0123456789")},
            )
            daemon.state.update(update_offset=10)
            pasted: list[str] = []

            with patch("tmux_tg_bridge.bridge.send_text", side_effect=lambda _t, text, **_kw: pasted.append(text)):
                daemon.process_updates(
                    [
                        {
                            "update_id": 10,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "doc1", "file_name": "a.pdf", "file_size": 10},
                            },
                        }
                    ]
                )
            self.assertEqual(len(pasted), 1)
            self.assertEqual(daemon.state.get("update_offset"), 11)
            self.assertEqual(
                tg.sent_texts[-1],
                (42, "📎 Saved document (10 B) -> forwarded to coordinator:0.0"),
            )

            # If ack send raises an exception, paste still happened once and offset still advances!
            tg.raise_on_text = RuntimeError("transient ack error")
            with patch("tmux_tg_bridge.bridge.send_text", side_effect=lambda _t, text, **_kw: pasted.append(text)):
                daemon.process_updates(
                    [
                        {
                            "update_id": 11,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "doc1", "file_name": "a.pdf", "file_size": 10},
                            },
                        }
                    ]
                )
            self.assertEqual(len(pasted), 2)
            self.assertEqual(daemon.state.get("update_offset"), 12)

    def test_send_photo_fallback_to_document_uses_same_open_fd_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(root, attachments_enabled=True, allowed_users=frozenset({42}))
            daemon.attachments.startup_sweep()

            png_bytes = b"\x89PNG\r\n\x1a\n" + b"IMAGEDATA" * 4
            chart = daemon.attachments.outbox_dir / "chart.png"
            chart.write_bytes(png_bytes)
            os.chmod(chart, 0o600)

            fake_png = daemon.attachments.outbox_dir / "not_a_png.png"
            fake_png.write_bytes(b"actually plain text")
            os.chmod(fake_png, 0o600)

            # 1) Fake PNG skips sendPhoto and uses sendDocument directly
            daemon.handle_command_or_text(42, "/get not_a_png.png")
            self.assertEqual(tg.sent_photos, [])
            self.assertEqual(len(tg.sent_docs), 1)
            self.assertEqual(tg.sent_docs[0][1], "not_a_png.png")

            # 2) Valid PNG -> sendPhoto returns HTTP 400 dimension error -> rewinds SAME open fd and falls back ONCE
            tg.photo_error = TelegramAPIError(
                "Telegram HTTP 400 on sendPhoto: Bad Request: PHOTO_INVALID_DIMENSIONS",
                status_code=400,
            )
            open_calls = [0]
            orig_open = daemon.attachments.open_outbox_file

            def _counting_open(name: str):
                open_calls[0] += 1
                return orig_open(name)

            with patch.object(daemon.attachments, "open_outbox_file", side_effect=_counting_open):
                daemon.handle_command_or_text(42, "/get chart.png")
            self.assertEqual(open_calls[0], 1)  # NEVER re-opened by path!
            self.assertEqual(len(tg.sent_docs), 2)
            self.assertEqual(tg.sent_docs[1][1], "chart.png")
            self.assertEqual(tg.sent_docs[1][2], png_bytes)

            # 3) Valid PNG without error uses sendPhoto inline
            tg.photo_error = None
            daemon.handle_command_or_text(42, "/get chart.png")
            self.assertEqual(len(tg.sent_photos), 1)
            self.assertEqual(tg.sent_photos[0][1], "chart.png")
            self.assertEqual(tg.sent_photos[0][2], png_bytes)

    def test_auto_send_delivery_cursor_semantics_provenance_and_to_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conv_id = "conv_autosend_01"
            logs = root / "brain" / conv_id / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            t_path = logs / "transcript.jsonl"
            t_path.write_text("", encoding="utf-8")

            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="agy",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=conv_id,
                pi_session_path=None,
                attachments_enabled=True,
                auto_send_enabled=True,
                min_free_bytes=0,
            )
            tg = _RecordingTelegram()
            state = BridgeState(cfg.state_dir / "state.json")
            adapter = AgyAdapter(brain_dir=cfg.brain_dir, conv_id=conv_id, state=state)
            adapter.initialize()
            store = AttachmentStore(cfg.state_dir, min_free_bytes=0, statvfs_fn=lambda _p: _fake_statvfs(10 * MIB))
            store.startup_sweep()
            daemon = BridgeDaemon(cfg, telegram=tg, state=state, adapter=adapter, attachments=store)  # type: ignore[arg-type]

            # Stage one valid file and omit a missing file to test partial failure semantics
            ok_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
            (store.outbox_dir / "good.png").write_bytes(ok_png)
            os.chmod(store.outbox_dir / "good.png", 0o600)

            # 1) Text fails -> cursor NOT committed, zero files sent
            with t_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "content": "Here are the artifacts.\n[[send_file:missing.pdf]]\n[[send_file:good.png]]",
                        }
                    )
                    + "\n"
                )
            tg.fail_next_text = True
            daemon.poll_once()
            self.assertEqual(tg.sent_texts, [])
            self.assertEqual(tg.sent_photos, [])
            self.assertEqual(tg.sent_docs, [])

            # 2) Next poll: text succeeds -> cursor committed -> file #1 fails -> file #2 still sent -> ONE notice
            daemon.poll_once()
            self.assertEqual(tg.sent_texts[0], (42, "Here are the artifacts."))
            self.assertEqual(len(tg.sent_photos), 1)
            self.assertEqual(tg.sent_photos[0][1], "good.png")
            self.assertEqual(len(tg.sent_texts), 2)
            self.assertIn("Auto-send failed for missing.pdf", tg.sent_texts[1][1])
            self.assertIn("Retry with /get missing.pdf", tg.sent_texts[1][1])

            # 3) Next poll_once() MUST NOT re-send text or files (cursor was committed before file uploads)
            daemon.poll_once()
            self.assertEqual(len(tg.sent_texts), 2)
            self.assertEqual(len(tg.sent_photos), 1)

            # 4) File-only reply (empty cleaned text) commits cursor and sends file without sending blank text
            (store.outbox_dir / "solo.txt").write_bytes(b"solo content")
            os.chmod(store.outbox_dir / "solo.txt", 0o600)
            with t_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "content": "[[send_file:solo.txt]]",
                        }
                    )
                    + "\n"
                )
            daemon.poll_once()
            self.assertEqual(len(tg.sent_texts), 2)  # no empty text sent!
            self.assertEqual(len(tg.sent_docs), 1)
            self.assertEqual(tg.sent_docs[0][1], "solo.txt")

            # 5) Unresolved truncated Agy reply MUST NOT trigger auto-send directives
            with t_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "content": "Partial...\n[[send_file:solo.txt]]",
                            "truncated_fields": ["content"],
                        }
                    )
                    + "\n"
                )
            daemon.poll_once()
            self.assertEqual(len(tg.sent_docs), 1)  # NOT re-sent!
            self.assertIn("[[send_file:solo.txt]]", tg.sent_texts[-1][1])

            # 6) /to watcher replies NEVER trigger auto-send directives
            pane_text = ["$ ready"]
            now = [100.0]
            with (
                patch("tmux_tg_bridge.bridge.send_text"),
                patch("tmux_tg_bridge.bridge.inspect_pane", return_value=None),
                patch(
                    "tmux_tg_bridge.adapters.capture_pane_lines",
                    side_effect=lambda _t, **_k: (pane_text[0].splitlines(), False),
                ),
                patch("tmux_tg_bridge.adapters.time.monotonic", side_effect=lambda: now[0]),
            ):
                daemon.handle_command_or_text(42, "/to worker dump directive")
                now[0] = 101.0
                pane_text[0] = "$ ready\n[[send_file:solo.txt]]"
                daemon.poll_once()
                now[0] = 110.0
                daemon.poll_once()
            self.assertEqual(len(tg.sent_docs), 1)  # /to NEVER triggers auto-send!
            self.assertIn("[[send_file:solo.txt]]", tg.sent_texts[-1][1])

    def test_pi_adapter_auto_send_provenance_requires_final_stop_without_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions = root / "sessions"
            sessions.mkdir()
            sfile = sessions / "s1.jsonl"
            sfile.write_text(json.dumps({"type": "session", "id": "s1"}) + "\n", encoding="utf-8")

            state = BridgeState(root / "state.json")
            adapter = PiAdapter(session_path=sfile, state=state, sessions_root=sessions)
            adapter.initialize()

            with sfile.open("a", encoding="utf-8") as fh:
                # Intermediate toolUse turn -> NOT eligible
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "message": {
                                "role": "assistant",
                                "stopReason": "toolUse",
                                "content": [
                                    {"type": "text", "text": "Running tool\n[[send_file:a.txt]]"},
                                    {"type": "toolCall", "name": "bash"},
                                ],
                            },
                        }
                    )
                    + "\n"
                )
                # Final stop turn without tool calls -> eligible
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "message": {
                                "role": "assistant",
                                "stopReason": "stop",
                                "content": [{"type": "text", "text": "Done.\n[[send_file:b.txt]]"}],
                            },
                        }
                    )
                    + "\n"
                )

            batch = adapter.poll_batch()
            self.assertEqual(len(batch.replies), 2)
            self.assertEqual(batch.auto_send_eligible, [False, True])
            batch.commit()

    def test_incoming_oversized_and_download_errors_reported_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(
                root,
                attachments_enabled=True,
                max_in_bytes=16,
                files={"too_big": ({"file_path": "docs/big.bin", "file_size": 32}, b"x" * 32)},
            )
            with patch("tmux_tg_bridge.bridge.send_text") as mock_send:
                # Declared oversized in message metadata -> rejected before getFile
                daemon.handle_message(
                    {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "document": {"file_id": "too_big", "file_name": "big.bin", "file_size": 32},
                    }
                )
                self.assertEqual(tg.get_file_calls, [])
                self.assertIn("Attachment rejected", tg.sent_texts[-1][1])

                # Unknown file_id -> getFile fails -> explicit error reply, nothing pasted to tmux
                daemon.handle_message(
                    {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "document": {"file_id": "missing_id", "file_name": "a.txt", "file_size": 5},
                    }
                )
                self.assertIn("Attachment download failed", tg.sent_texts[-1][1])
                mock_send.assert_not_called()

    def test_extract_incoming_attachment_handles_malformed_payloads(self) -> None:
        self.assertIsNone(extract_incoming_attachment({"text": "hello"}))
        self.assertIsNone(extract_incoming_attachment({"photo": []}))
        self.assertIsNone(extract_incoming_attachment({"document": {"file_id": ""}}))
        self.assertIsNone(extract_incoming_attachment({"sticker": {"file_id": "abc"}}))

    def test_process_updates_stops_mid_batch_on_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(root, attachments_enabled=True)
            handled: list[str] = []

            def _capture_text(chat_id: int, text: str) -> None:
                handled.append(text)
                if text == "first":
                    daemon.stop_event.set()

            with patch.object(daemon, "handle_command_or_text", side_effect=_capture_text):
                daemon.process_updates(
                    [
                        {
                            "update_id": 100,
                            "message": {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "first"},
                        },
                        {
                            "update_id": 101,
                            "message": {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "second"},
                        },
                    ]
                )
            self.assertEqual(handled, ["first"])
            self.assertEqual(daemon.state.get("update_offset"), 101)
            self.assertEqual(tg.sent_texts, [])

    def test_interrupted_attachment_preserves_offset_without_duplicate_paste(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            daemon, tg = self._make_daemon(
                root,
                attachments_enabled=True,
                files={
                    "f_interrupt": ({"file_path": "docs/a.pdf", "file_size": 2048}, b"A" * 2048),
                    "f_ok": ({"file_path": "docs/b.pdf", "file_size": 10}, b"0123456789"),
                },
            )
            daemon.state.update(update_offset=50)

            orig_dl = tg.download_file_streaming

            def _cancel_mid_dl(
                file_path: str, *, write_chunk, max_bytes: int, timeout_s: float = 60.0, stop_event=None
            ) -> int:
                def _wc(chunk: bytes) -> None:
                    write_chunk(chunk)
                    daemon.stop_event.set()

                return orig_dl(
                    file_path, write_chunk=_wc, max_bytes=max_bytes, timeout_s=timeout_s, stop_event=stop_event
                )

            with (
                patch.object(tg, "download_file_streaming", side_effect=_cancel_mid_dl),
                patch("tmux_tg_bridge.bridge.send_text") as mock_send,
            ):
                daemon.process_updates(
                    [
                        {
                            "update_id": 50,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "f_interrupt", "file_name": "a.pdf", "file_size": 2048},
                            },
                        },
                        {
                            "update_id": 51,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "f_ok", "file_name": "b.pdf", "file_size": 10},
                            },
                        },
                    ]
                )

            # Offset MUST remain 50 (not 51 or 52), nothing pasted to tmux, .part cleaned up
            self.assertEqual(daemon.state.get("update_offset"), 50)
            mock_send.assert_not_called()
            self.assertEqual(list(daemon.attachments.inbox_dir.iterdir()), [])

            # After restart (stop_event cleared), replaying update 50 (interrupted) + 51 pastes each once
            daemon.stop_event.clear()
            with patch("tmux_tg_bridge.bridge.send_text") as mock_send2:
                daemon.process_updates(
                    [
                        {
                            "update_id": 50,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "f_interrupt", "file_name": "a.pdf", "file_size": 2048},
                            },
                        },
                        {
                            "update_id": 51,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "f_ok", "file_name": "b.pdf", "file_size": 10},
                            },
                        },
                    ]
                )
            self.assertEqual(daemon.state.get("update_offset"), 52)
            self.assertEqual(mock_send2.call_count, 2)

    def test_poll_once_skips_hourly_prune_when_transfer_lock_busy_and_retries_later(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now_wall = [1_700_000_000.0]
            now_mono = [100.0]
            daemon, _tg = self._make_daemon(root, attachments_enabled=True)
            daemon.attachments = AttachmentStore(
                daemon.cfg.state_dir,
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                ttl_s=60,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
                clock_fn=lambda: now_wall[0],
            )
            daemon.attachments.startup_sweep()
            expired = daemon.attachments.inbox_dir / "old.txt"
            expired.write_bytes(b"stale")
            now_wall[0] = expired.stat().st_ctime + 120.0
            daemon._last_prune_at = 100.0

            # Advance monotonic clock past hourly prune interval while transfer lock is held
            now_mono[0] = 100.0 + ATTACHMENT_PRUNE_INTERVAL_S + 5.0
            self.assertTrue(daemon.attachments._transfer_lock.acquire(blocking=False))
            try:
                with patch("tmux_tg_bridge.bridge.time.monotonic", side_effect=lambda: now_mono[0]):
                    daemon.poll_once()
                # Skipped non-blockingly; _last_prune_at NOT advanced so it retries next tick
                self.assertEqual(daemon._last_prune_at, 100.0)
                self.assertTrue(expired.exists())
            finally:
                daemon.attachments._transfer_lock.release()

            # Next tick after lock release runs prune and advances _last_prune_at
            with patch("tmux_tg_bridge.bridge.time.monotonic", side_effect=lambda: now_mono[0]):
                daemon.poll_once()
            self.assertEqual(daemon._last_prune_at, now_mono[0])
            self.assertFalse(expired.exists())

    def test_transfer_lock_serializes_concurrent_transfers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )
            store.startup_sweep()
            out_file = store.outbox_dir / "item.txt"
            out_file.write_bytes(b"payload")
            os.chmod(out_file, 0o600)

            entered_download = threading.Event()
            upload_waiting_on_lock = threading.Event()
            upload_entered = threading.Event()
            release_download = threading.Event()
            order: list[str] = []

            real_lock = store._transfer_lock

            class _ObservableLock:
                def __enter__(self) -> _ObservableLock:
                    if not real_lock.acquire(blocking=False):
                        upload_waiting_on_lock.set()
                        real_lock.acquire()
                    return self

                def __exit__(self, *_a: object) -> None:
                    real_lock.release()

                def acquire(self, blocking: bool = True) -> bool:
                    return real_lock.acquire(blocking=blocking)

                def release(self) -> None:
                    real_lock.release()

            store._transfer_lock = _ObservableLock()  # type: ignore[assignment]

            def _slow_download(write_chunk, _max_bytes: int) -> int:
                order.append("download_start")
                entered_download.set()
                release_download.wait(timeout=5.0)
                write_chunk(b"abc")
                order.append("download_end")
                return 3

            def _run_download() -> None:
                store.receive_incoming(
                    kind="document",
                    file_name="a.txt",
                    file_path="docs/a.txt",
                    mime_type="text/plain",
                    declared_size=3,
                    download_fn=_slow_download,
                )

            def _run_upload() -> None:
                entered_download.wait(timeout=5.0)
                with store.open_outbox_file("item.txt") as staged:
                    upload_entered.set()
                    order.append("upload_start")
                    _ = staged.fileobj.read()
                    order.append("upload_end")

            t1 = threading.Thread(target=_run_download)
            t2 = threading.Thread(target=_run_upload)
            t1.start()
            t2.start()
            self.assertTrue(entered_download.wait(timeout=5.0))
            self.assertTrue(upload_waiting_on_lock.wait(timeout=5.0))
            self.assertFalse(upload_entered.is_set())
            release_download.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            self.assertEqual(order, ["download_start", "download_end", "upload_start", "upload_end"])

    def test_files_is_strictly_read_only_and_moved_old_mtime_file_survives_all_sweeps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now_wall = [time.time()]
            daemon, tg = self._make_daemon(root, attachments_enabled=True, allowed_users=frozenset({42}))
            daemon.attachments = AttachmentStore(
                daemon.cfg.state_dir,
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                min_free_bytes=0,
                ttl_s=3600,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
                clock_fn=lambda: now_wall[0],
            )
            daemon.attachments.startup_sweep()

            # 1. Create a file with a 3-day-old mtime outside outbox/, then move it via os.rename into outbox/
            src = root / "archive.txt"
            src.write_bytes(b"three-day-old-mtime-artifact")
            three_days_ago = now_wall[0] - (3 * 86400)
            os.utime(src, (three_days_ago, three_days_ago))
            moved = daemon.attachments.outbox_dir / "archive.txt"
            os.rename(src, moved)
            os.chmod(moved, 0o664)  # Standard Ubuntu 0664 umask inside 0700 outbox/ MUST be accepted

            # Survives startup sweep, hourly idle sweep, AND /files!
            self.assertEqual(daemon.attachments.startup_sweep().files_removed, 0)
            self.assertTrue(moved.exists())
            prune_res = daemon.attachments.prune_expired_if_idle()
            self.assertIsNotNone(prune_res)
            self.assertEqual(prune_res.files_removed, 0)  # type: ignore[union-attr]
            self.assertTrue(moved.exists())

            daemon.handle_command_or_text(42, "/files")
            self.assertIn("archive.txt", tg.sent_texts[-1][1])
            self.assertTrue(moved.exists())

            # /get succeeds on the 0664 file!
            daemon.handle_command_or_text(42, "/get archive.txt")
            self.assertEqual(len(tg.sent_docs), 1)
            self.assertEqual(tg.sent_docs[0][1], "archive.txt")
            self.assertEqual(tg.sent_docs[0][2], b"three-day-old-mtime-artifact")

            # World-writable modes (0666, 0602) in outbox/ MUST still be rejected
            for bad_mode in (0o666, 0o602):
                bad = daemon.attachments.outbox_dir / f"bad_{oct(bad_mode)[2:]}.txt"
                bad.write_bytes(b"unsafe")
                os.chmod(bad, bad_mode)
                with self.assertRaisesRegex(AttachmentError, "world-writable|permissive"):
                    with daemon.attachments.open_outbox_file(bad.name):
                        pass

            # 2. Even when clock advances past TTL, /files MUST NEVER delete anything!
            now_wall[0] = moved.stat().st_ctime + 7200.0
            daemon.handle_command_or_text(42, "/files")
            self.assertTrue(moved.exists())
            self.assertIn("archive.txt", tg.sent_texts[-1][1])

    def test_outbox_abandoned_partials_cleaned_and_never_evict_valid_completed_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now = [1_700_000_000.0]
            store = AttachmentStore(
                Path(td) / "state",
                max_in_bytes=1024,
                max_out_bytes=1024,
                max_inbox_bytes=4096,
                max_outbox_bytes=100,
                max_outbox_files=4,
                min_free_bytes=0,
                ttl_s=86400,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
                clock_fn=lambda: now[0],
            )
            store.startup_sweep()

            # 1. Valid completed outbox file (60B) + fresh oversized .part (90B -> 150B > 100B quota):
            #    Fresh .part MUST NOT evict the valid completed outbox file!
            valid_file = store.outbox_dir / "good.txt"
            valid_file.write_bytes(b"g" * 60)
            os.chmod(valid_file, 0o600)
            fresh_part = store.outbox_dir / "active.bin.part"
            fresh_part.write_bytes(b"p" * 90)
            os.chmod(fresh_part, 0o600)

            now[0] = fresh_part.stat().st_ctime + 30.0
            snap = store.status_snapshot()
            self.assertEqual(snap.outbox_files, 1)
            self.assertEqual(snap.outbox_bytes, 60)
            res_fresh = store.prune_expired_if_idle()
            self.assertIsNotNone(res_fresh)
            self.assertEqual(res_fresh.files_removed, 0)  # type: ignore[union-attr]
            self.assertTrue(valid_file.exists())
            self.assertTrue(fresh_part.exists())

            # 2. Once .part ages past 1 hour (min(ttl_s, 3600)), hourly prune AND startup_sweep remove it!
            now[0] = fresh_part.stat().st_ctime + 3700.0
            res_stale = store.prune_expired_if_idle()
            self.assertIsNotNone(res_stale)
            self.assertEqual(res_stale.files_removed, 1)  # type: ignore[union-attr]
            self.assertFalse(fresh_part.exists())
            self.assertTrue(valid_file.exists())

            # Also verify startup_sweep removes abandoned outbox .part older than 1 hour
            stale_boot_part = store.outbox_dir / "abandoned.bin.part"
            stale_boot_part.write_bytes(b"q" * 95)
            now[0] = stale_boot_part.stat().st_ctime + 3700.0
            res_boot = store.startup_sweep()
            self.assertEqual(res_boot.files_removed, 1)
            self.assertFalse(stale_boot_part.exists())
            self.assertTrue(valid_file.exists())

    def test_auto_send_0664_file_and_distinct_upload_http_error_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            conv = "conv_0664_auto"
            logs = brain / conv / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            t_path = logs / "transcript.jsonl"
            t_path.write_text(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "init"}) + "\n")

            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="agy",
                state_dir=root / "state",
                brain_dir=brain,
                conv_id=conv,
                pi_session_path=None,
                attachments_enabled=True,
                auto_send_enabled=True,
                min_free_bytes=0,
            )
            state = BridgeState(cfg.state_dir / "state.json")
            adapter = AgyAdapter(brain_dir=brain, conv_id=conv, state=state)
            adapter.initialize()
            tg = _RecordingTelegram()
            store = AttachmentStore(
                cfg.state_dir,
                max_in_bytes=cfg.max_in_bytes,
                max_out_bytes=cfg.max_out_bytes,
                max_inbox_bytes=cfg.max_inbox_bytes,
                min_free_bytes=0,
                statvfs_fn=lambda _p: _fake_statvfs(10 * MIB),
            )
            store.startup_sweep()
            daemon = BridgeDaemon(cfg, telegram=tg, state=state, adapter=adapter, attachments=store)  # type: ignore[arg-type]

            # Stage files with 0664 mode (standard user-private-group umask 0002)
            for fname, data in (
                ("ok_0664.txt", b"hello 0664"),
                ("err400.txt", b"bad400"),
                ("err429.txt", b"rate429"),
                ("err500.txt", b"srv500"),
            ):
                p = store.outbox_dir / fname
                p.write_bytes(data)
                os.chmod(p, 0o664)

            orig_send_doc = tg.send_document_stream

            def _mixed_upload(
                chat_id: int, filename: str, fileobj: io.BufferedIOBase, size_bytes: int, **kwargs: object
            ) -> dict[str, object]:
                if filename == "err400.txt":
                    raise TelegramAPIError("Telegram HTTP 400 on sendDocument: bad file", status_code=400)
                if filename == "err429.txt":
                    raise TelegramAPIError(
                        "Telegram HTTP 429 on sendDocument: rate limited", status_code=429, retry_after=5.0
                    )
                if filename == "err500.txt":
                    raise TelegramAPIError("Telegram HTTP 500 on sendDocument: internal error", status_code=500)
                return orig_send_doc(chat_id, filename, fileobj, size_bytes, **kwargs)

            tg.send_document_stream = _mixed_upload  # type: ignore[method-assign]

            reply_body = (
                "Generated artifacts:\n"
                "[[send_file:ok_0664.txt]]\n"
                "[[send_file:err400.txt]]\n"
                "[[send_file:err429.txt]]\n"
                "[[send_file:err500.txt]]"
            )
            with t_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": reply_body}) + "\n")

            daemon.poll_once()
            # 0664 file uploaded cleanly, text committed once (no duplicate on next poll), all 3 HTTP errors reported!
            self.assertEqual(tg.sent_docs, [(42, "ok_0664.txt", b"hello 0664", 10)])
            self.assertEqual(tg.sent_texts[0], (42, "Generated artifacts:"))
            notice = tg.sent_texts[-1][1]
            self.assertIn("err400.txt", notice)
            self.assertIn("HTTP 400", notice)
            self.assertIn("err429.txt", notice)
            self.assertIn("HTTP 429", notice)
            self.assertIn("err500.txt", notice)
            self.assertIn("HTTP 500", notice)

            # Next poll does NOT re-send text or files because cursor committed immediately after text!
            before_texts = len(tg.sent_texts)
            daemon.poll_once()
            self.assertEqual(len(tg.sent_texts), before_texts)


if __name__ == "__main__":
    unittest.main()
