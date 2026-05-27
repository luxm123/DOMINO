import sys
import os
import time
import argparse
import statistics
from tqdm import tqdm

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../..')))

from orchestrator.lambda_client import LambdaClient
from orchestrator.workflow_executor import WorkflowExecutor
from orchestrator.event_logger import EventLogger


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


def _base_name(fn):
    return fn.split(':', 1)[0]


def _update_tau_sec(client, function_names, tau_sec):
    for fn in function_names:
        fn = _base_name(fn)
        cfg = client.client.get_function_configuration(FunctionName=fn)
        env = cfg.get('Environment', {}).get('Variables', {}) or {}
        env['SIMULATED_TAU_SEC'] = str(tau_sec)
        client.client.update_function_configuration(
            FunctionName=fn,
            Environment={'Variables': env},
        )
        waiter = client.client.get_waiter('function_updated')
        waiter.wait(FunctionName=fn, WaiterConfig={'Delay': 2, 'MaxAttempts': 60})


def _update_env_vars(client, function_names, updates):
    for fn in function_names:
        fn = _base_name(fn)
        cfg = client.client.get_function_configuration(FunctionName=fn)
        env = cfg.get('Environment', {}).get('Variables', {}) or {}
        env.update({k: str(v) for k, v in updates.items()})
        client.client.update_function_configuration(
            FunctionName=fn,
            Environment={'Variables': env},
        )
        waiter = client.client.get_waiter('function_updated')
        waiter.wait(FunctionName=fn, WaiterConfig={'Delay': 2, 'MaxAttempts': 60})


def _set_reserved_concurrency(client, function_names, reserved_concurrency):
    for fn in function_names:
        fn = _base_name(fn)
        if reserved_concurrency is None:
            continue
        if reserved_concurrency < 0:
            try:
                client.client.delete_function_concurrency(FunctionName=fn)
            except Exception as e:
                print(f"warning: failed to delete reserved concurrency for {fn}: {e}")
            continue
        try:
            client.client.put_function_concurrency(
                FunctionName=fn,
                ReservedConcurrentExecutions=int(reserved_concurrency),
            )
        except Exception as e:
            print(f"warning: failed to set reserved concurrency for {fn}: {e}")


def _keep_warm(client, function_names, wait_sec, interval_sec):
    end = time.time() + wait_sec
    while time.time() < end:
        for fn in function_names:
            client.invoke(fn, payload={'warmup': True})
        time.sleep(interval_sec)


