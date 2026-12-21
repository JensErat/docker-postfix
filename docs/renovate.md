# Renovate operations

Renovate configuration lives at the repository root in `renovate.json`. The
organization's central Renovate instance runs it; this repository does not run
Renovate itself and has no scheduled Renovate workflow. The central instance
owns credentials, scheduling, and its dry-run or live mode.

## Configuration

`renovate.json` enables the `custom.regex`, `dockerfile`, and `github-actions`
managers. The Debian base image is pinned by minor+patch tag and digest in
`Dockerfile`, which is the single source the workflows read; Renovate updates
both, and point-release or digest updates may automerge after `ci-success`. The custom manager rewrites only the `version` field of a release in
`versions/postfix.json`; it cannot add or remove a release, change `supported`,
or otherwise alter support policy. `versions/image.json` is deliberately outside
every Renovate manager: its compatibility version is bumped only by a human
after verifying an incompatible image change, and PR CI rejects changes to it on
`renovate/...` branches. A branch without an explicit rule is
fail-closed (`allowedVersions: "/^$/"`), so adding a Postfix branch is a
support-policy change that needs a human edit.

Automerge relies on the repository ruleset requiring the stable `ci-success`
check. Low-risk updates and GitHub Actions minor, patch, and digest updates may
automerge only after it passes; major updates, non-action minor updates, and
Renovate configuration changes always need manual review.

## Source verification at build time

The shared Renovate instance never executes repository code. `renovate.json`
configures no `postUpgradeTasks`, so no `allowedCommands` entry is required for
this repository. Renovate only rewrites the `version` field.

Verification happens in the ordinary image build instead. `scripts/fetch-postfix.sh`
downloads the tarball and its detached signature over HTTPS (redirects are
restricted to HTTPS as well), binds GnuPG's `VALIDSIG` record to the pinned
fingerprint from the manifest, and aborts on any failure. A key that is merely
present in the keyring is never accepted. Because `ci-success` is required on
`main`, a Renovate bump whose source cannot be verified cannot be merged. The
verified tarball digest is printed in the build log for provenance.

## Local validation

No GitHub token or network access is needed for the focused functional test. It
generates temporary signing keys, uses a curl shim to supply fixtures while
requiring HTTPS-only options, and checks successful verification plus
tampered-signature, wrong-signer, and fingerprint-mismatch failures:

```sh
sh tests/fetch-postfix.sh
npx --yes --package renovate@44.170.0 renovate-config-validator renovate.json
make check
```

The same functional test runs in the reusable build-test workflow before the
build matrix.

## Live-update safety gates

Whether the central instance runs Renovate live is decided outside this
repository. Before enabling further live updates or automerge:

1. Grant only the permissions the central instance needs.
2. Keep the stable `ci-success` check required on the target branch and decide
   whether the ruleset should allow squash merges only.
3. Prove a Postfix patch update builds with the pinned signer, a simulated E2E
   failure blocks automerge, and major/minor or support-policy changes still
   require review.
4. Confirm fork pull requests never receive App secrets and keep the bot
   configuration free of post-upgrade commands.
