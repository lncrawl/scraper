"""Keeping the address these scripts were run from out of what they write.

What the harness records is committed, and the report is published with the docs. Two
things put the machine's own address in it: a scenario that noted it outright, and
every Cloudflare page the harness saved, which prints the visitor's address in its
footer. Neither was noticed until four commits carried it. The `cf-ray` header gives away
less, but it ends in the code of the data centre nearest to the machine.

Every script that writes a file passes the text through :func:`scrub` first.
"""

from __future__ import annotations

import re
from typing import Set

PLACEHOLDER = "203.0.113.1"
"""Stands in for the real address. From the range reserved for documentation."""

_known: Set[str] = set()

# The footer of a Cloudflare page, as HTML and as that HTML inside a JSON string.
_CF_FOOTER = re.compile(r'(id=\\?"cf-footer-ip\\?">)[^<]*')
_CF_RAY = re.compile(r'("cf-ray": *")[^"]*', re.I)


def remember(address: str) -> None:
    """Note *address* as this machine's own, so :func:`scrub` removes it everywhere."""
    address = (address or "").strip()
    if address and address != PLACEHOLDER:
        _known.add(address)


def learn(timeout: float = 8.0) -> None:
    """Ask what address this machine leaves by, and remember it. Quiet when it cannot."""
    import requests

    try:
        answer = requests.get("https://check.torproject.org/api/ip", timeout=timeout).json()
    except (OSError, ValueError):
        return
    remember(str(answer.get("IP") or ""))


def scrub(text: str) -> str:
    """*text* without this machine's address, or the data centre that answered it."""
    text = _CF_FOOTER.sub(lambda found: found.group(1) + PLACEHOLDER, text)
    text = _CF_RAY.sub(lambda found: found.group(1) + "scrubbed", text)
    for address in _known:
        text = text.replace(address, PLACEHOLDER)
    return text
