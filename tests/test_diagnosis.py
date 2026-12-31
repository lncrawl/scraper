"""Reading a response correctly, which is the input to every other decision."""

from __future__ import annotations

import datetime as dt
import time
from email.utils import formatdate
from typing import Dict

import pytest

from scraper.diagnosis import (
    Action,
    Diagnosis,
    diagnose,
    diagnose_transport,
    edge,
    is_challenge,
    is_interstitial,
    is_still_challenged,
    redirect_circle,
    script_gate,
    unserved,
)
from scraper.layers import Layer, Trait

from .conftest import (
    ANUBIS_BODY,
    BLOCK_BODY,
    CHALLENGE_BODY,
    PERSON_CHECKS,
    STACKPROTECT_BODY,
    TURNSTILE_BODY,
    VISIT_BLOCKER_BODY,
)


def test_a_normal_page_is_content():
    result = diagnose(status=200, body="<html><h1>Hello</h1></html>")
    assert result.ok
    assert result.action is Action.ACCEPT
    assert result.layer is None


def test_a_success_code_with_no_body_to_read_is_still_content():
    # A 204 or a 201 goes through none of the challenge checks — there is nothing to
    # inspect — and must fall through to accepted rather than to an attribution.
    for status in (201, 204):
        result = diagnose(status=status, body="")
        assert result.ok
        assert result.layer is None


class TestChallengeWithASuccessStatus:
    """The trap worth a class of its own.

    An interstitial is a normal page with a normal status. Parsed as content it is a
    scrape that reports success and collects nothing, and nothing else in the stack
    will notice.
    """

    def test_a_challenge_body_behind_a_200(self):
        result = diagnose(status=200, body=CHALLENGE_BODY)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE

    def test_the_mitigation_header_alone_is_enough(self):
        result = diagnose(status=200, headers={"cf-mitigated": "challenge"}, body="")
        assert result.action is Action.SOLVE

    def test_turnstile_is_told_apart(self):
        # Different clock, different solver options, so it is worth distinguishing.
        result = diagnose(status=200, body=TURNSTILE_BODY)
        assert result.layer is Layer.TURNSTILE

    def test_a_challenge_can_also_arrive_with_403(self):
        result = diagnose(status=403, body=CHALLENGE_BODY)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE

    def test_the_injected_detections_script_is_not_a_challenge(self):
        """Found live, and the most expensive false positive available.

        Cloudflare injects a JavaScript-Detections script into ordinary successful
        pages. Treating its path as a challenge marker reported content as a challenge
        on 9 of 10 real pages sampled — so the caller pays for a browser launch it does
        not need, or abandons a page it already has.
        """
        served = (
            "<!doctype html><html><head><title>Chapter 12</title>"
            '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
            "</head><body><h1>Chapter 12</h1><p>Real content.</p></body></html>"
        )
        assert diagnose(status=200, body=served).ok

    def test_the_orchestrate_path_still_is_a_challenge(self):
        # The `/h/` sub-path belongs to an actual interstitial.
        interstitial = (
            "<!doctype html><html><body><script>"
            '"/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=abc"'
            "</script></body></html>"
        )
        assert diagnose(status=200, body=interstitial).action is Action.SOLVE

    def test_the_interstitials_own_wording_in_the_prose_is_not_a_challenge(self):
        """Found live, and it cost a chapter every time it happened.

        `Just a moment...` is the interstitial's title, but it is also ordinary English.
        Matched anywhere in the body, a chapter whose narration ran "wait just a moment
        longer" was diagnosed as a challenge behind a 200 — so the retrieval re-solved
        and re-fetched the page it already had until the attempt budget ran out. Five
        browser launches, chapter dropped, and the rest of the book fine, which is what
        made it read as an intermittent browser fault rather than a detection bug.
        """
        page = (
            "<!doctype html><html><head><title>Chapter 96 - A Novel</title></head><body>"
            '<p>"Wait just a moment longer," she said.</p>' + "<p>Prose.</p>" * 4000
        )
        assert len(page) > 32 * 1024
        assert diagnose(status=200, body=page).ok
        assert not is_challenge(page)

    def test_the_wording_in_a_titles_is_not_enough_on_a_page_of_content(self):
        # A novel site puts the chapter title in <title>, so a chapter actually called
        # "Just a Moment" would match on the title alone. An interstitial is a document
        # with no page on it; this is a page.
        page = (
            "<!doctype html><html><head><title>Chapter 96: Just a Moment</title></head>"
            "<body>" + "<p>Prose.</p>" * 4000
        )
        assert diagnose(status=200, body=page).ok

    def test_a_small_document_titled_like_the_interstitial_is_one(self):
        # The other direction: an interstitial variant carrying none of the machine
        # markers is still an interstitial, and missing it abandons a solvable page.
        interstitial = (
            "<!doctype html><html><head><title>Just a moment...</title></head>"
            "<body><div>Enable JavaScript and cookies to continue</div></body></html>"
        )
        assert diagnose(status=200, body=interstitial).action is Action.SOLVE
        assert is_challenge(interstitial)


class TestAChallengePageWithTheSitesOwnLook:
    """Found live: a challenge page of 313 KB, with the script of the check in its last 4 KB.

    The site had put its fonts and pictures into Cloudflare's page. A browser has no header that
    names the page, so it was read as the site's own refusal: the solve stopped after 13 seconds,
    and the box the page asked the visitor to tick was never looked for.
    """

    LONG = (
        "<!doctype html><html><head><title>Entering...</title><style>@font-face{src:url(data:"
        + "A" * 300_000
        + ")}</style></head><body><p>Checking that you are human...</p>"
        "<script>window._cf_chl_opt={cvId:'3'}</script>"
        '<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=a1"></script>'
        "</body></html>"
    )

    def test_it_is_a_challenge_without_the_header(self):
        result = diagnose(status=403, body=self.LONG)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE

    def test_a_browser_on_it_is_not_done(self):
        assert is_challenge(self.LONG)
        assert is_still_challenged(self.LONG)
        assert is_interstitial(self.LONG)

    def test_a_long_page_that_was_served_is_still_the_page(self):
        # Cloudflare adds a script of its own to the end of pages it has let through.
        served = (
            "<html><head><title>Chapter 12</title></head><body>"
            + "<p>The story goes on.</p>" * 6000
            + '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></body></html>'
        )
        assert diagnose(status=200, body=served).ok
        assert not is_challenge(served)
        assert not is_still_challenged(served)
        assert not is_interstitial(served)

    def test_words_at_the_end_of_a_long_page_are_not_read(self):
        # Only the exact marks of a challenge are looked for there, and no ordinary words.
        served = (
            "<html><head><title>Chapter 12</title></head><body>"
            + "<p>The story goes on.</p>" * 6000
            + "<p>Just a moment, she said. Access denied, error 1020.</p></body></html>"
        )
        assert diagnose(status=200, body=served).ok
        assert not is_still_challenged(served)


class TestAPageThatKeptTheAddressOfItsCheck:
    """Found live: the page that opened after a pressed box was read as the check.

    While Cloudflare's check runs, the address has ``?__cf_chl_tk=...`` on it. An advert on the
    page that came after took the address it was loaded from and put it into a link, encoded.
    That string is a mark of a challenge, so the solve waited on the open page until its time
    was up, and a render refused the page as a challenge. About one visit in three.
    """

    TOKEN = "__cf_chl_tk=CrXNrQOSH4KKFvfRCpUjQZVG5c2qZbqldmWR96veLn6Y"

    def served(self, link: str) -> str:
        return (
            "<html><head><title>A novel</title></head><body>"
            + "<p>The story goes on.</p>" * 400
            + f'<a href="{link}">An advert</a></body></html>'
        )

    @pytest.mark.parametrize(
        "link",
        [
            "https://ads.example/c?to=https%3A%2F%2Fsite.example%2Fnovel%2F1.html%3F"
            + TOKEN.replace("=", "%3D"),
            "https://ads.example/c?to=https%253A%252F%252Fsite.example%252F1.html%253F"
            + TOKEN.replace("=", "%253D"),
            "https://ads.example/c?a=1%26" + TOKEN.replace("=", "%3D"),
            "https://site.example/novel/1.html?" + TOKEN,
            "https://site.example/novel/1.html?page=2&amp;" + TOKEN,
            "https://site.example/novel/1.html?page=2&" + TOKEN,
            "https://site.example/novel/1.html?__cf_chl_rt_tk=abc",
            "https://site.example/novel/1.html?__CF_CHL_F_TK=abc",
        ],
    )
    def test_the_token_in_an_address_is_not_a_check(self, link):
        page = self.served(link)
        assert diagnose(status=200, body=page).ok
        assert not is_challenge(page)
        assert not is_still_challenged(page)
        assert not is_interstitial(page)

    def test_the_check_itself_has_the_token_and_is_still_a_check(self):
        check = (
            "<html><head><title>Just a moment...</title></head><body><script>"
            "window._cf_chl_opt={cUPMDTk:'/novel/1.html?" + self.TOKEN + "'}</script></body></html>"
        )
        assert diagnose(status=403, body=check).action is Action.SOLVE
        assert is_challenge(check)
        assert is_still_challenged(check)
        assert is_interstitial(check)

    def test_the_mark_anywhere_else_than_in_an_address_still_counts(self):
        page = self.served("https://site.example/") + "<script>window.__cf_chl_ctx = 1</script>"
        assert is_challenge(page)
        assert is_still_challenged(page)

    def test_a_long_page_with_the_token_at_its_end_is_still_the_page(self):
        page = (
            "<html><head><title>A novel</title></head><body>"
            + "<p>The story goes on.</p>" * 6000
            + f'<a href="https://ads.example/c?to=%3F{self.TOKEN.replace("=", "%3D")}">An advert</a></body></html>'
        )
        assert not is_still_challenged(page)
        assert diagnose(status=403, body=page).action is not Action.SOLVE


