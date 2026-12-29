"""`CdpSolver(tick=True)` against a page of one's own, under Under Attack Mode.

A `Scraper` asks for the page twice with each solver. The first request has to earn the
clearance in the hidden browser, and the second has to be served to the HTTP client that
brings it. Without the tick the browser is expected to be still at the check when its time
runs out, from an address that the check shows its box to, and to pass from any other.

    uv run python livetest/own_tick.py          # without the tick, then with it
    uv run python livetest/own_tick.py 1 1      # with it, twice

It needs what own_site.py needs, and a Chrome. Every request leaves from this machine as it is
connected. The settings are put back at the end. The address of the page, the zone and the
token are taken out of everything that is printed.
"""

from __future__ import annotations

import logging
import sys
import tempfile
import time
from pathlib import Path

import own_matrix
import own_site
import own_tiers

from scraper import CdpSolver, Scraper, ScraperConfig, ScraperError, pick_chromium

BUDGET = 45.0


def ask(url: str, tick: bool, clean: own_tiers.Hidden) -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        config = ScraperConfig(
            browser=CdpSolver(executable=pick_chromium(), mode="headless", tick=tick),
            remember=str(Path(folder) / "memory.json"),
            solve_timeout=BUDGET,
        )
        with Scraper(origin=url, config=config) as scraper:
            for turn in ("first", "second"):
                began = time.monotonic()
                try:
                    response = scraper.get(url)
                    said = f"HTTP {response.status_code}, {len(response.text)} characters"
                except ScraperError as exc:
                    said = clean.clean(f"{type(exc).__name__}: {str(exc)[:260]}")
                took = time.monotonic() - began
                print(f"  tick={tick}, {turn} request, {took:.0f}s: {said}", flush=True)


def main() -> None:
    arms = [arg == "1" for arg in sys.argv[1:]] or [False, True]
    known = own_site.secrets()
    out = own_tiers.hide(known)
    logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
    logging.getLogger("scraper.cdp").setLevel(logging.INFO)
    url = known["OWN_SITE"]
    zone = own_matrix.opened()
    try:
        zone.write({**own_matrix.OFF, "security_level": "under_attack"})
        took = own_tiers.settled(url, (403, 403, 403))
        if not took:
            print("the sentinels never answered as the setting says: not asked")
            return
        print(f"under attack mode, in force after {took:.0f}s")
        for tick in arms:
            ask(url, tick, out)
            time.sleep(5.0)
    finally:
        own_site.restore(zone)


if __name__ == "__main__":
    main()
