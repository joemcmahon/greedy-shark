"""Heartbeat file shared by the crash watcher (writer) and the bot (reader).

The watcher touches the file on every loop; the bot raises the alarm once
per episode when it goes stale, so a dead or hung watcher is noticed.
"""
from __future__ import annotations

import logging
import os

HEARTBEAT_ENV = "WATCHER_HEARTBEAT_FILE"
STALE_MESSAGE = "The crash watcher has stopped; someone needs to go look at it."


def touch_heartbeat(path: str) -> None:
    """Create the file or update its mtime. Never raises."""
    try:
        with open(path, "a"):
            pass
        os.utime(path, None)
    except OSError as e:
        logging.error("Could not touch heartbeat %s: %s", path, e)


def heartbeat_mtime(path: str) -> float | None:
    """The file's mtime, or None if it is missing or unreadable."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


class HeartbeatWatch:
    """Decides when to post the stale-heartbeat alarm: once per stale episode."""

    def __init__(self, *, started_at: float, stale_after: float = 300,
                 startup_grace: float = 300) -> None:
        self.started_at = started_at
        self.stale_after = stale_after
        self.startup_grace = startup_grace
        self.alarmed = False

    def check(self, now: float, mtime: float | None) -> bool:
        """True exactly when the caller should post the alarm now."""
        stale = mtime is None or now - mtime > self.stale_after
        if not stale:
            self.alarmed = False
            return False
        if now - self.started_at < self.startup_grace or self.alarmed:
            return False
        self.alarmed = True
        return True
