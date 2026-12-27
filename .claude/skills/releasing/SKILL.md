---
name: releasing
description: How to cut a release of lncrawl-scraper — the Bump Version workflow (incl. pre-releases), the tag → release → PyPI publish chain, and CHANGELOG handling. Use when publishing a new version.
---

# Releasing lncrawl-scraper

Releases are automated through three GitHub Actions workflows. A single manual
"Bump Version" run cascades all the way to a published GitHub Release (with
artifacts + changelog) and a PyPI upload.

## The pipeline

```
Bump Version (manual, no inputs)
  → version from the top CHANGELOG section → commit pyproject.toml + uv.lock → push tag vX.Y.Z
      → release.yml (started by bump.yml, or by pushing a v* tag by hand)
          → CI → uv build → twine check → extract CHANGELOG section
          → create GitHub Release (artifacts + notes; pre-release auto-flagged)
              → publish.yml (started by release.yml)
                  → uv build → twine check → PyPI via OIDC trusted publishing
```

- **bump.yml** takes no inputs. It reads the version from the first `## [x.y.z]`
  heading of `CHANGELOG.md`, and fails if that tag already exists.
- **release.yml** verifies that the tag matches the package version, extracts the
  matching CHANGELOG section as notes, and creates the GitHub Release. It fails
  without such a section. PEP 440 pre-release/dev versions (`aN`/`bN`/`rcN`/`.devN`)
  are marked as GitHub pre-releases.
- **publish.yml** uploads to PyPI via trusted publishing (no token). PyPI
  auto-classifies pre-release versions, so plain `pip install` won't pick them up
  unless users pass `--pre`.

## To cut a release

1. **Update `CHANGELOG.md` first.** Its top heading, `## [x.y.z] - YYYY-MM-DD`,
   decides the version, so choose patch, minor or major there. For a pre-release
   write it out, as in `## [1.2.0rc1]`. Push it to `main`.
2. Run the **Bump Version** workflow from the Actions tab.
3. That's it. Watch the **Release** and **Publish** workflow runs.

## Notes & gotchas

- A manual `git tag vX.Y.Z && git push --tags` also works — the version-match
  guard in release.yml rejects a tag that disagrees with `pyproject.toml`.
- First PyPI publish requires registering `lncrawl/scraper` as a trusted
  publisher for the `lncrawl-scraper` project on PyPI (the `pypi` GitHub
  environment, no API token).
- Local manual release commands, if ever needed: `uv run poe build` then
  `uv run poe publish`.