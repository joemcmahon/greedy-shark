from __future__ import annotations
import json
import logging
import time
from typing import Callable, Protocol

import requests

POST_TIMEOUT = 10  # seconds; a stalled post must never hang the caller


class Notifier(Protocol):
    def send_message(self, message: str) -> bool: ...
    def send_alert(self, reason: str, rms: float | None = None,
                   variance: float | None = None, stderr: str = "") -> bool: ...
    def send_staff_message(self, message: str) -> bool: ...


class DiscordNotifier:
    def __init__(self, webhook_url: str, staff_role_id: str,
                 station_name: str = ""):
        self.webhook_url = webhook_url
        self.staff_role_id = staff_role_id
        self.prefix = f"[{station_name}] " if station_name else ""

    def send_message(self, message: str) -> bool:
        """Returns True only if Discord accepted it, so callers can retry."""
        payload = {"content": f"\U0001F988 **{self.prefix}{message}**"}
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=POST_TIMEOUT)
            if resp.status_code in (200, 204):
                return True
            logging.warning("Discord message failed: %s", resp.text)
        except Exception as e:
            logging.error("Error sending Discord message: %s", e)
        return False

    def _ping(self) -> tuple[str, dict]:
        """The staff mention and allowed_mentions; no ping if no role is set."""
        if not (self.staff_role_id or "").strip():
            return "", {"parse": []}
        return f"<@&{self.staff_role_id}> ", {"roles": [self.staff_role_id]}

    def send_alert(self, reason: str, rms: float | None = None,
                   variance: float | None = None, stderr: str = "") -> bool:
        mention, allowed = self._ping()
        content = (f"{mention}\U0001F988 \U0001F6A8 "
                   f"**{self.prefix}Stream issue detected**\n**Reason**: {reason}")
        if rms is not None:
            content += f"\n**RMS**: {rms:.2f}"
        if variance is not None:
            content += f"\n**Variance**: {variance:.2f}"
        if stderr:
            content += f"\n**FFmpeg Error**:\n```{stderr.strip()[:500]}```"

        payload = {
            "content": content,
            "allowed_mentions": allowed,
        }
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=POST_TIMEOUT)
            if resp.status_code in (200, 204):
                return True
            logging.warning("Discord alert failed: %s", resp.text)
        except Exception as e:
            logging.error("Error sending Discord alert: %s", e)
        return False

    def send_staff_message(self, message: str) -> bool:
        """A plain message that pings the staff role (no 'Stream issue' framing).

        Returns True only if Discord accepted it, so callers can retry."""
        mention, allowed = self._ping()
        payload = {
            "content": f"{mention}\U0001F988 **{self.prefix}{message}**",
            "allowed_mentions": allowed,
        }
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=POST_TIMEOUT)
            if resp.status_code in (200, 204):
                return True
            logging.warning("Discord staff message failed: %s", resp.text)
        except Exception as e:
            logging.error("Error sending Discord staff message: %s", e)
        return False


class FileNotifier:
    def __init__(self, path) -> None:
        self.path = str(path)

    def send_message(self, message: str) -> bool:
        self._append({"type": "message", "content": message})
        return True

    def send_alert(self, reason: str, rms: float | None = None,
                   variance: float | None = None, stderr: str = "") -> bool:
        self._append({"type": "alert", "reason": reason,
                      "rms": rms, "variance": variance, "stderr": stderr})
        return True

    def send_staff_message(self, message: str) -> bool:
        self._append({"type": "staff_message", "content": message})
        return True

    def _append(self, record: dict) -> None:
        with open(self.path, "a") as f:
            f.write(json.dumps(record) + "\n")

    def get_records(self) -> list[dict]:
        try:
            with open(self.path) as f:
                return [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []


class PausableNotifier:
    """Wraps a notifier; sends nothing while the station's pause flag is valid.

    The crash/outage watcher raises the flag during an Azuracast outage so the
    monitors don't each flood the channel; it expires on its own (pause_flag).
    """

    def __init__(self, inner, flag_path: str, clock: Callable[[], float] = time.time) -> None:
        self.inner = inner
        self.flag_path = flag_path
        self.clock = clock

    def _paused(self, what: str) -> bool:
        from pause_flag import read_pause_flag
        flag = read_pause_flag(self.flag_path, self.clock())
        if flag:
            logging.info("Alerts paused (%s); not sent: %s", flag.get("reason"), what)
            return True
        return False

    def send_message(self, message: str) -> bool:
        return False if self._paused(message) else self.inner.send_message(message)

    def send_alert(self, reason: str, rms: float | None = None,
                   variance: float | None = None, stderr: str = "") -> bool:
        if self._paused(reason):
            return False
        return self.inner.send_alert(reason, rms=rms, variance=variance, stderr=stderr)

    def send_staff_message(self, message: str) -> bool:
        return False if self._paused(message) else self.inner.send_staff_message(message)
