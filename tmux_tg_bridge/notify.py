"""Stateless one-shot `tmux-tg-bridge notify` CLI subcommand for local scripts, cron jobs, and hooks."""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any, NoReturn

from .config import BOT_TOKEN_RE, load_notify_config
from .telegram import BOT_TOKEN_FALLBACK_RE, SendOutcome, TelegramClient
from .tmux_io import ANSI_RE, DISALLOWED_CONTROL_RE, validate_target

MAX_MESSAGE_BYTES = 32 * 1024
MAX_SOURCE_LEN = 64
DEFAULT_TIMEOUT_S = 15.0
MIN_TIMEOUT_S = 1.0
MAX_TIMEOUT_S = 120.0
DEFAULT_RETRIES = 2

EXIT_OK = 0
EXIT_DELIVERY_ERROR = 1
EXIT_USAGE_ERROR = 2

_SOURCE_WHITESPACE_RE = re.compile(r"[\r\n\t]+")
_BARE_BOT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])\d+(?::|%3[Aa])[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")


def _env_bot_token_for_redaction() -> str | None:
    """Return `TG_BOT_TOKEN` from process env only if it looks like a real token (never over-redact trivial values)."""
    raw = os.environ.get("TG_BOT_TOKEN")
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if BOT_TOKEN_RE.match(stripped) else None


def _redact_token(text: str, token: str | None = None) -> str:
    out = text
    if token:
        encoded = urllib.parse.quote(token, safe="")
        out = out.replace(token, "<REDACTED_TOKEN>").replace(encoded, "<REDACTED_TOKEN>")
    out = BOT_TOKEN_FALLBACK_RE.sub("bot<REDACTED_TOKEN>", out)
    return _BARE_BOT_TOKEN_RE.sub("<REDACTED_TOKEN>", out)


class _RedactingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that redacts Telegram bot tokens from stderr usage/argument errors."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        redacted = _redact_token(message, _env_bot_token_for_redaction())
        self.exit(EXIT_USAGE_ERROR, f"{self.prog}: error: {redacted}\n")


def sanitize_message(raw: str) -> str:
    """Validate max byte size, normalize newlines, strip ANSI/control chars (keeping \\t and \\n), reject empty."""
    if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError(f"Message exceeds maximum size of {MAX_MESSAGE_BYTES} bytes")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = DISALLOWED_CONTROL_RE.sub("", ANSI_RE.sub("", normalized)).strip()
    if not cleaned:
        raise ValueError("Message must not be empty")
    return cleaned


def sanitize_source(raw: str) -> str:
    """Sanitize optional `--source` label into a single-line, bounded printable string."""
    no_ansi = ANSI_RE.sub("", raw)
    no_nl = _SOURCE_WHITESPACE_RE.sub(" ", no_ansi)
    no_ctrl = DISALLOWED_CONTROL_RE.sub("", no_nl)
    collapsed = " ".join(no_ctrl.split())
    if not collapsed:
        raise ValueError("--source must not be empty")
    return collapsed[:MAX_SOURCE_LEN].rstrip()


def parse_chat_id(raw: str) -> int:
    """Parse a positive canonical ASCII integer Telegram chat ID (no leading zeros or sign)."""
    tok = raw.strip()
    if not (tok.isascii() and tok.isdigit()) or tok.startswith("0"):
        raise ValueError(f"Invalid numeric --chat-id: {raw!r}")
    chat_id = int(tok)
    if chat_id <= 0:
        raise ValueError(f"--chat-id must be > 0 (got {chat_id})")
    return chat_id


def validate_timeout(raw: float) -> float:
    """Validate HTTP timeout seconds within sensible finite bounds."""
    if not math.isfinite(raw) or not (MIN_TIMEOUT_S <= raw <= MAX_TIMEOUT_S):
        raise ValueError(f"--timeout must be between {MIN_TIMEOUT_S:g} and {MAX_TIMEOUT_S:g} seconds (got {raw!r})")
    return float(raw)


def format_notify_message(
    body: str,
    *,
    source: str | None = None,
    tmux_target: str | None = None,
) -> str:
    """Format a clean plain-text Telegram alert with optional `[source]` header and `tmux:` footer hint."""
    if source:
        text = f"[{source}]\n{body}" if "\n" in body else f"[{source}] {body}"
    else:
        text = body
    if tmux_target:
        text = f"{text}\n\ntmux: {tmux_target} (use /peek or /to)"
    return text


def _read_bounded_stdin(stream: Any, *, max_bytes: int = MAX_MESSAGE_BYTES) -> str:
    """Read stdin up to `max_bytes + 1` bytes so runaway pipes fail closed without OOM."""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        raw_bytes = buf.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            raise ValueError(f"stdin message exceeds maximum size of {max_bytes} bytes")
        return raw_bytes.decode("utf-8", errors="replace")

    raw_text = stream.read(max_bytes + 1)
    if len(raw_text) > max_bytes or len(raw_text.encode("utf-8")) > max_bytes:
        raise ValueError(f"stdin message exceeds maximum size of {max_bytes} bytes")
    return raw_text


def parse_notify_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = _RedactingArgumentParser(
        prog="tmux-tg-bridge notify",
        description="Send a stateless one-way alert message to authorized Telegram chat(s).",
    )
    p.add_argument(
        "message",
        nargs="?",
        default=None,
        help="Message text to send (pass '-' or omit with piped stdin, or use --stdin)",
    )
    p.add_argument(
        "--source",
        default=None,
        help="Short source label shown in the alert header (e.g., billing-cron, claude-hook)",
    )
    p.add_argument(
        "--tmux",
        default=None,
        help="Optional tmux target (validated only; appends a /peek or /to footer hint without calling tmux)",
    )
    p.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Path to 0600 credentials env file (defaults to TG_BRIDGE_ENV or ~/.credentials/.telegram-bridge.env)",
    )
    p.add_argument(
        "--chat-id",
        action="append",
        default=None,
        help="Explicit target chat ID (must be in TG_ALLOWED_USER_ID; defaults to all allowed users)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"HTTP timeout in seconds ({MIN_TIMEOUT_S:g}..{MAX_TIMEOUT_S:g}, default: {DEFAULT_TIMEOUT_S:g})",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config, target, recipients, and formatting; print payload preview without sending",
    )
    p.add_argument(
        "--stdin",
        action="store_true",
        help=f"Read message body from stdin (max {MAX_MESSAGE_BYTES // 1024} KiB)",
    )
    return p.parse_args(argv)


