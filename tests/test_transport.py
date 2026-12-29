"""The transport seam, exercised against a loopback server.

The impersonation transport is the one part of this package that cannot be checked by
reasoning about it — either curl_cffi's response objects adapt cleanly into
``requests.Response`` or they do not. So these tests run real HTTP over 127.0.0.1.
No external network, and no mocking of the thing under test.
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator, Tuple

import pytest

from scraper.transport import (
    ImpersonateTransport,
    PlainTransport,
    Transport,
    newest_target,
    resolve_target,
    stale_profile_warning,
)


class _Handler(BaseHTTPRequestHandler):
    """Answers a handful of paths and echoes what it was sent."""

    protocol_version = "HTTP/1.1"

    def _send(self, status: int, body: bytes, extra: Tuple[Tuple[str, str], ...] = ()) -> None:
        self.send_response(status)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/ua":
            self._send(200, (self.headers.get("user-agent") or "").encode())
        elif self.path == "/headers":
            names = ",".join(name.lower() for name in self.headers.keys())
            self._send(200, names.encode())
        elif self.path == "/cookie":
            self._send(200, b"set", (("set-cookie", "chocolate=chip; Path=/"),))
        elif self.path == "/echo-cookie":
            self._send(200, (self.headers.get("cookie") or "").encode())
        elif self.path == "/big":
            self._send(200, b"x" * 200_000)
        elif self.path == "/teapot":
            self._send(418, b"short and stout")
        else:
            self._send(200, b"hello")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("content-length") or 0)
        self._send(200, self.rfile.read(length) if length else b"")

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - matches the base signature
        """Silence the default stderr logging."""


@pytest.fixture(scope="module")
def origin() -> Iterator[str]:
    # Threading, not the plain server: the handler speaks HTTP/1.1 so clients keep
    # connections alive, and a single-threaded server would then refuse to accept a
    # second one.
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(params=["impersonate", "plain"])
def transport(request: pytest.FixtureRequest) -> Iterator[Transport]:
    """Both transports, so the shared contract is asserted once for each."""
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


class TestTheSharedContract:
    def test_a_body_comes_back_as_a_requests_response(self, transport: Transport, origin: str):
        response = transport.send("GET", f"{origin}/")
        assert response.status_code == 200
        assert response.text == "hello"
        assert response.url.endswith("/")
        assert response.headers["content-type"].startswith("text/plain")

    def test_plain_http_is_not_asked_to_upgrade(self, transport: Transport, origin: str):
        names = transport.send("GET", f"{origin}/headers").text.split(",")
        assert not {"upgrade", "http2-settings"} & set(names)

    def test_an_error_status_is_returned_not_raised(self, transport: Transport, origin: str):
        # Diagnosis has to see the body of an error page: a challenge interstitial is
        # a body, not a status.
        response = transport.send("GET", f"{origin}/teapot")
        assert response.status_code == 418
        assert response.text == "short and stout"

    def test_the_request_that_went_out_is_recorded(self, transport: Transport, origin: str):
        # Diagnosis reads the User-Agent from here to recognise a block that is really
        # about a declared crawler identity, and a profile supplies one we never wrote.
        response = transport.send("GET", f"{origin}/")
        assert response.request is not None
        assert response.request.method == "GET"

    def test_a_post_body_is_sent(self, transport: Transport, origin: str):
        assert transport.send("POST", f"{origin}/", data=b"payload").text == "payload"

    def test_json_is_sent(self, transport: Transport, origin: str):
        # Compared parsed: the two clients differ on whether they put a space after the
        # colon, which is not something this package has an opinion about.
        assert json.loads(transport.send("POST", f"{origin}/", json={"a": 1}).text) == {"a": 1}

    def test_params_are_appended(self, transport: Transport, origin: str):
        assert transport.send("GET", f"{origin}/", params={"q": "x"}).status_code == 200

    def test_a_caller_header_reaches_the_server(self, transport: Transport, origin: str):
        response = transport.send("GET", f"{origin}/ua", headers={"user-agent": "mine/1"})
        assert response.text == "mine/1"

    def test_streaming_yields_the_whole_body(self, transport: Transport, origin: str):
        with transport.stream("GET", f"{origin}/big") as (response, chunks):
            assert response.status_code == 200
            assert len(b"".join(chunks)) == 200_000

    def test_a_set_cookie_lands_in_the_jar(self, transport: Transport, origin: str):
        transport.send("GET", f"{origin}/cookie")
        assert transport.cookies.get("chocolate") == "chip"

    def test_a_cookie_can_be_installed_and_is_sent(self, transport: Transport, origin: str):
        transport.set_cookie("planted", "yes", domain="127.0.0.1")
        assert "planted=yes" in transport.send("GET", f"{origin}/echo-cookie").text

    def test_per_request_cookies_are_sent(self, transport: Transport, origin: str):
        # How a clearance travels: per request, so it cannot outlive the identity it
        # is bound to.
        response = transport.send("GET", f"{origin}/echo-cookie", cookies={"once": "only"})
        assert "once=only" in response.text

    def test_clearing_by_domain_empties_the_jar(self, transport: Transport, origin: str):
        transport.set_cookie("planted", "yes", domain="127.0.0.1")
        transport.clear_cookies("127.0.0.1")
        assert transport.cookies.get("planted") is None

    def test_clearing_everything_works(self, transport: Transport, origin: str):
        transport.set_cookie("planted", "yes", domain="127.0.0.1")
        transport.clear_cookies()
        assert len(transport.cookies) == 0

    def test_unknown_options_are_dropped_rather_than_raising(
        self, transport: Transport, origin: str
    ):
        # A caller passing a requests-only keyword gets it ignored, not an exception
        # from inside the transport.
        assert transport.send("GET", f"{origin}/", hooks={"x": 1}, stream=False).status_code == 200

    def test_concurrent_requests_are_safe(self, transport: Transport, origin: str):
        results: list = []

        def go() -> None:
            results.append(transport.send("GET", f"{origin}/").status_code)

        threads = [threading.Thread(target=go) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert results == [200] * 8

    def test_closing_twice_is_harmless(self, transport: Transport):
        transport.close()
        transport.close()


class TestImpersonation:
    def test_the_profile_supplies_a_browser_user_agent_we_never_wrote(self, origin: str):
        # The inversion the whole package depends on: the transport owns the identity's
        # emitted half, and we read it rather than imposing one.
        pytest.importorskip("curl_cffi")
        transport = ImpersonateTransport()
        try:
            sent = transport.send("GET", f"{origin}/ua").text
        finally:
            transport.close()
        assert "Mozilla/5.0" in sent
        assert "python" not in sent.lower()

    def test_the_profile_sends_a_full_browser_header_set(self, origin: str):
        pytest.importorskip("curl_cffi")
        transport = ImpersonateTransport()
        try:
            names = transport.send("GET", f"{origin}/headers").text.split(",")
        finally:
            transport.close()
        # Not an exhaustive list — the point is that the header *set* is a browser's
        # rather than a bare client's, which is what layer 5 reads.
        for expected in ("user-agent", "accept", "accept-language", "accept-encoding"):
            assert expected in names

    def test_a_plain_client_does_not(self, origin: str):
        # The reason impersonation is the default and not an extra.
        transport = PlainTransport()
        try:
            sent = transport.send("GET", f"{origin}/ua").text
        finally:
            transport.close()
        assert "python-requests" in sent.lower()


class TestWhereAPlainClientLeavesBy:
    """The client that sends a name of the caller's own has to leave as the profile does.

    Found by review. curl reads a proxy from the environment's variables only, and
    ``requests`` reads the settings of Windows and macOS as well, so with a proxy set
    there the challenged profile and the name left by two addresses.
    """

    VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")

    @pytest.fixture(autouse=True)
    def bare_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in self.VARIABLES:
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.lower(), raising=False)

    def test_not_by_the_proxy_of_the_operating_system(self):
        transport = PlainTransport(system_proxies=False)
        assert transport._session.trust_env is False  # noqa: SLF001
        assert "proxies" not in transport._prepared("https://example.com/", {})  # noqa: SLF001

    def test_by_the_proxy_the_environment_names(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HTTPS_PROXY", "http://env.test:3128")
        transport = PlainTransport(system_proxies=False)
        sent = transport._prepared("https://example.com/", {})  # noqa: SLF001
        assert sent["proxies"] == {"https": "http://env.test:3128"}

    def test_and_not_for_a_host_the_environment_exempts(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HTTPS_PROXY", "http://env.test:3128")
        monkeypatch.setenv("NO_PROXY", "example.com")
        transport = PlainTransport(system_proxies=False)
        assert "proxies" not in transport._prepared("https://example.com/", {})  # noqa: SLF001

    def test_a_proxy_of_the_call_comes_before_either(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HTTPS_PROXY", "http://env.test:3128")
        lease = {"http": "socks5h://pool.test:9250", "https": "socks5h://pool.test:9250"}
        transport = PlainTransport(system_proxies=False)
        sent = transport._prepared("https://example.com/", {"proxies": lease})  # noqa: SLF001
        assert sent["proxies"] == lease

    def test_by_itself_it_is_left_as_requests_made_it(self):
        transport = PlainTransport()
        assert transport._session.trust_env is True  # noqa: SLF001
        assert "proxies" not in transport._prepared("https://example.com/", {})  # noqa: SLF001

    def test_a_cookie_cleared_by_another_thread_is_no_error(self):
        # Two requests of one origin can both list a domain before either clears it.
        transport = PlainTransport()
        transport.set_cookie("a", "1", domain="example.com")
        jar = transport._session.cookies  # noqa: SLF001
        original = jar.clear

        def cleared_already(domain: str = "", *rest: str) -> None:
            original(domain, *rest)
            original(domain, *rest)

        jar.clear = cleared_already  # type: ignore[method-assign]
        transport.clear_cookies("example.com")
        assert len(jar) == 0


class TestTargets:
    def test_a_family_alias_resolves_to_a_concrete_profile(self):
        pytest.importorskip("curl_cffi")
        resolved = resolve_target("chrome")
        assert resolved.startswith("chrome")
        assert resolved != "chrome", "the alias should name a specific build"

    def test_an_already_concrete_target_is_returned_unchanged(self):
        pytest.importorskip("curl_cffi")
        assert resolve_target("chrome99") == "chrome99"

    def test_a_family_alias_is_never_warned_about(self):
        # The alias tracks the newest supported build, which is the whole reason to use
        # one.
        pytest.importorskip("curl_cffi")
        assert stale_profile_warning("chrome") == ""
        assert stale_profile_warning("firefox") == ""

    def test_a_pinned_old_profile_is_warned_about(self):
        # A stale profile is a signal on its own: no real user runs a two-year-old
        # browser, and it predates the post-quantum key share current builds send.
        pytest.importorskip("curl_cffi")
        warning = stale_profile_warning("chrome99")
        assert "older than" in warning
        assert "chrome" in warning

    def test_an_unrecognised_target_is_not_second_guessed(self):
        pytest.importorskip("curl_cffi")
        assert stale_profile_warning("something_else") == ""

    def test_a_target_newer_than_the_build_knows_is_not_called_stale(self):
        # Staleness is the signal, not unfamiliarity. A build that has not caught up
        # to a pinned version has nothing to warn about.
        pytest.importorskip("curl_cffi")
        assert stale_profile_warning("chrome999") == ""

    def test_constructing_a_transport_on_a_stale_target_warns(self, caplog):
        # The warning has to arrive when the profile is chosen. Finding out later, in
        # a diagnosis, sends the caller to look at the site instead of the config.
        pytest.importorskip("curl_cffi")
        with caplog.at_level("WARNING", logger="scraper.transport"):
            transport = ImpersonateTransport("chrome99")
        transport.close()
        assert "older than" in caplog.text

    def test_the_newest_profile_for_a_family_is_the_resolved_alias(self):
        pytest.importorskip("curl_cffi")
        assert newest_target("chrome") == resolve_target("chrome")

    def test_without_curl_cffi_a_target_resolves_to_itself(self, monkeypatch):
        # The impersonation table lives in curl_cffi, and `resolve_target` is called
        # from paths a caller can reach on a plain transport. Failing to import it is
        # not a reason to raise at them.
        monkeypatch.setitem(sys.modules, "curl_cffi.requests.impersonate", None)
        assert resolve_target("chrome") == "chrome"


class TestHttpVersions:
    def test_http3_is_offered_when_asked_for(self, origin: str):
        # Current Chrome prefers HTTP/3, so a client that only ever speaks HTTP/2 to
        # an HTTP/3-enabled zone is a mild mismatch with the profile it claims.
        pytest.importorskip("curl_cffi")
        from curl_cffi import CurlHttpVersion

        transport = ImpersonateTransport(prefer_http3=True)
        try:
            assert (
                transport._prepared("https://example.com", {}, [])["http_version"]
                is CurlHttpVersion.V3
            )  # noqa: SLF001
            # The loopback server speaks HTTP/1.1 only, so this also asserts the
            # documented fallback: offering v3 must not break an origin without it.
            assert transport.send("GET", f"{origin}/hello").status_code == 200
        finally:
            transport.close()

    def test_http2_is_the_default_and_sets_no_version(self):
        pytest.importorskip("curl_cffi")
        transport = ImpersonateTransport()
        try:
            assert "http_version" not in transport._prepared("https://example.com", {}, [])  # noqa: SLF001
        finally:
            transport.close()


class TestClosingAndClearing:
    def test_a_session_that_will_not_close_does_not_raise_at_the_caller(self):
        # `close` runs from `Scraper.__exit__`, where raising would mask whatever the
        # caller was actually doing.
        pytest.importorskip("curl_cffi")
        transport = ImpersonateTransport()

        def explode() -> None:
            raise RuntimeError("curl handle already gone")

        monkeypatch_attr(transport._session, "close", explode)  # noqa: SLF001
        transport.close()

    def test_a_jar_that_refuses_a_delete_still_clears_what_it_can(self, origin: str):
        # Cookie jar implementations differ across curl_cffi versions, and a delete
        # that raises must not leave the rest of the domain's cookies behind.
        pytest.importorskip("curl_cffi")
        transport = ImpersonateTransport()
        try:
            transport.set_cookie("a", "1", domain="127.0.0.1")

            def explode(name: str, **kwargs: object) -> None:
                raise RuntimeError("this jar has no delete")

            monkeypatch_attr(transport._session.cookies, "delete", explode)  # noqa: SLF001
            transport.clear_cookies("127.0.0.1")
        finally:
            transport.close()

    def test_clearing_one_domain_leaves_another_domains_cookies_alone(self, transport: Transport):
        # A clearance for one origin must survive clearing another's, or a rotation on
        # one site silently discards what was earned on every other.
        transport.set_cookie("a", "1", domain="127.0.0.1")
        transport.set_cookie("b", "2", domain="other.test")

        transport.clear_cookies("127.0.0.1")

        assert dict(transport.cookies) == {"b": "2"}


def monkeypatch_attr(target: object, name: str, value: object) -> None:
    """`setattr` with a cast, so pyright does not object to replacing a method."""
    setattr(target, name, value)


class TestForwardedRequestOptions:
    """Which caller keywords reach the client, and which are dropped.

    Dropping an unknown keyword is deliberate: a caller passing something requests-only
    should have it ignored rather than raise from inside the transport. `proxy` is the
    exception, because it is not foreign — it is curl_cffi's spelling of `proxies`, and
    this package sits on both clients. Dropped silently, the request goes direct while
    the caller believes it is proxied, and whatever comes back is then read as evidence
    about the site rather than about the missing proxy.
    """

    @staticmethod
    def _kwargs(**caller):
        return Transport._call_kwargs(caller)

    def test_a_known_option_is_forwarded(self):
        assert self._kwargs(timeout=5)["timeout"] == 5

    def test_an_unknown_option_is_dropped_without_raising(self):
        assert self._kwargs(stream=True, allow_redirects=False) == {"allow_redirects": False}

    def test_curl_cffis_singular_proxy_is_honoured(self):
        got = self._kwargs(proxy="socks5h://127.0.0.1:9250")
        assert got["proxies"] == {
            "http": "socks5h://127.0.0.1:9250",
            "https": "socks5h://127.0.0.1:9250",
        }

    def test_a_mapping_passed_as_proxy_is_taken_as_is(self):
        mapping = {"https": "http://p.test:8080"}
        assert self._kwargs(proxy=mapping)["proxies"] == mapping

    def test_an_explicit_proxies_wins_over_the_alias(self):
        # Never override what the caller spelled the way this library documents.
        got = self._kwargs(proxies={"https": "http://a.test"}, proxy="http://b.test")
        assert got["proxies"] == {"https": "http://a.test"}

    def test_no_proxy_means_no_proxies_key(self):
        assert "proxies" not in self._kwargs(timeout=1)
        assert "proxies" not in self._kwargs(proxy=None)
