#!/bin/sh
# Keep Postfix in the foreground and translate Docker signals into an orderly stop.
set -eu

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

stop_requested=0
on_signal() {
    stop_requested=1
    if [ -n "${master_pid:-}" ]; then
        postfix stop >/dev/null 2>&1 || true
    fi
}

# Install handlers before preflight so an early Docker TERM cannot be ignored.
trap on_signal TERM INT

postfix check
[ "$stop_requested" -eq 0 ] || exit 0

postfix start-fg &
master_pid=$!
wait "$master_pid"

# Full process-group supervision is tracked in issue #16.
