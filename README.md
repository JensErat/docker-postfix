# docker-postfix

Container images that build Postfix from verified upstream source tarballs.
The runtime starts Postfix in the foreground, writes logs to stdout, and keeps
the mail queue and Postfix-owned data on volumes.

## Current status

- Supported branches are 3.8 through 3.11 for `linux/amd64`. Opt-in
  `linux/arm64` build/test plumbing and a manual native validation workflow are
  available, but full arm64 acceptance and multi-architecture publication remain
  gated; see [Platforms](docs/platforms.md).
- Pull-request CI, the daily upstream support audit, and the supported-version
  build matrix are active.
- Renovate is configured at the repository root (`renovate.json`) for the
  organization's central Renovate instance. This repository does not run
  Renovate itself; the instance sets its dry-run or live mode.
- GHCR publishing is implemented. The `publish` workflow triggers on pushes to
  `main` or manual dispatch; live registry writes are gated to `main`.
  Build jobs push immutable composite tags, and a separate job promotes aliases
  only after the whole matrix and attestation pass. Do not assume a registry
  alias exists until the workflow has completed successfully. The GHCR package
  is publicly visible; no registry credentials are needed to pull published
  digests. Live publishes also create/update per-image GitHub Releases carrying
  [`CHANGELOG.md`](CHANGELOG.md).

## Supported releases

<!-- supported-releases:start -->
| Branch | Version |
| --- | --- |
| 3.11 | 3.11.8 |
| 3.10 | 3.10.15 |
| 3.9 | 3.9.16 |
| 3.8 | 3.8.22 |
<!-- supported-releases:end -->

[`versions/postfix.json`](versions/postfix.json) is the source of truth. The
direct tarball URL is `<source.baseUrl>/official/postfix-<version>.tar.gz`.
`scripts/fetch-postfix.sh` downloads over HTTPS and verifies the detached GPG
signature against the pinned key in `keys/wietse.gpg` and the pinned
fingerprint in the manifest; verification is fail-closed. Out-of-support
branches (3.7 and older) are not built or published by this project.

`make check` verifies that this table matches the manifest. Image-level release
notes and upstream Postfix security information are in
[`CHANGELOG.md`](CHANGELOG.md); a Postfix version bump cannot pass `make check`
without its corresponding changelog entry.

## Image flavors and tags

Both flavors are built from the same verified source; only runtime tooling
differs.

| Dockerfile target | Flavor | Published package | Contents |
| --- | --- | --- | --- |
| `runtime` | standard | `ghcr.io/jenserat/docker-postfix` | Postfix and its runtime libraries only |
| `dev` | dev | `ghcr.io/jenserat/docker-postfix-dev` | Standard runtime plus basic support tools |
| `standard` | standard | `ghcr.io/jenserat/docker-postfix` | Alias of `runtime`; the default `docker build .` target |

The dev flavor is a separate product package, not another release of the
standard image. Both packages use the same composite version string.

`make build` builds the standard image from `--target runtime`. The dev image is
built with `--target dev` and adds `vim-tiny`, `curl`, `bind9-dnsutils`
(`dig`/`nslookup` on Debian 13), `iputils-ping`, `netcat-openbsd`, `procps`,
`strace`, `tcpdump`, and `less`. It contains no compilers, source trees, or apt
cache. Use it for troubleshooting, not production.

## Release numbers

`scripts/tags.py` composes one canonical version string:

```text
<postfix>_<image-compatibility>_<debian-point-release>_<git-short-sha>
3.11.8_1_13.8_aabbccdd
```

| Component | Meaning | Changes when |
| --- | --- | --- |
| `3.11.8` | Postfix version, the SemVer core | Renovate proposes a Postfix update |
| `1` | Image compatibility version from [`versions/image.json`](versions/image.json) | A human verifies an incompatible image change |
| `13.8` | Debian point release of the pinned base image | Renovate updates `BASE_IMAGE` |
| `aabbccdd` | First 8 characters of the build commit | Every commit; a re-release needs a new commit |

The string is used verbatim as the immutable Docker tag and as the
`org.opencontainers.image.version` label. It is intentionally not SemVer: only
the Postfix core is, while the other components are build metadata. Consumers
can still map it with Renovate regex versioning; see
[Using these images with Renovate](docs/using-with-renovate.md).

