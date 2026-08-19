"""
Kubernetes manifest extractor for MERLIN's IaC front-end.
=========================================================

Reads plain Kubernetes YAML (the form checked into a developer branch, not
the form the API server returns) and emits a `BranchIR`. Only knobs that the
conflict detector can reason about numerically are lifted: pod replica counts,
per-container CPU/memory requests and limits, and scalar tunables carried in
ConfigMap `data`.

Three design decisions are worth stating up front because they show up in the
paper's evaluation:

1. *Naming.* Every variable is built with `ir.canonical_name(service, knob)`
   using a knob drawn from `ir.KNOBS`, and every service key comes from
   `ir.service_key`, the one rule all four extractors share. Nothing about a
   name may depend on an incidental detail of how a branch happened to write
   the manifest: key spelling and letter case are folded by `ir.squash` and
   `ir.knob_for_alias`, ConfigMap names are stripped of the conventional
   `-config` style suffix, and the container qualifier uses a doubled
   underscore that a DNS-1123 resource name cannot produce, so `frontend` +
   container `server` can never alias the workload `frontend-server`. When a
   name does drift, two branches editing one knob become two unrelated
   variables and the merge is silently reported as clean, which is the worst
   failure this tool has.

   One sensitivity survives by construction and is documented rather than
   hidden: `ir.service_key` qualifies per-container knobs only once a pod
   declares more than one container, because a single-container pod must keep
   the bare workload name to line up with Helm, Terraform and Pulumi, none of
   which name a container. Injecting a sidecar therefore still moves
   `svc_cpu_req` to `svc__server_cpu_req`. That is no longer silent: a
   multi-container workload emits a warning saying so.

2. *Units.* Conversion always goes through `ir.parse_cpu` / `ir.parse_memory` /
   `ir.parse_scalar`. In particular `parse_memory` keeps Kubernetes' own
   reading of a bare `m` suffix as MILLIbytes, which is the whole substance of
   real defect K1; this extractor must not paper over it.

3. *Adjustability.* Plain manifests carry no notion of "this value may be
   retuned", so everything is FIXED unless the developer explicitly opted in
   with a trailing `# merlin:adjustable` comment on the value's own line. FIXED
   is the conservative default: MERLIN must never silently alter a value
   nobody released.

Author: Sourav Das
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Iterator, Optional

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from . import ir
from .ir import BranchIR, IRVar, Provenance
from ..smt_conflict_detector import Adjustability


SOURCE = "kubernetes"

# Workload kinds that own both a replica count and a pod template.
_WORKLOAD_KINDS = {"Deployment", "StatefulSet", "ReplicaSet"}

# (resources sub-block, quantity key) -> canonical knob suffix.
_RESOURCE_KNOBS = {
    ("requests", "cpu"): "cpu_req",
    ("requests", "memory"): "mem_req",
    ("limits", "cpu"): "cpu_lim",
    ("limits", "memory"): "mem_lim",
}

# The only positive adjustability signal available in a plain manifest.
_ADJUSTABLE_MARKER = "# merlin:adjustable"

_YAML_EXTENSIONS = (".yaml", ".yml")

# Trailing name components that mean "this object configures the thing named by
# everything before it". Stripping them is what makes a branch that writes
# `redis-cart` and a branch that writes `redis-cart-config` describe the same
# service instead of two unrelated ones.
_CONFIGMAP_SUFFIXES = {
    "config", "configs", "configmap", "cm", "conf", "configuration",
    "settings", "cfg", "env",
}

_NAME_SPLIT = re.compile(r"[-_./]+")


# ---------------------------------------------------------------------------
# Parsed-document bookkeeping
# ---------------------------------------------------------------------------
@dataclass
class _Doc:
    """One YAML document plus the offset needed to make its lines absolute.

    ruamel reports lines relative to whatever stream it was handed. The fast
    path parses the whole file at once so the offset is 0; the recovery path
    re-parses individual documents and must add back where each began.
    """
    data: Any
    line_offset: int


@dataclass
class _FileCtx:
    """Everything the emitters need about the file currently being read."""
    path: str
    branch: str
    lines: list[str]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def extract(path: str, branch: str) -> BranchIR:
    """Extract the Kubernetes knobs reachable from `path` for one branch.

    `path` may be a directory (walked recursively for *.yaml / *.yml) or a
    single file. Nothing here raises on bad input: unreadable files, broken
    documents and unparseable quantities are recorded in `BranchIR.warnings`
    and extraction continues with whatever else the branch contains.

    Every document is parsed before any variable is emitted, because naming a
    ConfigMap's knobs needs to know which workloads the branch declares, and a
    name that depended on file order would not be stable across branches.
    """
    bir = BranchIR(branch=branch, source=SOURCE)

    files = _iter_yaml_files(path, bir)
    if not files:
        bir.warnings.append(f"no YAML manifests found under {path!r}")
        return bir

    loaded: list[tuple[_FileCtx, _Doc]] = []
    for file_path in files:
        text = _read_text(file_path, bir)
        if text is None:
            continue
        ctx = _FileCtx(path=file_path, branch=branch, lines=text.splitlines())
        for doc in _load_documents(text, ctx, bir):
            loaded.append((ctx, doc))

    workloads = _workload_names(loaded)
    seen: dict[str, Provenance] = {}
    for ctx, doc in loaded:
        _extract_document(doc, ctx, bir, seen, workloads)

    return bir


def _workload_names(loaded: list[tuple[_FileCtx, _Doc]]) -> set[str]:
    """Squashed names of every workload the branch declares.

    Used only to say, in a warning, whether a ConfigMap whose name needed
    normalizing actually lines up with a workload here. It deliberately does
    not influence the variable name: a name that changed depending on which
    other documents happen to sit in the same directory would be exactly the
    incidental dependence this extractor is trying to eliminate.
    """
    names: set[str] = set()
    for _, doc in loaded:
        body = doc.data
        if not isinstance(body, dict) or body.get("kind") not in _WORKLOAD_KINDS:
            continue
        name = _metadata_name(body)
        if name:
            names.add(ir.squash(name))
    return names


# ---------------------------------------------------------------------------
# File discovery and reading
# ---------------------------------------------------------------------------
def _iter_yaml_files(path: str, bir: BranchIR) -> list[str]:
    if os.path.isfile(path):
        # An explicitly named file is honoured whatever its extension: the
        # caller has already decided it is a manifest.
        return [path]
    if not os.path.isdir(path):
        bir.warnings.append(f"path does not exist: {path!r}")
        return []

    found: list[str] = []
    for root, dirs, names in os.walk(path):
        dirs.sort()
        for name in sorted(names):
            if name.lower().endswith(_YAML_EXTENSIONS):
                found.append(os.path.join(root, name))
    return found


def _read_text(file_path: str, bir: BranchIR) -> Optional[str]:
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        bir.warnings.append(f"{file_path}: unreadable ({exc.__class__.__name__}: {exc})")
        return None


def _new_yaml() -> YAML:
    # Round-trip mode is required twice over: it is the only typ that keeps
    # `.lc` line info on every node and that preserves end-of-line comments,
    # which is how `# merlin:adjustable` survives to be read here.
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    return yaml


def _load_documents(text: str, ctx: _FileCtx, bir: BranchIR) -> list[_Doc]:
    """Parse a multi-document stream, degrading gracefully on syntax errors.

    ruamel's `load_all` is a generator, so one malformed document ends the
    whole stream and silently discards every document after it. When that
    happens the file is re-split on its top-level `---` markers and each chunk
    is parsed alone, so a single bad document costs only itself. Line numbers
    stay absolute because each chunk carries its starting offset.
    """
    yaml = _new_yaml()
    try:
        return [_Doc(data=d, line_offset=0) for d in yaml.load_all(text)]
    except YAMLError as exc:
        bir.warnings.append(
            f"{ctx.path}: YAML parse error, falling back to per-document "
            f"recovery ({_one_line(exc)})"
        )

    docs: list[_Doc] = []
    for chunk, offset in _split_documents(text):
        if not chunk.strip():
            continue
        try:
            docs.append(_Doc(data=_new_yaml().load(chunk), line_offset=offset))
        except YAMLError as exc:
            bir.warnings.append(
                f"{ctx.path}: skipped malformed document starting at line "
                f"{offset + 1} ({_one_line(exc)})"
            )
    return docs


def _split_documents(text: str) -> Iterator[tuple[str, int]]:
    """Split a stream on top-level `---` markers, yielding (chunk, offset).

    Offset is the 0-indexed line at which the chunk starts. This is textual
    rather than lexical, so a `---` sitting inside a block scalar would split
    wrongly; it only runs after the real parser has already failed.
    """
    lines = text.splitlines(keepends=True)
    start = 0
    for idx, line in enumerate(lines):
        stripped = line.rstrip()
        if idx > 0 and (stripped == "---" or stripped.startswith("--- ")):
            yield "".join(lines[start:idx]), start
            start = idx + 1
    yield "".join(lines[start:]), start


def _one_line(exc: Exception) -> str:
    return " ".join(str(exc).split())[:160]


# ---------------------------------------------------------------------------
# Document dispatch
# ---------------------------------------------------------------------------
def _extract_document(doc: _Doc, ctx: _FileCtx, bir: BranchIR,
                      seen: dict[str, Provenance], workloads: set[str]) -> None:
    body = doc.data
    if body is None:
        # An empty document (a trailing `---`, or a comment-only file) is
        # normal input, not an error.
        return
    if not isinstance(body, dict):
        # A top-level sequence or scalar is not a Kubernetes object. Returning
        # quietly here is how pointing MERLIN at the wrong directory produces an
        # empty branch that reads as "this branch changes nothing".
        bir.warnings.append(
            f"{ctx.path}: document at line {doc.line_offset + 1} is a "
            f"{_shape_of(body)}, not a Kubernetes object mapping, skipped")
        return

    kind = body.get("kind")
    if not isinstance(kind, str):
        bir.warnings.append(
            f"{ctx.path}: document at line {doc.line_offset + 1} has no 'kind', skipped")
        return

    name = _metadata_name(body)
    if not name:
        bir.warnings.append(
            f"{ctx.path}: {kind} at line {doc.line_offset + 1} has no metadata.name, "
            f"skipped (variables cannot be named without it)")
        return

    if kind in _WORKLOAD_KINDS:
        _extract_workload(body, doc, kind, name, ctx, bir, seen)
    elif kind == "ConfigMap":
        _extract_configmap(body, doc, name, ctx, bir, seen, workloads)


def _shape_of(body: Any) -> str:
    """Name a rejected document's shape in the reader's vocabulary, not ruamel's."""
    if isinstance(body, (list, tuple, set)):
        return "sequence"
    if isinstance(body, str):
        return "string"
    return f"{type(body).__name__} scalar"


