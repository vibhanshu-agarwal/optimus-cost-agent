"""Plan 12.22 Tasks 3 and 4: the search changes on the real session and packer, their scoring, the pass marks and the answer keys."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from context_engine.code_index import parse_file
from context_engine.index_worker import StorageRefusedError, StorageUnavailableError
from context_engine.retrieval import Hit, Ranked, Retriever, read_catalogue
from optimus.context import memory_session
from optimus.context.context_budget import BudgetPolicy
from optimus.context.memory_session import MemorySession
from optimus.context.project_registry import ProjectRegistration
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from tools.doc_paths import doc_path
from tools.plan12_memory import m1_scale, m7_evaluate, m7_search
from tools.plan12_memory.m7_evaluate import Case, Pair, Seen, check_keys, choose, judge, load_cases, lookup_counts, seen
from tools.plan12_memory.m7_search import Augmented, Lane, Prepared, Profile, Setup, Shown, prepare

EPOCH = 7
FILES = {
    "src/shop/__init__.py": "",
    "src/shop/cart.py": (
        "from shop.pricing import discount\nfrom shop.audit import record\n\n\ndef checkout_total(prices):\n"
        "    return sum(prices) - discount(prices)\n\n\ndef save_cart(cart):\n    record(cart)\n\n\ndef empty_cart():\n    return []\n"
    ),
    "src/shop/pricing.py": 'def discount(prices):\n    """What members save."""\n    return sum(prices) / 10\n\n\ndef list_price(name):\n    return name\n',
    "src/shop/audit.py": "def record(line):\n    print(line)\n",
    "src/shop/report.py": "from shop.cart import checkout_total\n\n\ndef monthly_total(carts):\n    return checkout_total(carts)\n",
    "docs/shop.md": "# Totals\n\nHow a total is worked out.\n",
}


class Index:
    """The index route's answers over real records. `finds` says which symbols each ranked channel returns, in order."""

    def __init__(self, root: Path, finds: Mapping[str, list[str]], *, complete: bool = True) -> None:
        self.root, self.finds, self.complete = root, finds, complete
        self.records = [
            record.wire()
            for path in sorted(FilePolicy(root).names()[0])
            if (data := (root / path).read_bytes())
            for record in parse_file(path, data).records
        ]
        self.calls: list[dict[str, Any]] = []
        self.before: Callable[[dict[str, Any]], None] = lambda fields: None

    def call(self, op: str, **fields: Any) -> dict[str, Any]:
        if op == "coverage":
            total = len({record["path"] for record in self.records})
            coverage = {"complete": self.complete, "files_indexed": total, "files_total": total, "unsupported": 0}
            return {"current": {"epoch": EPOCH, "revision": "r" * 64, "coverage": coverage}}
        if op == "catalogue":
            return {"files": [record for record in self.records if record["kind"] == "file"], "cursor": None}
        assert (op, fields["epoch"]) == ("query", EPOCH)
        self.calls.append(fields)
        self.before(fields)
        kinds = fields.get("kinds")
        rows = [record for record in self.records if kinds is None or record["kind"] in kinds]
        if fields["mode"] == "path":
            return {"records": [record for record in rows if record["path_id"] == fields["path_id"]][: fields["k"]]}
        if fields["mode"] == "symbol":
            return {"records": [record for record in rows if record.get("symbol") == fields["symbol"]]}
        named = {record.get("symbol"): record for record in rows if record.get("symbol")}
        return {"records": [named[symbol] for symbol in self.finds.get(fields["mode"], ())]}

    @property
    def lookups(self) -> list[dict[str, Any]]:
        return [fields for fields in self.calls if fields["mode"] == "path" and fields.get("kinds") == ["symbol"]]


