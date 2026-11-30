#!/usr/bin/env python3
"""Verify the Renovate post-upgrade command against its global allowlist."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".github/renovate.json5"
WORKFLOW_PATH = ROOT / ".github/workflows/renovate.yml"
SAMPLE_VERSION = "3.11.999"
VERSION_TEMPLATE = "{{{newVersion}}}"


def extract_command_template(config: str) -> str:
    matches = re.findall(
        r"postUpgradeTasks\s*:\s*\{\s*commands\s*:\s*\[\s*"
        r"(?P<quote>['\"])(?P<command>.*?)(?P=quote)\s*,?\s*\]",
        config,
        flags=re.DOTALL,
    )
    if len(matches) != 1:
        raise ValueError(
            "expected exactly one postUpgradeTasks command in .github/renovate.json5, "
            f"found {len(matches)}"
        )
    template = matches[0][1]
    if template.count(VERSION_TEMPLATE) != 1:
        raise ValueError(
            f"post-upgrade command must contain exactly one {VERSION_TEMPLATE}: {template!r}"
        )
    return template


def extract_allowed_commands(workflow: str) -> str:
    matches = re.findall(
        r"--allowed-commands\s*=\s*(?P<quote>['\"])(?P<pattern>.*?)(?P=quote)",
        workflow,
        flags=re.DOTALL,
    )
    if len(matches) != 1:
        raise ValueError(
            "expected exactly one --allowed-commands value in .github/workflows/renovate.yml, "
            f"found {len(matches)}"
        )
    return matches[0][1]


def verify(template: str, pattern: str) -> str:
    resolved = template.replace(VERSION_TEMPLATE, SAMPLE_VERSION)
    if VERSION_TEMPLATE in resolved:
        raise ValueError("post-upgrade command still contains an unresolved version template")
    if re.fullmatch(pattern, resolved) is None:
        raise ValueError(
            "Renovate allowedCommands does not fullmatch the resolved post-upgrade command:\n"
            f"  command: {resolved}\n"
            f"  pattern: {pattern}"
        )
    return resolved


def main() -> int:
    template = extract_command_template(CONFIG_PATH.read_text(encoding="utf-8"))
    pattern = extract_allowed_commands(WORKFLOW_PATH.read_text(encoding="utf-8"))
    resolved = verify(template, pattern)
    print(f"Renovate allowlist matches: {resolved}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, re.error) as error:
        print(f"Renovate allowlist check failed: {error}", file=sys.stderr)
        raise SystemExit(1)
