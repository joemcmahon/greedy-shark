import os
import shutil
import subprocess
import tempfile
import time
import logging
import requests
import numpy as np
import json
import sys
from io import BytesIO
from pydub import AudioSegment
from dotenv import load_dotenv
from enum import Enum
from datetime import datetime

from azuracast_client import AzuracastClient, azuracast_up
from notifier import DiscordNotifier, Notifier, PausableNotifier
from station import state_paths

def parse_bool_env(value, default=True):
    """Parse a boolean env value: false only for false/0/no (any case, stripped).

    None (variable unset) gives `default`; any other value is true.
    """
    if value is None:
        return default
    return value.strip().lower() not in ("false", "0", "no")


# Config from environment
load_dotenv()
STREAM_URL = os.getenv("STREAM_URL")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL", 60))  # alert thresholds below assume 60s
SAMPLE_DURATION = int(os.getenv("SAMPLE_DURATION", 10))
STAFF_ROLE_ID = os.getenv("STAFF_ROLE_ID")

# Azuracast API Configuration
AZURACAST_BASE_URL = os.getenv("AZURACAST_BASE_URL")
AZURACAST_API_KEY = os.getenv("AZURACAST_API_KEY")
AZURACAST_STATION_ID = os.getenv("AZURACAST_STATION_ID")

# Per-station identity and state location
STATE_DIR = os.getenv("STATE_DIR", ".")
STATION_NAME = os.getenv("STATION_NAME", "")
STREAMERS_ENABLED = parse_bool_env(os.getenv("STREAMERS_ENABLED"))

_PATHS = state_paths(STATE_DIR)

# Grace period configuration
GRACE_PERIOD_FILE = _PATHS.grace

# Auto-suspension tracking
AUTO_SUSPENDED_FILE = _PATHS.suspended

# Monitor state tracking (shared with bot)
MONITOR_STATE_FILE = _PATHS.monitor_state


def ensure_state_dir(state_dir=None):
    """Create the state directory if it does not exist."""
    os.makedirs(state_dir or STATE_DIR, exist_ok=True)

# Logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')

# State machine for monitoring modes
class MonitorState(Enum):
    NO_STREAMER = "no_streamer"           # No streamer connected, 2-minute rule
    STREAMER_ACTIVE = "streamer_active"   # Streamer connected, escalating 2/4/6-minute alerts
    GRACE_PERIOD = "grace_period"         # Alerts paused by a grace period, with or without a streamer

import atexit
import signal

def kill_handler(*args):
    sys.exit(0)


def check_grace_period_active(path=None):
    """
    Check if a grace period is currently active by reading the timestamp file.
    Returns True if grace period is active, False otherwise.
    """
    path = path or GRACE_PERIOD_FILE
    try:
        if not os.path.exists(path):
            return False

        with open(path, 'r') as f:
            content = f.read().strip()

        # Empty file means no grace period
        if not content:
            return False

        timestamp = float(content)

        expiration = time.time()
        if timestamp > expiration:
            return True
        else:
            # Grace period expired, clean up the file
            os.remove(path)
            return False

    except Exception as e:
        logging.error(f"Error checking grace period: {e}")
        return False


def check_and_fix_suspended_file_path(path=None):
    path = path or AUTO_SUSPENDED_FILE
    if os.path.exists(path) and not os.path.isfile(path):
        logging.warning(
            "'%s' is a directory, not a file — removing it so the bot can start cleanly",
            path,
        )
        shutil.rmtree(path)


def load_auto_suspended_streamers(path=None):
    """
    Load the list of auto-suspended streamers from file.
    Returns dict: {streamer_id: {name, suspended_at, reason}}
    """
    path = path or AUTO_SUSPENDED_FILE
    if os.path.exists(path) and not os.path.isfile(path):
        raise RuntimeError(
            f"'{path}' exists but is a directory, not a file — "
            "remove it and restart the bot"
        )
    try:
        if not os.path.exists(path):
            return {}

        with open(path, 'r') as f:
            return json.load(f)

    except Exception as e:
        logging.error(f"Error loading auto-suspended streamers: {e}")
        return {}


