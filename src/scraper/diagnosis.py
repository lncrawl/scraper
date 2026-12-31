"""Turning a response into a statement about which layer is binding.

A status code alone is not a diagnosis. The same ``403`` can mean the address is
blocklisted, the transport profile is wrong, or a challenge is being served with
an error status; the remedies for those are unrelated, and two of the three are
made *worse* by the usual reflex of rotating the proxy. So the pipeline never
reacts to a status code directly. It reacts to a :class:`Diagnosis`.

Two cases here matter more than the rest, because a scraper that misreads them
degrades silently rather than loudly:

- **A ``200`` can be a challenge.** The interstitial is a normal page with normal
  status. Parsed as content it yields a successful-looking scrape of nothing.
- **A ``429`` is not a bad exit.** It says the address works and is being asked
  for too much. Treated as a block it retires a working exit, and the
  replacement is throttled just the same — the pacing was the problem.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Dict, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from .layers import Layer, Trait, is_impassable, trait

# Body markers, matched case-insensitively against a bounded prefix of the page.
#
# The `/h/` is load-bearing and was measured, not guessed. Cloudflare injects a
# JavaScript-Detections script from `/cdn-cgi/challenge-platform/scripts/jsd/…` into
# ordinary successful pages, so the bare prefix fires on content: across a sample of
# real hosts it appeared on 9 of 10 pages that were served normally. The `/h/`
# orchestrate path belongs to an actual interstitial and appeared on none of them.
#
# Getting this wrong is expensive in the direction that matters least visibly: a page
# that arrived fine is reported as a challenge, so the caller pays for a browser launch
# it did not need, or gives up on a page it already had.
#
# Anubis is matched on the challenge it writes into the page as JSON. Its title is no use
# for that: it is translated into the visitor's language, and an article about Anubis can
# have the same one. The opening brace is load-bearing. Anubis builds its refusals from the
# same template with `null` there, and no browser gets past a refusal. Markup quoted in an
# article has its `<` escaped, so it does not match either.
_ANUBIS_CHALLENGE = '<script id="anubis_challenge" type="application/json">{'

# StackProtect is matched on the script element its check page is built around, for the same
# reason: the title is "Security Verification", which any page can have. It sends the check
# with a 401, so without this it is taken for a login and nothing is tried.
_STACKPROTECT_CHALLENGE = '<script id="sp_challenge_script"'
_STACKPROTECT_HEADER = "x-stackprotect-id"

# Visit Blocker is matched on the field that carries its check. Found live: the page is 39 KB,
# which is more than an interstitial is taken to have, so "Just a moment..." in its title did
# not count. It comes with a 503, and was read as an outage and asked for again.
_VISIT_BLOCKER_CHALLENGE = 'name="vb_challenge"'
_CHALLENGE_MARKERS = (
    "__cf_chl_",
    "cf_chl_opt",
    "/cdn-cgi/challenge-platform/h/",
    _ANUBIS_CHALLENGE,
    _STACKPROTECT_CHALLENGE,
    _VISIT_BLOCKER_CHALLENGE,
)

# Cloudflare's token as a parameter in an address, plain or percent-encoded any number of
# times. While its check runs, the page's address carries `?__cf_chl_tk=...`, and whatever
# takes the address from the browser then keeps it. Found live: an advert on the page that
# opened after a pressed box held the address it was loaded from, token and all. The open
# page was read as the check, so the solve waited on it to its end and a render refused it,
# on about one visit in three. A challenge page has the same parameter and is told by the
# other marks, which are in every one of them.
_CHL_TOKEN = _CHALLENGE_MARKERS[0]
_CHL_TOKEN_PARAM = re.compile(
    r"(?:[?&]|&amp;|%(?:25)*(?:3f|26))__cf_chl_[a-z_]*tk[a-z_]*(?:=|%(?:25)*3d)"
)

# The interstitial's own visible copy, held apart from the markers above because unlike
# them it is ordinary English and content can contain it. Found live: a novel chapter
# whose prose ran "wait just a moment longer" was diagnosed as a challenge, so the
# retrieval re-solved and re-fetched the page it already had until the attempt budget was
# gone — five browser launches and a dropped chapter, reproducibly, for every chapter
# unlucky enough to contain the phrase. The rest of the book downloaded fine, which is
# what made it read as an intermittent browser fault.
#
# So this copy counts only where an interstitial puts it and content does not: in the
# <title>, and only of a document small enough to have no page on it. The title alone is
# not enough on this corpus — a novel site puts the chapter title in <title>, so a
# chapter actually called "Just a Moment" would match.
_CHALLENGE_COPY = (
    "checking your browser",
    "just a moment",
    "enable javascript and cookies to continue",
)


def _title(peek: str) -> str:
    """The text of the first ``<title>`` in *peek*, which is expected already lowered.

    Three plain searches, where this used to be one regular expression. That one
    started over at every ``<title>`` that was never closed and read to the end of the
    document each time, so a page of nothing but opening tags took most of a second per
    diagnosis: a cost a site could set, on a function a solve calls four times a second.
    """
    start = peek.find("<title")
    opened = peek.find(">", start) if start >= 0 else -1
    closed = peek.find("</title>", opened) if opened >= 0 else -1
    return peek[opened + 1 : closed] if closed >= 0 else ""


_INTERSTITIAL_BYTES = 32 * 1024
"""How big a document may be and still be an interstitial.

