"""
Tests for the Kubernetes extractor in MERLIN's IaC front-end.
=============================================================

Everything here runs against real fixture files under
`tests/fixtures/kubernetes/`; the parser is never monkeypatched, because the
properties under test (line numbers, comment survival, multi-document
recovery) only exist because of how ruamel actually reads bytes off disk.

The naming-stability tests are the important ones. If two branches that edit
the same logical knob ever stop producing identical variable names, the SMT
encoder sees unrelated variables and silently detects nothing, so that failure
mode is asserted directly rather than inferred from a conflict count. Each of
them is built from a pair of branches differing ONLY in something incidental
that a developer is free to choose: which files the objects live in, how the
ConfigMap keys are spelled and cased, and what suffix the house style hangs on
a ConfigMap name. None of those may reach a variable name.

The one incidental factor that does still reach a name, the number of
containers in a pod, is asserted too: not as stability, which `ir.service_key`
cannot give without breaking agreement with the three ecosystems that have no
container concept, but as a warning the caller cannot miss.

Author: Sourav Das
"""

from __future__ import annotations

import os

import pytest

from merlin.iac_frontend import ir, kubernetes
from merlin.smt_conflict_detector import Adjustability, SMTConflictDetector


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "kubernetes")


def fixture(*parts: str) -> str:
    return os.path.join(FIXTURES, *parts)


def values(bir) -> dict[str, float]:
    return {v.name: v.value for v in bir.variables}


# ---------------------------------------------------------------------------
# Happy path: the paper's motivating case
# ---------------------------------------------------------------------------
def test_motivating_case_cartservice_and_redis_cart():
    bir = kubernetes.extract(fixture("branch_a"), branch="DevA")

    assert bir.source == "kubernetes"
    assert bir.branch == "DevA"
    # The conflict in the paper is the cartservice replica count against the
    # redis connection ceiling, so a Deployment knob and a ConfigMap knob must
    # both survive extraction from one branch, under names a safety property
    # can be written against.
    assert values(bir) == {
        "cartservice_replicas": 3.0,
        "cartservice_cpu_req": 200.0,
        "cartservice_mem_req": 67108864.0,
        "cartservice_cpu_lim": 300.0,
        "cartservice_mem_lim": 134217728.0,
        "redis_cart_max_clients": 100.0,
    }
    # Clean input is clean: a branch that warns about nothing is what makes a
    # warning worth reading anywhere else.
    assert bir.warnings == []


def test_every_variable_carries_unit_raw_and_knob_vocabulary():
    bir = kubernetes.extract(fixture("branch_a"), branch="DevA")
    index = bir.var_index()

    assert index["cartservice_mem_lim"].raw == "128Mi"
    assert index["cartservice_mem_lim"].unit == "bytes"
    assert index["cartservice_cpu_req"].raw == "200m"
    assert index["cartservice_cpu_req"].unit == "millicores"
    assert index["redis_cart_max_clients"].raw == "100"
    assert index["redis_cart_max_clients"].unit == "count"

    # Every name must decompose into a known knob, and carry that knob's unit.
    for var in bir.variables:
        knobs = [k for k in ir.KNOBS if var.name.endswith("_" + k)]
        assert knobs, var.name
        assert var.unit == ir.KNOBS[max(knobs, key=len)], var.name


def test_configmap_key_spellings_normalize_onto_one_knob():
    # "maxclients" (branch A) and "max-clients" (branch B) are the same knob.
    a = kubernetes.extract(fixture("branch_a"), branch="DevA")
    b = kubernetes.extract(fixture("branch_b"), branch="DevB")
    assert "redis_cart_max_clients" in values(a)
    assert "redis_cart_max_clients" in values(b)


def test_single_file_path_is_accepted():
    bir = kubernetes.extract(fixture("branch_a", "cart.yaml"), branch="DevA")
    assert "cartservice_replicas" in values(bir)