def save_auto_suspended_streamers(suspended_dict, path=None):
    """
    Save the list of auto-suspended streamers to file.
    """
    path = path or AUTO_SUSPENDED_FILE
    if os.path.exists(path) and not os.path.isfile(path):
        raise RuntimeError(
            f"'{path}' exists but is a directory, not a file — "
            "remove it and restart the bot"
        )
    try:
        with open(path, 'w') as f:
            json.dump(suspended_dict, f, indent=2)

    except Exception as e:
        logging.error(f"Error saving auto-suspended streamers: {e}")


def add_auto_suspended_streamer(streamer_id, streamer_name, reason="staff action", path=None):
    """
    Add a streamer to the auto-suspension tracking list.
    """
    path = path or AUTO_SUSPENDED_FILE
    suspended = load_auto_suspended_streamers(path)
    suspended[str(streamer_id)] = {
        "name": streamer_name,
        "suspended_at": datetime.now().isoformat(),
        "reason": reason
    }
    save_auto_suspended_streamers(suspended, path)
    logging.info(f"Added {streamer_name} (ID: {streamer_id}) to auto-suspended list")


def remove_auto_suspended_streamer(streamer_id, path=None):
    """
    Remove a streamer from the auto-suspension tracking list.
    Returns True if removed, False if not found.
    """
    path = path or AUTO_SUSPENDED_FILE
    suspended = load_auto_suspended_streamers(path)
    streamer_id_str = str(streamer_id)

    if streamer_id_str in suspended:
        del suspended[streamer_id_str]
        save_auto_suspended_streamers(suspended, path)
        logging.info(f"Removed streamer ID {streamer_id} from auto-suspended list")
        return True

    return False


def grab_audio_sample(url, duration):
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-t", str(duration),        # 5 seconds capture
        "-i", url,
        "-f", "wav",
        "-ac", "1",
        "-ar", "44100",
        "pipe:1"
    ]

    try:
        logging.debug("Running ffmpeg command:", " ".join(cmd))
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
            check=False
        )
        logging.debug(f"ffmpeg exited with code {proc.returncode}")
        if proc.stdout:
            logging.debug(f"ffmpeg stdout length: {len(proc.stdout)} bytes")
        if proc.stderr:
            logging.debug("ffmpeg stderr output:")
            logging.debug(proc.stderr.decode(errors='replace'))
        else:
            logging.debug("No ffmpeg stderr output.")
        if proc.returncode != 0:
            return None
        return proc.stdout
    except subprocess.TimeoutExpired:
        logging.error("ffmpeg command timed out.")
        return None
    except Exception as e:
        logging.error(f"Exception running ffmpeg: {e}")
        return None


def analyze_audio(wav_bytes: bytes) -> tuple[bool, dict | None]:
    """Returns (is_active, alert_info). alert_info is None when audio is present."""
    if not wav_bytes:
        return False, {"reason": "No audio data received.", "rms": None, "variance": None}
    audio = AudioSegment.from_file(BytesIO(wav_bytes), format="wav")
    samples = np.array(audio.get_array_of_samples()).astype(float)

    if len(samples) == 0:
        return False, {"reason": "Audio sample is empty.", "rms": None, "variance": None}

    rms = float(np.sqrt(np.mean(samples**2)))
    variance = float(np.var(samples))
    logging.info(f"Analyzed audio - RMS: {rms:.2f}, Variance: {variance:.2f}")

    if np.max(np.abs(samples)) == 0:
        return False, {"reason": "Stream is completely silent (zero amplitude)",
                       "rms": rms, "variance": variance}

    return True, None


SILENCE_ALERT_LEVEL = 2 # 2 x 60s = 2 minutes (no streamer threshold)
NO_STREAMER_REPEAT_INTERVAL = 2  # dead air with no streamer: re-alert every 2 checks
STREAMER_DETECT_THRESHOLD = 2  # 2 x 60s = 2 minutes
STREAMER_WARNING_THRESHOLD = 4  # 4 x 60s = 4 minutes
STREAMER_URGENT_THRESHOLD = 6  # 6 x 60s = 6 minutes; staff-action alerts start here
STREAMER_REPEAT_INTERVAL = 2  # repeat staff alert every 2 checks after suspend threshold


