"""Deduplicate scheduled full sweeps without making any network requests.

Persist a successful ``decide --claim`` BEFORE starting the collector. A claim
reserves the entire possible job lifetime plus a rolling 24-hour safety window;
losing the runner and its uncommitted API ledger must not cause rapid retries.
``finish`` only trusts the claimed GitHub run ID, attempt and start time.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import recovery_policy

ROOT = Path(__file__).resolve().parents[1]
KST = timezone(timedelta(hours=9))
HOURS = (7, 12, 17, 22)
UNKNOWN_WAIT = timedelta(hours=24, minutes=1)
MAX_JOB_TIME = timedelta(minutes=110)


def parse_at(value):
    if not isinstance(value, str):
        return None
    try:
        if value.endswith(" KST"):
            return datetime.strptime(value, "%Y-%m-%d %H:%M KST").replace(tzinfo=KST)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def stamp(value):
    return value.astimezone(KST).isoformat(timespec="seconds")


def due_slot(now):
    if now.tzinfo is None:
        raise ValueError("The scheduling clock must include a timezone")
    local = now.astimezone(KST)
    candidates = [local.replace(hour=hour, minute=0, second=0, microsecond=0)
                  for hour in HOURS]
    return max([point for point in candidates if point <= local] +
               [(local - timedelta(days=1)).replace(hour=22, minute=0, second=0, microsecond=0)])


def complete_report(report, now):
    started = parse_at(report.get("startedAt"))
    finished = parse_at(report.get("finishedAt"))
    total = report.get("total")
    return (report.get("mode") == "full_sweep" and report.get("finished") is True
            and report.get("stopReason") == "queue_complete"
            and isinstance(total, int) and total > 0
            and report.get("examined") == total and report.get("notAttempted") == 0
            and started is not None and finished is not None and started <= finished <= now)


def report_matches_claim(report, claimed):
    """A GitHub rerun keeps its run ID but must not reuse an older attempt."""
    if not claimed.get("runId") or str(report.get("githubRunId")) != str(claimed["runId"]):
        return False
    if str(report.get("githubRunAttempt", "1")) != str(claimed.get("runAttempt", "1")):
        return False
    started = parse_at(report.get("startedAt"))
    claimed_at = parse_at(claimed.get("startedAt"))
    # Legacy collector reports have minute precision. Attempt identity prevents
    # a previous attempt within the same minute from satisfying a new claim.
    return (started is not None and claimed_at is not None
            and started >= claimed_at.replace(second=0, microsecond=0))


def pending_recovery(refresh_state):
    recovery = refresh_state.get("recovery") or {}
    return bool(refresh_state.get("apiPaused") or recovery.get("pending")
                or refresh_state.get("blockedUntil"))


def manual_recovery(refresh_state):
    recovery = refresh_state.get("recovery") or {}
    return bool(recovery.get("manualRequired") or recovery_policy.requires_manual(
        refresh_state.get("lastError"), refresh_state.get("pauseReason", "")))


def transient_recovery(refresh_state):
    recovery = refresh_state.get("recovery") or {}
    return (recovery.get("pending") is True and recovery.get("kind") == "transient"
            and not recovery.get("manualRequired") and not recovery.get("probeReserved")
            and recovery_policy.classify_error(refresh_state.get("lastError")) == "transient")


def decide(now, event, schedule_state, report, refresh_state, track_full_sweep=False):
    """Pure gate. Manual probes/partial runs remain under the collector's guard."""
    slot_at = due_slot(now)
    result = {"run_collector": False, "slot": stamp(slot_at), "reason": ""}

    def answer(reason, run=False):
        return dict(result, reason=reason, run_collector=run)

    untracked_manual = event != "schedule" and not track_full_sweep
    scheduled = event == "schedule"
    slots = schedule_state.get("slots", {})
    entry = slots.get(result["slot"], {})
    if scheduled and entry.get("status") == "complete":
        return answer("slot_complete")
    if (scheduled and complete_report(report, now) and parse_at(report["startedAt"]) >= slot_at
            and (not entry or report_matches_claim(report, entry))):
        return answer("full_sweep_already_complete")

    if not untracked_manual and pending_recovery(refresh_state):
        if manual_recovery(refresh_state):
            return answer("manual_review_required")
        deadline = parse_at(refresh_state.get("blockedUntil"))
        if deadline is None:
            return answer("missing_cooldown_evidence")
        # Only a diagnosed, finished transient error can recover mid-slot.
        if now < deadline or (scheduled and slot_at < deadline and not transient_recovery(refresh_state)):
            return answer("api_cooldown")

    # Claims from *older* slots also matter: a killed runner may have lost its
    # last requests from the remote ledger. Never bypass that hold at midnight.
    for claimed in slots.values():
        if claimed.get("status") == "complete":
            continue
        if report_matches_claim(report, claimed) and complete_report(report, now):
            continue
        deadline = parse_at(claimed.get("retryAfter"))
        if deadline is None:
            return answer("invalid_claim_requires_review")
        transient_retry = claimed.get("status") == "incomplete" and claimed.get("transientRetry") is True
        if now < deadline or (scheduled and slot_at < deadline and not transient_retry):
            return answer("unfinished_attempt_safety_wait")
    if untracked_manual:
        # Explicit probes still use the collector's API recovery rules, but
        # cannot bypass an unknown-usage hold left by another crashed worker.
        return answer("manual_untracked", True)
    return answer("slot_due" if scheduled else "manual_full_sweep", True)


