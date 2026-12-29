"""What the records of own_matrix.py say, computed from the files and nothing else.

    uv run python livetest/own_report.py            # everything
    uv run python livetest/own_report.py parts      # one section
    uv run python livetest/own_report.py list "bot fight mode"   # every name it refused

    runs         how many requests, cases and settings each file holds
    steady       cases that were answered differently within a run, and between two runs
    settings     refused and served by setting, block of cases and route
    connections  what each kind of connection was answered, whatever the name
    parts        the shortest text that is refused, and where in a name it counts
    files        endings and paths that a setting leaves open
    headers      header changes that made a difference
    changes      which single change got a refused request served, by setting
    header sets  a library's own headers, and the same with one more
    learning     whether a listed name spoils an unlisted one that sends the same headers
    mixing       whether two names asked at the same moment get each other's answer
    old list     how far Browser Integrity Check follows the list of Bad Behavior
    versions     which version of that list fits best; needs `own_matrix.py lists` first
    catalogue    how many names of the public list each setting refuses

A case is what was asked: setting, name, connection, headers, method and path. The first full
runs did not wait until a change had settled, so of those only the settings in LONG are used.
"""

from __future__ import annotations

import collections
import json
import pathlib
import sys
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

import own_cases

HERE = pathlib.Path(__file__).parent
RUNS = HERE / "name_control" / "matrix"
UNSETTLED = ("datacentre-1", "tor-1", "datacentre-2", "tor-2")
LONG = ("nothing", "browser integrity check", "bot fight mode", "under attack mode")
NOT_CASES = (
    "settling",
    "sentinel",
    "outage",
    "order",
    "burst",
    "after burst",
    "mixing",
    "learning",
)
CASE = ("name", "link", "heads", "method", "path", "scheme", "change")
PLAIN = {"link": "requests", "heads": "first", "method": "GET", "path": "", "scheme": "https"}
CHECK, FIGHT = "browser integrity check", "bot fight mode"

Row = Dict[str, Any]
Case = Tuple[Any, ...]


def load() -> Dict[str, List[Row]]:
    """Every run by name, without the settings of the first runs that had not settled."""
    out = {}
    for path in sorted(RUNS.glob("*.jsonl"), key=lambda p: (len(p.stem), p.stem)):
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append({**PLAIN, **json.loads(line)})
            except ValueError:
                continue  # the last line of a run that is not over
        if path.stem in UNSETTLED:
            rows = [row for row in rows if row["setting"] in LONG]
        out[path.stem] = rows
    return out


def route(run: str) -> str:
    return run.rsplit("-", 1)[0]


def case(row: Row) -> Case:
    return tuple(row.get(key) for key in CASE)


def verdict(row: Row) -> Optional[str]:
    """`served`, or how it was turned away. None if there was no answer to judge."""
    outcome = row["outcome"]
    return None if outcome in ("silent", "error", "limited") else outcome


def gather(
    runs: Dict[str, List[Row]], keep: Callable[[str, Row], bool]
) -> Dict[Tuple[str, str], Dict[Case, List[str]]]:
    """All verdicts by (setting, route) and case."""
    out: Dict[Tuple[str, str], Dict[Case, List[str]]] = collections.defaultdict(
        lambda: collections.defaultdict(list)
    )
    for run, rows in runs.items():
        for row in rows:
            seen = verdict(row)
            if seen and row["block"] not in NOT_CASES and keep(run, row):
                out[row["setting"], route(run)][case(row)].append(seen)
    return out


def turned(answers: Iterable[str]) -> str:
    kinds = set(answers)
    return "served" if kinds == {"served"} else "mixed" if "served" in kinds else "refused"


def runs_held(runs: Dict[str, List[Row]]) -> None:
    for run, rows in runs.items():
        settings = dict.fromkeys(row["setting"] for row in rows)
        cases = {(row["setting"], case(row)) for row in rows if row["block"] not in NOT_CASES}
        silent = sum(row["outcome"] == "silent" for row in rows)
        print(f"{run:14}{len(rows):7} requests{len(cases):7} cases{silent:5} without an answer")
        print(f"{'':14}{', '.join(settings)}")