A bound rather than a measurement: a challenge page is a standalone document with no site
content on it — a few kilobytes plus an inline script — and this leaves it several times
that much room while staying well under any real page carrying a chapter of a novel.
"""
_TURNSTILE_MARKERS = (
    "challenges.cloudflare.com/turnstile",
    "cf-turnstile",
)
_ACCESS_MARKERS = (
    "cloudflareaccess.com",
    "cf-access-domain",
)

# Cloudflare surfaces its own code in the page body of a block page.
_ERROR_CODE = re.compile(r"error\D{0,12}(\d{4})", re.IGNORECASE)

# Which layer each Cloudflare block code implicates. The distinction that earns its
# keep is 1010 against the address codes: it is a ban on the browser's signature, and
# the check Cloudflare names for it is Browser Integrity Check, which reads the request
# headers and objects to a missing or non-standard User-Agent. Its pages mention neither
# automation nor a script, so this is not layer 7. Nor is it layer 11, much as that sounds
# like it: a better address is worth trying there, and it does nothing for a header.
_CF_CODES: Dict[int, Layer] = {
    1005: Layer.IP_REPUTATION,
    1006: Layer.IP_REPUTATION,
    1007: Layer.IP_REPUTATION,
    1008: Layer.IP_REPUTATION,
    1009: Layer.IP_REPUTATION,
    1010: Layer.HEADER_ORDER,
    1012: Layer.IP_REPUTATION,
    1015: Layer.BEHAVIOURAL,
    1020: Layer.IP_REPUTATION,
}

# The page Cloudflare shows for a block that has no code: "Sorry, you have been blocked".
# The first is the heading as the markup names it, which holds where the words are
# translated. Its title, "Attention Required!", is no use: an old captcha page has it too.
_CF_BLOCK_PAGE = ('data-translate="block_headline"', "sorry, you have been blocked")

# Codes that are not about the visitor at all. The zone or its origin is
# misconfigured, or the request never reached a policy decision — so there is no layer
# to attribute and nothing a stronger tier or a new address would change. Read as a
# block, each of these retires a healthy exit and writes a verdict to the origin's
# profile that outlives the misconfiguration behind it.
_CF_ZONE_CODES: Dict[int, str] = {
    1000: "the zone's DNS points at a prohibited address",
    1001: "the zone's DNS did not resolve",
    1002: "the zone's DNS points at a restricted address",
    1003: "direct access by IP address is not allowed",
    1004: "the host is not configured to serve web traffic",
    1013: "the Host header and the TLS SNI name disagree",
    1016: "the origin's DNS did not resolve",
    1018: "the zone could not be found",
    1023: "the zone could not be found",
}

# The operator's own edge code failing, which is the only honest signal for layer 15
# there is: everything else that reaches it does so by elimination. A crash is not a
# refusal, so this retries rather than escalating — no browser and no address changes
# the outcome of a script that threw.
_CF_WORKER_CODES: Dict[int, str] = {
    1101: "the site's edge code threw an exception",
    1102: "the site's edge code exceeded its resource limits",
}

# User-Agent tokens that declare a crawler. The blocker that reads them acts on
# the declaration alone, so a 403 while presenting one of these is a diagnosis
# about the User-Agent and nothing else.
_DECLARED_CRAWLERS = (
    "gptbot",
    "ccbot",
    "claudebot",
    "anthropic-ai",
    "google-extended",
    "perplexitybot",
    "bytespider",
    "amazonbot",
    "applebot-extended",
    "meta-externalagent",
)


class _Vendor(NamedTuple):
    """One mitigation product, and what a refusal from it means.

    Args:
        layer: What to attribute a refusal to, or ``None`` when the product is an
            *edge* rather than a verdict. A CloudFront or Fastly header is on every
            response including successful ones, so its presence says who answered and
            nothing about why — reading it as a detection layer would attribute an
            operator's own rule to a bot check.
        values: ``(header, substring)`` pairs. Matched on the value because several
            products announce themselves in a shared header rather than their own.
        cookies: Fragments of a cookie name, matched against ``set-cookie``.
        challenge: Markers that mean this product is *serving* an interstitial rather
            than having refused. These are the expensive ones to miss: they arrive with
            a 200, so a caller parses a captcha page and records a successful scrape.
        refusal: Markers of a page that turns the client away and arrives with a 200 as well.
            Not a challenge: there is nothing on it for a browser to pass.
        person: Markers of a check that wants something from a person. A product can have
            others that run by themselves, so these are not all of *challenge*.
        by_address: See :attr:`Diagnosis.by_address`.
    """

    name: str
    layer: Optional[Layer]
    headers: Tuple[str, ...] = ()
    values: Tuple[Tuple[str, str], ...] = ()
    cookies: Tuple[str, ...] = ()
    body: Tuple[str, ...] = ()
    challenge: Tuple[str, ...] = ()
    refusal: Tuple[str, ...] = ()
    person: Tuple[str, ...] = ()
    by_address: bool = False


# Ordered most specific first: a dedicated bot manager's own header beats a CDN header
# that is present on every response the same site serves.
#
# Two layers do the work here. A product whose verdict is a per-session model over the
# whole request is layer 14, whose stance is *delegate* — not defeatism, but the honest
# reading: no header profile changes it, and where a browser would help, the challenge
# markers below route there first and the planner promotes on recurrence. A WAF or an
# edge acting on coarser rules is layer 12, whose stance is *satisfy*, so the ladder
# still tries the tier that supplies a better profile.
_VENDORS: Tuple[_Vendor, ...] = (
    # First, because this is in the page and not in a header: whatever else is in front of
    # the site, Anubis wrote this one. Its challenge is in _CHALLENGE_MARKERS, where the
    # solvers look as well. Its cookies can be renamed by the operator, so none is listed.
    #
    # Its refusal is told by the picture on it, because the words are translated. The empty
    # challenge would not do: Anubis has pages with one that turn nobody away.
    _Vendor(
        "Anubis",
        Layer.SUPER_BOT_FIGHT,
        body=('<script id="anubis_version"',),
        refusal=("/x/cmd/anubis/static/img/reject.webp",),
    ),
    # A script that a site runs on its own server. Its page shows a picture, and asks for the
    # one among twelve that looks like it.
    _Vendor(
        "Visit Blocker",
        Layer.SUPER_BOT_FIGHT,
        body=(_VISIT_BLOCKER_CHALLENGE,),
        challenge=(_VISIT_BLOCKER_CHALLENGE,),
        person=('name="vb_custom_captcha_id"',),
    ),
    # A visitor who passes gets no cookie for it. Their address is let in for 48 hours, by every
    # site of the hosting company: https://docs.20i.com/web-hosting/what-is-stackprotect
    _Vendor(
        "StackProtect",
        Layer.SUPER_BOT_FIGHT,
        headers=(_STACKPROTECT_HEADER,),
        cookies=("__host-stackprotect_",),
        body=(_STACKPROTECT_CHALLENGE,),
        by_address=True,
    ),
    _Vendor(
        "DataDome",
        Layer.BOT_MANAGEMENT,
        headers=("x-datadome", "x-datadome-cid"),
        cookies=("datadome",),
        # Its captcha names the product nowhere but in this host.
        body=("datadome", "captcha-delivery.com"),
        challenge=("geo.captcha-delivery.com", "captcha-delivery.com"),
        # Not the host alone: its device check is served from there too, and runs by itself.
        person=("captcha-delivery.com/captcha/",),
    ),
    _Vendor(
        "Kasada",
        Layer.BOT_MANAGEMENT,
        headers=("x-kpsdk-ct", "x-kpsdk-cd", "x-kpsdk-r", "x-kpsdk-v"),
        body=("kpsdk",),
    ),
    _Vendor(
        "PerimeterX",
        Layer.BOT_MANAGEMENT,
        headers=("x-px-authorization", "x-px-block"),
        cookies=("_px", "_pxhd", "_pxvid"),
        body=("perimeterx", "px-captcha"),
        challenge=("px-captcha", "press &amp; hold", "press & hold"),
        person=("px-captcha", "press &amp; hold", "press & hold"),
    ),
    _Vendor(
        "Akamai Bot Manager",
        Layer.BOT_MANAGEMENT,
        headers=("akamai-grn", "x-akamai-transformed"),
        values=(("server", "akamaighost"),),
        cookies=("_abck", "ak_bmsc", "bm_sz", "bm_sv"),
    ),
    _Vendor(
        "Imperva",
        Layer.BOT_MANAGEMENT,
        headers=("x-iinfo",),
        values=(("x-cdn", "incapsula"),),
        cookies=("visid_incap_", "incap_ses_", "nlbi_"),
        body=("_incapsula_resource", "pardon our interruption"),
        challenge=("_incapsula_resource",),
    ),
    _Vendor(
        "DDoS-Guard",
        Layer.SUPER_BOT_FIGHT,
        values=(("server", "ddos-guard"),),
        cookies=("__ddg1_", "__ddg2_", "__ddg5_", "__ddgid_"),
        body=("ddos-guard",),
        challenge=("/.well-known/ddos-guard/id/", "ddos-guard.net/link/"),
    ),
    _Vendor(
        "Sucuri",
        Layer.SUPER_BOT_FIGHT,
        headers=("x-sucuri-id", "x-sucuri-cache"),
        values=(("server", "sucuri"),),
        body=("sucuri website firewall", "sucuri_cloudproxy"),
        challenge=("sucuri_cloudproxy_js",),
    ),
    _Vendor(
        "AWS WAF",
        Layer.SUPER_BOT_FIGHT,
        headers=("x-amzn-waf-action",),
        cookies=("aws-waf-token",),
        body=("awswaf",),
        challenge=("awswaf.com/challenge", "awswaf.com/captcha"),
        person=("awswaf.com/captcha",),
    ),
    _Vendor(
        "F5 BIG-IP",
        Layer.SUPER_BOT_FIGHT,
        cookies=("bigipserver", "ts01"),
        body=("the requested url was rejected",),
    ),
    _Vendor(
        "CloudFront",
        None,
        headers=("x-amz-cf-id",),
        values=(("server", "cloudfront"),),
        body=("generated by cloudfront",),
    ),
    _Vendor(
        "Fastly",
        None,
        headers=("x-fastly-request-id",),
        values=(("server", "fastly"), ("x-served-by", "cache-")),
        body=("fastly error:",),
    ),
)

# A captcha widget, from whoever. Deliberately not a vendor of its own and deliberately
# not read on a 2xx: ordinary login and comment forms carry one of these, and treating
# that as an interstitial would launch a browser on content that had already arrived.
# On a refusal it is unambiguous — nobody serves a login form with a 403.
_CAPTCHAS = (
    ("hCaptcha", ("hcaptcha.com/1/api.js",)),
    (
        "reCAPTCHA",
        ("google.com/recaptcha/api.js", "www.google.com/recaptcha", "recaptcha/api2/anchor"),
    ),
)
_CAPTCHA_MARKERS = tuple(marker for _, markers in _CAPTCHAS for marker in markers)

_VENDOR_REFUSALS = frozenset({400, 405, 406, 409})
"""Non-403 statuses a mitigation product uses to refuse. 404 is deliberately absent: a
404 behind a bot manager is still the site's answer about a path."""

