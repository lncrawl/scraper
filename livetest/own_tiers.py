"""The library itself against a page of one's own, under settings switched one at a time.

`own_site.py` and `own_matrix.py` ask the page with clients built for the measurement. This
asks it with `Scraper`, so what is checked is the order of the tiers, what is remembered of
a site, and how each answer is read:

- a profile that Bot Fight Mode challenges, then the name, then the name first from memory
- a name that is on the list, and a retrieval without any name
- a `HEAD` and a `POST` at a site remembered as one that serves the name
- the remembered name under a setting that turns it away, with and without a challenge
- what the request of the `named` tier gets under each setting, name by name

    uv run python livetest/own_tiers.py check     # asks once, changes nothing
    uv run python livetest/own_tiers.py run
    uv run python livetest/own_tiers.py run "content bots" "all but attack mode"
    uv run python livetest/own_tiers.py report

It needs what own_site.py needs. Every request leaves from this machine as it is connected,
which is the data centre address of the other scripts when a VPN is on. The address of the
page, the zone and the token are taken out of everything that is printed or written.
"""

from __future__ import annotations

import io
import json
import logging
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

import name_control as names
import own_matrix
import own_site
import requests

from scraper import (
    ImpersonateTransport,
    PacingPolicy,
    PlainTransport,
    Scraper,
    ScraperConfig,
    ScraperError,
)
from scraper.diagnosis import _cf_code, claimed_identity, diagnose, listed_word

OUT = names.ROUNDS / "own-tiers.json"
# On no list, and it says nothing of a browser.
NAME = "tier-check/1.0"
# A profile that Bot Fight Mode challenges over its connection alone, with any name.
OLD = "chrome116"
# Refused by Browser Integrity Check at the start of a name, and not on the list of Bot
# Fight Mode: the one name that can be learned under one setting and refused under another.
REFUSED_BY_THE_CHECK = "lwp-trivial/1.41"
LISTED = "curl/8.17.0"
PATIENCE = 200.0
STEP = 6.0

Row = Dict[str, Any]

# What the unchanged request of `requests`, `Python-urllib` and the name of this script get
# once a setting is in force. A setting is asked about only after all three answer so, twice
# in a row. No two settings that follow each other have the same three answers.
SETTINGS: Dict[str, Tuple[Dict[str, Any], Tuple[int, int, int]]] = {
    "nothing": ({}, (200, 200, 200)),
    "bot fight mode": (own_matrix.FIGHT, (403, 403, 200)),
    "under attack mode": ({"security_level": "under_attack"}, (403, 403, 403)),
    "nothing again": ({}, (200, 200, 200)),
    "browser integrity check": ({"browser_check": "on"}, (200, 403, 200)),
    "content bots": ({"content_bots_protection": "block"}, (403, 403, 403)),
    "all but attack mode": (
        {"browser_check": "on", **own_matrix.BLOCK, **own_matrix.FIGHT},
        (403, 403, 200),
    ),
}

# The names asked the way the `named` tier asks, under every setting.
PROBES: Tuple[str, ...] = (
    "",
    NAME,
    REFUSED_BY_THE_CHECK,
    "curl",
    LISTED,
    "my-curl-app/1.0",
    "curl_cffi/0.17.1",
    "node",
    "my-node-app/1.0",
    "undici",
    "Java-http-client/21.0.5",
    "my-app Java-http-client/21.0.5",
    "my-crawler/1.0",
)


class Hidden(io.TextIOBase):
    """A stream that never passes on the page's address, the zone or the token."""

    def __init__(self, under: Any, words: List[str]) -> None:
        self._under = under
        self._words = sorted((w for w in words if w), key=len, reverse=True)

    def clean(self, text: str) -> str:
        for word in self._words:
            text = text.replace(word, "<hidden>")
        return text

    def write(self, text: str) -> int:
        self._under.write(self.clean(text))
        return len(text)

    def flush(self) -> None:
        self._under.flush()


def hide(known: Mapping[str, str]) -> Hidden:
    host = urlsplit(known["OWN_SITE"]).hostname or ""
    labels = host.split(".")
    # The page's host and every domain above it, down to two labels.
    above = [".".join(labels[i:]) for i in range(max(1, len(labels) - 1))]
    words = [known["CF_API_TOKEN"], known["CF_ZONE_ID"], known["OWN_SITE"], host, *above]
    out = Hidden(sys.stdout, words)
    sys.stdout = out  # type: ignore[assignment]
    sys.stderr = Hidden(sys.stderr, words)  # type: ignore[assignment]
    return out


