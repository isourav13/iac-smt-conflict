"""
Helm values extractor for MERLIN's IaC front-end.
=================================================

Reads one chart directory and emits a `BranchIR`. A Helm chart carries its
tunable surface in `values.yaml` plus a stack of environment overlays
(`values-dev.yaml`, `values-prod.yaml`, ...) that Helm composes with a deep
merge, later file winning. This extractor reproduces that composition on the
scalar leaves it cares about, so the value it reports is the value the cluster
would actually receive. Overlays are ordered naturally rather than
lexicographically, so `values-9.yaml` is applied before `values-10.yaml`.

Four decisions matter enough to state up front, because the solver depends on
all four:

1. *Naming.* Every variable is built with `ir.service_key` followed by
   `ir.canonical_name`, from a knob resolved through `ir.knob_for_alias`.
   Nothing about the name may depend on an incidental detail: not the spelling
   of the source key (`maxClients`, `max-clients` and `maxclients` are one
   knob), not its letter case, and not the name of the directory the chart
   happens to sit in. Two branches editing the same logical knob must produce
   byte-identical names or the detector sees unrelated variables and reports no
   conflict, which is the worst failure this tool can have.

2. *Chart identity.* The service of a flat chart is the `name` field of
   `Chart.yaml`, not the directory basename, because a checkout may rename the
   directory and because the Kubernetes objects the chart renders carry the
   chart name, not the path. The basename is only a fallback, and it warns.

3. *What counts as a service.* A top-level values key names a service when it
   names a declared dependency in `Chart.yaml` or a chart vendored under
   `charts/`. Anything else (`global`, a `defaults:` anchor block, a Bitnami
   style `master:` component) is a component of this chart and is qualified
   with the chart name, so two unrelated charts that both use `master:` cannot
   collide on one variable. When a chart declares no subcharts at all the
   nesting is ambiguous, and the extractor keeps the historical reading of
   top-level keys as service names (which is what the Online Boutique chart
   does) and warns that it made that assumption.

4. *Adjustability.* FIXED is the default, exactly as in the Kubernetes,
   Terraform and Pulumi extractors: MERLIN must never silently move a value
   somebody released. ADJUSTABLE requires the positive signal
   `# merlin:adjustable` at the end of the value's own line, which ruamel's
   round-trip mode preserves. Being a chart default is NOT such a signal;
   treating it as one made rewritability depend on which branch `ir.lower()`
   happened to visit first. Which file supplied the winning value is still
   recorded, in `Provenance.file`, where it is informative without being
   load-bearing.

Templates are deliberately not rendered. `values.yaml` is the developer-facing
contract and is what branches actually diff against, and rendering would demand
a release name, cluster capabilities and a working Helm binary. The cost is
that `{{ if }}` guards inside `templates/` produce no `IRConditional`, so this
extractor emits variables only.

Author: Sourav Das
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

from ruamel.yaml import YAML

from ..smt_conflict_detector import Adjustability

from . import ir
from .ir import BranchIR, IRVar, Provenance

SOURCE = "helm"

# The only positive adjustability signal a values file can carry. Kept
# identical to the Kubernetes extractor's marker on purpose: a developer should
# not have to remember which ecosystem they are annotating.
_ADJUSTABLE_MARKER = "# merlin:adjustable"

# Structural three-segment tails, compared in squashed form. These cannot go
# through the flat alias table because the knob is spread over three keys.
_RESOURCE_TAILS: dict[tuple[str, str, str], str] = {
    ("resources", "requests", "cpu"): "cpu_req",
    ("resources", "requests", "memory"): "mem_req",
    ("resources", "limits", "cpu"): "cpu_lim",
    ("resources", "limits", "memory"): "mem_lim",
}

# Longest tail wins, so `resources.requests.cpu` is matched before `requests.cpu`
# or a bare `cpu` could be.
_MAX_TAIL = 3

# Reserved Helm key that is never a service, whatever else the chart declares.
_GLOBAL_KEY = "global"


@dataclass
class _FileCtx:
    """One values file: how to cite it, and its raw text for the marker scan."""
    display: str
    lines: list[str]


@dataclass
class _Leaf:
    """One scalar leaf of a values document, with its source line.

    `raw` is the text the developer wrote and is what citations show; it is
    None for an explicit YAML null, which Helm reads as "delete this key"
    rather than as a value. `resolved` is what ruamel made of that text and is
    what gets parsed into a number, so an octal or exponent literal still
    converts even though the citation shows the original spelling.
    """
    path: tuple[str, ...]
    raw: Optional[str]
    resolved: Optional[str]
    line: int
    adjustable: bool = False


@dataclass
class _Record:
    """A knob assignment found in one file, before naming."""
    workload: str
    component: str
    knob: str
    leaf: _Leaf
    ctx: _FileCtx
    # Whether `component` names a separately deployable unit (a declared
    # subchart) rather than mere nesting inside one workload's own values.
    # Only the former earns a qualified variable name; `postgres.master.
    # replicaCount` is one workload's replica count, not a component's.
    distinct_unit: bool = False


@dataclass
class _Winner:
    """The file that currently supplies a canonical knob's value."""
    service: str
    knob: str
    raw: str
    resolved: str
    line: int
    file: str
    path: str
    adjustable: bool = False


