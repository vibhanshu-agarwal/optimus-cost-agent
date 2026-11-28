"""#289 (Bundle L): approval records up to 6,400 bytes, stored as at most five bounded parts. Fake keyring only."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from optimus.acp import launch_approvals
from optimus.acp.launch_approvals import (
    MAX_APPROVAL_RECORD_BYTES,
    ApprovalError,
    DurableWriteIntent,
    serialize_approval_record,
)
from tests.unit.acp.test_launch_approvals_multipart import (
    _HMAC_KEY,
    _SERVICE,
    WindowsLimitKeyring,
    _Crash,
    _CredWriteError,
    _fail_on,
    _manifest,
    _part_keys,
    _record,
    _signed_manifest,
    _store,
)


def _parts(keyring: WindowsLimitKeyring, key: str) -> list[str]:
    manifest = _manifest(keyring, key)
    return [keyring.get_password(_SERVICE, f"{key}#{manifest['generation']}:{i}") for i in range(len(manifest["part_lengths"]))]


def test_the_policy_limit_is_6400_bytes() -> None:
    assert MAX_APPROVAL_RECORD_BYTES == 6400


@pytest.mark.parametrize(
    ("chars", "parts"),
    [(1280, 0), (1281, 2), (2560, 2), (2561, 3), (3840, 3), (3841, 4), (5120, 4), (5121, 5), (6400, 5)],
)
@pytest.mark.parametrize("mode", ["durable", "one-shot"])
def test_a_record_is_split_into_the_fewest_even_parts_and_reads_back(tmp_path: Path, chars: int, parts: int, mode: str) -> None:
    keyring = WindowsLimitKeyring()  # refuses any value over 2,560 UTF-16-LE bytes, like CredWrite
    record = _record(chars, mode=mode)
    store = _store(tmp_path, keyring)
    if mode == "durable":
        store.write_durable(record)
        key = f"durable:{record.workspace_digest}"
        assert store.read_durable(record.workspace_digest) == record
    else:
        handle = store.write_one_shot(record, b"\x05" * 32)
        key = f"oneshot:{handle}"
    assert len(_part_keys(keyring, key)) == parts
    if parts:
        lengths = [len(part) for part in _parts(keyring, key)]
        assert sum(lengths) == chars and max(lengths) - min(lengths) <= 1
    if mode == "one-shot":
        assert store.consume_one_shot(handle, record.security_snapshot_digest) == record
        assert keyring.keys() == {"hmac_integrity_key"} or keyring.keys() == set()


def test_one_byte_over_the_limit_is_refused_with_the_bound_setting_names(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    with pytest.raises(ApprovalError) as refused:
        _store(tmp_path, keyring).write_durable(_record(6401))
    assert refused.value.code == "RECORD_TOO_LARGE"
    assert "6401 bytes exceeds 6400" in refused.value.detail and "OPTIMUS_LOCAL_GATEWAY_BASE_URL" in refused.value.detail
    assert "http://" not in refused.value.detail  # names only, never values
    assert not keyring.keys() - {"hmac_integrity_key"}


def test_a_two_part_record_written_before_this_change_still_reads(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    record = _record(1700)
    key = f"durable:{record.workspace_digest}"
    payload = serialize_approval_record(record)
    halves = [payload[: len(payload) // 2], payload[len(payload) // 2 :]]  # PR #435's split
    keyring.set_password(_SERVICE, key, _signed_manifest(key, halves))
    for index, half in enumerate(halves):
        keyring.set_password(_SERVICE, f"{key}#{'f' * 32}:{index}", half)
    assert _store(tmp_path, keyring).read_durable(record.workspace_digest) == record


def _five_part(tmp_path: Path):
    keyring = WindowsLimitKeyring()
    record = _record(6000)
    _store(tmp_path, keyring).write_durable(record)
    key = f"durable:{record.workspace_digest}"
    generation = _manifest(keyring, key)["generation"]
    return keyring, record, key, generation


def _sign(key: str, parts: list[str], generation: str, *, part_lengths: list[int] | None = None) -> str:
    """A correctly signed manifest over arbitrary parts, as only a holder of the store key could write."""
    body = {
        "approval_parts": 1,
        "generation": generation,
        "legacy_source_digest": None,
        "part_lengths": part_lengths if part_lengths is not None else [len(part) for part in parts],
        "payload_sha256": hashlib.sha256("".join(parts).encode("utf-8")).hexdigest(),
        "workspace_digest": "a" * 64,
    }
    body["manifest_hmac"] = launch_approvals._manifest_hmac(body, publication_key=key, hmac_key=_HMAC_KEY)
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


@pytest.mark.parametrize("damage", ["missing", "swapped", "mixed-generation", "truncated", "six-lengths", "four-lengths"])
def test_a_damaged_multipart_record_fails_closed(tmp_path: Path, damage: str) -> None:
    keyring, record, key, generation = _five_part(tmp_path)

    def name(index: int) -> str:
        return f"{key}#{generation}:{index}"

    parts = [keyring.get_password(_SERVICE, name(i)) for i in range(5)]
    if damage == "missing":
        keyring.delete_password(_SERVICE, name(3))
    elif damage == "swapped":
        keyring.set_password(_SERVICE, name(1), parts[2])
        keyring.set_password(_SERVICE, name(2), parts[1])
    elif damage == "mixed-generation":  # a same-index part of another publication of the same size
        other = _record(6000, digest="c" * 64)
        _store(tmp_path, keyring).write_durable(other)
        other_key = f"durable:{'c' * 64}"
        other_generation = _manifest(keyring, other_key)["generation"]
        keyring.set_password(_SERVICE, name(2), keyring.get_password(_SERVICE, f"{other_key}#{other_generation}:2"))
    elif damage == "truncated":
        keyring.set_password(_SERVICE, name(4), parts[4][:-1])
    elif damage == "six-lengths":
        keyring.set_password(_SERVICE, key, _sign(key, parts, generation, part_lengths=[len(p) for p in parts] + [1]))
    else:
        keyring.set_password(_SERVICE, key, _sign(key, parts[:4], generation))
    with pytest.raises(ApprovalError) as refused:
        _store(tmp_path, keyring).read_durable(record.workspace_digest)
    assert refused.value.code in {"RECORD_CORRUPT", "INTEGRITY_FAILURE"}


def test_an_unreferenced_extra_part_index_is_ignored(tmp_path: Path) -> None:
    keyring, record, key, generation = _five_part(tmp_path)
    keyring.set_password(_SERVICE, f"{key}#{generation}:5", "x" * 10)
    assert _store(tmp_path, keyring).read_durable(record.workspace_digest) == record


def _intent(**overrides) -> dict:
    base = asdict(DurableWriteIntent("a" * 64, "b" * 64, "appr_" + "0" * 24, "c" * 64, "d" * 32, ("e" * 64,) * 2, "f" * 64))
    base.update(overrides)
    base["part_digests"] = list(base["part_digests"])
    return base


@pytest.mark.parametrize("count", [0, 2, 3, 4, 5])
def test_scoped_receipts_accept_inline_or_two_to_five_part_digests(tmp_path: Path, count: int) -> None:
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(_intent(part_digests=("e" * 64,) * count, generation=None if count == 0 else "d" * 32)))
    assert len(DurableWriteIntent.read(path).part_digests) == count


@pytest.mark.parametrize("count", [1, 6])
def test_scoped_receipts_refuse_one_or_six_part_digests(tmp_path: Path, count: int) -> None:
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(_intent(part_digests=("e" * 64,) * count)))
    with pytest.raises(ApprovalError) as refused:
        DurableWriteIntent.read(path)
    assert refused.value.code == "APPROVAL_INTENT_INVALID"


def test_a_scoped_five_part_publication_verifies_and_revokes_exactly(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    record = replace(_record(6000, digest="a" * 64))
    store = _store(tmp_path, keyring)
    written: list[DurableWriteIntent] = []
    intent = store.publish_durable_if_absent(record, "b" * 64, written.append)
    assert intent == written[0] and len(intent.part_digests) == 5
    assert store.read_exact_durable("a" * 64, "b" * 64, record.approval_id, intent.record_digest) == record
    assert store.revoke_exact_durable(intent) is True
    assert not keyring.keys() - {"hmac_integrity_key"}


@pytest.mark.parametrize("chars", [2000, 6000], ids=["two-part-as-before", "five-part"])
def test_a_signed_receipt_round_trips_through_its_file_and_revokes_exactly(tmp_path: Path, chars: int) -> None:
    keyring = WindowsLimitKeyring()
    record = _record(chars, digest="a" * 64)
    store = _store(tmp_path, keyring)
    receipt = tmp_path / "receipt.json"
    store.publish_durable_if_absent(record, "b" * 64, lambda intent: intent.persist(receipt))

    intent = DurableWriteIntent.read(receipt)
    store.verify_intent(intent)
    assert len(intent.part_digests) == (2 if chars <= 2560 else 5)
    assert store.read_exact_durable("a" * 64, "b" * 64, record.approval_id, intent.record_digest) == record
    assert store.revoke_exact_durable(intent) is True
    assert not keyring.keys() - {"hmac_integrity_key"}


def test_exact_revoke_refuses_a_receipt_whose_part_count_disagrees_with_the_manifest(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    record = _record(6000, digest="a" * 64)
    store = _store(tmp_path, keyring)
    intent = store.publish_durable_if_absent(record, "b" * 64, lambda _intent: None)
    short = replace(intent, part_digests=intent.part_digests[:4], signature="")
    short = replace(short, signature=store._intent_signature(short))
    before = dict(keyring._store)

    with pytest.raises(ApprovalError) as refused:
        store.revoke_exact_durable(short)

    assert refused.value.code == "APPROVAL_RECORD_MISMATCH"
    assert keyring._store == before


def test_a_failed_five_part_replacement_keeps_the_previous_approval_and_removes_its_parts(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    previous = _record(1700)
    _store(tmp_path, keyring).write_durable(previous)
    key = f"durable:{previous.workspace_digest}"
    previous_parts = _part_keys(keyring, key)
    _fail_on(keyring, "set", lambda k: k == key, error=_CredWriteError())

    with pytest.raises(ApprovalError):
        _store(tmp_path, keyring).write_durable(_record(6000))

    keyring.hook = None
    assert _store(tmp_path, keyring).read_durable(previous.workspace_digest) == previous
    assert _part_keys(keyring, key) == previous_parts


def test_an_interrupted_five_part_publication_is_cleaned_up_by_its_receipt(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    record = _record(6000, digest="a" * 64)
    receipt = tmp_path / "receipt.json"
    key = "durable:" + "a" * 64
    _fail_on(keyring, "set", lambda k: k == key, error=_Crash())  # parts written, then the process dies

    with pytest.raises(_Crash):
        _store(tmp_path, keyring).publish_durable_if_absent(record, "b" * 64, lambda intent: intent.persist(receipt))

    keyring.hook = None
    assert len(_part_keys(keyring, key)) == 5 and keyring.get_password(_SERVICE, key) is None
    store = _store(tmp_path, keyring)
    assert store.revoke_exact_durable(DurableWriteIntent.read(receipt)) is True
    assert not keyring.keys() - {"hmac_integrity_key"}


def test_a_receipt_and_publication_in_the_pre_change_shape_still_verify_and_revoke(tmp_path: Path) -> None:
    """Round 2 finding 2: within the old 1,800-byte cap, written exactly as PR #435 wrote it (two halves, a two-digest
    receipt signed with the unchanged intent signature), and persisted to a file before this build reads it."""
    keyring = WindowsLimitKeyring()
    store = _store(tmp_path, keyring)
    record = _record(1700, digest="a" * 64)
    assert len(serialize_approval_record(record)) <= 1800
    key = "durable:" + "a" * 64
    payload = serialize_approval_record(record)
    halves = [payload[: len(payload) // 2], payload[len(payload) // 2 :]]
    generation = "1" * 32
    for index, half in enumerate(halves):
        keyring.set_password(_SERVICE, f"{key}#{generation}:{index}", half)
    keyring.set_password(_SERVICE, key, _sign(key, halves, generation))
    old = DurableWriteIntent(
        "a" * 64, "b" * 64, record.approval_id, hashlib.sha256(payload.encode()).hexdigest(), generation,
        tuple(hashlib.sha256(half.encode()).hexdigest() for half in halves), "",
    )
    old = replace(old, signature=store._intent_signature(old))
    receipt = tmp_path / "receipt.json"
    old.persist(receipt)

    intent = DurableWriteIntent.read(receipt)
    store.verify_intent(intent)
    assert store.read_exact_durable("a" * 64, "b" * 64, record.approval_id, intent.record_digest) == record
    assert store.revoke_exact_durable(intent) is True
    assert not keyring.keys() - {"hmac_integrity_key"}
