"""
Tests for the Pulumi extractor.
===============================

The properties that matter here, in order of how badly a regression would hurt
the results in the paper:

  1. naming stability: two branches that edit the same workload must produce
     identical variable names, or the solver compares nothing;
  2. unknown-value safety: a preview sentinel must never reach the solver as a
     number;
  3. total robustness: a truncated, partial or non-Pulumi capture warns and
     yields whatever it could, and never raises.

Author: Sourav Das
"""

from __future__ import annotations

import json
import math
import os

import pytest

from merlin.iac_frontend import ir, kubernetes, pulumi
from merlin.smt_conflict_detector import Adjustability, SMTConflictDetector

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "pulumi")

SENTINEL = "04da6b54-80e4-46f7-96ec-b56ff0331ba9"

EVENTS_A = os.path.join(FIXTURES, "devA_events.jsonl")       # shape (a)
EVENTS_A_ARRAY = os.path.join(FIXTURES, "devA_events_array.json")  # (a), rewrapped
STEPS_B = os.path.join(FIXTURES, "devB_steps.json")          # shape (b)
UNKNOWNS = os.path.join(FIXTURES, "unknown_events.jsonl")    # shape (a)
MALFORMED = os.path.join(FIXTURES, "malformed_events.jsonl")
SIDECAR = os.path.join(FIXTURES, "sidecar_steps.json")
BAD_STEPS = os.path.join(FIXTURES, "bad_steps.json")
NOT_PULUMI = os.path.join(FIXTURES, "not_pulumi.txt")
EMPTY = os.path.join(FIXTURES, "empty.json")


def values(bir) -> dict[str, float]:
    return {v.name: v.value for v in bir.variables}


# ---------------------------------------------------------------------------
# Capture builders
#
# Several properties below only mean something if the two captures being
# compared differ in exactly one incidental way, so they are generated from a
# single builder rather than kept as two hand-edited fixture files that could
# drift apart in a second, invisible respect.
# ---------------------------------------------------------------------------
def container(name: str, cpu_lim: str, cpu_req: str = "100m") -> dict:
    return {
        "name": name,
        "image": f"example.invalid/{name}:v1",
        "resources": {"requests": {"cpu": cpu_req}, "limits": {"cpu": cpu_lim}},
    }


def steps_capture(containers: list, *, meta_name: str = "cartservice",
                  logical: str = "cart", replicas: int = 3,
                  type_token: str = "kubernetes:apps/v1:Deployment") -> dict:
    """A shape (b) `pulumi preview --json` document for one Deployment."""
    urn = f"urn:pulumi:dev::shop::{type_token}::{logical}"
    metadata = {"name": meta_name} if meta_name is not None else {}
    return {
        "config": {},
        "steps": [{
            "op": "create",
            "urn": urn,
            "newState": {
                "urn": urn,
                "type": type_token,
                "inputs": {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": metadata,
                    "spec": {
                        "replicas": replicas,
                        "template": {"spec": {"containers": containers}},
                    },
                },
            },
        }],
    }


def write_json(tmp_path, filename: str, doc) -> str:
    path = tmp_path / filename
    path.write_text(json.dumps(doc))
    return str(path)


# ---------------------------------------------------------------------------
# Happy path, both output shapes
# ---------------------------------------------------------------------------
def test_shape_a_engine_event_stream():
    bir = pulumi.extract(EVENTS_A, branch="DevA")

    assert bir.source == "pulumi"
    assert bir.branch == "DevA"
    assert bir.warnings == []
    assert values(bir) == {
        "cartservice_replicas": 3.0,
        "cartservice_cpu_req": 200.0,
        "cartservice_cpu_lim": 500.0,
        "cartservice_mem_req": 128 * 1024 ** 2,
        "cartservice_mem_lim": 256 * 1024 ** 2,
        "redis_cart_replicas": 1.0,
        "redis_cart_cpu_req": 500.0,
        "redis_cart_mem_lim": 1024 ** 3,
    }


