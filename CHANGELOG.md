# Changelog

All notable image-level changes are recorded here: Postfix source updates,
base-image changes, build/runtime behavior, security fixes, and significant
test or automation changes. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Users find the changelog at [`CHANGELOG.md`](CHANGELOG.md) in the repository
root. Entries are committed before image publication. On live `main` publishes,
each published standard/dev image also gets a GitHub Release carrying the full
changelog, image digest, immutable tag, provenance/SBOM and scan links, and
`CHANGELOG.md`, `result.txt`, `sbom.json`, `vuln.json`, and
`scan-metadata.json` assets. `publish.yml` validates the changelog against the
previous manifest before building and after successful matrix/attestation
promotion creates or updates the release.

## Maintaining release notes

- Add image-level notes under `Unreleased` and move them to a dated or versioned
  section before publication.
- Every supported release in [`versions/postfix.json`](versions/postfix.json)
  needs a `postfix-update` table. The marked blocks are validated by
  `python3 scripts/check-changelog.py`, which `make check` runs.
- A `version-bump` block must record the exact old version, new version, direct
  upstream tarball URL, official upstream announcement, and an explicit
  `yes`/`no` security-relevant marking with a summary. The `SHA-256` field is
  optional and deprecated: the build verifies the upstream signature instead.
- CI compares the manifest with the pull-request base. Changing a Postfix
  version without the matching bump block fails `make check`.
- The publish workflow validates the changelog against the parent commit before
  building, so a release cannot ship without an entry.
- `matrix.latest` marks only the newest standard release as the GitHub
  repository's latest release; dev and older releases explicitly opt out in both
  the create and update paths.

## [Unreleased]

### Added

- Optional Renovate dry-run dispatch inputs (`base_branches`, `force_schedule`)
  for evidence runs against throwaway branches. Dry-run mode, permissions, the
  read-only App token plumbing, and the post-upgrade command allowlist stay
  hard-coded and contract-tested.
- E2E startup failures now write a forensic bundle (full `docker inspect`,
  timestamped logs, filesystem diff, bind-mount contents, Docker events, host
  listener and disk state) to `E2E_DIAGNOSTICS_DIR`, uploaded as a 30-day CI
  artifact. The hardened restart smoke uses its own host port and clears a
  stale `master.pid` after the verified stop.
- The composite image version
  `<postfix>_<image-compatibility>_<debian-point-release>_<git-short-sha>`
  is the immutable Docker tag and the `org.opencontainers.image.version` label.
- `versions/image.json` records the human-owned image compatibility version;
  it is never changed by Renovate.
- The dev flavor is published as the separate
  `ghcr.io/jenserat/docker-postfix-dev` product package.
- `docs/using-with-renovate.md` documents how consumer repositories update the
  images with Renovate regex versioning.

### Changed

- The Debian base image is pinned by minor+patch tag and digest in the
  Dockerfile, the single source read by every workflow. Renovate updates the tag
  and digest, and point-release or digest updates may automerge after
  `ci-success`.
- The nightly scheduled rebuild was removed. Base-image updates now arrive as
  Renovate pull requests, and merging one triggers the normal publish and
  GitHub Release update.
- Postfix source integrity is now verified by the pinned upstream GPG signer at
  build time. The `renovate-checksum` workflow, the `POSTFIX_SHA256` build
  argument, and the manifest checksum field were removed, so a Renovate version
  bump is gated directly by `ci-success`.
- `tests/fetch-postfix.sh` replaces the workflow-specific checksum test and
  exercises the real source-fetch script with generated keys and a curl shim.
- Alias promotion runs once per product package, and rollback can target the
  dev package through `rollback_repository`.
- GitHub Releases are create-only: an existing release is never edited or
  overwritten. A release is created only when Postfix, the base-image digest,
  or the image compatibility version changed, or on manual dispatch.

### Fixed

- GitHub Releases now derive the `latest` marker from the publish matrix, so
  only the newest standard image is marked latest and dev releases never are.
- The changelog rejects a Postfix downgrade instead of accepting any version
  change.

### Postfix updates

None.

## [2026-12-03] - Release publishing and changelog carriage

### Added

- README supported-release table validation against the Postfix manifest.
- Structured changelog validation, including required old/new versions and
  upstream security information for Postfix bumps.
- Publish-time changelog validation against the parent manifest.
- Schedule-only cache busting for daily package-security rebuilds.
- GitHub Releases per published standard/dev image, carrying `CHANGELOG.md`,
  `result.txt`, `sbom.json`, `vuln.json`, `scan-metadata.json`, image digest,
  immutable tag, provenance/SBOM and scan links.
- `scripts/release-notes.py` and release-notes tests.

### Changed

