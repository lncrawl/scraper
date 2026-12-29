"""Does a client that is let in stay in? Six pages of a site, one after another.

`name_control.py` asked every site for its first page, once for each client. A client that
collects pages asks for more than one, and a site can count what it is asked. This follows
a site's own links from the first page, with three clients that each keep their cookies:

    bare      Python's connection and headers, named `my-app/1.0`, and nothing added
    firefox   the Firefox profile as it is normally used, which the library sends by default
    full      the Chrome profile as it is normally used, as in `name_control.py`

Every client asks for the first page. The links come from the first copy of it that was
served, and each client then asks for the same five, in the same order, with a pause before
every request. The order of the clients is random and differs from site to site. Only links
that a person could click are followed, on the same host, and none that is marked
`nofollow`, leads to a file or has to do with an account.

    uv run --with brotli --with backports.zstd python livetest/depth.py run ROUTE
    uv run python livetest/depth.py report          # no network

ROUTE is `datacentre`, `home` or `tor`. A run is a new file in livetest/name_control/depth/,
and nothing is overwritten. The time and the response headers of every request go to
livetest/raw/depth/, which git ignores.
"""

from __future__ import annotations

import collections
import concurrent.futures as futures
import datetime
import json
import pathlib
import random
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import header_control as base
import name_control as names
import requests
from curl_cffi import requests as curl

from scraper.diagnosis import _cf_code, diagnose, edge
from scraper.links import safe_links
from scraper.pacing import Trail

ARMS = ("bare", "firefox", "full")
PROFILES = {"firefox": "firefox", "full": base.PROFILE}
PAGES = 5
PAUSE = 2.0
WORKERS = 60
# A first page is read whole for its links, up to this much.
WHOLE = 1024 * 1024
PUBLIC = names.ROUNDS / "depth"
PRIVATE = base.HERE / "raw" / "depth"

FILE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|ico|css|js|json|xml|rss|atom|txt|pdf|zip|rar|7z|epub|mobi"
    r"|mp3|mp4|apk|exe)$",
    re.I,
)
ACCOUNT = re.compile(
    r"log-?in|log-?out|sign-?(?:in|up|out)|regist|account|password|profile|/user|/auth|/cart"
    r"|checkout|wp-admin|wp-login|/admin|/api/|/feed|subscribe|donat|premium|/search",
    re.I,
)

Headers = Dict[str, List[Tuple[str, str]]]
Row = Dict[str, Any]


def own_headers() -> Headers:
    """What each client sends of its own accord: Python's, Chrome's and Firefox's."""
    own = base.default_headers()
    server, url = base.echo_server()
    base.Echo.seen.clear()
    curl.get(url, impersonate=PROFILES["firefox"], timeout=5)
    server.shutdown()
    skip = {"host", "connection", "upgrade", "http2-settings"}
    return {
        "bare": own["P"],
        "full": own["B"],
        "firefox": [(k, v) for k, v in base.Echo.seen[0] if k.lower() not in skip],
    }


def headers_of(arm: str, own: Headers, trail: Trail, url: str) -> Dict[str, str]:
    if arm == "bare":
        return {**base.merged(own[arm], {}), "User-Agent": base.NAMED}
    return base.merged(own[arm], trail.headers(url))


def opened(arm: str) -> Any:
    """A session that keeps its cookies for as long as one site is asked."""
    if arm == "bare":
        session = requests.Session()
        session.headers.clear()
        session.trust_env = False
        return session
    return curl.Session(impersonate=PROFILES[arm], default_headers=False)


def check(own: Headers) -> None:
    """Stop unless every client sends the name it should and can read a compressed page."""
    server, url = base.echo_server()
    for arm in ARMS:
        sent = headers_of(arm, own, Trail(), url)
        for encoding in base.PACKED:
            base.Echo.seen.clear()
            with opened(arm) as session:
                body = session.get(url + encoding, headers=sent, timeout=5).content
            if body != b"ok":
                sys.exit(f"{arm} cannot decode {encoding}: see the packages named above")
            name = dict(base.Echo.seen[0]).get("User-Agent")
            if name != sent["User-Agent"]:
                sys.exit(f"{arm} went out as {name}")
    server.shutdown()


