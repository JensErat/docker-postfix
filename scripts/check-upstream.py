#!/usr/bin/env python3
"""Audit the upstream Postfix source index against the local support manifest.

This is a read-only audit. It never edits versions/postfix.json, never adds or
removes a supported branch, and never creates, closes or labels a PR. Parser
drift fails the job; a support-policy change is reported as an alert for a
human to handle.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "versions" / "postfix.json"
FIXTURES = ROOT / "scripts" / "fixtures"

# Upstream calls the second section "Past stable releases (still supported)".
SECTIONS = ("stable", "past")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
TARBALL_RE = re.compile(r"(?:^|/)postfix-(\d+\.\d+\.\d+)\.tar\.gz$")


class AuditError(Exception):
    """Parser drift or unusable audit input; this must fail the job."""


class IndexParser(HTMLParser):
    """Collect release tarballs from the stable/still-supported <h2> sections."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_heading = False
        self.heading_parts: list[str] = []
        self.heading_anchor: str | None = None
        self.current_section: str | None = None
        self.headings: dict[str, str] = {}
        self.versions: dict[str, set[str]] = {name: set() for name in SECTIONS}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "h2":
            self.in_heading = True
            self.heading_parts = []
            self.heading_anchor = None
            return
        if tag == "a":
            anchor = attributes.get("name") or attributes.get("id")
            if anchor and self.in_heading and anchor in SECTIONS:
                if self.heading_anchor is not None and self.heading_anchor != anchor:
                    raise AuditError(
                        f"ambiguous upstream heading anchors: {self.heading_anchor}, {anchor}"
                    )
                self.heading_anchor = anchor
            href = attributes.get("href") or ""
            match = TARBALL_RE.search(href)
            if match and self.current_section in SECTIONS:
                self.versions[self.current_section].add(match.group(1))

    def handle_data(self, data: str) -> None:
        if self.in_heading:
            self.heading_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "h2" or not self.in_heading:
            return
        self.in_heading = False
        title = " ".join(" ".join(self.heading_parts).split())
        if self.heading_anchor is not None:
            if self.heading_anchor in self.headings:
                raise AuditError(f"duplicate upstream section: {self.heading_anchor}")
            self.headings[self.heading_anchor] = title
        # Every <h2> starts a new section. An untracked heading ends the previous one.
        self.current_section = self.heading_anchor


def parse_index(html: str) -> dict[str, set[str]]:
    parser = IndexParser()
    parser.feed(html)
    parser.close()

    for section in SECTIONS:
        if section not in parser.headings:
            raise AuditError(
                f"parser drift: upstream index has no <h2> section with anchor '{section}'"
            )
        if not parser.versions[section]:
            raise AuditError(
                f"parser drift: no postfix-*.tar.gz links in upstream '{section}' section"
            )

    stable_title = " ".join(parser.headings["stable"].lower().split())
    if not re.fullmatch(r"postfix \d+\.\d+ stable release", stable_title, re.ASCII):
        raise AuditError(
            f"support-semantic drift: unexpected '{SECTIONS[0]}' heading: {parser.headings['stable']!r}"
        )
    past_title = parser.headings["past"].lower()
    normalized = " ".join(past_title.split())
    # Fail closed: only the known positive upstream wording is accepted. Any
    # negation or rewording must be reviewed before we treat the section as
    # still supported.
    if normalized != "past stable releases (still supported)":
        raise AuditError(
            f"support-semantic drift: unexpected '{SECTIONS[1]}' heading: {parser.headings['past']!r}"
        )

    for section, versions in parser.versions.items():
        for version in versions:
            if not VERSION_RE.fullmatch(version):
                raise AuditError(f"parser drift: invalid release version {version!r}")
    return parser.versions


