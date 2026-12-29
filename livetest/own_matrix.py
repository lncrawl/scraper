"""Many combinations of client, request and Cloudflare setting, on a page of one's own.

`own_site.py` asked 31 clients under six settings. This asks far more, and keeps every single
request, so that a question nobody thought of yet can be answered from the records:

    names        about 190 names, among them spellings of one name, on Python's connection
    links        ten names over up to twelve kinds of connection, with two sets of headers
    requests     methods, paths, query strings and plain HTTP
    headers      one header added, dropped or changed at a time
    core         the clients of the main experiment and the AI crawlers, under every setting
    order        many requests in one session: does a refused name spoil the next one?
    burst        120 requests at once with a name that is served
    mixing       two names alone, together, and together from separate addresses
    learning     whether many requests with a listed name spoil an unlisted one with the same headers
    long lesson  the same with ten times as many
    learned      the same sets of headers again, in a later run
    exits        the same three names through ten Tor exits

own_cases.py holds a second round, made after the answers of the first were known.

After a change, a few known names are asked until their answers stop changing: most of
Cloudflare's servers follow within seconds, but some answered by the old setting for a minute and
more. Those requests are recorded as `settling`. The first full run did not wait for that, so only
its settings that lasted for minutes can be used.

Every request goes out in a random order. Every 20th is a `sentinel`, one of four clients whose
answer is known, so that a change in the middle of a run would show.

    uv run --with brotli --with backports.zstd python livetest/own_matrix.py switches
    uv run --with brotli --with backports.zstd python livetest/own_matrix.py run ROUTE [tor]
    uv run --with brotli --with backports.zstd python livetest/own_matrix.py run ROUTE \\
        only names,core under "bot fight mode,content bots"
    uv run python livetest/own_matrix.py lists
    uv run python livetest/own_matrix.py report

It needs what own_site.py needs, and Go and Node for two of the connections. `lists` downloads
two public lists of names. `switches` tries every setting and puts it back. ROUTE is `datacentre`
or `home`, `tor` asks through Tor at the same time, and `only` and `under` choose some of the
cases and of the settings.

Nothing is overwritten. A run is a new file in each of two folders:

    livetest/name_control/matrix/   every request, without dates, addresses and the site's name
    livetest/raw/matrix/            the same with the time, all response headers and one page of
                                    each kind; git ignores it, because it says where it was made
"""

from __future__ import annotations

import base64
import collections
import concurrent.futures as futures
import datetime
import hashlib
import itertools
import json
import os
import pathlib
import queue
import random
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterator, List, Optional, Tuple

import name_control as names
import own_cases
import own_site
import requests
from curl_cffi import requests as curl
from own_cases import Spec, spec
from requests.adapters import HTTPAdapter
from urllib3.util import SKIP_HEADER
from urllib3.util.ssl_ import create_urllib3_context

from scraper.diagnosis import _cf_code
from scraper.pacing import Trail

HERE = pathlib.Path(__file__).parent
PUBLIC = names.ROUNDS / "matrix"
PRIVATE = HERE / "raw" / "matrix"
GO = HERE / "state" / "fetch.exe"
# After a change: at least this long, then until nothing changed for QUIET seconds.
SETTLE, QUIET, PATIENCE = 30.0, 25.0, 300.0
WORKERS = 16
EXITS = 10
LESSON, LOOKS = 200, 12  # requests with one set of headers, and how often is looked afterwards
SENTINELS = ("python", "honest", "urllib", "ai crawler")

AGENTS = ("anthropic_agent", "google_agent", "instinct", "muse", "openai_agent")
OFF: Dict[str, Any] = {
    **own_site.OFF,
    "content_bots_protection": "disabled",
    "crawler_protection": "disabled",
    "ai_training": "disabled",
    "ai_search": "disabled",
    "ai_user": "disabled",
    "ai_agents": dict.fromkeys(AGENTS, "disabled"),
}
FIGHT = own_site.FIGHT
BLOCK = {"ai_bots_protection": "block", "ai_training": "disallow"}
SETTINGS: Dict[str, Dict[str, Any]] = {
    "nothing": {},
    "browser integrity check": {"browser_check": "on"},
    "bot fight mode": FIGHT,
    # Cloudflare changes the second of these together with the first.
    "block ai bots": BLOCK,
    "under attack mode": {"security_level": "under_attack"},
    "javascript detections": {"enable_js": True},
    "ai bots on ad pages": {**BLOCK, "ai_bots_protection": "only_on_ad_pages"},
    "ai training": {"ai_training": "block"},
    "ai search": {"ai_search": "block"},
    "ai user": {"ai_user": "block"},
    "ai agents": {"ai_agents": dict.fromkeys(AGENTS, "block")},
    "content bots": {"content_bots_protection": "block"},
    "crawler trap": {"crawler_protection": "enabled"},
    "security off": {"security_level": "essentially_off"},
    "security high": {"security_level": "high"},
    "all but attack mode": {"browser_check": "on", **BLOCK, **FIGHT},
}

