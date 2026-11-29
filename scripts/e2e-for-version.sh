#!/bin/sh
# Run tests/e2e.sh against an image of one specific supported Postfix version.
#
# tests/e2e.sh asserts the image version against `manifest.py latest-version`,
# which only matches the newest release. For a matrix build we also need to
# validate older releases, so this helper gives e2e.sh a private workspace
# whose manifest contains only the version under test. The working tree is
# never modified.
set -eu

repo=$(
    unset CDPATH
    cd -- "$(dirname -- "$0")/.." && pwd
)
version=${1:?usage: e2e-for-version.sh <version> <image-ref>}
image=${2:?usage: e2e-for-version.sh <version> <image-ref>}

tmp_root=${TMPDIR:-/tmp}
[ -d /tmp/opencode ] && tmp_root=/tmp/opencode
tmp=$(mktemp -d "$tmp_root/postfix-e2e-version.XXXXXX")
trap 'rm -rf "$tmp"' EXIT INT TERM

mkdir -p "$tmp/scripts" "$tmp/versions" "$tmp/tests" "$tmp/config" "$tmp/keys"
cp "$repo/scripts/manifest.py" "$tmp/scripts/manifest.py"
cp "$repo/keys/wietse.gpg" "$tmp/keys/wietse.gpg"
cp "$repo/tests/e2e.sh" "$tmp/tests/e2e.sh"
cp "$repo/tests/smtp_sink.py" "$tmp/tests/smtp_sink.py"
cp "$repo/config/main.cf" "$tmp/config/main.cf"

python3 - "$repo/versions/postfix.json" "$tmp/versions/postfix.json" "$version" <<'PY'
import json
import sys

source, destination, version = sys.argv[1], sys.argv[2], sys.argv[3]
with open(source, encoding="utf-8") as handle:
    data = json.load(handle)
matches = [
    release for release in data["releases"]
    if release.get("supported") and release["version"] == version
]
if len(matches) != 1:
    raise SystemExit(
        f"expected exactly one supported release for {version}, found {len(matches)}"
    )
single = dict(data)
single["releases"] = matches
single["defaultBranch"] = matches[0]["branch"]
with open(destination, "w", encoding="utf-8") as handle:
    json.dump(single, handle, indent=2)
PY

cd "$tmp"
sh tests/e2e.sh "$image"
