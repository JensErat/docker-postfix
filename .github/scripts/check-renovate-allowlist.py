#!/usr/bin/env python3
"""Verify the Renovate post-upgrade allowlist and dry-run workflow contract."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".github/renovate.json5"
WORKFLOW_PATH = ROOT / ".github/workflows/renovate.yml"
SAMPLE_VERSION = "3.11.999"
VERSION_TEMPLATE = "{{{newVersion}}}"
DRY_RUN_FLAG = "--dry-run=full"
INPUT_NAMES = ("base_branches", "force_schedule")
INPUT_TYPES = {"base_branches": "string", "force_schedule": "boolean"}
FORCE_EXPORT = "export RENOVATE_FORCE='{\"schedule\":[\"at any time\"]}'"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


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


def check_dry_run_contract(workflow: str) -> None:
    """The evidence inputs must not be able to relax dry-run, permissions, or commands."""
    require(
        workflow.count("--dry-run") == 1,
        "Renovate workflow must retain exactly one --dry-run flag",
    )
    require(
        workflow.count(DRY_RUN_FLAG) == 1,
        "Renovate workflow must retain exactly one --dry-run=full flag",
    )
    require("\npermissions: {}\n" in workflow, "Renovate workflow must keep global permissions empty")
    require("    permissions:\n      contents: read\n" in workflow, "Renovate job must keep contents: read")
    require("persist-credentials: false" in workflow, "Renovate checkout must not persist credentials")
    require(
        "RENOVATE_TOKEN: ${{ steps.app-token.outputs.token }}" in workflow,
        "dry run must use the read-only App token from the app-token step",
    )
    for permission in ("contents", "issues", "pull-requests", "checks"):
        require(
            f"permission-{permission}: read" in workflow,
            f"App token must request read-only {permission}",
        )

    require("  workflow_dispatch:\n    inputs:\n" in workflow, "dispatch must declare evidence inputs")
    inputs_block = workflow.split("  workflow_dispatch:\n    inputs:\n", 1)[1].split(
        "\npermissions: {}", 1
    )[0]
    headers = list(re.finditer(r"(?m)^      ([a-z0-9_-]+):[ \t]*$", inputs_block))
    declared = tuple(header.group(1) for header in headers)
    require(
        declared == INPUT_NAMES,
        f"dispatch must declare exactly {INPUT_NAMES}, found {declared}",
    )
    for index, header in enumerate(headers):
        name = header.group(1)
        end = headers[index + 1].start() if index + 1 < len(headers) else len(inputs_block)
        block = inputs_block[header.end() : end]
        require(
            f"type: {INPUT_TYPES[name]}" in block,
            f"dispatch input {name!r} must have type {INPUT_TYPES[name]!r}",
        )

    require(
        "BASE_BRANCHES: ${{ inputs.base_branches }}" in workflow,
        "base_branches must be the only base-branch source",
    )
    require(
        'export RENOVATE_BASE_BRANCHES="$BASE_BRANCHES"' in workflow,
        "base_branches must only select existing branches in dry-run mode",
    )
    require(
        "FORCE_SCHEDULE: ${{ inputs.force_schedule }}" in workflow,
        "force_schedule must be the only schedule-override source",
    )
    require(
        FORCE_EXPORT in workflow,
        "force_schedule must only override the schedule, not any other config",
    )
    require("inputs.live" not in workflow, "dispatch inputs must not be able to enable live mode")


def check_all(config: str, workflow: str) -> str:
    template = extract_command_template(config)
    pattern = extract_allowed_commands(workflow)
    resolved = verify(template, pattern)
    check_dry_run_contract(workflow)
    return resolved


def expect_failure(
    config: str, mutated: str, name: str, expected_error: str
) -> None:
    try:
        check_all(config, mutated)
    except ValueError as error:
        require(expected_error in str(error), f"{name} failed for an unexpected reason: {error}")
        print(f"rejected expected regression: {name}")
        return
    raise ValueError(f"contract check failed to reject mutation: {name}")


def self_test(config: str, workflow: str) -> None:
    expect_failure(
        config,
        workflow.replace(DRY_RUN_FLAG, "", 1),
        "dry-run flag removed",
        "exactly one --dry-run flag",
    )
    expect_failure(
        config,
        workflow.replace(DRY_RUN_FLAG, "--dry-run=false", 1),
        "dry-run disabled",
        "exactly one --dry-run=full flag",
    )
    expect_failure(
        config,
        workflow.replace(
            "      force_schedule:\n",
            "      live:\n        description: 'enable live updates'\n"
            "        required: false\n        type: boolean\n        default: false\n"
            "      force_schedule:\n",
            1,
        ),
        "live-mode dispatch input added",
        "dispatch must declare exactly",
    )
    expect_failure(
        config,
        workflow.replace(FORCE_EXPORT, "export RENOVATE_FORCE='{}'", 1),
        "schedule override broadened to all config",
        "force_schedule must only override the schedule",
    )
    expect_failure(
        config,
        workflow.replace("\npermissions: {}\n", "\npermissions:\n  contents: write\n", 1),
        "global permissions weakened",
        "keep global permissions empty",
    )
    expect_failure(
        config,
        workflow.replace("BASE_BRANCHES: ${{ inputs.base_branches }}", "BASE_BRANCHES: ''", 1),
        "base branch input removed",
        "base_branches must be the only base-branch source",
    )
    expect_failure(
        config,
        workflow.replace(
            "RENOVATE_TOKEN: ${{ steps.app-token.outputs.token }}",
            "RENOVATE_TOKEN: ${{ secrets.GITHUB_TOKEN }}",
            1,
        ),
        "App token replaced with the workflow token",
        "read-only App token from the app-token step",
    )
    for permission in ("contents", "issues", "pull-requests", "checks"):
        expect_failure(
            config,
            workflow.replace(
                f"permission-{permission}: read", f"permission-{permission}: write", 1
            ),
            f"{permission} App permission broadened",
            f"read-only {permission}",
        )
    expect_failure(
        config,
        workflow.replace("verify-postfix-upgrade\\.sh", "verify-postfix-upgrade\\.py", 1),
        "post-upgrade allowlist weakened",
        "does not fullmatch",
    )


def main() -> int:
    args = sys.argv[1:]
    if args not in ([], ["--self-test"]):
        print("usage: check-renovate-allowlist.py [--self-test]", file=sys.stderr)
        return 2

    config = CONFIG_PATH.read_text(encoding="utf-8")
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    resolved = check_all(config, workflow)
    if args == ["--self-test"]:
        self_test(config, workflow)
        print("Renovate dry-run contract self-test passed (12 regressions rejected)")
    else:
        print(f"Renovate allowlist matches: {resolved}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, re.error) as error:
        print(f"Renovate allowlist check failed: {error}", file=sys.stderr)
        raise SystemExit(1)
