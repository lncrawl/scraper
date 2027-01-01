# Diagnosing a failure

The design goal here is that you never have to guess. Two habits cover almost everything:
read `explain()` after a run, and read the exception's `layer` rather than its status code.

## `explain()`

```python
print(scraper.explain("https://example.com/novel/chapter-1"))
```

```
example.com
  binding layer : L9 Managed challenge page (reads a hybrid property, solve)
  tier          : clearance
  pacing        : 4.2s mean interval
  requests      : 48 ok / 3 failed
  clearance     : 712s left
  ladder        : archive(0) direct(10) clearance(100)
  exits         : residential
  topic guard   : 12 pages learned
```

Each line answers a question you would otherwise ask by reading source: what the library
concluded is blocking, which capability it settled on, how fast it has learned it can go, what
it has available, and whether the expensive tier's result is still alive.

## The exception taxonomy

All of these derive from `scraper.ScraperError`.

| Exception                           | Means                                                                      | What to do                                                                                                                                                                               |
| ----------------------------------- | -------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Impassable`                        | The binding layer reads a secret (18, 19).                                 | The message names the only route. Nothing to retry.                                                                                                                                      |
| `Exhausted`                         | A bypass may exist; this configuration does not reach it.                  | `.hint` says what would, and `remedies()` as a value.                                                                                                                                    |
| `Blocked`                           | Base class for both, carrying `.layer`.                                    | Branch on the layer, not the status.                                                                                                                                                     |
| `Poisoned`                          | Content looks like decoy material.                                         | See [decoy-content.md](decoy-content.md).                                                                                                                                                |
| `TierUnavailable`                   | A tier cannot serve this call at all.                                      | Internal; escalates without blaming a layer.                                                                                                                                             |
| `Aborted`                           | `abort()` was called, or a per-request `signal` was set.                   | Expected on cancellation.                                                                                                                                                                |
| `RenderError`                       | `render()` got a page and it never produced `wait_for`.                    | Check the selector exists once the data has arrived. The message names the elements that held the page's text, to choose the next one from. `status` is what the page came with.         |
| `SolveError`                        | A browser broke off, or a page did not load in it.                         | `SolverUnavailable`, a kind of it, is for a browser that is not there or does not start: another request would find the same.                                                            |
| `NotAWebAddress`                    | The URL is not `http` or `https`, such as `file:`.                         | Nothing was sent. Check where the address came from.                                                                                                                                     |
| `NotPublic`                         | `public_only` is set and the address is on this machine or its network.    | Raised for the address asked for, a redirect target, or where `render()` ended. Nothing is sent to the first two. The browser has already loaded the last, but its page is not returned. |
| `ResponseTooLarge`                  | A body passed `max_response_bytes`, or a file passed `max_download_bytes`. | Raise the limit. A file over it is removed, and one of the same name from before is left as it was.                                                                                      |
| `ConfigError` / `MissingDependency` | Setup problem.                                                             | The message says which extra or field.                                                                                                                                                   |

```python
from scraper import Layer
from scraper.exceptions import Exhausted, Impassable

try:
    response = scraper.get(url)
except Impassable as exc:
    print("no bypass:", exc.detail)  # register, or authenticate
except Exhausted as exc:
    if exc.layer is Layer.IP_REPUTATION:
        ...  # a better address is the only fix
    elif exc.layer in (Layer.MANAGED_CHALLENGE, Layer.TURNSTILE):
        ...  # configure a browser solver
```

A `Blocked` keeps apart what three readers want of it:

- `detail` is what happened, in plain words: "the browser was still at the check when its 60s ran
  out".
- `hint` is what to change in this library, for whoever wrote the program: "Configure a browser
  solver". Empty where there is nothing.
- `trail` is every move the planner made before that, and why, for a log.

`str()` has all three and the layer. `browsed` says whether a real browser was sent for the page.

`render()` raises the same ones. A browser that is refused gets a page like any other, so its
status and text are read as those of a response are, and a limit is L8 whichever way it was met.
Only a page that was not refused and has no `wait_for` on it is a `RenderError`.

`Blocked.wants_person` names the product whose check stood in the way, where that asks for a
picture, a puzzle or a button to hold. It is empty for all else. More time, `tick` and a hidden
browser do nothing there, so what to advise depends on it.

## Telling a person

An application shows a failure to somebody who has never heard of a layer. Two functions are for
that, and neither names a setting, since those are the application's own:

```python
from scraper import remedies, summarise

for paragraph in summarise(exc):
    print(paragraph)
