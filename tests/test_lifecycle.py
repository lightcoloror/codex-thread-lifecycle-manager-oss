import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path

from lifecycle_manager import digest, main, plan, recovery_key, runtime_state, unique_fields

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "interruption.json"


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.batch = json.loads(SAMPLE.read_text("utf-8"))
        self.rows = self.batch["candidates"]

    def state(self, index=0, prior=None):
        report = plan({**self.batch, "candidates": [self.rows[index]]}, prior)
        return report["decisions"][0]["recovery_state"]

    def test_seven_distinct_outcomes_and_one_handoff(self):
        original = deepcopy(self.batch)
        report = plan(self.batch)
        self.assertEqual(original, self.batch)
        self.assertEqual(
            report["counts"],
            dict.fromkeys(
                [
                    "needs_recovery",
                    "skip_running",
                    "already_proposed",
                    "verified_recovered",
                    "historical_outside_window",
                    "skip_continuation_owner",
                    "insufficient_evidence",
                ],
                1,
            ),
        )
        self.assertEqual(len(report["proposals"]), 1)
        self.assertEqual(report["proposals"][0]["resume_checkpoint"], "scan-3")
        self.assertEqual(report["actions_performed"], [])

    def test_repeated_replay_never_turns_a_proposal_into_completion(self):
        result = plan(self.batch)
        for _ in range(3):
            result = plan(self.batch, result)
            self.assertEqual(result["proposals"], [])
            self.assertEqual(result["counts"]["verified_recovered"], 1)
            self.assertEqual(result["counts"]["already_proposed"], 2)

    def test_order_independent_deduplication(self):
        self.rows.append(deepcopy(self.rows[0]))
        first = plan(self.batch)
        self.rows.reverse()
        self.assertEqual(plan(self.batch), first)
        self.assertEqual(first["duplicates"], 1)
        self.assertEqual(len(first["proposals"]), 1)

    def test_conflicting_observations_are_rejected_in_either_order(self):
        self.rows.append({**self.rows[0], "execution_state": "active"})
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "Conflicting"):
                plan(self.batch)
            self.rows.reverse()

    def test_endpoints_are_inclusive_and_offsets_are_compared_as_instants(self):
        for instant in ("2025-01-01T09:00:00Z", "2025-01-01T10:10:00+01:00", "2025-01-01 09:05:00"):
            self.rows[0]["latest_turn"]["started_at"] = instant
            self.assertEqual(self.state(), "needs_recovery")
        self.rows[0]["latest_turn"]["started_at"] = "2025-01-01T09:10:01Z"
        self.assertEqual(self.state(), "historical_outside_window")

    def test_missing_turn_time_does_not_trigger_recovery(self):
        del self.rows[0]["latest_turn"]["started_at"]
        self.assertEqual(self.state(), "insufficient_evidence")

    def test_running_or_continued_takes_precedence_over_other_evidence(self):
        self.rows[3]["execution_state"] = "in_progress"
        self.assertEqual(self.state(3), "skip_running")
        self.rows[3]["continuation_owner"] = {"status": "confirmed_active"}
        self.assertEqual(self.state(3), "skip_continuation_owner")

    def test_runtime_dimensions_are_independent(self):
        self.rows[0].update(reachable=False, loading_state="loaded")
        state = runtime_state(self.rows[0])
        self.assertEqual(
            state,
            {"reachable": "unreachable", "loading_state": "loaded", "execution_state": "unknown"},
        )
        self.assertEqual(self.state(), "needs_recovery")
        self.rows[0]["execution_state"] = "completed"
        self.assertEqual(self.state(), "insufficient_evidence")

    def test_missing_or_changed_evidence_cannot_certify_recovery(self):
        receipt = self.rows[3]["recovery_receipts"][0]
        receipt["evidence"]["sha256"] = "changed"
        self.assertEqual(self.state(3), "needs_recovery")
        del receipt["evidence"]
        self.assertEqual(self.state(3), "needs_recovery")

    def test_verified_receipt_binds_all_ids_and_requires_a_real_boolean(self):
        evidence = self.rows[3]["recovery_receipts"][0]["evidence"]
        payload = evidence["payload"].copy()
        for k, v in (
            ("thread_id", "other"),
            ("crash_window_id", "old"),
            ("latest_turn_id", "old"),
            ("verification_passed", 1),
            ("status", "pending"),
        ):
            with self.subTest(field=k):
                evidence["payload"] = {**payload, k: v}
                evidence["sha256"] = digest(evidence["payload"])
                self.assertEqual(self.state(3), "needs_recovery")

    def test_receipt_with_contradictory_ids_rejected_even_with_valid_key(self):
        receipt = self.rows[2]["recovery_receipts"][0]
        receipt["idempotency_key"] = recovery_key("demo", "charlie", "turn-3")
        receipt["thread_id"] = "unrelated"
        self.assertEqual(self.state(2), "needs_recovery")

    def test_another_turn_is_a_separate_handoff(self):
        prior = plan(self.batch)
        self.rows[0]["latest_turn"]["id"] = "later"
        self.assertEqual(self.state(0, prior), "needs_recovery")

    def test_two_latest_turns_for_one_thread_are_ambiguous(self):
        later = deepcopy(self.rows[0])
        later["latest_turn"]["id"] = "later"
        self.rows.append(later)
        with self.assertRaisesRegex(ValueError, "Conflicting latest turns"):
            plan(self.batch)

    def test_equivalent_time_zones_do_not_create_new_proposals(self):
        prior = plan(self.batch)
        self.batch["crash_window"]["started_at"] = "2025-01-01T10:00:00+01:00"
        self.assertEqual(plan(self.batch, prior)["proposals"], [])

    def test_duplicate_json_fields_cannot_mask_active_work(self):
        raw = '{"latest_turn":{"status":"active","status":"interrupted"}}'
        with self.assertRaisesRegex(ValueError, "Duplicate JSON field"):
            json.loads(raw, object_pairs_hook=unique_fields)

    def test_invalid_or_ambiguous_identity(self):
        for bad in ("", None, "one|two", [], "../example"):
            self.rows[0]["thread_id"] = bad
            with self.assertRaises(ValueError):
                plan(self.batch)

    def test_prior_plan_requires_matching_key_and_window(self):
        previous = plan(self.batch)
        previous["decisions"][0]["idempotency_key"] = "changed"
        with self.assertRaises(ValueError):
            plan(self.batch, previous)
        previous = plan(self.batch)
        self.batch["crash_window"]["id"] = "another"
        with self.assertRaises(ValueError):
            plan(self.batch, previous)

    def test_invalid_window_or_malformed_input(self):
        self.batch["crash_window"]["started_at"] = "2026-01-01"
        for bad in [self.batch, None, {}, {"crash_window": []}]:
            with self.assertRaises(ValueError):
                plan(bad)

    def test_cli_does_not_echo_evidence_or_paths(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main([str(SAMPLE)]), 0)
        self.assertEqual(json.loads(out.getvalue()), plan(self.batch))
        for key in ("verification_passed", "sha256", SAMPLE.name):
            self.assertNotIn(key, out.getvalue())
        errors = io.StringIO()
        with self.assertRaises(SystemExit) as exc, redirect_stderr(errors):
            main([str(SAMPLE.with_suffix(".missing"))])
        self.assertEqual(exc.exception.code, 2)
        self.assertNotIn(SAMPLE.stem, errors.getvalue())
