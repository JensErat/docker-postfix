#!/bin/sh
# Download a Postfix source tarball and verify its GPG signature.
set -eu

version=$1
destination=$2
mirror=${POSTFIX_MIRROR:-https://postfix.mirrors.ovh.net/postfix-release}
keyring=${POSTFIX_KEYRING:-/tmp/wietse.gpg}
expected_fingerprint=${POSTFIX_FINGERPRINT:-622C7C012254C186677469C50C0B590E80CA15A7}

curl --fail --silent --show-error --location --retry 3 \
    --proto '=https' --proto-redir '=https' \
    --output "$destination" \
    "$mirror/official/postfix-$version.tar.gz"
curl --fail --silent --show-error --location --retry 3 \
    --proto '=https' --proto-redir '=https' \
    --output "$destination.gpg2" \
    "$mirror/official/postfix-$version.tar.gz.gpg2"

if ! status=$(gpg --batch --no-default-keyring --keyring "$keyring" \
    --status-fd 1 --verify "$destination.gpg2" "$destination" 2>/dev/null); then
    echo "upstream signature verification failed" >&2
    exit 1
fi

# Bind the check to the signer of this signature, not merely to a key present
# in the keyring.
actual_fingerprint=$(printf '%s\n' "$status" | awk '$1 == "[GNUPG:]" && $2 == "VALIDSIG" { print $3; exit }')
if [ "$actual_fingerprint" != "$expected_fingerprint" ]; then
    echo "unexpected upstream signer: $actual_fingerprint" >&2
    exit 1
fi

actual_sha256=$(sha256sum "$destination" | awk '{print $1}')
echo "verified postfix-$version.tar.gz ($actual_sha256)"
