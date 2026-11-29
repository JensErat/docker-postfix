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


def find_heredocs(line: str) -> list[tuple[str, bool]]:
    """Find only unquoted heredoc operators and their delimiters."""
    found: list[tuple[str, bool]] = []
    index = 0
    quote: str | None = None
    while index < len(line):
        char = line[index]
        if quote is not None:
            if quote == "'":
                if char == quote:
                    quote = None
                index += 1
                continue
            if char == "\\" and index + 1 < len(line):
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "\"'":
            quote = char
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if line.startswith("<<", index):
            chomped = line.startswith("<<-", index)
            index += 3 if chomped else 2
            while index < len(line) and line[index] in " \t":
                index += 1
            if index >= len(line):
                raise ValueError("heredoc operator without delimiter")
            delimiter_quote = line[index] if line[index] in "\"'" else None
            if delimiter_quote:
                index += 1
                start = index
                while index < len(line) and line[index] != delimiter_quote:
                    index += 1
                if index >= len(line):
                    raise ValueError("unterminated quoted heredoc delimiter")
                delimiter = line[start:index]
                index += 1
            else:
                start = index
                while index < len(line) and (line[index].isalnum() or line[index] == "_"):
                    index += 1
                delimiter = line[start:index]
            if not delimiter:
                raise ValueError("empty heredoc delimiter")
            found.append((delimiter, chomped))
            continue
        index += 1
    return found


def logical_instructions(dockerfile: str) -> list[str]:
    """Join continued instructions, drop comments, and skip heredoc bodies."""
    instructions: list[str] = []
    parts: list[str] = []
    heredocs: list[tuple[str, bool]] = []
    for raw in dockerfile.splitlines():
        if heredocs:
            delimiter, chomped = heredocs[0]
            candidate = raw.lstrip("\t") if chomped else raw
            if candidate == delimiter:
                heredocs.pop(0)
            continue

        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if re.match(r"^(?:RUN|COPY)\b", line, re.IGNORECASE):
            found = find_heredocs(line)
            if found:
                heredocs = found
                continue

        continued = line.endswith("\\")
        parts.append(line[:-1].strip() if continued else line)
        if not continued:
            instructions.append(" ".join(part for part in parts if part))
            parts = []
    if heredocs:
        # Unterminated heredocs fail closed: no instructions are credited.
        return []
    if parts:
        instructions.append(" ".join(part for part in parts if part))
    return instructions


def docker_words(text: str) -> list[str]:
    """Split a Dockerfile argument list into shell-like words."""
    words: list[str] = []
    current: list[str] = []
    quote: str | None = None
    started = False
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            if quote == "'":
                # Docker preserves backslashes inside single quotes.
                if char == quote:
                    quote = None
                else:
                    current.append(char)
                index += 1
                continue
            if char == "\\" and index + 1 < len(text):
                # Inside double quotes only "", \, $ and newline are escapes.
                following = text[index + 1]
                if following in ('"', "\\", "$") or following == "\n":
                    current.append(following)
                    index += 2
                    continue
                current.append(char)
                index += 1
                continue
            if char == quote:
                quote = None
                index += 1
                continue
            current.append(char)
            index += 1
            continue
        if char in "\"'":
            quote = char
            started = True
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            current.append(text[index + 1])
            started = True
            index += 2
            continue
        if char.isspace():
            if started:
                words.append("".join(current))
                current = []
                started = False
            index += 1
            continue
        current.append(char)
        started = True
        index += 1
    if quote is not None:
        raise ValueError("unterminated quote in Dockerfile instruction")
    if started:
        words.append("".join(current))
    return words