def claim(schedule_state, decision, now, run_id, run_attempt="1"):
    if not decision["run_collector"] or decision["reason"] == "manual_untracked":
        return copy.deepcopy(schedule_state)
    if not run_id:
        raise ValueError("A durable claim requires a GitHub run ID")
    updated = copy.deepcopy(schedule_state)
    updated.setdefault("version", 1)
    slots = updated.setdefault("slots", {})
    old = slots.get(decision["slot"])
    if old:
        updated.setdefault("history", []).append(dict(old, slot=decision["slot"]))
        updated["history"] = updated["history"][-100:]
    slots[decision["slot"]] = {
        "runId": str(run_id), "runAttempt": str(run_attempt), "status": "running", "startedAt": stamp(now),
        "retryAfter": stamp(now + MAX_JOB_TIME + UNKNOWN_WAIT),
    }
    return updated


def remember_complete(schedule_state, report, now):
    """Keep proven full sweeps even if a later manual probe replaces the report."""
    updated = copy.deepcopy(schedule_state)
    if not complete_report(report, now) or not report.get("githubRunId"):
        return updated
    started = parse_at(report["startedAt"])
    key = stamp(due_slot(started))
    slots = updated.setdefault("slots", {})
    old = slots.get(key, {})
    old_started = parse_at(old.get("startedAt"))
    if old and not report_matches_claim(report, old):
        if (old.get("status") != "complete" or old.get("runId") == str(report["githubRunId"])
                or old_started is None or old_started >= started):
            return updated
    updated.setdefault("version", 1)
    slots[key] = {"runId": str(report["githubRunId"]), "runAttempt": str(report.get("githubRunAttempt", "1")), "status": "complete",
                  "startedAt": stamp(started), "finishedAt": stamp(parse_at(report["finishedAt"])),
                  "stopReason": "queue_complete"}
    return updated


def finish(schedule_state, report, refresh_state, now, run_id, run_attempt="1"):
    updated = copy.deepcopy(schedule_state)
    matches = [entry for entry in updated.get("slots", {}).values()
               if entry.get("runId") == str(run_id)
               and str(entry.get("runAttempt", "1")) == str(run_attempt)]
    if not matches:
        return updated
    for entry in matches:
        if entry.get("status") == "complete":
            continue
        report_matches = report_matches_claim(report, entry)
        entry["finishedAt"] = stamp(now)
        entry.pop("transientRetry", None)
        if report_matches and complete_report(report, now):
            entry.update(status="complete", stopReason="queue_complete")
            entry.pop("retryAfter", None)
        else:
            known_finished = report_matches and report.get("finished") is True
            entry["status"] = "incomplete" if known_finished else "interrupted"
            entry["stopReason"] = report.get("stopReason") if report_matches else "missing_current_run_report"
            # Finalization proves the collector has stopped. Its last possible
            # request is now, including a killed process without a final report.
            deadline = now + UNKNOWN_WAIT
            api_deadline = parse_at(refresh_state.get("blockedUntil"))
            if (known_finished and entry["stopReason"] == "api_error" and api_deadline
                    and report.get("error") == refresh_state.get("lastError")
                    and transient_recovery(refresh_state)):
                entry["transientRetry"] = True
                deadline = api_deadline
            elif api_deadline:
                deadline = max(deadline, api_deadline)
            entry["retryAfter"] = stamp(deadline)
    return updated


def read_json(path):
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("decide", "finish"))
    parser.add_argument("--state", type=Path, default=ROOT / "data/schedule_state.json")
    parser.add_argument("--report", type=Path, default=ROOT / "data/latest_refresh_run.json")
    parser.add_argument("--refresh-state", type=Path, default=ROOT / "data/refresh_state.json")
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch"))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--run-attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    parser.add_argument("--track-full-sweep", action="store_true")
    parser.add_argument("--claim", action="store_true")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    state = read_json(args.state)
    report = read_json(args.report)
    refresh_state = read_json(args.refresh_state)
    if args.action == "finish":
        updated = finish(state, report, refresh_state, now, args.run_id, args.run_attempt)
        output = {"state_changed": updated != state}
    else:
        remembered = remember_complete(state, report, now)
        output = decide(now, args.event, remembered, report, refresh_state, args.track_full_sweep)
        tracked = output["run_collector"] and output["reason"] != "manual_untracked"
        updated = claim(remembered, output, now, args.run_id, args.run_attempt) if args.claim else state
        output["claim_written"] = bool(args.claim and tracked)
        output["state_changed"] = updated != state
    if updated != state:
        write_json(args.state, updated)
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as stream:
            for key, value in output.items():
                stream.write(f"{key}={str(value).lower() if isinstance(value, bool) else value}\n")
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
