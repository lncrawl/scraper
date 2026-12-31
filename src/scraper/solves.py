"""What browsers earned for each site, and whose turn it is to start one.

A challenge stops every request that is on its way to a site, whichever scraper sent it. One
browser answers for all of them: the others wait, and use what it earned. When every scraper
kept this to itself, each one started a browser of its own in turn, so a person who had just
passed the check of a site was shown it again, once for each of them.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, NamedTuple, Optional, Tuple, Type

from .browser import SolveError, SolverUnavailable
from .diagnosis import Diagnosis
from .identity import Clearance, Identity

MAX_HELD = 64
"""Origins to keep a solved clearance in memory for.

Nothing else removes the entry of a site that is not asked again. The cap is a backstop;
expiry does the real work.
"""


class Unearned(NamedTuple):
    """Why a browser came back with nothing, for the requests that waited for it.

    Not the error it was raised as. A turn lives as long as the scrapers do, and an error holds
    on to every frame it passed through.

    Args:
        fault: The kind of error, where it was the browser that failed and not the check.
    """

    detail: str = "the browser was given no pass"
    refusal: Optional[Diagnosis] = None
    wants_person: str = ""
    hint: str = ""
    fault: Optional[Type[SolveError]] = None


class Turn:
    """The right to start a browser for one site. Hold :attr:`lock` to use the rest."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self._failed_at = float("-inf")
        self._failed_as: Tuple[str, bool] = ("", False)
        self._broke = 0
        self.why = Unearned()

    def failed(self, exit_id: str, *, interactive: bool, why: Optional[Unearned] = None) -> None:
        """Note that a browser came back from the site with nothing."""
        self._failed_at = time.monotonic()
        self._failed_as = (exit_id, interactive)
        self.why = why or Unearned()
        if self.why.fault is None:
            self._broke = 0

    def broke(self, exit_id: str, *, interactive: bool, why: Unearned) -> None:
        """Note that the browser failed by itself, before it could say how the check ended.

        One that does not start will not start for the next request either, so those that wait
        are told at once. One that broke off may have been unlucky: the next request tries once
        more, and only a second time in a row is told to the rest. Each used to start its own,
        so a browser that kept breaking was started once for every request that waited.
        """
        self._broke += 1
        if why.fault is SolverUnavailable or self._broke > 1:
            self.failed(exit_id, interactive=interactive, why=why)

    def worked(self) -> None:
        """Note that a browser came back with a pass."""
        self._broke = 0

    def failed_since(self, moment: float, exit_id: str, *, interactive: bool) -> bool:
        """Whether that happened after *moment*, to a browser with the same chances.

        Those are the same address, and a person who could have answered if one can now. Where no
        browser starts, neither of the two makes a difference.
        """
        if self._failed_at <= moment:
            return False
        address, person = self._failed_as
        if self.why.fault is SolverUnavailable:
            return True
        return address == exit_id and (person or not interactive)


class Solves:
    """The clearances in use, by origin. Shared by every scraper of one state."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # never held while a browser runs
        self._held: Dict[str, Clearance] = {}
        self._turns: Dict[str, Turn] = {}

    def turn(self, origin: str) -> Turn:
        with self._lock:
            return self._turns.setdefault(origin, Turn())

    def get(self, origin: str, identity: Identity) -> Optional[Clearance]:
        """The clearance of *origin*, if *identity* can use it once it has its User-Agent."""
        with self._lock:
            held = self._held.get(origin)
        if held is None or not held.usable_by(identity.pin(held.user_agent)):
            return None
        return held

    def keep(self, origin: str, clearance: Clearance) -> None:
        with self._lock:
            for old in [key for key, held in self._held.items() if held.expired]:
                del self._held[old]
            self._held.pop(origin, None)
            while len(self._held) >= MAX_HELD:
                self._held.pop(next(iter(self._held)))
            self._held[origin] = clearance

    def forget(self, clearance: Clearance) -> None:
        """Stop handing out *clearance*, which the site has refused."""
        with self._lock:
            for origin in [key for key, held in self._held.items() if clearance.is_same_as(held)]:
                del self._held[origin]