def test_shape_b_steps_object():
    bir = pulumi.extract(STEPS_B, branch="DevB")

    assert bir.source == "pulumi"
    assert bir.warnings == []
    assert values(bir) == {
        "cartservice_replicas": 5.0,
        "cartservice_cpu_req": 250.0,
        "cartservice_cpu_lim": 1000.0,
        "cartservice_mem_req": 0.512,
        "cartservice_mem_lim": 1024 ** 3,
        "redis_cart_replicas": 2.0,
        "redis_cart_cpu_lim": 300.0,
        "redis_cart_mem_lim": 1024 ** 3,
    }


def test_event_stream_rewrapped_as_a_json_array():
    """CI jobs often capture the stream into a JSON array; same result expected."""
    stream = pulumi.extract(EVENTS_A, branch="DevA")
    array = pulumi.extract(EVENTS_A_ARRAY, branch="DevA")
    assert values(array) == values(stream)
    assert array.warnings == []


def test_non_workload_resources_are_ignored_silently():
    """Stacks and providers appear in every preview; they are not knobs."""
    bir = pulumi.extract(EVENTS_A, branch="DevA")
    assert not any("providers" in v.name or "Stack" in v.name for v in bir.variables)
    assert bir.warnings == []


def test_delete_steps_contribute_nothing():
    """devB deletes legacy-cart (replicas 9); a removed resource is not a knob."""
    bir = pulumi.extract(STEPS_B, branch="DevB")
    assert "legacy_cart_replicas" not in values(bir)


def test_units_and_raw_are_populated_from_knobs():
    bir = pulumi.extract(EVENTS_A, branch="DevA")
    index = bir.var_index()

    assert index["cartservice_cpu_req"].unit == "millicores"
    assert index["cartservice_cpu_req"].raw == "200m"
    assert index["cartservice_mem_lim"].unit == "bytes"
    assert index["cartservice_mem_lim"].raw == "256Mi"
    assert index["cartservice_replicas"].unit == "count"
    assert index["cartservice_replicas"].raw == "3"
    for var in bir.variables:
        assert var.unit == ir.KNOBS[_knob_of(var.name)]


def _knob_of(name: str) -> str:
    for knob in ir.KNOBS:
        if name.endswith("_" + knob):
            return knob
    raise AssertionError(f"{name} does not end in a known knob")


# ---------------------------------------------------------------------------
# Naming stability: the property the whole front-end rests on
# ---------------------------------------------------------------------------
def test_same_service_across_branches_yields_identical_names():
    """Different capture shape, different Pulumi logical name, different kind.

    devA calls its resource 'cart' and devB calls it 'cart-deployment'; devA's
    redis is a Deployment and devB's is a StatefulSet. Only metadata.name is
    common, and that is what the knob names must key on.
    """
    a = pulumi.extract(EVENTS_A, branch="DevA")
    b = pulumi.extract(STEPS_B, branch="DevB")

    shared = set(values(a)) & set(values(b))
    assert shared == {
        "cartservice_replicas", "cartservice_cpu_req", "cartservice_cpu_lim",
        "cartservice_mem_req", "cartservice_mem_lim",
        "redis_cart_replicas", "redis_cart_mem_lim",
    }
    # and they genuinely disagree, which is the point of naming them alike
    assert values(a)["cartservice_replicas"] != values(b)["cartservice_replicas"]


def test_names_match_canonical_name_exactly():
    bir = pulumi.extract(EVENTS_A, branch="DevA")
    assert bir.var_index()["redis_cart_cpu_req"].name == \
        ir.canonical_name("redis-cart", "cpu_req")


def test_extracted_ir_reaches_the_solver_and_conflicts():
    """End to end: two Pulumi branches disagreeing on replicas must be UNSAT."""
    a = pulumi.extract(EVENTS_A, branch="DevA")
    b = pulumi.extract(STEPS_B, branch="DevB")
    branches, conds, sps, prov = ir.lower([a, b])

    result = SMTConflictDetector().detect_and_resolve(branches, conds, sps)

    assert result.is_conflict
    assert "cartservice_replicas" in result.conflicting_variables
    # provenance survives the round trip, so a core can be cited
    assert prov["cartservice_replicas"].branch == "DevA"
    assert "Deployment::cart" in prov["cartservice_replicas"].resource


