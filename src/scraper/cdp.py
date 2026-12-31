"""Driving Chrome directly, over the protocol it already speaks.

It depends on nothing outside the standard library: the browser is driven over a pair
of pipes it inherits, so no port is opened for anything else on the machine to find. It replaced
a driver library that could not be imported below Python 3.10 or from 3.14, which left
both ends of the supported range with no solver at all — a challenged origin failing
honestly rather than being solved, on exactly the interpreters the frozen builds and
the server image run.

A solve needs seven calls, counted rather than guessed: start a browser, open a page,
wait, read the HTML, evaluate an expression, read the cookies, stop. Every one is a
single CDP command. The library this replaced was fifty thousand lines, forty thousand
of them generated bindings for the rest of the protocol. Head to head over the
challenged corpus it was no better: 12 hosts cleared to 11, at the same median.

**Owning the wire buys a detection property, and it is the reason to do this rather
than wrap something.** Eagerly-enabled CDP domains are a known tell, and a
general-purpose driver has to enable them because it cannot know what its caller will
ask for next. This one does know: ``Runtime.evaluate`` and ``Page.navigate`` are
commands, not subscriptions, so neither ``Runtime.enable`` nor ``Page.enable`` is ever
sent and no domain is ever turned on. Going through a higher-level abstraction —
including Chrome's own WebDriver BiDi, which is implemented over CDP internally —
gives that control away.

**What this does not do** is synthesise mouse, scroll or keystroke dynamics. Behaviour
is :mod:`scraper.pacing`'s job and stays there. The one exception is asked for by name:
with ``tick=True`` the box of a check is pressed, once or twice, and :mod:`scraper.tick`
says why that is worth an exception and what was measured.

The split into a transport, a backend and a solver was not premature: the transport is
:mod:`scraper.wire`, and :mod:`scraper.bidi` drives Firefox over it without changing a
line of it — a second vocabulary rather than a second client.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Union
from urllib.parse import urlsplit

from .browser import (
    DROPPED,
    HAS_WEBGL,
    PAGE_CONTENT,
    PAGE_STATUS,
    PERSON_AFTER,
    SOFTWARE_GL_FLAGS,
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
    honest_user_agent,
    launch_flags,
    look_at,
    on_windows,
    passes,
    raise_window,
    resolve_mode,
    showing,
    site_cookies,
    unattended_budget,
    wants_software_gl,
    what_it_held,
    worth_a_window,
    www_or_not,
)
from .browsers import pick_chromium
from .tick import Point, Ticker, box_in, check_frames, way_to
from .utils.signals import AbortSignal, holding, pause
from .window import own_profile, wait_for_person
from .wire import (
    NoAnswer,
    NotStarted,
    PageNotLoaded,
    PipeSocket,
    ProtocolError,
    WsClient,
    cannot_start,
)

logger = logging.getLogger(__name__)

_RENDER_POLL = 0.25
"""How often to ask whether a rendering page is done. Matches ``browser.py``."""

_HAND = 1.0
"""Scales the pauses of a press. The tests set it to nothing."""

_START_WAIT = 30.0
"""How long to wait for the browser to answer its first command.

Generous because it covers a cold start on a slow disk with a fresh profile, which is
the first thing that happens on a new machine and the worst case there is."""

_STILL_THERE = 5.0
"""How long a browser gets to show that it is alive once a page did not come."""

_CLOSE_WAIT = 5.0
"""How long a browser gets to exit on its own before it is signalled."""

_PIPE_FLAG = "--remote-debugging-pipe"

_RENUMBER = 'exec "$0" "$@" 3<&0 4>&1 </dev/null >/dev/null'
"""The shell line that hands the browser its pipe as descriptors 3 and 4.