OS = "Macintosh; Intel Mac OS X 10_15_7"
CHROME = f"Mozilla/5.0 ({OS}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/%s Safari/537.36"
FIREFOX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:%s) Gecko/20100101 Firefox/%s"
NAMES: Dict[str, Tuple[str, ...]] = {
    "spellings": (
        "python-requests/2.34.2",
        "python-requests/2.31.0",
        "python-requests/1.0",
        "python-requests/99.0",
        "python-requests",
        "python-requests/",
        "python-requests 2.34.2",
        "python-requests-2.34.2",
        "python-requests;2.34.2",
        "Python-Requests/2.34.2",
        "Python-requests/2.34.2",
        "python-Requests/2.34.2",
        "PYTHON-REQUESTS/2.34.2",
        "python_requests/2.34.2",
        "python requests/2.34.2",
        "pythonrequests/2.34.2",
        "python-request/2.34.2",
        "requests/2.34.2",
        "xpython-requests/2.34.2",
        "python-requestsx/2.34.2",
        "my-python-requests-app/1.0",
        "my-app/1.0 python-requests/2.34.2",
        "python-requests/2.34.2 my-app/1.0",
        "my-app/1.0 (python-requests/2.34.2)",
        "my-app/1.0 (built with python-requests)",
        "Mozilla/5.0 (compatible; python-requests/2.34.2)",
        CHROME % "154.0.0.0" + " python-requests/2.34.2",
    ),
    "python": (
        "Python-urllib/3.14",
        "Python-urllib/2.7",
        "Python-urllib",
        "python-urllib/3.14",
        "my-app/1.0 Python-urllib/3.14",
        "python-urllib3/2.8.1",
        "urllib3/2.8.1",
        "python-httpx/0.28.1",
        "httpx/0.28.1",
        "Python/3.14 aiohttp/3.13.2",
        "aiohttp/3.13.2",
        "Python/3.14",
        "python/3.14",
        "Python",
        "python",
        "python-app/1.0",
        "CPython/3.14",
        "PycURL/7.45.6 libcurl/8.17.0",
        "niquests/3.11.0",
        "curl_cffi/0.17.1",
        "Scrapy/2.13.4 (+https://scrapy.org)",
        "Scrapy/2.13.4",
        "scrapy",
        "my-scrapy-app/1.0",
        "python-telegram-bot",
        "feedparser/6.0.12",
    ),
    "tools": (
        "curl/8.17.0",
        "curl/7.68.0",
        "curl",
        "Curl/8.17.0",
        "libcurl/8.17.0",
        "my-curl-app/1.0",
        "my-app/1.0 curl/8.17.0",
        "Wget/1.25.0",
        "Wget/1.21.4 (linux-gnu)",
        "wget/1.25.0",
        "Go-http-client/1.1",
        "Go-http-client/2.0",
        "Go-http-client",
        "go-http-client/2.0",
        "go-resty/2.16.5",
        "colly - https://github.com/gocolly/colly",
        "Java-http-client/21.0.5",
        "Java/1.8.0_441",
        "Java/21.0.5",
        "Apache-HttpClient/4.5.14 (Java/17.0.13)",
        "Apache-HttpClient/5.4 (Java/21)",
        "okhttp/5.3.2",
        "okhttp/3.12.1",
        "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8)",
        "node",
        "Node.js/26",
        "undici",
        "node-fetch/1.0 (+https://github.com/bitinn/node-fetch)",
        "axios/1.13.2",
        "axios/0.21.1",
        "Axios/1.13.2",
        "got (https://github.com/sindresorhus/got)",
        "superagent/10.2.3",
        "Ruby",
        "Faraday v2.14.0",
        "GuzzleHttp/7",
        "PHP/8.4",
        "WordPress/6.9; https://example.org",
        "libwww-perl/6.81",
        "libwww-perl",
        "Libwww-perl/6.81",
        "LWP::Simple/6.81",
        "lwp-trivial/1.41",
        "reqwest/0.12.24",
        "Dart/3.10 (dart:io)",
        "RestSharp/112.1.0.0",
        "PostmanRuntime/7.49.1",
        "insomnia/11.6.1",
        "HTTPie/3.2.4",
        "Mozilla/5.0 (Windows NT; Windows NT 10.0; en-US) WindowsPowerShell/5.1.19041.6456",
        "aria2/1.37.0",
        "Lynx/2.9.2 libwww-FM/2.14 SSL-MM/1.4.1 OpenSSL/3.5.0",
        "w3m/0.5.3",
        "Links (2.30; Linux x86_64; GNU C 13.2; text)",
        "HTTrack/3.49",
        "Apache-Nutch/1.21",
        "sqlmap/1.9.11 (https://sqlmap.org)",
        "Nikto/2.5.0",
        "masscan/1.3",
        "Mozilla/5.0 zgrab/0.x",
    ),
    "browsers": (
        "Mozilla/5.0",
        "Mozilla/4.0",
        "Mozilla/5.0 my-app/1.0",
        "Mozilla/5.0 (compatible)",
        "Mozilla/5.0 (compatible; my-app/1.0)",
        "Mozilla/5.0 (compatible; my-app/1.0; +https://example.org/my-app)",
        f"Mozilla/5.0 ({OS})",
        f"Mozilla/5.0 ({OS}) AppleWebKit/537.36",
        f"Mozilla/5.0 ({OS}) AppleWebKit/537.36 (KHTML, like Gecko)",
        f"Mozilla/5.0 ({OS}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0",
        "Chrome/154.0.0.0",
        CHROME % "154.0.0.0",
        CHROME % "154.0.7000.1",
        CHROME % "145.0.0.0",
        CHROME % "120.0.0.0",
        CHROME % "80.0.3987.132",
        CHROME % "49.0.2623.112",
        CHROME % "300.0.0.0",
        (CHROME % "154.0.0.0").replace("Chrome/", "HeadlessChrome/"),
        (CHROME % "154.0.0.0") + " Edg/154.0.0.0",
        (CHROME % "154.0.0.0") + " my-app/1.0",
        FIREFOX % ("160.0", "160.0"),
        FIREFOX % ("52.0", "52.0"),
        f"Mozilla/5.0 ({OS}) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.0 Safari/605.1.15",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15"
        " (KHTML, like Gecko) Version/27.0 Mobile/15E148 Safari/604.1",
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko)"
        " Chrome/154.0.0.0 Mobile Safari/537.36",
        "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)",
        "Mozilla/5.0 (Windows NT 6.1; Trident/7.0; rv:11.0) like Gecko",
        "Opera/9.80 (Windows NT 6.1) Presto/2.12.388 Version/12.18",
        "Mozilla/5.0 (Unknown; Linux x86_64) AppleWebKit/538.1 (KHTML, like Gecko)"
        " PhantomJS/2.1.1 Safari/538.1",
    ),
    "invented": (
        "my-app/1.0",
        "my-app",
        "My-App/1.0",
        "my-app/1.0 (+https://example.org/my-app)",
        "my-app/1.0 (contact: admin@example.org)",
        "qzx-tool/3.2",
        "qzx",
        "test",
        "a",
        "-",
        "1",
        "null",
        "undefined",
        "User-Agent: my-app/1.0",
        "my-bot/1.0",
        "bot",
        "Bot",
        "robot/1.0",
        "my-crawler/1.0",
        "crawler",
        "spider",
        "my-scraper/1.0",
        "scraper",
        "headless",
        "my-app/1.0 " + "x" * 300,
    ),
    "crawlers": (
        "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
        "Googlebot/2.1",
        "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
        "Mozilla/5.0 (compatible; YandexBot/3.0; +http://yandex.com/bots)",
        "Mozilla/5.0 (compatible; Baiduspider/2.0; +http://www.baidu.com/search/spider.html)",
        "DuckDuckBot/1.1; (+http://duckduckgo.com/duckduckbot.html)",
        "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
        "Twitterbot/1.0",
        "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
        "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
        "TelegramBot (like TwitterBot)",
        "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)",
        "Mozilla/5.0 (compatible; SemrushBot/7~bl; +http://www.semrush.com/bot.html)",
        "Mozilla/5.0 (compatible; MJ12bot/v2.0.2; http://mj12bot.com/)",
        "Mozilla/5.0 (compatible; archive.org_bot +http://archive.org/details/archive.org_bot)",
        "Mozilla/5.0+(compatible; UptimeRobot/2.0; http://www.uptimerobot.com/)",
        "Feedly/1.0 (+http://www.feedly.com/fetcher.html; like FeedFetcher-Google)",
    ),
    "ai": (
        names.NAMES["ai crawler"],
        "GPTBot/1.3",
        "gptbot",
        "my-app/1.0 GPTBot/1.3",
        "Mozilla/5.0 (compatible; OAI-SearchBot/1.3; +https://openai.com/searchbot)",
        "Mozilla/5.0 (compatible; ChatGPT-User/1.0; +https://openai.com/bot)",
        "Mozilla/5.0 (compatible; ClaudeBot/1.0; +claudebot@anthropic.com)",
        "Mozilla/5.0 (compatible; Claude-User/1.0; +Claude-User@anthropic.com)",
        "Mozilla/5.0 (compatible; Claude-SearchBot/1.0; +https://www.anthropic.com)",
        "Mozilla/5.0 (compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
        "Mozilla/5.0 (compatible; Perplexity-User/1.0; +https://perplexity.ai/perplexity-user)",
        "CCBot/2.0 (https://commoncrawl.org/faq/)",
        "Mozilla/5.0 (compatible; Bytespider; spider-feedback@bytedance.com)",
        "Mozilla/5.0 (compatible; Amazonbot/0.1; +https://developer.amazon.com/support/amazonbot)",
        "meta-externalagent/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler)",
        "Mozilla/5.0 (compatible; Applebot/0.1; +http://www.apple.com/go/applebot)",
        "cohere-ai",
        "Diffbot/0.1",
    ),
}
LINKS = (
    "requests",
    "urllib",
    "curl.exe",
    "go",
    "node",
    "chrome154",
    "chrome120",
    "edge101",
    "firefox160",
    "safari270",
    "safari270_ios",
    "tor145",
)
# Without a SOCKS proxy of their own. HTTP/3 does not go through one either.
DIRECT_ONLY = ("urllib", "node")
CROSSED: Tuple[Optional[str], ...] = (
    "python-requests/2.34.2",
    None,
    "my-app/1.0",
    "qzx-tool/3.2",
    "Mozilla/5.0",
    "curl/8.17.0",
    "Go-http-client/2.0",
    "node",
    CHROME % "154.0.0.0",
    FIREFOX % ("160.0", "160.0"),
)
PATHS = (
    "",
    "index.html",
    "robots.txt",
    "favicon.ico",
    "style.css",
    "app.js",
    "data.json",
    "image.png",
    "feed.xml",
    "sitemap.xml",
    "file.zip",
    "api/v1/items",
    "wp-login.php",
    "novel/chapter-1",
    ".well-known/security.txt",
    ".env",
    "?page=2",
    "?q=python-requests",
)
METHODS = ("HEAD", "POST", "PUT", "OPTIONS")
# A change to the first-contact headers: a value, or None to leave the header out.
CHANGES: Dict[str, Dict[str, Optional[str]]] = {
    "no accept": {"Accept": None},
    "no accept-encoding": {"Accept-Encoding": None},
    "with language": {"Accept-Language": "en-US,en;q=0.9"},
    "browser accept": {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
    "json accept": {"Accept": "application/json"},
    "no referrer": {"referer": None},
    "search referrer": {"referer": "https://www.google.com/"},
    "no fetch metadata": {
        "sec-fetch-site": None,
        "sec-fetch-mode": None,
        "sec-fetch-dest": None,
        "sec-fetch-user": None,
    },
    "script fetch metadata": {"sec-fetch-mode": "cors", "sec-fetch-dest": "empty"},
    "client hints": {
        "sec-ch-ua": '"Chromium";v="154", "Google Chrome";v="154", "Not A(Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
    },
    "hints of another system": {
        "sec-ch-ua": '"Chromium";v="154", "Google Chrome";v="154", "Not A(Brand";v="99"',
        "sec-ch-ua-mobile": "?1",
        "sec-ch-ua-platform": '"Android"',
    },
    "from": {"From": "admin@example.org"},
    "forwarded": {"X-Forwarded-For": "192.0.2.7"},
    "requested with": {"X-Requested-With": "XMLHttpRequest"},
    "made-up clearance": {"Cookie": "cf_clearance=made-up"},
    "own cookie": {"Cookie": "session=1"},
    "do not track": {"DNT": "1", "Sec-GPC": "1"},
}
SETTLING = (
    names.DEFAULT,
    names.base.NAMED,
    "Python-urllib/3.14",
    "node",
    names.NAMES["ai crawler"],
    "Mozilla/5.0 (compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
    "Mozilla/5.0 (compatible; Perplexity-User/1.0; +https://perplexity.ai/perplexity-user)",
    "Diffbot/0.1",
    CHROME % "154.0.0.0",
)
CHALLENGE = re.compile(r"cType:\s*['\"]([\w-]+)")


def all_names(*groups: str) -> List[str]:
    chosen = groups or tuple(NAMES)
    return list(dict.fromkeys(itertools.chain(*(NAMES[group] for group in chosen))))


def core() -> List[Spec]:
    out = []
    for client in own_site.ASKED:
        link = "chrome154" if client in ("tls", "tls-honest", "full") else "requests"
        heads = "chrome" if client in ("headers", "full") else "first"
        name: Optional[str] = {
            "python": names.DEFAULT,
            "tls": names.DEFAULT,
            "honest": names.base.NAMED,
            "tls-honest": names.base.NAMED,
            "none": None,
            "name": CHROME % "154.0.0.0",
            "headers": CHROME % "154.0.0.0",
            "full": CHROME % "154.0.0.0",
        }.get(client, names.NAMES.get(client) or names.WORDS.get(client))
        heads = "own" if client == "bare" else heads
        out.append(spec("core", name, link=link, heads=heads))
    return out + [spec("core", name) for name in (*NAMES["ai"], *NAMES["crawlers"][:4])]


def links() -> List[Spec]:
    crossed = [
        spec("links", name, link=link, heads=heads)
        for name in CROSSED
        for link in LINKS
        for heads in ("own", "first")
    ]
    return crossed + [spec("links", CHROME % "154.0.0.0", link=x, heads="chrome") for x in LINKS]


def asked_for() -> List[Spec]:
    out = []
    for name in (names.DEFAULT, names.base.NAMED):
        out += [spec("requests", name, path=path) for path in PATHS]
        out += [spec("requests", name, method=method) for method in METHODS]
        out.append(spec("requests", name, scheme="http"))
    return out


def changed() -> List[Spec]:
    three = (names.DEFAULT, names.base.NAMED, CHROME % "154.0.0.0")
    return [spec("headers", name, change=change) for name in three for change in CHANGES]


def plan(setting: str, only: Tuple[str, ...], route: str) -> List[Spec]:
    """What is asked under *setting*. The repeats are part of the list."""
    main = setting in ("browser integrity check", "bot fight mode")
    out: List[Tuple[Spec, int]] = [(x, 2) for x in core()]
    if main or setting in ("block ai bots", "content bots", "crawler trap", "nothing"):
        turns = 3 if main else 1 if setting == "nothing" else 2
        out += [(spec("names", name), turns) for name in all_names()]
    if main or setting in ("nothing", "content bots", "crawler trap"):
        turns = 2 if main else 1
        out += [(x, turns) for x in (*links(), *changed())]
    if main or setting in ("nothing", "under attack mode"):
        out += [(x, 2) for x in asked_for()]
    out += own_cases.plan(setting, route)
    return [
        {**x, "turn": turn}
        for x, turns in out
        if not only or x["block"] in only
        for turn in range(turns)
    ]


class Page:
    """The page of one's own, asked by any client. Knows how each kind of client is run."""

    def __init__(self, url: str) -> None:
        self.host = url.split("/")[2]
        self.own = names.base.default_headers()
        self.nav = Trail().headers(url)

    def headers(self, ask: Spec) -> Dict[str, str]:
        if ask["heads"] == "profile":
            return {}  # everything the profile sends by itself, its name too
        browser = ask["heads"] == "chrome"
        nav = {} if ask["heads"] == "own" else self.nav
        out = names.base.merged(self.own["B" if browser else "P"], nav)
        if ask["heads"] == "own" and ask["link"] not in ("requests", "urllib"):
            out = {"User-Agent": ""}  # the tool's own headers, and nothing else
        if ask["name"] is None:
            out.pop("User-Agent")
        else:
            out["User-Agent"] = ask["name"]
        change = ask.get("change", "")
        known = {**CHANGES, **own_cases.ODD_HEADERS, **own_cases.ADDED, **own_cases.FORMS}
        for key, value in known.get(change, {}).items():
            for old in [k for k in out if k.lower() == key.lower()]:
                del out[old]
            if value is not None:
                out[key] = value
        if change == "other order":
            out = dict(reversed(out.items()))
        if change == "lower case":
            out = {k.lower(): v for k, v in out.items()}
        for extra in filter(None, ask.get("extra", "").split(",")):
            out[extra] = "1"
        return out

    def send(self, ask: Spec, proxy: str, url: str = "", session: Any = None) -> Dict[str, Any]:
        """Status, protocol, headers and body, or the name of the error."""
        url = url or f"{ask['scheme']}://{self.host}/{ask['path']}"
        heads, wait = self.headers(ask), 20.0 if proxy else 12.0
        link, _, shape = ask["link"].partition("-")
        shape = "own" if ask["heads"] == "profile" else shape
        started = time.monotonic()
        try:
            if link == "requests":
                got = self._requests(ask["method"], url, heads, proxy, wait, session, shape)
            elif link == "urllib":
                got = self._urllib(ask["method"], url, heads, wait)
            elif link == "curl.exe":
                got = self._curl(ask["method"], url, heads, proxy, wait)
            elif link in ("go", "node"):
                got = self._program(link, ask["method"], url, heads, proxy, wait, shape)
            else:
                got = self._cffi(link, ask["method"], url, heads, proxy, wait, shape)
        except Exception as exc:  # noqa: BLE001 - a failure is a result and is recorded
            got = {"error": type(exc).__name__}
        return {**got, "ms": round(1000 * (time.monotonic() - started))}

    @staticmethod
    def _requests(
        method: str,
        url: str,
        heads: Dict[str, str],
        proxy: str,
        wait: float,
        session: Any,
        shape: str,
    ) -> Dict[str, Any]:
        with requests.Session() if session is None else session_kept(session) as use:
            if shape:
                use.mount("https://", Shaped(shape))
            use.headers.clear()
            use.trust_env = False
            r = use.request(
                method,
                url,
                headers={"User-Agent": SKIP_HEADER, **heads},
                timeout=wait,
                allow_redirects=False,
                proxies={"http": proxy, "https": proxy} if proxy else None,
            )
        return {
            "status": r.status_code,
            "proto": "HTTP/1.1",
            "headers": dict(r.headers),
            "body": r.content,
        }

    @staticmethod
    def _urllib(method: str, url: str, heads: Dict[str, str], wait: float) -> Dict[str, Any]:
        class Stay(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args: Any, **kwargs: Any) -> None:
                return None

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Stay())
        opener.addheaders = []
        ask = urllib.request.Request(url, headers=heads, method=method)
        try:
            r = opener.open(ask, timeout=wait)
        except urllib.error.HTTPError as exc:
            r = exc
        return {
            "status": r.status,
            "proto": "HTTP/1.1",
            "headers": dict(r.headers.items()),
            "body": r.read(65536),
        }

    @staticmethod
    def _curl(
        method: str, url: str, heads: Dict[str, str], proxy: str, wait: float
    ) -> Dict[str, Any]:
        line = [
            "curl.exe",
            "-q",
            "-sS",
            "-i",
            "--max-time",
            str(wait),
            "--suppress-connect-headers",
        ]
        line += ["--head"] if method == "HEAD" else ["-X", method]
        line += ["--proxy", proxy] if proxy else ["--noproxy", "*"]
        for key, value in {"User-Agent": "", **heads}.items():
            line += ["-H", f"{key}: {value}" if value else f"{key}:"]
        done = subprocess.run([*line, url], capture_output=True, timeout=wait + 5, check=False)
        if done.returncode:
            return {"error": f"curl {done.returncode}"}
        head, _, body = done.stdout.partition(b"\r\n\r\n")
        first, *rest = head.decode("latin-1").split("\r\n")
        pairs = dict(x.split(": ", 1) for x in rest if ": " in x)
        return {
            "status": int(first.split()[1]),
            "proto": first.split()[0],
            "headers": pairs,
            "body": body,
        }

    @staticmethod
    def _program(
        link: str,
        method: str,
        url: str,
        heads: Dict[str, str],
        proxy: str,
        wait: float,
        shape: str,
    ) -> Dict[str, Any]:
        script = str(HERE / "clients" / "fetch.mjs")
        line = [str(GO)] if link == "go" else ["node", script]
        if shape == "tls12":
            line = ["node", "--tls-max-v1.2", script]
        env = {**os.environ, "GODEBUG": "http2client=0"} if shape == "h1" else None
        ask = {"method": method, "url": url, "headers": list(heads.items()), "timeout": wait}
        ask["proxy"] = proxy.replace("socks5h:", "socks5:")
        done = subprocess.run(
            line,
            input=json.dumps(ask).encode(),
            capture_output=True,
            timeout=wait + 5,
            check=False,
            env=env,
        )
        got = json.loads(done.stdout)
        if "body" in got:
            got["body"] = base64.b64decode(got["body"])
        return got

    @staticmethod
    def _cffi(
        link: str,
        method: str,
        url: str,
        heads: Dict[str, str],
        proxy: str,
        wait: float,
        shape: str,
    ) -> Dict[str, Any]:
        versions: Dict[str, Any] = {"h1": "v1", "h3": "v3only"}
        with curl.Session(impersonate=link, default_headers=shape == "own") as use:  # type: ignore[arg-type]
            r = use.request(
                method,  # type: ignore[arg-type]
                url,
                headers=heads,
                timeout=wait,
                allow_redirects=False,
                proxies={"http": proxy, "https": proxy} if proxy else {},  # type: ignore[arg-type]
                http_version=versions.get(shape),
            )
        shown = {1: "HTTP/1.0", 2: "HTTP/1.1", 3: "HTTP/2", 4: "HTTP/2", 30: "HTTP/3"}
        return {
            "status": r.status_code,
            "proto": shown.get(int(r.http_version), str(r.http_version)),
            "headers": {str(k): str(v) for k, v in r.headers.items()},
            "body": r.content,
        }


