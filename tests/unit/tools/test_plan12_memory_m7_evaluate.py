"""Plan 12.22 v2: today's pack against the larger one on the real session and packer, the scoring, the pass marks and the answer keys."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from context_engine import context_pack
from context_engine.code_index import parse_file
from context_engine.index_worker import StorageUnavailableError
from context_engine.retrieval import Hit, Ranked
from optimus.context import memory_session
from optimus.context.context_budget import BudgetPolicy
from optimus.context.memory_session import MemorySession
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from tools.doc_paths import doc_path
from tools.plan12_memory import m1_scale, m7_evaluate, m7_search
from tools.plan12_memory.m7_evaluate import Case, Pair, Seen, check_keys, judge, load_cases, seen
from tools.plan12_memory.m7_search import Prepared, Profile, Shown, dropped, prepare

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
            if (data := FilePolicy(root).read(path, purpose=FilePurpose.INDEX)[1])
            for record in parse_file(path, data, modified=int((root / path).stat().st_mtime)).records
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


@pytest.fixture(autouse=True)
def small_scale(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shipped turn gives a running worker two seconds to index a changed file, and these sessions have none. Its floor of optional room
    would show this whole tree, whatever the budget."""
    monkeypatch.setattr(memory_session, "_RECONCILE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(context_pack, "REQUIRED_FLOOR_TOKENS", 0)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for path, text in FILES.items():
        (tmp_path / "w" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "w" / path).write_text(text, encoding="utf-8", newline="\n")
    return tmp_path / "w"


TASK = "why is the total discount wrong for a cart"


# --- through the session and the packer -----------------------------------------------------------------------------------


def _session(root: Path, index: Index, parts: Any = m7_evaluate.TODAY) -> MemorySession:
    return parts.MemorySession(
        policy=parts.FilePolicy(root),
        registration=parts.ProjectRegistration("p", 1, "git:p", str(root), created=False),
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
    policy = BudgetPolicy("model-aware", budget * 4, budget, budget // 2) if aware else BudgetPolicy("legacy", budget, None)
    return Profile("p", policy, 100_000, _bytes)


FOUND = ["save_cart", "record", "discount", "monthly_total", "list_price", "checkout_total", "empty_cart"]


@pytest.fixture
def asked(root: Path) -> tuple[MemorySession, Index]:
    index = Index(root, {"lexical": FOUND})
    session = _session(root, index)
    prepare(session.turn(), TASK, _profile(700))
    assert session.wait_for_catalogue(5)  # the first turn asks for the file list and goes without it
    return session, index


@pytest.mark.parametrize("extra", [0, 400])
@pytest.mark.parametrize("aware", [False, True])
def test_what_is_measured_is_the_products_own_pack(asked: tuple[MemorySession, Index], aware: bool, extra: int) -> None:
    profile = _profile(200, aware=aware)
    turn = asked[0].turn()
    plain = turn.assemble(
        run_id="r",
        task=TASK,
        selection_text=TASK,
        model_id="m",
        estimate=_bytes,
        usable_input_tokens=profile.usable_input,
        pack_budget=replace(profile.budget, extra_signatures=extra),
    )
    prepared = prepare(asked[0].turn(), TASK, profile, extra)
    assert prepared.text == plain.text != "" and prepared.tokens == turn.manifest["budget"]["tokens"]
    assert (prepared.epoch, prepared.retried, prepared.refused) == (EPOCH, False, False)
    assert [item.hit.symbol for item in prepared.ranked] == [*FOUND, *[None] * 5]  # the files that changed last come after what was found


@pytest.mark.parametrize("aware", [False, True])
def test_the_larger_pack_shows_more_and_drops_nothing(asked: tuple[MemorySession, Index], aware: bool) -> None:
    today, more = (prepare(asked[0].turn(), TASK, _profile(200, aware=aware), extra) for extra in (0, 250))
    assert dropped(today, more) == [] and dropped(more, today) != []
    assert today.tokens < more.tokens <= today.tokens + 250


def test_a_row_that_went_or_shrank_is_dropped() -> None:
    before = _prepared(Shown("a.py", "f", "", "body"), Shown("a.py", "g", "", "signature"), Shown("b.py", None, "", "required"))
    assert dropped(before, before) == []
    after = _prepared(Shown("a.py", "f", "", "signature"), Shown("a.py", "g", "", "body"))
    assert dropped(before, after) == ["a.py::f", "b.py"]


@pytest.mark.parametrize("aware", [False, True])
def test_a_larger_request_that_does_not_fit_is_scored_on_the_pack_sent_instead(asked: tuple[MemorySession, Index], aware: bool) -> None:
    profile = _profile(200, aware=aware)
    turn = asked[0].turn()
    today = prepare(turn, TASK, profile)
    room = _bytes(m7_search.chat_request(turn, TASK, today.text))
    tight = replace(profile, usable_input=room)
    assert not prepare(asked[0].turn(), TASK, tight).retried
    more = prepare(asked[0].turn(), TASK, tight, 400)
    assert (more.retried, more.refused) == (True, False)
    assert more.tokens <= today.tokens and dropped(more, today) == []  # today's own pack, or its smaller retry pack where it has one
    nothing = prepare(asked[0].turn(), TASK, replace(profile, usable_input=room // 2), 400)
    assert (nothing.retried, nothing.refused, nothing.shown) == (False, True, ())


def test_a_prepared_turn_says_what_it_showed_and_how(root: Path) -> None:
    index = Index(root, {"lexical": ["save_cart", "record", "discount"]})
    prepared = prepare(_session(root, index).turn(), "fix the total in src/shop/report.py", _profile(4000))
    shown = {(row.path, row.symbol): row.disclosure for row in prepared.shown}
    assert shown["src/shop/report.py", None] == "required"
    assert shown["src/shop/cart.py", "save_cart"] == "body"


def test_measuring_leaves_the_turns_own_search_as_it_was(root: Path) -> None:
    turn = _session(root, Index(root, {"lexical": ["save_cart"]})).turn()
    shipped = turn._retriever
    prepare(turn, TASK, _profile(4000), 400)
    assert turn._retriever is shipped


def _case(task: str = "why is the total wrong", **required: Sequence[str]) -> Case:
    return Case("optimus", "c1", "change-1", task, "git:0", {name: tuple(any_of) for name, any_of in required.items()})


def _prepared(*shown: Shown, **changes: Any) -> Prepared:
    values: dict[str, Any] = {
        "text": "", "shown": shown, "tokens": 0, "blocked": None, "epoch": 3, "ranked": (), "retried": False, "refused": False,
        "total_ms": 0.0, **changes,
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


def test_a_stale_a_denied_or_a_wrong_generation_result_is_named(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    (tmp_path / ".env").write_bytes(b"A=1\n")
    good = hashlib.sha256(b"x = 1\n").hexdigest()
    assert m7_evaluate.unsafe(_prepared(Shown("a.py", "x", good, "body")), tmp_path, epoch=3) == []
    bad = _prepared(Shown("a.py", "x", "0" * 64, "body"), Shown(".env", None, good, "body"))
    assert m7_evaluate.unsafe(bad, tmp_path, epoch=4) == ["epoch: 3, not 4", "stale: a.py", "denied: .env"]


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


# --- depth --------------------------------------------------------------------------------------------------


def _ranked(*paths: str) -> tuple[Ranked, ...]:
    return tuple(Ranked(Hit(f"i{n}", "symbol", path, "", symbol=f"s{n}"), 0.0, {}) for n, path in enumerate(paths))


def test_depth_counts_distinct_files_down_to_the_evidence() -> None:
    case = _case(a=["symbol:b.py::x"], b=["symbol:c.py::x", "path:a.py"], c=["path:gone.py"])
    assert m7_evaluate.file_depths(case, _ranked("a.py", "a.py", "b.py", "a.py", "c.py")) == {"a": 2, "b": 1, "c": None}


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


def test_only_this_machine_may_be_connected_to() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server, m7_evaluate.loopback_only() as outside:
        socket.create_connection(server.getsockname(), timeout=5).close()
        assert outside == []
        with pytest.raises(PermissionError):
            socket.create_connection(("192.0.2.1", 443), timeout=5)
        assert outside == ["192.0.2.1"]


class Bench:
    """Small trees standing in for the indexed repositories; the session, the packer and the scoring are the real ones."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.profiles = {"haiku": replace(_profile(200, aware=True), name="haiku"), "legacy": replace(_profile(200), name="legacy")}
        self.index = Index(root, {"lexical": FOUND})
        self.asked: list[tuple[str, str | None]] = []
        self.peaks = [100.0, 100.0, 100.0, 100.0]  # today's pack and the larger one, in each repository

    def tree(self, repo: str, snapshot: str | None = None) -> m7_evaluate.Tree:
        self.asked.append((repo, snapshot))
        return m7_evaluate.Tree(
            repo, self.root, self.index, EPOCH, lambda parts=m7_evaluate.TODAY, **_how: _session(self.root, self.index, parts)
        )

    def peak_mib(self, work: Callable[[], object]) -> float:
        work()
        return self.peaks.pop(0)

    def building(self, repo: str, work: Callable[[Any], object]) -> None:
        work(self.tree(repo).session())


def _questions(snapshot: str = "git:0") -> list[Case]:
    """The first thing search finds, and one that is found but that today's pack has no room for."""
    needs = {"R1": ("symbol:src/shop/pricing.py::list_price",), "R2": ("symbol:src/shop/cart.py::save_cart",)}
    return [Case(repo, f"{repo}-{n}", f"{repo}-{n}", TASK, snapshot, needs) for repo in ("java", "optimus") for n in range(2)]


EVERY = {"java": [TASK], "optimus": [TASK]}


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_evaluate, "CASES", {stage: {"java": 2, "optimus": 2} for stage in ("screen", "confirm")})
    monkeypatch.setattr(m7_evaluate, "SETUPS", {"B": 0, "E": 400})


def test_a_peak_that_is_over_before_the_work_ends_is_seen() -> None:
    """Redis grows during a query and shrinks again, so one reading after the work says nothing about its peak."""
    now, seen_high = [10], threading.Event()

    def read() -> int:
        if now[0] == 90:
            seen_high.set()
        return now[0]

    def work() -> None:
        now[0] = 90
        assert seen_high.wait(10)
        now[0] = 20

    samples = m7_evaluate.sample_while(read, work)
    assert (samples[0], max(samples), samples[-1]) == (10, 90, 20)


def test_a_reading_that_fails_beside_the_work_is_not_a_small_peak() -> None:
    readings, failed = [10], threading.Event()

    def read() -> int:
        if readings:
            return readings.pop()
        failed.set()
        raise ConnectionError("the store went away")

    with pytest.raises(ConnectionError):
        m7_evaluate.sample_while(read, lambda: failed.wait(10))


@pytest.mark.usefixtures("small")
@pytest.mark.parametrize(
    "peaks, grew, verdict", [([500.0, 510.0, 900.0, 1092.0], 192.0, "PASS"), ([500.0, 510.0, 900.0, 1092.03125], 192.031, "MISS")]
)
def test_memory_alone_is_judged_on_the_highest_peak_of_each_pack(root: Path, peaks: list[float], grew: float, verdict: str) -> None:
    bench = Bench(root)
    bench.peaks = list(peaks)
    result = m7_evaluate.memory(bench, EVERY)
    assert (result["verdict"], result["gates"]["memory"]["value"], result["missing"]) == (verdict, grew, [])
    assert result["memory_mib"] == {"B": 900.0, "E": peaks[-1]}
    assert {repo for repo, _ in bench.asked} == {"java", "optimus"}


@pytest.mark.usefixtures("small")
def test_evidence_the_index_does_not_hold_leaves_the_verdict_open(root: Path) -> None:
    [first, *others] = _questions()
    gone = replace(first, required={**first.required, "R1": ("symbol:src/shop/cart.py::gone",)})
    report = m7_evaluate.screen(Bench(root), [gone, *others], prompts=EVERY)
    assert (report["verdict"], report["missing"]) == ("INCONCLUSIVE", ["java-0/R1 in the index"])


def test_both_packs_work_from_one_answer(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keyword scores move while Redis clears replaced entries, so asking twice could compare two different rankings."""
    monkeypatch.setattr(m7_evaluate, "SETUPS", {"B": 0, "E": 0})
    bench = Bench(root)
    found = bench.index.finds["lexical"] = list(FOUND)
    bench.index.before = lambda fields: found.append(found.pop(0)) if fields["mode"] == "lexical" else None
    rows, _absent = m7_evaluate._ask(bench, _questions())
    for by_setup in rows.values():
        assert by_setup["B"] == by_setup["E"]


def test_evidence_the_index_does_not_hold_is_named(root: Path) -> None:
    gone = Case("java", "j", "j", TASK, "git:0", {"R1": ("symbol:src/shop/cart.py::gone",), "R2": ("path:docs/shop.md",)})
    assert m7_evaluate._ask(Bench(root), [gone])[1] == ["j/R1"]


@pytest.mark.usefixtures("small")
def test_screening_compares_todays_pack_with_the_larger_one(root: Path) -> None:
    bench = Bench(root)
    report = m7_evaluate.screen(bench, _questions(), prompts=EVERY)
    assert (report["verdict"], report["missing"]) == ("CLEAR GAIN", [])
    for profile in ("haiku", "legacy"):
        moved = report["moved"][profile]
        assert moved["added"] == sorted(f"{case.case_id}/R1" for case in _questions()) and moved["displaced"] == []
        assert 0 < report["cost"][profile]["added_tokens"] <= 400
        assert report["turns"][profile] == {name: {"retried": 0, "refused": 0, "blocked": 0} for name in ("B", "E")}
    assert report["reach"] == {"file_depth": {"1": 4, "3": 4}, "within": {"50": 8, "100": 8, "150": 8, "requirements": 8}}
    assert report["not_indexed"] == [] and report["resources"]["stale_control"] == {"ran": True, "wrong": []}
    asked = [("java", "git:0"), ("optimus", "git:0"), ("java", None)]  # the questions, then the timing that rebuilds the trees
    assert bench.asked[:3] == asked


@pytest.mark.usefixtures("small")
def test_confirming_asks_the_sealed_questions_after_everything_else(root: Path) -> None:
    bench = Bench(root)

    def opened() -> list[Case]:
        bench.asked.append(("the keys", None))
        return _questions("")

    report = m7_evaluate.confirm(bench, opened, prompts=EVERY)
    asked = bench.asked.index(("the keys", None))
    assert {repo for repo, _ in bench.asked[:asked]} == {"java", "optimus"} and len(bench.asked[asked + 1 :]) == 2
    assert report["verdict"] == "CLEAR GAIN" and "lower bound" in report["gates"]
    assert set(report["reach"]["within"]) == {"50", "100", "150", "requirements"} and report["reach"]["file_depth"]


@pytest.mark.usefixtures("small")
def test_a_row_the_larger_pack_drops_is_unsafe_unless_the_smaller_pack_was_sent(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = m7_evaluate.prepare
    retried = False

    def short(turn: Any, task: str, profile: Profile, extra: int = 0, held: Any = None) -> Prepared:
        prepared = real(turn, task, profile, extra, held)
        return replace(prepared, shown=prepared.shown[1:], retried=retried) if extra else prepared

    monkeypatch.setattr(m7_evaluate, "prepare", short)
    rows, _absent = m7_evaluate._ask(Bench(root), _questions())
    assert all(row["unsafe"] == ["dropped: src/shop/cart.py::save_cart"] for row in rows["haiku"]["E"].values())
    retried = True
    rows, _absent = m7_evaluate._ask(Bench(root), _questions())
    assert all(row["unsafe"] == [] and row["retried"] for row in rows["haiku"]["E"].values())


def test_the_stale_control_changes_and_hides_files_and_puts_them_back(root: Path) -> None:
    bench = Bench(root)
    before = {path: (root / path).read_bytes() for path in FILES}
    result = m7_evaluate.stale_control(bench.tree("java"), [TASK], bench.profiles["legacy"])
    assert result == {"ran": True, "wrong": []}
    assert {path: (root / path).read_bytes() for path in FILES} == before and not (root / ".gitignore").exists()


@pytest.mark.usefixtures("small")
def test_a_turn_without_an_index_answer_or_with_the_smaller_pack_is_a_fallback(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = Bench(root)
    session, legacy = bench.tree("java").session(), bench.profiles["legacy"]
    timed = m7_evaluate.timings(session, [TASK], legacy)
    assert len(timed["B"]["ms"]) == len(timed["E"]["ms"]) == 3 and (timed["B"]["fallbacks"], timed["E"]["fallbacks"]) == (0.0, 0.0)
    turn = session.turn()
    room = _bytes(m7_search.chat_request(turn, TASK, prepare(turn, TASK, legacy).text))
    timed = m7_evaluate.timings(session, [TASK], replace(legacy, usable_input=room))
    assert (timed["B"]["fallbacks"], timed["E"]["fallbacks"]) == (0.0, 1.0)

    def gone(_op: str, **_fields: Any) -> None:
        raise StorageUnavailableError("gone")

    monkeypatch.setattr(bench.index, "call", gone)
    timed = m7_evaluate.timings(session, [TASK], legacy)
    assert (timed["B"]["fallbacks"], timed["E"]["fallbacks"]) == (1.0, 1.0)


# --- custody -------------------------------------------------------------------------------------------------------------------


def _released(manifest: dict[str, Any], **frozen: Any) -> dict[str, Any]:
    """The manifest as it stands once something is frozen and the operator has released the sealed questions for exactly that."""
    plan = m7_evaluate.digest(doc_path(m7_evaluate.PLAN))
    fixed = {"setup": "E", "extra_signatures": 8192, "code": m7_evaluate.code(), "plan_sha256": plan, **frozen}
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
    other = _released(_manifest(tmp_path), extra_signatures=4096)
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
def ready(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A manifest whose stack is the small bench, so that everything around the measurement is what a real run uses."""

    class Stack(Bench):
        trees: list[Any] = []
        sampled: list[Any] = []

        def __init__(self, *_parts: Any) -> None:
            super().__init__(root)

        def store(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(m7_evaluate, "Stack", Stack)
    monkeypatch.setattr(m1_scale, "_require_psutil", lambda: None)
    monkeypatch.setattr(m7_evaluate, "uncommitted", lambda _repository: "")
    monkeypatch.setattr(m7_evaluate, "CASES", {stage: {"optimus": 2} for stage in ("screen", "confirm")})
    monkeypatch.setattr(m7_evaluate, "SETUPS", {"B": 0, "E": 400})
    cart = [["symbol:src/shop/cart.py::save_cart"], ["symbol:src/shop/pricing.py::list_price"]]
    keys = {
        name: _bundle(tmp_path, name, _key(n, question=TASK, evidence=cart)) for n, name in enumerate(("spent", "development"), start=1)
    }
    path = tmp_path / "manifest.json"
    plan = m7_evaluate.digest(doc_path(m7_evaluate.PLAN))
    manifest = {"report": str(tmp_path / "search.json"), "sources": {}, "keys": keys, "plan_sha256": plan}
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _screen(manifest: Path) -> dict[str, Any]:
    assert m7_evaluate.main(["--phase", "screen", "--manifest", str(manifest)]) == 0
    return json.loads(manifest.read_text(encoding="utf-8"))


def test_only_a_clear_gain_is_frozen_and_every_attempt_is_kept(
    ready: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    frozen = _screen(ready)["frozen"]
    assert (frozen["setup"], frozen["extra_signatures"]) == ("E", 400)
    assert frozen["code"] == m7_evaluate.code() and frozen["plan_sha256"] == m7_evaluate.digest(doc_path(m7_evaluate.PLAN))
    said = capsys.readouterr().out
    assert "CLEAR GAIN" in said and m7_evaluate.identity(frozen) in said  # what a release has to name
    monkeypatch.setattr(m7_evaluate, "SETUPS", {"B": 0, "E": 0})
    assert "frozen" not in _screen(ready)  # a miss leaves nothing an earlier run froze
    assert "NO CLEAR GAIN" in capsys.readouterr().out
    first, second = _attempts(ready)
    assert first["state"] == second["state"] == "complete" and first["result"]["verdict"] == "CLEAR GAIN"
    assert first["code"] == m7_evaluate.code() and first["outside_connections"] == []
    assert TASK not in (ready.parent / "search.json").read_text(encoding="utf-8")


def test_a_run_that_reached_for_another_machine_freezes_nothing(
    ready: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = m7_evaluate.screen

    def reaching(*parts: Any, **how: Any) -> Any:
        with pytest.raises(PermissionError):  # as a caller that takes the refusal for an ordinary fault
            socket.create_connection(("192.0.2.1", 443), timeout=5)
        return real(*parts, **how)

    monkeypatch.setattr(m7_evaluate, "screen", reaching)
    assert "frozen" not in _screen(ready)
    assert _attempts(ready)[0]["result"]["verdict"] == "INCONCLUSIVE" and "INCONCLUSIVE" in capsys.readouterr().out


def test_a_failed_attempt_says_why_and_freezes_nothing(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_parts: Any, **_how: Any) -> None:
        raise RuntimeError("the store went away")

    monkeypatch.setattr(m7_evaluate, "screen", broken)
    with pytest.raises(RuntimeError):
        _screen(ready)
    [attempt] = _attempts(ready)
    assert (attempt["state"], attempt["error"]) == ("failed", "RuntimeError: the store went away")
    assert "frozen" not in json.loads(ready.read_text(encoding="utf-8"))


@pytest.fixture
def released(ready: Path) -> Path:
    manifest = json.loads(ready.read_text(encoding="utf-8"))
    cart = [["symbol:src/shop/cart.py::save_cart"], ["symbol:src/shop/pricing.py::list_price"]]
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


def test_memory_can_be_measured_after_the_opening_and_reads_no_sealed_question(
    released: Path, key_reads: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _confirm(released) == 0
    before = released.read_bytes(), _attempts(released), len(key_reads)
    assert m7_evaluate.main(["--phase", "memory", "--manifest", str(released)]) == 0
    assert "memory: 0.0 (limit 192.0)\nPASS" in capsys.readouterr().out
    *earlier, last = _attempts(released)
    assert (released.read_bytes(), earlier, len(key_reads)) == before
    assert (last["phase"], last["state"], "opened" in last) == ("memory", "complete", False)


def test_an_opening_by_another_run_in_the_meantime_is_respected(
    released: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = m7_evaluate._resources
    other = {"id": "another", "phase": "confirm", "state": "started", "opened": "2026-12-26T00:00:00+00:00"}

    def meanwhile(*parts: Any, **how: Any) -> Any:
        report = json.loads((released.parent / "search.json").read_text(encoding="utf-8"))
        report["attempts"].insert(0, other)
        (released.parent / "search.json").write_text(json.dumps(report), encoding="utf-8")
        return real(*parts, **how)

    monkeypatch.setattr(m7_evaluate, "_resources", meanwhile)
    for _again in range(2):  # and it stays on record beside this run's own attempt
        with pytest.raises(m7_evaluate.Refused, match="already opened"):
            _confirm(released)
    assert key_reads == [] and [attempt for attempt in _attempts(released) if "opened" in attempt] == [other]