def _metadata_name(body: dict) -> str:
    meta = body.get("metadata")
    if not isinstance(meta, dict):
        return ""
    name = meta.get("name")
    return str(name).strip() if isinstance(name, (str, int)) else ""


# ---------------------------------------------------------------------------
# Workloads: Deployment / StatefulSet / ReplicaSet
# ---------------------------------------------------------------------------
def _extract_workload(body: dict, doc: _Doc, kind: str, name: str,
                      ctx: _FileCtx, bir: BranchIR,
                      seen: dict[str, Provenance]) -> None:
    resource = f"{kind}/{name}"
    spec = body.get("spec")
    if not isinstance(spec, dict):
        bir.warnings.append(f"{ctx.path}: {resource} has no spec block, skipped")
        return

    # spec.replicas is pod-level, so it always keys off metadata.name even when
    # the pod runs several containers. Its absence is normal (Kubernetes
    # defaults it to 1) and deliberately does not warn: inventing a value the
    # developer never wrote would create a phantom conflict.
    if "replicas" in spec:
        _emit(bir, ctx, seen,
              service=name, knob="replicas", raw_value=spec.get("replicas"),
              line=_key_line(spec, "replicas", doc),
              resource=resource, path="spec.replicas",
              adjustable=_marker_on(spec, "replicas", doc, ctx, bir, resource))

    containers = _containers(spec)
    if containers is None:
        bir.warnings.append(
            f"{ctx.path}: {resource} has no spec.template.spec.containers list, "
            f"no per-container knobs extracted")
        return

    count = len(containers)
    cnames = [
        _container_name(c, i, count, resource, ctx, bir) if isinstance(c, dict) else ""
        for i, c in enumerate(containers)
    ]
    # The workload container keeps the bare service name whatever else the pod
    # runs, so a branch that injects a sidecar still shares every pre-existing
    # variable name with a branch that does not.
    primary = ir.primary_container_index(cnames)
    keys = [
        ir.service_key(name, cnames[i], is_primary=(i == primary))
        if isinstance(c, dict) else ""
        for i, c in enumerate(containers)
    ]

    for idx, container in enumerate(containers):
        if not isinstance(container, dict):
            bir.warnings.append(
                f"{ctx.path}: {resource} containers[{idx}] is not a mapping, skipped")
            continue
        _extract_container_resources(container, doc, idx, keys[idx], resource,
                                     ctx, bir, seen)


