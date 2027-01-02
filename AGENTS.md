# AGENTS.md

`lncrawl-scraper`, imported as `scraper`: a scraping library built around a model of bot detection, not around a request
pipeline. Python 3.11.5 and later.

**Read [docs/model.md](docs/model.md) before you change how a request is made or judged.** Most choices here follow from two
statements in it, and an obvious improvement is usually something that was removed on purpose.

## Commands

```bash
uv sync
uv run poe lint         # ruff and pyright. Run it before you finish
uv run poe lint-fix
uv run poe test         # offline and fast. One file: uv run pytest tests/test_planner.py -q
uv run poe build        # lint, test and build
```

## Where things are (`src/scraper/`)

Each module has a docstring that says which layer it is about and why it works as it does. Read that first.

- **The judgement, pure and tested as such**: `layers.py` (19 layers, and what may change), `diagnosis.py` (a response to a
  layer), `planner.py` (a layer to a decision). **New judgement goes here**, never in `session.py`, which is only the loop.
- What a request looks like: `identity.py`, `transport.py`, `pacing.py`, `exits.py`, `tiers/`.
- What is remembered: `state.py` (shared by all scrapers of a process), `memory.py` (on disk), `solves.py` (clearances).
- Browsers: `browser.py` (the protocol), `cdp.py` (Chrome), `bidi.py` (Firefox), `browsers.py` (finding one), `tick.py`
  (the box of a check), `window.py` and `signin.py` (for a person).
- The rest: `config.py`, `soup.py`, `links.py`, `botauth.py`, `utils/`.

## Invariants

In each of these, a plausible change is wrong.

1. **Nothing reacts to a status code.** `diagnose()` turns a response into a layer, `Planner.react()` a layer into a
   decision. `if response.status_code ==` in the session is a bug.
2. **Never rotate away from a layer whose `Trait` is *possess*.** It measures a history, which rotating resets.
   `Planner._slow_down` is for those.
3. **Rotate only to somewhere better.** If no address clears layer 1 (`ExitKind.reach`), the planner stops and says why. A
   challenge moves only to a better *kind* of address (`Move.RELOCATE`). The exceptions are a browser that was refused with
   nobody watching (`SolveRefused`), and a plain refusal by a score (`planner._SCORED`) with no tier left: both may
   try any other address, within `max_rotations`.
4. **No tier claims layers 18 or 19.** They read a secret.
5. **The transport owns the headers**, and their order is read. Identity changes only what is in `identity.OVERRIDABLE`.
6. **The profile owns the User-Agent**, until a browser earns a clearance. The one other name is `app_name`, which only the
   `named` tier sends.
7. **A clearance is sent only under the identity that earned it** (`Clearance.usable_by()`).
8. **Layers 2 to 5 go together.** Build reach sets with `layers.expand()`.
9. **Only a real detection is blamed on a layer.** A tier that cannot serve a call raises `TierUnavailable`, never `Blocked`.
   A proxy that refuses a login, or a site that never answered, gets `layer=None`. A wrong layer rotates an innocent address,
   reports it as blocked, and stays in the memory of the site. What the site showed a browser in place of a check does count
   (`refusal`, judged by `diagnosis.unserved()`).
10. **`diagnosis` and `planner` stay pure**: no I/O.
11. **Where a measurement and the model disagree, the measurement wins, and a comment says so.** A first request has a made-up
    `Referer`, and the default profile is Firefox. Do not correct either without running `livetest/compare.py` again.
12. **An unknown site is asked with the profile first. The `named` tier only goes around a challenge.** It sends `app_name`
    with a plain client, as a `GET` or `HEAD`, without the headers, cookies or clearance of a browser. Do not make it the
    first request, do not try it after a plain 403, do not send the name through the impersonating transport, and give it no
    default name. Each was measured in `livetest/name_control.py`.

**Removed on purpose, do not add back:** rotating TLS ciphers, random headers, solving challenges in the process, a
User-Agent generator, `fallback_to_direct`, request hooks, a timer that refreshes the session. The 1.0.0 section of
`CHANGELOG.md` has the reasons. `CdpSolver(tick=True)` only presses the box of a check, and is off by default. Never let it
compute an answer.

## Conventions

- Relative imports inside the package. Full type annotations.
- A comment says why, never what. Most name the bug that the code avoids.
- A public name goes in `__all__` of `__init__.py`, in the README, and on its page in `docs/`, all together.
- Few core dependencies. A new capability is an extra, imported lazily, which raises `MissingDependency`.
- `CHANGELOG.md` becomes the release notes. Never wrap a line in it. An entry is a bold sentence and the shortest reason that
  would stop someone from undoing it.

## Tests

- `FakeTransport` in `tests/conftest.py` takes the place of the network.
- **Every test that makes a `Scraper` uses `fast_config` or `make_config`**, or it writes into the real memory on disk.
- The name of a test says what goes wrong without it.
- `livetest/` runs against real sites, apart from `poe test`. **Run it after a change to the transport, the markers of
  `diagnosis`, a tier or the exits**: a mock only confirms what you believe. See
  [livetest/README.md](livetest/README.md). What it finds gets a unit test that says it was found live.

## Commits and releases

- **Never commit or push unless the user asks for it in that moment.** Draft the message instead: an imperative subject
  without a type prefix, up to about 60 characters, bullets for a change that is not trivial, no AI attribution. One logical
  change for each commit.
- Releases: the `releasing` skill.
