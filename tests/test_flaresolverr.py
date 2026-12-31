"""The solver that asks a service, against a stand-in that speaks FlareSolverr's interface."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Tuple

import pytest

from scraper import FlareSolverrSolver, RenderedPage
from scraper.browser import RenderError, SolveError, SolverUnavailable
from scraper.diagnosis import Action, Diagnosis
from scraper.flaresolverr import (
    read_cookies,
    read_refusal,
    service_proxy,
    still_up,
    tell_refusal,
)
from scraper.layers import Layer

URL = "https://example.com/novel/1"
UA = "Mozilla/5.0 (X11; Linux x86_64) Chrome/140.0.0.0 Safari/537.36"


class Service:
    """What a test wants the service to answer, and what it was asked."""

    def __init__(self) -> None:
        self.answer: Callable[[Dict[str, Any]], Tuple[int, Any]] = lambda asked: (200, {})
        self.front: Tuple[int, Any] = (200, {"msg": "FlareSolverr is ready!", "version": "3"})
        self.asked: List[Dict[str, Any]] = []
        self.headers: List[Dict[str, str]] = []
        self.fronts = 0
        self.address = ""


@contextmanager
def serving() -> Iterator[Service]:
    service = Service()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _send(self, status: int, body: Any) -> None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            service.fronts += 1
            self._send(*service.front)

        def do_POST(self) -> None:  # noqa: N802
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            service.asked.append(asked)
            service.headers.append({name.lower(): value for name, value in self.headers.items()})
            self._send(*service.answer(asked))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    service.address = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield service
    finally:
        server.shutdown()
        server.server_close()


def solved(**solution: Any) -> Dict[str, Any]:
    return {
        "status": "ok",
        "message": "Challenge solved!",
        "solution": {
            "url": "https://www.example.com/novel/1",
            "status": 200,
            "headers": {},
            "userAgent": UA,
            "cookies": [
                {"name": "cf_clearance", "value": "abc", "domain": ".example.com", "expires": 2e9},
                {"name": "sid", "value": "1", "domain": "www.example.com", "expiry": 2e9},
                {"name": "other", "value": "x", "domain": "elsewhere.test"},
            ],
            **solution,
        },
        "startTimestamp": 1,
        "endTimestamp": 2,
        "version": "3.3.21",
    }


def failed(message: str, **more: Any) -> Dict[str, Any]:
    return {"status": "error", "message": f"Error: {message}", "version": "3.3.21", **more}


class TestAskingForAPass:
    def test_the_cookies_and_the_user_agent_come_back(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved())
            result = FlareSolverrSolver(service.address).solve(URL, timeout=30)
        assert result.user_agent == UA
        assert result.cookies == {"cf_clearance": "abc", "sid": "1"}, "none of another site"
        assert result.expires_at == 2e9
        assert result.cleared

    def test_it_is_asked_in_the_services_own_words(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved())
            FlareSolverrSolver(service.address + "/v1/", token="s3cret").solve(
                URL, proxy="socks5h://pool.test:9251", timeout=30
            )
        assert service.asked == [
            {
                "cmd": "request.get",
                "url": URL,
                "maxTimeout": 30000,
                "returnOnlyCookies": True,
                "proxy": {"url": "socks5://pool.test:9251"},
            }
        ]
        assert service.headers[0]["authorization"] == "Bearer s3cret"

    def test_a_page_that_was_reached_is_not_counted_as_a_pass(self):
        """FlareSolverr says `ok` for any page that is not Cloudflare's check, a refusal of
        another product included. Only the names of the cookies can say more."""
        with serving() as service:
            service.answer = lambda asked: (
                200,
                {**solved(cookies=[{"name": "datadome", "value": "x", "domain": "example.com"}])},
            )
            result = FlareSolverrSolver(service.address).solve(URL)
        assert not result.passed
        assert not result.cleared

    def test_a_service_that_saw_the_page_is_believed(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved(cookies=[], passed=True))
            result = FlareSolverrSolver(service.address).solve(URL)
        assert result.cleared and result.cookies == {}

    @pytest.mark.parametrize(
        "reply",
        [
            failed("Error solving the challenge. Timeout after 60.0 seconds."),
            failed("The check was not passed.", pending=True),
        ],
        ids=["FlareSolverr's words", "said outright"],
    )
    def test_a_check_that_was_still_up_is_reported_as_one(self, reply: Dict[str, Any]):
        with serving() as service:
            service.answer = lambda asked: (500, reply)
            result = FlareSolverrSolver(service.address).solve(URL)
        assert result.pending and not result.cleared

    @pytest.mark.parametrize(
        "named,read",
        [
            ("Visit Blocker", "Visit Blocker"),
            ("", ""),
            (None, ""),
            (["x"], ""),
            ("a\n b" + "c" * 99, "a b" + "c" * 57),
        ],
    )
    def test_the_product_whose_check_wants_a_person_is_read(self, named: Any, read: str):
        reply = failed("Timeout after 60.0 seconds.", pending=True, wantsPerson=named)
        with serving() as service:
            service.answer = lambda asked: (500, reply)
            solver = FlareSolverrSolver(service.address)
            result = solver.solve(URL)
            with pytest.raises(RenderError, match="still a challenge") as raised:
                solver.render(URL)
        assert result.pending and result.wants_person == read
        assert raised.value.wants_person == read

    def test_another_failure_is_passed_on_in_the_services_words(self):
        with serving() as service:
            service.answer = lambda asked: (
                500,
                failed("Cloudflare has blocked this request. Probably your IP is banned."),
            )
            with pytest.raises(SolveError, match="Cloudflare has blocked this request"):
                FlareSolverrSolver(service.address).solve(URL)

    def test_a_failure_that_says_it_was_not_the_check_is_not_one_that_was_still_up(self):
        reply = failed("Timeout after 60 seconds.", pending=False)
        assert not still_up(reply)

    def test_an_answer_without_a_user_agent_is_of_no_use(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved(userAgent=""))
            with pytest.raises(SolveError, match="User-Agent"):
                FlareSolverrSolver(service.address).solve(URL)

    def test_something_that_is_not_the_service_is_named_as_such(self):
        with serving() as service:
            service.answer = lambda asked: (404, b"<html>Not Found</html>")
            with pytest.raises(SolveError, match="HTTP 404"):
                FlareSolverrSolver(service.address).solve(URL)

    def test_a_service_that_is_not_there_is_an_error_of_the_solver(self):
        with serving() as service:
            address = service.address
        with pytest.raises(SolveError, match="did not answer"):
            FlareSolverrSolver(address).solve(URL, timeout=1)


class TestAskingForAPage:
    PAGE = "<html><body><ul><li class='chapter'>One</li></ul></body></html>"

    def test_the_page_comes_back_with_where_the_browser_ended(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved(response=self.PAGE))
            page = FlareSolverrSolver(service.address).render(URL, timeout=20)
        assert isinstance(page, RenderedPage)
        assert page == self.PAGE
        assert page.url == "https://www.example.com/novel/1"
        assert page.user_agent == UA and page.status == 200
        assert page.cookies == {"cf_clearance": "abc", "sid": "1"}
        assert "returnOnlyCookies" not in service.asked[0]

    def test_a_selector_is_sent_along_and_trusted_when_the_service_waited_for_it(self):
        with serving() as service:
            # The page as sent has nothing of the kind, as when a script filled it in after.
            service.answer = lambda asked: (
                200,
                solved(response="<html><body></body></html>", waitFor=asked["waitFor"]),
            )
            page = FlareSolverrSolver(service.address).render(URL, wait_for="li.chapter")
        assert service.asked[0]["waitFor"] == "li.chapter"
        assert page == "<html><body></body></html>"

    def test_a_service_that_does_not_wait_has_its_page_looked_at_here(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved(response=self.PAGE))
            solver = FlareSolverrSolver(service.address)
            assert solver.render(URL, wait_for="li.chapter") == self.PAGE
            with pytest.raises(RenderError, match="li.volume never appeared"):
                solver.render(URL, wait_for="li.volume")

    def test_a_check_that_was_still_up_is_said_in_the_words_of_a_render(self):
        with serving() as service:
            service.answer = lambda asked: (
                500,
                failed("Error solving the challenge. Timeout after 20.0 seconds."),
            )
            with pytest.raises(RenderError, match="still a challenge"):
                FlareSolverrSolver(service.address).render(URL, timeout=20)

    def test_an_answer_without_a_page_is_not_an_empty_page(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved())
            with pytest.raises(RenderError, match="without a page"):
                FlareSolverrSolver(service.address).render(URL)


class TestWhatTheServiceIs:
    def test_a_plain_flaresolverr_has_no_window_and_does_not_tick(self):
        with serving() as service:
            solver = FlareSolverrSolver(service.address)
            assert not solver.interactive
            assert not solver.tick

    def test_a_service_that_says_so_is_believed_and_asked_once(self):
        with serving() as service:
            service.front = (200, {"msg": "ready", "interactive": True, "tick": True})
            solver = FlareSolverrSolver(service.address)
            assert solver.interactive and solver.tick and solver.interactive
            assert service.fronts == 1

    def test_the_caller_can_say_it_instead(self):
        with serving() as service:
            assert FlareSolverrSolver(service.address, interactive=True).interactive
            assert service.fronts == 0

    def test_a_service_that_is_down_is_asked_again_later(self):
        with serving() as service:
            service.front = (200, b"not json")
            solver = FlareSolverrSolver(service.address)
            assert not solver.interactive
            service.front = (200, {"interactive": True})
            assert solver.interactive

    @pytest.mark.parametrize("address", ["", "127.0.0.1:8191", "ftp://host/", "http://"])
    def test_an_address_that_is_none_is_refused_at_once(self, address: str):
        with pytest.raises(ValueError):
            FlareSolverrSolver(address)

    def test_it_is_not_queued_behind_a_browser_of_this_machine(self):
        assert FlareSolverrSolver("http://127.0.0.1:8191").engine not in ("chromium", "firefox")


class TestTheProxyThatIsSentAlong:
    def test_none_is_none(self):
        assert service_proxy(None) is None and service_proxy("") is None

    def test_a_login_travels_beside_the_address(self):
        assert service_proxy("http://user:pw@proxy.test:8080") == {
            "url": "http://proxy.test:8080",
            "username": "user",
            "password": "pw",
        }

    def test_an_ipv6_address_keeps_its_brackets(self):
        assert service_proxy("socks5://[::1]:9050") == {"url": "socks5://[::1]:9050"}


def test_cookies_are_read_under_both_names_for_their_end():
    cookies = read_cookies(
        [
            {"name": "a", "value": "1", "domain": "x.test", "expires": 5.0},
            {"name": "b", "value": "2", "domain": "x.test", "expiry": 7},
            {"name": "c", "value": "3", "expires": -1},
            {"value": "nameless"},
            "not a cookie",
        ]
    )
    assert [(c.name, c.expires) for c in cookies] == [("a", 5.0), ("b", 7.0), ("c", 0.0)]
    assert read_cookies(None) == []


class TestARefusalAtTheService:
    """Its answer is `ok` for a refusal, as FlareSolverr's is. What was refused is told beside it."""

    MET = Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited", wants_person="hCaptcha")

    @pytest.mark.parametrize(
        "met",
        [MET, Diagnosis(Action.RETRY, None, "origin unavailable")],
        ids=["with a layer", "with none"],
    )
    def test_what_was_told_is_what_is_read(self, met: Diagnosis):
        assert read_refusal(json.loads(json.dumps({"refusal": tell_refusal(met)}))) == met

    @pytest.mark.parametrize(
        "told",
        [
            None,
            "rate limited",
            {},
            {"action": "explode", "layer": 8},
            {"action": "backoff", "layer": 99},
            # Not refusals: a service does not decide that this library is let in, or sent on.
            {"action": "accept", "layer": 8},
            {"action": "follow", "layer": 6},
        ],
    )
    def test_anything_else_is_no_refusal(self, told: Any):
        assert read_refusal({"refusal": told}) is None

    def test_its_words_are_cut_short(self):
        told = {"action": "refuse", "layer": None, "detail": "a\n b" + "c" * 999}
        read = read_refusal({"refusal": told})
        assert read is not None and read.detail == "a b" + "c" * 197

    def test_a_solve_brings_it_along(self):
        with serving() as service:
            told = tell_refusal(self.MET)
            service.answer = lambda asked: (200, solved(cookies=[], passed=False, refusal=told))
            result = FlareSolverrSolver(service.address).solve(URL)
        assert not result.cleared and result.refusal == self.MET

    def test_a_render_that_failed_brings_it_along(self):
        with serving() as service:
            told = tell_refusal(self.MET)
            service.answer = lambda asked: (500, failed("#toc never appeared", refusal=told))
            with pytest.raises(RenderError, match="#toc never appeared") as raised:
                FlareSolverrSolver(service.address).render(URL, wait_for="#toc")
        assert raised.value.refusal == self.MET

    def test_a_check_on_the_page_of_a_refusal_does_not_hide_it(self):
        with serving() as service:
            more = {"refusal": tell_refusal(self.MET), "pending": True}
            service.answer = lambda asked: (500, failed("Timeout after 60.0 seconds.", **more))
            with pytest.raises(RenderError) as raised:
                FlareSolverrSolver(service.address).render(URL)
        assert raised.value.pending and raised.value.refusal == self.MET

    def test_a_service_that_says_nothing_of_it_is_as_before(self):
        with serving() as service:
            service.answer = lambda asked: (200, solved())
            assert FlareSolverrSolver(service.address).solve(URL).refusal is None