def grade(response: Any, url: str, name: str) -> Tuple[Row, str]:
    """The answer in a few words, by the rules of `name_control.one`, and the page."""
    raw = response.content or b""
    body = raw[: base.PEEK].decode("utf-8", "ignore")
    got = {str(k): str(v) for k, v in response.headers.items()}
    status = int(response.status_code)
    action = diagnose(status=status, headers=got, body=body, url=url, user_agent=name)
    found = base.TITLE.search(body)
    title = " ".join(found[1].split())[:80] if found else ""
    words = len(base.HIDDEN.sub(" ", body).split())
    outcome = base.kind(status, action.action.value, str(response.url), body, title, words)
    row: Row = {
        "outcome": outcome,
        "status": status,
        "edge": edge(got, body) or "",
        "code": _cf_code(body) if status >= 400 else None,
        "bytes": len(raw),
        "title": title,
        "response": got,
        "landed": str(response.url),
    }
    return row, raw[:WHOLE].decode("utf-8", "ignore")


def links_of(page: str, url: str, rng: random.Random) -> List[str]:
    """Up to PAGES pages of the same site that a visitor could click through to."""
    here = url.rstrip("/")
    found = [
        link.url
        for link in safe_links(page, url)
        if link.url.startswith("http")
        and link.url.rstrip("/") != here
        and not FILE.search(urlsplit(link.url).path)
        and not ACCOUNT.search(link.url)
    ]
    plain = [link for link in found if not urlsplit(link).query]
    pool = plain if len(plain) >= PAGES else found
    return rng.sample(pool, min(PAGES, len(pool)))


class Record:
    """Two files of the same requests: one to publish, and one that also says when."""

    def __init__(self, route: str) -> None:
        PUBLIC.mkdir(parents=True, exist_ok=True)
        PRIVATE.mkdir(parents=True, exist_ok=True)
        taken = [int(p.stem.rsplit("-", 1)[1]) for p in PUBLIC.glob(f"{route}-*.jsonl")]
        self.name = f"{route}-{max(taken, default=0) + 1}"
        now = datetime.datetime.now()
        self.public = (PUBLIC / f"{self.name}.jsonl").open("x", encoding="utf-8", newline="\n")
        self.private = (PRIVATE / f"{self.name}-{now:%Y%m%d-%H%M%S}.jsonl").open(
            "x", encoding="utf-8", newline="\n"
        )
        self.started, self.count, self.lock = time.monotonic(), 0, threading.Lock()

    def add(self, row: Row) -> None:
        kept = ("site", "arm", "place", "page", "path", "outcome", "status", "edge", "code")
        with self.lock:
            self.count += 1
            head = {"n": self.count, "s": round(time.monotonic() - self.started, 1)}
            short = {k: row[k] for k in (*kept, "bytes", "error") if row.get(k) not in (None, "")}
            self.public.write(json.dumps({**head, **short}, separators=(",", ":")) + "\n")
            at = datetime.datetime.now().isoformat(timespec="milliseconds")
            self.private.write(json.dumps({**head, **row, "at": at}, separators=(",", ":")) + "\n")

    def close(self) -> None:
        self.public.close()
        self.private.close()


def fetch(
    arm: str, session: Any, trail: Trail, url: str, own: Headers, proxies: Any, wait: float
) -> Tuple[Row, str]:
    while True:
        try:
            sent = headers_of(arm, own, trail, url)
            response = session.get(
                url, headers=sent, timeout=wait, verify=False, proxies=proxies or {}
            )
            row, page = grade(response, url, sent["User-Agent"])
            trail.record(row["landed"])
            return row, page
        except Exception as exc:  # noqa: BLE001 - a probe records failures, never raises
            if names.online():
                return {"outcome": "silent", "error": type(exc).__name__}, ""
            time.sleep(5.0)


