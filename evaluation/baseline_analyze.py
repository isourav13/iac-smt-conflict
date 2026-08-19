"""Aggregate baseline_results.csv into per-tool, per-category metrics."""
import csv
import statistics as st
from pathlib import Path
from collections import defaultdict

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "baseline_results.csv"
OUT_BREAKDOWN = HERE / "baseline_breakdown.csv"
OUT_LATENCY = HERE / "baseline_latency.csv"


def to_bool(s):
    return str(s).strip().lower() == "true"


def percentile(xs, p):
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = (len(xs) - 1) * p / 100
    f, c = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def main():
    rows = []
    with open(RESULTS) as f:
        for r in csv.DictReader(f):
            rows.append(r)
    print(f"Loaded {len(rows)} rows")

    tools = ["ours", "checkov", "opa"]
    # ----- per conflict_type, per tool -----
    by_cat = defaultdict(lambda: defaultdict(lambda: {
        "tp": 0, "fp": 0, "fn": 0, "tn": 0, "n": 0
    }))

    for r in rows:
        cat = r["conflict_type"]
        expected = to_bool(r["expected_conflict"])
        for t in tools:
            det = to_bool(r[f"{t}_detected"])
            cell = by_cat[cat][t]
            cell["n"] += 1
            if expected and det:
                cell["tp"] += 1
            elif expected and not det:
                cell["fn"] += 1
            elif not expected and det:
                cell["fp"] += 1
            else:
                cell["tn"] += 1

    # ----- overall, per tool -----
    overall = {t: {"tp": 0, "fp": 0, "fn": 0, "tn": 0, "n": 0} for t in tools}
    for r in rows:
        expected = to_bool(r["expected_conflict"])
        for t in tools:
            det = to_bool(r[f"{t}_detected"])
            cell = overall[t]
            cell["n"] += 1
            if expected and det:
                cell["tp"] += 1
            elif expected and not det:
                cell["fn"] += 1
            elif not expected and det:
                cell["fp"] += 1
            else:
                cell["tn"] += 1

    def metrics(c):
        tp, fp, fn, tn = c["tp"], c["fp"], c["fn"], c["tn"]
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        spec = tn / (tn + fp) if (tn + fp) else 0.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
        return prec, rec, spec, f1

    # ----- print breakdown by conflict_type -----
    print("\n=== Per conflict_type (recall) ===")
    cats = sorted(by_cat.keys())
    header = ["conflict_type", "n"] + sum(
        [[f"{t}_recall", f"{t}_prec", f"{t}_f1"] for t in tools], []
    )
    breakdown_rows = []
    for cat in cats:
        n = by_cat[cat][tools[0]]["n"]
        row = [cat, n]
        for t in tools:
            p, r, s, f1 = metrics(by_cat[cat][t])
            row += [f"{r:.3f}", f"{p:.3f}", f"{f1:.3f}"]
        breakdown_rows.append(row)
        print(" ", row)

    overall_row = ["OVERALL", overall[tools[0]]["n"]]
    for t in tools:
        p, r, s, f1 = metrics(overall[t])
        overall_row += [f"{r:.3f}", f"{p:.3f}", f"{f1:.3f}"]
    breakdown_rows.append(overall_row)
    print(" ", overall_row)

    with open(OUT_BREAKDOWN, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in breakdown_rows:
            w.writerow(r)

    # ----- specificity (=1 - FPR) on no-conflict scenarios -----
    print("\n=== Specificity (1 - false-positive rate on no-conflict) ===")
    no_conf_cells = {t: {"tp": 0, "fp": 0, "fn": 0, "tn": 0, "n": 0}
                     for t in tools}
    for r in rows:
        if to_bool(r["expected_conflict"]):
            continue
        for t in tools:
            det = to_bool(r[f"{t}_detected"])
            no_conf_cells[t]["n"] += 1
            if det:
                no_conf_cells[t]["fp"] += 1
            else:
                no_conf_cells[t]["tn"] += 1
    for t in tools:
        c = no_conf_cells[t]
        fpr = c["fp"] / c["n"] if c["n"] else 0
        print(f"  {t}: n={c['n']} FP={c['fp']} TN={c['tn']} "
              f"FPR={fpr:.3f} specificity={1-fpr:.3f}")

    # ----- latency stats per tool -----
    print("\n=== Latency stats (ms) ===")
    lat_rows = [["tool", "n", "mean", "median", "p95", "p99", "max"]]
    for t in tools:
        vals = []
        for r in rows:
            try:
                vals.append(float(r[f"{t}_ms"]))
            except (ValueError, KeyError):
                pass
        if not vals:
            continue
        row = [
            t, len(vals),
            f"{st.mean(vals):.2f}",
            f"{st.median(vals):.2f}",
            f"{percentile(vals, 95):.2f}",
            f"{percentile(vals, 99):.2f}",
            f"{max(vals):.2f}",
        ]
        lat_rows.append(row)
        print(" ", row)

    with open(OUT_LATENCY, "w", newline="") as f:
        w = csv.writer(f)
        for r in lat_rows:
            w.writerow(r)

    print(f"\nWrote {OUT_BREAKDOWN}")
    print(f"Wrote {OUT_LATENCY}")


if __name__ == "__main__":
    main()