# ---------------------------------------------------------------------------
# Unit conversion edge cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name, expected", [
    ("cartservice_cpu_req", 250.0),        # "0.25" cores  -> millicores
    ("cartservice_cpu_lim", 1000.0),       # "1" core      -> millicores
    ("cartservice_mem_lim", 1024 ** 3),    # "1Gi"         -> bytes
])
def test_quantity_conversions(name, expected):
    assert values(pulumi.extract(STEPS_B, branch="DevB"))[name] == expected


def test_bare_m_on_memory_stays_millibytes():
    """Kubernetes reads '512m' memory as 0.512 bytes, which is defect K1.

    The extractor must reproduce that, not silently read it as 512Mi, or the
    detector could never flag the mistake a developer actually made.
    """
    bir = pulumi.extract(STEPS_B, branch="DevB")
    assert values(bir)["cartservice_mem_req"] == pytest.approx(0.512)
    assert bir.var_index()["cartservice_mem_req"].raw == "512m"


def test_fractional_cores_from_shape_a():
    assert values(pulumi.extract(EVENTS_A, branch="DevA"))["redis_cart_cpu_req"] == 500.0


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------
def test_provenance_fields():
    bir = pulumi.extract(EVENTS_A, branch="DevA")
    p = bir.var_index()["cartservice_cpu_lim"].provenance

    assert p.file == EVENTS_A
    assert p.branch == "DevA"
    assert p.resource == "urn:pulumi:devA::shop::kubernetes:apps/v1:Deployment::cart"
    assert p.path == "spec.template.spec.containers[0].resources.limits.cpu"


def test_provenance_line_is_zero_by_design():
    """A resolved graph has no source line; a line here would be a wrong cite."""
    for path, branch in ((EVENTS_A, "DevA"), (STEPS_B, "DevB")):
        bir = pulumi.extract(path, branch=branch)
        assert bir.variables
        assert all(v.provenance.line == 0 for v in bir.variables)
        # render() must degrade to the file alone rather than print ':0'
        assert ":0" not in bir.variables[0].provenance.render()


def test_provenance_paths_are_manifest_shaped():
    bir = pulumi.extract(STEPS_B, branch="DevB")
    paths = {v.provenance.path for v in bir.variables}
    assert "spec.replicas" in paths
    assert "spec.template.spec.containers[0].resources.requests.memory" in paths


# ---------------------------------------------------------------------------
# Unknown preview values
# ---------------------------------------------------------------------------
def test_unknown_sentinel_is_skipped_never_parsed():
    bir = pulumi.extract(UNKNOWNS, branch="DevC")
    got = values(bir)

    # every property that was unknown is simply absent
    assert "paymentservice_replicas" not in got
    assert "paymentservice_cpu_lim" not in got
    assert "paymentservice_cpu_req" not in got
    assert "paymentservice_mem_req" not in got
    assert "emailservice_replicas" not in got

    # nothing fabricated: no NaN, no sentinel text anywhere in the IR
    for var in bir.variables:
        assert math.isfinite(var.value)
        assert SENTINEL not in var.raw
        assert "output<" not in var.raw


def test_unknowns_warn_and_name_the_property():
    bir = pulumi.extract(UNKNOWNS, branch="DevC")
    joined = "\n".join(bir.warnings)

    assert "spec.replicas" in joined
    assert "spec.template.spec.containers[0].resources.requests" in joined
    assert "spec.template.spec.containers[0].resources.limits.cpu" in joined
    assert all("unknown preview value" in w or "metadata.name" in w
               for w in bir.warnings if "Deployment::payment" in w)


