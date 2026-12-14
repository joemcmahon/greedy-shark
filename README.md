# greedy-shark
"My ear is open like a greedy shark, To catch the tunings of a voice divine." Detects silences on an audio stream.

I created this script because, from time to time, our DJs will sometimes sign off, but forget to disconnect from
the stream, resulting in dead air.

The Greedy Shark connects to the audio stream, and, using ffmpeg, "listens" for long silences.

It currently conforms to the standard used at most radio stations: a full two-minute silence is an all-hands-on-deck,
why are we not broadcasting event.

Greedy Shark, as it's currently implemented, is relatively restrained in what it does: It just pushes a notification
to a Discord channel to alert us that hey, something is up; there are commands (!shark/!unshark) to allow a human
to suspend a streamer or enable them.

This also lets the Shark double as a gatekeeper for guest streamers: add them to Azuracast and suspend them; the
Shark can list the users and then a Discord admin can !unshark them to allow them to broadcast, and !shark them
again at the end of their slot.

## Components

The Shark is two long-running processes that share a working directory:

| Process | Script | Talks to | Purpose |
|---|---|---|---|
| Monitor | `monitor_stream.py` | Audio stream (ffmpeg), Azuracast API, Discord **webhook** | Samples the stream once per check, tracks silence, posts alerts |
| Bot | `grace_period_bot.py` | Discord **bot gateway**, Azuracast API | Handles `!shark`, `!unshark`, `!streamers`, grace-period commands, etc. |

They coordinate through three state files per station: `.grace_period_until`, `.auto_suspended_streamers`, and `.monitor_state`, kept in the station's state directory (`STATE_DIR` for the monitor, `state_dir` in `stations.json` for the bot; the current directory by default). Both processes must see the **same state directory** (under Docker, mount the same directory). One monitor runs per station; a single bot serves all of them.

## Installation

### 1. Requirements

On the machine that will run the Shark (the "monitor machine"):

- Network access to your stream URL, your Azuracast instance, and Discord.
- **Either** Docker with the Compose plugin (recommended), **or** Python 3.10+ and `ffmpeg` on the `PATH`.

### 2. Set up the Discord server

The Shark expects the following on your Discord server. You need the "Manage Server" (or "Manage Webhooks" and "Manage Roles") permission to set them up.

1. **Turn on Developer Mode** (User Settings → Advanced → Developer Mode) so that you can copy IDs with right-click → *Copy ID*.

2. **A staff role.** This is the role that alert messages `@`-mention, e.g. `@stream-staff`. Give it to everyone who should be pinged about dead air.
   - Copy its ID (Server Settings → Roles → right-click the role → *Copy Role ID*). This is `STAFF_ROLE_ID`.
   - If the role gets mentioned but nobody is notified, turn on *Allow anyone to @mention this role* for it.

3. **A private staff channel**, e.g. `#shark-tank`. Alerts are posted here and commands are typed here.
   - **Lock this channel down to staff.** The bot does not check roles: **anyone who can post in this channel can run `!shark` and `!unshark`**. The channel's permissions are the only access control. Deny *View Channel* to `@everyone`, then allow it for the staff role and for the bot.
   - The bot ignores commands typed in any other channel.
   - Copy the channel ID (right-click the channel → *Copy Channel ID*). This is `DISCORD_CHANNEL_ID`.

4. **A webhook in that channel** for the monitor's alerts: Channel settings → Integrations → Webhooks → *New Webhook*. Name it (e.g. "Greedy Shark") and *Copy Webhook URL*. This is `DISCORD_WEBHOOK_URL`.
   - You can point the webhook at a different channel than the commands, but staff will usually want alerts and commands in the same place.

5. **A bot application** for the commands:
   1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and create a new application.
   2. In the **Bot** tab, click *Reset Token* and copy the token. This is `DISCORD_BOT_TOKEN`. Treat it like a password.
   3. Still in the **Bot** tab, under *Privileged Gateway Intents*, enable **Message Content Intent**. Without it the bot connects but never sees commands.
   4. In the **OAuth2** tab's *URL Generator*, check the `bot` scope, then these bot permissions: **View Channels**, **Send Messages**, **Read Message History**.
   5. Open the generated URL in a browser and add the bot to your server.
   6. Make sure the bot can see and post in the staff channel from step 3. If that channel is private, add the bot (or its role) to the channel's permissions explicitly.

