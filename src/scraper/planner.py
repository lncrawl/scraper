"""Deciding what to change, given what is actually blocking.

This is where the model earns its keep, and it is the part that differs most from
how a scraper normally behaves. The usual shape is a table from status code to
remedy: 403 rotates the proxy, 429 sleeps, a challenge re-solves. That table is
wrong in a specific and expensive way — it spends effort on layers that are not
the binding constraint, and two of its entries make things worse.

The bound says admission is limited by the weakest layer, so raising anything else
gains at most what that layer allows, and nothing while it fails outright.
:func:`~scraper.layers.marginal_gain` is the arithmetic; this module is the policy
built on it. Three rules follow, and each contradicts something the naive table does:

**A possessed property is never rotated away from.** If the binding layer reads
accumulated history, discarding identity resets exactly what is being measured.
The naive table's reflex — new address, try again — guarantees the history never
gets long enough to pass. So rotation is vetoed there, and the answer is to hold
still and slow down.

**Rotation needs somewhere better to go.** If every configured address is a
datacenter or Tor range, the next one is on the same blocklists as the last one.
The gain is zero, and doing it anyway burns the pool and produces a run that looks
busy and gets nowhere. Better to say so.

**Escalation only goes to a tier that reaches the layer.** Launching a browser
against a reputation block accomplishes nothing except the launch, because a
browser does not change where the packets come from.

One move follows from the last two together. A challenge met on a Tor or datacenter
address is often a verdict on the address, so when a better *kind* of address is free
it is tried first: one more request, against a browser launch or giving up. Another
address of the same kind is not. Measured over tor-pool, most sites that challenge one
exit challenge all of them, and each hop reports a working exit to a pool that other
sites share.

A browser that was refused is the exception, and there any other address will do. Which
exits are challenged and which let a browser through are two questions. Of ten Tor exits
tried on two sites, a browser passed both on three, one of them on one, and neither on six,
while a plain request was challenged wherever it was tried. The move is still bounded by
``max_rotations``, and it is the last thing tried.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, FrozenSet, List, Optional, Sequence

from .diagnosis import Action, Diagnosis
from .layers import FORGEABLE, IMPASSABLE, Layer, Trait, expand, is_impassable, trait

logger = logging.getLogger(__name__)

_WEIGHS_THE_ADDRESS: FrozenSet[Layer] = frozenset(
    {
        Layer.MANAGED_CHALLENGE,
        Layer.TURNSTILE,
        Layer.BOT_FIGHT,
        Layer.SUPER_BOT_FIGHT,
        Layer.BOT_MANAGEMENT,
    }
)
"""Layers whose verdict a better kind of address can change.

