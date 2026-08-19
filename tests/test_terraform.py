"""
Tests for the Terraform extractor.
==================================

The properties worth defending here are, in order of importance:

  1. Canonical naming is stable. Two branches that express the same logical
     knob through different Terraform constructs (a `variable` default in one,
     a resource literal in the other) must produce the same variable name, or
     the solver compares unrelated symbols and reports no conflict.
  2. Units go through `ir.parse_*`, including Kubernetes' `512m` = 0.512 bytes
     trap that real defect K1 turns on.
  3. Provenance carries a real 1-indexed line, because an unsat core is only
     actionable if it can be cited.
  4. Malformed input warns and yields whatever else parsed, never raises.

Fixtures are real files on disk under `tests/fixtures/terraform/`; nothing
here monkeypatches the HCL parser.

Author: Sourav Das
"""

from __future__ import annotations

import os

import pytest

from merlin.iac_frontend import ir, terraform
from merlin.smt_conflict_detector import Adjustability, SMTConflictDetector


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "fixtures", "terraform")


def fixture(name: str) -> str:
    return os.path.join(FIXTURES, name)


@pytest.fixture(scope="module")
def branch_a():
    return terraform.extract(fixture("branch_a"), branch="DevA")


@pytest.fixture(scope="module")
def branch_b():
    return terraform.extract(fixture("branch_b"), branch="DevB")


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------
def test_happy_path_extracts_every_construct(branch_a):
    """variable defaults, locals, k8s resources and plain resources all land."""
    assert branch_a.source == "terraform"
    assert branch_a.branch == "DevA"
    assert branch_a.warnings == []

    index = branch_a.var_index()
    assert set(index) == {
        "cartservice_replicas",          # variable default
        "peak_qps",                      # non-knob variable, used as a test var
        "redis_cart_max_clients",        # locals
        "checkoutservice_replicas",      # kubernetes_deployment spec.replicas
        "checkoutservice_cpu_req",
        "checkoutservice_mem_req",
        "checkoutservice_cpu_lim",
        "checkoutservice_mem_lim",
        "ordersdb_max_connections",      # non-kubernetes resource attribute
    }

    assert index["cartservice_replicas"].value == 3.0
    assert index["checkoutservice_replicas"].value == 4.0
    assert index["ordersdb_max_connections"].value == 500.0


def test_units_and_raw_are_populated(branch_a):
    index = branch_a.var_index()

    cpu_req = index["checkoutservice_cpu_req"]
    assert (cpu_req.value, cpu_req.unit, cpu_req.raw) == (200.0, "millicores", "200m")

    mem_lim = index["checkoutservice_mem_lim"]
    assert (mem_lim.value, mem_lim.unit, mem_lim.raw) == (134217728.0, "bytes", "128Mi")

    replicas = index["checkoutservice_replicas"]
    assert (replicas.unit, replicas.raw) == ("count", "4")


def test_non_knob_string_values_are_ignored(branch_a):
    """`aws_region` and `local.environment` are config text, not knobs."""
    names = set(branch_a.var_index())
    assert "aws_region" not in names
    assert "environment" not in names


# ---------------------------------------------------------------------------
# Adjustability
# ---------------------------------------------------------------------------
def test_variable_default_is_adjustable_resource_literal_is_fixed(branch_a):
    index = branch_a.var_index()
    # A `default` with nobody overriding it is Terraform inviting a choice.
    assert index["cartservice_replicas"].adjustable is Adjustability.ADJUSTABLE
    # A literal typed into a resource body is a released decision.
    assert index["checkoutservice_cpu_lim"].adjustable is Adjustability.FIXED
    assert index["checkoutservice_replicas"].adjustable is Adjustability.FIXED
    # A local cannot be overridden from outside the module, so it is settled.
    assert index["redis_cart_max_clients"].adjustable is Adjustability.FIXED


def test_tfvars_override_pins_a_default_to_fixed():
    bir = terraform.extract(fixture("overrides"), branch="DevC")
    index = bir.var_index()

    pinned = index["cartservice_replicas"]
    assert pinned.adjustable is Adjustability.FIXED
    assert pinned.value == 7.0                      # the override wins, not the default
    assert pinned.provenance.file.endswith("terraform.tfvars")
    assert pinned.provenance.line == 1

    untouched = index["cartservice_max_connections"]
    assert untouched.adjustable is Adjustability.ADJUSTABLE
    assert untouched.value == 64.0


