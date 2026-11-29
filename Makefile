BASE_IMAGE ?= debian:13-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
VERSION := $(shell python3 scripts/manifest.py latest-version)
SHA256 := $(shell python3 scripts/manifest.py latest-sha256)
IMAGE ?= jenserat/postfix:$(VERSION)-bootstrap

.PHONY: all check build e2e test clean

all: check build

check:
	python3 -m py_compile scripts/manifest.py scripts/tags.py tests/smtp_sink.py
	python3 scripts/manifest.py check
	python3 scripts/tags.py --self-test
	sh -n scripts/fetch-postfix.sh scripts/docker-entrypoint.sh tests/e2e.sh

build:
	DOCKER_BUILDKIT=1 docker build \
		--build-arg BASE_IMAGE="$(BASE_IMAGE)" \
		--build-arg POSTFIX_VERSION="$(VERSION)" \
		--build-arg POSTFIX_SHA256="$(SHA256)" \
		--tag "$(IMAGE)" \
		.

e2e:
	tests/e2e.sh "$(IMAGE)"

test: check build e2e

clean:
	rm -rf scripts/__pycache__ tests/__pycache__
