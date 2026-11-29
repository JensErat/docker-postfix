# docker-postfix

Containerized Postfix built from verified upstream source tarballs.

The image is designed as a small SMTP relay: it starts Postfix in the foreground, logs to stdout, and keeps its queue outside the container filesystem.

## Supported releases

| Branch | Version |
|---|---|
| 3.11 | 3.11.8 |
| 3.10 | 3.10.15 |
| 3.9 | 3.9.16 |
| 3.8 | 3.8.22 |

The version matrix is maintained in `versions/postfix.json`. Every tarball is downloaded from the upstream mirror over HTTPS, checked against its `.gpg2` signature using the pinned `keys/wietse.gpg`, and accepted only when its SHA-256 matches the recorded value; verification is fail-closed. Upstream out-of-support branches (3.7 and older) are not published. `linux/arm64` is a follow-up target; the initial image targets `linux/amd64`.

## Build and test

```sh
make check       # manifest, tag, shell, and Python validation
make build       # standard image for the newest supported release
make e2e         # end-to-end test of that image
make test        # check + build + e2e

make build-all   # every supported release, in both standard and dev flavors
make e2e-all     # end-to-end test of every standard matrix image
```

The matrix targets are derived from `versions/postfix.json`; each release is built with its own recorded checksum. `RUN_NUMBER` and `RUN_ATTEMPT` (both default to `1`) feed `scripts/tags.py` for local matrix tags. The build stage presents a Linux 6.x release string to Postfix's `makedefs` so the older supported branches configure correctly on newer hosts; the verified source is unchanged and the shim is not present in either runtime image.

`make test`/`make e2e-all` run the isolated end-to-end test, which verifies the Postfix version, SMTP delivery to a local sink, relay rejection, stdout logging, graceful shutdown, and queue-volume reuse.

## Image flavors

Both flavors are built from the same verified upstream source; only the runtime tooling differs.

| Dockerfile target | Flavor | Contents |
|---|---|---|
| `runtime` | standard | Postfix and its runtime libraries only |
| `dev` | dev | Standard runtime plus basic support tools |

The standard image is the default `docker build .` target (the final `standard` stage) and is what `make build` produces via `--target runtime`. The dev image is built with `--target dev` and adds `vim-tiny`, `curl`, `dnsutils`, `iputils-ping`, `netcat-openbsd`, `procps`, `strace`, `tcpdump`, and `less`. On Debian 13 the `dnsutils` tools (`dig`, `nslookup`) ship as the `bind9-dnsutils` package. Dev images contain no compilers, no source trees, and no apt package cache. Keep dev-only tools out of production deployments.

## Tags

Build tags include the GitHub Actions run number and attempt:

```text
3.11.8-42.1          standard image
3.11.8-dev.42.1      dev image
```

Both are valid SemVer prereleases. The dev flavor has no non-SemVer aliases such as `dev` or `3.11-dev`.

Publishing adds mutable aliases for convenience. Pin production deployments by digest.

## Runtime

```sh
docker run --rm \
  -p 127.0.0.1:2525:25 \
  -v postfix-queue:/var/spool/postfix \
  -v postfix-data:/var/lib/postfix \
  jenserat/postfix:3.11.8
```

Mount a `main.cf` over `/etc/postfix/main.cf` to configure relay destinations, TLS certificates, or authenticated submission. The shipped defaults restrict relaying to loopback clients.

Queue and Postfix-owned data live under `/var/spool/postfix` and `/var/lib/postfix`. Logs are written to stdout through `maillog_file = /dev/stdout`.

## Security

The image preserves upstream's privilege model: the master process starts as root and Postfix workers drop privileges. Do not override the container user. Use a read-only root filesystem, writable queue/data volumes, and a minimal capability set where your runtime supports them.

See `SECURITY.md` for reporting instructions and `AGENTS.md` for contributor constraints.

## License

Postfix is distributed under the Eclipse Public License 2.0 or the IBM Public License 1.0, at the recipient's choice. The combined upstream license text is in `LICENSE`. Repository and image original contributions are offered under the same dual license. Source availability information is in `NOTICE`.
