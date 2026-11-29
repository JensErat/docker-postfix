#!/usr/bin/env python3
"""Check that a pull request title is a Conventional Commit.

The title is read from the PR_TITLE environment variable, never interpolated
into a shell command, so untrusted title text cannot execute anything.
"""

from __future__ import annotations

import os
import re
import sys

TYPES = (
    "build",
    "chore",
    "ci",
    "docs",
    "feat",
    "fix",
    "perf",
    "refactor",
    "revert",
    "style",
    "test",
)
TITLE_RE = re.compile(
    r"^(?P<type>" + "|".join(TYPES) + r")"
    r"(?:\((?P<scope>[a-z0-9][a-z0-9._/-]*)\))?"
    r"(?P<breaking>!)?: (?P<subject>\S.*)$"
)


def main() -> int:
    title = os.environ.get("PR_TITLE", "")
    match = TITLE_RE.fullmatch(title)
    reasons = []
    if not match:
        reasons.append(
            "expected '<type>(<optional scope>): <subject>' with type in: " + ", ".join(TYPES)
        )
    else:
        subject = match.group("subject")
        if subject.endswith("."):
            reasons.append("subject must not end with a period")
        if len(title) > 120:
            reasons.append("title must be at most 120 characters")
    if reasons:
        for reason in reasons:
            print(f"::error title=Invalid PR title::{reason}")
        print(f"invalid PR title: {title!r}", file=sys.stderr)
        return 1
    print(f"valid Conventional Commit PR title: {title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
