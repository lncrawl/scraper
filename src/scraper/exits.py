"""Where the packets come from, and keeping it still.

The first layer scores the source address, and the difficulty there is economic
rather than technical: the address is chosen freely, but the reputation attached
to it accrued over time and can be rented, never fabricated. So an exit is
described by *kind*, and the kind decides which layers it can pass. A datacenter
range is cheap to block because almost no human traffic originates there. A
mobile-carrier address fronts thousands of real subscribers behind one NAT, so
blocking it causes collateral damage — which is what makes it the good one.

The second thing this module exists for is stickiness. A rotating proxy is
actively harmful once anything is bound to the address: a clearance earned on one
exit is rejected from the next, and the accumulated per-zone history that the
behavioural layer reads is reset every time the address moves. So exits are
leased **per origin** and held: all traffic to one zone leaves from one address
for as long as that address keeps working, and rotation is something that happens
on evidence, not on a timer.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from .layers import Layer, expand
from .utils.url_tools import extract_host

logger = logging.getLogger(__name__)

POOL_API_TIMEOUT = 5.0
"""Pool bookkeeping is never the critical path, so it gets a short leash."""

_ASSIGN_TRIES = 15
"""How often to ask a pool for an instance that suits the site. Enough to get past four that do
not, each with two sessions fewer than the rest, in 99 of 100 simulated moves on a pool of ten."""

_PORT_TIMEOUT = 1.0
"""Seconds to see whether anything listens on a port the pool named."""


class ExitKind(str, Enum):
    """What an address looks like to a reputation database.

    Ordered worst to best deliberately: comparison is meaningful, and the pool
    prefers the highest-ranked kind that is available.
    """

    TOR = "tor"
    DATACENTER = "datacenter"
    DIRECT = "direct"
    ISP = "isp"
    RESIDENTIAL = "residential"
    MOBILE = "mobile"

    @property
    def rank(self) -> int:
        order = list(ExitKind)
        return order.index(self)

    @property
    def reach(self) -> FrozenSet[Layer]:
        """Which layers this kind of address can get past.

        The one that matters: a datacenter or Tor address does not clear the
        reputation layer, and no amount of transport fidelity compensates, because
        reputation is not something the client emits. A tier running on one of
        those cannot honestly claim to reach layer 1, and the planner uses exactly
        that to stop recommending remedies that cannot work.
        """
        if self in (ExitKind.TOR, ExitKind.DATACENTER):
            return frozenset()
        return frozenset({Layer.IP_REPUTATION})


@dataclass(frozen=True)
class ExitSpec:
    """One configured way out.

    Args:
        url: A proxy URL. ``socks5h://`` keeps DNS resolution at the exit, which
            is what you want: resolving locally leaks the lookup and can pin you
            to a different answer than the exit would have got.
        kind: Be honest here. Claiming ``MOBILE`` for a datacenter range does not
            change what the reputation database thinks, it only stops this
            library from telling you that layer 1 is the reason nothing works.
        label: Optional human-readable name for logs.
    """

    url: str = ""
    kind: ExitKind = ExitKind.DIRECT
    label: str = ""

    def __post_init__(self) -> None:
        if self.url and "://" not in self.url:
            raise ValueError(f"proxy URL needs a scheme: {self.url!r}")
        if not self.url and self.kind is not ExitKind.DIRECT:
            raise ValueError(f"an exit of kind {self.kind.value} needs a proxy URL")

    @property
    def name(self) -> str:
        return self.label or (extract_host(self.url) if self.url else "direct")


@dataclass(frozen=True)
class TorPoolSpec(ExitSpec):
    """A `tor-pool <https://github.com/lncrawl/tor-pool>`_ endpoint.

    Many Tor instances behind one port. The SOCKS5 username is a session key and
    the caller stays pinned to one instance, and therefore one exit IP, until it
    asks to move; rotation goes through the pool's API and reassigns to an
    already-built instance rather than waiting out the circuit-rebuild cooldown.

    Reported as :attr:`ExitKind.TOR`, which is the truth and worth stating
    plainly: Tor exit lists are published, so this clears none of the reputation
    layer. It is the right tool for a site that does not score addresses and the
    wrong one for a site that does.

    Args:
        token: A ``proxy``-scoped token. Sent as the SOCKS5 password and as a
            bearer token on the pool's API. Without it the pool answers 401 and,
            because the API calls are best-effort, failure reporting stops
            silently while both sides still look healthy.
    """

    url: str = "socks5h://127.0.0.1:9250"
    kind: ExitKind = ExitKind.TOR
    api_url: str = "http://127.0.0.1:8080"
    token: str = ""
    report_failures: bool = True


@dataclass(frozen=True)
class ExitStatus:
    """What one configured exit is doing right now.

    Args:
        name: The spec's label, or its host. Deliberately not the URL — a proxy URL
            carries its credential, and this is written for a status page.
        retired: Whether it stopped working and is being rested for every origin.
        returns_in: Seconds until a retired exit is usable again. ``0`` when it is
            available now.
        origins: How many origins currently hold a lease on it.
        refused_by: How many origins refused it lately. Those stay off it for a while;
            everyone else still uses it.
    """

    name: str
    kind: ExitKind
    retired: bool = False
    returns_in: float = 0.0
    origins: int = 0
    refused_by: int = 0


@dataclass
class ExitLease:
    """A held address. Stable for as long as it keeps working."""

    spec: ExitSpec
    session_key: str
    exit_id: str
    leased_at: float = field(default_factory=time.time)
    requests: int = 0
    origin: str = ""

    @property
    def proxies(self) -> Optional[Dict[str, str]]:
        """A requests-style proxies mapping, or ``None`` for a direct connection."""
        if not self.spec.url:
            return None
        url = self.spec.url
        if isinstance(self.spec, TorPoolSpec):
            url = with_credentials(url, self.session_key, self.spec.token)
        # Both schemes must route through the same entry, or http and https
        # requests to one origin leave from different exits and everything bound
        # to the address comes apart.
        return {"http": url, "https": url}

    @property
    def kind(self) -> ExitKind:
        return self.spec.kind


# What tor-pool should weigh a report by. The pool cannot see inside an HTTPS
# tunnel, so this is the only signal that reaches it for a soft block — and the
# weighting is why the layer has to be translated rather than sent as a generic
# failure. A throttle says the exit works and is busy; sent as a block it retires
# a working exit and the replacement is throttled just the same.
_FAILURE_KINDS: Dict[Layer, str] = {
    Layer.IP_REPUTATION: "blocked",
    Layer.BOT_FIGHT: "blocked",
    Layer.SUPER_BOT_FIGHT: "blocked",
    Layer.BOT_MANAGEMENT: "blocked",
    Layer.MANAGED_CHALLENGE: "captcha",
    Layer.TURNSTILE: "captcha",
    Layer.UNDER_ATTACK: "captcha",
    Layer.CDP: "captcha",
    Layer.BEHAVIOURAL: "rate_limited",
}


def failure_kind(layer: Optional[Layer]) -> str:
    """Translate a binding layer into the pool's vocabulary."""
    if layer is None:
        return "transport"
    return _FAILURE_KINDS.get(layer, "other")


