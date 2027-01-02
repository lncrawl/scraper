"""The scraper itself: one retrieval loop driven by the model.

Reading order for the loop below, because the sequence is the whole design:

1. Look up what is already known about the origin — the binding layer, the tier
   that worked, the pacing it tolerates, a clearance that may still be alive.
2. Ask the planner where to start. Not the cheapest tier: the cheapest tier that
   covers the layer last found binding.
3. Hold an address for the origin and build an identity pinned to it.
4. Pace, send, and *diagnose* — never react to a status code directly.
5. Hand the diagnosis to the planner and do exactly what it says.
6. On success, write back what was learned so the next run starts here.

The loop is small. Everything interesting is in the modules it calls, which is
deliberate: the parts that encode judgement — what a response means, what a layer
reads, what is worth changing — are testable without a network, and this file is
just the wiring.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests

from .browser import (
    CLEARANCE_FALLBACK_TTL,
    BrowserSolver,
    RenderedPage,
    RenderError,
    SolveError,
    SolveResult,
    passes,
    profile_dir_for,
    unpassed,
)
from .config import ScraperConfig, checked_name
from .diagnosis import (
    Action,
    Diagnosis,
    detoured,
    diagnose,
    diagnose_transport,
    redirect_circle,
    unserved,
)
from .exceptions import (
    Aborted,
    Blocked,
    ConfigError,
    Exhausted,
    Impassable,
    MissingDependency,
    NotAWebAddress,
    Poisoned,
    ResponseTooLarge,
    SolveRefused,
    TierUnavailable,
)
from .exits import ExitLease
from .identity import Clearance, Identity
from .layers import Layer, is_impassable
from .links import Link, TopicGuard, safe_links
from .memory import OriginProfile
from .pacing import needs_warmup, warmup_url
from .planner import Attempt, Context, Decision, Move, Planner, default_capabilities
from .soup import PageSoup
from .state import SharedState
from .tiers import ArchiveTier, Call, ClearanceTier, DirectTier, ManagedTier, NamedTier, Tier
from .tiers.base import IMAGE_ACCEPT, PAGE_ACCEPT
from .tiers.clearance import NO_BROWSER_ADDRESS
from .transport import (
    TRANSPORT_ERRORS,
    ImpersonateTransport,
    PlainTransport,
    Transport,
    encode_multipart,
    portable_headers,
)
from .utils.address import require_public
from .utils.file_tools import atomic_write
from .utils.signals import AbortSignal, combine
from .utils.url_tools import extract_base
from .wire import PageNotLoaded

logger = logging.getLogger(__name__)

_TEXTUAL = ("html", "text/", "json", "xml", "javascript")
_PEEK_BYTES = 64 * 1024

_MAX_JS_HOPS = 3
"""Cap on JavaScript-expressed redirects per retrieval.

