#!/usr/bin/env python
"""
Phase 1 dry-run trial matrix generator for DOMINO cascade validation.

Safety guarantees for Phase 1:
- Does not import boto3.
- Does not import LambdaClient.
- Does not call AWS.
- Does not invoke Lambda.
- Does not update Lambda configuration.
- Does not sleep for real delay values.

It only reads a YAML config, builds a planned trial matrix, prints optional
matrix output, and writes local dry-run artifacts under results/<experiment_id>/.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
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
                        dry_run=True,
                        planned_invocation_count=len(roles),
                        planned_invocation_roles=";".join(roles),
                        mock_data=True,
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


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phase 1 dry-run matrix generator for cascade validation")
    parser.add_argument("--config", default="config/cascade_experiment.yaml", help="Path to YAML config")
    parser.add_argument("--experiment", required=True, help="Experiment name, e.g. E1_retention_sensitivity")
    parser.add_argument("--groups", default=None, help="Comma-separated groups to include")
    parser.add_argument("--delays", default=None, help="Comma-separated delay seconds to include")
    parser.add_argument("--repetitions", type=int, default=None, help="Override repetitions")
    parser.add_argument("--dry-run", action="store_true", help="Required in Phase 1")
    parser.add_argument("--output-root", default=None, help="Override output root directory")
    parser.add_argument("--print-matrix", action="store_true", help="Print planned trial rows")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if not args.dry_run:
        print("Phase 1 supports dry-run only. Re-run with --dry-run.", file=sys.stderr)
        return 2

    config_path = Path(args.config)
    config = load_config(config_path)

    output_root = Path(args.output_root or config.get("output", {}).get("root_dir", "results"))
    experiment_id = utc_experiment_id(args.experiment)

    trials = build_trial_matrix(
        config=config,
        experiment_name=args.experiment,
        groups=parse_csv_list(args.groups),
        delays=parse_int_list(args.delays),
        repetitions=args.repetitions,
        experiment_id=experiment_id,
    )

    results_dir = ensure_results_dir(output_root, experiment_id)
    write_config_snapshot(config_path, results_dir)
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
