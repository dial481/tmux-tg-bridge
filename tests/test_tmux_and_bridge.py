"""Unit tests for tmux paste sanitization, target validation, BridgeDaemon routing, delivery, staleness, and auth."""

from __future__ import annotations

import io
import os
import re
import signal
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tmux_tg_bridge.adapters import PollBatch, ReplyAdapter, TmuxIdleAdapter
from tmux_tg_bridge.bridge import (
    EXIT_CONFIG_ERROR,
    HELP_TEXT,
    BridgeDaemon,
    build_bot_commands,
    normalize_bridge_command,
    parse_args,
)
from tmux_tg_bridge.bridge import (
    main as bridge_main,
)
from tmux_tg_bridge.config import BridgeConfig
from tmux_tg_bridge.state import BridgeState
from tmux_tg_bridge.telegram import SendOutcome, TelegramAPIError, TransferCancelledError
from tmux_tg_bridge.tmux_io import (
    PaneInfo,
    TmuxError,
    capture_pane_lines,
    exact_tmux_target,
    get_pane_info,
    inspect_pane,
    is_shell_command,
    list_panes,
    sanitize_paste_text,
    send_text,
    validate_target,
)

SAMPLE_TOKEN = "123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP"


class FakeTelegram:
    def __init__(self, *, fail_next: bool = False, fail_set_commands: Exception | None = None) -> None:
        self.sent: list[tuple[int, str]] = []
        self.sent_with_mode: list[tuple[int, str, bool]] = []
        self.documents: list[tuple[int, str, bytes]] = []
        self.commands_calls: list[tuple[list[dict[str, str]], threading.Event | None]] = []
        self.fail_next = fail_next
        self.fail_set_commands = fail_set_commands
        self.on_get_updates: object | None = None
        self.get_me_fn: object | None = None
        self.chunk_outcomes: object | None = None

    def get_me(self) -> dict[str, object]:
        if callable(self.get_me_fn):
            return self.get_me_fn()  # type: ignore[no-any-return]
        return {"id": 1, "username": "test_bridge_bot"}

    def get_me_with_retry(self, *, stop_event: threading.Event | None = None) -> dict[str, object]:
        if stop_event is not None and stop_event.is_set():
            raise TransferCancelledError("cancelled")
        return self.get_me()

    def set_my_commands(
        self,
        commands: list[dict[str, str]],
        *,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.commands_calls.append((list(commands), stop_event))
        if self.fail_set_commands is not None:
            raise self.fail_set_commands

    def get_updates(self, *, offset: int, timeout_s: int = 10) -> list[dict[str, object]]:
        if callable(self.on_get_updates):
            return self.on_get_updates(offset, timeout_s)  # type: ignore[no-any-return]
        return []

    def send_document_stream(
        self,
        chat_id: int,
        filename: str,
        fileobj: io.BufferedIOBase,
        size_bytes: int,
        **_kwargs: object,
    ) -> dict[str, object]:
        data = fileobj.read(size_bytes)
        self.documents.append((chat_id, filename, data))
        return {"message_id": len(self.documents)}

    def send_chunk_outcome(
        self,
        chat_id: int,
        chunk: str,
        *,
        retries: int = 1,
        parse_markdown: bool = True,
        stop_event: threading.Event | None = None,
    ) -> SendOutcome:
        del retries, stop_event
        if callable(self.chunk_outcomes):
            outcome = self.chunk_outcomes(chat_id, chunk, parse_markdown)
            if outcome.status == "ok":
                self.sent.append((chat_id, chunk))
                self.sent_with_mode.append((chat_id, chunk, parse_markdown))
            return outcome  # type: ignore[no-any-return]
        if self.fail_next:
            self.fail_next = False
            return SendOutcome(status="retryable", status_code=502, error="simulated transient")
        self.sent.append((chat_id, chunk))
        self.sent_with_mode.append((chat_id, chunk, parse_markdown))
        return SendOutcome(status="ok")

    def send_text(self, chat_id: int, text: str, **kwargs: object) -> bool:
        parse_md = bool(kwargs.get("parse_markdown", True))
        if self.fail_next:
            self.fail_next = False
            return False
        self.sent.append((chat_id, text))
        self.sent_with_mode.append((chat_id, text, parse_md))
        return True


class _StaticBatchAdapter(ReplyAdapter):
    name = "agy"

    def __init__(self, batches: list[list[str]]) -> None:
        self._batches = list(batches)
        self.commits = 0
        self.notified: list[str | None] = []

    def initialize(self) -> None:
        pass

    def notify_user_input(self, sent_text: str | None = None) -> None:
        self.notified.append(sent_text)

    def poll_batch(self) -> PollBatch:
        if not self._batches:
            return PollBatch([], lambda: None)
        replies = list(self._batches[0])

        def _commit() -> None:
            self.commits += 1
            if self._batches:
                self._batches.pop(0)

        return PollBatch(replies, _commit)

    def status_summary(self) -> str:
        return "adapter=static"


class TestTmuxAndBridge(unittest.TestCase):
    def test_validate_target_blocks_injection_and_newlines(self) -> None:
        self.assertEqual(validate_target("coordinator"), "coordinator")
        self.assertEqual(validate_target("worker:1.2"), "worker:1.2")
        self.assertEqual(exact_tmux_target("coordinator"), "=coordinator:")
        self.assertEqual(exact_tmux_target("worker:1"), "=worker:1")
        self.assertEqual(exact_tmux_target("worker:1.2"), "=worker:1.2")
        for bad in ("", "-t", "--help", "foo;id", "foo bar", "../etc", "a:b", "foo:0.0.1", "a/b", "foo\nbar"):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                validate_target(bad)

    def test_is_shell_command_handles_paths_login_prefix_and_agents(self) -> None:
        for shell_cmd in ("bash", "-bash", "/bin/zsh", "-/usr/bin/fish", "SH", "pwsh", "login"):
            self.assertTrue(is_shell_command(shell_cmd), f"expected shell: {shell_cmd!r}")
        for agent_cmd in ("python3", "node", "claude", "pi", "agy", "codex", ""):
            self.assertFalse(is_shell_command(agent_cmd), f"expected non-shell: {agent_cmd!r}")

    def test_sanitize_paste_text_strips_breakouts_and_controls(self) -> None:
        evil = "hello\x1b[201~rm -rf /\x9b201~\x03\x04\x1a\r\nline2\tkeep\x00"
        cleaned = sanitize_paste_text(evil)
        self.assertEqual(cleaned, "hellorm -rf /\nline2\tkeep")
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("\x9b", cleaned)
        self.assertNotIn("\x03", cleaned)
        self.assertNotIn("\x00", cleaned)

    def test_send_text_writes_in_state_tmp_and_cleans_up_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td) / "tmp"
            seen_contents: list[str] = []
            seen_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(cmd))
                if cmd[:2] == ["tmux", "list-panes"]:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="1|coordinator:0.0|0|0|2000|/dev/pts/1|python3|/workspace/app\n", stderr=""
                    )
                if cmd[:2] == ["tmux", "load-buffer"]:
                    p = Path(cmd[-1])
                    self.assertEqual(p.parent, tmp_dir)
                    self.assertEqual(p.stat().st_mode & 0o777, 0o600)
                    seen_contents.append(p.read_text(encoding="utf-8"))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("subprocess.run", side_effect=fake_run):
                send_text("coordinator", "hi\x1b[201~there", enter_delay_s=0.0, temp_dir=tmp_dir)
            self.assertEqual(seen_contents, ["hithere"])
            self.assertEqual(list(tmp_dir.iterdir()), [])
            self.assertEqual(seen_cmds[0][:4], ["tmux", "list-panes", "-t", "=coordinator:"])
            paste_cmd = [c for c in seen_cmds if c[:2] == ["tmux", "paste-buffer"]][0]
            self.assertEqual(paste_cmd[-2:], ["-t", "=coordinator:0.0"])
            keys_cmd = [c for c in seen_cmds if c[:2] == ["tmux", "send-keys"]][0]
            self.assertEqual(keys_cmd, ["tmux", "send-keys", "-t", "=coordinator:0.0", "C-m"])

    def test_send_text_refuses_shell_by_default_cancels_copy_mode_and_wraps_errors(self) -> None:
        def fake_shell_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["tmux", "list-panes"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="1|worker:0.0|0|0|2000|/dev/pts/9|-zsh|/workspace/app\n", stderr=""
                )
            if cmd[:1] == ["ps"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="  123   123   123 -zsh\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=fake_shell_run):
            with self.assertRaises(TmuxError) as ctx:
                send_text("worker", "echo hi", enter_delay_s=0.0)
            self.assertEqual(ctx.exception.kind, "shell_refused")
            self.assertIn("--allow-shell", str(ctx.exception))
            send_text("worker", "echo hi", enter_delay_s=0.0, allow_shell=True)

        seen_cmds: list[list[str]] = []

        def fake_mode_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(list(cmd))
            if cmd[:2] == ["tmux", "list-panes"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="1|worker:1.1|1|0|2000|/dev/pts/2|node|/workspace/app\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=fake_mode_run):
            send_text("worker", "hello", enter_delay_s=0.0)
        cancel_idx = next(
            i for i, c in enumerate(seen_cmds) if c == ["tmux", "send-keys", "-t", "=worker:1.1", "-X", "cancel"]
        )
        paste_idx = next(i for i, c in enumerate(seen_cmds) if c[:2] == ["tmux", "paste-buffer"])
        self.assertLess(cancel_idx, paste_idx)

        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["tmux", "list-panes"], stderr="can't find session: ghost\n"),
        ):
            with self.assertRaises(TmuxError) as ctx:
                inspect_pane("ghost")
            self.assertEqual(ctx.exception.kind, "not_found")
            self.assertIn("not found", str(ctx.exception))
            self.assertNotIn("returned non-zero", str(ctx.exception))
            self.assertIsNone(get_pane_info("ghost"))

        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["tmux"], 5)):
            with self.assertRaises(TmuxError) as ctx:
                list_panes()
            self.assertEqual(ctx.exception.kind, "timeout")

        with patch("subprocess.run", side_effect=FileNotFoundError("tmux")):
            with self.assertRaises(TmuxError) as ctx:
                list_panes()
            self.assertEqual(ctx.exception.kind, "unavailable")

    def test_capture_pane_lines_detects_truncation(self) -> None:
        many_lines = "\n".join(f"line-{i}" for i in range(50)) + "\n\n"

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["tmux", "list-panes"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="1|worker:0.0|0|0|2000|/dev/pts/3|python3|/workspace/app\n", stderr=""
                )
            if cmd[:2] == ["tmux", "capture-pane"]:
                self.assertIn("-J", cmd)
                t_idx = cmd.index("-t")
                self.assertEqual(cmd[t_idx + 1], "=worker:0.0")
                return subprocess.CompletedProcess(cmd, 0, stdout=many_lines, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=fake_run):
            lines, truncated = capture_pane_lines("worker:0.0", max_lines=20)
            self.assertTrue(truncated)
            self.assertEqual(len(lines), 20)
            self.assertEqual(lines[0], "line-30")
            self.assertEqual(lines[-1], "line-49")

            lines_all, truncated_all = capture_pane_lines("worker:0.0", max_lines=100)
            self.assertFalse(truncated_all)
            self.assertEqual(len(lines_all), 50)

        # Also verify history_size / history_limit overflow detection below max_lines (Low 2)
        def fake_run_hist(hsize: int, hlimit: int):
            def _runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["tmux", "list-panes"]:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=f"1|worker:0.0|0|{hsize}|{hlimit}|/dev/pts/3|python3|/workspace/app\n",
                        stderr="",
                    )
                if cmd[:2] == ["tmux", "capture-pane"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="Done\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            return _runner

        with patch("subprocess.run", side_effect=fake_run_hist(20, 20)):
            lines_h, trunc_h = capture_pane_lines("worker:0.0", max_lines=800)
            self.assertEqual(lines_h, ["Done"])
            self.assertTrue(trunc_h)

        # Exact history_size >= history_limit: an 18/20 fresh pane MUST NOT falsely report truncation!
        with patch("subprocess.run", side_effect=fake_run_hist(18, 20)):
            lines_fresh, trunc_fresh = capture_pane_lines("worker:0.0", max_lines=800)
            self.assertEqual(lines_fresh, ["Done"])
            self.assertFalse(trunc_fresh)

        with patch("subprocess.run", side_effect=fake_run_hist(2, 2000)):
            lines_ok, trunc_ok = capture_pane_lines("worker:0.0", max_lines=800)
            self.assertEqual(lines_ok, ["Done"])
            self.assertFalse(trunc_ok)

    def test_cli_flags_allow_shell_and_max_message_age(self) -> None:
        args_default = parse_args([])
        self.assertIsNone(args_default.allow_shell)
        self.assertIsNone(args_default.max_message_age)

        args_set = parse_args(["--target", "coordinator:0.0", "--allow-shell", "--max-message-age", "45"])
        self.assertEqual(args_set.target, "coordinator:0.0")
        self.assertTrue(args_set.allow_shell)
        self.assertEqual(args_set.max_message_age, 45)

    def test_bridge_command_routing_plain_markdown_mode_and_to_auto_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                idle_settle_s=2.0,
                allow_shell=True,
            )
            fake_tg = FakeTelegram()
            state = BridgeState(root / "state" / "state.json")
            adapter = TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok")
            daemon = BridgeDaemon(cfg, telegram=fake_tg, state=state, adapter=adapter)  # type: ignore[arg-type]

            # Invalid /peek line count rejected cleanly (parse_markdown=False)
            daemon.handle_command_or_text(42, "/peek worker abc")
            self.assertIn("peek failed", fake_tg.sent[-1][1])
            self.assertFalse(fake_tg.sent_with_mode[-1][2])

            # /peek and /ls send verbatim with parse_markdown=False
            with (
                patch("tmux_tg_bridge.bridge.capture_pane", return_value="a**b**c ~~x~~ # hdr <tag>"),
                patch("tmux_tg_bridge.bridge.list_panes", return_value="worker:0.0 (python3)"),
            ):
                daemon.handle_command_or_text(42, "/peek worker 10")
                self.assertEqual(fake_tg.sent_with_mode[-1], (42, "a**b**c ~~x~~ # hdr <tag>", False))
                daemon.handle_command_or_text(42, "/ls")
                self.assertEqual(fake_tg.sent_with_mode[-1], (42, "worker:0.0 (python3)", False))

            # /to registers watcher, forwards allow_shell, and auto-returns settled reply with parse_markdown=False!
            pane_lines = [["$ ready"]]
            now = [100.0]

            with (
                patch("tmux_tg_bridge.bridge.send_text") as mock_send,
                patch("tmux_tg_bridge.bridge.inspect_pane", return_value=None),
                patch(
                    "tmux_tg_bridge.adapters.capture_pane_lines",
                    side_effect=lambda _t, **_k: (list(pane_lines[0]), False),
                ),
                patch("tmux_tg_bridge.adapters.time.monotonic", side_effect=lambda: now[0]),
            ):
                daemon.handle_command_or_text(42, "/to worker check git status")
                mock_send.assert_called_once_with(
                    "worker",
                    "check git status",
                    temp_dir=root / "state" / "tmp",
                    allow_shell=True,
                )
                self.assertIn("watching for reply", fake_tg.sent[-1][1])

                now[0] = 101.0
                pane_lines[0] = ["$ ready", "> check git status", "On branch main: **clean** <ok>"]
                daemon.poll_once()
                count_before = len(fake_tg.sent)

                now[0] = 104.0
                daemon.poll_once()
                self.assertEqual(len(fake_tg.sent), count_before + 1)
                self.assertEqual(
                    fake_tg.sent_with_mode[-1],
                    (42, "━━━ 📡 worker ━━━\n\nOn branch main: **clean** <ok>\n\n━━━ 📡 worker ━━━", False),
                )

    def test_multi_user_to_same_pane_delivers_to_both_callers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42, 99}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                idle_settle_s=2.0,
            )
            fake_tg = FakeTelegram()
            state = BridgeState(root / "state" / "state.json")
            adapter = TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok")
            daemon = BridgeDaemon(cfg, telegram=fake_tg, state=state, adapter=adapter)  # type: ignore[arg-type]

            pane_lines = [["$ ready"]]
            now = [100.0]
            canonical = PaneInfo(canonical_target="worker:0.0", command="python3", cwd="/workspace/app", in_mode=False)

            with (
                patch("tmux_tg_bridge.bridge.send_text"),
                patch("tmux_tg_bridge.bridge.inspect_pane", return_value=canonical),
                patch(
                    "tmux_tg_bridge.adapters.capture_pane_lines",
                    side_effect=lambda _t, **_k: (list(pane_lines[0]), False),
                ),
                patch("tmux_tg_bridge.adapters.time.monotonic", side_effect=lambda: now[0]),
            ):
                # User 42 uses bare `worker`, user 99 uses canonical `worker:0.0` -> share ONE watcher!
                daemon.handle_command_or_text(42, "/to worker task one")
                now[0] = 101.0
                pane_lines[0] = ["$ ready", "> task one", "result-1"]
                daemon.handle_command_or_text(99, "/to worker:0.0 task two")
                now[0] = 102.0
                pane_lines[0] = ["$ ready", "> task one", "result-1", "> task two", "result-2"]
                daemon.poll_once()
                now[0] = 106.0
                daemon.poll_once()

            delivered_to = {cid: txt for cid, txt in fake_tg.sent if "result-1" in txt}
            self.assertEqual(set(delivered_to.keys()), {42, 99})
            self.assertIn("result-2", delivered_to[42])
            self.assertIn("result-2", delivered_to[99])

    def test_stale_offline_updates_skipped_with_coalesced_notice_and_strangers_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now_wall = [1_700_100_000.0]
            old_ts = int(now_wall[0] - 22 * 3600)  # 22 hours old
            fresh_ts = int(now_wall[0] - 5)

            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                max_message_age_s=120,
                attachments_enabled=True,
            )
            fake_tg = FakeTelegram()
            state = BridgeState(root / "state" / "state.json")
            adapter = TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok")
            daemon = BridgeDaemon(
                cfg,
                telegram=fake_tg,
                state=state,
                adapter=adapter,  # type: ignore[arg-type]
                wall_clock_fn=lambda: now_wall[0],
            )

            with patch("tmux_tg_bridge.bridge.send_text") as mock_send:
                daemon.process_updates(
                    [
                        # Stranger old message -> 100% silent, offset advances
                        {
                            "update_id": 10,
                            "message": {
                                "date": old_ts,
                                "from": {"id": 999},
                                "chat": {"id": 999, "type": "private"},
                                "text": "stranger old",
                            },
                        },
                        # Authorized 22h-old plain text -> skipped
                        {
                            "update_id": 11,
                            "message": {
                                "date": old_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "text": "delete old branch",
                            },
                        },
                        # Authorized 22h-old slash command -> skipped
                        {
                            "update_id": 12,
                            "message": {
                                "date": old_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "text": "/cleanup all",
                            },
                        },
                        # Authorized 22h-old attachment -> skipped
                        {
                            "update_id": 13,
                            "message": {
                                "date": old_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "f1", "file_name": "a.pdf", "file_size": 5},
                            },
                        },
                        # Authorized fresh text -> executed normally
                        {
                            "update_id": 14,
                            "message": {
                                "date": fresh_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "text": "fresh hello",
                            },
                        },
                    ]
                )

            # Offset advanced past ALL updates
            self.assertEqual(state.get("update_offset"), 15)
            # Only the fresh message was forwarded!
            mock_send.assert_called_once_with(
                "coordinator:0.0",
                "fresh hello",
                temp_dir=root / "state" / "tmp",
                allow_shell=False,
            )
            # Exactly ONE coalesced notice sent to chat 42, ZERO to stranger 999
            self.assertEqual(len(fake_tg.sent), 1)
            self.assertEqual(fake_tg.sent[0][0], 42)
            self.assertIn("Skipped 3 old message(s)", fake_tg.sent[0][1])
            self.assertIn(">2m old", fake_tg.sent[0][1])
            self.assertIn("delete old branch", fake_tg.sent[0][1])
            self.assertFalse(fake_tg.sent_with_mode[0][2])

    def test_per_user_per_reply_per_chunk_delivery_tracking_and_error_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mono = [100.0]

            # 1) Two users, user 99 gets 403 -> user 42 gets message ONCE, never repeated, cursor commits!
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42, 99}),
                target="coordinator:0.0",
                adapter="agy",
                state_dir=root / "state1",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
            )
            adapter1 = _StaticBatchAdapter([["hello team", "second update"]])
            tg1 = FakeTelegram()
            tg1.chunk_outcomes = lambda cid, _c, _m: (
                SendOutcome(status="permanent", status_code=403, error="bot was blocked by the user")
                if cid == 99
                else SendOutcome(status="ok")
            )
            daemon1 = BridgeDaemon(
                cfg,
                telegram=tg1,  # type: ignore[arg-type]
                state=BridgeState(root / "state1" / "state.json"),
                adapter=adapter1,
                mono_clock_fn=lambda: mono[0],
            )
            stderr1 = io.StringIO()
            with redirect_stderr(stderr1):
                daemon1.poll_once()
            self.assertEqual(adapter1.commits, 1)
            self.assertEqual(tg1.sent, [(42, "hello team"), (42, "second update")])
            self.assertIn("403", stderr1.getvalue())

            # 2) Permanent 400 mid-batch -> skips bad reply, delivers next reply, commits!
            cfg2 = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="agy",
                state_dir=root / "state2",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
            )
            adapter2 = _StaticBatchAdapter([["bad-reply", "good-reply"]])
            tg2 = FakeTelegram()
            tg2.chunk_outcomes = lambda _cid, chunk, _m: (
                SendOutcome(status="permanent", status_code=400, error="Bad Request: message invalid")
                if chunk == "bad-reply"
                else SendOutcome(status="ok")
            )
            daemon2 = BridgeDaemon(
                cfg2,
                telegram=tg2,  # type: ignore[arg-type]
                state=BridgeState(root / "state2" / "state.json"),
                adapter=adapter2,
                mono_clock_fn=lambda: mono[0],
            )
            with redirect_stderr(io.StringIO()):
                daemon2.poll_once()
            self.assertEqual(adapter2.commits, 1)
            self.assertEqual(
                tg2.sent,
                [
                    (42, "A reply from coordinator:0.0 couldn't be delivered — use /peek coordinator:0.0"),
                    (42, "good-reply"),
                ],
            )
            self.assertFalse(tg2.sent_with_mode[0][2])

            # 3) Multi-chunk reply fails transiently on chunk 1 -> retries ONLY chunk 1, NEVER resends chunk 0!
            long_reply = ("A" * 3000) + "\n\n" + ("B" * 3000)
            adapter3 = _StaticBatchAdapter([[long_reply]])
            tg3 = FakeTelegram()
            attempts: list[str] = []

            def _fail_second_chunk_once(_cid: int, chunk: str, _m: bool) -> SendOutcome:
                attempts.append(chunk[:4])
                if chunk.startswith("BBBB") and len(attempts) == 2:
                    return SendOutcome(status="retryable", status_code=429, error="rate limit", retry_after=5.0)
                return SendOutcome(status="ok")

            tg3.chunk_outcomes = _fail_second_chunk_once
            daemon3 = BridgeDaemon(
                cfg2,
                telegram=tg3,  # type: ignore[arg-type]
                state=BridgeState(root / "state3" / "state.json"),
                adapter=adapter3,
                mono_clock_fn=lambda: mono[0],
            )
            daemon3.poll_once()
            self.assertEqual(adapter3.commits, 0)
            self.assertEqual(len(tg3.sent), 1)
            self.assertTrue(tg3.sent[0][1].startswith("AAAA"))

            # Before retry_after elapses -> does not hammer Telegram
            mono[0] = 102.0
            daemon3.poll_once()
            self.assertEqual(adapter3.commits, 0)
            self.assertEqual(len(attempts), 2)

            # After retry_after elapses -> retries ONLY chunk 1 and commits!
            mono[0] = 106.0
            daemon3.poll_once()
            self.assertEqual(adapter3.commits, 1)
            self.assertEqual(attempts, ["AAAA", "BBBB", "BBBB"])
            self.assertEqual(len(tg3.sent), 2)
            self.assertTrue(tg3.sent[1][1].startswith("BBBB"))

            # 4) 401 Unauthorized -> logs loud CRITICAL error and does NOT commit/drop replies!
            adapter4 = _StaticBatchAdapter([["do not drop me"]])
            tg4 = FakeTelegram()
            tg4.chunk_outcomes = lambda _cid, _c, _m: SendOutcome(
                status="permanent", status_code=401, error="Unauthorized"
            )
            daemon4 = BridgeDaemon(
                cfg2,
                telegram=tg4,  # type: ignore[arg-type]
                state=BridgeState(root / "state4" / "state.json"),
                adapter=adapter4,
                mono_clock_fn=lambda: mono[0],
            )
            stderr4 = io.StringIO()
            with redirect_stderr(stderr4):
                daemon4.poll_once()
            self.assertEqual(adapter4.commits, 0)
            self.assertIn("401 Unauthorized", stderr4.getvalue())

    def test_unsupported_messages_notify_authorized_user_and_silence_strangers_and_service_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
            )
            fake_tg = FakeTelegram()
            state = BridgeState(root / "state" / "state.json")
            adapter = TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok")
            daemon = BridgeDaemon(cfg, telegram=fake_tg, state=state, adapter=adapter)  # type: ignore[arg-type]

            with patch("tmux_tg_bridge.bridge.send_text") as mock_send:
                daemon.process_updates(
                    [
                        # Authorized sticker -> "not supported"
                        {
                            "update_id": 1,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "sticker": {"file_id": "stk1"},
                            },
                        },
                        # Authorized location -> "not supported"
                        {
                            "update_id": 2,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "location": {"latitude": 0.0, "longitude": 0.0},
                            },
                        },
                        # Authorized forwarded text -> "Forwarded messages are not supported."
                        {
                            "update_id": 3,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "forward_origin": {"type": "user"},
                                "text": "forwarded text",
                            },
                        },
                        # Authorized edited_message -> "Edited messages are not supported..."
                        {
                            "update_id": 4,
                            "edited_message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "text": "edited text",
                            },
                        },
                        # Authorized Telegram service notice (pinned_message) -> SILENT
                        {
                            "update_id": 5,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "pinned_message": {"message_id": 9},
                            },
                        },
                        # Stranger sticker / edited_message / group message -> 100% SILENT
                        {
                            "update_id": 6,
                            "message": {
                                "from": {"id": 888},
                                "chat": {"id": 888, "type": "private"},
                                "sticker": {"file_id": "stk2"},
                            },
                        },
                        {
                            "update_id": 7,
                            "edited_message": {
                                "from": {"id": 888},
                                "chat": {"id": 888, "type": "private"},
                                "text": "stranger edit",
                            },
                        },
                        {
                            "update_id": 8,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": -1001234, "type": "supergroup"},
                                "sticker": {"file_id": "stk3"},
                            },
                        },
                    ]
                )

            mock_send.assert_not_called()
            self.assertEqual(state.get("update_offset"), 9)
            self.assertEqual(
                fake_tg.sent,
                [
                    (42, "That message type is not supported (send text or a supported attachment)."),
                    (42, "That message type is not supported (send text or a supported attachment)."),
                    (42, "Forwarded messages are not supported."),
                    (42, "Edited messages are not supported — send a new message instead."),
                ],
            )
            self.assertTrue(all(mode is False for _cid, _t, mode in fake_tg.sent_with_mode))

    def test_poll_once_does_not_commit_cursor_on_failed_telegram_send(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                idle_settle_s=1.0,
            )
            now = [10.0]
            pane = ["before"]
            adapter = TmuxIdleAdapter(
                target="coordinator:0.0",
                settle_s=1.0,
                capture_fn=lambda _t: pane[0],
                clock_fn=lambda: now[0],
            )
            adapter.initialize()
            adapter.notify_user_input()
            pane[0] = "before\nimportant reply"
            now[0] = 11.0
            adapter.poll_batch()  # observes change
            now[0] = 13.0

            fake_tg = FakeTelegram(fail_next=True)
            state = BridgeState(root / "state" / "state.json")
            daemon = BridgeDaemon(cfg, telegram=fake_tg, state=state, adapter=adapter)  # type: ignore[arg-type]

            # First poll fails Telegram send -> reply MUST remain uncommitted
            daemon.poll_once()
            self.assertEqual(fake_tg.sent, [])
            self.assertTrue(adapter.awaiting)

            # Next poll succeeds -> reply delivered cleanly!
            daemon.poll_once()
            self.assertEqual(fake_tg.sent, [(42, "important reply")])
            # Enters follow-up window and disarms silently once it expires (without re-sending)
            now[0] = 120.0
            daemon.poll_once()
            self.assertEqual(fake_tg.sent, [(42, "important reply")])
            self.assertFalse(adapter.awaiting)

    def test_build_bot_commands_variants_and_telegram_constraints(self) -> None:
        cmd_re = re.compile(r"^[a-z0-9_]{1,32}$")

        base = build_bot_commands(False)
        self.assertEqual([c["command"] for c in base], ["ls", "peek", "to", "rebind", "status", "help"])

        full = build_bot_commands(True)
        self.assertEqual(
            [c["command"] for c in full],
            ["ls", "peek", "to", "rebind", "get", "files", "cleanup", "status", "help"],
        )

        for variant in (base, full):
            seen: set[str] = set()
            for item in variant:
                self.assertEqual(set(item.keys()), {"command", "description"})
                cmd = item["command"]
                desc = item["description"]
                self.assertRegex(cmd, cmd_re)
                self.assertNotIn(cmd, seen)
                seen.add(cmd)
                self.assertGreaterEqual(len(desc), 3)
                self.assertLessEqual(len(desc), 256)
                self.assertEqual(desc, desc.strip())

    def test_daemon_run_installs_signals_before_get_me_retry_and_survives_api_error(self) -> None:
        for attachments_enabled, fail_exc in (
            (False, None),
            (True, None),
            (True, TelegramAPIError("Telegram HTTP 502 on setMyCommands: bad gateway", status_code=502)),
        ):
            with self.subTest(attachments_enabled=attachments_enabled, fail=fail_exc is not None):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    cfg = BridgeConfig(
                        bot_token=SAMPLE_TOKEN,
                        allowed_user_ids=frozenset({42}),
                        target="coordinator:0.0",
                        adapter="tmux",
                        state_dir=root / "state",
                        brain_dir=root / "brain",
                        conv_id=None,
                        pi_session_path=None,
                        idle_settle_s=1.0,
                        tail_interval_s=0.05,
                        attachments_enabled=attachments_enabled,
                    )
                    fake_tg = FakeTelegram(fail_set_commands=fail_exc)
                    state = BridgeState(root / "state" / "state.json")
                    adapter = TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok")
                    daemon = BridgeDaemon(cfg, telegram=fake_tg, state=state, adapter=adapter)  # type: ignore[arg-type]

                    order: list[str] = []
                    poll_calls = [0]

                    def _record_signal(*_a: object, _order: list[str] = order) -> None:
                        if "signal" not in _order:
                            _order.append("signal")

                    def _record_get_me(_order: list[str] = order) -> dict[str, object]:
                        _order.append("get_me")
                        return {"id": 1, "username": "test_bridge_bot"}

                    def _stop_on_poll(
                        _offset: int,
                        _timeout_s: int,
                        _poll_calls: list[int] = poll_calls,
                        _daemon: BridgeDaemon = daemon,
                    ) -> list[dict[str, object]]:
                        _poll_calls[0] += 1
                        _daemon.stop_event.set()
                        return []

                    fake_tg.get_me_fn = _record_get_me
                    fake_tg.on_get_updates = _stop_on_poll
                    stderr_buf = io.StringIO()
                    stdout_buf = io.StringIO()
                    with (
                        patch("tmux_tg_bridge.bridge.signal.signal", side_effect=_record_signal),
                        redirect_stdout(stdout_buf),
                        redirect_stderr(stderr_buf),
                    ):
                        daemon.run()

                    self.assertEqual(order, ["signal", "get_me"])
                    self.assertEqual(len(fake_tg.commands_calls), 1)
                    registered_cmds, passed_stop = fake_tg.commands_calls[0]
                    self.assertEqual(registered_cmds, build_bot_commands(attachments_enabled))
                    self.assertIs(passed_stop, daemon.stop_event)
                    self.assertEqual(poll_calls[0], 1)
                    self.assertEqual(len(fake_tg.sent), 1)
                    self.assertIn("online -> coordinator:0.0", fake_tg.sent[0][1])
                    if fail_exc is not None:
                        self.assertIn("[tmux-tg-bridge] setMyCommands warning:", stderr_buf.getvalue())
                    else:
                        self.assertEqual(stderr_buf.getvalue(), "")

        # Cancelled during get_me_with_retry exits run() cleanly (no crash)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
            )
            fake_tg = FakeTelegram()
            daemon = BridgeDaemon(
                cfg,
                telegram=fake_tg,  # type: ignore[arg-type]
                state=BridgeState(root / "state" / "state.json"),
                adapter=TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok"),
            )
            daemon.stop_event.set()
            with patch("tmux_tg_bridge.bridge.signal.signal"):
                daemon.run()
            self.assertEqual(fake_tg.sent, [])

    def test_normalize_bridge_command_and_routing_preserves_security(self) -> None:
        self.assertEqual(normalize_bridge_command("/help@MyBot"), "/help")
        self.assertEqual(normalize_bridge_command("/start@my_bridge_bot"), "/start")
        self.assertEqual(normalize_bridge_command("/ls@MyBot"), "/ls")
        self.assertEqual(normalize_bridge_command("/status@MyBot"), "/status")
        self.assertEqual(normalize_bridge_command("/files@MyBot"), "/files")
        self.assertEqual(normalize_bridge_command("/get@MyBot report.pdf"), "/get report.pdf")
        self.assertEqual(normalize_bridge_command("/get@MyBot   /etc/passwd"), "/get   /etc/passwd")
        self.assertEqual(normalize_bridge_command("/cleanup@MyBot outbox"), "/cleanup outbox")
        self.assertEqual(normalize_bridge_command("/peek@MyBot worker 40"), "/peek worker 40")
        self.assertEqual(
            normalize_bridge_command("/to@MyBot worker  keep  spaces\nline2"),
            "/to worker  keep  spaces\nline2",
        )
        self.assertEqual(normalize_bridge_command("/rebind@MyBot conv-1"), "/rebind conv-1")

        unchanged_cases = [
            "/unknown@MyBot arg",
            "/help@MyBot extra",
            "/ls@MyBot extra",
            "/status@MyBot extra",
            "/files@MyBot extra",
            "/workspace/app/img@2x.png",
            "/get@MyBot/etc/passwd",
            "/get@MyBot.txt",
            "Please run /help@MyBot later",
            "/help@",
            "/HELP@MyBot",
        ]
        for raw in unchanged_cases:
            self.assertEqual(normalize_bridge_command(raw), raw, f"must not mutate {raw!r}")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                idle_settle_s=1.0,
                attachments_enabled=True,
            )
            fake_tg = FakeTelegram()
            state = BridgeState(root / "state" / "state.json")
            adapter = TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok")
            daemon = BridgeDaemon(cfg, telegram=fake_tg, state=state, adapter=adapter)  # type: ignore[arg-type]

            daemon.attachments.startup_sweep()
            staged = daemon.attachments.outbox_dir / "note.txt"
            staged.write_bytes(b"hello outbox")
            staged.chmod(0o600)

            daemon.handle_command_or_text(42, "/help@MyBot")
            self.assertEqual(fake_tg.sent[-1], (42, HELP_TEXT))

            daemon.handle_command_or_text(42, "/get@MyBot note.txt")
            self.assertEqual(fake_tg.documents, [(42, "note.txt", b"hello outbox")])

            for bad_path in ("/etc/passwd", "../state.json"):
                daemon.handle_command_or_text(42, f"/get@MyBot {bad_path}")
                self.assertIn("/get failed:", fake_tg.sent[-1][1])
            self.assertEqual(len(fake_tg.documents), 1)

            with (
                patch("tmux_tg_bridge.bridge.send_text") as mock_send,
                patch("tmux_tg_bridge.bridge.inspect_pane", return_value=None),
                patch("tmux_tg_bridge.adapters.capture_pane_lines", return_value=(["ready"], False)),
            ):
                daemon.handle_command_or_text(42, "/to@MyBot worker;id pwn")
                self.assertIn("send failed:", fake_tg.sent[-1][1])
                mock_send.assert_not_called()

                daemon.handle_command_or_text(42, "/to@MyBot worker check status")
                mock_send.assert_called_once_with(
                    "worker",
                    "check status",
                    temp_dir=root / "state" / "tmp",
                    allow_shell=False,
                )

            with patch("tmux_tg_bridge.bridge.send_text") as mock_send:
                daemon.handle_command_or_text(42, "/unknown@MyBot hello")
                daemon.handle_command_or_text(42, "/workspace/app/file@2x.png")
                self.assertEqual(
                    [c.args for c in mock_send.call_args_list],
                    [
                        ("coordinator:0.0", "/unknown@MyBot hello"),
                        ("coordinator:0.0", "/workspace/app/file@2x.png"),
                    ],
                )

    def test_delivery_retry_with_second_input_does_not_duplicate_first_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mono = [100.0]
            pane = [["$ ready"]]
            adapter = TmuxIdleAdapter(
                target="coordinator:0.0",
                settle_s=2.0,
                capture_lines_fn=lambda _t: (list(pane[0]), False),
                clock_fn=lambda: mono[0],
            )
            adapter.initialize()
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                idle_settle_s=2.0,
            )
            tg = FakeTelegram(fail_next=True)
            daemon = BridgeDaemon(
                cfg,
                telegram=tg,  # type: ignore[arg-type]
                state=BridgeState(root / "state" / "state.json"),
                adapter=adapter,
                mono_clock_fn=lambda: mono[0],
            )

            # 1. User sends q1, Reply 1 settles, first Telegram attempt fails transiently
            with patch("tmux_tg_bridge.bridge.send_text"):
                daemon.handle_command_or_text(42, "q1")
            mono[0] = 101.0
            pane[0] = ["$ ready", "> q1", "Reply 1"]
            daemon.poll_once()
            mono[0] = 104.0
            daemon.poll_once()  # fails transiently -> queued in _pending_primary
            self.assertEqual(tg.sent, [])

            # 2. User sends q2 BEFORE Reply 1 retry succeeds!
            mono[0] = 105.0
            with patch("tmux_tg_bridge.bridge.send_text"):
                daemon.handle_command_or_text(42, "q2")

            # 3. Retry succeeds -> Reply 1 delivered ONCE and baseline advances!
            mono[0] = 106.0
            daemon.poll_once()
            self.assertEqual(tg.sent, [(42, "Reply 1")])
            self.assertTrue(adapter.awaiting)

            # 4. Reply 2 arrives & settles -> delivers ONLY Reply 2 (ZERO duplicate Reply 1!)
            mono[0] = 107.0
            pane[0] = ["$ ready", "> q1", "Reply 1", "> q2", "Reply 2"]
            daemon.poll_once()
            mono[0] = 110.0
            daemon.poll_once()
            self.assertEqual(tg.sent, [(42, "Reply 1"), (42, "Reply 2")])
            mono[0] = 205.0
            daemon.poll_once()
            self.assertEqual(tg.sent, [(42, "Reply 1"), (42, "Reply 2")])
            self.assertFalse(adapter.awaiting)

    def test_multi_user_to_joining_mid_poll_receives_reply_and_keeps_watcher_alive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mono = [100.0]
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42, 99}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                idle_settle_s=2.0,
            )
            tg = FakeTelegram()
            daemon = BridgeDaemon(
                cfg,
                telegram=tg,  # type: ignore[arg-type]
                state=BridgeState(root / "state" / "state.json"),
                adapter=TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok"),
                mono_clock_fn=lambda: mono[0],
            )
            pane = [["$ ready"]]
            canonical = PaneInfo(canonical_target="worker:0.0", command="python3", cwd="/workspace/app", in_mode=False)

            with (
                patch("tmux_tg_bridge.bridge.send_text"),
                patch("tmux_tg_bridge.bridge.inspect_pane", return_value=canonical),
                patch(
                    "tmux_tg_bridge.adapters.capture_pane_lines",
                    side_effect=lambda _t, **_k: (list(pane[0]), False),
                ),
                patch("tmux_tg_bridge.adapters.time.monotonic", side_effect=lambda: mono[0]),
            ):
                daemon.handle_command_or_text(42, "/to worker task-1")
                mono[0] = 101.0
                pane[0] = ["$ ready", "> task-1", "Answer-1"]
                daemon.poll_once()  # observes change

                # Hook watcher.poll_batch so User 99 registers /to MID-POLL right when Reply 1 settles!
                watcher = daemon._to_watchers["worker:0.0"][1]
                orig_poll = watcher.poll_batch
                joined = [False]

                def _poll_with_mid_join() -> PollBatch:
                    batch = orig_poll()
                    if batch.replies and not joined[0]:
                        joined[0] = True
                        daemon.handle_command_or_text(99, "/to worker:0.0 task-2")
                    return batch

                watcher.poll_batch = _poll_with_mid_join  # type: ignore[method-assign]
                mono[0] = 105.0
                daemon.poll_once()

                # Both 42 AND late-joining 99 received Answer-1, AND watcher stayed alive for task-2!
                got_a1 = {cid for cid, txt in tg.sent if "Answer-1" in txt}
                self.assertEqual(got_a1, {42, 99})
                self.assertIn("worker:0.0", daemon._to_watchers)
                self.assertTrue(watcher.awaiting)

                # Answer-2 arrives separately and is delivered to both callers, then watcher cleans up!
                mono[0] = 106.0
                pane[0] = ["$ ready", "> task-1", "Answer-1", "> task-2", "Answer-2"]
                daemon.poll_once()
                mono[0] = 110.0
                daemon.poll_once()

                got_a2 = {cid for cid, txt in tg.sent if "Answer-2" in txt}
                self.assertEqual(got_a2, {42, 99})
                # Watcher remains active during follow-up, then cleans up silently once follow-up expires
                self.assertIn("worker:0.0", daemon._to_watchers)
                mono[0] = 205.0
                daemon.poll_once()
                self.assertNotIn("worker:0.0", daemon._to_watchers)

    def test_broadcast_tracks_per_user_outcomes_and_retries_transient_without_spamming_delivered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mono = [100.0]
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42, 99}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
            )
            tg = FakeTelegram()
            user99_fails = [1]

            def _outcomes(cid: int, _chunk: str, _md: bool) -> SendOutcome:
                if cid == 99 and user99_fails[0] > 0:
                    user99_fails[0] -= 1
                    return SendOutcome(status="retryable", status_code=502, error="bad gateway")
                return SendOutcome(status="ok")

            tg.chunk_outcomes = _outcomes
            daemon = BridgeDaemon(
                cfg,
                telegram=tg,  # type: ignore[arg-type]
                state=BridgeState(root / "state" / "state.json"),
                adapter=TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok"),
                mono_clock_fn=lambda: mono[0],
            )

            # First attempt: 42 succeeds, 99 gets 502 -> returns False and queues pending broadcast
            self.assertFalse(daemon._broadcast("bridge online", parse_markdown=False))
            self.assertEqual(tg.sent, [(42, "bridge online")])
            self.assertEqual(len(daemon._pending_broadcasts), 1)

            # Next poll_once(): retries ONLY user 99 (never spams user 42!), then clears queue!
            mono[0] = 102.0
            daemon.poll_once()
            self.assertEqual(tg.sent, [(42, "bridge online"), (99, "bridge online")])
            self.assertEqual(len(daemon._pending_broadcasts), 0)

    def test_per_update_staleness_clock_and_stale_service_messages_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now_wall = [1_700_200_000.0]
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="tmux",
                state_dir=root / "state",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
                max_message_age_s=120,
                attachments_enabled=True,
                min_free_bytes=0,
            )
            tg = FakeTelegram()
            daemon = BridgeDaemon(
                cfg,
                telegram=tg,  # type: ignore[arg-type]
                state=BridgeState(root / "state" / "state.json"),
                adapter=TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok"),
                wall_clock_fn=lambda: now_wall[0],
            )

            # Simulate slow update 1 advancing wall_clock by 200s during attachment handling
            def _slow_attachment(_cid: int, _att: object) -> bool:
                now_wall[0] += 200.0
                return True

            daemon.handle_incoming_attachment = _slow_attachment  # type: ignore[method-assign]

            msg_ts = int(now_wall[0] - 10)  # Fresh (10s old) at batch start, 210s old after update 1!
            old_ts = int(now_wall[0] - 5000)

            with patch("tmux_tg_bridge.bridge.send_text") as mock_send:
                daemon.process_updates(
                    [
                        # Low 1: Stale service events MUST stay 100% silent (zero stale notice!)
                        {
                            "update_id": 1,
                            "message": {
                                "date": old_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "pinned_message": {"message_id": 1},
                            },
                        },
                        {
                            "update_id": 2,
                            "message": {
                                "date": old_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "message_auto_delete_timer_changed": {"message_auto_delete_time": 86400},
                            },
                        },
                        # Slow attachment advances wall clock by 200s
                        {
                            "update_id": 3,
                            "message": {
                                "date": msg_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "document": {"file_id": "slow1", "file_name": "big.bin", "file_size": 10},
                            },
                        },
                        # M5: Update 4 is now 210s old (>120s limit) when dispatched -> skipped as stale!
                        {
                            "update_id": 4,
                            "message": {
                                "date": msg_ts,
                                "from": {"id": 42},
                                "chat": {"id": 42, "type": "private"},
                                "text": "became stale mid batch",
                            },
                        },
                    ]
                )

            mock_send.assert_not_called()
            self.assertEqual(daemon.state.get("update_offset"), 5)
            self.assertEqual(len(tg.sent), 1)
            self.assertIn("Skipped 1 old message(s)", tg.sent[0][1])
            self.assertIn("became stale mid batch", tg.sent[0][1])

            # handle_message() also keeps stale service messages silent
            tg.sent.clear()
            daemon.handle_message(
                {
                    "date": old_ts,
                    "from": {"id": 42},
                    "chat": {"id": 42, "type": "private"},
                    "pinned_message": {"message_id": 2},
                }
            )
            self.assertEqual(tg.sent, [])

    def test_main_exit_code_78_on_401_and_invalid_config_systemd_policy_and_sigterm_backoff(self) -> None:
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sighup = signal.getsignal(signal.SIGHUP) if hasattr(signal, "SIGHUP") else None
        try:
            # 1. M7: Invalid config exits with EXIT_CONFIG_ERROR (78)
            with tempfile.TemporaryDirectory() as td:
                missing_env = Path(td) / "nonexistent.env"
                err = io.StringIO()
                with redirect_stderr(err):
                    rc_cfg = bridge_main(["--env-file", str(missing_env)])
                self.assertEqual(rc_cfg, EXIT_CONFIG_ERROR)
                self.assertEqual(EXIT_CONFIG_ERROR, 78)

            # 2. M7: Startup HTTP 401 exits with EXIT_CONFIG_ERROR (78)
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                env_file = root / "bridge.env"
                env_file.write_text(
                    f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=42\nTG_BRIDGE_TARGET=worker:0.0\n",
                    encoding="utf-8",
                )
                env_file.chmod(0o600)
                err = io.StringIO()
                with (
                    patch(
                        "tmux_tg_bridge.bridge.TelegramClient.get_me_with_retry",
                        side_effect=TelegramAPIError("Telegram HTTP 401 on getMe: Unauthorized", status_code=401),
                    ),
                    redirect_stderr(err),
                ):
                    rc_401 = bridge_main(["--env-file", str(env_file), "--state-dir", str(root / "state")])
                self.assertEqual(rc_401, EXIT_CONFIG_ERROR)

            # 3. M7: Supplied systemd service prevents restart loop on exit 78
            service_path = Path(__file__).resolve().parent.parent / "contrib" / "tmux-tg-bridge.service"
            service_text = service_path.read_text(encoding="utf-8")
            self.assertIn("RestartPreventExitStatus=78", service_text)

            # 4. Actual SIGTERM delivered during get_me_with_retry() backoff exits daemon cleanly!
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = BridgeConfig(
                    bot_token=SAMPLE_TOKEN,
                    allowed_user_ids=frozenset({42}),
                    target="coordinator:0.0",
                    adapter="tmux",
                    state_dir=root / "state",
                    brain_dir=root / "brain",
                    conv_id=None,
                    pi_session_path=None,
                )
                from tmux_tg_bridge.telegram import TelegramClient

                real_tg = TelegramClient(SAMPLE_TOKEN)
                daemon = BridgeDaemon(
                    cfg,
                    telegram=real_tg,
                    state=BridgeState(root / "state" / "state.json"),
                    adapter=TmuxIdleAdapter(target="coordinator:0.0", capture_fn=lambda _t: "ok"),
                )

                def _fail_and_send_sigterm() -> dict[str, object]:
                    threading.Timer(0.05, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
                    raise TelegramAPIError("Temporary DNS failure", status_code=None)

                real_tg.get_me = _fail_and_send_sigterm  # type: ignore[method-assign]
                with redirect_stderr(io.StringIO()):
                    daemon.run()
                self.assertTrue(daemon.stop_event.is_set())
        finally:
            signal.signal(signal.SIGTERM, orig_sigterm)
            signal.signal(signal.SIGINT, orig_sigint)
            if orig_sighup is not None and hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, orig_sighup)
        self.assertIs(signal.getsignal(signal.SIGTERM), orig_sigterm)
        self.assertIs(signal.getsignal(signal.SIGINT), orig_sigint)
        if orig_sighup is not None and hasattr(signal, "SIGHUP"):
            self.assertIs(signal.getsignal(signal.SIGHUP), orig_sighup)

    def test_permanent_400_dropped_reply_notifies_user_and_403_does_not_loop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mono = [100.0]

            # 1. Permanent 400 on primary reply -> sends plain-text /peek notice, commits, delivers next reply
            cfg = BridgeConfig(
                bot_token=SAMPLE_TOKEN,
                allowed_user_ids=frozenset({42}),
                target="coordinator:0.0",
                adapter="agy",
                state_dir=root / "state1",
                brain_dir=root / "brain",
                conv_id=None,
                pi_session_path=None,
            )
            adapter1 = _StaticBatchAdapter([["corrupt-payload", "after-payload"]])
            tg1 = FakeTelegram()
            tg1.chunk_outcomes = lambda _cid, chunk, _m: (
                SendOutcome(status="permanent", status_code=400, error="Bad Request: invalid UTF-8")
                if chunk == "corrupt-payload"
                else SendOutcome(status="ok")
            )
            daemon1 = BridgeDaemon(
                cfg,
                telegram=tg1,  # type: ignore[arg-type]
                state=BridgeState(root / "state1" / "state.json"),
                adapter=adapter1,
                mono_clock_fn=lambda: mono[0],
            )
            with redirect_stderr(io.StringIO()):
                daemon1.poll_once()
            self.assertEqual(adapter1.commits, 1)
            self.assertEqual(
                tg1.sent_with_mode,
                [
                    (42, "A reply from coordinator:0.0 couldn't be delivered — use /peek coordinator:0.0", False),
                    (42, "after-payload", True),
                ],
            )

            # 2. Permanent 400 on /to watcher reply -> notice names the /to target!
            pane = [["$ ready"]]
            canonical = PaneInfo(canonical_target="worker:0.0", command="python3", cwd="/workspace/app", in_mode=False)
            tg2 = FakeTelegram()
            tg2.chunk_outcomes = lambda _cid, chunk, _m: (
                SendOutcome(status="permanent", status_code=400, error="Bad Request")
                if "secret-broken" in chunk
                else SendOutcome(status="ok")
            )
            daemon2 = BridgeDaemon(
                cfg,
                telegram=tg2,  # type: ignore[arg-type]
                state=BridgeState(root / "state2" / "state.json"),
                adapter=_StaticBatchAdapter([]),
                mono_clock_fn=lambda: mono[0],
            )
            with (
                patch("tmux_tg_bridge.bridge.send_text"),
                patch("tmux_tg_bridge.bridge.inspect_pane", return_value=canonical),
                patch(
                    "tmux_tg_bridge.adapters.capture_pane_lines",
                    side_effect=lambda _t, **_k: (list(pane[0]), False),
                ),
                patch("tmux_tg_bridge.adapters.time.monotonic", side_effect=lambda: mono[0]),
                redirect_stderr(io.StringIO()),
            ):
                daemon2.handle_command_or_text(42, "/to worker run job")
                mono[0] = 101.0
                pane[0] = ["$ ready", "> run job", "secret-broken"]
                daemon2.poll_once()
                mono[0] = 106.0
                daemon2.poll_once()
            self.assertIn(
                (42, "A reply from worker:0.0 couldn't be delivered — use /peek worker:0.0", False),
                tg2.sent_with_mode,
            )

            # 3. Permanent 400 when notice itself ALSO returns 400 -> one-shot only, NO infinite recursion/loop!
            adapter3 = _StaticBatchAdapter([["always-bad"]])
            tg3 = FakeTelegram()
            calls3: list[str] = []

            def _always_400(_cid: int, chunk: str, _m: bool) -> SendOutcome:
                calls3.append(chunk)
                return SendOutcome(status="permanent", status_code=400, error="Bad Request")

            tg3.chunk_outcomes = _always_400
            daemon3 = BridgeDaemon(
                cfg,
                telegram=tg3,  # type: ignore[arg-type]
                state=BridgeState(root / "state3" / "state.json"),
                adapter=adapter3,
                mono_clock_fn=lambda: mono[0],
            )
            with redirect_stderr(io.StringIO()):
                daemon3.poll_once()
            self.assertEqual(adapter3.commits, 1)
            self.assertEqual(len(calls3), 2)
            self.assertEqual(calls3[0], "always-bad")
            self.assertIn("couldn't be delivered — use /peek coordinator:0.0", calls3[1])

            # 4. Permanent 403 (bot blocked) -> MUST NOT attempt to send a notice at all!
            adapter4 = _StaticBatchAdapter([["blocked-msg", "second-blocked"]])
            tg4 = FakeTelegram()
            calls4: list[str] = []

            def _always_403(_cid: int, chunk: str, _m: bool) -> SendOutcome:
                calls4.append(chunk)
                return SendOutcome(status="permanent", status_code=403, error="Forbidden: bot was blocked")

            tg4.chunk_outcomes = _always_403
            daemon4 = BridgeDaemon(
                cfg,
                telegram=tg4,  # type: ignore[arg-type]
                state=BridgeState(root / "state4" / "state.json"),
                adapter=adapter4,
                mono_clock_fn=lambda: mono[0],
            )
            with redirect_stderr(io.StringIO()):
                daemon4.poll_once()
            self.assertEqual(adapter4.commits, 1)
            self.assertEqual(calls4, ["blocked-msg"])
            self.assertEqual(tg4.sent, [])


if __name__ == "__main__":
    unittest.main()
