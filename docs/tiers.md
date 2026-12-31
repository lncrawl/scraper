# The escalation ladder

A **tier** is one capability set: a way of getting a page that can pass some subset of the
layers at some cost. A **capability** (`scraper.Capability`) describes a tier as
`{name, cost, reach, sidesteps}`, where `reach` is the layers it can pass.

The ladder is walked on evidence, not climbed by default. `scraper.Planner` picks the
cheapest capability whose reach covers whatever is actually binding, which is why a site
that only needs a header profile never pays for a browser launch, and a site that needs the
browser does not spend fifty failed requests discovering that.

| Tier | Cost | Reach | Enabled by |
| --- | --- | --- | --- |
| `archive` | free | everything, but stale | `ScraperConfig.archive=True` |
| `direct` | one HTTP request | layers 2–5, 11, 12, 16 | always |
| `named` | one HTTP request | none; goes around layer 9 | `ScraperConfig.app_name=…` |
| `clearance` | a browser launch | adds 6, 7, 9, 10, 13 | `ScraperConfig.browser=…` |
| `managed` | money, per request | everything reachable | `ScraperConfig.managed=…` |

Costs are relative and only used for ordering; the gaps reflect real cost, so a browser
launch is orders of magnitude above an HTTP request rather than one tick. The exact reach
sets live in `scraper.planner.default_capabilities`.

