import sys
import os
import time
import argparse
import statistics
from tqdm import tqdm

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../..')))

from orchestrator.lambda_client import LambdaClient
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


def _update_env_vars(client, function_names, updates):
    for fn in function_names:
        cfg = client.client.get_function_configuration(FunctionName=fn)
        env = cfg.get('Environment', {}).get('Variables', {}) or {}
        env.update({k: str(v) for k, v in updates.items()})
        client.client.update_function_configuration(
            FunctionName=fn,
            Environment={'Variables': env},
        )
        waiter = client.client.get_waiter('function_updated')
        waiter.wait(FunctionName=fn, WaiterConfig={'Delay': 2, 'MaxAttempts': 60})


def _ensure_timeout(client, function_name, timeout_sec):
    cfg = client.client.get_function_configuration(FunctionName=function_name)
    current = int(cfg.get('Timeout', 3))
    target = min(900, max(current, int(timeout_sec)))
    if target == current:
        return
    client.client.update_function_configuration(FunctionName=function_name, Timeout=target)
    waiter = client.client.get_waiter('function_updated')
    waiter.wait(FunctionName=function_name, WaiterConfig={'Delay': 2, 'MaxAttempts': 60})


def run(count, chain, b_sleep_sec, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    client = LambdaClient()
    logger = EventLogger(output_dir=output_dir)

    _update_env_vars(client, chain, {'FORCE_WARM': '0', 'COLD_DETECT_MODE': 'real', 'SIMULATED_TAU_SEC': '3600'})
    _ensure_timeout(client, chain[1], int(b_sleep_sec) + 30)

    for fn in chain:
        client.invoke(fn, payload={'warmup': True})

    latencies = []
    b_container_ids = set()
    c_container_ids = set()
    b_log_streams = set()
    c_log_streams = set()
    b_errors = 0
    c_errors = 0
    exp_name = 'real_only_b_cold_stress'
    print(f"\n--- Scenario: {exp_name} ---")

    for _ in tqdm(range(count)):
        client.invoke(chain[0], payload={'warmup': True})
        client.invoke(chain[2], payload={'warmup': True})

        ok = client.force_cold_start_by_env(chain[1])
        if not ok:
            print("warning: failed to force cold start for B")
        time.sleep(2.0)

        client.invoke(chain[0], payload={'warmup': True})
        client.invoke(chain[2], payload={'warmup': True})

        workflow_start = time.time()
        steps = []

        t0 = time.time()
        a_res = client.invoke(chain[0], payload={})
        t1 = time.time()
        a_res['step_latency_ms'] = (t1 - t0) * 1000
        steps.append(a_res)

        t0 = time.time()
        b_res = client.invoke(chain[1], payload={'sleep_ms': int(b_sleep_sec * 1000)})
        t1 = time.time()
        b_res['step_latency_ms'] = (t1 - t0) * 1000
        steps.append(b_res)
        if b_res.get('status') != 'success':
            b_errors += 1
        if b_res.get('container_id'):
            b_container_ids.add(b_res.get('container_id'))
        if b_res.get('log_stream_name'):
            b_log_streams.add(b_res.get('log_stream_name'))

        t0 = time.time()
        c_res = client.invoke(chain[2], payload={})
        t1 = time.time()
        c_res['step_latency_ms'] = (t1 - t0) * 1000
        steps.append(c_res)
        if c_res.get('status') != 'success':
            c_errors += 1
        if c_res.get('container_id'):
            c_container_ids.add(c_res.get('container_id'))
        if c_res.get('log_stream_name'):
            c_log_streams.add(c_res.get('log_stream_name'))

        workflow_end = time.time()
        total_latency_ms = (workflow_end - workflow_start) * 1000
        latencies.append(total_latency_ms)

        logger.log_workflow(exp_name, {'total_latency_ms': total_latency_ms, 'steps': steps})

    s = _summarize(latencies)
    print("\n=== Summary (E2E) ===")
    print(f"{exp_name}: p50={s['p50_ms']:.1f}ms p95={s['p95_ms']:.1f}ms p99={s['p99_ms']:.1f}ms mean={s['mean_ms']:.1f}ms")
    print(f"{exp_name}: b_unique_containers={len(b_container_ids)} b_unique_log_streams={len(b_log_streams)} c_unique_containers={len(c_container_ids)} c_unique_log_streams={len(c_log_streams)} b_errors={b_errors} c_errors={c_errors}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--count', type=int, default=10)
    parser.add_argument('--chain', type=str, default='cs_a,cs_b,cs_c')
    parser.add_argument('--b-sleep-sec', type=int, default=600)
    parser.add_argument('--output-dir', type=str, default='data/exp3_real_stress')
    args = parser.parse_args()

    chain = [x.strip() for x in args.chain.split(',') if x.strip()]
    if len(chain) != 3:
        raise ValueError('chain must contain 3 functions')
    run(args.count, chain, args.b_sleep_sec, args.output_dir)


if __name__ == '__main__':
    main()

