"""Input written by somebody else: a site's reply, and a file on disk.

Each of these was a way for one page, or one damaged file, to cost the process far
more than it should: a thread asleep for days, a second of processor per page, a
scraper that could not be constructed.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict

import pytest
import requests

from scraper.diagnosis import Action, Diagnosis, diagnose
from scraper.diagnosis import _title as title_of  # noqa: PLC2701
from scraper.identity import Clearance
from scraper.layers import Layer
from scraper.memory import SCHEMA, Memory, OriginProfile
from scraper.planner import Context, Move, Planner, default_capabilities
from scraper.tiers import ArchiveTier
from scraper.tiers.archive import CDX_URL

from .conftest import FakeTransport, make_response
from .test_tiers import URL, call_for, stamp

RESIDENTIAL = frozenset({Layer.IP_REPUTATION})


def planner(**kwargs: Any) -> Planner:
    return Planner(default_capabilities(archive=False, browser=True, managed=True), **kwargs)


class TestTheWaitASiteAsksFor:
    @pytest.mark.parametrize(
        ("action", "layer"),
        [(Action.BACKOFF, Layer.BEHAVIOURAL), (Action.RETRY, None)],
    )
    def test_ten_days_is_a_stop_and_not_a_sleep(self, action: Action, layer: Any):
        """Found live: `Retry-After: 864000` came back as a wait of 864000 seconds."""
        decision = planner().react(
            Diagnosis(action, layer, "rate limited", retry_after=864000.0),
            Context(tier="direct", exit_reach=RESIDENTIAL, interval=2.0),
        )
        assert decision.move is Move.STOP
        assert "864000s" in decision.reason
        assert "120s" in decision.reason
        assert "rate limited" in decision.reason

    def test_a_wait_inside_the_ceiling_is_honoured_as_before(self):
        decision = planner().react(
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited", retry_after=120.0),
            Context(tier="direct", exit_reach=RESIDENTIAL, interval=2.0),
        )
        assert (decision.move, decision.wait) == (Move.BACKOFF, 120.0)

    def test_the_ceiling_can_be_raised(self):
        decision = planner(max_server_wait=3600.0).react(
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited", retry_after=900.0),
            Context(tier="direct", exit_reach=RESIDENTIAL, interval=2.0),
        )
        assert (decision.move, decision.wait) == (Move.BACKOFF, 900.0)


class TestReadingATitle:
    def test_a_page_of_unclosed_titles_costs_nothing(self):
        """Found live: 32 KiB of `<title>` took 0.7 s to read, on every page.

        The expression that found the title started again at each `<title` and ran to
        the end of the text looking for the close, so the work grew with the square of
        the page. Diagnosis runs on every response.
        """
        hostile = "<title>" * (64 * 1024 // 7)
        started = time.perf_counter()
        for _ in range(20):
            diagnose(
                status=200,
                headers={"content-type": "text/html"},
                body=hostile,
                url="https://x.test/",
            )
        assert time.perf_counter() - started < 1.0

    @pytest.mark.parametrize(
        ("page", "title"),
        [
            ("<html><head><title>just a moment...</title></head>", "just a moment..."),
            ('<title data-x="1">\n attention required \n</title>', "\n attention required \n"),
            ("<title>first</title><title>second</title>", "first"),
            ("<title>never closed", ""),
            ("<p>no title at all</p>", ""),
            ("<title", ""),
            ("", ""),
        ],
    )
    def test_the_title_is_still_found(self, page: str, title: str):
        assert title_of(page) == title

    def test_a_small_page_titled_like_an_interstitial_still_reads_as_one(self):
        page = "<html><head><title>Just a moment...</title></head><body></body></html>"
        found = diagnose(
            status=200, headers={"content-type": "text/html"}, body=page, url="https://x.test/"
        )
        assert found.action is not Action.ACCEPT


class TestADamagedMemoryFile:
    @pytest.mark.parametrize("content", ["[]", '"text"', "7", "null", '{"schema": []}', "{"])
    def test_json_of_the_wrong_shape_is_an_empty_memory(self, tmp_path: Path, content: str):
        """Found live: a file holding `[]` raised `AttributeError` from the constructor.

        The file is a cache. A scraper that cannot be built because its cache is
        damaged has turned a lost optimisation into an outage.
        """
        path = tmp_path / "origins.json"
        path.write_text(content, "utf-8")
        assert Memory(path).profile("https://example.com/").successes == 0

    def _stored(self, tmp_path: Path, profiles: Any) -> Memory:
        path = tmp_path / "origins.json"
        path.write_text(json.dumps({"schema": SCHEMA, "profiles": profiles}), "utf-8")
        return Memory(path)

    def test_a_field_of_the_wrong_shape_gets_its_default(self, tmp_path: Path):
        # Found live: `decoys` as a list loaded cleanly and raised on the first
        # request to that site.
        memory = self._stored(
            tmp_path,
            {
                "example.com": {
                    "origin": "example.com",
                    "successes": 4,
                    "decoys": ["https://example.com/maze"],
                    "endpoints": "not a list",
                    "validators": [1, 2],
                    "clearance": "abc",
                    "interval": "fast",
                    "binding_layer": "nine",
                    "tier": 3,
                }
            },
        )
        profile = memory.profile("https://example.com/")
        assert profile.successes == 4, "the fields that were fine are kept"
        assert profile.is_decoy("https://example.com/maze") is False
        assert profile.clearance_for("https://example.com/") is None
        assert profile.binding is None
        assert profile.endpoints == []

    def test_profiles_that_are_not_profiles_are_skipped(self, tmp_path: Path):
        memory = self._stored(tmp_path, {"a.test": [], "b.test": "x", "c.test": {"successes": 2}})
        assert memory.profile("https://c.test/").successes == 2
        assert memory.profile("https://a.test/").successes == 0

    def test_profiles_of_the_wrong_shape_altogether(self, tmp_path: Path):
        assert self._stored(tmp_path, ["a"]).profile("https://a.test/").successes == 0


class TestAClearanceStaysOnTheSchemeItWasEarnedOn:
    def _profile(self, origin: str) -> OriginProfile:
        profile = OriginProfile(origin="example.com")
        profile.remember_clearance(
            Clearance(
                origin=origin,
                cookies={"cf_clearance": "abc"},
                identity_token="t",
                expires_at=time.time() + 600,
            )
        )
        return profile

    def test_one_earned_over_tls_is_not_sent_in_the_clear(self):
        # The profile is keyed by host, so http and https share it. A link to the
        # http address of a solved site sent the clearance where anyone on the path
        # could read it.
        profile = self._profile("https://example.com/")
        assert profile.clearance_for("http://example.com/") is None
        assert profile.clearance_for("https://example.com/") is not None

    def test_one_earned_in_the_clear_may_be_used_over_tls(self):
        assert self._profile("http://example.com/").clearance_for("https://example.com/")


class TestTheArchive:
    def _transport(self) -> FakeTransport:
        index = json.dumps([["timestamp", "original"], [stamp(1), URL]])

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            return make_response(body=index if "cdx" in url else "<html>x</html>", url=url)

        return FakeTransport(handler=serve)

    def test_the_index_is_asked_over_tls(self):
        # Over http the answer names which capture to fetch, and anyone on the path
        # could name a different one.
        assert CDX_URL.startswith("https://")
        transport = self._transport()
        ArchiveTier(transport).send(call_for())
        assert all(url.startswith("https://") for url in transport.urls)

    def test_headers_written_for_the_site_are_not_sent_to_the_archive(self):
        # The archive is a third party. A caller's token for the site it wanted was
        # going to web.archive.org with the capture request.
        transport = self._transport()
        headers = {
            "Authorization": "Bearer CALLER",
            "Cookie": "session=1",
            "X-Api-Key": "KEY",
            "Accept-Language": "bn",
        }
        ArchiveTier(transport).send(call_for(headers=headers))
        for index in range(len(transport.calls)):
            sent = {name.lower() for name in transport.headers_of(index)}
            assert not {"authorization", "cookie", "x-api-key"} & sent
        assert transport.headers_of(len(transport.calls) - 1)["Accept-Language"] == "bn"
