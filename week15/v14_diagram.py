"""V14 SysML v2 offline 4-view diagram & export CLI.

Subcommands:
- ``build-from-design <确认设计.json> [--manifest <manifest.json>] --out <dir>``
- ``render <model.sysml> [--audit <spec_audit.json>] --out <dir>``
- ``golden [--out <dir>]``

100% offline: uses vendored ``studio_assets/vendor/elk.bundled.js`` and ``D:\\node.js\\node.exe``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

WEEK15_DIR = Path(__file__).resolve().parent
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

from v14_sysml import (  # noqa: E402
    SpecAudit,
    VehicleModelIR,
    build_four_views,
    build_from_design,
    build_layout_report,
    evaluate_judge_overlay,
    export_drawio,
    extract_ir,
    layout_views,
    load_typography,
    parse_sysml,
    render_html_preview,
    render_view_svg,
    validate_ir,
)

GOLDEN_FIXTURES_DIR = WEEK15_DIR / "tests" / "fixtures" / "golden_designs"
DEFAULT_GOLDEN_OUT_DIR = WEEK15_DIR / "outputs" / "m1-golden"

GOLDEN_CASES: tuple[tuple[str, str], ...] = (
    ("asym2_planar", "Asym2PlanarVehicle"),
    ("m5_arm_slider", "M5ArmSliderVehicle"),
    ("flat_cruise", "FlatCruiseVehicle"),
    ("four_wheel", "FourWheelVehicle"),
)


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _load_audit(path: Path | None) -> SpecAudit | None:
    if path is None:
        return None
    raw = _load_json(path)
    return SpecAudit(**raw)


def render_diagram_artifacts(
    ir: VehicleModelIR,
    sysml_text: str,
    out_dir: Path,
    *,
    audit: SpecAudit | None = None,
    layout_overrides_path: Path | None = None,
    judge_path: Path | None = None,
    judge_report: dict[str, Any] | None = None,
    write_model_files: bool = False,
) -> dict[str, Any]:
    """Build 4 views, run offline ELK layout + 5 hard checks, and write SVG / .drawio / HTML / report."""
    out_dir.mkdir(parents=True, exist_ok=True)
    views_dir = out_dir / "views"
    views_dir.mkdir(parents=True, exist_ok=True)

    if write_model_files:
        (out_dir / "model.sysml").write_text(sysml_text, encoding="utf-8")
        if audit is not None:
            (out_dir / "spec_audit.json").write_text(
                json.dumps(audit.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
    (out_dir / "ir.json").write_text(
        json.dumps(ir.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    overlay = None
    if judge_report is not None:
        overlay = evaluate_judge_overlay(ir, judge_report)
    elif judge_path is not None and Path(judge_path).is_file():
        overlay = evaluate_judge_overlay(ir, judge_path)

    bundle = build_four_views(ir, audit, judge_overlay=overlay)
    positioned = layout_views(bundle, overrides_path=layout_overrides_path)
    report = build_layout_report(ir.package_name, positioned)

    typography = load_typography()
    for view_name, pv in positioned.items():
        svg_str = render_view_svg(pv, inline_html=False, typography=typography)
        (views_dir / f"{view_name}.svg").write_text(svg_str, encoding="utf-8")

    drawio_xml = export_drawio(positioned)
    (out_dir / "diagram.drawio").write_text(drawio_xml, encoding="utf-8")

    html_str = render_html_preview(bundle, positioned, sysml_text, layout_report=report)
    (out_dir / "preview.html").write_text(html_str, encoding="utf-8")

    (out_dir / "layout_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return report


def cmd_build_from_design(args: argparse.Namespace) -> int:
    design_path = Path(args.design).resolve()
    manifest_path = Path(args.manifest).resolve() if args.manifest else None
    out_dir = Path(args.out).resolve()
    layout_path = Path(args.layout).resolve() if args.layout else None
    judge_path = Path(args.judge).resolve() if getattr(args, "judge", None) else None

    design_data = _load_json(design_path)
    manifest_data = _load_json(manifest_path) if manifest_path else None
    res = build_from_design(design_data, manifest_data, package_name=args.package_name)
    if res.status != "ok" or res.ir is None or res.sysml_text is None:
        print(
            json.dumps(
                {
                    "status": res.status,
                    "confirmation_reasons": res.confirmation_reasons,
                    "validation_errors": [str(e) for e in (res.validation.errors if res.validation else [])],
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    report = render_diagram_artifacts(
        res.ir,
        res.sysml_text,
        out_dir,
        audit=res.audit,
        layout_overrides_path=layout_path,
        write_model_files=True,
    )
    print(json.dumps({"status": "ok", "out": str(out_dir), "layout_report": report}, ensure_ascii=False, indent=2))
    return 0 if report["all_views_passed"] else 1


def cmd_render(args: argparse.Namespace) -> int:
    sysml_path = Path(args.sysml).resolve()
    audit_path = Path(args.audit).resolve() if args.audit else None
    out_dir = Path(args.out).resolve()
    layout_path = Path(args.layout).resolve() if args.layout else None
    judge_path = Path(args.judge).resolve() if getattr(args, "judge", None) else None

    sysml_text = sysml_path.read_text(encoding="utf-8-sig")
    parsed = parse_sysml(sysml_text)
    ir = extract_ir(parsed)
    audit = _load_audit(audit_path)
    validation = validate_ir(ir, audit=audit)
    if not validation.ok:
        print(
            json.dumps(
                {
                    "status": "validation_failed",
                    "errors": [str(e) for e in validation.errors],
                    "warnings": [str(w) for w in validation.warnings],
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    report = render_diagram_artifacts(
        ir,
        sysml_text,
        out_dir,
        audit=audit,
        layout_overrides_path=layout_path,
        judge_path=judge_path,
        write_model_files=False,
    )
    print(json.dumps({"status": "ok", "out": str(out_dir), "layout_report": report}, ensure_ascii=False, indent=2))
    return 0 if report["all_views_passed"] else 1


def cmd_golden(args: argparse.Namespace) -> int:
    out_root = Path(args.out).resolve() if args.out else DEFAULT_GOLDEN_OUT_DIR
    out_root.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {}
    all_ok = True

    for slug, pkg_name in GOLDEN_CASES:
        fix_dir = GOLDEN_FIXTURES_DIR / slug
        design_data = _load_json(fix_dir / "确认设计.json")
        manifest_data = _load_json(fix_dir / "manifest.json")
        res = build_from_design(design_data, manifest_data, package_name=pkg_name)
        if res.status != "ok" or res.ir is None or res.sysml_text is None:
            print(f"[FAIL] {slug}: build_from_design status={res.status}", file=sys.stderr)
            return 2
        case_out = out_root / slug
        report = render_diagram_artifacts(
            res.ir,
            res.sysml_text,
            case_out,
            audit=res.audit,
            write_model_files=True,
        )
        summary[slug] = report
        if not report["all_views_passed"]:
            all_ok = False

    print(json.dumps({"status": "ok" if all_ok else "geometry_failed", "out": str(out_root), "cases": summary}, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v14_diagram.py",
        description="V14 SysML v2 offline 4-view ELK layout & SVG/.drawio/HTML exporter.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build-from-design", help="Build model.sysml + audit + all 4 views from confirmed design JSON.")
    p_build.add_argument("design", help="Path to 确认设计.json")
    p_build.add_argument("--manifest", default=None, help="Optional path to manifest.json")
    p_build.add_argument("--package-name", default=None, help="Optional SysML package identifier override")
    p_build.add_argument("--layout", default=None, help="Optional layout.json manual coordinate overrides")
    p_build.add_argument("--out", required=True, help="Output directory")
    p_build.set_defaults(func=cmd_build_from_design)

    p_render = sub.add_parser("render", help="Render existing model.sysml (+ optional spec_audit.json) to SVG/.drawio/HTML.")
    p_render.add_argument("sysml", help="Path to model.sysml")
    p_render.add_argument("--audit", default=None, help="Optional path to spec_audit.json")
    p_render.add_argument("--layout", default=None, help="Optional layout.json manual coordinate overrides")
    p_render.add_argument("--judge", default=None, help="Optional judge.json simulation result overlay")
    p_render.add_argument("--out", required=True, help="Output directory")
    p_render.set_defaults(func=cmd_render)

    p_golden = sub.add_parser("golden", help="Generate all M1a + M1b artifacts for all 4 golden fixtures.")
    p_golden.add_argument("--out", default=None, help=f"Output root directory (default: {DEFAULT_GOLDEN_OUT_DIR})")
    p_golden.set_defaults(func=cmd_golden)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