@dataclass
class _Chart:
    """Chart identity as declared, not as filed away on disk."""
    name: str
    subcharts: set[str] = field(default_factory=set)


def extract(path: str, branch: str) -> BranchIR:
    """Extract the merged values of the Helm chart at `path` for `branch`.

    Never raises: a missing directory, an unreadable or unparseable file, a
    values document that is not a mapping and a quantity that is not a number
    are all recorded in `BranchIR.warnings`, and extraction continues with
    whatever else the branch contains.
    """
    out = BranchIR(branch=branch, source=SOURCE)

    chart_dir = os.path.abspath(path)
    if not os.path.isdir(chart_dir):
        out.warnings.append(f"{path}: not a chart directory, nothing extracted")
        return out

    chart = _chart_identity(chart_dir, path, out)

    files = _values_files(chart_dir, path, out)
    if not files:
        out.warnings.append(f"{path}: no values.yaml or values-*.yaml overlay found")
        return out

    records = _collect(files, chart, path, out)
    winners = _compose(records, out)

    for name in sorted(winners):
        w = winners[name]
        try:
            value = ir.parse_scalar(w.resolved, w.knob)
        except (TypeError, ValueError):
            out.warnings.append(
                f"{w.file}:{w.line}: {w.path} = {w.raw!r} is not a numeric quantity, skipped"
            )
            continue
        out.variables.append(
            IRVar(
                name=name,
                value=value,
                provenance=Provenance(
                    file=w.file,
                    line=w.line,
                    branch=branch,
                    resource=f"{chart.name}/{w.service}",
                    path=w.path,
                ),
                adjustable=(
                    Adjustability.ADJUSTABLE if w.adjustable else Adjustability.FIXED
                ),
                unit=ir.KNOBS.get(w.knob, ""),
                raw=w.raw,
            )
        )

    return out


