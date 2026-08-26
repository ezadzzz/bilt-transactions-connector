"""Durable duplicate protection for sequential Empower uploads."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

from empower.models import CsvTransaction
from utils.errors import EmpowerError

SCHEMA_VERSION = 1
STATE_FILE = "state.json"
JOURNAL_FILE = "upload_journal.json"
ALLOWED_TRANSITIONS = {
    ("pending", "uploaded"),
    ("pending", "failed"),
    ("failed", "pending"),
}


def _decimal_text(value: Decimal) -> str:
    normalized = value.normalize()
    return "0" if normalized == 0 else format(normalized, "f")


def transaction_identity(transaction: CsvTransaction) -> str:
    if not transaction.card_id or not transaction.created_at:
        raise EmpowerError(
            f"Row {transaction.row_number} cannot be identified: cardId and createdAt are required."
        )
    canonical = json.dumps(
        {
            "amount": _decimal_text(transaction.amount),
            "card_id": transaction.card_id,
            "created_at": transaction.created_at,
            "currency": transaction.currency.strip(),
            "merchant": transaction.merchant,
            "type": transaction.transaction_type.strip(),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"fallback:v1:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def reconciliation_metadata(transaction: CsvTransaction) -> dict[str, str]:
    return {
        "card_id": transaction.card_id,
        "created_at": transaction.created_at,
        "merchant": transaction.merchant,
        "amount": _decimal_text(transaction.amount),
        "currency": transaction.currency.strip(),
        "type": transaction.transaction_type.strip(),
    }


def _read_json(path: Path) -> dict[str, Any]:
    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key {key!r}")
            result[key] = value
        return result

    try:
        payload = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=reject_duplicate_keys,
        )
    except (OSError, ValueError) as exc:
        raise EmpowerError(f"Could not read connector state {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise EmpowerError(f"Connector state {path} must contain a JSON object.")
    return payload


def _validate_transitions(identity: str, entry: dict[str, Any]) -> None:
    transitions = entry.get("transitions")
    if not isinstance(transitions, list) or not transitions:
        raise EmpowerError(f"Journal entry {identity} has invalid transitions.")

    states: list[str] = []
    for transition in transitions:
        if not isinstance(transition, dict):
            raise EmpowerError(f"Journal entry {identity} has invalid transitions.")
        state = transition.get("state")
        timestamp = transition.get("at")
        if state not in {"pending", "uploaded", "failed"} or not isinstance(timestamp, str) or not timestamp:
            raise EmpowerError(f"Journal entry {identity} has invalid transitions.")
        states.append(state)

    if states[0] != "pending":
        raise EmpowerError(f"Journal entry {identity} has an invalid initial transition.")
    if any(pair not in ALLOWED_TRANSITIONS for pair in zip(states, states[1:])):
        raise EmpowerError(f"Journal entry {identity} has an invalid transition sequence.")
    if entry.get("state") != states[-1]:
        raise EmpowerError(f"Journal entry {identity} state conflicts with its transitions.")


def load_journal(state_dir: Path) -> dict[str, Any]:
    if not state_dir.exists():
        return {"version": SCHEMA_VERSION, "entries": {}}
    if not state_dir.is_dir():
        raise EmpowerError(f"Connector state path is not a directory: {state_dir}")

    state_path = state_dir / STATE_FILE
    journal_path = state_dir / JOURNAL_FILE
    if not state_path.is_file() or not journal_path.is_file():
        raise EmpowerError(
            f"Established connector state is missing required files in {state_dir}."
        )

    state = _read_json(state_path)
    journal = _read_json(journal_path)
    if state.get("version") != SCHEMA_VERSION or set(state) != {"version"}:
        raise EmpowerError(f"Unsupported or malformed connector state version in {state_path}.")
    if journal.get("version") != SCHEMA_VERSION or set(journal) != {"version", "entries"}:
        raise EmpowerError(f"Unsupported or malformed journal schema in {journal_path}.")

    entries = journal.get("entries")
    if not isinstance(entries, dict):
        raise EmpowerError(f"Journal entries in {journal_path} must be an object.")
    for identity, raw_entry in entries.items():
        if not isinstance(identity, str) or not isinstance(raw_entry, dict):
            raise EmpowerError(f"Journal entry in {journal_path} is malformed.")
        if raw_entry.get("identity") != identity:
            raise EmpowerError(f"Journal entry {identity} conflicts with its identity.")
        metadata = raw_entry.get("metadata")
        if not isinstance(metadata, dict) or not all(
            isinstance(metadata.get(field), str)
            for field in ("card_id", "created_at", "merchant", "amount", "currency", "type")
        ):
            raise EmpowerError(f"Journal entry {identity} has invalid reconciliation metadata.")
        _validate_transitions(identity, raw_entry)
    return journal


def classify_journal(
    transactions: list[CsvTransaction],
    journal: dict[str, Any],
    *,
    retry_failed: bool,
) -> tuple[list[CsvTransaction], list[CsvTransaction], list[CsvTransaction]]:
    entries = journal["entries"]
    pending = [identity for identity, entry in entries.items() if entry["state"] == "pending"]
    if pending:
        raise EmpowerError(
            "Journal contains an ambiguous pending upload; reconcile it before starting new writes: "
            + ", ".join(pending)
        )

    candidates: list[CsvTransaction] = []
    duplicates: list[CsvTransaction] = []
    retryable: list[CsvTransaction] = []
    seen: dict[str, dict[str, str]] = {}
    for transaction in transactions:
        identity = transaction_identity(transaction)
        metadata = reconciliation_metadata(transaction)
        if identity in seen:
            if seen[identity] != metadata:
                raise EmpowerError(f"Conflicting rows share source identity {identity}.")
            duplicates.append(transaction)
            continue
        seen[identity] = metadata

        entry = entries.get(identity)
        if entry is None:
            candidates.append(transaction)
        elif entry["metadata"] != metadata:
            raise EmpowerError(f"Journal metadata conflicts for source identity {identity}.")
        elif entry["state"] == "uploaded":
            duplicates.append(transaction)
        elif retry_failed:
            candidates.append(transaction)
        else:
            retryable.append(transaction)
    return candidates, duplicates, retryable


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(f"{path.name}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as file_handle:
            json.dump(payload, file_handle, indent=2, sort_keys=True)
            file_handle.flush()
            os.fsync(file_handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def record_transition(
    state_dir: Path,
    journal: dict[str, Any],
    transaction: CsvTransaction,
    state: str,
) -> None:
    identity = transaction_identity(transaction)
    entries = journal["entries"]
    entry = entries.get(identity)
    if entry is None:
        if state != "pending":
            raise EmpowerError(f"Cannot record {state} before pending for {identity}.")
        entry = {
            "identity": identity,
            "metadata": reconciliation_metadata(transaction),
            "state": state,
            "transitions": [],
        }
        entries[identity] = entry
    else:
        previous = entry["state"]
        if (previous, state) not in ALLOWED_TRANSITIONS:
            raise EmpowerError(f"Invalid journal transition {previous} -> {state} for {identity}.")
        entry["state"] = state

    entry["transitions"].append({"state": state, "at": dt.datetime.now(dt.UTC).isoformat()})
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / STATE_FILE
    if not state_path.exists():
        _atomic_write(state_path, {"version": SCHEMA_VERSION})
    _atomic_write(state_dir / JOURNAL_FILE, journal)
