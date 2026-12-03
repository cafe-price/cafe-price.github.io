import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import schedule_gate as gate


def at(value):
    return datetime.fromisoformat(value).replace(tzinfo=gate.KST)


def report(start="2026-11-30T17:02", end="2026-11-30T18:00", run_id="42", **overrides):
    value = dict(mode="full_sweep", finished=True, stopReason="queue_complete",
                 total=525, examined=525, notAttempted=0, confirmed=390,
                 startedAt=gate.stamp(at(start)), finishedAt=gate.stamp(at(end)),
                 githubRunId=run_id)
    value.update(overrides)
    return value


class ScheduleGateTests(unittest.TestCase):
    def decision(self, now="2026-11-30T18:02", state=None, run=None, refresh=None,
                 event="schedule", track=False):
        return gate.decide(at(now), event, state or {}, run or {}, refresh or {}, track)

    def claimed(self, now="2026-11-30T17:02", run_id="42"):
        moment = at(now)
        return gate.claim({}, self.decision(now), moment, run_id)

    def test_slots_and_midnight_use_kst_and_previous_day(self):
        for timestamp, expected in [
            ("2026-12-01T00:01", "2026-11-30T22:00:00+09:00"),
            ("2026-12-01T06:59", "2026-11-30T22:00:00+09:00"),
            ("2026-12-01T07:00", "2026-12-01T07:00:00+09:00"),
            ("2026-12-01T16:59", "2026-12-01T12:00:00+09:00"),
            ("2026-12-01T17:00", "2026-12-01T17:00:00+09:00"),
        ]:
            self.assertEqual(self.decision(timestamp)["slot"], expected)
        self.assertEqual(gate.due_slot(datetime.fromisoformat("2026-12-01T08:00+00:00")),
                         at("2026-12-01T17:00"))

    def test_missing_slot_is_due_only_once_after_completion(self):
        state = self.claimed()
        self.assertFalse(self.decision(state=state)["run_collector"])
        state = gate.finish(state, report(), {}, at("2026-11-30T18:01"), "42")
        self.assertFalse(self.decision(state=state, run={"mode": "recovery_probe"})["run_collector"])
        self.assertTrue(self.decision("2026-11-30T22:00", state=state)["run_collector"])

    def test_complete_manual_full_sweep_bootstraps_without_525_confirmations(self):
        self.assertFalse(self.decision(run=report())["run_collector"])

    def test_run_started_before_slot_does_not_cover_new_slot(self):
        self.assertTrue(self.decision(run=report(start="2026-11-30T16:55"))["run_collector"])

    def test_partial_probe_failed_and_targeted_reports_do_not_cover_slot(self):
        variants = [dict(mode="daily"), dict(mode="recovery_probe"),
                    dict(mode="retry_unconfirmed"), dict(finished=False),
                    dict(stopReason="runtime_limit"), dict(notAttempted=1, examined=524),
                    dict(finishedAt="2026-12-01T18:00:00+09:00")]
        for variation in variants:
            with self.subTest(variation=variation):
                self.assertTrue(self.decision(run=report(**variation))["run_collector"])

    def test_orphan_reservation_covers_last_possible_request_and_midnight(self):
        state = self.claimed()
        claimed = next(iter(state["slots"].values()))
        self.assertEqual(claimed["retryAfter"], "2026-12-01T18:53:00+09:00")
        for moment in ("2026-11-30T17:22", "2026-11-30T22:07", "2026-12-01T17:22", "2026-12-01T21:52"):
            self.assertFalse(self.decision(moment, state=state)["run_collector"])
        self.assertTrue(self.decision("2026-12-01T22:07", state=state)["run_collector"])

    def test_matching_finished_report_releases_orphan_if_finalize_was_lost(self):
        state = self.claimed()
        self.assertTrue(self.decision("2026-11-30T22:07", state=state, run=report())["run_collector"])
        self.assertFalse(self.decision("2026-11-30T22:07", state=state, run=report(run_id="41"))["run_collector"])

    def test_completed_manual_report_is_remembered_before_probe_overwrites_it(self):
        state = gate.remember_complete({}, report(), at("2026-11-30T18:02"))
        self.assertFalse(self.decision(state=state, run={"mode": "recovery_probe"})["run_collector"])

    def test_recovered_completion_survives_next_claim_and_report_replacement(self):
        state = gate.remember_complete(self.claimed(), report(), at("2026-11-30T22:07"))
        decision = self.decision("2026-11-30T22:07", state=state)
        state = gate.claim(state, decision, at("2026-11-30T22:07"), "43")
        completed = report(start="2026-11-30T22:07", end="2026-11-30T23:00", run_id="43")
        state = gate.finish(state, completed, {}, at("2026-11-30T23:01"), "43")
        self.assertTrue(self.decision("2026-12-01T07:07", state=state)["run_collector"])

    def test_older_complete_report_does_not_erase_newer_claim(self):
        state = self.claimed("2026-11-30T18:05", "43")
        self.assertEqual(gate.remember_complete(state, report(), at("2026-11-30T18:07")), state)

    def test_previous_attempt_cannot_complete_or_release_same_id_rerun(self):
        decision = self.decision("2026-11-30T18:05")
        state = gate.claim({}, decision, at("2026-11-30T18:05"), "42", "2")
        previous = report(githubRunAttempt="1")
        self.assertEqual(gate.remember_complete(state, previous, at("2026-11-30T18:07")), state)
        self.assertEqual(self.decision("2026-11-30T18:07", state=state, run=previous)["reason"],
                         "unfinished_attempt_safety_wait")
        self.assertFalse(self.decision("2026-11-30T22:07", state=state, run=previous)["run_collector"])
        updated = gate.finish(state, previous, {}, at("2026-11-30T18:07"), "42", "2")
        self.assertEqual(next(iter(updated["slots"].values()))["status"], "interrupted")
        self.assertEqual(gate.finish(state, previous, {}, at("2026-11-30T18:07"), "42", "1"), state)

    def test_attempt_identity_blocks_prior_report_even_within_same_minute(self):
        moment = at("2026-11-30T17:02:30")
        state = gate.claim({}, self.decision("2026-11-30T17:02"), moment, "42", "2")
        previous = report(end="2026-11-30T17:02", githubRunAttempt="1")
        self.assertEqual(gate.remember_complete(state, previous, moment), state)
        self.assertFalse(gate.report_matches_claim(previous, next(iter(state["slots"].values()))))

    def test_current_attempt_and_legacy_minute_timestamp_are_accepted(self):
        moment = at("2026-11-30T17:02:30")
        state = gate.claim({}, self.decision("2026-11-30T17:02"), moment, "42", "2")
        current = report(startedAt="2026-11-30 17:02 KST", githubRunAttempt="2")
        updated = gate.finish(state, current, {}, at("2026-11-30T18:01"), "42", "2")
        self.assertEqual(next(iter(updated["slots"].values()))["status"], "complete")
        self.assertEqual(next(iter(gate.remember_complete(state, current, at("2026-11-30T18:01"))["slots"].values()))["status"], "complete")

    def test_stale_start_time_cannot_complete_even_same_id_and_attempt(self):
        state = self.claimed("2026-11-30T18:05")
        previous = report()
        self.assertEqual(gate.remember_complete(state, previous, at("2026-11-30T18:07")), state)
        self.assertFalse(self.decision("2026-11-30T22:07", state=state, run=previous)["run_collector"])
        updated = gate.finish(state, previous, {}, at("2026-11-30T18:07"), "42")
        self.assertEqual(next(iter(updated["slots"].values()))["status"], "interrupted")

    def test_api_deadline_only_probes_at_next_requested_slot(self):
        refresh = {"apiPaused": True, "blockedUntil": "2026-11-30 21:31 KST",
                   "recovery": {"pending": True, "manualRequired": False}}
        for moment in ("2026-11-30T20:22", "2026-11-30T21:37", "2026-11-30T21:52"):
            self.assertEqual(self.decision(moment, refresh=refresh)["reason"], "api_cooldown")
        self.assertTrue(self.decision("2026-11-30T22:07", refresh=refresh)["run_collector"])

    def test_confirmed_504_retries_on_watchdog_after_collector_deadline(self):
        error = {"httpStatus": 504, "phase": "request", "exceptionType": "HTTPError"}
        refresh = {"apiPaused": True, "blockedUntil": "2026-11-30 18:15 KST", "lastError": error,
                   "recovery": {"pending": True, "kind": "transient"}}
        failed = report(stopReason="api_error", error=error)
        state = gate.finish(self.claimed(), failed, refresh, at("2026-11-30T18:01"), "42")
        entry = next(iter(state["slots"].values()))
        self.assertTrue(entry["transientRetry"])
        self.assertEqual(entry["retryAfter"], "2026-11-30T18:15:00+09:00")
        self.assertFalse(self.decision("2026-11-30T18:14", state, failed, refresh)["run_collector"])
        self.assertTrue(self.decision("2026-11-30T18:15", state, failed, refresh)["run_collector"])

    def test_only_matching_transient_errors_shorten_claim_hold(self):
        error = {"httpStatus": 504, "phase": "request"}
        refresh = {"blockedUntil": "2026-11-30 18:15 KST", "lastError": error,
                   "recovery": {"pending": True, "kind": "transient"}}
        for overrides in [{"error": {"httpStatus": 429}}, {"githubRunId": "41"}, {"finished": False}]:
            with self.subTest(overrides=overrides):
                failed = report(stopReason="api_error", error=error)
                failed.update(overrides)
                state = gate.finish(self.claimed(), failed, refresh, at("2026-11-30T18:01"), "42")
                entry = next(iter(state["slots"].values()))
                self.assertNotIn("transientRetry", entry)
                self.assertFalse(self.decision("2026-11-30T18:22", state, failed, refresh)["run_collector"])

    def test_manual_required_and_missing_deadline_fail_closed(self):
        for refresh in ({"apiPaused": True},
                        {"apiPaused": True, "blockedUntil": "invalid"},
                        {"apiPaused": True, "blockedUntil": "2026-11-29 17:00 KST", "recovery": {"manualRequired": True}},
                        {"apiPaused": True, "blockedUntil": "2026-11-29 17:00 KST", "lastError": {"httpStatus": 401}}):
            self.assertFalse(self.decision(refresh=refresh)["run_collector"])

    def test_finalize_partial_waits_24h_after_stop_not_every_poll(self):
        state = self.claimed()
        state = gate.finish(state, report(stopReason="runtime_limit", examined=500, notAttempted=25),
                            {}, at("2026-11-30T18:32"), "42")
        self.assertEqual(next(iter(state["slots"].values()))["status"], "incomplete")
        self.assertFalse(self.decision("2026-12-01T18:37", state=state)["run_collector"])
        self.assertTrue(self.decision("2026-12-01T22:07", state=state)["run_collector"])

    def test_finalize_wrong_or_missing_report_does_not_mark_complete(self):
        state = gate.finish(self.claimed(), report(run_id="old"), {}, at("2026-11-30T17:30"), "42")
        entry = next(iter(state["slots"].values()))
        self.assertEqual(entry["status"], "interrupted")
        self.assertEqual(entry["retryAfter"], "2026-12-01T17:31:00+09:00")

    def test_longer_server_deadline_wins(self):
        refresh = {"blockedUntil": "2026-12-20 12:00 KST"}
        state = gate.finish(self.claimed(), report(stopReason="api_error"), refresh,
                            at("2026-11-30T18:01"), "42")
        self.assertEqual(next(iter(state["slots"].values()))["retryAfter"], "2026-12-20T12:00:00+09:00")

    def test_manual_partial_does_not_claim_or_overwrite_slot(self):
        state = gate.finish(self.claimed(), report(), {}, at("2026-11-30T18:01"), "42")
        decision = self.decision(state=state, event="workflow_dispatch")
        self.assertTrue(decision["run_collector"])
        self.assertEqual(gate.claim(state, decision, at("2026-11-30T18:02"), "43"), state)
        self.assertEqual(gate.finish(state, report(run_id="43"), {}, at("2026-11-30T18:03"), "43"), state)

    def test_manual_partial_or_probe_cannot_bypass_unknown_usage_hold(self):
        state = self.claimed()
        decision = self.decision(state=state, event="workflow_dispatch")
        self.assertFalse(decision["run_collector"])
        self.assertEqual(decision["reason"], "unfinished_attempt_safety_wait")
        self.assertEqual(gate.claim(state, decision, at("2026-11-30T18:02"), "43"), state)
        self.assertTrue(self.decision("2026-12-01T18:54", state=state,
                                     event="workflow_dispatch")["run_collector"])

    def test_manual_probe_api_recovery_is_left_to_collector(self):
        refresh = {"apiPaused": True, "recovery": {"manualRequired": True}}
        self.assertTrue(self.decision(event="workflow_dispatch", refresh=refresh)["run_collector"])

    def test_manual_full_sweep_is_tracked_and_respects_orphan_wait(self):
        self.assertFalse(self.decision(state=self.claimed(), event="workflow_dispatch", track=True)["run_collector"])
        decision = self.decision(event="workflow_dispatch", track=True)
        state = gate.claim({}, decision, at("2026-11-30T18:02"), "43")
        self.assertEqual(next(iter(state["slots"].values()))["runId"], "43")

    def test_claim_requires_run_id_and_does_not_mutate_inputs(self):
        state = self.claimed()
        snapshot = copy.deepcopy(state)
        gate.finish(state, report(), {}, at("2026-11-30T18:02"), "42")
        self.assertEqual(state, snapshot)
        with self.assertRaises(ValueError):
            gate.claim({}, self.decision(), at("2026-11-30T18:02"), "")

    def test_cli_claim_is_persistent_and_outputs_lowercase_booleans(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            args = ["decide", "--state", str(folder / "state.json"), "--report", str(folder / "report.json"),
                    "--refresh-state", str(folder / "refresh.json"), "--event", "schedule", "--run-id", "42",
                    "--claim", "--github-output", str(folder / "output")]
            with patch("builtins.print"):
                self.assertEqual(gate.main(args), 0)
            self.assertIn("run_collector=true", (folder / "output").read_text())
            self.assertIn("claim_written=true", (folder / "output").read_text())
            self.assertTrue(json.loads((folder / "state.json").read_text())["slots"])
            with patch("builtins.print"):
                gate.main(args)
            self.assertIn("run_collector=false", (folder / "output").read_text())

    def test_corrupt_state_is_not_silently_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("{broken")
            with self.assertRaises(json.JSONDecodeError):
                gate.read_json(path)


if __name__ == "__main__":
    unittest.main()
