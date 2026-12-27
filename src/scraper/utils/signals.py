"""Cancellation, as something a caller can hand in per request.

A scraper is shared — that is the point of it, since per-origin state is what the
behavioural layer reads — but cancellation is per unit of work. A consumer running
several jobs through one scraper needs to stop one of them, and the only lever used
to be the scraper's own attribute, so cancelling a job either stopped every other
job on that origin or forced a scraper per thread.

So anything with ``is_set()`` counts as a signal, and several combine. The scraper's
own signal is always one of them: ``abort()`` must keep stopping everything.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional, Protocol, Tuple, Union

from ..exceptions import Aborted

POLL = 0.25
"""How often a wait looks at its signal, in seconds.

Polled because a signal is anything with ``is_set()``, and that is all it can be asked."""


class AbortSignal(Protocol):
    """Anything that can report having been tripped. ``threading.Event`` is one."""

    def is_set(self) -> bool: ...


class AnySignal:
    """Set as soon as any of its members is.

    Deliberately not a ``threading.Event`` that a watcher thread mirrors into: the
    combination is read, never waited on, and a thread per in-flight request to
    maintain a copy of a boolean is a lot of machinery for ``or``.
    """

    __slots__ = ("_signals",)

    def __init__(self, *signals: Optional[AbortSignal]) -> None:
        self._signals: Tuple[AbortSignal, ...] = tuple(s for s in signals if s is not None)

    def is_set(self) -> bool:
        return any(signal.is_set() for signal in self._signals)


def combine(*signals: Optional[AbortSignal]) -> AbortSignal:
    """One signal reading as set when any of *signals* is.

    Returns the single member unchanged when there is only one, so the common case
    of no per-request signal costs nothing.
    """
    present = [signal for signal in signals if signal is not None]
    if len(present) == 1:
        return present[0]
    return AnySignal(*present)


def check(signal: Optional[AbortSignal]) -> None:
    """Raise :class:`~scraper.Aborted` when *signal* is set."""
    if signal is not None and signal.is_set():
        raise Aborted("aborted by signal")


def pause(seconds: float, signal: Optional[AbortSignal] = None) -> None:
    """Sleep for *seconds*, or until *signal* is set."""
    if signal is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while True:
        check(signal)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(POLL, remaining))


def acquire(
    lock: Union[threading.Lock, threading.Semaphore],
    timeout: Optional[float] = None,
    signal: Optional[AbortSignal] = None,
) -> bool:
    """Take *lock*, and say whether it came free within *timeout*.

    A plain ``acquire()`` cannot be cancelled. What is queued for here is a browser, which
    one challenge can hold for minutes, so a cancelled caller used to wait its turn and
    then start a browser of its own for an answer nobody wanted.
    """
    if signal is None:
        return lock.acquire(timeout=timeout) if timeout else lock.acquire()
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        check(signal)
        step = POLL if deadline is None else min(POLL, max(0.0, deadline - time.monotonic()))
        if lock.acquire(timeout=step):
            if signal.is_set():
                lock.release()
                raise Aborted("aborted by signal")
            return True
        if deadline is not None and time.monotonic() >= deadline:
            return False


@contextmanager
def holding(lock: threading.Lock, signal: Optional[AbortSignal] = None) -> Iterator[None]:
    """``with lock``, except that the wait for it ends when *signal* is set."""
    acquire(lock, signal=signal)
    try:
        yield
    finally:
        lock.release()