_BROWSER_ENGINES = ("gecko", "webkit", "chrome", "safari", "firefox", "edg", "trident")
"""Engine tokens a real browser's User-Agent carries alongside the ``Mozilla/5.0``
prefix. Every automation library that impersonates one copies these; the ones that do
not impersonate anything carry none of them."""

_BODY_PEEK = 64 * 1024
_BODY_TAIL = 16 * 1024


def _tail(body: str) -> str:
    """The end of a *body* that is longer than what is read of it, lowered. Empty for any other.

    Found live: a site had put its own fonts and pictures into Cloudflare's challenge page, 310 KB
    of them, and the script of the check came after all of it. Over HTTP a header says what the
    page is. A browser has no headers, so the page was read as the site's own refusal: the solve
    stopped looking after a few seconds, and the box that page asked for was never ticked.

    Only the marks of a challenge itself are looked for here. They are exact strings of a
    product, where the rest of what is read in a page is ordinary words.
    """
    text = body or ""
    return text[-_BODY_TAIL:].lower() if len(text) > _BODY_PEEK else ""


class Action(Enum):
    """What the pipeline should do next.

    ``ROTATE`` is deliberately the only action that discards identity, and the
    planner is allowed to veto it. Every other action preserves the identity
    bundle, because most remedies need it preserved to work at all.
    """

    ACCEPT = "accept"
    """The response is content. Nothing to do."""

    RETRY = "retry"
    """Transient. Same identity, same tier, same everything."""

    BACKOFF = "backoff"
    """Asked for too much. Slow down and keep the identity; it is not the problem."""

    SOLVE = "solve"
    """A challenge is being served. Needs a real browser once, then reuse."""

    ROTATE = "rotate"
    """This address is spent. A new one is the only thing that helps."""

    ESCALATE = "escalate"
    """The current tier cannot reach the binding layer. Try a stronger one."""

    REFUSE = "refuse"
    """No bypass exists. Stop."""

    FOLLOW = "follow"
    """The page is a redirect expressed in JavaScript. Fetch what it points at."""


_TURNS_AWAY = frozenset(
    {Action.BACKOFF, Action.RETRY, Action.ROTATE, Action.ESCALATE, Action.REFUSE}
)


@dataclass(frozen=True)
class Diagnosis:
    """What went wrong, expressed as a layer plus what to do about it."""

    action: Action
    layer: Optional[Layer] = None
    detail: str = ""
    retry_after: Optional[float] = None
    """Seconds the server asked for, when it said so. Never guessed."""
    location: str = ""
    """Where ``FOLLOW`` should go. Possibly relative; resolve against the request."""
    by_address: bool = False
    """With ``SOLVE``: passing lets the address in, and no cookie says so.

    The page is then open to every client on that address, so nothing about the site needs a
    browser until the check comes back."""
    wants_person: str = ""
    """The product whose check asks for what a browser cannot give by itself. With ``SOLVE``,
    or with the ``BACKOFF`` of a site that offers a captcha to whoever asked too much.

    A picture to pick, a slider to move, a button to hold down. Empty for a check that runs by
    itself or wants one click, which is all that Cloudflare's asks for. Some of these let a
    visitor through without asking, so it says where time and a click are unlikely to help,
    and not that they cannot."""

    @property
    def ok(self) -> bool:
        return self.action is Action.ACCEPT

    @property
    def refused(self) -> bool:
        """Whether the visitor was turned away, with nothing on the page that could be passed.

        Too many requests, a block, a login, a server that did not answer. Not a check, which
        can be passed, and not a redirect, which leads on. It is what a browser that was sent
        for a page can meet in its place."""
        return self.action in _TURNS_AWAY

    @property
    def trait(self) -> Optional[Trait]:
        """What the binding layer reads, or ``None`` for a clean response."""
        return None if self.layer is None else trait(self.layer)

    def __str__(self) -> str:
        head = self.action.value if self.layer is None else f"{self.action.value} ({self.layer})"
        return f"{head}: {self.detail}" if self.detail else head


def _has(body: str, markers: Tuple[str, ...]) -> str:
    for marker in markers:
        if marker in body:
            return marker
    return ""


def _challenge_mark(text: str) -> str:
    """The mark of a challenge in *text*, which is lowered already. See :data:`_CHL_TOKEN_PARAM`."""
    found = _has(text, _CHALLENGE_MARKERS)
    if found != _CHL_TOKEN:
        return found
    return _has(_CHL_TOKEN_PARAM.sub("", text), _CHALLENGE_MARKERS)


_JS_REDIRECT = re.compile(
    r"""window\.location(?:\.replace|\.assign|\.href\s*=|\s*=)\s*\(?\s*['"]([^'"\s]+)['"]""",
    re.IGNORECASE,
)
_DOC_END = re.compile(r"</html\s*>", re.IGNORECASE)
_MARKUP = re.compile(r"<(script|style|noscript)\b.*?</\1>|<[^>]+>", re.DOTALL | re.IGNORECASE)

_STUB_BYTES = 4_000
_STUB_TEXT = 400