# ---------------------------------------------------------------------------
# Variable inputs: defaults, required inputs, tfvars precedence, modules
# ---------------------------------------------------------------------------
def test_required_input_set_only_in_tfvars_is_extracted():
    """`variable` with no `default` plus a tfvars entry is the standard
    required-input idiom, and the value is fully known.

    It used to be dropped before the override was ever consulted, so a branch
    written this way contributed nothing to conflict detection at all, without
    a single warning.
    """
    bir = terraform.extract(fixture("required_inputs"), branch="DevR")
    index = bir.var_index()

    assert index["cartservice_replicas"].value == 7.0
    assert index["cartservice_cpu_req"].value == 250.0        # "250m"
    # A tfvars entry is somebody's decision, never something to move silently.
    assert index["cartservice_replicas"].adjustable is Adjustability.FIXED
    assert index["cartservice_cpu_req"].adjustable is Adjustability.FIXED
    assert index["cartservice_replicas"].provenance.file.endswith("terraform.tfvars")
    assert index["cartservice_replicas"].provenance.line == 1

    # ...and one with neither a default nor a tfvars entry really has no value.
    assert "cartservice_mem_lim" not in index


def test_auto_tfvars_wins_over_terraform_tfvars():
    """Terraform's own precedence: terraform.tfvars, then *.auto.tfvars in
    lexical order.

    `prod.auto.tfvars` sorts *before* `terraform.tfvars`, so plain alphabetical
    last-write-wins reports 7 where Terraform applies 11. A wrong scalar is a
    wrong conflict verdict.
    """
    bir = terraform.extract(fixture("precedence"), branch="DevP")
    index = bir.var_index()

    assert index["cartservice_replicas"].value == 11.0
    assert index["cartservice_replicas"].provenance.file.endswith("prod.auto.tfvars")
    assert index["cartservice_max_clients"].value == 300.0
    assert index["cartservice_max_clients"].provenance.file.endswith("z-late.auto.tfvars")
    # A key only terraform.tfvars sets still applies.
    assert index["cartservice_conn_per_pod"].value == 16.0


def test_tfvars_files_that_disagree_are_reported():
    """Two files setting one key is exactly what a reviewer needs to see."""
    bir = terraform.extract(fixture("precedence"), branch="DevP")
    assert any("cartservice_replicas" in w and "terraform.tfvars" in w
               and "prod.auto.tfvars" in w for w in bir.warnings)
    assert any("cartservice_max_clients" in w and "z-late.auto.tfvars" in w
               for w in bir.warnings)


def test_var_file_only_tfvars_is_reported_and_ranked_last(tmp_path):
    """`prod.tfvars` needs an explicit -var-file, so it cannot outrank
    terraform.tfvars."""
    (tmp_path / "main.tf").write_text(
        'variable "cartservice_replicas" {\n  default = 3\n}\n')
    (tmp_path / "prod.tfvars").write_text("cartservice_replicas = 11\n")
    (tmp_path / "terraform.tfvars").write_text("cartservice_replicas = 7\n")

    bir = terraform.extract(str(tmp_path), branch="DevV")
    assert bir.var_index()["cartservice_replicas"].value == 7.0
    assert any("prod.tfvars" in w and "-var-file" in w for w in bir.warnings)


def test_json_tfvars_override_is_applied():
    """`terraform.tfvars.json` is JSON, not HCL. Feeding it to the HCL parser
    lost the override and blamed a parse error for it."""
    bir = terraform.extract(fixture("json_overrides"), branch="DevJ")
    pinned = bir.var_index()["cartservice_replicas"]

    assert pinned.value == 9.0
    assert pinned.adjustable is Adjustability.FIXED
    assert pinned.provenance.file.endswith("terraform.tfvars.json")
    assert pinned.provenance.line == 2
    assert not any("parse failed" in w for w in bir.warnings)


