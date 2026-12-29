"""Where a request is allowed to go, and what goes with it when it moves.

A scraper fetches addresses somebody else wrote. The page it asked for can answer with
a redirect to anywhere, and the client underneath used to follow it out of sight: to
another protocol, to this machine, and with every header the caller had set for the
first site. These tests run real HTTP over 127.0.0.1, two servers standing in for two
sites, because what leaves on the wire is the only thing worth asserting here.
"""

from __future__ import annotations

import json
import socket
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Tuple
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import requests

from scraper.exceptions import NotAWebAddress, NotPublic, ResponseTooLarge, ScraperError
from scraper.transport import (
    MAX_REDIRECTS,
    ImpersonateTransport,
    PlainTransport,
    Transport,
    portable_headers,
    same_site,
)
from scraper.utils.address import is_public, require_public


class _Site(BaseHTTPRequestHandler):
    """Redirects where it is told to and reports what it was sent."""

    protocol_version = "HTTP/1.1"

    loops = 0
    """Requests that reached ``/loop``, over every server of this kind."""

    def _reply(self, status: int, body: bytes, extra: Tuple[Tuple[str, str], ...] = ()) -> None:
        self.send_response(status)
        self.send_header("content-length", str(len(body)))
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _serve(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        sent = self.rfile.read(length) if length else b""
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        if parts.path == "/to":
            self._reply(int(query["s"][0]), b"", (("location", query["u"][0]),))
        elif parts.path == "/loop":
            _Site.loops += 1
            self._reply(302, b"", (("location", "/loop"),))
        elif parts.path == "/chain":
            step = int(query.get("n", ["0"])[0]) + 1
            self._reply(302, b"", (("location", f"/chain?n={step}"),))
        elif parts.path == "/set-and-go":
            extra = (("set-cookie", "tracker=1; Path=/"), ("location", "/seen"))
            self._reply(302, b"", extra)
        elif parts.path == "/bomb":
            # 8 MiB of zeroes in a few kilobytes: a body is counted as it is used,
            # not as it travelled.
            packer = zlib.compressobj(wbits=31)
            packed = packer.compress(b"\0" * (8 * 1024 * 1024)) + packer.flush()
            self._reply(200, packed, (("content-encoding", "gzip"),))
        elif parts.path == "/big":
            self._reply(200, b"x" * 200_000)
        else:
            seen = {
                "method": self.command,
                "path": self.path,
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "body": sent.decode("utf-8", "replace"),
            }
            self._reply(200, json.dumps(seen).encode())

    do_GET = do_POST = do_HEAD = _serve  # noqa: N815 - BaseHTTPRequestHandler API

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silence the default stderr logging."""


def _serve_one() -> Tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


@pytest.fixture(scope="module")
def sites() -> Iterator[Tuple[str, str]]:
    """Two sites. A different port is a different site, the same as a different host."""
    first, here = _serve_one()
    second, there = _serve_one()
    try:
        yield here, there
    finally:
        for server in (first, second):
            server.shutdown()
            server.server_close()


@pytest.fixture(params=["impersonate", "plain"])
def transport(request: pytest.FixtureRequest) -> Iterator[Transport]:
    made: Transport
    if request.param == "impersonate":
        pytest.importorskip("curl_cffi")
        made = ImpersonateTransport()
    else:
        made = PlainTransport()
    try:
        yield made
    finally:
        made.close()


def hop(origin: str, target: str, status: int = 302) -> str:
    return f"{origin}/to?s={status}&u={quote(target, safe='')}"


def seen(response: requests.Response) -> Dict[str, Any]:
    return json.loads(response.text)


class TestARedirectIsFollowedInTheOpen:
    def test_the_page_at_the_end_is_what_comes_back(
        self, transport: Transport, sites: Tuple[str, str]
    ):
        here, _ = sites
        response = transport.send("GET", hop(here, "/landed"))
        assert response.status_code == 200
        assert seen(response)["path"] == "/landed"
        assert response.url.endswith("/landed")

    def test_a_redirect_to_another_protocol_is_refused(
        self, transport: Transport, sites: Tuple[str, str]
    ):
        """Found live: a 302 to `ftp://127.0.0.1` was followed, and the listener got a login.

        curl speaks a dozen protocols and follows a redirect into any it was built
        with. A site could point the scraper at an FTP, Gopher or SMB service on the
        machine running it.
        """
        here, _ = sites
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(0.3)
        try:
            port = listener.getsockname()[1]
            with pytest.raises(NotAWebAddress):
                transport.send("GET", hop(here, f"ftp://127.0.0.1:{port}/x"))
            with pytest.raises(OSError):
                listener.accept()
        finally:
            listener.close()

    def test_a_file_address_is_refused_too(self, transport: Transport, sites: Tuple[str, str]):
        here, _ = sites
        with pytest.raises(NotAWebAddress):
            transport.send("GET", hop(here, "file:///etc/passwd"))

    def test_asking_for_another_protocol_outright_fails(self):
        # The floor under the redirect check: curl itself is told two protocols.
        pytest.importorskip("curl_cffi")
        made = ImpersonateTransport()
        try:
            with pytest.raises(OSError):
                made.send("GET", "ftp://127.0.0.1:9/x", timeout=2)
        finally:
            made.close()

    def test_a_chain_that_never_arrives_ends(self, transport: Transport, sites: Tuple[str, str]):
        here, _ = sites
        with pytest.raises(requests.TooManyRedirects, match=str(MAX_REDIRECTS)):
            transport.send("GET", f"{here}/chain")

    def test_a_circle_ends_at_its_second_turn(self, transport: Transport, sites: Tuple[str, str]):
        """Found live: a site that redirects to itself was asked thirty-one times in a second.

        The second arrival is still made, since a site may set a cookie and send the
        visitor back to where they were. A third is not.
        """
        here, _ = sites
        before = _Site.loops
        with pytest.raises(requests.TooManyRedirects, match="same address"):
            transport.send("GET", f"{here}/loop")
        assert _Site.loops - before == 2

    def test_it_is_left_alone_when_the_caller_says_so(
        self, transport: Transport, sites: Tuple[str, str]
    ):
        here, _ = sites
        response = transport.send("GET", hop(here, "/landed"), allow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/landed"

    def test_a_cookie_set_on_the_way_is_kept(self, transport: Transport, sites: Tuple[str, str]):
        # A login that answers 302 with its session cookie is the ordinary case.
        here, _ = sites
        response = transport.send("GET", f"{here}/set-and-go")
        assert "tracker=1" in seen(response)["headers"].get("cookie", "")

    def test_a_stream_follows_as_well(self, transport: Transport, sites: Tuple[str, str]):
        here, there = sites
        with transport.stream("GET", hop(here, f"{there}/file"), headers={"x-api-key": "K"}) as (
            response,
            chunks,
        ):
            landed = json.loads(b"".join(chunks))
        assert response.status_code == 200
        assert landed["path"] == "/file"
        assert "x-api-key" not in landed["headers"]

    @pytest.mark.parametrize(
        ("status", "method", "arrives_as", "body"),
        [
            (301, "POST", "GET", ""),
            (302, "POST", "GET", ""),
            (303, "POST", "GET", ""),
            (307, "POST", "POST", "a=1"),
            (308, "POST", "POST", "a=1"),
            (302, "GET", "GET", ""),
        ],
    )
    def test_the_method_changes_the_way_a_browsers_does(
        self,
        transport: Transport,
        sites: Tuple[str, str],
        status: int,
        method: str,
        arrives_as: str,
        body: str,
    ):
        here, _ = sites
        sent = {"data": "a=1"} if method == "POST" else {}
        landed = seen(transport.send(method, hop(here, "/landed", status), **sent))
        assert landed["method"] == arrives_as
        assert landed["body"] == body


class TestWhatIsLeftBehindAtTheSiteBoundary:
    def test_a_callers_header_does_not_follow_to_another_site(
        self, transport: Transport, sites: Tuple[str, str]
    ):
        """Found live: `X-Api-Key` arrived at the second host.

        curl drops `Authorization` when a redirect changes host and nothing else, so a
        key in a header of the caller's own naming went to whoever the first site
        pointed at.
        """
        here, there = sites
        headers = {"X-Api-Key": "SECRET", "Authorization": "Bearer T", "Accept": "text/plain"}
        landed = seen(transport.send("GET", hop(here, f"{there}/landed"), headers=headers))
        assert "x-api-key" not in landed["headers"]
        assert "authorization" not in landed["headers"]
        assert landed["headers"]["accept"] == "text/plain"

    def test_it_does_follow_within_the_site(self, transport: Transport, sites: Tuple[str, str]):
        here, _ = sites
        headers = {"X-Api-Key": "SECRET"}
        landed = seen(transport.send("GET", hop(here, "/landed"), headers=headers))
        assert landed["headers"]["x-api-key"] == "SECRET"

    def test_cookies_sent_with_the_request_stay_with_the_site(
        self, transport: Transport, sites: Tuple[str, str]
    ):
        # How a clearance travels: per request. It is one site's, bound to one address.
        here, there = sites
        cookies = {"cf_clearance": "abc"}
        away = seen(transport.send("GET", hop(here, f"{there}/landed"), cookies=cookies))
        home = seen(transport.send("GET", hop(here, "/landed"), cookies=cookies))
        assert "cf_clearance" not in away["headers"].get("cookie", "")
        assert "cf_clearance=abc" in home["headers"]["cookie"]

    def test_a_posted_body_still_crosses_on_a_307(
        self, transport: Transport, sites: Tuple[str, str]
    ):
        # What 307 means, and what a browser does. Recorded so that changing it is a
        # decision: the credentials are stripped, the body the site asked to be
        # repeated is repeated.
        here, there = sites
        landed = seen(transport.send("POST", hop(here, f"{there}/landed", 307), data="a=1"))
        assert (landed["method"], landed["body"]) == ("POST", "a=1")

    def test_a_referer_is_cut_to_its_origin(self):
        # The full address can carry a token in its query string.
        kept = portable_headers({"Referer": "https://a.test/reset?token=abc", "X-Mine": "1"})
        assert kept == {"Referer": "https://a.test/"}

    @pytest.mark.parametrize(
        ("source", "target", "same"),
        [
            ("https://a.test/x", "https://a.test/y", True),
            ("http://a.test/x", "https://a.test/y", True),
            ("https://a.test/x", "http://a.test/y", False),
            ("https://a.test/x", "https://b.test/y", False),
            ("https://a.test/x", "https://a.test:8443/y", False),
            ("https://a.test/x", "https://sub.a.test/y", False),
            # One site, as it is in memory: the commonest redirect there is, and the
            # clearance filed under the bare host has to survive it.
            ("https://a.test/x", "https://www.a.test/y", True),
            ("http://www.a.test/x", "https://a.test/y", True),
            ("https://www.a.test/x", "https://wwwa.test/y", False),
            ("http://a.test:8080/x", "https://a.test:8080/y", False),
        ],
    )
    def test_what_counts_as_the_same_site(self, source: str, target: str, same: bool):
        # Going back to http is leaving: what was sent over TLS would go in the clear.
        assert same_site(source, target) is same


class TestOnlyPublicAddresses:
    """`public_only`, for a scraper that fetches what its own users typed in."""

    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",
            "10.1.2.3",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "::1",
            "fe80::1",
            "fd00::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "2002:7f00:1::",
            "64:ff9b::7f00:1",
            "not an address",
        ],
    )
    def test_an_address_that_is_not_public(self, address: str):
        # The IPv6 spellings of an IPv4 address read as global and reach the address
        # inside them.
        assert not is_public(address)

    @pytest.mark.parametrize("address", ["1.1.1.1", "93.184.216.34", "2606:4700:4700::1111"])
    def test_an_address_that_is(self, address: str):
        assert is_public(address)

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",
            "http://[::1]:8080/",
            "http://[::ffff:10.0.0.1]/",
            "http://localhost/",
            "http://LOCALHOST./",
            "http://db.internal/",
            "http://printer.local/",
            "http://router.lan/",
            "http://2130706433/",
            "http://0x7f.1/",
            "http://127.1/",
            "http:///nothing",
        ],
    )
    def test_a_url_is_refused_without_a_lookup(self, url: str):
        # `resolve=False` is the proxied case: the name resolves at the proxy, so only
        # what is local wherever it is resolved can be refused here.
        with pytest.raises(NotPublic):
            require_public(url, resolve=False)

    def test_every_address_a_name_has_must_be_public(self, monkeypatch: pytest.MonkeyPatch):
        # The client picks which record to connect to. One private record among public
        # ones would be let through and then connected to.
        def lookup(host: str, port: int, **_: Any) -> List[Any]:
            return [(2, 1, 6, "", ("93.184.216.34", port)), (2, 1, 6, "", ("10.0.0.5", port))]

        monkeypatch.setattr("scraper.utils.address.socket.getaddrinfo", lookup)
        with pytest.raises(NotPublic, match=r"10\.0\.0\.5"):
            require_public("https://mixed.test/")

    def test_the_approved_addresses_are_handed_back(self, monkeypatch: pytest.MonkeyPatch):
        def lookup(host: str, port: int, **_: Any) -> List[Any]:
            return [(2, 1, 6, "", ("93.184.216.34", port)), (2, 1, 6, "", ("93.184.216.34", port))]

        monkeypatch.setattr("scraper.utils.address.socket.getaddrinfo", lookup)
        assert require_public("https://fine.test/") == ["93.184.216.34"]

    def test_a_name_that_does_not_resolve_is_a_failed_connection_not_a_refusal(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def lookup(*_: Any, **__: Any) -> List[Any]:
            raise socket.gaierror("no such host")

        monkeypatch.setattr("scraper.utils.address.socket.getaddrinfo", lookup)
        with pytest.raises(OSError):
            require_public("https://gone.test/")

    def test_the_refusal_is_not_something_the_loop_retries(self):
        # An OSError is read as a dropped connection and tried again, on a new address
        # if there is one. This is a decision, and the same on every attempt.
        assert issubclass(NotPublic, ScraperError)
        assert not issubclass(NotPublic, OSError)

    @pytest.mark.parametrize("kind", ["impersonate", "plain"])
    def test_a_private_address_is_refused_before_anything_is_sent(
        self, kind: str, sites: Tuple[str, str]
    ):
        here, _ = sites
        made = _public_only(kind)
        try:
            with pytest.raises(NotPublic):
                made.send("GET", f"{here}/landed")
            with pytest.raises(NotPublic):
                with made.stream("GET", f"{here}/landed"):
                    pass
        finally:
            made.close()

    def test_a_redirect_to_a_private_address_is_refused(
        self, sites: Tuple[str, str], monkeypatch: pytest.MonkeyPatch
    ):
        """The first hop is let through as a public site would be. The second is this machine."""
        pytest.importorskip("curl_cffi")
        here, there = sites
        made = ImpersonateTransport(public_only=True)
        first = hop(here, f"{there}/metadata")
        real = require_public

        def admit(url: str, *, resolve: bool = True) -> List[str]:
            return [] if url == first else real(url, resolve=resolve)

        monkeypatch.setattr("scraper.transport.require_public", admit)
        try:
            with pytest.raises(NotPublic, match="metadata"):
                made.send("GET", first)
        finally:
            made.close()

    def test_the_connection_goes_to_the_address_that_was_checked(
        self, sites: Tuple[str, str], monkeypatch: pytest.MonkeyPatch
    ):
        # A name that resolves nowhere, reached anyway: the only way there is the
        # address the check handed over. Left to look the name up again, the client
        # can be given a different answer from the one that was approved.
        pytest.importorskip("curl_cffi")
        here, _ = sites
        port = urlsplit(here).port
        monkeypatch.setattr("scraper.transport.require_public", lambda url, **_: ["127.0.0.1"])
        monkeypatch.setattr("scraper.transport.is_public", lambda address: True)
        made = ImpersonateTransport(public_only=True)
        try:
            response = made.send("GET", f"http://pinned.invalid:{port}/landed")
            assert seen(response)["headers"]["host"] == f"pinned.invalid:{port}"
        finally:
            made.close()

    def test_a_reply_from_an_address_that_was_not_approved_is_thrown_away(
        self, sites: Tuple[str, str], monkeypatch: pytest.MonkeyPatch
    ):
        pytest.importorskip("curl_cffi")
        here, _ = sites
        port = urlsplit(here).port
        monkeypatch.setattr("scraper.transport.require_public", lambda url, **_: ["127.0.0.1"])
        made = ImpersonateTransport(public_only=True)
        try:
            with pytest.raises(NotPublic, match=r"127\.0\.0\.1"):
                made.send("GET", f"http://pinned.invalid:{port}/landed")
        finally:
            made.close()

    def test_the_plain_client_checks_the_socket_it_connected(
        self, sites: Tuple[str, str], monkeypatch: pytest.MonkeyPatch
    ):
        # With the check on the name taken away, as a name that changes its answer
        # takes it away, the connection itself is still looked at.
        here, _ = sites
        monkeypatch.setattr("scraper.transport.require_public", lambda url, **_: [])
        made = PlainTransport(public_only=True)
        try:
            with pytest.raises(NotPublic, match=r"127\.0\.0\.1"):
                made.send("GET", f"{here}/landed")
        finally:
            made.close()

    def test_through_a_proxy_the_name_is_the_proxys_to_resolve(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        asked: List[bool] = []

        def admit(url: str, *, resolve: bool = True) -> List[str]:
            asked.append(resolve)
            raise NotPublic(url)

        monkeypatch.setattr("scraper.transport.require_public", admit)
        pytest.importorskip("curl_cffi")
        made = ImpersonateTransport(public_only=True)
        try:
            for options in ({}, {"proxies": {"https": "socks5h://127.0.0.1:9050"}}):
                with pytest.raises(NotPublic):
                    made.send("GET", "https://example.com/", **options)
        finally:
            made.close()
        assert asked == [True, False]

    def test_it_is_off_unless_asked_for(self, transport: Transport, sites: Tuple[str, str]):
        # A library that scrapes a development server on localhost is the common case.
        here, _ = sites
        assert transport.send("GET", f"{here}/landed").status_code == 200


def _public_only(kind: str) -> Transport:
    if kind == "impersonate":
        pytest.importorskip("curl_cffi")
        return ImpersonateTransport(public_only=True)
    return PlainTransport(public_only=True)


class TestABodyHasACeiling:
    @pytest.mark.parametrize("kind", ["impersonate", "plain"])
    def test_a_small_reply_that_unpacks_into_a_large_one_is_stopped(
        self, kind: str, sites: Tuple[str, str]
    ):
        """Found live: 149 KiB of gzip became 150 MiB in memory in half a second.

        Nothing counted the body, so one reply could take the process down, and any
        site can send one.
        """
        here, _ = sites
        made = _capped(kind, 1024 * 1024)
        try:
            with pytest.raises(ResponseTooLarge) as caught:
                made.send("GET", f"{here}/bomb")
        finally:
            made.close()
        assert caught.value.limit == 1024 * 1024

    @pytest.mark.parametrize("kind", ["impersonate", "plain"])
    def test_a_body_under_the_ceiling_arrives_whole(self, kind: str, sites: Tuple[str, str]):
        here, _ = sites
        made = _capped(kind, 200_000)
        try:
            assert len(made.send("GET", f"{here}/big").content) == 200_000
        finally:
            made.close()

    @pytest.mark.parametrize("kind", ["impersonate", "plain"])
    def test_zero_means_no_ceiling(self, kind: str, sites: Tuple[str, str]):
        here, _ = sites
        made = _capped(kind, 0)
        try:
            assert len(made.send("GET", f"{here}/bomb").content) == 8 * 1024 * 1024
        finally:
            made.close()

    @pytest.mark.parametrize("kind", ["impersonate", "plain"])
    def test_a_stream_is_not_counted(self, kind: str, sites: Tuple[str, str]):
        # A download is read a piece at a time by a caller who decides for itself, and
        # a file larger than memory is the reason to stream at all.
        here, _ = sites
        made = _capped(kind, 1000)
        try:
            with made.stream("GET", f"{here}/big") as (_, chunks):
                assert sum(len(chunk) for chunk in chunks) == 200_000
        finally:
            made.close()

    def test_it_is_not_something_the_loop_retries(self):
        # Reported as a dropped connection it would be fetched in full again.
        assert not issubclass(ResponseTooLarge, OSError)


def _capped(kind: str, limit: int) -> Transport:
    if kind == "impersonate":
        pytest.importorskip("curl_cffi")
        return ImpersonateTransport(max_response_bytes=limit)
    return PlainTransport(max_response_bytes=limit)


class TestClearingOneSitesCookies:
    def test_a_site_whose_name_ends_the_same_way_keeps_its_own(self, transport: Transport):
        # A bare suffix test matched `notexample.com` against `example.com`.
        transport.set_cookie("a", "1", domain="example.com")
        transport.set_cookie("b", "2", domain=".example.com")
        transport.set_cookie("c", "3", domain="notexample.com")
        transport.clear_cookies("www.example.com")
        assert {cookie.name for cookie in transport.cookies} == {"c"}
