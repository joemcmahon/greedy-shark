import pytest
import os
import time
from unittest.mock import Mock, patch, mock_open, MagicMock
from notifier import FileNotifier
from monitor_stream import (
    MonitorState,
    MonitorContext,
    determine_next_state,
    handle_state_transition,
    handle_no_streamer_silence,
    handle_streamer_active_silence,
    handle_grace_period_silence,
    handle_silence_by_state,
    check_grace_period_active,
    load_auto_suspended_streamers,
    save_auto_suspended_streamers,
    check_and_fix_suspended_file_path,
    add_auto_suspended_streamer,
    remove_auto_suspended_streamer,
    save_monitor_state,
    ensure_state_dir,
    run_check,
    check_required_config,
    parse_bool_env,
    SILENCE_ALERT_LEVEL,
    NO_STREAMER_REPEAT_INTERVAL,
    STREAMER_DETECT_THRESHOLD,
    STREAMER_WARNING_THRESHOLD,
    STREAMER_URGENT_THRESHOLD,
    STREAMER_REPEAT_INTERVAL,
)


def make_ctx(notifier=None, azuracast=None, sample_fn=None, streamers_enabled=True,
             api_check=None):
    """Build a MonitorContext with sensible test defaults."""
    return MonitorContext(
        notifier=notifier or Mock(),
        azuracast=azuracast or Mock(),
        sample_fn=sample_fn or Mock(return_value=None),
        streamers_enabled=streamers_enabled,
        api_check=api_check,
    )


class TestMonitorContext:
    """Test the MonitorContext class."""

    def test_initial_state(self):
        """Test that context initializes with correct defaults."""
        ctx = make_ctx()
        assert ctx.state == MonitorState.NO_STREAMER
        assert ctx.consecutive_silent_checks == 0
        assert ctx.streamer_id is None
        assert ctx.streamer_name is None
        assert ctx.warning_sent is False

    def test_reset_counters(self):
        """Test that reset_counters clears counters and warning flag."""
        ctx = make_ctx()
        ctx.consecutive_silent_checks = 6
        ctx.warning_sent = True

        ctx.reset_counters()

        assert ctx.consecutive_silent_checks == 0
        assert ctx.warning_sent is False

    def test_clear_streamer_info(self):
        """Test that clear_streamer_info removes streamer data."""
        ctx = make_ctx()
        ctx.streamer_id = 123
        ctx.streamer_name = "TestDJ"

        ctx.clear_streamer_info()

        assert ctx.streamer_id is None
        assert ctx.streamer_name is None


class TestDetermineNextState:
    """Test state transition logic."""

    def test_no_transition_when_no_streamer_and_stays_no_streamer(self):
        """No transition when staying in NO_STREAMER state."""
        ctx = make_ctx()
        ctx.state = MonitorState.NO_STREAMER

        result = determine_next_state(ctx, is_streamer_connected=False, grace_period_active=False)

        assert result is None

    def test_transition_from_no_streamer_to_streamer_active(self):
        """Transition when streamer connects without grace period."""
        ctx = make_ctx()
        ctx.state = MonitorState.NO_STREAMER

        result = determine_next_state(ctx, is_streamer_connected=True, grace_period_active=False)

        assert result == MonitorState.STREAMER_ACTIVE

    def test_transition_from_no_streamer_to_grace_period(self):
        """Transition to grace period when streamer connects with active grace period."""
        ctx = make_ctx()
        ctx.state = MonitorState.NO_STREAMER

        result = determine_next_state(ctx, is_streamer_connected=True, grace_period_active=True)

        assert result == MonitorState.GRACE_PERIOD

    def test_transition_from_streamer_active_to_grace_period(self):
        """Transition from active to grace period when grace period activated."""
        ctx = make_ctx()
        ctx.state = MonitorState.STREAMER_ACTIVE

        result = determine_next_state(ctx, is_streamer_connected=True, grace_period_active=True)

        assert result == MonitorState.GRACE_PERIOD

    def test_transition_from_grace_period_to_streamer_active(self):
        """Transition back to active when grace period expires with streamer still connected."""
        ctx = make_ctx()
        ctx.state = MonitorState.GRACE_PERIOD

        result = determine_next_state(ctx, is_streamer_connected=True, grace_period_active=False)

        assert result == MonitorState.STREAMER_ACTIVE

    def test_transition_from_grace_period_to_no_streamer(self):
        """Transition to no streamer when grace period expires and streamer disconnected."""
        ctx = make_ctx()
        ctx.state = MonitorState.GRACE_PERIOD

        result = determine_next_state(ctx, is_streamer_connected=False, grace_period_active=False)

        assert result == MonitorState.NO_STREAMER

    def test_transition_from_streamer_active_to_no_streamer(self):
        """Transition when streamer disconnects."""
        ctx = make_ctx()
        ctx.state = MonitorState.STREAMER_ACTIVE

        result = determine_next_state(ctx, is_streamer_connected=False, grace_period_active=False)

        assert result == MonitorState.NO_STREAMER


