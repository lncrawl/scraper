"""Saying what a failure was, in words, without saying what to do about it.

This library produces `Layer`, `Trait`, `Stance` and an exception taxonomy, and until now
offered no way to render any of it in English — so every consumer wrote that mapping
itself. That is a gap in the library rather than work belonging to the application: the
facts here are derived purely from this package's own types, and two consumers writing
them independently would disagree about the same failure.

**What is deliberately not here is advice.** "Configure a proxy in the crawler settings",
"check that browser crawling is enabled" — those name a particular application's UI, and a
library asserting them would be wrong for the next consumer. The split runs exactly along
that line: this module says what happened, and :func:`remedies` what is left that could
change it, as a value and not as a sentence. Which of its settings that is, the caller says.

**The words are for somebody who does not know this library.** They used to be its own: the
number of a layer, what its trait reads, the moves of the planner one after the other. All of
that is still on the error, for a log. Whoever is shown a failure is told what the site did.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Dict, List, Optional, Tuple

from .exceptions import (
    Aborted,
    Blocked,
    Exhausted,
    Impassable,
    MissingDependency,
    Poisoned,
    TierUnavailable,
)
from .layers import LAYERS, WEIGHS_THE_ADDRESS, Layer, Stance, Trait

IMPASSABLE = "impassable"
EXHAUSTED = "exhausted"
BLOCKED = "blocked"
UNREACHABLE = "unreachable"
POISONED = "poisoned"
TIER_UNAVAILABLE = "tier_unavailable"
MISSING_DEPENDENCY = "missing_dependency"
RENDER_FAILED = "render_failed"
SOLVE_FAILED = "solve_failed"
HTTP_ERROR = "http_error"
BAD_IMAGE = "bad_image"
BAD_JSON = "bad_json"
ABORTED = "aborted"
FAILED = "failed"

FAILURE_KINDS = (
    IMPASSABLE,
    EXHAUSTED,
    BLOCKED,
    UNREACHABLE,
    POISONED,
    TIER_UNAVAILABLE,
    MISSING_DEPENDENCY,
    RENDER_FAILED,
    SOLVE_FAILED,
    HTTP_ERROR,
    BAD_IMAGE,
    BAD_JSON,
    ABORTED,
    FAILED,
)

_HEADLINE = {
    IMPASSABLE: "The site asks for something that cannot be made up",
    EXHAUSTED: "The site refused, and nothing that is set up here gets past that",
    BLOCKED: "The site refused the request",
    UNREACHABLE: "The site could not be reached",
    POISONED: "A page came back, but its text looks like filler made to mislead a crawler",
    TIER_UNAVAILABLE: "Nothing that is set up here can fetch this page",
    MISSING_DEPENDENCY: "This needs a package that is not installed",
    RENDER_FAILED: "A browser opened the page, but what was looked for never appeared on it",
    SOLVE_FAILED: "A browser was needed, and it broke off",
    HTTP_ERROR: "The site answered with an error",
    BAD_IMAGE: "What the site served in place of an image could not be read",
    BAD_JSON: "The site answered with something that is not the data it should be",
    ABORTED: "The request was cancelled",
    FAILED: "The request failed",
}

_AUTOMATED = "The site took the request for an automated one, and refused it"
_CHECK = "The site shows a check before its pages, and it was not passed"

_REFUSED: Dict[Layer, str] = {
    Layer.IP_REPUTATION: "The site keeps out the IP address that the request came from",
    Layer.TLS_FINGERPRINT: _AUTOMATED,
    Layer.POST_QUANTUM: _AUTOMATED,
    Layer.HTTP_FRAMES: _AUTOMATED,
    Layer.HEADER_ORDER: "The site refused the request for the headers it came with",
    Layer.BROWSER_JS: "The site gives its pages only to a browser that runs its script",
    Layer.CDP: "The site noticed that its page was opened by a program",
    Layer.BEHAVIOURAL: "The site was asked for too much, and gives no more for now",
    Layer.MANAGED_CHALLENGE: _CHECK,
    Layer.TURNSTILE: _CHECK,
    Layer.BOT_FIGHT: _AUTOMATED,
    Layer.SUPER_BOT_FIGHT: _AUTOMATED,
    Layer.UNDER_ATTACK: _CHECK,
    Layer.BOT_MANAGEMENT: _AUTOMATED,
    Layer.WORKERS: "The site refused the request by a rule of its own",
    Layer.AI_BOT_BLOCKER: "The site keeps out clients that name themselves as an AI crawler",
    Layer.AI_LABYRINTH: "The site led the crawler into pages that are made to mislead it",
    Layer.WEB_BOT_AUTH: "The site answers only registered bots, which sign their requests",
    Layer.ACCESS: "The site gives this page only to somebody who is signed in",
}
"""What the site did, for each layer. The cause as the site's visitor would tell it, with no
word on what the layer is called or how it works: :data:`~scraper.LAYERS` has that."""

NO_BROWSER = "A browser was needed, and none could be used"
"""The headline where no browser was sent at all, beside the one for a browser that broke off."""


class Remedy(str, Enum):
    """Something that could change how a failure ended. See :func:`remedies`."""

    BROWSER = "browser"
    """A real browser. Only where none has been sent yet."""

    PERSON = "person"
    """A person, who passes the check in a browser window."""

    ADDRESS = "address"
    """Another IP address, of a better kind than those that were tried."""

    PAUSE = "pause"
    """Time, and fewer requests after it. Another address starts the count at the site anew."""

    ACCOUNT = "account"
    """An account at the site."""

    SIGNATURE = "signature"
    """A key that the site or its provider has registered."""

    SERVICE = "service"
    """A paid service that fetches the page."""


_READS = {
    Trait.EMIT: "bytes the client chooses to send, which can be reproduced",
    Trait.POSSESS: "something the client must genuinely hold, which cannot be forged",
    Trait.HYBRID: "both the bytes the client sends and something it must hold",
    Trait.OUTSIDE: "something other than the request itself, such as the site's own rules or a trap",
}

# What a status code says on its own, for the codes that survive the retrieval ladder.
# Anything the ladder diagnosed arrives as a `Blocked` instead, so a code reaching here is
# the site's plain answer rather than a mitigation verdict. Kept free of inference about
# *why* — that a 404 means a source's URLs have changed is a guess only the consumer is
# in a position to make.
_STATUS_NOTE = {
    404: "The page is not there.",
    410: "The page is gone for good, as the site states outright.",
    451: "The site withholds this page for legal reasons.",
}

NOT_A_REFUSAL = "The page could not be fetched"
"""The headline of a retrieval that ended with no layer to name. The detail has the reason, such
as a connection that timed out or a domain that is for sale."""


def failure_kind(error: BaseException) -> str:
    """A short, stable name for the class of failure.

    Stable because consumers key health tallies and API fields on it, and a name that
    drifted would silently split one failure into two in whatever counts them.
    """
    from requests import HTTPError, RequestException  # noqa: PLC0415
    from requests.exceptions import InvalidJSONError  # noqa: PLC0415

    try:
        from PIL import UnidentifiedImageError  # noqa: PLC0415
    except ImportError:
        # Pillow comes with the `image` extra only, and without it nothing here can have
        # raised its error. Found live: every failure was answered with this import's
        # own, and the reason that was asked about was lost.
        UnidentifiedImageError = None  # type: ignore[assignment,misc]  # noqa: N806

    from .browser import RenderError, SolveError  # noqa: PLC0415
    from .wire import PageNotLoaded  # noqa: PLC0415

    if isinstance(error, Impassable):
        return IMPASSABLE
    if isinstance(error, Exhausted):
        return EXHAUSTED
    if isinstance(error, Blocked):
        return BLOCKED if error.layer is not None else UNREACHABLE
    if isinstance(error, Poisoned):
        return POISONED
    if isinstance(error, MissingDependency):
        return MISSING_DEPENDENCY
    if isinstance(error, RenderError):
        # The page of an error does not have what was looked for, and that says nothing about
        # the selector. Without a browser the same page is an `HTTPError`.
        return HTTP_ERROR if error.status >= 400 else RENDER_FAILED
    if isinstance(error, PageNotLoaded):
        # A browser that works, and a host that is not there. Counted as a browser that
        # failed, a dead domain sent its reader to check the browser.
        return UNREACHABLE
    if isinstance(error, SolveError):
        return SOLVE_FAILED
    if isinstance(error, TierUnavailable):
        return TIER_UNAVAILABLE
    if isinstance(error, Aborted):
        return ABORTED
    if isinstance(error, HTTPError):
        return HTTP_ERROR
    if UnidentifiedImageError is not None and isinstance(error, UnidentifiedImageError):
        return BAD_IMAGE
    if isinstance(error, InvalidJSONError):
        # A `RequestException` too, of a request that went well.
        return BAD_JSON
    if isinstance(error, RequestException):
        return UNREACHABLE
    return FAILED


def status_code(error: BaseException) -> Optional[int]:
    """The status the site answered with, when it answered at all."""
    response = getattr(error, "response", None)
    code = getattr(response, "status_code", None)
    if code is None:
        # A page in a browser, which has a status and no response.
        code = getattr(error, "status", None)
    return code if isinstance(code, int) and code > 0 else None


def blocking_layer(error: BaseException) -> Optional[Layer]:
    """The layer this failure is attributed to, never a status code.

    ``None`` covers three separate things and deliberately does not tell them apart: not a
    scraper failure at all, one the model declined to attribute, and one that is ours
    rather than the site's. To a caller they mean the same thing — there is no layer to
    look up.
    """
    layer = getattr(error, "layer", None)
    return layer if isinstance(layer, Layer) else None


def is_permanent(error: BaseException) -> bool:
    """Whether asking again, unchanged, cannot succeed.

    True where the binding layer reads a secret, and for content already recorded as
    decoy. Deliberately false for `Exhausted`, which says every tier *this* configuration
    reaches was spent — a proxy, a browser or the archive may still get through, so
    treating it as permanent would retire a source over a setting.
    """
    return isinstance(error, (Impassable, Poisoned))


def headline(kind: str) -> str:
    """One line naming what happened, for a failure kind."""
    return _HEADLINE.get(kind, _HEADLINE[FAILED])


def reads(trait: Trait) -> str:
    """What a layer with this trait reads — a clause, to be completed by the caller.

    For a page about the site, where the model is the subject. In the message of a failure it
    explained the library and not the failure; :func:`remedies` is for that.
    """
    return _READS[trait]


def remedies(error: BaseException) -> Tuple[Remedy, ...]:
    """What is left that could change how *error* ended, the likeliest first.

    Read from the error and not from its layer alone. The stance of a layer says what answers
    it in general, and that was given as advice: "a real browser clears this", to somebody
    whose browser had just been at the check until its time ran out.

    Empty where nothing here would help. Where no browser could be used there is no layer, and
    a browser is still what is missing.
    """
    from .browser import SolverUnavailable  # noqa: PLC0415

    if isinstance(error, SolverUnavailable) or getattr(error, "tier", "") == "render":
        return (Remedy.BROWSER,)
    layer = blocking_layer(error)
    if layer is None:
        return ()
    person = bool(getattr(error, "wants_person", ""))
    browsed = person or bool(getattr(error, "browsed", False))
    if layer is Layer.BEHAVIOURAL:
        return (Remedy.PAUSE, Remedy.PERSON) if person else (Remedy.PAUSE,)
    if layer is Layer.ACCESS:
        return (Remedy.ACCOUNT,)
    if layer is Layer.WEB_BOT_AUTH:
        return (Remedy.SIGNATURE,)
    if layer is Layer.IP_REPUTATION:
        return (Remedy.ADDRESS,)
    found: List[Remedy] = []
    if LAYERS[layer].stance is Stance.SOLVE:
        found.append(Remedy.PERSON if browsed else Remedy.BROWSER)
    elif layer in WEIGHS_THE_ADDRESS and not browsed:
        found.append(Remedy.BROWSER)
    if layer in WEIGHS_THE_ADDRESS and (browsed or LAYERS[layer].stance is not Stance.SOLVE):
        # A check is asked of a browser first. That may be all it wants.
        found.append(Remedy.ADDRESS)
    if layer is Layer.BOT_MANAGEMENT:
        found.append(Remedy.SERVICE)
    return tuple(found)


def status_note(code: Optional[int]) -> Optional[str]:
    """What a status code says on its own, or ``None`` when it says nothing useful."""
    return _STATUS_NOTE.get(code) if code is not None else None


def summarise(error: BaseException, *, url: str = "") -> List[str]:
    """What happened, as paragraphs for somebody who does not know this library.

    The first says what the site did and for which page. The second has the reason that the
    retrieval ended with, and a third what a status code means. Returned as a list rather than
    joined text, so a caller can put its own advice after them. :func:`remedies` is what to
    base that on.

    What only a developer can use is not in it: the layer is :func:`blocking_layer`, and
    ``hint`` and ``trail`` of a :class:`~scraper.Blocked` say what to configure and which
    moves led here.
    """
    code = status_code(error)
    where = url or _page(error)
    first = _opening(error)
    if code is not None and code >= 400:
        # A page in a browser that lacks what was looked for has a status that is no reason.
        first += f" (HTTP {code})"
    parts = [f"{first}: {where}" if where else f"{first}."]

    detail = getattr(error, "detail", None)
    if detail is None and getattr(error, "response", None) is None:
        # Of an answer with a status, requests says the status and the address once more.
        detail = str(error)
    if detail:
        if where.startswith("http"):
            # Not of what is no address at all, which is the very thing the detail names.
            detail = detail.replace(where, "the page")
        parts.append(_sentence(detail))

    note = status_note(code)
    if note:
        parts.append(note)
    return parts


def _opening(error: BaseException) -> str:
    """The headline of this one failure, which can say more than its kind does."""
    from .browser import SolverUnavailable  # noqa: PLC0415

    kind = failure_kind(error)
    layer = blocking_layer(error)
    if layer is not None and kind in (IMPASSABLE, EXHAUSTED, BLOCKED):
        if getattr(error, "wants_person", "") and _REFUSED[layer] == _CHECK:
            return "The site shows a check that asks for a person"
        return _REFUSED[layer]
    if kind == EXHAUSTED:
        # A connection that timed out, a certificate, a name that is parked. Found live:
        # each of them opened with the words for a site that had refused every tier.
        return NOT_A_REFUSAL
    if isinstance(error, SolverUnavailable):
        return NO_BROWSER
    return headline(kind)


def _page(error: BaseException) -> str:
    """The address that *error* is about, wherever its kind keeps it."""
    response = getattr(error, "response", None)
    return str(getattr(error, "url", "") or getattr(response, "url", "") or "")


_PLAIN_WORD = re.compile(r"[a-z]+(?=[\s,'])")


def _sentence(text: str) -> str:
    """*text* with a capital and a full stop, unless it opens with an address or a name."""
    text = text.strip()
    if _PLAIN_WORD.match(text):
        text = text[0].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else f"{text}."
