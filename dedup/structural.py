"""T3.2 structural dedup: funnel Level 2 (ARCHITECTURE_CONTRACTS.md §二.3).

Similarity is computed over canonicalized-AST feature groups, not raw text,
so representation noise (docstrings, identifier names, whitespace, sugar
spellings) never reaches the comparison:

Canonicalization rules (representation-invariant sugar equivalences):
  R1  ``x * x``            -> ``x ** 2``
  R2  ``math.sqrt(x)`` / ``x ** 0.5`` -> ``sqrt(x)``
  R5  ``x == ""``          -> ``not x``
  R6  ``split(" ", N)``    -> ``split(maxsplit=N)``
  R7  ``v[:K] == "s"``     -> ``v.startswith("s")``
  R8  ``x in "0123456789"`` -> ``x.isdigit()``
  R10 ``d.keys()``         -> ``d``
  R11 subscript/slice-bound and dict-key constants excluded from ``k``
  R12/R13 f-string and ``str()`` wrappers elided
  R14 ``L=[]; for T in I: L.append(E)`` -> ``L=[E for T in I]``
  R15 ``v=0; while v<len(X): ...; v+=S`` -> ``for v in range(0,X,S): ...``
  R16 ``A, B = expr``      -> ``A=expr[0]; B=expr[1]``
  R17 f-string interpolation folds into ``+`` chains
  plus docstring stripping, parameter renaming (``p0..pn``), and local
  variable masking (all function-local names -> ``v``).

Feature groups (multiset counters over the canonical tree):
  ``n`` node-type counts; ``o`` operator/context counts; ``c`` call
  name/arity counts; ``k`` value-constant counts; ``p`` parameter-slot
  usage counts; ``d`` data-access shape counts (Slice/Dict/comprehensions);
  ``f`` control-flow edges (enclosing control construct -> child node type).

Scoring: weighted group overlap (weights calibrated on dataset_v1, see
``benchmarks/calibrate_structural.py`` and PROGRESS_S6.md) minus a
targeted-behavior-edit veto: a pair whose node-type overlap is >= ``ngate``
keeps the same skeleton; if any other group then sits below ``vgate`` the
pair is a targeted edit of an otherwise identical structure — the signature
of a near-duplicate with different behavior — and ``penalty`` is subtracted.
 Scores >= ``threshold`` route ``ACTION_CANDIDATE_MERGE`` (contract Level-2
 rule); everything else routes ``ACTION_CREATE_NEW``.

 Non-Python assets (``http_wrapper`` / ``mcp_tool``) carry an endpoint
 signature instead: endpoint path template (variable segments normalized
 to ``{id}``), request method and parameter key set; only same-kind
 signatures ever compare.

 Retrieval: candidate lookup uses an inverted token index over the stored
 feature signatures (a candidate is retrieved when it shares any signature
 token with a stored entry, ranked by shared-token count). An LSH banding
 prefilter remains as the fallback when token overlap is empty. Below
 ``lsh_floor`` registered entries the prefilter degrades to an exact full
 scan so small registries (benchmarks, fresh namespaces) keep exact recall.
 """

from __future__ import annotations

import ast
import collections
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from core.interfaces import IDeduplicator
from core.models import (
    DedupAction,
    DeduplicationDecision,
    Protocol,
    ToolAsset,
)

GROUPS: tuple[str, ...] = ("n", "o", "c", "k", "p", "d", "f")
"""The seven feature-group keys, in canonical order."""

#: Enclosing constructs whose direct children form control-flow edge tokens.
CONTROL_NODES = frozenset(
    {
        "If",
        "For",
        "AsyncFor",
        "While",
        "Try",
        "With",
        "AsyncWith",
        "FunctionDef",
        "AsyncFunctionDef",
        "ExceptHandler",
        "IfExp",
        "ListComp",
        "SetComp",
        "DictComp",
        "GeneratorExp",
        "Match",
    }
)

#: Node types counted into the ``d`` (data-access shape) group.
D_NODES = frozenset(
    {"Slice", "Dict", "ListComp", "GeneratorExp", "SetComp", "DictComp", "IfExp"}
)