### 3. Set up Azuracast

1. **Find your station's shortcode.** It's the short name in your station's URLs, e.g. `my_station` in `https://azuracast.example.com/public/my_station`. The numeric station ID also works. This is `AZURACAST_STATION_ID`.
2. **Create an API key**: user menu (top right) → *My API Keys* → *Add API Key*. This is `AZURACAST_API_KEY`.
   - The key acts with the permissions of the Azuracast user who created it. That user's role needs these station permissions: *View Station Page*, *Manage Station Streamers*, and *Manage Station Broadcasting*. Without the last one, `!shark` can suspend a streamer but not disconnect them. The Shark reads now-playing data, lists streamers, enables or disables streamer accounts, and disconnects a live streamer.
   - A dedicated Azuracast user for the Shark, with a role limited to that station, is a good idea.
3. **Streamers/DJs** must be set up in Azuracast (Station → Streamers/DJs). `!shark` and `!unshark` work by toggling a streamer account's *enabled* flag, and use the numeric ID that `!streamers` lists.

### 4. Create `.env`

Create a file named `.env` in the project directory (next to `monitor_stream.py`). Both processes and Docker Compose read it. It holds secrets: it's already in `.gitignore`, so don't commit it, and `chmod 600 .env` is a good idea.

```dotenv
# --- Stream monitor ---
STREAM_URL=https://radio.example.com/listen/my_station/radio.mp3
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/123456789012345678/abcDEF...
STAFF_ROLE_ID=123456789012345678
CHECK_INTERVAL=60
SAMPLE_DURATION=10

# --- Azuracast API (used by both the monitor and the bot) ---
AZURACAST_BASE_URL=https://azuracast.example.com
AZURACAST_API_KEY=0123456789abcdef:0123456789abcdef0123456789abcdef
AZURACAST_STATION_ID=my_station

# --- Discord bot ---
DISCORD_BOT_TOKEN=your-bot-token
DISCORD_CHANNEL_ID=123456789012345678
GRACE_PERIOD_MINUTES=15
```

| Variable | Required? | Default | Used by | Meaning |
|---|---|---|---|---|
| `STREAM_URL` | yes | — | monitor | (Docker: goes in `stations/<name>.env`, not `.env`.) The public audio stream to sample (anything ffmpeg can open, usually an Icecast/Shoutcast `.mp3` or `.aac` URL). |
| `DISCORD_WEBHOOK_URL` | yes | — | monitor | Webhook that alerts and status messages are posted to. |
| `STAFF_ROLE_ID` | yes | — | monitor | Numeric ID of the role to `@`-mention on alerts. |
| `CHECK_INTERVAL` | no | `60` | monitor | Seconds to sleep between checks. The alert thresholds are counted in checks and assume a 60-second interval (2 checks = 2 minutes, and so on), so changing this stretches or shrinks every threshold proportionally. Leave it at 60 unless you mean that. |
| `SAMPLE_DURATION` | no | `10` | monitor | Seconds of audio to capture on each check. |
| `AZURACAST_BASE_URL` | yes* | — | both | Base URL of Azuracast, no trailing slash. |
| `AZURACAST_API_KEY` | yes* | — | both | API key from step 3. |
| `AZURACAST_STATION_ID` | yes* | — | monitor | Station shortcode or numeric ID. (Docker: goes in `stations/<name>.env`, not `.env`; the bot reads `azuracast_station_id` from `stations.json`.) |
| `DISCORD_BOT_TOKEN` | yes (bot) | — | bot | Bot token from the Developer Portal. The bot refuses to start without it. |
| `DISCORD_CHANNEL_ID` | yes (bot) | — | bot | Channel the bot accepts commands in. The bot refuses to start without it. |
| `GRACE_PERIOD_MINUTES` | no | `15` | bot | How long `!working-on-it` pauses monitoring. |
| `STATION_NAME` | no | empty | monitor | Station name; alerts are prefixed with it. Set in `stations/<name>.env`; must match the name in `stations.json`. |
| `STATE_DIR` | no | `.` | monitor | Directory holding the monitor's three state files. `/state` under Docker. |
| `STREAMERS_ENABLED` | no | `true` | monitor | Set to `false` (or `0`, `no`) for a station without streamers; the monitor then skips polling Azuracast for a live streamer. |
| `STATIONS_FILE` | no | `stations.json` | bot | Path to the station list, relative to the bot's working directory (`/app` in the container). |

