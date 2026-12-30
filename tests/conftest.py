"""Shared fixtures.

Tests are offline and fast, and the seam that makes that possible is
:class:`FakeTransport`. The previous suite mocked at the HTTP-adapter level, which
tied it to one client; the pipeline now talks to a two-method transport, so a fake
is a dozen lines and covers every tier.

Anything that sleeps is turned off here rather than in each test. Pacing is drawn
from a distribution with a long tail on purpose, so a suite that honoured it would
be slow and occasionally very slow.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
import requests
from requests.cookies import RequestsCookieJar
from requests.structures import CaseInsensitiveDict

import scraper.bidi
import scraper.cdp
from scraper import PacingPolicy, ScraperConfig
from scraper.transport import Transport


class Interloper:
    """Runs *act* on another thread, once, in the middle of whatever calls it.

    Two threads meeting inside one short loop happens about never in a test and now and
    then in a long crawl, so the meeting is arranged. Code that holds a lock there keeps
    the other thread waiting: the pause runs out, and :meth:`finish` sees it get its turn.
    """

    def __init__(self, act: Callable[[], Any]) -> None:
        self.errors: List[BaseException] = []
        self._act = act
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.called = False

    def _run(self) -> None:
        try:
            self._act()
        except BaseException as exc:  # noqa: BLE001 - reported by finish()
            self.errors.append(exc)

    def __call__(self) -> None:
        if not self.called:
            self.called = True
            self._thread.start()
            self._thread.join(0.2)

    def finish(self) -> None:
        assert self.called, "the code under test never reached the interruption"
        self._thread.join(5)
        assert not self._thread.is_alive(), "the other thread never got its turn"
        assert self.errors == []


def make_response(
    status: int = 200,
    body: str = "ok",
    *,
    url: str = "https://example.com/",
    headers: Optional[Dict[str, str]] = None,
    request_headers: Optional[Dict[str, str]] = None,
) -> requests.Response:
    """A ``requests.Response`` built by hand, with no transport involved."""
    response = requests.Response()
    response.status_code = status
    response._content = body.encode("utf-8")
    response.url = url
    response.encoding = "utf-8"
    response.headers = CaseInsensitiveDict(headers or {"content-type": "text/html"})
    prepared = requests.PreparedRequest()
    prepared.method = "GET"
    prepared.url = url
    prepared.headers = CaseInsensitiveDict(request_headers or {})
    response.request = prepared
    return response


Handler = Callable[[str, str, Dict[str, Any]], requests.Response]


class FakeTransport(Transport):
    """Records what was asked for and replies from a scripted queue.

    Args:
        replies: Responses to return in order. The last one repeats once the queue
            is drained, so a test that only cares about the first exchange does not
            have to pad the list.
        handler: Overrides *replies* entirely when given, for tests that need to
            answer differently per URL.
    """

    name = "fake"

    def __init__(
        self,
        replies: Optional[List[requests.Response]] = None,
        *,
        handler: Optional[Handler] = None,
    ) -> None:
        self.replies = list(replies or [])
        self.handler = handler
        self.calls: List[Tuple[str, str, Dict[str, Any]]] = []
        self._jar = RequestsCookieJar()
        self.closed = False

    def send(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append((method.upper(), url, kwargs))
        if self.handler is not None:
            return self.handler(method, url, kwargs)
        if not self.replies:
            return make_response(url=url)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return reply

    @contextmanager
    def stream(
        self, method: str, url: str, **kwargs: Any
    ) -> Iterator[Tuple[requests.Response, Iterator[bytes]]]:
        response = self.send(method, url, **kwargs)
        yield response, iter((response.content,))

    @property
    def cookies(self) -> RequestsCookieJar:
        return self._jar

    def set_cookie(self, name: str, value: str, *, domain: str = "", path: str = "/") -> None:
        self._jar.set(name, value, domain=domain, path=path)

    def clear_cookies(self, domain: str = "") -> None:
        self._jar.clear()

    def close(self) -> None:
        self.closed = True

    # -- assertions helpers ----------------------------------------------------------

    @property
    def urls(self) -> List[str]:
        return [url for _, url, _ in self.calls]

    def headers_of(self, index: int = 0) -> Dict[str, str]:
        return dict(self.calls[index][2].get("headers") or {})

    def proxies_of(self, index: int = 0) -> Optional[Dict[str, str]]:
        return self.calls[index][2].get("proxies")


# Shaped after what real interstitials actually send: the orchestrate path carries the
# `/h/` segment, which is what distinguishes a challenge from the detections script
# Cloudflare injects into ordinary pages.
CHALLENGE_BODY = """<!doctype html><html><head><title>Just a moment...</title></head>
<body><div id="cf-wrapper"><script>window._cf_chl_opt={cvId:"3"}</script>
<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=a1"></script>
</body></html>"""

# A page that was served normally but carries the injected detections script. Anything
# that reads this as a challenge is wrong about a page it already has.
SERVED_WITH_JSD = """<!doctype html><html><head><title>Chapter 12</title>
<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></head>
<body><h1>Chapter 12</h1><p>Real content.</p></body></html>"""

BLOCK_BODY = """<!doctype html><html><body><h1>Access denied</h1>
<span class="cf-error-code">1020</span><p>Error 1020</p></body></html>"""

TURNSTILE_BODY = """<!doctype html><html><body>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>
<div class="cf-turnstile" data-sitekey="0x4"></div>
<script>window.__cf_chl_ = 1</script></body></html>"""

# Saved from a site running Anubis 1.25.0, which sent it with a 200. Shortened, with the
# visitor's address and the random data replaced.
ANUBIS_BODY = """<!doctype html><html lang="en"><head>\
<title>Making sure you&#39;re not a bot!</title>\
<link rel="stylesheet" href="/.within.website/x/xess/xess.min.css?cachebuster=1.25.0">\
<meta name="robots" content="noindex,nofollow">\
<script id="anubis_version" type="application/json">"1.25.0"
</script><script id="anubis_challenge" type="application/json">\
{"rules":{"algorithm":"fast","difficulty":2},"challenge":{"metadata":{"X-Real-Ip":"203.0.113.7"},\
"method":"fast","randomData":"00ff","difficulty":2,"spent":false}}
</script><script id="anubis_base_prefix" type="application/json">""
</script></head><body id="top"><main>\
<h1 id="title" class="centered-div">Making sure you&#39;re not a bot!</h1>\
<p id="status">Loading...</p>\
<script async type="module" src="/.within.website/x/cmd/anubis/static/js/main.mjs"></script>\
<footer><p>Protected by <a href="https://github.com/TecharoHQ/anubis">Anubis</a></p></footer>\
</main></body></html>"""

# Saved from a site on 29 December 2026, which sent it with a 401. Shortened, with the path of
# the script and the nonce replaced.
STACKPROTECT_BODY = """<!DOCTYPE html>
<html lang="en" data-bs-theme="light">
    <head>
            <meta name="robots" content="noindex,nofollow">
            <meta http-equiv="refresh" content="360">
            <title>Security Verification</title>
            <script id="sp_challenge_script" data-cfasync="false" nonce="0a1b" \
