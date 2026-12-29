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
"""

from __future__ import annotations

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
from typing import Any, Dict, Iterator, Optional, Set
from urllib.parse import urlsplit

from .browser import (
    WEBRTC_FLAG,
    cookie_reaches,
    passes,
    raise_window,
    run_quietly,
    www_or_not,
)
from .utils.signals import AbortSignal, pause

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

_STORED = re.compile(rb'\{"domain":"([^"]*)"[^{}]*"is_persistent":[^{}]*"name":"([^"]*)"')
"""A cookie being stored, in the browser's log. Entries that only mention one have no
``is_persistent``, such as a request that sends it, or the check page of Anubis taking back the
pass of an earlier visit."""

_SOURCE = re.compile(rb'"source":\{"id":(\d+)')
"""What an entry of the log belongs to. A request and its answer have the same one."""

_ASKED = re.compile(rb'"url":"(https?://[^"]+)"')
_ANSWERED = b'"headers":["HTTP/'
"""The answer to a request, as the browser read it. What a connection received has no status
line, and belongs to the connection, not to a request."""

_ASKED_AGAIN = re.compile(rb'"cf-mitigated: *challenge"', re.IGNORECASE)
"""The header that Cloudflare puts on every answer that is a check."""

_OWN_PATH = "/cdn-cgi/"
"""Where the check talks to its own service on the site. An answer from there is not the site's."""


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
) -> Optional[bool]:
    """Open a window on *url* and return once it is closed.

    It is closed from here when *done* is set, when *timeout* has passed, or with
    *until_passed* when the site has let the person through.

    Args:
        task: What the person is to do in it, as a sentence for the log.
        proxy: In the form Chrome takes; see :func:`~scraper.browser.chrome_proxy`.

    Returns:
        With *until_passed*, whether the site let the person through, as far as the browser's
        log says. ``None`` without it, and where there was no log to read, so that the caller
        is left with the names of the cookies.

    Raises:
        Aborted: *signal* was set. The window is closed.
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
    window = subprocess.Popen(
        [*argv, url],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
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
        return None
    # Once more, now that the browser has written the rest: the person may have closed the
    # window themselves, and a site may have asked again in its last second.
    seen = passes.seen()
    return seen if passes.readable else None


class _Passes:
    """Whether a site has let the person through, from the log of the browser they used.

    The module docstring has why the cookie alone does not say so. Here a cookie of a pass
    makes one *stand*. It counts once the site has answered a later request with something
    of its own, or after :data:`_QUIET` seconds for a site that is asked nothing more. An
    answer that is a check takes it back, and the next cookie starts over.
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
        self.readable = False
        """Whether there was a log at all. Without one nothing here says yes or no."""

    def seen(self) -> bool:
        self._read()
        if self._since is None:
            return False
        return self._answered or time.monotonic() - self._since >= _QUIET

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
        if b'"is_persistent"' in line:
            for domain, name in _STORED.findall(line):
                if self._is_ours(domain):
                    self._stored.add(name.decode("utf-8", "replace"))
            # All of them so far, because what a pass is called can depend on a cookie that
            # came with the check.
            if self._since is None and passes(self._stored):
                self._since = time.monotonic()
            return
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

    def _is_ours(self, domain: bytes) -> bool:
        # The widget of the check comes from a site of its own, which may store one as well.
        return cookie_reaches(domain.decode("utf-8", "replace"), self._hosts)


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
