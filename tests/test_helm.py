"""
Tests for the Helm values extractor.
====================================

The fixtures under `fixtures/helm/` are real chart directories on disk, not
monkeypatched parser output, so the overlay merge, the line numbers and the
FIXED/ADJUSTABLE rule are all exercised against actual YAML.

Author: Sourav Das
"""

from __future__ import annotations

import inspect
import os

import pytest

from merlin.smt_conflict_detector import Adjustability

from merlin.iac_frontend import helm, ir, kubernetes

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "helm")


def chart(name: str) -> str:
    return os.path.join(FIXTURES, name)


@pytest.fixture(scope="module")
def boutique():
    return helm.extract(chart("boutique-dev"), branch="DevA")


@pytest.fixture(scope="module")
def flat_cart():
    return helm.extract(chart("cartservice"), branch="DevB")


@pytest.fixture(scope="module")
def units():
    return helm.extract(chart("units"), branch="DevA")


@pytest.fixture(scope="module")
def malformed():
    return helm.extract(chart("malformed"), branch="DevC")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def test_extract_takes_only_path_and_branch():
    params = inspect.signature(helm.extract).parameters
    required = [
        n for n, p in params.items() if p.default is inspect.Parameter.empty
    ]
    assert required == ["path", "branch"]


def test_source_is_helm(boutique):
    assert boutique.source == "helm"
    assert boutique.branch == "DevA"
    assert boutique.conditionals == []  # templates are not rendered, see module docstring


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------
def test_nested_chart_emits_expected_variable_set(boutique):
    assert set(boutique.var_index()) == {
        "cartservice_replicas",
        "cartservice_cpu_req",
        "cartservice_mem_req",
        "cartservice_cpu_lim",
        "cartservice_mem_lim",
        "redis_cart_replicas",
        "redis_cart_max_clients",
        "redis_cart_conn_per_pod",
        "redis_cart_cpu_lim",
        "redis_cart_mem_lim",
        "frontend_replicas",
    }
    assert boutique.warnings == []


def test_non_knob_keys_are_ignored(boutique):
    # image.tag and service.port are in values.yaml but are not knobs. Assert
    # the chart produced something first, so this cannot pass vacuously against
    # an extractor that returned nothing at all.
    assert len(boutique.variables) >= 10
    assert not any("tag" in n or "port" in n for n in boutique.var_index())


def test_raw_and_unit_are_populated(boutique):
    v = boutique.var_index()["cartservice_mem_lim"]
    assert v.raw == "128Mi"
    assert v.unit == ir.KNOBS["mem_lim"]
    assert v.unit == "bytes"


def test_flat_chart_takes_service_name_from_chart_yaml(flat_cart):
    idx = flat_cart.var_index()
    assert idx["cartservice_replicas"].value == 4.0
    # The key path carries no service segment, Chart.yaml's name supplied it.
    assert idx["cartservice_cpu_lim"].provenance.path == "resources.limits.cpu"


# ---------------------------------------------------------------------------
# Overlay composition and the adjustability rule
# ---------------------------------------------------------------------------
def test_overlay_overrides_default_and_wins(boutique):
    # values.yaml says 2, values-prod.yaml says 4, values-region-eu.yaml says 5.
    # Filename order puts region-eu last.
    v = boutique.var_index()["cartservice_replicas"]
    assert v.value == 5.0
    assert os.path.basename(v.provenance.file) == "values-region-eu.yaml"
    assert v.provenance.line == 3


def test_key_touched_by_an_overlay_is_fixed(boutique):
    idx = boutique.var_index()
    assert idx["cartservice_replicas"].adjustable is Adjustability.FIXED
    assert idx["cartservice_cpu_lim"].adjustable is Adjustability.FIXED


def test_chart_defaults_are_fixed_not_adjustable(boutique):
    # Being a chart default is not a positive adjustability signal. FIXED is
    # the front-end-wide invariant: MERLIN must never move a value nobody
    # opted in. The winning file is still recorded, it just does not decide
    # rewritability.
    idx = boutique.var_index()
    for name in ("cartservice_cpu_req", "cartservice_mem_lim", "frontend_replicas"):
        assert idx[name].adjustable is Adjustability.FIXED, name
        assert os.path.basename(idx[name].provenance.file) == "values.yaml"


