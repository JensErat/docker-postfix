#!/bin/sh
# No-token, no-network functional test for the inline Renovate checksum
# workflow. The resolver and updater blocks are extracted from
# .github/workflows/renovate-checksum.yml, real GnuPG signatures are generated
# in a temporary home, and a curl shim supplies fixtures while rejecting
# anything except HTTPS-only options.
set -eu

repo=$(
    unset CDPATH
    cd -- "$(dirname -- "$0")/.." && pwd
)
tmp_root=${TMPDIR:-/tmp}
[ -d /tmp/opencode ] && tmp_root=/tmp/opencode
work=$(mktemp -d "$tmp_root/postfix-upgrade-test.XXXXXX")
gnupg=$work/gnupg
workflow=$repo/.github/workflows/renovate-checksum.yml
resolver=$work/bump-resolver.sh
updater=$work/checksum-updater.sh
version=3.11.999
mirror=https://postfix.invalid/postfix-release
manifest=$work/postfix.json
payload=$work/fixtures/official/postfix-$version.tar.gz
trusted_signature=$payload.gpg2
attacker_signature=$work/attacker.gpg2
curl_log=$work/curl.log

cleanup() {
    gpgconf --homedir "$gnupg" --kill all >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT HUP INT TERM

fail() {
    echo "checksum workflow test failed: $*" >&2
    exit 1
}

for tool in gpg gpgconf python3 sha256sum cmp grep; do
    command -v "$tool" >/dev/null 2>&1 || fail "missing required tool: $tool"
done

# The test must not inherit credentials from a workflow or developer shell.
unset RENOVATE_TOKEN GH_TOKEN GITHUB_TOKEN

extract_block() {
    marker=$1
    output=$2
    python3 - "$workflow" "$marker" "$output" <<'PY'
import sys
from pathlib import Path

workflow, marker, output = sys.argv[1:4]
begin = f"# BEGIN {marker}"
end = f"# END {marker}"
block = []
capturing = False
for line in Path(workflow).read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if not capturing:
        if stripped == begin:
            capturing = True
        continue
    if stripped == end:
        break
    block.append(line)
else:
    raise SystemExit(f"missing {begin} or {end} in {workflow}")
if not block:
    raise SystemExit(f"empty {begin} block in {workflow}")
indent = min(len(line) - len(line.lstrip()) for line in block if line.strip())
Path(output).write_text(
    "\n".join(line[indent:] if line.strip() else "" for line in block) + "\n",
    encoding="utf-8",
)
PY
}

extract_block bump-resolver "$resolver"
extract_block checksum-updater "$updater"

mkdir -p "$gnupg" "$work/bin" "$work/fixtures/official"
chmod 0700 "$gnupg"
export LC_ALL=C
export GNUPGHOME="$gnupg"

gpg --batch --pinentry-mode loopback --passphrase '' \
    --quick-generate-key 'Trusted Postfix Test <trusted@example.invalid>' ed25519 sign 0 \
    >/dev/null 2>&1
gpg --batch --pinentry-mode loopback --passphrase '' \
    --quick-generate-key 'Untrusted Postfix Test <attacker@example.invalid>' ed25519 sign 0 \
    >/dev/null 2>&1

trusted_fingerprint=$(gpg --batch --with-colons --fingerprint 'trusted@example.invalid' 2>/dev/null | \
    awk -F: '$1 == "fpr" { print $10; exit }')
attacker_fingerprint=$(gpg --batch --with-colons --fingerprint 'attacker@example.invalid' 2>/dev/null | \
    awk -F: '$1 == "fpr" { print $10; exit }')
[ -n "$trusted_fingerprint" ] || fail 'trusted fingerprint is empty'
[ -n "$attacker_fingerprint" ] || fail 'attacker fingerprint is empty'
[ "$trusted_fingerprint" != "$attacker_fingerprint" ] || fail 'test keys have the same fingerprint'

# Put the expected key first. The old updater inspected the first key in this
# keyring, so an attacker signature would incorrectly pass when both were here.
gpg --batch --export "$trusted_fingerprint" > "$work/keyring.gpg"
gpg --batch --export "$attacker_fingerprint" >> "$work/keyring.gpg"
first_key=$(gpg --batch --no-default-keyring --keyring "$work/keyring.gpg" \
    --with-colons --fingerprint 2>/dev/null | awk -F: '$1 == "fpr" { print $10; exit }')
[ "$first_key" = "$trusted_fingerprint" ] || fail 'expected key is not first in test keyring'

printf 'scratch Postfix source payload\n' > "$payload"
gpg --batch --yes --local-user "$trusted_fingerprint" \
    --detach-sign --output "$trusted_signature" "$payload"
gpg --batch --yes --local-user "$attacker_fingerprint" \
    --detach-sign --output "$attacker_signature" "$payload"
sha256=$(sha256sum "$payload" | awk '{print $1}')

# Two releases: only the 3.11 entry may be bumped by the resolver.
cat > "$work/base.json" <<EOF
{
  "schemaVersion": 1,
  "defaultBranch": "3.11",
  "source": {
    "baseUrl": "$mirror",
    "gpgKey": "keys/wietse.gpg",
    "gpgFingerprint": "$trusted_fingerprint"
  },
  "releases": [
    {
      "branch": "3.11",
      "version": "3.11.8",
      "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
      "supported": true
    },
    {
      "branch": "3.10",
      "version": "3.10.15",
      "sha256": "1111111111111111111111111111111111111111111111111111111111111111",
      "supported": true
    }
  ]
}
EOF
python3 - "$work/base.json" "$work/head.json" <<'PY'
import json
import sys
from pathlib import Path

base_path, head_path = (Path(argument) for argument in sys.argv[1:3])
head = json.loads(base_path.read_text(encoding="utf-8"))
head["releases"][0]["version"] = "3.11.999"
head_path.write_text(json.dumps(head, indent=2) + "\n", encoding="utf-8")
PY

mutate() {
    name=$1
    expression=$2
    python3 - "$work/head.json" "$work/$name.json" "$expression" <<'PY'
import json
import sys
from pathlib import Path

source, output, expression = sys.argv[1:4]
data = json.loads(Path(source).read_text(encoding="utf-8"))
namespace = {"data": data}
exec(expression, namespace)
Path(output).write_text(json.dumps(namespace["data"], indent=2) + "\n", encoding="utf-8")
PY
}

run_resolver() {
    name=$1
    base=$2
    head=$3
    directory=$work/resolve-$name
    rm -rf "$directory"
    mkdir -p "$directory/versions"
    cp "$base" "$directory/base.json"
    cp "$head" "$directory/versions/postfix.json"
    : > "$directory/output"
    set +e
    (
        cd "$directory" &&
            base_manifest=$directory/base.json \
                GITHUB_OUTPUT=$directory/output \
                sh "$resolver"
    ) > "$directory/stdout" 2> "$directory/stderr"
    status=$?
    set -e
    printf '%s' "$status"
}

expect_resolver_failure() {
    name=$1
    mutate "$name" "$2"
    status=$(run_resolver "$name" "$work/base.json" "$work/$name.json")
    [ "$status" -ne 0 ] || fail "resolver accepted $name"
    [ ! -s "$work/resolve-$name/output" ] || fail "resolver wrote outputs for $name"
    echo "ok - resolver rejects $name"
}

status=$(run_resolver success "$work/base.json" "$work/head.json")
[ "$status" -eq 0 ] || {
    cat "$work/resolve-success/stderr" >&2
    fail 'resolver rejected a single patch bump'
}
for expected in \
    'version=3.11.999' \
    'base_sha256=0000000000000000000000000000000000000000000000000000000000000000' \
    'mirror=https://postfix.invalid/postfix-release' \
    'key_file=keys/wietse.gpg' \
    "fingerprint=$trusted_fingerprint"; do
    grep -Fx "$expected" "$work/resolve-success/output" >/dev/null || {
        cat "$work/resolve-success/output" >&2
        fail "resolver did not report $expected"
    }
done
echo 'ok - resolver accepts exactly one patch bump'

expect_resolver_failure support-policy 'data["releases"][0]["supported"] = False'
expect_resolver_failure downgrade 'data["releases"][0]["version"] = "3.11.7"'
status=$(run_resolver no-bump "$work/base.json" "$work/base.json")
[ "$status" -ne 0 ] || fail 'resolver accepted an unchanged manifest'
echo 'ok - resolver rejects no-bump'
expect_resolver_failure source-change 'data["source"]["gpgFingerprint"] = "0" * 40'
expect_resolver_failure two-bumps 'data["releases"][1]["version"] = "3.10.999"'
expect_resolver_failure branch-mismatch 'data["releases"][0]["version"] = "3.12.999"'
expect_resolver_failure removed-release 'del data["releases"][1]'

# A checksum edit without a version bump is a human change, not Renovate's.
python3 - "$work/base.json" "$work/checksum-only.json" <<'PY'
import json
import sys
from pathlib import Path

source, output = (Path(argument) for argument in sys.argv[1:3])
data = json.loads(source.read_text(encoding="utf-8"))
data["releases"][0]["sha256"] = "2" * 64
output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
status=$(run_resolver checksum-only "$work/base.json" "$work/checksum-only.json")
[ "$status" -ne 0 ] || fail 'resolver accepted a checksum-only change'
echo 'ok - resolver rejects checksum-only'

cat > "$work/manifest.original.json" <<EOF
{
  "schemaVersion": 1,
  "defaultBranch": "3.11",
  "source": {
    "baseUrl": "$mirror",
    "gpgKey": "keys/wietse.gpg",
    "gpgFingerprint": "$trusted_fingerprint"
  },
  "releases": [
    {
      "branch": "3.11",
      "version": "$version",
      "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
      "supported": true
    }
  ]
}
EOF
base_sha256=0000000000000000000000000000000000000000000000000000000000000000
cp "$work/manifest.original.json" "$manifest"

cat > "$work/bin/curl" <<'EOF'
#!/bin/sh
set -eu
output=
url=
proto=
proto_redir=
while [ "$#" -gt 0 ]; do
    case $1 in
        --output)
            output=$2
            shift 2
            ;;
        --proto)
            proto=$2
            shift 2
            ;;
        --proto-redir)
            proto_redir=$2
            shift 2
            ;;
        --retry)
            shift 2
            ;;
        --fail|--silent|--show-error|--location)
            shift
            ;;
        https://*)
            url=$1
            shift
            ;;
        *)
            echo "unexpected curl argument: $1" >&2
            exit 1
            ;;
    esac
