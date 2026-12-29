"""How much of a browser does a client have to claim to be?

`header_control.py` found that sites refuse the default name of `requests`, and that a
made-up name did better than all of a browser's headers sent without a browser's
connection. That was one name, once. This asks the same sites with more names, and again
in later rounds and from other addresses, to see which results come back every time.

Four steps from no disguise to a full one:

    honest       Python connection and headers, named `my-app/1.0`
    name         the same, with the browser's `User-Agent`
    headers      the same, with all of the browser's headers
    full         the browser's connection as well: the profile as it is normally used

Three that tell the connection from the name:

    python       Python connection and headers, named `python-requests`
    tls          the browser's connection under those headers
    tls-honest   the browser's connection, with the headers of `honest`

And names, all on the Python connection with Python's headers:

    curl go java node scrapy    what these tools call themselves
    bot                         `my-bot/1.0`
    contact                     `my-app/1.0` with a link, as Wikipedia and others ask for
    none                        no `User-Agent` at all
    bare                        `my-app/1.0` without the first-contact headers

`words` asks another question of the same sites: is it the exact name that is refused, or a
word in it? It sends sixteen names and nothing else changes. `Python-urllib` is one of them
for a reason of its own. Cloudflare's Browser Integrity Check refuses it with error 1010, so
it shows where that check is on. The three pages in SHARED are on hostnames where the check
cannot be turned off, which makes them the control. `control` sends them the clients above.

The requests to a site go out in a random order with a pause between them, and the order is
another one in each round. The sites are those of header_control.py that were live in
either of its runs, without the ones that limited or dropped requests in both.

    uv run --with brotli --with backports.zstd python livetest/name_control.py run LABEL [tor]
    uv run --with brotli --with backports.zstd python livetest/name_control.py words LABEL [tor]
    uv run --with brotli --with backports.zstd python livetest/name_control.py control
    uv run python livetest/name_control.py report      # no network
    uv run python livetest/name_control.py wire        # what each client sends, locally

`tor` goes out through the local tor-pool, with one session for every tenth site. Every
round is a file of its own in livetest/name_control/, called after its label, and those of
`words` start with that word.

own_site.py asks the same clients of a site whose settings are known.
"""

from __future__ import annotations

import collections
import concurrent.futures as futures
import itertools
import json
import math
import pathlib
import random
import socket
import sys
import threading
import time
from typing import Any, Dict, List, Tuple

import header_control as base
import requests
from curl_cffi import requests as curl
from urllib3.util import SKIP_HEADER

from scraper.diagnosis import _cf_code, diagnose, edge
from scraper.pacing import Trail

HERE = pathlib.Path(__file__).parent
ROUNDS = HERE / "name_control"
OWN = ROUNDS / "own-site.json"
CONTROL = ROUNDS / "control.json"
PAUSE = 1.5
WORKERS = 60
# Sites at once on one domain, which is mostly one operator.
PER_DOMAIN = 3
# Silent answers in a row, from the first on, after which a site is taken to be down.
GIVE_UP = 3
# Asked when a site is silent, to tell a site that is down from a connection that is.
BEACONS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))

NAMES: Dict[str, str] = {
    "curl": "curl/8.17.0",
    "go": "Go-http-client/1.1",
    "java": "Java-http-client/21.0.5",
    "node": "node",
    "scrapy": "Scrapy/2.13.4 (+https://scrapy.org)",
    "bot": "my-bot/1.0",
    "contact": "my-app/1.0 (+https://example.org/my-app)",
    "none": SKIP_HEADER,
    "bare": base.NAMED,
}
CORE = ("python", "tls", "honest", "tls-honest", "name", "headers", "full")
CLIENTS = CORE + tuple(NAMES)
# From the cheapest client to all of them. Each step keeps what the one before it opened.
STEPS: Dict[str, Tuple[str, ...]] = {
    "library's name": ("python",),
    "plus an own name": ("python", "honest"),
    "plus a full profile": ("python", "honest", "full"),
    "any of the clients": CLIENTS,
}

