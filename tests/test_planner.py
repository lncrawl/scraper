"""The policy: what gets changed, given what is actually binding.

The three tests that matter most are in :class:`TestPossessIsNeverRotated`,
:class:`TestRotationNeedsSomewhereBetter` and :class:`TestEscalationGoesSomewhereUseful`.
Each of them is a case where the conventional status-code table does the wrong
thing, and each is the reason this module exists rather than a dictionary.
"""

from __future__ import annotations

import pytest

from scraper.diagnosis import Action, Diagnosis, diagnose
from scraper.layers import Layer
from scraper.planner import (
    Capability,
    Context,
    Move,
    Planner,
    default_capabilities,
)

RESIDENTIAL = frozenset({Layer.IP_REPUTATION})
DATACENTER = frozenset()


def full_planner(**kwargs) -> Planner:
    return Planner(
        default_capabilities(archive=False, browser=True, managed=True),
        **kwargs,
    )


def direct_only() -> Planner:
    return Planner(default_capabilities())


class TestWhereToStart:
    def test_a_cold_origin_starts_cheap(self):
        assert full_planner().start().name == "direct"

    def test_a_known_challenge_starts_at_the_tier_that_handles_it(self):
        # The point of remembering: rediscovering this costs a failed request, and
        # failed requests are what the behavioural layer counts.
        chosen = full_planner().start(binding=Layer.MANAGED_CHALLENGE)
        assert chosen.name == "clearance"

    def test_it_starts_at_the_cheapest_tier_that_reaches_not_the_strongest(self):
        chosen = full_planner().start(binding=Layer.SUPER_BOT_FIGHT)
        assert chosen.name == "direct"

    def test_a_remembered_tier_is_honoured_when_it_still_reaches(self):
        chosen = full_planner().start(binding=Layer.CDP, preferred="managed")
        assert chosen.name == "managed"

    def test_a_remembered_tier_that_cannot_reach_is_ignored(self):
        chosen = full_planner().start(binding=Layer.CDP, preferred="direct")
        assert chosen.name == "clearance"

    def test_an_impassable_binding_does_not_pick_a_tier_to_fight_it(self):
        assert full_planner().start(binding=Layer.ACCESS).name == "direct"

    def test_the_archive_is_first_when_enabled(self):
        planner = Planner(default_capabilities(archive=True))
        assert planner.start().name == "archive"

    def test_a_planner_needs_something_to_plan_with(self):
        with pytest.raises(ValueError):
            Planner([])


class TestPossessIsNeverRotated:
    """The single most consequential rule in the library.

    A layer that reads accumulated history is reset by discarding identity. The
    naive reflex — new address, try again — guarantees the history never gets long
    enough to pass, so the run looks busy forever.
    """

    def test_a_throttle_slows_down(self):
        decision = full_planner().react(
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited", retry_after=7.0),
            Context(tier="direct", exit_reach=RESIDENTIAL, interval=2.0),
        )
        assert decision.move is Move.BACKOFF
        assert decision.wait == 7.0

    def test_even_a_rotate_verdict_is_downgraded_when_the_layer_is_possessed(self):
        # Whatever standing this address has built is the only asset in play.
        decision = full_planner().react(
            Diagnosis(Action.ROTATE, Layer.BEHAVIOURAL, "looks automated"),
            Context(tier="direct", exit_reach=RESIDENTIAL, interval=3.0),
        )
        assert decision.move is Move.ACCUMULATE
        assert decision.move is not Move.ROTATE

    def test_arriving_cold_is_fixed_by_arriving_warm(self):
        decision = full_planner().react(
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited"),
            Context(tier="direct", exit_reach=RESIDENTIAL, warmed=False),
        )
        assert decision.move is Move.WARM

    def test_the_wait_falls_back_to_the_learned_interval(self):
        decision = full_planner().react(
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited"),
            Context(tier="direct", exit_reach=RESIDENTIAL, interval=12.0),
        )
        assert decision.wait == 12.0


