# Test log: which clients do sites refuse, and why?

This folder holds the recorded answers behind the experiment in the
[white paper](../../whitepaper/README.md). This page says how they were made, what they show, what
went wrong on the way and how to repeat them. Its figures are counted from the files in this folder.

A much larger test on the page with known settings followed. It has a [log of its own](matrix/README.md),
which says what each setting looks for.

## In short

| Question | Answer |
| --- | --- |
| What do sites refuse most often? | The default name of a library, such as `python-requests/2.34.2`. Over all rounds, 62 operators served `my-app/1.0` and not that name, and none did the reverse. In a single round, one did. |
| Is a full imitation of a browser better than an honest name? | No clear difference: 6 operators favoured the honest name and 4 the imitation. |
| Is half an imitation better? | No. A browser's headers over Python's connection did worse: 9 operators favoured the honest name and 1 the half imitation. |
| Does a browser's connection help a library's name? | No. |
| In which order should a client try? | The honest name once, from a home connection. Then a full imitation, but only after a challenge. Then a real browser once. |
| How is a name judged? | By comparison with known strings. Capital letters are mostly enough to miss the list, and an unknown name passes. |
| Which product does that? | From a data centre, probably Cloudflare's Bot Fight Mode. It gave the same pattern on a page whose settings are known. Answers that were predicted from it for other names came true on most of the sites that show the pattern. |
| Does that explain everything? | No. Through Tor and from the home connection, some sites show the same pattern, although Bot Fight Mode did nothing there. |

## The files

| File | Route | What was asked |
| --- | --- | --- |
| `a1.json`, `a2.json` | data centre address | 16 clients, 228 sites, one request each |
| `b1.json`, `b2.json` | home connection | the same |
| `tor1.json`, `tor2.json` | Tor exits | the same |
| `words-datacentre.json`, `words-home.json`, `words-tor.json` | one each | 16 names, 185 sites and 3 control pages |
| `control.json` | data centre address | 16 clients, the 3 control pages |
| `own-site.json` | all three | 31 clients, one page, 6 settings, 3 requests each |
| `matrix/` | see its log | the same page: thousands of names, connections, headers and paths, 16 settings |
| `signatures/` | see its log | 6 clients, 228 sites, with the type of each challenge |
| `predictions/` | see its log | 9 requests with an answer that was predicted, 228 sites |

An answer is a list: outcome, status, what answered (Cloudflare, Anubis and so on), Cloudflare's
error code, and the size of the body or the name of the exception. `own-site.json` leaves out the
last one. `order` is the order in which the clients asked.

## How it was done

**Software.** Python 3.11, `requests` 2.34.2, `curl_cffi` 0.17.1 with the profile `chrome`, which
was Chrome 154. No JavaScript is run in any of these tests.

**The 16 clients.** Three things vary: the connection (TLS and HTTP/2), the name (`User-Agent`) and
the other headers.

| Client | Connection | Name | Other headers |
| --- | --- | --- | --- |
| `python` | Python | `python-requests/2.34.2` | Python |
| `tls` | Chrome | `python-requests/2.34.2` | Python |
| `honest` | Python | `my-app/1.0` | Python |
| `tls-honest` | Chrome | `my-app/1.0` | Python |
| `name` | Python | Chrome's | Python |
| `headers` | Python | Chrome's | Chrome |
| `full` | Chrome | Chrome's | Chrome |
| `curl` | Python | `curl/8.17.0` | Python |
| `go` | Python | `Go-http-client/1.1` | Python |
| `java` | Python | `Java-http-client/21.0.5` | Python |
| `node` | Python | `node` | Python |
| `scrapy` | Python | `Scrapy/2.13.4 (+https://scrapy.org)` | Python |
| `bot` | Python | `my-bot/1.0` | Python |
| `contact` | Python | `my-app/1.0 (+https://example.org/my-app)` | Python |
| `none` | Python | not sent | Python |
| `bare` | Python | `my-app/1.0` | Python, without the first-contact headers |

