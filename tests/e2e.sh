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
alpine_image=alpine:latest@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
python_image=python:3-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd
work=$(mktemp -d /tmp/postfix-e2e.XXXXXX)
run_id=$(basename "$work")
run_token=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
container=postfix-e2e-$run_id
network=postfix-e2e-net-$run_id
sink_container=
sink_volume=
sink_token=
smtp_port=${SMTP_PORT:-2526}
hard_smtp_port=${HARD_SMTP_PORT:-2536}
persist_smtp_port=${PERSIST_SMTP_PORT:-2543}
bad_smtp_port=${BAD_CONFIG_SMTP_PORT:-2548}
stop_delivery_sink_port=${STOP_DELIVERY_SINK_PORT:-2549}
stop_delivery_smtp_port=${STOP_DELIVERY_SMTP_PORT:-2550}
restart_smtp_port=${RESTART_SMTP_PORT:-2551}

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

stop_sink() {
    if [ -n "${sink_container:-}" ]; then
        docker rm -f "$sink_container" >/dev/null 2>&1 || true
        sink_container=
    fi
    if [ -n "${sink_volume:-}" ]; then
        docker volume rm --force "$sink_volume" >/dev/null 2>&1 || true
        sink_volume=
    fi
    sink_token=
}

cleanup() {
    # A second cancellation must not interrupt resource cleanup halfway through.
    trap '' INT TERM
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
    if [ -n "${stop_delivery_sink_pid:-}" ]; then
        kill "$stop_delivery_sink_pid" >/dev/null 2>&1 || true
        wait "$stop_delivery_sink_pid" 2>/dev/null || true
    fi
    stop_sink
    docker network rm "$network" >/dev/null 2>&1 || true
    docker run --rm --user root --volume "$work:/work" "$alpine_image" \
        sh -c 'rm -rf /work/* /work/.[!.]*' >/dev/null 2>&1 || true
    rmdir "$work" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait_for_sink() {
    python3 - "$1" "$2" "${SINK_READY_TIMEOUT:-15}" <<'PY'
import subprocess
import sys
import time

container, expected_token, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])
probe = r'''
import ipaddress
import json
import os
import pathlib
import socket
import sys

ready = json.loads(pathlib.Path("/messages/ready.json").read_text(encoding="utf-8"))
try:
    host = ipaddress.ip_address(ready["host"])
except (TypeError, ValueError):
    raise SystemExit("sink readiness host is not a numeric interface address: %r" % ready["host"])
if host.is_loopback or host.is_unspecified:
    raise SystemExit("sink readiness host is loopback/unspecified: %s" % host)
pid = ready["pid"]
if pid != 1:
    raise SystemExit("sink readiness PID is not container PID 1: %r" % pid)
cmdline = pathlib.Path("/proc/1/cmdline").read_bytes().split(b"\0")
if b"/smtp_sink.py" not in cmdline:
    raise SystemExit("container PID 1 is not the harness SMTP sink")
os.kill(pid, 0)
stat = pathlib.Path("/proc/%d/stat" % pid).read_text(encoding="ascii")
start_time = stat.rsplit(")", 1)[1].split()[19]
if start_time != ready["start_time"]:
    raise SystemExit("sink readiness PID was reused")
if ready["banner_token"] != sys.argv[1]:
    raise SystemExit("sink readiness banner token mismatch")
with socket.create_connection((str(host), ready["port"]), timeout=1) as sock:
    with sock.makefile("rb") as stream:
        banner = stream.readline(256)
expected = ("220 e2e-sink %s ESMTP\r\n" % sys.argv[1]).encode("ascii")
if banner != expected:
    raise SystemExit("unexpected SMTP sink banner: %r" % banner)
'''
deadline = time.monotonic() + timeout
last_error = "no probe output"
while time.monotonic() < deadline:
    try:
        result = subprocess.run(
            ["docker", "exec", container, "python3", "-c", probe, expected_token],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=2,
            check=False,
        )
    except subprocess.TimeoutExpired:
        last_error = "sink readiness probe timed out"
    else:
        if result.returncode == 0:
            sys.exit(0)
        last_error = result.stdout.decode("utf-8", errors="replace").strip()
    time.sleep(0.1)
raise SystemExit(
    "harness-owned SMTP sink did not become ready within %gs: %s"
    % (timeout, last_error)
)
PY
}

start_sink() {
    stop_sink
    sink_token=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
    sink_container=postfix-e2e-sink-$run_id
    sink_volume=$sink_container-messages
    docker volume create "$sink_volume" >/dev/null
    # Copy the helper into an image container instead of bind-mounting host code
    # or relying on detached stdin semantics, which differ across Docker versions.
    docker create \
        --name "$sink_container" \
        --network "$network" \
        --network-alias smtp-sink \
        --volume "$sink_volume:/messages" \
        "$python_image" python3 /smtp_sink.py \
        --port 2525 \
        --output /messages/messages.txt \
        --ready-file /messages/ready.json \
        --banner-token "$sink_token" >/dev/null
    docker cp tests/smtp_sink.py "$sink_container:/smtp_sink.py"
    docker start "$sink_container" >/dev/null
    wait_for_sink "$sink_container" "$sink_token"
}

