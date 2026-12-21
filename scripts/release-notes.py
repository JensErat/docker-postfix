#!/usr/bin/env python3
"""Generate GitHub Release notes for a published image digest.

The full ``CHANGELOG.md`` is included in the notes and attached separately by
the workflow. This script adds immutable image metadata and provenance links.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def generate_notes(
    *,
    changelog: str,
    digest_json: dict[str, Any],
    repository: str,
    run_id: str,
    run_attempt: str,
    commit: str,
    provenance_url: str,
    scan_url: str,
) -> str:
    version = str(digest_json["version"])
    flavor = str(digest_json["flavor"])
    branch = str(digest_json.get("branch", ""))
    unique = str(digest_json["unique"])
    digest = str(digest_json["digest"])
    key = str(digest_json.get("key", f"{flavor}-{version}"))
    image_ref = f"{repository}@{digest}"
    tagged_ref = f"{repository}:{unique}"

    if not isinstance(digest_json["version"], str) or not version:
        raise ValueError("invalid image version")
    if flavor not in {"standard", "dev"}:
        raise ValueError(f"invalid image flavor: {flavor}")
    if key != f"{flavor}-{version}":
        raise ValueError(f"matrix key/version/flavor mismatch: {key} vs {flavor}-{version}")
    if not isinstance(digest_json["digest"], str) or DIGEST_RE.fullmatch(digest) is None:
        raise ValueError(f"invalid image digest: {digest}")

    lines = [
        f"# {unique}",
        "",
        f"Published `{flavor}` image for Postfix `{version}` on branch `{branch}`.",
        "",
        "## Image",
        "",
        f"- Matrix key: `{key}`",
        f"- Flavor: `{flavor}`",
        f"- Postfix version: `{version}`",
        f"- Immutable tag: `{tagged_ref}`",
        f"- Digest reference: `{image_ref}`",
        f"- Digest: `{digest}`",
        f"- Run: `{run_id}` attempt `{run_attempt}`",
        f"- Commit: `{commit}`",
        "",
        "## Provenance, SBOM, and scan evidence",
        "",
        "- Buildx publishes `provenance: mode=max` and `sbom: true`.",
        f"- GitHub attestation is bound to `{image_ref}`.",
        f"- Workflow run (temporary evidence): {provenance_url}",
        f"- Scan evidence: {scan_url}; `result.txt`, `sbom.json`, `vuln.json`, and `scan-metadata.json` are attached to this release.",
        "- `LICENSE` and `NOTICE` are included in the image; license is `EPL-2.0 OR IPL-1.0`.",
        "",
        "## Changelog",
        "",
        changelog.strip(),
        "",
    ]
    return "\n".join(lines)


def self_test() -> None:
    changelog = "# Changelog\n\n## [Unreleased]\n\n- test\n"
    digest_json = {
        "key": "standard-3.11.8",
        "version": "3.11.8",
        "flavor": "standard",
        "branch": "3.11",
        "unique": "3.11.8_1_13.8_aabbccdd",
        "digest": "sha256:" + "a" * 64,
    }
    notes = generate_notes(
        changelog=changelog,
        digest_json=digest_json,
        repository="ghcr.io/example/docker-postfix",
        run_id="42",
        run_attempt="1",
        commit="b" * 40,
        provenance_url="https://github.com/example/docker-postfix/actions/runs/42",
        scan_url="https://github.com/example/docker-postfix/actions/runs/42/artifacts",
    )
    assert "# 3.11.8_1_13.8_aabbccdd" in notes
    assert "ghcr.io/example/docker-postfix@sha256:" + "a" * 64 in notes
    assert "## Changelog" in notes
    assert changelog.strip() in notes
    assert "EPL-2.0 OR IPL-1.0" in notes

    for malformed_digest in ("not-a-digest", "sha256:nope", "sha256:" + "a" * 63, "sha256:" + "g" * 64, "SHA256:" + "a" * 64):
        try:
            generate_notes(
                changelog=changelog,
                digest_json={**digest_json, "digest": malformed_digest},
                repository="ghcr.io/example/docker-postfix",
                run_id="42",
                run_attempt="1",
                commit="b" * 40,
                provenance_url="https://example.test",
                scan_url="https://example.test",
            )
        except ValueError as error:
            assert "invalid image digest" in str(error)
        else:
            raise AssertionError(f"invalid digest did not fail: {malformed_digest}")

    try:
        generate_notes(
            changelog=changelog,
            digest_json={**digest_json, "key": "dev-3.11.8"},
            repository="ghcr.io/example/docker-postfix",
            run_id="42",
            run_attempt="1",
            commit="b" * 40,
            provenance_url="https://example.test",
            scan_url="https://example.test",
        )
    except ValueError as error:
        assert "matrix key/version/flavor mismatch" in str(error)
    else:
        raise AssertionError("matrix key/version/flavor mismatch did not fail")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--changelog", type=Path, default=Path("CHANGELOG.md"))
    parser.add_argument("--digest-json", type=Path, required=False)
    parser.add_argument("--repository", default="ghcr.io/jenserat/docker-postfix")
    parser.add_argument("--run-id", default="unknown")
    parser.add_argument("--run-attempt", default="unknown")
    parser.add_argument("--commit", default="unknown")
    parser.add_argument("--provenance-url", default="https://github.com/JensErat/docker-postfix/actions")
    parser.add_argument("--scan-url", default="scan evidence attached to this release")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    if args.self_test:
        self_test()
        print("release notes self-test passed")
        return 0

    if args.digest_json is None or args.output is None:
        parser.error("--digest-json and --output are required unless --self-test is used")

    digest_json = json.loads(args.digest_json.read_text(encoding="utf-8"))
    notes = generate_notes(
        changelog=args.changelog.read_text(encoding="utf-8"),
        digest_json=digest_json,
        repository=args.repository,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
        commit=args.commit,
        provenance_url=args.provenance_url,
        scan_url=args.scan_url,
    )
    args.output.write_text(notes, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
