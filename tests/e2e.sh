#!/bin/sh
# End-to-end validation of a built Postfix image.
#
# Usage: tests/e2e.sh <image-ref> [dev-image-ref]
#
# The second argument is optional. It may also be supplied via DEV_IMAGE. When
# present, a small set of tool assertions is run against that image; when it is
# absent the dev-image phase is skipped with a clear message.
set -eu

image=${1:-jenserat/postfix:3.11.8-bootstrap}
dev_image=${2:-${DEV_IMAGE:-}}
dev_tools=${DEV_IMAGE_TOOLS:-postconf postfix postqueue postsuper}
work=$(mktemp -d /tmp/postfix-e2e.XXXXXX)
container=postfix-e2e-$(basename "$work")
sink_port=${SINK_PORT:-2525}
smtp_port=${SMTP_PORT:-2526}
hard_sink_port=${HARD_SINK_PORT:-2535}
hard_smtp_port=${HARD_SMTP_PORT:-2536}

# Minimal capability set determined empirically against this image (see
# tests/README.md). Each was proven necessary: dropping any one prevents
# startup or delivery under --read-only with bind-mounted queue/data volumes.
hardened_caps="--cap-drop ALL \
    --cap-add CHOWN \
    --cap-add DAC_OVERRIDE \
    --cap-add FOWNER \
    --cap-add NET_BIND_SERVICE \
    --cap-add SETGID \
    --cap-add SETUID"

cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
    if [ -n "${sink_pid:-}" ]; then
        kill "$sink_pid" >/dev/null 2>&1 || true
        wait "$sink_pid" 2>/dev/null || true
    fi
    if [ -n "${hard_sink_pid:-}" ]; then
        kill "$hard_sink_pid" >/dev/null 2>&1 || true
        wait "$hard_sink_pid" 2>/dev/null || true
    fi
    docker run --rm --user root --volume "$work:/work" alpine:latest \
        sh -c 'rm -rf /work/* /work/.[!.]*' >/dev/null 2>&1 || true
    rmdir "$work" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

wait_for_sink() {
    python3 - "$1" <<'PY'
import socket
import sys
import time

port = int(sys.argv[1])
for _ in range(100):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            sys.exit(0)
    except OSError:
        time.sleep(0.1)
raise SystemExit("SMTP sink did not start")
PY
}

wait_for_postfix() {
    python3 - "$1" <<'PY'
import subprocess
import sys
import time

container = sys.argv[1]
for _ in range(100):
    result = subprocess.run(
        ["docker", "exec", container, "postfix", "status"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode == 0:
        sys.exit(0)
    time.sleep(0.1)
raise SystemExit("Postfix did not start")
PY
}

wait_for_message() {
    python3 - "$1" "$2" <<'PY'
import pathlib
import sys
import time

output = pathlib.Path(sys.argv[1])
needle = sys.argv[2]
for _ in range(200):
    if output.exists() and needle in output.read_text(errors="replace"):
        sys.exit(0)
    time.sleep(0.1)
raise SystemExit("message %r was not delivered to the SMTP sink" % needle)
PY
}

make_config() {
    # make_config <config-dir> <sink-port>
    config_dir=$1
    sink=$2
    mkdir -p "$config_dir"
    cp config/main.cf "$config_dir/main.cf"
    gateway=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
    sed -i "s|^mynetworks = .*|mynetworks = 127.0.0.0/8, [::1]/128, $gateway/32|" "$config_dir/main.cf"
    cat >> "$config_dir/main.cf" <<EOF

relayhost = [$gateway]:$sink
EOF
}

reject_bridge_relay() {
    # reject_bridge_relay <container-name>
    target=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1")
    docker run --rm --network bridge python:3-alpine python3 - "$target" <<'PY'
import smtplib
import sys

target = sys.argv[1]
with smtplib.SMTP(target, 25, timeout=10) as client:
    client.ehlo()
    client.mail("attacker@outside.test")
    try:
        client.rcpt("victim@outside.test")
    except smtplib.SMTPRecipientsRefused:
        sys.exit(0)
raise SystemExit("open relay was not rejected")
PY
}

stop_and_check_exit() {
    # stop_and_check_exit <container-name>: SIGTERM must be handled, not SIGKILL.
    docker stop --time 10 "$1" >/dev/null
    code=$(docker inspect --format '{{.State.ExitCode}}' "$1")
    case "$code" in
        0|143) ;;
        *) echo "unexpected exit code after SIGTERM: $code" >&2; exit 1 ;;
    esac
    docker logs "$1" 2>&1 | grep -q "stopping the Postfix mail system" || {
        echo "no graceful-shutdown log line found" >&2
        exit 1
    }
}

# ---------------------------------------------------------------------------
# 1. Exact version reported by postconf.
# ---------------------------------------------------------------------------
version=$(python3 scripts/manifest.py latest-version)
reported=$(docker run --rm "$image" postconf mail_version | awk '{print $NF}')
[ "$reported" = "$version" ] || {
    echo "version mismatch: expected $version, got $reported" >&2
    exit 1
}
echo "version check passed ($reported)"

# ---------------------------------------------------------------------------
# 2. Standard (privileged-by-default) run: delivery, relay rejection, logging,
#    graceful SIGTERM and queue-volume restart.
# ---------------------------------------------------------------------------
mkdir -p "$work/config" "$work/queue" "$work/data"
make_config "$work/config" "$sink_port"

