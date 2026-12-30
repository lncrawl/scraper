"""The solver contract, and the parts every solver shares.

This module stopped driving a browser when the driver library went: that is
`scraper.cdp`'s job now, and `tests/test_cdp.py` covers it. What is left here is the
contract — what a `SolveResult` binds to, what the base class refuses to pretend it can
do — and the profile bookkeeping, which is not solver-specific and is how a clean exit
would inherit a burnt one's session if it were wrong.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import pytest

from scraper.browser import (
    CLEARANCE_FALLBACK_TTL,
    BrowserCookie,
    BrowserSolver,
    CallableSolver,
    PageCall,
    Showing,
    SolveError,
    SolveResult,
    StillUp,
    calls_of,
    clearance_only,
    describe_page,
    look_at,
    passes,
    profile_dir_for,
    read_calls,
    showing,
    site_cookies,
    wants_software_gl,
    what_it_held,
)
from scraper.diagnosis import is_still_challenged
from scraper.identity import Identity
from scraper.layers import Layer
from scraper.wire import ProtocolError

from .conftest import (
    ANUBIS_BODY,
    CHALLENGE_BODY,
    PERSON_CHECKS,
    SERVED_WITH_JSD,
    STACKPROTECT_BODY,
    VISIT_BLOCKER_BODY,
)

CLEARED_PAGE = "<!doctype html><html><body><h1>Chapter 12</h1></body></html>"
SHELL = (
    '<!doctype html><html><body><div id="app"></div><script src="/app.js"></script></body></html>'
)


class TestSolveResult:
    def test_a_clearance_cookie_means_the_challenge_cleared(self):
        assert SolveResult(cookies={"cf_clearance": "x"}, user_agent="ua").cleared
        assert SolveResult(cookies={"__cf_bm": "x"}, user_agent="ua").cleared

    def test_no_clearance_cookie_means_it_did_not(self):
        assert not SolveResult(cookies={"session": "x"}, user_agent="ua").cleared
        assert not SolveResult(cookies={}, user_agent="ua").cleared

    def test_an_open_page_counts_whatever_its_cookies_are_called(self):
        assert SolveResult(cookies={"renamed": "x"}, user_agent="ua", passed=True).cleared

    def test_an_open_page_counts_without_any_cookie(self):
        """Found live, on a site behind StackProtect. It lets the address in and sets no cookie
        for it, so a browser that had the page open was reported as having failed."""
        assert SolveResult(cookies={}, user_agent="ua", passed=True).cleared

    def test_the_clearance_is_bound_to_the_browsers_user_agent(self):
        # The browser is the source of truth once it has solved: the cookie is bound to
        # its exact User-Agent, so the identity has to adopt it.
        identity = Identity(impersonate="chrome", exit_id="e1")
        result = SolveResult(cookies={"cf_clearance": "x"}, user_agent="Chrome/141")
        clearance = result.as_clearance("https://example.com/", identity)

        assert not clearance.usable_by(identity), "the pre-solve identity is a different one"
        assert clearance.usable_by(identity.pin("Chrome/141"))

    def test_a_cookie_expiry_is_honoured_when_the_browser_reports_one(self):
        result = SolveResult(cookies={"cf_clearance": "x"}, user_agent="ua", expires_at=1234.0)
        assert result.as_clearance("https://example.com/", Identity()).expires_at == 1234.0

    def test_an_unknown_expiry_falls_back_conservatively(self):
        # Over-estimating means requests go out with a dead cookie, and the resulting
        # challenge reads as a solver failure.
        import time

        clearance = SolveResult(cookies={"cf_clearance": "x"}, user_agent="ua").as_clearance(
            "https://example.com/", Identity()
        )
        assert clearance.expires_at <= time.time() + CLEARANCE_FALLBACK_TTL + 1

    def test_all_the_cookies_travel_not_just_the_clearance(self):
        # The per-session cookie is set alongside it, and dropping it makes the pair
        # incomplete.
        result = SolveResult(cookies={"cf_clearance": "a", "__cf_bm": "b"}, user_agent="ua")
        assert result.as_clearance("https://example.com/", Identity()).cookies == {
            "cf_clearance": "a",
            "__cf_bm": "b",
        }


class TestCallableSolver:
    def test_a_plain_function_satisfies_the_protocol(self):
        seen = {}

        def solve(url: str, *, proxy=None, profile_dir=None, timeout=60.0) -> SolveResult:
            seen.update({"url": url, "proxy": proxy, "timeout": timeout})
            return SolveResult(cookies={"cf_clearance": "x"}, user_agent="ua")

        solver = CallableSolver(solve, name="mine")
        result = solver.solve("https://example.com/", proxy="http://p:1", timeout=5.0)
        assert result.cleared
        assert solver.name == "mine"
        assert seen == {"url": "https://example.com/", "proxy": "http://p:1", "timeout": 5.0}

    def test_the_base_class_is_abstract_in_practice(self):
        with pytest.raises(NotImplementedError):
            BrowserSolver().solve("https://example.com/")

    def test_closing_a_solver_that_holds_nothing_is_fine(self):
        BrowserSolver().close()


class TestProfileDirectories:
    def test_one_directory_per_address(self, tmp_path: Path):
        # Cookie and session age are behavioural signals and they belong to the address
        # that accrued them; sharing a profile is how a clean exit inherits a burnt
        # one's session.
        first = profile_dir_for(tmp_path, "pool#s-aaa")
        second = profile_dir_for(tmp_path, "pool#s-bbb")
        assert first != second
        assert first is not None and first.is_dir()

    def test_the_same_address_reuses_its_directory(self, tmp_path: Path):
        assert profile_dir_for(tmp_path, "e1") == profile_dir_for(tmp_path, "e1")

    def test_an_exit_identifier_cannot_escape_the_root(self, tmp_path: Path):
        # Exit labels come from configuration, and a path separator in one would
        # otherwise write outside the profile root.
        made = profile_dir_for(tmp_path, "../../etc/passwd")
        assert made is not None
        assert made.parent == tmp_path

    def test_no_root_means_no_directory(self):
        assert profile_dir_for(None, "e1") is None

    def test_a_missing_identifier_still_gets_a_home(self, tmp_path: Path):
        made = profile_dir_for(tmp_path, "")
        assert made is not None and made.name == "direct"

    def test_an_error_inside_the_solver_reaches_the_caller(self):
        def explode(url: str, *, proxy=None, profile_dir=None, timeout=60.0) -> SolveResult:
            raise RuntimeError("browser would not start")

        with pytest.raises(RuntimeError, match="would not start"):
            CallableSolver(explode).solve("https://example.com/")


class TestReadingTheInterstitial:
    """The solver waits on `diagnose.is_challenge`, not on a copy of the markers.

    It used to keep its own pattern, and the copy never gained the Turnstile markers —
    so a browser watching a Turnstile page concluded on its first poll that it had
    cleared, harvested no clearance cookie, and the tier reported itself unavailable on
    the one layer it exists for.
    """

    def test_a_challenge_page_reads_as_still_challenged(self):
        assert is_still_challenged(CHALLENGE_BODY)

    def test_a_turnstile_page_does_too(self):
        assert is_still_challenged('<html><div class="cf-turnstile" data-sitekey="x"></div></html>')

    def test_the_injected_detections_script_does_not(self):
        """The `/h/` in the pattern is what separates these two bodies.

        Cloudflare injects a JavaScript-Detections script from
        `challenge-platform/scripts/…` into ordinary pages. Matching the bare path
        means the loop never reports "cleared" and burns the entire timeout on every
        solve, including the successful ones.
        """
        assert not is_still_challenged(SERVED_WITH_JSD)

    def test_a_plain_page_is_not_a_challenge(self):
        assert not is_still_challenged(CLEARED_PAGE)


class TestWhatAPassIsCalled:
    """For a window that nobody watches and a jar with a login in it, a name is all there is."""

    @pytest.mark.parametrize(
        "names,expected",
        [
            ({"cf_clearance", "__cf_bm"}, {"cf_clearance"}),
            ({"techaro.lol-anubis-auth"}, {"techaro.lol-anubis-auth"}),
            # As two sites had it on 28 December 2026: one renamed, one with a suffix.
            ({"anp-anubis-auth", "anp-anubis-cookie-verification"}, {"anp-anubis-auth"}),
            ({"techaro.lol-anubis-auth-347ddb4a"}, {"techaro.lol-anubis-auth-347ddb4a"}),
            # Nothing of the old name is left, but the cookie of the check has the same prefix.
            ({"shop-auth", "shop-cookie-verification"}, {"shop-auth"}),
            ({"shop-auth-0a1b2c3d", "shop-cookie-verification-0a1b2c3d"}, {"shop-auth-0a1b2c3d"}),
        ],
    )
    def test_cloudflare_and_anubis_are_known(self, names: Set[str], expected: Set[str]):
        assert passes(names) == expected

    @pytest.mark.parametrize(
        "names",
        [
            set(),
            # These come with the check page itself, to everybody.
            {"anp-anubis-cookie-verification"},
            {"techaro.lol-anubis-cookie-verification-347ddb4a"},
            {"__cf_bm"},
            # More likely a login than anything else.
            {"site-auth"},
            {"site-auth", "shop-cookie-verification"},
            # Set with a refusal as well as with a pass.
            {"datadome"},
            {"__ddg8_", "__ddg9_", "__ddg10_"},
        ],
    )
    def test_nothing_else_is_taken_for_one(self, names: Set[str]):
        assert passes(names) == set()

    def test_what_leaves_the_jar_is_the_pass_and_no_login(self):
        jar = {"anp-anubis-auth": "ok", "anp-anubis-cookie-verification": "id", "token": "secret"}
        assert clearance_only(jar) == {"anp-anubis-auth": "ok"}
        assert clearance_only({"anp-anubis-cookie-verification": "id", "token": "secret"}) == {}


class TestWhoDecidesHowWebGLIsDrawn:
    @pytest.mark.parametrize(
        "asked,extra,platform,expected",
        [
            (None, [], "linux", None),
            (None, ["--lang=es"], "linux", None),
            (None, [], "win32", False),
            (None, [], "darwin", False),
            (None, ["--use-angle=vulkan"], "linux", False),
            (None, ["--disable-gpu"], "linux", False),
            (True, [], "win32", True),
            (True, ["--use-gl=egl"], "linux", True),
            (False, [], "linux", False),
        ],
    )
    def test_the_caller_first_then_their_flags_then_a_look_on_linux(
        self, asked: Optional[bool], extra: List[str], platform: str, expected: Optional[bool]
    ):
        assert wants_software_gl(asked, extra, platform) is expected


class Page:
    """A browser that is on one page."""

    def __init__(
        self,
        html: Optional[str],
        cookies: Dict[str, str],
        status: int = 200,
        at: str = "https://site.test/",
    ) -> None:
        self.html, self.jar, self.code, self.at = html, cookies, status, at

    def content(self) -> Optional[str]:
        return self.html

    def status(self) -> int:
        return self.code

    def location(self) -> str:
        return self.at

    def cookies(self, url: str) -> Tuple[Dict[str, str], float]:
        return dict(self.jar), 0.0


# Saved from a site on 28 December 2026, shortened. It came with a 403.
DDOS_GUARD_REFUSAL = (
    '<html><head><title>DDoS-Guard</title><link rel="stylesheet" '
    'href="/.well-known/ddos-guard/geoblocked.css"></head><body data-ddg-origin="true">'
    '<h1 id="ddg-l10n-title">site.test is not available</h1><p id="ddg-l10n-description">It looks '
    "like the website owner has restricted access from your current network</p></body></html>"
)


class TestLookingAtThePage:
    """Whether a browser got through, told by the page and not by the name of a cookie."""

    URL = "https://site.test/novel"

    def test_the_sites_own_page_is_a_pass(self):
        seen = look_at(Page(CLEARED_PAGE, {"whatever": "x"}), self.URL)
        assert seen.passed and not seen.pending
        assert seen.cookies == {"whatever": "x"}

    def test_the_check_page_of_anubis_is_not(self):
        seen = look_at(Page(ANUBIS_BODY, {"anp-anubis-cookie-verification": "x"}), self.URL)
        assert seen.pending and not seen.passed

    def test_the_check_page_of_stackprotect_is_not(self):
        # It comes with a 401. Read as a login there was nothing to wait for, and the browser was
        # closed on its first look, some seconds before the check would have been through.
        jar = {"__Host-stackprotect_state": "x"}
        seen = look_at(Page(STACKPROTECT_BODY, jar, status=401), self.URL)
        assert seen.pending and not seen.passed

    def test_a_login_is_no_check_to_wait_for(self):
        seen = look_at(Page("<form>Sign in</form>", {"sid": "x"}, status=401), self.URL)
        assert not seen.pending and not seen.passed

    def test_a_pass_that_is_no_longer_accepted_is_not(self):
        # It stays in the profile for its seven days, whatever the site thinks of it.
        assert look_at(Page(ANUBIS_BODY, {"anp-anubis-auth": "old"}), self.URL).cookies == {}

    def test_a_refusal_is_no_check_and_no_pass_either(self):
        """Found live. DDoS-Guard turned a browser away for its country, and set three cookies
        with that. The check being gone is not enough, or this would have counted."""
        jar = {"__ddg8_": "a", "__ddg9_": "b", "__ddg10_": "c"}
        seen = look_at(Page(DDOS_GUARD_REFUSAL, jar, status=403), self.URL)
        assert not seen.passed
        assert not seen.pending, "there is nothing on it to wait for"
        assert not SolveResult(seen.cookies, "ua", passed=seen.passed).cleared

    def test_a_captcha_of_another_product_is_waited_for(self):
        # DataDome sets its one cookie with the captcha as well. Its page names the product
        # nowhere, so without the cookie it would read as a plain refusal.
        page = "<html><script>var dd={'host':'geo.captcha-delivery.com'}</script></html>"
        seen = look_at(Page(page, {"datadome": "x"}, status=403), self.URL)
        assert seen.pending and not seen.passed

    def test_a_check_that_wants_a_person_says_whose_it_is(self):
        seen = look_at(Page(VISIT_BLOCKER_BODY, {"PHPSESSID": "x"}, status=503), self.URL)
        assert seen.pending and seen.wants_person == "Visit Blocker"
        assert seen.cookies == {}, "what came with the check is no pass"
        seen = look_at(Page(CHALLENGE_BODY, {}, status=403), self.URL)
        assert seen.pending and seen.wants_person == ""

    def test_a_check_at_the_end_of_a_long_page_is_waited_for(self):
        """Found live. A site's own look made Cloudflare's challenge page 313 KB, with the check
        in its last 4 KB. It read as a refusal, so the solve ended and its box was never ticked."""
        page = (
            "<html><head><style>" + "A" * 300_000 + "</style></head><body>"
            "<script>window._cf_chl_opt={cvId:'3'}</script></body></html>"
        )
        seen = look_at(Page(page, {"cf_clearance": "old"}, status=403), self.URL)
        assert seen.pending and not seen.passed
        assert seen.cookies == {}, "a pass that was not accepted is not one to keep"

    def test_a_page_that_is_still_arriving_says_nothing(self):
        """Found live. A site that was not satisfied with a browser stored `cf_clearance` each
        time its box was pressed, and loaded its check again two seconds later. For the half
        second in which that page was being read, nothing on it said check yet. A look just
        then ended the solve as passed, with the names of these two cookies."""
        jar = {"cf_clearance": "x", "cf_chl_rc_ni": "1"}
        seen = look_at(Page(None, jar, status=403), self.URL)
        assert seen.pending and not seen.passed
        assert seen.cookies == {}, "what the site will not take is not kept"
        assert not SolveResult(seen.cookies, "ua", passed=seen.passed).cleared

    def test_a_page_that_is_missing_is_still_the_sites_own(self):
        assert look_at(Page("<html>No such novel</html>", {"a": "x"}, status=404), self.URL).passed

    @pytest.mark.parametrize(
        "page",
        [
            Page(CLEARED_PAGE, {"a": "x"}, status=0),
            Page("", {"a": "x"}),
            Page(CLEARED_PAGE, {"a": "x"}, at="https://elsewhere.test/"),
        ],
        ids=["no status", "nothing read", "another site"],
    )
    def test_when_in_doubt_the_names_decide(self, page: Page):
        assert not look_at(page, self.URL).passed


def test_solve_errors_are_distinguishable():
    assert issubclass(SolveError, Exception)


def test_a_per_origin_exit_id_still_shares_one_browser_profile(tmp_path):
    """`exit_id` became `direct#<origin>` so gates and clearances are per origin.

    A Chrome profile is tens of megabytes, so following that key would leave one per
    site — twenty gigabytes for a consumer with a few hundred sources.
    """
    from scraper.browser import profile_dir_for

    a = profile_dir_for(tmp_path, "direct#a.example")
    b = profile_dir_for(tmp_path, "direct#b.example")
    assert a == b == tmp_path / "direct"
    # A real address still gets its own: a clean exit must not inherit a burnt one's
    # accumulated session.
    assert profile_dir_for(tmp_path, "res.test#s-1") != a


class TestWhatThePageAskedFor:
    """The answer to `PAGE_CALLS` is written by the page, so it is read as a stranger's."""

    def test_calls_come_back_in_the_order_they_were_made(self):
        raw = json.dumps(
            [["https://a.test/api/2", "fetch", 200], ["https://a.test/api/1", "xmlhttprequest", 0]]
        )
        assert read_calls(raw) == (
            PageCall("https://a.test/api/2", "fetch", 200),
            PageCall("https://a.test/api/1", "xmlhttprequest", 0),
        )

    def test_a_page_that_polls_lists_its_call_once(self):
        raw = json.dumps([["https://a.test/api/new", "fetch", 200]] * 40)
        assert read_calls(raw) == (PageCall("https://a.test/api/new", "fetch", 200),)

    def test_only_an_address_that_can_be_fetched_is_a_call(self):
        # `blob:` and `data:` are the page talking to itself, and name no endpoint.
        raw = json.dumps(
            [
                ["blob:https://a.test/1f0c", "fetch", 200],
                ["data:application/json,{}", "fetch", 200],
                ["https://a.test/" + "x" * 5000, "fetch", 200],
                ["https://a.test/api", "fetch", 200],
            ]
        )
        assert [call.url for call in read_calls(raw)] == ["https://a.test/api"]

    @pytest.mark.parametrize(
        "raw",
        [None, 200, "", "not json", "{}", '[["https://a.test/", "fetch"]]', "[[1, 2, 3]]"],
    )
    def test_an_answer_of_another_shape_is_no_calls_and_no_error(self, raw: object):
        assert read_calls(raw) == ()

    def test_a_page_cannot_make_the_list_endless(self):
        raw = json.dumps([[f"https://a.test/{n}", "fetch", 200] for n in range(5000)])
        assert len(read_calls(raw)) == 250