DEFAULT = str(requests.utils.default_user_agent())
WORDS: Dict[str, str] = {
    "exact": DEFAULT,
    "capitals": DEFAULT.title(),
    "no version": "python-requests",
    "inside": f"{base.NAMED} {DEFAULT}",
    "python word": "python-app/1.0",
    "curl word": "my-curl-app/1.0",
    "invented": base.NAMED,
    "invented 2": "qzx-tool/3.2",
    "urllib": "Python-urllib/3.14",
    "perl": "libwww-perl/6.81",
    "httpx": "python-httpx/0.28.1",
    "aiohttp": "Python/3.14 aiohttp/3.13.2",
    "axios": "axios/1.13.2",
    "okhttp": "okhttp/5.3.2",
    "wget": "Wget/1.25.0",
    "mozilla": "Mozilla/5.0",
}
SHARED = (
    "https://docs.cf-api-docs.workers.dev/api/",
    "https://localizermeerkat.pages.dev/",
    "https://workers.dev/",
)

# Domains of one operator, as far as a shared server, platform or sign shows it. A rule of a blog
# host would otherwise count once for every blog. The first line is WordPress.com, told by its
# addresses (192.0.78.0/24), and the second is Squarespace.
TOGETHER = (
    """wordpress.com home.blog crescentmoon.blog exiledrebelsscanlations.com
    justatranslatortranslations.com nyx-translation.com oppatranslations.com rpgnovels.com
    sleepytranslations.com tomotranslations.com""",
    "puretl.com fuyuneko.org",
    "batotwo.com battwo.com hto.to dto.to mto.to wto.to",
    "webnovel.com chereads.com",
    "fanfiction.net fictionpress.com",
    "69shuba.com 69shu.com 69shuba.cx",
    "ixdzs8.com ixdzs8.tw ixdzs.com aixdzs.com",
    "mangatoon.mobi noveltoon.mobi",
    "novel-gate.com novelgate.net",
    "labnovel.ru jaomix.ru",
    "funbook.su bookhamster.ru",
    "mangarosie.me wuxiapub.com",
    "syosetu.org",
)
OPERATOR = {name: group.split()[0] for group in TOGETHER for name in group.split()}

# Closed or parked since the list was made. They answer with a notice, which is no site's page.
GONE = ("yonglibrary.com", "novelonlinefree.com", "ebotnovel.com", "mangarosie.love")

OUTAGES: List[str] = []
Headers = Dict[str, List[Tuple[str, str]]]
Proxies = Any


def headers_of(client: str, own: Headers, nav: Dict[str, str]) -> Dict[str, str]:
    """What *client* sends, given the headers both libraries send of their own accord."""
    browser = client in ("headers", "full")
    out = base.merged(own["B" if browser else "P"], {} if client == "bare" else nav)
    if client in ("honest", "tls-honest"):
        out["User-Agent"] = base.NAMED
    elif client == "name":
        out["User-Agent"] = dict(own["B"])["User-Agent"]
    elif client in NAMES:
        out["User-Agent"] = NAMES[client]
    elif client in WORDS:
        out["User-Agent"] = WORDS[client]
    return out


def send(client: str, url: str, headers: Dict[str, str], proxies: Proxies, wait: float) -> Any:
    if client in ("tls", "tls-honest", "full"):
        with curl.Session(impersonate=base.PROFILE, default_headers=False) as session:
            return session.get(
                url, headers=headers, timeout=wait, verify=False, proxies=proxies or {}
            )
    with requests.Session() as session:
        session.headers.clear()
        session.trust_env = False
        return session.get(url, headers=headers, timeout=wait, verify=False, proxies=proxies)


def one(client: str, url: str, own: Headers, proxies: Proxies, wait: float) -> List[Any]:
    """Outcome, status, what answered, Cloudflare's error code and the size of the body."""
    try:
        sent = headers_of(client, own, Trail().headers(url))
        response = send(client, url, sent, proxies, wait)
        body = (response.content or b"")[: base.PEEK].decode("utf-8", "ignore")
        got = {str(k): str(v) for k, v in response.headers.items()}
        name = "" if client == "none" else sent["User-Agent"]
        status = response.status_code
        action = diagnose(
            status=status, headers=got, body=body, url=url, user_agent=name
        ).action.value
        found = base.TITLE.search(body)
        title = " ".join(found[1].split())[:80] if found else ""
        words = len(base.HIDDEN.sub(" ", body).split())
        outcome = base.kind(status, action, str(response.url), body, title, words)
        code = _cf_code(body) if status >= 400 else None
        return [outcome, status, edge(got, body) or "", code, len(response.content or b"")]
    except Exception as exc:  # noqa: BLE001 - a probe records failures, never raises
        return ["silent", None, "", None, type(exc).__name__]


