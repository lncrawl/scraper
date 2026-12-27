"""Letting a person sign in to a site, and bringing back what proves it.

Layer 19 reads a secret, so there is nothing to imitate: an account is held or it is not.
No tier claims it, and this is not one. It is how the holder of an account hands it over
without copying a cookie out of the developer tools, which is where most people stop.

**The window is an ordinary browser with nothing attached to it, and that is the whole
design.** The obvious way is to open the window through :class:`~scraper.cdp.ChromeBackend`
and read the cookie as soon as it appears. Tried on a site behind Cloudflare, with a person
answering: the verification started over each time it was passed, for as long as the
debugging pipe was there. The same person passed it once in a plain window. So the browser
is started with an address and a profile and is left alone, and the cookies are read out of
the profile after it has closed, by a second, hidden browser that asks the site for nothing.

Reading them through a browser rather than from the file is not a detour. The store is
encrypted with a key that belongs to the browser, and on Windows only the browser may ask
for it.

Not every site keeps a login in a cookie. One whose pages are built by a script often keeps a
token in local storage, and `local_storage=True` brings that back as well.

What this cannot bring back is what the site keeps only while the window is open, which is a
session cookie or session storage. The browser forgets those when it closes, and a site that
signs people in with one needs its login copied by hand.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from .browser import (
    WEBRTC_FLAG,
    BrowserCookie,
    chrome_proxy,
    has_display,
    launch_flags,
    raise_window,
    run_quietly,
    site_cookies,
)
from .browsers import pick_chromium
from .cdp import ChromeBackend
from .exceptions import NotAWebAddress, TierUnavailable
from .utils.signals import AbortSignal, check, pause

logger = logging.getLogger(__name__)


class SignedIn(Dict[str, str]):
    """The cookies of a site that a person signed in to, by name.

    :attr:`local_storage` is what the pages of the address itself kept there, by key, and is
    empty unless it was asked for. The values are as the site wrote them, which is JSON more
    often than not.
    """

    local_storage: Dict[str, str]

    def __init__(
        self, cookies: Mapping[str, str], local_storage: Optional[Mapping[str, str]] = None
    ) -> None:
        super().__init__(cookies)
        self.local_storage = dict(local_storage or {})


_POLL = 0.25
"""How often to look whether the window has been closed."""

_RAISE_AFTER = 1.5
"""Seconds before the window is brought to the front. It has to exist first."""

_CLOSE_WAIT = 10.0
"""How long the browser gets to close by itself when asked.

It writes its cookies on the way out, so one that is killed may lose the login."""

_DISCARD_WAIT = 0.5
_DISCARD_TRIES = 10


def sign_in(
    url: str,
    *,
    executable: Optional[str] = None,
    proxy: Optional[str] = None,
    timeout: float = 900.0,
    done: Optional[AbortSignal] = None,
    signal: Optional[AbortSignal] = None,
    local_storage: bool = False,
) -> SignedIn:
    """Open a window on *url* for a person to sign in, and return the site's cookies.

    Waits until the window is closed, *done* is set or *timeout* has passed, and closes the
    window itself in the last two cases. The cookies come back in all three, since somebody
    who signed in and forgot about the window has still signed in. Whether they hold a login
    is for the caller to say: only it knows the name of the cookie to look for, and a window
    closed at once leaves cookies too.

    The browser runs in a profile of its own, which is deleted before this returns. Nothing
    is read from the profile of whoever uses the machine, and nothing is left in it.

    Args:
        url: The page to open, on the site whose cookies are wanted.
        executable: A Chromium-family browser. One is looked for when omitted.
        proxy: The address to sign in from. Some sites bind a login to it.
        done: Set by an application when the person says they have finished. Offer it
            wherever there is a button to put it on. On macOS closing the last window does
            not end the browser, so there it is the only signal besides quitting.
        signal: Cancels. The window is closed and :class:`~scraper.Aborted` is raised.
        local_storage: Also bring back the local storage of the origin of *url*, for a site
            that keeps its login there. Another subdomain has a storage of its own, so *url*
            has to be on the one that keeps it.

    Raises:
        NotAWebAddress: *url* is not ``http`` or ``https``.
        TierUnavailable: There is no screen to put a window on, no browser to open, or the
            proxy needs credentials, which a browser cannot send.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise NotAWebAddress(url)
    check(signal)
    if not has_display():
        raise TierUnavailable("browser", "there is no screen to open a window on", url)
    browser = executable or pick_chromium()
    if not browser:
        raise TierUnavailable("browser", "no Chromium-family browser is installed", url)
    address = chrome_proxy(proxy or "")

    # Private to this user, which is what `mkdtemp` is for: it holds a session.
    profile = Path(tempfile.mkdtemp(prefix="scraper-signin-"))
    try:
        _wait_for_person(browser, url, profile, address, timeout, done, signal)
        jar, stored = _read_profile(browser, profile, address, url if local_storage else "")
    finally:
        _discard(profile)
    return SignedIn(site_cookies(jar, (parts.hostname,))[0], stored)


def _wait_for_person(
    browser: str,
    url: str,
    profile: Path,
    proxy: str,
    timeout: float,
    done: Optional[AbortSignal],
    signal: Optional[AbortSignal],
) -> None:
    # Not `launch_flags`. The flag there that hides automation has nothing to hide here, and
    # Chrome puts a warning about it across the window somebody is about to type a password in.
    argv = [browser, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]
    if proxy:
        argv.extend([WEBRTC_FLAG, f"--proxy-server={proxy}"])
    # No browser slot is held. A slot keeps two browsers out of one profile, nobody else has
    # this one, and holding it would stop every solve for as long as a person takes.
    window = subprocess.Popen(
        [*argv, url],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # A warning for the reason `CdpSolver` gives one: applications that show no logs
        # still print it, and a window nobody was told about gets closed.
        logger.warning(
            "A browser window has opened for %s. Sign in there, then close it. Waiting up to %.0fs.",
            # Not the whole address, which can carry a one-time code.
            urlsplit(url).hostname,
            timeout,
        )
        started = time.monotonic()
        raised = False
        while window.poll() is None:
            elapsed = time.monotonic() - started
            if elapsed >= timeout or (done is not None and done.is_set()):
                break
            if not raised and elapsed >= _RAISE_AFTER:
                raise_window(browser, window.pid)
                raised = True
            pause(_POLL, signal)
    finally:
        _close(window)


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


def _read_profile(
    browser: str, profile: Path, proxy: str, storage_of: str
) -> Tuple[List[BrowserCookie], Dict[str, str]]:
    """Every cookie of the profile, and the local storage of *storage_of* unless it is empty.

    The site is not asked again for either.
    """
    backend = ChromeBackend(
        browser, headless=True, profile_dir=profile, flags=launch_flags(proxy or None)
    )
    try:
        return backend.stored_cookies(), backend.local_storage(storage_of) if storage_of else {}
    finally:
        backend.close()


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
    logger.warning("Could not delete %s. It holds a signed-in browser profile.", profile)
