"""The detection model this library is built around.

Everything else in the package is organised by the model in this module, so it is
the right place to start reading.

A modern mitigation engine does not make one decision from one signal. It runs
many largely independent detectors and folds them into a single trust score, and
admission behaves as a near-conjunction: a strong result on most detectors does
not offset a single strongly anomalous one. Two consequences drive the whole
design.

**The weakest layer bounds the outcome.** If ``p_i`` is the chance of passing
detector ``i``, then ``P_evade <= min(p_1, ..., p_n)``. Repairing any other detector
can raise the outcome to that minimum and no further, and gains nothing while the
weakest one fails outright. This is why the library diagnoses *which* layer is
binding (:mod:`scraper.diagnosis`) before it changes anything, instead of
reacting to a status code with a fixed remedy.

**What a detector reads predicts whether it can be satisfied at all.** A
detector either reads an *emitted artifact* (bytes the client chose to send at
connection time, carrying no secret and no history) or a *possessed property*,
something the client must hold continuously and cannot fabricate on demand.
Emitted artifacts are reproducible by a faithful imitator. Possessed properties
are not, and the only way to satisfy one is to actually hold it.

The practical rule that falls out, and the one thing this library does that a
conventional scraper does not: **when the binding layer reads a possessed
property, rotating identity is the wrong move.** Rotation resets the very
history the detector is measuring. See :mod:`scraper.planner`.

Layer numbering is this library's own organising device. The mechanisms and
product names are Cloudflare's; the numbers are ours, and they are stable API.
"""

from __future__ import annotations

from enum import Enum
from typing import Dict, FrozenSet, Iterable, Mapping, NamedTuple, Optional, Tuple


class Layer(int, Enum):
    """One detection mechanism, numbered in the order a request meets it."""

    IP_REPUTATION = 1
    TLS_FINGERPRINT = 2
    POST_QUANTUM = 3
    HTTP_FRAMES = 4
    HEADER_ORDER = 5
    BROWSER_JS = 6
    CDP = 7
    BEHAVIOURAL = 8
    MANAGED_CHALLENGE = 9
    TURNSTILE = 10
    BOT_FIGHT = 11
    SUPER_BOT_FIGHT = 12
    UNDER_ATTACK = 13
    BOT_MANAGEMENT = 14
    WORKERS = 15
    AI_BOT_BLOCKER = 16
    AI_LABYRINTH = 17
    WEB_BOT_AUTH = 18
    ACCESS = 19

    def __str__(self) -> str:
        return f"L{self.value} {LAYERS[self].title}"


class Trait(Enum):
    """What a layer reads, which is what decides whether it can be satisfied.

    ``EMIT``
        An artifact the client transmits. No secret, no history: reproducible.
    ``POSSESS``
        A property the client must hold continuously. Not forgeable; the only
        route is to genuinely hold it.
    ``HYBRID``
        Reads an emitted artifact, but one bound to something possessed: an
        address whose reputation accrued over time, a cookie valid only from the
        context that earned it, an automation channel rather than a byte string.
        Satisfiable, but not by emitting alone.
    ``OUTSIDE``
        Does not sit on the axis: arbitrary operator code, or a trap that reads
        behaviour rather than the request.
    """

    EMIT = "emit"
    POSSESS = "possess"
    HYBRID = "hybrid"
    OUTSIDE = "outside"

    @property
    def forgeable(self) -> bool:
        """Whether emitting the right bytes can, on its own, satisfy the layer."""
        return self is Trait.EMIT


class Stance(Enum):
    """What this library will do about a layer, once it is the binding one.

    The distinction that matters is ``REFUSE``. Two layers rest on a secret the
    caller either holds or does not, and no amount of emulation substitutes for
    it. Treating those as obstacles to grind against produces an infinite retry
    loop against a wall, so they raise instead.
    """

    SATISFY = "satisfy"
    """Reproduce the artifact. Cheap, reliable, and where most effort is wasted."""

    LEASE = "lease"
    """Not technical: obtain a better address. Economic cost, not engineering."""

    ACCUMULATE = "accumulate"
    """Hold identity still and build the history the layer reads. Slow by nature."""

    SOLVE = "solve"
    """Pay a real browser once, then reuse the result within its binding."""

    AVOID = "avoid"
    """Do not trip it. There is nothing to defeat; there is something not to do."""

    DELEGATE = "delegate"
    """Beyond what this library will attempt alone; hand off to a provider."""

    REFUSE = "refuse"
    """No bypass exists. Register, authenticate, or stop."""


