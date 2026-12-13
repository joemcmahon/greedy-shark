import json
from unittest.mock import Mock

from notifier import FileNotifier
from outage import (
    ALL_DOWN_HEADER,
    AZ_DOWN,
    RESUME_AZ,
    RESUME_STREAMS,
    OutageWatch,
    all_down_message,
    station_condition,
)
from pause_flag import read_pause_flag, write_pause_flag
from station import Station

T0 = 10_000.0


class FlakyNotifier(FileNotifier):
    """FileNotifier whose deliveries fail while .down is True."""
    down = False

    def send_message(self, message):
        return False if self.down else super().send_message(message)

    def send_staff_message(self, message):
        return False if self.down else super().send_staff_message(message)


def make_stations(tmp_path, names=("radiospiral",)):
    stations = []
    for name in names:
        d = tmp_path / name
        d.mkdir()
        stations.append(Station(name, str(d), name))
    return stations


def write_state(st, now, reachable, unreachable):
    with open(st.paths.monitor_state, "w") as f:
        json.dump({"state": "no_streamer", "consecutive_silent_checks": unreachable,
                   "stream_reachable": reachable, "consecutive_unreachable_checks": unreachable,
                   "timestamp": now}, f)


def down(st, now=T0):
    write_state(st, now, False, 2)


def up(st, now=T0):
    write_state(st, now, True, 0)


def make_watch(tmp_path, stations, api=False, statuses=None):
    n = FlakyNotifier(tmp_path / "out.jsonl")
    state = {"api": api}

    def api_check():
        if isinstance(state["api"], Exception):
            raise state["api"]
        return state["api"]

    statuses = statuses or {}
    w = OutageWatch(stations, n, api_check, lambda st: statuses.get(st.name))
    w.api_state = state
    return w, n


def flag(st, now=T0):
    return read_pause_flag(st.paths.alerts_paused, now)


# --- station_condition ----------------------------------------------------------

def test_state_without_new_keys_is_unknown(tmp_path):
    [st] = make_stations(tmp_path)
    with open(st.paths.monitor_state, "w") as f:
        json.dump({"state": "no_streamer", "consecutive_silent_checks": 5, "timestamp": T0}, f)
    assert station_condition(st.paths.monitor_state, T0) == "unknown"


def test_stale_state_is_unknown(tmp_path):
    [st] = make_stations(tmp_path)
    down(st, now=T0 - 181)
    assert station_condition(st.paths.monitor_state, T0) == "unknown"
    down(st, now=T0 - 180)
    assert station_condition(st.paths.monitor_state, T0) == "down"


def test_condition_variants(tmp_path):
    [st] = make_stations(tmp_path)
    assert station_condition(st.paths.monitor_state, T0) == "unknown"   # missing
    write_state(st, T0, False, 1)
    assert station_condition(st.paths.monitor_state, T0) == "unknown"   # only 1 unreachable check
    up(st)
    assert station_condition(st.paths.monitor_state, T0) == "up"
    with open(st.paths.monitor_state, "w") as f:
        f.write("{garbage")
    assert station_condition(st.paths.monitor_state, T0) == "unknown"


# --- entering an outage ---------------------------------------------------------

def test_single_station_azuracast_down(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st], api=False)
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    assert w.mode == "azuracast_down"
    assert flag(st)["reason"] == "azuracast_down"
    assert n.get_records() == [{"type": "staff_message", "content": AZ_DOWN}]


def test_single_station_api_up_does_nothing(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st], api=True)
    w.tick(T0)
    assert w.mode is None and flag(st) is None and n.get_records() == []


def test_two_stations_api_up_all_down(tmp_path):
    sts = make_stations(tmp_path, ("radiospiral", "pulse"))
    for st in sts:
        down(st)
    w, n = make_watch(tmp_path, sts, api=True,
                      statuses={"radiospiral": {"frontend_running": False, "backend_running": True}})
    w.tick(T0)
    assert w.mode == "all_stations_down"
    content = n.get_records()[0]["content"]
    assert n.get_records()[0]["type"] == "staff_message"
    assert content.startswith(ALL_DOWN_HEADER)
    assert "`radiospiral`: stream server NOT running, AutoDJ running" in content
    assert "`pulse`: status unavailable" in content
    assert all(flag(st)["reason"] == "all_stations_down" for st in sts)