def test_module_pass_through_keeps_the_declared_default():
    """`module "m" { knob = var.knob }` pins nothing.

    Treating the interpolation as an override discarded the caller's default
    and then failed to parse `${var.knob}`, so the knob vanished from the IR
    behind a warning that misdiagnosed it as a bad literal.
    """
    bir = terraform.extract(fixture("module_passthrough"), branch="DevMod")
    index = bir.var_index()

    passed = index["cartservice_replicas"]
    assert passed.value == 3.0
    assert passed.adjustable is Adjustability.ADJUSTABLE   # nothing pinned it
    assert not any("not a numeric quantity" in w for w in bir.warnings)

    # A literal module argument really is a decision, and still pins.
    pinned = index["cartservice_max_clients"]
    assert pinned.value == 256.0
    assert pinned.adjustable is Adjustability.FIXED


def test_unusable_override_falls_back_to_the_default_and_warns(tmp_path):
    (tmp_path / "main.tf").write_text(
        'variable "cartservice_replicas" {\n  default = 3\n}\n')
    (tmp_path / "terraform.tfvars").write_text('cartservice_replicas = "auto"\n')

    bir = terraform.extract(str(tmp_path), branch="DevF")
    assert bir.var_index()["cartservice_replicas"].value == 3.0
    assert any("falling back to the declared default" in w for w in bir.warnings)


# ---------------------------------------------------------------------------
# Unit conversion edge cases
# ---------------------------------------------------------------------------
def test_bare_m_on_memory_is_millibytes_not_mebibytes(branch_b):
    """Real defect K1: `512m` of memory is half a byte, and must stay that way."""
    mem_lim = branch_b.var_index()["checkoutservice_mem_lim"]
    assert mem_lim.raw == "512m"
    assert mem_lim.value == pytest.approx(0.512)
    assert mem_lim.value == ir.parse_memory("512m")


def test_unsuffixed_cpu_is_whole_cores(branch_b):
    cpu_lim = branch_b.var_index()["checkoutservice_cpu_lim"]
    assert cpu_lim.raw == "2"
    assert cpu_lim.value == 2000.0                  # 2 cores -> 2000 millicores


def test_quoted_and_unquoted_scalars_convert_identically(tmp_path):
    """hcl2 keeps the quotes on strings; the extractor must not leak them."""
    module = tmp_path / "quoting"
    module.mkdir()
    (module / "main.tf").write_text(
        'resource "kubernetes_deployment" "svc" {\n'
        '  spec {\n'
        '    replicas = 3\n'
        '    resources {\n'
        '      requests = {\n'
        '        cpu    = "1"\n'
        '        memory = "1Gi"\n'
        '      }\n'
        '    }\n'
        '  }\n'
        '}\n'
    )
    index = terraform.extract(str(module), branch="DevQ").var_index()
    assert index["svc_replicas"].raw == "3"
    assert index["svc_cpu_req"].raw == "1" and index["svc_cpu_req"].value == 1000.0
    assert index["svc_mem_req"].value == float(1024 ** 3)


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------
def test_provenance_lines_are_real_and_one_indexed(branch_a):
    """python-hcl2 discards positions, so these come from the text re-scan."""
    index = branch_a.var_index()
    expected_lines = {
        "cartservice_replicas": 4,       # `default = 3`
        "redis_cart_max_clients": 18,
        "checkoutservice_replicas": 28,
        "checkoutservice_cpu_req": 38,
        "checkoutservice_mem_req": 39,
        "checkoutservice_cpu_lim": 42,
        "checkoutservice_mem_lim": 43,
        "ordersdb_max_connections": 63,   # the `value =` of the parameter block
    }
    source = (open(os.path.join(fixture("branch_a"), "main.tf"))
              .read().splitlines())
    for name, line in expected_lines.items():
        prov = index[name].provenance
        assert prov.line == line, f"{name} reported line {prov.line}"
        assert prov.branch == "DevA"
        assert prov.file.endswith("main.tf")
        # The cited line must actually be the assignment, not a neighbour.
        assert "=" in source[line - 1]


def test_provenance_records_resource_and_path(branch_a):
    prov = branch_a.var_index()["checkoutservice_cpu_lim"].provenance
    assert prov.resource == "kubernetes_deployment/checkoutservice"
    assert prov.path == "spec.template.spec.container.resources.limits.cpu"
    assert prov.render().startswith("DevA@")