def js_redirect(body: str) -> str:
    """Where a JavaScript-only redirect page points, or ``""``.

    A family of bot checks answers the first request with a few hundred bytes whose
    entire content is ``window.location.replace('…?token=…')``. It arrives as ``200``
    with no challenge marker and no Cloudflare header, so everything else here reads
    it as a normal page — and a caller then parses an empty document and records a
    successful scrape. On the source corpus this was 19% of hosts, which made it a
    larger hole than any layer this module knew about.

    The gate is that the document must be *entirely* this and nothing else, because
    ``window.location`` appears in plenty of real pages. Three conditions together:
    the closing tag is present, so the whole document has been seen and its length is
    known rather than guessed from a truncated prefix; the document is tiny; and it
    renders no text. A real page fails at least one.

    Worth doing without a browser precisely because the destination is *emitted* in
    the HTML. Running the script would produce the same URL that is already sitting
    there in plain text, so this is a layer that looks like it needs a JavaScript
    runtime and does not.
    """
    if not _DOC_END.search(body) or len(body) >= _STUB_BYTES:
        return ""
    found = _JS_REDIRECT.search(body)
    if not found:
        return ""
    text = " ".join(_MARKUP.sub(" ", body).split())
    if len(text) >= _STUB_TEXT:
        return ""
    # Read as the script would read it. Found live: a page wrote its destination as
    # `"\/\/host\/path\u003Fa\u003Db"`, and taken as it stood that was joined to the
    # address as a path of backslashes, three times over, until the hops ran out.
    destination = _unescaped(found.group(1))
    if not destination or any(char.isspace() or ord(char) < 32 for char in destination):
        return ""
    # A relative destination has no scheme and stays on the site. One that names a
    # scheme must name a web one: `file:` here would be read off this machine. Asked
    # after the escapes are gone, since `\x66ile:` names one as well.
    scheme = urlsplit(destination).scheme.lower()
    if scheme and scheme not in ("http", "https"):
        return ""
    return destination


_JS_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(.))", re.DOTALL)


def _unescaped(text: str) -> str:
    """*text* as JavaScript reads it between quotes: ``\\/`` is ``/``, ``\\u003F`` is ``?``."""

    def plain(found: re.Match[str]) -> str:
        code = found.group(1) or found.group(2)
        return chr(int(code, 16)) if code else found.group(3)

    return _JS_ESCAPE.sub(plain, text) if "\\" in text else text


_SETS_A_COOKIE = re.compile(r"document\.cookie\s*=")
_RELOADS = re.compile(
    r"location\.reload\s*\("
    r"|location(?:\.href)?\s*=\s*(?:window\.|document\.)?location\b"
    r"|location\.replace\s*\(\s*(?:window\.|document\.)?location\b"
)
_ONLY_SCRIPTS = re.compile(
    r"(?:\s*<script\b[^>]*\bsrc\s*=[^>]*>\s*</script\s*>)+\s*", re.IGNORECASE
)


def script_gate(body: str) -> str:
    """What a page that is only a script is waiting for, or ``""``.

    Two shapes, both found live and both served with a ``200``, so that a caller parsed
    them as the page and found nothing on it. One is a document of a few hundred bytes
    whose script sets a cookie and loads the address again: the page is behind the
    cookie. The other is nothing but ``<script src>``, without so much as an ``<html>``.

    Narrow on purpose. An application that draws itself with a script is also a small
    document without text, and its caller reads something else from it: the address of
    a script, a key. It has a place to draw in and neither of these has.

    Nothing is worked out here from the script. The cookie is computed by it, and a
    browser is what runs a script.
    """
    if not body or len(body) >= _STUB_BYTES:
        return ""
    if _ONLY_SCRIPTS.fullmatch(body):
        return "the page is nothing but a script"
    if not (_SETS_A_COOKIE.search(body) and _RELOADS.search(body)):
        return ""
    text = " ".join(_MARKUP.sub(" ", body).split())
    if len(text) >= _STUB_TEXT:
        return ""
    return "the page sets a cookie by script and loads again"


_CONFIRM_COPY = re.compile(
    r"verifying (?:that )?you(?:r browser| are)"
    r"|verify (?:that )?you are (?:a )?human"
    r"|(?:not|n['’]t|n&#(?:39|x27);t) an? (?:ro)?bot"
)


def asks_to_confirm(peek: str) -> bool:
    """Whether *peek* is a site's own page asking the visitor to show they are no bot.

    A check a site wrote itself has no marker to go by, only its words, and words are
    what content is made of. So they count only on a page that has nothing else on it:
    a small document that renders a sentence or two. The caller asks only where the
    status is an error as well. *peek* is expected already lowered.

    Found live: a page of "Verifying your browser... Press the button below to confirm
    you aren't a bot", sent to a client that came with a browser's cookie and was not one.
    """
    if not peek or len(peek) > _INTERSTITIAL_BYTES:
        return False
    text = " ".join(_MARKUP.sub(" ", peek).split())
    return len(text) < _STUB_TEXT and bool(_CONFIRM_COPY.search(text))


def redirect_circle(hops: int) -> Diagnosis:
    """How to read *hops* script redirects in a row that never came to a page.

    Each one was followed as it was written, so what is missing is something the script
    does besides: it sets a cookie, or it waits. That is a browser's to do. It used to
    end the retrieval whatever was configured, a browser included.
    """
    return Diagnosis(Action.SOLVE, Layer.BROWSER_JS, f"{hops} JavaScript redirects without a page")


_PARKED_PAGE = re.compile(
    r"<html\b[^>]*\bdata-adblockkey\s*=|<script\b[^>]*\bsrc\s*=\s*[\"']?[^\"'>\s]*/parking-lander/"
)


def parked(head: Mapping[str, str], peek: str) -> bool:
    """Whether the answer is from a company that holds the name, with no site behind it.

    Told by what such companies put on every page of theirs: the server calls itself
    ``Parking``, the document carries the key of an advertising programme for unused
    names, or its script is a registrar's lander. *head* and *peek* are expected lowered.

    Found live, among sources that had stopped working: one such page was a script
    redirect to an advertiser, which was followed, and another was a ``403`` that was
    read as the site's own edge code and sent the caller to look for a way past it.
    """
    return head.get("server", "").startswith("parking/") or bool(_PARKED_PAGE.search(peek))


_SELLERS = ("hugedomains.com", "forsale.godaddy.com", "expireddomains.com")
"""Companies that sell names, and send a visitor of one they hold to their own site.

Only what was seen. Another one is added here when a name is found to lead to it."""


def for_sale(url: str, landed: str) -> str:
    """The company offering the name of *url* for sale, when asking for it ended at *landed*.

    Both have to hold: the address ended at a seller, and it names the domain that was asked
    for, as in ``/domain_profile.cfm?d=example.com``. Empty otherwise, and for the seller's
    own pages.

    Found live: eight hosts in a row ended as a challenge that a browser could not pass. The
    browser did pass it, and was then on the seller's page for the name. The challenge was the
    seller's own, so every solve was time spent to be shown an offer.
    """
    asked = (urlsplit(url).hostname or "").lower()
    there = (urlsplit(landed).hostname or "").lower()
    seller = next((s for s in _SELLERS if there == s or there.endswith(f".{s}")), "")
    if not asked or not seller or asked == seller or asked.endswith(f".{seller}"):
        return ""
    labels = asked.split(".")
    # With and without what stands in front of the domain: `m.example.com` is sold as
    # `example.com`.
    names = [".".join(labels[at:]) for at in range(max(1, len(labels) - 1))]
    return seller if any(name in landed.lower() for name in names) else ""


