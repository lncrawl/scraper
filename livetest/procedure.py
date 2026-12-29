"""In which order should a client try? Scores the procedure of the white paper on recorded answers.

    uv run python livetest/procedure.py

It sends nothing. It reads the rounds of name_control.py, the runs of signatures.py and
predictions.py, and the browser runs of headless.py and solvers.py, and prints:

    order       the share of the operators that each order of clients opens, and what it costs
    moving      the same for a client that starts in a data centre and also has a home connection
    browser     what a real browser opened, by the answer that a site had given beforehand
    five sites  three operators whose answer to an honest name changed from run to run
    again       whether asking the same thing again helps
    elsewhere   sites that by now show something else, and how much they matter
"""

from __future__ import annotations

import collections
import json
import math
from typing import Any, Dict, List, Optional, Tuple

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
ORDERS: Tuple[Tuple[str, Tuple[str, ...], bool], ...] = (
    ("honest", ("honest",), False),
    ("contact", ("contact",), False),
    ("honest, then full", ("honest", "full"), False),
    ("honest, full if asked", ("honest", "full"), True),
    ("honest, tls-honest if asked", ("honest", "tls-honest"), True),
    ("full, then honest", ("full", "honest"), False),
    ("all sixteen", names.CLIENTS, False),
)


def served(cell: List[Any]) -> bool:
    return cell[0] == "served"


def asked(cell: List[Any]) -> bool:
    """A challenge or status 406: the answers after which another client was ever let in."""
    return cell[0] == "challenge" or cell[1] == 406


def walk(
    here: Dict[str, Row], order: Tuple[str, ...], careful: bool, home: Optional[Dict[str, Row]]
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
            if careful and last and not again and not asked(last):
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


def host(url: str) -> str:
    name = url.split("/")[2]
    return name[4:] if name.startswith("www.") else name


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
    print(
        f"  hidden Chrome got a clearance {len(passes)}, and it was accepted from a light client"
        f" {sum(row['cleared'] for row in passes)}"
    )
    print("  if the operators that still challenge at home behave like these hosts:")
    for data in names.load():
        if data["round"] not in ("b1", "b2"):
            continue
        group = {row["url"]: row for row in data["rows"] if names.usable(row)}
        vote = names.weights(list(group))
        won = sum(
            vote[url]
            for url, row in group.items()
            if served(row["honest"])
            or (asked(row["honest"]) and (served(row["full"]) or host(url) in opened))
        )
        print(f"    {data['round']}  {100 * won / sum(vote.values()):.1f}%")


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
    print("`if asked`: only after a challenge or status 406")
    print(f"{'':29}" + "".join(f"{name:>18}" for name in order))
    for title, clients, careful in ORDERS:
        found = [walk(rounds[name], clients, careful, None) for name in order]
        print(f"{title:29}" + "".join(f"{a:8.1f}%{b:5.2f}{c:5.2f}" for a, b, c in found))
    print("\nmoving: from the data centre, then from home after any refusal")
    for title, clients, careful in (ORDERS[0], ORDERS[3]):
        cells = [
            walk(rounds[a], clients, careful, rounds[b]) for a, b in (("a1", "b1"), ("a2", "b2"))
        ]
        print(f"{title:29}" + "".join(f"{a:8.1f}%{b:5.2f}{c:5.2f}" for a, b, c in cells))
    browser()
    five(every)
    print(
        "\nagain: sites that turned `honest` away in the first round, and served it in the second"
    )
    for a, b in PAIRS:
        shut = [u for u, r in rounds[a].items() if u in rounds[b] and not served(r["honest"])]
        print(f"  {a}, {b}  {sum(served(rounds[b][u]['honest']) for u in shut)} of {len(shut)}")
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
