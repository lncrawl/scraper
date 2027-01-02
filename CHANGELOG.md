# Changelog

All notable changes to this project are documented here. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.23.2] - 2027-01-02

### Fixed

- **A plain refusal goes on to the next address.** A `403` without a check ended the retrieval where no browser was set up, so a proxy or tor-pool beside the direct connection was never asked. Found on a site that refused the direct connection and served ten Tor exits of ten.
- **Repeated refusals no longer end a retrieval early.** After `promote_after` failures, which are kept between runs, the refusal was put down to a layer that only a managed provider reaches. Without one, every later request stopped after the first answer, with a browser and other addresses still to try.

## [1.23.1] - 2027-01-01

### Fixed

- **A throttled site returns to the pace it was given.** After a `429` the interval narrowed down to `PacingPolicy.interval`, whatever `Pacer.learn()` was told for the origin. So a fast site stayed slow, and one that asks for more than 3 seconds was sped up.
- **A slower pace replaces a faster one from memory.** Each request adopted what was remembered about the site, so `Pacer.learn()` with a longer interval had no effect. What is remembered now goes through the new `Pacer.resume()`, which is never faster than `learn()` was told.

## [1.23.0] - 2026-12-31

### Changed

- **A tor-pool is told which site refused the address.** `ExitPool` sends the host with its reports and rotations. A pool newer than 0.5.1 then keeps that site off the exit and leaves it to all others, where a site that refuses most Tor exits had every instance quarantined. It also knows what other clients ran into, so its first answer is used instead of asking until an instance this origin has not left comes up. An older pool ignores the host, and nothing changes there.

## [1.22.2] - 2026-12-31

### Fixed

- **A site that drops Chrome on Linux by its name is asked once more as Chrome on Windows.** Such a site takes the request and resets it, so `CdpSolver` in a container ended with `net::ERR_HTTP2_PROTOCOL_ERROR` where the same browser on a desktop opened the page. The host is remembered for the life of the solver. Every other site gets the browser's own name, since its client hints still say Linux and a check may compare the two.

## [1.22.1] - 2026-12-31

### Added

- **`remedies(error)`** says what is left that could change how a failure ended, as `Remedy` values: a browser, a person, another address, a pause, an account, a registered key or a paid service. It goes by what was tried, which the stance of a layer does not.
- **`Blocked` has `hint`, `trail` and `browsed`** beside `detail`: what to configure, the moves that led there, and whether a real browser was sent.
- **`SolverUnavailable`**, a `SolveError`, for a browser that is not installed or does not start and for a solving service that is not there or has none to give. `FlareSolverrSolver` reads the latter from the field `unavailable`.
- **`RenderError.status`**, the status of a page that never showed `wait_for`. Of a `404` or another error, `failure_kind()` is `http_error`.

### Changed

- **The messages are written anew.** `summarise()` is for a person who does not know this library: what the site did, and why the retrieval ended, with no number of a layer, name of a tier or move of the planner. `str(error)` keeps all of that for the log, each part once. Whoever matches the text of a message has to look at it again; the kinds, the layers and the fields are as they were.
- **`render()` goes on to the next address** where the one it asked from may be the reason, as `get()` does, at most `max_rotations` times.
- **A check that a browser did not get past in `render()` raises `Exhausted` with its layer**, and not a `RenderError` that says the content never appeared.

### Fixed

- **A browser that fails is no longer started once for every request that waited.** They are told the same at once if it does not start. If it breaks off, one more tries. Requests that were still in line for the site count as waiting too, so a window that somebody closed is not shown again for them.
- **An executable that is not there raises `SolverUnavailable`** and no longer a bare `FileNotFoundError`.
- **An answer that is not JSON is `bad_json`, a new failure kind,** and no longer a site that could not be reached. The error of `get_json()` and `post_json()` has the response.
- **An answer that is not an image is told by its type and size**, where Pillow named a buffer in memory.
- **A site that never answers a browser is told from a browser that broke**, so the next address is asked.

### Removed

- `failure.NO_LAYER_NOTE`, which no message uses now.

## [1.21.0] - 2026-12-31

### Added

- **A refusal that a browser met is told as `refusal`**, a `Diagnosis`, on `SolveResult`, `RenderError` and `TierUnavailable`. `Diagnosis.refused` says whether one is a refusal, and not the page or a check. `FlareSolverrSolver` reads it from a service built on this library.
- **`wants_person` is on `Blocked` and `Exhausted` too**, so a caller need not look for the product in the message. It is there without a browser as well.
- **`RenderError.pending`** says that the check was still up, as `SolveResult.pending` does.

### Changed

- **`render()` raises `Blocked` for a page that was refused, with its layer, as `get()` does.** A `429` came back as the page, or as a `wait_for` that never appeared, and both read as a source that needs repair. A page with the selector on it is still returned whatever its status, and so is a `404`. A limit met there slows the next request down.
- **`mode="auto"` opens no window where a person has nothing to answer**: too many requests, a blocked address, a login, a server that is down. A limit that comes with a captcha still opens one.
- **A `RenderError` for a selector names the status**, if the page came with an error.

### Fixed

- **Too many requests, met by a browser on its way past a check, is waited out and named as that.** The solve only said that it ended without a cookie, so the next address was asked as well, and the error named the check.
- **`render()` without a selector no longer hands back the check of another product** that came with an error status, such as DataDome's or DDoS-Guard's.
- **Cloudflare's block page is recognised in a browser**, which gives no headers to tell whose it is.
- **`BidiSolver` gives the status of a rendered page.**

## [1.20.0] - 2026-12-31

### Added

- **A check that only a person can answer is told from one that a click answers.** `wants_person` of a `Diagnosis`, a `SolveResult` and a `RenderError` names the product whose page asks for a picture, a puzzle or a button to hold: hCaptcha, reCAPTCHA, DataDome's captcha, PerimeterX, the captcha of AWS WAF and Visit Blocker. Turnstile never asks for more than a click and is not among them.
- **`FlareSolverrSolver` reads it from the service**, where that is built on this library, in the field `wantsPerson` of a failure.
- **Visit Blocker is recognised**, a check that asks for the picture that looks like another one.

### Changed

- **At such a check `mode="auto"` opens its window after ten seconds**, not 45, and the person gets the difference. With `mode="headless"` the error names the product and says that only a person can answer it.
- **The window for a person closes after the check of any product, and what was earned in it is used.** That worked for Cloudflare and Anubis, whose cookies have known names. It now also goes by the page, refused in that window and then served, and it takes along the cookies without an end date, which Chrome forgets as it closes. A check that comes with a `200` still leaves the window open.

### Fixed

- **A `503` that carries the check of another product is a challenge.** It was read as Cloudflare's Under Attack Mode.
- **`render()` without a selector no longer hands back a picture check as the page.**

## [1.19.1] - 2026-12-31

### Fixed

- **A `403` with `Accept-Signature` is read as a site that requires a signed request.** The header is how the Web Bot Auth draft has a site say so, and it was not read. Behind Cloudflare the refusal was taken for a score, and a browser was started for a site that only a key opens. It now raises `Impassable` for layer 18. The header on a page that was served, or on a challenge, changes nothing.

## [1.19.0] - 2026-12-30

### Added

- **A rendered page lists what its own script asked for, as `calls`.** Most pages that need a browser are a shell around an API, and that address is a better source than the page drawn from it: paginated, with no selectors, and usually open to plain HTTP. Each `PageCall` has the `url`, whether it was a `fetch` or an XHR, and the status where the browser gives it. Read from the page's Resource Timing once it has run, so no protocol domain is turned on for it. Empty after a solving service.
- **A `RenderError` for a selector that never appeared says what the page did hold**: its title, how much text, and the named elements that most of it is in. A wrong selector used to cost the whole timeout and say only that it never appeared.

### Changed

- **`Scraper.render()` returns a `RenderedPage` whatever the solver returned.** It is still a `str`. A solver of your own that hands back a plain one gets it wrapped, with an empty `url` and no `calls`.

## [1.18.0] - 2026-12-29

### Added

- **`FlareSolverrSolver(endpoint)` asks a solving service for the pass**, where no browser is installed beside the scraper. It speaks FlareSolverr's interface, sends the proxy of the request along, and counts a pass by the names of the cookies, since such a service answers `ok` for a refusal too.
- **A `RenderedPage` carries the cookies, the User-Agent and the status of the visit** that rendered it, for a caller that hands the page on with the pass.
- **`CdpSolver` lets Mesa draw WebGL for a hidden Chrome that has none.** A machine without a graphics card, such as a container, gives Chrome no WebGL, and from an address they trusted little, three sites sent that browser back to the box of their check after every press. On Linux the solver now looks once, starts the hidden browser with `--use-angle=gl-egl --ignore-gpu-blocklist` where that gives it WebGL, and warns where Mesa is not installed. `software_gl=True` or `False` decides it without a look.

### Fixed

- **A check that came back is no longer taken for a pass.** A site that was not satisfied with a browser stored `cf_clearance` at every press of its box and showed the box again two seconds later. A look while that new check page was still arriving saw no check on it and the cookie, so `solve()` reported a pass and `render()` handed back the half-read page with its `403`. A page that the browser is still reading is now neither judged nor returned.
- **A page that kept the address of its check is no longer read as the check.** While Cloudflare's check runs, the address carries `?__cf_chl_tk=...`, and an advert on the page that opened after a pressed box had put that address into a link. The token is a mark of a challenge, so on about one visit in three the solve waited on the open page until its time was up and `render()` refused it. The token as a parameter of an address no longer counts, and a challenge page is told by its other marks.
- **The window for a person closes on the site's answer, not on the cookie.** The same cookie closed the window before the box came back, and the solve was a pass. The window now waits until the site has answered a request after the cookie with something of its own, takes the cookie back when that answer is a check, and a window that ended on the check brings back no cookies and says `pending`.

## [1.17.0] - 2026-12-29

### Added

