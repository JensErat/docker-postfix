#!/usr/bin/env python3
"""Promote mutable image aliases only after every matrix build succeeded.

Build jobs push immutable composite tags and emit one digest artifact each.
This script is the only place that moves mutable aliases (exact version,
branch, major, `latest`, and the dev version tag). It never builds an image and
never reads a mutable tag as a source: every alias points at a digest produced
and tested by a build job.

Safety rules enforced here (independently of the workflow's job dependencies):

* every matrix entry must have exactly one well-formed sha256 digest;
* no unexpected or duplicate digest artifacts, and no digest may be shared by
  two matrix keys;
* all artifacts must belong to the same run number/attempt (a partial re-run
  must not promote a mixture of attempts);
* recovery requires FULL RERUNS: re-running only failed jobs reuses the earlier
  prepare output while builds emit artifacts for the new attempt, so the
  expected matrix for the current attempt is absent and promotion is refused;
* alias names must follow scripts/tags.py and stay SemVer-compatible;
* `latest` and single-number major aliases may only be promoted by the newest
  standard release, so a stale branch can never capture them;
* live promotion checks the registry's OCI version labels before moving any
  `latest`, major, or branch alias backward; every platform must agree on one
  valid version, and unreadable or ambiguous state aborts the whole plan;
* rollback is a separate operation requiring the literal approval `ROLLBACK`,
  an explicit target digest, and explicit existing aliases. Its audit record is
  written before the first registry mutation and includes the target digest;
* protected aliases are re-read immediately before mutation to detect a state
  change after preflight, and every successful/remaining alias is persisted so
  an operator can retry or compensate a partial failure;
* a missing or conflicting digest aborts the whole plan before any command is
  emitted or executed.

Use `--self-test` for the unit tests and `--dry-run --fake-digests` for a full
plan without registry credentials. A confirmed absent alias has no advertised
version and is safe to create; an inspection failure is never treated as absence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import tags as tags_module  # noqa: E402

REPOSITORY = "ghcr.io/jenserat/docker-postfix"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
MAJOR_ALIAS_RE = re.compile(r"^\d+$")
STANDARD_ALIAS_RE = re.compile(r"^(?:\d+\.\d+\.\d+|\d+\.\d+|\d+|latest)$")
BRANCH_ALIAS_RE = re.compile(r"^\d+\.\d+$")
DEV_ALIAS_RE = re.compile(r"^\d+\.\d+\.\d+-dev(?:\.\d+\.\d+)?$")
MUTABLE_DEV_ALIAS_RE = re.compile(
    r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)-dev$", re.ASCII
)
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", re.ASCII)
ROLLBACK_APPROVAL = "ROLLBACK"
MUTATION_TIMEOUT_SECONDS = 120


class PromotionError(ValueError):
    """Raised when a promotion plan cannot be produced safely."""


class AliasMutationError(PromotionError):
    """A mutation/state-recheck failure tied to one alias."""

    def __init__(self, alias: str, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.alias = alias
        self.uncertain = uncertain


def version_key(version: str) -> tuple[int, ...]:
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise PromotionError(f"invalid Postfix version: {version!r}")
    return tuple(int(part) for part in version.split("."))


def as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise PromotionError(f"not a boolean: {value!r}")


def fake_digest(entry: dict) -> str:
    """Deterministic stand-in digest used only by the dry-run mode."""
    seed = "|".join(
        str(entry.get(field, ""))
        for field in ("version", "flavor", "branch", "git_sha")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(seed).hexdigest()


def make_entry(
    version: str,
    flavor: str,
    branch: str,
    git_sha: str,
    latest: bool,
    *,
    digest: str = "",
    repository: str = REPOSITORY,
    dry_run: bool = False,
) -> dict:
    """Build one digest artifact, deriving all tag names from scripts/tags.py."""
    all_tags = tags_module.tags(version, flavor, branch, git_sha, latest)
    return {
        "repository": repository,
        "version": version,
        "branch": branch,
        "flavor": flavor,
        "key": f"{flavor}-{version}",
        "git_sha": git_sha,
        "latest": latest,
        "unique": all_tags[0],
        "aliases": all_tags[1:],
        "digest": digest,
        "dry_run": dry_run,
    }


def validate_entry(entry: dict, *, allow_fake: bool, repository: str) -> dict:
    """Validate a digest artifact and fill an absent digest with a fake one."""
    required = (
        "repository", "version", "branch", "flavor", "key",
        "git_sha", "latest", "aliases", "dry_run",
    )
    missing = [field for field in required if field not in entry]
    if missing:
        raise PromotionError(f"{entry.get('key', '<unknown>')}: missing fields: {', '.join(missing)}")

    key = str(entry["key"])
    if entry["repository"] != repository:
        raise PromotionError(f"{key}: unexpected repository {entry['repository']!r}")
    if entry["flavor"] not in {"standard", "dev"}:
        raise PromotionError(f"{key}: unknown flavor {entry['flavor']!r}")
    try:
        git_sha = str(entry["git_sha"])
        latest = as_bool(entry["latest"])
        dry_run = as_bool(entry["dry_run"])
    except (TypeError, ValueError) as error:
        raise PromotionError(f"{key}: invalid run metadata: {error}") from error

    expected = tags_module.tags(
        str(entry["version"]), entry["flavor"], str(entry["branch"]),
        git_sha, latest,
    )
    unique, aliases = expected[0], expected[1:]
    if entry.get("unique", unique) != unique:
        raise PromotionError(f"{key}: unique tag does not match scripts/tags.py")
    if entry["aliases"] != aliases:
        raise PromotionError(f"{key}: aliases do not match scripts/tags.py")

    for alias in aliases:
        if not alias_accepts_version(alias, str(entry["version"])):
            raise PromotionError(f"{key}: invalid alias {alias!r}")
        if entry["flavor"] == "dev" and alias == "latest":
            raise PromotionError(f"{key}: dev image must not own the latest alias")

    digest = str(entry.get("digest") or "")
    if digest:
        if not DIGEST_RE.fullmatch(digest):
            raise PromotionError(f"{key}: malformed digest {digest!r}")
    elif allow_fake:
        digest = fake_digest(entry)
    else:
        raise PromotionError(f"{key}: required digest is missing")

    return {
        **entry, "unique": unique, "aliases": aliases, "digest": digest,
        "latest": latest, "dry_run": dry_run,
    }


def read_entries(digests_dir: Path) -> list[dict]:
    paths = sorted(digests_dir.rglob("digest.json"))
    if not paths:
        raise PromotionError(f"no digest.json found under {digests_dir}")
    entries = []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise PromotionError(f"cannot read {path}: {error}") from error
        if not isinstance(data, dict):
            raise PromotionError(f"{path}: digest artifact must be a JSON object")
        entries.append(data)
    return entries


def read_expected(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PromotionError(f"cannot read expected matrix {path}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("include"), list):
        raise PromotionError("expected matrix must contain an 'include' array")
    if not data["include"]:
        raise PromotionError("expected matrix is empty")
    return data


def build_plan(
    entries: list[dict],
    expected: dict,
    *,
    allow_fake: bool = False,
    repository: str = REPOSITORY,
) -> tuple[list[dict], list[dict]]:
    """Return (alias -> digest plan, normalized entries) or raise PromotionError.

    This is the API-level guard: no caller can obtain a plan while any required
    digest is absent or ambiguous.
    """
    expected_by_key: dict[str, dict] = {}
    for item in expected["include"]:
        if not isinstance(item, dict) or not item.get("key"):
            raise PromotionError("expected matrix entry has no key")
        key = str(item["key"])
        if key in expected_by_key:
            raise PromotionError(f"duplicate key in expected matrix: {key}")
        expected_by_key[key] = item

    seen: set[str] = set()
    normalized: list[dict] = []
    for raw in entries:
        key = str(raw.get("key", "<unknown>"))
        if key not in expected_by_key:
            raise PromotionError(f"unexpected digest artifact: {key}")
        if key in seen:
            raise PromotionError(f"duplicate digest artifact: {key}")
        seen.add(key)

        wanted = expected_by_key[key]
        for field in ("version", "branch", "flavor", "git_sha", "latest"):
            if raw.get(field) != wanted.get(field):
                raise PromotionError(f"{key}: {field} does not match the expected matrix")
        normalized.append(validate_entry(raw, allow_fake=allow_fake, repository=repository))

    missing = sorted(set(expected_by_key) - seen)
    if missing:
        raise PromotionError(
            "missing digest artifacts: " + ", ".join(missing)
            + "; full reruns are required, re-run all jobs (not just failures) "
            + "so prepare and every build share the current attempt"
        )

    # A partial re-run can leave successful artifacts from an earlier revision
    # alongside fresh ones. Never promote such a mixture: the immutable tags
    # would describe more than one revision of the same workflow run.
    revisions = {entry["git_sha"] for entry in normalized}
    if len(revisions) != 1:
        raise PromotionError(f"mixed git revisions across digest artifacts: {sorted(revisions)}")

    # One digest must not be claimed by two matrix keys. Otherwise the same
    # tested image could be promoted under two unrelated aliases, hiding a
    # build that never produced the bytes it claims.
    digest_owners: dict[str, str] = {}
    for entry in normalized:
        digest = entry["digest"]
        previous = digest_owners.setdefault(digest, entry["key"])
        if previous != entry["key"]:
            raise PromotionError(
                f"digest {digest} claimed by both {previous} and {entry['key']}"
            )

    # Each product package is promoted separately, so a plan may contain only
    # one flavor. Completeness of the artifact set is enforced by the workflow
    # before this point; here every entry must belong to the requested product.
    if not normalized:
        raise PromotionError("expected matrix must contain at least one entry")
    standard = [entry for entry in normalized if entry["flavor"] == "standard"]
    winner = (
        max(standard, key=lambda entry: version_key(str(entry["version"])))
        if standard else None
    )

    alias_to_digest: dict[str, str] = {}
    latest_owners: list[str] = []
    for entry in normalized:
        for alias in entry["aliases"]:
            # `latest` and the single-number major alias are singletons. Only
            # the newest standard release may claim them; older releases keep
            # their exact-version and branch aliases.
            if alias == "latest" or MAJOR_ALIAS_RE.fullmatch(alias):
                if winner is None or entry["key"] != winner["key"]:
                    continue
                if alias == "latest":
                    latest_owners.append(entry["key"])
            previous = alias_to_digest.get(alias)
            if previous is not None and previous != entry["digest"]:
                raise PromotionError(f"conflicting digests for alias {alias}")
            alias_to_digest[alias] = entry["digest"]

    if winner is None:
        if latest_owners or "latest" in alias_to_digest:
            raise PromotionError("latest alias must not exist without a standard release")
    else:
        if latest_owners != [winner["key"]]:
            raise PromotionError(
                "latest alias must be owned by exactly the newest standard release "
                f"({winner['key']}); found {latest_owners}"
            )
        if alias_to_digest.get("latest") != winner["digest"]:
            raise PromotionError("latest alias does not resolve to the newest standard digest")

    digest_entries = {entry["digest"]: entry for entry in normalized}
    plan = [
        {
            "alias": alias,
            "digest": alias_to_digest[alias],
            "version": digest_entries[alias_to_digest[alias]]["version"],
            "key": digest_entries[alias_to_digest[alias]]["key"],
        }
        for alias in sorted(alias_to_digest)
    ]
    return plan, normalized


def is_protected_alias(alias: str) -> bool:
    """Aliases whose advertised Postfix version must never regress in live mode."""
    return alias == "latest" or bool(MAJOR_ALIAS_RE.fullmatch(alias) or BRANCH_ALIAS_RE.fullmatch(alias))


def alias_accepts_version(alias: str, version: str) -> bool:
    """Check that an image version belongs under an explicit mutable alias."""
    version_key(version)
    if alias == "latest":
        return True
    if VERSION_RE.fullmatch(alias) or MUTABLE_DEV_ALIAS_RE.fullmatch(alias):
        return alias.removesuffix("-dev") == version
    if MAJOR_ALIAS_RE.fullmatch(alias):
        return alias == str(int(alias)) and version.split(".")[0] == alias
    if BRANCH_ALIAS_RE.fullmatch(alias):
        parts = alias.split(".")
        return all(part == str(int(part)) for part in parts) and ".".join(version.split(".")[:2]) == alias
    return False


def normalized_variant(architecture: str, variant: object) -> str | None:
    """Normalize default OCI variants shared by manifest and config output."""
    if variant is None:
        return None
    if not isinstance(variant, str) or not variant or "/" in variant:
        raise PromotionError(f"registry manifest has an invalid platform variant: {variant!r}")
    if (architecture, variant) in {("arm64", "v8"), ("amd64", "v1")}:
        return None
    return variant


def platform_key(platform: object) -> str:
    if not isinstance(platform, dict):
        raise PromotionError("registry manifest platform is missing")
    os_name, architecture = platform.get("os"), platform.get("architecture")
    if not all(
        isinstance(value, str) and value and value != "unknown" and "/" not in value
        for value in (os_name, architecture)
    ):
        raise PromotionError(f"registry manifest has an unknown platform: {platform!r}")
    variant = normalized_variant(architecture, platform.get("variant"))
    return f"{os_name}/{architecture}" + (f"/{variant}" if variant else "")


def normalize_image_platforms(image: dict, alias: str) -> dict[str, object]:
    """Normalize Buildx's platform-keyed image map and reject collisions."""
    normalized: dict[str, object] = {}
    for raw_key, config in image.items():
        if not isinstance(raw_key, str):
            raise PromotionError(f"{alias}: registry image platform key is malformed")
        parts = raw_key.split("/")
        if len(parts) not in {2, 3}:
            raise PromotionError(f"{alias}: registry image platform key is malformed: {raw_key!r}")
        key = platform_key({
            "os": parts[0], "architecture": parts[1],
            "variant": parts[2] if len(parts) == 3 else None,
        })
        if key in normalized:
            raise PromotionError(f"{alias}: ambiguous duplicate registry platform {key}")
        normalized[key] = config
    return normalized