# The site shows a check before its pages, and it was not passed: https://site.test/novel
# The browser was still at the check when its 60s ran out.

remedies(exc)  # (Remedy.PERSON, Remedy.ADDRESS)
```

`remedies()` is what is left that could change how it ended, the likeliest first: a browser, a
person at its window, another address, a pause, an account, a registered key or a paid service. It
goes by what was tried. The stance of a layer does not, and "a real browser clears this" is no
advice to somebody whose browser has just been at the check until its time ran out. It is empty
where nothing here helps, such as for a rule of the site's own or a page that is not there.

## Diagnosing offline

`scraper.diagnose` is pure: it reads primitives, not a response object. So a page you captured
can be classified with no network at all, which is the fastest way to check what the library
thinks of something you saw in a browser.

```python
from scraper import diagnose

diagnose(status=200, body=saved_html)  # solve (L9 …): challenge served with a success status
diagnose(status=429, headers={"retry-after": "30"})
diagnose(status=403, body="<p>Error 1020</p>")  # rotate (L1 …)
diagnose(status=403, body="<p>Error 1010</p>")  # escalate (L5 …) — not the address
diagnose(status=401)  # refuse (L19 …), unless the page is the check of StackProtect
diagnose(status=404)  # accept — the site's answer about a path
```

Six readings are worth internalising because they are where the conventional one goes wrong:

- **A `200` can be a challenge.** The interstitial is a normal page with a normal status.
  Parsed as content it yields a successful-looking scrape of nothing, and nothing else in the
  stack notices. It can be a refusal as well: Anubis turns away a client on its list with a
  `200`. That page has no check on it to pass, so look first at the `User-Agent` your code sets.
- **A `200` can be nothing but a script.** A few hundred bytes whose script sets a cookie and
  loads the address again, or a document of one `<script src>` and no more. The page is behind
  what the script does, so it is read as one that wants a browser (layer 6). The library does not
  work the cookie out itself. An application that draws itself into a `<div>` is not read this
  way: its caller usually wants something else from it.
- **Cloudflare's block page is not a score.** "Sorry, you have been blocked" comes without a code
  and without a check to pass. It is read as code 1020 is, a rule of the operator (layer 1). On
  eight sites that answered a browser profile with it, a real browser from the same address was
  shown the same page.
- **A `403` with code 1010 is not about the address.** It bans the browser's signature, and the
  check [Cloudflare names](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-1xxx-errors/error-1010/)
  is Browser Integrity Check, which reads the headers and the `User-Agent`. Rotating the exit
  changes nothing, and it is not a sign that a browser's automation was detected. Look first at
  any header your own code sets.
- **A `401` is a login, with one exception.** StackProtect sends the page of its check with that
  status. It is told by the page, or by its header where there is none, as after a `HEAD`. Any
  other `401` still stops the retrieval.
- **A `404` is not a layer.** It is the site's answer about a path, and attributing it to one
  would retire a healthy address over a typo in a URL.

That last one has an exception that the library cannot see. Some sites answer a client that
names itself, such as `python-requests`, with a `404` or a `406` and serve the same address to a
browser. In a recording of 28 December 2026 seven sites did, three with a `404` and four with a
`406`. Nothing in the reply tells it from a real one, so it is accepted like any other. The
default transport sends a browser's headers and does not run into this. If you use
`PlainTransport`, or set a `User-Agent` of your own, ask again with a browser profile before you
conclude that a page is gone.

The [`named` tier](tiers.md#named-a-name-of-your-own) is covered both ways. Its one request
after a challenge leads on to the browser whatever it gets, a `404` included. On a site that is
remembered as one for the name, a `404` is taken at its word: that site has served the name
before, and a name of your own was answered this way by one operator in the recordings.

## What is in front of the site

```python
from scraper import edge