- **`ScraperConfig.app_name` adds the `named` tier, which asks once under a name of your own after a challenge.** Some sites challenge only a client that claims to be a browser. With a name set, a page whose profile request got a challenge is asked for once more by a plain client that sends the name and nothing a browser sends, before any browser is started. The profile still goes first on a site that is not known: more operators serve it. Empty by default.
- **A site that served the name is asked under it first from then on.** There a `404`, a rate limit or a server error is the answer to the request. A refusal or a challenge sends the profile next, and a site that then serves the profile is no longer remembered for the name.
- **The request under the name is a `GET` or a `HEAD`, and is not counted against `max_attempts`.** A form is not sent a second time by another client, and a retrieval with two attempts still reaches the browser.
- **`app_name` is checked.** A name that claims to be a browser (`Mozilla` anywhere, or a token such as `Chrome/126`) or a crawler that sites check by address is a `ValueError`, as is one over 256 characters or not printable ASCII. A text that sites challenge by itself, such as `curl/` or `python-requests`, logs a warning.
- **`ScraperConfig.named_transport`** hands in the client of the `named` tier. With a transport of your own in `Scraper(transport=...)` and none here, the tier is not built and a warning says so, since the library would otherwise open a connection that your transport does not know of.
- **A tier can say which layers it `sidesteps`**, for a client that is not asked about a check it could not pass, and set `claims_browser = False` to keep a referrer, fetch metadata and the profile's cookies out of its calls.
- **`CdpSolver(tick=True)` presses the box of a check that waits for a click.** From an address Cloudflare does not trust, its widget shows "Verify you are human" and waits, and a hidden browser was still there when its time ran out. With the box pressed over the debugging pipe the page opened two seconds later, four times of four. Off by default, because it answers a question meant for a person. No CDP domain is turned on, nothing is computed, and a window opened for a person is not ticked.
- **`PlainTransport(system_proxies=False)`** leaves by the proxy of the request or of the environment variables only, as the impersonating transport does. The default is unchanged.

### Changed

- **A browser that a site refuses is started again from another address**, at most `max_rotations` times, when no stronger tier is configured. A challenge still does not move an origin to another address of the same kind. Whether a browser then passes does depend on the exit, though, and the library gave up after the first. Behind a VPN, where the direct connection got no browser through, it now goes on to a tor-pool if one is configured. Each address that fails can take the whole `solve_timeout`. A solver that can show a person its window does not move on.

### Fixed

- **A solve that ran out of time at a check says so.** "finished without a clearance cookie" was all it said, also where the check showed a box to tick and waited, which a hidden browser does not pass in any amount of time. `SolveResult.pending` is set there, and the error names `tick`, a window for a person and another address. Chrome on Windows does not read `TZ`, which the docs now say.
- **A page that is only a script is no longer returned as the page.** A `200` of a few hundred bytes whose script sets a cookie and reloads, or a document of one `<script src>` and no more, is read as a page that wants a browser (layer 6). With a browser solver the page comes back. Without one the error says what the page did.
- **A site's own "confirm you are not a bot" page is read as a challenge.** One sent with a `503` was taken for an outage and asked for again four times in a row.
- **Cloudflare's block page is read as a rule of the site (layer 1), not as a score.** "Sorry, you have been blocked" was taken for Super Bot Fight Mode, so a browser was sent after every such site and was shown the same page.
- **A parked domain is reported as one.** The holding page of a parking company or a registrar was followed to its advertiser, or read as the site's own edge code.
- **A domain that is for sale is reported as one.** A name that redirects to its offer at a seller had the seller's challenge solved by a browser, which was then shown the offer, or had the offer returned as the page. It now ends at the first answer.
- **A challenge page with the site's own look is waited for in the browser.** One site had put 310 KB of fonts into Cloudflare's page, ahead of the script of the check. A browser has no header that names the page, so it read as a refusal: the solve ended early, and its box was not ticked. The end of a long refusal is now read for the marks of a challenge.
- **A script redirect written with escapes goes where it points.** `"\/\/host\/path\u003Fa"` was joined to the address as a path. A circle of script redirects on one site is now given to the browser where one is configured.
- **A certificate that is not valid, a server without the name and a circle of redirects are not asked again.** Each failed the same way on the retry. A circle now ends at its second turn, where it took thirty requests.
- **A transport failure says what curl said**, as in `transport failure (HTTPError: HTTP/2 stream 1 reset by server)`.
- **`failure_kind()` and `summarise()` work without Pillow.** They raised `ModuleNotFoundError` unless the `image` extra was installed. `summarise()` no longer opens a timeout or a parked name with the words for a refusal.
- **The topic guard waits for 1000 different words** (`TopicGuard.min_vocabulary`). A first chapter was called a decoy when only chapter lists had been read.
- **The stop names the strongest tier that is configured.** With a browser set up it said "direct is the strongest".
- **A rotation in a tor-pool no longer ends on the exit it left.** The session that was moved was not the one used afterwards, and the pool could put the new one straight back. The new one is now assigned before it is used, off every instance that refused the site, and the old one is given up. The pool offers its emptiest instances first, which are often the ones just left, so those are kept occupied until another is found.
- **A browser can go first through a tor-pool.** On a site already known to need one, a new process was told there was no address for the browser, because the pool gives a session its exit only with the first request. The session is now assigned when the browser needs it.
- **A page that a browser could not load through a proxy counts as a dead exit**, and the next one is tried. It used to leave `get()` as a `ProtocolError`.
- **The check page of Anubis is read as a challenge.** It arrives with a 200 and has none of Cloudflare's markers, so it was returned as the page. It is recognised by the challenge in it and not by its title, which is translated and which an article about Anubis can share.
- **The page Anubis turns a client away with is read as a refusal (layer 12).** It arrives with a 200 too, so it was returned as the page. It is not a challenge, because there is nothing on it for a browser to pass. What may help is another `User-Agent` or profile.
- **A check that is not Cloudflare's counts as passed once the site's own page is open.** Only the names of Cloudflare's cookies counted, so a browser that was through the check of an Anubis site was reported as failed, and `mode="auto"` then opened a window that waited for a cookie Anubis never sets. A page that turns the visitor away is still no pass, whatever cookies come with it. A solver of your own can say the same with `SolveResult(passed=True)`.
- **The window for a person and `sign_in()` know a pass of Anubis**, also where the operator renamed its cookie. For other products the window still cannot tell, because they set the same cookies with a refusal.
- **The check page of StackProtect is read as a challenge and not as a login.** It arrives with a 401, so `get()` gave up on a page that a hidden browser opens in seconds. Any other 401 is still a sign-in gate. A pass lets the address in for 48 hours and sets no cookie, so a solver that had the page open now counts as through without one, and the site is not remembered as needing a browser.
- **Cloudflare error 1010 is read as a refusal of the headers (layer 5), not of browser automation (layer 7).** Cloudflare documents it as a ban on the browser's signature and names Browser Integrity Check, which reads the headers and the `User-Agent`. The old reading advised a browser solver and, where one was configured, started every later run on that site with it. The address is still not rotated, and a repeated 1010 is not taken for Bot Management.
- **A failure at the Wayback Machine is no longer taken for the site's answer.** With `archive=True`, its 503 used up every attempt without the live site being asked, its 429 was remembered as the site's rate limit, and its 404 was returned as the page. Each now moves on to the live site.
- **`render()` with `wait_for` no longer returns a page without the element it waited for.** The page was read first and the selector looked for afterwards, so one that filled in between the two came back empty, without an error. This affected Chrome and Firefox.
- **A folder named after a browser is no longer taken for one.** On Linux and macOS, a `google-chrome` directory on the `PATH` was returned by `find_chrome()`, and starting it failed even with a real browser further along.
- **Two threads on one site no longer make `get()` fail with `dictionary changed size during iteration`.** The topic guard and the stored profile of a site were changed by one request while another read them. It was rare, and the page had already arrived. Each now has a lock of its own.

## [1.16.0] - 2026-12-28

### Added

- **`Scraper.keep_clearance()` uses a clearance that a browser earned elsewhere.** `sign_in()` now brings one back as `clearance` when the site checked the visitor first, without anything of the login, so the site does not ask again right after somebody signed in.

### Changed

- **The window that `CdpSolver` opens for a person is an ordinary browser.** With the solver attached, Cloudflare's check started over each time it was passed, so on such a site nobody could get through. The window now closes by itself once the check is passed. This covers `mode="auto"` after the hidden attempt has failed, and `mode="headed"`. A window that `render()` shows is still driven, and so are those of `BidiSolver`.
- **Scrapers that share a state share one browser per site.** Each used to start its own in turn, so somebody who had just passed the check of a site was shown it again for every request that was waiting. If the browser gets nowhere, those requests fail with it, and the next one that is made starts a new browser.

### Fixed

- **A clearance that has ended is replaced.** It was sent until the date on its cookie, which can be a year ahead, and no browser was asked for another one. One that never worked is still not asked for again on every request.
- **A clearance is used again after a restart.** Each new process refused the one it had saved, because it no longer knew the browser it was earned with.

## [1.15.0] - 2026-12-28

### Added

- **`sign_in(local_storage=True)` also brings back a site's local storage**, for one that keeps its login there and not in a cookie. It is on the result as `local_storage`. The hidden browser that reads it opens a page of the site without asking the site for it.

### Changed

- **`sign_in()` returns a `SignedIn`**, which is the same `dict` of cookies with `local_storage` on it.

## [1.14.0] - 2026-12-28

### Security

- **`render()` checks where the browser ended, under `public_only`.** Only the address it was sent to was checked, so a public page could send the browser to a machine on the network, and that machine's page came back as the site's. The bundled solvers report where they ended. A solver of your own is checked there only if it returns a `RenderedPage`.
- **A solve no longer takes another site's cookies.** The cookies of the host a page ended on were taken whatever host it was, so a page that sent the browser elsewhere had that site's cookies, a login among them, filed as this one's clearance. They are taken now only from the same site, such as its `www.` name.
- **A download has a ceiling**, 1 GiB unless `max_download_bytes` says otherwise. `get_file()` wrote whatever the site sent. A declared size over the limit is refused before the body is read, and a file that passes it is removed. Both raise `ResponseTooLarge`.

