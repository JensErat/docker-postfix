#!/bin/sh
# No-token, no-network functional test for scripts/fetch-postfix.sh.
#
# Real GnuPG keys and signatures are generated in a temporary home. A curl shim
# serves fixtures and rejects anything except HTTPS-only download options.
set -eu

repo=$(
    unset CDPATH
    cd -- "$(dirname -- "$0")/.." && pwd
)
tmp_root=${TMPDIR:-/tmp}
[ -d /tmp/opencode ] && tmp_root=/tmp/opencode
work=$(mktemp -d "$tmp_root/fetch-postfix-test.XXXXXX")
gnupg=$work/gnupg
mkdir -p "$gnupg" "$work/bin" "$work/fixtures/official"
chmod 0700 "$gnupg"
export LC_ALL=C GNUPGHOME="$gnupg"

cleanup() {
    gpgconf --homedir "$gnupg" --kill all >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT HUP INT TERM

fail() {
    echo "fetch-postfix test failed: $*" >&2
    exit 1
}

for tool in gpg gpgconf sha256sum awk grep cp; do
    command -v "$tool" >/dev/null 2>&1 || fail "missing required tool: $tool"
done

version=3.11.999
mirror=https://postfix.invalid/postfix-release
payload=$work/fixtures/official/postfix-$version.tar.gz
printf 'scratch Postfix source payload\n' > "$payload"

gpg --batch --pinentry-mode loopback --passphrase '' \
    --quick-generate-key 'Trusted Postfix Test <trusted@example.invalid>' ed25519 sign 0 \
    >/dev/null 2>&1
gpg --batch --pinentry-mode loopback --passphrase '' \
    --quick-generate-key 'Untrusted Postfix Test <attacker@example.invalid>' ed25519 sign 0 \
    >/dev/null 2>&1
trusted_fingerprint=$(gpg --batch --with-colons --fingerprint 'trusted@example.invalid' 2>/dev/null |
    awk -F: '$1 == "fpr" { print $10; exit }')
attacker_fingerprint=$(gpg --batch --with-colons --fingerprint 'attacker@example.invalid' 2>/dev/null |
    awk -F: '$1 == "fpr" { print $10; exit }')
[ -n "$trusted_fingerprint" ] || fail 'trusted fingerprint is empty'
[ -n "$attacker_fingerprint" ] || fail 'attacker fingerprint is empty'
[ "$trusted_fingerprint" != "$attacker_fingerprint" ] || fail 'test keys have the same fingerprint'

# Both keys are in the keyring: the wrong-signer case must fail because of the
# VALIDSIG fingerprint binding, not merely because the key is unknown.
gpg --batch --export "$trusted_fingerprint" > "$work/keyring.gpg"
gpg --batch --export "$attacker_fingerprint" >> "$work/keyring.gpg"

gpg --batch --yes --local-user "$trusted_fingerprint" \
    --detach-sign --output "$payload.gpg2" "$payload"
gpg --batch --yes --local-user "$attacker_fingerprint" \
    --detach-sign --output "$work/attacker.gpg2" "$payload"

cat > "$work/bin/curl" <<'EOF'
#!/bin/sh
# Fixture curl: require HTTPS-only options and serve local fixture files.
proto=
redirect=
output=
url=
while [ $# -gt 0 ]; do
    case "$1" in
        --proto) proto=$2; shift 2 ;;
        --proto-redir) redirect=$2; shift 2 ;;
        --output) output=$2; shift 2 ;;
        --retry) shift 2 ;;
        --fail|--silent|--show-error|--location) shift ;;
        -*) echo "curl shim: unexpected option: $1" >&2; exit 1 ;;
        *) url=$1; shift ;;
    esac
done
[ "$proto" = "=https" ] || { echo "curl shim: missing --proto '=https'" >&2; exit 1; }
[ "$redirect" = "=https" ] || { echo "curl shim: missing --proto-redir '=https'" >&2; exit 1; }
case "$url" in
    "$FIXTURE_MIRROR"/official/*) file=$FIXTURE_DIR/${url#"$FIXTURE_MIRROR"/} ;;
    *) echo "curl shim: unexpected URL: $url" >&2; exit 1 ;;
esac
[ -f "$file" ] || { echo "curl shim: missing fixture: $file" >&2; exit 1; }
cp "$file" "$output"
EOF
chmod +x "$work/bin/curl"
export PATH="$work/bin:$PATH"
export FIXTURE_MIRROR="$mirror" FIXTURE_DIR="$work/fixtures"
export POSTFIX_MIRROR="$mirror"
export POSTFIX_KEYRING="$work/keyring.gpg"
export POSTFIX_FINGERPRINT="$trusted_fingerprint"

destination=$work/postfix.tar.gz
run() {
    sh "$repo/scripts/fetch-postfix.sh" "$version" "$destination" >"$work/stdout" 2>"$work/stderr"
}
expect_failure() {
    name=$1
    expected=$2
    if run; then
        fail "$name unexpectedly succeeded"
    fi
    grep -q "$expected" "$work/stderr" ||
        fail "$name failed without $expected: $(cat "$work/stderr")"
    echo "ok - $name fails closed"
}
reset() {
    rm -f "$destination" "$destination.gpg2"
    printf 'scratch Postfix source payload\n' > "$payload"
    gpg --batch --yes --local-user "$trusted_fingerprint" \
        --detach-sign --output "$payload.gpg2" "$payload"
}

# The shim itself enforces the HTTPS-only contract.
if "$work/bin/curl" --output "$work/unused" "$mirror/official/postfix-$version.tar.gz" 2>/dev/null; then
    fail 'curl shim accepted a call without HTTPS-only options'
fi

run
sha256=$(sha256sum "$payload" | awk '{print $1}')
grep -q "verified postfix-$version.tar.gz ($sha256)" "$work/stdout" ||
    fail "success output did not report the verified digest: $(cat "$work/stdout")"
echo "ok - trusted signature verifies and reports the digest"

reset
printf 'tampered\n' >> "$payload"
expect_failure 'tampered signature' 'upstream signature verification failed'

reset
cp "$work/attacker.gpg2" "$payload.gpg2"
expect_failure 'wrong signer' 'unexpected upstream signer'

reset
if POSTFIX_FINGERPRINT="$attacker_fingerprint" run; then
    fail 'fingerprint mismatch unexpectedly succeeded'
fi
grep -q 'unexpected upstream signer' "$work/stderr" ||
    fail "fingerprint mismatch failed for an unexpected reason: $(cat "$work/stderr")"
echo "ok - fingerprint mismatch fails closed"

echo 'Postfix source fetch functional tests passed (no token, no network)'
