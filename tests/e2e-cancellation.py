#!/usr/bin/env python3
"""Prove E2E INT/TERM handling removes real Docker resources."""

from __future__ import annotations

import argparse
import os
import pathlib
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
        stderr=subprocess.DEVNULL,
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
