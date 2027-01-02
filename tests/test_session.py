"""The retrieval loop end to end, against a fake transport.

These are the tests that prove the model is actually wired to behaviour rather than
merely described in docstrings. The ones worth reading first:

- :class:`TestSolveOnceReuseMany` — the expensive tier runs once, not per request.
- :class:`TestRotationIsEarned` — a throttle does not spend an address, and a
  blocked address is not swapped for an equally blocked one.
- :class:`TestNothingToRetry` — the two layers that read a secret raise.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import requests

from scraper import Action, Diagnosis, ExitKind, ExitSpec, Scraper, ScraperConfig, SharedState
from scraper.browser import (
    BrowserSolver,
    RenderedPage,
    RenderError,
    SolveResult,
    SolverUnavailable,
    StillUp,
)
from scraper.exceptions import (
    Aborted,
    Blocked,
    Exhausted,
    Impassable,
    NotAWebAddress,
    Poisoned,
    ScraperError,
    TierUnavailable,
)
from scraper.exits import TorPoolSpec
from scraper.failure import failure_kind, summarise
from scraper.layers import Layer
from scraper.memory import DECOY_TTL
from scraper.wire import PageNotLoaded

from .conftest import (
    BLOCK_BODY,
    CHALLENGE_BODY,
    PERSON_CHECKS,
    STACKPROTECT_BODY,
    FakeTransport,
    make_response,
)

PAGE = "<html><body><h1>Chapter One</h1><a href='/next'>next</a></body></html>"
URL = "https://example.com/novel/chapter-1"

SITE_WORDS = " ".join(
    "word" + "".join("abcdefghij"[int(digit)] for digit in str(index)) for index in range(1100)
)
"""As many different words as the topic guard asks for before it judges a page.