They score a request, and where it came from is part of the score. Under Attack Mode is
left out because it challenges every visitor, and the behavioural model because it is
possessed: moving would throw away what it reads. Layer 1 has its own rule."""

_NAMED_BY_THE_SITE: FrozenSet[Layer] = frozenset({Layer.HEADER_ORDER, Layer.AI_BOT_BLOCKER})
"""Emitted layers whose refusal says what it was about: the headers (Cloudflare 1010), or a
User-Agent that declares a crawler. Repeating one makes it no more of a scoring verdict, and
promoting it would advise a managed provider for a header."""


@dataclass(frozen=True)
class Capability:
    """A tier, described by what it can get past and what it costs.

    Args:
        cost: Relative expense, used only for ordering. The scale is arbitrary;
            the gaps are what matter, and they should reflect real cost — a browser
            launch against an HTTP request is orders of magnitude, not a tick.
        reach: Layers this tier can pass. Closed over the transport group on
            construction, because one impersonating client answers all of layers 2-5
            in a single call.
    """

    name: str
    cost: int
    reach: FrozenSet[Layer] = frozenset()

    def covers(self, layer: Optional[Layer]) -> bool:
        return layer is None or layer in self.reach

    def with_reach(self, extra: FrozenSet[Layer]) -> "Capability":
        """A copy that also reaches *extra*.

        Used to fold in what the configured addresses provide: a tier's own reach
        does not include the reputation layer, the exit it runs on does.
        """
        return Capability(name=self.name, cost=self.cost, reach=expand(self.reach | extra))


class Move(Enum):
    """What the pipeline should do about a diagnosis."""

    PROCEED = "proceed"
    RETRY = "retry"
    BACKOFF = "backoff"
    WARM = "warm"
    ACCUMULATE = "accumulate"
    ROTATE = "rotate"
    RELOCATE = "relocate"
    """Leave by a better kind of address, and start over there. Unlike ``ROTATE``, what
    was learned on the old address is not carried along: it was about that address."""
    ESCALATE = "escalate"
    FOLLOW = "follow"
    STOP = "stop"


@dataclass(frozen=True)
class Decision:
    """One instruction, with the reasoning attached.

    *reason* is not decoration. Every stop in this library is meant to tell the
    caller which layer ended the attempt and what would change it, because "403
    after 3 retries" is the message that sends people to rewrite the part that was
    already working.
    """

    move: Move
    tier: str = ""
    wait: float = 0.0
    layer: Optional[Layer] = None
    reason: str = ""

    def __str__(self) -> str:
        parts = [self.move.value]
        if self.tier:
            parts.append(f"-> {self.tier}")
        if self.wait:
            parts.append(f"after {self.wait:.1f}s")
        head = " ".join(parts)
        return f"{head}: {self.reason}" if self.reason else head


@dataclass
class Context:
    """What the planner needs to know beyond the diagnosis itself."""

    tier: str
    attempt: int = 1
    exit_reach: FrozenSet[Layer] = frozenset()
    consecutive_failures: int = 0
    rotations: int = 0
    warmed: bool = True
    interval: float = 0.0
    can_rotate: bool = True
    """Whether the exit pool has an alternative address at all.

    Distinct from whether rotating *would help*: with a single proxy or none, a
    rotation lands on the address that was just refused.
    """
    can_improve: bool = False
    """Whether a better *kind* of address than the one just used is free."""
    solve_failed: bool = False
    """Whether a browser has just been refused on this address, with nobody watching it."""


class Planner:
    """Chooses the cheapest capability that can reach the binding layer.

    Args:
        capabilities: Available tiers. Order is irrelevant; cost decides.
        max_attempts: Total attempts for one retrieval, across all tiers.
        max_rotations: Addresses to spend on one retrieval. Low on purpose:
            burning through a pool one request at a time is the signature of a
            misdiagnosis, not of an unlucky exit.
        promote_after: Consecutive failures at an already-covered emitted layer
            before the diagnosis is re-attributed to the per-zone composite. The
            scoring tiers are indistinguishable from outside, so recurrence is the
            only evidence available, and it needs history to be visible at all.
        max_server_wait: The longest ``Retry-After`` a site may ask for. A longer one
            stops the retrieval, since the number is the site's own and any site
            could otherwise hold a worker for as long as it liked.
    """

    def __init__(
        self,
        capabilities: Sequence[Capability],
        *,
        max_attempts: int = 5,
        max_rotations: int = 2,
        promote_after: int = 3,
        allow_rotation: bool = True,
        retry_backoff: float = 1.0,
        max_retry_wait: float = 30.0,
        max_server_wait: float = 120.0,
    ) -> None:
        if not capabilities:
            raise ValueError("a planner needs at least one capability")
        self._by_cost: List[Capability] = sorted(capabilities, key=lambda cap: cap.cost)
        self._by_name: Dict[str, Capability] = {cap.name: cap for cap in self._by_cost}
        self.max_attempts = max(1, max_attempts)
        self.max_rotations = max(0, max_rotations)
        self.promote_after = max(1, promote_after)
        self.allow_rotation = allow_rotation
        self.retry_backoff = max(0.0, retry_backoff)
        self.max_retry_wait = max(self.retry_backoff, max_retry_wait)
        self.max_server_wait = max(0.0, max_server_wait)

    def _asked_too_long(self, diagnosis: Diagnosis) -> Optional[Decision]:
        """Stop, when the site asked for a longer wait than the run will give it.

        ``Retry-After`` is the site's own number and was slept on whatever it said. A
        reply naming ten days parked the worker for ten days, and it costs a site one
        header to do that to every worker sent at it. Waiting a shorter time and trying
        again is not the answer: the site has said when it will listen, and a request
        before then is one more refusal counted against the address.
        """
        asked = diagnosis.retry_after
        if asked is None or asked <= self.max_server_wait:
            return None
        return Decision(
            Move.STOP,
            layer=diagnosis.layer,
            reason=(
                f"the site asked for a wait of {asked:.0f}s, longer than the "
                f"{self.max_server_wait:.0f}s allowed; {diagnosis.detail}"
            ),
        )

    @property
    def capabilities(self) -> List[Capability]:
        return list(self._by_cost)

    def _backoff(self, attempt: int) -> float:
        """Seconds to wait before retry *attempt*, when the server named no delay.

        408, 502, 504 and the 52x family carry no ``Retry-After``, so a retry on one
        of those used to be sent back-to-back — a tight loop aimed at a site that is
        already struggling.
        """
        return min(self.max_retry_wait, self.retry_backoff * (2 ** max(0, attempt - 1)))

    def cheapest(self) -> Capability:
        return self._by_cost[0]

    def get(self, name: str) -> Optional[Capability]:
        return self._by_name.get(name)

    def ladder(self, exit_reach: FrozenSet[Layer] = frozenset()) -> List[Capability]:
        """Every capability, cheapest first, with the exits' reach folded in."""
        return [cap.with_reach(exit_reach) for cap in self._by_cost]

    def start(
        self,
        *,
        binding: Optional[Layer] = None,
        preferred: str = "",
        exit_reach: FrozenSet[Layer] = frozenset(),
    ) -> Capability:
        """The tier to begin with.

        *binding* and *preferred* come from what a previous run learned. Starting
        from the cheapest tier every time means rediscovering the same conclusion
        with the same number of failed requests, and those requests are what the
        behavioural layer is counting.
        """
        ladder = self.ladder(exit_reach)
        if preferred:
            for cap in ladder:
                if cap.name == preferred and cap.covers(binding):
                    return cap
        if binding is not None and not is_impassable(binding):
            for cap in ladder:
                if cap.covers(binding):
                    return cap
        return ladder[0]

    def react(self, diagnosis: Diagnosis, context: Context) -> Decision:
        """Translate a diagnosis into the next move."""
        if diagnosis.ok:
            return Decision(Move.PROCEED)

        layer = diagnosis.layer
        if diagnosis.action is Action.FOLLOW:
            # Ahead of the attempt ceiling and of every layer rule, because this is
            # not a detection event to be answered — the destination is already in
            # hand and the site is simply expressing a redirect in JavaScript. Giving
            # it a layer would put an escalation to a browser in front of a hop the
            # current tier can make for free.
            return Decision(
                Move.FOLLOW,
                tier=context.tier,
                layer=layer,
                reason=diagnosis.detail,
            )
        if diagnosis.action is Action.REFUSE:
            return Decision(Move.STOP, layer=layer, reason=diagnosis.detail or "no bypass exists")
        if layer is not None and is_impassable(layer):
            return Decision(Move.STOP, layer=layer, reason="no bypass exists")

        if context.attempt >= self.max_attempts:
            return Decision(
                Move.STOP,
                layer=layer,
                reason=f"gave up after {context.attempt} attempts; {diagnosis.detail}",
            )

        too_long = self._asked_too_long(diagnosis)
        if too_long is not None:
            return too_long

        if diagnosis.action is Action.RETRY:
            return Decision(
                Move.RETRY,
                tier=context.tier,
                wait=diagnosis.retry_after or self._backoff(context.attempt),
                layer=layer,
                reason=diagnosis.detail,
            )

        if diagnosis.action is Action.BACKOFF or (
            layer is not None and trait(layer) is Trait.POSSESS
        ):
            return self._slow_down(diagnosis, context)

        if self._should_relocate(layer, context):
            return Decision(
                Move.RELOCATE,
                tier=(self.get("direct") or self.cheapest()).name,
                layer=layer,
                reason=f"{diagnosis.detail or layer}; a better kind of address is free",
            )

        current = self._current(context)
        promoted = self._promote(diagnosis, context, current)
        if promoted is not None:
            layer = promoted
            diagnosis = Diagnosis(Action.ESCALATE, layer, "the same layer keeps binding")

        if diagnosis.action is Action.ROTATE:
            return self._rotate(diagnosis, context)

        return self._escalate(diagnosis, context, current)

    # -- individual moves ------------------------------------------------------------

    def _current(self, context: Context) -> Capability:
        found = self._by_name.get(context.tier)
        if found is None:
            return self.cheapest()
        return found.with_reach(context.exit_reach)

    def _slow_down(self, diagnosis: Diagnosis, context: Context) -> Decision:
        """The possess-side answer: hold identity still and let history accrue.

        Notably *not* a rotation, even though the naive reading of a block is that
        the address is spent. Whatever standing this address has built is the only
        asset in play, and discarding it restarts the clock on the one layer that
        cannot be hurried.
        """
        if not context.warmed:
            return Decision(
                Move.WARM,
                tier=context.tier,
                layer=diagnosis.layer,
                reason="arriving cold at a deep page; visit the homepage first",
            )
        wait = diagnosis.retry_after or max(context.interval, 1.0)
        return Decision(
            Move.ACCUMULATE if diagnosis.action is not Action.BACKOFF else Move.BACKOFF,
            tier=context.tier,
            wait=wait,
            layer=diagnosis.layer,
            reason=diagnosis.detail or "the binding layer reads accumulated history",
        )

    def _should_relocate(self, layer: Optional[Layer], context: Context) -> bool:
        """Whether a better kind of address is worth trying before anything dearer."""
        return layer in _WEIGHS_THE_ADDRESS and context.can_improve and self._may_move(context)

    def _may_move(self, context: Context) -> bool:
        return self.allow_rotation and context.rotations < self.max_rotations

    def _rotate(self, diagnosis: Diagnosis, context: Context) -> Decision:
        if not self.allow_rotation:
            return Decision(
                Move.STOP,
                layer=diagnosis.layer,
                reason="rotation is disabled and the address is blocked",
            )
        if not context.can_rotate:
            return Decision(
                Move.STOP,
                layer=diagnosis.layer,
                reason=(
                    f"{diagnosis.detail} and there is no other address configured — "
                    "rotating would land on the one that was just refused. Add a "
                    "residential or mobile exit"
                ),
            )
        if context.rotations >= self.max_rotations:
            return Decision(
                Move.STOP,
                layer=diagnosis.layer,
                reason=(
                    f"{context.rotations} address(es) blocked for the same reason; "
                    "the address kind is the constraint, not the individual address"
                ),
            )
        if diagnosis.layer is Layer.IP_REPUTATION and Layer.IP_REPUTATION not in context.exit_reach:
            return Decision(
                Move.STOP,
                layer=Layer.IP_REPUTATION,
                reason=(
                    "no configured exit clears the reputation layer — datacenter and "
                    "Tor ranges are published, so rotating between them cannot help. "
                    "A residential or mobile-carrier exit is the only thing that moves "
                    "this layer"
                ),
            )
        return Decision(
            Move.ROTATE,
            tier=context.tier,
            layer=diagnosis.layer,
            reason=diagnosis.detail or "the address is spent",
        )

    def _escalate(self, diagnosis: Diagnosis, context: Context, current: Capability) -> Decision:
        layer = diagnosis.layer
        stronger = [
            cap
            for cap in self.ladder(context.exit_reach)
            if cap.cost > current.cost and cap.covers(layer)
        ]
        if stronger:
            return Decision(
                Move.ESCALATE,
                tier=stronger[0].name,
                layer=layer,
                reason=diagnosis.detail or f"{current.name} cannot reach this layer",
            )

        if current.covers(layer) and diagnosis.action is Action.SOLVE:
            # The tier that owns this layer is already in use and the challenge came
            # back anyway. Almost always the clearance was earned under a different
            # identity, so re-solving on the identity actually in force is the fix,
            # not a stronger tier.
            return Decision(
                Move.RETRY,
                tier=current.name,
                layer=layer,
                reason="re-solving on the current identity",
            )

        if context.solve_failed and context.can_rotate and self._may_move(context):
            # On the same tier: the next address is most likely challenged as well, and
            # asking first would cost the attempt that another browser needs.
            return Decision(
                Move.ROTATE,
                tier=current.name,
                layer=layer,
                reason=f"{diagnosis.detail}; another address may let the browser through",
            )

        return Decision(
            Move.STOP,
            layer=layer,
            reason=self._nothing_left(layer, current, diagnosis.detail),
        )

    def _promote(
        self, diagnosis: Diagnosis, context: Context, current: Capability
    ) -> Optional[Layer]:
        """Re-attribute a repeatedly-failing emitted layer to the composite model.

        Returns the new layer, or ``None`` to leave the diagnosis alone. The
        scoring tiers cannot be told apart from outside, so a transport profile
        that keeps being rejected while a stronger tier exists is the only
        available evidence that the zone is running the per-zone composite.

        A layer the site named itself is left alone, however often it recurs.
        """
        layer = diagnosis.layer
        if layer is None or layer not in FORGEABLE or layer in _NAMED_BY_THE_SITE:
            return None
        if not current.covers(layer):
            return None
        if context.consecutive_failures < self.promote_after:
            return None
        logger.debug(
            "%s keeps binding under %s after %d failures; treating it as the per-zone model",
            layer,
            current.name,
            context.consecutive_failures,
        )
        return Layer.BOT_MANAGEMENT

    def _nothing_left(self, layer: Optional[Layer], current: Capability, detail: str = "") -> str:
        if layer is None:
            return f"{current.name} failed and there is no stronger tier configured"
        missing = [
            cap.name for cap in self._by_cost if layer in cap.reach and cap.cost > current.cost
        ]
        if missing:
            return f"{layer} needs {', '.join(missing)}, which is not enabled"
        if current.covers(layer):
            # The tier that owns this layer is configured and still did not deliver.
            # The generic hint would tell the caller to configure the very thing they
            # already have, which sends them to check their config instead of the
            # solver's own output — where the actual reason is.
            because = f": {detail}" if detail else ""
            return f"{layer} is handled by {current.name}, which ran and did not succeed{because}"
        return (
            f"{layer} is beyond every configured tier ({current.name} is the strongest). "
            f"{_hint(layer)}"
        )