def test_all_down_message_format():
    msg = all_down_message([("a", {"frontend_running": True, "backend_running": False}), ("b", None)])
    assert msg == (ALL_DOWN_HEADER + "\n`a`: stream server running, AutoDJ NOT running"
                   "\n`b`: status unavailable")


def test_one_unknown_station_blocks_verdict(tmp_path):
    a, b = make_stations(tmp_path, ("radiospiral", "pulse"))
    down(a)
    down(b, now=T0 - 500)
    w, n = make_watch(tmp_path, [a, b], api=False)
    w.tick(T0)
    assert w.mode is None and n.get_records() == []


def test_one_station_up_does_nothing(tmp_path):
    a, b = make_stations(tmp_path, ("radiospiral", "pulse"))
    down(a)
    up(b)
    w, n = make_watch(tmp_path, [a, b], api=False)
    w.tick(T0)
    assert w.mode is None and flag(a) is None and n.get_records() == []


def test_api_check_error_counts_as_down(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, _ = make_watch(tmp_path, [st], api=RuntimeError("dns"))
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    assert w.mode == "azuracast_down"


# --- during an outage -----------------------------------------------------------

def test_flag_refreshed_every_tick(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, _ = make_watch(tmp_path, [st])
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    first = flag(st)["expires_at"]
    down(st, now=T0 + 30)
    w.tick(T0 + 30)
    assert flag(st, T0 + 30)["expires_at"] == first + 30


def test_azuracast_recheck_every_900s(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, _ = make_watch(tmp_path, [st])
    api = Mock(return_value=False)
    w.api_check = api
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    for t in range(30, 900, 30):
        down(st, now=T0 + t)
        w.tick(T0 + t)
    assert api.call_count == 2          # the two entry probes
    down(st, now=T0 + 900)
    w.tick(T0 + 900)
    assert api.call_count == 3


def test_azuracast_back_single_station_resumes(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st])
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    w.api_state["api"] = True
    down(st, now=T0 + 900)
    w.tick(T0 + 900)
    assert w.mode is None and flag(st, T0 + 900) is None
    assert n.get_records()[-1] == {"type": "message", "content": RESUME_AZ}


def test_azuracast_back_two_stations_switches_mode(tmp_path):
    sts = make_stations(tmp_path, ("radiospiral", "pulse"))
    for st in sts:
        down(st)
    w, n = make_watch(tmp_path, sts)
    w.tick(T0)
    w.api_state["api"] = True
    for st in sts:
        down(st, now=T0 + 900)
    w.tick(T0 + 900)
    assert w.mode == "all_stations_down"
    assert n.get_records()[-1]["content"].startswith(ALL_DOWN_HEADER)
    assert all(flag(st, T0 + 900)["reason"] == "all_stations_down" for st in sts)


def test_all_down_repeats_every_900s(tmp_path):
    sts = make_stations(tmp_path, ("radiospiral", "pulse"))
    w, n = make_watch(tmp_path, sts, api=True)
    for t in range(0, 900, 30):
        for st in sts:
            down(st, now=T0 + t)
        w.tick(T0 + t)
    assert len(n.get_records()) == 1
    for st in sts:
        down(st, now=T0 + 900)
    w.tick(T0 + 900)
    assert len(n.get_records()) == 2
    assert n.get_records()[1]["type"] == "staff_message"


# --- resuming -------------------------------------------------------------------

def test_resume_when_any_stream_answers(tmp_path):
    a, b = make_stations(tmp_path, ("radiospiral", "pulse"))
    down(a)
    down(b)
    w, n = make_watch(tmp_path, [a, b], api=True)
    w.tick(T0)
    up(a, now=T0 + 30)
    down(b, now=T0 + 30)
    w.tick(T0 + 30)
    assert w.mode is None and flag(a, T0 + 30) is None and flag(b, T0 + 30) is None
    assert n.get_records()[-1] == {"type": "message", "content": RESUME_STREAMS}


def test_resume_after_azuracast_down_says_azuracast_back(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st])
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    up(st, now=T0 + 30)
    w.tick(T0 + 30)
    assert n.get_records()[-1] == {"type": "message", "content": RESUME_AZ}


# --- delivery -------------------------------------------------------------------

def test_undelivered_message_retried_each_tick(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st])
    n.down = True
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    assert n.get_records() == []
    assert w.mode == "azuracast_down" and flag(st) is not None   # flag goes up regardless
    n.down = False
    down(st, now=T0 + 30)
    w.tick(T0 + 30)
    assert n.get_records() == [{"type": "staff_message", "content": AZ_DOWN}]
    down(st, now=T0 + 60)
    w.tick(T0 + 60)
    assert len(n.get_records()) == 1


