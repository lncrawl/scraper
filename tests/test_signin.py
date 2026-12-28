"""Signing in by hand: the window that is opened, when it is over, and what is left behind.

No browser is launched here. The window and the hidden browser that reads the cookies are
both stubbed, which leaves what this module decides: that nothing is attached to the
window, which cookies come back, and that the profile is gone afterwards in every case.
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from scraper import signin, window
from scraper.browser import WEBRTC_FLAG, BrowserCookie
from scraper.exceptions import Aborted, NotAWebAddress, TierUnavailable
from scraper.signin import sign_in
from scraper.wire import ProtocolError

CHROME = "/usr/bin/chrome"


class Window:
    """A browser window that a person closes after it was looked at *looks* times."""

    def __init__(self, argv: List[str], looks: Optional[int]) -> None:
        self.argv = argv
        self.pid = 4242
        self.looks = looks
        self.returncode: Optional[int] = None
        self.asked = False
        self.killed = False
        self.stubborn = False

    def poll(self) -> Optional[int]:
        if self.returncode is None and self.looks is not None:
            if self.looks <= 0:
                self.returncode = 0
            self.looks -= 1
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        if self.stubborn and not self.killed:
            raise subprocess.TimeoutExpired("chrome", timeout or 0)
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.asked = True

    def kill(self) -> None:
        self.killed = True


@pytest.fixture
def stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, Any]:
    """Both browsers stubbed. `looks` and `cookies` script them, the rest is what happened."""
    seen: Dict[str, Any] = {
        "looks": 1,
        "stubborn": False,
        "cookies": [BrowserCookie(".site.test", "token", "secret", 0.0)],
        "windows": [],
        "readers": [],
        "raised": [],
    }

    def popen(argv: List[str], **_: Any) -> Window:
        opened = Window(argv, seen["looks"])
        opened.stubborn = seen["stubborn"]
        seen["windows"].append(opened)
        return opened

    class Reader:
        def __init__(self, executable: str, **options: Any) -> None:
            seen["readers"].append({"executable": executable, **options})
            # A profile can only be read once the browser that had it open is gone.
            assert seen["windows"][-1].returncode is not None

        def stored_cookies(self) -> List[BrowserCookie]:
            if isinstance(seen["cookies"], Exception):
                raise seen["cookies"]
            return seen["cookies"]

        def local_storage(self, url: str) -> Dict[str, str]:
            seen["storage_of"] = url
            return {"oidc.user": '{"access_token": "secret"}'}

        def version(self) -> Dict[str, Any]:
            return {"userAgent": "Mozilla/5.0 HeadlessChrome/159.0.0.0"}

        def close(self) -> None:
            seen["readers"][-1]["closed"] = True

    def mkdtemp(prefix: str) -> str:
        path = tmp_path / f"{prefix}1"
        path.mkdir()
        (path / "Cookies").write_text("a session", encoding="utf-8")
        seen["profile"] = path
        return str(path)

    def ask(argv: List[str]) -> bool:
        seen["windows"][-1].asked = True
        seen["asked_with"] = argv
        return True

    monkeypatch.setattr(window.subprocess, "Popen", popen)
    monkeypatch.setattr(signin, "ChromeBackend", Reader)
    monkeypatch.setattr(window.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(window, "run_quietly", ask)
    monkeypatch.setattr(signin, "has_display", lambda: True)
    monkeypatch.setattr(window, "raise_window", lambda *a: seen["raised"].append(a))
    monkeypatch.setattr(window, "_POLL", 0.0)
    monkeypatch.setattr(window, "_DISCARD_WAIT", 0.0)
    return seen


class TestTheWindow:
    def test_nothing_is_attached_to_it(self, stage: Dict[str, Any]):
        """Found live. With the debugging pipe attached, Cloudflare's verification started
        over every time the person passed it, and the site never let them sign in."""
        sign_in("https://site.test/login", executable=CHROME)
        argv = stage["windows"][0].argv
        assert argv[0] == CHROME
        assert argv[-1] == "https://site.test/login"
        assert not any("remote-debugging" in part or "headless" in part for part in argv)

    def test_no_flag_that_chrome_warns_about(self, stage: Dict[str, Any]):
        # Chrome shows a bar across the window for it, above the password being typed.
        sign_in("https://site.test/", executable=CHROME)
        assert not any("AutomationControlled" in part for part in stage["windows"][0].argv)

    def test_it_never_opens_the_profile_of_whoever_uses_the_machine(self, stage: Dict[str, Any]):
        sign_in("https://site.test/", executable=CHROME)
        assert f"--user-data-dir={stage['profile']}" in stage["windows"][0].argv

    def test_a_proxy_is_used_by_both_browsers(self, stage: Dict[str, Any]):
        sign_in("https://site.test/", executable=CHROME, proxy="socks5h://127.0.0.1:9050")
        flag = "--proxy-server=socks5://127.0.0.1:9050"
        assert flag in stage["windows"][0].argv
        assert flag in stage["readers"][0]["flags"]
        # Without it a page can learn the address the proxy is there to hide.
        assert WEBRTC_FLAG in stage["windows"][0].argv

    def test_it_is_brought_to_the_front_once(
        self, stage: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(window, "_RAISE_AFTER", 0.0)
        stage["looks"] = 5
        sign_in("https://site.test/", executable=CHROME)
        assert stage["raised"] == [(CHROME, 4242)]

    def test_the_log_names_the_site_and_not_the_whole_address(
        self, stage: Dict[str, Any], caplog: pytest.LogCaptureFixture
    ):
        # An address to sign in at can carry a one-time code.
        sign_in("https://site.test/login?code=one-time", executable=CHROME)
        assert "site.test" in caplog.text
        assert "one-time" not in caplog.text
        assert "secret" not in caplog.text


class TestWhenItIsOver:
    def test_closing_the_window_ends_it(self, stage: Dict[str, Any]):
        assert sign_in("https://site.test/", executable=CHROME) == {"token": "secret"}
        assert not stage["windows"][0].asked

    def test_an_application_can_say_the_person_has_finished(self, stage: Dict[str, Any]):
        """On macOS the browser goes on running after its last window has closed."""
        stage["looks"] = None
        done = threading.Event()
        done.set()
        assert sign_in("https://site.test/", executable=CHROME, done=done) == {"token": "secret"}
        assert stage["windows"][0].asked
        assert not stage["windows"][0].killed

    def test_a_window_forgotten_open_still_gives_its_login(self, stage: Dict[str, Any]):
        stage["looks"] = None
        assert sign_in("https://site.test/", executable=CHROME, timeout=0.0) == {"token": "secret"}
        assert stage["windows"][0].asked

    def test_windows_is_asked_and_not_forced(
        self, stage: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ):
        # `/F`, like `terminate` there, loses the cookies the browser had not written yet.
        monkeypatch.setattr(window.sys, "platform", "win32")
        stage["looks"] = None
        sign_in("https://site.test/", executable=CHROME, timeout=0.0)
        assert stage["asked_with"][0].endswith("taskkill.exe")
        assert stage["asked_with"][1:] == ["/PID", "4242"]

    def test_a_browser_that_will_not_close_is_killed(self, stage: Dict[str, Any]):
        stage["looks"], stage["stubborn"] = None, True
        sign_in("https://site.test/", executable=CHROME, timeout=0.0)
        assert stage["windows"][0].killed

    def test_cancelling_closes_the_window_and_reads_nothing(self, stage: Dict[str, Any]):
        stage["looks"] = None

        class Later:
            looks = 3

            def is_set(self) -> bool:
                self.looks -= 1
                return self.looks < 0

        with pytest.raises(Aborted):
            sign_in("https://site.test/", executable=CHROME, signal=Later())
        assert stage["windows"][0].asked
        assert stage["readers"] == []
        assert not stage["profile"].exists()


class TestTheCookies:
    def test_only_those_of_the_site_come_back(self, stage: Dict[str, Any]):
        stage["cookies"] = [
            BrowserCookie(".site.test", "token", "secret", 0.0),
            BrowserCookie("www.site.test", "view", "1", 0.0),
            BrowserCookie(".accounts.test", "token", "someone else's", 0.0),
        ]
        found = sign_in("https://www.site.test/", executable=CHROME)
        assert found == {"token": "secret", "view": "1"}

    def test_a_window_closed_at_once_is_no_error(self, stage: Dict[str, Any]):
        # Only the caller knows which cookie would have been the login.
        stage["looks"], stage["cookies"] = 0, []
        assert sign_in("https://site.test/", executable=CHROME) == {}

    def test_they_are_read_hidden_and_from_the_same_profile(self, stage: Dict[str, Any]):
        sign_in("https://site.test/", executable=CHROME)
        reader = stage["readers"][0]
        assert reader["headless"] is True
        assert reader["profile_dir"] == stage["profile"]
        assert reader["closed"]


class TestTheClearance:
    """What a site that checks its visitors gave the person before they signed in."""

    def test_it_comes_back_without_the_login(self, stage: Dict[str, Any]):
        # It goes on to serve every request to the site, and those can be somebody else's.
        ends = time.time() + 3600
        stage["cookies"] = [
            BrowserCookie(".site.test", "token", "secret", 0.0),
            BrowserCookie(".site.test", "cf_clearance", "passed", ends),
        ]
        clearance = sign_in("https://www.site.test/", executable=CHROME).clearance
        assert clearance is not None
        assert clearance.cookies == {"cf_clearance": "passed"}
        assert clearance.expires_at == ends
        # The browser that reads it is hidden, and the one that earned it was not.
        assert clearance.user_agent == "Mozilla/5.0 Chrome/159.0.0.0"

    def test_a_pass_of_anubis_comes_back_without_the_login_too(self, stage: Dict[str, Any]):
        ends = time.time() + 604800
        stage["cookies"] = [
            BrowserCookie(".site.test", "site-auth", "secret", 0.0),
            BrowserCookie("www.site.test", "anp-anubis-auth", "passed", ends),
            BrowserCookie("www.site.test", "anp-anubis-cookie-verification", "x", ends - 600000),
        ]
        clearance = sign_in("https://www.site.test/", executable=CHROME).clearance
        assert clearance is not None and clearance.cleared
        assert clearance.cookies == {"anp-anubis-auth": "passed"}
        assert clearance.expires_at == ends

    def test_a_site_that_checked_nobody_gave_none(self, stage: Dict[str, Any]):
        # This one arrives with the challenge page, so it says nothing about passing it.
        stage["cookies"].append(BrowserCookie(".site.test", "__cf_bm", "x", 0.0))
        assert sign_in("https://site.test/", executable=CHROME).clearance is None


class TestTheLocalStorage:
    def test_it_comes_back_beside_the_cookies(self, stage: Dict[str, Any]):
        found = sign_in("https://www.site.test/login", executable=CHROME, local_storage=True)
        assert found.local_storage == {"oidc.user": '{"access_token": "secret"}'}
        assert found == {"token": "secret"}
        assert stage["storage_of"] == "https://www.site.test/login"
        assert not stage["profile"].exists()

    def test_it_is_read_only_when_asked_for(self, stage: Dict[str, Any]):
        # Reading it opens a page, which the cookies do not need.
        assert sign_in("https://site.test/", executable=CHROME).local_storage == {}
        assert "storage_of" not in stage


class TestTheProfile:
    def test_it_is_deleted(self, stage: Dict[str, Any]):
        sign_in("https://site.test/", executable=CHROME)
        assert not stage["profile"].exists()

    def test_it_is_deleted_when_the_cookies_cannot_be_read(self, stage: Dict[str, Any]):
        stage["cookies"] = ProtocolError("the browser did not answer")
        with pytest.raises(ProtocolError):
            sign_in("https://site.test/", executable=CHROME)
        assert stage["readers"][0]["closed"]
        assert not stage["profile"].exists()

    def test_a_file_still_open_is_tried_again(
        self, stage: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ):
        """On Windows the browser's helpers hold files for a moment after it has closed."""
        delete = window.shutil.rmtree
        tries: List[Path] = []

        def busy_twice(path: Path, ignore_errors: bool = False) -> None:
            tries.append(path)
            if len(tries) > 2:
                delete(path, ignore_errors=ignore_errors)

        monkeypatch.setattr(window.shutil, "rmtree", busy_twice)
        sign_in("https://site.test/", executable=CHROME)
        assert len(tries) == 3
        assert not stage["profile"].exists()

    def test_one_that_stays_is_reported(
        self,
        stage: Dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        monkeypatch.setattr(window.shutil, "rmtree", lambda *a, **k: None)
        sign_in("https://site.test/", executable=CHROME)
        assert str(stage["profile"]) in caplog.text


class TestRefusals:
    @pytest.mark.parametrize(
        "url", ["file:///etc/passwd", "--headless", "javascript:1", "https://"]
    )
    def test_only_a_web_address_reaches_the_command_line(self, stage: Dict[str, Any], url: str):
        with pytest.raises(NotAWebAddress):
            sign_in(url, executable=CHROME)
        assert stage["windows"] == []

    def test_a_server_has_nobody_to_show_a_window_to(
        self, stage: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(signin, "has_display", lambda: False)
        with pytest.raises(TierUnavailable, match="no screen"):
            sign_in("https://site.test/", executable=CHROME)
        assert stage["windows"] == []

    def test_no_browser_is_said_plainly(
        self, stage: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(signin, "pick_chromium", lambda: None)
        with pytest.raises(TierUnavailable, match="no Chromium-family browser"):
            sign_in("https://site.test/")

    def test_a_proxy_with_credentials_is_refused_before_a_window_opens(self, stage: Dict[str, Any]):
        # Leaving them out would sign in from another address than the one asked for.
        with pytest.raises(TierUnavailable, match="cannot send them"):
            sign_in("https://site.test/", executable=CHROME, proxy="socks5://key:pw@127.0.0.1:9050")
        assert stage["windows"] == []
