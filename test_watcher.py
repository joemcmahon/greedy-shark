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
    redact,
    DockerSDKPort,
    main_config_error,
)


class FakeDocker:
    """In-memory DockerPort with real Docker's RestartCount semantics.

    crash(): Docker's restart policy restarts it -> count + 1 (whatever the
    exit code, and the container is usually running again by the next poll).
    start_by_hand(): a manual start/restart resets the count to 0.
    stop(): a deliberate stop never changes the count.
    """

    def __init__(self, containers, logs=None):
        self.containers = {c.id: c for c in containers}
        self.logs = logs or {}
        self.stopped = []
        self.fail_stop = False
        self.fail_logs = False

    def _set(self, cid, count):
        old = self.containers[cid]
        self.containers[cid] = ContainerInfo(old.id, old.name, count)

    def crash(self, cid, times=1):
        self._set(cid, self.containers[cid].restart_count + times)

    def start_by_hand(self, cid):
        self._set(cid, 0)

    def list_containers(self):
        return list(self.containers.values())

    def stop(self, container_id):
        if self.fail_stop:
            raise RuntimeError("no such container")
        self.stopped.append(container_id)

    def last_log_line(self, container_id):
        if self.fail_logs:
            raise RuntimeError("no such container")
        return self.logs.get(container_id, "")


class FlakyNotifier(FileNotifier):
    """FileNotifier whose deliveries fail while .down is True."""
    down = False

    def send_staff_message(self, message):
        if self.down:
            return False
        return super().send_staff_message(message)


def bot(cid="id1", name="greedy-shark-bot-1", count=0):
    return ContainerInfo(cid, name, count)


def make_watcher(d, up=True, env=None, heartbeat_path=None, notifier=None):
    state = {"up": up}

    def check():
        if isinstance(state["up"], Exception):
            raise state["up"]
        return state["up"]

    notifier = notifier or FileNotifier(__import__("tempfile").mkdtemp() + "/out.jsonl")
    w = Watcher(d, notifier, check, env or {}, heartbeat_path)
    w.azuracast_state = state
    return w


def crash_n(d, w, n, start=1, cid="id1"):
    for i in range(start, start + n):
        d.crash(cid)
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


def test_redact_versioned_webhook_path():
    out = redact("Max retries exceeded with url: /api/v10/webhooks/123/TOK.en-_x (Caused by", {})
    assert "TOK" not in out and "123" not in out
    assert "/api/v10/webhooks/[redacted]" in out


def test_redact_url_encoded_secret():
    env = {"AZURACAST_API_KEY": "p@ss/word+key"}
    out = redact("GET /x?key=p%40ss%2Fword%2Bkey failed", env)
    assert "p%40ss" not in out and "[redacted]" in out


def test_redact_url_value_path():
    env = {"SOME_URL": "https://h.example/secret/path/abcdef"}
    out = redact("error at url: /secret/path/abcdef", env)
    assert "/secret/path/abcdef" not in out


def test_redact_longest_value_first():
    env = {"A_URL": "https://hook.example/abcdefgh", "B": "abcdefgh"}
    assert redact("x https://hook.example/abcdefgh y", env) == "x [redacted] y"


# --- counting ----------------------------------------------------------------

def test_tracker_sliding_window():
    t = CrashTracker(limit=5, window=1800)
    for s in (0, 100, 200, 300):
        t.record("c", s)
    assert t.record("c", 1900) == 4   # crash at 0 aged out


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


def test_crashes_between_polls_all_count():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    w.tick(0)
    d.crash("id1", times=5)     # five restarts within one 30 s poll
    w.tick(30)
    assert d.stopped == ["id1"]
    assert w.notifier.get_records()[-1]["content"].startswith("The Shark has crashed 5 times")


def test_manual_start_resets_baseline():
    d = FakeDocker([bot(count=8)])
    w = make_watcher(d)
    w.tick(0)
    d.start_by_hand("id1")      # count drops 8 -> 0: not a crash, new baseline
    w.tick(60)
    crash_n(d, w, 4, start=2)
    assert d.stopped == []
    crash_n(d, w, 1, start=6)
    assert d.stopped == ["id1"]


def test_first_sight_not_counted():
    d = FakeDocker([bot(count=40)])   # crash-looped before the watcher started
    w = make_watcher(d)
    w.tick(0)
    d.containers = {"id2": bot("id2", count=12)}   # a deploy recreated it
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
        w.tick(i * 60)        # a stopped container's count doesn't move
    assert d.stopped == ["id1"]
    assert len(w.notifier.get_records()) == 1