def steady(runs: Dict[str, List[Row]]) -> None:
    for run, rows in runs.items():
        cells = gather({run: rows}, lambda _run, _row: True)
        asked = mixed = 0
        for (setting, _), cases in cells.items():
            again = {k: v for k, v in cases.items() if len(v) > 1}
            odd = [k for k, v in again.items() if turned(v) == "mixed"]
            asked, mixed = asked + len(again), mixed + len(odd)
            for k in odd[:6]:
                print(
                    f"  {run} {setting}: {str(k[0])[:60]} {k[1]} {dict(collections.Counter(cases[k]))}"
                )
        print(f"{run}: {asked} cases asked more than once, {mixed} with different answers")
    print("between runs over the same route:")
    names = list(runs)
    for i, one in enumerate(names):
        for two in names[i + 1 :]:
            if route(one) == route(two):
                a, b = (gather({x: runs[x]}, lambda _run, _row: True) for x in (one, two))
                pairs = [(s, k) for s in a if s in b for k in a[s] if k in b[s]]
                odd = [(s, k) for s, k in pairs if turned(a[s][k]) != turned(b[s][k])]
                print(
                    f"  {one} and {two}: {len(pairs)} cases in both, {len(odd)} answered differently"
                )
                for (setting, _), k in odd[:8]:
                    print(f"    {setting}: {str(k[0])[:60]} {k[1]} {k[4]}")


def settings(runs: Dict[str, List[Row]]) -> None:
    counts: Dict[Tuple[str, str], Dict[str, collections.Counter]] = collections.defaultdict(dict)
    for run, rows in runs.items():
        for row in rows:
            if row["block"] in NOT_CASES or not verdict(row):
                continue
            cell = counts[row["setting"], row["block"]].setdefault(
                route(run), collections.Counter()
            )
            cell[row["outcome"]] += 1
    for (setting, block), by_route in counts.items():
        shown = "; ".join(f"{where} {dict(c)}" for where, c in by_route.items())
        print(f"{setting:24}{block:12}{shown}")
    print("\nthe same case over two routes, answered differently:")
    cells = gather(runs, lambda _run, _row: True)
    for setting in dict.fromkeys(s for s, _ in cells):
        ways = [where for s, where in cells if s == setting]
        for i, one in enumerate(ways):
            for two in ways[i + 1 :]:
                a, b = cells[setting, one], cells[setting, two]
                both = [k for k in a if k in b]
                odd = [k for k in both if turned(a[k]) != turned(b[k])]
                print(f"  {setting}: {one} and {two}, {len(odd)} of {len(both)} cases")


def connections(runs: Dict[str, List[Row]]) -> None:
    cells = gather(runs, lambda _run, row: row["block"] in ("links", "profiles", "versions"))
    for (setting, where), cases in cells.items():
        by_link: Dict[str, Dict[str, set]] = collections.defaultdict(
            lambda: collections.defaultdict(set)
        )
        for k, v in cases.items():
            by_link[k[1]][turned(v)].add((k[0], k[2]))
        all_served = [x for x, got in by_link.items() if set(got) == {"served"}]
        all_refused = [x for x, got in by_link.items() if set(got) == {"refused"}]
        print(f"\n{setting}, {where}: {len(by_link)} connections")
        print("  served whatever the name:   ", ", ".join(sorted(all_served)) or "none")
        print("  refused whatever the name:  ", ", ".join(sorted(all_refused)) or "none")
        for link in sorted(set(by_link) - set(all_served) - set(all_refused)):
            got = by_link[link]
            shown = [f"{str(n)[-24:]} ({h})" for n, h in sorted(got["refused"], key=str)]
            print(f"  {link:16} {len(got['served'])} served, refused: {'; '.join(shown)[:170]}")


def verdicts_by_name(runs: Dict[str, List[Row]], setting: str, where: str) -> Dict[str, str]:
    """Name to verdict, for plain requests of the front page on Python's connection."""

    def plain(run: str, row: Row) -> bool:
        same = all(row[key] == value for key, value in PLAIN.items()) and "change" not in row
        return row["setting"] == setting and route(run) == where and same

    cells = gather(runs, plain).get((setting, where), {})
    return {k[0]: turned(v) for k, v in cells.items() if k[0] is not None}


class Cut(NamedTuple):
    whole: str
    text: str  # the shortest text that is refused, empty if the whole name is served
    free: List[str]  # the forms of the whole name that are served
    gaps: bool  # a longer start of the name was served again


