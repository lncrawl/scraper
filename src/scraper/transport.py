"""Getting bytes off the wire while emitting a browser's network signature.

Layers 2 to 5 — TLS fingerprint, post-quantum key share, HTTP/2 frame order,
header order and values — read different parts of the request, and a client built to
reproduce one browser's network stack answers all four in a single call. That is why
there is a single transport here rather than four settings, and why impersonation is
the default rather than an opt-in extra. An ordinary Python HTTP client can be
identified inside the first round trip; making that the default and impersonation the
special case gets the common path exactly backwards.

One tool is not one check. Measured apart, the headers decide most of what this
transport gains, the ``User-Agent`` above all, and the connection counts only once the
headers are right. The numbers are at :data:`scraper.layers.TRANSPORT_LAYERS`. Both are
still sent together, because a client that claims to be a browser in its headers should
connect like one, and a clearance is bound to the TLS fingerprint that earned it.

Two things this module deliberately does *not* do, both of which the previous
design did:

**No cipher rotation.** Reordering the cipher list per request does not produce a
browser fingerprint, it produces an unstable one — and an unstable TLS
fingerprint invalidates any clearance bound to it, so the feature actively breaks
the layer above.

**No header randomisation.** Header *order* is read, not just header values. A
profile emits a complete, correctly ordered set; writing over it with a
hand-assembled dictionary is how a client ends up claiming to be Chrome with
Python's header order.
"""

from __future__ import annotations

import logging
import os
import re
import socket
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple, Type
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.request import getproxies_environment

import requests
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar
from requests.structures import CaseInsensitiveDict
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from .exceptions import MissingDependency, NotAWebAddress, NotPublic, ResponseTooLarge
from .utils.address import is_public, require_public
from .utils.url_tools import extract_base

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 30
"""Redirects followed for one request. The number curl follows when left to it."""

DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
"""The largest body kept in memory, unless the caller says otherwise.

Far above any page, feed or image and far below what exhausts a process. A reply of
150 KiB unpacked into 150 MiB when this was measured, and nothing stopped it going on.
"""

_REDIRECTS = frozenset({301, 302, 303, 307, 308})

PORTABLE_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "content-type",
        "dnt",
        "pragma",
        "priority",
        "referer",
        "sec-ch-ua",
        "sec-ch-ua-mobile",
        "sec-ch-ua-platform",
        "sec-fetch-dest",
        "sec-fetch-mode",
        "sec-fetch-site",
        "sec-fetch-user",
        "te",
        "upgrade-insecure-requests",
        "user-agent",
    }
)
"""Headers that still go out once a request has left the site it was written for.

These describe the browser. Anything else was put there by the caller for one site, and
a key, a token or a cookie among them is not the next site's to read. An allow-list
because the names of such headers are the caller's own and cannot be listed.
"""

_SITE_OPTIONS = ("cookies", "auth")
"""Request options that are credentials for the site the request was written for."""

_BODY_OPTIONS = ("data", "json")

_MAX_PINS = 256
"""How many hosts a transport holds to their checked addresses at once."""

# Request options forwarded to the underlying client. Anything else is dropped, so
# a caller passing a requests-only keyword gets it ignored rather than raising
# from inside the transport. `proxy` is accepted as an alias for `proxies` — see
# `Transport._call_kwargs`, where the reason it cannot be dropped is spelled out.
_FORWARDED = (
    "headers",
    "data",
    "json",
    "params",
    "auth",
    "cookies",
    "timeout",
    "allow_redirects",
    "proxies",
    "verify",
    "cert",
)

_VERSION_IN_TARGET = re.compile(r"(\d+)")

TRANSPORT_ERRORS: Tuple[Type[BaseException], ...] = (requests.RequestException, OSError)
"""Exception types that mean "no response arrived".

``OSError`` is not padding: curl_cffi's own ``RequestException`` derives from it, so
one entry covers both clients and any transport a caller supplies that raises
socket-level errors. Catching the union is what lets the pipeline attribute a dead
connection to a layer instead of letting it escape unhandled.
"""