```sh
git_sha=$(git rev-parse HEAD)
python3 scripts/tags.py --version 3.11.8 --flavor standard --branch 3.11 --git-sha "$git_sha"
# ["3.11.8_1_13.8_<short>"]               immutable build tag (default)

python3 scripts/tags.py --version 3.11.8 --flavor standard --branch 3.11 --git-sha "$git_sha" --mode all --latest
# ["3.11.8_1_13.8_<short>", "3.11.8", "3.11", "3", "latest"]

python3 scripts/tags.py --version 3.11.8 --flavor dev --branch 3.11 --git-sha "$git_sha" --mode all
# ["3.11.8_1_13.8_<short>", "3.11.8-dev"]
```

The composite tag is immutable and identifies exactly one build. The standard
package also yields the mutable aliases `<version>`, `<branch>`, and `<major>`,
plus `latest` when `--latest` is passed. The dev package yields
`<version>-dev`. Only the standard package owns `latest`. Local `make build`
does not create those aliases: it uses `IMAGE`, which defaults to
`jenserat/postfix:<version>-bootstrap`. The `publish` workflow owns alias
promotion and is not active on feature branches. There is no generic `dev` or
branch-level `3.11-dev` tag.

Use an alias for a moving deployment and the composite tag or a digest for a
reproducible one. Bump `compatibility` in `versions/image.json` only when a
change is verified to be incompatible with existing deployments (for example a
changed default user, removed configuration, or a different entrypoint
contract); Renovate never changes it.

## Quickstart

Build locally, then run the relay with the queue and data on named volumes:

```sh
make build   # creates jenserat/postfix:3.11.8-bootstrap by default

docker run --rm --name postfix \
  -p 127.0.0.1:2525:25 \
  -v postfix-queue:/var/spool/postfix \
  -v postfix-data:/var/lib/postfix \
  jenserat/postfix:3.11.8-bootstrap
```

Swap the image name for whatever you built with `make build IMAGE=...`, or for
a digest-pinned published reference. Send mail through
`127.0.0.1:2525`; the defaults accept relay submissions only from loopback
clients.

A Compose service with the tested hardening options and a healthcheck:

```yaml
services:
  postfix:
    image: jenserat/postfix:3.11.8-bootstrap # replace with a digest pin in production
    ports:
      - "127.0.0.1:2525:25"
    read_only: true
    tmpfs:
      - /tmp
    cap_drop:
      - ALL
    cap_add:
      - CHOWN
      - DAC_OVERRIDE
      - FOWNER
      - NET_BIND_SERVICE
      - SETGID
      - SETUID
    security_opt:
      - no-new-privileges:true
    volumes:
      - postfix-queue:/var/spool/postfix
      - postfix-data:/var/lib/postfix
      - ./config/main.cf:/etc/postfix/main.cf:ro
      # Optional: certificate material for the main.cf TLS settings.
      # - ./tls:/etc/postfix/tls:ro
    healthcheck:
      test: ["CMD", "postfix", "status"]
      interval: 30s
      timeout: 5s
      retries: 3
    stop_grace_period: 15s

volumes:
  postfix-queue:
  postfix-data:
```

The image does not declare a `HEALTHCHECK`; the example adds one at deploy time.
The entrypoint executes its arguments, so the `postfix status` health probe runs
without a shell. See [Hardening](docs/hardening.md) before enabling
`no-new-privileges:true` on a different image layout.

## Configuration, TLS, and relay policy

Mount your own `main.cf` at `/etc/postfix/main.cf` to change relay destinations,
add a `relayhost`, or configure TLS. The shipped [`config/main.cf`](config/main.cf)
sets `maillog_file = /dev/stdout`, restricts `mynetworks` to loopback, applies
`permit_mynetworks, reject_unauth_destination`, uses LMDB, and sets
`smtpd_tls_security_level = may` and `smtp_tls_security_level = may`. Docker
bridge networks are deliberately not trusted relay clients.

TLS notes:

