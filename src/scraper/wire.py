"""One JSON-RPC channel, for both browser protocols.

CDP and WebDriver BiDi are the same shape on the wire: an object with an ``id`` goes
out, an object carrying that ``id`` comes back, and events carrying none are
interleaved. That is the whole of the transport, and it is why a Firefox backend costs
a vocabulary rather than a rewrite.

What carries the messages is a separate matter. Firefox offers a WebSocket and nothing
else. Chrome offers one too, and a pipe, and :class:`PipeSocket` is why the pipe is the
one used.

They differ in exactly one place, which :func:`describe_error` absorbs. Everything else
here is protocol-agnostic on purpose — put a CDP or BiDi assumption in this module and
the next backend pays for it.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from typing import Any, Callable, Dict, Optional

from .browser import SolveError, SolverUnavailable
from .exceptions import MissingDependency
from .utils.signals import POLL, AbortSignal, check

logger = logging.getLogger(__name__)

MAX_FRAME = 64 * 1024 * 1024
"""Cap on one protocol message.

The library default is 1 MiB, which a page's own HTML clears without difficulty — and
the failure is a closed connection mid-solve rather than anything naming a size."""


class ProtocolError(SolveError):
    """The browser answered a command with an error, or stopped answering."""


class NoAnswer(ProtocolError):
    """A command whose answer did not come in time."""


class NotStarted(ProtocolError, SolverUnavailable):
    """The browser is there and does not come up: it exits at once, or never answers."""


class PageNotLoaded(ProtocolError):
    """The browser works, and no page arrived: an unknown host, or an exit that is down.

    Args:
        net_error: The browser's own word for it, such as ``net::ERR_NAME_NOT_RESOLVED``.
    """

    def __init__(self, message: str = "", net_error: str = "") -> None:
        super().__init__(message)
        self.net_error = net_error


def cannot_start(executable: str, error: OSError) -> str:
    """Why *executable* did not run. With its path, which Windows leaves out of the error."""
    return f"the browser could not be started ({executable}: {error.strerror or error})"


def connect() -> Any:
    try:
        from websockets.sync.client import connect as _connect
    except ImportError as exc:
        raise MissingDependency("cdp", "driving a browser over a debugging protocol") from exc
    return _connect


def describe_error(reply: Dict[str, Any]) -> str:
    """What went wrong, in whichever way this protocol says it.

    The one place the two vocabularies are not the same shape. CDP puts an object under
    ``error`` with the text in ``message``; BiDi puts a code *string* there and the
    detail in a sibling ``message``. Reading either shape as the other raises an
    ``AttributeError`` from inside the transport, which buries the actual failure.
    """
    error = reply.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error)
    detail = reply.get("message")
    return f"{error}: {detail}" if detail else str(error)


class PipeSocket:
    """The two ends of a browser's debugging pipe, with a socket's three methods.

    Chrome will take its commands over a pair of inherited pipes in place of a TCP
    port, one JSON message at a time with a NUL after each. That is worth the second
    carrier because a port on the loopback interface is open to everything on the
    machine: any local process, another user's included, could find it and drive the
    browser, cookies and all, for as long as a solve ran. A pipe belongs to the two
    processes holding its ends.

    Reading happens on a thread of its own, since a pipe has no read with a timeout
    that works the same on every platform and a command must be able to give up.
    """

    def __init__(self, write_fd: int, read_fd: int) -> None:
        self._out = os.fdopen(write_fd, "wb")
        self._in = os.fdopen(read_fd, "rb", buffering=0)
        self._inbox: "queue.Queue[Optional[str]]" = queue.Queue()
        threading.Thread(target=self._pump, name="scraper-debug-pipe", daemon=True).start()

    def _pump(self) -> None:
        pending = bytearray()
        try:
            while len(pending) <= MAX_FRAME:
                chunk = self._in.read(64 * 1024)
                if not chunk:
                    break
                pending.extend(chunk)
                while (end := pending.find(b"\0")) >= 0:
                    self._inbox.put(pending[:end].decode("utf-8", "replace"))
                    del pending[: end + 1]
        except (OSError, ValueError):
            pass
        finally:
            # Closed from this thread and no other. Closing a pipe end that another
            # thread is blocked reading waits for that read on Windows, and the read
            # only returns when the browser has gone.
            try:
                self._in.close()
            except OSError:
                pass
            self._inbox.put(None)

    def send(self, raw: str) -> None:
        self._out.write(raw.encode("utf-8") + b"\0")
        self._out.flush()

    def recv(self, timeout: Optional[float] = None) -> str:
        try:
            message = self._inbox.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("nothing arrived on the debugging pipe") from None
        if message is None:
            self._inbox.put(None)
            raise ConnectionError("the debugging pipe closed")
        return message

    def close(self) -> None:
        """Close our end for writing, which is also what tells the browser to go."""
        try:
            self._out.close()
        except (OSError, ValueError):
            logger.debug("the debugging pipe did not close cleanly", exc_info=True)


class WsClient:
    """Send a command, get the matching reply.

    Synchronous, and single-caller by construction: a solver holds its lock for the
    whole of a solve, so there is never a second command in flight and correlation
    needs no more than reading until the id matches. Events arriving in between go to
    :attr:`on_event` where one is set, and are dropped otherwise rather than queued.

    Args:
        url: A WebSocket endpoint to connect to.
        sock: Something already connected, with ``send``, ``recv`` and ``close``, in
            place of *url*. How a :class:`PipeSocket` is driven by the same client.
    """

    def __init__(self, url: str = "", *, open_timeout: float = 10.0, sock: Any = None) -> None:
        if sock is None:
            sock = connect()(url, open_timeout=open_timeout, max_size=MAX_FRAME)
        self._sock = sock
        self._next_id = 0
        self.on_event: Optional[Callable[[Dict[str, Any]], None]] = None
        """Called with each event that arrives while a reply is waited for. It runs inside
        :meth:`send`, so what it asks of the browser has to go through :meth:`post`."""

    def post(
        self, method: str, params: Optional[Dict[str, Any]] = None, *, session: str = ""
    ) -> int:
        """Issue *method* without waiting for its reply, and return its id."""
        self._next_id += 1
        # `params` always travels, even empty. CDP tolerates it missing and BiDi does
        # not — it answers `Expected "params" to be an object, got undefined`, which
        # reads like a bug in the command rather than in the envelope.
        message: Dict[str, Any] = {"id": self._next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        self._sock.send(json.dumps(message))
        return self._next_id

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: str = "",
        timeout: float = 30.0,
        signal: Optional[AbortSignal] = None,
    ) -> Dict[str, Any]:
        """Issue *method* and return its ``result``.

        *session* is CDP's flattened session id, sent as ``sessionId``. BiDi carries
        its session on the connection instead and leaves this empty.

        *signal* stops the wait for the answer, not the command: the browser goes on with
        it, and a late reply is skipped like any other that nobody is waiting for.
        """
        request_id = self.post(method, params, session=session)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NoAnswer(f"{method} did not answer within {timeout:.0f}s")
            check(signal)
            try:
                raw = self._sock.recv(timeout=remaining if signal is None else min(POLL, remaining))
            except TimeoutError as exc:
                if signal is not None:
                    continue  # one slice of the wait, and the deadline above is what ends it
                raise NoAnswer(f"{method} did not answer within {timeout:.0f}s") from exc
            except Exception as exc:  # noqa: BLE001 - a dropped socket is a solve failure
                raise ProtocolError(f"the browser stopped answering during {method}") from exc
            try:
                reply = json.loads(raw)
            except ValueError:
                continue
            if reply.get("id") != request_id:
                # An event, or a reply to something nobody waits for.
                if self.on_event is not None and "id" not in reply:
                    self.on_event(reply)
                continue
            if "error" in reply or reply.get("type") == "error":
                raise ProtocolError(f"{method}: {describe_error(reply)}")
            return reply.get("result") or {}

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:  # noqa: BLE001 - closing a dead socket is not a failure
            logger.debug("the protocol socket did not close cleanly", exc_info=True)
