"""In which order should a client try? Scores the procedure of the white paper on recorded answers.

    uv run python livetest/procedure.py

It sends nothing. It reads the rounds of name_control.py, the runs of signatures.py and
predictions.py, and the browser runs of headless.py and solvers.py, and prints:

    order       the share of the operators that each order of clients opens, and what it costs
    moving      the same for a client that has a second address to ask from after a refusal
    set aside   what the sites that a round leaves out would change, and the shares by site
    place       whether a request that came late in the order of a site was served less often
    after       what a second client got, by the answer that the first one had been given
    pairs       the name alone against the profile and against the name with first-visit headers
    browser     what a real browser opened, by the answer that a site had given beforehand
    five sites  three operators whose answer to an honest name changed from run to run
    again       whether asking the same thing again helps
    elsewhere   sites that by now show something else, and how much they matter
"""

from __future__ import annotations

import collections
import json
import math
from typing import Any, Callable, Dict, List, Optional, Tuple

import name_control as names

Row = Dict[str, Any]

# What a light client got before the browsers were tried, from an earlier run of probe.py. The
# other 19 of the 46 hosts were not in it.
CHALLENGED = """centralnovel.com chereads.com ranobes.net ranobes.top novelupdates.com novelgo.id
    dragontea.ink foxaholic.com arcanetranslations.com f-w-o.com scribblehub.com kissmanga.in
    syosetu.org daotranslate.com aquareader.org foxteller.com skydemonorder.com katreadingcafe.com
    novelasligeras.net ln.hako.vn docln.net""".split()
REFUSED = """novelmania.com.br novelfrance.fr smnovels.com librarynovel.com novelnext.com
    readlightnovel.online""".split()

# Operators whose page is no longer the one in the list: betting, films, a webcam site, a defaced
# page, or a notice that the site has closed. Read from the titles in signatures/ and predictions/.
ELSEWHERE = """batotwo.com freemanga indowebnovel mangatoto manhuaplus mostnovel newnovel novelnext
    novelzec wordexcerpt pandamanga""".split()

FIVE = [
    f"https://{host}/"
    for host in (
        "www.fanfiction.net",
        "www.fictionpress.com",
        "www.royalroad.com",
        "www.webnovel.com",
        "m.webnovel.com",
    )
]
PAIRS = (("a1", "a2"), ("b1", "b2"), ("tor1", "tor2"))
Cell = List[Any]
GoOn = Optional[Callable[[Cell], bool]]


def served(cell: Cell) -> bool:
    return cell[0] == "served"


def asked(cell: Cell) -> bool:
    """A challenge or status 406: the answers after which another client was ever let in."""
    return cell[0] == "challenge" or cell[1] == 406


def challenged(cell: Cell) -> bool:
    return cell[0] == "challenge"


def reached(row: Row) -> bool:
    """Whether the profile was served, or the name alone after the profile was challenged."""
    return served(row["full"]) or (challenged(row["full"]) and served(row["bare"]))


# The third field says after which answers the next client is tried. None: after any refusal.
ORDERS: Tuple[Tuple[str, Tuple[str, ...], GoOn], ...] = (
    ("honest", ("honest",), None),
    ("contact", ("contact",), None),
    ("honest, then full", ("honest", "full"), None),
    ("honest, full if asked", ("honest", "full"), asked),
    ("honest, tls-honest if asked", ("honest", "tls-honest"), asked),
    ("full, then honest", ("full", "honest"), None),
    ("all sixteen", names.CLIENTS, None),
    ("full", ("full",), None),
    ("bare", ("bare",), None),
    ("full, then bare", ("full", "bare"), None),
    ("full, bare if challenged", ("full", "bare"), challenged),
    ("bare, full if challenged", ("bare", "full"), challenged),
)
MOVING = ("honest", "honest, full if asked", "full", "full, bare if challenged")
MOVES = (("a1", "b1"), ("a2", "b2"), ("a1", "tor1"), ("a2", "tor2"), ("b1", "tor1"), ("b2", "tor2"))


def walk(
    here: Dict[str, Row], order: Tuple[str, ...], careful: GoOn, home: Optional[Dict[str, Row]]
) -> Tuple[float, float, float]:
    """The share served, and the requests and refusals for each site. Operators count once.

    With *home*, the first client asks once more from there after any refusal, and the rest of the
    order goes on from there.
    """
    urls = [url for url in here if home is None or url in home]
    vote = names.weights(urls)
    won = sent = turned = 0.0
    for url in urls:
        row = (home or here)[url]
        steps = ([here[url][order[0]]] if home else []) + [row[client] for client in order]
        last: List[Any] = []
        for place, cell in enumerate(steps):
            again = home is not None and place == 1
            if careful and last and not again and not careful(last):
                break
            last = cell
            sent += vote[url]
            if served(cell):
                won += vote[url]
                break
            turned += vote[url]
    total = sum(vote.values())
    return 100 * won / total, sent / total, turned / total


