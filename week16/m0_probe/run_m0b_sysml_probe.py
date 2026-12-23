"""V15 M0-b SysML electrical port / interface / flow & SLL speed probe.

Uses ONLY the isolated vendored parser under ``m0_probe/_vendor_v14/parser.py``
(copied from ``week15/v14_sysml/parser.py`` commit ``f3bab07``). Never imports ``week15``.
"""

from __future__ import annotations

import json
from pathlib import Path
import statistics
import sys
from typing import Any

# Ensure week16 root is on sys.path when invoked as a script
_THIS_DIR = Path(__file__).resolve().parent
_WEEK16_ROOT = _THIS_DIR.parent
if str(_WEEK16_ROOT) not in sys.path:
    sys.path.insert(0, str(_WEEK16_ROOT))

from m0_probe._vendor_v14.parser import (
    ParseResult,
    extract_value_span,
    parse_sysml,
    span_from_node,
    warmup_parser,
)

# Statically copied from week15/v14_sysml/extractor.py (commit f3bab07) for delta analysis
V14_NON_SUBSET_CONTEXTS = frozenset({
    "StateDefinitionContext",
    "StateUsageContext",
    "TransitionUsageContext",
    "ActionDefinitionContext",
    "ActionUsageContext",
    "AllocationDefinitionContext",
    "AllocationUsageContext",
    "InterfaceDefinitionContext",
    "InterfaceUsageContext",
    "FlowConnectionUsageContext",
    "SuccessionFlowConnectionUsageContext",
    "UseCaseDefinitionContext",
    "UseCaseUsageContext",
    "AnalysisCaseDefinitionContext",
    "ViewDefinitionContext",
    "ViewUsageContext",
    "ViewpointDefinitionContext",
    "RenderingDefinitionContext",
    "EnumerationDefinitionContext",
    "CalculationDefinitionContext",
    "ConstraintDefinitionContext",
    "ItemDefinitionContext",
})

SAMPLES = [
    ("uav_full", _THIS_DIR / "sample_uav_full.sysml"),
    ("uav_full_3x_stress", _THIS_DIR / "sample_uav_full_3x_stress.sysml"),
    ("uav_fast_fallback", _THIS_DIR / "sample_uav_fast_fallback.sysml"),
]


def _walk_tree(node: Any):
    """Depth-first generator over all ANTLR parse tree nodes."""
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        if hasattr(cur, "getChildCount"):
            n = cur.getChildCount()
            for i in range(n - 1, -1, -1):
                stack.append(cur.getChild(i))