- Opportunistic STARTTLS is advertised, but no server certificate is configured
  by default. Set `smtpd_tls_cert_file` and `smtpd_tls_key_file` in your mounted
  `main.cf`; use `smtpd_tls_security_level = encrypt` if plaintext must be
  refused.
- Submission ports are commented out in [`config/master.cf`](config/master.cf).
  To enable authenticated submission, mount a customized `master.cf` with the
  `submission` and/or `submissions` service uncommented and add SASL settings to
  your `main.cf`. No SASL backend or credentials are configured by default.
- Keep private keys readable by the `postfix` group (for example
  `root:postfix`, mode `0640`) and mount the directory read-only.
- [`tests/README.md`](tests/README.md) documents how `tests/e2e-tls.sh` generates
  a temporary certificate and exercises STARTTLS and mandatory encryption.

Validate a mounted configuration with `docker exec postfix postfix check` and
reload it with `docker exec postfix postfix reload`.

## Volumes, ports, logging, and lifecycle

- `/var/spool/postfix` holds the queue; `/var/lib/postfix` holds Postfix-owned
  data. Both are declared as volumes in the [`Dockerfile`](Dockerfile). Named
  volumes inherit ownership from the image. For bind mounts, chown the host
  directories first, using the same helper the E2E test uses:

  ```sh
  docker run --rm \
    -v "$PWD/queue:/var/spool/postfix" \
    -v "$PWD/data:/var/lib/postfix" \
    jenserat/postfix:3.11.8-bootstrap \
    chown -R postfix:postfix /var/spool/postfix /var/lib/postfix
  ```

- Only port 25 is exposed by default. Publish it on loopback unless relay
  policy, TLS, and DNS are configured deliberately. Ports 587/465 require an
  explicitly mounted `master.cf`.
- Logs go to stdout through `maillog_file = /dev/stdout`; use `docker logs` and
  do not expect a log file inside the container.
- The entrypoint installs `TERM`/`INT` handlers before preflight, honors TERM
  that arrives during startup, and calls `postfix stop`. It keeps PID 1 alive
  until both the foreground wrapper and the master's complete process group
  have exited, so namespace teardown cannot cut down remaining Postfix workers.
  Use `docker stop --time 10` (or Compose `stop_grace_period`); the E2E test
  asserts a handled shutdown rather than a SIGKILL, checks the
  `stopping the Postfix mail system` log line, and exercises SIGTERM while a
  delayed SMTP sink holds a delivery in flight. Reusing the same queue/data
  volumes after a restart preserves mail.

## Local build and test

From a fresh clone:

```sh
git clone https://github.com/JensErat/docker-postfix.git
cd docker-postfix
make test        # check + build + SMTP/cancellation/TLS E2E + scan
```

Requirements: Docker with BuildKit, `make`, Python 3, and `sh`. The no-token
updater test also needs GnuPG (`gpg` and `gpgconf`). `make scan` and
`make test` also require Trivy on `PATH`; a missing scanner fails closed, while
CVE findings are report-only. The publishing and PR-CI workflows install Trivy
`v0.76.2` from a commit-pinned setup action and verify its linux/amd64 binary
checksum. Set `TRIVY_VERSION` and `TRIVY_SHA256` to the workflow values to
enforce the same scanner locally.

```sh
make check       # manifest, changelog, README table, license, tag, shell, and Python validation
make build       # standard image for the newest supported release
make e2e             # SMTP end-to-end test of $(IMAGE)
make e2e-cancellation # INT/TERM cleanup proof against $(IMAGE)
make e2e-tls         # STARTTLS and mandatory-encryption tests
make scan            # SBOM and vulnerability scan (CVE findings report-only)
make test            # check + build + e2e + cancellation + e2e-tls + scan

make build-all   # every supported release in standard and dev flavors
make e2e-all     # E2E test of each standard matrix image

# Opt in to another platform; linux/amd64 remains the default.
make build PLATFORM=linux/arm64 IMAGE=postfix:arm64
make test  PLATFORM=linux/arm64 IMAGE=postfix:arm64

sh tests/fetch-postfix.sh  # no-token GPG fail-closed source-fetch tests
```

