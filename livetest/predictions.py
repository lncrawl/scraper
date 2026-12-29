"""Do real sites behave as the page with Bot Fight Mode did? Predicted first, then asked.

own_matrix.py found rules on a page whose settings are known. Some of them no site had been asked
about: a file is left open, one connection is refused whatever its name, a capital letter
matters. Here they are predictions for other people's sites:

    who    the operators that answered all sixteen clients of an earlier round like that page
           (`own_site.compare`), so the choice does not depend on what is asked now
    what   the nine answers in BATTERY, written down before the first request

A site with a rule of its own, such as "no python-requests", would fail most of them.

    uv run --with brotli --with backports.zstd python livetest/predictions.py run ROUTE
    uv run python livetest/predictions.py report

ROUTE is `datacentre`, `home` or `tor`. All sites of the main experiment are asked, nine requests
each, so that the sites without a prediction show what the answers look like by chance. A run is
a new file in livetest/name_control/predictions/, and nothing is overwritten.
"""

from __future__ import annotations

import collections
import concurrent.futures as futures
import json
import random
import sys
import threading
import time
import urllib.parse
from typing import Any, Dict, List, NamedTuple, Set

import name_control as names
import own_matrix as matrix
import requests
from curl_cffi import requests as curl

from scraper.diagnosis import edge
from scraper.pacing import Trail

PUBLIC = names.ROUNDS / "predictions"
PRIVATE = matrix.HERE / "raw" / "predictions"
WORKERS = 60


class Ask(NamedTuple):
    name: str
    let_in: bool  # what Bot Fight Mode did on the page of known settings
    link: str = ""  # Python's own connection, or a profile of curl_cffi
    path: str = ""


BATTERY: Dict[str, Ask] = {
    "library": Ask("python-requests/2.34.2", False),
    "invented": Ask("my-app/1.0", True),
    "listed word": Ask("my-crawler/1.0", False),
    "similar word": Ask("spider", True),
    "small letters": Ask("axios/1.13.2", False),
    "capital": Ask("Axios/1.13.2", True),
    "old connection": Ask("my-app/1.0", False, link="edge101"),
    "new connection": Ask("my-app/1.0", True, link="chrome154"),
    "file": Ask("python-requests/2.34.2", True, path="robots.txt"),
}


def send(ask: Ask, url: str, own: names.Headers, proxies: Any, wait: float) -> Dict[str, Any]:
    heads = {**names.base.merged(own["P"], Trail().headers(url)), "User-Agent": ask.name}
    url = urllib.parse.urljoin(url, "/" + ask.path) if ask.path else url
    started = time.monotonic()
    try:
        if ask.link:
            with curl.Session(impersonate=ask.link, default_headers=False) as use:  # type: ignore
                r: Any = use.get(
                    url, headers=heads, timeout=wait, verify=False, proxies=proxies or {}
                )
        else:
            with requests.Session() as plain:
                plain.headers.clear()
                plain.trust_env = False
                r = plain.get(url, headers=heads, timeout=wait, verify=False, proxies=proxies)
        got: Dict[str, Any] = {
            "status": r.status_code,
            "proto": "",
            "headers": {str(k): str(v) for k, v in r.headers.items()},
            "body": (r.content or b"")[:65536],
        }
    except Exception as exc:  # noqa: BLE001 - a failure is a result and is recorded
        got = {"error": type(exc).__name__}
    return {**got, "ms": round(1000 * (time.monotonic() - started))}


def site(
    index: int, url: str, own: names.Headers, record: matrix.Record, route: str, gate: Any
) -> None:
    proxies, wait = (names.tor(index), 20.0) if route == "tor" else (None, names.base.TIMEOUT)
    with gate:
        for place, title in enumerate(random.sample(list(BATTERY), len(BATTERY))):
            if place:
                time.sleep(names.PAUSE)
            got = send(BATTERY[title], url, own, proxies, wait)
            while "error" in got and not names.online():
                time.sleep(5.0)
                got = send(BATTERY[title], url, own, proxies, wait)
            body = got.get("body", b"").decode("utf-8", "replace")
            who = edge(got.get("headers", {}), body) or ""
            record.add(url, {"ask": title}, got, edge=who)


