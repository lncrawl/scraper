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

So is a plain refusal by a layer that scores the request, where there is no check to pass.
Found live: a site refused one direct connection outright and served ten Tor exits of ten.

**A check may be gone around as well as passed.** Some sites test only a client that
claims to be a browser. A tier that makes no such claim cannot pass that test, and is
not given it. It is one request, so it is tried after the profile has been challenged
and before a browser is started, and where it is refused as well the retrieval goes on
to the tier that answers the challenge.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, FrozenSet, List, Optional, Sequence, Set

from .diagnosis import Action, Diagnosis
from .layers import (
    FORGEABLE,
    IMPASSABLE,
    WEIGHS_THE_ADDRESS,
    Layer,
    Trait,
    expand,
    is_impassable,
    trait,
)

logger = logging.getLogger(__name__)

_NAMED_BY_THE_SITE: FrozenSet[Layer] = frozenset({Layer.HEADER_ORDER, Layer.AI_BOT_BLOCKER})
"""Emitted layers whose refusal says what it was about: the headers (Cloudflare 1010), or a
User-Agent that declares a crawler. Repeating one makes it no more of a scoring verdict, and
promoting it would advise a managed provider for a header."""

_SCORED: FrozenSet[Layer] = frozenset(
    {Layer.BOT_FIGHT, Layer.SUPER_BOT_FIGHT, Layer.BOT_MANAGEMENT}
)
"""Layers that refuse by a score, in which the address counts, and offer no check to pass."""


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
        sidesteps: Layers this tier cannot pass and may not be asked about. A site that
            tests only a client claiming to be a browser gives no test to one that
            claims nothing. Whether a given site is such a site is not known until it
            has answered, so this is a reason to try the tier and never a promise.
    """

    name: str
    cost: int
    reach: FrozenSet[Layer] = frozenset()
    sidesteps: FrozenSet[Layer] = frozenset()

    def covers(self, layer: Optional[Layer]) -> bool:
        return layer is None or layer in self.reach

    def avoids(self, layer: Optional[Layer]) -> bool:
        """Whether this tier goes around *layer* without being able to pass it."""
        return layer is not None and layer in self.sidesteps and layer not in self.reach

    def with_reach(self, extra: FrozenSet[Layer]) -> "Capability":
        """A copy that also reaches *extra*.

        Used to fold in what the configured addresses provide: a tier's own reach
        does not include the reputation layer, the exit it runs on does.
        """
        return Capability(
            name=self.name,
            cost=self.cost,
            reach=expand(self.reach | extra),
            sidesteps=self.sidesteps,
        )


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

    The reason of a stop ends up in front of a person, who need not know what a tier is.
    So it says what happened, and *hint* says what to change in this library.
    """

    move: Move
    tier: str = ""
    wait: float = 0.0
    layer: Optional[Layer] = None
    reason: str = ""
    hint: str = ""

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
    refused: bool = False
    """Whether the site itself answered, and not a tier that could not serve the call."""
    tried: FrozenSet[str] = frozenset()
    """Tiers this retrieval has already moved on from, on the address in use."""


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
            reason=_joined(
                diagnosis.detail,
                f"the site asked for a wait of {asked:.0f}s, longer than the "
                f"{self.max_server_wait:.0f}s allowed",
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
                if cap.name != preferred:
                    continue
                if cap.avoids(binding):
                    return cap
                # A tier that goes around a check is a place to start only while that
                # check binds. With nothing binding, the profile is asked first again.
                if cap.covers(binding) and (binding is not None or not cap.sidesteps):
                    return cap
        if binding is not None and not is_impassable(binding):
            for cap in ladder:
                if cap.covers(binding):
                    return cap
        return ladder[0]

    def goes_around(self, tier: str, layer: Optional[Layer]) -> bool:
        """Whether *tier*, used where *layer* binds, is a way around it and not past it."""
        found = self._by_name.get(tier)
        return found is not None and found.avoids(layer)

    def bound_by(
        self, tier: str, layer: Optional[Layer], exit_reach: FrozenSet[Layer] = frozenset()
    ) -> bool:
        """Whether *layer* stops *tier*: it can neither pass that layer nor go around it.

        A page served to such a tier shows that the layer did not bind that request.
        """
        found = self._by_name.get(tier)
        if found is None or layer is None:
            return False
        found = found.with_reach(exit_reach)
        return not found.covers(layer) and not found.avoids(layer)

    def _only_goes_around(self, tier: str) -> bool:
        """Whether *tier* reaches no layer of its own, and is only ever a way around one.

        Judged without the exits, which lend their reach to every tier alike.
        """
        found = self._by_name.get(tier)
        return found is not None and bool(found.sidesteps) and not found.reach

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
                reason=_joined(diagnosis.detail, f"gave up after {context.attempt} attempts"),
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
        return layer in WEIGHS_THE_ADDRESS and context.can_improve and self._may_move(context)

    def _may_move(self, context: Context) -> bool:
        return self.allow_rotation and context.rotations < self.max_rotations

    def elsewhere(self, diagnosis: Diagnosis, context: Context) -> Decision:
        """Whether a page that a browser was refused is worth asking for from another address.

        For a retrieval that is a browser already, so there is no tier to climb to and nothing
        to solve first: another address or none. The rules for it are those of :meth:`react`,
        where a browser was sent past a check and refused.
        """
        layer = diagnosis.layer
        if context.attempt < self.max_attempts:
            if diagnosis.action is Action.ROTATE:
                return self._rotate(diagnosis, context)
            if diagnosis.action in (Action.SOLVE, Action.ESCALATE) and layer in WEIGHS_THE_ADDRESS:
                if self._should_relocate(layer, context):
                    return Decision(Move.RELOCATE, layer=layer, reason=diagnosis.detail)
                if context.solve_failed and context.can_rotate and self._may_move(context):
                    return Decision(Move.ROTATE, layer=layer, reason=diagnosis.detail)
        return Decision(Move.STOP, layer=layer, reason=diagnosis.detail or "no bypass exists")

    def _rotate(self, diagnosis: Diagnosis, context: Context) -> Decision:
        layer = diagnosis.layer
        # Without a layer it is a proxy that does not answer. Any other one will do for that.
        better = _hint(Layer.IP_REPUTATION) if layer is not None else "Configure another exit"
        if not self.allow_rotation:
            return Decision(
                Move.STOP,
                layer=layer,
                reason=_joined(diagnosis.detail, "changing the address is turned off"),
                hint="Set ScraperConfig.allow_rotation",
            )
        if not context.can_rotate:
            return Decision(
                Move.STOP,
                layer=layer,
                reason=_joined(diagnosis.detail, "there is no other address to ask from"),
                hint=better,
            )
        if context.rotations >= self.max_rotations:
            return Decision(
                Move.STOP,
                layer=layer,
                reason=_joined(
                    diagnosis.detail, f"{context.rotations + 1} addresses ended the same way"
                ),
                hint=better,
            )
        if layer is Layer.IP_REPUTATION and Layer.IP_REPUTATION not in context.exit_reach:
            return Decision(
                Move.STOP,
                layer=Layer.IP_REPUTATION,
                # Those ranges are published, so rotating between them cannot help.
                reason=_joined(
                    diagnosis.detail,
                    "every other address is of a datacenter or of Tor as well, and a site knows "
                    "those from published lists",
                ),
                hint=better,
            )
        return Decision(
            Move.ROTATE,
            tier=context.tier,
            layer=diagnosis.layer,
            reason=diagnosis.detail or "the address is spent",
        )

    def _escalate(self, diagnosis: Diagnosis, context: Context, current: Capability) -> Decision:
        layer = diagnosis.layer
        ladder = self.ladder(context.exit_reach)

        if current.avoids(layer):
            # Begun on what memory said went around this layer, and it no longer does.
            # The site may have stopped asking anybody, which one request by the tier
            # that was skipped finds out, and a browser started first would not. That
            # tier cannot come back here: this one is among the tried by then.
            unasked = [
                cap
                for cap in ladder
                if cap.cost < current.cost
                and cap.name not in context.tried
                and not cap.covers(layer)
                and not cap.avoids(layer)
            ]
            if unasked:
                return Decision(
                    Move.ESCALATE,
                    tier=unasked[-1].name,
                    layer=layer,
                    reason=f"{diagnosis.detail}; {unasked[-1].name} has not been asked yet",
                )

        # A tier that only goes around a check is no stronger than the one in use. Where
        # nothing is attributed, or the layer is one an exit lends to every tier, it would
        # otherwise be the cheapest that "covers" it.
        stronger = [
            cap
            for cap in ladder
            if cap.cost > current.cost
            and cap.covers(layer)
            and not self._only_goes_around(cap.name)
        ]
        # Only in answer to a challenge the tier in use was just given. A layer that came
        # from memory, with a tier that could not serve, is not such an answer: the page
        # has not been asked for by anything the layer would test.
        around = [
            cap
            for cap in ladder
            if diagnosis.action is Action.SOLVE
            and cap.cost > current.cost
            and cap.avoids(layer)
            and cap.name not in context.tried
        ]
        if around and (not stronger or around[0].cost < stronger[0].cost):
            # Only while it is the cheaper of the two. It is a guess about the site, and
            # a guess is worth one request, not a browser.
            return Decision(
                Move.ESCALATE,
                tier=around[0].name,
                layer=layer,
                reason=(
                    f"{diagnosis.detail or layer}; {around[0].name} does not claim to be "
                    "a browser and may not be asked"
                ),
            )
        if stronger:
            return Decision(
                Move.ESCALATE,
                tier=stronger[0].name,
                layer=layer,
                reason=diagnosis.detail or f"{current.name} cannot reach this layer",
            )

        if diagnosis.action is not Action.SOLVE and any(
            cap.cost > current.cost and cap.avoids(layer) and cap.name not in context.tried
            for cap in ladder
        ):
            # Nothing passes the layer and a way around it is there, but no tier has been
            # given the challenge in this retrieval: the archive had no capture, and the
            # layer is what memory holds. The tier the layer would test is asked first,
            # and where it is challenged the way around follows from that.
            tested = [
                cap
                for cap in ladder
                if cap.cost > current.cost
                and cap.name not in context.tried
                and not cap.covers(layer)
                and not cap.avoids(layer)
            ]
            if tested:
                return Decision(
                    Move.ESCALATE,
                    tier=tested[0].name,
                    layer=layer,
                    reason=f"{diagnosis.detail or layer}; {tested[0].name} is asked first",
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

        scored = layer in _SCORED and (context.refused or context.solve_failed)
        if scored and context.can_rotate and self._may_move(context):
            # By the plain client, as there may be nothing for a browser to do over there
            return Decision(
                Move.ROTATE,
                tier=(self.get("direct") or current).name,
                layer=layer,
                reason=f"{diagnosis.detail}; another address may score better",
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

        if current.avoids(layer):
            # Nothing passes the layer and the way around is closed. What is left is a
            # cheaper tier that was never asked, such as the archive.
            skipped = [
                cap for cap in ladder if cap.cost < current.cost and cap.name not in context.tried
            ]
            if skipped:
                return Decision(
                    Move.ESCALATE,
                    tier=skipped[-1].name,
                    layer=layer,
                    reason=f"{diagnosis.detail}; {skipped[-1].name} has not been asked yet",
                )

        return self._nothing_left(layer, current, diagnosis.detail)

    def _promote(
        self, diagnosis: Diagnosis, context: Context, current: Capability
    ) -> Optional[Layer]:
        """Re-attribute a repeatedly-failing emitted layer to the composite model.

        Returns the new layer, or ``None`` to leave the diagnosis alone. The
        scoring tiers cannot be told apart from outside, so a transport profile
        that keeps being rejected while a stronger tier exists is the only
        available evidence that the zone is running the per-zone composite.

        A layer the site named itself is left alone, however often it recurs. So is any
        layer while no stronger tier reaches the composite. The count is kept between runs,
        and a site refused three times was then given up after one request, with a browser
        and other addresses still to try.
        """
        layer = diagnosis.layer
        if layer is None or layer not in FORGEABLE or layer in _NAMED_BY_THE_SITE:
            return None
        if not current.covers(layer):
            return None
        if context.consecutive_failures < self.promote_after:
            return None
        if not any(
            cap.cost > current.cost and cap.covers(Layer.BOT_MANAGEMENT) for cap in self._by_cost
        ):
            return None
        logger.debug(
            "%s keeps binding under %s after %d failures; treating it as the per-zone model",
            layer,
            current.name,
            context.consecutive_failures,
        )
        return Layer.BOT_MANAGEMENT

    def _nothing_left(
        self, layer: Optional[Layer], current: Capability, detail: str = ""
    ) -> Decision:
        """The stop at the end of the ladder.

        It names no tier. Found live: with a browser set up, "direct is the strongest" read as
        though the browser had not been seen.
        """
        reason, hint = detail or f"{current.name} did not get the page", ""
        missing = [
            cap.name
            for cap in self._by_cost
            if layer is not None and layer in cap.reach and cap.cost > current.cost
        ]
        if missing:
            hint = f"{layer} needs {', '.join(missing)}, which is not enabled"
        elif layer is not None and not current.covers(layer):
            reason = _joined(reason, "nothing that is configured gets past that")
            hint = _hint(layer)
        # Else the tier that owns this layer is configured and still did not deliver. A hint
        # would tell the caller to configure the very thing they already have, which sends
        # them to check their config instead of the solver's own words, in the detail.
        return Decision(Move.STOP, layer=layer, reason=reason, hint=hint)


_HINTS: Dict[Layer, str] = {
    Layer.IP_REPUTATION: "Configure a residential or mobile-carrier exit",
    Layer.BROWSER_JS: "Configure a browser solver",
    Layer.CDP: "Configure a browser solver that does not drive over the standard automation "
    "channel",
    Layer.BEHAVIOURAL: "Slow the pacing down and let one identity accumulate history",
    Layer.MANAGED_CHALLENGE: "Configure a browser solver",
    Layer.TURNSTILE: "Configure a browser solver or a solving service",
    Layer.UNDER_ATTACK: "Configure a browser solver",
    Layer.BOT_MANAGEMENT: "Configure a managed provider, or accept inconsistent results",
    Layer.WORKERS: "Each site's own code is different, so look at what this one tests",
    Layer.AI_BOT_BLOCKER: "Stop declaring a crawler in the User-Agent, or sign the request and "
    "be verified",
}


def _hint(layer: Layer) -> str:
    return _HINTS.get(layer, "")


def _joined(*parts: str) -> str:
    """*parts* as one sentence, without those that are empty."""
    return "; ".join(part for part in parts if part)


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

    The client that sends the caller's own name is not here. It reaches none of the
    layers, and describes itself: see :class:`~scraper.tiers.NamedTier`.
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
    tried: Set[str] = field(default_factory=set)
    """Tiers moved on from. Emptied with a change of address, where each may do better."""
    around: Optional[Layer] = None
    """The layer the tier in use was sent around, when it is not one that can pass it."""
    remembered: bool = False
    """Whether that tier was begun with on what memory said, with no challenge seen by
    this retrieval. It is then the client in use for the site, and not a single request
    made on the way to a browser."""
    wants_person: str = ""
    """The product whose check the site last answered with, when it asks for a person. For the
    error, which would otherwise have it in its words alone."""
    hint: str = ""
    """What the tier that could not serve last would have changed. For the error too."""
    browsed: bool = False
    """Whether a browser has been sent for the page and has not got it."""

    def begin_around(self, layer: Layer) -> None:
        """Mark the tier this retrieval starts on as one memory says goes around *layer*."""
        self.around = layer
        self.remembered = True

    def move_to(self, tier: str, around: Optional[Layer] = None) -> None:
        """Go on with *tier*, remembering the one left behind as tried."""
        if tier != self.tier:
            self.tried.add(self.tier)
        self.tier = tier
        self.around = around
        self.remembered = False

    def new_address(self, tier: str = "") -> None:
        """Start over from another address, on *tier* when one is named."""
        self.rotations += 1
        self.tried.clear()
        if tier:
            self.tier = tier
            self.around = None
            self.remembered = False

    def note(self, decision: Decision) -> None:
        if decision.move is not Move.STOP:
            self.history.append(str(decision))

    def trail(self) -> str:
        """The moves that led to the end, without the stop. Its reason is what the error says,
        and a line of the log used to have it twice."""
        return " | ".join(self.history)
