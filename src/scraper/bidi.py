"""Driving Firefox over WebDriver BiDi.

A second browser is not variety for its own sake. ``ScraperConfig.profile()`` has to
make every request present the fingerprint the clearance was earned under, so a
Chrome-only solver forces chrome impersonation everywhere the moment one is configured
— and over a 150-host sweep firefox won four hosts against chrome and lost none. A
Firefox solver declares ``impersonation = "firefox"`` and the trade disappears.

It also clears marginally more: over the same 46 challenged hosts, 29 against Chrome's
28, and faster. Read that as a tie rather than a win — the two disagree on seven hosts,
four to Firefox and three to Chrome, so neither backend dominates and the union clears
more than either. The impersonation above is the reason to prefer this one.

**Firefox does not speak CDP as a supported path.** Mozilla's implementation was always
a partial Puppeteer-targeted subset and is deprecated in favour of WebDriver BiDi, the
W3C standard. So this is a second command vocabulary, not a second client: the
transport in :mod:`scraper.wire` is shared with :mod:`scraper.cdp` unchanged.

| need | this module (BiDi) | :mod:`scraper.cdp` |
| --- | --- | --- |
| session | ``session.new`` + ``browsingContext.getTree`` | ``Target.attachToTarget`` |
| navigate | ``browsingContext.navigate`` | ``Page.navigate`` |
| evaluate | ``script.evaluate`` | ``Runtime.evaluate`` |
| cookies | ``storage.getCookies`` | ``Storage.getCookies`` |

**One cost is real and worth stating plainly.** A WebDriver session sets
``navigator.webdriver`` to true — the spec requires it, and ``dom.webdriver.enabled =
false`` does not override it while a session is open. Measured both ways over the 46
challenged hosts: **10 cleared with the property visible, 29 with it hidden.** So it is
worth nineteen hosts rather than all of them — ten sites challenge without reading it,
and none cleared only when it was visible. Chrome has a launch flag that stops Blink
emitting the property at all; Firefox has
no equivalent, so the only lever is a preload script deleting it before page scripts
run. That is patching a surface value rather than not emitting one, which is a weaker
footing than the Chrome backend's — a site reading the prototype descriptor rather than
the property would see through it. It holds against the corpus today.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from .browser import (
    PAGE_CONTENT,
    PAGE_STATUS,
    PERSON_AFTER,
    BrowserCookie,
    BrowserSolver,
    RenderedPage,
    Showing,
    SolveError,
    SolveResult,
    SolverUnavailable,
    StillUp,
    browser_slot,
    calls_of,
    chrome_proxy,
    cookie_hosts,
    has_display,
    look_at,
    raise_window,
    resolve_mode,
    showing,
    site_cookies,
    unattended_budget,
    what_it_held,
    worth_a_window,
)
from .browsers import pick_firefox
from .utils.signals import AbortSignal, holding, pause
from .wire import NotStarted, ProtocolError, WsClient, cannot_start

logger = logging.getLogger(__name__)

_RENDER_POLL = 0.25
_PORT_FILE = "WebDriverBiDiServer.json"
_PORT_WAIT = 45.0
"""Longer than Chrome's. A fresh Firefox profile does more work on first start."""

_CLOSE_WAIT = 5.0

_HIDE_WEBDRIVER = "() => { delete Object.getPrototypeOf(navigator).webdriver; }"
"""Run before every page's own scripts. See the module docstring for why this exists
and why it is the weakest part of this backend."""