- Corrected README, SECURITY, hardening, and test-harness mount guidance.
- Added automated coverage for PR base-manifest resolution and fail-closed
  fetch errors; orphan changelog update blocks are now rejected.
- Added `.github/scripts/__pycache__` to `make clean`.

### Postfix updates

None.

## [2026-11-22] - Initial supported image baseline

### Added

- `linux/amd64` standard and dev images built directly from GPG-verified
  upstream Postfix source tarballs.
- Debian 13 slim runtime pinned by digest, foreground Postfix startup, stdout
  logging, writable queue/data volumes, and the documented hardened runtime
  settings.
- Supported Postfix branches 3.8 through 3.11. `linux/arm64` remains a follow-up
  target.

### Image baseline

- Base image: `debian:13-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0`.
- Standard target: `runtime`; troubleshooting target: `dev`.
- Source verification: manifest SHA-256 plus detached GPG signature bound to
  fingerprint `622C7C012254C186677469C50C0B590E80CA15A7`.
- The upstream 3.11.8 announcement below also covers the simultaneous 3.10.15,
  3.9.16, and 3.8.22 legacy releases.

### Postfix updates

<!-- postfix-update:start -->
| Field | Value |
| --- | --- |
| Branch | `3.11` |
| Change | `initial-support` |
| Old version | `none` |
| New version | `3.11.8` |
| Upstream source | <https://postfix.mirrors.ovh.net/postfix-release/official/postfix-3.11.8.tar.gz> |
| SHA-256 | `244bca208c86f678ad0a72ff1f744ec8ef922ccf3310851f6c992ff44bb5b4ff` |
| Upstream announcement | <https://www.postfix.org/announcements/postfix-3.11.8.html> |
| Security-relevant | `yes` |
| Security summary | The official announcement describes medium-impact local information disclosure through aliases `:include:` links and SMTP-client denial of service, plus crash, milter, TLS, and SMTPUTF8 fixes. It also calls out a TLS protocol-bound syntax change for custom configurations. |
<!-- postfix-update:end -->

<!-- postfix-update:start -->
| Field | Value |
| --- | --- |
| Branch | `3.10` |
| Change | `initial-support` |
| Old version | `none` |
| New version | `3.10.15` |
| Upstream source | <https://postfix.mirrors.ovh.net/postfix-release/official/postfix-3.10.15.tar.gz> |
| SHA-256 | `9555c4532c923eef73346a275f1c0ee42862ec8b31d8bea281a8c0ca26f2c5c8` |
| Upstream announcement | <https://www.postfix.org/announcements/postfix-3.11.8.html> |
| Security-relevant | `yes` |
| Security summary | This legacy branch is included in the official medium-impact release announcement covering local information disclosure, SMTP-client denial of service, crash, milter, TLS, and SMTPUTF8 fixes. Review the linked announcement for branch-specific details and the TLS protocol-bound syntax change. |
<!-- postfix-update:end -->

<!-- postfix-update:start -->
| Field | Value |
| --- | --- |
| Branch | `3.9` |
| Change | `initial-support` |
| Old version | `none` |
| New version | `3.9.16` |
| Upstream source | <https://postfix.mirrors.ovh.net/postfix-release/official/postfix-3.9.16.tar.gz> |
| SHA-256 | `0b2f5921c21aa2dc781a2431bc58726b8165dc5d1c7051444b44136e45cbb66f` |
| Upstream announcement | <https://www.postfix.org/announcements/postfix-3.11.8.html> |
| Security-relevant | `yes` |
| Security summary | This legacy branch is included in the official medium-impact release announcement covering local information disclosure, SMTP-client denial of service, crash, milter, TLS, and SMTPUTF8 fixes. Review the linked announcement for branch-specific details and the TLS protocol-bound syntax change. |
<!-- postfix-update:end -->

<!-- postfix-update:start -->
| Field | Value |
| --- | --- |
| Branch | `3.8` |
| Change | `initial-support` |
| Old version | `none` |
| New version | `3.8.22` |
| Upstream source | <https://postfix.mirrors.ovh.net/postfix-release/official/postfix-3.8.22.tar.gz> |
| SHA-256 | `139a6fad08fd2c9f63b7b9098aed21d5cc23cdf37adc2b29bf2ba33f6b1d3a50` |
| Upstream announcement | <https://www.postfix.org/announcements/postfix-3.11.8.html> |
| Security-relevant | `yes` |
| Security summary | This legacy branch is included in the official medium-impact release announcement covering local information disclosure, SMTP-client denial of service, crash, milter, TLS, and SMTPUTF8 fixes. Review the linked announcement for branch-specific details and the TLS protocol-bound syntax change. |
<!-- postfix-update:end -->
