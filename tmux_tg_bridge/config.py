"""Configuration loading and strict validation for tmux-tg-bridge."""

from __future__ import annotations

import errno
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from .attachments import (
    DEFAULT_ATTACHMENT_TTL_HOURS,
    DEFAULT_ATTACHMENT_TTL_S,
    DEFAULT_MAX_IN_MB,
    DEFAULT_MAX_INBOX_FILES,
    DEFAULT_MAX_INBOX_MB,
    DEFAULT_MAX_OUT_MB,
    DEFAULT_MAX_OUTBOX_FILES,
    DEFAULT_MAX_OUTBOX_MB,
    DEFAULT_MIN_FREE_MB,
    HARD_MAX_IN_MB,
    HARD_MAX_INBOX_MB,
    HARD_MAX_OUT_MB,
    MIB,
)
from .tmux_io import validate_target

VALID_ADAPTERS = ("agy", "pi", "tmux")
AUTO_SEND_ADAPTERS = ("agy", "pi")
BOT_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}\Z")
MAX_ENV_FILE_BYTES = 256 * 1024
DEFAULT_MAX_MESSAGE_AGE_S = 120
MAX_MESSAGE_AGE_LIMIT_S = 86400


def validate_auto_send_config(
    *,
    auto_send_enabled: bool,
    attachments_enabled: bool,
    adapter: str,
    allowed_user_ids: frozenset[int],
) -> None:
    """Fail-closed validation for `--auto-send` (`TG_BRIDGE_AUTO_SEND=1`)."""
    if not auto_send_enabled:
        return
    if not attachments_enabled:
        raise ValueError("auto_send_enabled requires --attachments (TG_BRIDGE_ATTACHMENTS=1)")
    if adapter not in AUTO_SEND_ADAPTERS:
        raise ValueError(
            f"auto_send_enabled requires a structured reply adapter ({', '.join(AUTO_SEND_ADAPTERS)}); got {adapter!r}"
        )
    if len(allowed_user_ids) != 1:
        raise ValueError(
            "auto_send_enabled requires exactly one authorized user in TG_ALLOWED_USER_ID "
            f"(got {len(allowed_user_ids)})"
        )


@dataclass(frozen=True)
class NotifyConfig:
    """Minimal stateless credentials config for `tmux-tg-bridge notify`."""

    bot_token: str = field(repr=False)
    allowed_user_ids: frozenset[int]


@dataclass(frozen=True)
class BridgeConfig:
    bot_token: str = field(repr=False)
    allowed_user_ids: frozenset[int]
    target: str
    adapter: str
    state_dir: Path
    brain_dir: Path
    conv_id: str | None
    pi_session_path: Path | None
    poll_timeout_s: int = 10
    tail_interval_s: float = 1.0
    idle_settle_s: float = 3.5
    to_reply_timeout_s: float = 600.0
    startup_ping: bool = True
    allow_shell: bool = False
    max_message_age_s: int = DEFAULT_MAX_MESSAGE_AGE_S
    attachments_enabled: bool = False
    auto_send_enabled: bool = False
    max_in_bytes: int = DEFAULT_MAX_IN_MB * MIB
    max_out_bytes: int = DEFAULT_MAX_OUT_MB * MIB
    max_inbox_bytes: int = DEFAULT_MAX_INBOX_MB * MIB
    max_inbox_files: int = DEFAULT_MAX_INBOX_FILES
    max_outbox_bytes: int = DEFAULT_MAX_OUTBOX_MB * MIB
    max_outbox_files: int = DEFAULT_MAX_OUTBOX_FILES
    min_free_bytes: int = DEFAULT_MIN_FREE_MB * MIB
    attachment_ttl_s: int = DEFAULT_ATTACHMENT_TTL_S


def _strip_unquoted_inline_comment(val: str) -> str:
    """Strip trailing `# comment` preceded by whitespace on unquoted env values."""
    idx = val.find("#")
    while idx != -1:
        if idx == 0 or val[idx - 1].isspace():
            return val[:idx].rstrip()
        idx = val.find("#", idx + 1)
    return val