edge(response.headers, response.text)  # "DataDome", "Cloudflare", "nginx", ""
```

The layer numbers are organised around Cloudflare's mechanisms, but the classifier is
not Cloudflare-only. Fifteen other products announce themselves in a header, a cookie
name or a block page, and each is mapped to what a refusal from it actually means:

| Product              | Recognised by                                                   | A refusal reads as                  |
| -------------------- | --------------------------------------------------------------- | ----------------------------------- |
| DataDome             | `x-datadome`, `datadome` cookie, `geo.captcha-delivery.com`     | L14, and its captcha is L9          |
| Kasada               | `x-kpsdk-ct`, `x-kpsdk-cd`                                      | L14                                 |
| PerimeterX / HUMAN   | `_px*` cookies, `px-captcha`, "Press & Hold"                    | L14, and its captcha is L9          |
| Akamai Bot Manager   | `_abck`, `ak_bmsc`, `bm_sz`, `AkamaiGHost`                      | L14                                 |
| Imperva / Incapsula  | `x-iinfo`, `visid_incap_*`, `_Incapsula_Resource`               | L14, and its interstitial is L9     |
| DDoS-Guard           | `server: ddos-guard`, `__ddg*` cookies                          | L12, and its interstitial is L9     |
| Anubis               | the `anubis_version` script in its pages                        | L12, and its check page is L9       |
| StackProtect         | `x-stackprotect-id`, the `sp_challenge_script` in its page      | L12, and its check page is L9       |
| Visit Blocker        | the `vb_challenge` field in its page                            | L12, and its check page is L9       |
| Sucuri               | `x-sucuri-id`, `server: Sucuri`                                 | L12                                 |
| AWS WAF              | `x-amzn-waf-action`, `aws-waf-token`                            | L12                                 |
| F5 BIG-IP            | `TS01…`/`BIGipServer` cookies, "The requested URL was rejected" | L12                                 |
| CloudFront           | `x-amz-cf-id`                                                   | L15 — an edge rule, not a bot check |
| Fastly               | `x-fastly-request-id`, `Fastly error:`                          | L15 — as above                      |
| hCaptcha / reCAPTCHA | the widget script, **on a refusal only**                        | L9                                  |

Two distinctions in that table carry the design.

**L14 against L12.** A product whose verdict is a per-session model over the whole
request is layer 14, whose stance is _delegate_. That is not defeatism: where a browser
would help, the vendor's own challenge markers route there first, and the planner
promotes to 14 on recurrence. A WAF acting on coarser rules is layer 12, stance
_satisfy_, so the ladder still tries the tier that supplies a better profile.

**A CDN is named without being blamed.** A CloudFront or Fastly header is on every
response those services serve, successful ones included, so its presence says who
answered and nothing about why. A refusal there is an operator's own rule — a signed
URL, a geo restriction — which is layer 15, not a detection layer.

The captcha row is last for a reason: a bare hCaptcha or reCAPTCHA widget is only read
as a challenge **on a non-2xx status**. Login and comment forms carry one, and treating
that as an interstitial launches a browser on content that already arrived. It is the
same trap as Turnstile, and the same answer.

**A check for a person is told from a check for a click.** `Diagnosis.wants_person` is the name of
the product where its page asks for a picture, a puzzle or a button to hold, and empty for all else,
Turnstile included. [Tiers](tiers.md) has what the solvers do with it.

## Taking inventory

`explain()` answers for one origin. A long-running process needs the other question — what has
this thing learned overall, and what is it doing with the addresses it was given — so `Memory`
and `ExitPool` both enumerate.

```python
scraper.memory.count  # how many origins are known
scraper.memory.origins()  # keys, most recently seen first
scraper.memory.profiles()  # copies of every OriginProfile
scraper.memory.export()  # the same, JSON-safe, no clearance cookies
scraper.memory.forget("https://example.com/")  # drop one conclusion
```

`profiles()` hands back copies, so a status page iterating the store cannot edit what the
retrieval loop is reading. `export()` reduces a stored clearance to its expiry and the
User-Agent it belongs to: the cookies are the one secret in the file, and the question a status
page asks is whether a clearance is held and for how long.

`forget()` is the escape hatch for a conclusion that has gone stale in a way the store's TTL
will not catch — a site that dropped its edge, or a profile written while a proxy was
misconfigured. The binding layer is the field that misleads longest, because a wrong one sends
every later run up the ladder for nothing.

```python
for exit in scraper.exits.status():
    print(exit.name, exit.kind.value, exit.origins, exit.retired, exit.returns_in)
