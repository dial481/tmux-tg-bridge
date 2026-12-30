"""Unit & regression tests for the stateless `tmux-tg-bridge notify` CLI subcommand."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tmux_tg_bridge.bridge import EXIT_CONFIG_ERROR, parse_args
from tmux_tg_bridge.bridge import main as bridge_main
from tmux_tg_bridge.notify import MAX_MESSAGE_BYTES, MAX_SOURCE_LEN
from tmux_tg_bridge.notify import main as notify_main
from tmux_tg_bridge.telegram import SendOutcome, TelegramAPIError, TelegramClient

SAMPLE_TOKEN = "123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP"


class _FakeStream(io.StringIO):
    """Text stream with configurable `isatty()` for deterministic CLI stdin tests."""

    def __init__(self, initial: str = "", *, tty: bool = False) -> None:
        super().__init__(initial)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _BoundedBinaryStdin:
    """Fake stdin with `.buffer` that tracks how many bytes were read (detects unbounded reads)."""

    def __init__(self, data: bytes, *, tty: bool = False) -> None:
        self._raw = io.BytesIO(data)
        self._tty = tty
        self.bytes_read = 0
        self.buffer = self._TrackedBuffer(self)

    def isatty(self) -> bool:
        return self._tty

    class _TrackedBuffer:
        def __init__(self, owner: _BoundedBinaryStdin) -> None:
            self._owner = owner

        def read(self, size: int = -1) -> bytes:
            chunk = self._owner._raw.read(size)
            self._owner.bytes_read += len(chunk)
            return chunk


class _RecordingTelegram:
    """Minimal fake TelegramClient recording `send_text_outcome` calls."""

    def __init__(self, outcomes: dict[int, SendOutcome] | None = None, *, raise_exc: Exception | None = None) -> None:
        self.calls: list[tuple[int, str, bool, float]] = []
        self._outcomes = outcomes or {}
        self._raise_exc = raise_exc

    def send_text_outcome(
        self,
        chat_id: int,
        text: str,
        *,
        retries: int = 2,
        stop_event: Any = None,
        parse_markdown: bool = False,
        timeout: float = 15.0,
    ) -> SendOutcome:
        self.calls.append((chat_id, text, parse_markdown, timeout))
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._outcomes.get(chat_id, SendOutcome(status="ok"))


def _write_env(root: Path, content: str, *, mode: int = 0o600, name: str = "bridge.env") -> Path:
    env_path = root / name
    env_path.write_text(content, encoding="utf-8")
    os.chmod(env_path, mode)
    return env_path


class TestNotifyCLI(unittest.TestCase):
    def _clean_env(self, home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_")}
        env["HOME"] = str(home)
        if extra:
            env.update(extra)
        return env

    def test_backward_compatibility_daemon_cli_unchanged(self) -> None:
        args = parse_args(["--target", "coordinator:0.0", "--adapter", "pi", "--no-startup-ping"])
        self.assertEqual(args.target, "coordinator:0.0")
        self.assertEqual(args.adapter, "pi")
        self.assertTrue(args.no_startup_ping)

        # Daemon --help still exits 0 and documents daemon flags
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            bridge_main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--target", out.getvalue())
        self.assertIn("--adapter", out.getvalue())

        # Daemon --version still exits 0 and prints version; --target "notify:0.0" still parses as daemon target
        vout = io.StringIO()
        with redirect_stdout(vout), self.assertRaises(SystemExit) as cm_ver:
            bridge_main(["--version"])
        self.assertEqual(cm_ver.exception.code, 0)
        self.assertIn("tmux-tg-bridge", vout.getvalue())

        args_notify_target = parse_args(["--target", "notify:0.0"])
        self.assertEqual(args_notify_target.target, "notify:0.0")

        # Daemon invalid config still exits with EXIT_CONFIG_ERROR (78)
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing.env"
            err = io.StringIO()
            with redirect_stderr(err):
                rc = bridge_main(["--env-file", str(missing)])
            self.assertEqual(rc, EXIT_CONFIG_ERROR)

        # notify --help exits 0 and shows notify flags
        nout = io.StringIO()
        with redirect_stdout(nout), self.assertRaises(SystemExit) as cm2:
            bridge_main(["notify", "--help"])
        self.assertEqual(cm2.exception.code, 0)
        help_text = nout.getvalue()
        for flag in ("--source", "--tmux", "--env-file", "--chat-id", "--timeout", "--dry-run", "--stdin"):
            self.assertIn(flag, help_text)

    def test_positional_and_stdin_modes_and_empty_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n")

            with patch.dict(os.environ, self._clean_env(root), clear=True):
                # 1. Positional message via top-level bridge_main dispatch (no TG_BRIDGE_TARGET needed!)
                fake = _RecordingTelegram()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                ):
                    rc = bridge_main(["notify", "--env-file", str(env_path), "login expired on X"])
                self.assertEqual(rc, 0)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(fake.calls[0][0], 42)
                self.assertEqual(fake.calls[0][1], "login expired on X")
                self.assertFalse(fake.calls[0][2])

                # 2. Explicit --stdin
                fake2 = _RecordingTelegram()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2),
                    patch("sys.stdin", _FakeStream("from explicit stdin\n", tty=False)),
                ):
                    rc = notify_main(["--env-file", str(env_path), "--stdin"])
                self.assertEqual(rc, 0)
                self.assertEqual(fake2.calls[0][1], "from explicit stdin")

                # 3. Positional "-" reads stdin
                fake3 = _RecordingTelegram()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake3),
                    patch("sys.stdin", _FakeStream("from dash stdin", tty=False)),
                ):
                    rc = notify_main(["--env-file", str(env_path), "-"])
                self.assertEqual(rc, 0)
                self.assertEqual(fake3.calls[0][1], "from dash stdin")

                # 4. Omitted positional reads piped non-TTY stdin
                fake4 = _RecordingTelegram()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake4),
                    patch("sys.stdin", _FakeStream("from piped stdin", tty=False)),
                ):
                    rc = notify_main(["--env-file", str(env_path)])
                self.assertEqual(rc, 0)
                self.assertEqual(fake4.calls[0][1], "from piped stdin")

                # 5. Omitted positional on TTY fails closed (exit 2, zero network calls)
                fake5 = _RecordingTelegram()
                err = io.StringIO()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake5),
                    patch("sys.stdin", _FakeStream("", tty=True)),
                    redirect_stderr(err),
                ):
                    rc = notify_main(["--env-file", str(env_path)])
                self.assertEqual(rc, 2)
                self.assertEqual(fake5.calls, [])
                self.assertIn("message", err.getvalue().lower())

                # 6. Conflict between positional message and --stdin fails closed
                err = io.StringIO()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake5),
                    patch("sys.stdin", _FakeStream("piped", tty=False)),
                    redirect_stderr(err),
                ):
                    rc = notify_main(["--env-file", str(env_path), "--stdin", "positional"])
                self.assertEqual(rc, 2)
                self.assertEqual(fake5.calls, [])

                # 7. Empty / whitespace / control-only messages fail closed
                for bad_msg in ("", "   \n\t  ", "\x00\x07\x1b[31m\x1b[0m"):
                    err = io.StringIO()
                    with (
                        patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake5),
                        redirect_stderr(err),
                    ):
                        rc = notify_main(["--env-file", str(env_path), bad_msg])
                    self.assertEqual(rc, 2, msg=f"expected exit 2 for {bad_msg!r}")
                    self.assertEqual(fake5.calls, [])

    def test_oversized_stdin_and_positional_cap_and_control_char_stripping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n")

            with patch.dict(os.environ, self._clean_env(root), clear=True):
                # 1. Oversized binary stdin stops reading at MAX_MESSAGE_BYTES + 1 (no OOM!)
                big_stdin = _BoundedBinaryStdin(b"A" * (MAX_MESSAGE_BYTES * 4), tty=False)
                fake = _RecordingTelegram()
                err = io.StringIO()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake),
                    patch("sys.stdin", big_stdin),
                    redirect_stderr(err),
                ):
                    rc = notify_main(["--env-file", str(env_path), "--stdin"])
                self.assertEqual(rc, 2)
                self.assertEqual(big_stdin.bytes_read, MAX_MESSAGE_BYTES + 1)
                self.assertEqual(fake.calls, [])
                self.assertIn("exceeds", err.getvalue().lower())

                # 2. Exact MAX_MESSAGE_BYTES stdin succeeds
                exact_stdin = _BoundedBinaryStdin(b"B" * MAX_MESSAGE_BYTES, tty=False)
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake),
                    patch("sys.stdin", exact_stdin),
                ):
                    rc = notify_main(["--env-file", str(env_path), "--stdin"])
                self.assertEqual(rc, 0)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(len(fake.calls[0][1]), MAX_MESSAGE_BYTES)

                # 3. Oversized positional argument fails closed
                fake2 = _RecordingTelegram()
                err = io.StringIO()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2),
                    redirect_stderr(err),
                ):
                    rc = notify_main(["--env-file", str(env_path), "C" * (MAX_MESSAGE_BYTES + 1)])
                self.assertEqual(rc, 2)
                self.assertEqual(fake2.calls, [])

                # 4. Control chars stripped, newlines & tabs preserved, CRLF normalized
                fake3 = _RecordingTelegram()
                raw_msg = "\x00hello\x07\r\n\tindented\x7f\x9b201~ \x1b[31mred\x1b[0m\rline3"
                with patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake3):
                    rc = notify_main(["--env-file", str(env_path), raw_msg])
                self.assertEqual(rc, 0)
                self.assertEqual(fake3.calls[0][1], "hello\n\tindented201~ red\nline3")

    def test_source_formatting_sanitization_and_tmux_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n")

            with patch.dict(os.environ, self._clean_env(root), clear=True):
                # 1. Single-line message with --source and --tmux; tmux binary MUST NOT be called
                fake = _RecordingTelegram()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake),
                    patch.object(subprocess, "run", side_effect=AssertionError("tmux must not be invoked")),
                ):
                    rc = notify_main(
                        [
                            "--env-file",
                            str(env_path),
                            "--source",
                            "review",
                            "--tmux",
                            "work:0.0",
                            "waiting on approval",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    fake.calls[0][1],
                    "[review] waiting on approval\n\ntmux: work:0.0 (use /peek or /to)",
                )

                # 2. Multiline message with --source puts header on its own line
                fake2 = _RecordingTelegram()
                with patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2):
                    rc = notify_main(
                        [
                            "--env-file",
                            str(env_path),
                            "--source",
                            "billing\n\x00cron\x07",
                            "line 1\nline 2",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(fake2.calls[0][1], "[billing cron]\nline 1\nline 2")

                # 3. Overlong --source is bounded to MAX_SOURCE_LEN and strips trailing whitespace
                fake3 = _RecordingTelegram()
                long_src = "s" * (MAX_SOURCE_LEN + 50)
                with patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake3):
                    rc = notify_main(["--env-file", str(env_path), "--source", long_src, "hi"])
                self.assertEqual(rc, 0)
                self.assertEqual(fake3.calls[0][1], f"[{'s' * MAX_SOURCE_LEN}] hi")

                fake3b = _RecordingTelegram()
                boundary_src = ("a" * (MAX_SOURCE_LEN - 1)) + " tail"
                with patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake3b):
                    rc = notify_main(["--env-file", str(env_path), "--source", boundary_src, "hi"])
                self.assertEqual(rc, 0)
                self.assertEqual(fake3b.calls[0][1], f"[{'a' * (MAX_SOURCE_LEN - 1)}] hi")

                # 4. Empty / control-only --source fails closed
                fake4 = _RecordingTelegram()
                err = io.StringIO()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake4),
                    redirect_stderr(err),
                ):
                    rc = notify_main(["--env-file", str(env_path), "--source", " \n\x00 ", "hi"])
                self.assertEqual(rc, 2)
                self.assertEqual(fake4.calls, [])

                # 5. Invalid --tmux targets fail closed with zero network calls
                for bad_target in ("", "-t", "foo;id", "../etc", "foo bar", "work:0.0.1", "work\n0"):
                    err = io.StringIO()
                    with (
                        patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake4),
                        redirect_stderr(err),
                    ):
                        rc = notify_main(["--env-file", str(env_path), f"--tmux={bad_target}", "hi"])
                    self.assertEqual(rc, 2, msg=f"expected exit 2 for bad --tmux={bad_target!r}")
                    self.assertEqual(fake4.calls, [])

                # Separate-token `--tmux -t` is also rejected by argparse with exit 2
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake4),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as cm_flag,
                ):
                    notify_main(["--env-file", str(env_path), "--tmux", "-t", "hi"])
                self.assertEqual(cm_flag.exception.code, 2)
                self.assertEqual(fake4.calls, [])

    def test_chat_id_allowlist_enforcement_and_timeout_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=101, 202\n")

            with patch.dict(os.environ, self._clean_env(root), clear=True):
                # 1. Explicit allowed --chat-id sends only to that chat & passes --timeout
                fake = _RecordingTelegram()
                with patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake):
                    rc = notify_main(["--env-file", str(env_path), "--chat-id", "202", "--timeout", "7.5", "ping"])
                self.assertEqual(rc, 0)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(fake.calls[0][0], 202)
                self.assertEqual(fake.calls[0][3], 7.5)

                # 2. Unlisted --chat-id fails closed with ZERO network calls
                fake2 = _RecordingTelegram()
                err = io.StringIO()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2),
                    redirect_stderr(err),
                ):
                    rc = notify_main(["--env-file", str(env_path), "--chat-id", "999", "exfil"])
                self.assertEqual(rc, 2)
                self.assertEqual(fake2.calls, [])
                self.assertIn("TG_ALLOWED_USER_ID", err.getvalue())

                # 3. Malformed and adversarial --chat-id inputs fail closed
                for bad_id in ("", "0", "-42", "abc", "١٢٣", "+101", "101,202", "-100123456", "0101"):
                    err = io.StringIO()
                    with (
                        patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2),
                        redirect_stderr(err),
                    ):
                        rc = notify_main(["--env-file", str(env_path), f"--chat-id={bad_id}", "hi"])
                    self.assertEqual(rc, 2, msg=f"expected exit 2 for --chat-id={bad_id!r}")
                    self.assertEqual(fake2.calls, [])

                # Repeated --chat-id fails closed (both orders)
                for pair in (("101", "999"), ("999", "101")):
                    err = io.StringIO()
                    with (
                        patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2),
                        redirect_stderr(err),
                    ):
                        rc = notify_main(
                            ["--env-file", str(env_path), "--chat-id", pair[0], "--chat-id", pair[1], "hi"]
                        )
                    self.assertEqual(rc, 2, msg=f"expected exit 2 for repeated --chat-id {pair}")
                    self.assertEqual(fake2.calls, [])

                # 4. Invalid --timeout fails closed
                for bad_t in ("0", "-1", "0.5", "121", "nan", "inf"):
                    err = io.StringIO()
                    with (
                        patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2),
                        redirect_stderr(err),
                    ):
                        rc = notify_main(["--env-file", str(env_path), "--timeout", bad_t, "hi"])
                    self.assertEqual(rc, 2, msg=f"expected exit 2 for --timeout {bad_t!r}")
                    self.assertEqual(fake2.calls, [])

    def test_env_file_security_checks_and_stateless_env_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Overly permissive 0644 env file rejected
            bad_perms = _write_env(
                root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n", mode=0o644, name="bad.env"
            )
            fake = _RecordingTelegram()
            err = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake),
                redirect_stderr(err),
            ):
                rc = notify_main(["--env-file", str(bad_perms), "hi"])
            self.assertEqual(rc, 2)
            self.assertEqual(fake.calls, [])
            self.assertIn("chmod 600", err.getvalue())

            # 2. Symlinked env file rejected
            good_env = _write_env(
                root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n", mode=0o600, name="good.env"
            )
            link_env = root / "link.env"
            link_env.symlink_to(good_env)
            err = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake),
                redirect_stderr(err),
            ):
                rc = notify_main(["--env-file", str(link_env), "hi"])
            self.assertEqual(rc, 2)
            self.assertEqual(fake.calls, [])
            self.assertIn("symlinked", err.getvalue().lower())

            # 3. TG_BRIDGE_ENV fallback works without --env-file
            with (
                patch.dict(os.environ, self._clean_env(root, {"TG_BRIDGE_ENV": str(good_env)}), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake),
            ):
                rc = notify_main(["via TG_BRIDGE_ENV"])
            self.assertEqual(rc, 0)
            self.assertEqual(fake.calls[0][1], "via TG_BRIDGE_ENV")

            # 4. Works purely from process env vars when no ~/.credentials/.telegram-bridge.env exists
            #    AND works concurrently while the daemon InstanceLock is held (stateless!)
            from tmux_tg_bridge.config import load_notify_config
            from tmux_tg_bridge.state import InstanceLock

            lock = InstanceLock(root / "state" / "bridge.lock")
            lock.acquire()
            try:
                fake2 = _RecordingTelegram()
                with (
                    patch.dict(
                        os.environ,
                        self._clean_env(root, {"TG_BOT_TOKEN": SAMPLE_TOKEN, "TG_ALLOWED_USER_ID": "77"}),
                        clear=True,
                    ),
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake2),
                ):
                    ncfg = load_notify_config()
                    self.assertNotIn(SAMPLE_TOKEN, repr(ncfg))
                    rc = notify_main(["via env vars"])
                self.assertEqual(rc, 0)
                self.assertEqual(fake2.calls[0][0], 77)
            finally:
                lock.release()

    def test_dry_run_makes_zero_network_calls_and_never_prints_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=101,202\n")

            out = io.StringIO()
            err = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", side_effect=AssertionError("no client in dry-run")),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = notify_main(
                    [
                        "--env-file",
                        str(env_path),
                        "--source",
                        "billing",
                        "--tmux",
                        "ops:0.0",
                        "--dry-run",
                        "login expired on X",
                    ]
                )
            self.assertEqual(rc, 0)
            stdout_text = out.getvalue()
            stderr_text = err.getvalue()
            self.assertIn("[billing] login expired on X", stdout_text)
            self.assertIn("tmux: ops:0.0 (use /peek or /to)", stdout_text)
            self.assertIn("101", stdout_text)
            self.assertIn("202", stdout_text)
            self.assertNotIn(SAMPLE_TOKEN, stdout_text)
            self.assertNotIn(SAMPLE_TOKEN, stderr_text)
            self.assertEqual(stderr_text, "")

            # --dry-run still fails closed on unlisted --chat-id
            err_bad = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                redirect_stderr(err_bad),
            ):
                rc_bad = notify_main(["--env-file", str(env_path), "--chat-id", "999", "--dry-run", "blocked"])
            self.assertEqual(rc_bad, 2)
            self.assertNotIn(SAMPLE_TOKEN, err_bad.getvalue())

    def test_network_error_redacts_token_and_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n")
            encoded_tok = urllib.parse.quote(SAMPLE_TOKEN, safe="")

            # Test real TelegramClient error path with token + encoded token embedded in URLError
            out = io.StringIO()
            err = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("time.sleep"),
                patch.object(
                    TelegramClient,
                    "call",
                    side_effect=TelegramAPIError(
                        "Telegram sendMessage failed (URLError): "
                        "https://api.telegram.org/bot<REDACTED_TOKEN>/sendMessage",
                        status_code=None,
                    ),
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = notify_main(["--env-file", str(env_path), "alert"])
            self.assertEqual(rc, 1)
            self.assertNotIn(SAMPLE_TOKEN, err.getvalue())
            self.assertNotIn(SAMPLE_TOKEN, out.getvalue())

            # Test raw urllib opener raising URLError containing BOTH raw and URL-encoded token!
            real_client = TelegramClient(SAMPLE_TOKEN)
            out2 = io.StringIO()
            err2 = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("time.sleep"),
                patch.object(
                    real_client._no_redirect_opener,
                    "open",
                    side_effect=urllib.error.URLError(f"boom {SAMPLE_TOKEN} and {encoded_tok}"),
                ),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=real_client),
                redirect_stdout(out2),
                redirect_stderr(err2),
            ):
                rc2 = notify_main(["--env-file", str(env_path), "alert"])
            self.assertEqual(rc2, 1)
            combined = out2.getvalue() + err2.getvalue()
            self.assertNotIn(SAMPLE_TOKEN, combined)
            self.assertNotIn(encoded_tok, combined)
            self.assertIn("<REDACTED_TOKEN>", err2.getvalue())

            # Test unexpected raised exception containing raw token is also redacted
            boom_fake = _RecordingTelegram(raise_exc=RuntimeError(f"leaked {SAMPLE_TOKEN} {encoded_tok}"))
            err3 = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=boom_fake),
                redirect_stderr(err3),
            ):
                rc3 = notify_main(["--env-file", str(env_path), "alert"])
            self.assertEqual(rc3, 1)
            self.assertNotIn(SAMPLE_TOKEN, err3.getvalue())
            self.assertNotIn(encoded_tok, err3.getvalue())

    def test_multi_recipient_broadcast_and_partial_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=303,101,202\n")

            with patch.dict(os.environ, self._clean_env(root), clear=True):
                # 1. All 3 succeed in deterministic sorted order
                fake_ok = _RecordingTelegram()
                with patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_ok):
                    rc = notify_main(["--env-file", str(env_path), "deploy complete"])
                self.assertEqual(rc, 0)
                self.assertEqual([c[0] for c in fake_ok.calls], [101, 202, 303])

                # 2. Partial failure: 202 fails (403 Forbidden), 101 and 303 still delivered, returns 1
                fake_partial = _RecordingTelegram(
                    outcomes={
                        101: SendOutcome(status="ok"),
                        202: SendOutcome(status="permanent", status_code=403, error="Forbidden: bot was blocked"),
                        303: SendOutcome(status="ok"),
                    }
                )
                err = io.StringIO()
                with (
                    patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_partial),
                    redirect_stderr(err),
                ):
                    rc = notify_main(["--env-file", str(env_path), "deploy complete"])
                self.assertEqual(rc, 1)
                self.assertEqual([c[0] for c in fake_partial.calls], [101, 202, 303])
                stderr_text = err.getvalue()
                self.assertIn("202", stderr_text)
                self.assertIn("2/3", stderr_text)
                self.assertNotIn(SAMPLE_TOKEN, stderr_text)

    def test_long_message_chunks_cleanly_via_real_telegram_client(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n")
            sent_payloads: list[tuple[str, dict[str, Any], float]] = []

            real_client = TelegramClient(SAMPLE_TOKEN)

            def _fake_call(
                method: str,
                payload: dict[str, Any] | None = None,
                *,
                timeout: float = 25,
            ) -> dict[str, Any]:
                assert payload is not None
                sent_payloads.append((method, payload, timeout))
                return {"message_id": len(sent_payloads)}

            real_client.call = _fake_call  # type: ignore[method-assign]
            long_body = ("line of alert output\n" * 300).strip()  # ~6300 chars -> 2 Telegram chunks

            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=real_client),
            ):
                rc = notify_main(["--env-file", str(env_path), "--timeout", "12", long_body])
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(len(sent_payloads), 2)
            for method, payload, timeout in sent_payloads:
                self.assertEqual(method, "sendMessage")
                self.assertEqual(payload["chat_id"], 42)
                self.assertNotIn("parse_mode", payload)
                self.assertEqual(timeout, 12.0)

    def test_audit_regressions_home_perms_redaction_tilde_utf8_dash_and_env_interaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=101\n")

            # 1. Unset HOME (Path.home() raising RuntimeError) with env vars succeeds cleanly
            fake_home = _RecordingTelegram()
            with (
                patch.dict(
                    os.environ,
                    {"TG_BOT_TOKEN": SAMPLE_TOKEN, "TG_ALLOWED_USER_ID": "55"},
                    clear=True,
                ),
                patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory.")),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_home),
            ):
                rc = notify_main(["cron alert without HOME"])
            self.assertEqual(rc, 0)
            self.assertEqual(fake_home.calls[0][0], 55)

            # 2. PermissionError inspecting ~/.credentials returns exit 2 with no traceback and no token leak
            err_perm = io.StringIO()
            with (
                patch.dict(
                    os.environ,
                    self._clean_env(root, {"TG_BOT_TOKEN": SAMPLE_TOKEN, "TG_ALLOWED_USER_ID": "55"}),
                    clear=True,
                ),
                patch.object(Path, "lstat", side_effect=PermissionError(13, "Permission denied")),
                redirect_stderr(err_perm),
            ):
                rc = notify_main(["blocked"])
            self.assertEqual(rc, 2)
            self.assertIn("Cannot inspect credentials file", err_perm.getvalue())
            self.assertNotIn(SAMPLE_TOKEN, err_perm.getvalue())

            # 3. Bare bot token mistakenly placed in TG_ALLOWED_USER_ID or --chat-id is redacted from stderr
            #    while tmux target labels like work:0.0 remain intact
            err_bad_uid = io.StringIO()
            with (
                patch.dict(
                    os.environ,
                    self._clean_env(root, {"TG_BOT_TOKEN": SAMPLE_TOKEN, "TG_ALLOWED_USER_ID": SAMPLE_TOKEN}),
                    clear=True,
                ),
                redirect_stderr(err_bad_uid),
            ):
                rc = notify_main(["hi"])
            self.assertEqual(rc, 2)
            self.assertNotIn(SAMPLE_TOKEN, err_bad_uid.getvalue())
            self.assertIn("<REDACTED_TOKEN>", err_bad_uid.getvalue())

            err_bad_cid = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                redirect_stderr(err_bad_cid),
            ):
                rc = notify_main(["--env-file", str(env_path), "--chat-id", SAMPLE_TOKEN, "hi"])
            self.assertEqual(rc, 2)
            self.assertNotIn(SAMPLE_TOKEN, err_bad_cid.getvalue())
            self.assertIn("<REDACTED_TOKEN>", err_bad_cid.getvalue())

            # URL-encoded bare token redacted; tmux target like work:0.0 preserved
            encoded_bare = urllib.parse.quote(SAMPLE_TOKEN, safe="")
            err_enc = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                redirect_stderr(err_enc),
            ):
                rc = notify_main(["--env-file", str(env_path), "--chat-id", encoded_bare, "hi"])
            self.assertEqual(rc, 2)
            self.assertNotIn(encoded_bare, err_enc.getvalue())
            self.assertIn("<REDACTED_TOKEN>", err_enc.getvalue())

            err_tmux = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                redirect_stderr(err_tmux),
            ):
                rc = notify_main(["--env-file", str(env_path), "--tmux", "work:0.0.1", "hi"])
            self.assertEqual(rc, 2)
            self.assertIn("work:0.0.1", err_tmux.getvalue())

            # OSError during os.fstat in parse_env_file returns exit 2 cleanly (no raw traceback)
            err_fstat = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.config.os.fstat", side_effect=OSError(5, "Input/output error")),
                redirect_stderr(err_fstat),
            ):
                rc = notify_main(["--env-file", str(env_path), "hi"])
            self.assertEqual(rc, 2)
            self.assertIn("Cannot read credentials file", err_fstat.getvalue())
            self.assertNotIn(SAMPLE_TOKEN, err_fstat.getvalue())

            # 4. --env-file=~/... tilde expansion works
            cred_dir = root / ".credentials"
            cred_dir.mkdir(mode=0o700)
            _write_env(cred_dir, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=88\n", name="custom.env")
            fake_tilde = _RecordingTelegram()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_tilde),
            ):
                rc = notify_main(["--env-file=~/.credentials/custom.env", "tilde works"])
            self.assertEqual(rc, 0)
            self.assertEqual(fake_tilde.calls[0][0], 88)

            # 5. Multibyte UTF-8 at exact 32768 bytes succeeds; 32767 ASCII + 4-byte emoji fails closed before decode
            exact_utf8 = "😀".encode("utf-8") * (MAX_MESSAGE_BYTES // 4)
            self.assertEqual(len(exact_utf8), MAX_MESSAGE_BYTES)
            fake_utf8 = _RecordingTelegram()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_utf8),
                patch("sys.stdin", _BoundedBinaryStdin(exact_utf8, tty=False)),
            ):
                rc = notify_main(["--env-file", str(env_path), "--stdin"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(fake_utf8.calls), 1)

            overflow_utf8 = (b"x" * (MAX_MESSAGE_BYTES - 1)) + "😀".encode("utf-8")
            over_stdin = _BoundedBinaryStdin(overflow_utf8, tty=False)
            fake_over = _RecordingTelegram()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_over),
                patch("sys.stdin", over_stdin),
                redirect_stderr(io.StringIO()),
            ):
                rc = notify_main(["--env-file", str(env_path), "--stdin"])
            self.assertEqual(rc, 2)
            self.assertEqual(over_stdin.bytes_read, MAX_MESSAGE_BYTES + 1)
            self.assertEqual(fake_over.calls, [])

            # 6. Positional messages starting with '-' (`-- "- bullet point"`, `"-123"`)
            fake_dash = _RecordingTelegram()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_dash),
            ):
                rc1 = notify_main(["--env-file", str(env_path), "--", "- bullet point"])
                rc2 = notify_main(["--env-file", str(env_path), "-123"])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertEqual(fake_dash.calls[0][1], "- bullet point")
            self.assertEqual(fake_dash.calls[1][1], "-123")

            # 7. Env-var + env-file interaction:
            #    (a) TG_BOT_TOKEN in env STILL rejects an insecure 0644 default ~/.credentials/.telegram-bridge.env
            default_env = _write_env(
                cred_dir,
                f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=101\n",
                mode=0o644,
                name=".telegram-bridge.env",
            )
            err_0644 = io.StringIO()
            with (
                patch.dict(
                    os.environ,
                    self._clean_env(root, {"TG_BOT_TOKEN": SAMPLE_TOKEN, "TG_ALLOWED_USER_ID": "202"}),
                    clear=True,
                ),
                redirect_stderr(err_0644),
            ):
                rc = notify_main(["should fail on 0644 default file"])
            self.assertEqual(rc, 2)
            self.assertIn("chmod 600", err_0644.getvalue())

            #    (b) Valid 0600 default env file is overridden by explicit TG_ALLOWED_USER_ID env var
            os.chmod(default_env, 0o600)
            fake_override = _RecordingTelegram()
            with (
                patch.dict(
                    os.environ,
                    self._clean_env(root, {"TG_ALLOWED_USER_ID": "202"}),
                    clear=True,
                ),
                patch("tmux_tg_bridge.notify.TelegramClient", return_value=fake_override),
            ):
                rc = notify_main(["override check"])
            self.assertEqual(rc, 0)
            self.assertEqual([c[0] for c in fake_override.calls], [202])

    def test_outside_review_dry_run_argparse_redaction_and_oversized_env_file(self) -> None:
        from tmux_tg_bridge.config import MAX_ENV_FILE_BYTES, parse_env_file

        other_token = "987654321:ZZYYXXWWVVUUTTSSRRQQPPOONNMMLLKK"
        encoded_sample = urllib.parse.quote(SAMPLE_TOKEN, safe="")
        encoded_other = urllib.parse.quote(other_token, safe="")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = _write_env(root, f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\n")

            # 1. --dry-run redacts configured token, other bare tokens, and URL-encoded tokens in BOTH --source and body
            out_dry = io.StringIO()
            err_dry = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                redirect_stdout(out_dry),
                redirect_stderr(err_dry),
            ):
                rc = notify_main(
                    [
                        "--env-file",
                        str(env_path),
                        "--source",
                        f"src {SAMPLE_TOKEN}",
                        "--dry-run",
                        f"cfg={SAMPLE_TOKEN} bare={other_token} enc1={encoded_sample} enc2={encoded_other}",
                    ]
                )
            self.assertEqual(rc, 0)
            dry_out = out_dry.getvalue()
            for leaked in (SAMPLE_TOKEN, other_token, encoded_sample, encoded_other):
                self.assertNotIn(leaked, dry_out)
                self.assertNotIn(leaked, err_dry.getvalue())
            self.assertIn("<REDACTED_TOKEN>", dry_out)

            # 2. argparse stderr errors redact token-bearing invalid values (--timeout and unrecognized flags)
            for bad_argv in (
                ["--env-file", str(env_path), "--timeout", SAMPLE_TOKEN, "hi"],
                ["--env-file", str(env_path), "--timeout", encoded_other, "hi"],
                ["--env-file", str(env_path), f"--{SAMPLE_TOKEN}", "hi"],
            ):
                err_ap = io.StringIO()
                with (
                    patch.dict(os.environ, self._clean_env(root, {"TG_BOT_TOKEN": SAMPLE_TOKEN}), clear=True),
                    redirect_stderr(err_ap),
                    self.assertRaises(SystemExit) as cm_ap,
                ):
                    notify_main(bad_argv)
                self.assertEqual(cm_ap.exception.code, 2)
                ap_stderr = err_ap.getvalue()
                self.assertNotIn(SAMPLE_TOKEN, ap_stderr)
                self.assertNotIn(encoded_other, ap_stderr)
                self.assertIn("<REDACTED_TOKEN>", ap_stderr)

            # 3. Bogus 1-char TG_BOT_TOKEN=" " in env must NOT over-redact spaces in stderr diagnostics
            err_space = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root, {"TG_BOT_TOKEN": " "}), clear=True),
                redirect_stderr(err_space),
            ):
                rc_sp = notify_main(["--env-file", str(env_path), "--chat-id", "bad", "hi"])
            self.assertEqual(rc_sp, 2)
            self.assertNotIn("<REDACTED_TOKEN>", err_space.getvalue())
            self.assertIn("Invalid numeric --chat-id", err_space.getvalue())

            # 4. Oversized (>256 KiB) credential file fails closed instead of silently truncating
            big_env = _write_env(
                root,
                f"TG_BOT_TOKEN={SAMPLE_TOKEN}\n# " + ("x" * MAX_ENV_FILE_BYTES) + "\nTG_ALLOWED_USER_ID=42\n",
                name="big.env",
            )
            with self.assertRaisesRegex(ValueError, "too large"):
                parse_env_file(big_env, strict_perms=True)

            err_big = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                redirect_stderr(err_big),
            ):
                rc_big = notify_main(["--env-file", str(big_env), "hi"])
            self.assertEqual(rc_big, 2)
            self.assertIn("too large", err_big.getvalue())
            self.assertNotIn(SAMPLE_TOKEN, err_big.getvalue())

            # 5. File-only credentials (TG_BOT_TOKEN NOT in os.environ): argparse errors redact tokens in
            #    --timeout, extra positional, and unknown flags (--<tok>, --bad-<tok>, --bad_<tok>, --bad=<tok>,
            #    URL-encoded), while preserving non-token strings like sha256:<64-hex>
            for bad_argv in (
                ["--env-file", str(env_path), "--timeout", SAMPLE_TOKEN, "hi"],
                ["--env-file", str(env_path), "msg1", SAMPLE_TOKEN],
                ["--env-file", str(env_path), f"--{SAMPLE_TOKEN}", "hi"],
                ["--env-file", str(env_path), f"--bad-{SAMPLE_TOKEN}", "hi"],
                ["--env-file", str(env_path), f"--bad_{SAMPLE_TOKEN}", "hi"],
                ["--env-file", str(env_path), f"--bad={SAMPLE_TOKEN}", "hi"],
                ["--env-file", str(env_path), f"--{encoded_sample}", "hi"],
            ):
                err_file_only = io.StringIO()
                with (
                    patch.dict(os.environ, self._clean_env(root), clear=True),
                    redirect_stderr(err_file_only),
                    self.assertRaises(SystemExit) as cm_fo,
                ):
                    notify_main(bad_argv)
                self.assertEqual(cm_fo.exception.code, 2, msg=f"expected exit 2 for {bad_argv}")
                fo_stderr = err_file_only.getvalue()
                self.assertNotIn(SAMPLE_TOKEN, fo_stderr, msg=f"raw token leaked for {bad_argv}")
                self.assertNotIn(encoded_sample, fo_stderr, msg=f"encoded token leaked for {bad_argv}")
                self.assertIn("<REDACTED_TOKEN>", fo_stderr, msg=f"expected redaction marker for {bad_argv}")

            sha_digest = "sha256:" + ("a" * 64)
            out_sha = io.StringIO()
            with (
                patch.dict(os.environ, self._clean_env(root), clear=True),
                redirect_stdout(out_sha),
            ):
                rc_sha = notify_main(["--env-file", str(env_path), "--dry-run", f"artifact {sha_digest}"])
            self.assertEqual(rc_sha, 0)
            self.assertIn(sha_digest, out_sha.getvalue())
            self.assertNotIn("<REDACTED_TOKEN>", out_sha.getvalue())


if __name__ == "__main__":
    unittest.main()