class LayerInfo(NamedTuple):
    """Static facts about one layer."""

    layer: Layer
    title: str
    trait: Trait
    stance: Stance
    summary: str


def _info(layer: Layer, title: str, trait: Trait, stance: Stance, summary: str) -> LayerInfo:
    return LayerInfo(layer=layer, title=title, trait=trait, stance=stance, summary=summary)


LAYERS: Dict[Layer, LayerInfo] = {
    info.layer: info
    for info in (
        _info(
            Layer.IP_REPUTATION,
            "IP reputation",
            Trait.HYBRID,
            Stance.LEASE,
            "The site judges the IP address a request comes from by that address's "
            "history. Any address can be used, but its reputation was built up over "
            "time, so a good one can be rented but never faked. Datacenter addresses "
            "are cheap to block. Mobile-carrier addresses are shared by thousands of "
            "real people, so blocking one shuts them all out.",
        ),
        _info(
            Layer.TLS_FINGERPRINT,
            "TLS fingerprint (JA3/JA4)",
            Trait.EMIT,
            Stance.SATISFY,
            "The first message of a secure connection, the TLS ClientHello, lists the "
            "client's TLS version, ciphers, extensions and curves, in order and "
            "unencrypted. Every browser has its own pattern, so an ordinary Python "
            "client is recognised before it has sent a single HTTP request.",
        ),
        _info(
            Layer.POST_QUANTUM,
            "Post-quantum key share and Encrypted Client Hello",
            Trait.EMIT,
            Stance.SATISFY,
            "Current Chrome offers a post-quantum key share (X25519MLKEM768), and "
            "Encrypted Client Hello where the server supports it. A client that claims "
            "to be current Chrome but leaves them out contradicts its own User-Agent, so "
            "a browser profile a year out of date fails here even though it passes the "
            "older JA3 check.",
        ),
        _info(
            Layer.HTTP_FRAMES,
            "HTTP/2 and HTTP/3 fingerprint",
            Trait.EMIT,
            Stance.SATISFY,
            "Each browser opens an HTTP/2 connection with its own order of frames and "
            "its own SETTINGS values, which differ from one browser version to the "
            "next. A client can speak HTTP/2 correctly and still not speak it the way "
            "a browser does.",
        ),
        _info(
            Layer.HEADER_ORDER,
            "Request header order",
            Trait.EMIT,
            Stance.SATISFY,
            "The request headers and the order in which they are sent, including the "
            "HTTP/2 pseudo-headers. Headers with the right values in the wrong order "
            "still stand out, and a missing or unusual User-Agent can be refused "
            "outright.",
        ),
        _info(
            Layer.BROWSER_JS,
            "Browser and JavaScript fingerprint",
            Trait.EMIT,
            Stance.SOLVE,
            "Scripts on the page measure canvas and WebGL drawing, audio, fonts, "
            "navigator.webdriver, the Permissions API, screen size and timing. "
            "Any one value can be faked, but there are dozens of them and they have to "
            "agree with each other, so in practice only a real browser passes.",
        ),
        _info(
            Layer.CDP,
            "Browser automation detection",
            Trait.HYBRID,
            Stance.SOLVE,
            "Scripts on the page look for signs that automation is driving the browser "
            "over the DevTools protocol, such as properties the automation changes, odd timing "
            "in the functions it hooks into, and markers it leaves behind. The giveaway "
            "is the control connection itself, so hiding individual values does not "
            "remove it.",
        ),
        _info(
            Layer.BEHAVIOURAL,
            "Per-site behaviour analysis",
            Trait.POSSESS,
            Stance.ACCUMULATE,
            "The site watches how a visitor behaves across a session. It looks at how "
            "regular the gaps between requests are, the path taken through the pages and "
            "the referrers along it, how old the cookies and the session are, how much "
            "history there is, and how many sessions share one address. The model is "
            "trained separately for each site. What it reads is history, so no single "
            "request can show it, and it can only be built up over time on that site.",
        ),
        _info(
            Layer.MANAGED_CHALLENGE,
            "Managed challenge page",
            Trait.HYBRID,
            Stance.SOLVE,
            "A check page shown before the real one. Passing it earns a clearance "
            "cookie that only works with the IP address, User-Agent and TLS "
            "fingerprint that earned it, so a change of address makes the cookie "
            "useless.",
        ),
        _info(
            Layer.TURNSTILE,
            "Turnstile check",
            Trait.HYBRID,
            Stance.SOLVE,
            "An in-page check that the visitor is a real browser, often invisible when "
            "the session looks low-risk. Like a challenge clearance, the token it "
            "issues only works for the browser that earned it, and it expires much "
            "sooner.",
        ),
        _info(
            Layer.BOT_FIGHT,
            "Bot Fight Mode",
            Trait.EMIT,
            Stance.SATISFY,
            "Simple rules on obvious signals, such as traffic from a datacenter or a "
            "client that is plainly not a browser. A client whose headers and connection "
            "both match a browser's, from a home internet address, gets through.",
        ),
        _info(
            Layer.SUPER_BOT_FIGHT,
            "Super Bot Fight Mode",
            Trait.EMIT,
            Stance.SATISFY,
            "Works like Bot Fight Mode but checks more of the request, including the "
            "Sec-Fetch headers and whether the full set of headers matches a single "
            "browser.",
        ),
        _info(
            Layer.UNDER_ATTACK,
            "Under Attack Mode",
            Trait.HYBRID,
            Stance.SOLVE,
            "The site challenges every visitor, whatever their reputation, so a "
            "browser-like connection is not enough on its own. This is the same "
            "challenge page as L9, and its clearance works under the same conditions.",
        ),
        _info(
            Layer.BOT_MANAGEMENT,
            "Bot Management",
            Trait.HYBRID,
            Stance.DELEGATE,
            "A scoring model that weighs every earlier layer together, both what a "
            "request sends and the history behind it. It is tuned for each site, so no "
            "single technique gets through it, and what works on one site may fail on "
            "the next.",
        ),
        _info(
            Layer.WORKERS,
            "Site's own edge code",
            Trait.OUTSIDE,
            Stance.AVOID,
            "Code the site's owner runs on the servers in front of their site, such as "
            "trap URLs, custom rate limits or a home-made challenge. Every site's code "
            "is different, so there is no general way past it.",
        ),
        _info(
            Layer.AI_BOT_BLOCKER,
            "AI bot blocker",
            Trait.EMIT,
            Stance.SATISFY,
            "Blocks requests whose User-Agent names a known AI crawler. It goes by what "
            "a client says it is rather than how it behaves, so it only stops clients "
            "that name themselves honestly.",
        ),
        _info(
            Layer.AI_LABYRINTH,
            "Decoy page trap",
            Trait.OUTSIDE,
            Stance.AVOID,
            "Hidden nofollow links lead into a maze of generated decoy pages. Following "
            "them does two kinds of harm, and neither shows up as an error: the "
            "collected pages fill with believable but unrelated text, and the session "
            "is flagged across the whole network. The scraper looks as if it is "
            "working while it is not.",
        ),
        _info(
            Layer.WEB_BOT_AUTH,
            "Signed bot identity",
            Trait.POSSESS,
            Stance.REFUSE,
            "The request carries a signature made with a private key, which the site "
            "checks against a published directory of keys. No imitation can pass it, "
            "because what it checks is a secret. For now an unsigned request is passed "
            "on to the other checks, but where a signature is required, the only way in "
            "is to hold a registered key.",
        ),
        _info(
            Layer.ACCESS,
            "Sign-in gate",
            Trait.POSSESS,
            Stance.REFUSE,
            "The content is behind a sign-in through an identity provider. This is "
            "authentication, not bot detection, and it is out of scope: getting the "
            "content without valid credentials would be unauthorised access.",
        ),
    )
}