def online() -> bool:
    for beacon in BEACONS:
        try:
            with socket.create_connection(beacon, timeout=4.0):
                return True
        except OSError:
            continue
    return False


def patient(client: str, url: str, own: Headers, proxies: Proxies, wait: float) -> List[Any]:
    """As `one`, and asked again when it was this machine that had no connection.

    An outage of two minutes in the middle of a round read as sixty sites that had gone
    silent, and the sites that happened to be asked then are no random sample.
    """
    while True:
        answer = one(client, url, own, proxies, wait)
        if answer[0] != "silent" or online():
            return answer
        OUTAGES.append(url)
        while not online():
            time.sleep(5.0)


def domain(url: str) -> str:
    return ".".join(url.split("/")[2].split(".")[-2:])


def operator(url: str) -> str:
    """Who runs the site: its domain without the ending, unless TOGETHER knows better."""
    labels = url.split("/")[2].split(".")
    name = ".".join(labels[-3:] if labels[-2] in ("com", "co") else labels[-2:])
    return OPERATOR.get(name, name.partition(".")[0])


def sites() -> List[str]:
    runs = [
        {r["url"]: r for r in json.loads(path.read_text(encoding="utf-8"))["rows"]}
        for path in (base.FIRST, base.OUT)
    ]
    idle, spoiled = ("silent", "parked", "blank"), ("limited", "error", "silent")

    def live(row: Dict[str, Any]) -> bool:
        return any(row[a]["kind"] not in idle for a in base.ARMS)

    def dropped(row: Dict[str, Any]) -> bool:
        return sum(row[a]["kind"] in spoiled for a in base.ARMS) >= 2

    return [
        url
        for url in runs[0]
        if any(live(run[url]) for run in runs)
        and not all(dropped(run[url]) for run in runs)
        and domain(url) not in GONE
    ]


def tor(index: int) -> Dict[str, str]:
    import pool

    from scraper.exits import with_credentials

    url = with_credentials(pool.SOCKS, f"livetest-names-{index % 10}", pool.OPEN_TOKEN)
    return {"http": url, "https": url}


def ask(
    index: int,
    url: str,
    own: Headers,
    label: str,
    through_tor: bool,
    gate: threading.Semaphore,
    clients: Tuple[str, ...],
) -> Dict[str, Any]:
    order = list(clients)
    random.Random(f"{label}/{index}").shuffle(order)
    proxies, wait = (tor(index), 20.0) if through_tor else (None, base.TIMEOUT)
    out: Dict[str, Any] = {"url": url, "order": order}
    with gate:
        for position, client in enumerate(order):
            if position >= GIVE_UP and all(out[c][0] == "silent" for c in order[:position]):
                out[client] = ["silent", None, "", None, "not asked"]
                continue
            if position:
                time.sleep(PAUSE)
            out[client] = patient(client, url, own, proxies, wait)
    return out


def check(own: Headers, clients: Tuple[str, ...] = CLIENTS) -> None:
    """Stop unless every client sends the name it should and can read a compressed page."""
    server, url = base.echo_server()
    for client in clients:
        sent = headers_of(client, own, {})
        for encoding in base.PACKED:
            base.Echo.seen.clear()
            if send(client, url + encoding, sent, None, 5.0).content != b"ok":
                sys.exit(f"{client} cannot decode {encoding}: see the packages named above")
            name = dict(base.Echo.seen[0]).get("User-Agent")
            if name != (None if client == "none" else sent["User-Agent"]):
                sys.exit(f"{client} went out as {name}")
    server.shutdown()


def write(path: pathlib.Path, data: Dict[str, Any]) -> None:
    """One site a line, so that a change to the file can be read."""
    rows = ",\n".join(json.dumps(row, separators=(",", ":")) for row in data.pop("rows"))
    head = json.dumps(data, indent=1)[:-2]
    path.parent.mkdir(exist_ok=True)
    path.write_text(f'{head},\n "rows": [\n{rows}\n]}}\n', encoding="utf-8", newline="\n")