All but `bare` also send the headers of a first contact: a referrer, `Sec-Fetch-*` and
`Upgrade-Insecure-Requests`. Before each run the script sends every client to a local server. It
stops unless the names arrive as intended and compressed pages can be read.

**The sites.** They come from a list of 315 sites that serve novels and comics. 228 of them had been
live in an earlier run, had not limited or dropped requests in both, and had not closed or been
parked since (`GONE` in `name_control.py`).

**One round.** Every site gets one request from each client, in a random order that differs from
round to round, with 1.5 seconds between two requests. 60 sites are asked at a time, 30 through Tor,
and at most 3 on one domain. An answer may take 15 seconds, 20 through Tor. Tor uses ten
sessions, one for every tenth site. When a site is silent, the script checks its own connection
and asks again if that was the cause. No recorded round needed it.

**Outcomes.** `served` is status 200 with a real page. `challenge` is a page that asks for a
JavaScript or human check. `refused` is any other 4xx, and Anubis's "Access Denied", which comes
with status 200. `limited` is 429, `error` is 5xx and `silent` is no answer. A site counts in a
round only if no client got one of the last three.

**Counting.** Sites that belong together answer alike. 23 blogs in the sample are on WordPress.com,
and a rule of that host would count 23 times. So every operator has one vote (`TOGETHER` in
`name_control.py`), and the majority of its sites decides. 228 sites make 170 operators. The test
is a two-sided exact sign test over the operators, with one vote each for all six rounds.

## Results on 228 sites

**Three groups.** Open sites served all 16 clients, closed ones none, selective ones some.

| Share of the operators | a1 | a2 | b1 | b2 | tor1 | tor2 |
| --- | --: | --: | --: | --: | --: | --: |
| Sites evaluated | 201 | 202 | 199 | 198 | 195 | 197 |
| Operators | 151 | 152 | 151 | 150 | 142 | 145 |
| Open | 36% | 37% | 54% | 53% | 47% | 48% |
| Selective | 39% | 37% | 29% | 29% | 24% | 24% |
| Closed | 25% | 26% | 17% | 18% | 29% | 29% |

**How often each client was served, among the selective sites.**

| Client | a1 | a2 | b1 | b2 | tor1 | tor2 |
| --- | --: | --: | --: | --: | --: | --: |
| `python` | 15% | 12% | 18% | 16% | 14% | 11% |
| `tls` | 15% | 12% | 18% | 18% | 11% | 11% |
| `honest` | 96% | 94% | 98% | 96% | 83% | 86% |
| `tls-honest` | 92% | 94% | 96% | 95% | 72% | 79% |
| `name` | 87% | 87% | 80% | 80% | 72% | 78% |
| `headers` | 87% | 86% | 80% | 80% | 67% | 72% |
| `full` | 94% | 94% | 90% | 90% | 80% | 85% |
| `curl` | 23% | 24% | 38% | 40% | 36% | 39% |
| `go` | 15% | 12% | 22% | 22% | 31% | 25% |
| `java` | 28% | 26% | 49% | 49% | 39% | 44% |
| `node` | 28% | 26% | 51% | 51% | 39% | 42% |
| `scrapy` | 12% | 9% | 20% | 22% | 17% | 19% |
| `bot` | 95% | 95% | 91% | 91% | 81% | 86% |
| `contact` | 97% | 97% | 96% | 93% | 81% | 83% |
| `none` | 18% | 16% | 31% | 31% | 39% | 31% |
| `bare` | 92% | 91% | 89% | 89% | 69% | 72% |

**What each further step opens.** The share of all operators that served at least one of the clients so far. The
honest name does most of the work, and a full imitation adds little.

| Clients tried | a1 | a2 | b1 | b2 | tor1 | tor2 |
| --- | --: | --: | --: | --: | --: | --: |
| library's name | 42% | 41% | 59% | 58% | 50% | 50% |
| plus an own name | 74% | 72% | 82% | 81% | 67% | 68% |
| plus a full profile | 75% | 74% | 83% | 82% | 69% | 70% |
| any of the clients | 75% | 74% | 83% | 82% | 71% | 71% |

