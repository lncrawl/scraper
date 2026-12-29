"""The second round of cases for own_matrix.py: what the answers of the first round asked for.

    profiles     every browser profile of curl_cffi, because some connections were turned away
                 whatever their name was
    versions     the same client with another HTTP or TLS version, to see which part of it counts
    parts        a refused name cut off letter by letter from both ends, in other capitals, and in
                 the middle of another name, to see which text is looked for and where
    files        77 endings and some odd paths, because a few paths were left open
    browsers     every Chrome and Firefox version as a name, because one of them was turned away
                 with its own name and served with others
    odd headers  headers that the filter Bad Behavior refused
    old list     the names that any version of Bad Behavior refused, because the first dozen names
                 that Browser Integrity Check refused were all among them
    catalogue    one name of every crawler in a public list

The two lists are other people's work and are not kept here. `own_matrix.py lists` downloads
them to livetest/state/lists, which git ignores.
"""

from __future__ import annotations

import json
import pathlib
import re
import typing
from typing import Any, Dict, List, Optional, Tuple

import requests
from curl_cffi.requests.impersonate import BrowserTypeLiteral

Spec = Dict[str, Any]
LISTS = pathlib.Path(__file__).parent / "state" / "lists"
SOURCES = {
    "crawlers.json": "https://raw.githubusercontent.com/monperrus/crawler-user-agents/master/"
    "crawler-user-agents.json",
}
VERSIONS_OF = "https://plugins.svn.wordpress.org/bad-behavior/tags/"
CHECK, FIGHT, AI, CONTENT = (
    "browser integrity check",
    "bot fight mode",
    "block ai bots",
    "content bots",
)
PYTHON, HONEST = "python-requests/2.34.2", "my-app/1.0"
SYSTEM = "Macintosh; Intel Mac OS X 10_15_7"
CHROME = (
    f"Mozilla/5.0 ({SYSTEM}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
)
# A name that each setting refuses, so that a path or a header that is let through stands out.
REFUSED = {CHECK: "Python-urllib/3.14", FIGHT: PYTHON, AI: "GPTBot/1.3", CONTENT: PYTHON}

# Names without a number stand for the newest of a kind, and `safari15_3` for `safari153`.
PROFILES = tuple(
    name
    for name in typing.get_args(BrowserTypeLiteral)
    if re.search(r"\d", name) and not re.match(r"safari\d\d_\d", name)
)
VERSIONS = (
    "requests-tls12",
    "requests-ciphers",
    "node-tls12",
    "go-h1",
    "chrome154-h1",
    "chrome154-h3",
    "firefox160-h1",
    "edge101-h1",
)

AI_NAMES = (
    "GPTBot/1.3",
    "OAI-SearchBot/1.3",
    "ChatGPT-User/1.0",
    "ClaudeBot/1.0",
    "Claude-User/1.0",
    "Claude-SearchBot/1.0",
    "PerplexityBot/1.0",
    "Perplexity-User/1.0",
    "CCBot/2.0",
    "Bytespider",
    "Amazonbot/0.1",
    "meta-externalagent/1.1",
    "Applebot/0.1",
    "cohere-ai",
    "Diffbot/0.1",
)
WHOLE = {
    CHECK: (
        "Java/1.8.0_441",
        "libwww-perl/6.81",
        "Python-urllib/3.14",
        "PycURL/7.45.6",
        "lwp-trivial/1.41",
        "LWP::Simple/6.81",
        "sqlmap/1.9.11",
        "Nikto/2.5.0",
        "User-Agent: my-app/1.0",
    ),
    FIGHT: (
        PYTHON,
        "Python-urllib/3.14",
        "python-urllib3/2.8.1",
        "python-httpx/0.28.1",
        "Python/3.14 aiohttp/3.13.2",
        "Scrapy/2.13.4",
        "curl/8.17.0",
        "PycURL/7.45.6",
        "Wget/1.25.0",
        "Go-http-client/2.0",
        "go-resty/2.16.5",
        "Java/21.0.5",
        "Java-http-client/21.0.5",
        "Apache-HttpClient/5.4 (Java/21)",
        "node",
        "Node.js/26",
        "undici",
        "node-fetch/1.0",
        "axios/1.13.2",
        "got (https://github.com/sindresorhus/got)",
        "GuzzleHttp/7",
        "libwww-perl/6.81",
        "reqwest/0.12.24",
        "RestSharp/112.1.0.0",
        "WindowsPowerShell/5.1.19041.6456",
        "HeadlessChrome/154.0.0.0",
        "PhantomJS/2.1.1",
        "headless",
        "my-crawler/1.0",
        "Mozilla/5.0",
        "User-Agent: my-app/1.0",
        "Googlebot/2.1",
        "bingbot/2.0",
        "YandexBot/3.0",
        "Baiduspider/2.0",
        "AhrefsBot/7.0",
        "SemrushBot/7~bl",
        "archive.org_bot",
        *AI_NAMES,
        CHROME,
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:160.0) Gecko/20100101 Firefox/160.0",
    ),
    AI: AI_NAMES,
    CONTENT: (PYTHON, HONEST, "GPTBot/1.3", CHROME),
}

