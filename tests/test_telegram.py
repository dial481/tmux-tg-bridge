"""Unit & regression tests for Telegram chunking (UTF-16), 429 Retry-After, redaction, and auth."""

from __future__ import annotations

import io
import json
import threading
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

from tmux_tg_bridge.bridge import is_authorized_message
from tmux_tg_bridge.telegram import (
    SendOutcome,
    TelegramAPIError,
    TelegramClient,
    TransferCancelledError,
    chunk_text,
    is_authorized_private_user,
    is_forwarded_message,
    markdown_to_telegram_html,
    sanitize_for_telegram,
    utf16_len,
)
from tmux_tg_bridge.telegram import (
    is_authorized_message as tg_is_authorized_message,
)


class TestTelegramAndAuth(unittest.TestCase):
    def test_sanitize_file_links_with_parens(self) -> None:
        raw = "Check [notes (v2).md](file:///workspace/app/notes(v2).md#L10-L20) and [web](https://example.com)."
        self.assertEqual(sanitize_for_telegram(raw), "Check notes (v2).md and [web](https://example.com).")
        # ReDoS regression: unclosed malformed file:// link must finish in linear time
        import time as _time

        evil = "[label](file://" + ("a" * 5000) + " tail"
        t0 = _time.monotonic()
        self.assertEqual(sanitize_for_telegram(evil), evil)
        self.assertLess(_time.monotonic() - t0, 0.2)

    def test_chunk_text_utf16_and_long_whitespace(self) -> None:
        # Non-BMP emojis take 2 UTF-16 code units each
        emojis = "🚀" * 3000  # 6000 UTF-16 units
        chunks = chunk_text(emojis, limit=3900)
        self.assertEqual(len(chunks), 2)
        for c in chunks:
            self.assertLessEqual(utf16_len(c), 3900)
        self.assertEqual("".join(chunks), emojis)

        # Contiguous spaces must never produce empty "" chunks
        spaced = "hello" + (" " * 5000) + "world"
        chunks2 = chunk_text(spaced, limit=1000)
        self.assertTrue(all(c.strip() for c in chunks2))
        self.assertEqual(" ".join(chunks2).split(), ["hello", "world"])

    def test_token_redacted_literal_and_urlencoded(self) -> None:
        secret = "999888777:AAFakeSuperSecretToken123456"
        encoded = urllib.parse.quote(secret, safe="")
        client = TelegramClient(secret)
        with patch.object(
            client._no_redirect_opener,
            "open",
            side_effect=OSError(f"boom {secret} and {encoded}"),
        ):
            with self.assertRaises(TelegramAPIError) as ctx:
                client.get_me()
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(encoded, str(ctx.exception))
        self.assertIn("<REDACTED_TOKEN>", str(ctx.exception))

    def test_send_text_honors_429_retry_after_and_fails_fast_on_400(self) -> None:
        secret = "999888777:AAFakeSuperSecretToken123456"
        client = TelegramClient(secret)

        # HTTP 429 with retry_after=2 -> sleeps 2s then succeeds
        err_429 = urllib.error.HTTPError(
            f"https://api.telegram.org/bot{secret}/sendMessage",
            429,
            "Too Many Requests",
            {},  # type: ignore[arg-type]
            io.BytesIO(json.dumps({"ok": False, "parameters": {"retry_after": 2}}).encode("utf-8")),
        )
        ok_resp = io.BytesIO(json.dumps({"ok": True, "result": {"message_id": 1}}).encode("utf-8"))

        class _CtxResp:
            def __init__(self, bio: io.BytesIO) -> None:
                self._bio = bio

            def read(self) -> bytes:
                return self._bio.read()

            def __enter__(self) -> _CtxResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        with (
            patch.object(client._no_redirect_opener, "open", side_effect=[err_429, _CtxResp(ok_resp)]),
            patch("time.sleep") as mock_sleep,
        ):
            self.assertTrue(client.send_text(42, "hello"))
            mock_sleep.assert_called_once_with(2.0)

        # HTTP 400 fails fast with 0 sleeps (no wasted retries)
        err_400 = urllib.error.HTTPError(
            f"https://api.telegram.org/bot{secret}/sendMessage",
            400,
            "Bad Request",
            {},  # type: ignore[arg-type]
            io.BytesIO(b'{"ok":false,"description":"Bad Request"}'),
        )
        with patch.object(client._no_redirect_opener, "open", side_effect=[err_400]), patch("time.sleep") as mock_sleep:
            self.assertFalse(client.send_text(42, "hello"))
            mock_sleep.assert_not_called()

    def test_authorization_strict_private_and_no_forwards(self) -> None:
        allowed = frozenset({12345})
        self.assertEqual(
            is_authorized_message({"from": {"id": 12345}, "chat": {"id": 12345, "type": "private"}}, allowed),
            12345,
        )
        # Missing chat.type rejected (strict!)
        self.assertIsNone(is_authorized_message({"from": {"id": 12345}, "chat": {"id": 12345}}, allowed))
        # Forwarded DM rejected
        self.assertIsNone(
            is_authorized_message(
                {"from": {"id": 12345}, "chat": {"id": 12345, "type": "private"}, "forward_origin": {"type": "user"}},
                allowed,
            )
        )
        # Group chat rejected
        self.assertIsNone(
            is_authorized_message({"from": {"id": 12345}, "chat": {"id": -10012345, "type": "supergroup"}}, allowed)
        )
        # Bool spoofing rejected
        self.assertIsNone(
            is_authorized_message({"from": {"id": True}, "chat": {"id": True, "type": "private"}}, frozenset({1}))
        )

    def test_markdown_to_telegram_html_rendering_and_safety(self) -> None:
        md = (
            "### Results & Summary\n"
            "- **Bold** and _italic_ and `app_run_full` with 2 < 3 & 4 > 1\n"
            "- Link [site](https://example.com/a?x=1&y=2) and [audit.ts](file:///workspace/app/audit.ts#L1-L5)\n"
            "> Quoted note\n"
            "```python\n"
            "x = a < b and _keep_me_\n"
            "```"
        )
        rendered = markdown_to_telegram_html(md)
        self.assertIn("<b>Results &amp; Summary</b>", rendered)
        self.assertIn(
            "• <b>Bold</b> and <i>italic</i> and <code>app_run_full</code> with 2 &lt; 3 &amp; 4 &gt; 1", rendered
        )
        self.assertIn('<a href="https://example.com/a?x=1&amp;y=2">site</a>', rendered)
        self.assertIn("<code>audit.ts</code>", rendered)
        self.assertIn("<blockquote>Quoted note</blockquote>", rendered)
        self.assertIn('<pre><code class="language-python">x = a &lt; b and _keep_me_</code></pre>', rendered)
        # snake_case outside backticks must not italicize
        self.assertEqual(markdown_to_telegram_html("check app_run_full now"), "check app_run_full now")

    def test_markdown_nested_bold_italic_never_produces_overlapping_tags(self) -> None:
        from html.parser import HTMLParser

        class _StrictStackParser(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.stack: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                self.stack.append(tag)

            def handle_endtag(self, tag: str) -> None:
                if not self.stack or self.stack[-1] != tag:
                    raise AssertionError(f"Unmatched end tag </{tag}> with stack={self.stack}")
                self.stack.pop()

        cases = [
            ("**82.7s *(0.86x — 14% faster!)***", "<b>82.7s <i>(0.86x — 14% faster!)</i></b>"),
            ("***bold and italic***", "<b><i>bold and italic</i></b>"),
            ("**foo *bar** baz*", "<b>foo *bar</b> baz*"),
            ("### Results (*pilot* **n=8**)", "<b>Results (<i>pilot</i> <b>n=8</b>)</b>"),
            (
                "| **`app-run-full`** | **82.7s *(0.86x — 14% faster!)*** |",
                "| <b><code>app-run-full</code></b> | <b>82.7s <i>(0.86x — 14% faster!)</i></b> |",
            ),
        ]
        for md, expected in cases:
            rendered = markdown_to_telegram_html(md)
            self.assertEqual(rendered, expected)
            parser = _StrictStackParser()
            parser.feed(rendered)
            self.assertEqual(parser.stack, [], f"Unclosed tags for {md!r}: {rendered!r}")

    def test_send_text_resplits_dense_markdown_so_html_does_not_fall_back_to_plain(self) -> None:
        client = TelegramClient("999888777:AAFakeSuperSecretToken123456")
        sent_payloads: list[dict[str, object]] = []

        def fake_call(method: str, payload: dict[str, object] | None = None, *, timeout: int = 25) -> dict[str, int]:
            assert method == "sendMessage" and payload is not None
            sent_payloads.append(payload)
            return {"message_id": len(sent_payloads)}

        client.call = fake_call  # type: ignore[method-assign]
        # Dense inline code/bold under 3300 raw chars whose HTML exceeds 3900 chars
        dense = "\n".join(f"- **`item_{i}`**: `val_{i}` (`a`, `b`, `c`)" for i in range(65))
        self.assertTrue(client.send_text(12345, dense))
        self.assertGreaterEqual(len(sent_payloads), 2)
        for p in sent_payloads:
            self.assertEqual(p.get("parse_mode"), "HTML")

    def test_send_text_falls_back_to_plain_on_entity_parse_400(self) -> None:
        secret = "999888777:AAFakeSuperSecretToken123456"
        client = TelegramClient(secret)
        err_parse = urllib.error.HTTPError(
            f"https://api.telegram.org/bot{secret}/sendMessage",
            400,
            "Bad Request",
            {},  # type: ignore[arg-type]
            io.BytesIO(b'{"ok":false,"description":"Bad Request: can\'t parse entities"}'),
        )
        ok_resp = io.BytesIO(json.dumps({"ok": True, "result": {"message_id": 2}}).encode("utf-8"))

        class _CtxResp:
            def __init__(self, bio: io.BytesIO) -> None:
                self._bio = bio

            def read(self) -> bytes:
                return self._bio.read()

            def __enter__(self) -> _CtxResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        sent_payloads: list[dict[str, object]] = []

        def _fake_open(req: object, timeout: int = 20) -> object:
            data = getattr(req, "data", b"")
            sent_payloads.append(json.loads(data.decode("utf-8")))
            if len(sent_payloads) == 1:
                raise err_parse
            return _CtxResp(ok_resp)

        with (
            patch.object(client._no_redirect_opener, "open", side_effect=_fake_open),
            patch("time.sleep") as mock_sleep,
        ):
            self.assertTrue(client.send_text(42, "**hello** [f.py](file:///tmp/f.py)"))
            mock_sleep.assert_not_called()
        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(sent_payloads[0].get("parse_mode"), "HTML")
        self.assertNotIn("parse_mode", sent_payloads[1])
        self.assertEqual(sent_payloads[1].get("text"), "**hello** f.py")

    def test_set_my_commands_posts_expected_json_payload(self) -> None:
        secret = "999888777:AAFakeSuperSecretToken123456"
        client = TelegramClient(secret)
        commands = [
            {"command": "ls", "description": "List active tmux sessions and panes"},
            {"command": "help", "description": "Show available commands and usage"},
        ]

        class _CtxResp:
            def __init__(self, payload: bytes) -> None:
                self._bio = io.BytesIO(payload)

            def read(self) -> bytes:
                return self._bio.read()

            def __enter__(self) -> _CtxResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        seen: list[tuple[str, str, str | None, dict[str, object]]] = []

        def _fake_open(req: object, timeout: int = 15) -> _CtxResp:
            url = getattr(req, "full_url", "")
            method = getattr(req, "method", "")
            ctype = req.get_header("Content-type")  # type: ignore[attr-defined]
            body = json.loads(getattr(req, "data", b"").decode("utf-8"))
            seen.append((url, method, ctype, body))
            return _CtxResp(json.dumps({"ok": True, "result": True}).encode("utf-8"))

        with patch.object(client._no_redirect_opener, "open", side_effect=_fake_open):
            client.set_my_commands(commands)

        self.assertEqual(len(seen), 1)
        url, method, ctype, body = seen[0]
        self.assertTrue(url.endswith("/setMyCommands"))
        self.assertEqual(method, "POST")
        self.assertEqual(ctype, "application/json")
        self.assertEqual(body, {"commands": commands})

    def test_set_my_commands_retries_429_fails_fast_400_and_honors_stop_event(self) -> None:
        secret = "999888777:AAFakeSuperSecretToken123456"
        client = TelegramClient(secret)
        commands = [{"command": "help", "description": "Show help"}]

        class _CtxResp:
            def __init__(self, payload: bytes) -> None:
                self._bio = io.BytesIO(payload)

            def read(self) -> bytes:
                return self._bio.read()

            def __enter__(self) -> _CtxResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        # 429 retry_after -> waits then succeeds
        err_429 = urllib.error.HTTPError(
            f"https://api.telegram.org/bot{secret}/setMyCommands",
            429,
            "Too Many Requests",
            {},  # type: ignore[arg-type]
            io.BytesIO(json.dumps({"ok": False, "parameters": {"retry_after": 1}}).encode("utf-8")),
        )
        with (
            patch.object(
                client._no_redirect_opener,
                "open",
                side_effect=[err_429, _CtxResp(json.dumps({"ok": True, "result": True}).encode("utf-8"))],
            ),
            patch("time.sleep") as mock_sleep,
        ):
            client.set_my_commands(commands)
            mock_sleep.assert_called_once_with(1.0)

        # 400 fails fast with 0 sleeps and redacts token
        err_400 = urllib.error.HTTPError(
            f"https://api.telegram.org/bot{secret}/setMyCommands",
            400,
            "Bad Request",
            {},  # type: ignore[arg-type]
            io.BytesIO(f'{{"ok":false,"description":"bad {secret}"}}'.encode()),
        )
        with patch.object(client._no_redirect_opener, "open", side_effect=[err_400]), patch("time.sleep") as mock_sleep:
            with self.assertRaises(TelegramAPIError) as ctx:
                client.set_my_commands(commands)
            mock_sleep.assert_not_called()
        self.assertNotIn(secret, str(ctx.exception))

        # Pre-set stop_event cancels without making a network request
        stop = threading.Event()
        stop.set()
        with patch.object(client._no_redirect_opener, "open") as mock_open:
            with self.assertRaises(TransferCancelledError):
                client.set_my_commands(commands, stop_event=stop)
            mock_open.assert_not_called()

    def test_call_blocks_3xx_redirects_and_get_updates_includes_edited_message(self) -> None:
        secret = "999888777:AAFakeSuperSecretToken123456"
        client = TelegramClient(secret)

        class _RedirectResp:
            status = 302

            def read(self) -> bytes:
                return b""

            def __enter__(self) -> _RedirectResp:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        with patch.object(client._no_redirect_opener, "open", return_value=_RedirectResp()):
            with self.assertRaises(TelegramAPIError) as ctx:
                client.call("getMe")
        self.assertEqual(ctx.exception.status_code, 302)
        self.assertFalse(ctx.exception.retryable)

        seen_payloads: list[dict[str, object]] = []

        def fake_call(method: str, payload: dict[str, object] | None = None, *, timeout: int = 25) -> list[object]:
            assert method == "getUpdates" and payload is not None
            seen_payloads.append(payload)
            return []

        client.call = fake_call  # type: ignore[method-assign]
        client.get_updates(offset=10, timeout_s=5)
        self.assertEqual(seen_payloads[0]["allowed_updates"], ["message", "edited_message"])

    def test_get_me_with_retry_retries_transient_fails_fast_401_and_honors_stop(self) -> None:
        client = TelegramClient("999888777:AAFakeSuperSecretToken123456")
        stop = threading.Event()
        calls = [0]

        def flaky_get_me() -> dict[str, object]:
            calls[0] += 1
            if calls[0] == 1:
                raise TelegramAPIError("DNS failed", status_code=None)
            if calls[0] == 2:
                raise TelegramAPIError("HTTP 502", status_code=502)
            return {"id": 1, "username": "bot_ok"}

        client.get_me = flaky_get_me  # type: ignore[method-assign]
        waits: list[float] = []
        with patch.object(stop, "wait", side_effect=lambda d: (waits.append(d), False)[1]):
            me = client.get_me_with_retry(stop_event=stop, initial_backoff_s=1.0, max_backoff_s=10.0)
        self.assertEqual(me["username"], "bot_ok")
        self.assertEqual(waits, [1.0, 2.0])

        # Non-retryable 401 fails immediately with zero waits
        client.get_me = lambda: (_ for _ in ()).throw(TelegramAPIError("Unauthorized", status_code=401))  # type: ignore[method-assign]
        with patch.object(stop, "wait") as mock_wait:
            with self.assertRaises(TelegramAPIError) as ctx:
                client.get_me_with_retry(stop_event=stop)
            self.assertEqual(ctx.exception.status_code, 401)
            mock_wait.assert_not_called()

        # Pre-set stop_event cancels immediately
        stop.set()
        with self.assertRaises(TransferCancelledError):
            client.get_me_with_retry(stop_event=stop)

    def test_send_chunk_outcome_classifies_ok_permanent_retryable_cancelled_and_html_fallback(self) -> None:
        client = TelegramClient("999888777:AAFakeSuperSecretToken123456")

        # 401 -> permanent with is_auth_error=True
        client.call = lambda *_a, **_k: (_ for _ in ()).throw(TelegramAPIError("Unauthorized", status_code=401))  # type: ignore[method-assign]
        out_401 = client.send_chunk_outcome(42, "hi", retries=1)
        self.assertEqual(out_401.status, "permanent")
        self.assertTrue(out_401.is_auth_error)

        # 429 -> retryable with retry_after preserved
        client.call = lambda *_a, **_k: (_ for _ in ()).throw(
            TelegramAPIError("Rate limited", status_code=429, retry_after=3.0)
        )  # type: ignore[method-assign]
        out_429 = client.send_chunk_outcome(42, "hi", retries=1)
        self.assertEqual(out_429.status, "retryable")
        self.assertEqual(out_429.status_code, 429)
        self.assertEqual(out_429.retry_after, 3.0)

        # HTML parse 400 falls back to plain even with retries=1!
        seen: list[dict[str, object]] = []

        def fake_parse_fallback(
            method: str, payload: dict[str, object] | None = None, *, timeout: int = 20
        ) -> dict[str, int]:
            assert method == "sendMessage" and payload is not None
            seen.append(payload)
            if len(seen) == 1:
                raise TelegramAPIError("Bad Request: can't parse entities", status_code=400)
            return {"message_id": 9}

        client.call = fake_parse_fallback  # type: ignore[method-assign]
        out_ok = client.send_chunk_outcome(42, "**hello**", retries=1)
        self.assertEqual(out_ok, SendOutcome(status="ok"))
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].get("parse_mode"), "HTML")
        self.assertNotIn("parse_mode", seen[1])

        # Pre-set stop_event returns cancelled
        stop = threading.Event()
        stop.set()
        self.assertEqual(client.send_chunk_outcome(42, "hi", stop_event=stop).status, "cancelled")

    def test_telegram_auth_helpers_separate_private_user_and_forwarded(self) -> None:
        allowed = frozenset({42})
        fwd_msg = {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "forward_origin": {"type": "user"}}
        self.assertTrue(is_authorized_private_user(fwd_msg, allowed))
        self.assertTrue(is_forwarded_message(fwd_msg))
        self.assertFalse(tg_is_authorized_message(fwd_msg, allowed))

        clean_msg = {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}}
        self.assertTrue(is_authorized_private_user(clean_msg, allowed))
        self.assertFalse(is_forwarded_message(clean_msg))
        self.assertTrue(tg_is_authorized_message(clean_msg, allowed))

        other_msg = {"from": {"id": 99}, "chat": {"id": 99, "type": "private"}}
        self.assertFalse(is_authorized_private_user(other_msg, allowed))
        self.assertFalse(tg_is_authorized_message(other_msg, allowed))

    def test_send_text_plain_mode_preserves_file_links_and_indentation_verbatim(self) -> None:
        client = TelegramClient("999888777:AAFakeSuperSecretToken123456")
        sent_payloads: list[dict[str, object]] = []

        def fake_call(method: str, payload: dict[str, object] | None = None, *, timeout: int = 25) -> dict[str, int]:
            assert method == "sendMessage" and payload is not None
            sent_payloads.append(payload)
            return {"message_id": len(sent_payloads)}

        client.call = fake_call  # type: ignore[method-assign]
        raw_terminal = "    [log](file:///dir/log)\n  **bold** <tag>  "
        self.assertTrue(client.send_text(42, raw_terminal, parse_markdown=False))
        self.assertEqual(len(sent_payloads), 1)
        self.assertNotIn("parse_mode", sent_payloads[0])
        self.assertEqual(sent_payloads[0]["text"], raw_terminal)

        # Also verify send_chunk_outcome directly with parse_markdown=False
        out = client.send_chunk_outcome(42, "  [readme](file:///a/b)  ", parse_markdown=False)
        self.assertEqual(out, SendOutcome(status="ok"))
        self.assertEqual(sent_payloads[-1]["text"], "  [readme](file:///a/b)  ")

        # Multi-chunk plain output preserves exact indentation and newline separators across chunk boundaries
        line_a = "    " + ("a" * 2500)
        line_b = "      " + ("b" * 2500)
        original = f"{line_a}\n{line_b}"
        sent_payloads.clear()
        self.assertTrue(client.send_text(42, original, parse_markdown=False))
        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(sent_payloads[0]["text"], line_a + "\n")
        self.assertEqual(sent_payloads[1]["text"], line_b)
        self.assertEqual("".join(str(p["text"]) for p in sent_payloads), original)

        # M4: Long (>4096-char) plain-text chunking preserves leading spaces, blank-line separators, and exact text
        long_plain = (
            "    indented header\n\n\n"
            + ("  " + "x" * 2200 + "\n")
            + "\n\n"
            + ("      " + "y" * 2200 + "\n\n")
            + "   tail line"
        )
        self.assertGreater(len(long_plain), 4096)
        chunks = chunk_text(long_plain, limit=3900, preserve_whitespace=True)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(all(utf16_len(c) <= 3900 for c in chunks))
        self.assertEqual("".join(chunks), long_plain)
        sent_payloads.clear()
        self.assertTrue(client.send_text(42, long_plain, parse_markdown=False))
        self.assertEqual("".join(str(p["text"]) for p in sent_payloads), long_plain)


if __name__ == "__main__":
    unittest.main()
