# Outage Handling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When every configured station's stream stops answering, the watcher posts one message (Azuracast down, or, with 2+ stations, all stations down) and pauses the monitors' alerts until a stream answers again. When only one station is down, alerts stay as they are today.

**Architecture:** Monitors record whether their stream answered (`stream_reachable`, `consecutive_unreachable_checks`) in `.monitor_state` and drop every notification while a valid pause flag sits in their own state directory. A new `outage.py` (`OutageWatch`), driven from the watcher's existing 30-second tick, reads all stations' state files, checks Azuracast's `/api/status`, writes/refreshes/clears the per-station pause flags, and delivers its messages with retry. Pause-flag file handling lives in `pause_flag.py`, shared by both sides.

**Tech Stack:** Python 3.10, `requests`, pytest, Docker Compose (no new dependencies).

**Spec:** `docs/superpowers/specs/2026-12-13-outage-handling-design.md` (part 2; part 1 `2026-12-13-crash-watcher-design.md` is deployed)

## Global Constraints

- "Down" for a station: its `.monitor_state` is fresh (`now - timestamp <= 180`) and `consecutive_unreachable_checks >= 2`. "Up": fresh and `stream_reachable` is true. Stale, missing, unreadable, or lacking these keys = unknown, which blocks the all-down verdict.
- Azuracast check: `GET {AZURACAST_BASE_URL}/api/status`, timeout 10 s; up only on HTTP 200 with JSON `online` true.
- Azuracast down → applies with any number of stations. All stations down (API up) → only with 2+ stations in `stations.json`; with 1 station the watcher does nothing.
- Pause flag: `<station state_dir>/.alerts_paused`, JSON `{"reason": "azuracast_down"|"all_stations_down", "since": <epoch>, "expires_at": <epoch>}`, written atomically (temp file + `os.replace`). `expires_at = now + 1200` and is rewritten on every watcher tick while paused. A missing, expired, or unparseable flag = not paused.
- Watcher cadence: outage detection and resume every 30 s (the existing tick); Azuracast re-checks and the all-stations-down repeat every 900 s.
- Messages, exact text (staff ping = `send_staff_message`, no ping = `send_message`):
  - Azuracast down (staff ping, once): `Azuracast appears to be down. Going to once-every-fifteen-minutes check mode and will restart monitoring when it is up.`
  - All stations down (staff ping, every 900 s): `Azuracast is up, but every station's stream is down: someone needs to look at it.` then one line per station: `` `<name>`: stream server <running|NOT running>, AutoDJ <running|NOT running> `` (from `frontend_running` / `backend_running`), or `` `<name>`: status unavailable ``.
  - Resume (no ping): `Azuracast is back; monitoring resumed.` when leaving the Azuracast-down mode (a stream answers, or with 1 station the API answers again); `Streams are back; monitoring resumed.` when leaving the all-stations-down mode.
- Delivery: a message is pending until its send returns True; retry every tick. A new message for the same episode replaces the pending one; on resume, a pending outage message is dropped and only the resume message is sent.
- Monitor hold: on a check where the stream was unreachable, the run so far is unreachable-only (`consecutive_unreachable_checks == consecutive_silent_checks`), and the count reaches the first alert threshold (2), the monitor calls `/api/status` once for that run; if it is down, every alert in that run is scheduled one check later (`alert_offset = 1`). Otherwise today's schedule. Alert texts report real elapsed minutes.
- `rstest` is never in `stations.json`; the watcher handles exactly the stations listed there.
- Outage state survives a watcher restart through the flag files: on any tick with no outage in memory, leftover valid flags are cleared with the matching resume message only when some station is up; adopted (restore `mode`/`since`, post nothing) when every station is down; and otherwise (stations unknown, e.g. monitors just restarted) left alone until a later tick decides — they expire on their own. (Revised in final review: the earlier "not all down → clear" rule sent a false "back" message and a second outage message after a reboot or deploy mid-outage.)
- Entering the Azuracast-down mode needs two failed `/api/status` probes on consecutive ticks while every station is down, so one API blip can't mute a stream-only outage's alerts for 15 minutes. (Added in final review.)
- A station status that isn't a JSON object counts as "status unavailable". (Added in final review.)
- Tests: `python -m pytest -v` from the repo root.

