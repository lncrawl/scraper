# By hand, without this library

The library does all of this for you. This page is for a script that does not use it, and for
anyone who wants to see how little is needed for most sites. The reasons are in the
[white paper](https://lncrawl.github.io/scraper/whitepaper/Cloudflare_Bypass.pdf).

Try these in order, and stop at the first one that works:

1. An official API, a feed or an export.
2. The copy in the Wayback Machine, if an older one is good enough.
3. The JSON that the page loads its content from.
4. A plain HTTP client with a name of its own.
5. After a challenge, a client that imitates a browser in full, once.
6. If the challenge is still there, a real browser, once, and a plain client with its cookies after that.
7. Permission from the site, or leave it alone. After a `403` without a challenge, go here at once.

Start from your own home or office connection if you have one. In our tests one request from there, with a name of
its own, was served by more sites than sixteen different clients were from a data centre. If your program has to run
on a server, ask once more from home after a refusal. The other way round it does not help.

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

## With a name of your own

Give your program a name. The default name of an HTTP library is what most of the sites in our
tests refused, and a name like this one was served about as often as a full imitation of a
browser:

```python
import requests

s = requests.Session()
s.headers["User-Agent"] = "my-app/1.0 (+https://example.org/my-app)"
r = s.get(url, timeout=30)
```

Do not add a library's name to it. Do not borrow a browser's name or headers either, unless you
also connect like that browser: this did worse than an honest name in every round of the test.

## As a browser

Where a name of your own is answered with a challenge, imitate a browser completely. After a plain `403` this
almost never helped in our tests (1 of 75). Use one session, one address
and one current profile, and leave the headers to the profile. Add a proxy only when something
shows that the address is what is refused.

```python
from curl_cffi import requests

s = requests.Session(impersonate="chrome")
r = s.get(url, timeout=30)

if r.headers.get("cf-mitigated") == "challenge":
    ...  # not the page, whatever the status
```

Write `"chrome"` and not `"chrome120"`. The plain name follows the newest profile in the installed
version, as long as you keep the package up to date.

## After a challenge

A browser can clear a challenge once, and the client above can go on from there with the cookies
that the browser got. The clearance belongs to the address, the `User-Agent` and the TLS profile
together, so none of them may change. Throw it away as soon as the site refuses it, whatever date
its cookie carries.

[`examples/`](examples.md) shows this with the library, which keeps the three together.

## What a refusal means

| Reply | Meaning | First thing to do |
| --- | --- | --- |
| Header `cf-mitigated` | A challenge page | Try a name of your own, then a current profile, then a browser |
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
- **Asking again at once.** Of 136 refusals, 2 were gone when the same client asked a second time.
- **An old profile.** A copy of a browser that nobody runs any more stands out by itself.
- **Random ciphers or headers.** They match no browser, and they break the clearance.
- **A new proxy every few requests.** The same: the clearance and the history go with the address.
- **Using a Turnstile token twice.** Each is meant for one use.
- **Loading the page again to look less suspicious.** Session checks go on across reloads.
- **The stealth plugin of `playwright-extra`.** It has had no commits since March 2023.
