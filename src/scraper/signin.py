"""Letting a person sign in to a site, and bringing back what proves it.

Layer 19 reads a secret, so there is nothing to imitate: an account is held or it is not.
No tier claims it, and this is not one. It is how the holder of an account hands it over
without copying a cookie out of the developer tools, which is where most people stop.

The window is an ordinary browser that nothing is attached to; :mod:`scraper.window` says why.

Not every site keeps a login in a cookie. One whose pages are built by a script often keeps a
token in local storage, and `local_storage=True` brings that back as well.

What this cannot bring back is what the site keeps only while the window is open, which is a
session cookie or session storage. The browser forgets those when it closes, and a site that
signs people in with one needs its login copied by hand.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from .browser import (
    BrowserCookie,
    SolveResult,
    chrome_proxy,
    clearance_only,
    has_display,
    honest_user_agent,
    launch_flags,
    site_cookies,
)
from .browsers import pick_chromium
from .cdp import ChromeBackend
from .exceptions import NotAWebAddress, TierUnavailable
from .utils.signals import AbortSignal, check
from .window import own_profile, wait_for_person


class SignedIn(Dict[str, str]):
    """The cookies of a site that a person signed in to, by name.

    :attr:`local_storage` is what the pages of the address itself kept there, by key, and is
    empty unless it was asked for. The values are as the site wrote them, which is JSON more
    often than not.

    :attr:`clearance` is there when the site first checked that the visitor is a person. Give
    it to :meth:`~scraper.Scraper.keep_clearance` and the site does not ask again. It holds
    nothing of the login, so it can serve requests that are not this person's.
    """

    local_storage: Dict[str, str]
    clearance: Optional[SolveResult]

    def __init__(
        self,
        cookies: Mapping[str, str],
        local_storage: Optional[Mapping[str, str]] = None,
        clearance: Optional[SolveResult] = None,
    ) -> None:
        super().__init__(cookies)
        self.local_storage = dict(local_storage or {})
        self.clearance = clearance


class _Read(NamedTuple):
    cookies: Tuple[BrowserCookie, ...]
    user_agent: str
    local_storage: Dict[str, str]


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

    with own_profile() as profile:
        wait_for_person(
            browser,
            url,
            profile,
            task="Sign in there, then close it.",
            proxy=address,
            timeout=timeout,
            done=done,
            signal=signal,
        )
        read = _read_profile(browser, profile, address, url if local_storage else "")
    cookies, expires_at = site_cookies(read.cookies, (parts.hostname,))
    passed = clearance_only(cookies)
    return SignedIn(
        cookies,
        read.local_storage,
        SolveResult(passed, read.user_agent, expires_at) if passed and read.user_agent else None,
    )


def _read_profile(browser: str, profile: Path, proxy: str, storage_of: str) -> _Read:
    """Every cookie of the profile, and the local storage of *storage_of* unless it is empty.

    The site is not asked again for either.
    """
    backend = ChromeBackend(
        browser, headless=True, profile_dir=profile, flags=launch_flags(proxy or None)
    )
    try:
        return _Read(
            tuple(backend.stored_cookies()),
            honest_user_agent(str(backend.version().get("userAgent") or "")),
            backend.local_storage(storage_of) if storage_of else {},
        )
    finally:
        backend.close()
