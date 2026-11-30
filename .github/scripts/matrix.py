#!/usr/bin/env python3
"""Turn `python3 scripts/manifest.py list-supported` into an Actions matrix JSON.

The matrix is computed at workflow run time from the supported manifest entries,
so adding a supported branch does not require editing the workflow.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from flavor_targets import TARGETS

ROOT = Path(__file__).resolve().parents[2]


def supported_releases() -> list[dict]:
    result = subprocess.run(
        [sys.executable, "scripts/manifest.py", "list-supported"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    releases = json.loads(result.stdout)
    if not releases:
        raise ValueError("manifest has no supported releases; refusing to build an empty matrix")
    return releases


def build_matrix(releases: list[dict], flavor: str, image_prefix: str) -> dict:
    if flavor not in TARGETS:
        raise ValueError(f"invalid flavor: {flavor!r}")
    include = []
    for release in releases:
        version = release["version"]
        include.append(
            {
                "version": version,
                "branch": release["branch"],
                "sha256": release["sha256"],
                "flavor": flavor,
                "target": TARGETS[flavor],
                "image": f"{image_prefix}:{version}-{flavor}",
            }
        )
    return {"include": include}


def self_test() -> int:
    expected_targets = {"standard": "runtime", "dev": "dev"}
    if TARGETS != expected_targets:
        raise ValueError(f"unexpected flavor targets: {TARGETS!r}")

    releases = [{"version": "3.11.8", "branch": "3.11", "sha256": "a" * 64}]
    for flavor, target in expected_targets.items():
        matrix = build_matrix(releases, flavor, "postfix-ci")
        expected = {
            "version": "3.11.8",
            "branch": "3.11",
            "sha256": "a" * 64,
            "flavor": flavor,
            "target": target,
            "image": f"postfix-ci:3.11.8-{flavor}",
        }
        if matrix != {"include": [expected]}:
            raise ValueError(f"unexpected {flavor} matrix: {matrix!r}")
    try:
        build_matrix(releases, "unknown", "postfix-ci")
    except ValueError:
        pass
    else:
        raise ValueError("unknown flavor was accepted")
    print("matrix self-test passed")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--flavor",
        choices=sorted(TARGETS),
        default="standard",
        help="image flavor to build",
    )
    parser.add_argument(
        "--image-prefix", default="postfix-ci", help="local image name prefix"
    )
    parser.add_argument(
        "--self-test", action="store_true", help="test flavor/target mapping"
    )
    args = parser.parse_args()

    if args.self_test:
        return self_test()

    matrix = build_matrix(supported_releases(), args.flavor, args.image_prefix)
    print(json.dumps(matrix, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, json.JSONDecodeError, subprocess.CalledProcessError) as error:
        print(f"matrix error: {error}", file=sys.stderr)
        raise SystemExit(1)