## Review Focus

1. **Monitor deployed before/after the watcher** (an old `.monitor_state` without the new keys) must count as unknown, never as down. → Task 4 test `test_state_without_new_keys_is_unknown`.
2. **Half-written or garbage pause flag** (watcher writing as the monitor reads) must mean "not paused", so alerts flow. → Task 2 test `test_garbage_flag_is_not_paused`.
3. **Watcher dies mid-outage**: the flag's 20-minute expiry lets monitors resume on their own. → Task 2 test `test_expired_flag_is_not_paused`.
4. **Outage ends before its message got through**: the outage message is dropped, only the resume message is sent. → Task 4 test `test_resume_drops_undelivered_outage_message`.
5. **The monitor's API probe raising** (DNS failure, timeout) counts as "down" (hold), never an exception out of `run_check`. → Task 3 test `test_api_probe_error_holds`.

---

### Task 1: Shared pieces: delivery result for `send_message`, Azuracast status calls

**Files:**
- Modify: `notifier.py`, `azuracast_client.py`, `watcher.py` (import `azuracast_up` from `azuracast_client` instead of defining it)
- Test: `test_notifier.py`, `test_azuracast_client.py`, `test_watcher.py` (its existing `azuracast_up` tests keep passing via the import)

**Interfaces:**
- Produces:
  - `DiscordNotifier.send_message(message) -> bool` (True on 200/204, False on other status or exception); `FileNotifier.send_message -> True`; Protocol updated.
  - `azuracast_client.azuracast_up(base_url: str, get=requests.get) -> bool` (moved verbatim from `watcher.py`; `watcher.py` re-imports it so `from watcher import azuracast_up` still works).
  - `AzuracastClient.station_status() -> dict | None`: `GET {base_url}/api/station/{station_id}/status` with the API key header, timeout 10; the JSON dict on 200, else None (never raises).

- [ ] **Step 1: Write the failing tests**

```python
# test_notifier.py
@pytest.mark.parametrize("status,expected", [(204, True), (200, True), (500, False)])
def test_send_message_reports_delivery(status, expected):
    with patch("notifier.requests.post", return_value=Mock(status_code=status, text="")):
        assert DiscordNotifier("u", "1").send_message("x") is expected

def test_send_message_exception_not_delivered():
    with patch("notifier.requests.post", side_effect=requests.ConnectionError("d")):
        assert DiscordNotifier("u", "1").send_message("x") is False

def test_file_notifier_send_message_delivered(tmp_path):
    assert FileNotifier(tmp_path / "o").send_message("x") is True

# test_azuracast_client.py
def test_station_status_ok():
    resp = Mock(status_code=200, json=lambda: {"backend_running": True, "frontend_running": False})
    with patch("azuracast_client.requests.get", return_value=resp) as get:
        assert AzuracastClient("http://az", "k", "radiospiral").station_status() == {"backend_running": True, "frontend_running": False}
    assert get.call_args.args[0] == "http://az/api/station/radiospiral/status"
    assert get.call_args.kwargs["timeout"] == 10
    assert get.call_args.kwargs["headers"] == {"X-API-Key": "k"}

@pytest.mark.parametrize("side_effect,status", [(None, 500), (requests.Timeout("t"), None)])
def test_station_status_failure_is_none(side_effect, status): ...  # → None, no exception

def test_azuracast_up_lives_in_client():
    from azuracast_client import azuracast_up
    ok = Mock(status_code=200, json=lambda: {"online": True})
    assert azuracast_up("http://az", get=lambda *a, **k: ok) is True
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_notifier.py test_azuracast_client.py -v`
Expected: FAIL (`send_message` returns None; `AttributeError: station_status`; `ImportError: azuracast_up`)

- [ ] **Step 3: Implement** as in the Interfaces block.

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -v`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add notifier.py azuracast_client.py watcher.py test_notifier.py test_azuracast_client.py
git commit -m "feat: send_message reports delivery; Azuracast status helpers in the client"
```

### Task 2: Pause flag file

**Files:**
- Create: `pause_flag.py`
- Modify: `station.py` (`StatePaths` gains `alerts_paused`, `ALERTS_PAUSED_FILENAME = ".alerts_paused"`)
- Test: `test_pause_flag.py`, `test_station.py`

