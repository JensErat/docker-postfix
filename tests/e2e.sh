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
persist_dead_sink_port=${PERSIST_DEAD_SINK_PORT:-2545}
persist_sink_port=${PERSIST_SINK_PORT:-2544}
persist_smtp_port=${PERSIST_SMTP_PORT:-2543}
bad_smtp_port=${BAD_CONFIG_SMTP_PORT:-2548}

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
    # The stdout stream-proof runs its own named container; a failure or
    # interrupt must not leave it running over a deleted work directory.
    if [ -n "${stdout_proof_container:-}" ]; then
        docker rm -f "$stdout_proof_container" >/dev/null 2>&1 || true
    fi
    # The invalid-config case runs a separate container/client. Track both so
    # a failure or interruption cannot leave it running over a deleted workdir.
    if [ -n "${bad_run_pid:-}" ]; then
        kill "$bad_run_pid" >/dev/null 2>&1 || true
        wait "$bad_run_pid" 2>/dev/null || true
    fi
    if [ -n "${bad_container:-}" ]; then
        docker rm -f "$bad_container" >/dev/null 2>&1 || true
    fi
    if [ -n "${sink_pid:-}" ]; then
        kill "$sink_pid" >/dev/null 2>&1 || true
        wait "$sink_pid" 2>/dev/null || true
    fi
    if [ -n "${hard_sink_pid:-}" ]; then
        kill "$hard_sink_pid" >/dev/null 2>&1 || true
        wait "$hard_sink_pid" 2>/dev/null || true
    fi
    if [ -n "${persist_sink_pid:-}" ]; then
        kill "$persist_sink_pid" >/dev/null 2>&1 || true
        wait "$persist_sink_pid" 2>/dev/null || true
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

