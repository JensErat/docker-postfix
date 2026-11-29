#!/bin/sh
# Download a Postfix source tarball and verify its checksum and GPG signature.
set -eu

version=$1
expected_sha256=$2
destination=$3
mirror=${POSTFIX_MIRROR:-https://postfix.mirrors.ovh.net/postfix-release}
keyring=${POSTFIX_KEYRING:-/tmp/wietse.gpg}
expected_fingerprint=${POSTFIX_FINGERPRINT:-622C7C012254C186677469C50C0B590E80CA15A7}

curl --fail --silent --show-error --location --retry 3 \
    --output "$destination" \
    "$mirror/official/postfix-$version.tar.gz"
curl --fail --silent --show-error --location --retry 3 \
    --output "$destination.gpg2" \
    "$mirror/official/postfix-$version.tar.gz.gpg2"

printf '%s  %s\n' "$expected_sha256" "$destination" | sha256sum --check --status

gpg --batch --no-default-keyring --keyring "$keyring" \
    --verify "$destination.gpg2" "$destination" >/dev/null 2>&1

actual_fingerprint=$(gpg --batch --no-default-keyring --keyring "$keyring" \
    --with-colons --fingerprint | awk -F: '$1 == "fpr" { print $10; exit }')
if [ "$actual_fingerprint" != "$expected_fingerprint" ]; then
    echo "unexpected upstream signing key: $actual_fingerprint" >&2
    exit 1
fi

echo "verified postfix-$version.tar.gz ($expected_sha256)"