\* If the Azuracast settings are missing, the monitor still runs but can't tell whether a streamer is connected, so it always applies the no-streamer rule. The streamer commands in the bot won't work.

Each check takes roughly `CHECK_INTERVAL + SAMPLE_DURATION` seconds plus the API round-trip. With the recommended values, "2 minutes" of silence is really about 2½ minutes of wall-clock time.

Older versions also read `FFMPEG_TIMEOUT`, `MIN_RMS_THRESHOLD`, `MIN_VARIANCE_THRESHOLD`, and `ALERT_COOLDOWN`. These are no longer used and can be deleted from existing `.env` files.

### 5. Run it with Docker Compose (recommended)

From the project directory:

```bash
# FIRST, follow "Multiple stations" below: create stations/<name>.env from the
# examples, create stations.json, and (if upgrading) migrate the old state files.

# Check the config, build, start, and watch until healthy (recommended)
./deploy.sh

# Only run the checks; change nothing
./deploy.sh --check

# By hand instead: the bot and the `one` monitor...
docker compose up -d --build
# ...plus the secondary stations' monitors (pulse, inner, outer)
docker compose --profile secondary up -d --build

# Watch the logs
docker compose logs -f

# Stop
docker compose down
```

This builds one image (Python 3.10 + ffmpeg) and starts the `monitor-one` container plus one `bot` container (and, with `--profile secondary`, one `monitor-<station>` container for each of the other stations) (names are prefixed with the compose project name, which defaults to the directory name). They use host networking, restart automatically unless stopped, and share state through bind-mounted directories under `state/`. See "Multiple stations" below for the per-station setup.

