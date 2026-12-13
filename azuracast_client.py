from __future__ import annotations
import logging
import requests

HTTP_TIMEOUT = 10  # seconds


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


class AzuracastClient:
    def __init__(self, base_url: str, api_key: str, station_id: str) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.station_id = station_id
        self._headers = {"X-API-Key": api_key}

    def _configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.station_id)

    def station_status(self) -> dict | None:
        """This station's /status (backend_running, frontend_running, ...), or None."""
        try:
            url = f"{self.base_url}/api/station/{self.station_id}/status"
            resp = requests.get(url, headers=self._headers, timeout=HTTP_TIMEOUT)
            if resp.status_code != 200:
                logging.error("Azuracast station status error: %s", resp.status_code)
                return None
            return resp.json()
        except Exception as e:
            logging.error("Error fetching station status: %s", e)
            return None

    def check_streamer_connected(self) -> tuple[bool, str | None, int | None]:
        if not self._configured():
            logging.warning("Azuracast API not configured. Skipping streamer check.")
            return False, None, None
        try:
            url = f"{self.base_url}/api/nowplaying/{self.station_id}"
            resp = requests.get(url, headers=self._headers, timeout=10)
            if resp.status_code != 200:
                logging.error("Azuracast API error: %s - %s", resp.status_code, resp.text)
                return False, None, None
            live = resp.json().get("live", {})
            is_live = live.get("is_live", False)
            name = live.get("streamer_name")
            sid = self._find_streamer_id(name) if is_live else None
            logging.info("Streamer check: is_live=%s, streamer=%s, id=%s", is_live, name, sid)
            return is_live, name, sid
        except Exception as e:
            logging.error("Error checking streamer status: %s", e)
            return False, None, None

    def _find_streamer_id(self, name: str | None) -> int | None:
        # Now-playing data names the live streamer but gives no ID, so look the
        # name up in the streamer list: display name first, then username.
        if not name:
            return None
        streamers = self.get_all_streamers()
        if streamers is None:
            return None
        wanted = name.strip().casefold()
        for field in ("display_name", "streamer_username"):
            ids = [s.get("id") for s in streamers
                   if (s.get(field) or "").strip().casefold() == wanted]
            if len(ids) == 1:
                return ids[0]
            if len(ids) > 1:
                logging.warning("Live streamer name %r matches several streamers %s; "
                                "not guessing which one", name, ids)
                return None
        logging.warning("Live streamer name %r matches no registered streamer", name)
        return None

    def suspend_streamer(self, streamer_id: int) -> bool:
        if not self._configured():
            logging.error("Azuracast API not configured. Cannot suspend streamer.")
            return False
        try:
            url = f"{self.base_url}/api/station/{self.station_id}/streamer/{streamer_id}"
            # A null reactivate_at drops any pending automatic re-enable (see
            # disconnect_streamer), so the suspension lasts until !unshark.
            resp = requests.put(url, headers=self._headers,
                                json={"is_active": False, "reactivate_at": None},
                                timeout=10)
            if resp.status_code in [200, 204]:
                logging.info("Suspended streamer ID %s", streamer_id)
                return True
            logging.error("Failed to suspend: %s - %s", resp.status_code, resp.text)
            return False
        except Exception as e:
            logging.error("Error suspending streamer: %s", e)
            return False

    def disconnect_streamer(self) -> bool:
        """Drop whoever is live on the station; needs "Manage Station Broadcasting".

        Azuracast can't target one streamer, so check who is live first. If the
        station has a "deactivate streamer on disconnect" time set, Azuracast
        also schedules the streamer's automatic re-enable; call
        suspend_streamer() afterwards to cancel that.
        """
        if not self._configured():
            logging.error("Azuracast API not configured. Cannot disconnect streamer.")
            return False
        try:
            # Azuracast restarts the whole backend on an unrecognized action
            # here, so "disconnect" must be spelled exactly.
            url = f"{self.base_url}/api/station/{self.station_id}/backend/disconnect"
            resp = requests.post(url, headers=self._headers, timeout=10)
            if resp.status_code in [200, 204]:
                logging.info("Disconnected the live streamer")
                return True
            logging.error("Failed to disconnect: %s - %s", resp.status_code, resp.text)
            return False
        except Exception as e:
            logging.error("Error disconnecting streamer: %s", e)
            return False

    def reactivate_streamer(self, streamer_id: int) -> bool:
        if not self._configured():
            logging.error("Azuracast API not configured. Cannot reactivate streamer.")
            return False
        try:
            url = f"{self.base_url}/api/station/{self.station_id}/streamer/{streamer_id}"
            resp = requests.put(url, headers=self._headers,
                                json={"is_active": True}, timeout=10)
            if resp.status_code in [200, 204]:
                logging.info("Reactivated streamer ID %s", streamer_id)
                return True
            logging.error("Failed to reactivate: %s - %s", resp.status_code, resp.text)
            return False
        except Exception as e:
            logging.error("Error reactivating streamer: %s", e)
            return False

    def get_all_streamers(self) -> list[dict] | None:
        if not self._configured():
            logging.error("Azuracast API not configured. Cannot fetch streamers.")
            return None
        try:
            url = f"{self.base_url}/api/station/{self.station_id}/streamers"
            resp = requests.get(url, headers=self._headers, timeout=10)
            if resp.status_code == 200:
                return resp.json()
            logging.error("Failed to fetch streamers: %s - %s", resp.status_code, resp.text)
            return None
        except Exception as e:
            logging.error("Error fetching streamers: %s", e)
            return None
