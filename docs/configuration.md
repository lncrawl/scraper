# Configuration

`scraper.ScraperConfig` is a dataclass and every field has a working default. The docstrings on
it are the authoritative reference — this page is the map, and points at the source for values
so the two cannot disagree.

The shape is deliberate. What is configurable is the set of **capabilities** available and how
patient the run is allowed to be. Which capability gets used, and when, is decided from
evidence at runtime. The previous generation of this library had thirty-odd settings and most
of them were levers on what a browser profile already gets right — cipher rotation, header
randomisation, per-request User-Agent choice. Turning one could only move a client away from the
browser it claimed to be.

**Two settings change what this library can do; the rest adjust how it does it.**

```python
from scraper import CdpSolver, ExitKind, ExitSpec, Scraper, ScraperConfig

config = ScraperConfig(
    exits=[ExitSpec(url="http://user:pw@residential.test:8000", kind=ExitKind.RESIDENTIAL)],
    browser=CdpSolver(),
)
scraper = Scraper(origin="https://example.com", config=config)
```

`exits` is the only thing that moves layer 1, because reputation is not something a client
emits. `browser` is the only thing that reaches the challenge layers. Everything else is
tuning.

`CdpSolver()` takes no path above because it finds a browser itself — inside macOS
application bundles, under the Windows program directories, and across `PATH`,
distribution and flatpak locations on Linux. Chromium-family builds count under six
brands, since Brave and Edge answer CDP exactly as Chrome does; `BidiSolver()` looks for
Firefox, ESR and LibreWolf included. Pass `executable=` to name one, and use
`find_chromium()` or `find_firefox()` to see everything installed.

`mode=` decides whether a window may appear. `headless` never shows one, which is the
setting for a server or a container; `headed` always does; `auto` starts hidden and opens a
window only once the unattended attempt has failed, which takes it 45 seconds at most, and ten
at a check that only a person can answer. The window is worth the person it brings, since some
hosts want a click and some a picture picked, so it is announced with a warning naming the site. With `CdpSolver` it closes by itself once the check is passed. Both
solvers accept the older `headless=` boolean, where `False` now means
`auto`. The mode holds for `render()` too, where `auto` opens a window for a challenge and never for a
page that is only slow.

`CdpSolver(tick=True)` lets the hidden browser press the box of a check that waits for a click,
which is what a server has in place of the person. It is off unless set. [Tiers](tiers.md) has
what was measured and what it leaves alone.

On a machine without a graphics card, such as a container, Chrome has no WebGL, and a site sent
such a browser back to the box after every press. With Mesa installed (`libgl1-mesa-dri`,
`libegl1`, `libgles2`) the hidden browser is started so that Mesa draws it, and the same browser
passed. `CdpSolver` finds that out by itself on Linux, with one look at the browser when it is
first used, and warns where Mesa is missing. `software_gl=True` or `False` decides it for you
instead:

```python
CdpSolver(tick=True, software_gl=False)
```

Where no browser is installed beside the scraper, `FlareSolverrSolver` asks a service for the
pass instead:

```python
from scraper import FlareSolverrSolver, Scraper, ScraperConfig

config = ScraperConfig(browser=FlareSolverrSolver("http://127.0.0.1:8191", token=""))
```