class TestAnubis:
    """Found live: three sites sent its check page with a 200, and it was read as content.

    Anubis runs on the site's own server, so there is no Cloudflare marker on the page.
    """

    # The page it refuses a visitor with: the same template, with no challenge in it. Saved
    # from a site running Anubis 1.27.0 and shortened.
    REFUSAL = (
        '<!doctype html><html lang="en"><head><title>Oh noes!</title>'
        '<script id="anubis_version" type="application/json">"v1.27.0"\n</script>'
        '<script id="anubis_challenge" type="application/json">null\n</script></head>'
        '<body id="top"><main><h1 id="title" class="centered-div">Oh noes!</h1>'
        '<img id="image" alt="Sad Anubis" src="/.within.website/x/cmd/anubis/static/img/'
        'reject.webp?cacheBuster=v1.27.0"><p>Access Denied: error code 8d404b6f750adefd.</p>'
        '<p><a href="/">Go home</a></p></main></body></html>'
    )

    def test_its_check_page_behind_a_200_is_a_challenge(self):
        result = diagnose(status=200, headers={"server": "nginx"}, body=ANUBIS_BODY)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE
        assert "Anubis" in result.detail

    def test_the_language_of_the_page_does_not_matter(self):
        # The title follows Accept-Language, so matching the English one would miss this.
        german = ANUBIS_BODY.replace(
            "Making sure you&#39;re not a bot!", "Dein Browser wird geprüft!"
        )
        assert german != ANUBIS_BODY
        assert diagnose(status=200, body=german).action is Action.SOLVE

    def test_a_browser_on_the_check_page_is_not_finished(self):
        # A solver asks these and not `diagnose`. Answered no, it stops on its first look,
        # before the page has done its work, and `render` returns the check as the page.
        assert is_challenge(ANUBIS_BODY)
        assert is_still_challenged(ANUBIS_BODY)
        assert is_interstitial(ANUBIS_BODY)

    def test_an_article_about_it_is_content(self):
        # Small, with the same title, and quoting the markup: everything but the element.
        article = (
            "<!doctype html><html><head><title>Making sure you&#39;re not a bot!</title></head>"
            '<body><p>Sites run <a href="https://github.com/TecharoHQ/anubis">Anubis</a> now. '
            "Its page loads /.within.website/x/cmd/anubis/static/js/main.mjs and has</p><pre>"
            "&lt;script id=&quot;anubis_challenge&quot; type=&quot;application/json&quot;&gt;{"
            '&lt;script id="anubis_challenge" type="application/json"&gt;{</pre></body></html>'
        )
        assert diagnose(status=200, body=article).ok
        assert not is_challenge(article)
        assert not is_still_challenged(article)
        assert edge({"server": "nginx"}, article) == "nginx"

    def test_its_refusal_is_not_a_challenge(self):
        # Nothing on that page to pass, so a browser would be started for nothing.
        assert not is_challenge(self.REFUSAL)
        result = diagnose(status=403, body=self.REFUSAL)
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.SUPER_BOT_FIGHT
        assert "Anubis" in result.detail

    def test_its_refusal_behind_a_200_is_not_content(self):
        """Found live: two sites turned away the name of Scrapy with a 200, and it was served.

        The verdict is the one for a 403. The page has the same meaning with either status.
        """
        headers = {"server": "cloudflare", "cf-ray": "abc123"}
        result = diagnose(status=200, headers=headers, body=self.REFUSAL)
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.SUPER_BOT_FIGHT
        assert "Anubis" in result.detail

    def test_the_language_of_the_refusal_does_not_matter(self):
        # As the same site sends it for `Accept-Language: de`.
        german = self.REFUSAL.replace("Oh noes!", "Oh nein!").replace(
            "Access Denied: error code", "Zugriff verweigert: Fehlercode"
        )
        assert "Oh noes!" not in german and "Access Denied" not in german
        assert diagnose(status=200, body=german).action is Action.ESCALATE

    def test_a_page_of_a_site_behind_it_is_content(self):
        # A client it lets in gets the site's own page, with nothing of Anubis but a cookie.
        # The words of the refusal are ordinary ones, so they decide nothing.
        page = (
            "<!doctype html><html><head><title>Oh noes!</title></head><body>"
            "<h1>Chapter 12: Oh noes!</h1><p>Access Denied: error code 8d404b6f, it said.</p>"
            "</body></html>"
        )
        headers = {"server": "nginx", "set-cookie": "techaro.lol-anubis-auth=x; Path=/"}
        assert diagnose(status=200, headers=headers, body=page).ok

    def test_it_is_named_when_another_edge_is_in_front(self):
        headers = {"server": "cloudflare", "cf-ray": "abc123", "x-amz-cf-id": "x"}
        assert edge(headers, ANUBIS_BODY) == "Anubis"


class TestStackProtect:
    """Found live, over a VPN: two sites sent its check page with a 401.

    Every 401 was a login, so the retrieval stopped at once and told the caller to get an
    account, for a page that a hidden browser opened in ten seconds.
    """

    HEADERS = {"server": "cloudflare", "cf-ray": "abc123", "x-stackprotect-id": "1"}

    def test_its_check_page_behind_a_401_is_a_challenge(self):
        result = diagnose(status=401, headers=self.HEADERS, body=STACKPROTECT_BODY)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE
        assert "StackProtect" in result.detail

    def test_the_page_is_enough_without_its_header(self):
        # A solver has the page and no headers.
        assert diagnose(status=401, body=STACKPROTECT_BODY).action is Action.SOLVE

    def test_the_title_does_not_matter(self):
        renamed = STACKPROTECT_BODY.replace("Security Verification", "Sicherheitsprüfung")
        assert renamed != STACKPROTECT_BODY
        assert diagnose(status=401, body=renamed).action is Action.SOLVE

    def test_a_browser_on_the_check_page_is_not_finished(self):
        # A solver asks these and not `diagnose`. Answered no, it closes after its first look,
        # while the check is still running.
        assert is_challenge(STACKPROTECT_BODY)
        assert is_still_challenged(STACKPROTECT_BODY)
        assert is_interstitial(STACKPROTECT_BODY)

    @pytest.mark.parametrize(
        "body",
        [
            "",
            "<html><title>Security Verification</title><form>Sign in</form></html>",
            # A login form can carry a captcha. On a 403 that is a challenge, and here it is not.
            '<form>Sign in<script src="https://www.google.com/recaptcha/api.js"></script></form>',
            "<p>Our host puts &lt;script id=&quot;sp_challenge_script&quot; into its check.</p>",
        ],
    )
    def test_a_401_without_it_is_still_a_login(self, body: str):
        result = diagnose(status=401, headers={"server": "cloudflare"}, body=body)
        assert result.action is Action.REFUSE
        assert result.layer is Layer.ACCESS

    def test_an_answer_without_a_page_is_told_by_the_header(self):
        # A HEAD has no page to read, and `ping` sends one.
        assert diagnose(status=401, headers=self.HEADERS).action is Action.SOLVE

    def test_its_refusal_is_not_a_challenge(self):
        # As a Tor exit gets it: the same header, a 403 and nothing in it to pass.
        result = diagnose(status=403, headers=self.HEADERS)
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.SUPER_BOT_FIGHT

    def test_a_pass_belongs_to_the_address(self):
        """The host lets the address in for 48 hours and sets no cookie that says so.

        The others give the visitor a cookie, and without it the next request is a stranger.
        """
        assert diagnose(status=401, body=STACKPROTECT_BODY).by_address
        assert not diagnose(status=200, body=ANUBIS_BODY).by_address
        assert not diagnose(status=403, body=CHALLENGE_BODY).by_address

    def test_it_is_named_when_cloudflare_is_in_front(self):
        assert edge(self.HEADERS, STACKPROTECT_BODY) == "StackProtect"
        assert edge({"server": "cloudflare", "cf-ray": "abc123"}, STACKPROTECT_BODY) == (
            "StackProtect"
        )