def test_service_kinds_without_knobs_are_ignored_silently():
    """A kind MERLIN models nothing about is skipped without noise.

    It is not enough that a Service yields no variable, since nothing in it
    could: the point is that it must not warn either, or every real branch
    would bury its genuine warnings under one per Service, Ingress and
    ServiceAccount it contains.
    """
    bir = kubernetes.extract(fixture("partial"), branch="DevP")
    assert not any(name.startswith("ignored_") for name in values(bir))
    assert not any("ignored" in w or "Service/" in w for w in bir.warnings)


# ---------------------------------------------------------------------------
# Naming stability across branches
# ---------------------------------------------------------------------------
def test_naming_is_stable_across_differently_organized_branches():
    """Two branches, different files, different key order, same names."""
    a = kubernetes.extract(fixture("branch_a"), branch="DevA")
    b = kubernetes.extract(fixture("branch_b"), branch="DevB")

    assert set(values(a)) == set(values(b))
    # Same names, genuinely different values: that is what makes it a conflict
    # rather than an artifact of two branches never having been compared.
    assert values(a)["cartservice_replicas"] != values(b)["cartservice_replicas"]
    assert values(a)["cartservice_cpu_lim"] != values(b)["cartservice_cpu_lim"]


def test_naming_survives_a_different_configmap_house_style():
    """Two branches differing only in how they spell things must still line up.

    Branch B puts both objects in one file, renames the ConfigMap `redis-cart`
    to `redis-cart-config`, a convention much of the ecosystem uses, and writes
    its keys in camelCase. Nothing logical changed. Keying off the ConfigMap's
    own name and matching keys against a local spelling table made both of
    those rename the variable, so the two branches shared no redis knob at all.
    """
    a = kubernetes.extract(fixture("restyled_a"), branch="DevA")
    b = kubernetes.extract(fixture("restyled_b"), branch="DevB")

    assert set(values(a)) == set(values(b))
    assert values(a)["redis_cart_max_clients"] != values(b)["redis_cart_max_clients"]
    # `connectionsPerPod` is the shared alias vocabulary doing its job: the old
    # local table dropped the camelCase spelling with no warning at all.
    assert values(a)["redis_cart_conn_per_pod"] == 20.0
    assert values(b)["redis_cart_conn_per_pod"] == 16.0
    # The guess about the suffix is stated, not silent.
    assert any("redis-cart-config" in w and "redis-cart" in w for w in b.warnings)


def test_a_restyled_branch_still_produces_a_detectable_conflict():
    """The property that matters, asserted through the solver rather than by eye.

    The two branches disagree about exactly one thing, the redis connection
    ceiling, and every other value they share is identical. So the whole merge
    turns on whether both branches called that knob the same thing: name it two
    ways and the solver reports a clean merge with nothing to look at, which is
    the silent non-detection this front-end exists to avoid.
    """
    a = kubernetes.extract(fixture("restyled_a"), branch="DevA")
    b = kubernetes.extract(fixture("restyled_b"), branch="DevB")

    branches, conditionals, safety, _ = ir.lower([a, b])
    result = SMTConflictDetector().detect_and_resolve(branches, conditionals, safety)

    assert result.is_conflict
    assert "redis_cart_max_clients" in result.conflicting_variables


def test_stable_names_let_the_solver_see_the_divergence():
    """End-to-end guard: the names must survive `ir.lower` into the detector."""
    a = kubernetes.extract(fixture("branch_a"), branch="DevA")
    b = kubernetes.extract(fixture("branch_b"), branch="DevB")

    branches, conditionals, safety, prov = ir.lower([a, b])
    result = SMTConflictDetector().detect_and_resolve(branches, conditionals, safety)

    assert result.is_conflict
    assert "cartservice_replicas" in prov
    assert prov["cartservice_replicas"].branch == "DevA"
    assert ir.explain(["cartservice_replicas"], prov)[0].endswith("(spec.replicas)")