def parse_env_file(path: Path, *, strict_perms: bool = True) -> dict[str, str]:
    """
    Parse a KEY=VALUE env file using a single O_NOFOLLOW open + fstat check (no TOCTOU window).
    Refuses symlinks, non-regular files, wrong ownership, and group/world-accessible modes.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing symlinked credentials file: {path}") from None
        if exc.errno == errno.ENOENT:
            raise ValueError(f"Credentials file not found: {path}") from None
        raise ValueError(f"Cannot open credentials file {path}: {exc.strerror or exc}") from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Credentials path is not a regular file: {path}")
        if strict_perms:
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise ValueError(f"Credentials file {path} is not owned by current user")
            if st.st_mode & 0o077:
                raise ValueError(
                    f"Credentials file {path} has overly permissive mode {oct(st.st_mode & 0o777)}; "
                    f"run: chmod 600 {path}"
                )
        if st.st_size > MAX_ENV_FILE_BYTES:
            raise ValueError(f"Credentials file too large (>256 KiB): {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1  # ownership transferred to file object
            content = fh.read(MAX_ENV_FILE_BYTES + 1)
        if len(content) > MAX_ENV_FILE_BYTES or len(content.encode("utf-8")) > MAX_ENV_FILE_BYTES:
            raise ValueError(f"Credentials file too large (>256 KiB): {path}")
    except OSError as exc:
        raise ValueError(f"Cannot read credentials file {path}: {exc.strerror or exc}") from None
    finally:
        if fd >= 0:
            os.close(fd)

    values: dict[str, str] = {}
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        else:
            val = _strip_unquoted_inline_comment(val)
        if key:
            values[key] = val
    return values


def parse_allowed_user_ids(raw: str) -> frozenset[int]:
    """Parse a comma-separated list of positive ASCII numeric Telegram user IDs."""
    ids: set[int] = set()
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if not (tok.isascii() and tok.isdigit()):
            raise ValueError(f"Invalid numeric Telegram user ID: {tok!r}")
        uid = int(tok)
        if uid <= 0:
            raise ValueError(f"Telegram user ID must be > 0: {uid}")
        ids.add(uid)
    if not ids:
        raise ValueError("TG_ALLOWED_USER_ID must contain at least one numeric Telegram user ID")
    return frozenset(ids)


def _parse_bool_flag(raw: str, *, name: str) -> bool:
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"Invalid boolean value for {name}: {raw!r} (expected 1/0/true/false)")


def _parse_int_option(
    cli_val: int | None,
    env_raw: str | None,
    *,
    name: str,
    default: int,
    min_val: int,
    max_val: int,
) -> int:
    if cli_val is not None:
        if not isinstance(cli_val, int) or isinstance(cli_val, bool):
            raise ValueError(f"{name} must be an integer (got {cli_val!r})")
        val = cli_val
    elif env_raw is not None and env_raw.strip():
        tok = env_raw.strip()
        if not (tok.isascii() and tok.isdigit()):
            raise ValueError(f"{name} must be a non-negative integer (got {tok!r})")
        val = int(tok)
    else:
        val = default
    if not (min_val <= val <= max_val):
        raise ValueError(f"{name} must be between {min_val} and {max_val} (got {val})")
    return val


def _resolve_env_file(env_file: Path | None) -> Path | None:
    if env_file is not None:
        try:
            return env_file.expanduser()
        except RuntimeError as exc:
            raise ValueError(f"Cannot expand credentials file path {env_file}: {exc}") from None
    default_env = os.environ.get("TG_BRIDGE_ENV")
    if default_env:
        try:
            return Path(default_env).expanduser()
        except RuntimeError as exc:
            raise ValueError(f"Cannot expand TG_BRIDGE_ENV path {default_env}: {exc}") from None
    try:
        home = Path.home()
    except RuntimeError:
        return None
    candidate = home / ".credentials" / ".telegram-bridge.env"
    try:
        candidate.lstat()
        return candidate
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Cannot inspect credentials file {candidate}: {exc.strerror or exc}") from None


def load_notify_config(
    *,
    env_file: Path | None = None,
    strict_perms: bool = True,
) -> NotifyConfig:
    """Load and validate only Telegram credentials + allowlist (stateless; no tmux target required)."""
    merged: dict[str, str] = {}
    resolved_env_file = _resolve_env_file(env_file)
    if resolved_env_file is not None:
        merged.update(parse_env_file(resolved_env_file, strict_perms=strict_perms))

    for key in ("TG_BOT_TOKEN", "TG_ALLOWED_USER_ID"):
        val = os.environ.get(key)
        if val is not None and val.strip():
            merged[key] = val.strip()

    token = merged.get("TG_BOT_TOKEN", "").strip()
    if not BOT_TOKEN_RE.match(token):
        raise ValueError("TG_BOT_TOKEN is missing or malformed (expected <digits>:<alnum_- token>)")

    allowed_ids = parse_allowed_user_ids(merged.get("TG_ALLOWED_USER_ID", ""))
    return NotifyConfig(bot_token=token, allowed_user_ids=allowed_ids)


def load_config(
    *,
    env_file: Path | None = None,
    target: str | None = None,
    adapter: str | None = None,
    conv_id: str | None = None,
    pi_session: str | None = None,
    state_dir: str | None = None,
    brain_dir: str | None = None,
    idle_settle_s: float | None = None,
    strict_perms: bool = True,
    startup_ping: bool = True,
    allow_shell: bool | None = None,
    max_message_age_s: int | None = None,
    attachments_enabled: bool | None = None,
    auto_send_enabled: bool | None = None,
    max_in_mb: int | None = None,
    max_out_mb: int | None = None,
    max_inbox_mb: int | None = None,
    min_free_mb: int | None = None,
    attachment_ttl_hours: int | None = None,
) -> BridgeConfig:
    """Load and validate configuration from env file + environment + CLI overrides."""
    merged: dict[str, str] = {}
    resolved_env_file = _resolve_env_file(env_file)

    if resolved_env_file is not None:
        merged.update(parse_env_file(resolved_env_file, strict_perms=strict_perms))

    # Explicit process environment variables override env-file defaults
    for key in (
        "TG_BOT_TOKEN",
        "TG_ALLOWED_USER_ID",
        "TG_BRIDGE_TARGET",
        "TG_BRIDGE_ADAPTER",
        "TG_BRIDGE_CONV_ID",
        "TG_BRIDGE_BRAIN_DIR",
        "TG_BRIDGE_PI_SESSION_FILE",
        "TG_BRIDGE_STATE_DIR",
        "TG_BRIDGE_IDLE_SETTLE_S",
        "TG_BRIDGE_ALLOW_SHELL",
        "TG_BRIDGE_MAX_MESSAGE_AGE_S",
        "TG_BRIDGE_ATTACHMENTS",
        "TG_BRIDGE_AUTO_SEND",
        "TG_BRIDGE_MAX_IN_MB",
        "TG_BRIDGE_MAX_OUT_MB",
        "TG_BRIDGE_MAX_INBOX_MB",
        "TG_BRIDGE_MIN_FREE_MB",
        "TG_BRIDGE_ATTACHMENT_TTL_HOURS",
    ):
        val = os.environ.get(key)
        if val is not None and val.strip():
            merged[key] = val.strip()

    token = merged.get("TG_BOT_TOKEN", "").strip()
    if not BOT_TOKEN_RE.match(token):
        raise ValueError("TG_BOT_TOKEN is missing or malformed (expected <digits>:<alnum_- token>)")

    allowed_ids = parse_allowed_user_ids(merged.get("TG_ALLOWED_USER_ID", ""))

    raw_target = (target or merged.get("TG_BRIDGE_TARGET") or "").strip()
    if not raw_target:
        raise ValueError("Target tmux pane is required: pass --target <session[:window.pane]> or set TG_BRIDGE_TARGET")
    final_target = validate_target(raw_target)
    final_adapter = (adapter or merged.get("TG_BRIDGE_ADAPTER") or "agy").strip().lower()
    if final_adapter not in VALID_ADAPTERS:
        raise ValueError(f"Unsupported adapter {final_adapter!r}; expected one of {', '.join(VALID_ADAPTERS)}")

    final_state_dir = Path(
        state_dir or merged.get("TG_BRIDGE_STATE_DIR") or (Path.home() / ".local" / "state" / "tmux-tg-bridge")
    ).expanduser()
    final_brain_dir = Path(
        brain_dir or merged.get("TG_BRIDGE_BRAIN_DIR") or (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    ).expanduser()
    final_conv_id = (conv_id or merged.get("TG_BRIDGE_CONV_ID") or "").strip() or None
    pi_raw = (pi_session or merged.get("TG_BRIDGE_PI_SESSION_FILE") or "").strip()
    final_pi_path = Path(pi_raw).expanduser() if pi_raw else None

    settle = idle_settle_s
    if settle is None:
        raw_settle = merged.get("TG_BRIDGE_IDLE_SETTLE_S", "").strip()
        if raw_settle:
            settle = float(raw_settle)
        else:
            settle = 3.5
    if not (0.5 <= settle <= 120.0):
        raise ValueError(f"idle_settle_s must be between 0.5 and 120.0 (got {settle})")

    final_allow_shell = (
        bool(allow_shell)
        if allow_shell is not None
        else _parse_bool_flag(merged.get("TG_BRIDGE_ALLOW_SHELL", ""), name="TG_BRIDGE_ALLOW_SHELL")
    )
    final_max_message_age_s = _parse_int_option(
        max_message_age_s,
        merged.get("TG_BRIDGE_MAX_MESSAGE_AGE_S"),
        name="max_message_age_s",
        default=DEFAULT_MAX_MESSAGE_AGE_S,
        min_val=0,
        max_val=MAX_MESSAGE_AGE_LIMIT_S,
    )
    final_attachments_enabled = (
        bool(attachments_enabled)
        if attachments_enabled is not None
        else _parse_bool_flag(merged.get("TG_BRIDGE_ATTACHMENTS", ""), name="TG_BRIDGE_ATTACHMENTS")
    )
    final_auto_send_enabled = (
        bool(auto_send_enabled)
        if auto_send_enabled is not None
        else _parse_bool_flag(merged.get("TG_BRIDGE_AUTO_SEND", ""), name="TG_BRIDGE_AUTO_SEND")
    )
    validate_auto_send_config(
        auto_send_enabled=final_auto_send_enabled,
        attachments_enabled=final_attachments_enabled,
        adapter=final_adapter,
        allowed_user_ids=allowed_ids,
    )
    final_max_in_mb = _parse_int_option(
        max_in_mb,
        merged.get("TG_BRIDGE_MAX_IN_MB"),
        name="max_in_mb",
        default=DEFAULT_MAX_IN_MB,
        min_val=1,
        max_val=HARD_MAX_IN_MB,
    )
    final_max_out_mb = _parse_int_option(
        max_out_mb,
        merged.get("TG_BRIDGE_MAX_OUT_MB"),
        name="max_out_mb",
        default=DEFAULT_MAX_OUT_MB,
        min_val=1,
        max_val=HARD_MAX_OUT_MB,
    )
    final_max_inbox_mb = _parse_int_option(
        max_inbox_mb,
        merged.get("TG_BRIDGE_MAX_INBOX_MB"),
        name="max_inbox_mb",
        default=DEFAULT_MAX_INBOX_MB,
        min_val=1,
        max_val=HARD_MAX_INBOX_MB,
    )
    if final_max_inbox_mb < final_max_in_mb:
        raise ValueError(f"max_inbox_mb ({final_max_inbox_mb}) must be >= max_in_mb ({final_max_in_mb})")
    final_min_free_mb = _parse_int_option(
        min_free_mb,
        merged.get("TG_BRIDGE_MIN_FREE_MB"),
        name="min_free_mb",
        default=DEFAULT_MIN_FREE_MB,
        min_val=64,
        max_val=1024 * 1024,
    )
    final_ttl_hours = _parse_int_option(
        attachment_ttl_hours,
        merged.get("TG_BRIDGE_ATTACHMENT_TTL_HOURS"),
        name="attachment_ttl_hours",
        default=DEFAULT_ATTACHMENT_TTL_HOURS,
        min_val=1,
        max_val=720,
    )

    return BridgeConfig(
        bot_token=token,
        allowed_user_ids=allowed_ids,
        target=final_target,
        adapter=final_adapter,
        state_dir=final_state_dir,
        brain_dir=final_brain_dir,
        conv_id=final_conv_id,
        pi_session_path=final_pi_path,
        idle_settle_s=settle,
        startup_ping=startup_ping,
        allow_shell=final_allow_shell,
        max_message_age_s=final_max_message_age_s,
        attachments_enabled=final_attachments_enabled,
        auto_send_enabled=final_auto_send_enabled,
        max_in_bytes=final_max_in_mb * MIB,
        max_out_bytes=final_max_out_mb * MIB,
        max_inbox_bytes=final_max_inbox_mb * MIB,
        min_free_bytes=final_min_free_mb * MIB,
        attachment_ttl_s=final_ttl_hours * 3600,
    )
