"""Which Cloudflare setting refuses which client? Asked of a site whose settings are known.

`name_control.py` measures other people's sites, where a refusal does not say what refused.
This asks a site of your own, with one setting switched on at a time, using the same
clients, all of its names and the name of an AI crawler. It puts every setting back
afterwards, also when it is stopped half-way.

One setting needs no site of your own: `name_control.py control` asks pages on which Browser
Integrity Check is always on.

It needs a page that Cloudflare serves from your zone. A Worker on a custom domain does, and
the example Worker of the dashboard is enough. A Pages project does not: Cloudflare checks
its requests a second time on `pages.dev`. Use a domain nobody visits, because its visitors are
challenged while this runs. A free one does, if its ending is on the Public Suffix List, since
Cloudflare takes no other subdomain as a zone.

Put three lines in livetest/state/own_site.env, which git ignores:

    OWN_SITE=https://test.example.com/
    CF_ZONE_ID=the Zone ID on the overview page of the domain
    CF_API_TOKEN=a token for that zone only, with Zone Settings: Edit and Bot Management: Edit

    uv run --with brotli --with backports.zstd python livetest/own_site.py check
    uv run --with brotli --with backports.zstd python livetest/own_site.py run LABEL [tor]
    uv run python livetest/own_site.py restore    # after a crash that left a setting on
    uv run python livetest/own_site.py report     # no network

With `tor` the page is asked through three Tor exits as well, at the same time and so under the
same setting. Those answers are recorded as `tor`.

Writes livetest/name_control/own-site.json, without the address, the zone or the token.
"""

from __future__ import annotations

import collections
import concurrent.futures as futures
import json
import pathlib
import random
import sys
import time
from typing import Any, Dict, List

import name_control as names
import requests

HERE = pathlib.Path(__file__).parent
SECRETS = HERE / "state" / "own_site.env"
BEFORE = HERE / "state" / "own_site.before.json"
OUT = names.ROUNDS / "own-site.json"
API = "https://api.cloudflare.com/client/v4/zones"
TIMES = 3
# Only this script sends it, and only to a site of one's own.
names.NAMES["ai crawler"] = (
    "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.3; "
    "+https://openai.com/gptbot)"
)
# `urllib` is refused by Browser Integrity Check and `ai crawler` by the block of AI bots, so
# they show that the setting took effect.
# `exact` and `invented` are the clients `python` and `honest` under another title.
ASKED = (
    *names.CLIENTS,
    *(word for word in names.WORDS if word not in ("exact", "invented")),
    "ai crawler",
)
# Between a change and the first request. Settings reach the edge within seconds, not at once.
SETTLE = 40.0

OFF: Dict[str, Any] = {
    "browser_check": "off",
    "security_level": "medium",
    "fight_mode": False,
    "enable_js": False,
    "ai_bots_protection": "disabled",
}
# Bot Fight Mode is not taken without JavaScript Detections, which refuses nobody by itself.
FIGHT = {"fight_mode": True, "enable_js": True}
CASES: Dict[str, Dict[str, Any]] = {
    "nothing": {},
    "browser integrity check": {"browser_check": "on"},
    "bot fight mode": FIGHT,
    "block ai bots": {"ai_bots_protection": "block"},
    "check and fight mode": {"browser_check": "on", **FIGHT},
    "under attack mode": {"security_level": "under_attack"},
}
ZONE_SETTINGS = ("browser_check", "security_level")
# Some of these follow the block of AI bots, so all of them are read and put back.
BOT_SETTINGS = (
    "fight_mode",
    "enable_js",
    "ai_bots_protection",
    "ai_training",
    "ai_search",
    "ai_user",
    "content_bots_protection",
    "crawler_protection",
    "ai_agents",
)


def secrets() -> Dict[str, str]:
    if not SECRETS.exists():
        sys.exit(f"{SECRETS} is missing: the docstring says what goes in it")
    lines = SECRETS.read_text(encoding="utf-8-sig").splitlines()
    found = {k.strip(): v.strip() for k, _, v in (x.partition("=") for x in lines) if v.strip()}
    missing = [k for k in ("OWN_SITE", "CF_ZONE_ID", "CF_API_TOKEN") if k not in found]
    if missing:
        sys.exit(f"{SECRETS.name} has no {', '.join(missing)}")
    return found


class Zone:
    def __init__(self, zone: str, token: str) -> None:
        self._root = f"{API}/{zone}"
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        reply = self._session.request(method, self._root + path, json=body, timeout=20)
        answer = reply.json() if "json" in reply.headers.get("Content-Type", "") else {}
        if not answer.get("success"):
            # The messages name the permission that is missing, and never the token.
            wrong = [e.get("message") for e in answer.get("errors", [])]
            raise RuntimeError(f"{method} {path or '/'}: HTTP {reply.status_code} {wrong}")
        return answer["result"]

    def read(self) -> Dict[str, Any]:
        found = {k: self._call("GET", f"/settings/{k}")["value"] for k in ZONE_SETTINGS}
        bots = self._call("GET", "/bot_management")
        # Only what the plan has. A field that is absent cannot be set either.
        found.update({k: bots[k] for k in BOT_SETTINGS if k in bots})
        return found

    def write(self, wanted: Dict[str, Any]) -> None:
        """Change what differs. A change that did not hold is made again, twice at most."""
        now = self.read()
        for _ in range(3):
            change = {k: v for k, v in wanted.items() if k in now and now[k] != v}
            if not change:
                return
            for key in ZONE_SETTINGS:
                if key in change:
                    self._call("PATCH", f"/settings/{key}", {"value": change.pop(key)})
            # The block of AI bots is ignored if what it brings about is sent along with it.
            block = {k: change.pop(k) for k in ("ai_bots_protection",) if k in change}
            for part in (block, change):
                if part:
                    self._call("PUT", "/bot_management", part)
            for _ in range(3):
                now = self.read()
                if all(now[k] == v for k, v in wanted.items() if k in now):
                    return
                time.sleep(2.0)
        kept = {k: now[k] for k, v in wanted.items() if k in now and now[k] != v}
        raise RuntimeError(f"Cloudflare did not take the change, it still says {kept}")