#: Calibrated on dataset_v1 (12 families x 6 roles); see PROGRESS_S6.md.
#: All seven groups carry non-zero weight: ``c`` (call name/arity) and
#: ``f`` (control-flow edges) now influence the score, so changing the
#: callee or branch structure lowers similarity instead of being ignored.
DEFAULT_WEIGHTS: dict[str, float] = {
    "n": 0.038,
    "o": 0.045,
    "c": 0.054,
    "k": 0.148,
    "p": 0.677,
    "d": 0.016,
    "f": 0.022,
}


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StructuralConfig:
    """Validated knobs of the Level-2 tier (no hardcoded tunables).

    Every field is deployment-varying and settable from the caller; the
    defaults are the dataset_v1 calibration point. ``__post_init__`` fails
    loud on any out-of-range value (misconfiguration must not load).
    """

    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    threshold: float = 0.88
    ngate: float = 0.90
    vgate: float = 0.90
    penalty: float = 0.5
    lsh_bands: int = 8
    lsh_floor: int = 16
    top_k: int = 10

    def __post_init__(self) -> None:
        missing = [g for g in GROUPS if g not in self.weights]
        extra = [g for g in self.weights if g not in GROUPS]
        if missing or extra:
            raise ValueError(
                f"weights must cover exactly {GROUPS} (missing={missing}, extra={extra})"
            )
        bad = {g: w for g, w in self.weights.items() if not 0.0 <= w <= 1.0}
        if bad:
            raise ValueError(f"weights out of [0,1]: {bad}")
        total = sum(self.weights.values())
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"weights must sum to 1.0 (got {total!r})")
        if not 0.0 < self.threshold <= 1.0:
            raise ValueError(f"threshold must be in (0,1] (got {self.threshold})")
        if not 0.0 <= self.ngate <= 1.0 or not 0.0 <= self.vgate <= 1.0:
            raise ValueError("ngate/vgate must be in [0,1]")
        if self.penalty < 0.0:
            raise ValueError(f"penalty must be >= 0 (got {self.penalty})")
        if self.lsh_bands < 1 or self.top_k < 1 or self.lsh_floor < 0:
            raise ValueError("lsh_bands/top_k >= 1 and lsh_floor >= 0 required")


# ---------------------------------------------------------------------------
# canonicalization (port of the calibration harness, rules R1-R17)
# ---------------------------------------------------------------------------