class TestVisitBlocker:
    """Found live, from one Tor exit of four: a site's own server sent a picture check with a 503.

    It was read as an outage, so the retrieval asked for the same page again until its attempts
    ran out, and no browser and no person was ever shown the check.
    """

    HEADERS = {"server": "nginx"}

    def test_its_check_page_behind_a_503_is_a_challenge_and_no_outage(self):
        result = diagnose(status=503, headers=self.HEADERS, body=VISIT_BLOCKER_BODY)
        assert result.action is Action.SOLVE
        assert "Visit Blocker" in result.detail

    def test_it_is_not_a_site_that_challenges_everybody(self):
        # Which is what a challenged 503 is read as otherwise. The other four addresses were
        # served, so another one is worth a try.
        assert diagnose(status=503, body=VISIT_BLOCKER_BODY).layer is Layer.MANAGED_CHALLENGE
        assert diagnose(status=503, body=CHALLENGE_BODY).layer is Layer.UNDER_ATTACK

    def test_the_weight_of_the_page_does_not_hide_it(self):
        # Longer than an interstitial is taken to be, so its title alone says nothing.
        assert len(VISIT_BLOCKER_BODY) > 32 * 1024
        assert is_challenge(VISIT_BLOCKER_BODY)
        assert is_still_challenged(VISIT_BLOCKER_BODY)
        assert is_interstitial(VISIT_BLOCKER_BODY)

    def test_an_article_about_it_is_content(self):
        page = "<p>The form has &lt;input name=&quot;vb_challenge&quot;&gt; in it.</p>"
        assert diagnose(status=200, body=page).ok


class TestACheckThatWantsAPerson:
    """A click can be given by a hidden browser and a picture cannot be picked by one.

    Told apart so that the time is spent on asking somebody, and not on waiting for a check
    that waits for them.
    """

    @pytest.mark.parametrize("name", PERSON_CHECKS)
    def test_the_product_is_named(self, name: str):
        result = diagnose(status=503 if name == "Visit Blocker" else 403, body=PERSON_CHECKS[name])
        assert result.action is Action.SOLVE
        assert result.wants_person == name

    @pytest.mark.parametrize(
        "status, body",
        [
            (403, CHALLENGE_BODY),
            (403, TURNSTILE_BODY),
            (200, ANUBIS_BODY),
            (401, STACKPROTECT_BODY),
        ],
    )
    def test_a_check_that_runs_by_itself_or_wants_a_click_is_not_one(self, status: int, body: str):
        assert diagnose(status=status, body=body).wants_person == ""

    def test_the_device_check_of_datadome_is_not_its_captcha(self):
        # The same host serves both, and this one asks the visitor for nothing.
        body = '<html><script src="https://ct.captcha-delivery.com/i.js"></script></html>'
        result = diagnose(status=403, body=body)
        assert result.action is Action.SOLVE and "DataDome" in result.detail
        assert result.wants_person == ""

    def test_a_captcha_in_a_form_of_a_page_that_was_served_is_not_one(self):
        assert diagnose(status=200, body=PERSON_CHECKS["reCAPTCHA"]).wants_person == ""
        assert diagnose(status=404, body=PERSON_CHECKS["reCAPTCHA"]).wants_person == ""

    def test_a_captcha_script_on_cloudflares_own_page_is_the_sites(self):
        # A site can put its own look into that page. What is asked for there is still a click.
        both = CHALLENGE_BODY.replace("</body>", PERSON_CHECKS["hCaptcha"] + "</body>")
        both += "<script>window._cf_chl_opt={cvId:'3'}</script>"
        result = diagnose(status=403, body=both)
        assert result.action is Action.SOLVE and result.wants_person == ""


class TestAJavaScriptOnlyRedirect:
    """Found by comparing 1.0 against 0.2.6 on the source corpus.

    19% of hosts answer a first request with a few hundred bytes of
    `window.location.replace('…?token=…')` — a 200, no challenge marker, no
    Cloudflare header. Both releases handed that to the caller as a successful
    retrieval, so a scraper reported success and collected an empty document. It is
    followable without a browser because the destination is emitted in plain text.
    """

    STUB = (
        "<html><head><title>Loading...</title></head><body>"
        "<script type='text/javascript'>window.location.replace("
        "'https://site.test/?ch=1&js=eyJhbGciOiJIUzI1NiJ9&sid=51db4bb8');"
        "</script></body></html>"
    )

    @pytest.mark.parametrize(
        "where", ["file:///etc/passwd", "FILE:///C:/x", "ftp://h/x", "javascript:1"]
    )
    def test_a_destination_off_the_web_is_not_followed(self, where: str):
        # Found with a page that pointed at a local file: it was read and handed back
        # as the site's own page.
        stub = self.STUB.replace(
            "https://site.test/?ch=1&js=eyJhbGciOiJIUzI1NiJ9&sid=51db4bb8", where
        )
        assert diagnose(status=200, body=stub, url="https://site.test/").action is Action.ACCEPT

    def test_a_relative_destination_is_still_followed(self):
        stub = self.STUB.replace(
            "https://site.test/?ch=1&js=eyJhbGciOiJIUzI1NiJ9&sid=51db4bb8", "/next?t=1"
        )
        assert diagnose(status=200, body=stub, url="https://site.test/").location == "/next?t=1"

    def test_the_stub_is_a_follow_not_content(self):
        result = diagnose(status=200, body=self.STUB, url="https://site.test/")
        assert result.action is Action.FOLLOW
        assert not result.ok
        assert result.location == ("https://site.test/?ch=1&js=eyJhbGciOiJIUzI1NiJ9&sid=51db4bb8")

    def test_the_token_keeps_its_case(self):
        # The destination carries a signed token. Reading it off the lowercased peek
        # every other marker uses would hand back a URL the server rejects.
        assert "eyJhbGciOiJIUzI1NiJ9" in diagnose(status=200, body=self.STUB).location

    def test_a_real_page_that_mentions_window_location_is_still_content(self):
        # The discriminator is that the stub is the *whole* document. Plenty of real
        # pages assign window.location somewhere in their scripts.
        page = (
            "<html><head><title>Chapter 12</title></head><body><h1>Chapter 12</h1>"
            + "<p>Real prose that a reader would read.</p>" * 40
            + "<script>if (x) window.location = '/next';</script></body></html>"
        )
        assert diagnose(status=200, body=page).ok

    def test_a_truncated_large_page_is_not_mistaken_for_a_stub(self):
        # `diagnose` may be handed a prefix. Without requiring the closing tag, the
        # first 4 KB of a big page with an early redirect script would look like a
        # stub, and the caller would be sent chasing a URL instead of given a page.
        prefix = "<html><head><script>window.location.replace('/x')</script>"
        assert diagnose(status=200, body=prefix).ok

    @pytest.mark.parametrize("status", [403, 429, 503])
    def test_the_stub_is_followed_behind_an_error_status(self, status: int):
        """Found live: novelbin.net sends this stub as a 429, and was backed off from."""
        assert diagnose(status=status, body=self.STUB).action is Action.FOLLOW

    def test_a_throttle_without_a_stub_is_still_a_throttle(self):
        assert diagnose(status=429, body="<html>slow down</html>").action is Action.BACKOFF

    def test_a_stub_wearing_a_challenge_marker_is_still_a_challenge(self):
        # Order matters: a challenge needs a browser, and treating it as a free hop
        # would loop on the interstitial instead of escalating.
        both = self.STUB.replace("Loading...", "Just a moment")
        assert diagnose(status=200, body=both).action is Action.SOLVE

    def test_a_destination_written_with_escapes_is_read_as_the_script_reads_it(self):
        """Found live: a destination of `"\\/\\/host\\/path\\u003Fa\\u003Db"` was joined on as a path.

        Three times over, each one longer, until the redirects ran out.
        """
        stub = self.STUB.replace(
            "'https://site.test/?ch=1&js=eyJhbGciOiJIUzI1NiJ9&sid=51db4bb8'",
            r'"\/\/site.test\/search\/go.php\u003Ff\u003Dabc\x26v\u003D1"',
        )
        result = diagnose(status=200, body=stub, url="https://site.test/")
        assert result.action is Action.FOLLOW
        assert result.location == "//site.test/search/go.php?f=abc&v=1"

    @pytest.mark.parametrize("where", [r"\x66ile:///etc/passwd", r"\u0066ile:\/\/\/etc\/passwd"])
    def test_an_escape_does_not_carry_a_destination_off_the_web(self, where: str):
        stub = self.STUB.replace(
            "https://site.test/?ch=1&js=eyJhbGciOiJIUzI1NiJ9&sid=51db4bb8", where
        )
        assert diagnose(status=200, body=stub, url="https://site.test/").action is Action.ACCEPT

    def test_an_escape_that_writes_a_line_break_is_no_destination(self):
        stub = self.STUB.replace(
            "https://site.test/?ch=1&js=eyJhbGciOiJIUzI1NiJ9&sid=51db4bb8", r"/next\u000Ax"
        )
        assert diagnose(status=200, body=stub, url="https://site.test/").action is Action.ACCEPT

    def test_a_circle_of_them_is_a_page_for_a_browser(self):
        # It used to end the retrieval whatever was configured, a browser included.
        result = redirect_circle(3)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.BROWSER_JS
        assert "3 JavaScript redirects" in result.detail