class TestHandleStateTransition:
    """Test state transition execution."""

    def test_transition_to_streamer_active_sets_streamer_info(self, tmp_path):
        """Test that transitioning to STREAMER_ACTIVE sets streamer info."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.NO_STREAMER

        handle_state_transition(ctx, MonitorState.STREAMER_ACTIVE, streamer_name="TestDJ", streamer_id=456)

        assert ctx.state == MonitorState.STREAMER_ACTIVE
        assert ctx.streamer_name == "TestDJ"
        assert ctx.streamer_id == 456
        assert ctx.consecutive_silent_checks == 0
        assert ctx.warning_sent is False
        # No message should be sent for this transition
        records = notifier.get_records()
        assert len(records) == 0

    def test_transition_to_grace_period_sends_message(self, tmp_path):
        """Test that entering grace period sends Discord message."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"

        handle_state_transition(ctx, MonitorState.GRACE_PERIOD)

        assert ctx.state == MonitorState.GRACE_PERIOD
        records = notifier.get_records()
        assert len(records) == 1
        assert records[0]["type"] == "message"
        assert "Grace period activated" in records[0]["content"]

    def test_transition_to_no_streamer_clears_info(self, tmp_path):
        """Test that transitioning to NO_STREAMER clears streamer info."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.streamer_id = 789

        handle_state_transition(ctx, MonitorState.NO_STREAMER)

        assert ctx.state == MonitorState.NO_STREAMER
        assert ctx.streamer_name is None
        assert ctx.streamer_id is None


class TestSilenceHandlers:
    """Test silence handling functions."""

    def test_no_streamer_silence_at_threshold(self, tmp_path):
        """Test that alert is sent at 2-minute threshold."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.NO_STREAMER
        ctx.consecutive_silent_checks = SILENCE_ALERT_LEVEL

        handle_no_streamer_silence(ctx)

        records = notifier.get_records()
        assert len(records) == 1
        assert records[0]["type"] == "alert"
        assert "2 minutes" in records[0]["reason"]
        assert ctx.consecutive_silent_checks == SILENCE_ALERT_LEVEL

    def test_no_streamer_silence_repeats_every_check(self, tmp_path):
        """Test that dead air with no streamer keeps alerting every 2 checks after 2 minutes."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.NO_STREAMER
        alerted_at = []

        for check in range(1, 8):
            before = len(notifier.get_records())
            ctx.consecutive_silent_checks = check
            handle_no_streamer_silence(ctx)
            if len(notifier.get_records()) > before:
                alerted_at.append(check)

        assert NO_STREAMER_REPEAT_INTERVAL == 2
        assert alerted_at == [2, 4, 6]

    def test_no_streamer_repeat_reports_duration(self, tmp_path):
        """Test that repeat alerts say how long the dead air has lasted."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.NO_STREAMER
        ctx.consecutive_silent_checks = 6

        handle_no_streamer_silence(ctx)

        assert "6 minutes" in notifier.get_records()[0]["reason"]

    def test_no_streamer_silence_below_threshold(self):
        """Test that no alert is sent below threshold."""
        mock_notifier = Mock()
        ctx = make_ctx(notifier=mock_notifier)
        ctx.state = MonitorState.NO_STREAMER
        ctx.consecutive_silent_checks = SILENCE_ALERT_LEVEL - 1

        handle_no_streamer_silence(ctx)

        mock_notifier.send_alert.assert_not_called()

    def test_streamer_active_warning_at_4_minutes(self, tmp_path):
        """Test that warning is sent at 4-minute threshold."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.consecutive_silent_checks = STREAMER_WARNING_THRESHOLD
        ctx.warning_sent = False

        handle_streamer_active_silence(ctx)

        records = notifier.get_records()
        assert len(records) == 1
        assert records[0]["type"] == "alert"
        assert "Action may be needed soon" in records[0]["reason"]
        assert ctx.warning_sent is True

    def test_streamer_active_warning_only_sent_once(self):
        """Test that warning is only sent once."""
        mock_notifier = Mock()
        ctx = make_ctx(notifier=mock_notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.consecutive_silent_checks = STREAMER_WARNING_THRESHOLD
        ctx.warning_sent = True

        handle_streamer_active_silence(ctx)

        mock_notifier.send_alert.assert_not_called()

    def test_no_auto_suspend_at_suspend_threshold(self, tmp_path):
        """Test that streamer is NOT auto-suspended at the staff-action threshold."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.streamer_id = 123
        ctx.consecutive_silent_checks = STREAMER_URGENT_THRESHOLD

        handle_streamer_active_silence(ctx)

        # State and streamer_id should be unchanged (no suspension)
        assert ctx.state == MonitorState.STREAMER_ACTIVE
        assert ctx.streamer_id == 123

    def test_urgent_alert_sent_at_suspend_threshold(self, tmp_path):
        """Test that an urgent alert is sent at the staff-action threshold."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.streamer_id = 123
        ctx.consecutive_silent_checks = STREAMER_URGENT_THRESHOLD

        handle_streamer_active_silence(ctx)

        records = notifier.get_records()
        assert len(records) == 1
        assert records[0]["type"] == "alert"
        assert "TestDJ" in records[0]["reason"]

    def test_action_alerts_name_the_shark_command_when_id_known(self, tmp_path):
        """Warning and staff-action alerts give the exact !shark command."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.streamer_id = 123
        for checks in (STREAMER_WARNING_THRESHOLD, STREAMER_URGENT_THRESHOLD):
            ctx.consecutive_silent_checks = checks
            handle_streamer_active_silence(ctx)

        records = notifier.get_records()
        assert len(records) == 2
        for record in records:
            assert "`!shark 123`" in record["reason"]

    def test_action_alerts_point_to_streamers_when_id_unknown(self, tmp_path):
        """Without a resolved ID, alerts fall back to the !streamers lookup."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.streamer_id = None
        for checks in (STREAMER_WARNING_THRESHOLD, STREAMER_URGENT_THRESHOLD):
            ctx.consecutive_silent_checks = checks
            handle_streamer_active_silence(ctx)

        records = notifier.get_records()
        assert len(records) == 2
        for record in records:
            assert "`!streamers` then `!shark <id>`" in record["reason"]

    def test_urgent_alert_repeats_every_interval(self, tmp_path):
        """Test that urgent alert repeats every STREAMER_REPEAT_INTERVAL checks."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.streamer_id = 123
        ctx.consecutive_silent_checks = STREAMER_URGENT_THRESHOLD + STREAMER_REPEAT_INTERVAL

        handle_streamer_active_silence(ctx)

        records = notifier.get_records()
        assert len(records) == 1
        assert records[0]["type"] == "alert"
        assert "Staff action required" in records[0]["reason"]

    def test_urgent_alert_not_sent_between_intervals(self):
        """Test that urgent alert is quiet on checks between repeat intervals."""
        mock_notifier = Mock()
        ctx = make_ctx(notifier=mock_notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.consecutive_silent_checks = STREAMER_URGENT_THRESHOLD + 1

        handle_streamer_active_silence(ctx)

        mock_notifier.send_alert.assert_not_called()

    def test_streamer_active_detect_at_2_minutes(self, tmp_path):
        """Test that the first silence alert goes out at the detect threshold."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.consecutive_silent_checks = STREAMER_DETECT_THRESHOLD

        handle_streamer_active_silence(ctx)

        records = notifier.get_records()
        assert len(records) == 1
        assert "TestDJ" in records[0]["reason"]
        assert "2 minutes" in records[0]["reason"]

    def test_streamer_active_escalation_schedule(self, tmp_path):
        """Test the full detect/warn/imperative cadence across consecutive checks."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        alerted_at = []

        for check in range(1, 11):
            before = len(notifier.get_records())
            ctx.consecutive_silent_checks = check
            handle_streamer_active_silence(ctx)
            if len(notifier.get_records()) > before:
                alerted_at.append(check)

        assert alerted_at == [2, 4, 6, 8, 10]



class TestRunCheck:
    """Test a single pass of the monitor loop."""

    def make_silent_ctx(self, notifier, wav_bytes):
        azuracast = Mock()
        azuracast.check_streamer_connected.return_value = (True, "TestDJ", 123)
        ctx = make_ctx(notifier=notifier, azuracast=azuracast,
                       sample_fn=Mock(return_value=wav_bytes))
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"
        ctx.streamer_id = 123
        return ctx

    @patch('monitor_stream.save_monitor_state')
    @patch('monitor_stream.check_grace_period_active', return_value=False)
    @patch('monitor_stream.analyze_audio')
    def test_silent_checks_only_alert_on_schedule(self, mock_analyze, _grace, _save, tmp_path):
        """Test that per-check silence does not emit its own alert ahead of the schedule."""
        mock_analyze.return_value = (False, {"reason": "Stream is completely silent (zero amplitude)",
                                             "rms": 0.0, "variance": 0.0})
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = self.make_silent_ctx(notifier, b"wav")

        run_check(ctx)
        assert notifier.get_records() == []

        run_check(ctx)
        records = notifier.get_records()
        assert len(records) == 1
        assert "TestDJ" in records[0]["reason"]

    @patch('monitor_stream.save_monitor_state')
    @patch('monitor_stream.check_grace_period_active', return_value=False)
    def test_failed_samples_count_as_silence(self, _grace, _save, tmp_path):
        """Test that failed audio fetches advance the silence counter."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = self.make_silent_ctx(notifier, None)

        run_check(ctx)
        run_check(ctx)

        assert ctx.consecutive_silent_checks == 2
        assert len(notifier.get_records()) == 1


class TestHandleSilenceByState:
    """Test the silence handler router."""

    @patch('monitor_stream.handle_no_streamer_silence')
    def test_routes_to_no_streamer_handler(self, mock_handler):
        """Test that NO_STREAMER state routes correctly."""
        ctx = make_ctx()
        ctx.state = MonitorState.NO_STREAMER

        handle_silence_by_state(ctx)

        mock_handler.assert_called_once_with(ctx)

    @patch('monitor_stream.handle_streamer_active_silence')
    def test_routes_to_streamer_active_handler(self, mock_handler):
        """Test that STREAMER_ACTIVE state routes correctly."""
        ctx = make_ctx()
        ctx.state = MonitorState.STREAMER_ACTIVE

        handle_silence_by_state(ctx)

        mock_handler.assert_called_once_with(ctx)

    @patch('monitor_stream.handle_grace_period_silence')
    def test_routes_to_grace_period_handler(self, mock_handler):
        """Test that GRACE_PERIOD state routes correctly."""
        ctx = make_ctx()
        ctx.state = MonitorState.GRACE_PERIOD

        handle_silence_by_state(ctx)

        mock_handler.assert_called_once_with(ctx)


class TestGracePeriod:
    """Test grace period file handling."""

    @patch('os.path.exists')
    def test_grace_period_not_active_when_file_missing(self, mock_exists):
        """Test that grace period is not active when file doesn't exist."""
        mock_exists.return_value = False

        result = check_grace_period_active()

        assert result is False

    @patch('builtins.open', new_callable=mock_open, read_data='9999999999.0')
    @patch('os.path.exists')
    @patch('time.time')
    def test_grace_period_active_when_not_expired(self, mock_time, mock_exists, mock_file):
        """Test that grace period is active when timestamp is in future."""
        mock_exists.return_value = True
        mock_time.return_value = 1000.0

        result = check_grace_period_active()

        assert result is True

    @patch('builtins.open', new_callable=mock_open, read_data='100.0')
    @patch('os.path.exists')
    @patch('os.remove')
    @patch('time.time')
    def test_grace_period_expired_file_removed(self, mock_time, mock_remove, mock_exists, mock_file):
        """Test that expired grace period file is cleaned up."""
        mock_exists.return_value = True
        mock_time.return_value = 9999999999.0

        result = check_grace_period_active()

        assert result is False
        mock_remove.assert_called_once()

    @patch('builtins.open', new_callable=mock_open, read_data='')
    @patch('os.path.exists')
    def test_grace_period_not_active_when_file_empty(self, mock_exists, mock_file):
        """Test that empty grace period file is treated as inactive."""
        mock_exists.return_value = True

        result = check_grace_period_active()

        assert result is False


class TestStateTransitionScenarios:
    """Integration-style tests for common state transition scenarios."""

    def test_full_streamer_lifecycle(self, tmp_path):
        """Test complete streamer connection -> disconnection cycle."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)

        # Initial state
        assert ctx.state == MonitorState.NO_STREAMER

        # Streamer connects
        new_state = determine_next_state(ctx, is_streamer_connected=True, grace_period_active=False)
        handle_state_transition(ctx, new_state, streamer_name="TestDJ", streamer_id=123)
        assert ctx.state == MonitorState.STREAMER_ACTIVE
        assert ctx.streamer_name == "TestDJ"

        # Streamer disconnects
        new_state = determine_next_state(ctx, is_streamer_connected=False, grace_period_active=False)
        handle_state_transition(ctx, new_state)
        assert ctx.state == MonitorState.NO_STREAMER
        assert ctx.streamer_name is None

    def test_grace_period_activation_and_expiration(self, tmp_path):
        """Test grace period activation and expiration."""
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier)
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name = "TestDJ"

        # Grace period activated
        new_state = determine_next_state(ctx, is_streamer_connected=True, grace_period_active=True)
        handle_state_transition(ctx, new_state)
        assert ctx.state == MonitorState.GRACE_PERIOD

        # Grace period expires, streamer still connected
        new_state = determine_next_state(ctx, is_streamer_connected=True, grace_period_active=False)
        handle_state_transition(ctx, new_state)
        assert ctx.state == MonitorState.STREAMER_ACTIVE


# ---------------------------------------------------------------------------
# load/save_auto_suspended_streamers — persistence guard tests
# ---------------------------------------------------------------------------

class TestAutoSuspendedPersistence:
    def test_load_returns_empty_when_file_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(tmp_path / "suspended.json"))
        assert load_auto_suspended_streamers() == {}

    def test_load_returns_data_from_file(self, tmp_path, monkeypatch):
        f = tmp_path / "suspended.json"
        f.write_text('{"42": {"name": "TestDJ", "suspended_at": "2026-01-01T00:00:00", "reason": "test"}}')
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(f))
        result = load_auto_suspended_streamers()
        assert result["42"]["name"] == "TestDJ"

    def test_load_raises_if_path_is_directory(self, tmp_path, monkeypatch):
        d = tmp_path / "suspended.json"
        d.mkdir()
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(d))
        with pytest.raises(RuntimeError, match="is a directory"):
            load_auto_suspended_streamers()

    def test_save_raises_if_path_is_directory(self, tmp_path, monkeypatch):
        d = tmp_path / "suspended.json"
        d.mkdir()
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(d))
        with pytest.raises(RuntimeError, match="is a directory"):
            save_auto_suspended_streamers({"42": {"name": "TestDJ"}})


# ---------------------------------------------------------------------------
# check_and_fix_suspended_file_path — startup guard
# ---------------------------------------------------------------------------

class TestCheckAndFixSuspendedFilePath:
    def test_no_op_when_path_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(tmp_path / "suspended.json"))
        check_and_fix_suspended_file_path()  # must not raise or crash

    def test_no_op_when_path_is_file(self, tmp_path, monkeypatch):
        f = tmp_path / "suspended.json"
        f.write_text("{}")
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(f))
        check_and_fix_suspended_file_path()
        assert f.exists()

    def test_removes_rogue_directory(self, tmp_path, monkeypatch):
        d = tmp_path / "suspended.json"
        d.mkdir()
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(d))
        check_and_fix_suspended_file_path()
        assert not d.exists()

    def test_logs_warning_when_removing_directory(self, tmp_path, monkeypatch, caplog):
        import logging
        d = tmp_path / "suspended.json"
        d.mkdir()
        monkeypatch.setattr("monitor_stream.AUTO_SUSPENDED_FILE", str(d))
        with caplog.at_level(logging.WARNING):
            check_and_fix_suspended_file_path()
        assert any("directory" in r.message.lower() for r in caplog.records)


# --- Station name, streamer-less monitors, required config ---

@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_streamerless_monitor_never_polls_azuracast(_grace, _save):
    azuracast = Mock()
    ctx = make_ctx(azuracast=azuracast, sample_fn=Mock(return_value=None),
                   streamers_enabled=False)
    run_check(ctx)
    azuracast.check_streamer_connected.assert_not_called()
    assert ctx.state == MonitorState.NO_STREAMER
    assert ctx.consecutive_silent_checks == 1


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_streamers_enabled_defaults_true(_grace, _save):
    azuracast = Mock()
    azuracast.check_streamer_connected.return_value = (False, None, None)
    ctx = MonitorContext(notifier=Mock(), azuracast=azuracast,
                         sample_fn=Mock(return_value=None))
    assert ctx.streamers_enabled is True
    run_check(ctx)
    azuracast.check_streamer_connected.assert_called_once()


def test_check_required_config_exits_without_webhook():
    for missing in ("", None):
        with pytest.raises(SystemExit) as exc:
            check_required_config(missing)
        assert exc.value.code == 1
    assert check_required_config("https://x") is None


def test_check_required_config_rejects_whitespace_webhook():
    with pytest.raises(SystemExit) as exc:
        check_required_config("   \n")
    assert exc.value.code == 1


@pytest.mark.parametrize("value,expected", [
    (None, True), ("", True), ("true", True), ("1", True), ("yes", True),
    ("false", False), ("FALSE", False), (" False ", False),
    ("0", False), ("no", False), ("No", False),
    ("off", True),  # only false/0/no disable, as before
])
def test_parse_bool_env(value, expected):
    assert parse_bool_env(value) is expected


def test_parse_bool_env_default_applies_to_none_only():
    assert parse_bool_env(None, default=False) is False
    assert parse_bool_env("true", default=False) is True

# --- Per-station state paths ---

def test_state_functions_use_explicit_path(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    a_file = str(a / ".auto_suspended_streamers")
    b_file = str(b / ".auto_suspended_streamers")

    add_auto_suspended_streamer(1, "DJ", reason="r", path=a_file)

    assert "1" in load_auto_suspended_streamers(path=a_file)
    assert load_auto_suspended_streamers(path=b_file) == {}

    remove_auto_suspended_streamer(1, path=a_file)
    assert load_auto_suspended_streamers(path=a_file) == {}


def test_grace_period_checked_per_path(tmp_path):
    a = tmp_path / ".grace_a"
    b = tmp_path / ".grace_b"
    a.write_text(str(time.time() + 600))

    assert check_grace_period_active(path=str(a)) is True
    assert check_grace_period_active(path=str(b)) is False


def test_expired_grace_file_removed_at_given_path(tmp_path):
    a = tmp_path / ".grace_a"
    a.write_text(str(time.time() - 600))

    assert check_grace_period_active(path=str(a)) is False
    assert not a.exists()


def test_save_monitor_state_writes_given_path(tmp_path):
    import json
    p = tmp_path / ".monitor_state"
    save_monitor_state(make_ctx(), path=str(p))
    assert "state" in json.loads(p.read_text())


def test_ensure_state_dir_creates_missing_dir(tmp_path):
    d = tmp_path / "x" / "y"
    ensure_state_dir(str(d))
    assert d.is_dir()
    ensure_state_dir(str(d))


def test_default_state_paths_are_todays_files():
    from station import state_paths
    sp = state_paths(".")
    assert os.path.basename(sp.grace) == ".grace_period_until"
    assert os.path.basename(sp.suspended) == ".auto_suspended_streamers"
    assert os.path.basename(sp.monitor_state) == ".monitor_state"


class TestGraceWithNoStreamer:
    """Grace periods must silence alerts even when no streamer is connected."""

    def test_no_streamer_with_grace_goes_to_grace_period(self):
        ctx = make_ctx()
        ctx.state = MonitorState.NO_STREAMER
        assert determine_next_state(ctx, False, True) == MonitorState.GRACE_PERIOD

    def test_grace_period_stays_when_streamer_absent_and_grace_active(self):
        ctx = make_ctx()
        ctx.state = MonitorState.GRACE_PERIOD
        assert determine_next_state(ctx, False, True) is None

    @patch('monitor_stream.save_monitor_state')
    @patch('monitor_stream.check_grace_period_active', return_value=True)
    def test_grace_silences_alerts_with_no_streamer(self, _grace, _save, tmp_path):
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier, sample_fn=Mock(return_value=None),
                       streamers_enabled=False)
        ctx.state = MonitorState.NO_STREAMER

        for _ in range(4):
            run_check(ctx)

        records = notifier.get_records()
        assert len(records) == 1
        assert records[0]["type"] == "message"
        assert "Grace period activated" in records[0]["content"]
        assert not [r for r in records if r["type"] == "alert"]
        assert ctx.state == MonitorState.GRACE_PERIOD

    def test_grace_expiry_resumes_alerts_with_no_streamer(self, tmp_path):
        notifier = FileNotifier(tmp_path / "out.jsonl")
        ctx = make_ctx(notifier=notifier, sample_fn=Mock(return_value=None),
                       streamers_enabled=False)
        ctx.state = MonitorState.NO_STREAMER

        with patch('monitor_stream.save_monitor_state'), \
                patch('monitor_stream.check_grace_period_active', return_value=True):
            for _ in range(4):
                run_check(ctx)

        with patch('monitor_stream.save_monitor_state'), \
                patch('monitor_stream.check_grace_period_active', return_value=False):
            run_check(ctx)
            records = notifier.get_records()
            assert len(records) == 2
            assert "Grace period expired" in records[1]["content"]
            assert ctx.state == MonitorState.NO_STREAMER

            for _ in range(SILENCE_ALERT_LEVEL - 1):
                run_check(ctx)

        alerts = [r for r in notifier.get_records() if r["type"] == "alert"]
        assert len(alerts) == 1
        assert "No streamer connected" in alerts[0]["reason"]

    def test_streamer_connecting_during_grace_is_recorded_on_expiry(self):
        ctx = make_ctx()
        ctx.state = MonitorState.GRACE_PERIOD
        handle_state_transition(ctx, MonitorState.STREAMER_ACTIVE, "DJ", 5)
        assert ctx.streamer_name == "DJ"
        assert ctx.streamer_id == 5


class TestGraceHandover:
    """Streamer identity must follow the live poll while a grace period runs."""

    def test_handover_during_grace_names_new_streamer(self, tmp_path):
        notifier = FileNotifier(tmp_path / "out.jsonl")
        azuracast = Mock()
        ctx = make_ctx(notifier=notifier, azuracast=azuracast,
                       sample_fn=Mock(return_value=None))
        ctx.state = MonitorState.STREAMER_ACTIVE
        ctx.streamer_name, ctx.streamer_id = "A", 11

        def run(grace, poll):
            azuracast.check_streamer_connected.return_value = poll
            with patch('monitor_stream.save_monitor_state'), \
                    patch('monitor_stream.check_grace_period_active', return_value=grace):
                run_check(ctx)

        run(True, (True, "A", 11))          # ACTIVE -> GRACE
        assert ctx.state == MonitorState.GRACE_PERIOD
        run(True, (False, None, None))      # A leaves
        assert (ctx.streamer_name, ctx.streamer_id) == (None, None)
        run(True, (True, "B", 22))          # B connects
        assert (ctx.streamer_name, ctx.streamer_id) == ("B", 22)
        run(False, (True, "B", 22))         # grace expires

        assert ctx.state == MonitorState.STREAMER_ACTIVE
        assert (ctx.streamer_name, ctx.streamer_id) == ("B", 22)
        contents = [r.get("content", "") for r in notifier.get_records()]
        assert any("Grace period activated for 'A'" in c for c in contents)
        assert any("Grace period expired for 'B'" in c for c in contents)
        assert not any("expired for 'A'" in c for c in contents)

        for _ in range(STREAMER_WARNING_THRESHOLD):
            run(False, (True, "B", 22))
        alerts = [r for r in notifier.get_records() if r["type"] == "alert"]
        assert alerts
        assert all("'A'" not in r["reason"] and "11" not in r["reason"] for r in alerts)
        assert any("`!shark 22`" in r["reason"] for r in alerts)

    def test_expiry_always_takes_live_identity(self):
        ctx = make_ctx()
        ctx.state = MonitorState.GRACE_PERIOD
        ctx.streamer_name, ctx.streamer_id = "A", 1
        handle_state_transition(ctx, MonitorState.STREAMER_ACTIVE, "B", 2)
        assert (ctx.streamer_name, ctx.streamer_id) == ("B", 2)


if __name__ == '__main__':
    pytest.main([__file__, '-v'])



# --- reachability and the Azuracast-down hold ---------------------------------

import json as _json

SILENT = (False, {"reason": "Stream is completely silent (zero amplitude)", "rms": 0.0, "variance": 0.0})


def _alerts_after_each_check(ctx, notifier, n):
    """Run n checks; return the number of alert records after each one."""
    counts = []
    for _ in range(n):
        run_check(ctx)
        counts.append(len(notifier.get_records()))
    return counts


@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_unreachable_counts_and_state_file(_grace, tmp_path):
    state = tmp_path / ".monitor_state"
    sample = Mock(side_effect=[None, None, b"wav"])
    ctx = make_ctx(notifier=FileNotifier(tmp_path / "o"), sample_fn=sample, streamers_enabled=False)
    with patch('monitor_stream.MONITOR_STATE_FILE', str(state)), \
         patch('monitor_stream.analyze_audio', return_value=(True, None)):
        run_check(ctx); run_check(ctx)
        assert ctx.consecutive_unreachable_checks == 2 and ctx.stream_reachable is False
        saved = _json.loads(state.read_text())
        assert saved["consecutive_unreachable_checks"] == 2 and saved["stream_reachable"] is False
        run_check(ctx)
        assert ctx.consecutive_unreachable_checks == 0 and ctx.stream_reachable is True
        assert _json.loads(state.read_text())["stream_reachable"] is True


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_api_up_alerts_on_todays_schedule(_grace, _save, tmp_path):
    n = FileNotifier(tmp_path / "o")
    ctx = make_ctx(notifier=n, sample_fn=Mock(return_value=None), streamers_enabled=False,
                   api_check=lambda: True)
    assert _alerts_after_each_check(ctx, n, 4) == [0, 1, 1, 2]


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_api_down_holds_one_check(_grace, _save, tmp_path):
    n = FileNotifier(tmp_path / "o")
    ctx = make_ctx(notifier=n, sample_fn=Mock(return_value=None), streamers_enabled=False,
                   api_check=lambda: False)
    assert _alerts_after_each_check(ctx, n, 5) == [0, 0, 1, 1, 2]
    assert "Stream silent for 3 minutes" in n.get_records()[0]["reason"]


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_api_probe_error_holds(_grace, _save, tmp_path):
    def boom():
        raise RuntimeError("dns failure")
    n = FileNotifier(tmp_path / "o")
    ctx = make_ctx(notifier=n, sample_fn=Mock(return_value=None), streamers_enabled=False,
                   api_check=boom)
    assert _alerts_after_each_check(ctx, n, 3) == [0, 0, 1]


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_api_probed_once_per_run(_grace, _save, tmp_path):
    api = Mock(return_value=False)
    ctx = make_ctx(notifier=FileNotifier(tmp_path / "o"), sample_fn=Mock(return_value=None),
                   streamers_enabled=False, api_check=api)
    for _ in range(6):
        run_check(ctx)
    api.assert_called_once()


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
@patch('monitor_stream.analyze_audio', return_value=SILENT)
def test_silent_but_reachable_never_probes(_an, _grace, _save, tmp_path):
    api = Mock(return_value=False)
    n = FileNotifier(tmp_path / "o")
    ctx = make_ctx(notifier=n, sample_fn=Mock(return_value=b"wav"), streamers_enabled=False,
                   api_check=api)
    assert _alerts_after_each_check(ctx, n, 2) == [0, 1]
    api.assert_not_called()


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
@patch('monitor_stream.analyze_audio', return_value=SILENT)
def test_mixed_run_uses_todays_schedule(_an, _grace, _save, tmp_path):
    api = Mock(return_value=False)
    n = FileNotifier(tmp_path / "o")
    ctx = make_ctx(notifier=n, sample_fn=Mock(side_effect=[b"wav", None]), streamers_enabled=False,
                   api_check=api)
    assert _alerts_after_each_check(ctx, n, 2) == [0, 1]
    api.assert_not_called()


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_no_api_check_means_no_hold(_grace, _save, tmp_path):
    n = FileNotifier(tmp_path / "o")
    ctx = make_ctx(notifier=n, sample_fn=Mock(return_value=None), streamers_enabled=False)
    assert _alerts_after_each_check(ctx, n, 2) == [0, 1]


@patch('monitor_stream.save_monitor_state')
@patch('monitor_stream.check_grace_period_active', return_value=False)
def test_hold_resets_after_audio_returns(_grace, _save, tmp_path):
    n = FileNotifier(tmp_path / "o")
    api = Mock(return_value=False)
    with patch('monitor_stream.analyze_audio', return_value=(True, None)):
        ctx = make_ctx(notifier=n, sample_fn=Mock(side_effect=[None, None, None, b"wav", None, None]),
                       streamers_enabled=False, api_check=api)
        _alerts_after_each_check(ctx, n, 4)      # held run, then audio is back
        assert ctx.alert_offset == 0 and ctx.offset_decided is False
        _alerts_after_each_check(ctx, n, 2)      # a new run probes again
    assert api.call_count == 2