docker run --rm \
    --volume "$work/queue:/var/spool/postfix" \
    --volume "$work/data:/var/lib/postfix" \
    "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
docker run --rm \
    --volume "$work/config:/etc/postfix" \
    "$image" chown root:root /etc/postfix/main.cf >/dev/null

python3 tests/smtp_sink.py --port "$sink_port" --output "$work/messages.txt" &
sink_pid=$!
wait_for_sink "$sink_port"

docker run --detach \
    --name "$container" \
    --publish "127.0.0.1:$smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/queue:/var/spool/postfix" \
    --volume "$work/data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container"

docker exec "$container" postfix check
echo "postfix check passed (standard run)"

python3 - "$smtp_port" <<'PY'
import smtplib
import sys

port = int(sys.argv[1])
message = """From: sender@example.test\r
To: recipient@example.test\r
Subject: docker-postfix e2e\r
\r
delivery check\r
"""
with smtplib.SMTP("127.0.0.1", port, timeout=10) as client:
    client.sendmail("sender@example.test", ["recipient@example.test"], message)
PY
wait_for_message "$work/messages.txt" "docker-postfix e2e"

reject_bridge_relay "$container"

docker logs "$container" 2>&1 | grep -q "connect from" || {
    echo "no connection log found on stdout" >&2
    exit 1
}
echo "standard delivery, relay rejection and stdout logging passed"

stop_and_check_exit "$container"
docker rm "$container" >/dev/null

# Restart with the same queue and data volumes to verify persistence.
docker run --detach \
    --name "$container" \
    --publish "127.0.0.1:$smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/queue:/var/spool/postfix" \
    --volume "$work/data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container"
docker exec "$container" postqueue -p | grep -q "Mail queue is empty"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null
echo "queue-volume restart passed"

# ---------------------------------------------------------------------------
# 3. Hardened run: read-only rootfs, tmpfs /tmp, writable queue/data volumes,
#    explicit minimal capabilities and no-new-privileges.
# ---------------------------------------------------------------------------
mkdir -p "$work/hard-config" "$work/hard-queue" "$work/hard-data"
make_config "$work/hard-config" "$hard_sink_port"
docker run --rm \
    --volume "$work/hard-queue:/var/spool/postfix" \
    --volume "$work/hard-data:/var/lib/postfix" \
    "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
docker run --rm \
    --volume "$work/hard-config:/etc/postfix" \
    "$image" chown root:root /etc/postfix/main.cf >/dev/null

python3 tests/smtp_sink.py --port "$hard_sink_port" --output "$work/hard-messages.txt" &
hard_sink_pid=$!
wait_for_sink "$hard_sink_port"

# shellcheck disable=SC2086
docker run --detach \
    --name "$container" \
    --read-only \
    --tmpfs /tmp \
    --security-opt no-new-privileges:true \
    $hardened_caps \
    --publish "127.0.0.1:$hard_smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/hard-config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/hard-queue:/var/spool/postfix" \
    --volume "$work/hard-data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container"
docker exec "$container" postfix check

python3 - "$hard_smtp_port" <<'PY'
import smtplib
import sys

port = int(sys.argv[1])
message = """From: sender@example.test\r
To: recipient@example.test\r
Subject: hardened e2e\r
\r
delivery check\r
"""
with smtplib.SMTP("127.0.0.1", port, timeout=10) as client:
    client.sendmail("sender@example.test", ["recipient@example.test"], message)
PY
wait_for_message "$work/hard-messages.txt" "hardened e2e"

# postdrop is setgid postdrop; no-new-privileges must not break local injection.
docker exec --user postfix "$container" sh -c \
    'printf "Subject: hardened postdrop\n\npostdrop check\n" | \
     /usr/sbin/sendmail -oi -f sender@example.test recipient@example.test'
wait_for_message "$work/hard-messages.txt" "postdrop check"

reject_bridge_relay "$container"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null

# Restart the hardened container with the same writable volumes.
# shellcheck disable=SC2086
docker run --detach \
    --name "$container" \
    --read-only \
    --tmpfs /tmp \
    --security-opt no-new-privileges:true \
    $hardened_caps \
    --publish "127.0.0.1:$hard_smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/hard-config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/hard-queue:/var/spool/postfix" \
    --volume "$work/hard-data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container"
docker exec "$container" postqueue -p | grep -q "Mail queue is empty"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null
echo "hardened run (read-only rootfs, tmpfs, minimal caps, no-new-privileges) passed"

# ---------------------------------------------------------------------------
# 4. Optional dev-image tool assertions. Skipped cleanly when no image given.
# ---------------------------------------------------------------------------
if [ -z "$dev_image" ]; then
    echo "dev-image checks skipped (no DEV_IMAGE / second argument supplied)"
else
    dev_version=$(docker run --rm "$dev_image" postconf mail_version | awk '{print $NF}')
    echo "dev image mail_version: $dev_version"
    for tool in $dev_tools; do
        docker run --rm "$dev_image" sh -c "command -v '$tool' >/dev/null 2>&1" || {
            echo "dev image is missing tool: $tool" >&2
            exit 1
        }
    done
    echo "dev-image tool checks passed ($dev_tools)"
fi

echo "end-to-end tests passed for $image"