class TestAPageThatIsOnlyAScript:
    """Found live, among sources that had stopped working.

    Both pages came with a ``200`` and neither has a word of the site on it, so each was
    handed to the caller as the page that was asked for.
    """

    COOKIE_AND_RELOAD = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="robots" content="noindex,nofollow"><title>Loading...</title></head><body>'
        '<script>(function(){if(navigator.webdriver){document.body.innerHTML="Access denied.";'
        "return;}var d=new Date();d.setTime(d.getTime()+86400000);"
        "var s=(1449873).toString(36)+(1195).toString(36);"
        'document.cookie="__cn_v=192.0.2.7"+"_"+s+"; expires="+d.toUTCString()+"; path=/";'
        'if(document.cookie.indexOf("__cn_v=")!==-1){location.reload();}'
        'else{document.body.innerHTML="Please enable Cookies and refresh.";}})();'
        "</script></body></html>"
    )
    NOTHING_BUT = '<script src="/js/x.js/a5933e5360.js"></script>'
    HTML = {"content-type": "text/html; charset=UTF-8"}

    def test_a_cookie_set_by_script_and_a_reload_wants_a_browser(self):
        result = diagnose(status=200, headers=self.HTML, body=self.COOKIE_AND_RELOAD)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.BROWSER_JS
        assert "cookie" in result.detail

    def test_a_document_of_nothing_but_a_script_wants_one_too(self):
        result = diagnose(status=200, headers=self.HTML, body=self.NOTHING_BUT)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.BROWSER_JS

    def test_it_is_read_the_same_where_no_content_type_came(self):
        # What looks at the page inside a browser has no headers to give.
        assert diagnose(status=200, body=self.NOTHING_BUT).action is Action.SOLVE
        assert script_gate(self.COOKIE_AND_RELOAD)

    @pytest.mark.parametrize("kind", ["application/json", "text/javascript", "text/plain"])
    def test_an_answer_that_is_not_a_document_is_left_alone(self, kind: str):
        result = diagnose(status=200, headers={"content-type": kind}, body=self.NOTHING_BUT)
        assert result.ok

    def test_an_application_that_draws_itself_is_still_content(self):
        # Its caller reads something else from it: the address of a script, a key.
        shell = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Reader</title>'
            '<link rel="stylesheet" href="/assets/app.css">'
            '<script type="module" src="/assets/app.js"></script></head>'
            '<body><div id="root"></div></body></html>'
        )
        assert diagnose(status=200, headers=self.HTML, body=shell).ok

    def test_a_page_with_words_on_it_that_sets_a_cookie_and_reloads_is_content(self):
        page = (
            "<html><body><h1>Chapter 12</h1>"
            + "<p>Real prose that a reader would read.</p>" * 20
            + "<script>function night(){document.cookie='theme=dark';location.reload();}</script>"
            "</body></html>"
        )
        assert diagnose(status=200, headers=self.HTML, body=page).ok

    def test_a_script_that_only_sets_a_cookie_is_content(self):
        page = "<html><body><script>document.cookie='seen=1';</script></body></html>"
        assert diagnose(status=200, headers=self.HTML, body=page).ok

    def test_a_missing_page_that_is_only_a_script_stays_a_missing_page(self):
        assert diagnose(status=404, headers=self.HTML, body=self.NOTHING_BUT).detail == "HTTP 404"


class TestAPageThatAsksForAButtonToBePressed:
    """Found live: a site's own check, sent with a 503 to a client it took for a bot.

    Read as an outage it was asked for again four times in a row, which is the wrong
    thing to do to a site that has just said so.
    """

    PAGE = (
        "<!doctype html><html><head><title>Site</title><style>body{padding-top:80px}</style>"
        "<script>(()=>{setTimeout(()=>{document.getElementById('b').onclick=e=>{"
        "document.cookie='z=c;path=/';window.location.reload()}},500)})()</script></head><body>"
        '<h3 style="opacity:.7">Verifying your browser...</h3>'
        "<span>Press the button below to confirm you aren't a bot</span>"
        '<a href="javascript:;" id="b">Continue</a></body></html>'
    )

    @pytest.mark.parametrize("status", [403, 429, 503])
    def test_it_is_a_check_and_not_an_outage(self, status: int):
        result = diagnose(status=status, headers={"content-type": "text/html"}, body=self.PAGE)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE
        assert f"HTTP {status}" in result.detail

    @pytest.mark.parametrize(
        "words",
        [
            "Please verify you are human to continue.",
            "Verifying you are human. This may take a few seconds.",
            "Confirm that you are not a robot",
            "Prove you aren&#39;t a robot",
        ],
    )
    def test_the_same_request_in_other_words(self, words: str):
        page = f"<html><body><h1>{words}</h1><button>Continue</button></body></html>"
        assert diagnose(status=503, body=page).action is Action.SOLVE

    def test_a_plain_outage_is_still_an_outage(self):
        page = "<html><body><h1>503 Service Unavailable</h1><p>Back soon.</p></body></html>"
        assert diagnose(status=503, body=page).action is Action.RETRY

    def test_a_page_of_text_that_has_the_words_in_it_is_not_such_a_check(self):
        page = (
            "<html><body><h1>Not found</h1>"
            + "<p>The thread about proving that you are not a robot was removed.</p>" * 12
            + "</body></html>"
        )
        assert diagnose(status=404, body=page).detail == "HTTP 404"

    def test_the_words_on_a_page_that_was_served_are_content(self):
        # Without an error status there is only the wording, and a page may say this.
        page = "<html><body><p>Tick the box to confirm you are not a robot.</p></body></html>"
        assert diagnose(status=200, body=page).ok


class TestADomainForSale:
    """Found live: eight names of sources led to a seller, whose own challenge was then solved.

    A browser passed it each time and was shown the offer for the name, which is no clearance for
    the site that was asked for. So each ended as a solve that failed, 20 to 30 seconds later.
    """

    CHECK = (
        "<!doctype html><html><head><title>Just a moment...</title></head><body>"
        "<script>window._cf_chl_opt={cZone:'www.hugedomains.com'}</script></body></html>"
    )
    OFFER = "https://www.hugedomains.com/domain_profile.cfm?d="

    def asked(self, url: str, landed: str, status: int = 403):
        return diagnose(
            status=status,
            headers={"cf-mitigated": "challenge", "content-type": "text/html"},
            body=self.CHECK,
            url=url,
            landed=landed,
        )

    def test_a_name_that_leads_to_its_offer_is_no_site(self):
        result = self.asked("https://example.test/novel/1", self.OFFER + "example.test")
        assert result.action is Action.REFUSE
        assert result.layer is None
        assert "for sale" in result.detail and "hugedomains.com" in result.detail

    def test_a_host_of_the_domain_is_sold_with_it(self):
        # `m.` and `www.` lead to the offer for the domain they are part of.
        result = self.asked("https://m.example.test/", self.OFFER + "example.test")
        assert result.action is Action.REFUSE

    @pytest.mark.parametrize(
        "landed",
        [
            "https://forsale.godaddy.com/forsale/example.test?utm_source=parkedpages",
            "https://expireddomains.com/domain/example.test?utm_source=redirect",
        ],
    )
    def test_an_offer_that_was_served_is_not_the_page(self, landed: str):
        """Found live: these two sellers answer with a 200, and the offer was returned as the
        site's page, 245 KB of it, for a definition to find no novel in."""
        result = diagnose(status=200, body="<html><h1>example.test</h1></html>", landed=landed)
        assert result.ok, "nothing was asked for, so there is no name to compare"
        result = diagnose(
            status=200,
            body="<html><h1>example.test</h1></html>",
            url="https://www.example.test/novel/1",
            landed=landed,
        )
        assert result.action is Action.REFUSE
        assert "for sale" in result.detail

    def test_the_challenge_of_a_site_that_did_not_move_is_still_one(self):
        result = self.asked("https://example.test/", "https://example.test/")
        assert result.action is Action.SOLVE

    def test_the_sellers_own_pages_can_be_read(self):
        result = self.asked("https://www.hugedomains.com/", "https://www.hugedomains.com/")
        assert result.action is Action.SOLVE

    def test_another_page_of_the_seller_is_not_an_offer_for_the_name(self):
        # Without the name in it, this is a link that somebody followed.
        result = self.asked("https://example.test/", "https://www.hugedomains.com/about")
        assert result.action is Action.SOLVE

    def test_a_site_that_only_looks_like_the_seller_is_not_one(self):
        landed = "https://nothugedomains.com.example/?d=example.test"
        assert self.asked("https://example.test/", landed).action is Action.SOLVE

    @pytest.mark.parametrize("landed", ["", "not an address", "https://"])
    def test_an_answer_that_does_not_say_where_it_is_from_is_read_as_before(self, landed: str):
        assert self.asked("https://example.test/", landed).action is Action.SOLVE


