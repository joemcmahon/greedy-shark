from unittest.mock import MagicMock, patch

from azuracast_client import AzuracastClient

# Shapes taken from a real Azuracast instance: the now-playing "live" block
# carries the streamer's name but no ID; the streamers list carries both.
LIVE = {"is_live": True, "streamer_name": "Cypress Rosewood",
        "broadcast_start": 1792717205, "art": "https://example.com/art.jpg"}
NOT_LIVE = {"is_live": False, "streamer_name": "", "broadcast_start": None, "art": None}
STREAMERS = [
    {"id": 3, "streamer_username": "tony", "display_name": "Tony", "is_active": True},
    {"id": 15, "streamer_username": "cypress_rosewood", "display_name": "Cypress Rosewood",
     "is_active": True},
    {"id": 22, "streamer_username": "nodisplay", "display_name": "", "is_active": True},
]


def response(status, body):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = body
    return resp


def fake_get(live, streamers=STREAMERS, streamers_status=200):
    def get(url, **kwargs):
        if "/nowplaying/" in url:
            return response(200, {"live": live})
        if url.endswith("/streamers"):
            return response(streamers_status, streamers)
        raise AssertionError(f"unexpected URL {url}")
    return get


def client():
    return AzuracastClient("https://azuracast.example.com", "key", "my_station")


class TestCheckStreamerConnected:
    def test_resolves_live_streamer_id_from_display_name(self):
        with patch("azuracast_client.requests.get", side_effect=fake_get(LIVE)):
            assert client().check_streamer_connected() == (True, "Cypress Rosewood", 15)

    def test_falls_back_to_username_when_display_name_is_empty(self):
        live = dict(LIVE, streamer_name="nodisplay")
        with patch("azuracast_client.requests.get", side_effect=fake_get(live)):
            assert client().check_streamer_connected() == (True, "nodisplay", 22)

    def test_match_is_case_and_whitespace_insensitive(self):
        live = dict(LIVE, streamer_name=" cypress rosewood ")
        with patch("azuracast_client.requests.get", side_effect=fake_get(live)):
            assert client().check_streamer_connected()[2] == 15

    def test_unknown_name_gives_no_id(self):
        live = dict(LIVE, streamer_name="Somebody Else")
        with patch("azuracast_client.requests.get", side_effect=fake_get(live)):
            assert client().check_streamer_connected() == (True, "Somebody Else", None)

    def test_ambiguous_name_gives_no_id(self):
        dupes = STREAMERS + [{"id": 99, "streamer_username": "cr2",
                              "display_name": "Cypress Rosewood", "is_active": True}]
        with patch("azuracast_client.requests.get", side_effect=fake_get(LIVE, dupes)):
            assert client().check_streamer_connected() == (True, "Cypress Rosewood", None)

    def test_streamer_list_failure_still_reports_live(self):
        with patch("azuracast_client.requests.get",
                   side_effect=fake_get(LIVE, streamers_status=500)):
            assert client().check_streamer_connected() == (True, "Cypress Rosewood", None)

    def test_not_live_skips_streamer_lookup(self):
        get = MagicMock(side_effect=fake_get(NOT_LIVE))
        with patch("azuracast_client.requests.get", get):
            assert client().check_streamer_connected() == (False, "", None)
        assert get.call_count == 1


class TestSuspendAndDisconnect:
    """Checks the actual requests: a wrong URL only shows up as a 404 in production."""

    def test_disconnect_posts_to_backend_disconnect(self):
        with patch("azuracast_client.requests.post", return_value=response(200, {})) as post:
            assert client().disconnect_streamer() is True
        post.assert_called_once()
        assert post.call_args.args == (
            "https://azuracast.example.com/api/station/my_station/backend/disconnect",)
        assert post.call_args.kwargs["headers"] == {"X-API-Key": "key"}

    def test_disconnect_reports_permission_error(self):
        with patch("azuracast_client.requests.post", return_value=response(403, {})):
            assert client().disconnect_streamer() is False

    def test_suspend_clears_scheduled_reactivation(self):
        with patch("azuracast_client.requests.put", return_value=response(200, {})) as put:
            assert client().suspend_streamer(15) is True
        assert put.call_args.args == (
            "https://azuracast.example.com/api/station/my_station/streamer/15",)
        assert put.call_args.kwargs["json"] == {"is_active": False, "reactivate_at": None}


# --- status helpers -----------------------------------------------------------

import pytest
import requests
from unittest.mock import Mock


def test_station_status_ok():
    resp = Mock(status_code=200, json=lambda: {"backend_running": True, "frontend_running": False})
    with patch("azuracast_client.requests.get", return_value=resp) as get:
        assert AzuracastClient("http://az", "k", "radiospiral").station_status() == {"backend_running": True, "frontend_running": False}
    assert get.call_args.args[0] == "http://az/api/station/radiospiral/status"
    assert get.call_args.kwargs["timeout"] == 10
    assert get.call_args.kwargs["headers"] == {"X-API-Key": "k"}


@pytest.mark.parametrize("side_effect,status", [(None, 500), (requests.Timeout("t"), None)])
def test_station_status_failure_is_none(side_effect, status):
    resp = Mock(status_code=status, text="err")
    with patch("azuracast_client.requests.get", return_value=resp, side_effect=side_effect):
        assert AzuracastClient("http://az", "k", "radiospiral").station_status() is None


def test_azuracast_up_lives_in_client():
    from azuracast_client import azuracast_up
    ok = Mock(status_code=200, json=lambda: {"online": True})
    assert azuracast_up("http://az", get=lambda *a, **k: ok) is True
