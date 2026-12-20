# AGENTS.md

## Project

This repository builds containerized Postfix images directly from verified upstream source tarballs. The initial platform is `linux/amd64`; `linux/arm64` is a recorded follow-up target.

Supported upstream branches are defined in `versions/postfix.json`. Do not add out-of-support Postfix branches without an explicit decision.

## Golden path

```sh
make check           # manifest, tag, shell, and Python validation
make build           # build the current standard image
make e2e             # run the isolated SMTP end-to-end test
make e2e-cancellation # prove INT/TERM cleanup against the built image
make e2e-tls         # run STARTTLS and mandatory-encryption tests
make scan            # run the SBOM and vulnerability scan
make test            # all of the above, serially
```

Use `docker buildx` for publishing work. Use plain `make build` for local iteration.
`PLATFORM` defaults to `linux/amd64`; override it for native or emulated arm64
builds and tests. See `docs/platforms.md` for the remaining acceptance gates.

## Repository map

- `Dockerfile` — multi-stage source build and runtime image
- `versions/postfix.json` — supported releases, checksums, and signer metadata
- `keys/wietse.gpg` — pinned upstream signing key
- `scripts/manifest.py` — manifest reader/validator and build-matrix source
- `scripts/tags.py` — SemVer-compatible tag generator
- `scripts/fetch-postfix.sh` — HTTPS-only signed source downloader
- `.github/scripts/flavor_targets.py` — shared CI/publishing flavor-target map
- `.github/workflows/renovate-checksum.yml` — CI-owned Postfix checksum verification
- `renovate.json` — root Renovate configuration for the central instance
- `tests/verify-postfix-upgrade.sh` — no-token GPG/checksum fail-closed test
- `docs/renovate.md` — Renovate configuration, checksum workflow, and live-update gates
- `scripts/docker-entrypoint.sh` — foreground runtime entrypoint
- `scripts/scan.sh` / `scripts/scan.py` — SBOM + report-only vulnerability scanner
- `scripts/release-notes.py` — GitHub Release notes from `CHANGELOG.md` + image digest
- `config/` — Postfix configuration mounted into the image
- `tests/` — end-to-end harness and SMTP sink
- `.github/workflows/publish.yml` — digest-first GHCR publishing, attestations, alias promotion, scheduled no-cache rebuilds, GitHub Releases
- `.github/workflows/arm64.yml` — manual native arm64 build/E2E validation; no publication
- `docs/platforms.md` — platform configuration, base-index evidence, and release gates
- `LICENSE` — upstream dual-license text
- `NOTICE` — attribution and source-availability notice

## Contracts

Do not change these interfaces without updating tests and documentation:

- `python3 scripts/manifest.py latest-version`
- `python3 scripts/manifest.py latest-sha256`
- `python3 scripts/tags.py --version ... --flavor ... --branch ... --run-number ... --run-attempt ... [--mode build|all]`
- `tests/e2e.sh <image-ref>`
- `sh tests/verify-postfix-upgrade.sh` (no token or network required)
- Docker build arguments `BASE_IMAGE`, `POSTFIX_VERSION`, and `POSTFIX_SHA256`
- Make targets `check`, `build`, `e2e`, `e2e-cancellation`, `e2e-tls`, `scan`, and `test`

## Change rules

- Use Conventional Commits, for example `feat(build): add Postfix 3.10` or `fix(runtime): preserve queue permissions`.
- Keep one owner per write-critical file. Do not concurrently edit `Dockerfile`, `Makefile`, or workflow files in different agents.
- Update source versions through `versions/postfix.json`; never hand-edit checksums without verifying the upstream signature.
- Keep GPG and SHA-256 verification fail-closed. Source downloads and redirects
  must remain HTTPS-only; bind signature checks to the signer's `VALIDSIG`
  fingerprint, not merely to a key present in the keyring.
- Renovate runs from the organization's central instance: keep its
  configuration in the root `renovate.json`, never add post-upgrade commands
  (checksum updates run in `.github/workflows/renovate-checksum.yml`), and do
  not rely on automerge before `ci-success` is required on the target branch.
  See `docs/renovate.md` for the live-update safety gates.
- Publishing scans must use pinned Trivy against the exact pushed digest and
  verify the report target against that digest. Missing scanners,
  execution/schema/target/DB-metadata failures, and unknown severities fail;
  CVE findings are report-only; per-matrix reports must retain the scanned
  reference, `ignore_unfixed=false`, and vulnerability-DB age.
- Do not install a distro Postfix package. Build from upstream source.
- Do not run Postfix as a non-root container user; the upstream master starts privileged and drops privileges for workers.
- Do not use `--privileged`, host mounts, or the Docker socket.
- Do not add generic `dev` or branch-level `3.11-dev` tags; dev tags must remain SemVer-compatible.
- Do not move mutable registry aliases from build jobs. Publishing owns alias promotion.
- Update `README.md`, `AGENTS.md`, and tests when behavior changes.
- Search Hindsight pages before non-trivial changes. Correct stale memory with a `Correction:` document when verified wrong.

## Parallel work

Always start new feature work from the latest `origin/main` (`git fetch origin`
first, then branch from `origin/main`), never from a stale local `main`.

Milestone 1 is bootstrap-only and owned by the lead. Later milestones may use separate worktrees with disjoint write scopes. Every delegated task must return changed files, tests run, commits created, and unresolved risks.
