"""The client that sends a name of the caller's own, and when it is asked.

Found live. Over six rounds of 228 sites, a made-up name with nothing else was served at
4 of the 35 operators that had just challenged a browser profile, and at none of the 26
that had refused the profile with a plain 403. Asked first, the name was served by fewer
operators than the profile. So it is one request, made after a challenge and before a
browser, and never the first to a site that is not known.

The classes from ``TestWhatOnlyTheNameMet`` on were found by review of the first version,
with fakes and no live site: each is a case in which the answer to the name was acted on
as though the site had given it to the profile.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

import pytest
import requests

from scraper import ExitKind, ExitSpec, PlainTransport, Scraper, ScraperConfig
from scraper.diagnosis import Action, Diagnosis, claimed_identity, detoured, listed_word
from scraper.exceptions import ConfigError, Exhausted, TierUnavailable
from scraper.identity import Clearance, Identity
from scraper.layers import Layer
from scraper.planner import Capability, Context, Move, Planner, default_capabilities
from scraper.tiers import Call, NamedTier, Tier
from scraper.tiers.base import PAGE_ACCEPT

from .conftest import ANUBIS_BODY, CHALLENGE_BODY, FakeTransport, make_response
from .test_session import PAGE, URL, RecordingSolver, scraper_for

NAME = "shelf-sync/2.1"
NAMED = Capability(name="named", cost=20, sidesteps=frozenset({Layer.MANAGED_CHALLENGE}))
CHALLENGED = Diagnosis(Action.SOLVE, Layer.MANAGED_CHALLENGE, "challenge served with 403")
PAGE_2 = URL + "?p=2"


def planner(*, browser: bool = True, archive: bool = False) -> Planner:
    return Planner(default_capabilities(browser=browser, archive=archive) + [NAMED])


class TestWhenTheNameIsAsked:
    def test_a_challenged_profile_is_followed_by_the_name_not_the_browser(self):
        decision = planner().react(CHALLENGED, Context(tier="direct"))
        assert decision.move is Move.ESCALATE
        assert decision.tier == "named"

    def test_a_plain_refusal_goes_straight_past_it(self):
        # None of the 26 operators that refused the profile outright served the name.
        refused = Diagnosis(Action.ESCALATE, Layer.BOT_MANAGEMENT, "scored as automated")
        decision = Planner(default_capabilities(browser=True, managed=True) + [NAMED]).react(
            refused, Context(tier="direct")
        )
        assert decision.tier == "managed"

    def test_a_site_that_challenges_everybody_is_not_asked_twice(self):
        everyone = Diagnosis(Action.SOLVE, Layer.UNDER_ATTACK, "every visitor is being challenged")
        assert planner().react(everyone, Context(tier="direct")).tier == "clearance"

    def test_it_is_asked_once_for_one_address(self):
        decision = planner().react(CHALLENGED, Context(tier="direct", tried=frozenset({"named"})))
        assert decision.tier == "clearance"

    def test_without_a_browser_it_is_still_worth_the_request(self):
        decision = planner(browser=False).react(CHALLENGED, Context(tier="direct"))
        assert decision.tier == "named"

    def test_a_dearer_way_around_does_not_come_before_the_tier_that_passes(self):
        dear = Capability(name="dear", cost=500, sidesteps=frozenset({Layer.MANAGED_CHALLENGE}))
        chosen = Planner(default_capabilities(browser=True) + [dear])
        assert chosen.react(CHALLENGED, Context(tier="direct")).tier == "clearance"

    @pytest.mark.parametrize("browser", [False, True])
    def test_a_refusal_with_no_layer_does_not_lead_to_it(self, browser: bool):
        # It reaches no layer, so it is nobody's stronger tier. A caller's own check can
        # return such a refusal for a page that nothing challenged.
        unnamed = Diagnosis(Action.ESCALATE, None, "the caller's check said no")
        decision = planner(browser=browser).react(unnamed, Context(tier="direct"))
        assert decision.tier != "named"

    def test_nor_does_a_layer_that_the_exits_lend_to_every_tier(self):
        lent = frozenset({Layer.IP_REPUTATION})
        refused = Diagnosis(Action.ESCALATE, Layer.IP_REPUTATION, "the address is listed")
        decision = planner().react(refused, Context(tier="direct", exit_reach=lent))
        assert decision.tier != "named"

    def test_a_miss_at_the_archive_does_not_put_it_before_the_profile(self):
        # Memory says an earlier page was challenged. This one has not been asked for by
        # anything the challenge would test, so there is no challenge to go around yet.
        chosen = planner(archive=True)
        assert chosen.start(binding=Layer.MANAGED_CHALLENGE).name == "archive"
        miss = Diagnosis(Action.ESCALATE, Layer.MANAGED_CHALLENGE, "no capture on record")
        assert chosen.react(miss, Context(tier="archive")).tier == "clearance"
        # With no browser the profile is asked, and the name after its challenge.
        bare = planner(archive=True, browser=False)
        first = bare.react(miss, Context(tier="archive"))
        assert (first.move, first.tier) == (Move.ESCALATE, "direct")
        after = bare.react(CHALLENGED, Context(tier="direct", tried=frozenset({"archive"})))
        assert after.tier == "named"


class TestWhenTheNameIsRefusedToo:
    REFUSED = detoured(
        Diagnosis(Action.ESCALATE, Layer.BOT_FIGHT, "refused a client that is not a browser"),
        Layer.MANAGED_CHALLENGE,
        tier="named",
    )

    def test_the_browser_is_started_for_the_challenge(self):
        decision = planner().react(self.REFUSED, Context(tier="named", tried=frozenset({"direct"})))
        assert decision.move is Move.ESCALATE
        assert decision.tier == "clearance"
        assert decision.layer is Layer.MANAGED_CHALLENGE

    def test_with_no_browser_the_stop_names_what_is_missing(self):
        decision = planner(browser=False).react(
            self.REFUSED, Context(tier="named", tried=frozenset({"direct"}))
        )
        assert decision.move is Move.STOP
        assert "browser solver" in decision.reason
        # The profile is the strongest tier there is, and what the name was told is kept.
        assert "direct is the strongest" in decision.reason
        assert "refused a client that is not a browser" in decision.reason

    @pytest.mark.parametrize("browser", [False, True])
    def test_a_remembered_name_that_stopped_working_gives_the_profile_one_request(
        self, browser: bool
    ):
        # The site may have stopped challenging anybody since the name was remembered,
        # and a browser started first would never find that out.
        chosen = planner(browser=browser)
        first = chosen.react(self.REFUSED, Context(tier="named"))
        assert (first.move, first.tier) == (Move.ESCALATE, "direct")
        after = chosen.react(CHALLENGED, Context(tier="direct", tried=frozenset({"named"})))
        assert after.tier == ("clearance" if browser else "")


class TestWhereARetrievalStarts:
    def test_at_the_name_while_the_challenge_it_went_around_still_binds(self):
        start = planner().start(binding=Layer.MANAGED_CHALLENGE, preferred="named")
        assert start.name == "named"

    def test_at_the_profile_when_nothing_binds(self):
        assert planner().start(preferred="named").name == "direct"

    def test_at_the_tier_that_passes_when_another_layer_binds(self):
        start = planner().start(binding=Layer.TURNSTILE, preferred="named")
        assert start.name == "clearance"

    def test_never_at_the_name_on_what_memory_does_not_say(self):
        assert planner().start(binding=Layer.MANAGED_CHALLENGE).name == "clearance"


class TestReadingTheAnswerToTheName:
    """The first group is one request made after a challenge, the second a site held in memory."""

    def test_a_refusal_is_about_the_layer_it_was_sent_around(self):
        read = detoured(
            Diagnosis(Action.ESCALATE, Layer.WORKERS, "forbidden by the origin"),
            Layer.MANAGED_CHALLENGE,
            tier="named",
        )
        assert read.layer is Layer.MANAGED_CHALLENGE
        assert "forbidden by the origin" in read.detail

    @pytest.mark.parametrize("status", [400, 404, 406, 410, 418, 500])
    def test_a_page_said_to_be_missing_is_not_believed(self, status: int):
        # The page was challenged a moment ago, so it is there.
        read = detoured(Diagnosis(Action.ACCEPT), Layer.MANAGED_CHALLENGE, status=status)
        assert read.action is Action.ESCALATE

    def test_a_page_is_a_page(self):
        assert detoured(Diagnosis(Action.ACCEPT), Layer.MANAGED_CHALLENGE, status=200).ok

    @pytest.mark.parametrize(
        "met",
        [
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited", retry_after=5.0),
            Diagnosis(Action.RETRY, None, "upstream error (HTTP 502)"),
            Diagnosis(Action.ROTATE, None, "exit unusable (ConnectionError)"),
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "Cloudflare error 1020"),
            Diagnosis(Action.REFUSE, Layer.WORKERS, "hotlink protection refused the request"),
            Diagnosis(Action.REFUSE, Layer.ACCESS, "authentication required (HTTP 401)"),
        ],
        ids=["throttle", "error", "dead-exit", "address", "hotlink", "sign-in"],
    )
    def test_whatever_only_the_name_met_leads_on_and_is_blamed_on_nothing(self, met: Diagnosis):
        read = detoured(met, Layer.MANAGED_CHALLENGE, tier="named")
        assert (read.action, read.layer) == (Action.ESCALATE, Layer.MANAGED_CHALLENGE)
        assert read.retry_after is None

    def test_a_fault_of_the_proxy_is_nobodys_refusal(self):
        ours = Diagnosis(Action.REFUSE, None, "the proxy rejected the credential (HTTP 407)")
        assert detoured(ours, Layer.MANAGED_CHALLENGE) is ours

    def test_a_script_redirect_is_followed(self):
        hop = Diagnosis(Action.FOLLOW, Layer.BROWSER_JS, "a redirect", location="/next")
        assert detoured(hop, Layer.MANAGED_CHALLENGE) is hop

    @pytest.mark.parametrize("status", [404, 406, 410])
    def test_on_a_site_held_in_memory_a_missing_page_is_missing(self, status: int):
        missing = Diagnosis(Action.ACCEPT, None, f"HTTP {status}")
        read = detoured(missing, Layer.MANAGED_CHALLENGE, status=status, challenged=False)
        assert read is missing

    @pytest.mark.parametrize(
        "met",
        [
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited", retry_after=5.0),
            Diagnosis(Action.RETRY, None, "upstream error (HTTP 502)"),
            Diagnosis(Action.ROTATE, None, "exit unusable (ConnectionError)"),
            Diagnosis(Action.REFUSE, Layer.ACCESS, "authentication required (HTTP 401)"),
        ],
        ids=["throttle", "error", "dead-exit", "sign-in"],
    )
    def test_and_its_troubles_are_its_own(self, met: Diagnosis):
        # It is the client in use there, as the profile is elsewhere.
        assert detoured(met, Layer.MANAGED_CHALLENGE, challenged=False) is met

    @pytest.mark.parametrize(
        "met",
        [
            Diagnosis(Action.ESCALATE, Layer.BOT_FIGHT, "refused a client that is not a browser"),
            CHALLENGED,
            Diagnosis(Action.REFUSE, Layer.WORKERS, "hotlink protection refused the request"),
        ],
        ids=["refused", "challenged", "hotlink"],
    )
    def test_but_a_refusal_there_closes_the_detour(self, met: Diagnosis):
        read = detoured(met, Layer.MANAGED_CHALLENGE, challenged=False)
        assert (read.action, read.layer) == (Action.ESCALATE, Layer.MANAGED_CHALLENGE)


class TestWhatTheNamedClientSends:
    def call(self, **overrides: Any) -> Call:
        fields: Dict[str, Any] = {
            "method": "GET",
            "url": URL,
            "identity": Identity(impersonate="chrome", user_agent="Mozilla/5.0 Chrome/140.0.0.0"),
            "headers": {
                "Accept": "text/html",
                "sec-fetch-site": "none",
                "Sec-CH-UA": '"Chromium";v="140"',
                "upgrade-insecure-requests": "1",
                "user-agent": "Mozilla/5.0 Firefox/160.0",
                "x-token": "kept",
            },
        }
        fields.update(overrides)
        return Call(**fields)

    def sent(self, call: Call) -> Dict[str, Any]:
        transport = FakeTransport()
        NamedTier(NAME, transport).send(call)
        return transport.calls[0][2]

    def test_the_name_is_the_whole_user_agent(self):
        assert self.sent(self.call())["headers"]["user-agent"] == NAME

    def test_nothing_that_only_a_browser_sends(self):
        headers = self.sent(self.call())["headers"]
        assert set(headers) == {"accept", "user-agent", "x-token"}

    def test_nor_the_accept_that_the_scraper_words_as_a_browser_does(self):
        # `get_soup` adds it. What was measured sent the library's own `*/*`.
        headers = self.sent(self.call(headers={"accept": PAGE_ACCEPT}))["headers"]
        assert set(headers) == {"user-agent"}

    def test_a_clearance_is_never_carried(self):
        # It belongs to the browser that earned it, and this is not that browser.
        identity = Identity(impersonate="chrome")
        earned = Clearance(
            origin="https://example.com",
            cookies={"cf_clearance": "abc"},
            identity_token=identity.token(),
        )
        assert "cookies" not in self.sent(self.call(identity=identity, clearance=earned))

    @pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
    def test_only_a_page_is_asked_for_this_way(self, method: str):
        # A form sent a second time by another client gives the site the caller's body
        # twice, and from two visitors.
        transport = FakeTransport()
        with pytest.raises(TierUnavailable):
            NamedTier(NAME, transport).send(self.call(method=method))
        assert transport.calls == []

    def test_a_head_is_a_page_too(self):
        transport = FakeTransport()
        NamedTier(NAME, transport).send(self.call(method="HEAD"))
        assert len(transport.calls) == 1

    def test_it_goes_around_the_challenge_and_reaches_nothing(self):
        seen = NamedTier(NAME, FakeTransport()).capability()
        assert seen.reach == frozenset()
        assert seen.avoids(Layer.MANAGED_CHALLENGE)
        assert not seen.avoids(Layer.UNDER_ATTACK)

    def test_no_tier_goes_around_a_secret(self):
        class Boastful(Tier):
            name = "boastful"
            sidesteps = frozenset({Layer.ACCESS})

        with pytest.raises(ConfigError):
            Boastful().capability()


class TestTheNameItself:
    def test_there_is_none_unless_one_is_given(self):
        assert ScraperConfig(remember=False).app_name == ""

    @pytest.mark.parametrize(
        "name",
        [
            "Mozilla/5.0 (compatible; shelf-sync/2.1)",
            "shelf-sync/2.1 (compatible; Mozilla/5.0)",
            "x Mozilla/5.0",
            "mozilla",
        ],
    )
    def test_a_name_with_mozilla_in_it_is_refused_wherever_the_word_stands(self, name: str):
        # Anubis challenges a name for that word alone, which is the check this name is
        # sent to go around.
        with pytest.raises(ValueError, match="Mozilla"):
            ScraperConfig(app_name=name)

    @pytest.mark.parametrize(
        "name",
        [
            "Chrome/140.0.0.0 Safari/537.36",
            "shelf AppleWebKit/537.36 (KHTML, like Gecko)",
            "Opera/9.80 (Windows NT 6.1) Presto/2.12",
            "Googlebot/2.1 (+http://www.google.com/bot.html)",
            "bingbot/2.0",
        ],
    )
    def test_so_is_a_name_that_is_somebody_elses(self, name: str):
        with pytest.raises(ValueError, match="name of your own"):
            ScraperConfig(app_name=name)

    @pytest.mark.parametrize(
        "name", ["chrome-extension-sync/1.0", "edge-reader/2", "knowledge/1.0", "safari-notes"]
    )
    def test_a_name_that_only_resembles_one_is_not(self, name: str):
        assert claimed_identity(name) == ""
        assert ScraperConfig(app_name=name).app_name == name

    @pytest.mark.parametrize("name", ["shelf\r\nsync", "shelf\u2014sync", "shelf\tsync"])
    def test_a_name_that_is_not_plain_text_is_refused(self, name: str):
        with pytest.raises(ValueError):
            ScraperConfig(app_name=name)

    def test_a_name_too_long_for_a_header_is_refused(self):
        with pytest.raises(ValueError, match="characters long"):
            ScraperConfig(app_name="a" * 5000)

    def test_a_name_that_is_not_text_is_refused_as_one(self):
        with pytest.raises(ValueError, match="must be text"):
            ScraperConfig(app_name=21)  # type: ignore[arg-type]

    def test_a_name_assigned_after_the_configuration_was_built_is_checked_as_well(self):
        config = ScraperConfig(named_transport=FakeTransport(), remember=False)
        config.app_name = "Mozilla/5.0 (X11; Linux x86_64)"
        with pytest.raises(ValueError, match="Mozilla"):
            Scraper(origin="https://example.com", config=config)

    def test_a_word_sites_challenge_by_itself_is_warned_about(self, caplog):
        with caplog.at_level(logging.WARNING, logger="scraper.config"):
            ScraperConfig(app_name="shelf-crawler/2.1")
        assert "crawler" in caplog.text

    def test_an_ordinary_name_is_not(self, caplog):
        with caplog.at_level(logging.WARNING, logger="scraper.config"):
            assert ScraperConfig(app_name=f" {NAME} ").app_name == NAME
        assert caplog.text == ""

    @pytest.mark.parametrize(
        "name, word",
        [
            ("my-crawler/1.0", "crawler"),
            ("PycURL/7.45", "curl/"),
            ("curl/8.17.0", "curl/"),
            ("curl", "curl"),
            ("GPTBot/1.3", "gptbot"),
            ("node", "node"),
            ("node-fetch/1.0", "node-fetch"),
            ("Java-http-client/21.0.5", "java-http-client/"),
        ],
    )
    def test_the_texts_are_found_where_they_were_challenged(self, name: str, word: str):
        assert listed_word(name) == word

    @pytest.mark.parametrize(
        "name",
        [
            "my-app/1.0",
            "my-curl-app/1.0",
            "curl_cffi/0.17.1",
            "nodepad/1.0",
            "x Java-http-client/21",
        ],
    )
    def test_and_not_where_they_were_served(self, name: str):
        # Found live: `my-curl-app/1.0` and `curl_cffi/0.17.1` were served on the test site
        # every time, while `curl` alone and `curl/` anywhere were challenged.
        assert listed_word(name) == ""


@pytest.fixture
def plain() -> FakeTransport:
    """The named client's own transport."""
    return FakeTransport([make_response(body=PAGE, url=URL)])


