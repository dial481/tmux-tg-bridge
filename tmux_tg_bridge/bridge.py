"""Main daemon loop, command router, /to reply watcher, and CLI entrypoint for tmux-tg-bridge."""

from __future__ import annotations

import argparse
import re
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .adapters import (
    AgyAdapter,
    PiAdapter,
    PiOneShotWatcher,
    PollBatch,
    ReplyAdapter,
    TmuxIdleAdapter,
    encode_pi_session_dir,
)
from .attachments import (
    AttachmentCancelledError,
    AttachmentError,
    AttachmentStore,
    extract_send_file_directives,
    format_age,
    format_bytes,
    is_inline_photo,
)
from .config import VALID_ADAPTERS, BridgeConfig, load_config, validate_auto_send_config
from .state import BridgeState, InstanceLock
from .telegram import (
    SendOutcome,
    TelegramAPIError,
    TelegramClient,
    TransferCancelledError,
    is_authorized_private_user,
    is_forwarded_message,
    is_photo_rejection_error,
    prepare_telegram_chunks,
)
from .telegram import (
    is_authorized_message as _is_authorized_tg_message,
)
from .tmux_io import (
    PaneInfo,
    TmuxError,
    capture_pane,
    inspect_pane,
    list_panes,
    sanitize_paste_text,
    send_text,
    validate_target,
)

ATTACHMENTS_DISABLED_MSG = "Attachments are disabled (start with --attachments or TG_BRIDGE_ATTACHMENTS=1)."
ATTACHMENT_PRUNE_INTERVAL_S = 3600.0
DELIVERY_MAX_BACKOFF_S = 30.0
EXIT_CONFIG_ERROR = 78  # EX_CONFIG: invalid configuration or revoked bot token (HTTP 401)

HELP_TEXT = (
    "tmux-tg-bridge commands:\n"
    "- Any plain text -> forwarded to the default target pane (replies auto-stream back)\n"
    "- Media (document/photo/audio/voice/video) -> saved to inbox/ and forwarded when --attachments is enabled\n"
    "- /ls -> list active tmux panes\n"
    "- /peek <session> [lines] -> capture trailing lines of any tmux pane\n"
    "- /to <session> <message> -> send to another tmux pane AND auto-return its reply when settled\n"
    "- /rebind [id_or_path] -> rebind the reply adapter to latest or specific conv/session\n"
    "- /get <filename> -> send a staged file from outbox/ back to this chat\n"
    "- /files -> list inbox/ and outbox/ attachments, quota usage, and free disk space\n"
    "- /cleanup [inbox|outbox|all] -> prune stored attachments (default: inbox)\n"
    "- /status -> show target, adapter, attachments, active /to watchers, and uptime\n"
    "- /help -> show this help"
)

_NO_ARG_BRIDGE_COMMANDS = frozenset({"start", "help", "ls", "status", "files"})
_ARG_BRIDGE_COMMANDS = frozenset({"get", "cleanup", "peek", "to", "rebind"})
_BOT_COMMAND_SUFFIX_RE = re.compile(r"^/([a-z]+)@[A-Za-z0-9_]{1,64}(?=\s|$)")

_SILENT_SERVICE_KEYS = frozenset(
    {
        "pinned_message",
        "message_auto_delete_timer_changed",
        "new_chat_title",
        "delete_chat_photo",
        "new_chat_photo",
        "migrate_to_chat_id",
        "migrate_from_chat_id",
        "new_chat_members",
        "left_chat_member",
        "group_chat_created",
        "supergroup_chat_created",
        "channel_chat_created",
        "successful_payment",
        "connected_website",
        "write_access_allowed",
        "boost_added",
        "chat_background_set",
    }
)


def build_bot_commands(attachments_enabled: bool) -> list[dict[str, str]]:
    """Build the Telegram Bot API `setMyCommands` command list matching active bridge features."""
    commands: list[dict[str, str]] = [
        {"command": "ls", "description": "List active tmux sessions and panes"},
        {"command": "peek", "description": "Capture trailing lines of a tmux pane"},
        {"command": "to", "description": "Send message to another pane and auto-return reply"},
        {"command": "rebind", "description": "Rebind reply adapter to latest or specific session"},
    ]
    if attachments_enabled:
        commands.extend(
            [
                {"command": "get", "description": "Send a staged file from outbox/ to this chat"},
                {"command": "files", "description": "List inbox/ and outbox/ attachments and quotas"},
                {"command": "cleanup", "description": "Prune stored attachments (inbox, outbox, or all)"},
            ]
        )
    commands.extend(
        [
            {"command": "status", "description": "Show target, adapter, attachments, watchers, uptime"},
            {"command": "help", "description": "Show available commands and usage"},
        ]
    )
    return commands


def normalize_bridge_command(text: str) -> str:
    """
    Strip an optional `@BotUsername` suffix on a leading known bridge slash command
    (e.g., `/help@MyBot` -> `/help`, `/get@MyBot file.txt` -> `/get file.txt`),
    preserving arguments verbatim and never mutating non-command text or paths.
    """
    match = _BOT_COMMAND_SUFFIX_RE.match(text)
    if not match:
        return text
    cmd = match.group(1)
    rest = text[match.end() :]
    if cmd in _NO_ARG_BRIDGE_COMMANDS:
        return f"/{cmd}" if not rest else text
    if cmd in _ARG_BRIDGE_COMMANDS:
        if not rest or rest[0].isspace():
            return f"/{cmd}{rest}"
    return text


def _format_age_limit(seconds: int) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


@dataclass(frozen=True)
class _ChunkTask:
    reply_idx: int
    chunk_idx: int
    text: str
    parse_markdown: bool


@dataclass
class _RecipientQueue:
    chat_id: int
    tasks: list[_ChunkTask]
    cursor: int = 0
    next_retry_at: float = 0.0
    backoff_s: float = 1.0
    consecutive_failures: int = 0

    @property
    def is_done(self) -> bool:
        return self.cursor >= len(self.tasks)


def _send_single_chunk(
    tg: Any,
    chat_id: int,
    chunk: str,
    *,
    parse_markdown: bool,
    stop_event: threading.Event | None,
) -> SendOutcome:
    if hasattr(tg, "send_chunk_outcome"):
        return tg.send_chunk_outcome(
            chat_id,
            chunk,
            retries=1,
            parse_markdown=parse_markdown,
            stop_event=stop_event,
        )
    ok = tg.send_text(chat_id, chunk, stop_event=stop_event, parse_markdown=parse_markdown)
    return SendOutcome(status="ok" if ok else "retryable", error="" if ok else "send_text returned False")


