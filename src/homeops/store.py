"""Persistent store: household data, hash-chained audit log, approvals, scopes.

All state lives under ``HOMEOPS_DATA_DIR`` (default ``./data``). The audit log
is append-only JSONL where each entry carries the SHA-256 of the previous
entry, making tampering evident. ``verify_chain()`` replays the file.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import threading
import time
import uuid
from collections import deque
from operator import index
from pathlib import Path
from typing import TextIO

# ---------------------------------------------------------------------------
# Scopes: every tool declares the scope(s) it needs; the server enforces them.
# ---------------------------------------------------------------------------

TOOL_SCOPES: dict[str, list[str]] = {
    "calendar_list_events": ["calendar:read"],
    "calendar_add_event": ["calendar:write"],
    "calendar_delete_event": ["calendar:write"],
    "chores_list": ["chores:read"],
    "chores_assign": ["chores:write"],
    "chores_complete": ["chores:write"],
    "grocery_list": ["grocery:read"],
    "grocery_add_item": ["grocery:write"],
    "grocery_remove_item": ["grocery:write"],
    "school_get_schedule": ["school:read"],
    "school_get_bus": ["school:read"],
    "household_briefing": ["briefing:read"],
    "approvals_list_pending": ["approvals:read"],
    "approvals_decide": ["approvals:write"],
    "audit_get_log": ["audit:read"],
    "permissions_get_scopes": [],
}

ALL_SCOPES = sorted({s for scopes in TOOL_SCOPES.values() for s in scopes})


def granted_scopes() -> set[str]:
    """Scopes granted to the calling skill (env override for least-privilege)."""
    raw = os.environ.get("HOMEOPS_SCOPES")
    if raw is None:
        return set(ALL_SCOPES)  # demo default: full grant
    return {s.strip() for s in raw.split(",") if s.strip()}


def check_scopes(tool: str) -> tuple[bool, list[str]]:
    required = TOOL_SCOPES.get(tool, [])
    granted = granted_scopes()
    missing = [s for s in required if s not in granted]
    return (len(missing) == 0, missing)


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

SEED_PATH = Path(__file__).resolve().parent.parent.parent / "sample_data" / "household.json"


def _data_dir() -> Path:
    d = Path(os.environ.get("HOMEOPS_DATA_DIR", Path.cwd() / "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


class Store:
    """Household state + audit log + approval queue, persisted as JSON/JSONL."""

    def __init__(self, data_dir: Path | None = None):
        self.dir = Path(data_dir) if data_dir else _data_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self._state_file = self.dir / "state.json"
        self._audit_file = self.dir / "audit.jsonl"
        self._approvals_file = self.dir / "approvals.json"
        self._audit_lock = threading.Lock()
        self._audit_tail: tuple[tuple[int, int, int, int], int, str] | None = None
        if not self._state_file.exists():
            seed = json.loads(SEED_PATH.read_text())
            self._state_file.write_text(json.dumps(seed, indent=2))
        if not self._approvals_file.exists():
            self._approvals_file.write_text(json.dumps({"pending": {}}))

    # -- state ------------------------------------------------------------
    def load(self) -> dict:
        return json.loads(self._state_file.read_text())

    def save(self, state: dict) -> None:
        self._state_file.write_text(json.dumps(state, indent=2))

    def mutate(self, fn) -> dict:
        state = self.load()
        fn(state)
        self.save(state)
        return state

    # -- audit ------------------------------------------------------------
    @staticmethod
    def _audit_version(f: TextIO) -> tuple[int, int, int, int]:
        stat = os.fstat(f.fileno())
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    @staticmethod
    def _scan_audit_tail(f: TextIO) -> tuple[int, str, bool]:
        count = 0
        last = None
        raw = ""
        f.seek(0)
        for raw in f:
            line = raw.strip()
            if line:
                count += 1
                last = line
        prev = json.loads(last)["entry_hash"] if last else "GENESIS"
        return count, prev, not raw or raw.endswith("\n")

    def audit(self, tool: str, args: dict, result_summary: str,
              scopes: list[str], approval_id: str | None = None) -> dict:
        with self._audit_lock:
            cached, self._audit_tail = self._audit_tail, None
            with self._audit_file.open("a+") as f:
                version = self._audit_version(f)
                if cached is not None and cached[0] == version:
                    _, count, prev = cached
                    complete = True
                else:
                    count, prev, complete = self._scan_audit_tail(f)
                    complete = complete and self._audit_version(f) == version
                entry = {
                    "seq": count + 1,
                    "ts": time.time(),
                    "tool": tool,
                    "args": _redact(args),
                    "result_summary": result_summary,
                    "scopes": scopes,
                    "approval_id": approval_id,
                    "prev_hash": prev,
                }
                payload = json.dumps(entry, sort_keys=True)
                entry["entry_hash"] = hashlib.sha256((prev + payload).encode()).hexdigest()
                row = json.dumps(entry)
                f.write(row + "\n")
                f.flush()
                updated = self._audit_version(f)
                expected_size = version[2] + len((row + os.linesep).encode(f.encoding))
            if complete and updated[2] == expected_size:
                self._audit_tail = updated, count + 1, entry["entry_hash"]
            return entry

    def get_audit(self, limit: int = 50) -> list[dict]:
        return self._read_audit(limit, verify=False)[2]

    def verify_and_read_audit(self, limit: int = 50) -> tuple[bool, int, list[dict]]:
        """Verify the full chain and collect the requested entries in one pass."""
        return self._read_audit(limit, verify=True)

    def _read_audit(self, limit: int, *, verify: bool) -> tuple[bool, int, list[dict]]:
        try:
            f = self._audit_file.open()
        except FileNotFoundError:
            return True, 0, []
        valid, checked, prev = True, 0, "GENESIS"
        with f:
            tail = limit is not None and limit > 0
            entries = deque(maxlen=min(index(limit), sys.maxsize)) if tail else []
            for line in f:
                if not line.strip():
                    continue
                entry = json.loads(line)
                if verify and valid:
                    valid = _audit_entry_valid(entry, prev)
                    if valid:
                        checked += 1
                        prev = entry["entry_hash"]
                entries.append(entry)
        return valid, checked, list(entries) if tail else entries[-limit:]

    def verify_chain(self) -> tuple[bool, int]:
        """Replay the hash chain. Returns (ok, entries_checked)."""
        prev = "GENESIS"
        n = 0
        if not self._audit_file.exists():
            return True, 0
        with self._audit_file.open() as f:
            for line in f:
                if not line.strip():
                    continue
                entry = json.loads(line)
                if not _audit_entry_valid(entry, prev):
                    return False, n
                prev = entry["entry_hash"]
                n += 1
        return True, n

    # -- approvals ----------------------------------------------------------
    def _load_approvals(self) -> dict:
        return json.loads(self._approvals_file.read_text())

    def _save_approvals(self, data: dict) -> None:
        self._approvals_file.write_text(json.dumps(data, indent=2))

    def request_approval(self, tool: str, args: dict, reason: str) -> dict:
        data = self._load_approvals()
        approval_id = "apr_" + uuid.uuid4().hex[:8]
        data["pending"][approval_id] = {
            "id": approval_id,
            "tool": tool,
            "args": args,
            "reason": reason,
            "ts": time.time(),
            "status": "pending",
        }
        self._save_approvals(data)
        return data["pending"][approval_id]

    def list_pending(self) -> list[dict]:
        data = self._load_approvals()
        return [a for a in data["pending"].values() if a["status"] == "pending"]

    def decide(self, approval_id: str, decision: str, decided_by: str = "user") -> dict | None:
        data = self._load_approvals()
        item = data["pending"].get(approval_id)
        if item is None or item["status"] != "pending":
            return None
        item["status"] = "approved" if decision == "approve" else "denied"
        item["decided_by"] = decided_by
        item["decided_ts"] = time.time()
        self._save_approvals(data)
        return item

    def reset(self) -> None:
        """Restore seed data (used by tests/demos). Clears state, approvals, audit."""
        seed = json.loads(SEED_PATH.read_text())
        self._state_file.write_text(json.dumps(seed, indent=2))
        self._approvals_file.write_text(json.dumps({"pending": {}}))
        with self._audit_lock:
            self._audit_tail = None
            self._audit_file.unlink(missing_ok=True)


def _audit_entry_valid(entry: dict, prev: str) -> bool:
    fields = entry.copy()
    digest = fields.pop("entry_hash")
    payload = json.dumps(fields, sort_keys=True)
    return (fields.get("prev_hash") == prev
            and hashlib.sha256((prev + payload).encode()).hexdigest() == digest)


def _redact(args: dict) -> dict:
    """Deep-copy args; nothing sensitive is stored in this demo, hook for PII."""
    return copy.deepcopy(args)