TRANSPORT_LAYERS: FrozenSet[Layer] = frozenset(
    {
        Layer.TLS_FINGERPRINT,
        Layer.POST_QUANTUM,
        Layer.HTTP_FRAMES,
        Layer.HEADER_ORDER,
    }
)
"""Layers 2-5, which one impersonating client answers in a single call.

They are grouped by that remedy, and they do not pass or fail together. Over 207 live
sites a browser's connection (layers 2-4) under Python's headers gained nothing. A
browser's ``User-Agent`` alone took the sites served from 125 to 157. With all of a
browser's headers in place, its connection gained 12 more and lost two. See
``livetest/header_control.py``.
"""

FORGEABLE: FrozenSet[Layer] = frozenset(
    layer for layer, info in LAYERS.items() if info.trait.forgeable
)
"""Layers that emitting the right bytes can satisfy outright."""

IMPASSABLE: FrozenSet[Layer] = frozenset(
    layer for layer, info in LAYERS.items() if info.stance is Stance.REFUSE
)
"""Layers with no technical bypass. Reaching one of these is a stop, not a retry."""

WEIGHS_THE_ADDRESS: FrozenSet[Layer] = frozenset(
    {
        Layer.MANAGED_CHALLENGE,
        Layer.TURNSTILE,
        Layer.BOT_FIGHT,
        Layer.SUPER_BOT_FIGHT,
        Layer.BOT_MANAGEMENT,
    }
)
"""Layers whose verdict a better kind of address can change.

They score a request, and where it came from is part of the score. Under Attack Mode is
left out because it challenges every visitor, and the behavioural model because it is
possessed: moving would throw away what it reads. Layer 1 has its own rule."""


