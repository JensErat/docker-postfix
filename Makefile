BASE_IMAGE ?= debian:13-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
MANIFEST := python3 scripts/manifest.py
TAGS := python3 scripts/tags.py
FIRST_TAG := python3 -c 'import json,sys; print(json.load(sys.stdin)[0])'
VERSION := $(shell $(MANIFEST) latest-version)
SHA256 := $(shell $(MANIFEST) latest-sha256)
MIRROR := $(shell $(MANIFEST) source-base-url)
KEY_FILE := $(shell $(MANIFEST) source-gpg-key)
FINGERPRINT := $(shell $(MANIFEST) source-gpg-fingerprint)
IMAGE ?= jenserat/postfix:$(VERSION)-bootstrap
# Keep the initial target unchanged. Override for native or emulated arm64 runs.
PLATFORM ?= linux/amd64

# Local matrix settings; CI can override these per run.
IMAGE_PREFIX ?= jenserat/postfix
RUN_NUMBER ?= 1
RUN_ATTEMPT ?= 1

# Emits one line per supported release: <version> <branch> <sha256>.
# Keep this as a command, not a $(shell ...) result: make collapses newlines
# in shell output, which would merge every release into a single line.
MATRIX_CMD = $(MANIFEST) list-supported | python3 -c 'import json,sys; print("\n".join("{} {} {}".format(r["version"], r["branch"], r["sha256"]) for r in json.load(sys.stdin)))'

.PHONY: all check build e2e e2e-cancellation e2e-tls scan test build-all e2e-all clean

# test has explicit prerequisites; do not let `make -j` race E2E ahead of build
# or run the Docker-based phases concurrently.
.NOTPARALLEL: test

all: check build

check:
	python3 -m py_compile scripts/manifest.py scripts/tags.py scripts/check-upstream.py scripts/check-license.py scripts/scan.py scripts/check-readme.py scripts/check-changelog.py scripts/release-notes.py tests/smtp_sink.py tests/e2e-cancellation.py .github/scripts/flavor_targets.py .github/scripts/matrix.py .github/scripts/check-pr-title.py .github/scripts/publish-matrix.py .github/scripts/promote-tags.py .github/scripts/check-publish-workflow.py .github/scripts/check-runner-parity.py
	python3 scripts/manifest.py check
	python3 scripts/manifest.py self-test
	python3 scripts/check-license.py
	python3 scripts/check-license.py --self-test
	python3 scripts/check-readme.py
	python3 scripts/check-readme.py --self-test
	python3 scripts/check-changelog.py
	python3 scripts/check-changelog.py --self-test
	python3 scripts/release-notes.py --self-test
	python3 scripts/tags.py --self-test
	python3 scripts/check-upstream.py --self-test
	python3 .github/scripts/matrix.py --self-test
	python3 .github/scripts/publish-matrix.py --self-test
	python3 .github/scripts/promote-tags.py --self-test
	python3 .github/scripts/check-publish-workflow.py --self-test
	python3 .github/scripts/check-runner-parity.py
	python3 .github/scripts/check-runner-parity.py --self-test
	python3 scripts/scan.py --self-test
	@set -eu; for script in \
		scripts/fetch-postfix.sh \
		scripts/docker-entrypoint.sh \
		scripts/e2e-for-version.sh \
		scripts/scan.sh \
		tests/e2e.sh \
		tests/e2e-tls.sh \
		tests/e2e-proc-parse-self-test.sh \
		tests/verify-postfix-upgrade.sh; do \
		sh -n "$$script"; \
	done
	sh tests/e2e-proc-parse-self-test.sh
	@set -eu; \
	platform=linux/arm64; \
	for target in build build-all; do \
		case "$$target" in build) expected=1 ;; build-all) expected=2 ;; esac; \
		count=$$($(MAKE) --no-print-directory -n "$$target" PLATFORM="$$platform" \
			| grep -c -- "--platform \"$$platform\""); \
		[ "$$count" -eq "$$expected" ] || { \
			echo "platform check: $$target emitted $$count platform flags, expected $$expected" >&2; \
			exit 1; \
		}; \
	done; \
	for target in e2e e2e-tls scan e2e-all; do \
		$(MAKE) --no-print-directory -n "$$target" PLATFORM="$$platform" \
			| grep -q -- "DOCKER_DEFAULT_PLATFORM=\"$$platform\"" || { \
			echo "platform check: $$target does not set DOCKER_DEFAULT_PLATFORM" >&2; \
			exit 1; \
		}; \
	done; \
	echo "platform plumbing checks passed"