def test_every_knob_of_a_chart_without_markers_is_fixed(boutique, flat_cart, units):
    for b in (boutique, flat_cart, units):
        assert all(v.adjustable is Adjustability.FIXED for v in b.variables)


def test_inline_marker_is_the_only_way_to_get_adjustable():
    b = helm.extract(chart("opt-in"), branch="DevF")
    idx = b.var_index()
    marked = {"shippingservice_replicas", "shippingservice_cpu_lim"}
    for name, v in idx.items():
        expected = Adjustability.ADJUSTABLE if name in marked else Adjustability.FIXED
        assert v.adjustable is expected, name
    assert marked <= set(idx)


def test_adjustability_does_not_depend_on_branch_order():
    # ir.lower() merges by name and the detector reads var_objs[0], so if Helm
    # defaulted to ADJUSTABLE while Kubernetes defaulted to FIXED, whether a
    # released value could be rewritten would depend on argument order alone.
    h = helm.extract(os.path.join(chart("cross-ecosystem"), "chart"), branch="DevH")
    k = kubernetes.extract(os.path.join(chart("cross-ecosystem"), "manifests"),
                           branch="DevK")
    shared = set(h.var_index()) & set(k.var_index())
    assert "cartservice_replicas" in shared

    for order in ([h, k], [k, h]):
        branches, _, _, _ = ir.lower(order)
        first = [v for b in branches.values() for v in b
                 if v.name == "cartservice_replicas"][0]
        assert first.adjustable is Adjustability.FIXED


def test_winning_provenance_names_the_overlay_not_the_default(boutique):
    v = boutique.var_index()["cartservice_cpu_lim"]
    assert v.value == 1500.0  # not the 500m default
    assert os.path.basename(v.provenance.file) == "values-prod.yaml"
    assert v.provenance.line == 6
    assert v.provenance.path == "cartservice.resources.limits.cpu"


def test_camelcase_overlay_overrides_lowercase_default(boutique):
    # values.yaml spells it maxclients, values-prod.yaml spells it maxClients.
    # Both fold to the same canonical knob, so the overlay must win outright
    # rather than producing a second variable.
    v = boutique.var_index()["redis_cart_max_clients"]
    assert v.value == 4000.0
    assert v.adjustable is Adjustability.FIXED
    assert os.path.basename(v.provenance.file) == "values-prod.yaml"
    assert len([x for x in boutique.variables if x.name == "redis_cart_max_clients"]) == 1


def test_chart_without_values_yaml_is_all_fixed():
    b = helm.extract(chart("overlay-only"), branch="DevD")
    assert {v.name for v in b.variables} == {"adservice_replicas", "adservice_mem_lim"}
    assert all(v.adjustable is Adjustability.FIXED for v in b.variables)
    assert any("no values.yaml" in w for w in b.warnings)


# ---------------------------------------------------------------------------
# Unit conversion
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name, expected",
    [
        ("svc_milli_cpu_req", 250.0),          # 250m
        ("svc_milli_cpu_lim", 2000.0),         # bare 2 cores
        ("svc_frac_cpu_req", 500.0),           # 0.5 cores as a YAML float
        ("svc_frac_cpu_lim", 1500.0),          # quoted "1500m"
        ("svc_milli_mem_lim", 1073741824.0),   # 1Gi
        ("svc_frac_mem_lim", 1000000000.0),    # 1000M, decimal not binary
        ("svc_frac_mem_req", 100000.0),        # unsuffixed bytes
        ("svc_frac_max_connections", 512.0),   # plain count
    ],
)
def test_unit_conversion(units, name, expected):
    assert units.var_index()[name].value == expected


