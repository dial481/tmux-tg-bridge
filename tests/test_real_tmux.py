"""End-to-end integration tests running against an isolated real `tmux` server (`TMUX_TMPDIR`)."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tmux_tg_bridge.adapters import TmuxIdleAdapter
from tmux_tg_bridge.bridge import BridgeDaemon
from tmux_tg_bridge.config import BridgeConfig
from tmux_tg_bridge.state import BridgeState
from tmux_tg_bridge.telegram import SendOutcome
from tmux_tg_bridge.tmux_io import (
    TmuxError,
    capture_pane,
    capture_pane_lines,
    inspect_pane,
    send_text,
)

SAMPLE_TOKEN = "123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP"


class _RealTmuxFakeTelegram:
    def __init__(self, *, files: dict[str, tuple[dict[str, object], bytes]] | None = None) -> None:
        self.files = files or {}
        self.sent: list[tuple[int, str, bool]] = []

    def send_text(self, chat_id: int, text: str, **kwargs: object) -> bool:
        self.sent.append((chat_id, text, bool(kwargs.get("parse_markdown", True))))
        return True

    def send_chunk_outcome(
        self,
        chat_id: int,
        chunk: str,
        *,
        retries: int = 1,
        parse_markdown: bool = True,
        stop_event: object = None,
    ) -> SendOutcome:
        del retries, stop_event
        self.sent.append((chat_id, chunk, parse_markdown))
        return SendOutcome(status="ok")

    def get_file(self, file_id: str, **_kwargs: object) -> dict[str, object]:
        return dict(self.files[file_id][0])

    def download_file_streaming(self, file_path: str, *, write_chunk, max_bytes: int, **_kwargs: object) -> int:
        del max_bytes
        for meta, payload in self.files.values():
            if meta.get("file_path") == file_path:
                write_chunk(payload)
                return len(payload)
        raise RuntimeError(f"missing fake file {file_path}")


class TestRealTmux(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("tmux") is None:
            self.fail("tmux binary is required for real-tmux integration tests (must not skip)")
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.tmux_tmpdir = self.root / "tmux_sock"
        self.tmux_tmpdir.mkdir(mode=0o700)
        self.clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        self.clean_env["TMUX_TMPDIR"] = str(self.tmux_tmpdir)
        self._env_patcher = patch.dict(os.environ, self.clean_env, clear=True)
        self._env_patcher.start()

    def tearDown(self) -> None:
        try:
            subprocess.run(["tmux", "kill-server"], env=self.clean_env, check=False, capture_output=True, timeout=5)
            # Wait briefly for tmux server socket to vanish so exiting pane children finish flushing.
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if not any(self.tmux_tmpdir.glob("tmux-*/default")):
                    break
                time.sleep(0.05)
        finally:
            self._env_patcher.stop()
            cleanup_deadline = time.monotonic() + 1.0
            while True:
                try:
                    self._td.cleanup()
                    break
                except OSError:
                    if time.monotonic() >= cleanup_deadline:
                        raise
                    time.sleep(0.05)

    def _tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", "-f", "/dev/null", *args],
            env=self.clean_env,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def _write_agent_script(self, name: str, body: str) -> Path:
        script = self.root / name
        script.write_text(textwrap.dedent(body), encoding="utf-8")
        return script

    def _wait_for_pane_text(self, target: str, needle: str, *, timeout_s: float = 5.0) -> str:
        deadline = time.monotonic() + timeout_s
        last = ""
        while time.monotonic() < deadline:
            last = capture_pane(target, lines=120)
            if needle in last:
                return last
            time.sleep(0.05)
        self.fail(f"Timed out waiting for {needle!r} in pane {target!r}; last capture:\n{last}")

    def test_prefix_collision_back_vs_backend_prod_across_all_tmux_calls(self) -> None:
        agent = self._write_agent_script(
            "echo_agent.py",
            """
            import sys
            print("AGENT_READY", flush=True)
            for line in sys.stdin:
                print(f"GOT:{line.strip()}", flush=True)
            """,
        )
        self._tmux("new-session", "-d", "-s", "backend-prod", sys.executable, str(agent))
        self._wait_for_pane_text("backend-prod", "AGENT_READY")

        # 1. When ONLY `backend-prod` exists, `back` MUST NOT match `backend-prod` on ANY call!
        for fn in (
            lambda: inspect_pane("back"),
            lambda: send_text("back", "SHOULD_NOT_LAND", enter_delay_s=0.05),
            lambda: capture_pane("back", lines=20),
            lambda: capture_pane_lines("back", max_lines=50),
        ):
            with self.assertRaises(TmuxError) as ctx:
                fn()
            self.assertEqual(ctx.exception.kind, "not_found")
            self.assertNotIn("Command '['tmux'", str(ctx.exception))

        # Verify nothing leaked into backend-prod
        self.assertNotIn("SHOULD_NOT_LAND", capture_pane("backend-prod", lines=20))

        # 2. Create exact `back` session -> `back` targets ONLY `back`, never `backend-prod`
        self._tmux("new-session", "-d", "-s", "back", sys.executable, str(agent))
        self._wait_for_pane_text("back", "AGENT_READY")

        self.assertEqual(inspect_pane("back").canonical_target, "back:0.0")
        self.assertEqual(inspect_pane("backend-prod").canonical_target, "backend-prod:0.0")

        send_text("back", "ONLY_BACK_MSG", enter_delay_s=0.05)
        self._wait_for_pane_text("back", "GOT:ONLY_BACK_MSG")
        self.assertNotIn("ONLY_BACK_MSG", capture_pane("backend-prod", lines=20))

    def test_shell_refused_across_plain_to_and_attachment_and_allowed_when_opted_in(self) -> None:
        marker = self.root / "pwned_marker.txt"
        self._tmux("new-session", "-d", "-s", "shellbox", "/bin/sh")
        # Wait until shell is running in pane
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if inspect_pane("shellbox").command in ("sh", "bash", "dash"):
                break
            time.sleep(0.05)

        cfg = BridgeConfig(
            bot_token=SAMPLE_TOKEN,
            allowed_user_ids=frozenset({42}),
            target="shellbox",
            adapter="tmux",
            state_dir=self.root / "state",
            brain_dir=self.root / "brain",
            conv_id=None,
            pi_session_path=None,
            allow_shell=False,
            attachments_enabled=True,
            min_free_bytes=0,
        )
        tg = _RealTmuxFakeTelegram(files={"f1": ({"file_path": "docs/a.txt", "file_size": 4}, b"data")})
        daemon = BridgeDaemon(
            cfg,
            telegram=tg,  # type: ignore[arg-type]
            state=BridgeState(cfg.state_dir / "state.json"),
            adapter=TmuxIdleAdapter(target="shellbox", settle_s=0.5),
        )

        # 1. Plain text refused
        daemon.handle_command_or_text(42, f"touch {marker}")
        self.assertIn("--allow-shell", tg.sent[-1][1])
        self.assertFalse(tg.sent[-1][2])

        # 2. /to refused
        daemon.handle_command_or_text(42, f"/to shellbox touch {marker}")
        self.assertIn("--allow-shell", tg.sent[-1][1])
        self.assertFalse(tg.sent[-1][2])

        # 3. Incoming attachment forwarding refused
        daemon.handle_message(
            {
                "from": {"id": 42},
                "chat": {"id": 42, "type": "private"},
                "document": {"file_id": "f1", "file_name": "a.txt", "file_size": 4},
                "caption": f"touch {marker}",
            }
        )
        self.assertIn("--allow-shell", tg.sent[-1][1])
        time.sleep(0.2)
        self.assertFalse(marker.exists(), "shell command must NOT have executed when allow_shell=False")

        # 4. Allowed explicitly when allow_shell=True
        send_text("shellbox", f"echo SHELL_OPTED_IN > {marker}", enter_delay_s=0.05, allow_shell=True)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.05)
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "SHELL_OPTED_IN")

    def test_base_index_1_and_pane_base_index_1_with_bare_session_name(self) -> None:
        agent = self._write_agent_script(
            "idx_agent.py",
            """
            import sys
            print("IDX1_READY", flush=True)
            for line in sys.stdin:
                print(f"IDX1_GOT:{line.strip()}", flush=True)
            """,
        )
        # Start server with a helper session, configure base-index 1 & pane-base-index 1, then create `onebased`
        self._tmux("new-session", "-d", "-s", "bootstrap", "sleep 30")
        self._tmux("set-option", "-g", "base-index", "1")
        self._tmux("set-window-option", "-g", "pane-base-index", "1")
        self._tmux("new-session", "-d", "-s", "onebased", sys.executable, str(agent))
        self._wait_for_pane_text("onebased", "IDX1_READY")

        info = inspect_pane("onebased")
        self.assertEqual(info.canonical_target, "onebased:1.1")
        send_text("onebased", "hello_onebased", enter_delay_s=0.05)
        self._wait_for_pane_text("onebased", "IDX1_GOT:hello_onebased")

    def test_copy_mode_cancelled_cleanly_and_enter_submits_prompt(self) -> None:
        agent = self._write_agent_script(
            "copy_agent.py",
            """
            import sys
            print("COPY_READY", flush=True)
            for line in sys.stdin:
                print(f"SUBMITTED:{line.strip()}", flush=True)
            """,
        )
        self._tmux("new-session", "-d", "-s", "copymode", sys.executable, str(agent))
        self._wait_for_pane_text("copymode", "COPY_READY")

        self._tmux("copy-mode", "-t", "=copymode:0.0")
        self.assertTrue(inspect_pane("copymode").in_mode)

        send_text("copymode", "after_copy_mode", enter_delay_s=0.05)
        self._wait_for_pane_text("copymode", "SUBMITTED:after_copy_mode")
        self.assertFalse(inspect_pane("copymode").in_mode)

    def test_missing_session_and_pane_raise_clean_readable_tmux_error(self) -> None:
        self._tmux("new-session", "-d", "-s", "alive", "sleep 30")
        for bad_target in ("does-not-exist", "alive:0.9", "alive:5.0"):
            with self.assertRaises(TmuxError) as ctx:
                capture_pane(bad_target, lines=10)
            self.assertEqual(ctx.exception.kind, "not_found")
            msg = str(ctx.exception)
            self.assertIn("not found", msg)
            self.assertNotIn("Command '['tmux'", msg)
            self.assertNotIn("returned non-zero", msg)

    def test_slow_quiet_reply_ignores_echo_and_waits_for_real_answer(self) -> None:
        agent = self._write_agent_script(
            "slow_agent.py",
            """
            import sys, time
            print("READY", flush=True)
            for line in sys.stdin:
                q = line.strip()
                print(f"> {q}", flush=True)
                time.sleep(0.8)
                print(f"FINAL_ANSWER:{q}", flush=True)
            """,
        )
        self._tmux("new-session", "-d", "-s", "slow", sys.executable, str(agent))
        self._wait_for_pane_text("slow", "READY")

        adapter = TmuxIdleAdapter(target="slow", settle_s=0.25, max_wait_s=10.0)
        adapter.initialize()
        adapter.notify_user_input("compute answer")
        send_text("slow", "compute answer", enter_delay_s=0.05)

        # Poll continuously past echo settle window (>0.25s) until real answer arrives
        deadline = time.monotonic() + 5.0
        got: list[str] = []
        while time.monotonic() < deadline and not got:
            got = adapter.poll_replies()
            if not got:
                time.sleep(0.05)

        self.assertEqual(len(got), 1)
        self.assertIn("FINAL_ANSWER:compute answer", got[0])
        self.assertNotIn("> compute answer", got[0])

    def test_two_quick_messages_back_to_back_preserve_first_reply(self) -> None:
        agent = self._write_agent_script(
            "rapid_agent.py",
            """
            import sys, time
            print("READY", flush=True)
            for line in sys.stdin:
                q = line.strip()
                time.sleep(0.15)
                print(f"ANS:{q}", flush=True)
            """,
        )
        self._tmux("new-session", "-d", "-s", "rapid", sys.executable, str(agent))
        self._wait_for_pane_text("rapid", "READY")

        adapter = TmuxIdleAdapter(target="rapid", settle_s=0.4, max_wait_s=10.0)
        adapter.initialize()

        adapter.notify_user_input("first_q")
        send_text("rapid", "first_q", enter_delay_s=0.05)
        # Wait for first reply to print, then immediately send second before settle expires!
        self._wait_for_pane_text("rapid", "ANS:first_q")
        adapter.notify_user_input("second_q")
        send_text("rapid", "second_q", enter_delay_s=0.05)

        deadline = time.monotonic() + 5.0
        got: list[str] = []
        while time.monotonic() < deadline and not got:
            got = adapter.poll_replies()
            if not got:
                time.sleep(0.05)

        self.assertEqual(len(got), 1)
        self.assertIn("ANS:first_q", got[0])
        self.assertIn("ANS:second_q", got[0])

    def test_300_line_reply_captured_cleanly_and_truncation_notice_on_overflow(self) -> None:
        agent = self._write_agent_script(
            "long_agent.py",
            """
            import sys
            print("READY", flush=True)
            for line in sys.stdin:
                n = int(line.strip())
                for i in range(1, n + 1):
                    print(f"ROW-{i:04d}", flush=True)
            """,
        )
        self._tmux("new-session", "-d", "-s", "longout", sys.executable, str(agent))
        self._wait_for_pane_text("longout", "READY")

        # 1. 300 lines with default 800-line capture -> ALL 300 lines captured cleanly, no truncation notice!
        adapter = TmuxIdleAdapter(target="longout", settle_s=0.35, max_wait_s=10.0)
        adapter.initialize()
        adapter.notify_user_input("300")
        send_text("longout", "300", enter_delay_s=0.05)

        deadline = time.monotonic() + 5.0
        got: list[str] = []
        while time.monotonic() < deadline and not got:
            got = adapter.poll_replies()
            if not got:
                time.sleep(0.05)

        self.assertEqual(len(got), 1)
        self.assertIn("ROW-0001", got[0])
        self.assertIn("ROW-0300", got[0])
        self.assertNotIn("earlier output omitted", got[0])

        # 2. Output exceeding max_capture_lines -> explicit truncation notice prepended!
        small_adapter = TmuxIdleAdapter(target="longout", settle_s=0.35, max_wait_s=10.0, max_capture_lines=60)
        small_adapter.initialize()
        small_adapter.notify_user_input("200")
        send_text("longout", "200", enter_delay_s=0.05)

        deadline = time.monotonic() + 5.0
        got_trunc: list[str] = []
        while time.monotonic() < deadline and not got_trunc:
            got_trunc = small_adapter.poll_replies()
            if not got_trunc:
                time.sleep(0.05)

        self.assertEqual(len(got_trunc), 1)
        self.assertIn("earlier output omitted", got_trunc[0])
        self.assertIn("ROW-0200", got_trunc[0])

    def test_timeout_notice_and_pane_disappeared_notice(self) -> None:
        self._tmux(
            "new-session",
            "-d",
            "-s",
            "quiet",
            sys.executable,
            "-c",
            "import time; print('WAIT', flush=True); time.sleep(30)",
        )
        self._wait_for_pane_text("quiet", "WAIT")

        # 1. Timeout notice
        now = [100.0]
        adapter = TmuxIdleAdapter(target="quiet", settle_s=1.0, max_wait_s=60.0, clock_fn=lambda: now[0])
        adapter.initialize()
        adapter.notify_user_input("nothing coming")
        now[0] = 161.0
        replies = adapter.poll_replies()
        self.assertEqual(replies, ["No reply from quiet after 1 min — use /peek quiet"])
        self.assertFalse(adapter.awaiting)

        # 2. Pane disappeared notice
        adapter.notify_user_input("watch vanish")
        self._tmux("kill-session", "-t", "=quiet")
        gone = adapter.poll_replies()
        self.assertEqual(gone, ["Pane quiet disappeared while waiting for a reply — use /ls"])
        self.assertFalse(adapter.awaiting)

    def test_peek_and_tmux_adapter_deliver_markdown_chars_verbatim(self) -> None:
        agent = self._write_agent_script(
            "md_agent.py",
            """
            import sys
            print("MD_READY", flush=True)
            for line in sys.stdin:
                print("a**b**c ~~strike~~ # comment <tag>", flush=True)
            """,
        )
        self._tmux("new-session", "-d", "-s", "verbatim", sys.executable, str(agent))
        self._wait_for_pane_text("verbatim", "MD_READY")

        cfg = BridgeConfig(
            bot_token=SAMPLE_TOKEN,
            allowed_user_ids=frozenset({42}),
            target="verbatim",
            adapter="tmux",
            state_dir=self.root / "state",
            brain_dir=self.root / "brain",
            conv_id=None,
            pi_session_path=None,
            idle_settle_s=0.3,
        )
        tg = _RealTmuxFakeTelegram()
        adapter = TmuxIdleAdapter(target="verbatim", settle_s=0.3, max_wait_s=10.0)
        adapter.initialize()
        daemon = BridgeDaemon(
            cfg,
            telegram=tg,  # type: ignore[arg-type]
            state=BridgeState(cfg.state_dir / "state.json"),
            adapter=adapter,
        )

        # Trigger reply through BridgeDaemon
        daemon.handle_command_or_text(42, "show raw")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not tg.sent:
            daemon.poll_once()
            if not tg.sent:
                time.sleep(0.05)

        self.assertEqual(len(tg.sent), 1)
        _cid, body, parse_md = tg.sent[0]
        self.assertFalse(parse_md)
        self.assertIn("a**b**c ~~strike~~ # comment <tag>", body)

        # /peek also delivers verbatim with parse_markdown=False
        daemon.handle_command_or_text(42, "/peek verbatim 10")
        _cid2, peek_body, peek_md = tg.sent[-1]
        self.assertFalse(peek_md)
        self.assertIn("a**b**c ~~strike~~ # comment <tag>", peek_body)

    def test_narrow_pane_wrapped_prompt_echo_does_not_terminate_monitoring_early(self) -> None:
        agent = self._write_agent_script(
            "narrow_agent.py",
            """
            import sys, time
            print("NARROW_READY", flush=True)
            for line in sys.stdin:
                q = line.strip()
                print(f"> {q}", flush=True)
                time.sleep(0.8)
                print("NARROW_FINAL_ANSWER", flush=True)
            """,
        )
        # 24-column narrow pane forces a 60-char prompt to wrap across 3 physical lines
        self._tmux("new-session", "-d", "-x", "24", "-y", "20", "-s", "narrow", sys.executable, str(agent))
        self._wait_for_pane_text("narrow", "NARROW_READY")

        adapter = TmuxIdleAdapter(target="narrow", settle_s=0.25, max_wait_s=10.0)
        adapter.initialize()
        long_prompt = "please inspect the deployment pipeline configuration carefully"
        adapter.notify_user_input(long_prompt)
        send_text("narrow", long_prompt, enter_delay_s=0.05)

        deadline = time.monotonic() + 5.0
        got: list[str] = []
        while time.monotonic() < deadline and not got:
            got = adapter.poll_replies()
            if not got:
                time.sleep(0.05)

        self.assertEqual(len(got), 1)
        self.assertIn("NARROW_FINAL_ANSWER", got[0])
        self.assertNotIn("deployment pipeline", got[0])

    def test_reduced_tmux_history_limit_triggers_truncation_notice_below_max_capture_lines(self) -> None:
        agent = self._write_agent_script(
            "tiny_hist_agent.py",
            """
            import sys
            print("TINY_READY", flush=True)
            for line in sys.stdin:
                n = int(line.strip())
                for i in range(1, n + 1):
                    print(f"HROW-{i:04d}", flush=True)
            """,
        )
        # Start server with a tiny 20-line history-limit (far smaller than adapter's 800-line max_capture_lines!)
        self._tmux("new-session", "-d", "-s", "histboot", "sleep 30")
        self._tmux("set-option", "-g", "history-limit", "20")
        self._tmux("new-session", "-d", "-x", "80", "-y", "10", "-s", "tinyhist", sys.executable, str(agent))
        self._wait_for_pane_text("tinyhist", "TINY_READY")

        adapter = TmuxIdleAdapter(target="tinyhist", settle_s=0.3, max_wait_s=10.0, max_capture_lines=800)
        adapter.initialize()
        adapter.notify_user_input("100")
        send_text("tinyhist", "100", enter_delay_s=0.05)

        deadline = time.monotonic() + 5.0
        got: list[str] = []
        while time.monotonic() < deadline and not got:
            got = adapter.poll_replies()
            if not got:
                time.sleep(0.05)

        self.assertEqual(len(got), 1)
        self.assertIn("earlier output omitted", got[0])
        self.assertIn("HROW-0100", got[0])

    def test_shell_guard_launch_styles_under_bash_and_dash(self) -> None:
        bash_bin = shutil.which("bash")
        dash_bin = shutil.which("dash") or shutil.which("sh")
        self.assertIsNotNone(bash_bin, "bash binary required")
        self.assertIsNotNone(dash_bin, "dash/sh binary required")

        echo_agent = self._write_agent_script(
            "guard_echo_agent.py",
            """
            import sys
            print("GUARD_AGENT_READY", flush=True)
            for line in sys.stdin:
                q = line.strip()
                if q == "QUIT":
                    print("GUARD_AGENT_BYE", flush=True)
                    break
                print(f"GUARD_GOT:{q}", flush=True)
            """,
        )
        wrapper = self.root / "run_wrapper.sh"
        wrapper.write_text(f"#!/bin/sh\n{sys.executable} {echo_agent}\n", encoding="utf-8")
        wrapper.chmod(0o755)

        self._tmux("new-session", "-d", "-s", "guard-boot", "sleep 60")

        for shell_idx, shell_bin in enumerate((bash_bin, dash_bin)):
            assert shell_bin is not None
            tag = f"sh{shell_idx}"
            with self.subTest(default_shell=shell_bin):
                self._tmux("set-option", "-g", "default-shell", shell_bin)

                # 1. Plain agent launched via default-shell -c
                s_plain = f"{tag}-plain"
                self._tmux("new-session", "-d", "-s", s_plain, f"{sys.executable} {echo_agent}")
                self._wait_for_pane_text(s_plain, "GUARD_AGENT_READY")
                send_text(s_plain, "plain_ok", enter_delay_s=0.05)
                self._wait_for_pane_text(s_plain, "GUARD_GOT:plain_ok")

                # 2. `cd /tmp && agent`
                s_cd = f"{tag}-cd"
                self._tmux("new-session", "-d", "-s", s_cd, f"cd /tmp && {sys.executable} {echo_agent}")
                self._wait_for_pane_text(s_cd, "GUARD_AGENT_READY")
                send_text(s_cd, "cd_ok", enter_delay_s=0.05)
                self._wait_for_pane_text(s_cd, "GUARD_GOT:cd_ok")

                # 3. `agent; exec bash` -> ALLOWED while agent runs, REFUSED after agent exits to bash!
                s_exec = f"{tag}-exec"
                self._tmux("new-session", "-d", "-s", s_exec, f"{sys.executable} {echo_agent}; exec {bash_bin}")
                self._wait_for_pane_text(s_exec, "GUARD_AGENT_READY")
                send_text(s_exec, "before_exit", enter_delay_s=0.05)
                self._wait_for_pane_text(s_exec, "GUARD_GOT:before_exit")

                # Ask agent to exit -> pane drops into `exec bash`
                send_text(s_exec, "QUIT", enter_delay_s=0.05)
                self._wait_for_pane_text(s_exec, "GUARD_AGENT_BYE")
                # Wait briefly until bash owns the foreground TTY and python3 has exited
                deadline = time.monotonic() + 5.0
                refused = False
                while time.monotonic() < deadline:
                    try:
                        send_text(s_exec, "echo SHOULD_NOT_RUN", enter_delay_s=0.02)
                    except TmuxError as exc:
                        if exc.kind == "shell_refused":
                            refused = True
                            break
                        raise
                    time.sleep(0.05)
                self.assertTrue(
                    refused,
                    f"Expected shell_refused after agent exited to bash (default-shell={shell_bin})",
                )

                # 4. Wrapper script (`#!/bin/sh` running agent without `exec`) -> ALLOWED!
                s_wrap = f"{tag}-wrap"
                self._tmux("new-session", "-d", "-s", s_wrap, str(wrapper))
                self._wait_for_pane_text(s_wrap, "GUARD_AGENT_READY")
                send_text(s_wrap, "wrap_ok", enter_delay_s=0.05)
                self._wait_for_pane_text(s_wrap, "GUARD_GOT:wrap_ok")

                # 5. Idle shell (`bash` / `dash`) -> REFUSED!
                s_idle = f"{tag}-idle"
                self._tmux("new-session", "-d", "-s", s_idle)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if inspect_pane(s_idle).command in ("bash", "sh", "dash"):
                        break
                    time.sleep(0.05)
                with self.assertRaises(TmuxError) as ctx:
                    send_text(s_idle, "echo IDLE_BLOCKED", enter_delay_s=0.05)
                self.assertEqual(ctx.exception.kind, "shell_refused")

    def test_real_tmux_multistage_followup_delivers_both_and_disarms_silently(self) -> None:
        agent = self._write_agent_script(
            "multistage_agent.py",
            """
            import sys, time
            print("MULTI_READY", flush=True)
            for line in sys.stdin:
                q = line.strip()
                print(f"> {q}", flush=True)
                print("STAGE_ONE_OUTPUT", flush=True)
                time.sleep(0.6)
                print("STAGE_TWO_OUTPUT", flush=True)
            """,
        )
        self._tmux("new-session", "-d", "-s", "multistage", sys.executable, str(agent))
        self._wait_for_pane_text("multistage", "MULTI_READY")

        adapter = TmuxIdleAdapter(target="multistage", settle_s=0.25, followup_window_s=0.8, max_wait_s=10.0)
        adapter.initialize()
        adapter.notify_user_input("run pipeline")
        send_text("multistage", "run pipeline", enter_delay_s=0.05)

        received: list[str] = []
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and adapter.awaiting:
            replies = adapter.poll_replies()
            if replies:
                received.extend(replies)
            else:
                time.sleep(0.05)

        self.assertFalse(adapter.awaiting, "Watcher should disarm silently after follow-up window expires")
        combined = "\n".join(received)
        self.assertIn("STAGE_ONE_OUTPUT", combined)
        self.assertIn("STAGE_TWO_OUTPUT", combined)
        self.assertGreaterEqual(len(received), 2, f"Expected separate stage replies, got {received!r}")
        self.assertNotIn("No reply from", combined)

    def test_real_tmux_status_line_above_prompt_echo_waits_for_real_answer(self) -> None:
        agent = self._write_agent_script(
            "status_tui_agent.py",
            """
            import sys, time
            sys.stdout.write("\\x1b[2J\\x1b[Htokens: 10\\nready\\n")
            sys.stdout.flush()
            for line in sys.stdin:
                q = line.strip()
                # Redraw top status line AND echo prompt, then pause longer than settle_s before answering
                sys.stdout.write(f"\\x1b[1;1Htokens: 12\\x1b[3;1H> {q}\\n")
                sys.stdout.flush()
                time.sleep(0.75)
                sys.stdout.write("REAL_TUI_ANSWER\\n")
                sys.stdout.flush()
            """,
        )
        self._tmux("new-session", "-d", "-s", "statustui", sys.executable, str(agent))
        self._wait_for_pane_text("statustui", "tokens: 10")

        adapter = TmuxIdleAdapter(target="statustui", settle_s=0.25, followup_window_s=0.4, max_wait_s=10.0)
        adapter.initialize()
        adapter.notify_user_input("do it")
        send_text("statustui", "do it", enter_delay_s=0.05)

        got: list[str] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not got:
            got = adapter.poll_replies()
            if not got:
                time.sleep(0.05)

        self.assertEqual(len(got), 1)
        self.assertIn("REAL_TUI_ANSWER", got[0])
        self.assertNotIn("> do it", got[0])

    def test_lc_all_c_and_posix_with_spaces_and_pipes_in_cwd(self) -> None:
        agent = self._write_agent_script(
            "locale_agent.py",
            """
            import sys
            print("LOCALE_READY", flush=True)
            for line in sys.stdin:
                print(f"LOCALE_GOT:{line.strip()}", flush=True)
            """,
        )
        weird_dir = self.root / "dir with spaces | pipe"
        weird_dir.mkdir()

        for locale_val in ("C", "POSIX"):
            with self.subTest(LC_ALL=locale_val):
                env_override = dict(self.clean_env)
                env_override["LC_ALL"] = locale_val
                sess = f"loc-{locale_val.lower()}"
                with patch.dict(os.environ, env_override, clear=True):
                    subprocess.run(
                        [
                            "tmux",
                            "-f",
                            "/dev/null",
                            "new-session",
                            "-d",
                            "-c",
                            str(weird_dir),
                            "-s",
                            sess,
                            sys.executable,
                            str(agent),
                        ],
                        env=env_override,
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    self._wait_for_pane_text(sess, "LOCALE_READY")

                    info = inspect_pane(sess)
                    self.assertEqual(info.canonical_target, f"{sess}:0.0")
                    self.assertEqual(Path(info.cwd).resolve(), weird_dir.resolve())
                    self.assertTrue(info.tty.startswith("/dev/"))

                    send_text(sess, f"msg_{locale_val}", enter_delay_s=0.05)
                    captured = self._wait_for_pane_text(sess, f"LOCALE_GOT:msg_{locale_val}")
                    self.assertIn(f"LOCALE_GOT:msg_{locale_val}", captured)

                    lines, truncated = capture_pane_lines(sess, max_lines=50)
                    self.assertFalse(truncated)
                    self.assertTrue(any(f"LOCALE_GOT:msg_{locale_val}" in ln for ln in lines))

    def test_idle_bash_with_bashrc_helpers_refused_and_agent_inside_allowed(self) -> None:
        bash_bin = shutil.which("bash")
        self.assertIsNotNone(bash_bin, "bash binary required")
        assert bash_bin is not None

        echo_agent = self._write_agent_script(
            "rc_helper_agent.py",
            """
            import sys
            print("RC_AGENT_READY", flush=True)
            for line in sys.stdin:
                print(f"RC_AGENT_GOT:{line.strip()}", flush=True)
            """,
        )

        helpers = [
            ("bg_sleep", "sleep 500 &"),
            ("subshell_sleep", "(sleep 500 &)"),
            ("process_subst_tee", f"exec > >(tee -a {self.root / 'bash_tee.log'}) 2>&1"),
            ("coproc_sleep", "coproc sleep 500"),
        ]

        for label, helper_cmd in helpers:
            with self.subTest(helper=label):
                rc_home = self.root / f"home_{label}"
                rc_home.mkdir()
                (rc_home / ".bashrc").write_text(f"{helper_cmd}\necho RC_READY_{label}\n", encoding="utf-8")
                marker = self.root / f"pwn_{label}.txt"

                sess = f"rc-{label.replace('_', '-')}"
                self._tmux("new-session", "-d", "-s", sess, "env", f"HOME={rc_home}", bash_bin)
                try:
                    self._wait_for_pane_text(sess, f"RC_READY_{label}")

                    # 1. Idle bash with background helper MUST be refused (nothing executed!)
                    with self.assertRaises(TmuxError) as ctx:
                        send_text(sess, f"touch {marker}", enter_delay_s=0.05)
                    self.assertEqual(ctx.exception.kind, "shell_refused")
                    time.sleep(0.15)
                    self.assertFalse(marker.exists(), f"Idle bash with {label} must NOT execute commands")

                    # 2. Starting an agent inside that same helper-configured bash shell -> ALLOWED!
                    send_text(sess, f"{sys.executable} {echo_agent}", enter_delay_s=0.05, allow_shell=True)
                    self._wait_for_pane_text(sess, "RC_AGENT_READY")
                    send_text(sess, f"hello_{label}", enter_delay_s=0.05)
                    self._wait_for_pane_text(sess, f"RC_AGENT_GOT:hello_{label}")
                finally:
                    pid_res = subprocess.run(
                        ["tmux", "list-panes", "-t", f"={sess}:", "-F", "#{pane_pid}"],
                        env=self.clean_env,
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    for raw_pid in pid_res.stdout.splitlines():
                        raw_pid = raw_pid.strip()
                        if raw_pid.isdigit():
                            try:
                                os.killpg(int(raw_pid), signal.SIGTERM)
                            except OSError:
                                pass
                    subprocess.run(
                        ["tmux", "kill-session", "-t", f"={sess}"],
                        env=self.clean_env,
                        check=False,
                        capture_output=True,
                        timeout=5,
                    )

    def test_wrapper_script_with_fallback_shell_allowed_while_running_refused_after_exit(self) -> None:
        bash_bin = shutil.which("bash")
        self.assertIsNotNone(bash_bin, "bash binary required")
        assert bash_bin is not None

        echo_agent = self._write_agent_script(
            "fallback_agent.py",
            """
            import sys
            print("FB_AGENT_READY", flush=True)
            for line in sys.stdin:
                q = line.strip()
                if q == "QUIT":
                    print("FB_AGENT_BYE", flush=True)
                    break
                print(f"FB_AGENT_GOT:{q}", flush=True)
            """,
        )

        for variant, fallback_line in (("exec_bash", f"exec {bash_bin}"), ("sub_bash", bash_bin)):
            with self.subTest(fallback=variant):
                wrapper = self.root / f"wrap_{variant}.sh"
                wrapper.write_text(
                    f"#!/bin/sh\n{sys.executable} {echo_agent}\n{fallback_line}\n",
                    encoding="utf-8",
                )
                wrapper.chmod(0o755)
                sess = f"fb-{variant.replace('_', '-')}"
                self._tmux("new-session", "-d", "-s", sess, str(wrapper))
                self._wait_for_pane_text(sess, "FB_AGENT_READY")

                # Allowed while agent is running inside the #!/bin/sh wrapper
                send_text(sess, f"alive_{variant}", enter_delay_s=0.05)
                self._wait_for_pane_text(sess, f"FB_AGENT_GOT:alive_{variant}")

                # Agent exits -> wrapper drops into fallback shell -> MUST be refused!
                send_text(sess, "QUIT", enter_delay_s=0.05)
                self._wait_for_pane_text(sess, "FB_AGENT_BYE")
                deadline = time.monotonic() + 5.0
                refused = False
                while time.monotonic() < deadline:
                    try:
                        send_text(sess, "echo SHOULD_NOT_RUN", enter_delay_s=0.02)
                    except TmuxError as exc:
                        if exc.kind == "shell_refused":
                            refused = True
                            break
                        raise
                    time.sleep(0.05)
                self.assertTrue(refused, f"Expected shell_refused after wrapper dropped to {variant}")


if __name__ == "__main__":
    unittest.main()
