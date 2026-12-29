# Live verification harness

Exercises every code path against **real Cloudflare deployments** rather than fixtures.
This is separate from `tests/` on purpose: the unit suite is offline, fast and
deterministic, and this is none of those things. It earns its keep anyway — nearly every
defect fixed before 1.0 was found here, and two of them (the archive index and the
challenge-marker false positive) made whole features silently useless while every unit
test passed. `compare.py` is the other half: it A/B's this release against the previous
one, which is how the first-contact referrer and the JavaScript-redirect hop were found.

The current output is [report.html](report.html) — open the local copy in a browser, or read
the published one at <https://lncrawl.github.io/scraper/live-report/>. The Pages workflow
republishes it whenever a rebuilt `report.html` lands on `main`.

## Running it

```bash
uv run poe live-targets    # rebuild the host list from lncrawl's published sources
uv run poe live-probe      # classify all ~430 hosts, two clients each (~2 min)
uv run poe live-tor        # classify Cloudflare hosts through tor-pool (~2 min)
uv run poe live            # every scenario in scenarios.py (3 to 5 min)
uv run poe live-clearance  # a real browser solves a challenge, S27 (~1 min)
uv run poe live-render     # a real browser builds a page, S30 (~1 min)
uv run poe live-report     # rebuild report.html
uv run poe live-all        # all of the above except live-targets (10 to 15 min)
```

`live-all` leaves out `headless.py` and `solvers.py`, which take about 35 minutes together. It goes
on past a step that fails and says so at the end. Without a tor-pool that step is `live-tor`, which
keeps its last recording, and the scenarios that need the pool are `inconclusive`.

One scenario at a time, which is what you want while iterating:

```bash
uv run python livetest/scenarios.py S05 S14
```

S27 and S30 are scripts of their own and take no scenario names.

## What each file is

