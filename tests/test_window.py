"""The window for a person: how it learns that a check was passed, and what it then does.

What the window is and how it closes is covered by `test_signin`, which opens the same one.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, List

import pytest

from scraper import window
from scraper.exceptions import Aborted

URL = "https://www.site.test/novel/1"


def stored(
    domain: str = ".site.test", name: str = "cf_clearance", *, persistent: bool = True
) -> str:
    """The entry Chrome 159 writes when it stores a cookie, copied from a real log."""
    params = {
        "domain": domain,
        "httponly": True,
        "is_persistent": persistent,
        "name": name,
        "path": "/",
        "priority": "medium",
        "same_site": "unspecified",
        "secure": False,
        "sync_requested": True,
        "value": "secret",
    }
    entry = {"params": params, "phase": 0, "source": {"id": 29, "type": 27}, "type": 577}
    return json.dumps(entry, separators=(",", ":")) + ",\n"


def removed(name: str, cause: str) -> str:
    """The entry for a cookie that is no longer kept, from a real log as well."""
    params = {
        "deletion_cause": cause,
        "domain": ".site.test",
        "is_persistent": False,
        "name": name,
        "path": "/",
        "sync_requested": True,
        "value": "secret",
    }
    entry = {"params": params, "phase": 0, "source": {"id": 29, "type": 39}, "type": 568}
    return json.dumps(entry, separators=(",", ":")) + ",\n"


def sent(name: str = "cf_clearance", operation: str = "send") -> str:
    """The entry for a request that does or does not carry it."""
    params = {"domain": "site.test", "name": name, "operation": operation, "status": "EXCLUDE"}
    return json.dumps({"params": params, "type": 580}, separators=(",", ":")) + ",\n"


def asked(source: int, url: str = URL, kind: str = "main frame") -> str:
    """The entry for a request being started, in the shape Chrome 159 writes it."""
    params = {"load_flags": 98560, "method": "GET", "request_type": kind, "url": url}
    entry = {"params": params, "phase": 1, "source": {"id": source, "type": 1}, "type": 137}
    return json.dumps(entry, separators=(",", ":")) + ",\n"


def answered(source: int, status: int = 200, *, check: bool = False) -> str:
    """The entry for the answer to it, as the browser read it."""
    headers = [f"HTTP/1.1 {status}", "content-type: text/html; charset=UTF-8", "server: cloudflare"]
    if check:
        headers.insert(2, "cf-mitigated: challenge")
    entry = {"params": {"headers": headers}, "phase": 0, "source": {"id": source, "type": 1}}
    return json.dumps({**entry, "type": 245}, separators=(",", ":")) + ",\n"


def received(status: int = 403) -> str:
    """What a connection received. The same headers again, and no request to file them under."""
    headers = [f":status: {status}", "cf-mitigated: challenge", "server: cloudflare"]
    entry = {"params": {"fin": False, "headers": headers}, "source": {"id": 900, "type": 9}}
    return json.dumps({**entry, "type": 215}, separators=(",", ":")) + ",\n"


CHECK_ASKS_ITS_SERVICE = "https://www.site.test/cdn-cgi/challenge-platform/h/g/flow/ov1/1:2:3/"


class TestWhatTheSiteSaidAfterTheCookie:
    """The cookie of a pass makes one stand. How the site then answers decides.

    Both orders of entries here are those of real logs: of a browser that was let in, and of
    one in a container that was sent back to the box for as long as it was pressed.
    """

    @pytest.fixture
    def log(self, tmp_path: Path) -> Path:
        return tmp_path / "net-log.json"

    def test_the_cookie_alone_is_no_pass_yet(self, log: Path):
        log.write_text(stored(), encoding="utf-8")
        assert not window._Passes(log, URL).seen()  # noqa: SLF001

    def test_the_sites_own_page_after_it_is_one(self, log: Path):
        # Let in: the page was asked for again at once, and came back with a 200.
        log.write_text(
            asked(1) + answered(1, 403, check=True) + stored() + asked(2) + answered(2),
            encoding="utf-8",
        )
        assert window._Passes(log, URL).seen()  # noqa: SLF001

    def test_a_check_after_it_takes_it_back(self, log: Path):
        """Found live. The site stored `cf_clearance` and a counter, `cf_chl_rc_ni`, loaded the
        page again two seconds later and answered that with the check. The window had closed on
        the cookie by then, and the solve was reported as passed."""
        seen = window._Passes(log, URL)  # noqa: SLF001
        log.write_text(
            asked(1)
            + answered(1, 403, check=True)
            + stored()
            + stored(domain="www.site.test", name="cf_chl_rc_ni")
            + asked(2)
            + received()
            + answered(2, 403, check=True),
            encoding="utf-8",
        )
        assert not seen.seen()
        # And what the check then asks of its own service is not the site letting anybody in.
        with log.open("a", encoding="utf-8") as file:
            file.write(asked(3, CHECK_ASKS_ITS_SERVICE) + answered(3))
        assert not seen.seen()

    def test_the_round_after_that_can_still_be_passed(self, log: Path):
        seen = window._Passes(log, URL)  # noqa: SLF001
        log.write_text(stored() + asked(2) + answered(2, 403, check=True), encoding="utf-8")
        assert not seen.seen()
        with log.open("a", encoding="utf-8") as file:
            file.write(stored() + asked(3) + answered(3))
        assert seen.seen()

    def test_the_check_talking_to_its_own_service_is_not_the_site(self, log: Path):
        log.write_text(stored() + asked(2, CHECK_ASKS_ITS_SERVICE) + answered(2), encoding="utf-8")
        assert not window._Passes(log, URL).seen()  # noqa: SLF001

    def test_what_was_asked_before_the_cookie_says_nothing(self, log: Path):
        # A picture that the check page asked for comes back late, as a check or as itself.
        early = asked(1, "https://www.site.test/favicon.ico")
        for late in (answered(1, 403, check=True), answered(1)):
            log.write_text(early + stored() + late, encoding="utf-8")
            seen = window._Passes(log, URL)  # noqa: SLF001
            assert not seen.seen()
            with log.open("a", encoding="utf-8") as file:
                file.write(asked(2) + answered(2))
            assert seen.seen(), "and it did not take the pass back"

    def test_another_site_says_nothing_about_this_one(self, log: Path):
        elsewhere = asked(2, "https://cdn.elsewhere.test/a.js") + answered(2)
        log.write_text(stored() + elsewhere, encoding="utf-8")
        assert not window._Passes(log, URL).seen()  # noqa: SLF001

    def test_a_site_that_is_asked_nothing_more_counts_after_a_while(
        self, log: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # A check that sets its cookie from the page and loads nothing after it.
        now = [100.0]
        monkeypatch.setattr(window.time, "monotonic", lambda: now[0])
        log.write_text(stored(), encoding="utf-8")
        seen = window._Passes(log, URL)  # noqa: SLF001
        assert not seen.seen()
        now[0] += window._QUIET - 0.1  # noqa: SLF001
        assert not seen.seen()
        now[0] += 0.2
        assert seen.seen()

    def test_without_a_log_nothing_is_known(self, log: Path):
        seen = window._Passes(log, URL)  # noqa: SLF001
        assert not seen.seen() and not seen.readable
        log.write_text(sent(), encoding="utf-8")
        assert not seen.seen() and seen.readable


class TestACheckWhoseCookiesNobodyKnows:
    """A picture check of a site's own. The order of entries is that of a real log, of a page
    that refuses a wrong answer with the same 503 and sends a right one on to the page.

    Only the names of Cloudflare and Anubis closed the window before. For any other check it
    stayed open until the time ran out, and what the person had earned was not used.
    """

    @pytest.fixture
    def log(self, tmp_path: Path) -> Path:
        return tmp_path / "net-log.json"

    CHECK = asked(1) + answered(1, 503)
    WRONG = asked(2) + answered(2, 503)
    RIGHT = asked(3) + answered(3, 302) + stored(name="vb_pass", persistent=False)

    def test_the_page_served_after_it_was_refused_is_a_pass(self, log: Path):
        seen = window._Passes(log, URL)  # noqa: SLF001
        log.write_text(self.CHECK + self.WRONG, encoding="utf-8")
        assert not seen.seen(), "a wrong answer is not one"
        with log.open("a", encoding="utf-8") as file:
            file.write(self.RIGHT)
        assert not seen.seen(), "sent on, and not there yet"
        with log.open("a", encoding="utf-8") as file:
            # Asked for again under the number of the request that was sent on.
            file.write(asked(3) + answered(3))
        assert seen.seen()

    def test_a_page_that_was_never_refused_says_nothing(self, log: Path):
        # The check itself came with a 200, or there was none. Closing on it would take the
        # window away before anybody had read what it asks.
        log.write_text(asked(1) + answered(1) + asked(2) + answered(2), encoding="utf-8")
        assert not window._Passes(log, URL).seen()  # noqa: SLF001

    def test_a_check_that_comes_back_takes_it_back(self, log: Path):
        log.write_text(self.CHECK + asked(3) + answered(3) + self.WRONG, encoding="utf-8")
        assert not window._Passes(log, URL).seen()  # noqa: SLF001

    @pytest.mark.parametrize(
        "other",
        [
            asked(2, "https://www.site.test/logo.png", "other") + answered(2),
            asked(2, "https://elsewhere.test/") + answered(2),
            asked(2, CHECK_ASKS_ITS_SERVICE) + answered(2),
            answered(2),
        ],
        ids=["a picture on it", "another site", "the check's own service", "nothing asked"],
    )
    def test_only_the_page_itself_counts(self, log: Path, other: str):
        log.write_text(self.CHECK + other, encoding="utf-8")
        assert not window._Passes(log, URL).seen()  # noqa: SLF001

    def test_a_cookie_without_an_end_date_is_kept_from_the_log(self, log: Path):
        """Seen with a real browser: it was in the log and no longer in the profile. Chrome
        forgets those as it closes, and says so in the log as well."""
        log.write_text(
            stored(name="tried", persistent=False)
            + removed("tried", "expired_overwrite")
            + stored(name="kept")
            + stored(name="vb_pass", persistent=False)
            + stored(name="theirs", domain=".elsewhere.test", persistent=False)
            + removed("vb_pass", "explicit"),
            encoding="utf-8",
        )
        seen = window._Passes(log, URL)  # noqa: SLF001
        seen.seen()
        assert [(c.name, c.value) for c in seen.session()] == [("vb_pass", "secret")]

    def test_a_line_that_is_not_an_entry_is_passed_over(self, log: Path):
        broken = self.CHECK + '{"headers":["HTTP/","is_persistent"\n' + '"is_persistent":[\n'
        # The last entry has the end of the list behind it, and no comma.
        last = (asked(3) + answered(3)).rstrip(",\n") + "],\n"
        log.write_text(broken + last, encoding="utf-8")
        assert window._Passes(log, URL).seen()  # noqa: SLF001


class TestReadingTheLog:
    """Which cookie makes a pass stand. The site is asked nothing after it in these."""

    @pytest.fixture(autouse=True)
    def no_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(window, "_QUIET", 0.0)

    @pytest.fixture
    def log(self, tmp_path: Path) -> Path:
        return tmp_path / "net-log.json"

    def test_a_clearance_of_the_site_is_a_pass(self, log: Path):
        log.write_text('{"events": [\n' + sent() + stored(), encoding="utf-8")
        assert window._Passes(log, URL).seen()  # noqa: SLF001

    @pytest.mark.parametrize("url", ["https://site.test/", "http://www.site.test:8080/a"])
    def test_with_and_without_www_is_one_site(self, log: Path, url: str):
        log.write_text(stored(domain="www.site.test"), encoding="utf-8")
        assert window._Passes(log, url).seen()  # noqa: SLF001

    def test_one_for_the_whole_domain_counts_on_a_subdomain(self, log: Path):
        log.write_text(stored(domain=".site.test"), encoding="utf-8")
        assert window._Passes(log, "https://read.site.test/1").seen()  # noqa: SLF001

    @pytest.mark.parametrize(
        "check,given",
        [
            ("anp-anubis-cookie-verification", "anp-anubis-auth"),
            (
                "techaro.lol-anubis-cookie-verification-347ddb4a",
                "techaro.lol-anubis-auth-347ddb4a",
            ),
            ("shop-cookie-verification", "shop-auth"),
        ],
    )
    def test_a_pass_of_anubis_is_one_and_its_check_is_not(self, log: Path, check: str, given: str):
        """The window waited for a cookie of Cloudflare until the time ran out. The entries are in
        the order of a real log: the check page takes back an old pass and stores its own cookie,
        and the pass comes later, by when that part of the log was read already."""
        passes = window._Passes(log, URL)  # noqa: SLF001
        log.write_text(sent(given, "expire") + stored(name=check), encoding="utf-8")
        assert not passes.seen()
        with log.open("a", encoding="utf-8") as file:
            file.write(sent(check) * 100 + stored(name=given))
        assert passes.seen()

    @pytest.mark.parametrize(
        "entry",
        [
            sent(),
            stored(name="__cf_bm"),
            stored(name="site-auth"),
            # The widget of the check has a site of its own.
            stored(domain="challenges.cloudflare.test"),
            stored(domain=".notsite.test"),
        ],
    )
    def test_nothing_else_is(self, log: Path, entry: str):
        log.write_text(entry, encoding="utf-8")
        assert not window._Passes(log, URL).seen()  # noqa: SLF001

    def test_it_is_read_as_it_grows(self, log: Path):
        # The log gets to forty megabytes while a new profile fetches its components, so it
        # is not read from the start each time. An entry can arrive in two halves.
        passes = window._Passes(log, URL)  # noqa: SLF001
        assert not passes.seen(), "the browser has not written it yet"
        entry = stored()
        with log.open("w", encoding="utf-8") as file:
            file.write(sent() * 100 + entry[:40])
            file.flush()
            assert not passes.seen()
            file.write(entry[40:])
            file.flush()
            assert passes.seen()


class TestTheWindow:
    @pytest.fixture
    def opened(self, monkeypatch: pytest.MonkeyPatch) -> List[Any]:
        found: List[Any] = []

        class Browser:
            pid = 4242
            returncode = None

            def __init__(self, argv: List[str], **_: Any) -> None:
                self.argv = argv
                self.polls = 0
                found.append(self)

            def poll(self) -> Any:
                self.polls += 1
                if self.polls == 3:
                    self.on_third_look()
                return self.returncode

            written = stored() + asked(2) + answered(2)

            def on_third_look(self) -> None:
                log = next(a.split("=", 1)[1] for a in self.argv if a.startswith("--log-net-log="))
                Path(log).write_text(self.written, encoding="utf-8")

            def wait(self, timeout: float = 0) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                pass

        monkeypatch.setattr(window.subprocess, "Popen", Browser)
        monkeypatch.setattr(window, "run_quietly", lambda argv: True)
        monkeypatch.setattr(window, "raise_window", lambda *a: None)
        monkeypatch.setattr(window, "_POLL", 0.0)
        monkeypatch.setattr(window, "_AFTER_PASS", 0.0)
        return found

    def test_it_closes_once_the_check_was_passed(self, opened: List[Any], tmp_path: Path):
        visit = window.wait_for_person(
            "/x", URL, tmp_path, task="Pass it.", timeout=60, until_passed=True
        )
        assert visit.let_in is True
        assert opened[0].returncode == 0
        assert 3 <= opened[0].polls < 10

    def test_it_stays_open_while_the_site_asks_again(
        self, opened: List[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Found live: it closed on the cookie, two seconds before the site showed its box again,
        and whoever was clicking had the window taken away with the check still to do."""
        again = stored() + asked(2) + answered(2, 403, check=True)
        monkeypatch.setattr(window.subprocess.Popen, "written", again)
        visit = window.wait_for_person(
            "/x", URL, tmp_path, task="Pass it.", timeout=0.05, until_passed=True
        )
        assert visit.let_in is False
        assert opened[0].polls > 3, "it was open until the time ran out"

    def test_a_window_without_a_log_says_nothing_of_the_site(
        self, opened: List[Any], tmp_path: Path
    ):
        # Closed before the browser wrote one. The caller is left with the names of the cookies.
        visit = window.wait_for_person(
            "/x", URL, tmp_path, task="Pass it.", timeout=0, until_passed=True
        )
        assert visit.let_in is None

    def test_a_sign_in_is_not_judged(self, opened: List[Any], tmp_path: Path):
        visit = window.wait_for_person("/x", URL, tmp_path, task="Sign in.", timeout=0)
        assert visit == window.Visit()

    def test_nothing_is_attached_to_it(self, opened: List[Any], tmp_path: Path):
        window.wait_for_person("/x", URL, tmp_path, task="Pass it.", timeout=60, until_passed=True)
        argv = opened[0].argv
        assert not any("remote-debugging" in part or "headless" in part for part in argv)
        assert argv[-1] == URL

    def test_a_sign_in_writes_no_log(self, opened: List[Any], tmp_path: Path):
        # Passing the check is where a sign-in starts, not where it ends.
        window.wait_for_person("/x", URL, tmp_path, task="Sign in.", timeout=0)
        assert not any("net-log" in part for part in opened[0].argv)

    def test_the_person_is_told_what_it_is_for(
        self, opened: List[Any], tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        # At the level that an application which configures no logging still prints.
        window.wait_for_person("/x", URL, tmp_path, task="Pass it.", timeout=0)
        assert "opened for www.site.test. Pass it." in caplog.text
        assert caplog.records[0].levelname == "WARNING"

    def test_cancelling_closes_it(self, opened: List[Any], tmp_path: Path):
        cancelled = threading.Event()
        cancelled.set()
        with pytest.raises(Aborted):
            window.wait_for_person("/x", URL, tmp_path, task="", timeout=60, signal=cancelled)
        assert opened[0].returncode == 0