def fisher(a: int, b: int, c: int, d: int) -> float:
    """Two-sided exact test on a table of two by two."""
    row, column, total = a + b, a + c, a + b + c + d

    def chance(x: int) -> float:
        return math.comb(row, x) * math.comb(total - row, column - x) / math.comb(total, column)

    low, high = max(0, column - (total - row)), min(row, column)
    return sum(p for p in map(chance, range(low, high + 1)) if p <= chance(a) * (1 + 1e-9))


def interval(k: int, n: int, alpha: float = 0.05) -> Tuple[float, float]:
    """The exact interval of Clopper and Pearson for *k* of *n*, in 100."""

    def below(p: float, most: int) -> float:
        return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(most + 1))

    def root(test: Callable[[float], bool]) -> float:
        low, high = 0.0, 1.0
        for _ in range(60):
            middle = (low + high) / 2
            low, high = (middle, high) if test(middle) else (low, middle)
        return low

    low = 0.0 if k == 0 else root(lambda p: 1 - below(p, k - 1) < alpha / 2)
    high = 1.0 if k == n else root(lambda p: below(p, k) > alpha / 2)
    return 100 * low, 100 * high


def host(url: str) -> str:
    name = url.split("/")[2]
    return name[4:] if name.startswith("www.") else name


def of(hostname: str) -> str:
    return names.operator(f"https://{hostname}/")


def browser() -> None:
    here = names.ROUNDS.parent
    arms = json.loads((here / "headless.json").read_text(encoding="utf-8"))["arms"]
    rows = next(arm["rows"] for arm in arms if arm["arm"] == "corrected")
    foxes = json.loads((here / "bidi-corpus.json").read_text(encoding="utf-8"))["arms"]["hidden"]
    # One host was asked four times. Its last answer stands here, and the paper's table has the first.
    hidden = {row["url"]: row for row in rows if row["headless"]}
    opened = {host(row["url"]) for row in [*rows, *foxes] if row["cleared"]}
    passes = [row for row in hidden.values() if "cf_clearance" in (row["clearance_cookie"] or [])]
    print("\nbrowser: hosts that a light client could read after a browser had been there")
    print(f"  any browser                   {len(opened)} of {len(hidden)}")
    good = [sum(name in opened for name in group) for group in (CHALLENGED, REFUSED)]
    print(f"  challenged beforehand         {good[0]} of {len(CHALLENGED)}")
    print(f"  refused without a challenge   {good[1]} of {len(REFUSED)}")
    p = fisher(good[0], len(CHALLENGED) - good[0], good[1], len(REFUSED) - good[1])
    print(f"  the same groups, p            {p:.3f}")
    for label, group, won in (("challenged", CHALLENGED, good[0]), ("refused", REFUSED, good[1])):
        low, high = interval(won, len(group))
        print(
            f"  {label:11} {len(group)} hosts of {len({of(name) for name in group})} operators,"
            f" opened {won}: between {low:.0f}% and {high:.0f}%"
        )
    print(
        f"  hidden Chrome got a clearance {len(passes)}, and it was accepted from a light client"
        f" {sum(row['cleared'] for row in passes)}"
    )
    rate = good[0] / len(CHALLENGED)
    low, high = (bound / 100 for bound in interval(good[0], len(CHALLENGED)))
    print("  if the operators that still challenge at home behave like these hosts:")
    print("    counted: only the hosts that a browser did open. rate: the share above, on every")
    print("    operator that still challenges, and the same with the two ends of its interval")
    for title, first, second, go_on in (
        ("honest, full if asked", "honest", "full", asked),
        ("full, bare if challenged", "full", "bare", challenged),
    ):
        for data in names.load():
            if data["round"] not in ("b1", "b2"):
                continue
            group = {row["url"]: row for row in data["rows"] if names.usable(row)}
            vote = names.weights(list(group))
            total = sum(vote.values())
            light = sum(
                vote[url]
                for url, row in group.items()
                if served(row[first]) or (go_on(row[first]) and served(row[second]))
            )
            left = {
                url
                for url, row in group.items()
                if go_on(row[first]) and not served(row[first]) and not served(row[second])
            }
            counted = light + sum(vote[url] for url in left if host(url) in opened)
            asks = sum(vote[url] for url in left)
            cells = [100 * (light + asks * share) / total for share in (rate, low, high)]
            print(
                f"    {title:26}{data['round']}  light clients {100 * light / total:.1f}%,"
                f" counted {100 * counted / total:.1f}%, rate {cells[0]:.1f}%"
                f" ({cells[1]:.1f}% to {cells[2]:.1f}%)"
            )


