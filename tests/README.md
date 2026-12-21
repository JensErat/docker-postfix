# End-to-end tests

These scripts exercise a built `docker-postfix` image using only the Docker
CLI, `python3` and (for TLS) the host `openssl` binary. They create throwaway
containers and per-run networks, never use `--privileged` or the Docker socket,
and bind-mount only purpose-built temporary configuration/queue directories.
The SMTP sink runs in its own container on the same dedicated network as
Postfix; its code is copied into the container and its messages use a Docker
volume, so no host code mount or published sink port is required.

The helper images are pinned by registry digest:

- `alpine:latest@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf`
- `python:3-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd`

## Running

From the repository root:

```sh
make e2e                                  # tests/e2e.sh against $(IMAGE)
make e2e-cancellation                     # cancellation cleanup proof against $(IMAGE)
tests/e2e.sh jenserat/postfix:3.11.8-bootstrap
E2E_ONLY=stop-during-delivery tests/e2e.sh jenserat/postfix:3.11.8-bootstrap
tests/e2e-tls.sh jenserat/postfix:3.11.8-bootstrap
tests/e2e-cancellation.py jenserat/postfix:3.11.8-bootstrap
scripts/scan.sh jenserat/postfix:3.11.8-bootstrap
```

`make test` runs `check`, `build`, `e2e`, `e2e-cancellation`, `e2e-tls`, and
`scan` serially. The cancellation proof therefore runs against the freshly built
`$(IMAGE)` in the PR CI golden path. The standalone `make e2e-cancellation`
target assumes that image already exists.

The cancellation check interrupts the standard harness with SIGTERM, the
per-version wrapper with SIGINT, and the TLS harness with SIGTERM after a real
container exists. It requires exit status 143/130/143 and verifies that the
container, sink volume and dedicated network are removed. It also runs two
focused regressions: an empty-`child_pid` signal sweep against both a direct
child and a `setsid` process group, and the actual readiness probe against
forbidden advertised hosts (`127.0.0.1`, `::1`, `localhost`, `0.0.0.0`, and `::`).

Optional inputs:

| Input | Used by | Purpose |
| --- | --- | --- |
| second positional argument or `DEV_IMAGE` | `tests/e2e.sh` | dev image to run tool assertions against |
| `DEV_IMAGE_TOOLS` | `tests/e2e.sh` | space-separated tool list (default `postconf postfix postqueue postsuper`) |
| `SMTP_PORT` | `tests/e2e.sh` | host port for the standard run (default 2526) |
| `HARD_SMTP_PORT` | `tests/e2e.sh` | host port for the hardened run (default 2536) |
| `PERSIST_SMTP_PORT` | `tests/e2e.sh` | host port for the queued-mail persistence case (default 2543) |
| `BAD_CONFIG_SMTP_PORT` | `tests/e2e.sh` | host port for the invalid-configuration case (default 2548) |
| `BAD_CONFIG_TIMEOUT` | `tests/e2e.sh` | seconds allowed for the invalid-config container to exit (default 30) |
| `SINK_READY_TIMEOUT` | `tests/e2e.sh` | seconds allowed for authenticated sink readiness (default 15) |
| `MESSAGE_TIMEOUT` | `tests/e2e.sh` | seconds allowed for an exact sink message assertion (default 30) |
| `POSTFIX_START_TIMEOUT` | `tests/e2e.sh` | seconds allowed for `postfix status` after container start/restart (default 30) |
| `E2E_DIAGNOSTICS_DIR` | `tests/e2e.sh` | where a startup-failure bundle (inspect, logs, mounts, events) is written; CI uploads it as an artifact (default `/tmp/postfix-e2e-diagnostics`) |
| `STDOUT_PROOF_START_TIMEOUT` | `tests/e2e.sh` | seconds allowed for the daemon-start line to reach stdout (default 30) |
| `STDOUT_PROOF_STOP_TIMEOUT` | `tests/e2e.sh` | seconds allowed for orderly termination of the stdout-proof container (default 15) |
| `E2E_ONLY` | `tests/e2e.sh` | `all` (default) or `stop-during-delivery` to run only the shutdown lifecycle regression |
| `STOP_DELIVERY_SINK_PORT` / `STOP_DELIVERY_SMTP_PORT` | `tests/e2e.sh` | host ports for the delayed-sink shutdown case (defaults 2549 / 2550) |
| `STOP_DELIVERY_SINK_HOLD_TIMEOUT` | `tests/e2e.sh` | maximum seconds the sink withholds its final SMTP response (default 60) |
| `STOP_DELIVERY_START_TIMEOUT` | `tests/e2e.sh` | seconds allowed for the group fixture and in-flight delivery marker (default 30) |
| `STOP_DELIVERY_TIMEOUT` | `tests/e2e.sh` | overall shutdown lifecycle deadline; Docker gets five seconds less (default 30) |
| `TLS_SMTP_PORT` / `TLS_ENCRYPT_PORT` | `tests/e2e-tls.sh` | host ports for TLS tests (defaults 2546 / 2547) |
| `IMAGE` | `scripts/scan.sh` | default scan target when no argument is given |
| `SCAN_OUTPUT_DIR` | `scripts/scan.sh` | where SBOM, vulnerability JSON, logs, and metadata are written |
| `SCAN_IMAGE_SOURCE` | `scripts/scan.sh` | Trivy source: `docker` (default) or `remote`; remote requires a digest reference |
| `SCAN_REQUIRE_DIGEST` | `scripts/scan.sh` | set to `true` to reject anything except `repository@sha256:<64 hex>` |
| `TRIVY_VERSION` | `scripts/scan.py` | optional exact scanner version, with or without a leading `v` |
| `TRIVY_SHA256` | `scripts/scan.py` | optional exact SHA-256 of the scanner binary |
| `TRIVY_CACHE_DIR` | `scripts/scan.py` | Trivy cache directory; defaults to `$XDG_CACHE_HOME/trivy` or `~/.cache/trivy` |