class MonitorContext:
    """Holds the state machine context and injectable dependencies."""
    def __init__(self, notifier: Notifier, azuracast: AzuracastClient,
                 sample_fn, streamers_enabled: bool = True, api_check=None) -> None:
        self.streamers_enabled = streamers_enabled
        # Called once per unreachable-only silent run (see decide_alert_offset);
        # None means "assume Azuracast is up" (no hold).
        self.api_check = api_check
        self.consecutive_unreachable_checks = 0
        self.stream_reachable = None
        self.alert_offset = 0
        self.offset_decided = False
        self.notifier = notifier
        self.azuracast = azuracast
        self.sample_fn = sample_fn
        self.state = MonitorState.NO_STREAMER
        self.consecutive_silent_checks = 0
        self.streamer_id = None
        self.streamer_name = None
        self.warning_sent = False

    def reset_counters(self):
        self.consecutive_silent_checks = 0
        self.consecutive_unreachable_checks = 0
        self.alert_offset = 0
        self.offset_decided = False
        self.warning_sent = False

    def schedule_checks(self) -> int:
        """The silent-check count the alert schedule runs on (held runs lag by one)."""
        return self.consecutive_silent_checks - self.alert_offset

    def clear_streamer_info(self):
        self.streamer_id = None
        self.streamer_name = None


def determine_next_state(ctx, is_streamer_connected, grace_period_active):
    """
    Determine the next state based on current state and conditions.
    Returns the new state or None if no transition needed.
    """
    current = ctx.state

    if current == MonitorState.STREAMER_ACTIVE and grace_period_active:
        return MonitorState.GRACE_PERIOD

    # Grace applies even with no streamer connected (silences alerts)
    if current == MonitorState.NO_STREAMER and grace_period_active:
        return MonitorState.GRACE_PERIOD

    if current == MonitorState.GRACE_PERIOD:
        if grace_period_active:
            return None  # Stay put; do not drop to NO_STREAMER and flap
        return MonitorState.STREAMER_ACTIVE if is_streamer_connected else MonitorState.NO_STREAMER

    if current == MonitorState.NO_STREAMER and is_streamer_connected:
        return MonitorState.STREAMER_ACTIVE

    if current == MonitorState.STREAMER_ACTIVE and not is_streamer_connected:
        return MonitorState.NO_STREAMER

    return None  # No transition


def handle_state_transition(ctx, new_state, streamer_name=None, streamer_id=None):
    """Execute a state transition with logging and counter resets."""
    previous_state = ctx.state
    ctx.state = new_state
    ctx.reset_counters()

    logging.info(f"State transition: {previous_state.value} -> {new_state.value}")

    # Handle transition-specific actions
    if new_state == MonitorState.GRACE_PERIOD and previous_state == MonitorState.STREAMER_ACTIVE:
        ctx.notifier.send_message(f"Grace period activated for '{ctx.streamer_name}'. Monitoring paused.")

    elif new_state == MonitorState.GRACE_PERIOD and previous_state == MonitorState.NO_STREAMER and streamer_name is None:
        ctx.notifier.send_message("Grace period activated. Monitoring paused.")

    elif new_state == MonitorState.STREAMER_ACTIVE and previous_state == MonitorState.GRACE_PERIOD:
        # The arguments are this pass's live poll; whoever is connected now is
        # the streamer, not whoever was connected when grace began.
        ctx.streamer_id = streamer_id
        ctx.streamer_name = streamer_name
        ctx.notifier.send_message(f"Grace period expired for '{ctx.streamer_name}'. Normal monitoring resumed.")

    elif new_state == MonitorState.STREAMER_ACTIVE and previous_state == MonitorState.NO_STREAMER:
        ctx.streamer_id = streamer_id
        ctx.streamer_name = streamer_name
        logging.info(f"Streamer connected: {streamer_name} (ID: {streamer_id})")

    elif new_state == MonitorState.GRACE_PERIOD and previous_state == MonitorState.NO_STREAMER:
        ctx.streamer_id = streamer_id
        ctx.streamer_name = streamer_name
        logging.info(f"Streamer connected: {streamer_name} (ID: {streamer_id})")

    elif new_state == MonitorState.NO_STREAMER:
        if previous_state == MonitorState.GRACE_PERIOD:
            ctx.notifier.send_message("Grace period expired. Normal monitoring resumed.")
        logging.info(f"Streamer disconnected: {ctx.streamer_name}")
        ctx.clear_streamer_info()