done
[ "$proto" = '=https' ] || { echo 'curl initial protocol is not HTTPS-only' >&2; exit 1; }
[ "$proto_redir" = '=https' ] || { echo 'curl redirect protocol is not HTTPS-only' >&2; exit 1; }
[ -n "$output" ] || { echo 'curl output is missing' >&2; exit 1; }
[ "$url" = "$TEST_MIRROR/official/postfix-$TEST_VERSION.tar.gz" ] || \
    [ "$url" = "$TEST_MIRROR/official/postfix-$TEST_VERSION.tar.gz.gpg2" ] || {
        echo "unexpected curl URL: $url" >&2
        exit 1
    }
cp "$TEST_FIXTURES/official/${url##*/}" "$output"
printf '%s\n' "$url" >> "$TEST_CURL_LOG"
EOF
chmod 0755 "$work/bin/curl"

run_updater() {
    PATH="$work/bin:$PATH" \
        VERSION="$version" \
        BASE_SHA256="$base_sha256" \
        MANIFEST="$manifest" \
        POSTFIX_MIRROR="$mirror" \
        POSTFIX_KEYRING="$work/keyring.gpg" \
        POSTFIX_FINGERPRINT="$1" \
        TEST_MIRROR="$mirror" \
        TEST_VERSION="$version" \
        TEST_FIXTURES="$work/fixtures" \
        TEST_CURL_LOG="$curl_log" \
        sh "$updater"
}