def site(index: int, url: str, own: Headers, record: Record, route: str, gate: Any) -> None:
    proxies, wait = (names.tor(index), 20.0) if route == "tor" else (None, base.TIMEOUT)
    rng = random.Random(f"{record.name}/{index}")
    order = rng.sample(ARMS, len(ARMS))
    sessions = {arm: opened(arm) for arm in ARMS}
    trails = {arm: Trail() for arm in ARMS}
    asked = 0

    def one(arm: str, page: int, target: str) -> Tuple[Row, str]:
        nonlocal asked
        if asked:
            time.sleep(PAUSE)
        asked += 1
        row, text = fetch(arm, sessions[arm], trails[arm], target, own, proxies, wait)
        path = urlsplit(target).path if page else ""
        record.add(
            {"site": url, "arm": arm, "place": order.index(arm), "page": page, **row}
            | ({"path": path} if path else {})
        )
        return row, text

    with gate:
        try:
            first = [one(arm, 0, url) for arm in order]
            if all(row["outcome"] == "silent" for row, _ in first):
                return
            source = next(((row, text) for row, text in first if row["outcome"] == "served"), None)
            further = links_of(source[1], source[0]["landed"], rng) if source else []
            for arm in order:
                for page, target in enumerate(further, 1):
                    one(arm, page, target)
        finally:
            for session in sessions.values():
                session.close()


