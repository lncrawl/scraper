"""Paying a real browser once, so the cheap transport can be reused after.

Layers 6, 7, 9, 10 and 13 are where a pure HTTP client stops. Injected JavaScript
collects canvas and WebGL hashes, AudioContext output, font enumeration, screen
geometry and engine timing; separately, the automation control channel leaves
artifacts that survive patching surface values like ``navigator.webdriver``. That
surface is emitted, but it is high-dimensional and tightly coupled, and the
practical way to make dozens of probes agree with each other is to run something
that genuinely is a browser.

The pattern here is solve-once-and-reuse, and it exists because a challenge result
is not portable. The clearance is bound to the address, User-Agent and TLS
fingerprint that earned it, so what comes back from a solve is not just cookies
but the identity they belong to. Everything after the solve is ordinary cheap
requests on that same identity until the cookie expires.

Four details are load-bearing and easy to get wrong:

**Headless costs nothing once the browser stops announcing it.** This used to say a
headless build gives itself away through a software WebGL renderer, and to run a
virtual display on a server instead. Measured over six challenged hosts, both claims
were wrong. What gives headless away is one substring: its User-Agent says
``HeadlessChrome``. With the token left in, none of the six cleared; with it removed,
all six cleared, as fast as headed. Forcing the software renderer on a machine that
has a GPU changed nothing — all six still cleared — so the renderer was never the
tell. The solver now strips the token itself, and **headless is the default** — most
places this runs have no display to put a window on, and the ones that do get one by
asking. A visible window is worth opening only where somebody can reach into it, which
is why asking for it also buys the interactive solve budget.

**In a container, set the clock before blaming anything else.** A container is UTC
unless told otherwise, and a browser whose timezone disagrees with where its address
geolocates is read as automation. Same six challenged hosts, same binary, same egress
address: **1 of 6 under UTC and 5 of 6 with ``TZ`` matching the exit.** Nothing else
measured came close — a full font set was worth the sixth host and only once the clock
was right, and the browser's version none at all. On Windows there is nothing to set: Chrome
reads neither ``TZ`` nor a switch there, and reports the machine's zone.

**An address can be asked for a click, and then no setting helps.** From one datacentre address
every challenged host showed the widget's box to tick. A hidden browser, driven or left alone,
and a window nobody touched all waited there until the time ran out, with the clock right or
wrong. That is :attr:`SolveResult.pending`, and it wants a person, another address, or a
solver that was told it may press the box (:mod:`scraper.tick`).

**The browser build shows through too, and a virtual display does not hide it.**
Debian's ``chromium`` cleared 1 of the same 6 even with the clock corrected, because
it omits the ``Google Chrome`` brand from ``Sec-CH-UA``, which every request carries.
That is a property of the binary rather than of how it is displayed, so reaching for
Xvfb is answering the wrong question. Install the browser a real visitor would run.

**WebRTC has to stay behind the proxy.** A STUN request can expose the host's real
address even when every HTTP request goes through the proxy, which unbinds the
identity by leaking past it, silently. Which flag achieves that was measured, and it is
not the obvious ones: see :data:`WEBRTC_FLAG`.

**So does the automation flag.** Blink otherwise sets ``navigator.webdriver`` to
true, which is one boolean saying "this is automated" that every detector reads and
nothing else on the page can argue with. Measured while building the CDP solver:
without ``--disable-blink-features=AutomationControlled`` it cleared none of six
challenged hosts, spending the full 60s on each; with it, the first two cleared in
under nine seconds. A driver library may set this for you — this library does not
rely on that, since the cost of it being absent is every solve failing slowly.

This module defines the contract and the parts every solver shares; the bundled
implementation that speaks to a browser is :mod:`scraper.cdp`. :class:`BrowserSolver`
is a small protocol and anything satisfying it plugs in — a patched Chromium build, a
Firefox driven over a non-CDP protocol, or a paid solving service.

A browser has a second use, and it is not escalation. When a page's HTML is a shell
that JavaScript fills in, nothing is blocking and no layer is binding — a clearance
does not help, because plain HTTP with the cookie returns the same empty shell. That
is what :meth:`BrowserSolver.render` is for, and why it is not a tier.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
)

from .diagnosis import Action, Diagnosis, diagnose, is_interstitial, is_still_challenged
from .exceptions import ScraperError, TierUnavailable
from .identity import Clearance, Identity
from .layers import Layer
from .transport import same_site
from .utils.signals import AbortSignal, acquire

logger = logging.getLogger(__name__)

_RENDER_POLL = 0.25
"""How often to ask whether a rendering page is done.

Short because the whole point of a ``wait_for`` selector is that the wait ends on
evidence: a page that hydrates in 200ms should cost 200ms, not a settle interval
chosen for pages with no selector at all."""

CLEARANCE_FALLBACK_TTL = 900.0
"""Assumed clearance lifetime when the cookie carries no expiry.

Deliberately shorter than the platform default, which the site operator can
configure anyway. Over-estimating means requests are sent with a dead cookie and
the resulting challenge reads as a solver failure.
"""

MAX_PROFILES = 8
"""Browser profile directories to keep under the profile root.

A profile is tens of megabytes, and a proxied exit id carries a session key — so every
rotation that reaches a solve leaves another one behind, without limit. Keying them
coarsely is not the alternative: for a pool endpoint the URL is constant while the exit
IP is not, so one shared profile would hand a fresh session the history of a burnt exit.
"""

_PROFILE_GRACE = 300.0
"""Seconds a profile is left alone regardless of the cap.

Two scrapers can share a data dir, and each solver only serialises against itself, so
the directory being deleted must not be one another process has a browser in.
"""

_DEFAULT_SLOTS = 1
_slots: Dict[str, threading.BoundedSemaphore] = {}
_slots_guard = threading.Lock()
"""How many browsers of each engine this process may drive at once.

A per-instance lock is not enough. Nothing stops a caller building one solver per thread,
and a scraper is documented as safe to share between threads, so the shape appears as soon
as anyone parallelises: each instance launches its own browser and none of them knows about
the others.

What that costs is worse than slowness. Past the limit Firefox answers `session.new` with
"Maximum number of active sessions" and Chrome simply exits, and both surface here as
`ProtocolError: the browser exited immediately` — indistinguishable from a site refusing
the request. The failure then reads as evidence about the *site*, and a survey built on it
will confidently record working hosts as blocked.

The limit is per engine rather than global, because the constraint is per browser binary
and its profile: a Firefox session cap says nothing about Chrome. So a Firefox solve and a
Chrome solve may run at the same time, and two Firefox solves may not.
"""

CLEARANCE_COOKIE = "cf_clearance"
"""The cookie that says a visitor was let through. The others below come with it, and one of
them comes with the challenge page as well."""

_SOLVED_COOKIES = (CLEARANCE_COOKIE, "__cf_bm", "cf_chl_rc_ni")

_ANUBIS_PASS = re.compile(r"(.+)-auth(?:-.+)?")
_ANUBIS_CHECK = re.compile(r"(.+)-cookie-verification(?:-.+)?")
"""What Anubis calls the cookie of a visitor it let through, and the one of its check page.

