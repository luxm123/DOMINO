#!/usr/bin/env python
"""
Phase 2 local summarizer for DOMINO cascade validation.

Safety guarantees:
- Does not import boto3.
- Does not import LambdaClient.
- Does not call AWS.
- Does not invoke Lambda.
- Does not query CloudWatch.

It reads local Phase 1 dry-run outputs under results/<experiment_id>/ and writes:
- results/<experiment_id>/summary_by_condition.csv

It is also forward-compatible with future real trial_results.csv files.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


def read_csv_rows(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def read_jsonl_rows(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def to_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def to_int(value: Any, default: int = 0) -> int:
    v = to_float(value, None)
    return default if v is None else int(v)


def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "t"}


def percentile(values: List[float], p: float) -> Optional[float]:
    values = [float(v) for v in values if v is not None]
    if not values:
        return None
    values.sort()
    if len(values) == 1:
        return values[0]
    k = (len(values) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(values) - 1)
    if f == c:
        return values[f]
    return values[f] * (c - k) + values[c] * (k - f)


def mean(values: List[float]) -> Optional[float]:
    values = [float(v) for v in values if v is not None]
    return statistics.mean(values) if values else None


def discover_result_dirs(results_root: Path, experiment_id: Optional[str]) -> List[Path]:
    if experiment_id:
        path = results_root / experiment_id
        if not path.exists():
            raise FileNotFoundError(f"Experiment result directory not found: {path}")
        return [path]

    if not results_root.exists():
        raise FileNotFoundError(f"Results root not found: {results_root}")

    dirs = [p for p in results_root.iterdir() if p.is_dir()]
    # Keep only directories that look like Phase 1/2 result dirs.
    dirs = [
        p for p in dirs
        if (p / "planned_trials.csv").exists()
        or (p / "planned_trials.jsonl").exists()
        or (p / "trial_results.csv").exists()
    ]
    return sorted(dirs)


def summarize_planned_trials(result_dir: Path) -> List[Dict[str, Any]]:
    """Summarize Phase 1 planned_trials.* output."""
    rows = read_csv_rows(result_dir / "planned_trials.csv")
    if not rows:
        rows = read_jsonl_rows(result_dir / "planned_trials.jsonl")
    if not rows:
        return []

    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for row in rows:
        key = (
            row.get("experiment_id", result_dir.name),
            row.get("experiment_name", ""),
            row.get("group", ""),
            row.get("delay_seconds", ""),
        )
        groups.setdefault(key, []).append(row)

    summaries: List[Dict[str, Any]] = []
    for (experiment_id, experiment_name, group, delay_seconds), items in sorted(groups.items()):
        planned_invocations = [to_int(x.get("planned_invocation_count"), 0) for x in items]
        repetitions = [to_int(x.get("repetition"), 0) for x in items]
        summaries.append({
            "experiment_id": experiment_id,
            "experiment_name": experiment_name,
            "group": group,
            "delay_seconds": int(float(delay_seconds)) if str(delay_seconds) != "" else "",
            "record_type": "planned_dry_run",
            "trial_count": len(items),
            "repetition_min": min(repetitions) if repetitions else "",
            "repetition_max": max(repetitions) if repetitions else "",
            "planned_lambda_invocations_total": sum(planned_invocations),
            "planned_lambda_invocations_mean": round(mean(planned_invocations) or 0.0, 3),
            "C_recycled_rate": "",
            "C_cold_start_rate": "",
            "B_injection_success_rate": "",
            "workflow_latency_mean_ms": "",
            "workflow_latency_p50_ms": "",
            "workflow_latency_p95_ms": "",
            "workflow_latency_p99_ms": "",
            "warmup_count_mean": "",
            "estimated_cost_total": "",
            "estimated_cost_mean": "",
            "dry_run": True,
            "mock_data": True,
            "source_result_dir": str(result_dir),
        })
    return summaries


def summarize_trial_results(result_dir: Path) -> List[Dict[str, Any]]:
    """Summarize future real or mock trial_results.csv output."""
    rows = read_csv_rows(result_dir / "trial_results.csv")
    if not rows:
        return []

    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for row in rows:
        key = (
            row.get("experiment_id", result_dir.name),
            row.get("experiment_name", ""),
            row.get("group", ""),
            row.get("delay_seconds", ""),
        )
        groups.setdefault(key, []).append(row)

    summaries: List[Dict[str, Any]] = []
    for (experiment_id, experiment_name, group, delay_seconds), items in sorted(groups.items()):
        c_recycled = [to_bool(x.get("C_recycled")) for x in items if x.get("C_recycled", "") != ""]
        c_cold = [to_bool(x.get("C_cold_start")) for x in items if x.get("C_cold_start", "") != ""]
        b_inj = [to_bool(x.get("B_injection_success")) for x in items if x.get("B_injection_success", "") != ""]
        latencies = [to_float(x.get("workflow_latency_ms")) for x in items]
        latencies = [x for x in latencies if x is not None]
        warmup_counts = [to_float(x.get("warmup_count")) for x in items]
        warmup_counts = [x for x in warmup_counts if x is not None]
        costs = [to_float(x.get("estimated_cost")) for x in items]
        costs = [x for x in costs if x is not None]

        summaries.append({
            "experiment_id": experiment_id,
            "experiment_name": experiment_name,
            "group": group,
            "delay_seconds": int(float(delay_seconds)) if str(delay_seconds) != "" else "",
            "record_type": "trial_results",
            "trial_count": len(items),
            "repetition_min": "",
            "repetition_max": "",
            "planned_lambda_invocations_total": "",
            "planned_lambda_invocations_mean": "",
            "C_recycled_rate": round(sum(c_recycled) / len(c_recycled), 6) if c_recycled else "",
            "C_cold_start_rate": round(sum(c_cold) / len(c_cold), 6) if c_cold else "",
            "B_injection_success_rate": round(sum(b_inj) / len(b_inj), 6) if b_inj else "",
            "workflow_latency_mean_ms": round(mean(latencies), 3) if latencies else "",
            "workflow_latency_p50_ms": round(percentile(latencies, 50), 3) if latencies else "",
            "workflow_latency_p95_ms": round(percentile(latencies, 95), 3) if latencies else "",
            "workflow_latency_p99_ms": round(percentile(latencies, 99), 3) if latencies else "",
            "warmup_count_mean": round(mean(warmup_counts), 3) if warmup_counts else "",
            "estimated_cost_total": round(sum(costs), 9) if costs else "",
            "estimated_cost_mean": round(mean(costs), 9) if costs else "",
            "dry_run": "",
            "mock_data": "",
            "source_result_dir": str(result_dir),
        })
    return summaries


def write_csv(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "experiment_id",
        "experiment_name",
        "group",
        "delay_seconds",
        "record_type",
        "trial_count",
        "repetition_min",
        "repetition_max",
        "planned_lambda_invocations_total",
        "planned_lambda_invocations_mean",
        "C_recycled_rate",
        "C_cold_start_rate",
        "B_injection_success_rate",
        "workflow_latency_mean_ms",
        "workflow_latency_p50_ms",
        "workflow_latency_p95_ms",
        "workflow_latency_p99_ms",
        "warmup_count_mean",
        "estimated_cost_total",
        "estimated_cost_mean",
        "dry_run",
        "mock_data",
        "source_result_dir",
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def print_rows(rows: List[Dict[str, Any]]) -> None:
    if not rows:
        print("No rows to summarize.")
        return

    print("\n=== summary_by_condition ===")
    for row in rows:
        print(
            f"{row.get('experiment_name')} | group={row.get('group')} | "
            f"delay={row.get('delay_seconds')} | record_type={row.get('record_type')} | "
            f"trial_count={row.get('trial_count')} | "
            f"planned_invocations={row.get('planned_lambda_invocations_total')}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local Phase 2 summarizer for DOMINO cascade validation")
    parser.add_argument("--results-dir", default="results", help="Root results directory or a single experiment result directory")
    parser.add_argument("--experiment-id", default=None, help="Optional experiment id under --results-dir")
    parser.add_argument("--print-summary", action="store_true", help="Print summaries to stdout")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    root = Path(args.results_dir)

    if (root / "planned_trials.csv").exists() or (root / "trial_results.csv").exists():
        result_dirs = [root]
    else:
        result_dirs = discover_result_dirs(root, args.experiment_id)

    if not result_dirs:
        print(f"No result directories found under: {root}")
        return 1

    all_rows: List[Dict[str, Any]] = []
    for result_dir in result_dirs:
        rows = summarize_trial_results(result_dir)
        if not rows:
            rows = summarize_planned_trials(result_dir)
        if not rows:
            print(f"warning: no summarizable data in {result_dir}")
            continue

        out_path = result_dir / "summary_by_condition.csv"
        write_csv(out_path, rows)
        print(f"wrote {out_path}")
        all_rows.extend(rows)

    if args.print_summary:
        print_rows(all_rows)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
