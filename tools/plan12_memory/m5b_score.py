"""Plan 12.21 probe: the registered sample and scoring rules, as code. `reports/plan12-memory-m5b/scoring-rules.md` states them in words.

Pure functions over the oracles' output, an independent list of code tokens, the resolver's sites and the two tools' rendered replies.
"""

from __future__ import annotations

import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final, NamedTuple

from tools.plan12_memory.m5b_tokens import Token

SEED: Final = 1221
SAMPLE: Final = 200
QUERIES: Final = 40
AUDIT_AGREEMENTS: Final = 20
AUDIT_DISAGREEMENTS: Final = 30
BASES: Final = ("import", "lexical", "own-class", "declared-type")
BASIS_PRECISION: Final = 0.98
BASIS_SITES: Final = 100
USE_RECALL: Final = 0.60
SEARCH_PRECISION: Final = 0.80
SEARCH_RECALL: Final = 0.60
REFS_PRECISION: Final = 0.98
REFS_RECALL: Final = 0.60
BENEFIT: Final = 0.20
UNSCORED: Final = 0.10
LATENCY_SECONDS: Final = 5.0
LATENCY_SHARE: Final = 0.90

IMPORT_FORMS: Final = frozenset({"import", "import-alias"})

Place = tuple[str, int, int]
Line = tuple[str, int]


class Site(NamedTuple):
    """One occurrence REFS reports. `column` is 0-based and never rendered; `lost_to` is the unread supertype that made it ambiguous."""

    path: str
    line: int
    column: int
    status: str
    basis: str
    detail: str = ""
    statement: bool = False  # an import statement's own name
    lost_to: str = ""


def draw(frame: Iterable[str], size: int, label: str, seed: int = SEED) -> list[str]:
    """A uniform sample without replacement that depends on the frame's members, not on their order."""
    return random.Random(f"{seed}:{label}").sample(sorted(frame), size)


def nearest_rank(values: Sequence[float], share: float) -> float:
    return sorted(values)[math.ceil(share * len(values)) - 1]


class Truth:
    """What an oracle settled, joined to every code token of the corpus."""

    def __init__(
        self,
        declarations: Mapping[str, Mapping[str, Any]],
        bindings: Mapping[str, Sequence[Sequence[Any]]],
        tokens: Mapping[str, Sequence[Token]],
    ) -> None:
        self.declarations = declarations
        self.places: dict[Place, tuple[frozenset[str], str]] = {}
        self.uses: dict[str, list[Place]] = defaultdict(list)
        self.imports: dict[str, list[Place]] = defaultdict(list)
        self.definitions: dict[str, set[Place]] = defaultdict(set)
        self.stray: list[Place] = []  # an oracle row on no token: a join defect, reported
        self.named: dict[str, list[Place]] = defaultdict(list)
        self.on_line: dict[tuple[str, int, str], list[Place]] = defaultdict(list)
        self.bound_on: dict[Line, set[str]] = defaultdict(set)
        written = set()
        for path, items in tokens.items():
            for token in items:
                place = (path, token.line, token.column)
                written.add(place)
                self.named[token.text].append(place)
                self.on_line[path, token.line, token.text].append(place)
        for path, rows in bindings.items():
            for line, column, targets, form in rows:
                place = (path, line, column)
                if place not in written:
                    self.stray.append(place)
                    continue
                self.places[place] = (frozenset(targets), form)
                for target in targets:
                    if target not in declarations:
                        continue
                    if form == "definition":
                        self.definitions[target].add(place)
                        continue
                    (self.imports if form in IMPORT_FORMS else self.uses)[target].append(place)
                    self.bound_on[path, line].add(target)

    def frame(self) -> list[str]:
        """Functions, classes and methods with a bound use other than an import."""
        return sorted(target for target in self.declarations if self.uses.get(target))

    def unscored(self, targets: Iterable[str]) -> dict[str, Any]:
        """Over each distinct code occurrence of the targets' names, their own definitions apart."""
        chosen = set(targets)
        own = {place for target in chosen for place in self.definitions.get(target, ())}
        names = {str(self.declarations[target]["name"]) for target in chosen}
        occurrences = {place for name in names for place in self.named.get(name, ())} - own
        missing = sorted(occurrences - self.places.keys())
        return {
            "occurrences": len(occurrences),
            "unscored": len(missing),
            "rate": len(missing) / len(occurrences) if occurrences else 0.0,
            "sites": missing,
        }

    def verdict(self, target: str, path: str, line: int, *, claimed: bool) -> str:
        """`hit`, `false`, `unscored` or `excluded` for a rendered line. REFS claims a binding, so nothing excuses a line it cites."""
        if target in self.bound_on.get((path, line), ()):
            return "hit"
        tokens = self.on_line.get((path, line, str(self.declarations[target]["name"])), [])
        if any(place not in self.places for place in tokens):
            return "unscored"
        if claimed:
            return "false"
        if not tokens or any(place in self.definitions.get(target, ()) for place in tokens):
            return "excluded"
        return "false"


_SEARCH_ROW = re.compile(r"(?P<path>.+?):(?P<line>[0-9]+): ")
_REFS_ROW = re.compile(r"(?P<path>.+):(?P<line>[0-9]+) (?P<status>resolved|ambiguous|unresolved) (?P<basis>[a-z-]+)(?:;|$)")


def search_lines(reply: str) -> list[Line]:
    return [(found["path"], int(found["line"])) for row in reply.splitlines()[1:] if (found := _SEARCH_ROW.match(row))]


def refs_lines(reply: str) -> list[Line]:
    """The lines a REFS reply cites as resolved."""
    rows = (_REFS_ROW.match(row) for row in reply.splitlines())
    return [(found["path"], int(found["line"])) for found in rows if found and found["status"] == "resolved"]