# ---------------------------------------------------------------------------
# Unit conversion
# ---------------------------------------------------------------------------
def test_unit_conversion_edge_cases():
    bir = kubernetes.extract(fixture("units"), branch="DevU")
    got = values(bir)

    assert got["unitsvc_cpu_req"] == 2000.0        # bare "2" cores -> millicores
    assert got["unitsvc_cpu_lim"] == 500.0         # "500m" is already millicores
    assert got["unitsvc_mem_lim"] == 1073741824.0  # "1Gi" is binary, not decimal
    assert got["unitsvc_replicas"] == 2.0          # quoted scalar, still numeric


def test_bare_m_on_memory_stays_millibytes_defect_k1():
    """Kubernetes reads memory '128974848m' as ~129 KB, not ~129 MB.

    Reproducing that is the point of real defect K1; an extractor that
    "corrects" it would hide the very bug MERLIN is supposed to surface.
    """
    bir = kubernetes.extract(fixture("units"), branch="DevU")
    assert values(bir)["unitsvc_mem_req"] == pytest.approx(128974.848)
    assert values(bir)["unitsvc_mem_req"] == ir.parse_memory("128974848m")


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------
def test_provenance_line_numbers_are_one_indexed_source_lines():
    path = fixture("branch_a", "cart.yaml")
    bir = kubernetes.extract(path, branch="DevA")
    index = bir.var_index()

    expected = {
        "cartservice_replicas": 7,
        "cartservice_cpu_req": 23,
        "cartservice_mem_req": 24,
        "cartservice_cpu_lim": 26,
        "cartservice_mem_lim": 27,
        "redis_cart_max_clients": 34,   # second document of the same file
    }
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()

    for name, line in expected.items():
        prov = index[name].provenance
        assert prov.line == line, name
        assert prov.file == path
        assert prov.branch == "DevA"
        # The cited line must really contain the raw value.
        assert index[name].raw.strip('"') in lines[line - 1], name

    assert index["cartservice_replicas"].provenance.resource == "Deployment/cartservice"
    assert index["redis_cart_max_clients"].provenance.resource == "ConfigMap/redis-cart"
    assert index["cartservice_mem_lim"].provenance.path == (
        "spec.template.spec.containers[0].resources.limits.memory")


def test_provenance_lines_survive_document_recovery():
    """Lines stay absolute even when a file is re-split after a parse error."""
    path = fixture("malformed", "mixed.yaml")
    bir = kubernetes.extract(path, branch="DevX")
    index = bir.var_index()

    assert index["goodfirst_replicas"].provenance.line == 6
    assert index["goodlast_replicas"].provenance.line == 20


# ---------------------------------------------------------------------------
# Malformed and partial input must warn, never raise
# ---------------------------------------------------------------------------
def test_malformed_document_warns_and_later_documents_still_extract():
    bir = kubernetes.extract(fixture("malformed"), branch="DevX")
    got = values(bir)

    assert got["goodfirst_replicas"] == 2.0
    assert got["goodlast_replicas"] == 6.0          # after the broken document
    assert "brokenmiddle_replicas" not in got
    assert any("malformed document" in w for w in bir.warnings)


def test_partial_input_warns_instead_of_raising():
    bir = kubernetes.extract(fixture("partial"), branch="DevP")
    got = values(bir)
    joined = "\n".join(bir.warnings)

    assert got == {"notemplate_replicas": 2.0, "badvalues_cpu_req": 100.0}
    assert "has no metadata.name" in joined              # unnamed workload
    assert "{{ .Values.replicaCount }}" in joined        # unresolved template
    assert "'200mb'" in joined                           # not a k8s quantity
    assert "empty value" in joined                       # key present, no value
    assert "'unlimited'" in joined                       # non-numeric ConfigMap


def test_missing_path_warns_and_returns_an_empty_branch():
    bir = kubernetes.extract(fixture("does_not_exist"), branch="DevP")
    assert bir.variables == []
    assert any("does not exist" in w for w in bir.warnings)


def test_duplicate_definition_keeps_the_first_and_warns():
    bir = kubernetes.extract(fixture("duplicate"), branch="DevD")
    assert values(bir)["dupsvc_replicas"] == 2.0
    assert any("duplicate definition of dupsvc_replicas" in w for w in bir.warnings)


