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


def stored(domain: str = ".site.test", name: str = "cf_clearance") -> str:
    """The entry Chrome 159 writes when it stores a cookie, copied from a real log."""
    params = {
        "domain": domain,
        "httponly": True,
        "is_persistent": True,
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


def sent(name: str = "cf_clearance", operation: str = "send") -> str:
    """The entry for a request that does or does not carry it."""
    params = {"domain": "site.test", "name": name, "operation": operation, "status": "EXCLUDE"}
    return json.dumps({"params": params, "type": 580}, separators=(",", ":")) + ",\n"


class TestReadingTheLog:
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

            def on_third_look(self) -> None:
                log = next(a.split("=", 1)[1] for a in self.argv if a.startswith("--log-net-log="))
                Path(log).write_text(stored(), encoding="utf-8")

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
        window.wait_for_person("/x", URL, tmp_path, task="Pass it.", timeout=60, until_passed=True)
        assert opened[0].returncode == 0
        assert 3 <= opened[0].polls < 10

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