class TestAParkedDomain:
    """Found live: names of sources that are gone, held by a company that sells or rents them."""

    def test_a_server_that_calls_itself_parking_is_no_site(self):
        """It answered 403 in plain text, and was read as the site's own edge code."""
        result = diagnose(
            status=403,
            headers={"server": "Parking/1.0", "content-type": "text/plain; charset=UTF-8"},
            body="The content of the page cannot be displayed",
        )
        assert result.action is Action.REFUSE
        assert result.layer is None
        assert "parked" in result.detail

    def test_its_advertising_redirect_is_not_followed(self):
        """The page was a script redirect to an advertiser, and three of them were followed."""
        page = (
            '<!DOCTYPE html><html lang="en" data-adblockkey=MFwwDQYJKoZIhvcNAQEBBQADSwAw_x==>'
            "<head><title>example.test</title></head><body><script>"
            r'window.location.href = "\/\/example.test\/search\/redirect.php\u003Ff\u003Dx";'
            "</script></body></html>"
        )
        result = diagnose(status=200, headers={"content-type": "text/html"}, body=page)
        assert result.action is Action.REFUSE
        assert result.layer is None

    def test_a_registrars_holding_page_is_no_site(self):
        page = (
            '<!doctype html><html lang="en"><head><meta charset="UTF-8"/>'
            '<script>window._trfd=window._trfd||[],window._trfd.push({ap:"parking"})</script>'
            '<script defer="defer" src="https://img1.wsimg.com/parking-lander/static/js/main.js">'
            '</script></head><body><div id="root"></div></body></html>'
        )
        assert diagnose(status=200, body=page).action is Action.REFUSE

    def test_a_page_that_writes_about_the_attribute_is_content(self):
        page = (
            "<html><body><p>Parked pages carry data-adblockkey= on the html element, "
            "and their scripts come from a /parking-lander/ folder.</p></body></html>"
        )
        assert diagnose(status=200, body=page).ok


class TestThrottling:
    """A 429 is not a bad exit, and conflating the two costs working addresses."""

    def test_a_throttle_slows_down_rather_than_rotating(self):
        result = diagnose(status=429)
        assert result.action is Action.BACKOFF
        assert result.layer is Layer.BEHAVIOURAL
        assert result.trait is Trait.POSSESS

    def test_the_platform_code_for_a_throttle_agrees(self):
        result = diagnose(status=403, body="<p>Error 1015</p>")
        assert result.action is Action.BACKOFF
        assert result.layer is Layer.BEHAVIOURAL

    def test_a_numeric_retry_after_is_believed(self):
        result = diagnose(status=429, headers={"Retry-After": "42"})
        assert result.retry_after == 42.0

    def test_a_dated_retry_after_is_converted(self):
        soon = formatdate(timeval=None, usegmt=True)
        result = diagnose(status=429, headers={"retry-after": soon})
        assert result.retry_after is not None and result.retry_after >= 0.0

    def test_nonsense_in_retry_after_is_ignored_not_guessed(self):
        result = diagnose(status=429, headers={"retry-after": "soon-ish"})
        assert result.retry_after is None

    def test_the_header_is_found_whatever_else_is_alongside_it(self):
        headers = {"Content-Type": "text/html", "Server": "cloudflare", "Retry-After": "9"}
        assert diagnose(status=429, headers=headers).retry_after == 9.0

    def test_an_empty_retry_after_is_no_answer_rather_than_zero(self):
        # Zero would send the next request out immediately, which is the opposite of
        # what a throttle is asking for.
        assert diagnose(status=429, headers={"retry-after": "  "}).retry_after is None

    def test_a_date_without_a_zone_is_read_as_utc(self):
        # RFC 9110 says HTTP-dates are GMT, but the sender may omit the marker and
        # `parsedate_to_datetime` then returns a naive value. Subtracting an aware
        # "now" from a naive moment raises, so the zone has to be supplied.
        soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=120)
        without_zone = soon.strftime("%a, %d %b %Y %H:%M:%S")
        result = diagnose(status=429, headers={"retry-after": without_zone})
        assert result.retry_after is not None
        assert 0.0 <= result.retry_after <= 130.0

    def test_a_date_already_in_the_past_never_asks_for_a_negative_wait(self):
        past = formatdate(timeval=time.time() - 600, usegmt=True)
        assert diagnose(status=429, headers={"retry-after": past}).retry_after == 0.0


class TestBlocks:
    def test_a_firewall_block_spends_the_address(self):
        result = diagnose(status=403, body=BLOCK_BODY)
        assert result.action is Action.ROTATE
        assert result.layer is Layer.IP_REPUTATION

    def test_a_browser_integrity_failure_does_not_blame_the_address(self):
        # 1010 bans the browser's signature: the headers, and the User-Agent above all.
        # Rotating the exit changes nothing about that, so this must not come back as
        # ROTATE.
        result = diagnose(status=403, body="<p>Error 1010</p>")
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.HEADER_ORDER

    def test_a_browser_integrity_failure_is_not_blamed_on_automation(self):
        """It was read as layer 7 until Cloudflare's own pages were checked.

        They name request headers and the User-Agent, and no script. Layer 7 told the
        caller to configure a browser solver, for a request whose headers were at fault.
        """
        result = diagnose(
            status=403,
            headers={"cf-ray": "abc123", "server": "cloudflare"},
            body="<p>Error 1010</p>",
            user_agent="Python-urllib/3.11",
        )
        assert result.layer is Layer.HEADER_ORDER
        assert result.trait is Trait.EMIT
        assert "1010" in result.detail

    def test_a_bare_403_from_the_edge_reads_as_scoring(self):
        result = diagnose(status=403, headers={"cf-ray": "abc123"}, body="denied")
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.SUPER_BOT_FIGHT

    def test_a_403_with_no_edge_fingerprint_is_the_origins_own(self):
        result = diagnose(status=403, body="denied")
        assert result.layer is Layer.WORKERS

    def test_a_client_that_never_claimed_to_be_a_browser_meets_the_coarse_layer(self):
        # L11 was unreachable: a 403 behind the edge always read as the scoring layer,
        # whatever the client had sent. Naming the coarse one names the remedy — a
        # faithful transport profile rather than a browser launch.
        result = diagnose(
            status=403,
            headers={"cf-ray": "abc123"},
            body="denied",
            user_agent="python-requests/2.32.3",
        )
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.BOT_FIGHT

    def test_a_browser_claim_is_taken_at_face_value_here(self):
        # Whether the claim is *true* is the transport's business; this module never
        # sees a handshake. It only asks whether there was a claim to disbelieve.
        result = diagnose(
            status=403,
            headers={"cf-ray": "abc123"},
            body="denied",
            user_agent="Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/141.0 Safari/537.36",
        )
        assert result.layer is Layer.SUPER_BOT_FIGHT

    def test_an_absent_user_agent_is_not_read_as_a_missing_browser(self):
        # `diagnose` is pure and often called on a recorded page with no User-Agent to
        # hand. Reading silence as "not a browser" would relabel every one of those.
        result = diagnose(status=403, headers={"cf-ray": "abc123"}, body="denied")
        assert result.layer is Layer.SUPER_BOT_FIGHT

    def test_declaring_a_crawler_is_diagnosed_as_such(self):
        # This layer acts on the declaration alone, so the answer is about the
        # User-Agent rather than about anything on the wire.
        result = diagnose(
            status=403,
            headers={"cf-ray": "abc"},
            body="no bots",
            user_agent="Mozilla/5.0 (compatible; GPTBot/1.2)",
        )
        assert result.layer is Layer.AI_BOT_BLOCKER
        assert "GPTBot".lower() in result.detail.lower()

    BLOCK_PAGE = (
        "<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title></head>"
        '<body><div id="cf-error-details" class="cf-error-details-wrapper">'
        '<h1 data-translate="block_headline">Sorry, you have been blocked</h1>'
        '<h2 class="cf-subheadline"><span data-translate="unable_to_access">You are unable '
        "to access</span> site.test</h2>"
        '<p data-translate="blocked_why_detail">This website is using a security service to '
        "protect itself from online attacks.</p>"
        "<span>Cloudflare Ray ID: <strong>a717d6bfaa5d8dc9</strong></span></div></body></html>"
    )
    FIREFOX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0"

    def test_the_page_of_a_block_is_a_rule_of_the_site_and_not_a_score(self):
        """Found live: eight sites answered a browser profile with this page.

        Read as a score, each got a browser sent after it, and the browser was shown
        the same page from the same address.
        """
        result = diagnose(
            status=403,
            headers={"server": "cloudflare", "cf-ray": "a717d6bfaa5d8dc9-WAW"},
            body=self.BLOCK_PAGE,
            user_agent=self.FIREFOX,
        )
        assert result.action is Action.ROTATE
        assert result.layer is Layer.IP_REPUTATION
        assert "block page" in result.detail

    def test_it_is_read_the_same_in_another_language(self):
        translated = self.BLOCK_PAGE.replace("Sorry, you have been blocked", "Pardon")
        result = diagnose(status=403, headers={"cf-ray": "abc"}, body=translated)
        assert result.action is Action.ROTATE

    def test_a_client_that_is_no_browser_is_still_told_so_first(self):
        # A profile is what it lacks, and a new address would be sent without one too.
        result = diagnose(
            status=403,
            headers={"cf-ray": "abc"},
            body=self.BLOCK_PAGE,
            user_agent="python-requests/2.32",
        )
        assert result.layer is Layer.BOT_FIGHT

    def test_a_page_out_of_a_browser_is_told_by_its_markup(self):
        # Without a header to say whose it is, it was a rule in the operator's own code, and
        # the advice was for that and not for another address.
        result = diagnose(status=403, body=self.BLOCK_PAGE)
        assert result.action is Action.ROTATE
        assert result.layer is Layer.IP_REPUTATION

    def test_the_same_words_from_another_server_are_the_sites_own(self):
        result = diagnose(status=403, headers={"server": "nginx"}, body=self.BLOCK_PAGE)
        assert result.layer is Layer.WORKERS


