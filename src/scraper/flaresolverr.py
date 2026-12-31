"""A solver that is somewhere else: a service asked over HTTP, in FlareSolverr's interface.

Layers 6 to 9 want a real browser, and nothing says it has to be on this machine. A server
image may carry no Chrome, and one browser can serve several processes. So the visit is handed
to a service: it opens the page in its own browser, waits out the check, and answers with the
cookies and the User-Agent that the pass is bound to. The interface is the one FlareSolverr
made common, ``POST /v1`` with ``{"cmd": "request.get", ...}``, so an existing FlareSolverr or
Byparr is asked the same way as a service built on this library.

Three things decide whether what comes back is of any use, and none of them shows as an error:

**The service has to leave by the address the requests will use.** A pass is bound to the
address that earned it. The proxy of the request is sent along and the service is expected to
solve through it, so the service must reach that proxy under the same name. With no proxy the
service's own address has to be this process's own, which holds on one machine and behind one
router, and not across two networks.

**The User-Agent is the service's, not ours.** It comes back with the cookies and the identity
is pinned to it, as with a local solve. The profile is Chrome's, since every such service
drives a Chromium.

**A page that was reached is not a pass.** FlareSolverr answers ``ok`` for any page that is not
Cloudflare's check, a refusal of another product included. So ``ok`` alone is not counted:
the names of the cookies decide, as with any solver that cannot say more. A service built on
this library says more, in ``solution.passed``, ``pending``, ``wantsPerson``, ``refusal``,
``pageStatus`` and ``unavailable``, and then that is taken.

Nothing is kept between calls. FlareSolverr's sessions hold a browser open at the service, and
a pass that outlives the call is already kept here, by the clearance tier.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from .browser import (
    BrowserCookie,
    BrowserSolver,
    RenderedPage,
    RenderError,
    SolveError,
    SolveResult,
    SolverUnavailable,
    StillUp,
    cookie_hosts,
    site_cookies,
)
from .diagnosis import Action, Diagnosis
from .layers import Layer

logger = logging.getLogger(__name__)

_CONNECT = 10.0
_ASK = 5.0
"""Seconds for the question of what the service is. Short, since a solve may wait on it."""

_GRACE = 20.0
"""Seconds the service gets on top of the time it was given, to start a browser and answer.

Without it the connection is dropped at the moment the service would have said why it failed,
and the failure reads as a network fault."""

_STILL_UP = ("timeout after", "still a challenge", "still at the check")
"""Words of an error that say the check was still there when the time ran out.

The first is FlareSolverr's own, for any solve that did not end in time."""


def service_proxy(proxy: Optional[str]) -> Optional[Dict[str, str]]:
    """*proxy* as the interface takes it: the address, and a login beside it if it has one.

    ``socks5h`` is sent as ``socks5``. The service hands the address to a Chromium, which does
    not know the first and resolves names at the proxy under the second anyway.
    """
    if not proxy:
        return None
    parts = urlsplit(proxy)
    scheme = "socks5" if parts.scheme == "socks5h" else parts.scheme
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    address = f"{scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    asked = {"url": address}
    if parts.username:
        asked["username"] = parts.username
    if parts.password:
        asked["password"] = parts.password
    return asked


def read_cookies(listed: Any) -> List[BrowserCookie]:
    """The cookies of an answer, whichever of the two names their end is given under."""
    cookies: List[BrowserCookie] = []
    for entry in listed if isinstance(listed, list) else []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        ends = entry.get("expires", entry.get("expiry"))
        cookies.append(
            BrowserCookie(
                domain=str(entry.get("domain") or ""),
                name=str(entry["name"]),
                value=str(entry.get("value") or ""),
                expires=float(ends) if isinstance(ends, (int, float)) and ends > 0 else 0.0,
            )
        )
    return cookies


def still_up(reply: Dict[str, Any]) -> bool:
    """Whether a failed *reply* says that the check was still up at the end."""
    if "pending" in reply:
        return bool(reply["pending"])
    message = str(reply.get("message") or "").lower()
    return any(words in message for words in _STILL_UP)


def person_asked(reply: Dict[str, Any]) -> str:
    """The product that a failed *reply* names as the one whose check wants a person."""
    named = reply.get("wantsPerson")
    # It ends up in an error, and it is somebody else's text.
    return " ".join(named.split())[:60] if isinstance(named, str) else ""


