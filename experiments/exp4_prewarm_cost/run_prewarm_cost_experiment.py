import sys
import os
import time
import json
import argparse
import statistics
import threading
import random
from tqdm import tqdm

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../..')))

from orchestrator.lambda_client import LambdaClient
from orchestrator.dag_executor import DAGExecutor
from orchestrator.event_logger import EventLogger
from orchestrator.markov_model import MarkovModel


WORKFLOWS = {
    'chain': {
        'start_node': 'v_a',
        'nodes': {
            'v_a': {'next': ['v_b']},
            'v_b': {'next': ['v_c']},
            'v_c': {'next': []}
        }
    },
    'fanout': {
        'start_node': 'i_a',
        'nodes': {
            'i_a': {'next': ['i_b', 'i_c']},
            'i_b': {'next': ['i_d']},
            'i_c': {'next': ['i_d']},
            'i_d': {'next': []}
        }
    },
    'branch': {
        'start_node': 'e_a',
        'nodes': {
            'e_a': {'next': ['e_b', 'e_c'], 'prob': [0.5, 0.5]},
            'e_b': {'next': ['e_d']},
            'e_c': {'next': ['e_d']},
            'e_d': {'next': []}
        }
    }
}


def _percentile(values, p):
    if not values:
        return 0.0
    values_sorted = sorted(values)
    k = (len(values_sorted) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(values_sorted) - 1)
    if f == c:
        return float(values_sorted[f])
    d0 = values_sorted[f] * (c - k)
    d1 = values_sorted[c] * (k - f)
    return float(d0 + d1)


def _summarize(values):
    return {
        'p50_ms': _percentile(values, 50),
        'p95_ms': _percentile(values, 95),
        'p99_ms': _percentile(values, 99),
        'mean_ms': statistics.mean(values) if values else 0.0,
    }


class WarmupService:
    def __init__(self, client, functions, interval_sec):
        self.client = client
        self.functions = list(functions)
        self.interval_sec = float(interval_sec)
        self.stop_flag = False
        self.thread = None
        self.lock = threading.Lock()
        self.warmup_calls = 0
        self.warmup_errors = 0

    def start(self):
        self.stop_flag = False

        def loop():
            marker = {'warmup': True}
            while not self.stop_flag:
                for fn in self.functions:
                    res = self.client.invoke(fn, payload=marker, async_invoke=False)
                    with self.lock:
                        self.warmup_calls += 1
                        if res.get('status') != 'success':
                            self.warmup_errors += 1
                time.sleep(self.interval_sec)

        self.thread = threading.Thread(target=loop)
        self.thread.daemon = True
        self.thread.start()

    def stop(self):
        self.stop_flag = True

    def snapshot(self):
        with self.lock:
            return {'warmup_calls': self.warmup_calls, 'warmup_errors': self.warmup_errors}


def _critical_path_nodes(dag):
    nodes = dag.get('nodes', {})
    start = dag.get('start_node')
    path = []
    cur = start
    visited = set()
    while cur and cur not in visited:
        visited.add(cur)
        path.append(cur)
        cfg = nodes.get(cur, {})
        succ = cfg.get('next', [])
        probs = cfg.get('prob')
        if not succ:
            break
        if probs:
            mx = max(probs)
            idx = probs.index(mx)
            cur = succ[idx]
        else:
            cur = succ[0]
    return set(path)


def _domino_plan_nodes(dag, model_params=None, variant='domino'):
    model = MarkovModel(dag, model_params=model_params, variant=variant)
    warmup_table = model.compute_optimal_warmup()
    nodes = set()
    nodes.add(dag.get('start_node'))
    for _, info in warmup_table.items():
        for s in info.get('successors_to_warm', []):
            nodes.add(s)
    return nodes


def _plan_nodes(method, dag, model_params):
    all_nodes = set(dag.get('nodes', {}).keys())
    if method == 'all':
        return all_nodes
    if method == 'critical_path':
        return _critical_path_nodes(dag)
    if method == 'domino':
        return _domino_plan_nodes(dag, model_params=model_params, variant='domino')
    raise ValueError(f'unknown method: {method}')


