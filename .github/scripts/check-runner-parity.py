#!/usr/bin/env python3
"""Check GitHub Actions Ubuntu runner images for architecture parity.

Renovate updates GitHub-hosted runners per architecture, so a partial update can
leave amd64 jobs on one Ubuntu release and arm64 jobs on another. Every Ubuntu
runner must therefore be an explicit version (never ``ubuntu-latest``) and both
architectures must agree on the same version across all workflows. Workflows are
read as text so the check has no YAML dependency.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

WORKFLOW_DIR = Path(__file__).resolve().parents[1] / "workflows"
RUNS_ON_RE = re.compile(r"^\s*runs-on:\s*(?P<value>.+?)\s*$")
UBUNTU_RE = re.compile(r"^ubuntu-(?P<version>\d+\.\d+)(?P<arm>-arm)?$")
UNPINNED = "ubuntu-latest"


def runner_labels(value: str) -> list[str]:
    """Split a runs-on value into labels, dropping comments and quoting."""
    value = value.split("#", 1)[0].strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return [item.strip().strip("'\"") for item in value.split(",") if item.strip()]


def describe(entries: dict[str, str]) -> str:
    if not entries:
        return "none"
    return ", ".join(f"{version} ({location})" for version, location in sorted(entries.items()))


def collect(name: str, workflow: str, versions: dict[str, dict[str, str]]) -> list[str]:
    """Record Ubuntu runner versions from one workflow and report bad pins."""
    errors: list[str] = []
    for line_number, line in enumerate(workflow.splitlines(), 1):
        match = RUNS_ON_RE.match(line)
        if not match:
            continue
        location = f"{name}:{line_number}"
        for label in runner_labels(match.group("value")):
            if label == UNPINNED:
                errors.append(
                    f"{location}: {UNPINNED} is not pinned; use an explicit ubuntu-X.Y image"
                )
                continue
            ubuntu = UBUNTU_RE.match(label)
            if not ubuntu:
                continue
            architecture = "arm64" if ubuntu.group("arm") else "amd64"
            versions[architecture].setdefault(ubuntu.group("version"), location)
    return errors


def check_workflows(workflows: dict[str, str]) -> list[str]:
    errors: list[str] = []
    versions: dict[str, dict[str, str]] = {"amd64": {}, "arm64": {}}
    for name, workflow in workflows.items():
        errors.extend(collect(name, workflow, versions))
    if set(versions["amd64"]) != set(versions["arm64"]):
        errors.append(
            "Ubuntu runner versions must match across architectures: "
            f"amd64={describe(versions['amd64'])}, arm64={describe(versions['arm64'])}"
        )
    return errors


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def self_test() -> None:
    amd64 = "jobs:\n  build:\n    runs-on: ubuntu-24.04\n"
    arm64 = "jobs:\n  arm:\n    runs-on: ubuntu-24.04-arm\n"
    good = amd64 + arm64
    require(check_workflows({"good.yml": good}) == [], "matching runner versions must pass")
    require(
        check_workflows({"amd64.yml": amd64, "arm64.yml": arm64}) == [],
        "parity must be checked across workflows, not per file",
    )

    cases = (
        (
            "unpinned ubuntu-latest",
            good.replace("ubuntu-24.04-arm", UNPINNED),
            UNPINNED,
        ),
        (
            "arm64 version drift",
            good.replace("ubuntu-24.04-arm", "ubuntu-26.04-arm"),
            "must match across architectures",
        ),
        (
            "amd64 version drift",
            good.replace("runs-on: ubuntu-24.04\n", "runs-on: ubuntu-26.04\n"),
            "must match across architectures",
        ),
        (
            "missing arm64 entry",
            amd64,
            "must match across architectures",
        ),
    )
    for description, workflow, expected in cases:
        errors = check_workflows({"mutated.yml": workflow})
        require(bool(errors), f"{description} mutation was not rejected")
        require(
            any(expected in error for error in errors),
            f"{description} failed for an unexpected reason: {errors}",
        )
        print(f"rejected expected regression: {description}")

    other = "jobs:\n  mac:\n    runs-on: macos-15\n  windows:\n    runs-on: windows-2025\n"
    require(check_workflows({"other.yml": other}) == [], "non-Ubuntu runners must be ignored")


def main() -> int:
    if sys.argv[1:] not in ([], ["--self-test"]):
        print("usage: check-runner-parity.py [--self-test]", file=sys.stderr)
        return 2

    paths = sorted(WORKFLOW_DIR.glob("*.yml"))
    if not paths:
        print(f"runner parity check failed: no workflows in {WORKFLOW_DIR}", file=sys.stderr)
        return 1

    workflows = {path.name: path.read_text(encoding="utf-8") for path in paths}
    errors = check_workflows(workflows)
    if errors:
        for error in errors:
            print(f"::error::{error}")
        print("runner parity check failed", file=sys.stderr)
        return 1

    if sys.argv[1:] == ["--self-test"]:
        self_test()
        print("runner parity mutation self-test passed (4 regressions rejected)")
    else:
        print(f"runner parity check passed ({len(workflows)} workflows)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