### Added

- **`RenderedPage`**, a `str` whose `url` says where a render ended, for a solver of your own to return.

## [1.13.0] - 2026-12-28

### Added

- **`sign_in()` lets a person sign in to a site and returns its cookies.** It opens an ordinary browser window on a temporary profile, waits for it to be closed, and reads the cookies afterwards. Nothing is attached to the window: with the debugging pipe there, Cloudflare's verification started over each time it was passed. The profile is deleted before it returns.

## [1.12.2] - 2026-12-28

### Changed

- **Layer titles and summaries are written in plain words.** They reach people in failure messages, where they read like notes on the model. Eleven titles changed; the layer numbers, which are the stable API, did not.
- **`reads()` no longer puts "so" twice in a sentence.** The hybrid clause carried its own, which doubled up in "It reads ..., so ...". The outside clause now fits layer 15 as well as layer 17.
- **A layer is joined to its summary with a colon**, and to its `explain()` detail with parentheses, in place of an em-dash.

## [1.12.1] - 2026-12-27

### Fixed

- **A cancelled retrieval lets go of the browser.** Neither a solve, a render nor the queue for the browser looked at the signal, so a cancelled caller waited its turn and then opened a window of its own, for up to five minutes. A few of them could hold every worker of an application.

### Added

- **`BrowserSolver.cancellable`**, for a solver whose `solve` and `render` take a `signal`. The bundled ones do. Off by default, so a solver of your own is called as before.

## [1.12.0] - 2026-12-27

### Security

- **A redirect is followed by the library, one hop at a time.** curl followed them out of sight, and a reply could send a request on to `ftp://` on the machine running it. Each hop is now checked, only `http` and `https` are followed, and curl itself is limited to those two.
- **What was written for one site stays there when a request leaves it.** A redirect to another host took the caller's own headers along, an API key among them, and a script redirect repeated the whole request at the new address: a posted form, its password and the clearance cookies. Across sites only the headers that describe the browser go on, and a script redirect becomes a plain `GET`.
- **`public_only` refuses addresses on this machine and its network.** For a scraper that fetches what its own users type in. It covers redirects, script redirects, the browser tier and `render()`, and holds the connection to the addresses it checked. Off by default. See the configuration page for its limits.
- **A response body has a ceiling**, 64 MiB unless `max_response_bytes` says otherwise. 149 KiB of gzip unpacked into 150 MiB of memory. Over the limit raises `ResponseTooLarge`. `get_file()` is not counted.
- **A `Retry-After` longer than `max_server_wait` stops the retrieval.** The default is 120 seconds. A site that asked for ten days got them, from whichever thread had asked.
- **Chrome is driven over a pipe and no longer opens a debugging port.** The port was on the loopback interface, where any program or user on the machine could connect and take the browser, cookies included.
- **WebRTC really is kept behind the proxy.** The two flags meant to do it did not: one is not a flag Chrome has, and the other showed pages the machine's private address. Measured with a real Chrome, the browser sent packets around its proxy with them and sends none now.
- **A change of address drops the cookies the site had set.** They went out again from the new address and tied it to the old one. Cookies installed with `set_cookie()` are kept.
- **A clearance earned over `https` is not sent to the `http` address of the same site.**
- **The archive index is asked over `https`**, and the caller's headers are no longer sent to the archive.
- **Release workflows no longer paste the tag into shell commands**, and check that it is a version before using it.
- **The live report no longer records the address it was run from.**

### Fixed

- **A damaged `origins.json` no longer stops a scraper from being built.** A file holding a list, or a profile with a field of the wrong shape, raised from the constructor or on the first request.
- **A page of unclosed `<title>` tags no longer takes most of a second to read.**
- **An error answer to `get_file()` is no longer read into memory whole.**
- **Clearing one site's cookies leaves alone a site whose name ends the same way.**

### Changed

- **`CdpSolver` needs no extra.** The `cdp` extra is now only for `BidiSolver`, as Firefox offers a WebSocket and nothing else.
- **`Transport` subclasses implement `_send_once` and `_stream_once`** to get redirects from the base class. One that overrides `send` and `stream` whole works as before and follows its own.
- **`response.history` is empty**, as the redirects are no longer the client's.

## [1.11.2] - 2026-12-27

### Security

- **Only `http` and `https` addresses are fetched.** A page could redirect the scraper to a file on the machine it runs on, and the file came back as the response. `fetch()` and `render()` now raise `NotAWebAddress` for any other scheme, a redirect to one is not followed, and a script redirect to one is ignored.

## [1.11.1] - 2026-12-27

### Fixed

- **A challenge met on Tor or a datacenter proxy moves to a better address when one is free**, such as a direct connection. It used to stop there, or start a browser, on every page: one install failed 4193 of 4271 requests to a site that way. Another address of the same kind is still not tried, as most sites that challenge one Tor exit challenge them all.
- **An address one site refuses stays available to the others.** It was rested for every site, so a single refusal of the direct connection sent whichever sites came next to Tor, where they were held. An exit that does not work at all is still rested for everyone.
- **Two requests refused at the same moment move a site once.** The second one blamed the address the first had just moved to.
- **A clearance is solved again after a site moves to another address.** The old one was sent from the new address, and refused, until it expired.
- **`explain()` names the address the site is held on**, not the best one configured.

## [1.11.0] - 2026-12-27

### Changed

- **Python 3.11.5 or newer is required.** The fixed versions of `soupsieve` need it, so an older 3.11 could only ever get a vulnerable one.

### Fixed

- **A small page can no longer hang the parser.** `soupsieve` before 4.0 took minutes over a few kilobytes of nested elements (CVE-2026-126190), and nothing asked for a newer one. The floor is 4.0.0 now.
- **`render()` follows the solver's `mode`.** It read the older `headless` boolean instead, so `mode="headed"` rendered out of sight and `headless=False` opened a window for every page. `auto` starts hidden and opens a window only for a challenge, since a page that is slow has nothing in it to answer.
- **The hidden attempt of `CdpSolver(headless=False)` no longer says `HeadlessChrome`.** The User-Agent was decided by the same boolean, so the attempt that `auto` starts with gave itself away.

## [1.10.3] - 2026-12-25

### Fixed

- **Files can be uploaded.** `files` was handed to `curl_cffi`, which refuses it, so every upload failed. The form is now put together once before the first attempt, and a retry sends the whole file again.
- **`submit_form(multipart=True)` sends a multipart form.** It only declared one, without the boundary a server needs to read it.
- **A plain `http://` server is no longer asked to upgrade to HTTP/2.** No browser does that, and some servers lost the body of a `POST` over it.

## [1.10.2] - 2026-12-25

### Fixed

- **Firefox is closed properly after a solve.** Only the session was ended, so the browser was killed five seconds later and counted that as a crash. After a few of those it opened on its Troubleshoot Mode question, or on a page offering the old tabs, and the solve could not go on.

## [1.10.1] - 2026-12-25

### Fixed

- **A solve hands over the cookies of its own site only.** The browser gives out everything in its profile and the jar is keyed by name, so once two challenged sites had been visited, one was refused with the clearance of the other: `403` after every solve, until the attempts ran out.
- **A clearance the site no longer accepts does not count as a solve.** It stays in the browser's profile, so a page still showing the challenge passed as solved, and `auto` never opened its window.

## [1.10.0] - 2026-12-25

### Changed

- **Python 3.11 or newer is required.** Older versions no longer get security fixes, and the fixed versions of several dependencies have dropped them.
- **`auto` opens its window after 45 seconds at most.** The hidden attempt used to take two of the five minutes, on sites that were only going to clear by hand. The person gets the difference.
- **An opened window is announced with a warning.** An application that sets up no logging printed nothing, so the window looked like a fault and was closed instead of answered.

## [1.9.1] - 2026-12-24

### Changed

- **`curl_cffi` 0.17.1 or newer on Python 3.10+**, which brings the default profiles to Firefox 160 and Chrome 154. The old floor let an install keep a profile well over a year old, and a stale browser is itself a signal. Python 3.9 stays on 0.13, the last release that supports it.

### Fixed

- **A JavaScript-only redirect is followed whatever status carries it.** It was only looked for behind a `200` or a `3xx`, so a site sending the same stub as `429` was backed off from until the attempts ran out.

## [1.9.0] - 2026-08-12

### Fixed

- **A browser can now be launched on a tor-pool exit.** The lease's proxy URL carries the session key as its SOCKS5 username, and no browser can send one — Chrome rejects `--proxy-server` outright when the URL has userinfo — so every challenged host held on a pool endpoint failed the solve it needed, and `render()` raised on the first call. Dropping the credential would have been worse: the pool keys an unnamed caller by client address, so the browser would leave by a different instance than the requests replaying its clearance, and a clearance from an address that did not earn it reads as the site refusing you. The address now comes from `ExitPool.browser_proxy`, which asks the pool for the credential-free port its session's instance is on — tor-pool's `SESSION_PORT_BASE`, which needs the pool's authentication off. A pool without those listeners, or one that has not pinned the session yet, makes the browser tier `TierUnavailable` rather than launching it somewhere the clearance cannot be replayed from.

## [1.8.0] - 2026-08-11

### Changed

- **`on_decoy: "warn"` no longer refuses a page.** A flagged URL was recorded and then refused on every later retrieval, including the explicit ones, so the mode named "warn" was a permanent block with a warning attached. The guard learns an origin's topic from what it has already seen, so a chapter whose prose shares little vocabulary with the table of contents it was found on reads as off-topic — and three chapters measured at 13,403, 11,210 and 13,190 characters of real prose were refused on the run after they were read successfully. Only `"raise"` refuses now. `links` still drops recorded decoys, because there the URL is one this package proposed rather than one the caller asked for.