**Interfaces:**
- Produces:
  - `FLAG_TTL = 1200`
  - `write_pause_flag(path: str, reason: str, since: float, now: float) -> None` (atomic; `expires_at = now + FLAG_TTL`; logs and swallows OSError)
  - `read_pause_flag(path: str, now: float) -> dict | None` (the dict only if present, parseable, and `expires_at > now`)
  - `clear_pause_flag(path: str) -> None` (missing file is fine)
  - `state_paths(dir).alerts_paused == os.path.join(dir, ".alerts_paused")`

- [ ] **Step 1: Write the failing tests**

```python
def test_write_then_read(tmp_path):
    p = str(tmp_path / ".alerts_paused")
    write_pause_flag(p, "azuracast_down", since=100, now=100)
    assert read_pause_flag(p, now=200) == {"reason": "azuracast_down", "since": 100, "expires_at": 1300}

def test_expired_flag_is_not_paused(tmp_path):
    p = str(tmp_path / "f"); write_pause_flag(p, "azuracast_down", since=0, now=0)
    assert read_pause_flag(p, now=1201) is None

def test_garbage_flag_is_not_paused(tmp_path):
    p = tmp_path / "f"; p.write_text('{"reason": "azur')
    assert read_pause_flag(str(p), now=0) is None

def test_missing_flag_is_not_paused(tmp_path):
    assert read_pause_flag(str(tmp_path / "none"), now=0) is None

def test_clear_missing_ok(tmp_path):
    clear_pause_flag(str(tmp_path / "none"))

def test_write_unwritable_does_not_raise(tmp_path):
    write_pause_flag(str(tmp_path / "no" / "dir" / "f"), "azuracast_down", since=0, now=0)

def test_state_paths_has_alerts_paused():  # in test_station.py
    assert state_paths("/state/x").alerts_paused == "/state/x/.alerts_paused"
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_pause_flag.py test_station.py -v`
Expected: FAIL (`ModuleNotFoundError: pause_flag`; `AttributeError: alerts_paused`)

- [ ] **Step 3: Implement** `pause_flag.py` and the `StatePaths` field.

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -v`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add pause_flag.py station.py test_pause_flag.py test_station.py
git commit -m "feat: per-station pause flag with expiry"
```

### Task 3: Monitor: record reachability, honour the flag, hold only while Azuracast is down

**Files:**
- Modify: `monitor_stream.py` (`MonitorContext`, `run_check`, `save_monitor_state`, the two alerting silence handlers, `main`), `notifier.py` (add `PausableNotifier`)
- Test: `test_monitor.py`, `test_notifier.py`

**Interfaces:**
- Consumes: `read_pause_flag`, `state_paths(...).alerts_paused` (Task 2); `azuracast_up` (Task 1).
- Produces:
  - `notifier.PausableNotifier(inner: Notifier, flag_path: str, clock=time.time)` implementing `Notifier`; while `read_pause_flag(flag_path, clock())` is a dict, every method logs `"Alerts paused (<reason>); not sent: ..."` and returns False; otherwise delegates and returns the inner result.
  - `MonitorContext(..., api_check: Callable[[], bool] | None = None)` with new fields `consecutive_unreachable_checks: int`, `stream_reachable: bool | None`, `alert_offset: int` (0/1), `offset_decided: bool`; `reset_counters()` also resets `consecutive_unreachable_checks`, `alert_offset`, `offset_decided`.
  - `MonitorContext.schedule_checks() -> int` = `consecutive_silent_checks - alert_offset`; the no-streamer and streamer-active handlers compare thresholds against `schedule_checks()`; their texts report `consecutive_silent_checks` (real minutes), including the two streamer texts that today print the threshold constants.
  - `.monitor_state` gains `"stream_reachable"` and `"consecutive_unreachable_checks"`.
  - In `main`, the notifier is `PausableNotifier(DiscordNotifier(...), _PATHS.alerts_paused)` and `api_check=lambda: azuracast_up(AZURACAST_BASE_URL or "")`.

- [ ] **Step 1: Write the failing tests** (use `make_ctx` with a `FileNotifier`; extend `make_ctx` to accept `api_check`; a `sample_fn` returning `None` = unreachable, silent WAV bytes = reachable but silent, as existing tests do)

