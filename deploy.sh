#!/bin/bash
# Deploy Greedy Shark with docker compose, refusing to start if the config or
# state layout is wrong, then watching the containers until they are healthy.
#
# Usage:
#   ./deploy.sh           check, build, start, and watch
#   ./deploy.sh --check   run the checks only; change nothing
#
# Why the checks matter: a bind mount whose host path does not exist makes
# Docker silently create an empty root-owned DIRECTORY there. A missing
# stations.json therefore leaves the bot crash-looping while the monitor keeps
# running, which is easy to miss (this happened on 2026-12-11).
#
# Environment:
#   DEPLOY_TIMEOUT   seconds to wait for a healthy stack (default 180)
#   DEPLOY_SETTLE    minimum seconds to watch before declaring success, so a
#                    crash loop has time to show up as restarts (default 60)

set -uo pipefail

cd "$(dirname "$0")" || exit 2

TIMEOUT="${DEPLOY_TIMEOUT:-180}"
SETTLE="${DEPLOY_SETTLE:-60}"
CHECK_ONLY=0

case "${1:-}" in
    --check) CHECK_ONLY=1 ;;
    "") ;;
    *) echo "Usage: $0 [--check]" >&2; exit 2 ;;
esac

STATE_FILES=(.grace_period_until .auto_suspended_streamers .monitor_state)
errors=0

fail() {
    echo "❌ $*" >&2
    errors=$((errors + 1))
}

# Describe what is at a path that should be a regular file but is not.
not_a_file() {
    local path="$1"
    if [[ -d "$path" ]]; then
        fail "$path is a directory, not a file. Docker probably created it because the file was missing at deploy time. Remove it (sudo rmdir $path) and create the real file."
    elif [[ ! -e "$path" ]]; then
        fail "$path does not exist."
    else
        fail "$path is not a regular file."
    fi
}

echo "🦈 Greedy Shark deploy: pre-flight checks"

# 1. Secrets file shared by every service.
[[ -f .env ]] || not_a_file .env

# 2. Station list, read by the bot through a single-file bind mount.
stations=()
if [[ -f stations.json ]]; then
    if names=$(python3 -I -c '
import json, sys
data = json.load(open("stations.json"))
if not isinstance(data, list) or not data:
    sys.exit("must be a non-empty JSON list")
for entry in data:
    name = entry.get("name") if isinstance(entry, dict) else None
    if not isinstance(name, str) or not name.strip():
        sys.exit("every entry needs a \"name\"")
    print(name)
' 2>&1); then
        mapfile -t stations <<< "$names"
    else
        fail "stations.json is not valid: ${names##*$'\n'}"
    fi
else
    not_a_file stations.json
    echo "   (copy stations.json.example and keep only the stations you run)" >&2
fi

# 3. Per-station env files and state directories.
secondary=0
for name in "${stations[@]}"; do
    [[ "$name" == one ]] || secondary=1
    [[ -f "stations/$name.env" ]] || not_a_file "stations/$name.env"
    dir="state/$name"
    if [[ -e "$dir" && ! -d "$dir" ]]; then
        fail "$dir exists but is not a directory."
    fi
    for f in "${STATE_FILES[@]}"; do
        if [[ -e "$dir/$f" && ! -f "$dir/$f" ]]; then
            not_a_file "$dir/$f"
        fi
    done
done

# 4. State files left over from the single-station layout. The new layout
#    ignores them, so leaving them means losing (for example) the list of
#    suspended streamers.
for f in "${STATE_FILES[@]}"; do
    if [[ -e "$f" ]]; then
        fail "$f is still in the project root (old single-station layout). Move it into state/one/ (or delete it if that directory already has a newer copy)."
    fi
done

# 5. Let compose validate the file and the env files it references.
#    The bot and the watcher carry stations.json's hash as a label, so a
#    changed station list makes `up` recreate them (they read it only at
#    startup).
if [[ -f stations.json ]]; then
    STATIONS_JSON_SHA256=$(sha256sum stations.json | cut -d' ' -f1)
    export STATIONS_JSON_SHA256
fi
profile_args=()
if [[ $secondary -eq 1 ]]; then
    profile_args=(--profile secondary)
fi
if ! out=$(docker compose "${profile_args[@]}" config -q 2>&1); then
    fail "docker compose config failed: $out"
fi

if [[ $errors -gt 0 ]]; then
    echo "" >&2
    echo "❌ $errors problem(s) found; nothing was deployed." >&2
    exit 1
fi
echo "✅ Pre-flight checks passed (stations: ${stations[*]})"

if [[ $CHECK_ONLY -eq 1 ]]; then
    exit 0
fi

# Deploy.
echo ""
echo "🚀 docker compose ${profile_args[*]:+${profile_args[*]} }up -d --build --remove-orphans"
if ! docker compose "${profile_args[@]}" up -d --build --remove-orphans; then
    echo "❌ docker compose up failed." >&2
    exit 2
fi

# Watch. Fail fast on any restart; succeed once the health check passes and
# at least SETTLE seconds have gone by.
project="${COMPOSE_PROJECT_NAME:-$(basename "$PWD")}"
mapfile -t containers < <(docker ps -a --filter "label=com.docker.compose.project=$project" --format '{{.Names}}' | sort)
declare -A start_restarts
for c in "${containers[@]}"; do
    start_restarts[$c]=$(docker inspect -f '{{.RestartCount}}' "$c")
done

echo ""
echo "👀 Watching ${containers[*]} (at least ${SETTLE}s, at most ${TIMEOUT}s)"
start=$SECONDS
while true; do
    sleep 10
    elapsed=$((SECONDS - start))

    for c in "${containers[@]}"; do
        now=$(docker inspect -f '{{.RestartCount}}' "$c" 2>/dev/null || echo "gone")
        status=$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo "gone")
        if [[ "$now" == gone || "$now" -gt "${start_restarts[$c]}" || "$status" == restarting || "$status" == exited ]]; then
            echo "" >&2
            echo "❌ $c is not staying up (status: $status, restarts since deploy: $((${now/gone/0} - start_restarts[$c]))). Last log lines:" >&2
            docker logs --tail 20 "$c" 2>&1 | sed 's/^/   /' >&2
            exit 2
        fi
    done

    if [[ $elapsed -ge $SETTLE ]] && ./check_shark_health.sh > /dev/null 2>&1; then
        ./check_shark_health.sh
        exit 0
    fi

    if [[ $elapsed -ge $TIMEOUT ]]; then
        echo "" >&2
        echo "⚠️  No restarts, but the stack was not healthy after ${TIMEOUT}s:" >&2
        ./check_shark_health.sh >&2
        exit 1
    fi
    echo "   ${elapsed}s: no restarts so far"
done
