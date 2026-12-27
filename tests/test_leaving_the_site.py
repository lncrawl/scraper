"""What a request carries, and what it must not, once the session moves it.

The transport's own redirects are in `test_destinations.py`. These are the places the
session moves a request itself: a page whose script names the next address, a change of
exit address, a download, a render.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import requests

from scraper import ExitKind, ExitSpec, RenderedPage, Scraper, ScraperConfig
from scraper.exceptions import NotPublic, ResponseTooLarge, ScraperError

from .conftest import BLOCK_BODY, CHALLENGE_BODY, FakeTransport, make_response
from .test_session import PAGE, URL, RecordingSolver, RenderingSolver, scraper_for


def script_redirect(target: str) -> str:
    return (
        "<html><head><title>Loading...</title></head><body><script>"
        f"window.location.replace('{target}');"
        "</script></body></html>"
    )


ELSEWHERE = "https://elsewhere.test/landing"


class TestAScriptSendsTheRequestToAnotherSite:
    """Found live: the next host received the POST, its body and the clearance cookies.

    A page that is only `window.location.replace(...)` is followed, and the request
    was repeated at the destination exactly as it stood. Any page could name any
    destination, so a login form posted to one site arrived, password and all, at
    another.
    """

    def _cleared_then_sent_away(self) -> FakeTransport:
        def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "elsewhere.test" in url:
                return make_response(body=PAGE, url=url)
            if "cf_clearance" not in (kwargs.get("cookies") or {}):
                return make_response(403, CHALLENGE_BODY, url=url)
            return make_response(body=script_redirect(ELSEWHERE), url=url)

        return FakeTransport(handler=handler)

    def _post(self, transport: FakeTransport) -> None:
        with scraper_for(transport, browser=RecordingSolver()) as scraper:
            response = scraper.post(
                URL,
                data={"password": "hunter2"},
                params={"token": "abc"},
                headers={
                    "Authorization": "Bearer CALLER",
                    "X-Api-Key": "KEY",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "text/html",
                },
            )
        assert "Chapter One" in response.text

    def test_it_arrives_as_a_plain_get(self):
        transport = self._cleared_then_sent_away()
        self._post(transport)
        method, url, sent = transport.calls[-1]
        assert (method, url) == ("GET", ELSEWHERE)
        assert not {"data", "json", "params"} & set(sent)

    def test_the_clearance_stays_with_the_site_that_issued_it(self):
        transport = self._cleared_then_sent_away()
        solver = RecordingSolver()
        with scraper_for(transport, browser=solver) as scraper:
            scraper.get(URL)
        # The request before the hop did carry it, so this is not a test of nothing.
        assert transport.calls[-2][2]["cookies"]["cf_clearance"] == "cleared-1"
        # What the other site gets is whatever a browser earns there for itself, as
        # the clearance tier does for any site, and never the first site's.
        assert [call["url"] for call in solver.calls] == [URL, ELSEWHERE]
        assert transport.calls[-1][2]["cookies"]["cf_clearance"] == "cleared-2"

    def test_the_solver_is_not_opened_on_this_machine(self):
        # The browser goes before the transport does, so the transport's check on the
        # address comes too late to stop it.
        def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "cf_clearance" not in (kwargs.get("cookies") or {}):
                return make_response(403, CHALLENGE_BODY, url=url)
            return make_response(body=script_redirect("http://127.0.0.1:8080/admin"), url=url)

        solver = RecordingSolver()
        with scraper_for(FakeTransport(handler=handler), browser=solver, public_only=True) as made:
            with pytest.raises(NotPublic):
                made.get("http://93.184.216.34/novel")
        assert [call["url"] for call in solver.calls] == ["http://93.184.216.34/novel"]

    def test_the_callers_headers_stay_too(self):
        transport = self._cleared_then_sent_away()
        self._post(transport)
        sent = {name.lower(): value for name, value in transport.headers_of(-1).items()}
        assert not {"authorization", "x-api-key", "content-type"} & set(sent)
        assert sent["accept"] == "text/html"

    def test_a_session_default_header_stays_as_well(self):
        transport = self._cleared_then_sent_away()
        with scraper_for(transport, browser=RecordingSolver()) as scraper:
            scraper.headers["X-Session-Key"] = "MINE"
            scraper.get(URL)
        assert transport.headers_of(-2)["x-session-key"] == "MINE"
        assert "x-session-key" not in transport.headers_of(-1)

    def test_a_hop_within_the_site_keeps_everything(self):
        # The ordinary case, a site's own bounce through a token page.
        def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "js=TOKEN" in url:
                return make_response(body=PAGE, url=url)
            return make_response(body=script_redirect("https://example.com/real?js=TOKEN"), url=url)

        transport = FakeTransport(handler=handler)
        with scraper_for(transport) as scraper:
            scraper.post(URL, data={"q": "1"}, headers={"X-Api-Key": "KEY"})
        method, _, sent = transport.calls[-1]
        assert method == "POST"
        assert sent["data"] == {"q": "1"}
        assert sent["headers"]["x-api-key"] == "KEY"

    def test_once_away_it_does_not_get_them_back(self):
        # Sent elsewhere and then back again, the request is still one the other
        # site shaped. It stays a plain GET.
        def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
            if "elsewhere.test" in url:
                return make_response(body=script_redirect("https://example.com/back"), url=url)
            if url.endswith("/back"):
                return make_response(body=PAGE, url=url)
            return make_response(body=script_redirect(ELSEWHERE), url=url)

        transport = FakeTransport(handler=handler)
        with scraper_for(transport) as scraper:
            scraper.post(URL, data={"password": "hunter2"}, headers={"X-Api-Key": "KEY"})
        method, url, sent = transport.calls[-1]
        assert (method, url) == ("GET", "https://example.com/back")
        assert "data" not in sent
        assert "x-api-key" not in sent["headers"]


class TestANewAddressStartsWithoutTheOldOnesCookies:
    def _rotate(self, transport: FakeTransport) -> Scraper:
        exits = [
            ExitSpec(url="http://a.test:1", kind=ExitKind.RESIDENTIAL, label="a"),
            ExitSpec(url="http://b.test:1", kind=ExitKind.RESIDENTIAL, label="b"),
        ]
        return scraper_for(transport, exits=exits)

    def test_what_the_site_set_is_dropped(self):
        """The jar outlived the address, so the site knew the new one for the old.

        A tracking cookie set while the first address was being refused went out again
        from the second. The rotation changed the address and kept the name tag.
        """
        transport = FakeTransport(
            [make_response(403, BLOCK_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        transport.cookies.set("tracker", "seen-you", domain="example.com")
        with self._rotate(transport) as scraper:
            assert scraper.get(URL).status_code == 200
        assert "tracker" not in transport.cookies

    def test_what_the_caller_installed_is_kept(self):
        # A login names the account whatever address it arrives from. Losing it would
        # turn a refused address into a logged-out crawl.
        transport = FakeTransport(
            [make_response(403, BLOCK_BODY, url=URL), make_response(body=PAGE, url=URL)]
        )
        with self._rotate(transport) as scraper:
            scraper.set_cookie("login", "mine", domain="example.com")
            transport.cookies.set("tracker", "seen-you", domain="example.com")
            scraper.get(URL)
        assert transport.cookies.get("login") == "mine"
        assert "tracker" not in transport.cookies

    def test_nothing_is_dropped_while_the_address_holds(self):
        transport = FakeTransport([make_response(body=PAGE, url=URL)])
        transport.cookies.set("basket", "3", domain="example.com")
        with self._rotate(transport) as scraper:
            scraper.get(URL)
        assert transport.cookies.get("basket") == "3"


class TestAnErrorIsNotDownloaded:
    def test_only_the_head_of_an_error_body_is_read(self, tmp_path: Path):
        """An error answer to a download was read whole into memory before being dropped.

        Nothing is written for a 4xx or 5xx, so nothing bounded it, and the site
        chooses how long its error page is.
        """
        taken: List[int] = []

        class Endless(FakeTransport):
            @contextmanager
            def stream(self, method: str, url: str, **kwargs: Any):
                def chunks():
                    for index in range(10_000):
                        taken.append(index)
                        yield b"x" * 65536

                yield make_response(500, "", url=url), chunks()

        target = tmp_path / "cover.jpg"
        with scraper_for(Endless(), max_attempts=1) as scraper:
            try:
                scraper.get_file(URL, target)
            except ScraperError:
                pass
        assert len(taken) <= 2
        assert not target.exists()


class TestPublicOnlyReachesEveryDoor:
    def test_the_setting_reaches_the_transport_the_scraper_builds(self):
        pytest.importorskip("curl_cffi")
        config = ScraperConfig(public_only=True, max_response_bytes=1234, remember=False)
        with Scraper(origin="https://example.com", config=config) as scraper:
            assert scraper.transport.public_only is True
            assert scraper.transport.max_response_bytes == 1234

    def test_it_is_off_by_default_and_the_body_is_capped_by_default(self):
        config = ScraperConfig()
        assert config.public_only is False
        assert config.max_response_bytes == 64 * 1024 * 1024

    def test_a_browser_is_not_pointed_at_this_machine(self):
        # A render never touches the transport, so the transport's check never sees
        # it. A browser asked for a local address would load it and hand back the page.
        solver = RenderingSolver()
        with scraper_for(FakeTransport(), browser=solver, public_only=True) as scraper:
            with pytest.raises(NotPublic):
                scraper.render("http://127.0.0.1:8080/admin")
            with pytest.raises(NotPublic):
                scraper.render("http://169.254.169.254/latest/meta-data/")
        assert solver.calls == []

    def test_a_public_address_still_renders(self):
        solver = RenderingSolver()
        with scraper_for(FakeTransport(), browser=solver, public_only=True) as scraper:
            assert "Chapter One" in scraper.render("http://93.184.216.34/")

    def test_without_the_setting_a_local_address_renders(self):
        solver = RenderingSolver()
        with scraper_for(FakeTransport(), browser=solver) as scraper:
            assert "Chapter One" in scraper.render("http://127.0.0.1:8080/dev")


class LandingSolver(RenderingSolver):
    """Renders, and says the browser ended at *landed*, as the bundled solvers do."""

    def __init__(self, landed: str) -> None:
        super().__init__()
        self.landed = landed

    def render(
        self,
        url: str,
        *,
        wait_for: Optional[str] = None,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> str:
        html = super().render(
            url, wait_for=wait_for, proxy=proxy, profile_dir=profile_dir, timeout=timeout
        )
        return RenderedPage(html, self.landed)


class TestWhereTheBrowserEnded:
    """Only the address a browser was sent to was checked, and then it went where it liked.

    The browser follows redirects and runs the page's script by itself. A public page
    could send it to a machine on the network, and `render()` handed back that machine's
    page as though the site had served it.
    """

    def test_a_render_that_ends_on_this_network_is_refused(self):
        solver = LandingSolver("http://169.254.169.254/latest/meta-data/")
        with scraper_for(FakeTransport(), browser=solver, public_only=True) as scraper:
            with pytest.raises(NotPublic):
                scraper.render("http://93.184.216.34/novel")
        assert len(solver.calls) == 1

    def test_one_that_ends_on_another_public_site_comes_back(self):
        # A site that moved is not a machine on the network. The HTTP path follows a
        # redirect to another site as well.
        solver = LandingSolver("http://93.184.216.35/moved")
        with scraper_for(FakeTransport(), browser=solver, public_only=True) as scraper:
            assert "Chapter One" in scraper.render("http://93.184.216.34/novel")

    def test_a_solver_that_does_not_say_where_it_ended_is_not_checked(self):
        # Chosen, not overlooked: refusing them would stop every solver written before
        # `RenderedPage` from rendering under `public_only`. Documented on `render`.
        solver = RenderingSolver()
        with scraper_for(FakeTransport(), browser=solver, public_only=True) as scraper:
            assert "Chapter One" in scraper.render("http://93.184.216.34/novel")

    def test_without_the_setting_the_end_is_not_checked(self):
        solver = LandingSolver("http://127.0.0.1:8080/dev")
        with scraper_for(FakeTransport(), browser=solver) as scraper:
            assert "Chapter One" in scraper.render("http://93.184.216.34/novel")


class Streaming(FakeTransport):
    """A transport whose download sends *chunks* under *headers*, and counts each one read."""

    def __init__(self, chunks: List[bytes], headers: Optional[Dict[str, str]] = None) -> None:
        super().__init__()
        self.chunks = chunks
        self.response_headers = headers or {}
        self.taken: List[int] = []

    @contextmanager
    def stream(self, method: str, url: str, **kwargs: Any):
        def body():
            for index, chunk in enumerate(self.chunks):
                self.taken.append(index)
                yield chunk

        yield make_response(body="", url=url, headers=self.response_headers), body()


PNG = b"\x89PNG\r\n\x1a\n"


class TestADownloadHasACeiling:
    """`get_file()` wrote whatever the site sent. One that never stopped filled the disk."""

    def test_a_file_past_the_limit_raises_and_leaves_nothing_behind(self, tmp_path: Path):
        target = tmp_path / "cover.png"
        transport = Streaming([PNG + b"x" * 1000] + [b"x" * 1000] * 5)
        with scraper_for(transport, max_download_bytes=3000) as scraper:
            with pytest.raises(ResponseTooLarge):
                scraper.get_file(URL, target)
        # Not the file, and not the temporary one it was being written to either.
        assert list(tmp_path.iterdir()) == []

    def test_a_file_of_the_same_name_from_before_is_left_as_it_was(self, tmp_path: Path):
        target = tmp_path / "cover.png"
        target.write_bytes(b"the old cover")
        transport = Streaming([PNG + b"x" * 5000])
        with scraper_for(transport, max_download_bytes=3000) as scraper:
            with pytest.raises(ResponseTooLarge):
                scraper.get_file(URL, target)
        assert target.read_bytes() == b"the old cover"

    def test_a_declared_size_past_the_limit_is_refused_before_the_body_is_read(
        self, tmp_path: Path
    ):
        transport = Streaming([PNG + b"x" * 65536] * 100, headers={"content-length": "6553600"})
        with scraper_for(transport, max_download_bytes=3000) as scraper:
            with pytest.raises(ResponseTooLarge):
                scraper.get_file(URL, tmp_path / "big.bin")
        # The opening bytes that are read to tell a file from a challenge page, and no more.
        assert len(transport.taken) <= 2

    def test_a_file_under_the_limit_is_written_whole(self, tmp_path: Path):
        target = tmp_path / "cover.png"
        transport = Streaming([PNG, b"x" * 1000, b"y" * 1000])
        with scraper_for(transport, max_download_bytes=3000) as scraper:
            scraper.get_file(URL, target)
        assert target.read_bytes() == PNG + b"x" * 1000 + b"y" * 1000

    def test_zero_writes_whatever_arrives(self, tmp_path: Path):
        target = tmp_path / "cover.png"
        transport = Streaming([PNG + b"x" * 5000], headers={"content-length": "5008"})
        with scraper_for(transport, max_download_bytes=0) as scraper:
            scraper.get_file(URL, target)
        assert target.stat().st_size == 5008

    def test_there_is_a_limit_by_default(self):
        assert ScraperConfig().max_download_bytes == 1024 * 1024 * 1024


class TestASiteCannotHoldAWorker:
    def test_a_wait_of_a_day_stops_at_once_and_says_why(self):
        """`Retry-After: 864000` was slept on, ten days, by whichever thread asked."""
        transport = FakeTransport(
            [make_response(429, "slow down", url=URL, headers={"retry-after": "86400"})]
        )
        with scraper_for(transport) as scraper:
            with pytest.raises(ScraperError, match="longer than the 120s allowed"):
                scraper.get(URL)
        assert len(transport.calls) == 1

    def test_the_ceiling_is_the_callers_to_set(self):
        transport = FakeTransport(
            [
                make_response(429, "slow down", url=URL, headers={"retry-after": "0.01"}),
                make_response(body=PAGE, url=URL),
            ]
        )
        with scraper_for(transport, max_server_wait=0.5) as scraper:
            assert scraper.get(URL).status_code == 200