```python
def test_unreachable_counts_and_state_file(tmp_path): ...
    # two checks with sample_fn -> None: consecutive_unreachable_checks == 2, stream_reachable False;
    # saved state JSON has both keys; one good sample resets the count to 0 and stream_reachable True

def test_api_up_alerts_on_todays_schedule():          # no-streamer, unreachable, api_check -> True
    ... # alert record after the 2nd check

def test_api_down_holds_one_check():                  # api_check -> False
    ... # no alert after the 2nd check; alert after the 3rd; next repeat after the 5th (shifted by one)
    # alert text says "Stream silent for 3 minutes"

def test_api_probe_error_holds():                     # api_check raises RuntimeError
    ... # same as api down; run_check never raises

def test_api_probed_once_per_run():                   # api_check is a Mock -> called exactly once over 6 unreachable checks

def test_silent_but_reachable_never_probes():         # silent WAV each check: api_check not called, alert after 2nd

def test_mixed_run_uses_todays_schedule():            # 1st check silent-reachable, 2nd unreachable: alert after 2nd, no probe

def test_paused_notifier_drops_everything(tmp_path):  # in test_notifier.py
    flag = str(tmp_path / ".alerts_paused"); write_pause_flag(flag, "azuracast_down", 0, time.time())
    inner = FileNotifier(tmp_path / "o")
    n = PausableNotifier(inner, flag)
    assert n.send_alert("x") is False and n.send_message("y") is False and n.send_staff_message("z") is False
    assert inner.get_records() == []

def test_unpaused_notifier_delegates(tmp_path): ...   # no flag file -> records written, returns True
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_monitor.py test_notifier.py -v`
Expected: FAIL (new fields/keys missing; `ImportError: PausableNotifier`)

- [ ] **Step 3: Implement.** In `run_check`, after sampling: unreachable (`wav_bytes` falsy because the sample failed) → `consecutive_unreachable_checks += 1`, `stream_reachable = False`; audio bytes → `consecutive_unreachable_checks = 0`, `stream_reachable = True`. Before `handle_silence_by_state`: if not `offset_decided`, the run is unreachable-only, and `consecutive_silent_checks == 2`, call `api_check` (exception → down), set `alert_offset = 0 if up else 1`, `offset_decided = True`. Any check that is silent but reachable before that point sets `offset_decided = True` with offset 0. `api_check=None` means "up" (no hold).

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -v`
Expected: all pass (existing schedule tests unchanged: they never set `api_check`, so no hold)

- [ ] **Step 5: Commit**

```bash
git add monitor_stream.py notifier.py test_monitor.py test_notifier.py
git commit -m "feat: monitors record reachability, honour the pause flag, hold only while Azuracast is down"
```

### Task 4: `OutageWatch` logic

**Files:**
- Create: `outage.py`
- Test: `test_outage.py`

**Interfaces:**
- Consumes: `write_pause_flag`, `read_pause_flag`, `clear_pause_flag` (Task 2); `send_staff_message`/`send_message` returning bool (Task 1); `Station` from `station.py` (`name`, `paths.monitor_state`, `paths.alerts_paused`).
- Produces:
  - `station_condition(state_path: str, now: float) -> str`: `"up"` if fresh and `stream_reachable` is true (silent or not); `"down"` if fresh and `consecutive_unreachable_checks >= 2`; otherwise `"unknown"` (stale, missing, unparseable, keys absent, or only 1 unreachable check so far).
  - `class OutageWatch(stations: list[Station], notifier, api_check: Callable[[], bool], status_fn: Callable[[Station], dict | None])` with `tick(now: float) -> None` and read-only `mode` (`None` | `"azuracast_down"` | `"all_stations_down"`).
  - Message constants `AZ_DOWN`, `ALL_DOWN_HEADER`, `RESUME_AZ`, `RESUME_STREAMS` with the exact texts from Global Constraints; `all_down_message(statuses: list[tuple[str, dict | None]]) -> str`.

- [ ] **Step 1: Write the failing tests** (stations in `tmp_path`, each with a `.monitor_state` written by a helper `write_state(st, now, reachable, unreachable)`; `FlakyNotifier` from `test_watcher.py` style with `.down`; `api_check` toggle; `status_fn` returning canned dicts)

```python
def test_state_without_new_keys_is_unknown(tmp_path): ...   # old-format file -> "unknown"
def test_stale_state_is_unknown(tmp_path): ...              # timestamp 181 s old -> "unknown"
def test_single_station_azuracast_down(tmp_path): ...
    # 1 station down, api False -> mode azuracast_down; flag in its state dir; one staff_message == AZ_DOWN
