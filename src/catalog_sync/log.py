"""Logging setup. Logs go to stderr so stdout stays clean for command output."""

from __future__ import annotations

import logging
import sys
import time


def configure_logging(level: str) -> None:
    formatter = logging.Formatter(
        fmt="%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime  # UTC timestamps, like the portal's
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Chatty third-party INFO logs (httpx: every request; alembic: plugin setup):
    # keep them for --log-level DEBUG only.
    for noisy in ("httpx", "alembic.runtime.plugins"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, root.level))
