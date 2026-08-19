"""
Baseline comparison: SMT detector vs. Checkov vs. OPA on the same
9,504-scenario corpus.

For each scenario we materialize the merged Kubernetes config as YAML
(one Deployment per service, with each developer's branch projected to a
distinct Deployment so single-config linters can still find issues), then
run all three tools and record (detected, latency).

The merge for the baselines is the naive last-writer-wins overlay across
developers; for the SMT detector we use the existing scenario branches
directly. That mirrors the realistic situation: a CI pipeline runs
Checkov/OPA on the post-merge YAML; only our detector reasons over the
per-developer branches.
"""

import csv
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

# Make sibling modules importable when run from repo root or experiment/
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from benchmarks.large_scale_experiment import generate_all_scenarios  # noqa: E402
from merlin.smt_conflict_detector import SMTConflictDetector       # noqa: E402

OUT_DIR = HERE / "baseline_out"
OUT_DIR.mkdir(exist_ok=True)
RESULTS_CSV = HERE / "baseline_results.csv"
POLICY_DIR = HERE / "opa_policies"
POLICY_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# OPA policy bundle: 5 community-style Gatekeeper-flavored Rego policies
# ---------------------------------------------------------------------------
OPA_POLICIES = {
    "k8s_resource_limits.rego": '''
package k8s.violation

# Require CPU + memory limits on every container.
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.limits.cpu
  msg := sprintf("container %v missing cpu limit", [c.name])
}
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.limits.memory
  msg := sprintf("container %v missing memory limit", [c.name])
}
''',
    "k8s_resource_requests.rego": '''
package k8s.violation

violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.requests.cpu
  msg := sprintf("container %v missing cpu request", [c.name])
}
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.requests.memory
  msg := sprintf("container %v missing memory request", [c.name])
}
''',
    "k8s_request_le_limit.rego": '''
package k8s.violation

# Request must not exceed limit (CPU).
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  req := to_number(trim_suffix(c.resources.requests.cpu, "m"))
  lim := to_number(trim_suffix(c.resources.limits.cpu, "m"))
  req > lim
  msg := sprintf("%v cpu request %v exceeds limit %v", [c.name, req, lim])
}

# Request must not exceed limit (memory, Mi).
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  req := to_number(trim_suffix(c.resources.requests.memory, "Mi"))
  lim := to_number(trim_suffix(c.resources.limits.memory, "Mi"))
  req > lim
  msg := sprintf("%v mem request %v exceeds limit %v", [c.name, req, lim])
}
''',
    "k8s_replica_count.rego": '''
package k8s.violation

# At least 1 replica.
violation[msg] {
  input.kind == "Deployment"
  input.spec.replicas < 1
  msg := sprintf("deployment %v has <1 replica", [input.metadata.name])
}
''',
    "k8s_image_tag.rego": '''
package k8s.violation

# Image tag must be pinned (no :latest, no missing tag).
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  endswith(c.image, ":latest")
  msg := sprintf("%v uses :latest tag", [c.name])
}
''',
}


def install_opa_policies():
    for fname, body in OPA_POLICIES.items():
        (POLICY_DIR / fname).write_text(body.lstrip() + "\n")


# ---------------------------------------------------------------------------
# Branch -> Kubernetes YAML conversion
# ---------------------------------------------------------------------------
def vars_to_resources(branch_vars):
    """Group ConfigVars by service into K8s containers."""
    svcs = {}
    for v in branch_vars:
        # name format: "{svc}_{cpu_req|mem_req|cpu_lim|mem_lim}"
        parts = v.name.rsplit("_", 2)
        if len(parts) < 3:
            continue
        svc = parts[0]
        field = "_".join(parts[1:])
        svcs.setdefault(svc, {})[field] = v.value
    return svcs


def merge_branches_last_writer_wins(branches):
    """Naive textual merge: later developer overwrites earlier."""
    merged = {}
    for dev_id in sorted(branches.keys()):
        for v in branches[dev_id]:
            merged[v.name] = v.value
    # Reconstruct as a single pseudo-branch
    from smt_conflict_detector import ConfigVar, Adjustability
    return [ConfigVar(n, val, "MERGED", Adjustability.ADJUSTABLE)
            for n, val in merged.items()]