# ---------------------------------------------------------------------------
# Chart identity
# ---------------------------------------------------------------------------
def _chart_identity(chart_dir: str, display_root: str, out: BranchIR) -> _Chart:
    """Read `Chart.yaml` for the chart name and its declared subcharts.

    The directory basename is a fallback only. Charts are routinely vendored,
    unpacked or renamed on checkout, and a variable name that moves with the
    directory matches nothing the Kubernetes extractor produces for the same
    service.
    """
    fallback = os.path.basename(chart_dir)
    subcharts = _vendored_subcharts(chart_dir)

    real = next(
        (
            os.path.join(chart_dir, n)
            for n in ("Chart.yaml", "Chart.yml")
            if os.path.isfile(os.path.join(chart_dir, n))
        ),
        None,
    )
    if real is None:
        out.warnings.append(
            f"{display_root}: no Chart.yaml, using the directory name "
            f"{fallback!r} as the chart name"
        )
        return _Chart(name=fallback, subcharts=subcharts)

    display = os.path.join(display_root, os.path.basename(real))
    ok, doc, _ = _load(real, display, out)
    if not ok or not isinstance(doc, dict):
        if ok:
            out.warnings.append(
                f"{display}: top level is not a mapping, using the directory "
                f"name {fallback!r} as the chart name"
            )
        return _Chart(name=fallback, subcharts=subcharts)

    for dep in doc.get("dependencies") or []:
        if not isinstance(dep, dict):
            continue
        for key in ("alias", "name"):
            value = dep.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                subcharts.add(ir.squash(value))

    name = doc.get("name")
    if not isinstance(name, (str, int)) or not str(name).strip():
        out.warnings.append(
            f"{display}: no name field, using the directory name "
            f"{fallback!r} as the chart name"
        )
        return _Chart(name=fallback, subcharts=subcharts)

    return _Chart(name=str(name).strip(), subcharts=subcharts)


def _vendored_subcharts(chart_dir: str) -> set[str]:
    """Squashed names of charts unpacked under `charts/`.

    Helm 3 does not require a vendored subchart to be listed in
    `dependencies`, so the directory listing is a second, independent signal
    that a top-level values key names a service.
    """
    charts = os.path.join(chart_dir, "charts")
    if not os.path.isdir(charts):
        return set()
    try:
        entries = os.listdir(charts)
    except OSError:
        return set()
    return {
        ir.squash(e)
        for e in entries
        if os.path.isdir(os.path.join(charts, e)) and not e.startswith(".")
    }


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------
def _values_files(
    chart_dir: str, display_root: str, out: BranchIR
) -> list[tuple[str, str, bool]]:
    """Return (display path, real path, is_overlay) in Helm merge order.

    `values.yaml` first, then every `values-*.yaml` overlay in natural filename
    order, so `values-9.yaml` precedes `values-10.yaml` rather than following
    it. Display paths are rebuilt from the caller's `path` so warnings and
    provenance quote the directory the caller actually named.
    """
    found: list[tuple[str, str, bool]] = []

    base = next(
        (
            n
            for n in ("values.yaml", "values.yml")
            if os.path.isfile(os.path.join(chart_dir, n))
        ),
        None,
    )
    if base:
        found.append((os.path.join(display_root, base), os.path.join(chart_dir, base), False))

    escaped = glob.escape(chart_dir)
    overlays = set(glob.glob(os.path.join(escaped, "values-*.yaml")))
    overlays |= set(glob.glob(os.path.join(escaped, "values-*.yml")))
    for real in sorted(overlays, key=lambda p: _natural_key(os.path.basename(p))):
        name = os.path.basename(real)
        found.append((os.path.join(display_root, name), real, True))

    # Only worth reporting when overlays exist. With no values file at all the
    # caller emits its own, less confusing warning.
    if not base and overlays:
        out.warnings.append(
            f"{display_root}: no values.yaml, every knob comes from an overlay"
        )

    return found


def _natural_key(name: str) -> list:
    """Sort key that compares digit runs numerically: values-9 < values-10."""
    return [
        int(token) if token.isdigit() else token
        for token in re.split(r"(\d+)", name.lower())
    ]