def named_scraper(profile: FakeTransport, plain: FakeTransport, **overrides: Any) -> Scraper:
    return scraper_for(profile, app_name=NAME, named_transport=plain, **overrides)


def challenged(count: int = 1) -> List[Any]:
    return [make_response(403, CHALLENGE_BODY, url=URL) for _ in range(count)]


def until_cleared(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
    """What the profile meets on a site that lets a browser through its check."""
    if "cf_clearance" in str(kwargs.get("cookies")):
        return make_response(body=PAGE, url=url)
    return make_response(403, CHALLENGE_BODY, url=url)


def remembered_under_the_name(scraper: Scraper) -> None:
    scraper.memory.record_failure(URL, Layer.MANAGED_CHALLENGE)
    scraper.memory.record_success(URL, tier="named")


class TestInTheLoop:
    def test_with_no_name_there_is_no_such_request(self, plain: FakeTransport):
        profile = FakeTransport(challenged())
        with scraper_for(profile, named_transport=plain) as scraper:
            with pytest.raises(Exhausted):
                scraper.get(URL)
        assert plain.calls == []

    def test_the_profile_is_asked_first_and_alone_when_it_is_served(self, plain: FakeTransport):
        profile = FakeTransport([make_response(body=PAGE, url=URL)])
        with named_scraper(profile, plain) as scraper:
            scraper.get(URL)
            assert scraper.knows(URL).tier == "direct"
        assert plain.calls == []

    def test_a_challenge_is_answered_with_one_request_under_the_name(self, plain: FakeTransport):
        solver = RecordingSolver()
        with named_scraper(FakeTransport(challenged()), plain, browser=solver) as scraper:
            assert "Chapter One" in scraper.get(URL).text
            assert scraper.knows(URL).tier == "named"
        assert solver.calls == []
        assert len(plain.calls) == 1

    def test_an_anubis_page_is_such_a_challenge(self, plain: FakeTransport):
        # Its default rule challenges a name that contains "Mozilla" and no other.
        profile = FakeTransport([make_response(200, ANUBIS_BODY, url=URL)])
        with named_scraper(profile, plain) as scraper:
            assert "Chapter One" in scraper.get(URL).text

    def test_that_request_says_nothing_but_the_name(self, plain: FakeTransport):
        with named_scraper(FakeTransport(challenged()), plain) as scraper:
            scraper.headers["x-own"] = "1"
            scraper.get_soup(URL)
        assert plain.headers_of(0) == {"user-agent": NAME, "x-own": "1"}

    def test_the_site_is_asked_under_the_name_from_then_on(self, plain: FakeTransport):
        profile = FakeTransport(challenged())
        with named_scraper(profile, plain) as scraper:
            scraper.get(URL)
            scraper.get(PAGE_2)
        assert len(profile.calls) == 1
        assert len(plain.calls) == 2

    def test_a_refused_name_is_followed_by_the_browser(self, plain: FakeTransport):
        plain.replies = [make_response(403, "no", url=URL, headers={"cf-ray": "1"})]
        profile = FakeTransport(challenged() + [make_response(body=PAGE, url=URL)])
        solver = RecordingSolver()
        with named_scraper(profile, plain, browser=solver) as scraper:
            assert scraper.get(URL).status_code == 200
            known = scraper.knows(URL)
        assert len(solver.calls) == 1
        # What the site asks for is the challenge. The refusal of the name says nothing
        # about a browser, and kept as the binding layer it would send the next run back
        # to the profile to be challenged again.
        assert known.binding is Layer.MANAGED_CHALLENGE
        assert known.tier == "clearance"

    def test_a_page_the_name_is_told_is_missing_is_asked_for_again(self, plain: FakeTransport):
        plain.replies = [make_response(404, "gone", url=URL)]
        profile = FakeTransport(challenged() + [make_response(body=PAGE, url=URL)])
        solver = RecordingSolver()
        with named_scraper(profile, plain, browser=solver) as scraper:
            assert scraper.get(URL).status_code == 200
        assert len(solver.calls) == 1

    def test_with_no_browser_the_error_still_says_a_browser_is_needed(self, plain: FakeTransport):
        plain.replies = [make_response(403, "no", url=URL)]
        with named_scraper(FakeTransport(challenged()), plain) as scraper:
            with pytest.raises(Exhausted, match="browser solver") as caught:
                scraper.get(URL)
        assert caught.value.layer is Layer.MANAGED_CHALLENGE
        assert "named was not served either" in str(caught.value)

    def test_a_cookie_of_the_callers_goes_with_either_client(self, plain: FakeTransport):
        profile = FakeTransport()
        with named_scraper(profile, plain) as scraper:
            scraper.set_cookie("session", "mine", domain="example.com")
        assert profile.cookies.get("session") == "mine"
        assert plain.cookies.get("session") == "mine"

    def test_but_a_clearance_of_the_callers_stays_with_the_profile(self, plain: FakeTransport):
        # Such as the `cf_clearance` out of somebody's developer tools. Under a name that
        # claims no browser it is a pass presented by another client than earned it.
        profile = FakeTransport()
        with named_scraper(profile, plain) as scraper:
            scraper.set_cookie("cf_clearance", "theirs", domain="example.com")
        assert profile.cookies.get("cf_clearance") == "theirs"
        assert plain.cookies.get("cf_clearance") is None

    def test_the_ladder_shows_where_it_stands(self, plain: FakeTransport):
        with named_scraper(FakeTransport(), plain, browser=RecordingSolver()) as scraper:
            assert "direct(10) named(20) clearance(100)" in scraper.explain(URL)


ANSWERS: Dict[str, Any] = {
    "429": lambda url: make_response(429, "slow", url=url, headers={"retry-after": "30"}),
    "502": lambda url: make_response(502, "bad gateway", url=url),
    "410": lambda url: make_response(410, "gone", url=url),
    "401": lambda url: make_response(401, "sign in", url=url),
    "error-1020": lambda url: make_response(
        403, '<span class="cf-error-code">1020</span>', url=url, headers={"cf-ray": "1"}
    ),
    "error-1011": lambda url: make_response(
        403, '<span class="cf-error-code">1011</span>', url=url, headers={"cf-ray": "1"}
    ),
    "reset": requests.ConnectionError("reset by peer"),
    "timeout": requests.Timeout("timed out"),
}


def answering(answer: Any) -> Any:
    def handler(method: str, url: str, kwargs: Dict[str, Any]) -> requests.Response:
        if isinstance(answer, BaseException):
            raise answer
        return answer(url)

    return handler


class TestWhatOnlyTheNameMet:
    """Whatever the name is told after a challenge, it was one request and the browser is next.

    Before, only a 403, a challenge, a 404 and a 406 led on. A throttle kept the retrieval
    on the name until the attempts ran out, and so did a dropped connection.
    """

    @pytest.mark.parametrize("answer", list(ANSWERS))
    def test_the_browser_is_asked_next_and_the_name_only_once(self, answer: str):
        plain = FakeTransport(handler=answering(ANSWERS[answer]))
        solver = RecordingSolver()
        with named_scraper(FakeTransport(handler=until_cleared), plain, browser=solver) as scraper:
            assert scraper.get(URL).status_code == 200
            known = scraper.knows(URL)
        assert len(plain.calls) == 1
        assert len(solver.calls) == 1
        # Nothing the name met is the site's layer, and its throttle is not the site's pace.
        assert known.binding is Layer.MANAGED_CHALLENGE
        assert known.interval == 0.0

    @pytest.mark.parametrize("answer", ["reset", "error-1020"])
    def test_no_address_is_blamed_for_it(self, answer: str):
        # A site that drops a connection it takes for Python's looked like a dead exit, and
        # two residential exits were retired for every site before a browser was tried.
        exits = [
            ExitSpec(url=f"http://{label}.test:1", kind=ExitKind.RESIDENTIAL, label=label)
            for label in ("a", "b", "c")
        ]
        plain = FakeTransport(handler=answering(ANSWERS[answer]))
        profile = FakeTransport(handler=until_cleared)
        with named_scraper(profile, plain, browser=RecordingSolver(), exits=exits) as scraper:
            assert scraper.get(URL).status_code == 200
            pool = scraper.exits.status()
        assert len(plain.calls) == 1
        assert plain.proxies_of(0) == profile.proxies_of(0)
        assert not any(exit_.retired or exit_.refused_by for exit_ in pool)

    def test_it_takes_no_attempt_from_a_retrieval_that_needed_them_all(self):
        # Two attempts are enough for a challenge and its solve. With the request under
        # the name counted as one, setting a name made the same retrieval give up.
        plain = FakeTransport([make_response(403, "no", url=URL)])
        profile = FakeTransport(handler=until_cleared)
        with named_scraper(profile, plain, browser=RecordingSolver(), max_attempts=2) as scraper:
            assert scraper.get(URL).status_code == 200

    def test_a_form_is_not_sent_again_under_the_name(self, plain: FakeTransport):
        solver = RecordingSolver()
        with named_scraper(FakeTransport(handler=until_cleared), plain, browser=solver) as scraper:
            assert scraper.post(URL, data={"user": "me"}).status_code == 200
        assert plain.calls == []
        assert len(solver.calls) == 1

    def test_a_page_served_after_another_makers_check_is_filed_under_the_name(
        self, plain: FakeTransport
    ):
        # StackProtect lets an address in once a browser has passed. Here none had, and the
        # page was still filed as the profile's with nothing binding, so every later page
        # began with a challenged request.
        body = '<script id="sp_challenge_script" src="/.stackprotect/1/script"></script>'
        check = make_response(401, body, url=URL, headers={"x-stackprotect-id": "1"})
        with named_scraper(FakeTransport([check]), plain) as scraper:
            assert scraper.get(URL).status_code == 200
            known = scraper.knows(URL)
        assert (known.tier, known.binding) == ("named", Layer.MANAGED_CHALLENGE)


class TestOnASiteHeldInMemory:
    """A retrieval that begins at the name saw no challenge itself. The name is the client in use."""

    def test_a_missing_page_is_missing_and_starts_no_browser(self):
        plain = FakeTransport([make_response(404, "not found", url=PAGE_2)])
        profile = FakeTransport(challenged())
        solver = RecordingSolver()
        with named_scraper(profile, plain, browser=solver) as scraper:
            remembered_under_the_name(scraper)
            assert scraper.get(PAGE_2).status_code == 404
        assert len(plain.calls) == 1
        assert profile.calls == [] and solver.calls == []

    def test_a_throttle_is_waited_out_under_the_name(self):
        slow = make_response(429, "slow", url=PAGE_2, headers={"retry-after": "0"})
        plain = FakeTransport([slow, make_response(body=PAGE, url=PAGE_2)])
        profile = FakeTransport(challenged())
        with named_scraper(profile, plain) as scraper:
            remembered_under_the_name(scraper)
            assert scraper.get(PAGE_2).status_code == 200
        assert len(plain.calls) == 2
        assert profile.calls == []

    @pytest.mark.parametrize("browser", [False, True])
    def test_a_refusal_gives_the_profile_one_request_before_any_browser(self, browser: bool):
        # With a browser configured it was started first, for a site that had stopped
        # challenging, and the site was then remembered as one that needs a browser.
        plain = FakeTransport([make_response(403, "no", url=PAGE_2)])
        profile = FakeTransport([make_response(body=PAGE, url=PAGE_2)])
        solver = RecordingSolver()
        over: Dict[str, Any] = {"browser": solver} if browser else {}
        with named_scraper(profile, plain, **over) as scraper:
            remembered_under_the_name(scraper)
            assert scraper.get(PAGE_2).status_code == 200
            known = scraper.knows(URL)
        assert (len(plain.calls), len(profile.calls), len(solver.calls)) == (1, 1, 0)
        # The site has stopped challenging pages, so the next one starts at the profile.
        assert (known.tier, known.binding) == ("direct", None)

    def test_where_the_profile_is_challenged_too_the_browser_comes_last(self):
        plain = FakeTransport([make_response(403, "no", url=PAGE_2)])
        profile = FakeTransport(handler=until_cleared)
        solver = RecordingSolver()
        with named_scraper(profile, plain, browser=solver) as scraper:
            remembered_under_the_name(scraper)
            assert scraper.get(PAGE_2).status_code == 200
            assert scraper.knows(URL).tier == "clearance"
        assert (len(plain.calls), len(solver.calls)) == (1, 1)

    def test_a_file_the_profile_is_served_says_nothing_about_the_pages(self):
        # A cover that the name is refused for want of a referrer. Filed as the profile's
        # success with the challenge still binding, the next page began at a browser.
        cover = URL + "/cover.png"
        plain = FakeTransport([make_response(403, "no", url=cover)])
        profile = FakeTransport([make_response(body="png", url=cover)])
        solver = RecordingSolver()
        with named_scraper(profile, plain, browser=solver) as scraper:
            remembered_under_the_name(scraper)
            assert scraper.get(cover, navigation=False).status_code == 200
            known = scraper.knows(URL)
        assert solver.calls == []
        assert (known.tier, known.binding) == ("named", Layer.MANAGED_CHALLENGE)

    def test_a_form_goes_by_the_profile_and_leaves_memory_alone(self, plain: FakeTransport):
        profile = FakeTransport([make_response(body=PAGE, url=URL)])
        with named_scraper(profile, plain) as scraper:
            remembered_under_the_name(scraper)
            assert scraper.post(URL, data={"q": "x"}).status_code == 200
            known = scraper.knows(URL)
        assert plain.calls == [] and len(profile.calls) == 1
        assert (known.tier, known.binding) == ("named", Layer.MANAGED_CHALLENGE)

    def test_a_form_that_fails_is_not_said_to_have_been_refused_under_the_name(self):
        """Found live: the error for a challenged form said "named was not served either",
        of a client that had sent nothing."""
        plain = FakeTransport()
        with named_scraper(FakeTransport(challenged()), plain) as scraper:
            remembered_under_the_name(scraper)
            with pytest.raises(Exhausted) as caught:
                scraper.post(URL, data={"q": "x"})
        assert plain.calls == []
        assert "named was not asked (only a GET or a HEAD" in str(caught.value)
        assert "not served" not in str(caught.value)

    def test_a_remembered_name_that_is_turned_away_is_not_an_either(self):
        """Found live: under a setting that challenges everybody the error began with
        "named was not served either", before anything else had been asked."""
        plain = FakeTransport(challenged())
        with named_scraper(FakeTransport(challenged()), plain) as scraper:
            remembered_under_the_name(scraper)
            with pytest.raises(Exhausted) as caught:
                scraper.get(URL)
        assert "named is no longer served" in str(caught.value)
        assert "either" not in str(caught.value)


class TestBuilding:
    def test_the_named_client_is_the_one_that_was_handed_in(self):
        profile, plain = FakeTransport(), FakeTransport()
        config = ScraperConfig(
            transport=profile, named_transport=plain, app_name=NAME, remember=False
        )
        with Scraper(origin="https://example.com", config=config) as scraper:
            named = scraper._tiers["named"]
            assert isinstance(named, NamedTier)
            assert named.transport is plain

    def test_none_is_built_behind_a_transport_that_was_injected(self, caplog):
        # One built here reached the network past a transport handed in to replay or to
        # test, as soon as a challenge was read.
        config = ScraperConfig(transport=FakeTransport(), app_name=NAME, remember=False)
        with caplog.at_level(logging.WARNING, logger="scraper.session"):
            with Scraper(origin="https://example.com", config=config) as scraper:
                assert "named" not in scraper._tiers
                assert "named" not in scraper.explain(URL)
        assert "named_transport" in caplog.text

    def test_the_one_that_is_built_takes_the_limits_and_leaves_as_the_profile_does(self):
        config = ScraperConfig(
            app_name=NAME, remember=False, public_only=True, max_response_bytes=4096
        )
        with Scraper(origin="https://example.com", config=config) as scraper:
            named = scraper._tiers["named"]
            assert isinstance(named, NamedTier)
            built = named.transport
            assert isinstance(built, PlainTransport)
            assert built is not scraper.transport
            assert (built.public_only, built.max_response_bytes) == (True, 4096)
            # Not by a proxy from the settings of the operating system, which the
            # impersonating client never reads.
            assert built._session.trust_env is False