ENDINGS = (
    "css js mjs map json xml txt html htm php asp aspx jsp cgi png jpg jpeg gif webp avif svg ico"
    " bmp tif tiff woff woff2 ttf otf eot mp3 mp4 webm ogg wav flac mkv avi pdf doc docx xls xlsx"
    " ppt pptx csv epub mobi zip rar 7z gz tar bz2 zst apk dmg exe iso jar bin wasm webmanifest"
    " svgz class pict ps pls eps ejs swf torrent midi mid m3u8 m4a ts"
).split()
ODD_PATHS = (
    "style.css?x=1",
    "?x=style.css",
    "STYLE.CSS",
    "a/b/c/style.css",
    "style.css/more",
    "style.css.html",
    "style.css;x",
    ".css",
    "css",
    "assets/",
    "robots.txt?x=1",
    "a/robots.txt",
    "ROBOTS.TXT",
    "a/favicon.ico",
    "favicon.png",
    "humans.txt",
    "ads.txt",
    "llms.txt",
    "security.txt",
    ".well-known/",
    ".well-known/anything",
    ".well-known/acme-challenge/x",
    "sitemap_index.xml",
    "rss",
    "wp-json/wp/v2/posts",
    "cdn-cgi/trace",
)
# Not tried: the addresses that Bad Behavior refused, because they are attacks on a database.
ODD_HEADERS: Dict[str, Dict[str, Optional[str]]] = {
    "range from zero": {"Range": "bytes=0-"},
    "content range": {"Content-Range": "bytes 0-1/2"},
    "referrer without a scheme": {"referer": "/index.html"},
    "empty referrer": {"referer": ""},
    "referrer of another scheme": {"referer": "http://example.org/"},
    "old cookie version": {"Cookie": "$Version=0; a=1"},
    "keep alive and close": {"Connection": "Keep-Alive, Close"},
    "close twice": {"Connection": "close, close"},
    "te without connection": {"TE": "deflate"},
    "proxy connection": {"Proxy-Connection": "Keep-Alive"},
    "open proxy": {"Via": "1.0 PCNETSERVER"},
    "lower-case via": {"via": "1.1 example"},
    "pragma alone": {"Pragma": "no-cache"},
    "made-up header": {"X-Aaaaaaaaaa": "1"},
    "http client in another header": {"X-Client": PYTHON},
}
# One thing more than a library sends by itself. Leaving out any one of the headers of a click
# changed nothing under "content bots", and leaving out all of them did.
ADDED: Dict[str, Dict[str, Optional[str]]] = {
    "add referrer": {"referer": "https://example.org/"},
    "add fetch site": {"sec-fetch-site": "same-origin"},
    "add fetch mode": {"sec-fetch-mode": "navigate"},
    "add fetch dest": {"sec-fetch-dest": "document"},
    "add fetch user": {"sec-fetch-user": "?1"},
    "add upgrade": {"upgrade-insecure-requests": "1"},
    "add language": {"Accept-Language": "en-US,en;q=0.9"},
    "add browser accept": {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    },
    "add cookie": {"Cookie": "session=1"},
    "add invented header": {"X-Example": "1"},
}
# The library's own headers again, with other values, one less, or in another shape.
FORMS: Dict[str, Dict[str, Optional[str]]] = {
    "other accept value": {"Accept": "text/plain"},
    "other encoding value": {"Accept-Encoding": "gzip"},
    "other name value": {"User-Agent": "qzx-tool/3.2"},
    "drop accept": {"Accept": None},
    "drop accept-encoding": {"Accept-Encoding": None},
    "add connection": {"Connection": "keep-alive"},
    "add empty header": {"X-Example": ""},
    "add two invented headers": {"X-Example": "1", "X-Other": "1"},
    "other order": {},
    "lower case": {},
}


def spec(block: str, name: Optional[str], **more: Any) -> Spec:
    base = {"link": "requests", "heads": "first", "method": "GET", "path": "", "scheme": "https"}
    return {"block": block, "name": name, **base, **more}