- **A decoy verdict expires after a week.** The check is a heuristic over vocabulary overlap, so a verdict is a guess about a page at a moment: it can be wrong, and a site that was reorganised can turn a right one stale. Kept forever, one wrong guess removed a URL from every future run with no way back except editing the store by hand. `DECOY_TTL` is the constant.

- **`OriginProfile.decoys` is a mapping of URL to the time it was judged, not a list.** The store's schema is bumped, so an existing `origins.json` is discarded and relearned rather than guessed at.

## [1.7.0] - 2026-08-03

### Fixed

- **The interstitial's own wording matched a novel's prose.** `just a moment`, `checking your browser` and `enable javascript and cookies to continue` were matched anywhere in the body, so a chapter narrating "wait just a moment longer" was diagnosed as a challenge behind a `200`: the retrieval re-solved and re-fetched the page it already had until its attempt budget ran out, and the caller lost that chapter while the rest of the book downloaded fine. The three now count only in the `<title>` of a document too small to have a page on it — the title alone is not enough, since a novel site puts the chapter title there.

- **A stale cookie in a reused profile made every clearance born expired.** `clearance_deadline` took the soonest expiry among the clearance cookies including ones already in the past, and a profile directory persists between runs — so the `__cf_bm` left by a visit half an hour earlier dated the clearance behind `cf_clearance`'s real expiry by hours. `usable_by` then refused it immediately and the tier re-solved on every single request: measured against a live host, five browser launches and a dropped chapter. Past expiries are ignored, and a solver that returns an already-expired clearance now raises `TierUnavailable` instead of handing back one that cannot be used.

- **A throttled origin stayed throttled forever.** The learned interval grew on every `429` and nothing ever narrowed it, and because the widened value was what each success reported to the origin profile, the penalty rate outlived the process — a site that rate-limited once was crawled at up to `max_interval` in every later run. `Pacer.eased()` walks it back after a run of successes, never below `PacingPolicy.interval`; `recover_factor` and `recover_after` tune it.

## [1.6.0] - 2026-08-02

### Added

- **Browser modes — `headless`, `headed`, `auto`.** `auto` starts hidden and shows a window only after the unattended attempt fails, since a corrected headless browser clears everything a headed one does; the window is worth only the person it brings. `headless` forbids one outright, for servers and containers.

- **`set_browser_slots(count, engine="")` — bound concurrent browsers.** Per engine, because a Firefox session cap says nothing about Chrome.

- **`scraper.failure` — render a failure in English.** This package produced `Layer`, `Trait`, `Stance` and an exception taxonomy but no way to say what any of it meant, so every consumer wrote that mapping itself and two would disagree about the same failure. `failure_kind`, `blocking_layer`, `status_code`, `is_permanent`, `headline`, `reads`, `status_note` and `summarise` cover the objective half. Advice is deliberately absent: "configure a proxy in the crawler settings" names one application's UI. `reads` returns a clause, not a sentence, so the consumer completes "It reads {trait}, so {remedy}."

- **`proxy=` is honoured as an alias for `proxies=`.** curl_cffi spells it in the singular and this package sits on both clients, so the near-miss was silently dropped — the request went direct while the caller believed it was proxied, and whatever came back was then read as evidence about the site.

### Fixed

- **Too many browsers at once reported as a site block.** Past the platform's limit Firefox refuses `session.new` and Chrome exits, both surfacing as `the browser exited immediately`. A survey of several hundred hosts recorded four working sites as hostile that way. Concurrency is now bounded, and exhaustion raises `TierUnavailable` against the tier rather than the origin.

- **An interactive solve could open a window nobody saw.** Launched from a background process, a browser gets a taskbar entry without focus. Solvers now raise it — `browsingContext.activate` or `Page.bringToFront` first, then the platform (macOS by application, Windows via `ctypes`, Linux via `wmctrl`/`xdotool`). Both halves are needed: the protocol targets the window, but an OS may refuse focus to a process that lacks it. The protocol still goes first, being the only route on Wayland. Best-effort; it cannot fail a solve.

### Changed

- **`headless=False` now means `auto`, not always-headed.** It asked for a person to be able to help, which `auto` gives without a window on solves that never needed one. Use `mode="headed"` for the old behaviour.

## [1.5.0] - 2026-08-01

### Added

- **`BidiSolver` — Firefox, over WebDriver BiDi.** A clearance binds to the fingerprint that earned it, so a Chrome-only solver forced chrome impersonation on every request to every origin — and firefox is the profile that reaches the most hosts. This declares `impersonation = "firefox"` and the trade disappears. Clearing itself is a tie: 29 of 46 challenged hosts against Chrome's 28, disagreeing on seven, four to Firefox and three to Chrome. The transport moved to `scraper.wire` and both backends share it unchanged — a second vocabulary, not a second client.

  **One cost, stated rather than buried.** A WebDriver session sets `navigator.webdriver` true by spec and no preference overrides it, so this deletes the property with a preload script. That is patching a surface value rather than not emitting one, and a site reading the prototype descriptor would see through it. Worth nineteen of the 46 hosts; ten challenge without ever reading it.

- **`find_chromium`, `find_firefox`, `pick_chromium`, `pick_firefox` — finding an installed browser is the library's job now.** Both solvers looked for one with a `PATH` scan, which answers for Linux and only Linux: on macOS with Chrome *and* Firefox installed, `CdpSolver()` raised "no browser executable was found", and the same on Windows. It went unnoticed because the one consumer always passed `executable=`. This looks inside macOS application bundles, under the Windows program directories, and across distribution and flatpak paths — six Chromium brands, since Brave and Edge answer CDP exactly as Chrome does, plus Firefox with ESR and LibreWolf.

### Removed

- **`NoDriverSolver` and the nodriver dependency are gone.** `CdpSolver` does the same job on every Python this package supports and was not worse head to head — 12 hosts cleared to 11, at the same median — against fifty thousand lines of dependency and a marker excluding two interpreters. **This is a breaking change**: replace `scraper.NoDriverSolver` with `scraper.CdpSolver`. The `[browser]` extra stays as an alias for `[cdp]`.

### Changed

- **Headless is the default.** It does not cost a solve, measured over 46 hosts, and most places this runs have no display to put a window on. Pass `headless=False` for one, which also buys `interactive_solve_timeout`.
- **A solve timeout now bounds the whole solve**, not just the part after the navigation, which could double the budget the caller asked for.

### Fixed

- **In a container, set `TZ` before blaming anything else.** A container runs on UTC, and a browser whose timezone contradicts where its address geolocates reads as automation: same six hosts, same binary, same egress address — 1 of 6 under UTC, 5 of 6 with `TZ` matching the exit, and 6 of 6 with a full font set as well. Debian's `chromium`, which `browser.py` and `docs/tiers.md` previously named as the cause, is real but second at 1 of 6 with the clock right.
- **`validate_url`'s docstring described it backwards.** A scheme-less string does not pass, and that strictness is the point — the other two helpers repair what a person typed, this one checks it.

## [1.4.0] - 2026-08-01

### Added

- **`CdpSolver` — drive Chrome without nodriver, on every Python this package supports.** nodriver cannot be imported below 3.10 or from 3.14, so on both ends of the range there was no solver at all and a challenged origin failed honestly instead of being solved. This speaks CDP over a WebSocket directly: the seven calls a solve actually needs, against forty thousand lines of generated bindings for the rest of the protocol. Needs the new `cdp` extra, which is deliberately unmarked — a marker would reintroduce the gap it exists to close.

  **It never enables a CDP domain**, which is the reason to own the wire rather than wrap a driver. Eagerly-enabled domains are a known tell and a general-purpose driver has to enable them, because it cannot know what its caller will ask for next; `Runtime.evaluate` and `Page.navigate` are commands, not subscriptions.

  Split into a transport, a backend and a solver because the transport is not Chrome-specific: WebDriver BiDi is the same WebSocket JSON-RPC shape, so a Firefox backend reuses it and only has to speak a second vocabulary.

- **`BrowserSolver.impersonation` — a solver says what its clearance binds to.** `ScraperConfig.profile()` forced chrome on every request to every origin the moment any solver was configured, which is right only for solvers that drive Chrome. A Firefox-based one was overridden into contradicting itself: clearance earned under a Firefox User-Agent, replayed over a Chrome handshake. Defaults to `chrome`, so nothing bundled changes behaviour.

- **`interactive_solve_timeout` — wait for a person when the window is visible.** The solve loop detects success by polling and does not care who cleared the page, so a human needs no protocol of their own, only enough time. A solver setting `interactive` gets this budget (300s) instead of `solve_timeout` (90s), and the origin is named in a log line — a browser window appearing with nothing said about it reads as the app misbehaving. Separate from `solve_timeout` rather than a larger value of it, because raising the one number would make every *unattended* failure four times slower. Both bundled solvers set it from whether they run headed.

### Fixed

- **A proxy URL is now translated into what Chrome accepts, or refused.** `--proxy-server` rejects the whole flag — any scheme — when the URL carries credentials, and rejects `socks5h` as an unknown scheme. Both failed as `ERR_NO_SUPPORTED_PROXIES` on every navigation, so a solve through a tor-pool or an authenticated proxy could never have worked, and reported as "the solver finished without a clearance cookie". `socks5h` is now translated to `socks5`, which resolves at the proxy anyway. Credentials raise `TierUnavailable` naming the reason: dropping them and launching would be worse, since for a pool the username is the session key and the browser would earn its clearance on a different exit than the requests that replay it.

- **`--disable-blink-features=AutomationControlled`, on every solver.** Blink otherwise sets `navigator.webdriver` to true — one boolean saying "automated" that every detector reads. Found by measuring rather than by reasoning: the new solver cleared **none** of six challenged hosts and spent the full 60s on each, and cleared **all six in under ten seconds** with the flag. A driver library may set this for you; relying on that is how a solve fails slowly for a reason nothing reports.