def cuts(runs: Dict[str, List[Row]]) -> Dict[Tuple[str, str], List[Cut]]:
    """What is left of each name when it is cut from both ends as far as it stays refused."""
    names: Dict[Tuple[str, str], Dict[str, None]] = collections.defaultdict(dict)
    for run, rows in runs.items():
        for row in rows:
            if row["block"] == "parts":
                names[row["setting"], route(run)][row["whole"]] = None
    out = {}
    for (setting, where), wholes in names.items():
        known = verdicts_by_name(runs, setting, where)
        out[setting, where] = [cut(whole, known) for whole in sorted(wholes, key=str.lower)]
    return out


def cut(whole: str, known: Dict[str, str]) -> Cut:
    if known.get(whole) != "refused":
        return Cut(whole, "", [], False)
    sizes = range(1, len(whole) + 1)
    fits = [n for n in sizes if known.get(whole[:n].strip()) == "refused"]
    ends = [n for n in sizes if known.get(whole[-n:].strip()) == "refused"]
    start, end = len(whole) - ends[0], fits[0]
    text = whole[start:end] if start < end else f"{whole[:end]} | {whole[start:]}"
    forms = {
        "lower": whole.lower(),
        "upper": whole.upper(),
        "swapped": whole.swapcase(),
        "first of two": f"{whole} my-app/1.0",
        "last of two": f"my-app/1.0 {whole}",
        "in brackets": f"my-app/1.0 ({whole})",
        "in a word": f"x{whole}x",
    }
    free = [way for way, name in forms.items() if known.get(name) == "served"]
    return Cut(whole, text, free, len(fits) != len(whole) - fits[0] + 1)


def parts(runs: Dict[str, List[Row]]) -> None:
    for (setting, where), found in cuts(runs).items():
        print(f"\n{setting}, {where}: the shortest text that is refused")
        for whole, text, free, gaps in found:
            shown = f"{text[:44]!r:48}" if text else "served"
            shown += f"served: {', '.join(free)}" if free else ""
            print(f"  {whole[:44]:46}{shown}{'  (with gaps)' if gaps else ''}")


def files(runs: Dict[str, List[Row]]) -> None:
    cells = gather(runs, lambda _run, row: row["block"] in ("files", "requests"))
    for (setting, where), cases in cells.items():
        by_name: Dict[Any, Dict[str, List[str]]] = collections.defaultdict(
            lambda: collections.defaultdict(list)
        )
        for k, v in cases.items():
            shown = k[4] or "/"
            shown = shown if (k[3], k[5]) == ("GET", "https") else f"{k[3]} {k[5]} {shown}"
            by_name[k[0]][turned(v)].append(shown)
        for name, got in by_name.items():
            if set(got) != {"served"}:
                print(f"\n{setting}, {where}, {name}: {len(got['refused'])} refused")
                print("  served:", " ".join(sorted(got["served"])) or "none")


def headers(runs: Dict[str, List[Row]]) -> None:
    cells = gather(runs, lambda _run, _row: True)
    for (setting, where), cases in cells.items():
        odd, asked = [], 0
        for k, v in cases.items():
            if k[6] is None:
                continue
            base = cases.get((*k[:6], None))
            asked += 1
            if base and turned(base) != turned(v):
                odd.append(f"{k[6]} ({str(k[0])[-22:]}: {turned(base)} to {turned(v)})")
        if asked:
            print(
                f"{setting}, {where}: {asked} header changes, {len(odd)} mattered",
                *odd,
                sep="\n    ",
            )


