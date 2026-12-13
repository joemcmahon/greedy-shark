"""Crash watcher: stop a crash-looping Shark container and tell the channel.

Every 30 seconds, look at each container in the compose project (except the
watcher itself). Docker's RestartCount goes up only when the restart policy
restarts a container after an unplanned exit (a deliberate stop never raises
it; a manual start resets it to 0), so each increase is a crash. Crashes count
only while the Azuracast API answers, so an Azuracast outage never gets a
container stopped. At CRASH_LIMIT crashes within CRASH_WINDOW_SECONDS the
Shark channel is told, with secrets redacted from the error line, and the
container is stopped -- only once the message is delivered, so nothing is
ever stopped without anyone being told. Undelivered messages are retried.

All Docker, HTTP and Discord access goes through injected objects so the
logic is testable without any of them.
"""
from __future__ import annotations

import logging
import os
import sys
import time
import re
from urllib.parse import quote, urlsplit
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable, Mapping, Protocol

import requests

from azuracast_client import azuracast_up  # noqa: F401  (re-exported)
from heartbeat import touch_heartbeat

HTTP_TIMEOUT = 10  # seconds
MAX_LINE = 300     # characters of the error line to post

# Environment variables that are never secrets (and would garble the line).
REDACT_ALLOWLIST = frozenset({"PATH", "HOME", "HOSTNAME", "LANG", "TERM", "PWD",
                              "SHLVL", "GPG_KEY", "STATIONS_FILE", "STATION_NAME",
                              "STATE_DIR"})
REDACT_ALLOW_PREFIXES = ("PYTHON", "WATCHER_", "CRASH_")
REDACT_MIN_LEN = 8
# Names that hold secrets: redacted whatever their length.
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASS|WEBHOOK", re.IGNORECASE)
WEBHOOK_PATH = re.compile(r"/webhooks/\d+/[\w.-]+")  # also /api/v10/webhooks/...


@dataclass(frozen=True)
class ContainerInfo:
    id: str
    name: str
    restart_count: int   # Docker's RestartCount


class DockerPort(Protocol):
    def list_containers(self) -> list[ContainerInfo]: ...
    def stop(self, container_id: str) -> None: ...
    def last_log_line(self, container_id: str) -> str: ...