def label_pairs(instruction: str) -> list[tuple[str, str]]:
    """Tokenize Docker-style LABEL words, then split each on the first '='."""
    pairs: list[tuple[str, str]] = []
    for word in docker_words(instruction[5:]):
        if "=" not in word:
            continue
        key, value = word.split("=", 1)
        if not key:
            continue
        pairs.append((key, value))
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

        fixtures(root)
        adjacent = (
            "FROM debian:13-slim AS runtime\n"
            f'LABEL description="x"{OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
            "FROM runtime AS dev\n"
        )
        (root / DOCKERFILE).write_text(adjacent, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems

        fixtures(root)
        spaced_equals = (
            "FROM debian:13-slim AS runtime\n"
            f'LABEL {OCI_LICENSE_KEY} = "{EXPECTED_LABEL}"\n'
            "FROM runtime AS dev\n"
        )
        (root / DOCKERFILE).write_text(spaced_equals, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems

        fixtures(root)
        quoted_key = (
            "FROM debian:13-slim AS runtime\n"
            f'LABEL "{OCI_LICENSE_KEY}"="{EXPECTED_LABEL}"\n'
            "FROM runtime AS dev\n"
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
        )
        (root / DOCKERFILE).write_text(quoted_key, encoding="utf-8")
        assert verify(root) == [], verify(root)

        fixtures(root)
        quoted_heredoc = (
            "FROM debian:13-slim AS runtime\n"
            "RUN <<'EOF'\n"
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
            "EOF\n"
            "FROM runtime AS dev\n"
        )
        (root / DOCKERFILE).write_text(quoted_heredoc, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems

        fixtures(root)
        indented_terminator = (
            "FROM debian:13-slim AS runtime\n"
            "RUN <<EOF\n"
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
            "  EOF\n"
            "FROM runtime AS dev\n"
        )
        (root / DOCKERFILE).write_text(indented_terminator, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems

        fixtures(root)
        chomped_terminator = (
            "FROM debian:13-slim AS runtime\n"
            "RUN <<-EOF\n"
            "echo hello\n"
            "\tEOF\n"
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
            "FROM runtime AS dev\n"
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
        )
        (root / DOCKERFILE).write_text(chomped_terminator, encoding="utf-8")
        assert verify(root) == [], verify(root)

        fixtures(root)
        invalid_single_quote = (
            "FROM debian:13-slim AS runtime\n"
            f"LABEL {OCI_LICENSE_KEY}='EPL-2.0 \\OR IPL-1.0'\n"
            "FROM runtime AS dev\n"
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
        )
        (root / DOCKERFILE).write_text(invalid_single_quote, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems

        fixtures(root)
        invalid_double_quote = (
            "FROM debian:13-slim AS runtime\n"
            f'LABEL {OCI_LICENSE_KEY}="EPL-2.0 \\OR IPL-1.0"\n'
            "FROM runtime AS dev\n"
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
        )
        (root / DOCKERFILE).write_text(invalid_double_quote, encoding="utf-8")
        problems = verify(root)
        assert any("runtime stage" in problem for problem in problems), problems

        double_quoted_delimiter = (
            'RUN <<"EOF"\n'
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
            "EOF\n"
            'LABEL description="real"\n'
        )
        instructions = logical_instructions(double_quoted_delimiter)
        assert instructions == ['LABEL description="real"'], instructions

        ordered_multiple = (
            "RUN <<EOF <<EOF\n"
            'LABEL description="body-one"\n'
            "EOF\n"
            'LABEL description="body-two"\n'
            "EOF\n"
            'LABEL description="real"\n'
        )
        assert logical_instructions(ordered_multiple) == ['LABEL description="real"']

        assert logical_instructions("RUN <<-EOF\nbody\n\tEOF\nLABEL real=x\n") == ["LABEL real=x"]
        assert logical_instructions("RUN <<EOF\nbody\n\tEOF\nLABEL fake=x\n") == []
        assert logical_instructions("RUN <<EOF\nbody\n") == []

        quoted_operator = (
            'RUN echo "<<\'FROM scratch AS temp\'"\n'
            f'LABEL {OCI_LICENSE_KEY}="{EXPECTED_LABEL}"\n'
        )
        instructions = logical_instructions(quoted_operator)
        assert any(OCI_LICENSE_KEY in instruction for instruction in instructions), instructions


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
    except (OSError, ValueError) as error:
        print(f"license error: {error}", file=sys.stderr)
        raise SystemExit(1)