**Two clients compared.** Operators that served only the first, and only the second.

| Clients | a1 | a2 | b1 | b2 | tor1 | tor2 | All | p |
| --- | --: | --: | --: | --: | --: | --: | --: | --: |
| `honest` / `python` | 49 : 0 | 48 : 0 | 36 : 0 | 36 : 0 | 26 : 1 | 27 : 0 | 62 : 0 | < 0.001 |
| `name` / `python` | 47 : 4 | 47 : 3 | 31 : 3 | 32 : 3 | 24 : 3 | 26 : 2 | 58 : 4 | < 0.001 |
| `full` / `python` | 50 : 2 | 50 : 2 | 35 : 2 | 36 : 2 | 27 : 3 | 29 : 2 | 62 : 3 | < 0.001 |
| `none` / `python` | 4 : 2 | 4 : 2 | 8 : 2 | 9 : 2 | 9 : 0 | 7 : 0 | 12 : 3 | 0.035 |
| `honest` / `full` | 4 : 3 | 4 : 4 | 5 : 1 | 4 : 1 | 4 : 2 | 4 : 3 | 6 : 4 | 0.75 |
| `honest` / `headers` | 7 : 1 | 6 : 1 | 8 : 0 | 7 : 0 | 7 : 1 | 7 : 2 | 9 : 1 | 0.021 |
| `honest` / `name` | 6 : 1 | 5 : 1 | 8 : 0 | 7 : 0 | 4 : 0 | 4 : 1 | 9 : 2 | 0.065 |
| `tls` / `python` | 0 : 0 | 0 : 0 | 0 : 0 | 1 : 0 | 0 : 1 | 0 : 0 | 1 : 1 | 1.00 |
| `tls-honest` / `honest` | 1 : 4 | 1 : 2 | 1 : 3 | 1 : 2 | 1 : 5 | 2 : 5 | 1 : 7 | 0.070 |
| `full` / `headers` | 5 : 0 | 5 : 0 | 5 : 0 | 5 : 0 | 6 : 1 | 6 : 1 | 6 : 1 | 0.12 |
| `full` / `name` | 5 : 1 | 5 : 1 | 5 : 1 | 5 : 1 | 4 : 2 | 4 : 2 | 8 : 2 | 0.11 |
| `name` / `headers` | 3 : 3 | 3 : 2 | 3 : 3 | 3 : 3 | 4 : 2 | 4 : 2 | 4 : 5 | 1.00 |
| `bare` / `honest` | 0 : 3 | 0 : 2 | 0 : 4 | 0 : 3 | 0 : 5 | 0 : 5 | 0 : 6 | 0.031 |
| `bot` / `honest` | 1 : 1 | 2 : 1 | 0 : 3 | 0 : 2 | 1 : 2 | 1 : 1 | 3 : 3 | 1.00 |
| `contact` / `honest` | 1 : 0 | 2 : 0 | 0 : 1 | 0 : 1 | 0 : 1 | 0 : 1 | 2 : 3 | 1.00 |

**How steady it is.** Two rounds from one address differ in 0.5 to 0.8 of 100 answers. Two rounds
from different addresses differ in 9 to 19. The counts depend on the address, and the order of
the clients hardly does.

**Which order is best.** `procedure.py` scores orders of clients on the six rounds and prints the figures for the
procedure in the white paper. The order was chosen on the first round from each address, and the second gave the same picture:

- **The honest name once** gets most of what all 16 clients get together. From home it was served by more operators than
  all 16 were from the data centre or through Tor.
- **A full imitation is worth one request after a challenge,** and next to nothing after a plain 403. Asked only then, it opens the same
  sites from home as when it is always asked, with fewer refusals.
- **The same request again** opened 2 of 136 sites in the second round.
- **From the data centre, one request more from home** opened about ten operators in 100. From home, no other address opened
  a site that had challenged both clients.
- **At five sites of three large operators** the honest name was served in 16 of 30 requests from the data centre and in all 25
  from home. The full imitation was served every time, and the honest name over Chrome's connection in 4 of 15 from the data centre.
