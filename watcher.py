"""Crash watcher: stop a crash-looping Shark container and tell the channel.

Every 30 seconds, look at each container in the compose project (except the
watcher itself). A container whose last exit is new since the previous poll,
and was a crash (see is_crash_exit), counts one crash -- but only while the
Azuracast API answers, so an Azuracast outage never gets a container stopped.
At CRASH_LIMIT crashes within CRASH_WINDOW_SECONDS the container is stopped
and the Shark channel is told, with secrets redacted from the error line.

All Docker, HTTP and Discord access goes through injected objects so the
logic is testable without any of them.
"""
from __future__ import annotations

import logging
import os
import sys
import time
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable, Mapping, Protocol

import requests

from heartbeat import touch_heartbeat

HTTP_TIMEOUT = 10  # seconds
MAX_LINE = 300     # characters of the error line to post

# Exit codes from a deliberate stop/restart: 0 clean, 143 SIGTERM, 137 SIGKILL
# after the stop timeout. An out-of-memory kill is also 137 but is a crash.
PLANNED_EXIT_CODES = frozenset({0, 137, 143})

# Environment variables that are never secrets (and would garble the line).
REDACT_ALLOWLIST = frozenset({"PATH", "HOME", "HOSTNAME", "LANG", "TERM", "PWD",
                              "SHLVL", "GPG_KEY"})
REDACT_MIN_LEN = 8
WEBHOOK_PATH = re.compile(r"/api/webhooks/\d+/[\w-]+")


@dataclass(frozen=True)
class ContainerInfo:
    id: str
    name: str
    finished_at: str   # Docker's State.FinishedAt; compared for equality only
    exit_code: int
    oom_killed: bool


class DockerPort(Protocol):
    def list_containers(self) -> list[ContainerInfo]: ...
    def stop(self, container_id: str) -> None: ...
    def last_log_line(self, container_id: str) -> str: ...


def is_crash_exit(exit_code: int, oom_killed: bool) -> bool:
    return oom_killed or exit_code not in PLANNED_EXIT_CODES


def redact(text: str, env: Mapping[str, str]) -> str:
    """Replace environment values that could be secrets, and webhook paths."""
    secrets = {v for k, v in env.items()
               if v and len(v) >= REDACT_MIN_LEN
               and k not in REDACT_ALLOWLIST and not k.startswith("PYTHON")}
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    return WEBHOOK_PATH.sub("/api/webhooks/[redacted]", text)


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

    def forget(self, key: str) -> None:
        self._crashes.pop(key, None)


def azuracast_up(base_url: str, get=requests.get) -> bool:
    """True only if Azuracast's /api/status answers with online: true."""
    if not base_url:
        return False
    try:
        resp = get(f"{base_url.rstrip('/')}/api/status", timeout=HTTP_TIMEOUT)
        return resp.status_code == 200 and resp.json().get("online") is True
    except Exception as e:
        logging.warning("Azuracast status check failed: %s", e)
        return False


def crash_message(n: int, name: str, line: str) -> str:
    return (f"The Shark has crashed {n} times, someone needs to go look at it.\n"
            f"Container: `{name}`\n"
            f"Last error: ```{line}```")


class Watcher:
    def __init__(self, docker: DockerPort, notifier,
                 azuracast_check: Callable[[], bool], env: Mapping[str, str],
                 heartbeat_path: str | None, limit: int = 5,
                 window: float = 1800) -> None:
        self.docker = docker
        self.notifier = notifier
        self.azuracast_check = azuracast_check
        self.env = env
        self.heartbeat_path = heartbeat_path
        self.tracker = CrashTracker(limit, window)
        self.limit = limit
        self.last_finished: dict[str, str] = {}

    def tick(self, now: float) -> None:
        if self.heartbeat_path:
            touch_heartbeat(self.heartbeat_path)
        try:
            containers = self.docker.list_containers()
        except Exception as e:
            logging.error("Could not list containers: %s", e)
            return

        crashed = []
        for c in containers:
            previous = self.last_finished.get(c.id)
            self.last_finished[c.id] = c.finished_at
            if previous is None or previous == c.finished_at:
                continue  # first sight, or no new exit
            if is_crash_exit(c.exit_code, c.oom_killed):
                logging.warning("Crash: %s exited %s (oom=%s)", c.name, c.exit_code, c.oom_killed)
                crashed.append(c)
        if not crashed:
            return

        try:
            up = self.azuracast_check()
        except Exception as e:
            logging.warning("Azuracast check raised: %s", e)
            up = False
        if not up:
            logging.info("Azuracast not answering; %d crash(es) not counted", len(crashed))
            return

        for c in crashed:
            n = self.tracker.record(c.id, now)
            if n >= self.limit:
                self._give_up(c, n)

    def _give_up(self, c: ContainerInfo, n: int) -> None:
        try:
            line = self.docker.last_log_line(c.id)
        except Exception as e:
            logging.error("Could not read logs of %s: %s", c.name, e)
            line = ""
        try:
            self.docker.stop(c.id)
            logging.error("Stopped %s after %d crashes", c.name, n)
        except Exception as e:
            logging.error("Could not stop %s: %s", c.name, e)
        line = redact(line, self.env)[:MAX_LINE] if line.strip() else "(logs unavailable)"
        self.notifier.send_staff_message(crash_message(n, c.name, line))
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
            state = c.attrs["State"]
            result.append(ContainerInfo(c.id, c.name, state["FinishedAt"],
                                        state["ExitCode"], state["OOMKilled"]))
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
    watcher = Watcher(port, notifier, lambda: azuracast_up(base_url), env,
                      env.get(HEARTBEAT_ENV) or None,
                      limit=int(env.get("CRASH_LIMIT", "5")),
                      window=float(env.get("CRASH_WINDOW_SECONDS", "1800")))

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