def test_single_station_api_up_does_nothing(tmp_path): ... # 1 station down, api True -> mode None, no flag, no messages
def test_two_stations_api_up_all_down(tmp_path): ...
    # both down, api True -> mode all_stations_down; staff message starts ALL_DOWN_HEADER and has
    # "`radiospiral`: stream server NOT running, AutoDJ running" for {"frontend_running": False, "backend_running": True}
    # and "`pulse`: status unavailable" for None
def test_one_unknown_station_blocks_verdict(tmp_path): ... # one down, one stale -> nothing
def test_one_station_up_does_nothing(tmp_path): ...        # one down, one up -> nothing (goal 3)
def test_flag_refreshed_every_tick(tmp_path): ...          # expires_at moves forward on each tick while paused
def test_resume_when_any_stream_answers(tmp_path): ...     # all_stations_down, then one station up -> flags cleared, mode None, send_message RESUME_STREAMS
def test_resume_after_azuracast_down_says_azuracast_back(tmp_path): ... # azuracast_down, then a station up -> RESUME_AZ
def test_azuracast_recheck_every_900s(tmp_path): ...       # api_check called at entry, not again before +900, again at +900
def test_azuracast_back_single_station_resumes(tmp_path): ...  # api True at +900, stream still down -> flags cleared, RESUME_AZ
def test_azuracast_back_two_stations_switches_mode(tmp_path): ... # api True at +900, streams down -> mode all_stations_down, its message sent
def test_all_down_repeats_every_900s(tmp_path): ...        # second staff message at +900, not before
def test_undelivered_message_retried_each_tick(tmp_path): ... # notifier down: no record; next tick with notifier up: exactly one record
def test_resume_drops_undelivered_outage_message(tmp_path): ...
    # notifier down at entry (azuracast_down); stream comes back while still undelivered; notifier up -> only RESUME_AZ recorded
def test_api_check_error_counts_as_down(tmp_path): ...     # api_check raises -> azuracast_down
def test_restart_mid_outage_adopts_flag_without_reposting(tmp_path): ...
    # flags written by a previous OutageWatch (reason azuracast_down, since=100); new OutageWatch, all stations
    # still down -> mode azuracast_down, since 100, no message; the 900 s re-check counts from the adoption tick
def test_restart_after_streams_back_clears_leftover_flags(tmp_path): ...
    # leftover flags (reason all_stations_down); new OutageWatch, one station up -> flags cleared,
    # one send_message RESUME_STREAMS (RESUME_AZ for an azuracast_down flag); next tick sends nothing