def handle_no_streamer_silence(ctx):
    """Handle silence detection when no streamer is connected."""
    checks = ctx.schedule_checks()
    if (checks >= SILENCE_ALERT_LEVEL
            and (checks - SILENCE_ALERT_LEVEL) % NO_STREAMER_REPEAT_INTERVAL == 0):
        ctx.notifier.send_alert(f"🚨 **Stream silent for {ctx.consecutive_silent_checks} minutes!** "
                                f"(No streamer connected)")


def shark_command_hint(ctx):
    """The command staff should run for the live streamer, or how to find it."""
    if ctx.streamer_id is not None:
        return f"`!shark {ctx.streamer_id}`"
    return "`!streamers` then `!shark <id>`"


def handle_streamer_active_silence(ctx):
    """Handle silence detection when a streamer is actively connected."""
    checks = ctx.schedule_checks()
    minutes = ctx.consecutive_silent_checks
    if checks == STREAMER_DETECT_THRESHOLD:
        ctx.notifier.send_alert(
            f"🔇 **Silence detected** - Streamer '{ctx.streamer_name}' has been silent "
            f"for {minutes} minutes.")
    elif checks == STREAMER_WARNING_THRESHOLD and not ctx.warning_sent:
        ctx.notifier.send_alert(
            f"⚠️ **Action may be needed soon** - Streamer '{ctx.streamer_name}' has been silent "
            f"for {minutes} minutes. Use {shark_command_hint(ctx)} "
            f"to suspend if needed.")
        ctx.warning_sent = True
    elif (checks >= STREAMER_URGENT_THRESHOLD
          and (checks - STREAMER_URGENT_THRESHOLD) % STREAMER_REPEAT_INTERVAL == 0):
        ctx.notifier.send_alert(
            f"🚨 **Staff action required** - Streamer '{ctx.streamer_name}' has been silent "
            f"for {minutes} minutes. Use {shark_command_hint(ctx)} to suspend.")


def handle_grace_period_silence(ctx):
    """Handle silence during grace period (no action, just logging)."""
    logging.info(f"⏸️ Grace period active. Silent checks: {ctx.consecutive_silent_checks} (monitoring paused)")


def handle_silence_by_state(ctx):
    """Route silence handling to the appropriate state handler."""
    if ctx.state == MonitorState.NO_STREAMER:
        handle_no_streamer_silence(ctx)
    elif ctx.state == MonitorState.STREAMER_ACTIVE:
        handle_streamer_active_silence(ctx)
    elif ctx.state == MonitorState.GRACE_PERIOD:
        handle_grace_period_silence(ctx)


def save_monitor_state(ctx, path=None):
    """Save current monitor state to file for bot access."""
    path = path or MONITOR_STATE_FILE
    try:
        state_data = {
            "state": ctx.state.value,
            "consecutive_silent_checks": ctx.consecutive_silent_checks,
            "streamer_name": ctx.streamer_name or "",
            "streamer_id": ctx.streamer_id,
            "stream_reachable": ctx.stream_reachable,
            "consecutive_unreachable_checks": ctx.consecutive_unreachable_checks,
            "timestamp": time.time()
        }
        with open(path, 'w') as f:
            json.dump(state_data, f)
    except Exception as e:
        logging.error(f"Error saving monitor state: {e}")