| File | |
| --- | --- |
| `pool.py` | Reaching the local tor-pool: whether it checks credentials at all, and against one that does, an operator login and a `proxy`-scoped token **minted on demand**. |
| `where.py` | Prints the country the sites see this machine in and the clock it runs on, and warns when the two do not go together. The scripts whose results depend on the address say it first. Never written to a file. |
| `targets.py` | Lists the sites of [lncrawl/sources](https://github.com/lncrawl/sources), from its published archive or from a checkout named by `LNCRAWL_SOURCES`. Leaves out sites that are turned off, and all but five blogs each on WordPress.com and Blogspot. |
| `probe.py` | Hits every host with a plain **and** an impersonated client, and records the library's own diagnosis of each response. The pairing is the measurement. |
| `header_control.py` | Separates what `probe.py` changes together. Every host gets seven requests: a Python or a browser connection, each with Python's or a browser's headers, a Python connection with only the `User-Agent` replaced, by a browser's or by a made-up one, and `requests` as it comes. `--report` re-reads the recorded run offline, and `--wire` prints what each request sends without leaving the machine. |
| `header_control.json` | Its recorded run. It covers the 315 hosts `probe.json` listed in August 2026, before the host list was rebuilt. Running the script again uses the same hosts and overwrites this file. |
| `header_control_first.json` | The first run, from another address and with five requests per host. The script takes its list of hosts from here. |
| `name_control.py` | How much of a browser a client has to claim to be, and the main experiment in the [white paper](../whitepaper/README.md). `run LABEL` sends sixteen clients to the hosts that were live in either run above, and `run LABEL tor` does so through the tor-pool. `words LABEL` changes only the name, to tell which names are refused. `control` asks three pages where Browser Integrity Check cannot be turned off. `report` prints everything the paper quotes without using the network. |
| `name_control/` | One file for each round: `a1` and `a2` from a data centre, `b1` and `b2` from a home connection, `tor1` and `tor2`, one `words-` file for each of the three, `control`, and `own-site` from `own_site.py`. Its [README](name_control/README.md) is the log of these tests: method, results, limits and mistakes. `matrix/` holds the runs of `own_matrix.py`, with a log of its own, `signatures/` and `predictions/` hold those of the two scripts of that name, and `depth/` those of `depth.py`. |
| `raw/` | What is not published: the same runs with times, all response headers and saved pages, the printed output of every attempt, and private notes. Gitignored. **Do not delete it**, because it cannot be made again. |
| `own_site.py` | The same clients against a site of your own, with one Cloudflare setting switched on at a time. Its docstring says what it needs. `report` prints the recorded answers, and how many hosts of the main experiment answer like a page in Bot Fight Mode, without using the network. |
| `own_matrix.py` | The large version of `own_site.py`: thousands of names, connections, paths, headers and orders of requests under every setting of the Free plan. `lists` downloads two public lists of names, `switches` tries the settings, and `run ROUTE` asks. It never overwrites a run. |
| `own_cases.py` | The second round of cases for it, which came from the answers of the first. |
| `own_report.py` | Reads the recorded runs of `own_matrix.py` and prints what they say, without using the network. |
| `own_tick.py` | `CdpSolver(tick=True)` against the same page under Under Attack Mode, through a whole retrieval: once without the tick and once with it, two requests each, so that the clearance is also seen to be served to the HTTP client. Puts the settings back. Needs a Chrome. |
| `own_tiers.py` | The library itself against the same page: which tier is asked in which order under each setting, what is remembered of the site afterwards, and what the request of the `named` tier gets name by name. `check` asks once and changes nothing, `run` switches the settings and puts them back, `report` prints the recorded run. The address of the page is taken out of everything it prints or writes. |
| `signatures.py` | Asks the hosts of the main experiment with six clients and keeps how they turn one away: the type of the challenge, the error code and the headers. `report` works without using the network. |
| `predictions.py` | Tests the rules found on the page of one's own against those hosts: nine requests, each with an answer that was written down before the first one was sent. `report` counts how many came out that way, without using the network. |
| `procedure.py` | Scores orders of clients on the recorded rounds: what each step of the procedure in the [white paper](../whitepaper/README.md) opens and costs, with and without a second address or a browser. Sends nothing. |
| `depth.py` | Whether a client that is let in stays in. Three clients ask for the first page of every host of the main experiment and then for the same five links from it: a name of its own and nothing else, and the Firefox and Chrome profiles. `run ROUTE` adds a run to `name_control/depth/`, and `report` prints what the [white paper](../whitepaper/README.md) quotes without using the network. |
| `clients/` | One request with the HTTP client of Go and of Node, for `own_matrix.py`. |
| `tor_probe.py` | The same classification through the local tor-pool, on one sticky session. |
| `scenarios.py` | The scenarios. Each declares the layers it exercises and what a pass proves. |
| `clearance.py` | S27, the browser tier. Goes direct first, and through the tor-pool if the browser is refused there. Needs a real Chrome. |
| `render.py` | S30, `render_soup()` against a real single-page application. Needs a real Chrome. |
| `headless.py` | Headed vs headless over a corpus of hosts that actually challenge. Holds the runs that retired the WebGL and virtual-display advice; `--report` re-reads them offline. |
| `solvers.py` | Solvers against the same hosts, alternating. The merge gate for a new backend: one quietly worse at clearing is invisible from a green unit run. One-armed until a second lands. |
| `bidi-gate.json` | Data only, no script. Whether a WebDriver BiDi Firefox clears — run by hand before any Firefox backend existed, so the question was answered before the code was written. Its six-host sample overstates one finding; `bidi-corpus.json` supersedes it. |
| `bidi-corpus.json` | The same question over all 46 challenged hosts, through `solvers.py`. What hiding `navigator.webdriver` is actually worth, and how Firefox and Chrome split the hosts they disagree about. |
| `container.json` | Why a browser that clears on a desktop clears almost nothing in a container. Corrects `headless.json`'s reading of its own container arms: the clock was the larger cause and was never separated from the one they blamed. |
| `report.py` | Renders `report.html` from whatever JSON exists. No network. |
| `compare.py` | A/B against a previous release. Spawns `arm_v1.py` / `arm_v026.py` under each version's own interpreter, grades both with one classifier. |
| `compare_analyze.py` | Reads `compare.json` and answers whether the new version is better, head to head. No network. |
| `profile_sweep.py` | Which impersonation profile wins, across the corpus. How the default came to be Firefox. |
| `referer_probe.py` | Sizes one header's effect: same transport, same profile, `Referer` the only difference. Its output marks four hosts `rescued`, and three is the finding: the fourth, `arangscans.com`, failed to resolve on the request without the header, so it was never refused. |
| `probe.json`, `tor_probe.json`, `results.json`, `clearance.json`, `render.json`, `headless.json`, `solvers.json`, `bidi-corpus.json`, `container.json` | Recorded output. Committed as a baseline — a diff after a change is the fastest way to see what moved. |
| `state/` | Scraper data dir for the runs (learned memory, browser profiles, downloads). Gitignored; safe to delete, apart from `own_site.env` and `test-notes.md`. |

## Requirements

**Network.** Real sites, and they are being asked for pages. Turn a VPN off before recording a
baseline. With one on, a hidden browser cleared none of six sites and S27 failed; with it off, on
the same evening, all six opened. A site that lets everybody else in may also challenge a VPN, so
`probe.json` recorded over one lists too many hosts as challenged. The scripts print the address's
country first and warn when the clock does not belong there, which is how a VPN usually shows.
Setting the browser's time zone to match did not help, so it is the address that was refused.
S27 goes on to the tor-pool when that happens, and passes there if one of up to four exits lets
the browser in. About one in three did.

S28 is the exception. It needs a network that `readwn.com` bans, and a home connection is usually
not one, nor were ten Tor exits. It is `inconclusive` there, and can be recorded over a VPN by
itself: `uv run python livetest/scenarios.py S28`.

**tor-pool** on `127.0.0.1` for the exit scenarios (S11–S16, S29, S32, S33). They report
`inconclusive` with the reason when it is absent, and never run without it. Its API is looked
for on port 8080, which the command below publishes, and on 8183, where lightnovel-crawler's
compose file puts it. Set `TORPOOL_API` for anywhere else.

```bash
docker run -d --name tor-pool -p 127.0.0.1:8080:8080 -p 127.0.0.1:9250:9250 \
  -p 127.0.0.1:19600-19604:19600-19604 -e POOL_SIZE=5 -e SESSION_PORT_BASE=19600 \
  -e AUTH_DISABLED=true -e ADMIN_PASSWORD=admin ghcr.io/lncrawl/tor-pool:latest
```

The ports from 19600 are for a browser, one per instance. Publish as many as the pool is large, or
will be made while it runs.
S32 and S33 send a browser through them and are `inconclusive` when none can be reached. S33 needs
two or more, and does better with ten: one exit in three let a browser in on one day, and one in
ten the day after, with other relays.

That is all the setup there is. `AUTH_DISABLED=true` turns off every credential check —
both ports are on `127.0.0.1`, so a token to talk to a container on this machine is
friction that buys nothing, and the dashboard opens straight to the pool. Never set it
on a pool anything else can reach: whoever opens a socket gets the Tor bandwidth, the
session table, and the ability to restart instances.

`pool.py` does not assume it. `/api/auth/status` says which kind of pool answered, and
against a closed one it **mints its own `proxy`-scoped token** using the operator login
(`TORPOOL_USER`/`TORPOOL_PASSWORD`, defaulting to `admin`/`admin`) — which is why
`ADMIN_PASSWORD` is still set above: flipping to `AUTH_DISABLED=false` then needs no
second edit.

Minting rather than requiring an exported `TORPOOL_TOKEN` is deliberate, and it is
worth knowing why: an `export` does not survive the shell that ran it, so the second
person to run this — or the same person in a new terminal — got a pool that rejected
every SOCKS5 handshake. That failure is quiet, and it used to read as the *destination*
refusing our address — four scenarios confidently reported a layer-1 reputation block
that did not exist, and `tor_probe.py` would have inverted its own finding. Set
`TORPOOL_TOKEN` explicitly to override, for a real deployment.

**S29 needs a pool that still checks.** Its subject is a *refused* credential, so an
open pool accepts the wrong token and the scenario would report the inverse of what it
measures. It reports `inconclusive` with that reason instead; run it with
`AUTH_DISABLED=false`.

**A real Chrome**, for S32 and S33, `clearance.py`, `render.py`, `headless.py` and `solvers.py` —
and a real Firefox for `solvers.py`'s second arm.
No separate interpreter any more — the solver runs on every Python this package
supports, which is why it replaced the driver library that did not:

```bash
uv run poe live-clearance
uv run poe live-render
uv run python livetest/headless.py       # ~25 min; --report is offline
uv run python livetest/solvers.py        # ~10 min
```

Chrome launches **headless**, matching the shipped default — `headless.py` measured
that it clears everything headed clears. A window is for a person to reach into, which
is a different job. What a container needs is the browser a real visitor runs: Debian's
`chromium` omits the `Google Chrome` brand from `Sec-CH-UA` and cleared nothing under
any display setting, Xvfb included.

## Rules this harness follows

**Politeness.** Single-digit request counts per host. Real pacing — the default
distribution, not zeroed. Every synthetic status code (`429`, `503`, `401`, …) comes
from a public echo service instead of by provoking a real site into producing one.

**Targets are looked up, not hardcoded.** `pick(layer=…)` reads the last probe, so a
scenario runs against whatever is actually presenting that layer today. This is not
tidiness: one host switched from Turnstile to plain scoring between two runs an hour
apart, and a URL-pinned scenario fails for a reason that has nothing to do with the
library.

**A scenario states what a pass proves.** "It returned 200" is not evidence about a
detection layer. If the claim cannot be written down, the scenario is not testing
anything.

**Verdicts are honest.** `inconclusive` exists and is used — when no host is presenting
the condition a scenario needs, that is what it reports. Negative results are recorded
rather than dropped: the reputation layer turning out to be *rare* on this corpus is a
finding, and it changes what is worth configuring.

**Missing infrastructure is a precondition, never a failure.** `requires=` on the
decorator returns `""` to run or a reason not to, and the runner records the reason
without executing the body. A scenario that runs without what it needs still emits
steps and a verdict, and those read as findings about the library — which is exactly
how a missing pool credential came to be recorded as a layer-1 reputation block on
four scenarios. The same rule applies inside a body when a third party goes away: S17 and
S23 report `inconclusive` when the Wayback Machine will not serve them, because "the
archive rescues this host" cannot be tested while the archive is unreachable.

## Adding a scenario

```python
@scenario(
    "S29",
    "One sentence, in the present tense, describing the behaviour",
    ["L9"],  # layers exercised, for the report
    "What a pass actually proves — not what the code does.",
    pick(layer=9) or SOME_HOST,  # look the target up where you can
    requires=pool.ready,  # omit unless it needs infrastructure
)
def s30(result: Result) -> None:
    result.check("the specific claim", condition, "the observed value")
    result.note("context worth recording", value)
```

`check` fails the scenario; `note` records an observation without judging it. Then
`uv run poe live-report`.
