import os
from unittest.mock import Mock

import pytest
import requests

from notifier import FileNotifier
from watcher import (
    ContainerInfo,
    CrashTracker,
    Watcher,
    azuracast_up,
    crash_message,
    is_crash_exit,
    redact,
    DockerSDKPort,
    main_config_error,
)


class FakeDocker:
    """In-memory DockerPort. crash() gives a container a new exit."""

    def __init__(self, containers, logs=None):
        self.containers = {c.id: c for c in containers}
        self.logs = logs or {}
        self.stopped = []
        self.fail_stop = False
        self.fail_logs = False
        self._exits = 0

    def _exit(self, cid, exit_code, oom):
        self._exits += 1
        old = self.containers[cid]
        self.containers[cid] = ContainerInfo(old.id, old.name, f"t{self._exits}", exit_code, oom)

    def crash(self, cid, exit_code=1, oom=False):
        self._exit(cid, exit_code, oom)

    def list_containers(self):
        return list(self.containers.values())

    def stop(self, container_id):
        if self.fail_stop:
            raise RuntimeError("no such container")
        self.stopped.append(container_id)
        self._exit(container_id, 143, False)   # a stop is a SIGTERM exit

    def last_log_line(self, container_id):
        if self.fail_logs:
            raise RuntimeError("no such container")
        return self.logs.get(container_id, "")


def bot(cid="id1", name="greedy-shark-bot-1"):
    return ContainerInfo(cid, name, "t0", 0, False)


def make_watcher(d, up=True, env=None, heartbeat_path=None, tmp=None):
    state = {"up": up}

    def check():
        if isinstance(state["up"], Exception):
            raise state["up"]
        return state["up"]

    path = (tmp or __import__("tempfile").mkdtemp()) + "/out.jsonl"
    w = Watcher(d, FileNotifier(path), check, env or {}, heartbeat_path)
    w.azuracast_state = state
    return w


def crash_n(d, w, n, start=1, cid="id1", **kw):
    for i in range(start, start + n):
        d.crash(cid, **kw)
        w.tick(i * 60)


# --- redaction ---------------------------------------------------------------

def test_redact_webhook_and_env_values():
    env = {"DISCORD_BOT_TOKEN": "abcdefgh12345", "CHECK_INTERVAL": "60", "PATH": "/usr/local/bin"}
    line = ("Max retries exceeded with url: /api/webhooks/123/FAKE_TOKEN_abc token=abcdefgh12345 "
            "interval 60 /usr/local/bin")
    out = redact(line, env)
    assert "FAKE_TOKEN_abc" not in out and "123/" not in out
    assert "/api/webhooks/[redacted]" in out
    assert "abcdefgh12345" not in out and "[redacted]" in out
    assert "interval 60" in out and "/usr/local/bin" in out


def test_redact_longest_value_first():
    env = {"A_URL": "https://hook.example/abcdefgh", "B": "abcdefgh"}
    assert redact("x https://hook.example/abcdefgh y", env) == "x [redacted] y"


# --- counting ----------------------------------------------------------------

def test_tracker_sliding_window():
    t = CrashTracker(limit=5, window=1800)
    for s in (0, 100, 200, 300):
        t.record("c", s)
    assert t.record("c", 1900) == 4   # crash at 0 aged out


def test_is_crash_exit():
    assert is_crash_exit(1, False) and is_crash_exit(2, False) and is_crash_exit(137, True)
    assert not any(is_crash_exit(c, False) for c in (0, 137, 143))


def test_five_crashes_stop_and_report():          # first poll only records FinishedAt
    d = FakeDocker([bot()], logs={"id1": "ERROR: Is a directory: 'stations.json'"})
    w = make_watcher(d, up=True)
    w.tick(0)
    crash_n(d, w, 5)
    assert d.stopped == ["id1"]
    rec = w.notifier.get_records()[-1]
    assert rec["type"] == "staff_message"
    assert rec["content"].startswith("The Shark has crashed 5 times, someone needs to go look at it.")
    assert "greedy-shark-bot-1" in rec["content"] and "Is a directory" in rec["content"]


def test_four_crashes_do_nothing():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 4)
    assert d.stopped == [] and w.notifier.get_records() == []


def test_crashes_while_azuracast_down_not_counted():
    d = FakeDocker([bot()])
    w = make_watcher(d, up=False)
    w.tick(0)
    crash_n(d, w, 5)
    assert d.stopped == [] and w.notifier.get_records() == []


def test_crash_message_is_redacted():
    env = {"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/999/SECRETtoken-xyz"}
    d = FakeDocker([bot()], logs={"id1": "Error sending Discord message: Max retries exceeded "
                                          "with url: /api/webhooks/999/SECRETtoken-xyz"})
    w = make_watcher(d, env=env)
    w.tick(0)
    crash_n(d, w, 5)
    content = w.notifier.get_records()[-1]["content"]
    assert "SECRETtoken-xyz" not in content and "999" not in content
    assert "[redacted]" in content


def test_posted_line_truncated_to_300_chars():
    d = FakeDocker([bot()], logs={"id1": "E" * 1000})
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5)
    assert "E" * 300 in w.notifier.get_records()[-1]["content"]
    assert "E" * 301 not in w.notifier.get_records()[-1]["content"]


def test_planned_stop_not_counted():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5, exit_code=143)
    crash_n(d, w, 5, start=6, exit_code=137, oom=False)
    assert d.stopped == [] and w.notifier.get_records() == []


def test_oom_kill_counted():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5, exit_code=137, oom=True)
    assert d.stopped == ["id1"]