class TestAServiceThatHasNoBrowser:
    """It read as a browser that ran and came back with nothing, and the service was at fault."""

    @pytest.mark.parametrize("ask", ["solve", "render"])
    def test_one_that_is_not_there(self, ask: str):
        with serving() as service:
            address = service.address
        with pytest.raises(SolverUnavailable, match="did not answer"):
            getattr(FlareSolverrSolver(address), ask)(URL, timeout=1)

    @pytest.mark.parametrize("ask", ["solve", "render"])
    def test_one_that_says_so(self, ask: str):
        with serving() as service:
            more = {"unavailable": True}
            service.answer = lambda asked: (500, failed("no browser became free", **more))
            with pytest.raises(SolverUnavailable, match="no browser became free"):
                getattr(FlareSolverrSolver(service.address), ask)(URL)

    def test_the_status_of_a_page_that_never_showed_the_selector(self):
        with serving() as service:
            service.answer = lambda asked: (500, failed("#toc never appeared", pageStatus=404))
            with pytest.raises(RenderError) as raised:
                FlareSolverrSolver(service.address).render(URL, wait_for="#toc")
            assert raised.value.status == 404 and raised.value.met is None
            # One that does not know the selector gives the page, and its status beside it.
            page = solved(response="<html></html>", status=410)
            service.answer = lambda asked: (200, page)
            with pytest.raises(RenderError) as raised:
                FlareSolverrSolver(service.address).render(URL, wait_for="#toc")
            assert raised.value.status == 410

    @pytest.mark.parametrize("told", [None, "404", True, 7, 4040])
    def test_anything_else_is_no_status(self, told: Any):
        with serving() as service:
            service.answer = lambda asked: (500, failed("#toc never appeared", pageStatus=told))
            with pytest.raises(RenderError) as raised:
                FlareSolverrSolver(service.address).render(URL, wait_for="#toc")
        assert raised.value.status == 0
