"""Exception taxonomy, keyed to the layer that caused the failure.

Every retrieval failure carries the layer it is attributed to, so a caller can
branch on the reason rather than on a status code. The important split is
:class:`Impassable`, which is raised where the model says no bypass exists: a
mandated request signature and an identity-provider gate both read a secret the
caller either holds or does not. Grinding against those produces an infinite
retry loop, so they surface immediately.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from .layers import Layer, LayerInfo, info

if TYPE_CHECKING:
    from .diagnosis import Diagnosis


class ScraperError(Exception):
    """Base class for everything this library raises."""


class Aborted(ScraperError):
    """The abort signal was set. Raised from anywhere in a request or download."""


class ConfigError(ScraperError):
    """The configuration cannot produce a working scraper."""


class NotAWebAddress(ScraperError, ValueError):
    """The URL is not ``http`` or ``https``, so it is not fetched.

    The transport and a browser both read ``file:`` and more, and most addresses a
    scraper is handed come out of a page somebody else wrote. One that pointed at a
    local file came back as that file's contents, as though the site had served them.
    """

    def __init__(self, url: str) -> None:
        super().__init__(f"only http and https addresses are fetched, not {url[:120]!r}")
        self.url = url


class NotPublic(ScraperError, ValueError):
    """The address is on this machine or its network, and only public ones are allowed.

    Raised under :attr:`~scraper.ScraperConfig.public_only`, for the address asked for
    and for any a redirect leads to. Not an ``OSError`` on purpose: the retrieval loop
    reads those as a connection that failed and tries again, and this is a refusal that
    no retry, tier or other exit changes.
    """

    def __init__(self, url: str, address: str = "") -> None:
        where = f" ({address})" if address else ""
        super().__init__(f"{url[:120]!r} is not a public address{where}")
        self.url = url
        self.address = address


class ResponseTooLarge(ScraperError):
    """The body passed its limit and was dropped.

    :attr:`~scraper.ScraperConfig.max_response_bytes` for a body kept in memory, and
    :attr:`~scraper.ScraperConfig.max_download_bytes` for a file being written, which
    is then removed. Counted after decompression, since that is the size that has to
    fit: a few hundred kilobytes on the wire can unpack into gigabytes.
    """

    def __init__(self, url: str, limit: int) -> None:
        super().__init__(f"{url[:120]!r} sent more than {limit} bytes")
        self.url = url
        self.limit = limit


class MissingDependency(ScraperError, ImportError):
    """An optional extra is needed for the requested capability."""

    def __init__(self, extra: str, purpose: str) -> None:
        super().__init__(
            f"{purpose} requires the '{extra}' extra: pip install lncrawl-scraper[{extra}]"
        )
        self.extra = extra


class TierUnavailable(ScraperError):
    """This tier cannot serve this call at all — not a detection failure.

    Kept distinct from :class:`Blocked` because it must not be attributed to a
    layer. An archive with no snapshot of a URL says nothing about the site's
    defences, and recording it as one would teach the memory a conclusion that is
    simply false.

    Args:
        refusal: What the site showed the browser of this tier in place of the page, where it
            turned that away. The tier only passes it on. What it means for the call is for
            :func:`~scraper.diagnosis.unserved` to say.
        wants_person: The product whose check asked for what only a person gives. See
            :attr:`~scraper.Diagnosis.wants_person`.
        hint: See :class:`Blocked`.
        browsed: See :class:`Blocked`.
    """

    def __init__(
        self,
        tier: str,
        detail: str,
        url: str = "",
        *,
        refusal: Optional["Diagnosis"] = None,
        wants_person: str = "",
        hint: str = "",
        browsed: bool = False,
    ) -> None:
        self.tier = tier
        self.detail = detail
        self.url = url
        self.refusal = refusal
        self.wants_person = wants_person
        self.hint = hint
        self.browsed = browsed
        where = f" for {url}" if url else ""
        what = f". {hint}" if hint else ""
        super().__init__(f"{tier} cannot serve this request{where}: {detail}{what}")


class SolveRefused(TierUnavailable):
    """A browser was sent to the site, with nobody watching, and earned no clearance.

    Still no verdict on a layer. It is told apart because the answer depends on where the
    browser came from: one that is refused on one address may be let in from the next.
    """


class Blocked(ScraperError):
    """Retrieval failed. *layer* is what the model attributes it to, if anything.

    ``layer`` is ``None`` when the failure is ours rather than the site's — a proxy
    credential the proxy would not take, an origin that never answered. Naming a
    layer anyway was worse than it sounds: the placeholder used to be layer 15, so a
    mistyped proxy token was reported as "Operator edge code", which is precisely
    what a Cloudflare Worker block looks like. An honest absence is more useful than
    a plausible attribution.

    The text of the error has everything, for a log. The parts are kept apart as well, because
    a person who is shown the failure needs only the first of them.

    Args:
        detail: What happened, in words that need no knowledge of this library.
        wants_person: The product whose check stood in the way, where it asks for what only a
            person gives, such as picking a picture. Neither time nor a hidden browser helps
            there, so what to advise depends on it. See
            :attr:`~scraper.Diagnosis.wants_person`.
        hint: What to change in the configuration of this library, for whoever wrote it. An
            application has settings of its own to name: see :func:`~scraper.remedies`.
        trail: The moves that led here, one after the other, for a log.
        browsed: A real browser was sent for the page as well, and did not get it either. To
            advise one is then of no use.
    """

    def __init__(
        self,
        layer: Optional[Layer],
        detail: str = "",
        url: str = "",
        *,
        wants_person: str = "",
        hint: str = "",
        trail: str = "",
        browsed: bool = False,
    ) -> None:
        self.layer = layer
        self.detail = detail
        self.url = url
        self.wants_person = wants_person
        self.hint = hint
        self.trail = trail
        self.browsed = browsed
        said = detail or ("the site refused" if layer is not None else "the request failed")
        text = f"{url}: {said}" if url else said
        if layer is not None:
            text += f" ({layer})"
        if hint:
            text += f". {hint}"
        if trail:
            text += f" [{trail}]"
        super().__init__(text)

    @property
    def layer_info(self) -> Optional[LayerInfo]:
        """Static facts about the layer this failure is attributed to, if any."""
        return info(self.layer) if self.layer is not None else None


class Impassable(Blocked):
    """The binding layer reads a secret. There is nothing to retry.

    Raised for a mandated request signature and for authentication. The message
    names the legitimate route, because there is exactly one.
    """

    ROUTES = {
        Layer.WEB_BOT_AUTH: (
            "Register as a verified agent and configure BotAuthConfig with your key"
        ),
        Layer.ACCESS: "Fetch it with an account of your own",
    }

    def __init__(self, layer: Layer, detail: str = "", url: str = "") -> None:
        # The route goes beside the detail and not in place of it. It is the only
        # actionable half of the message, and a diagnosis that supplied its own
        # detail, such as "the site asks for a sign-in (HTTP 401)", would otherwise
        # suppress it and leave the reader with a status code and no next step.
        super().__init__(layer, detail, url, hint=self.ROUTES.get(layer, ""))


class Exhausted(Blocked):
    """Every tier the plan allowed was tried and the layer still binds.

    Distinct from :class:`Impassable`: a bypass may well exist, this
    configuration just does not reach it. :attr:`hint` says which capability
    would, and :func:`~scraper.remedies` says it for an application.
    """


class Poisoned(ScraperError):
    """Retrieved content is believed to be decoy material.

    The dangerous case in the model, because it has no error response: without
    this check a scraper reports success while filling its store with generated
    filler, and the session is flagged network-wide on the way.
    """

    def __init__(self, url: str, detail: str) -> None:
        self.url = url
        self.detail = detail
        super().__init__(f"{url} looks like decoy content: {detail}")
