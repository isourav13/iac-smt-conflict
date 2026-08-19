"""
Terraform extractor for MERLIN's IaC front-end.
===============================================

Reads the `*.tf` (and `*.tfvars`) sources of one developer branch and emits a
`BranchIR`. Parsing is delegated to `python-hcl2`, which gives a faithful
nested dict of the module body but discards all source positions. Since an
unsat core is only actionable if it can cite a file and a line, this module
recovers line numbers itself with a scoped text scan (see `_LineIndex`): it
walks the same key path the parser produced, narrowing a line window by
brace-matching each enclosing block, then looks for the attribute inside that
window. A line is reported only when the match is unambiguous; otherwise the
provenance line is 0 and a warning records why. That is the only place this
module is allowed to give up, and it never raises.

Three Terraform constructs carry configuration knobs:

  * `variable "<name>" { default = <scalar> }` -- the knob and the service are
    recovered from the variable name (`cartservice_replicas` -> service
    `cartservice`, knob `replicas`).
  * `locals { <name> = <scalar> }` -- same name-splitting rule.
  * `resource "<type>" "<label>" { ... }` -- the service is the resource
    label, and any attribute whose key normalizes into `ir.KNOBS` is taken,
    including the Kubernetes `resources.requests` / `resources.limits`
    cpu+memory pairs.

Adjustability follows the front-end's conservative default. A `variable`
block that declares a `default` and is not pinned by a `.tfvars` entry or a
`module` argument is the one Terraform construct that positively signals "the
operator may choose this value", so it is ADJUSTABLE. Everything a developer
typed as a literal in a resource body, a `locals` block, or a `.tfvars`
override is FIXED: MERLIN must never silently move a value someone released.

Author: Sourav Das
"""

from __future__ import annotations

import glob
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

import hcl2

from ..smt_conflict_detector import Adjustability

from . import ir
from .ir import BranchIR, IRConditional, IRVar, Provenance


SOURCE = "terraform"


# ---------------------------------------------------------------------------
# Knob vocabulary
# ---------------------------------------------------------------------------
# Terraform has no schema for what a knob is called, so the same logical knob
# reaches us under whatever spelling a developer picked. The shared vocabulary
# lives in `ir.knob_for_alias`, and matching is done on `ir.squash`, so
# `replicaCount`, `replica_count` and `replicacount` all collapse onto the one
# `ir.KNOBS` key. Keeping a private table here is what previously let Terraform
# and Helm disagree about the identical logical knob.
#
# Only genuinely Terraform-flavoured spellings live below; anything a second
# ecosystem could also emit belongs in `ir` so that one edit fixes every
# extractor at once.
_LOCAL_ALIASES: dict[str, str] = {
    "cpureservation": "cpu_req",
    "requestcpu": "cpu_req",
    "cpurequests": "cpu_req",
    "limitcpu": "cpu_lim",
    "cpulimits": "cpu_lim",
    "requestmemory": "mem_req",
    "memoryreq": "mem_req",
    "memrequests": "mem_req",
    "memoryrequests": "mem_req",
    "limitmemory": "mem_lim",
    "memorylim": "mem_lim",
    "memlimits": "mem_lim",
    "memorylimits": "mem_lim",
    "replica": "replicas",
    "replicascount": "replicas",
    "desiredcount": "replicas",       # aws_ecs_service
    "instancecount": "replicas",      # aws_autoscaling / generic
    "connsperpod": "conn_per_pod",
    "connperinstance": "conn_per_pod",
    "maxconnection": "max_connections",
}

# Words that make an identifier *look* like a resource knob. A trailing token
# from this set that resolves to no alias is reported rather than dropped:
# silently ignoring `cartservice_cpu` is exactly the failure mode that makes a
# real disagreement invisible to the solver.
_KNOB_ISH_EXACT = {"cpu", "cpus", "vcpu", "memory", "mem", "ram"}
_KNOB_ISH_PREFIX = ("replica", "conn", "client")

# Inside a `resources` block, `cpu`/`memory` mean different knobs depending on
# whether they sit under `requests` or `limits`.
_RESOURCE_SECTION_KNOB = {
    ("requests", "cpu"): "cpu_req",
    ("requests", "memory"): "mem_req",
    ("limits", "cpu"): "cpu_lim",
    ("limits", "memory"): "mem_lim",
}

