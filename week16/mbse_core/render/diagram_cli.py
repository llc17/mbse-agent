"""Unified domain-agnostic ``v15 diagram`` CLI router.

Design invariants:
- ZERO imports from ``v14_*``!
- Renders arbitrary standalone ``.sysml`` files (e.g. ``m0_probe/sample_uav_full.sysml``)
  or non-V14 projects directly via the ``mbse_core`` multi-view pipeline
  (BDD + IBD + RequirementView + GridView -> SVG + Draw.io + offline HTML + layout_report.json).
- Delegates stair-climber projects and V14 legacy subcommands (``build-from-design``, ``golden``)
  through ``registry.get("stair_climber").dispatch_cli("diagram", ...)``.
- Strictly enforces ``assert_writable_project_dir`` on all output directories so ``week14``/``week15``
  can never be mutated.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from mbse_core.registry import DomainRegistry, UnknownDomainError
from mbse_core.runtime.project_store import (
    ProjectIdentityError,
    ProjectPathError,
    ReadonlyLegacyPathError,
    assert_writable_project_dir,
    read_project_manifest,
)
from packs.protocol import EidsPolicyAwarePack

from .drawio_export import export_drawio
from .html_preview import render_html_preview
from .layout_engine import build_layout_report, layout_views
from .svg_render import render_view_svg, verify_svg_bounds
from .view_types import load_typography

_LEGACY_V14_SUBCOMMANDS = frozenset({"build-from-design", "golden"})


def _extract_out_args(tokens: Sequence[str]) -> list[str]:
    """Extract EVERY ``--out <val>`` / ``--out=<val>`` (and ``-o`` / ``--ou`` prefix) occurrence."""
    outs: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok in ("--out", "--ou", "-o"):
            if i + 1 < len(tokens):
                outs.append(tokens[i + 1])
                i += 2
                continue
        elif tok.startswith("--out=") or tok.startswith("--ou=") or tok.startswith("-o="):
            outs.append(tok.split("=", 1)[1])
        i += 1
    return outs


def _guard_all_out_args(tokens: Sequence[str]) -> None:
    """Enforce ``assert_writable_project_dir`` on every output path argument."""
    for raw_out in _extract_out_args(tokens):
        if raw_out.strip():
            assert_writable_project_dir(Path(raw_out))


def _resolve_pack_eids_policy(pack: Any) -> Any:
    if pack is None:
        return None
    from mbse_core.eids.projector import EidsProjectionPolicy

    candidate: Any = None
    if isinstance(pack, EidsPolicyAwarePack) or callable(getattr(pack, "get_eids_policy", None)):
        candidate = pack.get_eids_policy()
    if not isinstance(candidate, EidsProjectionPolicy):
        candidate = getattr(pack, "eids_policy", None)
    return candidate if isinstance(candidate, EidsProjectionPolicy) else None


def render_generic_sysml_artifacts(
    sysml_path: Path,
    out_dir: Path,
    *,
    layout_overrides_path: Path | None = None,
    judge_path: Path | None = None,
    include_requirements: bool = True,
    include_grid: bool = True,
    eids_policy: Any = None,
    domain: str = "generic",
) -> dict[str, Any]:
    """Parse, validate, lay out, and render a generic SysML v2 file into SVG/Draw.io/HTML artifacts."""
    from mbse_core.eids.checker import check_eids_view
    from mbse_core.eids.judge_eval import evaluate_requirements, load_judge_input
    from mbse_core.eids.projector import project_generic_ir_to_eids
    from mbse_core.sysml.generic_extractor import extract_generic_ir
    from mbse_core.sysml.generic_validator import validate_generic_ir
    from mbse_core.sysml.generic_views import build_generic_views
    from mbse_core.sysml.parser import ensure_parser_warmed, parse_sysml

    safe_out = assert_writable_project_dir(out_dir)
    sysml_file = Path(sysml_path).resolve()
    if not sysml_file.is_file():
        raise FileNotFoundError(f"未找到 SysML 文件：{sysml_file}")

    ensure_parser_warmed(announce=False)
    raw_bytes = sysml_file.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    sysml_text = raw_bytes.decode("utf-8-sig")
    parsed = parse_sysml(sysml_text)
    ir = extract_generic_ir(parsed)
    validation = validate_generic_ir(ir)
    if not validation.ok:
        return {
            "status": "validation_failed",
            "sysml_path": str(sysml_file),
            "parse_mode": parsed.mode,
            "errors": [str(e) for e in validation.errors],
            "warnings": [str(w) for w in validation.warnings],
        }

    metric_aliases = (
        eids_policy.metric_aliases
        if eids_policy is not None and getattr(eids_policy, "metric_aliases", None)
        else None
    )
    field_catalog = (
        eids_policy.field_catalog
        if eids_policy is not None and getattr(eids_policy, "field_catalog", None)
        else None
    )
    domain_hooks = (
        eids_policy.domain_hooks
        if eids_policy is not None and getattr(eids_policy, "domain_hooks", None)
        else ()
    )

    judge_input = load_judge_input(judge_path)
    judge_outcomes = (
        evaluate_requirements(ir.requirements, judge_input, metric_aliases=metric_aliases)
        if judge_input is not None
        else None
    )

    typography = load_typography()
    bundle = build_generic_views(
        ir,
        typography=typography,
        include_requirements=include_requirements,
        include_grid=include_grid,
        judge_outcomes=judge_outcomes,
        field_catalog=field_catalog,
    )
    positioned = layout_views(bundle, overrides_path=layout_overrides_path)
    report = build_layout_report(ir.package_name, positioned)

    safe_out.mkdir(parents=True, exist_ok=True)
    views_dir = safe_out / "views"
    views_dir.mkdir(parents=True, exist_ok=True)

    svg_files: dict[str, str] = {}
    svg_bounds: dict[str, dict[str, Any]] = {}
    all_bounds_ok = True
    for view_name, pv in positioned.items():
        svg_str = render_view_svg(pv, inline_html=False, typography=typography)
        svg_path = views_dir / f"{view_name}.svg"
        svg_path.write_text(svg_str, encoding="utf-8")
        svg_files[view_name] = str(svg_path.resolve())
        bcheck = verify_svg_bounds(pv, typography=typography)
        svg_bounds[view_name] = bcheck
        if not bcheck["all_in_bounds"]:
            all_bounds_ok = False

    report["svg_bounds"] = svg_bounds
    report["all_svg_in_bounds"] = all_bounds_ok

    drawio_path = safe_out / "diagram.drawio"
    drawio_path.write_text(export_drawio(positioned), encoding="utf-8")

    html_path = safe_out / "preview.html"
    html_path.write_text(
        render_html_preview(bundle, positioned, sysml_text, layout_report=report),
        encoding="utf-8",
    )

    ir_path = safe_out / "ir.json"
    ir_path.write_text(json.dumps(ir.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    report_path = safe_out / "layout_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    eids_summary_dict: dict[str, Any] | None = None
    if eids_policy is not None and domain_hooks:
        eids_view = project_generic_ir_to_eids(
            ir,
            domain=domain,
            judge_metrics=judge_input,
            source_sha256=source_sha256,
            policy=eids_policy,
        )
        eids_chk = check_eids_view(
            eids_view,
            domain_hooks=domain_hooks,
            attach=True,
            expected_source_sha256=source_sha256,
        )
        eids_summary_dict = eids_chk.to_dict()

    all_ok = bool(report["all_views_passed"] and all_bounds_ok)
    out_payload: dict[str, Any] = {
        "status": "ok" if all_ok else "geometry_failed",
        "renderer": "mbse_core",
        "sysml_path": str(sysml_file),
        "parse_mode": parsed.mode,
        "package_name": ir.package_name,
        "out": str(safe_out),
        "views": list(positioned.keys()),
        "has_grid": bundle.grid_view is not None,
        "files": {
            "views": svg_files,
            "drawio": str(drawio_path.resolve()),
            "preview_html": str(html_path.resolve()),
            "layout_report": str(report_path.resolve()),
            "ir_json": str(ir_path.resolve()),
        },
        "validation_warnings": [str(w) for w in validation.warnings],
        "layout_report": report,
    }
    if judge_outcomes is not None:
        out_payload["judge_outcomes"] = {rid: out.to_dict() for rid, out in judge_outcomes.items()}
    if eids_summary_dict is not None:
        out_payload["eids_summary"] = eids_summary_dict
    return out_payload


def _delegate_stair_climber_diagram(argv: list[str], registry: DomainRegistry | None) -> int:
    if registry is None or not registry.has("stair_climber"):
        print("错误：未注册 stair_climber 领域包，无法委托执行 V14 兼容出图子命令。", file=sys.stderr)
        return 2
    return int(registry.get("stair_climber").dispatch_cli("diagram", argv))


def _is_stair_climber_project(target_dir: Path, registry: DomainRegistry | None) -> bool:
    if not target_dir.is_dir():
        return False
    try:
        manifest = read_project_manifest(target_dir, allow_legacy_fallback=True)
        return manifest.domain == "stair_climber"
    except (ProjectIdentityError, ProjectPathError, OSError):
        return False


def _cmd_render(argv: list[str], registry: DomainRegistry | None) -> int:
    parser = argparse.ArgumentParser(
        prog="v15 diagram render",
        description="离线渲染 SysML v2 模型或项目目录（产出 BDD/IBD/Requirement/Grid、SVG、Draw.io 与离线 HTML）。",
    )
    parser.add_argument("target", help="SysML 文件路径（*.sysml）或项目目录路径")
    parser.add_argument("--out", required=True, help="输出目录路径（严禁指向 week14/week15）")
    parser.add_argument("--audit", default=None, help="可选：V14 爬楼车 spec_audit.json 路径")
    parser.add_argument("--layout", default=None, help="可选：layout.json 手工坐标覆盖路径")
    parser.add_argument("--judge", default=None, help="可选：judge.json 仿真判读指标路径")
    parser.add_argument("--no-requirements", dest="no_requirements", action="store_true", help="跳过 RequirementView")
    parser.add_argument("--no-grid", dest="no_grid", action="store_true", help="跳过 GridView 参数/需求表")
    parser.add_argument("--generic", dest="force_generic", action="store_true", help="强制使用 mbse_core 通用渲染链")
    parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出结果")
    args = parser.parse_args(argv)

    target_path = Path(args.target).resolve()
    out_dir = Path(args.out).resolve()

    try:
        _guard_all_out_args(argv)
        assert_writable_project_dir(out_dir)
    except (ProjectPathError, ReadonlyLegacyPathError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    # Delegate stair_climber projects (unless --generic is explicitly requested)
    if not args.force_generic:
        if target_path.is_dir() and _is_stair_climber_project(target_path, registry):
            sysml_in_dir = target_path / "model.sysml"
            if not sysml_in_dir.is_file():
                print(f"错误：项目目录缺少 model.sysml：{target_path}", file=sys.stderr)
                return 1
            fwd = ["render", str(sysml_in_dir), "--out", str(out_dir)]
            audit_p = args.audit or (str(target_path / "spec_audit.json") if (target_path / "spec_audit.json").is_file() else None)
            if audit_p:
                fwd.extend(["--audit", audit_p])
            eff_layout_sc = args.layout or (str(target_path / "layout.json") if (target_path / "layout.json").is_file() else None)
            if eff_layout_sc:
                fwd.extend(["--layout", eff_layout_sc])
            eff_judge_sc = args.judge or (str(target_path / "judge.json") if (target_path / "judge.json").is_file() else None)
            if eff_judge_sc:
                fwd.extend(["--judge", eff_judge_sc])
            return _delegate_stair_climber_diagram(fwd, registry)
        if target_path.is_file() and args.audit is not None and registry is not None and registry.has("stair_climber"):
            fwd = ["render", str(target_path), "--audit", args.audit, "--out", str(out_dir)]
            if args.layout:
                fwd.extend(["--layout", args.layout])
            if args.judge:
                fwd.extend(["--judge", args.judge])
            return _delegate_stair_climber_diagram(fwd, registry)

    sysml_file = (target_path / "model.sysml") if target_path.is_dir() else target_path
    if args.layout:
        layout_p: Path | None = Path(args.layout).resolve()
    elif target_path.is_dir() and (target_path / "layout.json").is_file():
        layout_p = (target_path / "layout.json").resolve()
    else:
        layout_p = None

    if args.judge:
        judge_p: Path | None = Path(args.judge).resolve()
    elif target_path.is_dir() and (target_path / "judge.json").is_file():
        judge_p = (target_path / "judge.json").resolve()
    else:
        judge_p = None

    resolved_policy: Any = None
    resolved_domain = "generic"
    if target_path.is_dir() and registry is not None:
        try:
            pack_obj, manifest_obj = registry.resolve_for_project(target_path, allow_legacy_fallback=False)
            resolved_domain = manifest_obj.domain
            resolved_policy = _resolve_pack_eids_policy(pack_obj)
        except (ProjectIdentityError, ProjectPathError, UnknownDomainError, OSError):
            pass

    from mbse_core.sysml.parser import SysMLSyntaxError

    try:
        result = render_generic_sysml_artifacts(
            sysml_file,
            out_dir,
            layout_overrides_path=layout_p,
            judge_path=judge_p,
            include_requirements=not args.no_requirements,
            include_grid=not args.no_grid,
            eids_policy=resolved_policy,
            domain=resolved_domain,
        )
    except (FileNotFoundError, SysMLSyntaxError, ProjectPathError, ReadonlyLegacyPathError, ValueError, OSError) as exc:
        if args.as_json:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 1

    if result["status"] == "validation_failed":
        if args.as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print("错误：SysML 语义校验未通过：", file=sys.stderr)
            for err in result.get("errors", []):
                print(f"  - {err}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        rep = result["layout_report"]
        print(
            f"[v15 diagram] {result['status']} · {result['package_name']} "
            f"({', '.join(result['views'])}{' + GridView' if result['has_grid'] else ''})"
        )
        print(f"  输出目录：{result['out']}")
        print(
            f"  几何硬检：{'ALL PASS' if rep['all_views_passed'] else 'FAIL'} · "
            f"SVG 零裁切：{'PASS' if rep['all_svg_in_bounds'] else 'FAIL'}"
        )
    return 0 if result["status"] == "ok" else 1


def _print_help() -> None:
    print(
        "V15 多领域离线出图工具（v15 diagram）\n\n"
        "子命令：\n"
        "  v15 diagram render <model.sysml|项目目录> --out <目录> [--judge <json>] [--layout <json>] [--json]\n"
        "      使用 mbse_core 渲染链产出 BDD / IBD / RequirementView / GridView、SVG、Draw.io 与离线 HTML。\n"
        "      （若目标为爬楼车项目，自动委托 stair_climber 领域包；加 --generic 可强制走通用渲染链）\n"
        "  v15 diagram build-from-design ...   委托爬楼车领域包（V14 兼容）\n"
        "  v15 diagram golden ...              委托爬楼车领域包（V14 兼容）\n"
    )


def run_diagram_cli(
    argv: list[str],
    *,
    registry: DomainRegistry | None = None,
) -> int:
    """Entrypoint invoked by ``v15.py`` for ``v15 diagram ...``."""
    raw = list(argv)
    if not raw or raw[0] in ("-h", "--help", "help"):
        _print_help()
        return 0

    subcmd, rest = raw[0], raw[1:]
    if subcmd == "render":
        return _cmd_render(rest, registry)
    if subcmd in _LEGACY_V14_SUBCOMMANDS:
        # Guard ALL --out <val> / --out=<val> occurrences against readonly week14/week15 before delegating
        try:
            _guard_all_out_args(rest)
        except (ProjectPathError, ReadonlyLegacyPathError) as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        return _delegate_stair_climber_diagram(raw, registry)

    print(f"错误：未识别的 v15 diagram 子命令：{subcmd!r}（运行 v15 diagram --help 查看帮助）", file=sys.stderr)
    return 2


__all__ = ["render_generic_sysml_artifacts", "run_diagram_cli"]
