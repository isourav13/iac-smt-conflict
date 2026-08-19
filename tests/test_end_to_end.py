"""
End-to-end pipeline test: real IaC files -> IR -> SMT -> repair.
================================================================

This is the test that exercises the claim in Section IV-B: developer branches
are read from disk, normalized to an IR carrying provenance back to
(file, line, branch), encoded as tracked Z3 assertions, and either resolved or
returned as a localized unsat core.

The scenario is the paper's motivating conflict. Two developers edit different
knobs of the Online Boutique cart path, each change is valid on its own, and
the merge violates the connection-pool invariant

    cartservice_replicas * redis_cart_conn_per_pod <= redis_cart_max_clients

Fixtures live in tests/fixtures/e2e/{base,branch-a,branch-b}.
"""

import os

import pytest

from merlin.iac_frontend import kubernetes, ir
from merlin.smt_conflict_detector import SMTConflictDetector, SafetyProperty, Adjustability

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "e2e")

PHI1 = SafetyProperty(
    name="redis_connection_pool",
    expression="cartservice_replicas * redis_cart_conn_per_pod <= redis_cart_max_clients",
    lhs_vars=["cartservice_replicas", "redis_cart_conn_per_pod"],
    lhs_agg="product",
    operator="<=",
    rhs_vars=["redis_cart_max_clients"],
)


def _pipeline():
    base = kubernetes.extract(os.path.join(FIX, "base"), branch="base")
    a = kubernetes.extract(os.path.join(FIX, "branch-a"), branch="DevA")
    b = kubernetes.extract(os.path.join(FIX, "branch-b"), branch="DevB")
    views = ir.merge_view(base, [a, b])
    return views, ir.lower(views, [PHI1])


def test_extraction_recovers_values_units_and_lines():
    a = kubernetes.extract(os.path.join(FIX, "branch-a"), branch="DevA")
    assert a.warnings == []
    by_name = a.var_index()

    assert by_name["cartservice_replicas"].value == 5
    assert by_name["cartservice_cpu_req"].value == 200          # "200m" -> millicores
    assert by_name["cartservice_mem_req"].value == 64 * 1024**2  # "64Mi" -> bytes
    assert by_name["redis_cart_max_clients"].value == 100

    prov = by_name["cartservice_replicas"].provenance
    assert prov.branch == "DevA"
    assert prov.line > 0, "line numbers must be real, not placeholders"
    assert prov.file.endswith("cartservice.yaml")


def test_merge_view_isolates_only_what_each_branch_changed():
    """The heart of modelling a merge rather than two full specifications."""
    views, _ = _pipeline()
    changed = {v.branch: {x.name for x in v.variables} for v in views}

    assert changed["DevA"] == {"cartservice_replicas"}
    assert changed["DevB"] == {"redis_cart_conn_per_pod"}
    # everything neither developer touched still constrains the solver
    assert "redis_cart_max_clients" in changed["base"]


def test_branch_names_are_stable_across_branches():
    """If two branches named the same knob differently the solver would see two
    unrelated variables and silently detect nothing."""
    a = kubernetes.extract(os.path.join(FIX, "branch-a"), branch="DevA")
    b = kubernetes.extract(os.path.join(FIX, "branch-b"), branch="DevB")
    assert set(a.var_index()) == set(b.var_index())


def test_joint_conflict_is_detected_and_is_genuinely_joint():
    _, (branches, conds, sps, prov) = _pipeline()
    det = SMTConflictDetector()

    res = det.detect_and_resolve(branches, conds, sps)
    assert res.is_conflict

    # Neither branch disagrees with the other about any value, so without the
    # safety property there is nothing to find. That is what makes this class
    # invisible to text merge and to single-branch linters.
    control = det.detect_and_resolve(branches, conds, [])
    assert not control.is_conflict


def test_unsat_core_carries_file_line_branch_provenance():
    _, (branches, conds, sps, prov) = _pipeline()
    res = SMTConflictDetector().detect_and_resolve(branches, conds, sps)

    cited = ir.explain(res.conflicting_variables, prov)
    assert any("branch-a/cartservice.yaml" in c and "DevA" in c for c in cited)
    assert any("branch-b/cartservice.yaml" in c and "DevB" in c for c in cited)
    assert all("origin unknown" not in c for c in cited)


def test_repair_matches_the_papers_live_cluster_result():
    """Section V-F reports the resolver returning conn_per_pod = 20 while
    preserving branch A's replica count of 5."""
    _, (branches, conds, sps, _) = _pipeline()
    res = SMTConflictDetector().detect_and_resolve(branches, conds, sps)

    values = (res.resolution or {}).get("values", {})
    assert (res.resolution or {}).get("status") == "resolved"
    assert values["cartservice_replicas"] == 5
    assert values["redis_cart_conn_per_pod"] == 20
    assert (values["cartservice_replicas"] * values["redis_cart_conn_per_pod"]
            <= values["redis_cart_max_clients"])


def test_nothing_is_altered_when_no_knob_is_released():
    """FIXED is the default. With no explicit `# merlin:adjustable` marker the
    solver must decline to repair and hand back the core for arbitration
    rather than silently overriding developer intent."""
    _, (branches, conds, sps, _) = _pipeline()
    pinned = {
        dev: [Adjustability.FIXED and type(v)(v.name, v.value, v.developer, Adjustability.FIXED)
              for v in vs]
        for dev, vs in branches.items()
    }
    res = SMTConflictDetector().detect_and_resolve(pinned, conds, sps)
    assert res.is_conflict
    assert (res.resolution or {}).get("status") == "unresolvable"