It speaks the interface of FlareSolverr and Byparr, and was tried against
[lncrawl-solver](https://github.com/lncrawl/solver) alone. The service has to leave by the same address as the requests do, so it is sent the proxy of each
request and must be able to reach it. A proxy with a login is sent with it, and whether the
service can use one is the service's to say.

One browser of each engine runs at a time, since exceeding what the platform allows fails in
a way that looks like the site refusing the request rather than a local limit. Firefox and
Chrome do not contend with each other; `set_browser_slots(count, engine)` raises either.

## Transport

| Field | Notes |
| --- | --- |
| `impersonate` | curl-impersonate target. **Keep the family alias** — see below. |
| `prefer_http3` | Offer HTTP/3 where the origin advertises it. Off by default. |
| `verify_tls` | A debugging aid, not a bypass. Nothing in the detection stack cares. |
| `transport` | Inject your own `Transport`. The seam tests use. |
| `public_only` | Refuse any address on this machine or its network. Off by default; see below. |
| `max_response_bytes` | The largest body kept in memory, counted after decompression. 64 MiB by default, `0` for no limit. |
| `max_download_bytes` | The largest file `get_file()` writes, counted after decompression. 1 GiB by default, `0` for no limit. |

Prefer `"chrome"` over `"chrome136"`. A pinned profile ages into a signal on its own: no real
user runs a two-year-old browser, and the older profile predates the post-quantum key share
current builds all send, so a client claiming to be current Chrome without one contradicts its
own User-Agent. `scraper.transport.stale_profile_warning` checks at construction and logs if you
pinned something older than the installed build offers.

`prefer_http3` is off by default because HTTP/3 through some proxies is worse than the mild
mismatch of never offering it.

### Fetching addresses other people chose

Set `public_only=True` when the addresses come from somebody else: a URL a user of your
application typed in, or links followed off a page you do not control. Without it a request
can be pointed at `localhost`, at another machine on your network, or at a cloud metadata
endpoint, and the reply comes back as if a website had served it.

With it set, `NotPublic` is raised for any address that is not on the public internet. The
check runs on the address asked for, on every redirect, on a script redirect, before a
browser is opened by the clearance tier or by `render()`, and on the address a `render()`
ended on. A name is resolved once and the connection is made to the addresses that were
checked, so a name cannot answer with a public address for the check and a private one for
the connection.

Two limits are worth knowing. Through a proxy the name is resolved by the proxy, so only an
IP literal and names that are local everywhere, such as `localhost` and `*.internal`, can be
refused. And a browser makes its own requests once it is running, so a page it loads can
still reach your network from inside the browser. `public_only` checks where the browser is
sent and, after `render()`, where it ended, so a page that sent it to your network is not
handed back; it does not see each request the page makes on the way. A solver of your own is
checked at the end only if it returns a `RenderedPage`, which the bundled ones do. It is off
by default because scraping a development server on `localhost` is an ordinary thing to do.

Redirects are followed by this library and not by the client underneath, whether or not
`public_only` is set. When a redirect leaves the site, the caller's own headers, the
per-request cookies and any `auth` stay behind, and only the headers that describe the
browser go on. A redirect to anything other than `http` or `https` raises `NotAWebAddress`.

`max_response_bytes` exists because a few kilobytes of compressed reply can unpack into
gigabytes. A body over the limit raises `ResponseTooLarge` and is not retried. `get_file()`
streams to disk and is counted against `max_download_bytes` instead, so a site that never
stops sending cannot fill the disk. A declared size over the limit is refused before the body
is read, and a file that passes it partway through is removed.

## Addresses

| Field | Notes |
| --- | --- |
| `exits` | `ExitSpec` / `TorPoolSpec` list. Sorted by kind; declare the kind honestly. |
| `max_sessions_per_exit` | Concurrent requests per address. Clamped to the low single digits. |
| `allow_rotation` | Whether a spent address may be replaced at all. |
| `retire_exit_for` | Seconds a blamed address stays out of the pool. |

`ExitKind` is not decoration — `ExitKind.reach` is what the planner consults before
recommending a rotation as a cure for layer 1. Claiming `MOBILE` for a datacenter range
does not change what the reputation database thinks; it only stops this library from
telling you that layer 1 is why nothing works. A kind other than `DIRECT` with no `url`
raises, since the address would be the local one either way.

See [layers.md](layers.md#layer-1-addresses).

## Behaviour

| Field | Notes |
| --- | --- |
| `pacing` | A `PacingPolicy`. Defaults live on that dataclass. |
| `remember` | Persist what is learned. On by default; see below. |
| `data_dir` | Where learned state and browser profiles live. |

`remember=False` is right for tests and one-off scripts and costs more than it looks like:
every run then rediscovers the binding layer with the same number of failed requests, and those
failures are themselves what the behavioural layer counts.

`data_dir` defaults to `scraper.default_data_dir()`, which honours `SCRAPER_DATA_DIR` first so a
deployment can place it on a volume. See [behaviour.md](behaviour.md#persistence).

## Capabilities

| Field | Adds |
| --- | --- |
| `browser` | The `clearance` tier: layers 6, 7, 9, 10, 13. |
| `archive` / `archive_max_age` | The `archive` tier. Set a max age. |
| `managed` | The `managed` tier. A provider callable. |
| `botauth` | Signs every request. Layer 18, and the cheapest tier there is. |
| `app_name` | The `named` tier: one request under a name of your own, after the profile was challenged and before a browser. A site that served the name is asked under it first from then on. Only a `GET` or a `HEAD`. A name that claims to be a browser or a known crawler is refused. Empty by default. See [tiers.md](tiers.md#named-a-name-of-your-own). |
| `named_transport` | The client that the `named` tier sends through. By default a `PlainTransport` is built for it. Needed if you pass `Scraper(transport=...)` and want the tier: without it there is none, and a warning says so. |
| `tiers` | Rungs of your own. Each declares its cost and reach; see [tiers.md](tiers.md#writing-a-tier). |

See [tiers.md](tiers.md).

## Patience

| Field | Notes |
| --- | --- |
| `max_attempts` | Attempts for one retrieval, across all tiers. |
| `max_rotations` | Addresses to spend on one retrieval. Deliberately small. |
| `promote_after` | Failures at a covered emit layer before re-attributing to the composite, where a tier reaches that. |
| `solve_timeout` | How long a browser may work. |
| `retry_backoff` | Base seconds for the retry wait, doubled per attempt. |
| `max_retry_wait` | Ceiling on that wait. |
| `max_server_wait` | The longest `Retry-After` a site may ask for. 120 seconds by default. |

`max_rotations` being small is a design position, not caution: burning through a pool one
request at a time is the signature of a misdiagnosis, not of an unlucky exit. A browser that
was refused, or a request refused by its score, does go on to another address within the same limit; see
[tiers.md](tiers.md#when-the-browser-is-refused).

`retry_backoff` only applies when the server named no delay. A `Retry-After` header wins,
up to `max_server_wait`, and 408, 502, 504 and the 52x family never send one, so those
retries were previously issued back-to-back against a site already in trouble.

A `Retry-After` longer than `max_server_wait` stops the retrieval with an error that says
so. The number is the site's own, and one that asked for ten days used to get them, from
whichever thread had made the request. Waiting part of it and trying again would only be
refused again, so nothing shorter is tried.

## Content safety

| Field | Notes |
| --- | --- |
| `guard_topic` | Watch for decoy content. On by default. |
| `on_decoy` | `"warn"` (default), `"raise"`, or `"ignore"`. |

`"raise"` is right for anything that trains on or republishes what it collects. See
[decoy-content.md](decoy-content.md).

## Request defaults

| Field | Notes |
| --- | --- |
| `timeout` | `(connect, read)` or a single number. |
| `parser` | BeautifulSoup feature name for `PageSoup`. |
| `raise_for_status` | Raise `requests.HTTPError` on a non-2xx that survived the ladder. |

`raise_for_status` only decides whether a `404` arrives as a return value or an exception; it
reaches you either way, because a `404` is the site's answer about a path and is never
attributed to a layer.

## Extras

```bash
pip install lncrawl-scraper                  # the baseline: impersonated HTTP
pip install "lncrawl-scraper[cdp]"           # the clearance tier with Firefox
pip install "lncrawl-scraper[botauth]"       # signed requests
pip install "lncrawl-scraper[image]"         # get_image
pip install "lncrawl-scraper[all]"
```

Each extra adds *reach* rather than convenience. Impersonation is not an extra, because the
library is built on it: one impersonating client answers layers 2–5 in a single call. Of 207 live
sites, 125 served an ordinary Python client and 165 served a browser profile.