- **A real browser** opened 17 of 21 sites that had shown a challenge before, and 1 of 6 that had refused without one. With it, about
  88 of 100 operators would be reached from home. That is an estimate: the browser runs are older and were made elsewhere.

**What the pages were.** 16 sites of 11 operators show something else by now: betting pages, films, a webcam site, a
defaced page, or a notice that the site has closed. They stay in the figures, because the question is how a client
is treated. Without them the honest name is served by 0.1 to 1.4 operators in 100 fewer. About six more operators answer every
client with an error, a parking page or an empty page. They count as closed and are broken.

## Results for the names

Only the name varies, on Python's connection and headers. The numbers are operators that served
`my-app/1.0` and not this name. The reverse never happened. From the data centre 126 operators were
evaluated, from home 127 and through Tor 118.

| Label | Name | Data centre | Home | Tor |
| --- | --- | --: | --: | --: |
| `exact` | `python-requests/2.34.2` | 48 | 34 | 26 |
| `capitals` | `Python-Requests/2.34.2` | 9 | 13 | 9 |
| `no version` | `python-requests` | 48 | 33 | 26 |
| `inside` | `my-app/1.0 python-requests/2.34.2` | 48 | 33 | 26 |
| `python word` | `python-app/1.0` | 5 | 10 | 6 |
| `curl word` | `my-curl-app/1.0` | 2 | 7 | 5 |
| `invented 2` | `qzx-tool/3.2` | 0 | 1 | 0 |
| `urllib` | `Python-urllib/3.14` | 83 | 95 | 79 |
| `perl` | `libwww-perl/6.81` | 80 | 91 | 75 |
| `httpx` | `python-httpx/0.28.1` | 44 | 28 | 20 |
| `aiohttp` | `Python/3.14 aiohttp/3.13.2` | 45 | 29 | 19 |
| `axios` | `axios/1.13.2` | 40 | 22 | 15 |
| `okhttp` | `okhttp/5.3.2` | 5 | 7 | 3 |
| `wget` | `Wget/1.25.0` | 43 | 24 | 17 |
| `mozilla` | `Mozilla/5.0` | 48 | 28 | 20 |

**The control pages.** Three pages are on `workers.dev` and `pages.dev`, where Browser Integrity
Check cannot be turned off. They refused `Python-urllib` and `libwww-perl` with error 1010 from every
address, and served every other name, all 16 clients and the request without a name. So this check
is not what refuses `python-requests`.

## Results on a page with known settings

`own_site.py` asked a page behind Cloudflare, on the Free plan, whose settings were switched on one
at a time. The 31 clients are the 16 above, the names of the last table, and a known AI crawler
(`ai crawler`). It waited 40 seconds after each change. All three requests of a client always got
the same answer.

Clients that were refused or challenged, out of 31:

| Setting | Data centre | Home | Tor |
| --- | --: | --: | --: |
| Everything off | 0 | 0 | 0 |
| Browser Integrity Check | 2 | 2 | 2 |
| Bot Fight Mode | 18 | 0 | 0 |
| Both of these | 18 | 2 | 2 |
| Block on AI bots | 1 | 1 | 1 |
| Under Attack Mode | 31 | 31 | 31 |

- **Everything off:** nobody is refused.
- **Browser Integrity Check:** `urllib`, `perl`, with status 403 and error 1010.
- **Bot Fight Mode,** from the data centre: a challenge with status 403 for `python`, `tls`, `curl`, `go`, `java`, `node`, `scrapy`, `none`, `no version`, `inside`, `urllib`, `perl`, `httpx`, `aiohttp`, `axios`, `wget`, `mozilla`, `ai crawler`.
  Served: `honest`, `tls-honest`, `name`, `headers`, `full`, `bot`, `contact`, `bare`, `capitals`, `python word`, `curl word`, `invented 2`, `okhttp`. It challenged nobody from the home connection or through Tor.
- **Block on AI bots:** `ai crawler`, with status 403 and no error code.
- **Under Attack Mode:** a challenge for everybody, the complete browser profile included.