def run(label: str, through_tor: bool, clients: Tuple[str, ...], urls: List[str]) -> None:
    own = base.default_headers()
    check(own, clients)
    if through_tor:
        import pool

        blocked = pool.ready() if not pool.auth_required() else "the tor-pool wants a login"
        if blocked:
            sys.exit(blocked)
    gates: Dict[str, threading.Semaphore] = collections.defaultdict(
        lambda: threading.Semaphore(PER_DOMAIN)
    )
    started = time.monotonic()
    with futures.ThreadPoolExecutor(WORKERS // 2 if through_tor else WORKERS) as workers:
        jobs = [
            workers.submit(ask, i, url, own, label, through_tor, gates[domain(url)], clients)
            for i, url in enumerate(urls)
        ]
        rows = [job.result() for job in jobs]
    route = "a Tor exit" if through_tor else "direct"
    write(ROUNDS / f"{label}.json", {"round": label, "route": route, "rows": rows})
    took = time.monotonic() - started
    print(f"{label}: {len(rows)} sites in {took:.0f}s, {len(OUTAGES)} asked again after an outage")


def load(words: bool = False) -> List[Dict[str, Any]]:
    paths = sorted(p for p in ROUNDS.glob("*.json") if p not in (OWN, CONTROL))
    rounds = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in paths
        if p.name.startswith("words-") == words
    ]
    for data in rounds:
        data["rows"] = [row for row in data["rows"] if domain(row["url"]) not in GONE]
        for cell in (row[client] for row in data["rows"] for client in row["order"]):
            # Anubis turns away a name on its list with "Access Denied" and status 200.
            if cell[0] == "served" and cell[2] == "Anubis":
                cell[0] = "refused"
    return rounds


def answering() -> List[str]:
    """The sites that served any client in any round so far: the rest say nothing about names."""
    rows = [row for data in load() for row in data["rows"]]
    served = {row["url"] for row in rows if any(row[c][0] == "served" for c in CLIENTS)}
    return [url for url in sites() if url in served]


def usable(row: Dict[str, Any], clients: Tuple[str, ...] = CLIENTS) -> bool:
    """Whether a site gave every client an answer that says something about the client."""
    if any(row[c][0] in ("silent", "limited", "error") for c in clients):
        return False
    return any(row[c][0] not in ("parked", "blank") for c in clients)


def kind_of(row: Dict[str, Any]) -> str:
    """Whether the site served every client, none of them, or some."""
    served = sum(row[c][0] == "served" for c in CLIENTS)
    return "closed" if not served else "open" if served == len(CLIENTS) else "selective"


def weights(urls: List[str]) -> Dict[str, float]:
    """One vote for an operator, shared by its sites."""
    sizes = collections.Counter(operator(url) for url in urls)
    return {url: 1 / sizes[operator(url)] for url in urls}


def split(rows: List[Dict[str, Any]], a: str, b: str) -> Tuple[int, int]:
    """Operators that served only *a*, and only *b*.

    An operator is on the side of *a* when more of its rows served *a* and not *b* than the
    other way round, over every site and round in *rows*. With as many each way it has no side.
    """
    votes: Dict[str, int] = collections.Counter()
    for row in rows:
        votes[operator(row["url"])] += (row[a][0] == "served") - (row[b][0] == "served")
    return sum(v > 0 for v in votes.values()), sum(v < 0 for v in votes.values())


def chance(a: int, b: int) -> float:
    """Two-sided exact sign test."""
    n = a + b
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(min(a, b) + 1)) / 2**n)


def opened(rows: List[Dict[str, Any]], clients: Tuple[str, ...]) -> float:
    """The share of operators that served at least one of *clients*, in 100."""
    vote = weights([r["url"] for r in rows])
    served = sum(vote[r["url"]] for r in rows if any(r[c][0] == "served" for c in clients))
    return 100 * served / sum(vote.values())


