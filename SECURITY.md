# Security policy

## Reporting

Please report suspected vulnerabilities through GitHub's private security advisory feature for this repository. Do not open a public issue for an unpatched security problem.

## Build trust

- Images are built only from upstream Postfix source tarballs.
- Every tarball is checked against a pinned SHA-256 digest and Wietse Venema's detached GPG signature.
- The upstream signing key fingerprint is pinned in `versions/postfix.json`.
- Base images and GitHub Actions are pinned by digest in automation.

## Runtime posture

- The Postfix master starts as root because supported Postfix releases require it; daemons drop to the `postfix` user.
- Do not run the container with `--privileged`.
- Keep the root filesystem read-only and mount `/var/spool/postfix` and `/var/lib/postfix` as writable volumes.
- Avoid exposing port 25 publicly unless relay policy, TLS, and DNS are configured deliberately.
- Default relay access is limited to loopback clients.

## Scope

Security fixes for supported Postfix branches are published as patch updates. Out-of-support branches are not published by this project.
