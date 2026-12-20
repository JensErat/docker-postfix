# Renovate operations

Renovate configuration lives at the repository root in `renovate.json`. The
organization's central Renovate instance runs it; this repository does not run
Renovate itself and has no scheduled Renovate workflow. The central instance
owns credentials, scheduling, and its dry-run or live mode.

## Configuration

`renovate.json` enables the `custom.regex`, `dockerfile`, and `github-actions`
managers. The custom manager rewrites only the `version` field of a release in
`versions/postfix.json`; it cannot add or remove a release, change `supported`,
or otherwise alter support policy. A branch without an explicit rule is
fail-closed (`allowedVersions: "/^$/"`), so adding a Postfix branch is a
support-policy change that needs a human edit.

Automerge relies on branch protection requiring the stable `ci-success` check.
Low-risk updates and GitHub Actions minor, patch, and digest updates may
automerge only after it passes; major updates, non-action minor updates, and
Renovate configuration changes always need manual review.

## Checksum updates without bot-executed scripts

The shared Renovate instance never executes repository code. `renovate.json`
configures no `postUpgradeTasks`, so no `allowedCommands` entry is required for
this repository. Renovate only rewrites the `version` field.

`.github/workflows/renovate-checksum.yml` owns the matching checksum instead. It
runs on a pull request from a same-repository branch named `renovate/...` that
touches `versions/postfix.json`, and:

1. Resolves the single bumped release against the merge base. It refuses
   anything except exactly one increasing version bump: support flags, source
   metadata, and the release-branch set must be unchanged.
2. Downloads that exact source tarball and detached signature over HTTPS, with
   redirects restricted to HTTPS as well.
3. Binds GnuPG's `VALIDSIG` record to the pinned fingerprint from the base
   manifest. A key merely present in the keyring is never accepted.
4. Rewrites the manifest only when its checksum is still the base value, or
   already equals the verified one. That keeps repeated runs idempotent and
   never overwrites an unexpected checksum.
5. Pushes the verified checksum to the Renovate branch with the App token, so
   pull-request CI runs again on the new head.

The job uses the `RENOVATE_APP_ID` and `RENOVATE_APP_PRIVATE_KEY` repository
secrets and needs **Contents: write** on that App installation. Fork pull
requests never receive them, and the job condition excludes everything except
`renovate/...` branches. The App token is required because a push made with the
workflow's `GITHUB_TOKEN` would not trigger another CI run. Changing Renovate's
`branchPrefix` from the default `renovate/` requires updating that condition.

## Local validation

No GitHub token or network access is needed for the focused functional test. It
extracts the inline resolver and updater from the workflow, creates temporary
signing keys, uses a curl shim to supply fixtures, and checks the accepted patch
bump plus rejected support-policy, downgrade, multi-bump, source-metadata, and
branch-set changes. The updater checks cover successful checksum rewriting,
idempotent re-runs, unexpected-checksum refusal, and tampered-signature,
wrong-signer, and fingerprint-mismatch failures:

```sh
sh tests/verify-postfix-upgrade.sh
npx --yes --package renovate@44.170.0 renovate-config-validator renovate.json
make check
```

The same functional test runs in the reusable build-test workflow before the
build matrix.

## Live-update safety gates

Whether the central instance runs Renovate live is decided outside this
repository. Before enabling live updates or automerge for this repository:

1. Grant only the write permissions the central instance needs, including
   Contents: write for the checksum workflow that pushes Renovate branches.
2. Require the stable `ci-success` check on the target branch and configure the
   repository's squash-merge policy.
3. Prove a Postfix patch update receives its verified checksum commit, a
   simulated E2E failure blocks automerge, and major/minor or support-policy
   changes still require review.
4. Confirm the checksum job never runs for fork pull requests or branches
   outside `renovate/...`, and keep the bot configuration free of post-upgrade
   commands.
