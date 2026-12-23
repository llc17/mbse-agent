"""V14 Unified CLI Entrypoint (`v14 studio`, `v14 diagram`, `v14 confirm`, `v14 generate`, `v14 sync`, `v14 chat`, ...).

Strictly confined to ``D:\\mbse\\week15``. Never modifies ``D:\\mbse\\week14``.
Zero DeepSeek API calls in M2 commands.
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

from v14_core.v14_budget import inspect_shared_budget  # noqa: E402
from v14_core.v14_control_rewrite import inspect_control_rewrite_budget  # noqa: E402
from v14_core.v14_improve_control import (  # noqa: E402
    DEFAULT_MAX_ROUNDS,
    format_improve_control_brief,
    run_v14_improve_control,
)
from v14_core.v14_pipeline import (  # noqa: E402
    format_project_status_text,
    inspect_project_state,
)
from v14_core.v14_post_sim import (  # noqa: E402
    FOLLOW_UP_TOPICS,
    run_v14_diagnose,
    run_v14_follow_up,
    run_v14_readback_drill,
    run_v14_reopen,
)
from v14_core.v14_project_base import (  # noqa: E402
    add_front_half_commands,
    assert_writable_project_dir,
    resolve_project_dir,
    run_cli_safely,
)
from v14_core.v14_review_sync import format_diagram_ready_notice  # noqa: E402
from v14_core.v14_workflow import (  # noqa: E402
    check_v14_sources,
    confirm_v14_project,
    format_judge_brief,
    generate_v14_modelica,
    parse_v14_project,
    run_v14_compile,
    run_v14_judge,
    run_v14_omc_pipeline,
    run_v14_readback,
    run_v14_simulate,
)
from v14_sysml.builder import build_from_design  # noqa: E402
from v14_sysml.extractor import extract_ir  # noqa: E402
from v14_sysml.judge_overlay import evaluate_judge_overlay  # noqa: E402
from v14_sysml.parser import parse_sysml  # noqa: E402
from v14_sysml.patcher import PatchEdit, patch_project_files  # noqa: E402
from v14_sysml.sync_engine import sync_project  # noqa: E402


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_studio(args: argparse.Namespace) -> int:
    import v14_studio

    pdir = resolve_project_dir(args.project_dir)
    studio_argv = [str(pdir), "--host", args.host, "--port", str(args.port)]
    if args.readonly:
        studio_argv.append("--readonly")
    if args.open_browser:
        studio_argv.append("--open")
    return v14_studio.main(studio_argv)


def cmd_diagram(args: argparse.Namespace) -> int:
    import v14_diagram

    return v14_diagram.main(args.diagram_args)


def cmd_build_sysml(args: argparse.Namespace) -> int:
    import v14_diagram

    pdir = assert_writable_project_dir(resolve_project_dir(args.project_dir))
    pdir.mkdir(parents=True, exist_ok=True)
    design_path = Path(args.design) if args.design else (pdir / "确认设计.json")
    if not design_path.is_file():
        print(f"错误：未找到设计 JSON 文件：{design_path}", file=sys.stderr)
        return 1
    manifest_path: Path | None = None
    if args.manifest:
        manifest_path = Path(args.manifest)
        if not manifest_path.is_file():
            print(f"错误：未找到 manifest 文件：{manifest_path}", file=sys.stderr)
            return 1
    elif (pdir / "manifest.json").is_file():
        manifest_path = pdir / "manifest.json"

    design_data = json.loads(design_path.read_text(encoding="utf-8-sig"))
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8-sig")) if manifest_path is not None else None
    res = build_from_design(design_data, manifest_data, package_name=args.package_name)
    if res.status != "ok" or res.ir is None or res.sysml_text is None:
        _print_json({
            "status": res.status,
            "confirmation_reasons": res.confirmation_reasons,
            "validation_errors": [str(e) for e in (res.validation.errors if res.validation else [])],
        })
        return 2

    if args.no_render:
        (pdir / "model.sysml").write_text(res.sysml_text, encoding="utf-8")
        if res.audit is not None:
            (pdir / "spec_audit.json").write_text(
                json.dumps(res.audit.to_dict(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if getattr(args, "as_json", False):
            _print_json({
                "status": "ok",
                "project_dir": str(pdir),
                "package_name": res.ir.package_name,
                "backend_hint": res.ir.backend_hint,
                "rendered": False,
            })
        else:
            print(
                format_diagram_ready_notice(
                    pdir,
                    rendered=False,
                    backend_hint=res.ir.backend_hint,
                    package_name=res.ir.package_name,
                )
            )
        return 0

    report = v14_diagram.render_diagram_artifacts(
        res.ir,
        res.sysml_text,
        pdir,
        audit=res.audit,
        write_model_files=True,
    )
    if getattr(args, "as_json", False):
        _print_json({
            "status": "ok" if report["all_views_passed"] else "geometry_failed",
            "project_dir": str(pdir),
            "package_name": res.ir.package_name,
            "backend_hint": res.ir.backend_hint,
            "rendered": True,
            "layout_report": report,
        })
    else:
        print(
            format_diagram_ready_notice(
                pdir,
                rendered=True,
                all_views_passed=bool(report["all_views_passed"]),
                backend_hint=res.ir.backend_hint,
                package_name=res.ir.package_name,
            )
        )
    return 0 if report["all_views_passed"] else 1


def cmd_confirm(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = confirm_v14_project(pdir, actor=args.actor, note=args.note)
    _print_json(res)
    return 0 if res.get("status") == "CONFIRMED" else 1


def cmd_generate(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    rewrite_ctrl: bool | None = None
    if getattr(args, "rewrite_control", False):
        rewrite_ctrl = True
    elif getattr(args, "no_rewrite_control", False):
        rewrite_ctrl = False
    res = generate_v14_modelica(
        pdir,
        control_source_mo=args.control_source,
        model_name=args.model_name,
        servo_gain_policy=args.servo_gain_policy,
        rewrite_control=rewrite_ctrl,
        allow_wheel_only_fallback=bool(getattr(args, "free_generic_control", False)),
    )
    _print_json(res)
    if res.get("status") == "PASS":
        return 0
    sync_status = res.get("sync_status")
    if sync_status == "control_rewrite_confirmation_required":
        return 5
    if sync_status in (
        "budget_authorization_required",
        "budget_binding_mismatch",
        "budget_exhausted",
        "unresolved_slots_blocked",
    ):
        return 6
    return 1


def cmd_sync(args: argparse.Namespace) -> int:
    pdir = assert_writable_project_dir(resolve_project_dir(args.project_dir))
    res = sync_project(
        pdir,
        confirm_backend_switch=args.confirm_backend_switch,
        rewrite_control=args.rewrite_control,
        allow_wheel_only_fallback=bool(getattr(args, "free_generic_control", False)),
        control_source_mo=args.control_source,
        model_name=args.model_name,
        servo_gain_policy=args.servo_gain_policy,
        force_derive_version=args.force_new_version,
    )
    _print_json(res.to_dict())
    if res.status == "ok":
        return 0
    if res.status == "backend_switch_confirmation_required":
        return 3
    if res.status == "control_rewrite_confirmation_required":
        return 5
    if res.status in (
        "budget_authorization_required",
        "budget_binding_mismatch",
        "budget_exhausted",
        "unresolved_slots_blocked",
    ):
        return 6
    return 1


def cmd_status(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.name)
    state = inspect_project_state(pdir)
    if getattr(args, "as_json", False):
        _print_json(state.to_dict())
    else:
        print(format_project_status_text(state))
    return 0 if state.exists else 1


def cmd_budget_status(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    sysml_sha = None
    if (pdir / "model.sysml").is_file():
        from hashlib import sha256
        sysml_sha = sha256((pdir / "model.sysml").read_bytes()).hexdigest()
    res = inspect_shared_budget(pdir, current_sysml_sha256=sysml_sha)
    out = {k: v for k, v in res.items() if k != "budget"}
    _print_json(out)
    return 0 if res.get("authorized") else 1


def cmd_patch(args: argparse.Namespace) -> int:
    pdir = assert_writable_project_dir(resolve_project_dir(args.project_dir))
    edits: list[PatchEdit] = []
    for item in args.set_attr or []:
        if "=" not in item:
            print(f"参数格式错误（须为 path=value）：{item}", file=sys.stderr)
            return 2
        k, v = item.split("=", 1)
        edits.append(PatchEdit.attribute(k.strip(), v.strip()))
    for item in args.set_doc or []:
        if "=" not in item:
            print(f"说明格式错误（须为 target=text）：{item}", file=sys.stderr)
            return 2
        k, v = item.split("=", 1)
        edits.append(PatchEdit.doc(k.strip(), v.strip()))
    res = patch_project_files(
        pdir,
        edits,
        unlock_confirmed=args.unlock_confirmed,
        expected_sysml_sha256=args.expected_sha256,
        allow_planar_symmetry_break=not args.strict_planar_symmetry,
    )
    _print_json(res.to_dict())
    if res.status == "ok":
        return 0
    if res.status == "locked_confirmation_required":
        return 4
    return 1


def cmd_check_sources(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = check_v14_sources(pdir)
    _print_json(res)
    return 0 if res.get("status") == "PASS" else 1


def cmd_parse(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = parse_v14_project(pdir)
    _print_json(res)
    return 0 if res.get("status") == "PASS" else 1


def cmd_omc_run(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = run_v14_omc_pipeline(
        pdir,
        timeout_compile_s=args.compile_timeout,
        timeout_sim_s=args.sim_timeout,
    )
    _print_json(res)
    return 0 if res.get("status") == "PASS" else 1


def cmd_compile(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = run_v14_compile(pdir, timeout_compile_s=args.compile_timeout)
    _print_json(res)
    return 0 if res.get("status") == "PASS" else 1


def cmd_simulate(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = run_v14_simulate(pdir, timeout_sim_s=args.sim_timeout)
    _print_json(res)
    return 0 if res.get("status") == "PASS" else 1


def cmd_readback(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = run_v14_readback(pdir)
    _print_json(res)
    return 0 if res.get("status") == "PASS" else 1


def cmd_judge(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    res = run_v14_judge(pdir, recompute=bool(getattr(args, "recompute", False)))
    if getattr(args, "brief", False):
        print(format_judge_brief(res, project_name=pdir.name))
    else:
        _print_json(res)
    return 0 if res.get("analysis_status") == "PASS" else 1


def cmd_judge_overlay(args: argparse.Namespace) -> int:
    pdir = resolve_project_dir(args.project_dir)
    sysml_text = (pdir / "model.sysml").read_text(encoding="utf-8-sig")
    ir = extract_ir(parse_sysml(sysml_text))
    judge_path = Path(args.judge) if args.judge else (pdir / "judge.json")
    overlay = evaluate_judge_overlay(ir, judge_path if judge_path.is_file() else None)
    _print_json(overlay.to_dict())
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    def _do() -> int:
        pdir = resolve_project_dir(args.project_dir)
        res = run_v14_diagnose(
            pdir,
            version=getattr(args, "version", None),
            best=bool(getattr(args, "best", False)),
            save=bool(getattr(args, "save", False)),
        )
        if getattr(args, "as_json", False):
            out = {k: v for k, v in res.items() if k != "brief_text"}
            _print_json(out)
        else:
            print(res["brief_text"])
            if res.get("evidence_path"):
                print(f"\n已保存诊断 JSON：{res['evidence_path']}")
        return 0

    return run_cli_safely(_do)


def cmd_follow_up(args: argparse.Namespace) -> int:
    def _do() -> int:
        pdir = resolve_project_dir(args.project_dir)
        res = run_v14_follow_up(
            pdir,
            topic=str(getattr(args, "topic", "全程") or "全程"),
            step=getattr(args, "step", None),
            version=getattr(args, "version", None),
            best=bool(getattr(args, "best", False)),
        )
        if getattr(args, "brief", False) and not getattr(args, "as_json", False):
            print(res["brief_text"])
        else:
            out = {k: v for k, v in res.items() if k != "brief_text"}
            _print_json(out)
        return 0

    return run_cli_safely(_do)


def cmd_reopen(args: argparse.Namespace) -> int:
    def _do() -> int:
        pdir = resolve_project_dir(args.project_dir)
        res = run_v14_reopen(
            pdir,
            version=getattr(args, "version", None),
            best=bool(getattr(args, "best", False)),
        )
        if getattr(args, "as_json", False):
            out = {k: v for k, v in res.items() if k != "brief_text"}
            _print_json(out)
        else:
            print(res["brief_text"])
        return 0

    return run_cli_safely(_do)


def cmd_improve_control(args: argparse.Namespace) -> int:
    def _do() -> int:
        pdir = resolve_project_dir(args.project_dir)
        res = run_v14_improve_control(
            pdir,
            max_rounds=int(getattr(args, "max_rounds", DEFAULT_MAX_ROUNDS)),
            no_primitives=bool(getattr(args, "no_primitives", False)),
            run_initial=bool(getattr(args, "run_initial", False)),
            refresh_views=not bool(getattr(args, "no_render", False)),
            compile_timeout_s=int(getattr(args, "compile_timeout", 300)),
            sim_timeout_s=int(getattr(args, "sim_timeout", 300)),
        )
        if getattr(args, "as_json", False):
            _print_json(res)
        else:
            print(format_improve_control_brief(res))
        return 0 if res.get("status") in ("PASS", "IMPROVED", "already_completed", "hard_bottleneck_early_stop") else 1

    return run_cli_safely(_do)


def cmd_readback_drill(args: argparse.Namespace) -> int:
    def _do() -> int:
        pdir = resolve_project_dir(args.project_dir)
        res = run_v14_readback_drill(pdir, version=getattr(args, "version", None))
        _print_json(res)
        return 0 if res.get("status") == "PASS" else 1

    return run_cli_safely(_do)


def cmd_chat(args: argparse.Namespace) -> int:
    import v14_chat

    return v14_chat.main(args.chat_args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v14",
        description="V14 MBSE SysML 唯一正本建模、出图、常驻工作台与确定性数值同步 CLI。",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    add_front_half_commands(sub)
    p_status = sub.choices.get("status")
    if p_status is not None:
        p_status.add_argument("--json", dest="as_json", action="store_true", help="输出结构化项目状态 JSON")
        p_status.set_defaults(func=cmd_status)

    p_bs = sub.add_parser("build-sysml", help="由结构化设计 JSON 确定性生成 model.sysml、spec_audit.json 与四视图。")
    p_bs.add_argument("project_dir", help="项目名（projects/<项目名>）或目录路径")
    p_bs.add_argument("--design", default=None, help="确认设计.json 路径（省略自动取项目内 确认设计.json）")
    p_bs.add_argument("--manifest", default=None, help="可选 manifest.json 路径（省略自动探测项目内 manifest.json）")
    p_bs.add_argument("--package-name", default=None, help="可选 SysML 顶层包名覆盖")
    p_bs.add_argument("--no-render", action="store_true", help="仅生成 model.sysml 与 spec_audit.json，不渲染四视图")
    p_bs.add_argument("--json", dest="as_json", action="store_true", help="以原始 JSON 输出详细出图报告")
    p_bs.set_defaults(func=cmd_build_sysml)

    p_studio = sub.add_parser("studio", help="启动常驻本地工作台（零 CDN、离线 ELK、实时监听与受控改数）。")
    p_studio.add_argument("project_dir", help="V14 项目目录（或历史 V13 项目目录，自动只读查看）")
    p_studio.add_argument("--host", default="127.0.0.1")
    p_studio.add_argument("--port", type=int, default=8765)
    p_studio.add_argument("--readonly", action="store_true")
    p_studio.add_argument("--open", dest="open_browser", action="store_true")
    p_studio.set_defaults(func=cmd_studio)

    p_diag = sub.add_parser("diagram", add_help=False, help="离线四视图出图与导出（转发至 v14_diagram.py）。")
    p_diag.add_argument("diagram_args", nargs=argparse.REMAINDER)
    p_diag.set_defaults(func=cmd_diagram)

    p_conf = sub.add_parser("confirm", help="锁定 model.sysml 与 spec_audit.json 的 SHA-256（生成 versions/v1，不生成代码）。")
    p_conf.add_argument("project_dir")
    p_conf.add_argument("--actor", default="user")
    p_conf.add_argument("--note", default="")
    p_conf.add_argument("--approve", action="store_true", help="兼容 V13 参数（V14 confirm 始终直接锁定 model.sysml + spec_audit.json）")
    p_conf.set_defaults(func=cmd_confirm)

    p_gen = sub.add_parser(
        "generate",
        aliases=["assemble"],
        help="仅从已确认 model.sysml + spec_audit.json 生成 model.mo（三档路由，绝不重写 SysML）。",
    )
    p_gen.add_argument("project_dir")
    p_gen.add_argument("--control-source", default=None)
    p_gen.add_argument("--model-name", default=None)
    p_gen.add_argument("--servo-gain-policy", default=None)
    gen_ctrl = p_gen.add_mutually_exclusive_group()
    gen_ctrl.add_argument(
        "--rewrite-control",
        "--ai-control",
        dest="rewrite_control",
        action="store_true",
        help="显式要求由 AI 按用户控制策略写多体控制区段（纯轮子/含机构多体车默认已启用）",
    )
    gen_ctrl.add_argument(
        "--free-generic-control",
        "--allow-wheel-only-fallback",
        dest="free_generic_control",
        action="store_true",
        help="仅纯轮子多体车可用：显式选用免费通用牵引控制（不调用 AI）",
    )
    gen_ctrl.add_argument(
        "--no-rewrite-control",
        dest="no_rewrite_control",
        action="store_true",
        help="禁止调用 AI 写控制（仅平面车或复用既有已过门禁控制时可成功）",
    )
    p_gen.set_defaults(func=cmd_generate)

    p_sync = sub.add_parser("sync", help="数值级或结构级同步（支持后端切换确认与受控 LLM 控制区段重写，派生 vN 并过 4 项门禁）。")
    p_sync.add_argument("project_dir")
    p_sync.add_argument("--confirm-backend-switch", action="store_true", help="明确确认从 V13Planar 切换至 V13MultiBody")
    p_sync.add_argument("--rewrite-control", action="store_true", help="显式启用受控 LLM 控制区段重写路径（须已有项目预算授权）")
    p_sync.add_argument(
        "--free-generic-control",
        "--allow-wheel-only-fallback",
        dest="free_generic_control",
        action="store_true",
        help="仅纯轮子多体车可用：显式启用免费通用牵引控制（不调用 AI）",
    )
    p_sync.add_argument("--control-source", default=None)
    p_sync.add_argument("--model-name", default=None)
    p_sync.add_argument("--servo-gain-policy", default=None)
    p_sync.add_argument("--force-new-version", action="store_true")
    p_sync.set_defaults(func=cmd_sync)

    p_bstat = sub.add_parser("budget-status", help="只读检查当前项目的控制区段重写预算授权与已用额度（零费用）。")
    p_bstat.add_argument("project_dir")
    p_bstat.set_defaults(func=cmd_budget_status)

    p_patch = sub.add_parser("patch", help="基于 value_span 原地精准修改 model.sysml 标量值或中文说明。")
    p_patch.add_argument("project_dir")
    p_patch.add_argument("--set", dest="set_attr", action="append", help="path=value（如 frontPair.wheelMass=4.2）")
    p_patch.add_argument("--doc", dest="set_doc", action="append", help="target=中文说明（严禁含数字）")
    p_patch.add_argument("--unlock", dest="unlock_confirmed", action="store_true", help="明确确认解锁 @Locked 项")
    p_patch.add_argument("--strict-planar-symmetry", action="store_true", help="在 patch 阶段即拒绝打破 V13Planar 对称性的修改")
    p_patch.add_argument("--expected-sha256", default=None)
    p_patch.set_defaults(func=cmd_patch)

    p_chk = sub.add_parser("check-sources", help="校验已确认 model.sysml、三方求值一致性与 Modelica 控制门禁。")
    p_chk.add_argument("project_dir")
    p_chk.set_defaults(func=cmd_check_sources)

    p_parse = sub.add_parser("parse", help="解析 model.sysml 并检查三方求值映射。")
    p_parse.add_argument("project_dir")
    p_parse.set_defaults(func=cmd_parse)

    p_omc = sub.add_parser("omc-run", help="使用本地 OpenModelica 执行真实编译、仿真、读回与轨迹判读。")
    p_omc.add_argument("project_dir")
    p_omc.add_argument("--compile-timeout", type=int, default=300)
    p_omc.add_argument("--sim-timeout", type=int, default=300)
    p_omc.set_defaults(func=cmd_omc_run)

    p_comp = sub.add_parser("compile", help="单步别名：仅在纯 ASCII 工作目录执行 OpenModelica 编译并留证。")
    p_comp.add_argument("project_dir")
    p_comp.add_argument("--compile-timeout", type=int, default=300)
    p_comp.set_defaults(func=cmd_compile)

    p_sim = sub.add_parser("simulate", help="单步别名：运行最近一次编译产物并把 CSV 校验回拷至项目 omc_runs/。")
    p_sim.add_argument("project_dir")
    p_sim.add_argument("--sim-timeout", type=int, default=300)
    p_sim.set_defaults(func=cmd_simulate)

    p_rb = sub.add_parser("readback", help="单步别名：对项目内已核验轨迹 CSV 执行完整性读回检查。")
    p_rb.add_argument("project_dir")
    p_rb.set_defaults(func=cmd_readback)

    p_jdg = sub.add_parser("judge", help="单步别名：读取或重算项目轨迹判读（支持 --brief 精简摘要）。")
    p_jdg.add_argument("project_dir")
    p_jdg.add_argument("--brief", action="store_true", help="输出精简中文判读摘要")
    p_jdg.add_argument("--recompute", action="store_true", help="强制从项目内 CSV 重新判读")
    p_jdg.set_defaults(func=cmd_judge)

    p_jo = sub.add_parser("judge-overlay", help="按 @JudgeBinding 计算各需求的实测值与 PASS/FAIL/NOT_RUN 状态。")
    p_jo.add_argument("project_dir")
    p_jo.add_argument("--judge", default=None)
    p_jo.set_defaults(func=cmd_judge_overlay)

    p_dg = sub.add_parser("diagnose", help="只读定量力学诊断（支持 V13Planar 平面车 + V13MultiBody 多体车，默认零写入）。")
    p_dg.add_argument("project_dir")
    p_dg.add_argument("--version", default=None, help="指定历史版本号（如 v1、v2）")
    p_dg.add_argument("--best", action="store_true", help="优先诊断最近控制闭环中的最佳版本（best_version）")
    p_dg.add_argument("--json", dest="as_json", action="store_true", help="输出完整诊断 JSON")
    p_dg.add_argument("--save", action="store_true", help="可选：将诊断 JSON 保存至对应归档目录")
    p_dg.set_defaults(func=cmd_diagnose)

    p_fu = sub.add_parser("follow-up", help="只读确定性轨迹追问（支持 7 主题、--step N 与 --version vN）。")
    p_fu.add_argument("project_dir")
    p_fu.add_argument("--topic", choices=list(FOLLOW_UP_TOPICS), default="全程", help="追问主题（默认 全程）")
    p_fu.add_argument("--step", type=int, default=None, help="可选：查询指定台阶编号（1 起）")
    p_fu.add_argument("--version", default=None, help="指定历史版本号（如 v1、v2）")
    p_fu.add_argument("--best", action="store_true", help="优先追问最近控制闭环中的最佳版本")
    p_fu.add_argument("--brief", action="store_true", help="输出中文可读简报")
    p_fu.add_argument("--json", dest="as_json", action="store_true", help="强制输出原始 JSON")
    p_fu.set_defaults(func=cmd_follow_up)

    p_ro = sub.add_parser("reopen", help="只读复开已保存版本并校验全部 SHA-256 证据链（支持 --version vN / --best）。")
    p_ro.add_argument("project_dir")
    p_ro.add_argument("--version", default=None, help="指定历史版本号（如 v1、v2）")
    p_ro.add_argument("--best", action="store_true", help="优先复开最近控制闭环中的最佳版本")
    p_ro.add_argument("--json", dest="as_json", action="store_true", help="输出完整复开 JSON")
    p_ro.set_defaults(func=cmd_reopen)

    p_ic = sub.add_parser(
        "improve-control",
        help="基于定量力学诊断的有限轮控制闭环（最多 3 轮 · 硬瓶颈 0 轮早停 · 防退步保留最佳轮并刷新 Studio 验证图）。",
    )
    p_ic.add_argument("project_dir")
    p_ic.add_argument("--max-rounds", dest="max_rounds", type=int, default=DEFAULT_MAX_ROUNDS, help="最大迭代轮数（默认 3）")
    p_ic.add_argument("--no-primitives", dest="no_primitives", action="store_true", help="禁用 V13ControlPrimitives 控制原语库")
    p_ic.add_argument("--run-initial", dest="run_initial", action="store_true", help="若尚无匹配基线判读，自动先跑第 0 轮基线仿真")
    p_ic.add_argument("--no-render", dest="no_render", action="store_true", help="不自动刷新四视图 SVG/HTML（默认自动刷新）")
    p_ic.add_argument("--compile-timeout", type=int, default=300)
    p_ic.add_argument("--sim-timeout", type=int, default=300)
    p_ic.add_argument("--json", dest="as_json", action="store_true", help="输出完整闭环汇总 JSON")
    p_ic.set_defaults(func=cmd_improve_control)

    p_rd = sub.add_parser("readback-drill", help="执行可逆轨迹 CSV 摘要篡改与恢复演练（验证读回门禁拦截与原件零改动）。")
    p_rd.add_argument("project_dir")
    p_rd.add_argument("--version", default=None, help="指定历史版本号（如 v1、v2）")
    p_rd.set_defaults(func=cmd_readback_drill)

    p_chat = sub.add_parser("chat", add_help=False, help="V14 交互式对话入口（集成 studio / sync / confirm / check-sources）。")
    p_chat.add_argument("chat_args", nargs=argparse.REMAINDER)
    p_chat.set_defaults(func=cmd_chat)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "chat":
        import v14_chat

        return int(v14_chat.main(raw[1:]))
    if raw and raw[0] == "diagram":
        import v14_diagram

        return int(v14_diagram.main(raw[1:]))
    parser = build_parser()
    args = parser.parse_args(raw)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