def encode_multipart(data: Any, files: Any) -> Tuple[bytes, str]:
    """The body and content type of a form that carries files, as requests builds them.

    curl_cffi refuses ``files``, and its own multipart object cannot be sent twice.
    """
    form = requests.Request("POST", "http://localhost/", data=data, files=files).prepare()
    assert isinstance(form.body, bytes)
    return form.body, str(form.headers["Content-Type"])


def resolve_target(target: str) -> str:
    """The concrete impersonation profile *target* selects.

    A family alias such as ``"chrome"`` resolves to whatever the installed build
    considers current, which is the reason to prefer one.
    """
    try:
        from curl_cffi.requests.impersonate import REAL_TARGET_MAP
    except ImportError:
        return target
    return str(REAL_TARGET_MAP.get(target, target))


def newest_target(family: str) -> str:
    """The newest profile the installed build has for *family*."""
    return resolve_target(family)


def stale_profile_warning(target: str) -> str:
    """A warning if *target* pins an older profile than the build offers, else ``""``.

    Pinning is a detection signal in its own right, for two reasons that compound:
    no real user runs a two-year-old browser, and an older profile predates the
    post-quantum key share that current builds all send — so a client claiming to
    be current Chrome without one contradicts its own User-Agent. A family alias
    has neither problem.
    """
    from curl_cffi.requests.impersonate import REAL_TARGET_MAP

    if target in REAL_TARGET_MAP:
        return ""
    family = re.split(r"\d", target, maxsplit=1)[0].rstrip("_")
    current = REAL_TARGET_MAP.get(family)
    if not current:
        return ""
    pinned = _VERSION_IN_TARGET.search(target)
    latest = _VERSION_IN_TARGET.search(current)
    if not pinned or not latest or int(pinned.group(1)) >= int(latest.group(1)):
        return ""
    return (
        f"impersonation target {target!r} is older than the available {current!r}. "
        f"A stale profile is itself a signal: use the bare {family!r} alias so the "
        "fingerprint tracks the newest supported build."
    )