build:
	DOCKER_BUILDKIT=1 docker build \
		--platform "$(PLATFORM)" \
		--build-arg BASE_IMAGE="$(BASE_IMAGE)" \
		--build-arg POSTFIX_VERSION="$(VERSION)" \
		--build-arg POSTFIX_SHA256="$(SHA256)" \
		--build-arg POSTFIX_MIRROR="$(MIRROR)" \
		--build-arg POSTFIX_KEY_FILE="$(KEY_FILE)" \
		--build-arg POSTFIX_FINGERPRINT="$(FINGERPRINT)" \
		--target runtime \
		--tag "$(IMAGE)" \
		.

e2e:
	DOCKER_DEFAULT_PLATFORM="$(PLATFORM)" tests/e2e.sh "$(IMAGE)"

e2e-cancellation:
	tests/e2e-cancellation.py "$(IMAGE)"

e2e-tls:
	DOCKER_DEFAULT_PLATFORM="$(PLATFORM)" tests/e2e-tls.sh "$(IMAGE)"

scan:
	DOCKER_DEFAULT_PLATFORM="$(PLATFORM)" scripts/scan.sh "$(IMAGE)"

test: check build e2e e2e-cancellation e2e-tls scan

# Build every supported release in both flavors. Tags come from tags.py and
# stay SemVer-compatible; no mutable or branch-level dev aliases are added.
build-all:
	@set -eu; \
	matrix=$$($(MATRIX_CMD)); \
	[ -n "$$matrix" ] || { echo "empty or failed supported-version matrix" >&2; exit 1; }; \
	printf '%s\n' "$$matrix" | while read -r version branch sha256; do \
		[ -n "$$version" ] || continue; \
		standard_tag=$$($(TAGS) --version "$$version" --flavor standard --branch "$$branch" \
			--run-number $(RUN_NUMBER) --run-attempt $(RUN_ATTEMPT) | $(FIRST_TAG)); \
		dev_tag=$$($(TAGS) --version "$$version" --flavor dev --branch "$$branch" \
			--run-number $(RUN_NUMBER) --run-attempt $(RUN_ATTEMPT) | $(FIRST_TAG)); \
		echo "==> $(IMAGE_PREFIX):$$standard_tag (standard / runtime target)"; \
		DOCKER_BUILDKIT=1 docker build \
			--platform "$(PLATFORM)" \
			--build-arg BASE_IMAGE="$(BASE_IMAGE)" \
			--build-arg POSTFIX_VERSION="$$version" \
			--build-arg POSTFIX_SHA256="$$sha256" \
			--build-arg POSTFIX_MIRROR="$(MIRROR)" \
			--build-arg POSTFIX_KEY_FILE="$(KEY_FILE)" \
			--build-arg POSTFIX_FINGERPRINT="$(FINGERPRINT)" \
			--target runtime \
			--tag "$(IMAGE_PREFIX):$$standard_tag" \
			.; \
		echo "==> $(IMAGE_PREFIX):$$dev_tag (dev target)"; \
		DOCKER_BUILDKIT=1 docker build \
			--platform "$(PLATFORM)" \
			--build-arg BASE_IMAGE="$(BASE_IMAGE)" \
			--build-arg POSTFIX_VERSION="$$version" \
			--build-arg POSTFIX_SHA256="$$sha256" \
			--build-arg POSTFIX_MIRROR="$(MIRROR)" \
			--build-arg POSTFIX_KEY_FILE="$(KEY_FILE)" \
			--build-arg POSTFIX_FINGERPRINT="$(FINGERPRINT)" \
			--target dev \
			--tag "$(IMAGE_PREFIX):$$dev_tag" \
			.; \
	done

# e2e.sh asserts against `manifest.py latest-version`, so run it through the
# per-version helper to validate older releases against their own version.
e2e-all: build-all
	@set -eu; \
	matrix=$$($(MATRIX_CMD)); \
	[ -n "$$matrix" ] || { echo "empty or failed supported-version matrix" >&2; exit 1; }; \
	printf '%s\n' "$$matrix" | while read -r version branch sha256; do \
		[ -n "$$version" ] || continue; \
		standard_tag=$$($(TAGS) --version "$$version" --flavor standard --branch "$$branch" \
			--run-number $(RUN_NUMBER) --run-attempt $(RUN_ATTEMPT) | $(FIRST_TAG)); \
		DOCKER_DEFAULT_PLATFORM="$(PLATFORM)" \
			sh scripts/e2e-for-version.sh "$$version" "$(IMAGE_PREFIX):$$standard_tag"; \
	done

clean:
	rm -rf scripts/__pycache__ tests/__pycache__ .github/scripts/__pycache__