Both start with a prefix that the operator can choose, and may end in a hash of the settings.
The second is there from the start and says nothing about passing. It does give the prefix away,
so a pass is recognised under a name nobody has seen before.
"""

PAGE_STATUS = "(performance.getEntriesByType('navigation')[0] || {}).responseStatus || 0"
"""The expression for the HTTP status of the page a browser is on."""

PAGE_CONTENT = "document.readyState === 'loading' ? null : document.documentElement.outerHTML"
"""The expression for the page a browser is on, or ``null`` while it is still reading it.

One expression, because asked as two questions the page can start over between them. Why a page
that is still arriving is not handed on is told at :func:`look_at`.
"""

PAGE_CALLS = (
    "JSON.stringify(performance.getEntriesByType('resource')"
    ".filter(e => e.initiatorType === 'fetch' || e.initiatorType === 'xmlhttprequest')"
    ".map(e => [e.name, e.initiatorType, e.responseStatus || 0]))"
)
"""The expression for what the page's own script asked for, as JSON. See :class:`PageCall`.

Read from the page's Resource Timing once it has run, and not from the protocol's network
events. Those need a domain turned on before the page loads, which the solvers turn on
nothing for, and are a different set of messages in each of the two protocols. A string,
because BiDi hands an array back as a tree of typed nodes and CDP as the values."""

PAGE_OUTLINE = """(() => {
  const skip = /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|TEXTAREA)$/;
  const size = new Map();
  const walk = document.createTreeWalker(document.documentElement, NodeFilter.SHOW_TEXT);
  for (let node = walk.nextNode(); node; node = walk.nextNode()) {
    const length = node.nodeValue.trim().length;
    if (!length || skip.test(node.parentNode.nodeName)) continue;
    for (let e = node.parentNode; e && e.nodeType === 1; e = e.parentNode)
      size.set(e, (size.get(e) || 0) + length);
  }
  const named = e => !!e.id || e.classList.length > 0;
  const inside = new Set();
  for (const [e, length] of size) {
    if (!named(e)) continue;
    let up = e.parentElement;
    while (up && !named(up)) up = up.parentElement;
    if (up && length >= size.get(up) * 0.8) inside.add(up);
  }
  const parts = new Map();
  for (const [e, length] of size) {
    if (!named(e) || inside.has(e)) continue;
    const name = e.localName + (e.id ? '#' + e.id : '')
      + [...e.classList].slice(0, 3).map(c => '.' + c).join('');
    const part = parts.get(name) || [name, 0, 0, 0];
    part[1] += length;
    part[2] += 1;
    part[3] += e.children.length;
    parts.set(name, part);
  }
  return JSON.stringify({
    title: document.title,
    text: size.get(document.documentElement) || 0,
    parts: [...parts.values()].sort((a, b) => b[1] - a[1]).slice(0, 6),
  });
})()"""
"""The expression for what a page holds, as JSON: its title, how much text, and where it is.

For a render whose selector never appeared. The text is counted once over the text nodes
and added up the tree, which is one pass; ``innerText`` of every element is a layout each.
An element is named by its id and classes, since that is what a selector is written from,
and one without either is not listed. A wrapper is left out when one named element inside
it has four fifths of its text: ``#app`` holds everything on every such page and says
nothing. Elements of one name are one entry with their number, or the forty rows of a list
would be the whole answer and the list itself, which is what to wait for, would not be in
it. Text that a style hides is counted too, so this is where to look and no proof."""

_OUTLINE_WAIT = 5.0
"""Seconds the outline of a page may take. The render it is read for has already run out of
time, and a page that hangs its script must not hold the browser slot for a description."""

HEADLESS_TOKEN = "HeadlessChrome/"
"""The substring a headless Chrome puts in its own User-Agent.

The entire headless penalty, measured: with it present none of a corpus of
challenged hosts cleared, and with it gone all of them did. See the module docstring.
"""


WEBRTC_FLAG = "--webrtc-ip-handling-policy=disable_non_proxied_udp"
"""The one flag that keeps WebRTC from sending UDP around the proxy.

Measured, because the two flags here before it were believed and neither did this.
Chrome was pointed at a proxy and a page asked for a STUN server on the local network;
a packet arriving there is one that went around the proxy.

- ``--disable-webrtc`` is not a flag Chrome has. ``RTCPeerConnection`` stayed defined
  and the packets arrived.
- ``--disable-features=WebRtcHideLocalIpsWithMdns`` turns *off* the protection that
  shows a page a random ``.local`` name in place of the machine's address. With it the
  page read the private address of the machine directly, which a stock Chrome hides.
- ``--force-webrtc-ip-handling-policy`` with the same value changed nothing either.
- This one: no packet, and no candidate address offered to the page at all.

It matters most on the addresses that exist to hide the real one. A solve through Tor
that leaks the machine's own address over STUN has told the site who is asking.
"""


def chrome_proxy(url: str) -> str:
    """*url* in the form Chrome's ``--proxy-server`` accepts, or refuse to guess.

    Two ways a perfectly good proxy URL is not one Chrome can use, and neither says so:

    **``socks5h`` is not a scheme it knows.** The flag is rejected whole and every
    navigation then fails with ``ERR_NO_SUPPORTED_PROXIES``. Safe to translate, because
    Chrome's ``socks5`` already resolves names at the proxy — which is all the ``h``
    ever asked for.

    **Credentials cannot travel at all.** Chrome implements no SOCKS5
    username/password authentication, and userinfo in the flag makes it reject the
    whole thing regardless of scheme — measured, including for ``http://``. Dropping
    the credentials and launching anyway would be worse than failing: for a pool
    endpoint the username *is* the session key, so the browser would leave by a
    different exit than the requests that go on to replay its clearance, and the
    clearance would be dead on arrival. That reads as "the solver does not work", and
    the retry it provokes re-solves forever.
    """
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    if parsed.username or parsed.password:
        raise TierUnavailable(
            "browser",
            "this proxy needs credentials and a browser cannot send them; solve "
            "through an address that does not, or turn the browser tier off",
        )
    scheme = {"socks5h": "socks5", "socks4a": "socks4"}.get(parsed.scheme, parsed.scheme)
    return urllib.parse.urlunsplit((scheme, parsed.netloc, "", "", ""))


def launch_flags(
    proxy: Optional[str] = None,
    *,
    user_agent: str = "",
    extra: Optional[Sequence[str]] = None,
) -> List[str]:
    """The command line every bundled solver starts Chrome with.

    Shared rather than copied per solver because the WebRTC flag is load-bearing and
    omitting it fails silently: nothing errors, no request is refused, the address
    simply stops being the one the identity was built on.
    """
    flags = [
        # A STUN request reaches the network directly and reports the host's
        # real address, which unbinds the identity without any request failing.
        WEBRTC_FLAG,
        # Without this Blink sets `navigator.webdriver` to true, which is a single
        # boolean saying "automated" that every detector reads. Measured: a browser
        # driven over CDP without it cleared none of three challenged hosts in 60s
        # each, and all three with it.
        "--disable-blink-features=AutomationControlled",
    ]
    if user_agent:
        flags.append(f"--user-agent={user_agent}")
    if proxy:
        flags.append(f"--proxy-server={chrome_proxy(proxy)}")
    flags.extend(extra or ())
    return flags


HAS_WEBGL = "!!document.createElement('canvas').getContext('webgl')"
"""The expression for whether the browser can draw WebGL. It needs no page to be open."""

SOFTWARE_GL_FLAGS = ("--use-angle=gl-egl", "--ignore-gpu-blocklist")
"""The flags with which Mesa draws WebGL for a Chrome that has no graphics card.

