"""Audit log persistence and integrity."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from homeops.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


def append(store, index=0):
    return store.audit("grocery_list", {"index": index}, "ok", ["grocery:read"])


@pytest.mark.parametrize(("limit", "expected"), [
    (1, [4]),
    (2, [3, 4]),
    (0, [1, 2, 3, 4]),
    (-1, [2, 3, 4]),
    (-4, []),
    (-10, []),
    (10, [1, 2, 3, 4]),
    (10**100, [1, 2, 3, 4]),
])
def test_audit_limits_and_order(store, limit, expected):
    entries = [append(store, index) for index in range(4)]
    wanted = [entries[index - 1] for index in expected]

    assert store.get_audit(limit) == wanted
    assert store.verify_and_read_audit(limit) == (True, 4, wanted)


def test_missing_empty_and_none_limit(store):
    path = store.dir / "audit.jsonl"
    assert store.verify_chain() == (True, 0)
    assert store.verify_and_read_audit(None) == (True, 0, [])
    assert store.get_audit(None) == []
    assert not path.exists()

    path.touch()
    assert store.verify_and_read_audit(1) == (True, 0, [])
    with pytest.raises(TypeError):
        store.verify_and_read_audit(None)
    with pytest.raises(TypeError):
        store.get_audit(None)
    first = append(store)
    assert first["seq"] == 1
    assert first["prev_hash"] == "GENESIS"
    with pytest.raises(TypeError):
        store.verify_and_read_audit(None)
    with pytest.raises(TypeError):
        store.get_audit(None)


def test_tamper_outside_returned_tail_is_detected(store):
    entries = [append(store, index) for index in range(4)]
    path = store.dir / "audit.jsonl"
    rows = path.read_text().splitlines(keepends=True)
    tampered = json.loads(rows[1])
    tampered["args"]["index"] = -1
    rows[1] = json.dumps(tampered) + "\n"
    path.write_text("".join(rows))

    assert store.verify_chain() == (False, 1)
    assert store.verify_and_read_audit(1) == (False, 1, entries[-1:])
    assert store.get_audit(0)[1] == tampered


def test_concurrent_appends_keep_one_chain(store):
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda index: append(store, index), range(128)))

    valid, checked, entries = store.verify_and_read_audit(0)
    assert (valid, checked) == (True, 128)
    assert [entry["seq"] for entry in entries] == list(range(1, 129))
    assert {entry["args"]["index"] for entry in entries} == set(range(128))
    assert [entry["prev_hash"] for entry in entries] == [
        "GENESIS", *(entry["entry_hash"] for entry in entries[:-1])
    ]


def test_warm_appends_skip_scanning_until_an_external_edit(store, monkeypatch):
    path = store.dir / "audit.jsonl"
    scan = store._scan_audit_tail
    scans = []

    def track_scan(file):
        scans.append(file.name)
        return scan(file)

    monkeypatch.setattr(store, "_scan_audit_tail", track_scan)
    first = append(store)
    second = append(store)
    assert second["prev_hash"] == first["entry_hash"]
    assert len(scans) == 1

    before = path.stat()
    rows = path.read_text().splitlines(keepends=True)
    edited = json.loads(rows[-1])
    edited["seq"] = 9
    edited["entry_hash"] = "a" * 64
    rows[-1] = json.dumps(edited) + "\n"
    path.write_text("".join(rows))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    assert path.stat().st_size == before.st_size

    third = append(store)
    assert third["seq"] == 3
    assert third["prev_hash"] == edited["entry_hash"]
    assert len(scans) == 2


def test_external_replacement_truncation_and_append(store):
    first = append(store)
    path = store.dir / "audit.jsonl"
    before = path.stat()
    replacement = path.with_suffix(".new")
    replacement_hash = "b" * 64
    replacement.write_text(json.dumps({**first, "entry_hash": replacement_hash}) + "\n")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(path)
    assert path.stat().st_ino != before.st_ino
    assert path.stat().st_size == before.st_size
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert append(store)["prev_hash"] == replacement_hash

    path.write_text("")
    fresh = append(store)
    assert fresh["seq"] == 1
    assert fresh["prev_hash"] == "GENESIS"
    with path.open("a") as file:
        file.write("\n \t\n")
    external = append(Store(store.dir))
    last = append(store)
    assert last["seq"] == 3
    assert last["prev_hash"] == external["entry_hash"]
    assert store.verify_and_read_audit(0) == (True, 3, [fresh, external, last])


@pytest.mark.parametrize("external", [False, True])
def test_reset_invalidates_audit_tail(store, external):
    append(store)
    append(store)
    resetter = Store(store.dir) if external else store
    resetter.reset()

    assert store.verify_and_read_audit() == (True, 0, [])
    first = append(store)
    assert first["seq"] == 1
    assert first["prev_hash"] == "GENESIS"
    assert store.verify_and_read_audit() == (True, 1, [first])
