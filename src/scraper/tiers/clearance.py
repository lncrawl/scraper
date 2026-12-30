"""Solve once with a real browser, then reuse on the cheap transport.

This is the dominant production pattern for a challenged site, and its correctness
rests on one fact: a clearance is bound to the address, User-Agent and TLS
fingerprint that earned it. So the browser and the requests that follow are not two
independent things that happen to run in sequence — they are one identity, and the
solve is an expensive way of upgrading it.

Which is why this tier does not own a transport. It owns a *solver*, and delegates
every actual request to the direct tier. The alternative shape, where the browser
tier fetches pages itself, both wastes a browser on pages that no longer need one
and quietly allows the solve and the fetch to run on different identities.

The failure this structure makes impossible is worth naming, because it is the usual
way the pattern is implemented wrong: solving on one exit and fetching from another
produces a clearance that is rejected on first use, which reads as "the solver does
not work" and leads to re-solving forever.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

import requests

from ..browser import BrowserSolver, profile_dir_for
from ..exceptions import SolveRefused, TierUnavailable
from ..identity import Clearance, Identity
from ..solves import Solves, Unearned
from ..utils.address import require_public
from ..utils.signals import AbortSignal, holding
from ..utils.url_tools import extract_base
from .base import Call, Tier
from .direct import DirectTier

logger = logging.getLogger(__name__)


class ClearanceTier(Tier):
    """Obtains a clearance with a browser, then serves through :class:`DirectTier`.

    Args:
        solver: What drives the browser.
        direct: The tier every request actually goes through, before and after the
            solve.
        store: Called with each new clearance so it outlives the process. A solve
            is the most expensive thing this library does, and repeating it every
            run is the difference between one browser launch and one per session.
        profile_root: Root for per-address browser profile directories. One
            directory per exit, because cookie and session age are behavioural
            signals and they belong to the address that accrued them.
        solve_timeout: How long to let a browser work before giving up.
        interactive_solve_timeout: The budget instead of *solve_timeout* when the
            solver says a person can reach its window.
        public_only: Refuse to open a browser on an address on this machine or its
            network. The browser goes first and the transport's own check comes after
            it, so without this one a page could still point the solver there.
        solves: What browsers earned already, and whose turn it is. Tiers that serve the
            same sites share one, so that one browser answers for all of them.
    """

    name = "clearance"

    def __init__(
        self,
        solver: BrowserSolver,
        direct: DirectTier,
        *,
        store: Optional[Callable[[str, Clearance], None]] = None,
        profile_root: Optional[Path] = None,
        solve_timeout: float = 90.0,
        interactive_solve_timeout: float = 300.0,
        public_only: bool = False,
        solves: Optional[Solves] = None,
    ) -> None:
        self.solver = solver
        self.direct = direct
        self.public_only = public_only
        self._store = store
        self._profile_root = profile_root
        self._solve_timeout = solve_timeout
        self._interactive_solve_timeout = interactive_solve_timeout
        self._solves = solves if solves is not None else Solves()
        self._lock = threading.Lock()

    def send(self, call: Call) -> requests.Response:
        return self.direct.send(self._cleared(call))

    @contextmanager
    def stream(self, call: Call) -> Iterator[Tuple[requests.Response, Iterator[bytes]]]:
        with self.direct.stream(self._cleared(call)) as pair:
            yield pair

    def close(self) -> None:
        self.solver.close()

    # -- the solve ------------------------------------------------------------------

    def _cleared(self, call: Call) -> Call:
        """Return *call* carrying a clearance valid for its identity."""
        existing = call.clearance
        if existing is not None and existing.usable_by(call.identity):
            return call

        if existing is not None:
            logger.debug("re-solving %s: %s", call.url, existing.why_not(call.identity))

        clearance, identity = self.solve(
            call.url,
            call.identity,
            proxies=call.proxies,
            browser_proxy=call.browser_proxy,
            signal=call.signal,
        )
        call.clearance = clearance
        # The identity changed, because the browser's User-Agent is now part of it.
        # Handing back the old one would send the clearance under a token it was not
        # issued for, which is the exact mismatch this tier exists to prevent.
        call.identity = identity
        return call

    def solve(
        self,
        url: str,
        identity: Identity,
        *,
        proxies: Optional[dict] = None,
        browser_proxy: Optional[Callable[[], Optional[str]]] = None,
        signal: Optional[AbortSignal] = None,
    ) -> Tuple[Clearance, Identity]:
        """Run the browser and return the clearance with the identity it belongs to.

        One browser at a time per site, whichever scraper of the shared state asked, and
        those that waited for it take its answer. Per tier too: two browsers racing for
        one profile directory corrupt it, and the profile is what carries accumulated
        history forward.

        *signal* ends the wait for that turn, and the solve itself where the solver is
        :attr:`~scraper.BrowserSolver.cancellable`.
        """
        asked = time.monotonic()
        origin = extract_base(url)
        proxy = self._browser_address(url, proxies, browser_proxy)
        if self.public_only:
            require_public(url, resolve=not proxy)

        turn = self._solves.turn(origin)
        with holding(turn.lock, signal):
            # Another request may have solved this origin while this one waited, and
            # a solve is expensive enough that checking is worth the branch.
            held = self._solves.get(origin, identity)
            if held is not None:
                return held, identity.pin(held.user_agent)

            # Only the budget is decided here. A solver may open its window at the start,
            # at the end, or not at all — an `auto` one shows it only after an unattended
            # attempt has failed — so announcing it from out here would have been a guess,
            # and usually a wrong one. The solver says so at the moment it opens one.
            interactive = bool(getattr(self.solver, "interactive", False))
            # Another address may do better for a browser that was alone. Not for a person,
            # who would be shown one window after the other.
            nothing_earned = TierUnavailable if interactive else SolveRefused
            if turn.failed_since(asked, identity.exit_id, interactive=interactive):
                # Somebody who closed the window would otherwise get the next one, once for
                # each request that was waiting. With the reason: these fail for the same one.
                why = turn.why
                raise nothing_earned(
                    self.name,
                    f"the browser that this request waited for: {why.detail}",
                    url,
                    refusal=why.refusal,
                    wants_person=why.wants_person,
                )
            extra: Dict[str, Any] = {}
            if getattr(self.solver, "cancellable", False):
                extra["signal"] = signal
            with holding(self._lock, signal):
                result = self.solver.solve(
                    url,
                    proxy=proxy,
                    profile_dir=profile_dir_for(self._profile_root, identity.exit_id),
                    timeout=(
                        self._interactive_solve_timeout if interactive else self._solve_timeout
                    ),
                    **extra,
                )
            if not result.cleared:
                said = f"{self.solver.name} finished without a clearance cookie"
                if result.refusal is not None:
                    # What it was shown instead. "Without a clearance cookie" was all that a site
                    # which wanted fewer requests came to, and a solver was looked at for it.
                    said = f"{self.solver.name} was not given the page: {result.refusal.detail}"
                elif interactive and result.wants_person:
                    said += f": nobody passed the check of {result.wants_person} in its window"
                elif result.pending and not interactive:
                    # Found live: "without a clearance cookie" was all that nine hosts in a row
                    # said, and each was showing a box to tick. More time changes nothing there.
                    said = (
                        f"{self.solver.name} was still at the check when its "
                        f"{self._solve_timeout:.0f}s ran out"
                    )
                    if result.wants_person:
                        # Neither time nor a tick is what this one waits for, so neither is
                        # advised.
                        said = (
                            f"{self.solver.name} was shown the check of {result.wants_person}, "
                            "which asks for something only a person can do, such as picking a "
                            "picture. Let the solver open a window for a person, or ask from "
                            "another address"
                        )
                    elif getattr(self.solver, "tick", False):
                        said += (
                            ", and ticking its box did not open it. A window for a person "
                            "may, or another address"
                        )
                    else:
                        said += (
                            ". It may be waiting for a click, which a hidden browser gives "
                            "only when told to (`tick`). Otherwise let the solver open a "
                            "window for a person, or ask from another address"
                        )
                why = Unearned(said, result.refusal, result.wants_person)
                turn.failed(identity.exit_id, interactive=interactive, why=why)
                raise nothing_earned(
                    self.name,
                    said,
                    url,
                    refusal=result.refusal,
                    wants_person=result.wants_person,
                )
            clearance = result.as_clearance(origin, identity)
            if clearance.expired:
                raise TierUnavailable(
                    self.name,
                    f"{self.solver.name} returned a clearance that had already expired",
                    url,
                )
            pinned = identity.pin(result.user_agent)
            self._solves.keep(origin, clearance)

        if self._store is not None:
            self._store(origin, clearance)
        logger.info(
            "solved %s with %s; clearance valid for %.0fs on %s",
            origin,
            self.solver.name,
            max(0.0, clearance.expires_at - clearance.issued_at),
            pinned.describe(),
        )
        return clearance, pinned

    def _browser_address(
        self,
        url: str,
        proxies: Optional[dict],
        resolve: Optional[Callable[[], Optional[str]]],
    ) -> Optional[str]:
        """Where the browser leaves from, or a refusal to launch one.

        The lease's own proxy URL is not always usable: a pool endpoint carries the
        session key as userinfo and no browser can send one. Asking the exit pool is
        what turns that into a credential-free address *on the same instance*, which
        is the part that matters — an address that merely works would earn a
        clearance the requests replaying it cannot use.

        So when there is no such address, this tier is unavailable rather than
        launched anyway. Solving from somewhere the clearance will not be replayed
        from produces a cookie rejected on first use, which reads as a broken solver
        and provokes re-solving forever.
        """
        if resolve is None:
            # Nobody offered to answer — `solve()` called directly, or a caller
            # assembling its own Call. The lease URL is the honest best guess, and
            # `chrome_proxy` refuses it if it carries a credential.
            return (proxies or {}).get("https") or (proxies or {}).get("http")
        address = resolve()
        if address is None:
            raise TierUnavailable(
                self.name,
                "no address a browser can leave by: this exit needs a credential and a "
                "browser cannot send one",
                url,
            )
        return address
