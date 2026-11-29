# docker-postfix

Containerized Postfix built from verified upstream source tarballs.

The image is designed as a small SMTP relay: it starts Postfix in the foreground, logs to stdout, and keeps its queue outside the container filesystem.

## Supported releases

| Branch | Version |
|---|---|
| 3.11 | 3.11.8 |

The version matrix is maintained in `versions/postfix.json`. Upstream out-of-support branches are not published. `linux/arm64` is a follow-up target; the initial image targets `linux/amd64`.

## Build and test

```sh
make check
make build
make test
```

`make test` builds the image and runs the isolated end-to-end test, which verifies the Postfix version, SMTP delivery to a local sink, relay rejection, stdout logging, graceful shutdown, and queue-volume reuse.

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