def once(url: str, own: names.Headers, turn: int, through_tor: bool) -> Dict[str, List[Any]]:
    """Every client, one after another in a random order."""
    seen: Dict[str, List[Any]] = {}
    proxies, wait = (names.tor(turn), 20.0) if through_tor else (None, names.base.TIMEOUT)
    for client in random.sample(ASKED, len(ASKED)):
        # Outcome, status, what answered and the error code. The size says nothing here.
        answer = names.patient(client, url, own, proxies, wait)[:4]
        # The page of the example Worker is two words, which elsewhere is an empty shell.
        if answer[:2] == ["blank", 200]:
            answer[0] = "served"
        seen[client] = answer
        time.sleep(0.7)
    return seen


def measure(
    url: str, own: names.Headers, routes: Dict[str, bool]
) -> Dict[str, Dict[str, List[List[Any]]]]:
    """All routes and turns at the same time, and so under the same setting."""
    with futures.ThreadPoolExecutor(len(routes) * TIMES) as workers:
        jobs = {
            route: [workers.submit(once, url, own, turn, by_tor) for turn in range(TIMES)]
            for route, by_tor in routes.items()
        }
    out: Dict[str, Dict[str, List[List[Any]]]] = {}
    for route, turns in jobs.items():
        results = [turn.result() for turn in turns]
        out[route] = {client: [seen[client] for seen in results] for client in ASKED}
    return out


def show(seen: Dict[str, List[List[Any]]]) -> None:
    """The clients that were not served every time, and what they got instead."""
    served = 0
    for client, answers in seen.items():
        got = collections.Counter(
            " ".join(str(part) for part in (a[0], a[1], a[3]) if part) for a in answers
        )
        if set(got) == {"served 200"}:
            served += 1
        else:
            print(f"    {client:11}", dict(got))
    print(f"    {served} of {len(seen)} clients were served every time")


def compare(fight: Dict[str, str]) -> None:
    """The recorded rounds: how many operators answer as this page does in Bot Fight Mode?"""
    for data in names.load():
        chosen, alike = set(), set()
        for row in filter(names.usable, data["rows"]):
            if not any("loudflare" in (row[c][2] or "") for c in names.CLIENTS):
                continue
            if row["python"][0] == "challenge" and row["honest"][0] == "served":
                chosen.add(names.operator(row["url"]))
            if all(row[c][0] == fight[c] for c in names.CLIENTS):
                alike.add(names.operator(row["url"]))
        print(
            f"{data['round']}: {len(chosen)} operators challenge `python` and serve `honest`,"
            f" {len(alike)} answer all 16 clients like this page"
        )


def restore(zone: Zone) -> None:
    if BEFORE.exists():
        zone.write(json.loads(BEFORE.read_text(encoding="utf-8")))
        BEFORE.unlink()
        print("every setting is back as it was")


def run(label: str, through_tor: bool) -> None:
    known = secrets()
    own = names.base.default_headers()
    names.check(own, ASKED)
    routes = {label: False}
    if through_tor:
        import pool

        blocked = pool.ready() if not pool.auth_required() else "the tor-pool wants a login"
        if blocked:
            sys.exit(blocked)
        routes["tor"] = True
    zone = Zone(known["CF_ZONE_ID"], known["CF_API_TOKEN"])
    if BEFORE.exists():
        sys.exit("a run was cut short: `restore` first, or its settings would be kept as yours")
    before = zone.read()
    BEFORE.parent.mkdir(exist_ok=True)
    BEFORE.write_text(json.dumps(before), encoding="utf-8")
    data = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    data.update({route: {} for route in routes})
    try:
        for case, change in CASES.items():
            if not set(change) <= set(before):
                print(f"{case}: this plan does not have it")
                continue
            try:
                zone.write({**OFF, **change})
            except RuntimeError as exc:
                print(f"\n{case}: not measured, {exc}")
                continue
            time.sleep(SETTLE)
            print(f"\n{case}")
            for route, seen in measure(known["OWN_SITE"], own, routes).items():
                data[route][case] = seen
                print(f"  {route}")
                show(seen)
            sys.stdout.flush()
            text = json.dumps(data, separators=(",", ":")) + "\n"
            OUT.write_text(text, encoding="utf-8", newline="\n")
    finally:
        restore(zone)


def main() -> None:
    args = sys.argv[1:]
    if args == ["check"]:
        known = secrets()
        print("settings now:", Zone(known["CF_ZONE_ID"], known["CF_API_TOKEN"]).read())
        own = names.base.default_headers()
        print("the page, to a browser:", names.one("full", known["OWN_SITE"], own, None, 15.0))
    elif args == ["restore"]:
        known = secrets()
        restore(Zone(known["CF_ZONE_ID"], known["CF_API_TOKEN"]))
    elif args == ["report"]:
        for route, cases in json.loads(OUT.read_text(encoding="utf-8")).items():
            for case, seen in cases.items():
                print(f"\n{route}: {case}")
                show(seen)
                if (route, case) == ("datacentre", "bot fight mode"):
                    compare({client: answers[0][0] for client, answers in seen.items()})
    elif args[:1] == ["run"] and len(args) > 1:
        run(args[1], "tor" in args[2:])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