def test_bare_m_on_memory_stays_millibytes(units):
    # Kubernetes reads 512m as 0.512 bytes, which is defect K1. The extractor
    # must reproduce that, not silently read it as mebibytes.
    v = units.var_index()["svc_milli_mem_req"]
    assert v.value == 0.512
    assert v.raw == "512m"


def test_cpu_and_memory_disagree_on_the_same_suffix(units):
    idx = units.var_index()
    assert idx["svc_milli_cpu_req"].value == 250.0        # 250m cpu is millicores
    assert idx["svc_milli_mem_req"].value == 0.512        # 512m memory is millibytes


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name, filename, line, path",
    [
        ("cartservice_cpu_req", "values.yaml", 6, "cartservice.resources.requests.cpu"),
        ("cartservice_mem_req", "values.yaml", 7, "cartservice.resources.requests.memory"),
        ("cartservice_mem_lim", "values.yaml", 10, "cartservice.resources.limits.memory"),
        ("redis_cart_replicas", "values.yaml", 13, "redis-cart.replicaCount"),
        ("redis_cart_conn_per_pod", "values.yaml", 15, "redis-cart.connectionsPerPod"),
        ("redis_cart_mem_lim", "values.yaml", 19, "redis-cart.resources.limits.memory"),
        ("frontend_replicas", "values.yaml", 22, "frontend.replicaCount"),
        ("cartservice_replicas", "values-region-eu.yaml", 3, "cartservice.replicaCount"),
        ("redis_cart_max_clients", "values-prod.yaml", 9, "redis-cart.maxClients"),
    ],
)
def test_provenance_line_numbers(boutique, name, filename, line, path):
    p = boutique.var_index()[name].provenance
    assert os.path.basename(p.file) == filename
    assert p.line == line
    assert p.path == path
    assert p.branch == "DevA"


@pytest.mark.parametrize("name", ["boutique-dev", "anchored", "component", "units"])
def test_provenance_lines_point_at_the_real_key(name):
    # Read the cited line back off disk and confirm the key really is declared
    # there. `f"{leaf}:"` rather than a bare substring, so a line that merely
    # mentions the word cannot pass.
    b = helm.extract(chart(name), branch="DevA")
    assert b.variables
    for v in b.variables:
        assert v.provenance.line > 0, f"{v.name} has no line"
        with open(v.provenance.file, encoding="utf-8") as fh:
            text = fh.read().splitlines()[v.provenance.line - 1]
        leaf = v.provenance.path.rsplit(".", 1)[-1]
        assert f"{leaf}:" in text, (
            f"{v.name} cites {v.provenance.render()} but line reads {text!r}")


def test_provenance_resource_identifies_chart_and_service(boutique):
    assert boutique.var_index()["cartservice_cpu_req"].provenance.resource == (
        "boutique-dev/cartservice"
    )


# ---------------------------------------------------------------------------
# Malformed and partial input must warn, never raise
# ---------------------------------------------------------------------------
def test_broken_overlay_does_not_stop_later_overlays(malformed):
    v = malformed.var_index()["paymentservice_replicas"]
    assert v.value == 4.0  # from values-b-good.yaml, applied after the broken one
    assert os.path.basename(v.provenance.file) == "values-b-good.yaml"
    assert any("values-a-broken.yaml" in w and "unparseable" in w for w in malformed.warnings)


def test_non_numeric_quantity_warns_and_is_dropped(malformed):
    idx = malformed.var_index()
    assert "paymentservice_mem_lim" not in idx    # "not-a-quantity"
    assert "paymentservice_max_clients" not in idx  # an unrendered Go template
    assert any("not-a-quantity" in w for w in malformed.warnings)
    assert any("maxClients" in w and "numeric" in w for w in malformed.warnings)


def test_empty_value_warns_and_is_dropped(malformed):
    assert "paymentservice_cpu_req" not in malformed.var_index()
    assert any("is empty" in w for w in malformed.warnings)


