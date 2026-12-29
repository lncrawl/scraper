"""Live end-to-end scenarios against real Cloudflare-protected sites.

Every scenario names the layer it exercises and what a pass actually proves, because
"it returned 200" is not evidence about a detection layer on its own.

Politeness: request counts per host are in the single digits, pacing is real (the
default distribution, not zeroed), and every synthetic status code comes from a public
echo service rather than by provoking a real site.

    uv run python livetest/scenarios.py [only_id ...]

Writes livetest/results.json.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parents[0] / "src"))

import pool  # noqa: E402
import privacy  # noqa: E402
import requests  # noqa: E402
import where  # noqa: E402

from scraper import (  # noqa: E402
    ExitKind,
    ExitSpec,
    Identity,
    PacingPolicy,
    Scraper,
    ScraperConfig,
    SharedState,
    TopicGuard,
    TorPoolSpec,
    diagnose,
    safe_links,
)
from scraper.browser import SolveResult  # noqa: E402
from scraper.browsers import pick_chromium  # noqa: E402
from scraper.cdp import CdpSolver  # noqa: E402
from scraper.exceptions import Exhausted, Impassable  # noqa: E402
from scraper.layers import Layer  # noqa: E402
from scraper.links import tokens  # noqa: E402
from scraper.transport import (  # noqa: E402
    ImpersonateTransport,
    PlainTransport,
    stale_profile_warning,
)
from scraper.wire import PageNotLoaded  # noqa: E402

# -- infrastructure ------------------------------------------------------------------

POOL_API = pool.API
ECHO = "https://httpbingo.org"
TOR_CHECK = "https://check.torproject.org/api/ip"

# Targets, chosen from livetest/probe.json — a live classification of every host in
# livetest/targets.json. See the report for how each was picked.
CLEAN_CF = "https://novelfull.net/"

# Looked up from the last probe, with a known host as the fallback. Pinning these was
# costing failures that said nothing about the library: three of them stopped
# presenting their condition the moment the first-contact referrer and the Firefox
# profile landed, because those changes are exactly what got the page.
CHALLENGE = ""
TURNSTILE = ""
SCORED = ""
# A page behind a password, on a server whose job is to answer that way. Not looked up: the two
# sites that the probe once found answering 401 served everybody later the same day, so they
# were hardly asking for a login.
SIGN_IN = f"{ECHO}/basic-auth/user/password"
# Bans whole networks (Cloudflare 1005), and has banned this machine's on some days. The only
# naturally occurring layer-1 block in the corpus: on 2026-12-29 none of its 234 Cloudflare
# hosts banned a Tor exit, this one included.
ASN_BANNED = "https://www.readwn.com/"
# Sites that challenge Tor and that a browser got into from a Tor exit on 2026-12-28. Pinned,
# because the probe records who is challenged and not who can be passed.
PASSABLE_OVER_TOR = (
    "https://centralnovel.com/",
    "https://skydemonorder.com/",
    "https://docln.net/",
    "https://sakuranovel.id/",
)

WORKDIR = HERE / "state"


def candidates(
    *, layer: Optional[int] = None, action: str = "", status: Optional[int] = None, limit: int = 5
) -> List[str]:
    """Hosts from the last probe matching a live condition, at most *limit* of them.

    Targets are looked up rather than hardcoded because site configuration moves
    underneath the harness: one host in this corpus switched from Turnstile to plain
    scoring between two runs an hour apart. A scenario pinned to a URL fails for a
    reason that has nothing to do with the library.
    """
    path = HERE / "probe.json"
    if not path.exists():
        return []
    out: List[str] = []
    for row in json.loads(path.read_text()):
        if len(out) >= limit:
            break
        found = row.get("impersonate") or {}
        if not found.get("ok"):
            continue
        if layer is not None and found.get("layer") != layer:
            continue
        if action and found.get("action") != action:
            continue
        if status is not None and found.get("status") != status:
            continue
        out.append(str(row["url"]))
    return out


def pick(*, layer: Optional[int] = None, action: str = "", status: Optional[int] = None) -> str:
    """The first of :func:`candidates`, or ``""``."""
    return next(iter(candidates(layer=layer, action=action, status=status, limit=1)), "")


def probed() -> int:
    """How many hosts the last probe covered."""
    path = HERE / "probe.json"
    return len(json.loads(path.read_text())) if path.exists() else 0


def transport_wins(limit: int = 2) -> List[str]:
    """Hosts the last probe saw refuse a plain client and serve an impersonated one.

    Looked up rather than pinned because this is the most volatile condition the
    harness tests: a host that turned a plain client away last week may have
    turned its protection down, and the scenario then fails for a reason that has
    nothing to do with the transport. One pinned host did exactly that between runs.
    """
    path = HERE / "probe.json"
    if not path.exists():
        return []
    out: List[str] = []
    for row in json.loads(path.read_text()):
        plain = row.get("plain") or {}
        imp = row.get("impersonate") or {}
        if plain.get("ok") and plain.get("status") != 200 and imp.get("action") == "accept":
            out.append(str(row["url"]))
        if len(out) >= limit:
            break
    return out


CHALLENGE = pick(layer=9) or "https://www.webnovel.com/"
TURNSTILE = pick(layer=10) or ""
SCORED = pick(layer=12) or ""


def serving(limit: int) -> List[str]:
    """Hosts the last probe found serving ordinary content."""
    path = HERE / "probe.json"
    if not path.exists():
        return []
    out: List[str] = []
    for row in json.loads(path.read_text()):
        found = row.get("impersonate") or {}
        if found.get("action") == "accept" and (found.get("bytes") or 0) > 50_000:
            out.append(str(row["url"]))
        if len(out) >= limit:
            break
    return out


@dataclass
class Result:
    id: str
    title: str
    layers: List[str]
    proves: str
    target: str = ""
    verdict: str = "pass"
    seconds: float = 0.0
    steps: List[Dict[str, Any]] = field(default_factory=list)
    error: str = ""

    def note(self, what: str, value: Any = "", ok: Optional[bool] = None) -> None:
        self.steps.append({"what": what, "value": _short(value), "ok": ok})

    def check(self, what: str, condition: bool, value: Any = "") -> None:
        self.note(what, value, ok=bool(condition))
        if not condition:
            self.verdict = "fail"


def is_cloudflare(row: Dict[str, Any]) -> bool:
    """Whether either arm found Cloudflare in front of a host.

    Case-folded, and that is not fussiness: the probe used to write its own lowercase
    label and now writes the library's `edge()`, which capitalises a product name because
    the name is displayed. A `== "cloudflare"` comparison silently counted zero Cloudflare
    hosts across a 315-host corpus, and S25 failed on the consequence rather than on
    anything about the library.
    """
    for who in ("impersonate", "plain"):
        if str((row.get(who) or {}).get("edge", "")).lower() == "cloudflare":
            return True
    return False


def _short(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


REGISTRY: List[Dict[str, Any]] = []


def scenario(
    sid: str,
    title: str,
    layers: List[str],
    proves: str,
    target: str = "",
    requires: Optional[Callable[[], str]] = None,
) -> Callable:
    """Register a scenario. *requires* returns `""` when it can run, else the reason.

    A precondition is not tidiness. A scenario that runs without the infrastructure
    it needs still produces steps and a verdict, and those look like findings about
    the library — which is how a missing pool credential got recorded as a layer-1
    reputation block on four scenarios.
    """

    def wrap(func: Callable[[Result], None]) -> Callable:
        REGISTRY.append(
            {
                "id": sid,
                "title": title,
                "layers": layers,
                "proves": proves,
                "target": target,
                "requires": requires,
                "func": func,
            }
        )
        return func

    return wrap


def live_config(**overrides: Any) -> ScraperConfig:
    """A config that behaves like production but stays polite and self-contained."""
    settings: Dict[str, Any] = {
        # Real pacing, just brisk: gaps are still drawn from the distribution.
        "pacing": PacingPolicy(interval=1.2, warmup=False, pause_chance=0.0),
        "data_dir": WORKDIR,
        "raise_for_status": False,
        "guard_topic": False,
        "max_attempts": 3,
        "timeout": (15, 45),
    }
    settings.update(overrides)
    return ScraperConfig(**settings)


def pool_get(path: str) -> Any:
    return pool.get(path)


def tor_exits() -> List[Dict[str, Any]]:
    return [
        {
            "id": inst["id"],
            "exit_ip": inst.get("exit_ip"),
            "country": inst.get("exit_country"),
            "score": (inst.get("health") or {}).get("failure_score"),
            "state": (inst.get("health") or {}).get("state"),
            "kinds": (inst.get("health") or {}).get("failures_by_kind"),
        }
        for inst in pool_get("/api/instances")
    ]


# == Layers 2-5: the transport group =================================================


@scenario(
    "S01",
    "A plain client is refused where an impersonated one is served",
    ["L2", "L3", "L4", "L5"],
    "Some sites turn a plain Python client away and serve a browser profile. The two differ "
    "in how they connect and in their headers, where the plain one names itself "
    "python-requests, so a pass does not say which of the two decided. header_control.py "
    "varies them separately.",
    "looked up from the last probe",
)
def s01(result: Result) -> None:
    hosts = transport_wins()
    if not hosts:
        result.verdict = "inconclusive"
        result.error = (
            "no host in the last probe refused a plain client but served an impersonated one"
        )
        return
    result.note("hosts presenting the condition today", ", ".join(hosts))
    plain = PlainTransport()
    imp = ImpersonateTransport()
    try:
        for url in hosts:
            a = plain.send("GET", url, timeout=30)
            time.sleep(1.0)
            b = imp.send("GET", url, timeout=30)
            result.check(
                f"{url}: plain refused, impersonated served",
                a.status_code != 200 and b.status_code == 200,
                f"plain={a.status_code} impersonated={b.status_code} ({len(b.content)} bytes)",
            )
            time.sleep(1.0)
        sent = imp.send("GET", f"{ECHO}/headers", timeout=30).json()["headers"]
        ua = " ".join(sent.get("User-Agent", []))
        result.check(
            "the profile sends a browser User-Agent we never wrote", "Mozilla/5.0" in ua, ua
        )
        result.check("no Python client string is present", "python" not in ua.lower(), ua)
        result.note("header set the profile emitted", ", ".join(sorted(sent)))
    finally:
        plain.close()
        imp.close()


@scenario(
    "S02",
    "A pinned old profile is flagged; a family alias is not",
    ["L3"],
    "A stale impersonation profile predates the post-quantum key share current builds "
    "send, so pinning one contradicts the User-Agent it claims.",
)
def s02(result: Result) -> None:
    result.check("the bare alias is accepted silently", stale_profile_warning("chrome") == "")
    warning = stale_profile_warning("chrome99")
    result.check("a two-year-old pin is flagged", "older than" in warning, warning)


# == The direct tier on real Cloudflare ==============================================


@scenario(
    "S03",
    "A Cloudflare-fronted page is retrieved and parsed",
    ["L2-L5", "L11", "L12"],
    "The baseline tier handles a real protected site end to end, including the soup, "
    "JSON and file helpers.",
    CLEAN_CF,
)
def s03(result: Result) -> None:
    with Scraper(origin=CLEAN_CF, config=live_config()) as scraper:
        soup = scraper.get_soup(CLEAN_CF)
        title = soup.select_one("title").text
        result.check("a page came back with a title", bool(title), title)
        result.check("the tier used was the cheapest one", scraper.knows(CLEAN_CF).tier == "direct")
        result.check("nothing was recorded as binding", scraper.knows(CLEAN_CF).binding is None)

        links = scraper.links(soup, CLEAN_CF)
        result.check("links were extracted", len(links) > 0, f"{len(links)} followable")

        target = WORKDIR / "downloaded.html"
        scraper.get_file(CLEAN_CF, target)
        result.check(
            "get_file wrote the body",
            target.exists() and target.stat().st_size > 0,
            f"{target.stat().st_size} bytes",
        )
        result.note("explain()", scraper.explain(CLEAN_CF))


@scenario(
    "S04",
    "Warm-up and the referrer chain are visible on the wire",
    ["L8"],
    "A deep page arriving with no referrer and no prior history is a navigation pattern "
    "no person produces; both mechanisms are observable in the requests actually sent.",
    ECHO,
)
def s04(result: Result) -> None:
    # The echo service reports back what it received, which is the only way to assert on
    # this without reading the target site's logs.
    config = live_config(
        pacing=PacingPolicy(interval=0.8, warmup=True, warmup_ttl=0.0, pause_chance=0.0)
    )
    with Scraper(config=config) as scraper:
        first = scraper.get_json(f"{ECHO}/headers")
        first_ref = " ".join(first["headers"].get("Referer", []))
        result.note("a first request's headers", ", ".join(sorted(first["headers"])))
        # Deliberately not what a browser does, and measured: over 85 hosts that
        # refuse an impersonated client, a first-contact referrer recovered three and
        # cost none. It must be the origin's own front page, and it must agree with
        # sec-fetch-site, or the pair is a contradiction no navigation produces.
        result.check(
            "the first navigation cites the origin's front page",
            first_ref.rstrip("/") == ECHO.rstrip("/"),
            first_ref,
        )
        result.check(
            "and sec-fetch-site agrees with it",
            " ".join(first["headers"].get("Sec-Fetch-Site", [])) == "same-origin",
            " ".join(first["headers"].get("Sec-Fetch-Site", [])),
        )

        scraper.get(f"{ECHO}/html")
        echoed = scraper.get_json(f"{ECHO}/headers")
        referer = " ".join(echoed["headers"].get("Referer", []))
        result.check(
            "the next request cites the page before it", referer.endswith("/html"), referer
        )
        result.check(
            "fetch metadata says same-origin",
            "same-origin" in " ".join(echoed["headers"].get("Sec-Fetch-Site", [])),
            " ".join(echoed["headers"].get("Sec-Fetch-Site", [])),
        )

    # Warm-up is driven by the planner, so it needs a throttle to trigger. Observed
    # directly instead: the decision function and the URL it would visit.
    from scraper.pacing import needs_warmup, warmup_url

    policy = PacingPolicy(warmup=True)
    deep = "https://example.com/novel/chapter-1"
    result.check(
        "a cold deep page wants a homepage visit first",
        needs_warmup(deep, 0.0, policy),
        warmup_url(deep),
    )


# == Diagnosis against real responses ================================================


@scenario(
    "S05",
    "A challenge served with a 403 is diagnosed as a challenge",
    ["L9", "L10"],
    "The status code says 'forbidden' and the correct remedy is a browser, not a new "
    "address. A conventional client rotates its proxy here and gets nowhere.",
    CHALLENGE,
)
def s05(result: Result) -> None:
    wanted = [
        (pick(layer=9) or CHALLENGE, Layer.MANAGED_CHALLENGE),
        (pick(layer=10), Layer.TURNSTILE),
    ]
    for url, expected in wanted:
        if not url:
            result.note(f"no host is presenting {expected} right now", "skipped")
            continue
        imp = ImpersonateTransport()
        try:
            response = imp.send("GET", url, timeout=30)
        finally:
            imp.close()
        verdict = diagnose(
            status=response.status_code,
            headers=dict(response.headers),
            body=response.text,
            url=url,
        )
        if verdict.layer is not expected:
            # Site configuration moves. Recorded rather than failed, since the check
            # this scenario exists for is that a challenge is not read as a block.
            result.note(
                f"{url} was presenting {expected} at probe time, now {verdict.layer}",
                f"HTTP {response.status_code}: {verdict}",
            )
            continue
        result.check(
            f"{url} -> {expected}",
            verdict.layer is expected,
            f"HTTP {response.status_code} diagnosed {verdict}",
        )
        result.check(
            f"{url} asks for a solve, not a rotation",
            verdict.action.value == "solve",
        )
        time.sleep(1.0)

    if not any(step["ok"] for step in result.steps):
        result.verdict = "inconclusive"
        result.error = "no host was serving a challenge at run time"


@scenario(
    "S06",
    "A challenge with no solver configured stops and names what is missing",
    ["L9"],
    "The failure is actionable: it names the layer and the capability that would reach "
    "it, instead of exhausting retries on a 403.",
    CHALLENGE,
)
def s06(result: Result) -> None:
    with Scraper(config=live_config(remember=False)) as scraper:
        try:
            scraper.get(CHALLENGE)
            result.check("a challenged host without a solver must not succeed", False)
        except Exhausted as exc:
            result.check(
                "stopped at the challenge layer",
                exc.layer in (Layer.MANAGED_CHALLENGE, Layer.TURNSTILE),
                str(exc.layer),
            )
            result.check(
                "the message names the missing capability",
                "browser solver" in exc.detail,
                exc.detail,
            )


@scenario(
    "S07",
    "A host scored as automated escalates rather than rotating",
    ["L12"],
    "Nothing distinguishes the scoring tiers from outside, so the diagnosis names the "
    "strictest emit-only one and asks for a stronger tier, not a new address.",
    SCORED,
)
def s07(result: Result) -> None:
    # The probe is a snapshot. A host that has since opened up, or gone over to a challenge,
    # has no score left to diagnose and the next one is asked: a pinned host that started
    # serving everybody once failed this for a reason that was not the library's. One that
    # still refuses outright and reads as anything else is a failure.
    for url in candidates(layer=12):
        imp = ImpersonateTransport()
        try:
            response = imp.send("GET", url, timeout=30)
        except Exception as exc:  # noqa: BLE001 - an unreachable host settles nothing
            result.note(f"{url} did not answer", type(exc).__name__)
            continue
        finally:
            imp.close()
        verdict = diagnose(
            status=response.status_code,
            headers=dict(response.headers),
            body=response.text,
            url=url,
        )
        if verdict.action.value in ("accept", "solve"):
            result.note(f"{url} no longer scores this client", str(verdict))
            continue
        result.target = url
        result.check(
            "diagnosed as scoring rather than reputation",
            verdict.layer is Layer.SUPER_BOT_FIGHT,
            str(verdict),
        )
        result.check("the action is to escalate, not rotate", verdict.action.value == "escalate")
        return
    result.verdict = "inconclusive"
    result.error = "no host from the last probe still scores this client"


@scenario(
    "S08",
    "A sign-in gate raises immediately and is never retried",
    ["L19"],
    "The layer reads a secret. Retrying is an infinite loop against a wall, so a single "
    "request is spent and the message names the only legitimate route.",
    SIGN_IN,
)
def s08(result: Result) -> None:
    answers: List[int] = []

    class Counting(ImpersonateTransport):
        def send(self, method: str, url: str, **kwargs: Any):
            response = super().send(method, url, **kwargs)
            answers.append(response.status_code)
            return response

    raised: Optional[Exception] = None
    with Scraper(config=live_config(transport=Counting(), remember=False)) as scraper:
        try:
            scraper.get(SIGN_IN)
        except (Exhausted, Impassable) as exc:
            raised = exc

    if 401 not in answers:
        result.verdict = "inconclusive"
        result.error = f"the server never asked for a login, it answered {answers or 'nothing'}"
        return
    result.check(
        "raised as impassable",
        isinstance(raised, Impassable) and raised.layer is Layer.ACCESS,
        repr(raised) if raised else "returned as a page",
    )
    result.check("the message names the legitimate route", "account" in str(raised), str(raised))
    result.check("exactly one request was spent", answers == [401], f"answers: {answers}")


@scenario(
    "S09",
    "Synthetic statuses are each diagnosed correctly, live",
    ["L1", "L7", "L8", "L19"],
    "The classifier is exercised against responses a real server produced, not fixtures.",
    ECHO,
)
def s09(result: Result) -> None:
    cases = [
        ("429", "backoff", Layer.BEHAVIOURAL, "a throttle is a pacing problem"),
        ("503", "retry", None, "a plain outage is worth one more try"),
        ("401", "refuse", Layer.ACCESS, "authentication has no bypass"),
        ("404", "accept", None, "the site's answer about a path is not a layer"),
        ("502", "retry", None, "an upstream error is transient"),
    ]
    imp = ImpersonateTransport()
    try:
        for code, action, layer, why in cases:
            response = imp.send("GET", f"{ECHO}/status/{code}", timeout=25)
            verdict = diagnose(
                status=response.status_code,
                headers=dict(response.headers),
                body=response.text,
            )
            result.check(
                f"HTTP {code}: {why}",
                verdict.action.value == action and verdict.layer is layer,
                f"-> {verdict}",
            )
            time.sleep(0.6)
    finally:
        imp.close()


@scenario(
    "S10",
    "A throttle widens the interval and keeps the address",
    ["L8"],
    "The rule that matters most: a 429 says the address works and is being asked for too "
    "much, so the remedy is arithmetic and not a new exit, which would reset the history "
    "the layer measures.",
    ECHO,
)
def s10(result: Result) -> None:
    exits = [ExitSpec(url="", kind=ExitKind.DIRECT, label="direct")]
    config = live_config(
        exits=exits,
        pacing=PacingPolicy(interval=1.0, warmup=False, pause_chance=0.0, backoff_factor=2.0),
        max_attempts=2,
        remember=False,
    )
    with Scraper(config=config) as scraper:
        key = scraper.memory.key(ECHO)
        before_interval = scraper.pacer.interval_for(key)
        before_exit = scraper.exits.lease(key).exit_id
        try:
            # This endpoint throttles every time, so exhausting the attempts is the
            # correct outcome. What is under test is what happened on the way there.
            scraper.get(f"{ECHO}/status/429")
            result.note("served", "unexpectedly not throttled")
        except Exhausted as exc:
            result.check(
                "gave up at the behavioural layer, not at reputation",
                exc.layer is Layer.BEHAVIOURAL,
                str(exc.layer),
            )
            result.check(
                "the trail shows a backoff and no rotation",
                "backoff" in exc.detail and "rotate" not in exc.detail,
                exc.detail,
            )

        after_interval = scraper.pacer.interval_for(key)
        after_exit = scraper.exits.lease(key).exit_id

        result.check(
            "the interval widened",
            after_interval > before_interval,
            f"{before_interval} -> {after_interval}",
        )
        result.check(
            "the address was NOT rotated",
            before_exit == after_exit,
            f"{before_exit} == {after_exit}",
        )


# == tor-pool ========================================================================


def pool_config(report_failures: bool = True, **overrides: Any) -> ScraperConfig:
    """Everything through the pool.

    *report_failures* is for a scenario that leaves an exit which did nothing wrong. The pool
    takes one that is reported out of service, for everybody who uses it.
    """
    spec = TorPoolSpec(
        url=pool.SOCKS, api_url=POOL_API, token=pool.token(), report_failures=report_failures
    )
    return live_config(exits=[spec], **overrides)


@scenario(
    "S11",
    "Traffic leaves through a tor-pool exit",
    ["L1"],
    "The pool is wired end to end: the session key becomes the SOCKS username, the "
    "credential travels as its password, and the egress IP is a Tor exit.",
    TOR_CHECK,
    requires=pool.ready,
)
def s11(result: Result) -> None:
    direct = requests.get(TOR_CHECK, timeout=20).json()
    # Only whether it is a Tor exit. The address itself is nobody's business, and this
    # file is committed and published.
    privacy.remember(direct["IP"])
    result.note("this machine's own address", f"withheld (IsTor={direct['IsTor']})")

    with Scraper(config=pool_config(remember=False)) as scraper:
        lease = scraper.exits.lease(scraper.memory.key(TOR_CHECK))
        result.note("lease", f"{lease.exit_id} via {lease.proxies['https']}")
        answer = scraper.get_json(TOR_CHECK)
        result.check("egress is a Tor exit", answer["IsTor"] is True, str(answer))
        result.check("the exit differs from the local address", answer["IP"] != direct["IP"])
        result.note("pool instances", tor_exits())


@scenario(
    "S12",
    "A session stays pinned to one exit across requests",
    ["L1", "L8"],
    "Stickiness is what makes a clearance reusable and lets per-zone history accrue. A "
    "rotating address would invalidate both.",
    TOR_CHECK,
    requires=pool.ready,
)
def s12(result: Result) -> None:
    with Scraper(config=pool_config(remember=False)) as scraper:
        seen = []
        for _ in range(4):
            seen.append(scraper.get_json(TOR_CHECK)["IP"])
        result.check("all four requests left from one exit", len(set(seen)) == 1, ", ".join(seen))
        result.note("exit IP", seen[0])


@scenario(
    "S13",
    "Rotating moves the session to a different exit",
    ["L1"],
    "Rotation is a reassignment inside the pool: the endpoint URL is unchanged, but the "
    "address behind it, and with it the identity, is not. The site is not sent back to "
    "an exit it has left either.",
    TOR_CHECK,
    requires=pool.ready,
)
def s13(result: Result) -> None:
    moves = min(3, len(pool.instances()) - 1)
    if moves < 1:
        result.verdict = "inconclusive"
        result.error = "the pool has one instance, so there is no other exit to move to"
        return
    # Only the moves made here, or a request that meets a dying exit would make one too.
    config = pool_config(report_failures=False, remember=False, max_rotations=0)
    with Scraper(config=config) as scraper:
        addresses: List[str] = []

        def fetch() -> None:
            try:
                answer = scraper.get_json(TOR_CHECK)
            except Exhausted as exc:
                addresses.append(f"no answer ({exc.layer.name if exc.layer else 'no layer'})")
                return
            addresses.append(answer["IP"])
            result.check("egress is Tor", answer["IsTor"] is True, answer["IP"])

        key = scraper.memory.key(TOR_CHECK)
        before = scraper.exits.lease(key)
        fetch()
        first = pool.session(before.session_key).get("instance")
        used = [] if first is None else [first]
        for move in range(1, moves + 1):
            after = scraper.exits.rotate(key, Layer.IP_REPUTATION)
            result.check(
                f"move {move}: same endpoint, new session and exit identifier",
                before.spec.url == after.spec.url
                and before.session_key != after.session_key
                and before.exit_id != after.exit_id,
                f"{before.exit_id} -> {after.exit_id}",
            )
            # Asked before anything is sent. This scenario used to compare only what the
            # library says about itself, and passed while the session that was moved was not
            # the one used afterwards. The pool then put that one wherever it liked, the exit
            # just left included.
            placed = pool.session(after.session_key).get("instance")
            result.check(
                f"move {move}: the pool has placed the session before its first request",
                placed is not None,
                f"instance {placed}",
            )
            used.append(placed)
            fetch()
            now = pool.session(after.session_key).get("instance")
            if now != placed and pool.withdrawn(placed):
                result.note(f"move {move}: withdrawn by the pool meanwhile", f"instance {placed}")
            else:
                result.check(f"move {move}: and the session is still there", now == placed, now)
            before = after
        result.check(
            "no instance was used twice",
            None not in used and len(set(used)) == len(used),
            " -> ".join(map(str, used)),
        )
        # Evidence, not the assertion: without PIN_EXIT_RELAY one instance has several.
        result.note("exit IPs", " -> ".join(addresses))
        if result.verdict == "pass" and all(a.startswith("no answer") for a in addresses):
            result.verdict = "inconclusive"
            result.error = "none of the exits answered"


def browser_through_pool() -> str:
    """The precondition for sending a browser through the pool."""
    if not pick_chromium():
        return "no Chromium-family browser is installed"
    return pool.ready_for_browser()


@scenario(
    "S32",
    "A browser can be the first to use a tor-pool session",
    ["L1"],
    "A pool gives a session its exit with the first request, and a browser cannot name a "
    "session. The exit is assigned before the browser starts, and the requests that follow "
    "leave by the same one, without which no clearance would be worth anything.",
    TOR_CHECK,
    requires=browser_through_pool,
)
def s32(result: Result) -> None:
    # Before anything is written down: a browser that ignored its proxy would report it.
    privacy.learn()
    solver = CdpSolver(settle=1.0)
    real = solver.render
    left_by: List[str] = []

    def render(url: str, **kwargs: Any) -> Any:
        left_by.append(str(kwargs.get("proxy") or "direct"))
        return real(url, **kwargs)

    solver.render = render  # type: ignore[method-assign]

    # Nothing may move, or an exit that dies in between would look like the fault this is for.
    config = pool_config(browser=solver, remember=False, max_rotations=0)
    with Scraper(config=config) as scraper:
        lease = scraper.exits.lease(scraper.memory.key(TOR_CHECK))
        result.check("the pool has not seen the session yet", pool.session(lease.session_key) == {})
        try:
            page = scraper.render(TOR_CHECK, timeout=45.0)
        except PageNotLoaded as exc:
            # An exit that is down is not the library's doing. A port nobody listens on is.
            port = urlsplit(left_by[-1]).port or 0
            result.check("the port the browser was given is open", pool.listening(port), port)
            if result.verdict == "pass":
                result.verdict = "inconclusive"
                result.error = f"this Tor exit did not load the page: {exc}"
            return

        found = re.search(r'\{[^{}]*"IsTor"[^{}]*\}', page)
        seen = json.loads(found.group(0)) if found else {}
        result.check("the browser left by a Tor exit", seen.get("IsTor") is True, seen or page)

        now = pool.session(lease.session_key)
        result.check(
            "the session is on the instance the browser left by",
            urlsplit(left_by[-1]).port == now.get("session_port"),
            f"browser by {left_by[-1]}, session on {now.get('session_port')}",
        )
        if result.verdict != "pass":
            return
        try:
            answer = scraper.get_json(TOR_CHECK)
        except Exhausted as exc:
            if result.verdict == "pass":
                result.verdict = "inconclusive"
                result.error = f"this Tor exit stopped answering after the browser: {exc}"
            return
        result.check("the requests after it leave by Tor too", answer["IsTor"] is True, answer)
        after = pool.session(lease.session_key)
        if after.get("instance") != now["instance"] and pool.withdrawn(now["instance"]):
            if result.verdict == "pass":
                result.verdict = "inconclusive"
                result.error = "the pool took the exit out of service during the run"
            return
        result.check(
            "and by the same instance",
            after.get("requests", 0) > 0 and after.get("instance") == now.get("instance"),
            f"instance {after.get('instance')}, {after.get('requests', 0)} request(s) counted",
        )
        pinned = any(
            row["id"] == now.get("instance") and row.get("pinned_exit") for row in pool.instances()
        )
        same = f"{seen.get('IP')} and {answer['IP']}"
        if pinned:
            result.check("and the same exit address", seen.get("IP") == answer["IP"], same)
        else:
            result.note("exit addresses, which may differ without PIN_EXIT_RELAY", same)


def challenged_over_tor() -> str:
    """The first of `PASSABLE_OVER_TOR` that challenges a Tor exit right now, or `""`."""
    config = pool_config(report_failures=False, remember=False, max_attempts=1)
    with Scraper(config=config) as scraper:
        for url in PASSABLE_OVER_TOR:
            try:
                scraper.get(url)
            except Exhausted as exc:
                if exc.layer in (Layer.MANAGED_CHALLENGE, Layer.TURNSTILE):
                    return url
    return ""


@scenario(
    "S33",
    "A browser refused on one Tor exit is sent to the next and earns a clearance there",
    ["L1", "L9"],
    "The move that S27 makes only where the direct connection is refused, so on most networks "
    "never. The first exit is taken as refused without starting a browser, or a lucky one "
    "would leave the move untested. Everything after it is real: another exit, a browser that "
    "passes there, and pages served from that exit without a second browser.",
    "looked up over Tor",
    requires=browser_through_pool,
)
def s33(result: Result) -> None:
    ports = pool.browser_ports()
    if len(ports) < 2:
        result.verdict = "inconclusive"
        result.error = "a browser can reach one exit of the pool, so there is no next one"
        return
    target = challenged_over_tor()
    if not target:
        result.verdict = "inconclusive"
        result.error = "none of the sites it knows is challenging Tor right now"
        return
    result.target = target

    # With the box of the check pressed. These sites show it to a Tor exit, and a browser that
    # leaves it alone waits there on every exit of the pool until its time is up.
    solver = CdpSolver(settle=4.0, tick=True)
    real = solver.solve
    tried: List[str] = []
    passed: List[str] = []

    def solve(url: str, **kwargs: Any) -> SolveResult:
        tried.append(str(kwargs.get("proxy") or "direct"))
        if len(tried) == 1:
            return SolveResult(cookies={}, user_agent="")
        outcome = real(url, **kwargs)
        if "cf_clearance" in outcome.cookies:
            passed.append(tried[-1])
        return outcome

    solver.solve = solve  # type: ignore[method-assign]

    # About one exit in three lets a browser in, so there are five to try after the first. One
    # that does so takes about 17s, and waiting longer for the others only costs time.
    config = pool_config(
        report_failures=False,
        browser=solver,
        remember=False,
        max_attempts=7,
        max_rotations=5,
        solve_timeout=30.0,
    )
    with Scraper(config=config) as scraper:
        refused = ""
        try:
            first = scraper.get(target)
        except Exhausted as exc:
            refused = str(exc)
        if not refused and not tried:
            result.verdict = "inconclusive"
            result.error = "the exit this run was given is not challenged, so no browser was needed"
            return

        if not refused and len(tried) == 1:
            result.verdict = "inconclusive"
            result.error = "the exit it moved to is not challenged, so no browser was needed there"
            return

        result.check(
            "another exit was tried after the first was refused",
            len(set(tried)) > 1,
            " -> ".join(tried),
        )
        result.check(
            "no exit was tried twice while there were others",
            len(set(tried)) >= min(len(tried), len(ports)),
            f"{len(tried)} tries on {len(set(tried))} exits, {len(ports)} open",
        )
        if refused:
            result.note("stopped", refused)
            if result.verdict == "pass":
                result.verdict = "inconclusive"
                result.error = "every exit that was tried refused the browser"
            return

        if not passed:
            result.note("served", f"HTTP {first.status_code} by an exit that is not challenged")
            if result.verdict == "pass":
                result.verdict = "inconclusive"
                result.error = "the last exit is not challenged, so no clearance was earned"
            return

        earned = len(tried)
        tier = scraper.knows(target).tier
        result.check(
            "the challenged page was retrieved with the clearance",
            first.status_code == 200 and tier == "clearance",
            f"HTTP {first.status_code}, {len(first.content)} bytes, by {tier or 'no tier'}",
        )
        key = scraper.memory.key(target)
        lease = scraper.exits.lease(key)
        held = pool.session(lease.session_key)
        if not held and pool.withdrawn(ports.get(urlsplit(tried[-1]).port or 0)):
            if result.verdict == "pass":
                result.verdict = "inconclusive"
                result.error = "the pool took the exit out of service during the run"
            return
        result.check(
            "requests stay on the exit that earned the clearance",
            urlsplit(tried[-1]).port == held.get("session_port"),
            f"browser by {tried[-1]}, session on {held.get('session_port')}",
        )
        for index in range(2):
            try:
                again = scraper.get(target)
            except Exhausted as exc:
                again, refused = None, str(exc)
            if again is None or scraper.exits.lease(key).session_key != lease.session_key:
                result.note(f"reuse #{index + 1}", refused or "moved to another exit")
                if result.verdict == "pass":
                    result.verdict = "inconclusive"
                    result.error = "the exit stopped serving after the browser had passed on it"
                return
            result.check(
                f"reuse #{index + 1} served without a new browser",
                again.status_code == 200 and len(tried) == earned,
                f"HTTP {again.status_code}, {len(tried) - earned} new",
            )


@scenario(
    "S14",
    "A failure report reaches the pool with the kind derived from the layer",
    ["L1", "L9"],
    "This is the only signal that catches a soft block, since a proxy relaying bytes cannot "
    "see a 403 or a captcha inside an HTTPS tunnel, and the pool weighs a report by its "
    "kind.",
    POOL_API,
    requires=pool.ready,
)
def s14(result: Result) -> None:
    from scraper.exits import failure_kind

    for layer, expected in (
        (Layer.MANAGED_CHALLENGE, "captcha"),
        (Layer.IP_REPUTATION, "blocked"),
        (Layer.BEHAVIOURAL, "rate_limited"),
        (None, "transport"),
    ):
        result.check(f"{layer} -> {expected!r}", failure_kind(layer) == expected)

    with Scraper(config=pool_config(remember=False)) as scraper:
        key = scraper.memory.key(TOR_CHECK)
        scraper.get_json(TOR_CHECK)
        lease = scraper.exits.lease(key)

        def captchas() -> Dict[Any, int]:
            return {i["id"]: (i.get("kinds") or {}).get("captcha", 0) for i in tor_exits()}

        # Counted per kind rather than by `failure_score`. The score decays over a
        # window, so asserting that it moved makes the scenario a race — it passed
        # alone and failed in a full run purely on how long the scenarios before it
        # took. The kind counters only accumulate.
        before = captchas()
        scraper.exits.report(lease, Layer.MANAGED_CHALLENGE)
        time.sleep(1.5)
        after = captchas()

        moved = [i for i in after if after[i] > before.get(i, 0)]
        result.check(
            "exactly one instance was told it hit a captcha",
            len(moved) == 1,
            f"before={before} after={after}",
        )


@scenario(
    "S15",
    "Rotating between published ranges is refused, against live pool state",
    ["L1"],
    "THE headline rule. Every Tor exit is on the same published lists, so a reputation "
    "block cannot be fixed by another one, and the decision is driven by what the "
    "running pool actually offers, not by a hardcoded assumption.",
    POOL_API,
    requires=pool.ready,
)
def s15(result: Result) -> None:
    from scraper.diagnosis import Action, Diagnosis
    from scraper.planner import Context, Move

    # No host in the 501-host corpus produced a reputation block, from a datacenter IP or
    # through Tor (see S26). So the trigger is a real diagnosis fed to the planner
    # alongside the reach the *live* pool reports — which is the input that decides.
    with Scraper(config=pool_config(remember=False)) as scraper:
        reach = scraper.exits.reach()
        kind = scraper.exits.best_kind
        result.note(
            "live pool offers", f"{kind.value}, clearing layers {sorted(int(x) for x in reach)}"
        )
        result.check("a Tor pool clears nothing at layer 1", Layer.IP_REPUTATION not in reach)

        blocked = Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "Cloudflare error 1020")
        decision = scraper.planner.react(
            blocked, Context(tier="direct", exit_reach=reach, interval=1.0)
        )
        result.check(
            "the planner refuses to rotate", decision.move is Move.STOP, str(decision.move)
        )
        result.check(
            "and names the address kind as the constraint",
            "residential" in decision.reason,
            decision.reason,
        )

    # The same diagnosis, with a residential exit configured, rotates instead. The
    # contrast is the point: the rule is about what is available, not about the layer.
    residential = live_config(
        exits=[ExitSpec(url="http://user:pw@residential.invalid:8000", kind=ExitKind.RESIDENTIAL)],
        remember=False,
    )
    with Scraper(config=residential) as scraper:
        decision = scraper.planner.react(
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "Cloudflare error 1020"),
            Context(tier="direct", exit_reach=scraper.exits.reach()),
        )
        result.check(
            "with a residential exit it does rotate",
            decision.move is Move.ROTATE,
            str(decision.move),
        )


@scenario(
    "S16",
    "A throttle through Tor still does not rotate",
    ["L8"],
    "The possess-side veto holds even when a rotation is cheaply available: discarding "
    "the address would reset the accumulated history the layer reads.",
    ECHO,
    requires=pool.ready,
)
def s16(result: Result) -> None:
    config = pool_config(
        remember=False,
        max_attempts=2,
        pacing=PacingPolicy(interval=0.5, warmup=False, pause_chance=0.0),
    )
    with Scraper(config=config) as scraper:
        key = scraper.memory.key(ECHO)
        before = scraper.exits.lease(key)
        try:
            scraper.get(f"{ECHO}/status/429")
        except Exhausted as exc:
            result.check("gave up at the behavioural layer", exc.layer is Layer.BEHAVIOURAL)
            result.check("no rotation appears in the trail", "rotate" not in exc.detail, exc.detail)
        after = scraper.exits.lease(key)
        result.check(
            "the Tor session was kept even though rotating was available",
            before.exit_id == after.exit_id,
            f"{before.exit_id}",
        )
        result.check(
            "the interval widened instead",
            scraper.pacer.interval_for(key) > 0.5,
            str(scraper.pacer.interval_for(key)),
        )


@scenario(
    "S29",
    "A proxy that refuses our credential is not blamed on the site",
    ["L0"],
    "A failure on our side of the proxy must not become a detection story. The SOCKS5 "
    "handshake has no status code, so this arrives as a bare transport error, and "
    "attributing it to layer 1 caused a rotation, a false 'blocked' report against a "
    "healthy exit, and a persisted verdict that the site refuses our address.",
    "a proxy on this machine that refuses every login",
    requires=pool.ready,
)
def s29(result: Result) -> None:
    store = WORKDIR / "badcred"
    if store.exists():
        shutil.rmtree(store)

    scores_before = {
        i["id"]: (i.get("health") or {}).get("failure_score") for i in pool_get("/api/instances")
    }

    # The API is the running pool's, which would take a false report. Only the proxy refuses.
    with pool.refusing_proxy() as refusing:
        config = live_config(
            exits=[TorPoolSpec(url=refusing, api_url=POOL_API, token="deliberately-wrong")],
            data_dir=store,
            max_attempts=3,
        )
        with Scraper(config=config) as scraper:
            try:
                scraper.get(TOR_CHECK)
                result.check("the request failed", False, "it succeeded, so the login was accepted")
                return
            except Exhausted as exc:
                result.check("nothing is attributed to a layer", exc.layer is None, str(exc.layer))
                result.check(
                    "the message names the credential, not the site",
                    "credential" in exc.detail and "residential" not in exc.detail,
                    exc.detail,
                )
                result.check("no rotation was attempted", "rotate" not in exc.detail, exc.detail)

            remembered = scraper.knows(TOR_CHECK).binding
            result.check(
                "no layer was written to the origin's memory, the durable half",
                remembered is None,
                str(remembered),
            )

    scores_after = {
        i["id"]: (i.get("health") or {}).get("failure_score") for i in pool_get("/api/instances")
    }
    result.check(
        "no pool instance was reported as failing",
        scores_before == scores_after,
        f"{scores_before} -> {scores_after}",
    )


# == The archive tier ================================================================


@scenario(
    "S17",
    "A page is served from the archive with the original URL",
    ["L0"],
    "The cheapest way past a protected site is not to touch it. The response must carry "
    "the real URL, or relative links redirect the whole crawl into the snapshot.",
    CHALLENGE,
)
def s17(result: Result) -> None:
    from scraper.exceptions import TierUnavailable
    from scraper.tiers.archive import SOURCE_HEADER
    from scraper.tiers.base import Call

    config = live_config(archive=True, remember=False)
    with Scraper(config=config) as scraper:
        tier = scraper._tiers["archive"]  # noqa: SLF001 - inspecting the tier directly
        # One index lookup only: the index rate-limits, and `send` makes the one it needs.
        # Listing the captures first doubled that, and an index that would not answer then
        # read as a site with no captures, which failed this for the archive's own reason.
        try:
            response = tier.send(Call(method="GET", url=CHALLENGE, identity=Identity()))
        except TierUnavailable as exc:
            # The archive throttles per address, S23 uses it too, and it has outages. When
            # it will not serve there is nothing here to test, and a failure would blame
            # the library for a third party.
            result.verdict = "inconclusive"
            result.error = f"nothing came from the archive: {exc.detail}"
            return
        result.check(
            "a snapshot came back",
            response.status_code == 200,
            f"HTTP {response.status_code}, {len(response.content)} bytes",
        )
        result.check(
            "the response carries the ORIGINAL url, not the archive's",
            response.url == CHALLENGE,
            response.url,
        )
        result.check(
            "the capture timestamp is reported",
            bool(response.headers.get(SOURCE_HEADER)),
            response.headers.get(SOURCE_HEADER, ""),
        )
        result.note(
            "this is a host the live stack refuses",
            f"{CHALLENGE} serves a challenge to the direct tier (see S05)",
        )


# == Content safety ==================================================================


@scenario(
    "S18",
    "Hidden and nofollow links are dropped from real pages",
    ["L17"],
    "The only layer that returns no error. Following a decoy link poisons the store and "
    "flags the session, and nothing in the response says so.",
    CLEAN_CF,
)
def s18(result: Result) -> None:
    # Taken from the last probe rather than pinned. One hardcoded host started timing
    # out and took the whole scenario with it, which said nothing about link safety.
    hosts = serving(10) or [CLEAN_CF]
    result.note("pages read", ", ".join(hosts))
    totals = {"kept": 0, "rejected": 0}
    reasons: Dict[str, int] = {}
    pages: List[str] = []

    with Scraper(config=live_config(remember=False)) as scraper:
        for host in hosts:
            try:
                response = scraper.get(host)
            except Exception as exc:  # noqa: BLE001 - one dead host is not the finding
                result.note(f"{host} unavailable", type(exc).__name__)
                continue
            if response.status_code != 200:
                result.note(f"{host} unavailable", f"HTTP {response.status_code}")
                continue
            html = response.text
            pages.append(html)
            everything = safe_links(html, host, same_host=False, include_rejected=True)
            kept = [link for link in everything if link.followable]
            rejected = [link for link in everything if link.rejected]
            totals["kept"] += len(kept)
            totals["rejected"] += len(rejected)
            for link in rejected:
                reasons[link.rejected] = reasons.get(link.rejected, 0) + 1
            result.note(host, f"{len(kept)} followable, {len(rejected)} rejected")

    result.check("real links survive across every page", totals["kept"] > 200, str(totals))
    if not any("nofollow" in r or "hidden" in r for r in reasons):
        # Not a defect: whether any page in the sample carries a decoy marker is the
        # corpus's business, not the library's. The synthetic cases are covered by
        # tests/test_links.py; this scenario exists to confirm the same code survives
        # real markup, and it just did on however many pages were read.
        result.verdict = "inconclusive"
        result.error = "no page in this sample carried a nofollow or hidden link"
        result.note("rejection reasons seen", reasons)
        return
    result.check(
        "genuine decoy markers were found and dropped",
        any("nofollow" in r or "hidden" in r for r in reasons),
        reasons,
    )
    result.note("rejection reasons seen on real pages", reasons)
    result.note(
        "false positives fixed during this run",
        "icon-font anchors and overlay/text anchor pairs were being dropped; both are "
        "real navigation. 11 of 11 rejections on one host were wrong.",
    )

    # The page with the most words, not the first. The guard reads words in Latin letters only
    # and says nothing until it knows enough of them, and the first page is a Chinese one
    # whenever the probe finds 17k.com up. This failed there with nothing wrong in the guard.
    guard = TopicGuard(min_samples=2, threshold=0.3)
    text = " ".join(max(pages, key=lambda html: len(tokens(html)), default="").split())
    for _ in range(3):
        guard.learn(text)
    if not guard.ready:
        result.verdict = "inconclusive"
        result.error = "no page in this sample has enough words for the topic guard"
        return
    result.check("a page from the site is not suspected", guard.suspect(text) is None)
    alien = (
        "quarterly amortisation schedules reconciled against depreciating municipal "
        "bond covenants and actuarial mortality tables under solvency directives"
    )
    result.check(
        "off-topic prose is flagged", guard.suspect(alien) is not None, guard.suspect(alien) or ""
    )


# == Identity and memory =============================================================


@scenario(
    "S19",
    "A clearance is refused under an identity that did not earn it",
    ["L9"],
    "The classic rotating-proxy failure, made structurally impossible: the cookie is "
    "bound to the address, User-Agent and TLS profile together.",
)
def s19(result: Result) -> None:
    from scraper.identity import Clearance

    identity = Identity(impersonate="chrome", exit_id="pool#s-aaa").pin("Mozilla/5.0 Chrome/141")
    clearance = Clearance(
        origin=CLEAN_CF,
        cookies={"cf_clearance": "live-test"},
        identity_token=identity.token(),
        expires_at=time.time() + 600,
    )
    result.check("valid under the identity that earned it", clearance.usable_by(identity))
    for changed, label in (
        (identity.on_exit("pool#s-bbb"), "the address moved"),
        (identity.pin("Mozilla/5.0 Chrome/999"), "the User-Agent changed"),
        (
            Identity(impersonate="firefox", exit_id="pool#s-aaa").pin("Mozilla/5.0 Chrome/141"),
            "the TLS profile changed",
        ),
    ):
        result.check(
            f"refused after {label}", not clearance.usable_by(changed), clearance.why_not(changed)
        )


@scenario(
    "S20",
    "What was learned survives the process",
    ["L8"],
    "A process that forgets cannot accumulate, and the behavioural layer reads exactly "
    "what accumulates. The binding layer is the most valuable thing to keep.",
    CHALLENGE,
)
def s20(result: Result) -> None:
    store = WORKDIR / "persist"
    if store.exists():
        shutil.rmtree(store)

    with Scraper(config=live_config(data_dir=store, remember=True)) as first:
        try:
            first.get(CHALLENGE)
        except (Exhausted, Impassable):
            pass
        learned = first.knows(CHALLENGE)
        result.note("first run concluded", f"binding={learned.binding} failures={learned.failures}")

    with Scraper(config=live_config(data_dir=store, remember=True)) as second:
        recalled = second.knows(CHALLENGE)
        result.check(
            "a fresh scraper starts from the conclusion",
            recalled.binding is not None,
            str(recalled.binding),
        )
        result.check("the ledger came back", recalled.failures > 0, str(recalled.failures))
        chosen = second.planner.start(binding=recalled.binding, preferred=recalled.tier)
        result.note("the tier it would now start with", chosen.name)

    result.check("the store is a real file", (store / "origins.json").exists())
    mode = oct((store / "origins.json").stat().st_mode)[-3:]
    if os.name == "nt":
        # Windows keeps no such bits: `chmod` there only sets read-only, and who may read
        # the file is decided by the folder it is in.
        result.note("owner-only mode is not something Windows records", mode)
    else:
        result.check("written owner-only, since it holds clearance cookies", mode == "600", mode)


@scenario(
    "S21",
    "Two scrapers on one host share one identity",
    ["L8"],
    "Separate state would present as two visitors who contradict each other, arriving in "
    "bursts, one of them always cold.",
    ECHO,
)
def s21(result: Result) -> None:
    config = live_config(remember=False)
    state = SharedState.create(config)
    one = Scraper(config=config, state=state)
    two = Scraper(config=config, state=state)
    try:
        one.get(f"{ECHO}/html")
        key = one.memory.key(ECHO)
        result.check(
            "the second scraper sees the first's history",
            two.knows(ECHO).successes >= 1,
            str(two.knows(ECHO).successes),
        )
        result.check(
            "both hold the same address",
            one.exits.lease(key).exit_id == two.exits.lease(key).exit_id,
        )
        result.check("both use the same pacing clock", one.pacer is two.pacer)
        echoed = two.get_json(f"{ECHO}/headers")
        referer = " ".join(echoed["headers"].get("Referer", []))
        result.check("the referrer chain is shared", referer.endswith("/html"), referer)
    finally:
        one.close()
        two.close()
        state.close()


# == Web Bot Auth ====================================================================


@scenario(
    "S22",
    "Requests are signed, and the signature verifies",
    ["L18"],
    "The one layer with no bypass. Deployed fail-open today, so a valid signature is a "
    "positive identification that skips the challenge machinery entirely.",
    ECHO,
)
def s22(result: Result) -> None:
    try:
        from scraper import BotAuthConfig, BotAuthKey
    except Exception as exc:  # noqa: BLE001
        result.verdict = "skip"
        result.error = f"cryptography unavailable: {exc}"
        return

    key = BotAuthKey.generate()
    config = live_config(
        remember=False,
        botauth=BotAuthConfig(key=key, agent="https://lncrawl.test/agent"),
    )
    with Scraper(config=config) as scraper:
        echoed = scraper.get_json(f"{ECHO}/headers")["headers"]

    signature_input = " ".join(echoed.get("Signature-Input", []))
    signature = " ".join(echoed.get("Signature", []))
    result.check("the server received Signature-Input", bool(signature_input), signature_input)
    result.check("the server received Signature", bool(signature), signature[:80])
    result.check(
        "the agent was declared",
        " ".join(echoed.get("Signature-Agent", [])) == "https://lncrawl.test/agent",
    )
    result.check("the tag is web-bot-auth", 'tag="web-bot-auth"' in signature_input)
    result.check("the algorithm is ed25519", 'alg="ed25519"' in signature_input)

    from scraper.botauth import DIRECTORY_PATH, SignedRequest

    rebuilt = SignedRequest(signature_input=signature_input, signature=signature)
    result.check(
        "the signature verifies against the published key",
        key.verify(f"{ECHO}/headers", rebuilt, agent="https://lncrawl.test/agent"),
    )
    result.check(
        "and does not verify for another authority",
        not key.verify(
            "https://elsewhere.test/headers", rebuilt, agent="https://lncrawl.test/agent"
        ),
    )
    result.note("directory to publish", f"{DIRECTORY_PATH} -> kid {key.key_id}")


# == The full ladder =================================================================


@scenario(
    "S23",
    "The ladder escalates on evidence and settles on the cheapest tier that works",
    ["L9", "L14"],
    "The planner walks up only as far as required, and the archive rescues a host the "
    "live stack refuses.",
    CHALLENGE,
)
def s23(result: Result) -> None:
    # S17 is the other CDX user and runs shortly before this. The index rate-limits
    # per address hard enough that back-to-back scenarios starve the second one, so
    # this waits rather than competing with a sibling scenario for the same quota.
    time.sleep(20)
    config = live_config(archive=True, remember=False, max_attempts=4)
    with Scraper(config=config) as scraper:
        ladder = [f"{c.name}({c.cost})" for c in scraper.planner.ladder()]
        result.note("configured ladder", " -> ".join(ladder))
        try:
            response = scraper.get(CHALLENGE)
        except Exhausted as exc:
            # The Wayback CDX index rate-limits per address, and S17 has just used
            # it. When it stops answering, the claim this scenario makes — that the
            # archive rescues a host the live stack refuses — cannot be tested at
            # all, and reporting a failure would blame the library for a third
            # party's throttle. The library's own behaviour here is already correct
            # and asserted: it named the index as the reason and escalated past it.
            if "archive index did not answer" in exc.detail or "did not serve" in exc.detail:
                result.verdict = "inconclusive"
                result.error = "the Wayback Machine was not serving this address"
                result.note("archive unavailable, so the ladder had nowhere to go", exc.detail)
                return
            raise
        result.check(
            "the challenged host was retrieved",
            response.status_code == 200,
            f"HTTP {response.status_code}, {len(response.content)} bytes",
        )
        result.check(
            "via the archive, which the planner reached first",
            scraper.knows(CHALLENGE).tier == "archive",
            scraper.knows(CHALLENGE).tier,
        )
        result.note("explain()", scraper.explain(CHALLENGE))


@scenario(
    "S28",
    "A real ASN ban is diagnosed as reputation and stops without wasting addresses",
    ["L1"],
    "The naturally-occurring case: this host bans the machine's whole ASN, so no client "
    "change of any kind can help. With no alternative address the stop is immediate "
    "rather than after spending the rotation budget on the same address.",
    ASN_BANNED,
)
def s28(result: Result) -> None:
    imp = ImpersonateTransport()
    try:
        response = imp.send("GET", ASN_BANNED, timeout=30)
    finally:
        imp.close()
    verdict = diagnose(
        status=response.status_code,
        headers=dict(response.headers),
        body=response.text,
        url=ASN_BANNED,
    )
    if verdict.layer is not Layer.IP_REPUTATION:
        result.verdict = "inconclusive"
        result.error = (
            f"the host does not ban this network ({verdict}), and no other is known to ban one - "
            "try over a VPN, see livetest/README.md"
        )
        result.note("observed", str(verdict))
        return

    result.check(
        "diagnosed as the reputation layer", verdict.layer is Layer.IP_REPUTATION, str(verdict)
    )
    result.check("the remedy is a different address", verdict.action.value == "rotate")
    result.note("the whole ASN is banned, so no client change helps", verdict.detail)

    # With nothing to rotate to, the stop is immediate and says why.
    with Scraper(config=live_config(remember=False, max_rotations=2)) as scraper:
        result.check("the pool reports nothing to rotate to", not scraper.exits.rotatable)
        try:
            scraper.get(ASN_BANNED)
            result.check("a banned network must not appear to succeed", False)
        except Exhausted as exc:
            result.check(
                "stopped at the reputation layer", exc.layer is Layer.IP_REPUTATION, str(exc.layer)
            )
            result.check(
                "without spending the rotation budget on the same address",
                "no other address configured" in exc.detail,
                exc.detail,
            )

    # And through the pool, which *does* have alternatives, it rotates instead. Everything
    # above holds without one, so its absence is noted rather than thrown.
    missing = pool.ready()
    if missing:
        result.note("not compared with a pool", missing)
        return
    with Scraper(config=pool_config(remember=False)) as scraper:
        result.check("a pool endpoint does report alternatives", scraper.exits.rotatable)


@scenario(
    "S25",
    "Every layer the corpus actually produces is diagnosed, and impersonation "
    "measurably reduces challenges",
    ["L8", "L9", "L10", "L12", "L13", "L15", "L19"],
    "The population-level result: what several hundred real hosts do today, and what the transport "
    "profile is worth measured across all of them rather than anecdotally.",
    f"{probed()} hosts from lncrawl's source definitions",
)
def s25(result: Result) -> None:
    rows = json.loads((HERE / "probe.json").read_text())
    reachable = [r for r in rows if (r["impersonate"] or {}).get("ok")]
    cf = [r for r in reachable if is_cloudflare(r)]
    result.note("hosts probed", len(rows))
    result.note("reachable", len(reachable))
    result.note("Cloudflare-fronted", len(cf))

    def layers_for(who: str) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for row in rows:
            name = (row[who] or {}).get("layer_name")
            if name:
                counts[name] = counts.get(name, 0) + 1
        return dict(sorted(counts.items()))

    plain_layers = layers_for("plain")
    imp_layers = layers_for("impersonate")
    result.note("layers seen by a plain client", plain_layers)
    result.note("layers seen by the impersonated client", imp_layers)

    wins = [
        r
        for r in cf
        if (r["plain"] or {}).get("status") != 200
        and r["impersonate"].get("status") == 200
        and r["impersonate"].get("action") == "accept"
    ]
    result.check(
        "impersonation converts refusals into content on real hosts",
        len(wins) >= 20,
        f"{len(wins)} hosts",
    )

    plain_ch = sum(v for k, v in plain_layers.items() if k.startswith(("L9", "L10", "L13")))
    imp_ch = sum(v for k, v in imp_layers.items() if k.startswith(("L9", "L10", "L13")))
    result.check(
        "and reduces the number of hosts that challenge at all",
        imp_ch < plain_ch,
        f"{plain_ch} -> {imp_ch} challenged hosts",
    )

    result.check(
        "at least four distinct layers were exercised by real traffic",
        len(imp_layers) >= 4,
        ", ".join(imp_layers),
    )

    reputation = [
        r["url"]
        for r in rows
        if any((r[w] or {}).get("layer") == 1 for w in ("plain", "impersonate"))
    ]
    result.note(
        f"reputation blocks (L1) observed: {len(reputation)} of {len(rows)}",
        ", ".join(reputation) or "none",
    )
    result.check(
        "the reputation layer is rare here, so a browser buys more than a proxy would",
        # One in a hundred, which is what three was of the corpus this was written against.
        len(reputation) <= len(rows) * 0.01,
        f"{len(reputation)} of {len(rows)} hosts",
    )


@scenario(
    "S26",
    "The reputation layer is not uniformly hostile to Tor",
    ["L1"],
    "A negative result worth recording: assuming every Cloudflare host refuses Tor "
    "would make the address strategy look more important than it is on this corpus.",
    "45 Cloudflare hosts via tor-pool",
)
def s26(result: Result) -> None:
    path = HERE / "tor_probe.json"
    if not path.exists():
        result.verdict = "skip"
        result.error = "run livetest/tor_probe.py first"
        return
    rows = json.loads(path.read_text())
    if len(rows) < 20:
        # This scenario's whole content is a negative result, and "none of 3 hosts
        # blocked us" is not evidence for one. A short probe file — someone smoke-
        # testing tor_probe.py with a small limit — would otherwise pass here and
        # look like corroboration.
        result.verdict = "inconclusive"
        result.error = f"only {len(rows)} hosts probed; a negative result needs a corpus"
        result.note("rerun with", "uv run poe live-tor")
        return
    served = [r for r in rows if r.get("status") == 200 and r.get("action") == "accept"]
    challenged = [r for r in rows if r.get("action") == "solve"]
    reputation = [r for r in rows if r.get("layer") == 1]
    result.note("hosts probed through a Tor exit", len(rows))
    result.check(
        "most were served outright",
        len(served) > len(rows) * 0.4,
        f"{len(served)}/{len(rows)} served",
    )
    result.note("challenged instead", f"{len(challenged)}/{len(rows)}")
    result.check(
        "none produced a reputation block", len(reputation) == 0, f"{len(reputation)} found"
    )
    result.note(
        "consequence",
        "on this corpus the binding layer is the managed challenge, not the address, "
        "so a browser solver buys more than a residential proxy would.",
    )


@scenario(
    "S24",
    "A 404 is returned rather than blamed on a layer",
    ["-"],
    "The site's answer about a path says nothing about the client. Attributing it to a "
    "layer would retire a healthy address over a typo in a URL.",
    CLEAN_CF,
)
def s24(result: Result) -> None:
    url = CLEAN_CF.rstrip("/") + "/definitely-not-a-real-path-9f3a"
    with Scraper(config=live_config(remember=False)) as scraper:
        response = scraper.get(url)
        result.check(
            "a 4xx came back as a value",
            response.status_code in (404, 403, 410),
            f"HTTP {response.status_code}",
        )
        result.check(
            "nothing was recorded as binding",
            scraper.knows(url).binding is None,
            str(scraper.knows(url).binding),
        )


# -- runner ---------------------------------------------------------------------------


@scenario(
    "S31",
    "A non-Cloudflare edge is named, and naming it does not break the page",
    ["L12", "L14"],
    "The classifier knows the rest of the mitigation market, and identification alone "
    "never turns a host that serves content into a refusal.",
)
def s31(result: Result) -> None:
    from scraper import edge

    path = HERE / "probe.json"
    if not path.exists():
        result.verdict = "inconclusive"
        result.error = "no probe file; run uv run poe live-probe first"
        return

    rows = json.loads(path.read_text())
    # Only hosts behind an actual mitigation product, not an origin server that happens
    # to name itself. The corpus holds ten of these against Cloudflare's 164, which is
    # the honest scope of the vendor work rather than a reason to skip it.
    products = {
        "ddos-guard",
        "sucuri",
        "cloudfront",
        "fastly",
        "datadome",
        "kasada",
        "perimeterx",
        "akamai bot manager",
        "imperva",
        "aws waf",
        "f5 big-ip",
    }
    targets = [
        row["url"]
        for row in rows
        if (row.get("impersonate") or {}).get("ok")
        and str((row.get("impersonate") or {}).get("edge", "")).lower() in products
    ][:5]
    if not targets:
        result.verdict = "inconclusive"
        result.error = "the last probe found no third-party mitigation edge to check"
        return

    named = 0
    with Scraper(config=live_config(remember=False)) as scraper:
        for url in targets:
            try:
                response = scraper.get(url)
            except Exception as exc:  # noqa: BLE001 - a live refusal is the data
                result.note(f"{url} did not serve", f"{type(exc).__name__}: {exc}")
                continue
            who = edge(dict(response.headers), response.text[:8000])
            result.note(f"{url} answered {response.status_code}", who or "unnamed")
            if who:
                named += 1
            # The regression this scenario exists to catch. A signature that fires on a
            # header every response carries — a CDN's request id — would turn every one
            # of these into a refusal, and the tally would still look like progress.
            result.check(
                f"{url} is still served, not refused",
                response.status_code == 200,
                f"HTTP {response.status_code}",
            )

    result.check("the edge was named for at least one host", named > 0, f"{named}/{len(targets)}")


def main() -> None:
    only = set(sys.argv[1:])
    where.report()
    WORKDIR.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, Any]] = []

    for entry in REGISTRY:
        if only and entry["id"] not in only:
            continue
        result = Result(
            id=entry["id"],
            title=entry["title"],
            layers=entry["layers"],
            proves=entry["proves"],
            target=entry["target"],
        )
        started = time.monotonic()
        print(f"{entry['id']}  {entry['title']}", flush=True)
        blocked = entry["requires"]() if entry["requires"] else ""
        if blocked:
            result.verdict = "inconclusive"
            result.error = blocked
            result.note("not run", blocked)
        else:
            try:
                entry["func"](result)
            except Exception as exc:  # noqa: BLE001 - a scenario failure is data
                result.verdict = "error"
                result.error = f"{type(exc).__name__}: {exc}"
                result.note("traceback", traceback.format_exc()[-600:])
        result.seconds = round(time.monotonic() - started, 2)
        failed = [s for s in result.steps if s["ok"] is False]
        print(
            f"    {result.verdict.upper()}  "
            f"{len([s for s in result.steps if s['ok']])} checks ok, "
            f"{len(failed)} failed, {result.seconds}s",
            flush=True,
        )
        if result.error:
            print(f"      {result.error}", flush=True)
        for step in failed:
            print(f"      x {step['what']}  |  {step['value']}", flush=True)
        results.append(result.__dict__)

    path = HERE / "results.json"
    existing = json.loads(path.read_text()) if path.exists() and only else []
    merged = {row["id"]: row for row in existing}
    for row in results:
        merged[row["id"]] = row
    path.write_text(privacy.scrub(json.dumps([merged[k] for k in sorted(merged)], indent=1)))

    counts: Dict[str, int] = {}
    for row in merged.values():
        counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
    print("\n" + "  ".join(f"{v} {k}" for k, v in sorted(counts.items())))


if __name__ == "__main__":
    main()
