"""How does a site turn a client away? The challenge type, the headers and the page itself.

`name_control.py` recorded whether a site served a client. It did not keep what identifies the
check that refused it. This asks the same sites with six clients and keeps the whole answer, so
that it can be compared with the page of known settings (own_matrix.py):

    python    `python-requests`, which many sites refuse
    honest    `my-app/1.0`, which most of them serve
    inside    `my-app/1.0 python-requests/...`, which a list of names refuses too
    urllib    `Python-urllib`, which Browser Integrity Check refuses with error 1010
    headers   a browser's headers on Python's connection
    full      the whole browser profile

    uv run --with brotli --with backports.zstd python livetest/signatures.py run ROUTE
    uv run python livetest/signatures.py report

ROUTE is `datacentre`, `home` or `tor`. A run is a new file in livetest/name_control/signatures/,
and nothing is overwritten. All response headers, the time and one page of every kind of refusal from
every site go to livetest/raw/signatures/, which git ignores.
"""

from __future__ import annotations

import collections
import concurrent.futures as futures
import json
import random
import sys
import threading
import time
from typing import Any, Dict, List

import name_control as names
import own_matrix as matrix

from scraper.diagnosis import edge
from scraper.pacing import Trail

CLIENTS = ("python", "honest", "inside", "urllib", "headers", "full")
PUBLIC = names.ROUNDS / "signatures"
PRIVATE = matrix.HERE / "raw" / "signatures"
WORKERS = 60


def ask(client: str, url: str, own: names.Headers, proxies: Any, wait: float) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        r = names.send(
            client, url, names.headers_of(client, own, Trail().headers(url)), proxies, wait
        )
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
        for place, client in enumerate(random.sample(CLIENTS, len(CLIENTS))):
            if place:
                time.sleep(names.PAUSE)
            got = ask(client, url, own, proxies, wait)
            while "error" in got and not names.online():
                time.sleep(5.0)
                got = ask(client, url, own, proxies, wait)
            body = got.get("body", b"").decode("utf-8", "replace")
            who = edge(got.get("headers", {}), body) or ""
            record.add(url, {"client": client}, got, edge=who)


def run(route: str) -> None:
    own = names.base.default_headers()
    names.check(own, CLIENTS)
    if route == "tor":
        import pool

        blocked = pool.ready() if not pool.auth_required() else "the tor-pool wants a login"
        if blocked:
            sys.exit(blocked)
    # Pages that a site serves are not kept: one was a redirect that Windows Defender blocks.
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


def report() -> None:
    """Challenge types by client, and the sites that refuse a library's name in each way."""
    for path in sorted(PUBLIC.glob("*.jsonl")):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            # Anubis sends its test with status 200, and the files hold `served` there.
            if row["outcome"] == "served" and row.get("edge") == "Anubis":
                row["outcome"] = "challenge"
        by_site: Dict[str, Dict[str, Dict[str, Any]]] = collections.defaultdict(dict)
        for row in rows:
            by_site[row["setting"]][row["client"]] = row
        # A run that is not over yet has sites with some of the clients only.
        by_site = {url: seen for url, seen in by_site.items() if len(seen) == len(CLIENTS)}
        print(f"\n{path.stem}: {len(by_site)} sites")
        for client in CLIENTS:
            shown = collections.Counter(sign(site[client]) for site in by_site.values())
            print(f"  {client:8}", dict(shown.most_common(7)))
        ways: Dict[str, List[str]] = collections.defaultdict(list)
        for url, answers in by_site.items():
            if answers["honest"]["outcome"] == "served" != answers["python"]["outcome"]:
                ways[sign(answers["python"])].append(names.operator(url))
        print("  refuse `python` and serve `honest`, operators:")
        for way, who in sorted(ways.items(), key=lambda x: -len(set(x[1]))):
            print(f"    {len(set(who)):3}  {way}")


def sign(row: Dict[str, Any]) -> str:
    parts = (
        row["outcome"],
        row.get("status"),
        row.get("challenge"),
        row.get("code"),
        row.get("edge"),
    )
    return " ".join(str(part) for part in parts if part)


def main() -> None:
    args = sys.argv[1:]
    if args == ["report"]:
        report()
    elif len(args) == 2 and args[0] == "run" and args[1] in ("datacentre", "home", "tor"):
        run(args[1])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