def run(
    count,
    chain,
    output_dir,
    tau_sec=None,
    idle_buffer_sec=1.0,
    keepalive_interval_sec=1.0,
    scenario='all',
    reserved_concurrency=None,
    real_reset=False,
    reset_method='env',
):
    os.makedirs(output_dir, exist_ok=True)

    client = LambdaClient()
    executor = WorkflowExecutor(client)
    logger = EventLogger(output_dir=output_dir)

    if tau_sec is not None:
        _update_tau_sec(client, chain, tau_sec)

    if reserved_concurrency is not None:
        _set_reserved_concurrency(client, chain, reserved_concurrency)

    scenario_defs = [
        ('all_warm', 'all_warm', {'mode': 'warm'}),
        ('all_cold', 'all_cold', {'mode': 'all_cold'}),
        ('only_a_cold', 'only_a_cold', {'mode': 'only_a_cold'}),
        ('only_b_cold', 'only_b_cold', {'mode': 'only_b_cold'}),
    ]

    summaries = {}

    for scenario_name, exp_name, cfg in scenario_defs:
        if scenario != 'all' and scenario_name != scenario:
            continue

        if scenario_name == 'all_warm':
            _update_env_vars(client, chain, {'FORCE_WARM': '1'})
        else:
            _update_env_vars(client, chain, {'FORCE_WARM': '0'})
        for fn in chain:
            client.invoke(fn, payload={'warmup': True})

        latencies = []
        print(f"\n--- Scenario: {scenario_name} ---")

        for _ in tqdm(range(count)):
            mode = cfg['mode']

            if mode == 'warm':
                for fn in chain:
                    client.invoke(fn, payload={'warmup': True})
                res = executor.execute_chain(chain)
                logger.log_workflow(exp_name, res)
                latencies.append(res['total_latency_ms'])
                time.sleep(0.2)
                continue

            tau_to_use = tau_sec if tau_sec is not None else 4.0
            idle_sec = float(tau_to_use) + float(idle_buffer_sec)

            if mode == 'all_cold':
                if real_reset:
                    for fn in chain:
                        base_fn = _base_name(fn)
                        ok = client.force_cold_start_by_env(base_fn) if reset_method == 'env' else client.force_cold_start(base_fn)
                        if not ok:
                            print(f"warning: failed to force cold start for {base_fn}")
                    time.sleep(2.0)
                else:
                    time.sleep(idle_sec)
                res = executor.execute_chain(chain)
                logger.log_workflow(exp_name, res)
                latencies.append(res['total_latency_ms'])
                time.sleep(0.2)
                continue

            if mode == 'only_a_cold':
                if real_reset:
                    base_fn = _base_name(chain[0])
                    ok = client.force_cold_start_by_env(base_fn) if reset_method == 'env' else client.force_cold_start(base_fn)
                    if not ok:
                        print(f"warning: failed to force cold start for {base_fn}")
                    time.sleep(2.0)
                    for fn in chain[1:]:
                        client.invoke(fn, payload={'warmup': True})
                else:
                    _keep_warm(client, chain[1:], idle_sec, keepalive_interval_sec)
                res = executor.execute_chain(chain, ping_others=True, ping_interval_sec=keepalive_interval_sec)
                logger.log_workflow(exp_name, res)
                latencies.append(res['total_latency_ms'])
                time.sleep(0.2)
                continue

            if mode == 'only_b_cold':
                if real_reset:
                    base_fn = _base_name(chain[1])
                    ok = client.force_cold_start_by_env(base_fn) if reset_method == 'env' else client.force_cold_start(base_fn)
                    if not ok:
                        print(f"warning: failed to force cold start for {base_fn}")
                    time.sleep(2.0)
                    client.invoke(chain[0], payload={'warmup': True})
                    client.invoke(chain[2], payload={'warmup': True})
                else:
                    _keep_warm(client, [chain[0], chain[2]], idle_sec, keepalive_interval_sec)
                    client.invoke(chain[0], payload={'warmup': True})
                    client.invoke(chain[2], payload={'warmup': True})
                res = executor.execute_chain(chain, ping_others=False)
                logger.log_workflow(exp_name, res)
                latencies.append(res['total_latency_ms'])
                time.sleep(0.2)
                continue

        summaries[scenario_name] = _summarize(latencies)

    print("\n=== Summary (E2E) ===")
    for scenario, s in summaries.items():
        print(f"{scenario}: p50={s['p50_ms']:.1f}ms p95={s['p95_ms']:.1f}ms p99={s['p99_ms']:.1f}ms mean={s['mean_ms']:.1f}ms")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--count', type=int, default=200)
    parser.add_argument('--chain', type=str, default='cs_a,cs_b,cs_c')
    parser.add_argument('--output-dir', type=str, default='data/exp3_cascade')
    parser.add_argument('--tau-sec', type=float, default=None)
    parser.add_argument('--idle-buffer-sec', type=float, default=1.0)
    parser.add_argument('--keepalive-interval-sec', type=float, default=1.0)
    parser.add_argument('--scenario', type=str, default='all', choices=['all', 'all_warm', 'all_cold', 'only_a_cold', 'only_b_cold'])
    parser.add_argument('--reserved-concurrency', type=int, default=None)
    parser.add_argument('--real-reset', action='store_true')
    parser.add_argument('--reset-method', type=str, default='env', choices=['env', 'mem'])
    args = parser.parse_args()

    chain = [x.strip() for x in args.chain.split(',') if x.strip()]
    run(
        count=args.count,
        chain=chain,
        output_dir=args.output_dir,
        tau_sec=args.tau_sec,
        idle_buffer_sec=args.idle_buffer_sec,
        keepalive_interval_sec=args.keepalive_interval_sec,
        scenario=args.scenario,
        reserved_concurrency=args.reserved_concurrency,
        real_reset=args.real_reset,
        reset_method=args.reset_method,
    )


if __name__ == '__main__':
    main()