def _bare_host(hostname: Optional[str]) -> str:
    host = (hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def same_site(source: str, target: str) -> bool:
    """Whether a request moving from *source* to *target* is still with the same site.

    Same host and port, a leading ``www.`` aside. A move from ``http`` to ``https`` on the default ports also
    counts, since that is a site upgrading its own visitor. The reverse does not:
    whatever was sent over TLS would go out in the clear.
    """
    before, after = urlsplit(source), urlsplit(target)
    # With and without `www.` is one site here as it is in memory, where a clearance
    # is filed under the host with the prefix taken off. Read as two, the commonest
    # redirect there is would drop the clearance and be challenged for it again.
    if _bare_host(before.hostname) != _bare_host(after.hostname):
        return False
    try:
        ports = (before.port, after.port)
    except ValueError:
        return False
    schemes = (before.scheme.lower(), after.scheme.lower())
    if schemes[0] == schemes[1]:
        return ports[0] == ports[1]
    return schemes == ("http", "https") and ports[0] in (None, 80) and ports[1] in (None, 443)


def portable_headers(headers: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """*headers* without what the caller wrote for one site. See :data:`PORTABLE_HEADERS`.

    A ``Referer`` is cut down to its origin, which is what a browser sends across
    sites: the full address can carry a token in its query string.
    """
    out = {key: value for key, value in (headers or {}).items() if key.lower() in PORTABLE_HEADERS}
    for key in list(out):
        if key.lower() == "referer" and out[key]:
            out[key] = extract_base(str(out[key]))
    return out


def redirect_step(
    method: str,
    url: str,
    response: requests.Response,
    kwargs: Mapping[str, Any],
) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """The request a redirect asks for next, or ``None`` when *response* is not one.

    Redirects are followed here and not by the client underneath, because the client
    follows them where nothing can look at the address in between. Left to curl, a
    reply could send a request on to ``ftp:`` or to an address on this network, and
    every header the caller set for one site went along to the next.

    Raises:
        NotAWebAddress: The redirect names a scheme other than ``http`` or ``https``.
    """
    location = response.headers.get("location")
    if response.status_code not in _REDIRECTS or not location:
        return None
    target = urldefrag(urljoin(response.url or url, location))[0]
    if urlsplit(target).scheme.lower() not in ("http", "https"):
        raise NotAWebAddress(target)

    following = dict(kwargs)
    verb = method.upper()
    # What a browser does, and what curl did: 303 turns anything but HEAD into GET, and
    # 301 and 302 turn a POST into one. 307 and 308 repeat the request as it was.
    if (response.status_code == 303 and verb != "HEAD") or (
        response.status_code in (301, 302) and verb == "POST"
    ):
        verb = "GET"
        for name in _BODY_OPTIONS:
            following.pop(name, None)
        following["headers"] = {
            key: value
            for key, value in (following.get("headers") or {}).items()
            if key.lower() not in ("content-type", "content-length")
        }
    # Belongs to the address that was asked for, and would be appended again.
    following.pop("params", None)

    if not same_site(response.url or url, target):
        for name in _SITE_OPTIONS:
            following.pop(name, None)
        following["headers"] = portable_headers(following.get("headers"))
    return verb, target, following


_SAME_ADDRESS = 2
"""How often one chain of redirects may arrive at the same address with the same method.

Twice, because a site that sets a cookie and sends the visitor back to where they were is
ordinary, and the second arrival is the one that is served. A third is a circle. Found
live: a site answering every request with a redirect to itself was asked thirty-one times
within a second before the count of redirects ended it."""


def _arrive(arrivals: Dict[Tuple[str, str], int], method: str, url: str) -> None:
    """Count a request about to be made to *url*, and refuse to go round a circle.

    Raises:
        requests.TooManyRedirects: The chain has been here before, more than once.
    """
    key = (method.upper(), url)
    arrivals[key] = arrivals.get(key, 0) + 1
    if arrivals[key] > _SAME_ADDRESS:
        raise requests.TooManyRedirects(f"sent back to the same address {arrivals[key] - 1} times")


def _proxied(url: str, kwargs: Mapping[str, Any]) -> bool:
    """Whether a request to *url* leaves through a proxy the caller named."""
    proxies = kwargs.get("proxies")
    if not proxies:
        single = kwargs.get("proxy")
        proxies = single if isinstance(single, dict) else {"all": single} if single else {}
    scheme = urlsplit(url).scheme.lower()
    return bool(proxies.get(scheme) or proxies.get("all"))


def _pin(url: str, addresses: List[str]) -> str:
    """A curl ``RESOLVE`` entry holding *url*'s host to *addresses*."""
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    listed = ",".join(f"[{item}]" if ":" in item else item for item in addresses)
    return f"{parts.hostname}:{port}:{listed}"


class Transport:
    """What the tiers call to make a request.

    Subclassed rather than duck-typed so the two implementations share the
    response adaptation and the cookie surface, which is where the fiddly parts
    are.

    A subclass implements :meth:`_send_once` and :meth:`_stream_once`, each a single
    exchange that follows nothing, and gets redirects from here. One that overrides
    :meth:`send` and :meth:`stream` whole owns its redirects, and the two settings
    below with them.
    """

    name = "transport"

    public_only = False
    """Refuse an address on this machine or its network, on every hop."""

    max_response_bytes = 0
    """The largest body :meth:`send` keeps. ``0`` keeps whatever arrives."""

    def send(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        follow = kwargs.pop("allow_redirects", True)
        arrivals: Dict[Tuple[str, str], int] = {}
        for _ in range(MAX_REDIRECTS + 1):
            _arrive(arrivals, method, url)
            response = self._send_once(method, url, kwargs, self._admit(url, kwargs))
            step = redirect_step(method, url, response, kwargs) if follow else None
            if step is None:
                return response
            method, url, kwargs = step
        raise requests.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects")

    @contextmanager
    def stream(
        self, method: str, url: str, **kwargs: Any
    ) -> Iterator[Tuple[requests.Response, Iterator[bytes]]]:
        follow = kwargs.pop("allow_redirects", True)
        arrivals: Dict[Tuple[str, str], int] = {}
        for _ in range(MAX_REDIRECTS + 1):
            _arrive(arrivals, method, url)
            with self._stream_once(method, url, kwargs, self._admit(url, kwargs)) as pair:
                step = redirect_step(method, url, pair[0], kwargs) if follow else None
                if step is None:
                    yield pair
                    return
            method, url, kwargs = step
        raise requests.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects")

    def _admit(self, url: str, kwargs: Mapping[str, Any]) -> List[str]:
        """The addresses this hop may connect to. Empty leaves the choice to the client.

        Raises:
            NotPublic: :attr:`public_only` is set and *url* is not a public address.
        """
        if not self.public_only:
            return []
        return require_public(url, resolve=not _proxied(url, kwargs))

    def _send_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> requests.Response:
        """One exchange, following nothing, connecting only to *addresses* if any."""
        raise NotImplementedError

    @contextmanager
    def _stream_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> Iterator[Tuple[requests.Response, Iterator[bytes]]]:
        raise NotImplementedError
        yield  # pragma: no cover - unreachable, satisfies the generator contract

    @property
    def cookies(self) -> RequestsCookieJar:
        raise NotImplementedError

    def set_cookie(self, name: str, value: str, *, domain: str = "", path: str = "/") -> None:
        raise NotImplementedError

    def clear_cookies(self, domain: str = "") -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    # -- shared helpers -------------------------------------------------------------

    @staticmethod
    def _call_kwargs(kwargs: Mapping[str, Any]) -> Dict[str, Any]:
        """The caller's keywords, filtered to what the client accepts.

        `proxy` is honoured as well as `proxies`. It is not a foreign keyword to drop
        quietly: it is curl_cffi's spelling of the same option, and this package sits on
        both curl_cffi and requests. Dropped, the request goes direct while the caller
        believes it is proxied — and the response is then read as evidence about the
        site rather than about the proxy that was never applied.
        """
        forwarded = {key: kwargs[key] for key in _FORWARDED if key in kwargs}
        single = kwargs.get("proxy")
        if single and "proxies" not in forwarded:
            forwarded["proxies"] = (
                single
                if isinstance(single, dict)
                else {
                    "http": single,
                    "https": single,
                }
            )
        return forwarded

    @staticmethod
    def _adapt(
        method: str,
        url: str,
        sent_headers: Mapping[str, str],
        raw: Any,
        *,
        buffered: bool = True,
    ) -> requests.Response:
        """Convert a foreign response object into a :class:`requests.Response`.

        *buffered* must be ``False`` on a streamed response. Reading ``raw.content``
        consumes the stream, so doing it here would leave the chunk iterator the caller
        is about to use with nothing in it.
        """
        out = requests.Response()
        out.status_code = int(getattr(raw, "status_code", 0))
        out.url = str(getattr(raw, "url", url))
        out.reason = getattr(raw, "reason", "") or ""
        out.encoding = getattr(raw, "encoding", None)
        out.headers = CaseInsensitiveDict(dict(getattr(raw, "headers", {}) or {}))
        if buffered:
            out._content = getattr(raw, "content", b"") or b""

        prepared = requests.PreparedRequest()
        prepared.method = method.upper()
        prepared.url = out.url
        # What actually went out, when the client will tell us. Diagnosis reads the
        # User-Agent from here to recognise a block that is really about a declared
        # crawler identity, and an impersonation profile supplies a User-Agent we
        # never wrote ourselves.
        actual = getattr(getattr(raw, "request", None), "headers", None)
        prepared.headers = CaseInsensitiveDict(dict(actual or sent_headers or {}))
        out.request = prepared

        jar = getattr(raw, "cookies", None)
        for cookie in getattr(jar, "jar", []) or []:
            out.cookies.set_cookie(cookie)
        return out


class ImpersonateTransport(Transport):
    """A curl-impersonate backed transport. The default, and the baseline.

    Args:
        target: Impersonation profile. Prefer a family alias — ``"chrome"``,
            ``"firefox"``, ``"safari"``, ``"edge"``, ``"chrome_android"`` — which
            tracks the newest build available.
        prefer_http3: Offer HTTP/3 where the origin advertises it, falling back to
            HTTP/2 otherwise. Current Chrome prefers it, so a client that only
            ever speaks HTTP/2 to an HTTP/3-enabled zone is a mild mismatch.
        verify: TLS verification. Turning it off is a debugging aid, not a
            bypass — nothing in the detection stack cares.
        public_only: Refuse an address on this machine or its network, on every hop
            of a redirect. See :attr:`ScraperConfig.public_only`.
        max_response_bytes: The largest body :meth:`send` keeps in memory, counted
            after decompression. ``0`` keeps whatever arrives. A stream is not counted:
            its caller reads it a piece at a time and decides for itself.
    """

    name = "impersonate"

    def __init__(
        self,
        target: str = "chrome",
        *,
        prefer_http3: bool = False,
        verify: bool = True,
        public_only: bool = False,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        try:
            from curl_cffi import CurlHttpVersion, CurlOpt
            from curl_cffi import requests as cffi
            from curl_cffi.curl import CURL_WRITEFUNC_ERROR
        except ImportError as exc:  # pragma: no cover - a broken install, not a code path
            raise MissingDependency("impersonate", "the impersonation transport") from exc

        warning = stale_profile_warning(target)
        if warning:
            logger.warning("%s", warning)

        self.target = target
        self.resolved = resolve_target(target)
        self.public_only = public_only
        self.max_response_bytes = max(0, max_response_bytes)
        self._verify = verify
        self._cookie_lock = threading.Lock()
        self._resolve_option = CurlOpt.RESOLVE
        self._stop_writing = CURL_WRITEFUNC_ERROR
        # Thread-local curl handles are curl_cffi's own answer to concurrent use,
        # so requests are not serialised here. Only the shared cookie jar is.
        # curl reads a dozen other protocols. Redirects are followed in this module, so
        # this is the floor under that and not the check itself.
        self._base_options: Dict[Any, Any] = {CurlOpt.PROTOCOLS_STR: "http,https"}
        self._pins: Dict[str, str] = {}
        self._pin_lock = threading.Lock()
        self._session = cffi.Session(
            impersonate=target,  # pyright: ignore[reportArgumentType] - any curl target label
            use_thread_local_curl=True,
            curl_options=dict(self._base_options),
        )
        self._http_version: Optional[Any] = CurlHttpVersion.V3 if prefer_http3 else None
        # Without this curl asks a plain http:// server to upgrade to HTTP/2. No browser does,
        # and some servers, uvicorn among them, then lose the body of the request.
        self._http_version_without_tls = CurlHttpVersion.V2TLS

    def _prepared(
        self, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> Dict[str, Any]:
        call = self._call_kwargs(kwargs)
        call.setdefault("verify", self._verify)
        call["allow_redirects"] = False
        if url.lower().startswith("http://"):
            call["http_version"] = self._http_version_without_tls
        elif self._http_version is not None:
            call["http_version"] = self._http_version
        if addresses:
            self._hold(url, addresses)
        return call

    def _hold(self, url: str, addresses: List[str]) -> None:
        """Make curl connect *url*'s host to *addresses* and nowhere else.

        The addresses that were checked are the ones connected to. Left to resolve the
        name again, curl can be given a different answer: a name that is public when it
        is checked and this machine a moment later.

        curl_cffi takes extra options for the session and not for one request, so the
        session carries an entry for each host lately asked for. They do not collide:
        an entry names its own host and port, and a request renews its own before it
        is sent.
        """
        parts = urlsplit(url)
        host = f"{parts.hostname}:{parts.port or (443 if parts.scheme.lower() == 'https' else 80)}"
        with self._pin_lock:
            self._pins.pop(host, None)
            self._pins[host] = _pin(url, addresses)
            while len(self._pins) > _MAX_PINS:
                del self._pins[next(iter(self._pins))]
            # Replaced whole and never changed in place: another thread may be
            # reading the one it took.
            self._session.curl_options = {
                **self._base_options,
                self._resolve_option: list(self._pins.values()),
            }

    def _check_peer(self, url: str, raw: Any, addresses: List[str]) -> None:
        """Refuse a reply that came from somewhere the check did not approve."""
        peer = str(getattr(raw, "primary_ip", "") or "")
        if addresses and peer and not is_public(peer):
            raise NotPublic(url, peer)

    def _send_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> requests.Response:
        call = self._prepared(url, kwargs, addresses)
        limit = self.max_response_bytes
        if not limit:
            raw = self._session.request(method, url, **call)  # pyright: ignore[reportArgumentType]
            self._check_peer(url, raw, addresses)
            return self._adapt(method, url, call.get("headers") or {}, raw)

        body = bytearray()
        overflowed = False

        def collect(chunk: bytes) -> int:
            nonlocal overflowed
            if len(body) + len(chunk) > limit:
                overflowed = True
                return self._stop_writing
            body.extend(chunk)
            return len(chunk)

        try:
            raw = self._session.request(  # pyright: ignore[reportCallIssue]
                method,  # pyright: ignore[reportArgumentType]
                url,
                content_callback=collect,
                **call,  # pyright: ignore[reportArgumentType]
            )
        except Exception:
            if overflowed:
                # Stopping the transfer is reported as a failed write, which would be
                # retried as a dropped connection and fetched in full again.
                raise ResponseTooLarge(url, limit) from None
            raise
        self._check_peer(url, raw, addresses)
        response = self._adapt(method, url, call.get("headers") or {}, raw)
        response._content = bytes(body)  # noqa: SLF001
        return response

    @contextmanager
    def _stream_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> Iterator[Tuple[requests.Response, Iterator[bytes]]]:
        call = self._prepared(url, kwargs, addresses)
        with self._session.stream(method, url, **call) as raw:  # pyright: ignore[reportArgumentType]
            self._check_peer(url, raw, addresses)
            response = self._adapt(method, url, call.get("headers") or {}, raw, buffered=False)
            yield response, raw.iter_content()

    @property
    def cookies(self) -> RequestsCookieJar:
        jar = RequestsCookieJar()
        for cookie in self._session.cookies.jar:
            jar.set_cookie(cookie)
        return jar

    def set_cookie(self, name: str, value: str, *, domain: str = "", path: str = "/") -> None:
        with self._cookie_lock:
            self._session.cookies.set(name, value, domain=domain, path=path)

    def clear_cookies(self, domain: str = "") -> None:
        with self._cookie_lock:
            if not domain:
                self._session.cookies.clear()
                return
            for cookie in list(self._session.cookies.jar):
                if cookie.domain and _cookie_reaches(cookie.domain, domain):
                    try:
                        self._session.cookies.delete(cookie.name, domain=cookie.domain)
                    except Exception:  # noqa: BLE001 - jar implementations differ
                        pass

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:  # noqa: BLE001 - closing must never raise
            pass


class PlainTransport(Transport):
    """An ordinary :mod:`requests` transport.

    Provided for unprotected hosts, localhost, and tests. By itself it is not a fallback
    for a protected site: it names itself ``python-requests``, its ClientHello reads as
    Python and it speaks HTTP/1.1. Of 207 live sites, 125 served a client like this one
    and 165 served a browser profile. The ``named`` tier sends its one request through
    one of these, under the caller's own name.

    Args:
        system_proxies: Whether a request with no proxy of its own may take one from the
            operating system's settings, as :mod:`requests` does. Without it only the
            proxy variables of the environment count, which is what curl reads. For a
            client that has to leave by the same address as an impersonating one: with a
            proxy in the Windows or macOS settings the two would otherwise part ways.
            A ``.netrc`` is not read then either.
    """

    name = "plain"

    def __init__(
        self,
        *,
        verify: bool = True,
        public_only: bool = False,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        system_proxies: bool = True,
    ) -> None:
        self._session = requests.Session()
        self._verify: Any = verify
        self._system_proxies = system_proxies
        if not system_proxies:
            self._session.trust_env = False
            if verify:
                # What requests would have read from the environment itself.
                self._verify = (
                    os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True
                )
        self.public_only = public_only
        self.max_response_bytes = max(0, max_response_bytes)
        if public_only:
            # Only these two schemes, and each connection is checked as it is made.
            self._session.adapters.clear()
            self._session.mount("http://", _PublicAdapter())
            self._session.mount("https://", _PublicAdapter())

    def _admit(self, url: str, kwargs: Mapping[str, Any]) -> List[str]:
        if self.public_only:
            # The name is not resolved here. The adapter looks at the address the
            # connection actually reached, which no second lookup can change.
            require_public(url, resolve=False)
        return []

    def _prepared(self, url: str, kwargs: Mapping[str, Any]) -> Dict[str, Any]:
        call = self._call_kwargs(kwargs)
        call.setdefault("verify", self._verify)
        call["allow_redirects"] = False
        call["stream"] = True
        if not self._system_proxies and not call.get("proxies"):
            found = _environment_proxies(url)
            if found:
                call["proxies"] = found
        return call

    def _send_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> requests.Response:
        response = self._session.request(method, url, **self._prepared(url, kwargs))
        limit = self.max_response_bytes
        body = bytearray()
        try:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                body.extend(chunk)
                if limit and len(body) > limit:
                    raise ResponseTooLarge(url, limit)
        finally:
            response.close()
        response._content = bytes(body)  # noqa: SLF001
        response._content_consumed = True  # noqa: SLF001  # pyright: ignore[reportAttributeAccessIssue]
        return response

    @contextmanager
    def _stream_once(
        self, method: str, url: str, kwargs: Mapping[str, Any], addresses: List[str]
    ) -> Iterator[Tuple[requests.Response, Iterator[bytes]]]:
        response = self._session.request(method, url, **self._prepared(url, kwargs))
        try:
            yield response, response.iter_content(chunk_size=64 * 1024)
        finally:
            response.close()

    @property
    def cookies(self) -> RequestsCookieJar:
        return self._session.cookies

    def set_cookie(self, name: str, value: str, *, domain: str = "", path: str = "/") -> None:
        self._session.cookies.set(name, value, domain=domain, path=path)

    def clear_cookies(self, domain: str = "") -> None:
        if not domain:
            self._session.cookies.clear()
            return
        for stored in list(self._session.cookies.list_domains()):
            if _cookie_reaches(stored, domain):
                try:
                    self._session.cookies.clear(stored)
                except KeyError:
                    # Another request of the same origin cleared it between the listing
                    # and here. Gone is what was wanted.
                    pass

    def close(self) -> None:
        self._session.close()


def _environment_proxies(url: str) -> Dict[str, str]:
    """The proxy that the environment's variables name for *url*, the way curl reads them.

    ``http_proxy``, ``https_proxy`` and ``all_proxy``, in either case, and none of them
    for a host that ``no_proxy`` lists. Not the settings of the operating system.
    """
    found = getproxies_environment()
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    for listed in found.get("no", "").split(","):
        listed = listed.strip().lower().lstrip(".")
        if listed and (listed == "*" or host == listed or host.endswith("." + listed)):
            return {}
    return {scheme: proxy for scheme, proxy in found.items() if scheme != "no"}


def _cookie_reaches(cookie_domain: str, host: str) -> bool:
    """Whether a cookie set for *cookie_domain* is sent to *host*.

    On a label boundary. A bare suffix test also matched ``notexample.com`` against
    ``example.com`` and cleared a different site's cookies.
    """
    owner = cookie_domain.lstrip(".").lower()
    host = host.lower()
    return bool(owner) and (host == owner or host.endswith("." + owner))


def _require_public_peer(sock: socket.socket) -> None:
    peer = str(sock.getpeername()[0])
    if not is_public(peer):
        sock.close()
        raise NotPublic(peer, peer)


class _PublicHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        _require_public_peer(sock)
        return sock


class _PublicHTTPSConnection(HTTPSConnection):
    # Runs before the TLS handshake, so nothing is sent to a refused address.
    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        _require_public_peer(sock)
        return sock


class _PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection  # pyright: ignore[reportAssignmentType]


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection  # pyright: ignore[reportAssignmentType]


class _PublicAdapter(HTTPAdapter):
    """Connects only to public addresses, checked on the socket itself.

    A proxied request is not held to this: its connection is to the proxy, through a
    manager of its own, and a proxy on this machine is a legitimate one.
    """

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPPool,
            "https": _PublicHTTPSPool,
        }