def parse_registry_inspection(alias: str, payload: object) -> dict:
    """Validate one imagetools inspection and return its unambiguous version."""
    if not isinstance(payload, dict):
        raise PromotionError(f"{alias}: registry inspection is not a JSON object")
    manifest = payload.get("manifest")
    image = payload.get("image")
    if not isinstance(manifest, dict) or not isinstance(image, dict):
        raise PromotionError(f"{alias}: registry inspection has no manifest/image data")
    digest = manifest.get("digest")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise PromotionError(f"{alias}: registry inspection has no valid manifest digest")

    expected_platforms: set[str] | None = None
    if "manifests" in manifest:
        descriptors = manifest["manifests"]
        if not isinstance(descriptors, list):
            raise PromotionError(f"{alias}: registry index manifests are malformed")
        expected_platforms = set()
        for descriptor in descriptors:
            if not isinstance(descriptor, dict):
                raise PromotionError(f"{alias}: registry index descriptor is malformed")
            descriptor_digest = descriptor.get("digest")
            if not isinstance(descriptor_digest, str) or not DIGEST_RE.fullmatch(descriptor_digest):
                raise PromotionError(f"{alias}: registry index descriptor has no valid digest")
            annotations = descriptor.get("annotations")
            if annotations is not None and not isinstance(annotations, dict):
                raise PromotionError(f"{alias}: registry index descriptor annotations are malformed")
            if isinstance(annotations, dict) and annotations.get("vnd.docker.reference.type") == "attestation-manifest":
                continue
            key = platform_key(descriptor.get("platform"))
            if key in expected_platforms:
                raise PromotionError(f"{alias}: ambiguous duplicate registry platform {key}")
            expected_platforms.add(key)
        if not expected_platforms:
            raise PromotionError(f"{alias}: registry index contains no image platforms")
        # Buildx emits a platform-keyed map for multi-platform images, but a
        # bare image config for a single-platform index with attestations.
        if len(expected_platforms) == 1 and isinstance(image.get("config"), dict):
            key = platform_key(image)
            if key != next(iter(expected_platforms)):
                raise PromotionError(
                    f"{alias}: registry platform mismatch: index={sorted(expected_platforms)} "
                    f"config={key}"
                )
            configs = {key: image}
        else:
            image_platforms = normalize_image_platforms(image, alias)
            if set(image_platforms) != expected_platforms:
                raise PromotionError(
                    f"{alias}: registry platform mismatch: index={sorted(expected_platforms)} "
                    f"configs={sorted(image_platforms)}"
                )
            configs = image_platforms
    else:
        configs = {platform_key(image): image}

    versions: set[str] = set()
    for key, config in configs.items():
        if not isinstance(config, dict) or not isinstance(config.get("config"), dict):
            raise PromotionError(f"{alias}: missing image config for {key}")
        if platform_key(config) != key:
            raise PromotionError(f"{alias}: image config does not match registry platform {key}")
        labels = config["config"].get("Labels") or {}
        if not isinstance(labels, dict):
            raise PromotionError(f"{alias}: malformed image labels for {key}")
        version = labels.get("org.opencontainers.image.version")
        if not isinstance(version, str) or not version:
            raise PromotionError(f"{alias}: missing OCI Postfix version label for {key}")
        version_key(version)
        versions.add(version)
    if len(versions) != 1:
        raise PromotionError(f"{alias}: ambiguous registry versions across platforms: {sorted(versions)}")
    return {"alias": alias, "digest": digest, "version": versions.pop(), "platforms": sorted(configs)}