def test_single_line_map_still_cites_a_line(tmp_path):
    """`requests = { cpu = "100m", memory = "64Mi" }` is ordinary formatting.

    Anchoring the attribute scan at the start of a line lost the citation for
    every knob written this way, which is what makes an unsat core actionable.
    """
    (tmp_path / "main.tf").write_text(
        'resource "kubernetes_deployment" "svc" {\n'
        '  spec {\n'
        '    template {\n'
        '      spec {\n'
        '        container {\n'
        '          resources {\n'
        '            requests = { cpu = "100m", memory = "64Mi" }\n'
        '            limits {\n'
        '              cpu = "200m"\n'
        '            }\n'
        '          }\n'
        '        }\n'
        '      }\n'
        '    }\n'
        '  }\n'
        '}\n'
    )
    bir = terraform.extract(str(tmp_path), branch="DevL")
    index = bir.var_index()

    assert index["svc_cpu_req"].provenance.line == 7
    assert index["svc_mem_req"].provenance.line == 7
    assert index["svc_cpu_lim"].provenance.line == 9
    assert not any("could not pin the line" in w for w in bir.warnings)


def test_nested_blocks_disambiguate_repeated_keys(branch_a):
    """`spec` appears twice in a Deployment; requests/limits both hold `cpu`."""
    index = branch_a.var_index()
    assert index["checkoutservice_cpu_req"].value == 200.0
    assert index["checkoutservice_cpu_lim"].value == 500.0
    assert index["checkoutservice_cpu_req"].provenance.line != \
        index["checkoutservice_cpu_lim"].provenance.line


# ---------------------------------------------------------------------------
# Naming stability
# ---------------------------------------------------------------------------
def test_same_knob_through_different_constructs_gets_the_same_name(branch_a, branch_b):
    """The single most important property: names must not depend on syntax.

    Branch A sets the cart replicas through a `variable` default and the
    checkout CPU request through a resource literal; branch B does exactly the
    opposite. Both must land on the same two names.
    """
    a, b = branch_a.var_index(), branch_b.var_index()

    assert a["cartservice_replicas"].provenance.resource.startswith("variable/")
    assert b["cartservice_replicas"].provenance.resource.startswith("kubernetes_deployment/")

    assert b["checkoutservice_cpu_req"].provenance.resource.startswith("variable/")
    assert a["checkoutservice_cpu_req"].provenance.resource.startswith("kubernetes_deployment/")

    shared = set(a) & set(b)
    assert {
        "cartservice_replicas",
        "checkoutservice_cpu_req",
        "checkoutservice_cpu_lim",
        "checkoutservice_mem_lim",
        "checkoutservice_replicas",
        "redis_cart_max_clients",
        "ordersdb_max_connections",
    } <= shared


@pytest.mark.parametrize("spelling,expected", [
    ("cartservice_replicas", ("cartservice", "replicas")),
    ("cartservice_replica_count", ("cartservice", "replicas")),
    ("checkoutservice_cpu_request", ("checkoutservice", "cpu_req")),
    ("checkoutservice_requests_cpu", ("checkoutservice", "cpu_req")),
    ("checkoutservice_memory_limit", ("checkoutservice", "mem_lim")),
    ("redis-cart.max_clients", ("redis_cart", "max_clients")),
    ("ordersdb_max_connections", ("ordersdb", "max_connections")),
    ("aws_region", (None, None)),
    # camelCase reaches the same knob as snake_case: the alias table is matched
    # on the squashed form, otherwise Terraform and Helm name the identical
    # logical knob differently and neither ever unifies with the other.
    ("cartservice_replicaCount", ("cartservice", "replicas")),
    ("cartService_replicaCount", ("cartservice", "replicas")),
    ("cartservice_maxClients", ("cartservice", "max_clients")),
    ("checkoutservice_cpuLimit", ("checkoutservice", "cpu_lim")),
    ("checkoutservice_requestsMemory", ("checkoutservice", "mem_req")),
    ("ordersdb_maxConnections", ("ordersdb", "max_connections")),
])
def test_knob_aliases_collapse_onto_one_canonical_name(spelling, expected):
    assert terraform.split_service_knob(spelling) == expected


def test_canonical_names_come_from_ir(branch_a):
    """Every emitted name must be reproducible via ir.canonical_name."""
    for var in branch_a.variables:
        service, knob = terraform.split_service_knob(var.name)
        if knob is not None:
            assert var.name == ir.canonical_name(service, knob)
        assert var.unit == ir.KNOBS.get(knob or "", "")


