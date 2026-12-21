# Using these images with Renovate

This guide is for repositories that consume the `docker-postfix` images. The
producer-side Renovate setup is documented in [Renovate operations](renovate.md).

## Published packages

| Flavor | Package | Alias |
| --- | --- | --- |
| standard | `ghcr.io/jenserat/docker-postfix` | `3.11.8`, `3.11`, `3`, `latest` |
| dev | `ghcr.io/jenserat/docker-postfix-dev` | `3.11.8-dev` |

The immutable tag in both packages is the composite version string:

```text
3.11.8_1_13.8_aabbccdd
 |      | |     |
 |      | |     +-- git short ID of the build commit
 |      | +-------- Debian point release
 |      +---------- image compatibility version
 +----------------- Postfix version (SemVer core)
```

Pin the composite tag when you want Renovate to follow Postfix releases while
keeping the image compatibility visible. Do not pin the `latest` alias.

## Renovate configuration

```json5
{
  "$schema": "https://docs.renovatebot.com/renovate-schema.json",
  "extends": ["config:recommended"],
  "packageRules": [
    {
      "description": "Postfix is the version; image compatibility is numeric build metadata; OS and git ID are ignored",
      "matchDatasources": ["docker"],
      "matchPackageNames": [
        "ghcr.io/jenserat/docker-postfix",
        "ghcr.io/jenserat/docker-postfix-dev"
      ],
      "versioning": "regex:^(?<major>\\d+)\\.(?<minor>\\d+)\\.(?<patch>\\d+)_(?<build>\\d+)_.*$"
    },
    {
      "description": "Follow Postfix minor and patch releases automatically",
      "matchDatasources": ["docker"],
      "matchPackageNames": [
        "ghcr.io/jenserat/docker-postfix",
        "ghcr.io/jenserat/docker-postfix-dev"
      ],
      "matchUpdateTypes": ["minor", "patch"],
      "automerge": true
    },
    {
      "description": "Never automerge an image compatibility change; it needs human verification",
      "matchDatasources": ["docker"],
      "matchPackageNames": [
        "ghcr.io/jenserat/docker-postfix",
        "ghcr.io/jenserat/docker-postfix-dev"
      ],
      "matchJsonata": ["$split(newValue, '_')[1] != $split(currentValue, '_')[1]"],
      "automerge": false,
      "addLabels": ["manual-review", "image-compatibility"]
    },
    {
      "description": "Postfix major releases need review",
      "matchDatasources": ["docker"],
      "matchPackageNames": [
        "ghcr.io/jenserat/docker-postfix",
        "ghcr.io/jenserat/docker-postfix-dev"
      ],
      "matchUpdateTypes": ["major"],
      "automerge": false
    }
  ]
}
```

## Why it is written this way

- **`major`, `minor`, `patch`** are the Postfix version. Renovate therefore
  classifies a Postfix patch as a patch update and a new Postfix branch as a
  minor or major update.
- **`build`** is the image compatibility number. Renovate's regex versioning
  treats `build` updates like patch updates, so a compatibility bump is still
  *proposed* instead of being silently ignored.
- **The JSONata rule** compares the compatibility component of the current and
  proposed tags. When they differ, it overrides the earlier automerge rule and
  labels the PR for manual verification. JSONata array indexing is zero-based,
  so `[1]` is the second underscore-separated component.
- **OS and git ID** are outside every capture group. They are ignored for
  ordering: a rebuild with a new Debian point release or commit does not create
  an update by itself, and it does not block a Postfix update either.
- All capture groups are purely numeric, which Renovate's regex versioning
  requires.

Validate the config with:

```sh
npx --yes --package renovate renovate-config-validator renovate.json
```

The schema validator does not evaluate JSONata, so confirm the compatibility
rule with a Renovate dry run against a repository that has an older pin.

## Pinning aliases instead

If you pin `ghcr.io/jenserat/docker-postfix:3.11.8`, the default `semver`
versioning already works and Renovate proposes `3.11.9`. You lose the
compatibility information because the alias does not contain it. The dev alias
`3.11.8-dev` needs its own rule if you use it:

```json5
{
  "matchDatasources": ["docker"],
  "matchPackageNames": ["ghcr.io/jenserat/docker-postfix-dev"],
  "matchCurrentVersion": "/-dev$/",
  "versioning": "regex:^(?<major>\\d+)\\.(?<minor>\\d+)\\.(?<patch>\\d+)-dev$"
}
```

## Notes

- Docker tags cannot contain `+`, so the version string uses `_` everywhere,
  including the OCI label. It is not valid SemVer; the regex parser above is
  what makes it Renovate-compatible.
- Re-releasing the same commit is refused by design: the composite tag is
  already taken. A new release needs a new commit.
- Use `allowedVersions` if you want to stay on one Postfix branch, for example
  `"/^3\\.11\\./"`.