capture_diagnostics() {
    # capture_diagnostics <container-name> <phase-label>
    # Preserve forensic state before cleanup removes the container and workdir.
    diag_container=$1
    diag_phase=$(printf '%s' "$2" | tr ' ' '-')
    diag_root=${E2E_DIAGNOSTICS_DIR:-${TMPDIR:-/tmp}/postfix-e2e-diagnostics}
    diag_bundle=$diag_root/$(date -u +%Y%m%dT%H%M%SZ)-$diag_phase
    mkdir -p "$diag_bundle/mounts"
    {
        echo "phase: $2"
        echo "container: $diag_container"
        echo "image: $image"
        echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
        uname -a
        docker version
    } > "$diag_bundle/summary.txt" 2>&1 || true
    docker inspect "$diag_container" > "$diag_bundle/inspect.json" 2>&1 || true
    docker logs --timestamps "$diag_container" > "$diag_bundle/logs.txt" 2>&1 || true
    docker diff "$diag_container" > "$diag_bundle/diff.txt" 2>&1 || true
    docker ps -a --no-trunc > "$diag_bundle/ps.txt" 2>&1 || true
    ss -lntp > "$diag_bundle/listen.txt" 2>&1 || true
    df -h > "$diag_bundle/df.txt" 2>&1 || true
    docker cp "$diag_container:/var/spool/postfix/pid" "$diag_bundle/queue-pid" >/dev/null 2>&1 || true
    docker inspect --format '{{range .Mounts}}{{if eq .Type "bind"}}{{.Source}}{{"\n"}}{{end}}{{end}}' \
        "$diag_container" 2>/dev/null |
        while IFS= read -r diag_source; do
            if [ -z "$diag_source" ] || [ ! -e "$diag_source" ]; then
                continue
            fi
            diag_name=$(printf '%s' "$diag_source" | tr '/' '_')
            {
                ls -la "$diag_source"
                find "$diag_source" -maxdepth 2 -ls
            } > "$diag_bundle/mounts/$diag_name.txt" 2>&1 || true
        done
    diag_since=$(docker inspect --format '{{.Created}}' "$diag_container" 2>/dev/null || true)
    if [ -n "$diag_since" ]; then
        docker events --since "$diag_since" --until "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            --filter "container=$diag_container" > "$diag_bundle/events.txt" 2>&1 || true
    fi
    echo "E2E diagnostics for [$2] written to $diag_bundle" >&2
}

wait_for_postfix() {
    # wait_for_postfix <container-name> <phase-label>
    # The label identifies which e2e phase a startup failure belongs to.
    if ! python3 - "$1" "$2" "${POSTFIX_START_TIMEOUT:-30}" <<'PY'
import subprocess
import sys
import time

container, label, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])


def container_logs(timeout=5):
    logs = subprocess.run(
        ["docker", "logs", container],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )
    return logs.stdout


def container_state(timeout=2):
    state = subprocess.run(
        ["docker", "inspect", "--format",
         "exitCode={{.State.ExitCode}} status={{.State.Status}} "
         "running={{.State.Running}} oomKilled={{.State.OOMKilled}} "
         "restartCount={{.RestartCount}} error={{.State.Error}}",
         container],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )
    if state.returncode != 0:
        return "inspect failed (exit %s): %s" % (
            state.returncode, state.stdout.strip(),
        )
    return state.stdout.strip()


deadline = time.monotonic() + timeout
while time.monotonic() < deadline:
    try:
        result = subprocess.run(
            ["docker", "exec", container, "postfix", "status"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result = None
    if result is not None and result.returncode == 0:
        sys.exit(0)
    state = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", container],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=2,
        check=False,
    )
    if state.returncode == 0 and state.stdout.strip() == "false":
        state_text = container_state()
        exit_code = "unknown"
        if state_text.startswith("exitCode="):
            exit_code = state_text.split(None, 1)[0].split("=", 1)[1]
        raise SystemExit(
            "Postfix container exited during startup [%s] (exit code %s):\n"
            "container state: %s\n%s"
            % (label, exit_code, state_text, container_logs())
        )
    time.sleep(0.1)
raise SystemExit(
    "Postfix did not start within %gs [%s]:\n%s"
    % (timeout, label, container_logs())
)
PY
    then
        capture_diagnostics "$1" "$2"
        return 1
    fi
}

wait_for_message() {
    # wait_for_message <subject> <sender> <recipient> <exact-body>
    python3 - "$sink_container" "$sink_token" "$1" "$2" "$3" "$4" \
        "${MESSAGE_TIMEOUT:-30}" <<'PY'
import json
import subprocess
import sys
import time

container, token, subject, sender, recipient, body, timeout = (
    sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6],
    float(sys.argv[7]),
)
expected_headers = {
    "From: " + sender,
    "To: " + recipient,
    "Subject: " + subject,
}