wait_for_queued_sender() {
    python3 - "$1" "$2" <<'PY'
import subprocess
import sys
import time

container, sender = sys.argv[1], sys.argv[2]
for _ in range(200):
    result = subprocess.run(
        ["docker", "exec", container, "postqueue", "-p"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if sender in result.stdout.decode("utf-8", errors="replace"):
        sys.exit(0)
    time.sleep(0.1)
raise SystemExit("message from %s was not queued" % sender)
PY
}

wait_for_empty_queue() {
    python3 - "$1" <<'PY'
import subprocess
import sys
import time

container = sys.argv[1]
output = ""
for _ in range(200):
    result = subprocess.run(
        ["docker", "exec", container, "postqueue", "-p"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    output = result.stdout.decode("utf-8", errors="replace")
    if "Mail queue is empty" in output:
        sys.exit(0)
    time.sleep(0.1)
raise SystemExit("mail queue did not drain:\n" + output)
PY
}

assert_no_syslog_socket() {
    docker exec "$1" sh -c '
        for socket in /dev/log /var/run/syslog /run/systemd/journal/dev-log; do
            if [ -S "$socket" ]; then
                echo "unexpected syslog socket: $socket" >&2
                exit 1
            fi
        done
        exit 0
    ' || {
        echo "syslog socket present in $1" >&2
        exit 1
    }
}

prove_stdout_logging() {
    # docker logs merges stdout and stderr. A foreground docker run keeps the
    # attached streams separate, so redirect them to distinct files and prove
    # that Postfix maillog lines arrive on stdout without any syslog socket.
    # Startup and termination each get their own deadline: poll for the
    # daemon-start line instead of sleeping a fixed delay, and require the
    # foreground client to exit after docker stop within a bounded window.
    # The named container is tracked by cleanup on every exit path.
    stdout_proof_container=postfix-e2e-stdout-$(basename "$work")
    python3 - "$stdout_proof_container" "$work" \
        "${STDOUT_PROOF_START_TIMEOUT:-30}" "${STDOUT_PROOF_STOP_TIMEOUT:-15}" \
        -- docker run \
        --name "$stdout_proof_container" \
        --volume "$work/config/main.cf:/etc/postfix/main.cf:ro" \
        --volume "$work/queue:/var/spool/postfix" \
        --volume "$work/data:/var/lib/postfix" \
        "$image" <<'PY'
import pathlib
import re
import subprocess
import sys
import time

container, work, start_timeout, stop_timeout = (
    sys.argv[1], pathlib.Path(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
)
separator = sys.argv.index("--")
command = sys.argv[separator + 1:]
if not command:
    raise SystemExit("stdout-proof launch command is empty")

stdout_path = work / "postfix-stdout.log"
stderr_path = work / "postfix-stderr.log"
daemon_started = re.compile(r"postfix/master\[.*\]: daemon started")
# Leave a small margin inside the stop deadline for the attached client to
# notice that the container has exited.
grace = max(1, int(stop_timeout) - 2)


def run(args, timeout):
    return subprocess.run(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=timeout, check=False,
    )


def read(path):
    return path.read_text(errors="replace") if path.exists() else ""


with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
    proc = subprocess.Popen(command, stdout=out, stderr=err)
    try:
        deadline = time.monotonic() + start_timeout
        started = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise SystemExit(
                    "stdout-proof container exited before daemon start (exit %s)"
                    % proc.returncode
                )
            if daemon_started.search(read(stdout_path)):
                started = True
                break
            time.sleep(0.1)  # poll interval, not a fixed startup delay
        if not started:
            raise SystemExit(
                "no Postfix daemon-start log line on stdout within %gs" % start_timeout
            )

        stopping = run(["docker", "stop", "--time", str(grace), container], stop_timeout)
        if stopping.returncode != 0:
            raise SystemExit(
                "docker stop failed: %s" % stopping.stdout.decode(errors="replace")
            )
        try:
            code = proc.wait(timeout=stop_timeout)
        except subprocess.TimeoutExpired:
            raise SystemExit(
                "stdout-proof container did not terminate within %gs" % stop_timeout
            )
        if code not in (0, 143):
            raise SystemExit("unexpected stdout-proof exit code: %s" % code)

        oom = run(["docker", "inspect", "--format", "{{.State.OOMKilled}}", container],
                  stop_timeout).stdout.decode(errors="replace").strip()
        if oom != "false":
            raise SystemExit("stdout-proof container was OOM-killed")
        logs = run(["docker", "logs", container], stop_timeout).stdout.decode(errors="replace")
        if "stopping the Postfix mail system" not in logs:
            raise SystemExit("no graceful-shutdown log line for stdout proof")
        if daemon_started.search(read(stderr_path)):
            raise SystemExit("Postfix daemon log line leaked to stderr")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        run(["docker", "rm", "-f", container], stop_timeout)
PY
    echo "stdout-only Postfix logging proven (no syslog socket mounted)"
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
    # -i is required: without it Docker never forwards this heredoc to python3.
    # smtplib.SMTP.rcpt() returns a (code, message) tuple for normal refusals;
    # it does not raise SMTPRecipientsRefused for a 554 reply.
    docker run --rm -i --network bridge python:3-alpine python3 - "$target" <<'PY'
import smtplib
import sys

target = sys.argv[1]
with smtplib.SMTP(target, 25, timeout=10) as client:
    client.ehlo()
    code, message = client.mail("attacker@outside.test")
    if code != 250:
        raise SystemExit("MAIL FROM was not accepted: %s %s" % (code, message))
    code, message = client.rcpt("victim@outside.test")
    if not 500 <= code < 600:
        raise SystemExit("untrusted RCPT was not permanently rejected: %s %s" % (code, message))
print("relay rejection passed (RCPT %s)" % code)
PY
}

stop_and_check_exit() {
    # stop_and_check_exit <container-name>: SIGTERM must be handled, not SIGKILL.
    docker stop --time 10 "$1" >/dev/null
    code=$(docker inspect --format '{{.State.ExitCode}}' "$1")
    oom=$(docker inspect --format '{{.State.OOMKilled}}' "$1")
    [ "$oom" = false ] || {
        echo "container was OOM-killed before SIGTERM could be handled" >&2
        exit 1
    }
    case "$code" in
        0|143) ;;
        137) echo "container was SIGKILLed instead of shutting down orderly" >&2; exit 1 ;;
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
# 2. Standard (privileged-by-default) run: delivery, relay rejection, log
#    presence, configuration audit and graceful SIGTERM.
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
    echo "no Postfix connection log found" >&2
    exit 1
}
[ "$(docker exec "$container" postconf maillog_file | awk '{print $NF}')" = "/dev/stdout" ] || {
    echo "maillog_file is not /dev/stdout" >&2
    exit 1
}
assert_no_syslog_socket "$container"
echo "standard delivery, relay rejection and log presence passed"

stop_and_check_exit "$container"
docker rm "$container" >/dev/null

# ---------------------------------------------------------------------------
# 3. Stream separation: docker logs merges stdout and stderr, so run Postfix
#    in the foreground with the attached streams redirected to separate files.
# ---------------------------------------------------------------------------
prove_stdout_logging

# ---------------------------------------------------------------------------
# 4. Queued-mail persistence: enqueue while the sink is unavailable, stop
#    Postfix, restart with the same queue/data volumes and a working sink,
#    flush, then require both delivery and a drained queue.
# ---------------------------------------------------------------------------
mkdir -p "$work/persist-dead-config" "$work/persist-config" \
    "$work/persist-queue" "$work/persist-data"
make_config "$work/persist-dead-config" "$persist_dead_sink_port"
make_config "$work/persist-config" "$persist_sink_port"
docker run --rm \
    --volume "$work/persist-queue:/var/spool/postfix" \
    --volume "$work/persist-data:/var/lib/postfix" \
    "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
for persist_config in "$work/persist-dead-config" "$work/persist-config"; do
    docker run --rm \
        --volume "$persist_config:/etc/postfix" \
        "$image" chown root:root /etc/postfix/main.cf >/dev/null
done

persist_id=$(date +%s)-$$
persist_sender="persist-$persist_id@example.test"
persist_subject="queued persistence $persist_id"

docker run --detach \
    --name "$container" \
    --publish "127.0.0.1:$persist_smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/persist-dead-config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/persist-queue:/var/spool/postfix" \
    --volume "$work/persist-data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container"
python3 - "$persist_smtp_port" "$persist_sender" "$persist_subject" <<'PY'
import smtplib
import sys

port, sender, subject = int(sys.argv[1]), sys.argv[2], sys.argv[3]
message = (
    "From: %s\r\nTo: recipient@example.test\r\nSubject: %s\r\n\r\npersisted body\r\n"
    % (sender, subject)
)
with smtplib.SMTP("127.0.0.1", port, timeout=10) as client:
    client.sendmail(sender, ["recipient@example.test"], message)
PY
wait_for_queued_sender "$container" "$persist_sender"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null

python3 tests/smtp_sink.py --port "$persist_sink_port" \
    --output "$work/persist-messages.txt" &
persist_sink_pid=$!
wait_for_sink "$persist_sink_port"

docker run --detach \
    --name "$container" \
    --publish "127.0.0.1:$persist_smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/persist-config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/persist-queue:/var/spool/postfix" \
    --volume "$work/persist-data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container"
docker exec "$container" postqueue -f
wait_for_message "$work/persist-messages.txt" "$persist_subject"
wait_for_empty_queue "$container"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null
echo "queued-mail persistence passed (sink down at enqueue, drained after restart)"

# ---------------------------------------------------------------------------
# 5. Invalid configuration must fail fast before SMTP becomes available.
# ---------------------------------------------------------------------------
mkdir -p "$work/bad-config"
cat > "$work/bad-config/main.cf" <<'EOF'
# Deliberately invalid: postfix check must refuse to start from this config.
maillog_file = /dev/stdout
inet_protocols = bogus
EOF
docker run --rm --volume "$work/bad-config:/etc/postfix" \
    "$image" chown root:root /etc/postfix/main.cf >/dev/null
bad_container=postfix-e2e-bad-$(basename "$work")
bad_timeout=${BAD_CONFIG_TIMEOUT:-30}
set +e
docker run --rm --name "$bad_container" \
    --publish "127.0.0.1:$bad_smtp_port:25" \
    --volume "$work/bad-config/main.cf:/etc/postfix/main.cf:ro" \
    "$image" >"$work/bad-config.log" 2>&1 &
bad_run_pid=$!
set -e
# Watch the process and the SMTP port at the same time until the process exits
# or a bounded deadline expires. A fixed probe window followed by an unbounded
# wait either hangs on a container that stays up without SMTP or misses a late
# SMTP start that happens after the probe loop has finished.
python3 - "$bad_container" "$bad_run_pid" "$bad_smtp_port" "$bad_timeout" <<'PY'
import socket
import subprocess
import sys
import time

container, pid, port, timeout = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])
deadline = time.monotonic() + timeout


