# MERLIN

SMT-based conflict detection and resolution for multi-developer Infrastructure as Code (IaC) merges.

MERLIN reads the IaC sources of several developer branches, normalizes them into a single
intermediate representation, encodes the merged configuration as Z3 constraints together with
system-wide safety properties, and answers the question a text merge cannot: *given two or more
branches that are each individually valid, is the merge jointly valid?* When it is not, MERLIN
either returns a safety-preserving repair or a minimal unsat core naming the offending
assignments and the branch each came from.

Reproducibility artifact for the CNSM 2026 paper
*MERLIN: Detecting and Resolving Conflicts in Infrastructure as Code Systems*.

## Layout

```
merlin/                     the tool
  smt_conflict_detector.py  SMT encoding, unsat cores, WPM resolution via Z3 Optimize()
  iac_frontend/             reads real IaC sources into the normalized IR
    ir.py                   IR, provenance, canonical naming, unit parsing, lowering
    kubernetes.py           Deployment/StatefulSet/ReplicaSet manifests and ConfigMap scalars
    helm.py                 values.yaml plus values-*.yaml overlays
    terraform.py            variable/locals/resource attributes via python-hcl2
    pulumi.py               resolved resource graph from `pulumi preview --json`

benchmarks/                 corpus and catalog generators
  real_defects_dataset.py   12 curated GitHub-issue defects (T1-T7, K1-K6, V1, M1, OB1)
  large_scale_experiment.py generator and runner for the 9,504-scenario corpus

evaluation/                 comparison against existing tooling
  baseline_comparison.py    replays the corpus through Checkov and OPA
  baseline_analyze.py       aggregates baseline runs into the reported rates
  opa_policies/             the five Gatekeeper-style Rego policies given to OPA

tests/                      pytest suite, including an end-to-end pipeline test
results/                    pre-computed CSVs backing the paper's tables and figures
```

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -q
```

## Using the front-end

The front-end is the only ecosystem-specific part. Everything downstream of `ir.lower()` is
tool-agnostic, so a Kubernetes branch and a Helm branch can be merged against each other.

```python
from merlin.iac_frontend import kubernetes, ir
from merlin.smt_conflict_detector import SMTConflictDetector, SafetyProperty

base = kubernetes.extract("base/manifests",     branch="base")
a    = kubernetes.extract("branch-a/manifests", branch="DevA")
b    = kubernetes.extract("branch-b/manifests", branch="DevB")

# reduce each branch to what it actually changed, so untouched keys are not
# mistaken for competing assignments
views = ir.merge_view(base, [a, b])

phi1 = SafetyProperty(
    name="redis_connection_pool",
    expression="cartservice_replicas * redis_cart_conn_per_pod <= redis_cart_max_clients",
    lhs_vars=["cartservice_replicas", "redis_cart_conn_per_pod"], lhs_agg="product",
    operator="<=", rhs_vars=["redis_cart_max_clients"])

branches, conds, sps, prov = ir.lower(views, [phi1])
result = SMTConflictDetector().detect_and_resolve(branches, conds, sps)

print(result.is_conflict, result.category)
for citation in ir.explain(result.conflicting_variables, prov):
    print(citation)          # cartservice_replicas <- DevA@branch-a/cart.yaml:7 (spec.replicas)
print(result.resolution["values"])
```

### Safety properties

A property compares an aggregate of one side against an aggregate of the other. `lhs_agg` and
`rhs_agg` select how a side combines, `"product"` (the default) or `"sum"`:

```python
# replicas * conn_per_pod <= max_clients
SafetyProperty("pool", "...", ["replicas", "conn_per_pod"], "<=", ["max_clients"])

# sum of per-service CPU requests <= node capacity
SafetyProperty("budget", "...", ["a_cpu", "b_cpu", "c_cpu"], "<=", ["node_cap"], lhs_agg="sum")
```

### FIXED and ADJUSTABLE

A variable is FIXED unless a developer explicitly releases it. MERLIN never alters a value nobody
opted in; where a repair would require changing a FIXED value it returns the unsat core for human
arbitration instead. In Kubernetes manifests the opt-in is an end-of-line `# merlin:adjustable`
comment; in Helm, a key left at its chart default rather than pinned in an environment overlay.