@pytest.mark.parametrize("literal, knob_path", [
    ('"replicas": NaN', "spec.replicas"),
    ('"replicas": Infinity', "spec.replicas"),
    ('"replicas": 1e400', "spec.replicas"),
])
def test_non_finite_quantities_never_reach_the_solver(tmp_path, literal, knob_path):
    """NaN and Infinity are as fabricated as the unknown sentinel, and worse in
    one respect: Z3 rejects the numeral, so a single one fails the whole run
    with an opaque 'parser error' instead of one missing knob.

    json.loads accepts the non-standard NaN/Infinity literals, and any quantity
    past the float range overflows to inf, so both are reachable from a capture.
    """
    path = tmp_path / "nonfinite.json"
    path.write_text(
        '{"steps":[{"newState":{"urn":"urn:pulumi:dev::shop::k::cart",'
        '"type":"kubernetes:apps/v1:Deployment","inputs":{"metadata":'
        '{"name":"cartservice"},"spec":{' + literal + '}}}}]}')

    bir = pulumi.extract(str(path), branch="DevX")

    assert values(bir) == {}
    assert all(math.isfinite(v.value) for v in bir.variables)
    assert any("not a finite quantity" in w and knob_path in w for w in bir.warnings)


def test_overflowing_string_quantity_is_dropped(tmp_path):
    doc = steps_capture([container("server", cpu_lim="1e999")])
    bir = pulumi.extract(write_json(tmp_path, "huge.json", doc), branch="DevX")

    assert not any(v.name.endswith("cpu_lim") for v in bir.variables)
    assert any("not a finite quantity" in w for w in bir.warnings)


def test_broken_container_list_is_reported(tmp_path):
    """A pod spec whose containers key is not a list is a damaged capture, not
    a workload with nothing to tune."""
    doc = steps_capture([])
    doc["steps"][0]["newState"]["inputs"]["spec"]["template"]["spec"]["containers"] = "nope"
    bir = pulumi.extract(write_json(tmp_path, "broken.json", doc), branch="DevX")

    assert values(bir) == {"cartservice_replicas": 3.0}
    assert any("containers is str, expected a list" in w for w in bir.warnings)


def test_known_siblings_of_an_unknown_are_still_extracted():
    """A single unknown must cost one property, not the whole resource."""
    got = values(pulumi.extract(UNKNOWNS, branch="DevC"))
    assert got["paymentservice_mem_lim"] == 512 * 1024 ** 2


def test_unknown_metadata_name_falls_back_to_urn_name():
    got = values(pulumi.extract(UNKNOWNS, branch="DevC"))
    assert got["checkoutservice_replicas"] == 4.0
    assert got["checkoutservice_cpu_req"] == 150.0


# ---------------------------------------------------------------------------
# The URN fallback
# ---------------------------------------------------------------------------
def test_absent_metadata_name_warns_about_the_urn_fallback(tmp_path):
    """Letting Pulumi auto-name the object is the idiomatic style, so this path
    is common. It keys knobs on the Pulumi *logical* name, which two branches
    may spell differently for one workload, and it used to be silent."""
    doc = steps_capture([container("server", cpu_lim="500m")],
                        meta_name=None, logical="cart")
    bir = pulumi.extract(write_json(tmp_path, "auto.json", doc), branch="DevA")

    assert values(bir)["cart_replicas"] == 3.0
    urn_warnings = [w for w in bir.warnings if "metadata.name" in w]
    assert len(urn_warnings) == 1
    assert "urn:pulumi:dev::shop::kubernetes:apps/v1:Deployment::cart" in urn_warnings[0]
    assert "'cart'" in urn_warnings[0]


def test_two_logical_names_for_one_workload_both_warn(tmp_path):
    """The divergence the warning exists to expose: same workload, two names."""
    a = pulumi.extract(write_json(tmp_path, "a.json", steps_capture(
        [container("server", cpu_lim="500m")], meta_name=None, logical="cart")),
        branch="DevA")
    b = pulumi.extract(write_json(tmp_path, "b.json", steps_capture(
        [container("server", cpu_lim="500m")], meta_name=None,
        logical="cart-deployment")), branch="DevB")

    assert set(values(a)).isdisjoint(set(values(b)))    # the actual hazard
    assert all(any("no usable metadata.name" in w for w in bir.warnings)
               for bir in (a, b))