def _run_workload(executor, dag, workflow_count, gap_sec, logger, exp_name):
    latencies = []
    for _ in tqdm(range(workflow_count)):
        res = executor.execute_dag(dag, strategy='vanilla')
        logger.log_workflow(exp_name, res)
        latencies.append(res['total_latency_ms'])
        if gap_sec > 0:
            time.sleep(gap_sec)
    return latencies


def _run_workload_idle_burst(executor, dag, cycles, burst_size, idle_sec, inter_arrival_sec, logger, exp_name):
    latencies = []
    for _ in range(cycles):
        for _ in tqdm(range(burst_size), leave=False):
            res = executor.execute_dag(dag, strategy='vanilla')
            logger.log_workflow(exp_name, res)
            latencies.append(res['total_latency_ms'])
            if inter_arrival_sec > 0:
                time.sleep(inter_arrival_sec)
        if idle_sec > 0:
            time.sleep(idle_sec)
    return latencies


def _run_workload_idle_burst_with_cycle_hook(
    executor, dag, cycles, burst_size, idle_sec, inter_arrival_sec, logger, exp_name, on_cycle_start
):
    latencies = []
    for cycle_idx in range(cycles):
        if on_cycle_start:
            on_cycle_start(cycle_idx)
        if idle_sec > 0:
            time.sleep(idle_sec)
        for _ in tqdm(range(burst_size), leave=False):
            res = executor.execute_dag(dag, strategy='vanilla')
            logger.log_workflow(exp_name, res)
            latencies.append(res['total_latency_ms'])
            if inter_arrival_sec > 0:
                time.sleep(inter_arrival_sec)
    return latencies


def _measure_warm_baseline(executor, dag, warm_nodes, warmup_rounds, burst_size, logger, exp_name):
    marker = {'warmup': True}
    for _ in range(warmup_rounds):
        for fn in warm_nodes:
            executor.client.invoke(fn, payload=marker, async_invoke=False)
    latencies = []
    for _ in tqdm(range(burst_size)):
        res = executor.execute_dag(dag, strategy='vanilla')
        logger.log_workflow(exp_name, res)
        latencies.append(res['total_latency_ms'])
    return latencies


def _apply_env(client, function_names, updates):
    function_names = list(function_names)
    for fn in function_names:
        max_retries = 10
        for attempt in range(max_retries):
            try:
                cfg = client.client.get_function_configuration(FunctionName=fn)
                env = cfg.get('Environment', {}).get('Variables', {}) or {}
                for k, v in updates.items():
                    if v is None:
                        env.pop(k, None)
                    else:
                        env[k] = str(v)
                client.client.update_function_configuration(
                    FunctionName=fn,
                    Environment={'Variables': env},
                )
                waiter = client.client.get_waiter('function_updated')
                waiter.wait(
                    FunctionName=fn,
                    WaiterConfig={'Delay': 2, 'MaxAttempts': 60},
                )
                break
            except (
                client.client.exceptions.ResourceConflictException,
                client.client.exceptions.TooManyRequestsException,
                client.client.exceptions.ServiceException,
            ):
                if attempt < max_retries - 1:
                    time.sleep((2 ** attempt) + random.random())
                    continue
                raise


def _parse_csv_list(s):
    if not s:
        return []
    out = []
    for x in s.split(','):
        x = x.strip()
        if x:
            out.append(x)
    return out


def _force_cold_start_env(client, function_names, env_key='COLD_TOKEN'):
    for fn in function_names:
        ok = client.force_cold_start_by_env(fn, env_key=env_key)
        if not ok:
            raise RuntimeError(f'force_cold_start_by_env failed: {fn}')