def test_overlay_null_deletes_the_key_but_keeps_the_last_known_value():
    # Helm reads `cpu: null` as a deletion. The effective value then comes from
    # a template default we do not render, so the extractor keeps the last known
    # value and warns rather than dropping the knob.
    b = helm.extract(chart("nulled"), branch="DevE")
    v = b.var_index()["checkoutservice_cpu_lim"]
    assert v.value == 400.0
    assert v.adjustable is Adjustability.FIXED
    assert os.path.basename(v.provenance.file) == "values.yaml"
    assert any("deletes the key" in w for w in b.warnings)
    assert b.var_index()["checkoutservice_replicas"].value == 2.0


def test_good_keys_survive_alongside_bad_ones(malformed):
    v = malformed.var_index()["paymentservice_cpu_lim"]
    assert v.value == 300.0
    assert v.adjustable is Adjustability.FIXED


def test_missing_directory_warns(tmp_path):
    b = helm.extract(str(tmp_path / "does-not-exist"), branch="DevX")
    assert b.variables == []
    assert any("not a chart directory" in w for w in b.warnings)


def test_chart_with_no_values_files_warns():
    b = helm.extract(chart("empty-chart"), branch="DevX")
    assert b.variables == []
    assert any("no values.yaml or values-*.yaml" in w for w in b.warnings)


def test_directory_without_chart_yaml_warns(tmp_path):
    d = tmp_path / "loose-values"
    d.mkdir()
    (d / "values.yaml").write_text("replicaCount: 2\n", encoding="utf-8")
    b = helm.extract(str(d), branch="DevX")
    assert b.var_index()["loose_values_replicas"].value == 2.0
    assert any("no Chart.yaml" in w for w in b.warnings)


def test_scalar_document_warns_rather_than_raising(tmp_path):
    d = tmp_path / "scalar-chart"
    d.mkdir()
    (d / "Chart.yaml").write_text("name: scalar-chart\n", encoding="utf-8")
    (d / "values.yaml").write_text("just-a-string\n", encoding="utf-8")
    b = helm.extract(str(d), branch="DevX")
    assert b.variables == []
    assert any("expected a mapping" in w for w in b.warnings)


def test_duplicate_aliases_in_one_file_warn(tmp_path):
    d = tmp_path / "alias-chart"
    d.mkdir()
    (d / "Chart.yaml").write_text("name: alias-chart\n", encoding="utf-8")
    (d / "values.yaml").write_text(
        "redis:\n  maxclients: 100\n  maxClients: 200\n", encoding="utf-8"
    )
    b = helm.extract(str(d), branch="DevX")
    assert b.var_index()["redis_max_clients"].value == 200.0
    assert any("both map to redis_max_clients" in w for w in b.warnings)


# ---------------------------------------------------------------------------
# Naming stability, the property the solver depends on
# ---------------------------------------------------------------------------
def test_same_service_across_differently_shaped_charts_gets_identical_names(
    boutique, flat_cart
):
    # DevA nests under a cartservice key in an umbrella chart, DevB uses a flat
    # single-service chart in a directory named cartservice. Same logical knobs,
    # so the names must match exactly or the solver sees unrelated variables.
    a = {n for n in boutique.var_index() if n.startswith("cartservice_")}
    b = set(flat_cart.var_index())
    assert a == b == {
        "cartservice_replicas",
        "cartservice_cpu_req",
        "cartservice_mem_req",
        "cartservice_cpu_lim",
        "cartservice_mem_lim",
    }


def test_hyphenated_service_names_are_normalized(boutique):
    # redis-cart in YAML, redis_cart in the IR, matching canonical_name.
    assert "redis_cart_max_clients" in boutique.var_index()
    assert ir.canonical_name("redis-cart", "max_clients") == "redis_cart_max_clients"


def test_names_survive_lowering_into_detector_inputs(boutique, flat_cart):
    branches, conds, sps, prov = ir.lower([boutique, flat_cart])
    a = {v.name for v in branches["DevA"]}
    b = {v.name for v in branches["DevB"]}
    shared = a & b
    assert "cartservice_cpu_lim" in shared
    # Both branches set cartservice_cpu_lim to different values, which is the
    # divergence the detector is meant to see.
    va = next(v for v in branches["DevA"] if v.name == "cartservice_cpu_lim")
    vb = next(v for v in branches["DevB"] if v.name == "cartservice_cpu_lim")
    assert va.value != vb.value
    assert prov["cartservice_cpu_lim"].branch == "DevA"


