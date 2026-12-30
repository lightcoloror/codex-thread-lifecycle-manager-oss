"""Offline recovery decisions. No service clients, file references or execution hooks."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
REACHABILITY_STATES = {"confirmed", "unreachable", "unknown"}
LOADING_STATES = {"loaded", "loading", "not_loaded", "unknown"}
EXECUTION_STATES = {
    "active",
    "in_progress",
    "idle",
    "completed",
    "completed_with_unclosed",
    "interrupted",
    "unknown",
}


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def runtime_state(source: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep addressability, loading, and execution as independent evidence dimensions."""
    source = source or {}
    reachable = source.get("reachable", "unknown")
    if reachable is True:
        reachable = "confirmed"
    elif reachable is False:
        reachable = "unreachable"
    reachable = str(reachable).lower()
    loading = str(source.get("loading_state", "unknown")).lower()
    execution = str(source.get("execution_state", "unknown")).lower()
    return {
        "reachable": reachable if reachable in REACHABILITY_STATES else "unknown",
        "loading_state": loading if loading in LOADING_STATES else "unknown",
        "execution_state": execution if execution in EXECUTION_STATES else "unknown",
    }


def recovery_key(window_id: str, thread: str, turn: str) -> str:
    material = f"{window_id}|{thread}|{turn}".encode()
    return hashlib.sha256(material).hexdigest()


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Expected a short identifier")
    return value


def matches(receipt: dict, candidate: dict, window: dict, key: str) -> bool:
    ids = {
        "crash_window_id": window["id"],
        "thread_id": candidate["thread_id"],
        "latest_turn_id": candidate["latest_turn"]["id"],
    }
    # A valid key must not override contradictory identity fields.
    if any(k in receipt and receipt[k] != v for k, v in ids.items()):
        return False
    if "idempotency_key" in receipt:
        return receipt["idempotency_key"] == key
    return ids.items() <= receipt.items()