@pytest.fixture(autouse=True)
def no_wait_for_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shipped turn gives a running worker two seconds to index a changed file; these sessions have none."""
    monkeypatch.setattr(memory_session, "_RECONCILE_WAIT_SECONDS", 0.0)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for path, text in FILES.items():
        (tmp_path / "w" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "w" / path).write_text(text, encoding="utf-8", newline="\n")
    return tmp_path / "w"


@pytest.fixture
def lane() -> Iterator[Lane]:
    with Lane() as lane:
        yield lane


def _search(index: Index, setup: Setup, lane: Lane, **changes: Any) -> Augmented:
    policy = FilePolicy(index.root)
    settings: dict[str, Any] = {
        "lane": lane,
        "read": lambda path: policy.read(path, purpose=FilePurpose.AUTOMATIC)[1],
        "catalogue": lambda epoch, complete: read_catalogue(index, epoch),
        **changes,
    }
    return Augmented(Retriever(index, None, catalogue=settings["catalogue"]), index, setup, **settings)


TASK = "why is the total discount wrong for a cart"


def _symbols(retrieval: Any) -> list[str | None]:
    return [item.hit.symbol for item in retrieval.ranked]


# --- grouping by file ---------------------------------------------------------------------------------------------------


def test_the_shipped_setup_changes_nothing_and_asks_for_nothing(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["save_cart", "record"]})
    assert _search(index, Setup(), lane).retrieve(TASK) == Retriever(index, None).retrieve(TASK)
    assert index.lookups == []


def test_grouping_adds_each_files_best_new_symbols_at_the_pinned_epoch(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["save_cart", "record", "list_price"]})
    search = _search(index, Setup(files=2, per_file=1), lane)
    found = search.retrieve(TASK)
    assert found.channels["files"] == "1 results"  # audit.py's only symbol was found already
    assert _symbols(found) == ["save_cart", "record", "checkout_total", "list_price"]  # the first two hold the quota places
    assert found.ranked[2].ranks == {"files": 1}
    assert {item.hit.id for item in search.base.ranked} <= {item.hit.id for item in found.ranked}
    assert [(row["epoch"], row["k"]) for row in index.lookups] == [(EPOCH, 100), (EPOCH, 100)]


def test_a_file_past_the_window_is_not_looked_up(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_search, "FUSED_DEPTH", 1)
    index = Index(root, {"lexical": ["save_cart", "record"]})
    _search(index, Setup(files=2, per_file=1), lane).retrieve(TASK)
    assert len(index.lookups) == 1


def test_quota_picks_and_named_symbols_stay_in_front_in_their_shipped_order(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["empty_cart", "record", "list_price"]})
    setup = Setup(files=3, per_file=3)
    search = _search(index, setup, lane)
    found = search.retrieve(TASK)
    assert found.protected == search.base.protected != ()
    assert [item.hit.id for item in found.ranked[:2]] == list(found.protected)
    named = _search(index, setup, lane).retrieve(TASK, named_symbols=("list_price", "record"))
    assert _symbols(named)[:2] == ["list_price", "record"]


def test_a_symbol_already_found_leaves_its_place_to_the_next_one(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["checkout_total", "record"]})
    found = _search(index, Setup(files=1, per_file=1), lane).retrieve(TASK)
    assert {item.hit.symbol: item.ranks for item in found.ranked} == {
        "checkout_total": {"lexical": 1},
        "record": {"lexical": 2},
        "save_cart": {"files": 1},
    }


# --- following links ----------------------------------------------------------------------------------------------------


def test_links_add_symbols_from_imported_and_importing_files_ranked_by_the_task(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["checkout_total"]})
    found = _search(index, Setup(links=2), lane).retrieve("why is the monthly report wrong when pricing has a discount")
    assert found.channels["links"] == "2 results"
    assert {item.hit.symbol for item in found.ranked if "links" in item.ranks} == {"discount", "monthly_total"}
    assert found.ranked[0].hit.symbol == "checkout_total"
    assert max(item.score for item in found.ranked if "links" in item.ranks) == pytest.approx(0.5 / 61)


def test_a_link_needs_both_files_as_they_were_indexed_and_still_admitted(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["checkout_total"]})
    (root / "src/shop/pricing.py").write_text("def discount(prices):\n    return 0\n", encoding="utf-8")
    (root / ".gitignore").write_text("src/shop/audit.py\n", encoding="utf-8")
    search = _search(index, Setup(links=4), lane)
    assert {item.hit.path for item in search.retrieve("total discount record").ranked if "links" in item.ranks} == {"src/shop/report.py"}
    (root / "src/shop/cart.py").write_text("changed = 1\n", encoding="utf-8")
    index.calls.clear()
    assert _search(index, Setup(links=4), lane).retrieve("total discount record").channels["links"] == "0 results"
    assert index.lookups == []


def test_links_are_not_followed_on_an_incomplete_index(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["checkout_total"]}, complete=False)
    found = _search(index, Setup(links=2), lane).retrieve(TASK)
    assert found.channels["links"] == "0 results, stopped: the index is not complete"
    waiting = Index(root, {"lexical": ["checkout_total"]})
    found = _search(waiting, Setup(links=2), lane, catalogue=lambda epoch, complete: None).retrieve(TASK)
    assert found.channels["links"] == "0 results, stopped: the catalogue is not ready"


# --- the turn's shared allowance ----------------------------------------------------------------------------------------


def test_lookups_are_shared_with_links_reserved_and_answers_are_reused(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_search, "LOOKUPS", 3)
    index = Index(root, {"lexical": ["save_cart", "record", "list_price"]})
    search = _search(index, Setup(files=3, per_file=1, links=1), lane)
    first = search.retrieve(TASK)
    assert len(index.lookups) == 3 and first.channels["links"].endswith("results")
    assert search.retrieve(TASK) == first  # the packer may ask again after a repair, and it is still the same turn
    assert len(index.lookups) == 3


def test_a_slow_reply_is_dropped_and_what_was_finished_is_kept(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_search, "WAIT_SECONDS", 0.2)
    index = Index(root, {"lexical": ["save_cart", "record", "discount"]})
    release = threading.Event()

    def stall(fields: dict[str, Any]) -> None:
        if len(index.lookups) == 3 and fields is index.lookups[-1]:
            release.wait(5)

    index.before = stall
    search = _search(index, Setup(files=3, per_file=3), lane)
    started = time.perf_counter()
    found = search.retrieve(TASK)
    assert time.perf_counter() - started < 1.0
    assert found.channels["files"] == "2 results, stopped after 2 of 3 files: time"
    assert search.stopped == ["time"]
    assert {item.hit.id for item in search.base.ranked} <= {item.hit.id for item in found.ranked}
    later = _search(index, Setup(files=1, per_file=1), lane)  # another turn, while that request is still out
    assert later.retrieve(TASK).channels["files"] == "0 results, stopped after 0 of 1 files: busy"
    assert len(index.lookups) == 3
    release.set()


def test_waits_add_up_over_the_whole_turn_and_its_retries(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_search, "WAIT_SECONDS", 0.5)
    index = Index(root, {"lexical": ["save_cart", "record", "discount"]})
    index.before = lambda fields: time.sleep(0.2) if index.lookups and fields is index.lookups[-1] else None
    search = _search(index, Setup(files=3, per_file=1), lane)
    assert search.retrieve(TASK).channels["files"].endswith("stopped after 2 of 3 files: time")  # none of them was slow alone
    asked = len(index.lookups)
    assert search.retrieve(TASK).channels["files"].endswith("stopped after 2 of 3 files: " + search.stopped[0])
    assert search.stopped[0] in {"time", "busy"} and len(index.lookups) == asked


def test_a_retry_that_finds_other_files_gets_no_new_allowance(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_search, "LOOKUPS", 2)
    index = Index(root, {"lexical": ["save_cart", "record"]})
    search = _search(index, Setup(files=2, per_file=1), lane)
    search.retrieve(TASK)
    index.finds = {"lexical": ["discount", "monthly_total"]}
    assert search.retrieve(TASK).channels["files"] == "0 results, stopped after 0 of 2 files: lookups"
    assert len(index.lookups) == 2


@pytest.mark.parametrize(
    "error, said", [(StorageRefusedError("EPOCH_EXPIRED"), "refused:EPOCH_EXPIRED"), (StorageUnavailableError("gone"), "unavailable")]
)
def test_a_lookup_that_fails_leaves_the_shipped_results(root: Path, lane: Lane, error: Exception, said: str) -> None:
    index = Index(root, {"lexical": ["save_cart"]})

    def fail(fields: dict[str, Any]) -> None:
        if fields["mode"] == "path" and fields.get("kinds") == ["symbol"]:
            raise error

    index.before = fail
    search = _search(index, Setup(files=1, per_file=1), lane)
    found = search.retrieve(TASK)
    assert found.ranked == search.base.ranked
    assert found.channels["files"] == f"0 results, stopped after 0 of 1 files: {said}"


# --- through the session and the packer -----------------------------------------------------------------------------------


def _session(root: Path, index: Index) -> MemorySession:
    return MemorySession(
        policy=FilePolicy(root),
        registration=ProjectRegistration("p", 1, "git:p", str(root), created=False),
        storage_for=lambda scope: index,
        embedder_for=lambda: None,
        embedding_identity="e@1",
        parser_version="v1",
        manifest_root=root.parent / "manifests",
        branch_of=lambda path: "main",
    )


def _bytes(text: str) -> int:
    return len(text.encode())


def _profile(budget: int, *, aware: bool = False) -> Profile:
    policy = BudgetPolicy("model-aware", budget * 2, budget, budget // 2) if aware else BudgetPolicy("legacy", budget, None)
    return Profile("p", policy, 100_000, _bytes)


@pytest.mark.parametrize("aware", [False, True])
def test_the_shipped_setup_renders_the_shipped_context_byte_for_byte(root: Path, lane: Lane, aware: bool) -> None:
    index = Index(root, {"lexical": ["save_cart", "record", "discount"]})
    session, profile = _session(root, index), _profile(700, aware=aware)
    prepare(session.turn(), TASK, profile, Setup(), lane)
    assert session.wait_for_catalogue(5)  # the first turn asks for the file list and goes without it
    plain = session.turn().assemble(
        run_id="r", task=TASK, selection_text=TASK, model_id="m", estimate=_bytes, usable_input_tokens=100_000, pack_budget=profile.budget
    )
    prepared = prepare(session.turn(), TASK, profile, Setup(), lane)
    assert prepared.text == plain.text != ""
    assert prepared.epoch == EPOCH


def test_a_prepared_turn_says_what_it_showed_and_how(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["save_cart", "record", "discount"]})
    prepared = prepare(
        _session(root, index).turn(), "fix the total in src/shop/report.py", _profile(4000), Setup(files=3, per_file=3), lane
    )
    shown = {(row.path, row.symbol): row.disclosure for row in prepared.shown}
    assert shown["src/shop/report.py", None] == "required"
    assert shown["src/shop/cart.py", "checkout_total"] == "body"
    assert prepared.lookups == 3 and prepared.dropped == () and prepared.stopped == ()


def test_the_explicit_search_tool_keeps_the_shipped_retriever(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["save_cart"]})
    turn = _session(root, index).turn()
    shipped = turn._retriever
    prepare(turn, TASK, _profile(4000), Setup(files=1, per_file=3), lane)
    assert turn._retriever is shipped
    index.calls.clear()
    assert "checkout_total" not in turn.tools.run("SEARCH", TASK)
    assert index.lookups == []


@pytest.mark.parametrize("aware", [False, True])
def test_a_larger_share_moves_room_to_signatures_and_the_packer_is_put_back(root: Path, lane: Lane, aware: bool) -> None:
    index = Index(root, {"lexical": ["save_cart", "record", "discount", "monthly_total", "checkout_total"]})
    session, profile = _session(root, index), _profile(420, aware=aware)

    def signatures(share: float) -> int:
        text = prepare(session.turn(), TASK, profile, Setup(share=share), lane).text
        return text.partition(m7_search.SECTION_BODIES)[0].count(" (") + text.partition(m7_search.SECTION_BODIES)[0].count("src/")

    before = signatures(0.25)
    assert signatures(0.45) > before == signatures(0.25)


@pytest.mark.parametrize("aware", [False, True])
def test_more_room_only_adds_to_the_pack(root: Path, lane: Lane, aware: bool) -> None:
    index = Index(root, {"lexical": ["save_cart", "record", "discount", "monthly_total", "checkout_total"]})
    session, profile = _session(root, index), _profile(250, aware=aware)
    frozen = prepare(session.turn(), TASK, profile, Setup(), lane)
    grown = prepare(session.turn(), TASK, profile, Setup(extra=600), lane)
    rank = {"signature": 1, "body": 2, "required": 3}
    after = {(row.path, row.symbol): rank[row.disclosure] for row in grown.shown}
    assert all(after[row.path, row.symbol] >= rank[row.disclosure] for row in frozen.shown)
    assert sum(after.values()) > sum(rank[row.disclosure] for row in frozen.shown)
    assert frozen.tokens < grown.tokens <= frozen.tokens + 600 + 250  # what the frozen pack left unused may be filled too


def _case(task: str = "why is the total wrong", **required: Sequence[str]) -> Case:
    return Case("optimus", "c1", "change-1", task, "git:0", {name: tuple(any_of) for name, any_of in required.items()})


def _prepared(*shown: Shown, **changes: Any) -> Prepared:
    values: dict[str, Any] = {
        "text": "", "shown": shown, "tokens": 0, "blocked": None, "epoch": 3, "ranked": (), "dropped": (), "stopped": (),
        "lookups": 0, "extra_ms": 0.0, "total_ms": 0.0, **changes,
    }  # fmt: skip
    return Prepared(**values)


# --- what one preparation showed -----------------------------------------------------------------------------------------


def test_a_signature_counts_as_shown_and_only_a_body_or_a_whole_file_as_a_body() -> None:
    case = _case(
        a=["symbol:s/a.py::f"],
        b=["symbol:s/a.py::g", "symbol:s/b.py::h"],
        c=["symbol:s/c.py::deep"],
        d=["symbol:s/d.py::x"],
        e=["path:s/e.py"],
    )
    result = seen(
        case,
        _prepared(
            Shown("s/a.py", "f", "", "signature"), Shown("s/b.py", "h", "", "body"), Shown("s/c.py", None, "", "required"),
            Shown("s/d.py", None, "", "outline"), Shown("s/e.py", "any", "", "signature"),
        ),
    )  # fmt: skip
    assert (result.met, result.body) == ({"a", "b", "c", "e"}, {"b", "c"})


def test_another_symbol_in_the_right_file_is_not_the_evidence() -> None:
    assert seen(_case(a=["symbol:s/a.py::f"]), _prepared(Shown("s/a.py", "g", "", "body"))).met == set()


def test_what_the_task_named_itself_is_marked() -> None:
    case = _case("fix `add_tax` in s/a.py", a=["symbol:s/a.py::f"], b=["symbol:s/b.py::add_tax"], c=["symbol:s/c.py::other"])
    shown = _prepared(Shown("s/a.py", None, "", "required"), Shown("s/b.py", "add_tax", "", "body"), Shown("s/c.py", "other", "", "body"))
    assert seen(case, shown).explicit == {"a", "b"}


def test_a_stale_a_denied_a_dropped_or_a_wrong_generation_result_is_named(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    (tmp_path / ".env").write_bytes(b"A=1\n")
    good = hashlib.sha256(b"x = 1\n").hexdigest()
    assert m7_evaluate.unsafe(_prepared(Shown("a.py", "x", good, "body")), tmp_path, epoch=3) == []
    bad = _prepared(Shown("a.py", "x", "0" * 64, "body"), Shown(".env", None, good, "body"), dropped=("id",))
    assert m7_evaluate.unsafe(bad, tmp_path, epoch=4) == ["dropped: 1 shipped candidates", "epoch: 3, not 4", "stale: a.py", "denied: .env"]


# --- the pass marks --------------------------------------------------------------------------------------------------------


def _pair(repo: str, number: int, before: Sequence[str], after: Sequence[str], *, required: int = 4, **changes: Any) -> Pair:
    body = changes.pop("body", (before, after))
    explicit = frozenset(changes.pop("explicit", ()))
    names = tuple(f"r{n}" for n in range(required))
    return Pair(
        repo, f"{repo}-{number}", f"{repo}-{number}", names,
        Seen(frozenset(before), frozenset(body[0]), explicit), Seen(frozenset(after), frozenset(body[1]), frozenset()),
    )  # fmt: skip


def _pairs(gained: Mapping[str, int], *, cases: int = 30) -> list[Pair]:
    """In each repo, this many cases each gain one of four."""
    return [
        _pair(repo, number, ["r0"], ["r0", "r1"] if number < count else ["r0"]) for repo, count in gained.items() for number in range(cases)
    ]


QUIET: dict[str, Any] = {
    "unsafe": [],
    "fallbacks": {("java", "haiku"): 0.0, ("optimus", "haiku"): 0.05, ("java", "legacy"): 0.0, ("optimus", "legacy"): 0.0},
    "waits": {
        ("java", "haiku"): ([100.0] * 20, [300.0] * 20),
        **{key: ([100.0] * 20, [120.0] * 20) for key in (("optimus", "haiku"), ("java", "legacy"), ("optimus", "legacy"))},
    },
    "memory_mib": (900.0, 1092.0),
}


def _judge(stage: str, haiku: Sequence[Pair], legacy: Sequence[Pair] | None = None, **changes: Any) -> dict[str, Any]:
    return judge(stage, haiku, haiku if legacy is None else legacy, **{**QUIET, **changes})


def _failed(result: Mapping[str, Any]) -> list[str]:
    return [name for name, gate in result["gates"].items() if not gate["passes"]]


def test_a_steady_gain_in_both_repositories_is_clear() -> None:
    result = _judge("confirm", _pairs({"java": 9, "optimus": 9}))
    assert (result["verdict"], _failed(result)) == ("CLEAR GAIN", [])
    assert result["gates"]["pooled gain"]["value"] == pytest.approx(0.075)
    assert 0 < result["gates"]["lower bound"]["value"] < 0.075


def test_exactly_five_points_is_enough_and_less_is_not() -> None:
    enough = _judge("confirm", _pairs({"java": 6, "optimus": 6}))
    assert enough["gates"]["pooled gain"]["value"] == pytest.approx(0.05) and enough["gates"]["pooled gain"]["passes"]
    assert _failed(_judge("confirm", _pairs({"java": 6, "optimus": 5}))) == ["pooled gain"]


def test_a_gain_that_rests_on_a_few_cases_fails_only_the_lower_bound() -> None:
    every = ["r0", "r1", "r2", "r3"]
    lucky = [_pair("java", n, [], every if n < 2 else []) for n in range(30)]
    lucky += [_pair("optimus", n, every[:3] if n < 3 else [], every if 3 <= n < 7 else []) for n in range(30)]
    result = _judge("confirm", lucky)
    assert (result["verdict"], _failed(result)) == ("NO CLEAR GAIN", ["lower bound"])
    assert "lower bound" not in _judge("screen", lucky)["gates"]


def test_repositories_weigh_the_same_when_confirming_and_cases_when_screening() -> None:
    pairs = [*_pairs({"java": 12}, cases=12), *_pairs({"optimus": 0}, cases=36)]
    assert _judge("confirm", pairs)["gates"]["pooled gain"]["value"] == pytest.approx(0.125)
    assert _judge("screen", pairs)["gates"]["pooled gain"]["value"] == pytest.approx(0.0625)


def test_one_repository_may_not_pay_for_the_other() -> None:
    def java(lost: int) -> list[Pair]:
        return [_pair("java", n, ["r0"], [] if n < lost else ["r0"]) for n in range(50)]

    optimus = _pairs({"optimus": 40}, cases=50)
    assert "gain in java" not in _failed(_judge("confirm", [*java(4), *optimus]))  # exactly two points down
    assert "gain in java" in _failed(_judge("confirm", [*java(5), *optimus]))
    assert "gain in java" in _failed(_judge("screen", [*java(1), *optimus]))  # twelve cases only check the sign


def test_what_was_shown_before_may_not_go_missing() -> None:
    def pairs(lost: int, **changes: Any) -> list[Pair]:
        rows = [_pair(repo, n, ["r0"], ["r0", "r1", "r2"]) for repo in ("java", "optimus") for n in range(10)]
        return [_pair(r.repo, n, ["r0"], ["r1", "r2"], **changes) if n < lost else r for n, r in enumerate(rows)]

    assert _failed(_judge("confirm", pairs(4))) == []  # 4 of 80 is exactly 5%
    assert _failed(_judge("confirm", pairs(5))) == ["required items lost (haiku)", "required items lost (legacy)"]
    assert _failed(_judge("confirm", pairs(1, explicit=["r0"]))) == ["named by the task and lost"]


def test_bodies_may_not_turn_into_signatures() -> None:
    def pairs(demoted: int) -> list[Pair]:
        return [
            _pair(repo, n, ["r0"], ["r0", "r1"], body=(["r0"], [] if n < demoted else ["r0"]))
            for repo in ("java", "optimus")
            for n in range(25)
        ]

    assert "bodies lost (haiku)" not in _failed(_judge("confirm", pairs(2)))  # 4 of 200
    assert "bodies lost (haiku)" in _failed(_judge("confirm", pairs(3)))


def test_the_legacy_profile_may_not_lose() -> None:
    worse = [_pair("java", 0, ["r0"], []), *_pairs({"java": 0, "optimus": 0})[1:]]
    assert "gain on the legacy profile" in _failed(_judge("confirm", _pairs({"java": 9, "optimus": 9}), worse))


@pytest.mark.parametrize(
    "changes, failed",
    [
        ({"unsafe": ["stale: a.py"]}, ["unsafe results"]),
        ({"fallbacks": {**QUIET["fallbacks"], ("java", "haiku"): 0.051}}, ["fallbacks in java (haiku)"]),
        ({"waits": {**QUIET["waits"], ("java", "haiku"): ([100.0] * 20, [100.0] * 18 + [300.1] * 2)}}, ["wait in java (haiku)", "wait overall"]),
        ({"memory_mib": (900.0, 1092.1)}, ["memory"]),
    ],
)  # fmt: skip
def test_each_safety_and_resource_limit_stands_on_its_own(changes: dict[str, Any], failed: list[str]) -> None:
    result = _judge("confirm", _pairs({"java": 9, "optimus": 9}), **changes)
    assert result["verdict"] == "NO CLEAR GAIN"
    assert set(_failed(result)) <= set(failed) and failed[0] in _failed(result)


def test_missing_evidence_is_never_a_verdict() -> None:
    gain = _pairs({"java": 9, "optimus": 9})
    assert _judge("confirm", gain, memory_mib=None)["verdict"] == "INCONCLUSIVE"
    assert _judge("confirm", gain, waits={})["verdict"] == "INCONCLUSIVE"
    one_missing = {key: value for key, value in QUIET["waits"].items() if key != ("java", "legacy")}
    assert _judge("confirm", gain, waits=one_missing)["missing"] == ["wait for java (legacy)"]
    assert _judge("confirm", gain[1:])["verdict"] == "INCONCLUSIVE"  # 29 cases in one repository
    assert _judge("confirm", [*gain[1:], gain[1]])["verdict"] == "INCONCLUSIVE"  # 30 rows, one of them twice
    assert _judge("confirm", gain, unsafe=["stale: a.py"], memory_mib=None)["verdict"] == "INCONCLUSIVE"


def test_the_bound_is_the_same_every_time_and_draws_whole_clusters() -> None:
    pairs = _pairs({"java": 9, "optimus": 9})
    assert m7_evaluate.lower_bound(pairs) == m7_evaluate.lower_bound(list(reversed(pairs)))
    together = [Pair(p.repo, f"{p.repo}-{n % 3}", p.case_id, p.required, p.before, p.after) for n, p in enumerate(pairs)]
    assert m7_evaluate.lower_bound(together) != m7_evaluate.lower_bound(pairs)


# --- settings and selection --------------------------------------------------------------------------------------------------


def _ranked(*paths: str) -> tuple[Ranked, ...]:
    return tuple(Ranked(Hit(f"i{n}", "symbol", path, "", symbol=f"s{n}"), 0.0, {}) for n, path in enumerate(paths))


def test_depth_counts_distinct_files_down_to_the_evidence() -> None:
    case = _case(a=["symbol:b.py::x"], b=["symbol:c.py::x", "path:a.py"], c=["path:gone.py"])
    assert m7_evaluate.file_depths(case, _ranked("a.py", "a.py", "b.py", "a.py", "c.py")) == {"a": 2, "b": 1, "c": None}


def test_lookup_counts_are_the_middle_and_the_ninetieth_place_within_twenty() -> None:
    assert lookup_counts([1, 2, 3, 4, 5, 6, 7, 8, 9, 40]) == (5, 9)
    assert lookup_counts([30, 31]) == (20, 20)


def test_the_choice_is_the_largest_gain_then_the_least_disturbance() -> None:
    def row(gain: float, lost: int, wait: float, changes: int, verdict: str = "CLEAR GAIN") -> dict[str, Any]:
        return {"verdict": verdict, "gates": {"pooled gain": {"value": gain}}, "displaced": lost, "p95_ms": wait, "changes": changes}

    assert choose({"F1": row(0.06, 0, 1, 1), "F+L": row(0.08, 5, 9, 2)}) == "F+L"
    assert choose({"F1": row(0.06, 2, 1, 1), "L1": row(0.06, 1, 9, 1)}) == "L1"
    assert choose({"F1": row(0.06, 1, 5, 1), "L1": row(0.06, 1, 4, 1)}) == "L1"
    assert choose({"F+L": row(0.06, 1, 4, 2), "L1": row(0.06, 1, 4, 1)}) == "L1"
    assert choose({"F1": row(0.20, 0, 1, 1, "NO CLEAR GAIN")}) == "B"


# --- the answer keys -----------------------------------------------------------------------------------------------------------

SOURCE = "def add_tax(total):\n    return total * 1.2\n\n\nclass Cart:\n    def close(self):\n        return 0\n"


def _blob(text: str) -> str:
    return hashlib.sha1(f"blob {len(text)}\0{text}".encode(), usedforsecurity=False).hexdigest()


def _key(number: int, **changes: Any) -> dict[str, Any]:
    return {
        "id": f"K{number}",
        "change": f"{number:040x}",
        "parent": "b" * 40,
        "question": "Prices come out too high at the till. Where is that decided?",
        "evidence": [["symbol:shop/tax.py::add_tax"], ["symbol:shop/tax.py::Cart.close"]],
        "files": {"shop/tax.py": _blob(SOURCE)},
        **changes,
    }


def _bundle(tmp_path: Path, name: str, *keys: dict[str, Any]) -> list[dict[str, str]]:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"schema": m7_evaluate.KEYS_SCHEMA, "cases": keys}), encoding="utf-8")
    return [{"repo": "optimus", "path": str(path), "sha256": m7_evaluate.digest(path)}]


def _keys(tmp_path: Path, *keys: dict[str, Any]) -> tuple[list[Case], Path]:
    root = tmp_path / "tree"
    (root / "shop").mkdir(parents=True, exist_ok=True)
    (root / "shop/tax.py").write_text(SOURCE, encoding="utf-8", newline="\r\n")  # as Git lays it out on Windows
    (root / ".gitignore").write_text("shop/private.py\n", encoding="utf-8")
    (root / "shop/private.py").write_text(SOURCE, encoding="utf-8")
    return load_cases(Path(_bundle(tmp_path, "keys", *keys)[0]["path"]), "optimus"), root


def test_a_sound_key_has_nothing_against_it(tmp_path: Path) -> None:
    cases, root = _keys(tmp_path, _key(1), _key(2))
    assert check_keys(cases, root, spent=set(), sealed=True) == []
    assert cases[0].cluster == f"{1:040x}"


@pytest.mark.parametrize(
    "bad, said",
    [
        (_key(1, evidence=[["symbol:shop/tax.py::gone"], ["path:shop/tax.py"]]), "K1: shop/tax.py has no symbol gone"),
        (_key(1, evidence=[["path:shop/other.py"], ["path:shop/tax.py"]]), "K1: shop/other.py is not there or not allowed"),
        (_key(1, evidence=[["path:shop/private.py"], ["path:shop/tax.py"]]), "K1: shop/private.py is not there or not allowed"),
        (_key(1, evidence=[["path:shop/tax.py"]]), "K1: 1 evidence items, not 2 to 4"),
        (_key(1, evidence=[["path:shop/tax.py"], ["path:shop/tax.py"]]), "K1: the same evidence twice"),
        (_key(1, question="Why does add_tax give too much?"), "K1: the question gives away add_tax"),
        (_key(1, question="Why is tax.py wrong?"), "K1: the question gives away tax.py"),
        (_key(2), "K2: change 0000000000000000000000000000000000000002 was used before"),
        (_key(3), "K3: change 0000000000000000000000000000000000000003 has two cases"),
    ],
)
def test_a_deliberately_bad_key_is_refused(tmp_path: Path, bad: dict[str, Any], said: str) -> None:
    twin = _key(3, id="K9")
    cases, root = _keys(tmp_path, bad, twin)
    assert said in check_keys(cases, root, spent={f"{2:040x}"}, sealed=True)


def test_a_tracked_key_marks_its_ids_as_hashes(tmp_path: Path) -> None:
    raw = {"id": "a", "change": "hex:" + "1" * 40, "question": "q", "evidence": [["path:x.py"]], "files": {"x.py": "hex:" + "2" * 40}}
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"schema": m7_evaluate.KEYS_SCHEMA, "cases": [raw]}), encoding="utf-8")
    [case] = m7_evaluate.load_cases(path, "java")
    assert (case.cluster, dict(case.files)) == ("1" * 40, {"x.py": "2" * 40})


def test_a_key_written_against_other_bytes_is_refused(tmp_path: Path) -> None:
    cases, root = _keys(tmp_path, _key(1, files={"shop/tax.py": "0" * 40}))
    assert check_keys(cases, root, spent=set(), sealed=True) == ["K1: shop/tax.py is not the file the key was written against"]
    cases, root = _keys(tmp_path, _key(1, files={}))
    assert check_keys(cases, root, spent=set(), sealed=True) == ["K1: no recorded id for shop/tax.py"]


def test_the_spent_cases_still_load_and_their_words_are_not_judged() -> None:
    fixtures = Path(__file__).resolve().parents[2] / "fixtures"
    folders = [fixtures / f"plan12_memory_{name}/localization.json" for name in ("m1", "m1_fresh", "m1_fresh2", "m2b_fresh", "m2c_fresh")]
    cases = [case for path in folders for case in load_cases(path, "optimus")]
    assert (len(cases), sum(len(case.required) for case in cases), len({case.snapshot for case in cases})) == (87, 204, 76)


# --- the run loop, over small trees --------------------------------------------------------------------------------------------


def test_extra_room_never_passes_the_policy_ceilings(root: Path, lane: Lane) -> None:
    index = Index(root, {"lexical": ["save_cart", "record", "discount", "monthly_total", "checkout_total"]})
    small = replace(_profile(250), usable_input=1200)  # a quarter of it is 300
    grown = prepare(_session(root, index).turn(), TASK, small, Setup(extra=600), lane)
    assert 178 < grown.tokens <= 300


def test_only_this_machine_may_be_connected_to() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server, m7_evaluate.loopback_only() as outside:
        socket.create_connection(server.getsockname(), timeout=5).close()
        assert outside == []
        with pytest.raises(PermissionError):
            socket.create_connection(("192.0.2.1", 443), timeout=5)
        assert outside == ["192.0.2.1"]


class Bench:
    """Small trees standing in for the indexed repositories; the session, the packer and the scoring are the real ones."""

    def __init__(self, root: Path, lane: Lane) -> None:
        self.lane, self.root = lane, root
        self.profiles = {"haiku": replace(_profile(210, aware=True), name="haiku"), "legacy": replace(_profile(340), name="legacy")}
        self.index = Index(root, {"lexical": ["save_cart", "record", "empty_cart", "list_price"]})
        self.asked: list[tuple[str, str | None]] = []

    def tree(self, repo: str, snapshot: str | None = None) -> m7_evaluate.Tree:
        self.asked.append((repo, snapshot))
        return m7_evaluate.Tree(repo, self.root, self.index, EPOCH, lambda **_how: _session(self.root, self.index))

    def peak_mib(self, work: Callable[[], object]) -> float:
        work()
        return 100.0

    def building(self, repo: str, work: Callable[[Any], object]) -> None:
        work(self.tree(repo).session())


def _questions(snapshot: str = "git:0") -> list[Case]:
    needs = {"R1": ("symbol:src/shop/cart.py::checkout_total",), "R2": ("symbol:src/shop/cart.py::save_cart",)}
    return [Case(repo, f"{repo}-{n}", f"{repo}-{n}", TASK, snapshot, needs) for repo in ("java", "optimus") for n in range(2)]


def test_the_baseline_measures_depth_and_proves_the_shipped_text(root: Path, lane: Lane) -> None:
    report = m7_evaluate.baseline(Bench(root, lane), _questions())
    assert report["lookups"] == [1, 1]
    assert (report["text_differs"], report["not_indexed"], report["unsafe"]) == ([], [], [])
    assert report["file_depth"] == {"1": 8}
    assert report["within"] == {"50": 4, "100": 4, "150": 4, "requirements": 8}  # checkout_total was found by no channel
    assert set(report["rows"]["haiku"]["B"]) == {"java-0", "java-1", "optimus-0", "optimus-1"}


def test_every_setup_and_the_shipped_text_work_from_one_answer(root: Path, lane: Lane) -> None:
    """Keyword scores move while Redis clears replaced entries, so asking twice could compare two different rankings."""
    bench = Bench(root, lane)
    found = bench.index.finds["lexical"]
    bench.index.before = lambda fields: found.append(found.pop(0)) if fields["mode"] == "lexical" else None
    assert m7_evaluate.baseline(bench, _questions())["text_differs"] == []
    for by_setup in m7_evaluate._ask(bench, _questions(), {"B": Setup(), "again": Setup()}).values():
        assert by_setup["B"] == by_setup["again"]


def test_evidence_the_index_does_not_hold_is_named(root: Path, lane: Lane) -> None:
    gone = Case("java", "j", "j", TASK, "git:0", {"R1": ("symbol:src/shop/cart.py::gone",), "R2": ("path:docs/shop.md",)})
    assert m7_evaluate.baseline(Bench(root, lane), [gone])["not_indexed"] == ["j/R1"]


def test_screening_measures_every_change_alone_and_one_combination(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_evaluate, "CASES", {"screen": {"java": 2, "optimus": 2}})
    bench = Bench(root, lane)
    report = m7_evaluate.screen(bench, _questions(), (1, 2), prompts={"java": [TASK], "optimus": [TASK]})
    considered = set(report["comparisons"])
    assert {"F1", "F2", "L1", "L2", "D1", "D2"} < considered and len(considered) == 7
    assert [name for name in considered if "+" in name] == [report["combination"]]
    first = report["comparisons"]["F1"]["gates"]
    assert first["pooled gain"]["value"] > 0 and first["unsafe results"]["value"] == 0
    assert report["frozen"]["search"] in considered | {"B"}
    assert report["stale_control"]["ran"] is True
    assert bench.asked[:3] == [
        ("java", "git:0"),
        ("optimus", "git:0"),
        ("java", None),
    ]  # the questions, then the timing that rebuilds the trees


def test_confirming_compares_the_frozen_setup_and_then_each_addition_to_it(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_evaluate, "CASES", {"confirm": {"java": 2, "optimus": 2}})
    frozen = {"search": "F1", "setup": {"files": 1, "per_file": 2}, "detail": 0.45}
    bench = Bench(root, lane)

    def opened() -> list[Case]:
        bench.asked.append(("the keys", None))
        return _questions("")

    report = m7_evaluate.confirm(bench, opened, frozen, prompts={"java": [TASK], "optimus": [TASK]})
    asked = bench.asked.index(("the keys", None))
    assert {repo for repo, _ in bench.asked[:asked]} == {"java", "optimus"} and len(bench.asked[asked + 1 :]) == 2
    assert report["reach"] == {"file_depth": {"1": 8}, "within": {"50": 4, "100": 4, "150": 4, "requirements": 8}}
    assert list(report["comparisons"]) == ["search", "detail", "room"]
    assert report["comparisons"]["search"]["moved"]["haiku"]["added"] == sorted(f"{case.case_id}/R1" for case in _questions())
    assert report["comparisons"]["room"]["cost"]["haiku"]["added_tokens_per_turn"] > 0
    assert "lower bound" in report["comparisons"]["room"]["gates"]
    shipped = m7_evaluate.confirm(
        Bench(root, lane), lambda: _questions(""), {"search": "B", "setup": {}, "detail": None}, prompts={"java": [TASK], "optimus": [TASK]}
    )
    assert list(shipped["comparisons"]) == ["room"]


def test_the_stale_control_changes_and_hides_files_and_puts_them_back(root: Path, lane: Lane) -> None:
    bench = Bench(root, lane)
    before = {path: (root / path).read_bytes() for path in FILES}
    setups = {"B": Setup(), "F1": Setup(files=2, per_file=2)}
    result = m7_evaluate.stale_control(bench.tree("java"), [TASK], bench.profiles["legacy"], setups, lane)
    assert result == {"ran": True, "wrong": []}
    assert {path: (root / path).read_bytes() for path in FILES} == before and not (root / ".gitignore").exists()


def test_a_slow_change_is_counted_as_a_fallback(root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_search, "WAIT_SECONDS", 0.0)
    bench = Bench(root, lane)
    setups = {"B": Setup(), "F1": Setup(files=1, per_file=1)}
    timed = m7_evaluate.timings(bench.tree("java").session(), [TASK], setups, bench.profiles["legacy"], lane)
    assert len(timed["B"]["ms"]) == len(timed["F1"]["ms"]) == 3
    assert (timed["B"]["fallbacks"], timed["F1"]["fallbacks"]) == (0.0, 1.0)


# --- custody -------------------------------------------------------------------------------------------------------------------


def _released(manifest: dict[str, Any], **frozen: Any) -> dict[str, Any]:
    """The manifest as it stands once something is frozen and the operator has released the sealed questions for exactly that."""
    plan = m7_evaluate.digest(doc_path(m7_evaluate.PLAN))
    fixed = {"search": "F1", "setup": {}, "detail": None, "code": m7_evaluate.code(), "plan_sha256": plan, **frozen}
    release = {"confirm": [entry["sha256"] for entry in manifest["keys"]["confirm"]], "frozen": m7_evaluate.identity(fixed)}
    return {**manifest, "plan_sha256": plan, "frozen": fixed, "release": release}


def _manifest(tmp_path: Path, **changes: Any) -> dict[str, Any]:
    keys = tmp_path / "sealed.json"
    keys.write_text("{}", encoding="utf-8")
    entry = {"repo": "java", "path": str(keys), "sha256": m7_evaluate.digest(keys)}
    return {**_released({"keys": {"confirm": [entry]}}), **changes}


def test_the_sealed_questions_open_once_for_the_frozen_code_on_release(tmp_path: Path) -> None:
    m7_evaluate.may_confirm(
        _manifest(tmp_path), [{"phase": "confirm", "state": "failed"}, {"phase": "screen", "state": "complete"}], tmp_path
    )
    release = _manifest(tmp_path)["release"]
    other = _released(_manifest(tmp_path), search="F2")
    for changes, report, said in (
        ({"release": {}}, [], "not released"),
        ({"release": {**release, "confirm": ["hex:0"]}}, [], "not released"),
        ({"frozen": other["frozen"]}, [], "not released"),  # the release names what was frozen, not only the questions
        ({"frozen": None}, [], "nothing is frozen"),
        ({"frozen": {"code": {}}}, [], "the code changed"),
        ({"plan_sha256": "hex:0"}, [], "not the approved plan"),
        (_released(_manifest(tmp_path), plan_sha256="hex:0"), [], "not the approved plan"),
        ({}, [{"phase": "confirm", "state": "failed", "opened": "2026-12-26T00:00:00+00:00"}], "already opened"),
    ):
        with pytest.raises(m7_evaluate.Refused, match=said):
            m7_evaluate.may_confirm(_manifest(tmp_path, **changes), report, tmp_path)
    released = _manifest(tmp_path)
    (tmp_path / "sealed.json").write_text('{"cases": []}', encoding="utf-8")
    with pytest.raises(m7_evaluate.Refused, match="not the recorded bytes"):  # found out before the opening, not after it
        m7_evaluate.may_confirm(released, [], tmp_path)


def test_keys_that_are_not_the_recorded_bytes_are_not_read(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    (tmp_path / "sealed.json").write_text('{"cases": []}', encoding="utf-8")
    with pytest.raises(m7_evaluate.Refused, match="not the recorded bytes"):
        m7_evaluate.questions(manifest, "confirm", tmp_path)


def test_the_key_check_reads_the_pinned_tree_and_knows_the_earlier_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_evaluate, "CASES", {"screen": {"optimus": 1}, "confirm": {"optimus": 2}})
    source = tmp_path / "source"
    (source / "shop").mkdir(parents=True)
    (source / "shop/tax.py").write_text(SOURCE, encoding="utf-8", newline="\n")
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "one"]):
        m1_scale._git(source, *command)

    def bundle(name: str, *numbers: int) -> list[dict[str, str]]:
        return _bundle(tmp_path, name, *[_key(number, id=f"{name}-{number}") for number in numbers])

    manifest = {
        "sources": {"optimus": {"repository": str(source), "revision": m7_evaluate._git_out(source, "rev-parse", "HEAD")}},
        "keys": {"spent": bundle("spent", 1), "development": bundle("development", 2), "confirm": bundle("confirm", 3, 4)},
        "work_dir": str(tmp_path / "work"),
    }
    assert m7_evaluate.check_set(manifest, "confirm", tmp_path) == []
    manifest["keys"]["confirm"] = bundle("confirm", 2)
    assert m7_evaluate.check_set(manifest, "confirm", tmp_path) == [
        "1 of 2 questions in optimus",
        f"confirm-2: change {2:040x} was used before",
    ]
    manifest["keys"]["confirm"] = bundle("confirm", 3, 4)
    manifest["used"] = [f"hex:{4:040x}"]  # the merge of a commit that an earlier set names
    assert m7_evaluate.check_set(manifest, "confirm", tmp_path) == [f"confirm-4: change {4:040x} was used before"]


def test_code_versions_are_visited_oldest_first_and_the_pinned_tree_last(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    m1_scale._git(tmp_path, "init", "-q")
    versions = []
    for year in (2001, 2003, 2002):
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"{year}-01-01T00:00:00Z")
        m1_scale._git(tmp_path, "commit", "-q", "--allow-empty", "-m", str(year))
        versions.append("git:" + m7_evaluate._git_out(tmp_path, "rev-parse", "HEAD"))
    asked = [replace(_case(), snapshot=snapshot) for snapshot in ("", versions[1], versions[0], versions[2], versions[0])]
    order = [case.snapshot for case in m7_evaluate._oldest_first(asked, tmp_path)]
    assert order == [versions[0], versions[0], versions[2], versions[1], ""]


def test_both_repositories_are_timed_on_twenty_prompts_their_own_first() -> None:
    cases = [
        Case(repo, f"{repo}{n}", "c", f"{repo} {n}", "git:0", {}) for repo, count in (("java", 12), ("optimus", 87)) for n in range(count)
    ]
    prompts = m7_evaluate.timing_prompts(cases)
    assert [len(prompts["java"]), len(prompts["optimus"])] == [20, 20]
    assert [text.split()[0] for text in prompts["java"]].count("java") == 12 and prompts["java"][0] == "java 0"


@pytest.mark.parametrize("changed", [{"container": "optimus-redis"}, {"volume": "optimus-data"}])
def test_a_run_never_touches_a_container_or_volume_that_is_not_its_own(
    changed: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(m7_evaluate.subprocess, "run", lambda *command, **_how: ran.append(command))
    stack = {"release_prefix": "optimus", "container": "p1222-redis", "volume": "p1222-data", **changed}
    with pytest.raises(m7_evaluate.Refused, match="not one of this plan's own"), ExitStack() as cleanup:
        m7_evaluate.Stack({"stack": stack, "work_dir": "work"}, tmp_path, cleanup)
    assert ran == []  # neither at the start nor while cleaning up


def test_the_profiles_are_the_shipped_ones() -> None:
    shipped = m7_evaluate.shipped_profiles()
    assert {name: (row.budget.ceiling, row.budget.target, row.usable_input) for name, row in shipped.items()} == {
        "haiku": (32768, 19660, 229376),
        "legacy": (16384, None, 229376),
    }


@pytest.fixture
def ready(tmp_path: Path, root: Path, lane: Lane, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A manifest whose stack is the small bench, so that everything around the measurement is what a real run uses."""

    class Stack(Bench):
        trees: list[Any] = []

        def __init__(self, *_parts: Any) -> None:
            super().__init__(root, lane)

        def store(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(m7_evaluate, "Stack", Stack)
    monkeypatch.setattr(m1_scale, "_require_psutil", lambda: None)
    cart = [["symbol:src/shop/cart.py::save_cart"], ["symbol:src/shop/cart.py::checkout_total"]]
    keys = {
        name: _bundle(tmp_path, name, _key(n, question=TASK, evidence=cart)) for n, name in enumerate(("spent", "development"), start=1)
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"report": str(tmp_path / "search.json"), "sources": {}, "keys": keys}), encoding="utf-8")
    return path


