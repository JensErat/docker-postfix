# Runtime hardening

This guide describes the runtime configuration actually exercised by
`tests/e2e.sh` against the standard image. It is a starting point, not a claim
that every deployment needs identical settings. All checks use throwaway
containers on the default Docker bridge and controlled temporary bind mounts
for generated configuration, queue/data directories, and TLS material; no
`--privileged` or Docker socket access is involved. For the full test contract,
see [`tests/README.md`](../tests/README.md).

## Tested capability set

The hardened E2E run starts with `--cap-drop ALL` and adds one capability at a
time until startup and delivery work with a read-only root filesystem, `tmpfs
/tmp`, and writable bind-mounted queue/data volumes. The resulting set is:

| Capability | Why it is required |
| --- | --- |
| `CHOWN` | Queue subdirectories are (re)created and chowned on a fresh volume. |
| `DAC_OVERRIDE` | The root entrypoint must traverse `postfix`-owned spool directories. |
| `FOWNER` | Permission changes are made on files not owned by the calling user. |
| `NET_BIND_SERVICE` | The master binds TCP port 25. |
| `SETUID`, `SETGID` | The master drops from root to the `postfix` user and group. |

Dropping any one of these prevents startup or delivery in that configuration.
`CAP_SYS_ADMIN` is not needed and is not granted. Do not run with `--privileged`
or as a non-root container user: the master needs to start privileged and drop
privileges for workers itself.

A Docker equivalent of the hardened run looks like this (replace the local
paths and image reference with your own):

```sh
docker run --detach --name postfix \
  --read-only \
  --tmpfs /tmp \
  --security-opt no-new-privileges:true \
  --cap-drop ALL \
  --cap-add CHOWN \
  --cap-add DAC_OVERRIDE \
  --cap-add FOWNER \
  --cap-add NET_BIND_SERVICE \
  --cap-add SETGID \
  --cap-add SETUID \
  --publish 127.0.0.1:2525:25 \
  --volume "$PWD/config/main.cf:/etc/postfix/main.cf:ro" \
  --volume "$PWD/queue:/var/spool/postfix" \
  --volume "$PWD/data:/var/lib/postfix" \
  jenserat/postfix:3.11.8-bootstrap
```

## Read-only root filesystem and writable volumes

With `--read-only`, these paths must remain writable:

- `/var/spool/postfix` — queue directories, `pid`, and `maildrop`;
- `/var/lib/postfix` — Postfix-owned data and LMDB maps;
- `/tmp` — provided as `tmpfs` in the tested configuration.

Configuration and TLS certificates are mounted read-only. Prefer named volumes,
which inherit ownership from the image paths. For bind mounts, chown the host
directories first; the E2E test uses the image itself as a helper:

```sh
docker run --rm \
  -v "$PWD/queue:/var/spool/postfix" \
  -v "$PWD/data:/var/lib/postfix" \
  jenserat/postfix:3.11.8-bootstrap \
  chown -R postfix:postfix /var/spool/postfix /var/lib/postfix
```

Mounted `main.cf` should be owned by `root:root`. When mounting certificate
material, give the `postfix` group read access to the private key (for example
`root:postfix`, mode `0640`) and mount the directory read-only.

## no-new-privileges

`--security-opt no-new-privileges:true` is enabled in the hardened run. It was
verified with a local-injection assertion: `tests/e2e.sh` runs
`/usr/sbin/sendmail` as the `postfix` user, which executes the setgid
`postdrop` binary, and the test confirms the message reaches the SMTP sink.

This works in the current image because the `postfix` user owns
`/var/spool/postfix/maildrop` with `rwx` permissions, so `postdrop` does not
need to acquire the `postdrop` group to enqueue mail. If a future image changes
that ownership and `postdrop` starts failing under `no-new-privileges`, remove
the flag from the hardened `docker run` calls in `tests/e2e.sh`, keep the
postdrop assertion, and record the exact error here. The assertion is kept
intentionally so a regression is detected rather than silently disabled.

## Optional Postfix chroot

Postfix can run many daemons chrooted into the queue directory, but this image
does **not** enable it: every active service in the shipped
[`config/master.cf`](../config/master.cf) has `n` in the chroot column. Enabling
chroot requires copying libraries, NSS files, and time-zone data into the queue
directory and may change the capabilities or writable paths needed at runtime.
Treat it as an optional, separately tested hardening step, not as part of the
configuration verified by `make e2e`.

## Verifying changes

Run the checks after changing runtime configuration:

```sh
make e2e                                  # standard + hardened runs
tests/e2e.sh jenserat/postfix:3.11.8-bootstrap
tests/e2e-tls.sh jenserat/postfix:3.11.8-bootstrap
```

The hardened run repeats delivery, postdrop injection, relay rejection, and a
restart with the same writable volumes. See [`SECURITY.md`](../SECURITY.md) for
the reporting policy and build-trust details.
