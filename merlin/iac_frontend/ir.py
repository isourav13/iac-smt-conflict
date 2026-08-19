"""
Normalized intermediate representation (IR) for MERLIN's IaC front-end.
======================================================================

Every extractor (Kubernetes, Helm, Terraform, Pulumi) reads one developer
branch and emits a `BranchIR`. The IR is deliberately ecosystem-neutral:
downstream, `lower()` turns any set of `BranchIR` objects into exactly the
three structures `SMTConflictDetector.detect_and_resolve` consumes, so the
solver never learns which tool a value came from.

The IR carries provenance back to (file, line, branch) for every assignment
and conditional, which is what lets an unsat core name the originating
developer branch and the offending line rather than a bare variable name.

Author: Sourav Das
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Iterable

from ..smt_conflict_detector import (
    ConfigVar,
    Conditional,
    SafetyProperty,
    Adjustability,
)


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Provenance:
    """Where a value came from: (file, line, branch).

    `line` is 0 when the source format cannot report one (for example the
    Pulumi extractor, which reads a resolved resource graph rather than
    source text). Extractors must still populate `file` and `branch`.
    """
    file: str
    line: int
    branch: str
    resource: str = ""      # e.g. "Deployment/cartservice"
    path: str = ""          # e.g. "spec.template.spec.containers[0].resources.limits.cpu"

    def render(self) -> str:
        loc = f"{self.file}:{self.line}" if self.line else self.file
        return f"{self.branch}@{loc}" + (f" ({self.path})" if self.path else "")


# ---------------------------------------------------------------------------
# IR nodes
# ---------------------------------------------------------------------------
@dataclass
class IRVar:
    """A scalar configuration assignment extracted from one branch.

    `name` must be stable across branches and across ecosystems: two branches
    editing the same logical knob must produce the same name, otherwise the
    solver sees two unrelated variables and no conflict is ever detected.
    Use `canonical_name()` to build it.
    """
    name: str
    value: float
    provenance: Provenance
    adjustable: Adjustability = Adjustability.FIXED
    unit: str = ""          # "millicores", "bytes", "count", ""
    raw: str = ""           # original textual value, e.g. "500m", "128Mi"

    def to_config_var(self) -> ConfigVar:
        return ConfigVar(
            name=self.name,
            value=float(self.value),
            developer=self.provenance.branch,
            adjustable=self.adjustable,
        )


@dataclass
class IRConditional:
    """A guard/assignment pair: if (test_var op threshold) assign_var = value."""
    test_var: str
    operator: str
    threshold: float
    assign_var: str
    assign_val_true: float
    provenance: Provenance
    assign_val_false: Optional[float] = None

    def to_conditional(self) -> Conditional:
        return Conditional(
            test_var=self.test_var,
            operator=self.operator,
            threshold=self.threshold,
            assign_var=self.assign_var,
            assign_val_true=self.assign_val_true,
            assign_val_false=self.assign_val_false,
            developer=self.provenance.branch,
        )


@dataclass
class BranchIR:
    """Everything one extractor recovered from one developer branch."""
    branch: str
    variables: list[IRVar] = field(default_factory=list)
    conditionals: list[IRConditional] = field(default_factory=list)
    source: str = ""        # which extractor produced this ("kubernetes", ...)
    warnings: list[str] = field(default_factory=list)

    def var_index(self) -> dict[str, IRVar]:
        return {v.name: v for v in self.variables}


# ---------------------------------------------------------------------------
# Canonical variable naming
# ---------------------------------------------------------------------------
# Every extractor funnels through this so that a CPU request on the
# cartservice Deployment is called the same thing whether it arrived as a
# Kubernetes manifest, a Helm value, a Terraform attribute or a Pulumi
# resource input. Cross-ecosystem merges depend on it.
def canonical_name(service: str, knob: str) -> str:
    """Build the stable variable name for a (service, knob) pair.

    Case is folded because ecosystems disagree about it: Kubernetes
    `metadata.name` is DNS-1123 and therefore always lowercase, while Helm
    values keys and Terraform resource labels are routinely camelCase. Without
    folding, the same knob acquires two names and the merge is silently
    reported as conflict-free.

    >>> canonical_name("cartservice", "cpu_req")
    'cartservice_cpu_req'
    >>> canonical_name("redis-cart", "max_clients")
    'redis_cart_max_clients'
    >>> canonical_name("cartService", "cpu_req") == canonical_name("cartservice", "cpu_req")
    True
    """
    norm = lambda s: (str(s).strip().lower()
                      .replace("-", "_").replace(".", "_").replace("/", "_"))
    service, knob = norm(service), norm(knob)
    return f"{service}_{knob}" if service else knob


def squash(s: str) -> str:
    """Separator- and case-insensitive form used for knob recognition, so that
    maxClients, max-clients, max_clients and maxclients all agree."""
    out = str(s).lower()
    for ch in ("-", ".", "/", " ", "_"):
        out = out.replace(ch, "")
    return out


# Containers that service meshes and logging agents inject into a pod. They are
# never the workload the developer is configuring, so they must never be able to
# claim the bare workload name.
_SIDECAR_NAMES = {
    "istioproxy", "istioinit", "envoy", "envoysidecar",
    "linkerdproxy", "linkerdinit", "linkerddebug",
    "filebeat", "fluentbit", "fluentd", "vector", "promtail",
    "datadogagent", "newrelicsidecar", "otelcollector",
    "opentelemetrycollector", "cloudsqlproxy", "consulconnectenvoy",
    "vaultagent", "vaultagentinit",
}


def is_sidecar(container: str) -> bool:
    """Whether a container name is a recognized injected sidecar."""
    return squash(container) in _SIDECAR_NAMES


def service_key(workload: str, container: str = "", is_primary: bool = True) -> str:
    """The service component of a variable name for a workload container.

    Every extractor must agree on this, and the rule is deliberately *not* a
    function of how many containers the pod happens to declare. Deriving it from
    the sibling count would mean that injecting an unrelated sidecar renames
    every pre-existing knob: a branch that adds an Istio proxy and a branch that
    does not would share no variable names, so the solver would relate none of
    their assignments and the merge would be reported clean. Silent
    non-detection is the one failure mode this front-end exists to prevent, so
    the primary container's name must depend only on the primary container.

    The primary container therefore always keeps the bare workload name, which
    is what every other ecosystem calls it too, and only secondary containers
    are qualified. The separator is a doubled underscore so it cannot be
    produced by normalizing a resource name (canonical_name folds '-', '.' and
    '/' to a single '_').

    >>> service_key("cartservice")
    'cartservice'
    >>> service_key("cartservice", "server", is_primary=True)
    'cartservice'
    >>> service_key("cartservice", "istio-proxy", is_primary=False)
    'cartservice__istio-proxy'
    """
    if is_primary or not container:
        return str(workload)
    return f"{workload}__{container}"


def primary_container_index(names: list[str]) -> int:
    """Which container in a pod is the workload itself.

    Resolved without reference to the list length, so that adding a sidecar
    cannot change the answer for the containers already present:

      1. the first container that is not a recognized sidecar, else
      2. the first container.

    Kubernetes itself uses ordinal 0 for defaulting decisions (`kubectl exec`,
    the `kubectl.kubernetes.io/default-container` annotation aside), and mesh
    injectors append rather than prepend, so these agree in practice.
    """
    for i, n in enumerate(names):
        if n and not is_sidecar(n):
            return i
    return 0


# Alias vocabulary shared by every extractor, so adding a spelling fixes all
# ecosystems at once rather than one module at a time.
_KNOB_ALIASES = {
    "replicas": "replicas", "replicacount": "replicas", "replicanum": "replicas",
    "cpurequest": "cpu_req", "cpureq": "cpu_req", "requestscpu": "cpu_req",
    "cpulimit": "cpu_lim", "cpulim": "cpu_lim", "limitscpu": "cpu_lim",
    "memoryrequest": "mem_req", "memrequest": "mem_req", "memreq": "mem_req",
    "requestsmemory": "mem_req",
    "memorylimit": "mem_lim", "memlimit": "mem_lim", "memlim": "mem_lim",
    "limitsmemory": "mem_lim",
    "maxclients": "max_clients", "maxclient": "max_clients",
    "connperpod": "conn_per_pod", "connectionsperpod": "conn_per_pod",
    "connectionperpod": "conn_per_pod",
    "maxconnections": "max_connections", "maxconnection": "max_connections",
    "maxconns": "max_connections",
}


def knob_for_alias(key: str) -> Optional[str]:
    """Resolve a source key to a canonical knob, or None if it is not one.

    Matching is on the squashed form, so spelling conventions do not fragment
    the variable space across ecosystems.
    """
    sq = squash(key)
    if sq in _KNOB_ALIASES:
        return _KNOB_ALIASES[sq]
    for knob in KNOBS:
        if squash(knob) == sq:
            return knob
    return None


# Knob vocabulary shared by all extractors. Keys are the canonical suffixes.
KNOBS = {
    "cpu_req": "millicores",
    "cpu_lim": "millicores",
    "mem_req": "bytes",
    "mem_lim": "bytes",
    "replicas": "count",
    "max_clients": "count",
    "conn_per_pod": "count",
    "max_connections": "count",
}


# ---------------------------------------------------------------------------
# Unit normalization
# ---------------------------------------------------------------------------
_MEM_SUFFIX = {
    "Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4,
    "K": 1000, "M": 1000 ** 2, "G": 1000 ** 3, "T": 1000 ** 4,
    "k": 1000,
}


def parse_cpu(raw) -> float:
    """Kubernetes CPU quantity to millicores. '500m' -> 500, '2' -> 2000."""
    s = str(raw).strip()
    if s.endswith("m"):
        return float(s[:-1])
    return float(s) * 1000.0


def parse_memory(raw) -> float:
    """Kubernetes memory quantity to bytes.

    Note the deliberate faithfulness to Kubernetes' own semantics: a bare
    'm' suffix means *milli*bytes, not mebibytes. That is exactly the
    confusion behind real-defect K1 (kubernetes/kubernetes#54567), so the
    extractor must reproduce it rather than silently "fix" it.
    """
    s = str(raw).strip()
    for suffix, mult in _MEM_SUFFIX.items():
        if s.endswith(suffix) and len(s) > len(suffix):
            return float(s[: -len(suffix)]) * mult
    if s.endswith("m"):
        return float(s[:-1]) / 1000.0
    return float(s)


def parse_scalar(raw, knob: str = "") -> float:
    """Dispatch to the right unit parser for a knob."""
    unit = KNOBS.get(knob, "")
    if unit == "millicores":
        return parse_cpu(raw)
    if unit == "bytes":
        return parse_memory(raw)
    return float(raw)


# ---------------------------------------------------------------------------
# Lowering: IR -> the detector's inputs
# ---------------------------------------------------------------------------
def lower(
    branch_irs: Iterable[BranchIR],
    safety_properties: Optional[list[SafetyProperty]] = None,
) -> tuple[dict[str, list[ConfigVar]], list[Conditional], list[SafetyProperty], dict[str, Provenance]]:
    """Turn extracted branches into `detect_and_resolve` arguments.

    Returns (branches, conditionals, safety_properties, provenance_index).
    The provenance index maps variable name -> Provenance for the *first*
    branch that defined it, so a caller can turn an unsat core back into
    file:line citations.
    """
    branches: dict[str, list[ConfigVar]] = {}
    conditionals: list[Conditional] = []
    prov: dict[str, Provenance] = {}

    for bir in branch_irs:
        branches.setdefault(bir.branch, [])
        for v in bir.variables:
            branches[bir.branch].append(v.to_config_var())
            prov.setdefault(v.name, v.provenance)
        for c in bir.conditionals:
            conditionals.append(c.to_conditional())
            prov.setdefault(c.assign_var, c.provenance)

    return branches, conditionals, list(safety_properties or []), prov


def merge_view(base: BranchIR, branch_irs: Iterable[BranchIR]) -> list[BranchIR]:
    """Reduce each branch to what it actually *changed* relative to `base`.

    This is what makes the analysis a merge rather than a comparison of two
    complete specifications. Extracting a branch wholesale makes every
    untouched key look like a competing assignment, so two branches that
    edited different knobs appear to disagree about everything they share,
    and a genuine joint conflict is indistinguishable from value divergence.

    Untouched base values are folded into a single "base" branch so they still
    constrain the solver, and a variable that two branches changed differently
    stays in both, which is a real value-divergence conflict.
    """
    base_vals = {v.name: v.value for v in base.variables}
    out: list[BranchIR] = []
    touched: set[str] = set()

    for bir in branch_irs:
        changed = [v for v in bir.variables
                   if v.name not in base_vals or v.value != base_vals[v.name]]
        touched.update(v.name for v in changed)
        out.append(BranchIR(branch=bir.branch, variables=changed,
                            conditionals=bir.conditionals, source=bir.source,
                            warnings=list(bir.warnings)))

    untouched = [v for v in base.variables if v.name not in touched]
    if untouched:
        out.append(BranchIR(branch="base", variables=untouched,
                            source=base.source or "base"))
    return out


def explain(core_variables: Iterable[str], prov: dict[str, Provenance]) -> list[str]:
    """Render an unsat core as human-readable provenance citations."""
    out = []
    for name in core_variables:
        p = prov.get(name)
        out.append(f"{name} <- {p.render()}" if p else f"{name} <- (origin unknown)")
    return out
