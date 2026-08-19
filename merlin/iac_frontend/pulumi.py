"""
Pulumi extractor for MERLIN's IaC front-end.
============================================

Pulumi programs are ordinary TypeScript/Python/Go, so there is no manifest to
parse: the value of `spec.replicas` may be computed by a loop, read from a
config bag, or derived from another resource's output. Static source parsing
would therefore recover either nothing or something wrong. This extractor
instead consumes the *resolved resource graph* that `pulumi preview --json`
prints, which is the earliest point at which Pulumi itself has decided what
each property will be.

Two output shapes are supported because they differ across Pulumi versions:

  (a) a JSON Lines stream of engine events, resource inputs at
      event["resourcePreEvent"]["metadata"]["new"]["inputs"];
  (b) a single JSON object with a top-level "steps" array, resource inputs at
      step["newState"]["inputs"].

The shape is auto-detected, so callers never have to say which they captured.

Correctness hazard: during a preview any property computed from another
resource's output is *unknown*, and Pulumi renders it as the sentinel string
"04da6b54-80e4-46f7-96ec-b56ff0331ba9" (or "output<...>" in some renderings).
Those properties are skipped with a warning rather than coerced, because
float("04da6b54-...") either raises or, worse for a numeric-looking sentinel,
would hand the solver a fabricated value.

Naming: the service component of every variable comes from `ir.service_key`,
the one rule shared by all four extractors. It is deliberately NOT computed
here. An earlier version picked a "primary" container, falling back to index 0
when no container was named after the service, which made the plain knob names
depend on the order Istio happened to inject its sidecar in, and disagreed with
the Kubernetes extractor on the same workload. Both failures show up as a
merge that looks clean because the two branches share no variable names.

Author: Sourav Das
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..smt_conflict_detector import Adjustability

from .ir import (
    KNOBS,
    BranchIR,
    IRVar,
    Provenance,
    canonical_name,
    parse_scalar,
    primary_container_index,
    service_key,
)

SOURCE = "pulumi"

# The engine's unknown-value placeholder. The UUID is a Pulumi constant, not a
# per-run value; the "output<T>" forms appear in some diff renderings.
_UNKNOWN_SENTINEL = "04da6b54-80e4-46f7-96ec-b56ff0331ba9"
_UNKNOWN_LITERALS = frozenset({_UNKNOWN_SENTINEL, "output<string>"})

# A resource carrying this annotation has been explicitly released by its
# author for MERLIN to retune. Absence means FIXED: never silently move a
# value nobody opted in.
ADJUSTABLE_ANNOTATION = "merlin:adjustable"
_ADJUSTABLE_TRUE = frozenset({"true"})

# What errors="replace" leaves behind where a byte could not be decoded.
_REPLACEMENT_CHAR = "�"

# Workload kinds and where the pod spec sits inside `inputs`, relative to the
# resource root. The Pulumi input object mirrors the Kubernetes manifest
# exactly, so these are also the provenance paths a manifest extractor emits.
_POD_SPEC_PATH: dict[str, tuple[str, ...]] = {
    "Pod": ("spec",),
    "Deployment": ("spec", "template", "spec"),
    "StatefulSet": ("spec", "template", "spec"),
    "ReplicaSet": ("spec", "template", "spec"),
    "ReplicationController": ("spec", "template", "spec"),
    "DaemonSet": ("spec", "template", "spec"),
    "Job": ("spec", "template", "spec"),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
}

# Kinds that actually carry spec.replicas.
_REPLICA_KINDS = frozenset({"Deployment", "StatefulSet", "ReplicaSet",
                            "ReplicationController"})

# (resources block, quantity) -> canonical knob suffix.
_RESOURCE_KNOB: dict[tuple[str, str], str] = {
    ("requests", "cpu"): "cpu_req",
    ("limits", "cpu"): "cpu_lim",
    ("requests", "memory"): "mem_req",
    ("limits", "memory"): "mem_lim",
}


@dataclass
class _Resource:
    """One previewed resource, normalized across both output shapes."""
    urn: str
    type_token: str
    inputs: Any
    origin: str = ""        # where in the capture it came from, for warnings


@dataclass
class _Ctx:
    """Extraction context threaded through the walkers."""
    bir: BranchIR
    file: str
    branch: str
    _seen: set[str] = field(default_factory=set)

    def warn(self, msg: str) -> None:
        # Every message names its URN and property path, so an exact repeat
        # carries no new information; one unknown `spec` would otherwise warn
        # once per knob that lives under it.
        if msg not in self._seen:
            self._seen.add(msg)
            self.bir.warnings.append(msg)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def extract(path: str, branch: str) -> BranchIR:
    """Extract one branch's IR from a captured `pulumi preview --json` file.

    Never raises: an unreadable, empty, corrupt or unrecognized capture yields
    a BranchIR with warnings and no variables. The bytes are decoded with
    errors="replace" rather than strictly, because a capture killed part way
    through a multi-byte character is a routine CI artefact and decoding it
    strictly used to abort the whole multi-branch run with a UnicodeDecodeError.
    """
    bir = BranchIR(branch=branch, source=SOURCE)
    ctx = _Ctx(bir=bir, file=path, branch=branch)

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        detail = getattr(exc, "strerror", None) or exc
        ctx.warn(f"{path}: cannot read pulumi preview capture ({detail})")
        return bir

    _note_decode_damage(text, ctx)
    _extract_text(text, ctx)
    return bir


def extract_from_cli(project_dir: str, branch: str, timeout: float = 300.0) -> BranchIR:
    """Run `pulumi preview --json` in `project_dir` and extract from its output.

    For live checkouts. The captured stdout goes through exactly the parsing
    path `extract` uses, so neither entry point can drift from the other. A
    missing pulumi CLI, a failed login, or a program that does not compile is
    reported as a warning, not an exception, so a multi-branch run is never
    aborted by one unbuildable branch.
    """
    bir = BranchIR(branch=branch, source=SOURCE)
    label = os.path.join(project_dir, "<pulumi preview --json>")
    ctx = _Ctx(bir=bir, file=label, branch=branch)

    try:
        proc = subprocess.run(
            ["pulumi", "preview", "--json"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            # Decode leniently for the same reason `extract` does: a preview
            # that dies mid character, or a provider that logs a byte string,
            # must not take the whole multi-branch run down with it.
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        # Raised both for a missing binary and for a missing cwd; tell them apart.
        if not os.path.isdir(project_dir):
            ctx.warn(f"{label}: project directory does not exist; no resources extracted")
        else:
            ctx.warn(f"{label}: pulumi CLI not found on PATH; no resources extracted")
        return bir
    except NotADirectoryError:
        ctx.warn(f"{label}: project path is not a directory; no resources extracted")
        return bir
    except OSError as exc:
        ctx.warn(f"{label}: could not run pulumi preview ({exc})")
        return bir
    except UnicodeDecodeError as exc:
        # Unreachable while errors="replace" is set above, and kept anyway so a
        # future edit to the decoding arguments cannot resurrect the crash.
        ctx.warn(f"{label}: pulumi preview output is not decodable ({exc})")
        return bir
    except subprocess.TimeoutExpired:
        ctx.warn(f"{label}: pulumi preview timed out after {timeout:g}s")
        return bir

    if proc.returncode != 0:
        # Keep going: the engine often emits usable events before failing on a
        # later resource, and a partial graph still beats no graph.
        detail = (proc.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else "no stderr"
        ctx.warn(f"{label}: pulumi preview exited {proc.returncode} ({tail})")

    text = proc.stdout or ""
    _note_decode_damage(text, ctx)
    _extract_text(text, ctx)
    return bir


# ---------------------------------------------------------------------------
# Shape detection and record loading
# ---------------------------------------------------------------------------
def _note_decode_damage(text: str, ctx: _Ctx) -> None:
    """Disclose that the capture was not valid UTF-8.

    Reading with errors="replace" keeps a corrupt capture from aborting the
    run, but it must not do so silently: the records around the damage will
    fail to parse and the branch will look thinner than it is.
    """
    damaged = text.count(_REPLACEMENT_CHAR)
    if damaged:
        ctx.warn(f"{ctx.file}: capture is not valid UTF-8; {damaged} byte(s) "
                 "replaced with U+FFFD, records containing them will not parse")


def _extract_text(text: str, ctx: _Ctx) -> None:
    # A public extractor must never abort a multi-branch run, and the reachable
    # failures below (json.loads raising RecursionError on a pathologically
    # nested capture, say) are not worth enumerating one by one. Whatever was
    # already recovered stays in `ctx.bir`; the rest becomes a loud warning.
    try:
        for res in _load_resources(text, ctx):
            _extract_resource(res, ctx)
    except Exception as exc:                            # noqa: BLE001
        ctx.warn(f"{ctx.file}: unexpected {exc.__class__.__name__} while reading "
                 f"the capture ({exc}); extraction stopped early")


def _load_resources(text: str, ctx: _Ctx) -> list[_Resource]:
    """Detect shape (a) or (b) and return the previewed resources."""
    if not text.strip():
        ctx.warn(f"{ctx.file}: empty pulumi preview output")
        return []

    doc: Any = None
    parsed = False
    try:
        doc = json.loads(text)
        parsed = True
    except json.JSONDecodeError:
        # Expected for shape (a): a stream of objects is not one document.
        pass

    if parsed:
        if isinstance(doc, dict) and "steps" in doc:
            steps = doc.get("steps")
            if not isinstance(steps, list):
                ctx.warn(f"{ctx.file}: 'steps' is {type(steps).__name__}, expected a list")
                return []
            return _from_steps(steps, ctx)
        if isinstance(doc, list):
            return _from_events(doc, ctx)
        if isinstance(doc, dict):
            return _from_events([doc], ctx)
        ctx.warn(f"{ctx.file}: top-level JSON is {type(doc).__name__}, "
                 "expected an object with 'steps' or an engine event stream")
        return []

    events: list[Any] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError as exc:
            ctx.warn(f"{ctx.file}:{lineno}: skipped unparsable JSON Lines record ({exc.msg})")
    if not events:
        ctx.warn(f"{ctx.file}: no parsable JSON Lines records found")
    return _from_events(events, ctx)


def _from_events(events: list[Any], ctx: _Ctx) -> list[_Resource]:
    """Shape (a): engine events carrying resourcePreEvent.metadata.new.inputs."""
    out: list[_Resource] = []
    carriers = 0
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        # The key's mere presence is the "this really is a preview" signal, so
        # a malformed record still counts: it means the capture is the right
        # kind of file, which is what the warning below is about.
        if "resourcePreEvent" in ev:
            carriers += 1
        pre = ev.get("resourcePreEvent")
        if not isinstance(pre, dict):
            continue                      # preludeEvent, diagnostic, summary...
        meta = pre.get("metadata")
        if not isinstance(meta, dict):
            ctx.warn(f"{ctx.file}: resourcePreEvent #{idx + 1} has no metadata object")
            continue
        new = meta.get("new")
        if not isinstance(new, dict):
            continue                      # deletes have no new state; normal
        out.append(_Resource(
            urn=_as_text(meta.get("urn")) or _as_text(new.get("urn")),
            type_token=_as_text(meta.get("type")) or _as_text(new.get("type")),
            inputs=new.get("inputs"),
            origin=f"resourcePreEvent #{idx + 1}",
        ))

    if carriers == 0:
        # Valid JSON that is not a preview used to produce a completely silent
        # empty BranchIR, so a branch pointed at (say) package.json contributed
        # nothing and every conflict involving it was quietly missed. An empty
        # branch is only trustworthy if it is announced.
        ctx.warn(f"{ctx.file}: no resourcePreEvent records found in "
                 f"{len(events)} JSON record(s); this does not look like a "
                 "'pulumi preview --json' capture")
    return out


def _from_steps(steps: list[Any], ctx: _Ctx) -> list[_Resource]:
    """Shape (b): a single object whose 'steps' carry newState.inputs."""
    out: list[_Resource] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            ctx.warn(f"{ctx.file}: step #{idx + 1} is not an object")
            continue
        new = step.get("newState")
        if not isinstance(new, dict):
            continue                      # delete steps carry only oldState
        out.append(_Resource(
            urn=_as_text(new.get("urn")) or _as_text(step.get("urn")),
            type_token=_as_text(new.get("type")) or _as_text(step.get("type")),
            inputs=new.get("inputs"),
            origin=f"step #{idx + 1}",
        ))

    if not out:
        # A preview of nothing but deletions legitimately lands here, so this
        # is a disclosure rather than an error; the alternative is an empty
        # branch that nobody can tell apart from a wrongly captured one.
        ctx.warn(f"{ctx.file}: 'steps' contained {len(steps)} record(s) but no "
                 "newState; no resources extracted")
    return out


# ---------------------------------------------------------------------------
# Resource -> IRVars
# ---------------------------------------------------------------------------
def _extract_resource(res: _Resource, ctx: _Ctx) -> None:
    kind = _kind_of(res.type_token)
    if kind is None:
        return                            # providers, stacks, non-workloads

    if not isinstance(res.inputs, dict):
        where = res.urn or f"{res.origin} ({res.type_token})"
        ctx.warn(f"{ctx.file}: {where} has no inputs object "
                 f"(got {type(res.inputs).__name__})")
        return

    metadata = res.inputs.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}

    service = _service_name(metadata, res, ctx)
    if not service:
        ctx.warn(f"{ctx.file}: {res.origin} ({res.type_token}) has neither "
                 "metadata.name nor a usable URN; resource skipped")
        return

    adjustable = _adjustability(res.inputs, metadata, kind)

    if kind in _REPLICA_KINDS:
        spec = res.inputs.get("spec")
        if _is_unknown(spec):
            _warn_unknown(ctx, res, "spec")
        elif isinstance(spec, dict) and "replicas" in spec:
            _add_var(ctx, res, service, "replicas", spec["replicas"],
                     "spec.replicas", adjustable)

    pod_path = _POD_SPEC_PATH[kind]
    pod_spec = _navigate(res.inputs, pod_path,
                         lambda p: _warn_unknown(ctx, res, p))
    if not isinstance(pod_spec, dict):
        return
    prefix = ".".join(pod_path)

    containers = pod_spec.get("containers")
    if _is_unknown(containers):
        _warn_unknown(ctx, res, f"{prefix}.containers")
        return
    if not isinstance(containers, list):
        # A pod spec with no container list is not valid Kubernetes, so this is
        # a damaged capture rather than a resource that simply has no knobs.
        # Dropping it silently would understate the branch. (A resource with no
        # pod spec at all is a different, normal case and returns above.)
        detail = ("is missing" if containers is None
                  else f"is {type(containers).__name__}, expected a list")
        ctx.warn(f"{ctx.file}: {res.urn}: {prefix}.containers {detail}; "
                 "no per-container knobs extracted")
        return

    count = len(containers)

    # Resolve names first, then the primary container, so that the workload
    # container keeps the bare service name no matter what else the pod runs.
    # The rule lives in ir.primary_container_index / ir.service_key and is NOT
    # reimplemented here: every past divergence from the Kubernetes extractor
    # came from this module inventing its own qualifier.
    cnames = [
        _as_text(c.get("name")) if isinstance(c, dict) and not _is_unknown(c) else ""
        for c in containers
    ]
    primary = primary_container_index(cnames)

    for i, container in enumerate(containers):
        if _is_unknown(container):
            _warn_unknown(ctx, res, f"{prefix}.containers[{i}]")
            continue
        if not isinstance(container, dict):
            continue

        # One knob name per (service, container, knob), so a sidecar cannot
        # silently overwrite the app container's limits.
        cname = cnames[i]
        if not cname:
            cname = str(i)
            if count > 1 and i != primary:
                ctx.warn(f"{ctx.file}: {res.urn}: {prefix}.containers[{i}] has "
                         f"no name; keying its knobs positionally as "
                         f"'{service_key(service, cname, is_primary=False)}', "
                         "which does not survive a reordering of the container list")
        svc = service_key(service, cname, is_primary=(i == primary))

        resources = container.get("resources")
        cpath = f"{prefix}.containers[{i}].resources"
        if _is_unknown(resources):
            _warn_unknown(ctx, res, cpath)
            continue
        if not isinstance(resources, dict):
            continue

        # Blocks outside quantities so an unknown `requests` warns once, not
        # once per quantity we would have looked for inside it.
        for block in ("requests", "limits"):
            values = resources.get(block)
            if _is_unknown(values):
                _warn_unknown(ctx, res, f"{cpath}.{block}")
                continue
            if not isinstance(values, dict):
                continue
            for quantity in ("cpu", "memory"):
                if quantity not in values:
                    continue
                _add_var(ctx, res, svc, _RESOURCE_KNOB[(block, quantity)],
                         values[quantity], f"{cpath}.{block}.{quantity}",
                         adjustable)


def _add_var(ctx: _Ctx, res: _Resource, service: str, knob: str, raw: Any,
             path: str, adjustable: Adjustability) -> None:
    """Normalize one property into an IRVar, or warn and drop it."""
    if _is_unknown(raw):
        _warn_unknown(ctx, res, path)
        return
    if isinstance(raw, bool):
        # float(True) is 1.0, which would look like a real replica count.
        ctx.warn(f"{ctx.file}: {res.urn}: {path} is boolean {raw!r}, expected a quantity")
        return
    if raw is None or isinstance(raw, (list, dict)):
        ctx.warn(f"{ctx.file}: {res.urn}: {path} is {type(raw).__name__}, expected a quantity")
        return

    try:
        value = parse_scalar(raw, knob)
    except (TypeError, ValueError):
        ctx.warn(f"{ctx.file}: {res.urn}: {path} = {raw!r} is not a parsable quantity")
        return

    if not math.isfinite(value):
        # Reachable two ways: json.loads accepts the non-standard NaN and
        # Infinity literals, and any quantity past the float range ('1e999',
        # or a JSON 1e400) overflows to inf. Either one reaches Z3 as an
        # unprintable numeral and fails the whole run with 'parser error', so
        # it is dropped here for the same reason the unknown sentinel is.
        ctx.warn(f"{ctx.file}: {res.urn}: {path} = {raw!r} is not a finite "
                 f"quantity ({value}), skipped")
        return

    name = canonical_name(service, knob)
    clash = next((v for v in ctx.bir.variables if v.name == name), None)
    if clash is not None:
        # Two resources in one branch mapping to one knob (same metadata.name
        # in two namespaces, say) would make the branch self-contradictory and
        # the solver would report a conflict that no developer authored.
        ctx.warn(f"{ctx.file}: {res.urn}: duplicate definition of '{name}' "
                 f"(keeping {clash.raw!r} from {clash.provenance.resource}, "
                 f"dropping {str(raw)!r})")
        return

    ctx.bir.variables.append(IRVar(
        name=name,
        value=value,
        # line=0 is deliberate and not a gap in the parser: a resolved graph
        # has no source line, and the byte offset of the event inside the
        # capture points at generated JSON, not at any line of the developer's
        # TypeScript/Python. Citing it would produce a confidently wrong
        # file:line. Provenance.resource carries the URN instead, which is the
        # identifier Pulumi users actually navigate by.
        provenance=Provenance(
            file=ctx.file,
            line=0,
            branch=ctx.branch,
            resource=res.urn,
            path=path,
        ),
        adjustable=adjustable,
        unit=KNOBS.get(knob, ""),
        raw=str(raw),
    ))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_unknown(value: Any) -> bool:
    """True for a preview placeholder standing in for an unresolved output."""
    if not isinstance(value, str):
        return False
    if value in _UNKNOWN_LITERALS:
        return True
    # "output<number>", "output<bool>", ... in some renderings.
    return value.startswith("output<") and value.endswith(">")


def _warn_unknown(ctx: _Ctx, res: _Resource, path: str) -> None:
    ctx.warn(f"{ctx.file}: {res.urn}: unknown preview value at '{path}' "
             "skipped (computed from another resource's output)")


def _as_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _kind_of(type_token: str) -> Optional[str]:
    """Map a Pulumi type token to a supported Kubernetes workload kind.

    'kubernetes:apps/v1:Deployment' -> 'Deployment'. Anything else (providers,
    the stack resource, non-Kubernetes clouds) returns None and is skipped
    silently: a preview lists dozens of them and warning on each is noise.
    """
    parts = type_token.split(":")
    if len(parts) < 3 or parts[0] != "kubernetes":
        return None
    kind = parts[-1]
    return kind if kind in _POD_SPEC_PATH else None


def _service_name(metadata: dict, res: _Resource, ctx: _Ctx) -> str:
    """Prefer metadata.name over the URN's name portion.

    The URN carries the *Pulumi logical* name, which two branches are free to
    spell differently for the same workload ('cart' vs 'cart-deployment').
    metadata.name is the Kubernetes object name, so it is what makes knob names
    line up across branches and with the manifest extractors.

    Falling back to the URN is therefore a downgrade, and it always warns.
    Omitting metadata.name and letting Pulumi auto-name the object is the
    idiomatic style, so this is a frequent path, not a corner case; leaving it
    silent meant the two spellings produced two variable names and the merge
    looked clean.
    """
    name = metadata.get("name")
    if _is_unknown(name):
        _warn_unknown(ctx, res, "metadata.name")
    elif _as_text(name):
        return _as_text(name)

    # 'urn:pulumi:<stack>::<project>::<type>::<name>'
    derived = _as_text(res.urn.split("::")[-1]) if res.urn else ""
    if derived:
        ctx.warn(f"{ctx.file}: {res.urn}: no usable metadata.name; keying knobs "
                 f"on the Pulumi logical name '{derived}', which another branch "
                 "is free to spell differently for the same workload")
    return derived


def _adjustability(inputs: dict, metadata: dict, kind: str) -> Adjustability:
    """FIXED unless the author explicitly opted the resource in.

    Checked in order: the Kubernetes annotation MERLIN documents, then Pulumi
    resource tags (used by providers with no metadata block), then the pod
    template annotations (where a Deployment author often puts pod-scoped
    settings).
    """
    sources: list[Any] = [metadata.get("annotations"), inputs.get("tags")]
    template_meta = _navigate(inputs, _POD_SPEC_PATH[kind][:-1] + ("metadata",),
                              lambda _p: None)
    if isinstance(template_meta, dict):
        sources.append(template_meta.get("annotations"))

    for bag in sources:
        if not isinstance(bag, dict):
            continue
        flag = bag.get(ADJUSTABLE_ANNOTATION)
        if flag is True:
            return Adjustability.ADJUSTABLE
        if isinstance(flag, str) and flag.strip().lower() in _ADJUSTABLE_TRUE:
            return Adjustability.ADJUSTABLE
    return Adjustability.FIXED


def _navigate(node: Any, keys: tuple[str, ...],
              on_unknown: Callable[[str], None]) -> Any:
    """Walk a nested dict path, stopping at a missing or unknown node."""
    cur = node
    walked: list[str] = []
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
        walked.append(key)
        if cur is None:
            return None
        if _is_unknown(cur):
            on_unknown(".".join(walked))
            return None
    return cur