# ---------------------------------------------------------------------------
# Provider guard
# ---------------------------------------------------------------------------
def test_non_kubernetes_provider_with_a_workload_kind_is_ignored(tmp_path):
    """`nomad:index/job:Job` ends in `Job`, which IS a Kubernetes workload kind.

    Without the `parts[0] != "kubernetes"` guard in `_kind_of` a Nomad, Docker
    or Consul resource would be read as a pod spec and would contribute knobs
    to a Kubernetes service name.
    """
    doc = steps_capture([container("batch", cpu_lim="500m")],
                        meta_name="batchsvc", logical="batch",
                        type_token="nomad:index/job:Job")
    bir = pulumi.extract(write_json(tmp_path, "nomad.json", doc), branch="DevA")

    assert bir.variables == []
    assert bir.warnings == []           # non-workloads are ignored, not reported


def test_unknown_subtree_warns_once():
    """emailservice's whole spec is unknown; one warning, not one per knob."""
    bir = pulumi.extract(UNKNOWNS, branch="DevC")
    email = [w for w in bir.warnings if "Deployment::email" in w]
    assert len(email) == 1
    assert email[0].endswith("(computed from another resource's output)")


# ---------------------------------------------------------------------------
# Malformed and partial input: warn, never raise
# ---------------------------------------------------------------------------
def test_malformed_stream_warns_and_keeps_going():
    bir = pulumi.extract(MALFORMED, branch="DevD")

    # the good record before the damage still lands
    assert values(bir) == {"adservice_replicas": 2.0, "adservice_cpu_req": 100.0}

    joined = "\n".join(bir.warnings)
    assert f"{MALFORMED}:2:" in joined      # truncated JSON, 1-indexed line
    assert f"{MALFORMED}:3:" in joined      # not JSON at all
    assert "'many' is not a parsable quantity" in joined
    assert "boolean True" in joined
    assert "has no inputs object" in joined


def test_partial_resources_are_not_errors():
    """A Deployment with no spec contributes nothing and warns about nothing."""
    bir = pulumi.extract(MALFORMED, branch="DevD")
    assert not any("frontend" in w for w in bir.warnings)
    assert "frontend_replicas" not in values(bir)


def test_duplicate_knob_in_one_branch_keeps_the_first():
    """Two resources mapping to one knob would make a branch self-contradictory."""
    bir = pulumi.extract(MALFORMED, branch="DevD")
    assert values(bir)["adservice_replicas"] == 2.0
    assert any("duplicate definition of 'adservice_replicas'" in w for w in bir.warnings)


@pytest.mark.parametrize("path, expect_in_warning", [
    (BAD_STEPS, "'steps' is str"),
    (NOT_PULUMI, "no parsable JSON Lines records"),
    (EMPTY, "empty pulumi preview output"),
])
def test_unusable_captures_warn_rather_than_raise(path, expect_in_warning):
    bir = pulumi.extract(path, branch="DevX")
    assert bir.variables == []
    assert bir.source == "pulumi"
    assert any(expect_in_warning in w for w in bir.warnings)


def test_missing_file_warns_rather_than_raises(tmp_path):
    missing = str(tmp_path / "never-captured.json")
    bir = pulumi.extract(missing, branch="DevX")
    assert bir.variables == []
    assert any("cannot read pulumi preview capture" in w for w in bir.warnings)


@pytest.mark.parametrize("name, payload", [
    ("package.json", {"name": "shop", "version": "1.0.0"}),
    ("empty-object.json", {}),
    ("empty-array.json", []),
    ("misspelled.json", {"Steps": []}),
    ("wrong-events.json", [{"preludeEvent": {}}, {"summaryEvent": {}}]),
])
def test_valid_json_that_is_not_a_preview_is_never_silent(tmp_path, name, payload):
    """A branch pointed at the wrong file used to produce an empty BranchIR with
    no warnings at all, so it contributed nothing and every conflict involving
    it was missed without a word. An empty branch has to announce itself."""
    bir = pulumi.extract(write_json(tmp_path, name, payload), branch="DevX")

    assert bir.variables == []
    assert any("does not look like a 'pulumi preview --json' capture" in w
               for w in bir.warnings), bir.warnings


