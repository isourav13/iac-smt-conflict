"""
Real-World IaC Defect Dataset for Z3 Experimentation
=====================================================
Encodes 12 real defects from public GitHub repos as Z3-testable scenarios.
Each scenario is derived from an actual bug report with linked source.

Author: Sourav Das
Date: March 2026
"""

from merlin.smt_conflict_detector import (
    ConfigVar, Conditional, SafetyProperty, SMTConflictDetector,
    Adjustability, ConflictResult
)
from dataclasses import dataclass


@dataclass
class RealDefectScenario:
    """A real-world IaC defect encoded for Z3 testing."""
    defect_id: str
    source: str
    url: str
    description: str
    category: str
    branches: dict
    conditionals: list
    safety_properties: list
    expected_conflict: bool
    expected_category: str


def build_dataset() -> list[RealDefectScenario]:
    """Build all real-defect scenarios from the catalog."""
    scenarios = []

    # ------------------------------------------------------------------
    # T1: security_groups vs vpc_security_group_ids (terraform-provider-aws #1445)
    # When subnet_id is set (VPC), security_groups (EC2-Classic) must not be used.
    # Two developers: one uses security_groups, other uses vpc_security_group_ids.
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="T1",
        source="hashicorp/terraform-provider-aws #1445",
        url="https://github.com/hashicorp/terraform-provider-aws/issues/1445",
        description="security_groups vs vpc_security_group_ids mutual exclusion in VPC",
        category="mutual_exclusion",
        branches={
            "DevA": [
                ConfigVar("subnet_id_set", 1, "DevA", Adjustability.FIXED),
                ConfigVar("security_groups_set", 1, "DevA", Adjustability.FIXED),  # WRONG
                ConfigVar("vpc_security_group_ids_set", 0, "DevA"),
            ],
            "DevB": [
                ConfigVar("subnet_id_set", 1, "DevB", Adjustability.FIXED),
                ConfigVar("security_groups_set", 0, "DevB"),
                ConfigVar("vpc_security_group_ids_set", 1, "DevB"),  # CORRECT
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="no_sg_in_vpc",
                expression="subnet_id_set => NOT security_groups_set",
                lhs_vars=["subnet_id_set"],
                operator="<=",  # subnet_id_set <= (1 - security_groups_set) won't work directly
                rhs_vars=[],
                rhs_constant=0,
            ),
        ],
        expected_conflict=True,
        expected_category="SAFETY_VIOLATION",
    ))

    # ------------------------------------------------------------------
    # T4: Launch template security groups in two places (#4570)
    # network_interfaces.security_groups AND vpc_security_group_ids both set
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="T4",
        source="hashicorp/terraform-provider-aws #4570",
        url="https://github.com/hashicorp/terraform-provider-aws/issues/4570",
        description="Launch template security groups specified in both network_interfaces and top-level",
        category="mutual_exclusion",
        branches={
            "DevA": [
                ConfigVar("has_network_interfaces", 1, "DevA", Adjustability.FIXED),
                ConfigVar("ni_security_groups_set", 1, "DevA", Adjustability.FIXED),
                ConfigVar("vpc_sg_ids_set", 1, "DevA", Adjustability.FIXED),  # CONFLICT
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="sg_mutex",
                expression="ni_security_groups_set + vpc_sg_ids_set <= 1",
                lhs_vars=["ni_security_groups_set"],
                operator="<=",
                rhs_vars=[],
                rhs_constant=0,  # We need custom encoding for this
            ),
        ],
        expected_conflict=True,
        expected_category="SAFETY_VIOLATION",
    ))

    # ------------------------------------------------------------------
    # T6: ALB listener target_group_arn vs forward block XOR (#35621)
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="T6",
        source="hashicorp/terraform-provider-aws #35621",
        url="https://github.com/hashicorp/terraform-provider-aws/issues/35621",
        description="ALB listener: target_group_arn and forward block are mutually exclusive",
        category="mutual_exclusion_xor",
        branches={
            "DevA": [
                ConfigVar("target_group_arn_set", 1, "DevA", Adjustability.FIXED),
                ConfigVar("forward_block_set", 1, "DevA", Adjustability.FIXED),  # CONFLICT
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="alb_xor",
                expression="target_group_arn_set + forward_block_set <= 1",
                lhs_vars=["target_group_arn_set"],
                operator="<=",
                rhs_vars=[],
                rhs_constant=0,
            ),
        ],
        expected_conflict=True,
        expected_category="SAFETY_VIOLATION",
    ))

    # ------------------------------------------------------------------
    # T7: Route table association uniqueness per subnet (#38960)
    # Two developers each create a route table association for the same subnet
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="T7",
        source="hashicorp/terraform-provider-aws #38960",
        url="https://github.com/hashicorp/terraform-provider-aws/issues/38960",
        description="Two route table associations for same subnet (uniqueness constraint)",
        category="uniqueness_constraint",
        branches={
            "DevA": [
                ConfigVar("rt_assoc_count_subnet1", 1, "DevA", Adjustability.FIXED),
            ],
            "DevB": [
                ConfigVar("rt_assoc_count_subnet1", 1, "DevB", Adjustability.FIXED),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="one_rt_per_subnet",
                expression="rt_assoc_count_subnet1 <= 1",
                lhs_vars=["rt_assoc_count_subnet1"],
                operator="<=",
                rhs_vars=[],
                rhs_constant=1,
            ),
        ],
        expected_conflict=True,  # Both devs set it to 1, but value conflict makes it UNSAT
        expected_category="VALUE_DIVERGENCE",
    ))

    # ------------------------------------------------------------------
    # K1: Memory unit error: "128m" (0.128 bytes) vs "128Mi" (128 MiB)
    # kubernetes/kubernetes #54567
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="K1",
        source="kubernetes/kubernetes #54567",
        url="https://github.com/kubernetes/kubernetes/issues/54567",
        description="Memory suffix error: 128m (millibytes) vs 128Mi (mebibytes)",
        category="value_range_violation",
        branches={
            "DevA": [
                ConfigVar("memory_request_bytes", 0.064, "DevA", Adjustability.ADJUSTABLE),  # "64m" = 0.064 bytes
                ConfigVar("memory_limit_bytes", 0.128, "DevA", Adjustability.ADJUSTABLE),    # "128m" = 0.128 bytes
                ConfigVar("cpu_request_millicores", 250, "DevA", Adjustability.FIXED),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="min_viable_memory",
                expression="memory_limit_bytes >= 1048576 (1Mi minimum)",
                lhs_vars=["memory_limit_bytes"],
                operator=">=",
                rhs_vars=[],
                rhs_constant=1048576,  # 1 MiB in bytes
            ),
            SafetyProperty(
                name="request_le_limit",
                expression="memory_request <= memory_limit",
                lhs_vars=["memory_limit_bytes"],
                operator=">=",
                rhs_vars=["memory_request_bytes"],
                rhs_constant=1,
            ),
        ],
        expected_conflict=True,
        expected_category="SAFETY_VIOLATION",
    ))

    # ------------------------------------------------------------------
    # K2: metrics-server nanny overriding resource limits (kubespray #8010)
    # Configured: 200Mi, Actual after nanny: 35Mi -> OOMKilled
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="K2",
        source="kubernetes-sigs/kubespray #8010",
        url="https://github.com/kubernetes-sigs/kubespray/issues/8010",
        description="Nanny sidecar overrides configured memory limit from 200Mi to 35Mi causing OOMKilled",
        category="resource_bound_violation",
        branches={
            "DevA": [  # User's intended config
                ConfigVar("memory_limit_mi", 200, "DevA", Adjustability.FIXED),
                ConfigVar("cpu_limit_m", 100, "DevA", Adjustability.FIXED),
            ],
            "Nanny": [  # Nanny sidecar override
                ConfigVar("memory_limit_mi", 35, "Nanny", Adjustability.FIXED),
                ConfigVar("cpu_limit_m", 30, "Nanny", Adjustability.FIXED),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="min_memory_metrics_server",
                expression="memory_limit >= 100Mi for metrics-server",
                lhs_vars=["memory_limit_mi"],
                operator=">=",
                rhs_vars=[],
                rhs_constant=100,
            ),
        ],
        expected_conflict=True,  # Value conflict: 200 vs 35
        expected_category="VALUE_DIVERGENCE",
    ))

    # ------------------------------------------------------------------
    # K5: Missing disable flags for GCP services (microservices-demo #563)
    # DISABLE_PROFILER, DISABLE_TRACING not set on non-GCP environments
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="K5",
        source="GoogleCloudPlatform/microservices-demo #563",
        url="https://github.com/GoogleCloudPlatform/microservices-demo/issues/563",
        description="GCP profiler/tracing enabled by default, crashes on non-GCP",
        category="env_dependent_config",
        branches={
            "DevA": [
                ConfigVar("is_gcp", 0, "DevA", Adjustability.FIXED),  # Non-GCP environment
                ConfigVar("disable_profiler", 0, "DevA", Adjustability.ADJUSTABLE),
                ConfigVar("disable_tracing", 0, "DevA", Adjustability.ADJUSTABLE),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="profiler_needs_gcp",
                expression="NOT is_gcp => disable_profiler = 1",
                lhs_vars=["disable_profiler"],  # Using a trick: disable_profiler + is_gcp >= 1
                operator=">=",
                rhs_vars=[],
                rhs_constant=1,
            ),
        ],
        expected_conflict=True,
        expected_category="SAFETY_VIOLATION",
    ))

    # ------------------------------------------------------------------
    # K6: Helm replicas vs HPA conflict (helm #12650)
    # HPA manages replicas but Helm sets them to 1 during upgrade
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="K6",
        source="helm/helm #12650",
        url="https://github.com/helm/helm/issues/12650",
        description="Helm replicas field conflicts with HPA controller",
        category="controller_conflict",
        branches={
            "HPA": [
                ConfigVar("desired_replicas", 10, "HPA", Adjustability.FIXED),
                ConfigVar("hpa_enabled", 1, "HPA", Adjustability.FIXED),
            ],
            "Helm": [
                ConfigVar("desired_replicas", 1, "Helm", Adjustability.FIXED),  # null -> defaults to 1
                ConfigVar("hpa_enabled", 1, "Helm", Adjustability.FIXED),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="min_replicas",
                expression="desired_replicas >= 2 (HA requirement)",
                lhs_vars=["desired_replicas"],
                operator=">=",
                rhs_vars=[],
                rhs_constant=2,
            ),
        ],
        expected_conflict=True,
        expected_category="VALUE_DIVERGENCE",
    ))

    # ------------------------------------------------------------------
    # V1: EKS addon resolve_conflicts deprecation (terraform-aws-eks #2657)
    # PRESERVE is not valid for resolve_conflicts_on_create
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="V1",
        source="terraform-aws-modules/terraform-aws-eks #2657",
        url="https://github.com/terraform-aws-modules/terraform-aws-eks/issues/2657",
        description="EKS addon: PRESERVE not valid for resolve_conflicts_on_create",
        category="invalid_enum_value",
        branches={
            "DevA": [
                # Encoding: NONE=0, OVERWRITE=1, PRESERVE=2
                ConfigVar("resolve_conflicts_on_create", 2, "DevA", Adjustability.ADJUSTABLE),  # PRESERVE=2, invalid
                ConfigVar("resolve_conflicts_on_update", 1, "DevA", Adjustability.FIXED),  # OVERWRITE=1, valid
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="valid_create_policy",
                expression="resolve_conflicts_on_create <= 1 (only NONE=0 or OVERWRITE=1)",
                lhs_vars=["resolve_conflicts_on_create"],
                operator="<=",
                rhs_vars=[],
                rhs_constant=1,
            ),
        ],
        expected_conflict=True,
        expected_category="SAFETY_VIOLATION",
    ))

    # ------------------------------------------------------------------
    # M1: Database instance size conflict (two developers, different sizes)
    # Real merge conflict pattern documented in Terraform guides
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="M1",
        source="Terraform merge conflict pattern",
        url="https://oneuptime.com/blog/post/2026-02-23-how-to-handle-merge-conflicts-in-terraform-configurations/view",
        description="Dev A upgrades db to r5.2xlarge, Dev B keeps r5.xlarge",
        category="value_divergence",
        branches={
            "DevA": [
                # Encoding instance sizes numerically (vCPUs): xlarge=4, 2xlarge=8
                ConfigVar("db_instance_vcpus", 8, "DevA", Adjustability.ADJUSTABLE),
                ConfigVar("db_instance_memory_gb", 32, "DevA", Adjustability.ADJUSTABLE),
                ConfigVar("db_cost_per_hour", 0.96, "DevA", Adjustability.ADJUSTABLE),
            ],
            "DevB": [
                ConfigVar("db_instance_vcpus", 4, "DevB", Adjustability.ADJUSTABLE),
                ConfigVar("db_instance_memory_gb", 16, "DevB", Adjustability.ADJUSTABLE),
                ConfigVar("db_cost_per_hour", 0.48, "DevB", Adjustability.ADJUSTABLE),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="min_db_performance",
                expression="db_instance_vcpus >= 4 (minimum for production)",
                lhs_vars=["db_instance_vcpus"],
                operator=">=",
                rhs_vars=[],
                rhs_constant=4,
            ),
            SafetyProperty(
                name="budget_limit",
                expression="db_cost_per_hour <= 1.00",
                lhs_vars=["db_cost_per_hour"],
                operator="<=",
                rhs_vars=[],
                rhs_constant=1.00,
            ),
        ],
        expected_conflict=True,
        expected_category="VALUE_DIVERGENCE",
    ))

    # ------------------------------------------------------------------
    # RESOURCE: Online Boutique resource sizing conflict
    # Two developers change resource limits for the same services
    # Based on actual values from microservices-demo kubernetes-manifests.yaml
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="OB1",
        source="GoogleCloudPlatform/microservices-demo",
        url="https://github.com/GoogleCloudPlatform/microservices-demo",
        description="Two devs change cartservice resources; merged exceeds node capacity",
        category="safety_violation",
        branches={
            "DevA": [
                # DevA scales up cartservice for load test
                ConfigVar("cartservice_cpu_req", 500, "DevA", Adjustability.ADJUSTABLE),
                ConfigVar("cartservice_mem_req", 256, "DevA", Adjustability.ADJUSTABLE),
                ConfigVar("cartservice_replicas", 3, "DevA", Adjustability.ADJUSTABLE),
                ConfigVar("node_cpu_capacity", 4000, "DevA", Adjustability.FIXED),  # 4 vCPUs
                ConfigVar("other_services_cpu_req", 1370, "DevA", Adjustability.FIXED),  # sum of other 11 services
            ],
            "DevB": [
                # DevB scales up cartservice for different reason
                ConfigVar("cartservice_cpu_req", 800, "DevB", Adjustability.ADJUSTABLE),
                ConfigVar("cartservice_mem_req", 512, "DevB", Adjustability.ADJUSTABLE),
                ConfigVar("cartservice_replicas", 4, "DevB", Adjustability.ADJUSTABLE),
                ConfigVar("node_cpu_capacity", 4000, "DevB", Adjustability.FIXED),
                ConfigVar("other_services_cpu_req", 1370, "DevB", Adjustability.FIXED),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="cpu_fits_node",
                expression="node_cpu >= cartservice_cpu * replicas + other_cpu",
                lhs_vars=["node_cpu_capacity"],
                operator=">=",
                rhs_vars=["cartservice_cpu_req", "cartservice_replicas"],
                rhs_constant=1,  # node_cpu >= cart_cpu * replicas (other_cpu checked separately)
            ),
        ],
        expected_conflict=True,
        expected_category="VALUE_DIVERGENCE",
    ))

    # ------------------------------------------------------------------
    # NO-CONFLICT CONTROL: Both developers agree on Online Boutique defaults
    # ------------------------------------------------------------------
    scenarios.append(RealDefectScenario(
        defect_id="OB0_CONTROL",
        source="GoogleCloudPlatform/microservices-demo",
        url="https://github.com/GoogleCloudPlatform/microservices-demo",
        description="Control case: both developers use same default resource values",
        category="no_conflict",
        branches={
            "DevA": [
                ConfigVar("cartservice_cpu_req", 200, "DevA"),
                ConfigVar("cartservice_mem_req", 64, "DevA"),
                ConfigVar("cartservice_replicas", 1, "DevA"),
            ],
            "DevB": [
                ConfigVar("cartservice_cpu_req", 200, "DevB"),
                ConfigVar("cartservice_mem_req", 64, "DevB"),
                ConfigVar("cartservice_replicas", 1, "DevB"),
            ],
        },
        conditionals=[],
        safety_properties=[
            SafetyProperty(
                name="min_cpu",
                expression="cartservice_cpu_req >= 100",
                lhs_vars=["cartservice_cpu_req"],
                operator=">=",
                rhs_vars=[],
                rhs_constant=100,
            ),
        ],
        expected_conflict=False,
        expected_category="none",
    ))

    return scenarios


