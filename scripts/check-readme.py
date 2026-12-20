#!/usr/bin/env python3
"""Verify that the README supported-release table matches the manifest."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = "README.md"
MANIFEST = "versions/postfix.json"
START = "<!-- supported-releases:start -->"
END = "<!-- supported-releases:end -->"
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", re.ASCII)


def read_text(root: Path, relative: str, problems: list[str]) -> str | None:
    try:
        return (root / relative).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        problems.append(f"{relative}: cannot read file ({error})")
        return None


def parse_table(text: str, problems: list[str]) -> list[tuple[str, str]]:
    if text.count(START) != 1 or text.count(END) != 1:
        problems.append(f"{README}: expected exactly one {START} / {END} table")
        return []
    start = text.index(START) + len(START)
    end = text.index(END)
    if end < start:
        problems.append(f"{README}: supported-release table markers are out of order")
        return []

    lines = [line.strip() for line in text[start:end].splitlines() if line.strip()]
    if len(lines) < 2:
        problems.append(f"{README}: supported-release table is empty or missing its header")
        return []

    def cells(line: str) -> list[str]:
        if not (line.startswith("|") and line.endswith("|")):
            return []
        return [cell.strip() for cell in line[1:-1].split("|")]

    if [cell.casefold() for cell in cells(lines[0])] != ["branch", "version"]:
        problems.append(f"{README}: supported-release table header must be '| Branch | Version |'")
        return []
    separator = cells(lines[1])
    if len(separator) != 2 or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator):
        problems.append(f"{README}: supported-release table is missing its Markdown separator")
        return []

    rows: list[tuple[str, str]] = []
    for line in lines[2:]:
        row = cells(line)
        if len(row) != 2:
            problems.append(f"{README}: malformed supported-release row: {line!r}")
            continue
        rows.append((row[0], row[1]))
    return rows


def verify(root: Path) -> list[str]:
    problems: list[str] = []
    readme = read_text(root, README, problems)
    manifest_text = read_text(root, MANIFEST, problems)
    if readme is None or manifest_text is None:
        return problems

    try:
        manifest = json.loads(manifest_text)
        releases = manifest["releases"]
        if not isinstance(releases, list):
            raise ValueError("releases must be a list")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        problems.append(f"{MANIFEST}: cannot read supported releases ({error})")
        return problems

    expected: dict[str, str] = {}
    for release in releases:
        if not isinstance(release, dict):
            problems.append(f"{MANIFEST}: release entry must be an object")
            continue
        if release.get("supported") is not True:
            continue
        branch = release.get("branch")
        version = release.get("version")
        if not isinstance(branch, str) or not isinstance(version, str):
            problems.append(f"{MANIFEST}: supported release needs string branch and version fields")
            continue
        if branch in expected:
            problems.append(f"{MANIFEST}: duplicate supported branch {branch!r}")
        expected[branch] = version

    actual: dict[str, str] = {}
    for branch, version in parse_table(readme, problems):
        if branch in actual:
            problems.append(f"{README}: duplicate supported-release row for branch {branch!r}")
        actual[branch] = version
        if not re.fullmatch(r"[0-9]+\.[0-9]+", branch, re.ASCII):
            problems.append(f"{README}: invalid branch {branch!r}")
        if not VERSION_RE.fullmatch(version):
            problems.append(f"{README}: invalid version {version!r} for branch {branch!r}")
        if branch != ".".join(version.split(".")[:2]):
            problems.append(f"{README}: branch {branch!r} does not match version {version!r}")

    for branch in sorted(expected.keys() - actual.keys()):
        problems.append(f"{README}: missing supported branch {branch} ({expected[branch]})")
    for branch in sorted(actual.keys() - expected.keys()):
        problems.append(f"{README}: stale supported branch {branch} ({actual[branch]})")
    for branch in sorted(expected.keys() & actual.keys()):
        if expected[branch] != actual[branch]:
            problems.append(
                f"{README}: branch {branch} has {actual[branch]}, manifest requires {expected[branch]}"
            )
    return list(dict.fromkeys(problems))


def self_test() -> None:
    import tempfile

    manifest = {
        "releases": [
            {"branch": "3.11", "version": "3.11.8", "supported": True},
            {"branch": "3.10", "version": "3.10.15", "supported": True},
            {"branch": "3.9", "version": "3.9.16", "supported": False},
        ]
    }
    valid_table = (
        f"{START}\n| Branch | Version |\n| --- | --- |\n"
        "| 3.11 | 3.11.8 |\n| 3.10 | 3.10.15 |\n"
        f"{END}\n"
    )

    with tempfile.TemporaryDirectory(prefix="check-readme-") as temporary:
        root = Path(temporary)
        (root / "versions").mkdir()
        (root / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")

        def check(readme: str) -> list[str]:
            (root / README).write_text(readme, encoding="utf-8")
            return verify(root)

        assert check(valid_table) == []
        assert any("manifest requires 3.11.8" in problem for problem in check(valid_table.replace("3.11.8", "3.11.9")))
        assert any("missing supported branch 3.10" in problem for problem in check(valid_table.replace("| 3.10 | 3.10.15 |\n", "")))
        assert any("stale supported branch 3.9" in problem for problem in check(valid_table.replace(END, f"| 3.9 | 3.9.16 |\n{END}")))
        assert any("duplicate supported-release row" in problem for problem in check(valid_table.replace(END, f"| 3.11 | 3.11.8 |\n{END}")))
        assert any("expected exactly one" in problem for problem in check(valid_table.replace(START, "")))
        assert any("malformed supported-release row" in problem for problem in check(valid_table.replace("| 3.10 | 3.10.15 |", "| 3.10 |")))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="exercise the check on temporary fixtures")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        print("README/manifest consistency self-test passed")
        return 0

    problems = verify(args.root)
    if problems:
        for problem in problems:
            print(f"README error: {problem}", file=sys.stderr)
        return 1
    print("README supported-release table matches versions/postfix.json")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        print(f"README error: {error}", file=sys.stderr)
        raise SystemExit(1)