def test_every_knob_name_comes_from_the_shared_vocabulary(boutique, units, flat_cart):
    for b in (boutique, units, flat_cart):
        for v in b.variables:
            assert any(v.name.endswith("_" + k) for k in ir.KNOBS), v.name
            assert v.unit in {"millicores", "bytes", "count"}


# ---------------------------------------------------------------------------
# Knob spelling: one logical knob must never fragment into several variables
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "key, knob",
    [
        ("max-clients", "max_clients"),
        ("maxClients", "max_clients"),
        ("maxclients", "max_clients"),
        ("max_clients", "max_clients"),
        ("replica-count", "replicas"),
        ("replicaCount", "replicas"),
        ("connections-per-pod", "conn_per_pod"),
        ("connectionsPerPod", "conn_per_pod"),
        ("max-connections", "max_connections"),
        ("maxConnections", "max_connections"),
    ],
)
def test_every_idiomatic_spelling_reaches_the_same_variable(tmp_path, key, knob):
    d = tmp_path / "spelling"
    d.mkdir()
    (d / "Chart.yaml").write_text("name: spelling\n", encoding="utf-8")
    (d / "values.yaml").write_text(f"redis-cart:\n  {key}: 7\n", encoding="utf-8")
    b = helm.extract(str(d), branch="DevX")
    expected = ir.canonical_name("redis-cart", knob)
    assert set(b.var_index()) == {expected}
    assert b.var_index()[expected].value == 7.0


def test_helm_and_kubernetes_resolve_a_key_to_the_same_knob():
    # The two extractors must share one vocabulary, not two that drift.
    for key in ("max-clients", "maxClients", "max_clients", "replicaCount"):
        assert ir.knob_for_alias(key) is not None, key


# ---------------------------------------------------------------------------
# Naming stability against incidental differences
# ---------------------------------------------------------------------------
def test_naming_is_stable_across_incidental_differences():
    # Two branches of the same chart that differ ONLY in things that carry no
    # meaning: the directory the chart was checked out into, the letter case of
    # the service key, and whether knobs are spelled kebab-case or camelCase.
    # If any of those reaches the variable name the detector sees two unrelated
    # variable sets and silently reports no conflict.
    a = helm.extract(chart("dev-a-checkout"), branch="DevA")
    b = helm.extract(chart("dev-b-checkout"), branch="DevB")

    assert set(a.var_index()) == set(b.var_index()) == {
        "cartservice_replicas",
        "cartservice_cpu_lim",
        "cartservice_mem_lim",
        "redis_cart_max_clients",
        "redis_cart_conn_per_pod",
        "redis_cart_max_connections",
    }
    # ... and the values really do diverge, so there is something to detect.
    for name in a.var_index():
        assert a.var_index()[name].value != b.var_index()[name].value, name


def test_chart_name_beats_the_directory_name(flat_cart):
    # `vendored-dir/` holds a chart whose Chart.yaml says `name: cartservice`.
    # Renaming a checkout directory must not rename every variable in it.
    renamed = helm.extract(chart("vendored-dir"), branch="DevG")
    assert set(renamed.var_index()) == set(flat_cart.var_index())
    assert "vendored" not in " ".join(renamed.var_index())
    assert renamed.var_index()["cartservice_replicas"].value == 4.0


def test_missing_chart_name_falls_back_to_the_directory_and_warns(tmp_path):
    d = tmp_path / "fallback-chart"
    d.mkdir()
    (d / "Chart.yaml").write_text("apiVersion: v2\nversion: 0.1.0\n", encoding="utf-8")
    (d / "values.yaml").write_text("replicaCount: 2\n", encoding="utf-8")
    b = helm.extract(str(d), branch="DevX")
    assert set(b.var_index()) == {"fallback_chart_replicas"}
    assert any("no name field" in w for w in b.warnings)