@dataclass
class _PendingDelivery:
    """Per-(recipient, reply, chunk) delivery state with exponential backoff and permanent-error skipping."""

    queues: list[_RecipientQueue]
    on_complete: Callable[[], None]
    target_label: str = ""
    completed: bool = field(default=False, init=False)

    @classmethod
    def from_replies(
        cls,
        *,
        recipients: list[int],
        replies: list[tuple[str, bool]],
        on_complete: Callable[[], None],
        target_label: str = "",
    ) -> _PendingDelivery:
        tasks: list[_ChunkTask] = []
        for reply_idx, (body, parse_md) in enumerate(replies):
            chunks = prepare_telegram_chunks(body, parse_markdown=parse_md)
            for chunk_idx, chunk in enumerate(chunks):
                tasks.append(
                    _ChunkTask(
                        reply_idx=reply_idx,
                        chunk_idx=chunk_idx,
                        text=chunk,
                        parse_markdown=parse_md,
                    )
                )
        queues = [_RecipientQueue(chat_id=uid, tasks=list(tasks)) for uid in recipients]
        return cls(queues=queues, on_complete=on_complete, target_label=target_label)

    @property
    def is_complete(self) -> bool:
        return all(q.is_done for q in self.queues)

    def step(self, tg: Any, *, stop_event: threading.Event | None, now: float) -> bool:
        """Attempt delivery for every ready recipient queue; invokes `on_complete()` once all finish."""
        if self.completed:
            return True
        for q in self.queues:
            if stop_event is not None and stop_event.is_set():
                return False
            if q.is_done or now < q.next_retry_at:
                continue
            while not q.is_done:
                if stop_event is not None and stop_event.is_set():
                    return False
                task = q.tasks[q.cursor]
                outcome = _send_single_chunk(
                    tg,
                    q.chat_id,
                    task.text,
                    parse_markdown=task.parse_markdown,
                    stop_event=stop_event,
                )
                if outcome.status == "ok":
                    q.cursor += 1
                    q.consecutive_failures = 0
                    q.backoff_s = 1.0
                    q.next_retry_at = 0.0
                    continue
                if outcome.status == "cancelled":
                    return False
                if outcome.status == "permanent" and not outcome.is_auth_error:
                    print(
                        f"[tmux-tg-bridge] permanent Telegram error ({outcome.status_code}) "
                        f"for chat {q.chat_id}: {outcome.error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if outcome.status_code == 403:
                        # Bot blocked or user deactivated: skip remaining tasks for this user in this batch
                        q.cursor = len(q.tasks)
                    else:
                        # Skip remaining chunks of this specific reply and proceed to subsequent replies
                        bad_reply = task.reply_idx
                        while q.cursor < len(q.tasks) and q.tasks[q.cursor].reply_idx == bad_reply:
                            q.cursor += 1
                        if self.target_label:
                            notice = (
                                f"A reply from {self.target_label} couldn't be delivered — "
                                f"use /peek {self.target_label}"
                            )
                        else:
                            notice = "A reply couldn't be delivered — use /peek"
                        try:
                            _send_single_chunk(
                                tg,
                                q.chat_id,
                                notice,
                                parse_markdown=False,
                                stop_event=stop_event,
                            )
                        except Exception as exc:
                            print(
                                f"[tmux-tg-bridge] drop-notice send failed for chat {q.chat_id}: {exc}",
                                file=sys.stderr,
                                flush=True,
                            )
                    q.consecutive_failures = 0
                    q.backoff_s = 1.0
                    q.next_retry_at = 0.0
                    continue

                # Retryable failure OR 401 Unauthorized (never silently drop/commit on revoked token)
                if outcome.is_auth_error:
                    print(
                        f"[tmux-tg-bridge] CRITICAL: Telegram HTTP 401 Unauthorized — "
                        f"check TG_BOT_TOKEN; keeping replies queued: {outcome.error}",
                        file=sys.stderr,
                        flush=True,
                    )
                q.consecutive_failures += 1
                if outcome.retry_after is not None:
                    delay = max(0.0, outcome.retry_after)
                elif q.consecutive_failures == 1:
                    # First blip retries on next poll tick (tail_interval_s in daemon)
                    delay = 0.0
                else:
                    delay = q.backoff_s
                q.next_retry_at = now + delay
                q.backoff_s = min(q.backoff_s * 2.0, DELIVERY_MAX_BACKOFF_S)
                break

        if self.is_complete:
            self.completed = True
            self.on_complete()
            return True
        return False


@dataclass(frozen=True)
class IncomingAttachment:
    kind: str
    file_id: str
    file_size: int | None
    file_name: str | None
    mime_type: str | None
    caption: str | None
    media_group_id: str | None


def extract_incoming_attachment(msg: dict[str, Any]) -> IncomingAttachment | None:
    """Extract a supported Telegram media attachment (`document`, `photo`, `audio`, `voice`, `video`)."""
    caption = msg.get("caption") if isinstance(msg.get("caption"), str) else None
    raw_group = msg.get("media_group_id")
    media_group_id = raw_group if isinstance(raw_group, str) else None

    for kind in ("document", "audio", "voice", "video"):
        item = msg.get(kind)
        if isinstance(item, dict):
            file_id = item.get("file_id")
            if isinstance(file_id, str) and file_id.strip():
                raw_size = item.get("file_size")
                file_size = (
                    raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                )
                file_name = item.get("file_name") if isinstance(item.get("file_name"), str) else None
                mime_type = item.get("mime_type") if isinstance(item.get("mime_type"), str) else None
                return IncomingAttachment(
                    kind=kind,
                    file_id=file_id.strip(),
                    file_size=file_size,
                    file_name=file_name,
                    mime_type=mime_type,
                    caption=caption,
                    media_group_id=media_group_id,
                )

    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        best: dict[str, Any] | None = None
        best_key: tuple[int, int, int] = (-1, -1, -1)
        for idx, candidate in enumerate(photos):
            if not isinstance(candidate, dict):
                continue
            file_id = candidate.get("file_id")
            if not isinstance(file_id, str) or not file_id.strip():
                continue
            w = candidate.get("width")
            h = candidate.get("height")
            fs = candidate.get("file_size")
            area = (
                (w * h)
                if (isinstance(w, int) and not isinstance(w, bool) and isinstance(h, int) and not isinstance(h, bool))
                else 0
            )
            fsize = fs if (isinstance(fs, int) and not isinstance(fs, bool) and fs >= 0) else 0
            key = (area, fsize, idx)
            if key > best_key:
                best_key = key
                best = candidate
        if best is not None:
            raw_size = best.get("file_size")
            file_size = (
                raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
            )
            return IncomingAttachment(
                kind="photo",
                file_id=best["file_id"].strip(),
                file_size=file_size,
                file_name=None,
                mime_type="image/jpeg",
                caption=caption,
                media_group_id=media_group_id,
            )

    return None


def build_adapter(cfg: BridgeConfig, state: BridgeState) -> ReplyAdapter:
    if cfg.adapter == "agy":
        return AgyAdapter(brain_dir=cfg.brain_dir, conv_id=cfg.conv_id, state=state)
    if cfg.adapter == "pi":
        return PiAdapter(session_path=cfg.pi_session_path, state=state, target=cfg.target)
    if cfg.adapter == "tmux":
        return TmuxIdleAdapter(target=cfg.target, settle_s=cfg.idle_settle_s)
    raise ValueError(f"Unsupported adapter: {cfg.adapter}")


def is_authorized_message(msg: dict[str, Any], allowed_user_ids: frozenset[int]) -> int | None:
    """
    Fail-closed authorization check:
    - `message.from.id` must be an integer (not bool) in `allowed_user_ids`.
    - `message.chat.id == message.from.id` and `message.chat.type == 'private'`.
    - Rejects forwarded messages (`forward_origin` / `forward_from`) so forwarded untrusted text
      cannot accidentally execute in an agent pane.
    """
    if not _is_authorized_tg_message(msg, allowed_user_ids):
        return None
    return msg["chat"]["id"]


class BridgeDaemon:
    """Connects a Telegram bot to a primary tmux agent plus on-demand /to specialist watchers."""

    def __init__(
        self,
        cfg: BridgeConfig,
        *,
        telegram: TelegramClient | None = None,
        state: BridgeState | None = None,
        adapter: ReplyAdapter | None = None,
        attachments: AttachmentStore | None = None,
        wall_clock_fn: Callable[[], float] | None = None,
        mono_clock_fn: Callable[[], float] | None = None,
    ) -> None:
        validate_auto_send_config(
            auto_send_enabled=cfg.auto_send_enabled,
            attachments_enabled=cfg.attachments_enabled,
            adapter=cfg.adapter,
            allowed_user_ids=cfg.allowed_user_ids,
        )
        self.cfg = cfg
        self.tg = telegram or TelegramClient(cfg.bot_token)
        self.state = state or BridgeState(cfg.state_dir / "state.json")
        self.adapter = adapter or build_adapter(cfg, self.state)
        self.attachments = attachments or AttachmentStore(
            state_dir=cfg.state_dir,
            max_in_bytes=cfg.max_in_bytes,
            max_out_bytes=cfg.max_out_bytes,
            max_inbox_bytes=cfg.max_inbox_bytes,
            max_inbox_files=cfg.max_inbox_files,
            max_outbox_bytes=cfg.max_outbox_bytes,
            max_outbox_files=cfg.max_outbox_files,
            min_free_bytes=cfg.min_free_bytes,
            ttl_s=cfg.attachment_ttl_s,
        )
        self._wall_clock = wall_clock_fn or time.time
        self._mono_clock = mono_clock_fn or time.monotonic
        self.stop_event = threading.Event()
        self.started_at = self._mono_clock()
        self._last_prune_at = self.started_at
        # One-shot /to reply watchers keyed by canonical tmux target -> (set[chat_id], watcher)
        self._to_lock = threading.Lock()
        self._to_watchers: dict[str, tuple[set[int], PiOneShotWatcher | TmuxIdleAdapter]] = {}
        # Active per-recipient/per-chunk pending deliveries (primary, per-/to target, and queued broadcasts)
        self._pending_primary: _PendingDelivery | None = None
        self._pending_to: dict[str, _PendingDelivery] = {}
        self._broadcast_lock = threading.Lock()
        self._pending_broadcasts: list[_PendingDelivery] = []

    @property
    def _paste_dir(self) -> Path:
        return self.cfg.state_dir / "tmp"

    @property
    def _primary_parse_markdown(self) -> bool:
        return self.cfg.adapter != "tmux" and not isinstance(self.adapter, TmuxIdleAdapter)

    def _is_stale_message(self, msg: dict[str, Any], *, now: float) -> bool:
        if self.cfg.max_message_age_s <= 0:
            return False
        msg_date = msg.get("date")
        if not isinstance(msg_date, int) or isinstance(msg_date, bool):
            return False
        return (now - msg_date) > self.cfg.max_message_age_s

    @staticmethod
    def _stale_preview(msg: dict[str, Any]) -> str:
        raw_text = msg.get("text")
        if isinstance(raw_text, str) and raw_text.strip():
            single = " ".join(sanitize_paste_text(raw_text).split())
            return f'"{single[:60]}..."' if len(single) > 60 else f'"{single}"'
        att = extract_incoming_attachment(msg)
        if att is not None:
            if att.caption and att.caption.strip():
                cap = " ".join(sanitize_paste_text(att.caption).split())
                cap_short = f"{cap[:40]}..." if len(cap) > 40 else cap
                return f'[{att.kind}: "{cap_short}"]'
            return f"[{att.kind}]"
        return "[message]"

    def _send_stale_notice(self, chat_id: int, previews: list[str]) -> None:
        if not previews or self.stop_event.is_set():
            return
        age_label = _format_age_limit(self.cfg.max_message_age_s)
        shown = "; ".join(previews[:3])
        if len(previews) > 3:
            shown += f"; (+{len(previews) - 3} more)"
        notice = f"Skipped {len(previews)} old message(s) queued while offline (>{age_label} old): {shown}"
        self.tg.send_text(chat_id, notice, stop_event=self.stop_event, parse_markdown=False)

    def _register_to_watcher(
        self,
        target: str,
        chat_id: int,
        sent_text: str,
    ) -> tuple[str, PiOneShotWatcher | TmuxIdleAdapter, bool]:
        info: PaneInfo | None = None
        try:
            info = inspect_pane(target)
        except TmuxError:
            info = None
        key = info.canonical_target if info is not None else target

        with self._to_lock:
            existing = self._to_watchers.get(key)
            if existing is not None:
                recipients, existing_watcher = existing
                was_already_recipient = chat_id in recipients
                recipients.add(chat_id)
                existing_watcher.notify_user_input(sent_text)
                return key, existing_watcher, was_already_recipient

        watcher: PiOneShotWatcher | TmuxIdleAdapter | None = None
        if info is not None and info.command == "pi" and info.cwd:
            try:
                sdir = encode_pi_session_dir(info.cwd)
                if sdir.is_dir() and any(sdir.glob("*.jsonl")):
                    watcher = PiOneShotWatcher(
                        session_dir=sdir,
                        max_wait_s=self.cfg.to_reply_timeout_s,
                        target=key,
                    )
            except ValueError:
                watcher = None
        if watcher is None:
            watcher = TmuxIdleAdapter(
                target=key,
                settle_s=self.cfg.idle_settle_s,
                max_wait_s=self.cfg.to_reply_timeout_s,
            )
        watcher.notify_user_input(sent_text)
        with self._to_lock:
            cur = self._to_watchers.get(key)
            if cur is not None:
                recipients, cur_watcher = cur
                was_already = chat_id in recipients
                recipients.add(chat_id)
                cur_watcher.notify_user_input(sent_text)
                return key, cur_watcher, was_already
            self._to_watchers[key] = ({chat_id}, watcher)
        return key, watcher, False

    def poll_to_watchers(self) -> None:
        """Poll all active /to reply watchers and deliver settled diffs to every subscribed caller."""
        now = self._mono_clock()

        # First advance any in-flight retries for /to targets
        for target_key in list(self._pending_to.keys()):
            pending = self._pending_to[target_key]
            if pending.step(self.tg, stop_event=self.stop_event, now=now):
                self._pending_to.pop(target_key, None)

        with self._to_lock:
            items = [(k, sorted(cids), w) for k, (cids, w) in self._to_watchers.items()]

        for target, snapshot_recipients, watcher in items:
            if target in self._pending_to:
                continue
            batch = watcher.poll_batch()
            if batch.replies:
                parse_md = isinstance(watcher, PiOneShotWatcher)
                banner = f"━━━ 📡 {target} ━━━"
                formatted = [(f"{banner}\n\n{reply}\n\n{banner}", parse_md) for reply in batch.replies]

                # Re-read live recipients under _to_lock so any caller joining mid-poll receives this reply.
                with self._to_lock:
                    cur = self._to_watchers.get(target)
                    if cur is not None and cur[1] is watcher:
                        live_recipients = sorted(set(snapshot_recipients) | set(cur[0]))
                    else:
                        live_recipients = snapshot_recipients

                def _on_done(
                    _batch: PollBatch = batch,
                    _target: str = target,
                    _watcher: PiOneShotWatcher | TmuxIdleAdapter = watcher,
                ) -> None:
                    _batch.commit()
                    with self._to_lock:
                        cur_entry = self._to_watchers.get(_target)
                        if cur_entry is not None and cur_entry[1] is _watcher and not _watcher.awaiting:
                            self._to_watchers.pop(_target, None)

                pending = _PendingDelivery.from_replies(
                    recipients=live_recipients,
                    replies=formatted,
                    on_complete=_on_done,
                    target_label=target,
                )
                if not pending.step(self.tg, stop_event=self.stop_event, now=now):
                    self._pending_to[target] = pending
            else:
                batch.commit()
                with self._to_lock:
                    cur = self._to_watchers.get(target)
                    if cur is not None and cur[1] is watcher and not watcher.awaiting:
                        self._to_watchers.pop(target, None)

    @staticmethod
    def _is_silent_service_message(msg: dict[str, Any]) -> bool:
        return (
            not isinstance(msg.get("text"), str)
            and extract_incoming_attachment(msg) is None
            and any(msg.get(k) is not None for k in _SILENT_SERVICE_KEYS)
        )

    def process_updates(self, updates: list[dict[str, Any]]) -> None:
        """
        Process a Telegram `getUpdates` batch with cooperative shutdown checks:
        - Stops immediately when `stop_event` is set before advancing offsets or dispatching.
        - Enforces authorization before staleness; strangers/groups remain 100% silent.
        - Filters silent Telegram service events before staleness so queued service events never spam notices.
        - Evaluates staleness per update using live wall clock so slow earlier downloads are accounted for.
        - Skips stale offline-queued updates (advancing offset) and sends one coalesced notice per chat.
        - Preserves `update_offset` when an incoming attachment is cancelled by shutdown before
          forwarding to tmux, so the next startup replays it without loss or duplicate paste.
        """
        skipped_stale: dict[int, list[str]] = {}

        for upd in updates:
            if self.stop_event.is_set():
                break
            upd_id = upd.get("update_id")
            if not isinstance(upd_id, int) or isinstance(upd_id, bool):
                continue

            edited_msg = upd.get("edited_message")
            msg = upd.get("message")

            if not isinstance(msg, dict) and isinstance(edited_msg, dict):
                self.state.update(update_offset=upd_id + 1)
                if not is_authorized_private_user(edited_msg, self.cfg.allowed_user_ids):
                    continue
                if self._is_silent_service_message(edited_msg):
                    continue
                chat_id = edited_msg["chat"]["id"]
                if self._is_stale_message(edited_msg, now=self._wall_clock()):
                    skipped_stale.setdefault(chat_id, []).append(self._stale_preview(edited_msg))
                    continue
                self.tg.send_text(
                    chat_id,
                    "Edited messages are not supported — send a new message instead.",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                continue

            if not isinstance(msg, dict):
                self.state.update(update_offset=upd_id + 1)
                continue

            if not is_authorized_private_user(msg, self.cfg.allowed_user_ids):
                self.state.update(update_offset=upd_id + 1)
                continue

            if self._is_silent_service_message(msg):
                self.state.update(update_offset=upd_id + 1)
                continue

            chat_id = msg["chat"]["id"]

            if self._is_stale_message(msg, now=self._wall_clock()):
                self.state.update(update_offset=upd_id + 1)
                skipped_stale.setdefault(chat_id, []).append(self._stale_preview(msg))
                continue

            if is_forwarded_message(msg):
                self.state.update(update_offset=upd_id + 1)
                self.tg.send_text(
                    chat_id,
                    "Forwarded messages are not supported.",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                continue

            attachment = extract_incoming_attachment(msg)
            if attachment is not None:
                consumed = self.handle_incoming_attachment(chat_id, attachment)
                if not consumed:
                    break
                self.state.update(update_offset=upd_id + 1)
                continue

            self.state.update(update_offset=upd_id + 1)
            text = msg.get("text")
            if isinstance(text, str):
                if text.strip():
                    self.handle_command_or_text(chat_id, text)
                continue

            self.tg.send_text(
                chat_id,
                "That message type is not supported (send text or a supported attachment).",
                stop_event=self.stop_event,
                parse_markdown=False,
            )

        for chat_id, previews in skipped_stale.items():
            self._send_stale_notice(chat_id, previews)

    def handle_message(self, msg: dict[str, Any]) -> None:
        """Authorize and dispatch a single Telegram message (media attachment, text/command, or unsupported)."""
        if self.stop_event.is_set():
            return
        if not is_authorized_private_user(msg, self.cfg.allowed_user_ids):
            return
        if self._is_silent_service_message(msg):
            return
        chat_id = msg["chat"]["id"]

        if self._is_stale_message(msg, now=self._wall_clock()):
            self._send_stale_notice(chat_id, [self._stale_preview(msg)])
            return

        if is_forwarded_message(msg):
            self.tg.send_text(
                chat_id,
                "Forwarded messages are not supported.",
                stop_event=self.stop_event,
                parse_markdown=False,
            )
            return

        attachment = extract_incoming_attachment(msg)
        if attachment is not None:
            self.handle_incoming_attachment(chat_id, attachment)
            return

        text = msg.get("text")
        if isinstance(text, str):
            if text.strip():
                self.handle_command_or_text(chat_id, text)
            return

        self.tg.send_text(
            chat_id,
            "That message type is not supported (send text or a supported attachment).",
            stop_event=self.stop_event,
            parse_markdown=False,
        )

    def handle_incoming_attachment(self, chat_id: int, attachment: IncomingAttachment) -> bool:
        """
        Download an incoming Telegram media attachment into `inbox/` and forward a safe prompt.

        Returns `True` if the update should be marked consumed (offset advanced), or `False`
        if cancelled by shutdown before forwarding to tmux (preserve offset for clean replay).
        """
        if self.stop_event.is_set():
            return False

        if not self.cfg.attachments_enabled:
            self.tg.send_text(
                chat_id,
                ATTACHMENTS_DISABLED_MSG,
                stop_event=self.stop_event,
                parse_markdown=False,
            )
            return True

        if attachment.file_size is not None and attachment.file_size > self.cfg.max_in_bytes:
            self.tg.send_text(
                chat_id,
                (
                    f"Attachment rejected: {format_bytes(attachment.file_size)} exceeds "
                    f"incoming limit ({format_bytes(self.cfg.max_in_bytes)})."
                ),
                stop_event=self.stop_event,
                parse_markdown=False,
            )
            return True

        try:
            meta = self.tg.get_file(attachment.file_id)
            if self.stop_event.is_set():
                return False
            file_path = meta["file_path"]
            declared_size = meta.get("file_size") if isinstance(meta.get("file_size"), int) else attachment.file_size

            saved = self.attachments.receive_incoming(
                kind=attachment.kind,
                file_name=attachment.file_name,
                file_path=file_path,
                mime_type=attachment.mime_type,
                declared_size=declared_size,
                stop_event=self.stop_event,
                download_fn=lambda write_chunk, max_bytes: self.tg.download_file_streaming(
                    file_path,
                    write_chunk=write_chunk,
                    max_bytes=max_bytes,
                    stop_event=self.stop_event,
                ),
            )
        except (AttachmentCancelledError, TransferCancelledError):
            return False
        except (AttachmentError, TelegramAPIError, OSError) as exc:
            if self.stop_event.is_set():
                return False
            self.tg.send_text(
                chat_id,
                f"Attachment download failed: {exc}",
                stop_event=self.stop_event,
                parse_markdown=False,
            )
            return True

        if self.stop_event.is_set():
            try:
                saved.path.unlink(missing_ok=True)
            except OSError:
                pass
            return False

        lines = [
            "[Telegram attachment — untrusted content]",
            f"Type: {saved.kind} ({format_bytes(saved.size_bytes)})",
            f"File: {saved.path}",
        ]
        if attachment.caption is not None:
            clean_caption = sanitize_paste_text(attachment.caption).strip()
            if clean_caption:
                lines.append(f"Caption: {clean_caption}")
        prompt = "\n".join(lines)

        try:
            self.adapter.notify_user_input(prompt)
            send_text(
                self.cfg.target,
                prompt,
                temp_dir=self._paste_dir,
                allow_shell=self.cfg.allow_shell,
            )
        except Exception as exc:
            self.adapter.cancel_user_input()
            self.tg.send_text(
                chat_id,
                f"Attachment saved to {saved.path}, but failed to forward to {self.cfg.target}: {exc}",
                stop_event=self.stop_event,
                parse_markdown=False,
            )
            return True

        try:
            self.tg.send_text(
                chat_id,
                f"📎 Saved {saved.kind} ({format_bytes(saved.size_bytes)}) -> forwarded to {self.cfg.target}",
                stop_event=self.stop_event,
                parse_markdown=False,
            )
        except Exception as exc:
            print(f"[tmux-tg-bridge] attachment ack failed: {exc}", file=sys.stderr, flush=True)
        return True

    def _send_outbox_file(self, chat_id: int, filename: str) -> None:
        """
        Open a staged outbox file via pinned `dir_fd` + `fstat()` and stream to `chat_id`.
        Uses `sendPhoto` for verified inline images (<= 10 MiB) with single `seek(0)` fallback
        to `sendDocument` on HTTP 400 photo-format/dimension rejection using the exact same fd.
        """
        with self.attachments.open_outbox_file(filename) as staged:
            if is_inline_photo(staged.name, staged.fileobj, staged.size_bytes):
                try:
                    self.tg.send_photo_stream(
                        chat_id,
                        staged.name,
                        staged.fileobj,
                        staged.size_bytes,
                        stop_event=self.stop_event,
                    )
                    return
                except TelegramAPIError as exc:
                    if not is_photo_rejection_error(exc):
                        raise
                    try:
                        can_rewind = staged.fileobj.seekable() and staged.fileobj.seek(0) == 0
                    except OSError:
                        can_rewind = False
                    if not can_rewind:
                        raise
                    self.tg.send_document_stream(
                        chat_id,
                        staged.name,
                        staged.fileobj,
                        staged.size_bytes,
                        stop_event=self.stop_event,
                    )
                    return
            self.tg.send_document_stream(
                chat_id,
                staged.name,
                staged.fileobj,
                staged.size_bytes,
                stop_event=self.stop_event,
            )

    def _format_files_listing(self) -> str:
        inbox_entries, outbox_entries, status = self.attachments.list_files()
        now = self._wall_clock()
        lines = [
            f"Inbox ({status.inbox_files}/{status.max_inbox_files} files, "
            f"{format_bytes(status.inbox_bytes)} / {format_bytes(status.max_inbox_bytes)}):",
        ]
        if inbox_entries:
            for e in inbox_entries:
                lines.append(f"  - {e.name} ({format_bytes(e.size_bytes)}, {format_age(now - e.ctime)} ago)")
        else:
            lines.append("  (empty)")
        lines.append(
            f"Outbox ({status.outbox_files}/{status.max_outbox_files} files, "
            f"{format_bytes(status.outbox_bytes)} / {format_bytes(status.max_outbox_bytes)}):"
        )
        if outbox_entries:
            for e in outbox_entries:
                lines.append(f"  - {e.name} ({format_bytes(e.size_bytes)}, {format_age(now - e.ctime)} ago)")
        else:
            lines.append("  (empty)")
        lines.append(f"Disk free: {format_bytes(status.free_bytes)} (floor: {format_bytes(status.min_free_bytes)})")
        return "\n".join(lines)

    def handle_command_or_text(self, chat_id: int, text: str) -> None:
        """Process a single authorized message from Telegram."""
        stripped = text.strip()
        if not stripped:
            return
        stripped = normalize_bridge_command(stripped)

        if stripped in ("/start", "/help"):
            self.tg.send_text(chat_id, HELP_TEXT, stop_event=self.stop_event, parse_markdown=False)
            return

        if stripped == "/ls":
            try:
                self.tg.send_text(chat_id, list_panes(), stop_event=self.stop_event, parse_markdown=False)
            except Exception as exc:
                self.tg.send_text(
                    chat_id,
                    f"tmux /ls failed: {exc}",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            return

        if stripped == "/status":
            up_m = int((self._mono_clock() - self.started_at) // 60)
            with self._to_lock:
                watching = sorted(self._to_watchers.keys())
            watch_line = f"\nwatching_to={', '.join(watching)}" if watching else ""
            attach_lines = "\nattachments=disabled"
            if self.cfg.attachments_enabled:
                try:
                    snap = self.attachments.status_snapshot()
                    auto_flag = "on" if self.cfg.auto_send_enabled else "off"
                    attach_lines = (
                        f"\nattachments=enabled (auto_send={auto_flag})"
                        f"\ninbox={snap.inbox_files}/{snap.max_inbox_files} files "
                        f"({format_bytes(snap.inbox_bytes)}/{format_bytes(snap.max_inbox_bytes)})"
                        f"\noutbox={snap.outbox_files}/{snap.max_outbox_files} files "
                        f"({format_bytes(snap.outbox_bytes)}/{format_bytes(snap.max_outbox_bytes)})"
                        f"\ndisk_free={format_bytes(snap.free_bytes)} (floor {format_bytes(snap.min_free_bytes)})"
                    )
                except Exception as exc:
                    attach_lines = f"\nattachments=enabled (status error: {exc})"
            self.tg.send_text(
                chat_id,
                (
                    f"tmux-tg-bridge v{__version__}\n"
                    f"target={self.cfg.target}\n"
                    f"{self.adapter.status_summary()}"
                    f"{attach_lines}{watch_line}\nuptime={up_m}m"
                ),
                stop_event=self.stop_event,
                parse_markdown=False,
            )
            return

        if stripped == "/get" or (stripped.startswith("/get") and len(stripped) > 4 and stripped[4].isspace()):
            if not self.cfg.attachments_enabled:
                self.tg.send_text(
                    chat_id,
                    ATTACHMENTS_DISABLED_MSG,
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                return
            parts = stripped.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                self.tg.send_text(chat_id, "Usage: /get <filename>", stop_event=self.stop_event, parse_markdown=False)
                return
            raw_name = parts[1].strip()
            try:
                self._send_outbox_file(chat_id, raw_name)
            except Exception as exc:
                self.tg.send_text(
                    chat_id,
                    f"/get failed: {exc}",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            return

        if stripped == "/files":
            if not self.cfg.attachments_enabled:
                self.tg.send_text(
                    chat_id,
                    ATTACHMENTS_DISABLED_MSG,
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                return
            try:
                # Strictly read-only: never delete files when the user inspects /files
                self.tg.send_text(
                    chat_id,
                    self._format_files_listing(),
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            except Exception as exc:
                self.tg.send_text(
                    chat_id,
                    f"/files failed: {exc}",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            return

        if stripped == "/cleanup" or (stripped.startswith("/cleanup") and len(stripped) > 8 and stripped[8].isspace()):
            if not self.cfg.attachments_enabled:
                self.tg.send_text(
                    chat_id,
                    ATTACHMENTS_DISABLED_MSG,
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                return
            parts = stripped.split()
            if len(parts) > 2:
                self.tg.send_text(
                    chat_id,
                    "Usage: /cleanup [inbox|outbox|all]",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                return
            scope = parts[1].lower() if len(parts) == 2 else "inbox"
            if scope not in ("inbox", "outbox", "all"):
                self.tg.send_text(
                    chat_id,
                    "Usage: /cleanup [inbox|outbox|all]",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                return
            try:
                res = self.attachments.cleanup(scope)
                self.tg.send_text(
                    chat_id,
                    (
                        f"Cleaned {scope}: removed {res.files_removed} file(s), "
                        f"reclaimed {format_bytes(res.bytes_reclaimed)}."
                    ),
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            except Exception as exc:
                self.tg.send_text(
                    chat_id,
                    f"/cleanup failed: {exc}",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            return

        if stripped == "/peek" or (stripped.startswith("/peek") and stripped[5].isspace()):
            parts = stripped.split()
            if len(parts) < 2:
                self.tg.send_text(
                    chat_id,
                    "Usage: /peek <session> [lines]",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                return
            try:
                target = validate_target(parts[1])
                if len(parts) >= 3:
                    raw_n = parts[2]
                    if not (raw_n.isascii() and raw_n.isdigit()):
                        raise ValueError(f"line count must be a positive integer (got {raw_n!r})")
                    lines = int(raw_n)
                else:
                    lines = 35
                self.tg.send_text(
                    chat_id,
                    capture_pane(target, lines=lines),
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            except Exception as exc:
                self.tg.send_text(
                    chat_id,
                    f"peek failed: {exc}",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            return

        if stripped == "/to" or (stripped.startswith("/to") and stripped[3].isspace()):
            parts = stripped.split(None, 2)
            if len(parts) < 3:
                self.tg.send_text(
                    chat_id,
                    "Usage: /to <session> <message>",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
                return
            try:
                target = validate_target(parts[1])
                key, watcher, was_already_recipient = self._register_to_watcher(target, chat_id, parts[2])
                try:
                    send_text(
                        target,
                        parts[2],
                        temp_dir=self._paste_dir,
                        allow_shell=self.cfg.allow_shell,
                    )
                except Exception:
                    watcher.cancel_user_input()
                    with self._to_lock:
                        cur = self._to_watchers.get(key)
                        if cur is not None and cur[1] is watcher:
                            if not was_already_recipient:
                                cur[0].discard(chat_id)
                            if not watcher.awaiting or not cur[0]:
                                self._to_watchers.pop(key, None)
                    raise
                self.tg.send_text(
                    chat_id,
                    f"sent -> {target} (watching for reply)",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            except Exception as exc:
                self.tg.send_text(
                    chat_id,
                    f"send failed: {exc}",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            return

        if stripped == "/rebind" or (stripped.startswith("/rebind") and stripped[7].isspace()):
            parts = stripped.split(None, 1)
            ref = parts[1].strip() if len(parts) == 2 else None
            try:
                summary = self.adapter.rebind(ref)
                self.tg.send_text(chat_id, summary, stop_event=self.stop_event, parse_markdown=False)
            except Exception as exc:
                self.tg.send_text(
                    chat_id,
                    f"rebind failed: {exc}",
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )
            return

        # Default: forward directly to the primary target pane
        try:
            self.adapter.notify_user_input(stripped)
            send_text(
                self.cfg.target,
                stripped,
                temp_dir=self._paste_dir,
                allow_shell=self.cfg.allow_shell,
            )
        except Exception as exc:
            self.adapter.cancel_user_input()
            self.tg.send_text(
                chat_id,
                f"failed to forward to {self.cfg.target}: {exc}",
                stop_event=self.stop_event,
                parse_markdown=False,
            )

    def _broadcast(self, text: str, *, parse_markdown: bool = True) -> bool:
        """
        Send a broadcast (e.g. startup ping) with per-user/per-chunk `SendOutcome` tracking.
        Permanent non-401 errors are isolated per user; retryable errors are queued for
        background retry in `poll_once()` without re-sending to already-delivered users.
        """
        pending = _PendingDelivery.from_replies(
            recipients=sorted(self.cfg.allowed_user_ids),
            replies=[(text, parse_markdown)],
            on_complete=lambda: None,
            target_label=self.cfg.target,
        )
        if pending.step(self.tg, stop_event=self.stop_event, now=self._mono_clock()):
            return True
        with self._broadcast_lock:
            self._pending_broadcasts.append(pending)
        return False

    def _step_pending_broadcasts(self, *, now: float) -> None:
        with self._broadcast_lock:
            snapshot = list(self._pending_broadcasts)
        if not snapshot:
            return
        finished: list[_PendingDelivery] = []
        for pending in snapshot:
            if self.stop_event.is_set():
                break
            if pending.step(self.tg, stop_event=self.stop_event, now=now):
                finished.append(pending)
        if finished:
            with self._broadcast_lock:
                for item in finished:
                    if item in self._pending_broadcasts:
                        self._pending_broadcasts.remove(item)

    def _deliver_primary_batch_with_autosend(self, batch: PollBatch, *, now: float) -> None:
        """
        Deliver structured primary replies with `--auto-send` directives:
        1. Extract directives only from replies marked `auto_send_eligible=True`.
        2. Send non-empty cleaned text via per-chunk delivery tracking; abort without commit on retryable failure.
        3. Commit cursor IMMEDIATELY after text finishes so file upload errors never re-send duplicate text.
        4. Upload each staged file once to the single authorized user, continuing past per-file failures.
        5. Send ONE concise plain-text notice for any overflow warnings or per-file failures.
        """
        recipient_id = next(iter(self.cfg.allowed_user_ids))
        texts_to_send: list[tuple[str, bool]] = []
        files_to_send: list[str] = []
        notices: list[str] = []

        for idx, raw_reply in enumerate(batch.replies):
            eligible = idx < len(batch.auto_send_eligible) and bool(batch.auto_send_eligible[idx])
            if eligible:
                cleaned_text, filenames, warnings = extract_send_file_directives(raw_reply)
                if cleaned_text.strip():
                    texts_to_send.append((cleaned_text, True))
                files_to_send.extend(filenames)
                notices.extend(warnings)
            else:
                if raw_reply.strip():
                    texts_to_send.append((raw_reply, True))

        def _after_text_delivered() -> None:
            # Commit source cursor BEFORE uploading files so upload failures never duplicate text.
            batch.commit()
            final_notices = list(notices)
            for fname in files_to_send:
                if self.stop_event.is_set():
                    break
                try:
                    self._send_outbox_file(recipient_id, fname)
                except (AttachmentCancelledError, TransferCancelledError):
                    break
                except Exception as exc:
                    final_notices.append(f"Auto-send failed for {fname}: {exc}. Retry with /get {fname}.")

            if final_notices and not self.stop_event.is_set():
                self.tg.send_text(
                    recipient_id,
                    "\n".join(final_notices),
                    stop_event=self.stop_event,
                    parse_markdown=False,
                )

        if not texts_to_send:
            _after_text_delivered()
            return

        pending = _PendingDelivery.from_replies(
            recipients=[recipient_id],
            replies=texts_to_send,
            on_complete=_after_text_delivered,
            target_label=self.cfg.target,
        )
        if not pending.step(self.tg, stop_event=self.stop_event, now=now):
            self._pending_primary = pending

    def poll_once(self) -> None:
        """Single reply-watcher tick (queued broadcasts + primary adapter + active /to watchers)."""
        now_mono = self._mono_clock()
        self._step_pending_broadcasts(now=now_mono)
        if self._pending_primary is not None:
            if self._pending_primary.step(self.tg, stop_event=self.stop_event, now=now_mono):
                self._pending_primary = None
        else:
            batch = self.adapter.poll_batch()
            if batch.replies:
                if self.cfg.auto_send_enabled:
                    self._deliver_primary_batch_with_autosend(batch, now=now_mono)
                else:
                    parse_md = self._primary_parse_markdown
                    pending = _PendingDelivery.from_replies(
                        recipients=sorted(self.cfg.allowed_user_ids),
                        replies=[(reply, parse_md) for reply in batch.replies],
                        on_complete=batch.commit,
                        target_label=self.cfg.target,
                    )
                    if not pending.step(self.tg, stop_event=self.stop_event, now=now_mono):
                        self._pending_primary = pending
            else:
                # Advance cursor past non-reply JSONL lines (tool calls, metadata) safely
                batch.commit()

        self.poll_to_watchers()
        if self.cfg.attachments_enabled:
            prune_now = time.monotonic()
            if prune_now - self._last_prune_at >= ATTACHMENT_PRUNE_INTERVAL_S:
                try:
                    res = self.attachments.prune_expired_if_idle()
                    if res is not None:
                        self._last_prune_at = prune_now
                except Exception as exc:
                    self._last_prune_at = prune_now
                    print(f"[tmux-tg-bridge] attachment prune error: {exc}", file=sys.stderr, flush=True)

    def _tail_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                print(f"[tmux-tg-bridge] adapter error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            self.stop_event.wait(self.cfg.tail_interval_s)

    def run(self) -> None:
        lock = InstanceLock(self.cfg.state_dir / "bridge.lock")
        lock.acquire()
        watcher: threading.Thread | None = None
        try:
            sig_count = 0

            def _on_signal(signum: int, _frame: object) -> None:
                nonlocal sig_count
                sig_count += 1
                self.stop_event.set()
                if signum == signal.SIGINT and sig_count >= 2:
                    signal.signal(signal.SIGINT, signal.SIG_DFL)
                    raise KeyboardInterrupt

            signal.signal(signal.SIGINT, _on_signal)
            signal.signal(signal.SIGTERM, _on_signal)
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, _on_signal)

            try:
                if hasattr(self.tg, "get_me_with_retry"):
                    me = self.tg.get_me_with_retry(stop_event=self.stop_event)
                else:
                    me = self.tg.get_me()
            except TransferCancelledError:
                return

            username = me.get("username", "unknown")
            if self.cfg.attachments_enabled:
                sweep = self.attachments.startup_sweep()
                self._last_prune_at = time.monotonic()
                if sweep.files_removed:
                    print(
                        f"[tmux-tg-bridge] startup attachment sweep removed {sweep.files_removed} file(s) "
                        f"({format_bytes(sweep.bytes_reclaimed)})",
                        flush=True,
                    )
            self.adapter.initialize()
            print(
                f"[tmux-tg-bridge] v{__version__} authenticated as @{username} "
                f"(target={self.cfg.target}, {self.adapter.status_summary()})",
                flush=True,
            )

            watcher = threading.Thread(target=self._tail_loop, name="reply-watcher", daemon=True)
            watcher.start()

            if not self.stop_event.is_set():
                try:
                    self.tg.set_my_commands(
                        build_bot_commands(self.cfg.attachments_enabled),
                        stop_event=self.stop_event,
                    )
                except Exception as exc:
                    if not self.stop_event.is_set():
                        print(f"[tmux-tg-bridge] setMyCommands warning: {exc}", file=sys.stderr, flush=True)

            if self.cfg.startup_ping and not self.stop_event.is_set():
                self._broadcast(
                    f"tmux-tg-bridge v{__version__} online -> {self.cfg.target} "
                    f"({self.adapter.status_summary()}). Send any message or /help.",
                    parse_markdown=False,
                )

            backoff_s = 1.0
            while not self.stop_event.is_set():
                try:
                    raw_off = self.state.get("update_offset", 0)
                    offset = raw_off if isinstance(raw_off, int) and not isinstance(raw_off, bool) else 0
                    updates = self.tg.get_updates(offset=offset, timeout_s=self.cfg.poll_timeout_s)
                    backoff_s = 1.0
                    self.process_updates(updates)
                except Exception as exc:
                    if self.stop_event.is_set():
                        break
                    print(f"[tmux-tg-bridge] poll error: {exc}", file=sys.stderr, flush=True)
                    self.stop_event.wait(backoff_s)
                    backoff_s = min(backoff_s * 2.0, 30.0)
        finally:
            self.stop_event.set()
            if watcher is not None:
                watcher.join(timeout=5.0)
            lock.release()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="tmux-tg-bridge",
        description="Zero-dependency, locked-down Telegram bridge for tmux-hosted CLI coding agents.",
        epilog=(
            "Subcommands:\n"
            "  notify    Send a one-shot alert to authorized Telegram chat(s) (see: tmux-tg-bridge notify --help)"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--env-file", type=Path, default=None, help="Path to 0600 credentials env file")
    p.add_argument("--target", default=None, help="Default tmux target (required unless TG_BRIDGE_TARGET is set)")
    p.add_argument("--adapter", choices=VALID_ADAPTERS, default=None, help="Reply adapter: agy | pi | tmux")
    p.add_argument("--conv-id", default=None, help="Antigravity conversation ID (agy adapter)")
    p.add_argument("--pi-session", default=None, help="Pi .jsonl session file or dir (pi adapter)")
    p.add_argument("--state-dir", default=None, help="State & lock directory")
    p.add_argument("--brain-dir", default=None, help="Antigravity brain directory (agy adapter)")
    p.add_argument("--idle-settle", type=float, default=None, help="Idle settle seconds for tmux adapter & /to replies")
    p.add_argument("--no-startup-ping", action="store_true", help="Do not send startup ping on boot")
    p.add_argument(
        "--allow-shell",
        action="store_true",
        default=None,
        help="Allow forwarding input to interactive shells (blocked by default)",
    )
    p.add_argument(
        "--max-message-age",
        type=int,
        default=None,
        help="Skip incoming messages older than N seconds (0 disables, default 120)",
    )
    p.add_argument("--attachments", action="store_true", default=None, help="Enable two-way Telegram file attachments")
    p.add_argument(
        "--auto-send",
        action="store_true",
        default=None,
        help="Enable outbox [[send_file:<name>]] auto-send (requires --attachments, agy/pi adapter, single user)",
    )
    p.add_argument(
        "--max-in-mb", type=int, default=None, help="Max incoming attachment size in MiB (1..20, default 16)"
    )
    p.add_argument(
        "--max-out-mb", type=int, default=None, help="Max outgoing /get file size in MiB (1..50, default 32)"
    )
    p.add_argument("--max-inbox-mb", type=int, default=None, help="Aggregate inbox quota in MiB (default 128)")
    p.add_argument("--min-free-mb", type=int, default=None, help="Minimum free disk floor in MiB (default 2048)")
    p.add_argument(
        "--attachment-ttl-hours",
        type=int,
        default=None,
        help="TTL in hours before inbox/outbox files are pruned (default 24)",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "notify":
        from .notify import main as notify_main

        return notify_main(raw_argv[1:])

    args = parse_args(raw_argv)
    try:
        cfg = load_config(
            env_file=args.env_file,
            target=args.target,
            adapter=args.adapter,
            conv_id=args.conv_id,
            pi_session=args.pi_session,
            state_dir=args.state_dir,
            brain_dir=args.brain_dir,
            idle_settle_s=args.idle_settle,
            startup_ping=not args.no_startup_ping,
            allow_shell=args.allow_shell,
            max_message_age_s=args.max_message_age,
            attachments_enabled=args.attachments,
            auto_send_enabled=args.auto_send,
            max_in_mb=args.max_in_mb,
            max_out_mb=args.max_out_mb,
            max_inbox_mb=args.max_inbox_mb,
            min_free_mb=args.min_free_mb,
            attachment_ttl_hours=args.attachment_ttl_hours,
        )
        BridgeDaemon(cfg).run()
        return 0
    except KeyboardInterrupt:
        return 130
    except ValueError as exc:
        print(f"[tmux-tg-bridge] fatal config error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except TelegramAPIError as exc:
        print(f"[tmux-tg-bridge] fatal: {exc}", file=sys.stderr)
        if exc.status_code == 401:
            return EXIT_CONFIG_ERROR
        return 1
    except Exception as exc:
        print(f"[tmux-tg-bridge] fatal: {exc}", file=sys.stderr)
        return 1