def _containers(spec: dict) -> Optional[list]:
    template = spec.get("template")
    if not isinstance(template, dict):
        return None
    pod_spec = template.get("spec")
    if not isinstance(pod_spec, dict):
        return None
    containers = pod_spec.get("containers")
    return containers if isinstance(containers, list) else None


def _container_name(container: dict, idx: int, count: int,
                    resource: str, ctx: _FileCtx, bir: BranchIR) -> str:
    """The container's own name, or its index when it declares none.

    The index fallback is a last resort and only matters beyond one container,
    where `ir.service_key` actually consults it. It is position-dependent, so
    reordering the container list would rename the knob; that is why it warns.
    """
    cname = container.get("name")
    if isinstance(cname, (str, int)) and str(cname).strip():
        return str(cname).strip()
    if count > 1:
        bir.warnings.append(
            f"{ctx.path}: {resource} containers[{idx}] has no name, falling back "
            f"to its position, so reordering the list would rename its knobs")
    return str(idx)


def _extract_container_resources(container: dict, doc: _Doc, idx: int,
                                 service: str, resource: str, ctx: _FileCtx,
                                 bir: BranchIR, seen: dict[str, Provenance]) -> None:
    resources = container.get("resources")
    if resources is None:
        return  # Unset resources are normal: the container is best-effort.
    if not isinstance(resources, dict):
        bir.warnings.append(
            f"{ctx.path}: {resource} containers[{idx}].resources is not a mapping, skipped")
        return

    base = f"spec.template.spec.containers[{idx}].resources"
    for (block, quantity), knob in _RESOURCE_KNOBS.items():
        sub = resources.get(block)
        if not isinstance(sub, dict) or quantity not in sub:
            continue
        _emit(bir, ctx, seen,
              service=service, knob=knob, raw_value=sub.get(quantity),
              line=_key_line(sub, quantity, doc),
              resource=resource, path=f"{base}.{block}.{quantity}",
              adjustable=_marker_on(sub, quantity, doc, ctx, bir, resource))