def rendered(truth: Truth, target: str, lines: Iterable[Line], *, claimed: bool) -> dict[str, Any]:
    shown = set(lines)
    counts = Counter(truth.verdict(target, path, line, claimed=claimed) for path, line in shown)
    wanted = {(path, line) for path, line, _column in truth.uses.get(target, ())}
    scored = counts["hit"] + counts["false"]
    return {
        **{name: counts[name] for name in ("hit", "false", "unscored", "excluded")},
        "precision": counts["hit"] / scored if scored else None,
        "recall": len(shown & wanted) / len(wanted) if wanted else None,
    }


def search_fails(row: Mapping[str, Any]) -> bool:
    return (row["precision"] is not None and row["precision"] < SEARCH_PRECISION) or row["recall"] < SEARCH_RECALL


def refs_serves(row: Mapping[str, Any]) -> bool:
    return row["precision"] is not None and row["precision"] >= REFS_PRECISION and row["recall"] >= REFS_RECALL


def site_outcome(truth: Truth, target: str, site: Site) -> str:
    """Whether the oracle agrees, at the exact occurrence, that a site is a use of the target."""
    found = truth.places.get((site.path, site.line, site.column))
    if found is None:
        return "unscored"
    return "right" if target in found[0] and found[1] != "definition" else "wrong"


def basis_precision(truth: Truth, answers: Mapping[str, Sequence[Site]]) -> dict[str, dict[str, Any]]:
    """Gate (a), on sites other than import statements."""
    counts: dict[str, Counter[str]] = {basis: Counter() for basis in BASES}
    statements: Counter[str] = Counter()
    for target, sites in answers.items():
        for site in sites:
            if site.status == "resolved":
                (statements if site.statement else counts[site.basis])[site_outcome(truth, target, site)] += 1
    report = {}
    for basis, count in counts.items():
        scored = count["right"] + count["wrong"]
        precision = count["right"] / scored if scored else None
        passed = scored >= BASIS_SITES and precision is not None and precision >= BASIS_PRECISION
        report[basis] = {
            "right": count["right"],
            "wrong": count["wrong"],
            "unscored": count["unscored"],
            "precision": precision,
            "passed": passed,
        }
    report["import-statements"] = {name: statements[name] for name in ("right", "wrong", "unscored")}
    return report


def masked_bases(report: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
    return frozenset(basis for basis in BASES if not report[basis]["passed"])


def use_kind(truth: Truth, target: str, place: Place) -> str:
    form = truth.places[place][1]
    if truth.declarations[target]["kind"] == "class":
        return "type"
    return {"static": "static call", "own-class": "own-class", "receiver": "typed receiver"}.get(form, "other")


def use_recall(truth: Truth, answers: Mapping[str, Sequence[Site]], masked: frozenset[str]) -> dict[str, Any]:
    """Gate (b): by occurrence, before any byte limit. Uses REFS never saw stay in the denominator."""
    found: dict[str, Counter[str]] = defaultdict(Counter)
    for target, sites in answers.items():
        status = {
            (site.path, site.line, site.column): "ambiguous" if site.status == "resolved" and site.basis in masked else site.status
            for site in sites
        }
        for place in truth.uses[target]:
            kind, outcome = use_kind(truth, target, place), status.get(place, "not reported")
            found[kind][outcome] += 1
            found["all"][outcome] += 1
    report = {
        kind: {**dict(sorted(count.items())), "uses": count.total(), "recall": count["resolved"] / count.total()}
        for kind, count in found.items()
    }
    return {**report, "passed": report["all"]["recall"] >= USE_RECALL}


def benefit(rows: Mapping[str, Mapping[str, Mapping[str, Any]]]) -> dict[str, Any]:
    """Gate (c). `rows` maps a target to its `search`, `search-uncapped` and `refs` scores."""
    capped = [target for target, row in rows.items() if search_fails(row["search"]) and refs_serves(row["refs"])]
    both = [target for target in capped if search_fails(rows[target]["search-uncapped"])]
    return {
        "targets": len(rows),
        "search_fails": sum(search_fails(row["search"]) for row in rows.values()),
        "search_uncapped_fails": sum(search_fails(row["search-uncapped"]) for row in rows.values()),
        "refs_serves": sum(refs_serves(row["refs"]) for row in rows.values()),
        "gained_against_capped_search": len(capped),
        "gained": len(both),
        "share": len(both) / len(rows),
        "passed": len(both) >= BENEFIT * len(rows),
    }


def latency(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Gate (d). A run stopped by any limit, or that did not finish, is a miss."""
    met = [run for run in runs if run["complete"] and run["scan_seconds"] <= LATENCY_SECONDS]
    times = [run["scan_seconds"] for run in runs]
    return {
        "runs": len(runs),
        "met": len(met),
        "share": len(met) / len(runs),
        "p95": nearest_rank(times, 0.95),
        "passed": len(met) >= LATENCY_SHARE * len(runs),
    }


def language_state(*, frame: int, unscored: float, gates: Mapping[str, bool]) -> str:
    if frame < SAMPLE or unscored > UNSCORED:
        return "INCONCLUSIVE"
    return "PASS" if all(gates.values()) else "MISS"


def verdict(languages: Mapping[str, str], *, latency_passed: bool | None, controls_passed: bool, audited: bool) -> str:
    """A missing or invalid arm comes first: a miss counts only when everything it rests on is valid."""
    if (
        set(languages) != {"python", "java"}
        or "INCONCLUSIVE" in languages.values()
        or latency_passed is None
        or not controls_passed
        or not audited
    ):
        return "INCONCLUSIVE"
    return "CLEAR GAIN" if latency_passed and set(languages.values()) == {"PASS"} else "NO CLEAR GAIN"
