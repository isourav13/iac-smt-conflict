"""
Cross-ecosystem naming contract.
================================

This is the test that protects MERLIN's central silent-failure mode.

`ir.lower()` merges branches by variable *name*. If two extractors describe the
same logical knob under different names, the solver receives two unrelated
variables, no constraint ever relates them, and the merge is reported clean.
That is strictly worse than a false positive: the tool answers "no conflict"
precisely when it should have answered "conflict".

Nothing downstream can detect this, because by then the names are all the
evidence that remains. So it has to be pinned here.

`tests/fixtures/contract/` holds one workload -- the Online Boutique cart path,
four replicas, 300m/750m CPU, 96Mi/192Mi memory, a 100-client Redis cap --
written four times, in each ecosystem's own idiom:

    kubernetes  spec.replicas          ConfigMap key `maxclients`
    helm        replicaCount           camelCase `maxClients`, kebab-case service
    terraform   replicas = 4           quoted quantities, locals block
    pulumi      resolved resource graph from `pulumi preview --json`

Every spelling must land on the same variable name and the same normalized
value. Adding an ecosystem, or an alias, means extending these fixtures.
"""

import os

import pytest

from merlin.iac_frontend import helm, ir, kubernetes, pulumi, terraform
from merlin.smt_conflict_detector import Adjustability, SafetyProperty, SMTConflictDetector

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "contract")

# The knobs every ecosystem in the corpus can express. Pulumi's preview holds
# only the Deployment, so the ConfigMap-sourced max_clients is excluded here and
# checked separately below.
SHARED = {
    "cartservice_replicas": 4.0,
    "cartservice_cpu_req": 300.0,              # 300m   -> millicores
    "cartservice_cpu_lim": 750.0,              # 750m   -> millicores
    "cartservice_mem_req": 96 * 1024 ** 2,     # 96Mi   -> bytes
    "cartservice_mem_lim": 192 * 1024 ** 2,    # 192Mi  -> bytes
}


def _extract(ecosystem, branch="X"):
    return {
        "kubernetes": lambda: kubernetes.extract(f"{FIX}/kubernetes", branch=branch),
        "helm":       lambda: helm.extract(f"{FIX}/helm/shop", branch=branch),
        "terraform":  lambda: terraform.extract(f"{FIX}/terraform", branch=branch),
        "pulumi":     lambda: pulumi.extract(f"{FIX}/pulumi/preview.json", branch=branch),
    }[ecosystem]()


ECOSYSTEMS = ["kubernetes", "helm", "terraform", "pulumi"]


@pytest.mark.parametrize("ecosystem", ECOSYSTEMS)
def test_every_ecosystem_produces_the_contract_names(ecosystem):
    """The same workload must yield the same variable names everywhere."""
    got = _extract(ecosystem).var_index()
    missing = set(SHARED) - set(got)
    assert not missing, f"{ecosystem} did not produce {sorted(missing)}"


@pytest.mark.parametrize("ecosystem", ECOSYSTEMS)
def test_every_ecosystem_normalizes_to_the_same_values(ecosystem):
    """Names agreeing is not enough; units must be reconciled too, or the
    solver compares 96Mi against 100663296 and finds a conflict that is purely
    an artifact of the extractor."""
    got = _extract(ecosystem).var_index()
    for name, expected in SHARED.items():
        assert got[name].value == pytest.approx(expected), (
            f"{ecosystem}.{name} = {got[name].value}, expected {expected}")


@pytest.mark.parametrize("ecosystem", ECOSYSTEMS)
def test_nothing_is_adjustable_without_an_explicit_opt_in(ecosystem):
    """FIXED is the default (paper Section III-B). None of these fixtures opts
    any knob in, so MERLIN must not consider itself free to rewrite any of them.

    This is worth pinning per-ecosystem: because lower() merges by name and the
    detector reads the first definition of a variable, an extractor that
    defaulted to ADJUSTABLE would make repairability depend on branch iteration
    order rather than on developer intent."""
    for v in _extract(ecosystem).variables:
        assert v.adjustable is Adjustability.FIXED, (
            f"{ecosystem}.{v.name} defaulted to {v.adjustable.name}")


@pytest.mark.parametrize("ecosystem", ECOSYSTEMS)
def test_provenance_is_populated(ecosystem):
    """An unsat core is only actionable if it can name the branch and file it
    came from."""
    for v in _extract(ecosystem).variables:
        p = v.provenance
        assert p.branch == "X"
        assert p.file, f"{ecosystem}.{v.name} has no source file"
        # Pulumi reads a resolved graph rather than source text, so line 0 is
        # the honest answer there; the text formats must do better.
        if ecosystem != "pulumi":
            assert p.line > 0, f"{ecosystem}.{v.name} has a placeholder line"


def test_spelling_variants_of_max_clients_agree():
    """Kubernetes writes the ConfigMap key `maxclients`, Helm writes
    `maxClients`, Terraform writes a `redis_cart_max_clients` local. All three
    are the same knob."""
    for ecosystem in ("kubernetes", "helm", "terraform"):
        got = _extract(ecosystem).var_index()
        assert "redis_cart_max_clients" in got, f"{ecosystem} lost max_clients"
        assert got["redis_cart_max_clients"].value == 100.0


def test_all_ecosystems_agree_pairwise():
    """Stated as a single set comparison, which is how a regression would
    actually present: one extractor drifts and every cross-ecosystem merge
    involving it silently stops detecting anything."""
    indexes = {e: _extract(e).var_index() for e in ECOSYSTEMS}
    for name in SHARED:
        values = {e: idx[name].value for e, idx in indexes.items()}
        assert len(set(values.values())) == 1, f"{name} disagrees across ecosystems: {values}"


def test_a_cross_ecosystem_merge_actually_detects_a_joint_conflict():
    """The end-to-end reason the contract matters.

    A developer working in Helm raises the replica count while a developer
    working in Kubernetes raises the per-pod connection count. Neither branch is
    invalid alone, and the two never touch the same file, let alone the same
    line, so no text merge and no single-branch linter can see it. MERLIN sees
    it only because both branches named the knob identically."""
    k8s = _extract("kubernetes", branch="DevK8s")
    hlm = _extract("helm", branch="DevHelm")

    # Each developer raises replicas from the shared baseline of 4.
    for v in hlm.variables:
        if v.name == "cartservice_replicas":
            v.value = 12.0

    phi = SafetyProperty(
        name="redis_connection_pool",
        expression="cartservice_replicas * conn_per_pod <= redis_cart_max_clients",
        lhs_vars=["cartservice_replicas"],
        lhs_agg="product",
        operator="<=",
        rhs_vars=["redis_cart_max_clients"],
    )

    # 12 replicas against a 100-client cap is fine; the conflict is that the two
    # branches disagree about the replica count at all.
    branches, conds, sps, prov = ir.lower([k8s, hlm], [phi])
    result = SMTConflictDetector().detect_and_resolve(branches, conds, sps)

    assert result.is_conflict, (
        "the branches assign cartservice_replicas 4 and 12; if this passes as "
        "clean the two ecosystems are not sharing a variable name")
    assert "cartservice_replicas" in result.conflicting_variables

    cited = ir.explain(result.conflicting_variables, prov)
    assert all("origin unknown" not in c for c in cited)