Measured from one address on three hosts that show the box of a check. Chrome in a Linux
container had no WebGL, and each host answered every press of its box by showing the box again.
With these two flags, and ``libgl1-mesa-dri``, ``libegl1`` and ``libgles2`` installed, the same
browser was let in after one press. Neither flag does anything without the other. SwiftShader,
Chrome's own software renderer, did not help: with it the box came back as before.
"""

_OWN_GL_FLAGS = ("--use-angle", "--use-gl", "--disable-gpu", "--enable-unsafe-swiftshader")


def wants_software_gl(asked: Optional[bool], extra: Sequence[str], platform: str) -> Optional[bool]:
    """Whether :data:`SOFTWARE_GL_FLAGS` go on the command line, or ``None`` to look first.

    Args:
        asked: What the caller said. ``None`` leaves it to the browser.
        extra: The flags the caller added. One that chooses a renderer is the caller's answer.
        platform: ``sys.platform``. Only Linux is looked at: there Chrome has no renderer to
            fall back on, where Windows has one of its own and passed with it.
    """
    if asked is not None:
        return asked
    if any(flag.split("=", 1)[0] in _OWN_GL_FLAGS for flag in extra):
        return False
    if not platform.startswith("linux"):
        return False
    return None


BROWSER_MODES = ("auto", "headed", "headless")
"""How a solver is allowed to put a browser on screen.

``headless``
    Never show a window, whatever happens. A floor rather than a preference: it also
    rules out asking a person, which is what makes it the right setting for a server or
    a container where a window would be opened into a display nobody is attached to.

``headed``
    Always show one, from the first attempt. Costs a person's attention on every solve,
    and worth it only when watching the browser work is the point — debugging a site
    that behaves differently under automation, mostly.

``auto``
    Start hidden and show a window only if the unattended attempt fails. Measured over
    46 challenged hosts, a corrected headless browser clears everything a headed one
    does, so a window buys nothing except the one thing it uniquely provides: somebody
    to answer a challenge the solver could not.
"""

HEADLESS_FIRST_SHARE = 0.4
"""How much of an interactive budget the unattended attempt may spend before escalating.

Escalation is only worth anything if a person still has time to act once the window opens,
and a headless attempt that has not cleared in forty percent of the budget is not about to.
The split is here rather than configurable because the two halves are not independent:
lengthening one shortens the other.
"""

HEADLESS_FIRST_MAX = 45.0
"""The longest the unattended attempt may run, however large the budget.

The share alone gave it two minutes of a five minute budget, on a site that was only ever
going to clear by hand. Asked of 12 challenged hosts, the few hidden solves that worked took
11 to 28 seconds, so the rest is time taken from the person, with nothing on screen.
"""


PERSON_AFTER = 10.0
"""Seconds a check that wants a person gets by itself, where somebody could be shown a window.

See :attr:`~scraper.Diagnosis.wants_person`. Some of them let a browser through without asking,
so it is not nothing. A bound and not a measurement."""


def unattended_budget(timeout: float) -> float:
    """How much of an interactive *timeout* to spend before opening a window."""
    return max(1.0, min(timeout * HEADLESS_FIRST_SHARE, HEADLESS_FIRST_MAX))


def resolve_mode(mode: Optional[str], headless: bool) -> str:
    """Settle a solver's browser mode, accepting the older boolean.

    ``headless=True`` has always meant "no window", so it maps to that mode unchanged.
    ``headless=False`` used to mean "always a window" and now maps to ``auto``, which
    shows one only when the hidden attempt fails — the same capability, without spending
    a person's attention on the solves that never needed them. ``headed`` remains
    reachable by name for callers that genuinely want the window every time.
    """
    if mode is None:
        return "headless" if headless else "auto"
    if mode not in BROWSER_MODES:
        raise ValueError(f"browser mode must be one of {BROWSER_MODES}, not {mode!r}")
    return mode


def has_display() -> bool:
    """Whether a window would be seen by anyone.

    Escalating to a visible window is worse than useless without one: on a server or in a
    container it trades a fast, honest failure for a slow one, having opened a window into
    a display nobody is attached to. Windows and macOS are assumed to have a desktop —
    neither runs headless as a normal deployment the way a Linux container does — while on
    Linux the X11 or Wayland variable is the only signal there is.
    """
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def run_quietly(argv: List[str]) -> bool:
    """Run *argv*, returning whether it succeeded. Never raises."""
    try:
        completed = subprocess.run(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            # An application without a console would flash one on Windows. Zero elsewhere.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _raise_darwin(executable: Optional[str]) -> bool:
    """Activate the owning application by its bundle name."""
    # /Applications/Firefox.app/Contents/MacOS/firefox -> "Firefox"
    bundle = next(
        (part[: -len(".app")] for part in Path(executable or "").parts if part.endswith(".app")),
        "",
    )
    if not bundle:
        return False
    return run_quietly(["osascript", "-e", f'tell application "{bundle}" to activate'])


def _raise_windows(pid: Optional[int]) -> bool:
    """Find the process's top-level window and pull it to the foreground.

    Through ``ctypes`` rather than a dependency, since the whole point is that this must
    not add one. Restore comes before activation because a minimised window cannot be
    focused, and that is the state a background-launched browser often starts in.
    """
    if not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        # Both are Windows-only attributes, so they are reached dynamically: importing
        # them by name would fail type checking on every other platform this ships to.
        user32 = getattr(ctypes, "windll").user32
        callback = getattr(ctypes, "WINFUNCTYPE")
        found: List[int] = []

        @callback(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _param):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(hwnd):
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(visit, 0)
        if not found:
            return False
        window = found[0]
        # Already in front: `SetForegroundWindow` would be a no-op, and skipping it avoids
        # spending a foreground-lock attempt that may not be granted twice.
        if user32.GetForegroundWindow() == window:
            return True
        # Restore before focusing. A minimised window cannot be brought forward, and a
        # browser launched by a background process often starts in exactly that state.
        user32.ShowWindow(window, 9)  # SW_RESTORE
        # Deliberately no AttachThreadInput: pywinauto, the most mature implementation of
        # this, removed it after it raised "the parameter is incorrect" whenever the
        # thread ids differed, which under an interpreter is the normal case.
        return bool(user32.SetForegroundWindow(window))
    except Exception:  # noqa: BLE001
        return False


def _raise_linux(pid: Optional[int]) -> bool:
    """Ask the window manager to activate the process's window.

    Only through tools the desktop already has: talking X11 directly would mean binding
    libX11 by hand and would still say nothing to a Wayland compositor. Where neither tool
    is installed this does nothing, which is the honest outcome — there is no portable way
    to raise a window on Linux, and pretending otherwise would be worse than the log line.
    """
    if not pid:
        return False
    if shutil.which("wmctrl") and run_quietly(["wmctrl", "-x", "-a", str(pid)]):
        return True
    if shutil.which("xdotool"):
        return run_quietly(
            ["xdotool", "search", "--pid", str(pid), "windowactivate", "--sync", "%1"]
        )
    return False


def raise_window(executable: Optional[str] = None, pid: Optional[int] = None) -> None:
    """Bring a headed browser to the front, so the person meant to solve it sees it.

    An interactive solve assumes someone notices the window and clicks. That assumption
    fails quietly when the browser is launched from a background process: it gets a taskbar
    or dock entry but no focus, so the window opens behind everything and the solve spends
    its whole budget waiting on a person who was never shown anything. Observed on macOS —
    a headed Firefox with no ``-headless`` flag, reporting ``interactive`` true, invisible
    until activated by hand — and the same shape is possible on the other desktops.

    Each platform is addressed the way it actually allows, with no new dependency: macOS
    activates the owning application, Windows walks its own windows and focuses the first
    visible one, and Linux defers to ``wmctrl`` or ``xdotool`` if the desktop has them.

    **This is a fallback, not the primary route** — callers should ask the browser first,
    through ``browsingContext.activate`` (BiDi) or ``Page.bringToFront`` (CDP). Both are
    specified to raise the window rather than merely switch tab, and Chromium implements
    the latter as ``WebContents::Activate`` straight onto the native window.

    They are still not sufficient, which was measured: with another application
    deliberately in front, the BiDi command returned success and left that application
    frontmost, while the call below moved focus from the identical starting state. The
    reason is not that the protocol asks for the wrong thing — it is that an operating
    system may refuse a focus change requested by a process that does not already hold
    focus. Windows names this (``SetForegroundWindow`` fails against the foreground lock)
    and macOS behaves the same way; the browser hits it on its own behalf just as we do.

    So the two are complementary rather than alternatives, and the protocol has one place
    where it is the *only* option: on Wayland a client cannot take focus, only be given
    it, so ``wmctrl`` and ``xdotool`` do nothing and the browser raising its own surface
    is the sanctioned path.

    Best-effort and silent throughout. Failing to raise a window must never fail a solve,
    and on Wayland, or on Linux with neither tool installed, there is nothing this can
    honestly do beyond what the protocol already tried.
    """
    if sys.platform == "darwin":
        raised = _raise_darwin(executable)
    elif sys.platform.startswith("win"):
        raised = _raise_windows(pid)
    else:
        raised = _raise_linux(pid)
    if not raised:
        logger.debug("could not raise the browser window on %s", sys.platform)


def honest_user_agent(reported: str) -> str:
    """*reported* with the headless giveaway taken out.

    Applied as a launch flag by every solver here, never through
    ``Network.setUserAgentOverride`` — the override looks equivalent and is not, since
    it suppresses ``Sec-CH-UA`` outright and trades a browser that admits to being
    headless for one that claims to be Chrome and sends no brands at all.
    """
    return reported.replace(HEADLESS_TOKEN, "Chrome/")


DROPPED = frozenset({"net::ERR_HTTP2_PROTOCOL_ERROR", "net::ERR_EMPTY_RESPONSE"})
"""What Chrome calls a request that the server took and then dropped without an answer.