def report() -> None:
    """What the paper quotes. Every operator counts once, however many sites it has."""
    rounds = load()
    groups = [[r for r in x["rows"] if usable(r)] for x in rounds]
    print(f"{'':20}" + "".join(f"{x['round']:>12}" for x in rounds))
    print(f"{'sites':20}" + "".join(f"{len(g):12}" for g in groups))
    counts = [len({operator(r["url"]) for r in g}) for g in groups]
    print(f"{'operators':20}" + "".join(f"{count:12}" for count in counts))
    for kind in ("open", "selective", "closed"):
        cells = []
        for g in groups:
            vote = weights([r["url"] for r in g])
            cells.append(
                100 * sum(vote[r["url"]] for r in g if kind_of(r) == kind) / sum(vote.values())
            )
        print(f"{kind:20}" + "".join(f"{cell:11.0f}%" for cell in cells))
    print("\nshare served, of the selective sites")
    picky = [[r for r in g if kind_of(r) == "selective"] for g in groups]
    print(f"{'sites':20}" + "".join(f"{len(g):12}" for g in picky))
    for client in CLIENTS:
        cells = []
        for g in picky:
            vote = weights([r["url"] for r in g])
            served = sum(vote[r["url"]] for r in g if r[client][0] == "served")
            cells.append(100 * served / sum(vote.values()))
        print(f"{client:20}" + "".join(f"{cell:11.0f}%" for cell in cells))
    print("\nshare of all sites that each further step opens")
    for step, clients in STEPS.items():
        cells = [f"{opened(g, clients):11.0f}%" for g in groups]
        print(f"{step:20}" + "".join(cells))
    # The rounds ask the same operators, so they are no independent samples. `all` gives every
    # operator one vote over all of them, which is the comparison to test.
    print("\noperators that served only the first, and only the second; * where p < 0.05")
    print(f"{'':20}" + "".join(f"{x['round']:>12}" for x in rounds) + f"{'all':>12}")
    pairs = """tls:python honest:python honest:name honest:headers honest:full name:python full:python
        full:headers full:name name:headers tls-honest:honest contact:honest bot:honest bare:honest
        bare:full none:python""".split()
    for a, b in (pair.split(":") for pair in pairs):
        found = [split(g, a, b) for g in [*groups, list(itertools.chain(*groups))]]
        cells = [f"{x}:{y}{'*' if chance(x, y) < 0.05 else ' '}" for x, y in found]
        print(f"{a + ' / ' + b:20}" + "".join(f"{cell:>12}" for cell in cells))
    print("\nanswers that differ between two rounds, served or not, in 100")
    tables = [{r["url"]: r for r in g} for g in groups]
    for i, j in itertools.combinations(range(len(rounds)), 2):
        both = set(tables[i]) & set(tables[j])
        moved = sum(
            (tables[i][u][c][0] == "served") != (tables[j][u][c][0] == "served")
            for u in both
            for c in CLIENTS
        )
        names = f"{rounds[i]['round']} and {rounds[j]['round']}"
        print(f"{names:20}{100 * moved / (len(both) * len(CLIENTS)):12.1f}   {len(both)} sites")


def report_words() -> None:
    """Per name: the sites that served it, those that did among the picky ones, and code 1010.

    A site is picky when it served the invented name and not the default name of `requests`.
    """
    clients = tuple(WORDS)
    for data in load(words=True):
        rows = [r for r in data["rows"] if r["url"] not in SHARED and usable(r, clients)]
        shared = [r for r in data["rows"] if r["url"] in SHARED]
        picky = [r for r in rows if r["invented"][0] == "served" != r["exact"][0]]
        print(f"\n{data['round']} ({data['route']})")
        print(f"{'':12}{'served':>8}{'picky':>8}{'1010':>8}{'shared':>8}{'1010':>8}")
        print(f"{'sites':12}{len(rows):8}{len(picky):8}{'':8}{len(shared):8}")
        for client in clients:
            cells = [sum(r[client][0] == "served" for r in group) for group in (rows, picky)]
            cells.append(sum(r[client][3] == 1010 for r in rows))
            cells.append(sum(r[client][0] == "served" for r in shared))
            cells.append(sum(r[client][3] == 1010 for r in shared))
            print(f"{client:12}" + "".join(f"{cell:8}" for cell in cells))


def report_control() -> None:
    print("\nthe control: who is refused where Browser Integrity Check cannot be off")
    for row in json.loads(CONTROL.read_text(encoding="utf-8"))["rows"]:
        refused = {c: row[c][1:4] for c in CLIENTS if row[c][0] != "served"}
        print(f"  {row['url']:45} {refused or 'none of the 16 clients'}")


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["run"] and len(args) > 1:
        run(args[1], "tor" in args[2:], CLIENTS, sites())
    elif args[:1] == ["words"] and len(args) > 1:
        run(f"words-{args[1]}", "tor" in args[2:], tuple(WORDS), [*SHARED, *answering()])
    elif args == ["control"]:
        run(CONTROL.stem, False, CLIENTS, list(SHARED))
    elif args == ["report"]:
        report()
        report_words()
        report_control()
    elif args == ["wire"]:
        own = base.default_headers()
        nav = Trail().headers("https://example.org/")
        for client in CLIENTS:
            print(
                client,
                *(f"    {k}: {v}" for k, v in headers_of(client, own, nav).items()),
                sep="\n",
            )
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
