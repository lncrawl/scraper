"""What browsers earned for each site, and whose turn it is to start one.

A challenge stops every request that is on its way to a site, whichever scraper sent it. One
browser answers for all of them: the others wait, and use what it earned. When every scraper
kept this to itself, each one started a browser of its own in turn, so a person who had just
passed the check of a site was shown it again, once for each of them.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, NamedTuple, Optional, Tuple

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
    """

    detail: str = "it finished without a clearance cookie"
    refusal: Optional[Diagnosis] = None
    wants_person: str = ""


class Turn:
    """The right to start a browser for one site. Hold :attr:`lock` to use the rest."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self._failed_at = float("-inf")
        self._failed_as: Tuple[str, bool] = ("", False)
        self.why = Unearned()

    def failed(self, exit_id: str, *, interactive: bool, why: Optional[Unearned] = None) -> None:
        """Note that a browser came back from the site with nothing."""
        self._failed_at = time.monotonic()
        self._failed_as = (exit_id, interactive)
        self.why = why or Unearned()

    def failed_since(self, moment: float, exit_id: str, *, interactive: bool) -> bool:
        """Whether that happened after *moment*, to a browser with the same chances.

        Those are the same address, and a person who could have answered if one can now.
        """
        address, person = self._failed_as
        return self._failed_at > moment and address == exit_id and (person or not interactive)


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
