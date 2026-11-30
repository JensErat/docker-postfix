#!/usr/bin/env python3
"""Validate changelog coverage and metadata for Postfix manifest changes.

The current manifest must have a structured Postfix update for every supported
release. When a branch version changes relative to the base manifest, the
matching update must also record the exact old and new versions. In GitHub PR
CI the base manifest comes from the pull-request base commit; a raw GitHub
fallback supports the default shallow checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = "CHANGELOG.md"
MANIFEST = "versions/postfix.json"
START = "<!-- postfix-update:start -->"
END = "<!-- postfix-update:end -->"
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", re.ASCII)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_FIELDS = {
    "Branch",
    "Change",
    "Old version",
    "New version",
    "Upstream source",
    "SHA-256",
    "Upstream announcement",
    "Security-relevant",
    "Security summary",
}


@dataclass(frozen=True)
class PostfixUpdate:
    branch: str
    change: str
    old_version: str
    new_version: str
    source_url: str
    sha256: str
    announcement_url: str
    security_relevant: str
    security_summary: str


def read_text(root: Path, relative: str, problems: list[str]) -> str | None:
    try:
        return (root / relative).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        problems.append(f"{relative}: cannot read file ({error})")
        return None


def unformat(value: str) -> str:
    value = value.strip()
    if value.startswith("<") and value.endswith(">") and len(value) > 2:
        return value[1:-1]
    if value.startswith("`") and value.endswith("`") and len(value) > 2:
        return value[1:-1]
    return value


def parse_updates(text: str, problems: list[str]) -> list[PostfixUpdate]:
    if text.count(START) != text.count(END) or text.count(START) == 0:
        problems.append(
            f"{CHANGELOG}: expected matching, non-empty {START} / {END} blocks"
        )
        return []

    updates: list[PostfixUpdate] = []
    blocks = re.findall(r"<!-- postfix-update:start -->(.*?)<!-- postfix-update:end -->", text, re.DOTALL)
    for number, block in enumerate(blocks, start=1):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 3:
            problems.append(f"{CHANGELOG}: Postfix update {number} is missing its table")
            continue
        if [unformat(cell).casefold() for cell in lines[0].strip("|").split("|")] != ["field", "value"]:
            problems.append(f"{CHANGELOG}: Postfix update {number} must start with '| Field | Value |'")
            continue
        separator = [cell.strip() for cell in lines[1].strip("|").split("|")]
        if len(separator) != 2 or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator):
            problems.append(f"{CHANGELOG}: Postfix update {number} is missing its table separator")
            continue

        fields: dict[str, str] = {}
        malformed = False
        for line in lines[2:]:
            if not (line.startswith("|") and line.endswith("|")):
                problems.append(f"{CHANGELOG}: malformed row in Postfix update {number}: {line!r}")
                malformed = True
                continue
            cells = [cell.strip() for cell in line[1:-1].split("|")]
            if len(cells) != 2:
                problems.append(f"{CHANGELOG}: malformed row in Postfix update {number}: {line!r}")
                malformed = True
                continue
            key, value = cells
            if key in fields:
                problems.append(f"{CHANGELOG}: duplicate field {key!r} in Postfix update {number}")
                malformed = True
            fields[key] = unformat(value)
        if malformed:
            continue

        missing = sorted(REQUIRED_FIELDS - fields.keys())
        extra = sorted(fields.keys() - REQUIRED_FIELDS)
        if missing:
            problems.append(f"{CHANGELOG}: Postfix update {number} is missing fields: {', '.join(missing)}")
        if extra:
            problems.append(f"{CHANGELOG}: Postfix update {number} has unknown fields: {', '.join(extra)}")
        if missing or extra:
            continue

        update = PostfixUpdate(
            branch=fields["Branch"],
            change=fields["Change"],
            old_version=fields["Old version"],
            new_version=fields["New version"],
            source_url=fields["Upstream source"],
            sha256=fields["SHA-256"],
            announcement_url=fields["Upstream announcement"],
            security_relevant=fields["Security-relevant"],
            security_summary=fields["Security summary"],
        )
        updates.append(update)
        label = f"{CHANGELOG}: Postfix {update.branch} -> {update.new_version}"

        if update.change not in {"initial-support", "version-bump"}:
            problems.append(f"{label}: unsupported change {update.change!r}")
        expected_branch = ".".join(update.new_version.split(".")[:2])
        if not VERSION_RE.fullmatch(update.new_version) or update.branch != expected_branch:
            problems.append(f"{label}: new version/branch pair is invalid")
        if update.change == "initial-support":
            if update.old_version != "none":
                problems.append(f"{label}: initial support must use old version 'none'")
        else:
            if not VERSION_RE.fullmatch(update.old_version):
                problems.append(f"{label}: version bump requires a valid old version")
            elif ".".join(update.old_version.split(".")[:2]) != update.branch:
                problems.append(f"{label}: old version {update.old_version} is from another branch")
            elif update.old_version == update.new_version:
                problems.append(f"{label}: old and new versions must differ")

        source = urllib.parse.urlparse(update.source_url)
        if source.scheme != "https" or not source.netloc or source.query or source.fragment:
            problems.append(f"{label}: upstream source must be a direct HTTPS URL without query or fragment")
        elif not source.path.endswith(f"/postfix-{update.new_version}.tar.gz"):
            problems.append(f"{label}: upstream source filename does not match new version {update.new_version}")
        if not SHA256_RE.fullmatch(update.sha256):
            problems.append(f"{label}: invalid SHA-256 {update.sha256!r}")

        announcement = urllib.parse.urlparse(update.announcement_url)
        if (
            announcement.scheme != "https"
            or announcement.hostname not in {"postfix.org", "www.postfix.org"}
            or not announcement.path.startswith("/announcements/")
            or not announcement.path.endswith(".html")
            or announcement.path == "/announcements/announcements.html"
        ):
            problems.append(f"{label}: upstream announcement must link to an official postfix.org announcement")
        if update.security_relevant not in {"yes", "no"}:
            problems.append(f"{label}: security-relevant must be 'yes' or 'no'")
        if not update.security_summary:
            problems.append(f"{label}: security summary must not be empty")

    seen: set[tuple[str, str]] = set()
    for update in updates:
        key = (update.branch, update.new_version)
        if key in seen:
            problems.append(f"{CHANGELOG}: duplicate Postfix update for {update.branch} {update.new_version}")
        seen.add(key)
    return updates


def release_map(manifest: dict, supported_only: bool) -> dict[str, dict]:
    releases = manifest.get("releases")
    if not isinstance(releases, list):
        raise ValueError("manifest releases must be a list")
    result: dict[str, dict] = {}
    for release in releases:
        if not isinstance(release, dict):
            raise ValueError("manifest release entries must be objects")
        if supported_only and release.get("supported") is not True:
            continue
        branch = release.get("branch")
        version = release.get("version")
        if not isinstance(branch, str) or not isinstance(version, str):
            raise ValueError("manifest release entries need string branch and version fields")
        if branch in result:
            raise ValueError(f"duplicate manifest branch {branch!r}")
        result[branch] = release
    return result


def verify(
    root: Path,
    current_manifest: dict,
    base_manifest: dict,
    changelog_text: str,
) -> list[str]:
    problems: list[str] = []
    if not isinstance(current_manifest, dict) or not isinstance(base_manifest, dict):
        problems.append("current and base manifests must be JSON objects")
        return problems
    updates = parse_updates(changelog_text, problems)
    by_version = {(update.branch, update.new_version): update for update in updates}
    current = release_map(current_manifest, supported_only=True)
    base = release_map(base_manifest, supported_only=False)
    source = current_manifest.get("source") if isinstance(current_manifest, dict) else None
    source_base = source.get("baseUrl") if isinstance(source, dict) else None
    if not isinstance(source_base, str) or not source_base.startswith("https://"):
        problems.append(f"{MANIFEST}: source.baseUrl must be an HTTPS URL")
        source_base = ""

    for branch, release in current.items():
        version = release["version"]
        update = by_version.get((branch, version))
        if update is None:
            problems.append(f"{CHANGELOG}: missing Postfix update for supported {branch} {version}")
            continue
        expected_source = f"{source_base.rstrip('/')}/official/postfix-{version}.tar.gz"
        if update.source_url != expected_source:
            problems.append(
                f"{CHANGELOG}: {branch} {version} source URL is {update.source_url!r}, "
                f"manifest requires {expected_source!r}"
            )
        if update.sha256 != release.get("sha256"):
            problems.append(f"{CHANGELOG}: {branch} {version} SHA-256 does not match the manifest")

    for branch in sorted(current.keys() & base.keys()):
        old_version = base[branch]["version"]
        new_version = current[branch]["version"]
        if old_version == new_version:
            continue
        update = by_version.get((branch, new_version))
        if update is None:
            problems.append(
                f"{CHANGELOG}: manifest changed {branch} {old_version} -> {new_version} "
                "without a corresponding version-bump entry"
            )
        elif update.change != "version-bump" or update.old_version != old_version:
            problems.append(
                f"{CHANGELOG}: {branch} {new_version} must record version-bump "
                f"from {old_version} (found {update.change!r} from {update.old_version!r})"
            )

    for branch in sorted(current.keys() - base.keys()):
        version = current[branch]["version"]
        update = by_version.get((branch, version))
        if update is None or update.change != "initial-support":
            problems.append(f"{CHANGELOG}: new supported branch {branch} {version} needs an initial-support entry")

    return list(dict.fromkeys(problems))


def git_manifest(root: Path, ref: str) -> tuple[dict, str]:
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{MANIFEST}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"cannot read {MANIFEST} from git ref {ref!r}: {result.stderr.strip()}")
    return json.loads(result.stdout), ref


def github_pr_base_manifest(root: Path) -> tuple[dict, str]:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_name != "pull_request" or not event_path:
        raise ValueError("GitHub PR base detection requires GITHUB_EVENT_NAME and GITHUB_EVENT_PATH")
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    base_sha = event["pull_request"]["base"]["sha"]
    repository = event["repository"]["full_name"]
    if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise ValueError("pull-request event has an invalid base SHA")
    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("pull-request event has an invalid repository name")

    try:
        return git_manifest(root, base_sha)
    except ValueError:
        # actions/checkout defaults to fetch-depth: 1 for pull requests, so the
        # base commit object is normally absent. Fetch the same public file from
        # the base repository instead of silently weakening the bump check.
        url = (
            f"https://raw.githubusercontent.com/{repository}/{base_sha}/{MANIFEST}"
        )
        request = urllib.request.Request(url, headers={"User-Agent": "docker-postfix-changelog-check"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                text = response.read().decode("utf-8")
        except (OSError, UnicodeError) as error:
            raise ValueError(f"cannot fetch base manifest {url}: {error}") from error
        return json.loads(text), f"{repository}@{base_sha}"


def local_base_manifest(root: Path) -> tuple[dict, str]:
    parent = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "HEAD^"],
        capture_output=True,
        text=True,
        check=False,
    )
    return git_manifest(root, "HEAD^" if parent.returncode == 0 else "HEAD")


def load_current(root: Path) -> dict:
    return json.loads((root / MANIFEST).read_text(encoding="utf-8"))


def self_test() -> None:
    import tempfile

    source = "https://postfix.mirrors.ovh.net/postfix-release"
    announcement = "https://www.postfix.org/announcements/postfix-3.11.8.html"
    current = {
        "source": {"baseUrl": source},
        "releases": [{"branch": "3.11", "version": "3.11.9", "supported": True, "sha256": "b" * 64}],
    }
    base = {
        "source": {"baseUrl": source},
        "releases": [{"branch": "3.11", "version": "3.11.8", "supported": True, "sha256": "a" * 64}],
    }

    def entry(*, old: str = "3.11.8", new: str = "3.11.9", source_url: str | None = None,
              security: str = "yes", summary: str = "Security fix", change: str = "version-bump") -> str:
        return (
            f"{START}\n| Field | Value |\n| --- | --- |\n"
            "| Branch | `3.11` |\n"
            f"| Change | `{change}` |\n"
            f"| Old version | `{old}` |\n"
            f"| New version | `{new}` |\n"
            f"| Upstream source | <{source_url or f'{source}/official/postfix-{new}.tar.gz'}> |\n"
            f"| SHA-256 | `{'b' * 64}` |\n"
            f"| Upstream announcement | <{announcement}> |\n"
            f"| Security-relevant | `{security}` |\n"
            f"| Security summary | {summary} |\n"
            f"{END}\n"
        )

    with tempfile.TemporaryDirectory(prefix="check-changelog-") as temporary:
        root = Path(temporary)
        assert verify(root, current, base, entry()) == []
        assert any("without a corresponding version-bump entry" in problem for problem in verify(root, current, base, ""))
        assert any("must record version-bump from 3.11.8" in problem for problem in verify(root, current, base, entry(old="3.11.7")))
        assert any("source URL" in problem for problem in verify(root, current, base, entry(source_url="https://example.test/postfix.tar.gz")))
        assert any("security-relevant must be" in problem for problem in verify(root, current, base, entry(security="maybe")))
        assert any("security summary must not be empty" in problem for problem in verify(root, current, base, entry(summary="")))
        assert any("missing fields" in problem for problem in verify(root, current, base, entry().replace("| Old version | `3.11.8` |\n", "")))
        assert any("duplicate Postfix update" in problem for problem in verify(root, current, base, entry() + entry()))

        initial_current = {
            **current,
            "releases": [{"branch": "3.11", "version": "3.11.8", "supported": True, "sha256": "a" * 64}],
        }
        initial = entry(old="none", new="3.11.8", change="initial-support").replace("b" * 64, "a" * 64)
        assert verify(root, initial_current, {"releases": []}, initial) == []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="exercise the checks on temporary fixtures")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    parser.add_argument("--base-ref", help="git ref containing the previous manifest (default: PR base or HEAD^)")
    parser.add_argument("--base-manifest", type=Path, help="read the previous manifest from a JSON file")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        print("changelog self-test passed")
        return 0

    changelog = (args.root / CHANGELOG).read_text(encoding="utf-8")
    current = load_current(args.root)
    if args.base_manifest is not None:
        base = json.loads(args.base_manifest.read_text(encoding="utf-8"))
        base_description = str(args.base_manifest)
    elif args.base_ref is not None:
        base, base_description = git_manifest(args.root, args.base_ref)
    elif os.environ.get("GITHUB_EVENT_NAME") == "pull_request":
        base, base_description = github_pr_base_manifest(args.root)
    else:
        base, base_description = local_base_manifest(args.root)

    problems = verify(args.root, current, base, changelog)
    if problems:
        for problem in problems:
            print(f"changelog error: {problem}", file=sys.stderr)
        return 1
    print(f"changelog checks passed: supported releases match the manifest; changes checked against {base_description}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        print(f"changelog error: {error}", file=sys.stderr)
        raise SystemExit(1)