`PLATFORM` defaults to `linux/amd64` and is applied to image builds and the
Docker commands used by E2E, TLS, scan, and matrix-test targets. Cross-platform
runs on an amd64 host require a working arm64 emulator; native arm64 is preferred
for acceptance. See [Platforms](docs/platforms.md) for base-image evidence, the
manual CI workflow, and the remaining publication gates.

`GIT_SHA` (from `git rev-parse HEAD`) feeds the tag generator for matrix builds;
`IMAGE`, `IMAGE_PREFIX`, `BASE_IMAGE`, and `PLATFORM` are overridable in the
[`Makefile`](Makefile). The E2E scripts accept an image
reference directly, for example
`tests/e2e.sh jenserat/postfix:3.11.8-bootstrap`; optional ports and
dev-image inputs are listed in [`tests/README.md`](tests/README.md). Tests use
throwaway containers and controlled temporary bind mounts for generated
configuration, queue/data directories, and TLS material. They never use
`--privileged` or the Docker socket.

The older branches need a build-time `uname -r` shim because their `makedefs`
recognizes Linux 6.x only. It exists solely in the build stage; the verified
source is unchanged and no shim ships in either runtime image.

## Automation and release status

- **PR CI** runs a Conventional Commit title check, static checks (`make check`,
  actionlint, shellcheck, hadolint), `make test`, and full manifest-derived
  standard and dev build matrices. The reusable build job maps `standard` to the
  `runtime` Docker target and `dev` to the `dev` target. It uses no secrets, so
  fork PRs run the full suite. A single `ci-success` job aggregates all five
  required job results. The golden-path `make test` includes report-only
  vulnerability scanning. CVE findings do not block `ci-success`; scanner-quality
  failures still fail. The job uploads `pr-scan-a<attempt>` evidence for 7 days
  and writes the report to the job summary.
- **Native arm64 validation** is manual-only in
  `.github/workflows/arm64.yml`. It builds both flavors for every supported
  release on `ubuntu-24.04-arm`, runs E2E and TLS tests, and collects advisory
  scan output. It has no registry-write permissions and never publishes or
  promotes aliases.
- **Upstream audit** runs daily, read-only, and alerts when a supported branch
  disappears from upstream's stable/supported sections. It never edits the
  manifest.
- **Renovate** is configured for patch/digest updates, pinned base images and
  GitHub Actions, and Postfix version bumps. Configuration lives in the root
  `renovate.json` and is run by the organization's central Renovate instance,
  not by a workflow in this repository. A custom manager changes only the
  `version` field, and the instance runs no repository scripts: no post-upgrade
  command is configured. Every build verifies the new tarball's GPG signature
  and pinned signer, so an invalid Renovate bump cannot pass `ci-success`.
  Adding a new branch is blocked by an explicit fail-closed rule. See
  [Renovate operations](docs/renovate.md) for configuration details and local
  validation.
- **Publishing to GHCR** is implemented in `.github/workflows/publish.yml` but
  triggers only on pushes to `main` or manual dispatch. Each build job
  pushes one immutable composite tag. Pinned Trivy then scans that exact
  `repository@sha256:...` reference from the registry; live scans never fall back
  to a local image. Missing scanners, scanner errors, malformed reports, report
  target/digest mismatches, missing database metadata, and unknown severities
  fail the matrix job. CVE findings (`CRITICAL`, `HIGH`, `MEDIUM`, `LOW`, and
  `UNKNOWN`) are report-only; unfixed findings are not excluded. `promote-tags.py`
  moves aliases only after every matrix scan/test job and the attestation job
  succeed. A dry-run dispatch scans the exact local build
  without GHCR credentials or registry writes. Do not assume a registry alias
  exists until the workflow has run successfully on `main`.
  `publish.yml` validates `CHANGELOG.md` against the parent manifest before
  building. The base image is pinned by minor+patch tag and digest in the
  Dockerfile; Renovate proposes point-release and digest updates, and merging one
  triggers a publish. After successful promotion, the `release` job creates a new GitHub
  Release per published standard/dev image, carrying the full changelog,
  immutable tag, image digest, provenance/SBOM and scan links, and attaching
  `CHANGELOG.md`, `result.txt`, `sbom.json`, `vuln.json`, and
  `scan-metadata.json`. Releases are immutable history: an existing release is
  never edited or overwritten. A release is created only when Postfix, the
  base-image digest, or the image compatibility version changed, or when the
  run was dispatched manually; a CI-only push publishes images but creates no
  release. Only the `release` job receives `contents: write`. Only the newest
  standard image is marked as the repository's latest GitHub Release; dev and
  older releases opt out explicitly, so a dev image is never shown as latest.
