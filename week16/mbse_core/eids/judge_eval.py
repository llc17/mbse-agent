"""Domain-agnostic ``@JudgeBinding`` constraint AST evaluator & multi-scenario aggregator.

Design invariants:
- Pure standard-library implementation; ZERO dependency on ``v14_*`` or any domain pack.
- Safe AST evaluation supporting ``bool`` literals (``true``/``false``), chained inequalities
  (e.g. ``0.20 <= soc <= 1.0``), ``and``/``&&``, ``or``/``||``, ``not``, ``abs()``,
  dot-separated paths and ``*`` wildcards, and externally injected ``metric_aliases``.
- Signed numerical margin calculation strictly for single-sided numeric inequalities;
  returns ``None`` for boolean, equality, chained, or compound constraints (never ``float(bool)``).
- Single-scenario ``dict`` and multi-scenario ``Sequence[ScenarioJudgeInput]`` worst-case
  ("bucket / weakest-link") aggregation: any failing scenario causes overall ``FAIL``.
"""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import re
from typing import Any, Literal, Mapping, Sequence

from mbse_core.sysml.generic_ir import RequirementNode

EvalStatus = Literal["PASS", "FAIL", "NOT_RUN", "UNVERIFIED"]

_BOOL_NAMES = frozenset({"true", "false", "True", "False"})
_NOT_BANG_RE = re.compile(r"(?<!!)\!(?!=)")


@dataclass(frozen=True)
class ScenarioJudgeInput:
    """Metric bundle for a single simulation scenario."""

    scenario_id: str
    label: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class RequirementEvalOutcome:
    """Evaluated verification outcome for one SysML ``RequirementNode``."""

    req_id: str
    status: EvalStatus
    raw_value: Any = None
    scaled_value: Any = None
    margin: float | None = None
    constraint_expr: str = ""
    scenario_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    detail: str = ""
    measured_display: str = ""
    breakdown: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_scenario_list(raw_list: Sequence[Any]) -> list[ScenarioJudgeInput]:
    scenarios: list[ScenarioJudgeInput] = []
    for idx, item in enumerate(raw_list, start=1):
        if isinstance(item, ScenarioJudgeInput):
            scenarios.append(item)
        elif isinstance(item, Mapping):
            # Explicitly check key presence so empty `metrics == {}` NEVER falls back to outer item dict
            if "metrics" in item and isinstance(item["metrics"], Mapping):
                metrics = dict(item["metrics"])
            elif "metrics_by_key" in item and isinstance(item["metrics_by_key"], Mapping):
                metrics = dict(item["metrics_by_key"])
            else:
                metrics = dict(item)
            scenarios.append(
                ScenarioJudgeInput(
                    scenario_id=str(item.get("scenario_id") or item.get("id") or f"sc_{idx}"),
                    label=str(item.get("label") or item.get("name") or ""),
                    metrics=metrics,
                )
            )
    return scenarios


def load_judge_input(
    path_or_data: Path | str | Mapping[str, Any] | Sequence[Any] | None,
) -> dict[str, Any] | list[ScenarioJudgeInput] | None:
    """Unified loader/unpacker for ``judge.json`` files or in-memory judge payloads.

    Supports:
    - Top-level flat/nested metrics dicts;
    - ``JudgeResult`` / wrapper dicts with ``metrics_by_key``, ``metrics``, top-level ``scenarios``,
      or ``details.scenarios`` (and ``details.metrics_by_key`` / ``details.metrics``);
    - Top-level scenario lists.
    Preserves empty ``metrics == {}`` / ``metrics_by_key == {}`` without falling back to outer wrapper dicts.
    """
    if path_or_data is None:
        return None
    if isinstance(path_or_data, (str, Path)):
        raw = json.loads(Path(path_or_data).read_text(encoding="utf-8-sig"))
    else:
        raw = path_or_data

    if isinstance(raw, (list, tuple)):
        scenarios = _parse_scenario_list(raw)
        return scenarios if scenarios else None

    if isinstance(raw, Mapping):
        raw_scenarios = raw.get("scenarios")
        if isinstance(raw_scenarios, list):
            scenarios = _parse_scenario_list(raw_scenarios)
            if scenarios:
                return scenarios

        details = raw.get("details")
        if isinstance(details, Mapping):
            detail_scenarios = details.get("scenarios")
            if isinstance(detail_scenarios, list):
                scenarios = _parse_scenario_list(detail_scenarios)
                if scenarios:
                    return scenarios

        if "metrics_by_key" in raw and isinstance(raw["metrics_by_key"], Mapping):
            return dict(raw["metrics_by_key"])
        if "metrics" in raw and isinstance(raw["metrics"], Mapping):
            return dict(raw["metrics"])

        if isinstance(details, Mapping):
            if "metrics_by_key" in details and isinstance(details["metrics_by_key"], Mapping):
                return dict(details["metrics_by_key"])
            if "metrics" in details and isinstance(details["metrics"], Mapping):
                return dict(details["metrics"])

        if isinstance(raw_scenarios, list):
            # Explicit wrapper with empty scenarios=[] and no metrics -> do not treat wrapper keys as metrics
            return None

        return dict(raw)

    return None


