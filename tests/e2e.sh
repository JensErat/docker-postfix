#!/bin/sh
# Basic end-to-end validation of a built Postfix image.
set -eu

image=${1:-jenserat/postfix:3.11.8-bootstrap}
work=$(mktemp -d /tmp/postfix-e2e.XXXXXX)
container=postfix-e2e-$(basename "$work")
sink_port=${SINK_PORT:-2525}
smtp_port=${SMTP_PORT:-2526}

cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
    if [ -n "${sink_pid:-}" ]; then
        kill "$sink_pid" >/dev/null 2>&1 || true
        wait "$sink_pid" 2>/dev/null || true
    fi
    docker run --rm --user root --volume "$work:/work" alpine:latest \
        sh -c 'rm -rf /work/* /work/.[!.]*' >/dev/null 2>&1 || true
    rmdir "$work" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

version=$(python3 scripts/manifest.py latest-version)
reported=$(docker run --rm "$image" postconf mail_version | awk '{print $NF}')
[ "$reported" = "$version" ] || {
    echo "version mismatch: expected $version, got $reported" >&2
    exit 1
}

mkdir -p "$work/config" "$work/queue" "$work/data"
cp config/main.cf "$work/config/main.cf"
gateway=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
sed -i "s|^mynetworks = .*|mynetworks = 127.0.0.0/8, [::1]/128, $gateway/32|" "$work/config/main.cf"
cat >> "$work/config/main.cf" <<EOF

relayhost = [$gateway]:$sink_port
EOF

docker run --rm \
    --volume "$work/queue:/var/spool/postfix" \
    --volume "$work/data:/var/lib/postfix" \
    "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
docker run --rm \
    --volume "$work/config:/etc/postfix" \
    "$image" chown root:root /etc/postfix/main.cf >/dev/null

python3 tests/smtp_sink.py --port "$sink_port" --output "$work/messages.txt" &
sink_pid=$!

python3 - "$sink_port" <<'PY'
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

docker run --detach \
    --name "$container" \
    --publish "127.0.0.1:$smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/queue:/var/spool/postfix" \
    --volume "$work/data:/var/lib/postfix" \
    "$image" >/dev/null

python3 - "$container" <<'PY'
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

python3 - "$work/messages.txt" <<'PY'
import pathlib
import sys
import time

output = pathlib.Path(sys.argv[1])
for _ in range(200):
    if output.exists() and "docker-postfix e2e" in output.read_text(errors="replace"):
        sys.exit(0)
    time.sleep(0.1)
raise SystemExit("message was not delivered to the SMTP sink")
PY

container_ip=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$container")
docker run --rm --network bridge python:3-alpine python3 - "$container_ip" <<'PY'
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

docker logs "$container" 2>&1 | grep -q "connect from" || {
    echo "no connection log found on stdout" >&2
    exit 1
}

docker stop --time 10 "$container" >/dev/null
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

python3 - "$container" <<'PY'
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
raise SystemExit("Postfix did not restart with the persisted queue")
PY

docker exec "$container" postqueue -p | grep -q "Mail queue is empty"

echo "end-to-end tests passed for $image"