All letters, since its tokeniser drops digits."""


class RecordingSolver(BrowserSolver):
    """A solver that never launches anything and counts how often it was asked."""

    name = "recording"

    def __init__(self, user_agent: str = "Mozilla/5.0 Chrome/140.0.0.0") -> None:
        self.calls: List[Dict[str, Any]] = []
        self.user_agent = user_agent

    def solve(
        self,
        url: str,
        *,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> SolveResult:
        self.calls.append({"url": url, "proxy": proxy, "profile_dir": profile_dir})
        return SolveResult(
            cookies={"cf_clearance": f"cleared-{len(self.calls)}", "__cf_bm": "bm"},
            user_agent=self.user_agent,
        )


class RenderingSolver(BrowserSolver):
    """A solver that renders and refuses to solve, so the two paths cannot be confused."""

    name = "rendering"

    def __init__(self, html: str = "") -> None:
        self.html = html or "<html><body><h1>Chapter One</h1></body></html>"
        self.calls: List[Dict[str, Any]] = []

    def solve(self, url: str, **kwargs: Any) -> SolveResult:
        raise AssertionError("a render must not go through the solve path")

    def render(
        self,
        url: str,
        *,
        wait_for: Optional[str] = None,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> str:
        self.calls.append({"url": url, "wait_for": wait_for, "proxy": proxy, "timeout": timeout})
        return self.html


def scraper_for(transport: FakeTransport, **overrides: Any) -> Scraper:
    from scraper import PacingPolicy

    settings: Dict[str, Any] = {
        "transport": transport,
        "pacing": PacingPolicy(interval=0.0, floor=0.0, warmup=False, pause_chance=0.0),
        "remember": False,
        "guard_topic": False,
        "raise_for_status": False,
    }
    settings.update(overrides)
    return Scraper(origin="https://example.com", config=ScraperConfig(**settings))


class TestAJavaScriptRedirect:
    """A 200 whose whole body is `window.location.replace(...)`.

    Followed rather than escalated, because the destination is emitted in the HTML —
    running the script would produce the URL already sitting there in plain text.
    """

    STUB = (
        "<html><head><title>Loading...</title></head><body><script>"
        "window.location.replace('https://example.com/real?js=TOKEN');"
        "</script></body></html>"
    )

    def _hop_once(self) -> FakeTransport:
        def handler(method: str, url: str, kwargs: Any) -> Any:
            if "js=TOKEN" in url:
                return make_response(body=PAGE, url=url)
            return make_response(body=self.STUB, url=url)

        return FakeTransport(handler=handler)

    def test_the_destination_is_fetched_and_returned(self):
        transport = self._hop_once()
        with scraper_for(transport) as scraper:
            response = scraper.get(URL)
        assert "Chapter One" in response.text
        assert transport.urls == [URL, "https://example.com/real?js=TOKEN"]

    def test_what_is_learned_is_filed_under_the_url_that_was_asked_for(self, tmp_path: Path):
        """Otherwise every run starts cold on a site it already solved.

        The hop moves the request target, not the caller's address. Keying memory on
        the destination instead left `knows(url)` empty, so the working tier was never
        recalled and the redirect was re-walked from scratch every time. An HTTP
        redirect already behaves this way.
        """
        transport = self._hop_once()
        # A real data_dir, but the test's own: `remember=True` with the default path
        # writes into the developer's cache directory.
        with scraper_for(transport, remember=True, data_dir=tmp_path) as scraper:
            scraper.get(URL)
            assert scraper.knows(URL).tier == "direct"

    def test_a_redirect_loop_stops_instead_of_spinning(self):
        # A hop is deliberately not charged as an attempt, so without its own cap two
        # pages pointing at each other would never terminate.
        forever = FakeTransport(handler=lambda m, u, k: make_response(body=self.STUB, url=u))
        with scraper_for(forever) as scraper:
            with pytest.raises(Blocked) as caught:
                scraper.get(URL)
        assert "redirect" in str(caught.value).lower()
        assert len(forever.urls) <= 5

    def test_a_circle_says_what_it_was_and_what_would_run_it(self):
        forever = FakeTransport(handler=lambda m, u, k: make_response(body=self.STUB, url=u))
        with scraper_for(forever) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.BROWSER_JS
        assert "3 JavaScript redirects without a page" in str(caught.value)
        assert "Configure a browser solver" in str(caught.value)

    def test_a_circle_goes_to_the_browser_where_there_is_one(self):
        """Found live: it ended the retrieval in two seconds with a browser configured.

        The redirects are followed as written, so what they lack is whatever the script
        does besides, and that is a browser's to run.
        """

        def handler(method: str, url: str, kwargs: Any) -> Any:
            if "cf_clearance" in (kwargs.get("cookies") or {}):
                return make_response(body=PAGE, url=url)
            return make_response(body=self.STUB, url=url)

        transport = FakeTransport(handler=handler)
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver) as scraper:
            assert "Chapter One" in scraper.get(URL).text
            assert scraper.knows(URL).tier == "clearance"
        # Sent to the address that was asked for, not to where the scripts had led.
        assert [call["url"] for call in solver.calls] == [URL]
        assert transport.urls[-1] == URL

    def test_a_circle_on_another_site_is_not_given_a_browser(self):
        away = self.STUB.replace("example.com", "elsewhere.test")
        forever = FakeTransport(handler=lambda m, u, k: make_response(body=away, url=u))
        solver = RecordingSolver()
        with scraper_for(forever, browser=solver) as scraper:
            with pytest.raises(Blocked) as caught:
                scraper.get(URL)
        assert "redirects without a page" in str(caught.value)
        assert solver.calls == []


class TestAPageThatIsOnlyAScript:
    """Found live: a ``200`` of a few hundred bytes that sets a cookie by script and reloads.

    It was handed to the caller as the chapter that had been asked for.
    """

    GATE = (
        "<!DOCTYPE html><html><head><title>Loading...</title></head><body><script>"
        '(function(){var s=(1449873).toString(36);document.cookie="__cn_v=192.0.2.7_"+s+";'
        ' path=/";if(document.cookie.indexOf("__cn_v=")!==-1){location.reload();}})();'
        "</script></body></html>"
    )

    def _gated(self) -> FakeTransport:
        def handler(method: str, url: str, kwargs: Any) -> Any:
            if "cf_clearance" in (kwargs.get("cookies") or {}):
                return make_response(body=PAGE, url=url)
            return make_response(body=self.GATE, url=url)

        return FakeTransport(handler=handler)

    def test_without_a_browser_it_is_not_returned_as_the_page(self):
        with scraper_for(self._gated()) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.BROWSER_JS
        assert "sets a cookie by script" in str(caught.value)

    def test_a_browser_is_sent_and_the_page_comes_back(self):
        transport = self._gated()
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver) as scraper:
            assert "Chapter One" in scraper.get(URL).text
            assert scraper.knows(URL).tier == "clearance"
        assert len(solver.calls) == 1

    def test_a_file_that_is_only_a_script_is_still_a_file(self):
        script = '<script src="/js/x.js"></script>'
        transport = FakeTransport(
            [make_response(body=script, url=URL, headers={"content-type": "text/javascript"})]
        )
        with scraper_for(transport) as scraper:
            assert scraper.get(URL, navigation=False).text == script


class TestANameThatIsForSale:
    """Found live: a name that led to a seller had the seller's challenge solved by a browser.

    The browser passed it and was shown the offer, so the request ended 20 to 30 seconds later as
    a solve that failed, with nothing in the words about the site being gone.
    """

    OFFER = "https://www.hugedomains.com/domain_profile.cfm?d=example.com"

    def test_it_is_said_at_the_first_answer_and_no_browser_is_sent(self):
        transport = FakeTransport(
            handler=lambda method, url, kwargs: make_response(
                403, CHALLENGE_BODY, url=self.OFFER, headers={"cf-mitigated": "challenge"}
            )
        )
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is None
        assert "for sale" in str(caught.value)
        assert solver.calls == []
        assert transport.urls == [URL]


class TestTheEasyPath:
    def test_a_clean_page_comes_back(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            response = scraper.get(URL)
        assert response.status_code == 200
        assert "Chapter One" in response.text
        assert transport.urls == [URL]

    def test_the_cheapest_tier_is_used_when_nothing_blocks(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport, browser=RecordingSolver()) as scraper:
            scraper.get(URL)
            assert scraper.knows(URL).tier == "direct"

    def test_soup_json_and_files_all_go_through_the_same_loop(self, tmp_path: Path):
        transport = FakeTransport(
            handler=lambda method, url, kwargs: make_response(
                body='{"ok": true}' if "api" in url else PAGE,
                url=url,
                headers={"content-type": "application/json" if "api" in url else "text/html"},
            )
        )
        with scraper_for(transport) as scraper:
            assert scraper.get_soup(URL).select_one("h1").text == "Chapter One"
            assert scraper.get_json("https://example.com/api/x") == {"ok": True}
            target = scraper.get_file("https://example.com/cover.jpg", tmp_path / "c.jpg")
        assert target.read_text("utf-8") == PAGE

    def test_a_navigation_records_the_referrer_for_the_next_one(self):
        transport = FakeTransport(
            handler=lambda method, url, kwargs: make_response(body=PAGE, url=url)
        )
        with scraper_for(transport) as scraper:
            scraper.get("https://example.com/list")
            scraper.get(URL)
        assert transport.headers_of(1)["referer"] == "https://example.com/list"

    def test_a_sub_resource_stays_out_of_the_chain(self):
        transport = FakeTransport(
            handler=lambda method, url, kwargs: make_response(body=PAGE, url=url)
        )
        with scraper_for(transport) as scraper:
            scraper.get("https://example.com/list")
            scraper.get("https://example.com/cover.jpg", navigation=False)
            scraper.get(URL)
        # The image did not become the referrer for the page that followed it.
        assert transport.headers_of(2)["referer"] == "https://example.com/list"

    def test_a_404_is_returned_rather_than_diagnosed(self):
        # It is the site's answer about a path and says nothing about the client.
        transport = FakeTransport([make_response(404, "gone", url=URL)])
        with scraper_for(transport) as scraper:
            assert scraper.get(URL).status_code == 404
            assert scraper.knows(URL).binding is None

    def test_raise_for_status_is_honoured_when_asked_for(self):
        transport = FakeTransport([make_response(404, "gone", url=URL)])
        with scraper_for(transport, raise_for_status=True) as scraper:
            with pytest.raises(requests.HTTPError):
                scraper.get(URL)


class TestSolveOnceReuseMany:
    """A challenge costs one browser launch, not one per request."""

    def test_a_challenge_escalates_to_the_solver_and_then_succeeds(self):
        transport = FakeTransport(
            [make_response(403, CHALLENGE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver) as scraper:
            assert "Chapter One" in scraper.get(URL).text
        assert len(solver.calls) == 1
        assert scraper.knows(URL).tier == "clearance"

    def test_the_clearance_is_reused_on_later_requests(self):
        transport = FakeTransport(
            handler=lambda method, url, kwargs: (
                make_response(403, CHALLENGE_BODY, url=url)
                if "cf_clearance" not in (kwargs.get("cookies") or {})
                else make_response(body=PAGE, url=url)
            )
        )
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver) as scraper:
            for index in range(5):
                assert scraper.get(f"{URL}?p={index}").status_code == 200
        assert len(solver.calls) == 1, "the browser ran more than once"

    def test_the_browsers_user_agent_is_reproduced_afterwards(self):
        # The clearance is bound to it, so replaying the cookies under any other
        # User-Agent cannot work.
        transport = FakeTransport(
            [make_response(403, CHALLENGE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        solver = RecordingSolver(user_agent="Mozilla/5.0 Chrome/141.2.3.4")
        with scraper_for(transport, browser=solver) as scraper:
            scraper.get(URL)
        assert transport.headers_of(1)["user-agent"] == "Mozilla/5.0 Chrome/141.2.3.4"
        # And the client hints were re-derived from it rather than left contradicting.
        assert '"141"' in transport.headers_of(1)["sec-ch-ua"]

    def test_the_clearance_cookies_are_sent_with_the_replay(self):
        transport = FakeTransport(
            [make_response(403, CHALLENGE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        with scraper_for(transport, browser=RecordingSolver()) as scraper:
            scraper.get(URL)
        assert transport.calls[1][2]["cookies"]["cf_clearance"] == "cleared-1"

    def test_the_solve_runs_on_the_address_the_requests_will_use(self):
        # Solving on one exit and fetching from another produces a clearance that is
        # dead on arrival, which then reads as the solver being broken.
        transport = FakeTransport(
            [make_response(403, CHALLENGE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        exits = [ExitSpec(url="http://user:pw@res.test:8000", kind=ExitKind.RESIDENTIAL)]
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver, exits=exits) as scraper:
            scraper.get(URL)
        assert solver.calls[0]["proxy"] == "http://user:pw@res.test:8000"

    def test_turnstile_is_solved_by_the_same_tier(self):
        from .conftest import TURNSTILE_BODY

        transport = FakeTransport(
            [make_response(200, TURNSTILE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver) as scraper:
            assert scraper.get(URL).status_code == 200
        assert len(solver.calls) == 1

    def test_a_challenge_behind_a_200_is_not_mistaken_for_content(self):
        # Without this the scrape reports success and collects an interstitial.
        transport = FakeTransport([make_response(200, CHALLENGE_BODY, url=URL)])
        with scraper_for(transport, max_attempts=2) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.MANAGED_CHALLENGE

    def test_without_a_solver_the_error_names_what_is_missing(self):
        transport = FakeTransport([make_response(403, CHALLENGE_BODY, url=URL)])
        with scraper_for(transport) as scraper:
            with pytest.raises(Exhausted, match="browser solver"):
                scraper.get(URL)


class DatedSolver(RecordingSolver):
    """A solver whose clearance says it is good for a year, as one from Cloudflare does."""

    def solve(self, url: str, **kwargs: Any) -> SolveResult:
        found = super().solve(url, **kwargs)
        return found._replace(expires_at=time.time() + 365 * 86400)


class TestHowLongAClearanceIsKept:
    """The cookie carries a date and the site does not feel bound by it."""

    @staticmethod
    def _site(accepts: List[str]) -> FakeTransport:
        def handler(method: str, url: str, kwargs: Any) -> Any:
            shown = (kwargs.get("cookies") or {}).get("cf_clearance")
            if shown in accepts:
                return make_response(body=PAGE, url=url)
            return make_response(403, CHALLENGE_BODY, url=url)

        return FakeTransport(handler=handler)

    def test_one_that_has_ended_is_replaced(self):
        # It used to be sent until the date on it, and the browser was not asked for another
        # as long as this one looked good. For a site that dates them a year ahead, that was
        # every request until the process ended.
        accepts = ["cleared-1"]
        solver = DatedSolver()
        with scraper_for(self._site(accepts), browser=solver) as scraper:
            assert scraper.get(URL).status_code == 200
            accepts[:] = ["cleared-2"]
            assert scraper.get(URL).status_code == 200
            assert scraper.get(URL).status_code == 200
        assert len(solver.calls) == 2

    def test_one_that_never_worked_is_not_earned_again_for_every_page(self):
        # A person may be passing these checks, and would get a window for each chapter.
        solver = DatedSolver()
        with scraper_for(self._site([]), browser=solver) as scraper:
            for page in range(3):
                with pytest.raises(Exhausted):
                    scraper.get(f"{URL}?p={page}")
            assert len(solver.calls) == 1
            kept = scraper.knows(URL).clearance
            assert kept and kept["expires_at"] < time.time() + 3600, "but it is, at some point"

    def test_a_refusal_does_not_throw_away_a_newer_one(self):
        from scraper.identity import Clearance

        with scraper_for(FakeTransport()) as scraper:
            newer = Clearance("https://example.com/", {"cf_clearance": "2"}, "t", accepted=True)
            older = Clearance("https://example.com/", {"cf_clearance": "1"}, "t", accepted=True)
            profile = scraper.knows(URL)
            profile.remember_clearance(newer)
            scraper._clearance_refused(profile, older)  # noqa: SLF001
            assert (profile.clearance or {})["cookies"] == {"cf_clearance": "2"}

    @pytest.mark.parametrize("moved", [False, True])
    def test_the_next_run_uses_it_from_the_same_address_only(self, tmp_path: Path, moved: bool):
        # The identity began without the browser's User-Agent in each new process, so it
        # refused its own clearance and asked a browser for another one.
        solver = DatedSolver()
        settings = {"browser": solver, "remember": True, "data_dir": tmp_path}
        with scraper_for(self._site(["cleared-1", "cleared-2"]), **settings) as scraper:
            scraper.get(URL)
        if moved:
            settings["exits"] = [
                ExitSpec(url="http://user:pw@res.test:8000", kind=ExitKind.RESIDENTIAL)
            ]
        again = self._site(["cleared-1", "cleared-2"])
        with scraper_for(again, **settings) as scraper:
            assert scraper.get(URL).status_code == 200
        assert len(solver.calls) == (2 if moved else 1)
        assert again.headers_of(-1)["user-agent"] == "Mozilla/5.0 Chrome/140.0.0.0"


class AddressSolver(RecordingSolver):
    """A solver that gets its address let in, and has no cookie to show for it."""

    def __init__(self, let_in: List[str]) -> None:
        super().__init__()
        self.let_in = let_in

    def solve(self, url: str, **kwargs: Any) -> SolveResult:
        super().solve(url, **kwargs)
        self.let_in.append(url)
        return SolveResult(cookies={}, user_agent=self.user_agent, passed=True)


class TestAnAddressThatIsLetIn:
    """StackProtect lets the address in for two days, for every client on it."""

    @staticmethod
    def _site(let_in: List[str]) -> FakeTransport:
        def handler(method: str, url: str, kwargs: Any) -> Any:
            if let_in:
                return make_response(body=PAGE, url=url)
            return make_response(401, STACKPROTECT_BODY, url=url)

        return FakeTransport(handler=handler)

    def test_a_login_is_not_what_the_caller_is_told_about(self):
        with scraper_for(self._site([])) as scraper:
            with pytest.raises(Exhausted, match="browser solver") as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.MANAGED_CHALLENGE

    def test_the_browser_is_not_started_again_once_the_solve_is_old(self):
        """Nothing dates such a pass, so the solve counts as old after a quarter of an hour.

        The site was remembered as one that needs a browser, and the next request would have
        started one, on an address that was let in for two days.
        """
        let_in: List[str] = []
        solver = AddressSolver(let_in)
        with scraper_for(self._site(let_in), browser=solver) as scraper:
            assert scraper.get(URL).status_code == 200
            profile = scraper.knows(URL)
            assert (profile.tier, profile.binding) == ("direct", None)
            profile.remember_clearance(None)
            assert scraper.get(URL).status_code == 200
        assert len(solver.calls) == 1

    def test_nor_by_the_next_process(self, tmp_path: Path):
        let_in: List[str] = []
        solver = AddressSolver(let_in)
        settings = {"browser": solver, "remember": True, "data_dir": tmp_path}
        for _ in range(2):
            with scraper_for(self._site(let_in), **settings) as scraper:
                assert scraper.get(URL).status_code == 200
                scraper.knows(URL).remember_clearance(None)
        assert len(solver.calls) == 1

    def test_it_is_when_the_check_comes_back(self):
        # After the two days, or behind a VPN that moved, which nothing here can notice.
        let_in: List[str] = []
        solver = AddressSolver(let_in)
        with scraper_for(self._site(let_in), browser=solver) as scraper:
            scraper.get(URL)
            let_in.clear()
            assert scraper.get(URL).status_code == 200
        assert len(solver.calls) == 2

    def test_a_pass_with_a_cookie_is_still_remembered_as_needing_a_browser(self):
        transport = FakeTransport(
            [make_response(403, CHALLENGE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        with scraper_for(transport, browser=RecordingSolver()) as scraper:
            scraper.get(URL)
            profile = scraper.knows(URL)
        assert (profile.tier, profile.binding) == ("clearance", Layer.MANAGED_CHALLENGE)


class TestAClearanceFromElsewhere:
    """A person who signs in to a site passes its check on the way."""

    EARNED = SolveResult(
        cookies={"cf_clearance": "by-hand"},
        user_agent="Mozilla/5.0 Chrome/159.0.0.0",
        expires_at=time.time() + 3600,
    )

    def test_it_is_used_from_the_next_request_on(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            assert scraper.keep_clearance(URL, self.EARNED)
            scraper.get(URL)
        assert transport.calls[0][2]["cookies"] == {"cf_clearance": "by-hand"}
        assert transport.headers_of(0)["user-agent"] == "Mozilla/5.0 Chrome/159.0.0.0"

    def test_scrapers_that_share_their_state_share_it(self):
        # An application opens a scraper for each chapter, and this comes from another one.
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(FakeTransport()) as first:
            assert first.keep_clearance(URL, self.EARNED)
            second = Scraper(
                "https://example.com",
                ScraperConfig(transport=transport, raise_for_status=False, guard_topic=False),
                state=first.state,
            )
            second.get(URL)
        assert transport.calls[-1][2]["cookies"] == {"cf_clearance": "by-hand"}

    def test_it_is_refused_where_the_site_is_fetched_from_another_address(self):
        exits = [ExitSpec(url="http://res.test:8000", kind=ExitKind.RESIDENTIAL)]
        with scraper_for(FakeTransport(), exits=exits) as scraper:
            assert not scraper.keep_clearance(URL, self.EARNED)
            assert scraper.knows(URL).clearance is None
            assert scraper.keep_clearance(URL, self.EARNED, proxy="http://res.test:8000")

    def test_cookies_without_a_clearance_are_nothing_to_keep(self):
        with scraper_for(FakeTransport()) as scraper:
            assert not scraper.keep_clearance(URL, SolveResult({"sid": "x"}, "Mozilla/5.0"))


class TestRotationIsEarned:
    def test_a_throttle_slows_down_and_keeps_the_address(self):
        transport = FakeTransport(
            [
                make_response(429, "slow down", url=URL, headers={"retry-after": "0"}),
                make_response(body=PAGE, url=URL),
            ]
        )
        exits = [ExitSpec(url="http://res.test:1", kind=ExitKind.RESIDENTIAL)]
        with scraper_for(transport, exits=exits) as scraper:
            before = scraper.exits.lease("example.com").exit_id
            assert scraper.get(URL).status_code == 200
            assert scraper.exits.lease("example.com").exit_id == before

    def test_a_throttle_widens_the_learned_interval(self):
        transport = FakeTransport(
            [
                make_response(429, "slow", url=URL, headers={"retry-after": "0"}),
                make_response(body=PAGE, url=URL),
            ]
        )
        with scraper_for(transport) as scraper:
            scraper.pacer.learn("example.com", 1.0)
            scraper.get(URL)
            assert scraper.pacer.interval_for("example.com") > 1.0

    def test_a_slower_pace_than_last_time_is_kept_by_the_first_request(self):
        # Each request adopts what is remembered about the site, which used to undo it.
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.memory.profile(URL).interval = 0.01
            scraper.pacer.learn("example.com", 0.05)
            scraper.get(URL)
            assert scraper.pacer.interval_for("example.com") == 0.05

    def test_the_pages_after_a_throttle_walk_the_interval_back(self):
        # The widened interval used to be what every success reported to memory, so a
        # site that rate-limited once was crawled at the penalty rate for the rest of
        # the process and in every run that read the profile afterwards.
        from scraper import PacingPolicy

        pacing = PacingPolicy(
            interval=1.0,
            floor=0.0,
            warmup=False,
            pause_chance=0.0,
            recover_factor=0.5,
            recover_after=3,
        )
        transport = FakeTransport(
            [make_response(429, "slow", url=URL, headers={"retry-after": "0"})]
            + [make_response(body=PAGE, url=URL) for _ in range(3)]
        )
        with scraper_for(transport, pacing=pacing) as scraper:
            scraper.get(URL)
            assert scraper.pacer.interval_for("example.com") > 1.0
            scraper.get(URL)
            scraper.get(URL)
            assert scraper.pacer.interval_for("example.com") == 1.0

    def test_a_firewall_block_rotates_when_a_better_address_exists(self):
        transport = FakeTransport(
            [make_response(403, BLOCK_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        exits = [
            ExitSpec(url="http://a.test:1", kind=ExitKind.RESIDENTIAL, label="a"),
            ExitSpec(url="http://b.test:1", kind=ExitKind.RESIDENTIAL, label="b"),
        ]
        with scraper_for(transport, exits=exits) as scraper:
            before = scraper.exits.lease("example.com").exit_id
            assert scraper.get(URL).status_code == 200
            assert scraper.exits.lease("example.com").exit_id != before

    def test_rotating_between_published_ranges_stops_with_an_explanation(self):
        # Every Tor exit is on the same lists, so the replacement is blocked for the
        # same reason. Saying so beats burning the pool to find out.
        transport = FakeTransport([make_response(403, BLOCK_BODY, url=URL)])
        with scraper_for(transport, exits=[TorPoolSpec(api_url="http://127.0.0.1:1")]) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.IP_REPUTATION
        assert "residential" in caught.value.hint
        # Nothing led here but the first answer, and the detail has that.
        assert caught.value.trail == ""

    def test_a_transport_failure_through_a_proxy_blames_the_exit(self):
        def explode(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            raise requests.ConnectionError("connection reset")

        transport = FakeTransport(handler=explode)
        exits = [
            ExitSpec(url="http://a.test:1", kind=ExitKind.RESIDENTIAL, label="a"),
            ExitSpec(url="http://b.test:1", kind=ExitKind.RESIDENTIAL, label="b"),
        ]
        with scraper_for(transport, exits=exits, max_attempts=3, max_rotations=1) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        # The address is spent, but nothing is attributed: the site never answered.
        assert caught.value.layer is None
        assert "through the proxy failed" in str(caught.value)

    def test_a_transport_failure_with_no_proxy_just_retries(self):
        attempts = {"n": 0}

        def flaky(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise requests.ConnectionError("dns hiccup")
            return make_response(body=PAGE, url=url)

        with scraper_for(FakeTransport(handler=flaky)) as scraper:
            assert scraper.get(URL).status_code == 200
        assert attempts["n"] == 2


class TestOnlyTheWebIsFetched:
    """Found with a page whose redirect named a local file.

    The transport reads `file:`, so the file came back as the page. Most addresses a
    scraper is given come out of somebody else's HTML, a link to a chapter as much as a
    redirect, so the check is on every address and not only on that path.
    """

    @pytest.mark.parametrize("url", ["file:///etc/passwd", "FILE:///C:/x", "ftp://h/x", "/x"])
    def test_an_address_off_the_web_is_refused_before_anything_is_sent(self, url: str):
        transport = FakeTransport()
        with scraper_for(transport) as scraper:
            with pytest.raises(NotAWebAddress):
                scraper.get(url)
            with pytest.raises(NotAWebAddress):
                scraper.get_file(url, "never-written")
        assert transport.calls == []

    def test_a_redirect_a_check_names_is_held_to_the_same_rule(self):
        def check(response: requests.Response, body: str) -> Optional[Diagnosis]:
            return Diagnosis(Action.FOLLOW, None, "moved", location="file:///etc/passwd")

        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport, check_response=check) as scraper:
            with pytest.raises(NotAWebAddress):
                scraper.get(URL)
        assert len(transport.calls) == 1

    def test_a_browser_is_not_pointed_at_a_file_either(self):
        solver = RenderingSolver()
        with scraper_for(FakeTransport(), browser=solver) as scraper:
            with pytest.raises(NotAWebAddress):
                scraper.render("file:///etc/passwd")
        assert solver.calls == []


class TestNothingToRetry:
    def test_a_login_gate_raises_immediately(self):
        transport = FakeTransport([make_response(401, "sign in", url=URL)])
        with scraper_for(transport) as scraper:
            with pytest.raises(Impassable) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.ACCESS
        assert "account" in str(caught.value)
        assert len(transport.calls) == 1, "a secret-bearing layer must not be retried"

    @pytest.mark.parametrize(
        "status, headers",
        [
            (401, {"www-authenticate": "Signature"}),
            (403, {"accept-signature": "sig=()", "cf-ray": "abc"}),
        ],
    )
    def test_a_required_signature_names_the_only_route(self, status: int, headers: Dict[str, str]):
        transport = FakeTransport([make_response(status, "", url=URL, headers=headers)])
        with scraper_for(transport) as scraper:
            with pytest.raises(Impassable) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.WEB_BOT_AUTH
        assert "BotAuthConfig" in str(caught.value)
        assert len(transport.calls) == 1, "no other client or address has the key"

    def test_a_rejected_proxy_credential_is_not_reported_as_a_site_problem(self):
        transport = FakeTransport([make_response(407, "proxy auth required", url=URL)])
        with scraper_for(transport) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert "proxy" in caught.value.detail

    def test_attempts_are_bounded(self):
        transport = FakeTransport([make_response(502, "bad gateway", url=URL)])
        with scraper_for(transport, max_attempts=3) as scraper:
            with pytest.raises(Exhausted):
                scraper.get(URL)
        assert len(transport.calls) == 3


class TestWarmUp:
    def test_a_deep_page_is_preceded_by_the_homepage(self):
        from scraper import PacingPolicy

        transport = FakeTransport(
            handler=lambda method, url, kwargs: (
                make_response(body=PAGE, url=url)
                if url == "https://example.com/"
                else make_response(429, "slow", url=url, headers={"retry-after": "0"})
                if len(transport.calls) < 2
                else make_response(body=PAGE, url=url)
            )
        )
        config = ScraperConfig(
            transport=transport,
            pacing=PacingPolicy(interval=0.0, floor=0.0, warmup=True, warmup_ttl=0.0),
            remember=False,
            guard_topic=False,
            raise_for_status=False,
        )
        with Scraper(origin="https://example.com", config=config) as scraper:
            scraper.get(URL)
        assert "https://example.com/" in transport.urls


class TestDecoyContent:
    def test_off_topic_content_can_be_made_to_raise(self):
        # The one layer with no error response, so the check has to run on the way
        # out rather than on demand.
        on_topic = (
            "<html><body>chapter translation novel protagonist cultivation sect "
            "elder disciple sword qi realm " + SITE_WORDS + "</body></html>"
        )
        off_topic = (
            "<html><body>quarterly amortisation schedules reconciled against "
            "depreciating municipal bond covenants actuarial tables</body></html>"
        )
        pages = [on_topic] * 6 + [off_topic]
        index = {"n": 0}

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            body = pages[min(index["n"], len(pages) - 1)]
            index["n"] += 1
            return make_response(body=body, url=url)

        with scraper_for(
            FakeTransport(handler=serve), guard_topic=True, on_decoy="raise"
        ) as scraper:
            for number in range(6):
                scraper.get(f"{URL}?p={number}")
            with pytest.raises(Poisoned):
                scraper.get("https://example.com/maze/1")

    def test_a_known_decoy_is_not_fetched_again_when_told_to_raise(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport, on_decoy="raise") as scraper:
            scraper.knows(URL).note_decoy(URL)
            with pytest.raises(Poisoned):
                scraper.get(URL)
        assert transport.calls == []

    def test_a_known_decoy_is_still_fetched_when_only_warning(self):
        # `warn` reports and remembers; it does not refuse. The guard learns an origin's
        # topic from whatever it has seen, so prose that shares little vocabulary with
        # the table of contents it was found on reads as off-topic — and a refusal there
        # loses a chapter that was fetched successfully a moment earlier.
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.knows(URL).note_decoy(URL)
            assert scraper.get(URL).status_code == 200
        assert len(transport.calls) == 1

    def test_a_decoy_verdict_stops_refusing_once_it_expires(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport, on_decoy="raise") as scraper:
            profile = scraper.knows(URL)
            profile.note_decoy(URL)
            profile.decoys[URL] = time.time() - DECOY_TTL - 1
            assert scraper.get(URL).status_code == 200

    def test_the_guard_is_off_by_configuration(self):
        transport = FakeTransport([make_response(body="totally unrelated words", url=URL)])
        with scraper_for(transport, guard_topic=False) as scraper:
            assert scraper.get(URL).status_code == 200

    def test_recorded_decoys_are_filtered_out_of_the_link_frontier(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            response = scraper.get(URL)
            scraper.knows(URL).note_decoy("https://example.com/next")
            assert [link.url for link in scraper.links(response.text, URL)] == []


class TestLearning:
    def test_the_conclusion_survives_into_the_next_run(self, tmp_path: Path):
        # Rediscovering the binding layer costs a failed request every run, and
        # failed requests are what the behavioural layer counts.
        from scraper import PacingPolicy

        def config_with(transport: FakeTransport, solver: BrowserSolver) -> ScraperConfig:
            return ScraperConfig(
                transport=transport,
                pacing=PacingPolicy(interval=0.0, floor=0.0, warmup=False),
                data_dir=tmp_path,
                guard_topic=False,
                raise_for_status=False,
                browser=solver,
            )

        first = FakeTransport(
            [make_response(403, CHALLENGE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        with Scraper(config=config_with(first, RecordingSolver())) as scraper:
            scraper.get(URL)

        second = FakeTransport([make_response(body=PAGE, url=URL)])
        with Scraper(config=config_with(second, RecordingSolver())) as scraper:
            assert scraper.knows(URL).binding is Layer.MANAGED_CHALLENGE
            assert scraper.knows(URL).tier == "clearance"

    def test_state_can_be_shared_between_scrapers(self):
        # Two scrapers on one host must not look like two contradictory visitors.
        from scraper import PacingPolicy

        config = ScraperConfig(
            transport=FakeTransport(
                handler=lambda method, url, kwargs: make_response(body=PAGE, url=url)
            ),
            pacing=PacingPolicy(interval=0.0, floor=0.0, warmup=False),
            remember=False,
            guard_topic=False,
        )
        state = SharedState.create(config)
        one = Scraper(config=config, state=state)
        two = Scraper(config=config, state=state)
        try:
            one.get(URL)
            assert two.knows(URL).successes == 1
            assert one.exits.lease("example.com") is two.exits.lease("example.com")
        finally:
            one.close()
            two.close()
            state.close()

    def test_two_stores_on_one_path_do_not_merge(self, tmp_path: Path):
        # Found while auditing a consumer that built one state per domain: each store
        # holds every origin it knows and flush() writes the whole file, so the second
        # flush deletes what the first had learned. The remedy is one Memory, not one
        # state — hence the memory= argument below.
        from scraper.memory import Memory

        path = tmp_path / "origins.json"
        first = Memory(path, flush_every=0.0)
        second = Memory(path, flush_every=0.0)
        first.record_success("https://a.test/", tier="direct")
        second.record_success("https://b.test/", tier="direct")
        assert Memory(path).origins() == ["b.test"]

    def test_one_memory_can_back_several_states(self, tmp_path: Path):
        from scraper.memory import Memory

        path = tmp_path / "origins.json"
        config = ScraperConfig(data_dir=tmp_path)
        memory = Memory(path, flush_every=0.0)
        one = SharedState.create(config, memory=memory)
        two = SharedState.create(config, memory=memory)
        one.memory.record_success("https://a.test/", tier="direct")
        two.memory.record_success("https://b.test/", tier="direct")
        assert set(Memory(path).origins()) == {"a.test", "b.test"}


class TestControl:
    def test_an_abort_stops_the_next_request(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.abort()
            with pytest.raises(Aborted):
                scraper.get(URL)
        assert transport.calls == []

    def test_a_download_stops_mid_stream(self, tmp_path: Path):
        # The guarantee worth pinning down: a long download must not have to finish
        # before a cancelled job notices.
        signal_holder: Dict[str, threading.Event] = {}

        class Chunked(FakeTransport):
            @contextmanager
            def stream(self, method: str, url: str, **kwargs: Any):
                response = make_response(body="", url=url)

                def chunks():
                    yield b"first"
                    signal_holder["signal"].set()
                    for _ in range(1000):
                        yield b"more"

                yield response, chunks()

        transport = Chunked()
        with scraper_for(transport) as scraper:
            signal_holder["signal"] = scraper.signal
            with pytest.raises(Aborted):
                scraper.get_file("https://example.com/big.bin", tmp_path / "big.bin")
        # The partial file was never left behind: the write is atomic.
        assert not (tmp_path / "big.bin").exists()

    def test_one_request_can_be_cancelled_without_stopping_the_others(self):
        # The scraper is meant to be shared by an origin's callers, so cancelling one
        # job through the shared attribute cancelled all of them — which is what made
        # a consumer keep a scraper per thread and lose the per-origin state that
        # sharing exists for.
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            cancelled = threading.Event()
            cancelled.set()
            with pytest.raises(Aborted):
                scraper.get(URL, signal=cancelled)
            assert transport.calls == []
            assert scraper.get(URL).status_code == 200

    def test_an_abort_still_stops_a_request_carrying_its_own_signal(self):
        # Combined, not substituted: abort() is the one lever that has to stop
        # everything, including work that brought its own switch.
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.abort()
            with pytest.raises(Aborted):
                scraper.get(URL, signal=threading.Event())
        assert transport.calls == []

    def test_a_per_request_signal_stops_a_download_mid_stream(self, tmp_path: Path):
        holder: Dict[str, threading.Event] = {"signal": threading.Event()}

        class Chunked(FakeTransport):
            @contextmanager
            def stream(self, method: str, url: str, **kwargs: Any):
                response = make_response(body="", url=url)

                def chunks():
                    yield b"\x89PNG\r\n\x1a\n"
                    holder["signal"].set()
                    for _ in range(1000):
                        yield b"more"

                yield response, chunks()

        with scraper_for(Chunked()) as scraper:
            with pytest.raises(Aborted):
                scraper.get_file(URL, tmp_path / "big.bin", signal=holder["signal"])
        assert not (tmp_path / "big.bin").exists()

    def test_a_per_request_signal_interrupts_the_pacing_wait(self):
        # The wait is where a cancelled job spends most of its life: the interval is
        # drawn from a distribution with a tail measured in tens of seconds.
        from scraper import PacingPolicy

        slow = PacingPolicy(interval=30.0, floor=30.0, warmup=False, pause_chance=0.0)
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport, pacing=slow) as scraper:
            scraper.get(URL)  # first request is unpaced; the next one waits
            cancelled = threading.Event()
            cancelled.set()
            started = time.monotonic()
            with pytest.raises(Aborted):
                scraper.get(URL, signal=cancelled)
            assert time.monotonic() - started < 1.0

    def test_a_challenge_is_never_written_to_the_download_target(self, tmp_path: Path):
        """A challenge answers 200, so the status cannot be what decides this.

        Written after finding that `_download` blanked the body before diagnosis ran,
        so an interstitial was streamed to the caller's path and accepted — a chapter
        image that is really a Cloudflare page, indistinguishable once the response
        is gone.
        """

        class Interstitial(FakeTransport):
            @contextmanager
            def stream(self, method: str, url: str, **kwargs: Any):
                response = make_response(200, CHALLENGE_BODY, url=url)

                def chunks():
                    yield CHALLENGE_BODY.encode()

                yield response, chunks()

        target = tmp_path / "cover.jpg"
        with scraper_for(Interstitial()) as scraper:
            with pytest.raises(ScraperError):
                scraper.get_file(URL, target)
        assert not target.exists()

    def test_a_clean_body_still_reaches_the_target(self, tmp_path: Path):
        class Asset(FakeTransport):
            @contextmanager
            def stream(self, method: str, url: str, **kwargs: Any):
                response = make_response(body="", url=url)

                def chunks():
                    yield b"\x89PNG\r\n\x1a\n"
                    yield b"payload"

                yield response, chunks()

        target = tmp_path / "cover.png"
        with scraper_for(Asset()) as scraper:
            assert scraper.get_file(URL, target) == target
        assert target.read_bytes() == b"\x89PNG\r\n\x1a\npayload"

    def test_a_transport_the_tier_owns_is_closed(self):
        from scraper.tiers.direct import DirectTier

        transport = FakeTransport()
        DirectTier(transport).close()
        assert transport.closed

    def test_an_injected_transport_is_left_open(self):
        # Two scrapers over one ScraperConfig(transport=...) is a supported shape, and
        # the first close() used to take the transport out from under the second.
        transport = FakeTransport()
        one = scraper_for(transport)
        two = scraper_for(transport)
        one.close()
        assert not transport.closed
        assert two.get(URL).status_code == 200
        two.close()
        assert not transport.closed, "the injector owns it, and closes it itself"

    def test_explain_names_the_binding_layer_and_the_ladder(self):
        transport = FakeTransport(
            [make_response(403, CHALLENGE_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        with scraper_for(transport, browser=RecordingSolver()) as scraper:
            scraper.get(URL)
            report = scraper.explain(URL)
        assert "example.com" in report
        assert "L9" in report
        assert "clearance" in report
        assert "ladder" in report

    def test_explain_works_before_anything_has_happened(self):
        with scraper_for(FakeTransport()) as scraper:
            assert "nothing has blocked yet" in scraper.explain(URL)


class TestTheHelperSurface:
    def test_every_helper_goes_through_the_same_loop(self, tmp_path: Path):
        # So a challenged site is handled identically whether you asked for HTML or a
        # cover image.
        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "api" in url:
                return make_response(
                    body='{"items": [1, 2]}',
                    url=url,
                    headers={"content-type": "application/json"},
                )
            return make_response(body=PAGE, url=url)

        transport = FakeTransport(handler=serve)
        with scraper_for(transport) as scraper:
            assert scraper.get_json("https://example.com/api/x")["items"] == [1, 2]
            assert scraper.post_json("https://example.com/api/x", data="{}")["items"] == [1, 2]
            assert scraper.post_soup(URL, data={"q": "x"}).select_one("h1").text == "Chapter One"
            assert scraper.submit_form(URL, data={"q": "x"}).status_code == 200
            assert scraper.ping(URL).status_code == 200
            assert scraper.get_file(URL, tmp_path / "page.html").exists()

    def test_a_form_post_declares_its_content_type(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.submit_form(URL, data={"q": "x"})
            assert "x-www-form-urlencoded" in transport.headers_of(0)["content-type"]
            scraper.submit_form(URL, data={"q": "x"}, multipart=True)
            assert transport.headers_of(1)["content-type"].startswith(
                "multipart/form-data; boundary="
            )

    def test_an_upload_arrives_whole_after_a_failed_attempt(self, tmp_path):
        book = tmp_path / "book.epub"
        book.write_bytes(b"PK\x03\x04 pages")
        received = []

        class Converter(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                received.append((self.headers["content-type"], body))
                self.send_response(503 if len(received) == 1 else 200)
                self.end_headers()
                self.wfile.write(b"done")

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Converter)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with Scraper() as scraper, open(book, "rb") as file:
                response = scraper.post(
                    f"http://127.0.0.1:{server.server_port}/convert",
                    data={"output_format": "pdf"},
                    files={"file": (book.name, file)},
                )
        finally:
            server.shutdown()
            server.server_close()

        assert response.text == "done"
        assert len(received) == 2
        for content_type, body in received:
            assert content_type.startswith("multipart/form-data; boundary=")
            assert b"PK\x03\x04 pages" in body
            assert b'name="output_format"' in body

    def test_default_headers_are_applied_to_every_request(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.headers["accept-language"] = "en-GB"
            scraper.get(URL)
        assert transport.headers_of(0)["accept-language"] == "en-GB"

    def test_a_per_request_header_wins_over_a_default(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.headers["accept-language"] = "en-GB"
            scraper.get(URL, headers={"accept-language": "fr-FR"})
        assert transport.headers_of(0)["accept-language"] == "fr-FR"

    def test_a_data_uri_image_needs_no_request(self):
        pytest.importorskip("PIL")
        transport = FakeTransport()
        tiny = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
        with scraper_for(transport) as scraper:
            assert scraper.get_image(tiny).size == (1, 1)
        assert transport.calls == []

    def test_soup_can_be_made_without_fetching(self):
        with scraper_for(FakeTransport()) as scraper:
            assert scraper.make_soup("<p>hi</p>").select_one("p").text == "hi"

    def test_a_cookie_can_be_installed_on_the_transport(self):
        transport = FakeTransport()
        with scraper_for(transport) as scraper:
            scraper.set_cookie("a", "b", domain="example.com")
            assert scraper.cookies.get("a") == "b"


class TestTierUnavailable:
    def test_a_tier_that_cannot_serve_escalates_without_blaming_the_site(self):
        # An archive with no snapshot says nothing about the site's defences, so nothing
        # may be attributed to a layer or written to memory.
        index = "[]"

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "web.archive.org" in url:
                return make_response(body=index, url=url)
            return make_response(body=PAGE, url=url)

        transport = FakeTransport(handler=serve)
        with scraper_for(transport, archive=True) as scraper:
            assert scraper.get(URL).status_code == 200
            assert scraper.knows(URL).binding is None
            assert scraper.knows(URL).tier == "direct"

    def test_a_throttle_by_the_archive_is_not_held_against_the_site(self):
        # The archive's 429 used to come back as the site's, so the site was slowed down
        # and its memory said that it reads behaviour, over a request it never saw.
        index = f'[["timestamp", "original"], ["20260101000000", "{URL}"]]'

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "/cdx/" in url:
                return make_response(body=index, url=url)
            if "web.archive.org" in url:
                return make_response(429, "slow down", url=url)
            return make_response(body=PAGE, url=url)

        with scraper_for(FakeTransport(handler=serve), archive=True) as scraper:
            assert scraper.get(URL).status_code == 200
            learned = scraper.knows(URL)
            assert learned.binding is None
            assert learned.failures == 0
            assert learned.tier == "direct"


class TestSigning:
    def test_a_configured_key_signs_every_request(self):
        pytest.importorskip("cryptography")
        from scraper import BotAuthConfig, BotAuthKey

        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        config = BotAuthConfig(key=BotAuthKey.generate(), agent="https://crawler.test/")
        with scraper_for(transport, botauth=config) as scraper:
            scraper.get(URL)
        headers = transport.headers_of(0)
        assert "signature" in headers
        assert headers["signature-agent"] == "https://crawler.test/"

    def test_nothing_is_signed_without_a_key(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.get(URL)
        assert "signature" not in transport.headers_of(0)


class TestDownloading:
    def test_an_error_page_is_not_written_to_the_callers_file(self, tmp_path: Path):
        # A challenge interstitial is a body, not a status. Writing it where the
        # caller asked for a chapter leaves a file that looks like a successful
        # download and is not one.
        target = tmp_path / "cover.jpg"
        transport = FakeTransport([make_response(403, BLOCK_BODY, url=URL)])
        with scraper_for(transport, archive=False) as scraper:
            with pytest.raises(Exhausted):
                scraper.get_file(URL, target)
        assert not target.exists()

    def test_an_abort_mid_stream_stops_the_download(self, tmp_path: Path):
        target = tmp_path / "big.bin"
        transport = FakeTransport([make_response(body="x" * 1000, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.abort()
            with pytest.raises(Aborted):
                scraper.get_file(URL, target)
        assert not target.exists()

    def test_an_image_is_fetched_through_the_same_loop(self):
        # So a cover behind a challenge is handled exactly like a chapter behind one.
        pytest.importorskip("PIL")
        import base64

        gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
        response = make_response(url=URL, headers={"content-type": "image/gif"})
        response._content = gif  # noqa: SLF001
        transport = FakeTransport([response])
        with scraper_for(transport) as scraper:
            assert scraper.get_image(URL).size == (1, 1)
        assert transport.headers_of(0)["accept"].startswith("image/")

    def test_an_answer_that_is_no_image_is_told_by_what_it_is(self):
        # Pillow names the buffer in memory, and an address differs in every message.
        pytest.importorskip("PIL")
        page = make_response(body=PAGE, url=URL, headers={"content-type": "text/html; charset=x"})
        with scraper_for(FakeTransport([page])) as scraper:
            with pytest.raises(OSError) as caught:
                scraper.get_image(URL)
        assert summarise(caught.value) == [
            f"What the site served in place of an image could not be read: {URL}",
            f"The answer is no image but text/html of {len(PAGE)} bytes.",
        ]

    def test_an_answer_that_is_no_json_is_not_a_site_out_of_reach(self):
        page = make_response(body=PAGE, url=URL, headers={"content-type": "text/html"})
        for ask in ("get_json", "post_json"):
            with scraper_for(FakeTransport([page])) as scraper:
                with pytest.raises(ValueError) as caught:
                    getattr(scraper, ask)(URL)
            assert failure_kind(caught.value) == "bad_json"
            assert summarise(caught.value) == [
                f"The site answered with something that is not the data it should be: {URL}"
            ]

    def test_a_caller_header_survives_the_image_accept_header(self):
        pytest.importorskip("PIL")
        import base64

        gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
        response = make_response(url=URL, headers={"content-type": "image/gif"})
        response._content = gif  # noqa: SLF001
        with scraper_for(FakeTransport([response])) as scraper:
            transport = scraper.transport
            scraper.get_image(URL, headers={"Referer": "https://example.com/novel/"})
        assert transport.headers_of(0)["referer"] == "https://example.com/novel/"  # type: ignore[attr-defined]


class TestTheTopicGuardInTheLoop:
    ON_TOPIC = (
        "<html><body>chapter translation novel protagonist cultivation sect "
        "elder disciple sword qi realm " + SITE_WORDS + "</body></html>"
    )
    OFF_TOPIC = (
        "<html><body>quarterly amortisation schedules reconciled against "
        "depreciating municipal bond covenants actuarial tables</body></html>"
    )

    def serve_then_stray(self, on_topic_count: int = 6):
        pages = [self.ON_TOPIC] * on_topic_count + [self.OFF_TOPIC]
        index = {"n": 0}

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            body = pages[min(index["n"], len(pages) - 1)]
            index["n"] += 1
            return make_response(body=body, url=url)

        return serve

    def test_a_warning_policy_returns_the_page_and_says_so(self, caplog):
        # The default for a caller who wants to make the judgement themselves. Raising
        # is right for a pipeline that writes what it fetches; warning is right for
        # one that inspects first.
        transport = FakeTransport(handler=self.serve_then_stray())
        with scraper_for(transport, guard_topic=True, on_decoy="warn") as scraper:
            for number in range(6):
                scraper.get(f"{URL}?p={number}")
            with caplog.at_level("WARNING", logger="scraper.session"):
                response = scraper.get("https://example.com/maze/1")
        assert response.status_code == 200
        assert "decoy" in caplog.text

    def test_a_decoy_is_recorded_even_when_it_is_not_raised(self):
        transport = FakeTransport(handler=self.serve_then_stray())
        with scraper_for(transport, guard_topic=True, on_decoy="warn") as scraper:
            for number in range(6):
                scraper.get(f"{URL}?p={number}")
            scraper.get("https://example.com/maze/1")
            assert scraper.knows(URL).is_decoy("https://example.com/maze/1")

    def test_a_binary_body_is_not_measured_for_vocabulary(self):
        # An image has no prose, and scoring one would drive the overlap to zero and
        # accuse every cover on the site.
        image = make_response(body="\x00\x01binary", url=URL, headers={"content-type": "image/png"})
        transport = FakeTransport(handler=self.serve_then_stray())
        with scraper_for(transport, guard_topic=True, on_decoy="raise") as scraper:
            for number in range(6):
                scraper.get(f"{URL}?p={number}")
            scraper.transport.replies = [image]  # type: ignore[attr-defined]
            scraper.transport.handler = None  # type: ignore[attr-defined]
            assert scraper.get(f"{URL}/cover.png").status_code == 200

    def test_an_empty_body_is_not_measured_either(self):
        empty = make_response(body="", url=URL)
        transport = FakeTransport(handler=self.serve_then_stray())
        with scraper_for(transport, guard_topic=True, on_decoy="raise") as scraper:
            for number in range(6):
                scraper.get(f"{URL}?p={number}")
            scraper.transport.replies = [empty]  # type: ignore[attr-defined]
            scraper.transport.handler = None  # type: ignore[attr-defined]
            assert scraper.get(f"{URL}?p=empty").status_code == 200

    def test_a_parser_that_is_not_installed_falls_back_to_raw_words(self):
        # `parser` is a caller setting, and one naming a parser that is not installed
        # would otherwise take down every fetch rather than just the markup cleanup.
        from scraper.session import _visible_text

        assert "hello" in _visible_text("<p>hello</p>", "a-parser-nobody-installed")

    def test_script_content_is_not_part_of_the_vocabulary(self):
        """Site JavaScript is identical on every page, including the decoys.

        Measuring it makes every page look on-topic, which turns the guard off
        without anyone changing a setting.
        """
        from scraper.session import _visible_text

        text = _visible_text("<script>var telemetry=1</script><p>chapter one</p>", "lxml")
        assert "telemetry" not in text
        assert "chapter one" in text

    def test_the_guard_reports_what_it_has_learned(self):
        transport = FakeTransport(handler=self.serve_then_stray())
        with scraper_for(transport, guard_topic=True) as scraper:
            for number in range(3):
                scraper.get(f"{URL}?p={number}")
            assert "topic guard" in scraper.explain(URL)


class TestWiringFaults:
    def test_a_tier_the_scraper_never_built_is_a_wiring_bug_not_a_block(self):
        # The planner only names capabilities built from the same config, so this can
        # only be a programming error — and it must not read as a site refusing us.
        with scraper_for(FakeTransport()) as scraper:
            with pytest.raises(KeyError, match="no tier named"):
                scraper._tier("clearance")  # noqa: SLF001

    def test_a_tier_that_will_not_close_does_not_break_the_context_manager(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        scraper = scraper_for(transport)

        def explode() -> None:
            raise RuntimeError("this tier is stuck")

        with scraper:
            scraper.get(URL)
            for tier in scraper._tiers.values():  # noqa: SLF001
                tier.close = explode  # type: ignore[method-assign]

    def test_a_managed_provider_is_wired_when_one_is_configured(self):
        def provider(method: str, url: str, **options: Any) -> requests.Response:
            return make_response(body=PAGE, url=url)

        with scraper_for(FakeTransport(), managed=provider) as scraper:
            assert scraper._tier("managed") is not None  # noqa: SLF001

    def test_links_with_nothing_to_resolve_against_still_come_back(self):
        # No origin, no previous page and no explicit base: there is no profile to ask
        # about recorded decoys, and the answer is the links, not an empty frontier.
        config = ScraperConfig(transport=FakeTransport(), remember=False, guard_topic=False)
        with Scraper(origin="", config=config) as scraper:
            found = scraper.links('<a href="https://example.com/next">next</a>')
        assert [link.url for link in found] == ["https://example.com/next"]

    def test_a_body_that_cannot_be_read_is_not_a_failed_fetch(self):
        """A consumed or broken stream costs the topic check, not the response.

        The guard is a heuristic backstop; a body it could not read is a reason to
        skip it, not to fail a request that already succeeded.
        """
        from scraper.session import Scraper as _Scraper

        class Unreadable(requests.Response):
            @property
            def content(self) -> bytes:  # type: ignore[override]
                raise RuntimeError("the stream was already consumed")

        assert _Scraper._peek(Unreadable()) == ""  # noqa: SLF001

    def test_a_wait_the_server_asked_for_is_actually_waited_out(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # A 503 with a retry-after is the origin naming when it will be back, and it
        # is not a detection event — retrying immediately spends an attempt on a
        # certainty and looks like exactly the impatience the behavioural layer reads.
        #
        # The sleeps are added up rather than timed. The Windows clock moves in steps of
        # about 16ms, so a real 50ms wait could measure as 47 and fail this at random.
        slept: List[float] = []
        asked_after: List[float] = []
        monkeypatch.setattr(time, "sleep", slept.append)

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            asked_after.append(sum(slept))
            if len(asked_after) == 1:
                return make_response(503, "maintenance", url=url, headers={"retry-after": "7"})
            return make_response(body=PAGE, url=url)

        with scraper_for(FakeTransport(handler=serve)) as scraper:
            assert scraper.get(URL).status_code == 200
        assert asked_after == [0, 7], "seconds slept before each of the two requests"

    def test_an_abort_while_queued_behind_another_request_is_honoured(self):
        # Concurrency is capped per address, so a request can be waiting on a slot
        # rather than on the network. Cancellation has to be seen there too, or a
        # cancelled job sits until whoever holds the slot is done.
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        raised: List[BaseException] = []
        with scraper_for(transport, max_sessions_per_exit=1) as scraper:
            gate = scraper.exits.slot(scraper.exits.lease(scraper.memory.key(URL)))
            assert gate.acquire(timeout=1)

            def fetch() -> None:
                try:
                    scraper.get(URL)
                except BaseException as exc:  # noqa: BLE001 - reported on the main thread
                    raised.append(exc)

            worker = threading.Thread(target=fetch, daemon=True)
            worker.start()
            time.sleep(0.1)
            scraper.abort()
            worker.join(timeout=5)
            gate.release()

        assert raised and isinstance(raised[0], Aborted)
        assert transport.calls == [], "the request must never have gone out"

    def test_a_clearance_earned_by_a_previous_identity_is_never_sent(self):
        """Kept out of the call rather than sent and rejected.

        A clearance under the wrong identity produces a challenge, and a challenge
        there reads as the solver having failed rather than as the address having
        changed underneath it — which starts a re-solve loop on a fresh exit each
        time.
        """
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            scraper.knows(URL).clearance = {
                "origin": "https://example.com/",
                "cookies": {"cf_clearance": "earned-by-someone-else"},
                "identity_token": "a-token-from-a-retired-exit",
                "expires_at": time.time() + 600,
            }
            scraper.get(URL)
        assert "cookies" not in transport.calls[0][2]

    def test_a_decoy_can_be_recorded_without_warning_or_raising(self, caplog):
        on_topic = (
            "<html><body>chapter translation novel protagonist cultivation sect "
            "elder disciple sword qi realm " + SITE_WORDS + "</body></html>"
        )
        off_topic = (
            "<html><body>quarterly amortisation schedules reconciled against "
            "depreciating municipal bond covenants actuarial tables</body></html>"
        )
        pages = [on_topic] * 6 + [off_topic]
        index = {"n": 0}

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            body = pages[min(index["n"], len(pages) - 1)]
            index["n"] += 1
            return make_response(body=body, url=url)

        with scraper_for(
            FakeTransport(handler=serve), guard_topic=True, on_decoy="ignore"
        ) as scraper:
            for number in range(6):
                scraper.get(f"{URL}?p={number}")
            with caplog.at_level("WARNING", logger="scraper.session"):
                scraper.get("https://example.com/maze/1")
            # Still written to the profile: the next run's frontier needs to know,
            # even for a caller who does not want to hear about it now.
            assert scraper.knows(URL).is_decoy("https://example.com/maze/1")
        assert caplog.text == ""


class TestWarmUpTolerance:
    def test_a_homepage_that_will_not_load_does_not_stop_the_deep_page(self):
        """A soft signal must not become a hard stop.

        The homepage failing is worth knowing about, but the page the caller actually
        asked for may still work, and refusing to try guarantees it does not.
        """
        from scraper import PacingPolicy

        deep = {"n": 0}

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if url == "https://example.com/":
                return make_response(403, BLOCK_BODY, url=url)
            deep["n"] += 1
            if deep["n"] == 1:
                # The first refusal is what makes the planner warm up at all.
                return make_response(429, "slow", url=url, headers={"retry-after": "0"})
            return make_response(body=PAGE, url=url)

        transport = FakeTransport(handler=serve)
        config = ScraperConfig(
            transport=transport,
            pacing=PacingPolicy(interval=0.0, floor=0.0, warmup=True, warmup_ttl=0.0),
            remember=False,
            guard_topic=False,
            raise_for_status=False,
        )
        with Scraper(origin="https://example.com", config=config) as scraper:
            assert scraper.get(URL).status_code == 200
        assert "https://example.com/" in transport.urls, "the warm-up has to have been tried"


class TestWhatAFailedResponseTeaches:
    """The ledger has to mean something, and it only does if a refusal is not filed
    as a success. Every case below used to write the opposite of what happened.
    """

    def test_an_unmatched_client_error_is_not_a_success(self):
        # A site answering 439 to everything: no diagnosis matches, so the planner
        # proceeds and the response is handed back for `raise_for_status`. What must
        # not happen is memory concluding that the tier it just used works.
        transport = FakeTransport([make_response(439, "nope", url=URL)])
        with scraper_for(transport) as scraper:
            assert scraper.get(URL).status_code == 439
            profile = scraper.knows(URL)
            assert profile.successes == 0
            assert profile.tier == ""

    def test_a_hostile_status_counts_against_the_origin_without_naming_a_layer(self):
        transport = FakeTransport([make_response(402, "pay up", url=URL)])
        with scraper_for(transport) as scraper:
            assert scraper.get(URL).status_code == 402
            profile = scraper.knows(URL)
            assert profile.failures == 1
            assert profile.successes == 0
            # No layer: 402 does not say which one, and naming one would retire a
            # healthy exit.
            assert profile.binding is None

    def test_a_missing_page_is_neither_a_success_nor_a_failure(self):
        # A 404 is the site's answer about a path. It says nothing about this
        # visitor, so it must not move the ledger in either direction.
        transport = FakeTransport([make_response(404, "gone", url=URL)])
        with scraper_for(transport) as scraper:
            assert scraper.get(URL).status_code == 404
            profile = scraper.knows(URL)
            assert profile.successes == 0
            assert profile.failures == 0

    def test_a_redirect_still_counts_as_reached(self):
        transport = FakeTransport(
            [make_response(301, "", url=URL, headers={"location": "/elsewhere"})]
        )
        with scraper_for(transport) as scraper:
            assert scraper.get(URL).status_code == 301
            assert scraper.knows(URL).successes == 1
            assert scraper.knows(URL).tier == "direct"

    def test_a_throttle_is_counted_once(self):
        # `_apply` records the throttle with the widened interval; the loop used to
        # record it again, so `promote_after=3` tripped on the second 429 and
        # escalated to a tier the caller never configured.
        transport = FakeTransport(
            [
                make_response(429, "slow", url=URL, headers={"retry-after": "0"}),
                make_response(body=PAGE, url=URL),
            ]
        )
        with scraper_for(transport) as scraper:
            assert scraper.get(URL).status_code == 200
            assert scraper.knows(URL).failures == 1

    def test_a_failure_with_nothing_to_attribute_keeps_the_known_layer(self):
        from scraper.memory import Memory

        memory = Memory()
        memory.record_failure(URL, Layer.MANAGED_CHALLENGE)
        assert memory.profile(URL).binding is Layer.MANAGED_CHALLENGE
        memory.record_failure(URL, None)
        assert memory.profile(URL).binding is Layer.MANAGED_CHALLENGE
        assert memory.profile(URL).failures == 2


class TestRotationIsReachable:
    """A dead exit is not a reputation block, and a pool of them can still move.

    `ExitKind.TOR.reach` is empty and honestly so — Tor exit lists are published — but
    the planner asked that question before every rotation, so with a tor-pool
    configured `Move.ROTATE` was never emitted and `ExitPool.rotate`/`report` were
    unreachable from `fetch`.
    """

    def test_a_pool_of_tor_exits_rotates_off_a_dead_one(self):
        def explode(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            raise requests.ConnectionError("connection reset")

        transport = FakeTransport(handler=explode)
        exits = [TorPoolSpec(url="socks5h://pool.test:9250", api_url="http://pool.test:1")]
        with scraper_for(transport, exits=exits, max_attempts=3, max_rotations=2) as scraper:
            before = scraper.exits.lease("example.com").exit_id
            with pytest.raises(Exhausted):
                scraper.get(URL)
            assert scraper.exits.lease("example.com").exit_id != before, (
                "the pool never moved, so rotate() was never reached"
            )

    def test_a_reputation_block_still_refuses_to_rotate_among_published_ranges(self):
        # The half of the old check that was right, kept: every Tor address is in a
        # published range, so replacing one with another cannot clear layer 1.
        transport = FakeTransport([make_response(403, "banned", url=URL, headers={"cf-ray": "x"})])
        exits = [TorPoolSpec(url="socks5h://pool.test:9250", api_url="http://pool.test:1")]
        with scraper_for(transport, exits=exits, max_attempts=2, max_rotations=2) as scraper:
            with pytest.raises(Blocked) as caught:
                scraper.get(URL)
        assert "reputation" in str(caught.value) or caught.value.layer is not None


class PickySolver(RecordingSolver):
    """Passes from the addresses it is told, and finishes empty-handed from the rest."""

    def __init__(self, *lets_in: str, error: Optional[Exception] = None) -> None:
        super().__init__()
        self.lets_in = lets_in
        self.error = error

    @property
    def tried(self) -> List[Optional[str]]:
        return [call["proxy"] for call in self.calls]

    def solve(self, url: str, **kwargs: Any) -> SolveResult:
        result = super().solve(url, **kwargs)
        if kwargs.get("proxy") in self.lets_in:
            return result
        if self.error is not None:
            raise self.error
        return SolveResult(cookies={}, user_agent=self.user_agent)


class TestARefusedDirectConnectionTriesTheProxies:
    """Found live: a direct connection was refused and the tor-pool beside it never asked."""

    TOR = "http://tor.test:1"

    @classmethod
    def exits(cls) -> List[ExitSpec]:
        return [ExitSpec(), ExitSpec(url=cls.TOR, kind=ExitKind.TOR, label="tor")]

    @classmethod
    def only_by_proxy(cls, method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
        if kwargs.get("proxies"):
            return make_response(body=PAGE, url=url)
        return make_response(403, "<html>no</html>", url=url, headers={"cf-ray": "1"})

    @pytest.mark.parametrize("failures", [0, 9])
    def test_the_page_arrives_through_the_proxy(self, failures: int):
        transport = FakeTransport(handler=self.only_by_proxy)
        with scraper_for(transport, exits=self.exits()) as scraper:
            for _ in range(failures):
                scraper.memory.record_failure(URL, Layer.BOT_MANAGEMENT)
            assert scraper.get(URL).status_code == 200
            assert scraper.exits.kind_for("example.com") is ExitKind.TOR

    def test_without_a_proxy_it_is_asked_once(self):
        transport = FakeTransport(handler=self.only_by_proxy)
        with scraper_for(transport) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.SUPER_BOT_FIGHT
        assert len(transport.calls) == 1


class TestARefusedBrowserTriesTheNextAddress:
    """Found live: over a VPN no browser passed on the direct connection, while some exits of
    a tor-pool let one in. The library stopped at the first address."""

    A, B, C = "http://a.test:1", "http://b.test:1", "http://c.test:1"

    @classmethod
    def exits(cls) -> List[ExitSpec]:
        return [
            ExitSpec(url=url, kind=ExitKind.DATACENTER, label=url[7])
            for url in (cls.A, cls.B, cls.C)
        ]

    @staticmethod
    def until_cleared(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
        if "cf_clearance" in str(kwargs.get("cookies")):
            return make_response(body=PAGE, url=url)
        return make_response(403, CHALLENGE_BODY, url=url, headers={"cf-mitigated": "challenge"})

    def test_the_page_arrives_through_the_address_that_let_it_in(self):
        solver = PickySolver(self.C)
        transport = FakeTransport(handler=self.until_cleared)
        with scraper_for(transport, browser=solver, exits=self.exits()) as scraper:
            assert scraper.get(URL).status_code == 200
            assert solver.tried == [self.A, self.B, self.C]
            # And it stays there: the clearance is good on no other.
            assert scraper.get(URL).status_code == 200
            assert len(solver.calls) == 3
            assert scraper.exits.lease("example.com").spec.url == self.C

    def test_it_stops_after_as_many_addresses_as_allowed(self):
        solver = PickySolver(self.C)
        transport = FakeTransport(handler=self.until_cleared)
        with scraper_for(transport, browser=solver, exits=self.exits(), max_rotations=1) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.MANAGED_CHALLENGE
        assert solver.tried == [self.A, self.B]

    def test_a_person_is_not_shown_one_window_after_the_other(self):
        solver = PickySolver(self.C)
        solver.interactive = True
        transport = FakeTransport(handler=self.until_cleared)
        with scraper_for(transport, browser=solver, exits=self.exits()) as scraper:
            with pytest.raises(Exhausted):
                scraper.get(URL)
        assert solver.tried == [self.A]

    def test_an_exit_the_browser_cannot_load_through_is_left(self):
        # It used to leave `get()` as an error of the browser protocol.
        solver = PickySolver(self.B, error=PageNotLoaded("net::ERR_SOCKS_CONNECTION_FAILED"))
        transport = FakeTransport(handler=self.until_cleared)
        with scraper_for(transport, browser=solver, exits=self.exits()) as scraper:
            assert scraper.get(URL).status_code == 200
        assert solver.tried == [self.A, self.B]

    def test_without_a_proxy_that_error_is_the_callers(self):
        solver = PickySolver(error=PageNotLoaded("net::ERR_NAME_NOT_RESOLVED"))
        transport = FakeTransport(handler=self.until_cleared)
        with scraper_for(transport, browser=solver) as scraper:
            with pytest.raises(PageNotLoaded):
                scraper.get(URL)
        assert len(solver.calls) == 1


class TestATorChallengeFallsBackToDirect:
    """From a report: 4193 of 4271 requests to one site failed on a challenge over Tor.

    An origin held on Tor stayed there. A challenge never moved it, even with a direct
    connection free, so every page stopped after a single attempt. Checked live on five
    sites that challenge Tor: all five moved, and one of them then served the page.
    """

    @staticmethod
    def exits() -> List[ExitSpec]:
        return [
            ExitSpec(url="socks5h://tor.test:9050", kind=ExitKind.TOR, label="tor"),
            ExitSpec(kind=ExitKind.DIRECT, label="direct"),
        ]

    @staticmethod
    def only_tor_is_challenged(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
        if kwargs.get("proxies"):
            return make_response(
                403, CHALLENGE_BODY, url=url, headers={"cf-mitigated": "challenge"}
            )
        return make_response(body=PAGE, url=url)

    @staticmethod
    def hold_on_tor(scraper: Scraper) -> None:
        """Leave the origin on Tor with the direct connection usable again."""
        scraper.exits.lease("example.com")
        scraper.exits.rotate("example.com", Layer.IP_REPUTATION)
        scraper.exits._retired.clear()
        assert scraper.exits.kind_for("example.com") is ExitKind.TOR

    def test_the_page_arrives_and_the_origin_stays_there(self):
        transport = FakeTransport(handler=self.only_tor_is_challenged)
        with scraper_for(transport, exits=self.exits()) as scraper:
            self.hold_on_tor(scraper)
            assert scraper.get(URL).text == PAGE
            assert len(transport.calls) == 2, "one refusal on Tor, one page from here"
            assert scraper.get(URL).text == PAGE
            assert len(transport.calls) == 3, "the next page went to Tor again"
            assert "exits         : direct" in scraper.explain(URL)

    def test_a_browser_is_not_started_for_what_the_address_caused(self):
        # Neither now nor on the next page. A layer remembered from Tor starts every
        # later request at the browser, and a page with no challenge earns no clearance.
        solver = RecordingSolver()
        transport = FakeTransport(handler=self.only_tor_is_challenged)
        with scraper_for(transport, exits=self.exits(), browser=solver) as scraper:
            self.hold_on_tor(scraper)
            scraper.get(URL)
            scraper.get(URL)
            assert solver.calls == []
            assert scraper.knows(URL).binding is None

    def test_challenged_on_both_still_reaches_the_browser(self):
        def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "cf_clearance" in str(kwargs):
                return make_response(body=PAGE, url=url)
            return make_response(
                403, CHALLENGE_BODY, url=url, headers={"cf-mitigated": "challenge"}
            )

        solver = RecordingSolver()
        with scraper_for(
            FakeTransport(handler=handler), exits=self.exits(), browser=solver
        ) as scraper:
            self.hold_on_tor(scraper)
            assert scraper.get(URL).text == PAGE
            assert [call["proxy"] for call in solver.calls] == [""], "solved from here, once"

    def test_requests_in_flight_together_all_arrive(self):
        # Both leave over Tor before either is answered, so the second is told about an
        # address the origin has left by then.
        both_sent = threading.Barrier(2, timeout=5)

        def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if kwargs.get("proxies"):
                both_sent.wait()
            return self.only_tor_is_challenged(method, url, kwargs)

        with scraper_for(FakeTransport(handler=handler), exits=self.exits()) as scraper:
            self.hold_on_tor(scraper)
            pages: List[str] = []
            threads = [
                threading.Thread(target=lambda: pages.append(scraper.get(URL).text))
                for _ in range(2)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            assert pages == [PAGE, PAGE]
            assert scraper.exits.kind_for("example.com") is ExitKind.DIRECT

    def test_with_only_tor_configured_it_still_stops_and_says_why(self):
        transport = FakeTransport(handler=self.only_tor_is_challenged)
        with scraper_for(transport, exits=self.exits()[:1]) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.MANAGED_CHALLENGE
        assert len(transport.calls) == 1


class TestACallerCanNameARefusalWeCannotSee:
    """A ``200`` carrying ``{"success": false}`` is content as far as any detector goes.

    The schema is the site's own, so only the caller can read it. Without a way to say
    so, such a site is a run of unbroken successes that returns nothing: no layer is
    attributed, no address is blamed, and the diagnosis reports perfect health while
    every chapter comes back empty.
    """

    REFUSAL = '{"success": false, "message": "too many requests from this address"}'

    @staticmethod
    def _check(response: requests.Response, body: str) -> Optional[Diagnosis]:
        if '"success": false' not in body:
            return None
        return Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "the address is over its quota")

    def test_the_declared_refusal_rotates_the_address(self):
        transport = FakeTransport(
            [
                make_response(body=self.REFUSAL, url=URL, headers={"content-type": "text/json"}),
                make_response(body=PAGE, url=URL),
            ]
        )
        exits = [
            ExitSpec(url="http://a.test:1", kind=ExitKind.RESIDENTIAL, label="a"),
            ExitSpec(url="http://b.test:1", kind=ExitKind.RESIDENTIAL, label="b"),
        ]
        with scraper_for(transport, exits=exits, check_response=self._check) as scraper:
            before = scraper.exits.lease("example.com").exit_id
            assert scraper.get(URL).text == PAGE
            assert scraper.exits.lease("example.com").exit_id != before

    def test_the_origin_is_told_it_failed(self, tmp_path: Path):
        transport = FakeTransport(
            [
                make_response(body=self.REFUSAL, url=URL, headers={"content-type": "text/json"}),
                make_response(body=PAGE, url=URL),
            ]
        )
        exits = [
            ExitSpec(url="http://a.test:1", kind=ExitKind.RESIDENTIAL, label="a"),
            ExitSpec(url="http://b.test:1", kind=ExitKind.RESIDENTIAL, label="b"),
        ]
        with scraper_for(
            transport,
            exits=exits,
            check_response=self._check,
            remember=True,
            data_dir=tmp_path,
        ) as scraper:
            scraper.get(URL)
            assert scraper.knows(URL).binding is Layer.IP_REPUTATION

    def test_returning_none_leaves_the_response_alone(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport, check_response=lambda response, body: None) as scraper:
            assert scraper.get(URL).text == PAGE

    def test_a_check_is_not_asked_about_a_response_already_diagnosed(self):
        asked: List[str] = []

        def check(response: requests.Response, body: str) -> Optional[Diagnosis]:
            asked.append(body)
            return None

        transport = FakeTransport(
            [make_response(403, BLOCK_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        exits = [
            ExitSpec(url="http://a.test:1", kind=ExitKind.RESIDENTIAL, label="a"),
            ExitSpec(url="http://b.test:1", kind=ExitKind.RESIDENTIAL, label="b"),
        ]
        with scraper_for(transport, exits=exits, check_response=check) as scraper:
            scraper.get(URL)
        assert BLOCK_BODY not in asked

    def test_a_check_that_raises_does_not_take_the_request_down(self):
        def explode(response: requests.Response, body: str) -> Optional[Diagnosis]:
            raise RuntimeError("the source's own bug")

        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport, check_response=explode) as scraper:
            assert scraper.get(URL).text == PAGE

    def test_it_can_be_attached_after_construction(self):
        # The session is often opened by a framework and handed to the code that
        # knows the schema, which is why this is not config-only.
        transport = FakeTransport(
            [
                make_response(body=self.REFUSAL, url=URL, headers={"content-type": "text/json"}),
                make_response(body=PAGE, url=URL),
            ]
        )
        exits = [
            ExitSpec(url="http://a.test:1", kind=ExitKind.RESIDENTIAL, label="a"),
            ExitSpec(url="http://b.test:1", kind=ExitKind.RESIDENTIAL, label="b"),
        ]
        with scraper_for(transport, exits=exits) as scraper:
            scraper.check_response = self._check
            assert scraper.get(URL).text == PAGE


class TestAnOptionalExtraNamesItself:
    def test_get_image_without_pillow_names_the_extra(self, monkeypatch: Any):
        import builtins

        from scraper.exceptions import MissingDependency

        real_import = builtins.__import__

        def no_pillow(name: str, *args: Any, **kwargs: Any):
            if name == "PIL":
                raise ImportError("No module named 'PIL'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_pillow)
        with scraper_for(FakeTransport()) as scraper:
            with pytest.raises(MissingDependency, match=r"lncrawl-scraper\[image\]"):
                scraper.get_image("https://example.com/cover.jpg")


class TestRenderingWhatHttpCannotReach:
    """The HTML is a shell and JavaScript fills it in.

    No layer is binding — a clearance changes nothing, because plain HTTP carrying the
    cookie returns the same empty shell. So this is deliberately not a tier, nothing
    escalates into it, and the caller asks for it because it knows the site.
    """

    def test_no_solver_is_unavailable_rather_than_blocked(self):
        # Blocked would be a claim about the site's defences. Nothing is defending.
        with scraper_for(FakeTransport()) as scraper:
            with pytest.raises(TierUnavailable, match="there is none to use"):
                scraper.render_soup(URL)

    def test_a_rendered_page_is_parsed_like_any_other(self):
        with scraper_for(FakeTransport(), browser=RenderingSolver()) as scraper:
            soup = scraper.render_soup(URL, wait_for="h1")
            assert soup.select_one("h1").text == "Chapter One"

    def test_what_the_page_asked_for_comes_back_with_it(self):
        from scraper import PageCall, RenderedPage

        call = PageCall("https://example.com/api/chapters", "fetch", 200)

        class Listing(RenderingSolver):
            def render(self, url: str, **kwargs: Any) -> str:
                return RenderedPage(self.html, url, calls=[call])

        with scraper_for(FakeTransport(), browser=Listing()) as scraper:
            assert scraper.render(URL).calls == (call,)

    def test_a_solver_that_returns_plain_text_lists_nothing(self):
        # One type for the caller, whatever the solver is. Empty is "not said".
        with scraper_for(FakeTransport(), browser=RenderingSolver()) as scraper:
            page = scraper.render(URL)
        assert "Chapter One" in page and page.calls == () and page.url == ""

    def test_the_selector_and_the_held_address_reach_the_solver(self):
        # A render from a different address than the origin is held on presents a second
        # visitor to a site already being paced as one.
        solver = RenderingSolver()
        exits = [ExitSpec(url="http://res.test:1", kind=ExitKind.RESIDENTIAL)]
        with scraper_for(FakeTransport(), browser=solver, exits=exits) as scraper:
            scraper.render(URL, wait_for="#chapters", timeout=12.0)
        assert solver.calls == [
            {
                "url": URL,
                "wait_for": "#chapters",
                "proxy": "http://res.test:1",
                "timeout": 12.0,
            }
        ]

    def test_an_address_no_browser_can_use_is_unavailable_rather_than_dropped(self):
        # A pool lease's URL carries the session key as its SOCKS5 username, and a
        # browser cannot send one. Launching without it would leave by whichever
        # instance the pool picks for an unnamed caller, so the render would read a
        # different address than the origin is being paced and held on — and the pool
        # here cannot be asked for a credential-free port, so there is nothing to use.
        solver = RenderingSolver()
        exits = [TorPoolSpec(api_url="http://127.0.0.1:1", token="tp_x")]
        with scraper_for(FakeTransport(), browser=solver, exits=exits) as scraper:
            with pytest.raises(TierUnavailable, match="cannot send"):
                scraper.render(URL)
        assert solver.calls == []

    def test_a_render_is_not_recorded_as_a_tier_that_works(self):
        # A page the browser rendered is no evidence that the HTTP ladder works, and
        # recording it as a success would zero the failures that promote a diagnosis.
        with scraper_for(FakeTransport(), browser=RenderingSolver()) as scraper:
            scraper.memory.record_failure(URL, Layer.BEHAVIOURAL)
            scraper.render(URL)
            profile = scraper.knows(URL)
        assert profile.tier == ""
        assert profile.successes == 0
        assert profile.consecutive_failures == 1

    def test_a_render_still_joins_the_referrer_chain(self):
        with scraper_for(FakeTransport(), browser=RenderingSolver()) as scraper:
            scraper.render(URL)
            assert scraper.last_url == URL
            assert scraper.trail.referer("https://example.com/novel/other") == URL

    def test_a_render_waits_its_turn_like_a_request(self):
        # Same lease, same gate, same clock: a browser that ignored the pacing would
        # arrive as a burst against an origin the HTTP path is carefully spacing.
        from scraper import PacingPolicy

        slow = PacingPolicy(interval=30.0, floor=30.0, warmup=False, pause_chance=0.0)
        with scraper_for(FakeTransport(), browser=RenderingSolver(), pacing=slow) as scraper:
            scraper.render(URL)
            cancelled = threading.Event()
            cancelled.set()
            started = time.monotonic()
            with pytest.raises(Aborted):
                scraper.render(URL, signal=cancelled)
            assert time.monotonic() - started < 1.0

    def test_a_render_in_progress_can_be_cancelled(self):
        """The pacing honoured the signal and the browser never heard of it."""
        job = threading.Event()

        class Stoppable(RenderingSolver):
            cancellable = True

            def render(self, url: str, *, signal: Any = None, **_: Any) -> str:
                job.set()
                if signal.is_set():
                    raise Aborted("aborted by signal")
                return self.html

        with scraper_for(FakeTransport(), browser=Stoppable()) as scraper:
            with pytest.raises(Aborted):
                scraper.render(URL, signal=job)

    def test_a_url_recorded_as_a_decoy_is_not_rendered_either(self):
        with scraper_for(FakeTransport(), browser=RenderingSolver(), on_decoy="raise") as scraper:
            scraper.knows(URL).note_decoy(URL)
            with pytest.raises(Poisoned):
                scraper.render(URL)

    def test_rendered_content_goes_through_the_decoy_guard(self):
        # The check has to happen on the way out, and a rendered page is the same
        # material as a fetched one — a maze that only appears after hydration is
        # exactly what a render would otherwise smuggle past the guard.
        on_topic = (
            "<html><body>chapter translation novel protagonist cultivation sect "
            "elder disciple sword qi realm " + SITE_WORDS + "</body></html>"
        )
        off_topic = (
            "<html><body>quarterly amortisation schedules reconciled against "
            "depreciating municipal bond covenants actuarial tables</body></html>"
        )
        solver = RenderingSolver(on_topic)
        with scraper_for(
            FakeTransport(), browser=solver, guard_topic=True, on_decoy="raise"
        ) as scraper:
            for number in range(6):
                scraper.render(f"{URL}?p={number}")
            solver.html = off_topic
            with pytest.raises(Poisoned):
                scraper.render("https://example.com/maze/1")


class TestRevalidation:
    """Conditional requests, and why they are opt-in.

    A 304 carries no body and this library keeps no response cache, so applying this
    underneath `get_soup` would hand a caller an empty page and a report of nothing
    found — a worse outcome than the download it saved. Recording the validators is
    automatic; sending them is one explicit call.
    """

    HEADERS = {
        "content-type": "text/html",
        "etag": 'W/"abc123"',
        "last-modified": "Wed, 21 Oct 2026 07:28:00 GMT",
    }

    def test_nothing_recorded_means_do_the_work_without_asking(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        with scraper_for(transport) as scraper:
            assert scraper.unchanged(URL) is False
        assert transport.calls == [], "an origin with no validator costs no request"

    def test_a_recorded_page_is_revalidated_with_both_validators(self):
        transport = FakeTransport(
            [
                make_response(body=PAGE, url=URL, headers=self.HEADERS),
                make_response(304, "", url=URL, headers={"etag": 'W/"abc123"'}),
            ]
        )
        with scraper_for(transport) as scraper:
            scraper.get_soup(URL)
            assert scraper.unchanged(URL) is True
        sent = transport.headers_of(1)
        assert sent["if-none-match"] == 'W/"abc123"'
        assert sent["if-modified-since"] == "Wed, 21 Oct 2026 07:28:00 GMT"

    def test_a_body_in_reply_means_it_moved(self):
        moved = dict(self.HEADERS)
        moved["etag"] = 'W/"def456"'
        transport = FakeTransport(
            [
                make_response(body=PAGE, url=URL, headers=self.HEADERS),
                make_response(body=PAGE + "<p>more</p>", url=URL, headers=moved),
            ]
        )
        with scraper_for(transport) as scraper:
            scraper.get_soup(URL)
            assert scraper.unchanged(URL) is False
            # The new validator replaces the old one, or the next check asks about a
            # version of the page that is already gone.
            assert scraper.knows(URL).validators_for(URL)["etag"] == 'W/"def456"'

    def test_a_soup_request_never_sends_a_validator_of_its_own(self):
        # The trap: transparent revalidation returns a 304 with no body, and every
        # selector on the resulting soup finds nothing while nothing raises.
        transport = FakeTransport(
            handler=lambda m, u, k: make_response(body=PAGE, url=u, headers=self.HEADERS)
        )
        with scraper_for(transport) as scraper:
            scraper.get_soup(URL)
            soup = scraper.get_soup(URL)
        assert soup.select_one("h1").text == "Chapter One"
        assert "if-none-match" not in transport.headers_of(1)
        assert "if-modified-since" not in transport.headers_of(1)

    def test_a_304_is_not_read_as_a_block(self):
        # It is a successful answer through the tier, and reading it as a detection
        # event would write a layer to the profile for a page that is simply current.
        transport = FakeTransport(
            [
                make_response(body=PAGE, url=URL, headers=self.HEADERS),
                make_response(304, "", url=URL),
            ]
        )
        with scraper_for(transport) as scraper:
            scraper.get_soup(URL)
            assert scraper.unchanged(URL) is True
            profile = scraper.knows(URL)
        assert profile.binding is None
        assert profile.consecutive_failures == 0

    def test_a_304_does_not_erase_the_validators_that_produced_it(self):
        transport = FakeTransport(
            [
                make_response(body=PAGE, url=URL, headers=self.HEADERS),
                make_response(304, "", url=URL),
            ]
        )
        with scraper_for(transport) as scraper:
            scraper.get_soup(URL)
            scraper.unchanged(URL)
            stored = scraper.knows(URL).validators_for(URL)
        assert stored["etag"] == 'W/"abc123"'
        assert stored["last_modified"] == "Wed, 21 Oct 2026 07:28:00 GMT"

    def test_an_image_does_not_evict_the_pages(self):
        # The store is bounded per origin and one manga chapter is twenty images. The
        # pages are what a caller revalidates.
        image = {"content-type": "image/jpeg", "etag": 'W/"img"'}
        transport = FakeTransport(
            handler=lambda m, u, k: make_response(
                body=PAGE, url=u, headers=image if "cover" in u else self.HEADERS
            )
        )
        with scraper_for(transport) as scraper:
            scraper.get_soup(URL)
            scraper.get("https://example.com/cover.jpg")
            stored = scraper.knows(URL)
        assert URL in stored.validators
        assert "https://example.com/cover.jpg" not in stored.validators

    def test_validators_survive_the_process(self, tmp_path: Path):
        transport = FakeTransport(
            handler=lambda m, u, k: make_response(body=PAGE, url=u, headers=self.HEADERS)
        )
        with scraper_for(transport, remember=True, data_dir=tmp_path) as scraper:
            scraper.get_soup(URL)
        with scraper_for(transport, remember=True, data_dir=tmp_path) as scraper:
            assert scraper.knows(URL).validators_for(URL)["etag"] == 'W/"abc123"'


class TestABrowserThatWasRefused:
    """What the site told a browser has to reach the caller as it would have from a request.

    A limit came back from a render as the page, or as a selector that never appeared, and from
    a solve as a missing cookie under the layer of the check before it. Each reads as something
    to repair, and the site only wanted to be left alone for a while.
    """

    LIMITED = "<html><title>Too many requests</title><p>Slow down</p></html>"

    class Showing(RenderingSolver):
        def __init__(self, html: str, status: int) -> None:
            super().__init__(html)
            self.status = status

        def render(self, url: str, **kwargs: Any) -> str:
            super().render(url, **kwargs)
            return RenderedPage(self.html, url, status=self.status)

    @pytest.mark.parametrize(
        "body,status,layer",
        [
            (LIMITED, 429, Layer.BEHAVIOURAL),
            ("<p>Error 1020</p>", 403, Layer.IP_REPUTATION),
            ("<html>Forbidden</html>", 403, Layer.WORKERS),
            ("<html>Down</html>", 503, None),
        ],
    )
    def test_a_refusal_is_not_handed_back_as_the_page(
        self, body: str, status: int, layer: Optional[Layer]
    ):
        with scraper_for(FakeTransport(), browser=self.Showing(body, status)) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.render(URL)
        assert caught.value.layer is layer and caught.value.url == URL

    def test_a_login_is_as_final_as_from_a_request(self):
        with scraper_for(FakeTransport(), browser=self.Showing("Sign in", 401)) as scraper:
            with pytest.raises(Impassable) as caught:
                scraper.render(URL)
        assert caught.value.layer is Layer.ACCESS

    @pytest.mark.parametrize("status", [0, 200, 404])
    def test_a_page_that_is_no_refusal_still_comes_back(self, status: int):
        # A missing page is the site's answer, and without a status nothing is known.
        with scraper_for(FakeTransport(), browser=self.Showing("<h1>Hm</h1>", status)) as scraper:
            assert scraper.render(URL).status == status

    def test_what_was_waited_for_counts_for_more_than_the_status(self):
        # Some checks are answered in place, so the page that opens keeps the status they had.
        with scraper_for(FakeTransport(), browser=self.Showing("<h1>Hm</h1>", 403)) as scraper:
            assert scraper.render(URL, wait_for="h1") == "<h1>Hm</h1>"

    def test_a_selector_that_never_came_ends_as_the_refusal(self):
        met = Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited")
        failed = RenderError(f"{URL} did not render after 5s: #toc never appeared", refusal=met)

        class Failing(RenderingSolver):
            def render(self, url: str, **kwargs: Any) -> str:
                raise failed

        with scraper_for(FakeTransport(), browser=Failing()) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.render(URL, wait_for="#toc")
        assert caught.value.layer is Layer.BEHAVIOURAL
        assert caught.value.__cause__ is failed
        # Whoever wrote the selector still reads what became of it, in the log.
        assert "the page did not render after 5s: #toc never" in caught.value.trail
        assert caught.value.detail == "the browser was not given the page: rate limited"

    def test_one_that_was_not_refused_is_still_the_selectors(self):
        failed = RenderError(f"{URL} did not render after 5s: #toc never appeared")

        class Failing(RenderingSolver):
            def render(self, url: str, **kwargs: Any) -> str:
                raise failed

        with scraper_for(FakeTransport(), browser=Failing()) as scraper:
            with pytest.raises(RenderError) as caught:
                scraper.render(URL, wait_for="#toc")
        assert caught.value is failed

    def test_a_limit_slows_the_next_visit_down(self):
        from scraper import PacingPolicy

        pace = PacingPolicy(interval=2.0, floor=1.0, warmup=False, pause_chance=0.0)
        solver = self.Showing(self.LIMITED, 429)
        with scraper_for(FakeTransport(), browser=solver, pacing=pace) as scraper:
            with pytest.raises(Exhausted):
                scraper.render(URL)
            profile = scraper.knows(URL)
        assert profile.interval > 2.0 and profile.binding is Layer.BEHAVIOURAL

    def test_a_block_there_says_nothing_about_a_request(self):
        # Written down, it would send every later page to the browser that was just refused.
        with scraper_for(
            FakeTransport(), browser=self.Showing("<p>Error 1020</p>", 403)
        ) as scraper:
            with pytest.raises(Exhausted):
                scraper.render(URL)
            assert scraper.knows(URL).binding is None

    def test_the_topic_guard_does_not_learn_from_it(self):
        with scraper_for(
            FakeTransport(), browser=self.Showing(self.LIMITED, 429), guard_topic=True
        ) as scraper:
            with pytest.raises(Exhausted):
                scraper.render(URL)
            assert scraper._guards == {}  # noqa: SLF001

    @staticmethod
    def challenged(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
        return make_response(403, CHALLENGE_BODY, url=url, headers={"cf-mitigated": "challenge"})

    class Meeting(RecordingSolver):
        """A browser that is sent to pass the check and is shown something else."""

        def __init__(self, refusal: Optional[Diagnosis], **more: Any) -> None:
            super().__init__()
            self.refusal, self.more = refusal, more

        def solve(self, url: str, **kwargs: Any) -> SolveResult:
            super().solve(url, **kwargs)
            return SolveResult({}, self.user_agent, refusal=self.refusal, **self.more)

    def test_a_limit_met_on_the_way_past_a_check_is_the_answer(self):
        solver = self.Meeting(Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited"))
        exits = TestARefusedBrowserTriesTheNextAddress.exits()
        with scraper_for(
            FakeTransport(handler=self.challenged), browser=solver, exits=exits, max_attempts=3
        ) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.BEHAVIOURAL
        assert "the browser was not given the page: rate limited" in caught.value.detail
        # The address works. Leaving it would throw away the only thing that answers a limit.
        assert {call["proxy"] for call in solver.calls} == {exits[0].url}

    def test_a_blocked_address_still_leaves_the_next_one_a_try(self):
        solver = self.Meeting(Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "a block page"))
        exits = TestARefusedBrowserTriesTheNextAddress.exits()
        with scraper_for(
            FakeTransport(handler=self.challenged), browser=solver, exits=exits
        ) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.MANAGED_CHALLENGE
        assert "was not given the page: a block page" in caught.value.detail
        assert [call["proxy"] for call in solver.calls] == [spec.url for spec in exits]

    def test_the_product_that_wants_a_person_is_on_the_error(self):
        # It was in the words alone, and an application has other advice for a picture than
        # for a click.
        solver = self.Meeting(None, pending=True, wants_person="Visit Blocker")
        with scraper_for(FakeTransport(handler=self.challenged), browser=solver) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.wants_person == "Visit Blocker"

    def test_it_is_there_without_a_browser_too(self):
        body = PERSON_CHECKS["hCaptcha"]
        transport = FakeTransport(handler=lambda m, url, k: make_response(403, body, url=url))
        with scraper_for(transport) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.wants_person == "hCaptcha"

    def test_it_is_not_there_once_the_site_said_something_else(self):
        pages = [(403, PERSON_CHECKS["hCaptcha"]), (429, self.LIMITED)]

        def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            status, body = pages.pop(0) if len(pages) > 1 else pages[0]
            return make_response(status, body, url=url)

        solver = RecordingSolver()
        with scraper_for(FakeTransport(handler=handler), browser=solver, max_attempts=2) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.BEHAVIOURAL and caught.value.wants_person == ""


class TestARenderThatMetACheck:
    """`get()` named the check and went on to the next address. `render()` did neither.

    It said that the content never appeared, so an application advised its reader to look at the
    selector, and it asked from the blocked address however many others there were.
    """

    PAGE = "<html><h1>Chapter One</h1></html>"

    @staticmethod
    def exits() -> List[ExitSpec]:
        return [
            ExitSpec(url=f"http://{name}.test:1", kind=ExitKind.RESIDENTIAL, label=name)
            for name in ("a", "b", "c")
        ]

    class Site(RenderingSolver):
        """Lets a browser in from the last of its addresses only, and shows *shown* before."""

        def __init__(self, shown: Exception, addresses: List[str]) -> None:
            super().__init__()
            self.shown, self.good = shown, addresses[-1]

        def render(self, url: str, **kwargs: Any) -> str:
            super().render(url, **kwargs)
            if kwargs["proxy"] != self.good:
                raise self.shown
            return RenderedPage(TestARenderThatMetACheck.PAGE, url, status=200)

    def check(self, **more: Any) -> RenderError:
        return StillUp(**more).error(URL, 5.0)

    @pytest.mark.parametrize("wait_for", [None, "#toc"])
    def test_it_is_named_as_from_a_request(self, wait_for: Optional[str]):
        solver = self.Site(self.check(layer=Layer.TURNSTILE), ["elsewhere"])
        with scraper_for(FakeTransport(), browser=solver) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.render(URL, wait_for=wait_for, timeout=5.0)
        error = caught.value
        assert (error.layer, error.url, error.browsed) == (Layer.TURNSTILE, URL, True)
        assert "still at the check when its 5s ran out" in error.detail
        assert "for a person" in error.hint and isinstance(error.__cause__, RenderError)

    def test_the_product_that_wants_a_person_is_on_it(self):
        solver = self.Site(self.check(wants_person="hCaptcha"), ["elsewhere"])
        with scraper_for(FakeTransport(), browser=solver) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.render(URL)
        assert caught.value.wants_person == "hCaptcha"

    @pytest.mark.parametrize(
        "met",
        [
            StillUp().error(URL, 5.0),
            RenderError("x", refusal=Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "a block")),
            RenderError("x", refusal=Diagnosis(Action.ESCALATE, Layer.SUPER_BOT_FIGHT, "a bot")),
            PageNotLoaded("not loaded", "net::ERR_PROXY_CONNECTION_FAILED"),
        ],
        ids=["check", "block", "score", "dead proxy"],
    )
    def test_the_next_address_is_asked(self, met: Exception):
        exits = self.exits()
        solver = self.Site(met, [spec.url for spec in exits])
        with scraper_for(FakeTransport(), browser=solver, exits=exits) as scraper:
            assert scraper.render(URL) == self.PAGE
            # The address that was let in is the one the site is asked from now on.
            assert scraper.exits.lease("example.com").spec.url == solver.good
        assert [call["proxy"] for call in solver.calls] == [spec.url for spec in exits]

    def test_a_limit_does_not_cost_the_address(self):
        limit = Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited")
        exits = self.exits()
        solver = self.Site(RenderError("x", refusal=limit), [spec.url for spec in exits])
        with scraper_for(FakeTransport(), browser=solver, exits=exits) as scraper:
            with pytest.raises(Exhausted):
                scraper.render(URL)
        assert len(solver.calls) == 1

    def test_it_says_how_many_addresses_were_tried(self):
        exits = self.exits()
        block = RenderError("x", refusal=Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "a block"))
        solver = self.Site(block, ["elsewhere"])
        with scraper_for(FakeTransport(), browser=solver, exits=exits, max_rotations=1) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.render(URL)
        assert "2 addresses ended the same way" in caught.value.detail and caught.value.trail

    @pytest.mark.parametrize(
        "error", [PageNotLoaded("no such host"), SolverUnavailable("none is installed")]
    )
    def test_what_the_site_has_no_part_in_is_raised_as_it_is(self, error: Exception):
        solver = self.Site(error, ["elsewhere"])
        with scraper_for(FakeTransport(), browser=solver) as scraper:
            with pytest.raises(type(error)) as caught:
                scraper.render(URL)
        assert caught.value is error and error.url == URL  # type: ignore[attr-defined]


class TestWhetherABrowserWasTried:
    """What to advise depends on it, and the layer alone does not say."""

    def test_none_was_without_a_solver(self):
        transport = FakeTransport([make_response(403, CHALLENGE_BODY, url=URL)])
        with scraper_for(transport) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert not caught.value.browsed

    def test_one_was_that_earned_nothing(self):
        solver = TestABrowserThatWasRefused.Meeting(None, pending=True)
        site = FakeTransport(handler=TestABrowserThatWasRefused.challenged)
        with scraper_for(site, browser=solver) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.browsed and "for a person" in caught.value.hint

    def test_one_was_whose_pass_the_site_did_not_take(self):
        site = FakeTransport(handler=TestABrowserThatWasRefused.challenged)
        with scraper_for(site, browser=RecordingSolver(), max_attempts=2) as scraper:
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert caught.value.browsed
