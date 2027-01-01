---
name: releasing
description: Release lncrawl-scraper to PyPI. Use when publishing a version or changing its release workflows.
---

# Releasing lncrawl-scraper

1. Write the section at the top of `CHANGELOG.md`: `## [x.y.z] - YYYY-MM-DD`. **Its number is the version**, so choose patch,
   minor or major there. A pre-release is written out, as in `## [1.2.0rc1]`. Push it to `main`.
2. Run the **Bump Version** workflow. It has no inputs.
3. Watch **Release** and **Publish**, which follow by themselves.

What they do: `bump.yml` writes the version into `pyproject.toml` and `uv.lock`, commits, and pushes the tag. It fails if the
tag exists already, which some older numbers do. `release.yml` runs CI, builds, and makes the GitHub release from the section.
It fails without one, or when the tag and the package disagree. `publish.yml` uploads to PyPI by trusted publishing, without a
token.

Pushing a `v*` tag by hand starts the same release. Pre-releases are marked as such, and `pip` skips them without `--pre`.