# Candidate precedence when several constructs in one branch collapse onto the
# same canonical name. Lower wins. A literal in a resource body is what
# actually gets applied, so it outranks a variable that may never be wired to
# that resource.
_RANK_RESOURCE = 0
_RANK_OVERRIDE = 1
_RANK_LOCAL = 2
_RANK_DEFAULT = 3


# A whole-value Terraform ternary, e.g. `${var.peak_qps > 500 ? 10 : 3}`.
# `!=` is deliberately excluded: the detector's operator map does not encode it
# and would raise a KeyError downstream.
_TERNARY_RE = re.compile(
    r"^\$\{\s*var\.([A-Za-z0-9_.\-]+)\s*(>=|<=|==|>|<)\s*"
    r"(\"[^\"]*\"|-?\d+(?:\.\d+)?[A-Za-z]*)\s*\?\s*(.+?)\s*:\s*(.+?)\s*\}$"
)
_INTERPOLATION_RE = re.compile(r"^\$\{.*\}$", re.DOTALL)


# ---------------------------------------------------------------------------
# Name normalization
# ---------------------------------------------------------------------------
def _normalize(name: str) -> str:
    """Token form of a Terraform identifier: lowercase, `_`-separated.

    This is a *lookup* key (tfvars entry -> variable block), never a variable
    name. Variable names are built only by `ir.canonical_name`, which applies
    the same folding plus the case folding every ecosystem must share.
    """
    return str(name).strip().strip('"').lower().replace("-", "_").replace(".", "_").replace("/", "_")


def knob_for_key(key: str) -> Optional[str]:
    """Return the `ir.KNOBS` key a bare attribute name maps to, or None.

    Matching goes through `ir.knob_for_alias` (squashed, so case and separators
    do not matter) before the small Terraform-only table.
    """
    knob = ir.knob_for_alias(key)
    if knob is not None:
        return knob
    return _LOCAL_ALIASES.get(ir.squash(key))


def _looks_like_knob(text: Any) -> bool:
    """True when the trailing token of an identifier reads like a knob word.

    Used only to decide whether an unrecognized name deserves a warning. False
    positives here cost a line of output; false negatives cost a conflict.
    """
    token = _normalize(text).rsplit("_", 1)[-1]
    return token in _KNOB_ISH_EXACT or token.startswith(_KNOB_ISH_PREFIX)


def split_service_knob(name: str) -> tuple[Optional[str], Optional[str]]:
    """Split a Terraform identifier into (service, knob).

    The identifier is cut at every `_` boundary and the longest suffix that
    resolves through `knob_for_key` wins, so the service is whatever precedes
    it. Comparison is on the squashed form, which is why `replicaCount`,
    `replica_count` and `replicacount` all land on `replicas` instead of
    producing three unrelated variables.

    >>> split_service_knob("cartservice_replicas")
    ('cartservice', 'replicas')
    >>> split_service_knob("cartservice_replicaCount")
    ('cartservice', 'replicas')
    >>> split_service_knob("redis-cart.max_clients")
    ('redis_cart', 'max_clients')
    >>> split_service_knob("aws_region")
    (None, None)
    """
    tokens = [t for t in _normalize(name).split("_") if t]
    if not tokens:
        return None, None
    # Ascending start index means the longest suffix is tried first, so
    # `orders_max_connections` cannot match `connections` before
    # `max_connections`.
    for i in range(len(tokens)):
        knob = knob_for_key("_".join(tokens[i:]))
        if knob is not None:
            return "_".join(tokens[:i]), knob
    return None, None


def _unquote(value: Any) -> str:
    """Render an hcl2 value as the text the developer wrote.

    python-hcl2 keeps the surrounding double quotes inside string values, so
    `cpu = "500m"` arrives as the six-character string `"500m"`.
    """
    s = str(value)
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        return s[1:-1]
    return s


# ---------------------------------------------------------------------------
# Line recovery
# ---------------------------------------------------------------------------
# python-hcl2 returns no source positions at all, so every line number in this
# module comes from re-reading the file as text. `_LineIndex` walks the key
# path the parser handed us, narrowing a [lo, hi) line window one enclosing
# block at a time, and reports a line only when exactly one attribute in the
# final window matches. Anything ambiguous returns 0 and is warned about,
# which is the honest answer rather than a plausible-looking wrong line.
_COMMENT_RE = re.compile(r"(#|//).*$")
_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')


def _strip_noise(line: str) -> str:
    """Blank out string literals and comments so brace counting is reliable."""
    return _COMMENT_RE.sub("", _STRING_RE.sub('""', line))