def _is_non_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and not math.isfinite(float(val))


def _normalize_constraint_expr(expr: str) -> str:
    s = str(expr or "").strip()
    s = s.replace("&&", " and ").replace("||", " or ")
    s = _NOT_BANG_RE.sub(" not ", s)
    return s


def _extract_path_matches(
    data: Any,
    parts: list[str],
    prefix: str = "",
    captures: tuple[str, ...] = (),
) -> list[tuple[str, tuple[str, ...], Any]]:
    if not parts:
        return [(prefix, captures, data)]
    head, tail = parts[0], parts[1:]
    out: list[tuple[str, tuple[str, ...], Any]] = []
    if head == "*":
        if isinstance(data, dict):
            for k, v in data.items():
                k_str = str(k)
                sub = f"{prefix}.{k_str}" if prefix else k_str
                out.extend(_extract_path_matches(v, tail, sub, captures + (k_str,)))
        elif isinstance(data, list):
            for idx, v in enumerate(data):
                idx_str = str(idx)
                sub = f"{prefix}[{idx}]"
                out.extend(_extract_path_matches(v, tail, sub, captures + (idx_str,)))
        return out
    if isinstance(data, dict):
        if head in data:
            sub = f"{prefix}.{head}" if prefix else head
            return _extract_path_matches(data[head], tail, sub, captures)
        # Also support flat suffix key remaining from this node
        joined = ".".join(parts)
        if joined in data:
            sub = f"{prefix}.{joined}" if prefix else joined
            return [(sub, captures, data[joined])]
    return []


def _lookup_single_key(metrics: dict[str, Any], key: str) -> tuple[Any, dict[str, Any]]:
    if not key:
        return None, {}
    # Exact flat key match first
    if key in metrics:
        return metrics[key], {}
    parts = [p for p in key.split(".") if p]
    if not parts:
        return None, {}
    matches = _extract_path_matches(metrics, parts)
    if not matches:
        return None, {}

    if "*" in parts:
        breakdown: dict[str, Any] = {}
        numeric_vals: list[float] = []
        non_finite_vals: list[float] = []
        bool_vals: list[bool] = []
        for path_str, captures, val in matches:
            label = ".".join(captures) if captures else path_str
            if label in breakdown:
                label = path_str
            breakdown[label] = val
            if isinstance(val, bool):
                bool_vals.append(val)
            elif isinstance(val, (int, float)):
                fval = float(val)
                if math.isfinite(fval):
                    numeric_vals.append(fval)
                else:
                    non_finite_vals.append(fval)
        if non_finite_vals:
            return non_finite_vals[0], breakdown
        if numeric_vals:
            return max(numeric_vals), breakdown
        if bool_vals:
            return all(bool_vals), breakdown
        return None, breakdown

    return matches[0][2], {}


