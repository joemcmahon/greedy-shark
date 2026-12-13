# Outage Handling — Design

Date: 2026-12-13. Status: revised after pushback review; awaiting approval. The crash watcher (part 1) is deployed (1451f79).

Part 2 of 2. Builds on the watcher container from `2026-12-13-crash-watcher-design.md` (part 1); everything there (compose service, Docker access, notifier, heartbeat, crash tracking) exists. `DiscordNotifier.send_staff_message` returns True only when Discord accepted the message; part 1 retries undelivered messages every poll, and so does this part.

## Why

When Azuracast itself goes down, every monitor sees an unreachable stream, counts it as silence, and posts its own staff-pinging "Stream silent!" alert every 2 minutes, which buries the real cause. An outage should produce one clear message in the Shark's channel.

## Goals

1. **Azuracast down → one message, slow checks.** When every station's stream stops answering and the Azuracast API does not answer either, the watcher posts once: "Azuracast appears to be down. Going to once-every-fifteen-minutes check mode and will restart monitoring when it is up." It pauses the monitors' alerts, checks every 15 minutes, and when Azuracast answers again, resumes monitoring and posts that it has.
2. **Azuracast up, all stations down → staff pinged every 15 minutes (only with 2+ stations).** When two or more stations are configured and every stream stops answering but the API does answer, the watcher posts with a staff ping that Azuracast is up but every station's stream is down and someone needs to look, including each station's `backend_running` / `frontend_running` from the API. It pauses the monitors' alerts and repeats the staff-pinging message every 15 minutes until a stream answers, then resumes monitoring and says so.
3. **One station down → unchanged.** If at least one station's stream answers, the watcher does nothing; the down station's monitor alerts exactly as today.
4. **Single-station installs (production today: radiospiral only).** Goal 1 applies with any number of stations. Goal 2 needs 2+ stations: with one station, if its stream is unreachable but the API answers, the watcher does nothing and the monitor alerts every 2 minutes as today (the main stream being down while Azuracast is up likely needs someone fast). When more stations are added, behaviour is goals 1–3 unchanged.
5. All triggers work whether or not anything has crashed.

## Non-goals

- No restarting of Azuracast or its stations; the watcher only reports.
- No change to the monitors' silence/dead-air logic or alert cadence for a stream that answers (that is still the monitors' job). The only cadence change is the one-check hold for unreachable-only runs while the Azuracast API is also not answering, described under "Monitor changes".

## Anti-goals

- It must never silence alerts for a station whose stream answers.
- It must never leave monitoring paused after streams are back: if the watcher dies or is removed while alerts are paused, monitoring must come back on its own (see "Pause flag").
- No duplicate floods: one message per outage episode (plus the 15-minute repeat in goal 2 only).
- No silent outage: muting alerts must never leave staff uninformed. Every outage and resume message is retried until Discord accepts it (see "Delivery").

## Constraints

- As part 1. Additionally the watcher reads `stations.json` (same file the bot reads) and every station's `.monitor_state`, and uses the Azuracast API key from `.env` for per-station status.

## Approaches considered

- **A. Extend the part 1 watcher (chosen).** Reads the monitors' state files to learn stream reachability; pauses alerts with a flag file.
- **C. Each monitor handles outages itself.** Rejected: four monitors would each post their own outage message.

## Design

### Monitor changes (small)

- `.monitor_state` gains `"stream_reachable": true|false` — false when the audio sample could not be retrieved at all (`sample_stream` returned `None`), true when audio bytes came back (silent or not) — and `"consecutive_unreachable_checks": N`, reset to 0 on any successful sample. Silence counting is unchanged.
- **Hold one check, only when Azuracast is down too.** When an alert is due on a check where the stream was unreachable and the current silent run consists only of unreachable checks, the monitor first calls `GET {AZURACAST_BASE_URL}/api/status` (10s timeout). If the API does not answer (error, timeout, non-200, or `online` not true), the monitor holds that alert for one check (and the repeat schedule shifts by the same one check), giving the watcher, which needs 2 consecutive unreachable checks, time to set the pause flag first. If the API answers, the monitor alerts on today's schedule: radiospiral keeps its 2-minute alert whenever Azuracast is up. The call is made only on these unreachable checks, never in normal running. A stream that answers but is silent alerts exactly as today; if a run mixes silent and unreachable checks, today's schedule applies. Accepted consequence: with 2+ stations, in the all-stations-down case (API up) the monitors' first alerts and the watcher's message can arrive in the same minute, once per outage.
- Before sending any message or alert, the monitor checks the pause flag (below). While it is valid, the monitor logs what it would have sent and sends nothing. Checks, state transitions, and state-file writes continue as normal, so the monitor resumes with an accurate picture.

### Pause flag