class TestWhatThePageHeld:
    """The sentence that ends a `RenderError`, from the answer to `PAGE_OUTLINE`."""

    def test_it_names_where_the_text_is(self):
        raw = json.dumps(
            {
                "title": "Novel",
                "text": 9538,
                "parts": [["main.content", 9120, 1, 3], ["li.chapter-item", 300, 50, 0]],
            }
        )
        assert describe_page(raw) == (
            "The page was titled 'Novel' and held 9538 characters of text, the most in: "
            "main.content (9120 characters, 3 children); li.chapter-item x50 (300 characters)"
        )

    def test_an_empty_page_is_said_to_be_empty(self):
        # The other answer a wrong selector has: the script never ran, or was refused.
        assert describe_page('{"title": "", "text": 0, "parts": []}') == "The page held no text"

    def test_what_the_page_wrote_stays_on_one_line(self):
        # A title goes into a message that is logged and shown. It is the page's to choose.
        raw = json.dumps({"title": "a\r\n\x1b[31mb" + "c" * 200, "text": 5, "parts": []})
        said = describe_page(raw)
        assert "\n" not in said and "\x1b" not in said
        assert len(said) < 140

    @pytest.mark.parametrize("raw", [None, 7, "", "not json", "[]"])
    def test_no_answer_adds_nothing(self, raw: object):
        assert describe_page(raw) == ""

    @pytest.mark.parametrize("parts", [7, "abc", {"a": 1}, [[1, 2]], [["div.a", "x", 1, 0]]])
    def test_parts_of_another_shape_are_left_out_and_nothing_fails(self, parts: object):
        # The page can replace `JSON` and `Map`, so the answer is not ours to trust. An
        # error here would be raised in place of the one that says the selector was wrong.
        raw = json.dumps({"title": "", "text": 12, "parts": parts})
        assert describe_page(raw) == "The page held 12 characters of text"