- **A headless browser could not clear a challenge, and the cause was one substring.** Headless Chrome writes `HeadlessChrome` into its User-Agent, and that was the whole of the penalty. `NoDriverSolver` now reads its own User-Agent once per process and launches headless under the corrected one, as a launch flag — not `Network.setUserAgentOverride`, which looks equivalent but suppresses the `Sec-CH-UA` header, trading a browser that admits to being headless for one that claims to be Chrome and sends no brands.

  Measured over 46 challenged sites, 166 solves: headless cleared nothing before the fix and clears **27 of the 27** hosts a headed browser clears after it, at the same speed, plus one that headed does not.

- **The advice to run a virtual display on a server was wrong, and so was its reasoning.** Headless was said to give itself away through a software WebGL renderer; forcing that renderer on a machine with a GPU changed nothing and every host still cleared. In a container nothing cleared at all — not headless, not headless with the User-Agent corrected, not headed under Xvfb — because Debian's `chromium` omits the `Google Chrome` brand from `Sec-CH-UA`, which every request carries. That is the browser build showing through, and no display setting hides it. **Install the browser a real visitor runs.**

## [1.3.0] - 2026-07-31

### Added

- **`check_response` — name a refusal this library cannot see.** A `200` carrying `{"success": false}` is indistinguishable from content on the wire, because the difference lives in a schema only the caller knows. `ScraperConfig.check_response`, also settable per session, returns a `Diagnosis` the loop then treats as its own: layer attributed, address blamed, planner rotates or escalates. Without it such a site reads as unbroken success while every page comes back empty. Consulted only on a response nothing else faulted; one that raises is logged and ignored.

### Fixed

- **A tor-pool with no token collapsed to a single exit.** The session key travels as the SOCKS5 username and the token as the password, and RFC 1929 cannot send one without the other — so the key never arrived and the pool keyed by client address instead, pinning every session to one instance. Worst for a local pool, which is the case least likely to have a token. An unset token now travels as a placeholder.

## [1.2.0] - 2026-07-30

### Added

- **`render_soup()` — a browser, but not a tier.** Some pages answer 200 with a shell that JavaScript fills in. Nothing is blocking there, no layer is binding, and a clearance changes nothing, because plain HTTP carrying the cookie returns the same empty shell. So this is not a rung on the ladder and no diagnosis leads to it; the caller knows this about the site and the model cannot infer it.

`BrowserSolver.render(url, wait_for=…)` and `Scraper.render(url, …)` / `render_soup(url, …)`. A render goes through the same lease, identity, concurrency gate and clock as a fetch, so it leaves from the address the origin is held on and takes its turn on the origin's pacing. It records the referrer chain and passes the rendered text through the decoy guard — a maze that only appears after hydration would otherwise walk straight past it — but writes **nothing** to the tier or the success counters, since a page the browser rendered is no evidence that the HTTP ladder works.

`render` is optional on the solver protocol and defaults to `TierUnavailable`, because the two capabilities are independent: a solving service answers challenges and renders nothing. `CallableSolver` takes a `renderer` separately for the same reason. A missing `wait_for` selector raises `RenderError` rather than handing back the shell — returning it is the silent failure this exists to prevent, since the caller parses it, finds nothing, and reports an empty page rather than a problem.

**Choosing the selector is the part that takes care.** It has to name an element that cannot exist before the data does. Measured against one live single-page application: the cards hydrate as empty skeletons and fill in afterwards, so a novel-card selector matched at 1.8s with 457 characters of a page that settles at 9538. Where a site has no such element, no selector is the honest answer and the solver's settle interval is what you have.

- **`unchanged(url)` — conditional requests, opt-in only.** Every parsed response's `ETag` and `Last-Modified` are recorded per endpoint; sending them is only ever this call. A `304` has no body and this library keeps no response cache to replay one from, so revalidating underneath `get_soup()` would return an empty page — every selector finding nothing, nothing raising — which is worse than the download it saved. The saving available is skipping the _work_, so the question belongs before the work starts.

`False` means do the work: nothing recorded yet, or the site answered with a body. Nothing recorded costs no request. The store is bounded at 64 endpoints per origin, least recently recorded first, and skips non-textual responses — one page can be twenty images, and they would evict the pages that are what anyone revalidates.

- **A per-request abort signal.** `fetch(..., signal=…)`, and every helper above it passes one through. Anything with `is_set()` counts. It is combined with the scraper's own signal rather than substituted for it, so `abort()` still stops everything, and it reaches the pre-send check, the pacing wait and the download loop — respectively so a cancelled request never leaves, so a job does not sit out an interval whose tail is tens of seconds, and so a large file does not have to finish first. Until now the only lever was the shared attribute, so cancelling one job cancelled every job on the origin, which pushes a consumer into a scraper per thread and costs it the per-origin state that sharing exists to accumulate.

- **Twelve mitigation products besides Cloudflare are recognised**, from their own headers, cookie names or block pages. A verdict from a per-session model over the whole request is layer 14, whose stance is _delegate_: DataDome, Kasada, PerimeterX, Akamai and Imperva. A WAF acting on coarser rules is layer 12, stance _satisfy_, so the ladder still tries the tier that supplies a better profile: DDoS-Guard, Sucuri, AWS WAF, F5.

A CDN is named without being blamed. CloudFront and Fastly headers are on every response those services serve, so their presence says who answered and nothing about why; a refusal there is an operator's own rule, which is layer 15. The half that failed silently was the challenge markers — a DataDome captcha iframe, a PerimeterX press-and-hold, a DDoS-Guard interstitial and an Imperva resource page all arrive with a 200, so a caller parsed one and recorded a successful scrape of nothing. A bare hCaptcha or reCAPTCHA widget is deliberately not one of these on a 2xx: login and comment forms carry it.

`scraper.edge(headers, body)` names the product publicly, and `livetest/probe.py` now calls it instead of keeping its own copy of four signatures.

- **`ScraperConfig.tiers` — rungs of your own.** `Tier` declares `cost` and `reach` alongside `name` and exposes `capability()`. Two documents already promised this and neither was true: the instruction was to edit a private method of an installed library. Reach is enforced rather than trusted — naming one of layers 2–5 names all four, and naming layer 18 or 19 raises `ConfigError`, since those read a secret and a rung claiming one would be offered for something no rung can do.

- **`SharedState.create(config, memory=…)`.** A consumer that wants state per site and persistence for the process could not have both: each store holds every origin it knows and `flush()` writes the whole file, so two stores on one path do not merge and the later write wins.

- **`Memory` and `ExitPool` enumerate what they hold** — `count`, `origins()`, `profiles()`, `export()`, `forget()`, `clear()`, and one `ExitStatus` row per configured address with what it is leased to and when a retired one returns. Both views are narrowed for a status page rather than a debugger: `profiles()` returns copies so a caller cannot edit what the loop is reading, `export()` reduces a clearance to its expiry and the User-Agent it belongs to, and `ExitStatus` names an exit by label or host because a proxy URL carries its password.

### Changed

- **The origin memory is bounded**, by age first and size second: an origin unseen for `FORGET_AFTER` (30 days) is dropped, and beyond `MAX_ORIGINS` (512) the least recently seen go. Age first because the two answer different questions — what is stored is a conclusion about a site's _current_ configuration, so a stale one is worth less than the cold start that replaces it, and a small cap must not keep a month-old binding layer alive just because the store was quiet. Eviction never drops the origin being asked for: `profile()` hands back a live object the retrieval loop mutates, so evicting the entry its own insertion created would discard everything that retrieval learns.

- **Layer 11 is reachable.** A 403 behind the edge always read as the scoring layer, whatever the client had sent. It is now named when the User-Agent is not a browser's, which names the remedy: a faithful transport profile, not a browser launch. An _absent_ User-Agent is left as scoring — silence is the caller not saying, and reading it as "not a browser" would relabel every diagnosis made from a recorded page.

- **The matrix tests as well as builds.** CI built on 3.9 through 3.14 and tested on none, so a version-specific break reached a release as long as the package still built. The two ends are where one lands: the browser extra is marked for 3.10 to 3.13, so 3.9 and 3.14 resolve without nodriver.

### Fixed

- **Nine Cloudflare codes said nothing about the visitor and were read as a block.** 1000–1004, 1013, 1016, 1018 and 1023 are a prohibited or unresolvable DNS target, direct access by IP, a Host/SNI disagreement, or a host that is not configured. They fell through to "forbidden by the origin" at layer 15, whose stance is _avoid_ — so the ladder exhausted itself over a misconfigured zone, retired a healthy exit on the way, and wrote a detection verdict to that origin's profile that outlived the misconfiguration. They now refuse with no layer.

- **Layer 15 has an observed signal for the first time.** 1101 and 1102 are the operator's own edge code throwing or exhausting its limits; every other route to that layer is by elimination. A crash is not a refusal, so they retry — no browser and no address changes what a thrown script returns. 1200 retries with no layer, and 1011 refuses, since hotlink protection reads a `Referer` this library already sends. An unmapped code now reaches the message rather than being discarded: "Cloudflare error 1024" is actionable, "forbidden by the origin" is not.

- **The solver kept its own copy of the challenge markers**, and that copy never gained the Turnstile ones — so a browser watching a Turnstile page concluded on its first poll that it had cleared, harvested no clearance cookie, and the tier reported itself unavailable on the one layer it exists for. `diagnosis` owns both questions now, and deliberately as two functions, because their costs run opposite ways: `is_challenge()` decides whether to _start_ a solve, where a false positive wastes a browser on a page that already arrived, and `is_still_challenged()` decides whether one has _finished_, where a false positive abandons it.

- **Header values were compared case-sensitively.** `_lower_headers` folded names but not values, so `Server: AkamaiGHost` and `X-CDN: Incapsula` — both written mixed-case in the wild — could never match. The pre-existing Cloudflare check worked only because Cloudflare happens to send its `Server` value lowercase.