def test_crashes_after_manual_start_counted_again():
    d = FakeDocker([bot()])
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5)
    d.start_by_hand("id1")    # someone starts it; still broken
    w.tick(400)
    crash_n(d, w, 5, start=10)
    assert d.stopped == ["id1", "id1"]
    assert len(w.notifier.get_records()) == 2


def test_undelivered_message_does_not_stop_and_retries(tmp_path):
    d = FakeDocker([bot()], logs={"id1": "boom"})
    n = FlakyNotifier(tmp_path / "o.jsonl"); n.down = True
    w = make_watcher(d, notifier=n)
    w.tick(0)
    crash_n(d, w, 5)
    w.tick(400)
    assert d.stopped == [] and n.get_records() == []   # nobody told -> not stopped
    n.down = False
    w.tick(430)               # no new crash needed: retried on the next poll
    assert d.stopped == ["id1"]
    assert len(n.get_records()) == 1


def test_heartbeat_not_touched_when_docker_unreachable(tmp_path):
    hb = tmp_path / "hb"
    d = FakeDocker([bot()])
    d.list_containers = Mock(side_effect=RuntimeError("socket gone"))
    make_watcher(d, heartbeat_path=str(hb)).tick(0)
    assert not hb.exists()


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
    bot = Mock(id="b1", labels={"com.docker.compose.service": "bot"}, attrs={"RestartCount": 3}); bot.name = "greedy-shark-bot-1"
    selfc = Mock(id="w1", labels={"com.docker.compose.service": "watcher"}, attrs={"RestartCount": 0}); selfc.name = "greedy-shark-watcher-1"
    client = Mock(); client.containers.list.return_value = [bot, selfc]
    port = DockerSDKPort(client, project="greedy-shark")
    assert port.list_containers() == [ContainerInfo("b1", "greedy-shark-bot-1", 3)]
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


# --- outage handling hook -----------------------------------------------------

def test_tick_drives_outage_watch():
    outage = Mock()
    w = make_watcher(FakeDocker([bot()]))
    w.outage = outage
    w.tick(5)
    outage.tick.assert_called_once_with(5)


def test_outage_error_does_not_break_tick(tmp_path):
    outage = Mock(); outage.tick.side_effect = RuntimeError("x")
    hb = tmp_path / "hb"
    w = make_watcher(FakeDocker([bot()]), heartbeat_path=str(hb))
    w.outage = outage
    w.tick(5)                 # must not raise
    assert hb.exists()


def test_outage_runs_even_when_docker_unreachable():
    outage = Mock()
    d = FakeDocker([bot()])
    d.list_containers = Mock(side_effect=RuntimeError("socket gone"))
    w = make_watcher(d)
    w.outage = outage
    w.tick(5)
    outage.tick.assert_called_once_with(5)


def test_watcher_constructor_accepts_outage():
    outage = Mock()
    w = Watcher(FakeDocker([bot()]), FileNotifier(__import__("tempfile").mkdtemp() + "/o"),
                lambda: True, {}, None, outage=outage)
    assert w.outage is outage


# --- deferred minors ------------------------------------------------------------

def test_redact_short_secret_by_name():
    env = {"AZURACAST_API_KEY": "k3y", "DISCORD_BOT_TOKEN": "t0k", "SOME_PASSWORD": "pw1"}
    out = redact("key=k3y token=t0k pass=pw1", env)
    assert "k3y" not in out and "t0k" not in out and "pw1" not in out


def test_redact_leaves_known_harmless_config():
    env = {"WATCHER_PROJECT": "greedy-shark", "WATCHER_HEARTBEAT_FILE": "/state/.watcher_heartbeat",
           "CRASH_WINDOW_SECONDS": "18000000", "STATIONS_FILE": "stations.json"}
    line = "project greedy-shark hb /state/.watcher_heartbeat window 18000000 file stations.json"
    assert redact(line, env) == line


def test_redact_short_value_of_unknown_name_still_kept():
    # Not secret-looking and under 8 characters: left alone (e.g. CHECK_INTERVAL=60).
    assert redact("interval 60", {"CHECK_INTERVAL": "60"}) == "interval 60"


def test_backticks_in_log_line_cannot_break_code_block():
    d = FakeDocker([bot()], logs={"id1": "boom ``` *bold* ```"})
    w = make_watcher(d)
    w.tick(0)
    crash_n(d, w, 5)
    content = w.notifier.get_records()[-1]["content"]
    assert content.count("```") == 2          # only the block's own fences


def test_crash_tick_error_still_runs_outage():
    outage = Mock()
    w = make_watcher(FakeDocker([bot()]))
    w.outage = outage
    w._crash_tick = Mock(side_effect=RuntimeError("bug"))
    w.tick(5)                                  # must not raise
    outage.tick.assert_called_once_with(5)