Notes:
- The containers get `.env` (and, for monitors, `stations/<name>.env`) at startup through `env_file`; they are not baked into the image. After editing them, run `docker compose up -d` again to recreate the containers.
- `deploy.sh` refuses to deploy if `.env`, `stations.json`, or a listed station's `stations/<name>.env` is missing or is a directory, if old single-station state files are still in the project root, or if `docker compose config` fails. It adds `--profile secondary` when `stations.json` lists any station other than `one` (the profile starts all three secondary monitors, so all three env files must exist). The bot and the watcher read `stations.json` only at startup, so `deploy.sh` puts the file's SHA-256 in a label on both. When the file changes, the label changes and `up` recreates them; when it hasn't, they're left running. A plain `docker compose up` doesn't set the hash, so it recreates both once; the next `./deploy.sh` does the same. After `up` it watches the containers: any restart fails the deploy at once and prints the last log lines; otherwise it succeeds once `check_shark_health.sh` passes and at least `DEPLOY_SETTLE` seconds (default 60) have gone by, and gives up after `DEPLOY_TIMEOUT` seconds (default 180). Exit codes: 0 deployed and healthy, 1 checks failed (nothing deployed) or not healthy in time, 2 `up` failed or a container would not stay up.
- The `watcher` container stops any Shark container that crashes 5 times within 30 minutes and posts "The Shark has crashed N times, someone needs to go look at it." to the Shark channel with a staff ping, the container's name, and its last log line (with secrets and webhook tokens replaced by `[redacted]`; values shorter than 8 characters are not treated as secrets). Crashes while the Azuracast API isn't answering don't count, so an Azuracast outage never gets a container stopped. A crash is any restart by Docker's restart policy (the container's restart count going up), so a deliberate stop, restart, or `./deploy.sh` never counts. It only stops a container once its message has been delivered; if Discord can't be reached it keeps retrying and leaves the container running. A container it stopped stays stopped until someone fixes the cause and runs `./deploy.sh`. It needs the Docker socket, which gives it root-equivalent control of Docker on the host. It writes `state/.watcher_heartbeat` every 30 seconds; if that goes stale for 5 minutes, the bot posts "The crash watcher has stopped; someone needs to go look at it." once.
- The `watcher` also handles outages. When every station listed in `stations.json` has stopped answering for 2 checks, it asks Azuracast's `/api/status`. If that doesn't answer either, it posts "Azuracast appears to be down. Going to once-every-fifteen-minutes check mode and will restart monitoring when it is up." once (with a staff ping) and re-checks every 15 minutes. With 2 or more stations and the API answering, it instead pings staff every 15 minutes that every station's stream is down, with each station's stream-server and AutoDJ status. With only one station and the API answering, it does nothing and the monitor alerts as usual. While an outage lasts it keeps a pause flag (`state/<station>/.alerts_paused`) that stops the monitors' own alerts; the flag expires after 20 minutes unless the watcher renews it, so a dead watcher can't leave monitoring muted. As soon as any stream answers it removes the flags and posts "monitoring resumed". Every one of these messages is retried every 30 seconds until Discord accepts it. A monitor whose stream isn't answering holds its first alert one extra minute only while Azuracast's API is also down, so the watcher's single message comes first.
- `check_shark_health.sh` reports the status, health, and restart count of every container in the compose project. It exits 0 when everything is healthy, 1 when something is running but unhealthy, and 2 when any container is not running, so you can run it from cron.

### Multiple stations

One bot and one monitor per station. Setup:

1. Put the settings shared by every station (webhook, bot token, Azuracast URL and key, staff role) in `.env`. Secrets belong only there, never in `stations/*.env`.
2. For each station, copy `stations/<name>.env.example` to `stations/<name>.env` and fill it in. It sets `STATION_NAME`, `STREAM_URL`, `AZURACAST_STATION_ID`, `STATE_DIR=/state`, and `STREAMERS_ENABLED`. It is loaded after `.env`, so it overrides it. The shortcodes and stream URLs in the pulse, inner, and outer examples are placeholders: confirm them against Azuracast.
3. Copy `stations.json.example` to `stations.json`. The bot reads it (path from `STATIONS_FILE`) to learn the station names and where each station's state lives. At most one station may have `"streamers_enabled": true`; the streamer commands apply to that one.
4. **Create `stations.json` before the first `up`.** The bot's bind mount points at it; if the file does not exist, Docker creates a *directory* with that name and the bot crash-loops with "cannot read file" (this happened in production on 2026-12-11). `deploy.sh` checks for it.
5. **Move the two station-specific settings out of `.env`.** If your `.env` came from an older single-station install it still holds `STREAM_URL` and `AZURACAST_STATION_ID` for the main station. Move just those two settings into `stations/one.env` and delete them from `.env`. A station env file that omits them then fails loudly instead of silently inheriting the main station's stream. Leave `AZURACAST_API_KEY` and the other secrets in `.env`; the bot reads only that file.
6. Start with `./deploy.sh` (or `docker compose up -d --build`).

**Running fewer than four stations.** `docker compose up -d` starts only the `one` monitor and the bot: the pulse, inner, and outer monitors are in the Compose profile `secondary`. Add `--profile secondary` (or set `COMPOSE_PROFILES=secondary` in the environment or in `.env`) to start them too, for example `docker compose --profile secondary up -d`. The bot waits only for the `one` monitor. `stations.json` may list only the stations that actually exist, so a single-station install lists just `one`. Note that `docker compose down` only stops services whose profile is active, so use the same `--profile` flag with `down`. Profile behaviour is written from memory of Docker Compose and is **unverified until run on the test server**.

State layout: each monitor mounts `./state/<name>` as `/state` and keeps its three state files there. The bot mounts the whole `./state` directory and finds each station's files via `state_dir` in `stations.json` (for example `/state/one`). To add a station, add a `monitor-<name>` service to `docker-compose.yml`, a `stations/<name>.env`, and a `stations.json` entry; give the new service `profiles: [secondary]` like the other secondary monitors (the bot's `depends_on` lists only the `one` monitor).

