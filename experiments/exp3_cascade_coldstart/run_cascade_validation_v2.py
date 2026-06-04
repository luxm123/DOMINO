#!/usr/bin/env python
"""
Phase 1/2 dry-run and Phase 3A/3B E1/E2 real runner for DOMINO cascade validation.

Dry-run safety guarantees:
- Does not import boto3.
- Does not import LambdaClient.
- Does not call AWS.
- Does not invoke Lambda.
- Does not update Lambda configuration.
- Does not sleep for real delay values.

Real execution safety guarantees:
- Requires --confirm-real-run.
- Supports E1_retention_sensitivity and E2_cascade_validation only.
- E2 Lambda configuration updates require --allow-config-updates.
- Does not query CloudWatch.
- Does not update Lambda configuration unless explicitly allowed for E2 injection groups.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

try:
    import yaml
except ImportError as exc:
    raise SystemExit("Missing dependency: pyyaml. Install with: pip install pyyaml") from exc


@dataclass(frozen=True)
class TrialSpec:
    experiment_id: str
    trial_id: str
    experiment_name: str
    group: str
    topology: str
    delay_seconds: int
    repetition: int
    dry_run: bool
    planned_invocation_count: int
    planned_invocation_roles: str
    mock_data: bool = True


@dataclass(frozen=True)
class InvocationRecord:
    experiment_id: str
    trial_id: str
    experiment_name: str
    group: str
    topology: str
    delay_seconds: int
    repetition: int
    invocation_role: str
    function_key: str
    function_name: str
    aws_request_id: str
    log_stream_name: str
    container_id: str
    cold_start: Optional[bool]
    duration_ms: Optional[float]
    client_duration_ms: Optional[float]
    start_timestamp_utc: str
    end_timestamp_utc: str
    start_time_epoch: Optional[float]
    end_time_epoch: Optional[float]
    status: str
    error: str
    dry_run: bool = False
    mock_data: bool = False


INVOCATION_FIELDNAMES = [
    "experiment_id",
    "trial_id",
    "experiment_name",
    "group",
    "topology",
    "delay_seconds",
    "repetition",
    "function_name",
    "invocation_role",
    "function_key",
    "aws_request_id",
    "log_stream_name",
    "container_id",
    "cold_start",
    "duration_ms",
    "client_duration_ms",
    "start_timestamp_utc",
    "end_timestamp_utc",
    "start_time_epoch",
    "end_time_epoch",
    "status",
    "error",
    "dry_run",
    "mock_data",
]


E2_TRIAL_FIELDNAMES = [
    "experiment_id",
    "trial_id",
    "experiment_name",
    "group",
    "topology",
    "delay_seconds",
    "repetition",
    "C_probe_container_id",
    "C_workflow_container_id",
    "C_probe_log_stream_name",
    "C_workflow_log_stream_name",
    "C_recycled",
    "C_cold_start",
    "A_cold_start",
    "B_cold_start",
    "B_injection_success",
    "A_injection_success",
    "workflow_latency_ms",
    "warmup_count",
    "estimated_cost",
    "error",
    "dry_run",
    "mock_data",
]


def utc_experiment_id(experiment_name: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}_{experiment_name}"


def load_config(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8-sig") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a YAML mapping: {path}")
    return data


def parse_csv_list(value: Optional[str]) -> Optional[List[str]]:
    if value is None or str(value).strip() == "":
        return None
    return [x.strip() for x in str(value).split(",") if x.strip()]


def parse_int_list(value: Optional[str]) -> Optional[List[int]]:
    items = parse_csv_list(value)
    if items is None:
        return None
    return [int(x) for x in items]


def get_experiment_config(config: Dict[str, Any], experiment_name: str) -> Dict[str, Any]:
    experiments = config.get("experiments", {})
    if experiment_name not in experiments:
        available = ", ".join(sorted(experiments.keys()))
        raise ValueError(f"Unknown experiment '{experiment_name}'. Available: {available}")
    exp_cfg = experiments[experiment_name]
    if not isinstance(exp_cfg, dict):
        raise ValueError(f"Experiment config must be a mapping: {experiment_name}")
    return exp_cfg


def default_groups(config: Dict[str, Any], experiment_name: str) -> List[str]:
    exp_cfg = get_experiment_config(config, experiment_name)
    groups = exp_cfg.get("groups", [])
    if not groups:
        raise ValueError(f"No groups configured for experiment: {experiment_name}")
    return list(groups)


def default_delays(config: Dict[str, Any]) -> List[int]:
    delays = config.get("defaults", {}).get("delay_seconds", [])
    if not delays:
        raise ValueError("defaults.delay_seconds is required")
    return [int(x) for x in delays]


def default_repetitions(config: Dict[str, Any]) -> int:
    return int(config.get("defaults", {}).get("repetitions", 1))


def planned_roles_for(experiment_name: str, group: str) -> List[str]:
    """Return conceptual invocation roles for Phase 1 planning only."""
    if experiment_name == "E1_retention_sensitivity":
        return ["C:warm_probe", "C:measured_call"]

    if experiment_name == "E2_cascade_validation":
        if group == "baseline_warm_B":
            return ["A:warmup", "B:warmup", "C:warm_probe", "A:workflow", "B:workflow", "C:workflow"]
        if group == "delay_only_control":
            return ["B:warmup", "C:warm_probe", "A:workflow", "B:workflow_delay", "C:workflow"]
        if group == "inject_B_cold":
            return ["B:cold_injection_planned", "C:warm_probe", "A:workflow", "B:workflow_cold_delay", "C:workflow"]
        if group == "inject_A_cold_control":
            return ["A:cold_injection_planned", "C:warm_probe", "A:workflow_cold", "B:workflow_delay", "C:workflow"]
        return ["A:workflow", "B:workflow", "C:workflow"]

    if experiment_name == "E3_prewarming_intervention":
        if group == "no_prewarm":
            return ["C:warm_probe", "A:workflow", "B:workflow_delay", "C:workflow"]
        if group == "early_prewarm":
            return ["C:early_prewarm", "C:warm_probe", "A:workflow", "B:workflow_delay", "C:workflow"]
        if group == "jit_prewarm":
            return ["C:warm_probe", "A:workflow", "B:workflow_delay", "C:jit_prewarm", "C:workflow"]
        if group == "random_prewarm":
            return ["C:warm_probe", "A:workflow", "C:random_prewarm", "B:workflow_delay", "C:workflow"]
        return ["A:workflow", "B:workflow", "C:workflow"]

    raise ValueError(f"Unsupported experiment for Phase 1: {experiment_name}")


def build_trial_matrix(
    config: Dict[str, Any],
    experiment_name: str,
    groups: Optional[List[str]],
    delays: Optional[List[int]],
    repetitions: Optional[int],
    experiment_id: str,
    dry_run: bool = True,
) -> List[TrialSpec]:
    exp_cfg = get_experiment_config(config, experiment_name)
    topology = str(exp_cfg.get("topology", "unknown"))
    selected_groups = groups or default_groups(config, experiment_name)
    selected_delays = delays or default_delays(config)
    reps = int(repetitions if repetitions is not None else default_repetitions(config))

    trials: List[TrialSpec] = []
    n = 0
    for group in selected_groups:
        valid_groups = set(default_groups(config, experiment_name))
        if group not in valid_groups:
            raise ValueError(
                f"Unknown group '{group}' for {experiment_name}. "
                f"Available: {', '.join(sorted(valid_groups))}"
            )
        roles = planned_roles_for(experiment_name, group)
        for delay in selected_delays:
            for repetition in range(1, reps + 1):
                n += 1
                trials.append(
                    TrialSpec(
                        experiment_id=experiment_id,
                        trial_id=f"{experiment_name}_g{group}_d{delay}_r{repetition}",
                        experiment_name=experiment_name,
                        group=group,
                        topology=topology,
                        delay_seconds=int(delay),
                        repetition=int(repetition),
                        dry_run=dry_run,
                        planned_invocation_count=len(roles),
                        planned_invocation_roles=";".join(roles),
                        mock_data=dry_run,
                    )
                )
    return trials


def ensure_results_dir(root_dir: Path, experiment_id: str) -> Path:
    results_dir = root_dir / experiment_id
    results_dir.mkdir(parents=True, exist_ok=True)
    return results_dir


def write_config_snapshot(config_path: Path, results_dir: Path) -> None:
    dst = results_dir / "experiment_config_snapshot.yaml"
    shutil.copyfile(config_path, dst)


def write_planned_trials_csv(trials: Iterable[TrialSpec], path: Path) -> None:
    rows = [asdict(t) for t in trials]
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def write_planned_trials_jsonl(trials: Iterable[TrialSpec], path: Path) -> None:
    with path.open("w", encoding="utf-8") as f:
        for trial in trials:
            f.write(json.dumps(asdict(trial), ensure_ascii=False) + "\n")


def write_dicts_csv(rows: List[Dict[str, Any]], path: Path, fieldnames: Optional[List[str]] = None) -> None:
    if not rows:
        return
    names = fieldnames or list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=names, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_dicts_jsonl(rows: Iterable[Dict[str, Any]], path: Path) -> None:
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def print_matrix(trials: List[TrialSpec], max_rows: int = 200) -> None:
    print("\n=== Planned trial matrix (dry-run/mock only) ===")
    for idx, trial in enumerate(trials[:max_rows], start=1):
        print(
            f"{idx:04d} | {trial.experiment_name} | group={trial.group} | "
            f"delay={trial.delay_seconds}s | rep={trial.repetition} | "
            f"planned_invocations={trial.planned_invocation_count} | roles={trial.planned_invocation_roles}"
        )
    if len(trials) > max_rows:
        print(f"... truncated {len(trials) - max_rows} additional planned trials")


def summarize(trials: List[TrialSpec]) -> Dict[str, Any]:
    total_invocations = sum(t.planned_invocation_count for t in trials)
    total_delay_seconds = sum(t.delay_seconds for t in trials)
    summary = {
        "trial_count": len(trials),
        "planned_lambda_invocations": total_invocations,
        "estimated_wall_clock_delay_seconds_if_real": total_delay_seconds,
        "estimated_wall_clock_delay_hours_if_real": round(total_delay_seconds / 3600.0, 3),
        "dry_run": True,
        "mock_data": True,
    }
    return summary


def write_summary(summary: Dict[str, Any], results_dir: Path) -> None:
    with (results_dir / "planned_summary.json").open("w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)


def epoch_to_utc_iso(value: Optional[float]) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(float(value), timezone.utc).isoformat()


def config_function_name(config: Dict[str, Any], function_key: str) -> str:
    functions = config.get("aws", {}).get("functions", {})
    name = functions.get(function_key)
    if not name:
        raise ValueError(f"Missing aws.functions.{function_key} in config")
    return str(name)


def config_region(config: Dict[str, Any]) -> str:
    return str(config.get("aws", {}).get("region", "us-east-1"))


def normalize_invocation_result(
    result: Dict[str, Any],
    trial: TrialSpec,
    invocation_role: str,
    function_key: str,
    function_name: str,
) -> InvocationRecord:
    status = str(result.get("status", "unknown"))
    error = ""
    if status != "success":
        error = str(result.get("error") or result.get("error_type") or "")
        if not error and "payload" in result:
            error = json.dumps(result.get("payload"), ensure_ascii=False)

    duration_ms = result.get("lambda_duration_ms")
    if duration_ms is None:
        duration_ms = result.get("duration_ms")

    return InvocationRecord(
        experiment_id=trial.experiment_id,
        trial_id=trial.trial_id,
        experiment_name=trial.experiment_name,
        group=trial.group,
        topology=trial.topology,
        delay_seconds=trial.delay_seconds,
        repetition=trial.repetition,
        invocation_role=invocation_role,
        function_key=function_key,
        function_name=function_name,
        aws_request_id=str(result.get("request_id") or ""),
        log_stream_name=str(result.get("log_stream_name") or ""),
        container_id=str(result.get("container_id") or ""),
        cold_start=result.get("was_cold"),
        duration_ms=float(duration_ms) if duration_ms is not None else None,
        client_duration_ms=float(result["duration_ms"]) if result.get("duration_ms") is not None else None,
        start_timestamp_utc=epoch_to_utc_iso(result.get("start_time")),
        end_timestamp_utc=epoch_to_utc_iso(result.get("end_time")),
        start_time_epoch=float(result["start_time"]) if result.get("start_time") is not None else None,
        end_time_epoch=float(result["end_time"]) if result.get("end_time") is not None else None,
        status=status,
        error=error,
    )


def c_recycled(warm_probe: InvocationRecord, measured_call: InvocationRecord) -> bool:
    """Return True only if the execution environment appears recycled.
    This is based on container_id/log_stream_name, not cold_start flags.
    """
    if warm_probe.container_id and measured_call.container_id:
        return warm_probe.container_id != measured_call.container_id
    if warm_probe.log_stream_name and measured_call.log_stream_name:
        return warm_probe.log_stream_name != measured_call.log_stream_name
    return False


def build_e1_trial_result(
    trial: TrialSpec,
    warm_probe: InvocationRecord,
    measured_call: InvocationRecord,
) -> Dict[str, Any]:
    recycled = c_recycled(warm_probe, measured_call)
    errors = [r.error for r in (warm_probe, measured_call) if r.error]
    return {
        "experiment_id": trial.experiment_id,
        "trial_id": trial.trial_id,
        "experiment_name": trial.experiment_name,
        "group": trial.group,
        "topology": trial.topology,
        "delay_seconds": trial.delay_seconds,
        "repetition": trial.repetition,
        "C_recycled": recycled,
        "C_cold_start": measured_call.cold_start,
        "C_warm_probe_cold_start": warm_probe.cold_start,
        "C_measured_call_cold_start": measured_call.cold_start,
        "C_warm_probe_container_id": warm_probe.container_id,
        "C_measured_call_container_id": measured_call.container_id,
        "C_warm_probe_log_stream_name": warm_probe.log_stream_name,
        "C_measured_call_log_stream_name": measured_call.log_stream_name,
        "C_warm_probe_duration_ms": warm_probe.duration_ms,
        "C_measured_call_duration_ms": measured_call.duration_ms,
        "workflow_latency_ms": "",
        "warmup_count": 1,
        "estimated_cost": "",
        "B_injection_success": "",
        "error": "; ".join(errors),
        "dry_run": False,
        "mock_data": False,
    }


def find_invocation(records: List[InvocationRecord], role: str) -> Optional[InvocationRecord]:
    for record in records:
        if record.invocation_role == role:
            return record
    return None


def workflow_latency_ms(start_record: Optional[InvocationRecord], end_record: Optional[InvocationRecord]) -> Any:
    if not start_record or not end_record:
        return ""
    if start_record.start_time_epoch is None or end_record.end_time_epoch is None:
        return ""
    return (end_record.end_time_epoch - start_record.start_time_epoch) * 1000.0


def build_e2_trial_result(
    trial: TrialSpec,
    records: List[InvocationRecord],
    b_injection_success: Any = "",
    a_injection_success: Any = "",
) -> Dict[str, Any]:
    c_probe = find_invocation(records, "C_warm_probe")
    c_workflow = find_invocation(records, "C_workflow")
    a_workflow = find_invocation(records, "A_workflow") or find_invocation(records, "A_workflow_cold")
    b_workflow = (
        find_invocation(records, "B_workflow_delay")
        or find_invocation(records, "B_workflow_cold_delay")
    )

    errors = [r.error for r in records if r.error]
    recycled = c_recycled(c_probe, c_workflow) if c_probe and c_workflow else False
    warmup_count = 1 if trial.group == "delay_only_control" else 0

    return {
        "experiment_id": trial.experiment_id,
        "trial_id": trial.trial_id,
        "experiment_name": trial.experiment_name,
        "group": trial.group,
        "topology": trial.topology,
        "delay_seconds": trial.delay_seconds,
        "repetition": trial.repetition,
        "C_probe_container_id": c_probe.container_id if c_probe else "",
        "C_workflow_container_id": c_workflow.container_id if c_workflow else "",
        "C_probe_log_stream_name": c_probe.log_stream_name if c_probe else "",
        "C_workflow_log_stream_name": c_workflow.log_stream_name if c_workflow else "",
        "C_recycled": recycled,
        "C_cold_start": c_workflow.cold_start if c_workflow else "",
        "A_cold_start": a_workflow.cold_start if a_workflow else "",
        "B_cold_start": b_workflow.cold_start if b_workflow else "",
        "B_injection_success": b_injection_success,
        "A_injection_success": a_injection_success,
        "workflow_latency_ms": workflow_latency_ms(a_workflow, c_workflow),
        "warmup_count": warmup_count,
        "estimated_cost": "",
        "error": "; ".join(errors),
        "dry_run": False,
        "mock_data": False,
    }


def import_lambda_client():
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from orchestrator.lambda_client import LambdaClient

    return LambdaClient


def run_real_e1(config: Dict[str, Any], trials: List[TrialSpec]) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    LambdaClient = import_lambda_client()
    client = LambdaClient(region_name=config_region(config))
    function_name = config_function_name(config, "C")

    invocation_rows: List[Dict[str, Any]] = []
    trial_rows: List[Dict[str, Any]] = []

    for idx, trial in enumerate(trials, start=1):
        print(
            f"real E1 trial {idx}/{len(trials)}: "
            f"delay={trial.delay_seconds}s repetition={trial.repetition}"
        )

        warm_result = client.invoke(
            function_name,
            payload={
                "experiment": trial.experiment_name,
                "trial_id": trial.trial_id,
                "role": "warm_probe",
            },
            async_invoke=False,
        )
        warm_probe = normalize_invocation_result(warm_result, trial, "warm_probe", "C", function_name)
        invocation_rows.append(asdict(warm_probe))

        time.sleep(trial.delay_seconds)

        measured_result = client.invoke(
            function_name,
            payload={
                "experiment": trial.experiment_name,
                "trial_id": trial.trial_id,
                "role": "measured_call",
            },
            async_invoke=False,
        )
        measured_call = normalize_invocation_result(measured_result, trial, "measured_call", "C", function_name)
        invocation_rows.append(asdict(measured_call))

        trial_rows.append(build_e1_trial_result(trial, warm_probe, measured_call))

    return invocation_rows, trial_rows


def invoke_for_trial(
    client: Any,
    trial: TrialSpec,
    function_key: str,
    function_name: str,
    invocation_role: str,
    payload: Dict[str, Any],
) -> InvocationRecord:
    start_time = time.time()
    try:
        result = client.invoke(function_name, payload=payload, async_invoke=False)
    except Exception as exc:
        end_time = time.time()
        result = {
            "status": "error",
            "function_name": function_name,
            "start_time": start_time,
            "end_time": end_time,
            "duration_ms": (end_time - start_time) * 1000,
            "error": str(exc),
        }
    return normalize_invocation_result(result, trial, invocation_role, function_key, function_name)


def run_real_e2(
    config: Dict[str, Any],
    trials: List[TrialSpec],
    allow_config_updates: bool,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    LambdaClient = import_lambda_client()
    client = LambdaClient(region_name=config_region(config))
    function_names = {
        "A": config_function_name(config, "A"),
        "B": config_function_name(config, "B"),
        "C": config_function_name(config, "C"),
    }

    invocation_rows: List[Dict[str, Any]] = []
    trial_rows: List[Dict[str, Any]] = []
    config_update_count = 0

    for idx, trial in enumerate(trials, start=1):
        print(
            f"real E2 trial {idx}/{len(trials)}: group={trial.group} "
            f"delay={trial.delay_seconds}s repetition={trial.repetition}"
        )

        records: List[InvocationRecord] = []
        b_injection_success: Any = ""
        a_injection_success: Any = ""

        def payload(role: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            data = {
                "experiment": trial.experiment_name,
                "trial_id": trial.trial_id,
                "group": trial.group,
                "role": role,
            }
            if extra:
                data.update(extra)
            return data

        if trial.group == "delay_only_control":
            records.append(
                invoke_for_trial(
                    client,
                    trial,
                    "B",
                    function_names["B"],
                    "B_warmup",
                    payload("B_warmup", {"warmup": True}),
                )
            )
        elif trial.group == "inject_B_cold":
            if not allow_config_updates:
                raise RuntimeError("internal safety error: missing --allow-config-updates for inject_B_cold")
            b_injection_success = client.force_cold_start_by_env(function_names["B"])
            config_update_count += 1
        elif trial.group == "inject_A_cold_control":
            if not allow_config_updates:
                raise RuntimeError("internal safety error: missing --allow-config-updates for inject_A_cold_control")
            a_injection_success = client.force_cold_start_by_env(function_names["A"])
            config_update_count += 1
        else:
            raise ValueError(f"Unsupported real E2 group: {trial.group}")

        records.append(
            invoke_for_trial(
                client,
                trial,
                "C",
                function_names["C"],
                "C_warm_probe",
                payload("C_warm_probe"),
            )
        )

        a_role = "A_workflow_cold" if trial.group == "inject_A_cold_control" else "A_workflow"
        records.append(
            invoke_for_trial(
                client,
                trial,
                "A",
                function_names["A"],
                a_role,
                payload(a_role),
            )
        )

        b_role = "B_workflow_cold_delay" if trial.group == "inject_B_cold" else "B_workflow_delay"
        records.append(
            invoke_for_trial(
                client,
                trial,
                "B",
                function_names["B"],
                b_role,
                payload(b_role, {"sleep_ms": int(trial.delay_seconds) * 1000}),
            )
        )

        records.append(
            invoke_for_trial(
                client,
                trial,
                "C",
                function_names["C"],
                "C_workflow",
                payload("C_workflow"),
            )
        )

        invocation_rows.extend(asdict(record) for record in records)
        trial_rows.append(
            build_e2_trial_result(
                trial,
                records,
                b_injection_success=b_injection_success,
                a_injection_success=a_injection_success,
            )
        )

    return invocation_rows, trial_rows, config_update_count


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phase 1/2 dry-run and Phase 3A/3B real runner")
    parser.add_argument("--config", default="config/cascade_experiment.yaml", help="Path to YAML config")
    parser.add_argument("--experiment", required=True, help="Experiment name, e.g. E1_retention_sensitivity")
    parser.add_argument("--groups", default=None, help="Comma-separated groups to include")
    parser.add_argument("--delays", default=None, help="Comma-separated delay seconds to include")
    parser.add_argument("--repetitions", type=int, default=None, help="Override repetitions")
    parser.add_argument("--dry-run", action="store_true", help="Generate local dry-run artifacts only")
    parser.add_argument("--confirm-real-run", action="store_true", help="Allow real Lambda invocations")
    parser.add_argument(
        "--allow-config-updates",
        action="store_true",
        help="Allow Lambda configuration updates for E2 cold-injection groups",
    )
    parser.add_argument("--output-root", default=None, help="Override output root directory")
    parser.add_argument("--print-matrix", action="store_true", help="Print planned trial rows")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if args.dry_run and args.confirm_real_run:
        print("Choose either --dry-run or --confirm-real-run, not both.", file=sys.stderr)
        return 2

    if not args.dry_run and not args.confirm_real_run:
        print("Safety stop: use --dry-run or explicitly pass --confirm-real-run.", file=sys.stderr)
        return 2

    config_path = Path(args.config)
    config = load_config(config_path)

    if args.confirm_real_run and args.experiment not in {"E1_retention_sensitivity", "E2_cascade_validation"}:
        print("Real execution supports E1_retention_sensitivity and E2_cascade_validation only.", file=sys.stderr)
        return 2

    output_root = Path(args.output_root or config.get("output", {}).get("root_dir", "results"))
    experiment_id = utc_experiment_id(args.experiment)

    trials = build_trial_matrix(
        config=config,
        experiment_name=args.experiment,
        groups=parse_csv_list(args.groups),
        delays=parse_int_list(args.delays),
        repetitions=args.repetitions,
        experiment_id=experiment_id,
        dry_run=args.dry_run,
    )

    e2_real_supported_groups = {"delay_only_control", "inject_B_cold", "inject_A_cold_control"}
    e2_injection_groups = {"inject_B_cold", "inject_A_cold_control"}
    if args.confirm_real_run and args.experiment == "E2_cascade_validation":
        selected_groups = {trial.group for trial in trials}
        unsupported_groups = selected_groups - e2_real_supported_groups
        if unsupported_groups:
            print(
                "Phase 3B real E2 supports these groups only: "
                f"{', '.join(sorted(e2_real_supported_groups))}. "
                f"Unsupported: {', '.join(sorted(unsupported_groups))}",
                file=sys.stderr,
            )
            return 2
        if selected_groups & e2_injection_groups and not args.allow_config_updates:
            print(
                "Safety stop: E2 injection groups require --allow-config-updates before "
                "Lambda configuration can be touched.",
                file=sys.stderr,
            )
            return 2

    results_dir = ensure_results_dir(output_root, experiment_id)
    write_config_snapshot(config_path, results_dir)

    if args.confirm_real_run:
        config_update_count = 0
        if args.experiment == "E1_retention_sensitivity":
            invocation_rows, trial_rows = run_real_e1(config, trials)
        else:
            invocation_rows, trial_rows, config_update_count = run_real_e2(
                config,
                trials,
                allow_config_updates=args.allow_config_updates,
            )
        write_dicts_jsonl(invocation_rows, results_dir / "raw_invocations.jsonl")
        write_dicts_csv(invocation_rows, results_dir / "raw_invocations.csv", INVOCATION_FIELDNAMES)
        if args.experiment == "E2_cascade_validation":
            write_dicts_csv(trial_rows, results_dir / "trial_results.csv", E2_TRIAL_FIELDNAMES)
        else:
            write_dicts_csv(trial_rows, results_dir / "trial_results.csv")

        phase_label = "Phase 3A E1" if args.experiment == "E1_retention_sensitivity" else "Phase 3B E2"
        print(f"\n=== {phase_label} real run completed ===")
        print(f"experiment_id: {experiment_id}")
        print(f"results_dir: {results_dir}")
        print(f"trial_count: {len(trial_rows)}")
        print(f"lambda_invocations: {len(invocation_rows)}")
        print("CloudWatch queries: 0")
        print(f"Lambda configuration updates: {config_update_count}")
        return 0

    write_planned_trials_csv(trials, results_dir / "planned_trials.csv")
    write_planned_trials_jsonl(trials, results_dir / "planned_trials.jsonl")
    summary = summarize(trials)
    write_summary(summary, results_dir)

    print("\n=== Phase 1 dry-run completed ===")
    print(f"experiment_id: {experiment_id}")
    print(f"results_dir: {results_dir}")
    print(f"trial_count: {summary['trial_count']}")
    print(f"planned_lambda_invocations: {summary['planned_lambda_invocations']}")
    print(
        "estimated_wall_clock_delay_if_real: "
        f"{summary['estimated_wall_clock_delay_seconds_if_real']}s "
        f"({summary['estimated_wall_clock_delay_hours_if_real']}h)"
    )
    print("AWS calls: 0")
    print("Lambda invocations: 0")
    print("CloudWatch queries: 0")
    print("Output is dry-run/mock/planned data only.")

    if args.print_matrix:
        print_matrix(trials)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