# ---------------------------------------------------------------------------
# ConfigMaps
# ---------------------------------------------------------------------------
def _extract_configmap(body: dict, doc: _Doc, name: str, ctx: _FileCtx,
                       bir: BranchIR, seen: dict[str, Provenance],
                       workloads: set[str]) -> None:
    resource = f"ConfigMap/{name}"
    data = body.get("data")
    if data is None:
        return
    if not isinstance(data, dict):
        bir.warnings.append(f"{ctx.path}: {resource} data is not a mapping, skipped")
        return

    keys = [(key, knob) for key in list(data.keys())
            if (knob := _knob_for_key(key)) is not None]
    if not keys:
        return  # Most ConfigMap entries are opaque application config.

    service = _configmap_service(name, resource, ctx, bir, workloads)
    for key, knob in keys:
        _emit(bir, ctx, seen,
              service=service, knob=knob, raw_value=data.get(key),
              line=_key_line(data, key, doc),
              resource=resource, path=f"data.{key}",
              adjustable=_marker_on(data, key, doc, ctx, bir, resource))


def _configmap_service(name: str, resource: str, ctx: _FileCtx, bir: BranchIR,
                       workloads: set[str]) -> str:
    """The service a ConfigMap's knobs belong to.

    A ConfigMap carries no reference to the workload it configures, so the
    name is all there is to go on. Taking it verbatim makes the variable name
    hostage to a house style: `redis-cart` and `redis-cart-config` hold the
    same knob but would become two unrelated variables, and the merge would be
    reported clean. A single conventional trailing component is therefore
    dropped, and the guess is stated as a warning.

    Resolving instead through the `envFrom` / `volumes[].configMap` references
    of the branch's Deployments was considered and rejected: a ConfigMap named
    after a dependency is routinely mounted by its consumer, so that rule would
    file `redis-cart`'s connection ceiling under `cartservice`, and would also
    disagree with the Helm extractor, which keys off the values nesting prefix.
    """
    parts = [p for p in _NAME_SPLIT.split(name) if p]
    if len(parts) < 2 or parts[-1].lower() not in _CONFIGMAP_SUFFIXES:
        return name

    service = "-".join(parts[:-1])
    known = " and matches a workload in this branch" if ir.squash(service) in workloads else ""
    bir.warnings.append(
        f"{ctx.path}: {resource} ends in a conventional {parts[-1]!r} suffix, so "
        f"its knobs are attributed to {service!r}{known}; a branch spelling the "
        f"ConfigMap differently still lines up")
    return service