class Shaped(HTTPAdapter):
    """Python's connection with another first message: no TLS 1.3, or its ciphers in another order."""

    def __init__(self, shape: str) -> None:
        self.context = create_urllib3_context()
        self.context.load_default_certs()
        if shape == "tls12":
            self.context.maximum_version = ssl.TLSVersion.TLSv1_2
        else:
            self.context.set_ciphers(
                "ECDHE-RSA-CHACHA20-POLY1305:ECDHE-ECDSA-AES256-GCM-SHA384:"
                "ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-AES128-GCM-SHA256"
            )
        super().__init__()

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, ssl_context=self.context, **kwargs)

    def proxy_manager_for(self, proxy: str, **kwargs: Any) -> Any:
        return super().proxy_manager_for(proxy, ssl_context=self.context, **kwargs)


class session_kept:  # noqa: N801 - reads as the statement it stands in
    """A session that outlives the `with` it is used in."""

    def __init__(self, session: Any) -> None:
        self.session = session

    def __enter__(self) -> Any:
        return self.session

    def __exit__(self, *args: Any) -> None:
        return None


def judge(got: Dict[str, Any]) -> Dict[str, Any]:
    """The answer in a few words. The page itself says two words and always 200."""
    if "error" in got:
        return {"outcome": "silent", "error": got["error"], "ms": got["ms"]}
    heads = {k.lower(): v for k, v in got["headers"].items()}
    text, status = got["body"].decode("utf-8", "replace"), got["status"]
    kind = CHALLENGE.search(text)
    if heads.get("cf-mitigated") == "challenge" or "_cf_chl_opt" in text:
        outcome = "challenge"
    elif status < 300:
        outcome = "served"
    elif status < 400:
        outcome = "moved"
    else:
        outcome = "limited" if status == 429 else "error" if status >= 500 else "refused"
    title = names.base.TITLE.search(text)
    # The title of an error page names the site.
    said = " ".join(title[1].split()).split(" | ")[0][:60] if title else ""
    return {
        "outcome": outcome,
        "status": status,
        "code": _cf_code(text) if status >= 400 else None,
        "challenge": kind[1] if kind else None,
        "title": said,
        "type": heads.get("content-type", "").split(";")[0],
        "proto": got["proto"],
        "bytes": len(got["body"]),
        "cookies": sorted(
            set(re.findall(r"(?:^|, )(__?cf\w+|cf_\w+)=", heads.get("set-cookie", "")))
        ),
        "ms": got["ms"],
    }