# ---------------------------------------------------------------------------
# Naming stability: nothing incidental may change a variable name
# ---------------------------------------------------------------------------
def test_resource_label_case_does_not_change_the_variable_name():
    """The single incidental factor this module used to leak into names.

    `casing_camel` and `casing_upper` are the same module with the same two
    knobs; only the case of the resource label (and the values) differ.
    Terraform resource labels are routinely camelCase while a Kubernetes
    `metadata.name` is always lowercase, so a case-sensitive service component
    makes the same knob unmatchable across branches and across ecosystems.
    """
    camel = terraform.extract(fixture("casing_camel"), branch="DevCamel")
    upper = terraform.extract(fixture("casing_upper"), branch="DevUpper")

    assert set(camel.var_index()) == set(upper.var_index())
    assert set(camel.var_index()) == {"cartservice_cpu_lim", "cartservice_replicas"}
    # And the names are the ecosystem-neutral ones, not merely equal to each other.
    assert set(camel.var_index()) == {
        ir.canonical_name("cartservice", "cpu_lim"),
        ir.canonical_name("cartservice", "replicas"),
    }


def test_knob_spelling_does_not_change_the_variable_name():
    """A third branch writes the same knobs as camelCase variable names."""
    camel = terraform.extract(fixture("casing_camel"), branch="DevCamel")
    alias = terraform.extract(fixture("casing_alias"), branch="DevAlias")
    assert set(alias.var_index()) == set(camel.var_index())


def test_label_case_divergence_is_reported_as_a_conflict():
    """The property that actually matters: the solver must see the conflict.

    Before the fix these two branches shared no variable names at all, so a
    3-versus-9 replica disagreement was reported as no conflict, which is the
    worst failure this tool can have.
    """
    camel = terraform.extract(fixture("casing_camel"), branch="DevCamel")
    upper = terraform.extract(fixture("casing_upper"), branch="DevUpper")

    branches, conds, sps, prov = ir.lower([camel, upper])
    result = SMTConflictDetector().detect_and_resolve(branches, conds, sps)
    assert result.is_conflict


# ---------------------------------------------------------------------------
# Conditionals
# ---------------------------------------------------------------------------
def test_ternary_lowers_to_a_conditional(branch_a):
    assert len(branch_a.conditionals) == 1
    cond = branch_a.conditionals[0]
    assert cond.test_var == "peak_qps"
    assert cond.operator == ">"
    assert cond.threshold == 500.0
    assert cond.assign_var == "frontend_replicas"
    assert cond.assign_val_true == 10.0
    assert cond.assign_val_false == 3.0
    assert cond.provenance.line == 54


def test_ternary_threshold_uses_the_test_variables_unit(tmp_path):
    """The guard compares against the test variable, so the threshold carries
    that variable's unit. Converting the branches but not the threshold made
    the solver compare 500 millicores against a bare 1."""
    (tmp_path / "main.tf").write_text(
        'variable "cartservice_cpu_limit" {\n'
        '  default = "1"\n'
        '}\n'
        '\n'
        'locals {\n'
        '  frontend_replicas = var.cartservice_cpu_limit > 1 ? 10 : 3\n'
        '}\n'
    )
    bir = terraform.extract(str(tmp_path), branch="DevT")
    cond = bir.conditionals[0]

    assert cond.test_var == "cartservice_cpu_lim"
    assert cond.threshold == 1000.0                       # 1 core in millicores
    assert bir.var_index()["cartservice_cpu_lim"].value == 1000.0


def test_diverging_thresholds_survive_lowering(branch_a, branch_b):
    """The two branches guard the same knob at different thresholds."""
    a, b = branch_a.conditionals[0], branch_b.conditionals[0]
    assert a.assign_var == b.assign_var == "frontend_replicas"
    assert a.test_var == b.test_var
    assert a.threshold != b.threshold


# ---------------------------------------------------------------------------
# Malformed and partial input
# ---------------------------------------------------------------------------
def test_malformed_file_warns_and_does_not_raise():
    bir = terraform.extract(fixture("malformed"), branch="DevBad")

    # The unparseable file is reported...
    assert any("broken.tf" in w and "parse failed" in w for w in bir.warnings)
    # ...the non-numeric knob default is reported...
    assert any("paymentservice_replicas" in w for w in bir.warnings)
    # ...and everything that did parse still comes through.
    assert bir.var_index()["shippingservice_replicas"].value == 2.0