class TestABrowserThatCannotSay:
    """Both are asked of a browser that has done its work. A fault there costs neither."""

    class Broken:
        def evaluate(self, expression: str, *, timeout: float = 30.0) -> object:
            raise ProtocolError("the browser connection is closed")

    def test_a_fault_while_asking_for_the_calls_does_not_lose_the_page(self):
        # The page is in hand by then, and it is what was asked for.
        assert calls_of(self.Broken()) == ()

    def test_a_fault_while_describing_the_page_leaves_the_error_as_it_was(self):
        # Raised from here, it would stand in for the one that says the selector was wrong.
        assert what_it_held(self.Broken()) == ""

    def test_a_description_follows_the_reason_as_a_sentence(self):
        class Page:
            def evaluate(self, expression: str, *, timeout: float = 30.0) -> object:
                return '{"title": "", "text": 0, "parts": []}'

        assert what_it_held(Page()) == ". The page held no text"


class TestProfilesDoNotAccumulate:
    """A proxied exit id carries a session key, so every rotation that reaches a solve
    leaves another tens-of-megabytes profile behind, and nothing used to remove one.
    """

    def _aged(self, path, seconds):
        import os
        import time

        stamp = time.time() - seconds
        os.utime(path, (stamp, stamp))

    def test_the_oldest_profiles_are_removed_beyond_the_cap(self, tmp_path):
        from scraper.browser import MAX_PROFILES, profile_dir_for

        for n in range(MAX_PROFILES + 5):
            made = profile_dir_for(tmp_path, f"res.test#s-{n}")
            assert made is not None
            self._aged(made, 3600 + (MAX_PROFILES + 5 - n))

        kept = profile_dir_for(tmp_path, "res.test#s-new")
        alive = sorted(item.name for item in tmp_path.iterdir() if item.is_dir())
        assert len(alive) <= MAX_PROFILES + 1
        assert kept is not None and kept.name in alive

    def test_a_recently_used_profile_survives_the_cap(self, tmp_path):
        # Two scrapers may share a data dir, and each solver only serialises against
        # itself, so a directory another process has a browser in must not be deleted.
        from scraper.browser import MAX_PROFILES, prune_profiles

        for n in range(MAX_PROFILES + 4):
            (tmp_path / f"res.test_s-{n}").mkdir()
        assert prune_profiles(tmp_path) == 0
        assert len(list(tmp_path.iterdir())) == MAX_PROFILES + 4

    def test_nothing_is_removed_under_the_cap(self, tmp_path):
        from scraper.browser import prune_profiles

        for n in range(3):
            made = tmp_path / f"res.test_s-{n}"
            made.mkdir()
            self._aged(made, 99999)
        assert prune_profiles(tmp_path) == 0


