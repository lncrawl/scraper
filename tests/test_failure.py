"""Describing a failure in words, without prescribing what to do about it.

The line this module is built on: everything here is derived from this package's own
types, so two consumers writing it themselves would disagree about the same failure.
Advice is the other side of that line — "configure a proxy in the crawler settings" names
one application's UI — and its absence here is the thing most likely to erode, so it is
asserted rather than assumed. So is the other half of it: the words are for somebody who has
never heard of a layer.
"""

from __future__ import annotations

import re

import pytest
from PIL import UnidentifiedImageError
from requests import HTTPError, RequestException, Response
from requests.exceptions import JSONDecodeError

from scraper import failure
from scraper.browser import RenderError, SolveError, SolverUnavailable, StillUp
from scraper.exceptions import (
    Aborted,
    Blocked,
    Exhausted,
    Impassable,
    MissingDependency,
    NotAWebAddress,
    Poisoned,
    TierUnavailable,
)
from scraper.failure import Remedy, remedies, summarise
from scraper.layers import LAYERS, Layer, Trait
from scraper.wire import PageNotLoaded


def http(code: int) -> HTTPError:
    error = HTTPError("boom")
    response = Response()
    response.status_code = code
    error.response = response
    return error


class TestNamingTheFailure:
    @pytest.mark.parametrize(
        "error,expected",
        [
            (Impassable(Layer.WEB_BOT_AUTH, "no bypass", "u"), failure.IMPASSABLE),
            (Exhausted(Layer.BOT_MANAGEMENT, "gave up", "u"), failure.EXHAUSTED),
            (Blocked(Layer.IP_REPUTATION, "refused", "u"), failure.BLOCKED),
            (Poisoned("u", "decoy"), failure.POISONED),
            (TierUnavailable("clearance", "none", "u"), failure.TIER_UNAVAILABLE),
            (MissingDependency("Pillow", "images"), failure.MISSING_DEPENDENCY),
            (RenderError("never appeared"), failure.RENDER_FAILED),
            (RenderError("never appeared", status=200), failure.RENDER_FAILED),
            # Without a browser the same page is an `HTTPError`.
            (RenderError("never appeared", status=404), failure.HTTP_ERROR),
            # A host that is not there says nothing about the browser.
            (PageNotLoaded("not loaded", "net::ERR_NAME_NOT_RESOLVED"), failure.UNREACHABLE),
            (SolverUnavailable("none is installed"), failure.SOLVE_FAILED),
            (SolveError("no cookie"), failure.SOLVE_FAILED),
            (Aborted("cancelled"), failure.ABORTED),
            (http(404), failure.HTTP_ERROR),
            (UnidentifiedImageError("bad"), failure.BAD_IMAGE),
            # A `RequestException` too, and the site was reached.
            (JSONDecodeError("Expecting value", "<html>", 0), failure.BAD_JSON),
            (RequestException("reset"), failure.UNREACHABLE),
            (RuntimeError("other"), failure.FAILED),
        ],
    )
    def test_each_class_of_failure_has_a_stable_name(self, error, expected):
        # Consumers key health tallies and API fields on these, so a drifting name
        # silently splits one failure into two wherever it is counted.
        assert failure.failure_kind(error) == expected

    def test_a_block_with_no_layer_is_unreachable_not_blocked(self):
        # "Refused" and "never arrived" are different things to act on.
        assert failure.failure_kind(Blocked(None, "no route", "u")) == failure.UNREACHABLE

    def test_it_names_the_failure_without_pillow(self, monkeypatch):
        """Found live: without the `image` extra every failure was answered with an ImportError.

        The reason that was asked about was lost with it.
        """
        import builtins

        real = builtins.__import__

        def without_pillow(name, *args, **kwargs):
            if name == "PIL" or name.startswith("PIL."):
                raise ModuleNotFoundError("No module named 'PIL'", name="PIL")
            return real(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", without_pillow)
        error = Exhausted(Layer.MANAGED_CHALLENGE, "gave up", "u")
        assert failure.failure_kind(error) == failure.EXHAUSTED
        assert failure.failure_kind(RequestException("reset")) == failure.UNREACHABLE
        assert failure.summarise(error)[0].endswith(": u")

    def test_every_name_is_listed(self):
        assert set(failure.FAILURE_KINDS) == {
            failure.failure_kind(e)
            for e in (
                Impassable(Layer.WEB_BOT_AUTH, "x", "u"),
                Exhausted(Layer.BOT_MANAGEMENT, "x", "u"),
                Blocked(Layer.IP_REPUTATION, "x", "u"),
                Blocked(None, "x", "u"),
                Poisoned("u", "x"),
                TierUnavailable("t", "x", "u"),
                MissingDependency("p", "w"),
                RenderError("x"),
                SolveError("x"),
                Aborted("x"),
                http(500),
                UnidentifiedImageError("x"),
                JSONDecodeError("x", "", 0),
                RuntimeError("x"),
            )
        }


class TestWhatIsPermanent:
    def test_a_held_secret_and_decoy_content_are_permanent(self):
        assert failure.is_permanent(Impassable(Layer.WEB_BOT_AUTH, "x", "u"))
        assert failure.is_permanent(Poisoned("u", "x"))

    def test_exhausted_is_not(self):
        # It says every tier *this configuration* reaches was spent. A proxy or a browser
        # may still get through, so calling it permanent would retire a source over a
        # setting.
        assert not failure.is_permanent(Exhausted(Layer.BOT_MANAGEMENT, "x", "u"))


class TestReadingTheLayer:
    def test_the_layer_comes_from_the_error_not_the_status(self):
        blocked = Blocked(Layer.BOT_MANAGEMENT, "x", "u")
        assert failure.blocking_layer(blocked) is Layer.BOT_MANAGEMENT
        assert failure.blocking_layer(http(403)) is None

    def test_every_trait_has_a_clause(self):
        for trait in Trait:
            assert failure.reads(trait)

    def test_reads_is_a_clause_not_a_sentence(self):
        # It has to sit inside "It reads {…}, so {the caller's remedy}." — a full stop
        # here would make the seam visible the first time either side rephrased.
        for trait in Trait:
            clause = failure.reads(trait)
            assert not clause.endswith(".")
            assert clause[0].islower()


class TestTheProseItProduces:
    def test_the_headline_names_what_the_site_did(self):
        first = summarise(Blocked(Layer.IP_REPUTATION, "x", "u"), url="https://s.test/")[0]
        assert first == (
            "The site keeps out the IP address that the request came from: https://s.test/"
        )

    def test_the_url_and_status_ride_on_the_headline(self):
        first = summarise(http(503), url="https://s.test/p")[0]
        assert first == "The site answered with an error (HTTP 503): https://s.test/p"
        # What requests says of it is the same once more.
        assert len(summarise(http(503), url="https://s.test/p")) == 1

    @pytest.mark.parametrize("layer", list(Layer))
    def test_it_is_for_somebody_who_does_not_know_this_library(self, layer: Layer):
        """Seen in an application: "L9 Managed challenge: Escalating interstitial. It reads
        both the bytes the client sends and something it must hold". None of it was of use to
        the person who had asked for a book."""
        error = Exhausted(
            layer,
            "the site showed a check in place of the page (HTTP 403)",
            "https://s.test/",
            hint="Configure a browser solver",
            trail="escalate -> clearance: composite",
        )
        said = " ".join(summarise(error))
        info = LAYERS[layer]
        for word in (str(layer), f"L{layer.value} ", info.title, info.summary, "->", "Configure"):
            assert word not in said
        assert not re.search(r"\b(tier|layer|solver|escalat|composite|cookie)", said, re.I)
        assert not said.startswith(failure.NOT_A_REFUSAL)

    def test_the_detail_is_a_sentence_of_its_own(self):
        error = Blocked(Layer.IP_REPUTATION, "the site refused it", "https://s.test/")
        assert summarise(error)[1:] == ["The site refused it."]
        # A name keeps its spelling.
        assert summarise(SolveError("net::ERR_FAILED happened"))[1] == "net::ERR_FAILED happened."

    def test_a_retrieval_that_ended_without_a_layer_is_not_called_a_refusal(self):
        """Found live: a timeout and a parked name opened with the words for a refusal."""
        reason = "the connection failed (Timeout); gave up after 2 attempts"
        gone = Exhausted(None, reason, "https://s.test/")
        assert summarise(gone) == [
            f"{failure.NOT_A_REFUSAL}: https://s.test/",
            "The connection failed (Timeout); gave up after 2 attempts.",
        ]
        # The name of the kind stays: tallies are keyed on it.
        assert failure.failure_kind(gone) == failure.EXHAUSTED

    def test_a_check_that_asks_for_a_person_says_so(self):
        error = Exhausted(Layer.MANAGED_CHALLENGE, "x", "u", wants_person="hCaptcha")
        assert summarise(error)[0] == "The site shows a check that asks for a person: u"

    def test_no_browser_is_told_from_a_browser_that_broke_off(self):
        none = summarise(SolverUnavailable("no browser is installed"))
        assert none == [f"{failure.NO_BROWSER}.", "No browser is installed."]
        assert summarise(SolveError("the browser went away"))[0] != none[0]

    def test_a_page_of_an_error_in_a_browser_reads_as_the_same_without_one(self):
        error = RenderError("#toc never appeared", status=404)
        error.url = "https://s.test/n"
        parts = summarise(error)
        assert parts[0] == "The site answered with an error (HTTP 404): https://s.test/n"
        assert parts[-1] == failure.status_note(404)

    def test_a_status_that_is_no_reason_is_left_out(self):
        assert "HTTP" not in summarise(RenderError("#toc never appeared", status=200))[0]

    def test_the_advice_is_left_to_the_caller(self):
        # What to do names the settings of an application. Whether one is left is a value.
        assert not hasattr(failure, "_REMEDY")
        assert not hasattr(failure, "_ADVICE")
        for layer in Layer:
            error = Blocked(layer, "x", "u", hint="Set the option")
            assert "Set the option" not in " ".join(summarise(error))

    def test_a_status_note_carries_no_inference_about_why(self):
        # That a 404 means a source's URLs moved is a guess only the consumer can make.
        assert failure.status_note(404) == "The page is not there."
        assert failure.status_note(418) is None

    def test_a_detail_is_not_repeated_when_the_error_folds_it_in(self):
        blocked = Blocked(Layer.IP_REPUTATION, "refused at L1", "https://s.test/")
        parts = failure.summarise(blocked)
        assert sum(1 for p in parts if "refused at L1" in p) <= 1

    def test_what_is_no_address_is_named_as_it_was_given(self):
        # The address of a page reads "the page" in the reason, and this is not one.
        assert summarise(NotAWebAddress("nonsense"))[1].endswith("not 'nonsense'.")


class TestWhatCouldStillHelp:
    """The stance of a layer was the advice: "a real browser clears this", to somebody whose
    browser had just been at the check until its time ran out."""

    @staticmethod
    def left(layer, **tried):
        return remedies(Exhausted(layer, "x", "u", **tried))

    @pytest.mark.parametrize("layer", [Layer.MANAGED_CHALLENGE, Layer.TURNSTILE])
    def test_a_check_asks_for_a_browser_until_one_was_tried(self, layer: Layer):
        assert self.left(layer) == (Remedy.BROWSER,)
        assert self.left(layer, browsed=True) == (Remedy.PERSON, Remedy.ADDRESS)
        assert self.left(layer, wants_person="hCaptcha") == (Remedy.PERSON, Remedy.ADDRESS)

    def test_a_check_for_everybody_is_no_matter_of_the_address(self):
        assert self.left(Layer.UNDER_ATTACK, browsed=True) == (Remedy.PERSON,)

    def test_a_score_is_of_the_browser_and_of_the_address(self):
        assert self.left(Layer.SUPER_BOT_FIGHT) == (Remedy.BROWSER, Remedy.ADDRESS)
        assert self.left(Layer.SUPER_BOT_FIGHT, browsed=True) == (Remedy.ADDRESS,)
        assert self.left(Layer.BOT_MANAGEMENT, browsed=True)[-1] is Remedy.SERVICE

    def test_the_rest_have_one_answer(self):
        assert self.left(Layer.IP_REPUTATION, browsed=True) == (Remedy.ADDRESS,)
        assert self.left(Layer.BEHAVIOURAL, browsed=True) == (Remedy.PAUSE,)
        assert self.left(Layer.ACCESS) == (Remedy.ACCOUNT,)
        assert self.left(Layer.WEB_BOT_AUTH) == (Remedy.SIGNATURE,)

    def test_a_limit_that_a_person_can_lift(self):
        assert self.left(Layer.BEHAVIOURAL, wants_person="Turnstile") == (
            Remedy.PAUSE,
            Remedy.PERSON,
        )

    def test_nothing_is_advised_where_nothing_helps(self):
        assert self.left(Layer.WORKERS) == ()
        for error in (Exhausted(None, "x", "u"), http(404), SolveError("x"), OSError()):
            assert remedies(error) == ()

    def test_a_browser_that_is_missing_is_what_is_missing(self):
        for error in (SolverUnavailable("none"), TierUnavailable("render", "none", "u")):
            assert remedies(error) == (Remedy.BROWSER,)

    def test_a_render_says_the_same_as_a_request(self):
        met = StillUp(layer=Layer.TURNSTILE).error("u", 5.0)
        assert met.met is not None and met.met.layer is Layer.TURNSTILE