def matches(record):
    if not isinstance(record, dict) or record.get("sink_token") != token:
        return False
    message = record.get("message")
    if not isinstance(message, str):
        return False
    header_block, separator, actual_body = message.partition("\r\n\r\n")
    if not separator:
        return False
    headers = set(header_block.split("\r\n"))
    # Every harness message is submitted with one terminating CRLF; require it
    # exactly rather than accepting a body prefix or an injected extra line.
    return expected_headers <= headers and actual_body == body + "\r\n"


deadline = time.monotonic() + timeout
last_output = ""
while time.monotonic() < deadline:
    result = subprocess.run(
        ["docker", "exec", container, "cat", "/messages/messages.txt"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=False,
    )
    if result.returncode == 0:
        last_output = result.stdout.decode("utf-8", errors="replace")
        for line in last_output.splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if matches(record):
                sys.exit(0)
    time.sleep(0.1)
raise SystemExit(
    "message %r with exact envelope/body was not delivered to the harness-owned "
    "SMTP sink within %gs; sink output: %r"
    % (subject, timeout, last_output)
)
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

flush_queue() {
    python3 - "$1" <<'PY'
import subprocess
import sys
import time

container = sys.argv[1]
last_output = ""
for _ in range(100):
    result = subprocess.run(
        ["docker", "exec", container, "postqueue", "-f"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    last_output = result.stdout.decode("utf-8", errors="replace")
    if result.returncode == 0:
        sys.exit(0)
    time.sleep(0.1)
raise SystemExit("postqueue -f did not succeed:\n" + last_output)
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
        --network "$network" \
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
    # make_config <config-dir>: only the per-run network gateway is trusted so
    # host-published SMTP works while peer containers remain untrusted relay clients.
    config_dir=$1
    mkdir -p "$config_dir"
    cp config/main.cf "$config_dir/main.cf"
    gateway=$(docker network inspect "$network" --format '{{(index .IPAM.Config 0).Gateway}}')
    sed -i "s|^mynetworks = .*|mynetworks = 127.0.0.0/8, [::1]/128, $gateway/32|" "$config_dir/main.cf"
    cat >> "$config_dir/main.cf" <<EOF

relayhost = [smtp-sink]:2525
EOF
}

stop_during_delivery() {
    stop_delivery_dir=$work/stop-delivery
    mkdir -p "$stop_delivery_dir/config" "$stop_delivery_dir/queue" \
        "$stop_delivery_dir/data" "$stop_delivery_dir/control"
    chmod 0777 "$stop_delivery_dir/control"
    make_config "$stop_delivery_dir/config"
    cp config/master.cf "$stop_delivery_dir/config/master.cf"
    gateway=$(docker network inspect "$network" --format '{{(index .IPAM.Config 0).Gateway}}')
    sed -i '/^relayhost = /d' "$stop_delivery_dir/config/main.cf"
    cat >> "$stop_delivery_dir/config/main.cf" <<EOF

relayhost = [$gateway]:$stop_delivery_sink_port
EOF

    # Two real Postfix children deliberately ignore TERM, making premature
    # namespace teardown deterministic. After release, the fixture derives its
    # actual PGID from /proc and waits for every other non-zombie group member
    # to exit. The lingering peer proves fixture.done cannot be written early.
    cat > "$stop_delivery_dir/fixture.sh" <<'EOF_STOP_FIXTURE'
#!/bin/sh
set -eu
umask 022
queue=/var/spool/postfix
control=/tmp/stop-delivery-control
trap '' HUP INT QUIT TERM PIPE
# /proc/<pid>/stat is "pid (comm) state ppid pgid ...". comm is the process
# name and may contain spaces and parentheses; it is parenthesized but not
# quoted, so parse it with the last ')' instead of fixed-width fields.
parse_proc_stat() {
    # parse_proc_stat <stat-file>: sets stat_pid, stat_comm, stat_state,
    # stat_ppid and stat_pgid. Returns non-zero for unreadable/malformed input.
    IFS= read -r stat_line < "$1" || return 1
    case $stat_line in
        *')'*) ;;
        *) return 1 ;;
    esac
    stat_pid=${stat_line%% *}
    stat_comm=${stat_line#*(}
    stat_comm=${stat_comm%)*}
    stat_fields=${stat_line##*)}
    # Word splitting is intentional: stat_fields is space-separated.
    # shellcheck disable=SC2086
    set -- $stat_fields
    stat_state=${1:-}
    # shellcheck disable=SC2034  # callers consume this as parser output
    stat_ppid=${2:-}
    stat_pgid=${3:-}
    case $stat_pid:$stat_pgid in
        *[!0-9:]*|:*|*:) return 1 ;;
    esac
    [ -n "$stat_state" ]
}
printf '%s\n' "$$" > "$queue/stop-delivery-fixture.pid"
if ! parse_proc_stat "/proc/$$/stat"; then
    printf '%s\n' "cannot parse /proc/$$/stat" >&2
    exit 1
fi
self_pgid=$stat_pgid
printf '%s\n' "$self_pgid" > "$queue/stop-delivery-fixture.pgid"
while [ ! -f "$control/fixture-release" ]; do
    sleep 0.05
done
while :; do
    group_busy=0
    for stat in /proc/[0-9]*/stat; do
        [ -r "$stat" ] || continue
        parse_proc_stat "$stat" || continue
        [ "$stat_pgid" = "$self_pgid" ] || continue
        [ "$stat_pid" = "$$" ] && continue
        case "$stat_state" in
            Z|X) continue ;;
        esac
        group_busy=1
        : > "$queue/stop-delivery-fixture.waiting"
        break
    done
    if [ "$group_busy" -eq 0 ]; then
        break
    fi
    sleep 0.05
done
: > "$queue/stop-delivery-fixture.done"
EOF_STOP_FIXTURE
    cat > "$stop_delivery_dir/linger.sh" <<'EOF_STOP_LINGER'
#!/bin/sh
set -eu
umask 022
queue=/var/spool/postfix
control=/tmp/stop-delivery-control
trap '' HUP INT QUIT TERM PIPE
printf '%s\n' "$$" > "$queue/stop-delivery-linger.pid"
while [ ! -f "$control/linger-release" ]; do
    sleep 0.05
done
: > "$queue/stop-delivery-linger.done"
EOF_STOP_LINGER
    chmod 0755 "$stop_delivery_dir/fixture.sh" "$stop_delivery_dir/linger.sh"
    cat >> "$stop_delivery_dir/config/master.cf" <<'EOF_STOP_MASTER'

stop-delivery-fixture unix n n n 1 1 stop-delivery-fixture
stop-delivery-linger unix n n n 1 1 stop-delivery-linger
EOF_STOP_MASTER

    docker run --rm \
        --volume "$stop_delivery_dir/queue:/var/spool/postfix" \
        --volume "$stop_delivery_dir/data:/var/lib/postfix" \
        "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
    docker run --rm \
        --volume "$stop_delivery_dir/config:/etc/postfix" \
        "$image" chown root:root /etc/postfix/main.cf /etc/postfix/master.cf >/dev/null

    # Hold the final SMTP response after the complete message has arrived. The
    # marker proves delivery is in flight when Docker sends TERM; the release
    # file lets the sink unblock after process-group behavior has been inspected.
    python3 - "$stop_delivery_sink_port" "$stop_delivery_dir" \
        "${STOP_DELIVERY_SINK_HOLD_TIMEOUT:-60}" \
        >"$stop_delivery_dir/sink.log" 2>&1 <<'PY_STOP_SINK' &
import pathlib
import socketserver
import sys
import time

port = int(sys.argv[1])
control = pathlib.Path(sys.argv[2])
hold_timeout = float(sys.argv[3])
started = control / "delivery-started"
release = control / "sink-release"


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            self.wfile.write(b"220 delayed-e2e-sink ESMTP\r\n")
            self.wfile.flush()
            in_data = False
            while True:
                raw = self.rfile.readline()
                if not raw:
                    return
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                command = line.upper()
                if in_data:
                    if line == ".":
                        started.write_text("delivery in flight\n")
                        deadline = time.monotonic() + hold_timeout
                        while not release.exists() and time.monotonic() < deadline:
                            time.sleep(0.02)
                        if not release.exists():
                            self.wfile.write(b"451 4.4.1 Delayed sink timed out\r\n")
                        else:
                            self.wfile.write(b"250 2.0.0 Queued\r\n")
                        self.wfile.flush()
                        return
                elif command.startswith("EHLO") or command.startswith("HELO"):
                    self.wfile.write(b"250-delayed-e2e-sink\r\n250 HELP\r\n")
                elif command.startswith("MAIL FROM") or command.startswith("RCPT TO"):
                    self.wfile.write(b"250 2.1.0 OK\r\n")
                elif command == "DATA":
                    self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    in_data = True
                elif command == "QUIT":
                    self.wfile.write(b"221 2.0.0 Bye\r\n")
                    return
                else:
                    self.wfile.write(b"250 2.0.0 OK\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


with Server(("0.0.0.0", port), Handler) as server:
    server.serve_forever()
PY_STOP_SINK
    stop_delivery_sink_pid=$!
    python3 - "$stop_delivery_sink_port" <<'PY_WAIT_STOP_DELIVERY'
import socket
import sys
import time

port = int(sys.argv[1])
for _ in range(100):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2) as sock:
            if sock.recv(64).startswith(b"220"):
                sys.exit(0)
    except OSError:
        time.sleep(0.1)
raise SystemExit("delayed SMTP sink did not start")
PY_WAIT_STOP_DELIVERY

    docker run --detach \
        --name "$container" \
        --network "$network" \
        --publish "127.0.0.1:$stop_delivery_smtp_port:25" \
        --add-host host.docker.internal:host-gateway \
        --volume "$stop_delivery_dir/config/main.cf:/etc/postfix/main.cf:ro" \
        --volume "$stop_delivery_dir/config/master.cf:/etc/postfix/master.cf:ro" \
        --volume "$stop_delivery_dir/fixture.sh:/usr/libexec/postfix/stop-delivery-fixture:ro" \
        --volume "$stop_delivery_dir/linger.sh:/usr/libexec/postfix/stop-delivery-linger:ro" \
        --volume "$stop_delivery_dir/control:/tmp/stop-delivery-control" \
        --volume "$stop_delivery_dir/queue:/var/spool/postfix" \
        --volume "$stop_delivery_dir/data:/var/lib/postfix" \
        "$image" >/dev/null
    wait_for_postfix "$container" "stop-during-delivery"

    python3 - "$container" "$stop_delivery_dir" "$stop_delivery_smtp_port" \
        "${STOP_DELIVERY_START_TIMEOUT:-30}" "${STOP_DELIVERY_TIMEOUT:-30}" <<'PY_STOP_LIFECYCLE'
import pathlib
import smtplib
import subprocess
import sys
import time
import traceback

container, control, smtp_port, start_timeout, stop_timeout = (
    sys.argv[1], pathlib.Path(sys.argv[2]), int(sys.argv[3]),
    float(sys.argv[4]), float(sys.argv[5]),
)
queue = control / "queue"
fixture_pid_path = queue / "stop-delivery-fixture.pid"
fixture_pgid_path = queue / "stop-delivery-fixture.pgid"
fixture_waiting = queue / "stop-delivery-fixture.waiting"
fixture_done = queue / "stop-delivery-fixture.done"
fixture_release = control / "control" / "fixture-release"
linger_pid_path = queue / "stop-delivery-linger.pid"
linger_done = queue / "stop-delivery-linger.done"
linger_release = control / "control" / "linger-release"
sink_release = control / "sink-release"
stop_process = None


def run(args, timeout=10):
    return subprocess.run(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=timeout, check=False, text=True,
    )


def require(args, timeout=10):
    result = run(args, timeout)
    if result.returncode != 0:
        raise RuntimeError("%s failed: %s" % (" ".join(args), result.stdout))
    return result.stdout


def wait_for(predicate, timeout, description):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise RuntimeError("timed out waiting for " + description)


def process_rows():
    # docker top reports host PIDs, while master.pid and /proc inside the
    # container use namespace PIDs. Read /proc in the target namespace so the
    # fixture and master can be compared directly.
    script = '''
# /proc/<pid>/stat is "pid (comm) state ppid pgid ...". comm is the process
# name and may contain spaces and parentheses; it is parenthesized but not
# quoted, so parse it with the last ')' instead of fixed-width fields.
parse_proc_stat() {
    # parse_proc_stat <stat-file>: sets stat_pid, stat_comm, stat_state,
    # stat_ppid and stat_pgid. Returns non-zero for unreadable/malformed input.
    IFS= read -r stat_line < "$1" || return 1
    case $stat_line in
        *')'*) ;;
        *) return 1 ;;
    esac
    stat_pid=${stat_line%% *}
    stat_comm=${stat_line#*(}
    stat_comm=${stat_comm%)*}
    stat_fields=${stat_line##*)}
    # Word splitting is intentional: stat_fields is space-separated.
    # shellcheck disable=SC2086
    set -- $stat_fields
    stat_state=${1:-}
    # shellcheck disable=SC2034  # callers consume this as parser output
    stat_ppid=${2:-}
    stat_pgid=${3:-}
    case $stat_pid:$stat_pgid in
        *[!0-9:]*|:*|*:) return 1 ;;
    esac
    [ -n "$stat_state" ]
}
for stat in /proc/[0-9]*/stat; do
    [ -r "$stat" ] || continue
    parse_proc_stat "$stat" || continue
    case "$stat_state" in Z|X) continue ;; esac
    printf '%s %s %s\\n' "$stat_pid" "$stat_pgid" "$stat_comm"
done
'''
    output = require(["docker", "exec", container, "sh", "-c", script])
    rows = {}
    malformed = []
    for line in output.splitlines():
        fields = line.split(None, 2)
        if len(fields) != 3:
            malformed.append(line)
            continue
        pid_text, pgid_text, comm = fields
        try:
            pid = int(pid_text)
            pgid = int(pgid_text)
        except ValueError:
            malformed.append(line)
            continue
        rows[pid] = (pgid, comm)
    if malformed:
        print(
            "warning: skipped malformed /proc stat rows: %r" % malformed,
            file=sys.stderr,
        )
    return rows


try:
    wait_for(fixture_pid_path.exists, start_timeout, "the Postfix group fixture")
    wait_for(linger_pid_path.exists, start_timeout, "the lingering group member")
    wait_for(fixture_pgid_path.exists, start_timeout, "the fixture PGID evidence")
    fixture_pid = int(fixture_pid_path.read_text().strip())
    linger_pid = int(linger_pid_path.read_text().strip())
    fixture_pgid = int(fixture_pgid_path.read_text().strip())
    master_pid = int(require([
        "docker", "exec", container, "cat", "/var/spool/postfix/pid/master.pid",
    ]).strip())
    rows = process_rows()
    for label, pid in (("fixture", fixture_pid), ("lingering member", linger_pid)):
        if pid not in rows or rows[pid][0] != master_pid:
            raise RuntimeError(
                "%s is not in the master process group: pid=%s rows=%r"
                % (label, pid, rows)
            )
    if fixture_pgid != master_pid:
        raise RuntimeError(
            "fixture /proc PGID %s does not match master PGID %s"
            % (fixture_pgid, master_pid)
        )

    message = (
        "From: stop-delivery@example.test\r\n"
        "To: recipient@example.test\r\n"
        "Subject: stop during delivery\r\n\r\n"
        "The sink deliberately withholds its final response.\r\n"
    )
    with smtplib.SMTP("127.0.0.1", smtp_port, timeout=10) as client:
        client.sendmail("stop-delivery@example.test", ["recipient@example.test"], message)
    wait_for(
        (control / "delivery-started").exists,
        start_timeout,
        "the delayed sink to receive the complete message",
    )

    grace = max(5, int(stop_timeout) - 5)
    stop_process = subprocess.Popen(
        ["docker", "stop", "--timeout", str(grace), container],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    deadline = time.monotonic() + stop_timeout
    while time.monotonic() < deadline:
        running = require([
            "docker", "inspect", "--format", "{{.State.Running}}", container,
        ]).strip()
        if running != "true":
            raise RuntimeError(
                "container exited after the master stopped but before the "
                "delayed process group was released"
            )
        status = run(["docker", "exec", container, "postfix", "status"])
        if status.returncode != 0:
            break
        if stop_process.poll() is not None:
            raise RuntimeError("docker stop returned before the master stopped")
        time.sleep(0.05)
    else:
        raise RuntimeError("Postfix master did not stop within %gs" % stop_timeout)

    if require([
        "docker", "inspect", "--format", "{{.State.Running}}", container,
    ]).strip() != "true":
        raise RuntimeError(
            "container exited after the master stopped but before the "
            "delayed process group was released"
        )
    rows = process_rows()
    for label, pid in (("fixture", fixture_pid), ("lingering member", linger_pid)):
        if pid not in rows or rows[pid][0] != master_pid:
            raise RuntimeError(
                "PID 1 exited or the %s vanished before release: %r"
                % (label, rows)
            )

    fixture_release.touch()
    sink_release.touch()
    remaining = max(1.0, deadline - time.monotonic())
    wait_for(
        fixture_waiting.exists,
        min(5.0, remaining),
        "the fixture to observe the lingering non-zombie group member",
    )
    if fixture_done.exists():
        raise RuntimeError(
            "fixture declared completion while a live process-group peer remained"
        )
    rows = process_rows()
    if linger_pid not in rows or rows[linger_pid][0] != fixture_pgid:
        raise RuntimeError(
            "lingering process-group peer vanished before its release: %r" % rows
        )

    linger_release.touch()
    remaining = max(1.0, deadline - time.monotonic())
    stop_output, _ = stop_process.communicate(timeout=remaining)
    if stop_process.returncode != 0:
        raise RuntimeError("docker stop failed: " + stop_output)

    state = require([
        "docker", "inspect", "--format",
        "{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}}", container,
    ]).split()
    if len(state) != 3 or state[0] != "false" or state[2] != "false":
        raise RuntimeError("unexpected final container state: %r" % state)
    exit_code = int(state[1])
    if exit_code == 137:
        raise RuntimeError("container was SIGKILLed instead of shutting down orderly")
    if exit_code not in (0, 143):
        raise RuntimeError("unexpected exit code after SIGTERM: %s" % exit_code)

    logs = require(["docker", "logs", container])
    if "stopping the Postfix mail system" not in logs:
        raise RuntimeError("no graceful-shutdown log line found")
    if "with force" in logs:
        raise RuntimeError("Postfix escalated shutdown to force")
    if not fixture_done.exists():
        raise RuntimeError("delayed group fixture did not finish before teardown")
    if not linger_done.exists():
        raise RuntimeError("lingering process-group peer did not finish cleanly")

    print(
        "stop-during-delivery passed (fixture observed a live PGID %s peer, "
        "waited for the group to empty, and exited %s)"
        % (fixture_pgid, exit_code)
    )
except Exception as error:
    print("stop-during-delivery failed: %s" % error, file=sys.stderr)
    traceback.print_exc()
    for evidence in (
        fixture_pid_path, fixture_pgid_path, fixture_waiting, fixture_done,
        linger_pid_path, linger_done, fixture_release, linger_release,
    ):
        if evidence.exists():
            print("%s: %r" % (evidence.name, evidence.read_text()), file=sys.stderr)
    try:
        print("final state: " + require([
            "docker", "inspect", "--format",
            "{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}}", container,
        ]).strip(), file=sys.stderr)
    except Exception:
        pass
    try:
        print(require(["docker", "logs", container]), file=sys.stderr)
    except Exception:
        pass
    raise SystemExit(1)
finally:
    fixture_release.touch()
    linger_release.touch()
    sink_release.touch()
    if stop_process is not None and stop_process.poll() is None:
        stop_process.kill()
        try:
            stop_process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    subprocess.run(
        ["docker", "rm", "-f", container],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
PY_STOP_LIFECYCLE

    kill "$stop_delivery_sink_pid" >/dev/null 2>&1 || true
    wait "$stop_delivery_sink_pid" 2>/dev/null || true
    stop_delivery_sink_pid=
}

reject_untrusted_relay() {
    # reject_untrusted_relay <container-name>
    target=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1")
    # -i is required: without it Docker never forwards this heredoc to python3.
    # smtplib.SMTP.rcpt() returns a (code, message) tuple for normal refusals;
    # it does not raise SMTPRecipientsRefused for a 554 reply.
    docker run --rm -i --network "$network" "$python_image" python3 - "$target" <<'PY'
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

docker network create --driver bridge "$network" >/dev/null

case ${E2E_ONLY:-all} in
    all) ;;
    stop-during-delivery)
        stop_during_delivery
        exit 0
        ;;
    *)
        echo "unknown E2E_ONLY phase: ${E2E_ONLY:-}" >&2
        exit 2
        ;;