_HINTS: Dict[Layer, str] = {
    Layer.IP_REPUTATION: "Configure a residential or mobile-carrier exit.",
    Layer.BROWSER_JS: "Configure a browser solver.",
    Layer.CDP: "Configure a browser solver that does not drive over the standard "
    "automation channel.",
    Layer.BEHAVIOURAL: "Slow the pacing down and let one identity accumulate history.",
    Layer.MANAGED_CHALLENGE: "Configure a browser solver.",
    Layer.TURNSTILE: "Configure a browser solver or a solving service.",
    Layer.UNDER_ATTACK: "Configure a browser solver; every visitor is being challenged.",
    Layer.BOT_MANAGEMENT: "This zone is running the per-zone composite. Configure a "
    "managed provider, or accept inconsistent results.",
    Layer.WORKERS: "The origin runs its own edge code; this one needs per-site analysis.",
    Layer.AI_BOT_BLOCKER: "The User-Agent is declaring a crawler. Stop declaring one, "
    "or sign the request and be verified.",
}


def _hint(layer: Layer) -> str:
    return _HINTS.get(layer, "")


def default_capabilities(
    *,
    archive: bool = False,
    browser: bool = False,
    managed: bool = False,
) -> List[Capability]:
    """The ladder from the reference patterns, filtered to what is configured.

    Ordered by real cost, which is also the order to try things in. The archive
    comes first when enabled because the cheapest way past a protected site is not
    to touch it, and last-resort delegation comes last because it is the only tier
    that costs money per request.
    """
    # No tier claims layers 18 and 19. A signature and a password are held or they
    # are not, and a reach that listed them would make the planner offer a stronger
    # tier for something no tier can do.
    everything = frozenset(Layer) - IMPASSABLE

    ladder: List[Capability] = []
    if archive:
        ladder.append(
            Capability(
                name="archive",
                cost=0,
                reach=everything,
            )
        )
    ladder.append(
        Capability(
            name="direct",
            cost=10,
            reach=expand(
                {
                    Layer.TLS_FINGERPRINT,
                    Layer.BOT_FIGHT,
                    Layer.SUPER_BOT_FIGHT,
                    Layer.AI_BOT_BLOCKER,
                }
            ),
        )
    )
    if browser:
        ladder.append(
            Capability(
                name="clearance",
                cost=100,
                reach=expand(
                    {
                        Layer.TLS_FINGERPRINT,
                        Layer.BROWSER_JS,
                        Layer.CDP,
                        Layer.MANAGED_CHALLENGE,
                        Layer.TURNSTILE,
                        Layer.BOT_FIGHT,
                        Layer.SUPER_BOT_FIGHT,
                        Layer.UNDER_ATTACK,
                        Layer.AI_BOT_BLOCKER,
                    }
                ),
            )
        )
    if managed:
        ladder.append(Capability(name="managed", cost=1000, reach=everything))
    return ladder


@dataclass
class Attempt:
    """Bookkeeping for one retrieval, threaded through the planner."""

    tier: str
    number: int = 1
    rotations: int = 0
    history: List[str] = field(default_factory=list)

    def note(self, decision: Decision) -> None:
        self.history.append(str(decision))

    def trail(self) -> str:
        return " | ".join(self.history)