class Record:
    """Two files of the same requests: one to publish, and one that also says when and where."""

    def __init__(
        self,
        route: str,
        public: pathlib.Path = PUBLIC,
        private: pathlib.Path = PRIVATE,
        served: bool = True,
    ) -> None:
        self.served = served  # whether to keep pages that were served, and not only refusals
        now = datetime.datetime.now()
        public.mkdir(parents=True, exist_ok=True)
        private.mkdir(parents=True, exist_ok=True)
        taken = [int(p.stem.rsplit("-", 1)[1]) for p in public.glob(f"{route}-*.jsonl")]
        self.name = f"{route}-{max(taken, default=0) + 1}"
        self.public = (public / f"{self.name}.jsonl").open("x", encoding="utf-8", newline="\n")
        self.private = (private / f"{self.name}-{now:%Y%m%d-%H%M%S}.jsonl").open(
            "x", encoding="utf-8", newline="\n"
        )
        self.pages = private / f"{self.name}-pages"
        self.started, self.count, self.lock = time.monotonic(), 0, threading.Lock()
        self.kinds: Dict[Tuple[Any, ...], int] = collections.Counter()

    def add(self, setting: str, ask: Spec, got: Dict[str, Any], **more: Any) -> Dict[str, Any]:
        answer = judge(got)
        # What a request does not vary is left out, which keeps a line short.
        plain = {
            "link": "requests",
            "heads": "first",
            "method": "GET",
            "path": "",
            "scheme": "https",
        }
        short = {k: v for k, v in ask.items() if v != plain.get(k, object())}
        row = {"setting": setting, **short, **more, **answer}
        row = {k: v for k, v in row.items() if v not in (None, "", []) or k == "name"}
        with self.lock:
            self.count += 1
            row = {"n": self.count, "s": round(time.monotonic() - self.started, 1), **row}
            self.public.write(json.dumps(row, separators=(",", ":")) + "\n")
            full = {**row, "at": datetime.datetime.now().isoformat(timespec="milliseconds")}
            full["response"] = got.get("headers")
            full["sha256"] = hashlib.sha256(got.get("body", b"")).hexdigest()
            self.private.write(json.dumps(full, separators=(",", ":")) + "\n")
            kind = (setting, answer["outcome"], answer.get("status"), answer.get("title"))
            self.kinds[kind] += 1
            wanted = self.served or answer["outcome"] != "served"
            if self.kinds[kind] == 1 and got.get("body") and wanted:
                self.pages.mkdir(exist_ok=True)
                label = re.sub(r"\W+", "-", "-".join(str(part) for part in kind))[:160]
                (self.pages / f"{label}.txt").write_bytes(got["body"])
        return answer

    def note(self, **what: Any) -> None:
        """A line for the private file only."""
        what["at"] = datetime.datetime.now().isoformat(timespec="milliseconds")
        with self.lock:
            self.private.write(json.dumps({"note": what}, separators=(",", ":")) + "\n")

    def flush(self) -> None:
        self.public.flush()
        self.private.flush()