esac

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
make_config "$work/config"

docker run --rm \
    --volume "$work/queue:/var/spool/postfix" \
    --volume "$work/data:/var/lib/postfix" \
    "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
docker run --rm \
    --volume "$work/config:/etc/postfix" \
    "$image" chown root:root /etc/postfix/main.cf >/dev/null

start_sink

docker run --detach \
    --name "$container" \
    --network "$network" \
    --publish "127.0.0.1:$smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/queue:/var/spool/postfix" \
    --volume "$work/data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container" "standard run"

docker exec "$container" postfix check
echo "postfix check passed (standard run)"

standard_subject="docker-postfix e2e $run_token"
standard_body="delivery check $run_token"
python3 - "$smtp_port" "$standard_subject" "$standard_body" <<'PY'
import smtplib
import sys

port = int(sys.argv[1])
subject, body = sys.argv[2], sys.argv[3]
message = (
    "From: sender@example.test\r\nTo: recipient@example.test\r\n"
    "Subject: %s\r\n\r\n%s\r\n" % (subject, body)
)
with smtplib.SMTP("127.0.0.1", port, timeout=10) as client:
    client.sendmail("sender@example.test", ["recipient@example.test"], message)
PY
wait_for_message "$standard_subject" sender@example.test recipient@example.test "$standard_body"