**Separate test stack.** `docker compose -p <project> up -d` starts a second, independent stack: there are no fixed container names, so nothing collides with production. Run it from its own checkout or directory with its **own** `.env` containing a test Discord webhook, bot token, and channel, and its own `state/`. Never reuse production webhooks in a test stack, or a test run can post to a production channel.

**Migrating an existing single-station install.** Do these in order:

1. **Stop the old stack first.** From the project directory, with the OLD `docker-compose.yml` still in place (before pulling the new code or moving any state files), run `docker compose down`. The old service was called `monitor` (container `greedy-shark-monitor`); the new file has no such service, so if you skip this, `docker compose up -d` leaves the old container running as an orphan (Compose only warns), and you get duplicate, unprefixed alerts reading the old mounts. If you already pulled the new code, `docker compose up -d --remove-orphans` is the fallback. This behaviour is from memory and is to be verified on the test server.
2. Pull the new code.
3. Move the old state files into the new layout (this keeps the list of suspended streamers):

```bash
mkdir -p state/one && mv .grace_period_until .auto_suspended_streamers .monitor_state state/one/
```

Without this, Docker creates empty `state/<name>` directories and the monitors start with empty state; the old root-level files are simply ignored.
4. Create `stations/one.env`, `stations.json`, and the other files as above (including moving `STREAM_URL` and `AZURACAST_STATION_ID` out of `.env`), then `./deploy.sh`, which refuses to start while old state files are still in the project root.

### Bot commands per station

`!woi` (`!working-on-it`), `!cg` (`!cancel-grace`), `!gs` (`!grace-status`), and `!shark-status` always take a station name, even on a single-station install: type `!woi one`, `!gs pulse`, and so on. The bot refuses rather than guessing when the name is missing or unknown. Each station has its own grace period. A grace period silences that station's alerts whether or not a streamer is connected. The streamer commands (`!streamers`, `!shark`, `!unshark`, `!sharked`, `!retrack`) apply only to the one streamers-enabled station.

### 5 (alternative). Run it directly with Python

```bash
sudo apt-get install ffmpeg          # or your platform's equivalent
python3 -m venv monitor-venv
. monitor-venv/bin/activate
pip install -r requirements.txt

# The state files must exist in the project directory
touch .grace_period_until .auto_suspended_streamers .monitor_state

# The bot always needs a station list. For a single station, create stations.json:
cat > stations.json <<'JSON'
[
  {"name": "one", "state_dir": ".", "azuracast_station_id": "my_station", "streamers_enabled": true}
]
JSON

# Run both, from the project directory, in separate terminals or under systemd/tmux
python monitor_stream.py
python grace_period_bot.py
```