def proxy_of(route: str, index: int) -> str:
    return names.tor(index)["https"] if route == "tor" else ""


def sentinel(which: str) -> Spec:
    known = {"python": names.DEFAULT, "honest": names.base.NAMED, "urllib": "Python-urllib/3.14"}
    return spec("sentinel", known.get(which) or names.NAMES[which])


def settle(page: Page, record: Record, route: str, setting: str) -> None:
    """Ask a few names again and again until none of them has changed its answer for a while."""
    started, seen = time.monotonic(), []
    asks = [spec("settling", name) for name in SETTLING] * 2
    with futures.ThreadPoolExecutor(EXITS) as workers:
        while True:
            sent = [
                workers.submit(page.send, ask, proxy_of(route, i % EXITS))
                for i, ask in enumerate(asks)
            ]
            for ask, job in zip(asks, sent, strict=True):
                outcome = record.add(setting, ask, job.result())["outcome"]
                if outcome != "silent":
                    seen.append((time.monotonic(), ask["name"], outcome))
            now = time.monotonic()
            late = {(name, outcome) for at, name, outcome in seen if at > now - QUIET}
            passed = now - started
            if passed > SETTLE and len(late) == len(SETTLING):
                break
            if passed > PATIENCE:
                print(f"{setting} | {record.name} | not settled after {passed:.0f}s", flush=True)
                break
    record.note(setting=setting, settled=round(passed, 1))
    print(f"{setting} | {record.name} | settled after {passed:.0f}s", flush=True)