def to_deployment_manifest(svc_name, svc_resources):
    cpu_req = int(svc_resources.get("cpu_req", 100))
    mem_req = int(svc_resources.get("mem_req", 64))
    cpu_lim = int(svc_resources.get("cpu_lim", 200))
    mem_lim = int(svc_resources.get("mem_lim", 128))
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": svc_name, "namespace": "default"},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": svc_name}},
            "template": {
                "metadata": {"labels": {"app": svc_name}},
                "spec": {
                    "containers": [{
                        "name": svc_name,
                        "image": f"example/{svc_name}:v1.0",
                        "resources": {
                            "requests": {
                                "cpu": f"{cpu_req}m",
                                "memory": f"{mem_req}Mi",
                            },
                            "limits": {
                                "cpu": f"{cpu_lim}m",
                                "memory": f"{mem_lim}Mi",
                            },
                        },
                    }],
                },
            },
        },
    }


def scenario_to_yaml(scenario):
    """Produce post-merge YAML for the scenario."""
    merged_vars = merge_branches_last_writer_wins(scenario.branches)
    svc_resources = vars_to_resources(merged_vars)
    docs = [to_deployment_manifest(svc, res)
            for svc, res in sorted(svc_resources.items())]
    return yaml.safe_dump_all(docs, sort_keys=False)


# ---------------------------------------------------------------------------
# Tool runners
# ---------------------------------------------------------------------------
def run_checkov(yaml_path):
    """Return (detected_bool, elapsed_ms)."""
    t0 = time.perf_counter()
    try:
        r = subprocess.run(
            ["checkov", "-f", str(yaml_path), "--framework", "kubernetes",
             "--output", "json", "--quiet", "--compact"],
            capture_output=True, text=True, timeout=30,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000
        # Checkov exit code 1 = findings present. JSON output present either way.
        try:
            data = json.loads(r.stdout) if r.stdout else {}
        except json.JSONDecodeError:
            data = {}
        if isinstance(data, list):
            data = data[0] if data else {}
        summary = data.get("summary", {}) if isinstance(data, dict) else {}
        failed = summary.get("failed", 0)
        return (failed > 0), elapsed_ms
    except subprocess.TimeoutExpired:
        return False, 30000.0
    except FileNotFoundError:
        return False, 0.0


def run_opa(yaml_path):
    """Run OPA against our policy bundle for every document in the YAML."""
    t0 = time.perf_counter()
    try:
        with open(yaml_path) as f:
            docs = list(yaml.safe_load_all(f))
        any_violation = False
        for d in docs:
            if not d:
                continue
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False
            ) as tmp:
                json.dump(d, tmp)
                tmp_path = tmp.name
            try:
                r = subprocess.run(
                    ["opa", "eval", "-d", str(POLICY_DIR),
                     "-i", tmp_path, "-f", "json",
                     "data.k8s.violation"],
                    capture_output=True, text=True, timeout=10,
                )
                if r.stdout:
                    out = json.loads(r.stdout)
                    res = out.get("result", [])
                    if res:
                        bindings = res[0].get("expressions", [])
                        for b in bindings:
                            val = b.get("value", [])
                            if val:
                                any_violation = True
                                break
                if any_violation:
                    break
            finally:
                os.unlink(tmp_path)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        return any_violation, elapsed_ms
    except subprocess.TimeoutExpired:
        return False, 10000.0


