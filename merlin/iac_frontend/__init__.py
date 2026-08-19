"""
MERLIN IaC front-end
====================

Reads real IaC sources from multiple developer branches and emits the
normalized IR that the SMT encoder consumes.

    from iac_frontend import kubernetes, pulumi, ir

    a = kubernetes.extract("branch-a/manifests", branch="DevA")
    b = kubernetes.extract("branch-b/manifests", branch="DevB")
    branches, conds, sps, prov = ir.lower([a, b], safety_properties)
    result = SMTConflictDetector().detect_and_resolve(branches, conds, sps)

Each extractor is ecosystem-specific; everything downstream of `ir.lower`
is not.
"""

from .ir import (  # noqa: F401
    BranchIR,
    IRVar,
    IRConditional,
    Provenance,
    canonical_name,
    squash,
    service_key,
    is_sidecar,
    primary_container_index,
    knob_for_alias,
    parse_cpu,
    parse_memory,
    parse_scalar,
    lower,
    explain,
    KNOBS,
)

__all__ = [
    "BranchIR", "IRVar", "IRConditional", "Provenance",
    "canonical_name", "squash", "service_key", "is_sidecar",
    "primary_container_index", "knob_for_alias", "parse_cpu", "parse_memory", "parse_scalar",
    "lower", "explain", "KNOBS",
]
