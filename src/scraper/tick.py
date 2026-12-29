"""Ticking the box of a check, in the browser a solver is already driving.

Layers 9, 10 and 13 show the same widget. To most visitors it passes by itself. To an address
it does not trust it shows a box, "Verify you are human", and waits. Measured from one
datacentre address, on a site under Under Attack Mode: a hidden browser with the debugging pipe
attached, a hidden one with nothing attached and an ordinary window that nobody touched were
all still at the box after 40 to 60 seconds, and a clock that matched the exit changed nothing.
A person who ticked it was through in 16 seconds.

**A click sent over the pipe passes it.** Same site, same address, same hidden browser: the
pointer was moved to the box and pressed with ``Input.dispatchMouseEvent``, and the page was
open two seconds later, four times of four. So did the pointer of the machine itself in a window
that nothing was attached to, two of two, which needs a screen and takes the pointer from
whoever is using it. The pipe needs neither, so that is the one built here.

**Where the box is comes from the page's structure, not from a picture of it.** The widget is a
frame from Cloudflare's own host inside a closed shadow root, which no script of the page can
see into and the protocol can. Its place in the page is the frame's box, and the box to tick
sits at a fixed place in a frame of the usual size. A frame of any other shape is left alone:
its layout was not measured, and a click beside the box is a click that a person does not make.

**It is off unless asked for** (``CdpSolver(tick=True)``), because it is the one thing in this
library that answers a question meant for a person. Everything else here is a real browser
being a browser. Nothing is computed, and no answer is made up: the browser runs the check as
it would for anyone, and the box is pressed. That is why this is not the in-process solving
that was removed in 1.0, which stays removed.

The same commands are the reason a person's window is left alone. With the pipe attached a pass
that a person made in a visible window started over (:mod:`scraper.window`), so that window
still has nothing attached and is not ticked from here.

This module is the judgement only: which frame, where in it, and when. It asks nothing of a
browser, so it is tested without one. :mod:`scraper.cdp` has the commands.
"""

from __future__ import annotations

import random
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

Point = Tuple[float, float]

CHECK_HOST = "challenges.cloudflare.com"
"""Where the widget's frame is loaded from, on every site that shows it."""

_USUAL_HEIGHT = (60.0, 75.0)
_USUAL_WIDTH = 280.0
"""The widget as it was measured: 300 by 65, and as wide as its container where a site lets it.

The compact one is 150 by 140 with the box elsewhere, and was not measured."""

_BOX_FROM_LEFT = 21.0
"""CSS pixels from the frame's left edge to the middle of the box. It spans 9 to 33."""

STEADY = 4.0
"""Seconds the widget has to have been in one place before it is ticked.

It tries by itself first, and shows the box only once that has failed. Ticked at four seconds
and after, it passed. Sooner was not tried: a click on a widget that is still thinking is a
click on nothing."""

AGAIN = 8.0
"""Seconds after a tick before the next. A pass took two."""

TICKS = 2
"""How often one check is ticked. One that was pressed twice and is still up wants more than
a click, and more of them is the one thing here that looks like a machine."""

LOOK_EVERY = 1.0
"""Seconds between two looks for the box."""

_STEPS = 25


def check_frames(root: Dict[str, Any]) -> List[int]:
    """The widget's frames in a document, as the ``backendNodeId`` of each.

    Args:
        root: What ``DOM.getDocument`` returns as ``root``, asked for to its full depth and
            through shadow roots, which is where Cloudflare's own page keeps the frame.
    """
    found: List[int] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if str(node.get("nodeName") or "").upper() == "IFRAME":
            flat = node.get("attributes") or []
            source = dict(zip(flat[::2], flat[1::2])).get("src", "")
            if _is_check(str(source)) and isinstance(node.get("backendNodeId"), int):
                found.append(node["backendNodeId"])
        stack.extend(node.get("children") or [])
        stack.extend(node.get("shadowRoots") or [])
        # Not `contentDocument`. What is inside the widget is not looked at.
    return found


def _is_check(source: str) -> bool:
    # The host and nothing after it: an address that only mentions the name is another site's.
    rest = source.partition("://")[2]
    return rest.partition("/")[0].lower() == CHECK_HOST


def box_in(left: float, top: float, width: float, height: float) -> Optional[Point]:
    """The middle of the box to tick, in a widget frame at this place. ``None`` if not known.

    A frame that has not been laid out yet is 0 by 0, and is among those.
    """
    low, high = _USUAL_HEIGHT
    if width < _USUAL_WIDTH or not low <= height <= high:
        return None
    return (left + _BOX_FROM_LEFT, top + height / 2)


def way_to(end: Point, *, rng: Optional[random.Random] = None) -> List[Point]:
    """The points a pointer passes on its way to *end*, the last of them *end* itself.

    From somewhere up and to the right, slow at both ends. This is what was measured, and not
    a claim that it is needed: a press with no movement before it was not tried.
    """
    rng = rng or random.Random()
    start = (end[0] + rng.uniform(120, 260), max(1.0, end[1] - rng.uniform(60, 140)))
    points: List[Point] = []
    for step in range(1, _STEPS + 1):
        share = step / _STEPS
        eased = share * share * (3 - 2 * share)
        points.append(
            (start[0] + (end[0] - start[0]) * eased, start[1] + (end[1] - start[1]) * eased)
        )
    return points


class Ticker:
    """When to tick the box of one check. One per solve.

    Args:
        clock: Seconds that only go forward. For tests.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._box: Optional[Point] = None
        self._since = 0.0
        self._not_before = 0.0
        self._looked: Optional[float] = None
        self.ticks = 0

    def looking(self) -> bool:
        """Whether it is time to look for the box again. A ``True`` counts as a look.

        A look reads the whole document, and a page that is being rendered is asked about
        four times a second.
        """
        now = self._clock()
        if self.ticks >= TICKS or (self._looked is not None and now - self._looked < LOOK_EVERY):
            return False
        self._looked = now
        return True

    def due(self, box: Optional[Point]) -> bool:
        """Whether to tick now. Called at each look, with where the box is or ``None``.

        A ``True`` is counted as a tick that was made.
        """
        now = self._clock()
        if box is None or self.ticks >= TICKS:
            self._box = None
            return False
        if self._box is None or _moved(self._box, box):
            # A page that is still being laid out. The wait starts where it comes to rest.
            self._box, self._since = box, now
            return False
        if now - self._since < STEADY or now < self._not_before:
            return False
        self.ticks += 1
        self._not_before = now + AGAIN
        return True


def _moved(before: Point, after: Point) -> bool:
    return abs(before[0] - after[0]) > 2 or abs(before[1] - after[1]) > 2