def after(rounds: Dict[str, Dict[str, Row]], first: str, second: str) -> None:
    """What *second* got where *first* had been turned away, by operator and round."""
    found: Dict[str, List[int]] = collections.defaultdict(lambda: [0, 0])
    who: Dict[str, set] = collections.defaultdict(set)
    met: Dict[str, set] = collections.defaultdict(set)
    sites: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for rows in rounds.values():
        groups: Dict[Tuple[str, str], List[bool]] = collections.defaultdict(list)
        for row in rows.values():
            cell = row[first]
            if served(cell):
                continue
            what = "challenge" if challenged(cell) else f"{cell[0]} {cell[1]}"
            groups[what, names.operator(row["url"])].append(served(row[second]))
            got = row[second]
            sites[what]["served" if served(got) else f"{got[0]} {got[1]}"] += 1
        for (what, operator), votes in groups.items():
            found[what][1] += 1
            met[what].add(operator)
            if sum(votes) * 2 > len(votes):
                found[what][0] += 1
                who[what].add(operator)
    print(f"  `{second}` after `{first}` was turned away")
    for what in sorted(found, key=lambda key: -found[key][1]):
        won, total = found[what]
        print(f"    {what:14}{won:4} of {total:<4} {', '.join(sorted(who[what]))}")
        # An operator is counted once here however many rounds it was in, and it counts as
        # having served the second client if it did so in any of them.
        low, high = interval(len(who[what]), len(met[what]))
        print(
            f"    {'':14}operators: {len(who[what])} of {len(met[what])},"
            f" between {low:.0f}% and {high:.0f}%"
        )
        print(f"    {'':14}sites: {dict(sites[what].most_common())}")
    one, other = "challenge", "refused 403"
    a, b = len(who[one]), len(who[other])
    p = fisher(a, len(met[one]) - a, b, len(met[other]) - b)
    print(f"    after a challenge against after status 403, by operator: p={p:.2f}")
    print(f"    operators in both groups: {len(met[one] & met[other])}")


