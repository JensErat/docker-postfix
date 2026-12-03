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

These App settings and secrets are external to the repository and must be
changed by a maintainer. Do not add them to pull-request workflows or expose them
to untrusted code.

## Post-upgrade command allowlist

Post-upgrade commands are blocked by default. `allowedCommands` is a
**global-only** Renovate option and cannot be configured in the repository's
`.github/renovate.json5`. The dry-run workflow therefore passes this exact
anchored regular expression through the Renovate CLI:

```text
^sh \.github/scripts/verify-postfix-upgrade\.sh [0-9]+\.[0-9]+\.[0-9]+ versions/postfix\.json$
```

Renovate compiles `{{{newVersion}}}` before matching, so a proposed `3.11.9`
resolves to:

```sh
sh .github/scripts/verify-postfix-upgrade.sh 3.11.9 versions/postfix.json
```

The expression permits only that script, one numeric three-component version,
and the manifest path. It does not permit shell operators, extra arguments, or a
different script. `.github/scripts/check-renovate-allowlist.py` runs from
`make check`, extracts both values, substitutes `3.11.999` for
`{{{newVersion}}}`, and requires `re.fullmatch` to succeed. A one-sided edit to
either file therefore fails locally and in PR CI.

The runner must provide `sh`, `curl`, GnuPG, Python 3, and `sha256sum`. The script
allows only HTTPS for the initial download and every redirect. It verifies the
detached signature, binds the pinned fingerprint to GnuPG's `VALIDSIG` record,
and only then replaces the checksum for the matching manifest entry. A failed
download, signature, fingerprint, or manifest check exits nonzero without
rewriting the manifest.

## Local validation

No GitHub token or network access is needed for the focused functional test. It
creates temporary signing keys, uses a curl shim to supply fixtures, and checks
successful checksum rewriting plus tampered-signature, wrong-signer, and
fingerprint-mismatch failures:

```sh
sh tests/verify-postfix-upgrade.sh
npx --yes --package renovate@44.170.0 renovate-config-validator .github/renovate.json5
make check
```

The same functional test runs in the Renovate workflow before the authenticated
dry run. `LOG_LEVEL=debug` preserves the compiled post-upgrade command and its
result as evidence when Renovate finds an update. If no update is available, the
standalone test still proves the command path; it is not evidence that a live
App token was accepted.

## Dry-run evidence dispatches

The workflow accepts two optional `workflow_dispatch` inputs for evidence
gathering. Both are read-only and cannot enable live updates:

| Input | Type | Purpose |
| --- | --- | --- |
| `base_branches` | string | Comma-separated existing non-default branches for Renovate to evaluate, for example a throwaway branch with a stale Postfix patch or base digest. |
| `force_schedule` | boolean | Override the configured schedule window so a dispatch can evaluate updates at any time. |

For example:

```sh
gh workflow run renovate.yml \
  --repo JensErat/docker-postfix \
  -f base_branches=renovate-sim-postfix \
  -f force_schedule=true
```

The named branches must already exist. Put stale simulation state on throwaway
branches, never on `main`. If Renovate does not honour the schedule force
override, dispatch inside the configured window instead.

`.github/scripts/check-renovate-allowlist.py --self-test` enforces the safety
invariants: exactly one hard-coded `--dry-run=full`, empty global permissions,
`contents: read` on the job, no persisted credentials, a dry-run token sourced
from the `app-token` step with all four `permission-*: read` inputs, no live-mode
input, `base_branches` as the only base-branch source, `force_schedule`
overriding only the schedule, and the anchored post-upgrade allowlist. A
mutation that relaxes any of these fails `make check` locally and in PR CI.

## Enabling live updates later

Live Renovate is a separate maintainer decision. Before enabling it:

1. Review and explicitly grant only the write permissions required by the chosen
   Renovate workflow; do not reuse the dry-run token policy unchanged.
2. Require the stable `ci-success` check on the target branch and configure the
   repository's squash-merge policy.
3. Prove a Postfix patch update refreshes its verified checksum, a simulated E2E
   failure blocks automerge, and major/minor or support-policy changes still
   require review.
4. Keep the exact `allowedCommands` entry in the administrator-controlled global
   configuration. Do not weaken it to allow arbitrary post-upgrade commands.

Until those steps have evidence, keep `--dry-run=full` and do not change branch
protection as part of a dependency-update change.