class ExitPool:
    """Leases exits, one per origin, and retires them on evidence.

    Args:
        specs: Configured exits, best kind first after sorting. An empty list
            means direct connections, which is fine for an unprotected site and
            hopeless against a scored one.
        max_sessions_per_exit: How many concurrent requests may share one
            address. Concurrent-sessions-per-address is itself a behavioural
            signal, so this stays in the low single digits; the value is clamped
            rather than trusted.
    """

    def __init__(
        self,
        specs: Optional[List[ExitSpec]] = None,
        *,
        max_sessions_per_exit: int = 2,
        retire_for: float = 600.0,
    ) -> None:
        self._specs = sorted(specs or [], key=lambda spec: -spec.kind.rank)
        self._cap = max(1, min(3, max_sessions_per_exit))
        self._retire_for = retire_for
        self._lock = threading.Lock()
        self._leases: Dict[str, ExitLease] = {}
        # (origin, exit name) to when it was rested. An empty origin rests it for all. The
        # instances of a pool are in here too, each under a name of its own.
        self._retired: Dict[Tuple[str, str], float] = {}
        self._assigning = threading.Lock()  # held while the pool is asked, unlike the other
        self._slots: Dict[str, threading.BoundedSemaphore] = {}

    @property
    def configured(self) -> bool:
        return bool(self._specs)

    @property
    def rotatable(self) -> bool:
        """Whether there is anywhere else to go. See :meth:`can_rotate`."""
        return self.can_rotate()

    def can_rotate(self, origin: str = "") -> bool:
        """Whether there is anywhere else to go for *origin*.

        A single plain proxy, or no proxy at all, has no alternative: "rotating" lands
        on the same address, and doing that twice before giving up wastes requests on a
        host that already said no. A pool endpoint is different — it reassigns the
        session to another instance behind the same URL, so one spec is still several
        addresses.
        """
        with self._lock:
            usable = self._usable_locked(origin)
        if any(isinstance(spec, TorPoolSpec) for spec in usable):
            return True
        return len(usable) > 1

    def can_improve(self, origin: str, lease: ExitLease) -> bool:
        """Whether *origin* could leave by a better kind of address than *lease*'s.

        Asked about the lease a request was sent on rather than the one held now: a
        second request in flight may already have moved the origin, and it is the
        address that was refused that has to be improved on.
        """
        with self._lock:
            usable = self._usable_locked(origin)
        return any(spec.kind.rank > lease.kind.rank for spec in usable)

    @property
    def best_kind(self) -> ExitKind:
        """The best address kind on offer, which caps what layer 1 can be told."""
        return self._best_kind()

    def kind_for(self, origin: str) -> ExitKind:
        """The kind *origin* leaves by: what it holds, or what it would be given."""
        with self._lock:
            held = self._leases.get(origin)
        return held.kind if held is not None else self._best_kind(origin)

    def reach(self, origin: str = "") -> FrozenSet[Layer]:
        """Layers the addresses available to *origin* can pass."""
        if not self.configured:
            return frozenset()
        return expand(self._best_kind(origin).reach)

    def _best_kind(self, origin: str = "") -> ExitKind:
        with self._lock:
            available = [spec.kind for spec in self._usable_locked(origin)]
        return max(available, key=lambda kind: kind.rank) if available else ExitKind.DIRECT

    def status(self) -> List[ExitStatus]:
        """Every configured exit, best kind first, with what it is doing.

        The counterpart to ``explain()`` for the address half: an operator whose scrape
        has slowed down needs to know whether the pool has retired most of it and when
        those addresses come back, which is otherwise only visible in debug logs.
        """
        with self._lock:
            self._restore_locked()
            now = time.monotonic()
            held: Dict[str, int] = {}
            for lease in self._leases.values():
                held[lease.spec.name] = held.get(lease.spec.name, 0) + 1

            refused: Dict[str, int] = {}
            for origin, name in self._retired:
                if origin:
                    refused[name] = refused.get(name, 0) + 1

            out: List[ExitStatus] = []
            for spec in self._specs:
                retired_at = self._retired.get(("", spec.name))
                out.append(
                    ExitStatus(
                        name=spec.name,
                        kind=spec.kind,
                        retired=retired_at is not None,
                        returns_in=0.0
                        if retired_at is None
                        else max(0.0, self._retire_for - (now - retired_at)),
                        origins=held.get(spec.name, 0),
                        refused_by=refused.get(spec.name, 0),
                    )
                )
            return out

    def lease(self, origin: str) -> ExitLease:
        """The address for *origin*, creating and pinning one on first use."""
        with self._lock:
            self._restore_locked()
            lease = self._leases.get(origin)
            if lease is not None:
                lease.requests += 1
                return lease
            lease = self._new_lease_locked(origin)
            self._leases[origin] = lease
            return lease

    def slot(self, lease: ExitLease) -> threading.BoundedSemaphore:
        """The concurrency gate for *lease*'s address."""
        with self._lock:
            gate = self._slots.get(lease.exit_id)
            if gate is None:
                gate = threading.BoundedSemaphore(self._cap)
                self._slots[lease.exit_id] = gate
            return gate

    def browser_proxy(self, lease: ExitLease) -> Optional[str]:
        """*lease*'s address in a form a browser can be launched with.

        Empty for a direct connection, which is exactly what a browser wants there.
        ``None`` means this address cannot be handed to a browser at all, which is a
        reason to skip the browser rather than to launch it leaving from somewhere
        else.

        A pool lease is why this is not just :attr:`ExitLease.proxies`. That URL
        carries the session key as SOCKS5 userinfo, and Chrome rejects
        ``--proxy-server`` outright when the URL has any — while dropping the
        credential is worse than failing, because the pool then keys by client
        address and the browser leaves by a different instance than the requests
        that go on to replay its clearance. tor-pool answers that with one
        credential-free listener per instance (``SESSION_PORT_BASE``) and reports
        the port this session's instance is on, so the address is asked for rather
        than assembled from a setting only the pool can see.

        Asked fresh every time. A solve is a browser launch, so one request to the
        pool is free by comparison — and the instance behind a session is not ours
        to assume, since draining or quarantining one moves the sessions pinned to
        it without telling us.

        A pool puts a session on an instance with its first request, so one that has
        carried none is assigned here. Without that, a browser could never go first: not
        after a move, and not in a new process that remembers the site needs one.
        """
        spec = lease.spec
        if not isinstance(spec, TorPoolSpec):
            return spec.url
        # One at a time. Assigning a session twice moves it, and the browser that was given
        # the first port would earn a clearance the requests cannot use.
        with self._assigning:
            body = self._session(spec, lease.session_key)
            if body == {} and self._assign(spec, lease.session_key, lease.origin):
                body = self._session(spec, lease.session_key)
        port = _port_of(body)
        if not port:
            logger.warning(
                "tor-pool offers no credential-free port for session %s, so no browser can "
                "leave by this exit: either SESSION_PORT_BASE is off, or the pool did not "
                "answer.",
                lease.session_key,
            )
            return None
        if not _listening(spec.url, port):
            # Not the exit's fault, so it is not left to the browser to find out: an exit it
            # cannot load a page through is reported to the pool as broken.
            logger.warning(
                "tor-pool named port %d for a browser and nothing answers there. If the pool "
                "runs in a container, publish one port per instance from SESSION_PORT_BASE up. "
                "A pool older than 0.5.1 that was made larger while it runs needs a restart.",
                port,
            )
            return None
        return _at_port(spec.url, port)

    def rotate(
        self,
        origin: str,
        layer: Optional[Layer] = None,
        *,
        blamed: Optional[ExitLease] = None,
    ) -> ExitLease:
        """Move *origin* to a different address, reporting why first.

        The report goes out before the move because it is what lets a pool retire
        the instance for every other caller. Skipping it means the next consumer
        leases the exit that just failed.

        How far the address is rested follows from what refused it. A *layer* is one
        site's verdict, so only that site stays off it: resting it for everyone took
        the direct connection away from every other site, which then settled on
        whatever was left. No layer means the exit itself did not work, and that is
        true for anyone.

        Args:
            blamed: The lease the failed request used. When the origin has moved on
                since, another request already did this and nothing is blamed twice.
        """
        with self._lock:
            old = self._leases.get(origin)
        if old is not None and blamed is not None and old is not blamed:
            return old
        if old is not None:
            instance = self.report(old, layer)
            if isinstance(old.spec, TorPoolSpec):
                moved = self._leave_instance(origin, old, old.spec, instance, layer)
                if moved is not None:
                    return moved
            with self._lock:
                if len(self._specs) > 1:
                    self._rest_locked(origin, old.spec.name, layer)
        return self._replace(origin, None)

    def report(self, lease: ExitLease, layer: Optional[Layer]) -> Optional[int]:
        """Tell the provider what this exit was blamed for.

        Best-effort by design: a pool that is down must never break a scrape.

        A tor-pool is told which site it was, too. It then keeps that site off the address
        and goes on using it for the others, where a report without one could only count
        against the address as a whole.

        Returns:
            The instance of the pool that the report was counted against, if it said.
        """
        spec = lease.spec
        if not isinstance(spec, TorPoolSpec) or not spec.report_failures:
            return None
        kind = failure_kind(layer)
        body = self._pool_request(
            spec,
            f"/api/sessions/{urllib.parse.quote(lease.session_key, safe='')}/failure",
            {
                "reason": str(layer) if layer else "transport",
                "kind": kind,
                "host": lease.origin,
            },
        )
        return (body or {}).get("instance")

    def release(self, origin: str) -> None:
        """Give up the address held for *origin* without blaming it."""
        with self._lock:
            lease = self._leases.pop(origin, None)
        if lease is not None:
            self._drop(lease)

    def release_all(self) -> None:
        """Give up every held address. Called when a scraper closes.

        A pooled session that is never released holds its slot until the pool's
        `SESSION_TTL`, and each lease mints a fresh key — so a process that builds
        several scrapers in a row walks the pool out of capacity. What that looks like
        downstream is the part worth avoiding: the next lease cannot connect, a
        transport failure through a proxy is evidence about the exit, and the model
        reports a reputation block on a destination that never saw the request.
        """
        with self._lock:
            leases = list(self._leases.values())
            self._leases.clear()
        for lease in leases:
            self._drop(lease)

    def _drop(self, lease: ExitLease) -> None:
        """Tell a pool we are finished with a session. Best-effort, like `report`."""
        self._forget_slot(lease)
        if isinstance(lease.spec, TorPoolSpec):
            self._close(lease.spec, lease.session_key)

    def _forget_slot(self, lease: ExitLease) -> None:
        """Drop the concurrency gate of an address that cannot come back.

        Only for a proxied lease: its exit id carries a fresh session key, so once the
        lease is gone the id is never asked for again and every rotation would
        otherwise leave a semaphore behind for the life of the process. A ``direct#``
        id *is* asked for again — the same origin leases it next time — so keeping it
        is what stops the gate resetting to full capacity under an active caller.
        """
        if not lease.spec.url:
            return
        with self._lock:
            self._slots.pop(lease.exit_id, None)

    # -- internals ----------------------------------------------------------------

    def _leave_instance(
        self,
        origin: str,
        old: ExitLease,
        spec: TorPoolSpec,
        instance: Optional[int],
        layer: Optional[Layer],
    ) -> Optional[ExitLease]:
        """Move *origin* off one instance of a pool. ``None`` if the pool did not answer.

        Under a new session, because a connection kept open under the old one stays with
        the instance it was opened on. The new one is assigned before it is used. A pool
        gives a session it has not seen to the instance with the fewest, and the one just
        left is likely to be that.
        """
        if instance is None:
            instance = (self._session(spec, old.session_key) or {}).get("instance")
        with self._lock:
            if instance is not None:
                self._rest_locked(origin, _instance_name(spec, instance), layer)
            stays = self._pick_locked(origin, spec) is spec
        key = _session_key()
        if stays and not self._assign(spec, key, origin):
            return None
        lease = self._replace(origin, spec, key)
        self._drop(old)
        return lease

    def _replace(self, origin: str, avoid: Optional[ExitSpec], key: str = "") -> ExitLease:
        with self._lock:
            outgoing = self._leases.pop(origin, None)
        if outgoing is not None:
            self._forget_slot(outgoing)
        with self._lock:
            self._restore_locked()
            lease = self._new_lease_locked(origin, avoid=avoid, key=key)
            self._leases[origin] = lease
            return lease

    def _new_lease_locked(
        self, origin: str, avoid: Optional[ExitSpec] = None, key: str = ""
    ) -> ExitLease:
        spec = self._pick_locked(origin, avoid)
        key = key or _session_key()
        exit_id = f"{spec.name}#{key}" if spec.url else f"direct#{origin}"
        return ExitLease(spec=spec, session_key=key, exit_id=exit_id, origin=origin)

    def _pick_locked(self, origin: str, avoid: Optional[ExitSpec]) -> ExitSpec:
        if not self._specs:
            return ExitSpec()
        usable = self._usable_locked(origin)
        candidates = [spec for spec in usable if avoid is None or spec is not avoid] or usable
        if candidates:
            return candidates[0]
        # Every exit is retired. Falling back to direct would silently drop the whole
        # reputation strategy, so the one that has rested the longest comes back.
        oldest = min(self._specs, key=lambda spec: self._rested_at_locked(origin, spec.name) or 0.0)
        for scope in ("", origin):
            self._retired.pop((scope, oldest.name), None)
        return oldest

    def _usable_locked(self, origin: str = "") -> List[ExitSpec]:
        """Every exit *origin* may leave by, best kind first."""
        return [spec for spec in self._specs if self._rested_at_locked(origin, spec.name) is None]

    def _rest_locked(self, origin: str, name: str, layer: Optional[Layer]) -> None:
        """Take *name* away from *origin*, or from everyone if no site was the reason."""
        self._retired[("" if layer is None else origin, name)] = time.monotonic()

    def _rested_at_locked(self, origin: str, name: str) -> Optional[float]:
        """When *name* was last taken away from *origin*, or ``None`` if it is usable.

        Read against the clock rather than trusting that :meth:`_restore_locked` has
        run, which only a lease does.
        """
        rested = [self._retired.get((scope, name)) for scope in {"", origin}]
        now = time.monotonic()
        live = [at for at in rested if at is not None and now - at < self._retire_for]
        return max(live) if live else None

    def _restore_locked(self) -> None:
        if not self._retired:
            return
        now = time.monotonic()
        for key in [k for k, at in self._retired.items() if now - at >= self._retire_for]:
            del self._retired[key]

    def _session(self, spec: TorPoolSpec, key: str) -> Optional[dict]:
        """What the pool says about *key*: empty if it is new there, ``None`` for no answer."""
        path = f"/api/sessions/{urllib.parse.quote(key, safe='')}"
        return self._pool_request(spec, path, method="GET", unknown={})

    def _assign(self, spec: TorPoolSpec, key: str, origin: str) -> bool:
        """Have the pool put session *key* on an instance that has not refused *origin*.

        And on one a browser can reach, where the pool names a port for that. Preferred, not
        promised. A pool where every instance has refused still has to serve, and one that
        answers with the same instance twice has no other.

        A pool that says whether the address is burnt on the site has already chosen by that,
        from what every client reported, and it is right about an instance whose address was
        replaced since *origin* left it. Such an instance is only passed over here for what is
        no site's opinion: that nothing got through it.

        The pool offers the instance with the fewest sessions, other than the one *key* is
        on. Those this origin has just left are that, so two of them were offered in turn for
        as long as it was asked. One offered again is therefore kept occupied by a session
        that nothing uses, until the search is over.
        """
        last: Optional[int] = None
        offered: Set[Optional[int]] = set()
        stand_ins: List[str] = []
        try:
            for _ in range(_ASSIGN_TRIES):
                body = self._place(spec, key, origin)
                if body is None:
                    return False
                instance = body.get("instance")
                scope = "" if "burnt" in body else origin
                with self._lock:
                    rested = self._rested_at_locked(scope, _instance_name(spec, instance))
                if instance == last:
                    break
                last = instance
                if rested is None:
                    port = _port_of(self._session(spec, key))
                    if not port or _listening(spec.url, port):
                        break
                if instance in offered:
                    stand_ins.append(_session_key())
                    self._place(spec, stand_ins[-1])
                offered.add(instance)
        finally:
            for stand_in in stand_ins:
                self._close(spec, stand_in)
        return True

    def _place(self, spec: TorPoolSpec, key: str, origin: str = "") -> Optional[dict]:
        """Have the pool put session *key* on an instance, another one if it has one.

        Given an *origin*, on one whose address that site has not refused. A pool too old to
        know about sites ignores it.
        """
        path = f"/api/sessions/{urllib.parse.quote(key, safe='')}/rotate"
        if origin:
            path += "?" + urllib.parse.urlencode({"host": origin})
        body = self._pool_request(spec, path)
        logger.debug("tor-pool put %s on instance %s", key, (body or {}).get("instance"))
        return body

    def _close(self, spec: TorPoolSpec, key: str) -> None:
        path = f"/api/sessions/{urllib.parse.quote(key, safe='')}"
        self._pool_request(spec, path, method="DELETE")

    def _pool_request(
        self,
        spec: TorPoolSpec,
        path: str,
        payload: Optional[dict] = None,
        *,
        method: str = "POST",
        unknown: Optional[dict] = None,
    ) -> Optional[dict]:
        """Ask the pool, or ``None`` if it would not say. *unknown* is the answer for a 404."""
        url = spec.api_url.rstrip("/") + path
        # A bodyless POST is a documented signal to the pool, so it keeps its empty
        # body; a GET must not carry one at all, or urllib sends a Content-Length on a
        # request that has nothing to declare.
        if payload is not None:
            data: Optional[bytes] = json.dumps(payload).encode()
        else:
            data = b"" if method == "POST" else None
        headers = {"content-type": "application/json"}
        if spec.token:
            headers["authorization"] = f"Bearer {spec.token}"
        request = urllib.request.Request(  # noqa: S310 - operator-configured URL
            url, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=POOL_API_TIMEOUT) as resp:  # noqa: S310
                raw = resp.read()
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                logger.error(
                    "tor-pool rejected the credential for %s (%s). Set TorPoolSpec.token to a "
                    "proxy-scoped token; rotation and failure reporting are not working.",
                    path,
                    exc.code,
                )
            elif exc.code == 404:
                logger.debug("tor-pool has no session for %s", path)
                return unknown
            else:
                logger.warning("tor-pool request to %s failed: %s", path, exc)
            return None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            logger.warning("tor-pool request to %s failed: %s", path, exc)
            return None