class Heard(logging.Handler):
    """The warnings of the library, kept with the retrieval they were given in."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.said: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.said.append(record.getMessage())


def answer(method: str, response: requests.Response, sent: Optional[List[str]] = None) -> Row:
    body = response.text[:20000] if method != "HEAD" else ""
    read = diagnose(
        status=response.status_code, headers=response.headers, body=body, url="https://page/"
    )
    row: Row = {
        "method": method,
        "status": response.status_code,
        "mitigated": response.headers.get("cf-mitigated", ""),
        "code": _cf_code(body) or "",
        "bytes": len(response.content),
        "read": read.action.name.lower(),
        "layer": read.layer.name.lower() if read.layer is not None else "",
    }
    if sent is not None:
        row["sent"] = sent
    return row


class Profile(ImpersonateTransport):
    def __init__(self, target: str, seen: List[Row]) -> None:
        super().__init__(target)
        self._seen = seen
        self._port = 0

    def _check_peer(self, url: str, raw: Any, addresses: List[str]) -> None:
        # The port this machine sent from. The same one again is the same connection.
        self._port = int(getattr(raw, "local_port", 0) or 0)
        super()._check_peer(url, raw, addresses)

    def _send_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> requests.Response:
        response = super()._send_once(method, url, kwargs, addresses)
        row = {"client": "profile", **answer(method.upper(), response), "port": self._port}
        self._seen.append(row)
        return response


class Plain(PlainTransport):
    def __init__(self, seen: List[Row]) -> None:
        # As the scraper builds the one for the `named` tier.
        super().__init__(system_proxies=False)
        self._seen = seen

    def _send_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> requests.Response:
        response = super()._send_once(method, url, kwargs, addresses)
        # The names of the headers that went out, which is what the tier promises.
        sent = sorted(name.lower() for name in response.request.headers)
        self._seen.append({"client": "named", **answer(method.upper(), response, sent)})
        return response


class Visitor:
    """One scraper with a memory of its own, and a record of every request it sent."""

    def __init__(self, target: str, app_name: str, folder: Path) -> None:
        self.seen: List[Row] = []
        self.heard = Heard()
        logging.getLogger("scraper").addHandler(self.heard)
        config = ScraperConfig(
            impersonate=target,
            app_name=app_name,
            named_transport=Plain(self.seen) if app_name else None,
            data_dir=folder,
            # The order is what is asked about, and a page of one's own needs no patience.
            pacing=PacingPolicy(interval=1.0, ceiling=4.0, max_interval=4.0, pause_chance=0.0),
        )
        # The profile the library would have taken by itself, where none is given.
        config.transport = Profile(config.profile(), self.seen)
        self.scraper = Scraper(config=config)

    def ask(self, clean: Callable[[str], str], url: str, method: str = "GET") -> Row:
        del self.seen[:]
        # The names of the cookies the profile's client holds, and never what is in them.
        held = sorted({cookie.name for cookie in self.scraper.transport.cookies})
        out: Row = {"asked": method, "holds": held}
        try:
            if method == "POST":
                response = self.scraper.post(url, data={"q": "1"})
            else:
                response = self.scraper.fetch(method, url)
            out["got"] = response.status_code
        except ScraperError as exc:
            out["raised"] = type(exc).__name__
            out["said"] = clean(str(exc))
        known = self.scraper.knows(url)
        out["requests"] = [dict(row) for row in self.seen]
        out["binding"] = known.binding.name.lower() if known.binding is not None else ""
        out["tier"] = known.tier
        if self.heard.said:
            # With what was said while the scraper was built, the first time.
            out["warned"] = [clean(text) for text in self.heard.said]
            del self.heard.said[:]
        return out

    def close(self) -> None:
        logging.getLogger("scraper").removeHandler(self.heard)
        self.scraper.close()


def bare(url: str, name: str, method: str = "GET") -> Row:
    """One request as the `named` tier sends it. Without a name, as `requests` sends it."""
    seen: List[Row] = []
    plain = Plain(seen)
    try:
        plain.send(method, url, headers={"user-agent": name} if name else {}, timeout=20)
    except requests.RequestException as exc:
        return {"method": method, "error": type(exc).__name__}
    finally:
        plain.close()
    return seen[-1]


def settled(url: str, wanted: Tuple[int, int, int]) -> float:
    """Seconds until the three sentinels answered as the setting says, twice in a row."""
    started, right = time.monotonic(), 0
    time.sleep(own_site.SETTLE)
    while time.monotonic() - started < PATIENCE:
        now = (
            bare(url, "").get("status"),
            bare(url, "Python-urllib/3.14").get("status"),
            bare(url, NAME).get("status"),
        )
        right = right + 1 if now == wanted else 0
        if right == 2:
            return round(time.monotonic() - started, 1)
        time.sleep(STEP)
    return 0.0


def show(title: str, row: Row) -> None:
    trail = ", ".join(
        f"{r['client']} {r['method']} {r['status']}"
        + (f" from port {r['port']}" if r.get("port") else "")
        + (f" {r['mitigated']}" if r["mitigated"] else "")
        + (f" {r['code']}" if r["code"] else "")
        for r in row["requests"]
    )
    end = row.get("got") or f"{row.get('raised')}: {row.get('said')}"
    kept = f"{row['binding'] or '-'} / {row['tier'] or '-'}"
    print(f"  {title:34} [{trail or 'no request'}] -> {end} | remembers {kept}")
    if row.get("holds"):
        print(f"      held before it: {', '.join(row['holds'])}")
    for text in row.get("warned", []):
        print(f"      warned: {text}")


def run(only: Tuple[str, ...] = ()) -> None:
    if set(only) - set(SETTINGS):
        sys.exit(f"no such setting: {', '.join(sorted(set(only) - set(SETTINGS)))}")
    known = own_site.secrets()
    out = hide(known)
    logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
    url = known["OWN_SITE"]
    data: Dict[str, Any] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        # These three keep their memory from one setting to the next.
        old = Visitor(OLD, NAME, root / "old")
        new = Visitor("", NAME, root / "new")
        perl = Visitor(OLD, REFUSED_BY_THE_CHECK, root / "perl")
        zone = own_matrix.opened()
        try:
            for setting, (change, wanted) in SETTINGS.items():
                if only and setting not in only:
                    continue
                try:
                    zone.write({**own_matrix.OFF, **change})
                except RuntimeError as exc:
                    print(f"\n{setting}: not asked, {exc}")
                    continue
                took = settled(url, wanted)
                print(f"\n{setting}" + (f", in force after {took:.0f}s" if took else ""))
                if not took:
                    print("  the sentinels never answered as the setting says: not asked")
                    continue
                found: Dict[str, Any] = {"settled": took, "probes": {}, "asked": []}
                data[setting] = found

                for name in PROBES:
                    row = bare(url, name)
                    found["probes"][name] = row
                    word = listed_word(name) or claimed_identity(name)
                    print(
                        f"  as the named tier, {name or '(the name of requests)':32}"
                        f" {row.get('status')} {row.get('mitigated', '')} {row.get('code', '')}"
                        f" read as {row.get('read')} {row.get('layer', '')}"
                        + (f" | the library warns of `{word}`" if word else "")
                    )
                    time.sleep(1.0)
                found["probes"]["HEAD"] = bare(url, NAME, "HEAD")
                print(f"  as the named tier, a HEAD: {found['probes']['HEAD']}")

                def ask(title: str, who: Visitor, method: str = "GET") -> None:
                    row = who.ask(out.clean, url, method)
                    found["asked"].append({"who": title, **row})
                    show(title, row)
                    time.sleep(1.0)

                ask("old profile and a name", old)
                ask("the same again", old)
                ask("the same, a HEAD", old, "HEAD")
                ask("the same, a POST", old, "POST")
                ask("the same, a GET after it", old)
                ask("current profile and a name", new)
                ask("the same again", new)
                ask("old profile, a name on a check's list", perl)
                ask("the same again", perl)
                for title, target, name in (
                    ("old profile, no name", OLD, ""),
                    ("old profile, a listed name", OLD, LISTED),
                    ("new visitor, old profile and a name", OLD, NAME),
                ):
                    fresh = Visitor(target, name, root / f"{setting} {title}")
                    try:
                        ask(title, fresh)
                        ask("the same again", fresh)
                    finally:
                        fresh.close()
                if not only:
                    # A part of the run is for looking at, and is not what the file holds.
                    text = json.dumps(data, indent=1) + "\n"
                    OUT.write_text(out.clean(text), encoding="utf-8", newline="\n")
        finally:
            own_site.restore(zone)
            for visitor in (old, new, perl):
                visitor.close()


def check() -> None:
    """Under the settings as they are, and without a change to any of them."""
    known = own_site.secrets()
    out = hide(known)
    logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
    print("settings now:", own_site.Zone(known["CF_ZONE_ID"], known["CF_API_TOKEN"]).read())
    print("as the named tier:", bare(known["OWN_SITE"], NAME))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        visitor = Visitor(OLD, NAME, Path(folder))
        try:
            show("old profile and a name", visitor.ask(out.clean, known["OWN_SITE"]))
            show("the same, a HEAD", visitor.ask(out.clean, known["OWN_SITE"], "HEAD"))
        finally:
            visitor.close()


def report() -> None:
    for setting, found in json.loads(OUT.read_text(encoding="utf-8")).items():
        print(f"\n{setting}, in force after {found['settled']:.0f}s")
        for name, row in found["probes"].items():
            print(
                f"  as the named tier, {name or '(the name of requests)':32}"
                f" {row.get('method')} {row.get('status')} {row.get('mitigated', '')}"
                f" {row.get('code', '')} read as {row.get('read')} {row.get('layer', '')}"
            )
        for row in found["asked"]:
            show(row["who"], row)


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["run"]:
        run(tuple(args[1:]))
    elif args == ["check"]:
        check()
    elif args == ["report"]:
        report()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
