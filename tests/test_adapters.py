"""Unit & regression tests for AgyAdapter, PiAdapter project-scoping/offsets/rotation, and TmuxIdleAdapter."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from tmux_tg_bridge.adapters import (
    AgyAdapter,
    PiAdapter,
    PiOneShotWatcher,
    TmuxIdleAdapter,
    encode_pi_session_dir,
    encode_pi_session_dirname,
)
from tmux_tg_bridge.state import BridgeState
from tmux_tg_bridge.tmux_io import TmuxError


class TestAdapters(unittest.TestCase):
    def test_agy_partial_jsonl_unicode_sep_and_commit_after_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conv_id = "conv_12345678"
            logs = root / "brain" / conv_id / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            t_path = logs / "transcript.jsonl"
            full_path = logs / "transcript_full.jsonl"

            old_line = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "old message"})
            t_path.write_text(old_line + "\n", encoding="utf-8")
            full_path.write_text(old_line + "\n", encoding="utf-8")

            state = BridgeState(root / "state.json")
            adapter = AgyAdapter(brain_dir=root / "brain", conv_id=conv_id, state=state)
            adapter.initialize()
            self.assertEqual(adapter.poll_replies(), [])

            # 1. Partial line without trailing \n MUST NOT be dropped or skipped
            part1 = '{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Hello'
            part2 = ' world\u2028with line sep"}\n'
            with t_path.open("ab") as fh:
                fh.write(part1.encode("utf-8"))
            self.assertEqual(adapter.poll_replies(), [])

            # Finish flushing the line (with U+2028 inside JSON string)
            with t_path.open("ab") as fh:
                fh.write(part2.encode("utf-8"))
            batch = adapter.poll_batch()
            self.assertEqual(batch.replies, ["Hello world\u2028with line sep"])
            # Without commit(), next poll MUST redeliver (zero silent loss on Telegram failure!)
            batch_retry = adapter.poll_batch()
            self.assertEqual(batch_retry.replies, ["Hello world\u2028with line sep"])
            batch_retry.commit()
            self.assertEqual(adapter.poll_replies(), [])

            # 2. Truncated reply resolves from transcript_full.jsonl at exact 1-based line number (line 3)
            trunc_line = json.dumps(
                {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Trunc...", "truncated_fields": ["content"]}
            )
            full_line = json.dumps(
                {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Complete untruncated body"}
            )
            with t_path.open("a", encoding="utf-8") as fh:
                fh.write(trunc_line + "\n")
            with full_path.open("a", encoding="utf-8") as fh:
                fh.write((part1 + part2).replace("\u2028", "\\u2028"))
                fh.write(full_line + "\n")
            self.assertEqual(adapter.poll_replies(), ["Complete untruncated body"])

    def test_agy_transcript_rotation_matched_resume_and_unmatched_eof_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conv_id = "conv_rotate01"
            logs = root / "brain" / conv_id / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            t_path = logs / "transcript.jsonl"

            l1 = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "first"})
            l2 = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "second"})
            t_path.write_text(l1 + "\n" + l2 + "\n", encoding="utf-8")

            state = BridgeState(root / "state.json")
            adapter = AgyAdapter(brain_dir=root / "brain", conv_id=conv_id, state=state)
            adapter.initialize()
            self.assertEqual(adapter.poll_replies(), [])

            # 1. Atomic file replacement (new inode) retaining prior lines + adding a new line -> resumes cleanly
            l3 = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "third-after-rotate"})
            tmp_new = logs / "transcript.jsonl.new"
            tmp_new.write_text(l1 + "\n" + l2 + "\n" + l3 + "\n", encoding="utf-8")
            os.replace(tmp_new, t_path)
            self.assertEqual(adapter.poll_replies(), ["third-after-rotate"])
            self.assertEqual(adapter.poll_replies(), [])

            # 2. Replaced/truncated with unrecognized content -> jumps to EOF with concise notice, NO replay
            unrelated = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "historic-do-not-replay"})
            tmp_trunc = logs / "transcript.jsonl.trunc"
            tmp_trunc.write_text(unrelated + "\n", encoding="utf-8")
            os.replace(tmp_trunc, t_path)
            batch = adapter.poll_batch()
            self.assertEqual(len(batch.replies), 1)
            self.assertIn("Transcript file was replaced", batch.replies[0])
            self.assertEqual(batch.auto_send_eligible, [False])
            batch.commit()
            self.assertEqual(adapter.poll_replies(), [])

            # Subsequent genuinely new line still delivers normally
            l4 = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "after-eof-recovery"})
            with t_path.open("a", encoding="utf-8") as fh:
                fh.write(l4 + "\n")
            self.assertEqual(adapter.poll_replies(), ["after-eof-recovery"])

    def test_agy_new_conversation_detection_deterministic_and_no_cross_project_hijack(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            now = [1_700_000_100.0]

            def _mk_conv(cid: str, lines: list[dict[str, object]], mtime: float) -> Path:
                p = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
                os.utime(p, (mtime, mtime))
                return p

            old_cid = "conv_old_0001"
            other_project_cid = "conv_other_02"
            new_cid = "conv_new_0003"

            _mk_conv(
                old_cid,
                [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "old history"}],
                mtime=now[0] - 60.0,
            )

            state = BridgeState(root / "state.json")
            state.update(agy_conv_id=old_cid)
            adapter = AgyAdapter(brain_dir=brain, conv_id=None, state=state, clock_fn=lambda: now[0])
            adapter.initialize()
            self.assertEqual(state.get("agy_conv_id"), old_cid)

            # Another project starts a brand-new conversation with a different prompt -> MUST NOT hijack!
            _mk_conv(
                other_project_cid,
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nunrelated project task\n</USER_REQUEST>",
                        "created_at": "2023-11-14T22:15:01Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "other project secret"},
                ],
                mtime=now[0] + 1.0,
            )

            adapter.notify_user_input("run unit tests now", sent_at=now[0])
            now[0] += 2.0
            self.assertEqual(adapter.poll_replies(), [])
            self.assertEqual(state.get("agy_conv_id"), old_cid)

            # Now OUR conversation starts and receives the exact prompt Telegram sent (with an earlier message)
            _mk_conv(
                new_cid,
                [
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "earlier greeting should not replay"},
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nrun unit tests now\n</USER_REQUEST>",
                        "created_at": "2023-11-14T22:15:01Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "All 50 tests passed!"},
                ],
                mtime=now[0],
            )
            replies = adapter.poll_replies()
            self.assertEqual(len(replies), 2)
            self.assertIn("Switched to new conversation conv_new", replies[0])
            self.assertEqual(replies[1], "All 50 tests passed!")
            self.assertEqual(state.get("agy_conv_id"), new_cid)
            self.assertEqual(adapter.poll_replies(), [])

    def test_agy_pinned_conversation_notifies_instead_of_overriding_and_rebind_short_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            now = [1_700_000_200.0]

            pinned_cid = "pinned01_aaaa"
            newer_cid = "newer999_bbbb"

            p_old = brain / pinned_cid / ".system_generated" / "logs" / "transcript.jsonl"
            p_old.parent.mkdir(parents=True)
            p_old.write_text(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "init"}) + "\n")
            os.utime(p_old, (now[0] - 20.0, now[0] - 20.0))

            state = BridgeState(root / "state.json")
            adapter = AgyAdapter(brain_dir=brain, conv_id=pinned_cid, state=state, clock_fn=lambda: now[0])
            adapter.initialize()

            adapter.notify_user_input("deploy staging", sent_at=now[0])
            now[0] += 3.0
            p_new = brain / newer_cid / ".system_generated" / "logs" / "transcript.jsonl"
            p_new.parent.mkdir(parents=True)
            p_new.write_text(
                json.dumps({"type": "USER_INPUT", "content": "deploy staging", "created_at": "2023-11-14T22:16:41Z"})
                + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "deployed"})
                + "\n"
            )
            os.utime(p_new, (now[0], now[0]))

            notices = adapter.poll_replies()
            self.assertEqual(len(notices), 1)
            self.assertIn("pinned to pinned01", notices[0])
            self.assertIn("/rebind newer999", notices[0])
            # Remains pinned until user explicitly calls /rebind
            self.assertEqual(state.get("agy_conv_id"), pinned_cid)
            # One-time notice does not spam on repeated polls
            self.assertEqual(adapter.poll_replies(), [])

            # /rebind with 8-char short prefix resolves unambiguously
            summary = adapter.rebind("newer999")
            self.assertIn(newer_cid, summary)
            self.assertEqual(state.get("agy_conv_id"), newer_cid)

    def test_encode_pi_session_dir_matches_exact_pi_algorithm_and_confines(self) -> None:
        self.assertEqual(encode_pi_session_dirname("/workspace/app"), "--workspace-app--")
        self.assertEqual(
            encode_pi_session_dirname("/workspace/my [proj] (v1) @team"),
            "--workspace-my [proj] (v1) @team--",
        )
        self.assertEqual(
            encode_pi_session_dirname("/workspace/foo:bar/café"),
            "--workspace-foo-bar-café--",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            resolved = encode_pi_session_dir("/workspace/my [proj]", sessions_root=root)
            self.assertEqual(resolved.name, "--workspace-my [proj]--")
            self.assertTrue(resolved.is_relative_to(root.resolve()))

    def test_pi_adapter_project_scoping_per_file_offsets_header_ts_and_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions_root = root / "sessions"
            proj_cwd = "/workspace/my [app]"
            other_cwd = "/workspace/other-project"
            proj_dir = encode_pi_session_dir(proj_cwd, sessions_root=sessions_root)
            other_dir = encode_pi_session_dir(other_cwd, sessions_root=sessions_root)
            proj_dir.mkdir(parents=True)
            other_dir.mkdir(parents=True)

            # Bridge started at 2026-12-25T15:00:00Z
            bridge_start = 1_798_210_800.0

            # Pre-bridge session in our project (older header timestamp)
            s1 = proj_dir / "s1.jsonl"
            s1.write_text(
                json.dumps({"type": "session", "id": "s1", "timestamp": "2026-12-25T14:00:00.000Z"})
                + "\n"
                + json.dumps(
                    {
                        "type": "message",
                        "id": "m0",
                        "timestamp": "2026-12-25T14:05:00.000Z",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "Old history"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            # Brand-new much newer file in OTHER project -> MUST NEVER be read!
            other_s = other_dir / "other.jsonl"
            other_s.write_text(
                json.dumps({"type": "session", "id": "other", "timestamp": "2026-12-25T15:05:00.000Z"})
                + "\n"
                + json.dumps(
                    {
                        "type": "message",
                        "id": "ox1",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "OTHER PROJECT"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(other_s, (s1.stat().st_atime + 100, s1.stat().st_mtime + 100))

            pane_running = [False]

            def fake_pane_info(_t: str) -> tuple[str, str] | None:
                if not pane_running[0]:
                    return None
                return ("pi", proj_cwd)

            state = BridgeState(root / "state.json")
            adapter = PiAdapter(
                session_path=None,
                state=state,
                sessions_root=sessions_root,
                target="worker:0.0",
                pane_info_fn=fake_pane_info,
                bridge_started_at=bridge_start,
            )
            # Pane not running at startup -> defers lazily, does NOT scan other_dir!
            adapter.initialize()
            self.assertEqual(adapter.poll_replies(), [])
            self.assertIsNone(state.get("pi_session_file"))

            # Pane comes up -> sees s1 (pre-bridge header) -> starts at EOF (zero replay!)
            pane_running[0] = True
            self.assertEqual(adapter.poll_replies(), [])
            self.assertEqual(state.get("pi_session_file"), str(s1.resolve()))

            # Append message to s1
            with s1.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m1",
                            "timestamp": "2026-12-25T15:01:00.000Z",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "From s1"}],
                            },
                        }
                    )
                    + "\n"
                )
            self.assertEqual(adapter.poll_replies(), ["From s1"])

            # Brand-new post-bridge session s2 (header timestamp >= bridge_start, trailing Z) -> reads from byte 0
            s2 = proj_dir / "s2.jsonl"
            s2.write_text(
                json.dumps({"type": "session", "id": "s2", "timestamp": "2026-12-25T15:02:00.000Z"})
                + "\n"
                + json.dumps(
                    {
                        "type": "message",
                        "id": "m2",
                        "timestamp": "2026-12-25T15:02:05.000Z",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "From s2"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(s2, (s1.stat().st_atime + 10, s1.stat().st_mtime + 10))
            self.assertEqual(adapter.poll_replies(), ["From s2"])

            # Alternating back to s1 -> resumes from s1's saved offset (NEVER replays "From s1"!)
            with s1.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m3",
                            "timestamp": "2026-12-25T15:03:00.000Z",
                            "message": {"role": "assistant", "content": [{"type": "text", "text": "Second from s1"}]},
                        }
                    )
                    + "\n"
                )
            os.utime(s1, (s2.stat().st_atime + 10, s2.stat().st_mtime + 10))
            self.assertEqual(adapter.poll_replies(), ["Second from s1"])

            # Alternating back to s2 without new bytes -> returns [] (zero replay!)
            os.utime(s2, (s1.stat().st_atime + 10, s1.stat().st_mtime + 10))
            self.assertEqual(adapter.poll_replies(), [])

            # /rebind confinement: reject outside root, symlinks, and non-.jsonl files
            outside = root / "outside.jsonl"
            outside.write_text("{}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside Pi sessions root"):
                adapter.rebind(str(outside))
            with self.assertRaisesRegex(ValueError, "outside Pi sessions root"):
                adapter.rebind("../outside.jsonl")

            link = proj_dir / "link.jsonl"
            link.symlink_to(s1)
            with self.assertRaisesRegex(ValueError, "symlinked"):
                adapter.rebind(str(link))

            not_jsonl = proj_dir / "notes.txt"
            not_jsonl.write_text("hi\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"\.jsonl"):
                adapter.rebind(str(not_jsonl))

            # Valid rebind inside root works and no-arg rebind switches back to latest in project dir
            rel_s1 = f"{proj_dir.name}/s1.jsonl"
            self.assertIn("s1.jsonl", adapter.rebind(rel_s1))
            self.assertIn("s2.jsonl", adapter.rebind(None))

    def test_pi_adapter_rotation_matched_id_and_unmatched_eof_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions_root = root / "sessions"
            sessions_root.mkdir()
            sfile = sessions_root / "s1.jsonl"
            hdr = json.dumps({"type": "session", "id": "s1", "timestamp": "2026-12-25T14:00:00Z"})
            m1 = json.dumps(
                {
                    "type": "message",
                    "id": "entry-1",
                    "timestamp": "2026-12-25T14:01:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "one"}]},
                }
            )
            sfile.write_text(hdr + "\n" + m1 + "\n", encoding="utf-8")

            state = BridgeState(root / "state.json")
            adapter = PiAdapter(session_path=sfile, state=state, sessions_root=sessions_root)
            adapter.initialize()
            self.assertEqual(adapter.poll_replies(), [])

            # 1. File replaced (new inode) preserving entry-1 + adding entry-2 -> delivers ONLY entry-2
            m2 = json.dumps(
                {
                    "type": "message",
                    "id": "entry-2",
                    "timestamp": "2026-12-25T14:02:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "two"}]},
                }
            )
            tmp_new = sessions_root / "s1.jsonl.tmp"
            tmp_new.write_text(hdr + "\n" + m1 + "\n" + m2 + "\n", encoding="utf-8")
            os.replace(tmp_new, sfile)
            self.assertEqual(adapter.poll_replies(), ["two"])

            # 2. File replaced with completely unrelated IDs/timestamps -> jumps to EOF + emits notice, zero replay
            unrecognized = json.dumps(
                {
                    "type": "message",
                    "id": "totally-different",
                    "timestamp": "2026-12-25T15:00:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "do-not-replay"}]},
                }
            )
            tmp_trunc = sessions_root / "s1.jsonl.trunc"
            tmp_trunc.write_text(unrecognized + "\n", encoding="utf-8")
            os.replace(tmp_trunc, sfile)
            batch = adapter.poll_batch()
            self.assertEqual(len(batch.replies), 1)
            self.assertIn("Session file rotated/truncated", batch.replies[0])
            self.assertEqual(batch.auto_send_eligible, [False])
            batch.commit()
            self.assertEqual(adapter.poll_replies(), [])

    def test_tmux_idle_adapter_echo_filtering_rapid_messages_long_output_and_notices(self) -> None:
        now = [100.0]
        screen_lines: list[list[str]] = [["$ prompt", "ready"]]
        truncated = [False]
        raise_err: list[Exception | None] = [None]

        def fake_capture(_t: str) -> tuple[list[str], bool]:
            if raise_err[0] is not None:
                raise raise_err[0]
            return list(screen_lines[0]), truncated[0]

        adapter = TmuxIdleAdapter(
            target="codex:0.0",
            settle_s=3.0,
            max_wait_s=60.0,
            capture_lines_fn=fake_capture,
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        adapter.notify_user_input("run tests")
        self.assertTrue(adapter.awaiting)

        # 1. Echo-only output settles past settle_s -> MUST NOT emit or disarm!
        now[0] = 101.0
        screen_lines[0] = ["$ prompt", "ready", "> run tests"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 106.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertTrue(adapter.awaiting)

        # Real answer arrives later -> emits ONLY the answer (echo stripped!)
        now[0] = 107.0
        screen_lines[0] = ["$ prompt", "ready", "> run tests", "Done: 42 tests passed."]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 111.0
        batch = adapter.poll_batch()
        self.assertEqual(batch.replies, ["Done: 42 tests passed."])
        self.assertTrue(adapter.awaiting)
        batch.commit()
        # Enters follow-up window (stays awaiting until followup_window_s expires silently)
        self.assertTrue(adapter.awaiting)
        self.assertIn("followup", adapter.status_summary())
        now[0] = 165.0  # past max_wait_s cap (100 + 60 = 160) -> silent disarm, NO timeout notice
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # 2. Rapid second message preserves baseline; failed 2nd send does NOT disarm active watcher
        now[0] = 170.0
        adapter.notify_user_input("first prompt")
        now[0] = 172.0
        screen_lines[0] = ["$ prompt", "ready", "> run tests", "Done: 42 tests passed.", "> first prompt", "Reply 1"]
        adapter.notify_user_input("second prompt")
        adapter.cancel_user_input()  # simulates 2nd send_text failing
        self.assertTrue(adapter.awaiting)  # 1st watcher stays armed!
        now[0] = 173.0
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 177.0
        self.assertEqual(adapter.poll_replies(), ["Reply 1"])
        self.assertTrue(adapter.awaiting)
        now[0] = 240.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # 3. Single cancel disarms cleanly
        adapter.notify_user_input("will fail")
        adapter.cancel_user_input()
        self.assertFalse(adapter.awaiting)

        # 4. Truncation notice when history scrolled off the top
        screen_lines[0] = ["old-anchor"]
        adapter.initialize()
        now[0] = 250.0
        adapter.notify_user_input("dump")
        now[0] = 252.0
        screen_lines[0] = [f"out-{i}" for i in range(300)]
        truncated[0] = True
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 257.0
        replies = adapter.poll_replies()
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].startswith("[showing last 300 lines, earlier output omitted]\n"))
        self.assertIn("out-299", replies[0])
        truncated[0] = False

        # 5. Timeout emits clear notice and disarms on commit (even when starting from follow-up!)
        now[0] = 260.0
        adapter.notify_user_input("hang forever")
        now[0] = 330.0
        timeout_batch = adapter.poll_batch()
        self.assertEqual(timeout_batch.replies, ["No reply from codex:0.0 after 1 min — use /peek codex:0.0"])
        self.assertTrue(adapter.awaiting)
        timeout_batch.commit()
        self.assertFalse(adapter.awaiting)

        # 6. Transient timeout error does NOT falsely claim pane disappeared; not_found emits notice & disarms
        now[0] = 340.0
        adapter.notify_user_input("watch pane")
        raise_err[0] = TmuxError("tmux command timed out", kind="timeout", target="codex:0.0")
        self.assertEqual(adapter.poll_replies(), [])
        self.assertTrue(adapter.awaiting)

        raise_err[0] = TmuxError("Session/pane 'codex:0.0' not found — try /ls", kind="not_found", target="codex:0.0")
        gone_replies = adapter.poll_replies()
        self.assertEqual(gone_replies, ["Pane codex:0.0 disappeared while waiting for a reply — use /ls"])
        self.assertFalse(adapter.awaiting)

    def test_tmux_idle_adapter_fixed_footer_scroll_does_not_dump_old_history(self) -> None:
        old = "\n".join(
            [
                "very old line 1",
                "old article note about OPENROUTER_API_KEY",
                "Overall: ready to publish.",
                "──────────",
                "~/project",
                "cost $0.613",
            ]
        )
        new = "\n".join(
            [
                "old article note about OPENROUTER_API_KEY",
                "Overall: ready to publish.",
                "say HEYO",
                "HEYO",
                "──────────",
                "~/project",
                "cost $0.614",
            ]
        )
        diff = TmuxIdleAdapter._diff_new_lines(old, new)
        self.assertIn("HEYO", diff)
        self.assertNotIn("OPENROUTER_API_KEY", diff)
        self.assertNotIn("Overall: ready to publish.", diff)

    def test_pi_oneshot_watcher_snapshots_existing_files_waits_past_tool_use_and_notices(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdir = encode_pi_session_dir("/workspace/project-a", sessions_root=root)
            self.assertEqual(sdir.name, "--workspace-project-a--")
            sdir.mkdir(parents=True)

            sfile1 = sdir / "2026-12-20_a.jsonl"
            sfile1.write_text(
                json.dumps({"type": "session", "id": "a", "timestamp": "2026-12-20T10:00:00Z"})
                + "\n"
                + json.dumps(
                    {
                        "type": "message",
                        "id": "old-a",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "Old A"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            sfile2 = sdir / "2026-12-20_b.jsonl"
            sfile2.write_text(
                json.dumps({"type": "session", "id": "b", "timestamp": "2026-12-20T11:00:00Z"})
                + "\n"
                + json.dumps(
                    {
                        "type": "message",
                        "id": "old-b",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "Old B"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            mono = [100.0]
            wall = [1_798_210_800.0]
            pane_alive: list[bool | None] = [True]

            watcher = PiOneShotWatcher(
                session_dir=sdir,
                max_wait_s=60.0,
                target="worker:0.0",
                pane_exists_fn=lambda _t: pane_alive[0],
                clock_fn=lambda: mono[0],
                wall_clock_fn=lambda: wall[0],
            )
            watcher.notify_user_input()
            self.assertTrue(watcher.awaiting)

            # Touching sfile1 mtime so it becomes newest MUST NOT replay "Old A"
            os.utime(sfile1, (sfile2.stat().st_atime + 20, sfile2.stat().st_mtime + 20))
            self.assertEqual(watcher.poll_batch().replies, [])

            # Append user prompt + intermediate toolUse assistant turn (with thinking block)
            with sfile1.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "u1",
                            "message": {"role": "user", "content": [{"type": "text", "text": "status?"}]},
                        }
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "a1",
                            "message": {
                                "role": "assistant",
                                "stopReason": "toolUse",
                                "content": [
                                    {"type": "thinking", "thinking": "Internal thought: run git status first."},
                                    {"type": "toolCall", "name": "bash", "arguments": {"command": "git status"}},
                                ],
                            },
                        }
                    )
                    + "\n"
                )
            b1 = watcher.poll_batch()
            self.assertEqual(b1.replies, [])
            b1.commit()
            self.assertTrue(watcher.awaiting)

            # Append final assistant reply with thinking + clean text
            with sfile1.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "a2",
                            "message": {
                                "role": "assistant",
                                "stopReason": "stop",
                                "content": [
                                    {"type": "thinking", "thinking": "Keep concise and friendly."},
                                    {"type": "text", "text": "Feeling good, chief. **All clean.**"},
                                ],
                            },
                        }
                    )
                    + "\n"
                )
            b2 = watcher.poll_batch()
            self.assertEqual(b2.replies, ["Feeling good, chief. **All clean.**"])
            b2.commit()
            self.assertFalse(watcher.awaiting)

            # Timeout notice on expiry
            watcher.notify_user_input()
            mono[0] = 200.0
            bt = watcher.poll_batch()
            self.assertEqual(bt.replies, ["No reply from worker:0.0 after 1 min — use /peek worker:0.0"])
            bt.commit()
            self.assertFalse(watcher.awaiting)

            # Pane disappearance notice
            watcher.notify_user_input()
            pane_alive[0] = False
            bg = watcher.poll_batch()
            self.assertEqual(bg.replies, ["Pane worker:0.0 disappeared while waiting for a reply — use /ls"])
            bg.commit()
            self.assertFalse(watcher.awaiting)

    def test_pi_rotation_missing_id_never_falls_back_to_timestamps_same_inode_rewrite_and_incomplete_header(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions_root = root / "sessions"
            sessions_root.mkdir()
            sfile = sessions_root / "s1.jsonl"
            hdr = json.dumps({"type": "session", "id": "s1", "timestamp": "2026-12-25T14:00:00Z"})
            m1 = json.dumps(
                {
                    "type": "message",
                    "id": "entry-1",
                    "timestamp": "2026-12-25T14:01:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "one"}]},
                }
            )
            sfile.write_text(hdr + "\n" + m1 + "\n", encoding="utf-8")

            state = BridgeState(root / "state.json")
            adapter = PiAdapter(session_path=sfile, state=state, sessions_root=sessions_root)
            adapter.initialize()
            self.assertEqual(adapter.poll_replies(), [])

            # 1. H1: Rotated file has an EARLIER timestamp + LATER timestamp, but saved last_id ("entry-1") is ABSENT.
            # Must NOT fall back to timestamps (which would replay "HIST_REPLAY"); must jump to EOF with notice!
            other_hdr = json.dumps({"type": "session", "id": "other-s", "timestamp": "2026-12-25T14:00:00Z"})
            historic = json.dumps(
                {
                    "type": "message",
                    "id": "other-msg",
                    "timestamp": "2026-12-25T14:05:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "HIST_REPLAY"}]},
                }
            )
            tmp_rot = sessions_root / "s1.jsonl.rot"
            tmp_rot.write_text(other_hdr + "\n" + historic + "\n", encoding="utf-8")
            os.replace(tmp_rot, sfile)

            batch = adapter.poll_batch()
            self.assertEqual(len(batch.replies), 1)
            self.assertIn("Session file rotated/truncated", batch.replies[0])
            self.assertNotIn("HIST_REPLAY", batch.replies[0])
            batch.commit()
            self.assertEqual(adapter.poll_replies(), [])

            # 2. Same-inode rewrite with LARGER size & missing last_id -> detected via anchor hash, EOF notice!
            orig_ino = sfile.stat().st_ino
            rewritten_a = json.dumps(
                {
                    "type": "message",
                    "id": "rw-1",
                    "timestamp": "2026-12-25T14:00:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "REWRITE_OLD_1"}]},
                }
            )
            rewritten_b = json.dumps(
                {
                    "type": "message",
                    "id": "rw-2",
                    "timestamp": "2026-12-25T14:09:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "REWRITE_OLD_2_LONGER_PAYLOAD_HERE"}],
                    },
                }
            )
            with sfile.open("w", encoding="utf-8") as fh:
                fh.write(other_hdr + "\n" + rewritten_a + "\n" + rewritten_b + "\n")
            self.assertEqual(sfile.stat().st_ino, orig_ino)
            batch_rw = adapter.poll_batch()
            self.assertEqual(len(batch_rw.replies), 1)
            self.assertIn("Session file rotated/truncated", batch_rw.replies[0])
            batch_rw.commit()
            self.assertEqual(adapter.poll_replies(), [])

            # 3. Same H1 protection in PiOneShotWatcher when last_id is missing with overlapping timestamps
            wdir = root / "watcher_dir"
            wdir.mkdir()
            wf = wdir / "w.jsonl"
            wf.write_text(hdr + "\n" + m1 + "\n", encoding="utf-8")
            watcher = PiOneShotWatcher(session_dir=wdir, max_wait_s=60.0)
            watcher.notify_user_input()
            tmp_w = wdir / "w.jsonl.rot"
            tmp_w.write_text(other_hdr + "\n" + historic + "\n", encoding="utf-8")
            os.replace(tmp_w, wf)
            wb = watcher.poll_batch()
            self.assertEqual(len(wb.replies), 1)
            self.assertIn("Session file rotated/truncated", wb.replies[0])
            wb.commit()

            # 4. Timestamp fallback works ONLY when last_id was None (never recorded)
            no_id_file = sessions_root / "noid.jsonl"
            l_old = json.dumps(
                {
                    "type": "message",
                    "timestamp": "2026-12-25T14:01:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "seen-old"}]},
                }
            )
            no_id_file.write_text(l_old + "\n", encoding="utf-8")
            st_noid = BridgeState(root / "state_noid.json")
            ad_noid = PiAdapter(session_path=no_id_file, state=st_noid, sessions_root=sessions_root)
            ad_noid.initialize()
            l_new = json.dumps(
                {
                    "type": "message",
                    "timestamp": "2026-12-25T14:02:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "genuinely-new"}]},
                }
            )
            tmp_noid = sessions_root / "noid.jsonl.new"
            tmp_noid.write_text(l_old + "\n" + l_new + "\n", encoding="utf-8")
            os.replace(tmp_noid, no_id_file)
            self.assertEqual(ad_noid.poll_replies(), ["genuinely-new"])

            # 5. Incomplete header (no trailing newline yet) on a brand-new post-bridge file -> delivers once completed!
            inc_dir = root / "inc_sessions"
            inc_dir.mkdir()
            inc_file = inc_dir / "fresh.jsonl"
            bridge_start = 1_798_210_800.0  # 2026-12-25T15:00:00Z
            partial_hdr = '{"type":"session","id":"inc","timestamp":"2026-12-25T15:01:00Z"'
            inc_file.write_text(partial_hdr, encoding="utf-8")
            st_inc = BridgeState(root / "state_inc.json")
            ad_inc = PiAdapter(
                session_path=inc_file, state=st_inc, sessions_root=inc_dir, bridge_started_at=bridge_start
            )
            self.assertEqual(ad_inc.poll_replies(), [])
            with inc_file.open("a", encoding="utf-8") as fh:
                fh.write("}\n")
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "inc-1",
                            "timestamp": "2026-12-25T15:01:05Z",
                            "message": {"role": "assistant", "content": [{"type": "text", "text": "After header"}]},
                        }
                    )
                    + "\n"
                )
            self.assertEqual(ad_inc.poll_replies(), ["After header"])

    def test_pi_initialize_reads_post_bridge_session_created_during_startup_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions_root = root / "sessions"
            proj_cwd = "/workspace/boot-app"
            proj_dir = encode_pi_session_dir(proj_cwd, sessions_root=sessions_root)
            proj_dir.mkdir(parents=True)

            bridge_start = 1_798_210_800.0  # 2026-12-25T15:00:00Z
            state = BridgeState(root / "state.json")
            adapter = PiAdapter(
                session_path=None,
                state=state,
                sessions_root=sessions_root,
                target="worker:0.0",
                pane_info_fn=lambda _t: ("pi", proj_cwd),
                bridge_started_at=bridge_start,
            )

            # Session is created AFTER bridge_start while getMe() is still retrying, BEFORE initialize() runs!
            boot_s = proj_dir / "boot.jsonl"
            boot_s.write_text(
                json.dumps({"type": "session", "id": "boot", "timestamp": "2026-12-25T15:00:10Z"})
                + "\n"
                + json.dumps(
                    {
                        "type": "message",
                        "id": "b1",
                        "timestamp": "2026-12-25T15:00:15Z",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "Reply during boot"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            # M1: initialize() MUST NOT seed this post-bridge file at EOF!
            adapter.initialize()
            self.assertEqual(adapter.poll_replies(), ["Reply during boot"])
            self.assertEqual(adapter.poll_replies(), [])

    def test_pi_rebind_no_args_preserves_pin_on_failure_and_avoids_double_project_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_cwd = "/workspace/my-app"
            sessions_base = root / "sessions"
            proj_dir = encode_pi_session_dir(proj_cwd, sessions_root=sessions_base)
            proj_dir.mkdir(parents=True)

            s1 = proj_dir / "s1.jsonl"
            s1.write_text(
                json.dumps({"type": "session", "id": "s1", "timestamp": "2026-12-25T14:00:00Z"}) + "\n",
                encoding="utf-8",
            )

            pane_state: list[tuple[str, str] | None] = [None]
            state = BridgeState(root / "state.json")
            # Explicitly pinned file without explicit sessions_root -> defaults to proj_dir (--workspace-my-app--)
            adapter = PiAdapter(
                session_path=s1,
                state=state,
                sessions_root=None,
                target="worker:0.0",
                pane_info_fn=lambda _t: pane_state[0],
                bridge_started_at=1_798_210_800.0,
            )
            adapter.initialize()

            # 1. Failed /rebind (pane unavailable) MUST preserve the working pin!
            msg = adapter.rebind(None)
            self.assertIn("no Pi .jsonl session files found", msg)
            with s1.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "still-pinned",
                            "message": {"role": "assistant", "content": [{"type": "text", "text": "Pin intact"}]},
                        }
                    )
                    + "\n"
                )
            self.assertEqual(adapter.poll_replies(), ["Pin intact"])

            # 2. Once pane is available and newer s2 exists, /rebind (no args) must not double-append project dir!
            s2 = proj_dir / "s2.jsonl"
            s2.write_text(
                json.dumps({"type": "session", "id": "s2", "timestamp": "2026-12-25T15:01:00Z"}) + "\n",
                encoding="utf-8",
            )
            os.utime(s2, (s1.stat().st_atime + 20, s1.stat().st_mtime + 20))
            pane_state[0] = ("pi", proj_cwd)
            rebound = adapter.rebind(None)
            self.assertIn("rebound pi (latest) -> s2.jsonl", rebound)
            self.assertEqual(state.get("pi_session_file"), str(s2.resolve()))

    def test_rapid_two_messages_separately_arriving_replies_and_retry_no_dup_tmux_and_pi(self) -> None:
        # 1a. TmuxIdleAdapter H2: 2 rapid inputs -> Reply 1 settles -> stays awaiting -> Reply 2 arrives later!
        now = [100.0]
        screen: list[list[str]] = [["$ ready"]]
        adapter = TmuxIdleAdapter(
            target="codex:0.0",
            settle_s=2.0,
            max_wait_s=60.0,
            capture_lines_fn=lambda _t: (list(screen[0]), False),
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        adapter.notify_user_input("q1")
        adapter.notify_user_input("q2")

        now[0] = 101.0
        screen[0] = ["$ ready", "> q1", "Answer 1"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 104.0
        b1 = adapter.poll_batch()
        self.assertEqual(b1.replies, ["Answer 1"])
        b1.commit()
        self.assertTrue(adapter.awaiting, "Must remain awaiting for separately arriving 2nd reply!")

        now[0] = 105.0
        screen[0] = ["$ ready", "> q1", "Answer 1", "> q2", "Answer 2"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 108.0
        b2 = adapter.poll_batch()
        self.assertEqual(b2.replies, ["Answer 2"])
        b2.commit()
        self.assertTrue(adapter.awaiting)  # follow-up window active
        now[0] = 170.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # 1b. Combined rapid tmux replies -> when max_wait_s elapses after combined delivery, disarms SILENTLY
        #     (NO false timeout notice)!
        now_c = [100.0]
        screen_c: list[list[str]] = [["$ ready"]]
        adapter_c = TmuxIdleAdapter(
            target="codex:0.0",
            settle_s=2.0,
            max_wait_s=60.0,
            capture_lines_fn=lambda _t: (list(screen_c[0]), False),
            clock_fn=lambda: now_c[0],
        )
        adapter_c.initialize()
        adapter_c.notify_user_input("c1")
        adapter_c.notify_user_input("c2")
        now_c[0] = 101.0
        screen_c[0] = ["$ ready", "> c1", "Combined 1", "> c2", "Combined 2"]
        self.assertEqual(adapter_c.poll_replies(), [])
        now_c[0] = 104.0
        bc = adapter_c.poll_batch()
        self.assertEqual(len(bc.replies), 1)
        self.assertIn("Combined 1", bc.replies[0])
        self.assertIn("Combined 2", bc.replies[0])
        bc.commit()
        now_c[0] = 200.0
        self.assertEqual(adapter_c.poll_replies(), [], "Combined rapid replies must disarm silently with no timeout!")
        self.assertFalse(adapter_c.awaiting)

        # 2. TmuxIdleAdapter H3: Reply 1 uncommitted during retry when Msg 2 arrives -> commit still advances baseline!
        now[0] = 200.0
        adapter.notify_user_input("r1")
        now[0] = 201.0
        screen[0] = ["$ ready", "> q1", "Answer 1", "> q2", "Answer 2", "> r1", "Retry Answer 1"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 204.0
        pending_b1 = adapter.poll_batch()
        self.assertEqual(pending_b1.replies, ["Retry Answer 1"])

        # Msg 2 arrives BEFORE pending_b1.commit() runs!
        now[0] = 205.0
        adapter.notify_user_input("r2")
        # Delivery retry succeeds and commits Reply 1
        pending_b1.commit()
        self.assertTrue(adapter.awaiting)

        now[0] = 206.0
        screen[0] = [
            "$ ready",
            "> q1",
            "Answer 1",
            "> q2",
            "Answer 2",
            "> r1",
            "Retry Answer 1",
            "> r2",
            "Retry Answer 2",
        ]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 209.0
        b_second = adapter.poll_batch()
        self.assertEqual(b_second.replies, ["Retry Answer 2"])
        self.assertNotIn("Retry Answer 1", b_second.replies[0])
        b_second.commit()
        now[0] = 300.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # 3. PiOneShotWatcher H2 + H3: rapid 2 messages + retry commit after 2nd input -> zero loss, zero dup!
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sf = sdir / "s.jsonl"
            sf.write_text(json.dumps({"type": "session", "id": "s", "timestamp": "2026-12-25T14:00:00Z"}) + "\n")
            mono = [10.0]
            watcher = PiOneShotWatcher(session_dir=sdir, max_wait_s=60.0, clock_fn=lambda: mono[0])
            watcher.notify_user_input("first")
            with sf.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "p1",
                            "message": {
                                "role": "assistant",
                                "stopReason": "stop",
                                "content": [{"type": "text", "text": "Pi Reply 1"}],
                            },
                        }
                    )
                    + "\n"
                )
            pb1 = watcher.poll_batch()
            self.assertEqual(pb1.replies, ["Pi Reply 1"])
            # Second input arrives while Reply 1 is still retrying (uncommitted)
            watcher.notify_user_input("second")
            pb1.commit()
            self.assertTrue(watcher.awaiting)

            with sf.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "p2",
                            "message": {
                                "role": "assistant",
                                "stopReason": "stop",
                                "content": [{"type": "text", "text": "Pi Reply 2"}],
                            },
                        }
                    )
                    + "\n"
                )
            pb2 = watcher.poll_batch()
            self.assertEqual(pb2.replies, ["Pi Reply 2"])
            pb2.commit()
            self.assertFalse(watcher.awaiting)

    def test_agy_empty_brain_fast_first_reply_strict_exact_matching_ambiguous_and_overlapping_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            brain.mkdir()
            now = [1_700_000_500.0]

            def _mk_conv(cid: str, lines: list[dict[str, object]], mtime: float) -> Path:
                p = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
                os.utime(p, (mtime, mtime))
                return p

            # 1. H5: Empty brain dir at startup -> unrelated conv appears -> MUST NOT seed at EOF!
            state = BridgeState(root / "state1.json")
            adapter = AgyAdapter(brain_dir=brain, conv_id=None, state=state, clock_fn=lambda: now[0])
            adapter.initialize()
            self.assertIsNone(state.get("agy_conv_id"))

            _mk_conv(
                "conv_unrelated1",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nother task\n</USER_REQUEST>",
                        "created_at": "2023-11-14T22:21:40Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "other answer"},
                ],
                mtime=now[0],
            )
            self.assertEqual(adapter.poll_replies(), [])
            self.assertIsNone(state.get("agy_conv_id"))

            # User sends prompt; 0.2s later (<1.5s!) new conv writes prompt + fast first reply -> delivered immediately!
            adapter.notify_user_input("ping fast", sent_at=now[0])
            now[0] += 0.2
            _mk_conv(
                "conv_fast_0001",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\n  ping fast\r\n</USER_REQUEST>",
                        "created_at": "2023-11-14T22:21:40Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Fast first reply!"},
                ],
                mtime=now[0],
            )
            fast_replies = adapter.poll_replies()
            self.assertEqual(len(fast_replies), 2)
            self.assertIn("Switched to new conversation conv_fas", fast_replies[0])
            self.assertEqual(fast_replies[1], "Fast first reply!")
            self.assertEqual(state.get("agy_conv_id"), "conv_fast_0001")

            # 2. M6: Strict exact matching rejects substring, missing timestamp, and invalid timestamp
            self.assertFalse(
                AgyAdapter._user_input_matches_prompt(
                    {"type": "USER_INPUT", "content": "please ping fast now", "created_at": "2023-11-14T22:21:40Z"},
                    "ping fast",
                    1_700_000_500.0,
                )
            )
            self.assertFalse(
                AgyAdapter._user_input_matches_prompt(
                    {"type": "USER_INPUT", "content": "ping fast"},
                    "ping fast",
                    1_700_000_500.0,
                )
            )
            self.assertFalse(
                AgyAdapter._user_input_matches_prompt(
                    {"type": "USER_INPUT", "content": "ping fast", "created_at": "not-a-timestamp"},
                    "ping fast",
                    1_700_000_500.0,
                )
            )
            self.assertFalse(
                AgyAdapter._user_input_matches_prompt(
                    {"type": "USER_INPUT", "content": "ping fast", "created_at": "2023-11-14T22:00:00Z"},
                    "ping fast",
                    1_700_000_500.0,
                )
            )

            # 3. M6: Ambiguous prompt match across 2 conversations -> notice asking for /rebind, NO switch!
            now[0] += 10.0
            adapter.notify_user_input("status check", sent_at=now[0])
            now[0] += 2.0
            _mk_conv(
                "conv_ambig_aaa",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>status check</USER_REQUEST>",
                        "created_at": "2023-11-14T22:21:51Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "A"},
                ],
                mtime=now[0],
            )
            _mk_conv(
                "conv_ambig_bbb",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>status check</USER_REQUEST>",
                        "created_at": "2023-11-14T22:21:51Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "B"},
                ],
                mtime=now[0] + 0.1,
            )
            ambig = adapter.poll_replies()
            self.assertEqual(len(ambig), 1)
            self.assertIn("Ambiguous prompt match", ambig[0])
            self.assertIn("conv_ambig_aaa", ambig[0])
            self.assertIn("conv_ambig_bbb", ambig[0])
            self.assertIn("/rebind", ambig[0])
            self.assertEqual(state.get("agy_conv_id"), "conv_fast_0001")

            # 4. Overlapping pending prompts: Prompt 1 & Prompt 2 both sent before new conv writes both replies
            now[0] += 10.0
            adapter.notify_user_input("first overlapping", sent_at=now[0])
            adapter.notify_user_input("second overlapping", sent_at=now[0] + 0.5)
            now[0] += 3.0
            _mk_conv(
                "conv_overlap01",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>first overlapping</USER_REQUEST>",
                        "created_at": "2023-11-14T22:22:02Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Overlap Reply 1"},
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>second overlapping</USER_REQUEST>",
                        "created_at": "2023-11-14T22:22:03Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Overlap Reply 2"},
                ],
                mtime=now[0],
            )
            overlap_replies = adapter.poll_replies()
            self.assertIn("Overlap Reply 1", overlap_replies)
            self.assertIn("Overlap Reply 2", overlap_replies)
            self.assertEqual(state.get("agy_conv_id"), "conv_overlap01")

    def test_tmux_idle_adapter_wrapped_prompt_echo_and_unconditional_overflow_detection(self) -> None:
        now = [100.0]
        screen: list[list[str]] = [["$ ready"]]
        adapter = TmuxIdleAdapter(
            target="codex:0.0",
            settle_s=2.0,
            max_wait_s=60.0,
            capture_lines_fn=lambda _t: (list(screen[0]), False),
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        long_prompt = "please refactor the authentication middleware cleanly"
        adapter.notify_user_input(long_prompt)

        # 1. H6: Wrapped multi-line echo (word-wrapped + continuation marker) settles -> MUST NOT emit!
        now[0] = 101.0
        screen[0] = [
            "$ ready",
            "> please refactor the",
            "│ authentication middleware",
            "│ cleanly",
        ]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 105.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertTrue(adapter.awaiting)

        # Real answer arrives after prefixed wrapped echo -> stripped cleanly!
        now[0] = 106.0
        screen[0] = [
            "$ ready",
            "> please refactor the",
            "│ authentication middleware",
            "│ cleanly",
            "Refactored successfully.",
        ]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 109.0
        replies = adapter.poll_replies()
        self.assertEqual(replies, ["Refactored successfully."])
        now[0] = 170.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # Bare hard-wrapped echo also settles without disarming and is stripped once real output arrives!
        now[0] = 180.0
        adapter.notify_user_input(long_prompt)
        now[0] = 181.0
        screen[0] = [
            *screen[0],
            "please refactor th",
            "e authentication mid",
            "dleware cleanly",
        ]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 184.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertTrue(adapter.awaiting)

        now[0] = 185.0
        screen[0] = [*screen[0], "Bare wrapped answer."]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 188.0
        self.assertEqual(adapter.poll_replies(), ["Bare wrapped answer."])
        now[0] = 250.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # 2. Low 2 / New Low #1: Empty/prompt-only baseline overflowing history emits notice,
        #    while an ordinary screen redraw (Loading -> Done, history_truncated=False) does NOT!
        diff_overflow_empty = TmuxIdleAdapter._diff_new_lines_list(
            [],
            [f"new-line-{i}" for i in range(40)],
            history_truncated=True,
        )
        self.assertTrue(diff_overflow_empty.startswith("[showing last 40 lines, earlier output omitted]\n"))
        self.assertIn("new-line-39", diff_overflow_empty)

        diff_overflow_prompt_only = TmuxIdleAdapter._diff_new_lines_list(
            ["$"],
            [f"new-line-{i}" for i in range(40)],
            history_truncated=True,
        )
        self.assertTrue(diff_overflow_prompt_only.startswith("[showing last 40 lines, earlier output omitted]\n"))

        diff_redraw = TmuxIdleAdapter._diff_new_lines_list(
            ["Loading"],
            ["Done"],
            history_truncated=False,
        )
        self.assertEqual(diff_redraw, "Done")
        self.assertNotIn("earlier output omitted", diff_redraw)

    def test_pi_single_fd_atomic_rotation_partial_replacement_and_concurrent_header(self) -> None:
        from unittest.mock import patch

        from tmux_tg_bridge import adapters as adapters_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sdir = root / "sessions"
            sdir.mkdir()
            sfile = sdir / "s1.jsonl"
            hdr = json.dumps({"type": "session", "id": "s1", "timestamp": "2026-12-25T14:00:00Z"})
            m1 = json.dumps(
                {
                    "type": "message",
                    "id": "entry-1",
                    "timestamp": "2026-12-25T14:01:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "one"}]},
                }
            )
            m2 = json.dumps(
                {
                    "type": "message",
                    "id": "entry-2",
                    "timestamp": "2026-12-25T14:02:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "two"}]},
                }
            )
            sfile.write_text(hdr + "\n" + m1 + "\n", encoding="utf-8")

            state = BridgeState(root / "state.json")
            adapter = PiAdapter(session_path=sfile, state=state, sessions_root=sdir)
            adapter.initialize()

            # 1. Single-fd atomic rotation race (Additional High #1):
            #    Append m2, then replace sfile on disk with a smaller historical file IMMEDIATELY after
            #    _open_regular_file_rb returns fh. Because fstat + anchor check + read share the SAME fh,
            #    m2 is read from the verified fd with ZERO historical replay!
            with sfile.open("a", encoding="utf-8") as fh:
                fh.write(m2 + "\n")

            hist_msg = json.dumps(
                {
                    "type": "message",
                    "id": "hist-old",
                    "timestamp": "2026-12-25T13:00:00Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "DO_NOT_REPLAY"}]},
                }
            )
            orig_open = adapters_mod._open_regular_file_rb
            swapped = [False]
            open_count = [0]

            def racing_open(path: Path):
                open_count[0] += 1
                res = orig_open(path)
                if path.resolve() == sfile.resolve() and not swapped[0]:
                    swapped[0] = True
                    tmp_rot = sdir / "s1.jsonl.race"
                    tmp_rot.write_text(hist_msg + "\n", encoding="utf-8")
                    os.replace(tmp_rot, sfile)
                return res

            with patch.object(adapters_mod, "_open_regular_file_rb", side_effect=racing_open):
                replies = adapter.poll_replies()
            self.assertEqual(open_count[0], 1, "Pi poll must use a single file open!")
            self.assertEqual(replies, ["two"])
            self.assertNotIn("DO_NOT_REPLAY", replies)

            # Next poll sees the rotated inode on disk -> jumps to EOF with notice, NEVER replays history!
            rot_batch = adapter.poll_batch()
            self.assertEqual(len(rot_batch.replies), 1)
            self.assertIn("Session file rotated/truncated", rot_batch.replies[0])
            self.assertNotIn("DO_NOT_REPLAY", rot_batch.replies[0])
            rot_batch.commit()

            # 2. Partially written replacement (H1):
            #    Write partial line 1 (no \n) -> poll MUST defer (never commit offset=0!) -> then finish
            #    writing historical lines -> poll MUST jump to EOF with notice, ZERO historical replay!
            tmp_part = sdir / "s1.jsonl.partial"
            tmp_part.write_text('{"type":"session","id":"new"', encoding="utf-8")
            os.replace(tmp_part, sfile)
            self.assertEqual(adapter.poll_replies(), [])

            # Still mid-write (line 1 complete, line 2 incomplete without \n, saved last_id absent) -> defer!
            with sfile.open("a", encoding="utf-8") as fh:
                fh.write(',"timestamp":"2026-12-25T14:00:00Z"}\n{"type":"message","id":"h1"')
            self.assertEqual(adapter.poll_replies(), [])

            # Finish writing historical lines ending with \n -> jumps to EOF, zero replay!
            with sfile.open("a", encoding="utf-8") as fh:
                fh.write(
                    ',"timestamp":"2026-12-25T14:05:00Z","message":{"role":"assistant",'
                    '"content":[{"type":"text","text":"PARTIAL_HIST_REPLAY"}]}}\n'
                )
            after_partial = adapter.poll_replies()
            self.assertEqual(len(after_partial), 1)
            self.assertIn("Session file rotated/truncated", after_partial[0])
            self.assertNotIn("PARTIAL_HIST_REPLAY", after_partial[0])
            self.assertEqual(adapter.poll_replies(), [])

            # 3. Same partial-replacement safety in PiOneShotWatcher
            wdir = root / "wdir"
            wdir.mkdir()
            wf = wdir / "w.jsonl"
            wf.write_text(hdr + "\n" + m1 + "\n", encoding="utf-8")
            watcher = PiOneShotWatcher(session_dir=wdir, max_wait_s=60.0)
            watcher.notify_user_input()
            w_part = wdir / "w.jsonl.part"
            w_part.write_text('{"type":"session"', encoding="utf-8")
            os.replace(w_part, wf)
            self.assertEqual(watcher.poll_batch().replies, [])
            with wf.open("a", encoding="utf-8") as fh:
                fh.write(',"id":"w2","timestamp":"2026-12-25T14:00:00Z"}\n' + hist_msg + "\n")
            wb = watcher.poll_batch()
            self.assertEqual(len(wb.replies), 1)
            self.assertIn("Session file rotated/truncated", wb.replies[0])
            self.assertNotIn("DO_NOT_REPLAY", wb.replies[0])
            wb.commit()

            # 4. Concurrent header completion during initialize() & poll_batch() (M1):
            #    Truncated JSON header line (both without \n and with \n) defers seeding so the
            #    post-bridge reply written right after is NEVER lost!
            cdir = root / "cdir"
            cdir.mkdir()
            cfile = cdir / "fresh.jsonl"
            bridge_start = 1_798_210_800.0  # 2026-12-25T15:00:00Z
            cfile.write_text('{"type":"session","timestamp":"2026-12-25T15:01:00Z"', encoding="utf-8")
            st_c = BridgeState(root / "state_c.json")
            ad_c = PiAdapter(session_path=cfile, state=st_c, sessions_root=cdir, bridge_started_at=bridge_start)
            ad_c.initialize()
            self.assertIsNone(st_c.get_dict_entry("pi_offsets", str(cfile.resolve())))
            with cfile.open("a", encoding="utf-8") as fh:
                fh.write("}\n")
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "c1",
                            "timestamp": "2026-12-25T15:01:05Z",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "Post-header reply"}],
                            },
                        }
                    )
                    + "\n"
                )
            self.assertEqual(ad_c.poll_replies(), ["Post-header reply"])

            # 5. Malformed newline-terminated header on unseen file seeds EOF instead of deferring forever,
            #    and subsequent valid replies still deliver cleanly!
            mal_dir = root / "mal_dir"
            mal_dir.mkdir()
            mal_file = mal_dir / "malformed.jsonl"
            mal_file.write_text("{corrupt header\n", encoding="utf-8")
            st_mal = BridgeState(root / "state_mal.json")
            ad_mal = PiAdapter(
                session_path=mal_file, state=st_mal, sessions_root=mal_dir, bridge_started_at=bridge_start
            )
            self.assertEqual(ad_mal.poll_replies(), [])
            self.assertIsNotNone(st_mal.get_dict_entry("pi_offsets", str(mal_file.resolve())))
            with mal_file.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "mal-1",
                            "timestamp": "2026-12-25T15:02:00Z",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "After malformed header"}],
                            },
                        }
                    )
                    + "\n"
                )
            self.assertEqual(ad_mal.poll_replies(), ["After malformed header"])

    def test_pi_rebind_unreadable_candidate_preserves_working_pin(self) -> None:
        from unittest.mock import patch

        from tmux_tg_bridge import adapters as adapters_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_cwd = "/workspace/rebind-app"
            sessions_base = root / "sessions"
            proj_dir = encode_pi_session_dir(proj_cwd, sessions_root=sessions_base)
            proj_dir.mkdir(parents=True)

            s1 = proj_dir / "s1.jsonl"
            s1.write_text(
                json.dumps({"type": "session", "id": "s1", "timestamp": "2026-12-25T14:00:00Z"}) + "\n",
                encoding="utf-8",
            )
            s2 = proj_dir / "s2.jsonl"
            s2.write_text(
                json.dumps({"type": "session", "id": "s2", "timestamp": "2026-12-25T15:00:00Z"}) + "\n",
                encoding="utf-8",
            )
            os.utime(s2, (s1.stat().st_atime + 20, s1.stat().st_mtime + 20))

            state = BridgeState(root / "state.json")
            adapter = PiAdapter(
                session_path=s1,
                state=state,
                sessions_root=sessions_base,
                target="worker:0.0",
                pane_info_fn=lambda _t: ("pi", proj_cwd),
                bridge_started_at=1_798_210_800.0,
            )
            adapter.initialize()

            # Make s2 unreadable (also mock PermissionError if running as root so test is always deterministic)
            s2.chmod(0o000)
            orig_open = adapters_mod._open_regular_file_rb

            def deny_s2(path: Path):
                if path.resolve() == s2.resolve():
                    raise PermissionError(13, "Permission denied", str(path))
                return orig_open(path)

            try:
                with patch.object(adapters_mod, "_open_regular_file_rb", side_effect=deny_s2):
                    with self.assertRaises(OSError):
                        adapter.rebind(None)
                    with self.assertRaises(OSError):
                        adapter.rebind(str(s2))
            finally:
                s2.chmod(0o600)

            # Working pin to s1 MUST remain completely intact!
            self.assertEqual(state.get("pi_session_file"), str(s1.resolve()))
            with s1.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "after-failed-rebind",
                            "message": {"role": "assistant", "content": [{"type": "text", "text": "Still pinned!"}]},
                        }
                    )
                    + "\n"
                )
            self.assertEqual(adapter.poll_replies(), ["Still pinned!"])

    def test_pi_oneshot_multiple_completions_do_not_consume_mid_delivery_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sf = sdir / "s.jsonl"
            sf.write_text(json.dumps({"type": "session", "id": "s", "timestamp": "2026-12-25T14:00:00Z"}) + "\n")
            mono = [10.0]
            watcher = PiOneShotWatcher(session_dir=sdir, max_wait_s=60.0, clock_fn=lambda: mono[0])
            watcher.notify_user_input("prompt 1")

            # Two completed assistant records arrive for prompt 1 in a single poll batch
            with sf.open("a", encoding="utf-8") as fh:
                for idx, txt in enumerate(("Part A", "Part B"), start=1):
                    fh.write(
                        json.dumps(
                            {
                                "type": "message",
                                "id": f"m{idx}",
                                "message": {
                                    "role": "assistant",
                                    "stopReason": "stop",
                                    "content": [{"type": "text", "text": txt}],
                                },
                            }
                        )
                        + "\n"
                    )

            batch1 = watcher.poll_batch()
            self.assertEqual(batch1.replies, ["Part A", "Part B"])

            # Brand-new input arrives WHILE batch1 is still in flight (uncommitted)!
            watcher.notify_user_input("prompt 2")
            batch1.commit()
            self.assertTrue(
                watcher.awaiting,
                "Multiple completions from batch 1 must NOT consume prompt 2 registered mid-delivery!",
            )

            # Prompt 2's reply arrives and is delivered cleanly
            with sf.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m3",
                            "message": {
                                "role": "assistant",
                                "stopReason": "stop",
                                "content": [{"type": "text", "text": "Reply to prompt 2"}],
                            },
                        }
                    )
                    + "\n"
                )
            batch2 = watcher.poll_batch()
            self.assertEqual(batch2.replies, ["Reply to prompt 2"])
            batch2.commit()
            self.assertFalse(watcher.awaiting)

            # Mid-poll notify_user_input during pane_exists_fn must NOT be consumed by an in-flight batch!
            mid_dir = Path(td) / "mid_poll"
            mid_dir.mkdir()
            mid_sf = mid_dir / "m.jsonl"
            mid_sf.write_text(json.dumps({"type": "session", "id": "m", "timestamp": "2026-12-25T14:00:00Z"}) + "\n")
            fired = [False]
            watcher_mid: PiOneShotWatcher | None = None

            def pane_exists_trigger(_target: str) -> bool:
                if not fired[0] and watcher_mid is not None:
                    fired[0] = True
                    watcher_mid.notify_user_input("prompt during pane check")
                return True

            watcher_mid = PiOneShotWatcher(
                session_dir=mid_dir,
                max_wait_s=60.0,
                target="pi:0.0",
                pane_exists_fn=pane_exists_trigger,
                clock_fn=lambda: mono[0],
            )
            watcher_mid.notify_user_input("initial prompt")
            with mid_sf.open("a", encoding="utf-8") as fh:
                for idx, txt in enumerate(("First A", "First B"), start=1):
                    fh.write(
                        json.dumps(
                            {
                                "type": "message",
                                "id": f"mid-{idx}",
                                "message": {
                                    "role": "assistant",
                                    "stopReason": "stop",
                                    "content": [{"type": "text", "text": txt}],
                                },
                            }
                        )
                        + "\n"
                    )
            mb1 = watcher_mid.poll_batch()
            self.assertEqual(mb1.replies, ["First A", "First B"])
            mb1.commit()
            self.assertTrue(
                watcher_mid.awaiting,
                "Input arriving during pane_exists_fn must remain pending after batch commit!",
            )

    def test_agy_repeated_prompt_exact_whitespace_delayed_commit_and_colliding_ambig_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            brain.mkdir()
            now = [1_700_001_000.0]

            def _mk_conv(cid: str, lines: list[dict[str, object]], mtime: float) -> Path:
                p = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
                os.utime(p, (mtime, mtime))
                return p

            # 1. New Med #2: Internal whitespace must remain distinct (`print("a  b")` != `print("a b")`)
            ts_iso = "2023-11-14T22:30:00Z"
            self.assertFalse(
                AgyAdapter._user_input_matches_prompt(
                    {"type": "USER_INPUT", "content": 'print("a b")', "created_at": ts_iso},
                    'print("a  b")',
                    now[0],
                )
            )
            self.assertFalse(
                AgyAdapter._user_input_matches_prompt(
                    {"type": "USER_INPUT", "content": "a b", "created_at": ts_iso},
                    "a\tb",
                    now[0],
                )
            )
            self.assertTrue(
                AgyAdapter._user_input_matches_prompt(
                    {
                        "type": "USER_INPUT",
                        "content": '<USER_REQUEST>\r\n  print("a  b")  \r\n</USER_REQUEST>',
                        "created_at": ts_iso,
                    },
                    'print("a  b")',
                    now[0],
                )
            )

            # 2. New High #2: Repeated prompt selects LATEST matching USER_INPUT (zero replay of earlier turn!)
            _mk_conv(
                "conv_repeat_01",
                [
                    {"type": "USER_INPUT", "content": "<USER_REQUEST>status</USER_REQUEST>", "created_at": ts_iso},
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "OLD_TURN_DO_NOT_REPLAY"},
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>status</USER_REQUEST>",
                        "created_at": "2023-11-14T22:30:05Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "LATEST_TURN_ANSWER"},
                ],
                mtime=now[0] + 5.0,
            )
            st1 = BridgeState(root / "st1.json")
            ad1 = AgyAdapter(brain_dir=brain, conv_id=None, state=st1, clock_fn=lambda: now[0])
            ad1.initialize()
            # Start from an older conv so switching scans conv_repeat_01
            ad1.rebind("conv_start_00")
            now[0] += 5.0
            ad1.notify_user_input("status", sent_at=now[0])
            now[0] += 2.0
            rep_replies = ad1.poll_replies()
            self.assertIn("LATEST_TURN_ANSWER", rep_replies)
            self.assertNotIn("OLD_TURN_DO_NOT_REPLAY", rep_replies)

            # 2b. Multiple identical pending prompts match distinct USER_INPUT turns so Answer 1 is NOT skipped!
            dup_now = [1_700_001_000.0]
            _mk_conv(
                "conv_dup_pend",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>ping</USER_REQUEST>",
                        "created_at": "2023-11-14T22:29:55Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "OLD_PING_DO_NOT_REPLAY"},
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>ping</USER_REQUEST>",
                        "created_at": "2023-11-14T22:30:01Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "PING_ANS_1"},
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>ping</USER_REQUEST>",
                        "created_at": "2023-11-14T22:30:02Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "PING_ANS_2"},
                ],
                mtime=dup_now[0] + 2.0,
            )
            st_dup = BridgeState(root / "st_dup.json")
            ad_dup = AgyAdapter(brain_dir=brain, conv_id=None, state=st_dup, clock_fn=lambda: dup_now[0])
            ad_dup.rebind("conv_start_00")
            ad_dup.notify_user_input("ping", sent_at=dup_now[0])
            ad_dup.notify_user_input("ping", sent_at=dup_now[0] + 0.5)
            dup_now[0] += 3.0
            dup_replies = ad_dup.poll_replies()
            self.assertIn("PING_ANS_1", dup_replies)
            self.assertIn("PING_ANS_2", dup_replies)
            self.assertNotIn("OLD_PING_DO_NOT_REPLAY", dup_replies)

            # 3. Additional High #2: Prompt registered during delayed commit is preserved (not cleared!)
            c1_path = _mk_conv(
                "conv_delay_001",
                [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "init"}],
                mtime=now[0],
            )
            st2 = BridgeState(root / "st2.json")
            ad2 = AgyAdapter(brain_dir=brain, conv_id=None, state=st2, clock_fn=lambda: now[0])
            ad2.rebind("conv_delay_001")
            with c1_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Conv1 reply"}) + "\n")
            delayed_batch = ad2.poll_batch()
            self.assertEqual(delayed_batch.replies, ["Conv1 reply"])

            # New prompt for conv_delay_002 arrives BEFORE delayed_batch.commit()!
            now[0] += 1.0
            ad2.notify_user_input("move to conv two", sent_at=now[0])
            delayed_batch.commit()

            now[0] += 2.0
            _mk_conv(
                "conv_delay_002",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>move to conv two</USER_REQUEST>",
                        "created_at": "2023-11-14T22:30:10Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Conv2 reply"},
                ],
                mtime=now[0],
            )
            c2_replies = ad2.poll_replies()
            self.assertIn("Conv2 reply", c2_replies)
            self.assertEqual(st2.get("agy_conv_id"), "conv_delay_002")

            # 4. Additional Med #1: Ambiguous IDs with colliding 8-char prefixes display full unique IDs
            #    and explicit /rebind <id> resolves cleanly!
            now[0] += 10.0
            ad2.notify_user_input("colliding check", sent_at=now[0])
            now[0] += 2.0
            _mk_conv(
                "samepref_1111",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "colliding check",
                        "created_at": "2023-11-14T22:30:22Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "One"},
                ],
                mtime=now[0],
            )
            _mk_conv(
                "samepref_2222",
                [
                    {
                        "type": "USER_INPUT",
                        "content": "colliding check",
                        "created_at": "2023-11-14T22:30:22Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Two"},
                ],
                mtime=now[0] + 0.1,
            )
            ambig_replies = ad2.poll_replies()
            self.assertEqual(len(ambig_replies), 1)
            self.assertIn("samepref_1111", ambig_replies[0])
            self.assertIn("samepref_2222", ambig_replies[0])
            rebound_msg = ad2.rebind("samepref_1111")
            self.assertIn("samepref_1111", rebound_msg)
            self.assertEqual(st2.get("agy_conv_id"), "samepref_1111")

    def test_tmux_wrapped_echo_over_20_lines_and_legitimate_split_answer_preserved(self) -> None:
        # 1. H6: Long >20-line wrapped echo (26 lines with continuation markers) stripped cleanly!
        parts = [f"seg{i:02d}word" for i in range(26)]
        long_prompt = " ".join(parts)
        echo_lines = [f"> {parts[0]}"] + [f"│ {p}" for p in parts[1:]]
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(echo_lines, [long_prompt]),
            [],
        )
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(echo_lines + ["Final answer"], [long_prompt]),
            ["Final answer"],
        )

        # 2. New High #3 & PTY double-echo ordering:
        #    - Prompt `abcd` + prefixed echo + genuine two-line answer `ab` / `cd` preserves `ab\ncd`!
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(["> abcd", "ab", "cd"], ["abcd"]),
            ["ab", "cd"],
        )
        #    - PTY bare echo followed by TUI prefixed echo (`abcd` then `> abcd`) strips BOTH echoes
        #      while preserving subsequent answer `ab\ncd`!
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(["abcd", "> abcd", "ab", "cd"], ["abcd"]),
            ["ab", "cd"],
        )
        #    - Wrapped PTY bare echo followed by wrapped TUI prefixed echo strips BOTH echoes!
        wrapped_prompt = "please refactor the authentication middleware cleanly"
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(
                [
                    "please refactor th",
                    "e authentication mid",
                    "dleware cleanly",
                    "> please refactor the",
                    "│ authentication middleware",
                    "│ cleanly",
                    "Refactored cleanly.",
                ],
                [wrapped_prompt],
            ),
            ["Refactored cleanly."],
        )
        #    - Also preserved when answer appears after a non-echo leading line!
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(["Result:", "ab", "cd"], ["abcd"]),
            ["Result:", "ab", "cd"],
        )

    def test_agy_fresh_start_stays_unbound_with_other_project_newest_and_binds_on_matching_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            now = [1_700_002_000.0]

            def _mk_conv(cid: str, lines: list[dict[str, object]], mtime: float) -> Path:
                p = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
                os.utime(p, (mtime, mtime))
                return p

            other_cid = "conv_other_proj1"
            other_path = _mk_conv(
                other_cid,
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>other project work</USER_REQUEST>",
                        "created_at": "2023-11-14T22:46:35Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "other project reply 1"},
                ],
                mtime=now[0] - 5.0,
            )

            # Fresh state (no persisted agy_conv_id, no pinned --conv-id) MUST stay unbound!
            state = BridgeState(root / "fresh_state.json")
            adapter = AgyAdapter(brain_dir=brain, conv_id=None, state=state, clock_fn=lambda: now[0])
            adapter.initialize()
            self.assertIsNone(state.get("agy_conv_id"))
            self.assertIn("waiting for first message", adapter.status_summary())

            # Other project continues emitting replies -> bridge MUST send NOTHING and remain unbound!
            with other_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "other project secret 2"})
                    + "\n"
                )
            os.utime(other_path, (now[0], now[0]))
            self.assertEqual(adapter.poll_batch().replies, [])
            self.assertIsNone(state.get("agy_conv_id"))

            # User sends a prompt -> once a new conversation logs that matching prompt, bridge binds & delivers!
            adapter.notify_user_input("check deployment", sent_at=now[0])
            now[0] += 0.2
            our_cid = "conv_our_target1"
            _mk_conv(
                our_cid,
                [
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\ncheck deployment\n</USER_REQUEST>",
                        "created_at": "2023-11-14T22:46:40Z",
                    },
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Deployment is green!"},
                ],
                mtime=now[0],
            )
            replies = adapter.poll_replies()
            self.assertEqual(len(replies), 2)
            self.assertIn("Switched to new conversation conv_our", replies[0])
            self.assertEqual(replies[1], "Deployment is green!")
            self.assertEqual(state.get("agy_conv_id"), our_cid)
            self.assertNotIn("waiting for first message", adapter.status_summary())

            # Explicit /rebind with no arg still picks the newest conversation in brain_dir
            newest_cid = "conv_newest_999"
            _mk_conv(
                newest_cid,
                [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "latest"}],
                mtime=now[0] + 10.0,
            )
            rebound = adapter.rebind(None)
            self.assertIn(newest_cid, rebound)
            self.assertEqual(state.get("agy_conv_id"), newest_cid)

    def test_tmux_idle_adapter_followup_window_delivers_multistage_output_and_disarms_silently(self) -> None:
        now = [100.0]
        screen: list[list[str]] = [["$ ready"]]
        adapter = TmuxIdleAdapter(
            target="codex:0.0",
            settle_s=3.0,
            max_wait_s=200.0,
            followup_window_s=90.0,
            capture_lines_fn=lambda _t: (list(screen[0]), False),
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        adapter.notify_user_input("run build")

        # Stage 1 arrives and settles at t=104 -> delivered, enters follow-up window
        now[0] = 101.0
        screen[0] = ["$ ready", "> run build", "Stage 1: running tests..."]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 104.0
        self.assertEqual(adapter.poll_replies(), ["Stage 1: running tests..."])
        self.assertTrue(adapter.awaiting)

        # Quiet 10-second pause (> settle_s=3.0!), then Stage 2 appears at t=115 and settles at t=118
        now[0] = 110.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertTrue(adapter.awaiting)

        now[0] = 115.0
        screen[0] = ["$ ready", "> run build", "Stage 1: running tests...", "Stage 2: all 100 tests passed!"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 118.0
        self.assertEqual(adapter.poll_replies(), ["Stage 2: all 100 tests passed!"])
        self.assertTrue(adapter.awaiting)

        # Follow-up deadline refreshed to min(118 + 90, 300) = 208 -> active at t=195, silent disarm at t=209!
        now[0] = 195.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertTrue(adapter.awaiting)

        now[0] = 209.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # Verify follow-up window is capped by remaining max_wait_s and new input during follow-up transitions cleanly
        now[0] = 300.0
        adapter.notify_user_input("stage-cap")
        now[0] = 480.0
        screen[0] = [*screen[0], "> stage-cap", "Late stage 1"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 484.0
        self.assertEqual(adapter.poll_replies(), ["Late stage 1"])
        # max_wait_s cap is 300 + 200 = 500 (< 484 + 90 = 574) -> disarms silently at t=501!
        now[0] = 501.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # New user input arriving during follow-up restores full awaiting + timeout behavior
        now[0] = 600.0
        adapter.notify_user_input("q1")
        now[0] = 601.0
        screen[0] = [*screen[0], "> q1", "ans1"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 605.0
        self.assertEqual(adapter.poll_replies(), ["ans1"])
        self.assertTrue(adapter.awaiting)
        now[0] = 610.0
        adapter.notify_user_input("hang-next")
        now[0] = 815.0
        self.assertEqual(adapter.poll_replies(), ["No reply from codex:0.0 after 3 min — use /peek codex:0.0"])
        self.assertFalse(adapter.awaiting)

    def test_tmux_idle_adapter_status_line_above_prompt_echo_waits_for_real_answer(self) -> None:
        # 1. Direct _filter_echoed_prompts cases
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(["tokens: 12", "> do it"], ["do it"]),
            [],
        )
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(["tokens: 12", "> do it", "real answer"], ["do it"]),
            ["tokens: 12", "real answer"],
        )
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(
                ["model: gpt-5 | 12%", "tokens: 42", "> do it"],
                ["do it"],
            ),
            [],
        )
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(
                ["model: gpt-5 | 12%", "tokens: 42", "> do it", "Done cleanly."],
                ["do it"],
            ),
            ["model: gpt-5 | 12%", "tokens: 42", "Done cleanly."],
        )
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(["tokens: 12", "do it"], ["do it"]),
            [],
        )
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(["tokens: 12", "do it", "real answer"], ["do it"]),
            ["tokens: 12", "real answer"],
        )
        # Wrapped prefixed echo below status line
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(
                ["tokens: 12", "> please refactor the", "│ authentication middleware", "│ cleanly"],
                ["please refactor the authentication middleware cleanly"],
            ),
            [],
        )
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(
                ["tokens: 12", "> please refactor the", "│ authentication middleware", "│ cleanly", "All done."],
                ["please refactor the authentication middleware cleanly"],
            ),
            ["tokens: 12", "All done."],
        )

        # 2. Full polling lifecycle: status line + prompt echo settles -> MUST NOT emit; real answer arrives -> emitted!
        now = [100.0]
        screen: list[list[str]] = [["tokens: 10", "ready"]]
        adapter = TmuxIdleAdapter(
            target="tui:0.0",
            settle_s=2.0,
            max_wait_s=60.0,
            capture_lines_fn=lambda _t: (list(screen[0]), False),
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        adapter.notify_user_input("do it")

        now[0] = 101.0
        screen[0] = ["tokens: 12", "ready", "> do it"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 105.0  # past settle_s=2.0 while only status line + prompt echo exist
        self.assertEqual(adapter.poll_replies(), [])
        self.assertTrue(adapter.awaiting)

        now[0] = 106.0
        screen[0] = ["tokens: 12", "ready", "> do it", "real answer"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 109.0
        replies = adapter.poll_replies()
        self.assertEqual(len(replies), 1)
        self.assertIn("real answer", replies[0])
        self.assertNotIn("> do it", replies[0])

    def test_tmux_late_output_before_followup_echo_is_preserved_losslessly(self) -> None:
        # Late output ("All done and deployed") arrives before user sends second message ("two")
        # and before the first turn settled -> BOTH "All done and deployed" AND "ANSWER TWO" MUST arrive!
        self.assertEqual(
            TmuxIdleAdapter._filter_echoed_prompts(
                ["All done and deployed", "> two", "ANSWER TWO"],
                ["two"],
            ),
            ["All done and deployed", "ANSWER TWO"],
        )

        now = [100.0]
        screen: list[list[str]] = [["$ ready"]]
        adapter = TmuxIdleAdapter(
            target="codex:0.0",
            settle_s=2.0,
            max_wait_s=60.0,
            followup_window_s=30.0,
            capture_lines_fn=lambda _t: (list(screen[0]), False),
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        adapter.notify_user_input("one")
        now[0] = 101.0
        screen[0] = ["$ ready", "> one", "First part"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 104.0
        self.assertEqual(adapter.poll_replies(), ["First part"])

        # During follow-up, late output arrives right before user sends message "two"
        now[0] = 105.0
        screen[0] = ["$ ready", "> one", "First part", "All done and deployed"]
        adapter.notify_user_input("two")
        now[0] = 106.0
        screen[0] = ["$ ready", "> one", "First part", "All done and deployed", "> two", "ANSWER TWO"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 109.0
        replies = adapter.poll_replies()
        self.assertEqual(len(replies), 1)
        self.assertIn("All done and deployed", replies[0])
        self.assertIn("ANSWER TWO", replies[0])
        self.assertNotIn("> two", replies[0])

    def test_tmux_followup_suppresses_status_only_ticks_and_delivers_new_line_with_counter(self) -> None:
        # 1. Status-only counter and spinner ticks during follow-up -> ZERO extra messages & deadline not reset!
        now = [100.0]
        screen: list[list[str]] = [["$ ready", "⠋ ctx 10%"]]
        adapter = TmuxIdleAdapter(
            target="tui:0.0",
            settle_s=2.0,
            max_wait_s=200.0,
            followup_window_s=30.0,
            capture_lines_fn=lambda _t: (list(screen[0]), False),
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        adapter.notify_user_input("start")

        now[0] = 101.0
        screen[0] = ["$ ready", "> start", "Stage 1 done", "⠋ ctx 10%"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 104.0
        self.assertEqual(adapter.poll_replies(), ["Stage 1 done"])
        self.assertTrue(adapter.awaiting)

        # Counter/spinner ticks: ctx 10% -> ctx 18% -> ctx 26% with spinner glyphs ⠋/⠙/⠹ -> ZERO messages!
        for tick_t, status_line in (
            (108.0, "⠙ ctx 18%"),
            (112.0, "⠙ ctx 18%"),
            (116.0, "⠹ ctx 26%"),
            (120.0, "⠹ ctx 26%"),
            (128.0, "⠸ ctx 32%"),
        ):
            now[0] = tick_t
            screen[0] = ["$ ready", "> start", "Stage 1 done", status_line]
            self.assertEqual(adapter.poll_replies(), [], f"status tick {status_line!r} must not emit")

        # Follow-up deadline was 104 + 30 = 134 (NOT reset by status ticks!) -> silent disarm at t=135!
        now[0] = 135.0
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # 2. New line PLUS status-line counter change during follow-up -> "FINAL: done" arrives cleanly!
        now[0] = 200.0
        screen[0] = ["$ ready", "ctx 10%"]
        adapter.initialize()
        adapter.notify_user_input("deploy")
        now[0] = 201.0
        screen[0] = ["$ ready", "> deploy", "Building...", "ctx 10%"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 204.0
        self.assertEqual(adapter.poll_replies(), ["Building..."])
        self.assertTrue(adapter.awaiting)

        # Status line ticks from ctx 10% -> ctx 18% AND a new line "FINAL: done" appears!
        now[0] = 208.0
        screen[0] = ["$ ready", "> deploy", "Building...", "FINAL: done", "ctx 18%"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 211.0
        followup_replies = adapter.poll_replies()
        self.assertEqual(len(followup_replies), 1)
        self.assertIn("FINAL: done", followup_replies[0])

    def test_tmux_followup_clock_ticks_faster_than_settle_and_deadline_flush(self) -> None:
        # 1. Ticking clock every 0.5s (< settle_s=1.5s) after "FINAL: tests pass" appears -> settles on schedule!
        now = [100.0]
        screen: list[list[str]] = [["$ ready", "12:00:00"]]
        adapter = TmuxIdleAdapter(
            target="tui:0.0",
            settle_s=1.5,
            max_wait_s=200.0,
            followup_window_s=30.0,
            capture_lines_fn=lambda _t: (list(screen[0]), False),
            clock_fn=lambda: now[0],
        )
        adapter.initialize()
        adapter.notify_user_input("run tests")

        now[0] = 101.0
        screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "12:00:00"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 103.0
        self.assertEqual(adapter.poll_replies(), ["Stage 1 running..."])
        self.assertTrue(adapter.awaiting)

        # Clock ticks alone at 103.5 (status-only) -> silent
        now[0] = 103.5
        screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "12:00:01"]
        self.assertEqual(adapter.poll_replies(), [])

        # New substantive line appears at t=104.0 while clock keeps ticking every 0.5s (< 1.5s settle!)
        now[0] = 104.0
        screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "FINAL: tests pass", "12:00:02"]
        self.assertEqual(adapter.poll_replies(), [])

        now[0] = 104.5
        screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "FINAL: tests pass", "12:00:03"]
        self.assertEqual(adapter.poll_replies(), [])

        now[0] = 105.0
        screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "FINAL: tests pass", "12:00:04"]
        self.assertEqual(adapter.poll_replies(), [])

        # At t=105.5 (1.5s after "FINAL: tests pass" appeared), settles even though clock ticked again!
        now[0] = 105.5
        screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "FINAL: tests pass", "12:00:05"]
        settled = adapter.poll_replies()
        self.assertEqual(len(settled), 1)
        self.assertIn("FINAL: tests pass", settled[0])

        # 2. Pure ticking clock with NO new lines during follow-up -> ZERO extra messages, silent disarm!
        for i in range(1, 60):
            now[0] = 105.5 + i * 0.5
            screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "FINAL: tests pass", f"12:01:{i:02d}"]
            self.assertEqual(adapter.poll_replies(), [])
        # Follow-up deadline was 105.5 + 30.0 = 135.5 -> at t=136.0 disarms silently!
        now[0] = 136.0
        screen[0] = ["$ ready", "> run tests", "Stage 1 running...", "FINAL: tests pass", "12:02:00"]
        self.assertEqual(adapter.poll_replies(), [])
        self.assertFalse(adapter.awaiting)

        # 3. Continuous substantive output faster than settle_s right up to _followup_deadline -> flushed on close!
        now[0] = 200.0
        screen[0] = ["$ ready"]
        adapter.initialize()
        adapter.notify_user_input("stream")
        now[0] = 201.0
        screen[0] = ["$ ready", "> stream", "Batch 1"]
        self.assertEqual(adapter.poll_replies(), [])
        now[0] = 203.0
        self.assertEqual(adapter.poll_replies(), ["Batch 1"])
        # _followup_deadline is 203.0 + 30.0 = 233.0
        stream_lines = ["$ ready", "> stream", "Batch 1"]
        for step in range(1, 31):
            now[0] = 203.0 + step * 1.0  # every 1.0s < settle_s=1.5s!
            stream_lines = [*stream_lines, f"stream-chunk-{step}"]
            screen[0] = list(stream_lines)
            if now[0] < 233.0:
                self.assertEqual(adapter.poll_replies(), [])
            else:
                flushed = adapter.poll_replies()
                self.assertEqual(len(flushed), 1)
                self.assertIn("stream-chunk-1", flushed[0])
                self.assertIn("stream-chunk-30", flushed[0])
                self.assertFalse(adapter.awaiting)


if __name__ == "__main__":
    unittest.main()
