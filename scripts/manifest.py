#!/usr/bin/env python3
"""Read and validate the supported Postfix version manifest."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "versions" / "postfix.json"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def load() -> dict:
    with MANIFEST.open(encoding="utf-8") as handle:
        data = json.load(handle)
    validate(data)
    return data


def validate(data: dict) -> None:
    if data.get("schemaVersion") != 1:
        raise ValueError("schemaVersion must be 1")
    source = data.get("source", {})
    if not source.get("baseUrl", "").startswith("https://"):
        raise ValueError("source.baseUrl must use HTTPS")
    if not re.fullmatch(r"[0-9A-F]{40}", source.get("gpgFingerprint", "")):
        raise ValueError("source.gpgFingerprint must be a 40-character uppercase fingerprint")
    key = ROOT / source.get("gpgKey", "")
    if not key.is_file():
        raise ValueError(f"missing GPG key: {key}")
    releases = data.get("releases")
    if not isinstance(releases, list) or not releases:
        raise ValueError("releases must be a non-empty list")
    seen = set()
    for release in releases:
        version = release.get("version", "")
        if not VERSION_RE.fullmatch(version):
            raise ValueError(f"invalid version: {version}")
        branch = ".".join(version.split(".")[:2])
        if release.get("branch") != branch:
            raise ValueError(f"branch does not match version: {release}")
        if not re.fullmatch(r"[0-9a-f]{64}", release.get("sha256", "")):
            raise ValueError(f"invalid sha256: {version}")
        if version in seen:
            raise ValueError(f"duplicate version: {version}")
        seen.add(version)
    default_branch = data.get("defaultBranch")
    if default_branch not in {release["branch"] for release in releases if release.get("supported")}:
        raise ValueError("defaultBranch must be a supported release branch")


def supported(data: dict) -> list[dict]:
    return [release for release in data["releases"] if release.get("supported")]


def latest(data: dict) -> dict:
    return max(
        supported(data),
        key=lambda release: tuple(int(part) for part in release["version"].split(".")),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=["check", "list-supported", "latest", "latest-version", "latest-sha256"],
    )
    args = parser.parse_args()
    data = load()

    if args.command == "check":
        print(f"valid manifest with {len(supported(data))} supported release(s)")
    elif args.command == "list-supported":
        print(json.dumps(supported(data), indent=2))
    elif args.command == "latest":
        print(json.dumps(latest(data), indent=2))
    elif args.command == "latest-version":
        print(latest(data)["version"])
    elif args.command == "latest-sha256":
        print(latest(data)["sha256"])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, json.JSONDecodeError) as error:
        print(f"manifest error: {error}", file=sys.stderr)
        raise SystemExit(1)
