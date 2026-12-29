"""Ticking the box of a check: which frame, where in it, and when.

All of it is judgement over what a browser reported, so no browser is needed here. That a click
there passes a real check is what was measured live, and `scraper.tick` has the numbers.
"""

from __future__ import annotations

import random
from typing import Any, Dict, List

import pytest

from scraper import tick
from scraper.tick import Ticker, box_in, check_frames, way_to

WIDGET = "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile/if/ov2/x/"


def frame(source: str, node: int) -> Dict[str, Any]:
    return {
        "nodeName": "IFRAME",
        "backendNodeId": node,
        "attributes": ["id", "cf-chl-widget", "src", source, "title", "Widget"],
        # What is inside the widget. It has a frame of its own in it on some sites.
        "contentDocument": {"nodeName": "#document", "children": [inner_frame()]},
    }


def inner_frame() -> Dict[str, Any]:
    return {"nodeName": "IFRAME", "backendNodeId": 99, "attributes": ["src", WIDGET]}


def document(*nodes: Dict[str, Any]) -> Dict[str, Any]:
    body = {"nodeName": "BODY", "backendNodeId": 2, "children": list(nodes)}
    return {"nodeName": "#document", "children": [{"nodeName": "HTML", "children": [body]}]}


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class TestWhichFrame:
    def test_the_widget_in_the_page_is_found(self):
        assert check_frames(document(frame(WIDGET, 7))) == [7]

    def test_it_is_found_inside_a_closed_shadow_root(self):
        """Found live: Cloudflare's own page keeps the frame where no script of it can look.

        A search with `document.querySelector` found no frame on a site under Under Attack
        Mode. The tree that the protocol returns has it, under `shadowRoots`.
        """
        host = {
            "nodeName": "DIV",
            "backendNodeId": 3,
            "shadowRoots": [{"nodeName": "#document-fragment", "children": [frame(WIDGET, 8)]}],
        }
        assert check_frames(document(host)) == [8]

    def test_what_is_inside_the_widget_is_not_looked_at(self):
        # Its own frames are its own business, and a second one would read as two widgets.
        assert check_frames(document(frame(WIDGET, 7))) == [7]

    @pytest.mark.parametrize(
        "source",
        [
            "https://adverts.test/?from=challenges.cloudflare.com",
            "https://challenges.cloudflare.com.adverts.test/turnstile",
            "about:blank",
            "",
        ],
    )
    def test_a_frame_that_only_mentions_the_name_is_another_sites(self, source: str):
        assert check_frames(document(frame(source, 7))) == []

    def test_two_widgets_are_both_reported(self):
        # The caller ticks neither: it cannot know which of them the page is waiting for.
        assert sorted(check_frames(document(frame(WIDGET, 7), frame(WIDGET, 8)))) == [7, 8]


class TestWhereTheBoxIs:
    def test_it_is_at_the_left_of_the_usual_widget_and_half_way_down(self):
        """Found live: the box spans 9 to 33 pixels from the left of a frame 300 by 65."""
        assert box_in(24.0, 304.0, 300.0, 65.0) == (45.0, 336.5)

    def test_a_widget_as_wide_as_its_container_has_it_in_the_same_place(self):
        assert box_in(0.0, 0.0, 640.0, 65.0) == (21.0, 32.5)

    def test_a_frame_that_is_not_laid_out_yet_has_none(self):
        """Found live: the frame was 0 by 0 at the first look and 300 by 65 a second later."""
        assert box_in(24.0, 304.0, 0.0, 0.0) is None

    def test_the_compact_widget_is_left_alone(self):
        # Its box is elsewhere, and where was not measured. A click beside it is worse than none.
        assert box_in(0.0, 0.0, 150.0, 140.0) is None


class TestTheWayThere:
    def test_it_ends_on_the_box(self):
        points = way_to((45.0, 336.5), rng=random.Random(1))
        assert points[-1] == (45.0, 336.5)
        assert len(points) == 25

    def test_it_stays_inside_the_page_for_a_box_at_the_top(self):
        assert all(y >= 0 for _, y in way_to((30.0, 10.0), rng=random.Random(1)))


class TestWhen:
    def test_not_at_first_sight(self):
        # The widget tries by itself first. The box is there once that has failed.
        assert not Ticker(clock=Clock()).due((45.0, 336.5))

    def test_once_it_has_been_there_long_enough(self):
        clock = Clock()
        ticker = Ticker(clock=clock)
        ticker.due((45.0, 336.5))
        clock.now += tick.STEADY - 0.1
        assert not ticker.due((45.0, 336.5))
        clock.now += 0.2
        assert ticker.due((45.0, 336.5))
        assert ticker.ticks == 1

    def test_a_box_that_moved_starts_the_wait_again(self):
        clock = Clock()
        ticker = Ticker(clock=clock)
        ticker.due((45.0, 336.5))
        clock.now += tick.STEADY + 1
        assert not ticker.due((45.0, 400.0))
        clock.now += tick.STEADY + 1
        assert ticker.due((45.0, 400.0))

    def test_a_box_that_went_away_starts_it_again_too(self):
        clock = Clock()
        ticker = Ticker(clock=clock)
        ticker.due((45.0, 336.5))
        ticker.due(None)
        clock.now += tick.STEADY + 1
        assert not ticker.due((45.0, 336.5))

    def test_the_second_tick_waits_for_the_first_to_work(self):
        clock = Clock()
        ticker = Ticker(clock=clock)
        ticker.due((45.0, 336.5))
        clock.now += tick.STEADY
        assert ticker.due((45.0, 336.5))
        clock.now += tick.AGAIN - 1
        assert not ticker.due((45.0, 336.5))
        clock.now += 1
        assert ticker.due((45.0, 336.5))

    def test_a_check_is_not_ticked_for_ever(self):
        clock = Clock()
        ticker = Ticker(clock=clock)
        made: List[bool] = []
        for _ in range(20):
            made.append(ticker.due((45.0, 336.5)))
            clock.now += tick.AGAIN
        assert made.count(True) == tick.TICKS
        assert not ticker.looking()

    def test_the_document_is_not_read_at_every_poll(self):
        clock = Clock()
        ticker = Ticker(clock=clock)
        assert ticker.looking()
        clock.now += tick.LOOK_EVERY / 4
        assert not ticker.looking()
        clock.now += tick.LOOK_EVERY
        assert ticker.looking()