def one_change(runs: Dict[str, List[Row]]) -> Dict[str, Dict[str, Tuple[int, int]]]:
    """Of the requests a setting refused, how many were served with one thing changed.

    Each pair is two recorded cases from the data centre address that differ in that one thing. For
    `another address` the second case is the same one from home or through Tor. Cases with mixed
    answers are left out.
    """
    cells = {
        key: {k: turned(v) for k, v in cases.items() if turned(v) != "mixed"}
        for key, cases in gather(runs, lambda _run, _row: True).items()
    }
    out: Dict[str, Dict[str, Tuple[int, int]]] = {}
    for setting in dict.fromkeys(s for s, _ in cells):
        here = cells.get((setting, "datacentre"), {})
        got: Dict[str, List[bool]] = collections.defaultdict(list)

        def note(change: str, there: Dict[Case, str], other: Case) -> None:
            if other in there:
                got[change].append(there[other] == "served")

        for k in (k for k, seen in here.items() if seen == "refused"):
            name, link, heads, method, path, scheme, changed = k
            listed = here.get((name, *PLAIN.values(), None)) == "refused"
            if (method, scheme) == ("GET", "https"):
                if name != own_cases.HONEST:
                    note("a name of its own", here, (own_cases.HONEST, *k[1:]))
                if name != own_cases.CHROME:
                    note("the name of Chrome", here, (own_cases.CHROME, *k[1:]))
                # A profile brings its own name along, so two things would change.
                if link != "chrome154" and name not in (None, "its own"):
                    kind = "a listed name" if listed else "an unlisted name"
                    note(f"the connection of Chrome, {kind}", here, (name, "chrome154", *k[2:]))
            for where in ("home", "tor"):
                note("another address", cells.get((setting, where), {}), k)
            if changed is None and path == "":
                for other in (o for o in here if o[6] and o[:6] == k[:6]):
                    unusual = "invented" in other[6] or "empty" in other[6]
                    note("a made-up header" if unusual else "another header", here, other)
                for other in (o for o in here if o[4].startswith("file.") and o[:4] == k[:4]):
                    note("the path of a file", here, other)
        if got:
            out[setting] = {change: (sum(v), len(v)) for change, v in got.items()}
    return out


def changes(runs: Dict[str, List[Row]]) -> None:
    for setting, got in one_change(runs).items():
        print(f"\n{setting}: served after one change")
        for change, (served, asked) in sorted(got.items()):
            print(f"  {change:44}{served:5} of {asked}")


def learning(runs: Dict[str, List[Row]]) -> None:
    """Refusals of an invented name before and after its set of headers was used for a lesson."""
    got: Dict[Tuple[str, ...], Dict[str, List[bool]]] = collections.defaultdict(
        lambda: collections.defaultdict(list)
    )
    for run, rows in runs.items():
        for row in rows:
            if row["block"] == "learning" and verdict(row):
                extra = "a made-up header" if row["extra"].startswith("X-") else row["extra"]
                way = f"{extra}, taught by {row['way']}"
                key = (run, row["setting"], row.get("through", "direct"), row["link"], way)
                late = "" if row["part"] != "after" else f" {row['after'] // 60:3} min"
                got[key][row["part"] + late].append(verdict(row) != "served")
    for key, parts_of in got.items():
        shown = (f"{part} {sum(v)}/{len(v)}" for part, v in parts_of.items())
        print("  " + " | ".join(key), *shown, sep="\n      ")


def header_sets(runs: Dict[str, List[Row]]) -> None:
    """How many requests were turned away, by setting, route, name and set of headers."""
    links = ("requests", "go", "urllib", "curl.exe", "chrome154")
    got: Dict[Tuple[str, ...], Dict[str, List[bool]]] = collections.defaultdict(
        lambda: collections.defaultdict(list)
    )
    for run, rows in runs.items():
        for row in rows:
            if row["block"] in ("header sets", "header forms") and verdict(row):
                label = row.get("change") or f"{row['heads']} headers"
                key = (row["setting"], route(run), row["name"][-22:], label)
                got[key][row["link"]].append(verdict(row) != "served")
    last = None
    for (setting, where, name, label), by_link in sorted(got.items()):
        if last != (setting, where, name):
            print(f"\n{setting}, {where}, {name}: turned away over {', '.join(links)}")
            last = (setting, where, name)
        cells = (f"{sum(by_link[x])} of {len(by_link[x])}" for x in links)
        print(f"  {label:22}", *(f"{cell:>10}" for cell in cells))


def mixing(runs: Dict[str, List[Row]]) -> None:
    got: Dict[Tuple[str, ...], collections.Counter] = collections.defaultdict(collections.Counter)
    for run, rows in runs.items():
        for row in rows:
            if row["block"] == "mixing" and verdict(row):
                key = (row["setting"], route(run), row["series"], row["name"])
                got[key][turned([row["outcome"]])] += 1
    for (setting, where, series, name), counts in got.items():
        print(f"  {setting}, {where:11}{series:27}{name:24}", dict(counts))