A capability can also name layers it `sidesteps`: ones it cannot pass and may not be asked
about. Where a challenge of such a layer binds, a tier that sidesteps it is tried once if it
costs less than the tier that passes it, and only after a tier that the layer does test has
been asked. See [`named`](#named-a-name-of-your-own).

Two things no tier claims: layers 18 and 19. A reach set that listed them would make the
planner offer a stronger tier for something no tier can do.

## Before any browser: look for the data

A page that fills itself in with JavaScript usually asks an API for its content. Open the site
in your own browser, look at the requests in the network panel, and fetch that address with
`get_json`. It is cheaper than a browser launch, it does not break when the page is redesigned,
and it often answers on the `direct` tier. Try this before `render()` or `clearance`.

## `direct` — the baseline

An impersonated HTTP request on a held identity. This should handle the majority of
protected sites, and that is a consequence of the model rather than optimism: layers 2–5 are
separate checks that one faithful transport profile answers in a single call, and the lighter
enforcement tiers read the same artifacts.

It deliberately does nothing clever on failure. It sends what it was told to send and returns
what came back; deciding whether the answer means rotate, slow down or launch a browser
belongs to the planner, which can see the history.

Two things it does *not* do, both of which the previous generation of this library did:

- **No cipher rotation.** Reordering the cipher list per request does not produce a browser
  fingerprint, it produces an unstable one — and an unstable TLS fingerprint invalidates any
  clearance bound to it, so the feature actively breaks the layer above.
- **No header randomisation.** Header *order* is read, not just header values. A profile
  emits a complete, correctly ordered set; writing over it with a hand-assembled dictionary
  is how a client ends up claiming to be Chrome with Python's header order.

`scraper.identity.OVERRIDABLE` is the enforcement: the identity may replace values a profile
already sends and may not add headers of its own. Request-specific headers you pass to
`fetch` are not filtered — `Accept` for a JSON endpoint and `Referer` for a navigation are
legitimate — but they land wherever the transport places additions, which is a bounded
imperfection worth accepting over a navigation with no provenance.

## `named`: a name of your own

Off unless you set `ScraperConfig.app_name`, for example `"shelf-sync/2.1"`. It is one request
through a plain client that imitates nothing, with that name as the whole `User-Agent`. No
referrer, no fetch metadata, no client hints and never a clearance: those belong to a browser, and
over a connection that is plainly Python's they are a contradiction for a site to find.

It passes no layer. It is there because some sites challenge only a client that claims to be a
browser. Anubis is the plain case: its default rule challenges a name that contains `Mozilla` and
lets the rest by. On a site that is not known yet, the order is:

1. The browser profile. Over six rounds of 228 live sites it was served by 0.4 to 3.4 operators
   in a hundred more than a name alone, and at five of the largest sites a name was served only
   about half the time from a data centre.
2. If the profile gets a challenge page (layer 9), the same page once under your name. The name
   was served at 4 of the 35 operators that had challenged the profile: two of them run Anubis,
   one is behind Cloudflare and one is a blog host reached through Tor.
3. Whatever the name gets other than the page, the browser, as before. That one request is not
   counted against `max_attempts`.

After a plain `403` the name is not tried. It was served at none of 26 operators there, which
a test cannot tell apart from 4 of 35, so the rule is one of cost and not a finding. Nor is it
tried for Turnstile, which sits inside a page that has already been served.

**A site that served the name is remembered**, and asked under the name first from then on.
There a `404`, a rate limit or a server error is the answer to the request, as it would be
for the profile. If the site refuses or challenges the name, the profile is asked next and
the browser after it, and a site that then serves the profile is forgotten as one for the name.

**What it sends and what it does not:**

- Only a `GET` or a `HEAD`. A form is never sent a second time under another client.
- No cookie that a site set for the profile, and never a clearance: `set_cookie("cf_clearance", value)`
  goes to the profile alone.
- The `Accept` that `get_soup` and `get_image` add is a browser's, so it is left out. A header
  you pass yourself is kept.
- It leaves by the proxy of the request, and otherwise by `HTTP_PROXY` and `HTTPS_PROXY`. The
  proxy that the operating system is set to is not used, since the profile does not use it either.

`ScraperConfig.named_transport` hands in the client to use. If you pass a transport of your
own to `Scraper(transport=...)` and no `named_transport`, there is no `named` tier, and a
warning says so: the library would otherwise open a connection that your transport knows
nothing about.

Choose a name of your own. The figures above are for names that were on no list, and a name is
one string to refuse: one that many unwelcome clients send can be listed at any time. `app_name`
is rejected if it claims to be a browser (`Mozilla`, or a token such as `Chrome/126`) or a crawler
that sites check by address (`Googlebot`), if it is longer than 256 characters, or if it is not
printable ASCII. A warning is logged if it holds a text that sites challenge by itself, such as
`crawler`, `curl/` or `python-requests`.

## `clearance` — solve once, reuse many

A challenge result is not portable. It is bound to the address, User-Agent and TLS
fingerprint that earned it, so the browser and the requests that follow are one identity and
the solve is an expensive way of upgrading it.

Which is why this tier does not own a transport. It owns a *solver* and delegates every
actual request to `direct`. The alternative shape — a browser tier that fetches pages itself
— both wastes a browser on pages that no longer need one and quietly allows the solve and
the fetch to run on different identities.

The failure this structure makes impossible is the usual way the pattern is implemented
wrong: solving on one exit and fetching from another produces a clearance rejected on first
use, which reads as "the solver does not work" and leads to re-solving forever.

**The site decides how long a clearance lasts**, whatever date its cookie carries. One that is
refused after it has worked is dropped and earned again. One that never worked is kept for a
quarter of an hour, because another from the same browser would be refused as well, and every
page would cost a solve. A clearance is saved with what is known about the origin, and the next
process uses it again from the same address.

**A pass is told by the page, not by the name of a cookie.** Anubis lets its operator choose the
name, and DataDome or DDoS-Guard set the same cookies when they turn a visitor away. So the bundled
solvers put the page the browser is on through `diagnose()`, with its real status, and a solve
counts when that is the site's own page. A solver of your own says so with
`SolveResult(..., passed=True)`. Without it, only the cookies of Cloudflare and Anubis are known.

**A pass can belong to the address and leave no cookie.** StackProtect, the check of the hosting
company 20i, [lets the address in for 48 hours](https://docs.20i.com/web-hosting/what-is-stackprotect),
on all the sites it hosts. So a solve with the site's page open counts with an empty jar as well, and
the site is remembered as reached by `direct`. Later requests from that address start no browser, in
this process or the next, until the check comes back. Behind a VPN that moves to another address it can
come back at once.

**One browser answers for every request that is waiting on a site**, in all scrapers of one
`SharedState`. They use what it earned. If it earned nothing they fail with it, so somebody who
closed the window is not shown the next one for each of them.

One solver is bundled: `scraper.CdpSolver`, which drives Chrome over the DevTools protocol
directly and needs nothing outside the standard library, so it works on **every Python this
package supports**. It talks to the browser over a pipe that only the two processes hold, not
over a debugging port: a port on the loopback interface is open to every program and every
user on the machine, and Chrome asks nothing of whoever connects to it.
It replaced a driver library that could not be imported below 3.10 or from 3.14 and was no
better at clearing — 12 hosts to 11 head to head, same median. Anything satisfying the
two-method `scraper.BrowserSolver` protocol plugs in besides — a patched Chromium build, a
Firefox speaking a non-CDP protocol, a paid solving service — and
`scraper.browser.CallableSolver` wraps a plain function for the one-off case.

**`CdpSolver` never enables a CDP domain**, and that is the reason to own the wire rather
than wrap a driver. Eagerly-enabled domains are a known tell, and a general-purpose driver
has to enable them because it cannot know what its caller will ask for next. This one does:
`Runtime.evaluate` and `Page.navigate` are commands, not subscriptions, so neither
`Runtime.enable` nor `Page.enable` is ever sent. Going through a higher-level abstraction —
including Chrome's own WebDriver BiDi, implemented over CDP internally — gives that away.

A solver declares four things about itself. `impersonation` is the profile its clearance
binds to, which `ScraperConfig.profile()` then applies to every request; `interactive` says
a person can reach the window, which buys `interactive_solve_timeout` instead of the
unattended `solve_timeout`; `engine` names the browser binary it drives, which is what
concurrency is bounded per; `cancellable` says that `solve` and `render` take a `signal` and
raise `Aborted` soon after it is set. The bundled solvers do. It is off by default, so a solver
that does not know the argument is never given it, and a cancelled retrieval then ends when
that solver does.

**One browser per engine at a time**, because the limit is a property of the binary and its
profile rather than of this library: past it Firefox refuses `session.new` and Chrome exits,
and both arrive as `the browser exited immediately` — indistinguishable from the site
refusing us, so a survey built on it records working hosts as blocked. A Firefox solve and a
Chrome solve may overlap; two Firefox solves may not. Raise it with `set_browser_slots`.

Two defaults are deliberate and worth not changing:

- **Hidden first, and it costs nothing.** Measured over 46 challenged hosts, headless clears
  all 27 that a headed browser clears. What used to give it away was one substring —
  `HeadlessChrome` in the User-Agent — and the solver strips that itself. The old reason
  given here, a software WebGL renderer, was refuted directly: forcing it changed nothing.
  So a window is worth only the one thing it uniquely provides, a person to finish a
  challenge the solver could not. `mode="auto"` spends the first part of the budget hidden
  and opens a window only if that fails; `mode="headless"` never opens one, which is right
  for a server; `mode="headed"` always does. At a check that only a person can
  answer, described below, the hidden part is ten seconds.
- **A person's window is not driven.** With the debugging pipe attached, a check on a live site
  started over each time a person passed it. In an ordinary window the same person was through in
  12 seconds, and the requests that followed were let in. So the solver starts one with a profile
  of its own and leaves it alone. It learns of the pass from the network log Chrome writes, which
  no page can see, and closes the window then. For Cloudflare and Anubis it goes by the cookie and
  by the answer that follows it. For any other product it goes by the page itself, which the site
  refused in this window and then served. A cookie without an end date is taken from the log too,
  since Chrome forgets those as it closes and a site may keep its pass in one. A check of another
  product that comes with a `200` cannot be told from the page this way: there the window stays
  open until it is closed, and what was earned in it is not used. `render()` still drives the
  window it shows, since what it wants is the page in it, and so does `BidiSolver`.
- **WebRTC kept behind the proxy.** A STUN request reaches the network directly and reports
  the host's real address even when every HTTP request goes through the proxy, which unbinds
  the identity by leaking past it, silently. The flag that stops it is
  `--webrtc-ip-handling-policy=disable_non_proxied_udp`, measured against a real Chrome with
  a proxy set and a STUN server to call: five packets around the proxy without it, none with
  it. The two flags used before 1.12 did nothing of the kind. `--disable-webrtc` is not a
  flag Chrome has, and disabling `WebRtcHideLocalIpsWithMdns` showed pages the machine's
  private address.

What *does* decide it, in a container, is the clock. A container runs on UTC unless told
otherwise, and a browser whose timezone contradicts where its address geolocates reads as
automation: the same browser on the same six challenged hosts cleared **1 of 6 under UTC
and 5 of 6 with `TZ` set to match the exit**. Set it to the zone the traffic appears to
come from. A full set of fonts brought in the sixth, and did nothing without the clock.
That is for Linux. Chrome on Windows reads neither `TZ` nor a command-line switch for the zone,
so the clock there is the machine's.

**From some addresses the check asks for a click, and then nothing unattended passes.** Measured
from one datacentre address, on a site under Under Attack Mode and on four challenged hosts: the
widget showed its box to tick and waited. A hidden browser with the pipe attached, a hidden one
with nothing attached and an ordinary window that nobody touched all ended there, in 40 to 60
seconds each, and a clock that matched the exit changed nothing. A person who ticked the box in
that window was through in 16 seconds. So the figures above hold where the check passes a browser
without asking, and whether it does is decided by the address. A solve that ends this way comes
back with `SolveResult.pending` set, and the error says that the check was still up when the time
ran out. More time does not help. A window for a person does (`mode="auto"`), and so may another
address.

**`CdpSolver(tick=True)` presses that box.** Same site, same address, same hidden browser: with
the pointer moved to the box and pressed over the debugging pipe, the page was open two seconds
later, four times of four, and the request that followed was served to the HTTP client with the
clearance. The box is found from the structure of the page, as the frame from
`challenges.cloudflare.com`, which Cloudflare's own page keeps in a closed shadow root. It is
pressed once the widget has been in one place for four seconds and the check is still up, and
at most twice. A widget of another shape than the usual 300 by 65 is left alone, as are two in
one page. No CDP domain is turned on for it. `render()` does the same on a page that is a check.

It is off by default. Everything else here is a real browser being one, and this answers a
question that the site meant for a person, so whoever runs it decides. Nothing is computed and no
answer is made up: the browser runs the check as it does for anyone. A window that was opened for
a person is still left alone, and is not ticked.

**Some checks want a person and not a click.** Turnstile never asks for more than its box, so a
browser can answer it. A picture to pick, a puzzle to slide or a button to hold is something else,
and nothing here tries to answer one. `Diagnosis.wants_person` names the product whose page asks for
it: hCaptcha, reCAPTCHA, DataDome's captcha, PerimeterX, the captcha of AWS WAF or Visit Blocker.
`SolveResult.wants_person` says the same of a visit that ended there, and so does
`RenderError.wants_person`.

- With `mode="auto"` the hidden browser stays on such a check for ten seconds and not for its whole
  part of the budget, because some of these let a browser through without asking. Then the window
  opens, and the person has the rest.
- With `mode="headless"` the solve fails, and the error names the product and says that it asks for
  something only a person can do. `Blocked.wants_person` has the name for a program.

**A window opens for a check, not for a refusal.** Too many requests, a blocked address, a login or
a server that is down look the same in a window, which leaves by the same address, and hold nothing
to answer. `SolveResult.refusal` is what the browser was shown. A solver of your own can set it, and
the retrieval then waits out a limit where it would have tried the next address. One is opened for a
site that refused the hidden browser itself, and for a limit that comes with a captcha.

It is often the address that is asked. One site showed its pictures to one of five addresses and
served the other four, so another exit may be all it takes.

**`FlareSolverrSolver` hands the visit to a browser somewhere else.** A server image may carry no
Chrome, and one browser can answer for several processes. The solver asks a service over HTTP in
the interface FlareSolverr made common, `POST /v1` with `request.get`, and reads back the cookies
and the User-Agent. Three things decide whether what comes back is of any use:

- **The service has to leave by the address the requests use.** The proxy of the request is sent
  along, so the service must reach it under the same name. Without a proxy the service's address
  has to be this process's own: one machine, or one router.
- **`ok` is not a pass.** FlareSolverr answers `ok` for any page that is not Cloudflare's check, a
  refusal of another product included. So the names of the cookies decide, as with a window that
  nothing is attached to. A service built on this library says more, in `solution.passed` and in
  `pending`, `wantsPerson`, `refusal`, `pageStatus` and `unavailable` on a failure, and then that
  is taken.
- **The User-Agent is the service's**, and the identity is pinned to it as after a local solve.

`interactive` and `tick` are asked of the service once, at its front page, so the tier gives it
the longer budget only where it says that a person can reach its window.
[lncrawl-solver](https://github.com/lncrawl/solver) is such a service: `CdpSolver` behind this
interface, in an image with Chrome in it.

**A browser without WebGL is sent back to the box, however it is pressed.** Measured from one VPN
address on three hosts that show the box. Chrome on a machine without a graphics card, such as a
container, has no WebGL at all. There the site answered every press by storing `cf_clearance`,
waiting two seconds and showing the box again: to the hidden browser, to a window, and to a click
made at the display of a window that nothing drove. From the same address the press passed on a
desktop, with its graphics card and with the card turned off (`--disable-gpu`).

| In the container                                                    | Result       |
| ------------------------------------------------------------------- | ------------ |
| No WebGL, as Chrome starts there                                     | The box again |
| The time zone of the exit, a declared mouse, more fonts              | The box again |
| The connection made by a Linux network stack, not Docker Desktop's   | The box again |
| SwiftShader, Chrome's own software renderer                          | The box again |
| Mesa's software renderer                                             | Passed        |

Mesa needs `libgl1-mesa-dri`, `libegl1` and `libgles2` installed, and two flags on Chrome's
command line, `--use-angle=gl-egl` and `--ignore-gpu-blocklist`. Neither flag brings WebGL up
without the other. With them and nothing else changed, the same container passed on all three
hosts hidden, and on one in a window with a click at its display.

The address decides whether any of this matters. From a second address, a home line, the same
container without WebGL passed on all three hosts, on two after one press and on one without a
box at all. So the renderer was what the site went by only where it already doubted the address.

`CdpSolver` sets the two flags itself, where they are needed and do something. On Linux the
launch that reads the browser's User-Agent also asks it whether it can draw WebGL. If it cannot,
one more launch asks the same with the flags, and they are kept only if the answer changed.
Where it did not, a warning names the three packages, since the failure that follows at a site
names no cause. This costs one browser start more, once for a solver, and none where the browser
has WebGL. `software_gl=True` sets the flags without a look and `software_gl=False` never does. A
renderer chosen in `args` is left alone, and so is a window: only the hidden browser was looked
at. It was tried in a container. On a Linux desktop with a graphics card it was not.

**A site may drop Chrome for saying Linux.** One reset every request of the browser in a container
before it sent a status, which Chrome calls `net::ERR_HTTP2_PROTOCOL_ERROR`. From the same address
it served Chrome on Windows, hidden and in a window, and Firefox on Linux. Then one thing was
changed in the container, Windows for Linux in the User-Agent, and the page opened. So where a
request is dropped in this way, `CdpSolver` asks once more under that name, and remembers the host
until the solver is gone. It is not the name to begin with: `Sec-CH-UA-Platform` and the scripts of
the browser still say Linux, and a check that compares them would find the contradiction. A
`--user-agent` in `args` is left alone.

**The cookie of a pass is not the pass.** In that loop the site stored `cf_clearance` on every
round, with a counter beside it (`cf_chl_rc_ni`), and answered the next request for the page
with the check again (`cf-mitigated: challenge`). Where it let the browser in, the page was asked
for again at once and came back as itself. Two things here went by the cookie and called the
loop a pass. A look at the page in the half second while the new check page was still arriving
found nothing on it that said check, so a page that the browser is still reading is no longer
judged or handed on. And the window for a person closed on the cookie, so it now waits for how
the site answers the next request, and a window that ended on the check brings back nothing.

The browser build matters second. Debian's `chromium` omits the `Google Chrome` brand from
`Sec-CH-UA` and cleared 1 of those 6 even with the clock right — headless, headless with
the User-Agent fixed, or headed under Xvfb alike. Install the browser a real visitor runs;
a virtual display cannot hide a property of the binary.

One browser profile directory per address
(`scraper.browser.profile_dir_for`). Cookie and session age are behavioural signals, so a
profile reused across a run accumulates the history that makes the session look established
— and sharing one between addresses is how a clean exit inherits a burnt one's session.

### The address a browser can be launched with

Held addresses and browsers disagree about credentials. No browser implements SOCKS5
username/password authentication, and userinfo in the proxy flag makes Chrome reject the
whole thing — so `ExitPool.browser_proxy` is asked for the address rather than
`ExitLease.proxies` being reused, and `None` from it means this tier is unavailable rather
than launched.

It matters most for a pool endpoint, whose URL always carries a credential: the SOCKS5
username *is* the session key. Dropping it is worse than failing, because the pool then keys
by client address and the browser leaves by a different instance than the requests that go
on to replay its clearance — which is the dead-on-arrival clearance this whole tier is shaped
to prevent, arrived at from the other direction. tor-pool's answer is one credential-free
listener per instance (`SESSION_PORT_BASE`, which needs its authentication off and therefore
a pool nothing else can reach); it reports the port a session's instance is on, so the
address is asked for rather than computed from a setting only the pool can see.

A pool puts a session on an instance with its first request. A browser can come before any
request, on a site already known to need one or right after a move, so a session that the pool
does not know yet is assigned first.

The port is looked up per solve, not cached against the lease. A solve is a browser launch,
so one request to the pool is free by comparison — and which instance serves a session is not
ours to assume, since draining or quarantining one moves the sessions pinned to it without
telling us.

A pool that has those listeners off offers nothing — and a challenged host is then reported as
unsolvable rather than solved from the wrong address. In a container they also have to be
published: a pool names the port whether or not it can be reached from where the browser is.

### When the browser is refused

A browser that finishes without a clearance has often been refused for its address, so the
scraper goes on to another one and starts a browser there, at most `max_rotations` times. It
does so when no stronger tier is configured. Any other address will do, a Tor exit after a
direct connection included, which is what helps on a machine behind a VPN. Behind a tor-pool
the site is kept off the instances that refused it for `retire_exit_for` seconds.

Each address that does not work costs up to `solve_timeout`, 90 seconds by default. Lower it
if there are several to go through.

A solver that can show a person its window does not move on. Somebody who closed one, or did
not pass the check in it, would be shown the next.

The bundled solver does not synthesise mouse, scroll or keystroke dynamics, so both clear the
control-channel layer and leaves the behavioural one entirely to `scraper.pacing`. That
division is why they are separate modules.

### `render_soup()` — a browser, but not a tier

A solver has a second use, and it is not escalation:

```python
soup = scraper.render_soup(url, wait_for="#chapter-list")
```

Some pages answer 200 with a shell that JavaScript fills in. **Nothing is blocking**, no
layer is binding, and a clearance changes nothing — plain HTTP carrying the cookie returns the
same empty shell. So this is not a rung on the ladder: no diagnosis leads here, because there
is no detection event to diagnose. The caller knows this about the site; the model cannot
infer it.

It goes through the same lease, identity, gate and clock as a fetch, so a render is paced like
any other request and leaves from the address the origin is already held on. What it does
*not* do is touch the tier or the success counters: a page the browser rendered is no evidence
that the HTTP ladder works, and recording it as one would zero the consecutive failures that
promote a diagnosis.

The address is resolved the same way a solve resolves it, so an exit no browser can be
launched with stops a render too. Nothing here is bound to the address afterwards, but the
browser still has to be pointed somewhere, and pointing it past the held address would present
a site being paced as one visitor with a second one.

No solver, or a solver that only solves, raises `TierUnavailable`, which is no claim about the
site. A browser that is not there or does not start raises `SolverUnavailable`.

**A refusal is not handed back as the page.** A browser is refused as a request is, and the page
that says so looks like any other to whoever parses it. So its status and text go through
`diagnose()`, and too many requests, a block or a login raise `Blocked` with the layer, as from
`get()`. The exception is a page with `wait_for` on it: some checks are answered in place, and the
page that opens keeps the status they had. So choose a selector that a refusal in the site's own
layout does not have, which rules out `footer`. A check that stays up is raised the same way.

Where the address may be the reason, the next one is asked, as after a solve that was refused, and
each may cost the whole `timeout`. A solver that can show a person its window stays where it is.

A limit that a browser met is waited out by the pace of the origin alone. The `Retry-After` that
came with it stays unread: only the network domain of the protocol has it, and that is never turned
on during a visit.

Under `public_only` the address is checked before the browser starts and again where the page
ended, because the browser follows redirects and runs the page's script by itself. The bundled
solvers say where they ended by returning a `RenderedPage`, a `str` whose `url` is that
address. A solver of your own that returns a plain `str` is checked only at the start. A
`RenderedPage` also has the `cookies`, `user_agent`, `expires_at` and `status` of the visit, for
a caller that passes the page on together with the pass.

A solve brings back the cookies of the site asked for, and of the host the page ended on only
when that is the same site, such as its `www.` name. The profile holds cookies from every site
it has been used for, so a page that sent the browser elsewhere would otherwise have that
site's cookies, a login among them, filed as this one's clearance.

**Give it a `wait_for`.** Without one the only stand-in for "the page has run" is a fixed
settle interval, which is both slower than necessary and unreliable. With one the wait ends on
evidence, and a selector that never appears raises `RenderError`, with the `status` of the page,
rather than handing back the shell — returning it is the silent failure this exists to prevent, since the caller parses it,
finds nothing, and reports an empty page rather than a problem.

Choosing the selector is the part that takes care: it must name an element that **cannot exist
before the data does**. Measured on one live single-page application: the cards hydrate as
empty skeletons and fill in afterwards, so `a.line-clamp-2` matched at 1.8s with 457
characters of a page that settles at 9538. Where a site has no such element, no selector is
the honest answer and the settle interval is what you have.

A selector is CSS, so a list waits for whichever of its parts shows first:
`wait_for="#chapters, .chapter-list"`. When none does, the `RenderError` says what the page did
hold, so the next selector is chosen and not guessed at a timeout a try:

```text
https://site.test/novel did not render after 90s: #chapter-list never appeared. The page was
titled 'A Novel' and held 1616 characters of text, the most in: li.chapter-item x40 (1590
characters); ul#toc.chapters (1590 characters, 40 children); nav.menu.top (10 characters, 0 children)
```

Elements are named by id and class, those of one name are counted together, and a wrapper is
left out when one element inside it has most of its text. Text that a style hides is counted, so
this says where to look and proves nothing. A challenge that stayed up is not described, and a
solving service describes nothing.

**Look at what the page asked for before parsing what it drew.** Most pages that need a browser
are a shell around an API, and the rendered page says which:

```python
page = scraper.render(url, wait_for="li.chapter-item")
for call in page.calls:
    print(call.status, call.kind, call.url)
# 200 fetch https://site.test/api/chapters?page=1
```

That address is the better source. It is paginated, it has no selectors to go stale, and it
often answers `get_json()` with no browser at all. `calls` has every `fetch` and XHR of the page
up to the moment it was read, in order and once each, from the page's own Resource Timing: no
protocol domain is turned on for it, and a call says its address, its kind and its status, not
its method, headers or body. The status is `0` where the browser does not give it, as for an
answer from another origin. A browser keeps the first 250 resources of a page, so on a very
heavy one a late call can be missing. The addresses were written by the page: fetch one as you
would a link found in it. `calls` is empty after a solving service and after a solver of your own
that returned a plain `str`, which is not the same as a page that asked for nothing.

### `sign_in()` — an account, and not a tier either

Layer 19 reads a secret and no tier claims it. Where you hold an account, this gets the login out
of a browser without anybody copying a cookie by hand:

```python
from scraper import sign_in

cookies = sign_in("https://site.test/login")
token = cookies.get("token")
```

A window opens on the page, somebody signs in and closes it, and the site's cookies come back.
Which of them is the login is yours to know, and a window closed without signing in returns
cookies too, so check for the one you need.

- **Nothing is attached to the window**, for the reason given above. The cookies are read after
  it has closed, by a hidden browser that asks the site for nothing.
- **It runs in a profile of its own**, deleted before the call returns. Your own browser profile
  is neither read nor changed.
- **Pass `done=` when you have a button to put it on**, an event to set when the person has
  finished. On macOS the browser goes on running after its last window has closed, so there
  the call would otherwise wait for them to quit it. `signal=` cancels, and after `timeout`
  seconds the window is closed and read as it is.
- **It needs a screen and a Chromium-family browser**, and raises `TierUnavailable` without
  either. On a server the window would open where nobody is looking.
- **Some sites keep the login in local storage**, most often as a token inside JSON. Pass
  `local_storage=True` and read it from `cookies.local_storage`. It is the storage of the address
  you gave, and another subdomain has its own.
- **A site that checks its visitors lets the person in, and not your requests.** The proof comes back
  as `cookies.clearance`. Give it to `scraper.keep_clearance(url, cookies.clearance)` and they are
  let in too, if they leave by the same address. It holds nothing of the login.
- **What ends with the window is lost**, which is a session cookie or session storage. A site that
  signs people in with one needs its login copied by hand.

It blocks until the person is done, so call it from a thread that can wait.

## `archive` — free, but stale

An archived snapshot is served from a host with no mitigation stack in front of it, usually
as static HTML. Where the content is not time-sensitive this is strictly better than every
other tier: no proxy, no browser, no challenge, no standing to protect.

Off by default for two honest reasons rather than any detection problem: coverage is
incomplete and captures are stale, so the caller has to have said stale is acceptable. Set
`archive_max_age` — a default of "any age" would quietly serve a decade-old page to someone
who asked for the current one.

The response carries the **original** URL, not the archive URL, and the capture timestamp
arrives in the `scraper.tiers.archive.SOURCE_HEADER` response header. That matters for
anything that parses the result: relative links resolved against a `web.archive.org` base
point back into the archive, which silently turns a scrape of a site into a scrape of a
snapshot of a site.

When the archive is down or refuses, that is never reported as the site's answer. The tier
raises `TierUnavailable` and the request moves on to the next tier.

## `managed` — delegation

Against a per-zone composite model that is actively tuned, maintaining a bypass becomes a
standing engineering cost rather than a piece of work with an end. So the last rung is
handing the request to a service, and it is last because it is the only tier that costs
money per request.

No provider is bundled. Their request formats differ, they change, and a wrapper that
guesses wrong fails in a way that looks like the site blocking you. `scraper.tiers.Provider`
is the whole contract:

```python
def provider(method: str, url: str, **options) -> requests.Response: ...
```

It must return the **origin's** status and body. Returning the provider's own status instead
breaks diagnosis: a 200 from the provider wrapping a 403 from the site reads as a successful
scrape of a block page.

`scraper.tiers.http_provider` covers the several services shaped as "GET this endpoint with
the target as a query parameter".

## Promotion

The scoring tiers (11, 12, 14) cannot be told apart from outside. So when a transport profile
keeps being rejected while a stronger tier exists, `Planner.promote_after` consecutive
failures re-attribute the diagnosis to the per-zone composite and escalate. Recurrence is the
only evidence available, and it needs history to be visible at all — which is why
`scraper.memory` counts consecutive failures per origin.

A declared-crawler block is never promoted. That one is about the User-Agent, and no number
of repetitions turns it into a machine-learning verdict.

## Writing a tier

Subclass `scraper.tiers.Tier`, implement `send(call) -> requests.Response`, declare a cost
and an honest reach, and pass an instance in `ScraperConfig.tiers`:

```python
from scraper import Layer, Scraper, ScraperConfig
from scraper.tiers import Call, Tier


class CacheTier(Tier):
    name = "cache"  # what OriginProfile.tier records
    cost = 5  # cheaper than direct, so tried first
    reach = frozenset({Layer.IP_REPUTATION})  # what it can actually get past

    def send(self, call: Call) -> requests.Response: ...


scraper = Scraper(config=ScraperConfig(tiers=[CacheTier()]))
```

Nothing else is needed. The planner sees it through `Tier.capability()` and picks it by cost
like any other rung, `close()` is called with the rest, and the name is refused if it collides
with a built-in one.

**Be honest about `reach`.** The planner treats it as a claim about capability, so an inflated
one sends every retrieval to a tier that cannot help and stops the ladder before the tier that
could. Two claims are enforced rather than trusted: naming one of layers 2–5 names all four
(`layers.expand`, because one impersonating client answers all of them), and naming layer 18
or 19 raises `ConfigError` — those read a secret, and a rung offering one would be offered for
something no rung can do.

Two more attributes exist for a tier that does not say it is a browser, which is what `named`
is. `sidesteps` holds the layers it cannot pass and is not asked about, and layers 18 and 19
are refused there as well. `claims_browser = False` keeps the referrer, the fetch metadata and
the profile's cookies out of its calls. Leave both alone for a tier that imitates a browser.

Two rules:

- Everything a tier needs arrives in the `Call`; anything it learns goes back through the
  return value. A tier that reacts on its own is a tier that rotates a proxy over a pacing
  problem.
- Raise `scraper.TierUnavailable` when the tier cannot serve a call at all — no archive
  snapshot, a method the provider does not forward. That escalates without attributing
  anything to a layer, because an archive gap says nothing about the site's defences and
  recording it as a block would teach the memory something false.

`stream()` has a working default that buffers through `send()`, so downloads work in every
tier whether or not its client streams.
