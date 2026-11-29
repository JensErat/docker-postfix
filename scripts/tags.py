#!/usr/bin/env python3
"""Emit SemVer-compatible image tags for a build."""

from __future__ import annotations

import argparse
import json
import re


def numeric(value: int, name: str) -> int:
    if value < 1 or str(value).startswith("0"):
        raise ValueError(f"{name} must be a positive integer without leading zeroes")
    return value


def tags(version: str, flavor: str, branch: str, run_number: int, run_attempt: int, latest: bool) -> list[str]:
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"invalid version: {version}")
    run = f"{numeric(run_number, 'run_number')}.{numeric(run_attempt, 'run_attempt')}"

    if flavor == "standard":
        result = [f"{version}-{run}", version, branch, branch.split(".")[0]]
        if latest:
            result.append("latest")
    elif flavor == "dev":
        result = [f"{version}-dev.{run}", f"{version}-dev"]
    else:
        raise ValueError(f"unknown flavor: {flavor}")

    seen: set[str] = set()
    return [tag for tag in result if not (tag in seen or seen.add(tag))]


def self_test() -> None:
    assert tags("3.11.8", "dev", "3.11", 42, 1, False) == ["3.11.8-dev.42.1", "3.11.8-dev"]
    assert tags("3.11.8", "standard", "3.11", 42, 2, True) == [
        "3.11.8-42.2",
        "3.11.8",
        "3.11",
        "3",
        "latest",
    ]
    try:
        tags("3.11.8", "standard", "3.11", 0, 1, False)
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

    print(
        json.dumps(
            tags(args.version, args.flavor, args.branch, args.run_number, args.run_attempt, args.latest)
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(f"tag error: {error}")
        raise SystemExit(1)