def _identify(head: Mapping[str, str], peek: str) -> Optional[_Vendor]:
    """Which mitigation product answered, if one announced itself."""
    cookies = head.get("set-cookie", "").lower()
    for vendor in _VENDORS:
        if any(name in head for name in vendor.headers):
            return vendor
        if any(token in head.get(name, "") for name, token in vendor.values):
            return vendor
        if any(fragment in cookies for fragment in vendor.cookies):
            return vendor
        if _has(peek, vendor.body):
            return vendor
    return None


def edge(
    headers: Optional[Mapping[str, str]] = None,
    body: str = "",
) -> str:
    """The name of the mitigation product or CDN that answered, or ``""``.

    Public because it is useful without a diagnosis — an operator looking at a source
    that has started failing wants to know what is in front of it, and identification
    is a separate question from whether this particular response was a refusal.
    """
    head = _lower_headers(headers or {})
    found = _identify(head, (body or "")[:_BODY_PEEK].lower())
    if found is not None:
        return found.name
    if head.get("cf-ray") or "cloudflare" in head.get("server", ""):
        return "Cloudflare"
    return head.get("server", "").split("/")[0]


def _titled_challenge(peek: str) -> bool:
    """Whether *peek* is a small document whose title is an interstitial's.

    Both halves are load-bearing; see :data:`_CHALLENGE_COPY`. *peek* is expected
    already lowered and truncated.
    """
    if len(peek) > _INTERSTITIAL_BYTES:
        return False
    return bool(_has(_title(peek), _CHALLENGE_COPY))


def _person_check(peek: str, status: int) -> str:
    """The product whose check in *peek* wants something from a person. See
    :attr:`Diagnosis.wants_person`. *peek* is expected already lowered."""
    for vendor in _VENDORS:
        if _has(peek, vendor.person):
            return vendor.name
    if status < 400 or _challenge_mark(peek):
        # A widget on a page that was served is part of a form, and one on a page that is
        # another product's check is not what the visitor is asked for.
        return ""
    return next((name for name, markers in _CAPTCHAS if _has(peek, markers)), "")


def is_challenge(body: str) -> bool:
    """Whether *body* is an interstitial rather than the page that was asked for.

    Used to decide whether to *start* a solve, so it is deliberately the narrower of
    the two questions this module answers about a challenge page. A false positive here
    costs a browser launch on a page that had already arrived.
    """
    peek = (body or "")[:_BODY_PEEK].lower()
    return bool(_challenge_mark(peek) or _challenge_mark(_tail(body))) or (_titled_challenge(peek))


def is_still_challenged(body: str) -> bool:
    """Whether a page in a browser has not cleared yet.

    Wider than :func:`is_challenge`, because the two questions have opposite costs.
    Deciding to solve too eagerly wastes a browser; deciding a solve has *finished*
    too eagerly abandons it — the browser stops watching, no clearance cookie is
    harvested, and the tier reports itself unavailable on the very layer it exists for.

    A Turnstile widget is the case that separates them. On its own it is not enough to
    call a page an interstitial, since ordinary login and comment forms carry one, but
    it is more than enough to say a page being solved is not finished.
    """
    peek = (body or "")[:_BODY_PEEK].lower()
    return bool(
        _challenge_mark(peek) or _has(peek, _TURNSTILE_MARKERS) or _challenge_mark(_tail(body))
    ) or _titled_challenge(peek)


def is_interstitial(body: str) -> bool:
    """Whether a browser that has finished waiting is still on the challenge itself.

    The narrowest of the three. A false yes here throws away a clearance that was earned,
    so it leaves out the markers an ordinary page can carry as well: a Turnstile widget,
    and the script path Cloudflare also adds to pages it has let through.
    """
    peek = (body or "")[:_BODY_PEEK].lower()
    own = (
        "cf_chl_opt",
        _ANUBIS_CHALLENGE,
        _STACKPROTECT_CHALLENGE,
        _VISIT_BLOCKER_CHALLENGE,
    )
    return bool(_has(peek, own) or _has(_tail(body), own)) or _titled_challenge(peek)


def _cf_code(body: str) -> Optional[int]:
    """The Cloudflare error code in *body*, whatever it means.

    Not filtered to the codes that map to a layer: a code this module has no opinion
    on is still worth knowing, because "Cloudflare error 1024" in a message beats
    "the site refused the request" for anyone who has to act on it.
    """
    match = _ERROR_CODE.search(body)
    return int(match.group(1)) if match else None


def _retry_after(headers: Mapping[str, str]) -> Optional[float]:
    raw = ""
    for key, value in headers.items():
        if key.lower() == "retry-after":
            raw = (value or "").strip()
            break
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return max(0.0, (moment - dt.datetime.now(dt.timezone.utc)).total_seconds())


def _lower_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    """Names *and* values folded to lower case.

    Values too, because every comparison in this module is against a token whose case
    the server chose freely — ``Server: AkamaiGHost`` and ``X-CDN: Incapsula`` are both
    written mixed-case, and matching them exactly is a signature that silently never
    fires. Nothing here reads a value where case carries meaning; the one that does,
    ``Retry-After``, is parsed from the original headers.
    """
    return {str(key).lower(): str(value or "").lower() for key, value in headers.items()}


def _is_html(head: Mapping[str, str]) -> bool:
    """Whether the answer is a document. One that does not say is taken for one."""
    kind = head.get("content-type", "")
    return not kind or "html" in kind