- **A vendor refusing with a status other than 403** read as the site's answer about a path, which is a silent give-up on a page that is there. Akamai answers a failed sensor check with 400 and a WAF rule commonly answers 405, so a named vendor is consulted on 400, 405, 406 and 409. A 404 is not: a 404 behind a bot manager is still a 404.

- **The README claimed nineteen layers are diagnosable.** Thirteen are, verified by exercising every branch; `docs/layers.md` now says which six are not and why.

## [1.1.0] - 2026-07-30

### Added

- **`retry_backoff` and `max_retry_wait`.** Base seconds before a retry, doubled per attempt and capped. Only consulted when the response named no delay — a `Retry-After` header always wins.

### Changed

- **The `browser` extra is marked for 3.10 to 3.13.** nodriver cannot be imported outside that range: below 3.10 its module body evaluates a PEP 604 union, and from 3.14 its generated `cdp/network.py` fails to tokenize on a stray non-UTF-8 byte. Only the first was handled, and only in the exception clause — so on 3.14, which is what a modern Docker image and release build use, the extra installed and then raised a bare `SyntaxError` from inside a dependency. `NoDriverSolver` now raises `MissingDependency` naming the supported range for either failure, and the marker keeps the extra out of an environment that cannot use it.
- **A concurrency gate is keyed per address _and_ origin.** With no proxy configured every origin shared the literal exit id `direct`, so `max_sessions_per_exit` — clamped to the low single digits — gated the **whole process** rather than one address. A consumer crawling several sites at once was serialised across all of them, which is what forced building one `SharedState` per domain. The id is now `direct#<origin>`.
  Identity tokens and stored clearances key on the exit id too, so this narrows what they match — the safe direction, since a clearance issued for one site was never usable on another. It does mean **every clearance already in `origins.json` stops matching once, on upgrade**. Self-healing: the next solve replaces it. A first run after upgrading will look colder than it is.
  The browser profile directory is deliberately _not_ per origin. `profile_dir_for` keys on the address, because a Chrome profile is tens of megabytes and a consumer with a few hundred sources would otherwise keep one for each.
- **A transport failure through a proxy no longer claims layer 1.** `diagnose_transport` attributed `IP_REPUTATION` to any connection error through an exit. The address is still blamed and still rotated, but with no layer, because the site never answered — there is nothing to conclude about it. Attributing reputation wrote a permanent verdict onto the origin's profile that the _destination_ refuses us, from evidence that only says one address failed to carry a request. `Exhausted.layer` is `None` for this case now, and the pool is told `transport` rather than a reputation kind.

### Fixed

- **Rotation is reachable with a pool of published ranges.** The planner asked `IP_REPUTATION in exit_reach` before _every_ rotation. `ExitKind.TOR.reach` is empty and honestly so — Tor exit lists are published — so with a `TorPoolSpec` configured `Move.ROTATE` was never emitted and `ExitPool.rotate` and `ExitPool.report` were unreachable from `fetch` entirely: a dead pool instance could never be replaced. The check now applies only when the site actually attributed reputation, which is the question it answers. Whether rotating can produce a different address at all is `ExitPool.rotatable`, and a `TorPoolSpec` counts as several addresses where a single plain proxy does not.
  `ExitKind.TOR.reach` is deliberately unchanged. Widening it would make the planner recommend rotation as a cure for reputation blocks it cannot cure.
- **An unconfigured pool reports no reach.** `best_kind` falls back to `DIRECT`, whose reach includes layer 1 — correct when there is a burnt proxy to move off, meaningless with `exits=[]`. Reported anyway, it told the planner a remedy was available that it had no way to perform. `ExitKind.DIRECT.reach` itself is unchanged: moving off a datacenter proxy onto direct genuinely can clear layer 1.
- **An exit that names a kind must name an address.** `ExitSpec(kind=ExitKind.MOBILE)` with no `url` was accepted, reported mobile reach, and printed `exits: mobile` in `explain()` while every packet left from the local address. It raises `ValueError` now. `ExitSpec(kind=ExitKind.DIRECT)` is still valid — that is what a fallback-to-direct entry looks like.
- **Retries back off.** `Action.RETRY` waited `retry_after or 0.0`, and 408, 502, 504 and the 52x family never parse a `Retry-After` — so a retry on any of those was sent back-to-back, a tight loop aimed at a site already struggling.
- **`get_image` raises `MissingDependency` when Pillow is absent**, naming the `image` extra, instead of a bare `ModuleNotFoundError` from the middle of the call. Every cover and inline image goes through it.
- **A tier closes only a transport it owns.** `DirectTier.close()` closed whatever transport it held, including one handed in through `ScraperConfig.transport`. Two scrapers sharing an injected transport broke each other on the first `close()`.
- **Retired addresses no longer leak their gates and clearances.** `ExitPool._slots` held a semaphore per exit id and every rotation minted a new id, so a long-running process accumulated one per rotation forever; the gate of a proxied lease is now dropped with the lease, whose session key means the id can never be asked for again. `ClearanceTier._held` was keyed by origin and never evicted, holding cookies long past their expiry; expired entries are dropped on each solve, with a cap as a backstop.
  Browser profile directories were the third and largest of these, at tens of megabytes each. A proxied exit id carries a session key, so every rotation that reached a solve left another one behind and nothing ever removed it. `profile_dir_for` now prunes the least recently used beyond `MAX_PROFILES`, skipping anything touched in the last few minutes — two scrapers can share a data dir, and each solver only serialises against itself, so the directory being removed must not be one another process has a browser in. Keying them coarsely was not the alternative: for a pool endpoint the URL is constant while the exit IP is not, so one shared profile would hand a fresh session the accumulated history of a burnt exit.
- **Success is recorded only for a response that succeeded.** Any status without a matching diagnosis is reported as `ACCEPT` — correctly, since nothing about it says a layer is blocking — but the accept path then wrote a success unconditionally. A site answering 439 to everything set `profile.tier`, incremented `successes` and zeroed `consecutive_failures`, teaching the store that whatever tier had just been tried works. The bar is now that the site responded: a 2xx or a 3xx records the tier, and a 4xx or 5xx records nothing.
  `402`, `405`, `410` and `423` are counted against the origin as failures, because those are a site refusing this visitor rather than answering about a path. They are recorded with **no layer** — none of them identifies one, and naming one would retire a healthy exit over what may be a URL mistake. A `404` still moves the ledger in neither direction and still surfaces as a plain `HTTPError`.
- **A throttle is counted once.** The handler for `BACKOFF` and `ACCUMULATE` records the failure itself, with the widened interval, and the retrieval loop recorded it a second time. With the default `promote_after=3` that meant a third failure — and an escalation to a tier the caller may not have configured — on the **second** 429.
- **A failure with nothing to attribute no longer erases the binding layer.** `record_failure(url, None)` assigned `None` over whatever an earlier, attributed failure had learned, so a transport error or an unmatched status discarded the single most valuable thing the store holds and sent the next run back to guessing.

## [1.0.1] - 2026-07-30

### Fixed

- **A response is decoded the way it declares itself.** `PageSoup.create` read the body of a `Response` as UTF-8 with `errors="ignore"` and never looked at what the page said its charset was, so every multi-byte character on a non-UTF-8 site was silently dropped — a GBK page returned an empty title rather than a wrong one. The charset now comes from the first source that declares a usable one: an explicit `encoding=` argument, then the response's `Content-Type` header, then a `<meta charset>` near the top of the markup, then UTF-8. A charset the server names but Python cannot load falls through to the next candidate instead of raising.

Deliberately _not_ `response.encoding`: requests fills that with ISO-8859-1 for any `text/*` response that declared no charset, so preferring it would mojibake exactly the pages this fixes. `Scraper._peek` does read it, which is why diagnosis and the parsed soup could disagree about the same bytes.

- **`parser` survives a `Response`.** `PageSoup.create` recursed into its own bytes branch without passing `parser` on, so `ScraperConfig.parser` and `Scraper(parser=…)` had no effect on `get_soup`, `post_soup` or `make_soup(response)` — the only paths a caller uses — and everything was parsed with lxml.

- **A challenge is no longer written to a download target.** `stream_to` blanked the body before diagnosis ran, so a challenge interstitial — which arrives with a 200 and a body — was streamed to the caller's path and accepted. `get_file` produced a file that was really a Cloudflare page, indistinguishable from the asset once the response was gone. The opening bytes are now held back and diagnosed before the file is created, and the abort signal is honoured while they are buffered as well as while the rest is written.

## [1.0.0] - 2026-07-29

