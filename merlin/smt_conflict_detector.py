"""
SMT-Based IaC Conflict Detection Prototype
===========================================
Encodes multi-developer IaC configurations as SMT constraints,
detects conflicts (UNSAT), classifies variables, and resolves
using deconflicting rules with Z3 Optimize().

Author: Sourav Das
Date: March 2026
"""

from z3 import *
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional
import json
import time


# ---------------------------------------------------------------------------
# Variable Role Classification
# ---------------------------------------------------------------------------
class VarRole(Enum):
    TEST_ONLY = "TEST_ONLY"
    ASSIGN_ONLY = "ASSIGN_ONLY"
    MIXED = "MIXED"


class Adjustability(Enum):
    ADJUSTABLE = "ADJUSTABLE"
    FIXED = "FIXED"


def _agg_values(values: list, agg: str) -> float:
    """Numeric counterpart of SMTConflictDetector._combine, for margins."""
    if not values:
        return 0.0 if agg == "sum" else 1.0
    if agg == "sum":
        return float(sum(values))
    out = 1.0
    for v in values:
        out *= float(v)
    return out


class ConflictCategory(Enum):
    VALUE_DIVERGENCE = "VALUE_DIVERGENCE"
    THRESHOLD_DIVERGENCE = "THRESHOLD_DIVERGENCE"
    SAFETY_VIOLATION = "SAFETY_VIOLATION"
    STRUCTURAL_DIVERGENCE = "STRUCTURAL_DIVERGENCE"


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------
@dataclass
class ConfigVar:
    """A configuration variable from a developer branch."""
    name: str
    value: float
    developer: str
    adjustable: Adjustability = Adjustability.ADJUSTABLE


@dataclass
class Conditional:
    """A conditional expression: if (test_var op threshold) assign_var = assign_val."""
    test_var: str
    operator: str  # '>', '<', '>=', '<=', '=='
    threshold: float
    assign_var: str
    assign_val_true: float
    assign_val_false: Optional[float] = None
    developer: str = ""


@dataclass
class SafetyProperty:
    """A safety constraint that must hold for valid configurations.

    `lhs_agg` / `rhs_agg` select how a side's variables are combined:

      "product" (default)  v1 * v2 * ...   e.g. replicas * conn_per_pod
      "sum"                v1 + v2 + ...   e.g. sum of per-service CPU requests

    Aggregate bounds of the form `sum_s cpu_req_s <= node_cap` require "sum".
    The default stays "product" so existing scenarios are unaffected.
    """
    name: str
    expression: str  # Human-readable
    lhs_vars: list = field(default_factory=list)
    operator: str = ">="
    rhs_vars: list = field(default_factory=list)
    rhs_constant: float = 0
    lhs_agg: str = "product"
    rhs_agg: str = "product"


@dataclass
class ConflictResult:
    """Result of conflict detection."""
    is_conflict: bool
    category: Optional[ConflictCategory] = None
    unsat_core_clauses: list = field(default_factory=list)
    conflicting_variables: list = field(default_factory=list)
    resolution: Optional[dict] = None
    solver_time_ms: float = 0
    safety_margins: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Variable Role Classifier
# ---------------------------------------------------------------------------
class VariableRoleClassifier:
    """Classifies variables as TEST_ONLY, ASSIGN_ONLY, or MIXED."""

    def classify(self, variables: list[ConfigVar],
                 conditionals: list[Conditional]) -> dict[str, VarRole]:
        test_vars = set()
        assign_vars = set()

        # Track which variables appear in conditions vs assignments
        for cond in conditionals:
            test_vars.add(cond.test_var)
            assign_vars.add(cond.assign_var)

        # Also mark direct variable assignments
        for var in variables:
            assign_vars.add(var.name)

        all_vars = test_vars | assign_vars
        roles = {}
        for v in all_vars:
            in_test = v in test_vars
            in_assign = v in assign_vars
            if in_test and in_assign:
                roles[v] = VarRole.MIXED
            elif in_test:
                roles[v] = VarRole.TEST_ONLY
            else:
                roles[v] = VarRole.ASSIGN_ONLY

        return roles