def diagnose(
    *,
    status: int,
    headers: Optional[Mapping[str, str]] = None,
    body: str = "",
    url: str = "",
    user_agent: str = "",
    landed: str = "",
) -> Diagnosis:
    """Classify one response.

    Pure by design: it reads primitives, not a response object, so it can be
    exercised against recorded pages without a transport. *body* may be a
    prefix: the first :data:`_BODY_PEEK` bytes are examined, and of a longer one that
    is a refusal the end as well, for the marks of a challenge only (see :func:`_tail`).

    Args:
        landed: The address the answer came from, where redirects were followed. Only read
            for where *url* was sent to, see :func:`for_sale`.
    """
    head = _lower_headers(headers or {})
    peek = (body or "")[:_BODY_PEEK].lower()

    mitigated = head.get("cf-mitigated", "")
    vendor = _identify(head, peek)
    # The header is for an answer without a page, as to a HEAD. On other statuses it proves
    # nothing: a Tor exit gets it with an empty 403, and there is no check in that to pass.
    stackprotect = _STACKPROTECT_CHALLENGE in peek or (
        status == 401 and _STACKPROTECT_HEADER in head
    )
    challenged = (
        mitigated == "challenge"
        or stackprotect
        or bool(_challenge_mark(peek))
        # The end of a long page counts on a refusal only: a page that was served is judged by
        # its head, as before.
        or bool(status >= 400 and _challenge_mark(_tail(body)))
        or _titled_challenge(peek)
        or bool(vendor is not None and _has(peek, vendor.challenge))
        # A bare captcha widget only counts on a refusal. See _CAPTCHA_MARKERS.
        or bool(status >= 400 and _has(peek, _CAPTCHA_MARKERS))
    )
    turnstile = _has(peek, _TURNSTILE_MARKERS)
    code = _cf_code(peek)
    # Words that a person may read, so they say what was seen and name no layer or tier.
    check = "a check" if vendor is None else f"the check of {vendor.name}"
    instead = f"the site showed {check} in place of the page (HTTP {status})"
    by_address = vendor is not None and vendor.by_address
    person = _person_check(peek, status) if challenged else ""

    # Authentication first: it is the one answer that is never worth a retry, and
    # a signature requirement is advertised the same way a password is.
    auth = head.get("www-authenticate", "")
    if "signature" in auth:
        return Diagnosis(Action.REFUSE, Layer.WEB_BOT_AUTH, "the site requires a signed request")
    if status == 407:
        # Not a detection layer at all — the proxy in front of us rejected our
        # own credential. Reported as an authentication problem it would look
        # like the site needs a login, and the actual typo would never surface.
        return Diagnosis(Action.REFUSE, None, "the proxy rejected the credential (HTTP 407)")
    if parked(head, peek):
        # Whatever the status. No layer, as with a zone that is not set up: nothing
        # tests the visitor, and no tier or address finds a site that is not there.
        return Diagnosis(
            Action.REFUSE, None, "the domain is parked: a holding page, with no site behind it"
        )
    seller = for_sale(url, landed)
    if seller:
        # Ahead of the challenge that such a page comes with, which is the seller's own.
        return Diagnosis(
            Action.REFUSE,
            None,
            f"the domain is for sale: its address leads to {seller}, with no site behind it",
        )
    # A 401 is a login unless StackProtect wrote the page. Not `challenged`, which also counts
    # a captcha widget on a refusal, and a login form can carry one of those.
    if (status == 401 and not stackprotect) or _has(peek, _ACCESS_MARKERS):
        return Diagnosis(
            Action.REFUSE, Layer.ACCESS, f"the site asks for a sign-in (HTTP {status})"
        )

    # Ahead of the status, because these stubs also arrive as 429 or 403: read by status, a
    # redirect is backed off from until the attempts run out. Checked against the unlowered
    # body: lowering it would corrupt the signed token the URL carries in its query string.
    hop = "" if challenged else js_redirect(body or "")
    if hop:
        return Diagnosis(
            Action.FOLLOW,
            Layer.BROWSER_JS,
            "the page is a JavaScript-only redirect",
            location=hop,
        )

    if status == 200 or 300 <= status < 400:
        if challenged:
            # The trap this exists for: a challenge interstitial is a normal page
            # with a normal status, and parsing it as content is a scrape that
            # reports success and collects nothing.
            return Diagnosis(
                Action.SOLVE,
                Layer.TURNSTILE if turnstile else Layer.MANAGED_CHALLENGE,
                instead,
                by_address=by_address,
                wants_person=person,
            )
        if vendor is not None and _has(peek, vendor.refusal):
            # The same trap without a way through. Anubis turns away a client on its list
            # with a 200 unless the operator chose another status, and the verdict is the
            # one it gets with a 403: another name or profile is what may be let in.
            return Diagnosis(
                Action.ESCALATE,
                vendor.layer,
                f"{vendor.name} refused the request (HTTP {status})",
            )
        gate = script_gate(body or "") if status == 200 and _is_html(head) else ""
        if gate:
            # The third of the same trap: a page that is only the script which lets a
            # browser in. A solve is the answer as for a challenge, and what looks at
            # the page in the browser reads it here too, so it waits for the real one.
            return Diagnosis(Action.SOLVE, Layer.BROWSER_JS, gate)
        return Diagnosis(Action.ACCEPT)

    if not challenged and status >= 400 and asks_to_confirm(peek):
        # Ahead of the statuses, as it comes with any of them. Found live with a 503,
        # which was read as an outage and asked for again four times in a row, of a
        # site that had just said it took the client for a bot.
        return Diagnosis(
            Action.SOLVE,
            Layer.MANAGED_CHALLENGE,
            f"the site asks the visitor to confirm they are not a bot (HTTP {status})",
        )

    if status == 429 or code == 1015:
        return Diagnosis(
            Action.BACKOFF,
            Layer.BEHAVIOURAL,
            "rate limited",
            retry_after=_retry_after(head),
            wants_person=person,
        )

    if code in _CF_ZONE_CODES:
        return Diagnosis(Action.REFUSE, None, f"{_CF_ZONE_CODES[code]} (Cloudflare {code})")

    if code in _CF_WORKER_CODES:
        return Diagnosis(
            Action.RETRY, Layer.WORKERS, f"{_CF_WORKER_CODES[code]} (Cloudflare {code})"
        )

    if code == 1200:
        return Diagnosis(Action.RETRY, None, "the edge cache failed (Cloudflare 1200)")

    if code == 1011:
        # Hotlink protection reads the Referer, and this library already sends one on
        # every request. Nothing left to try: a stronger tier and a new address both
        # arrive with the same referrer chain.
        return Diagnosis(
            Action.REFUSE, Layer.WORKERS, "hotlink protection refused the request (Cloudflare 1011)"
        )

    # A product that is known by its own page tests this visitor, whatever status it chose.
    # Found live: one asked one address in five, and the other four were served.
    own_check = vendor is not None and bool(_has(peek, vendor.challenge))
    if status == 503 and not own_check:
        if challenged:
            return Diagnosis(
                Action.SOLVE, Layer.UNDER_ATTACK, "the site shows a check to every visitor"
            )
        return Diagnosis(
            Action.RETRY,
            None,
            f"the site's server is not available (HTTP {status})",
            retry_after=_retry_after(head),
        )

    if challenged and status in (401, 403, 503):
        return Diagnosis(
            Action.SOLVE,
            Layer.TURNSTILE if turnstile else Layer.MANAGED_CHALLENGE,
            instead,
            by_address=by_address,
            wants_person=person,
        )

    if status == 403:
        if "accept-signature" in head:
            # Ahead of who refused, since every reading below tries another client or address,
            # and neither has the key. Only here: a site may send the header with a page it
            # serves, to say that a signed request would be treated differently, and a
            # challenge that comes with it can still be passed.
            return Diagnosis(Action.REFUSE, Layer.WEB_BOT_AUTH, "the site asks for a signature")
        if code in _CF_CODES:
            layer = _CF_CODES[code]
            action = Action.ROTATE if layer is Layer.IP_REPUTATION else Action.ESCALATE
            return Diagnosis(action, layer, f"Cloudflare error {code}")
        declared = _declared_crawler(user_agent)
        if declared:
            return Diagnosis(
                Action.ESCALATE,
                Layer.AI_BOT_BLOCKER,
                f"the User-Agent declares a crawler ({declared})",
            )
        if vendor is not None and vendor.layer is not None:
            # Ahead of the Cloudflare fallback below: a product's own header or cookie is
            # evidence about this response, while a `cf-ray` on a site behind two edges
            # only says which one is outermost.
            return Diagnosis(Action.ESCALATE, vendor.layer, f"{vendor.name} refused the request")
        cloudflare = head.get("cf-ray") or "cloudflare" in head.get("server", "")
        # A page out of a browser brings no headers, so there its markup says whose it is. A
        # server that gives another name has put the same words on a page of its own.
        if cloudflare or ("server" not in head and _CF_BLOCK_PAGE[0] in peek):
            # Only when a User-Agent was supplied and is not a browser's. An absent one
            # is the caller not saying, and reading silence as "not a browser" would
            # relabel every diagnosis made from a recorded page.
            if user_agent and not _claims_a_browser(user_agent):
                # The coarse layer is the one that fires on a client which never
                # claimed to be a browser, and naming it names the remedy: a faithful
                # transport profile, not a browser launch. Reported as the scoring
                # layer instead, the ladder answers a missing profile by escalating
                # past the tier that would have supplied one.
                return Diagnosis(
                    Action.ESCALATE, Layer.BOT_FIGHT, "refused a client that is not a browser"
                )
            if _has(peek, _CF_BLOCK_PAGE):
                # The page of a block, and not of a score: it offers no check to pass.
                # Read as code 1020 is, which is the same decision of the operator's
                # under another page. Found live: taken for a score it sent a browser
                # after every such site, and the browser was shown the same page.
                return Diagnosis(
                    Action.ROTATE,
                    Layer.IP_REPUTATION,
                    "blocked by a rule of the site (Cloudflare block page)",
                )
            # Nothing distinguishes the scoring tiers from outside, so the
            # diagnosis names the strictest emit-only one. Recurrence after the
            # emit remedy is what promotes it to the composite model, and that
            # decision needs history, so it belongs to the planner.
            return Diagnosis(
                Action.ESCALATE,
                Layer.SUPER_BOT_FIGHT,
                f"the site took the request for an automated one (HTTP {status})",
            )
        if code is not None:
            detail = f"Cloudflare error {code}"
        elif vendor is not None:
            detail = f"{vendor.name} refused the request"
        else:
            detail = f"the site refused the request (HTTP {status})"
        return Diagnosis(Action.ESCALATE, Layer.WORKERS, detail)

    if status in (408, 502, 504, 520, 521, 522, 523, 524, 525, 526, 530):
        return Diagnosis(Action.RETRY, None, f"the site's server did not answer (HTTP {status})")

    if status in _VENDOR_REFUSALS and vendor is not None and vendor.layer is not None:
        # These products do not all refuse with 403. Akamai answers a failed sensor
        # check with 400, and a WAF rule commonly answers 405 — read as the site's
        # answer about a path, both are a silent give-up on a page that is there.
        return Diagnosis(
            Action.ESCALATE, vendor.layer, f"{vendor.name} refused the request (HTTP {status})"
        )

    if status >= 400:
        # A 404 is the site's answer about a path. It says nothing about the
        # address that asked, so attributing it to a layer would send a healthy
        # exit to be replaced over a typo in a URL.
        #
        # Some sites do refuse a client that names itself with a 404 or a 406. Left as it
        # is: nothing in such a reply tells it from a real one, and what helps is a browser
        # profile, which no stronger tier would add. See docs/diagnostics.md.
        return Diagnosis(Action.ACCEPT, None, f"HTTP {status}")

    return Diagnosis(Action.ACCEPT)


