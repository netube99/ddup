"""Common subexpression elimination (CSE) rewrite pass for factor DAGs."""

import ast
import copy

from btcore.factors import ops

TEMP_PREFIX = "__cse_"
_MAX_ROUNDS = 32
_IMPURE = (ast.Call, ast.Compare, ast.BoolOp)

def rewrite(nodes: dict[str, dict]) -> dict[str, dict]:
    """Return a rewritten copy of nodes with deduped specs and __cse_N temps."""
    out = {name: dict(spec) for name, spec in nodes.items()}
    seen: dict[tuple[str, str], str] = {}
    for name, spec in out.items():
        try:
            key = (ast.dump(ast.parse(spec["expr"], mode="eval")), spec.get("where") or "")
        except SyntaxError:
            continue
        if key in seen:
            spec["expr"] = seen[key]
            spec.pop("where", None)
        else:
            seen[key] = name
    for _ in range(_MAX_ROUNDS):
        if not _extract_round(out):
            break
    return out

class _Rewriter(ast.NodeTransformer):
    def __init__(self, mapping: dict[str, str]):
        self.mapping = mapping

    def visit(self, node: ast.AST) -> ast.AST:
        if isinstance(node, (ast.Call, ast.BinOp)) and (t := self.mapping.get(ast.dump(node))):
            return ast.copy_location(ast.Name(id=t, ctx=ast.Load()), node)
        return super().visit(node)

def _extract_round(nodes: dict[str, dict]) -> bool:
    trees: dict[str, ast.Expression] = {}
    call_occ: dict[str, list[ast.AST]] = {}
    binop_occ: dict[str, dict[str, list[ast.AST]]] = {}
    for name, spec in nodes.items():
        if not ops.has_op_call(spec["expr"]):
            continue
        trees[name] = tree = ast.parse(spec["expr"], mode="eval")
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) in ops.OP_NAMES:
                call_occ.setdefault(ast.dump(n), []).append(n)
            elif isinstance(n, ast.BinOp) and not any(isinstance(c, _IMPURE) for c in ast.walk(n)):
                binop_occ.setdefault(name, {}).setdefault(ast.dump(n), []).append(n)

    def _cands(groups: list[dict[str, list[ast.AST]]], skip_collapse: bool) -> list[tuple]:
        return [
            (sum(1 for _ in ast.walk(occ[0])) * (len(occ) - 1), k, occ[0])
            for grp in groups for k, occ in grp.items()
            if len(occ) >= 2 and not (skip_collapse and ops.collapse_kind(ast.unparse(occ[0])))
        ]

    cands = sorted(
        _cands([call_occ], True) + _cands(list(binop_occ.values()), False),
        key=lambda c: c[0], reverse=True,
    )
    claimed: dict[bool, set[str]] = {True: set(), False: set()}
    mapping: dict[str, str] = {}
    idx = 0
    for _, k, sample in cands:
        if k in claimed[isinstance(sample, ast.BinOp)]:
            continue
        while f"{TEMP_PREFIX}{idx}" in nodes:
            idx += 1
        tname, idx = f"{TEMP_PREFIX}{idx}", idx + 1
        body = _Rewriter(mapping).visit(copy.deepcopy(sample))
        mapping[k] = tname
        nodes[tname] = {"expr": ast.unparse(ast.fix_missing_locations(body))}
        for n in ast.walk(sample):
            if isinstance(n, (ast.Call, ast.BinOp)):
                claimed[isinstance(n, ast.BinOp)].add(ast.dump(n))
    if not mapping:
        return False
    rewriter = _Rewriter(mapping)
    for name, tree in trees.items():
        nodes[name]["expr"] = ast.unparse(ast.fix_missing_locations(rewriter.visit(tree.body)))
    return True