def tell_refusal(refusal: Diagnosis) -> Dict[str, Any]:
    """*refusal* as a service built on this library puts it in ``refusal`` of its answer.

    Beside the solution of a visit that ended on such a page, and beside the message of one that
    failed. Here and not in the service, so that one module has both ends of it.
    """
    return {
        "action": refusal.action.value,
        "layer": int(refusal.layer) if refusal.layer is not None else None,
        "detail": refusal.detail,
        "wantsPerson": refusal.wants_person,
    }


def read_refusal(said: Dict[str, Any]) -> Optional[Diagnosis]:
    """What the site showed the service's browser, if *said* tells of a refusal.

    The other end of :func:`tell_refusal`. Anything that is not one of its answers is taken for
    none: it is somebody else's text, and it decides whether a site is asked again.
    """
    told = said.get("refusal")
    if not isinstance(told, dict):
        return None
    number = told.get("layer")
    try:
        action = Action(told.get("action"))
        layer = Layer(number) if type(number) is int else None
    except ValueError:
        return None
    detail = told.get("detail")
    seen = Diagnosis(
        action,
        layer,
        " ".join(detail.split())[:200] if isinstance(detail, str) else "",
        wants_person=person_asked(told),
    )
    return seen if seen.refused else None


class FlareSolverrSolver(BrowserSolver):
    """Asks a FlareSolverr-compatible service to pass a check or to render a page.

    Args:
        endpoint: Where the service is, as in ``http://127.0.0.1:8191``. With or without the
            ``/v1`` at the end.
        token: Sent as a bearer token when set. FlareSolverr itself has no such thing and
            ignores it.
        interactive: Whether a person can reach the service's browser and finish a check in
            it. ``None`` asks the service, once: one built on this library says so, and any
            other is taken not to have a window.
    """

    name = "flaresolverr"
    engine = "flaresolverr"
    impersonation = "chrome"

    def __init__(
        self,
        endpoint: str,
        *,
        token: str = "",
        interactive: Optional[bool] = None,
    ) -> None:
        base = endpoint.strip().rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        if urlsplit(base).scheme not in ("http", "https") or not urlsplit(base).hostname:
            raise ValueError(f"not the address of a solving service: {endpoint!r}")
        self.endpoint = base
        self._token = token
        self._interactive = interactive
        self._about: Optional[Dict[str, Any]] = None
        self._lock = threading.Lock()

    @property
    def interactive(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        if self._interactive is None:
            return bool(self.about().get("interactive"))
        return self._interactive

    @property
    def tick(self) -> bool:
        """Whether the service presses the box of a check, for what an error then suggests."""
        return bool(self.about().get("tick"))

    def about(self) -> Dict[str, Any]:
        """What the service says of itself at its front page. Asked once, and empty if it fails."""
        with self._lock:
            if self._about is None:
                try:
                    with self._session() as session:
                        reply = session.get(
                            f"{self.endpoint}/", timeout=(_CONNECT, _ASK), headers=self._headers()
                        )
                    said = reply.json()
                    self._about = said if isinstance(said, dict) else {}
                except (requests.RequestException, ValueError):
                    # Not kept: a service that is still starting says more on the next call.
                    return {}
            return self._about

    def solve(
        self,
        url: str,
        *,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> SolveResult:
        asked: Dict[str, Any] = {"returnOnlyCookies": True}
        reply = self._ask(url, proxy, timeout, asked)
        if reply.get("status") != "ok":
            if still_up(reply):
                return SolveResult(
                    cookies={}, user_agent="", pending=True, wants_person=person_asked(reply)
                )
            raise SolveError(self._said(reply))

        solution = reply.get("solution")
        solution = solution if isinstance(solution, dict) else {}
        user_agent = str(solution.get("userAgent") or "")
        if not user_agent:
            raise SolveError(
                f"the solving service at {self._where()} did not report a User-Agent; the "
                "clearance is bound to it and cannot be replayed without it"
            )
        landed = str(solution.get("url") or "")
        cookies, expires_at = site_cookies(
            read_cookies(solution.get("cookies")), cookie_hosts(url, landed)
        )
        return SolveResult(
            cookies=cookies,
            user_agent=user_agent,
            expires_at=expires_at,
            passed=bool(solution.get("passed", False)),
            pending=bool(solution.get("pending", False)),
            refusal=read_refusal(solution),
        )

    def render(
        self,
        url: str,
        *,
        wait_for: Optional[str] = None,
        proxy: Optional[str] = None,
        profile_dir: Optional[Path] = None,
        timeout: float = 60.0,
    ) -> str:
        # `waitFor` is not FlareSolverr's. A service that knows it waits for the selector, and
        # any other answers with the page as it was when the check had gone.
        asked: Dict[str, Any] = {"waitFor": wait_for} if wait_for else {}
        reply = self._ask(url, proxy, timeout, asked)
        if reply.get("status") != "ok":
            pending, refusal = still_up(reply), read_refusal(reply)
            if pending and refusal is None:
                raise StillUp(person_asked(reply)).error(url, timeout)
            # Both at once is "too many requests" with a box to tick on the page.
            raise RenderError(
                self._said(reply),
                pending=pending,
                refusal=refusal,
                status=_status(reply, "pageStatus"),
            )

        solution = reply.get("solution")
        solution = solution if isinstance(solution, dict) else {}
        html = solution.get("response")
        if not isinstance(html, str) or not html:
            raise RenderError(f"the solving service at {self._where()} answered without a page")
        if wait_for and solution.get("waitFor") != wait_for and not _has(html, wait_for):
            # Looked for here, since the service did not say that it had. Handing back the
            # shell would give the caller a page that parses to nothing and reports no error.
            raise RenderError(
                f"{url} did not render: {wait_for} never appeared",
                status=_status(solution, "status"),
            )
        landed = str(solution.get("url") or "")
        cookies, expires_at = site_cookies(
            read_cookies(solution.get("cookies")), cookie_hosts(url, landed)
        )
        return RenderedPage(
            html,
            landed,
            cookies=cookies,
            user_agent=str(solution.get("userAgent") or ""),
            expires_at=expires_at,
            status=_status(solution, "status"),
        )

    # --------------------------------------------------------------------- #

    def _ask(
        self,
        url: str,
        proxy: Optional[str],
        timeout: float,
        more: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Send one ``request.get`` and return what the service answered, failed or not.

        Raises:
            SolverUnavailable: There is no service there, or it says that it has no browser to
                send. Nothing is known of the site then.
        """
        payload: Dict[str, Any] = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": int(max(1.0, timeout) * 1000),
            **more,
        }
        through = service_proxy(proxy)
        if through:
            payload["proxy"] = through
        try:
            with self._session() as session:
                reply = session.post(
                    f"{self.endpoint}/v1",
                    json=payload,
                    headers=self._headers(),
                    timeout=(_CONNECT, timeout + _GRACE),
                )
        except requests.RequestException as error:
            raise SolverUnavailable(
                f"the solving service at {self._where()} did not answer ({type(error).__name__})"
            ) from error
        try:
            said = reply.json()
        except ValueError:
            said = None
        if not isinstance(said, dict):
            raise SolverUnavailable(
                f"the solving service at {self._where()} answered HTTP {reply.status_code} "
                "with something that is not its interface"
            )
        if said.get("status") != "ok" and said.get("unavailable") is True:
            raise SolverUnavailable(self._said(said))
        return said

    def _said(self, reply: Dict[str, Any]) -> str:
        message = " ".join(str(reply.get("message") or reply.get("error") or "").split())
        message = message.removeprefix("Error: ")
        # Its own words, which name the page it was on. Bounded: it is somebody else's text.
        return f"the solving service at {self._where()} failed: {message[:300] or 'no reason'}"

    def _where(self) -> str:
        # Without a login that the address may carry.
        parts = urlsplit(self.endpoint)
        return f"{parts.hostname}:{parts.port}" if parts.port else str(parts.hostname)

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    @staticmethod
    def _session() -> requests.Session:
        session = requests.Session()
        # The service is on this machine or beside it. A proxy from the environment would
        # carry the question, and the address of every page asked for, somewhere else.
        session.trust_env = False
        return session


def _status(said: Dict[str, Any], name: str) -> int:
    """The HTTP status under *name*, ``0`` where the service does not say."""
    status = said.get(name)
    return status if type(status) is int and 100 <= status < 600 else 0


def _has(html: str, selector: str) -> bool:
    try:
        return BeautifulSoup(html, "lxml").select_one(selector) is not None
    except Exception:  # noqa: BLE001 - a selector this parser cannot read proves nothing
        logger.debug("could not look for %s in the page", selector, exc_info=True)
        return False