class TestRotationNeedsSomewhereBetter:
    def test_a_blocked_address_rotates_when_a_better_kind_exists(self):
        decision = full_planner().react(
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "Cloudflare error 1020"),
            Context(tier="direct", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.ROTATE

    def test_rotating_between_published_ranges_is_refused_and_explained(self):
        # Datacenter and Tor ranges are published, so the replacement is blocklisted
        # for the same reason as the original. Saying so beats proving it one exit at
        # a time.
        decision = full_planner().react(
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "Cloudflare error 1020"),
            Context(tier="direct", exit_reach=DATACENTER),
        )
        assert decision.move is Move.STOP
        assert decision.layer is Layer.IP_REPUTATION
        assert "residential" in decision.hint and "1020" in decision.reason

    def test_rotating_with_nowhere_to_go_is_refused_immediately(self):
        """Found live: readwn.com bans this machine's ASN (Cloudflare 1005).

        With one address or none, a rotation lands on the address that was just
        refused. Spending the rotation budget to discover that is pure waste.
        """
        decision = full_planner().react(
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "Cloudflare error 1005"),
            Context(tier="direct", exit_reach=RESIDENTIAL, can_rotate=False),
        )
        assert decision.move is Move.STOP
        assert "no other address to ask from" in decision.reason
        assert "1005" in decision.reason

    def test_rotation_is_bounded(self):
        decision = full_planner(max_rotations=1).react(
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "blocked"),
            Context(tier="direct", exit_reach=RESIDENTIAL, rotations=1),
        )
        assert decision.move is Move.STOP
        assert "2 addresses ended the same way" in decision.reason

    def test_rotation_can_be_switched_off_entirely(self):
        decision = full_planner(allow_rotation=False).react(
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "blocked"),
            Context(tier="direct", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.STOP


class TestAChallengeMovesToABetterAddress:
    """A challenge met on Tor is often about Tor, and one request finds out."""

    @staticmethod
    def react(planner: Planner, layer: Layer = Layer.MANAGED_CHALLENGE, **context):
        settings = {"tier": "direct", "exit_reach": RESIDENTIAL, "can_improve": True}
        return planner.react(
            Diagnosis(Action.SOLVE, layer, "challenge"), Context(**{**settings, **context})
        )

    def test_it_goes_before_giving_up_and_before_a_browser(self):
        assert self.react(direct_only()).move is Move.RELOCATE
        assert self.react(full_planner()).move is Move.RELOCATE

    def test_it_starts_over_on_the_cheap_tier(self):
        # What put the browser in charge was the old address.
        decision = self.react(full_planner(), tier="clearance")
        assert decision.move is Move.RELOCATE
        assert decision.tier == "direct"

    def test_without_a_better_kind_nothing_changes(self):
        assert self.react(direct_only(), can_improve=False).move is Move.STOP
        assert self.react(full_planner(), can_improve=False).move is Move.ESCALATE

    def test_it_spends_the_rotation_budget(self):
        planner = full_planner(max_rotations=1)
        assert self.react(planner, rotations=1).move is Move.ESCALATE
        assert self.react(full_planner(allow_rotation=False)).move is Move.ESCALATE

    @pytest.mark.parametrize("layer", [Layer.UNDER_ATTACK, Layer.CDP, Layer.BROWSER_JS])
    def test_a_layer_that_ignores_the_address_is_left_to_the_ladder(self, layer: Layer):
        assert self.react(full_planner(), layer).move is Move.ESCALATE

    def test_a_throttle_still_holds_the_address(self):
        decision = full_planner().react(
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited"),
            Context(tier="direct", can_improve=True),
        )
        assert decision.move is Move.BACKOFF


class TestARefusedBrowserTriesAnotherAddress:
    """Measured over ten Tor exits on two sites: a browser passed both on three of them, one
    on another, and neither on six."""

    @staticmethod
    def react(planner: Planner, layer: Layer = Layer.MANAGED_CHALLENGE, **context):
        settings = {"tier": "clearance", "solve_failed": True}
        return planner.react(
            Diagnosis(Action.ESCALATE, layer, "no clearance"),
            Context(**{**settings, **context}),
        )

    @staticmethod
    def browser_only(**kwargs) -> Planner:
        return Planner(default_capabilities(browser=True), **kwargs)

    def test_it_moves_and_sends_the_browser_again(self):
        decision = self.react(self.browser_only())
        assert decision.move is Move.ROTATE
        assert decision.tier == "clearance"
        assert "no clearance" in decision.reason

    def test_a_challenge_alone_does_not_move(self):
        # The rule this is the one exception to: the next exit is challenged as well.
        assert self.react(self.browser_only(), solve_failed=False).move is Move.STOP

    def test_a_stronger_tier_goes_first(self):
        decision = self.react(full_planner())
        assert (decision.move, decision.tier) == (Move.ESCALATE, "managed")

    def test_a_better_kind_of_address_goes_first(self):
        assert self.react(self.browser_only(), can_improve=True).move is Move.RELOCATE

    def test_it_is_bounded(self):
        assert self.react(self.browser_only(max_rotations=1), rotations=1).move is Move.STOP
        assert self.react(self.browser_only(allow_rotation=False)).move is Move.STOP
        assert self.react(self.browser_only(), can_rotate=False).move is Move.STOP

    def test_a_layer_that_reads_history_still_holds_the_address(self):
        assert self.react(self.browser_only(), Layer.BEHAVIOURAL).move is Move.ACCUMULATE


class TestAPlainRefusalTriesAnotherAddress:
    """Found live: hostednovel.com refused one direct connection with a 403 and served ten Tor
    exits of ten, while the pool that was set up for it was never asked."""

    @staticmethod
    def react(planner: Planner, layer: Layer = Layer.SUPER_BOT_FIGHT, **context):
        settings = {"tier": "direct", "refused": True}
        return planner.react(
            Diagnosis(Action.ESCALATE, layer, "scored as automated"),
            Context(**{**settings, **context}),
        )

    def test_it_moves_when_no_tier_is_left(self):
        assert self.react(direct_only()).move is Move.ROTATE

    def test_it_still_does_after_many_failures(self):
        # The count is kept between runs, so it ended every later one after a single request.
        assert self.react(direct_only(), consecutive_failures=9).move is Move.ROTATE

    def test_many_failures_do_not_skip_the_browser(self):
        planner = Planner(default_capabilities(browser=True))
        decision = self.react(planner, consecutive_failures=9)
        assert (decision.move, decision.tier) == (Move.ESCALATE, "clearance")

    def test_after_a_browser_the_next_address_is_asked_plainly(self):
        planner = Planner(default_capabilities(browser=True))
        decision = self.react(planner, tier="clearance", refused=False, solve_failed=True)
        assert (decision.move, decision.tier) == (Move.ROTATE, "direct")

    def test_a_person_who_closed_the_window_is_not_shown_another(self):
        planner = Planner(default_capabilities(browser=True))
        assert self.react(planner, tier="clearance", refused=False).move is Move.STOP

    def test_it_is_bounded(self):
        assert self.react(direct_only(), rotations=2).move is Move.STOP
        assert self.react(direct_only(), can_rotate=False).move is Move.STOP

    @pytest.mark.parametrize("layer", [Layer.WORKERS, Layer.HEADER_ORDER, Layer.AI_BOT_BLOCKER])
    def test_not_where_the_address_is_not_the_reason(self, layer: Layer):
        assert self.react(direct_only(), layer).move is Move.STOP


class TestAPageThatABrowserWasRefused:
    """A render has a browser already. What is left to change is the address, or nothing."""

    CHECK = Diagnosis(Action.SOLVE, Layer.MANAGED_CHALLENGE, "a check")
    BLOCK = Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "a block")

    @staticmethod
    def move(met: Diagnosis, planner: Planner = full_planner(), **context) -> Move:
        settings = {"tier": "render", "solve_failed": True, "exit_reach": RESIDENTIAL}
        return planner.elsewhere(met, Context(**{**settings, **context})).move

    def test_the_next_address_is_asked(self):
        assert self.move(self.CHECK) is Move.ROTATE
        assert self.move(self.BLOCK) is Move.ROTATE
        assert self.move(self.CHECK, can_improve=True) is Move.RELOCATE

    def test_not_where_a_person_was_shown_the_check(self):
        # They would be shown one window after the other.
        assert self.move(self.CHECK, solve_failed=False) is Move.STOP

    def test_not_where_the_address_is_not_the_reason(self):
        for met in (
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited"),
            Diagnosis(Action.SOLVE, Layer.UNDER_ATTACK, "everybody is checked"),
            Diagnosis(Action.ESCALATE, Layer.WORKERS, "a rule of the site"),
            Diagnosis(Action.REFUSE, Layer.ACCESS, "sign in"),
            Diagnosis(Action.RETRY, None, "the server is down"),
        ):
            assert self.move(met) is Move.STOP

    def test_it_is_bounded(self):
        for met in (self.CHECK, self.BLOCK):
            assert self.move(met, can_rotate=False) is Move.STOP
            assert self.move(met, rotations=2) is Move.STOP
            assert self.move(met, attempt=5) is Move.STOP
            assert self.move(met, full_planner(allow_rotation=False)) is Move.STOP

    def test_a_dead_proxy_is_not_answered_with_talk_of_reputation(self):
        dead = Diagnosis(Action.ROTATE, None, "the connection through the proxy failed")
        stop = full_planner().elsewhere(dead, Context(tier="render", can_rotate=False))
        assert "residential" not in stop.hint and stop.layer is None