A complete rewrite. There are no compatibility shims: almost every import changes. [Migration](https://lncrawl.github.io/scraper/migration/) is the mapping, and [The model](https://lncrawl.github.io/scraper/model/) is why.

### The change

The library is now organised around a model of what it is up against, rather than around a request pipeline with anti-detection features bolted on. A mitigation engine folds many detectors into one score, and admission is close to a conjunction — so the weakest layer bounds the outcome, and effort spent on any other layer buys nothing. Detectors that read an artifact the client _emits_ are reproducible; detectors that read a property it must _possess_ are not.

Every behaviour below follows from those two statements.

### Breaking

- **`ScraperEngine` is gone**, and `Scraper` is no longer a `requests.Session` subclass. The transport is a two-method seam, so the escalation ladder can move between transports and every tier is testable without a network.
- **The in-process Cloudflare solvers are gone** (v1, v2, v3, Turnstile), along with the `exejs` dependency. They cannot keep up with the challenge format, and the layer they targeted is only reachable by a real browser. A challenged site now needs `ScraperConfig.browser`; without one it raises and says so, instead of attempting a solve that usually failed.
- **TLS cipher rotation is gone.** Reordering the cipher list per request does not produce a browser fingerprint, it produces an unstable one — and an unstable TLS fingerprint invalidates any clearance bound to it. The feature was breaking the layer above it.
- **Header randomisation is gone.** Header _order_ is read, not just header values. An impersonation profile emits a complete, correctly ordered set; `scraper.identity.OVERRIDABLE` now caps what may be written over it.
- **The User-Agent is taken from the transport, not imposed on it.** The generated-UA machinery is gone. A profile supplies the User-Agent until a real browser earns a clearance, at which point the browser is the source of truth and its exact string is reproduced — because that is what the clearance is bound to.
- **Impersonation is a core dependency**, not the `impersonate` extra. An ordinary Python client fails layers 2–5 in the first round trip, so a build without it is not a degraded scraper but one that cannot reach a protected page.
- `default_config()`, `StealthConfig`, `BrowserConfig`, `ProxyConfig`, `ProxyUrl`, `TorProxyUrl`, `apply_browser_clearance()` and the `scraper.engine` package are removed. `SharedLimiter` becomes `SharedState`. `AbortedException` becomes `Aborted`, and the `CloudflareException` hierarchy becomes `Blocked` / `Impassable` / `Exhausted`, each carrying the layer it is attributed to — or `None`, when the failure is ours rather than the site's. Code that dereferences `exc.layer` or `exc.layer_info` must handle that; a type checker will point at every such place.
- New extras: `browser` (nodriver) and `botauth` (cryptography). `impersonate` is gone.
- **`ScraperConfig.impersonate` defaults to `""`, which resolves to `firefox`** — or to `chrome` when a browser solver is configured, because the bundled solver drives Chrome and a clearance is bound to a User-Agent _and_ a TLS fingerprint together. Read it through the new `ScraperConfig.profile()`; the field is no longer the answer on its own.

### Measured against 0.2.6

The rewrite was A/B'd against 0.2.6 on 150 hosts from lightnovel-crawler's source index, three arms per host, `curl_cffi` pinned to the same version in both, one classifier for every arm, arm order shuffled per host. `livetest/compare.py` runs it.

The first run said the rewrite had made per-request retrieval slightly _worse_: 0.2.6 took 56 of 150 hosts with impersonation off, 55 with it on, and 1.0 took 51 — losing five hosts head to head and winning one. Everything in this section is what closed that gap, and each item is here because it was measured, not reasoned about:

- **A first request now carries a `Referer` and matching `Sec-Fetch-Site`.** No browser does this — a typed address has no referrer, which is exactly why the rewrite sent none. Over 85 hosts that refuse an impersonated client it recovered three and cost zero, turning a 403-with-a-challenge into a full page. The coherent header _set_ matters more than the header: a synthesised referrer alongside `Sec-Fetch-Site: none` is a contradiction, and one host only yielded once both agreed.
- **A JavaScript-only redirect is followed instead of being mistaken for content.** A family of bot checks answers with a few hundred bytes of `window.location.replace('…?token=…')` — a `200`, no challenge marker, no Cloudflare header. Both releases handed that back as a successful retrieval, so a scraper reported success and collected an empty document. It was 19% of the corpus. No browser is needed because the destination is _emitted_ in the HTML; running the script would produce the URL already sitting there in plain text. New `Action.FOLLOW`, `Diagnosis.location` and `diagnosis.js_redirect()`.
- **The default impersonation profile is Firefox.** Over a random 150-host sample: firefox 85, safari 84, edge 82, chrome 81 — and against chrome, firefox won four hosts and lost none. Chrome being the most common browser is a reason to expect it to be unremarkable, not evidence that it is the least remarkable.
- **Pool sessions are released when a scraper closes.** `ExitPool.release()` existed, was never called, and only dropped the local lease. Every lease minted a fresh key that the pool then held until `SESSION_TTL`, so a process building several scrapers in a row walked the pool out of capacity — and the symptom was the misleading part: the next lease could not connect, a transport failure through a proxy is evidence about the exit, and the model reported a reputation block on a destination that never saw the request. Needs tor-pool 0.2.1, which puts `DELETE /api/sessions/{key}` on the `proxy` scope.

After those, on the same corpus with the archive tier **off** — so nothing is borrowed that 0.2.6 cannot do — 1.0 takes 82 of 150 against 0.2.6's best of 76, and 30.8% of the hard hosts against 25.6%. Head to head it wins nine and loses none (sign test p = 0.004). Hosts serving an unrecognised stub fell from 28 to 6. With the archive tier on, total reach was 73% against 39%.

### Added

- `scraper.layers` — the model as code: nineteen layers, what each reads (`Trait`), what this library does about it (`Stance`), the bound (`weakest`) and the arithmetic that shows why fixing the wrong layer gains nothing (`marginal_gain`). Layers 2–5 are declared as one barrier, and `expand()` keeps any reach set closed over the group.
- `scraper.diagnosis` — a response becomes a binding layer plus an action, as a pure function over primitives. Three readings that a status-code table gets wrong: a `200` carrying a challenge is a failure, a `429` is a pacing problem rather than a spent address, and a `403` with error 1010 is about the automation channel rather than the address. A `407` is reported as our own proxy credential, not as the site needing a login.
- `scraper.planner` — chooses the cheapest capability whose reach covers the binding layer. Three rules that contradict the conventional table: a possessed property is never rotated away from; rotation requires somewhere better to go, so a pool of published ranges stops with an explanation instead of cycling; and escalation only goes to a tier that actually reaches the layer. Repeated failure at an already-covered emitted layer is re-attributed to the per-zone composite, because recurrence is the only evidence available from outside.
- `scraper.identity` — the emitted signals as one indivisible thing. `Clearance.usable_by()` refuses to replay a clearance under a different identity, which makes the classic rotating-proxy failure structurally impossible rather than merely documented.
- `scraper.exits` — addresses described by _kind_, and `ExitKind.reach` deciding what layer 1 can be told. Leased per origin and held; rotation happens on evidence, never on a timer. tor-pool support is retained, and a failure report now carries the kind derived from the binding layer.
- `scraper.pacing` — inter-request gaps drawn from a gamma distribution rather than set to a constant, occasional reading pauses, homepage warm-up, and a real referrer chain with fetch metadata. Throttles widen a learned per-origin interval that persists.
- `scraper.memory` — per-origin state that survives the process: the binding layer, the working tier, a clearance and the identity it belongs to, the learned interval, observed JSON endpoints, and recorded decoy URLs. On by default, because the layer it exists for cannot be satisfied by a process that forgets.
- `scraper.state.SharedState` — shares the address, identity, history, pacing, referrer chain and decoy list between scrapers pointed at one site. Two scrapers with separate state do not look like one visitor going faster; they look like two who contradict each other.
- `scraper.tiers` — `archive` (Wayback, serving the original URL so links resolve against the real site), `direct` (the baseline), `clearance` (solve once, reuse many, delegating every request to `direct` so the solve and the fetch cannot diverge), and `managed` (a provider callable; none bundled, since a wrapper that guesses a vendor format wrong fails in a way that looks like the site blocking you).
- `scraper.browser` — a two-method `BrowserSolver` protocol, a `nodriver` adapter, and `CallableSolver` for anything else. Headed and WebRTC-disabled by default, both deliberately: a headless build reports a software renderer, and a STUN request reports the host's real address past the proxy without any request failing. One browser profile directory per address.
- `scraper.links` — `safe_links` enumerates only anchors a person could click, and `TopicGuard` notices content that stopped being about the site. This is the only defence against the one layer that returns no error, so the guard runs on the way out rather than on demand.
- `scraper.botauth` — RFC 9421 Ed25519 request signing with the `web-bot-auth` tag, plus the key directory document to publish. The one layer with no bypass, and for a crawler willing to identify itself, the cheapest tier in the stack.
- `Scraper.explain(url)` and `Scraper.knows(url)` — what the library concluded is binding, which tier settled, how fast it has learned it can go, and what it has available.
- `livetest/` — a live verification harness that exercises every path against real Cloudflare deployments, using every host in lightnovel-crawler's source index as the corpus. Separate from `tests/`, which stays offline. See [livetest/README.md](https://github.com/lncrawl/scraper/blob/main/livetest/README.md); the current run is the [live report](https://lncrawl.github.io/scraper/live-report/).

### Fixed before release, found by live traffic

Most of what was fixed before release was found this way, and none of it was visible to a stubbed transport. These are not regressions from 0.2.x — they are defects in the new code, and two of them made a whole feature silently useless while every unit test passed. Each has a regression test whose docstring says it was found live.

- **Cloudflare's injected JavaScript-Detections script was read as a challenge.** The script is served from `/cdn-cgi/challenge-platform/scripts/jsd/…` on ordinary _successful_ pages, and that path was a challenge marker — so content pages were diagnosed as interstitials. Measured across two live populations before changing it: the bare prefix appeared on 9 of 10 normally-served pages, the challenge-only `/h/` orchestrate sub-path on none. 18 of 22 hosts reported as challenged were serving content fine. The same marker also stopped the browser solve loop from ever detecting "cleared", so every solve burned its full timeout.
- **The archive tier could never find a capture.** A negative Wayback CDX `limit` is documented as "the last N rows" but returns an empty body once a filter is applied. The query is now bounded server-side and the newest rows taken from the tail. Separately, an unbounded query timed out on popular URLs, and a rate-limited index was reported as "nothing archived" — all three produced the same misleading message, so a lookup failure, an empty index and an age limit now say which they are, and the index is retried once.
- **Real navigation was being dropped as decoy content.** An anchor containing only an icon-font element counted as "nothing rendered", and a URL took the verdict of whichever anchor appeared first — so a card's empty overlay anchor rejected a page its own text anchor linked to. On one real page 11 of 11 rejections were wrong.
- **A stop could advise configuring a capability that was already configured.** A browser solver that ran and produced no clearance yielded "Configure a browser solver". The message now says the tier ran and failed, and quotes what it reported.
- **Rotating with nowhere to go spent the rotation budget on one address.** Found against a host that bans this machine's ASN outright. The pool now reports whether an alternative exists, and with none the stop is immediate.
- **A proxy refusing our own credential was diagnosed as the site's IP reputation.** tor-pool 0.2 enforces authentication, and a rejected SOCKS5 handshake never becomes an HTTP response — so it reached `diagnose_transport`, which blamed the exit for every proxied transport error. Three wrong things followed: the address was rotated though nothing was wrong with it, the pool was told a healthy exit was `blocked`, and layer 1 was written to the origin's persisted profile — so a missing token left behind a permanent verdict that the _site_ refuses this address. A proxy that refuses us is now `REFUSE` with no layer, matching how HTTP 407 was already handled. The distinction is drawn on curl's wording rather than the exception class, because an unreachable destination reported through a SOCKS5 reply raises the same `ProxyError` and that one really is evidence about the exit.
- **A failure with nothing to attribute was reported as layer 15.** `Blocked` required a layer, so a layer-less stop borrowed `Layer.WORKERS` — and "L15 Operator edge code" is indistinguishable from a Cloudflare Worker refusing the request. `Blocked.layer` is now `Optional` and renders as "no detection layer".
- **The `browser` extra failed with a raw dependency error on unsupported Pythons.** nodriver raises `TypeError` before 3.10 and `SyntaxError` on 3.14; both now produce a message naming the version floor, and the extra is marked so it does not install where it cannot load.

### Fixed

- **One share-button link took out a page's whole crawl frontier.** `extract_host` read `urlparse(...).port`, which raises rather than returning `None` when the netloc's `:` is followed by something that is not a number — so an ordinary `whatsapp:send?text=…` anchor aborted `safe_links` for the entire page. The port is now optional and the host survives without it.

## [0.2.6] - 2026-07-29

### Added

- `TorPoolProxyUrl`: support for [tor-pool](https://github.com/lncrawl/tor-pool), which fronts many Tor instances with one sticky SOCKS port. The SOCKS5 username is a session key, so a scrape keeps the same exit IP until it rotates; rotation goes through the pool's API and skips Tor's ~10s NEWNYM cooldown by reassigning to an already-built instance.

Set `token` to a `proxy`-scoped token from the pool — it is required by tor-pool 0.2 and later, and is sent both as the SOCKS5 password and as a bearer token on the pool's API. Without it the pool answers `401`, and because those calls are best-effort the failure would otherwise pass as a warning while the pool quietly stopped hearing about soft blocks; that specific case is logged at `error` instead.

- `ProxyManager.report_failure()`: reports 403s, challenges, rate limits and transport errors to the pool. This is the only signal that catches a soft block — a proxy relaying bytes cannot see a 403 or a captcha inside an HTTPS tunnel — and it is what lets the pool quarantine a burnt exit. Sent automatically by the engine; call it directly when your own code detects a block.

The pool weighs a report by what it says went wrong, so each one carries a _kind_ as well as free text. A 429 that no challenge handler claimed is sent as `rate_limited` rather than as a generic failure: a throttle says the exit works and is being asked for too much, and reported as a block it would retire a working exit while the next one is throttled just the same.

- `scraper.engine.proxy_manager.FAILURE_KINDS`, the mapping from a failure reason to the kind sent alongside it. Reasons the engine raises itself are all covered, as is the pool's own vocabulary for callers passing it straight through; anything else is still reported and the pool counts it as unclassified. Sent explicitly rather than left to the pool to read out of the free text — its aliases exist for callers written before kinds did, so leaning on them means a vocabulary drift on either side quietly downgrades every report to unremarkable.
- `examples/13_tor_pool.py`.

### Fixed

- Rotating a proxy now drops pooled connections. A live keep-alive stays bound to its original exit, so without this the exit IP appeared not to change until the socket happened to be evicted.
- A pool that no longer knows a session is no longer a warning. Acting on a report, the pool takes the instance out of rotation and unpins its sessions, so the next report about that session answers `404` — routine, and the next request re-pins to a healthy instance, but it logged a warning per report for exactly the exit that was failing most.

## [0.2.5] - 2026-07-23

### Added

- `SharedLimiter`: a shareable throttle clock + concurrency semaphore. Give the same limiter to every `Scraper` that talks to one host — via the new `limiter=` constructor argument or `adopt_limiter()` — and the host-wide request rate and in-flight cap are enforced across all of them, while each scraper keeps its own cookies, headers, and abort signal.
- `Scraper` now forwards extra keyword arguments (e.g. `limiter=`) to the underlying `ScraperEngine`.

## [0.2.4] - 2026-06-28

### Fixed

- `ScraperEngine.close()` now closes the curl_cffi impersonation transport. Previously `requests.Session.close()` only disposed the standard urllib3 adapters, leaking the curl_cffi session (libcurl handle + connection pool) when impersonation was enabled, causing per-job scrapers to accumulate native handles.
- Re-mounting TLS adapter to repalce the existing `https://` adapter in `self.adapters`. Close the old one first so its `urllib3` `PoolManager` (open sockets) and `SSLContext` are released now; cipher rotation re-mounts almost every request, so relying on cyclic GC lets these native handles accumulate.

## [0.2.3] - 2026-06-16

### Changed

- When fallback to direct is not allowed and no proxies are available, raising error even before making the request.

### Fixed

- The proxy configuration was returning raw string URL. Changed it to proper proxy object format.

## [0.2.2] - 2026-06-16

### Fixed

- On proxy error, re-enable fallback to direct

## [0.2.1] - 2026-06-16

### Changed

- **`scraper._engine` → `scraper.engine`** — the engine sub-package is now a public module; all internal imports updated accordingly
- **`scraper._utils` → `scraper.utils`** — utilities sub-package promoted to public
- **`scraper.exceptions`** — `CloudflareException` and `AbortedException` are now importable directly from `scraper.engine.exceptions` (previously `scraper._engine.exceptions`)
- **`ProxyManager` rewritten** — moved from `scraper._engine.proxy_manager` to `scraper.engine.proxy_manager`; richer proxy rotation, Tor support split into a dedicated example
- **`ScraperConfig` / proxy config consolidated** — `_engine/config.py` merged into `scraper/config.py`; `EventLock` moved to `scraper/utils/event_lock.py`
- **Examples reorganised** — `09_proxies.py`, `10_tor_proxy.py` added; `09_proxies_and_tor.py` removed

## [0.1.2] - 2026-06-13

### Changed

- Replace `quickjs` with `exejs` as the JavaScript engine for solving Cloudflare IUAM (V1) challenges. `exejs` is a pure-Python JS evaluator that eliminates the compiled C extension dependency, improving cross-platform compatibility and installation reliability.

## [0.1.1] - 2026-06-12

### Fixed

- `CipherSuiteAdapter.send()`: clear `check_hostname` and set `verify_mode = CERT_NONE` before urllib3 touches the shared SSL context when `verify=False` is requested. Previously, the SSL auto-retry in `_send()` would crash with `ValueError: Cannot set verify_mode to CERT_NONE when check_hostname is enabled` instead of gracefully falling back to unverified mode.

## [0.1.0] - 2026-06-04

Initial public release of `lncrawl-scraper`, extracted from [lightnovel-crawler](https://github.com/lncrawl/lightnovel-crawler).

### Added

- `Scraper` — a `requests.Session` subclass with transparent Cloudflare challenge handling (v1, v2, v3, Turnstile) and helpers: `get_soup`, `post_soup`, `get_json`, `post_json`, `get_file`, `get_image`, `submit_form`, `ping`.
- `PageSoup` — a null-safe BeautifulSoup wrapper; selection methods never return `None` and text/HTML accessors always return `str`.
- Typed configuration: `ScraperConfig`, `StealthConfig`, `ProxyConfig`, `BrowserConfig`, plus the `default_config()` factory.
- **Browser fingerprint impersonation** (`impersonate` extra): route requests through `curl_cffi` for a real Chrome/Firefox TLS (JA3/JA4) and HTTP/2 fingerprint, with the spoofed User-Agent family aligned to the target.
- **Browser-assisted clearance**: `apply_browser_clearance()` to reuse a `cf_clearance` cookie + User-Agent solved by an external real browser.
- **Accurate Client Hints**: `sec-ch-ua` / platform / mobile derived from the chosen User-Agent (Chromium only) instead of hardcoded values.
- Stealth mode, proxy rotation with Tor identity refresh, TLS cipher rotation, rate limiting, and cooperative `abort()`.
- `py.typed` marker (PEP 561) and full type coverage.

[1.10.3]: https://github.com/lncrawl/scraper/compare/v1.10.2...v1.10.3
[1.10.2]: https://github.com/lncrawl/scraper/compare/v1.10.1...v1.10.2
[1.10.1]: https://github.com/lncrawl/scraper/compare/v1.10.0...v1.10.1
[1.10.0]: https://github.com/lncrawl/scraper/compare/v1.9.1...v1.10.0
[1.9.1]: https://github.com/lncrawl/scraper/compare/v1.9.0...v1.9.1
[1.9.0]: https://github.com/lncrawl/scraper/compare/v1.8.0...v1.9.0
[1.8.0]: https://github.com/lncrawl/scraper/compare/v1.7.0...v1.8.0
[1.7.0]: https://github.com/lncrawl/scraper/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/lncrawl/scraper/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/lncrawl/scraper/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/lncrawl/scraper/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/lncrawl/scraper/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/lncrawl/scraper/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/lncrawl/scraper/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/lncrawl/scraper/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/lncrawl/scraper/compare/v0.2.6...v1.0.0
[0.2.6]: https://github.com/lncrawl/scraper/compare/v0.2.5...v0.2.6
[0.2.5]: https://github.com/lncrawl/scraper/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/lncrawl/scraper/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/lncrawl/scraper/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/lncrawl/scraper/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/lncrawl/scraper/compare/v0.1.2...v0.2.1
[0.1.2]: https://github.com/lncrawl/scraper/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/lncrawl/scraper/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/lncrawl/scraper/releases/tag/v0.1.0
