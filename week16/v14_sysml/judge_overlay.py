"""Simulation judge result overlay bound strictly via SysML ``@JudgeBinding``.

Reads a V13/V14 trajectory judge JSON report (``multibody_trajectory.interpret_multibody``
or ``design_trajectory.interpret``) and evaluates every ``RequirementIR`` according to
its ``@JudgeBinding { metricKey; unitScale; autoVerifiable; }`` and ``require constraint``.

Produces per-requirement:
- ``status``: ``"PASS"`` | ``"FAIL"`` | ``"NOT_RUN"`` | ``"UNVERIFIED"``
- ``raw_value`` & ``scaled_value`` (``raw_value * unitScale``)
- ``measured_display`` (human-readable measured value with unit conversion if scaled)
- ``badge_text`` & ``badge_kind`` (``"judge_pass"`` | ``"judge_fail"`` | ``"judge_not_run"`` | ``"unverified"``)
"""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
from typing import Any

from .ir import RequirementIR, VehicleModelIR


@dataclass
class RequirementJudgeResult:
    """Evaluated verification status of one SysML requirement."""

    short_name: str
    def_name: str
    usage_name: str
    metric_key: str
    unit_scale: float
    auto_verifiable: bool
    status: str  # "PASS" | "FAIL" | "NOT_RUN" | "UNVERIFIED"
    status_label: str  # e.g. "PASS", "FAIL", "NOT_RUN", "未自动验证"
    badge_text: str
    badge_kind: str  # "judge_pass" | "judge_fail" | "judge_not_run" | "unverified"
    raw_value: Any = None
    scaled_value: Any = None
    measured_display: str = ""
    constraint_expr: str | None = None
    detail: str = ""
    breakdown: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class JudgeOverlay:
    """Aggregated judge overlay for all requirements of a vehicle model."""

    has_judge_report: bool
    analysis_status: str = "NOT_RUN"
    task_conclusion: str = ""
    pass_count: int = 0
    fail_count: int = 0
    not_run_count: int = 0
    unverified_count: int = 0
    by_short_name: dict[str, RequirementJudgeResult] = field(default_factory=dict)
    v14_binding: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_judge_report": self.has_judge_report,
            "analysis_status": self.analysis_status,
            "task_conclusion": self.task_conclusion,
            "pass_count": self.pass_count,
            "fail_count": self.fail_count,
            "not_run_count": self.not_run_count,
            "unverified_count": self.unverified_count,
            "by_short_name": {k: v.to_dict() for k, v in self.by_short_name.items()},
            "v14_binding": dict(self.v14_binding),
        }


def _extract_path_matches(data: Any, parts: list[str], prefix: str = "") -> list[tuple[str, Any]]:
    """Traverse *data* along dot-separated *parts* supporting ``*`` wildcards over dicts/lists."""
    if not parts:
        return [(prefix, data)]
    head, tail = parts[0], parts[1:]
    results: list[tuple[str, Any]] = []
    if head == "*":
        if isinstance(data, dict):
            for k, v in data.items():
                sub = f"{prefix}.{k}" if prefix else str(k)
                results.extend(_extract_path_matches(v, tail, sub))
        elif isinstance(data, list):
            for idx, v in enumerate(data):
                sub = f"{prefix}[{idx}]"
                results.extend(_extract_path_matches(v, tail, sub))
        return results
    if isinstance(data, dict) and head in data:
        sub = f"{prefix}.{head}" if prefix else head
        return _extract_path_matches(data[head], tail, sub)
    return []


def extract_metric_by_key(judge_report: dict[str, Any], metric_key: str) -> tuple[Any, dict[str, Any]]:
    """Extract raw metric value (and optional per-wheel breakdown) by ``metricKey``."""
    if not metric_key or not isinstance(judge_report, dict):
        return None, {}
    parts = [p for p in metric_key.split(".") if p]
    matches = _extract_path_matches(judge_report, parts)

    # Compatibility aliases for nested keys in multibody/planar judge JSON
    if not matches and metric_key == "tip_over.occurred":
        matches = _extract_path_matches(judge_report, ["events", "tip_over", "occurred"])
        if not matches:
            matches = _extract_path_matches(judge_report, ["task", "tip_over_occurred"])
    elif not matches and metric_key.startswith("credibility.terrain_geometry_by_wheel."):
        # Fallback to reported wheel metrics if geometry dict absent
        alt = metric_key.replace("terrain_geometry_by_wheel", "intrusion_by_wheel").replace(".center_intrusion_m", "")
        if alt != metric_key:
            matches = _extract_path_matches(judge_report, alt.split("."))

    if not matches:
        return None, {}

    if "*" in parts:
        numeric_vals: list[float] = []
        breakdown: dict[str, Any] = {}
        for key_path, val in matches:
            # Extract wheel/item segment corresponding to `*`
            segs = key_path.split(".")
            star_idx = parts.index("*")
            label = segs[star_idx] if star_idx < len(segs) else key_path
            breakdown[label] = val
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                numeric_vals.append(float(val))
        if numeric_vals:
            return max(numeric_vals), breakdown
        return None, breakdown

    return matches[0][1], {}


