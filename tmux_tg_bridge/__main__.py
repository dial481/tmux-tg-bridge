"""CLI module entrypoint (`python3 -m tmux_tg_bridge`)."""

from .bridge import main

if __name__ == "__main__":
    raise SystemExit(main())
