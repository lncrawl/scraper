"""The other way to ask: under a name of the caller's own, claiming nothing else.

Every other tier answers a check by passing it. This one is for checks that are only
made of a client that says it is a browser. A managed challenge from Anubis is the plain
case: its default rule challenges a name that contains ``Mozilla`` and lets the rest by.
Some sites behind other products behave the same way.

It is not a better first request. Over six rounds of 228 sites a made-up name alone was
served by 0.4 to 3.4 operators in a hundred fewer than a browser profile, and at five
of the largest sites a name was served only about half the time from a data centre. So
the profile goes first, and this is one request made after the profile was challenged
and before a browser is started. The name was then served at 4 of the 35 operators that
had challenged the profile: two of them run Anubis, one is behind Cloudflare and one is
a blog host reached through Tor. After a plain refusal it was served at none of 26. The
two counts are too small to tell apart by a test, so the rule is one of cost: after a
challenge there is a browser to save, and after a refusal there is nothing.

A site that served the name is remembered, and asked under it first from then on. That
client is then the one in use there, so a missing page is missing and a throttle is its
own to wait out. Only a refusal sends the retrieval back to the profile.

What it sends is what the library underneath sends, with the name in place of the
library's. No referrer, no fetch metadata and no client hints are added, and the
``Accept`` that the scraper words as a browser does is left out: those say "browser", and
over a connection that is plainly Python's they are a contradiction to find. Headers the
caller set are kept. For the same reason it never carries a clearance, which belongs to
the browser that earned it, and it leaves by the proxy the profile left by. Only a
``GET`` or a ``HEAD`` is sent this way.

The figures are for names that were on no list. A name is one string for a site to
list, and a widely used one can be listed the day after it works.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, FrozenSet, Iterator, Optional, Tuple

import requests

from ..botauth import BotAuthConfig
from ..exceptions import Aborted, TierUnavailable
from ..layers import Layer
from ..transport import Transport
from .base import BROWSER_ACCEPTS, Call, Tier

_A_BROWSERS_OWN = frozenset({"upgrade-insecure-requests", "priority", "te"})
"""Headers only a browser sends, beside every one that starts with ``sec-``."""

_READS = frozenset({"GET", "HEAD"})
"""The methods sent under the name. What was measured is the loading of pages. A form
or an API call sent a second time by another client is a different matter: the site has
then been given the caller's body twice, and by two visitors."""


def _says_browser(header: str, value: object) -> bool:
    lowered = header.lower()
    if lowered == "accept":
        # The scraper's own wording for a page or an image, which is a browser's. One
        # the caller wrote is kept.
        return value in BROWSER_ACCEPTS
    return lowered.startswith("sec-") or lowered in _A_BROWSERS_OWN


class NamedTier(Tier):
    """Sends *call* under :attr:`~scraper.ScraperConfig.app_name`, through a plain client.

    Args:
        app_name: The whole ``User-Agent``. Checked where the configuration is built.
        transport: A client that imitates nothing. Its own, never the one the profile
            uses: the two are different visitors and share no cookies a site has set.
        botauth: When configured, every request is signed, as on the direct tier.
    """

    name = "named"
    # Above the profile, which more sites serve when it is asked first, and far below a
    # browser, which this is tried in place of.
    cost = 20
    # A site that challenges every visitor with status 503 is left out, whatever the
    # visitor says it is. So is Turnstile, which a page asks for and spares no name.
    # Under Attack Mode answered 403 where it was measured, which reads as a managed
    # challenge, so the name is asked there once for nothing.
    sidesteps: FrozenSet[Layer] = frozenset({Layer.MANAGED_CHALLENGE})
    claims_browser = False

    def __init__(
        self,
        app_name: str,
        transport: Transport,
        *,
        botauth: Optional[BotAuthConfig] = None,
    ) -> None:
        self.app_name = app_name
        self.transport = transport
        self.botauth = botauth

    def _prepare(self, call: Call) -> Dict[str, Any]:
        if call.signal is not None and call.signal.is_set():
            raise Aborted("aborted before sending")
        if call.method.upper() not in _READS:
            raise TierUnavailable(
                self.name,
                f"only a GET or a HEAD is sent under the name, not a {call.method.upper()}",
                call.url,
            )

        # The call's own headers and not the identity's: those are a browser's name and
        # the hints that go with it, pinned after a solve.
        headers = {
            key.lower(): value
            for key, value in call.headers.items()
            if value is not None and not _says_browser(key, value)
        }
        # Last, so that a User-Agent the caller set for the profile does not go out
        # over this connection.
        headers["user-agent"] = self.app_name
        if self.botauth is not None and self.botauth.enabled:
            headers.update(self.botauth.headers_for(call.url))

        kwargs: Dict[str, Any] = dict(call.options)
        kwargs["headers"] = headers
        if call.proxies:
            kwargs["proxies"] = call.proxies
        if call.timeout is not None:
            kwargs["timeout"] = call.timeout
        return kwargs

    def send(self, call: Call) -> requests.Response:
        return self.transport.send(call.method, call.url, **self._prepare(call))

    @contextmanager
    def stream(self, call: Call) -> Iterator[Tuple[requests.Response, Iterator[bytes]]]:
        with self.transport.stream(call.method, call.url, **self._prepare(call)) as pair:
            yield pair

    def close(self) -> None:
        self.transport.close()