def ask_all(page: Page, record: Record, route: str, setting: str, asks: List[Spec]) -> None:
    """Everything of one setting, by a few workers, each a Tor session of its own there."""
    if route == "tor":
        asks = [x for x in asks if x["link"].partition("-")[0] not in DIRECT_ONLY]
        asks = [x for x in asks if not x["link"].endswith("-h3")]
    random.shuffle(asks)
    turn: Iterator[str] = itertools.cycle(SENTINELS)
    todo: "queue.Queue[Spec]" = queue.Queue()
    for index, ask in enumerate(asks):
        if index % 20 == 0:
            todo.put(sentinel(next(turn)))
        todo.put(ask)

    def work(worker: int) -> None:
        proxy = proxy_of(route, worker)
        more = {"exit": worker} if route == "tor" else {}
        while True:
            try:
                ask = todo.get_nowait()
            except queue.Empty:
                return
            got = page.send(ask, proxy)
            if "error" in got and not names.online():
                record.add(setting, {**ask, "block": "outage"}, got, **more)
                while not names.online():
                    time.sleep(5.0)
                got = page.send(ask, proxy)
            record.add(setting, ask, got, **more)
            time.sleep(0.05)

    count = EXITS if route == "tor" else WORKERS
    with futures.ThreadPoolExecutor(count) as workers:
        for job in [workers.submit(work, i) for i in range(count)]:
            job.result()


def orders(page: Page, record: Record, route: str, setting: str) -> None:
    """One after another in one session: does a name that is refused spoil the next one?"""
    honest, python = names.base.NAMED, names.DEFAULT
    series = {
        "honest, python, honest": [honest] * 8 + [python] * 4 + [honest] * 8,
        "python, honest": [python] * 8 + [honest] * 8,
        "the two in turn": [honest, python] * 8,
    }
    for label, sent in series.items():
        for kept in (True, False):
            session = requests.Session() if kept else None
            for place, name in enumerate(sent):
                ask = spec("order", name, series=label, kept=kept, turn=place)
                record.add(setting, ask, page.send(ask, proxy_of(route, 0), session=session))


def burst(page: Page, record: Record, route: str, setting: str) -> None:
    """Many at once, which is nothing to a page like this, and then what the next ones get."""
    for name in (names.base.NAMED, CHROME % "154.0.0.0"):
        with futures.ThreadPoolExecutor(12) as workers:
            asks = [spec("burst", name, turn=turn) for turn in range(60)]
            for ask, got in zip(asks, workers.map(lambda x: page.send(x, ""), asks), strict=True):
                record.add(setting, ask, got)
        for turn, after in enumerate((name, names.DEFAULT, names.base.NAMED)):
            ask = spec("after burst", after, turn=turn)
            record.add(setting, ask, page.send(ask, ""))