def test_variable_without_default_or_override_is_silently_skipped():
    """A declared-but-unset variable that nothing assigns really has no value.

    (Contrast `test_required_input_set_only_in_tfvars_is_extracted`: silence is
    only correct when there is genuinely nothing to extract.)
    """
    bir = terraform.extract(fixture("malformed"), branch="DevBad")
    assert "shippingservice_replicas" in bir.var_index()
    assert not any("no default" in w for w in bir.warnings)


# ---------------------------------------------------------------------------
# Names that look like knobs but are not recognized
# ---------------------------------------------------------------------------
def test_unrecognized_knob_looking_variable_is_reported(tmp_path):
    """Dropping `cartservice_cpu` in silence is the failure mode that makes a
    real disagreement invisible; an unmatched knob word must be reported."""
    (tmp_path / "main.tf").write_text(
        'variable "cartservice_cpu" {\n  default = "500m"\n}\n'
        'variable "cartservice_memory" {\n  default = "512Mi"\n}\n'
        'variable "aws_region" {\n  default = "us-east-1"\n}\n'
    )
    bir = terraform.extract(str(tmp_path), branch="DevN")

    assert any("cartservice_cpu" in w and "reads like a resource knob" in w
               for w in bir.warnings)
    assert any("cartservice_memory" in w for w in bir.warnings)
    # A genuinely non-knob name stays quiet, or the warning channel is useless.
    assert not any("aws_region" in w for w in bir.warnings)


