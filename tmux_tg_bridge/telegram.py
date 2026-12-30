"""Minimal, zero-dependency Telegram Bot API client with token redaction, 429 Retry-After, and UTF-16 chunking."""

from __future__ import annotations

import html
import http.client
import json
import re
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, BinaryIO, Literal

from . import __version__

# Linear-time matcher for markdown file:// links (supports one level of balanced parens; ReDoS-safe)
FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file://(?=[^\s)])[^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)")
HTTP_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://(?=[^\s)])[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\)")
FENCED_CODE_RE = re.compile(r"(?m)^```([A-Za-z0-9_+#.-]{1,24})?[ \t]*\n(.*?)\n```[ \t]*$", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
HR_RE = re.compile(r"^[-*_]{3,}\s*$")
BULLET_RE = re.compile(r"^(\s*)[-*]\s+")
BOLD_ITALIC_RE = re.compile(r"\*\*\*([^\s\n<>](?:[^\n<>]*?[^\s\n<>])?)\*\*\*(?!\*)")
BOLD_RE = re.compile(r"\*\*([^\s\n<>](?:[^\n<>]*?[^\s\n<>])?)\*\*(?!\*)")
STRIKE_RE = re.compile(r"~~([^\n~<>](?:[^\n<>]*?[^\n~<>])?)~~")
ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^\s*\n<>](?:[^\n<>]*?[^\s*\n<>])?)\*(?!\*)")
ITALIC_UNDER_RE = re.compile(r"(?<![A-Za-z0-9_])_([^\s_\n<>](?:[^\n<>]*?[^\s_\n<>])?)_(?![A-Za-z0-9_])")
BOT_TOKEN_FALLBACK_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
# Telegram caps messages at 4096 UTF-16 code units; keep comfortable margin for HTML tags/escaping.
MAX_TELEGRAM_UTF16_UNITS = 3900
MAX_MARKDOWN_CHUNK_UTF16_UNITS = 3300
TRANSFER_CHUNK_SIZE = 64 * 1024
DEFAULT_TRANSFER_TIMEOUT_S = 120.0
SAFE_UPLOAD_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.-]")


def _set_response_socket_timeout(resp: Any, timeout_s: float) -> None:
    """Best-effort bound on an urllib/http.client response's underlying socket timeout."""
    bounded = max(0.05, timeout_s)
    for target in (
        resp,
        getattr(resp, "fp", None),
        getattr(getattr(resp, "fp", None), "raw", None),
        getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None),
    ):
        setter = getattr(target, "settimeout", None)
        if callable(setter):
            try:
                setter(bounded)
                return
            except Exception:
                pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all HTTP 3xx redirects so bot tokens and file fetches never leave api.telegram.org."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


def validate_telegram_file_path(file_path: str) -> str:
    """Validate Telegram `getFile.file_path` (no leading slash, no `..`, no query/fragment/control chars)."""
    if not isinstance(file_path, str) or not file_path:
        raise TelegramAPIError("Telegram getFile returned empty file_path")
    if file_path.startswith("/") or file_path.startswith("\\"):
        raise TelegramAPIError("Telegram getFile returned invalid leading-slash file_path")
    if "\\" in file_path or ".." in file_path or "?" in file_path or "#" in file_path:
        raise TelegramAPIError("Telegram getFile returned unsafe file_path")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in file_path):
        raise TelegramAPIError("Telegram getFile returned control characters in file_path")
    segments = file_path.split("/")
    if any(not seg or seg in (".", "..") for seg in segments):
        raise TelegramAPIError("Telegram getFile returned malformed path segments")
    return file_path


def _sanitize_upload_filename(filename: str) -> str:
    """Return a clean ASCII basename safe for multipart Content-Disposition headers."""
    base = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    cleaned = SAFE_UPLOAD_FILENAME_RE.sub("_", base).lstrip(".")
    cleaned = cleaned[:128]
    if not cleaned or not cleaned[0].isalnum():
        return "attachment.bin"
    return cleaned