def _safe_eval_constraint(expr: str, env: dict[str, Any]) -> bool:
    """Safely evaluate a SysML ``require constraint`` boolean/numeric expression via AST."""
    normalized = expr.strip()
    normalized = normalized.replace("&&", " and ").replace("||", " or ")
    tree = ast.parse(normalized, mode="eval")

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id == "true":
                return True
            if node.id == "false":
                return False
            if node.id in env:
                return env[node.id]
            raise ValueError(f"Unknown constraint variable: {node.id}")
        if isinstance(node, ast.UnaryOp):
            val = _eval(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +val
            if isinstance(node.op, ast.USub):
                return -val
            if isinstance(node.op, ast.Not):
                return not val
            raise ValueError(f"Unsupported unary op: {type(node.op).__name__}")
        if isinstance(node, ast.BinOp):
            left = _eval(node.left)
            right = _eval(node.right)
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
            raise ValueError(f"Unsupported binary op: {type(node.op).__name__}")
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                return all(bool(_eval(v)) for v in node.values)
            if isinstance(node.op, ast.Or):
                return any(bool(_eval(v)) for v in node.values)
            raise ValueError(f"Unsupported bool op: {type(node.op).__name__}")
        if isinstance(node, ast.Compare):
            left = _eval(node.left)
            for op, comp in zip(node.ops, node.comparators):
                right = _eval(comp)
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
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "abs" and len(node.args) == 1:
            return abs(_eval(node.args[0]))
        raise ValueError(f"Unsupported AST node in constraint: {type(node).__name__}")

    return bool(_eval(tree))


def _fmt_metric(value: float) -> str:
    if not math.isfinite(value):
        return str(value)
    if abs(value) < 1e-15:
        return "0"
    if abs(value) < 1e-3 or abs(value) >= 1e5:
        return f"{value:.3e}"
    return f"{value:.6g}"


def _evaluate_one_requirement(req: RequirementIR, judge_report: dict[str, Any] | None) -> RequirementJudgeResult:
    if not req.auto_verifiable:
        return RequirementJudgeResult(
            short_name=req.short_name,
            def_name=req.def_name,
            usage_name=req.usage_name,
            metric_key=req.judge_metric_key,
            unit_scale=req.judge_unit_scale,
            auto_verifiable=False,
            status="UNVERIFIED",
            status_label="未自动验证",
            badge_text="未自动验证",
            badge_kind="unverified",
            measured_display="未自动验证",
            constraint_expr=req.constraint_expr,
            detail="该需求未绑定自动仿真判读（autoVerifiable = false）。",
        )

    if judge_report is None:
        return RequirementJudgeResult(
            short_name=req.short_name,
            def_name=req.def_name,
            usage_name=req.usage_name,
            metric_key=req.judge_metric_key,
            unit_scale=req.judge_unit_scale,
            auto_verifiable=True,
            status="NOT_RUN",
            status_label="NOT_RUN",
            badge_text="待仿真 (NOT_RUN)",
            badge_kind="judge_not_run",
            measured_display="待仿真",
            constraint_expr=req.constraint_expr,
            detail="尚未载入仿真判读结果 judge.json。",
        )

    raw_val, breakdown = extract_metric_by_key(judge_report, req.judge_metric_key)
    if raw_val is None:
        return RequirementJudgeResult(
            short_name=req.short_name,
            def_name=req.def_name,
            usage_name=req.usage_name,
            metric_key=req.judge_metric_key,
            unit_scale=req.judge_unit_scale,
            auto_verifiable=True,
            status="NOT_RUN",
            status_label="NOT_RUN",
            badge_text="缺指标 (NOT_RUN)",
            badge_kind="judge_not_run",
            measured_display="判读结果未含该键",
            constraint_expr=req.constraint_expr,
            detail=f"在 judge.json 中未找到指标键 {req.judge_metric_key!r}。",
        )

    # Case 1: Procedural mission conclusion (`task.conclusion`)
    if req.judge_metric_key == "task.conclusion" or (req.constraint_expr is None and isinstance(raw_val, str)):
        conclusion = str(raw_val)
        analysis_ok = judge_report.get("analysis_status") == "PASS"
        passed = analysis_ok and conclusion in {"完成", "平地运行完成"}
        status = "PASS" if passed else "FAIL"
        return RequirementJudgeResult(
            short_name=req.short_name,
            def_name=req.def_name,
            usage_name=req.usage_name,
            metric_key=req.judge_metric_key,
            unit_scale=req.judge_unit_scale,
            auto_verifiable=True,
            status=status,
            status_label=status,
            badge_text=f"{status} · {conclusion}",
            badge_kind="judge_pass" if passed else "judge_fail",
            raw_value=conclusion,
            scaled_value=conclusion,
            measured_display=conclusion,
            constraint_expr=req.constraint_expr,
            detail=f"仿真任务结论：{conclusion}（可信度：{judge_report.get('analysis_status', 'UNKNOWN')}）。",
        )

    # Case 2: Tip-over boolean metric (`tip_over.occurred`) paired with pitchDeg constraint
    if req.judge_metric_key == "tip_over.occurred" or isinstance(raw_val, bool):
        occurred = bool(raw_val)
        pitch_matches = (
            _extract_path_matches(judge_report, ["events", "tip_over", "max_abs_pitch_deg"])
            or _extract_path_matches(judge_report, ["task", "body_pose", "max_abs_pitch_deg"])
        )
        max_pitch = float(pitch_matches[0][1]) if pitch_matches and isinstance(pitch_matches[0][1], (int, float)) else None
        passed = not occurred
        if passed and req.constraint_expr and req.metric_attr_name and max_pitch is not None:
            env = {req.metric_attr_name: max_pitch * req.judge_unit_scale, **req.extra_params}
            passed = _safe_eval_constraint(req.constraint_expr, env)
        status = "PASS" if passed else "FAIL"
        if max_pitch is not None:
            measured = f"{'未翻车' if not occurred else '翻车'} (|pitch|≤{max_pitch:.2f}°)"
        else:
            measured = "未翻车 (false)" if not occurred else "发生翻车 (true)"
        return RequirementJudgeResult(
            short_name=req.short_name,
            def_name=req.def_name,
            usage_name=req.usage_name,
            metric_key=req.judge_metric_key,
            unit_scale=req.judge_unit_scale,
            auto_verifiable=True,
            status=status,
            status_label=status,
            badge_text=f"{status} · {'未翻车' if not occurred else '翻车'}",
            badge_kind="judge_pass" if passed else "judge_fail",
            raw_value=occurred,
            scaled_value=max_pitch if max_pitch is not None else occurred,
            measured_display=measured,
            constraint_expr=req.constraint_expr,
            detail=f"tip_over.occurred={occurred}" + (f", max_abs_pitch_deg={max_pitch:.3f}°" if max_pitch is not None else ""),
        )

    # Case 3: Scalar / wildcard numeric metric with unitScale multiplication + constraint eval
    raw_num = float(raw_val)
    scale = float(req.judge_unit_scale)
    scaled_num = raw_num * scale
    if req.constraint_expr and req.metric_attr_name:
        env = {req.metric_attr_name: scaled_num, **req.extra_params}
        passed = _safe_eval_constraint(req.constraint_expr, env)
    else:
        passed = True

    status = "PASS" if passed else "FAIL"
    if not math.isclose(scale, 1.0, rel_tol=1e-12):
        measured = f"{_fmt_metric(raw_num)} × {_fmt_metric(scale)} = {_fmt_metric(scaled_num)}"
    else:
        measured = _fmt_metric(scaled_num)

    return RequirementJudgeResult(
        short_name=req.short_name,
        def_name=req.def_name,
        usage_name=req.usage_name,
        metric_key=req.judge_metric_key,
        unit_scale=scale,
        auto_verifiable=True,
        status=status,
        status_label=status,
        badge_text=f"{status} · {_fmt_metric(scaled_num)}",
        badge_kind="judge_pass" if passed else "judge_fail",
        raw_value=raw_num,
        scaled_value=scaled_num,
        measured_display=measured,
        constraint_expr=req.constraint_expr,
        detail=(
            f"{req.judge_metric_key} = {raw_num:g} (unitScale={scale:g} -> {scaled_num:g})"
            + (f" vs {req.constraint_expr}" if req.constraint_expr else "")
        ),
        breakdown=breakdown,
    )


def evaluate_judge_overlay(
    ir: VehicleModelIR,
    judge_report: dict[str, Any] | Path | str | None,
) -> JudgeOverlay:
    """Evaluate all requirements in *ir* against *judge_report* (or ``None`` for NOT_RUN)."""
    report_dict: dict[str, Any] | None = None
    if isinstance(judge_report, (Path, str)):
        p = Path(judge_report)
        if p.is_file():
            report_dict = json.loads(p.read_text(encoding="utf-8"))
    elif isinstance(judge_report, dict):
        report_dict = judge_report

    by_short: dict[str, RequirementJudgeResult] = {}
    pass_c = fail_c = not_run_c = unverified_c = 0
    for req in ir.requirements:
        res = _evaluate_one_requirement(req, report_dict)
        by_short[req.short_name] = res
        if res.status == "PASS":
            pass_c += 1
        elif res.status == "FAIL":
            fail_c += 1
        elif res.status == "NOT_RUN":
            not_run_c += 1
        else:
            unverified_c += 1

    return JudgeOverlay(
        has_judge_report=report_dict is not None,
        analysis_status=str((report_dict or {}).get("analysis_status", "NOT_RUN")),
        task_conclusion=str(((report_dict or {}).get("task") or {}).get("conclusion", "")),
        pass_count=pass_c,
        fail_count=fail_c,
        not_run_count=not_run_c,
        unverified_count=unverified_c,
        by_short_name=by_short,
        v14_binding=dict((report_dict or {}).get("v14_binding") or {}),
    )


__all__ = [
    "JudgeOverlay",
    "RequirementJudgeResult",
    "evaluate_judge_overlay",
    "extract_metric_by_key",
]