def redact(text: str, env: Mapping[str, str]) -> str:
    """Replace environment values that could be secrets, and webhook paths."""
    secrets = set()
    for k, v in env.items():
        if not v or k in REDACT_ALLOWLIST or k.startswith(REDACT_ALLOW_PREFIXES):
            continue
        if SECRET_NAME.search(k) or len(v) >= REDACT_MIN_LEN:
            secrets.add(v)
    variants = set()
    for v in secrets:
        variants.add(v)
        variants.add(quote(v, safe=""))       # URL-encoded, as in a query string
        path = urlsplit(v).path if "://" in v else ""
        if len(path) >= REDACT_MIN_LEN:
            variants.add(path)                # urllib3 errors print only the path
    for value in sorted(variants, key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    return WEBHOOK_PATH.sub("/webhooks/[redacted]", text)


class CrashTracker:
    """Crash timestamps per container, in a sliding window."""

    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self._crashes: dict[str, deque] = defaultdict(deque)

    def record(self, key: str, now: float, count: int = 1) -> int:
        q = self._crashes[key]
        q.extend([now] * count)
        while q and q[0] < now - self.window:
            q.popleft()
        return len(q)

    def count(self, key: str, now: float) -> int:
        return self.record(key, now, count=0)

    def forget(self, key: str) -> None:
        self._crashes.pop(key, None)


def crash_message(n: int, name: str, line: str) -> str:
    return (f"The Shark has crashed {n} times, someone needs to go look at it.\n"
            f"Container: `{name}`\n"
            f"Last error: ```{line}```")


class Watcher:
    def __init__(self, docker: DockerPort, notifier,
                 azuracast_check: Callable[[], bool], env: Mapping[str, str],
                 heartbeat_path: str | None, limit: int = 5,
                 window: float = 1800, outage=None) -> None:
        self.outage = outage  # OutageWatch, or None when stations.json is unusable
        self.docker = docker
        self.notifier = notifier
        self.azuracast_check = azuracast_check
        self.env = env
        self.heartbeat_path = heartbeat_path
        self.tracker = CrashTracker(limit, window)
        self.limit = limit
        self.baseline: dict[str, int] = {}

    def tick(self, now: float) -> None:
        try:
            self._crash_tick(now)
        except Exception as e:
            logging.error("Crash watching failed this tick: %s", e)
        if self.outage is not None:
            try:
                self.outage.tick(now)  # needs only state files and HTTP, not Docker
            except Exception as e:
                logging.error("Outage handling failed this tick: %s", e)

    def _crash_tick(self, now: float) -> None:
        try:
            containers = self.docker.list_containers()
        except Exception as e:
            # No heartbeat: a watcher that can't see Docker must look dead.
            logging.error("Could not list containers: %s", e)
            return
        if self.heartbeat_path:
            touch_heartbeat(self.heartbeat_path)

        crashed: list[tuple[ContainerInfo, int]] = []
        for c in containers:
            previous = self.baseline.get(c.id)
            self.baseline[c.id] = c.restart_count
            # First sight, no change, or a manual start reset it: no crash.
            if previous is not None and c.restart_count > previous:
                delta = c.restart_count - previous
                logging.warning("Crash: %s restarted %d time(s)", c.name, delta)
                crashed.append((c, delta))
        seen = {c.id for c in containers}
        self.baseline = {k: v for k, v in self.baseline.items() if k in seen}

        if crashed:
            try:
                up = self.azuracast_check()
            except Exception as e:
                logging.warning("Azuracast check raised: %s", e)
                up = False
            if up:
                for c, delta in crashed:
                    self.tracker.record(c.id, now, count=delta)
            else:
                logging.info("Azuracast not answering; %d crash(es) not counted", len(crashed))

        # Containers at the limit, including ones whose message didn't get
        # through last time (retried every poll until delivered).
        for c in containers:
            n = self.tracker.count(c.id, now)
            if n >= self.limit:
                self._give_up(c, n)

    def _give_up(self, c: ContainerInfo, n: int) -> None:
        try:
            line = self.docker.last_log_line(c.id)  # before stopping: the stop's own output isn't the error
        except Exception as e:
            logging.error("Could not read logs of %s: %s", c.name, e)
            line = ""
        line = redact(line, self.env)[:MAX_LINE] if line.strip() else "(logs unavailable)"
        line = line.replace("```", "\'\'\'")  # can't close the message's code block
        if not self.notifier.send_staff_message(crash_message(n, c.name, line)):
            logging.error("Crash message for %s not delivered; not stopping it yet", c.name)
            return
        try:
            self.docker.stop(c.id)
            logging.error("Stopped %s after %d crashes", c.name, n)
        except Exception as e:
            logging.error("Could not stop %s: %s", c.name, e)
        self.tracker.forget(c.id)


class DockerSDKPort:
    """DockerPort backed by the Docker SDK, scoped to one compose project."""

    def __init__(self, client, project: str) -> None:
        self.client = client
        self.project = project

    def list_containers(self) -> list[ContainerInfo]:
        found = self.client.containers.list(
            all=True, filters={"label": f"com.docker.compose.project={self.project}"})
        result = []
        for c in found:
            if c.labels.get("com.docker.compose.service") == "watcher":
                continue  # never act on ourselves
            result.append(ContainerInfo(c.id, c.name, c.attrs["RestartCount"]))
        return result

    def stop(self, container_id: str) -> None:
        self.client.containers.get(container_id).stop(timeout=HTTP_TIMEOUT)

    def last_log_line(self, container_id: str) -> str:
        raw = self.client.containers.get(container_id).logs(tail=20)
        lines = [l for l in raw.decode(errors="replace").splitlines() if l.strip()]
        return lines[-1] if lines else ""


def main_config_error(env: Mapping[str, str]) -> str | None:
    """Name of the missing setting that stops the watcher starting, or None."""
    if not env.get("WATCHER_PROJECT", "").strip():
        return "WATCHER_PROJECT"
    if not env.get("WATCHER_NOTIFY_FILE") and not env.get("DISCORD_WEBHOOK_URL", "").strip():
        return "DISCORD_WEBHOOK_URL"
    return None


POLL_SECONDS = 30


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    env = dict(os.environ)
    missing = main_config_error(env)
    if missing:
        logging.error("%s is not set; refusing to start.", missing)
        sys.exit(1)

    import docker  # only the running watcher needs the SDK
    from heartbeat import HEARTBEAT_ENV
    from notifier import DiscordNotifier, FileNotifier

    if env.get("WATCHER_NOTIFY_FILE"):
        notifier = FileNotifier(env["WATCHER_NOTIFY_FILE"])  # smoke tests only
    else:
        notifier = DiscordNotifier(env["DISCORD_WEBHOOK_URL"], env.get("STAFF_ROLE_ID", ""))
    port = DockerSDKPort(docker.from_env(timeout=HTTP_TIMEOUT), env["WATCHER_PROJECT"])
    base_url = env.get("AZURACAST_BASE_URL", "")
    outage = None
    try:
        from azuracast_client import AzuracastClient
        from outage import OutageWatch
        from station import StationConfigError, load_stations
        stations = load_stations(env.get("STATIONS_FILE", "stations.json"))
        key = env.get("AZURACAST_API_KEY", "")
        outage = OutageWatch(
            stations, notifier, lambda: azuracast_up(base_url),
            lambda st: AzuracastClient(base_url, key, st.azuracast_station_id).station_status())
        logging.info("Outage handling on for: %s", ", ".join(st.name for st in stations))
    except (StationConfigError, OSError) as e:
        # Crash watching must not depend on stations.json.
        logging.error("Outage handling off: cannot load stations: %s", e)
    watcher = Watcher(port, notifier, lambda: azuracast_up(base_url), env,
                      env.get(HEARTBEAT_ENV) or None,
                      limit=int(env.get("CRASH_LIMIT", "5")),
                      window=float(env.get("CRASH_WINDOW_SECONDS", "1800")),
                      outage=outage)

    try:
        names = ", ".join(c.name for c in port.list_containers()) or "(none yet)"
    except Exception as e:
        names = f"(could not list: {e})"
    logging.info("Crash watcher started for project %s; watching: %s",
                 env["WATCHER_PROJECT"], names)
    while True:
        watcher.tick(time.time())
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