# ---------------------------------------------------------------------------
# SMT Conflict Detector
# ---------------------------------------------------------------------------
class SMTConflictDetector:
    """
    Encodes IaC configurations from multiple developer branches as SMT
    constraints and detects conflicts using Z3.
    """

    def __init__(self):
        self.classifier = VariableRoleClassifier()

    def detect_and_resolve(
        self,
        branches: dict[str, list[ConfigVar]],
        conditionals: list[Conditional],
        safety_properties: list[SafetyProperty],
        deconflict_strategy: str = "max"  # "max", "min", "safety_first"
    ) -> ConflictResult:
        """
        Main entry point: detect conflicts and attempt resolution.

        Args:
            branches: {developer_id: [ConfigVar, ...]}
            conditionals: list of conditional expressions
            safety_properties: list of safety constraints
            deconflict_strategy: resolution strategy
        """
        start = time.time()

        # Step 1: Classify variable roles
        all_vars = [v for vs in branches.values() for v in vs]
        roles = self.classifier.classify(all_vars, conditionals)

        # Step 2: Detect conflicts via SMT
        result = self._check_satisfiability(
            branches, conditionals, safety_properties, roles
        )

        # Step 3: If UNSAT, attempt resolution
        if result.is_conflict:
            resolution = self._resolve_unified(
                branches, conditionals, safety_properties,
                roles, deconflict_strategy
            )
            result.resolution = resolution

        result.solver_time_ms = (time.time() - start) * 1000
        return result

    def _check_satisfiability(
        self,
        branches: dict[str, list[ConfigVar]],
        conditionals: list[Conditional],
        safety_properties: list[SafetyProperty],
        roles: dict[str, VarRole]
    ) -> ConflictResult:
        """Check if merged configuration is satisfiable."""
        solver = Solver()
        z3_vars = {}
        tracked_assertions = {}

        # Create Z3 variables for each unique config parameter
        all_var_names = set()
        for vs in branches.values():
            for v in vs:
                all_var_names.add(v.name)
        for c in conditionals:
            all_var_names.add(c.test_var)
            all_var_names.add(c.assign_var)

        for name in all_var_names:
            z3_vars[name] = Real(name)

        # Encode developer value assignments as equality constraints
        # When two developers assign different values, these create conflicts
        for dev_id, vars_list in branches.items():
            for v in vars_list:
                assertion = z3_vars[v.name] == v.value
                tag = Bool(f"dev_{dev_id}_{v.name}")
                solver.assert_and_track(assertion, tag)
                tracked_assertions[str(tag)] = {
                    "type": "value_assignment",
                    "developer": dev_id,
                    "variable": v.name,
                    "value": v.value
                }

        # Encode conditionals
        for i, cond in enumerate(conditionals):
            tv = z3_vars[cond.test_var]
            av = z3_vars[cond.assign_var]
            threshold = cond.threshold

            op_map = {
                '>': tv > threshold,
                '<': tv < threshold,
                '>=': tv >= threshold,
                '<=': tv <= threshold,
                '==': tv == threshold,
            }
            guard = op_map[cond.operator]

            cond_assertion = If(guard,
                                av == cond.assign_val_true,
                                av == cond.assign_val_false if cond.assign_val_false is not None else True)
            tag = Bool(f"cond_{cond.developer}_{i}")
            solver.assert_and_track(cond_assertion, tag)
            tracked_assertions[str(tag)] = {
                "type": "conditional",
                "developer": cond.developer,
                "test_var": cond.test_var,
                "assign_var": cond.assign_var
            }

        # Encode safety properties
        for sp in safety_properties:
            sp_constraint = self._encode_safety_property(sp, z3_vars)
            if sp_constraint is not None:
                tag = Bool(f"safety_{sp.name}")
                solver.assert_and_track(sp_constraint, tag)
                tracked_assertions[str(tag)] = {
                    "type": "safety_property",
                    "name": sp.name,
                    "expression": sp.expression
                }

        # Check satisfiability
        check = solver.check()

        if check == sat:
            # Compute safety margins from the satisfying model
            model = solver.model()
            margins = self._compute_margins(safety_properties, z3_vars, model)
            return ConflictResult(
                is_conflict=False,
                safety_margins=margins
            )
        else:
            # Extract UNSAT core
            core = solver.unsat_core()
            core_info = []
            conflicting_vars = set()
            for c in core:
                key = str(c)
                if key in tracked_assertions:
                    info = tracked_assertions[key]
                    core_info.append(info)
                    if "variable" in info:
                        conflicting_vars.add(info["variable"])
                    if "test_var" in info:
                        conflicting_vars.add(info["test_var"])
                    if "assign_var" in info:
                        conflicting_vars.add(info["assign_var"])

            # Classify conflict category
            category = self._classify_conflict(core_info)

            return ConflictResult(
                is_conflict=True,
                category=category,
                unsat_core_clauses=core_info,
                conflicting_variables=list(conflicting_vars)
            )

    def _resolve_unified(
        self,
        branches: dict[str, list[ConfigVar]],
        conditionals: list[Conditional],
        safety_properties: list[SafetyProperty],
        roles: dict[str, VarRole],
        strategy: str
    ) -> Optional[dict]:
        """
        Unified SMT resolution: encode deconflicting rules as Z3 Optimize()
        objectives. This is the approach suggested by Prof. Kant.
        """
        opt = Optimize()

        # Create new decision variables for resolved values
        z3_new = {}
        z3_orig = {}
        all_var_names = set()
        for vs in branches.values():
            for v in vs:
                all_var_names.add(v.name)
        for c in conditionals:
            all_var_names.add(c.test_var)
            all_var_names.add(c.assign_var)

        for name in all_var_names:
            z3_new[name] = Real(f"{name}_resolved")

        # Track original values per developer
        orig_values = {}
        for dev_id, vars_list in branches.items():
            for v in vars_list:
                if v.name not in orig_values:
                    orig_values[v.name] = []
                orig_values[v.name].append(v.value)

        # FIXED variables: constrain to original value from highest-priority dev
        # ADJUSTABLE variables: leave free within bounds
        for name in all_var_names:
            var_objs = []
            for vs in branches.values():
                for v in vs:
                    if v.name == name:
                        var_objs.append(v)

            if var_objs and var_objs[0].adjustable == Adjustability.FIXED:
                opt.add(z3_new[name] == var_objs[0].value)
            else:
                # Reasonable bounds
                if name in orig_values:
                    min_v = min(orig_values[name])
                    max_v = max(orig_values[name])
                    # Allow up to 2x the max for scaling headroom
                    opt.add(z3_new[name] >= 0)
                    opt.add(z3_new[name] <= max_v * 3)

        # Encode conditionals in the resolver (using resolved variables)
        for i, cond in enumerate(conditionals):
            if cond.test_var in z3_new and cond.assign_var in z3_new:
                tv = z3_new[cond.test_var]
                av = z3_new[cond.assign_var]
                op_map = {
                    '>': tv > cond.threshold,
                    '<': tv < cond.threshold,
                    '>=': tv >= cond.threshold,
                    '<=': tv <= cond.threshold,
                    '==': tv == cond.threshold,
                }
                guard = op_map[cond.operator]
                if cond.assign_val_false is not None:
                    opt.add(If(guard, av == cond.assign_val_true, av == cond.assign_val_false))
                else:
                    opt.add(Implies(guard, av == cond.assign_val_true))

        # Encode safety properties as HARD constraints
        for sp in safety_properties:
            sp_constraint = self._encode_safety_property(sp, z3_new)
            if sp_constraint is not None:
                opt.add(sp_constraint)

        # Encode deconflicting rule as optimization objective
        if strategy == "max":
            # Prefer higher capacity for resource variables
            for name in all_var_names:
                if name in orig_values:
                    max_orig = max(orig_values[name])
                    opt.add_soft(z3_new[name] >= max_orig, weight=1)
        elif strategy == "min":
            for name in all_var_names:
                if name in orig_values:
                    min_orig = min(orig_values[name])
                    opt.add_soft(z3_new[name] <= min_orig, weight=1)
        elif strategy == "safety_first":
            # Maximize resource variables that appear in safety LHS
            # (avoids nonlinear arithmetic which can cause solver timeout)
            safety_lhs_vars = set()
            for sp in safety_properties:
                for v in sp.lhs_vars:
                    safety_lhs_vars.add(v)
            for name in safety_lhs_vars:
                if name in z3_new:
                    opt.maximize(z3_new[name])

        # Perturbation penalty: among all safety-preserving merges, prefer the
        # one that least disturbs what the developers actually wrote. Without
        # this the solver is free to pick any in-bounds value, which yields
        # degenerate repairs (a connection pool "fixed" by dropping it to 0).
        # Declared after the soft clauses so Z3's lexicographic ordering keeps
        # developer preferences at higher priority than minimal perturbation.
        # |x - anchor| is encoded with an auxiliary variable and two linear
        # bounds rather than an if-then-else. The ite form makes the objective
        # non-smooth and, combined with a nonlinear safety property such as
        # replicas * conn_per_pod <= max_clients, sends the optimizer into a
        # search it does not return from. The epigraph form below stays linear.
        fixed_names = {v.name for vs in branches.values() for v in vs
                       if v.adjustable == Adjustability.FIXED}

        # A product side carrying two or more non-FIXED variables makes the
        # objective nonlinear (for example node_cap >= cpu_req * replicas with
        # both adjustable). Z3 can still decide satisfiability there, but
        # optimizing over it is a different problem and does not return within
        # a CI-scale budget. Detection and the unsat core are unaffected; we
        # simply fall back to rule-conformance only for the repair.
        nonlinear = any(
            side_agg == "product"
            and sum(1 for v in side_vars if v not in fixed_names) >= 2
            for sp in safety_properties
            for side_vars, side_agg in ((sp.lhs_vars, sp.lhs_agg), (sp.rhs_vars, sp.rhs_agg))
        )

        deviations = []
        for name in (() if nonlinear else all_var_names):
            if name not in orig_values:
                continue
            if name in fixed_names:
                continue  # pinned by a hard constraint, so perturbation is 0 anyway
            anchor = min(orig_values[name]) if strategy == "min" else max(orig_values[name])
            span = abs(max(orig_values[name])) * 3.0 or 1.0
            x = z3_new[name]
            d = Real(f"{name}_dev")
            opt.add(d >= (x - anchor) / span)
            opt.add(d >= (anchor - x) / span)
            deviations.append(d)

        if deviations:
            total_dev = deviations[0]
            for d in deviations[1:]:
                total_dev = total_dev + d
            opt.minimize(total_dev)

        opt.set("timeout", 10000)  # ms; degrade to "unresolvable" rather than hang
        check = opt.check()
        if check == sat:
            model = opt.model()
            resolved = {}
            for name in all_var_names:
                val = model.eval(z3_new[name], model_completion=True)
                try:
                    resolved[name] = float(val.as_decimal(6).rstrip('?'))
                except (AttributeError, ValueError):
                    resolved[name] = str(val)

            # Compute post-resolution safety margins
            margins = self._compute_margins_from_dict(safety_properties, resolved)
            return {
                "status": "resolved",
                "values": resolved,
                "strategy": strategy,
                "safety_margins": margins
            }
        else:
            return {
                "status": "unresolvable",
                "reason": "No assignment satisfies all hard constraints"
            }

    @staticmethod
    def _combine(var_names, z3_vars, agg):
        """Combine a side's variables under `agg` ("product" or "sum").

        Absent variables are skipped rather than defaulted, so a property
        never silently degenerates: under "product" the identity is 1, under
        "sum" it is 0, and a side naming only unknown variables returns None.
        """
        present = [z3_vars[v] for v in var_names if v in z3_vars]
        if not present:
            return None
        if agg == "sum":
            total = present[0]
            for term in present[1:]:
                total = total + term
            return total
        total = present[0]
        for term in present[1:]:
            total = total * term
        return total

    def _encode_safety_property(self, sp: SafetyProperty, z3_vars: dict):
        """Encode a safety property as a Z3 constraint."""
        if not sp.lhs_vars:
            return None
        lhs = self._combine(sp.lhs_vars, z3_vars, sp.lhs_agg)
        if lhs is None:
            return None

        # Build RHS: aggregate of rhs_vars, scaled by the constant
        if sp.rhs_vars:
            rhs = self._combine(sp.rhs_vars, z3_vars, sp.rhs_agg)
            if rhs is None:
                rhs = RealVal(sp.rhs_constant)
            elif sp.rhs_constant:
                rhs = rhs * sp.rhs_constant
        else:
            rhs = RealVal(sp.rhs_constant)

        op_map = {
            '>=': lhs >= rhs,
            '<=': lhs <= rhs,
            '>': lhs > rhs,
            '<': lhs < rhs,
            '==': lhs == rhs,
        }
        return op_map.get(sp.operator, lhs >= rhs)

    def _encode_margin(self, sp: SafetyProperty, z3_vars: dict, margin_var):
        """Encode margin = (actual - threshold) / threshold for a safety property."""
        if not sp.lhs_vars:
            return None
        lhs = self._combine(sp.lhs_vars, z3_vars, sp.lhs_agg)
        if lhs is None:
            return None

        if sp.rhs_vars:
            rhs = self._combine(sp.rhs_vars, z3_vars, sp.rhs_agg)
            if rhs is None:
                rhs = RealVal(sp.rhs_constant)
            elif sp.rhs_constant:
                rhs = rhs * sp.rhs_constant
        else:
            rhs = RealVal(sp.rhs_constant)

        if sp.operator in ('>=', '>'):
            # margin = (lhs - rhs) / rhs
            return margin_var * rhs == (lhs - rhs)
        else:
            return margin_var * lhs == (rhs - lhs)

    def _compute_margins(self, safety_properties, z3_vars, model):
        """Compute safety margins from a Z3 model."""
        margins = {}
        for sp in safety_properties:
            try:
                def val_of(v):
                    val = model.eval(z3_vars[v], model_completion=True)
                    return float(val.as_decimal(6).rstrip('?'))

                lhs_val = _agg_values([val_of(v) for v in sp.lhs_vars], sp.lhs_agg)
                rhs_val = _agg_values([val_of(v) for v in sp.rhs_vars], sp.rhs_agg)
                rhs_val = (rhs_val * sp.rhs_constant) if (sp.rhs_vars and sp.rhs_constant) \
                    else (rhs_val if sp.rhs_vars else sp.rhs_constant)

                if rhs_val != 0:
                    if sp.operator in ('>=', '>'):
                        margins[sp.name] = (lhs_val - rhs_val) / rhs_val
                    else:
                        margins[sp.name] = (rhs_val - lhs_val) / lhs_val
            except (ValueError, ZeroDivisionError):
                margins[sp.name] = None
        return margins

    def _compute_margins_from_dict(self, safety_properties, resolved):
        """Compute safety margins from resolved dict values."""
        margins = {}
        for sp in safety_properties:
            try:
                lhs_val = _agg_values([float(resolved.get(v, 1)) for v in sp.lhs_vars],
                                      sp.lhs_agg)
                rhs_val = _agg_values([float(resolved.get(v, 1)) for v in sp.rhs_vars],
                                      sp.rhs_agg)
                rhs_val = (rhs_val * sp.rhs_constant) if (sp.rhs_vars and sp.rhs_constant) \
                    else (rhs_val if sp.rhs_vars else sp.rhs_constant)

                if rhs_val != 0:
                    if sp.operator in ('>=', '>'):
                        margins[sp.name] = round((lhs_val - rhs_val) / rhs_val, 4)
                    else:
                        margins[sp.name] = round((rhs_val - lhs_val) / lhs_val, 4)
            except (ValueError, ZeroDivisionError):
                margins[sp.name] = None
        return margins

    def _classify_conflict(self, core_info: list) -> ConflictCategory:
        """Classify the conflict based on UNSAT core contents."""
        has_safety = any(c.get("type") == "safety_property" for c in core_info)
        has_conditional = any(c.get("type") == "conditional" for c in core_info)
        developers = set(c.get("developer") for c in core_info if c.get("developer"))

        if has_safety:
            return ConflictCategory.SAFETY_VIOLATION
        elif has_conditional and len(developers) > 1:
            return ConflictCategory.THRESHOLD_DIVERGENCE
        elif len(developers) > 1:
            return ConflictCategory.VALUE_DIVERGENCE
        else:
            return ConflictCategory.STRUCTURAL_DIVERGENCE