def run(route: str) -> None:
    own = own_headers()
    check(own)
    if route == "tor":
        import pool

        blocked = pool.ready() if not pool.auth_required() else "the tor-pool wants a login"
        if blocked:
            sys.exit(blocked)
    record = Record(route)
    gates: Dict[str, Any] = collections.defaultdict(lambda: threading.Semaphore(names.PER_DOMAIN))
    with futures.ThreadPoolExecutor(WORKERS // 2 if route == "tor" else WORKERS) as workers:
        jobs = [
            workers.submit(site, i, url, own, record, route, gates[names.domain(url)])
            for i, url in enumerate(names.sites())
        ]
        for job in jobs:
            job.result()
    record.close()
    print(f"{record.name}: {record.count} answers in {time.monotonic() - record.started:.0f}s")


# ---- the report: no network ----

Site = Dict[str, Dict[int, Row]]


def load(path: pathlib.Path) -> Dict[str, Site]:
    """By site and client, the answer to each page. Page 0 is the first page."""
    out: Dict[str, Site] = collections.defaultdict(lambda: collections.defaultdict(dict))
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        # Anubis turns away a name on its list with "Access Denied" and status 200.
        if row["outcome"] == "served" and row.get("edge") == "Anubis":
            row["outcome"] = "refused"
        out[row["site"]][row["arm"]][row["page"]] = row
    return out


def ok(row: Optional[Row]) -> bool:
    return row is not None and row["outcome"] == "served"


def first(site: Site, arm: str) -> bool:
    return ok(site[arm].get(0))


def rest(site: Site, arm: str) -> bool:
    """Whether the client got every page after the first."""
    pages = [site[arm].get(page) for page in range(1, 1 + depth_of(site))]
    return bool(pages) and all(ok(row) for row in pages)


def depth_of(site: Site) -> int:
    return max((page for arm in ARMS for page in site[arm]), default=0)


def share(sites: Dict[str, Site], test: Callable[[Site], bool]) -> float:
    """The share of the operators whose sites pass *test*, in 100. Every operator counts once."""
    vote = names.weights(list(sites))
    total = sum(vote.values())
    return 100 * sum(vote[url] for url, site in sites.items() if test(site)) / total if total else 0


def split(sites: Dict[str, Site], a: Callable[[Site], bool], b: Callable[[Site], bool]) -> str:
    """Operators that pass only *a*, and only *b*: those with more sites one way than the other."""
    votes: Dict[str, int] = collections.Counter()
    for url, site in sites.items():
        votes[names.operator(url)] += int(a(site)) - int(b(site))
    won, lost = sum(v > 0 for v in votes.values()), sum(v < 0 for v in votes.values())
    return f"{won}:{lost}  p={names.chance(won, lost):.2f}"


def report() -> None:
    for path in sorted(PUBLIC.glob("*.jsonl")):
        every = load(path)
        whole = {
            url: site
            for url, site in every.items()
            if all(0 in site[arm] for arm in ARMS)
            and not any(site[arm][0]["outcome"] in ("silent", "error") for arm in ARMS)
        }
        deep = {
            url: site
            for url, site in whole.items()
            if depth_of(site) == PAGES
            and all(len(site[arm]) == PAGES + 1 for arm in ARMS)
            and not any(
                row["outcome"] in ("silent", "error") for arm in ARMS for row in site[arm].values()
            )
        }
        operators = len({names.operator(url) for url in whole})
        print(f"\n{path.stem}: {len(every)} sites asked, {len(whole)} answered the first page")
        print(f"  the first page, {operators} operators")
        for arm in ARMS:
            print(f"    {arm:8} served {share(whole, lambda s, a=arm: first(s, a)):5.1f}%")
        for a, b in (("bare", "firefox"), ("bare", "full"), ("firefox", "full")):
            only = split(whole, lambda s, a=a: first(s, a), lambda s, b=b: first(s, b))
            print(f"    only {a} : only {b}   {only}")
        print("    by the place of the client in the order, sites served")
        for place in range(len(ARMS)):
            cells = [
                site[arm][0]["outcome"] == "served"
                for site in whole.values()
                for arm in ARMS
                if site[arm][0].get("place", 0) == place
            ]
            print(f"      place {place + 1}: {sum(cells)} of {len(cells)}")

        operators = len({names.operator(url) for url in deep})
        print(f"  five further pages: {len(deep)} sites, {operators} operators")
        for arm in ARMS:
            inside = {url: site for url, site in deep.items() if first(site, arm)}
            kept = sum(rest(site, arm) for site in inside.values())
            pages = [site[arm][p] for site in inside.values() for p in range(1, PAGES + 1)]
            lost = collections.Counter(
                f"{row['outcome']} {row.get('status', '')}".strip() for row in pages if not ok(row)
            )
            print(
                f"    {arm:8} all six pages {share(deep, lambda s, a=arm: first(s, a) and rest(s, a)):5.1f}%"
                f" | let in at first {len(inside)} sites, kept all five {kept}"
                f" | pages served {sum(ok(r) for r in pages)} of {len(pages)}"
                f" | not served: {dict(lost.most_common(5))}"
            )
            print(
                f"    {arm:8} of the operators that let it in, kept all five"
                f" {share(inside, lambda s, a=arm: rest(s, a)):5.1f}%"
            )
        # A page that every client lost says something about the page, and one that a single
        # client lost says something about the client.
        shared: Dict[str, int] = collections.Counter()
        own: Dict[str, int] = collections.Counter()
        for url, site in deep.items():
            inside_here = [arm for arm in ARMS if first(site, arm)]
            for page in range(1, PAGES + 1):
                gone = {
                    arm: f"{site[arm][page]['outcome']} {site[arm][page].get('status', '')}".strip()
                    for arm in inside_here
                    if not ok(site[arm][page])
                }
                if not gone:
                    continue
                if len(gone) == len(inside_here) > 1 and len(set(gone.values())) == 1:
                    shared[next(iter(gone.values()))] += 1
                else:
                    lost_by = ", ".join(f"{arm} {answer}" for arm, answer in sorted(gone.items()))
                    own[f"{names.operator(url)}: {lost_by}, of {len(inside_here)} let in"] += 1
        print(
            f"    pages lost after the first: {sum(shared.values()) + sum(own.values())},"
            f" by every client let in and alike: {sum(shared.values())} {dict(shared)}"
        )
        for what, count in sorted(own.items()):
            print(f"      {count} x {what}")
        for a, b in (("bare", "firefox"), ("bare", "full"), ("firefox", "full")):
            only = split(
                deep,
                lambda s, a=a: first(s, a) and rest(s, a),
                lambda s, b=b: first(s, b) and rest(s, b),
            )
            print(f"    all six, only {a} : only {b}   {only}")
        print("    sites that let a client in and turned it away later, by the page it happened on")
        for arm in ARMS:
            when: Dict[int, List[str]] = collections.defaultdict(list)
            for url, site in deep.items():
                if first(site, arm) and not rest(site, arm):
                    page = next(p for p in range(1, PAGES + 1) if not ok(site[arm][p]))
                    when[page].append(f"{names.operator(url)} ({site[arm][page]['outcome']})")
            shown = {page: len(who) for page, who in sorted(when.items())}
            print(f"      {arm:8} {shown}")
        print("    served, by page, sites")
        for arm in ARMS:
            cells = [sum(ok(site[arm][p]) for site in deep.values()) for p in range(PAGES + 1)]
            print(f"      {arm:8} {cells}")
        stricter(every)


def stricter(every: Dict[str, Site]) -> None:
    """The same questions with nothing left out that could flatter a client.

    The first page is filtered as `name_control.usable` filters it, so that the shares can be
    put next to those of the main experiment. For the further pages every site with six rows
    for each client is kept, and a request that got no answer counts as a page lost.
    """
    usable = {
        url: site
        for url, site in every.items()
        if all(0 in site[arm] for arm in ARMS)
        and not any(site[arm][0]["outcome"] in ("silent", "limited", "error") for arm in ARMS)
        and any(site[arm][0]["outcome"] not in ("parked", "blank") for arm in ARMS)
    }
    operators = len({names.operator(url) for url in usable})
    print(f"  the first page, filtered as in the main experiment: {operators} operators")
    for arm in ARMS:
        print(f"    {arm:8} served {share(usable, lambda s, a=arm: first(s, a)):5.1f}%")
    for a, b in (("bare", "firefox"), ("bare", "full"), ("firefox", "full")):
        only = split(usable, lambda s, a=a: first(s, a), lambda s, b=b: first(s, b))
        print(f"    only {a} : only {b}   {only}")

    six = {
        url: site for url, site in every.items() if all(len(site[arm]) == PAGES + 1 for arm in ARMS)
    }

    def kept(site: Site, arm: str, dead: bool = False) -> bool:
        """With *dead*, a page that answered 404 does not count against the client."""
        pages = [site[arm][page] for page in range(1, PAGES + 1)]
        return all(ok(row) or (dead and row.get("status") == 404) for row in pages)

    print(f"  five further pages, an unanswered request counts as lost: {len(six)} sites")
    for arm in ARMS:
        inside = {url: site for url, site in six.items() if first(site, arm)}
        pages = [site[arm][p] for site in inside.values() for p in range(1, PAGES + 1)]
        print(
            f"    {arm:8} let in by {len({names.operator(url) for url in inside})} operators,"
            f" {len(inside)} sites, of which {sum(kept(s, arm) for s in inside.values())} kept"
            f" all five; of the operators {share(inside, lambda s, a=arm: kept(s, a)):5.1f}%,"
            f" not counting pages that were not found {share(inside, lambda s, a=arm: kept(s, a, True)):5.1f}%"
            f" | pages not served {sum(not ok(row) for row in pages)} of {len(pages)},"
            f" not found {sum(row.get('status') == 404 for row in pages)}"
        )
    for a, b in (("bare", "firefox"), ("bare", "full"), ("firefox", "full")):
        both = {url: site for url, site in six.items() if first(site, a) and first(site, b)}
        table = collections.Counter((kept(site, a), kept(site, b)) for site in both.values())
        only = split(both, lambda s, a=a: kept(s, a), lambda s, b=b: kept(s, b))
        print(
            f"    let in as {a} and as {b}: {len(both)} sites, both kept {table[True, True]},"
            f" both lost {table[False, False]}, only {a} kept {table[True, False]},"
            f" only {b} kept {table[False, True]} | operators {only}"
        )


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