def test_helm_and_kubernetes_agree_on_names_for_the_same_service():
    # The end-to-end property the IR docstring promises: the same two services,
    # described once as a chart and once as manifests, must lower onto one set
    # of variable names or a cross-ecosystem merge can never conflict.
    root = chart("cross-ecosystem")
    h = helm.extract(os.path.join(root, "chart"), branch="DevH")
    k = kubernetes.extract(os.path.join(root, "manifests"), branch="DevK")
    assert set(h.var_index()) == set(k.var_index())
    assert "redis_cart_max_clients" in h.var_index()
    assert h.var_index()["redis_cart_max_clients"].value != \
        k.var_index()["redis_cart_max_clients"].value


# ---------------------------------------------------------------------------
# What counts as a service
# ---------------------------------------------------------------------------
def test_component_keys_are_qualified_with_the_chart():
    # `master:` and `replica:` are Bitnami component keys, not services. Left
    # unqualified they would collide with the identically named components of
    # every other chart and fabricate a conflict between unrelated services.
    b = helm.extract(chart("component"), branch="DevA")
    idx = b.var_index()
    assert "master_max_clients" not in idx
    assert idx["redis_cart__master_max_clients"].value == 1000.0
    assert idx["redis_cart__replica_max_clients"].value == 400.0
    # A key that names a vendored subchart IS a service.
    assert idx["cartservice_replicas"].value == 2.0
    assert any("'master'" in w for w in b.warnings)


def test_two_charts_with_the_same_component_key_do_not_collide(tmp_path):
    d = tmp_path / "postgres"
    d.mkdir()
    (d / "Chart.yaml").write_text(
        "name: postgres\ndependencies:\n  - name: pgbouncer\n", encoding="utf-8")
    (d / "values.yaml").write_text("master:\n  replicaCount: 5\n", encoding="utf-8")
    other = helm.extract(str(d), branch="DevB")
    redis = helm.extract(chart("component"), branch="DevA")
    # The chart name is carried into the variable, so `master:` in postgres and
    # `master:` in redis-cart no longer lower onto one solver variable.
    assert "master_replicas" not in other.var_index()
    assert set(other.var_index()) == {"postgres_replicas"}
    assert not set(other.var_index()) & set(redis.var_index())


def test_global_is_never_read_as_a_service():
    idx = helm.extract(chart("component"), branch="DevA").var_index()
    assert "global_max_connections" not in idx
    assert "redis_cart__global_max_connections" in idx


def test_anchor_block_is_not_a_service():
    # `defaults: &defaults` is a template every chart repeats, so as a service
    # name it would collide across unrelated charts.
    b = helm.extract(chart("anchored"), branch="DevA")
    idx = b.var_index()
    assert "defaults_replicas" not in idx
    assert idx["anchored_replicas"].value == 3.0
    assert any("YAML anchor" in w for w in b.warnings)


def test_undeclared_nesting_is_reported_not_assumed_silently(units):
    assert any("top-level values keys are read as service names" in w
               for w in units.warnings)


# ---------------------------------------------------------------------------
# Merge keys, overlay order, empty files, raw fidelity
# ---------------------------------------------------------------------------
def test_merge_key_provenance_cites_the_anchor_definition():
    # A key inherited through `<<: *defaults` is not written on the line of the
    # mapping that inherits it. Citing that line names a line reading
    # `<<: *defaults`, which contains no such key.
    b = helm.extract(chart("anchored"), branch="DevA")
    v = b.var_index()["cartservice_replicas"]
    assert v.value == 3.0
    with open(v.provenance.file, encoding="utf-8") as fh:
        cited = fh.read().splitlines()[v.provenance.line - 1]
    assert "replicaCount:" in cited
    assert "<<:" not in cited


def test_key_line_returns_zero_rather_than_a_wrong_line(tmp_path):
    # Only reachable when ruamel has no position at all; the sentinel must stay
    # reachable so `Provenance.render()` can degrade to a bare filename.
    class _NoPositions(dict):
        pass

    assert helm._key_line(_NoPositions({"replicaCount": 1}), "replicaCount") == 0


