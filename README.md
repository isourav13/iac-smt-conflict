# IaC SMT Conflict Detector

SMT-based conflict detection and resolution for multi-developer Infrastructure as Code (IaC) merges. Encodes Terraform, Kubernetes, and Helm configurations as Z3 constraints and reasons about safety-property violations across developer branches.

This repository is the reproducibility artifact for the CNSM 2026 paper *Detecting and Resolving Conflicts in Multi-Developer Infrastructure as Code Environments*.

## What's here

| File | Purpose |
|---|---|
| `smt_conflict_detector.py` | Core SMT encoder, Z3 `Optimize()` formulation, unsat-core extraction |
| `real_defects_dataset.py` | 12 real GitHub-issue defects (T1–T8, K1–K6, V1, M1, OB1) encoded as Z3 scenarios |
| `large_scale_experiment.py` | Generator and runner for the 9,504-scenario corpus |
| `results_large_scale.csv` | Pre-computed results for all 9,504 scenarios (used to build the paper's tables and figures) |

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Reproducing the paper

| Paper artifact | Command |
|---|---|
| Table I (real-defect catalog, 10/11 detection) | `python real_defects_dataset.py` |
| Tables II–III, Fig. 1 (9,504-scenario corpus) | `python large_scale_experiment.py` |
| All results without re-running Z3 | inspect `results_large_scale.csv` directly |

Median end-to-end runtime on a 2.4 GHz Xeon is under 200 ms per scenario; the full corpus rerun takes about 25 minutes.

## Dataset schema

`results_large_scale.csv` columns:

`scenario_id, origin, template, conflict_type, num_vars, num_devs, num_safety, expected_conflict, detected_conflict, detected_category, TP, FP, FN, TN, solver_time_ms, resolution_status, unsat_core_size, margin_min, margin_max, margin_mean`

`origin` is one of `synthetic` or `real_derived`. `template` records the underlying scenario template (e.g., `value_divergence`, `deathstarbench_resource`, `k8s_unit_error`).

## Citation

```bibtex
@inproceedings{das2026iacsmt,
  author    = {Das, Sourav and Kant, Krishna},
  title     = {Detecting and Resolving Conflicts in Multi-Developer
               Infrastructure as Code Environments},
  booktitle = {22nd International Conference on Network and Service Management (CNSM)},
  year      = {2026}
}
```

## License

MIT. See `LICENSE`.