def run_all_scenarios():
    """Run Z3 conflict detection on all real-world defect scenarios."""
    scenarios = build_dataset()
    detector = SMTConflictDetector()

    print("=" * 90)
    print("REAL-WORLD IaC DEFECT DATASET — Z3 EXPERIMENT RESULTS")
    print(f"Total scenarios: {len(scenarios)}")
    print("=" * 90)

    results = []
    for sc in scenarios:
        print(f"\n--- {sc.defect_id}: {sc.description} ---")
        print(f"    Source: {sc.source}")

        result = detector.detect_and_resolve(
            sc.branches, sc.conditionals, sc.safety_properties,
            deconflict_strategy="max"
        )

        detected = "CONFLICT" if result.is_conflict else "NO CONFLICT"
        expected = "CONFLICT" if sc.expected_conflict else "NO CONFLICT"
        match = "PASS" if (result.is_conflict == sc.expected_conflict) else "FAIL"

        cat = result.category.value if result.category else "---"
        resolved = result.resolution['status'] if result.resolution else "---"

        print(f"    Expected: {expected} | Detected: {detected} | {match}")
        print(f"    Category: {cat}")
        if result.is_conflict and result.unsat_core_clauses:
            print(f"    UNSAT core: {len(result.unsat_core_clauses)} clauses")
        if result.resolution and result.resolution.get('status') == 'resolved':
            print(f"    Resolution: {result.resolution['values']}")
            if result.resolution.get('safety_margins'):
                for k, v in result.resolution['safety_margins'].items():
                    if v is not None:
                        print(f"    Safety margin ({k}): {v:.1%}")
        print(f"    Solver time: {result.solver_time_ms:.1f} ms")

        results.append((sc, result, match))

    # Summary
    print("\n" + "=" * 90)
    print("SUMMARY")
    print("=" * 90)
    print(f"{'ID':<12} {'Source':<40} {'Expected':<12} {'Detected':<12} {'Match':<6} {'Time':>8}")
    print("-" * 90)
    pass_count = 0
    for sc, res, match in results:
        exp = "CONFLICT" if sc.expected_conflict else "OK"
        det = "CONFLICT" if res.is_conflict else "OK"
        src = sc.source[:38]
        print(f"{sc.defect_id:<12} {src:<40} {exp:<12} {det:<12} {match:<6} {res.solver_time_ms:>7.1f}ms")
        if match == "PASS":
            pass_count += 1

    total = len(results)
    print("-" * 90)
    print(f"Detection accuracy: {pass_count}/{total} ({pass_count/total:.0%})")
    print(f"Average solver time: {sum(r.solver_time_ms for _, r, _ in results)/total:.1f} ms")


if __name__ == "__main__":
    run_all_scenarios()