def run_imagetools(reference: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", "--format", "{{json .}}", reference],
        capture_output=True, text=True, timeout=120,
    )


def _inspect_registry(reference: str, label: str) -> dict | None:
    """Inspect a full reference; transport/auth failures are never absence."""
    try:
        result = run_imagetools(reference)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PromotionError(f"{label}: cannot inspect registry state: {error}") from error
    output = (result.stderr or result.stdout).strip()
    if result.returncode:
        last_line = output.splitlines()[-1] if output else ""
        if re.search(r"(?:^|:\s)(?:not found|manifest unknown|name unknown)\s*$", last_line, re.IGNORECASE):
            return None
        raise PromotionError(f"{label}: cannot inspect registry state: {output or 'imagetools failed'}")
    try:
        payload = json.loads(result.stdout)
    except ValueError as error:
        raise PromotionError(f"{label}: cannot parse registry inspection: {error}") from error
    return parse_registry_inspection(label, payload)


def inspect_registry_reference(repository: str, reference: str, *, label: str | None = None) -> dict | None:
    """Inspect a digest reference; only a definitive registry 'not found' means absence."""
    return _inspect_registry(f"{repository}@{reference}", label or reference)


def inspect_registry_alias(repository: str, alias: str) -> dict | None:
    return _inspect_registry(f"{repository}:{alias}", alias)


def read_registry_state(repository: str, aliases: set[str], *, inspector=None) -> dict[str, dict | None]:
    """Read every requested alias; a missing key or failed read is never absence."""
    inspector = inspector or inspect_registry_alias
    return {alias: inspector(repository, alias) for alias in sorted(aliases)}


def validate_registry_entry(alias: str, state: object) -> dict:
    if not isinstance(state, dict):
        raise PromotionError(f"{alias}: malformed registry state")
    digest, version, platforms = state.get("digest"), state.get("version"), state.get("platforms")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise PromotionError(f"{alias}: registry state has no valid digest")
    if not isinstance(version, str):
        raise PromotionError(f"{alias}: registry state has no version")
    version_key(version)
    if not alias_accepts_version(alias, version):
        raise PromotionError(f"{alias}: registry advertises incompatible version {version}")
    if not isinstance(platforms, list) or not platforms or not all(isinstance(item, str) and item for item in platforms):
        raise PromotionError(f"{alias}: registry state has no unambiguous platforms")
    if len(platforms) != len(set(platforms)):
        raise PromotionError(f"{alias}: registry state has duplicate platforms")
    return {"alias": alias, "digest": digest, "version": version, "platforms": sorted(platforms)}


def preflight_monotonicity(plan: list[dict], registry_state: dict) -> list[dict]:
    """Reject backward protected aliases before the caller can emit a command."""
    checks = []
    for item in plan:
        if not isinstance(item, dict) or not isinstance(item.get("alias"), str):
            raise PromotionError("promotion plan contains a malformed alias entry")
        alias = item["alias"]
        if not is_protected_alias(alias):
            continue
        candidate = item.get("version")
        if not alias_accepts_version(alias, candidate):
            raise PromotionError(f"{alias}: candidate version {candidate} is incompatible with the alias")
        if alias not in registry_state:
            raise PromotionError(f"{alias}: missing registry state")
        current = registry_state[alias]
        if current is None:
            checks.append({
                "alias": alias, "candidate_version": candidate,
                "current_version": None, "current_digest": None, "result": "create",
            })
            continue
        current = validate_registry_entry(alias, current)
        if version_key(candidate) < version_key(current["version"]):
            raise PromotionError(
                f"{alias}: refusing backward promotion {current['version']} -> {candidate}; "
                "use the explicit approved rollback operation instead"
            )
        checks.append({
            "alias": alias,
            "candidate_version": candidate,
            "current_version": current["version"],
            "current_digest": current["digest"],
            "result": "non-backward",
        })
    return checks


def parse_rollback_aliases(value: str) -> list[str]:
    aliases = [alias.strip() for alias in value.split(",")]
    if not aliases or any(not alias for alias in aliases):
        raise PromotionError("rollback requires a non-empty comma-separated alias list")
    if len(aliases) != len(set(aliases)):
        raise PromotionError("rollback alias list contains duplicates")
    for alias in aliases:
        if not (alias == "latest" or VERSION_RE.fullmatch(alias) or MUTABLE_DEV_ALIAS_RE.fullmatch(alias)
                or MAJOR_ALIAS_RE.fullmatch(alias) or BRANCH_ALIAS_RE.fullmatch(alias)):
            raise PromotionError(f"rollback alias is not an allowed mutable alias: {alias!r}")
    return sorted(aliases)