run_fetch() {
    PATH="$work/bin:$PATH" \
        POSTFIX_MIRROR="$mirror" \
        POSTFIX_KEYRING="$work/keyring.gpg" \
        POSTFIX_FINGERPRINT="$1" \
        TEST_MIRROR="$mirror" \
        TEST_VERSION="$version" \
        TEST_FIXTURES="$work/fixtures" \
        TEST_CURL_LOG="$curl_log" \
        sh "$repo/scripts/fetch-postfix.sh" "$version" "$2" "$work/download.tar.gz"
}

reset_manifest() {
    cp "$work/manifest.original.json" "$manifest"
}

expect_updater_failure() {
    name=$1
    fingerprint=$2
    message=$3
    reset_manifest
    : > "$curl_log"
    if run_updater "$fingerprint" > "$work/$name.out" 2> "$work/$name.err"; then
        fail "$name unexpectedly succeeded"
    fi
    cmp -s "$work/manifest.original.json" "$manifest" || fail "$name modified the manifest"
    grep -F "$message" "$work/$name.err" >/dev/null || {
        cat "$work/$name.err" >&2
        fail "$name did not report the expected failure"
    }
    [ "$(wc -l < "$curl_log")" -eq 2 ] || fail "$name did not attempt both HTTPS downloads"
    echo "ok - $name fails closed"
}