reject_untrusted_relay "$container"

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
stop_sink

# ---------------------------------------------------------------------------
# 2a. SIGTERM while the delayed SMTP sink is holding a delivery in flight.
#     PID 1 must remain alive until the complete master process group is gone.
# ---------------------------------------------------------------------------
stop_during_delivery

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
make_config "$work/persist-dead-config"
make_config "$work/persist-config"
docker run --rm \
    --volume "$work/persist-queue:/var/spool/postfix" \
    --volume "$work/persist-data:/var/lib/postfix" \
    "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
for persist_config in "$work/persist-dead-config" "$work/persist-config"; do
    docker run --rm \
        --volume "$persist_config:/etc/postfix" \
        "$image" chown root:root /etc/postfix/main.cf >/dev/null
done

persist_id=$run_token
persist_sender="persist-$persist_id@example.test"
persist_subject="queued persistence $persist_id"
persist_body="persisted body $persist_id"

docker run --detach \
    --name "$container" \
    --network "$network" \
    --publish "127.0.0.1:$persist_smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/persist-dead-config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/persist-queue:/var/spool/postfix" \
    --volume "$work/persist-data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container" "persistence enqueue"
python3 - "$persist_smtp_port" "$persist_sender" "$persist_subject" "$persist_body" <<'PY'
import smtplib
import sys