def download() -> None:
    (LISTS / "bad-behavior").mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers["User-Agent"] = "research-script/1.0"
    for name, url in SOURCES.items():
        reply = session.get(url, timeout=30)
        reply.raise_for_status()
        (LISTS / name).write_bytes(reply.content)
        print(f"{name}: {len(reply.content)} bytes")
    for tag in re.findall(r'href="(\d[\w.]*)/"', session.get(VERSIONS_OF, timeout=30).text):
        reply = session.get(f"{VERSIONS_OF}{tag}/bad-behavior/blacklist.inc.php", timeout=30)
        if reply.ok:  # the versions before 2.0.11 have no such file
            (LISTS / "bad-behavior" / f"{tag}.txt").write_bytes(reply.content)
    print(f"Bad Behavior: {len(history())} versions")


def missing() -> List[str]:
    out = [name for name in SOURCES if not (LISTS / name).exists()]
    return out + ([] if (LISTS / "bad-behavior").exists() else ["bad-behavior"])


def sendable(name: str) -> bool:
    return bool(name) and name == name.strip() and name.isascii() and name.isprintable()


def catalogue() -> List[str]:
    """One full name of every crawler, or what it is known by if the list has no full one."""
    known = json.loads((LISTS / "crawlers.json").read_text(encoding="utf-8"))
    out = []
    for row in known:
        plain = re.sub(r"\\(.)", r"\1", row["pattern"])
        whole = [x.strip() for x in row.get("instances", []) if sendable(x.strip())]
        if whole:
            out.append(whole[0])
        elif sendable(plain) and not re.search(r"[\[\]()^$|*+?]", row["pattern"]):
            out.append(plain)
    return list(dict.fromkeys(out))


def strings(text: str, key: str) -> List[str]:
    """The strings of one PHP array, without those that are commented out."""
    body = re.search(rf"\${key} = array\((.*?)^\s*\);", text, re.S | re.M)
    lines = body[1].splitlines() if body else []
    found = [re.match(r'\s*"((?:[^"\\]|\\.)*)"', line) for line in lines]
    return [x[1] for x in found if x]


def plain(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"r": "\r", "n": "\n"}.get(m[1], m[1]), text)


class Filter(typing.NamedTuple):
    """The names that one version of Bad Behavior refused. Its other checks are left out."""

    start: List[str]
    anywhere: List[str]
    patterns: List[typing.Pattern[str]]

    def refuses(self, name: str) -> bool:
        return (
            any(name.startswith(x) for x in self.start)
            or any(x in name for x in self.anywhere)
            or any(x.search(name) for x in self.patterns)
        )


def history() -> Dict[str, Filter]:
    """Every version of the list, oldest first."""
    out = {}
    paths = (LISTS / "bad-behavior").glob("*.txt")
    for path in sorted(paths, key=lambda p: [int(x) for x in p.stem.split(".")]):
        text = path.read_text(encoding="utf-8", errors="replace")
        written = (re.match(r"/(.*)/(i?)$", x) for x in strings(text, "bb2_spambots_regex"))
        out[path.stem] = Filter(
            [plain(x) for x in strings(text, "bb2_spambots_0")],
            [plain(x) for x in strings(text, "bb2_spambots")],
            [re.compile(x[1], re.I if x[2] else 0) for x in written if x],
        )
    return out


def old_list() -> Dict[str, List[str]]:
    """What any version looked for: at the start of a name, and anywhere in it."""
    out: Dict[str, Dict[str, None]] = {"start": {}, "anywhere": {}}
    for version in reversed(list(history().values())):
        out["start"].update(dict.fromkeys(version.start))
        out["anywhere"].update(dict.fromkeys(version.anywhere))
    return {where: list(words) for where, words in out.items()}


def browsers() -> List[Spec]:
    """Versions as names, on Python's connection and on that of the newest Chrome."""
    names = [CHROME.replace("Chrome/154.", f"Chrome/{v}.") for v in range(40, 171)]
    names += [
        f"Mozilla/5.0 ({SYSTEM}; rv:{v}.0) Gecko/20100101 Firefox/{v}.0" for v in range(40, 171)
    ]
    return [
        spec("browsers", name, link=link) for name in names for link in ("requests", "chrome154")
    ]


def header_sets() -> List[Spec]:
    """A library's own headers, the same with one more, and those of a click."""
    out = []
    for name in (HONEST, CHROME):
        for link in ("requests", "go", "curl.exe", "chrome154"):
            out += [spec("header sets", name, link=link, heads=x) for x in ("own", "first")]
            out += [
                spec("header sets", name, link=link, heads="own", change=added) for added in ADDED
            ]
    return out