The first over HTTP/2, the second over HTTP/1.1. The connection was made and is fine, so it is
the request that the server did not like. ``return 444`` in nginx does this.
"""

_ON_LINUX = re.compile(r"\(X11;[^)]*\)")


def on_windows(user_agent: str) -> str:
    """*user_agent* with Windows in the place of Linux, or empty if it does not say Linux.

    For a site that drops Chrome on Linux by its User-Agent, and for nothing else. Found live:
    readfrom.net reset every request of Chrome in a container, and opened for the same browser
    from the same address once this was the one thing changed. Chrome on Windows and Firefox on
    Linux were both served, hidden or not.

    Not a name to start with. The browser's ``Sec-CH-UA-Platform`` and its scripts still say
    Linux, and a check that compares them finds a browser that contradicts itself. A site that
    drops the honest name has nothing left to lose by that.
    """
    renamed, found = _ON_LINUX.subn("(Windows NT 10.0; Win64; x64)", user_agent, count=1)
    return renamed if found else ""


def passes(names: Iterable[str]) -> Set[str]:
    """Those of the cookies *names* that a site gives only to a visitor it has let through.

    For where there is no page to look at: a window that nothing is attached to, and a jar with
    somebody's login in it. A solver that sees the page has the better test, :func:`look_at`.

    Cloudflare and Anubis only. DataDome, DDoS-Guard and others set the same cookies with a
    refusal as with a pass, so for those a name proves nothing.
    """
    names = set(names)
    checks = {found.group(1) for found in map(_ANUBIS_CHECK.fullmatch, names) if found}
    given = {CLEARANCE_COOKIE} & names
    for name in names:
        found = _ANUBIS_PASS.fullmatch(name)
        if found and ("anubis" in found.group(1) or found.group(1) in checks):
            given.add(name)
    return given


def clearance_deadline(expiries: Dict[str, float]) -> float:
    """The soonest *future* expiry among the cookies a clearance rests on, or ``0``.

    Shared between solvers because disagreeing here gives the clearance the wrong
    lifetime, and the expensive direction is quiet: too long, and every request after
    the real expiry goes out with a dead cookie, so the challenge that comes back
    reads as the solver having failed rather than as the clock having run out.

    Expiries already in the past are ignored, and that is not a tidiness rule. A solve
    reads the whole jar for the origin out of a profile directory that persists between
    runs, so a ``__cf_bm`` left there by a visit half an hour ago is still in it — dead,
    and sooner than the ``cf_clearance`` the solve just earned. Adopting it made every
    clearance from a reused profile born expired: `usable_by` refused it immediately, the
    tier re-solved on the very next request, and the retrieval spent its whole attempt
    budget launching browsers before reporting the site as an unsolvable challenge.
    Measured against a live host, one stale cookie cost five solves and a lost chapter.
    """
    now = time.time()
    soonest = 0.0
    rests_on = passes(expiries).union(_SOLVED_COOKIES)
    for name, expires in expiries.items():
        if name not in rests_on or expires <= now:
            continue
        soonest = expires if soonest == 0.0 else min(soonest, expires)
    return soonest


class BrowserCookie(NamedTuple):
    """One cookie out of a browser's store, whichever protocol it was read over."""

    domain: str
    name: str
    value: str
    expires: float


def cookie_reaches(domain: str, hosts: Iterable[str]) -> bool:
    """Whether a browser sends a cookie of *domain* to one of *hosts*."""
    domain = domain.lower().lstrip(".")
    return any(host == domain or host.endswith("." + domain) for host in map(str.lower, hosts))


