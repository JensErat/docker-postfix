#!/usr/bin/env python3
"""Read, validate, and expose the supported Postfix version manifest."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "versions" / "postfix.json"
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", re.ASCII)
FINGERPRINT_RE = re.compile(r"^[0-9A-F]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def load() -> dict:
    with MANIFEST.open(encoding="utf-8") as handle:
        data = json.load(handle)
    validate(data)
    return data


def require_type(value: object, expected: type, name: str) -> None:
    # bool is a subclass of int; reject it where an integer is required.
    if expected is int and isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not a boolean")
    if not isinstance(value, expected):
        raise ValueError(f"{name} must be {expected.__name__}")


def key_fingerprint(key_file: Path) -> str:
    result = subprocess.run(
        [
            "gpg",
            "--batch",
            "--no-default-keyring",
            "--keyring",
            str(key_file),
            "--with-colons",
            "--fingerprint",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"cannot read fingerprint from {key_file}: {result.stderr.strip()}")
    for line in result.stdout.splitlines():
        fields = line.split(":")
        if fields[0] == "fpr":
            return fields[9].upper()
    raise ValueError(f"no fingerprint found in {key_file}")


def validate(data: dict) -> None:
    if not isinstance(data, dict):
        raise ValueError("manifest must be a JSON object")
    require_type(data.get("schemaVersion"), int, "schemaVersion")
    if data["schemaVersion"] != 1:
        raise ValueError("schemaVersion must be 1")

    source = data.get("source")
    require_type(source, dict, "source")
    base_url = source.get("baseUrl", "")
    require_type(base_url, str, "source.baseUrl")
    parsed = urlparse(base_url)
    if parsed.scheme != "https":
        raise ValueError("source.baseUrl must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("source.baseUrl must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError("source.baseUrl must not contain a query or fragment")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in base_url):
        raise ValueError("source.baseUrl must not contain whitespace or control characters")
    if "?" in base_url or "#" in base_url:
        raise ValueError("source.baseUrl must not contain query or fragment delimiters")
    if ":" in parsed.netloc and parsed.port is None:
        raise ValueError("source.baseUrl must not contain an empty explicit port")
    hostname = parsed.hostname
    if not hostname or not re.fullmatch(
        r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*",
        hostname,
        re.ASCII,
    ):
        raise ValueError("source.baseUrl must have a valid hostname")
    try:
        parsed.port
    except ValueError as error:
        raise ValueError(f"source.baseUrl has an invalid port: {error}") from error

    fingerprint = source.get("gpgFingerprint", "")
    require_type(fingerprint, str, "source.gpgFingerprint")
    if not FINGERPRINT_RE.fullmatch(fingerprint):
        raise ValueError("source.gpgFingerprint must be a 40-character uppercase fingerprint")

    key_name = source.get("gpgKey", "")
    require_type(key_name, str, "source.gpgKey")
    key = (ROOT / key_name).resolve()
    if ROOT not in key.parents or not key.is_file():
        raise ValueError(f"missing GPG key inside repository: {key_name}")
    actual_fingerprint = key_fingerprint(key)
    if actual_fingerprint != fingerprint:
        raise ValueError(
            f"GPG key fingerprint mismatch: key={actual_fingerprint}, manifest={fingerprint}"
        )

    releases = data.get("releases")
    if not isinstance(releases, list) or not releases:
        raise ValueError("releases must be a non-empty list")
    seen: set[str] = set()
    for release in releases:
        require_type(release, dict, "release entry")
        version = release.get("version", "")
        require_type(version, str, "release.version")
        if not VERSION_RE.fullmatch(version):
            raise ValueError(f"invalid version: {version}")
        branch = ".".join(version.split(".")[:2])
        require_type(release.get("branch"), str, "release.branch")
        if release["branch"] != branch:
            raise ValueError(f"branch does not match version: {version}")
        require_type(release.get("sha256"), str, "release.sha256")
        if not SHA256_RE.fullmatch(release["sha256"]):
            raise ValueError(f"invalid sha256: {version}")
        require_type(release.get("supported"), bool, "release.supported")
        if version in seen:
            raise ValueError(f"duplicate version: {version}")
        seen.add(version)

    require_type(data.get("defaultBranch"), str, "defaultBranch")
    if data["defaultBranch"] not in {r["branch"] for r in supported(data)}:
        raise ValueError("defaultBranch must be a supported release branch")


def supported(data: dict) -> list[dict]:
    return [release for release in data["releases"] if release["supported"]]


def latest(data: dict) -> dict:
    return max(
        supported(data),
        key=lambda release: tuple(int(part) for part in release["version"].split(".")),
    )


def self_test() -> None:
    valid = json.loads(MANIFEST.read_text(encoding="utf-8"))
    validate(valid)

    bad_cases: list[dict] = [
        {**valid, "schemaVersion": True},
        {**valid, "source": {**valid["source"], "baseUrl": "http://example.test"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://:443/base"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://user@:443/base"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test/base?x=1"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test/base#frag"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test:99999/base"}},
        {**valid, "source": {**valid["source"], "baseUrl": " https://example.test/base"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test/base?#"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test/base?x=1"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test/base#frag"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test/base with space"}},
        {**valid, "source": {**valid["source"], "baseUrl": "https://example.test:/base"}},
        {**valid, "source": {**valid["source"], "gpgFingerprint": "0" * 40}},
        {**valid, "source": {**valid["source"], "gpgKey": "../etc/passwd"}},
        {**valid, "releases": [{**valid["releases"][0], "sha256": "0" * 63}]},
        {**valid, "releases": [{**valid["releases"][0], "supported": "false"}]},
    ]
    for bad in bad_cases:
        try:
            validate(bad)
        except ValueError:
            continue
        raise AssertionError(f"invalid manifest was accepted: {bad}")
    print("manifest self-test passed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "check",
            "self-test",
            "list-supported",
            "latest",
            "latest-version",
            "latest-sha256",
            "source-base-url",
            "source-gpg-key",
            "source-gpg-fingerprint",
        ],
    )
    args = parser.parse_args()
    data = load()

    if args.command == "check":
        print(f"valid manifest with {len(supported(data))} supported release(s)")
    elif args.command == "self-test":
        self_test()
    elif args.command == "list-supported":
        print(json.dumps(supported(data), indent=2))
    elif args.command == "latest":
        print(json.dumps(latest(data), indent=2))
    elif args.command == "latest-version":
        print(latest(data)["version"])
    elif args.command == "latest-sha256":
        print(latest(data)["sha256"])
    elif args.command == "source-base-url":
        print(data["source"]["baseUrl"].rstrip("/"))
    elif args.command == "source-gpg-key":
        print(data["source"]["gpgKey"])
    elif args.command == "source-gpg-fingerprint":
        print(data["source"]["gpgFingerprint"])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, json.JSONDecodeError) as error:
        print(f"manifest error: {error}", file=sys.stderr)
        raise SystemExit(1)