# ---------------------------------------------------------------------------
# Adjustability: FIXED unless explicitly opted in
# ---------------------------------------------------------------------------
def test_plain_manifests_are_fixed_by_default():
    bir = kubernetes.extract(fixture("branch_a"), branch="DevA")
    assert all(v.adjustable is Adjustability.FIXED for v in bir.variables)


def test_inline_marker_opts_a_value_in():
    bir = kubernetes.extract(fixture("adjustable"), branch="DevA")
    index = bir.var_index()

    adjustable = {n for n, v in index.items() if v.adjustable is Adjustability.ADJUSTABLE}
    assert adjustable == {"adjsvc_replicas", "adjsvc_mem_req", "adjsvc_conn_per_pod"}
    # Siblings on adjacent lines must not be dragged in with their neighbour.
    assert index["adjsvc_cpu_req"].adjustable is Adjustability.FIXED
    assert index["adjsvc_mem_lim"].adjustable is Adjustability.FIXED


def test_standalone_marker_comment_does_not_opt_the_next_key_in():
    """A marker on its own line documents intent, it does not grant it."""
    bir = kubernetes.extract(fixture("adjustable"), branch="DevA")
    assert bir.var_index()["adjsvc_max_connections"].adjustable is Adjustability.FIXED


def test_a_marker_shared_by_two_keys_on_one_line_releases_neither():
    """`requests: {cpu: 100m, memory: 64Mi}  # merlin:adjustable` is ambiguous.

    The raw-source backstop can attribute a marker to a line but not to a key,
    so on a flow mapping one marker released every quantity on the line. FIXED
    is the conservative default precisely so that MERLIN never retunes a value
    nobody released, and a marker nobody can be shown to own is not a release.
    """
    bir = kubernetes.extract(fixture("flowmap"), branch="DevF")
    index = bir.var_index()

    assert index["flowsvc_cpu_req"].adjustable is Adjustability.FIXED
    assert index["flowsvc_mem_req"].adjustable is Adjustability.FIXED
    # The same file's block-style marker, which one key plainly owns, still works.
    assert index["flowsvc_cpu_lim"].adjustable is Adjustability.ADJUSTABLE

    ambiguous = [w for w in bir.warnings if "ambiguous" in w]
    assert len(ambiguous) == 1, "one warning for the line, not one per key"
    assert "cpu, memory" in ambiguous[0]


def test_input_that_is_not_kubernetes_at_all_warns():
    """An empty branch and a branch pointed at the wrong tree must not look alike.

    Both extract to no variables, and downstream that reads as "this branch
    changes nothing", so the difference has to come out in the warnings.
    """
    bir = kubernetes.extract(fixture("notk8s"), branch="DevN")

    assert bir.variables == []
    assert any("list.yaml" in w and "sequence" in w for w in bir.warnings)
    assert any("scalar.yaml" in w and "string" in w for w in bir.warnings)


def test_hostile_input_warns_rather_than_raising(tmp_path):
    """extract() has no failure mode that reaches the caller as an exception."""
    hostile = {
        "top_level_list.yaml": "- 1\n- 2\n",
        "bare_scalar.yaml": "17\n",
        "duplicate_keys.yaml": "kind: Deployment\nkind: Deployment\n",
        "binary.yaml": "\x00\x01\x02 not text at all\n",
        "truncated.yaml": "kind: Deployment\nmetadata:\n  name: t\nspec:\n  replicas: [1,\n",
        "empty.yaml": "",
        "comments_only.yaml": "# nothing here\n",
        "not_terraform.tf": 'resource "kubernetes_deployment" "x" {\n  spec {}\n}\n',
    }
    for name, text in hostile.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    for name in hostile:
        bir = kubernetes.extract(str(tmp_path / name), branch="DevH")
        assert bir.branch == "DevH"

    bir = kubernetes.extract(str(tmp_path), branch="DevH")
    assert isinstance(bir.warnings, list)
    # Directory walk sees the YAML files; the Terraform file is not one.
    assert kubernetes.extract(str(tmp_path / "not_terraform.tf"), "DevH").warnings


