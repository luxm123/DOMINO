import os
import json
import argparse


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-dir', type=str, default='data/exp4_prewarm_cost')
    parser.add_argument('--dag', type=str, required=True)
    parser.add_argument('--methods', type=str, default='all,critical_path,domino')
    args = parser.parse_args()

    methods = [m.strip() for m in args.methods.split(',') if m.strip()]

    rows = []
    for m in methods:
        p = os.path.join(args.output_dir, f"exp4_{args.dag}_{m}_best.json")
        if not os.path.exists(p):
            continue
        with open(p, 'r', encoding='utf-8') as f:
            rows.append(json.load(f))

    rows.sort(key=lambda r: (r.get('warmup_calls_per_min', 1e18), r.get('p99_ms', 1e18)))

    for r in rows:
        print(f"{r['method']}: best_interval={r['interval_sec']}s warmup/min={r['warmup_calls_per_min']:.2f} p99={r['p99_ms']:.1f} target={r['target_p99_ms']:.1f} nodes={len(r['plan_nodes'])} errors={r['warmup_errors']}")


if __name__ == '__main__':
    main()