def build_rollback_plan(target_digest: str, aliases: list[str], approval: str, target: dict | None, registry_state: dict) -> tuple[list[dict], dict]:
    """Plan an intentional rollback without weakening normal monotonicity."""
    if approval != ROLLBACK_APPROVAL:
        raise PromotionError(f"rollback requires the explicit approval {ROLLBACK_APPROVAL!r}")
    if not DIGEST_RE.fullmatch(target_digest):
        raise PromotionError("rollback requires a valid sha256 target digest")
    if not aliases or len(aliases) != len(set(aliases)):
        raise PromotionError("rollback requires explicit, unique aliases")
    if target is None:
        raise PromotionError("rollback target digest is missing from the registry")
    target = validate_registry_entry("latest", target)
    if target["digest"] != target_digest:
        raise PromotionError("rollback target digest does not match the inspected registry digest")

    plan = []
    for alias in aliases:
        if not alias_accepts_version(alias, target["version"]):
            raise PromotionError(f"rollback target version {target['version']} is incompatible with alias {alias}")
        if alias not in registry_state:
            raise PromotionError(f"{alias}: missing registry state for rollback")
        current = registry_state[alias]
        if current is None:
            raise PromotionError(f"{alias}: cannot roll back an alias that is not currently advertised")
        current = validate_registry_entry(alias, current)
        if version_key(target["version"]) > version_key(current["version"]):
            raise PromotionError(
                f"{alias}: rollback target {target['version']} is newer than advertised "
                f"{current['version']}; use normal promotion instead"
            )
        plan.append({
            "alias": alias,
            "digest": target_digest,
            "version": target["version"],
            "current_digest": current["digest"],
            "current_version": current["version"],
        })
    return plan, target


def commands(plan: list[dict], repository: str) -> list[list[str]]:
    """Source every alias from an already-pushed digest, never from a tag."""
    return [
        [
            "docker", "buildx", "imagetools", "create",
            "--tag", f"{repository}:{item['alias']}",
            f"{repository}@{item['digest']}",
        ]
        for item in plan
    ]


def verify_alias_unchanged(repository: str, item: dict, inspector) -> None:
    """Recheck a preflighted alias immediately before its mutation."""
    if "current_digest" not in item:
        return
    alias = item["alias"]
    expected = item["current_digest"]
    current = inspector(repository, alias)
    if current is None:
        if expected is not None:
            raise AliasMutationError(alias, f"{alias}: registry alias disappeared after preflight")
        return
    current = validate_registry_entry(alias, current)
    if expected is None:
        raise AliasMutationError(
            alias, f"{alias}: registry alias appeared after preflight ({current['digest']})",
        )
    if current["digest"] != expected:
        raise AliasMutationError(
            alias,
            f"{alias}: registry alias changed after preflight "
            f"({expected} -> {current['digest']}); re-run preflight",
        )