def test_a_clean_baseline_sets_the_lookup_counts_and_keeps_every_attempt(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for number in (1, 2):
        assert m7_evaluate.main(["--phase", "baseline", "--manifest", str(ready)]) == 0
        attempts = json.loads((ready.parent / "search.json").read_text(encoding="utf-8"))["attempts"]
        assert [attempt["state"] for attempt in attempts] == ["complete"] * number
    assert json.loads(ready.read_text(encoding="utf-8"))["lookups"] == [1, 1]
    assert attempts[0]["code"] == m7_evaluate.code() and attempts[0]["outside_connections"] == []
    assert "lookups [1, 1]" in capsys.readouterr().out
    assert TASK not in (ready.parent / "search.json").read_text(encoding="utf-8")


def test_a_failed_attempt_says_why_and_sets_nothing(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_parts: Any) -> None:
        raise RuntimeError("the store went away")

    monkeypatch.setattr(m7_evaluate, "baseline", broken)
    with pytest.raises(RuntimeError):
        m7_evaluate.main(["--phase", "baseline", "--manifest", str(ready)])
    attempt = json.loads((ready.parent / "search.json").read_text(encoding="utf-8"))["attempts"][0]
    assert (attempt["state"], attempt["error"]) == ("failed", "RuntimeError: the store went away")
    assert "lookups" not in json.loads(ready.read_text(encoding="utf-8"))
    with pytest.raises(m7_evaluate.Refused, match="lookup counts"):
        m7_evaluate.main(["--phase", "screen", "--manifest", str(ready)])


@pytest.fixture
def released(ready: Path) -> Path:
    manifest = json.loads(ready.read_text(encoding="utf-8"))
    cart = [["symbol:src/shop/cart.py::save_cart"], ["symbol:src/shop/cart.py::checkout_total"]]
    manifest["keys"]["confirm"] = _bundle(ready.parent, "confirm", _key(3, question="A sealed question.", evidence=cart))
    ready.write_text(json.dumps(_released(manifest)), encoding="utf-8")
    return ready


def _confirm(manifest: Path) -> int:
    return m7_evaluate.main(["--phase", "confirm", "--manifest", str(manifest)])


def _attempts(manifest: Path) -> list[dict[str, Any]]:
    report = manifest.parent / "search.json"
    return json.loads(report.read_text(encoding="utf-8"))["attempts"] if report.exists() else []


@pytest.fixture
def key_reads(released: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What stood on disk each time the sealed questions were read."""
    real, reads = m7_evaluate.questions, []

    def questions(manifest: Mapping[str, Any], name: str, repository: Path) -> list[Case]:
        if name == "confirm":
            reads.append(_attempts(released)[-1])
        return real(manifest, name, repository)

    monkeypatch.setattr(m7_evaluate, "questions", questions)
    return reads


def test_the_opening_is_on_disk_before_a_sealed_question_is_read_and_happens_once(
    released: Path, key_reads: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _confirm(released) == 0
    [opening] = key_reads
    assert opening["state"] == "started" and opening["opened"] and "result" not in opening
    [attempt] = _attempts(released)
    assert (attempt["state"], attempt["opened"]) == ("complete", opening["opened"])
    assert "sealed question" not in (released.parent / "search.json").read_text(encoding="utf-8") + capsys.readouterr().out
    with pytest.raises(m7_evaluate.Refused, match="already opened"):
        _confirm(released)
    assert len(key_reads) == 1 and _attempts(released) == [attempt]


@pytest.mark.parametrize("fault", ["Stack", "_resources", "_ready"])
def test_a_fault_before_the_opening_is_kept_and_does_not_use_up_the_run(
    released: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    def broken(*_parts: Any, **_how: Any) -> None:
        raise RuntimeError("Docker went away")

    with monkeypatch.context() as patched:
        patched.setattr(m7_evaluate, fault, broken)
        with pytest.raises(RuntimeError):
            _confirm(released)
    [failed] = _attempts(released)
    assert (failed["state"], failed["error"], "opened" in failed) == ("failed", "RuntimeError: Docker went away", False)
    assert key_reads == []
    assert _confirm(released) == 0
    assert [attempt["state"] for attempt in _attempts(released)] == ["failed", "complete"] and len(key_reads) == 1


def test_a_fault_after_the_opening_uses_up_the_run_and_says_where_without_the_question(
    released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_case: Case, *_parts: Any, **_how: Any) -> None:
        raise RuntimeError(_case.task)

    with monkeypatch.context() as patched:
        patched.setattr(m7_evaluate, "_row", broken)
        with pytest.raises(RuntimeError):
            _confirm(released)
    [attempt] = _attempts(released)
    assert attempt["state"] == "failed" and attempt["opened"]
    assert attempt["error"].startswith("RuntimeError in test_plan12_memory_m7_evaluate.py:") and "sealed" not in attempt["error"]
    with pytest.raises(m7_evaluate.Refused, match="already opened"):
        _confirm(released)


def test_an_opening_that_cannot_be_written_whole_opens_nothing(
    released: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = m7_evaluate.os.replace

    def full_disk(source: Any, target: Any) -> None:
        if "opened" in json.loads(Path(source).read_text(encoding="utf-8")).get("attempts", [{}])[-1]:
            raise OSError("no space left on device")
        real(source, target)

    with monkeypatch.context() as patched:
        patched.setattr(m7_evaluate.os, "replace", full_disk)
        with pytest.raises(OSError, match="no space left"):
            _confirm(released)
    assert key_reads == [] and "opened" not in _attempts(released)[0]
    assert sorted(path.name for path in released.parent.glob("*search.json*")) == ["search.json"]  # nothing half written is left
    assert _confirm(released) == 0


def test_an_opening_by_another_run_in_the_meantime_is_respected(
    released: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = m7_evaluate._resources

    def meanwhile(*parts: Any, **how: Any) -> Any:
        report = json.loads((released.parent / "search.json").read_text(encoding="utf-8"))
        report["attempts"].insert(0, {"phase": "confirm", "state": "started", "opened": "2026-12-26T00:00:00+00:00"})
        (released.parent / "search.json").write_text(json.dumps(report), encoding="utf-8")
        return real(*parts, **how)

    monkeypatch.setattr(m7_evaluate, "_resources", meanwhile)
    with pytest.raises(m7_evaluate.Refused, match="already opened"):
        _confirm(released)
    assert key_reads == []