src="/.stackprotect/1234567-00ff-00ff/script"></script>
</head>
<body>
    <noscript><p>Please enable JavaScript and cookies to continue.</p></noscript>
    <p id="sp_status">To access this website, please wait while we complete a security check.</p>
    <form action="" method="post" id="sp_form">
        <input type="hidden" id="sp_proof" name="sp_proof" value="">
    </form>
</body>
</html>"""

# Saved from a site on 31 December 2026, which sent it with a 503 to one address of five. The
# pictures are gone and the tokens replaced, and the style is as long as it was: what the page
# weighs is why its title did not count.
VISIT_BLOCKER_BODY = (
    """<script>document.cookie = "browser_check=v1:0.00ff; path=/; max-age=86400";</script>\
<!DOCTYPE html>
<html>
<head>
	<title>Just a moment...</title>
	<style>"""
    + "." * 34_000
    + """</style>
</head>
<body>
	<div class="vb-custom-page">
		<form method="post" autocomplete="off">
			<input type="hidden" name="fp" id="vb-fp" value="">
			<input type="hidden" name="vb_challenge" value="00ff.00ff">
			<input type="hidden" name="vb_custom_captcha_id" value="00ff">
			<canvas id="vb-custom-captcha-target" width="90" height="90"></canvas>
			<p id="vb-custom-captcha-instruction">If you are human, click on the similar image</p>
			<p class="vb-custom-captcha-attempts">You have 2 attempts left</p>
			<button type="submit" name="vb_custom_captcha_answer" value="00ff">
				<img src="/visit.blocker/assets/img/custom-captcha/3.jpg" alt="" width="90">
			</button>
		</form>
	</div>
</body>
</html>"""
)

# Each asks for something else that only a person gives, and names the product to be told.
PERSON_CHECKS = {
    "Visit Blocker": VISIT_BLOCKER_BODY,
    "hCaptcha": '<html><script src="https://js.hcaptcha.com/1/api.js"></script></html>',
    "reCAPTCHA": '<html><script src="https://www.google.com/recaptcha/api.js"></script></html>',
    "DataDome": '<html><iframe src="https://geo.captcha-delivery.com/captcha/?cid=x"></iframe></html>',
    "PerimeterX": "<html><div id='px-captcha'></div>Press &amp; Hold to confirm</html>",
}


@pytest.fixture(autouse=True)
def assume_a_desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the display the solvers see, so the runner's own desktop decides nothing.

    A solver is only ``interactive``, and only opens a window, where ``has_display()``
    says somebody would see it — true on macOS and Windows, false on a Linux CI runner
    with no ``DISPLAY``. Left ambient, every headed and ``auto`` expectation passes on a
    developer's machine and fails in CI. Tests wanting the other answer patch the same
    name back to false; ``scraper.browser.has_display`` is left alone, since the tests
    for the detection itself call it directly.
    """
    for module in (scraper.bidi, scraper.cdp):
        monkeypatch.setattr(module, "has_display", lambda: True)


@pytest.fixture
def fast_pacing() -> PacingPolicy:
    """Pacing with every wait removed. Every test that fetches needs this."""
    return PacingPolicy(interval=0.0, floor=0.0, warmup=False, pause_chance=0.0)


@pytest.fixture
def fast_config(fast_pacing: PacingPolicy) -> ScraperConfig:
    """A config that touches neither the network nor the clock nor the disk.

    ``remember=False`` matters: the memory store defaults to a real path, and a
    suite that wrote to it would leak learned state between tests and into the
    developer's cache directory.
    """
    return ScraperConfig(
        transport=FakeTransport(),
        pacing=fast_pacing,
        remember=False,
        guard_topic=False,
        raise_for_status=False,
    )


@pytest.fixture
def make_config(fast_pacing: PacingPolicy):
    """Build a config with overrides, keeping the offline defaults."""

    def build(**overrides: Any) -> ScraperConfig:
        base: Dict[str, Any] = {
            "transport": FakeTransport(),
            "pacing": fast_pacing,
            "remember": False,
            "guard_topic": False,
            "raise_for_status": False,
        }
        base.update(overrides)
        return ScraperConfig(**base)

    return build


def json_body(payload: Any) -> str:
    return json.dumps(payload)