def promote(
    plan: list[dict], repository: str, *, dry_run: bool,
    on_attempt=None, on_applied=None, inspector=None, verify_state: bool = True,
) -> None:
    inspector = inspector or inspect_registry_alias
    cmds = commands(plan, repository)
    if dry_run:
        # Keep stdout as a single JSON report; the human-readable preview goes
        # to stderr so callers can parse the plan without extra filtering.
        for cmd in cmds:
            print("DRY-RUN " + shlex.join(cmd), file=sys.stderr)
        return
    for item, cmd in zip(plan, cmds):
        alias = item["alias"]
        if on_attempt is not None:
            on_attempt(item)
        if verify_state:
            try:
                verify_alias_unchanged(repository, item, inspector)
            except AliasMutationError:
                raise
            except PromotionError as error:
                raise AliasMutationError(alias, f"{alias}: cannot recheck registry state: {error}") from error
        try:
            subprocess.run(cmd, check=True, timeout=MUTATION_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as error:
            raise AliasMutationError(
                alias, f"alias mutation timed out for {alias}; inspect the registry before retrying",
                uncertain=True,
            ) from error
        except subprocess.CalledProcessError as error:
            raise AliasMutationError(
                alias, f"alias mutation failed for {alias}: {error}", uncertain=True,
            ) from error
        except OSError as error:
            raise AliasMutationError(alias, f"alias mutation could not start for {alias}: {error}") from error
        if on_applied is not None:
            on_applied(item)


def write_record(path: Path, record: dict) -> None:
    """Atomically persist an audit record before any live command is executed."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as error:
        raise PromotionError(f"cannot write audit record {path}: {error}") from error
    finally:
        temporary.unlink(missing_ok=True)


def recovery_details(
    plan: list[dict], repository: str, applied_aliases: list[str], remaining_aliases: list[str],
    *, failed_alias: str | None = None, uncertain_aliases: list[str] | None = None,
) -> dict:
    """Persist explicit retry and compensation commands for partial mutations."""
    by_alias = {item["alias"]: item for item in plan}
    retry_plan = [
        {"alias": alias, "digest": by_alias[alias]["digest"], "command": shlex.join(commands([by_alias[alias]], repository)[0])}
        for alias in remaining_aliases
    ]
    restore_plan = []
    manual_delete_required = []
    manual_inspect_required = []
    for alias in applied_aliases:
        item = by_alias[alias]
        if "current_digest" not in item:
            manual_inspect_required.append(alias)
        elif item["current_digest"] is None:
            manual_delete_required.append(alias)
        else:
            restore = {**item, "digest": item["current_digest"]}
            restore_plan.append({
                "alias": alias, "digest": item["current_digest"],
                "command": shlex.join(commands([restore], repository)[0]),
            })
    uncertain_aliases = sorted(set(uncertain_aliases or []))
    inspect_first = sorted(set(uncertain_aliases + ([failed_alias] if failed_alias else [])))
    guidance = [
        "Do not retry blindly: inspect failed or uncertain aliases and re-run preflight first.",
        "Use retry_plan to finish aliases that have not been confirmed applied.",
        "Use restore_plan to compensate applied aliases to their preflight digests.",
    ]
    if manual_delete_required:
        guidance.append("Aliases in manual_delete_required were absent before this run; delete them manually if compensation is required.")
    if manual_inspect_required:
        guidance.append("Aliases in manual_inspect_required had no preflight digest; inspect them or re-run the publish workflow to recover.")
    return {
        "inspect_first": inspect_first,
        "retry_plan": retry_plan,
        "restore_plan": restore_plan,
        "manual_delete_required": manual_delete_required,
        "manual_inspect_required": manual_inspect_required,
        "guidance": guidance,
    }


def execute_with_record(
    plan: list[dict], repository: str, record: dict, record_path: Path | None, *, dry_run: bool,
) -> None:
    applied: list[str] = []
    remaining = [item["alias"] for item in plan]
    record.update({
        "status": "dry-run" if dry_run else "planned",
        "applied_aliases": applied,
        "remaining_aliases": remaining,
        "current_alias": None,
        "failed_alias": None,
        "uncertain_aliases": [],
    })
    record["recovery"] = recovery_details(plan, repository, applied, remaining)
    if record_path is not None:
        write_record(record_path, record)
    if dry_run:
        promote(plan, repository, dry_run=True)
        return

    def persist() -> None:
        record["recovery"] = recovery_details(
            plan, repository, applied, remaining,
            failed_alias=record["failed_alias"], uncertain_aliases=record["uncertain_aliases"],
        )
        if record_path is not None:
            write_record(record_path, record)

    def on_attempt(item: dict) -> None:
        record["current_alias"] = item["alias"]
        persist()

    def on_applied(item: dict) -> None:
        alias = item["alias"]
        if alias not in applied:
            applied.append(alias)
        if alias in remaining:
            remaining.remove(alias)
        record["current_alias"] = None
        persist()

    try:
        promote(
            plan, repository, dry_run=False,
            on_attempt=on_attempt, on_applied=on_applied,
        )
    except AliasMutationError as error:
        record["status"] = "failed"
        record["failed_alias"] = error.alias
        record["current_alias"] = None
        if error.uncertain:
            record["uncertain_aliases"] = sorted(set(record["uncertain_aliases"] + [error.alias]))
        persist()
        raise
    except PromotionError:
        record["status"] = "failed"
        record["current_alias"] = None
        persist()
        raise
    record["status"] = "completed"
    persist()


def audit_context() -> dict:
    """Attach non-secret CI identity to durable promotion/rollback records."""
    return {
        key: os.environ.get(env)
        for key, env in (
            ("run_id", "GITHUB_RUN_ID"),
            ("run_attempt", "GITHUB_RUN_ATTEMPT"),
            ("commit", "GITHUB_SHA"),
            ("actor", "GITHUB_ACTOR"),
            ("workflow", "GITHUB_WORKFLOW"),
        )
        if os.environ.get(env)
    }


# ---------------------------------------------------------------------------
# Unit tests. Fake digests keep these fully offline and deterministic.
# ---------------------------------------------------------------------------

TEST_RELEASES = (
    ("3.11.8", "3.11"),
    ("3.10.15", "3.10"),
    ("3.9.16", "3.9"),
    ("3.8.22", "3.8"),
)


def sample_matrix() -> dict:
    include = []
    for version, branch in TEST_RELEASES:
        for flavor in ("standard", "dev"):
            include.append({
                "version": version,
                "branch": branch,
                "flavor": flavor,
                "sha256": "0" * 64,
                "target": "runtime" if flavor == "standard" else "dev",
                "latest": flavor == "standard" and version == "3.11.8",
                "key": f"{flavor}-{version}",
                "git_sha": "a" * 40,
                "repository": REPOSITORY,
            })
    return {"include": include}


def sample_entries(matrix: dict | None = None) -> list[dict]:
    matrix = matrix or sample_matrix()
    return [
        make_entry(
            item["version"], item["flavor"], item["branch"],
            item["git_sha"], item["latest"],
            digest=fake_digest(item), dry_run=True,
        )
        for item in matrix["include"]
    ]


def expect_error(label: str, action) -> None:
    try:
        action()
    except PromotionError:
        return
    raise AssertionError(f"expected PromotionError: {label}")


def sample_registry_state(plan: list[dict]) -> dict:
    return {
        item["alias"]: {
            "alias": item["alias"],
            "digest": "sha256:" + hashlib.sha256(item["alias"].encode()).hexdigest(),
            "version": item["version"],
            "platforms": ["linux/amd64"],
        }
        for item in plan if is_protected_alias(item["alias"])
    }


def sample_inspection(version: str, digest: str = "sha256:" + "d" * 64) -> dict:
    return {
        "manifest": {"digest": digest},
        "image": {
            "os": "linux",
            "architecture": "amd64",
            "config": {"Labels": {"org.opencontainers.image.version": version}},
        },
    }


def self_test() -> None:
    matrix = sample_matrix()
    entries = sample_entries(matrix)

    plan, normalized = build_plan(entries, matrix, repository=REPOSITORY)
    aliases = {item["alias"]: item["digest"] for item in plan}
    # 10 standard aliases (4 versions + 4 branches + major + latest) and
    # 4 dev version aliases; dev run-scoped tags are immutable, not promoted.
    assert len(plan) == 14, (len(plan), sorted(aliases))
    assert "3.11.8" in aliases and "3.8.22" in aliases
    assert "3.11" in aliases and "3.8" in aliases
    assert "3" in aliases and "latest" in aliases
    assert "3.11.8-dev" in aliases and "3.8.22-dev" in aliases
    assert "dev" not in aliases and "3.11-dev" not in aliases
    assert not any(item["alias"] == tags_module.build_tag("3.11.8", "standard", "3.11", "a" * 40) for item in plan)
    assert len(normalized) == 8
    # Each product package is promoted on its own, so a single-flavor plan is valid.
    for flavor in ("standard", "dev"):
        product = {
            "include": [item for item in sample_matrix()["include"] if item["flavor"] == flavor]
        }
        product_plan, product_entries = build_plan(
            sample_entries(product), product, repository=REPOSITORY
        )
        assert product_entries and all(entry["flavor"] == flavor for entry in product_entries)
        product_aliases = {item["alias"] for item in product_plan}
        assert ("latest" in product_aliases) is (flavor == "standard"), product_aliases
    newest = next(entry for entry in normalized if entry["key"] == "standard-3.11.8")
    assert aliases["3"] == newest["digest"] == aliases["latest"]
    assert all(DIGEST_RE.fullmatch(item["digest"]) for item in plan)

    # A missing digest must abort even when other entries are complete.
    incomplete = sample_entries(matrix)
    incomplete[0]["digest"] = ""
    expect_error(
        "missing digest",
        lambda: build_plan(incomplete, matrix, repository=REPOSITORY),
    )

    # A malformed digest is never accepted in live mode.
    malformed = sample_entries(matrix)
    malformed[2]["digest"] = "sha256:nope"
    expect_error(
        "malformed digest",
        lambda: build_plan(malformed, matrix, repository=REPOSITORY),
    )

    # Tag names must match tags.py; a hand-written `dev` alias is rejected.
    bad_alias = sample_entries(matrix)
    dev_entry = next(entry for entry in bad_alias if entry["flavor"] == "dev")
    dev_entry["aliases"] = ["3.11.8-dev", "dev"]
    expect_error(
        "non-SemVer dev alias",
        lambda: build_plan(bad_alias, matrix, repository=REPOSITORY),
    )

    standard_alias = sample_entries(matrix)
    standard_alias[0]["aliases"] = ["3.11.8", "latest"]
    expect_error(
        "tampered standard alias",
        lambda: build_plan(standard_alias, matrix, repository=REPOSITORY),
    )

    wrong_repo = sample_entries(matrix)
    wrong_repo[1]["repository"] = "ghcr.io/attacker/docker-postfix"
    expect_error(
        "wrong repository",
        lambda: build_plan(wrong_repo, matrix, repository=REPOSITORY),
    )

    expect_error(
        "missing matrix entry",
        lambda: build_plan(sample_entries(matrix)[:-1], matrix, repository=REPOSITORY),
    )

    extra = sample_entries(matrix) + [
        make_entry("3.11.8", "dev", "3.11", "a" * 40, False, digest=fake_digest({"version": "x"}))
    ]
    expect_error(
        "duplicate artifact",
        lambda: build_plan(extra, matrix, repository=REPOSITORY),
    )

    # The same digest may not back two different matrix keys.
    shared = sample_entries(matrix)
    shared[1]["digest"] = shared[0]["digest"]
    expect_error(
        "digest shared by two keys",
        lambda: build_plan(shared, matrix, repository=REPOSITORY),
    )

    # A partial re-run can mix artifacts from two attempts. Even when each
    # artifact matches its (stale) expected entry, promotion must refuse.
    mixed_matrix = sample_matrix()
    next(
        item for item in mixed_matrix["include"]
        if item["key"] == "standard-3.11.8"
    )["git_sha"] = "b" * 40
    expect_error(
        "mixed run attempts",
        lambda: build_plan(
            sample_entries(mixed_matrix), mixed_matrix, repository=REPOSITORY
        ),
    )

    unexpected = sample_entries(matrix)
    unexpected[0]["key"] = "standard-9.9.9"
    expect_error(
        "unexpected artifact",
        lambda: build_plan(unexpected, matrix, repository=REPOSITORY),
    )

    drifted = sample_entries(matrix)
    drifted[0]["digest"] = "sha256:" + "b" * 64
    drifted[0]["aliases"] = ["3.11.8-drifted", "3.11.8", "3.11", "3"]
    expect_error(
        "alias drift",
        lambda: build_plan(drifted, matrix, repository=REPOSITORY),
    )

    # `latest` must belong to the newest standard release, not just any entry.
    flipped = sample_matrix()
    for item in flipped["include"]:
        item["latest"] = item["key"] == "standard-3.10.15"
    expect_error(
        "stale latest owner",
        lambda: build_plan(sample_entries(flipped), flipped, repository=REPOSITORY),
    )

    # Fake digests are only for dry runs; real promotion needs real digests.
    blank = sample_entries(matrix)
    for item in blank:
        item["digest"] = ""
    plan_fake, _ = build_plan(blank, matrix, allow_fake=True, repository=REPOSITORY)
    assert len(plan_fake) == 14
    expect_error(
        "fake digest in live mode",
        lambda: build_plan(blank, matrix, repository=REPOSITORY),
    )

    # Registry monotonicity covers latest, major and every branch alias. Equal
    # versions may be rebuilt, but no protected alias may advertise an older
    # version after promotion. Confirmed absence is safe only for initial creation.
    registry = sample_registry_state(plan)
    checks = preflight_monotonicity(plan, registry)
    assert len(checks) == 6 and all(item["result"] == "non-backward" for item in checks)
    for alias in ("latest", "3", "3.11"):
        backward = {key: dict(value) if value is not None else None for key, value in registry.items()}
        backward[alias]["version"] = "3.11.9"
        expect_error(
            f"backward {alias}",
            lambda alias=alias, backward=backward: preflight_monotonicity(plan, backward),
        )
    older = {key: dict(value) if value is not None else None for key, value in registry.items()}
    for alias in ("latest", "3", "3.11"):
        older[alias]["version"] = "3.11.7"
    assert all(item["result"] == "non-backward" for item in preflight_monotonicity(plan, older))
    absent = {key: None for key in registry}
    assert all(item["result"] == "create" for item in preflight_monotonicity(plan, absent))
    missing_state = dict(registry)
    missing_state.pop("latest")
    expect_error("missing registry state", lambda: preflight_monotonicity(plan, missing_state))
    incompatible = {key: dict(value) if value is not None else None for key, value in registry.items()}
    incompatible["3.11"]["version"] = "3.10.99"
    expect_error("incompatible registry alias", lambda: preflight_monotonicity(plan, incompatible))

    # Registry parsing fails closed on missing labels, malformed versions,
    # disagreeing platforms, duplicate platforms, and incomplete inspections.
    parsed = parse_registry_inspection("latest", sample_inspection("3.11.8"))
    assert parsed["version"] == "3.11.8" and parsed["platforms"] == ["linux/amd64"]

    # Buildx emits a bare image config (not a platform-keyed map) when an OCI
    # index contains one real platform plus an attestation manifest.
    single_attested = {
        "manifest": {
            "digest": "sha256:" + "d" * 64,
            "manifests": [
                {"digest": "sha256:" + "1" * 64, "platform": {"os": "linux", "architecture": "amd64"}},
                {
                    "digest": "sha256:" + "2" * 64,
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
                },
            ],
        },
        "image": {
            "os": "linux", "architecture": "amd64",
            "config": {"Labels": {"org.opencontainers.image.version": "3.11.8"}},
        },
    }
    attested = parse_registry_inspection("latest", single_attested)
    assert attested["version"] == "3.11.8" and attested["platforms"] == ["linux/amd64"]

    # Default variants may be present in the index but omitted from Buildx's
    # image map/config; normalize both representations before comparison.
    variant_index = {
        "manifest": {
            "digest": "sha256:" + "d" * 64,
            "manifests": [{
                "digest": "sha256:" + "e" * 64,
                "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"},
            }],
        },
        "image": {
            "linux/arm64": {
                "os": "linux", "architecture": "arm64",
                "config": {"Labels": {"org.opencontainers.image.version": "3.11.8"}},
            },
        },
    }
    variant = parse_registry_inspection("3", variant_index)
    assert variant["platforms"] == ["linux/arm64"]
    expect_error("normalized duplicate platform", lambda: normalize_image_platforms({
        "linux/arm64": {}, "linux/arm64/v8": {},
    }, "3"))

    no_label = sample_inspection("3.11.8")
    no_label["image"]["config"]["Labels"] = {}
    expect_error("missing OCI version label", lambda: parse_registry_inspection("latest", no_label))
    expect_error("malformed registry version", lambda: parse_registry_inspection("latest", sample_inspection("3.11")))
    no_digest = sample_inspection("3.11.8")
    no_digest["manifest"] = {}
    expect_error("missing registry digest", lambda: parse_registry_inspection("latest", no_digest))

    def multi_inspection(versions: dict[str, str], duplicate: bool = False) -> dict:
        descriptors = [
            {"platform": {"os": "linux", "architecture": architecture}, "digest": "sha256:" + "e" * 64}
            for architecture in versions
        ]
        if duplicate:
            descriptors.append(dict(descriptors[0]))
        return {
            "manifest": {"digest": "sha256:" + "d" * 64, "manifests": descriptors},
            "image": {
                f"linux/{architecture}": {
                    "os": "linux", "architecture": architecture,
                    "config": {"Labels": {"org.opencontainers.image.version": version}},
                }
                for architecture, version in versions.items()
            },
        }

    multi = parse_registry_inspection("3", multi_inspection({"amd64": "3.11.8", "arm64": "3.11.8"}))
    assert multi["platforms"] == ["linux/amd64", "linux/arm64"]
    expect_error(
        "ambiguous multi-platform versions",
        lambda: parse_registry_inspection("3", multi_inspection({"amd64": "3.11.8", "arm64": "3.11.9"})),
    )
    expect_error(
        "duplicate registry platform",
        lambda: parse_registry_inspection("3", multi_inspection({"amd64": "3.11.8"}, duplicate=True)),
    )
    expect_error("empty registry index", lambda: parse_registry_inspection("3", multi_inspection({})))
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr="ERROR: unauthorized")):
        expect_error("registry read failure", lambda: inspect_registry_alias(REPOSITORY, "latest"))
    with patch.object(
        subprocess, "run",
        return_value=subprocess.CompletedProcess([], 1, stderr=f"ERROR: {REPOSITORY}:latest: not found"),
    ):
        assert inspect_registry_alias(REPOSITORY, "latest") is None

    # Recheck protected state immediately before mutation. A changed digest must
    # prevent the command entirely, and timed-out mutations are marked uncertain.
    state_plan = [{
        "alias": "latest", "digest": "sha256:" + "f" * 64,
        "version": "3.11.8", "current_digest": "sha256:" + "a" * 64,
    }]
    changed = {
        "alias": "latest", "digest": "sha256:" + "b" * 64,
        "version": "3.11.9", "platforms": ["linux/amd64"],
    }
    with (
        patch.object(sys.modules[__name__], "inspect_registry_alias", return_value=changed),
        patch.object(subprocess, "run") as run,
    ):
        expect_error("registry changed after preflight", lambda: promote(state_plan, REPOSITORY, dry_run=False))
    run.assert_not_called()
    timeout_plan = [{**state_plan[0], "current_digest": None}]
    timeout_cmd = commands(timeout_plan, REPOSITORY)[0]
    with (
        patch.object(sys.modules[__name__], "inspect_registry_alias", return_value=None),
        patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(timeout_cmd, MUTATION_TIMEOUT_SECONDS)) as run,
    ):
        try:
            promote(timeout_plan, REPOSITORY, dry_run=False)
        except AliasMutationError as error:
            assert error.alias == "latest" and error.uncertain is True
        else:
            raise AssertionError("expected timed-out alias mutation")
    assert run.call_args.kwargs["timeout"] == MUTATION_TIMEOUT_SECONDS

    # Rollback is explicit and digest-bound. It may intentionally move backward,
    # but never without approval, an existing advertised alias, or a target whose
    # version belongs to that alias. Newer targets belong to normal promotion.
    rollback_digest = "sha256:" + "f" * 64
    target = parse_registry_inspection("rollback target", sample_inspection("3.10.15", rollback_digest))
    current = sample_registry_state(plan)
    current["latest"]["version"] = "3.11.8"
    current["3"]["version"] = "3.11.8"
    current["3.10"]["version"] = "3.10.16"
    current["3.10.15"] = {
        "alias": "3.10.15", "digest": "sha256:" + "a" * 64,
        "version": "3.10.15", "platforms": ["linux/amd64"],
    }
    rollback_aliases = ["3", "3.10", "3.10.15", "latest"]
    rollback_plan, rollback_target = build_rollback_plan(
        rollback_digest, rollback_aliases, ROLLBACK_APPROVAL, target, current,
    )
    assert len(rollback_plan) == 4 and all(item["digest"] == rollback_digest for item in rollback_plan)
    assert rollback_target["version"] == "3.10.15"
    expect_error("missing rollback approval", lambda: build_rollback_plan(
        rollback_digest, rollback_aliases, "", target, current,
    ))
    expect_error("missing rollback target", lambda: build_rollback_plan(
        rollback_digest, rollback_aliases, ROLLBACK_APPROVAL, None, current,
    ))
    expect_error("rollback target mismatch", lambda: build_rollback_plan(
        "sha256:" + "b" * 64, rollback_aliases, ROLLBACK_APPROVAL, target, current,
    ))
    expect_error("rollback alias mismatch", lambda: build_rollback_plan(
        rollback_digest, ["3.11"], ROLLBACK_APPROVAL, target, current,
    ))
    expect_error("rollback missing current alias", lambda: build_rollback_plan(
        rollback_digest, ["3.9"], ROLLBACK_APPROVAL, target, current,
    ))
    missing_current = dict(current)
    missing_current["latest"] = None
    expect_error("rollback absent current alias", lambda: build_rollback_plan(
        rollback_digest, ["latest"], ROLLBACK_APPROVAL, target, missing_current,
    ))
    newer_target = parse_registry_inspection("rollback target", sample_inspection("3.10.17", rollback_digest))
    expect_error("rollback target is newer", lambda: build_rollback_plan(
        rollback_digest, ["3.10"], ROLLBACK_APPROVAL, newer_target, current,
    ))
    expect_error("immutable rollback alias", lambda: parse_rollback_aliases(tags_module.build_tag("3.11.8", "standard", "3.11", "a" * 40)))
    expect_error("duplicate rollback alias", lambda: parse_rollback_aliases("latest,latest"))

    # Dry-run markers are mandatory and live promotion rejects marked artifacts.
    marked = make_entry("3.11.8", "dev", "3.11", "a" * 40, False, dry_run=True)
    assert validate_entry(marked, allow_fake=True, repository=REPOSITORY)["dry_run"] is True
    unmarked = dict(marked)
    unmarked.pop("dry_run")
    expect_error("missing dry-run marker", lambda: validate_entry(unmarked, allow_fake=True, repository=REPOSITORY))

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "digest.json"
        emitted = make_entry("3.11.8", "dev", "3.11", "a" * 40, False)
        path.write_text(json.dumps(emitted), encoding="utf-8")
        assert read_entries(Path(tmp))[0]["unique"] == emitted["unique"]
        assert read_entries(Path(tmp))[0]["aliases"] == ["3.11.8-dev"]

        # Exercise the real CLI boundary with fake digests: no registry read or
        # mutation is allowed, and the same marked artifacts are refused live.
        root = Path(tmp)
        expected_path = root / "matrix.json"
        expected_path.write_text(json.dumps(matrix), encoding="utf-8")
        digests_dir = root / "digests"
        for item in sample_entries(matrix):
            artifact_dir = digests_dir / item["key"]
            artifact_dir.mkdir(parents=True)
            (artifact_dir / "digest.json").write_text(json.dumps(item), encoding="utf-8")
        command = [
            sys.executable, str(Path(__file__).resolve()), "promote",
            "--digests-dir", str(digests_dir),
            "--expected-matrix", str(expected_path),
            "--repository", REPOSITORY,
        ]
        dry_record = root / "dry-record.json"
        result = subprocess.run(
            command + ["--dry-run", "--fake-digests", "--record", str(dry_record)],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["dry_run"] is True and len(report["plan"]) == 14
        assert json.loads(dry_record.read_text())["status"] == "dry-run"
        live = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert live.returncode == 1 and "dry-run artifact" in live.stderr, live.stderr
        fake_live = subprocess.run(command + ["--fake-digests"], capture_output=True, text=True, timeout=30)
        assert fake_live.returncode == 1 and "requires --dry-run" in fake_live.stderr

        # A live audit record must exist before the first mutation callback and
        # must retain the explicit rollback target digest on completion.
        audit_path = root / "rollback-record.json"
        audit = {"operation": "rollback", "target_digest": rollback_digest}

        def check_record_before_mutation(_plan, _repository, *, dry_run, **_kwargs):
            assert dry_run is False
            saved = json.loads(audit_path.read_text())
            assert saved["status"] == "planned" and saved["target_digest"] == rollback_digest

        with patch.object(sys.modules[__name__], "promote", side_effect=check_record_before_mutation):
            execute_with_record([], REPOSITORY, audit, audit_path, dry_run=False)
        assert json.loads(audit_path.read_text())["status"] == "completed"

        # A failure after one successful mutation must persist exactly what was
        # applied, what remains, and usable retry/compensation commands.
        partial_plan = [
            {
                "alias": alias, "digest": "sha256:" + "f" * 64,
                "version": "3.11.8", "current_digest": "sha256:" + char * 64,
            }
            for alias, char in (("latest", "a"), ("3", "b"), ("3.11", "c"))
        ]
        partial_record = {"operation": "promote", "repository": REPOSITORY}
        partial_path = root / "partial-record.json"
        current_by_alias = {item["alias"]: item for item in partial_plan}

        def current_state(_repository, alias):
            return {
                "alias": alias, "digest": current_by_alias[alias]["current_digest"],
                "version": "3.11.7", "platforms": ["linux/amd64"],
            }

        def fail_second(cmd, *, check, timeout):
            assert check is True and timeout == MUTATION_TIMEOUT_SECONDS
            if cmd[5] == f"{REPOSITORY}:3":
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with (
            patch.object(sys.modules[__name__], "inspect_registry_alias", side_effect=current_state),
            patch.object(subprocess, "run", side_effect=fail_second),
        ):
            expect_error(
                "partial alias mutation",
                lambda: execute_with_record(
                    partial_plan, REPOSITORY, partial_record, partial_path, dry_run=False,
                ),
            )
        saved = json.loads(partial_path.read_text())
        assert saved["status"] == "failed" and saved["failed_alias"] == "3"
        assert saved["applied_aliases"] == ["latest"]
        assert saved["remaining_aliases"] == ["3", "3.11"]
        assert saved["uncertain_aliases"] == ["3"]
        assert [item["alias"] for item in saved["recovery"]["retry_plan"]] == ["3", "3.11"]
        assert [item["alias"] for item in saved["recovery"]["restore_plan"]] == ["latest"]
        assert "sha256:" + "a" * 64 in saved["recovery"]["restore_plan"][0]["command"]
        created = recovery_details(
            [{"alias": "latest", "digest": "sha256:" + "f" * 64, "current_digest": None}],
            REPOSITORY, ["latest"], [],
        )
        assert created["manual_delete_required"] == ["latest"]

        # Exercise rollback argument parsing and CLI wiring without a registry.
        cli_record = root / "rollback-cli-record.json"
        argv = [
            "promote-tags.py", "rollback",
            "--repository", REPOSITORY,
            "--target-digest", rollback_digest,
            "--aliases", ",".join(rollback_aliases),
            "--approval", ROLLBACK_APPROVAL,
            "--record", str(cli_record),
        ]
        with (
            patch.object(sys, "argv", argv),
            patch.object(sys.modules[__name__], "inspect_registry_reference", return_value=target),
            patch.object(sys.modules[__name__], "read_registry_state", return_value=current),
            patch.object(sys.modules[__name__], "promote") as mutate,
            patch("builtins.print"),
        ):
            assert main() == 0
        mutate.assert_called_once()
        saved = json.loads(cli_record.read_text())
        assert saved["operation"] == "rollback" and saved["target_digest"] == rollback_digest
        assert saved["status"] == "completed" and len(saved["plan"]) == 4
        argv[argv.index(ROLLBACK_APPROVAL)] = ""
        with patch.object(sys, "argv", argv), patch.object(sys.modules[__name__], "inspect_registry_reference") as inspect:
            expect_error("CLI rollback approval", main)
        inspect.assert_not_called()

    with patch.object(subprocess, "run") as run, patch("builtins.print"):
        promote(plan, REPOSITORY, dry_run=True)
    run.assert_not_called()

    cmds = commands(plan, REPOSITORY)
    assert cmds[0][:4] == ["docker", "buildx", "imagetools", "create"]
    assert f"{REPOSITORY}:3" in cmds[0]
    print("promote-tags self-test passed (fake digests, 8 entries, 14 aliases)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    sub = parser.add_subparsers(dest="command")

    emit = sub.add_parser("emit", help="write one digest artifact")
    emit.add_argument("--version", required=True)
    emit.add_argument("--flavor", required=True)
    emit.add_argument("--branch", required=True)
    emit.add_argument("--git-sha", required=True)
    emit.add_argument("--latest", required=True)
    emit.add_argument("--digest", default="")
    emit.add_argument("--repository", default=REPOSITORY)
    emit.add_argument("--dry-run", action="store_true", help="mark the artifact as dry-run only")
    emit.add_argument("--output", required=True)

    plan_parser = sub.add_parser("promote", help="plan and execute alias promotion")
    plan_parser.add_argument("--digests-dir", required=True)
    plan_parser.add_argument("--expected-matrix", required=True)
    plan_parser.add_argument("--repository", default=REPOSITORY)
    plan_parser.add_argument("--dry-run", action="store_true")
    plan_parser.add_argument("--fake-digests", action="store_true")
    plan_parser.add_argument("--record", type=Path, help="write the audit record before registry mutations")

    rollback_parser = sub.add_parser("rollback", help="explicitly move existing aliases to an approved digest")
    rollback_parser.add_argument("--repository", default=REPOSITORY)
    rollback_parser.add_argument("--target-digest", required=True)
    rollback_parser.add_argument("--aliases", required=True, help="comma-separated existing mutable aliases")
    rollback_parser.add_argument(
        "--approval", default=os.environ.get("PROMOTE_ROLLBACK_APPROVAL", ""),
        help=f"explicit approval; must be {ROLLBACK_APPROVAL}",
    )
    rollback_parser.add_argument("--dry-run", action="store_true")
    rollback_parser.add_argument("--record", type=Path, help="required for live rollback audit records")

    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if args.command == "emit":
        entry = make_entry(
            args.version, args.flavor, args.branch, args.git_sha,
            as_bool(args.latest), digest=args.digest, repository=args.repository,
            dry_run=args.dry_run,
        )
        Path(args.output).write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
        return 0
    if args.command == "promote":
        if args.fake_digests and not args.dry_run:
            raise PromotionError("--fake-digests requires --dry-run")
        entries = read_entries(Path(args.digests_dir))
        expected = read_expected(Path(args.expected_matrix))
        plan, normalized = build_plan(
            entries, expected, allow_fake=args.fake_digests, repository=args.repository,
        )
        if not args.dry_run and any(item["dry_run"] for item in normalized):
            raise PromotionError("a dry-run artifact cannot be used for live promotion")
        registry_checks = []
        if not args.fake_digests:
            protected = {item["alias"] for item in plan if is_protected_alias(item["alias"])}
            registry_state = read_registry_state(args.repository, protected)
            registry_checks = preflight_monotonicity(plan, registry_state)
            checks_by_alias = {item["alias"]: item for item in registry_checks}
            for item in plan:
                check = checks_by_alias.get(item["alias"])
                if check is not None:
                    item["current_digest"] = check["current_digest"]
                    item["current_version"] = check["current_version"]
        record = {
            "schema_version": 2,
            "operation": "promote",
            "repository": args.repository,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "context": audit_context(),
            "dry_run": args.dry_run,
            "fake_digests": args.fake_digests,
            "entries": [
                {"key": item["key"], "unique": item["unique"], "digest": item["digest"]}
                for item in normalized
            ],
            "registry_preflight": registry_checks,
            "plan": plan,
            "status": "dry-run" if args.dry_run else "planned",
        }
        print(json.dumps(record, indent=2))
        execute_with_record(plan, args.repository, record, args.record, dry_run=args.dry_run)
        return 0
    if args.command == "rollback":
        if not args.dry_run and args.record is None:
            raise PromotionError("live rollback requires --record so the target digest is audited")
        if args.approval != ROLLBACK_APPROVAL:
            raise PromotionError(f"rollback requires the explicit approval {ROLLBACK_APPROVAL!r}")
        target_digest = args.target_digest
        if not DIGEST_RE.fullmatch(target_digest):
            raise PromotionError("rollback requires a valid sha256 target digest")
        aliases = parse_rollback_aliases(args.aliases)
        target = inspect_registry_reference(args.repository, target_digest, label="rollback target")
        registry_state = read_registry_state(args.repository, set(aliases))
        plan, target = build_rollback_plan(
            target_digest, aliases, args.approval, target, registry_state,
        )
        record = {
            "schema_version": 2,
            "operation": "rollback",
            "repository": args.repository,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "context": audit_context(),
            "dry_run": args.dry_run,
            "approval": args.approval,
            "target_digest": target_digest,
            "target_version": target["version"],
            "target_platforms": target["platforms"],
            "registry_preflight": [
                {
                    "alias": item["alias"],
                    "current_digest": item["current_digest"],
                    "current_version": item["current_version"],
                    "target_version": item["version"],
                    "target_digest": target_digest,
                }
                for item in plan
            ],
            "plan": plan,
            "status": "dry-run" if args.dry_run else "planned",
        }
        print(json.dumps(record, indent=2))
        execute_with_record(plan, args.repository, record, args.record, dry_run=args.dry_run)
        return 0
    parser.error("one of --self-test, emit, promote or rollback is required")
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PromotionError as error:
        print(f"promotion refused: {error}", file=sys.stderr)
        raise SystemExit(1)
