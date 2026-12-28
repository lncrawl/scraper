# The nineteen layers

Numbered in the order a request meets them. The numbering is this library's own
organising device and is stable API: `scraper.Layer` members are what exceptions,
memory files and log lines refer to. The mechanisms and product names are Cloudflare's.

The authoritative version of this table is `scraper.layers.LAYERS`, which carries a
one-paragraph summary per layer. Print it with
[`examples/02_the_model.py`](https://github.com/lncrawl/scraper/blob/main/examples/02_the_model.py).

| #   | Layer                                             | Reads         | Stance     | Bypassable                     |
| --- | ------------------------------------------------- | ------------- | ---------- | ------------------------------ |
| 1   | IP reputation                                     | hybrid        | lease      | yes, economically              |
| 2   | TLS fingerprint (JA3/JA4)                         | emit          | satisfy    | yes                            |
| 3   | Post-quantum key share and Encrypted Client Hello | emit          | satisfy    | yes, if the profile is current |
| 4   | HTTP/2 and HTTP/3 fingerprint                     | emit          | satisfy    | yes                            |
| 5   | Request header order                              | emit          | satisfy    | yes                            |
| 6   | Browser and JavaScript fingerprint                | emit, coupled | solve      | mostly                         |
| 7   | Browser automation detection                      | hybrid        | solve      | partly                         |
| 8   | Per-site behaviour analysis                       | **possess**   | accumulate | partly, and only by accruing   |
| 9   | Managed challenge page                            | hybrid        | solve      | yes, on a held address         |
| 10  | Turnstile check                                   | hybrid        | solve      | yes, on a tighter clock        |
| 11  | Bot Fight Mode                                    | emit          | satisfy    | yes                            |
| 12  | Super Bot Fight Mode                              | emit          | satisfy    | yes                            |
| 13  | Under Attack Mode                                 | hybrid        | solve      | yes, per request               |
| 14  | Bot Management                                    | hybrid        | delegate   | inconsistently                 |
| 15  | Site's own edge code                              | outside       | avoid      | site-specific                  |
| 16  | AI bot blocker                                    | emit          | satisfy    | trivially                      |
| 17  | Decoy page trap                                   | outside       | avoid      | avoid by not tripping it       |
| 18  | Signed bot identity                               | **possess**   | **refuse** | **no**, where mandated         |
| 19  | Sign-in gate                                      | **possess**   | **refuse** | **no**                         |

`Stance` is what this library does when the layer is binding, and the one worth knowing is
`refuse`: layers 18 and 19 read a secret the caller either holds or does not, so grinding
against them is an infinite retry loop against a wall.

**Not every layer is nameable from a response.** `diagnose` produces fourteen of these
nineteen, and the gap is not an omission. Layers 2 to 4 are indistinguishable from outside. A
403 does not say which part of the handshake it disliked, and it does not matter, because the
remedy is the same for all of 2 to 5: one client that imitates a browser in full. Layer 5 is named
by one thing only, Cloudflare's error 1010, which refuses the headers or the `User-Agent`.
Layer 7 is read by scripts on the page, and what comes back is a challenge or a score that
does not mention it. Layer 14 is named where a product such as DataDome announces itself. On
Cloudflare it is reached by _promotion_ instead: it is what repeated failure after the emit
remedy means, and that judgement needs history, so it belongs to `Planner`. Layer 17 announces
nothing at all. It is found by `TopicGuard` reading content, not by reading a status.

## Layers 2 to 5: one tool, several checks

They read different parts of the request, and a client built to reproduce one browser's
network stack answers all four in a single call. So the default transport handles the whole
group with no configuration, and `scraper.layers.expand` closes any reach set over it: a tier
declaring one automatically declares all of them.

That makes them look like a single check, and they do not behave like one.
[`livetest/header_control.py`](https://github.com/lncrawl/scraper/blob/main/livetest/header_control.py)
varied the connection (layers 2 to 4) and the headers (layer 5) separately, over 207 live sites:

| Connection | Headers | Sites that served the page |
| ---------- | ------------------------- | --- |
| Python     | Python                    | 125 |
| browser    | Python                    | 125 |
| Python     | browser `User-Agent` only | 157 |
| Python     | `my-app/1.0` as the name  | 168 |
| Python     | all of the browser's      | 155 |
| browser    | all of the browser's      | 165 |

A browser's connection under Python's headers gained nothing. The browser's `User-Agent` alone
gained 37 sites and lost 5. With all of the browser's headers in place, its connection gained 12
more and lost 2. A made-up application name did as well as the whole profile, so what these sites
refuse is mostly the default name of the library. An earlier run from another address gave the
same picture with a larger effect. Section 5 of the
[white paper](https://lncrawl.github.io/scraper/whitepaper/Cloudflare_Bypass.pdf) has the method
and its limits.

Changing only the `User-Agent` is still no substitute for the profile. A client that claims to
be a browser in its headers should connect like one, and a clearance is bound to the TLS
fingerprint that earned it.

The mistake to avoid here is pinning a stale profile. An older
impersonation target is a signal on its own: no real user runs a two-year-old browser, and
the older profile predates the post-quantum key share that current builds all send. A
client claiming to be current Chrome without one contradicts its own User-Agent. Use the
bare family alias (`"chrome"`, `"firefox"`, `"safari"`, `"edge"`) and it tracks whatever
the installed build considers current. `scraper.transport.stale_profile_warning` checks
this at construction and logs if you pinned something older.

## Layer 1: addresses

Not technical. The address is chosen freely; the reputation attached to it accrued over
time and can be rented, never fabricated. Datacenter ranges are cheap to block because
almost no human traffic originates there. Mobile-carrier ranges front thousands of real
subscribers behind one NAT, so blocking one causes collateral damage, which is what makes
them the good ones.

Declare the kind honestly in `ExitSpec`. Claiming `MOBILE` for a datacenter range does not
change what the reputation database thinks; it only stops this library from telling you
that layer 1 is the reason nothing works. An `ExitSpec` with a kind other than `DIRECT`
and no `url` is refused outright, because every packet would still leave from the local
address while the pool reported reach it does not have.

`ExitKind.reach` is what the planner consults before recommending a rotation **as a cure
for layer 1**, and a pool of published ranges reaches nothing there. It is not consulted
for anything else: whether rotating can produce a different address at all is
`ExitPool.can_rotate`, and a dead exit is worth replacing whatever its kind reaches.

The address also weighs in on layers that score a request, such as the managed challenge.
When one of those binds on a Tor or datacenter address and a better kind is free, the origin
moves there before a browser is started or the attempt is given up. It does not try another
address of the same kind: of eight hosts still refusing Tor when three exits were compared,
six refused all three.

Whether a *browser* then passes the challenge is another question, and there the exit does
decide. See [tiers.md](tiers.md#when-the-browser-is-refused).

A refusal is one site's verdict, so only that site stays off the address. An exit that does
not connect at all is rested for every origin.

## Layer 8: the hard one

Request-timing regularity, navigation and referrer chains, cookie and session age, history
depth, concurrent sessions per address, all correlated across a session window and trained
separately per zone. There is no artifact to reproduce.

Everything in `scraper.pacing` and `scraper.memory` exists for this layer. See
[behaviour.md](behaviour.md).

## Layer 17: the one with no error response

A honeypot inserts hidden `nofollow` links into a page, leading into a maze of generated
decoy pages. Following them causes two harms at once, and neither announces itself: the
store fills with plausible irrelevant content, and the session is flagged network-wide.

Unlike every other failure mode in this library, this one has to be looked for.
`scraper.links.safe_links` enumerates only anchors a person could click, and
`scraper.links.TopicGuard` watches for content that stopped being about the site. See
[decoy-content.md](decoy-content.md).

## Layers 18 and 19: no bypass

Layer 18 verifies a signature over the request against a published key directory. Emulation
of any kind is beside the point. Currently deployed fail-open, so an unsigned request falls
back to the rest of the stack. Where a signature is required, though, the only route is to hold
a key and be registered. That is worth doing on its own merits: a valid signature is a
positive identification that skips the challenge machinery entirely, making it the cheapest
tier in the stack. See [web-bot-auth.md](web-bot-auth.md).

Layer 19 is authentication, not bot mitigation, and is out of scope: retrieving content
behind it without credentials would be unauthorised access.

Both raise `scraper.Impassable`, whose message names the legitimate route.
