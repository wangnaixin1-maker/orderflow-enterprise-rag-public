"""Select and replay approved CE-04-03 cases in a configured local worker."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.evals.regression_replay import ReplayError, read_replay, replay_report_path, run_replay
from app.evals.artifact_history import HistoryError
from app.evals.replay_binding import ReplayBindingError, Selection, bind_selection, selections_for_version
from app.evals.run_recovery import Incomplete, RecoveryError


def _selectors(args):
    if args.all_promoted:
        return selections_for_version(ROOT, args.dataset_id, args.dataset_version, args.manifest_hash)
    result = []
    for value in args.case:
        case_id, sep, revision = value.partition("@")
        if not sep or not re.fullmatch(r"[1-9][0-9]{0,8}", revision) or not case_id.startswith("CE04-"):
            raise ReplayError("PROMOTED_CASE_AND_REVISION_REQUIRED")
        result.append(Selection(dataset_id=args.dataset_id, dataset_version=args.dataset_version,
                                manifest_hash=args.manifest_hash, case_id=case_id, case_revision=int(revision)))
    if len({item.case_id for item in result}) != len(result):
        raise ReplayError("DUPLICATE_CASE_SELECTION")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    bind = sub.add_parser("bind", help="verify selection without starting services")
    run = sub.add_parser("run", help="execute selected cases plus frozen MAT-206 and safety controls")
    for command in (bind, run):
        command.add_argument("--dataset-id", required=True)
        command.add_argument("--dataset-version", required=True)
        command.add_argument("--manifest-hash", required=True)
        group = command.add_mutually_exclusive_group(required=True)
        group.add_argument("--case", action="append", metavar="ID@REVISION")
        group.add_argument("--all-promoted", action="store_true")
    run.add_argument("--request-key", required=True, help="caller idempotency key for this execution")
    run.add_argument("--model-store", required=True, type=Path)
    run.add_argument("--before-run", help="earlier replay run ID from this workspace store")
    run.add_argument("--expected-commit", help="check the current application's Git HEAD")
    run.add_argument("--recover-incomplete", metavar="REASON", help="recover a stopped attempt once using the exact original request")
    inspect = sub.add_parser("report", help="read a completed replay without changing its artifacts")
    inspect.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "report":
            print(json.dumps(read_replay(ROOT, args.run_id), ensure_ascii=False, indent=2))
            return 0
        selectors = _selectors(args)
        if args.command == "bind":
            records = [bind_selection(ROOT, item).record for item in selectors]
            print(json.dumps({"status": "BOUND", "selections": records}, ensure_ascii=False, indent=2))
            return 0
        if not args.request_key.strip() or len(args.request_key) > 128:
            raise ReplayError("INVALID_REQUEST_KEY")
        if args.expected_commit and not re.fullmatch(r"[a-f0-9]{40}", args.expected_commit):
            raise ReplayError("INVALID_EXPECTED_COMMIT")
        report, path, reused = run_replay(ROOT, selectors, args.request_key, args.model_store.resolve(),
                                         args.before_run, args.expected_commit, recovery_reason=args.recover_incomplete)
        output = {"status": report["status"], "regression_run_id": report["regression_run_id"],
                  "report": str(replay_report_path(path)), "reused": reused}
        if report.get("problem"):
            output["reason"] = report["problem"]
        print(json.dumps(output, ensure_ascii=False))
        return 0 if report["status"] == "PASS" else 1
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        reason = str(error) if isinstance(error, (ReplayBindingError, RecoveryError, ReplayError, HistoryError)) else type(error).__name__
        if isinstance(error, Incomplete):
            status = "INCOMPLETE"
        elif isinstance(error, HistoryError) and error.unavailable:
            status = "INFRA_ERROR"
        else:
            status = "BLOCKED"
        print(json.dumps({"status": status, "reason": reason}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
