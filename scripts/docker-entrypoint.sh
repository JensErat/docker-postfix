#!/bin/sh
# Keep Postfix in the foreground and translate Docker signals into an orderly stop.
set -eu

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

postfix check
postfix start-fg &
master_pid=$!

trap 'postfix stop >/dev/null 2>&1 || true' TERM INT
wait "$master_pid"
