import time

from heartbeat import HeartbeatWatch, heartbeat_mtime, touch_heartbeat


def test_touch_then_mtime(tmp_path):
    p = tmp_path / "hb"
    touch_heartbeat(str(p))
    assert abs(heartbeat_mtime(str(p)) - time.time()) < 5


def test_mtime_missing_is_none(tmp_path):
    assert heartbeat_mtime(str(tmp_path / "nope")) is None


def test_touch_unwritable_does_not_raise(tmp_path):
    touch_heartbeat(str(tmp_path / "no" / "such" / "dir" / "hb"))


def test_fresh_never_alarms():
    w = HeartbeatWatch(started_at=0)
    assert w.check(now=1000, mtime=900) is False


def test_missing_within_startup_grace_is_quiet():
    w = HeartbeatWatch(started_at=0)
    assert w.check(now=299, mtime=None) is False


def test_stale_alarms_once_per_episode():
    w = HeartbeatWatch(started_at=0)
    assert w.check(now=1000, mtime=600) is True     # 400 s old
    assert w.check(now=1120, mtime=600) is False    # still stale: no repeat
    assert w.check(now=1240, mtime=1200) is False   # fresh again
    assert w.check(now=1600, mtime=1200) is True    # new episode