def extract_metric_path(
    metrics: dict[str, Any],
    metric_key: str,
    *,
    aliases: dict[str, str | Sequence[str]] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Extract raw metric value (and wildcard breakdown) using dot/``*`` paths and optional aliases."""
    if not metric_key or not isinstance(metrics, dict):
        return None, {}
    val, breakdown = _lookup_single_key(metrics, metric_key)
    if val is not None or breakdown:
        return val, breakdown

    if aliases and metric_key in aliases:
        alias_spec = aliases[metric_key]
        candidates = (alias_spec,) if isinstance(alias_spec, str) else tuple(alias_spec)
        for cand in candidates:
            val, breakdown = _lookup_single_key(metrics, str(cand))
            if val is not None or breakdown:
                return val, breakdown
    return None, {}


def _eval_ast_node(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, env)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bool, int, float, str)):
            return node.value
        raise ValueError(f"Unsupported constant type in constraint: {type(node.value).__name__}")
    if isinstance(node, ast.Name):
        if node.id in ("true", "True"):
            return True
        if node.id in ("false", "False"):
            return False
        if node.id in env:
            return env[node.id]
        raise ValueError(f"Unknown constraint variable: {node.id!r}")
    if isinstance(node, ast.UnaryOp):
        val = _eval_ast_node(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not bool(val)
        if isinstance(val, bool):
            raise ValueError("Numeric unary operator cannot be applied to boolean value.")
        if isinstance(node.op, ast.UAdd):
            return +val
        if isinstance(node.op, ast.USub):
            return -val
        raise ValueError(f"Unsupported unary op: {type(node.op).__name__}")
    if isinstance(node, ast.BinOp):
        left = _eval_ast_node(node.left, env)
        right = _eval_ast_node(node.right, env)
        if isinstance(left, bool) or isinstance(right, bool):
            raise ValueError("Arithmetic binary operator cannot be applied to boolean values.")
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return left / right
        if isinstance(node.op, ast.Pow):
            return left ** right
        if isinstance(node.op, ast.Mod):
            return left % right
        raise ValueError(f"Unsupported binary op: {type(node.op).__name__}")
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(bool(_eval_ast_node(v, env)) for v in node.values)
        if isinstance(node.op, ast.Or):
            return any(bool(_eval_ast_node(v, env)) for v in node.values)
        raise ValueError(f"Unsupported bool op: {type(node.op).__name__}")
    if isinstance(node, ast.Compare):
        left = _eval_ast_node(node.left, env)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_ast_node(comp, env)
            if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                if isinstance(left, bool) or isinstance(right, bool):
                    raise ValueError("Ordering comparison cannot be applied to boolean values.")
            if isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            elif isinstance(op, ast.GtE):
                ok = left >= right
            elif isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            else:
                raise ValueError(f"Unsupported compare op: {type(op).__name__}")
            if not ok:
                return False
            left = right
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        fname = node.func.id
        if fname == "abs" and len(node.args) == 1:
            arg = _eval_ast_node(node.args[0], env)
            if isinstance(arg, bool):
                raise ValueError("abs() cannot be applied to boolean value.")
            return abs(arg)
        if fname == "min" and len(node.args) >= 2:
            vals = [_eval_ast_node(a, env) for a in node.args]
            if any(isinstance(v, bool) for v in vals):
                raise ValueError("min() cannot be applied to boolean value.")
            return min(vals)
        if fname == "max" and len(node.args) >= 2:
            vals = [_eval_ast_node(a, env) for a in node.args]
            if any(isinstance(v, bool) for v in vals):
                raise ValueError("max() cannot be applied to boolean value.")
            return max(vals)
        raise ValueError(f"Unsupported function call in constraint: {fname!r}")
    raise ValueError(f"Unsupported AST node in constraint: {type(node).__name__}")


def safe_eval_constraint(expr: str, env: dict[str, Any]) -> bool:
    """Safely evaluate a SysML ``require constraint`` expression via AST."""
    normalized = _normalize_constraint_expr(expr)
    if not normalized:
        raise ValueError("Constraint expression is empty.")
    tree = ast.parse(normalized, mode="eval")
    return bool(_eval_ast_node(tree, env))


def _eval_constant_number(node: ast.AST) -> float | None:
    try:
        val = _eval_ast_node(node, {})
    except Exception:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _is_abs_of_var(node: ast.AST, var_name: str) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "abs"
        and len(node.args) == 1
        and not node.keywords
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == var_name
    )


def compute_constraint_margin(
    expr: str,
    var_name: str,
    scaled_value: Any,
) -> float | None:
    """Compute signed numeric margin (>0 passing headroom, <0 violation) for single-sided inequalities.

    Strictly returns ``None`` for boolean values/constraints, equalities, chained inequalities,
    or compound boolean expressions (never casts ``bool`` to ``float``).
    """
    if isinstance(scaled_value, bool) or not isinstance(scaled_value, (int, float)):
        return None
    num = float(scaled_value)
    if not math.isfinite(num):
        return None
    if not expr or not var_name:
        return None

    try:
        tree = ast.parse(_normalize_constraint_expr(expr), mode="eval")
    except SyntaxError:
        return None

    body = tree.body
    if not isinstance(body, ast.Compare) or len(body.ops) != 1 or len(body.comparators) != 1:
        return None

    op = body.ops[0]
    if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
        return None

    left = body.left
    right = body.comparators[0]

    # Case 1: var <op> const  OR  abs(var) <op> const
    if (isinstance(left, ast.Name) and left.id == var_name) or _is_abs_of_var(left, var_name):
        bound = _eval_constant_number(right)
        if bound is None:
            return None
        lhs_val = abs(num) if isinstance(left, ast.Call) else num
        if isinstance(op, (ast.Gt, ast.GtE)):
            margin = lhs_val - bound
        else:
            margin = bound - lhs_val
        return margin if math.isfinite(margin) else None

    # Case 2: const <op> var  OR  const <op> abs(var)
    if (isinstance(right, ast.Name) and right.id == var_name) or _is_abs_of_var(right, var_name):
        bound = _eval_constant_number(left)
        if bound is None:
            return None
        rhs_val = abs(num) if isinstance(right, ast.Call) else num
        if isinstance(op, (ast.Lt, ast.LtE)):
            margin = rhs_val - bound
        else:
            margin = bound - rhs_val
        return margin if math.isfinite(margin) else None

    return None


def _infer_constraint_var_name(expr: str) -> str | None:
    try:
        tree = ast.parse(_normalize_constraint_expr(expr), mode="eval")
    except SyntaxError:
        return None
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id not in _BOOL_NAMES and node.id not in ("abs", "min", "max"):
            if node.id not in names:
                names.append(node.id)
    return names[0] if len(names) == 1 else None


def _fmt_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        f = float(value)
        if not math.isfinite(f):
            return str(f)
        if abs(f) < 1e-15:
            return "0"
        if abs(f) < 1e-3 or abs(f) >= 1e5:
            return f"{f:.4g}"
        return f"{f:.6g}"
    return str(value)


def _evaluate_scalar_value(
    req: RequirementNode,
    sc: ScenarioJudgeInput,
    raw_val: Any,
    *,
    metric_label: str,
    item_key: str | None = None,
) -> dict[str, Any]:
    prefix = f"[{sc.scenario_id}]" if item_key is None else f"[{sc.scenario_id}:{item_key}]"
    if raw_val is None:
        return {
            "scenario_id": sc.scenario_id,
            "label": sc.label or sc.scenario_id,
            "item_key": item_key,
            "status": "NOT_RUN",
            "raw_value": None,
            "scaled_value": None,
            "margin": None,
            "measured_display": "",
            "detail": f"{prefix} 未找到指标值 {metric_label!r}。",
        }

    if _is_non_finite_number(raw_val):
        return {
            "scenario_id": sc.scenario_id,
            "label": sc.label or sc.scenario_id,
            "item_key": item_key,
            "status": "FAIL",
            "raw_value": raw_val,
            "scaled_value": raw_val,
            "margin": None,
            "measured_display": str(raw_val),
            "detail": f"{prefix} 指标 {metric_label} 为非有限数值（{raw_val}，禁止透传约束表达式），直接判 FAIL。",
        }

    scale = float(req.judge_unit_scale)
    if isinstance(raw_val, bool):
        scaled_val: Any = raw_val
        measured = "true" if raw_val else "false"
    elif isinstance(raw_val, (int, float)):
        raw_num = float(raw_val)
        scaled_val = raw_num * scale
        if _is_non_finite_number(scaled_val):
            return {
                "scenario_id": sc.scenario_id,
                "label": sc.label or sc.scenario_id,
                "item_key": item_key,
                "status": "FAIL",
                "raw_value": raw_val,
                "scaled_value": scaled_val,
                "margin": None,
                "measured_display": str(scaled_val),
                "detail": f"{prefix} 指标 {metric_label} 缩放后为非有限数值（{scaled_val}），直接判 FAIL。",
            }
        if not math.isclose(scale, 1.0, rel_tol=1e-12):
            measured = f"{_fmt_value(raw_num)} × {_fmt_value(scale)} = {_fmt_value(scaled_val)}"
        else:
            measured = _fmt_value(scaled_val)
    else:
        scaled_val = raw_val
        measured = str(raw_val)

    expr = (req.constraint_expr or "").strip()
    var_name = req.metric_attr_name or (_infer_constraint_var_name(expr) if expr else None)

    if expr:
        env: dict[str, Any] = {}
        if var_name:
            env[var_name] = scaled_val
        try:
            passed = safe_eval_constraint(expr, env)
        except Exception as exc:
            return {
                "scenario_id": sc.scenario_id,
                "label": sc.label or sc.scenario_id,
                "item_key": item_key,
                "status": "FAIL",
                "raw_value": raw_val,
                "scaled_value": scaled_val,
                "margin": None,
                "measured_display": measured,
                "detail": f"{prefix} 约束表达式求值异常（{expr}）：{exc}",
            }
        margin = compute_constraint_margin(expr, var_name, scaled_val) if var_name else None
    else:
        passed = bool(scaled_val) if isinstance(scaled_val, bool) else True
        margin = None

    status: EvalStatus = "PASS" if passed else "FAIL"
    margin_str = f", margin={margin:+.4g}" if margin is not None else ""
    detail = (
        f"{prefix} {metric_label}={_fmt_value(scaled_val)}"
        + (f" vs ({expr})" if expr else "")
        + f" -> {status}{margin_str}"
    )
    return {
        "scenario_id": sc.scenario_id,
        "label": sc.label or sc.scenario_id,
        "item_key": item_key,
        "status": status,
        "raw_value": raw_val,
        "scaled_value": scaled_val,
        "margin": margin,
        "measured_display": measured,
        "detail": detail,
    }


def _evaluate_one_scenario(
    req: RequirementNode,
    sc: ScenarioJudgeInput,
    *,
    metric_aliases: dict[str, str | Sequence[str]] | None,
) -> dict[str, Any]:
    raw_val, breakdown = extract_metric_path(sc.metrics, req.judge_metric_key, aliases=metric_aliases)

    # Wildcard path: evaluate EVERY matched element individually & aggregate via worst-case bucket
    if breakdown:
        item_entries = [
            _evaluate_scalar_value(
                req,
                sc,
                item_val,
                metric_label=f"{req.judge_metric_key}[{item_key}]",
                item_key=item_key,
            )
            for item_key, item_val in breakdown.items()
        ]
        fails = [e for e in item_entries if e["status"] == "FAIL"]
        passes = [e for e in item_entries if e["status"] == "PASS"]
        not_runs = [e for e in item_entries if e["status"] == "NOT_RUN"]

        if fails:
            rep = _pick_worst_case(fails)
            status: EvalStatus = "FAIL"
        elif passes and not not_runs:
            rep = _pick_worst_case(passes)
            status = "PASS"
        elif passes and not_runs:
            rep = _pick_worst_case(passes)
            status = "NOT_RUN"
        else:
            rep = item_entries[0]
            status = "NOT_RUN"

        summary_detail = (
            f"[{sc.scenario_id}] 通配项木桶汇总（{len(passes)} PASS / {len(fails)} FAIL / {len(not_runs)} NOT_RUN）："
            f"最差项 {rep['detail']}"
        )
        return {
            "scenario_id": sc.scenario_id,
            "label": sc.label or sc.scenario_id,
            "status": status,
            "raw_value": rep["raw_value"],
            "scaled_value": rep["scaled_value"],
            "margin": rep["margin"],
            "measured_display": str(rep["measured_display"]),
            "detail": summary_detail,
            "breakdown": breakdown,
        }

    if raw_val is None:
        return {
            "scenario_id": sc.scenario_id,
            "label": sc.label or sc.scenario_id,
            "status": "NOT_RUN",
            "raw_value": None,
            "scaled_value": None,
            "margin": None,
            "measured_display": "",
            "detail": f"[{sc.scenario_id}] 未找到指标键 {req.judge_metric_key!r}。",
            "breakdown": {},
        }

    single = _evaluate_scalar_value(req, sc, raw_val, metric_label=req.judge_metric_key)
    return {
        "scenario_id": sc.scenario_id,
        "label": sc.label or sc.scenario_id,
        "status": single["status"],
        "raw_value": single["raw_value"],
        "scaled_value": single["scaled_value"],
        "margin": single["margin"],
        "measured_display": single["measured_display"],
        "detail": single["detail"],
        "breakdown": {},
    }


def _pick_worst_case(entries: list[dict[str, Any]]) -> dict[str, Any]:
    with_margin = [e for e in entries if isinstance(e.get("margin"), (int, float)) and not isinstance(e.get("margin"), bool)]
    if with_margin:
        return min(with_margin, key=lambda e: float(e["margin"]))
    return entries[0]


def evaluate_requirements(
    requirements: Sequence[RequirementNode],
    judge_input: dict[str, Any] | Sequence[ScenarioJudgeInput] | None,
    *,
    metric_aliases: dict[str, str | Sequence[str]] | None = None,
) -> dict[str, RequirementEvalOutcome]:
    """Evaluate all *requirements* against single-scenario dict or multi-scenario list.

    Multi-scenario aggregation uses strict worst-case (bucket) semantics:
    any failing scenario produces overall ``FAIL`` with the worst margin reported.
    """
    scenarios: list[ScenarioJudgeInput] = []
    if isinstance(judge_input, dict):
        if judge_input:
            scenarios = [ScenarioJudgeInput(scenario_id="default", label="default", metrics=judge_input)]
    elif judge_input is not None:
        scenarios = list(judge_input)

    outcomes: dict[str, RequirementEvalOutcome] = {}
    for req in requirements:
        req_id = req.short_name or req.def_name
        expr = (req.constraint_expr or "").strip()

        if not req.auto_verifiable:
            outcomes[req_id] = RequirementEvalOutcome(
                req_id=req_id,
                status="UNVERIFIED",
                constraint_expr=expr,
                detail="该需求未绑定自动验证（autoVerifiable = false）。",
                measured_display="未自动验证",
            )
            continue

        if not scenarios or not req.judge_metric_key:
            outcomes[req_id] = RequirementEvalOutcome(
                req_id=req_id,
                status="NOT_RUN",
                constraint_expr=expr,
                detail="尚未提供仿真指标或需求缺少 metricKey。",
                measured_display="",
            )
            continue

        per_sc: dict[str, dict[str, Any]] = {}
        eval_entries: list[dict[str, Any]] = []
        for sc in scenarios:
            entry = _evaluate_one_scenario(req, sc, metric_aliases=metric_aliases)
            per_sc[sc.scenario_id] = entry
            eval_entries.append(entry)

        fails = [e for e in eval_entries if e["status"] == "FAIL"]
        passes = [e for e in eval_entries if e["status"] == "PASS"]
        not_runs = [e for e in eval_entries if e["status"] == "NOT_RUN"]

        if fails:
            rep = _pick_worst_case(fails)
            overall: EvalStatus = "FAIL"
        elif passes and not not_runs:
            rep = _pick_worst_case(passes)
            overall = "PASS"
        elif passes and not_runs:
            rep = _pick_worst_case(passes)
            overall = "NOT_RUN"
        else:
            rep = eval_entries[0]
            overall = "NOT_RUN"

        if len(eval_entries) > 1:
            summary_detail = (
                f"多工况木桶汇总（{len(passes)} PASS / {len(fails)} FAIL / {len(not_runs)} NOT_RUN）："
                f"最差工况 {rep['detail']}"
            )
        else:
            summary_detail = str(rep["detail"])

        outcomes[req_id] = RequirementEvalOutcome(
            req_id=req_id,
            status=overall,
            raw_value=rep["raw_value"],
            scaled_value=rep["scaled_value"],
            margin=rep["margin"],
            constraint_expr=expr,
            scenario_results=per_sc,
            detail=summary_detail,
            measured_display=str(rep["measured_display"]),
            breakdown=dict(rep.get("breakdown") or {}),
        )

    return outcomes


__all__ = [
    "EvalStatus",
    "RequirementEvalOutcome",
    "ScenarioJudgeInput",
    "compute_constraint_margin",
    "evaluate_requirements",
    "extract_metric_path",
    "load_judge_input",
    "safe_eval_constraint",
]