def _load(real: str, display: str, out: BranchIR) -> tuple[bool, Any, list[str]]:
    """Parse one YAML file, warning instead of raising on anything bad.

    Returns (parsed_ok, document, source lines). `parsed_ok` is True with a
    None document for a file that is empty or holds only comments, which is a
    different condition from a parse failure and gets a different warning.
    """
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    try:
        with open(real, "r", encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        out.warnings.append(
            f"{display}: unreadable ({exc.__class__.__name__}: {exc}), skipped"
        )
        return False, None, []
    try:
        return True, yaml.load(text), text.splitlines()
    except Exception as exc:  # ruamel raises several unrelated error types
        detail = " ".join(str(exc).split())[:200]
        out.warnings.append(f"{display}: unparseable ({detail}), skipped")
        return False, None, []


# ---------------------------------------------------------------------------
# Reading the values stack
# ---------------------------------------------------------------------------
def _collect(
    files: list[tuple[str, str, bool]],
    chart: _Chart,
    display_root: str,
    out: BranchIR,
) -> list[_Record]:
    """Every knob assignment in the stack, in merge order."""
    records: list[_Record] = []
    assumed = False        # warn at most once about undeclared nesting
    strangers: set[str] = set()

    for display, real, _is_overlay in files:
        ok, doc, lines = _load(real, display, out)
        if not ok:
            continue
        if doc is None:
            out.warnings.append(f"{display}: empty document, no values")
            continue
        if not isinstance(doc, dict):
            out.warnings.append(
                f"{display}: top level is {type(doc).__name__}, expected a mapping, skipped"
            )
            continue

        ctx = _FileCtx(display=display, lines=lines)
        anchored = _anchored_keys(doc)
        leaves: list[_Leaf] = []
        _flatten(doc, (), leaves, lines)

        for leaf in leaves:
            match = _match_knob(leaf.path)
            if match is None:
                continue
            knob, prefix = match
            workload, component, note = _resolve_service(prefix, chart, anchored)

            if note == "assumed" and not assumed:
                assumed = True
                out.warnings.append(
                    f"{display_root}: no subcharts are declared in Chart.yaml or "
                    f"vendored under charts/, so top-level values keys are read "
                    f"as service names"
                )
            elif note in ("stranger", "anchor") and prefix[0] not in strangers:
                strangers.add(prefix[0])
                reason = ("defines a YAML anchor" if note == "anchor"
                          else "is not a declared subchart")
                out.warnings.append(
                    f"{display_root}: values key {prefix[0]!r} {reason}, treating "
                    f"it as a component of chart {chart.name!r}"
                )

            # A component is a candidate deployable unit when it is a single
            # top-level key of the chart's values (a declared subchart, or a
            # `master:`/`replica:` style split), as opposed to a path deeper
            # inside one workload's own values. Whether it actually earns a
            # qualified name is decided in `_compose`, which only qualifies
            # components that genuinely contend for the same knob.
            records.append(
                _Record(workload=workload, component=component, knob=knob,
                        leaf=leaf, ctx=ctx,
                        distinct_unit=bool(component) and "." not in component)
            )

    return records


def _resolve_service(prefix: tuple[str, ...], chart: _Chart,
                     anchored: set[str]) -> tuple[str, str, str]:
    """Split a key prefix into (workload, component, note).

    The note tells the caller which assumption was used, so it can warn once
    rather than once per key.
    """
    if not prefix:
        return chart.name, "", ""
    head = ir.squash(prefix[0])
    if head == _GLOBAL_KEY:
        # Reserved by Helm for values shared across subcharts, never a service.
        return chart.name, ".".join(prefix), ""
    if head in chart.subcharts:
        return prefix[0], ".".join(prefix[1:]), ""
    if head in anchored:
        # A block carrying a YAML anchor is a template other keys merge in, not
        # a workload. Left as a service it would collide with the identically
        # named `defaults:`/`common:` block of every other chart.
        return chart.name, ".".join(prefix), "anchor"
    if chart.subcharts:
        return chart.name, ".".join(prefix), "stranger"
    return prefix[0], ".".join(prefix[1:]), "assumed"


def _anchored_keys(doc: dict) -> set[str]:
    """Squashed top-level keys whose value defines a YAML anchor."""
    out: set[str] = set()
    for key, value in doc.items():
        anchor = getattr(getattr(value, "anchor", None), "value", None)
        if anchor:
            out.add(ir.squash(key))
    return out


def _compose(records: list[_Record], out: BranchIR) -> dict[str, _Winner]:
    """Apply the merge in order and return the winning assignment per name."""
    # `ir.service_key` owns the qualification rule so every ecosystem agrees.
    #
    # A component is qualified only when leaving it unqualified would make two
    # *distinct deployable units* of one workload claim the same variable, as
    # `master:` and `replica:` do when both set maxClients. Mere nesting inside
    # a workload's own values is not a unit, so `postgres.master.replicaCount`
    # in a chart that declares no such split stays `postgres_replicas`.
    #
    # The test is deliberately per-(workload, knob) rather than a count of
    # components. A count would mean that adding one subchart renames the knobs
    # of every sibling, so a branch that added it would share no variable names
    # with a branch that did not, and the merge would be reported clean. Keying
    # on the knob keeps each name a function only of the units that actually
    # contend for it.
    contended: dict[tuple[str, str], set[str]] = {}
    for rec in records:
        if rec.distinct_unit:
            key = (ir.canonical_name(rec.workload, ""), rec.knob)
            contended.setdefault(key, set()).add(ir.squash(rec.component))

    winners: dict[str, _Winner] = {}
    for rec in records:
        leaf = rec.leaf
        collides = len(contended.get(
            (ir.canonical_name(rec.workload, ""), rec.knob), ())) > 1
        # `global:` is reserved by Helm for values shared across subcharts, so
        # it is never the workload itself and is qualified unconditionally: left
        # bare it would claim the chart's own knob names.
        reserved = ir.squash(rec.component.split(".")[0]) == _GLOBAL_KEY
        service = ir.service_key(
            rec.workload, rec.component,
            is_primary=not (reserved or (rec.distinct_unit and collides)))
        name = ir.canonical_name(service, rec.knob)
        dotted = ".".join(leaf.path)
        prev = winners.get(name)

        if leaf.raw is None:
            if prev is None:
                out.warnings.append(
                    f"{rec.ctx.display}:{leaf.line}: {dotted} is empty, skipped")
                continue
            # Helm reads an explicit null as a deletion. Whatever the workload
            # gets afterwards comes from a template default we do not render,
            # so keep the last known value and say so.
            out.warnings.append(
                f"{rec.ctx.display}:{leaf.line}: {dotted} is null, which deletes the key, "
                f"keeping {prev.raw!r} from {prev.file}:{prev.line}"
            )
            continue

        if prev is not None and prev.file == rec.ctx.display:
            out.warnings.append(
                f"{rec.ctx.display}:{leaf.line}: {dotted} and {prev.path} both map to "
                f"{name}, using the later one"
            )
        winners[name] = _Winner(
            service=service,
            knob=rec.knob,
            raw=leaf.raw,
            resolved=leaf.resolved if leaf.resolved is not None else leaf.raw,
            line=leaf.line,
            file=rec.ctx.display,
            path=dotted,
            adjustable=leaf.adjustable,
        )

    return winners


# ---------------------------------------------------------------------------
# Walking one document
# ---------------------------------------------------------------------------
def _flatten(node: dict, prefix: tuple[str, ...], leaves: list[_Leaf],
             lines: list[str]) -> None:
    """Collect every scalar knob leaf of a values mapping with its source line."""
    for key, value in node.items():
        path = prefix + (str(key),)
        if isinstance(value, dict):
            _flatten(value, path, leaves, lines)
            continue
        if isinstance(value, (list, tuple)):
            continue  # Helm replaces lists wholesale, none of our knobs are lists
        if _match_knob(path) is None:
            continue
        line = _key_line(node, key)
        marked = _marker_on(node, key, line, lines)
        if value is None:
            leaves.append(_Leaf(path=path, raw=None, resolved=None,
                                line=line, adjustable=marked))
        else:
            leaves.append(_Leaf(path=path, raw=_source_text(node, key, value, lines),
                                resolved=str(value), line=line, adjustable=marked))


def _match_knob(path: tuple[str, ...]) -> Optional[tuple[str, tuple[str, ...]]]:
    """Match a dotted key path against the shared knob vocabulary.

    Returns (knob, service prefix) or None. Longest tail is tried first, and
    every comparison goes through `ir.knob_for_alias`, so `maxClients`,
    `max-clients`, `max_clients` and `maxclients` are one knob rather than a
    hand-maintained list that drifts away from the other extractors.
    """
    for size in range(min(_MAX_TAIL, len(path)), 0, -1):
        tail = path[-size:]
        if size == 3:
            knob = _RESOURCE_TAILS.get(tuple(ir.squash(seg) for seg in tail))
            if knob:
                return knob, path[:-size]
            continue
        knob = ir.knob_for_alias(".".join(tail))
        if knob:
            return knob, path[:-size]
    return None


def _source_text(node: Any, key: Any, value: Any, lines: list[str]) -> str:
    """The text the developer actually wrote for this value.

    ruamel resolves numeric scalars on load, so `0o17` comes back as `15` and
    `1e3` as `1000.0`. Citing those to a developer shows something they never
    typed, so the original slice is recovered from the source line. Strings are
    already faithful and are left alone, which also keeps quoted quantities
    such as `"1500m"` free of their quotes.
    """
    if isinstance(value, str):
        return str(value)
    pos = _value_pos(node, key)
    if pos is None:
        return str(value)
    row, col = int(pos[0]), int(pos[1])
    if not 0 <= row < len(lines):
        return str(value)
    text = _strip_inline_comment(lines[row][col:]).strip()
    return text or str(value)


def _strip_inline_comment(text: str) -> str:
    """Drop a trailing `# ...` comment. Only called for non-string scalars, so
    a `#` cannot be part of the value itself."""
    idx = text.find(" #")
    return text[:idx] if idx >= 0 else text


# ---------------------------------------------------------------------------
# Line numbers, merge keys and the adjustability marker
# ---------------------------------------------------------------------------
def _key_line(node: Any, key: Any) -> int:
    """1-indexed line of `key` in its source file, or 0 if unrecoverable.

    A key inherited through a `<<:` merge is not in the owning mapping's line
    table; it is resolved to the line of the anchor that defines it, which is a
    line that really does contain the key. Falling back to the owning mapping's
    own line, as an earlier version did, cited a line reading `<<: *defaults`
    and made the documented sentinel 0 unreachable.
    """
    pos = _key_pos(node, key)
    return int(pos[0]) + 1 if pos else 0


def _key_pos(node: Any, key: Any) -> Optional[tuple]:
    return _pos(node, key, value=False)


def _value_pos(node: Any, key: Any) -> Optional[tuple]:
    return _pos(node, key, value=True)


def _pos(node: Any, key: Any, value: bool) -> Optional[tuple]:
    lc = getattr(node, "lc", None)
    getter = getattr(lc, "value" if value else "key", None)
    if getter is not None:
        try:
            pos = getter(key)
        except (AttributeError, KeyError, TypeError):
            pos = None
        if pos:
            return pos
    for source in _merge_sources(node):
        pos = _pos(source, key, value)
        if pos:
            return pos
    return None


def _merge_sources(node: Any) -> list:
    """The mappings a `<<:` merge key pulled into this one, if any."""
    merged = getattr(node, "merge", None)
    if not merged:
        return []
    out = []
    for item in merged:
        if isinstance(item, tuple) and len(item) == 2:
            item = item[1]
        if getattr(item, "lc", None) is not None:
            out.append(item)
    return out


def _marker_on(node: Any, key: Any, line: int, lines: list[str]) -> bool:
    """True when the value of `key` carries `# merlin:adjustable` inline.

    Round-trip mode hangs an end-of-line comment off the owning mapping's
    comment attribute, keyed by the entry it follows, so that is checked first.
    The raw source line is then checked as a backstop because ruamel re-parents
    a trailing comment to an ancestor node in some layouts; anchoring that
    check to the key's own line keeps a marker elsewhere in the file from
    leaking in.
    """
    for token in _comment_tokens(node, key):
        text = str(getattr(token, "value", ""))
        if _ADJUSTABLE_MARKER not in text:
            continue
        mark = getattr(token, "start_mark", None)
        if mark is None or line == 0:
            return True
        if int(mark.line) + 1 == line:
            return True

    if 0 < line <= len(lines):
        return _ADJUSTABLE_MARKER in lines[line - 1]
    return False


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
