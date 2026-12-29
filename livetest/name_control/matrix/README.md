# Log of the large test

The first test on a page of one's own ([own-site.json](../own-site.json)) asked 31 clients under six
settings. This one asks for everything that could change the answer, one thing at a time: the name,
the connection, the headers, the path, the method, the order, the address and all 16 settings of
Cloudflare's Free plan that turn clients away or might. It holds 103,414 requests. This page says
what was asked, what came out, what went wrong and what was left out. Every figure is counted from
the files in this folder.

## In short

| Question | Answer |
| --- | --- |
| How steady are the answers? | 8,669 cases were asked more than once, in one run or in several. 35 of them got different answers, every one under the setting for content bots. |
| What does Browser Integrity Check look for? | Names from the block list of Bad Behavior, an old open-source filter against spam. Version 2.2.14 of that list explains every one of the 440 names that were refused, out of 2,976. It looks at a few headers too, and never at the connection. |
| What does Bot Fight Mode look for? | A few dozen words in the name, and old connections. It leaves files open. It does so for the data centre address only. |
| What does the setting for content bots look for? | The same words in the name, and the names of the headers together with the connection. The headers that Python and Go send by themselves are refused with any name. One made-up header more, and they are served. |
| Does a changed header help or harm? | Only there. None of the 191 recorded header changes mattered to Bot Fight Mode from the data centre, and 2 of 32 to Browser Integrity Check. |
| Does it matter what was asked before? | Mostly not. A refused name did not spoil the next request, 60 requests at once changed nothing, and 2,000 refused requests did not spoil others with the same headers. One change under the setting for content bots stays unexplained. |
| Which change gets a refused request in? | Each check gives way to its own kind of change. A name of one's own gets past a list of names, a current connection past the list of old ones, one odd header past the setting for content bots, and another address past Bot Fight Mode as a whole. Nothing that a script can change gets past Under Attack Mode. |
| Do real sites follow these rules? | Yes. For 35 operators nine answers were predicted. All nine were right for 23 of them, and eight or more for 33. |

## What was asked

**Settings.** One at a time, with everything else off. The numbers are the 53 cases that were asked
everywhere, among them the clients of the main experiment and the known AI crawlers. "Turned away"
is a refusal or a challenge.

| Setting | Field in Cloudflare's API | Data centre, turned away | Home, turned away | Tor, turned away |
| --- | --- | --: | --: | --: |
| Everything off | none | 0 of 52 | 0 of 52 | 0 of 52 |
| Browser Integrity Check | `browser_check` | 2 of 52 | 2 of 52 | 2 of 52 |
| Bot Fight Mode | `fight_mode`, `enable_js` | 38 of 52 | 0 of 52 | 0 of 52 |
| Block on AI bots | `ai_bots_protection`, `ai_training` | 9 of 52 | 9 of 52 | 9 of 52 |
| Under Attack Mode | `security_level` | 52 of 52 | 52 of 52 | 52 of 52 |
| JavaScript Detections | `enable_js` | 0 of 52 | - | 0 of 52 |
| Block on AI bots, pages with ads only | `ai_bots_protection`, `ai_training` | 9 of 52 | - | 9 of 52 |
| AI crawlers: training | `ai_training` | 9 of 52 | 9 of 52 | 9 of 52 |
| AI crawlers: search | `ai_search` | 1 of 52 | - | 1 of 52 |
| AI crawlers: user | `ai_user` | 1 of 52 | - | 1 of 52 |
| AI agents | `ai_agents` | 1 of 52 | - | 1 of 52 |
| Content bots | `content_bots_protection` | 39 of 52 | - | 40 of 52 |
| Crawler trap (AI Labyrinth) | `crawler_protection` | 0 of 52 | - | 0 of 52 |
| Security level: essentially off | `security_level` | 0 of 52 | - | 0 of 52 |
| Security level: high | `security_level` | 0 of 52 | - | 0 of 52 |
| The first, second and AI block together | the three above | 38 of 52 | 11 of 52 | 11 of 52 |