# ---------------------------------------------------------------------------
# Example Scenarios (from the paper)
# ---------------------------------------------------------------------------
def example1_resource_sizing():
    """
    Example 1 from SMT_PDT_Extension.tex: Resource Sizing Conflict.
    Dev A: db_connections = 1000
    Dev B: if (db_connections > 500) cache_nodes = 5 else cache_nodes = 2
    Dev C: api_replicas = 2
    Safety: total_memory >= api_replicas * cache_nodes * memory_per_cache
    With total_memory = 4GB, memory_per_cache = 1GB -> UNSAT
    """
    print("=" * 70)
    print("EXAMPLE 1: Resource Sizing Conflict (Safety Property Violation)")
    print("=" * 70)

    branches = {
        "DevA": [
            ConfigVar("db_connections", 1000, "DevA", Adjustability.FIXED),
        ],
        "DevB": [
            ConfigVar("memory_per_cache", 1, "DevB", Adjustability.FIXED),
        ],
        "DevC": [
            ConfigVar("api_replicas", 2, "DevC", Adjustability.FIXED),
            ConfigVar("total_memory", 4, "DevC", Adjustability.ADJUSTABLE),
        ],
    }

    conditionals = [
        Conditional(
            test_var="db_connections", operator=">", threshold=500,
            assign_var="cache_nodes", assign_val_true=5, assign_val_false=2,
            developer="DevB"
        ),
    ]

    safety_properties = [
        SafetyProperty(
            name="memory_bound",
            expression="total_memory >= api_replicas * cache_nodes * memory_per_cache",
            lhs_vars=["total_memory"],
            operator=">=",
            rhs_vars=["api_replicas", "cache_nodes", "memory_per_cache"],
            rhs_constant=1
        ),
    ]

    detector = SMTConflictDetector()

    # Classify variables
    all_vars = [v for vs in branches.values() for v in vs]
    roles = detector.classifier.classify(all_vars, conditionals)
    print("\nVariable Role Classification:")
    for var, role in sorted(roles.items()):
        print(f"  {var}: {role.value}")

    # Detect and resolve
    result = detector.detect_and_resolve(
        branches, conditionals, safety_properties, deconflict_strategy="safety_first"
    )

    print(f"\nConflict Detected: {result.is_conflict}")
    if result.is_conflict:
        print(f"Category: {result.category.value}")
        print(f"Conflicting Variables: {result.conflicting_variables}")
        print(f"UNSAT Core ({len(result.unsat_core_clauses)} clauses):")
        for clause in result.unsat_core_clauses:
            print(f"  - [{clause['type']}] {clause}")

    if result.resolution:
        print(f"\nResolution Status: {result.resolution['status']}")
        if result.resolution['status'] == 'resolved':
            print(f"Strategy: {result.resolution['strategy']}")
            print("Resolved Values:")
            for k, v in sorted(result.resolution['values'].items()):
                print(f"  {k} = {v}")
            print("Post-Resolution Safety Margins:")
            for k, v in result.resolution['safety_margins'].items():
                print(f"  {k}: {v:.1%}" if v is not None else f"  {k}: N/A")

    print(f"\nSolver Time: {result.solver_time_ms:.1f} ms")
    return result


