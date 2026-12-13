"""Outage handling: one message per Azuracast outage instead of an alert flood.

Driven from the watcher's 30-second tick. Reads every station's .monitor_state:
when every stream has stopped answering, checks Azuracast's /api/status and
either reports "Azuracast appears to be down" (any number of stations) or,
with 2+ stations, "every station's stream is down" (repeated every 15
minutes). Meanwhile it keeps a pause flag in each station's state directory so
the monitors stay quiet, and lifts it as soon as any stream answers again.

Every message is retried each tick until Discord accepts it. Outage state is
kept in the flag files too, so a restarted watcher picks up where it left off.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Callable

from pause_flag import clear_pause_flag, read_pause_flag, write_pause_flag

FRESH_SECONDS = 180      # a .monitor_state older than this is "unknown"
RECHECK_SECONDS = 900    # Azuracast re-check / all-stations-down repeat
FLAG_EXPIRED_OFFSET = 3600  # backdate a flag we can't delete so it reads as expired
AZURACAST_DOWN = "azuracast_down"
ALL_STATIONS_DOWN = "all_stations_down"

AZ_DOWN = ("Azuracast appears to be down. Going to once-every-fifteen-minutes check mode "
           "and will restart monitoring when it is up.")
ALL_DOWN_HEADER = "Azuracast is up, but every station's stream is down: someone needs to look at it."
RESUME_AZ = "Azuracast is back; monitoring resumed."
RESUME_STREAMS = "Streams are back; monitoring resumed."


def station_condition(state_path: str, now: float) -> str:
    """'up', 'down' or 'unknown' for one station, from its .monitor_state."""
    try:
        with open(state_path) as f:
            data = json.load(f)
        if now - float(data["timestamp"]) > FRESH_SECONDS:
            return "unknown"
        if data["stream_reachable"] is True:
            return "up"
        if int(data["consecutive_unreachable_checks"]) >= 2:
            return "down"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "unknown"


def _running(flag) -> str:
    return "running" if flag else "NOT running"


def all_down_message(statuses: list[tuple[str, dict | None]]) -> str:
    lines = [ALL_DOWN_HEADER]
    for name, status in statuses:
        if not isinstance(status, dict):
            lines.append(f"`{name}`: status unavailable")
        else:
            lines.append(f"`{name}`: stream server {_running(status.get('frontend_running'))}, "
                         f"AutoDJ {_running(status.get('backend_running'))}")
    return "\n".join(lines)


class OutageWatch:
    def __init__(self, stations, notifier, api_check: Callable[[], bool],
                 status_fn: Callable[[object], dict | None]) -> None:
        self.stations = list(stations)
        self.notifier = notifier
        self.api_check = api_check
        self.status_fn = status_fn
        self.mode: str | None = None
        self.since = 0.0
        self.last_api_check = 0.0
        self.last_repeat = 0.0
        self.pending: tuple[str, str] | None = None   # ("staff" | "plain", text)
        self.failed_probes = 0   # consecutive failed /api/status probes while all down
        self.ended: set[float] = set()   # 'since' of episodes already resumed

    # --- helpers ---------------------------------------------------------------

    def _api_up(self) -> bool:
        try:
            return bool(self.api_check())
        except Exception as e:
            logging.warning("Azuracast status check raised: %s", e)
            return False

    def _write_flags(self, now: float) -> None:
        for st in self.stations:
            write_pause_flag(st.paths.alerts_paused, self.mode, self.since, now)

    def _clear_flags(self, now: float = 0.0) -> None:
        for st in self.stations:
            if not clear_pause_flag(st.paths.alerts_paused):
                # Can't delete it: overwrite it as already expired instead.
                write_pause_flag(st.paths.alerts_paused, self.mode or AZURACAST_DOWN,
                                 self.since, now - FLAG_EXPIRED_OFFSET)

    def _all_down_text(self) -> str:
        return all_down_message([(st.name, self.status_fn(st)) for st in self.stations])

    def _enter(self, mode: str, now: float) -> None:
        self.mode = mode
        self.since = now
        self.last_api_check = self.last_repeat = now
        self._write_flags(now)
        text = AZ_DOWN if mode == AZURACAST_DOWN else self._all_down_text()
        self.pending = ("staff", text)
        logging.warning("Outage: %s; monitor alerts paused", mode)

    def _resume(self, reason: str, now: float = 0.0) -> None:
        self.ended.add(self.since)
        self._clear_flags(now)
        self.mode = None
        self.failed_probes = 0   # a half-counted probe must not carry into the next episode
        # A still-undelivered outage message is dropped: only "resumed" is sent.
        self.pending = ("plain", RESUME_AZ if reason == AZURACAST_DOWN else RESUME_STREAMS)
        logging.info("Outage over (%s); monitor alerts resumed", reason)

    def _deliver(self) -> None:
        if not self.pending:
            return
        kind, text = self.pending
        send = self.notifier.send_staff_message if kind == "staff" else self.notifier.send_message
        if send(text):
            self.pending = None
        else:
            logging.error("Outage message not delivered; will retry")

    # --- the tick --------------------------------------------------------------

    def tick(self, now: float) -> None:
        conds = [station_condition(st.paths.monitor_state, now) for st in self.stations]
        all_down = bool(conds) and all(c == "down" for c in conds)

        if self.mode is None:
            if self._handle_leftover_flags(now, all_down, "up" in conds):
                pass
            elif not all_down:
                self.failed_probes = 0
            elif self._api_up():
                self.failed_probes = 0
                if len(self.stations) >= 2:
                    self._enter(ALL_STATIONS_DOWN, now)
            else:
                # Two failed probes in a row (one tick apart): one blip must not
                # declare Azuracast down and mute a stream-only outage's alerts.
                self.failed_probes += 1
                if self.failed_probes >= 2:
                    self.failed_probes = 0
                    self._enter(AZURACAST_DOWN, now)
            self._deliver()
            return

        if "up" in conds:
            self._resume(self.mode, now)
        else:
            self._write_flags(now)
            if self.mode == AZURACAST_DOWN and now - self.last_api_check >= RECHECK_SECONDS:
                self.last_api_check = now
                if self._api_up():
                    if len(self.stations) >= 2:
                        self._enter(ALL_STATIONS_DOWN, now)
                    else:
                        self._resume(AZURACAST_DOWN, now)
            elif self.mode == ALL_STATIONS_DOWN and now - self.last_repeat >= RECHECK_SECONDS:
                # Re-check Azuracast at each repeat: if it is down itself (two
                # failed probes in a row), say so instead of "Azuracast is up".
                if self._api_up():
                    self.failed_probes = 0
                    self.last_repeat = now
                    self.pending = ("staff", self._all_down_text())
                else:
                    self.failed_probes += 1
                    if self.failed_probes >= 2:
                        self.failed_probes = 0
                        self._enter(AZURACAST_DOWN, now)
        self._deliver()

    def _handle_leftover_flags(self, now: float, all_down: bool, any_up: bool) -> bool:
        """After a restart: adopt or clear flags a previous watcher left. True if any.

        Clear (and say "resumed") only on evidence a stream answers; adopt when
        every station is down; otherwise (stations unknown, e.g. monitors just
        restarted) leave the flags and decide on a later tick -- they expire on
        their own if nobody renews them.
        """
        valid = None
        for st in self.stations:
            path = st.paths.alerts_paused
            f = read_pause_flag(path, now)
            if f and float(f.get("since", -1)) in self.ended:
                continue   # an episode we already resumed (its flag wouldn't go away)
            if f:
                valid = valid or f
            elif os.path.exists(path):
                clear_pause_flag(path)   # expired or unreadable leftover
        if not valid:
            return False
        reason = valid.get("reason")
        if reason not in (AZURACAST_DOWN, ALL_STATIONS_DOWN):
            reason = AZURACAST_DOWN
        if any_up:
            self.since = float(valid.get("since", now))
            self._resume(reason, now)
        elif all_down:
            self.mode = reason
            self.since = float(valid.get("since", now))
            self.last_api_check = self.last_repeat = now
            self._write_flags(now)
            logging.info("Adopted an outage in progress (%s)", reason)
        else:
            logging.info("Leftover pause flags; stations not reporting yet, waiting")
        return True