def detoured(
    diagnosis: Diagnosis,
    around: Layer,
    *,
    status: int = 0,
    challenged: bool = True,
    asked: bool = True,
) -> Diagnosis:
    """Read again the answer to a client that was sent around *around*, not past it.

    Such a client was tried because the site may test only what claims to be a browser.
    Where it does not get the page, what stands between the caller and the page is still
    the layer it was sent around, and the tier that answers that one is what helps.
    Left as it came, the answer would send the retrieval after something only this
    client met: a throttle would slow every tier down, a dead connection would report an
    address to the pool, and a refusal would be written into memory as the site's layer.

    Args:
        challenged: Whether the page was challenged in this same retrieval. Then the
            detour is one request, and anything but the page ends it: a ``404`` too,
            since the page was there a moment ago and a caller told otherwise would drop
            a chapter that exists. Where the retrieval began at this client on what
            memory said, it is the client in use for the site. A missing page is then
            missing, a sign-in is asked of everybody, and a throttle or a failed
            connection is its own to wait out. Only a refusal says the detour has closed.
        asked: Whether the client sent the request at all. It does not send a form, and
            the words that end up in the error must not say that the site refused one.

    A fault of the proxy or of the zone is nobody's refusal, and stays as it came.
    """
    if diagnosis.action is Action.FOLLOW:
        return diagnosis
    if diagnosis.action is Action.REFUSE and diagnosis.layer is None:
        return diagnosis
    if challenged:
        if diagnosis.ok and status < 400:
            return diagnosis
    elif (diagnosis.layer is not None and is_impassable(diagnosis.layer)) or (
        diagnosis.action not in (Action.ESCALATE, Action.SOLVE, Action.REFUSE)
    ):
        return diagnosis
    said = diagnosis.detail or f"HTTP {status}"
    # What such a tier does, whatever it is called. Its name means nothing to a reader.
    if not asked:
        told = f"asking under the name of the app was not tried ({said})"
    elif challenged:
        told = f"asking under the name of the app did not help either ({said})"
    else:
        # Nothing else has been asked yet, so there is no "either" to speak of.
        told = f"the site no longer answers to the name of the app ({said})"
    return Diagnosis(Action.ESCALATE, around, told)


def unserved(
    binding: Optional[Layer],
    detail: str,
    *,
    refusal: Optional[Diagnosis] = None,
    wants_person: str = "",
) -> Diagnosis:
    """Read what became of a call that its tier did not serve.

    Nothing is attributed as a rule: an archive without a capture, or a browser that earned no
    clearance, says nothing about the site. The call goes on from *binding*, the layer that was
    found before.

    *refusal* is what a browser was shown in place of the page, and where it is not about the
    browser it is the answer. Too many requests, a login or a server that is down would have met
    any client. Taken for one more solve that failed, a site that asked for fewer requests was
    asked again from the next address, and the error named the check that came before.

    One that is about the browser or its address keeps *binding*. The next address may let a
    browser through, and what any other client meets there is still the check.
    """
    if refusal is not None and refusal.action in (Action.BACKOFF, Action.RETRY, Action.REFUSE):
        return replace(refusal, detail=detail)
    return Diagnosis(Action.ESCALATE, binding, detail, wants_person=wants_person)


LISTED_WORDS: Tuple[str, ...] = (
    "crawler",
    "curl/",
    "headless",
    "node-fetch",
    "node.js",
    "axios",
    "python-requests",
    "python-httpx",
    "python-urllib",
    "python/",
    "java/",
    "go-http-client/",
    "go-resty",
    "guzzlehttp",
    "libwww-perl",
    "reqwest",
    "restsharp",
    "scrapy/",
    "wget/",
    "powershell",
    "phantomjs/",
    "sindresorhus/got",
    "user-agent",
)
"""Texts that Cloudflare's free bot setting challenges wherever they stand in a name.

Found by sending names to a site with known settings, one setting at a time, and each is
the shortest text that was challenged: ``curl/8.17.0`` and ``PycURL/7.45.6`` were, and
``my-curl-app/1.0`` was served. The setting reads the capitals of most of them exactly.
They are compared here without, which warns about a few names it would let by. The names
of search and AI crawlers are on the same list and are kept apart, see
:func:`claimed_identity`."""

_LISTED_AS_A_WHOLE: Tuple[str, ...] = ("curl", "node", "undici")
"""Challenged as the whole name and served inside a longer one."""

