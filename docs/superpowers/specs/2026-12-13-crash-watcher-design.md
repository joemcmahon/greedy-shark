# Crash Watcher — Design

Date: 2026-12-13. Status: revised after pushback review; awaiting approval.

Part 1 of 2. Part 2, outage handling, builds on the watcher container this spec creates: see `2026-12-13-outage-handling-design.md`.

## Why

On 2026-12-11 a deploy left the bot crash-looping (`stations.json` was a directory). Docker's `restart: unless-stopped` restarted it 2,746 times over ~46 hours and nobody was told; staff only noticed because `!shark` stopped responding, and re-enabled a streamer by hand. A crash loop must produce one clear message in the Shark's channel instead of silence.

## Goal

**Crash loops are reported and stopped.** If a Shark container (the bot or any monitor) crashes 5 times within 30 minutes while Azuracast is up, the watcher stops it and posts, with a staff ping: "The Shark has crashed N times, someone needs to go look at it." The message names the container and includes its last error line.

## Non-goals

- No automatic recovery of a container the watcher has stopped. A person investigates and restarts it (`./deploy.sh`).
- No restarting of Azuracast or its stations.
- No change to the monitors' or the bot's behaviour beyond two small additions this spec requires: a timeout on every `DiscordNotifier` post, and the bot's watcher-heartbeat check (both below).
- No Discord commands for the watcher.
- Outage handling (Azuracast down / all stations down) is part 2.

## Anti-goals

- The watcher must never stop a container because of crashes caused by an Azuracast outage: crashes while the Azuracast API is unreachable do not count.
- The watcher must never post a secret to Discord (see "Message").
- The watcher must never hang: a stuck network call must not stop it watching (see "Timeouts").
- A dead or hung watcher must not go unnoticed (see "Watching the watcher").

## Constraints

- Lives in this repo and this compose stack; built from the same image; started by `deploy.sh`; covered by `check_shark_health.sh`.
- Reuses `DiscordNotifier` (`DISCORD_WEBHOOK_URL`, `STAFF_ROLE_ID` from `.env`) and the Azuracast base URL from `.env`. Secrets stay only in `.env`.
- Gets Docker access by mounting `/var/run/docker.sock` (as the discord-az-monitor restarter on this host already does). This gives the container root-equivalent control of Docker on the host; accepted.
- Python 3.10, tests run by CI as today. Docker access and HTTP go behind small injectable interfaces so the logic is testable without Docker or network, like `FileNotifier` for Discord.

## Approaches considered

- **A. Watcher container in the Shark's compose stack (chosen).** Python service, same image, Docker socket. Deployed and health-checked with everything else; reuses the notifier. Cost: Docker socket access.
- **B. Host cron script (bash + docker + curl).** No socket in a container, but outside compose and `deploy.sh`, can't reuse the Python notifier, and crash-window tracking in bash is fragile.
- **C. Each container reports its own crashes.** Rejected: a crashing container can't reliably report its own crash (this week's bot died before connecting to anything).

## Design

### Watcher loop (every 30 seconds)

For each container in the compose project except the watcher itself, record each new crash (Docker `die` events with non-zero exit, or `RestartCount` increases — builder's choice) with a timestamp. Count only crashes that happened while the Azuracast API was answering: when a crash is seen, `GET {AZURACAST_BASE_URL}/api/status` (10s timeout); no answer, an error, or `online` not true means the crash is not counted. When a container reaches 5 counted crashes within a sliding 30-minute window: stop it (`docker stop`, which also keeps `unless-stopped` from restarting it), post the crash message, and forget its history. A container the watcher stopped is not touched again until someone starts it.

### Message (to `DISCORD_WEBHOOK_URL`, the Shark's channel)

Staff ping — "The Shark has crashed N times, someone needs to go look at it." + container name + last error line from its logs.

**Redaction.** Before posting, the error line is redacted: every non-empty value from `.env` is replaced with `[redacted]`, and anything matching a Discord webhook path (`/api/webhooks/<id>/<token>`) has its id and token replaced too. The redacted line, never the raw one, is what is posted. Tests must cover a line containing the webhook URL (as produced by a failed post: `requests` errors include the full URL path) and a line containing another `.env` value.

### Timeouts

Every network call the watcher makes has a timeout: Discord posts, Azuracast API calls, and Docker API calls (10 seconds unless a call needs longer, e.g. a Docker event stream, which must still be bounded so the loop keeps running). `DiscordNotifier` is changed to pass `timeout=10` on every post, so the monitors and the bot get the same protection; a test asserts the timeout is passed.

### Watching the watcher

- The watcher writes its heartbeat file into `./state/` (e.g. `state/.watcher_heartbeat`), which the bot already mounts, touching it every loop.
- The bot checks it every few minutes. If the file is missing or older than 5 minutes, the bot posts once (staff ping) to the Shark channel: "The crash watcher has stopped; someone needs to go look at it." It posts again only after the heartbeat has been fresh and then gone stale again (one message per episode). On bot start-up, a missing file is given a grace period (e.g. 5 minutes) so a fresh deploy doesn't trigger it.
- The watcher watches the bot's crashes; the bot watches the watcher's heartbeat. If both are down at once nothing reports it; normally the watcher reports the bot's crash first.

### Compose, deploy, health

- New service `watcher` (`command: python watcher.py`, `env_file: [.env]`, mounts `/var/run/docker.sock` and `./state`). Needs a Docker client in the image: the `docker` Python SDK in `requirements.txt` (builder may choose another way that doesn't add the CLI to the image).
- Healthcheck: healthy if the heartbeat file was touched within 2 minutes.
- `deploy.sh`'s watch phase covers it automatically (it watches every container in the project).

## Decided by the user

- Approach A.
- Restart up to a limit when Azuracast is up, then the crash message (limit TBD by user).
- Crash watcher first; outage handling is a separate, later spec.
- Redact `.env` values and webhook paths from the posted error line (review issue 1).
- Timeouts on every network call, including a fix to `DiscordNotifier` (review issue 2).
- The bot watches the watcher's heartbeat and posts once when it goes stale (review issue 3).

## My calls (correct as needed)

- Crash limit 5 in a sliding 30 minutes; crashes during an API outage don't count.
- Crash message includes the last error line and pings staff.

## Left to the builder

- Docker event stream vs polling `RestartCount`; how to fetch a container's last error line.
- Module layout, logging, test structure.