def example2_threshold_divergence():
    """
    Example 2 from SMT_PDT_Extension.tex: Threshold Divergence.
    Dev A: if (load > 500) cache_size = 8
    Dev B: if (load > 300) cache_size = 6
    For load > 500, both trigger with different values.
    """
    print("\n" + "=" * 70)
    print("EXAMPLE 2: Threshold Divergence Conflict")
    print("=" * 70)

    # When load > 500, both conditionals fire and assign different values
    branches = {
        "DevA": [
            ConfigVar("load", 600, "DevA", Adjustability.FIXED),
        ],
        "DevB": [
            ConfigVar("load", 600, "DevB", Adjustability.FIXED),
        ],
    }

    conditionals = [
        Conditional(
            test_var="load", operator=">", threshold=500,
            assign_var="cache_size", assign_val_true=8, assign_val_false=2,
            developer="DevA"
        ),
        Conditional(
            test_var="load", operator=">", threshold=300,
            assign_var="cache_size", assign_val_true=6, assign_val_false=2,
            developer="DevB"
        ),
    ]

    safety_properties = []

    detector = SMTConflictDetector()

    all_vars = [v for vs in branches.values() for v in vs]
    roles = detector.classifier.classify(all_vars, conditionals)
    print("\nVariable Role Classification:")
    for var, role in sorted(roles.items()):
        print(f"  {var}: {role.value}")
    mixed_count = sum(1 for r in roles.values() if r == VarRole.MIXED)
    total = len(roles)
    print(f"\nMIXED variable ratio: {mixed_count}/{total} = {mixed_count/total:.0%}")

    result = detector.detect_and_resolve(
        branches, conditionals, safety_properties, deconflict_strategy="max"
    )

    print(f"\nConflict Detected: {result.is_conflict}")
    if result.is_conflict:
        print(f"Category: {result.category.value}")
        print(f"Conflicting Variables: {result.conflicting_variables}")

    if result.resolution:
        print(f"\nResolution Status: {result.resolution['status']}")
        if result.resolution['status'] == 'resolved':
            print("Resolved Values:")
            for k, v in sorted(result.resolution['values'].items()):
                print(f"  {k} = {v}")

    print(f"\nSolver Time: {result.solver_time_ms:.1f} ms")
    return result


