"""An ordinary browser window for a person, with nothing attached to it.

Two things here need a person: signing in to an account, and passing a check that turned the
hidden browser away. Both get this window.

**That nothing is attached is the whole design.** The obvious way is to open the window through
:class:`~scraper.cdp.ChromeBackend` and watch the page. Tried on a site behind Cloudflare, with a
person answering: the verification started over each time it was passed, for as long as the
debugging pipe was there. The same person passed it once in a plain window. So the browser is
started with an address and a profile and is left alone, and what it brought is read out of the
profile after it has closed, by a second, hidden browser that asks the site for nothing.

Reading it through a browser rather than from the file is not a detour. The store is encrypted
with a key that belongs to the browser, and on Windows only the browser may ask for it.

What a window left alone cannot do is say how it is going, and a person who passed a check should
not have to report that. But Chrome writes a log of its own network activity when its command
line says so, which no page can see, and the log names each cookie as it is stored and has how
the site answered each request. That is enough to close the window for them, and it is all that
is read from there.

**The cookie of a pass is not the pass.** Found live, from a browser the site was not satisfied
with: each time its box was pressed the site stored ``cf_clearance``, waited two seconds, loaded
the page again and answered that with the check, for as long as anybody pressed. The window
closed on the first of those cookies and the solve was reported as passed. Where the site did
let a browser in, the page was asked for again at once and came back as itself. So what counts
is how the site answers after the cookie: with its page, or with ``cf-mitigated: challenge``.

**A check of another product has no cookie to go by.** What its pass is called is not known, and
some set the same names with a refusal. But the log also has the answer to each request for the
page itself, so it is enough that the site refused the page in this window and later served it.
That needs a refusal to start from: a check that came with a ``200`` looks like the page, and
there the window stays open until it is closed.

**A cookie without an end date is taken from the log.** The browser forgets those as it closes,
before anything can read them out of the profile, and a site may keep a pass in one.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, NamedTuple, Optional, Set, Tuple
from urllib.parse import urlsplit

from .browser import (
    WEBRTC_FLAG,
    BrowserCookie,
    SolverUnavailable,
    cookie_reaches,
    passes,
    raise_window,
    run_quietly,
    www_or_not,
)
from .diagnosis import diagnose
from .utils.signals import AbortSignal, pause
from .wire import cannot_start

logger = logging.getLogger(__name__)

_POLL = 0.25
"""How often to look whether the window has been closed."""

_RAISE_AFTER = 1.5
"""Seconds before the window is brought to the front. It has to exist first."""

_CLOSE_WAIT = 10.0
"""How long the browser gets to close by itself when asked.

It writes its cookies on the way out, so one that is killed may lose what it was opened for."""

_DISCARD_WAIT = 0.5
_DISCARD_TRIES = 10

_AFTER_PASS = 1.5
"""Seconds a window stays once the check was passed, so that the page is seen to open."""

_QUIET = 6.0
"""Seconds the cookie of a pass has to stand where the site is asked for nothing after it.

The site that stored one and then asked again did so 2.3 seconds later."""

_READ_SIZE = 4 * 1024 * 1024
_MOST_ASKED = 4096

_COOKIE = b'"is_persistent"'
"""In the browser's log, an entry about a cookie being stored or removed. Entries that only
mention one do not have it, such as a request that sends it, or the check page of Anubis taking
back the pass of an earlier visit."""

_REMOVED = "deletion_cause"
_AS_IT_CLOSES = "explicit"
"""Why a cookie is removed when the browser forgets it on its way out. A site that takes one
back has it overwritten with an expired one, which is another cause."""

_SOURCE = re.compile(rb'"source":\{"id":(\d+)')
"""What an entry of the log belongs to. A request and its answer have the same one."""

_ASKED = re.compile(rb'"url":"(https?://[^"]+)"')
_ANSWERED = b'"headers":["HTTP/'
"""The answer to a request, as the browser read it. What a connection received has no status
line, and belongs to the connection, not to a request."""

_ASKED_AGAIN = re.compile(rb'"cf-mitigated: *challenge"', re.IGNORECASE)
"""The header that Cloudflare puts on every answer that is a check."""

_PAGE = b'"request_type":"main frame"'
"""A request for what the window shows, and not for something on it."""

_OWN_PATH = "/cdn-cgi/"
"""Where the check talks to its own service on the site. An answer from there is not the site's."""


class Visit(NamedTuple):
    """What the browser's log says of a window that a person used.

    Args:
        let_in: Whether the site let the person through. ``None`` where nobody asked, and where
            there was no log to read, so that the caller is left with the names of the cookies.
        session: The cookies of the site that have no end date. The profile no longer has them.
    """

    let_in: Optional[bool] = None
    session: Tuple[BrowserCookie, ...] = ()


