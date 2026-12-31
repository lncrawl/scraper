"""The CDP solver: the wire protocol, the launch, and the loop around the browser.

No Chrome is ever launched here. Both edges are stubbed, the launch and the carrier,
which is the whole path this module owns: the flags it launches with, the pipe it
hands the browser, how it correlates a reply to a request, the interstitial loop, the
cookie harvest and the shutdown.

What a stub cannot say is whether Chrome clears a real challenge; that is `livetest/`'s
job and `livetest/headless.py` in particular. What it can say is whether this module
drives a browser correctly, and — more to the point — that it never enables a CDP
domain, which is the detection property the module exists to keep.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pytest

from scraper import Scraper, cdp
from scraper.browser import (
    BrowserCookie,
    BrowserSolver,
    PageCall,
    RenderedPage,
    RenderError,
    SolverUnavailable,
    chrome_proxy,
    clearance_deadline,
    cookie_hosts,
    honest_user_agent,
    launch_flags,
    on_windows,
)
from scraper.cdp import CdpSolver, ChromeBackend
from scraper.diagnosis import Action, diagnose
from scraper.exceptions import Aborted, MissingDependency, TierUnavailable
from scraper.layers import Layer
from scraper.window import Visit
from scraper.wire import PageNotLoaded, PipeSocket, ProtocolError, WsClient

from .conftest import (
    ANUBIS_BODY,
    PERSON_CHECKS,
    STACKPROTECT_BODY,
    VISIT_BLOCKER_BODY,
    FakeTransport,
    make_response,
)

CLEARED_PAGE = "<!doctype html><html><body><h1>Chapter 12</h1></body></html>"
SHELL = '<!doctype html><html><body><div id="app"></div></body></html>'
CHALLENGE = (
    "<!doctype html><html><head><title>Just a moment...</title></head>"
    '<body><div id="challenge-running"></div></body></html>'
)

HEADED_UA = "Mozilla/5.0 (Macintosh) Chrome/150.0.0.0 Safari/537.36"
HEADLESS_UA = "Mozilla/5.0 (Macintosh) HeadlessChrome/150.0.0.0 Safari/537.36"
LINUX_UA = "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/150.0.0.0 Safari/537.36"
WINDOWS_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/150.0.0.0 Safari/537.36"


class FakeSocket:
    """A scripted CDP endpoint.

    *handler* is called with each outgoing message and returns the `result` object, or
    raises to produce a protocol error. Anything queued by `emit` is delivered before
    the next reply, which is how the event-interleaving cases are set up.
    """

    def __init__(self, handler: Callable[[Dict[str, Any]], Any]) -> None:
        self._handler = handler
        self._inbox: deque = deque()
        self.sent: List[Dict[str, Any]] = []
        self.closed = False

    def emit(self, message: Dict[str, Any]) -> None:
        self._inbox.append(json.dumps(message))

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        try:
            result = self._handler(message)
        except Exception as exc:  # noqa: BLE001 - a raising handler scripts a CDP error
            self._inbox.append(json.dumps({"id": message["id"], "error": {"message": str(exc)}}))
            return
        if result is None:
            return  # scripts "the browser never answers this"
        self._inbox.append(json.dumps({"id": message["id"], "result": result}))

    def recv(self, timeout: Optional[float] = None) -> str:
        if not self._inbox:
            raise TimeoutError("nothing to read")
        return self._inbox.popleft()

    def close(self) -> None:
        self.closed = True

    def methods(self) -> List[str]:
        return [m["method"] for m in self.sent]


class FakeProcess:
    """A launched browser that exits when asked.

    Args:
        exited: The status it has already exited with, for a browser that never ran.
    """

    def __init__(self, argv: List[str], *, exited: Optional[int] = None) -> None:
        self.argv = argv
        self.returncode: Optional[int] = exited
        self.killed = False

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.killed = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = 0


def install_cdp(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[Dict[str, Any]], Any],
    *,
    exited: Optional[int] = None,
) -> Dict[str, Any]:
    """Stub both edges. Returns a dict collecting the socket and the launched process.

    The seam is `launch`, which hands back the process and its pipe together. The
    WebSocket factory is stubbed as well, for the tests that drive `WsClient` by URL.
    """
    captured: Dict[str, Any] = {}

    def socket() -> FakeSocket:
        sock = FakeSocket(handler)
        captured.setdefault("sockets", []).append(sock)
        return sock

    def launch(argv: List[str]) -> Any:
        proc = FakeProcess(argv, exited=exited)
        captured.setdefault("processes", []).append(proc)
        captured["argv"] = argv
        return proc, socket()

    def connect() -> Callable[..., FakeSocket]:
        def factory(url: str, **_: Any) -> FakeSocket:
            captured["url"] = url
            return socket()

        return factory

    monkeypatch.setattr("scraper.cdp.launch", launch)
    monkeypatch.setattr("scraper.wire.connect", connect)
    return captured


def hidden(captured: Dict[str, Any]) -> List[bool]:
    """Whether each browser that was started, in order, was hidden."""
    return ["--headless=new" in process.argv for process in captured["processes"]]


def scripted(
    pages: Sequence[Optional[str]],
    *,
    cookies: Optional[List[Dict[str, Any]]] = None,
    user_agent: str = HEADED_UA,
    selector: bool = True,
    landed: str = "https://site.test/",
    status: int = 200,
    calls: Any = "[]",
    outline: Any = None,
) -> Callable[[Dict[str, Any]], Any]:
    """A handler serving *pages* in turn to each HTML read, from the page at *landed*.

    ``None`` among them is a page the browser is still reading. *calls* and *outline* are
    what the page answers when asked what it fetched and what it holds."""
    remaining = list(pages)

    def handle(message: Dict[str, Any]) -> Any:
        method = message["method"]
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "page", "targetId": "T1"}]}
        if method == "Target.attachToTarget":
            return {"sessionId": "S1"}
        if method == "Page.navigate":
            return {"frameId": "F1"}
        if method == "Browser.getVersion":
            return {"userAgent": user_agent}
        if method == "Storage.getCookies":
            return {
                "cookies": cookies
                if cookies is not None
                else [{"name": "cf_clearance", "value": "x", "expires": 0}]
            }
        if method == "Runtime.evaluate":
            expression = message["params"]["expression"]
            if "outerHTML" in expression:
                return {
                    "result": {"value": remaining.pop(0) if len(remaining) > 1 else remaining[0]}
                }
            if "navigator.userAgent" in expression:
                return {"result": {"value": user_agent}}
            if "querySelector" in expression:
                return {"result": {"value": selector}}
            if "location.href" in expression:
                return {"result": {"value": landed}}
            if "'resource'" in expression:
                return {"result": {"value": calls}}
            if "createTreeWalker" in expression:
                return {"result": {"value": outline}}
            if "responseStatus" in expression:
                return {"result": {"value": status}}
            if "getContext" in expression:
                # A browser that can draw WebGL, as on a desktop. `TestDrawingWebGL` has the rest.
                return {"result": {"value": True}}
        if method == "Browser.close":
            return {}
        raise AssertionError(f"unscripted method {method}")

    return handle


def with_a_widget(
    pages: List[str],
    *,
    size: Tuple[float, float] = (300.0, 65.0),
    at: Tuple[float, float] = (24.0, 304.0),
    broken: bool = False,
) -> Callable[[Dict[str, Any]], Any]:
    """`scripted`, on a page that keeps the widget of a check in a closed shadow root."""
    rest = scripted(pages)
    frame = {
        "nodeName": "IFRAME",
        "backendNodeId": 8,
        "attributes": ["src", "https://challenges.cloudflare.com/cdn-cgi/turnstile/if/x/"],
    }
    host = {"nodeName": "DIV", "shadowRoots": [{"nodeName": "#fragment", "children": [frame]}]}

    def handle(message: Dict[str, Any]) -> Any:
        method = message["method"]
        if method == "DOM.getDocument":
            if broken:
                raise RuntimeError("the document could not be read")
            return {"root": {"nodeName": "#document", "children": [host]}}
        if method == "DOM.getBoxModel":
            left, top = at
            return {"model": {"border": [left, top], "width": size[0], "height": size[1]}}
        if method == "Runtime.evaluate" and "innerWidth" in message["params"]["expression"]:
            return {"result": {"value": [800, 600]}}
        if method in ("Input.dispatchMouseEvent", "DOM.scrollIntoViewIfNeeded"):
            return {}
        return rest(message)

    return handle


def presses(captured: Dict[str, Any]) -> List[Tuple[float, float]]:
    """Where the left button went down, in every browser that was started."""
    return [
        (message["params"]["x"], message["params"]["y"])
        for sock in captured["sockets"]
        for message in sock.sent
        if message["method"] == "Input.dispatchMouseEvent"
        and message["params"]["type"] == "mousePressed"
    ]


class TestTickingTheBox:
    """A check that waits for a click, and a solver that was told it may give one."""

    @pytest.fixture(autouse=True)
    def no_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("scraper.tick.STEADY", 0.0)
        monkeypatch.setattr("scraper.tick.LOOK_EVERY", 0.0)
        monkeypatch.setattr("scraper.cdp._HAND", 0.0)

    def test_the_box_is_pressed_and_the_page_comes_back(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found live: a hidden browser waited at the box until its time ran out.

        On a site under Under Attack Mode, from an address the check did not trust. With the
        box pressed over the pipe the page was open two seconds later, four times of four.
        """
        captured = install_cdp(monkeypatch, with_a_widget([CHALLENGE, CHALLENGE, CLEARED_PAGE]))
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0, tick=True)
        result = solver.solve("https://site.test/", profile_dir=tmp_path)
        assert result.cleared
        assert presses(captured) == [(45.0, 336.5)]

    def test_the_button_is_let_go_where_it_went_down(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = install_cdp(monkeypatch, with_a_widget([CHALLENGE, CHALLENGE, CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0, tick=True).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        mouse = [
            (m["params"]["type"], m["params"]["x"], m["params"]["y"])
            for m in captured["sockets"][-1].sent
            if m["method"] == "Input.dispatchMouseEvent"
        ]
        assert mouse[-2:] == [("mousePressed", 45.0, 336.5), ("mouseReleased", 45.0, 336.5)]
        assert {kind for kind, _, _ in mouse[:-2]} == {"mouseMoved"}

    def test_nothing_is_pressed_unless_it_was_asked_for(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # It answers a question meant for a person. That is not a default.
        captured = install_cdp(monkeypatch, with_a_widget([CHALLENGE, CHALLENGE, CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        methods = [m for sock in captured["sockets"] for m in sock.methods()]
        assert not any(m.startswith(("Input.", "DOM.")) for m in methods)

    def test_no_domain_is_turned_on_for_it(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # The property this solver exists to keep. Every command here works without one.
        captured = install_cdp(monkeypatch, with_a_widget([CHALLENGE, CHALLENGE, CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0, tick=True).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        methods = [m for sock in captured["sockets"] for m in sock.methods()]
        assert "Input.dispatchMouseEvent" in methods
        assert not any(m.endswith(".enable") for m in methods)

    def test_a_widget_of_another_shape_is_left_alone(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        handler = with_a_widget([CHALLENGE], size=(150.0, 140.0))
        captured = install_cdp(monkeypatch, handler)
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0, tick=True).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert result.pending and presses(captured) == []

    def test_a_widget_below_the_window_is_brought_into_view_and_not_pressed_there(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        handler = with_a_widget([CHALLENGE], at=(24.0, 900.0))
        captured = install_cdp(monkeypatch, handler)
        CdpSolver(executable="/usr/bin/chrome", settle=0.0, tick=True).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert "DOM.scrollIntoViewIfNeeded" in captured["sockets"][-1].methods()
        assert presses(captured) == []

    def test_a_tick_that_cannot_be_made_does_not_fail_the_solve(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        handler = with_a_widget([CHALLENGE, CHALLENGE, CLEARED_PAGE], broken=True)
        install_cdp(monkeypatch, handler)
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0, tick=True).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared

    def test_a_page_that_is_rendered_is_ticked_too(self, monkeypatch: pytest.MonkeyPatch):
        # `render()` is the way to a site that lets the browser in and not its cookie.
        captured = install_cdp(monkeypatch, with_a_widget([CHALLENGE, CHALLENGE, CLEARED_PAGE]))
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0, tick=True)
        assert "Chapter 12" in solver.render("https://site.test/")
        assert presses(captured) == [(45.0, 336.5)]


class TestSharedHelpers:
    """The rules two solvers must not disagree about."""

    def test_the_webrtc_flag_is_always_there(self):
        # Load-bearing: a STUN request reports the host's real address even when every
        # HTTP request goes through the proxy, and nothing fails when it happens.
        assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in launch_flags()

    def test_the_flags_that_only_looked_like_protection_are_gone(self):
        """Found by measuring a real Chrome, pointed at a proxy and asked for a STUN server.

        `--disable-webrtc` is not a flag Chrome has, so the packets went around the
        proxy all the same. `WebRtcHideLocalIpsWithMdns` is a protection, and disabling
        it showed every page the machine's private address where a stock browser shows
        a random name. Both were here for years, under a comment saying WebRTC was off.
        """
        flags = " ".join(launch_flags("socks5://127.0.0.1:9050"))
        assert "--disable-webrtc" not in flags
        assert "WebRtcHideLocalIpsWithMdns" not in flags

    def test_socks5h_is_translated_because_chrome_rejects_it(self):
        # Not a scheme Chrome knows: the flag is rejected whole and every navigation
        # fails with ERR_NO_SUPPORTED_PROXIES. Its socks5 resolves at the proxy
        # already, which is all the h ever asked for.
        assert chrome_proxy("socks5h://127.0.0.1:9250") == "socks5://127.0.0.1:9250"
        assert chrome_proxy("socks4a://127.0.0.1:9250") == "socks4://127.0.0.1:9250"
        assert chrome_proxy("http://p.test:8080") == "http://p.test:8080"
        assert chrome_proxy("") == ""

    def test_a_proxy_needing_credentials_is_refused_rather_than_stripped(self):
        # Measured: userinfo makes Chrome reject the flag for any scheme, so these
        # never worked. Stripping them and launching anyway is the bad fix — for a
        # pool the username is the session key, so the browser would leave by one
        # exit and the requests replaying its clearance by another.
        with pytest.raises(TierUnavailable, match="cannot send them"):
            chrome_proxy("socks5://session-key:token@127.0.0.1:9250")
        with pytest.raises(TierUnavailable):
            chrome_proxy("http://user:pw@proxy.test:8080")

    def test_a_refused_proxy_stops_the_launch(self, monkeypatch: pytest.MonkeyPatch):
        # It has to fail before the browser starts, not after: a browser on the wrong
        # address earns a clearance that is dead on arrival.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        with pytest.raises(TierUnavailable):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
                "https://site.test/", proxy="socks5h://key:tok@127.0.0.1:9250"
            )
        # Not one browser, and that includes the headless User-Agent probe — which
        # runs before the flags are built unless the proxy is settled first.
        assert "processes" not in captured

    def test_the_automation_flag_is_always_off(self):
        # Without this Blink sets `navigator.webdriver` to true — one boolean saying
        # "automated" that every detector reads. Measured over three challenged hosts:
        # nothing cleared in 60s each without it, everything cleared with it.
        assert "--disable-blink-features=AutomationControlled" in launch_flags()

    def test_a_proxy_and_user_agent_become_flags(self):
        flags = launch_flags("socks5://127.0.0.1:9050", user_agent="UA/1", extra=["--mute-audio"])
        assert "--proxy-server=socks5://127.0.0.1:9050" in flags
        assert "--user-agent=UA/1" in flags
        assert flags[-1] == "--mute-audio", "extras go last so a caller can override"

    def test_an_empty_user_agent_adds_no_flag(self):
        # Imposing one on a headed browser pins it to a string that goes stale at the
        # next browser update.
        assert not any(f.startswith("--user-agent=") for f in launch_flags(user_agent=""))

    def test_the_headless_token_is_what_gets_removed(self):
        assert honest_user_agent(HEADLESS_UA) == HEADED_UA
        assert honest_user_agent(HEADED_UA) == HEADED_UA
        assert honest_user_agent("") == ""

    def test_the_clearance_deadline_is_the_soonest_of_the_cookies_that_matter(self):
        now = time.time()
        deadline = clearance_deadline(
            {"cf_clearance": now + 500.0, "__cf_bm": now + 200.0, "other": now + 10.0}
        )
        assert deadline == now + 200.0, "an unrelated cookie expiring sooner must not shorten it"

    def test_a_session_cookie_contributes_no_deadline(self):
        # Overstating the lifetime is the expensive direction: every request after the
        # real expiry carries a dead cookie and the challenge reads as solver failure.
        assert clearance_deadline({"cf_clearance": 0.0}) == 0.0
        assert clearance_deadline({}) == 0.0

    def test_a_cookie_that_has_already_expired_does_not_bound_a_fresh_clearance(self):
        # Found live. A profile directory persists between runs, so a solve reads back
        # the `__cf_bm` a visit half an hour ago left in it. Taking that as the deadline
        # made the clearance born expired, and the tier then re-solved on every request
        # until the attempt budget ran out and the chapter was dropped.
        now = time.time()
        deadline = clearance_deadline({"cf_clearance": now + 3600.0, "__cf_bm": now - 1800.0})
        assert deadline == now + 3600.0

    def test_a_jar_of_only_dead_cookies_falls_back_to_the_default_lifetime(self):
        now = time.time()
        assert clearance_deadline({"__cf_bm": now - 10.0}) == 0.0


class TestWsClient:
    def test_a_reply_is_matched_to_its_request(self, monkeypatch: pytest.MonkeyPatch):
        install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        client = WsClient("ws://127.0.0.1:9333/x")
        assert client.send("Target.attachToTarget") == {"sessionId": "S1"}

    def test_events_arriving_first_are_skipped(self, monkeypatch: pytest.MonkeyPatch):
        # Attaching to a target emits Target.attachedToTarget, so an event landing
        # before the reply is the normal case rather than an edge one.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        client = WsClient("ws://127.0.0.1:9333/x")
        sock: FakeSocket = captured["sockets"][0]
        sock.emit({"method": "Target.attachedToTarget", "params": {}})
        sock.emit({"method": "Inspector.targetCrashed", "params": {}})

        assert client.send("Browser.getVersion") == {"userAgent": HEADED_UA}

    def test_a_protocol_error_is_raised_with_what_the_browser_said(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def handler(_: Dict[str, Any]) -> Any:
            raise RuntimeError("No target with given id found")

        install_cdp(monkeypatch, handler)
        client = WsClient("ws://127.0.0.1:9333/x")
        with pytest.raises(ProtocolError, match="No target with given id found"):
            client.send("Page.navigate")

    def test_the_other_protocols_error_shape_is_understood_too(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # CDP puts an object under `error`; BiDi puts a code string there and the
        # detail in a sibling `message`. Reading one as the other raises an
        # AttributeError from inside the transport and buries the real failure.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        client = WsClient("ws://127.0.0.1:9333/x")
        sock: FakeSocket = captured["sockets"][0]

        original = sock.send

        def bidi_error(raw: str) -> None:
            original(raw)
            sock._inbox.clear()
            sock.emit(
                {
                    "type": "error",
                    "id": json.loads(raw)["id"],
                    "error": "invalid argument",
                    "message": "no such context",
                }
            )

        monkeypatch.setattr(sock, "send", bidi_error)
        with pytest.raises(ProtocolError, match="invalid argument: no such context"):
            client.send("browsingContext.navigate")

    def test_a_browser_that_never_answers_times_out_rather_than_hanging(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        install_cdp(monkeypatch, lambda _: None)
        client = WsClient("ws://127.0.0.1:9333/x")
        with pytest.raises(ProtocolError, match="did not answer"):
            client.send("Page.navigate", timeout=0.05)

    def test_a_wait_can_be_cancelled(self, monkeypatch: pytest.MonkeyPatch):
        # Firefox answers a navigation once the page is complete, which a challenge page
        # may never be, so this one wait can be the whole budget of a solve.
        cancelled = threading.Event()
        install_cdp(monkeypatch, lambda _: cancelled.set())
        client = WsClient("ws://127.0.0.1:9333/x")
        started = time.monotonic()
        with pytest.raises(Aborted):
            client.send("Page.navigate", timeout=30.0, signal=cancelled)
        assert time.monotonic() - started < 2.0

    def test_a_slow_answer_is_still_an_answer_under_a_signal(self, monkeypatch: pytest.MonkeyPatch):
        # The wait is cut into slices to look at the signal. A slice that ends with
        # nothing is not the browser failing to answer.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        client = WsClient("ws://127.0.0.1:9333/x")
        sock: FakeSocket = captured["sockets"][0]
        original, slices = sock.recv, []

        def slow(timeout: Optional[float] = None) -> str:
            slices.append(timeout)
            if len(slices) < 3:
                raise TimeoutError("nothing yet")
            return original(timeout)

        monkeypatch.setattr(sock, "recv", slow)
        reply = client.send("Browser.getVersion", timeout=30.0, signal=threading.Event())
        assert reply == {"userAgent": HEADED_UA}
        assert max(slices) < 1.0

    def test_a_signal_does_not_replace_the_deadline(self, monkeypatch: pytest.MonkeyPatch):
        install_cdp(monkeypatch, lambda _: None)
        client = WsClient("ws://127.0.0.1:9333/x")
        with pytest.raises(ProtocolError, match="did not answer"):
            client.send("Page.navigate", timeout=0.05, signal=threading.Event())


class TestThePipe:
    """The carrier Chrome is driven over, with real pipes and no browser."""

    @staticmethod
    def pair() -> Any:
        """A `PipeSocket` and the two ends a browser would hold: (socket, read, write)."""
        commands_in, commands_out = os.pipe()
        replies_in, replies_out = os.pipe()
        return PipeSocket(commands_out, replies_in), commands_in, replies_out

    def test_a_command_goes_out_with_a_nul_after_it(self):
        sock, browser_reads, browser_writes = self.pair()
        try:
            sock.send('{"id":1}')
            assert os.read(browser_reads, 64) == b'{"id":1}\0'
        finally:
            sock.close()
            os.close(browser_reads)
            os.close(browser_writes)

    def test_replies_are_split_on_the_nul_however_they_arrive(self):
        # One write is not one message. A page's HTML arrives in pieces, and two short
        # replies arrive together.
        sock, browser_reads, browser_writes = self.pair()
        try:
            os.write(browser_writes, b'{"id":1,"resu')
            os.write(browser_writes, b'lt":{}}\0{"id":2}\0')
            assert json.loads(sock.recv(timeout=5)) == {"id": 1, "result": {}}
            assert json.loads(sock.recv(timeout=5)) == {"id": 2}
        finally:
            sock.close()
            os.close(browser_reads)
            os.close(browser_writes)

    def test_silence_is_a_timeout_and_not_a_hang(self):
        sock, browser_reads, browser_writes = self.pair()
        try:
            with pytest.raises(TimeoutError):
                sock.recv(timeout=0.05)
        finally:
            sock.close()
            os.close(browser_reads)
            os.close(browser_writes)

    def test_a_browser_that_goes_away_is_reported_as_gone(self):
        # The browser closing its end is how a crash arrives. Read as silence, a
        # command would wait out its whole timeout on a process that no longer exists.
        sock, browser_reads, browser_writes = self.pair()
        os.close(browser_writes)
        try:
            client = WsClient(sock=sock)
            with pytest.raises(ProtocolError, match="stopped answering"):
                client.send("Page.navigate", timeout=5)
        finally:
            sock.close()
            os.close(browser_reads)


class TestLaunch:
    def test_no_debugging_port_is_ever_opened(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """A port on the loopback interface is open to every process on the machine.

        Chrome asks nothing of whoever connects to it, so for as long as a solve ran
        any local user could drive the browser and read its cookies. The browser is
        handed a pipe instead, which only the two processes holding its ends can use.
        """
        seen: Dict[str, Any] = {}

        def popen(argv: List[str], **kwargs: Any) -> FakeProcess:
            seen["argv"], seen["kwargs"] = argv, kwargs
            return FakeProcess(argv)

        monkeypatch.setattr("scraper.cdp.subprocess.Popen", popen)
        # A file that is there: anything else is refused before a process is started.
        _, sock = cdp.launch([sys.executable, f"--user-data-dir={tmp_path}"])
        sock.close()

        joined = " ".join(seen["argv"])
        assert "--remote-debugging-pipe" in joined
        assert "--remote-debugging-port" not in joined
        if sys.platform.startswith("win"):
            # Chrome on Windows is told the two handles by value, and only those two
            # are inherited.
            handles = seen["kwargs"]["startupinfo"].lpAttributeList["handle_list"]
            assert f"--remote-debugging-io-pipes={handles[0]},{handles[1]}" in seen["argv"]
        else:
            # Elsewhere it reads descriptor 3 and writes 4, by number, so a shell puts
            # the two ends there and then becomes the browser.
            assert seen["argv"][:2] == ["/bin/sh", "-c"]
            assert seen["argv"][2].startswith('exec "$0" "$@" 3<&0 4>&1 ')
            assert isinstance(seen["kwargs"]["stdin"], int)
            assert isinstance(seen["kwargs"]["stdout"], int)

    def test_the_shell_line_names_no_descriptor_above_nine(self):
        """Found live, in a Debian container: `3<&10` is `Bad fd number` to `dash`.

        The shell every Debian and Ubuntu system has at `/bin/sh` reads one digit in a
        redirection. The line worked under `bash` and started no browser anywhere else.
        """
        import re

        assert not re.search(r"\d{2,}", cdp._RENUMBER)  # noqa: SLF001

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="needs a POSIX shell")
    def test_the_shell_really_does_hand_over_three_and_four(self, tmp_path: Path):
        # A stand-in for the browser that answers on 4 what it read on 3, run through
        # the real launch.
        echo = tmp_path / "browser"
        echo.write_text('#!/bin/sh\nhead -c 9 <&3 >&4\nprintf "%s" "$*" > "$(dirname "$0")/args"\n')
        echo.chmod(0o755)
        proc, sock = cdp.launch([str(echo), "--flag"])
        try:
            sock.send('{"id":1}')
            assert sock.recv(timeout=10) == '{"id":1}'
            proc.wait(timeout=10)
        finally:
            sock.close()
        assert (tmp_path / "args").read_text() == "--flag --remote-debugging-pipe"

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="needs a POSIX shell")
    def test_the_shell_is_not_started_for_an_executable_that_cannot_run(self, tmp_path: Path):
        """The shell always starts, so its exit status hid that there was no browser."""
        with pytest.raises(FileNotFoundError):
            cdp.launch([str(tmp_path / "chrome")])
        plain = tmp_path / "notes.txt"
        plain.write_text("not a program")
        with pytest.raises(PermissionError):
            cdp.launch([str(plain)])

    def test_the_profile_directory_is_the_one_given(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert f"--user-data-dir={tmp_path}" in captured["argv"]

    def test_a_browser_that_never_answers_fails_with_a_reason(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr("scraper.cdp._START_WAIT", 0.1)
        install_cdp(monkeypatch, lambda _: None)
        with pytest.raises(ProtocolError, match="debugging pipe"):
            CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).render(
                "https://site.test/", profile_dir=tmp_path
            )

    def test_a_browser_that_exited_at_once_is_reported_as_that(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Past its session limit Chrome simply exits. Reported as a browser that would
        # not answer, that reads as a slow machine and not as a limit that was hit.
        monkeypatch.setattr("scraper.cdp._START_WAIT", 0.1)
        install_cdp(monkeypatch, lambda _: None, exited=21)
        with pytest.raises(ProtocolError, match=r"exited immediately \(status 21\)"):
            CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).render(
                "https://site.test/", profile_dir=tmp_path
            )

    @pytest.mark.parametrize("exited", [None, 21], ids=["silent", "exited"])
    def test_a_browser_that_does_not_start_is_told_from_one_that_broke(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exited: Optional[int]
    ):
        # The next request would find the same, and one that broke off may do better.
        monkeypatch.setattr("scraper.cdp._START_WAIT", 0.1)
        install_cdp(monkeypatch, lambda _: None, exited=exited)
        with pytest.raises(SolverUnavailable):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
                "https://site.test/", profile_dir=tmp_path
            )

    def test_an_executable_that_is_not_there_is_an_error_of_the_solver(self, tmp_path: Path):
        """Found live: it went out as `FileNotFoundError`, which no caller waits for."""
        gone = tmp_path / "chrome"
        with pytest.raises(SolverUnavailable, match="could not be started") as caught:
            CdpSolver(executable=str(gone), settle=0.0).solve("https://site.test/")
        # Windows says that a file was not found, and not which.
        assert isinstance(caught.value.__cause__, OSError) and str(gone) in str(caught.value)

    def test_a_temporary_profile_is_removed_and_a_given_one_is_kept(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Accumulated history is the reason to have a profile, so one the caller named
        # must survive; one minted only to read the port file must not be left behind.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0)

        solver.solve("https://site.test/", profile_dir=tmp_path)
        assert tmp_path.exists()
        assert f"--user-data-dir={tmp_path}" in captured["argv"]

        solver.solve("https://site.test/")
        minted = next(
            a.split("=", 1)[1] for a in captured["argv"] if a.startswith("--user-data-dir=")
        )
        assert minted != str(tmp_path), "the second solve should have made its own"
        assert not Path(minted).exists()

    def test_headless_launches_headless(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE], user_agent=HEADLESS_UA))
        CdpSolver(executable="/usr/bin/chrome", headless=True, settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "--headless=new" in captured["argv"]

    def test_headed_does_not(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).render(
            "https://site.test/", profile_dir=tmp_path
        )
        assert not any("headless" in a for a in captured["argv"])

    def test_auto_starts_hidden_and_only_shows_a_window_if_that_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # The point of `auto`: a corrected headless browser clears what a headed one
        # does, so the window is spent only on the solves that actually needed a person.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", mode="auto", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "--headless=new" in captured["argv"]

    def test_the_browser_is_stopped_even_when_the_solve_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        def handler(message: Dict[str, Any]) -> Any:
            if message["method"] == "Page.navigate":
                raise RuntimeError("net::ERR_NAME_NOT_RESOLVED")
            return scripted([CLEARED_PAGE])(message)

        captured = install_cdp(monkeypatch, handler)
        with pytest.raises(ProtocolError):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
                "https://site.test/", profile_dir=tmp_path
            )
        assert captured["processes"][0].returncode == 0, "a leaked browser holds the profile"

    @pytest.mark.parametrize("alive", [True, False])
    def test_a_site_that_never_answers_is_told_from_a_browser_that_does_not(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, alive: bool
    ):
        """Found live: "Page.navigate did not answer within 5s", as if the browser had broken."""
        monkeypatch.setattr("scraper.cdp._STILL_THERE", 0.1)
        page, asked = scripted([CLEARED_PAGE]), []

        def handler(message: Dict[str, Any]) -> Any:
            asked.append(message["method"])
            if message["method"] == "Page.navigate" or ("Page.navigate" in asked and not alive):
                return None
            return page(message)

        install_cdp(monkeypatch, handler)
        with pytest.raises(ProtocolError) as caught:
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
                "https://site.test/", profile_dir=tmp_path, timeout=0.2
            )
        assert isinstance(caught.value, PageNotLoaded) is alive

    def test_a_page_that_never_arrived_is_told_from_a_broken_browser(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Chrome puts it in the result, not in an error. Through a proxy it is about the exit.
        def handler(message: Dict[str, Any]) -> Any:
            if message["method"] == "Page.navigate":
                return {"errorText": "net::ERR_SOCKS_CONNECTION_FAILED"}
            return scripted([CLEARED_PAGE])(message)

        install_cdp(monkeypatch, handler)
        with pytest.raises(PageNotLoaded, match="ERR_SOCKS_CONNECTION_FAILED"):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
                "https://site.test/", profile_dir=tmp_path
            )


class TestASiteThatDropsChromeOnLinux:
    """Found live: readfrom.net reset every request of the browser in a container.

    With one thing changed, Windows in its User-Agent, the same browser opened the same page
    from the same address. Chrome on Windows and Firefox on Linux were never dropped.
    """

    def install(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        user_agent: str = LINUX_UA,
        error: str = "net::ERR_HTTP2_PROTOCOL_ERROR",
        drops: Callable[[str], bool] = lambda name: "Windows" not in name,
    ) -> Dict[str, Any]:
        """A site that answers the names for which *drops* is true with *error*."""
        page = scripted([CLEARED_PAGE], user_agent=user_agent)

        def handler(message: Dict[str, Any]) -> Any:
            if message["method"] == "Page.navigate" and drops(self.name(captured["argv"])):
                return {"errorText": error}
            return page(message)

        captured = install_cdp(monkeypatch, handler)
        return captured

    @staticmethod
    def name(argv: List[str]) -> str:
        """The User-Agent a browser was started under, or empty for its own."""
        named = [flag.split("=", 1)[1] for flag in argv if flag.startswith("--user-agent=")]
        return named[-1] if named else ""

    def names(self, captured: Dict[str, Any]) -> List[str]:
        """The same of every browser in order, but for the one that only reads the name."""
        started = (self.name(process.argv) for process in captured["processes"])
        return [name for name in started if name]

    @pytest.mark.parametrize("ask", ["solve", "render"])
    @pytest.mark.parametrize("error", ["net::ERR_HTTP2_PROTOCOL_ERROR", "net::ERR_EMPTY_RESPONSE"])
    def test_it_is_asked_once_more_under_the_name_of_windows(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ask: str, error: str
    ):
        captured = self.install(monkeypatch, error=error)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0)
        found = getattr(solver, ask)("https://site.test/", profile_dir=tmp_path)
        assert found
        assert self.names(captured) == [honest_user_agent(LINUX_UA), WINDOWS_UA]
        # Two browsers in one profile corrupt it, so the first is gone before the second.
        assert all(process.returncode == 0 for process in captured["processes"])

    def test_the_next_page_of_the_site_starts_there(self, monkeypatch: pytest.MonkeyPatch):
        # A book is a hundred pages, and each would have started a browser to be dropped.
        captured = self.install(monkeypatch)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0)
        solver.render("https://site.test/1")
        before = len(self.names(captured))
        solver.render("https://site.test/2")
        assert self.names(captured)[before:] == [WINDOWS_UA]

    def test_other_sites_keep_the_honest_name(self, monkeypatch: pytest.MonkeyPatch):
        captured = self.install(monkeypatch)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0)
        solver.render("https://site.test/")
        before = len(self.names(captured))
        solver.render("https://other.test/")
        assert self.names(captured)[before] == honest_user_agent(LINUX_UA)

    def test_a_site_that_drops_both_names_fails_and_is_not_remembered(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        captured = self.install(monkeypatch, drops=lambda name: True)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0)
        for _ in range(2):
            with pytest.raises(PageNotLoaded, match="ERR_HTTP2_PROTOCOL_ERROR"):
                solver.render("https://site.test/")
        # The honest name first again, as the other one was no better.
        assert self.names(captured) == [honest_user_agent(LINUX_UA), WINDOWS_UA] * 2

    @pytest.mark.parametrize(
        "changed",
        [
            {"error": "net::ERR_NAME_NOT_RESOLVED"},
            {"error": "net::ERR_CONNECTION_REFUSED"},
            {"user_agent": WINDOWS_UA, "drops": lambda name: True},
            {"user_agent": HEADLESS_UA, "drops": lambda name: True},
        ],
        ids=["no such host", "nothing listens", "on Windows", "on a Mac"],
    )
    def test_nothing_else_is_asked_twice(
        self, monkeypatch: pytest.MonkeyPatch, changed: Dict[str, Any]
    ):
        captured = self.install(monkeypatch, **changed)
        with pytest.raises(PageNotLoaded):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).render("https://site.test/")
        assert len(self.names(captured)) == 1

    def test_a_name_the_caller_chose_is_kept(self, monkeypatch: pytest.MonkeyPatch):
        captured = self.install(monkeypatch)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0, args=["--user-agent=Mine/1.0"])
        with pytest.raises(PageNotLoaded):
            solver.render("https://site.test/")
        assert set(self.names(captured)) == {"Mine/1.0"}

    def test_the_name_changes_in_the_platform_and_nowhere_else(self):
        assert on_windows(honest_user_agent(LINUX_UA)) == WINDOWS_UA
        assert on_windows(WINDOWS_UA) == on_windows(HEADED_UA) == on_windows("") == ""


class TestNoDomainIsEverEnabled:
    def test_solving_enables_nothing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # The reason to own this rather than wrap a driver. Eagerly-enabled domains are
        # a known tell; Runtime.evaluate and Page.navigate are commands, not
        # subscriptions, so neither domain is ever turned on.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        methods = captured["sockets"][0].methods()
        assert not any(m.endswith(".enable") for m in methods), methods

    def test_rendering_enables_nothing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        methods = captured["sockets"][0].methods()
        assert not any(m.endswith(".enable") for m in methods), methods


def anubis_site(prefix: str = "anp-anubis") -> Callable[[Dict[str, Any]], Any]:
    """A site whose check is passed after the first look, with the cookies that a real one had."""
    now = time.time()
    check = {
        "name": f"{prefix}-cookie-verification",
        "value": "id",
        "domain": "site.test",
        "expires": now + 1800,
    }
    given = {
        "name": f"{prefix}-auth",
        "value": "pass",
        "domain": "site.test",
        "expires": now + 604800,
    }
    before, after = scripted([ANUBIS_BODY], cookies=[check]), scripted([CLEARED_PAGE], cookies=[])
    looks: List[None] = []

    def handle(message: Dict[str, Any]) -> Any:
        if message["method"] == "Storage.getCookies" and len(looks) > 1:
            return {"cookies": [check, given]}
        if "outerHTML" in str(message.get("params")):
            looks.append(None)
        return (after if len(looks) > 1 else before)(message)

    return handle


class TestAnubis:
    """Found live on 28 December 2026. The browser was through the check in two seconds, and the
    solve was reported as failed, because only the names of Cloudflare's cookies counted."""

    @pytest.mark.parametrize("prefix", ["techaro.lol-anubis", "anp-anubis", "shop"])
    def test_a_pass_is_kept(self, prefix: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        install_cdp(monkeypatch, anubis_site(prefix))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared and result.passed
        assert result.cookies[f"{prefix}-auth"] == "pass"
        assert result.expires_at > time.time() + 600000

    def test_one_from_an_earlier_visit_is_kept_without_the_cookie_of_the_check(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # That cookie is gone after half an hour and the pass stays for a week. By then nothing
        # gives a renamed one away, and the page is the only thing left to go by.
        jar = [{"name": "shop-auth", "value": "pass", "domain": "site.test", "expires": 0}]
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], cookies=jar))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared

    def test_a_check_that_was_never_passed_is_no_solve(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        jar = [
            {"name": "anp-anubis-cookie-verification", "value": "id", "domain": "site.test"},
        ]
        install_cdp(monkeypatch, scripted([ANUBIS_BODY], cookies=jar))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert not result.cleared

    def test_auto_opens_no_window_for_a_check_already_passed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # It waited for a cookie that Anubis never sets, until the time ran out.
        monkeypatch.setattr(
            "scraper.cdp.wait_for_person", lambda *a, **k: pytest.fail("opened a window")
        )
        install_cdp(monkeypatch, anubis_site())
        result = CdpSolver(executable="/usr/bin/chrome", mode="auto", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared

    def test_the_page_comes_back_and_the_browser_runs_once(
        self, make_config: Any, monkeypatch: pytest.MonkeyPatch
    ):
        captured = install_cdp(monkeypatch, anubis_site())

        def answer(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
            shown = (kwargs.get("cookies") or {}).get("anp-anubis-auth")
            return make_response(body=CLEARED_PAGE if shown == "pass" else ANUBIS_BODY, url=url)

        config = make_config(
            transport=FakeTransport(handler=answer),
            browser=CdpSolver(executable="/usr/bin/chrome", settle=0.0),
        )
        with Scraper(origin="https://site.test", config=config) as scraper:
            for page in range(3):
                assert "Chapter 12" in scraper.get(f"https://site.test/{page}").text
        assert len(captured["processes"]) == 2, "one to learn the User-Agent, one for the check"


def stackprotect_site(let_in: List[str], looks: int = 3) -> Callable[[Dict[str, Any]], Any]:
    """A site that lets the browser's address in after *looks* looks at its check.

    Noted in *let_in*, which is all that a pass leaves behind: there is no cookie for it.
    """
    state = {"name": "__Host-stackprotect_state", "value": "id", "domain": "site.test"}
    before = scripted([STACKPROTECT_BODY], cookies=[state], status=401)
    after = scripted([CLEARED_PAGE], cookies=[])
    seen: List[None] = []

    def handle(message: Dict[str, Any]) -> Any:
        if "outerHTML" in str(message.get("params")):
            seen.append(None)
            if len(seen) > looks:
                let_in.append("browser")
        return (after if len(seen) > looks else before)(message)

    return handle


class TestStackProtect:
    """Found live on 29 December 2026: `render()` had the page, and `get()` gave up."""

    def test_the_browser_stays_until_the_check_is_through(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        install_cdp(monkeypatch, stackprotect_site([]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.passed and result.cleared
        assert result.cookies == {}

    def test_a_check_that_was_never_passed_is_no_solve(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        install_cdp(monkeypatch, stackprotect_site([], looks=10**9))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert not result.cleared

    def test_auto_opens_no_window_for_a_pass_without_a_cookie(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # The window closes on the cookie of a pass, so this one would have stayed open.
        monkeypatch.setattr(
            "scraper.cdp.wait_for_person", lambda *a, **k: pytest.fail("opened a window")
        )
        install_cdp(monkeypatch, stackprotect_site([]))
        solver = CdpSolver(executable="/usr/bin/chrome", mode="auto", settle=0.0)
        assert solver.solve("https://site.test/", profile_dir=tmp_path).cleared

    def test_the_page_comes_back_and_the_browser_runs_once(
        self, make_config: Any, monkeypatch: pytest.MonkeyPatch
    ):
        let_in: List[str] = []
        captured = install_cdp(monkeypatch, stackprotect_site(let_in))

        def answer(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
            if let_in:
                return make_response(body=CLEARED_PAGE, url=url)
            return make_response(401, STACKPROTECT_BODY, url=url)

        config = make_config(
            transport=FakeTransport(handler=answer),
            browser=CdpSolver(executable="/usr/bin/chrome", settle=0.0),
        )
        with Scraper(origin="https://site.test", config=config) as scraper:
            for page in range(3):
                assert "Chapter 12" in scraper.get(f"https://site.test/{page}").text
        assert len(captured["processes"]) == 2, "one to learn the User-Agent, one for the check"


class TestSolve:
    def test_another_sites_clearance_is_left_in_the_browser(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        jar = [
            {"name": "cf_clearance", "value": "ours", "domain": ".site.test", "expires": 0},
            {"name": "cf_clearance", "value": "theirs", "domain": ".other.test", "expires": 0},
            {"name": "__cf_bm", "value": "advert", "domain": ".adverts.test", "expires": 0},
        ]
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], cookies=jar))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://www.site.test/", profile_dir=tmp_path
        )
        assert result.cookies == {"cf_clearance": "ours"}

    def test_a_page_that_sends_the_browser_elsewhere_brings_back_none_of_that_sites_cookies(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """The cookies of the host the page ended on were taken too, whatever host it was.

        A page could send the browser to another site, and that site's cookies, a login
        among them, were filed as this site's clearance and sent with every request to it.
        """
        jar = [
            {"name": "cf_clearance", "value": "ours", "domain": ".site.test", "expires": 0},
            {"name": "session", "value": "their-login", "domain": "bank.test", "expires": 0},
        ]
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], cookies=jar, landed="https://bank.test/"))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cookies == {"cf_clearance": "ours"}

    def test_a_move_to_the_www_host_still_brings_its_cookies(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # The commonest move a challenge makes, and the clearance is issued where it ends.
        jar = [{"name": "cf_clearance", "value": "www", "domain": "www.site.test", "expires": 0}]
        install_cdp(
            monkeypatch, scripted([CLEARED_PAGE], cookies=jar, landed="https://www.site.test/")
        )
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cookies == {"cf_clearance": "www"}

    def test_an_old_clearance_on_a_page_still_challenged_is_not_a_solve(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # The profile keeps a clearance the site has stopped accepting. Taking it for a
        # solve kept `auto` from ever opening the window that would have earned a new one.
        install_cdp(monkeypatch, scripted([CHALLENGE]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert not result.cleared

    def test_a_check_still_up_at_the_end_is_reported_as_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found live: a check that waited for a click ended like a browser that was refused.

        From one address every challenged host showed the box to tick, and a solve that ran out
        of time there said nothing that told it from any other failure.
        """
        install_cdp(monkeypatch, scripted([CHALLENGE]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert result.pending and not result.cleared

    def test_a_check_page_that_is_still_arriving_is_not_a_pass(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found live, in a container whose browser a site was not satisfied with. Each press of
        the box stored `cf_clearance`, and two seconds later the check was loaded again. A look
        while that page was being read saw no check on it and a cookie with the name of a pass,
        and the solve ended as passed. `look_at` has the rest."""
        captured = install_cdp(monkeypatch, scripted([None, CHALLENGE]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert result.pending and not result.cleared
        assert result.cookies == {}
        asked = [
            m["params"]["expression"]
            for m in captured["sockets"][-1].sent
            if m["method"] == "Runtime.evaluate" and "outerHTML" in m["params"]["expression"]
        ]
        assert "readyState" in asked[0], "the page and whether it is whole, in one question"

    def test_the_look_after_it_has_arrived_decides(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        install_cdp(monkeypatch, scripted([None, None, CLEARED_PAGE]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared and result.passed and not result.pending

    def test_a_page_that_opened_is_not_a_check_still_up(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared and not result.pending

    def test_a_page_that_kept_the_address_of_its_check_has_opened(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found live: after a pressed box the site's page was open, and an advert on it held the
        address it was loaded from, with Cloudflare's token on it. The solve took the page for
        the check and waited a minute on it. `test_diagnosis` has the rest."""
        advert = '<a href="https://ads.test/c?to=https%3A%2F%2Fsite.test%2F%3F__cf_chl_tk%3DCrXNrQ">x</a>'
        install_cdp(
            monkeypatch, scripted([CHALLENGE, CLEARED_PAGE.replace("</body>", advert + "</body>")])
        )
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=5.0
        )
        assert result.cleared and result.passed and not result.pending

    def test_a_page_with_cloudflares_own_script_still_counts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Cloudflare adds a script to pages it lets through, so the wait runs to its end.
        # The page is open all the same, and the clearance is good.
        page = CLEARED_PAGE.replace("</body>", "/cdn-cgi/challenge-platform/h/g/x.js</body>")
        install_cdp(monkeypatch, scripted([page]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, timeout=0.05
        )
        assert result.cleared

    def test_a_solve_returns_the_cookies_and_the_user_agent_they_belong_to(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared
        assert result.user_agent == HEADED_UA

    def test_the_loop_waits_for_the_interstitial_to_go(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = install_cdp(monkeypatch, scripted([CHALLENGE, CHALLENGE, CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        reads = [
            m
            for m in captured["sockets"][-1].sent
            if m["method"] == "Runtime.evaluate" and "outerHTML" in m["params"]["expression"]
        ]
        assert len(reads) == 3

    def test_a_solve_with_no_user_agent_is_an_error_not_a_result(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # The clearance is bound to the User-Agent, so cookies without one cannot be
        # replayed. Returning them would fail later, at the fetch, looking like a block.
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], user_agent=""))
        with pytest.raises(Exception, match="User-Agent"):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
                "https://site.test/", profile_dir=tmp_path
            )

    def test_the_soonest_clearance_expiry_wins(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        now = time.time()
        cookies = [
            {"name": "cf_clearance", "value": "x", "expires": now + 900.0},
            {"name": "__cf_bm", "value": "y", "expires": now + 300.0},
            {"name": "session", "value": "z", "expires": now + 10.0},
        ]
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], cookies=cookies))
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.expires_at == now + 300.0


class TestWhoseCookiesComeBack:
    def test_the_host_asked_for_always(self):
        assert cookie_hosts("https://site.test/a", "") == ("site.test",)

    def test_the_host_the_page_ended_on_when_it_is_the_same_site(self):
        assert cookie_hosts("https://site.test/a", "https://www.site.test/b") == (
            "site.test",
            "www.site.test",
        )

    def test_not_when_it_is_another_site(self):
        assert cookie_hosts("https://site.test/a", "https://other.test/") == ("site.test",)
        assert cookie_hosts("https://site.test/a", "http://10.0.0.5/") == ("site.test",)


class TestLocalStorage:
    """Reading what a site's pages kept, from a page of the site that the site never served."""

    def read(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, origin: str
    ) -> Tuple[ChromeBackend, FakeSocket]:
        pages = scripted([CLEARED_PAGE])
        captured: Dict[str, Any] = {}

        def handle(message: Dict[str, Any]) -> Any:
            method = message["method"]
            if method == "Page.navigate":
                # The browser holds the request, and answers this only once it is dealt with.
                captured["sockets"][0].emit(
                    {"method": "Fetch.requestPaused", "params": {"requestId": "R1"}}
                )
            if method in ("Page.navigate", "Browser.getVersion") or method.startswith("Target."):
                return pages(message)
            if method == "Runtime.evaluate":
                return {"result": {"value": [origin, {"oidc.user": "{}"}]}}
            return {}

        captured.update(install_cdp(monkeypatch, handle))
        backend = ChromeBackend("/usr/bin/chrome", headless=True, profile_dir=tmp_path, flags=[])
        captured["sockets"] = [backend._rpc._sock]
        return backend, backend._rpc._sock

    def test_every_request_is_answered_here(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        """A site that saw this browser could take back the login the person just got."""
        backend, sock = self.read(monkeypatch, tmp_path, "https://www.site.test")
        assert backend.local_storage("https://www.site.test/login?code=1") == {"oidc.user": "{}"}
        sent = sock.methods()
        assert sent.index("Fetch.enable") < sent.index("Page.navigate")
        assert "Network.setBypassServiceWorker" in sent
        answers = [m["params"] for m in sock.sent if m["method"] == "Fetch.fulfillRequest"]
        assert [(a["requestId"], a["body"]) for a in answers] == [("R1", "")]
        opened = next(m["params"]["url"] for m in sock.sent if m["method"] == "Page.navigate")
        assert opened == "https://www.site.test/"  # and no one-time code

    def test_the_storage_of_an_error_page_is_not_the_sites(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        backend, _ = self.read(monkeypatch, tmp_path, "null")
        with pytest.raises(ProtocolError, match=r"www\.site\.test could not be read"):
            backend.local_storage("https://www.site.test/")


class TestRender:
    def test_a_rendered_page_comes_back_once_the_selector_exists(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        assert "Chapter 12" in html

    def test_a_page_that_fills_in_while_it_is_read_is_not_returned_empty(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Found live: the selector was there and the page that came back did not have it.
        asked: List[str] = []

        def content(self) -> str:
            asked.append("content")
            return SHELL if len(asked) == 1 else CLEARED_PAGE

        def has(self, selector: str) -> bool:
            asked.append("has")
            return len(asked) > 1

        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        monkeypatch.setattr("scraper.cdp.ChromeBackend.content", content)
        monkeypatch.setattr("scraper.cdp.ChromeBackend.has", has)
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        assert "Chapter 12" in html

    def test_a_page_that_is_still_arriving_is_not_handed_on(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found live: a render came back with the first 8 KB of a check page that was still
        being read, a 403, as the page of the site. Nothing in that part said check."""
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        install_cdp(monkeypatch, scripted([None, None, CLEARED_PAGE]))
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "Chapter 12" in html

    def test_a_page_that_never_arrives_is_an_error_and_not_an_empty_page(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        install_cdp(monkeypatch, scripted([None]))
        with pytest.raises(RenderError):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
                "https://site.test/", profile_dir=tmp_path, timeout=0.05
            )

    def test_a_render_says_where_the_browser_ended(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # What `public_only` checks once the page is in. The address the browser was sent
        # to says nothing about the one whose page came back.
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], landed="https://site.test/moved"))
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        assert isinstance(html, RenderedPage)
        assert html.url == "https://site.test/moved"

    def test_a_render_brings_the_pass_of_the_same_visit(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # For a caller that hands the visit on. A second one for the cookies would be another
        # browser at the check, and its pass would not be the one this page was read under.
        cookies = [
            {"name": "cf_clearance", "value": "abc", "domain": ".site.test", "expires": 2e9},
            {"name": "other", "value": "x", "domain": "elsewhere.test", "expires": 2e9},
        ]
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], cookies=cookies, status=200))
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        assert isinstance(html, RenderedPage)
        assert html.cookies == {"cf_clearance": "abc"}
        assert html.user_agent == HEADED_UA
        assert html.expires_at == 2e9
        assert html.status == 200

    def test_a_selector_that_never_appears_raises_rather_than_returning_the_shell(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Handing back the shell is the silent failure the whole call exists to
        # prevent: the caller parses it, finds nothing, and reports an empty page.
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        install_cdp(monkeypatch, scripted([SHELL], selector=False))
        with pytest.raises(Exception, match="never appeared"):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
                "https://site.test/", wait_for="#chapter", profile_dir=tmp_path, timeout=0.05
            )

    def test_a_selector_that_never_appears_says_what_the_page_did_hold(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found while writing sources: a wrong selector cost the whole timeout and said only
        that it never appeared, so the right one took four tries of 90 seconds each."""
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        outline = json.dumps(
            {"title": "Novel", "text": 9538, "parts": [["ul#toc.chapters", 9120, 1, 50]]}
        )
        install_cdp(monkeypatch, scripted([SHELL], selector=False, outline=outline))
        with pytest.raises(RenderError) as failed:
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
                "https://site.test/", wait_for="#chapter", profile_dir=tmp_path, timeout=0.05
            )
        said = str(failed.value)
        assert "#chapter never appeared. The page was titled 'Novel'" in said
        assert "9538 characters of text" in said
        assert "ul#toc.chapters (9120 characters, 50 children)" in said

    def test_a_challenge_that_stayed_up_is_not_described_as_a_page(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Its text is the check's, and a selector chosen from it would be for the check.
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        outline = json.dumps({"title": "Just a moment...", "text": 40, "parts": []})
        install_cdp(monkeypatch, scripted([CHALLENGE], outline=outline))
        with pytest.raises(RenderError) as failed:
            CdpSolver(executable="/usr/bin/chrome", mode="headless", settle=0.0).render(
                "https://site.test/", wait_for="h1", profile_dir=tmp_path, timeout=0.05
            )
        assert str(failed.value).endswith("it was still a challenge")

    def test_a_render_lists_what_the_page_asked_for(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found while writing sources: of 40 pages that needed a browser, 37 were a shell
        around an API, and finding that address by hand was six guesses for one site."""
        calls = json.dumps(
            [
                ["https://site.test/api/chapters?page=1", "fetch", 200],
                ["https://cdn.test/config.json", "xmlhttprequest", 0],
            ]
        )
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], calls=calls))
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        assert isinstance(html, RenderedPage)
        assert html.calls == (
            PageCall("https://site.test/api/chapters?page=1", "fetch", 200),
            PageCall("https://cdn.test/config.json", "xmlhttprequest", 0),
        )

    @pytest.mark.parametrize("answer", [None, 200, "not json", '{"a": 1}'])
    def test_a_page_that_does_not_say_what_it_asked_for_is_still_returned(
        self, answer: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # A page can replace `performance`. The page itself is what was asked for.
        install_cdp(monkeypatch, scripted([CLEARED_PAGE], calls=answer))
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        assert isinstance(html, RenderedPage)
        assert "Chapter 12" in html and html.calls == ()

    def test_with_no_selector_the_settle_interval_is_all_there_is(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        install_cdp(monkeypatch, scripted([SHELL], selector=False))
        html = CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "app" in html

    def test_a_headed_render_shows_its_window_and_leaves_the_focus_alone(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ):
        # Found live. `render` read the older boolean, so `mode="headed"` rendered hidden and
        # nobody could see why a page stayed empty. It is one window for every chapter of a
        # book, so without a challenge it neither warns nor comes to the front.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        with caplog.at_level("WARNING"):
            CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).render(
                "https://site.test/", wait_for="h1", profile_dir=tmp_path
            )
        assert hidden(captured) == [False]
        assert "Page.bringToFront" not in captured["sockets"][0].methods()
        assert not caplog.records

    @pytest.mark.parametrize("asked", [{"mode": "auto"}, {"headless": False}])
    def test_an_auto_render_starts_hidden(
        self, asked: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # The other half of the same fault: `headless=False` means `auto`, and rendered in a
        # window every time.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", settle=0.0, **asked).render(
            "https://site.test/", wait_for="h1", profile_dir=tmp_path
        )
        assert all(hidden(captured))

    def test_an_auto_render_opens_a_window_for_a_challenge(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ):
        monkeypatch.setattr("scraper.cdp.unattended_budget", lambda _: 0.0)
        captured = install_cdp(monkeypatch, scripted([CHALLENGE, CHALLENGE, CLEARED_PAGE]))
        with caplog.at_level("WARNING"):
            html = CdpSolver(executable="/usr/bin/chrome", mode="auto", settle=0.0).render(
                "https://site.test/", wait_for="h1", profile_dir=tmp_path
            )
        assert "Chapter 12" in html
        assert hidden(captured) == [True, True, False], "the probe, the attempt, the window"
        assert caplog.text.count("browser window has opened for https://site.test/") == 1

    @pytest.mark.parametrize("name", ["Visit Blocker", "hCaptcha"])
    def test_an_auto_render_opens_a_window_for_a_captcha_too(
        self, name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # A page that only Cloudflare's marks were looked for on. Without a selector to wait
        # for, the captcha came back as the page.
        monkeypatch.setattr("scraper.cdp.PERSON_AFTER", 0.0)
        pages = [PERSON_CHECKS[name], CLEARED_PAGE]
        captured = install_cdp(monkeypatch, scripted(pages, status=403))
        html = CdpSolver(executable="/usr/bin/chrome", mode="auto", settle=0.0).render(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "Chapter 12" in html
        assert hidden(captured) == [True, True, False], "the probe, the attempt, the window"

    def test_a_captcha_nobody_can_answer_is_not_handed_back_as_the_page(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        install_cdp(monkeypatch, scripted([PERSON_CHECKS["hCaptcha"]], status=403))
        with pytest.raises(RenderError, match="still a challenge, the check of hCaptcha") as failed:
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
                "https://site.test/", profile_dir=tmp_path, timeout=0.05
            )
        assert failed.value.wants_person == "hCaptcha"

    def test_a_page_without_its_selector_is_no_reason_for_a_window(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # There is nothing in it to answer, and a site that changed its layout would open one
        # for every chapter.
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        captured = install_cdp(monkeypatch, scripted([SHELL], selector=False))
        with pytest.raises(RenderError, match="never appeared"):
            CdpSolver(executable="/usr/bin/chrome", mode="auto", settle=0.0).render(
                "https://site.test/", wait_for="#chapter", profile_dir=tmp_path, timeout=0.05
            )
        assert all(hidden(captured))

    @pytest.mark.parametrize("mode,display", [("headless", True), ("headed", False)])
    def test_a_challenge_nobody_can_answer_stays_hidden_and_says_so(
        self, mode: str, display: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        monkeypatch.setattr("scraper.cdp.has_display", lambda: display)
        captured = install_cdp(monkeypatch, scripted([CHALLENGE]))
        with pytest.raises(RenderError, match="still a challenge"):
            CdpSolver(executable="/usr/bin/chrome", mode=mode, settle=0.0).render(
                "https://site.test/", wait_for="h1", profile_dir=tmp_path, timeout=0.05
            )
        assert all(hidden(captured))


class TestAskingAPerson:
    """The window of a solve. It is not driven, and what it earned is read afterwards."""

    @staticmethod
    def _stage(
        monkeypatch: pytest.MonkeyPatch,
        pages: List[str],
        stored: List[Dict[str, Any]],
        let_in: Optional[bool] = True,
        session: Tuple[BrowserCookie, ...] = (),
    ):
        """*pages* are for the hidden attempt, *stored* is what each browser then holds.

        *let_in* is what the window saw of the site: let in, not let in, or no log to tell by.
        *session* is what the log had of cookies that the browser forgot as it closed."""
        asked: List[Dict[str, Any]] = []

        def wait(browser: str, url: str, profile: Path, **options: Any) -> Visit:
            asked.append({"browser": browser, "url": url, "profile": profile, **options})
            assert profile.is_dir()
            return Visit(let_in, session)

        monkeypatch.setattr("scraper.cdp.wait_for_person", wait)
        monkeypatch.setattr("scraper.cdp.unattended_budget", lambda _: 0.0)
        return asked, install_cdp(
            monkeypatch, scripted(pages, cookies=stored, user_agent=HEADLESS_UA)
        )

    PASSED = {"name": "cf_clearance", "value": "by-hand", "domain": ".site.test", "expires": 0}

    @pytest.mark.parametrize("mode", ["headed", "auto"])
    def test_what_the_person_earned_comes_back(
        self, mode: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found live. A person passed the check in a window that was being driven, and it
        started over each time. In one that nothing is attached to, it took 12 seconds."""
        asked, captured = self._stage(monkeypatch, [CHALLENGE], [self.PASSED])
        result = CdpSolver(executable="/usr/bin/chrome", mode=mode, settle=0.0).solve(
            "https://site.test/novel", profile_dir=tmp_path, timeout=100.0
        )
        assert result.cleared and result.cookies["cf_clearance"] == "by-hand"
        assert result.user_agent == HEADED_UA, "as the window sent it, not the hidden reader"
        assert len(asked) == 1
        assert asked[0]["url"] == "https://site.test/novel"
        assert asked[0]["until_passed"]
        assert asked[0]["timeout"] > 90.0
        # Every browser that a pipe is attached to is a hidden one, and none was sent to the
        # site after the window: it would be challenged, and may lose what was just given.
        assert all(hidden(captured))
        assert "Page.navigate" not in captured["sockets"][-1].methods()

    def test_a_cookie_the_site_then_asked_past_earned_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Found live, in a container whose browser a site was not satisfied with. Each click on
        the box stored `cf_clearance` and a counter beside it, and two seconds later the site
        showed the box again. The window closed on the cookie and the solve was a pass."""
        counter = {**self.PASSED, "name": "cf_chl_rc_ni", "value": "1"}
        self._stage(monkeypatch, [CHALLENGE], [self.PASSED, counter], let_in=False)
        result = CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/novel", profile_dir=tmp_path
        )
        assert not result.cleared and result.cookies == {}
        assert result.pending, "the check was still there when the window closed"

    def test_a_window_that_failed_still_says_whose_check_it_was(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Nothing reads the page in that window. The hidden visit before it did.
        self._stage(monkeypatch, [VISIT_BLOCKER_BODY], [], let_in=False)
        monkeypatch.setattr("scraper.cdp.unattended_budget", lambda _: 5.0)
        monkeypatch.setattr("scraper.cdp.PERSON_AFTER", 0.0)
        result = CdpSolver(executable="/usr/bin/chrome", mode="auto", settle=0.0).solve(
            "https://site.test/novel", profile_dir=tmp_path
        )
        assert result.pending and result.wants_person == "Visit Blocker"

    def test_a_window_that_kept_no_log_is_judged_by_the_names(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # A browser that does not write one, or a folder it could not write to. The person
        # passed and closed the window, and that must not be thrown away.
        self._stage(monkeypatch, [CHALLENGE], [self.PASSED], let_in=None)
        result = CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/novel", profile_dir=tmp_path
        )
        assert result.cleared and not result.pending

    def test_a_picture_that_a_person_picked_counts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Only the names of Cloudflare and Anubis made a pass, so what a person did for any
        other product was thrown away. The site had let them in, and that is what counts."""
        stored = [{**self.PASSED, "name": "seen"}]
        gone = (
            BrowserCookie(".site.test", "vb_pass", "by-hand", 0.0),
            BrowserCookie(".elsewhere.test", "other", "x", 0.0),
        )
        self._stage(monkeypatch, [VISIT_BLOCKER_BODY], stored, session=gone)
        result = CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/novel", profile_dir=tmp_path
        )
        assert result.cleared and result.passed and not result.pending
        assert result.cookies == {"seen": "by-hand", "vb_pass": "by-hand"}

    def test_a_site_that_let_the_address_in_needs_no_cookie(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        self._stage(monkeypatch, [STACKPROTECT_BODY], [])
        result = CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/novel", profile_dir=tmp_path
        )
        assert result.cleared and result.cookies == {}

    def test_the_window_has_a_profile_of_its_own(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # A clearance the site no longer takes stays in the one kept for the address, and
        # would be read as the one the person just earned.
        asked, captured = self._stage(monkeypatch, [CHALLENGE], [self.PASSED])
        CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        profile = asked[0]["profile"]
        assert profile != tmp_path
        assert f"--user-data-dir={profile}" in captured["argv"]
        assert not profile.exists()

    @pytest.mark.parametrize("let_in", [False, None])
    @pytest.mark.parametrize(
        "stored",
        [
            [],
            # Sent with the challenge page itself, to everybody.
            [{"name": "__cf_bm", "value": "x", "domain": ".site.test", "expires": 0}],
            [{**PASSED, "name": "anp-anubis-cookie-verification"}],
            # The widget in the check comes from another site, which may keep one too.
            [{**PASSED, "domain": ".challenges.test"}],
        ],
    )
    def test_a_window_closed_before_the_check_was_passed_earned_nothing(
        self,
        stored: List[Dict[str, Any]],
        let_in: Optional[bool],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        self._stage(monkeypatch, [CHALLENGE], stored, let_in=let_in)
        result = CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert not result.cleared

    @pytest.mark.parametrize(
        "name", ["anp-anubis-auth", "techaro.lol-anubis-auth-347ddb4a", "shop-auth"]
    )
    def test_a_pass_of_anubis_counts(
        self, name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        stored = [
            {**self.PASSED, "name": name},
            {**self.PASSED, "name": "shop-cookie-verification"},
        ]
        self._stage(monkeypatch, [ANUBIS_BODY], stored)
        result = CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared and result.cookies[name] == "by-hand"

    def test_a_clearance_of_the_host_the_visitor_was_moved_to_counts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        moved = {**self.PASSED, "domain": "www.site.test"}
        self._stage(monkeypatch, [CHALLENGE], [moved])
        result = CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared

    def test_the_window_leaves_by_the_address_of_the_requests(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        asked, _ = self._stage(monkeypatch, [CHALLENGE], [self.PASSED])
        CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path, proxy="socks5h://127.0.0.1:9050"
        )
        assert asked[0]["proxy"] == "socks5://127.0.0.1:9050"


class TestBeingCancelled:
    """A challenge holds the browser for minutes, and the caller may be long gone."""

    @pytest.mark.parametrize(
        "reading,mode",
        [
            ("solve", "headless"),
            ("solve", "auto"),
            ("render", "headless"),
            ("render", "headed"),
            ("render", "auto"),
        ],
    )
    def test_a_challenge_nobody_waits_for_any_more_is_left(
        self, reading: str, mode: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        cancelled = threading.Event()
        answer = scripted([CHALLENGE])

        def handler(message: Dict[str, Any]) -> Any:
            if "outerHTML" in str(message["params"]):
                cancelled.set()
            return answer(message)

        captured = install_cdp(monkeypatch, handler)
        solver = CdpSolver(executable="/usr/bin/chrome", mode=mode, settle=0.0)
        started = time.monotonic()
        with pytest.raises(Aborted):
            getattr(solver, reading)(
                "https://site.test/", profile_dir=tmp_path, timeout=30.0, signal=cancelled
            )
        assert time.monotonic() - started < 5.0
        # Every browser that was started was closed, and no page was read after the
        # cancel: `auto` must not take the abort for a failed attempt and open a window.
        assert all(process.returncode == 0 for process in captured["processes"])
        read = [str(m["params"]) for sock in captured["sockets"] for m in sock.sent]
        assert sum("outerHTML" in params for params in read) == 1

    def test_a_cancelled_call_starts_no_browser(self, monkeypatch: pytest.MonkeyPatch):
        cancelled = threading.Event()
        cancelled.set()
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        with pytest.raises(Aborted):
            CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
                "https://site.test/", signal=cancelled
            )
        assert "processes" not in captured


class TestTheHonestUserAgent:
    def test_headless_launches_under_a_corrected_user_agent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE], user_agent=HEADLESS_UA))
        CdpSolver(executable="/usr/bin/chrome", headless=True, settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert f"--user-agent={HEADED_UA}" in captured["argv"]
        assert "Headless" not in " ".join(captured["argv"])

    def test_it_is_read_once_per_process(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # One throwaway launch to learn the string, then never again — it is a property
        # of the build, and paying a browser start per solve to re-read it is waste.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE], user_agent=HEADLESS_UA))
        solver = CdpSolver(executable="/usr/bin/chrome", headless=True, settle=0.0)

        solver.solve("https://site.test/", profile_dir=tmp_path)
        solver.solve("https://site.test/", profile_dir=tmp_path)

        assert len(captured["processes"]) == 3, "one probe launch, then one browser per solve"

    def test_a_headed_render_reads_nothing_and_sets_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))
        CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).render(
            "https://site.test/", profile_dir=tmp_path
        )
        assert len(captured["processes"]) == 1
        assert not any(a.startswith("--user-agent=") for a in captured["argv"])

    def test_the_hidden_half_of_auto_is_corrected_too(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # `headless=False` means `auto`, which starts hidden. The User-Agent was still
        # decided by the boolean, so that attempt announced itself as HeadlessChrome.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE], user_agent=HEADLESS_UA))
        CdpSolver(executable="/usr/bin/chrome", headless=False, settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "--headless=new" in captured["argv"]
        assert f"--user-agent={HEADED_UA}" in captured["argv"]


class TestDrawingWebGL:
    """A hidden Chrome without a graphics card has no WebGL, and Mesa can draw it one.

    Found live, in a container: three hosts sent such a browser back to the box of their check
    after every press, and let the same one in once Mesa drew its WebGL.
    """

    MESA = ["--use-angle=gl-egl", "--ignore-gpu-blocklist"]

    @staticmethod
    def _stage(
        monkeypatch: pytest.MonkeyPatch,
        webgl: Callable[[List[str]], bool],
        platform: str = "linux",
    ) -> Dict[str, Any]:
        """A machine on which a browser started with *argv* has WebGL where *webgl* says so."""
        found: List[Dict[str, Any]] = []
        rest = scripted([CLEARED_PAGE], user_agent=HEADLESS_UA)

        def handle(message: Dict[str, Any]) -> Any:
            expression = str((message.get("params") or {}).get("expression") or "")
            if message["method"] == "Runtime.evaluate" and "getContext" in expression:
                captured = found[0]
                captured.setdefault("looks", []).append(list(captured["argv"]))
                return {"result": {"value": webgl(captured["argv"])}}
            return rest(message)

        monkeypatch.setattr("scraper.cdp.sys.platform", platform)
        found.append(install_cdp(monkeypatch, handle))
        return found[0]

    def _started_with_mesa(self, captured: Dict[str, Any]) -> bool:
        return all(flag in captured["argv"] for flag in self.MESA)

    def test_a_browser_without_webgl_is_started_with_mesas(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        caplog.set_level("INFO", logger="scraper.cdp")
        captured = self._stage(monkeypatch, lambda argv: "--use-angle=gl-egl" in argv)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0)
        solver.solve("https://site.test/", profile_dir=tmp_path)
        assert self._started_with_mesa(captured)
        assert len(captured["processes"]) == 3, "a look, a look with the flags, and the solve"
        assert "started with Mesa's" in caplog.text
        solver.solve("https://site.test/", profile_dir=tmp_path)
        assert len(captured["processes"]) == 4, "it is looked at once"
        assert self._started_with_mesa(captured)

    def test_a_browser_that_has_webgl_is_left_as_it_is(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = self._stage(monkeypatch, lambda argv: True)
        CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert not self._started_with_mesa(captured)
        assert len(captured["processes"]) == 2, "the look costs no browser of its own"

    def test_where_mesa_does_not_help_it_is_said_and_not_used(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        # Mesa is not installed. The flags would do nothing, and the failure that follows at
        # a site names no cause, so this is the one place that can.
        captured = self._stage(monkeypatch, lambda argv: False)
        solver = CdpSolver(executable="/usr/bin/chrome", settle=0.0)
        solver.solve("https://site.test/", profile_dir=tmp_path)
        solver.solve("https://site.test/", profile_dir=tmp_path)
        assert not self._started_with_mesa(captured)
        said = [r for r in caplog.records if "libgl1-mesa-dri" in r.getMessage()]
        assert len(said) == 1 and said[0].levelname == "WARNING"

    def test_only_linux_is_looked_at(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # Windows has a software renderer of its own, and the same check passed with it.
        captured = self._stage(monkeypatch, lambda argv: False, platform="win32")
        CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "looks" not in captured and not self._started_with_mesa(captured)

    @pytest.mark.parametrize(
        "own",
        ["--use-angle=vulkan", "--use-gl=egl", "--disable-gpu", "--enable-unsafe-swiftshader"],
    )
    def test_a_renderer_the_caller_chose_is_theirs(
        self, own: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = self._stage(monkeypatch, lambda argv: False)
        CdpSolver(executable="/usr/bin/chrome", settle=0.0, args=[own]).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "looks" not in captured and not self._started_with_mesa(captured)
        assert own in captured["argv"]

    @pytest.mark.parametrize("asked,platform", [(True, "win32"), (False, "linux")])
    def test_what_was_asked_for_is_done_without_a_look(
        self, asked: bool, platform: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        captured = self._stage(monkeypatch, lambda argv: False, platform=platform)
        CdpSolver(executable="/usr/bin/chrome", settle=0.0, software_gl=asked).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert "looks" not in captured
        assert self._started_with_mesa(captured) is asked

    def test_a_window_keeps_chromes_own_choice(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Only the hidden browser was looked at, so only it is changed.
        monkeypatch.setattr("scraper.cdp.has_display", lambda: True)
        captured = self._stage(monkeypatch, lambda argv: False)
        CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0, software_gl=True).render(
            "https://site.test/", profile_dir=tmp_path
        )
        assert not self._started_with_mesa(captured)

    def test_a_browser_that_cannot_be_asked_is_started_as_before(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        def broken(argv: List[str]) -> bool:
            raise RuntimeError("no page to ask")

        captured = self._stage(monkeypatch, broken)
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.cleared and not self._started_with_mesa(captured)
        assert f"--user-agent={HEADED_UA}" in captured["argv"], "what it did say is still used"


class TestWhatTheSolverDeclares:
    def test_only_a_headed_solver_says_a_person_can_reach_it(self):
        # Headless is the default, so the interactive budget is opt-in: it is bought
        # by asking for a window, which is the only thing a person can reach into.
        assert not CdpSolver(executable="/x").interactive
        assert CdpSolver(executable="/x", headless=False).interactive

    def test_the_clearance_binds_to_chrome(self):
        # Both bundled solvers drive Chrome, so replaying their cookies over anything
        # else presents a contradiction the binding exists to catch.
        assert CdpSolver(executable="/x").impersonation == "chrome"
        assert BrowserSolver.impersonation == "chrome"

    def test_a_solver_that_cannot_render_says_so_rather_than_returning_an_empty_page(self):
        with pytest.raises(TierUnavailable):
            BrowserSolver().render("https://site.test/")


class TestTheDependency:
    def test_a_missing_websockets_names_the_extra(self, monkeypatch: pytest.MonkeyPatch):
        # Unmarked in pyproject, unlike the browser extra, because this is the driver
        # that has to work on every Python this package supports.
        import scraper.wire as wire

        def no_websockets() -> Any:
            raise MissingDependency("cdp", "driving a browser over CDP")

        monkeypatch.setattr(wire, "connect", no_websockets)
        with pytest.raises(MissingDependency, match=r"lncrawl-scraper\[cdp\]"):
            WsClient("ws://127.0.0.1:9333/x")

    def test_chrome_is_driven_without_it(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # A pipe is the standard library's. Only Firefox, which offers a WebSocket and
        # nothing else, still needs the extra.
        captured = install_cdp(monkeypatch, scripted([CLEARED_PAGE]))

        def no_websockets() -> Any:
            raise MissingDependency("cdp", "driving a browser over a debugging protocol")

        monkeypatch.setattr("scraper.wire.connect", no_websockets)
        result = CdpSolver(executable="/usr/bin/chrome", settle=0.0).solve(
            "https://site.test/", profile_dir=tmp_path
        )
        assert result.user_agent
        assert "url" not in captured

    def test_no_executable_anywhere_says_what_to_pass(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("scraper.cdp.pick_chromium", lambda: None)
        with pytest.raises(Exception, match="was found on this machine"):
            CdpSolver().solve("https://site.test/")


class TestSayingWhyTheWindowOpened:
    """A browser appearing with nothing said about it reads as the app misbehaving.

    The announcement belongs to whoever opens the window. The tier that grants the budget
    cannot know when that happens — an `auto` solver shows one only after the unattended
    attempt fails, and usually never does — so saying it from there was a guess.
    """

    def test_a_challenge_in_a_render_announces_the_window(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog
    ):
        import logging

        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        install_cdp(monkeypatch, scripted([CHALLENGE, CLEARED_PAGE]))
        # At the level an application that configures no logging still prints. The window of a
        # solve is announced where it is opened; see test_window.
        with caplog.at_level(logging.WARNING):
            CdpSolver(executable="/usr/bin/chrome", mode="headed", settle=0.0).render(
                "https://site.test/", profile_dir=tmp_path
            )
        assert any("browser window has opened" in r.getMessage() for r in caplog.records), (
            caplog.text
        )

    def test_a_hidden_solve_says_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog
    ):
        import logging

        install_cdp(monkeypatch, scripted([CLEARED_PAGE], user_agent=HEADLESS_UA))
        with caplog.at_level(logging.INFO):
            CdpSolver(executable="/usr/bin/chrome", mode="headless", settle=0.0).solve(
                "https://site.test/", profile_dir=tmp_path
            )
        # Nothing was shown, so telling someone to go and click would be a lie.
        assert not any("browser window has opened" in r.getMessage() for r in caplog.records)


class TestARenderThatWasRefused:
    LIMITED = "<html><title>Too many requests</title><p>Slow down</p></html>"

    def render(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        page: str,
        status: int,
        wait_for: Optional[str],
    ) -> str:
        monkeypatch.setattr("scraper.cdp._RENDER_POLL", 0.0)
        install_cdp(monkeypatch, scripted([page], status=status, selector=False))
        return CdpSolver(executable="/usr/bin/chrome", settle=0.0).render(
            "https://site.test/", wait_for=wait_for, profile_dir=tmp_path, timeout=0.05
        )

    def test_a_selector_that_never_came_brings_the_refusal_along(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """The selector was looked at, and changed, for a site that was asked too much."""
        with pytest.raises(RenderError, match="#toc never appeared .* HTTP 429") as failed:
            self.render(monkeypatch, tmp_path, self.LIMITED, 429, "#toc")
        assert failed.value.refusal is not None
        assert failed.value.refusal.layer is Layer.BEHAVIOURAL
        assert not failed.value.pending

    @pytest.mark.parametrize(
        "status,said", [(200, ""), (404, " on a page that came with HTTP 404")]
    )
    def test_a_page_that_was_not_refused_brings_none(
        self, status: int, said: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        with pytest.raises(RenderError) as failed:
            self.render(monkeypatch, tmp_path, SHELL, status, "#toc")
        assert failed.value.refusal is None
        assert f"#toc never appeared{said}" in str(failed.value)
        assert ("HTTP" in str(failed.value)) is bool(said)

    def test_a_refusal_comes_back_with_its_status(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Without a selector the solver cannot know what was wanted. Who asked judges the page.
        page = self.render(monkeypatch, tmp_path, self.LIMITED, 429, None)
        assert isinstance(page, RenderedPage) and page.status == 429

    def test_the_check_of_another_product_is_not_handed_on(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # Only Cloudflare's marks and a captcha were looked for. This one runs by itself.
        page = "<html><script src='/.well-known/ddos-guard/id/x'></script></html>"
        assert diagnose(status=403, body=page).action is Action.SOLVE
        with pytest.raises(RenderError, match="still a challenge") as failed:
            self.render(monkeypatch, tmp_path, page, 403, None)
        assert failed.value.pending