@dataclass
class _LineIndex:
    """Scoped 1-indexed line lookup over one Terraform source file."""

    path: str
    lines: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: str) -> "_LineIndex":
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return cls(path=path, lines=fh.read().splitlines())

    def block_range(self, pattern: re.Pattern, index: int,
                    lo: int, hi: int) -> Optional[tuple[int, int]]:
        """Line window [start, end) of the `index`-th block header matching."""
        hits = [i for i in range(lo, min(hi, len(self.lines)))
                if pattern.match(self.lines[i])]
        if index >= len(hits):
            return None
        start = hits[index]
        return start, self._close_brace(start, hi)

    def _close_brace(self, start: int, hi: int) -> int:
        """Line after the `}` closing the block opened at or after `start`."""
        depth = 0
        opened = False
        for i in range(start, min(hi, len(self.lines))):
            clean = _strip_noise(self.lines[i])
            for ch in clean:
                if ch == "{":
                    depth += 1
                    opened = True
                elif ch == "}":
                    depth -= 1
                    if opened and depth <= 0:
                        return i + 1
        return min(hi, len(self.lines))

    def attribute_line(self, key: str, lo: int, hi: int) -> int:
        """1-indexed line of `key = ...` inside [lo, hi), or 0 if ambiguous."""
        esc = re.escape(key)
        anchored = re.compile(r"^\s*\"?" + esc + r"\"?\s*=(?!=)")
        hits = [i for i in range(lo, min(hi, len(self.lines)))
                if anchored.match(self.lines[i])]
        if hits:
            return hits[0] + 1 if len(hits) == 1 else 0
        # A single-line map such as `requests = { cpu = "100m", memory = "64Mi" }`
        # never starts a line with the inner key, so fall back to a column scan
        # of the window. Still only accepted when it is unambiguous.
        inline = re.compile(r"(?:(?<![\w.\-])" + esc + r"|\"" + esc + r"\")\s*=(?!=)")
        hits = [i for i in range(lo, min(hi, len(self.lines)))
                if inline.search(self.lines[i])]
        return hits[0] + 1 if len(hits) == 1 else 0

    def json_attribute_line(self, key: str, lo: int, hi: int) -> int:
        """1-indexed line of `"key": ...` in a JSON file, or 0 if ambiguous."""
        pat = re.compile(r"\"" + re.escape(key) + r"\"\s*:")
        hits = [i for i in range(lo, min(hi, len(self.lines)))
                if pat.search(self.lines[i])]
        return hits[0] + 1 if len(hits) == 1 else 0

    def locate(self, path_pairs: list[tuple[str, int]], lo: int, hi: int) -> int:
        """Line of the final key in a nested key path, or 0 if not pinned down.

        `path_pairs` is [(key, occurrence_index), ...]; the occurrence index
        disambiguates repeated blocks such as two `container` blocks in one
        pod spec.
        """
        for key, idx in path_pairs[:-1]:
            pat = re.compile(r"^\s*\"?" + re.escape(key) + r"\"?\s*=?\s*\{")
            span = self.block_range(pat, idx, lo, hi)
            if span is None:
                break  # cannot narrow further; fall through and try anyway
            lo, hi = span
        return self.attribute_line(path_pairs[-1][0], lo, hi)


def _block_header(*labels: str) -> re.Pattern:
    """Header regex for `variable "x"`, `resource "type" "label"`, `locals`."""
    parts = [r"^\s*" + re.escape(labels[0])]
    for label in labels[1:]:
        parts.append(r'\s+"' + re.escape(label) + r'"')
    return re.compile("".join(parts) + r"\s*\{")