def _resolve_raw_message(args: argparse.Namespace) -> str:
    use_stdin = bool(args.stdin)
    if use_stdin:
        if args.message is not None and args.message != "-":
            raise ValueError("Cannot specify both a positional message and --stdin")
        return _read_bounded_stdin(sys.stdin)

    if args.message == "-":
        return _read_bounded_stdin(sys.stdin)

    if args.message is not None:
        return args.message

    isatty_fn = getattr(sys.stdin, "isatty", None)
    if callable(isatty_fn) and not isatty_fn():
        return _read_bounded_stdin(sys.stdin)

    raise ValueError("Message is required (pass a message argument, '-', or pipe via --stdin)")


def _deliver_to_recipient(
    tg: Any,
    chat_id: int,
    text: str,
    *,
    timeout: float,
    retries: int = DEFAULT_RETRIES,
) -> SendOutcome:
    if hasattr(tg, "send_text_outcome"):
        return tg.send_text_outcome(
            chat_id,
            text,
            retries=retries,
            parse_markdown=False,
            timeout=timeout,
        )
    ok = tg.send_text(
        chat_id,
        text,
        retries=retries,
        parse_markdown=False,
        timeout=timeout,
    )
    return SendOutcome(status="ok" if ok else "retryable", error="" if ok else "send_text returned False")


def main(argv: list[str] | None = None) -> int:
    token_for_redaction: str | None = None
    try:
        args = parse_notify_args(argv)
        timeout = validate_timeout(args.timeout)
        tmux_target = validate_target(args.tmux) if args.tmux is not None else None
        source = sanitize_source(args.source) if args.source is not None else None
        if args.chat_id is not None:
            if len(args.chat_id) > 1:
                raise ValueError("--chat-id may only be specified once")
            explicit_chat_id = parse_chat_id(args.chat_id[0])
        else:
            explicit_chat_id = None

        raw_message = _resolve_raw_message(args)
        body = sanitize_message(raw_message)

        cfg = load_notify_config(env_file=args.env_file, strict_perms=True)
        token_for_redaction = cfg.bot_token

        if explicit_chat_id is not None:
            if explicit_chat_id not in cfg.allowed_user_ids:
                raise ValueError(f"--chat-id {explicit_chat_id} is not in TG_ALLOWED_USER_ID")
            recipients = [explicit_chat_id]
        else:
            recipients = sorted(cfg.allowed_user_ids)

        formatted = format_notify_message(body, source=source, tmux_target=tmux_target)
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError) as exc:
        redact_tok = token_for_redaction or _env_bot_token_for_redaction()
        print(f"[tmux-tg-bridge notify] error: {_redact_token(str(exc), redact_tok)}", file=sys.stderr)
        return EXIT_USAGE_ERROR

    if args.dry_run:
        recips = ", ".join(str(cid) for cid in recipients)
        preview = f"[dry-run] recipients: {recips}\n[dry-run] timeout: {timeout:g}s\n---\n{formatted}"
        print(_redact_token(preview, cfg.bot_token))
        return EXIT_OK

    try:
        tg = TelegramClient(cfg.bot_token)
        failures: list[tuple[int, str]] = []
        for chat_id in recipients:
            try:
                outcome = _deliver_to_recipient(tg, chat_id, formatted, timeout=timeout)
                if outcome.status != "ok":
                    err_msg = outcome.error or f"delivery failed ({outcome.status})"
                    failures.append((chat_id, _redact_token(err_msg, token_for_redaction)))
            except Exception as exc:
                failures.append((chat_id, _redact_token(str(exc), token_for_redaction)))

        if not failures:
            return EXIT_OK

        for chat_id, err_msg in failures:
            print(f"[tmux-tg-bridge notify] failed to deliver to chat {chat_id}: {err_msg}", file=sys.stderr)
        if len(recipients) > 1:
            delivered = len(recipients) - len(failures)
            print(
                f"[tmux-tg-bridge notify] delivered to {delivered}/{len(recipients)} recipient(s)",
                file=sys.stderr,
            )
        return EXIT_DELIVERY_ERROR
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        redacted = _redact_token(str(exc), token_for_redaction)
        print(f"[tmux-tg-bridge notify] delivery error: {redacted}", file=sys.stderr)
        return EXIT_DELIVERY_ERROR
