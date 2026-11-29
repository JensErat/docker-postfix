#!/usr/bin/env python3
"""Turn `python3 scripts/manifest.py list-supported` into an Actions matrix JSON.

The matrix is computed at workflow run time, so it works with the current
3.11-only manifest and expands automatically as supported branches are added.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flavor", default="standard", help="image flavor to build")
    parser.add_argument("--image-prefix", default="postfix-ci", help="local image name prefix")
    args = parser.parse_args()

    if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*", args.flavor):
        raise ValueError(f"invalid flavor: {args.flavor!r}")

    releases = supported_releases()
    latest = max(
        releases,
        key=lambda release: tuple(int(part) for part in release["version"].split(".")),
    )
    include = []
    for release in releases:
        version = release["version"]
        include.append(
            {
                "version": version,
                "branch": release["branch"],
                "sha256": release["sha256"],
                "flavor": args.flavor,
                "image": f"{args.image_prefix}:{version}-{args.flavor}",
                # tests/e2e.sh asserts manifest.py latest-version, so only the
                # latest entry may run it until that harness accepts a version.
                "e2e": str(release is latest).lower(),
            }
        )

    print(json.dumps({"include": include}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, json.JSONDecodeError, subprocess.CalledProcessError) as error:
        print(f"matrix error: {error}", file=sys.stderr)
        raise SystemExit(1)