def www_or_not(url: str) -> Tuple[str, ...]:
    """The host of *url*, and the same one with ``www.`` added or taken off.

    A check commonly moves a visitor from the one to the other and lets them in there.
    """
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return (host, host[4:] if host.startswith("www.") else f"www.{host}") if host else ()


def site_cookies(
    cookies: Iterable[BrowserCookie], hosts: Iterable[str]
) -> Tuple[Dict[str, str], float]:
    """The cookies a browser would send to *hosts*, and when the clearance among them ends.

    A browser hands over its whole store, and a profile outlives the site it was first used
    for. A jar keyed by name can hold one ``cf_clearance``, so with two sites in the profile
    the last one listed won and the other was refused with somebody else's cookie. Found
    live: a site cleared in the browser every time and answered ``403`` to every request
    after it, from the day a second challenged site had been visited.

    A cookie without a domain is kept, since nothing says it belongs elsewhere.
    """
    wanted = [host for host in hosts if host]
    own = []
    for cookie in cookies:
        domain = cookie.domain.lower().lstrip(".")
        if not domain or cookie_reaches(domain, wanted):
            own.append((len(domain), cookie))
    # The narrowest domain last, so that it wins where a parent has the same name.
    own.sort(key=lambda item: item[0])
    jar = {cookie.name: cookie.value for _, cookie in own}
    return jar, clearance_deadline({cookie.name: cookie.expires for _, cookie in own})


def clearance_only(cookies: Dict[str, str]) -> Dict[str, str]:
    """*cookies* without anything that says who the visitor is, or empty without a clearance."""
    given = passes(cookies)
    if not given:
        return {}
    given.update(_SOLVED_COOKIES)
    return {name: value for name, value in cookies.items() if name in given}


def cookie_hosts(url: str, landed: str) -> Tuple[str, ...]:
    """The hosts whose cookies a visit to *url* brings back, given the page it ended on.

    The last page's host is wanted as well as the one asked for, because a challenge
    commonly moves a visitor from ``site.com`` to ``www.site.com`` and the clearance is
    issued there. Only while that is still the same site, though. A page can send the
    browser anywhere, and the profile holds cookies from every site it has been used for:
    a redirect to another one had that site's cookies filed as this one's clearance, and
    every request to this site then carried them.
    """
    asked = urllib.parse.urlsplit(url).hostname or ""
    if landed and same_site(url, landed):
        return (asked, urllib.parse.urlsplit(landed).hostname or "")
    return (asked,)


class SolveResult(NamedTuple):
    """What a browser brings back from a challenge.

    Args:
        user_agent: The browser's exact User-Agent. Required, not optional: the
            clearance is bound to it, so replaying the cookies without
            reproducing this string cannot work.
        expires_at: UNIX seconds, ``0`` when unknown.
        passed: The browser had the site's own page open, so the cookies count whatever they
            are called, and so does having none: a check may let the address in instead. Without
            it they count only under a name known from Cloudflare or Anubis, and a solver for any
            other check has to set it.
        pending: The check was still up when the time ran out. That is not the same as a
            refusal, and it is what a check that waits for a click looks like to a hidden
            browser. Found live: from one address every challenged host showed the box to tick,
            and a hidden browser, a window nobody touched and a matching clock all ended here.
        wants_person: With *pending*, the product whose check asked for what only a person
            gives, such as picking a picture. See :attr:`~scraper.Diagnosis.wants_person`.
        refusal: What the site showed in place of its page and of any check, such as "too many
            requests" or a block. Without it such a visit says only that nothing was earned, and
            whoever reads that tries again, from another address or with a person.
    """

    cookies: Dict[str, str]
    user_agent: str
    expires_at: float = 0.0
    passed: bool = False
    pending: bool = False
    wants_person: str = ""
    refusal: Optional[Diagnosis] = None

    @property
    def cleared(self) -> bool:
        # Cookies are not asked for with it. Found live: a browser was through the check of
        # StackProtect, which lets the address in, and one of the two sites had set none at all.
        if self.passed:
            return True
        return bool(passes(self.cookies)) or any(name in self.cookies for name in _SOLVED_COOKIES)

    def as_clearance(self, origin: str, identity: Identity) -> Clearance:
        """Bind this result to the identity that will replay it."""
        pinned = identity.pin(self.user_agent)
        return Clearance(
            origin=origin,
            cookies=dict(self.cookies),
            identity_token=pinned.token(),
            user_agent=self.user_agent,
            expires_at=self.expires_at or (time.time() + CLEARANCE_FALLBACK_TTL),
        )


class _OpenPage(Protocol):
    """What :func:`look_at` needs of a browser. Both bundled backends have it."""

    def content(self) -> Optional[str]:
        """The page, or ``None`` while the browser is still reading it."""
        ...

    def status(self) -> int: ...

    def location(self) -> str: ...

    def cookies(self, url: str) -> Tuple[Dict[str, str], float]: ...


class Look(NamedTuple):
    """What one look at a page says about the check that a browser was sent there to pass.

    Args:
        pending: The check is still up, so it is worth looking again.
        passed: The site's own page is open.
        wants_person: See :attr:`~scraper.Diagnosis.wants_person`.
        refusal: See :class:`SolveResult`.
    """

    pending: bool
    passed: bool
    cookies: Dict[str, str]
    expires_at: float
    wants_person: str = ""
    refusal: Optional[Diagnosis] = None


def look_at(browser: _OpenPage, url: str) -> Look:
    """Judge the page that *browser* is on, after it was sent to *url*.

    A pass used to be told by the name of its cookie, and only Cloudflare's names were known.
    Found live: a browser was through the check of an Anubis site in two seconds, and the solve
    was reported as failed. Names are no answer in general, since an operator can choose them and
    other products set the same ones with a refusal.

    That the check has gone is not enough either. Also found live: DDoS-Guard turns a visitor
    away for their country with a page that is no check, and sets three cookies with it. So the
    page goes through :func:`~scraper.diagnosis.diagnose` like any answer over HTTP, with the
    status and the cookie names that the browser has for it.

    A page that is still arriving says nothing yet. Found live: a site answered a pressed box by
    storing ``cf_clearance`` and asking again, two seconds later. Its check page is 313 KB with
    what marks it as one at the end, so for the half second in which the new one was being read
    nothing on it said check, and the cookie was there. A look in that half second ended the
    solve as passed, and a render handed the half-read page on as the site's.
    """
    page = browser.content()
    if page is None:
        return Look(pending=True, passed=False, cookies={}, expires_at=0.0)
    status = browser.status()
    # After the page. A cookie that opened it is there by now, and one read before may not be.
    cookies, expires_at = browser.cookies(url)
    names = "; ".join(f"{name}=" for name in cookies)
    seen = diagnose(status=status, headers={"set-cookie": names}, body=page)
    if is_interstitial(page):
        # A clearance the site stopped accepting stays in the profile. Counted as solved, it
        # is refused on every request and the window never opens.
        cookies = {}
    pending = is_still_challenged(page) or seen.action is Action.SOLVE
    return Look(
        pending=pending,
        # Without a status a refusal looks like a page, so an older browser that gives none is
        # left with the names.
        passed=bool(page and status) and seen.ok and same_site(url, browser.location()),
        cookies=cookies,
        expires_at=expires_at,
        wants_person=seen.wants_person,
        # Not without a status either. Words of a page that was served would then be read as an
        # error code.
        refusal=seen if status and seen.refused and not pending else None,
    )


