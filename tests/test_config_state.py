"""Unit & regression tests for config parsing, 0600/O_NOFOLLOW enforcement, atomic state, and flock locking."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from tmux_tg_bridge.config import load_config, parse_allowed_user_ids, parse_env_file
from tmux_tg_bridge.state import BridgeState, InstanceLock

SAMPLE_TOKEN = "123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP"


class TestConfigAndState(unittest.TestCase):
    def test_parse_env_file_enforces_0600_symlinks_and_inline_comments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "creds.env"
            p.write_text(
                f'export TG_BOT_TOKEN="{SAMPLE_TOKEN}"\n'
                "TG_ALLOWED_USER_ID=42,99 # allowed users\n"
                "TG_BRIDGE_ADAPTER=pi  # inline comment\n",
                encoding="utf-8",
            )
            os.chmod(p, 0o644)
            with self.assertRaises(ValueError):
                parse_env_file(p, strict_perms=True)

            os.chmod(p, 0o600)
            parsed = parse_env_file(p, strict_perms=True)
            self.assertEqual(parsed["TG_BOT_TOKEN"], SAMPLE_TOKEN)
            self.assertEqual(parsed["TG_ALLOWED_USER_ID"], "42,99")
            self.assertEqual(parsed["TG_BRIDGE_ADAPTER"], "pi")

            # Live symlink rejected
            link = Path(td) / "link.env"
            link.symlink_to(p)
            with self.assertRaisesRegex(ValueError, "symlinked"):
                parse_env_file(link, strict_perms=True)

            # Dangling symlink also rejected as symlink (not "not found")
            dangling = Path(td) / "dangling.env"
            dangling.symlink_to(Path(td) / "missing.env")
            with self.assertRaisesRegex(ValueError, "symlinked"):
                parse_env_file(dangling, strict_perms=True)

    def test_parse_allowed_user_ids_ascii_only(self) -> None:
        self.assertEqual(parse_allowed_user_ids("101, 202"), frozenset({101, 202}))
        for bad in ("", "@username", "0", "-5", "²", "١٢٣"):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                parse_allowed_user_ids(bad)

    def test_load_config_validates_token_and_redacts_repr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "creds.env"
            p.write_text(f"TG_BOT_TOKEN={SAMPLE_TOKEN}\nTG_ALLOWED_USER_ID=777\n", encoding="utf-8")
            os.chmod(p, 0o600)
            cfg = load_config(env_file=p, target="worker", adapter="pi")
            self.assertEqual(cfg.target, "worker")
            self.assertEqual(cfg.adapter, "pi")
            self.assertFalse(cfg.allow_shell)
            self.assertEqual(cfg.max_message_age_s, 120)
            self.assertNotIn(SAMPLE_TOKEN, repr(cfg))

            # Missing target is rejected (no hardcoded default)
            with self.assertRaisesRegex(ValueError, "Target tmux pane is required"):
                load_config(env_file=p, adapter="pi")

            # allow_shell and max_message_age_s via CLI and env file
            cfg_cli = load_config(
                env_file=p,
                target="coordinator:0.0",
                allow_shell=True,
                max_message_age_s=0,
            )
            self.assertTrue(cfg_cli.allow_shell)
            self.assertEqual(cfg_cli.max_message_age_s, 0)

            p.write_text(
                f"TG_BOT_TOKEN={SAMPLE_TOKEN}\n"
                "TG_ALLOWED_USER_ID=777\n"
                "TG_BRIDGE_TARGET=coordinator:1.2\n"
                "TG_BRIDGE_ALLOW_SHELL=1\n"
                "TG_BRIDGE_MAX_MESSAGE_AGE_S=300\n",
                encoding="utf-8",
            )
            os.chmod(p, 0o600)
            cfg_env = load_config(env_file=p)
            self.assertEqual(cfg_env.target, "coordinator:1.2")
            self.assertTrue(cfg_env.allow_shell)
            self.assertEqual(cfg_env.max_message_age_s, 300)

            with self.assertRaises(ValueError):
                load_config(env_file=p, max_message_age_s=86401)
            with self.assertRaises(ValueError):
                load_config(env_file=p, max_message_age_s=-1)

            # Reject bad tokens (URL path/query chars or too short)
            for bad_tok in ("123:short", "123:abc/def?x=1#2345678901234567890"):
                p.write_text(
                    f"TG_BOT_TOKEN={bad_tok}\nTG_ALLOWED_USER_ID=777\nTG_BRIDGE_TARGET=worker:0.0\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    load_config(env_file=p)

    def test_bridge_state_atomic_0600_and_corrupt_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "sub" / "state.json"
            st = BridgeState(sp)
            st.update(update_offset=12, agy_conv_id="conv-12345678")
            self.assertEqual(sp.stat().st_mode & 0o777, 0o600)
            self.assertTrue(st.update_if({"agy_conv_id": "conv-12345678"}, agy_last_line=5))
            self.assertFalse(st.update_if({"agy_conv_id": "other"}, agy_last_line=99))
            self.assertEqual(st.get("agy_last_line"), 5)

            # Corrupt state file gets backed up rather than silently wiped
            sp.write_text("{corrupt json", encoding="utf-8")
            st2 = BridgeState(sp)
            self.assertEqual(st2.data, {})
            backups = list(sp.parent.glob("state.json.corrupt.*"))
            self.assertEqual(len(backups), 1)

    def test_bridge_state_bounded_dict_entries_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            st = BridgeState(sp)
            # Timestamp-ordered pruning keeps the newest `max_entries` entries
            for idx in range(5):
                ok = st.set_dict_entry(
                    "pi_offsets",
                    f"/workspace/app/s{idx}.jsonl",
                    {"byte_offset": idx * 10, "updated_at": 1000.0 + idx},
                    max_entries=3,
                )
                self.assertTrue(ok)
            stored = st.get("pi_offsets")
            assert isinstance(stored, dict)
            self.assertEqual(
                set(stored.keys()),
                {"/workspace/app/s2.jsonl", "/workspace/app/s3.jsonl", "/workspace/app/s4.jsonl"},
            )
            # Shallow copy returned by get_dict_entry prevents accidental mutation
            entry = st.get_dict_entry("pi_offsets", "/workspace/app/s4.jsonl")
            assert isinstance(entry, dict)
            entry["byte_offset"] = 9999
            self.assertEqual(st.get_dict_entry("pi_offsets", "/workspace/app/s4.jsonl")["byte_offset"], 40)

            # Explicit prune_dict_entries shrinks further and persists to disk
            removed = st.prune_dict_entries("pi_offsets", max_entries=2)
            self.assertEqual(removed, 1)
            reloaded = BridgeState(sp)
            reloaded_offsets = reloaded.get("pi_offsets")
            assert isinstance(reloaded_offsets, dict)
            self.assertEqual(
                set(reloaded_offsets.keys()),
                {"/workspace/app/s3.jsonl", "/workspace/app/s4.jsonl"},
            )

            # Insertion-order pruning when entries lack `updated_at`
            st.update(agy_offsets={f"conv-{i}": {"line": i} for i in range(6)})
            self.assertEqual(st.prune_dict_entries("agy_offsets", max_entries=2), 4)
            agy_offsets = st.get("agy_offsets")
            assert isinstance(agy_offsets, dict)
            self.assertEqual(list(agy_offsets.keys()), ["conv-4", "conv-5"])

    def test_instance_lock_flock_exclusivity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "bridge.lock"
            lock1 = InstanceLock(lp)
            lock1.acquire()
            self.assertEqual(lp.stat().st_mode & 0o777, 0o600)
            lock2 = InstanceLock(lp)
            with self.assertRaises(RuntimeError):
                lock2.acquire()
            lock1.release()
            # Re-acquiring succeeds immediately after release
            lock2.acquire()
            lock2.release()


if __name__ == "__main__":
    unittest.main()