def mixing(page: Page, record: Record, route: str, setting: str) -> None:
    """Does a name change the answer to another one that is asked at the same moment?

    Under the block of content bots a few answers came out the wrong way round. Here each name is
    asked alone, then both together, then one after the other. Through Tor they are also asked
    together with an address for each.
    """
    honest, python = names.base.NAMED, names.DEFAULT
    count = EXITS if route == "tor" else WORKERS
    many = 120 if route == "tor" else 240
    series: Dict[str, List[Tuple[str, int]]] = {
        "honest alone": [(honest, i % count) for i in range(many)],
        "python alone": [(python, i % count) for i in range(many)],
        "together": [((honest, python)[(i // count + i) % 2], i % count) for i in range(2 * many)],
        "in turn": [((honest, python)[i % 2], 0) for i in range(60)],
    }
    if route == "tor":
        series["together, an address each"] = [
            ((honest, python)[i % count % 2], i % count) for i in range(2 * many)
        ]
    for label, sent in series.items():
        lanes = [
            [(i, name) for i, (name, lane) in enumerate(sent) if lane == x] for x in range(count)
        ]

        def lane_of(lane: int, label: str = label, lanes: Any = lanes) -> None:
            for turn, name in lanes[lane]:
                ask = spec("mixing", name, series=label, turn=turn)
                more = {"exit": lane} if route == "tor" else {}
                record.add(setting, ask, page.send(ask, proxy_of(route, lane)), **more)

        with futures.ThreadPoolExecutor(count) as workers:
            for job in [workers.submit(lane_of, x) for x in range(count) if lanes[x]]:
                job.result()


def learning(page: Page, record: Record, tor: bool, setting: str, long: bool = False) -> None:
    """Does a listed name spoil an unlisted one that sends the same headers over the same connection?

    Each set of headers holds one that was made up for this run, so nobody can have sent it before.
    One set is used many times with the name of a library, one as often with an invented name, and one
    is left alone. After that the invented name is asked with all three, also from other addresses.

    The long lesson sends ten times as many over one connection and looks for 20 minutes. It also
    teaches a set that holds no made-up header, only one that a library does not send.
    """
    lesson, looks, pause = (10 * LESSON, 40, 30.0) if long else (LESSON, LOOKS, 10.0)
    honest, python = names.base.NAMED, names.DEFAULT
    ways = {"a listed name": python, "an invented name": honest, "nothing": None}
    letters = "abcdefghijklmnopqrstuvwxyz"
    sets = [
        (way, link, "X-" + "".join(random.choices(letters, k=9)).capitalize())
        for way in ways
        for link in (("requests",) if long else ("requests", "go"))
    ]
    if long:
        sets.append(("a listed name", "requests", "sec-fetch-user"))
        sets.append(("nothing", "requests", "sec-fetch-user,sec-fetch-mode"))
    started = time.monotonic()

    def one(ask: Spec, proxy: str = "", **more: Any) -> None:
        got = page.send(ask, proxy)
        record.add(setting, ask, got, after=round(time.monotonic() - started), **more)

    with futures.ThreadPoolExecutor(WORKERS) as workers, futures.ThreadPoolExecutor(EXITS) as far:

        def probe(part: str) -> None:
            jobs = []
            for way, link, header in sets:
                same = {"link": link, "heads": "own", "extra": header, "way": way, "part": part}
                for turn in range(3):
                    ask = spec("learning", honest, turn=turn, **same)
                    jobs.append(workers.submit(one, ask))
                    if tor:
                        proxy = proxy_of("tor", (turn + len(jobs)) % EXITS)
                        jobs.append(far.submit(one, ask, proxy, through="tor"))
            for job in jobs:
                job.result()

        probe("before")
        lessons = [
            spec(
                "learning", ways[way], link=link, heads="own", extra=header, way=way, part="lesson"
            )
            for way, link, header in sets
            if ways[way]
            for _ in range(lesson)
        ]
        random.shuffle(lessons)
        list(workers.map(one, lessons))
        for _ in range(looks):
            probe("after")
            time.sleep(pause)


def learned(page: Page, record: Record, tor: bool, setting: str) -> None:
    """The invented name once more, with every set of headers that an earlier run made up."""
    sets: Dict[Tuple[str, str, str, str], None] = {}
    for path in PUBLIC.glob("*.jsonl"):
        if path.stem != record.name:
            for row in rows(path):
                if row["block"] == "learning" and row["setting"] == setting:
                    sets[path.stem, row["way"], row["link"], row["extra"]] = None

    def one(ask: Spec, proxy: str = "", **more: Any) -> None:
        record.add(setting, ask, page.send(ask, proxy), **more)

    with futures.ThreadPoolExecutor(WORKERS) as workers, futures.ThreadPoolExecutor(EXITS) as far:
        jobs = []
        for turn in range(10):
            for (run_of, way, link, header), _ in sets.items():
                same = {"link": link, "heads": "own", "extra": header, "way": way}
                more = {"part": "later", "lesson": run_of, "turn": turn}
                ask = spec("learning", names.base.NAMED, **same, **more)
                jobs.append(workers.submit(one, ask))
                if tor:
                    jobs.append(far.submit(one, ask, proxy_of("tor", turn % EXITS), through="tor"))
        for job in jobs:
            job.result()


def check(page: Page) -> None:
    """Stop unless every kind of client sends the name it should, also when that is none."""
    server, url = names.base.echo_server()
    shapes = [x for x in own_cases.VERSIONS if not x.endswith("-h3")]
    for link in (*LINKS, *shapes):
        for name in (None, "my-app/1.0"):
            for heads in ("own", "first"):
                names.base.Echo.seen.clear()
                got = page.send(spec("check", name, link=link, heads=heads), "", url)
                sent = [v for k, v in names.base.Echo.seen[0] if k.lower() == "user-agent"]
                if got.get("status") != 200 or sent != ([name] if name else []):
                    sys.exit(f"{link} with {heads} headers sent the name {sent}, not {name}: {got}")
    server.shutdown()


def build() -> None:
    source = HERE / "clients" / "fetch.go"
    if not GO.exists() or GO.stat().st_mtime < source.stat().st_mtime:
        GO.parent.mkdir(exist_ok=True)
        subprocess.run(["go", "build", "-o", str(GO), str(source)], check=True)
    if not shutil.which("node") or not shutil.which("curl.exe"):
        sys.exit("node and curl.exe are needed for two of the connections")


def opened() -> own_site.Zone:
    known = own_site.secrets()
    zone = own_site.Zone(known["CF_ZONE_ID"], known["CF_API_TOKEN"])
    if own_site.BEFORE.exists():
        sys.exit("a run was cut short: `own_site.py restore` first")
    own_site.BEFORE.write_text(json.dumps(zone.read()), encoding="utf-8")
    return zone


def switches() -> None:
    zone = opened()
    before = zone.read()
    try:
        for setting, change in SETTINGS.items():
            try:
                zone.write({**OFF, **change})
                now = zone.read()
                print(f"{setting}: ok", {k: v for k, v in now.items() if v != OFF[k]})
            except RuntimeError as exc:
                print(f"{setting}: {exc}")
    finally:
        own_site.restore(zone)
    print("the same as before:", zone.read() == before)


def run(
    route: str, through_tor: bool, only: Tuple[str, ...], under: Tuple[str, ...] = tuple(SETTINGS)
) -> None:
    if set(under) - set(SETTINGS):
        sys.exit(f"no such setting: {', '.join(set(under) - set(SETTINGS))}")
    if own_cases.missing():
        sys.exit("`lists` first: the public lists of names are missing")
    page = Page(own_site.secrets()["OWN_SITE"])
    build()
    check(page)
    routes = [route]
    if through_tor:
        import pool

        blocked = pool.ready() if not pool.auth_required() else "the tor-pool wants a login"
        if blocked:
            sys.exit(blocked)
        routes.append("tor")
    # All of it before the first request: a run takes long, and the lists are files.
    plans = {(setting, where): plan(setting, only, where) for setting in under for where in routes}
    zone = opened()
    records = {where: Record(where) for where in routes}
    try:
        for setting, change in SETTINGS.items():
            if setting not in under:
                continue
            if not plans[setting, route] and not (
                set(only) & {"order", "burst", "mixing", "learning", "learned", "long lesson"}
            ):
                continue
            try:
                zone.write({**OFF, **change})
            except RuntimeError as exc:
                print(f"{setting}: not measured, {exc}")
                continue
            for record in records.values():
                record.note(setting=setting, zone=zone.read())
            with futures.ThreadPoolExecutor(len(routes)) as workers:
                waits = [workers.submit(settle, page, records[x], x, setting) for x in routes]
                for wait in waits:
                    wait.result()

            def one(where: str, setting: str = setting) -> None:
                record = records[where]
                ask_all(page, record, where, setting, plans[setting, where])
                for long, block in enumerate(("learning", "long lesson")):
                    if block in only and where != "tor":
                        learning(page, record, through_tor, setting, bool(long))
                if "learned" in only and where != "tor":
                    learned(page, record, through_tor, setting)
                if "mixing" in only or (setting == "content bots" and not only):
                    mixing(page, record, where, setting)
                if setting in ("nothing", "browser integrity check", "bot fight mode"):
                    if not only or "order" in only:
                        orders(page, record, where, setting)
                    if where != "tor" and (not only or "burst" in only):
                        burst(page, record, where, setting)

            with futures.ThreadPoolExecutor(len(routes)) as workers:
                for job in [workers.submit(one, where) for where in routes]:
                    job.result()
            for where, record in records.items():
                record.flush()
                done = {k[1:3]: 0 for k in record.kinds if k[0] == setting}
                for kind, count in record.kinds.items():
                    if kind[0] == setting:
                        done[kind[1:3]] += count
                shown = ", ".join(f"{o} {s}: {c}" for (o, s), c in sorted(done.items(), key=str))
                passed = time.monotonic() - record.started
                print(f"{setting} | {record.name} | {shown} | {passed:.0f}s", flush=True)
    finally:
        own_site.restore(zone)


def rows(path: pathlib.Path) -> List[Dict[str, Any]]:
    base = spec("", None)
    del base["block"], base["name"]
    lines = path.read_text(encoding="utf-8").splitlines()
    return [{**base, **json.loads(line)} for line in lines]


def report() -> None:
    """What each run holds, whether answers were steady, and what each setting turned away."""
    for path in sorted(PUBLIC.glob("*.jsonl")):
        data = rows(path)
        print(f"\n{path.stem}: {len(data)} requests")
        cells: Dict[Tuple[Any, ...], List[str]] = collections.defaultdict(list)
        for row in data:
            if row["block"] not in (
                "settling",
                "sentinel",
                "outage",
                "order",
                "burst",
                "after burst",
            ):
                key = ("setting", "block", "name", "link", "heads", "method", "path", "scheme")
                cells[(*(row.get(k) for k in key), row.get("change"))].append(row["outcome"])
        mixed = {k: v for k, v in cells.items() if len({x for x in v if x != "silent"}) > 1}
        silent = sum(row["outcome"] == "silent" for row in data)
        print(f"  {len(cells)} cases, {len(mixed)} with different answers, {silent} without answer")
        for setting in dict.fromkeys(row["setting"] for row in data):
            of = [row for row in data if row["setting"] == setting]
            blocks = dict.fromkeys(row["block"] for row in of)
            for block in sorted(blocks):
                got = collections.Counter(row["outcome"] for row in of if row["block"] == block)
                print(f"  {setting:24}{block:12}", dict(got))


def main() -> None:
    args = sys.argv[1:]
    if args == ["switches"]:
        switches()
    elif args == ["report"]:
        report()
    elif args == ["lists"]:
        own_cases.download()
    elif args[:1] == ["run"] and len(args) > 1 and args[1] in ("datacentre", "home"):
        only = tuple(args[args.index("only") + 1].split(",")) if "only" in args else ()
        under = args[args.index("under") + 1].split(",") if "under" in args else list(SETTINGS)
        run(args[1], "tor" in args[2:], only, tuple(under))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
