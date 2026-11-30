#!/bin/sh
# Generate/validate an SBOM and enforce the vulnerability policy with Trivy.
# Missing scanners, execution errors, malformed output, and HIGH/CRITICAL
# findings all fail closed. See scripts/scan.py for the report validator.
#
# Usage: scripts/scan.sh [image-ref]
# Environment: IMAGE, SCAN_OUTPUT_DIR, SCAN_IMAGE_SOURCE (docker|remote),
# SCAN_REQUIRE_DIGEST (true|false), TRIVY_VERSION, TRIVY_SHA256 and
# TRIVY_CACHE_DIR (optional exact version, binary checksum and cache path).
set -eu

script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
image=${1:-${IMAGE:-}}
if [ -z "$image" ]; then
    if [ -f "$script_dir/manifest.py" ]; then
        version=$(python3 "$script_dir/manifest.py" latest-version)
        image="jenserat/postfix:${version}-bootstrap"
    else
        image="jenserat/postfix:latest"
    fi
fi

outdir=${SCAN_OUTPUT_DIR:-$(mktemp -d /tmp/postfix-scan.XXXXXX)}
set -- --image "$image" --output-dir "$outdir"
if [ -n "${SCAN_IMAGE_SOURCE:-}" ]; then
    set -- "$@" --image-source "$SCAN_IMAGE_SOURCE"
fi
if [ "${SCAN_REQUIRE_DIGEST:-false}" = "true" ]; then
    set -- "$@" --require-digest
fi

exec python3 "$script_dir/scan.py" "$@"