class TestEscalationGoesSomewhereUseful:
    def test_a_challenge_escalates_to_the_solver(self):
        decision = full_planner().react(
            Diagnosis(Action.SOLVE, Layer.MANAGED_CHALLENGE, "challenge"),
            Context(tier="direct", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.ESCALATE
        assert decision.tier == "clearance"

    def test_it_stops_at_the_cheapest_tier_that_reaches(self):
        decision = full_planner().react(
            Diagnosis(Action.ESCALATE, Layer.CDP, "automation detected"),
            Context(tier="direct", exit_reach=RESIDENTIAL),
        )
        assert decision.tier == "clearance"

    def test_without_a_solver_the_message_names_what_is_missing(self):
        decision = direct_only().react(
            Diagnosis(Action.SOLVE, Layer.MANAGED_CHALLENGE, "challenge"),
            Context(tier="direct", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.STOP
        assert "browser solver" in decision.hint

    def test_a_challenge_under_the_solving_tier_re_solves_rather_than_escalating(self):
        # Almost always a clearance earned under a different identity, so the fix is
        # to solve again on the identity actually in force.
        decision = full_planner().react(
            Diagnosis(Action.SOLVE, Layer.MANAGED_CHALLENGE, "challenge"),
            Context(tier="managed", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.RETRY


class TestPromotion:
    def test_a_repeatedly_rejected_profile_becomes_the_per_zone_model(self):
        # The scoring tiers are indistinguishable from outside, so recurrence is the
        # only evidence there is that the zone runs the composite.
        decision = full_planner(promote_after=3).react(
            Diagnosis(Action.ESCALATE, Layer.SUPER_BOT_FIGHT, "scored as automated"),
            Context(tier="direct", exit_reach=RESIDENTIAL, consecutive_failures=3),
        )
        assert decision.move is Move.ESCALATE
        assert decision.layer is Layer.BOT_MANAGEMENT

    def test_one_failure_is_not_evidence_of_anything(self):
        decision = full_planner(promote_after=3).react(
            Diagnosis(Action.ESCALATE, Layer.SUPER_BOT_FIGHT, "scored as automated"),
            Context(tier="direct", exit_reach=RESIDENTIAL, consecutive_failures=1),
        )
        assert decision.layer is Layer.SUPER_BOT_FIGHT

    def test_a_declared_crawler_is_never_promoted(self):
        # That block is about the User-Agent, and no number of repetitions turns it
        # into a machine-learning verdict.
        decision = full_planner(promote_after=1).react(
            Diagnosis(Action.ESCALATE, Layer.AI_BOT_BLOCKER, "declared crawler"),
            Context(tier="direct", exit_reach=RESIDENTIAL, consecutive_failures=9),
        )
        assert decision.layer is Layer.AI_BOT_BLOCKER


class TestARefusedSignature:
    """Cloudflare 1010 is about the headers, so nothing here may touch the address.

    Diagnosed from the page rather than built by hand, because what is worth pinning is
    the pair: a layer that reads well in the diagnosis can still react badly here.
    """

    @staticmethod
    def react(planner: Planner, **context):
        settings = {"tier": "direct", "exit_reach": RESIDENTIAL}
        return planner.react(
            diagnose(status=403, body="<p>Error 1010</p>"), Context(**{**settings, **context})
        )

    @pytest.mark.parametrize("planner", [direct_only(), full_planner()])
    def test_a_better_address_is_not_tried(self, planner: Planner):
        # What the two Bot Fight layers would have done with it.
        decision = self.react(planner, can_improve=True)
        assert decision.move not in (Move.RELOCATE, Move.ROTATE)

    def test_without_a_stronger_tier_it_stops_and_says_which_code(self):
        decision = self.react(direct_only())
        assert decision.move is Move.STOP
        assert decision.layer is Layer.HEADER_ORDER
        assert "1010" in decision.reason
        assert "browser solver" not in decision.reason

    def test_repeating_it_does_not_make_it_the_per_zone_model(self):
        # Promotion is for refusals that cannot be told apart, and this one is labelled.
        decision = self.react(full_planner(promote_after=1), consecutive_failures=9)
        assert decision.layer is Layer.HEADER_ORDER

    def test_the_next_run_does_not_start_at_the_browser(self):
        # Read as layer 7 it did, for a site whose defences had not asked for one.
        assert full_planner().start(binding=Layer.HEADER_ORDER).name == "direct"


class TestStopping:
    @pytest.mark.parametrize("layer", [Layer.WEB_BOT_AUTH, Layer.ACCESS])
    def test_a_layer_that_reads_a_secret_stops_immediately(self, layer: Layer):
        decision = full_planner().react(
            Diagnosis(Action.REFUSE, layer, "no bypass"),
            Context(tier="direct", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.STOP

    def test_a_secret_bearing_layer_stops_even_when_the_action_says_otherwise(self):
        decision = full_planner().react(
            Diagnosis(Action.ESCALATE, Layer.ACCESS, "login"),
            Context(tier="direct", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.STOP

    def test_attempts_are_bounded(self):
        decision = full_planner(max_attempts=3).react(
            Diagnosis(Action.RETRY, None, "flaky"),
            Context(tier="direct", attempt=3),
        )
        assert decision.move is Move.STOP
        assert "3 attempts" in decision.reason

    def test_the_strongest_tier_failing_says_what_it_met(self):
        decision = full_planner().react(
            Diagnosis(Action.ESCALATE, Layer.BOT_MANAGEMENT, "composite"),
            Context(tier="managed", exit_reach=RESIDENTIAL),
        )
        assert decision.move is Move.STOP
        assert decision.reason == "composite" and decision.hint == ""

    def test_a_configured_tier_that_failed_is_not_advised_to_be_configured(self):
        """Found live: a browser solver ran, produced no clearance, and the stop said
        "Configure a browser solver".

        That sends the reader to check their configuration instead of the solver's own
        output, which is where the reason actually is.
        """
        planner = Planner(default_capabilities(browser=True))
        decision = planner.react(
            Diagnosis(
                Action.ESCALATE,
                Layer.MANAGED_CHALLENGE,
                "cdp finished without a clearance cookie",
            ),
            Context(tier="clearance", attempt=2),
        )
        assert decision.move is Move.STOP
        assert decision.hint == ""
        assert "without a clearance cookie" in decision.reason

    def test_a_layer_genuinely_out_of_reach_still_gets_the_hint(self):
        # The hint is right when the capability is actually absent.
        decision = direct_only().react(
            Diagnosis(Action.ESCALATE, Layer.CDP, "automation detected"),
            Context(tier="direct", attempt=2),
        )
        assert decision.move is Move.STOP
        assert "browser solver" in decision.hint


class TestPlainMoves:
    def test_a_clean_response_proceeds(self):
        decision = full_planner().react(Diagnosis(Action.ACCEPT), Context(tier="direct"))
        assert decision.move is Move.PROCEED

    def test_a_transient_error_retries_on_the_same_tier(self):
        decision = full_planner().react(
            Diagnosis(Action.RETRY, None, "502", retry_after=1.5),
            Context(tier="direct"),
        )
        assert decision.move is Move.RETRY
        assert decision.tier == "direct"
        assert decision.wait == 1.5


class TestCapabilities:
    def test_the_exits_reach_is_folded_in_rather_than_claimed_by_the_tier(self):
        # A tier does not change where packets come from; the exit does.
        direct = default_capabilities()[0]
        assert Layer.IP_REPUTATION not in direct.reach
        assert Layer.IP_REPUTATION in direct.with_reach(RESIDENTIAL).reach

    def test_declaring_one_transport_layer_declares_the_group(self):
        direct = default_capabilities()[0]
        assert Layer.HEADER_ORDER in direct.reach
        assert Layer.POST_QUANTUM in direct.reach

    def test_no_tier_claims_a_layer_that_reads_a_secret(self):
        for cap in default_capabilities(archive=True, browser=True, managed=True):
            assert Layer.WEB_BOT_AUTH not in cap.reach
            assert Layer.ACCESS not in cap.reach

    def test_the_ladder_is_ordered_by_cost(self):
        planner = full_planner()
        costs = [cap.cost for cap in planner.ladder()]
        assert costs == sorted(costs)

    def test_covers_treats_no_layer_as_covered(self):
        assert Capability(name="x", cost=1).covers(None)

    def test_the_capability_list_is_ordered_by_cost_and_is_a_copy(self):
        planner = full_planner()
        assert [cap.cost for cap in planner.capabilities] == sorted(
            cap.cost for cap in planner.capabilities
        )
        planner.capabilities.clear()
        assert planner.capabilities, "the planner handed out its own list"

    def test_the_cheapest_capability_is_the_first_rung(self):
        assert full_planner().cheapest().name == "direct"

    def test_a_capability_can_be_looked_up_by_name(self):
        planner = full_planner()
        found = planner.get("clearance")
        assert found is not None and found.name == "clearance"
        assert planner.get("nonexistent") is None

    def test_a_planner_needs_at_least_one_capability(self):
        with pytest.raises(ValueError, match="at least one capability"):
            Planner([])


class TestReasoningAboutWhatIsLeft:
    def test_a_tier_the_planner_does_not_know_falls_back_to_the_cheapest(self):
        # A tier name arriving from persisted state that this build no longer offers
        # must not crash the planner; starting cheap is the correct degradation.
        decision = full_planner().react(
            Diagnosis(Action.ESCALATE, Layer.BROWSER_JS, "challenged"),
            Context(tier="a-tier-from-an-older-config"),
        )
        assert decision.move is Move.ESCALATE
        assert decision.tier == "clearance"

    def test_a_layer_the_current_tier_never_claimed_is_not_re_attributed(self):
        """Promotion is evidence that the *configured* tier keeps being rejected.

        The scoring tiers cannot be told apart from outside, so repeated failure under
        a tier that covers the layer is the only signal available. Repeated failure
        under one that never covered it says nothing — the answer is to escalate, not
        to rewrite the diagnosis.
        """
        decision = full_planner().react(
            Diagnosis(Action.ESCALATE, Layer.BROWSER_JS, "challenged"),
            Context(tier="direct", consecutive_failures=9),
        )
        assert decision.move is Move.ESCALATE
        assert decision.tier == "clearance"
        assert decision.layer is Layer.BROWSER_JS

    def test_the_strongest_tier_failing_with_nothing_to_attribute_says_so(self):
        # No layer means no advice to give about a layer, and inventing one would
        # send the caller to configure something that is not the problem.
        decision = full_planner().react(
            Diagnosis(Action.ESCALATE, None, ""),
            Context(tier="managed"),
        )
        assert decision.move is Move.STOP
        assert decision.reason == "managed did not get the page" and decision.hint == ""

    def test_a_layer_beyond_every_tier_names_what_would_move_it(self):
        decision = direct_only().react(
            Diagnosis(Action.ESCALATE, Layer.BROWSER_JS, "challenged"),
            Context(tier="direct"),
        )
        assert decision.move is Move.STOP
        assert "browser solver" in decision.hint

    def test_a_tier_that_owns_the_layer_and_still_failed_points_at_its_own_output(self):
        # The generic hint would tell the caller to configure the very thing they
        # already have, which sends them to check their config instead of the solver's
        # output, where the actual reason is.
        decision = full_planner().react(
            Diagnosis(Action.ESCALATE, Layer.TURNSTILE, "the solver timed out"),
            Context(tier="managed"),
        )
        assert decision.move is Move.STOP
        assert decision.reason == "the solver timed out" and decision.hint == ""


class TestRetriesBackOff:
    """408, 502, 504 and the 52x family carry no `Retry-After`, so without a backoff
    a retry on one of those is issued back-to-back against a struggling site.
    """

    def _planner(self, **kw):
        from scraper.planner import Planner, default_capabilities

        return Planner(default_capabilities(), **kw)

    def _wait(self, planner, attempt):
        from scraper.diagnosis import Action, Diagnosis
        from scraper.planner import Context

        decision = planner.react(
            Diagnosis(Action.RETRY, None, "upstream error (HTTP 502)"),
            Context(tier="direct", attempt=attempt),
        )
        return decision.wait

    def test_the_wait_doubles_per_attempt(self):
        planner = self._planner(max_attempts=6, retry_backoff=1.0, max_retry_wait=30.0)
        assert [self._wait(planner, n) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 8.0]

    def test_the_wait_is_capped(self):
        planner = self._planner(max_attempts=20, retry_backoff=1.0, max_retry_wait=5.0)
        assert self._wait(planner, 10) == 5.0

    def test_a_server_named_delay_wins(self):
        from scraper.diagnosis import Action, Diagnosis
        from scraper.planner import Context

        planner = self._planner(retry_backoff=8.0)
        decision = planner.react(
            Diagnosis(Action.RETRY, None, "origin unavailable", retry_after=0.5),
            Context(tier="direct", attempt=3),
        )
        assert decision.wait == 0.5


class TestWhatTheStopSays:
    def test_it_names_no_tier(self):
        """Found live: with a browser set up, the stop said "direct is the strongest".

        It read as though the browser had not been seen. The browser was there, and
        does nothing for a refusal by the site's own code.
        """
        with_browser = Planner(default_capabilities(browser=True))
        refused = Diagnosis(Action.ESCALATE, Layer.WORKERS, "forbidden by the origin")
        decision = with_browser.react(refused, Context(tier="direct"))
        assert decision.move is Move.STOP
        assert "nothing that is configured gets past that" in decision.reason
        assert not any(name in decision.reason for name in ("direct", "clearance"))

    def test_a_page_that_wants_a_script_run_says_what_the_page_did(self):
        # The name of the layer does not, and the remedy rests on it.
        gate = Diagnosis(Action.SOLVE, Layer.BROWSER_JS, "the page is nothing but a script")
        decision = direct_only().react(gate, Context(tier="direct"))
        assert decision.move is Move.STOP
        assert "Configure a browser solver" in decision.hint
        assert "the page is nothing but a script" in decision.reason

    def test_with_a_browser_such_a_page_is_given_to_it(self):
        gate = Diagnosis(Action.SOLVE, Layer.BROWSER_JS, "the page is nothing but a script")
        decision = Planner(default_capabilities(browser=True)).react(gate, Context(tier="direct"))
        assert (decision.move, decision.tier) == (Move.ESCALATE, "clearance")