class TestUnderAttack:
    def test_a_challenged_503_is_the_site_challenging_everyone(self):
        result = diagnose(status=503, body=CHALLENGE_BODY)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.UNDER_ATTACK

    def test_a_plain_503_is_just_an_outage(self):
        result = diagnose(status=503, body="maintenance")
        assert result.action is Action.RETRY
        assert result.layer is None


class TestNoBypassExists:
    def test_a_login_gate_is_refused(self):
        result = diagnose(status=401)
        assert result.action is Action.REFUSE
        assert result.layer is Layer.ACCESS

    def test_a_required_signature_is_refused(self):
        result = diagnose(status=401, headers={"www-authenticate": 'Signature realm="x"'})
        assert result.action is Action.REFUSE
        assert result.layer is Layer.WEB_BOT_AUTH

    @pytest.mark.parametrize(
        "edge", [{}, {"cf-ray": "abc", "server": "cloudflare"}, {"server": "AkamaiGHost"}]
    )
    def test_a_refusal_that_asks_for_a_signature_is_not_a_score(self, edge: Dict[str, str]):
        # The way the Web Bot Auth draft has a site say so. Behind Cloudflare it was read as
        # a score, and a browser was started for a site that only a key opens.
        asks = {"Accept-Signature": 'sig=("@authority");created;tag="web-bot-auth"'}
        result = diagnose(status=403, headers={**edge, **asks})
        assert result.action is Action.REFUSE
        assert result.layer is Layer.WEB_BOT_AUTH

    def test_a_page_that_is_served_may_ask_for_a_signature_too(self):
        # The draft allows it, to say that a signed request would be treated differently.
        # Refused for it, a page that is there would be lost.
        result = diagnose(status=200, headers={"accept-signature": "sig=()"}, body="<p>Hi</p>")
        assert result.action is Action.ACCEPT

    def test_a_challenge_that_asks_for_a_signature_can_still_be_passed(self):
        result = diagnose(
            status=403,
            headers={"accept-signature": "sig=()", "cf-mitigated": "challenge"},
            body=CHALLENGE_BODY,
        )
        assert result.action is Action.SOLVE

    def test_a_signature_used_too_often_is_waited_out(self):
        # The draft's answer to a repeated signature. The next one is new, so it may pass.
        result = diagnose(status=429, headers={"accept-signature": "sig=()"})
        assert result.action is Action.BACKOFF

    def test_an_identity_provider_page_is_recognised(self):
        result = diagnose(status=200, body="<a href='https://x.cloudflareaccess.com/'>login</a>")
        assert result.layer is Layer.ACCESS

    def test_our_own_proxy_credential_is_not_a_site_problem(self):
        # A 407 is the proxy in front of us rejecting our password. Reported as
        # Layer 19 it would read as "the site needs a login" and the typo would
        # never surface.
        result = diagnose(status=407)
        assert result.action is Action.REFUSE
        assert result.layer is None
        assert "proxy" in result.detail


class TestNotAboutTheClient:
    @pytest.mark.parametrize("status", [404, 410, 422])
    def test_an_ordinary_client_error_is_returned_not_diagnosed(self, status: int):
        # A 404 is the site's answer about a path. Attributing it to a layer would
        # retire a healthy address over a typo in a URL.
        result = diagnose(status=status)
        assert result.action is Action.ACCEPT
        assert result.layer is None

    @pytest.mark.parametrize("status", [502, 504, 520, 524])
    def test_an_upstream_error_is_worth_one_more_try(self, status: int):
        result = diagnose(status=status)
        assert result.action is Action.RETRY
        assert result.layer is None

    def test_a_not_modified_is_an_answer_not_a_block(self):
        # What `unchanged()` relies on. A 304 has no body, so any classifier that
        # reasons from body markers has to reach "accept" on an empty one — and a
        # layer attributed here would be written to the profile of a site whose only
        # offence is that its page is current.
        result = diagnose(status=304, headers={"etag": 'W/"abc"'}, body="")
        assert result.action is Action.ACCEPT
        assert result.layer is None