def test_manual_start_not_counted():
    # A start (by hand or by Docker) doesn't change FinishedAt; only exits do.
    d = FakeDocker([ContainerInfo("id1", "b", "t-old", 1, False)])
    w = make_watcher(d)
    for i in range(10):
        w.tick(i * 60)
    assert d.stopped == [] and w.notifier.get_records() == []


def test_first_sight_not_counted():
    d = FakeDocker([ContainerInfo("id1", "b", "t-old", 1, False)])
    w = make_watcher(d)
    w.tick(0)
    # A deploy recreates the container: new id, also with a crash in its past.
    d.containers = {"id2": ContainerInfo("id2", "b", "t-old2", 1, False)}
    w.tick(60)
    crash_n(d, w, 4, start=2, cid="id2")
    assert d.stopped == []


def test_no_change_between_polls():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    for i in range(50):
        w.tick(i * 30)
    assert d.stopped == []


def test_azuracast_check_error_means_not_counted():
    d = FakeDocker([bot()])
    w = make_watcher(d, up=RuntimeError("dns failure"))
    w.tick(0)
    crash_n(d, w, 5)          # must not raise
    assert d.stopped == []


def test_stop_failure_still_reports_and_continues():
    d = FakeDocker([bot()])
    d.fail_stop = True
    d.fail_logs = True
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5)
    content = w.notifier.get_records()[-1]["content"]
    assert content.startswith("The Shark has crashed 5 times")
    assert "(logs unavailable)" in content
    w.tick(10_000)            # still ticking


def test_stopped_container_not_counted_again():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5)
    for i in range(6, 20):
        w.tick(i * 60)        # sees the watcher's own stop exit (143) and nothing else
    assert d.stopped == ["id1"]
    assert len(w.notifier.get_records()) == 1


def test_crashes_after_manual_start_counted_again():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5)
    w.tick(400)               # picks up the stop's exit
    crash_n(d, w, 5, start=10)  # someone started it; still broken
    assert d.stopped == ["id1", "id1"]
    assert len(w.notifier.get_records()) == 2


def test_tick_touches_heartbeat(tmp_path):
    hb = tmp_path / "hb"
    w = make_watcher(FakeDocker([bot()]), heartbeat_path=str(hb))
    w.tick(0)
    assert hb.exists()


def test_list_failure_does_not_raise():
    d = FakeDocker([bot()])
    d.list_containers = Mock(side_effect=RuntimeError("docker down"))
    make_watcher(d).tick(0)


def test_crash_message_format():
    assert crash_message(5, "greedy-shark-bot-1", "boom") == (
        "The Shark has crashed 5 times, someone needs to go look at it.\n"
        "Container: `greedy-shark-bot-1`\n"
        "Last error: ```boom```")


# --- Azuracast check ----------------------------------------------------------

def test_azuracast_up_variants():
    ok = Mock(status_code=200, json=lambda: {"online": True})
    assert azuracast_up("http://az", get=lambda *a, **k: ok) is True
    for resp in (Mock(status_code=500, json=lambda: {"online": True}),
                 Mock(status_code=200, json=lambda: {"online": False})):
        assert azuracast_up("http://az", get=lambda *a, **k: resp) is False

    def boom(*a, **k):
        raise requests.ConnectionError("x")
    assert azuracast_up("http://az", get=boom) is False

    bad_json = Mock(status_code=200, json=Mock(side_effect=ValueError("not json")))
    assert azuracast_up("http://az", get=lambda *a, **k: bad_json) is False

    get = Mock(return_value=ok)
    azuracast_up("http://az/", get=get)
    assert get.call_args.args[0] == "http://az/api/status"
    assert get.call_args.kwargs["timeout"] == 10


def test_azuracast_up_without_base_url_is_false():
    assert azuracast_up("", get=Mock()) is False


# --- Docker adapter -----------------------------------------------------------

def test_sdk_port_excludes_self_and_filters_by_project():
    state = {"FinishedAt": "2026-12-13T16:00:00Z", "ExitCode": 1, "OOMKilled": False}
    bot = Mock(id="b1", labels={"com.docker.compose.service": "bot"}, attrs={"State": state}); bot.name = "greedy-shark-bot-1"
    selfc = Mock(id="w1", labels={"com.docker.compose.service": "watcher"}, attrs={"State": state}); selfc.name = "greedy-shark-watcher-1"
    client = Mock(); client.containers.list.return_value = [bot, selfc]
    port = DockerSDKPort(client, project="greedy-shark")
    assert port.list_containers() == [ContainerInfo("b1", "greedy-shark-bot-1", "2026-12-13T16:00:00Z", 1, False)]
    client.containers.list.assert_called_with(all=True, filters={"label": "com.docker.compose.project=greedy-shark"})


def test_sdk_port_last_log_line():
    c = Mock(); c.logs.return_value = b"starting\nERROR: boom\n\n"
    client = Mock(); client.containers.get.side_effect = lambda i: c
    assert DockerSDKPort(client, project="p").last_log_line("x") == "ERROR: boom"


def test_sdk_port_stop_uses_timeout():
    c = Mock()
    client = Mock(); client.containers.get.return_value = c
    DockerSDKPort(client, project="p").stop("x")
    c.stop.assert_called_once_with(timeout=10)


@pytest.mark.parametrize("env,expected", [
    ({}, "WATCHER_PROJECT"),
    ({"WATCHER_PROJECT": "  "}, "WATCHER_PROJECT"),
    ({"WATCHER_PROJECT": "greedy-shark"}, "DISCORD_WEBHOOK_URL"),
    ({"WATCHER_PROJECT": "greedy-shark", "DISCORD_WEBHOOK_URL": "https://x"}, None),
    ({"WATCHER_PROJECT": "greedy-shark", "WATCHER_NOTIFY_FILE": "/tmp/o"}, None),
])
def test_main_config_error(env, expected):
    assert main_config_error(env) == expected