Three is enough for the token-then-page shape these bot checks use, and a cap has to
exist: two pages pointing at each other would otherwise loop without ever spending an
attempt, since a hop is deliberately not charged as one.
"""

_RECORDS_ITS_OWN_FAILURE = (Move.BACKOFF, Move.ACCUMULATE)
"""Moves whose handler in ``_apply`` records the failure itself, with the widened
interval. Counting them again in the loop made ``promote_after=3`` trip on the second
throttle."""

_LEFT_BEHIND = ("data", "json", "params", "cookies", "auth")
"""Request options that stay with the site they were written for when a script
redirect leads to another one: the body, the query, and the credentials."""

_HOSTILE_STATUSES = frozenset({402, 405, 410, 423})
"""Non-2xx codes that are the site refusing this visitor rather than answering about a
path. Counted against the origin, but with no layer: none of them says which layer, and
naming one would retire a healthy exit over a code that may be a URL mistake."""


class Scraper:
    """Retrieves pages, escalating only as far as the site actually requires.

    Args:
        origin: The site's base URL. Used for relative resolution and as the
            starting point of the referrer chain.
        config: See :class:`~scraper.ScraperConfig`. The defaults are a working
            configuration for an unprotected or lightly protected site; a
            challenged one needs :attr:`~scraper.ScraperConfig.browser`, and a
            scored one needs :attr:`~scraper.ScraperConfig.exits`.

    A scraper is safe to share between threads. Per-origin state — the held
    address, the identity, the pacing clock — is shared on purpose, because that
    sharing is what keeps one zone seeing one coherent visitor instead of several
    contradictory ones.
    """

    def __init__(
        self,
        origin: str = "",
        config: Optional[ScraperConfig] = None,
        parser: Optional[str] = None,
        state: Optional[SharedState] = None,
    ) -> None:
        self.config = config or ScraperConfig()
        self.origin = origin or ""
        self.parser = parser or self.config.parser
        self.check_response = self.config.check_response
        self.signal = threading.Event()
        self.headers: Dict[str, str] = {}
        self.last_url = self.origin

        self.transport: Transport = self.config.transport or ImpersonateTransport(
            self.config.profile(),
            prefer_http3=self.config.prefer_http3,
            verify=self.config.verify_tls,
            public_only=self.config.public_only,
            max_response_bytes=self.config.max_response_bytes,
        )
        # Cookies the caller installed, by (domain, name). Kept apart from the jar so
        # they can be put back when a rotation empties it of what the site set.
        self._own_cookies: Dict[Tuple[str, str], str] = {}
        # Every client with a cookie jar: the profile's, and the named one's when there
        # is one. A site's cookies stay in the jar they were set in. The caller's go
        # into each, since a login names an account whichever client presents it.
        self._jars: List[Transport] = [self.transport]
        # Per-origin state is shared when the caller says so, because it describes
        # the site rather than this object. See scraper.state.
        self.state = state or SharedState.create(self.config)
        self._owns_state = state is None
        self.memory = self.state.memory
        self.exits = self.state.exits
        self.pacer = self.state.pacer
        self.trail = self.state.trail

        self._tiers: Dict[str, Tier] = self._build_tiers()
        archive, browser, managed = self.config.capabilities_enabled()
        capabilities = default_capabilities(archive=archive, browser=browser, managed=managed)
        if NamedTier.name in self._tiers:
            capabilities.append(self._tiers[NamedTier.name].capability())
        capabilities += [tier.capability() for tier in self.config.tiers]
        self.planner = Planner(
            capabilities,
            max_attempts=self.config.max_attempts,
            max_rotations=self.config.max_rotations,
            promote_after=self.config.promote_after,
            allow_rotation=self.config.allow_rotation,
            retry_backoff=self.config.retry_backoff,
            max_retry_wait=self.config.max_retry_wait,
            max_server_wait=self.config.max_server_wait,
        )

        self._identities: Dict[str, Identity] = self.state.identities
        self._guards: Dict[str, TopicGuard] = self.state.guards
        self._lock = self.state.lock

    # -- construction ----------------------------------------------------------------

    def _build_tiers(self) -> Dict[str, Tier]:
        direct = DirectTier(
            self.transport,
            botauth=self.config.botauth,
            owns_transport=self.config.transport is None,
        )
        tiers: Dict[str, Tier] = {direct.name: direct}
        # Checked again: the configuration is an object anybody can assign to after it
        # was built, and the check there only runs once.
        app_name = checked_name(self.config.app_name, warn=False)
        plain = self.config.named_transport
        if app_name and plain is None:
            if self.config.transport is None:
                plain = PlainTransport(
                    verify=self.config.verify_tls,
                    public_only=self.config.public_only,
                    max_response_bytes=self.config.max_response_bytes,
                    # So that it leaves the way the profile's client does. See there.
                    system_proxies=False,
                )
            else:
                # A client built here would reach the network on its own, past a
                # transport that was handed in to replay, to tunnel or to test.
                logger.warning(
                    "app_name is set and a transport was injected: no request is made "
                    "under the name unless named_transport is given as well"
                )
        if app_name and plain is not None:
            self._jars.append(plain)
            tiers[NamedTier.name] = NamedTier(app_name, plain, botauth=self.config.botauth)
        if self.config.archive:
            tiers["archive"] = ArchiveTier(self.transport, max_age=self.config.archive_max_age)
        solver: Optional[BrowserSolver] = self.config.browser
        if solver is not None:
            tiers["clearance"] = ClearanceTier(
                solver,
                direct,
                store=self._remember_clearance,
                profile_root=self.config.profile_root,
                solve_timeout=self.config.solve_timeout,
                interactive_solve_timeout=self.config.interactive_solve_timeout,
                public_only=self.config.public_only,
                solves=self.state.solves,
            )
        if self.config.managed is not None:
            tiers["managed"] = ManagedTier(self.config.managed)
        for extra in self.config.tiers:
            if extra.name in tiers:
                raise ConfigError(
                    f"a tier named {extra.name!r} is already built; give the custom one "
                    "a different name"
                )
            tiers[extra.name] = extra
        return tiers

    # -- the retrieval loop ------------------------------------------------------------

    def fetch(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Any = None,
        navigation: bool = True,
        stream_to: Optional[Path] = None,
        signal: Optional[AbortSignal] = None,
        **options: Any,
    ) -> requests.Response:
        """Retrieve *url*, escalating until it works or the model says stop.

        Args:
            navigation: Whether this reads as a page visit. ``False`` for
                sub-resources — an image or an API call — which changes the fetch
                metadata sent and keeps them out of the referrer chain, since a
                chain that threads through every image is not one a browser
                produces.
            stream_to: Write the body to this path instead of buffering it.
            signal: Cancel this retrieval alone. A ``threading.Event``, or anything
                with ``is_set()``. Combined with the scraper's own signal rather
                than replacing it, so :meth:`abort` still stops everything: one
                scraper is meant to be shared by an origin's callers, and until this
                existed the only way to cancel one caller's work was an attribute
                that cancelled all of it.
        """
        _require_web_address(url)
        abort = combine(self.signal, signal)
        self._check_signal(abort)
        if options.get("files"):
            # Once, before the first attempt, because an open file reads as empty on the next.
            options["data"], content_type = encode_multipart(
                options.get("data"), options.pop("files")
            )
            headers = {k: v for k, v in (headers or {}).items() if k.lower() != "content-type"}
            headers["content-type"] = content_type
        key = self.memory.key(url)
        profile = self.memory.profile(url)
        self.pacer.resume(key, profile.interval)

        self._refuse_known_decoy(url, profile)
        asked_at = time.monotonic()

        start = self.planner.start(
            binding=profile.binding,
            preferred=profile.tier,
            exit_reach=self.exits.reach(key),
        )
        attempt = Attempt(tier=start.name)
        began_around = profile.binding
        if began_around is not None and self.planner.goes_around(start.name, began_around):
            attempt.begin_around(began_around)
        else:
            began_around = None
        target = url
        hops = 0
        away = False
        address_let_in = False
        detour_closed = False

        while True:
            tier = self._tier(attempt.tier)
            lease = self.exits.lease(key)
            identity = self._identity(key, lease)
            call = self._call(
                method,
                target,
                identity=identity,
                lease=lease,
                profile=profile,
                headers=headers,
                timeout=timeout,
                navigation=navigation,
                options=options,
                signal=abort,
                away=away,
                as_browser=tier.claims_browser,
            )
            if not attempt.browsed:
                # Only so many requests are out to a site at once. One that was still in line
                # when a browser failed there used to start the next, and a person who had
                # closed the window was shown it again.
                call.asked_at = asked_at

            response: Optional[requests.Response] = None
            solve_failed = False
            asked = True
            attempt.hint = ""
            try:
                response, diagnosis = self._attempt(tier, call, key, stream_to, abort)
            except Aborted:
                raise
            except TierUnavailable as exc:
                # The tier cannot serve this call. Not the site's doing, unless it showed the
                # browser something else than a check, so as a rule nothing is attributed to
                # a layer and nothing is written to memory. `unserved` tells the two apart.
                diagnosis = unserved(
                    profile.binding,
                    exc.detail,
                    refusal=exc.refusal,
                    wants_person=exc.wants_person,
                )
                solve_failed = isinstance(exc, SolveRefused)
                asked = exc.refusal is not None
                attempt.hint = exc.hint
                attempt.browsed = attempt.browsed or exc.browsed
            except PageNotLoaded as exc:
                # The same evidence about an exit as a request that died in it. With no
                # proxy there is no exit to blame, and starting the browser again on the
                # same connection only takes longer to say so.
                if not call.through_proxy:
                    raise
                diagnosis = diagnose_transport(exc, through_proxy=True)
            except TRANSPORT_ERRORS as exc:
                diagnosis = diagnose_transport(exc, through_proxy=call.through_proxy)

            if attempt.around is not None:
                read = detoured(
                    diagnosis,
                    attempt.around,
                    status=response.status_code if response is not None else 0,
                    challenged=not attempt.remembered,
                    asked=asked,
                )
                if read is not diagnosis and asked and attempt.remembered:
                    # The site turned away the client that memory said it serves.
                    detour_closed = True
                diagnosis = read

            if response is not None and attempt.tier == ClearanceTier.name:
                # Sent with what a browser earned, so one was let in and this is what came of it.
                attempt.browsed = True

            if diagnosis.wants_person or (asked and attempt.around is None):
                # Kept while a tier only says that it could not serve, and while a client was
                # sent around the check, since neither is an answer to the one that was asked.
                attempt.wants_person = diagnosis.wants_person

            with self._lock:
                self._identities[key] = call.identity

            context = self._context(key, profile, attempt, url, lease)
            context.solve_failed = solve_failed
            context.refused = response is not None
            decision = self.planner.react(diagnosis, context)
            attempt.note(decision)
            logger.debug("%s %s [%s] %s", method.upper(), url, attempt.tier, decision)

            if call.clearance is not None:
                if diagnosis.action is Action.SOLVE:
                    self._clearance_refused(profile, call.clearance)
                elif diagnosis.ok and response is not None and response.status_code < 400:
                    self._clearance_accepted(profile, call.clearance)

            if diagnosis.action is Action.SOLVE:
                address_let_in = diagnosis.by_address

            if decision.move is Move.PROCEED:
                assert response is not None
                reached_by = attempt.tier
                if address_let_in and attempt.around is None:
                    # The browser passed the check for the address, so no request from it needs
                    # one now. Remembered as a site that does, it would be given another browser
                    # as soon as this solve counts as old, on an address that is still let in.
                    # Not where the page came from a client that went around the check: no
                    # browser passed anything then, and the address is let in by nobody.
                    self.memory.forget_binding(url)
                    reached_by = DirectTier.name
                elif began_around is not None and self.planner.bound_by(
                    attempt.tier, began_around, self.exits.reach(key)
                ):
                    # Begun at the client that goes around a check, and served to one the
                    # check would have stopped. Kept as it is, memory would say that this
                    # tier works and that the check binds, and the next page would start
                    # at a browser.
                    if navigation and detour_closed and response.status_code < 400:
                        # The site turned that client away and let the profile in: it has
                        # stopped challenging pages.
                        self.memory.forget_binding(url)
                    else:
                        # A file, or a request the other client does not make. It says
                        # nothing about the pages.
                        reached_by = start.name
                return self._accept(
                    url, key, profile, response, tier=reached_by, navigation=navigation
                )

            if decision.move is Move.FOLLOW and hops >= _MAX_JS_HOPS:
                # A circle. What the scripts do besides redirecting is a browser's to
                # run, so it goes to the planner as a page that wants one, from the
                # address that was asked for. Not where the chain has left the site:
                # a browser sent after that would be solving somebody else's page.
                diagnosis = redirect_circle(_MAX_JS_HOPS)
                if away:
                    raise self._stop(
                        url,
                        Decision(Move.STOP, layer=diagnosis.layer, reason=diagnosis.detail),
                        attempt,
                    )
                decision = self.planner.react(diagnosis, context)
                attempt.note(decision)
                target, hops = url, 0

            if decision.move is Move.FOLLOW:
                # A JavaScript-expressed redirect. Followed here rather than by the
                # transport because the destination comes out of the body, and the
                # transport is not given HTML to read.
                hops += 1
                # Only the request target moves. `url` and `key` stay on what the
                # caller asked for, so what is learned is filed under the address they
                # will ask for again — an HTTP redirect behaves the same way. Filing
                # it under the destination instead left `knows(url)` empty and every
                # later run starting cold on a site already solved.
                target = urljoin(
                    response.url if response is not None else target, diagnosis.location
                )
                # The destination is the page's own words, or a caller's check's.
                _require_web_address(target)
                if not away and self.memory.key(target) != key:
                    # The page sent us to another site. A browser running that script
                    # makes a plain GET there, and nothing written for this site goes
                    # with it. The request used to be repeated as it stood: the form
                    # that was posted, the caller's headers and the clearance cookies
                    # all arrived at an address the page had chosen.
                    away = True
                    method = "GET"
                    headers = {
                        name: value
                        for name, value in (headers or {}).items()
                        if name.lower() != "content-type"
                    }
                    options = {
                        name: value for name, value in options.items() if name not in _LEFT_BEHIND
                    }
                # Not counted as an attempt: the site answered, and this is the same
                # retrieval continuing. Charging it would spend the escalation budget
                # on a site's own redirect chain.
                continue

            if (
                diagnosis.layer is not None
                and diagnosis.action is not Action.RETRY
                and decision.move not in _RECORDS_ITS_OWN_FAILURE
            ):
                self.memory.record_failure(url, diagnosis.layer)

            if decision.move is Move.STOP:
                raise self._stop(url, decision, attempt)

            self._apply(decision, diagnosis, key, url, attempt, lease, abort)
            if decision.move is Move.ESCALATE and attempt.around is not None:
                # The one request that goes around a check is not charged. With it counted,
                # setting a name would take an attempt from a retrieval that needed them all.
                # At most one for each address, since the tier is among the tried after it.
                continue
            attempt.number += 1

    def _attempt(
        self,
        tier: Tier,
        call: Call,
        key: str,
        stream_to: Optional[Path],
        abort: AbortSignal,
    ) -> Tuple[requests.Response, Diagnosis]:
        """Send once, under the address's concurrency gate and the origin's clock."""
        with self._paced(key, abort):
            if stream_to is not None:
                response = self._download(tier, call, stream_to, abort)
            else:
                response = tier.send(call)

        body = self._peek(response)
        diagnosis = diagnose(
            status=response.status_code,
            headers=response.headers,
            body=body,
            url=call.url,
            user_agent=self._sent_user_agent(response, call),
            landed=str(getattr(response, "url", "") or ""),
        )
        return response, self._overrule(response, body, diagnosis)

    def _overrule(
        self,
        response: requests.Response,
        body: str,
        diagnosis: Diagnosis,
    ) -> Diagnosis:
        """Give the caller's own check a say, for what no general detector can see.

        Only over a clean response. A check exists to catch a refusal this library
        cannot recognise, not to argue with one it can — and where both have an
        opinion, the one that read the vendor's own signalling knows more than one
        matching a schema.

        A check that raises must not take the request down with it: it is caller code
        running inside the retry loop, and the response in hand is still perfectly
        good evidence. So a broken check degrades to the behaviour of no check.
        """
        if not diagnosis.ok or self.check_response is None:
            return diagnosis
        try:
            verdict = self.check_response(response, body)
        except Exception:
            logger.warning("The configured response check raised; ignoring it", exc_info=True)
            return diagnosis
        return verdict if verdict is not None else diagnosis

    @contextmanager
    def _paced(self, key: str, abort: AbortSignal) -> Iterator[None]:
        """Hold the address's concurrency gate and the origin's clock for one request.

        Paced inside the gate on purpose: waiting outside it lets several threads
        finish their waits together and then arrive as a burst, which is the arrival
        pattern the pacing exists to avoid.
        """
        gate = self.exits.slot(self.exits.lease(key))
        while not gate.acquire(timeout=0.25):
            self._check_signal(abort)
        try:
            self.pacer.wait(key, abort)
            yield
        finally:
            try:
                gate.release()
            except ValueError:  # pragma: no cover - a release without an acquire
                pass

    def _download(
        self, tier: Tier, call: Call, target: Path, abort: AbortSignal
    ) -> requests.Response:
        """Stream a body to *target*, checking the abort signal between chunks.

        Counted against :attr:`~scraper.ScraperConfig.max_download_bytes` as it is written,
        and refused up front when the site declares more. A site chooses how much it sends,
        so without the count a single download could fill the disk.
        """
        limit = max(0, self.config.max_download_bytes)
        written = 0

        def counted(chunk: bytes) -> bytes:
            nonlocal written
            written += len(chunk)
            if limit and written > limit:
                # Raised inside `atomic_write`, so the part already written is removed and
                # a file of the same name from before is left as it was.
                raise ResponseTooLarge(call.url, limit)
            return chunk

        with tier.stream(call) as (response, chunks):
            # A challenge answers 200 and carries a body, so the status alone does not
            # say this is the file that was asked for. Hold the opening bytes back and
            # diagnose them before the file exists: writing first and judging after
            # would leave an interstitial on disk under the caller's name, which is
            # indistinguishable from the real thing once the response is gone.
            head: List[bytes] = []
            buffered = 0
            for chunk in chunks:
                if abort.is_set():
                    raise Aborted("aborted during download")
                head.append(chunk)
                buffered += len(chunk)
                if buffered >= _PEEK_BYTES:
                    break
            response._content = b"".join(head)[:_PEEK_BYTES]  # noqa: SLF001
            if response.status_code >= 400:
                # Do not write an error page to the caller's file. Its opening bytes
                # are kept so diagnosis can look at them, since a challenge
                # interstitial is a body and not a status. Only those: the rest used to
                # be read into memory first, however much of it the site chose to send.
                return response
            if self._reads_as_content(response, call):
                if limit and _declared_length(response) > limit:
                    raise ResponseTooLarge(call.url, limit)
                with atomic_write(target) as handle:
                    for chunk in head:
                        handle.write(counted(chunk))
                    for chunk in chunks:
                        if abort.is_set():
                            raise Aborted("aborted during download")
                        handle.write(counted(chunk))
        return response

    def _reads_as_content(self, response: requests.Response, call: Call) -> bool:
        """Whether a 2xx body is the asset asked for rather than an interstitial."""
        return (
            diagnose(
                status=response.status_code,
                headers=response.headers,
                body=self._peek(response),
                url=call.url,
                user_agent=self._sent_user_agent(response, call),
            ).action
            is Action.ACCEPT
        )

    # -- decisions ---------------------------------------------------------------------

    def _apply(
        self,
        decision: Decision,
        diagnosis: Diagnosis,
        key: str,
        url: str,
        attempt: Attempt,
        lease: ExitLease,
        abort: AbortSignal,
    ) -> None:
        """Carry out everything but ``PROCEED`` and ``STOP``."""
        if decision.move is Move.WARM:
            self._warmup(url, abort)
            return

        if decision.move in (Move.BACKOFF, Move.ACCUMULATE):
            # The pacer is given the server's own number, not the decision's wait.
            # The latter falls back to the current interval when the server said
            # nothing, and feeding that back in would mean "widen to what it already
            # is" — a throttle that never widens anything.
            widened = self.pacer.throttled(key, diagnosis.retry_after)
            self.memory.record_failure(url, decision.layer, interval=widened)
            self._sleep(decision.wait or widened, abort)
            return

        if decision.move in (Move.ROTATE, Move.RELOCATE):
            self._change_address(decision, key, url, attempt, lease)
            return

        if decision.move is Move.ESCALATE:
            tier = decision.tier or attempt.tier
            around = decision.layer if self.planner.goes_around(tier, decision.layer) else None
            attempt.move_to(tier, around)
            return

        if decision.wait:
            self._sleep(decision.wait, abort)

    def _change_address(
        self, decision: Decision, key: str, url: str, attempt: Attempt, lease: ExitLease
    ) -> None:
        """Leave *lease* behind, with everything that was bound to it."""
        self.exits.rotate(key, decision.layer, blamed=lease)
        # Named only where it changes, so that a way around a check is kept on the next address
        attempt.new_address(decision.tier if decision.tier != attempt.tier else "")
        with self._lock:
            # The identity and anything bound to it belong to the old address.
            # Dropping them here is what makes the next attempt a clean visitor
            # rather than the previous one wearing a new address. Only the old
            # address's: another request may have moved the origin already, and
            # the identity held by now can carry a clearance earned on the new one.
            held = self._identities.get(key)
            if held is not None and held.exit_id == lease.exit_id:
                del self._identities[key]
        # The cookies too. One the site set on the old address, presented from
        # the new one, tells it the two are the same visitor.
        self._forget_site_cookies(url)
        if decision.move is Move.RELOCATE:
            # The layer was found binding on the address just left. Kept, it would
            # start every later request at the browser, on an address that may
            # never be challenged.
            self.memory.forget_binding(url)

    def _stop(self, url: str, decision: Decision, attempt: Attempt) -> Blocked:
        layer = decision.layer
        if layer is not None and is_impassable(layer):
            return Impassable(layer, decision.reason, url)
        # A layer of None is carried through rather than substituted. Standing in
        # layer 15 for "nothing to attribute" turned a mistyped proxy token into
        # "L15 Operator edge code", which reads as the site's Worker refusing us.
        return Exhausted(
            layer,
            decision.reason,
            url,
            wants_person=attempt.wants_person,
            hint=decision.hint or attempt.hint,
            trail=attempt.trail(),
            browsed=attempt.browsed,
        )

    def _met_in_browser(
        self, met: Diagnosis, solver: BrowserSolver, seconds: float
    ) -> Tuple[Diagnosis, str]:
        """What stood in the way of a render, in the words of a solve that met the same.

        Returns:
            The diagnosis with those words, and what to change about it.
        """
        if met.action is not Action.SOLVE:
            detail = f"the browser was not given the page: {met.detail}"
            return replace(met, detail=detail), ""
        said, hint = unpassed(
            seconds=seconds,
            wants_person=met.wants_person,
            attended=bool(getattr(solver, "interactive", False)),
            ticks=bool(getattr(solver, "tick", False)),
        )
        return replace(met, detail=said), hint

    def _turned_away(
        self,
        url: str,
        key: str,
        met: Diagnosis,
        decision: Decision,
        attempt: Attempt,
        said: str = "",
    ) -> Blocked:
        """The error of a render that the site refused, the same as a request would have got.

        Args:
            said: The solver's own words for a visit that it failed itself. Whoever wrote the
                selector finds them in the trail.
        """
        if met.action is Action.BACKOFF:
            # Whatever comes next to this site goes out slower, a page or a render.
            widened = self.pacer.throttled(key, met.retry_after)
            self.memory.record_failure(url, met.layer, interval=widened)
        if met.layer is not None and is_impassable(met.layer):
            return Impassable(met.layer, decision.reason, url)
        return Exhausted(
            met.layer,
            decision.reason,
            url,
            wants_person=met.wants_person,
            hint=decision.hint or attempt.hint,
            trail=" | ".join(filter(None, (attempt.trail(), said))),
            browsed=True,
        )

    def _accept(
        self,
        url: str,
        key: str,
        profile: OriginProfile,
        response: requests.Response,
        *,
        tier: str,
        navigation: bool,
    ) -> requests.Response:
        # The tier that actually worked, not the one remembered from last time.
        # Recording the stale value is how a run that escalated to a browser starts
        # from scratch on every subsequent run.
        #
        # Guarded on the status because an unattributed 4xx also arrives as ACCEPT: a
        # site answering 439 to everything used to set the tier, add a success and zero
        # the consecutive failures, teaching memory that whatever it just tried works.
        # A 3xx counts as reached — it is a real answer through this tier — so the bar
        # is "the site responded", not "the response was 200".
        if response.status_code < 400:
            # `eased` rather than `interval_for`, so a run of successes is what walks a
            # throttled origin back towards its target. Reporting the interval without
            # narrowing it made the widening permanent and the profile's decay a no-op.
            self.memory.record_success(url, tier=tier, interval=self.pacer.eased(key))
        elif response.status_code in _HOSTILE_STATUSES:
            self.memory.record_failure(url, None)
        if navigation:
            self.trail.record(response.url or url)
            self.last_url = response.url or url
        self._note_validators(url, profile, response)
        if response.status_code == 200:
            self._inspect_content(url, key, profile, response)
        if self.config.raise_for_status:
            response.raise_for_status()
        return response

    def _note_validators(
        self,
        url: str,
        profile: OriginProfile,
        response: requests.Response,
    ) -> None:
        """Keep what would let this endpoint answer 304, for a caller that asks.

        Only for responses this library parses. A download's validators are just as
        valid, but the store is bounded per origin and one page can be twenty images —
        so recording those would evict the pages, which are what a caller revalidates.
        A 304 carries no content type and is kept regardless: it is the answer to a
        revalidation, and its headers refresh the pair that produced it.
        """
        if response.status_code not in (200, 304):
            return
        content_type = response.headers.get("content-type", "").lower()
        if content_type and not any(token in content_type for token in _TEXTUAL):
            return
        changed = profile.note_validators(
            url,
            etag=response.headers.get("etag", ""),
            last_modified=response.headers.get("last-modified", ""),
        )
        if changed:
            self.memory.touch()

    def _inspect_content(
        self,
        url: str,
        key: str,
        profile: OriginProfile,
        response: requests.Response,
    ) -> None:
        """Learn from the page, and check it is not decoy material.

        The check has to happen on the way out rather than on demand, because the
        layer it defends against produces no error: a caller who has to remember to
        ask will find out from a poisoned dataset instead.
        """
        if not self.config.guard_topic:
            return
        content_type = response.headers.get("content-type", "").lower()
        if content_type and not any(token in content_type for token in _TEXTUAL):
            return
        self._inspect_text(url, key, profile, self._peek(response))

    def _refuse_known_decoy(self, url: str, profile: OriginProfile) -> None:
        """Stop a retrieval of a URL an earlier run judged a decoy, under `raise` only.

        `warn` records and reports; it does not refuse. The distinction matters because
        the guard learns an origin's topic from whatever it has seen, so a novel whose
        prose shares little vocabulary with its own table of contents reads as off-topic
        — and under a mode named "warn" that turned into a permanent refusal of pages
        the caller had already read successfully.

        Only a retrieval the caller asked for by name is exempt. `links` still drops
        recorded decoys, because there the URL is one this package proposed and the
        whole point of the record is not to propose it again.
        """
        if self.config.on_decoy != "raise" or not profile.is_decoy(url):
            return
        raise Poisoned(url, "this URL was recorded as decoy content on an earlier run")

    def _inspect_text(
        self,
        url: str,
        key: str,
        profile: OriginProfile,
        text: str,
    ) -> None:
        """The decoy check itself, on text from wherever it came from."""
        if not self.config.guard_topic or not text:
            return

        guard = self._guard(key)
        suspicion = guard.suspect(_visible_text(text, self.parser))
        if suspicion is None:
            guard.learn(_visible_text(text, self.parser))
            return

        profile.note_decoy(url)
        self.memory.touch()
        if self.config.on_decoy == "raise":
            raise Poisoned(url, suspicion)
        if self.config.on_decoy == "warn":
            logger.warning("%s may be decoy content: %s", url, suspicion)

    # -- state -------------------------------------------------------------------------

    def _tier(self, name: str) -> Tier:
        found = self._tiers.get(name)
        if found is None:
            # The planner only names capabilities that were built from the same
            # config, so this is a wiring bug rather than a runtime condition.
            raise KeyError(f"no tier named {name!r}; built {sorted(self._tiers)}")
        return found

    def _identity(self, key: str, lease: ExitLease) -> Identity:
        with self._lock:
            held = self._identities.get(key)
            if held is None or held.exit_id != lease.exit_id:
                held = Identity(impersonate=self.config.profile(), exit_id=lease.exit_id)
                # As the browser left it, when it earned what is remembered from this same
                # address. A new process would otherwise refuse its own clearance, and ask a
                # browser, or a person, for another one.
                kept = self._remembered(self.memory.profile(key))
                if kept is not None and kept.usable_by(held.pin(kept.user_agent)):
                    held = held.pin(kept.user_agent)
                self._identities[key] = held
            return held

    def _guard(self, key: str) -> TopicGuard:
        with self._lock:
            found = self._guards.get(key)
            if found is None:
                found = TopicGuard()
                self._guards[key] = found
            return found

    def _forget_site_cookies(self, url: str) -> None:
        """Drop what *url*'s site has set in the jar, keeping what the caller put there.

        A cookie from :meth:`set_cookie` is the caller's own, a login more often than
        not, and it names the account whatever address it arrives from. Losing it on a
        rotation would turn a refused address into a logged-out crawl.
        """
        host = urlsplit(url).hostname or ""
        if not host:
            return
        with self._lock:
            kept = list(self._own_cookies.items())
        for jar in self._jars:
            try:
                jar.clear_cookies(host)
                for (domain, name), value in kept:
                    if jar in self._cookie_jars_for(name):
                        jar.set_cookie(name, value, domain=domain)
            except NotImplementedError:
                # A transport with no jar of its own has nothing to forget.
                continue

    def _cookie_jars_for(self, name: str) -> List[Transport]:
        """The jars a cookie of the caller's own goes into.

        All of them, unless it is a site's pass for a browser, such as the ``cf_clearance``
        out of somebody's developer tools. That one is the profile's alone: sent under a
        name that claims no browser, it is a clearance presented by another client than
        the one that earned it.
        """
        if passes([name]):
            return [self.transport]
        return list(self._jars)

    def _remember_clearance(self, origin: str, clearance: Clearance) -> None:
        profile = self.memory.profile(origin)
        profile.remember_clearance(clearance)
        self.memory.touch()

    def _clearance_accepted(self, profile: OriginProfile, used: Clearance) -> None:
        if used.accepted or not used.is_same_as(self._remembered(profile)):
            return
        profile.remember_clearance(replace(used, accepted=True))
        self.memory.touch()

    def _clearance_refused(self, profile: OriginProfile, used: Clearance) -> None:
        """Learn from a challenge that came back to a request with a clearance on it.

        The cookie can say it is good for a year, and the site decides when it is not. Kept,
        it would be sent until that date, with the browser never asked for another.

        One that never worked is a different matter. Another from the same browser would be
        refused as well, and if a person passes the checks here, each request would put a
        window in front of them. It is kept for as long as one without a date, so that the
        browser is asked again at some point, but not for every page of a book.
        """
        kept = self._remembered(profile)
        if kept is None or not used.is_same_as(kept):
            # Replaced while this request was on its way, by one that may well be good.
            return
        if kept.accepted:
            logger.debug("the clearance of %s has ended", kept.origin)
            profile.remember_clearance(None)
        else:
            until = kept.issued_at + CLEARANCE_FALLBACK_TTL
            profile.remember_clearance(replace(kept, expires_at=min(kept.expires_at, until)))
        self.memory.touch()
        self.state.solves.forget(kept)

    @staticmethod
    def _remembered(profile: OriginProfile) -> Optional[Clearance]:
        """The clearance of *profile* for whichever scheme it was earned on."""
        return profile.clearance_for("https:")

    def _call(
        self,
        method: str,
        url: str,
        *,
        identity: Identity,
        lease: ExitLease,
        profile: OriginProfile,
        headers: Optional[Mapping[str, str]],
        timeout: Any,
        navigation: bool,
        options: Dict[str, Any],
        signal: AbortSignal,
        away: bool = False,
        as_browser: bool = True,
    ) -> Call:
        """Assemble one attempt.

        Args:
            away: The request has followed a script redirect off the site it was
                written for. The caller's headers are cut down to what describes a
                browser and no clearance is attached, since both belong to that site.
            as_browser: Whether the tier sending this claims to be a browser. One that
                does not is given no referrer or fetch metadata, which only a browser
                sends, and no clearance, which is another client's.
        """
        trail = self.trail.headers(url, navigation=navigation) if as_browser else {}
        merged: Dict[str, str] = {}
        merged.update({key.lower(): value for key, value in self.headers.items()})
        merged.update(trail)
        for key, value in (headers or {}).items():
            merged[key.lower()] = value
        if away:
            # The trail's own are put back over the cut: they were worked out for this
            # address, where a caller's Referer was written for the one left behind.
            merged = {**portable_headers(merged), **trail}

        clearance = None if away or not as_browser else profile.clearance_for(extract_base(url))
        if clearance is not None and not clearance.usable_by(identity):
            # Kept out of the call rather than sent and rejected. A clearance under
            # the wrong identity produces a challenge, and a challenge here would
            # read as the solver having failed.
            logger.debug("dropping clearance for %s: %s", url, clearance.why_not(identity))
            clearance = None

        return Call(
            method=method,
            url=url,
            identity=identity,
            headers=merged,
            proxies=lease.proxies,
            # Deferred, not resolved here: a pool has to be asked which of its
            # instances this session is on, and all but the browser tier gets through
            # without ever needing to know.
            browser_proxy=lambda: self.exits.browser_proxy(lease),
            clearance=clearance,
            timeout=timeout if timeout is not None else self.config.timeout,
            options=options,
            signal=signal,
        )

    def _context(
        self, key: str, profile: OriginProfile, attempt: Attempt, url: str, lease: ExitLease
    ) -> Context:
        return Context(
            tier=attempt.tier,
            attempt=attempt.number,
            exit_reach=self.exits.reach(key),
            consecutive_failures=profile.consecutive_failures,
            rotations=attempt.rotations,
            warmed=not needs_warmup(url, profile.warmed_at, self.config.pacing),
            interval=self.pacer.interval_for(key),
            can_rotate=self.exits.can_rotate(key),
            can_improve=self.exits.can_improve(key, lease),
            tried=frozenset(attempt.tried),
        )

    def _warmup(self, url: str, abort: Optional[AbortSignal] = None) -> None:
        """Visit the origin's homepage, the way a visitor would have arrived."""
        home = warmup_url(url)
        logger.debug("warming up %s before %s", home, url)
        try:
            self.fetch("GET", home, navigation=True, signal=abort)
        except (Blocked, Poisoned, requests.HTTPError) as exc:
            # A homepage that will not load is worth knowing about but is not
            # itself the failure: the deep page may still work, and refusing to
            # try would turn a soft signal into a hard stop.
            logger.debug("warm-up of %s failed: %s", home, exc)
        self.memory.mark_warmed(url)

    # -- helpers ------------------------------------------------------------------------

    def _sleep(self, seconds: float, abort: Optional[AbortSignal] = None) -> None:
        remaining = max(0.0, seconds)
        while remaining > 0:
            self._check_signal(abort)
            step = min(0.25, remaining)
            time.sleep(step)
            remaining -= step

    def _check_signal(self, abort: Optional[AbortSignal] = None) -> None:
        if (abort or self.signal).is_set():
            raise Aborted("aborted by signal")

    @staticmethod
    def _peek(response: requests.Response) -> str:
        """A bounded, decoded prefix of the body, safe on binary content."""
        try:
            raw = response.content[:_PEEK_BYTES]
        except Exception:  # noqa: BLE001 - a consumed or broken stream is not fatal here
            return ""
        return raw.decode(response.encoding or "utf-8", "ignore")

    @staticmethod
    def _sent_user_agent(response: requests.Response, call: Call) -> str:
        sent = getattr(response.request, "headers", None) or {}
        return str(sent.get("user-agent") or sent.get("User-Agent") or call.identity.user_agent)

    # -- public surface -----------------------------------------------------------------

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self.fetch("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("navigation", False)
        return self.fetch("POST", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("navigation", False)
        return self.fetch("HEAD", url, **kwargs)

    def ping(self, url: str, **kwargs: Any) -> requests.Response:
        """A reachability check. Cheap, but it still counts as a request to the origin."""
        kwargs.setdefault("timeout", 10)
        return self.head(url, **kwargs)

    def submit_form(
        self,
        url: str,
        data: Any = None,
        *,
        json: Any = None,
        multipart: bool = False,
        headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> requests.Response:
        merged = {key.lower(): value for key, value in (headers or {}).items()}
        if multipart and isinstance(data, Mapping):
            fields = {name: (None, str(value)) for name, value in data.items()}
            kwargs["files"] = {**fields, **dict(kwargs.get("files") or {})}
            data = None
        merged.setdefault(
            "content-type",
            "multipart/form-data"
            if multipart
            else "application/x-www-form-urlencoded; charset=UTF-8",
        )
        return self.post(url, data=data, json=json, headers=merged, **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        headers = {"accept": "application/json, text/plain, */*"}
        headers.update({k.lower(): v for k, v in (kwargs.pop("headers", None) or {}).items()})
        kwargs.setdefault("navigation", False)
        return self._data(self.fetch("GET", url, headers=headers, **kwargs))

    def post_json(self, url: str, data: Any = None, **kwargs: Any) -> Any:
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/plain, */*",
        }
        headers.update({k.lower(): v for k, v in (kwargs.pop("headers", None) or {}).items()})
        return self._data(self.post(url, data=data, headers=headers, **kwargs))

    @staticmethod
    def _data(response: requests.Response) -> Any:
        """The JSON of *response*, or an error that has the response, and so the address."""
        try:
            return response.json()
        except requests.exceptions.InvalidJSONError as exc:
            exc.response = response
            raise

    def make_soup(self, data: Any, encoding: Optional[str] = None) -> PageSoup:
        return PageSoup.create(data, encoding, self.parser)

    def get_soup(self, url: str, encoding: Optional[str] = None, **kwargs: Any) -> PageSoup:
        headers = {"accept": PAGE_ACCEPT}
        headers.update({k.lower(): v for k, v in (kwargs.pop("headers", None) or {}).items()})
        response = self.fetch("GET", url, headers=headers, **kwargs)
        return self.make_soup(response, encoding)

    def post_soup(
        self, url: str, data: Any = None, encoding: Optional[str] = None, **kwargs: Any
    ) -> PageSoup:
        response = self.post(url, data=data, **kwargs)
        return self.make_soup(response, encoding)

    def unchanged(self, url: str, *, signal: Optional[AbortSignal] = None) -> bool:
        """Whether *url* still answers with exactly what was seen last time.

        Sends the stored ``ETag``/``Last-Modified`` as validators and reports whether
        the site answered ``304``. Recording them happens on every parsed response;
        *sending* them is only ever this call.

        That asymmetry is the whole design. A ``304`` carries no body and this library
        holds no response cache to replay one from, so revalidating underneath
        :meth:`get_soup` would hand a caller an empty page and a report of nothing
        found — worse than the re-download it saved. The saving here is skipping the
        *work*, not making a retrieval cheaper, so the question has to be asked before
        the work starts.

        ``False`` when nothing has been recorded for *url*, and when the site answered
        with a body: both mean "do the work". A revalidation is a real request to the
        origin, so it is paced like one, and a failure raises rather than reading as
        changed — the crawl that would have followed faces the same site.
        """
        stored = self.memory.profile(url).validators_for(url)
        headers: Dict[str, str] = {}
        if stored.get("etag"):
            headers["if-none-match"] = stored["etag"]
        if stored.get("last_modified"):
            headers["if-modified-since"] = stored["last_modified"]
        if not headers:
            return False
        # Navigation metadata kept: a conditional GET on a page is what a reload
        # sends, and announcing a document fetch as a CORS one is a mismatch for the
        # sake of a referrer entry that costs nothing.
        response = self.fetch("GET", url, headers=headers, signal=signal)
        return response.status_code == 304

    def render(
        self,
        url: str,
        *,
        wait_for: Optional[str] = None,
        timeout: Optional[float] = None,
        signal: Optional[AbortSignal] = None,
    ) -> RenderedPage:
        """Run *url* in the browser and return the HTML it produced.

        For the case where nothing is blocking and the HTML is simply not the
        content: a shell that JavaScript fills in. That is not a detection layer, so
        it is not a tier and no diagnosis leads here — a clearance does not help,
        because plain HTTP carrying the cookie returns the same empty shell. The
        caller knows this about the site; the model cannot infer it.

        Args:
            wait_for: A CSS selector the content is behind. Strongly preferred over
                a fixed delay: without it the only stand-in for "the page has run"
                is time, and the page that needs the longest is the one whose
                selector you know. A list such as ``"#chapters, .chapter-list"``
                ends the wait on whichever shows first.

        Returns:
            The HTML, as a ``str`` that also says what the visit was: ``url`` is where
            the browser ended, and ``calls`` is what the page's own script asked for.
            Look there first on a site that is new. A shell nearly always fills itself
            from an API, and that address is a better source than the page drawn from
            it. Both are empty after a solver of your own that returned a plain ``str``.

        A page that was refused is an error and not a result. It is judged by its status
        and its text as an answer over HTTP is, except where *wait_for* is on it: what was
        asked for is there then, whatever the page came with.

        Where the address may be the reason, the page is asked for from the next one, as
        :meth:`get` does, with the same *timeout* and at most
        :attr:`~scraper.ScraperConfig.max_rotations` times.

        Raises:
            TierUnavailable: No solver is configured, or the configured one cannot
                render. Not a verdict on the site.
            Blocked: The site turned the browser away, with a check it did not get past, too
                many requests, a block or a login. As from :meth:`get`, with the layer. It
                used to come back as the page, or as a *wait_for* that never appeared, which
                reads as a selector that is wrong.
            RenderError: The browser ran and the page never produced *wait_for*. Its
                message says what the page held where a bundled browser can tell, and
                ``status`` what the page came with.
            SolveError: The browser broke off, or none could be started.
        """
        _require_web_address(url)
        solver = self.config.browser
        if solver is None:
            raise TierUnavailable(
                "render",
                "the page has to be opened in a browser, and there is none to use",
                url,
                hint="Set ScraperConfig.browser to a browser solver",
            )

        abort = combine(self.signal, signal)
        self._check_signal(abort)
        key = self.memory.key(url)
        profile = self.memory.profile(url)
        self.pacer.resume(key, profile.interval)
        self._refuse_known_decoy(url, profile)

        extra: Dict[str, Any] = {}
        if getattr(solver, "cancellable", False):
            extra["signal"] = abort
        budget = timeout if timeout is not None else self.config.solve_timeout
        attempt = Attempt(tier="render")
        turned_away: Optional[Blocked] = None

        while True:
            lease = self.exits.lease(key)
            identity = self._identity(key, lease)
            # Not `lease.proxies`: a pool endpoint carries a credential a browser cannot
            # send. Unlike a solve, nothing here is bound to the address afterwards — but
            # the browser still has to be launchable, and it is the pool that knows which
            # of its addresses one can be pointed at.
            proxy = self.exits.browser_proxy(lease)
            if proxy is None:
                raise turned_away or TierUnavailable("render", NO_BROWSER_ADDRESS, url)
            if self.config.public_only:
                # The address asked for, before a browser is started for it. Where the
                # browser ended is checked once it is done.
                require_public(url, resolve=not proxy)
            html, met, cause = "", None, None
            try:
                with self._paced(key, abort):
                    html = solver.render(
                        url,
                        wait_for=wait_for,
                        proxy=proxy,
                        profile_dir=profile_dir_for(self.config.profile_root, identity.exit_id),
                        timeout=budget,
                        **extra,
                    )
            except PageNotLoaded as error:
                error.url = error.url or url
                if not proxy:
                    raise
                # Evidence about the exit, as where a request died in it.
                met, cause = diagnose_transport(error, through_proxy=True), error
            except (RenderError, SolveError) as error:
                error.url = error.url or url
                met, cause = getattr(error, "met", None), error
                if met is None:
                    raise
            landed = str(getattr(html, "url", "") or "")
            if self.config.public_only and landed:
                # The browser follows redirects and runs the page's script by itself, so a
                # public page could send it to a machine on this network, and that machine's
                # page came back as though the site had served it. Too late to stop the
                # visit, but not to keep what it found. A solver that does not say where it
                # ended is not checked here; see `BrowserSolver.render`.
                require_public(landed, resolve=not proxy)
            status = html.status if isinstance(html, RenderedPage) else 0
            if wait_for is None and status:
                # Before the topic guard sees it, which would learn the words of the refusal.
                seen = diagnose(status=status, body=html, url=url, landed=landed)
                met = seen if seen.refused else None
            if met is None:
                break

            if not isinstance(cause, PageNotLoaded):
                met, attempt.hint = self._met_in_browser(met, solver, budget)
            context = self._context(key, profile, attempt, url, lease)
            context.solve_failed = not getattr(solver, "interactive", False)
            decision = self.planner.elsewhere(met, context)
            attempt.note(decision)
            logger.debug("RENDER %s %s", url, decision)
            said = str(cause or "").replace(url, "the page", 1)
            turned_away = self._turned_away(url, key, met, decision, attempt, said)
            if decision.move is Move.STOP:
                raise turned_away from cause
            self._change_address(decision, key, url, attempt, lease)
            attempt.number += 1

        # Nothing is written to `tier` or the success counters. A page the browser
        # rendered is not evidence that the HTTP ladder works, and recording it as one
        # would zero the consecutive failures that promote a diagnosis.
        profile.last_seen = time.time()
        self.memory.touch()
        self.trail.record(url)
        self.last_url = url
        self._inspect_text(url, key, profile, html)
        # A solver of the caller's may hand back a plain `str`. One type for whoever
        # reads `calls`, with nothing in it where the solver said nothing.
        return html if isinstance(html, RenderedPage) else RenderedPage(html)

    def render_soup(self, url: str, **kwargs: Any) -> PageSoup:
        """Render *url* and parse the result. See :meth:`render`."""
        return self.make_soup(self.render(url, **kwargs))

    def get_file(self, url: str, output_file: Any, **kwargs: Any) -> Path:
        """Download *url* to *output_file*, written atomically."""
        target = Path(output_file)
        kwargs.setdefault("navigation", False)
        self.fetch("GET", url, stream_to=target, **kwargs)
        return target

    def get_image(self, url: str, **kwargs: Any) -> Any:
        """Download *url* and return a PIL image. Needs the ``image`` extra."""
        try:
            from PIL import Image, UnidentifiedImageError
        except ImportError as exc:
            raise MissingDependency("image", "decoding an image") from exc

        if url.startswith("data:"):
            return Image.open(BytesIO(base64.b64decode(url.split("base64,")[-1])))
        headers = {"accept": IMAGE_ACCEPT}
        headers.update({k.lower(): v for k, v in (kwargs.pop("headers", None) or {}).items()})
        kwargs.setdefault("navigation", False)
        response = self.fetch("GET", url, headers=headers, **kwargs)
        try:
            return Image.open(BytesIO(response.content))
        except UnidentifiedImageError as exc:
            # Pillow names the buffer in memory, which says nothing of what was served.
            what = response.headers.get("content-type", "").partition(";")[0] or "something"
            error = UnidentifiedImageError(
                f"the answer is no image but {what} of {len(response.content)} bytes"
            )
            error.url = url  # type: ignore[attr-defined]
            raise error from exc

    def links(self, source: Any, base_url: str = "", **kwargs: Any) -> List[Link]:
        """Links from *source* a person could actually click.

        Recorded decoys are dropped as well as hidden ones, so a URL that poisoned
        an earlier run does not come back through the frontier on this one.
        """
        base = base_url or self.last_url or self.origin
        found = safe_links(source, base, **kwargs)
        profile = self.memory.profile(base) if base else None
        if profile is None:
            return found
        return [link for link in found if not profile.is_decoy(link.url)]

    # -- introspection -------------------------------------------------------------------

    def knows(self, url: str) -> OriginProfile:
        """What has been learned about *url*'s origin."""
        return self.memory.profile(url)

    def explain(self, url: str) -> str:
        """A human-readable account of the current strategy for *url*'s origin.

        The counterpart to a good error message: after a run, this is how you see
        which layer the library concluded was binding and why it is spending effort
        where it is.
        """
        profile = self.knows(url)
        key = self.memory.key(url)
        binding = profile.binding
        lines = [f"{key}"]
        if binding is None:
            lines.append("  binding layer : nothing has blocked yet")
        else:
            detail = binding_summary(binding)
            lines.append(f"  binding layer : {binding} ({detail})")
        lines.append(f"  tier          : {profile.tier or 'direct (unproven)'}")
        lines.append(f"  pacing        : {self.pacer.interval_for(key):.1f}s mean interval")
        lines.append(f"  requests      : {profile.successes} ok / {profile.failures} failed")
        clearance = profile.clearance_for(extract_base(url))
        if clearance is None:
            lines.append("  clearance     : none")
        else:
            lines.append(
                f"  clearance     : {max(0.0, clearance.expires_at - time.time()):.0f}s left"
            )
        ladder = " ".join(
            f"{cap.name}({cap.cost})" for cap in self.planner.ladder(self.exits.reach(key))
        )
        lines.append(f"  ladder        : {ladder}")
        # What this origin leaves by, not the best on offer: an origin held on Tor read
        # as "direct" here, which hid the reason it was being refused.
        lines.append(f"  exits         : {self.exits.kind_for(key).value}")
        guard = self._guards.get(key)
        if guard is not None:
            lines.append(f"  topic guard   : {guard.samples} pages learned")
        return "\n".join(lines)

    # -- lifecycle -------------------------------------------------------------------------

    @property
    def cookies(self) -> Any:
        """The transport's cookie jar.

        Read-mostly. A clearance is *not* installed here — it is bound to one
        identity, and a jar outlives identities.
        """
        return self.transport.cookies

    def set_cookie(self, name: str, value: str, domain: str = "") -> None:
        """Install a cookie of the caller's own. It outlives a change of address."""
        with self._lock:
            self._own_cookies[(domain, name)] = value
        for jar in self._cookie_jars_for(name):
            jar.set_cookie(name, value, domain=domain)

    def keep_clearance(self, url: str, earned: SolveResult, *, proxy: Optional[str] = None) -> bool:
        """Use a clearance for *url*'s site that a browser earned outside this scraper.

        Such as the one of a window that somebody signed in with; see :func:`~scraper.sign_in`.

        Args:
            proxy: The address that browser left by, or nothing for this machine's own.

        Returns:
            Whether it is of use here. A clearance is bound to the address it was earned
            from, so it is refused where this site is fetched from another one.
        """
        key = self.memory.key(url)
        lease = self.exits.lease(key)
        if not earned.cleared or self.exits.browser_proxy(lease) != (proxy or ""):
            return False
        with self._lock:
            pinned = self._identity(key, lease).pin(earned.user_agent)
            self._identities[key] = pinned
        origin = extract_base(url)
        clearance = earned.as_clearance(origin, pinned)
        # For the requests too that are waiting for a browser of their own.
        self.state.solves.keep(origin, clearance)
        self._remember_clearance(origin, clearance)
        return True

    def abort(self) -> None:
        """Stop everything in flight, including downloads mid-stream."""
        self.signal.set()

    def close(self) -> None:
        for tier in set(self._tiers.values()):
            try:
                tier.close()
            except Exception:  # noqa: BLE001 - closing must not raise
                logger.debug("tier %s did not close cleanly", tier.name, exc_info=True)
        if self._owns_state:
            # Shared state outlives any one scraper. Flushing another scraper's
            # memory here would be harmless, but closing it is not — and neither is
            # handing back addresses that another scraper is still using.
            self.exits.release_all()
            self.state.close()
        else:
            self.memory.flush()

    def __enter__(self) -> "Scraper":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def binding_summary(layer: Layer) -> str:
    """One line on what *layer* reads and what moves it."""
    from .layers import info

    facts = info(layer)
    return f"reads a {facts.trait.value} property, {facts.stance.value}"


def _declared_length(response: requests.Response) -> int:
    """The body size the response announces, or ``0`` when it does not say."""
    try:
        return max(0, int(response.headers.get("content-length") or 0))
    except (TypeError, ValueError):
        return 0


def _require_web_address(url: str) -> None:
    """Raise unless *url* is one a website is fetched by."""
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        raise NotAWebAddress(url)


def _visible_text(html: str, parser: str) -> str:
    """Text a person would read, with script and style content dropped.

    Feeding raw markup to the topic guard measures the vocabulary of the site's
    JavaScript, which is identical across every page and would make every page look
    on-topic.
    """
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, parser)
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        return soup.get_text(" ", strip=True)
    except Exception:  # noqa: BLE001 - unparseable markup still has words in it
        return html