# ---------------------------------------------------------------------------
# Multi-container disambiguation
# ---------------------------------------------------------------------------
def test_multi_container_pods_qualify_only_the_secondary_containers():
    bir = kubernetes.extract(fixture("multicontainer"), branch="DevM")
    got = values(bir)

    # Replicas are pod-level, so they keep the bare workload name.
    assert got["frontend_replicas"] == 4.0
    # The workload container keeps the bare name, which is what Helm, Terraform
    # and Pulumi all call it, and what a branch without the sidecar calls it.
    assert got["frontend_cpu_req"] == 100.0
    # The injected sidecar is qualified, so it cannot collide with the
    # application container and look like a conflict. The separator is the
    # doubled underscore from ir.service_key, shared by every extractor.
    assert got["frontend__istio_proxy_cpu_req"] == 50.0
    assert "frontend__server_cpu_req" not in got


def test_the_container_qualifier_cannot_alias_another_workload():
    """`frontend` + container `istio-proxy` is not the workload `frontend-istio-proxy`.

    `canonical_name` folds `-` to `_`, so a single-underscore join made those
    two collapse onto one variable. Inside a branch that silently dropped one
    of the two values; across branches it manufactured a conflict between
    workloads that share nothing.
    """
    bir = kubernetes.extract(fixture("collision"), branch="DevC")
    got = values(bir)

    assert got["frontend_cpu_req"] == 100.0             # Deployment/frontend, app container
    assert got["frontend__istio_proxy_cpu_req"] == 50.0  # its sidecar
    assert got["frontend_server_cpu_req"] == 700.0      # Deployment/frontend-server
    assert not any("duplicate definition" in w for w in bir.warnings)


def test_adding_a_container_does_not_rename_the_existing_ones():
    """The key of a container is its own name, never its index or its sibling
    count, so gaining a neighbour renames nothing."""
    two = values(kubernetes.extract(fixture("multicontainer"), branch="DevM"))
    other = values(kubernetes.extract(fixture("collision"), branch="DevC"))

    assert two["frontend_cpu_req"] == other["frontend_cpu_req"]
    assert two["frontend__istio_proxy_cpu_req"] == other["frontend__istio_proxy_cpu_req"]


def test_sidecar_injection_does_not_rename_the_workloads_knobs():
    """The property the whole naming rule exists to protect.

    A branch that gains an Istio sidecar must still share every pre-existing
    variable name with a branch that has not been injected yet. If it did not,
    the solver would relate none of their assignments and the merge would be
    reported clean -- silent non-detection, which is strictly worse than a
    false positive and is the one failure this front-end exists to prevent.

    So the qualification rule is a function of the container, not of how many
    containers the pod happens to declare: the workload container keeps the
    bare name and only the sidecar is qualified.
    """
    plain = kubernetes.extract(fixture("sidecar_none"), branch="DevA")
    injected = kubernetes.extract(fixture("sidecar_added"), branch="DevB")

    # Pod-level knobs are unaffected either way.
    assert "cartservice_replicas" in values(plain)
    assert "cartservice_replicas" in values(injected)

    # Every name the un-injected branch uses still exists after injection, which
    # is what lets the solver compare the two branches at all. The fixtures give
    # the knob different values (200m against 800m) precisely so that a merge of
    # these two branches has something to find.
    assert set(values(plain)) <= set(values(injected)), (
        "injecting a sidecar renamed a pre-existing knob, so the two branches "
        "would no longer be compared")
    assert "cartservice_cpu_req" in values(plain)
    assert "cartservice_cpu_req" in values(injected)
    assert values(plain)["cartservice_cpu_req"] != \
        values(injected)["cartservice_cpu_req"]

    # The sidecar is present, under its own qualified name.
    assert "cartservice__istio_proxy_cpu_req" in values(injected)

    # And none of this needed a warning, because nothing was lost.
    assert plain.warnings == []
    assert injected.warnings == []


