import pytest
import requests
from unittest.mock import patch, Mock
from notifier import FileNotifier, DiscordNotifier, PausableNotifier
from pause_flag import write_pause_flag
import time


def test_file_notifier_send_message(tmp_path):
    n = FileNotifier(tmp_path / "out.jsonl")
    n.send_message("Greedy Shark is active")
    records = n.get_records()
    assert records == [{"type": "message", "content": "Greedy Shark is active"}]


def test_file_notifier_send_alert_minimal(tmp_path):
    n = FileNotifier(tmp_path / "out.jsonl")
    n.send_alert("Stream silent for 2 minutes")
    records = n.get_records()
    assert len(records) == 1
    assert records[0]["type"] == "alert"
    assert records[0]["reason"] == "Stream silent for 2 minutes"
    assert records[0]["rms"] is None
    assert records[0]["variance"] is None
    assert records[0]["stderr"] == ""


def test_file_notifier_send_alert_with_rms(tmp_path):
    n = FileNotifier(tmp_path / "out.jsonl")
    n.send_alert("Silent", rms=0.0, variance=0.0)
    records = n.get_records()
    assert records[0]["rms"] == 0.0
    assert records[0]["variance"] == 0.0


def test_file_notifier_no_cooldown(tmp_path):
    n = FileNotifier(tmp_path / "out.jsonl")
    n.send_alert("first alert")
    n.send_alert("second alert")
    records = n.get_records()
    assert len(records) == 2


def test_file_notifier_multiple_types(tmp_path):
    n = FileNotifier(tmp_path / "out.jsonl")
    n.send_message("hello")
    n.send_alert("problem")
    records = n.get_records()
    assert records[0]["type"] == "message"
    assert records[1]["type"] == "alert"


def test_file_notifier_empty_returns_empty_list(tmp_path):
    n = FileNotifier(tmp_path / "out.jsonl")
    assert n.get_records() == []



@patch("notifier.requests.post")
def test_discord_notifier_sends_every_alert(mock_post):
    """Alert pacing is the monitor's job; the notifier must never drop an alert."""
    mock_post.return_value = Mock(status_code=204)
    n = DiscordNotifier("http://hook", "42")
    n.send_alert("first")
    n.send_alert("second")
    n.send_alert("third")
    assert mock_post.call_count == 3


def _posted_content(notifier, method, *args):
    with patch("notifier.requests.post", return_value=Mock(status_code=204)) as post:
        getattr(notifier, method)(*args)
    return post.call_args.kwargs["json"]["content"]


def test_message_prefixed_with_station_name():
    n = DiscordNotifier("u", "1", station_name="pulse")
    assert _posted_content(n, "send_message", "Greedy Shark is active") == \
        "\U0001F988 **[pulse] Greedy Shark is active**"


def test_alert_prefixed_with_station_name():
    n = DiscordNotifier("u", "1", station_name="pulse")
    content = _posted_content(n, "send_alert", "silent")
    assert "**[pulse] Stream issue detected**" in content
    assert content.startswith("<@&1>")


def test_no_station_name_is_unchanged():
    n = DiscordNotifier("u", "1")
    assert _posted_content(n, "send_message", "Greedy Shark is active") == \
        "\U0001F988 **Greedy Shark is active**"


@pytest.mark.parametrize("method,args", [("send_message", ("hi",)), ("send_alert", ("x",)),
                                         ("send_staff_message", ("hi",))])
def test_every_post_has_timeout(method, args):
    with patch("notifier.requests.post", return_value=Mock(status_code=204)) as post:
        getattr(DiscordNotifier("u", "1"), method)(*args)
    assert post.call_args.kwargs["timeout"] == 10


def test_staff_message_pings_role():
    with patch("notifier.requests.post", return_value=Mock(status_code=204)) as post:
        DiscordNotifier("u", "42").send_staff_message("The Shark has crashed 5 times")
    payload = post.call_args.kwargs["json"]
    assert payload["content"].startswith("<@&42>")
    assert "The Shark has crashed 5 times" in payload["content"]
    assert payload["allowed_mentions"] == {"roles": ["42"]}


def test_staff_message_post_error_is_swallowed():
    with patch("notifier.requests.post", side_effect=requests.Timeout("t")):
        DiscordNotifier("u", "1").send_staff_message("x")   # must not raise


def test_file_notifier_staff_message(tmp_path):
    n = FileNotifier(tmp_path / "out.jsonl")
    n.send_staff_message("hi")
    assert n.get_records() == [{"type": "staff_message", "content": "hi"}]


@pytest.mark.parametrize("status,expected", [(204, True), (200, True), (500, False), (429, False)])
def test_staff_message_reports_delivery(status, expected):
    with patch("notifier.requests.post", return_value=Mock(status_code=status, text="")):
        assert DiscordNotifier("u", "1").send_staff_message("x") is expected


def test_staff_message_exception_reports_not_delivered():
    with patch("notifier.requests.post", side_effect=requests.ConnectionError("down")):
        assert DiscordNotifier("u", "1").send_staff_message("x") is False


def test_file_notifier_staff_message_reports_delivered(tmp_path):
    assert FileNotifier(tmp_path / "o.jsonl").send_staff_message("x") is True


@pytest.mark.parametrize("status,expected", [(204, True), (200, True), (500, False)])
def test_send_message_reports_delivery(status, expected):
    with patch("notifier.requests.post", return_value=Mock(status_code=status, text="")):
        assert DiscordNotifier("u", "1").send_message("x") is expected


def test_send_message_exception_not_delivered():
    with patch("notifier.requests.post", side_effect=requests.ConnectionError("d")):
        assert DiscordNotifier("u", "1").send_message("x") is False


def test_file_notifier_send_message_delivered(tmp_path):
    assert FileNotifier(tmp_path / "o").send_message("x") is True



def test_paused_notifier_drops_everything(tmp_path):
    flag = str(tmp_path / ".alerts_paused")
    write_pause_flag(flag, "azuracast_down", 0, time.time())
    inner = FileNotifier(tmp_path / "o")
    n = PausableNotifier(inner, flag)
    assert n.send_alert("x") is False and n.send_message("y") is False and n.send_staff_message("z") is False
    assert inner.get_records() == []


def test_unpaused_notifier_delegates(tmp_path):
    inner = FileNotifier(tmp_path / "o")
    n = PausableNotifier(inner, str(tmp_path / ".alerts_paused"))
    assert n.send_alert("x") is True and n.send_message("y") is True and n.send_staff_message("z") is True
    assert [r["type"] for r in inner.get_records()] == ["alert", "message", "staff_message"]


def test_expired_flag_does_not_pause(tmp_path):
    flag = str(tmp_path / ".alerts_paused")
    write_pause_flag(flag, "azuracast_down", 0, time.time() - 5000)
    inner = FileNotifier(tmp_path / "o")
    assert PausableNotifier(inner, flag).send_alert("x") is True


@pytest.mark.parametrize("method,args", [("send_alert", ("x",)), ("send_staff_message", ("x",))])
def test_empty_staff_role_sends_without_ping(method, args):
    with patch("notifier.requests.post", return_value=Mock(status_code=204)) as post:
        getattr(DiscordNotifier("u", ""), method)(*args)
    payload = post.call_args.kwargs["json"]
    assert "<@&" not in payload["content"]
    assert payload["allowed_mentions"] == {"parse": []}
