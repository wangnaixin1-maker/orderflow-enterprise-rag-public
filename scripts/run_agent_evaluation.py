"""Run CE-01 against a new, owned OrderFlow M1 HTTP environment."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.evals.agent_contract import load_case, pinned_bytes
from app.evals.agent_metrics import SCORE_VERSION
from app.evals.agent_runtime import run_in_isolation
from app.evals.artifact_collector import Artifacts, git_metadata
from app.evals.bindings import BindingError, verify_original
from app.evals.environment_preflight import PreflightError, docker_preflight
from app.evals.http_runner import DependencyError, HttpContractError
from app.evals.replay_binding import Selection, bind_selection, digest, json_bytes


def check_scope(case):
    if (case.source_case_id != "F02-PARTIAL" or case.scoring_rule != "ce01-pdf-partial-v1"
            or case.route != "RAG" or case.request.history or case.request.library_role != "OWNER" or case.tools
            or len(case.evidence) != 1 or len(case.answer.claims) != 1 or case.answer.status != "PARTIAL"
            or case.answer.claims[0].field != "quantity" or case.answer.missing_fields != ["arrival_date"]):
        raise ValueError("unsupported CE-01 execution contract")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "docs/enterprise-rag/evaluation/dataset_manifest.json")
    parser.add_argument("--output", type=Path, required=True, help="path to a fresh run directory")
    parser.add_argument("--model-store", type=Path, help="explicit local source of pinned Ollama model files")
    parser.add_argument("--ce02", action="store_true", help="collect and score CE-02 diagnostics")
    parser.add_argument("--compare-to", type=Path, help="compare approved common cases with an existing run directory")
    parser.add_argument("--replay-selection", type=Path, help="explicit CE-04-04 selection in a configured worker scope")
    parser.add_argument("--managed-run-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.compare_to and not args.ce02:
        parser.error("--compare-to requires --ce02")
    if args.replay_selection and (not args.ce02 or args.dataset != ROOT / "docs/enterprise-rag/evaluation/dataset_manifest.json"):
        parser.error("replay requires --ce02 and selects its own dataset")
    if args.managed_run_id and not re.fullmatch(r"[a-f0-9]{32}", args.managed_run_id):
        parser.error("invalid managed run identity")
    run_id = args.managed_run_id or uuid4().hex
    stage = "dataset"
    metadata = {"git": git_metadata(ROOT), "contract": "ce01-v1"}
    if args.replay_selection:
        metadata["execution_mode"] = "CE04_REGRESSION_REPLAY"
    if args.ce02:
        metadata["score_version"] = SCORE_VERSION
        metadata["scoring_code_sha256"] = {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in (
            "app/evals/agent_metrics.py", "app/evals/agent_scoring.py", "app/evals/agent_telemetry.py",
            "scripts/score_m4_reranker.py")}
        metadata["prompt_source_sha256"] = sha256((ROOT / "app/m5_claim_answer.py").read_bytes()).hexdigest()
    artifacts = Artifacts(args.output, run_id, metadata)
    problem = None
    blocked_status = "INFRA_ERROR"
    try:
        if args.replay_selection:
            selected = Selection.model_validate_json(args.replay_selection.read_bytes())
            bound = bind_selection(ROOT, selected)
            dataset, case, question, source = bound.dataset, bound.case, bound.question, bound.evidence
            manifest_hash = selected.manifest_hash
            artifacts.metadata["replay_binding"] = bound.record
        else:
            dataset, case, question, manifest_hash = load_case(ROOT, args.dataset)
            check_scope(case)
        artifacts.metadata.update(dataset_version=dataset.dataset_version, dataset_sha256=manifest_hash, case_id=case.case_id,
                                  case_revision=case.revision, source_sha256=case.evidence[0].source.sha256)
        if not args.replay_selection:
            stage = "original_evidence"
            source = pinned_bytes(ROOT, case.evidence[0].source)
            verify_original(source, case.evidence[0])
        stage = "isolation_preflight"
        artifacts.metadata["docker_version"] = docker_preflight()
        if not args.model_store or not args.model_store.is_dir():
            raise PreflightError("an explicit, readable --model-store is required")
        stage = "isolated_runtime"
        run_in_isolation(ROOT, args.model_store.resolve(), dataset, case, question, source, artifacts)
        stage = None
    except (PreflightError, DependencyError) as exc:
        problem = str(exc)
    except (BindingError, HttpContractError) as exc:
        problem = str(exc)
        blocked_status = "UNSCORABLE"
        artifacts.append({"case_id": artifacts.metadata.get("case_id"), "case_revision": artifacts.metadata.get("case_revision"),
                          "transport": None, "status": "UNSCORABLE", "failed_stages": [stage], "category": type(exc).__name__})
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
        problem = type(exc).__name__
        if stage in {"dataset", "original_evidence"}:
            blocked_status = "UNSCORABLE"
    except Exception as exc:
        # Diagnostics are selected by type. Dependency exception messages may contain secrets.
        problem = type(exc).__name__
    state = artifacts.finish(problem=problem, stage=stage, blocked_status=blocked_status, reference=args.compare_to)
    if args.replay_selection:
        _write_snapshot(artifacts, state)
    print(f"{state} {args.output.resolve()}")
    return 0 if state == "PASS" else 1


def _write_snapshot(artifacts, state):
    manifest = artifacts.metadata
    model = manifest.get("model", {})
    retrieval = manifest.get("retrieval", {}).get("profile", {})
    stable_profile = {key: value for key, value in retrieval.items() if key != "collection_name"}
    receipts = json.loads((artifacts.directory / "bindings.json").read_bytes())["bindings"]
    actual_binding = receipts[0] if receipts else {}
    artifacts.write("execution_snapshot.json", {
        "eval_run_id": artifacts.run_id, "execution_mode": manifest["execution_mode"], "execution_status": state,
        "started_at": manifest["started_at"], "completed_at": manifest["finished_at"],
        "selection": manifest.get("replay_binding"), "git_commit": manifest["git"]["head"],
        "application_version": manifest["git"], "prompt_version": manifest["prompt_source_sha256"],
        "skill_version": "UNKNOWN", "parser_version": retrieval.get("parser_version", "UNKNOWN"),
        "retrieval_config_version": digest(json_bytes(stable_profile)) if stable_profile else "UNKNOWN",
        "index_generation": actual_binding.get("index_run_id", "UNKNOWN"),
        "model_provider": "Ollama" if model else "UNKNOWN", "model_name": model.get("generation", "UNKNOWN"),
        "model_parameters": "UNKNOWN", "scoring_contract_version": manifest["score_version"],
        "scoring_rules_version": manifest.get("replay_binding", {}).get("scoring_rule", "UNKNOWN"),
    })


if __name__ == "__main__":
    raise SystemExit(main())
