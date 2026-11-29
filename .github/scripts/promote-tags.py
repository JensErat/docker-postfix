#!/usr/bin/env python3
"""Promote mutable image aliases only after every matrix build succeeded.

Build jobs push immutable, run-scoped tags and emit one digest artifact each.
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
* a missing or conflicting digest aborts the whole plan before any command is
  emitted or executed.

Use `--self-test` for the unit tests and `--dry-run --fake-digests` for a full
plan without registry credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import tags as tags_module  # noqa: E402

REPOSITORY = "ghcr.io/jenserat/docker-postfix"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
MAJOR_ALIAS_RE = re.compile(r"^\d+$")
STANDARD_ALIAS_RE = re.compile(r"^(?:\d+\.\d+\.\d+|\d+\.\d+|\d+|latest)$")
DEV_ALIAS_RE = re.compile(r"^\d+\.\d+\.\d+-dev(?:\.\d+\.\d+)?$")


class PromotionError(ValueError):
    """Raised when a promotion plan cannot be produced safely."""


def version_key(version: str) -> tuple[int, ...]:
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
        for field in ("version", "flavor", "branch", "run_number", "run_attempt")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(seed).hexdigest()


def make_entry(
    version: str,
    flavor: str,
    branch: str,
    run_number: int,
    run_attempt: int,
    latest: bool,
    *,
    digest: str = "",
    repository: str = REPOSITORY,
    dry_run: bool = False,
) -> dict:
    """Build one digest artifact, deriving all tag names from scripts/tags.py."""
    all_tags = tags_module.tags(version, flavor, branch, run_number, run_attempt, latest)
    return {
        "repository": repository,
        "version": version,
        "branch": branch,
        "flavor": flavor,
        "key": f"{flavor}-{version}",
        "run_number": run_number,
        "run_attempt": run_attempt,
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
        "run_number", "run_attempt", "latest", "aliases",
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
        run_number = int(entry["run_number"])
        run_attempt = int(entry["run_attempt"])
        latest = as_bool(entry["latest"])
    except (TypeError, ValueError) as error:
        raise PromotionError(f"{key}: invalid run metadata: {error}") from error

    expected = tags_module.tags(
        str(entry["version"]), entry["flavor"], str(entry["branch"]),
        run_number, run_attempt, latest,
    )
    unique, aliases = expected[0], expected[1:]
    if entry.get("unique", unique) != unique:
        raise PromotionError(f"{key}: unique tag does not match scripts/tags.py")
    if entry["aliases"] != aliases:
        raise PromotionError(f"{key}: aliases do not match scripts/tags.py")

    for alias in aliases:
        if entry["flavor"] == "dev":
            if not DEV_ALIAS_RE.fullmatch(alias):
                raise PromotionError(f"{key}: non-SemVer dev alias {alias!r}")
        elif not STANDARD_ALIAS_RE.fullmatch(alias):
            raise PromotionError(f"{key}: invalid standard alias {alias!r}")

    digest = str(entry.get("digest") or "")
    if digest:
        if not DIGEST_RE.fullmatch(digest):
            raise PromotionError(f"{key}: malformed digest {digest!r}")
    elif allow_fake:
        digest = fake_digest(entry)
    else:
        raise PromotionError(f"{key}: required digest is missing")

    return {**entry, "unique": unique, "aliases": aliases, "digest": digest, "latest": latest}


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
        for field in ("version", "branch", "flavor", "run_number", "run_attempt", "latest"):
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

    # A partial re-run can leave successful artifacts from an earlier attempt
    # alongside fresh ones. Never promote such a mixture: the immutable tags
    # would describe more than one attempt of the same workflow run.
    attempts = {(int(entry["run_number"]), int(entry["run_attempt"])) for entry in normalized}
    if len(attempts) != 1:
        raise PromotionError(f"mixed run attempts across digest artifacts: {sorted(attempts)}")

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

    standard = [entry for entry in normalized if entry["flavor"] == "standard"]
    dev = [entry for entry in normalized if entry["flavor"] == "dev"]
    if not standard or not dev:
        raise PromotionError("expected matrix must contain both standard and dev entries")
    winner = max(standard, key=lambda entry: version_key(str(entry["version"])))

    alias_to_digest: dict[str, str] = {}
    latest_owners: list[str] = []
    for entry in normalized:
        for alias in entry["aliases"]:
            # `latest` and the single-number major alias are singletons. Only
            # the newest standard release may claim them; older releases keep
            # their exact-version and branch aliases.
            if alias == "latest" or MAJOR_ALIAS_RE.fullmatch(alias):
                if entry["key"] != winner["key"]:
                    continue
                if alias == "latest":
                    latest_owners.append(entry["key"])
            previous = alias_to_digest.get(alias)
            if previous is not None and previous != entry["digest"]:
                raise PromotionError(f"conflicting digests for alias {alias}")
            alias_to_digest[alias] = entry["digest"]

    if latest_owners != [winner["key"]]:
        raise PromotionError(
            "latest alias must be owned by exactly the newest standard release "
            f"({winner['key']}); found {latest_owners}"
        )
    if alias_to_digest.get("latest") != winner["digest"]:
        raise PromotionError("latest alias does not resolve to the newest standard digest")

    plan = [{"alias": alias, "digest": alias_to_digest[alias]} for alias in sorted(alias_to_digest)]
    return plan, normalized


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


def promote(plan: list[dict], repository: str, *, dry_run: bool) -> None:
    cmds = commands(plan, repository)
    if dry_run:
        # Keep stdout as a single JSON report; the human-readable preview goes
        # to stderr so callers can parse the plan without extra filtering.
        for cmd in cmds:
            print("DRY-RUN " + shlex.join(cmd), file=sys.stderr)
        return
    for cmd in cmds:
        subprocess.run(cmd, check=True)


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
                "run_number": 42,
                "run_attempt": 1,
                "repository": REPOSITORY,
            })
    return {"include": include}


def sample_entries(matrix: dict | None = None) -> list[dict]:
    matrix = matrix or sample_matrix()
    return [
        make_entry(
            item["version"], item["flavor"], item["branch"],
            item["run_number"], item["run_attempt"], item["latest"],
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
    assert not any(item["alias"].startswith("3.11.8-42.") for item in plan)
    assert len(normalized) == 8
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
        make_entry("3.11.8", "dev", "3.11", 42, 1, False, digest=fake_digest({"version": "x"}))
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
    )["run_attempt"] = 2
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

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "digest.json"
        emitted = make_entry("3.11.8", "dev", "3.11", 42, 1, False)
        path.write_text(json.dumps(emitted), encoding="utf-8")
        assert read_entries(Path(tmp))[0]["unique"] == "3.11.8-dev.42.1"
        assert read_entries(Path(tmp))[0]["aliases"] == ["3.11.8-dev"]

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
    emit.add_argument("--run-number", type=int, required=True)
    emit.add_argument("--run-attempt", type=int, required=True)
    emit.add_argument("--latest", required=True)
    emit.add_argument("--digest", default="")
    emit.add_argument("--repository", default=REPOSITORY)
    emit.add_argument("--output", required=True)

    plan_parser = sub.add_parser("promote", help="plan and execute alias promotion")
    plan_parser.add_argument("--digests-dir", required=True)
    plan_parser.add_argument("--expected-matrix", required=True)
    plan_parser.add_argument("--repository", default=REPOSITORY)
    plan_parser.add_argument("--dry-run", action="store_true")
    plan_parser.add_argument("--fake-digests", action="store_true")

    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if args.command == "emit":
        entry = make_entry(
            args.version, args.flavor, args.branch, args.run_number, args.run_attempt,
            as_bool(args.latest), digest=args.digest, repository=args.repository,
        )
        Path(args.output).write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
        return 0
    if args.command == "promote":
        if args.fake_digests and not args.dry_run:
            raise PromotionError("--fake-digests requires --dry-run")
        entries = read_entries(Path(args.digests_dir))
        if not args.dry_run and any(item.get("dry_run") is True for item in entries):
            raise PromotionError("a dry-run artifact cannot be used for live promotion")
        expected = read_expected(Path(args.expected_matrix))
        plan, normalized = build_plan(
            entries, expected, allow_fake=args.fake_digests, repository=args.repository,
        )
        print(json.dumps({
            "repository": args.repository,
            "entries": [
                {"key": item["key"], "unique": item["unique"], "digest": item["digest"]}
                for item in normalized
            ],
            "plan": plan,
            "dry_run": args.dry_run,
        }, indent=2))
        promote(plan, args.repository, dry_run=args.dry_run)
        return 0
    parser.error("one of --self-test, emit or promote is required")
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PromotionError as error:
        print(f"promotion refused: {error}", file=sys.stderr)
        raise SystemExit(1)
