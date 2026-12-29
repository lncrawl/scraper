# By hand, without this library

The library does steps 2 and 4 to 6 for you. This page is for a script that does not use it, and for
anyone who wants to see how little is needed for most sites. The reasons are in the
[white paper](https://lncrawl.github.io/scraper/whitepaper/Cloudflare_Bypass.pdf).

Try these in order, and stop at the first one that works:

1. An official API, a feed or an export.
2. The copy in the Wayback Machine, if an older one is good enough.
3. The JSON that the page loads its content from.
4. A client that imitates a current browser in full.
5. After a challenge, a plain HTTP client with a name of its own and nothing else, once.
6. If the challenge is still there, a real browser, once, and the client of step 4 with its cookies after that.
7. Permission from the site, or leave it alone. After a `403` without a challenge, from the last address you have, go here at once.

Start from your own home connection if you have one. In our tests one request from there was served by more
operators than sixteen different clients were from a data centre. If your program has to run on a server, take
steps 4 and 5 there, and at a site that still turns you away take them once more from home, or through Tor if you
have no such connection. That raised the operators served from 74 or 75 in a hundred to 81 or 82 from home, and
to 80 through Tor. From home to Tor it gains next to nothing.

## From the archive

The Wayback Machine has most public pages as static HTML, and old versions that the site no
longer offers. A copy can be out of date or incomplete, and the archive has a rate limit of its own.

```python
import requests

CDX = "https://web.archive.org/cdx/search/cdx"
WEB = "https://web.archive.org/web"


def latest(url):
    params = {"url": url, "filter": "statuscode:200", "output": "json", "limit": -1}
    r = requests.get(CDX, params=params, timeout=60)
    r.raise_for_status()
    rows = r.json()
    if len(rows) < 2:
        return None  # the first row is the header: nothing is archived
    r = requests.get(f"{WEB}/{rows[-1][1]}id_/{url}", timeout=60)
    r.raise_for_status()
    return r.text
```

A negative `limit` asks for the newest captures, and `id_` returns the page without the archive's
toolbar.

## From the site's own API

Many pages load their content as JSON. Open the page in your browser, look at the requests in the
network panel, and ask for that address yourself. It survives a redesign of the page.

It is not exempt from protection. A challenge can answer any request, and it is always
`text/html`, so check the content type before you parse the reply.

## As a browser

Imitate a browser completely, or not at all. Use one session, one address and one current
profile, and leave the headers to the profile. Add a proxy only when something shows that the
address is what is refused.

```python
from curl_cffi import requests

s = requests.Session(impersonate="chrome")
r = s.get(url, timeout=30)

if r.headers.get("cf-mitigated") == "challenge":
    ...  # not the page, whatever the status
```

Write `"chrome"` and not `"chrome120"`. The plain name follows the newest profile in the installed
version, as long as you keep the package up to date.

## With a name of your own

Some sites challenge only a client that says it is a browser. So after a challenge, ask once more
with a plain client and a name that is yours:

```python
import requests

s = requests.Session()
s.headers["User-Agent"] = "shelf-sync/2.1"  # make up your own
r = s.get(url, timeout=30)
```

In our tests this was served at 4 of the 35 operators that had challenged the profile, and at none
of 26 after a plain `403`. The two counts are too small to tell apart by a test, so asking only
after a challenge saves requests and is not a proven rule. As a first request it was served by
slightly fewer operators than the profile, and at five of the largest sites the answer to a name
changed from one run to the next when it came from a data centre.

Three things about the name:

- Make it up. Our figures are for names that were on no list: `my-app/1.0`, which is the example
  in Cloudflare's own documentation, and a made-up one that was treated the same way. A name is
  one string for a site to refuse, and one that many unwelcome clients send can be listed the
  day after it works.
- Do not add a library's name to it, or a text such as `crawler` or `curl/`. Sites refuse those for
  the text alone. The word `bot` made no difference.
- Do not add a browser's name or headers to it. Over a connection that is not a browser's they
  contradict it: nine operators served a plain name and not the half imitation, and one or two did
  the reverse. That is few operators, so take it as a hint.

## After a challenge

A browser can clear a challenge once, and the client that imitates it, from [As a browser](#as-a-browser),
can go on from there with the cookies that the browser got. The client with a name of your own cannot:
the cookies belong to the browser. The clearance belongs to the address, the `User-Agent` and the TLS profile
together, so none of them may change. Throw it away as soon as the site refuses it, whatever date
its cookie carries.

[`examples/`](examples.md) shows this with the library, which keeps the three together.

## What a refusal means

| Reply | Meaning | First thing to do |
| --- | --- | --- |
| Header `cf-mitigated` | A challenge page | Ask once under a name of your own, then use a browser |
| `200` with a very small body, or another title | A challenge, a parked domain, or a site that has changed hands | Look at it before you parse it |
| `403` without a code or challenge | The address, or a rule of the operator | From a server, ask once from home. Then ask the operator, or stop |
| `403` with `Accept-Signature` | [Signed requests](web-bot-auth.md) only | Register, or stop |
| `404` or `406` to a library's default name | Perhaps a refusal in disguise | Ask again with a name of your own |
| Error `1006` to `1009` | The address or the country is banned | Stop, or use another address |
| Error `1010` | The name of the client is refused | Send a name of your own |
| Error `1020` | A rule of the operator | Send the operator the Ray ID |
| `429`, error `1015` | A rate limit | Slow down, and keep the address |
| `503` | Mostly a fault at the site | Try again later |

Changing the address after every `403` is the common mistake. It throws away an identity that may
have been fine, with its clearance and its history.

## What no longer works

- **Solving the challenge in Python.** Libraries like the old `cloudscraper` cannot produce what
  the challenge measures in a browser.
- **Asking again at once.** Of 153 sites that had turned the profile away, 2 served it when it asked a second time.
- **An old profile.** A copy of a browser that nobody runs any more stands out by itself.
- **Random ciphers or headers.** They match no browser, and they break the clearance.
- **A new proxy every few requests.** The same: the clearance and the history go with the address.
- **Using a Turnstile token twice.** Each is meant for one use.
- **Loading the page again to look less suspicious.** Session checks go on across reloads.
- **The stealth plugin of `playwright-extra`.** It has had no commits since March 2023.
