#!/bin/sh
# Run tests/e2e.sh against an image of one specific supported Postfix version.
#
# tests/e2e.sh asserts the image version against `manifest.py latest-version`,
# which only matches the newest release. For a matrix build we also need to
# validate older releases, so this helper gives e2e.sh a private workspace
# whose manifest contains only the version under test. The working tree is
# never modified.
set -eu

repo=$(
    unset CDPATH
    cd -- "$(dirname -- "$0")/.." && pwd
)
version=${1:?usage: e2e-for-version.sh <version> <image-ref>}
image=${2:?usage: e2e-for-version.sh <version> <image-ref>}

tmp_root=${TMPDIR:-/tmp}
[ -d /tmp/opencode ] && tmp_root=/tmp/opencode
tmp=$(mktemp -d "$tmp_root/postfix-e2e-version.XXXXXX")
child_pid=
child_group=false

cleanup() {
    trap '' INT TERM
    rm -rf "$tmp"
}

signal_child() {
    child=$1
    if [ "$child_group" = true ]; then
        kill -"$signal" "-$child" >/dev/null 2>&1 || \
            kill -"$signal" "$child" >/dev/null 2>&1 || true
    else
        kill -"$signal" "$child" >/dev/null 2>&1 || true
    fi
}

forward_signal() {
    signal=$1
    status=$2
    trap '' INT TERM
    if [ -n "$child_pid" ]; then
        signal_child "$child_pid"
        wait "$child_pid" 2>/dev/null || true
    else
        # A signal can arrive after the asynchronous launch but before $! is
        # assigned. `jobs -p` must run in this shell (command substitution loses
        # the job table in dash), so capture it through redirection and sweep
        # every launched child/group before exiting.
        jobs -p > "$tmp/signal-jobs" || true
        while IFS= read -r job_pid; do
            [ -n "$job_pid" ] || continue
            signal_child "$job_pid"
        done < "$tmp/signal-jobs"
        wait 2>/dev/null || true
    fi
    exit "$status"
}

trap cleanup EXIT
trap 'forward_signal INT 130' INT
trap 'forward_signal TERM 143' TERM

mkdir -p "$tmp/scripts" "$tmp/versions" "$tmp/tests" "$tmp/config" "$tmp/keys"
cp "$repo/scripts/manifest.py" "$tmp/scripts/manifest.py"
cp "$repo/keys/wietse.gpg" "$tmp/keys/wietse.gpg"
cp "$repo/tests/e2e.sh" "$tmp/tests/e2e.sh"
cp "$repo/tests/smtp_sink.py" "$tmp/tests/smtp_sink.py"
# E2E consumes both main.cf and master.cf. Copy the complete config tree so
# adding another required config file cannot leave this workspace incomplete.
cp -R "$repo/config/." "$tmp/config/"

python3 - "$repo/versions/postfix.json" "$tmp/versions/postfix.json" "$version" <<'PY'
import json
import sys

source, destination, version = sys.argv[1], sys.argv[2], sys.argv[3]
with open(source, encoding="utf-8") as handle:
    data = json.load(handle)
matches = [
    release for release in data["releases"]
    if release.get("supported") and release["version"] == version
]
if len(matches) != 1:
    raise SystemExit(
        f"expected exactly one supported release for {version}, found {len(matches)}"
    )
single = dict(data)
single["releases"] = matches
single["defaultBranch"] = matches[0]["branch"]
with open(destination, "w", encoding="utf-8") as handle:
    json.dump(single, handle, indent=2)
PY

cd "$tmp"
# A separate process group lets the wrapper forward Ctrl-C/TERM to the harness
# and every foreground probe it is waiting on. The inner EXIT trap then removes
# its containers, sink, network and volumes before this wrapper removes $tmp.
if command -v setsid >/dev/null 2>&1; then
    child_group=true
    setsid sh tests/e2e.sh "$image" &
else
    sh tests/e2e.sh "$image" &
fi
child_pid=$!
wait "$child_pid"