The row for content bots depends on the run, for the reason given [below](#the-setting-for-content-bots).

**Cases.** Every request is one line in a `jsonl` file, and `block` says which question it belongs to.

| `block` | What varies |
| --- | --- |
| `names` | 203 names: spellings of `python-requests`, libraries, tools, browsers, invented names, search and AI crawlers |
| `links` | ten names over twelve connections, each with two sets of headers |
| `requests` | 18 paths, four more methods and plain HTTP |
| `headers` | 17 changes to one header each |
| `core` | the clients of the main experiment and the AI crawlers |
| `order`, `burst`, `after burst` | many requests in one session, and 60 at once |
| `profiles` | all 49 browser profiles of `curl_cffi` |
| `versions` | the same client with TLS 1.2, other ciphers, HTTP/1.1 or HTTP/3 |
| `parts` | every start and every end of a refused name, other capitals, and the name inside another one |
| `browsers` | every version of Chrome and Firefox from 40 to 170 as a name |
| `files` | 77 endings, 26 odd paths and two methods |
| `odd headers` | 15 headers that Bad Behavior refused |
| `header sets`, `header forms` | a library's own headers, and the same with one more, one less, other values or another order |
| `learning` | many requests with headers made up for the run, and what others with the same headers get then |
| `mixing` | two names alone, together, and in turn |
| `old list` | every string that any version of Bad Behavior looked for, in six positions |
| `catalogue` | 1,535 names, one for every crawler in the list `crawler-user-agents` |
| `sentinel`, `settling` | four known names between the others, and nine after a change |

**Runs.**

| File | Route | Requests | Cases | Settings | No answer |
| --- | --- | --: | --: | --: | --: |
| `tor-1` | Tor | 270 | 153 | 3 | 0 |
| `tor-2` | Tor | 4904 | 2009 | 12 | 6 |
| `tor-3` | Tor | 3322 | 1651 | 2 | 1 |
| `tor-4` | Tor | 8694 | 2182 | 14 | 8 |
| `tor-5` | Tor | 3918 | 0 | 2 | 0 |
| `tor-6` | Tor | 2106 | 144 | 1 | 1 |
| `tor-7` | Tor | 612 | 144 | 1 | 0 |
| `tor-8` | Tor | 2032 | 22 | 1 | 0 |
| `tor-9` | Tor | 268 | 22 | 1 | 0 |
| `home-1` | Home | 7484 | 2132 | 7 | 76 |
| `tor-10` | Tor | 537 | 96 | 1 | 0 |
| `tor-11` | Tor | 198 | 0 | 1 | 0 |
| `datacentre-1` | Data centre | 270 | 153 | 3 | 0 |
| `datacentre-2` | Data centre | 5502 | 2135 | 12 | 0 |
| `datacentre-3` | Data centre | 568 | 122 | 1 | 0 |
| `datacentre-4` | Data centre | 9019 | 6119 | 2 | 0 |
| `datacentre-5` | Data centre | 32282 | 18760 | 14 | 0 |
| `datacentre-6` | Data centre | 1301 | 805 | 1 | 0 |
| `datacentre-7` | Data centre | 3408 | 0 | 2 | 0 |
| `datacentre-8` | Data centre | 1984 | 1048 | 2 | 0 |
| `datacentre-9` | Data centre | 1584 | 144 | 1 | 0 |
| `datacentre-10` | Data centre | 828 | 144 | 1 | 0 |
| `datacentre-11` | Data centre | 1984 | 33 | 1 | 0 |
| `datacentre-12` | Data centre | 1786 | 33 | 1 | 0 |
| `datacentre-13` | Data centre | 909 | 96 | 1 | 0 |
| `datacentre-14` | Data centre | 7644 | 0 | 1 | 0 |

A case is one combination of setting, name, connection, headers, path and method. A run that is not
listed under a setting below did not ask for it.

## How a run works

1. Every client is sent to a local server first. The run stops unless each name arrives as intended.
2. The settings of the zone are saved, and put back at the end, also after an error.
3. One setting is switched on. Nine known names are then asked again and again, until no answer has
   changed for 25 seconds. This took 30 to 301 seconds.
4. All cases of that setting are sent in a random order, 16 at a time, or 10 through Tor, where each
   worker has a session of its own. Every 20th request is one of four known names, so that a change
   in the middle would show. There was none.

The page is the example Worker of Cloudflare's dashboard. It answers every path with the same two
words, so a refusal can only come from Cloudflare. With everything off, no request was refused.

Software: Python 3.11, `requests` 2.34.2, `curl_cffi` 0.17.1, curl 8.13.0 for Windows (Schannel), Go
1.27.5 and Node 26.15.1.

**How each setting says no.** This tells them apart from outside:

| Answer | Setting |
| --- | --- |
| 403, HTML, error code 1010 | Browser Integrity Check |
| 403, HTML, a challenge of the type `managed` | Bot Fight Mode and Under Attack Mode, with the same headers and page |
| 403, plain text of 25 bytes | the settings for AI bots, AI agents and content bots |

## One change at a time

Every request that was refused at the data centre address is compared with the recorded one that differs in a single
thing. The numbers say how many of those were served. A dash means that no such pair was asked.

| Changed | Browser Integrity Check | Bot Fight Mode | Content bots | Block on AI bots | Under Attack Mode |
| --- | --: | --: | --: | --: | --: |
| `my-app/1.0` instead of the name | 441 of 443 | 1169 of 1217 | 121 of 166 | 73 of 73 | 0 of 63 |
| Chrome's name instead | 440 of 442 | 1138 of 1201 | 109 of 164 | 73 of 73 | 0 of 46 |
| Chrome 154's connection, the name is listed | - | 0 of 118 | 0 of 101 | - | 0 of 3 |
| Chrome 154's connection, the name is not listed | - | 66 of 66 | 42 of 42 | - | - |
| home or Tor instead of the data centre | 0 of 359 | 571 of 571 | 0 of 243 | 0 of 18 | 0 of 146 |
| a made-up header more | - | 0 of 2 | 10 of 10 | - | - |
| another change to a header | - | 0 of 35 | 13 of 70 | - | - |
| a file with one of 77 endings | 0 of 77 | 86 of 154 | 0 of 77 | 0 of 77 | 0 of 156 |

- **Each check gives way to its own kind of change.** Whoever changes something else gains nothing.
- **Two checks in one.** Bot Fight Mode judges the name and the connection apart. A listed name stays challenged over
  Chrome's connection, and an unlisted name is served as soon as the connection is a current one. The 48 requests
  that were still challenged as `my-app/1.0` all used a connection that is challenged with any name.
- **The address is a switch.** It decides whether Bot Fight Mode looks at a request at all. Under no other setting did
  another address open what the data centre address was refused.
- **The reverse happened once.** Under the setting for content bots, the headers that go with the profile of Chrome 154 were
  served in all 16 requests from the data centre and refused in all 16 through Tor.

## Browser Integrity Check

**It follows an old list.** Bad Behavior was a filter for PHP sites, and every version of it can still
be downloaded. Each version is a prediction for the 2,976 names that were sent:

| From version | Refused as predicted | Predicted but served | Refused, not predicted |
| --- | --: | --: | --: |
| `2.0.11` | 264 | 41 | 176 |
| `2.0.14` | 264 | 38 | 176 |
| `2.0.18` | 267 | 38 | 173 |
| `2.0.21` | 284 | 34 | 156 |
| `2.0.22` | 284 | 37 | 156 |
| `2.0.24` | 286 | 37 | 154 |
| `2.0.30` | 289 | 35 | 151 |
| `2.0.35` | 293 | 35 | 147 |
| `2.0.39` | 293 | 32 | 147 |
| `2.0.49` | 293 | 30 | 147 |
| `2.1.0` | 306 | 30 | 134 |
| `2.1.8` | 320 | 27 | 120 |
| `2.2.7` | 328 | 27 | 112 |
| `2.2.8` | 377 | 83 | 63 |
| `2.2.9` | 387 | 83 | 53 |
| `2.2.11` | 434 | 84 | 6 |
| `2.2.14` | 440 | 79 | 0 |
| `2.2.15` | 440 | 84 | 0 |
| `2.2.17` | 440 | 93 | 0 |
| `2.2.19` | 440 | 111 | 0 |

- No version explains the refusals better than 2.2.14, which is of April 2013. The later ones, up to 2017, explain
  no more of them and predict more that did not happen. So the check still uses the list as it was then.
- Cloudflare says so itself: the comments in its [client library](https://unpkg.com/cloudflare@3.1.0/src/resources/zones/settings/browser-check.ts)
  call the check "similar to Bad Behavior".
- Bad Behavior looked for some strings only at the start of a name and for others anywhere. The check
  still makes the same difference:

| Where the entry stands | Listed for the start: refused | Listed for anywhere: refused |
| --- | --: | --: |
| the entry alone | 156 of 168 | 102 of 108 |
| the entry first, then `my-app/1.0` | 168 of 168 | 108 of 109 |
| `my-app/1.0`, then the entry | 0 of 168 | 102 of 109 |
| the entry in the brackets of a `Mozilla/5.0` name | 0 of 168 | 108 of 108 |
| the entry in small letters | 39 of 168 | 21 of 108 |

- Cutting names letter by letter gives back the entries themselves: `Java/1.`, `libwww-perl`, `lwp`, `LWP`, `Nikto/`, `PycURL`, `Python-urllib`, `sqlmap/`, `User-Agent: m`.
- Never refused, although version 2.2.14 has them: `ISC Systems iRc`, `Microsoft Internet Explorer/`, `Morfeus`, `psycheclone`, `user`, `Firebird/`, `Win95`, `Win98`, `WinME`, `Win 9x 4.90`, `Windows 3`, `Windows 95`, `Windows 98`, `Windows NT 4`, `Windows NT;`.
- Two header rules of the same filter are still there: a `Via` header that names a certain open proxy,
  and the made-up header `X-Aaaaaaaaaa`. Thirteen others made no difference.
- The connection never mattered, over 62 kinds, and no path was left open except `cdn-cgi/trace`.
- A request without a name was served over every connection, although Cloudflare's documentation says
  that such visitors are challenged.

Clients in use today that it refuses by their default name: `Python-urllib`, `PycURL`, `libwww-perl`,
Perl's `LWP`, and Java before version 9.

## Bot Fight Mode

**The words it looks for,** as far as the names that were sent can show. "Anywhere" means that the word
counts inside another word too.

| Shortest text that is challenged | Found in | Where it counts | Capitals |
| --- | --- | --- | --- |
| `AhrefsBot/` | `AhrefsBot/7.0` | anywhere | exact |
| `Amazonbot` | `Amazonbot/0.1` | anywhere | exact |
| `Applebot/` | `Applebot/0.1` | anywhere | exact |
| `archive.org_bot` | `archive.org_bot` | anywhere | exact |
| `axios` | `axios/1.13.2` | anywhere | exact |
| `Baiduspider/` | `Baiduspider/2.0` | anywhere | exact |
| `bingbot/` | `bingbot/2.0` | anywhere | exact |
| `Bytespider` | `Bytespider` | anywhere | exact |
| `CCBot/` | `CCBot/2.0` | anywhere | exact |
| `ChatGPT-User` | `ChatGPT-User/1.0` | anywhere | exact |
| `Claude-Search` | `Claude-SearchBot/1.0` | anywhere | exact |
| `Claude-User` | `Claude-User/1.0` | anywhere | exact |
| `ClaudeBot` | `ClaudeBot/1.0` | anywhere | exact |
| `cohere-ai` | `cohere-ai` | anywhere | exact |
| `crawler` | `my-crawler/1.0` | anywhere | any capitals |
| `cURL/` | `PycURL/7.45.6` | anywhere | any capitals |
| `curl` | `curl` | only alone | any capitals |
| `curl/` | `curl/8.17.0` | anywhere | any capitals |
| `Diffbot/` | `Diffbot/0.1` | anywhere | exact |
| `Go-http-client/` | `Go-http-client/2.0` | anywhere | exact |
| `go-resty` | `go-resty/2.16.5` | anywhere | exact |
| `Googlebot/` | `Googlebot/2.1` | anywhere | exact |
| `GPTBot/` | `GPTBot/1.3` | anywhere | exact |
| `GuzzleHttp` | `GuzzleHttp/7` | anywhere | exact |
| `headless` | `headless` | anywhere | any capitals |
| `Headless` | `HeadlessChrome/154.0.0.0` | anywhere | any capitals |
| `Java-http-client/` | `Java-http-client/21.0.5` | only at the start | any capitals |
| `Java/` | `Java/21.0.5` | anywhere | exact |
| `libwww-perl` | `libwww-perl/6.81` | anywhere | exact |
| `meta-externalagent/` | `meta-externalagent/1.1` | anywhere | exact |
| `Mozilla/5.` | `Mozilla/5.0` | only alone | exact |
| `node` | `node` | only alone | any capitals |
| `node` | `node-fetch/1.0` | anywhere | any capitals |
| `Node` | `Node.js/26` | anywhere | any capitals |
| `OAI-SearchBot/` | `OAI-SearchBot/1.3` | anywhere | exact |
| `Perplexity-User` | `Perplexity-User/1.0` | anywhere | exact |
| `PerplexityBot` | `PerplexityBot/1.0` | anywhere | exact |
| `PhantomJS/` | `PhantomJS/2.1.1` | anywhere | exact |
| `PowerShell` | `WindowsPowerShell/5.1.19041.6456` | anywhere | exact |
| `python-httpx` | `python-httpx/0.28.1` | anywhere | any capitals |
| `python-requests` | `python-requests/2.34.2` | anywhere | exact |
| `Python-urllib/` | `Python-urllib/3.14` | anywhere | exact |
| `python-urllib3/` | `python-urllib3/2.8.1` | anywhere | exact |
| `Python/` | `Python/3.14 aiohttp/3.13.2` | anywhere | exact |
| `reqwest` | `reqwest/0.12.24` | anywhere | exact |
| `RestSharp` | `RestSharp/112.1.0.0` | anywhere | exact |
| `Scrapy/` | `Scrapy/2.13.4` | anywhere | exact |
| `SemrushBot/` | `SemrushBot/7~bl` | anywhere | exact |
| `sindresorhus/got` | `got (https://github.com/sindresorhus/got)` | anywhere | exact |
| `undici` | `undici` | only alone | any capitals |
| `User-Agent` | `User-Agent: my-app/1.0` | anywhere | exact |
| `Wget/` | `Wget/1.25.0` | anywhere | exact |
| `YandexBot/` | `YandexBot/3.0` | anywhere | exact |

**Connections.** With the name `my-app/1.0`, which is served otherwise:

- challenged: `chrome100`, `chrome101`, `chrome104`, `chrome107`, `chrome110`, `chrome116`, `chrome99`, `chrome99_android`, `curl.exe`, `edge101`, `edge101-h1`, `edge99`, `safari153`
- served: `chrome119`, `chrome120`, `chrome123`, `chrome124`, `chrome131`, `chrome131_android`, `chrome133a`, `chrome136`, `chrome142`, `chrome145`, `chrome146`, `chrome150`, `chrome151`, `chrome151_macos`, `chrome152`, `chrome152_macos`, `chrome154`, `chrome154-h1`, `chrome154-h3`, `firefox133`, `firefox135`, `firefox144`, `firefox147`, `firefox153`, `firefox154`, `firefox155`, `firefox160`, `firefox160-h1`, `go`, `go-h1`, `node`, `node-tls12`, `requests`, `requests-ciphers`, `requests-tls12`, `safari155`, `safari170`, `safari172_ios`, `safari180`, `safari180_ios`, `safari184`, `safari184_ios`, `safari260`, `safari2601`, `safari260_ios`, `safari270`, `safari270_ios`, `tor145`, `urllib`

So an old browser profile is worse than Python's own connection. Forcing TLS 1.2 or other ciphers on
Python's connection changed nothing.

**Contradictions.** Chrome's name was challenged over the connection of Node, and over that of a browser that was kept to
HTTP/1.1 (`chrome154-h1`, `firefox160-h1`). Over those of Python and Go it was served. Firefox's name was served over that of Node, too.

**Versions of browsers.** Chrome and Firefox from 40 to 170 were tried as names, on Python's connection
and on that of Chrome 154. One of the 524 pairs was challenged: Chrome 142 on the connection of Chrome 154. It is not known why.

**Files.** The endings that are left open are the 43 that Cloudflare documents as static files, and
no other of the 77 that were tried. `/.well-known/` is open too. The documentation describes this for
paid plans.

**The address.** Not one request was challenged through Tor or from the home connection.

## The settings for AI crawlers

Who is refused, by name alone, from the data centre address:

| Name | All pages | Ad pages | Training | Search | User | Agents | Content bots | Bot Fight Mode |
| --- | --: | --: | --: | --: | --: | --: | --: | --: |
| `GPTBot` | no | no | no | yes | yes | yes | no | no |
| `OAI-SearchBot` | yes | yes | yes | yes | yes | yes | no | no |
| `ChatGPT-User` | yes | yes | yes | yes | yes | yes | no | no |
| `ClaudeBot` | no | no | no | yes | yes | yes | no | no |
| `Claude-User` | yes | yes | yes | yes | yes | no | no | no |
| `Claude-SearchBot` | yes | yes | yes | yes | yes | yes | no | no |
| `PerplexityBot` | yes | yes | yes | no | yes | yes | no | no |
| `Perplexity-User` | yes | yes | yes | yes | no | yes | no | no |
| `CCBot` | no | no | no | yes | yes | yes | no | no |
| `Bytespider` | no | no | no | yes | yes | yes | no | no |
| `Amazonbot` | no | no | no | yes | yes | yes | no | no |
| `meta-externalagent` | yes | yes | yes | yes | yes | yes | no | no |
| `Applebot` | yes | yes | yes | yes | yes | yes | no | no |
| `cohere-ai` | no | no | no | yes | yes | yes | no | no |
| `Diffbot` | no | no | no | yes | yes | yes | no | no |
| `Googlebot` | yes | yes | yes | yes | yes | yes | no | no |
| `bingbot` | yes | yes | yes | yes | yes | yes | no | no |
| `YandexBot` | yes | yes | yes | yes | yes | yes | no | no |

"All pages" and "Ad pages" are the two forms of the older switch for AI bots.

## The setting for content bots

It refuses with the same 25 bytes as the AI settings, from the data centre address and through Tor alike, and looks for
the same words as Bot Fight Mode. It also refuses names that no list can hold. The first runs called this unsteady. The
later ones show what it follows: the names of the headers, together with the connection.

Requests refused with the names `my-app/1.0` and Chrome's, from the data centre address. The headers are
those that the client sends by itself, with one change:

| Headers | Python | Go | `urllib` | curl (Schannel) | Chrome 154 |
| --- | --: | --: | --: | --: | --: |
| **nothing more** | 15 of 15 | 15 of 15 | 3 of 3 | 0 of 12 | 0 of 12 |
| plus `Connection: keep-alive` | 3 of 3 | 3 of 3 | 3 of 3 | - | - |
| plus a referrer | 12 of 12 | 12 of 12 | - | 0 of 12 | 0 of 12 |
| plus a cookie | 12 of 12 | 12 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Accept-Language` | 12 of 12 | 12 of 12 | - | 0 of 12 | 0 of 12 |
| a browser's `Accept` instead | 12 of 12 | 12 of 12 | - | 0 of 12 | 0 of 12 |
| `Accept: text/plain` instead | 3 of 3 | 3 of 3 | 3 of 3 | - | - |
| `Accept-Encoding: gzip` instead | 3 of 3 | 3 of 3 | 3 of 3 | - | - |
| without `Accept` | 3 of 3 | 3 of 3 | 3 of 3 | - | - |
| without `Accept-Encoding` | 3 of 3 | 3 of 3 | 2 of 3 | - | - |
| in another order | 3 of 3 | 3 of 3 | 2 of 3 | - | - |
| in small letters | 3 of 3 | 3 of 3 | 3 of 3 | - | - |
| plus `Sec-Fetch-Dest` | 12 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Upgrade-Insecure-Requests` | 11 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Sec-Fetch-Site` | 0 of 12 | 3 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Sec-Fetch-Mode` | 1 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Sec-Fetch-User` | 0 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus a referrer, all four `Sec-Fetch-*` and `Upgrade-Insecure-Requests` | 5 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus a made-up header | 0 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus a made-up header without a value | 0 of 3 | 0 of 3 | 0 of 3 | - | - |
| plus two made-up headers | 0 of 3 | 0 of 3 | 0 of 3 | - | - |

Through Tor:

| Headers | Python | Go | `urllib` | curl (Schannel) | Chrome 154 |
| --- | --: | --: | --: | --: | --: |
| **nothing more** | 15 of 15 | 15 of 15 | - | 0 of 12 | 12 of 12 |
| plus `Connection: keep-alive` | 3 of 3 | 3 of 3 | - | - | - |
| plus a referrer | 12 of 12 | 12 of 12 | - | 0 of 12 | 3 of 12 |
| plus a cookie | 12 of 12 | 12 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Accept-Language` | 12 of 12 | 12 of 12 | - | 0 of 12 | 0 of 12 |
| a browser's `Accept` instead | 12 of 12 | 12 of 12 | - | 0 of 12 | 0 of 12 |
| `Accept: text/plain` instead | 3 of 3 | 3 of 3 | - | - | - |
| `Accept-Encoding: gzip` instead | 3 of 3 | 3 of 3 | - | - | - |
| without `Accept` | 3 of 3 | 3 of 3 | - | - | - |
| without `Accept-Encoding` | 3 of 3 | 3 of 3 | - | - | - |
| in another order | 3 of 3 | 3 of 3 | - | - | - |
| in small letters | 2 of 3 | 3 of 3 | - | - | - |
| plus `Sec-Fetch-Dest` | 12 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Upgrade-Insecure-Requests` | 4 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Sec-Fetch-Site` | 0 of 12 | 1 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Sec-Fetch-Mode` | 0 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus `Sec-Fetch-User` | 0 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus a referrer, all four `Sec-Fetch-*` and `Upgrade-Insecure-Requests` | 2 of 12 | 1 of 12 | - | 0 of 12 | 4 of 12 |
| plus a made-up header | 0 of 12 | 0 of 12 | - | 0 of 12 | 0 of 12 |
| plus a made-up header without a value | 0 of 3 | 0 of 3 | - | - | - |
| plus two made-up headers | 0 of 3 | 0 of 3 | - | - | - |

- **Values do not count, and neither do order and capitals.** Another `Accept` or another language changes nothing.
- **Usual sets are refused, unusual ones are served.** A cookie, a language or a referrer is what scripts
  add most. A header that nobody else sends makes the request unknown, and it passes.
- **The set of a click changed sides.** Over Python's connection it was served in 332 of 337 requests in the run
  `datacentre-5`, and refused in 659 of 718 in `datacentre-7`, soon after. By then these tests had sent it
  tens of thousands of times. Its rarer variants were still served.
- **After a pause of about two hours it was served again,** in 118 of 118 requests of `datacentre-13`. The sets in the
  upper part of the table were refused before and after the pause. Those are the usual ones, and the change of the other one was temporary.
- **It could not be provoked.** Sets with a header made up for the run were used 200 or 2,000 times with a listed
  name, as often with an invented name, or not at all, and so was a set with one real header that Python does not send.
  Then `my-app/1.0` was asked with the same headers, from the data centre and through Tor, for 3 minutes after the short
  lesson and for 20 after the long one. Refused:

| The set had been used for | Before | Afterwards | In a later run |
| --- | --: | --: | --: |
| 200 requests with a listed name | 0 of 12 | 1 of 144 | 0 of 40 |
| 200 requests with an invented name | 0 of 12 | 0 of 144 | 0 of 40 |
| nothing | 0 of 12 | 2 of 144 | 0 of 40 |
| 2,000 requests with a listed name | 0 of 6 | 1 of 240 | - |
| 2,000 requests with an invented name | 0 of 6 | 1 of 240 | - |
| nothing | 0 of 6 | 1 of 240 | - |
| 2,000 requests with a listed name, with `Sec-Fetch-User` | 0 of 6 | 0 of 240 | - |
| nothing, with `Sec-Fetch-User` and `Sec-Fetch-Mode` | 0 of 6 | 1 of 240 | - |

So the reason for the change of sides stays open. What the figures do show: under this setting an honest
name does not protect a client, and a name alone does not explain a refusal.

## The public list of crawlers

Names refused, of those in the list:

| Setting | Data centre |
| --- | --: |
| Everything off | 0 of 1535 |
| Browser Integrity Check | 12 of 1535 |
| Bot Fight Mode | 298 of 1535 |
| Block on AI bots | 10 of 1535 |
| Block on AI bots, pages with ads only | 10 of 1535 |
| AI crawlers: training | 11 of 1535 |
| AI crawlers: search | 2 of 1535 |
| AI crawlers: user | 2 of 1535 |
| AI agents | 1 of 1535 |
| Content bots | 315 of 1535 |

## Real sites: predicted first, then asked

The rules above were turned into nine predictions for the operators that had answered all 16 clients of
the main experiment like the page in Bot Fight Mode. They were written into `predictions.py` before
the first request. The numbers are sites whose answer was as predicted.

| Request | Prediction | Data centre | Home | Tor |
| --- | --- | --: | --: | --: |
| `python-requests/2.34.2` | challenged | 38 of 38 | 11 of 11 | 10 of 10 |
| `my-app/1.0` | served | 37 of 38 | 11 of 11 | 10 of 10 |
| `my-crawler/1.0` | challenged | 38 of 38 | 11 of 11 | 10 of 10 |
| `spider` | served | 38 of 38 | 11 of 11 | 10 of 10 |
| `axios/1.13.2` | challenged | 38 of 38 | 11 of 11 | 10 of 10 |
| `Axios/1.13.2` | served | 38 of 38 | 11 of 11 | 10 of 10 |
| `my-app/1.0` over the connection of edge101 | challenged | 30 of 38 | 0 of 11 | 0 of 10 |
| `my-app/1.0` over the connection of chrome154 | served | 38 of 38 | 11 of 11 | 10 of 10 |
| `python-requests/2.34.2`, for `robots.txt` | served | 32 of 38 | 6 of 11 | 7 of 10 |

- From the data centre, 23 of 35 operators gave all nine answers and 10 gave eight. Of the 126
  operators without a prediction, 2 gave all nine.
- Through Tor, 9 operators had shown the pattern, and from home 10. They judge names in the same way, and none of
  them turned the old connection away. Bot Fight Mode does nothing at these two addresses, so the sites use something else
  with the same list of names.
- One request tells the two apart: an honest name over an old connection, from the data centre. Of the 29 sites that
  showed the pattern only there, 28 challenged it, as Bot Fight Mode does. Of the 9 that showed it from home as well, 2 did.
- The 37 sites with the pattern that answered from home are a test of the address. All had challenged the
  library's name from the data centre. From home 24 of them served it, and through Tor 22 of 37.

`../signatures/` has the answers of all sites to six clients, with the type of each challenge. How sites
turn `python-requests` away that serve `my-app/1.0`, in operators:

| Answer | `datacentre-1` | `datacentre-2` | `home-1` | `tor-1` |
| --- | --: | --: | --: | --: |
| challenge 403 managed Cloudflare | 38 | 37 | 16 | 15 |
| refused 406 apache | 3 | 3 | 3 | 3 |
| refused 403 Cloudflare | 1 | 1 | 6 | 4 |
| refused 403 nginx | 1 | 1 | 2 | 1 |
| refused 401 | 1 | 0 | 2 | 1 |
| challenge 403 non-interactive Cloudflare | 1 | 1 | 1 | 1 |
| refused 403 CloudFront | 1 | 1 | 1 | 1 |
| refused 403 tengine | 1 | 1 | 1 | 1 |
| refused 436 parking | 1 | 1 | 1 | 0 |
| refused 403 apache | 1 | 1 | 1 | 0 |
| challenge 403 interactive Cloudflare | 0 | 0 | 2 | 1 |
| refused 406 Cloudflare | 0 | 0 | 1 | 1 |
| refused 403 | 0 | 0 | 0 | 1 |

The data centre address was asked twice, before and after the large runs. Of 1,252 answers 5 had become worse and
1 better, so the test hardly harmed it.

## Considered, and not done

| Case | Why not |
| --- | --- |
| Super Bot Fight Mode, Bot Management, managed rules | They need a paid plan |
| An operator's own rules | There are as many as operators. The predictions above are the test for them |
| A browser that runs JavaScript | A different question: whether a challenge can be solved, not who gets one |
| Content bots and the lists of crawlers from the home connection | The setting refused from both other kinds of address, and people live behind this one. It should not get a bad name from a test |
| IPv6 | The data centre address has none |
| Other data centres, mobile networks | One address each was at hand. The data centre result is that of one address |
| Attacks in the address or the body | Bad Behavior refused some. They are attacks on a database, and were left out on purpose |
| A long time between two runs | All runs were made close together. A list can change any day |
| Many requests for hours | A limit on the rate is a setting of its own, and was off |

## What went wrong, and what was changed

- **A wait that was too short.** In the runs `datacentre-2` and `tor-2` a setting was given 20 seconds. Most
  servers follow within 11, but some answered by the old setting for a minute and more. In the settings that
  lasted less than a minute this mixed two settings up. `own_report.py` leaves those out (`UNSETTLED`), and
  they were measured again after the script had learned to wait.
- **The block on AI bots was not taken.** Cloudflare ignores it when another AI field is sent along. It is
  sent alone now. The first run went on without it.
- **A name where none was wanted.** After a change to the script, browser profiles sent their own name. The
  check before the run stopped it, and nothing was recorded.
- **A run that broke off.** `datacentre-4` and `tor-3` stopped after two settings, because a list was moved
  while it was in use. The rest is in the next run. The script now reads everything before it starts.
- **Tests counted as pages.** Anubis sends its test with status 200, and `../signatures/` holds `served` for 19 such
  answers to `headers` and `full`. `signatures.py report` corrects them. No other figure on this page uses them.
- **Pages that a virus scanner blocks.** Some closed sites answer with a page that forwards visitors. Copies
  of them were saved, never opened, and removed. Only refusals are kept since then.
- **Early conclusions that were wrong.** The first trial suggested that the connection never counts. It used
  current connections only. Under the setting for content bots, the name seemed to be all that counts, because all names had
  been sent with one set of headers. Then the address seemed to have got a bad name, until the same address was served with one header more.

## Doing it again

```bash
# offline: everything on this page, or one section of it
uv run python livetest/own_report.py
uv run python livetest/own_report.py list "bot fight mode"
uv run python livetest/signatures.py report
uv run python livetest/predictions.py report

# a page of one's own; own_site.py says what it needs
uv run python livetest/own_matrix.py lists
uv run --with brotli --with backports.zstd python livetest/own_matrix.py switches
uv run --with brotli --with backports.zstd python livetest/own_matrix.py run ROUTE tor
```

A full run takes most of an hour, and a free Worker answers 100,000 requests a day. The lists of names
are other people's work and are downloaded, not kept here: `crawler-user-agents` (MIT licence) and Bad
Behavior (LGPL).
