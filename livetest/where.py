"""Where the sites see this machine, and whether its clock belongs there.

A VPN moves the address and leaves the clock behind. Found live: with one on, no browser got
through a challenge on any of six sites, and S27 failed as if the solver had broken. With it
off all six opened. Nothing in the output said why, so the scripts say this first.

The clock is how the VPN shows, not what the sites refused: a browser given the time zone of
the VPN's country was turned away all the same.

Printed and never written to a file. What the harness records is published; see `privacy.py`.
"""

from __future__ import annotations

import sys
import zoneinfo
from datetime import datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any, List, Set, Tuple

import requests

TRACE = "https://www.cloudflare.com/cdn-cgi/trace"
"""Asked of Cloudflare, since it is Cloudflare's idea of the country that counts here."""

_WINDOWS_ZONE = r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation"


def country(timeout: float = 8.0) -> str:
    """The code of the country this machine's address is in, or ``""`` when nobody says."""
    try:
        answer = requests.get(TRACE, timeout=timeout).text
    except OSError:
        return ""
    fields = dict(line.split("=", 1) for line in answer.splitlines() if "=" in line)
    return fields.get("loc", "")


def clock() -> Tuple[str, timedelta]:
    """The time zone a browser here reports, and how far it is from UTC now."""
    if sys.platform == "win32":
        # Asked of Windows. Python follows a `TZ` variable there and browsers do not, so one
        # set to match a VPN would look right here and change nothing for them.
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WINDOWS_ZONE) as key:
            name = str(winreg.QueryValueEx(key, "TimeZoneKeyName")[0])
            behind = int(winreg.QueryValueEx(key, "ActiveTimeBias")[0])
        # Minutes behind UTC, and a zone ahead of it is a negative number stored unsigned.
        return name, timedelta(minutes=-(behind - 2**32 if behind >= 2**31 else behind))
    now = datetime.now().astimezone()
    return now.tzname() or "", now.utcoffset() or timedelta()


def offsets(code: str) -> Set[timedelta]:
    """How far from UTC any part of a country is now. Empty when there is no list to look in."""
    tables: List[Any] = [Path(root) / "zone.tab" for root in zoneinfo.TZPATH]
    try:
        tables.append(resources.files("tzdata") / "zoneinfo" / "zone.tab")
    except ModuleNotFoundError:
        pass
    for table in tables:
        if table.is_file():
            rows = [line.split("\t") for line in table.read_text(encoding="utf-8").splitlines()]
            zones = [zoneinfo.ZoneInfo(row[2]) for row in rows if row[0] == code]
            return {datetime.now(zone).utcoffset() or timedelta() for zone in zones}
    return set()


def describe(code: str, name: str, offset: timedelta, there: Set[timedelta]) -> List[str]:
    """What to print, given where the address is and what the clock says."""
    minutes = int(offset.total_seconds() // 60)
    sign = "-" if minutes < 0 else "+"
    zone = f"{name} (UTC{sign}{abs(minutes) // 60:02}:{abs(minutes) % 60:02})"
    lines = [f"address in {code or 'an unknown country'}, clock on {zone}"]
    if there and offset not in there:
        lines += [
            f"WARNING: no part of {code} is on that time. This is probably a VPN or a proxy, or a",
            "  container left on UTC. Cloudflare challenges far more sites from such an address and",
            "  may let no browser through, which shows up below as the library failing.",
        ]
    return lines


def report() -> None:
    """Print where this machine appears to be, and warn when its clock says otherwise."""
    code = country()
    name, offset = clock()
    print("\n".join(describe(code, name, offset, offsets(code))) + "\n", flush=True)


if __name__ == "__main__":
    report()
