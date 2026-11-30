#!/usr/bin/env python3
"""Prove E2E INT/TERM handling removes real Docker resources."""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time


REPO = pathlib.Path(__file__).resolve().parent.parent


def docker(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=check,
        timeout=15,
    )


def container_names() -> set[str]:
    result = docker("ps", "--all", "--format", "{{.Names}}")
    if result.returncode != 0:
        raise RuntimeError("docker ps failed")
    return set(result.stdout.splitlines())


def wait_for_new_container(
    proc: subprocess.Popen[str], before: set[str], prefix: str
) -> str:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("harness exited before cancellation probe: %s" % proc.returncode)
        candidates = sorted(
            name for name in container_names() - before if name.startswith(prefix)
        )
        if candidates:
            return candidates[0]
        time.sleep(0.05)
    raise RuntimeError("no %r container appeared before cancellation deadline" % prefix)


def inspect_value(container: str, template: str) -> str:
    result = docker("inspect", "--format", template, container)
    if result.returncode != 0:
        raise RuntimeError("could not inspect cancellation probe container %s" % container)
    return result.stdout.strip()


def shell_function(source: str, name: str) -> str:
    marker = name + "() {"
    start = source.index(marker)
    end = source.index("\n}", start) + 2
    return source[start:end]


def run_signal_window_regression(root: pathlib.Path) -> None:
    source = (REPO / "scripts/e2e-for-version.sh").read_text(encoding="utf-8")
    functions = "\n\n".join(
        shell_function(source, name) for name in ("signal_child", "forward_signal")
    )
    for group in (False, True):
        if group and shutil.which("setsid") is None:
            print("signal-window group sweep skipped (setsid unavailable)")
            continue
        case = root / ("signal-window-%s" % str(group).lower())
        case.mkdir()
        child = case / "child.sh"
        child.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "ready=$1\n"
            "term=$2\n"
            "trap 'printf TERM > \"$term\"; exit 0' TERM\n"
            ": > \"$ready\"\n"
            "while :; do sleep 1; done\n",
            encoding="utf-8",
        )
        harness = case / "harness.sh"
        harness.write_text(
            "set -eu\n"
            "tmp=$1\n"
            "child_script=$2\n"
            "ready=$3\n"
            "term=$4\n"
            "pid_file=$5\n"
            "child_group=%s\n"
            "child_pid=\n"
            "%s\n"
            "if [ \"$child_group\" = true ]; then\n"
            "    setsid sh \"$child_script\" \"$ready\" \"$term\" &\n"
            "else\n"
            "    sh \"$child_script\" \"$ready\" \"$term\" &\n"
            "fi\n"
            "printf '%%s\\n' \"$!\" > \"$pid_file\"\n"
            "while [ ! -e \"$ready\" ]; do sleep 0.01; done\n"
            "forward_signal TERM 143\n"
            % (str(group).lower(), functions),
            encoding="utf-8",
        )
        ready = case / "ready"
        term = case / "term"
        pid_file = case / "child.pid"
        proc = subprocess.Popen(
            ["sh", str(harness), str(case), str(child), str(ready), str(term), str(pid_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            output, _ = proc.communicate(timeout=15)
            if proc.returncode != 143:
                raise RuntimeError("expected status 143, got %s: %s" % (proc.returncode, output))
            if not term.exists() or term.read_text(encoding="ascii") != "TERM":
                raise RuntimeError("empty-PID sweep did not signal its background child")
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if pid_file.exists():
                child_pid = int(pid_file.read_text(encoding="ascii").strip())
                try:
                    if group:
                        os.killpg(child_pid, signal.SIGKILL)
                    else:
                        os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        print("signal-window empty-PID sweep passed (child_group=%s)" % str(group).lower())


def run_sink_host_regression() -> None:
    source = (REPO / "tests/e2e.sh").read_text(encoding="utf-8")
    image_match = re.search(
        r"^python_image=(python:3-alpine@sha256:[0-9a-f]{64})$", source, re.MULTILINE
    )
    probe_match = re.search(r"probe = r'''(.*?)'''", source, re.DOTALL)
    if image_match is None or probe_match is None:
        raise RuntimeError("could not extract the pinned helper image/readiness probe")
    helper_image = image_match.group(1)
    probe = probe_match.group(1)
    token = secrets.token_hex(16)
    run_id = "readiness-%d" % time.time_ns()
    network = "postfix-e2e-net-" + run_id
    container = "postfix-e2e-sink-" + run_id
    volume = container + "-messages"
    try:
        docker("network", "create", network)
        docker("volume", "create", volume)
        docker(
            "create", "--name", container, "--network", network,
            "--network-alias", "smtp-sink", "--volume", volume + ":/messages",
            helper_image, "python3", "/smtp_sink.py", "--port", "2525",
            "--output", "/messages/messages.txt", "--ready-file", "/messages/ready.json",
            "--banner-token", token,
        )
        docker("cp", str(REPO / "tests/smtp_sink.py"), container + ":/smtp_sink.py")
        docker("start", container)
        deadline = time.monotonic() + 10
        while True:
            valid = docker("exec", container, "python3", "-c", probe, token, check=False)
            if valid.returncode == 0:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("valid readiness probe failed: " + valid.stdout)
            time.sleep(0.05)

        set_host = (
            "import json,pathlib,sys; "
            "p=pathlib.Path('/messages/ready.json'); "
            "d=json.loads(p.read_text()); d['host']=sys.argv[1]; "
            "p.write_text(json.dumps(d))"
        )
        for host in ("127.0.0.1", "::1", "localhost", "0.0.0.0", "::"):
            docker("exec", container, "python3", "-c", set_host, host)
            result = docker("exec", container, "python3", "-c", probe, token, check=False)
            expected = (
                "not a numeric interface address"
                if host == "localhost"
                else "loopback/unspecified"
            )
            if result.returncode == 0 or expected not in result.stdout:
                raise RuntimeError(
                    "readiness accepted forbidden host %r: %s" % (host, result.stdout)
                )
        print("sink-host readiness negative probes passed")
    finally:
        docker("rm", "--force", container, check=False)
        docker("network", "rm", network, check=False)
        docker("volume", "rm", "--force", volume, check=False)


def run_case(
    name: str,
    command: list[str],
    prefix: str,
    sig: signal.Signals,
    expected_status: int,
    log_dir: pathlib.Path,
) -> None:
    before = container_names()
    log_path = log_dir / (name + ".log")
    resource = ""
    network = ""
    volume = ""
    proc: subprocess.Popen[str] | None = None
    try:
        with log_path.open("w", encoding="utf-8") as log:
            proc = subprocess.Popen(
                command,
                cwd=REPO,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            resource = wait_for_new_container(proc, before, prefix)
            if prefix == "postfix-e2e-sink-":
                network = inspect_value(
                    resource,
                    "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{end}}",
                )
                volume = inspect_value(
                    resource,
                    '{{range .Mounts}}{{if eq .Destination "/messages"}}{{.Name}}{{end}}{{end}}',
                )
                if not network or not volume:
                    raise RuntimeError("sink probe did not expose its network/volume")
            os.killpg(proc.pid, sig)
            try:
                status = proc.wait(timeout=45)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
                raise RuntimeError("harness did not exit after cancellation")

        if status != expected_status:
            raise RuntimeError(
                "expected cancellation status %s, got %s" % (expected_status, status)
            )
        if docker("inspect", resource).returncode == 0:
            raise RuntimeError("cancelled container still exists: %s" % resource)
        if network:
            if docker("network", "inspect", network).returncode == 0:
                raise RuntimeError("cancelled test network still exists: %s" % network)
            attached = docker(
                "ps", "--all", "--filter", "network=" + network,
                "--format", "{{.Names}}",
            )
            if attached.returncode != 0 or attached.stdout.strip():
                raise RuntimeError("containers remain on cancelled test network: %r" % attached.stdout)
        if volume and docker("volume", "inspect", volume).returncode == 0:
            raise RuntimeError("cancelled sink volume still exists: %s" % volume)
        print("cancellation cleanup passed: %s (%s)" % (name, signal.Signals(sig).name))
    except Exception as exc:
        if log_path.exists():
            print(log_path.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
        raise RuntimeError("%s: %s" % (name, exc)) from exc
    finally:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=10)
        # Best-effort cleanup after a failed assertion; never mask the failure.
        if resource:
            docker("rm", "--force", resource)
        if network:
            attached = docker(
                "ps", "--all", "--filter", "network=" + network,
                "--format", "{{.Names}}",
            )
            for name in attached.stdout.splitlines():
                docker("rm", "--force", name)
            docker("network", "rm", network)
        if volume:
            docker("volume", "rm", "--force", volume)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    args = parser.parse_args()
    version = subprocess.run(
        [sys.executable, "scripts/manifest.py", "latest-version"],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=True,
    ).stdout.strip()

    temp_root = "/tmp/opencode" if pathlib.Path("/tmp/opencode").is_dir() else None
    with tempfile.TemporaryDirectory(
        prefix="postfix-e2e-cancellation-", dir=temp_root
    ) as temporary:
        log_dir = pathlib.Path(temporary)
        run_signal_window_regression(log_dir)
        run_sink_host_regression()
        run_case(
            "e2e-term",
            ["sh", "tests/e2e.sh", args.image],
            "postfix-e2e-sink-",
            signal.SIGTERM,
            143,
            log_dir,
        )
        run_case(
            "version-wrapper-int",
            ["sh", "scripts/e2e-for-version.sh", version, args.image],
            "postfix-e2e-sink-",
            signal.SIGINT,
            130,
            log_dir,
        )
        run_case(
            "tls-term",
            ["sh", "tests/e2e-tls.sh", args.image],
            "postfix-e2e-tls-",
            signal.SIGTERM,
            143,
            log_dir,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from exc
