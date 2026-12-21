# Platforms

## Status

`linux/amd64` remains the default and initial image target. `linux/arm64` has
opt-in build/test plumbing and a manual native CI workflow, but
it is **not yet accepted for publication**. This preparation does not enable
live multi-architecture publishing, create a combined OCI index, or move any
mutable alias.

Issue #6 is therefore partially handled: platform selection and validation are
ready; native acceptance and release integration are still gated.

## Pinned base image

The `BASE_IMAGE` pin in the [`Dockerfile`](../Dockerfile) (which the
[`Makefile`](../Makefile) reads) is an OCI **index** digest, not an
architecture-specific manifest digest:

```text
debian:13.8-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
```

Registry inspection on 2026-12-21 confirmed:

| Property | Value |
| --- | --- |
| Media type | `application/vnd.oci.image.index.v1+json` |
| Index digest | `sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979` |
| `linux/amd64` manifest | `sha256:110eb7328fd5fe79e6ffe98b9049db1d444f645f6978f5b3575aefdf998d4dea` |
| `linux/arm64/v8` manifest | `sha256:ce37a7687975666b0c8a9df65d81d466f03c8bc7296f4e1d36ecc5e4a592e0e7` |

Reproduce the inspection with:

```sh
docker buildx imagetools inspect \
  debian:13.8-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
```

The index also contains `unknown/unknown` attestation manifests. Those are not
platform images and are ignored when checking for `amd64` and `arm64`.

Both Dockerfile stages use the selected target-platform base. They must not use
`BUILDPLATFORM`: Postfix and its runtime libraries are compiled and packaged for
the same target architecture. The Dockerfile uses no architecture-specific
package names or paths.

## Local builds and tests

`PLATFORM` defaults to `linux/amd64`, so existing commands keep their behavior.
Override it for a native arm64 machine or an explicitly configured emulator:

```sh
# Existing default: linux/amd64
make build
make test

# Native arm64
make build PLATFORM=linux/arm64 IMAGE=postfix:arm64
make e2e PLATFORM=linux/arm64 IMAGE=postfix:arm64
make e2e-tls PLATFORM=linux/arm64 IMAGE=postfix:arm64
make scan PLATFORM=linux/arm64 IMAGE=postfix:arm64
make test PLATFORM=linux/arm64 IMAGE=postfix:arm64

# Every supported release, both standard and dev flavors
make build-all PLATFORM=linux/arm64
make e2e-all PLATFORM=linux/arm64
```

The Makefile passes `--platform` to every image build. Test targets export
`DOCKER_DEFAULT_PLATFORM`, so Docker also selects the same platform for helper
containers used by the E2E and TLS suites. Matrix tags do not encode an
architecture; use a distinct `IMAGE_PREFIX` if both platform builds must remain
available locally under different tags. Direct test invocations can use the
same environment variable:

```sh
DOCKER_DEFAULT_PLATFORM=linux/arm64 tests/e2e.sh postfix:arm64
```

An amd64 host needs a working arm64 binfmt/QEMU setup for cross-platform runs.
This repository does not install or enable emulation. QEMU can catch build and
runtime portability problems, but it is not the final arm64 acceptance gate.

## Manual native CI

`.github/workflows/arm64.yml` is `workflow_dispatch` only. Run it from the
Actions tab or with:

```sh
gh workflow run arm64.yml
```

The workflow:

- requires `ubuntu-24.04-arm` and verifies both the host and Docker daemon report
  `aarch64`, so an x86 runner with QEMU cannot satisfy the native check;
- rechecks that the pinned base index contains both `linux/amd64` and
  `linux/arm64`;
- derives the full standard/dev, supported-version matrix from the existing
  manifest and matrix helper;
- builds each image locally for `linux/arm64`, verifies its architecture and
  Postfix version, and runs the existing E2E and TLS suites;
- runs the existing advisory SBOM/vulnerability scan and uploads available scan
  evidence;
- uses only `contents: read`, with no login, push output, attestation, or
  promotion step.

A successful run produces an `arm64-validation` check for that workflow run. It
is intentionally not part of the pull-request `ci-success` aggregate and does
not authorize publication.

## Remaining gates

Full issue #6 acceptance and combined-index promotion remain blocked on all of
the following:

| Gate | Required before multi-architecture publication |
| --- | --- |
| #4 — stable publishing | Immutable digest-first GHCR publication, attestations, full-matrix failure handling, and base-image updates are pinned in the Dockerfile and published on merge; native arm64 must still pass before multi-arch promotion. |
| #19 — promotion safety | Prevent backward alias movement and provide an explicit, guarded rollback mode. |
| #14 — report-only scanning | Scan the exact pushed digest with a pinned scanner; fail on missing tools, malformed output, and scanner-quality violations; retain CVE findings in artifacts without blocking. |
| Native arm64 validation | Run the manual workflow successfully for every supported standard and dev image, including E2E, TLS, SBOM, and vulnerability policy. |

Only after both architectures pass build, E2E, SBOM, and vulnerability checks
may release work create a combined OCI index. Mutable alias promotion must wait
for that same two-architecture result. Neither `publish.yml` nor
`promote-tags.py` is changed by this preparation.

## Acceptance checklist

- [x] Pinned Debian base digest is verified as a multi-architecture OCI index.
- [x] Platform selection is configurable while `linux/amd64` remains the
  default.
- [x] Local build, E2E, TLS, scan, and matrix targets accept `PLATFORM`.
- [x] Manual native arm64 build/E2E workflow is prepared without publication.
- [ ] Native arm64 workflow passes for every supported standard and dev image.
- [ ] Arm64 SBOM and vulnerability scans pass the issue #14 policy.
- [ ] GHCR exposes a combined amd64/arm64 OCI index.
- [ ] Alias promotion cannot complete with only one architecture successful.