def test_expired_leftover_flag_ignored(tmp_path): ... # leftover flag past expires_at, stations up -> nothing sent, file removed
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_outage.py -v`
Expected: FAIL (`ModuleNotFoundError: outage`)

- [ ] **Step 3: Implement `outage.py`.** State kept: `mode`, `since`, `last_api_check`, `last_repeat`, `pending: tuple[str, str] | None` (`"staff"`/`"plain"`, text). `tick` order: classify all stations; if `mode is None` and any station's flag is valid (`read_pause_flag`) → if every station is `"down"`, adopt (`mode`/`since` from the flag, `last_api_check = last_repeat = now`, no message), else clear all flags and set `pending` to the resume message matching the flag's reason, then stop this tick; expired leftover flags are just removed; if `mode` is set and any station is `"up"` → resume (clear flags, `pending = ("plain", RESUME_AZ if mode == "azuracast_down" else RESUME_STREAMS)`); elif `mode is None` and all `"down"` → API check and enter a mode per Global Constraints (write flags, set pending, `last_api_check = last_repeat = now`); elif `mode` set → refresh flags, then the 900 s re-check/repeat rules; finally, if `pending`, send it and clear it on True.

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest -v`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add outage.py test_outage.py
git commit -m "feat: outage watch: one message per outage, pause flags, retry until delivered"
```

### Task 5: Wire into the watcher; compose; README; smoke test

**Files:**
- Modify: `watcher.py` (`Watcher` accepts `outage: OutageWatch | None = None` and calls `outage.tick(now)` at the end of `tick`, inside a try/except that logs; `main` builds it), `docker-compose.yml` (watcher mounts `./stations.json:/app/stations.json:ro`), `README.md`
- Test: `test_watcher.py`

**Interfaces:**
- Consumes: `OutageWatch` (Task 4), `load_stations` (`station.py`), `AzuracastClient.station_status`, `azuracast_up` (Task 1).
- Produces: `main()` loads `STATIONS_FILE` (default `stations.json`); on `StationConfigError`/`OSError` it logs an error and runs crash watching without outage handling (crash watching must not depend on `stations.json`). `status_fn = lambda st: AzuracastClient(base, key, st.azuracast_station_id).station_status()`.

- [ ] **Step 1: Write the failing tests**

```python
def test_tick_drives_outage_watch():
    outage = Mock()
    w = make_watcher(FakeDocker([bot()])); w.outage = outage   # or via constructor arg
    w.tick(5)
    outage.tick.assert_called_once_with(5)

def test_outage_error_does_not_break_tick():
    outage = Mock(); outage.tick.side_effect = RuntimeError("x")
    ...  # tick returns normally; heartbeat still touched
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_watcher.py -k outage -v`
Expected: FAIL (`TypeError`/`AttributeError` for `outage`)

- [ ] **Step 3: Implement** the `Watcher`/`main` changes and the compose mount.

- [ ] **Step 4: Verify tests and compose**

Run: `python -m pytest -v && touch .env stations/radiospiral.env stations.json; docker compose config -q && echo OK`
Expected: all pass, then `OK` (remove any placeholder files you created; never touch prod's real ones)

- [ ] **Step 5: Smoke test in a throwaway project** (never prod). Build the image (`docker compose build watcher` from the worktree). Scratch dir with `state/radiospiral/.monitor_state` = `{"state": "no_streamer", "consecutive_silent_checks": 2, "consecutive_unreachable_checks": 2, "stream_reachable": false, "timestamp": <now>}`, a one-station `stations.json` pointing at `/state/radiospiral`, and a compose file running the image as `watcher` with `WATCHER_PROJECT: ${COMPOSE_PROJECT_NAME}`, `WATCHER_NOTIFY_FILE: /state/out.jsonl`, `AZURACAST_BASE_URL: http://127.0.0.1:9` (nothing listens), the state dir and `stations.json` mounted, and the Docker socket.

Run: `docker compose -p outagesmoke up -d`, wait 40 s, read `state/out.jsonl` and `state/radiospiral/.alerts_paused`; then rewrite the state file with `"stream_reachable": true, "consecutive_unreachable_checks": 0` and a fresh timestamp, wait 40 s, read both again; `docker compose -p outagesmoke down`.
Expected: first read: one `staff_message` equal to the Azuracast-down text, and a flag with `"reason": "azuracast_down"`; second read: a `message` `Streams are back; monitoring resumed.` and no flag file.

- [ ] **Step 6: README** — extend the watcher bullet: the Azuracast-down and all-stations-down behaviour (with the 2+ stations rule), 15-minute rhythm, retries, the pause flag file and its 20-minute expiry, and that monitors hold an unreachable-stream alert one check only while Azuracast's API is also down.

- [ ] **Step 7: Commit**

```bash
git add watcher.py test_watcher.py docker-compose.yml README.md
git commit -m "feat: watcher handles Azuracast outages"
```

### Task 6: Deploy and verify on prod

No code. Requires the branch merged and the user's go-ahead.

- [ ] **Step 1:** `./deploy.sh` → Expected: pre-flight passes; bot, monitor, watcher healthy; exit 0.
- [ ] **Step 2:** `cat state/radiospiral/.monitor_state` → Expected: contains `"stream_reachable": true` and `"consecutive_unreachable_checks": 0`.
- [ ] **Step 3:** `ls state/radiospiral/.alerts_paused` → Expected: no such file. `docker compose logs watcher | tail` → no outage-handling errors.