def _knob_for_key(key: Any) -> Optional[str]:
    """Map a ConfigMap key onto a canonical knob, or None if it is not one.

    The vocabulary lives in `ir.knob_for_alias` so that every extractor agrees:
    `maxClients`, `max-clients` and `max_clients` reach `max_clients` here
    exactly as they do in the Helm chart that declares the same knob, and a
    spelling added there is understood here without a second edit. A local copy
    of this table is what let `connectionsPerPod` be dropped on this side while
    Helm happily extracted it.
    """
    if not isinstance(key, (str, int)):
        return None
    return ir.knob_for_alias(key)


# ---------------------------------------------------------------------------
# Emission, line numbers and the adjustability marker
# ---------------------------------------------------------------------------
def _emit(bir: BranchIR, ctx: _FileCtx, seen: dict[str, Provenance], *,
          service: str, knob: str, raw_value: Any, line: int,
          resource: str, path: str, adjustable: bool) -> None:
    name = ir.canonical_name(service, knob)
    raw = "" if raw_value is None else str(raw_value)

    prov = Provenance(file=ctx.path, line=line, branch=ctx.branch,
                      resource=resource, path=path)

    if raw_value is None or not raw.strip():
        bir.warnings.append(f"{prov.render()}: {name} has an empty value, skipped")
        return

    try:
        value = ir.parse_scalar(raw, knob)
    except (TypeError, ValueError):
        # Unresolved template placeholders and typo'd quantities land here.
        bir.warnings.append(
            f"{prov.render()}: cannot parse {raw!r} as {ir.KNOBS.get(knob, 'scalar')} "
            f"for {name}, skipped")
        return

    if name in seen:
        # Two manifests in one branch setting the same knob. The first wins so
        # the branch encodes a single equality per variable; the duplicate is
        # surfaced as a warning rather than silently fused or silently dropped.
        bir.warnings.append(
            f"{prov.render()}: duplicate definition of {name} "
            f"(first seen at {seen[name].render()}), later value {raw!r} ignored")
        return
    seen[name] = prov

    bir.variables.append(IRVar(
        name=name,
        value=value,
        provenance=prov,
        adjustable=Adjustability.ADJUSTABLE if adjustable else Adjustability.FIXED,
        unit=ir.KNOBS.get(knob, ""),
        raw=raw,
    ))


