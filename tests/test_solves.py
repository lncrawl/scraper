"""One browser per site for every scraper of a state, and one answer for all that waited."""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest

from scraper import PacingPolicy, Scraper, ScraperConfig, SharedState
from scraper.browser import CallableSolver, SolveError, SolveResult, SolverUnavailable
from scraper.diagnosis import Action, Diagnosis
from scraper.exceptions import Exhausted, TierUnavailable
from scraper.identity import Clearance, Identity
from scraper.layers import Layer
from scraper.solves import MAX_HELD, Solves
from scraper.tiers import DirectTier
from scraper.tiers.clearance import ClearanceTier
from scraper.wire import PageNotLoaded, ProtocolError

from .conftest import CHALLENGE_BODY, FakeTransport, make_response

URL = "https://example.com/novel"
UA = "Mozilla/5.0 Chrome/141.0.0.0"


class SlowSolver:
    """Records who it was started for, and finishes when told to."""

    def __init__(
        self, cookies: Optional[Dict[str, str]] = None, *, interactive: bool = False
    ) -> None:
        self.cookies = {"cf_clearance": "x"} if cookies is None else cookies
        self.urls: List[str] = []
        self.started = threading.Event()
        self.finish = threading.Event()
        self.solver = CallableSolver(self._solve, name="slow")
        self.solver.interactive = interactive

    def _solve(self, url: str, **_: Any) -> SolveResult:
        self.urls.append(url)
        self.started.set()
        assert self.finish.wait(5.0)
        return SolveResult(cookies=self.cookies, user_agent=UA)


def tier_of(slow: SlowSolver, solves: Solves) -> ClearanceTier:
    return ClearanceTier(slow.solver, DirectTier(FakeTransport([make_response()])), solves=solves)


def in_thread(
    tier: ClearanceTier, url: str = URL, exit_id: str = ""
) -> Tuple[threading.Thread, List[Any]]:
    out: List[Any] = []

    def run() -> None:
        try:
            out.append(tier.solve(url, Identity(exit_id=exit_id)))
        except TierUnavailable as error:
            out.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, out


def two_in_turn(first: SlowSolver, second: SlowSolver, **of_second: Any) -> List[Any]:
    """What *second* gets, having asked while the browser of *first* was open."""
    solves = Solves()
    one, _ = in_thread(tier_of(first, solves))
    assert first.started.wait(2.0)
    two, out = in_thread(tier_of(second, solves), **of_second)
    time.sleep(0.1)
    second.finish.set()
    first.finish.set()
    one.join(5.0)
    two.join(5.0)
    return out