class TestTransportFailures:
    def test_through_a_proxy_the_exit_is_the_suspect(self):
        result = diagnose_transport(OSError("connection reset"), through_proxy=True)
        assert result.action is Action.ROTATE
        # Blamed on the exit, but attributed to no layer: the site never answered, so
        # there is nothing to conclude about it. Naming layer 1 here wrote a permanent
        # verdict onto the origin's profile that the destination refuses us, and it also
        # made rotation unreachable for any pool of Tor exits — `ExitKind.TOR.reach` is
        # empty, so the planner's reputation check stopped the move every time.
        assert result.layer is None

    def test_without_a_proxy_there_is_nothing_to_blame(self):
        # Swapping anything client-side over a direct connection failure is
        # superstition, so the only honest answer is to try again.
        result = diagnose_transport(OSError("dns failure"), through_proxy=False)
        assert result.action is Action.RETRY
        assert result.layer is None

    class TestAProxyThatRefusesUsIsNotTheSitesDoing:
        """Found live, by running the harness with the pool credential unset.

        A tor-pool that enforces authentication rejects the SOCKS5 handshake, which
        never becomes a response, so it arrived here and was attributed to layer 1.
        The visible symptom was four scenarios reporting that the *destination*
        blocks datacenter ranges and only a residential exit could help, when the
        real cause was one missing environment variable.
        """

        # curl's own wording, which is what the matcher has to survive.
        REJECTED = "Failed to perform, curl: (97) User was rejected by the SOCKS5 server (1 1)."

        def test_a_socks5_credential_rejection_is_not_layer_one(self):
            result = diagnose_transport(OSError(self.REJECTED), through_proxy=True)
            assert result.action is Action.REFUSE
            assert result.layer is None
            assert "credential" in result.detail

        def test_a_407_to_connect_is_not_layer_one(self):
            error = OSError("Received HTTP code 407 from proxy after CONNECT")
            result = diagnose_transport(error, through_proxy=True)
            assert result.action is Action.REFUSE
            assert result.layer is None

        def test_a_proxy_that_wanted_a_credential_we_never_offered_is_not_layer_one(self):
            # The other side of the handshake: not a wrong password but no password.
            # Same conclusion — a configuration fault, and rotating an address that
            # was never asked for one cannot fix it.
            error = OSError("No authentication method was acceptable")
            result = diagnose_transport(error, through_proxy=True)
            assert result.action is Action.REFUSE
            assert result.layer is None
            assert "credential" in result.detail

        def test_an_unresolvable_proxy_host_is_not_layer_one(self):
            error = OSError("Could not resolve proxy: tor-poool")
            result = diagnose_transport(error, through_proxy=True)
            assert result.action is Action.REFUSE
            assert result.layer is None

        def test_a_dead_destination_behind_a_good_proxy_still_blames_the_exit(self):
            # The other half of the distinction, and the reason this cannot key off
            # the ProxyError class: curl reports an unreachable destination through
            # the same exception. That one really is evidence about the exit.
            error = OSError("Can't complete SOCKS5 connection to example.com:443")
            result = diagnose_transport(error, through_proxy=True)
            assert result.action is Action.ROTATE
            assert result.layer is None

    class TestWhatCannotChangeIsNotAskedAgain:
        """Found live, among sources that had stopped working.

        Each of these was sent a second time for the retry and failed the same way, and
        the reason given was the name of the exception.
        """

        ADVICE = " See https://curl.se/libcurl/c/libcurl-errors.html first for more details."
        CERTIFICATE = (
            "Failed to perform, curl: (60) SSL certificate problem: "
            "unable to get local issuer certificate." + ADVICE
        )
        NO_SUCH_NAME = (
            "Failed to perform, curl: (35) TLS connect error: error:10000458:SSL routines:"
            "OPENSSL_internal:TLSV1_ALERT_UNRECOGNIZED_NAME." + ADVICE
        )
        RESET = (
            "Failed to perform, curl: (92) HTTP/2 stream 1 reset by server "
            "(error 0x1 PROTOCOL_ERROR)." + ADVICE
        )

        def test_a_certificate_that_is_not_valid(self):
            class CertificateVerifyError(OSError):
                pass

            result = diagnose_transport(
                CertificateVerifyError(self.CERTIFICATE), through_proxy=False
            )
            assert result.action is Action.REFUSE
            assert result.layer is None
            assert "certificate is not valid" in result.detail
            assert "unable to get local issuer certificate" in result.detail

        def test_a_server_that_has_no_site_of_the_name(self):
            result = diagnose_transport(OSError(self.NO_SUCH_NAME), through_proxy=False)
            assert result.action is Action.REFUSE
            assert "no site of this name" in result.detail

        def test_through_a_proxy_a_certificate_is_still_the_exits_to_answer_for(self):
            # An exit that reads its users' traffic fails the same way.
            result = diagnose_transport(OSError(self.CERTIFICATE), through_proxy=True)
            assert result.action is Action.ROTATE
            assert "SSL certificate problem" in result.detail

        @pytest.mark.parametrize("through_proxy", [False, True])
        def test_a_circle_of_redirects(self, through_proxy: bool):
            """A site that redirects to itself was asked thirty times, then thirty more."""

            class TooManyRedirects(OSError):
                pass

            error = TooManyRedirects("sent back to the same address 2 times")
            result = diagnose_transport(error, through_proxy=through_proxy)
            assert result.action is Action.REFUSE
            assert result.layer is None
            assert "circle" in result.detail

        def test_a_reset_is_still_tried_again_and_says_what_curl_said(self):
            """It was reported as a failure named "HTTPError" and nothing more."""

            class HTTPError(OSError):
                pass

            result = diagnose_transport(HTTPError(self.RESET), through_proxy=False)
            assert result.action is Action.RETRY
            assert result.detail == (
                "the connection to the site failed (HTTPError: HTTP/2 stream 1 reset by server "
                "(error 0x1 PROTOCOL_ERROR))"
            )

        def test_the_password_of_a_proxy_is_not_repeated(self):
            error = OSError(
                "Failed to perform, curl: (5) Could not resolve proxy: "
                "socks5h://user:secret@pool.test." + self.ADVICE
            )
            result = diagnose_transport(error, through_proxy=False)
            assert "secret" not in result.detail
            assert "pool.test" in result.detail

        def test_a_browser_says_what_it_met(self):
            from scraper.wire import PageNotLoaded

            error = PageNotLoaded("https://x.test/ could not be loaded", "net::ERR_TIMED_OUT")
            result = diagnose_transport(error, through_proxy=True)
            assert result.action is Action.ROTATE and "net::ERR_TIMED_OUT" in result.detail

        def test_an_error_of_another_client_keeps_only_its_name(self):
            result = diagnose_transport(OSError("dns failure"), through_proxy=False)
            assert result.detail == "the connection to the site failed (OSError)"


def test_only_the_head_of_a_large_body_is_examined():
    body = ("x" * 200_000) + "__cf_chl_"
    assert diagnose(status=200, body=body).ok
    # Nor is the middle, with any status. Only the end is, of a refusal.
    assert diagnose(status=403, body=body + "x" * 20_000).action is not Action.SOLVE


def test_a_diagnosis_renders_readably():
    assert "managed" in str(diagnose(status=200, body=CHALLENGE_BODY)).lower() or str(
        diagnose(status=200, body=CHALLENGE_BODY)
    ).startswith("solve")


class TestCloudflaresOwnCodes:
    """Codes the classifier used to ignore, and what each of them is really about.

    An unrecognised code fell through to "the site refused the request" at layer 15, whose
    stance is *avoid* — no remedy, so the ladder exhausted itself over a zone whose DNS
    was misconfigured, and wrote a detection verdict to its profile on the way out.
    """

    @pytest.mark.parametrize("code", [1000, 1001, 1002, 1003, 1004, 1013, 1016, 1018, 1023])
    def test_a_misconfigured_zone_is_nobodys_detection_layer(self, code: int):
        result = diagnose(status=403, headers={"cf-ray": "x"}, body=f"<p>Error {code}</p>")
        assert result.action is Action.REFUSE
        assert result.layer is None, "attributing this retires a healthy exit"
        assert str(code) in result.detail

    @pytest.mark.parametrize("code", [1101, 1102])
    def test_edge_code_that_crashed_is_the_one_honest_layer_15(self, code: int):
        # Every other route to layer 15 is by elimination. A crash is not a refusal, so
        # this retries: no browser and no address changes what a thrown script returns.
        result = diagnose(status=500, body=f"<p>Error {code}</p>")
        assert result.action is Action.RETRY
        assert result.layer is Layer.WORKERS

    def test_a_cache_failure_is_transient_and_not_about_us(self):
        result = diagnose(status=500, body="<p>Error 1200</p>")
        assert result.action is Action.RETRY
        assert result.layer is None

    def test_hotlink_protection_has_nothing_left_to_try(self):
        # It reads the Referer, and this library already sends one on every request.
        result = diagnose(status=403, body="<p>Error 1011</p>")
        assert result.action is Action.REFUSE
        assert result.layer is Layer.WORKERS

    def test_an_unmapped_code_still_reaches_the_message(self):
        # "Cloudflare error 1024" is actionable for whoever reads the log;
        # "the site refused the request" is not.
        result = diagnose(status=403, body="<p>Error 1024</p>")
        assert result.layer is Layer.WORKERS
        assert "1024" in result.detail

    def test_a_rate_limit_code_still_backs_off_at_any_status(self):
        result = diagnose(status=403, body="<p>Error 1015</p>")
        assert result.action is Action.BACKOFF
        assert result.layer is Layer.BEHAVIOURAL