def search_min_cost(
    dag_name,
    dag,
    method,
    interval_candidates,
    output_dir,
    baseline_p99,
    target_p99,
    workload,
    workflow_count,
    gap_sec,
    cycles,
    burst_size,
    idle_sec,
    inter_arrival_sec,
    experiment_mode,
    inject_nodes,
    inject_env_key,
    model_params,
    client,
    executor,
    logger,
):
    os.makedirs(output_dir, exist_ok=True)

    results = []

    plan_nodes = _plan_nodes(method, dag, model_params=model_params)
    plan_nodes = list(sorted(plan_nodes))

    for interval in interval_candidates:
        exp_name = f"exp4_{dag_name}_{method}_int{int(interval)}"
        service = WarmupService(client=client, functions=plan_nodes, interval_sec=interval)
        service.start()
        t0 = time.time()
        try:
            if workload == 'steady':
                lat = _run_workload(executor, dag, workflow_count=workflow_count, gap_sec=gap_sec, logger=logger, exp_name=exp_name)
            else:
                if experiment_mode == 'real_inject':
                    def on_cycle_start(_):
                        _force_cold_start_env(client, inject_nodes, env_key=inject_env_key)

                    lat = _run_workload_idle_burst_with_cycle_hook(
                        executor, dag, cycles=cycles, burst_size=burst_size, idle_sec=idle_sec,
                        inter_arrival_sec=inter_arrival_sec, logger=logger, exp_name=exp_name, on_cycle_start=on_cycle_start
                    )
                else:
                    lat = _run_workload_idle_burst(
                        executor, dag, cycles=cycles, burst_size=burst_size, idle_sec=idle_sec,
                        inter_arrival_sec=inter_arrival_sec, logger=logger, exp_name=exp_name
                    )
        finally:
            service.stop()
        t1 = time.time()

        s = _summarize(lat)
        w = service.snapshot()
        duration_sec = max(1e-6, t1 - t0)
        warmup_per_min = w['warmup_calls'] / duration_sec * 60.0

        row = {
            'dag': dag_name,
            'method': method,
            'interval_sec': float(interval),
            'plan_nodes': plan_nodes,
            'target_p99_ms': target_p99,
            'baseline_p99_ms': baseline_p99,
            'p50_ms': s['p50_ms'],
            'p95_ms': s['p95_ms'],
            'p99_ms': s['p99_ms'],
            'mean_ms': s['mean_ms'],
            'warmup_calls': w['warmup_calls'],
            'warmup_errors': w['warmup_errors'],
            'warmup_calls_per_min': warmup_per_min,
            'duration_sec': duration_sec,
            'meets_target': s['p99_ms'] <= target_p99,
            'experiment_mode': experiment_mode,
            'inject_nodes': inject_nodes,
        }
        results.append(row)

        with open(os.path.join(output_dir, f"{exp_name}_summary.json"), 'w', encoding='utf-8') as f:
            json.dump(row, f, ensure_ascii=False, indent=2)

    feasible = [r for r in results if r['meets_target']]
    if feasible:
        best = min(feasible, key=lambda r: (r['warmup_calls_per_min'], r['warmup_calls'], r['interval_sec']))
    else:
        best = min(results, key=lambda r: (abs(r['p99_ms'] - target_p99), r['warmup_calls_per_min']))

    with open(os.path.join(output_dir, f"exp4_{dag_name}_{method}_best.json"), 'w', encoding='utf-8') as f:
        json.dump(best, f, ensure_ascii=False, indent=2)

    return best


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dag', type=str, default='branch', choices=sorted(WORKFLOWS.keys()))
    parser.add_argument('--methods', type=str, default='all,critical_path,domino')
    parser.add_argument('--intervals', type=str, default='5,10,20,30,60,120,300')
    parser.add_argument('--output-dir', type=str, default='data/exp4_prewarm_cost')
    parser.add_argument('--margin-ms', type=float, default=300.0)
    parser.add_argument('--warm-baseline-burst', type=int, default=50)
    parser.add_argument('--warm-baseline-rounds', type=int, default=3)
    parser.add_argument('--workload', type=str, default='idle_burst', choices=['steady', 'idle_burst'])
    parser.add_argument('--workflow-count', type=int, default=300)
    parser.add_argument('--gap-sec', type=float, default=1.0)
    parser.add_argument('--cycles', type=int, default=6)
    parser.add_argument('--burst-size', type=int, default=50)
    parser.add_argument('--idle-sec', type=float, default=300.0)
    parser.add_argument('--inter-arrival-sec', type=float, default=0.5)
    parser.add_argument('--experiment-mode', type=str, default='simulated', choices=['simulated', 'real_inject'])
    parser.add_argument('--simulated-tau-sec', type=float, default=120.0)
    parser.add_argument('--inject-nodes', type=str, default='')
    parser.add_argument('--inject-env-key', type=str, default='COLD_TOKEN')
    parser.add_argument('--branch-threshold', type=float, default=0.7)
    parser.add_argument('--multihop-depth', type=int, default=2)
    args = parser.parse_args()

    methods = [m.strip() for m in args.methods.split(',') if m.strip()]
    intervals = [float(x.strip()) for x in args.intervals.split(',') if x.strip()]

    model_params = {'branch_threshold': args.branch_threshold, 'multihop_depth': args.multihop_depth}

    dag = WORKFLOWS[args.dag]
    all_nodes = set(dag.get('nodes', {}).keys())

    client = LambdaClient()
    executor = DAGExecutor(client)
    logger = EventLogger(output_dir=args.output_dir)

    if args.experiment_mode == 'real_inject':
        env_updates = {'COLD_DETECT_MODE': 'real'}
    else:
        env_updates = {'COLD_DETECT_MODE': 'simulated', 'SIMULATED_TAU_SEC': args.simulated_tau_sec}
    _apply_env(client, all_nodes, env_updates)

    inject_nodes = _parse_csv_list(args.inject_nodes)
    if not inject_nodes and args.experiment_mode == 'real_inject':
        inject_nodes = [dag.get('start_node')]

    if args.experiment_mode == 'real_inject':
        baseline_interval = min([float(x) for x in intervals]) if intervals else 5.0
        baseline_service = WarmupService(client=client, functions=list(sorted(all_nodes)), interval_sec=baseline_interval)
        baseline_service.start()
        try:
            baseline_exp = f"exp4_{args.dag}_baseline_allwarm_real"
            def on_cycle_start(_):
                _force_cold_start_env(client, inject_nodes, env_key=args.inject_env_key)
            baseline_lat = _run_workload_idle_burst_with_cycle_hook(
                executor, dag, cycles=args.cycles, burst_size=args.burst_size, idle_sec=args.idle_sec,
                inter_arrival_sec=args.inter_arrival_sec, logger=logger, exp_name=baseline_exp, on_cycle_start=on_cycle_start
            )
        finally:
            baseline_service.stop()
        baseline_p99 = _summarize(baseline_lat)['p99_ms']
        target_p99 = baseline_p99 + float(args.margin_ms)
        baseline_meta = {'baseline_interval_sec': baseline_interval}
    else:
        baseline_exp = f"exp4_{args.dag}_baseline_allwarm"
        baseline_lat = _measure_warm_baseline(
            executor, dag, warm_nodes=all_nodes, warmup_rounds=args.warm_baseline_rounds, burst_size=args.warm_baseline_burst,
            logger=logger, exp_name=baseline_exp
        )
        baseline_p99 = _summarize(baseline_lat)['p99_ms']
        target_p99 = baseline_p99 + float(args.margin_ms)
        baseline_meta = {'warm_baseline_rounds': args.warm_baseline_rounds, 'warm_baseline_burst': args.warm_baseline_burst}

    with open(os.path.join(args.output_dir, f"exp4_{args.dag}_target.json"), 'w', encoding='utf-8') as f:
        json.dump(
            {
                'baseline_p99_ms': baseline_p99,
                'target_p99_ms': target_p99,
                'env': env_updates,
                'experiment_mode': args.experiment_mode,
                'inject_nodes': inject_nodes,
                'baseline_meta': baseline_meta,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    best_rows = []
    for method in methods:
        best = search_min_cost(
            dag_name=args.dag,
            dag=dag,
            method=method,
            interval_candidates=intervals,
            output_dir=args.output_dir,
            baseline_p99=baseline_p99,
            target_p99=target_p99,
            workload=args.workload,
            workflow_count=args.workflow_count,
            gap_sec=args.gap_sec,
            cycles=args.cycles,
            burst_size=args.burst_size,
            idle_sec=args.idle_sec,
            inter_arrival_sec=args.inter_arrival_sec,
            experiment_mode=args.experiment_mode,
            inject_nodes=inject_nodes,
            inject_env_key=args.inject_env_key,
            model_params=model_params,
            client=client,
            executor=executor,
            logger=logger,
        )
        best_rows.append(best)
        print(f"\nBEST {method}: interval={best['interval_sec']}s warmup/min={best['warmup_calls_per_min']:.2f} p99={best['p99_ms']:.1f} target={best['target_p99_ms']:.1f} nodes={len(best['plan_nodes'])}")

    with open(os.path.join(args.output_dir, f"exp4_{args.dag}_best_all.json"), 'w', encoding='utf-8') as f:
        json.dump(best_rows, f, ensure_ascii=False, indent=2)


if __name__ == '__main__':
    main()