def test_steps_without_any_newstate_is_disclosed(tmp_path):
    """A delete-only preview is legitimate, but indistinguishable from a
    mis-captured one unless it says so."""
    doc = {"steps": [{"op": "delete", "urn": "urn:pulumi:dev::shop::x::y",
                      "oldState": {"type": "kubernetes:apps/v1:Deployment",
                                   "inputs": {"metadata": {"name": "gone"},
                                              "spec": {"replicas": 9}}}}]}
    bir = pulumi.extract(write_json(tmp_path, "deletes.json", doc), branch="DevX")

    assert bir.variables == []
    assert any("no newState" in w for w in bir.warnings)


def test_binary_capture_warns_rather_than_raising(tmp_path):
    """A capture that is not UTF-8 at all must not abort a multi-branch run."""
    path = tmp_path / "garbage.json"
    path.write_bytes(b"\xff\xfe\x00\x01\x80\x81 not a preview at all")

    bir = pulumi.extract(str(path), branch="DevX")

    assert bir.variables == []
    assert any("not valid UTF-8" in w for w in bir.warnings)


def test_capture_truncated_inside_a_multibyte_character(tmp_path):
    """The realistic corruption: a preview killed part way through a UTF-8
    sequence. `open(..., encoding='utf-8')` raised UnicodeDecodeError here,
    which is a ValueError and so escaped the OSError handler entirely."""
    doc = steps_capture([container("café-tier", cpu_lim="500m")])
    payload = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    cut = payload.index("é".encode("utf-8")) + 1      # mid character
    path = tmp_path / "truncated.json"
    path.write_bytes(payload[:cut])

    bir = pulumi.extract(str(path), branch="DevX")          # must not raise

    assert bir.source == "pulumi"
    assert bir.variables == []
    assert any("not valid UTF-8" in w for w in bir.warnings)


def test_deeply_nested_capture_warns_rather_than_raising(tmp_path):
    """json.loads raises RecursionError, not a JSONDecodeError, on a capture
    nested thousands deep; extract() still owes the caller a BranchIR."""
    path = tmp_path / "nested.json"
    path.write_text("[" * 60000 + "]" * 60000)

    bir = pulumi.extract(str(path), branch="DevX")

    assert bir.variables == []
    assert bir.warnings


# ---------------------------------------------------------------------------
# Adjustability
# ---------------------------------------------------------------------------
def test_fixed_is_the_default():
    bir = pulumi.extract(EVENTS_A, branch="DevA")
    for var in bir.variables:
        if var.name.startswith("redis_cart"):
            assert var.adjustable is Adjustability.FIXED


def test_annotation_opts_a_resource_in():
    bir = pulumi.extract(EVENTS_A, branch="DevA")
    for var in bir.variables:
        if var.name.startswith("cartservice"):
            assert var.adjustable is Adjustability.ADJUSTABLE


def test_annotation_on_the_pod_template_also_counts():
    bir = pulumi.extract(SIDECAR, branch="DevE")
    assert all(v.adjustable is Adjustability.ADJUSTABLE for v in bir.variables)


def test_adjustability_survives_lowering():
    branches, _, _, _ = ir.lower([pulumi.extract(EVENTS_A, branch="DevA")])
    by_name = {c.name: c for c in branches["DevA"]}
    assert by_name["cartservice_replicas"].adjustable is Adjustability.ADJUSTABLE
    assert by_name["redis_cart_replicas"].adjustable is Adjustability.FIXED


# ---------------------------------------------------------------------------
# Multi-container pods
# ---------------------------------------------------------------------------
def test_only_secondary_containers_are_qualified():
    """The workload container keeps the un-suffixed name; only its sidecars are
    qualified.

    An earlier rule qualified *every* container as soon as a pod declared more
    than one. That made the name a function of the sibling count, so injecting
    a proxy renamed the application container's knobs and a branch carrying the
    sidecar shared no per-container names with a branch without it. Deriving
    the name from the container itself fixes that, and keeps this extractor in
    agreement with the Kubernetes one on the very same workload.
    """
    got = values(pulumi.extract(SIDECAR, branch="DevE"))

    side = ir.service_key("cartservice", "istio-proxy", is_primary=False)
    assert got["cartservice_cpu_lim"] == 300.0
    assert got[ir.canonical_name(side, "cpu_lim")] == 2000.0
    assert got["cartservice_mem_lim"] == 128 * 1024 ** 2

    # spec.replicas is pod-level, so it stays unqualified either way
    assert got["cartservice_replicas"] == 3.0