def run_smt(scenario, detector):
    t0 = time.perf_counter()
    result = detector.detect_and_resolve(
        scenario.branches, scenario.conditionals, scenario.safety_properties,
        deconflict_strategy="max",
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    return result.is_conflict, elapsed_ms


# ---------------------------------------------------------------------------
# Worker entry point (one scenario per call, picklable inputs only)
# ---------------------------------------------------------------------------
_WORKER_DETECTOR = None


def _worker_init():
    global _WORKER_DETECTOR
    _WORKER_DETECTOR = SMTConflictDetector()


def _process_scenario(scenario):
    """Run all three tools on one scenario; return a CSV row dict."""
    global _WORKER_DETECTOR
    if _WORKER_DETECTOR is None:
        _WORKER_DETECTOR = SMTConflictDetector()

    try:
        yaml_str = scenario_to_yaml(scenario)
    except Exception as e:
        return {"_error": f"yaml_gen: {e}", "scenario_id": scenario.scenario_id}

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", delete=False
    ) as tmp:
        tmp.write(yaml_str)
        yaml_path = tmp.name

    try:
        ours_det, ours_ms = run_smt(scenario, _WORKER_DETECTOR)
        ck_det, ck_ms = run_checkov(yaml_path)
        opa_det, opa_ms = run_opa(yaml_path)
    finally:
        try:
            os.unlink(yaml_path)
        except OSError:
            pass

    return {
        "scenario_id": scenario.scenario_id,
        "origin": scenario.origin,
        "template": scenario.template,
        "conflict_type": scenario.conflict_type,
        "num_vars": scenario.num_variables,
        "num_devs": scenario.num_developers,
        "expected_conflict": scenario.expected_conflict,
        "ours_detected": ours_det,
        "ours_ms": f"{ours_ms:.3f}",
        "checkov_detected": ck_det,
        "checkov_ms": f"{ck_ms:.3f}",
        "opa_detected": opa_det,
        "opa_ms": f"{opa_ms:.3f}",
    }


# ---------------------------------------------------------------------------
# Main loop (parallel)
# ---------------------------------------------------------------------------
def main(target=9504, seed=42, sample=None, resume=True, workers=12):
    install_opa_policies()

    print(f"Generating scenarios (target={target}, seed={seed})...", flush=True)
    scenarios = generate_all_scenarios(target_total=target, seed=seed)
    print(f"  generated {len(scenarios)} scenarios", flush=True)

    if sample:
        scenarios = scenarios[:sample]
        print(f"  sampling first {sample}", flush=True)

    done_ids = set()
    if resume and RESULTS_CSV.exists():
        with open(RESULTS_CSV) as f:
            r = csv.DictReader(f)
            for row in r:
                done_ids.add(row["scenario_id"])
        print(f"  resuming: {len(done_ids)} already done", flush=True)

    pending = [sc for sc in scenarios if sc.scenario_id not in done_ids]
    print(f"  to process: {len(pending)} (workers={workers})", flush=True)

    fieldnames = [
        "scenario_id", "origin", "template", "conflict_type",
        "num_vars", "num_devs", "expected_conflict",
        "ours_detected", "ours_ms",
        "checkov_detected", "checkov_ms",
        "opa_detected", "opa_ms",
    ]
    write_header = not RESULTS_CSV.exists() or len(done_ids) == 0
    f_csv = open(RESULTS_CSV, "a", newline="")
    writer = csv.DictWriter(f_csv, fieldnames=fieldnames)
    if write_header:
        writer.writeheader()
        f_csv.flush()

    from concurrent.futures import ProcessPoolExecutor, as_completed

    t_start = time.time()
    processed = 0
    errors = 0
    total = len(pending)

    with ProcessPoolExecutor(max_workers=workers,
                             initializer=_worker_init) as ex:
        futures = [ex.submit(_process_scenario, sc) for sc in pending]
        for fut in as_completed(futures):
            row = fut.result()
            if "_error" in row:
                errors += 1
                print(f"  ERR {row.get('scenario_id')}: {row['_error']}",
                      flush=True)
                continue
            writer.writerow(row)
            processed += 1
            if processed % 50 == 0:
                f_csv.flush()
                elapsed = time.time() - t_start
                rate = processed / elapsed if elapsed > 0 else 0
                remaining = total - processed
                eta_min = remaining / rate / 60 if rate > 0 else float("inf")
                print(
                    f"  [{processed}/{total}] rate={rate:.2f}/s "
                    f"eta={eta_min:.1f}min errors={errors}",
                    flush=True,
                )

    f_csv.close()
    print(
        f"\nDone. processed={processed} errors={errors} "
        f"elapsed={(time.time()-t_start)/60:.1f}min "
        f"results={RESULTS_CSV}",
        flush=True,
    )


if __name__ == "__main__":
    target = int(sys.argv[1]) if len(sys.argv) > 1 else 9504
    sample = int(sys.argv[2]) if len(sys.argv) > 2 else None
    main(target=target, sample=sample)
