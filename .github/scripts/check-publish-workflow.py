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
RELEASE_ASSETS = ("CHANGELOG.md", "result.txt", "sbom.json", "vuln.json", "scan-metadata.json")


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
        input_value(attest_step, "subject-name") == "${{ env.REGISTRY }}/${{ matrix.repository }}",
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
        "needs.prepare.outputs.operation == 'promote' && "
        "needs.prepare.outputs.dry_run != 'true' && "
        "needs.build.result == 'success' && needs.attest.result == 'success' && "
        "github.ref == 'refs/heads/main' }}"
    )
    require(
        normalized_condition == expected_condition,
        "live promotion must require successful attestations; dry-run promotion must be separate",
    )

    prepare = job_block(workflow, "prepare")
    require(
        "fetch-depth: 2" in prepare,
        "publish checkout must fetch the parent commit for non-vacuous changelog validation",
    )
    require(
        "python3 scripts/check-changelog.py --base-ref HEAD^" in prepare,
        "publish must validate CHANGELOG.md against the parent manifest before building",
    )
    require(
        "python3 scripts/release-notes.py --self-test" in prepare,
        "publish must self-test release-notes generation",
    )

    release = job_block(workflow, "release")
    require("needs: [prepare, build, attest, promote]" in release, "GitHub Releases must run after promotion")
    require("    if: >-\n" in release, "GitHub Releases must retain an explicit result gate")
    release_condition = release.split("    if: >-\n", 1)[1].split("    permissions:\n", 1)[0]
    normalized_release_condition = " ".join(release_condition.split())
    expected_release_condition = (
        "${{ always() && needs.prepare.result == 'success' && "
        "needs.prepare.outputs.operation == 'promote' && "
        "needs.prepare.outputs.dry_run != 'true' && "
        "needs.prepare.outputs.release == 'true' && "
        "needs.build.result == 'success' && needs.attest.result == 'success' && "
        "needs.promote.result == 'success' && github.ref == 'refs/heads/main' }}"
    )
    require(
        normalized_release_condition == expected_release_condition,
        "GitHub Releases must require a release-worthy change plus successful matrix, attestation, promotion, and non-dry-run main",
    )
    require(
        "    permissions:\n      contents: write\n" in release,
        "release job must grant contents: write",
    )
    release_permissions = release.split("    permissions:\n", 1)[1].split("    strategy:\n", 1)[0]
    permission_entries = re.findall(
        r"(?m)^      ([a-z0-9-]+):[ \t]+([a-z0-9-]+)[ \t]*$",
        release_permissions,
    )
    require(
        len(permission_entries) == 1 and dict(permission_entries) == {"contents": "write"},
        "release job must grant exactly contents: write and no other permissions",
    )
    require("      packages:" not in release, "release job must not grant package access")
    require("      id-token:" not in release, "release job must not grant id-token access")
    require("persist-credentials: false" in release, "release checkout must not persist credentials")
    require("persist-credentials: true" not in release, "release checkout must not persist credentials")
    require(
        "name: digest-${{ matrix.key }}-a${{ github.run_attempt }}" in release,
        "release job must use the current run attempt's digest artifact",
    )
    require(
        "name: scan-${{ matrix.key }}-a${{ github.run_attempt }}" in release,
        "release job must use the current run attempt's scan artifact",
    )
    require("GH_TOKEN: ${{ github.token }}" in release, "release job must authenticate GitHub CLI")
    require("python3 scripts/release-notes.py" in release, "release job must generate notes from CHANGELOG.md")
    require(
        "REPOSITORY: ${{ env.REGISTRY }}/${{ matrix.repository }}" in release,
        "release notes must describe the per-flavor product repository",
    )
    release_step_def = next(
        (item for item in steps(release) if "Create GitHub Release" in item),
        None,
    )
    require(release_step_def is not None, "release job must define a GitHub Release step")
    require(
        input_value(release_step_def, "LATEST") == "${{ matrix.latest }}",
        "release step must expose matrix.latest as LATEST",
    )
    release_run = release_step_def.split("run: |", 1)[1]
    require(
        'if [ "$LATEST" = "true" ]; then' in release_run,
        "release step must derive the latest flag from LATEST",
    )
    require('latest_flag="--latest"' in release_run, "newest standard release must be marked latest")
    require(
        'latest_flag="--latest=false"' in release_run,
        "dev and older releases must not be marked latest",
    )
    require('"$latest_flag"' in release_run, "release create must pass the derived latest flag")

    # Releases are immutable history: every run creates a new, unique one.
    require("gh release create" in release_run, "release job must create GitHub Releases")
    for forbidden in ("gh release edit", "gh release upload", "--clobber"):
        require(forbidden not in release_run, f"GitHub Releases are immutable; found {forbidden!r}")
    require(
        "unique=$(jq -er '.unique' \"$RUNNER_TEMP/digest/digest.json\")" in release_run,
        "release tag must come from the tested immutable image tag",
    )
    require('release_tag="v${unique}"' in release_run, "release tag must be unique per build")
    require(
        'release_tag="${release_tag}-dev"' in release_run,
        "dev release tags must not collide with standard release tags",
    )
    for asset in RELEASE_ASSETS:
        require(asset in release_run, f"GitHub Releases must attach {asset}")

    release_gate = next(
        (item for item in steps(prepare) if "Decide whether this run creates GitHub Releases" in item),
        None,
    )
    require(release_gate is not None, "publish must decide whether a run creates GitHub Releases")
    require(
        '"$EVENT_NAME" = "workflow_dispatch"' in release_gate,
        "manual dispatches must create GitHub Releases",
    )
    require(
        'versions/postfix.json' in release_gate,
        "release gate must detect Postfix changes",
    )
    require(
        'ARG BASE_IMAGE' in release_gate,
        "release gate must detect base-image changes",
    )
    require(
        'versions/image.json' in release_gate,
        "release gate must detect image compatibility changes",
    )

    for job_name in ("build", "attest", "release"):
        block = job_block(workflow, job_name)
        require(
            "${{ matrix.repository }}" in block,
            f"{job_name} must use the per-flavor matrix repository",
        )
        require(
            "env.IMAGE_NAME" not in block,
            f"{job_name} must not use the single global image name",
        )

    promote = job_block(workflow, "promote")
    require(
        'for repository in "$REGISTRY/$IMAGE_NAME" "$REGISTRY/$IMAGE_NAME-dev"; do' in promote,
        "promotion must cover both product repositories",
    )
    require('--repository "$repository"' in promote, "promotion must pass each product repository")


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

    release = job_block(workflow, "release")
    release_step_def = next(
        (item for item in steps(release) if "Create GitHub Release" in item),
        None,
    )
    require(release_step_def is not None, "self-test release step missing")
    require("      contents: write\n" in release, "release contents-write mutation did not apply")
    expect_mutation_failure(
        workflow.replace(release, release.replace("      contents: write\n", "      contents: read\n", 1), 1),
        "release contents permission weakened",
        "release job must grant contents: write",
    )

    overbroad_release = release.replace("      contents: write\n", "      contents: write\n      issues: write\n", 1)
    require(overbroad_release != release, "over-broad release permission mutation did not apply")
    expect_mutation_failure(
        workflow.replace(release, overbroad_release, 1),
        "extra release permission",
        "release job must grant exactly contents: write",
    )

    release_with_credentials = release.replace(
        "persist-credentials: false\n          fetch-depth: 0",
        "persist-credentials: true\n          fetch-depth: 0",
        1,
    )
    require(release_with_credentials != release, "release credential-persistence mutation did not apply")
    expect_mutation_failure(
        workflow.replace(release, release_with_credentials, 1),
        "release credential persistence",
        "release checkout must not persist credentials",
    )

    digest_name = "name: digest-${{ matrix.key }}-a${{ github.run_attempt }}"
    stale_digest_name = "name: digest-${{ matrix.key }}-a1"
    require(digest_name in release, "digest artifact-name mutation did not apply")
    expect_mutation_failure(
        workflow.replace(release, release.replace(digest_name, stale_digest_name, 1), 1),
        "stale digest artifact",
        "current run attempt's digest artifact",
    )

    scan_name = "name: scan-${{ matrix.key }}-a${{ github.run_attempt }}"
    stale_scan_name = "name: scan-${{ matrix.key }}-a1"
    require(scan_name in release, "scan artifact-name mutation did not apply")
    expect_mutation_failure(
        workflow.replace(release, release.replace(scan_name, stale_scan_name, 1), 1),
        "stale scan artifact",
        "current run attempt's scan artifact",
    )

    latest_env = "          LATEST: ${{ matrix.latest }}\n"
    require(latest_env in release_step_def, "LATEST env mutation did not apply")
    expect_mutation_failure(
        workflow.replace(
            release_step_def, release_step_def.replace(latest_env, "", 1), 1
        ),
        "release latest matrix value removed",
        "must expose matrix.latest as LATEST",
    )

    require(
        'latest_flag="--latest"' in release_step_def,
        "standard-latest mutation did not apply",
    )
    expect_mutation_failure(
        workflow.replace(
            release_step_def,
            release_step_def.replace('latest_flag="--latest"', 'latest_flag="--latest=false"', 1),
            1,
        ),
        "newest standard release not marked latest",
        "newest standard release must be marked latest",
    )

    require(
        'latest_flag="--latest=false"' in release_step_def,
        "dev-not-latest mutation did not apply",
    )
    expect_mutation_failure(
        workflow.replace(
            release_step_def,
            release_step_def.replace('latest_flag="--latest=false"', 'latest_flag="--latest"', 1),
            1,
        ),
        "dev release marked latest",
        "dev and older releases must not be marked latest",
    )

    asset = "$scan_dir/scan-metadata.json"
    require(asset in release_step_def, "release asset mutation did not apply")
    expect_mutation_failure(
        workflow.replace(release_step_def, release_step_def.replace(asset, "", 1), 1),
        "release missing scan-metadata.json",
        "must attach scan-metadata.json",
    )

    require("gh release create" in release_step_def, "create-only mutation did not apply")
    with_edit = release_step_def + "\n          gh release edit v0"
    expect_mutation_failure(
        workflow.replace(release_step_def, with_edit, 1),
        "release update reintroduced",
        "immutable",
    )

    unique_tag = 'release_tag="v${unique}"'
    require(unique_tag in release_step_def, "unique release tag mutation did not apply")
    expect_mutation_failure(
        workflow.replace(
            release_step_def,
            release_step_def.replace(unique_tag, 'release_tag="v${VERSION}"', 1),
            1,
        ),
        "release tag lost its uniqueness",
        "unique per build",
    )

    gate_image = 'git diff --quiet "$base" HEAD -- versions/image.json'
    prepare = job_block(workflow, "prepare")
    require(gate_image in prepare, "release gate image mutation did not apply")
    expect_mutation_failure(
        workflow.replace(prepare, prepare.replace(gate_image, "true", 1), 1),
        "compatibility release gate removed",
        "image compatibility changes",
    )

    gate_release = "needs.prepare.outputs.release == 'true' &&"
    require(gate_release in release, "release gate condition mutation did not apply")
    expect_mutation_failure(
        workflow.replace(release, release.replace(gate_release, "true &&", 1), 1),
        "release-worthy gate removed",
        "release-worthy",
    )

    build = job_block(workflow, "build")
    matrix_repository = "${{ matrix.repository }}"
    require(matrix_repository in build, "matrix repository mutation did not apply")
    expect_mutation_failure(
        workflow.replace(build, build.replace(matrix_repository, ""), 1),
        "build lost the per-flavor repository",
        "per-flavor matrix repository",
    )

    prepare = job_block(workflow, "prepare")
    require("fetch-depth: 2" in prepare, "fetch-depth mutation did not apply")
    expect_mutation_failure(
        workflow.replace(prepare, prepare.replace("fetch-depth: 2", "fetch-depth: 1", 1), 1),
        "non-vacuous changelog checkout weakened",
        "must fetch the parent commit",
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
        print("publish workflow mutation self-test passed (16 regressions rejected)")
    else:
        print("publish workflow credential, digest, and promotion checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