class Showing(NamedTuple):
    """What the page that a render is waiting on shows.

    Args:
        up: Something of a check is on it, so it is not handed on as the site's own.
        check: It is the check itself, so somebody who answers it helps.
        wants_person: See :attr:`~scraper.Diagnosis.wants_person`.
        refusal: See :class:`SolveResult`.
        status: The HTTP status it came with, ``0`` when unknown.
        layer: With *check*, the layer that asks.
    """

    up: bool = True
    check: bool = False
    wants_person: str = ""
    refusal: Optional[Diagnosis] = None
    status: int = 0
    layer: Optional[Layer] = None

    def still_up(self) -> "StillUp":
        """What a render came to that ended here, on the check itself."""
        return StillUp(self.wants_person, self.layer or Layer.MANAGED_CHALLENGE, self.refusal)

    def error(self, url: str, timeout: float, wait_for: Optional[str], held: str) -> "RenderError":
        """The error of a render that ended here, on a page that is not the check itself."""
        missing = f"{wait_for} never appeared" if wait_for else "it was still a challenge"
        if wait_for and self.status >= 400:
            missing += f" on a page that came with HTTP {self.status}"
        return RenderError(
            f"{url} did not render after {timeout:.0f}s: {missing}{held}",
            pending=not wait_for,
            refusal=self.refusal,
            status=self.status,
        )


def showing(browser: _OpenPage, url: str, page: str) -> Showing:
    """Read *page*, open in *browser* after it was sent to *url*, for a render.

    Asked four times a second, so the cookies, which name some products where the page does not,
    are read only for a page that came with an error.
    """
    status = browser.status()
    names = "; ".join(f"{name}=" for name in browser.cookies(url)[0]) if status >= 400 else ""
    seen = diagnose(status=status, headers={"set-cookie": names}, body=page)
    # On a page that was served, the marks of a check prove less: Cloudflare adds its script to
    # pages it has let through as well.
    check = is_interstitial(page) or (status >= 400 and seen.action is Action.SOLVE)
    check = check or bool(seen.wants_person)
    return Showing(
        up=check or is_still_challenged(page),
        check=check,
        wants_person=seen.wants_person,
        refusal=seen if status and seen.refused else None,
        status=status,
        layer=seen.layer if check else None,
    )


def worth_a_window(refusal: Optional[Diagnosis]) -> bool:
    """Whether a person may get further than the hidden browser that was shown *refusal*.

    With no refusal there was a check, or nothing that says otherwise. A site that turned away
    this browser may let an ordinary one in, and one that has had enough requests may offer a
    captcha. For the rest a window leaves by the same address and shows the same page, and
    whoever is sent to it finds nothing to answer. It used to open for a plain ``429`` too.
    """
    return refusal is None or refusal.action is Action.ESCALATE or bool(refusal.wants_person)


def unpassed(
    *,
    seconds: float,
    pending: bool = True,
    wants_person: str = "",
    attended: bool = False,
    ticks: bool = False,
) -> Tuple[str, str]:
    """What became of a check that a browser did not get past, and what to change about it.

    One place for a solve and for a render, since it is the same check either way.

    Args:
        pending: See :class:`SolveResult`.
        wants_person: See :class:`SolveResult`.
        attended: A person could have answered it in a window.
        ticks: The browser was told to press the box of a check.
    """
    if attended:
        of = f" of {wants_person}" if wants_person else ""
        return f"the check{of} was not passed in the browser window", ""
    if wants_person:
        # Neither time nor a tick is what this one waits for, so neither is advised.
        return (
            f"the check of {wants_person} asks for something only a person can do, such as "
            "picking a picture",
            "Let the solver open a window for a person, or ask from another address",
        )
    if not pending:
        return "the check went away, and the browser was given no pass", ""
    # Found live: "without a clearance cookie" was all that nine hosts in a row said, and each
    # was showing a box to tick. More time changes nothing there.
    said = f"the browser was still at the check when its {seconds:.0f}s ran out"
    if ticks:
        return (
            f"{said}, and ticking its box did not open it",
            "A window for a person may, or another address",
        )
    return (
        said,
        "It may be waiting for a click, which a hidden browser gives only when told to (`tick`). "
        "Otherwise let the solver open a window for a person, or ask from another address",
    )


class PageCall(NamedTuple):
    """One request that a rendered page's own script made, with ``fetch`` or an XHR.

    Most pages that need a browser are a shell that asks an API and draws the answer. The
    drawn page can be parsed, but the address underneath is what lasts: it is paginated, it
    has no selectors to go stale, and it usually answers plain HTTP. This is how to find it
    without reading the site's script.

    Args:
        url: The address asked for, as the page wrote it. Chosen by the page, so it is
            fetched with the same care as a link found in it.
        kind: ``fetch`` or ``xmlhttprequest``.
        status: The HTTP status of the answer. ``0`` when the browser does not say, as for
            an answer from another origin that did not allow the page to read it.
    """

    url: str
    kind: str
    status: int


_MAX_CALLS = 250
"""As many as a browser keeps of a page by default, so nothing is cut that it had."""

_MAX_CALL_URL = 4096

_MAX_PARTS = 6
"""How many elements a page is described by. Enough to choose from in one line of a message."""


def read_calls(raw: object) -> Tuple[PageCall, ...]:
    """The calls in a browser's answer to :data:`PAGE_CALLS`, in the order they were made.

    Empty for anything else, such as the answer of a page that replaced ``performance``:
    what a page did besides is no reason to lose the page. A call repeated to the letter,
    as a page that polls does, is listed once.
    """
    if not isinstance(raw, str):
        return ()
    try:
        rows = json.loads(raw)
    except ValueError:
        return ()
    found: Dict[PageCall, None] = {}
    for row in rows if isinstance(rows, list) else []:
        match row:
            case [str(url), str(kind), int(status)] if (
                url.startswith(("http://", "https://")) and len(url) <= _MAX_CALL_URL
            ):
                found[PageCall(url, kind, status)] = None
        if len(found) >= _MAX_CALLS:
            break
    return tuple(found)


def _plain(text: object, limit: int) -> str:
    """*text* on one line and printable, for a message. It was written by the page."""
    kept = "".join(c if c.isprintable() else " " for c in str(text))
    kept = " ".join(kept.split())
    return kept if len(kept) <= limit else kept[: limit - 3] + "..."


