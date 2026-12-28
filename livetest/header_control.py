"""Is it the connection or the headers that a site refuses?

`probe.py` compares a plain `requests` client with an impersonating one. Those differ in
two things at once: how they connect, and what their headers say, because `requests`
announces itself as `python-requests` and a browser profile brings a browser's
`User-Agent`, client hints and `Accept` values. This separates the two. Every host gets
five requests, one for each arm:

    PP   Python connection (requests: OpenSSL, HTTP/1.1), Python headers
    PU   the same, with only the `User-Agent` changed to the browser's
    PB   Python connection, browser headers, exactly as the profile sends them
    BP   browser connection (curl_cffi), Python headers
    BB   browser connection, browser headers: the profile as it is normally used

The five go out in a random order with a pause between them, so that being refused once
cannot favour one arm. The first-contact headers of `probe.py` are on all of them. A host
counts as live when at least one arm got something other than silence, a parked domain or
an empty page, which is a rule that looks at all arms alike.

    uv run --with brotli --with zstandard python livetest/header_control.py [limit]
    uv run python livetest/header_control.py --report      # no network
    uv run python livetest/header_control.py --wire        # what each arm sends, locally

The two extra packages let `requests` decode what the browser's `Accept-Encoding` invites.
Writes livetest/header_control.json.
"""

from __future__ import annotations

import collections
import concurrent.futures as futures
import datetime
import http.server
import json
import math
import pathlib
import random
import re
import sys
import threading
import time
from typing import Any, Dict, List, Tuple

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parents[0] / "src"))

import curl_cffi  # noqa: E402
import requests  # noqa: E402
import urllib3  # noqa: E402
from curl_cffi import requests as curl  # noqa: E402

from scraper.diagnosis import diagnose, edge  # noqa: E402
from scraper.pacing import Trail  # noqa: E402

urllib3.disable_warnings()

OUT = HERE / "header_control.json"
PROFILE = "chrome"
TIMEOUT = 15.0
WORKERS = 60
PAUSE = 1.5
PEEK = 48 * 1024
SEED = 20261229
ARMS = ("PP", "PU", "PB", "BP", "BB")
PARKED = re.compile(
    r"[?&]ch=1&(?:amp;)?js=|parklogic|/lander\b|//ww\d+\.|domain registration has expired"
    r"|domain (?:name )?is for sale|buy this domain",
    re.I,
)
# Interstitials that answer 200 and are not Cloudflare's, by title.
INTERSTITIAL = re.compile(r"not a bot|checking your browser|just a moment", re.I)
HIDDEN = re.compile(r"<(script|style|noscript)\b.*?</\1\s*>|<[^>]+>", re.I | re.S)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


LOCKS: Dict[str, threading.Lock] = collections.defaultdict(threading.Lock)


class Echo(http.server.BaseHTTPRequestHandler):
    """Records the headers it is sent. Used to read a profile's headers off the wire."""

    seen: List[List[Tuple[str, str]]] = []

    def do_GET(self) -> None:
        Echo.seen.append(list(self.headers.items()))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: Any) -> None:
        pass