All temporary directories live under `/tmp` (or `/tmp/opencode` for the
per-version wrapper) and are removed on exit. The exception is a startup-failure
diagnostics bundle: `wait_for_postfix` copies the container's `docker inspect`,
timestamped logs, filesystem diff, bind-mount contents, and Docker events plus
host listener/disk state to `E2E_DIAGNOSTICS_DIR` before cleanup removes
the container. The publish and reusable build-test workflows upload that
directory as an artifact when the E2E step fails, so a transient startup failure
remains diagnosable after the runner is gone. Certificates and private keys are
generated into a temp directory, mounted read-only into the container, and
never committed to this repository.

`EXIT` traps own cleanup only. `INT` and `TERM` traps exit with statuses 130 and
143 so cancellation cannot resume the harness; the per-version wrapper forwards
those signals to the child process group before its own cleanup runs.

## What is covered

`tests/e2e.sh` (the `make e2e` contract):

- exact version from `postconf mail_version` matches `versions/postfix.json`;
- `postfix check` passes with the test configuration mounted;
- standard SMTP delivery to the Python sink (`tests/smtp_sink.py`) on a
  per-run Docker network. Readiness connects through the sink container's
  non-loopback interface and requires a random banner token, container PID 1,
  the `/smtp_sink.py` command line, and a matching `/proc` start time. Message
  assertions read only that sink's Docker volume and require its random sink
  token, exact envelope headers and exact body;
- open-relay rejection from a non-trusted peer on the dedicated test network:
  the Python heredoc is forwarded with `docker run -i`, `MAIL FROM` must return
  250, and `RCPT TO` must return a permanent 5xx (a 554 is a tuple, not an
  exception), so the test fails if the relay is open. Only loopback and the
  network gateway used by host-published SMTP are trusted;
- stdout logging (`maillog_file = /dev/stdout`) with no syslog socket mounted.
  The stream-proof container is named and tracked by the cleanup trap; startup
  is proven by polling stdout for the daemon-start line until
  `STDOUT_PROOF_START_TIMEOUT`, with no fixed delay, and termination is proven
  by `docker stop` plus a foreground-client exit checked within
  `STDOUT_PROOF_STOP_TIMEOUT`. Both waits are bounded and an early exit, OOM
  kill, missing orderly-stop log or stderr leak fails the phase;
- graceful SIGTERM shutdown via `docker stop --time 10`, asserting a handled
  exit state (not 137/SIGKILL, not OOM-killed) and the orderly-stop log line;
- SIGTERM during an in-flight delivery to a deliberately delayed SMTP sink.
  Two test-only Postfix services join the master process group and ignore TERM,
  so the test can observe the master stop while PID 1 remains alive. After
  release, the fixture derives its PGID from its own `/proc/<pid>/stat` field 5
  and polls until no other non-zombie group member remains before writing
  `fixture.done`. The second, lingering service proves this is non-vacuous:
  the fixture must observe that live peer and must not write `fixture.done`
  until the peer is explicitly released. The phase fails on premature
  container exit, missing peer/fixture evidence, early fixture completion,
  forced Postfix shutdown, OOM, or a 137/SIGKILL container exit. Run it alone
  with `E2E_ONLY=stop-during-delivery tests/e2e.sh <image-ref>`;
- queued-mail persistence: with the sink unavailable a uniquely addressed
  message is queued, Postfix is stopped, then restarted on the same queue/data
  volumes with a working sink; a bounded `postqueue -f` retry must deliver the
  same message and drain the queue. The final assertion requires the unique
  subject, sender, recipient, exact persisted body and new sink token, not just
  a subject substring;
- invalid configuration fail-fast: a main.cf with `inet_protocols = bogus`
  must exit non-zero before SMTP is reachable and log the specific
  `postfix: fatal: unknown inet_protocols value "bogus" in "bogus"` line. The
  process and SMTP port are watched concurrently until process exit or a
  bounded `BAD_CONFIG_TIMEOUT` deadline; a late SMTP greeting fails immediately,
  and a timeout dumps the container logs and fails rather than hanging. The
  invalid-config container and its `docker run` client are tracked in the
  cleanup trap;
