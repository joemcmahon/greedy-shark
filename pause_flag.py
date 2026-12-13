"""Per-station pause flag: while valid, a monitor sends no notifications.

The watcher writes it during an outage and rewrites it every tick, pushing
expires_at forward. If the watcher dies, the flag expires on its own after
FLAG_TTL seconds, so monitoring can never stay muted. A missing, expired or
unreadable flag means "not paused" (alerts flow).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile

FLAG_TTL = 1200  # seconds; longer than the watcher's 15-minute check interval


def write_pause_flag(path: str, reason: str, since: float, now: float) -> None:
    """Write the flag atomically (temp file + rename). Never raises."""
    data = {"reason": reason, "since": since, "expires_at": now + FLAG_TTL}
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".alerts_paused.", dir=os.path.dirname(path) or ".")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o644)  # mkstemp makes it 0600; match the other state files
        os.replace(tmp, path)
    except OSError as e:
        logging.error("Could not write pause flag %s: %s", path, e)
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def read_pause_flag(path: str, now: float) -> dict | None:
    """The flag's contents if it is present, readable and unexpired; else None."""
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict) and float(data["expires_at"]) > now:
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def clear_pause_flag(path: str) -> bool:
    """Remove the flag. True if it is gone afterwards."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logging.error("Could not clear pause flag %s: %s", path, e)
        return False
    return True
