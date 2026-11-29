# End-to-end tests

These scripts exercise a built `docker-postfix` image using only the Docker
CLI, `python3` and (for TLS) the host `openssl` binary. They create throwaway
containers, networks are limited to the default Docker bridge, and no
`--privileged` flag, host mount or Docker socket is used.

## Running

From the repository root:

```sh
make e2e                                  # tests/e2e.sh against $(IMAGE)
tests/e2e.sh jenserat/postfix:3.11.8-bootstrap
tests/e2e-tls.sh jenserat/postfix:3.11.8-bootstrap
scripts/scan.sh jenserat/postfix:3.11.8-bootstrap
```

Optional inputs:

| Input | Used by | Purpose |
| --- | --- | --- |
| second positional argument or `DEV_IMAGE` | `tests/e2e.sh` | dev image to run tool assertions against |
| `DEV_IMAGE_TOOLS` | `tests/e2e.sh` | space-separated tool list (default `postconf postfix postqueue postsuper`) |
| `SINK_PORT` / `SMTP_PORT` | `tests/e2e.sh` | host ports for the standard run (defaults 2525 / 2526) |
| `HARD_SINK_PORT` / `HARD_SMTP_PORT` | `tests/e2e.sh` | host ports for the hardened run (defaults 2535 / 2536) |
| `TLS_SMTP_PORT` / `TLS_ENCRYPT_PORT` | `tests/e2e-tls.sh` | host ports for TLS tests (defaults 2546 / 2547) |
| `IMAGE` | `scripts/scan.sh` | default scan target when no argument is given |
| `SCAN_OUTPUT_DIR` | `scripts/scan.sh` | where SBOM and scan JSON are written |

All temporary directories live under `/tmp` and are removed on exit.
Certificates and private keys are generated into a temp directory, mounted
read-only into the container, and never committed to this repository.

## What is covered

`tests/e2e.sh` (the `make e2e` contract):

- exact version from `postconf mail_version` matches `versions/postfix.json`;
- `postfix check` passes with the test configuration mounted;
- standard SMTP delivery to the Python sink (`tests/smtp_sink.py`);
- open-relay rejection from a non-trusted client on the Docker bridge;
- stdout logging (`maillog_file = /dev/stdout`);
- graceful SIGTERM shutdown via `docker stop --time 10`, asserting the
  container reports a handled stop, not a SIGKILL;
- queue/data-volume restart with the same volumes and an empty queue;
- hardened run (details below) repeating delivery, postdrop injection,
  relay rejection and restart;
- optional dev-image tool assertions.

`tests/e2e-tls.sh`:

- generates a self-signed RSA certificate with `openssl`, mounts it at
  `/etc/postfix/tls` read-only and grants the `postfix` group access to the
  private key (`root:postfix`, mode 0640);
- asserts opportunistic STARTTLS is advertised on port 25, completes a
  TLS 1.2/1.3 handshake trusting only the generated certificate, and does not
  re-offer STARTTLS after the upgrade;
- starts a second `smtpd` on container port 2547 with
  `smtpd_tls_security_level=encrypt`, verifies plaintext `MAIL FROM` is
  refused with `530 5.7.0` and accepted after STARTTLS.

`scripts/scan.sh`:

- generates an SBOM with `syft`, `trivy` or `docker sbom` (whichever is
  available), validates that it is non-empty JSON with an SPDX or CycloneDX
  schema, and reports the format;
- scans with `trivy` or `grype` if present and counts findings with severity
  `CRITICAL`;
- exits non-zero **only** for critical findings;
- prints a clear skip message and exits 0 when no tool is installed. Neither
  Trivy nor Syft is assumed to be present.

## Hardening observations

These were determined empirically against `jenserat/postfix:3.11.8-bootstrap`
by adding one capability at a time until delivery worked with a read-only root
filesystem, `tmpfs /tmp` and writable bind-mounted `/var/spool/postfix` and
`/var/lib/postfix`. Dropping any capability from this set prevents startup or
delivery:

| Capability | Why it is required |
| --- | --- |
| `NET_BIND_SERVICE` | master binds TCP port 25 |
| `SETUID`, `SETGID` | master drops from root to the `postfix` user/group |
| `CHOWN` | queue subdirectories are (re)created and chowned on a fresh volume |
| `DAC_OVERRIDE` | root in the entrypoint must traverse `postfix`-owned spool directories |
| `FOWNER` | permission changes on files not owned by the calling user |

`CAP_SYS_ADMIN` is not needed and is not granted; `--privileged` is never used.

### no-new-privileges

`--security-opt no-new-privileges:true` is enabled in the hardened run. It was
verified against `postdrop`: `tests/e2e.sh` injects a message as the `postfix`
user through `/usr/sbin/sendmail` (which execs the setgid `postdrop` binary)
and asserts that the sink receives it. In this image that works because the
`postfix` user owns `/var/spool/postfix/maildrop` with `rwx` permissions, so
`postdrop` does not need to gain the `postdrop` group to enqueue mail.

If a future image changes that ownership and `postdrop` starts failing under
`no-new-privileges`, remove the flag from the hardened `docker run` calls in
`tests/e2e.sh`, keep the postdrop assertion, and record the exact error here.
The postdrop assertion is intentionally kept in the test so a regression is
detected rather than silently disabled.

## Dev image

The dev-image phase is optional and skips with a clear message when neither a
second argument nor `DEV_IMAGE` is supplied. When supplied, it checks
`postconf mail_version` and that each tool in `DEV_IMAGE_TOOLS` resolves via
`command -v` inside the image. The matrix work adds the dev image; this test
does not depend on it being present.