### Variable naming

`ir.lower()` merges branches by variable *name*, so naming is the front-end's load-bearing
property. If two branches spell the same logical knob differently the solver receives two
unrelated variables, nothing relates them, and the merge is reported clean. That silent
non-detection is worse than a false positive, so every name is built through `ir.canonical_name`
and `ir.service_key` and no extractor is permitted to invent its own qualifier.

The rule that matters in practice: a variable's name never depends on how many siblings a
resource happens to have. The workload container keeps the bare service name and only
secondary containers are qualified, with a doubled underscore that normalization cannot forge:

```
cartservice_cpu_req             # the workload, with or without a sidecar beside it
cartservice__istio-proxy_cpu_req  # the injected proxy
```

Were the qualifier a function of the container count instead, injecting an Istio sidecar would
rename every pre-existing knob, and a branch carrying the mesh would share no variable names at
all with a branch that predates it. `tests/test_naming_contract.py` pins this: one workload is
written four times, once in each ecosystem's idiom (`replicaCount` against `replicas`,
`maxClients` against `maxclients`, quoted quantities against bare ones), and all four must reduce
to identical names and identical normalized values.

## Reproducing the paper

| Paper artifact | Command |
|---|---|
| Real-defect catalog, 10/11 detection | `python -m benchmarks.real_defects_dataset` |
| 9,504-scenario corpus | `python -m benchmarks.large_scale_experiment` |
| Checkov and OPA comparison | `python -m evaluation.baseline_comparison` then `python -m evaluation.baseline_analyze` |
| End-to-end pipeline on real manifests | `pytest tests/test_end_to_end.py -v` |
| Cross-ecosystem naming contract | `pytest tests/test_naming_contract.py -v` |
| All results without re-running Z3 | inspect `results/*.csv` |

Solver time is a median of 5.1 ms across the corpus and a maximum of 116 ms. A full corpus rerun
takes roughly 25 minutes.

## Dataset schema

`results/results_large_scale.csv` columns:

`scenario_id, origin, template, conflict_type, num_vars, num_devs, num_safety, expected_conflict,
detected_conflict, detected_category, TP, FP, FN, TN, solver_time_ms, resolution_status,
unsat_core_size, margin_min, margin_max, margin_mean`

`origin` is one of `synthetic` or `real_derived`. `template` records the underlying scenario
template, for example `value_divergence`, `deathstarbench_resource` or `k8s_unit_error`.

## Known limitations

- Helm templates are not rendered; only `values.yaml` and its overlays are read, so conditionals
  inside `templates/` are outside the model.
- Pulumi properties computed from another resource's output are unknown at preview time and are
  skipped with a warning rather than coerced. `pulumi preview --json` must be produced beforehand;
  the extractor reads the resolved graph rather than invoking the CLI, and consequently reports
  provenance at file granularity (line 0) where the text formats report exact lines.
- Terraform module pass-through and Helm subchart traversal are partial.
- The knob vocabulary in `ir.KNOBS` is closed: CPU, memory, replicas and connection-pool
  quantities. Keys outside it are ignored rather than guessed at, so extending the tool to a new
  knob means extending that table and the alias list beside it.
- The `# merlin:adjustable` marker is a MERLIN convention, so unannotated real-world manifests are
  entirely FIXED and MERLIN will localize a conflict without proposing a repair.
- The GitHub Action described in the paper is not included here; the front-end and solver are
  invoked directly as shown above.

## Citation

```bibtex
@inproceedings{das2026merlin,
  author    = {Das, Sourav and Kant, Krishna},
  title     = {{MERLIN}: Detecting and Resolving Conflicts in
               Infrastructure as Code Systems},
  booktitle = {22nd International Conference on Network and Service Management (CNSM)},
  year      = {2026}
}
```

## License

MIT. See `LICENSE`.