- A single file, `state/.alerts_paused`. Monitors currently mount only `./state/<name>`, so they need read access to it too; exact mount is the builder's call, but must not reintroduce a single-file bind mount of a path that may not exist.
- Content: JSON with `reason` (`azuracast_down` | `all_stations_down`), `since`, and `expires_at`.
- The watcher rewrites it on every check while paused, setting `expires_at` to now + 20 minutes (longer than the 15-minute check interval). Monitors ignore a flag whose `expires_at` has passed. So if the watcher dies mid-outage, monitoring resumes within 20 minutes with no human action.
- The watcher deletes it when streams are back.

### Watcher additions

1. **Outage detection (every 30 seconds).** Read every station's `.monitor_state` from `stations.json` (never `rstest`, Azuracast's test station, which is not in `stations.json`). A station counts as down when its state file is fresh (written within the last 3 minutes) and says `consecutive_unreachable_checks >= 2`. A stale or missing state file means "unknown" and blocks the all-down verdict (a crashed or stopped monitor must not trigger outage mode). If every station is down:
   - `GET {AZURACAST_BASE_URL}/api/status` (10s timeout). No answer, error, or `online` not true → **Azuracast down** (goal 1), any number of stations.
   - Otherwise, with 2+ stations → **all stations down** (goal 2); fetch `GET /api/station/{id}/status` (API key) for each station for the message. With 1 station → do nothing (goal 4).
   Write the pause flag immediately, then post (see "Delivery"). In the Azuracast-down case, monitors hold their first unreachable-stream alert until the 3rd check, so the flag is normally in place before any per-station alert.
2. **Outage mode.**
   - **Resume (every 30 seconds):** as soon as any station's state file is fresh and says `stream_reachable: true`, delete the flag and post "monitoring resumed". This keeps a returning stream from being muted (the anti-goal).
   - **API checks and messages (every 15 minutes):** in the Azuracast-down case, re-check `/api/status`; if the API is back but no stream answers yet, switch to the all-stations-down case with 2+ stations (post its message), or with 1 station delete the flag, post that Azuracast is back, and let the monitor alert as usual. In the all-stations-down case, repeat the staff-pinging message every 15 minutes.
   - Crash tracking (part 1) continues every 30 seconds throughout.
3. **Mounts.** The watcher additionally mounts `./state` and `./stations.json` read-only.

### Delivery

Every outage message (Azuracast down, all stations down, including each 15-minute repeat) and every resume message is sent with `send_staff_message` (or its no-ping equivalent) and checked for delivery. An undelivered message is retried on every 30-second poll until Discord accepts it. The pause flag is still written immediately, before the first attempt, so monitors don't alert first; the retries make sure staff are told even if the first post fails. If the episode ends before an outage message is delivered, the pending message is dropped and only the resume message is sent (retried the same way). The no-ping resume message needs a delivery result too, so `send_message` gains the same boolean return.

### Messages (all to `DISCORD_WEBHOOK_URL`, the Shark's channel)

- Azuracast down: staff ping once — "Azuracast appears to be down. Going to once-every-fifteen-minutes check mode and will restart monitoring when it is up."
- All stations down: staff ping every 15 min — "Azuracast is up, but every station's stream is down: someone needs to look at it." + per-station backend/frontend status.
- Resume: no ping — "Azuracast is back; monitoring resumed." / "Streams are back; monitoring resumed."

## Decided by the user

- All stations down → check the global Azuracast API to tell "Azuracast down" from "all stations down".
- Azuracast down → one message, 15-minute check mode, resume when up.
- Azuracast up but all stations down → keep pinging staff every 15 minutes.
- One station down → alerts as today.
- One message from the watcher, not one per monitor.
- Single station (option C): "Azuracast down" mode works with any number of stations; "all stations down" mode needs 2+.
- `rstest` (test station) is never monitored.
- Outage and resume messages are retried every 30 seconds until delivered; the flag still goes up immediately (pushback review issue 1).
- Monitors hold an unreachable-stream alert only when `/api/status` isn't answering; otherwise they alert on today's schedule (pushback review issue 2).

## My calls (correct as needed)

- Outage needs 2 consecutive unreachable checks; monitors hold their first unreachable-only alert by one check, only while the API is also down, to stay behind the watcher.
- Resume as soon as any stream answers (checked every 30 seconds); API checks and messages stay on the 15-minute cadence.
- Resume messages without a ping.
- Pause flag with a 20-minute expiry so a dead watcher can't leave monitoring muted.
- A stale/missing monitor state file blocks the all-down verdict.

## Left to the builder

- Exact mount layout for the pause flag (without a single-file bind mount of a possibly missing path). Suggested: the watcher writes the flag into each station's own state directory (`state/<name>/.alerts_paused`), which every monitor already mounts as `/state`, so no new mounts are needed.
- Module layout, logging, test structure.