def test_unrecognized_knob_looking_resource_attribute_is_reported(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "kubernetes_deployment" "svc" {\n'
        '  spec {\n'
        '    max_client_connections = 40\n'
        '  }\n'
        '}\n'
    )
    bir = terraform.extract(str(tmp_path), branch="DevN2")
    assert any("reads like a resource knob" in w for w in bir.warnings)


def test_camelcase_variable_name_reaches_the_shared_knob(tmp_path):
    """`replicaCount` used to become the phantom `..._replicacount`, which
    could never unify with `..._replicas` from any other branch."""
    (tmp_path / "main.tf").write_text(
        'variable "cartservice_replicaCount" {\n  default = 4\n}\n')
    index = terraform.extract(str(tmp_path), branch="DevC2").var_index()

    assert "cartservice_replicas" in index
    assert "cartservice_replicacount" not in index
    assert index["cartservice_replicas"].unit == "count"


# ---------------------------------------------------------------------------
# Name/value parameter blocks
# ---------------------------------------------------------------------------
def test_parameter_name_value_pairs_are_recognized(branch_a):
    """RDS tuning is written as `parameter { name = ... value = ... }`; the
    provider has no `max_connections` argument at all."""
    knob = branch_a.var_index()["ordersdb_max_connections"]
    assert knob.value == 500.0
    assert knob.provenance.resource == "aws_db_parameter_group/ordersdb"
    assert knob.provenance.path == "parameter.max_connections"


def test_unrelated_name_value_pairs_are_left_alone(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "aws_db_parameter_group" "ordersdb" {\n'
        '  parameter {\n'
        '    name  = "log_statement"\n'
        '    value = "all"\n'
        '  }\n'
        '}\n'
    )
    bir = terraform.extract(str(tmp_path), branch="DevPG")
    assert bir.variables == []


def test_direct_attribute_form_still_works(tmp_path):
    """Some providers really do take the knob as an argument."""
    (tmp_path / "main.tf").write_text(
        'resource "some_db" "ordersdb" {\n  max_connections = 500\n}\n')
    index = terraform.extract(str(tmp_path), branch="DevD").var_index()
    assert index["ordersdb_max_connections"].value == 500.0


@pytest.mark.parametrize("name,content", [
    ("main.tf", b"\x00\x01\x02\xff\xfe binary garbage \x00"),
    ("main.tf", b'resource "a" {\n'),                       # unbalanced
    ("main.tf", b"[1, 2, 3]"),                              # not a module body
    ("main.tf", b'variable "x" { default = {} }\n'),        # non-scalar default
    ("main.tf", b'locals {\n  a = [1, 2]\n}\n'),            # list local
    ("main.tf", b'resource "kubernetes_deployment" {\n}\n'),  # missing label
])
def test_bad_input_warns_and_never_raises(tmp_path, name, content):
    """extract() is allowed to give up on a construct, never to raise: a
    partial branch is a normal input to conflict detection."""
    (tmp_path / name).write_bytes(content)
    bir = terraform.extract(str(tmp_path), branch="DevJunk")
    assert bir.source == "terraform"
    assert bir.branch == "DevJunk"
    assert isinstance(bir.variables, list)


def test_unreadable_tfvars_warns_and_never_raises(tmp_path):
    (tmp_path / "main.tf").write_text(
        'variable "cartservice_replicas" {\n  default = 3\n}\n')
    (tmp_path / "terraform.tfvars.json").write_text("{not json")
    (tmp_path / "prod.auto.tfvars").write_text("= = =\n")

    bir = terraform.extract(str(tmp_path), branch="DevJ2")
    assert bir.var_index()["cartservice_replicas"].value == 3.0
    assert any("parse failed" in w for w in bir.warnings)


def test_a_file_path_is_accepted_as_well_as_a_directory():
    bir = terraform.extract(fixture(os.path.join("branch_a", "main.tf")),
                            branch="DevFile")
    assert "checkoutservice_cpu_lim" in bir.var_index()


def test_missing_directory_warns_instead_of_raising():
    bir = terraform.extract(fixture("does_not_exist"), branch="DevGone")
    assert bir.variables == []
    assert bir.source == "terraform"
    assert any("no such file or directory" in w for w in bir.warnings)


def test_empty_directory_warns(tmp_path):
    bir = terraform.extract(str(tmp_path), branch="DevEmpty")
    assert bir.variables == []
    assert any("no *.tf files" in w for w in bir.warnings)


def test_unresolvable_interpolation_warns_rather_than_guessing(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "kubernetes_deployment" "svc" {\n'
        '  spec {\n'
        '    replicas = var.count_from_another_module\n'
        '  }\n'
        '}\n'
    )
    bir = terraform.extract(str(tmp_path), branch="DevI")
    assert bir.variables == []
    assert any("unresolved interpolation" in w for w in bir.warnings)


def test_the_sidecar_is_qualified_and_the_app_container_is_not():
    """Both containers survive, under exactly the names `ir.service_key` dictates.

    Previously the service was the bare resource label for both, so the
    sidecar's CPU limit collided with the application container's and one of
    the two values was dropped. Qualifying only the sidecar keeps them distinct
    while leaving the app container's name equal to what the equivalent YAML
    manifest, Helm chart and Pulumi program all produce.
    """
    bir = terraform.extract(fixture("multicontainer"), branch="DevM")
    index = bir.var_index()

    app = ir.canonical_name(ir.service_key("adservice"), "cpu_lim")
    car = ir.canonical_name(
        ir.service_key("adservice", "sidecar", is_primary=False), "cpu_lim")
    assert app != car
    assert index[app].value == 300.0
    assert index[car].value == 100.0
    assert not any("two sources disagree" in w for w in bir.warnings)


def test_unnamed_containers_stay_distinct_and_are_reported(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "kubernetes_deployment" "adservice" {\n'
        '  spec {\n'
        '    template {\n'
        '      spec {\n'
        '        container {\n'
        '          resources {\n'
        '            limits {\n'
        '              cpu = "300m"\n'
        '            }\n'
        '          }\n'
        '        }\n'
        '\n'
        '        container {\n'
        '          resources {\n'
        '            limits {\n'
        '              cpu = "100m"\n'
        '            }\n'
        '          }\n'
        '        }\n'
        '      }\n'
        '    }\n'
        '  }\n'
        '}\n'
    )
    bir = terraform.extract(str(tmp_path), branch="DevU")
    assert len(bir.var_index()) == 2
    assert any("has no name" in w for w in bir.warnings)


# ---------------------------------------------------------------------------
# Round trip into the solver
# ---------------------------------------------------------------------------
def test_lowered_ir_reaches_the_detector(branch_a, branch_b):
    """End to end: the IR these branches produce is solver-consumable and the
    divergent CPU limit is actually detected."""
    branches, conds, sps, prov = ir.lower([branch_a, branch_b])
    result = SMTConflictDetector().detect_and_resolve(branches, conds, sps)

    assert result.is_conflict
    assert "checkoutservice_cpu_lim" in prov
    citations = ir.explain(["checkoutservice_cpu_lim"], prov)
    assert citations[0].startswith("checkoutservice_cpu_lim <- DevA@")
    assert "main.tf:42" in citations[0]