def lines(folder: str, key: str) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Outcome by run, site and client."""
    out: Dict[str, Dict[str, Dict[str, str]]] = {}
    for path in sorted((names.ROUNDS / folder).glob("*.jsonl")):
        sites: Dict[str, Dict[str, str]] = collections.defaultdict(dict)
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            sites[row["setting"]][row[key]] = row["outcome"]
        out[path.stem] = sites
    return out


def five(rounds: Dict[str, Dict[str, Row]]) -> None:
    signs, asks = lines("signatures", "client"), lines("predictions", "ask")
    words = {d["round"]: {r["url"]: r for r in d["rows"]} for d in names.load(words=True)}
    print("\nfive sites of three operators, served in all runs")
    for route, pair in (("datacentre", ("a1", "a2")), ("home", ("b1", "b2"))):
        runs = [name for name in signs if name.startswith(route)]
        found = {
            "honest": [rounds[k][u]["honest"][0] for k in pair for u in FIVE]
            + [words[f"words-{route}"][u]["invented"][0] for u in FIVE]
            + [signs[run][u]["honest"] for run in runs for u in FIVE]
            + [asks[f"{route}-1"][u]["invented"] for u in FIVE],
            "tls-honest": [rounds[k][u]["tls-honest"][0] for k in pair for u in FIVE]
            + [asks[f"{route}-1"][u]["new connection"] for u in FIVE],
            "full": [rounds[k][u]["full"][0] for k in pair for u in FIVE]
            + [signs[run][u]["full"] for run in runs for u in FIVE],
        }
        shown = ", ".join(f"{k} {v.count('served')} of {len(v)}" for k, v in found.items())
        print(f"  {route:12}{shown}")


def main() -> None:
    every = {data["round"]: {row["url"]: row for row in data["rows"]} for data in names.load()}
    rounds = {
        name: {url: row for url, row in rows.items() if names.usable(row)}
        for name, rows in every.items()
    }
    order = [name for pair in PAIRS for name in pair]
    print("order: served, requests per site, refusals per site")
    print(
        "`if asked`: only after a challenge or status 406. `if challenged`: only after a challenge"
    )
    print(f"{'':29}" + "".join(f"{name:>18}" for name in order))
    for title, clients, careful in ORDERS:
        found = [walk(rounds[name], clients, careful, None) for name in order]
        print(f"{title:29}" + "".join(f"{a:8.1f}%{b:5.2f}{c:5.2f}" for a, b, c in found))
    print("\nmoving: from the first address, then from the second after any refusal")
    print(f"{'':29}" + "".join(f"{f'{a} to {b}':>18}" for a, b in MOVES))
    for title, clients, careful in ORDERS:
        if title not in MOVING:
            continue
        cells = [walk(rounds[a], clients, careful, rounds[b]) for a, b in MOVES]
        print(f"{title:29}" + "".join(f"{a:8.1f}%{b:5.2f}{c:5.2f}" for a, b, c in cells))
    print("  the first address alone, over the sites that both rounds of a move could use")
    for title, clients, careful in ORDERS:
        if title not in MOVING:
            continue
        cells = [
            walk({u: r for u, r in rounds[a].items() if u in rounds[b]}, clients, careful, None)
            for a, b in MOVES
        ]
        print(f"{title:29}" + "".join(f"{a:8.1f}%{b:5.2f}{c:5.2f}" for a, b, c in cells))
    # The rows above stop the order at the first address after its first client. This asks the
    # whole order there before it moves, and keeps every site that the first round could use: a
    # site that the second round could not use counts by whatever it answered there.
    print("  `full, bare if challenged` in full at the first address, and then at the second")
    print(f"{'':29}" + "".join(f"{f'{a} to {b}':>18}" for a, b in MOVES))
    for title, both in (("the first address alone", False), ("and then the second", True)):
        cells = []
        for a, b in MOVES:
            vote = names.weights(list(rounds[a]))
            won = sum(
                vote[url]
                for url, row in rounds[a].items()
                if reached(row) or (both and url in every[b] and reached(every[b][url]))
            )
            cells.append(100 * won / sum(vote.values()))
        print(f"{title:29}" + "".join(f"{cell:17.1f}%" for cell in cells))
    # A round leaves out every site that gave any client no answer, a rate limit or a server
    # error. `kept` leaves out only the sites that gave no client an answer, and counts a
    # missing answer as not served. `by site` gives every site of the round one vote.
    print("\nset aside: what the shares would be if less were left out, or if sites were counted")
    print(f"{'':29}" + "".join(f"{name:>9}" for name in order))
    missing = ("silent", "limited", "error")
    empty = ("parked", "blank", *missing)
    kept = {
        name: {
            url: row
            for url, row in every[name].items()
            if any(row[client][0] not in empty for client in names.CLIENTS)
        }
        for name in order
    }
    cells = [f"{len(every[name]) - len(rounds[name]):9}" for name in order]
    print(f"{'sites set aside':29}" + "".join(cells))
    for client in ("full", "bare", "honest"):
        for title, groups in (("as reported", rounds), ("kept", kept)):
            shares = [names.opened(list(groups[name].values()), (client,)) for name in order]
            print(f"{client + ', ' + title:29}" + "".join(f"{share:8.1f}%" for share in shares))
        shares = [
            100 * sum(served(row[client]) for row in rounds[name].values()) / len(rounds[name])
            for name in order
        ]
        print(f"{client + ', by site':29}" + "".join(f"{share:8.1f}%" for share in shares))
    print("\nplace: served, by where in the order of a site the request came, over all rounds")
    places: Dict[int, List[int]] = collections.defaultdict(lambda: [0, 0])
    for name in order:
        for row in rounds[name].values():
            for place, client in enumerate(row["order"]):
                places[place // 4][0] += served(row[client])
                places[place // 4][1] += 1
    for quarter, (won, total) in sorted(places.items()):
        first, last = 4 * quarter + 1, 4 * quarter + 4
        print(f"  requests {first:2} to {last:2}  {won} of {total}  {100 * won / total:.1f}%")
    print("\nafter: operators and rounds, the majority of the sites of an operator decides")
    after(rounds, "full", "bare")
    after(rounds, "honest", "full")
    print("\npairs: operators that served only the one or only the other, one vote over all rounds")
    everything = [row for name in order for row in rounds[name].values()]
    for one, other in (("bare", "full"), ("bare", "honest"), ("honest", "full")):
        a, b = names.split(everything, one, other)
        print(f"  {one} / {other:8}{a}:{b}  p={names.chance(a, b):.3f}")
    browser()
    five(every)
    for client in ("honest", "full", "bare"):
        print(
            f"\nagain: sites that turned `{client}` away in the first round, and served it in the"
            " second"
        )
        for a, b in PAIRS:
            shut = [u for u, r in rounds[a].items() if u in rounds[b] and not served(r[client])]
            print(f"  {a}, {b}  {sum(served(rounds[b][u][client]) for u in shut)} of {len(shut)}")
    print("\nelsewhere: `honest` with and without the operators whose page is another one now")
    for name in order:
        rows = list(rounds[name].values())
        kept = [row for row in rows if names.operator(row["url"]) not in ELSEWHERE]
        shares = [names.opened(group, ("honest",)) for group in (rows, kept)]
        print(f"  {name:5}{shares[0]:6.1f}%{shares[1]:6.1f}%")
    left = [
        r for k in order for r in rounds[k].values() if names.operator(r["url"]) not in ELSEWHERE
    ]
    a, b = names.split(left, "honest", "python")
    print(f"  honest / python without them, over all rounds  {a}:{b}")


if __name__ == "__main__":
    main()