def test_sidecar_injection_preserves_the_workloads_names():
    """Adding a sidecar must not rename what was already there, otherwise the
    solver relates none of the two branches' assignments and the merge is
    reported clean."""
    injected = values(pulumi.extract(SIDECAR, branch="DevE"))
    assert "cartservice_cpu_lim" in injected
    assert "cartservice__istio_proxy_cpu_lim" in injected


def test_container_order_does_not_change_any_variable_name(tmp_path):
    """The naming-stability property, against the exact incidental factor this
    module got wrong.

    Two branches describe the same pod; the only difference is that Istio's
    sidecar was injected before rather than after the app container. Neither
    container is named after the service, which is the common shape. Under the
    old positional fallback branch A called the app container's limit
    `cartservice_cpu_lim` and branch B called the sidecar's limit that, so a
    real edit to the app container was compared against the proxy, and a pair
    of branches nobody had edited was reported as conflicting.
    """
    server = container("server", cpu_lim="500m")
    proxy = container("istio-proxy", cpu_lim="2000m")

    app_first = pulumi.extract(
        write_json(tmp_path, "a.json", steps_capture([server, proxy])), branch="DevA")
    side_first = pulumi.extract(
        write_json(tmp_path, "b.json", steps_capture([proxy, server])), branch="DevB")

    assert values(app_first) == values(side_first)

    key = ir.canonical_name(ir.service_key("cartservice", "server", 2), "cpu_lim")
    assert values(app_first)[key] == 500.0


def test_reordering_a_sidecar_never_hides_a_real_disagreement(tmp_path):
    """The failure that matters: silent non-detection.

    Branch B raises the app container's CPU limit and also happens to list the
    sidecar first. The solver must still see one variable with two values.
    """
    proxy = container("istio-proxy", cpu_lim="2000m")
    a = pulumi.extract(
        write_json(tmp_path, "a.json",
                   steps_capture([container("server", cpu_lim="500m"), proxy])),
        branch="DevA")
    b = pulumi.extract(
        write_json(tmp_path, "b.json",
                   steps_capture([proxy, container("server", cpu_lim="900m")])),
        branch="DevB")

    key = ir.canonical_name(ir.service_key("cartservice", "server", 2), "cpu_lim")
    assert key in values(a) and key in values(b)

    branches, conds, sps, _ = ir.lower([a, b])
    result = SMTConflictDetector().detect_and_resolve(branches, conds, sps)
    assert result.is_conflict
    assert key in result.conflicting_variables


def test_reordering_alone_does_not_manufacture_a_conflict(tmp_path):
    """The mirror image: two branches that changed nothing must be SAT."""
    server = container("server", cpu_lim="500m")
    proxy = container("istio-proxy", cpu_lim="2000m")
    a = pulumi.extract(
        write_json(tmp_path, "a.json", steps_capture([server, proxy])), branch="DevA")
    b = pulumi.extract(
        write_json(tmp_path, "b.json", steps_capture([proxy, server])), branch="DevB")

    branches, conds, sps, _ = ir.lower([a, b])
    assert not SMTConflictDetector().detect_and_resolve(branches, conds, sps).is_conflict