def run(route: str) -> None:
    own = names.base.default_headers()
    if route == "tor":
        import pool

        blocked = pool.ready() if not pool.auth_required() else "the tor-pool wants a login"
        if blocked:
            sys.exit(blocked)
    record = matrix.Record(route, PUBLIC, PRIVATE, served=False)
    gates: Dict[str, Any] = collections.defaultdict(lambda: threading.Semaphore(names.PER_DOMAIN))
    with futures.ThreadPoolExecutor(WORKERS // 2 if route == "tor" else WORKERS) as workers:
        jobs = [
            workers.submit(site, i, url, own, record, route, gates[names.domain(url)])
            for i, url in enumerate(names.sites())
        ]
        for job in jobs:
            job.result()
    record.flush()
    print(f"{record.name}: {record.count} answers in {time.monotonic() - record.started:.0f}s")


def chosen(rounds: Dict[str, Set[str]], route: str) -> Set[str]:
    return set().union(*(rounds[k] for k in rounds if k.startswith(ROUNDS[route])))


ROUNDS = {"datacentre": "a", "home": "b", "tor": "tor"}


def predicted() -> Dict[str, Set[str]]:
    """By round, the sites behind Cloudflare that answered all sixteen clients like the page."""
    page = json.loads(names.OWN.read_text(encoding="utf-8"))["datacentre"]["bot fight mode"]
    like = {client: answers[0][0] for client, answers in page.items()}
    out: Dict[str, Set[str]] = {}
    for data in names.load():
        out[data["round"]] = {
            row["url"]
            for row in filter(names.usable, data["rows"])
            if any("loudflare" in (row[c][2] or "") for c in names.CLIENTS)
            and all(row[c][0] == like[c] for c in names.CLIENTS)
        }
    return out


def let_in(row: Dict[str, Any]) -> Any:
    """Whether the client got past the edge. None if the answer does not say."""
    if row["outcome"] in ("silent", "error", "limited"):
        return None
    # A site without the file still let the request through.
    return row["outcome"] in ("served", "moved") or row.get("status") in (404, 410)


def report() -> None:
    rounds = predicted()
    for path in sorted(PUBLIC.glob("*.jsonl")):
        route = path.stem.rsplit("-", 1)[0]
        sites: Dict[str, Dict[str, Any]] = collections.defaultdict(dict)
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            sites[row["setting"]][row["ask"]] = let_in(row)
        whole = {u: got for u, got in sites.items() if len(got) == len(BATTERY)}
        whole = {u: got for u, got in whole.items() if None not in got.values()}
        print(f"\n{path.stem}: {len(sites)} sites, {len(whole)} answered everything")
        fits = {
            u: sum(got[t] == ask.let_in for t, ask in BATTERY.items()) for u, got in whole.items()
        }
        groups = {
            "predicted from this route": chosen(rounds, route),
            "predicted from the data centre": chosen(rounds, "datacentre"),
        }
        groups["no prediction"] = set(whole) - set().union(*groups.values())
        for title, group in groups.items():
            by: Dict[str, List[int]] = collections.defaultdict(list)
            for url in group & set(whole):
                by[names.operator(url)].append(fits[url])
            tally = collections.Counter(min(v) for v in by.values())
            shown = ", ".join(f"{k} of 9: {n}" for k, n in sorted(tally.items(), reverse=True))
            print(f"  {title:32}{len(by):4} operators | right answers {shown}")
            each = {
                t: sum(whole[u][t] == a.let_in for u in group & set(whole))
                for t, a in BATTERY.items()
            }
            print(f"  {'':32}{len(group & set(whole)):4} sites     |", each)


def main() -> None:
    args = sys.argv[1:]
    if args == ["report"]:
        report()
    elif len(args) == 2 and args[0] == "run" and args[1] in ROUNDS:
        run(args[1])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