def example3_value_divergence():
    """
    Simple value divergence: Dev A sets replicas=3, Dev B sets replicas=5.
    """
    print("\n" + "=" * 70)
    print("EXAMPLE 3: Simple Value Divergence")
    print("=" * 70)

    branches = {
        "DevA": [
            ConfigVar("replicas", 3, "DevA"),
            ConfigVar("memory_gb", 8, "DevA"),
        ],
        "DevB": [
            ConfigVar("replicas", 5, "DevB"),
            ConfigVar("memory_gb", 16, "DevB"),
        ],
    }

    safety_properties = [
        SafetyProperty(
            name="memory_per_replica",
            expression="memory_gb >= replicas * 2",
            lhs_vars=["memory_gb"],
            operator=">=",
            rhs_vars=["replicas"],
            rhs_constant=2
        ),
    ]

    detector = SMTConflictDetector()
    result = detector.detect_and_resolve(
        branches, [], safety_properties, deconflict_strategy="max"
    )

    print(f"\nConflict Detected: {result.is_conflict}")
    if result.is_conflict:
        print(f"Category: {result.category.value}")
        print(f"Conflicting Variables: {result.conflicting_variables}")

    if result.resolution:
        print(f"\nResolution Status: {result.resolution['status']}")
        if result.resolution['status'] == 'resolved':
            print("Resolved Values:")
            for k, v in sorted(result.resolution['values'].items()):
                print(f"  {k} = {v}")
            print("Post-Resolution Safety Margins:")
            for k, v in result.resolution['safety_margins'].items():
                print(f"  {k}: {v:.1%}" if v is not None else f"  {k}: N/A")

    print(f"\nSolver Time: {result.solver_time_ms:.1f} ms")
    return result