def _strip_docstrings(tree: ast.AST) -> None:
    """Remove leading string-expression statements of modules/classes/functions."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body.pop(0)
                if not body:
                    body.append(ast.Pass())


def _rename_params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
    """Rename every parameter (and its uses) to positional ``p0..pn`` slots."""
    names = [a.arg for a in fn.args.args]
    if fn.args.vararg:
        names.append(fn.args.vararg.arg)
    if fn.args.kwarg:
        names.append(fn.args.kwarg.arg)
    slots = {n: f"p{i}" for i, n in enumerate(names)}
    if not slots:
        return

    class Renamer(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name) -> ast.AST:
            self.generic_visit(node)
            if node.id in slots:
                node.id = slots[node.id]
            return node

    Renamer().visit(fn)


def _collect_locals(tree: ast.AST) -> set[str]:
    """Collect function-local assigned names (module-level globals stay)."""
    locals_: set[str] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(fn):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    locals_.add(sub.id)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    locals_.discard(t.id)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            if isinstance(node.target, ast.Name):
                locals_.discard(node.target.id)
    return locals_


def _mask_locals(tree: ast.AST, names: set[str]) -> None:
    """Rename every local variable use to the shared placeholder ``v``."""

    class Masker(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name) -> ast.AST:
            self.generic_visit(node)
            if node.id in names:
                node.id = "v"
            return node

    Masker().visit(tree)


class _ExprSugar(ast.NodeTransformer):
    """Expression-level sugar rules (R1, R2, R5, R6, R7, R8, R10, R13, R17)."""

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        func = node.func
        # R2a: math.sqrt(x) -> sqrt(x)
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "math"
            and func.attr == "sqrt"
        ):
            node.func = ast.Name(id="sqrt", ctx=ast.Load())
        # R6: split(" ", N) -> split(maxsplit=N)
        if (
            isinstance(func, ast.Name)
            and func.id == "split"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == " "
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, int)
        ):
            maxsplit = node.args[1]
            node.args = []
            node.keywords = [ast.keyword(arg="maxsplit", value=maxsplit)]
            return node
        # R10: d.keys() -> d
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "keys"
            and not node.args
            and not node.keywords
        ):
            return func.value
        # R13: str(expr) -> expr
        if (
            isinstance(func, ast.Name)
            and func.id == "str"
            and len(node.args) == 1
            and not node.keywords
        ):
            return node.args[0]
        return node

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        self.generic_visit(node)
        # R17: fold f-string of interpolations/str-constants into an Add
        # chain, matching how `a + "=" + b` builds the same string.
        parts: list[ast.expr] = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                parts.append(v.value)
            elif isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v)
            else:
                return node  # format specs / non-str parts: leave as-is
        if not parts:
            return node
        out = parts[0]
        for p in parts[1:]:
            out = ast.BinOp(left=out, op=ast.Add(), right=p)
        return out

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        # R1: x * x -> x ** 2
        if isinstance(node.op, ast.Mult) and ast.dump(node.left) == ast.dump(node.right):
            return ast.BinOp(left=node.left, op=ast.Pow(), right=ast.Constant(value=2))
        # R2b: x ** 0.5 -> sqrt(x)
        if (
            isinstance(node.op, ast.Pow)
            and isinstance(node.right, ast.Constant)
            and node.right.value == 0.5
        ):
            return ast.Call(
                func=ast.Name(id="sqrt", ctx=ast.Load()), args=[node.left], keywords=[]
            )
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        if len(node.ops) != 1 or len(node.comparators) != 1:
            return node
        op = node.ops[0]
        comp = node.comparators[0]
        # R5: x == "" -> not x
        if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and comp.value == "":
            return ast.UnaryOp(op=ast.Not(), operand=node.left)
        # R7: v[:K] == "s" -> v.startswith("s")
        if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
            left = node.left
            if isinstance(left, ast.Subscript) and isinstance(left.slice, ast.Slice):
                sl = left.slice
                lower_ok = sl.lower is None or (
                    isinstance(sl.lower, ast.Constant) and sl.lower.value == 0
                )
                if (
                    lower_ok
                    and sl.step is None
                    and isinstance(sl.upper, ast.Constant)
                    and isinstance(sl.upper.value, int)
                ):
                    return ast.Call(
                        func=ast.Attribute(value=left.value, attr="startswith", ctx=ast.Load()),
                        args=[ast.Constant(value=comp.value)],
                        keywords=[],
                    )
        # R8: x in "0123456789" -> x.isdigit()
        if isinstance(op, ast.In) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
            if comp.value and set(comp.value) <= set("0123456789"):
                return ast.Call(
                    func=ast.Attribute(value=node.left, attr="isdigit", ctx=ast.Load()),
                    args=[],
                    keywords=[],
                )
        return node


class _StmtSugar(ast.NodeTransformer):
    """Statement-level sugar rules (R14, R15, R16) with a body fixpoint."""

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        self.generic_visit(node)
        # fixpoint: R15 output (a For with append body) must reach R14
        for _ in range(3):
            before = [ast.dump(s) for s in node.body]
            node.body = self._rewrite_body(node.body)
            if [ast.dump(s) for s in node.body] == before:
                break
        node.body = _drop_dead_empty_assigns(node.body)
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

    def _rewrite_body(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        i = 0
        while i < len(body):
            stmt = body[i]
            # R15: while v < len(X): ...; v += S  ->  for v in range(0, X, S)
            rewritten = self._try_while_to_for(body, i)
            if rewritten is not None:
                if out:
                    out.pop()  # drop the now-dead `v = 0` assign
                out.extend(rewritten)
                i += 1
                continue
            # R16: A, B, C = expr -> A=expr[0]; B=expr[1]; C=expr[2]
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Tuple)
                and all(isinstance(t, ast.Name) for t in stmt.targets[0].elts)
            ):
                rhs = stmt.value
                for idx, t in enumerate(stmt.targets[0].elts):
                    out.append(
                        ast.Assign(
                            targets=[ast.Name(id=t.id, ctx=ast.Store())],
                            value=ast.Subscript(
                                value=rhs, slice=ast.Constant(value=idx), ctx=ast.Load()
                            ),
                        )
                    )
                i += 1
                continue
            # R14: L=[] ... for T in I: L.append(E)  ->  L=[E for T in I]
            rewritten = self._try_append_loop_to_comp(body, i)
            if rewritten is not None:
                out.extend(rewritten)
                i += 1
                continue
            out.append(stmt)
            i += 1
        return out

    def _try_while_to_for(
        self, body: list[ast.stmt], i: int
    ) -> list[ast.stmt] | None:
        """R15: recognize ``v=0; while v<len(X): ...; v+=S`` shapes."""
        stmt = body[i]
        if not isinstance(stmt, ast.While):
            return None
        test = stmt.test
        if not (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Lt)
        ):
            return None
        if not (isinstance(test.left, ast.Name) and isinstance(test.comparators[0], ast.Call)):
            return None
        len_call = test.comparators[0]
        if not (
            isinstance(len_call.func, ast.Name)
            and len_call.func.id == "len"
            and len(len_call.args) == 1
        ):
            return None
        # previous statement must assign the loop var to 0
        if i == 0:
            return None
        prev = body[i - 1]
        var = test.left.id
        if not (
            isinstance(prev, ast.Assign)
            and len(prev.targets) == 1
            and isinstance(prev.targets[0], ast.Name)
            and prev.targets[0].id == var
            and isinstance(prev.value, ast.Constant)
            and prev.value.value == 0
        ):
            return None
        # body must end with aug-assign var += S
        if not stmt.body:
            return None
        last = stmt.body[-1]
        if not (
            isinstance(last, ast.AugAssign)
            and isinstance(last.target, ast.Name)
            and last.target.id == var
            and isinstance(last.op, ast.Add)
        ):
            return None
        new_body = list(stmt.body[:-1])
        if not new_body:
            return None
        for_node = ast.For(
            target=ast.Name(id=var, ctx=ast.Store()),
            iter=ast.Call(
                func=ast.Name(id="range", ctx=ast.Load()),
                args=[ast.Constant(value=0), len_call, last.value],
                keywords=[],
            ),
            body=new_body,
            orelse=list(stmt.orelse),
        )
        return [for_node]

    def _try_append_loop_to_comp(
        self, body: list[ast.stmt], i: int
    ) -> list[ast.stmt] | None:
        """R14: find ``L=[]`` earlier, then a For whose body is ``L.append(E)``."""
        stmt = body[i]
        if not isinstance(stmt, ast.For) or stmt.orelse:
            return None
        if not (len(stmt.body) == 1 and isinstance(stmt.body[0], ast.Expr)):
            return None
        call = stmt.body[0].value
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "append"
            and len(call.args) == 1
            and not call.keywords
        ):
            return None
        if not isinstance(call.func.value, ast.Name):
            return None
        list_name = call.func.value.id
        # locate the empty-list assign and ensure no other appends/mutations
        assign_idx = None
        for j in range(i - 1, -1, -1):
            prev = body[j]
            if (
                isinstance(prev, ast.Assign)
                and len(prev.targets) == 1
                and isinstance(prev.targets[0], ast.Name)
                and prev.targets[0].id == list_name
                and isinstance(prev.value, ast.List)
                and not prev.value.elts
            ):
                assign_idx = j
                break
            if isinstance(prev, (ast.For, ast.While, ast.If)):
                # mutation could hide inside; bail unless it is our loop
                break
        if assign_idx is None:
            return None
        for j, other in enumerate(body):
            if j == i:
                continue
            for sub in ast.walk(other):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "append"
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == list_name
                ):
                    return None
        comp = ast.ListComp(
            elt=call.args[0],
            generators=[
                ast.comprehension(target=stmt.target, iter=stmt.iter, ifs=[], is_async=0)
            ],
        )
        new_assign = ast.Assign(targets=[ast.Name(id=list_name, ctx=ast.Store())], value=comp)
        return [new_assign]


def _drop_dead_empty_assigns(body: list[ast.stmt]) -> list[ast.stmt]:
    """Drop ``X = []`` statements immediately overwritten by ``X = ...`` (R14 residue)."""
    out: list[ast.stmt] = []
    for j, stmt in enumerate(body):
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.List)
            and not stmt.value.elts
            and j + 1 < len(body)
            and isinstance(body[j + 1], ast.Assign)
            and len(body[j + 1].targets) == 1
            and isinstance(body[j + 1].targets[0], ast.Name)
            and body[j + 1].targets[0].id == stmt.targets[0].id
        ):
            continue
        out.append(stmt)
    return out


def canonicalize(code: str) -> ast.Module:
    """Parse ``code`` and apply every canonicalization rule (R1-R17 + naming).

    :param code: raw Python source of one tool asset.
    :returns: the canonicalized AST module (locations fixed).
    :raises SyntaxError: when ``code`` does not parse (caller decides the
        conservative route; never guess a signature for broken source).
    """
    tree = ast.parse(code)
    _strip_docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _rename_params(node)
    _mask_locals(tree, _collect_locals(tree))
    tree = _ExprSugar().visit(tree)
    tree = _StmtSugar().visit(tree)
    ast.fix_missing_locations(tree)
    return tree


# ---------------------------------------------------------------------------
# features
# ---------------------------------------------------------------------------


def _subscript_constants(tree: ast.AST) -> set[int]:
    """ids of Constants excluded from the ``k`` group (R11).

    Excluded: positional artifacts (Subscript index/slice bounds of any
    type) and Dict-key strings — keys are internal naming, while string
    VALUES (separators, prefixes, methods) stay counted as behavior.
    """
    excluded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript):
            sl = node.slice
            if isinstance(sl, ast.Slice):
                for part in (sl.lower, sl.upper, sl.step):
                    if isinstance(part, ast.Constant):
                        excluded.add(id(part))
            elif isinstance(sl, ast.Constant):
                excluded.add(id(sl))
        elif isinstance(node, ast.Dict):
            for key in node.keys:
                if key is not None and isinstance(key, ast.Constant):
                    excluded.add(id(key))
    return excluded


def _control_flow_edges(tree: ast.AST) -> collections.Counter:
    """Count direct child node types under each enclosing control construct."""
    edges: collections.Counter = collections.Counter()
    parent: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[id(child)] = node
    for node in ast.walk(tree):
        if not isinstance(node, (ast.stmt, ast.expr)):
            continue
        p = parent.get(id(node))
        if p is not None and type(p).__name__ in CONTROL_NODES:
            edges[f"{type(p).__name__}>{type(node).__name__}"] += 1
    return edges


def features(tree: ast.Module) -> dict[str, collections.Counter]:
    """Extract the six feature-group counters from a canonical tree.

    :param tree: output of :func:`canonicalize`.
    :returns: mapping group key -> Counter of token counts.
    """
    groups: dict[str, collections.Counter] = {g: collections.Counter() for g in GROUPS}
    excluded = _subscript_constants(tree)
    for node in ast.walk(tree):
        tname = type(node).__name__
        groups["n"][tname] += 1
        if tname in D_NODES:
            groups["d"][tname] += 1
        if isinstance(node, ast.BinOp):
            groups["o"][type(node.op).__name__] += 1
        elif isinstance(node, ast.Compare):
            for op in node.ops:
                groups["o"][type(op).__name__] += 1
        elif isinstance(node, ast.BoolOp):
            groups["o"][type(node.op).__name__] += 1
        elif isinstance(node, ast.UnaryOp):
            groups["o"][type(node.op).__name__] += 1
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            else:
                name = "?"
            groups["c"][f"{name}/{len(node.args)}+{len(node.keywords)}"] += 1
        elif isinstance(node, ast.Constant):
            if id(node) not in excluded:
                groups["k"][f"{type(node.value).__name__}:{node.value!r}"] += 1
        elif isinstance(node, ast.Name) and node.id.startswith("p") and node.id[1:].isdigit():
            groups["p"][node.id] += 1
    groups["f"] = _control_flow_edges(tree)
    return groups


# ---------------------------------------------------------------------------
# signatures (the persisted ``ArtifactRef.cfg_signature`` payload)
# ---------------------------------------------------------------------------


def cfg_signature_of(code: str) -> str:
    """Serialize the canonical feature groups of ``code`` into a signature.

    :param code: raw Python source of one tool asset.
    :returns: deterministic JSON string (sorted keys) of the seven counters.
    :raises SyntaxError: when ``code`` does not parse.
    """
    groups = features(canonicalize(code))
    return json.dumps(
        {g: dict(groups[g]) for g in GROUPS}, sort_keys=True, separators=(",", ":")
    )


def decode_cfg_signature(sig: str) -> dict[str, collections.Counter]:
    """Parse a signature produced by :func:`cfg_signature_of`.

    :param sig: signature JSON string.
    :returns: group key -> Counter (missing groups become empty Counters).
    :raises ValueError: when ``sig`` is not a signature object.
    """
    payload = json.loads(sig)
    if not isinstance(payload, dict):
        raise ValueError("cfg_signature must be a JSON object")
    out: dict[str, collections.Counter] = {}
    for g in GROUPS:
        raw = payload.get(g, {})
        if not isinstance(raw, dict):
            raise ValueError(f"cfg_signature group {g!r} must be an object")
        out[g] = collections.Counter({str(k): int(v) for k, v in raw.items()})
    return out


# ---------------------------------------------------------------------------
# endpoint signatures (http_wrapper / mcp_tool structural tier, T3.2)
# ---------------------------------------------------------------------------

#: Segment shapes normalized to the ``{id}`` placeholder in path templates.
_ID_SEGMENT_RE = re.compile(r"^\d+$")
_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{16,}$")

#: Structural similarity weights for endpoint pairs (method/path/params).
ENDPOINT_WEIGHTS: dict[str, float] = {"method": 0.30, "path": 0.35, "params": 0.35}


def _path_template(url: str) -> str:
    """Normalize an endpoint URL into a path template (variable -> ``{id}``)."""
    path = urlsplit(url).path
    segments = []
    for seg in path.split("/"):
        if not seg:
            continue
        if (
            _ID_SEGMENT_RE.match(seg)
            or _UUID_SEGMENT_RE.match(seg)
            or _HEX_SEGMENT_RE.match(seg)
        ):
            segments.append("{id}")
        else:
            segments.append(seg)
    return "/" + "/".join(segments)


def _param_keys(config: dict[str, Any]) -> list[str]:
    """Sorted parameter key set of one endpoint config (T3.2 param keys)."""
    keys: list[str] = []
    parameters = config.get("parameters")
    if isinstance(parameters, dict):
        keys.extend(str(k) for k in parameters)
    elif isinstance(parameters, list):
        keys.extend(
            str(item["name"])
            for item in parameters
            if isinstance(item, dict) and item.get("name")
        )
    schema = config.get("inputSchema")
    if isinstance(schema, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            keys.extend(str(k) for k in props)
    out: list[str] = []
    seen: set[str] = set()
    for k in keys:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return sorted(out)


def endpoint_signature_of(config: str) -> str:
    """Serialize an http_wrapper/mcp_tool config into an endpoint signature.

    The structural key for non-Python assets (T3.2): endpoint path template
    (variable segments normalized to ``{id}``), request method, and the
    parameter key set. ``method`` defaults to ``GET`` when a ``url`` is
    present and ``invoke`` otherwise (MCP tools carry no HTTP method).

    :param config: raw JSON config of the asset.
    :returns: deterministic JSON string of the endpoint signature.
    :raises ValueError: when ``config`` is not a JSON object.
    """
    payload = json.loads(config)
    if not isinstance(payload, dict):
        raise ValueError("endpoint config must be a JSON object")
    url = payload.get("url")
    method_raw = payload.get("method")
    if isinstance(method_raw, str) and method_raw.strip():
        method = method_raw.strip().upper()
    elif isinstance(url, str) and url:
        method = "GET"
    else:
        method = "invoke"
    if isinstance(url, str) and url:
        path = _path_template(url)
    else:
        name = payload.get("name") or payload.get("tool") or ""
        path = "/" + str(name) if name else ""
    return json.dumps(
        {
            "kind": "endpoint",
            "method": method,
            "path": path,
 "params": _param_keys(payload),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def decode_endpoint_signature(sig: str) -> dict[str, Any]:
    """Parse a signature produced by :func:`endpoint_signature_of`.

    :param sig: endpoint signature JSON string.
    :returns: mapping with ``method``/``path``/``params`` keys.
    :raises ValueError: when ``sig`` is not an endpoint signature object.
    """
    payload = json.loads(sig)
    if not isinstance(payload, dict) or payload.get("kind") != "endpoint":
        raise ValueError("not an endpoint signature")
    params = payload.get("params")
    return {
        "method": str(payload.get("method", "")),
        "path": str(payload.get("path", "")),
        "params": [str(p) for p in params] if isinstance(params, list) else [],
    }


def endpoint_band_keys(endpoint: dict[str, Any], bands: int) -> list[str]:
    """Band-hash one endpoint signature into ``bands`` LSH keys.

    :param endpoint: decoded endpoint signature.
    :param bands: number of bands (must be >= 1).
    :returns: one hex key per band over method/path/param tokens.
    """
    tokens = [f"em:{endpoint['method']}"]
    tokens.extend(f"ep:{seg}" for seg in endpoint["path"].split("/") if seg)
    tokens.extend(f"ek:{p}" for p in endpoint["params"])
    return _band_keys(tokens, bands)


def endpoint_score(a: dict[str, Any], b: dict[str, Any]) -> StructuralScore:
    """Similarity of two endpoint signatures (method/path/params overlaps).

    :param a: decoded endpoint signature of the stored asset.
    :param b: decoded endpoint signature of the candidate.
    :returns: weighted score with per-dimension overlaps (no veto: the
        method dimension already separates same-path different-method pairs).
    """
    method_ov = 1.0 if a["method"] == b["method"] else 0.0
    path_ov = overlap(
        collections.Counter(seg for seg in a["path"].split("/") if seg),
        collections.Counter(seg for seg in b["path"].split("/") if seg),
    )
    params_ov = overlap(collections.Counter(a["params"]), collections.Counter(b["params"]))
    score = (
        ENDPOINT_WEIGHTS["method"] * method_ov
        + ENDPOINT_WEIGHTS["path"] * path_ov
        + ENDPOINT_WEIGHTS["params"] * params_ov
    )
    return StructuralScore(
        score=score,
        overlaps={"method": method_ov, "path": path_ov, "params": params_ov},
        vetoed=False,
    )


def _band_keys(tokens: list[str], bands: int) -> list[str]:
    """Band-hash one token sequence into ``bands`` LSH keys (empty -> "-")."""
    if not tokens:
        tokens = ["empty"]
    keys: list[str] = []
    span = max(1, len(tokens) // bands)
    for b in range(bands):
        chunk = tokens[b * span : (b + 1) * span] if b < bands - 1 else tokens[b * span :]
        digest = hashlib.sha1("|".join(chunk).encode("utf-8")).hexdigest()[:12]
        keys.append(f"{b}:{digest}" if chunk else f"{b}:-")
    return keys


def lsh_band_keys(groups: dict[str, collections.Counter], bands: int) -> list[str]:
    """Band-hash one cfg signature into ``bands`` LSH keys.

    :param groups: decoded feature groups.
    :param bands: number of bands (must be >= 1).
    :returns: one hex key per band over the sorted token sequence.
    """
    tokens: list[str] = []
    for g in GROUPS:
        for tok in sorted(groups[g]):
            tokens.append(f"{g}:{tok}")
    return _band_keys(tokens, bands)


def signature_tokens(groups: dict[str, collections.Counter]) -> set[str]:
    """Inverted-index token set of one cfg signature (group-qualified)."""
    return {f"{g}:{tok}" for g in GROUPS for tok in groups[g]}


def endpoint_tokens(endpoint: dict[str, Any]) -> set[str]:
    """Inverted-index token set of one endpoint signature."""
    tokens = {f"em:{endpoint['method']}"}
    tokens |= {f"ep:{seg}" for seg in endpoint["path"].split("/") if seg}
    tokens |= {f"ek:{p}" for p in endpoint["params"]}
    return tokens


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------


def overlap(a: collections.Counter, b: collections.Counter) -> float:
    """Weighted Jaccard-style overlap of two Counters in [0, 1].

    :param a: first counter.
    :param b: second counter.
    :returns: shared mass / union mass; 1.0 when both are empty.
    """
    if not a and not b:
        return 1.0
    num = sum(min(a[k], b[k]) for k in a.keys() & b.keys())
    den = sum(max(a[k], b[k]) for k in a.keys() | b.keys())
    return num / den if den else 1.0


@dataclass(frozen=True)
class StructuralScore:
    """Score plus per-group overlap detail of one candidate pair."""

    score: float
    overlaps: dict[str, float]
    vetoed: bool


def structural_score(
    fa: dict[str, collections.Counter],
    fb: dict[str, collections.Counter],
    config: StructuralConfig,
) -> StructuralScore:
    """Weighted group overlap minus the targeted-behavior-edit veto.

    The veto: a pair whose node-type (``n``) overlap is >= ``ngate`` keeps
    the same skeleton; if any other group (``d/o/k/c/p``) then sits below
    ``vgate`` the pair is a targeted edit of an otherwise identical
    structure — the signature of a near-duplicate with different behavior —
    and ``penalty`` is subtracted. Restructuring semantic variants drop
    ``n`` below the gate and are unaffected.

    :param fa: feature groups of the stored asset.
    :param fb: feature groups of the candidate asset.
    :param config: scoring configuration (weights, gates, penalty).
    :returns: the aggregate score, per-group overlaps, and veto flag.
    """
    ovs = {g: overlap(fa[g], fb[g]) for g in GROUPS}
    base = sum(w * ovs[g] for g, w in config.weights.items())
    same_skeleton = ovs["n"] >= config.ngate
    targeted_edit = min(ovs[g] for g in ("d", "o", "k", "c", "p", "f")) < config.vgate
    vetoed = same_skeleton and targeted_edit
    if vetoed:
        base -= config.penalty
    return StructuralScore(score=base, overlaps=ovs, vetoed=vetoed)


# ---------------------------------------------------------------------------
# Level-2 funnel
# ---------------------------------------------------------------------------


@dataclass
class _StructEntry:
    """One registered signature: identity, kind, payload and LSH band keys."""

    tool_id: str
    version: str
    kind: str  # "cfg" (canonical AST groups) or "endpoint" (http/mcp config)
    groups: dict[str, collections.Counter] | None
    endpoint: dict[str, Any] | None
    band_keys: list[str]


class StructuralDeduplicator(IDeduplicator):
    """In-memory structural funnel level (T3.2, contract Level-2 rule).

    Compares one candidate's canonical feature groups against every stored
    signature (LSH-banded above ``lsh_floor`` entries), scores the best
    candidate, and routes ``ACTION_CANDIDATE_MERGE`` when the score reaches
    ``threshold`` (0.88 default). Unmatched candidates are registered for
    later comparison; matched candidates are not re-registered (the family
    already exists, mirroring the Level-1 accounting).

    Fail-safe contract: a missing/undecodable signature or any internal
    error conservatively routes ``ACTION_CREATE_NEW`` — a dedup crash must
    never silently merge tools.
    """

    def __init__(
        self, config: StructuralConfig | None = None, store: Any | None = None
    ) -> None:
        """Bind scoring config and an optional registry store.

        :param config: scoring configuration; defaults to the calibrated
            dataset_v1 point.
        :param store: an ``IAssetStore`` implementation or ``None`` to keep
            the signature registry internal to this funnel.
        """
        self._config = config or StructuralConfig()
        self._store = store
        self._seen: dict[tuple[str, str], _StructEntry] = {}
        self._buckets: dict[str, list[tuple[str, str]]] = {}
        self._token_index: dict[str, list[tuple[str, str]]] = {}

    # -- IDeduplicator --------------------------------------------------------

    def evaluate(self, asset: ToolAsset) -> DeduplicationDecision:
        """Route one candidate through Level 2 (structural similarity).

        :param asset: candidate normalized asset carrying ``cfg_signature``.
        :returns: ``ACTION_CANDIDATE_MERGE`` at ``level=2`` with the best
            score when a stored same-kind signature reaches the threshold,
            else ``ACTION_CREATE_NEW`` (also on any internal comparison
            error). http_wrapper/mcp_tool assets compare endpoint
            signatures; other protocols compare canonical AST groups;
            kinds never cross-compare.
        """
        try:
            sig = asset.artifact.cfg_signature
            if not sig:
                return DeduplicationDecision(
                    action=DedupAction.ACTION_CREATE_NEW,
                    level=2,
                    reason="no cfg_signature on asset; structural tier cannot compare",
                )
            kind = (
                "endpoint"
                if asset.classification.protocol
                in (Protocol.HTTP_WRAPPER, Protocol.MCP_TOOL)
                else "cfg"
            )
            entry_key = (asset.tool_id, asset.version)
            if kind == "endpoint":
                return self._evaluate_endpoint(entry_key, asset, sig)
            groups = decode_cfg_signature(sig)
            cand_bands = lsh_band_keys(groups, self._config.lsh_bands)
            cand_tokens = signature_tokens(groups)
            best_key: tuple[str, str] | None = None
            best_score: float | None = None
            best_vetoed = False
            for cand_key in self._candidate_keys(
                entry_key, kind, cand_bands, cand_tokens
            ):
                entry = self._seen[cand_key]
                if entry.groups is None:
                    continue
                sc = structural_score(entry.groups, groups, self._config)
                if best_score is None or sc.score > best_score:
                    best_key, best_score, best_vetoed = cand_key, sc.score, sc.vetoed
            if best_key is not None and best_score >= self._config.threshold:
                entry = self._seen[best_key]
                return DeduplicationDecision(
                    action=DedupAction.ACTION_CANDIDATE_MERGE,
                    level=2,
                    matched_tool_id=entry.tool_id,
                    matched_version=entry.version,
                    score=round(best_score, 4),
                    reason=(
                        f"structural score {best_score:.3f} >= {self._config.threshold}"
                        + (" (targeted-edit veto applied)" if best_vetoed else "")
                    ),
                )
            self._register(entry_key, asset.tool_id, asset.version, kind, groups=groups)
            reason = "no structural match"
            if best_score is not None:
                reason += f" (best {best_score:.3f} < {self._config.threshold}"
                reason += ", targeted-edit veto applied)" if best_vetoed else ")"
            return DeduplicationDecision(
                action=DedupAction.ACTION_CREATE_NEW, level=2, reason=reason
            )
        except Exception as exc:  # fail-safe: never merge on uncertainty
            return DeduplicationDecision(
                action=DedupAction.ACTION_CREATE_NEW,
                level=2,
                reason=f"structural comparison failed ({type(exc).__name__}); conservative route",
            )

    def _evaluate_endpoint(
        self, entry_key: tuple[str, str], asset: ToolAsset, sig: str
    ) -> DeduplicationDecision:
        """Endpoint-kind Level-2 comparison (http_wrapper / mcp_tool).

        :param entry_key: the candidate's own registry key (excluded).
        :param asset: the candidate asset (identity for registration).
        :param sig: the candidate's endpoint signature JSON string.
        :returns: merge candidate at the threshold, else register and
            ``ACTION_CREATE_NEW``. Malformed signatures raise into the
            caller's fail-safe branch (conservative route).
        """
        endpoint = decode_endpoint_signature(sig)
        cand_bands = endpoint_band_keys(endpoint, self._config.lsh_bands)
        cand_tokens = endpoint_tokens(endpoint)
        best_key: tuple[str, str] | None = None
        best_score: float | None = None
        for cand_key in self._candidate_keys(
            entry_key, "endpoint", cand_bands, cand_tokens
        ):
            entry = self._seen[cand_key]
            if entry.endpoint is None:
                continue
            sc = endpoint_score(entry.endpoint, endpoint)
            if best_score is None or sc.score > best_score:
                best_key, best_score = cand_key, sc.score
        if best_key is not None and best_score >= self._config.threshold:
            entry = self._seen[best_key]
            return DeduplicationDecision(
                action=DedupAction.ACTION_CANDIDATE_MERGE,
                level=2,
                matched_tool_id=entry.tool_id,
                matched_version=entry.version,
                score=round(best_score, 4),
                reason=(
                    f"endpoint structural score {best_score:.3f} "
                    f">= {self._config.threshold}"
                ),
            )
        self._register(
            entry_key, asset.tool_id, asset.version, "endpoint", endpoint=endpoint
        )
        reason = "no structural match (endpoint)"
        if best_score is not None:
            reason += f" (best {best_score:.3f} < {self._config.threshold})"
        return DeduplicationDecision(
            action=DedupAction.ACTION_CREATE_NEW, level=2, reason=reason
        )

    # -- registry ------------------------------------------------------------

    def register_signature(
        self, tool_id: str, version: str, sig: str
    ) -> None:
        """Register one external signature without running a decision.

        :param tool_id: owning asset id.
        :param version: owning asset version.
        :param sig: signature JSON string (cfg or endpoint kind).
        :raises ValueError: when the signature cannot be decoded.
        """
        payload = json.loads(sig)
        if isinstance(payload, dict) and payload.get("kind") == "endpoint":
            endpoint = decode_endpoint_signature(sig)
            self._register(
                (tool_id, version), tool_id, version, "endpoint", endpoint=endpoint
            )
            return
        groups = decode_cfg_signature(sig)
        self._register((tool_id, version), tool_id, version, "cfg", groups=groups)

    def reset(self) -> None:
        """Clear all signatures and LSH buckets (per-family replay)."""
        self._seen.clear()
        self._buckets.clear()
        self._token_index.clear()

    @property
    def registered(self) -> int:
        """Number of distinct signatures currently registered."""
        return len(self._seen)

    # -- internals -----------------------------------------------------------

    def _register(
        self,
        entry_key: tuple[str, str],
        tool_id: str,
        version: str,
        kind: str,
        groups: dict[str, collections.Counter] | None = None,
        endpoint: dict[str, Any] | None = None,
    ) -> None:
        """Add one entry to the signature registry and its LSH buckets."""
        if kind == "endpoint":
            band_keys = (
                endpoint_band_keys(endpoint, self._config.lsh_bands)
                if endpoint is not None
                else _band_keys([], self._config.lsh_bands)
            )
            tokens = endpoint_tokens(endpoint) if endpoint is not None else set()
        else:
            band_keys = lsh_band_keys(groups or {}, self._config.lsh_bands)
            tokens = signature_tokens(groups or {})
        entry = _StructEntry(
            tool_id=tool_id,
            version=version,
            kind=kind,
            groups=groups,
            endpoint=endpoint,
            band_keys=band_keys,
        )
        self._seen[entry_key] = entry
        for key in entry.band_keys:
            self._buckets.setdefault(key, []).append(entry_key)
        for tok in tokens:
            self._token_index.setdefault(tok, []).append(entry_key)

    def _candidate_keys(
        self,
        entry_key: tuple[str, str],
        cand_kind: str,
        cand_bands: list[str],
        cand_tokens: set[str] | None = None,
    ) -> list[tuple[str, str]]:
        """LSH-band candidate retrieval (full scan below the floor).

        :param entry_key: the candidate's own registry key (excluded).
        :param cand_kind: the candidate's signature kind (same-kind only).
        :param cand_bands: the candidate's LSH band keys.
        :returns: stored entry keys to score, best-band-first, capped at
            ``top_k``; a full scan when the registry is below ``lsh_floor``.
        """
        if len(self._seen) < self._config.lsh_floor:
            return [
                k
                for k, e in self._seen.items()
                if k != entry_key and e.kind == cand_kind
            ]
        hits: collections.Counter = collections.Counter()
        if cand_tokens:
            for tok in cand_tokens:
                for other in self._token_index.get(tok, ()):
                    entry = self._seen.get(other)
                    if (
                        other != entry_key
                        and entry is not None
                        and entry.kind == cand_kind
                    ):
                        hits[other] += 1
        if not hits:
            for key in cand_bands:
                for other in self._buckets.get(key, ()):
                    entry = self._seen.get(other)
                    if (
                        other != entry_key
                        and entry is not None
                        and entry.kind == cand_kind
                    ):
                        hits[other] += 1
        ranked = [k for k, _ in hits.most_common(self._config.top_k)]
        return ranked