class TestBrowserSlots:
    """Concurrency limits on launching a browser.

    A per-instance lock only protects one solver object. Nothing stops a caller building
    one per thread — a scraper is documented as thread-safe, so parallel callers are
    expected — and each instance then launches its own browser. Past what the platform
    allows, Firefox refuses `session.new` and Chrome exits at once; both reach the caller
    as "the browser exited immediately", which reads as the site refusing the request
    rather than as a local limit. Findings built on that are wrong in the confident
    direction, which is why this is bounded rather than left to the caller.
    """

    @staticmethod
    def _run(engine, hold, results, tag):
        import time

        from scraper.browser import browser_slot

        with browser_slot(engine):
            results.append(("enter", engine, tag))
            time.sleep(hold)
            results.append(("exit", engine, tag))

    def test_two_solves_on_one_engine_do_not_overlap(self):
        import threading

        results = []
        threads = [
            threading.Thread(target=self._run, args=("firefox", 0.05, results, n)) for n in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # Strict alternation: enter, exit, enter, exit.
        assert [step for step, _, _ in results] == ["enter", "exit", "enter", "exit"]

    def test_different_engines_run_at_the_same_time(self):
        import threading

        # Firefox's session cap says nothing about Chrome, so queueing one behind the
        # other would halve throughput for no reason.
        results = []
        threads = [
            threading.Thread(target=self._run, args=(engine, 0.05, results, 0))
            for engine in ("firefox", "chromium")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert [step for step, _, _ in results] == ["enter", "enter", "exit", "exit"]

    def test_the_limit_can_be_raised_for_one_engine(self):
        import threading

        from scraper.browser import set_browser_slots

        try:
            set_browser_slots(2, "firefox")
            results = []
            threads = [
                threading.Thread(target=self._run, args=("firefox", 0.05, results, n))
                for n in range(2)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert [step for step, _, _ in results] == ["enter", "enter", "exit", "exit"]
        finally:
            set_browser_slots(1)

    def test_a_slot_count_below_one_is_refused(self):
        from scraper.browser import set_browser_slots

        with pytest.raises(ValueError):
            set_browser_slots(0)

    def test_waiting_too_long_is_a_tier_problem_not_a_site_problem(self):
        import threading

        from scraper.browser import browser_slot
        from scraper.exceptions import TierUnavailable

        held = threading.Event()
        release = threading.Event()

        def hold():
            with browser_slot("firefox"):
                held.set()
                release.wait(2.0)

        keeper = threading.Thread(target=hold)
        keeper.start()
        held.wait(2.0)
        try:
            # Reported as the tier being busy; a caller must not read this as the origin
            # blocking us, which is exactly the confusion the limit exists to prevent.
            with pytest.raises(TierUnavailable):
                with browser_slot("firefox", timeout=0.05):
                    pass
        finally:
            release.set()
            keeper.join()

    def test_a_cancelled_caller_leaves_the_queue_for_a_browser(self):
        """Found live: a cancelled search of every source kept all five workers of an
        application for minutes. One had the browser. The other four were waiting for it,
        and each then opened a window of its own for a job that was long gone."""
        import threading
        import time

        from scraper.browser import browser_slot
        from scraper.exceptions import Aborted

        cancelled = threading.Event()
        outcome = []

        def wait_for_a_turn():
            try:
                with browser_slot("firefox", signal=cancelled):
                    outcome.append("launched")
            except Aborted:
                outcome.append("aborted")

        with browser_slot("firefox"):
            waiter = threading.Thread(target=wait_for_a_turn)
            waiter.start()
            time.sleep(0.05)
            assert outcome == [], "it queues for as long as nobody cancels it"
            cancelled.set()
            waiter.join(2.0)
            assert outcome == ["aborted"], "it must not take the other solve to end"

        # And the place in the queue is given back, or the next solve waits for ever.
        with browser_slot("firefox", timeout=0.05):
            pass

    def test_a_signal_does_not_replace_the_timeout(self):
        import threading

        from scraper.browser import browser_slot
        from scraper.exceptions import TierUnavailable

        with browser_slot("firefox"):
            with pytest.raises(TierUnavailable):
                with browser_slot("firefox", timeout=0.05, signal=threading.Event()):
                    pass

    def test_the_bundled_solvers_name_the_browser_they_drive(self):
        from scraper.bidi import BidiSolver
        from scraper.cdp import CdpSolver

        assert BidiSolver.engine == "firefox"
        assert CdpSolver.engine == "chromium"
        assert BidiSolver.engine != CdpSolver.engine


class TestRaisingTheWindow:
    """Surfacing a headed browser, so an interactive solve is actually seen.

    Observed during an interactive solve on macOS: Firefox ran with no `-headless` flag
    and the solver reported `interactive: True`, but the window opened behind everything
    and stayed there. A browser launched from a background process gets a dock icon
    without focus, so the person who is supposed to click never learns there is anything
    to click, and the solve spends its whole budget waiting.
    """

    def test_nothing_happens_off_macos(self, monkeypatch):
        import scraper.browser as browser_mod

        calls = []
        monkeypatch.setattr(browser_mod.sys, "platform", "linux")
        monkeypatch.setattr(browser_mod.subprocess, "run", lambda *a, **k: calls.append(a))
        browser_mod.raise_window("/usr/bin/firefox")
        assert calls == []

    def test_the_app_name_comes_from_the_bundle(self, monkeypatch):
        import scraper.browser as browser_mod

        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(browser_mod.sys, "platform", "darwin")
        monkeypatch.setattr(browser_mod.subprocess, "run", fake_run)
        browser_mod.raise_window("/Applications/Firefox.app/Contents/MacOS/firefox")
        assert 'tell application "Firefox" to activate' in seen["argv"][-1]

    def test_a_path_with_no_bundle_is_left_alone(self, monkeypatch):
        import scraper.browser as browser_mod

        calls = []
        monkeypatch.setattr(browser_mod.sys, "platform", "darwin")
        monkeypatch.setattr(browser_mod.subprocess, "run", lambda *a, **k: calls.append(a))
        browser_mod.raise_window("/opt/homebrew/bin/firefox")
        assert calls == []

    def test_failing_to_raise_never_fails_the_solve(self, monkeypatch):
        import scraper.browser as browser_mod

        def boom(*args, **kwargs):
            raise OSError("no osascript here")

        monkeypatch.setattr(browser_mod.sys, "platform", "darwin")
        monkeypatch.setattr(browser_mod.subprocess, "run", boom)
        # Must not propagate: a cosmetic failure cannot be allowed to lose a clearance.
        browser_mod.raise_window("/Applications/Firefox.app/Contents/MacOS/firefox")


class TestRaiseWindowIsPortable:
    """`raise_window` ships to Windows, Linux and macOS, and must be inert on two of them.

    The implementation shells out to `osascript`, which exists nowhere but macOS. A guard
    that let it run elsewhere would put a missing-binary failure directly in the solve
    path, so the platform check is pinned here rather than trusted.
    """

    @pytest.mark.parametrize("platform", ["win32", "linux", "cygwin", "freebsd7"])
    def test_no_process_is_spawned_off_macos(self, platform, monkeypatch):
        import scraper.browser as browser_mod

        spawned = []
        monkeypatch.setattr(browser_mod.sys, "platform", platform)
        monkeypatch.setattr(browser_mod.subprocess, "run", lambda *a, **k: spawned.append(a))
        for path in (
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            "/usr/bin/firefox",
            "/snap/firefox/current/usr/lib/firefox/firefox",
        ):
            browser_mod.raise_window(path)
        assert spawned == []

    def test_a_chrome_bundle_is_named_correctly(self, monkeypatch):
        import scraper.browser as browser_mod

        seen = []

        def fake_run(argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(browser_mod.sys, "platform", "darwin")
        monkeypatch.setattr(browser_mod.subprocess, "run", fake_run)
        browser_mod.raise_window("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        assert 'tell application "Google Chrome" to activate' in seen[0][-1]

    def test_a_homebrew_style_macos_path_is_skipped(self, monkeypatch):
        import scraper.browser as browser_mod

        # No .app bundle to name, and guessing one would activate the wrong thing.
        spawned = []
        monkeypatch.setattr(browser_mod.sys, "platform", "darwin")
        monkeypatch.setattr(browser_mod.subprocess, "run", lambda *a, **k: spawned.append(a))
        browser_mod.raise_window("/opt/homebrew/bin/chromium")
        assert spawned == []


class TestRaiseWindowPerPlatform:
    """Each desktop is raised the way it allows, and none of it may reach another.

    The previous version handled macOS only, which left the other two desktops with the
    same invisible-window failure: a browser launched from a background process gets a
    taskbar entry without focus, and an interactive solve then waits out its whole budget
    on a person who was never shown a window.

    Windows and Linux cannot be exercised from here, so what is pinned instead is that the
    right mechanism is chosen, no other one is touched, and every failure path stays
    silent — a cosmetic step must never cost a clearance.
    """

    def test_windows_focuses_the_first_visible_window_of_the_process(self, monkeypatch):
        import scraper.browser as browser_mod

        monkeypatch.setattr(browser_mod.sys, "platform", "win32")
        # Nothing may shell out: Windows is driven through ctypes precisely so that no
        # external tool becomes a dependency.
        monkeypatch.setattr(
            browser_mod.subprocess, "run", lambda *a, **k: pytest.fail("spawned a process")
        )
        calls = []
        monkeypatch.setattr(browser_mod, "_raise_windows", lambda pid: calls.append(pid) or True)
        browser_mod.raise_window("C:\\firefox.exe", 4321)
        assert calls == [4321]

    def test_linux_asks_the_window_manager_and_only_if_a_tool_exists(self, monkeypatch):
        import scraper.browser as browser_mod

        monkeypatch.setattr(browser_mod.sys, "platform", "linux")
        monkeypatch.setattr(browser_mod.shutil, "which", lambda name: None)
        monkeypatch.setattr(
            browser_mod.subprocess, "run", lambda *a, **k: pytest.fail("ran a missing tool")
        )
        # No wmctrl, no xdotool: there is no portable way to raise a window, and inventing
        # one would be worse than doing nothing.
        browser_mod.raise_window("/usr/bin/firefox", 99)

    def test_linux_prefers_wmctrl_when_it_is_installed(self, monkeypatch):
        import scraper.browser as browser_mod

        argv_seen = []

        def fake_run(argv, **kwargs):
            argv_seen.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(browser_mod.sys, "platform", "linux")
        monkeypatch.setattr(browser_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(browser_mod.subprocess, "run", fake_run)
        browser_mod.raise_window("/usr/bin/firefox", 4321)
        assert argv_seen[0][0] == "wmctrl"
        assert "4321" in argv_seen[0]

    def test_linux_falls_back_to_xdotool(self, monkeypatch):
        import scraper.browser as browser_mod

        argv_seen = []

        def fake_run(argv, **kwargs):
            argv_seen.append(argv)
            # wmctrl present but unable to match the window: xdotool still worth a try.
            return subprocess.CompletedProcess(argv, 0 if argv[0] == "xdotool" else 1)

        monkeypatch.setattr(browser_mod.sys, "platform", "linux")
        monkeypatch.setattr(browser_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(browser_mod.subprocess, "run", fake_run)
        browser_mod.raise_window("/usr/bin/firefox", 4321)
        assert [argv[0] for argv in argv_seen] == ["wmctrl", "xdotool"]

    def test_no_pid_means_nothing_is_attempted_off_macos(self, monkeypatch):
        import scraper.browser as browser_mod

        for platform in ("win32", "linux"):
            monkeypatch.setattr(browser_mod.sys, "platform", platform)
            monkeypatch.setattr(
                browser_mod.shutil, "which", lambda name: pytest.fail("looked for a tool")
            )
            monkeypatch.setattr(
                browser_mod.subprocess, "run", lambda *a, **k: pytest.fail("spawned")
            )
            browser_mod.raise_window("/usr/bin/firefox", None)

    def test_a_windows_failure_is_swallowed(self, monkeypatch):
        import scraper.browser as browser_mod

        # ctypes is absent or the API refuses; the solve must carry on regardless.
        monkeypatch.setattr(browser_mod.sys, "platform", "win32")
        assert browser_mod._raise_windows(1234) is False


class TestSiteCookies:
    """A profile holds every site it has visited, and a jar holds one cookie of a name."""

    @staticmethod
    def cookie(domain: str, value: str = "x", expires: float = 0.0) -> BrowserCookie:
        return BrowserCookie(domain, "cf_clearance", value, expires)

    def test_only_what_the_browser_would_send_there(self):
        jar, _ = site_cookies(
            [self.cookie(".site.test", "ours"), self.cookie(".notsite.test", "theirs")],
            ["www.site.test"],
        )
        assert jar == {"cf_clearance": "ours"}

    def test_the_narrowest_domain_wins_whatever_the_order(self):
        both = [self.cookie("a.site.test", "narrow"), self.cookie(".site.test", "wide")]
        for cookies in (both, both[::-1]):
            assert site_cookies(cookies, ["a.site.test"])[0] == {"cf_clearance": "narrow"}

    def test_a_site_that_moved_hands_over_the_new_address_too(self):
        jar, _ = site_cookies([self.cookie(".new.test")], ["old.test", "new.test"])
        assert jar == {"cf_clearance": "x"}

    def test_a_pass_of_anubis_lasts_as_long_as_its_own_cookie(self):
        # A week, where the cookie of the check page is gone after half an hour. Without its
        # name the lifetime was unknown, and the browser was started again every 15 minutes.
        soon, later = time.time() + 1800, time.time() + 604800
        cookies = [
            BrowserCookie("site.test", "anp-anubis-cookie-verification", "x", soon),
            BrowserCookie("site.test", "anp-anubis-auth", "x", later),
        ]
        assert site_cookies(cookies, ["site.test"])[1] == later

    def test_another_sites_expiry_does_not_shorten_the_clearance(self):
        soon, later = time.time() + 60, time.time() + 3600
        cookies = [self.cookie(".site.test", expires=later), self.cookie(".b.test", expires=soon)]
        assert site_cookies(cookies, ["site.test"])[1] == later


class TestBrowserModes:
    """The three ways a solver may put a browser on screen.

    `headless` is a floor rather than a preference: it forbids a window, which also
    forbids asking a person, and that is what makes it correct for a server or container
    where a window would open into a display nobody is attached to. `headed` shows one
    every time. `auto` starts hidden and shows one only after the unattended attempt
    fails — worth doing because a corrected headless browser clears everything a headed
    one does, so a window up front spends attention to buy nothing.
    """

    def test_the_boolean_still_works_and_headless_means_no_window(self):
        from scraper.browser import resolve_mode

        assert resolve_mode(None, True) == "headless"

    def test_the_old_headed_boolean_now_means_auto(self):
        from scraper.browser import resolve_mode

        # Same capability as before — a person can still be asked — without paying for a
        # window on the solves that never needed one.
        assert resolve_mode(None, False) == "auto"

    def test_an_explicit_mode_wins_over_the_boolean(self):
        from scraper.browser import resolve_mode

        assert resolve_mode("headed", True) == "headed"
        assert resolve_mode("headless", False) == "headless"

    def test_an_unknown_mode_is_refused(self):
        from scraper.browser import resolve_mode

        with pytest.raises(ValueError):
            resolve_mode("visible", False)

    @pytest.mark.parametrize(
        "mode,interactive",
        [("headless", False), ("headed", True), ("auto", True)],
    )
    def test_only_a_showable_mode_is_interactive(self, mode, interactive, monkeypatch):
        import scraper.bidi as bidi_mod
        from scraper.bidi import BidiSolver

        # The solver imported the name, so patching `scraper.browser` reaches nothing.
        monkeypatch.setattr(bidi_mod, "has_display", lambda: True)
        assert BidiSolver(executable="/x", mode=mode).interactive is interactive

    @pytest.mark.parametrize("engine", ["bidi", "cdp"])
    @pytest.mark.parametrize("person_after", [None, 0.0])
    def test_a_check_that_wants_a_person_is_not_waited_out(
        self, engine, person_after, monkeypatch, tmp_path
    ):
        # The time a hidden browser spends on it is taken from whoever is to answer. Where
        # nobody can be asked there is nobody to save it for, and it gets what it was given.
        import scraper

        module = getattr(scraper, engine)
        page = Page(PERSON_CHECKS["DataDome"], {"datadome": "x"}, status=403)
        looks = []

        class Browser:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return None

            def attach(self):
                return None

            def navigate(self, *_, **__):
                return None

            def user_agent(self):
                return "UA"

            def content(self):
                looks.append(1)
                return page.content()

            status, location, cookies = page.status, page.location, page.cookies

        solver = (module.BidiSolver if engine == "bidi" else module.CdpSolver)(
            executable="/x", settle=0.0
        )
        monkeypatch.setattr(solver, "_browser", lambda *a, **k: Browser())
        hidden = {"headless": True} if engine == "bidi" else {}
        result = solver._attempt(  # noqa: SLF001
            "https://site.test/novel",
            None,
            tmp_path,
            timeout=0.2,
            person_after=person_after,
            **hidden,
        )
        assert result.pending and result.wants_person == "DataDome"
        assert (len(looks) == 1) is (person_after is not None)

    @pytest.mark.parametrize("engine", ["bidi", "cdp"])
    def test_a_long_budget_goes_to_the_person_and_not_to_the_hidden_attempt(
        self, engine, monkeypatch
    ):
        # Five minutes used to mean two of them hidden, with nothing on screen, before the
        # window that was going to be needed all along.
        import scraper
        from scraper.browser import SolveResult

        module = getattr(scraper, engine)
        monkeypatch.setattr(module, "has_display", lambda: True)
        solver = (module.BidiSolver if engine == "bidi" else module.CdpSolver)(
            executable="/x", mode="auto"
        )
        attempts = []

        def attempt(*_args, timeout, headless=True, show=False, person_after=None, signal=None):
            attempts.append((headless, timeout))
            return SolveResult(cookies={} if headless else {"cf_clearance": "x"}, user_agent="UA")

        monkeypatch.setattr(solver, "_attempt", attempt)
        if engine == "cdp":
            monkeypatch.setattr(
                solver, "_ask_person", lambda *args, **k: attempt(*args, headless=False, **k)
            )
        assert solver.solve("https://site.test/", timeout=300.0).cleared
        assert [headless for headless, _ in attempts] == [True, False]
        assert attempts[0][1] == 45.0
        assert attempts[1][1] > 250.0

    def test_a_short_budget_is_still_shared(self):
        from scraper.browser import unattended_budget

        assert unattended_budget(50.0) == 20.0
        assert unattended_budget(0.5) == 1.0

    def test_no_display_means_no_window_whatever_the_mode(self, monkeypatch):
        import scraper.bidi as bidi_mod
        from scraper.bidi import BidiSolver

        # A container has no desktop, so escalating would trade a fast honest failure for
        # a slow one and still show nobody anything.
        monkeypatch.setattr(bidi_mod, "has_display", lambda: False)
        for mode in ("auto", "headed"):
            assert BidiSolver(executable="/x", mode=mode).interactive is False

    def test_display_detection_reads_the_linux_session(self, monkeypatch):
        import scraper.browser as browser_mod

        monkeypatch.setattr(browser_mod.sys, "platform", "linux")
        monkeypatch.setattr(browser_mod.os, "environ", {})
        assert browser_mod.has_display() is False
        monkeypatch.setattr(browser_mod.os, "environ", {"WAYLAND_DISPLAY": "wayland-0"})
        assert browser_mod.has_display() is True
        monkeypatch.setattr(browser_mod.os, "environ", {"DISPLAY": ":0"})
        assert browser_mod.has_display() is True

    def test_a_desktop_platform_is_assumed_to_have_one(self, monkeypatch):
        import scraper.browser as browser_mod

        for platform in ("darwin", "win32"):
            monkeypatch.setattr(browser_mod.sys, "platform", platform)
            monkeypatch.setattr(browser_mod.os, "environ", {})
            assert browser_mod.has_display() is True


class TestWhatTheSiteShowedInstead:
    """A browser that was refused used to say only that it had earned nothing."""

    URL = "https://site.test/novel"
    LIMITED = "<html><title>Too many requests</title>Slow down</html>"

    @pytest.mark.parametrize(
        "html,status,layer",
        [
            (LIMITED, 429, Layer.BEHAVIOURAL),
            (DDOS_GUARD_REFUSAL, 403, Layer.SUPER_BOT_FIGHT),
            ("<form>Sign in</form>", 401, Layer.ACCESS),
            ("<html>Down</html>", 503, None),
        ],
    )
    def test_the_refusal_is_kept(self, html: str, status: int, layer: Optional[Layer]):
        seen = look_at(Page(html, {"__ddg8_": "a"}, status=status), self.URL).refusal
        assert seen is not None and seen.refused and seen.layer is layer

    @pytest.mark.parametrize(
        "page",
        [
            Page(CLEARED_PAGE, {}),
            Page("<html>No such novel</html>", {}, status=404),
            Page(CHALLENGE_BODY, {}, status=403),
            Page(None, {}, status=429),
            # Words of a chapter, from a browser that does not give the status.
            Page("<html>It said error 1015 and nothing else</html>", {}, status=0),
        ],
        ids=["the page", "a missing page", "a check", "still arriving", "no status"],
    )
    def test_there_is_none_where_nothing_was_refused(self, page: Page):
        assert look_at(page, self.URL).refusal is None

    def test_the_cookies_are_read_for_a_page_that_is_an_error_only(self):
        # They name DataDome where its page does not. For each of the four looks a second at a
        # page that was served they would be asked for nothing.
        class Counting(Page):
            asked = 0

            def cookies(self, url: str) -> Tuple[Dict[str, str], float]:
                self.asked += 1
                return super().cookies(url)

        body = "<html><script>var dd={'host':'geo.captcha-delivery.com'}</script></html>"
        check = Counting(body, {"datadome": "x"}, status=403)
        assert showing(check, self.URL, body).check and check.asked == 1
        served = Counting(CLEARED_PAGE, {"datadome": "x"})
        shown = showing(served, self.URL, CLEARED_PAGE)
        assert not shown.up and shown.refusal is None and served.asked == 0

    @pytest.mark.parametrize("engine", ["bidi", "cdp"])
    @pytest.mark.parametrize(
        "html,status,windows",
        [
            (LIMITED, 429, 0),
            ("<p>Error 1020</p>", 403, 0),
            ("<form>Sign in</form>", 401, 0),
            ("<html>Down</html>", 503, 0),
            (PERSON_CHECKS["hCaptcha"], 429, 1),
            (DDOS_GUARD_REFUSAL, 403, 1),
        ],
        ids=["limit", "blocked address", "login", "down", "limit with a captcha", "this browser"],
    )
    def test_a_window_opens_only_where_a_person_may_get_further(
        self, engine, html, status, windows, monkeypatch, tmp_path
    ):
        """Somebody was sent to a page that said "too many requests", to pass a check on it."""
        import scraper

        module = getattr(scraper, engine)
        seen = look_at(Page(html, {"__ddg8_": "a"}, status=status), self.URL)
        solver = (module.BidiSolver if engine == "bidi" else module.CdpSolver)(
            executable="/x", mode="auto"
        )
        opened = []

        def attempt(*_args, headless=True, **_kwargs):
            if not headless:
                opened.append(1)
            return SolveResult({}, "UA", refusal=seen.refusal, wants_person=seen.wants_person)

        monkeypatch.setattr(solver, "_attempt", attempt)
        if engine == "cdp":
            monkeypatch.setattr(solver, "_ask_person", lambda *a, **k: attempt(headless=False))
        result = solver.solve(self.URL, profile_dir=tmp_path)
        assert not result.cleared and len(opened) == windows

    def test_a_render_that_ended_at_the_check_says_so_without_its_words(self):
        # A service told the two endings of a render apart by looking for "still a challenge".
        assert StillUp("hCaptcha").error(self.URL, 5.0).pending
        assert Showing().error(self.URL, 5.0, None, "").pending
        assert not Showing(up=False, status=200).error(self.URL, 5.0, "h1", "").pending