port, sender, subject, body = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
message = (
    "From: %s\r\nTo: recipient@example.test\r\nSubject: %s\r\n\r\n%s\r\n"
    % (sender, subject, body)
)
with smtplib.SMTP("127.0.0.1", port, timeout=10) as client:
    client.sendmail(sender, ["recipient@example.test"], message)
PY
wait_for_queued_sender "$container" "$persist_sender"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null

start_sink

docker run --detach \
    --name "$container" \
    --network "$network" \
    --publish "127.0.0.1:$persist_smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/persist-config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/persist-queue:/var/spool/postfix" \
    --volume "$work/persist-data:/var/lib/postfix" \
    "$image" >/dev/null
wait_for_postfix "$container" "persistence restart"
flush_queue "$container"
wait_for_message "$persist_subject" "$persist_sender" recipient@example.test "$persist_body"
wait_for_empty_queue "$container"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null
stop_sink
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
    --network "$network" \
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
            state = handle.read().rsplit(")", 1)[1].split()[0]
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
grep -Fq 'postfix: fatal: unknown inet_protocols value "bogus" in "bogus"' \
    "$work/bad-config.log" || {
    echo "no meaningful inet_protocols/bogus fatal configuration error logged" >&2
    exit 1
}
echo "invalid-config fail-fast passed (exit $bad_code, SMTP never available)"