class TelegramAPIError(RuntimeError):
    """Structured Telegram API error with token-redacted message and optional HTTP status / Retry-After."""

    def __init__(self, message: str, *, status_code: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        if self.status_code is None:
            return True  # network / timeout error
        return self.status_code == 429 or self.status_code >= 500


class TransferCancelledError(TelegramAPIError):
    """Raised when an attachment download or upload is cancelled by bridge shutdown."""


@dataclass(frozen=True)
class SendOutcome:
    """Structured delivery outcome for Telegram message sends."""

    status: Literal["ok", "permanent", "retryable", "cancelled"]
    status_code: int | None = None
    error: str = ""
    retry_after: float | None = None

    @property
    def is_auth_error(self) -> bool:
        return self.status_code == 401


def is_forwarded_message(msg: dict[str, Any]) -> bool:
    """Return True when a Telegram message carries any forwarded-message metadata."""
    if not isinstance(msg, dict):
        return False
    return any(
        msg.get(k) is not None
        for k in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name", "forward_date")
    )


def is_authorized_private_user(msg: dict[str, Any], allowed_user_ids: frozenset[int]) -> bool:
    """
    Return True when `msg` is a private chat message from an allowlisted numeric user ID.
    Does not reject forwarded messages (use `is_authorized_message` to also reject forwards).
    """
    if not isinstance(msg, dict):
        return False
    sender = msg.get("from")
    chat = msg.get("chat")
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return False
    sender_id = sender.get("id")
    chat_id = chat.get("id")
    chat_type = chat.get("type")
    if not isinstance(sender_id, int) or isinstance(sender_id, bool):
        return False
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        return False
    if chat_type != "private":
        return False
    return sender_id == chat_id and sender_id in allowed_user_ids


def is_authorized_message(msg: dict[str, Any], allowed_user_ids: frozenset[int]) -> bool:
    """Return True when `msg` is a non-forwarded private message from an allowlisted user."""
    return is_authorized_private_user(msg, allowed_user_ids) and not is_forwarded_message(msg)


def is_photo_rejection_error(exc: TelegramAPIError) -> bool:
    """Return True when Telegram rejects a `sendPhoto` upload for photo-format/dimension reasons (HTTP 400)."""
    if exc.status_code != 400:
        return False
    msg = str(exc).lower().replace("on sendphoto", "")
    return any(
        tok in msg
        for tok in (
            "photo",
            "image",
            "dimension",
            "aspect",
            "too big",
            "wrong file",
            "invalid file",
            "webp",
            "jpeg",
            "png",
        )
    )


def sanitize_for_telegram(text: str) -> str:
    """Convert local markdown file:// links into clean readable basenames."""
    return FILE_LINK_RE.sub(r"\1", text).strip()


def markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown into Telegram-safe HTML (stdlib-only, linear-time, XSS/entity-safe)."""
    placeholders: list[tuple[str, str]] = []

    def _stash(rendered: str) -> str:
        # Use Private Use Area sentinel unlikely to collide with normal text or markdown markers
        token = f"\ue000TGPH{len(placeholders)}\ue001"
        placeholders.append((token, rendered))
        return token

    # 1. Fenced code blocks first so inner code is never touched by inline rules
    def _fence_sub(match: re.Match[str]) -> str:
        lang = match.group(1) or ""
        code = html.escape(match.group(2), quote=False)
        if lang:
            return _stash(f'<pre><code class="language-{lang}">{code}</code></pre>')
        return _stash(f"<pre><code>{code}</code></pre>")

    work = FENCED_CODE_RE.sub(_fence_sub, text)

    # 2. Inline code spans
    def _inline_code_sub(match: re.Match[str]) -> str:
        return _stash(f"<code>{html.escape(match.group(1), quote=False)}</code>")

    work = INLINE_CODE_RE.sub(_inline_code_sub, work)

    # 3. Local file:// links -> clean monospace filename; http(s) links -> clickable <a>
    work = FILE_LINK_RE.sub(lambda m: _stash(f"<code>{html.escape(m.group(1), quote=False)}</code>"), work)
    work = HTTP_LINK_RE.sub(
        lambda m: _stash(f'<a href="{html.escape(m.group(2), quote=True)}">{html.escape(m.group(1), quote=False)}</a>'),
        work,
    )

    # 4. Escape all remaining raw text so stray <, >, & never break Telegram HTML parsing
    work = html.escape(work, quote=False)

    def _render_inline(fragment: str) -> str:
        """Apply single-line emphasis with strict tag nesting (never overlaps HTML tags)."""
        out = BOLD_ITALIC_RE.sub(lambda m: _stash(f"<b><i>{m.group(1)}</i></b>"), fragment)

        def _bold_sub(match: re.Match[str]) -> str:
            inner = match.group(1)
            inner = STRIKE_RE.sub(lambda s: _stash(f"<s>{s.group(1)}</s>"), inner)
            inner = ITALIC_STAR_RE.sub(lambda i: _stash(f"<i>{i.group(1)}</i>"), inner)
            inner = ITALIC_UNDER_RE.sub(lambda i: _stash(f"<i>{i.group(1)}</i>"), inner)
            return _stash(f"<b>{inner}</b>")

        out = BOLD_RE.sub(_bold_sub, out)

        def _strike_sub(match: re.Match[str]) -> str:
            inner = match.group(1)
            inner = ITALIC_STAR_RE.sub(lambda i: _stash(f"<i>{i.group(1)}</i>"), inner)
            inner = ITALIC_UNDER_RE.sub(lambda i: _stash(f"<i>{i.group(1)}</i>"), inner)
            return _stash(f"<s>{inner}</s>")

        out = STRIKE_RE.sub(_strike_sub, out)
        out = ITALIC_STAR_RE.sub(lambda m: _stash(f"<i>{m.group(1)}</i>"), out)
        out = ITALIC_UNDER_RE.sub(lambda m: _stash(f"<i>{m.group(1)}</i>"), out)
        return out

    # 5. Block-level transforms (headings, horizontal rules, blockquotes, bullets)
    out_lines: list[str] = []
    quote_buf: list[str] = []

    def _flush_quote() -> None:
        if quote_buf:
            out_lines.append("<blockquote>" + "\n".join(_render_inline(q) for q in quote_buf) + "</blockquote>")
            quote_buf.clear()

    for line in work.split("\n"):
        if line.startswith("&gt;"):
            q = line[4:]
            if q.startswith(" "):
                q = q[1:]
            quote_buf.append(q)
            continue
        _flush_quote()
        if HR_RE.match(line):
            out_lines.append("──────────")
            continue
        hm = HEADING_RE.match(line)
        if hm:
            heading_text = hm.group(2)
            if heading_text.startswith("**") and heading_text.endswith("**") and len(heading_text) > 4:
                heading_text = heading_text[2:-2]
            out_lines.append(_stash(f"<b>{_render_inline(heading_text)}</b>"))
            continue
        out_lines.append(_render_inline(BULLET_RE.sub(r"\1• ", line)))
    _flush_quote()
    work = "\n".join(out_lines)

    # 7. Restore stashed HTML fragments in reverse order
    for token, rendered in reversed(placeholders):
        work = work.replace(token, rendered)
    return work.strip()


def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units (the unit Telegram enforces for 4096-char limits)."""
    return len(text.encode("utf-16-le")) // 2


def _prefix_within_utf16(text: str, max_units: int) -> int:
    """Return largest Python char index `idx` such that `utf16_len(text[:idx]) <= max_units`."""
    if utf16_len(text) <= max_units:
        return len(text)
    units = 0
    for idx, ch in enumerate(text):
        w = 2 if ord(ch) > 0xFFFF else 1
        if units + w > max_units:
            return idx
        units += w
    return len(text)


def chunk_text(
    text: str,
    limit: int = MAX_TELEGRAM_UTF16_UNITS,
    *,
    preserve_whitespace: bool = False,
) -> list[str]:
    """Split long replies cleanly on paragraph, line, or word boundaries within UTF-16 unit limit."""
    if limit <= 0:
        raise ValueError("limit must be > 0")
    if preserve_whitespace:
        if not text or not text.strip():
            return []
        if utf16_len(text) <= limit:
            return [text]
        chunks: list[str] = []
        remaining = text
        while utf16_len(remaining) > limit:
            max_idx = _prefix_within_utf16(remaining, limit)
            if max_idx <= 0:
                max_idx = 1
            min_split = max(max_idx // 3, 1)
            split_at = remaining.rfind("\n", 0, max_idx)
            if split_at >= min_split:
                cut = split_at + 1
            else:
                split_at = remaining.rfind(" ", 0, max_idx)
                cut = (split_at + 1) if split_at >= min_split else max_idx
            piece = remaining[:cut]
            remaining = remaining[cut:]
            if piece:
                chunks.append(piece)
            if not remaining:
                break
        if remaining:
            chunks.append(remaining)
        return chunks

    stripped = text.strip()
    if not stripped:
        return []
    if utf16_len(stripped) <= limit:
        return [stripped]

    chunks = []
    remaining = stripped
    while utf16_len(remaining) > limit:
        max_idx = _prefix_within_utf16(remaining, limit)
        if max_idx <= 0:
            max_idx = 1
        min_split = max(max_idx // 3, 1)
        split_at = remaining.rfind("\n\n", 0, max_idx)
        if split_at < min_split:
            split_at = remaining.rfind("\n", 0, max_idx)
        if split_at < min_split:
            split_at = remaining.rfind(" ", 0, max_idx)
        if split_at < min_split:
            split_at = max_idx
        piece = remaining[:split_at].rstrip()
        if piece:
            chunks.append(piece)
        remaining = remaining[split_at:].lstrip()
        if not remaining:
            break
    if remaining:
        chunks.append(remaining)
    return chunks


def prepare_telegram_chunks(text: str, *, parse_markdown: bool = True) -> list[str]:
    """Split text into pre-sized Telegram chunks (HTML-expansion-aware when `parse_markdown=True`)."""
    if not parse_markdown:
        # Preserve raw terminal/plain text verbatim (never rewrite file:// links or strip indentation).
        return chunk_text(text, MAX_TELEGRAM_UTF16_UNITS, preserve_whitespace=True)
    raw = text.strip()
    if not raw:
        return []
    # Expand-aware chunking: split raw markdown until every rendered HTML chunk fits Telegram's limit.
    pending = chunk_text(raw, MAX_MARKDOWN_CHUNK_UTF16_UNITS)
    raw_chunks: list[str] = []
    while pending:
        candidate = pending.pop(0)
        rendered_check = markdown_to_telegram_html(candidate)
        if rendered_check and utf16_len(rendered_check) > MAX_TELEGRAM_UTF16_UNITS and utf16_len(candidate) > 400:
            smaller_limit = max(utf16_len(candidate) // 2, 400)
            parts = chunk_text(candidate, smaller_limit)
            if len(parts) > 1:
                pending = parts + pending
                continue
        raw_chunks.append(candidate)
    return raw_chunks


class TelegramClient:
    """Outbound HTTPS-only Telegram Bot API client (redacts tokens in every error path)."""

    def __init__(self, token: str) -> None:
        self._token = token
        self._encoded_token = urllib.parse.quote(token, safe="")
        self._base = f"https://api.telegram.org/bot{token}"
        self._file_base = f"https://api.telegram.org/file/bot{token}"
        self._no_redirect_opener = urllib.request.build_opener(_NoRedirectHandler())

    def _redact(self, text: str) -> str:
        out = text.replace(self._token, "<REDACTED_TOKEN>").replace(self._encoded_token, "<REDACTED_TOKEN>")
        return BOT_TOKEN_FALLBACK_RE.sub("bot<REDACTED_TOKEN>", out)

    def call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float = 25) -> Any:
        try:
            data = None if payload is None else json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                f"{self._base}/{method}",
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": f"tmux-tg-bridge/{__version__}",
                },
                method="POST" if data is not None else "GET",
            )
            with self._no_redirect_opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None)
                if isinstance(status, int) and 300 <= status < 400:
                    raise TelegramAPIError(
                        self._redact(f"Telegram HTTP {status} on {method}: Redirect blocked ({status})"),
                        status_code=status,
                    )
                body = json.loads(resp.read().decode("utf-8"))
        except TelegramAPIError:
            raise
        except urllib.error.HTTPError as exc:
            detail = ""
            retry_after: float | None = None
            try:
                detail = exc.read(512).decode("utf-8", errors="replace")
                parsed_err = json.loads(detail)
                if isinstance(parsed_err, dict):
                    params = parsed_err.get("parameters")
                    ra = params.get("retry_after") if isinstance(params, dict) else None
                    if isinstance(ra, (int, float)) and not isinstance(ra, bool):
                        retry_after = max(0.0, min(float(ra), 60.0))
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            raise TelegramAPIError(
                self._redact(f"Telegram HTTP {exc.code} on {method}: {detail[:200]}"),
                status_code=exc.code,
                retry_after=retry_after,
            ) from None
        except Exception as exc:
            raise TelegramAPIError(
                self._redact(f"Telegram {method} failed ({type(exc).__name__}): {exc}"),
                status_code=None,
            ) from None

        if not isinstance(body, dict) or not body.get("ok"):
            desc = body.get("description", "unknown error") if isinstance(body, dict) else "non-dict response"
            code = (
                body.get("error_code") if isinstance(body, dict) and isinstance(body.get("error_code"), int) else None
            )
            raise TelegramAPIError(self._redact(f"Telegram API error on {method}: {desc}"), status_code=code)
        return body["result"]

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe", timeout=15)

    def get_me_with_retry(
        self,
        *,
        stop_event: threading.Event | None = None,
        initial_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
    ) -> dict[str, Any]:
        """Call `getMe` with exponential backoff on retryable errors; fail fast on non-retryable errors (e.g. 401)."""
        if initial_backoff_s <= 0:
            raise ValueError("initial_backoff_s must be > 0")
        if max_backoff_s < initial_backoff_s:
            raise ValueError("max_backoff_s must be >= initial_backoff_s")
        backoff = initial_backoff_s
        while True:
            if stop_event is not None and stop_event.is_set():
                raise TransferCancelledError("Telegram getMe cancelled by shutdown")
            try:
                return self.get_me()
            except TelegramAPIError as exc:
                if not exc.retryable:
                    raise
                delay = exc.retry_after if exc.retry_after is not None else backoff
                print(
                    f"[tmux-tg-bridge] getMe failed (retrying in {delay:.1f}s): {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                if stop_event is not None:
                    if stop_event.wait(delay):
                        raise TransferCancelledError(
                            "Telegram getMe cancelled while waiting to retry",
                            status_code=exc.status_code,
                            retry_after=exc.retry_after,
                        ) from None
                else:
                    time.sleep(delay)
                backoff = min(backoff * 2.0, max_backoff_s)

    def set_my_commands(
        self,
        commands: list[dict[str, str]],
        *,
        retries: int = 2,
        timeout: int = 15,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Register bot slash commands via Telegram Bot API `setMyCommands`."""
        if retries <= 0:
            raise ValueError("retries must be > 0")
        if stop_event is not None and stop_event.is_set():
            raise TransferCancelledError("Telegram setMyCommands cancelled by shutdown")
        payload: dict[str, Any] = {"commands": list(commands)}
        for attempt in range(retries):
            if stop_event is not None and stop_event.is_set():
                raise TransferCancelledError("Telegram setMyCommands cancelled by shutdown")
            try:
                self.call("setMyCommands", payload, timeout=timeout)
                return
            except TelegramAPIError as exc:
                if not exc.retryable or attempt + 1 >= retries:
                    raise
                delay = exc.retry_after if exc.retry_after is not None else 1.5 * (attempt + 1)
                if stop_event is not None:
                    if stop_event.wait(delay):
                        raise TransferCancelledError(
                            "Telegram setMyCommands cancelled while waiting to retry",
                            status_code=exc.status_code,
                            retry_after=exc.retry_after,
                        ) from None
                else:
                    time.sleep(delay)

    def get_updates(self, *, offset: int, timeout_s: int = 10) -> list[dict[str, Any]]:
        result = self.call(
            "getUpdates",
            {"offset": offset, "timeout": timeout_s, "allowed_updates": ["message", "edited_message"]},
            timeout=timeout_s + 10,
        )
        return result if isinstance(result, list) else []

    def get_file(self, file_id: str, *, timeout: int = 20) -> dict[str, Any]:
        """Call Telegram `getFile` and return validated metadata (`file_path`, optional `file_size`)."""
        if not isinstance(file_id, str) or not file_id.strip():
            raise TelegramAPIError("Invalid empty file_id for getFile")
        result = self.call("getFile", {"file_id": file_id.strip()}, timeout=timeout)
        if not isinstance(result, dict):
            raise TelegramAPIError("Telegram getFile returned non-dict result")
        file_path = validate_telegram_file_path(result.get("file_path", ""))
        raw_size = result.get("file_size")
        file_size: int | None = None
        if raw_size is not None:
            if not isinstance(raw_size, int) or isinstance(raw_size, bool) or raw_size < 0:
                raise TelegramAPIError("Telegram getFile returned invalid file_size")
            file_size = raw_size
        out = dict(result)
        out["file_path"] = file_path
        if file_size is not None:
            out["file_size"] = file_size
        return out

    def download_file_streaming(
        self,
        file_path: str,
        *,
        write_chunk: Callable[[bytes], None],
        max_bytes: int,
        timeout_s: float = 60.0,
        transfer_timeout_s: float = DEFAULT_TRANSFER_TIMEOUT_S,
        stop_event: threading.Event | None = None,
    ) -> int:
        """
        Stream a Telegram Bot API file in 64 KiB chunks with redirect blocking,
        strict byte-cap and `Content-Length` integrity checks, cooperative shutdown,
        monotonic overall transfer deadline, and token redaction on every error path.
        """
        if max_bytes <= 0:
            raise ValueError("max_bytes must be > 0")
        if transfer_timeout_s <= 0:
            raise ValueError("transfer_timeout_s must be > 0")
        if stop_event is not None and stop_event.is_set():
            raise TransferCancelledError("Telegram file download cancelled by shutdown")

        validated_path = validate_telegram_file_path(file_path)
        quoted_path = urllib.parse.quote(validated_path, safe="/")
        url = f"{self._file_base}/{quoted_path}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": f"tmux-tg-bridge/{__version__}"},
            method="GET",
        )
        deadline = time.monotonic() + transfer_timeout_s
        total_bytes = 0
        expected_length: int | None = None
        try:
            open_rem = deadline - time.monotonic()
            if open_rem <= 0:
                raise TelegramAPIError(f"Telegram file download exceeded transfer deadline ({transfer_timeout_s:.0f}s)")
            with self._no_redirect_opener.open(req, timeout=min(timeout_s, open_rem)) as resp:
                status = getattr(resp, "status", None)
                if isinstance(status, int) and 300 <= status < 400:
                    raise TelegramAPIError(
                        f"Telegram file download redirect blocked (HTTP {status})", status_code=status
                    )
                headers = getattr(resp, "headers", None)
                if headers is not None:
                    raw_cl = headers.get("Content-Length")
                    if isinstance(raw_cl, str) and raw_cl.strip():
                        tok = raw_cl.strip()
                        if tok.isascii() and tok.isdigit():
                            expected_length = int(tok)
                            if expected_length > max_bytes:
                                raise TelegramAPIError(
                                    f"Telegram file download exceeds limit ({expected_length} > {max_bytes} bytes)"
                                )
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise TransferCancelledError("Telegram file download cancelled by shutdown")
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TelegramAPIError(
                            f"Telegram file download exceeded transfer deadline ({transfer_timeout_s:.0f}s)"
                        )
                    _set_response_socket_timeout(resp, min(timeout_s, rem))
                    chunk = resp.read(TRANSFER_CHUNK_SIZE)
                    if not chunk:
                        break
                    if stop_event is not None and stop_event.is_set():
                        raise TransferCancelledError("Telegram file download cancelled by shutdown")
                    if time.monotonic() > deadline:
                        raise TelegramAPIError(
                            f"Telegram file download exceeded transfer deadline ({transfer_timeout_s:.0f}s)"
                        )
                    if total_bytes + len(chunk) > max_bytes:
                        raise TelegramAPIError(f"Telegram file download exceeded limit ({max_bytes} bytes)")
                    if expected_length is not None and total_bytes + len(chunk) > expected_length:
                        raise TelegramAPIError(
                            f"Telegram file download exceeded Content-Length ({expected_length} bytes)"
                        )
                    write_chunk(chunk)
                    total_bytes += len(chunk)
                if expected_length is not None and total_bytes != expected_length:
                    raise TelegramAPIError(
                        f"Telegram file download truncated ({total_bytes} of {expected_length} bytes)"
                    )
        except TelegramAPIError:
            raise
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(512).decode("utf-8", errors="replace")
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            reason = getattr(exc, "reason", "") or ""
            suffix = f": {detail[:200]}" if detail else (f": {reason}" if reason else "")
            raise TelegramAPIError(
                self._redact(f"Telegram file download HTTP {exc.code}{suffix}"),
                status_code=exc.code,
            ) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise TelegramAPIError(
                self._redact(f"Telegram file download failed ({type(exc).__name__}): {exc}"),
                status_code=None,
            ) from None
        return total_bytes

    def _send_multipart_file_stream(
        self,
        *,
        method: str,
        field_name: str,
        chat_id: int,
        filename: str,
        fileobj: BinaryIO,
        size_bytes: int,
        caption: str | None = None,
        timeout_s: float = 60.0,
        transfer_timeout_s: float = DEFAULT_TRANSFER_TIMEOUT_S,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """
        Stream a `multipart/form-data` file upload (`sendDocument` or `sendPhoto`) with exact
        `Content-Length`, random boundary, cooperative shutdown, monotonic overall transfer
        deadline, and 64 KiB chunked reads (never buffers the full file in RAM).

        Does not retry ambiguous timeouts/network errors; honors explicit HTTP 429
        `retry_after` at most once and only when `fileobj` can be rewound cleanly to offset 0.
        """
        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes <= 0:
            raise ValueError("size_bytes must be a positive integer")
        if transfer_timeout_s <= 0:
            raise ValueError("transfer_timeout_s must be > 0")
        if stop_event is not None and stop_event.is_set():
            raise TransferCancelledError(f"Telegram {method} cancelled by shutdown")

        safe_name = _sanitize_upload_filename(filename)
        boundary = f"----tmuxTgBridge{secrets.token_hex(16)}"

        pre_parts: list[bytes] = [
            f"--{boundary}\r\n".encode("ascii"),
            b'Content-Disposition: form-data; name="chat_id"\r\n\r\n',
            f"{chat_id}\r\n".encode("ascii"),
        ]
        if caption is not None and caption.strip():
            pre_parts.extend(
                [
                    f"--{boundary}\r\n".encode("ascii"),
                    b'Content-Disposition: form-data; name="caption"\r\n\r\n',
                    caption.encode("utf-8"),
                    b"\r\n",
                ]
            )
        pre_parts.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("ascii"),
                b"Content-Type: application/octet-stream\r\n\r\n",
            ]
        )
        preamble = b"".join(pre_parts)
        epilogue = f"\r\n--{boundary}--\r\n".encode("ascii")
        content_length = len(preamble) + size_bytes + len(epilogue)
        deadline = time.monotonic() + transfer_timeout_s

        def _remaining_or_abort(conn: http.client.HTTPSConnection | None = None) -> float:
            if stop_event is not None and stop_event.is_set():
                raise TransferCancelledError(f"Telegram {method} cancelled by shutdown")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TelegramAPIError(f"Telegram {method} exceeded transfer deadline ({transfer_timeout_s:.0f}s)")
            if conn is not None:
                sock = getattr(conn, "sock", None)
                setter = getattr(sock, "settimeout", None)
                if callable(setter):
                    try:
                        setter(max(0.05, min(timeout_s, rem)))
                    except Exception:
                        pass
            return rem

        for attempt in range(2):
            conn: http.client.HTTPSConnection | None = None
            try:
                rem = _remaining_or_abort()
                conn = http.client.HTTPSConnection(
                    "api.telegram.org",
                    443,
                    timeout=min(timeout_s, rem),
                    context=ssl.create_default_context(),
                )
                conn.putrequest("POST", f"/bot{self._token}/{method}")
                conn.putheader("User-Agent", f"tmux-tg-bridge/{__version__}")
                conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                conn.putheader("Content-Length", str(content_length))
                conn.endheaders()

                _remaining_or_abort(conn)
                conn.send(preamble)
                remaining = size_bytes
                while remaining > 0:
                    _remaining_or_abort(conn)
                    chunk = fileobj.read(min(TRANSFER_CHUNK_SIZE, remaining))
                    if not chunk:
                        raise TelegramAPIError("Upload stream ended unexpectedly before declared file size")
                    _remaining_or_abort(conn)
                    conn.send(chunk)
                    remaining -= len(chunk)
                _remaining_or_abort(conn)
                conn.send(epilogue)

                _remaining_or_abort(conn)
                resp = conn.getresponse()
                rem_resp = _remaining_or_abort(conn)
                _set_response_socket_timeout(resp, min(timeout_s, rem_resp))
                raw_body = resp.read(65536).decode("utf-8", errors="replace")
                _remaining_or_abort(conn)
                status = resp.status
            except TelegramAPIError:
                raise
            except Exception as exc:
                raise TelegramAPIError(
                    self._redact(f"Telegram {method} failed ({type(exc).__name__}): {exc}"),
                    status_code=None,
                ) from None
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

            parsed: Any = None
            try:
                parsed = json.loads(raw_body)
            except Exception:
                parsed = None

            if status == 429 and attempt == 0:
                retry_after: float | None = None
                if isinstance(parsed, dict):
                    params = parsed.get("parameters")
                    ra = params.get("retry_after") if isinstance(params, dict) else None
                    if isinstance(ra, (int, float)) and not isinstance(ra, bool):
                        retry_after = max(0.0, min(float(ra), 60.0))
                can_rewind = False
                if retry_after is not None:
                    try:
                        if fileobj.seekable() and fileobj.seek(0) == 0:
                            can_rewind = True
                    except Exception:
                        can_rewind = False
                if can_rewind and retry_after is not None:
                    rem_before_sleep = deadline - time.monotonic()
                    if retry_after >= rem_before_sleep:
                        raise TelegramAPIError(
                            f"Telegram {method} rate limit ({retry_after:.0f}s) exceeds remaining transfer deadline",
                            status_code=429,
                            retry_after=retry_after,
                        )
                    if stop_event is not None:
                        if stop_event.wait(retry_after):
                            raise TransferCancelledError(
                                f"Telegram {method} cancelled while waiting for rate limit",
                                status_code=429,
                                retry_after=retry_after,
                            )
                    else:
                        time.sleep(retry_after)
                    continue
                raise TelegramAPIError(
                    self._redact(f"Telegram HTTP 429 on {method}: {raw_body[:200]}"),
                    status_code=429,
                    retry_after=retry_after,
                )

            if status < 200 or status >= 300:
                raise TelegramAPIError(
                    self._redact(f"Telegram HTTP {status} on {method}: {raw_body[:200]}"),
                    status_code=status,
                )
            if not isinstance(parsed, dict) or not parsed.get("ok"):
                desc = parsed.get("description", "unknown error") if isinstance(parsed, dict) else "non-dict response"
                code = (
                    parsed.get("error_code")
                    if isinstance(parsed, dict) and isinstance(parsed.get("error_code"), int)
                    else None
                )
                raise TelegramAPIError(self._redact(f"Telegram API error on {method}: {desc}"), status_code=code)
            result = parsed.get("result")
            return result if isinstance(result, dict) else {}

        raise TelegramAPIError(f"Telegram {method} failed after rate-limit retry", status_code=429)

    def send_document_stream(
        self,
        chat_id: int,
        filename: str,
        fileobj: BinaryIO,
        size_bytes: int,
        *,
        caption: str | None = None,
        timeout_s: float = 60.0,
        transfer_timeout_s: float = DEFAULT_TRANSFER_TIMEOUT_S,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Stream a `multipart/form-data` `sendDocument` upload."""
        return self._send_multipart_file_stream(
            method="sendDocument",
            field_name="document",
            chat_id=chat_id,
            filename=filename,
            fileobj=fileobj,
            size_bytes=size_bytes,
            caption=caption,
            timeout_s=timeout_s,
            transfer_timeout_s=transfer_timeout_s,
            stop_event=stop_event,
        )

    def send_photo_stream(
        self,
        chat_id: int,
        filename: str,
        fileobj: BinaryIO,
        size_bytes: int,
        *,
        caption: str | None = None,
        timeout_s: float = 60.0,
        transfer_timeout_s: float = DEFAULT_TRANSFER_TIMEOUT_S,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Stream a `multipart/form-data` `sendPhoto` upload for inline photo rendering."""
        return self._send_multipart_file_stream(
            method="sendPhoto",
            field_name="photo",
            chat_id=chat_id,
            filename=filename,
            fileobj=fileobj,
            size_bytes=size_bytes,
            caption=caption,
            timeout_s=timeout_s,
            transfer_timeout_s=transfer_timeout_s,
            stop_event=stop_event,
        )

    def send_chunk_outcome(
        self,
        chat_id: int,
        chunk: str,
        *,
        retries: int = 1,
        parse_markdown: bool = True,
        stop_event: threading.Event | None = None,
        timeout: float = 20,
    ) -> SendOutcome:
        """Send a single pre-chunked Telegram message and return a structured `SendOutcome`."""
        if retries < 1:
            raise ValueError("retries must be >= 1")
        if stop_event is not None and stop_event.is_set():
            return SendOutcome(status="cancelled", error="cancelled by shutdown")

        if parse_markdown:
            plain_chunk = sanitize_for_telegram(chunk)
            if not plain_chunk:
                return SendOutcome(status="ok")
            html_chunk: str | None = None
            rendered = markdown_to_telegram_html(chunk)
            if rendered and utf16_len(rendered) <= MAX_TELEGRAM_UTF16_UNITS:
                html_chunk = rendered
            # If rendered HTML fits, send with parse_mode=HTML and fall back to plain on entity parse 400.
            sub_chunks: list[tuple[str, bool]] = (
                [(html_chunk, True)]
                if html_chunk is not None
                else [(c, False) for c in chunk_text(plain_chunk, MAX_TELEGRAM_UTF16_UNITS)]
            )
        else:
            if not chunk or not chunk.strip():
                return SendOutcome(status="ok")
            plain_chunk = chunk
            sub_chunks = [(c, False) for c in chunk_text(chunk, MAX_TELEGRAM_UTF16_UNITS, preserve_whitespace=True)]
        for chunk_body, use_html in sub_chunks:
            fallback_plain = plain_chunk if use_html else None
            attempt = 0
            while attempt < retries:
                if stop_event is not None and stop_event.is_set():
                    return SendOutcome(status="cancelled", error="cancelled by shutdown")
                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "text": chunk_body,
                    "disable_web_page_preview": True,
                }
                if use_html:
                    payload["parse_mode"] = "HTML"
                try:
                    self.call("sendMessage", payload, timeout=timeout)
                    break
                except TelegramAPIError as exc:
                    if use_html and exc.status_code == 400 and "parse entities" in str(exc).lower() and fallback_plain:
                        print(
                            f"[tmux-tg-bridge] HTML parse rejected by Telegram; falling back to plain text: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                        use_html = False
                        chunk_body = fallback_plain
                        fallback_plain = None
                        continue
                    print(
                        f"[tmux-tg-bridge] sendMessage attempt {attempt + 1} failed: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if not exc.retryable:
                        return SendOutcome(
                            status="permanent",
                            status_code=exc.status_code,
                            error=str(exc),
                            retry_after=exc.retry_after,
                        )
                    attempt += 1
                    if attempt >= retries:
                        return SendOutcome(
                            status="retryable",
                            status_code=exc.status_code,
                            error=str(exc),
                            retry_after=exc.retry_after,
                        )
                    delay = exc.retry_after if exc.retry_after is not None else 1.5 * attempt
                    if stop_event is not None:
                        if stop_event.wait(delay):
                            return SendOutcome(
                                status="cancelled",
                                status_code=exc.status_code,
                                error="cancelled while waiting to retry",
                                retry_after=exc.retry_after,
                            )
                    else:
                        time.sleep(delay)
                except Exception as exc:
                    redacted = self._redact(str(exc))
                    print(
                        f"[tmux-tg-bridge] sendMessage attempt {attempt + 1} failed: {redacted}",
                        file=sys.stderr,
                        flush=True,
                    )
                    attempt += 1
                    if attempt >= retries:
                        return SendOutcome(status="retryable", status_code=None, error=redacted)
                    if stop_event is not None:
                        if stop_event.wait(1.5 * attempt):
                            return SendOutcome(status="cancelled", error="cancelled while waiting to retry")
                    else:
                        time.sleep(1.5 * attempt)
        return SendOutcome(status="ok")

    def send_text_outcome(
        self,
        chat_id: int,
        text: str,
        *,
        retries: int = 3,
        stop_event: threading.Event | None = None,
        parse_markdown: bool = True,
        timeout: float = 20,
    ) -> SendOutcome:
        """Chunk and send text to Telegram, returning the first non-ok `SendOutcome` or `ok`."""
        raw_chunks = prepare_telegram_chunks(text, parse_markdown=parse_markdown)
        if not raw_chunks:
            return SendOutcome(status="ok")

        for raw_chunk in raw_chunks:
            outcome = self.send_chunk_outcome(
                chat_id,
                raw_chunk,
                retries=retries,
                parse_markdown=parse_markdown,
                stop_event=stop_event,
                timeout=timeout,
            )
            if outcome.status != "ok":
                # Abort remaining chunks on failure so messages are never delivered fragmented/out-of-order
                return outcome
        return SendOutcome(status="ok")

    def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        retries: int = 3,
        stop_event: threading.Event | None = None,
        parse_markdown: bool = True,
        timeout: float = 20,
    ) -> bool:
        return (
            self.send_text_outcome(
                chat_id,
                text,
                retries=retries,
                stop_event=stop_event,
                parse_markdown=parse_markdown,
                timeout=timeout,
            ).status
            == "ok"
        )
