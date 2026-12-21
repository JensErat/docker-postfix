#!/usr/bin/env python3
"""Derive the publishing matrix from versions/postfix.json for both flavors.

The matrix is computed at workflow run time so a manifest change expands the
publish job set without editing the workflow. Tag names themselves always come
from scripts/tags.py; this helper only decides which combinations to build,
which target stage to use, and which entry owns the `latest` alias.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import manifest as manifest_module  # noqa: E402
import tags as tags_module  # noqa: E402
from flavor_targets import TARGETS  # noqa: E402


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def build_matrix(git_sha: str, repository: str) -> dict:
    data = manifest_module.load()
    releases = manifest_module.supported(data)
    if not releases:
        raise ValueError("manifest has no supported releases; refusing to publish")
    newest_version = manifest_module.latest(data)["version"]

    include = []
    for release in sorted(releases, key=lambda item: version_key(item["version"]), reverse=True):
        for flavor, target in TARGETS.items():
            entry = {
                "version": release["version"],
                "branch": release["branch"],
                "flavor": flavor,
                "target": target,
                "latest": flavor == "standard" and release["version"] == newest_version,
                "key": f"{flavor}-{release['version']}",
                "git_sha": git_sha,
                # The dev flavor is a separate product image, not another
                # release of the standard image.
                "repository": repository if flavor == "standard" else f"{repository}-dev",
            }
            # Fail early if tags.py rejects any combination we are about to build.
            tags_module.tags(
                entry["version"],
                entry["flavor"],
                entry["branch"],
                entry["git_sha"],
                entry["latest"],
            )
            include.append(entry)
    return {"include": include}


def self_test() -> None:
    expected_targets = {"standard": "runtime", "dev": "dev"}
    if TARGETS != expected_targets:
        raise ValueError(f"unexpected flavor targets: {TARGETS!r}")

    git_sha = "a" * 40
    base = "ghcr.io/jenserat/docker-postfix"
    matrix = build_matrix(git_sha, base)
    keys = [entry["key"] for entry in matrix["include"]]
    assert len(keys) == len(set(keys))
    assert len(keys) == 2 * len(manifest_module.supported(manifest_module.load()))
    # Derive the expected latest owner from the manifest: a new patch release
    # must not break the publishing self-test (or the workflow that runs it).
    newest = manifest_module.latest(manifest_module.load())["version"]
    owners = [entry["key"] for entry in matrix["include"] if entry["latest"]]
    assert owners == [f"standard-{newest}"], owners
    assert all(
        entry["flavor"] == "standard" and entry["version"] == newest
        for entry in matrix["include"] if entry["latest"]
    )
    for entry in matrix["include"]:
        assert entry["target"] == TARGETS[entry["flavor"]]
        assert entry["git_sha"] == git_sha
        expected_repository = base if entry["flavor"] == "standard" else f"{base}-dev"
        assert entry["repository"] == expected_repository, entry["repository"]
    print("publish-matrix self-test passed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--git-sha")
    parser.add_argument("--repository", default="ghcr.io/jenserat/docker-postfix")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    if args.git_sha is None:
        parser.error("--git-sha is required unless --self-test is used")

    matrix = build_matrix(args.git_sha, args.repository)
    print(json.dumps(matrix, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, json.JSONDecodeError) as error:
        print(f"publish-matrix error: {error}", file=sys.stderr)
        raise SystemExit(1)
