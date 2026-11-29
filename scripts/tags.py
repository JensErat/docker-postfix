#!/usr/bin/env python3
"""Build SemVer-compatible image tags.

By default only the immutable, run-scoped build tag is emitted. Publishing
aliases are available through ``--mode all`` and are consumed by the promoter
after the full matrix succeeds.
"""

from __future__ import annotations

import argparse
import json
import re

VERSION_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", re.ASCII
)


def validate_inputs(version: str, flavor: str, branch: str, run_number: int, run_attempt: int) -> tuple[str, str, str]:
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"invalid version: {version}")
    expected_branch = ".".join(version.split(".")[:2])
    if branch != expected_branch:
        raise ValueError(f"branch {branch!r} does not match version {version!r}")
    if flavor not in {"standard", "dev"}:
        raise ValueError(f"unknown flavor: {flavor}")
    run = f"{numeric(run_number, 'run_number')}.{numeric(run_attempt, 'run_attempt')}"
    return expected_branch, flavor, run


def numeric(value: int, name: str) -> int:
    if value < 1 or str(value).startswith("0"):
        raise ValueError(f"{name} must be a positive integer without leading zeroes")
    return value


def build_tag(version: str, flavor: str, branch: str, run_number: int, run_attempt: int) -> str:
    _, flavor, run = validate_inputs(version, flavor, branch, run_number, run_attempt)
    return f"{version}-dev.{run}" if flavor == "dev" else f"{version}-{run}"


def tags(version: str, flavor: str, branch: str, run_number: int, run_attempt: int, latest: bool) -> list[str]:
    """Return the immutable tag followed by publish-owned aliases.

    This function is the promotion contract; build jobs must use ``build_tag``
    or ``--mode build`` so they cannot move mutable aliases.
    """
    branch, flavor, run = validate_inputs(version, flavor, branch, run_number, run_attempt)
    if flavor == "dev":
        result = [f"{version}-dev.{run}", f"{version}-dev"]
    else:
        result = [f"{version}-{run}", version, branch, branch.split(".")[0]]
        if latest:
            result.append("latest")

    seen: set[str] = set()
    return [tag for tag in result if not (tag in seen or seen.add(tag))]


def self_test() -> None:
    assert build_tag("3.11.8", "dev", "3.11", 42, 1) == "3.11.8-dev.42.1"
    assert build_tag("3.11.8", "standard", "3.11", 42, 2) == "3.11.8-42.2"
    assert tags("3.11.8", "dev", "3.11", 42, 1, False) == ["3.11.8-dev.42.1", "3.11.8-dev"]
    assert tags("3.11.8", "standard", "3.11", 42, 2, True) == [
        "3.11.8-42.2",
        "3.11.8",
        "3.11",
        "3",
        "latest",
    ]
    invalid = [
        ("03.011.8", "standard", "3.11"),
        ("3.11.8", "standard", "3.10"),
        ("3.11.8", "standard", "3.11-dev"),
        ("٣.١١.٨", "standard", "3.11"),
    ]
    for version, flavor, branch in invalid:
        try:
            build_tag(version, flavor, branch, 42, 1)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected invalid input to be rejected: {version!r}/{branch!r}")
    try:
        build_tag("3.11.8", "standard", "3.11", 0, 1)
    except ValueError:
        pass
    else:
        raise AssertionError("expected run number 0 to be rejected")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=False)
    parser.add_argument("--flavor", choices=["standard", "dev"], required=False)
    parser.add_argument("--branch", required=False)
    parser.add_argument("--run-number", type=int, required=False)
    parser.add_argument("--run-attempt", type=int, required=False)
    parser.add_argument("--latest", action="store_true")
    parser.add_argument("--mode", choices=["build", "all"], default="build")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        print("tag self-test passed")
        return 0

    missing = [
        name
        for name, value in (
            ("version", args.version),
            ("flavor", args.flavor),
            ("branch", args.branch),
            ("run-number", args.run_number),
            ("run-attempt", args.run_attempt),
        )
        if value is None
    ]
    if missing:
        parser.error("missing required arguments: " + ", ".join(missing))

    if args.mode == "build":
        result = [build_tag(args.version, args.flavor, args.branch, args.run_number, args.run_attempt)]
    else:
        result = tags(
            args.version, args.flavor, args.branch, args.run_number, args.run_attempt, args.latest
        )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(f"tag error: {error}")
        raise SystemExit(1)