# ---------------------------------------------------------------------------
# 6. Hardened run: read-only rootfs, tmpfs /tmp, writable queue/data volumes,
#    explicit minimal capabilities and no-new-privileges.
# ---------------------------------------------------------------------------
mkdir -p "$work/hard-config" "$work/hard-queue" "$work/hard-data"
make_config "$work/hard-config"
docker run --rm \
    --volume "$work/hard-queue:/var/spool/postfix" \
    --volume "$work/hard-data:/var/lib/postfix" \
    "$image" chown -R postfix:postfix /var/spool/postfix /var/lib/postfix >/dev/null
docker run --rm \
    --volume "$work/hard-config:/etc/postfix" \
    "$image" chown root:root /etc/postfix/main.cf >/dev/null

start_sink

# shellcheck disable=SC2086
docker run --detach \
    --name "$container" \
    --network "$network" \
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
wait_for_postfix "$container" "hardened run"
docker exec "$container" postfix check

hard_subject="hardened e2e $run_token"
hard_body="delivery check $run_token"
python3 - "$hard_smtp_port" "$hard_subject" "$hard_body" <<'PY'
import smtplib
import sys

port = int(sys.argv[1])
subject, body = sys.argv[2], sys.argv[3]
message = (
    "From: sender@example.test\r\nTo: recipient@example.test\r\n"
    "Subject: %s\r\n\r\n%s\r\n" % (subject, body)
)
with smtplib.SMTP("127.0.0.1", port, timeout=10) as client:
    client.sendmail("sender@example.test", ["recipient@example.test"], message)
