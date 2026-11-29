#!/usr/bin/env python3
"""Verify dual-license text, NOTICE source URL, and OCI license labels.

The checks are intentionally marker-based and fail closed: a missing or changed
marker, an unreadable file, or a bad manifest exits non-zero. This script does
not modify any file.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

LICENSE_FILE = "LICENSE"
NOTICE_FILE = "NOTICE"
DOCKERFILE = "Dockerfile"
MANIFEST = "versions/postfix.json"

OCI_LICENSE_KEY = "org.opencontainers.image.licenses"
EXPECTED_LABEL = "EPL-2.0 OR IPL-1.0"
OCI_STAGES = ("runtime", "dev")

SOURCE_URL = "https://postfix.mirrors.ovh.net/postfix-release/"
DOWNLOAD_URL = "https://www.postfix.org/download.html"

# Checked against whitespace-normalized, case-folded text so that upstream's
# line wrapping does not produce false negatives.
LICENSE_MARKERS = (
    ("dual-license statement", "this software is dual-licensed under both the eclipse public license version 2.0 and the ibm public license version 1.0"),
    ("recipient choice", "recipients can choose to take the software under the license of their choice"),
    ("EPL header", "eclipse public license - v 2.0"),
    ("EPL grant", "the accompanying program is provided under the terms of this eclipse public license"),
    ("EPL secondary-license notice", "exhibit a - form of secondary licenses notice"),
    ("IPL header", "ibm public license version 1.0 - secure mailer"),
    ("IPL grant", "the accompanying program is provided under the terms of this ibm public license"),
    ("IPL copyright notice", "copyright (c) 1997,1998,1999, international business machines corporation and others. all rights reserved."),
    ("IPL governing law", "this agreement is governed by the laws of the state of new york"),
)

NOTICE_MARKERS = (
    ("dual-license statement", "eclipse public license 2.0 or the ibm public license 1.0, at the recipient's choice"),
    ("download pointer", DOWNLOAD_URL),
    ("manifest pointer", "versions/postfix.json"),
    ("pinned key pointer", "keys/wietse.gpg"),
    ("repository URL", "https://github.com/JensErat/docker-postfix"),
)

FROM_RE = re.compile(r"^\s*FROM\s+\S+(?:\s+AS\s+(\S+))?\s*$", re.IGNORECASE)
HEREDOC_START_RE = re.compile(
    r"^\s*(?:RUN|COPY)\s+.*<<-?\s*([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
)


def flatten(text: str) -> str:
    return " ".join(text.split()).casefold()


def read_text(root: Path, relative: str, problems: list[str]) -> str | None:
    try:
        return (root / relative).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        problems.append(f"{relative}: cannot read file ({error})")
        return None


def manifest_source_url(root: Path, problems: list[str]) -> str | None:
    text = read_text(root, MANIFEST, problems)
    if text is None:
        return None
    try:
        data = json.loads(text)
        url = data["source"]["baseUrl"]
        if not isinstance(url, str) or not url.startswith("https://") or not url.strip("/"):
            raise ValueError("source.baseUrl must be a non-empty HTTPS URL")
        return url.rstrip("/")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        problems.append(f"{MANIFEST}: invalid source.baseUrl ({error})")
        return None


def logical_instructions(dockerfile: str) -> list[str]:
    """Join continued instructions, drop comments, and skip heredoc bodies."""
    instructions: list[str] = []
    parts: list[str] = []
    heredoc_end: str | None = None
    for raw in dockerfile.splitlines():
        line = raw.strip()
        if heredoc_end is not None:
            if line == heredoc_end:
                heredoc_end = None
            continue
        if not line or line.startswith("#"):
            continue
        heredoc = HEREDOC_START_RE.match(line)
        if heredoc:
            heredoc_end = heredoc.group(1)
            continue
        continued = line.endswith("\\")
        parts.append(line[:-1].strip() if continued else line)
        if not continued:
            instructions.append(" ".join(part for part in parts if part))
            parts = []
    if parts:
        instructions.append(" ".join(part for part in parts if part))
    return instructions


def label_pairs(instruction: str) -> list[tuple[str, str]]:
    """Tokenize LABEL key=value pairs, recognizing quoted values only."""
    rest = instruction[5:].strip()  # strip the leading LABEL keyword
    pairs: list[tuple[str, str]] = []
    index = 0
    while index < len(rest):
        while index < len(rest) and rest[index].isspace():
            index += 1
        if index >= len(rest):
            break
        key_start = index
        while index < len(rest) and rest[index] not in "= \t":
            index += 1
        key = rest[key_start:index]
        while index < len(rest) and rest[index].isspace():
            index += 1
        if index >= len(rest) or rest[index] != "=":
            break
        index += 1
        while index < len(rest) and rest[index].isspace():
            index += 1
        if index >= len(rest):
            break

        quote = rest[index] if rest[index] in "\"'" else None
        if quote:
            index += 1
            value_start = index
            while index < len(rest):
                if rest[index] == "\\" and index + 1 < len(rest):
                    index += 2
                    continue
                if rest[index] == quote:
                    break
                index += 1
            value = rest[value_start:index]
            if index < len(rest):
                index += 1
        else:
            value_start = index
            while index < len(rest) and not rest[index].isspace():
                index += 1
            value = rest[value_start:index]
        pairs.append((key, value.strip()))
    return pairs


def oci_license_values(dockerfile: str) -> dict[str, list[str]]:
    """Map Dockerfile stage names to real OCI license LABEL values."""
    stages: dict[str, list[str]] = {}
    current: str | None = None
    for instruction in logical_instructions(dockerfile):
        from_match = FROM_RE.match(instruction)
        if from_match:
            current = from_match.group(1) or "<unnamed>"
            stages.setdefault(current, [])
            continue
        if not re.match(r"^LABEL\s+", instruction, re.IGNORECASE):
            continue
        for key, value in label_pairs(instruction):
            if key.casefold() == OCI_LICENSE_KEY.casefold() and current is not None:
                stages[current].append(value)
    return stages


def verify(root: Path) -> list[str]:
    """Return every license-marker problem found under root."""
    problems: list[str] = []

    license_text = read_text(root, LICENSE_FILE, problems)
    if license_text is not None:
        license_flat = flatten(license_text)
        for name, marker in LICENSE_MARKERS:
            if marker not in license_flat:
                problems.append(f"{LICENSE_FILE}: missing {name} marker: {marker!r}")

    notice_text = read_text(root, NOTICE_FILE, problems)
    if notice_text is not None:
        notice_flat = flatten(notice_text)
        for name, marker in NOTICE_MARKERS:
            if flatten(marker) not in notice_flat:
                problems.append(f"{NOTICE_FILE}: missing {name} marker: {marker!r}")
        source_url = manifest_source_url(root, problems)
        if source_url is not None and source_url + "/" not in notice_text:
            problems.append(
                f"{NOTICE_FILE}: missing source URL from {MANIFEST}: {source_url}/"
            )

    dockerfile_text = read_text(root, DOCKERFILE, problems)
    if dockerfile_text is not None:
        stages = oci_license_values(dockerfile_text)
        for stage in OCI_STAGES:
            if not stages.get(stage):
                problems.append(f"{DOCKERFILE}: missing {OCI_LICENSE_KEY} in {stage} stage")
        for stage, values in stages.items():
            for value in values:
                if value != EXPECTED_LABEL:
                    problems.append(
                        f"{DOCKERFILE}: {stage} stage has {OCI_LICENSE_KEY}={value!r}, "
                        f"expected {EXPECTED_LABEL!r}"
                    )

    return list(dict.fromkeys(problems))


def self_test() -> None:
    license_text = "\n".join(marker for _, marker in LICENSE_MARKERS) + "\n"
    notice_text = "\n".join(
        [SOURCE_URL, DOWNLOAD_URL, "versions/postfix.json", "keys/wietse.gpg",
         "https://github.com/JensErat/docker-postfix", "Eclipse Public License 2.0 "
         "or the IBM Public License 1.0, at the recipient's choice."]
    ) + "\n"
    dockerfile_text = (
        "FROM debian:13-slim AS runtime\n"
        f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
        "FROM runtime AS dev\n"
        f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
    )
    manifest_text = json.dumps({"source": {"baseUrl": SOURCE_URL.rstrip("/")}}) + "\n"

    def fixtures(root: Path) -> None:
        (root / "versions").mkdir(exist_ok=True)
        (root / LICENSE_FILE).write_text(license_text, encoding="utf-8")
        (root / NOTICE_FILE).write_text(notice_text, encoding="utf-8")
        (root / DOCKERFILE).write_text(dockerfile_text, encoding="utf-8")
        (root / MANIFEST).write_text(manifest_text, encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="check-license-") as temporary:
        root = Path(temporary)
        fixtures(root)
        assert verify(root) == [], verify(root)

        fixtures(root)
        first_marker = LICENSE_MARKERS[0][1]
        (root / LICENSE_FILE).write_text(
            license_text.replace(first_marker, "", 1), encoding="utf-8"
        )
        assert any("LICENSE" in problem for problem in verify(root)), verify(root)

        fixtures(root)
        (root / NOTICE_FILE).write_text(
            notice_text.replace(SOURCE_URL, "", 1), encoding="utf-8"
        )
        assert any("source URL" in problem for problem in verify(root)), verify(root)

        fixtures(root)
        head, _, tail = dockerfile_text.rpartition(EXPECTED_LABEL)
        (root / DOCKERFILE).write_text(
            head + "GPL-2.0-only" + tail, encoding="utf-8"
        )
        assert any("dev stage" in problem for problem in verify(root)), verify(root)

        fixtures(root)
        (root / DOCKERFILE).write_text("FROM debian:13-slim AS runtime\n", encoding="utf-8")
        problems = verify(root)
        assert any("dev stage" in problem for problem in problems), problems
        assert any("runtime stage" in problem for problem in problems), problems

        fixtures(root)
        fake_labels = (
            "FROM debian:13-slim AS runtime\n"
            f"# LABEL {OCI_LICENSE_KEY}=\"{EXPECTED_LABEL}\"\n"
            f"RUN echo 'LABEL {OCI_LICENSE_KEY}=\"{EXPECTED_LABEL}\"' >/dev/null\n"
            "FROM runtime AS dev\n"
        )
        (root / DOCKERFILE).write_text(fake_labels, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems
        assert any("dev stage" in problem for problem in problems), problems

        fixtures(root)
        quoted_value = (
            "FROM debian:13-slim AS runtime\n"
            f'LABEL description="{OCI_LICENSE_KEY}=\'{EXPECTED_LABEL}\'"\n'
            "FROM runtime AS dev\n"
        )
        (root / DOCKERFILE).write_text(quoted_value, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems

        fixtures(root)
        heredoc_fake = (
            "FROM debian:13-slim AS runtime\n"
            "RUN <<EOF\n"
            f"LABEL {OCI_LICENSE_KEY}=\"{EXPECTED_LABEL}\"\n"
            "EOF\n"
            "FROM runtime AS dev\n"
        )
        (root / DOCKERFILE).write_text(heredoc_fake, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="exercise the checks on temporary fixtures")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: script's parent's parent)")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        print("license self-test passed")
        return 0

    problems = verify(args.root)
    if problems:
        for problem in problems:
            print(f"license error: {problem}", file=sys.stderr)
        return 1

    print("license checks passed: dual-license text, NOTICE source URL, OCI license labels")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except OSError as error:
        print(f"license error: {error}", file=sys.stderr)
        raise SystemExit(1)