The pipe arrives as the shell's own input and output, which ``subprocess`` can arrange
safely, and is copied from there. Found live, in a Debian container: the first version
passed the two ends under their own numbers and wrote ``3<&10``, and ``dash`` reads
nothing above 9 in a redirection. It answered ``Bad fd number`` and no browser started.
"""


def _require_executable(executable: str) -> None:
    """Raise the error of the operating system for an *executable* that cannot be run.

    For the shell of :data:`_RENUMBER`, which starts whether or not the browser is there
    and only then exits with status 127. Seen from here that is a browser that started and
    died, so a missing one was reported as a crash on every system but Windows.
    """
    if shutil.which(executable) is None:
        code = errno.EACCES if os.path.exists(executable) else errno.ENOENT
        raise OSError(code, os.strerror(code), executable)


def launch(argv: List[str]) -> Tuple[Any, PipeSocket]:
    """Start the browser in *argv* with a debugging pipe, and return both ends of it.

    A pipe and not ``--remote-debugging-port``; :class:`~scraper.wire.PipeSocket` says
    why. The cost is that the two platforms hand a pipe to a child differently.

    Chrome on a POSIX system reads commands on descriptor 3 and answers on 4, by
    number. ``subprocess`` can keep a descriptor open in the child and cannot renumber
    one, short of ``preexec_fn``, which is not safe in a process with other threads,
    and a shared scraper is one. So a shell does the renumbering and then becomes the
    browser, which leaves the process id the one that was started. See
    :data:`_RENUMBER`.

    Chrome on Windows has no descriptors to inherit and takes two handles by value.
    """
    if not sys.platform.startswith("win"):
        _require_executable(argv[0])
    commands_in, commands_out = os.pipe()
    replies_in, replies_out = os.pipe()
    ours = (commands_out, replies_in)
    theirs = [commands_in, replies_out]
    try:
        if sys.platform.startswith("win"):
            import msvcrt

            handles = [
                msvcrt.get_osfhandle(fd)  # pyright: ignore[reportAttributeAccessIssue]
                for fd in theirs
            ]
            for handle in handles:
                os.set_handle_inheritable(handle, True)  # pyright: ignore[reportAttributeAccessIssue]
            startup = subprocess.STARTUPINFO(  # pyright: ignore[reportAttributeAccessIssue]
                lpAttributeList={"handle_list": handles}
            )
            proc = subprocess.Popen(
                [*argv, _PIPE_FLAG, f"--remote-debugging-io-pipes={handles[0]},{handles[1]}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                startupinfo=startup,
            )
        else:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", _RENUMBER, *argv, _PIPE_FLAG],
                stdin=commands_in,
                stdout=replies_out,
                stderr=subprocess.DEVNULL,
            )
    except BaseException:
        for fd in (*ours, *theirs):
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    # The browser holds its own copies now. Keeping ours open would stop either side
    # seeing the other go away.
    for fd in theirs:
        os.close(fd)
    return proc, PipeSocket(*ours)


class ChromeBackend:
    """One running Chrome, and the CDP vocabulary for the seven things we need.

    Owns the process as well as the connection, because the two fail together: a
    browser that will not answer has to be signalled, and a socket outliving its
    process is a solve that hangs until the deadline instead of failing.
    """

    def __init__(
        self,
        executable: str,
        *,
        headless: bool,
        profile_dir: Path,
        flags: List[str],
    ) -> None:
        self._client: Optional[WsClient] = None
        self._session = ""
        self._version: Dict[str, Any] = {}

        argv = [executable, f"--user-data-dir={profile_dir}"]
        if headless:
            argv.append("--headless=new")
        # A fresh profile otherwise opens the welcome flow, and the first-run dialog
        # is modal — the page never navigates and the solve times out with no clue.
        argv.extend(["--no-first-run", "--no-default-browser-check"])
        argv.extend(flags)

        try:
            self._proc, sock = launch(argv)
        except OSError as exc:
            # Found live: an executable that had been moved got out of here as the error of
            # the operating system, which nothing takes for a browser that is missing.
            raise NotStarted(cannot_start(executable, exc)) from exc
        self._client = WsClient(sock=sock)
        try:
            self._version = self._await_browser()
        except BaseException:
            self.close()
            raise

    def _await_browser(self) -> Dict[str, Any]:
        """Wait until the browser answers, and keep what it says it is.

        The first command doubles as the readiness check. A pipe is open from the
        moment the process exists, so there is nothing to poll for the way there was
        a port file: the browser reads the command whenever it gets that far.
        """
        try:
            return self._rpc.send("Browser.getVersion", timeout=_START_WAIT)
        except ProtocolError as exc:
            if self._proc.poll() is not None:
                raise NotStarted(
                    f"the browser exited immediately (status {self._proc.returncode})"
                ) from exc
            raise NotStarted(
                f"the browser did not answer on its debugging pipe within {_START_WAIT:.0f}s"
            ) from exc

    def bring_to_front(self) -> None:
        """Ask the browser to raise its own window.

        Chromium implements this as ``WebContents::Activate`` onto the native window, so
        it is a real raise rather than a tab switch, and it is the only mechanism with any
        chance on Wayland — where a client cannot take focus and can only be given it.
        """
        try:
            self._rpc.send("Page.bringToFront", {}, session=self._session)
        except Exception:  # noqa: BLE001
            logger.debug("Page.bringToFront was refused", exc_info=True)

    @property
    def pid(self) -> Optional[int]:
        """The browser process, so a caller can address its window."""
        return getattr(self._proc, "pid", None)

    @property
    def _rpc(self) -> WsClient:
        if self._client is None:
            raise ProtocolError("the browser connection is closed")
        return self._client

    def version(self) -> Dict[str, Any]:
        """What the browser says it is, as it answered when it started."""
        return dict(self._version)

    def attach(self) -> None:
        """Take over a tab, so everything after this is scoped to one page.

        Reuses the tab the browser opened rather than adding one. Creating a second
        leaves the first sitting on the new-tab page, which is confusing in a headed
        window a person is expected to look at and solve.
        """
        targets = self._rpc.send("Target.getTargets").get("targetInfos") or []
        page = next((t for t in targets if t.get("type") == "page"), None)
        target_id = page.get("targetId") if page else None
        if not target_id:
            target_id = self._rpc.send("Target.createTarget", {"url": "about:blank"}).get(
                "targetId"
            )
        if not target_id:
            raise ProtocolError("the browser opened no page to attach to")
        # `flatten` puts session-scoped messages on this same socket, keyed by
        # sessionId, instead of wrapping them in Target.sendMessageToTarget.
        result = self._rpc.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        self._session = str(result.get("sessionId") or "")
        if not self._session:
            raise ProtocolError("the browser did not open a session on the page")

    def navigate(self, url: str, *, timeout: float, signal: Optional[AbortSignal] = None) -> None:
        try:
            result = self._rpc.send(
                "Page.navigate", {"url": url}, session=self._session, timeout=timeout, signal=signal
            )
        except NoAnswer as exc:
            # The browser answers this once the site does, so a site that keeps the connection
            # open and says nothing read as a browser that had broken. One that still says what
            # it is has not.
            self._rpc.send("Browser.getVersion", timeout=_STILL_THERE)
            raise PageNotLoaded(f"{url} did not answer within {timeout:.0f}s", "timed out") from exc
        # Page.navigate answers with the failure in the result rather than as a
        # protocol error, so a DNS miss or a refused connection is silent unless read.
        if result.get("errorText"):
            why = str(result["errorText"])
            raise PageNotLoaded(f"{url} could not be loaded: {why}", why)

    def evaluate(self, expression: str, *, timeout: float = 30.0) -> Any:
        result = self._rpc.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            session=self._session,
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            return None
        return (result.get("result") or {}).get("value")

    def check_box(self) -> Optional[Point]:
        """Where the box of a check is in the page, or ``None`` if there is none to tick.

        ``None`` too for two widgets in one page, for one whose layout is not known, and for
        one that was out of view, which is brought into view for the next look.

        Two commands of the ``DOM`` domain and neither turns it on. A script of the page could
        not answer this: Cloudflare's own page keeps the frame in a closed shadow root.
        """
        try:
            tree = self._rpc.send(
                "DOM.getDocument", {"depth": -1, "pierce": True}, session=self._session
            )
            frames = check_frames(tree.get("root") or {})
            if len(frames) != 1:
                return None
            frame = {"backendNodeId": frames[0]}
            reply = self._rpc.send("DOM.getBoxModel", frame, session=self._session)
            model = reply.get("model") or {}
            quad = model.get("border") or []
            if len(quad) < 2:
                return None
            box = box_in(
                float(quad[0]),
                float(quad[1]),
                float(model.get("width") or 0),
                float(model.get("height") or 0),
            )
            if box is None:
                return None
            view = self.evaluate("[innerWidth, innerHeight]") or [0, 0]
            if not (0 <= box[0] < float(view[0]) and 0 <= box[1] < float(view[1])):
                # A press outside the window lands on nothing.
                self._rpc.send("DOM.scrollIntoViewIfNeeded", frame, session=self._session)
                return None
            return box
        except (ProtocolError, TypeError, ValueError, IndexError):
            # A frame without a layout yet is an error of the protocol, and not of the solve.
            return None

    def press(self, point: Point) -> None:
        """Move the pointer to *point* and press the left button there, as was measured."""

        def mouse(kind: str, at: Point, **more: Any) -> None:
            self._rpc.send(
                "Input.dispatchMouseEvent",
                {"type": kind, "x": at[0], "y": at[1], **more},
                session=self._session,
            )

        for at in way_to(point):
            mouse("mouseMoved", at)
            time.sleep(random.uniform(0.008, 0.02) * _HAND)
        time.sleep(random.uniform(0.2, 0.4) * _HAND)
        mouse("mousePressed", point, button="left", buttons=1, clickCount=1)
        time.sleep(random.uniform(0.07, 0.12) * _HAND)
        mouse("mouseReleased", point, button="left", buttons=0, clickCount=1)

    def content(self) -> Optional[str]:
        """The page's HTML as it stands now, hydration included.

        ``None`` while the browser is still reading the page, or cannot say."""
        found = self.evaluate(PAGE_CONTENT)
        return None if found is None else str(found)

    def user_agent(self) -> str:
        return str(self.evaluate("navigator.userAgent") or "")

    def has(self, selector: str) -> bool:
        return bool(self.evaluate(f"!!document.querySelector({json.dumps(selector)})"))

    def stored_cookies(self) -> List[BrowserCookie]:
        """Every cookie in the profile, of any site. Answers without a page being open."""
        raw = self._rpc.send("Storage.getCookies").get("cookies") or []
        return [
            BrowserCookie(
                domain=str(cookie.get("domain") or ""),
                name=str(cookie.get("name")),
                value=str(cookie.get("value") or ""),
                expires=float(cookie.get("expires") or 0),
            )
            for cookie in raw
            if cookie.get("name")
        ]

    def local_storage(self, url: str, *, timeout: float = 15.0) -> Dict[str, str]:
        """What the pages of *url*'s origin keep in local storage. The site is not asked.

        The browser gives it only to a page of that origin, so one has to be open. Every
        request that page makes is answered from here with nothing in it, its own document
        included, because a site that sees this browser may take back the login that a person
        got in an ordinary one. A service worker is passed over for the same reason: it would
        make requests of its own.
        """
        self.attach()

        def answer(event: Dict[str, Any]) -> None:
            if event.get("method") == "Fetch.requestPaused":
                self._rpc.post(
                    "Fetch.fulfillRequest",
                    {
                        "requestId": (event.get("params") or {}).get("requestId"),
                        "responseCode": 200,
                        "responseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                        "body": "",
                    },
                    session=self._session,
                )

        parts = urlsplit(url)
        self._rpc.on_event = answer
        try:
            self._rpc.send("Network.enable", session=self._session)
            self._rpc.send(
                "Network.setBypassServiceWorker", {"bypass": True}, session=self._session
            )
            self._rpc.send("Fetch.enable", session=self._session)
            self.navigate(f"{parts.scheme}://{parts.netloc}/", timeout=timeout)
            # With the origin, because an address that did not open leaves an error page, and
            # that has a storage of its own, which is empty.
            origin, stored = self.evaluate(
                "[location.origin, Object.fromEntries(Object.entries(localStorage))]"
            ) or ("", {})
        finally:
            self._rpc.on_event = None
        if (urlsplit(str(origin)).hostname or "") != (parts.hostname or ""):
            raise ProtocolError(f"the local storage of {parts.hostname} could not be read")
        return {str(name): str(value) for name, value in dict(stored).items()}

    def cookies(self, url: str) -> Tuple[Dict[str, str], float]:
        """The cookies for *url*, and for where the page ended if that is the same site."""
        return site_cookies(self.stored_cookies(), cookie_hosts(url, self.location()))

    def status(self) -> int:
        """The HTTP status of the page the browser is on, or ``0`` if it does not say."""
        found = self.evaluate(PAGE_STATUS)
        return found if isinstance(found, int) else 0

    def location(self) -> str:
        """The address of the page the browser is on now, wherever it was sent."""
        return str(self.evaluate("location.href") or "")

    def close(self) -> None:
        """Shut the browser down, and never let failing to mask a finished solve.

        Escalating rather than trusting any one step: a browser mid-challenge does
        not always honour ``Browser.close``, and one left running holds a profile
        directory that the next solve on the same address then shares."""
        if self._client is not None:
            try:
                self._client.send("Browser.close", timeout=_CLOSE_WAIT)
            except Exception:  # noqa: BLE001 - the signal below is the real guarantee
                logger.debug("the browser refused Browser.close", exc_info=True)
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


class CdpSolver(BrowserSolver):
    """Solves by driving Chrome over CDP, with no driver library in between.

    Works on every Python this package supports, which is the point: the driver
    library this replaced was absent below 3.10 and from 3.14, and those are the
    interpreters the frozen builds and the server image actually run.

    Args:
        executable: Path to the browser. Looked up on ``PATH`` when omitted, which
            finds a Linux install and generally not a macOS or Windows one — a
            caller that already knows where the browser is should say so.
        headless: ``True`` by default. Headless clears
            exactly what headed clears, and most deployments have no display to put a
            window on. Pass ``False`` for ``mode="auto"``, which also buys the
            interactive budget.
        mode: When a window may open, for :meth:`solve` and :meth:`render` alike. One of
            :data:`~scraper.browser.BROWSER_MODES`, and it wins over *headless*.
        args: Extra command-line flags, appended after the defaults.
        settle: Seconds to let a page run before first reading it.
        tick: Press the box of a check that is waiting for a click, in the browser this
            solver drives, for :meth:`solve` and :meth:`render` alike. Off by default: it
            answers a question that the site meant for a person, and that is for whoever
            runs this to decide. :mod:`scraper.tick` has what was measured. A window that
            was opened for a person is never ticked.
        software_gl: Whether Mesa draws WebGL for the hidden browser, with
            :data:`~scraper.browser.SOFTWARE_GL_FLAGS`. ``None``, the default, decides by a
            look at the browser: on Linux, where a hidden Chrome without a graphics card has
            no WebGL, the flags are used if it has none without them and has one with them.
            A site sent a browser without WebGL back to the box of its check every time.
            ``True`` always sets them and ``False`` never does, and a renderer chosen in
            *args* is left alone. A window keeps Chrome's own choice.
    """

    name = "cdp"
    engine = "chromium"
    cancellable = True

    def __init__(
        self,
        *,
        executable: Optional[str] = None,
        headless: bool = True,
        mode: Optional[str] = None,
        args: Optional[List[str]] = None,
        settle: float = 3.0,
        tick: bool = False,
        software_gl: Optional[bool] = None,
    ) -> None:
        self._executable = executable
        self._extra = list(args or [])
        self._settle = settle
        self.tick = tick
        self._lock = threading.Lock()
        self._user_agent: Optional[str] = None
        # Hosts that drop Chrome on Linux and open for it under the name of Windows.
        self._as_windows: Set[str] = set()
        self._software_gl = wants_software_gl(software_gl, self._extra, sys.platform)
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
        # One browser at a time per solver: two sharing a profile directory corrupt
        # it, and that profile is what carries the accumulated history a solve rests on.
        with browser_slot(self.engine, signal=signal), holding(self._lock, signal):
            if self.mode == "headless" or not self.interactive:
                return self._attempt(url, proxy, profile_dir, timeout=timeout, signal=signal)
            if self.mode == "headed":
                return self._ask_person(
                    url,
                    proxy,
                    timeout=timeout,
                    signal=signal,
                )

            # auto: unattended first. Over 46 challenged hosts a corrected headless
            # browser cleared everything a headed one did, so a window up front spends a
            # person's attention to buy nothing. It earns its place only once the solver
            # has failed and somebody else could answer.
            deadline = time.monotonic() + timeout
            wants_person = ""
            try:
                result = self._attempt(
                    url,
                    proxy,
                    profile_dir,
                    timeout=unattended_budget(timeout),
                    person_after=PERSON_AFTER,
                    signal=signal,
                )
                if result.cleared or not worth_a_window(result.refusal):
                    return result
                wants_person = result.wants_person
            except SolveError as error:
                logger.debug("no hidden visit of %s, so a window follows: %s", url, error)

            remaining = max(1.0, deadline - time.monotonic())
            shown = self._ask_person(url, proxy, timeout=remaining, signal=signal)
            # Nothing is attached to that window, so what was on it is known from this visit.
            return shown._replace(wants_person=wants_person) if shown.pending else shown

    def _ask_person(
        self,
        url: str,
        proxy: Optional[str],
        *,
        timeout: float,
        signal: Optional[AbortSignal] = None,
    ) -> SolveResult:
        """Have a person pass the challenge, in a window that nothing is attached to.

        Found live: a person passed a challenge in a window that this solver was driving, and
        it started over, every time. :mod:`scraper.window` has the rest.

        Not in the profile kept for the address. A clearance that the site stopped accepting
        stays in there, and nothing would tell it from a new one.

        The cookies count only if the window saw the site let the person in. Also found live:
        a site that was not satisfied stored ``cf_clearance`` each time its box was pressed and
        then asked again, so the profile of a window that failed holds the name of a pass. Where
        it did let them in they count whatever they are called, as after a look at the page.
        """
        executable = self._resolve_executable()
        address = chrome_proxy(proxy or "")
        with own_profile() as profile:
            visit = wait_for_person(
                executable,
                url,
                profile,
                task="Pass the check in it, and it closes by itself.",
                proxy=address,
                timeout=timeout,
                until_passed=True,
                signal=signal,
            )
            browser = ChromeBackend(
                executable,
                headless=True,
                profile_dir=profile,
                flags=launch_flags(address or None),
            )
            try:
                stored = browser.stored_cookies()
                user_agent = honest_user_agent(str(browser.version().get("userAgent") or ""))
            finally:
                browser.close()

        # The profile last, so that it wins where both have a cookie.
        cookies, expires_at = site_cookies([*visit.session, *stored], www_or_not(url))
        passed = bool(visit.let_in and user_agent)
        # `None` is a window that kept no log, and then the names are all there is.
        by_name = visit.let_in is None and user_agent and passes(cookies)
        if not passed and not by_name:
            cookies = {}
        return SolveResult(
            cookies=cookies,
            user_agent=user_agent,
            expires_at=expires_at,
            passed=passed,
            # The window was on the check to its end, which is what this says of a hidden
            # browser too.
            pending=visit.let_in is False,
        )

    def _attempt(
        self,
        url: str,
        proxy: Optional[str],
        profile_dir: Optional[Path],
        *,
        timeout: float,
        person_after: Optional[float] = None,
        signal: Optional[AbortSignal] = None,
    ) -> SolveResult:
        """One visit of a hidden browser.

        Args:
            person_after: Seconds a check that wants a person gets, where a window can follow.
                Without one the time is the caller's, and there is nobody to save it for.
        """
        with self._opened(
            url, proxy, profile_dir, headless=True, timeout=timeout, signal=signal
        ) as (browser, started):
            deadline = started + timeout
            ticker = Ticker() if self.tick else None
            while True:
                pause(self._settle, signal)
                seen = look_at(browser, url)
                if not seen.pending or time.monotonic() >= deadline:
                    break
                if seen.wants_person and person_after is not None:
                    if time.monotonic() - started >= person_after:
                        break
                self._tick_if_due(browser, ticker, url)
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
        with self._opened(
            url, proxy, profile_dir, headless=headless, timeout=timeout, signal=signal
        ) as (browser, started):
            if wait_for is None:
                # With no selector to poll for, the only thing standing in for
                # "the page has run" is time. With one, the wait ends on evidence
                # and this delay would be dead time.
                pause(self._settle, signal)
            announced = headless
            shown = Showing()
            ticker = Ticker() if self.tick else None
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
                    # After the page, as in a solve: a cookie that opened it is there by now.
                    cookies, expires_at = browser.cookies(url)
                    return RenderedPage(
                        content,
                        browser.location(),
                        cookies=cookies,
                        user_agent=browser.user_agent(),
                        expires_at=expires_at,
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
                if shown.check:
                    self._tick_if_due(browser, ticker, url)
                pause(_RENDER_POLL, signal)
            # While the browser is open. Whoever chose the selector chooses the next one
            # from what the page did hold, and otherwise finds out one timeout at a time.
            held = what_it_held(browser) if wait_for and not shown.check else ""

        if shown.check:
            return shown.still_up()
        raise shown.error(url, timeout, wait_for, held)

    @staticmethod
    def _tick_if_due(browser: ChromeBackend, ticker: Optional[Ticker], url: str) -> None:
        """Press the box of the check on the page, if there is one and it has waited enough."""
        if ticker is None or not ticker.looking():
            return
        try:
            box = browser.check_box()
            if ticker.due(box) and box is not None:
                browser.press(box)
                logger.info("Ticked the box of the check at %s.", urlsplit(url).hostname)
        except Exception:  # noqa: BLE001 - a tick that failed must not fail the solve with it
            logger.debug("could not tick the box of the check", exc_info=True)

    def _announce(self, browser: ChromeBackend, url: str, timeout: float) -> None:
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

    @contextmanager
    def _opened(
        self,
        url: str,
        proxy: Optional[str],
        profile_dir: Optional[Path],
        *,
        headless: bool,
        timeout: float,
        signal: Optional[AbortSignal] = None,
    ) -> Iterator[Tuple[ChromeBackend, float]]:
        """A browser with *url* open in it, and when its time began to run.

        That is before the navigation, so *timeout* bounds the whole call. Two budgets in
        sequence would let a slow load double what the caller asked for.

        A site that drops the request of Chrome on Linux is asked once more under the name of
        Windows, in a browser of its own, since the name is a launch flag. See
        :func:`~scraper.browser.on_windows`.
        """
        host = (urlsplit(url).hostname or "").lower()
        started: Optional[float] = None
        while True:
            with self._browser(
                proxy, profile_dir, headless=headless, as_windows=host in self._as_windows
            ) as browser:
                if started is None:
                    started = time.monotonic()
                browser.attach()
                left = max(0.1, started + timeout - time.monotonic())
                try:
                    browser.navigate(url, timeout=left, signal=signal)
                except PageNotLoaded as error:
                    if not self._worth_another_name(host, error):
                        raise
                    continue
                yield browser, started
                return

    def _worth_another_name(self, host: str, error: PageNotLoaded) -> bool:
        """Whether *host* may have dropped the browser for saying Linux. Remembers that it did.

        Remembered so that the next page of the same site does not begin with a browser that is
        started only to be dropped.
        """
        if error.net_error not in DROPPED:
            return False
        if host in self._as_windows:
            # Dropped under this name as well, so the name was not the reason.
            self._as_windows.discard(host)
            return False
        if any(flag.split("=", 1)[0] == "--user-agent" for flag in self._extra):
            # The caller's own name, which stands after ours on the command line and wins.
            return False
        if not on_windows(self._honest_user_agent()):
            return False
        logger.info("%s dropped Chrome on Linux, so it is asked as Chrome on Windows.", host)
        self._as_windows.add(host)
        return True

    def _browser(
        self,
        proxy: Optional[str],
        profile_dir: Optional[Path],
        *,
        headless: bool,
        as_windows: bool = False,
    ) -> "_Session":
        executable = self._resolve_executable()
        # Settled before any browser starts, the User-Agent probe included. A proxy
        # this browser cannot use is not worth launching one to find out about, and
        # running headless there is a whole browser start spent on a refusal.
        usable = chrome_proxy(proxy or "")
        # The probe first: it also settles how the hidden browser draws.
        user_agent = self._honest_user_agent() if headless or as_windows else ""
        if as_windows:
            user_agent = on_windows(user_agent)
        extra = (
            self._extra + list(SOFTWARE_GL_FLAGS) if headless and self._software_gl else self._extra
        )
        return _Session(
            executable=executable,
            headless=headless,
            profile_dir=profile_dir,
            flags=launch_flags(usable, user_agent=user_agent, extra=extra),
        )

    def _resolve_executable(self) -> str:
        if self._executable:
            return self._executable
        found = pick_chromium()
        if found:
            self._executable = found
            return found
        raise SolverUnavailable(
            "no Chrome, Edge or other browser of that family was found on this machine"
        )

    def _honest_user_agent(self) -> str:
        """The User-Agent to launch headless under.

        Read from the browser rather than composed, because the string is specific to
        this build and platform, and set as a launch flag — so it has to be known
        before the browser that reports it exists. Hence one throwaway launch, cached
        for the life of the solver and never paid at all when running headed.

        Cheap, at least: ``Browser.getVersion`` answers without a page, a session or
        a navigation.

        The same launch says whether this browser can draw WebGL, where that was left to it
        (*software_gl*). Without one, a second launch tries Mesa's flags, and they are kept
        only if they gave it one.
        """
        if self._user_agent is None:
            reported = ""
            try:
                with self._throwaway(self._extra) as browser:
                    reported = str(browser.version().get("userAgent") or "")
                    if self._software_gl is None:
                        self._software_gl = self._needs_software_gl(browser)
            except Exception:  # noqa: BLE001 - launching as-is beats not launching
                logger.debug("could not read the browser's User-Agent", exc_info=True)
            self._user_agent = honest_user_agent(reported)
        return self._user_agent

    def _throwaway(self, extra: List[str]) -> "_Session":
        return _Session(
            executable=self._resolve_executable(),
            headless=True,
            profile_dir=None,
            flags=launch_flags(extra=extra),
        )

    def _needs_software_gl(self, browser: ChromeBackend) -> bool:
        """Whether Mesa's flags are to be used: *browser* has no WebGL, and one with them has."""
        browser.attach()
        if browser.evaluate(HAS_WEBGL):
            return False
        try:
            with self._throwaway(self._extra + list(SOFTWARE_GL_FLAGS)) as other:
                other.attach()
                helped = bool(other.evaluate(HAS_WEBGL))
        except Exception:  # noqa: BLE001 - a browser that will not start with them goes without
            logger.debug("could not start the browser with Mesa's flags", exc_info=True)
            helped = False
        if helped:
            logger.info("Chrome has no WebGL of its own here, so it is started with Mesa's.")
        else:
            # A warning, once for a solver: what follows is a failure that names no cause.
            logger.warning(
                "Chrome has no WebGL here, with Mesa's renderer or without. A check that shows "
                "a box to tick sends such a browser back to it. Installing libgl1-mesa-dri, "
                "libegl1 and libgles2 gives it one."
            )
        return helped


class _Session:
    """A :class:`ChromeBackend` and, when the caller supplied none, the profile it ran in.

    A profile directory is not optional the way it looks: started without one, Chrome
    opens the profile of whoever is logged in, with their own cookies and history in
    it. One is minted per call when the caller passes none, and removed with the
    browser. A caller that *did* pass one keeps it, since accumulated history is the
    reason to have one at all.
    """

    def __init__(
        self,
        *,
        executable: str,
        headless: bool,
        profile_dir: Optional[Path],
        flags: List[str],
    ) -> None:
        self._executable = executable
        self._headless = headless
        self._given = profile_dir
        self._flags = flags
        self._profile: Optional[Path] = None
        self._backend: Optional[ChromeBackend] = None

    def __enter__(self) -> ChromeBackend:
        self._profile = self._given or Path(tempfile.mkdtemp(prefix="scraper-cdp-"))
        try:
            self._backend = ChromeBackend(
                self._executable,
                headless=self._headless,
                profile_dir=self._profile,
                flags=self._flags,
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