def old_list(runs: Dict[str, List[Row]]) -> None:
    rows = [(run, row) for run, all_rows in runs.items() for row in all_rows]
    listed = [(run, row) for run, row in rows if row["block"] == "old list" and verdict(row)]
    for setting in (CHECK, FIGHT, "nothing"):
        for where in dict.fromkeys(route(run) for run, _ in listed):
            table: Dict[Tuple[str, str], collections.Counter] = collections.defaultdict(
                collections.Counter
            )
            words: Dict[str, Dict[str, str]] = collections.defaultdict(dict)
            for run, row in listed:
                if row["setting"] == setting and route(run) == where:
                    table[row["where"], row["form"]][turned([row["outcome"]])] += 1
                    words[row["word"]][row["form"]] = turned([row["outcome"]])
            if not table:
                continue
            print(f"\n{setting}, {where}")
            for (kind, form), got in sorted(table.items()):
                print(
                    f"  looked for {kind:9}{form:16}{got['refused']:4} refused{got['served']:4} served"
                )
            if setting == CHECK:
                never = [w for w, got in words.items() if "refused" not in got.values()]
                print("  on the list and never refused:", never)


def versions(runs: Dict[str, List[Row]]) -> None:
    """Each version of the list as a prediction for every name that was sent."""
    if own_cases.missing():
        print("the lists are not here: `own_matrix.py lists` downloads them")
        return
    known: Dict[str, str] = {}
    for where in dict.fromkeys(route(run) for run in runs):
        known.update(verdicts_by_name(runs, CHECK, where))
    refused = {name for name, seen in known.items() if seen == "refused"}
    print(f"{len(known)} names, {len(refused)} refused")
    best: Tuple[int, str, set] = (len(known) + 1, "", set())
    last = None
    for version, old in own_cases.history().items():
        said = {name for name in known if old.refuses(name)}
        if said != last:
            print(
                f"  from {version:7}{len(said & refused):5} refused as predicted,"
                f"{len(said - refused):4} predicted but served,{len(refused - said):4} not predicted"
            )
        if len(said ^ refused) < best[0]:
            best = (len(said ^ refused), version, said)
        last = said
    old = own_cases.history()[best[1]]
    print(f"closest: {best[1]}")
    print("  not predicted:", sorted(refused - best[2]))
    for where, words, fits in (
        ("start", old.start, lambda name, word: name.startswith(word)),
        ("anywhere", old.anywhere, lambda name, word: word in name),
    ):
        free = [w for w in words if not any(fits(name, w) for name in refused)]
        print(f"  looked for {where}: {len(words) - len(free)} still refused, never:", free)
    free_patterns = [x.pattern for x in old.patterns if not any(x.search(n) for n in refused)]
    print("  patterns never seen to refuse:", free_patterns)


def catalogue(runs: Dict[str, List[Row]]) -> None:
    rows = [(run, row) for run, all_rows in runs.items() for row in all_rows]
    got: Dict[Tuple[str, str], Dict[str, str]] = collections.defaultdict(dict)
    for run, row in rows:
        if row["block"] == "catalogue" and verdict(row):
            got[row["setting"], route(run)][row["name"]] = turned([row["outcome"]])
    for (setting, where), names in got.items():
        refused = sorted(name for name, seen in names.items() if seen == "refused")
        print(f"{setting}, {where}: {len(refused)} of {len(names)} names refused")
    keys = list(got)
    print("\nrefused by both, of the refused by each:")
    for i, one in enumerate(keys):
        for two in keys[i + 1 :]:
            a = {n for n, seen in got[one].items() if seen == "refused"}
            b = {n for n, seen in got[two].items() if seen == "refused"}
            if a and b:
                print(f"  {' / '.join(one)} {len(a)}, {' / '.join(two)} {len(b)}: {len(a & b)}")


def listing(runs: Dict[str, List[Row]], setting: str) -> None:
    for where in dict.fromkeys(route(run) for run in runs):
        known = verdicts_by_name(runs, setting, where)
        bad = sorted(name for name, seen in known.items() if seen != "served")
        print(f"\n{setting}, {where}: {len(bad)} of {len(known)} names", *bad, sep="\n  ")


SECTIONS: Dict[str, Callable[[Dict[str, List[Row]]], None]] = {
    "runs": runs_held,
    "steady": steady,
    "settings": settings,
    "connections": connections,
    "parts": parts,
    "files": files,
    "headers": headers,
    "changes": changes,
    "header sets": header_sets,
    "learning": learning,
    "mixing": mixing,
    "old list": old_list,
    "versions": versions,
    "catalogue": catalogue,
}


def main() -> None:
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "list":
        listing(load(), args[1])
    elif not args or args[0] in SECTIONS:
        runs = load()
        for name in args or SECTIONS:
            print(f"\n=== {name}")
            SECTIONS[name](runs)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
