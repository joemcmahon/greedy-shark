# Crash Watcher Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `watcher` container that stops any Shark container after 5 counted crashes in 30 minutes and tells the Shark channel (with secrets redacted), with the bot raising the alarm if the watcher itself goes quiet.

**Architecture:** `watcher.py` polls Docker every 30 seconds for each project container's last exit (`State.FinishedAt`, `ExitCode`, `OOMKilled`), counts a new crash exit (at most one per container per poll) (only while Azuracast's `/api/status` answers) in a sliding window, stops a container that hits the limit and posts a staff-pinging message. All logic sits behind small injected ports (Docker, Azuracast check, notifier, clock) so it is unit-tested without Docker or network. The watcher touches a heartbeat file in `./state/`; the bot checks it every 2 minutes and posts once per stale episode through the same webhook.

**Tech Stack:** Python 3.10, `requests`, `docker` (Python SDK, new), `discord.py` (`discord.ext.tasks`), pytest (`asyncio_mode = auto`), Docker Compose.

**Spec:** `docs/superpowers/specs/2026-12-13-crash-watcher-design.md`

## Global Constraints

- Crash limit: 5 counted crashes within a sliding 30 minutes (`CRASH_LIMIT=5`, `CRASH_WINDOW_SECONDS=1800`; overridable by env for testing only).
- A crash counts only if `GET {AZURACAST_BASE_URL}/api/status` (timeout 10s) returns JSON with `online` true; any error, timeout, non-200, or other body means "not counted".
- Crash message, posted with a staff ping, exact text first line: `The Shark has crashed N times, someone needs to go look at it.` followed by the container name and its redacted last error line.
- Never post a secret: redact every environment value of length ≥ 8 except the allowlist below, and every `/api/webhooks/<id>/<token>` path (→ `/api/webhooks/[redacted]`). (Interpretation of the spec's "every non-empty value from `.env`": the container receives `.env` only as environment variables, so the watcher redacts environment values instead; values under 8 characters, like `60`, are not secrets and would mangle the line.) Allowlist of names never redacted: `PATH`, `HOME`, `HOSTNAME`, `LANG`, `TERM`, `PWD`, `SHLVL`, `GPG_KEY`, and any name starting with `PYTHON`.
- Every network call has a timeout: Discord posts `timeout=10`, Azuracast `timeout=10`, Docker client `timeout=10`. No unbounded Docker event streams (the watcher polls).
- Bot heartbeat alarm: file stale if missing or older than 300 s; check every 2 minutes; 300 s start-up grace; one message per stale episode; exact text: `The crash watcher has stopped; someone needs to go look at it.` sent through the webhook with `DiscordNotifier.send_staff_message` (run via `asyncio.to_thread`), never `channel.send` — every staff ping goes through the webhook. Disabled when `WATCHER_HEARTBEAT_FILE` is unset.
- Heartbeat path inside containers: `/state/.watcher_heartbeat` (set via `WATCHER_HEARTBEAT_FILE` in compose for both `watcher` and `bot`).
- What counts as a crash (revised in the final review, superseding the FinishedAt/ExitCode rule): any increase in a container's `RestartCount` since the previous poll; each unit of increase is one crash. A count lower than the stored baseline (manual start) just resets the baseline. Reason: Docker resets `ExitCode`/`OOMKilled` to 0/false once the restart policy has restarted the container, so polling exit codes misses any loop slower than the poll. A container is stopped only after its crash message is delivered; undelivered messages are retried every poll.
- The watcher finds its project from `WATCHER_PROJECT` (compose sets it to `${COMPOSE_PROJECT_NAME}`) and never acts on containers whose `com.docker.compose.service` label is `watcher`. It never looks itself up by `HOSTNAME`: every service uses `network_mode: host`, where `HOSTNAME` is the host's name.
- A container the watcher stopped can't exit again until someone starts it, so it is quiet by construction; its next crash after a manual start is counted normally.
- Secrets stay only in `.env`; `.env` is never copied into the image or bind-mounted.
- Tests: `python -m pytest -v` from the repo root (CI runs exactly this).

## Review Focus

1. **Deliberate stops and restarts** (`./deploy.sh`, `docker compose restart`, `docker start` after the watcher's own stop) must never count: a planned stop exits 143 (or 137 without `OOMKilled`), and a manual start doesn't change `FinishedAt`. → Task 3 tests `test_planned_stop_not_counted`, `test_manual_start_not_counted`.
2. **Out-of-memory kill** exits 137 like a planned SIGKILL but is a real crash. → Task 3 test `test_oom_kill_counted`.
3. **Azuracast check itself raising** (DNS failure, bad JSON) is "not counted", never an exception out of `tick()`. → Task 3 test `test_azuracast_check_error_means_not_counted`.
4. **Docker stop or log fetch failing** (container already gone) must not kill the watcher; it still posts the crash message (with "(logs unavailable)") and keeps ticking. → Task 3 test `test_stop_failure_still_reports_and_continues`.
5. **Non-Docker / pre-watcher installs:** a bot with `WATCHER_HEARTBEAT_FILE` unset never alarms. → Task 5 test `test_heartbeat_check_disabled_without_env`.

---

### Task 1: Notifier timeouts and staff message

**Files:**
- Modify: `notifier.py` (both `requests.post` calls; Protocol; both classes)
- Test: `test_notifier.py`

**Interfaces:**
- Produces: `DiscordNotifier.send_staff_message(message: str) -> None` (posts `<@&{staff_role_id}> 🦈 **{prefix}{message}**` with `allowed_mentions={"roles": [staff_role_id]}`, timeout 10); `FileNotifier.send_staff_message(message)` appends `{"type": "staff_message", "content": message}`; `Notifier` Protocol gains `send_staff_message`. Module constant `POST_TIMEOUT = 10`.

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_notifier.py -v`
Expected: FAIL (`KeyError: 'timeout'`, `AttributeError: ... send_staff_message`)

- [ ] **Step 3: Implement** — add `timeout=POST_TIMEOUT` to both existing posts; add `send_staff_message` to the Protocol and both classes, catching exceptions like the existing methods.

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -v`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add notifier.py test_notifier.py
git commit -m "feat: timeouts on every Discord post; add send_staff_message"
```

### Task 2: Heartbeat helpers

**Files:**
- Create: `heartbeat.py`
- Test: `test_heartbeat.py`

**Interfaces:**
- Produces:
  - `HEARTBEAT_ENV = "WATCHER_HEARTBEAT_FILE"`
  - `touch_heartbeat(path: str) -> None` — create/update mtime; never raises (logs on error).
  - `heartbeat_mtime(path: str) -> float | None` — `None` if missing/unreadable.
  - `class HeartbeatWatch(stale_after: float = 300, startup_grace: float = 300, started_at: float)` with `check(now: float, mtime: float | None) -> bool` — True exactly when the caller should post the alarm now.
  - `STALE_MESSAGE = "The crash watcher has stopped; someone needs to go look at it."`

- [ ] **Step 1: Write the failing tests**

```python
def test_touch_then_mtime(tmp_path):
    p = tmp_path / "hb"; touch_heartbeat(str(p))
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
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_heartbeat.py -v`
Expected: FAIL (`ModuleNotFoundError: heartbeat`)

- [ ] **Step 3: Implement `heartbeat.py`** — stale means `mtime is None or now - mtime > stale_after`; while `now - started_at < startup_grace` a stale reading returns False without starting an episode.

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest test_heartbeat.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add heartbeat.py test_heartbeat.py
git commit -m "feat: heartbeat file helpers and once-per-episode stale check"
```

### Task 3: Watcher core logic (no Docker, no network)

**Files:**
- Create: `watcher.py`
- Test: `test_watcher.py`

**Interfaces:**
- Consumes: `Notifier.send_staff_message` (Task 1), `touch_heartbeat` (Task 2).
- Produces:
  - `@dataclass(frozen=True) class ContainerInfo: id: str; name: str; finished_at: str; exit_code: int; oom_killed: bool` (`finished_at` is Docker's `State.FinishedAt` string, compared for equality only)
  - `is_crash_exit(exit_code: int, oom_killed: bool) -> bool`
  - `class DockerPort(Protocol)`: `list_containers() -> list[ContainerInfo]` (project containers except the `watcher` service), `stop(container_id: str) -> None`, `last_log_line(container_id: str) -> str`
  - `redact(text: str, env: Mapping[str, str]) -> str`
  - `class CrashTracker(limit: int, window: float)`: `record(key: str, now: float, count: int = 1) -> int` (adds `count` crashes at `now`, drops ones older than `window`, returns crashes now in window); `forget(key: str) -> None`
  - `azuracast_up(base_url: str, get=requests.get) -> bool`
  - `class Watcher(docker: DockerPort, notifier, azuracast_check: Callable[[], bool], env: Mapping[str, str], heartbeat_path: str | None, limit: int = 5, window: float = 1800)` with `tick(now: float) -> None`
  - `crash_message(n: int, name: str, line: str) -> str`

- [ ] **Step 1: Write the failing tests** (use a `FakeDocker` holding `ContainerInfo`s with a `crash(id, exit_code=1, oom=False)` helper that sets a new `finished_at`, a `stopped` list and per-id log lines, `FileNotifier`, and a toggleable `azuracast_check`)

```python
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

def test_tracker_sliding_window():
    t = CrashTracker(limit=5, window=1800)
    for s in (0, 100, 200, 300):
        t.record("c", s)
    assert t.record("c", 1900) == 4   # crash at 0 aged out

def test_is_crash_exit():
    assert is_crash_exit(1, False) and is_crash_exit(2, False) and is_crash_exit(137, True)
    assert not any(is_crash_exit(c, False) for c in (0, 137, 143))

def test_five_crashes_stop_and_report():          # first poll only records FinishedAt
    d = FakeDocker([ContainerInfo("id1", "greedy-shark-bot-1", "t0", 0, False)], logs={"id1": "ERROR: Is a directory: 'stations.json'"})
    w = make_watcher(d, up=True)
    w.tick(0)
    for i in range(1, 6):
        d.crash("id1"); w.tick(i * 60)
    assert d.stopped == ["id1"]
    rec = w.notifier.get_records()[-1]
    assert rec["type"] == "staff_message"
    assert rec["content"].startswith("The Shark has crashed 5 times, someone needs to go look at it.")
    assert "greedy-shark-bot-1" in rec["content"] and "Is a directory" in rec["content"]

def test_four_crashes_do_nothing(): ...              # 4 crash exits → no stop, no records
def test_crashes_while_azuracast_down_not_counted(): ...  # up=False for all 5 → no stop
def test_crash_message_is_redacted(): ...           # log line holds webhook URL → posted content lacks token
def test_planned_stop_not_counted(): ...           # 5 new exits with code 143, then 5 with 137/oom False → no stop
def test_oom_kill_counted(): ...                   # 5 new exits with 137/oom True → stopped and reported
def test_manual_start_not_counted(): ...           # FinishedAt unchanged across polls (container just started) → nothing counted
def test_first_sight_not_counted(): ...            # container first seen with exit 1 in its past → not counted; new container id after a deploy behaves the same
def test_no_change_between_polls(): ...            # same FinishedAt on every poll → no crash, however many polls
def test_azuracast_check_error_means_not_counted(): # azuracast_check raises → tick returns, nothing stopped
def test_stop_failure_still_reports_and_continues():# stop/last_log_line raise → record contains "(logs unavailable)", next tick runs
def test_stopped_container_not_counted_again(): ... # after the watcher's stop (its own stop exits 143), further polls don't re-post
def test_crashes_after_manual_start_counted_again(): ... # after the stop, 5 new crash exits (someone started it, still broken) → stopped and reported again
def test_tick_touches_heartbeat(tmp_path): ...      # heartbeat file exists after tick

def test_azuracast_up_variants():
    ok = Mock(status_code=200, json=lambda: {"online": True})
    assert azuracast_up("http://az", get=lambda *a, **k: ok) is True
    for resp in (Mock(status_code=500, json=lambda: {"online": True}),
                 Mock(status_code=200, json=lambda: {"online": False})):
        assert azuracast_up("http://az", get=lambda *a, **k: resp) is False
    def boom(*a, **k): raise requests.ConnectionError("x")
    assert azuracast_up("http://az", get=boom) is False
    # and the call passes timeout=10
```

Write the bodies of the `...` tests as described in their comments.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_watcher.py -v`
Expected: FAIL (`ModuleNotFoundError: watcher`)

- [ ] **Step 3: Implement `watcher.py` core.** `tick` order: touch heartbeat; list containers; for each, compare `finished_at` with `last_finished[id]` (no entry yet → store it, not a crash); a changed value with `is_crash_exit(...)` true is one new crash; always store the new value. If any container has a new crash, call `azuracast_check()` once (exceptions → False); if up, `record(id, now)` for each; at ≥ limit: `stop`, fetch the line, post `crash_message`, `forget`. Every Docker call inside `tick` is wrapped so a failure logs and continues. `redact` sorts candidate values longest first, then applies the webhook regex `/api/webhooks/\d+/[\w-]+`. Truncate the posted line to 300 characters after redaction. `crash_message`:

```
The Shark has crashed {n} times, someone needs to go look at it.
Container: `{name}`
Last error: ```{line}```
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest -v`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add watcher.py test_watcher.py
git commit -m "feat: crash watcher core: crash counting, redaction, stop and report"
```

### Task 4: Docker adapter, entry point, compose service

**Files:**
- Modify: `watcher.py` (add `DockerSDKPort`, `main()`), `requirements.txt` (add `docker`), `docker-compose.yml` (service `watcher`; `WATCHER_HEARTBEAT_FILE` on `bot`), `README.md` (watcher section; mention in deploy notes)
- Test: `test_watcher.py`

**Interfaces:**
- Consumes: `Watcher`, `azuracast_up`, `DockerPort` (Task 3); `DiscordNotifier`, `FileNotifier` (Task 1); `HEARTBEAT_ENV` (Task 2).
- Produces: `class DockerSDKPort(client, project: str)` implementing `DockerPort`: `list_containers` = `client.containers.list(all=True, filters={"label": f"com.docker.compose.project={project}"})` minus any container whose `labels["com.docker.compose.service"] == "watcher"`, with `finished_at`, `exit_code`, `oom_killed` from `attrs["State"]["FinishedAt"]`, `["ExitCode"]`, `["OOMKilled"]`; `stop(id)` → `containers.get(id).stop(timeout=10)`; `last_log_line(id)` → last non-empty line of `logs(tail=20)` decoded with `errors="replace"`. `main()` builds `docker.from_env(timeout=10)`, `project=os.environ["WATCHER_PROJECT"]` (missing or empty → exit 1 with a message naming `WATCHER_PROJECT`), notifier = `FileNotifier(WATCHER_NOTIFY_FILE)` if that env var is set (smoke tests only) else `DiscordNotifier(DISCORD_WEBHOOK_URL, STAFF_ROLE_ID)`, limit/window from `CRASH_LIMIT`/`CRASH_WINDOW_SECONDS`, logs one line naming the containers it watches, then loops `tick(time.time())` every 30 s. Refuses to start (exit 1, message names the variable) if `DISCORD_WEBHOOK_URL` is unset and `WATCHER_NOTIFY_FILE` is unset.

- [ ] **Step 1: Write the failing test** (a `Mock` Docker client)

```python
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
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest test_watcher.py -k sdk_port -v`
Expected: FAIL (`ImportError: DockerSDKPort`)

- [ ] **Step 3: Implement** `DockerSDKPort` and `main()` (import `docker` inside `main`/the adapter's constructor caller only, so tests and the bot never need the SDK at import time); add `docker` to `requirements.txt`.

- [ ] **Step 4: Add the compose service** (in `docker-compose.yml`, after `bot`):

```yaml
  watcher:
    <<: *shark-common
    command: python watcher.py
    env_file: [.env]
    environment:
      WATCHER_HEARTBEAT_FILE: /state/.watcher_heartbeat
      WATCHER_PROJECT: ${COMPOSE_PROJECT_NAME}
    volumes:
      - ./state:/state
      - /var/run/docker.sock:/var/run/docker.sock
    healthcheck:
      test: ["CMD", "python", "-c", "import os, time; p = '/state/.watcher_heartbeat'; exit(0 if os.path.exists(p) and os.path.getmtime(p) > time.time() - 120 else 1)"]
      interval: 2m
      timeout: 10s
      retries: 3
      start_period: 30s
```

and add `environment: {WATCHER_HEARTBEAT_FILE: /state/.watcher_heartbeat}` to `bot`.

- [ ] **Step 5: Verify tests and compose**

Run: `python -m pytest -v && docker compose config -q && echo OK`
Expected: all tests pass, then `OK`

- [ ] **Step 6: Smoke test in a throwaway compose project** (never the prod project). In a scratch directory, a compose file with the built `greedy-shark-watcher` image (build it first: `docker compose build watcher`) as a service named `watcher` (same mounts, `WATCHER_PROJECT: ${COMPOSE_PROJECT_NAME}`, `environment: {WATCHER_NOTIFY_FILE: /state/out.jsonl, CRASH_LIMIT: "3", AZURACAST_BASE_URL: <the real base URL from .env>}`) and a `crasher` service (`image: python:3.10`, `restart: unless-stopped`, `command: python -c "import sys; sys.exit('ERROR: boom')"`).

Run: `docker compose -p watchersmoke up -d` then wait until `state/out.jsonl` holds a `staff_message` (≤ 5 minutes; Docker's restart backoff grows), then `docker compose -p watchersmoke ps -a`, then `docker compose -p watchersmoke down`.
Expected: one `staff_message` starting `The Shark has crashed 3 times` naming `watchersmoke-crasher-1` and containing `ERROR: boom`; `crasher` is `exited` and stays exited; the watcher was not touched.

- [ ] **Step 7: README** — under "Run it with Docker Compose" notes, add a `watcher` bullet: what it does, the 5-in-30-minutes rule, that crashes during an Azuracast outage don't count, that a stopped container stays stopped until `./deploy.sh`, and that it has the Docker socket (root-equivalent on the host).

- [ ] **Step 8: Commit**

```bash
git add watcher.py test_watcher.py requirements.txt docker-compose.yml README.md
git commit -m "feat: run the crash watcher as a compose service"
```

### Task 5: Bot watches the watcher's heartbeat

**Files:**
- Modify: `grace_period_bot.py` (new background task started from `on_ready`)
- Test: `test_bot.py`

**Interfaces:**
- Consumes: `HEARTBEAT_ENV`, `heartbeat_mtime`, `HeartbeatWatch`, `STALE_MESSAGE` (Task 2).
- Consumes also: `DiscordNotifier.send_staff_message` (Task 1).
- Produces: `async def check_watcher_heartbeat(notify_fn: Callable[[str], Awaitable[None]], watch: HeartbeatWatch | None, path: str | None, now: float) -> None` — no-op when `path` is falsy or `watch` is None; otherwise `if watch.check(now, heartbeat_mtime(path))` → `await notify_fn(STALE_MESSAGE)`. A `discord.ext.tasks.loop(minutes=2)` calls it with `notify_fn = lambda m: asyncio.to_thread(DiscordNotifier(DISCORD_WEBHOOK_URL, STAFF_ROLE_ID).send_staff_message, m)` (the bot reads `DISCORD_WEBHOOK_URL` and `STAFF_ROLE_ID` from `.env`; if `DISCORD_WEBHOOK_URL` is unset, the check is disabled with one printed warning); `on_ready` starts the loop only if it is not already running (on_ready fires again on reconnect). `HeartbeatWatch(started_at=time.time())` is created at module start-up when the env var is set.

- [ ] **Step 1: Write the failing tests**

```python
async def test_heartbeat_check_disabled_without_env():
    send = AsyncMock()
    await check_watcher_heartbeat(send, None, None, now=10_000)
    send.assert_not_called()

async def test_heartbeat_stale_posts_once(tmp_path):
    p = tmp_path / "hb"; p.touch(); os.utime(p, (1000, 1000))
    send = AsyncMock(); w = HeartbeatWatch(started_at=0)
    await check_watcher_heartbeat(send, w, str(p), now=2000)
    await check_watcher_heartbeat(send, w, str(p), now=2120)
    send.assert_awaited_once_with("The crash watcher has stopped; someone needs to go look at it.")

async def test_heartbeat_fresh_is_quiet(tmp_path):
    p = tmp_path / "hb"; p.touch()
    send = AsyncMock()
    await check_watcher_heartbeat(send, HeartbeatWatch(started_at=0), str(p), now=time.time())
    send.assert_not_called()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest test_bot.py -k heartbeat -v`
Expected: FAIL (`ImportError: check_watcher_heartbeat`)

- [ ] **Step 3: Implement** `check_watcher_heartbeat`, the 2-minute task loop, and its start in `on_ready`. `send_staff_message` already swallows post errors; anything else raised in the loop is caught and printed so the task keeps running.

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -v`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add grace_period_bot.py test_bot.py
git commit -m "feat: bot alarms once when the crash watcher's heartbeat goes stale"
```

### Task 6: Deploy and verify on prod

No code. Requires the branch merged (or checked out on the monitor machine) and the user's go-ahead. `deploy.sh` is on `main` (PR #5); this branch is rebased onto it.

- [ ] **Step 1:** `./deploy.sh` → Expected: pre-flight passes; `greedy-shark-watcher-1`, `greedy-shark-bot-1`, `greedy-shark-monitor-radiospiral-1` all healthy; exit 0.
- [ ] **Step 2:** `ls -l state/.watcher_heartbeat` twice, 30+ s apart → mtime advances.
- [ ] **Step 3:** `docker compose logs watcher | tail` → no errors; it lists the bot and monitor (log one line at start-up naming the containers it watches).
- [ ] **Step 4 (with the user's OK, briefly takes the watcher down):** `docker compose stop watcher`, wait ≥ 7 minutes → exactly one "The crash watcher has stopped…" message in the Shark channel; `docker compose start watcher`.