@contextmanager
def own_profile() -> Iterator[Path]:
    """A browser profile for one window, deleted afterwards.

    Never that of whoever uses the machine. Private to this user, which is what `mkdtemp` is
    for: it holds a session.
    """
    profile = Path(tempfile.mkdtemp(prefix="scraper-window-"))
    try:
        yield profile
    finally:
        _discard(profile)


def wait_for_person(
    browser: str,
    url: str,
    profile: Path,
    *,
    task: str,
    proxy: str = "",
    timeout: float,
    until_passed: bool = False,
    done: Optional[AbortSignal] = None,
    signal: Optional[AbortSignal] = None,
) -> Visit:
    """Open a window on *url* and return once it is closed.

    It is closed from here when *done* is set, when *timeout* has passed, or with
    *until_passed* when the site has let the person through.

    Args:
        task: What the person is to do in it, as a sentence for the log.
        proxy: In the form Chrome takes; see :func:`~scraper.browser.chrome_proxy`.

    Returns:
        With *until_passed*, what the browser's log says of the visit. Empty without it.

    Raises:
        Aborted: *signal* was set. The window is closed.
        SolverUnavailable: The browser is not where it was, or may not be run.
    """
    # Not `launch_flags`. The flag there that hides automation has nothing to hide here, and
    # Chrome puts a warning about it across the window somebody is about to type a password in.
    argv = [browser, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]
    if proxy:
        argv.extend([WEBRTC_FLAG, f"--proxy-server={proxy}"])
    passes: Optional[_Passes] = None
    if until_passed:
        log = profile / "net-log.json"
        passes = _Passes(log, url)
        # Without the second flag the log leaves out the names of cookies. It is in the
        # profile, which holds the cookies themselves and is deleted with them.
        argv.extend([f"--log-net-log={log}", "--net-log-capture-mode=IncludeSensitive"])
    try:
        window = subprocess.Popen(
            [*argv, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise SolverUnavailable(cannot_start(argv[0], exc)) from exc
    try:
        # A warning, because an application that shows no logs still prints those, and a
        # window nobody was told about gets closed instead of used.
        logger.warning(
            "A browser window has opened for %s. %s Waiting up to %.0fs.",
            # Not the whole address, which can carry a one-time code.
            urlsplit(url).hostname,
            task,
            timeout,
        )
        started = time.monotonic()
        raised = False
        while window.poll() is None:
            elapsed = time.monotonic() - started
            if elapsed >= timeout or (done is not None and done.is_set()):
                break
            if passes is not None and passes.seen():
                pause(_AFTER_PASS, signal)
                break
            if not raised and elapsed >= _RAISE_AFTER:
                raise_window(browser, window.pid)
                raised = True
            pause(_POLL, signal)
    finally:
        _close(window)
    if passes is None:
        return Visit()
    # Once more, now that the browser has written the rest: the person may have closed the
    # window themselves, and a site may have asked again in its last second.
    seen = passes.seen()
    return Visit(seen, passes.session()) if passes.readable else Visit()


class _Passes:
    """Whether a site has let the person through, from the log of the browser they used.

    The module docstring has why the cookie alone does not say so. Here a cookie of a pass
    makes one *stand*. It counts once the site has answered a later request with something
    of its own, or after :data:`_QUIET` seconds for a site that is asked nothing more. An
    answer that is a check takes it back, and the next cookie starts over.

    Beside that, and for a check whose cookies nobody here knows: the site refused the page in
    this window, and has served it since.
    """

    def __init__(self, log: Path, url: str) -> None:
        self._log = log
        self._hosts = www_or_not(url)
        self._offset = 0
        self._tail = b""
        self._stored: Set[str] = set()
        self._since: Optional[float] = None
        self._answered = False
        self._asked: Dict[bytes, str] = {}
        self._pages: Set[bytes] = set()
        self._refused = False
        self._served = False
        self._session: Dict[Tuple[str, str], BrowserCookie] = {}
        self.readable = False
        """Whether there was a log at all. Without one nothing here says yes or no."""

    def seen(self) -> bool:
        self._read()
        if self._served:
            return True
        if self._since is None:
            return False
        return self._answered or time.monotonic() - self._since >= _QUIET

    def session(self) -> Tuple[BrowserCookie, ...]:
        """The site's cookies without an end date, as they were when the window closed."""
        return tuple(self._session.values())

    def _read(self) -> None:
        try:
            with self._log.open("rb") as file:
                self.readable = True
                file.seek(self._offset)
                while data := file.read(_READ_SIZE):
                    self._offset += len(data)
                    # An entry is a line, and the last one may be half written.
                    *lines, self._tail = (self._tail + data).split(b"\n")
                    for line in lines:
                        self._take(line)
        except OSError:
            # Not written yet, or not readable here. The person can still close the window.
            return

    def _take(self, line: bytes) -> None:
        if _COOKIE in line:
            self._take_cookie(_params(line))
            return
        self._take_page(line)
        if self._since is None:
            # Only what the site is asked after the cookie says anything about it.
            return
        source = _SOURCE.search(line)
        if source is None:
            return
        asked = _ASKED.search(line)
        if asked is not None:
            parts = urlsplit(asked.group(1).decode("utf-8", "replace"))
            if (parts.hostname or "").lower() in self._hosts:
                if len(self._asked) >= _MOST_ASKED:
                    self._asked.clear()
                self._asked[source.group(1)] = parts.path
            return
        if _ANSWERED not in line:
            return
        path = self._asked.pop(source.group(1), None)
        if path is None:
            return
        if _ASKED_AGAIN.search(line):
            self._since = None
            self._answered = False
            self._stored.clear()
            self._asked.clear()
        elif not path.startswith(_OWN_PATH):
            self._answered = True

    def _take_cookie(self, entry: Dict[str, Any]) -> None:
        domain, name = str(entry.get("domain") or ""), str(entry.get("name") or "")
        # The widget of the check comes from a site of its own, which may store one as well.
        if not domain or not cookie_reaches(domain, self._hosts):
            return
        if _REMOVED in entry:
            if entry[_REMOVED] != _AS_IT_CLOSES:
                self._session.pop((domain, name), None)
            return
        if entry["is_persistent"]:
            self._session.pop((domain, name), None)
        else:
            value = str(entry.get("value") or "")
            self._session[(domain, name)] = BrowserCookie(domain, name, value, 0.0)
        self._stored.add(name)
        # All of them so far, because what a pass is called can depend on a cookie that
        # came with the check.
        if self._since is None and passes(self._stored):
            self._since = time.monotonic()

    def _take_page(self, line: bytes) -> None:
        """Follow the page itself: whether the site refused it here, and has served it since."""
        answer = _ANSWERED in line
        if not answer and _PAGE not in line:
            return
        source = _SOURCE.search(line)
        if source is None:
            return
        if not answer:
            asked = _ASKED.search(line)
            parts = urlsplit(asked.group(1).decode("utf-8", "replace") if asked else "")
            # A page that sent the visitor on is asked for again under the same number.
            self._pages.discard(source.group(1))
            if (parts.hostname or "").lower() in self._hosts:
                if not parts.path.startswith(_OWN_PATH):
                    self._pages.add(source.group(1))
            return
        if source.group(1) not in self._pages:
            return
        status, headers = _answer(_params(line).get("headers"))
        if not status or 300 <= status < 400:
            # Sent on, so what the site says of the visitor is the answer after this one.
            return
        # The log has no body, so a check that says so only in its page is read as the refusal
        # or the outage its status stands for. Any of them is a page that was not served.
        if diagnose(status=status, headers=headers).ok:
            self._served = self._refused
        else:
            self._refused, self._served = True, False


def _params(line: bytes) -> Dict[str, Any]:
    """What an entry of the log says. Empty for a line that is not one."""
    try:
        # A comma ends each entry, and a bracket the last one.
        params = json.loads(line.strip().rstrip(b",]")).get("params")
    except (ValueError, AttributeError):
        return {}
    return params if isinstance(params, dict) else {}


def _answer(headers: Any) -> Tuple[int, Dict[str, str]]:
    """The status and the headers of an answer, from the lines the browser logged for it."""
    lines = [str(line) for line in headers] if isinstance(headers, list) else []
    status = lines[0].split(" ")[1:2] if lines else []
    if not status or not status[0].isdigit():
        return 0, {}
    found: Dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        name = name.strip().lower()
        found[name] = f"{found[name]}, {value.strip()}" if name in found else value.strip()
    return int(status[0]), found


def _close(window: Any) -> None:
    """Close the browser the way a person would, and only then by force."""
    if window.poll() is not None:
        return
    if sys.platform.startswith("win"):
        # `terminate` ends a process on Windows without a word to it, and the cookies it had
        # not written yet are gone. Without `/F` this asks each window to close instead.
        system = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        run_quietly([str(system / "System32" / "taskkill.exe"), "/PID", str(window.pid)])
    else:
        window.terminate()
    try:
        window.wait(timeout=_CLOSE_WAIT)
    except subprocess.TimeoutExpired:
        logger.debug("the browser did not close when asked")
        window.kill()
        window.wait(timeout=_CLOSE_WAIT)


def _discard(profile: Path) -> None:
    """Delete the profile, and say so if it is still there.

    On Windows a file cannot be deleted while it is open, and the browser's helpers outlive
    it by a moment. Ignoring that, as is fine for a profile that solved a challenge, would
    leave somebody's signed-in session in the temporary folder without a word.
    """
    for _ in range(_DISCARD_TRIES):
        shutil.rmtree(profile, ignore_errors=True)
        if not profile.exists():
            return
        time.sleep(_DISCARD_WAIT)
    logger.warning("Could not delete %s. It holds the browser profile of a session.", profile)