def test_resume_drops_undelivered_outage_message(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st])
    n.down = True
    w.tick(T0 - 30)   # first failed probe (two in a row needed)
    w.tick(T0)
    up(st, now=T0 + 30)
    w.tick(T0 + 30)
    n.down = False
    up(st, now=T0 + 60)
    w.tick(T0 + 60)
    assert n.get_records() == [{"type": "message", "content": RESUME_AZ}]


# --- watcher restarts -----------------------------------------------------------

def test_restart_mid_outage_adopts_flag_without_reposting(tmp_path):
    [st] = make_stations(tmp_path)
    write_pause_flag(st.paths.alerts_paused, "azuracast_down", since=100, now=T0 - 60)
    down(st)
    w, n = make_watch(tmp_path, [st])
    api = Mock(return_value=False)
    w.api_check = api
    w.tick(T0)
    assert w.mode == "azuracast_down" and w.since == 100
    assert n.get_records() == []
    api.assert_not_called()
    down(st, now=T0 + 870)
    w.tick(T0 + 870)
    api.assert_not_called()
    down(st, now=T0 + 900)
    w.tick(T0 + 900)
    api.assert_called_once()


def test_restart_after_streams_back_clears_leftover_flags(tmp_path):
    a, b = make_stations(tmp_path, ("radiospiral", "pulse"))
    for st in (a, b):
        write_pause_flag(st.paths.alerts_paused, "all_stations_down", since=100, now=T0 - 60)
    up(a)
    down(b)
    w, n = make_watch(tmp_path, [a, b])
    w.tick(T0)
    assert flag(a) is None and flag(b) is None and w.mode is None
    assert n.get_records() == [{"type": "message", "content": RESUME_STREAMS}]
    up(a, now=T0 + 30)
    w.tick(T0 + 30)
    assert len(n.get_records()) == 1


def test_restart_leftover_azuracast_flag_resumes_with_azuracast_back(tmp_path):
    [st] = make_stations(tmp_path)
    write_pause_flag(st.paths.alerts_paused, "azuracast_down", since=100, now=T0 - 60)
    up(st)
    w, n = make_watch(tmp_path, [st])
    w.tick(T0)
    assert n.get_records() == [{"type": "message", "content": RESUME_AZ}]


def test_expired_leftover_flag_ignored(tmp_path):
    [st] = make_stations(tmp_path)
    write_pause_flag(st.paths.alerts_paused, "azuracast_down", since=0, now=T0 - 5000)
    up(st)
    w, n = make_watch(tmp_path, [st])
    w.tick(T0)
    assert n.get_records() == []
    assert not (tmp_path / "radiospiral" / ".alerts_paused").exists()


# --- final-review fixes ---------------------------------------------------------

def test_restart_with_unknown_stations_leaves_flags_and_says_nothing(tmp_path):
    # Reboot/deploy mid-outage: leftover valid flag, monitor state stale (or only 1 check in).
    [st] = make_stations(tmp_path)
    write_pause_flag(st.paths.alerts_paused, "azuracast_down", since=100, now=T0 - 60)
    down(st, now=T0 - 300)                      # stale -> unknown
    w, n = make_watch(tmp_path, [st])
    w.tick(T0)
    assert n.get_records() == [] and w.mode is None
    assert flag(st) is not None                 # left alone, still muting
    down(st, now=T0 + 30)                       # monitor catches up: still down
    w.tick(T0 + 30)
    assert w.mode == "azuracast_down" and n.get_records() == []   # adopted, no repost


def test_single_api_blip_does_not_enter_azuracast_down(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st], api=False)
    w.tick(T0)                                  # first failed probe: wait
    assert w.mode is None and n.get_records() == [] and flag(st) is None
    w.api_state["api"] = True
    down(st, now=T0 + 30)
    w.tick(T0 + 30)                             # API answers: stream-only outage, 1 station
    assert w.mode is None and n.get_records() == []
    w.api_state["api"] = False
    down(st, now=T0 + 60)
    w.tick(T0 + 60)                             # a new single failure: still waiting
    assert w.mode is None