def decide_alert_offset(ctx):
    """Once per silent run: hold alerts one check if the stream and Azuracast are both down.

    Only for runs made entirely of unreachable checks, decided when the first
    alert would be due. The hold gives the watcher time to raise the pause flag
    before any per-station alert; when Azuracast is up there is no hold.
    """
    if ctx.offset_decided or ctx.consecutive_silent_checks == 0:
        return
    if ctx.consecutive_unreachable_checks != ctx.consecutive_silent_checks:
        ctx.offset_decided = True  # a silent-but-reachable check: today's schedule
        return
    if ctx.consecutive_silent_checks < SILENCE_ALERT_LEVEL:
        return
    up = True
    if ctx.api_check is not None:
        try:
            up = bool(ctx.api_check())
        except Exception as e:
            logging.warning(f"Azuracast status check failed: {e}")
            up = False
    ctx.alert_offset = 0 if up else 1
    ctx.offset_decided = True
    if not up:
        logging.warning("Stream and Azuracast both unreachable; holding the first alert one check")


def run_check(ctx):
    """Run one monitoring pass: update state, sample audio, and alert on schedule."""
    logging.info(f"🔁 Checking stream... [State: {ctx.state.value}]")

    if ctx.streamers_enabled:
        is_streamer_connected, streamer_name, streamer_id = ctx.azuracast.check_streamer_connected()
    else:
        is_streamer_connected, streamer_name, streamer_id = False, None, None
    grace_period_active = check_grace_period_active()

    new_state = determine_next_state(ctx, is_streamer_connected, grace_period_active)
    if new_state:
        handle_state_transition(ctx, new_state, streamer_name, streamer_id)

    if ctx.state == MonitorState.GRACE_PERIOD and ctx.streamers_enabled:
        # Keep identity in step with the live poll during grace, so the state
        # file and !shark-status show who is connected now (None if nobody).
        ctx.streamer_id = streamer_id
        ctx.streamer_name = streamer_name

    wav_bytes = ctx.sample_fn(STREAM_URL, SAMPLE_DURATION)

    if wav_bytes:
        ctx.stream_reachable = True
        ctx.consecutive_unreachable_checks = 0
        is_active, alert_info = analyze_audio(wav_bytes)
        if is_active:
            logging.info("✅ Stream is active and broadcasting.")
            ctx.reset_counters()
        else:
            ctx.consecutive_silent_checks += 1
            # Alerts come only from the state handlers' schedule.
            reason = alert_info["reason"] if alert_info else "unknown"
            logging.warning(f"⚠️ Stream appears silent or inactive: {reason} "
                            f"({ctx.consecutive_silent_checks} checks)")
    else:
        ctx.stream_reachable = False
        ctx.consecutive_unreachable_checks += 1
        ctx.consecutive_silent_checks += 1
        logging.error(f"❌ Failed to retrieve audio sample. ({ctx.consecutive_silent_checks} checks)")

    decide_alert_offset(ctx)
    handle_silence_by_state(ctx)
    save_monitor_state(ctx)


def check_required_config(webhook_url) -> None:
    """Exit if the Discord webhook is missing (DiscordNotifier swallows post errors,
    so without this the monitor would run healthy but mute)."""
    if not (webhook_url or "").strip():
        logging.error("DISCORD_WEBHOOK_URL is not set; refusing to start.")
        raise SystemExit(1)


def monitor_loop():
    check_required_config(DISCORD_WEBHOOK_URL)
    ensure_state_dir()
    # Silent while the watcher's pause flag is up (Azuracast outage handling).
    notifier = PausableNotifier(
        DiscordNotifier(DISCORD_WEBHOOK_URL, STAFF_ROLE_ID, station_name=STATION_NAME),
        _PATHS.alerts_paused)
    client = AzuracastClient(AZURACAST_BASE_URL, AZURACAST_API_KEY, AZURACAST_STATION_ID)
    ctx = MonitorContext(notifier=notifier, azuracast=client, sample_fn=grab_audio_sample,
                         streamers_enabled=STREAMERS_ENABLED,
                         api_check=lambda: azuracast_up(AZURACAST_BASE_URL or ""))

    atexit.register(lambda: notifier.send_message("Monitor has exited"))
    signal.signal(signal.SIGINT, kill_handler)
    signal.signal(signal.SIGTERM, kill_handler)

    notifier.send_message("Greedy Shark is active")

    while True:
        run_check(ctx)
        time.sleep(CHECK_INTERVAL_SECONDS)

if __name__ == "__main__":
    monitor_loop()
