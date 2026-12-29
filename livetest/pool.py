"""Reaching the local tor-pool, shared by the harness scripts.

The pool is taken to run with `AUTH_DISABLED=true`, as the README and lightnovel-crawler's
compose file start it, and is never asked whether it does. It used to be, and an answer that
was late or missing counted as a pool that wants a login. The login then failed, and every
scenario that needs the pool was `inconclusive` though nothing was wrong with it.

The proxy password is a placeholder rather than empty. It has to be non-empty: urllib3's
`SOCKSProxyManager` only splits userinfo that contains a colon, so `socks5h://session@host:9250`
sends no username at all — and the username *is* the session key, so every scenario would
quietly share one exit and the stickiness ones would fail for a reason nothing in the run
reports.

For a pool that does check, set `TORPOOL_TOKEN` to a token that may use its proxy and its API.
"""

from __future__ import annotations

import os
import socket
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List
from urllib.parse import urlsplit

import requests


def _api() -> str:
    """Where the pool's API is: what `TORPOOL_API` says, else whichever known port answers.

    8080 is the container the README starts, and 8183 the one in lightnovel-crawler's compose
    file. Both publish the proxy on 9250, so while only the first was tried, a pool that was
    up and in use read as missing and every scenario that needs one went unrun.
    """
    named = os.environ.get("TORPOOL_API", "")
    if named:
        return named
    known = ("http://127.0.0.1:8080", "http://127.0.0.1:8183")
    for url in known:
        try:
            # 503 is a pool whose Tor is still connecting, and `ready` says so.
            if requests.get(f"{url}/health", timeout=2).status_code in (200, 503):
                return url
        except requests.RequestException:
            continue
    return known[0]


API = _api()
SOCKS = os.environ.get("TORPOOL_SOCKS", "socks5h://127.0.0.1:9250")

# Stands in for the password an open pool reads and drops. Non-empty on purpose — see
# the module docstring.
OPEN_TOKEN = "tp_auth_disabled"


def _call(method: str, path: str) -> requests.Response:
    headers = {"Authorization": f"Bearer {token()}"}
    return requests.request(method, f"{API}{path}", headers=headers, timeout=10)


def get(path: str) -> object:
    return _call("GET", path).json()


def session(key: str) -> Dict[str, Any]:
    """What the pool knows about one session, or `{}` when it has never seen it.

    Read from the pool rather than from the library, which is what is being tested.
    """
    reply = _call("GET", f"/api/sessions/{key}")
    if reply.status_code == 404:
        return {}
    reply.raise_for_status()
    return dict(reply.json())


def _rows() -> List[Dict[str, Any]]:
    return list(_call("GET", "/api/instances").json())


def instances() -> List[Dict[str, Any]]:
    """The instances that can take traffic now."""
    return [row for row in _rows() if row.get("ready")]


def withdrawn(instance: Any) -> bool:
    """Whether the pool has lately taken *instance* out of service for a failure.

    It takes the sessions off it as well, at any moment and on any caller's report, so one
    that is missing there is not the library's doing.
    """
    states = {row["id"]: (row.get("health") or {}).get("state") for row in _rows()}
    return states.get(instance) in ("quarantined", "remediating", "probation")


def listening(port: int) -> bool:
    """Whether anything answers on *port* of the pool's host."""
    try:
        with socket.create_connection((urlsplit(SOCKS).hostname or "", port), timeout=1.0):
            return True
    except OSError:
        return False


def browser_ports() -> Dict[int, int]:
    """The ports a browser can use from here, each with its instance. Empty when none is open.

    The pool says which port a session is on and not where they start, so a session is
    made for the question and dropped again. Its name is new each time, or two scripts
    running at once would drop each other's.
    """
    key = f"livetest-{uuid.uuid4().hex[:12]}"
    try:
        _call("POST", f"/api/sessions/{key}/rotate")
        found = session(key)
    finally:
        _call("DELETE", f"/api/sessions/{key}")
    if not found.get("session_port"):
        return {}
    base = int(found["session_port"]) - int(found["instance"])
    found_ports = {base + row["id"]: row["id"] for row in instances()}
    return {port: instance for port, instance in found_ports.items() if listening(port)}


def token() -> str:
    """The password half of the proxy credential, which an open pool reads and drops."""
    return os.environ.get("TORPOOL_TOKEN") or OPEN_TOKEN


def ready() -> str:
    """`""` when the pool is usable, otherwise the reason it is not.

    Used as a scenario precondition. Reporting "not run, and here is why" is the
    whole point: a scenario that runs without its infrastructure still emits steps
    and a verdict, and those read as findings about the library.
    """
    try:
        health = requests.get(f"{API}/health", timeout=5)
        if health.status_code != 200:
            return f"tor-pool at {API} answered HTTP {health.status_code}"
    except requests.RequestException as exc:
        return f"no tor-pool at {API} ({type(exc).__name__}) - see livetest/README.md"
    return ""


def ready_for_browser() -> str:
    """`""` when a browser on this machine can leave by the pool, otherwise the reason."""
    blocked = ready()
    if blocked:
        return blocked
    if not browser_ports():
        return (
            f"tor-pool at {API} has no port a browser can use from here - set "
            "SESSION_PORT_BASE and publish one port per instance, see livetest/README.md"
        )
    return ""


def _refuse(client: socket.socket) -> None:
    with client:
        client.settimeout(10)
        try:
            client.recv(257)  # the methods it offers
            client.sendall(b"\x05\x02")  # a username and a password, please
            client.recv(513)
            client.sendall(b"\x01\x01")  # RFC 1929: refused
        except OSError:
            pass


@contextmanager
def refusing_proxy() -> Iterator[str]:
    """A SOCKS5 proxy on this machine that refuses every login, as a pool that checks does.

    An open pool has nothing to refuse, so a wrong token would simply work there. The two
    answers are the bytes tor-pool sends.
    """
    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve() -> None:
            while True:
                try:
                    client, _ = server.accept()
                except OSError:
                    return  # closed: the scenario is over
                threading.Thread(target=_refuse, args=(client,), daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()
        yield f"socks5h://127.0.0.1:{server.getsockname()[1]}"
