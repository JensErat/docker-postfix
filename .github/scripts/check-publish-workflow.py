#!/usr/bin/env python3
"""Check the release-critical contracts in .github/workflows/publish.yml.

The workflow is checked without a YAML dependency. These assertions cover the
small set of lines that must stay aligned for registry attestations and alias
promotion; actionlint remains responsible for general workflow syntax.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / "workflows" / "publish.yml"
JOB_HEADER_RE = re.compile(r"(?m)^  ([a-z0-9_-]+):[ \t]*$")
STEP_RE = re.compile(r"(?m)^      - ")
USES_RE = re.compile(r"(?m)^        uses: ([^\s#]+)")
PINNED_LOGIN_RE = re.compile(r"docker/login-action@[0-9a-f]{40}")
PINNED_ATTEST_RE = re.compile(r"actions/attest@[0-9a-f]{40}")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def job_block(workflow: str, name: str) -> str:
    require("\njobs:\n" in workflow, "workflow has no jobs section")
    jobs = workflow.split("\njobs:\n", 1)[1]
    headers = list(JOB_HEADER_RE.finditer(jobs))
    for index, header in enumerate(headers):
        if header.group(1) != name:
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(jobs)
        return jobs[header.end() : end]
    raise AssertionError(f"workflow has no {name!r} job")


def steps(job: str) -> list[str]:
    starts = list(STEP_RE.finditer(job))
    return [
        job[start.start() : starts[index + 1].start() if index + 1 < len(starts) else len(job)]
        for index, start in enumerate(starts)
    ]


def action_ref(step: str) -> str:
    match = USES_RE.search(step)
    return match.group(1) if match else ""


def input_value(step: str, name: str) -> str:
    match = re.search(rf"(?m)^          {re.escape(name)}: (.+)$", step)
    return match.group(1).strip() if match else ""


def check_workflow(workflow: str) -> None:
    attest = job_block(workflow, "attest")
    attest_steps = steps(attest)
    attest_refs = [action_ref(step) for step in attest_steps]

    login_positions = [
        index for index, ref in enumerate(attest_refs) if ref.startswith("docker/login-action@")
    ]
    attest_positions = [
        index for index, ref in enumerate(attest_refs) if ref.startswith("actions/attest@")
    ]
    require(len(login_positions) == 1, "attest job must contain exactly one GHCR login")
    require(len(attest_positions) == 1, "attest job must contain exactly one attestation action")
    require(
        login_positions[0] < attest_positions[0],
        "attest job must log in to GHCR before actions/attest pushes to the registry",
    )

    login_step = attest_steps[login_positions[0]]
    login_ref = attest_refs[login_positions[0]]
    attest_ref = attest_refs[attest_positions[0]]
    require(
        PINNED_ATTEST_RE.fullmatch(attest_ref) is not None,
        "actions/attest must pin a full commit SHA",
    )
    require(PINNED_LOGIN_RE.fullmatch(login_ref) is not None, "GHCR login must pin a full commit SHA")
    for expected in (
        "registry: ${{ env.REGISTRY }}",
        "username: ${{ github.actor }}",
        "password: ${{ secrets.GITHUB_TOKEN }}",
    ):
        require(expected in login_step, f"GHCR login is missing {expected!r}")

    login_refs = re.findall(r"(?m)^        uses: (docker/login-action@[^\s#]+)", workflow)
    require(len(login_refs) >= 3, "build, attest, and promote jobs must all log in to GHCR")
    require(
        all(PINNED_LOGIN_RE.fullmatch(ref) for ref in login_refs),
        "every GHCR login must pin a full commit SHA",
    )
    require(
        set(login_refs) == {login_ref},
        "build, attest, and promote jobs must use the same pinned login action",
    )

    require("    permissions:\n" in attest, "attest job must declare scoped permissions")
    permissions = attest.split("    permissions:\n", 1)[1].split("    strategy:\n", 1)[0]
    permission_entries = re.findall(
        r"(?m)^      ([a-z0-9-]+):[ \t]+([a-z0-9-]+)[ \t]*$", permissions
    )
    require(len(permission_entries) == 4, "attest job must declare exactly four permissions")
    actual_permissions = dict(permission_entries)
    expected_permissions = {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
        "packages": "write",
    }
    require(
        actual_permissions == expected_permissions,
        f"unexpected attestation permissions: {actual_permissions}",
    )

    attest_header = attest.split("    permissions:\n", 1)[0]
    require(
        "needs.prepare.outputs.dry_run != 'true' && github.ref == 'refs/heads/main'"
        in attest_header,
        "attestation must remain live-only on refs/heads/main",
    )
    require(
        "name: digest-${{ matrix.key }}-a${{ github.run_attempt }}" in attest,
        "attestation must use the current attempt's digest artifact",
    )

    attest_step = attest_steps[attest_positions[0]]
    require(
        input_value(attest_step, "subject-name") == "${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}",
        "attestation subject name must be the bare repository without a tag",
    )
    require(
        input_value(attest_step, "subject-digest") == "${{ steps.subject.outputs.digest }}",
        "attestation must bind to the digest read from the build artifact",
    )
    require(
        input_value(attest_step, "push-to-registry") == "true",
        "attestation must be pushed to GHCR",
    )

    promote = job_block(workflow, "promote")
    require("needs: [prepare, build, attest]" in promote, "promotion must depend on attestation")
    require("    if: >-\n" in promote, "promotion must retain its explicit result gate")
    promote_condition = promote.split("    if: >-\n", 1)[1].split("    permissions:\n", 1)[0]
    normalized_condition = " ".join(promote_condition.split())
    expected_condition = (
        "${{ always() && needs.prepare.result == 'success' && "
        "needs.build.result == 'success' && ( needs.attest.result == 'success' || "
        "(needs.prepare.outputs.dry_run == 'true' && needs.attest.result == 'skipped') ) && "
        "(needs.prepare.outputs.dry_run == 'true' || github.ref == 'refs/heads/main') }}"
    )
    require(
        normalized_condition == expected_condition,
        "promotion must require successful attestations for live runs and allow skips only for dry runs",
    )


def expect_mutation_failure(workflow: str, name: str, expected_error: str) -> None:
    try:
        check_workflow(workflow)
    except AssertionError as error:
        require(expected_error in str(error), f"{name} failed for an unexpected reason: {error}")
        print(f"rejected expected regression: {name}")
        return
    raise AssertionError(f"workflow check failed to reject mutation: {name}")


def self_test(workflow: str) -> None:
    attest = job_block(workflow, "attest")
    attest_ref = next(
        ref
        for ref in (action_ref(step) for step in steps(attest))
        if ref.startswith("actions/attest@")
    )
    unpinned_attest = attest.replace(f"uses: {attest_ref}", "uses: actions/attest@v4", 1)
    require(unpinned_attest != attest, "unpinned attestation mutation did not apply")
    expect_mutation_failure(
        workflow.replace(attest, unpinned_attest, 1),
        "unpinned actions/attest tag",
        "actions/attest must pin a full commit SHA",
    )

    overbroad_attest = attest.replace("      contents: read\n", "      contents: write\n", 1)
    require(overbroad_attest != attest, "over-broad permission mutation did not apply")
    expect_mutation_failure(
        workflow.replace(attest, overbroad_attest, 1),
        "over-broad contents permission",
        "unexpected attestation permissions",
    )


def main() -> int:
    if sys.argv[1:] not in ([], ["--self-test"]):
        print("usage: check-publish-workflow.py [--self-test]", file=sys.stderr)
        return 2

    try:
        workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
        check_workflow(workflow)
        if sys.argv[1:] == ["--self-test"]:
            self_test(workflow)
    except AssertionError as error:
        print(f"publish workflow check failed: {error}", file=sys.stderr)
        return 1

    if sys.argv[1:] == ["--self-test"]:
        print("publish workflow mutation self-test passed (2 regressions rejected)")
    else:
        print("publish workflow credential, digest, and promotion checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