class TestVendorsBesidesCloudflare:
    """The rest of the mitigation market, and what each refusal is really about.

    Before this, anything that was not Cloudflare reached "the site refused the request" at
    layer 15 — stance *avoid*, no remedy, terminal — and a vendor's captcha page served
    with a 200 was read as content, which is the silent half.

    One test per family, because a signature with no test rots the moment a vendor
    renames a cookie, and there is nothing in a passing suite to say it happened.
    """

    def test_datadome_is_a_per_session_model_not_a_header_problem(self):
        result = diagnose(status=403, headers={"x-datadome": "protected"}, body="denied")
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.BOT_MANAGEMENT
        assert "DataDome" in result.detail

    def test_a_datadome_captcha_behind_a_200_is_not_content(self):
        # The expensive one to miss: it arrives with a success status, so a caller
        # parses the captcha page and records a scrape of nothing.
        body = '<html><iframe src="https://geo.captcha-delivery.com/captcha/?initialCid=x">'
        result = diagnose(status=200, headers={"set-cookie": "datadome=abc; Path=/"}, body=body)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE
        assert "DataDome" in result.detail

    def test_kasada_is_named_from_its_own_headers(self):
        result = diagnose(status=403, headers={"x-kpsdk-ct": "abc123"}, body="")
        assert result.layer is Layer.BOT_MANAGEMENT
        assert "Kasada" in result.detail

    def test_perimeterx_press_and_hold_is_a_challenge(self):
        body = "<html><body><div id='px-captcha'></div>Press &amp; Hold to confirm</body></html>"
        result = diagnose(status=403, headers={"set-cookie": "_pxhd=x"}, body=body)
        assert result.action is Action.SOLVE
        assert "PerimeterX" in result.detail

    def test_akamai_is_recognised_from_its_sensor_cookies(self):
        result = diagnose(
            status=403,
            headers={"set-cookie": "_abck=xyz~-1~||-1||; ak_bmsc=q"},
            body="Access Denied",
        )
        assert result.layer is Layer.BOT_MANAGEMENT
        assert "Akamai" in result.detail

    def test_akamai_refuses_with_400_as_often_as_403(self):
        # Read as the site's answer about a path, a failed sensor check is a silent
        # give-up on a page that is there.
        result = diagnose(status=400, headers={"server": "AkamaiGHost"}, body="Invalid URL")
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.BOT_MANAGEMENT

    def test_imperva_is_recognised_from_its_own_header(self):
        result = diagnose(
            status=403,
            headers={"x-iinfo": "9-12345-0 NNNN CT(0 0 0)", "x-cdn": "Incapsula"},
            body="Pardon Our Interruption",
        )
        assert result.layer is Layer.BOT_MANAGEMENT
        assert "Imperva" in result.detail

    def test_ddos_guard_is_a_coarser_edge_so_a_better_profile_may_serve(self):
        # Six hosts in the source corpus sit behind this one. Layer 12's stance is
        # satisfy, so the ladder still tries the tier that supplies a better profile
        # rather than giving up on a managed provider nobody configured.
        result = diagnose(status=403, headers={"server": "ddos-guard"}, body="")
        assert result.action is Action.ESCALATE
        assert result.layer is Layer.SUPER_BOT_FIGHT
        assert "DDoS-Guard" in result.detail

    def test_a_ddos_guard_interstitial_needs_a_browser(self):
        body = '<html><script src="/.well-known/ddos-guard/id/x"></script></html>'
        result = diagnose(status=200, headers={"server": "ddos-guard"}, body=body)
        assert result.action is Action.SOLVE
        assert result.layer is Layer.MANAGED_CHALLENGE

    def test_sucuri_is_named(self):
        result = diagnose(
            status=403,
            headers={"x-sucuri-id": "12345"},
            body="Sucuri Website Firewall - Access Denied",
        )
        assert result.layer is Layer.SUPER_BOT_FIGHT
        assert "Sucuri" in result.detail

    def test_aws_waf_is_named_from_its_action_header(self):
        result = diagnose(status=403, headers={"x-amzn-waf-action": "captcha"}, body="")
        assert result.layer is Layer.SUPER_BOT_FIGHT
        assert "AWS WAF" in result.detail

    def test_f5_has_one_unmistakable_block_page(self):
        result = diagnose(
            status=403,
            body="<html><body>The requested URL was rejected. Please consult with your "
            "administrator.</body></html>",
        )
        assert result.layer is Layer.SUPER_BOT_FIGHT
        assert "F5" in result.detail

    def test_a_cdn_is_named_without_being_blamed(self):
        # CloudFront's header is on every response it serves, successful ones included.
        # Reading it as a detection layer would attribute an operator's own rule — a
        # signed URL, a geo restriction — to a bot check.
        clean = diagnose(status=200, headers={"x-amz-cf-id": "abc"}, body="<h1>Chapter</h1>")
        assert clean.ok
        refused = diagnose(status=403, headers={"x-amz-cf-id": "abc"}, body="denied")
        assert refused.layer is Layer.WORKERS, "an edge rule is operator code, not a bot layer"
        assert "CloudFront" in refused.detail

    def test_fastly_is_the_same_kind_of_identification(self):
        result = diagnose(status=403, headers={"server": "fastly"}, body="Fastly error: x")
        assert result.layer is Layer.WORKERS
        assert "Fastly" in result.detail

    def test_a_captcha_widget_on_a_working_page_is_just_a_form(self):
        # The trap that mirrors Turnstile: login and comment forms carry a reCAPTCHA,
        # and treating one as an interstitial launches a browser on content that has
        # already arrived.
        body = (
            "<html><body><h1>Chapter 12</h1><p>Prose.</p>"
            '<script src="https://www.google.com/recaptcha/api.js"></script>'
            "</body></html>"
        )
        assert diagnose(status=200, body=body).ok

    def test_the_same_widget_on_a_refusal_is_a_challenge(self):
        body = '<html><body><script src="https://hcaptcha.com/1/api.js"></script></body></html>'
        result = diagnose(status=403, body=body)
        assert result.action is Action.SOLVE

    def test_a_404_behind_a_bot_manager_is_still_a_404(self):
        result = diagnose(status=404, headers={"x-datadome": "protected"}, body="Not found")
        assert result.action is Action.ACCEPT
        assert result.layer is None

    def test_a_cloudflare_error_code_still_wins_over_a_vendor_guess(self):
        result = diagnose(
            status=403,
            headers={"cf-ray": "abc", "set-cookie": "_pxhd=x"},
            body="<p>Error 1005</p>",
        )
        assert result.layer is Layer.IP_REPUTATION


class TestNamingTheEdge:
    def test_a_product_is_named_when_it_announces_itself(self):
        assert edge({"x-datadome": "protected"}) == "DataDome"
        assert edge({"server": "ddos-guard"}) == "DDoS-Guard"

    def test_cloudflare_is_named_from_its_ray_id(self):
        assert edge({"cf-ray": "abc123"}) == "Cloudflare"

    def test_an_ordinary_origin_reports_its_server(self):
        assert edge({"server": "nginx/1.24.0"}) == "nginx"

    def test_nothing_at_all_is_an_empty_string(self):
        assert edge({}) == ""


class TestBeingTurnedAway:
    """What a browser that was sent for a page can meet in its place."""

    @pytest.mark.parametrize(
        "status,body,refused",
        [
            (200, "<html><h1>Chapter 1</h1></html>", False),
            (404, "<html>No such novel</html>", False),
            (403, CHALLENGE_BODY, False),
            (429, "<html>Slow down</html>", True),
            (403, "<html>Forbidden</html>", True),
            (403, "<p>Error 1020</p>", True),
            (401, "<html>Sign in</html>", True),
            (503, "<html>Down</html>", True),
        ],
    )
    def test_a_page_and_a_check_are_not(self, status: int, body: str, refused: bool):
        assert diagnose(status=status, body=body).refused is refused

    def test_a_captcha_for_whoever_asked_too_much_is_said_to_want_a_person(self):
        # Still a limit, and slowing down is what answers it. But there is something on the page
        # for a person, unlike on a plain one, so a window is worth opening.
        result = diagnose(status=429, body=PERSON_CHECKS["hCaptcha"])
        assert result.action is Action.BACKOFF and result.layer is Layer.BEHAVIOURAL
        assert result.wants_person == "hCaptcha"
        assert diagnose(status=429, body="<html>Slow down</html>").wants_person == ""


class TestACallThatWasNotServed:
    BINDING = Layer.MANAGED_CHALLENGE

    def test_nothing_is_attributed_as_a_rule(self):
        read = unserved(self.BINDING, "no capture")
        assert (read.action, read.layer, read.detail) == (
            Action.ESCALATE,
            self.BINDING,
            "no capture",
        )
        assert unserved(None, "no capture").layer is None

    @pytest.mark.parametrize(
        "met",
        [
            Diagnosis(Action.BACKOFF, Layer.BEHAVIOURAL, "rate limited", 30.0),
            Diagnosis(Action.REFUSE, Layer.ACCESS, "authentication required (HTTP 401)"),
            Diagnosis(Action.REFUSE, None, "the domain is parked"),
            Diagnosis(Action.RETRY, None, "origin unavailable"),
        ],
        ids=["a limit", "a login", "no site", "a site that is down"],
    )
    def test_what_any_client_would_have_met_is_the_answer(self, met: Diagnosis):
        """A site that asked for fewer requests was asked again from the next address, and the
        error named the check that the browser had been sent to pass."""
        read = unserved(self.BINDING, "cdp was not given the page", refusal=met)
        assert (read.action, read.layer) == (met.action, met.layer)
        assert read.retry_after == met.retry_after
        assert read.detail == "cdp was not given the page"

    @pytest.mark.parametrize(
        "met",
        [
            Diagnosis(Action.ROTATE, Layer.IP_REPUTATION, "blocked"),
            Diagnosis(Action.ESCALATE, Layer.WORKERS, "forbidden"),
        ],
        ids=["this address", "this browser"],
    )
    def test_what_only_this_browser_met_leaves_the_next_address_a_try(self, met: Diagnosis):
        # Read as the layer it names, a pool of exits that no browser is known to pass from
        # would not be tried at all, and one of them may let it in.
        read = unserved(self.BINDING, "cdp was not given the page", refusal=met)
        assert (read.action, read.layer) == (Action.ESCALATE, self.BINDING)