PY
wait_for_message "$hard_subject" sender@example.test recipient@example.test "$hard_body"

# postdrop is setgid postdrop; no-new-privileges must not break local injection.
postdrop_subject="hardened postdrop $run_token"
postdrop_body="postdrop check $run_token"
docker exec --user postfix "$container" sh -c \
    'printf "To: recipient@example.test\nSubject: %s\n\n%s\n" "$1" "$2" | \
     /usr/sbin/sendmail -oi -f sender@example.test recipient@example.test' \
    sh "$postdrop_subject" "$postdrop_body"
wait_for_message "$postdrop_subject" sender@example.test recipient@example.test "$postdrop_body"

reject_untrusted_relay "$container"
stop_and_check_exit "$container"
docker rm "$container" >/dev/null
stop_sink

# The restart smoke reuses the queue volume. After the verified stop the old
# master is gone, so a leftover master.pid is stale; a reused PID in the fresh
# container would otherwise make the new master abort at startup.
restart_pid_file=$work/hard-queue/pid/master.pid
if [ -e "$restart_pid_file" ]; then
    echo "restart smoke: clearing stale master.pid ($(cat "$restart_pid_file" 2>/dev/null || echo unreadable))"
    # The queue tree is container-owned; remove the stale file as root through
    # the already-pinned helper image.
    docker run --rm --user root --volume "$work/hard-queue:/queue" "$alpine_image" \
        rm -f /queue/pid/master.pid >/dev/null
fi

# Restart smoke check with the same writable volumes. Persistence is proven
# separately in section 4 with a message that was queued while the sink was down.
# It uses its own host port so a lingering binding from the previous container
# cannot affect startup.
# shellcheck disable=SC2086
docker run --detach \
    --name "$container" \
    --network "$network" \
    --read-only \
    --tmpfs /tmp \
    --security-opt no-new-privileges:true \
    $hardened_caps \
    --publish "127.0.0.1:$restart_smtp_port:25" \
    --add-host host.docker.internal:host-gateway \
    --volume "$work/hard-config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/hard-queue:/var/spool/postfix" \
    --volume "$work/hard-data:/var/lib/postfix" \
    "$image" >/dev/null
echo "restart smoke: port=$restart_smtp_port container=$(docker inspect --format '{{.Id}}' "$container" | cut -c1-12) started=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
wait_for_postfix "$container" "hardened restart smoke"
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