# Success: only the matching release checksum changes, after a valid signature
# from the pinned key. Both scripts must pass HTTPS-only protocol options.
reset_manifest
: > "$curl_log"
run_updater "$trusted_fingerprint" > "$work/success.out"
python3 - "$manifest" "$sha256" "$version" "$trusted_fingerprint" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding="utf-8"))
assert data["schemaVersion"] == 1
assert data["defaultBranch"] == "3.11"
assert data["source"]["gpgFingerprint"] == sys.argv[4]
assert len(data["releases"]) == 1
release = data["releases"][0]
assert release["version"] == sys.argv[3]
assert release["branch"] == "3.11"
assert release["supported"] is True
assert release["sha256"] == sys.argv[2]
PY
run_fetch "$trusted_fingerprint" "$sha256" > "$work/fetch-success.out"
[ "$(wc -l < "$curl_log")" -eq 4 ] || fail 'success path did not perform four HTTPS-only downloads'
echo 'ok - trusted signature rewrites only the scratch checksum'

# A second run must be a no-op: the workflow re-runs after its own push.
cp "$manifest" "$work/manifest.updated.json"
run_updater "$trusted_fingerprint" > "$work/idempotent.out"
cmp -s "$work/manifest.updated.json" "$manifest" || fail 'second run changed the manifest again'
grep -F 'checksum already verified' "$work/idempotent.out" >/dev/null || \
    fail 'second run did not report an already verified checksum'
echo 'ok - a repeated run is idempotent'

# A checksum that is neither the base value nor the verified one is never
# overwritten, even with a valid upstream signature.
reset_manifest
python3 - "$manifest" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding="utf-8"))
data["releases"][0]["sha256"] = "2" * 64
path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
cp "$manifest" "$work/manifest.unexpected.json"
if run_updater "$trusted_fingerprint" > "$work/unexpected.out" 2> "$work/unexpected.err"; then
    fail 'unexpected checksum unexpectedly succeeded'
fi
cmp -s "$work/manifest.unexpected.json" "$manifest" || fail 'unexpected checksum modified the manifest'
grep -F 'refusing to overwrite unexpected checksum' "$work/unexpected.err" >/dev/null || {
    cat "$work/unexpected.err" >&2
    fail 'unexpected checksum did not report the expected failure'
}
echo 'ok - unexpected checksum is never overwritten'

cp "$trusted_signature" "$work/trusted.gpg2"
printf 'not a detached signature\n' > "$trusted_signature"
expect_updater_failure tampered-signature "$trusted_fingerprint" 'GPG signature verification failed'
cp "$work/trusted.gpg2" "$trusted_signature"

# This is the key regression: the expected key is present and first in the
# keyring, but VALIDSIG must identify the attacker who signed this payload.
cp "$attacker_signature" "$trusted_signature"
expect_updater_failure wrong-signer "$trusted_fingerprint" "unexpected upstream signer: $attacker_fingerprint"
cp "$work/trusted.gpg2" "$trusted_signature"
expect_updater_failure fingerprint-mismatch "$attacker_fingerprint" "unexpected upstream signer: $trusted_fingerprint"

# The build downloader remains fail-closed for both checksum and signer errors.
if run_fetch "$trusted_fingerprint" "$(printf '%064d' 0)" > "$work/fetch-checksum.out" 2> "$work/fetch-checksum.err"; then
    fail 'downloader accepted a wrong checksum'
fi
echo 'ok - downloader rejects a wrong checksum'
cp "$attacker_signature" "$trusted_signature"
if run_fetch "$trusted_fingerprint" "$sha256" > "$work/fetch-signer.out" 2> "$work/fetch-signer.err"; then
    fail 'downloader accepted the wrong signer'
fi
grep -F "unexpected upstream signer: $attacker_fingerprint" "$work/fetch-signer.err" >/dev/null || \
    fail 'downloader did not identify the wrong signer'
echo 'ok - downloader rejects a wrong signer'

echo 'Renovate checksum workflow and downloader functional tests passed (no token, no network)'