def header_forms() -> List[Spec]:
    return [
        spec("header forms", HONEST, link=link, heads="own", change=form)
        for link in ("requests", "go", "urllib")
        for form in ("", *FORMS)
    ]


def listed(ask: Dict[str, List[str]]) -> List[Spec]:
    """Each string where the filter looked for it, where it did not, and in small letters."""
    out = []
    for where, words in ask.items():
        for word in words:
            forms = {
                "alone": word,
                "with a version": f"{word.rstrip('/ ')}/3.2",
                "first": f"{word}3.2 my-app/1.0",
                "last": f"my-app/1.0 {word}",
                "in brackets": f"Mozilla/5.0 (compatible; {word}3.2)",
                "small letters": word.lower(),
            }
            for form, name in forms.items():
                if sendable(name.strip()):
                    more = {"word": word, "where": where, "form": form}
                    out.append(spec("old list", name.strip(), **more))
    patterns = ("ABCDEFGHIJ", "bcdfghjk", "MSIE 5.0", "MSIE 7.0; Windows XP")
    return out + [spec("old list", x, word=x, where="pattern", form="alone") for x in patterns]


def parts(whole_names: Tuple[str, ...]) -> List[Spec]:
    out: Dict[str, Dict[str, str]] = {}
    for whole in whole_names:
        forms = {
            "whole": whole,
            "lower": whole.lower(),
            "upper": whole.upper(),
            "swapped": whole.swapcase(),
            "first of two": f"{whole} my-app/1.0",
            "last of two": f"my-app/1.0 {whole}",
            "in brackets": f"my-app/1.0 ({whole})",
            "in a word": f"x{whole}x",
            "after a browser": f"{CHROME} {whole}",
        }
        for way, name in forms.items():
            out.setdefault(name, {"whole": whole, "way": way})
        for size in range(1, len(whole)):
            out.setdefault(whole[:size].strip(), {"whole": whole, "way": "start"})
            out.setdefault(whole[-size:].strip(), {"whole": whole, "way": "end"})
    return [spec("parts", name, **how) for name, how in out.items() if sendable(name)]


def files(name: str) -> List[Spec]:
    paths = [spec("files", name, path=path) for path in ODD_PATHS]
    paths += [spec("files", name, path=f"file.{ending}") for ending in ENDINGS]
    return paths + [spec("files", name, path="style.css", method=m) for m in ("HEAD", "POST")]


def plan(setting: str, route: str) -> List[Tuple[Spec, int]]:
    """The second round under *setting*, with how often each is asked."""
    sets = [*header_sets(), *header_forms()] if setting in (FIGHT, CONTENT) else []
    thrice = [(x, 3) for x in sets]
    if route == "tor":  # an exit is slow, and little else is worth the wait
        return [(x, 1) for x in listed(old_list())] if setting == CHECK else thrice
    out: List[Tuple[Spec, int]] = thrice
    known = setting in (CHECK, FIGHT, AI, CONTENT)
    turns = 2 if setting == FIGHT else 1
    by_name = setting in ("nothing", CHECK, FIGHT, AI, CONTENT)
    by_name = by_name or (setting.startswith("ai ") and route == "datacentre")
    if setting in ("nothing", CHECK, FIGHT, CONTENT):
        for link in PROFILES:
            out.append((spec("profiles", "its own", link=link, heads="profile"), turns))
            out.append((spec("profiles", HONEST, link=link), turns))
            if setting != "nothing":
                out.append((spec("profiles", CHROME, link=link, heads="chrome"), turns))
        for link in VERSIONS:
            for name in (HONEST, PYTHON, CHROME):
                out.append((spec("versions", name, link=link), 2))
    # Where the address alone decides, cutting names says nothing new on another route.
    if known and (route == "datacentre" or setting == CHECK):
        out += [(x, 1) for x in parts(WHOLE[setting])]
    if known or setting == "under attack mode":
        out += [(x, 1) for x in files(REFUSED.get(setting, HONEST))]
    if setting in (CHECK, FIGHT):
        for name in (HONEST, CHROME):
            out += [(spec("odd headers", name, change=x), 2) for x in ODD_HEADERS]
        out += [(x, 1) for x in browsers()]
    if setting in ("nothing", CHECK, FIGHT):
        out += [(x, 1) for x in listed(old_list())]
    if by_name:
        out += [(spec("catalogue", name), 1) for name in catalogue()]
    return out