def example4_no_conflict():
    """
    No conflict case: both developers agree on values.
    """
    print("\n" + "=" * 70)
    print("EXAMPLE 4: No Conflict (SAT)")
    print("=" * 70)

    branches = {
        "DevA": [
            ConfigVar("replicas", 3, "DevA"),
            ConfigVar("memory_gb", 16, "DevA"),
        ],
        "DevB": [
            ConfigVar("replicas", 3, "DevB"),
            ConfigVar("memory_gb", 16, "DevB"),
        ],
    }

    safety_properties = [
        SafetyProperty(
            name="memory_per_replica",
            expression="memory_gb >= replicas * 2",
            lhs_vars=["memory_gb"],
            operator=">=",
            rhs_vars=["replicas"],
            rhs_constant=2
        ),
    ]

    detector = SMTConflictDetector()
    result = detector.detect_and_resolve(branches, [], safety_properties)

    print(f"\nConflict Detected: {result.is_conflict}")
    if not result.is_conflict:
        print("Safety Margins:")
        for k, v in result.safety_margins.items():
            print(f"  {k}: {v:.1%}" if v is not None else f"  {k}: N/A")

    print(f"\nSolver Time: {result.solver_time_ms:.1f} ms")
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print("SMT-Based IaC Conflict Detection Prototype")
    print("Z3 version:", get_version_string())
    print()

    r1 = example1_resource_sizing()
    r2 = example2_threshold_divergence()
    r3 = example3_value_divergence()
    r4 = example4_no_conflict()

    print("\n" + "=" * 70)
    print("SUMMARY")
    print("=" * 70)
    examples = [
        ("Ex1: Resource Sizing", r1),
        ("Ex2: Threshold Divergence", r2),
        ("Ex3: Value Divergence", r3),
        ("Ex4: No Conflict", r4),
    ]
    print(f"{'Example':<30} {'Conflict?':<12} {'Category':<25} {'Resolved?':<12} {'Time (ms)'}")
    print("-" * 95)
    for name, r in examples:
        conflict = "YES" if r.is_conflict else "NO"
        cat = r.category.value if r.category else "---"
        resolved = r.resolution['status'] if r.resolution else "---"
        print(f"{name:<30} {conflict:<12} {cat:<25} {resolved:<12} {r.solver_time_ms:.1f}")