_NO_TOKEN = "-"
"""Stands in for an unset token so the session key still reaches the pool.

RFC 1929 offers no way to send a username without a password: a SOCKS5 client given
an empty one skips the authentication exchange entirely, so the username never goes
on the wire. The pool then sees an unnamed caller and falls back to keying by client
address, which pins every session to one instance — a pool of any size behaving as a
pool of one, with nothing on either side reporting a fault. A pool with
authentication off ignores this; one with it on rejects it exactly as it already
rejects an absent token.
"""


def _session_key() -> str:
    return f"s-{uuid.uuid4().hex[:12]}"


def _instance_name(spec: TorPoolSpec, instance: Optional[int]) -> str:
    """What one instance of a pool is rested under. No configured exit has a name like it."""
    return f"{spec.name}#{instance}"


def _port_of(session: Optional[dict]) -> int:
    """The port for a browser in what the pool says about a session, or ``0``."""
    try:
        return max(0, int((session or {}).get("session_port") or 0))
    except (TypeError, ValueError):
        return 0


def _listening(url: str, port: int) -> bool:
    """Whether anything answers at *port* on the host of *url*."""
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        with socket.create_connection((host, port), timeout=_PORT_TIMEOUT):
            return True
    except OSError:
        return False


def _at_port(url: str, port: int) -> str:
    """*url*'s host at *port*, as a credential-free SOCKS5 endpoint.

    The scheme is not carried over, deliberately. A pool's per-instance listeners
    speak SOCKS5 whatever endpoint the requests half was pointed at, so an operator
    who configured the HTTP proxy would otherwise be handed an ``http://`` URL for a
    port that does not speak it. Userinfo goes with the scheme, which is the point of
    the exercise.
    """
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    if ":" in host:  # IPv6 literals must stay bracketed
        host = f"[{host}]"
    return urllib.parse.urlunsplit(("socks5h", f"{host}:{port}", "", "", ""))


def with_credentials(url: str, username: str, password: str) -> str:
    """Return *url* carrying *username* and *password* as userinfo.

    Credentials already in the URL win: an explicitly configured username is the
    operator naming their own session, and they own the password that goes with
    it.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.username or not username:
        return url

    host = parsed.hostname or ""
    if ":" in host:  # IPv6 literals must stay bracketed
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"

    userinfo = urllib.parse.quote(username, safe="")
    secret = urllib.parse.quote(password or _NO_TOKEN, safe="")
    return urllib.parse.urlunsplit(
        (parsed.scheme, f"{userinfo}:{secret}@{host}", parsed.path, parsed.query, parsed.fragment)
    )