def info(layer: Layer) -> LayerInfo:
    """Static facts about *layer*."""
    return LAYERS[layer]


def trait(layer: Layer) -> Trait:
    """What *layer* reads."""
    return LAYERS[layer].trait


def stance(layer: Layer) -> Stance:
    """What this library does about *layer* when it is binding."""
    return LAYERS[layer].stance


def is_forgeable(layer: Layer) -> bool:
    """Whether *layer* can be satisfied by emitting the right artifact."""
    return layer in FORGEABLE


def is_impassable(layer: Layer) -> bool:
    """Whether *layer* admits no technical bypass at all."""
    return layer in IMPASSABLE


def expand(layers: Iterable[Layer]) -> FrozenSet[Layer]:
    """Close *layers* over the transport group.

    Declaring one of layers 2-5 declares all four, because a tier is taken to send
    through an impersonating client, which answers all four in a single call. Callers
    building a tier's reach should go through here rather than listing the group by
    hand, so the two never drift.
    """
    result = set(layers)
    if result & TRANSPORT_LAYERS:
        result |= TRANSPORT_LAYERS
    return frozenset(result)


def weakest(odds: Mapping[Layer, float]) -> Optional[Tuple[Layer, float]]:
    """Return the binding layer and its pass probability, or ``None`` if empty.

    This is the bound itself: admission requires passing every layer that can
    block on its own, so the joint probability cannot exceed the smallest term.
    Ties resolve to the lower-numbered layer, which is the one a request meets
    first and therefore the one worth addressing first.
    """
    if not odds:
        return None
    layer = min(odds, key=lambda key: (odds[key], key.value))
    return layer, odds[layer]


def marginal_gain(odds: Mapping[Layer, float], layer: Layer, improved: float) -> float:
    """How much raising *layer* to *improved* actually moves the bound.

    Zero unless *layer* is the weakest. That is the bound and not the outcome: while
    the weakest layer is only moderate, improving a second weak one can still raise the
    outcome towards it. When the weakest fails outright the two agree, so a strategy that
    fails layer 1 gains nothing from a better TLS profile. The arithmetic here is the
    cheapest way to see which layer comes first, before spending the effort.
    """
    current = weakest(odds)
    if current is None:
        return 0.0
    revised = dict(odds)
    revised[layer] = max(revised.get(layer, improved), improved)
    after = weakest(revised)
    assert after is not None
    return max(0.0, after[1] - current[1])