def load_manifest(path: Path) -> set[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    supported = [release for release in data.get("releases", []) if release.get("supported")]
    if not supported:
        raise AuditError(f"no supported releases in {path}")
    branches = {release["branch"] for release in supported}
    for branch in branches:
        if not re.fullmatch(r"\d+\.\d+", branch):
            raise AuditError(f"invalid supported branch in {path}: {branch!r}")
    return branches


def fetch_index(base_url: str, timeout: float) -> str:
    if not base_url.startswith("https://"):
        raise AuditError("source.baseUrl must use HTTPS")
    url = base_url.rstrip("/") + "/"
    request = urllib.request.Request(
        url, headers={"User-Agent": "docker-postfix-upstream-audit/1.0"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return response.read().decode("utf-8", errors="replace")


def announce(level: str, message: str) -> None:
    # GitHub Actions parses these annotations from stdout.
    print(f"::{level}::{message}")


def audit(
    html: str,
    manifest_path: Path,
    fail_on_support_change: bool,
) -> int:
    versions = parse_index(html)
    local_branches = load_manifest(manifest_path)
    upstream_branches = {
        version.rsplit(".", 1)[0] for section in SECTIONS for version in versions[section]
    }

    removed = sorted(local_branches - upstream_branches)
    added = sorted(upstream_branches - local_branches)
    stable = sorted(versions["stable"])
    still_supported = sorted(versions["past"])

    print(f"upstream stable: {', '.join(stable)}")
    print(f"upstream still supported: {', '.join(still_supported)}")
    print(f"locally supported branches: {', '.join(sorted(local_branches))}")

    summary = [
        "# Upstream Postfix support audit",
        "",
        f"- Stable release(s): {', '.join(stable)}",
        f"- Still-supported release(s): {', '.join(still_supported)}",
        f"- Local supported branches: {', '.join(sorted(local_branches))}",
    ]

    if removed:
        message = (
            "locally supported branch(es) "
            + ", ".join(removed)
            + " are no longer listed as stable/still supported upstream; "
            "review the support policy manually (this audit never edits versions/postfix.json)"
        )
        announce("warning", message)
        summary.append(f"- ⚠️ {message}")
    if added:
        message = (
            "upstream supports branch(es) "
            + ", ".join(added)
            + " that are not in the local manifest; add them only through an explicit decision"
        )
        announce("notice", message)
        summary.append(f"- ℹ️ {message}")
    if not removed and not added:
        summary.append("- ✅ supported branches match upstream")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with Path(step_summary).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(summary) + "\n")

    if removed and fail_on_support_change:
        announce("error", "support change detected and --fail-on-support-change was set")
        return 1
    return 0


def self_test() -> int:
    good = (FIXTURES / "upstream-index.html").read_text(encoding="utf-8")
    parsed = parse_index(good)
    if parsed["stable"] != {"3.11.8"}:
        raise AssertionError(f"unexpected stable versions: {parsed['stable']}")
    if parsed["past"] != {"3.8.22", "3.9.16", "3.10.15"}:
        raise AssertionError(f"unexpected still-supported versions: {parsed['past']}")

    drift = (FIXTURES / "upstream-index-drift.html").read_text(encoding="utf-8")
    try:
        parse_index(drift)
    except AuditError:
        pass
    else:
        raise AssertionError("renamed section anchors were accepted (drift not detected)")

    unsupported = (FIXTURES / "upstream-index-unsupported.html").read_text(encoding="utf-8")
    try:
        parse_index(unsupported)
    except AuditError:
        pass
    else:
        raise AssertionError("a 'no longer supported' past section was accepted as supported")

    positive_heading = "Past stable releases (still supported)"
    for variant in (
        "Past stable releases (no longer actively supported)",
        "Past stable releases (not currently supported)",
        "Past stable releases (formerly supported)",
        "Past releases with support",
    ):
        drifted = good.replace(positive_heading, variant)
        try:
            parse_index(drifted)
        except AuditError:
            pass
        else:
            raise AssertionError(f"rewritten support heading was accepted: {variant!r}")

    stable_heading = "Postfix 3.11 stable release"
    for variant in (
        "No longer supported stable releases",
        "Unstable releases",
        "Postfix 3.11 not stable",
    ):
        drifted = good.replace(stable_heading, variant)
        try:
            parse_index(drifted)
        except AuditError:
            pass
        else:
            raise AssertionError(f"invalid stable heading was accepted: {variant!r}")

    empty = '<h2><a name="stable">Stable</a></h2><h2><a name="past">Supported</a></h2>'
    try:
        parse_index(empty)
    except AuditError:
        pass
    else:
        raise AssertionError("sections without tarball links were accepted")

    print("check-upstream self-test passed")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--index", type=Path, help="local copy of the upstream source index")
    source.add_argument(
        "--fetch", action="store_true", help="fetch the index from source.baseUrl in the manifest"
    )
    source.add_argument("--self-test", action="store_true", help="test the parser with fixtures")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--fail-on-support-change", action="store_true")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    if args.self_test:
        return self_test()
    html = (
        fetch_index(load_base_url(args.manifest), args.timeout)
        if args.fetch
        else args.index.read_text(encoding="utf-8")
    )
    return audit(html, args.manifest, args.fail_on_support_change)


def load_base_url(manifest_path: Path) -> str:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return data["source"]["baseUrl"]


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AuditError, AssertionError, OSError, json.JSONDecodeError, KeyError) as error:
        announce("error", str(error))
        raise SystemExit(1)