Bot Fight Mode is accepted only together with JavaScript Detections (`enable_js`), so that was on as
well in the two cases with it. It adds a script to HTML pages, which none of these clients run.

**Do other sites answer like this page?** Operators behind Cloudflare, by round:

| Operators that | a1 | a2 | b1 | b2 | tor1 | tor2 |
| --- | --: | --: | --: | --: | --: | --: |
| Challenge `python`, serve `honest` | 41 | 40 | 19 | 19 | 16 | 16 |
| Of these, answer all 16 clients like the test page | 35 | 35 | 10 | 10 | 9 | 9 |

26 operators showed this pattern only from the data centre. In `b1`, from home, 21 of the 26 that were evaluated
served every client. That is what Bot Fight Mode would do.

**A prediction that held.** The first run on the page used 21 clients. Before the other 10 names were
sent, the recorded sites with the pattern were used to predict the answers: a challenge for
`no version`, `httpx`, `aiohttp`, `axios`, `wget` and `perl`, and a page for `okhttp`, `python word`,
`curl word` and `invented 2`. All ten came out that way. The 21 earlier answers came back unchanged,
and the second run is the one in the file.

## What this does not show

- **Which setting a site uses.** Nobody outside can see it. The same answers to 16 clients are strong
  evidence and no proof.
- **What refuses names through Tor and from the home connection.** Super Bot Fight Mode and Bot
  Management share their technology with Bot Fight Mode, according to Cloudflare, and need a paid
  plan. Neither was tested, nor were an operator's own rules. The setting for content bots does refuse
  names through Tor, but with a plain text of 25 bytes, which none of the 228 sites sent to `python`.
- **Why half a disguise is refused.** No setting in `own-site.json` refused `name` or `headers`, apart
  from Under Attack Mode. The large test found one case of it: Bot Fight Mode challenges Chrome's name over
  the connection of Node, and serves it over those of Python and Go.
- **Anything beyond the first page of a site,** or after JavaScript has run.
- **Other kinds of site.** The sample is novels and comics. The data centre and the home results come
  from one address each.

## What went wrong, and what was changed

- **Blogs counted one by one.** An early result said that the honest name did much better than the
  full profile through Tor. Most of those sites were blogs on WordPress.com. Counting operators
  removed the difference, and the claim was dropped.
- **Two sites taken for one operator.** `syosetu.org` and `syosetu.com` share a name and nothing else.
- **Closed sites counted as sites.** Four domains answered with a notice or a parking page.
- **Sites that had changed hands.** 16 more were found only when the titles of the pages were read. The one operator that answers
  406 to a client without a browser's headers is among them, so the advice for that status rests on a webcam site.
- **A refusal counted as a page.** Anubis turns a listed name away with status 200. `load()` corrects
  it, so the files still hold `served` there.
- **A lost connection read as silent sites.** `patient()` now waits for the connection and asks again.
- **The test page was called blank.** The example Worker answers with two words, which elsewhere is
  an empty shell. `own_site.py` counts it as served.
- **Bot Fight Mode was not accepted at first,** because `enable_js` was missing. The run stopped, put
  the settings back, and lost two results that it had not saved. It now saves after every setting.

## Doing it again

```bash
# offline, prints the figures
uv run python livetest/name_control.py report
uv run python livetest/own_site.py report
uv run python livetest/procedure.py

# a new round, a file of its own; add `tor` to go through the tor-pool
uv run --with brotli --with backports.zstd python livetest/name_control.py run LABEL
uv run --with brotli --with backports.zstd python livetest/name_control.py words LABEL

# the page with known settings; its docstring says what it needs
uv run --with brotli --with backports.zstd python livetest/own_site.py check
uv run --with brotli --with backports.zstd python livetest/own_site.py run LABEL tor
```

- `report` counts every round in this folder, so a new label changes its column `all`.
- `own_site.py report` compares with the case called `datacentre`. Keep that label for a data centre.
- `own_site.py` puts every setting back, also after an error. If it was killed, run it with `restore`.
- Delete the API token when the test is over. The address, the zone and the token are never written
  to this folder.
