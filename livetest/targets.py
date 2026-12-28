"""Build the target list from lncrawl's source definitions.

Every site lightnovel-crawler reads has a file in https://github.com/lncrawl/sources, and
the archive published from it is what the app itself downloads. Several hundred real sites,
a good share of them behind Cloudflare: a far better corpus than a handful of hosts picked
by hand, and the one this library actually has to work against.

    uv run poe live-targets

Downloaded rather than read from a sibling checkout, so this works without one and
everybody building the corpus builds the same corpus. Point `LNCRAWL_SOURCES` at a checkout
of that repository to use a working tree instead, which is the only way to include sites
that are not published yet.

Two kinds of site are left out:

- **Those that are turned off.** Nearly all of them are gone: expired domains, parked pages,
  servers that do not answer. A host that cannot answer is not evidence about a client, and
  it drags every arm's rate toward whatever share of the list is dead.
- **Most blogs of a shared platform.** WordPress.com and Blogspot serve more than a quarter of
  the sites. One edge answers for all of them, so counting each would let two services
  outvote the rest, and asking for each would send one service a hundred requests at once.

Writes livetest/targets.json.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import re
import sys
import zipfile
from typing import Any, Dict, Iterator, List, Tuple

import requests

HERE = pathlib.Path(__file__).parent

PUBLISHED = "https://lncrawl.github.io/sources/sources.zip"

PLATFORMS = {
    "wordpress.com": "WordPress.com",
    "home.blog": "WordPress.com",
    "blogspot.com": "Blogspot",
}
PER_PLATFORM = 5

# Read with a pattern because these are the only two keys needed, both are always plain
# top-level values, and a YAML parser would be a dependency for this one script.
_FIELD = re.compile(r"^(base_url|language):[ \t]*['\"]?([^\s'\"#]+)", re.MULTILINE)


def specs() -> Iterator[Tuple[str, str]]:
    """Every live source as (file, text), from a working tree or from what is published."""
    override = os.environ.get("LNCRAWL_SOURCES")
    if override:
        folder = pathlib.Path(override) / "specs"
        if not folder.is_dir():
            print(f"LNCRAWL_SOURCES has no specs folder: {folder}", file=sys.stderr)
            raise SystemExit(1)
        print(f"reading {folder}")
        for path in sorted(folder.glob("*.yaml")):
            yield f"specs/{path.name}", path.read_text("utf-8")
        return

    print(f"reading {PUBLISHED}")
    response = requests.get(PUBLISHED, timeout=60)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        for _, entry in sorted(manifest["specs"].items()):
            yield entry["file"], archive.read(entry["file"]).decode("utf-8")


def platform_of(host: str) -> str:
    return PLATFORMS.get(".".join(host.split(".")[-2:]), "")


def main() -> None:
    out: List[Dict[str, Any]] = []
    held: Dict[str, int] = {}
    total = 0
    for file, text in specs():
        total += 1
        fields = dict(_FIELD.findall(text))
        platform = platform_of(pathlib.PurePosixPath(file).stem)
        if platform:
            held[platform] = held.get(platform, 0) + 1
            if held[platform] > PER_PLATFORM:
                continue
        out.append({"url": fields["base_url"], "file": file, "lang": fields.get("language")})

    (HERE / "targets.json").write_text(json.dumps(out, indent=1), newline="\n")
    print(f"{len(out)} hosts from {total} live sources -> livetest/targets.json")
    for platform, count in sorted(held.items()):
        print(f"{min(count, PER_PLATFORM)} of {count} kept on {platform}")


if __name__ == "__main__":
    main()