- hardened run (details below) repeating delivery, postdrop injection,
  relay rejection and a restart smoke check;
- optional dev-image tool assertions.

`tests/e2e-tls.sh`:

- generates a self-signed RSA certificate with `openssl`, mounts it at
  `/etc/postfix/tls` read-only and grants the `postfix` group access to the
  private key (`root:postfix`, mode 0640);
- constrains `smtpd_tls_protocols` and `smtpd_tls_mandatory_protocols` to
  `>=TLSv1.2` and asserts the effective values inside the container;
- asserts opportunistic STARTTLS is advertised on port 25, that the negotiated
  protocol is exactly TLS 1.2 or 1.3 (never TLS 1.0/1.1), that STARTTLS is not
  re-offered after the upgrade, and that a legacy-only client cannot downgrade
  the handshake. The downgrade probe lowers the client security level to
  `SECLEVEL=0` so a genuine TLS 1.0/1.1 ClientHello is sent. Success requires
  only a received protocol-version alert reason (`TLSV1_ALERT_PROTOCOL_VERSION`)
  or a server log line explicitly naming unsupported/protocol version (for
  example `unsupported protocol` or `wrong version number`). A local
  `NO_PROTOCOLS_AVAILABLE`, a generic `SSL_accept error ... -1`, a bare
  `TLS library problem` line and other generic failures are rejected. Negative
  probes for those cases run on every invocation before the handshake;
- starts a second `smtpd` on container port 2547 with
  `smtpd_tls_security_level=encrypt`, verifies plaintext `MAIL FROM` is
  refused with `530 5.7.0` and accepted after STARTTLS. All acceptance checks
  use an explicit `require()` helper rather than Python `assert`, so
  `PYTHONOPTIMIZE=1` / `python -O` cannot remove them.

### CLI limitation: stdout vs stderr

`docker logs` merges a container's stdout and stderr, so it cannot by itself
prove which stream a log line came from. The test therefore also runs Postfix
once in the foreground with the attached streams redirected to separate files
and asserts that a `postfix/master ... daemon started` line appears only in
stdout. That is the closest separation the Docker CLI can demonstrate without
reading the daemon's host-side JSON log file, which would require a host mount
outside the harness's scope. The foreground run is supervised by a Python
parent: it polls the stdout file with a deadline (no fixed startup sleep) and
uses a second deadline for `docker stop` plus the client's exit, so neither a
slow start nor a failed stop can hang the harness.

`scripts/scan.sh`:

- requires Trivy and fails closed when it is missing or its version/checksum
  does not match `TRIVY_VERSION`/`TRIVY_SHA256` (when set);
- generates an SPDX JSON SBOM and validates its schema and JSON structure;
- scans with vulnerability scanning only, includes every severity and unfixed
  findings, and disables local Trivy config/ignore files;
- validates the Trivy JSON schema, allows an omitted `Vulnerabilities` key as
  empty, but rejects a present non-list value (including explicit `null`);
- compares the report target and repository digest with the requested digest
  before applying policy;
- reads Trivy's cached DB metadata and records its update/download timestamps and
  age; missing, malformed, or future-dated DB metadata fails closed;
- fails on HIGH and CRITICAL findings; MEDIUM, LOW, and UNKNOWN are reported but
  non-blocking;
- writes `result.txt` and `scan-metadata.json`, including the exact image
  reference, verified report target, scanner version, DB age, policy, counts,
  and pass/block/error status;
- accepts `SCAN_IMAGE_SOURCE=remote` with `SCAN_REQUIRE_DIGEST=true` for the
  publishing gate, and defaults to the local Docker daemon for `make scan`.

`python3 scripts/scan.py --self-test` runs fixture-based tests for success,
missing scanners, version/checksum mismatch, execution errors, malformed output,
explicit null findings, report/digest binding, DB metadata age/failures, dry-run
source selection, SBOM schemas, and severity policy. It is part of `make check`
and does not require Trivy or network access.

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
second argument nor `DEV_IMAGE` is supplied. When supplied, it asserts that
`postconf mail_version` equals the standard image's expected version from
`versions/postfix.json` (printing the value alone is not enough) and that each
tool in `DEV_IMAGE_TOOLS` resolves via `command -v` inside the image. A
wrong-version dev image fails the harness. The matrix work adds the dev image;
this test does not depend on it being present.

## Deferred follow-ups

- Report-only scanner-quality checks are implemented in `scripts/scan.sh` and
  `scripts/scan.py`; see `make scan` and `make test`. CVE findings are retained
  in artifacts but do not block; scanner/tool/schema/target/DB errors fail.
  Issue #20 also contains non-test follow-ups outside this harness; its
  test-related items are covered by this suite.