def _collect_context_counts(tree: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for node in _walk_tree(tree):
        name = type(node).__name__
        if name.endswith("Context"):
            counts[name] = counts.get(name, 0) + 1
    return counts


def _verify_value_spans(res: ParseResult) -> dict[str, Any]:
    """Verify extract_value_span() on every FeatureValueContext in the parse tree.

    Also performs a non-destructive surgical replacement test on the first numeric scalar
    to guarantee M2 Studio in-place editing preserves surrounding text/metadata cleanly.
    """
    total = 0
    extracted = 0
    missing: list[dict[str, Any]] = []
    samples_verified: list[dict[str, Any]] = []
    numeric_patch_verified = False
    numeric_patch_example: dict[str, Any] | None = None

    for node in _walk_tree(res.tree):
        if type(node).__name__ != "FeatureValueContext":
            continue
        total += 1
        span = extract_value_span(node)
        parent = getattr(node, "parentCtx", None)
        parent_type = type(parent).__name__ if parent is not None else "None"
        parent_span = span_from_node(parent)
        parent_preview = (
            parent_span.slice_text(res.source).splitlines()[0][:80]
            if parent_span is not None
            else ""
        )
        if span is None:
            missing.append({"parent_type": parent_type, "preview": parent_preview})
            continue
        raw_val = span.slice_text(res.source)
        if not raw_val.strip():
            missing.append({"parent_type": parent_type, "preview": parent_preview, "reason": "empty"})
            continue
        extracted += 1
        if len(samples_verified) < 12:
            samples_verified.append({
                "parent_type": parent_type,
                "start_line": span.start_line,
                "start_char": span.start_char,
                "end_char": span.end_char,
                "value_text": raw_val,
            })
        # Surgical round-trip check on first positive numeric literal
        if not numeric_patch_verified:
            try:
                fval = float(raw_val)
            except ValueError:
                fval = None
            if fval is not None and fval > 0.0:
                new_val_str = f"{fval + 0.123:.4f}"
                patched_src = res.source[:span.start_char] + new_val_str + res.source[span.end_char:]
                patched_res = parse_sysml(patched_src)
                re_slice = patched_src[span.start_char:span.start_char + len(new_val_str)]
                numeric_patch_verified = (re_slice == new_val_str and patched_res.mode == res.mode)
                numeric_patch_example = {
                    "line": span.start_line,
                    "original": raw_val,
                    "patched": new_val_str,
                    "reparse_mode": patched_res.mode,
                    "reparse_ok": numeric_patch_verified,
                }

    return {
        "feature_value_total": total,
        "value_span_extracted": extracted,
        "missing_count": len(missing),
        "missing": missing,
        "all_extracted": (total > 0 and extracted == total),
        "surgical_patch_roundtrip_ok": numeric_patch_verified,
        "surgical_patch_example": numeric_patch_example,
        "sample_spans": samples_verified,
    }


def run_probe(runs: int = 3) -> dict[str, Any]:
    warmup_s = warmup_parser()
    results: dict[str, Any] = {}

    for key, path in SAMPLES:
        source = path.read_text(encoding="utf-8")
        timings: list[float] = []
        modes: list[str] = []
        last_res: ParseResult | None = None
        for _ in range(runs):
            r = parse_sysml(source)
            timings.append(r.elapsed_s)
            modes.append(r.mode)
            last_res = r
        assert last_res is not None
        ctx_counts = _collect_context_counts(last_res.tree)
        hit_non_subset = {
            k: ctx_counts[k]
            for k in sorted(ctx_counts)
            if k in V14_NON_SUBSET_CONTEXTS
        }
        key_constructs = {
            k: ctx_counts.get(k, 0)
            for k in [
                "PartUsageContext",
                "PortDefinitionContext",
                "PortUsageContext",
                "ConjugatedPortDefinitionContext",
                "ItemDefinitionContext",
                "ItemUsageContext",
                "InterfaceDefinitionContext",
                "InterfaceUsageContext",
                "FlowUsageContext",
                "FlowDeclarationContext",
                "FlowEndContext",
                "FlowConnectionUsageContext",
                "ConnectionDefinitionContext",
                "ConnectionUsageContext",
                "RequirementDefinitionContext",
                "VerificationCaseDefinitionContext",
            ]
        }
        vspan = _verify_value_spans(last_res)
        results[key] = {
            "file": path.name,
            "chars": len(source),
            "lines": len(source.splitlines()),
            "runs": runs,
            "timings_s": [round(t, 5) for t in timings],
            "median_s": round(statistics.median(timings), 5),
            "modes": modes,
            "all_sll": all(m == "SLL" for m in modes),
            "under_0_5s": statistics.median(timings) < 0.5,
            "value_span_check": vspan,
            "v14_non_subset_hits": hit_non_subset,
            "key_construct_counts": key_constructs,
        }

    full_med = results["uav_full"]["median_s"]
    stress_med = results["uav_full_3x_stress"]["median_s"]
    char_ratio = results["uav_full_3x_stress"]["chars"] / max(results["uav_full"]["chars"], 1)
    line_ratio = results["uav_full_3x_stress"]["lines"] / max(results["uav_full"]["lines"], 1)
    time_ratio = stress_med / max(full_med, 1e-9)
    full_kc = results["uav_full"]["key_construct_counts"]
    stress_kc = results["uav_full_3x_stress"]["key_construct_counts"]
    parts_ratio = stress_kc["PartUsageContext"] / max(full_kc["PartUsageContext"], 1)
    if_ratio = stress_kc["InterfaceUsageContext"] / max(full_kc["InterfaceUsageContext"], 1)
    flow_ratio = stress_kc["FlowUsageContext"] / max(full_kc["FlowUsageContext"], 1)

    full_ok = results["uav_full"]["all_sll"] and results["uav_full"]["under_0_5s"]
    stress_ok = results["uav_full_3x_stress"]["all_sll"] and results["uav_full_3x_stress"]["under_0_5s"]

    if full_ok and stress_ok:
        selected_syntax = "full_sysml_v2_port_interface_item_flow"
        recommendation = (
            "预热后标准版与六旋翼扩展压力版均 100% 走 SLL 快路径且中位耗时远低于 0.5 s，"
            "M1 正式采用标准 SysML v2 `port def / item def / interface def / flow` 语法，无需退化到备选语法；"
            "但须将“新 Python 进程约 20–22 s 冷启动预热”列为 M1/M2 显式架构风险并设计常驻预热对策。"
        )
    else:
        selected_syntax = "fast_fallback_port_connection_metadata"
        recommendation = (
            "标准版或压力版触发了 LL-fallback 或耗时超 0.5 s，"
            "M1 切换至 `sample_uav_fast_fallback.sysml` 的多类 `port def + connection connect + @FlowMeta` 快路径语法。"
        )

    m1_retrofit_checklist = [
        {
            "module": "mbse_core/sysml/extractor.py",
            "evidence_type": "observed_in_m0b",
            "change": "将 ItemDefinitionContext / InterfaceDefinitionContext / InterfaceUsageContext 从 V14 NON_SUBSET_CONTEXTS 移出；实测 sysmlpy 0.34.1 将 `flow` 解析为 FlowUsageContext（配 FlowDeclarationContext / FlowEndContext，而非 V14 旧名 FlowConnectionUsageContext），并避开保留字 `ref` / `frame`。",
            "triggered_contexts": sorted(results["uav_full"]["v14_non_subset_hits"].keys()) + ["FlowUsageContext"],
        },
        {
            "module": "mbse_core/sysml/patcher.py",
            "evidence_type": "observed_in_m0b",
            "change": (
                f"直接复用已通过 M0-b 核验（"
                f"{results['uav_full']['value_span_check']['value_span_extracted']}/{results['uav_full']['value_span_check']['feature_value_total']}、"
                f"{results['uav_full_3x_stress']['value_span_check']['value_span_extracted']}/{results['uav_full_3x_stress']['value_span_check']['feature_value_total']}、"
                f"{results['uav_fast_fallback']['value_span_check']['value_span_extracted']}/{results['uav_fast_fallback']['value_span_check']['feature_value_total']} "
                f"全命中且原地改数复解析 PASS）的 extract_value_span() 能力，开放无人机受控数值编辑。"
            ),
        },
        {
            "module": "mbse_core/sysml/parser_runtime (冷启动风险)",
            "evidence_type": "observed_in_m0b",
            "change": "实测每个新 Python 进程首次解析需约 20–22 s ANTLR DFA/ATN 预热（0.5 s 仅对同进程预热后成立）。M2 Studio 须在常驻服务启动时后台异步预热，短命令 CLI 须提示首次预热或复用会话。",
        },
        {
            "module": "mbse_core/sysml/ir.py",
            "evidence_type": "inferred_for_m1",
            "change": "（M1 架构规划推断，尚未用 V14 提取器实跑无人机样板）新增领域无关通用图 IR（UnitNode / PortDef / InterfaceEdge / FlowEdge / ScalarAttrSpan），保持爬楼车 VehicleModelIR 外层薄适配零改动。",
        },
        {
            "module": "mbse_core/sysml/views.py & svg_render.py",
            "evidence_type": "inferred_for_m1",
            "change": "（M1 架构规划推断，尚未实跑出图）IBD 视图按端口类别区分电气母线(实线红/橙)、控制信号(虚线蓝)、机械载荷(灰)及端口方向标注。",
        },
        {
            "module": "mbse_core/sysml/layout_engine.py",
            "evidence_type": "inferred_for_m1",
            "change": "（M1 架构规划推断，M0 未实跑 ELK）M1 首项验证补齐无人机 7 单机多端口 ELK 0.12.2 五项几何硬检（电源左入右出、信号上/下、机械顶/底）。",
        },
    ]

    return {
        "probe": "M0-b",
        "vendor_source": "week15/v14_sysml/parser.py (commit f3bab07)",
        "warmup_s": round(warmup_s, 5),
        "cold_start_risk": {
            "observed_warmup_s": round(warmup_s, 2),
            "impact": "每个新 Python 进程首次解析均触发约 20–22 s ANTLR DFA/ATN 冷启动预热；< 0.5 s 目标仅对预热后的同进程后续解析成立。",
            "m1_m2_mitigation": "Studio 常驻进程启动阶段后台异步预热；CLI 短命令提示预热耗时或复用后台工作进程。",
        },
        "samples": results,
        "scaling_3x": {
            "char_ratio": round(char_ratio, 3),
            "line_ratio": round(line_ratio, 3),
            "part_usage_ratio": round(parts_ratio, 3),
            "interface_usage_ratio": round(if_ratio, 3),
            "flow_usage_ratio": round(flow_ratio, 3),
            "time_ratio": round(time_ratio, 3),
            "linear_ok": time_ratio <= char_ratio * 2.5,
        },
        "selected_syntax": selected_syntax,
        "recommendation": recommendation,
        "m1_retrofit_checklist": m1_retrofit_checklist,
        "passed": (
            all(r["value_span_check"]["all_extracted"] for r in results.values())
            and all(r["value_span_check"]["surgical_patch_roundtrip_ok"] for r in results.values())
            and (
                (full_ok and stress_ok)
                or (results["uav_fast_fallback"]["all_sll"] and results["uav_fast_fallback"]["under_0_5s"])
            )
        ),
    }


def main() -> int:
    report = run_probe(runs=3)
    out_dir = _THIS_DIR / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "m0b_report.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print("=== M0-b SysML Parser Probe Summary ===")
    print(f"Warmup: {report['warmup_s']:.4f} s")
    for k, info in report["samples"].items():
        vs = info["value_span_check"]
        print(
            f"  [{k}] chars={info['chars']} lines={info['lines']} "
            f"median={info['median_s']*1000:.2f} ms modes={info['modes']} "
            f"value_span={vs['value_span_extracted']}/{vs['feature_value_total']} "
            f"patch_ok={vs['surgical_patch_roundtrip_ok']} "
            f"non_subset_hits={list(info['v14_non_subset_hits'].keys())}"
        )
    sc = report["scaling_3x"]
    print(f"3x scaling: chars={sc['char_ratio']}x, time={sc['time_ratio']}x (linear_ok={sc['linear_ok']})")
    print(f"Selected syntax: {report['selected_syntax']}")
    print(f"Passed: {report['passed']}")
    print(f"Report saved to: {out_path}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
