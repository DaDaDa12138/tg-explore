#!/usr/bin/env bash
# Kill orphaned/stuck Docker CLI log or stats streams.
#
# A `docker logs --tail N` client can remain attached to a Docker log stream
# after its parent shell exits.  dockerd then keeps a stream-copy goroutine
# alive and can burn most of a CPU core indefinitely.  This guard terminates
# only `docker logs` / `docker stats` clients older than MAX_AGE_SECONDS.
set -euo pipefail

MAX_AGE_SECONDS="${MAX_AGE_SECONDS:-300}"
LOG_TAG="docker-client-guard"

if ! [[ "$MAX_AGE_SECONDS" =~ ^[0-9]+$ ]]; then
    echo "invalid MAX_AGE_SECONDS: $MAX_AGE_SECONDS" >&2
    exit 2
fi

log() {
    if command -v logger >/dev/null 2>&1; then
        logger -t "$LOG_TAG" -- "$*"
    fi
    printf '%s %s\n' "$(date -Is)" "$*" >&2
}

ps -eo pid=,ppid=,etimes=,args= --no-headers | while read -r pid ppid etimes args; do
    [[ "$pid" =~ ^[0-9]+$ ]] || continue
    [[ "$ppid" =~ ^[0-9]+$ ]] || continue
    [[ "$etimes" =~ ^[0-9]+$ ]] || continue
    (( etimes > MAX_AGE_SECONDS )) || continue

    # Only clean orphaned clients.  A live shell may intentionally run
    # `docker logs -f`; it should not be killed by this guard.
    (( ppid == 1 )) || continue

    # Match the actual CLI invocation, not a grep/editor containing this text.
    if [[ ! "$args" =~ (^|[/[:space:]])docker[[:space:]]+(logs|stats)([[:space:]]|$) ]]; then
        continue
    fi

    # Never terminate this guard or its parent shell.
    if (( pid == $$ || pid == PPID )); then
        continue
    fi

    log "terminating stale docker client pid=$pid age=${etimes}s args=$args"
    kill -TERM "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5; do
        sleep 1
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
    done
    if kill -0 "$pid" 2>/dev/null; then
        log "force-killing stale docker client pid=$pid"
        kill -KILL "$pid" 2>/dev/null || true
    fi
done
