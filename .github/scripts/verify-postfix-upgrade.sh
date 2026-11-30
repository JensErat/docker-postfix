#!/bin/sh
# Verify a proposed Postfix version bump before Renovate commits it.
#
# Called by the postUpgradeTasks entry in .github/renovate.json5:
#   sh .github/scripts/verify-postfix-upgrade.sh <new-version> versions/postfix.json
#
# Download, GPG-verify against the pinned key, compute the SHA-256, and only
# then write the checksum into the manifest. A failed verification leaves the
# manifest untouched and fails the Renovate task.
set -eu

version=${1:-}
manifest=${2:-versions/postfix.json}
mirror=${POSTFIX_MIRROR:-https://postfix.mirrors.ovh.net/postfix-release}
keyring=${POSTFIX_KEYRING:-keys/wietse.gpg}
fingerprint=${POSTFIX_FINGERPRINT:-622C7C012254C186677469C50C0B590E80CA15A7}

if ! printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
    echo "invalid Postfix version: $version" >&2
    exit 1
fi
if [ ! -f "$keyring" ]; then
    echo "missing pinned signing key: $keyring" >&2
    exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT HUP INT TERM
cp "$keyring" "$work/keyring.gpg"

curl --fail --silent --show-error --location --retry 3 \
    --proto '=https' --proto-redir '=https' \
    --output "$work/postfix.tar.gz" \
    "$mirror/official/postfix-$version.tar.gz"
curl --fail --silent --show-error --location --retry 3 \
    --proto '=https' --proto-redir '=https' \
    --output "$work/postfix.tar.gz.gpg2" \
    "$mirror/official/postfix-$version.tar.gz.gpg2"

# Bind the pinned fingerprint to VALIDSIG, not merely to a key present in the
# keyring: a wrong signer must fail even when the expected key is also present.
if ! status=$(gpg --batch --no-default-keyring --keyring "$work/keyring.gpg" \
    --status-fd 1 --verify "$work/postfix.tar.gz.gpg2" "$work/postfix.tar.gz" 2>/dev/null); then
    echo "GPG signature verification failed for postfix-$version.tar.gz" >&2
    exit 1
fi
actual_fingerprint=$(printf '%s\n' "$status" | \
    awk '$1 == "[GNUPG:]" && $2 == "VALIDSIG" { print $3; exit }')
if [ "$actual_fingerprint" != "$fingerprint" ]; then
    echo "unexpected upstream signer: $actual_fingerprint" >&2
    exit 1
fi

sha256=$(sha256sum "$work/postfix.tar.gz" | awk '{print $1}')

python3 - "$manifest" "$version" "$sha256" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
version = sys.argv[2]
sha256 = sys.argv[3]
data = json.loads(path.read_text(encoding="utf-8"))
matches = [entry for entry in data.get("releases", []) if entry.get("version") == version]
if len(matches) != 1:
    raise SystemExit(f"expected one manifest entry for {version}, found {len(matches)}")
entry = matches[0]
branch = ".".join(version.split(".")[:2])
if entry.get("branch") != branch:
    raise SystemExit(f"branch mismatch for {version}: {entry.get('branch')!r} != {branch!r}")
entry["sha256"] = sha256
path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

echo "verified postfix-$version.tar.gz ($sha256); updated $manifest"