def test_multi_container_names_agree_with_the_kubernetes_extractor(tmp_path):
    """The cross-ecosystem contract in ir.canonical_name's header.

    The same workload written as a Kubernetes manifest and as a Pulumi preview
    must yield the same variable names, or a Pulumi branch and a manifest
    branch can never be merged. Both extractors go through ir.service_key;
    this test fails if either one reimplements the rule locally.
    """
    containers = [container("server", cpu_lim="500m", cpu_req="200m"),
                  container("istio-proxy", cpu_lim="2000m", cpu_req="50m")]
    pul = pulumi.extract(
        write_json(tmp_path, "preview.json", steps_capture(containers)), branch="DevA")

    manifest = tmp_path / "cart.yaml"
    manifest.write_text(
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n"
        "  name: cartservice\n"
        "spec:\n"
        "  replicas: 3\n"
        "  template:\n"
        "    spec:\n"
        "      containers:\n"
        + "".join(
            f"        - name: {c['name']}\n"
            f"          resources:\n"
            f"            requests:\n"
            f"              cpu: {c['resources']['requests']['cpu']}\n"
            f"            limits:\n"
            f"              cpu: {c['resources']['limits']['cpu']}\n"
            for c in containers)
    )
    k8s = kubernetes.extract(str(manifest), branch="DevA")

    assert set(values(k8s)) == set(values(pul))
    assert values(k8s) == values(pul)


def test_unnamed_container_falls_back_positionally_and_says_so(tmp_path):
    """An unnamed container is invalid Kubernetes, so the only key left is its
    position; that is order-dependent and therefore disclosed."""
    nameless = {"image": "example.invalid/x:v1",
                "resources": {"limits": {"cpu": "250m"}}}
    bir = pulumi.extract(
        write_json(tmp_path, "c.json",
                   steps_capture([container("server", cpu_lim="500m"), nameless])),
        branch="DevA")

    assert ir.canonical_name(ir.service_key("cartservice", "1", 2), "cpu_lim") \
        in values(bir)
    assert any("has no name" in w and "reordering" in w for w in bir.warnings)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------
def test_extract_from_cli_without_the_binary(tmp_path, monkeypatch):
    """An unavailable pulumi CLI is a warning, not a crashed multi-branch run."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    project = tmp_path / "project"
    project.mkdir()

    bir = pulumi.extract_from_cli(str(project), branch="DevF")

    assert bir.source == "pulumi"
    assert bir.branch == "DevF"
    assert bir.variables == []
    assert any("pulumi CLI not found" in w for w in bir.warnings)


def test_extract_from_cli_with_a_missing_project_dir(tmp_path):
    bir = pulumi.extract_from_cli(str(tmp_path / "no-such-project"), branch="DevF")
    assert bir.variables == []
    assert any("project directory does not exist" in w for w in bir.warnings)


def test_extract_from_cli_parses_a_fake_pulumi(tmp_path, monkeypatch):
    """A stub 'pulumi' on PATH proves the subprocess path reaches the parser.

    The stub prints the shape (a) fixture verbatim, so this exercises the real
    subprocess plumbing without requiring a Pulumi install or a cloud login.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "pulumi"
    stub.write_text(f'#!/bin/sh\ncat "{EVENTS_A}"\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    project = tmp_path / "project"
    project.mkdir()
    bir = pulumi.extract_from_cli(str(project), branch="DevF")

    assert values(bir)["cartservice_replicas"] == 3.0
    assert bir.warnings == []
    assert bir.variables[0].provenance.file.endswith("<pulumi preview --json>")
    assert bir.variables[0].provenance.line == 0


def test_extract_from_cli_survives_undecodable_output(tmp_path, monkeypatch):
    """`subprocess.run(text=True)` decodes strictly, so a provider that emits a
    stray byte used to raise UnicodeDecodeError out of extract_from_cli, which
    matches none of its handlers and aborted the whole multi-branch run."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "pulumi"
    stub.write_text('#!/bin/sh\nprintf \'{"steps":[]}\\377\'\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    project = tmp_path / "project"
    project.mkdir()

    bir = pulumi.extract_from_cli(str(project), branch="DevF")   # must not raise

    assert bir.source == "pulumi"
    assert bir.variables == []
    assert any("not valid UTF-8" in w for w in bir.warnings), bir.warnings


def test_extract_from_cli_reports_a_failed_preview(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "pulumi"
    stub.write_text('#!/bin/sh\necho "error: no stack selected" >&2\nexit 255\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    bir = pulumi.extract_from_cli(str(tmp_path), branch="DevF")

    assert bir.variables == []
    assert any("exited 255" in w for w in bir.warnings)