```

```
mobile-eu    mobile        3  False  0.0
dc-pool-1    datacenter    0  True   418.7
```

`origins` is how many origins currently hold a lease on that address, and `returns_in` is when a
retired one becomes usable again. An address is retired when it stops working; one that a site
refused is only kept from that site, and `refused_by` counts those. A scrape that has slowed down for no visible reason is usually
a pool with most of itself resting, and that is otherwise only visible in debug logs. The URL is
deliberately absent — a proxy URL carries its credential, and this view is written to be
displayed.

## Logging

`DEBUG` on the `scraper` logger prints one line per attempt with the decision and its
reasoning:

```
DEBUG scraper.session: GET https://example.com/x [direct] escalate -> clearance: the site showed a check in place of the page (HTTP 403)
DEBUG scraper.session: GET https://example.com/x [clearance] proceed
```

`INFO` is quiet except for the things you want to know happened: a solve completing, with the
clearance lifetime and the identity it belongs to. `WARNING` covers the failures that
otherwise degrade silently — a stale impersonation profile, a pool rejecting a credential,
suspected decoy content, a memory file that could not be written.

## Common conclusions

**`Exhausted` at L1 with "every other address is of a datacenter or of Tor as well".** These
ranges are published, so the replacement is blocklisted for the same reason as the original — the
library says so rather than proving it one exit at a time. Configure a residential or mobile exit.

**`Exhausted` at L9/L10/L13 with "nothing that is configured gets past that".** The site serves a
challenge and there is no solver, which the hint says: `ScraperConfig.browser=CdpSolver()`. With
`app_name` set, the message has what the request under the name got, as in "asking under the name
of the app did not help either (the site showed a check in place of the page (HTTP 403))". At a
site remembered as one that serves the name it says "the site no longer answers to the name of the
app", and "was not tried" for a form, which is never sent under the name.

**`Exhausted` at L6 with "the page sets a cookie by script and loads again", "the page is nothing
but a script" or "3 JavaScript redirects without a page".** The answer was a script and not the
page. A browser solver runs it, and the page is then fetched with what the browser was given.

**A browser passes, and the next request is challenged again.** The site lets the browser in and
not a client that brings the browser's cookie. Seen at a site whose front page opened this way
and whose other pages answered "confirm you aren't a bot" with a `503`. The retrieval ends at L9
or, after three in a row, at L14. Such a page can still be read with `render()`, which returns
what the browser itself was shown.

**"the browser was still at the check when its 60s ran out."** The check did not refuse the browser and
did not let it in. From an address it does not trust, Cloudflare's widget shows a box to tick and
waits, and a hidden browser ticks nothing unless it was told to. A longer `solve_timeout` changes
nothing. `CdpSolver(tick=True)` presses the box, `CdpSolver(mode="auto")` opens a window where a
person can reach the screen, and another address may not be asked at all: [tiers](tiers.md) has
the measurements. With `tick` on, the hint says that ticking did not open it.
"the browser was given no pass" is the other ending, where the check went away and no cookie came
of it.

**"the browser was not given the page: rate limited."** Or another reason: the browser was refused with a
page that is no check. A limit, a login and a server that is down are taken as the answer of the
site, so the layer is that of the refusal and a limit is waited out on the same address. A block
of the browser or of its address keeps the layer of the check, and the next address is tried if
there is one.

**"the browser was shown the check of Visit Blocker, which asks for something only a person can
do."** Or of another product: the message names it. The page wants a picture picked or a puzzle solved, and
`tick` does not help there. `CdpSolver(mode="auto")` opens a window for a person where there is a
screen, and another address may not be asked.

**`SolverUnavailable`.** No browser "was found on this machine", which `CdpSolver(executable=...)`
answers for one that is elsewhere, "the browser could not be started", "the browser exited
immediately", or a solving service that does not answer or says that it has none to give. The site
has no part in it. Requests that waited for that browser are told the same at once,
and none of them starts another.

**`Exhausted` with no layer.** Nothing tested the client. The reason names what happened instead:
"the domain is parked", "the domain is for sale", "the site's certificate is not valid", "the
server has no site of this name", "the site redirects in a circle", or "the connection to the site
failed" with curl's own words after the name of the error. None of the first five is asked a second time. A
name is for sale when asking for it ends at a seller's page that names it; the seller's own
challenge is not solved, since passing it shows the offer. `summarise()` opens these with
"The page could not be fetched" and not with a refusal.

**`Exhausted` at L14.** The zone is running the per-zone composite, reached by promotion after
repeated failures. Results against it are inconsistent by nature; a managed provider is the
rational fallback.

**A solve that appears to run forever.** Almost always the clearance is being earned under one
identity and replayed under another. `Clearance.why_not(identity)` names which half changed,
and it is logged at DEBUG when a clearance is dropped. The usual cause is an address that
moved between the solve and the fetch.

**Everything works, then stops after a while.** Check `explain()` for the interval. A throttle
widens it for the origin, including across runs, and it takes hundreds of pages to narrow
again, which is intended. If the site's limit was temporary, `scraper.memory.forget(url)` and
`scraper.pacer.learn(origin, value)` start over at a pace of your own.

**A scrape that reports success and collects nothing useful.** Check for decoy content. If
`guard_topic` is off, turn it on; if it is on, look at `knows(url).decoys`.