def test_numeric_overlay_suffixes_are_ordered_naturally():
    # values-9.yaml must be applied before values-10.yaml, so 10 wins.
    b = helm.extract(chart("numbered"), branch="DevA")
    v = b.var_index()["numbered_replicas"]
    assert v.value == 10.0
    assert os.path.basename(v.provenance.file) == "values-10.yaml"


def test_empty_values_file_warns():
    b = helm.extract(chart("blank"), branch="DevA")
    assert b.variables == []
    assert any("empty document" in w for w in b.warnings)


@pytest.mark.parametrize(
    "name, raw, value",
    [
        ("svc_lit_replicas", "0o17", 15.0),
        ("svc_lit_max_clients", "0x100", 256.0),
        ("svc_lit_max_connections", "1e3", 1000.0),
        ("svc_lit_cpu_req", "0.30", 300.0),
    ],
)
def test_raw_keeps_the_spelling_the_developer_wrote(units, name, raw, value):
    v = units.var_index()[name]
    assert v.raw == raw          # not ruamel's re-serialization (15, 256, 1000.0)
    assert v.value == value      # but the number is still resolved correctly


# ---------------------------------------------------------------------------
# Hostile input: warn, never raise
# ---------------------------------------------------------------------------
def test_values_file_that_is_a_directory_warns(tmp_path):
    d = tmp_path / "weird"
    (d / "values-x.yaml").mkdir(parents=True)
    (d / "Chart.yaml").write_text("name: weird\n", encoding="utf-8")
    (d / "values.yaml").write_text("replicaCount: 2\n", encoding="utf-8")
    b = helm.extract(str(d), branch="DevX")
    assert b.var_index()["weird_replicas"].value == 2.0
    assert any("unreadable" in w for w in b.warnings)


def test_binary_values_file_warns(tmp_path):
    d = tmp_path / "binary"
    d.mkdir()
    (d / "Chart.yaml").write_text("name: binary\n", encoding="utf-8")
    (d / "values.yaml").write_bytes(b"\xff\xfe\x00\x01replicaCount")
    b = helm.extract(str(d), branch="DevX")
    assert b.variables == []
    assert any("unreadable" in w for w in b.warnings)


def test_unreadable_chart_yaml_falls_back_without_raising(tmp_path):
    d = tmp_path / "badchart"
    d.mkdir()
    (d / "Chart.yaml").write_text("name: [unterminated\n", encoding="utf-8")
    (d / "values.yaml").write_text("replicaCount: 3\n", encoding="utf-8")
    b = helm.extract(str(d), branch="DevX")
    assert b.var_index()["badchart_replicas"].value == 3.0
    assert any("unparseable" in w for w in b.warnings)


def test_path_that_is_a_file_warns(tmp_path):
    f = tmp_path / "values.yaml"
    f.write_text("replicaCount: 1\n", encoding="utf-8")
    b = helm.extract(str(f), branch="DevX")
    assert b.variables == []
    assert any("not a chart directory" in w for w in b.warnings)


def test_list_valued_and_deeply_nested_junk_never_raises(tmp_path):
    d = tmp_path / "junk"
    d.mkdir()
    (d / "Chart.yaml").write_text("name: junk\n", encoding="utf-8")
    (d / "values.yaml").write_text(
        "svc:\n"
        "  replicaCount: [1, 2, 3]\n"
        "  maxClients: {a: {b: {c: 1}}}\n"
        "  resources:\n"
        "    limits: not-a-mapping\n"
        "  nested:\n"
        "    deeper:\n"
        "      deepest:\n"
        "        maxConnections: 4\n",
        encoding="utf-8",
    )
    b = helm.extract(str(d), branch="DevX")
    # The list, the non-mapping resources block and the knobless nested mapping
    # are all skipped; the one real knob survives, and since it is the only
    # component of `svc` it keeps the bare service name (ir.service_key).
    assert set(b.var_index()) == {"svc_max_connections"}
    assert b.var_index()["svc_max_connections"].value == 4.0