class TestOneBrowserForAll:
    def test_a_tier_that_waited_uses_what_the_other_one_earned(self):
        # Found live: three downloads of one site met its check together, and the person who
        # passed it in the first window was due two more.
        first, second = SlowSolver(), SlowSolver()
        clearance, identity = two_in_turn(first, second)[0]
        assert (len(first.urls), second.urls) == (1, [])
        assert clearance.cookies == {"cf_clearance": "x"} and identity.user_agent == UA

    def test_a_tier_that_waited_for_nothing_gets_nothing(self):
        # Somebody closed the window. They would get the next one at once.
        second = SlowSolver()
        out = two_in_turn(SlowSolver({}), second)
        assert isinstance(out[0], TierUnavailable) and second.urls == []

    def test_one_that_asks_later_gets_a_browser_again(self):
        solves, first, second = Solves(), SlowSolver({}), SlowSolver()
        first.finish.set()
        second.finish.set()
        with pytest.raises(TierUnavailable):
            tier_of(first, solves).solve(URL, Identity())
        assert tier_of(second, solves).solve(URL, Identity())[0].cookies
        assert len(second.urls) == 1

    def test_a_person_is_asked_after_a_browser_that_had_nobody(self):
        second = SlowSolver(interactive=True)
        out = two_in_turn(SlowSolver({}), second)
        assert len(second.urls) == 1 and out[0][0].cookies

    @pytest.mark.parametrize("cookies", [{}, {"cf_clearance": "x"}])
    def test_another_address_gets_a_browser_of_its_own(self, cookies):
        second = SlowSolver()
        two_in_turn(SlowSolver(cookies), second, exit_id="other")
        assert len(second.urls) == 1

    def test_another_site_does_not_wait(self):
        solves, first, second = Solves(), SlowSolver(), SlowSolver()
        one, _ = in_thread(tier_of(first, solves))
        assert first.started.wait(2.0)
        second.finish.set()
        two, out = in_thread(tier_of(second, solves), "https://other.example/")
        two.join(2.0)
        try:
            assert out and len(second.urls) == 1
        finally:
            first.finish.set()
            one.join(5.0)

    def test_a_refused_clearance_is_dropped_while_a_browser_is_open(self):
        # It waited for the browser, up to the minutes that a person gets, and no signal
        # ended that wait.
        solves, slow = Solves(), SlowSolver()
        one, _ = in_thread(tier_of(slow, solves))
        assert slow.started.wait(2.0)
        started = time.monotonic()
        solves.forget(Clearance("https://example.com/", {"cf_clearance": "old"}, "t"))
        waited = time.monotonic() - started
        slow.finish.set()
        one.join(5.0)
        assert waited < 1.0

    def test_scrapers_of_one_state_share_it(self, make_config):
        slow = SlowSolver()
        state = SharedState.create(make_config())

        def serve(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
            if "cf_clearance" in str(kwargs):
                return make_response(body="<html><body>chapter</body></html>", url=url)
            headers = {"cf-mitigated": "challenge", "content-type": "text/html"}
            return make_response(403, CHALLENGE_BODY, url=url, headers=headers)

        got: List[int] = []

        def crawl(number: int) -> None:
            config = make_config(browser=slow.solver, transport=FakeTransport(handler=serve))
            with Scraper(config=config, state=state) as one:
                got.append(one.get(f"{URL}/{number}").status_code)

        threads = [threading.Thread(target=crawl, args=(number,)) for number in range(3)]
        for thread in threads:
            thread.start()
        assert slow.started.wait(5.0)
        time.sleep(0.3)
        slow.finish.set()
        for thread in threads:
            thread.join(10.0)
        assert got == [200, 200, 200] and len(slow.urls) == 1


class TestWhatIsHeld:
    def held(self, number: int, **changes: Any) -> Clearance:
        token = Identity().pin(UA).token()
        return Clearance(f"https://{number}.example/", {"c": str(number)}, token, UA, **changes)

    def test_it_is_for_the_identity_that_earned_it(self):
        solves = Solves()
        solves.keep("a", self.held(1))
        assert solves.get("a", Identity()) is not None
        assert solves.get("a", Identity(exit_id="moved")) is None
        assert solves.get("a", Identity(impersonate="firefox")) is None

    def test_a_long_run_does_not_collect_them(self):
        solves = Solves()
        solves.keep("ended", self.held(0, expires_at=time.time() - 1))
        for number in range(MAX_HELD + 5):
            solves.keep(str(number), self.held(number))
        assert len(solves._held) == MAX_HELD
        assert solves.get("0", Identity()) is None
        assert solves.get(str(MAX_HELD + 4), Identity()) is not None


def test_those_that_waited_fail_for_the_same_reason():
    """They were told of a missing cookie, and each went on to the next address with that."""
    met = Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited")

    class Limited(SlowSolver):
        def _solve(self, url: str, **_: Any) -> SolveResult:
            super()._solve(url)
            return SolveResult({}, UA, refusal=met)

    second = SlowSolver()
    error = two_in_turn(Limited(), second)[0]
    assert isinstance(error, TierUnavailable) and second.urls == []
    assert error.refusal is met
    assert error.detail == "the browser was not given the page: rate limited"


class TestABrowserThatBreaks:
    """Five requests that waited at one check started five browsers, one after the other."""

    @staticmethod
    def five(error: SolveError, solves: Optional[Solves] = None) -> Tuple[int, List[Any]]:
        """How many browsers five requests start that arrive together, and what they are told."""
        solves = solves or Solves()
        plain = DirectTier(FakeTransport([make_response()]))
        started: List[str] = []
        ready, out = threading.Barrier(5), []

        def solve(url: str, **_: Any) -> SolveResult:
            started.append(url)
            time.sleep(0.05)
            raise error

        def ask() -> None:
            ready.wait(5.0)
            try:
                ClearanceTier(CallableSolver(solve), plain, solves=solves).solve(URL, Identity())
            except Exception as exc:  # noqa: BLE001 - what they are told is what is tested
                out.append(exc)

        threads = [threading.Thread(target=ask) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        return len(started), out

    def test_one_that_does_not_start_is_not_started_again(self):
        started, out = self.five(SolverUnavailable("no browser is installed"))
        assert started == 1
        assert [type(error) for error in out] == [SolverUnavailable] * 5
        assert {str(error) for error in out} == {"no browser is installed"}
        assert {error.url for error in out} == {URL}

    def test_one_that_breaks_off_is_given_a_second_try(self):
        started, out = self.five(ProtocolError("the browser stopped answering"))
        assert started == 2
        assert len(out) == 5 and all(isinstance(error, SolveError) for error in out)
        assert not any(isinstance(error, SolverUnavailable) for error in out)

    def test_a_page_that_was_not_loaded_stays_that_for_those_that_waited(self):
        # It is what sends a request to the next address.
        _, out = self.five(PageNotLoaded("the page could not be loaded"))
        assert [type(error) for error in out] == [PageNotLoaded] * 5

    @pytest.mark.parametrize("error", [None, SolverUnavailable("none is installed")])
    def test_one_that_was_in_line_for_the_site_is_told_too(self, error: Optional[SolveError]):
        """Found live: of five requests two were out at once, and each of the others that came
        to its turn after the browser had failed started the next one."""
        started: List[str] = []

        def solve(url: str, **_: Any) -> SolveResult:
            started.append(url)
            time.sleep(0.1)
            if error is not None:
                raise error
            return SolveResult(cookies={}, user_agent=UA)

        def check(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
            return make_response(403, CHALLENGE_BODY, url=url)

        config = ScraperConfig(
            transport=FakeTransport(handler=check),
            browser=CallableSolver(solve),
            pacing=PacingPolicy(interval=0.0, floor=0.0, warmup=False),
            max_sessions_per_exit=1,
            remember=False,
        )
        with Scraper(config=config) as scraper:
            threads = [threading.Thread(target=self._ask, args=(scraper,)) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)
            assert len(started) == 1
            # Asked for after it, so the site and the browser get another chance.
            self._ask(scraper)
            assert len(started) == 2

    @staticmethod
    def _ask(scraper: Scraper) -> None:
        with pytest.raises((Exhausted, SolveError)):
            scraper.get(URL)

    def test_whoever_asks_later_gets_a_browser_again(self):
        solves = Solves()
        self.five(SolverUnavailable("the service has no browser free"), solves)
        slow = SlowSolver()
        slow.finish.set()
        assert tier_of(slow, solves).solve(URL, Identity())[0].cookies
