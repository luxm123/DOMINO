import os
import argparse
import pandas as pd


def _summarize_series(s):
    if s is None or len(s) == 0:
        return {'p50_ms': 0.0, 'p95_ms': 0.0, 'p99_ms': 0.0, 'mean_ms': 0.0}
    return {
        'p50_ms': float(s.quantile(0.50)),
        'p95_ms': float(s.quantile(0.95)),
        'p99_ms': float(s.quantile(0.99)),
        'mean_ms': float(s.mean()),
    }


def _cold_rate(df, prefix):
    col = f"{prefix}_was_cold"
    if col not in df.columns:
        return None
    try:
        return float(df[col].fillna(False).astype(bool).mean())
    except Exception:
        return None


def analyze(data_dir, chain):
    scenarios = ['all_warm', 'all_cold', 'only_a_cold', 'only_b_cold']
    for sc in scenarios:
        p = os.path.join(data_dir, f"{sc}.csv")
        if not os.path.exists(p):
            print(f"{sc}: missing {p}")
            continue

        df = pd.read_csv(p)
        e2e = _summarize_series(df.get('total_latency_ms'))
        print(f"\n--- {sc} ---")
        print(f"E2E: p50={e2e['p50_ms']:.1f}ms p95={e2e['p95_ms']:.1f}ms p99={e2e['p99_ms']:.1f}ms mean={e2e['mean_ms']:.1f}ms")

        for fn in chain:
            r = _cold_rate(df, fn)
            if r is None:
                continue
            print(f"{fn}: cold_rate={r*100:.1f}%")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-dir', type=str, default='data/exp3_cascade')
    parser.add_argument('--chain', type=str, default='cs_a,cs_b,cs_c')
    args = parser.parse_args()
    chain = [x.strip() for x in args.chain.split(',') if x.strip()]
    analyze(args.data_dir, chain)


if __name__ == '__main__':
    main()

