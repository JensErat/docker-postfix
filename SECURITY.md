# Security policy

## Reporting

Report suspected vulnerabilities through this repository's **GitHub private
security advisory** feature. Do not open a public issue for an unpatched
security problem. Include the affected image tag or digest, the Postfix version
reported by `postconf mail_version`, a reproduction, and the impact you
observed. Maintainers triage privately and coordinate disclosure with the
reporter; upstream Postfix defects should also be reported to the Postfix
project.

## Build trust

- Images are built only from upstream Postfix source tarballs. No distro
  Postfix package is installed.
- `scripts/fetch-postfix.sh` downloads the tarball and its detached `.gpg2`
  signature over HTTPS, refuses non-HTTPS redirects, checks the SHA-256 recorded
  in [`versions/postfix.json`](versions/postfix.json), and verifies the signature
  with the pinned keyring [`keys/wietse.gpg`](keys/wietse.gpg). It also binds
  GnuPG's `VALIDSIG` signer to the fingerprint
  `622C7C012254C186677469C50C0B590E80CA15A7`. A failed download, checksum,
  signature, or fingerprint check aborts the build.
- The base image is pinned by digest in the [`Makefile`](Makefile) (`debian:13-slim`
  at a recorded `sha256`), not by a mutable tag.
- GitHub Actions and the lint/scan containers used in CI are pinned to commit
  SHAs or image digests, and checkouts use `persist-credentials: false`.
- Publishing validates `CHANGELOG.md` against the parent manifest before
  building. Scheduled rebuilds disable cache without `apt-get upgrade`,
  `apt-get dist-upgrade`, or `apt dist-upgrade`.
- Publishing installs Trivy `v0.76.2` through a commit-pinned setup action and
  verifies the installed version and linux/amd64 binary checksum. Live scans use
  Trivy's remote image source against the exact pushed `repository@sha256:...`
  digest. A missing scanner, execution/schema/target/DB-metadata error, or
  unknown severity fails scanner validation. CVE findings are report-only;
  `CRITICAL`, `HIGH`, `MEDIUM`, `LOW`, and `UNKNOWN` findings remain visible in
  per-matrix reports, unfixed findings are not excluded, local Trivy
  ignore/config files cannot hide findings, and `ignore_unfixed=false`.
- Renovate never executes repository code. It only bumps the `version` field in
  the manifest; `.github/workflows/renovate-checksum.yml` downloads the new
  tarball over HTTPS, verifies the detached signature against the pinned key and
  `VALIDSIG` signer, and only then pushes the verified SHA-256 back to the
  Renovate pull request branch. A failed verification leaves the manifest
  unchanged. `tests/verify-postfix-upgrade.sh` exercises the success,
  idempotency, and fail-closed paths without a token or network access.
  Renovate runs from the organization's central instance, so its dry-run or
  live mode is configured outside this repository. Its App token permissions and
  required external setup are documented in
  [Renovate operations](docs/renovate.md).
- The Linux 6.x `uname` shim used for older branches exists only in the build
  stage; neither runtime image contains it or the source tree.

## Runtime posture

- The Postfix master starts as root because the supported releases require it
  to bind port 25, prepare queue directories, and drop privileges for workers.
  Do not set a non-root container user: startup and delivery will fail.
- Never use `--privileged` or the Docker socket. Limit host bind mounts to
  deliberate read-only configuration/TLS inputs and dedicated writable
  queue/data directories; prefer named volumes for queue/data. The test suite
  uses throwaway containers on the default bridge with controlled temporary
  bind mounts for generated configuration, queue/data directories, and TLS
  material.
- Prefer a read-only root filesystem with `tmpfs /tmp` and writable volumes at
  `/var/spool/postfix` and `/var/lib/postfix`. Mount configuration and TLS
  material read-only.
- The tested capability set is `CHOWN`, `DAC_OVERRIDE`, `FOWNER`,
  `NET_BIND_SERVICE`, `SETGID`, and `SETUID` after `--cap-drop ALL`.
  `CAP_SYS_ADMIN` is neither needed nor granted. See
  [Hardening](docs/hardening.md) for the empirical basis and a runnable example.
- `no-new-privileges:true` is set in the hardened E2E run. Today it works
  because the `postfix` user owns `/var/spool/postfix/maildrop` with `rwx`
  permissions, so the setgid `postdrop` helper does not need to gain the
  `postdrop` group to enqueue local mail. If ownership changes, re-test before
  keeping that flag; see [Hardening](docs/hardening.md#no-new-privileges).
- Default relay access is limited to loopback clients
  (`mynetworks = 127.0.0.0/8, [::1]/128` and
  `smtpd_relay_restrictions = permit_mynetworks, reject_unauth_destination`).
  Docker bridge networks are not trusted. Adding relay destinations, SASL
  authenticated submission, or a public port 25 is a deliberate configuration
  change, not a default.
- Opportunistic TLS is enabled, but no server certificate is configured by
  default and submission services are commented out in `master.cf`. Configure
  certificates, TLS levels, and SASL in mounted config files before exposing
  the service.
- Logs are written to stdout (`maillog_file = /dev/stdout`). Shutdown on `TERM`
  and `INT` calls `postfix stop`; allow at least 10 seconds with
  `docker stop --time 10`.

## Scope and supported branches

Security fixes for supported Postfix branches (3.8–3.11) are delivered as patch
updates built from newly verified upstream tarballs. Branches 3.7 and older are
out of support and are not built or published here. The dev flavor is for
troubleshooting and is not a separately supported security baseline. The
initial platform is `linux/amd64`; `linux/arm64` is a follow-up target. New
branches require an explicit support-policy decision and a human edit to the
manifest and Renovate rules.

## Related documents

- [Hardening](docs/hardening.md) — tested capability set, read-only rootfs,
  volume ownership, the postdrop caveat, and chroot status.
- [Tests](tests/README.md) — how the hardened, TLS, and scan checks are run.
- [Changelog](CHANGELOG.md) — image changes and security-relevant upstream
  Postfix release information. Live publishes carry the changelog on GitHub
  Releases with image digest, provenance/SBOM, scan links, and scan evidence
  assets (`result.txt`, `sbom.json`, `vuln.json`, `scan-metadata.json`).
- [README](README.md) — deployment examples and release/pinning guidance.