`stations.json` is required by the bot (it refuses to start without it), and `state_dir` must be the directory the monitor uses as `STATE_DIR` (`.` here, matching the monitor's default). The `.env` file for a Python install holds everything, including `STREAM_URL` and `AZURACAST_STATION_ID`; set `STATION_NAME=one` there too if you want alerts prefixed. Even with one station, the bot commands need the station name: `!woi one`.

Both processes look for `.env` and the state files in the **current working directory**, so start them from the project directory. Under systemd, set `WorkingDirectory=` to the project directory.

### 6. Verify the installation

When everything is wired up correctly:

1. The webhook posts **"🦈 Greedy Shark is active"** when the monitor starts. If it doesn't, check `STREAM_URL` and `DISCORD_WEBHOOK_URL`, and look at the monitor log.
2. The bot posts **"Greedy Shark is now online and monitoring!"** in the staff channel. If the log says `Could not find channel`, the channel ID is wrong or the bot can't see that channel.
3. `!shark-help` in the staff channel gets a reply. If the bot is online but silent, Message Content Intent is probably off.
4. `!streamers` lists your Azuracast streamers. If it doesn't, check the Azuracast settings and the API key's permissions.
5. While audio is playing, the monitor log shows a line like `Analyzed audio - RMS: …` once a minute.
6. Optional: `python staff_ping_test.py` sends a test alert that `@`-mentions the staff role, so that you can confirm the ping actually reaches people.

## How it Works

Greedy Shark uses a state machine to monitor your stream with two different rulesets:

### 2-minute rule
When no live streamer/DJ is connected to Azuracast, the Shark applies the standard broadcast rule: **2 consecutive minutes of silence triggers an alert**, and it **repeats every 2 minutes** until audio comes back — with no streamer on, dead air means something is actually broken.

In these cases, a site admin will need to log in to Azuracast and try to determine what the issue is (or if the server machine itself has gone down).

### Streamer Connected (escalating alerts)
This catches situations where the streamer has fallen asleep or walked away, forgetting they're still connected (it happens!). When a live streamer is connected, the Shark escalates instead of alerting once:

- **2 minutes of silence**: Sends a "Silence detected" heads-up naming the streamer
- **4 minutes of silence**: Sends a warning "Action may be needed soon" with the exact command to use, e.g. `!shark 15`, if needed
- **6 minutes of silence**: Sends a staff alert that action is required, again with the `!shark` command, and repeats it every 2 minutes until audio returns or the streamer disconnects

The Shark finds the live streamer's ID by matching the name Azuracast reports against the streamer list (display name first, then username). If it can't find exactly one match, the alerts say to use `!streamers` to look the ID up instead.

The Shark does not auto-suspend when a streamer is connected — staff use `!shark` to manually suspend when they judge it necessary. `!shark` both disables the streamer's account and disconnects them if they're live. If the disconnect fails, run `!shark` again to retry it. The suspension lasts until `!unshark`, even if the station is set to re-enable streamers some time after a disconnect.

### Audio Detection Resets Timer
Any time audio is detected, all timers reset. This means streamers can make "please stand by" announcements or play brief audio clips to keep their connection active while working through issues.

### Re-enabling Suspended Streamers
When a streamer is suspended via `!shark`, the Shark tracks this. Staff can manage these suspensions with Discord commands:

- **`!streamers`** - List all streamers registered in Azuracast and their ID number
- **`!sharked`** - List all streamers currently suspended via `!shark`
- **`!unshark <id>`** - Re-enable any suspended streamer by their Azuracast ID
- **`!retrack <id>`** - Add a streamer who was disabled directly in Azuracast to the `!sharked` list

It's probably safest to not `!unshark` a streamer until they've actually checked in, or they have done it themselves. Most streaming software will keep trying to reconnect, so if you `!unshark` a streamer _before_ they've shut off their streaming software, you'll just end up with dead air again.

### Getting Help
Use `!shark-help` (or `!sharkhelp`) in Discord to see all available commands with usage examples. (Plain `!help` shows discord.py's generic command list instead.)

### State Transitions
- When `!working-on-it` is used, the monitor enters grace period mode
- When grace period expires, normal monitoring resumes
- A grace period silences alerts whether or not a streamer is connected. The monitor posts "Grace period activated" / "Grace period expired" messages for streamer-less stations too (naming the streamer only when one is connected; if a different streamer is on when grace expires, the message names the one who is on now)
- All silence counters reset on state transitions

The silence detection algorithm looks for zero-amplitude signals. The signal level is hardcoded, as it has proven reliable for detecting true silence versus very quiet audio. A failure to fetch audio from the stream at all also counts as a silent check.

## Running Tests

The project includes unit tests that don't require a running Azuracast instance or Discord:

```bash
# Install test dependencies
pip install -r requirements.txt

# Run all tests
pytest -v

# Run one file or test class
pytest test_monitor.py::TestMonitorContext -v

# Run with coverage report (requires pytest-cov)
pytest --cov=monitor_stream --cov=grace_period_bot --cov-report=term-missing
```

The test suite covers:
- `test_monitor.py`: the monitor state machine, silence handling for each state, alert cadence, grace period and state-file handling, and full lifecycle scenarios
- `test_bot.py`: every bot command handler
- `test_notifier.py`: the Discord and file notifiers
- `test_azuracast_client.py`: identifying the live streamer from Azuracast's API responses

All external dependencies (Azuracast API, Discord webhooks, file I/O) are mocked, so tests run quickly and reliably without network access.