def firefox_prefs(proxy: Optional[str]) -> str:
    """The ``user.js`` a solving profile starts with.

    Firefox takes its proxy from preferences rather than from a command line, which is
    the one place this backend cannot borrow Chrome's approach. The credential rule is
    borrowed though — :func:`~scraper.browser.chrome_proxy` refuses a URL carrying any,
    and it is refused here for the same reason: Firefox would prompt for them, which no
    unattended solve can answer, so the browser would leave by an address the requests
    replaying its clearance will not use.
    """
    lines = [
        # A WebDriver session is not a reason to hand the page a banner, and the
        # notification is one more thing that differs from an ordinary visit.
        'user_pref("browser.shell.checkDefaultBrowser", false);',
        'user_pref("browser.startup.homepage_override.mstone", "ignore");',
        'user_pref("datareporting.policy.dataSubmissionEnabled", false);',
        # WebRTC, for the reason every solver here disables it: a STUN request reports
        # the host's real address even when every HTTP request goes through the proxy.
        'user_pref("media.peerconnection.enabled", false);',
        # A run killed partway leaves the profile looking crashed. Firefox then opens on
        # its Troubleshoot Mode question or a page offering the old tabs, and both wait
        # for a person while the solve waits for the browser.
        'user_pref("toolkit.startup.max_resumed_crashes", -1);',
        'user_pref("browser.sessionstore.resume_from_crash", false);',
    ]
    usable = chrome_proxy(proxy or "")
    if usable:
        scheme, _, hostport = usable.partition("://")
        host, _, port = hostport.rpartition(":")
        lines.append('user_pref("network.proxy.type", 1);')
        if scheme.startswith("socks"):
            lines.append(f'user_pref("network.proxy.socks", "{host}");')
            lines.append(f'user_pref("network.proxy.socks_port", {port});')
            lines.append(
                f'user_pref("network.proxy.socks_version", {5 if scheme == "socks5" else 4});'
            )
            # Resolve at the proxy, which is what socks5h asked for and what an exit
            # is for: a name resolved locally leaks the lookup past the proxy.
            lines.append('user_pref("network.proxy.socks_remote_dns", true);')
        else:
            for key in ("http", "ssl"):
                lines.append(f'user_pref("network.proxy.{key}", "{host}");')
                lines.append(f'user_pref("network.proxy.{key}_port", {port});')
    return "\n".join(lines) + "\n"