def describe_page(raw: object) -> str:
    """What a page held, from a browser's answer to :data:`PAGE_OUTLINE`. Empty if unknown.

    For the message of a render whose selector never appeared. Found while writing sources:
    a wrong selector cost the whole timeout and said only that it never appeared, so the
    right one took four tries of 90 seconds each. Its author nearly always wants to choose
    from what is there.
    """
    if not isinstance(raw, str):
        return ""
    try:
        seen = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(seen, dict):
        return ""
    title = _plain(seen.get("title") or "", 80)
    text = seen.get("text")
    said = "The page"
    if title:
        said += f" was titled {title!r} and"
    if not isinstance(text, int) or text <= 0:
        return f"{said} held no text"
    said += f" held {text} characters of text"
    parts: List[str] = []
    listed = seen.get("parts")
    # Checked and cut here too. A page can replace what the expression is written with.
    for part in listed[:_MAX_PARTS] if isinstance(listed, list) else []:
        match part:
            case [str(name), int(length), int(count), int()] if count > 1:
                parts.append(f"{_plain(name, 60)} x{count} ({length} characters)")
            case [str(name), int(length), int(), int(children)]:
                parts.append(f"{_plain(name, 60)} ({length} characters, {children} children)")
    return f"{said}, the most in: {'; '.join(parts)}" if parts else said


class _Evaluates(Protocol):
    def evaluate(self, expression: str, *, timeout: float = 30.0) -> object: ...


def calls_of(browser: _Evaluates) -> Tuple[PageCall, ...]:
    """What the page that *browser* is on asked for by script. Empty if it cannot say."""
    try:
        return read_calls(browser.evaluate(PAGE_CALLS, timeout=_OUTLINE_WAIT))
    except SolveError:
        # A fault of the protocol. The page is in hand already, and it is what was asked for.
        return ()


def what_it_held(browser: _Evaluates) -> str:
    """A sentence on the page that *browser* is on, to end a :class:`RenderError` with."""
    try:
        said = describe_page(browser.evaluate(PAGE_OUTLINE, timeout=_OUTLINE_WAIT))
    except SolveError:
        return ""
    return f". {said}" if said else ""


class RenderedPage(str):
    """A rendered page's HTML, carrying the address the browser ended on.

    A ``str``, so whatever took the HTML from :meth:`BrowserSolver.render` still does.
    :attr:`url` is what :attr:`~scraper.ScraperConfig.public_only` checks once a render
    is done. The browser follows redirects and runs the page's script by itself, so the
    address it was sent to says nothing about the one whose content came back: a public
    page could send it to a machine on the network, and that machine's page was returned.

    Args:
        url: ``location.href`` when the page was read. Empty when unknown, which a check
            reads as nothing to check.
        cookies: What the browser held for the site when the page was read, by name. For a
            caller that hands the visit on, as a service that solves for somebody else does:
            the page and the pass then come from one browser, not from two visits.
        user_agent: The browser's exact User-Agent, which those cookies are bound to.
        expires_at: When the pass among the cookies ends, in UNIX seconds. ``0`` when unknown.
        status: The HTTP status the page came with. ``0`` when unknown.
        calls: What the page's own script asked for while it ran, in order. Where a page
            is a shell around an API, the API is among them. Empty when the solver does
            not say, which is not the same as a page that asked for nothing.
    """

    url: str
    cookies: Dict[str, str]
    user_agent: str
    expires_at: float
    status: int
    calls: Tuple[PageCall, ...]

    def __new__(
        cls,
        html: str,
        url: str = "",
        *,
        cookies: Optional[Mapping[str, str]] = None,
        user_agent: str = "",
        expires_at: float = 0.0,
        status: int = 0,
        calls: Iterable[PageCall] = (),
    ) -> "RenderedPage":
        page = super().__new__(cls, html)
        page.url = url
        page.cookies = dict(cookies or {})
        page.user_agent = user_agent
        page.expires_at = expires_at
        page.status = status
        page.calls = tuple(calls)
        return page


class SolveError(ScraperError):
    """A browser broke off before it could say how a check ended.

    Its own fault or this machine's, and not the site's answer. A browser that did come to an
    end without a pass is a :class:`SolveResult` that says so.
    """

    url = ""
    """The page the browser was wanted for, where that is known."""


class SolverUnavailable(SolveError):
    """No browser could be used at all, so the site has not been asked by one.

    None is installed, the one that is does not start, or the service that has one does not
    answer or has none free. The next page fails the same way until somebody looks at it.
    """


class RenderError(ScraperError):
    """A browser ran but the page never produced what was asked for.

    Args:
        wants_person: The product whose check was on the page to the end and asked for what
            only a person gives. See :attr:`~scraper.Diagnosis.wants_person`.
        pending: The check was still up when the time ran out, as in :class:`SolveResult`.
        refusal: What the site showed in place of the page. :meth:`Scraper.render` raises that
            as :class:`~scraper.Blocked`, as any other retrieval does, so this is for a caller
            that asks a solver itself.
        status: The HTTP status that the page came with, ``0`` when unknown. A ``404`` says that
            there is no such page, where the message alone reads as a selector that is wrong.
        layer: With *pending*, the layer whose check it was.
    """

    url = ""
    """The page that was asked for, where that is known."""

    def __init__(
        self,
        message: str = "",
        *,
        wants_person: str = "",
        pending: bool = False,
        refusal: Optional[Diagnosis] = None,
        status: int = 0,
        layer: Optional[Layer] = None,
    ) -> None:
        super().__init__(message)
        self.wants_person = wants_person
        self.pending = pending
        self.refusal = refusal
        self.status = status
        self.layer = layer if layer is not None or refusal is None else refusal.layer

    @property
    def met(self) -> Optional[Diagnosis]:
        """What the site put in the way of the page, or ``None`` if it was the page that came."""
        if self.refusal is not None:
            return self.refusal
        if not self.pending or self.layer is None:
            return None
        return Diagnosis(
            Action.SOLVE,
            self.layer,
            "the site showed a check in place of the page",
            wants_person=self.wants_person,
        )


class StillUp(NamedTuple):
    """What a render came to when the check was on the page to the end."""

    wants_person: str = ""
    layer: Layer = Layer.MANAGED_CHALLENGE
    refusal: Optional[Diagnosis] = None

    def error(self, url: str, timeout: float) -> RenderError:
        said = f"{url} did not render after {timeout:.0f}s: it was still a challenge"
        if self.wants_person:
            said += f", the check of {self.wants_person}, which only a person can answer"
        return RenderError(
            said,
            wants_person=self.wants_person,
            pending=True,
            refusal=self.refusal,
            layer=self.layer,
        )


def set_browser_slots(count: int, engine: str = "") -> None:
    """Allow *count* browsers of *engine* at once, or of every engine when unnamed.

    Raise it only when the machine can genuinely drive more: each browser is a real
    process with its own profile directory, and exceeding what the platform allows does
    not queue — it fails in a way that looks like the site blocking you.
    """
    if count < 1:
        raise ValueError("at least one browser slot is required")
    global _DEFAULT_SLOTS
    with _slots_guard:
        if engine:
            _slots[engine] = threading.BoundedSemaphore(count)
        else:
            _DEFAULT_SLOTS = count
            _slots.clear()