def echo_server() -> Tuple[http.server.ThreadingHTTPServer, str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/"


def default_headers() -> Dict[str, List[Tuple[str, str]]]:
    """The headers each client sends of its own accord, without the first-contact ones."""
    server, url = echo_server()
    Echo.seen.clear()
    requests.get(url, timeout=5)
    curl.get(url, impersonate=PROFILE, timeout=5)
    server.shutdown()
    # The echo server speaks plain HTTP, where curl offers h2c. No HTTPS request carries that.
    skip = {"host", "connection", "upgrade", "http2-settings"}
    plain, browser = ([(k, v) for k, v in h if k.lower() not in skip] for h in Echo.seen)
    return {"P": plain, "B": browser}


def merged(own: List[Tuple[str, str]], nav: Dict[str, str]) -> Dict[str, str]:
    """A client's own headers with the first-contact ones laid over them."""
    lowered = {k.lower(): v for k, v in nav.items()}
    out = {k: lowered.pop(k.lower(), v) for k, v in own}
    out.update({k: v for k, v in nav.items() if k.lower() in lowered})
    return out


def send(arm: str, url: str, own: Dict[str, List[Tuple[str, str]]], nav: Dict[str, str]) -> Any:
    if arm == "PU":
        agent = dict(own["B"])["User-Agent"]
        headers = {**merged(own["P"], nav), "User-Agent": agent}
    else:
        headers = merged(own[arm[1]], nav)
    if arm[0] == "P":
        with requests.Session() as session:
            session.headers.clear()
            return session.get(
                url, headers=headers, timeout=TIMEOUT, verify=False, allow_redirects=True
            )
    with curl.Session(impersonate=PROFILE, default_headers=False) as session:
        return session.get(url, headers=headers, timeout=TIMEOUT, verify=False)


def kind(status: int, action: str, url: str, body: str, title: str, words: int) -> str:
    """What came back, by the same rules whichever arm asked."""
    small = len(body) < 16384
    if status == 200 and ((small and PARKED.search(body)) or PARKED.search(url)):
        return "parked"
    if action == "solve" or (small and INTERSTITIAL.search(title)):
        return "challenge"
    if status == 200 and len(body) < 2048 and not title and not words:
        return "blank"
    if status == 200:
        return "served" if action == "accept" else "other"
    if status == 429:
        return "limited"
    return "error" if status >= 500 else "refused"


def one(arm: str, url: str, own: Dict[str, List[Tuple[str, str]]]) -> Dict[str, Any]:
    try:
        response = send(arm, url, own, Trail().headers(url))
        body = (response.content or b"")[:PEEK].decode("utf-8", "ignore")
        headers = {str(k): str(v) for k, v in response.headers.items()}
        verdict = diagnose(
            status=response.status_code,
            headers=headers,
            body=body,
            url=url,
            user_agent=dict(own["P" if arm in ("PP", "BP") else "B"])["User-Agent"],
        )
        found = TITLE.search(body)
        title = " ".join(found[1].split())[:80] if found else ""
        words = len(HIDDEN.sub(" ", body).split())
        action = verdict.action.value
        return {
            "kind": kind(response.status_code, action, str(response.url), body, title, words),
            "status": response.status_code,
            "edge": edge(headers, body) or "unknown",
            "action": action,
            "layer": int(verdict.layer) if verdict.layer else None,
            "bytes": len(response.content or b""),
            "words": words,
        }
    except Exception as exc:  # noqa: BLE001 - a probe records failures, never raises
        return {"kind": "silent", "status": None, "error": type(exc).__name__}


def host(entry: Tuple[int, str], own: Dict[str, List[Tuple[str, str]]]) -> Dict[str, Any]:
    index, url = entry
    # One host at a time per operator, as far as the name shows it.
    with LOCKS[".".join(url.split("/")[2].split(".")[-2:])]:
        return ask(index, url, own)


def ask(index: int, url: str, own: Dict[str, List[Tuple[str, str]]]) -> Dict[str, Any]:
    order = list(ARMS)
    random.Random(SEED + index).shuffle(order)
    out: Dict[str, Any] = {"url": url, "order": order}
    for position, arm in enumerate(order):
        if position:
            time.sleep(PAUSE)
        out[arm] = one(arm, url, own)
    return out


def served(cell: Dict[str, Any]) -> bool:
    return bool(cell["kind"] == "served")


def sign_test(a: int, b: int) -> float:
    n = a + b
    if not n:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(a, b) + 1)) / 2**n
    return min(1.0, 2 * tail)


def report(data: Dict[str, Any]) -> None:
    rows = data["rows"]
    silent = [r for r in rows if all(r[a]["kind"] == "silent" for a in ARMS)]
    live = [r for r in rows if any(r[a]["kind"] not in ("silent", "parked", "blank") for a in ARMS)]
    parked = len(rows) - len(silent) - len(live)
    print(f"{len(rows)} hosts: {len(silent)} silent, {parked} parked or blank, {len(live)} live")
    groups = {
        "live": live,
        "live, no silence, 429 or 5xx in any arm": [
            r for r in live if all(r[a]["kind"] not in ("silent", "limited", "error") for a in ARMS)
        ],
        "live, behind Cloudflare": [
            r for r in live if any(r[a].get("edge") == "Cloudflare" for a in ARMS)
        ],
    }
    for name, group in groups.items():
        print(f"\n{name}: {len(group)}")
        for arm in ARMS:
            kinds = collections.Counter(r[arm]["kind"] for r in group)
            print(f"  {arm}  {100 * kinds['served'] / max(1, len(group)):.0f}%  {dict(kinds)}")
        pairs = "BB-PP PB-PP BP-PP BB-PB BB-BP PU-PP PB-PU".split()
        for a, b in (pair.split("-") for pair in pairs):
            only_a = sum(served(r[a]) and not served(r[b]) for r in group)
            only_b = sum(served(r[b]) and not served(r[a]) for r in group)
            print(
                f"  {a} against {b}  {only_a:3d} : {only_b:<3d} p = {sign_test(only_a, only_b):.2g}"
            )


def main() -> None:
    args = sys.argv[1:]
    if "--report" in args:
        report(json.loads(OUT.read_text(encoding="utf-8")))
        return
    own = default_headers()
    if "--wire" in args:
        server, url = echo_server()
        for arm in ARMS:
            Echo.seen.clear()
            send(arm, url, own, Trail().headers("https://example.org/"))
            print(arm, *(f"    {k}: {v[:90]}" for k, v in Echo.seen[0]), sep="\n")
        server.shutdown()
        return
    # The hosts `probe.py` recorded, so that the two can be compared. The committed run used
    # the 315 that `probe.json` listed in August 2026, before the host list was rebuilt.
    urls = [r["url"] for r in json.loads((HERE / "probe.json").read_text(encoding="utf-8"))]
    urls = urls[: int(args[0])] if args else urls
    started = time.monotonic()
    with futures.ThreadPoolExecutor(WORKERS) as pool:
        rows = list(pool.map(lambda e: host(e, own), enumerate(urls)))
    data = {
        "what": "Connection and headers varied separately. The arms are described in the script.",
        "measured": datetime.date.today().isoformat(),
        "curl_cffi": curl_cffi.__version__,
        "seed": SEED,
        "headers": {k: dict(v) for k, v in own.items()},
        "rows": rows,
    }
    OUT.write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(f"{time.monotonic() - started:.0f}s")
    report(data)


if __name__ == "__main__":
    main()