- **Failure tracking** records every failed run of the CI, publish,
  upstream-audit and native arm64 validation workflows in a
  single `ci-failure` issue: the first failure opens it, later ones append a
  comment with the run link and the failed jobs. Reruns are deduplicated by run
  ID and attempt, and the issue is closed by hand after triage.

## Digest pinning and rollback

Immutable build tags identify a specific CI run; mutable aliases move. For
production, pin by digest (`repository@sha256:...`) rather than by alias. Once a
registry image is available, read its digest from the registry (for example
with `docker buildx imagetools inspect <reference>`), record it alongside the
Postfix version, and deploy that exact reference. Each publish matrix entry
uploads `scan-<matrix-key>-a<attempt>` containing `sbom.json`, `vuln.json`,
`result.txt`, scanner logs, and `scan-metadata.json`. The metadata records the
exact image reference, verified report target, scanner version, vulnerability
DB update/download timestamps and age, severity policy, counts, and gate status;
artifacts are retained for 90 days. Treat these artifacts as part of the release
record and archive them with the digest if longer retention is required.

To roll back, redeploy a previously recorded digest or immutable build tag. Do
not invent a version: [`versions/postfix.json`](versions/postfix.json) records
the supported releases. `make build-all` rebuilds any supported version from
its signed upstream source.

Maintainers can also request an explicit registry rollback by dispatching
`publish.yml` with `rollback: true`, `rollback_digest` (a `sha256:...` target
already present in the registry), `rollback_aliases` (a comma-separated list of
mutable aliases), `rollback_approval` set to the literal `ROLLBACK`, and
optionally `rollback_repository` (`jenserat/docker-postfix` by default, or
`jenserat/docker-postfix-dev`). Rollback
is accepted only from a non-dry-run `workflow_dispatch` on `refs/heads/main` at
the current main head; off-main, dry-run, and partial-input dispatches are
refused rather than silently turning into a build. It moves only the named
aliases back to the target digest — the one backward path allowed, since normal
promotion refuses backward movement — and uploads a `rollback-record-a<attempt>`
audit artifact. A forward-moving target, unreadable or unversioned registry
state, or missing approval fails closed; use normal promotion for newer targets.
Publishing owns alias promotion: build, scan, and attestation jobs never move
aliases; only the guarded promote and rollback jobs do.

## Security

The master process starts as root and workers drop privileges; do not override
the container user. Use a read-only root filesystem, writable queue/data
volumes, the minimal tested capability set, and no-new-privileges only with the
caveat below. Relay is limited to loopback clients by default. See
[SECURITY.md](SECURITY.md) for reporting and [Hardening](docs/hardening.md) for
the tested runtime configuration. Do not use `--privileged` or the Docker
socket. Limit host bind mounts to deliberate read-only configuration/TLS inputs
and dedicated writable queue/data directories; named volumes are preferable for
the latter.

## License

Postfix is distributed under the Eclipse Public License 2.0 **or** the IBM
Public License 1.0, at the recipient's choice. The combined upstream license
text is in [`LICENSE`](LICENSE) and is copied into the image at
`/usr/share/doc/postfix/LICENSE`. [`NOTICE`](NOTICE) and the source manifest are
also copied into the runtime image at `/usr/share/doc/postfix/NOTICE` and
`/usr/share/doc/postfix/source-manifest.json`; image metadata declares
`org.opencontainers.image.licenses="EPL-2.0 OR IPL-1.0"`. Original contributions
to this repository are offered under the same dual license. Source tarball URLs are recorded in [`versions/postfix.json`](versions/postfix.json).

`make check` runs `python3 scripts/check-license.py` and its self-test. The
check fails on missing license/notice markers, a missing manifest source URL, or
a missing/incorrect OCI license label in either runtime stage.