def digest(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verified_recovery_receipt(receipt: dict, candidate: dict, window: dict) -> bool:
    """Check internal consistency of an inline sample. This does not authenticate a writer."""
    evidence = receipt.get("evidence")
    if receipt.get("status") != "completed" or not isinstance(evidence, dict):
        return False
    payload = evidence.get("payload")
    return (
        isinstance(payload, dict)
        and payload.get("status") == "completed"
        and payload.get("verification_passed") is True
        and payload.get("thread_id") == candidate["thread_id"]
        and payload.get("latest_turn_id") == candidate["latest_turn"]["id"]
        and payload.get("crash_window_id") == window["id"]
        and evidence.get("sha256") == digest(payload)
    )


def _recovery_classification(
    candidate: dict[str, Any], window: dict[str, Any], prior_keys: set[str]
) -> tuple[str, str]:
    latest = candidate.get("latest_turn") or {}
    key = recovery_key(
        str(window.get("id", "")), str(candidate.get("thread_id", "")), str(latest.get("id", ""))
    )
    continuation = candidate.get("continuation_owner") or {}
    if continuation.get("status") == "confirmed_active":
        return "skip_continuation_owner", key
    if latest.get("status") in {"active", "inProgress", "in_progress"} or runtime_state(candidate)[
        "execution_state"
    ] in {"active", "in_progress"}:
        return "skip_running", key
    proposal_recorded = key in prior_keys
    for receipt in candidate.get("recovery_receipts") or []:
        if not isinstance(receipt, dict):
            continue
        if matches(receipt, candidate, window, key):
            if verified_recovery_receipt(receipt, candidate, window):
                return "verified_recovered", key
            if receipt.get("status") in {"proposal_recorded", "already_proposed"}:
                proposal_recorded = True
    if proposal_recorded:
        return "already_proposed", key
    if runtime_state(candidate)["execution_state"] in {"completed", "completed_with_unclosed"}:
        return "insufficient_evidence", key
    started = parse_time(latest.get("started_at"))
    window_start = parse_time(window.get("started_at"))
    window_end = parse_time(window.get("ended_at"))
    if (
        latest.get("status") in {"interrupted", "failed"}
        and started
        and window_start
        and window_end
    ):
        if started < window_start or started > window_end:
            return "historical_outside_window", key
        return "needs_recovery", key
    return "insufficient_evidence", key


def validate(candidate: Any) -> tuple[str, str]:
    if not isinstance(candidate, dict) or not isinstance(candidate.get("latest_turn"), dict):
        raise ValueError("Expected a candidate with a latest turn")
    latest = candidate["latest_turn"]
    if not isinstance(latest.get("status"), str):
        raise ValueError("Missing turn status")
    owner = candidate.get("continuation_owner", {})
    if not isinstance(owner, dict):
        raise ValueError("Invalid continuation state")
    if "resume_checkpoint" in candidate:
        identifier(candidate["resume_checkpoint"])
    receipts = candidate.get("recovery_receipts", [])
    if not isinstance(receipts, list) or not all(isinstance(r, dict) for r in receipts):
        raise ValueError("Expected an array of receipts")
    return identifier(candidate.get("thread_id")), identifier(latest.get("id"))


def prior_proposals(prior: dict | None, window: dict) -> set[str]:
    if prior is None:
        return set()
    if not isinstance(prior, dict) or prior.get("mode") != "proposal_only":
        raise ValueError("Expected a previous proposal plan")
    if prior.get("crash_window") != window:
        raise ValueError("Prior plan covers a different window")
    decisions = prior.get("decisions")
    if not isinstance(decisions, list):
        raise ValueError("Missing prior decisions")
    keys = set()
    for row in decisions:
        if not isinstance(row, dict):
            raise ValueError("Invalid prior decision")
        key = recovery_key(
            window["id"], identifier(row.get("thread_id")), identifier(row.get("latest_turn_id"))
        )
        if row.get("idempotency_key") != key:
            raise ValueError("Prior decision key mismatch")
        if row.get("recovery_state") in {
            "needs_recovery",
            "already_proposed",
            "verified_recovered",
        }:
            keys.add(key)
    return keys


def plan(batch: dict, prior: dict | None = None) -> dict:
    """Classify a frozen batch. Reject inconsistent duplicates before producing a handoff."""
    if not isinstance(batch, dict) or not isinstance(batch.get("crash_window"), dict):
        raise ValueError("Missing crash window")
    raw = batch["crash_window"]
    start, end = (parse_time(raw.get(field)) for field in ("started_at", "ended_at"))
    if not start or not end or start > end:
        raise ValueError("Invalid crash window")
    window = {
        "id": identifier(raw.get("id")),
        "started_at": start.astimezone(timezone.utc).isoformat(),
        "ended_at": end.astimezone(timezone.utc).isoformat(),
    }
    previous = prior_proposals(prior, window)
    candidates = batch.get("candidates")
    if not isinstance(candidates, list):
        raise ValueError("Missing candidates")
    unique, latest_by_thread = {}, {}
    for candidate in candidates:
        pair = validate(candidate)
        thread, turn = pair
        if latest_by_thread.setdefault(thread, turn) != turn:
            raise ValueError("Conflicting latest turns for the same thread")
        if pair in unique and digest(unique[pair]) != digest(candidate):
            raise ValueError("Conflicting observations for the same turn")
        unique[pair] = candidate

    decisions, proposals = [], []
    for (thread, turn), candidate in sorted(unique.items()):
        state, key = _recovery_classification(candidate, window, previous)
        row = {"thread_id": thread, "latest_turn_id": turn, "idempotency_key": key}
        decisions.append({**row, "recovery_state": state})
        if state == "needs_recovery":
            proposals.append(
                {
                    **row,
                    "resume_checkpoint": candidate.get("resume_checkpoint"),
                    "checks": [
                        "confirm_no_active_owner",
                        "inspect_partial_outputs",
                        "verify_checkpoint",
                    ],
                }
            )
    return {
        "mode": "proposal_only",
        "crash_window": window,
        "decisions": decisions,
        "proposals": proposals,
        "counts": dict(Counter(row["recovery_state"] for row in decisions)),
        "duplicates": len(candidates) - len(unique),
        "actions_performed": [],
    }


def unique_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON field")
        result[name] = value
    return result


def load_input(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Plan recovery for a synthetic JSON batch.")
    parser.add_argument("input", type=Path)
    parser.add_argument("--prior", type=Path, help="Optional previous output for the same window")
    args = parser.parse_args(argv)
    try:
        batch = load_input(args.input)
        prior = load_input(args.prior) if args.prior else None
        if args.prior and prior is None:
            raise ValueError("Empty prior plan")
        report = plan(batch, prior)
    except (OSError, ValueError, RecursionError, OverflowError):
        parser.error("Invalid batch or previous plan")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