def _key_line(node: Any, key: Any, doc: _Doc) -> int:
    """1-indexed source line of `key` inside a round-trip mapping.

    ruamel's `.lc` is 0-indexed, hence the +1. Returns 0 only when the node
    carries no line info at all, which happens for values synthesised by an
    anchor merge rather than written in the file.
    """
    try:
        pos = node.lc.key(key)
    except (AttributeError, KeyError, TypeError):
        return 0
    if not pos:
        return 0
    return int(pos[0]) + doc.line_offset + 1


def _marker_on(node: Any, key: Any, doc: _Doc, ctx: _FileCtx,
               bir: BranchIR, resource: str) -> bool:
    """True when the value of `key` carries `# merlin:adjustable` inline.

    Round-trip mode hangs an end-of-line comment off the owning mapping's
    comment attribute, keyed by the entry it follows, so that is checked first.
    The raw source line is then checked as a backstop because ruamel re-parents
    a trailing comment to an ancestor node in some layouts; anchoring that
    check to the value's own line keeps a marker elsewhere in the file from
    leaking in.

    The backstop can only attribute a marker to a line, not to a key, so it is
    refused when the line holds more than one key: in a flow mapping such as
    `requests: {cpu: 100m, memory: 64Mi}  # merlin:adjustable` one marker would
    otherwise release both quantities, and releasing a value nobody released is
    the one thing this default exists to prevent.
    """
    line = _key_line(node, key, doc)

    for token in _comment_tokens(node, key):
        text = str(getattr(token, "value", ""))
        if _ADJUSTABLE_MARKER not in text:
            continue
        mark = getattr(token, "start_mark", None)
        if mark is None or line == 0:
            return True
        if int(mark.line) + doc.line_offset + 1 == line:
            return True

    if not (0 < line <= len(ctx.lines)):
        return False
    if _ADJUSTABLE_MARKER not in ctx.lines[line - 1]:
        return False

    sharing = _keys_on_line(node, line, doc)
    if len(sharing) > 1:
        # One warning for the line, not one per key sharing it.
        note = (f"{ctx.path}:{line}: ambiguous {_ADJUSTABLE_MARKER} shared by "
                f"{', '.join(sorted(str(k) for k in sharing))} in {resource}; no "
                f"key owns it, so all of them stay FIXED")
        if note not in bir.warnings:
            bir.warnings.append(note)
        return False
    return True


def _keys_on_line(node: Any, line: int, doc: _Doc) -> list[Any]:
    """Every key of `node` that the source reports on `line`."""
    try:
        keys = list(node.keys())
    except AttributeError:
        return []
    return [k for k in keys if _key_line(node, k, doc) == line]


def _comment_tokens(node: Any, key: Any) -> Iterator[Any]:
    """Flatten the ragged comment structure ruamel attaches to one entry."""
    try:
        entry = node.ca.items.get(key)
    except AttributeError:
        return
    if entry is None:
        return
    stack = list(entry)
    while stack:
        item = stack.pop()
        if item is None:
            continue
        if isinstance(item, list):
            stack.extend(item)
        else:
            yield item