# ---------------------------------------------------------------------------
# Body traversal
# ---------------------------------------------------------------------------
def _walk_scalars(node: Any, path: list[tuple[str, int]]
                  ) -> Iterator[tuple[list[tuple[str, int]], Any]]:
    """Yield (key path, scalar value) for every scalar leaf of a parsed body."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "__is_block__":
                continue
            if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
                # A repeated HCL block, e.g. two `container` blocks in one pod
                # spec. The index is kept so line recovery can tell them apart.
                for i, item in enumerate(value):
                    yield from _walk_scalars(item, path + [(str(key), i)])
            elif isinstance(value, dict):
                yield from _walk_scalars(value, path + [(str(key), 0)])
            elif isinstance(value, bool):
                continue  # a bool is never a resource quantity
            elif isinstance(value, (int, float, str)):
                yield path + [(str(key), 0)], value


def _knob_for_path(path_pairs: list[tuple[str, int]]) -> Optional[str]:
    """Knob for a leaf, honouring the requests/limits split under `resources`."""
    keys = [k for k, _ in path_pairs]
    leaf = _normalize(keys[-1])
    if len(keys) >= 2 and "resources" in [_normalize(k) for k in keys[:-1]]:
        section = _normalize(keys[-2])
        knob = _RESOURCE_SECTION_KNOB.get((section, leaf))
        if knob:
            return knob
    return knob_for_key(leaf)


def _walk_name_value(node: Any, path: list[tuple[str, int]]
                     ) -> Iterator[tuple[list[tuple[str, int]], str, Any]]:
    """Yield (path to `value`, knob key text, scalar) for name/value blocks.

    Several providers express tuning through repeated `name`/`value` pairs
    rather than named arguments: RDS settings live in `aws_db_parameter_group`
    `parameter { name = "max_connections"  value = "500" }`, and container
    environment variables use the same shape. Without this rule the only knob
    MERLIN claims outside Kubernetes is unreachable from Terraform a provider
    would actually accept.
    """
    if isinstance(node, dict):
        name, value = node.get("name"), node.get("value")
        if (isinstance(name, (str, int, float))
                and isinstance(value, (str, int, float))
                and not isinstance(value, bool)):
            yield path + [("value", 0)], _unquote(name), value
        for key, child in node.items():
            if key == "__is_block__":
                continue
            if isinstance(child, list):
                for i, item in enumerate(child):
                    if isinstance(item, dict):
                        yield from _walk_name_value(item, path + [(str(key), i)])
            elif isinstance(child, dict):
                yield from _walk_name_value(child, path + [(str(key), 0)])


def _container_key(block: dict, path_pairs: list[tuple[str, int]],
                   label: str, resource_id: str, path: str,
                   collector: "_Collector") -> str:
    """Service component for a leaf, qualified by container when there is more
    than one.

    The rule itself lives in `ir.service_key` and is deliberately not restated
    here: a Terraform `kubernetes_deployment` and the equivalent YAML manifest
    have to produce byte-identical variable names, and every past divergence
    came from an extractor inventing its own qualifier.
    """
    node: Any = block
    container_name, is_primary = "", True
    for key, idx in path_pairs[:-1]:
        if not isinstance(node, dict):
            return ir.service_key(label)
        child = node.get(key)
        if isinstance(child, list):
            if idx >= len(child):
                return ir.service_key(label)
            siblings, node = child, child[idx]
        elif isinstance(child, dict):
            siblings, node = [child], child
        else:
            return ir.service_key(label)
        if _normalize(key) in ("container", "containers"):
            names = [
                _unquote(c.get("name")) if isinstance(c, dict)
                and isinstance(c.get("name"), (str, int)) else ""
                for c in siblings
            ]
            # The workload container keeps the bare label whatever sidecars sit
            # beside it, so a branch that injects a proxy still shares variable
            # names with one that does not.
            primary = ir.primary_container_index(names)
            is_primary = idx == primary
            container_name = names[idx] if idx < len(names) else ""
            if not is_primary and not container_name:
                container_name = str(idx)
                collector.warn(
                    f"{resource_id} in {path}: container[{idx}] has no name, "
                    f"using its position so the two containers stay distinct"
                )
    return ir.service_key(label, container_name, is_primary=is_primary)


# ---------------------------------------------------------------------------
# Candidate accumulation
# ---------------------------------------------------------------------------
@dataclass
class _Candidate:
    var: IRVar
    rank: int


class _Collector:
    """Accumulates IR nodes, resolving canonical-name collisions by rank."""

    def __init__(self, branch: str) -> None:
        self.branch = branch
        self.warnings: list[str] = []
        self.conditionals: list[IRConditional] = []
        self._candidates: dict[str, _Candidate] = {}

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def add(self, var: IRVar, rank: int) -> None:
        existing = self._candidates.get(var.name)
        if existing is None:
            self._candidates[var.name] = _Candidate(var, rank)
            return
        if rank < existing.rank:
            winner, loser = var, existing.var
            self._candidates[var.name] = _Candidate(var, rank)
        else:
            winner, loser = existing.var, var
        if winner.value != loser.value:
            self.warn(
                f"{var.name}: two sources disagree in branch {self.branch} "
                f"({winner.raw!r} at {winner.provenance.render()} kept, "
                f"{loser.raw!r} at {loser.provenance.render()} dropped)"
            )

    def variables(self) -> list[IRVar]:
        return [c.var for c in self._candidates.values()]


def _make_var(name: str, knob: Optional[str], raw_value: Any,
              prov: Provenance, adjustable: Adjustability,
              collector: _Collector) -> Optional[IRVar]:
    """Build an IRVar, converting units through `ir.parse_scalar`."""
    raw = _unquote(raw_value)
    try:
        value = ir.parse_scalar(raw, knob or "")
    except (TypeError, ValueError):
        if knob:
            collector.warn(
                f"{name}: value {raw!r} at {prov.render()} is not a numeric "
                f"quantity for knob {knob}; skipped"
            )
        return None
    return IRVar(
        name=name,
        value=value,
        provenance=prov,
        adjustable=adjustable,
        unit=ir.KNOBS.get(knob or "", ""),
        raw=raw,
    )


def _try_conditional(name: str, knob: Optional[str], raw_value: Any,
                     prov: Provenance, collector: _Collector) -> bool:
    """Lower a whole-value Terraform ternary into an IRConditional.

    Returns True when the value was consumed (as a conditional or as an
    unusable interpolation), so the caller does not also treat it as a scalar.
    """
    text = str(raw_value)
    if not _INTERPOLATION_RE.match(text):
        return False

    match = _TERNARY_RE.match(text)
    if not match:
        if knob:
            collector.warn(
                f"{name}: value {text!r} at {prov.render()} needs Terraform "
                f"evaluation (unresolved interpolation); skipped"
            )
        return True

    test_raw, operator, threshold, true_raw, false_raw = match.groups()
    test_service, test_knob = split_service_knob(test_raw)
    test_var = (ir.canonical_name(test_service, test_knob)
                if test_knob else ir.canonical_name("", _normalize(test_raw)))
    try:
        true_val = ir.parse_scalar(_unquote(true_raw), knob or "")
        false_val = ir.parse_scalar(_unquote(false_raw), knob or "")
        # The threshold is compared against the *test* variable, so it carries
        # the test variable's unit, not the assigned knob's. Converting the
        # branches but not the threshold would compare `500` against a value
        # already scaled to millicores.
        threshold_val = ir.parse_scalar(_unquote(threshold), test_knob or "")
    except (TypeError, ValueError):
        collector.warn(
            f"{name}: ternary branches {true_raw!r}/{false_raw!r} at "
            f"{prov.render()} are not numeric quantities; skipped"
        )
        return True

    collector.conditionals.append(IRConditional(
        test_var=test_var,
        operator=operator,
        threshold=threshold_val,
        assign_var=name,
        assign_val_true=true_val,
        assign_val_false=false_val,
        provenance=prov,
    ))
    return True


# ---------------------------------------------------------------------------
# Per-construct extraction
# ---------------------------------------------------------------------------
def _tfvars_files(directory: str) -> tuple[list[str], list[str]]:
    """Split the `.tfvars` files of a module into (manual, automatic).

    The automatic list is returned in Terraform's own precedence order, lowest
    first: `terraform.tfvars`, then `terraform.tfvars.json`, then every
    `*.auto.tfvars` / `*.auto.tfvars.json` in lexical order of basename. Plain
    alphabetical order gets this backwards, so an extractor reading
    `terraform.tfvars` last reports a value Terraform would never apply.

    Files that are neither of those (`prod.tfvars`) are only read when the
    operator passes `-var-file`, so they are returned separately.
    """
    def existing(name: str) -> list[str]:
        candidate = os.path.join(directory, name)
        return [candidate] if os.path.isfile(candidate) else []

    every = sorted(set(glob.glob(os.path.join(directory, "*.tfvars"))
                       + glob.glob(os.path.join(directory, "*.tfvars.json"))))
    auto = sorted((p for p in every
                   if os.path.basename(p).endswith((".auto.tfvars",
                                                    ".auto.tfvars.json"))),
                  key=os.path.basename)
    automatic = existing("terraform.tfvars") + existing("terraform.tfvars.json") + auto
    manual = [p for p in every if p not in automatic]
    return manual, automatic


def _collect_overrides(directory: str, collector: _Collector
                       ) -> dict[str, tuple[Any, str, int]]:
    """Map variable name -> (value, file, line) for every explicit override.

    An override is a `.tfvars` entry or an argument passed in a `module`
    block. Its presence is what turns a declared default from ADJUSTABLE into
    FIXED: somebody has already made the choice.
    """
    overrides: dict[str, tuple[Any, str, int]] = {}
    manual, automatic = _tfvars_files(directory)
    for tfvars in manual:
        collector.warn(
            f"{os.path.basename(tfvars)}: Terraform does not load this file "
            f"automatically (it needs -var-file); read at lowest precedence"
        )
    for tfvars in manual + automatic:
        body = _load(tfvars, collector)
        if body is None:
            continue
        try:
            index = _LineIndex.load(tfvars)
        except OSError as exc:
            collector.warn(f"{tfvars}: could not re-read for line numbers ({exc})")
            continue
        is_json = tfvars.endswith(".json")
        for key, value in body.items():
            if isinstance(value, (dict, list)):
                continue
            line = (index.json_attribute_line(str(key), 0, len(index.lines))
                    if is_json else
                    index.attribute_line(str(key), 0, len(index.lines)))
            previous = overrides.get(_normalize(key))
            if previous is not None:
                collector.warn(
                    f"{key}: set in both {os.path.basename(previous[1])} "
                    f"({_unquote(previous[0])!r}) and {os.path.basename(tfvars)} "
                    f"({_unquote(value)!r}); Terraform applies "
                    f"{os.path.basename(tfvars)}"
                )
            overrides[_normalize(key)] = (value, tfvars, line)
    return overrides


def _module_overrides(body: dict, path: str, index: _LineIndex,
                      overrides: dict[str, tuple[Any, str, int]]) -> None:
    """Record module-block arguments as overrides of same-named variables.

    This matches by name only. Terraform scopes a module argument to the child
    module's variables, not the caller's, so a caller-side name collision would
    be read as an override here. `.tfvars` entries win when both are present.
    """
    for entry in body.get("module", []) or []:
        if not isinstance(entry, dict):
            continue
        for label, block in entry.items():
            if not isinstance(block, dict):
                continue
            header = _block_header("module", _unquote(label))
            span = index.block_range(header, 0, 0, len(index.lines))
            lo, hi = span if span else (0, len(index.lines))
            for key, value in block.items():
                if key in ("__is_block__", "source", "version") or isinstance(value, (dict, list)):
                    continue
                if _INTERPOLATION_RE.match(str(value)):
                    # `knob = var.knob` is the idiomatic pass-through: it wires
                    # the caller's variable into the child module and pins
                    # nothing. Recording it as an override would replace a
                    # perfectly good default with an unparseable string and
                    # delete the knob from the IR entirely.
                    continue
                overrides.setdefault(
                    _normalize(key), (value, path, index.attribute_line(str(key), lo, hi))
                )


def _extract_variables(body: dict, path: str, index: _LineIndex,
                       overrides: dict[str, tuple[Any, str, int]],
                       collector: _Collector) -> None:
    for entry in body.get("variable", []) or []:
        if not isinstance(entry, dict):
            continue
        for label, block in entry.items():
            name = _unquote(label)
            if not isinstance(block, dict):
                collector.warn(f"variable {name!r} in {path} has no body; skipped")
                continue
            override = overrides.get(_normalize(name))
            has_default = "default" in block
            if override is None and not has_default:
                # A declared-but-unset input carries no value in this branch.
                # With an override it is the standard required-input idiom and
                # the value is fully known, which is why the override lookup
                # has to happen before this check rather than after it.
                continue

            service, knob = split_service_knob(name)
            if knob is None:
                # Not a knob, but it may still be the test variable of a
                # ternary elsewhere, so keep it under its own name.
                service, canonical = "", ir.canonical_name("", _normalize(name))
                if _looks_like_knob(name):
                    collector.warn(
                        f"variable {name!r} in {path} reads like a resource "
                        f"knob but matches no known spelling; it will not "
                        f"unify with the same knob on another branch"
                    )
            else:
                canonical = ir.canonical_name(service, knob)
                if service == "":
                    collector.warn(
                        f"variable {name!r} in {path} names a knob with no "
                        f"service prefix; emitted as {canonical!r} which may "
                        f"collide across services"
                    )

            header = _block_header("variable", name)
            span = index.block_range(header, 0, 0, len(index.lines))
            lo, hi = span if span else (0, len(index.lines))
            line = index.attribute_line("default", lo, hi) if has_default else 0
            if line == 0 and has_default:
                collector.warn(
                    f"variable {name!r} in {path}: could not pin the line of "
                    f"'default' unambiguously; provenance line is 0"
                )

            if override is not None:
                value, ov_file, ov_line = override
                prov = Provenance(file=ov_file, line=ov_line, branch=collector.branch,
                                  resource=f"variable/{name}", path=name)
                var = _make_var(canonical, knob, value, prov, Adjustability.FIXED, collector)
                if var:
                    collector.add(var, _RANK_OVERRIDE)
                    continue
                if not has_default:
                    continue
                collector.warn(
                    f"variable {name!r} in {path}: override {_unquote(value)!r} "
                    f"is not a usable scalar; falling back to the declared default"
                )

            prov = Provenance(file=path, line=line, branch=collector.branch,
                              resource=f"variable/{name}", path=f"{name}.default")
            if _try_conditional(canonical, knob, block["default"], prov, collector):
                continue
            # No usable override: Terraform is explicitly inviting a different
            # value, which is the one positive signal for ADJUSTABLE.
            var = _make_var(canonical, knob, block["default"], prov,
                            Adjustability.ADJUSTABLE, collector)
            if var:
                collector.add(var, _RANK_DEFAULT)


def _extract_locals(body: dict, path: str, index: _LineIndex,
                    collector: _Collector) -> None:
    header = _block_header("locals")
    for block_i, block in enumerate(body.get("locals", []) or []):
        if not isinstance(block, dict):
            continue
        span = index.block_range(header, block_i, 0, len(index.lines))
        lo, hi = span if span else (0, len(index.lines))
        for key, value in block.items():
            if key == "__is_block__" or isinstance(value, (dict, list, bool)):
                continue
            service, knob = split_service_knob(key)
            canonical = (ir.canonical_name(service, knob) if knob
                         else ir.canonical_name("", _normalize(key)))
            if knob is None and _looks_like_knob(key):
                collector.warn(
                    f"local {key!r} in {path} reads like a resource knob but "
                    f"matches no known spelling; it will not unify with the "
                    f"same knob on another branch"
                )
            line = index.attribute_line(str(key), lo, hi)
            if line == 0:
                collector.warn(
                    f"local {key!r} in {path}: could not pin its line "
                    f"unambiguously; provenance line is 0"
                )
            prov = Provenance(file=path, line=line, branch=collector.branch,
                              resource="locals", path=f"local.{key}")
            if _try_conditional(canonical, knob, value, prov, collector):
                continue
            if knob is None and not _is_numeric(value):
                continue  # non-knob strings are ordinary config text, not knobs
            # A local is not overridable from outside the module, so it is
            # settled developer intent.
            var = _make_var(canonical, knob, value, prov, Adjustability.FIXED, collector)
            if var:
                collector.add(var, _RANK_LOCAL)


def _is_numeric(value: Any) -> bool:
    try:
        float(_unquote(value))
        return True
    except (TypeError, ValueError):
        return False


def _extract_resources(body: dict, path: str, index: _LineIndex,
                       collector: _Collector) -> None:
    for entry in body.get("resource", []) or []:
        if not isinstance(entry, dict):
            continue
        for rtype, labelled in entry.items():
            rtype_name = _unquote(rtype)
            if not isinstance(labelled, dict):
                collector.warn(
                    f"resource {rtype_name!r} in {path} has no label block; skipped")
                continue
            for label, block in labelled.items():
                service = _unquote(label)
                if not isinstance(block, dict):
                    collector.warn(
                        f"resource {rtype_name}.{service} in {path} has no body; skipped")
                    continue
                header = _block_header("resource", rtype_name, service)
                span = index.block_range(header, 0, 0, len(index.lines))
                lo, hi = span if span else (0, len(index.lines))
                resource_id = f"{rtype_name}/{service}"

                # `parameter { name = "max_connections"  value = "500" }` and
                # friends: the knob key is the *content* of `name`.
                seen_pair_paths: set[tuple] = set()
                for path_pairs, key_text, value in _walk_name_value(block, []):
                    knob = knob_for_key(key_text)
                    if knob is None:
                        continue
                    seen_pair_paths.add(tuple(path_pairs))
                    dotted = ".".join(k for k, _ in path_pairs[:-1] + [(key_text, 0)])
                    _emit_resource_leaf(block, path_pairs, knob, value, service,
                                        resource_id, path, index, lo, hi, collector,
                                        dotted=dotted)

                for path_pairs, value in _walk_scalars(block, []):
                    knob = _knob_for_path(path_pairs)
                    if knob is None:
                        if _looks_like_knob(path_pairs[-1][0]):
                            dotted = ".".join(k for k, _ in path_pairs)
                            collector.warn(
                                f"{resource_id} in {path}: {dotted!r} reads "
                                f"like a resource knob but matches no known "
                                f"spelling; it will not unify with the same "
                                f"knob on another branch"
                            )
                        continue
                    if tuple(path_pairs) in seen_pair_paths:
                        continue  # already emitted through the name/value rule
                    _emit_resource_leaf(block, path_pairs, knob, value, service,
                                        resource_id, path, index, lo, hi, collector)


def _emit_resource_leaf(block: dict, path_pairs: list[tuple[str, int]],
                        knob: str, value: Any, label: str, resource_id: str,
                        path: str, index: _LineIndex, lo: int, hi: int,
                        collector: _Collector, dotted: str = "") -> None:
    """Turn one recognized resource leaf into a conditional or an IRVar."""
    service = _container_key(block, path_pairs, label, resource_id, path, collector)
    canonical = ir.canonical_name(service, knob)
    dotted = dotted or ".".join(k for k, _ in path_pairs)
    line = index.locate(path_pairs, lo, hi)
    if line == 0:
        collector.warn(
            f"{resource_id} in {path}: could not pin the line "
            f"of {dotted!r} unambiguously; provenance line is 0"
        )
    prov = Provenance(file=path, line=line, branch=collector.branch,
                      resource=resource_id, path=dotted)
    if _try_conditional(canonical, knob, value, prov, collector):
        return
    # A literal in a resource body is what actually ships.
    var = _make_var(canonical, knob, value, prov, Adjustability.FIXED, collector)
    if var:
        collector.add(var, _RANK_RESOURCE)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _load(path: str, collector: _Collector) -> Optional[dict]:
    """Parse one HCL or JSON file, downgrading any failure to a warning.

    `*.tfvars.json` is JSON, not HCL, so handing it to the HCL parser loses the
    override silently and blames a parse error for it.
    """
    is_json = path.endswith(".json")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            body = json.load(fh) if is_json else hcl2.load(fh)
    except Exception as exc:  # lark raises a family of parse errors
        first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        kind = "JSON" if is_json else "HCL"
        collector.warn(f"{path}: {kind} parse failed ({type(exc).__name__}: {first}); file skipped")
        return None
    if not isinstance(body, dict):
        collector.warn(f"{path}: parsed to {type(body).__name__}, expected a module body; skipped")
        return None
    return body


def extract(path: str, branch: str) -> BranchIR:
    """Extract the Terraform configuration of one developer branch.

    `path` is a directory of `*.tf` files (a Terraform module) or a single
    `.tf` file. Malformed files are warned about and skipped; a branch whose
    files are all unreadable yields an empty `BranchIR` rather than an error,
    because a partial branch is a normal input to conflict detection.
    """
    collector = _Collector(branch)

    if os.path.isdir(path):
        directory = path
        tf_files = sorted(glob.glob(os.path.join(path, "*.tf")))
        if not tf_files:
            collector.warn(f"{path}: no *.tf files found")
    elif os.path.isfile(path):
        directory = os.path.dirname(path) or "."
        tf_files = [path]
    else:
        collector.warn(f"{path}: no such file or directory")
        return BranchIR(branch=branch, source=SOURCE, warnings=collector.warnings)

    overrides = _collect_overrides(directory, collector)

    parsed: list[tuple[str, dict, _LineIndex]] = []
    for tf in tf_files:
        body = _load(tf, collector)
        if body is None:
            continue
        try:
            index = _LineIndex.load(tf)
        except OSError as exc:
            collector.warn(f"{tf}: could not re-read for line numbers ({exc}); skipped")
            continue
        parsed.append((tf, body, index))
        _module_overrides(body, tf, index, overrides)

    for tf, body, index in parsed:
        # Each extractor is independently defensive: one bad construct must not
        # cost us the rest of the branch.
        for fn in (_extract_resources, _extract_locals):
            try:
                fn(body, tf, index, collector)
            except Exception as exc:
                collector.warn(f"{tf}: {fn.__name__} failed ({type(exc).__name__}: {exc})")
        try:
            _extract_variables(body, tf, index, overrides, collector)
        except Exception as exc:
            collector.warn(f"{tf}: _extract_variables failed ({type(exc).__name__}: {exc})")

    return BranchIR(
        branch=branch,
        variables=collector.variables(),
        conditionals=collector.conditionals,
        source=SOURCE,
        warnings=collector.warnings,
    )