def client_exited():
    # bash/sh keeps a background child as a zombie until it is waited for.
    # Reading its state avoids a second `wait` in this process, which could not
    # reap another process's child.
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii") as handle:
            state = handle.read().split(") ", 1)[1].split()[0]
        return state in ("Z", "X")
    except (OSError, IndexError):
        return True


def smtp_available():
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3) as sock:
            # Docker's published-port proxy accepts TCP connections even when
            # no SMTP server is running, so require a real SMTP greeting.
            sock.settimeout(0.5)
            return sock.recv(128).startswith(b"220")
    except OSError:
        return False


while time.monotonic() < deadline:
    if smtp_available():
        raise SystemExit("SMTP became available with an invalid configuration")
    if client_exited():
        sys.exit(0)
    time.sleep(0.1)

print("invalid-config container did not exit within %gs; captured logs:" % timeout,
      file=sys.stderr)
subprocess.run(["docker", "logs", container], stdout=sys.stderr,
               stderr=sys.stderr, check=False)
raise SystemExit("invalid-config supervision timed out")
PY
set +e
wait "$bad_run_pid"
bad_code=$?
set -e
[ "$bad_code" -ne 0 ] || {
    echo "invalid configuration exited successfully" >&2
    exit 1
}
grep -q 'fatal:' "$work/bad-config.log" || {
    echo "no fatal configuration error logged" >&2
    exit 1
}
echo "invalid-config fail-fast passed (exit $bad_code, SMTP never available)"

# ---------------------------------------------------------------------------
# 6. Hardened run: read-only rootfs, tmpfs /tmp, writable queue/data volumes,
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

# Restart smoke check with the same writable volumes. Persistence is proven
# separately in section 4 with a message that was queued while the sink was down.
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
# 7. Optional dev-image tool assertions. Skipped cleanly when no image given.
# ---------------------------------------------------------------------------
if [ -z "$dev_image" ]; then
    echo "dev-image checks skipped (no DEV_IMAGE / second argument supplied)"
else
    dev_version=$(docker run --rm "$dev_image" postconf mail_version | awk '{print $NF}')
    [ "$dev_version" = "$version" ] || {
        echo "dev-image version mismatch: expected $version, got $dev_version" >&2
        exit 1
    }
    echo "dev image mail_version: $dev_version (matches standard image)"
    for tool in $dev_tools; do
        docker run --rm "$dev_image" sh -c "command -v '$tool' >/dev/null 2>&1" || {
            echo "dev image is missing tool: $tool" >&2
            exit 1
        }
    done
    echo "dev-image tool checks passed ($dev_tools)"
fi

echo "end-to-end tests passed for $image"
