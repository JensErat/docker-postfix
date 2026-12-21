#!/usr/bin/env python3
"""Build composite image tags and mutable aliases.

The canonical version string is
``<postfix>_<image-compatibility>_<debian-point-release>_<git-short-sha>``,
for example ``3.11.8_1_13.8_aabbccdd``. It is used verbatim as the immutable
Docker tag and as the image version metadata. The Postfix component is the
semver core; the remaining components describe the image build.

By default only the immutable build tag is emitted. Publishing aliases are
available through ``--mode all`` and are consumed by the promoter after the
full matrix succeeds.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE_MANIFEST = ROOT / "versions/image.json"
DOCKERFILE = ROOT / "Dockerfile"

VERSION_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", re.ASCII
)
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.ASCII)
BASE_IMAGE_RE = re.compile(
    r"(?m)^ARG BASE_IMAGE=debian:(?P<debian>[0-9]+\.[0-9]+)-slim@sha256:[0-9a-f]{64}$"
)


def compatibility() -> int:
    """Human-owned image compatibility version (bumped only for incompatible changes)."""
    data = json.loads(IMAGE_MANIFEST.read_text(encoding="utf-8"))
    value = data.get("compatibility")
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"versions/image.json compatibility must be a positive integer: {value!r}")
    return value


def debian_version() -> str:
    """Debian point release embedded in the pinned base image tag."""
    match = BASE_IMAGE_RE.search(DOCKERFILE.read_text(encoding="utf-8"))
    if match is None:
        raise ValueError("Dockerfile BASE_IMAGE must pin debian:<major>.<minor>-slim@sha256:<digest>")
    return match.group("debian")


def short_sha(git_sha: str) -> str:
    if not GIT_SHA_RE.fullmatch(git_sha):
        raise ValueError(f"git sha must be 40 lowercase hexadecimal characters: {git_sha!r}")
    return git_sha[:8]


def validate_inputs(version: str, flavor: str, branch: str, git_sha: str) -> tuple[str, str]:
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"invalid version: {version}")
    expected_branch = ".".join(version.split(".")[:2])
    if branch != expected_branch:
        raise ValueError(f"branch {branch!r} does not match version {version!r}")
    if flavor not in {"standard", "dev"}:
        raise ValueError(f"unknown flavor: {flavor}")
    short_sha(git_sha)
    return expected_branch, flavor


def version_string(version: str, git_sha: str) -> str:
    return f"{version}_{compatibility()}_{debian_version()}_{short_sha(git_sha)}"


def build_tag(version: str, flavor: str, branch: str, git_sha: str) -> str:
    validate_inputs(version, flavor, branch, git_sha)
    return version_string(version, git_sha)


def tags(version: str, flavor: str, branch: str, git_sha: str, latest: bool) -> list[str]:
    """Return the immutable composite tag followed by publish-owned aliases.

    This function is the promotion contract; build jobs must use ``build_tag``
    or ``--mode build`` so they cannot move mutable aliases.
    """
    branch, flavor = validate_inputs(version, flavor, branch, git_sha)
    if flavor == "dev":
        result = [version_string(version, git_sha), f"{version}-dev"]
    else:
        result = [version_string(version, git_sha), version, branch, branch.split(".")[0]]
        if latest:
            result.append("latest")

    seen: set[str] = set()
    return [tag for tag in result if not (tag in seen or seen.add(tag))]


def self_test() -> None:
    sha = "aabbccdd" + "0" * 32
    other = "11223344" + "0" * 32
    assert short_sha(sha) == "aabbccdd"
    assert short_sha(other) == "11223344"
    assert build_tag("3.11.8", "standard", "3.11", sha) == build_tag(
        "3.11.8", "dev", "3.11", sha
    )
    assert build_tag("3.11.8", "standard", "3.11", sha).startswith("3.11.8_")
    assert build_tag("3.11.8", "standard", "3.11", sha).endswith("_aabbccdd")
    assert tags("3.11.8", "dev", "3.11", sha, False) == [
        build_tag("3.11.8", "dev", "3.11", sha),
        "3.11.8-dev",
    ]
    assert tags("3.11.8", "standard", "3.11", sha, True) == [
        build_tag("3.11.8", "standard", "3.11", sha),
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
            build_tag(version, flavor, branch, sha)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected invalid input to be rejected: {version!r}/{branch!r}")
    for bad_sha in ("", "aabbccd", "AABBCCDD" + "0" * 32, "z" * 40):
        try:
            build_tag("3.11.8", "standard", "3.11", bad_sha)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected invalid git sha to be rejected: {bad_sha!r}")
    assert tags("3.11.8", "standard", "3.11", sha, True)[-1] == "latest"
    assert "latest" not in tags("3.11.8", "dev", "3.11", sha, True)
    print("tag self-test passed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=False)
    parser.add_argument("--flavor", choices=["standard", "dev"], required=False)
    parser.add_argument("--branch", required=False)
    parser.add_argument("--git-sha", required=False)
    parser.add_argument("--latest", action="store_true")
    parser.add_argument("--mode", choices=["build", "all"], default="build")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    missing = [
        name
        for name, value in (
            ("version", args.version),
            ("flavor", args.flavor),
            ("branch", args.branch),
            ("git-sha", args.git_sha),
        )
        if value is None
    ]
    if missing:
        parser.error("missing required arguments: " + ", ".join(missing))

    if args.mode == "build":
        result = [build_tag(args.version, args.flavor, args.branch, args.git_sha)]
    else:
        result = tags(args.version, args.flavor, args.branch, args.git_sha, args.latest)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(f"tag error: {error}")
        raise SystemExit(1)
