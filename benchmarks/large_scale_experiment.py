"""
Large-Scale SMT IaC Conflict Detection Experiment
==================================================
5,000-10,000 scenarios: 50% real-data-derived + 50% synthetic.
Uses actual resource values from Google Online Boutique and DeathStarBench,
and real defect patterns from public GitHub issues.

Author: Sourav Das
Date: March 2026
"""

import csv
import random
import time
import statistics
from itertools import product as cartprod
from dataclasses import dataclass, field
from collections import defaultdict

from merlin.smt_conflict_detector import (
    ConfigVar, Conditional, SafetyProperty, SMTConflictDetector,
    Adjustability, VarRole
)

# -----------------------------------------------------------------------
# Real resource data from Google Online Boutique (kubernetes-manifests.yaml)
# -----------------------------------------------------------------------
ONLINE_BOUTIQUE_SERVICES = {
    "currencyservice":        {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "loadgenerator":          {"cpu_req": 300, "mem_req": 256, "cpu_lim": 500, "mem_lim": 512},
    "productcatalogservice":  {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "checkoutservice":        {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "shippingservice":        {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "cartservice":            {"cpu_req": 200, "mem_req": 64,  "cpu_lim": 300, "mem_lim": 128},
    "redis_cart":             {"cpu_req": 70,  "mem_req": 200, "cpu_lim": 125, "mem_lim": 256},
    "emailservice":           {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "paymentservice":         {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "frontend":               {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "recommendationservice":  {"cpu_req": 100, "mem_req": 220, "cpu_lim": 200, "mem_lim": 450},
    "adservice":              {"cpu_req": 200, "mem_req": 180, "cpu_lim": 300, "mem_lim": 300},
}

# DeathStarBench services (approximate resource profiles)
DEATHSTAR_SOCIAL = {
    "nginx_web":          {"cpu_req": 200, "mem_req": 128, "cpu_lim": 400, "mem_lim": 256},
    "compose_post":       {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "user_timeline":      {"cpu_req": 100, "mem_req": 128, "cpu_lim": 200, "mem_lim": 256},
    "home_timeline":      {"cpu_req": 100, "mem_req": 128, "cpu_lim": 200, "mem_lim": 256},
    "text_service":       {"cpu_req": 50,  "mem_req": 64,  "cpu_lim": 100, "mem_lim": 128},
    "url_shorten":        {"cpu_req": 50,  "mem_req": 64,  "cpu_lim": 100, "mem_lim": 128},
    "media_service":      {"cpu_req": 150, "mem_req": 128, "cpu_lim": 300, "mem_lim": 256},
    "social_graph":       {"cpu_req": 100, "mem_req": 128, "cpu_lim": 200, "mem_lim": 256},
    "user_service":       {"cpu_req": 100, "mem_req": 64,  "cpu_lim": 200, "mem_lim": 128},
    "unique_id":          {"cpu_req": 50,  "mem_req": 32,  "cpu_lim": 100, "mem_lim": 64},
    "write_home_timeline":{"cpu_req": 100, "mem_req": 128, "cpu_lim": 200, "mem_lim": 256},
    "user_mention":       {"cpu_req": 50,  "mem_req": 64,  "cpu_lim": 100, "mem_lim": 128},
}

ALL_SERVICES = {**ONLINE_BOUTIQUE_SERVICES, **DEATHSTAR_SOCIAL}

SCALE_VARS = [5, 10, 20, 50, 100, 200]
SCALE_DEVS = [2, 3, 5]
SCALE_SAFETY = [1, 3, 5, 10]


@dataclass
class ExperimentScenario:
    scenario_id: str
    origin: str           # "real_derived" or "synthetic"
    template: str         # pattern name
    conflict_type: str    # value_div, threshold_div, safety_viol, mutex, control
    num_variables: int
    num_developers: int
    num_safety_properties: int
    expected_conflict: bool
    branches: dict = field(default_factory=dict)
    conditionals: list = field(default_factory=list)
    safety_properties: list = field(default_factory=list)


# -----------------------------------------------------------------------
# Helper: select N services and build variables
# -----------------------------------------------------------------------
def _select_services(rng, num_vars, pool=None):
    """Select services to reach approximately num_vars variables (4 vars per service)."""
    if pool is None:
        pool = ALL_SERVICES
    svc_names = list(pool.keys())
    n_services = max(1, min(len(svc_names), num_vars // 4))
    return rng.sample(svc_names, n_services)


def _build_service_vars(services, pool, dev_id, scale_factors=None):
    """Build ConfigVar list for selected services."""
    variables = []
    for svc in services:
        base = pool.get(svc, ALL_SERVICES.get(svc, {"cpu_req": 100, "mem_req": 64, "cpu_lim": 200, "mem_lim": 128}))
        sf = scale_factors.get(svc, 1.0) if scale_factors else 1.0
        variables.append(ConfigVar(f"{svc}_cpu_req", base["cpu_req"] * sf, dev_id, Adjustability.ADJUSTABLE))
        variables.append(ConfigVar(f"{svc}_mem_req", base["mem_req"] * sf, dev_id, Adjustability.ADJUSTABLE))
        variables.append(ConfigVar(f"{svc}_cpu_lim", base["cpu_lim"] * sf, dev_id, Adjustability.ADJUSTABLE))
        variables.append(ConfigVar(f"{svc}_mem_lim", base["mem_lim"] * sf, dev_id, Adjustability.ADJUSTABLE))
    return variables


def _build_safety_props(services, num_safety, node_cpu=4000, node_mem=8192):
    """Build safety properties for the selected services."""
    props = []
    # Always include: total CPU fits node
    if num_safety >= 1:
        props.append(SafetyProperty(
            name="total_cpu_fits_node",
            expression="sum(cpu_req) <= node_cpu",
            lhs_vars=[],
            operator="<=",
            rhs_vars=[],
            rhs_constant=node_cpu,
        ))
    # Per-service: request <= limit for CPU
    for i, svc in enumerate(services):
        if len(props) >= num_safety:
            break
        props.append(SafetyProperty(
            name=f"{svc}_cpu_req_le_lim",
            expression=f"{svc}_cpu_req <= {svc}_cpu_lim",
            lhs_vars=[f"{svc}_cpu_req"],
            operator="<=",
            rhs_vars=[f"{svc}_cpu_lim"],
            rhs_constant=1,
        ))
    # Per-service: request <= limit for memory
    for i, svc in enumerate(services):
        if len(props) >= num_safety:
            break
        props.append(SafetyProperty(
            name=f"{svc}_mem_req_le_lim",
            expression=f"{svc}_mem_req <= {svc}_mem_lim",
            lhs_vars=[f"{svc}_mem_req"],
            operator="<=",
            rhs_vars=[f"{svc}_mem_lim"],
            rhs_constant=1,
        ))
    return props[:num_safety]


# -----------------------------------------------------------------------
# REAL-DATA-DERIVED GENERATORS
# -----------------------------------------------------------------------

def gen_real_ob_resource_conflict(rng, num_vars, num_devs, num_safety, idx):
    """Online Boutique: developers scale different/overlapping services."""
    services = _select_services(rng, num_vars, ONLINE_BOUTIQUE_SERVICES)
    branches = {}
    # Decide which services overlap between developers (conflict zone)
    n_overlap = max(1, len(services) // 3)
    overlap_svcs = services[:n_overlap]

    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        scale_factors = {}
        for svc in services:
            if svc in overlap_svcs:
                # Each dev scales overlapping services differently -> conflict
                scale_factors[svc] = rng.choice([1.5, 2.0, 3.0, 5.0]) if d > 0 else rng.choice([1.0, 1.5, 2.0])
            else:
                scale_factors[svc] = 1.0
        branches[dev_id] = _build_service_vars(services, ONLINE_BOUTIQUE_SERVICES, dev_id, scale_factors)

    safety = _build_safety_props(services, num_safety)
    return ExperimentScenario(
        scenario_id=f"REAL_OB_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="real_derived", template="online_boutique_resource",
        conflict_type="value_div", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=num_safety,
        expected_conflict=True,
        branches=branches, conditionals=[], safety_properties=safety,
    )


def gen_real_ob_no_conflict(rng, num_vars, num_devs, num_safety, idx):
    """Online Boutique: developers modify disjoint service sets (no conflict)."""
    all_svcs = list(ONLINE_BOUTIQUE_SERVICES.keys())
    per_dev = max(1, min(len(all_svcs) // num_devs, num_vars // (4 * num_devs)))
    branches = {}
    used = 0
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        my_svcs = all_svcs[used:used + per_dev]
        used += per_dev
        if not my_svcs:
            my_svcs = [all_svcs[0]]
        branches[dev_id] = _build_service_vars(my_svcs, ONLINE_BOUTIQUE_SERVICES, dev_id)

    # Use the first dev's services for safety props
    first_svcs = all_svcs[:per_dev]
    safety = _build_safety_props(first_svcs, num_safety)
    return ExperimentScenario(
        scenario_id=f"REAL_OB_NC_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="real_derived", template="online_boutique_no_conflict",
        conflict_type="control", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=num_safety,
        expected_conflict=False,
        branches=branches, conditionals=[], safety_properties=safety,
    )


def gen_real_terraform_mutex(rng, num_vars, num_devs, num_safety, idx):
    """Terraform mutual exclusion: DevA uses param A, DevB uses conflicting param B."""
    # Based on T1, T4, T6, T8 patterns
    mutex_pairs = [
        ("security_groups_set", "vpc_security_group_ids_set"),
        ("ni_security_groups_set", "top_level_sg_set"),
        ("target_group_arn_set", "forward_block_set"),
        ("ipv6_addresses_set", "ipv6_address_count_set"),
    ]
    n_pairs = min(len(mutex_pairs), max(1, num_vars // 4))
    selected = rng.sample(mutex_pairs, n_pairs)

    branches = {}
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        vars_list = []
        for a, b in selected:
            if d == 0:
                vars_list.append(ConfigVar(a, 1, dev_id, Adjustability.FIXED))
                vars_list.append(ConfigVar(b, 0, dev_id, Adjustability.FIXED))
            else:
                # Different developer uses the other param -> conflict
                vars_list.append(ConfigVar(a, rng.choice([0, 1]), dev_id, Adjustability.FIXED))
                vars_list.append(ConfigVar(b, rng.choice([0, 1]), dev_id, Adjustability.FIXED))
        branches[dev_id] = vars_list

    safety = []
    for a, b in selected:
        safety.append(SafetyProperty(
            name=f"mutex_{a}_{b}",
            expression=f"{a} + {b} <= 1",
            lhs_vars=[a],
            operator="<=",
            rhs_vars=[],
            rhs_constant=0,  # a <= 0 when b=1 is handled by encoding both
        ))
    safety = safety[:num_safety] if safety else safety

    return ExperimentScenario(
        scenario_id=f"REAL_TF_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="real_derived", template="terraform_mutex",
        conflict_type="mutex", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=max(1, len(safety)),
        expected_conflict=True,
        branches=branches, conditionals=[], safety_properties=safety,
    )


def gen_real_k8s_resource_error(rng, num_vars, num_devs, num_safety, idx):
    """K8s resource errors: memory unit mistakes, nanny overrides."""
    services = _select_services(rng, num_vars, ONLINE_BOUTIQUE_SERVICES)
    # Pick one service to have the error
    error_svc = rng.choice(services)
    error_type = rng.choice(["unit_error", "nanny_override", "hpa_conflict"])

    branches = {}
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        scale_factors = {svc: 1.0 for svc in services}
        if d == 0 and error_type == "unit_error":
            # Dev A uses milli (m) instead of Mi -> effectively 0
            scale_factors[error_svc] = 0.001  # simulates m vs Mi error
        elif d == 1 and error_type == "nanny_override":
            scale_factors[error_svc] = 0.175  # nanny shrinks to ~17.5% of original
        elif d == 1 and error_type == "hpa_conflict":
            scale_factors[error_svc] = 0.1  # HPA default of 1 replica vs scaled
        branches[dev_id] = _build_service_vars(services, ONLINE_BOUTIQUE_SERVICES, dev_id, scale_factors)

    safety = _build_safety_props(services, num_safety)
    # Add minimum viable memory constraint
    base = ONLINE_BOUTIQUE_SERVICES.get(error_svc, {"mem_req": 64})
    safety.append(SafetyProperty(
        name=f"{error_svc}_min_memory",
        expression=f"{error_svc}_mem_req >= {base['mem_req'] * 0.5}",
        lhs_vars=[f"{error_svc}_mem_req"],
        operator=">=",
        rhs_vars=[],
        rhs_constant=base["mem_req"] * 0.5,
    ))

    return ExperimentScenario(
        scenario_id=f"REAL_K8S_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="real_derived", template=f"k8s_{error_type}",
        conflict_type="safety_viol", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=len(safety),
        expected_conflict=True,
        branches=branches, conditionals=[], safety_properties=safety,
    )


def gen_real_dsb_conflict(rng, num_vars, num_devs, num_safety, idx):
    """DeathStarBench: developers scale social network services differently."""
    services = _select_services(rng, num_vars, DEATHSTAR_SOCIAL)
    n_overlap = max(1, len(services) // 3)
    overlap_svcs = services[:n_overlap]

    branches = {}
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        sf = {}
        for svc in services:
            if svc in overlap_svcs:
                sf[svc] = rng.choice([1.5, 2.0, 3.0]) if d > 0 else rng.choice([1.0, 2.0])
            else:
                sf[svc] = 1.0
        branches[dev_id] = _build_service_vars(services, DEATHSTAR_SOCIAL, dev_id, sf)

    safety = _build_safety_props(services, num_safety)
    return ExperimentScenario(
        scenario_id=f"REAL_DSB_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="real_derived", template="deathstarbench_resource",
        conflict_type="value_div", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=num_safety,
        expected_conflict=True,
        branches=branches, conditionals=[], safety_properties=safety,
    )


# -----------------------------------------------------------------------
# SYNTHETIC GENERATORS
# -----------------------------------------------------------------------

def gen_synth_value_divergence(rng, num_vars, num_devs, num_safety, idx):
    """Synthetic: developers assign different values to overlapping variables."""
    var_names = [f"param_{i}" for i in range(num_vars)]
    n_conflict = max(1, num_vars // 4)  # 25% of vars conflict

    branches = {}
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        vars_list = []
        for i, name in enumerate(var_names):
            base = rng.randint(50, 2000)
            if i < n_conflict and d > 0:
                val = base * rng.choice([1.5, 2.0, 3.0, 0.5])
            else:
                val = base
            vars_list.append(ConfigVar(name, val, dev_id, Adjustability.ADJUSTABLE))
        branches[dev_id] = vars_list

    safety = []
    for i in range(min(num_safety, num_vars)):
        safety.append(SafetyProperty(
            name=f"bound_{i}",
            expression=f"param_{i} <= 5000",
            lhs_vars=[f"param_{i}"],
            operator="<=",
            rhs_vars=[],
            rhs_constant=5000,
        ))

    return ExperimentScenario(
        scenario_id=f"SYNTH_VD_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="synthetic", template="value_divergence",
        conflict_type="value_div", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=len(safety),
        expected_conflict=True,
        branches=branches, conditionals=[], safety_properties=safety,
    )


def gen_synth_threshold_divergence(rng, num_vars, num_devs, num_safety, idx):
    """Synthetic: same conditional structure, different thresholds across devs."""
    n_conds = max(1, num_vars // 4)
    test_vars = [f"sensor_{i}" for i in range(n_conds)]
    assign_vars = [f"action_{i}" for i in range(n_conds)]

    # All devs agree on the test variable value
    branches = {}
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        vars_list = []
        for tv in test_vars:
            vars_list.append(ConfigVar(tv, rng.randint(400, 700), dev_id, Adjustability.FIXED))
        branches[dev_id] = vars_list

    conditionals = []
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        for i in range(n_conds):
            threshold = rng.randint(200, 600) if d > 0 else rng.randint(300, 500)
            conditionals.append(Conditional(
                test_var=test_vars[i], operator=">", threshold=threshold,
                assign_var=assign_vars[i],
                assign_val_true=rng.choice([5, 8, 10, 16]),
                assign_val_false=rng.choice([1, 2, 3]),
                developer=dev_id,
            ))

    safety = []
    for i in range(min(num_safety, n_conds)):
        safety.append(SafetyProperty(
            name=f"action_min_{i}",
            expression=f"action_{i} >= 1",
            lhs_vars=[assign_vars[i]],
            operator=">=",
            rhs_vars=[],
            rhs_constant=1,
        ))

    return ExperimentScenario(
        scenario_id=f"SYNTH_TD_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="synthetic", template="threshold_divergence",
        conflict_type="threshold_div", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=len(safety),
        expected_conflict=True,
        branches=branches, conditionals=conditionals, safety_properties=safety,
    )


def gen_synth_safety_violation(rng, num_vars, num_devs, num_safety, idx):
    """Synthetic: each dev individually satisfies safety, but merged violates."""
    services = [f"svc_{i}" for i in range(max(1, num_vars // 4))]
    node_capacity = 4000  # total CPU budget

    branches = {}
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        vars_list = []
        # Each dev uses a large portion of the budget
        per_svc_cpu = node_capacity // (len(services) + 1)
        for svc in services:
            cpu = per_svc_cpu + rng.randint(-100, 300)
            mem = rng.randint(64, 512)
            vars_list.append(ConfigVar(f"{svc}_cpu", cpu, dev_id, Adjustability.ADJUSTABLE))
            vars_list.append(ConfigVar(f"{svc}_mem", mem, dev_id, Adjustability.ADJUSTABLE))
        vars_list.append(ConfigVar("node_cpu_cap", node_capacity, dev_id, Adjustability.FIXED))
        branches[dev_id] = vars_list

    safety = [SafetyProperty(
        name="total_cpu_budget",
        expression="sum(svc_cpu) <= node_cpu_cap",
        lhs_vars=["node_cpu_cap"],
        operator=">=",
        rhs_vars=[f"{services[0]}_cpu"],
        rhs_constant=1,
    )]
    # Add per-service minimums
    for i, svc in enumerate(services[:num_safety - 1]):
        safety.append(SafetyProperty(
            name=f"{svc}_min_cpu",
            expression=f"{svc}_cpu >= 100",
            lhs_vars=[f"{svc}_cpu"],
            operator=">=",
            rhs_vars=[],
            rhs_constant=100,
        ))

    return ExperimentScenario(
        scenario_id=f"SYNTH_SV_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="synthetic", template="safety_violation",
        conflict_type="safety_viol", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=len(safety),
        expected_conflict=True,
        branches=branches, conditionals=[], safety_properties=safety,
    )


def gen_synth_no_conflict(rng, num_vars, num_devs, num_safety, idx):
    """Synthetic control: all developers agree, no conflicts."""
    var_names = [f"param_{i}" for i in range(num_vars)]
    base_values = {name: rng.randint(50, 1000) for name in var_names}

    branches = {}
    for d in range(num_devs):
        dev_id = f"Dev{chr(65+d)}"
        vars_list = [ConfigVar(name, base_values[name], dev_id) for name in var_names]
        branches[dev_id] = vars_list

    safety = []
    for i in range(min(num_safety, num_vars)):
        safety.append(SafetyProperty(
            name=f"bound_{i}",
            expression=f"param_{i} <= 5000",
            lhs_vars=[f"param_{i}"],
            operator="<=",
            rhs_vars=[],
            rhs_constant=5000,
        ))

    return ExperimentScenario(
        scenario_id=f"SYNTH_NC_{num_vars}v_{num_devs}d_{idx:04d}",
        origin="synthetic", template="no_conflict",
        conflict_type="control", num_variables=num_vars,
        num_developers=num_devs, num_safety_properties=len(safety),
        expected_conflict=False,
        branches=branches, conditionals=[], safety_properties=safety,
    )


# -----------------------------------------------------------------------
# SCENARIO GENERATION ORCHESTRATOR
# -----------------------------------------------------------------------

def generate_all_scenarios(target_total=5000, seed=42):
    """Generate ~target_total scenarios, 50% real-derived + 50% synthetic."""
    rng = random.Random(seed)
    half = target_total // 2
    scenarios = []
    idx = 0

    # --- REAL-DATA-DERIVED (50%) ---
    real_generators = [
        (gen_real_ob_resource_conflict, 0.30),
        (gen_real_ob_no_conflict,       0.08),
        (gen_real_terraform_mutex,      0.20),
        (gen_real_k8s_resource_error,   0.15),
        (gen_real_dsb_conflict,         0.20),
        (gen_real_ob_no_conflict,       0.07),  # extra controls
    ]

    for gen_fn, weight in real_generators:
        count = int(half * weight)
        for nv, nd, ns in cartprod(SCALE_VARS, SCALE_DEVS, SCALE_SAFETY):
            per_combo = max(1, count // (len(SCALE_VARS) * len(SCALE_DEVS) * len(SCALE_SAFETY)))
            for _ in range(per_combo):
                sc = gen_fn(rng, nv, nd, ns, idx)
                scenarios.append(sc)
                idx += 1

    # --- SYNTHETIC (50%) ---
    synth_generators = [
        (gen_synth_value_divergence,    0.40),
        (gen_synth_threshold_divergence,0.25),
        (gen_synth_safety_violation,    0.20),
        (gen_synth_no_conflict,         0.15),
    ]

    for gen_fn, weight in synth_generators:
        count = int(half * weight)
        for nv, nd, ns in cartprod(SCALE_VARS, SCALE_DEVS, SCALE_SAFETY):
            per_combo = max(1, count // (len(SCALE_VARS) * len(SCALE_DEVS) * len(SCALE_SAFETY)))
            for _ in range(per_combo):
                sc = gen_fn(rng, nv, nd, ns, idx)
                scenarios.append(sc)
                idx += 1

    rng.shuffle(scenarios)
    return scenarios


# -----------------------------------------------------------------------
# EXECUTION ENGINE
# -----------------------------------------------------------------------

def run_experiment(scenarios, timeout_ms=5000):
    """Run all scenarios through SMTConflictDetector, return result rows."""
    detector = SMTConflictDetector()
    results = []
    total = len(scenarios)

    for i, sc in enumerate(scenarios):
        if (i + 1) % 500 == 0:
            print(f"  Progress: {i+1}/{total} ({(i+1)/total:.0%})", flush=True)

        result = detector.detect_and_resolve(
            sc.branches, sc.conditionals, sc.safety_properties,
            deconflict_strategy="max"
        )

        # Compute metrics
        detected = result.is_conflict
        expected = sc.expected_conflict
        tp = int(expected and detected)
        fp = int(not expected and detected)
        fn = int(expected and not detected)
        tn = int(not expected and not detected)

        resolution_status = "N/A"
        margin_min = margin_max = margin_mean = None
        if result.resolution:
            resolution_status = result.resolution.get("status", "N/A")
            margins = result.resolution.get("safety_margins", {})
            valid_margins = [v for v in margins.values() if v is not None]
            if valid_margins:
                margin_min = min(valid_margins)
                margin_max = max(valid_margins)
                margin_mean = statistics.mean(valid_margins)
        elif not result.is_conflict and result.safety_margins:
            valid_margins = [v for v in result.safety_margins.values() if v is not None]
            if valid_margins:
                margin_min = min(valid_margins)
                margin_max = max(valid_margins)
                margin_mean = statistics.mean(valid_margins)

        core_size = len(result.unsat_core_clauses) if result.unsat_core_clauses else 0
        cat = result.category.value if result.category else "none"

        results.append({
            "scenario_id": sc.scenario_id,
            "origin": sc.origin,
            "template": sc.template,
            "conflict_type": sc.conflict_type,
            "num_vars": sc.num_variables,
            "num_devs": sc.num_developers,
            "num_safety": sc.num_safety_properties,
            "expected_conflict": sc.expected_conflict,
            "detected_conflict": detected,
            "detected_category": cat,
            "TP": tp, "FP": fp, "FN": fn, "TN": tn,
            "solver_time_ms": result.solver_time_ms,
            "resolution_status": resolution_status,
            "unsat_core_size": core_size,
            "margin_min": margin_min,
            "margin_max": margin_max,
            "margin_mean": margin_mean,
        })

    return results


# -----------------------------------------------------------------------
# OUTPUT
# -----------------------------------------------------------------------

def save_csv(results, path):
    if not results:
        return
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=results[0].keys())
        writer.writeheader()
        writer.writerows(results)


def print_summary(results):
    total = len(results)
    tp = sum(r["TP"] for r in results)
    fp = sum(r["FP"] for r in results)
    fn = sum(r["FN"] for r in results)
    tn = sum(r["TN"] for r in results)

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) > 0 else 0
    accuracy = (tp + tn) / total if total > 0 else 0

    times = [r["solver_time_ms"] for r in results]
    times_sorted = sorted(times)

    print("\n" + "=" * 80)
    print("LARGE-SCALE EXPERIMENT RESULTS")
    print("=" * 80)
    print(f"Total scenarios:     {total}")
    print(f"  Real-derived:      {sum(1 for r in results if r['origin'] == 'real_derived')}")
    print(f"  Synthetic:         {sum(1 for r in results if r['origin'] == 'synthetic')}")
    print()
    print("DETECTION METRICS")
    print(f"  TP={tp}  FP={fp}  FN={fn}  TN={tn}")
    print(f"  Accuracy:          {accuracy:.4f}")
    print(f"  Precision:         {precision:.4f}")
    print(f"  Recall:            {recall:.4f}")
    print(f"  F1:                {f1:.4f}")
    print()
    print("SOLVER PERFORMANCE")
    print(f"  Mean time:         {statistics.mean(times):.2f} ms")
    print(f"  Median time:       {statistics.median(times):.2f} ms")
    print(f"  p90:               {times_sorted[int(0.90 * len(times))]:.2f} ms")
    print(f"  p95:               {times_sorted[int(0.95 * len(times))]:.2f} ms")
    print(f"  p99:               {times_sorted[int(0.99 * len(times))]:.2f} ms")
    print(f"  Max:               {max(times):.2f} ms")
    print(f"  Total wall time:   {sum(times)/1000:.1f} s")

    # Breakdown by origin
    print("\nBREAKDOWN BY ORIGIN")
    for origin in ["real_derived", "synthetic"]:
        subset = [r for r in results if r["origin"] == origin]
        if not subset:
            continue
        sub_tp = sum(r["TP"] for r in subset)
        sub_fp = sum(r["FP"] for r in subset)
        sub_fn = sum(r["FN"] for r in subset)
        sub_tn = sum(r["TN"] for r in subset)
        sub_acc = (sub_tp + sub_tn) / len(subset)
        sub_times = [r["solver_time_ms"] for r in subset]
        print(f"  {origin}: n={len(subset)}, acc={sub_acc:.4f}, "
              f"TP={sub_tp} FP={sub_fp} FN={sub_fn} TN={sub_tn}, "
              f"median_time={statistics.median(sub_times):.2f}ms")

    # Breakdown by conflict type
    print("\nBREAKDOWN BY CONFLICT TYPE")
    for ct in ["value_div", "threshold_div", "safety_viol", "mutex", "control"]:
        subset = [r for r in results if r["conflict_type"] == ct]
        if not subset:
            continue
        sub_tp = sum(r["TP"] for r in subset)
        sub_fp = sum(r["FP"] for r in subset)
        sub_fn = sum(r["FN"] for r in subset)
        sub_tn = sum(r["TN"] for r in subset)
        sub_acc = (sub_tp + sub_tn) / len(subset) if subset else 0
        print(f"  {ct}: n={len(subset)}, acc={sub_acc:.4f}, TP={sub_tp} FP={sub_fp} FN={sub_fn} TN={sub_tn}")

    # Breakdown by scale
    print("\nBREAKDOWN BY NUM_VARIABLES")
    for nv in SCALE_VARS:
        subset = [r for r in results if r["num_vars"] == nv]
        if not subset:
            continue
        sub_acc = (sum(r["TP"] + r["TN"] for r in subset)) / len(subset)
        sub_times = [r["solver_time_ms"] for r in subset]
        print(f"  {nv:>4} vars: n={len(subset):<5}, acc={sub_acc:.4f}, "
              f"median={statistics.median(sub_times):.2f}ms, "
              f"p95={sorted(sub_times)[int(0.95*len(sub_times))]:.2f}ms")

    # Resolution stats
    resolvable = [r for r in results if r["detected_conflict"] and r["resolution_status"] != "N/A"]
    if resolvable:
        resolved = sum(1 for r in resolvable if r["resolution_status"] == "resolved")
        print(f"\nRESOLUTION")
        print(f"  Resolvable conflicts: {len(resolvable)}")
        print(f"  Successfully resolved: {resolved} ({resolved/len(resolvable):.1%})")
        margins = [r["margin_mean"] for r in resolvable if r["margin_mean"] is not None]
        if margins:
            print(f"  Mean safety margin post-resolution: {statistics.mean(margins):.2%}")

    # UNSAT core stats
    cores = [r["unsat_core_size"] for r in results if r["unsat_core_size"] > 0]
    if cores:
        print(f"\nUNSAT CORE")
        print(f"  Mean size: {statistics.mean(cores):.1f} clauses")
        print(f"  Median:    {statistics.median(cores):.0f}")
        print(f"  Max:       {max(cores)}")


# -----------------------------------------------------------------------
# MAIN
# -----------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    target = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 42

    print(f"Generating ~{target} scenarios (seed={seed})...", flush=True)
    t0 = time.time()
    scenarios = generate_all_scenarios(target_total=target, seed=seed)
    gen_time = time.time() - t0
    print(f"Generated {len(scenarios)} scenarios in {gen_time:.1f}s", flush=True)

    real_count = sum(1 for s in scenarios if s.origin == "real_derived")
    synth_count = sum(1 for s in scenarios if s.origin == "synthetic")
    print(f"  Real-derived: {real_count} ({real_count/len(scenarios):.0%})")
    print(f"  Synthetic:    {synth_count} ({synth_count/len(scenarios):.0%})")

    print(f"\nRunning experiment...", flush=True)
    t1 = time.time()
    results = run_experiment(scenarios)
    run_time = time.time() - t1
    print(f"Completed in {run_time:.1f}s", flush=True)

    csv_path = "experiment/results_large_scale.csv"
    save_csv(results, csv_path)
    print(f"Results saved to {csv_path}")

    print_summary(results)