def _slots_for(engine: str) -> threading.BoundedSemaphore:
    with _slots_guard:
        if engine not in _slots:
            _slots[engine] = threading.BoundedSemaphore(_DEFAULT_SLOTS)
        return _slots[engine]


@contextmanager
def browser_slot(
    engine: str,
    timeout: Optional[float] = None,
    signal: Optional[AbortSignal] = None,
) -> Iterator[None]:
    """Hold one of *engine*'s browser slots for the duration of the block.

    Waits rather than failing, because the caller asked for a solve and queueing is a
    better answer than an error that reads like a block. *timeout* bounds that wait for
    callers who would rather give up than hold a worker, and *signal* ends it for one that
    was cancelled.
    """
    semaphore = _slots_for(engine)
    if not acquire(semaphore, timeout, signal):
        raise TierUnavailable(
            engine,
            f"no {engine} slot came free within {timeout:.0f}s; another solve is holding it",
            "",
        )
    try:
        yield
    finally:
        semaphore.release()


class BrowserSolver:
    """Drives a real browser through a challenge, and renders a page on request.

    Implementations must honour *proxy* exactly. Solving on a different address
    than the one the requests will use produces a clearance that is dead on
    arrival — the single most common way this pattern is implemented wrong.
    """

    name = "browser"

    interactive = False
    """Whether a person can reach this browser and finish a challenge by hand.

    The solve loop already detects success by polling, and does not care who cleared
    the page — so a human needs no protocol of their own, only enough time. What this
    buys is :attr:`ScraperConfig.interactive_solve_timeout` instead of the unattended
    budget. True of a visible window on a desktop; false of a server, a container, and
    of a solving service that has no window at all.
    """

    engine = "browser"
    """Which browser binary this solver drives, used to bound concurrency.

    Solvers sharing an engine share a slot, because the limit that matters is per binary
    and its profile directory — two Firefox sessions collide where a Firefox and a Chrome
    do not. A solver driving something else, or a remote service driving nothing local,
    should name itself so it is not queued behind a browser it never launches.
    """

    cancellable = False
    """Whether :meth:`solve` and :meth:`render` take a ``signal`` and stop when it is set.

    Declared rather than assumed, because a solver written before there was one would fail
    on an argument it does not know. True means both accept ``signal=``, anything with
    ``is_set()`` or ``None``, and raise :class:`~scraper.Aborted` soon after it is set.
    Without it a cancelled retrieval ends only when the solver does, which for a window
    waiting on a person is :attr:`ScraperConfig.interactive_solve_timeout`.
    """

    impersonation = "chrome"
    """Which impersonation profile a clearance from this solver binds to.

    Read by :meth:`ScraperConfig.profile` to decide what every request to every origin
    then presents, because a clearance is bound to a TLS fingerprint as much as to a
    User-Agent and the two have to agree. Override it in a solver driving something
    other than Chrome; the default is what every bundled solver drives, and the
    conservative guess for a service whose browser is not knowable from here.
    """

    def solve(
        self,
        url: str,
        *,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> SolveResult:
        raise NotImplementedError

    def render(
        self,
        url: str,
        *,
        wait_for: Optional[str] = None,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> str:
        """Return *url*'s HTML after the page has run.

        Args:
            wait_for: A CSS selector the content is behind. Polled for until it
                exists, and :class:`RenderError` if it never does — returning the
                shell instead would hand the caller a page that parses to nothing
                and reports no error, which is the failure this exists to prevent.

        Optional, unlike :meth:`solve`: a solving service can answer a challenge
        without being able to render anything, and it says so here rather than
        pretending with an empty page.

        Return a :class:`RenderedPage` to say where the browser ended. Under
        :attr:`~scraper.ScraperConfig.public_only` that address is checked before the
        page is handed back. A plain ``str`` is still accepted, and then only the
        address the browser was sent to is checked.
        """
        raise TierUnavailable(self.name, "this solver cannot render a page", url)

    def close(self) -> None:
        """Release anything long-lived. Called when the scraper closes."""


class CallableSolver(BrowserSolver):
    """Wraps a plain function as a solver.

    The escape hatch for anything not bundled: a Firefox-based anti-detect build,
    a patched Playwright, a paid solving API. The callable receives the same
    arguments as :meth:`BrowserSolver.solve` and returns a :class:`SolveResult`.

    Args:
        renderer: Optional, and separate because the two capabilities are
            independent — a solving API answers challenges and renders nothing,
            while a headless browser may do the reverse.
    """

    def __init__(
        self,
        func: Callable[..., SolveResult],
        *,
        name: str = "callable",
        renderer: Optional[Callable[..., str]] = None,
    ) -> None:
        self._func = func
        self._renderer = renderer
        self.name = name

    def solve(
        self,
        url: str,
        *,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> SolveResult:
        return self._func(url, proxy=proxy, profile_dir=profile_dir, timeout=timeout)

    def render(
        self,
        url: str,
        *,
        wait_for: Optional[str] = None,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> str:
        if self._renderer is None:
            return super().render(
                url, wait_for=wait_for, proxy=proxy, profile_dir=profile_dir, timeout=timeout
            )
        return self._renderer(
            url, wait_for=wait_for, proxy=proxy, profile_dir=profile_dir, timeout=timeout
        )


def profile_dir_for(root: Optional[Path], exit_id: str) -> Optional[Path]:
    """The browser profile directory to use for *exit_id*.

    One directory per address, which is the point rather than a detail. Cookie and
    session age are behavioural signals, so a profile reused across a run
    accumulates the history that makes the session look established — and sharing
    one profile between addresses would attach that history to whichever address
    happens to be in use, which is how a clean exit inherits a burnt one's
    session.
    """
    if root is None:
        return None
    # Keyed on the address, not the exit id. An id is `direct#<origin>` so the
    # concurrency gate and stored clearances can be per origin, but a Chrome profile is
    # tens of megabytes and a consumer with a few hundred sources would keep one each.
    address = "direct" if exit_id.startswith("direct#") else (exit_id or "direct")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", address)[:64]
    path = Path(root) / safe
    path.mkdir(parents=True, exist_ok=True)
    prune_profiles(Path(root), keep=path)
    return path


def prune_profiles(root: Path, *, keep: Optional[Path] = None) -> int:
    """Delete the least recently used profiles beyond :data:`MAX_PROFILES`.

    Returns how many were removed. Anything touched within :data:`_PROFILE_GRACE`
    is left alone even when over the cap, since it may be open in another process.
    """
    try:
        found = [item for item in root.iterdir() if item.is_dir()]
    except OSError:
        return 0
    if len(found) <= MAX_PROFILES:
        return 0

    def touched(item: Path) -> float:
        try:
            return item.stat().st_mtime
        except OSError:
            return 0.0

    now = time.time()
    found.sort(key=touched, reverse=True)
    removed = 0
    for stale in found[MAX_PROFILES:]:
        if stale == keep or now - touched(stale) < _PROFILE_GRACE:
            continue
        shutil.rmtree(stale, ignore_errors=True)
        removed += 1
    if removed:
        logger.debug("removed %d stale browser profile(s) from %s", removed, root)
    return removed
