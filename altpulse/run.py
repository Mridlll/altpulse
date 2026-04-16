"""
Entry point for the 15-minute signal scanner.

Usage:
    python -m altpulse              # continuous loop
    python -m altpulse --once       # single scan cycle then exit
"""

import asyncio
import os
import sys
import signal

from .scanner import run_forever, run_once
from . import notify


def _load_dotenv():
    """
    Read .env from the project root (if it exists) and inject vars into os.environ.
    Does NOT require python-dotenv - plain file parsing only.
    Lines starting with # are comments. Handles KEY=VALUE and KEY="VALUE".
    """
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.isfile(env_path):
        return

    with open(env_path, encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            # Strip surrounding quotes
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            # Only set if not already in environment (env vars take precedence)
            if key and key not in os.environ:
                os.environ[key] = value


def _handle_shutdown(signum, frame):
    print("\n  Shutting down gracefully...")
    sys.exit(0)


def main():
    # Load .env before anything else
    _load_dotenv()

    # Initialise Telegram from environment
    notify.init_from_env()

    if not notify.is_configured():
        print()
        print("  [Telegram] Notifications are DISABLED.")
        print("  To enable, set the following environment variables or create .env:")
        print("    TELEGRAM_BOT_TOKEN=<your bot token from @BotFather>")
        print("    TELEGRAM_CHAT_ID=<your chat or channel ID>")
        print()

    # Graceful shutdown on Ctrl+C
    signal.signal(signal.SIGINT, _handle_shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_shutdown)

    once = "--once" in sys.argv

    if once:
        asyncio.run(run_once())
    else:
        asyncio.run(run_forever())


if __name__ == "__main__":
    main()
