#!/bin/sh
# End-to-end TLS validation: self-signed certificate, opportunistic STARTTLS
# and mandatory "encrypt" smtpd in a separate service.
#
# Usage: tests/e2e-tls.sh <image-ref>
set -eu

image=${1:-jenserat/postfix:3.11.8-bootstrap}
alpine_image=alpine:latest@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
work=$(mktemp -d /tmp/postfix-e2e-tls.XXXXXX)
container=postfix-e2e-tls-$(basename "$work")
tls_port=${TLS_SMTP_PORT:-2546}
encrypt_port=${TLS_ENCRYPT_PORT:-2547}
container_encrypt_port=2547

cleanup() {
    # A second cancellation must not interrupt resource cleanup halfway through.
    trap '' INT TERM
    docker rm -f "$container" >/dev/null 2>&1 || true
    docker run --rm --user root --volume "$work:/work" "$alpine_image" \
        sh -c 'rm -rf /work/* /work/.[!.]*' >/dev/null 2>&1 || true
    rmdir "$work" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait_for_postfix() {
    python3 - "$1" <<'PY'
import subprocess
import sys
import time

container = sys.argv[1]
for _ in range(100):
    result = subprocess.run(
        ["docker", "exec", container, "postfix", "status"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode == 0:
        sys.exit(0)
    time.sleep(0.1)
raise SystemExit("Postfix did not start (TLS run)")
PY
}

echo "generating throwaway self-signed certificate"
mkdir -p "$work/config" "$work/tls"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
    -subj "/CN=localhost" \
    -keyout "$work/tls/key.pem" -out "$work/tls/cert.pem" >/dev/null 2>&1
chmod 0644 "$work/tls/cert.pem"
chmod 0640 "$work/tls/key.pem"

cp config/main.cf "$work/config/main.cf"
sed -i 's|^smtpd_tls_security_level = .*|smtpd_tls_security_level = may|' "$work/config/main.cf"
cat >> "$work/config/main.cf" <<EOF

smtpd_tls_cert_file = /etc/postfix/tls/cert.pem
smtpd_tls_key_file = /etc/postfix/tls/key.pem
smtpd_tls_protocols = >=TLSv1.2
smtpd_tls_mandatory_protocols = >=TLSv1.2
EOF

cp config/master.cf "$work/config/master.cf"
cat >> "$work/config/master.cf" <<EOF

# Mandatory-TLS service used by the E2E test.
0.0.0.0:$container_encrypt_port inet n - n - - smtpd
  -o smtpd_tls_security_level=encrypt
EOF

docker run --rm \
    --volume "$work/config:/etc/postfix" \
    "$image" chown root:root /etc/postfix/main.cf /etc/postfix/master.cf >/dev/null

# Postfix reads the private key as the postfix user; grant group access to it.
docker run --rm \
    --volume "$work/tls:/etc/postfix/tls" \
    "$image" sh -c \
    'chown root:root /etc/postfix/tls /etc/postfix/tls/cert.pem && \
     chown root:postfix /etc/postfix/tls/key.pem && \
     chmod 0640 /etc/postfix/tls/key.pem' >/dev/null

docker run --detach \
    --name "$container" \
    --publish "127.0.0.1:$tls_port:25" \
    --publish "127.0.0.1:$encrypt_port:$container_encrypt_port" \
    --volume "$work/config/main.cf:/etc/postfix/main.cf:ro" \
    --volume "$work/config/master.cf:/etc/postfix/master.cf:ro" \
    --volume "$work/tls:/etc/postfix/tls:ro" \
    "$image" >/dev/null
wait_for_postfix "$container"
docker exec "$container" postfix check
for key in smtpd_tls_protocols smtpd_tls_mandatory_protocols; do
    value=$(docker exec "$container" postconf "$key" | awk '{print $NF}')
    [ "$value" = ">=TLSv1.2" ] || {
        echo "$key is $value, expected >=TLSv1.2" >&2
        exit 1
    }
done
echo "TLS protocol floor >=TLSv1.2 confirmed"

python3 - "$work/tls/cert.pem" "$tls_port" "$encrypt_port" "$container" <<'PY'
import smtplib
import ssl
import subprocess
import sys
import warnings

cert, starttls_port, encrypt_port, container = (
    sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
)


def docker_logs():
    result = subprocess.run(
        ["docker", "logs", container],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    return result.stdout.decode("utf-8", errors="replace")


def require(condition, message):
    # Python -O / PYTHONOPTIMIZE removes assert statements; acceptance checks must not.
    if not condition:
        raise SystemExit(message)


# Trust only our generated self-signed certificate; hostname is intentionally
# not checked because the client connects to 127.0.0.1 while CN=localhost.
context = ssl.create_default_context(cafile=cert)
context.check_hostname = False


# Acceptance evidence for the downgrade probe. A legacy ClientHello can fail
# locally (for example OpenSSL's NO_PROTOCOLS_AVAILABLE) and Postfix logs a
# bare "SSL_accept error ... -1" for many unrelated causes; neither proves a
# protocol-version rejection. Accept only a received protocol-version alert or
# a server log line that explicitly names an unsupported/protocol version.
def client_version_alert(exc):
    if not isinstance(exc, ssl.SSLError):
        return False
    lowered = str(exc).lower()
    if "no_protocols_available" in lowered or "no protocols available" in lowered:
        return False
    reason = str(getattr(exc, "reason", "") or "").upper()
    return (
        "ALERT_PROTOCOL_VERSION" in reason
        or "alert protocol version" in lowered
        or "alert_protocol_version" in lowered
    )


def server_version_rejection(lines):
    for line in lines:
        lowered = line.lower()
        if "no_protocols_available" in lowered or "no protocols available" in lowered:
            continue
        if any(token in lowered for token in (
            "unsupported protocol",
            "protocol version",
            "wrong version number",
            "version not supported",
        )):
            return line
    return None


# Negative probes run on every invocation: generic client failures and generic
# server TLS errors must never satisfy the downgrade assertion.
for _name, _error, _lines, _expected in (
    ("local NO_PROTOCOLS_AVAILABLE", RuntimeError("NO_PROTOCOLS_AVAILABLE"), [], False),
    ("client policy SSLError", ssl.SSLError("[SSL: NO_PROTOCOLS_AVAILABLE] no protocols available"), [], False),
    ("generic handshake alert", ssl.SSLError("[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure"), [], False),
    ("connection timeout", TimeoutError("timed out"), [], False),
    ("bare SSL_accept error", None, ["postfix/smtpd[1]: SSL_accept error from unknown[172.17.0.1]: -1"], False),
    ("bare TLS library problem", None, ["postfix/smtpd[1]: warning: TLS library problem: error:00000000:lib(0)::reason(0):"], False),
    ("received protocol-version alert", ssl.SSLError("[SSL: TLSV1_ALERT_PROTOCOL_VERSION] tlsv1 alert protocol version"), [], True),
    ("server names unsupported protocol", None, ["postfix/smtpd[1]: warning: TLS library problem: error:0A000102:SSL routines::unsupported protocol:..."], True),
    ("server names wrong version", None, ["postfix/smtpd[1]: warning: wrong version number"], True),
):
    _accepted = bool(client_version_alert(_error) or server_version_rejection(_lines))
    if _accepted != _expected:
        raise SystemExit("downgrade evidence self-test failed (%s)" % _name)
print("downgrade evidence self-test passed (generic failures rejected)")

# 1. Opportunistic STARTTLS on the standard smtp service.
with smtplib.SMTP("127.0.0.1", starttls_port, timeout=10) as client:
    client.ehlo()
    require("starttls" in client.esmtp_features, "STARTTLS not advertised")
    client.starttls(context=context)
    client.ehlo()
    require("starttls" not in client.esmtp_features, "STARTTLS offered twice")
    version = client.sock.version()
    # TLSv1 and TLSv1.1 must never satisfy this test.
    require(version in ("TLSv1.2", "TLSv1.3"), "unsupported TLS version: %s" % version)
print("STARTTLS handshake succeeded (%s)" % version)

# 1b. A legacy-only client must not complete a handshake. Modern OpenSSL
# security levels refuse TLS 1.0/1.1 on the client side, so an arbitrary
# SSLError/OSError would prove nothing. Force a genuine legacy ClientHello
# with an explicit low security level, then require either a protocol-version
# alert from the handshake or a Postfix TLS rejection in the server logs.
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    legacy = ssl.create_default_context(cafile=cert)
    legacy.check_hostname = False
    legacy.minimum_version = ssl.TLSVersion.TLSv1
    legacy.maximum_version = ssl.TLSVersion.TLSv1_1
    try:
        legacy.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        legacy.set_ciphers("ALL:@SECLEVEL=0")

logs_before = docker_logs()
legacy_error = None
try:
    with smtplib.SMTP("127.0.0.1", starttls_port, timeout=10) as client:
        client.ehlo()
        if "starttls" not in client.esmtp_features:
            raise SystemExit("STARTTLS not advertised for downgrade probe")
        client.starttls(context=legacy)
except Exception as exc:  # classified by alert content / server logs below
    legacy_error = exc

if legacy_error is None:
    raise SystemExit("TLS 1.0/1.1 handshake unexpectedly succeeded")

detail = "%s: %s" % (type(legacy_error).__name__, legacy_error)
logs_after = docker_logs()
new_logs = logs_after[len(logs_before):] if logs_after.startswith(logs_before) else logs_after
client_evidence = client_version_alert(legacy_error)
server_evidence = server_version_rejection(new_logs.splitlines())
if not client_evidence and not server_evidence:
    raise SystemExit(
        "TLS 1.0/1.1 probe failed without protocol-version rejection evidence "
        "(client error: %s; new server log lines: %r)" % (detail, new_logs)
    )
evidence = server_evidence or detail
print("TLS 1.0/1.1 downgrade rejected by server (%s)" % evidence)

# 2. Mandatory encrypt service: plaintext MAIL FROM must be refused before
#    STARTTLS with the documented 5.7.0 status, then accepted afterwards.
with smtplib.SMTP("127.0.0.1", encrypt_port, timeout=10) as client:
    client.ehlo()
    require("starttls" in client.esmtp_features, "encrypt service missing STARTTLS")
    code, message = client.mail("sender@example.test")
    require(code == 530, "expected TLS-required refusal, got %s: %s" % (code, message))
    require(b"5.7.0" in message, "expected 5.7.0 refusal, got %s: %s" % (code, message))
    client.starttls(context=context)
    client.ehlo()
    code, _ = client.mail("sender@example.test")
    require(code == 250, "MAIL FROM after STARTTLS returned %s" % code)
    client.quit()
print("encrypt-only STARTTLS handshake and 5.7.0 plaintext refusal succeeded")
PY

docker stop --time 10 "$container" >/dev/null
docker rm "$container" >/dev/null

echo "TLS end-to-end tests passed for $image"