_LISTED_AT_THE_START: Tuple[str, ...] = ("java-http-client/",)

_VERIFIED_CRAWLERS: Tuple[str, ...] = (
    "googlebot",
    "bingbot",
    "yandexbot",
    "baiduspider",
    "duckduckbot",
    "applebot",
    "ahrefsbot",
    "semrushbot",
    "oai-searchbot",
    "chatgpt-user",
    "claude-user",
    "claude-searchbot",
    "perplexity-user",
)
"""Crawlers whose operators publish the addresses they come from, so that a site can
check the name against the address. Sent from anywhere else, such a name is a claim to
be somebody in particular, and one the site can disprove."""

_BROWSER_PRODUCT = re.compile(
    r"(?:^|[\s(;])(applewebkit|gecko|chrome|chromium|safari|firefox|edg|edge|opr|opera|"
    r"trident|presto)/\d",
)
"""A product token that a browser's ``User-Agent`` is made of, with its version."""


def listed_word(name: str) -> str:
    """The text in *name* that gets a client challenged for its name alone, or ``""``."""
    lowered = (name or "").strip().lower()
    if lowered in _LISTED_AS_A_WHOLE:
        return lowered
    for token in _LISTED_AT_THE_START:
        if lowered.startswith(token):
            return token
    for token in LISTED_WORDS + _DECLARED_CRAWLERS:
        if token in lowered:
            return token
    return ""


def claimed_identity(name: str) -> str:
    """Whose name *name* borrows, when it is not one of the caller's own, or ``""``.

    A name with ``Mozilla`` in it, or with a browser's product tokens, says "browser"
    wherever the word stands: Anubis challenges on the word alone. The name of a crawler
    that sites verify by address says "that crawler", from an address that is not its.
    """
    lowered = (name or "").lower()
    if "mozilla" in lowered:
        return "Mozilla"
    found = _BROWSER_PRODUCT.search(lowered)
    if found:
        return found.group(1)
    for token in _VERIFIED_CRAWLERS:
        if token in lowered:
            return token
    return ""


def _declared_crawler(user_agent: str) -> str:
    lowered = (user_agent or "").lower()
    for token in _DECLARED_CRAWLERS:
        if token in lowered:
            return token
    return ""


def _claims_a_browser(user_agent: str) -> bool:
    """Whether the client at least claims to be a browser.

    Not a fidelity check — the transport decides that, and this module never sees the
    handshake. It answers one narrower question: was there any browser claim to
    disbelieve? A client sending ``python-requests/2.32`` is refused by the coarsest
    heuristic there is, and that is a different conclusion from being scored.
    """
    lowered = (user_agent or "").lower()
    if not lowered.startswith("mozilla/"):
        return False
    return any(token in lowered for token in _BROWSER_ENGINES)


def _proxy_fault(error: BaseException) -> str:
    """Whether the proxy refused *us*, rather than the path beyond it failing.

    Matched on the message rather than an exception class because this module stays
    free of transport imports: curl_cffi and requests both raise a ``ProxyError``,
    but so does an unreachable destination reported through a SOCKS5 reply, and the
    class alone cannot tell those apart. The phrases below are curl's own, and each
    describes something on this side of the proxy.
    """
    text = f"{type(error).__name__} {error}".lower()
    if "rejected by the socks5 server" in text:
        # RFC 1929 said no. The SOCKS5 handshake has no status code, so this is the
        # exact analogue of the HTTP 407 above and gets the same answer.
        return "the proxy rejected the credential (SOCKS5 handshake)"
    if "no authentication method was acceptable" in text:
        return "the proxy requires a credential that was not offered"
    if "code 407 from proxy" in text or "proxy authentication" in text:
        return "the proxy rejected the credential (HTTP 407 to CONNECT)"
    if "resolve proxy" in text:
        return "the proxy hostname does not resolve"
    return ""


def diagnose_transport(error: BaseException, *, through_proxy: bool) -> Diagnosis:
    """Classify a failure that never produced a response.

    Attribution is different with and without a proxy in the path. Through one, a
    connection that will not complete is evidence about the exit and nothing
    else, so the exit is what changes. Direct, the same error is about the
    network or the origin, and swapping anything client-side is superstition.

    Unless the proxy is what refused us, which is neither. It is our own
    configuration, and the three things that follow from a layer attribution are
    all wrong for it: the address gets rotated though nothing is wrong with it, a
    pool is told an innocent exit is blocked, and — the durable one — layer 1 is
    written to the origin's profile, so a missing token leaves behind a permanent
    verdict that the *site* refuses us. That outlives the typo that caused it.
    """
    name = type(error).__name__
    # A browser that got no page has its own word for the cause, as curl does.
    cause = _curl_said(error) or str(getattr(error, "net_error", "") or "")
    said = f"{name}: {cause}" if cause else name
    if name == "TooManyRedirects":
        # The site answered every time, so this is neither a dead connection nor an exit's
        # doing. Found live: a site that redirects to itself was asked thirty times, and
        # then thirty more for the retry.
        return Diagnosis(Action.REFUSE, None, f"the site redirects in a circle ({error})")
    if through_proxy:
        fault = _proxy_fault(error)
        if fault:
            return Diagnosis(Action.REFUSE, None, fault)
        # No layer: the site never answered, so there is nothing to attribute to it.
        return Diagnosis(Action.ROTATE, None, f"the connection through the proxy failed ({said})")
    settled = _settled_fault(error)
    if settled:
        # The same on every attempt from here, as a second request found each time.
        # Through a proxy it is left to the exit: one that reads the traffic of its
        # users fails the same way, and another exit is the remedy for that.
        return Diagnosis(Action.REFUSE, None, f"{settled} ({said})")
    return Diagnosis(Action.RETRY, None, f"the connection to the site failed ({said})")


_CURL_SAID = re.compile(r"curl: \(\d+\) (.+)", re.DOTALL)
_CURL_ADVICE = re.compile(r"\.? See https?://\S+ first for more details\.?\s*$")
_CREDENTIAL = re.compile(r"//[^/@\s]*@")
_MAX_CAUSE = 160


def _curl_said(error: BaseException) -> str:
    """curl's own words for *error*, or ``""`` where another client raised it.

    Found live: a server that reset every HTTP/2 stream was reported as a failure of
    the name ``HTTPError``, which is the name of half the failures there are. Only
    curl's, because its sentence is short and about the connection. The other client
    answers with the address and the objects it was using.
    """
    found = _CURL_SAID.search(str(error))
    if not found:
        return ""
    words = " ".join(_CURL_ADVICE.sub("", found.group(1)).split())
    # A proxy is named with its address, and an address can carry a password.
    return _CREDENTIAL.sub("//", words)[:_MAX_CAUSE]


def _settled_fault(error: BaseException) -> str:
    """What is wrong with the site's own TLS, where asking again cannot change it."""
    text = f"{type(error).__name__} {error}".lower()
    if "unrecognized_name" in text or "unrecognized name" in text:
        return "the server has no site of this name"
    if "certificateverifyerror" in text or "certificate verify failed" in text:
        return "the site's certificate is not valid"
    if "curl: (60)" in text or "certificate_verify_failed" in text:
        return "the site's certificate is not valid"
    return ""