class FirefoxBackend:
    """One running Firefox, and the BiDi vocabulary for what a solve needs."""

    def __init__(
        self,
        executable: str,
        *,
        headless: bool,
        profile_dir: Path,
        proxy: Optional[str],
        extra: List[str],
    ) -> None:
        self._client: Optional[WsClient] = None
        self._context = ""
        self._user_agent = ""

        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "user.js").write_text(firefox_prefs(proxy), encoding="utf-8")

        argv = [executable, "--remote-debugging-port", "0", "--profile", str(profile_dir)]
        if headless:
            argv.append("--headless")
        # --no-remote keeps this out of an already-running Firefox on a desktop, where
        # a second launch would otherwise hand its arguments to the first and exit.
        argv.extend(["--no-remote", *extra, "about:blank"])

        port_file = profile_dir / _PORT_FILE
        try:
            port_file.unlink()
        except OSError:
            pass

        try:
            self._proc = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise NotStarted(cannot_start(executable, exc)) from exc
        try:
            self._client = WsClient(self._await_endpoint(port_file))
        except BaseException:
            self.close()
            raise

    def _await_endpoint(self, port_file: Path) -> str:
        """Where to connect, from the file Firefox writes once BiDi is listening.

        Symmetric with Chrome's ``DevToolsActivePort`` despite the different name, so
        neither backend has to read stderr — which would otherwise have to be kept
        drained, since a browser filling the pipe blocks.
        """
        deadline = time.monotonic() + _PORT_WAIT
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise NotStarted(f"the browser exited immediately (status {self._proc.returncode})")
            try:
                published = json.loads(port_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                published = None
            if isinstance(published, dict) and published.get("ws_port"):
                host = published.get("ws_host") or "127.0.0.1"
                return f"ws://{host}:{published['ws_port']}/session"
            time.sleep(0.05)
        raise NotStarted(f"the browser did not report a BiDi port within {_PORT_WAIT:.0f}s")

    def bring_to_front(self) -> None:
        """Ask the browser to raise its own window.

        Specified to change the system visibility state rather than merely switch tab, and
        the only mechanism with any chance on Wayland, where a client cannot take focus
        and can only be given it. The spec allows `unsupported operation` when the
        platform cannot comply, so failure here is expected rather than exceptional.
        """
        try:
            self._rpc.send("browsingContext.activate", {"context": self._context})
        except Exception:  # noqa: BLE001
            logger.debug("browsingContext.activate was refused", exc_info=True)

    @property
    def pid(self) -> Optional[int]:
        """The browser process, so a caller can address its window."""
        return getattr(self._proc, "pid", None)

    @property
    def _rpc(self) -> WsClient:
        if self._client is None:
            raise ProtocolError("the browser connection is closed")
        return self._client

    def attach(self) -> None:
        """Open the session and take the tab Firefox already has."""
        result = self._rpc.send("session.new", {"capabilities": {}})
        capabilities = result.get("capabilities") or {}
        # Answered here rather than by evaluating navigator.userAgent later: it costs
        # no page, and the clearance is bound to this exact string.
        self._user_agent = str(capabilities.get("userAgent") or "")

        self._rpc.send("script.addPreloadScript", {"functionDeclaration": _HIDE_WEBDRIVER})

        contexts = self._rpc.send("browsingContext.getTree").get("contexts") or []
        self._context = str(contexts[0].get("context") or "") if contexts else ""
        if not self._context:
            created = self._rpc.send("browsingContext.create", {"type": "tab"})
            self._context = str(created.get("context") or "")
        if not self._context:
            raise ProtocolError("the browser opened no page to drive")

    def navigate(self, url: str, *, timeout: float, signal: Optional[AbortSignal] = None) -> None:
        try:
            self._rpc.send(
                "browsingContext.navigate",
                {"context": self._context, "url": url, "wait": "complete"},
                timeout=timeout,
                signal=signal,
            )
        except ProtocolError:
            # A challenge page often never reaches "complete" — it reloads itself
            # partway. The poll loop is what decides whether the solve worked, so a
            # navigation that gave up is not on its own a failure.
            logger.debug("navigation to %s did not settle; polling anyway", url, exc_info=True)

    def evaluate(self, expression: str, *, timeout: float = 30.0) -> Any:
        result = self._rpc.send(
            "script.evaluate",
            {
                "expression": expression,
                "target": {"context": self._context},
                "awaitPromise": True,
            },
            timeout=timeout,
        )
        if result.get("type") != "success":
            return None
        return (result.get("result") or {}).get("value")

    def content(self) -> Optional[str]:
        """The page's HTML as it stands now, or ``None`` while the browser is still reading it."""
        found = self.evaluate(PAGE_CONTENT)
        return None if found is None else str(found)

    def user_agent(self) -> str:
        return self._user_agent

    def has(self, selector: str) -> bool:
        return bool(self.evaluate(f"!!document.querySelector({json.dumps(selector)})"))

    def cookies(self, url: str) -> Tuple[Dict[str, str], float]:
        """The cookies for *url*, and for where the page ended if that is the same site."""
        raw = self._rpc.send("storage.getCookies").get("cookies") or []
        found: List[BrowserCookie] = []
        for cookie in raw:
            name = str(cookie.get("name") or "")
            if not name:
                continue
            # BiDi wraps a cookie value as {"type": "string", "value": …} rather than
            # handing back a bare string the way CDP does.
            value = cookie.get("value")
            found.append(
                BrowserCookie(
                    domain=str(cookie.get("domain") or ""),
                    name=name,
                    value=str(value.get("value", "") if isinstance(value, dict) else value or ""),
                    expires=float(cookie.get("expiry") or 0),
                )
            )
        return site_cookies(found, cookie_hosts(url, self.location()))

    def status(self) -> int:
        """The HTTP status of the page the browser is on, or ``0`` if it does not say."""
        found = self.evaluate(PAGE_STATUS)
        return found if isinstance(found, int) else 0

    def location(self) -> str:
        """The address of the page the browser is on now, wherever it was sent."""
        return str(self.evaluate("location.href") or "")

    def close(self) -> None:
        """Shut the browser down, and never let failing to mask a finished solve.

        ``browser.close`` and not ``session.end``, which leaves Firefox running: every
        solve then waited out the grace period and killed it, and Firefox counted each
        of those as a crash."""
        if self._client is not None:
            try:
                self._client.send("browser.close", timeout=_CLOSE_WAIT)
            except Exception:  # noqa: BLE001 - the signal below is the real guarantee
                logger.debug("the browser refused browser.close", exc_info=True)
            self._client.close()
            self._client = None
        try:
            self._proc.wait(timeout=_CLOSE_WAIT)
        except Exception:  # noqa: BLE001
            for stop in (self._proc.terminate, self._proc.kill):
                try:
                    stop()
                    self._proc.wait(timeout=_CLOSE_WAIT)
                    break
                except Exception:  # noqa: BLE001 - a frozen build has no shell to fall back on
                    logger.debug("the browser did not stop when asked", exc_info=True)


class BidiSolver(BrowserSolver):
    """Solves by driving Firefox over WebDriver BiDi.

    Not the default — :class:`~scraper.cdp.CdpSolver` is — but a real alternative
    rather than a fallback. Choosing it makes ``firefox`` the impersonation profile for
    every request, which is the profile that measured best on the corpus and which a
    Chrome solver otherwise rules out.

    Args:
        executable: Path to Firefox. Looked up on ``PATH`` when omitted, which finds a
            Linux install and generally not a macOS or Windows one.
        headless: ``True`` by default, as with the Chrome solver.
        mode: When a window may open, as with the Chrome solver.
        args: Extra command-line flags, appended after the defaults.
        settle: Seconds to let a page run before first reading it.
    """

    name = "bidi"
    impersonation = "firefox"
    engine = "firefox"
    cancellable = True

    def __init__(
        self,
        *,
        executable: Optional[str] = None,
        headless: bool = True,
        mode: Optional[str] = None,
        args: Optional[List[str]] = None,
        settle: float = 3.0,
    ) -> None:
        self._executable = executable
        self._extra = list(args or [])
        self._settle = settle
        self._lock = threading.Lock()
        # `headless=True` is a floor, not a preference: it means never put a window on
        # screen, so it also rules out asking a person. Only an explicitly headed solver
        # may fall back to one, and even then it starts hidden.
        self.mode = resolve_mode(mode, headless)
        self.interactive = self.mode != "headless" and has_display()

    def solve(
        self,
        url: str,
        *,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
        signal: Optional[AbortSignal] = None,
    ) -> SolveResult:
        with browser_slot(self.engine, signal=signal), holding(self._lock, signal):
            if self.mode == "headless" or not self.interactive:
                return self._attempt(
                    url, proxy, profile_dir, headless=True, timeout=timeout, signal=signal
                )
            if self.mode == "headed":
                return self._attempt(
                    url,
                    proxy,
                    profile_dir,
                    headless=False,
                    timeout=timeout,
                    show=True,
                    signal=signal,
                )

            # auto: unattended first. Over 46 challenged hosts a corrected headless
            # browser cleared everything a headed one did, so a window up front spends a
            # person's attention to buy nothing. It earns its place only when the solver
            # has already failed and someone else could answer.
            deadline = time.monotonic() + timeout
            try:
                result = self._attempt(
                    url,
                    proxy,
                    profile_dir,
                    headless=True,
                    timeout=unattended_budget(timeout),
                    person_after=PERSON_AFTER,
                    signal=signal,
                )
                if result.cleared or not worth_a_window(result.refusal):
                    return result
            except SolveError as error:
                logger.debug("no hidden visit of %s, so a window follows: %s", url, error)

            remaining = max(1.0, deadline - time.monotonic())
            return self._attempt(
                url,
                proxy,
                profile_dir,
                headless=False,
                timeout=remaining,
                show=True,
                signal=signal,
            )

    def _attempt(
        self,
        url: str,
        proxy: Optional[str],
        profile_dir: Optional[Path],
        *,
        headless: bool,
        timeout: float,
        show: bool = False,
        person_after: Optional[float] = None,
        signal: Optional[AbortSignal] = None,
    ) -> SolveResult:
        """One visit of the browser. *person_after* is as with the Chrome solver."""
        with self._browser(proxy, profile_dir, headless=headless) as browser:
            started = time.monotonic()
            deadline = started + timeout
            browser.attach()
            browser.navigate(url, timeout=timeout, signal=signal)
            if show:
                self._announce(browser, url, timeout)
            while True:
                pause(self._settle, signal)
                seen = look_at(browser, url)
                if not seen.pending or time.monotonic() >= deadline:
                    break
                if seen.wants_person and person_after is not None:
                    if time.monotonic() - started >= person_after:
                        break
            user_agent = browser.user_agent()

        if not user_agent:
            raise SolveError(
                "the browser did not report a User-Agent; the clearance is bound to it "
                "and cannot be replayed without it"
            )
        return SolveResult(
            seen.cookies,
            user_agent,
            seen.expires_at,
            seen.passed,
            seen.pending,
            seen.wants_person,
            seen.refusal,
        )

    def render(
        self,
        url: str,
        *,
        wait_for: Optional[str] = None,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
        signal: Optional[AbortSignal] = None,
    ) -> str:
        with browser_slot(self.engine, signal=signal), holding(self._lock, signal):
            deadline = time.monotonic() + timeout
            hidden = self.mode != "headed" or not self.interactive
            # `auto` starts hidden, as in solve, and only a challenge is worth a window. A page
            # that never shows *wait_for* has nothing in it for a person to answer.
            patience = unattended_budget(timeout) if hidden and self.interactive else None
            html = self._render(
                url,
                wait_for,
                proxy,
                profile_dir,
                headless=hidden,
                timeout=timeout,
                patience=patience,
                signal=signal,
            )
            if isinstance(html, StillUp) and patience is not None:
                remaining = max(1.0, deadline - time.monotonic())
                html = self._render(
                    url,
                    wait_for,
                    proxy,
                    profile_dir,
                    headless=False,
                    timeout=remaining,
                    signal=signal,
                )

        if isinstance(html, StillUp):
            raise html.error(url, timeout)
        return html

    def _render(
        self,
        url: str,
        wait_for: Optional[str],
        proxy: Optional[str],
        profile_dir: Optional[Path],
        *,
        headless: bool,
        timeout: float,
        patience: Optional[float] = None,
        signal: Optional[AbortSignal] = None,
    ) -> Union[str, StillUp]:
        """The page once it is ready, or that the challenge itself is still up.

        Args:
            patience: Seconds a challenge gets before it is left to a person, or less for one
                that asks for a person. A page that is merely slow keeps the whole *timeout*.
        """
        with self._browser(proxy, profile_dir, headless=headless) as browser:
            started = time.monotonic()  # *timeout* bounds the whole call, as in solve
            browser.attach()
            browser.navigate(url, timeout=timeout, signal=signal)
            if wait_for is None:
                pause(self._settle, signal)
            announced = headless
            shown = Showing()
            while True:
                # Asked before the page is read. The other way round, a page that fills in
                # between the two is returned as it was while it was still empty.
                there = wait_for is None or browser.has(wait_for)
                content = browser.content()
                if content is None:
                    # Still arriving, so it is neither the page nor a check yet. `look_at` has
                    # what was returned from here before this was asked.
                    if time.monotonic() - started >= timeout:
                        break
                    pause(_RENDER_POLL, signal)
                    continue
                shown = showing(browser, url, content)
                if there and not shown.up:
                    return RenderedPage(
                        content,
                        browser.location(),
                        status=shown.status,
                        calls=calls_of(browser),
                    )
                elapsed = time.monotonic() - started
                if shown.check and not announced:
                    # Only now. A window for every page of a book must not take the focus.
                    self._announce(browser, url, timeout - elapsed)
                    announced = True
                limit = patience if shown.check and patience is not None else timeout
                if shown.wants_person and patience is not None:
                    limit = min(patience, PERSON_AFTER)
                if elapsed >= limit:
                    break
                pause(_RENDER_POLL, signal)
            # While the browser is open. Whoever chose the selector chooses the next one
            # from what the page did hold, and otherwise finds out one timeout at a time.
            held = what_it_held(browser) if wait_for and not shown.check else ""

        if shown.check:
            return shown.still_up()
        raise shown.error(url, timeout, wait_for, held)

    def _announce(self, browser: FirefoxBackend, url: str, timeout: float) -> None:
        """Put the window in front of somebody, and say what it is for."""
        # A warning, because an application that shows no logs still prints those, and a
        # window nobody was told about gets closed instead of answered.
        logger.warning(
            "A browser window has opened for %s — solve the challenge in it. Waiting up to %.0fs.",
            url,
            timeout,
        )
        # Ask the browser to raise itself first — the only route with any chance on
        # Wayland — then the platform, which wins where the window manager refuses a focus
        # change the browser requested for itself.
        browser.bring_to_front()
        raise_window(self._executable, browser.pid)

    def close(self) -> None:
        """Nothing outlives a call, so there is nothing here to release."""

    # --------------------------------------------------------------------- #

    def _browser(
        self,
        proxy: Optional[str],
        profile_dir: Optional[Path],
        *,
        headless: bool,
    ) -> "_Session":
        executable = self._resolve_executable()
        # Settled before the browser starts, as in the Chrome backend: a proxy it
        # cannot use is not worth launching one to discover.
        chrome_proxy(proxy or "")
        return _Session(
            executable=executable,
            headless=headless,
            profile_dir=profile_dir,
            proxy=proxy,
            extra=self._extra,
        )

    def _resolve_executable(self) -> str:
        if self._executable:
            return self._executable
        found = pick_firefox()
        if found:
            self._executable = found
            return found
        raise SolverUnavailable("no Firefox was found on this machine")


class _Session:
    """A :class:`FirefoxBackend` and, when the caller supplied none, the profile it ran in.

    A profile directory is not optional: the BiDi port is published inside it, and the
    proxy preferences have to be written into it before launch. One is minted per call
    when the caller passes none, and removed with the browser.
    """

    def __init__(
        self,
        *,
        executable: str,
        headless: bool,
        profile_dir: Optional[Path],
        proxy: Optional[str],
        extra: List[str],
    ) -> None:
        self._executable = executable
        self._headless = headless
        self._given = profile_dir
        self._proxy = proxy
        self._extra = extra
        self._profile: Optional[Path] = None
        self._backend: Optional[FirefoxBackend] = None

    def __enter__(self) -> FirefoxBackend:
        self._profile = self._given or Path(tempfile.mkdtemp(prefix="scraper-bidi-"))
        try:
            self._backend = FirefoxBackend(
                self._executable,
                headless=self._headless,
                profile_dir=self._profile,
                proxy=self._proxy,
                extra=self._extra,
            )
        except BaseException:
            self._discard_profile()
            raise
        return self._backend

    def __exit__(self, *_: object) -> None:
        if self._backend is not None:
            self._backend.close()
            self._backend = None
        self._discard_profile()

    def _discard_profile(self) -> None:
        if self._given is None and self._profile is not None:
            shutil.rmtree(self._profile, ignore_errors=True)
        self._profile = None