def test_two_failed_probes_in_a_row_enter_azuracast_down(tmp_path):
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st], api=False)
    w.tick(T0)
    down(st, now=T0 + 30)
    w.tick(T0 + 30)
    assert w.mode == "azuracast_down"
    assert n.get_records() == [{"type": "staff_message", "content": AZ_DOWN}]


def test_non_dict_status_is_unavailable_not_silent(tmp_path):
    sts = make_stations(tmp_path, ("radiospiral", "pulse"))
    for st in sts:
        down(st)
    w, n = make_watch(tmp_path, sts, api=True, statuses={"radiospiral": ["not", "a", "dict"]})
    w.tick(T0)
    content = n.get_records()[0]["content"]
    assert "`radiospiral`: status unavailable" in content


# --- deferred minors ------------------------------------------------------------

def test_all_down_repeat_rechecks_api_and_switches(tmp_path):
    sts = make_stations(tmp_path, ("radiospiral", "pulse"))
    for st in sts:
        down(st)
    w, n = make_watch(tmp_path, sts, api=True)
    w.tick(T0)
    assert w.mode == "all_stations_down"
    w.api_state["api"] = False
    for st in sts:
        down(st, now=T0 + 900)
    w.tick(T0 + 900)                           # first failed probe at the repeat: wait
    assert w.mode == "all_stations_down"
    for st in sts:
        down(st, now=T0 + 930)
    w.tick(T0 + 930)                           # second in a row: Azuracast itself is down
    assert w.mode == "azuracast_down"
    assert n.get_records()[-1] == {"type": "staff_message", "content": AZ_DOWN}
    assert all(flag(st, T0 + 930)["reason"] == "azuracast_down" for st in sts)


def test_all_down_repeat_single_blip_still_repeats(tmp_path):
    sts = make_stations(tmp_path, ("radiospiral", "pulse"))
    for st in sts:
        down(st)
    w, n = make_watch(tmp_path, sts, api=True)
    w.tick(T0)
    w.api_state["api"] = False
    for st in sts:
        down(st, now=T0 + 900)
    w.tick(T0 + 900)
    w.api_state["api"] = True
    for st in sts:
        down(st, now=T0 + 930)
    w.tick(T0 + 930)
    assert w.mode == "all_stations_down"
    assert n.get_records()[-1]["content"].startswith(ALL_DOWN_HEADER)
    assert len(n.get_records()) == 2           # the entry message + one repeat


def test_failed_flag_clear_does_not_repeat_resume(tmp_path, monkeypatch):
    import outage as outage_mod
    [st] = make_stations(tmp_path)
    down(st)
    w, n = make_watch(tmp_path, [st])
    w.tick(T0 - 30); w.tick(T0)
    monkeypatch.setattr(outage_mod, "clear_pause_flag", lambda path: False)   # unlink keeps failing
    for i in range(1, 5):
        up(st, now=T0 + 30 * i)
        w.tick(T0 + 30 * i)
    resumes = [r for r in n.get_records() if r["type"] == "message"]
    assert resumes == [{"type": "message", "content": RESUME_AZ}]


def test_garbage_reason_adopted_as_azuracast_down(tmp_path):
    [st] = make_stations(tmp_path)
    with open(st.paths.alerts_paused, "w") as f:
        json.dump({"reason": "weird", "since": 100, "expires_at": T0 + 600}, f)
    down(st)
    w, _ = make_watch(tmp_path, [st])
    w.tick(T0)
    assert w.mode == "azuracast_down"


def test_resume_resets_half_counted_probe(tmp_path):
    sts = make_stations(tmp_path, ("radiospiral", "pulse"))
    for st in sts:
        down(st)
    w, n = make_watch(tmp_path, sts, api=True)
    w.tick(T0)
    w.api_state["api"] = False
    for st in sts:
        down(st, now=T0 + 900)
    w.tick(T0 + 900)                           # one failed probe counted
    up(sts[0], now=T0 + 930)
    w.tick(T0 + 930)                           # streams back: resume
    assert w.mode is None
    for st in sts:
        down(st, now=T0 + 960)
    w.tick(T0 + 960)                           # down again, one blip: not Azuracast-down
    assert w.mode is None
