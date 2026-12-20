# Renovate operations

Renovate is configured in `.github/renovate.json5`, but the workflow in
`.github/workflows/renovate.yml` always runs with `--dry-run=full`. It does not
create, update, label, or merge pull requests. Live updates and automerge remain
disabled until a maintainer explicitly approves them and the required external
controls are in place.

## Required external setup

The scheduled and manually dispatched workflow needs a GitHub App installed on
**only** `JensErat/docker-postfix`, with these repository secrets:

- `RENOVATE_APP_ID`: the App ID.
- `RENOVATE_APP_PRIVATE_KEY`: the App PEM private key.

For the current read-only dry run, the installation must grant:

| Permission | Access | Why the dry run needs it |
| --- | --- | --- |
| Contents | Read | Clone the repository and read dependency files |
| Issues | Read | Find the Dependency Dashboard inherited from `config:recommended` |
| Pull requests | Read | Inspect existing Renovate pull requests |
| Checks | Read | Evaluate status checks for the configured automerge rules |

No write permission is required or requested. The workflow requests these
permissions explicitly when it mints the installation token and limits the token
to the current repository by owner and repository name.
`actions/create-github-app-token` otherwise inherits every permission granted to
the installation, so both the installation and the workflow inputs must stay
least-privilege. The workflow's ordinary `GITHUB_TOKEN` has no workflow-wide
permissions; only the dry-run job receives `contents: read` for checkout.
Checkout does not persist credentials.

Once live Renovate is enabled, `.github/workflows/renovate-checksum.yml` also
needs **Contents: write** from the same App (see below). The dry-run workflow
does not request it.

These App settings and secrets are external to the repository and must be
changed by a maintainer. Do not add them to pull-request workflows or expose them
to untrusted code.

## Checksum updates without bot-executed scripts

The shared Renovate bot instance never executes repository code.
`.github/renovate.json5` configures no `postUpgradeTasks`, and no
`allowedCommands` entry exists. Renovate only rewrites the `version` field of a
release through the custom regex manager; it cannot add or remove a release,
change `supported`, or alter support policy.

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

The job uses the same `RENOVATE_APP_*` secrets. Fork pull requests never receive
them, and the job condition excludes everything except `renovate/...` branches.
The App token is required because a push made with the workflow's
`GITHUB_TOKEN` would not trigger another CI run. Changing Renovate's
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
npx --yes --package renovate@44.170.0 renovate-config-validator .github/renovate.json5
make check
```

The same functional test runs in the reusable build-test workflow before the
build matrix. With live Renovate, `LOG_LEVEL=debug` in the dry-run workflow still
records what Renovate would change, but it is no longer evidence for a
post-upgrade command, because none is configured.

## Enabling live updates later

Live Renovate is a separate maintainer decision. Before enabling it:

1. Review and explicitly grant only the write permissions required by the
   chosen workflow, including Contents: write for the checksum push; do not
   reuse the dry-run token policy unchanged.
2. Require the stable `ci-success` check on the target branch and configure the
   repository's squash-merge policy.
3. Prove a Postfix patch update receives its verified checksum commit, a
   simulated E2E failure blocks automerge, and major/minor or support-policy
   changes still require review.
4. Confirm the checksum job never runs for fork pull requests or branches
   outside `renovate/...`, and keep the bot configuration free of post-upgrade
   commands.

Until those steps have evidence, keep `--dry-run=full` and do not change branch
protection as part of a dependency-update change.
