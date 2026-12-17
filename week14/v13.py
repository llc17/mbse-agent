"""V13 本地独立 CLI 入口：支持建项、授权、读表、预览、设计、审阅确认、组件/通用生成、工具链与轨迹追问。"""

import argparse
import builtins
import hashlib
import json
import ntpath
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from spec_reader import format_blank_state_notices, not_applicable_with_value, read_spec
from design_request import prepare_preview
from design_runtime import bound_request, save_completion
from model_settings import MODEL, MODEL_VERSION, SUPPORTED_MODELS
from v13_project_cli import (
    add_project_cli_commands, cli_cmd, resolve_design_id, resolve_preview_id,
    resolve_record_dir, resolve_sources_dir, run_authorize, run_diagnose, run_doctor, run_review_cli, run_status,
)


ROOT = Path(__file__).resolve().parent
PROJECTS = ROOT / "projects"
TEMPLATE_V2 = ROOT / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"
TEMPLATE = TEMPLATE_V2
RULES = ROOT / "prompts" / "规格补全规则.txt"
FORM = "规格填写.xlsx"
TASK = "任务需求.txt"


def project_path(name: str) -> Path:
    if (
        not name or name != name.strip() or name in {".", ".."}
        or "/" in name or "\\" in name or ntpath.isreserved(name)
    ):
        raise ValueError("项目名称请用普通文件夹名，例如 Asym2用户第2轮。")
    path = PROJECTS / name
    if path.resolve().parent != PROJECTS.resolve() or path.is_symlink():
        raise ValueError("项目必须位于本版本的 projects 目录。")
    return path


def new_project(project: Path, source: Path, need: str) -> None:
    if project.exists():
        raise ValueError(f"项目已存在：{project.name}。可以直接填写或重新读表。")
    if source.suffix.lower() != ".xlsx" or not source.is_file():
        raise ValueError("请选择已保存的 .xlsx 正式表或填写副本。")
    project.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=project.parent) as temp:
        staged = Path(temp) / "project"
        staged.mkdir()
        shutil.copyfile(source, staged / FORM)
        read_spec(staged / FORM, TEMPLATE)
        (staged / TASK).write_text(need, encoding="utf-8")
        staged.rename(project)
    cmd = cli_cmd()
    print(f"已建立项目：{project.name}\n请填写并保存：{project / FORM}")
    print(f"任务可写在表内，也可补充到：{project / TASK}")
    print(
        f'下一步：直接运行 {cmd} authorize "{project.name}"（不带参数即可进入交互式预算与模型授权向导），'
        f'完成后再运行 {cmd} read "{project.name}"'
    )


def prepare_input(project: Path, *, show_next: bool = True, show_notices: bool = True) -> Path:
    if not project.is_dir():
        raise ValueError(f"没有找到项目：{project.name}")
    for filename in (FORM, TASK):
        if (project / filename).resolve().parent != project.resolve():
            raise ValueError(f"项目输入必须保存在当前项目：{filename}")
    need = (project / TASK).read_text(encoding="utf-8-sig")
    rules = RULES.read_text(encoding="utf-8-sig")
    records = project / "读表记录"
    if records.resolve().parent != project.resolve():
        raise ValueError("读表记录必须保存在当前项目。")
    records.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=records) as temp:
        staged = Path(temp) / "record"
        staged.mkdir()
        snapshot = staged / FORM
        shutil.copyfile(project / FORM, snapshot)
        fields = read_spec(snapshot, TEMPLATE)
        # 从同一份已保存的 Excel 读值并保留原件。产品输入不包含整个文件。
        design = {"任务原文": need, "三页规格": fields, "规格补全规则": rules}
        encoded = json.dumps(design, ensure_ascii=False, indent=2).encode("utf-8")
        (staged / "设计输入.json").write_bytes(encoded)
        digest = hashlib.sha256(snapshot.read_bytes()).digest()
        destination = records / hashlib.sha256(digest + encoded).hexdigest()
        try:
            staged.rename(destination)
        except OSError:
            # 重复或并发读取同一版本时，只有完整且内容相同的记录可以复用。
            if (destination.resolve().parent != records.resolve()
                    or not destination.is_dir() or (destination / "设计输入.json").read_bytes() != encoded):
                raise
            if hashlib.sha256((destination / FORM).read_bytes()).digest() != digest:
                raise ValueError("已有读表记录与输入快照不一致。")
    filled = sum(field["filled"] for field in fields)
    print(f"本地读表完成：{len(fields)} 项，D 列已有原值 {filled} 项。")
    for field in fields:
        if "source_warning" in field:
            print(f"来源待核：{field['sheet']} · {field['field']}。{field['source_warning']}")
    if show_notices:
        fields_with_rows = read_spec(destination / FORM, TEMPLATE, with_rows=True)
        na_items = not_applicable_with_value(fields_with_rows)
        if na_items:
            print(f"提示：检测到 {len(na_items)} 项状态为「不适用」但 D 列填有解释文字（非阻塞，不作为有效数值参数）：")
            for item in na_items:
                print(
                    f"  · {item['sheet']}!D{item['row']}「{item['field']}」= {item['value']!r}"
                    "（后续 preview/design 会告知模型该项候选值须填 null，说明文字仅记入依据）"
                )
        for notice in format_blank_state_notices(fields_with_rows):
            print(notice)
    print(f"本次设计输入：{destination / '设计输入.json'}")
    if show_next:
        print(f'下一步：{cli_cmd()} preview "{project.name}"')
    return destination


def saved_record(project, digest):
    return resolve_record_dir(project, digest)


_EXCEPTION_GROUP_TYPES = tuple(
    cls for cls in (
        getattr(builtins, "BaseExceptionGroup", None),
        getattr(builtins, "ExceptionGroup", None),
    )
    if isinstance(cls, type)
)


def _is_exception_group(error: BaseException) -> bool:
    return bool(_EXCEPTION_GROUP_TYPES) and isinstance(error, _EXCEPTION_GROUP_TYPES)


def _is_mcp_error(error: BaseException) -> bool:
    for mod_name in ("mcp.shared.exceptions", "mcp"):
        mod = sys.modules.get(mod_name)
        mcp_cls = getattr(mod, "McpError", None) if mod is not None else None
        if isinstance(mcp_cls, type) and issubclass(mcp_cls, BaseException) and isinstance(error, mcp_cls):
            return True
    return any(cls.__name__ == "McpError" for cls in type(error).__mro__)


def _format_mcp_error(error: BaseException) -> str:
    err_obj = getattr(error, "error", None)
    raw_msg = getattr(err_obj, "message", None)
    code = getattr(err_obj, "code", None)
    detail = str(raw_msg).strip() if isinstance(raw_msg, str) and raw_msg.strip() else str(error).strip()
    cmd = cli_cmd()
    if code is not None and detail:
        return f"本地工具服务（MCP）调用失败（错误码 {code}）：{detail}。请先运行 {cmd} doctor 检查本地环境或查看执行记录。"
    if detail:
        return f"本地工具服务（MCP）调用失败：{detail}。请先运行 {cmd} doctor 检查本地环境或查看执行记录。"
    return f"本地工具服务（MCP）调用失败。请先运行 {cmd} doctor 检查本地环境或查看执行记录。"


def _flatten_exception_group(group: BaseException) -> list[BaseException]:
    leaves: list[BaseException] = []
    sub = getattr(group, "exceptions", None)
    if isinstance(sub, tuple):
        for item in sub:
            if _is_exception_group(item):
                leaves.extend(_flatten_exception_group(item))
            else:
                leaves.append(item)
    else:
        leaves.append(group)
    return leaves


def _format_leaf_error(error: BaseException) -> str:
    if _is_mcp_error(error):
        return _format_mcp_error(error)
    if isinstance(error, sqlite3.Error):
        return f"本地项目数据库（SQLite）操作失败：{error}"
    if isinstance(error, KeyError):
        return f"缺少必需字段 {error}（项目配置或历史记录可能不完整或已损坏）"
    if isinstance(error, OverflowError):
        return f"数值超出允许范围（溢出）：{error}"
    if isinstance(error, (ValueError, OSError, BadZipFile)):
        return str(error) or type(error).__name__
    text = str(error).strip()
    return f"{type(error).__name__}：{text}" if text else type(error).__name__


def _format_exception_group(group: BaseException, leaves: list[BaseException]) -> str:
    details: list[str] = []
    seen: set[str] = set()
    for leaf in leaves:
        msg = _format_leaf_error(leaf)
        if msg not in seen:
            seen.add(msg)
            details.append(msg)
    if not details:
        text = str(group).strip()
        return f"并发或工具子任务执行失败：{text}" if text else "并发或工具子任务执行失败。"
    if len(details) == 1:
        return f"并发或工具子任务执行失败：{details[0]}"
    bullet_lines = "\n".join(f"  - {item}" for item in details)
    return f"并发或工具子任务发生 {len(details)} 项异常：\n{bullet_lines}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="v13", description="V13 爬楼小车 SysML v2 与 Modelica 建模仿真 Agent")
    commands = parser.add_subparsers(dest="command")
    add_project_cli_commands(commands)

    chat_cmd = commands.add_parser("chat", help="进入 V13 终端对话模式（编号菜单 + 6 个中文术语）")
    chat_cmd.add_argument("name", nargs="?", default=None, metavar="项目名（可选）")
    chat_cmd.add_argument("--actor", default=None, metavar="签批人姓名（仅在本次会话内存中记住）")
    chat_cmd.add_argument("--no-log", dest="no_log", action="store_true", help="不写入 results/chat-logs/ 会话日志")

    new = commands.add_parser("new", help="为新项目复制正式空白表（V2 · 34 格）或已填副本")
    new.add_argument("name", metavar="项目名")
    new.add_argument(
        "--from", dest="source", type=Path, default=None, metavar="已填表.xlsx",
        help="从指定 .xlsx 副本建立项目（自动兼容 V2 34 格与历史 V1 46 格）",
    )
    need_group = new.add_mutually_exclusive_group()
    need_group.add_argument("--need", default="", metavar="任务描述")
    need_group.add_argument("--need-file", dest="need_file", type=Path, default=None, metavar="任务需求.txt",
                            help="从已有文本文件导入多行任务需求（UTF-8）")

    read = commands.add_parser("read", help="读取本项目保存的填写表，准备设计输入")
    read.add_argument("name", metavar="项目名")

    preview = commands.add_parser("preview", help="离线核对锁定值并保存 DeepSeek 待发请求")
    preview.add_argument("name", metavar="项目名")
    preview.add_argument("--record", metavar="快照摘要", help="复查指定的读表记录，省略时采集当前填写副本")
    preview.add_argument(
        "--model",
        choices=list(SUPPORTED_MODELS),
        default=None,
        help=f"产品模型（全程仅支持最新模型 {MODEL} / {MODEL_VERSION}）",
    )

    design = commands.add_parser("design", help="从已预览输入取得整车设计草案并检查缺项")
    design.add_argument("name", metavar="项目名")
    design.add_argument("--record", default=None, metavar="快照摘要（省略自动取最新）")
    design.add_argument("--request", default=None, metavar="待发请求摘要（省略自动取最新）")
    mode = design.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path, metavar="人工回复.json", help="只读离线样本，保留测试标识")
    mode.add_argument("--live", action="store_true", help="用本项目已批准预算取得真实流式回复")

    repair = commands.add_parser("correct-design", help="从已登记的整车设计故障接续")
    repair.add_argument("name", metavar="项目名")
    repair.add_argument("--record", default=None, metavar="快照摘要（省略自动取最新）")
    repair.add_argument("--request", default=None, metavar="待发请求摘要（省略自动取最新）")
    repair.add_argument(
        "--issue", "--feedback", dest="issue", default="按缺项修正", metavar="纠错或修改意见",
        help="纠错或自定义修改意见（--feedback 为 --issue 的同义别名；省略默认「按缺项修正」）",
    )
    repair.add_argument("--live", action="store_true", help="显式标明发起真实 API 修正调用（默认即联网修正）")

    from design_review import add_review_commands, run_review_command
    add_review_commands(commands)
    for brief_cmd in ("review", "revise", "review-correction", "amend-design"):
        sub_parser = commands.choices.get(brief_cmd)
        if sub_parser is not None:
            sub_parser.add_argument(
                "--brief",
                action="store_true",
                help="终端仅输出精简审阅摘要（仍完整生成审阅 Excel 与完整版终端审阅文本）",
            )
    from design_tools import add_tool_commands, run_tool_command
    add_tool_commands(commands)
    from design_trajectory import TRAJECTORY_COMMANDS, add_trajectory_commands, run_trajectory_command
    add_trajectory_commands(commands)

    generate_source = commands.add_parser("generate", help="从已确认设计生成双源码（支持构型默认走预验证组件库）")
    generate_source.add_argument("name", metavar="项目名")
    generate_source.add_argument("--design", default=None, metavar="设计摘要（省略自动取当前确认版）")
    generate_source.add_argument("--standalone", action="store_true", help="强制走独立自由生成（不使用组件库）")
    generate_source.add_argument("--no-primitives", dest="no_primitives", action="store_true",
                                 help="禁用 V13ControlPrimitives 控制原语库，退回 2 库（V13Planar + V13MultiBody）装配")

    source_check = commands.add_parser("check-sources", help="核对已确认的设计与实际双源码")
    source_check.add_argument("name", metavar="项目名")
    source_check.add_argument("--design", default=None, metavar="设计摘要（省略自动取当前确认版）")
    source_check.add_argument("--sources", default=None, type=Path, metavar="源码目录（省略自动取最新）")

    source_fix = commands.add_parser("correct-source", help="从本轮失败源码纠正指定语言")
    source_fix.add_argument("name", metavar="项目名")
    source_fix.add_argument("--design", default=None, metavar="设计摘要（省略自动取当前确认版）")
    source_fix.add_argument("--language", required=True, choices=["sysml", "modelica"])
    source_fix.add_argument("--sources", default=None, type=Path, metavar="源码目录（省略自动取最新）")
    source_fix.add_argument("--issue", default=None, metavar="补充纠错说明")

    probe = commands.add_parser(
        "component-probe",
        help="编译并实测通用 Modelica 组件库（默认 V13Planar，--multibody 测 V13MultiBody，--primitives 测 V13ControlPrimitives）",
    )
    probe.add_argument("name", nargs="?", default=None, metavar="项目名（--primitives 可省略）")
    probe_mode = probe.add_mutually_exclusive_group()
    probe_mode.add_argument("--multibody", action="store_true", help="编译并实测 V13MultiBody 通用多体组件库探针")
    probe_mode.add_argument("--primitives", action="store_true", help="编译并实测 V13ControlPrimitives 通用控制原语库探针")

    diagnose_cmd = commands.add_parser("diagnose", help="只读定量力学诊断已有通用多体仿真轨迹（默认零写入）")
    diagnose_cmd.add_argument("name", metavar="项目名")
    diagnose_cmd.add_argument("--sources", type=Path, default=None, metavar="源码目录（省略自动取最新）")
    diagnose_cmd.add_argument("--best", action="store_true", help="优先诊断最新控制闭环总结中的最佳轮次（best_round）")
    diagnose_cmd.add_argument("--attempt", type=int, default=None, metavar="仿真序号（省略自动取最新）")
    diagnose_cmd.add_argument("--readback", type=Path, default=None, metavar="指定同一仿真的读回记录")
    diagnose_cmd.add_argument("--json", dest="as_json", action="store_true", help="输出完整诊断 JSON（默认输出中文可读诊断简报）")
    diagnose_cmd.add_argument("--save", action="store_true", help="可选：将诊断 JSON 保存至本次仿真证据目录（默认纯只读零写入）")

    improve_cmd = commands.add_parser(
        "improve-control",
        help="基于定量力学诊断执行有限轮自主控制闭环迭代（仅改控制区段，物理骨架锁定）",
    )
    improve_cmd.add_argument("name", metavar="项目名")
    improve_cmd.add_argument("--sources", type=Path, default=None, metavar="起始源码目录（省略自动取最新）")
    improve_cmd.add_argument("--max-rounds", dest="max_rounds", type=int, default=3, metavar="最大迭代轮数（默认 3）")
    improve_cmd.add_argument("--no-primitives", dest="no_primitives", action="store_true",
                             help="禁用 V13ControlPrimitives 控制原语库，退回 2 库装配")
    improve_cmd.add_argument("--run-initial", dest="run_initial", action="store_true",
                             help="若第 0 轮尚无仿真结果，按需先执行初始 parse/compile/simulate/readback/judge")

    assemble_source = commands.add_parser("assemble", help="用实测组件生成已确认设计的 Modelica 装配")
    assemble_source.add_argument("name", metavar="项目名")
    assemble_source.add_argument("--design", default=None, metavar="设计摘要（省略自动取当前确认版）")
    assemble_source.add_argument("--saved-only", action="store_true", help="只用已保存的产品回复重建并检查装配")

    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        if args.command == "doctor":
            return run_doctor()
        if args.command == "chat":
            if __package__:
                from .v13_chat import run_chat
            else:
                from v13_chat import run_chat
            return run_chat(args.name, actor=args.actor, enable_log=not args.no_log)
        if args.command == "component-probe" and getattr(args, "primitives", False):
            from control_primitives_probe import ensure_primitives_probe
            proj_opt = project_path(args.name) if args.name else None
            info = ensure_primitives_probe(proj_opt)
            print(
                f"V13ControlPrimitives 控制原语库预验证 PASS（{info['checks_passed']} 项解析与闭环校核，"
                f"{'复用缓存' if info['reused'] else '本次新跑'}）：{info['probe_dir']}"
            )
            return 0
        if args.command == "component-probe" and not args.name:
            raise ValueError("运行 V13Planar / V13MultiBody 组件探针请指定项目名；项目无关的控制原语探针可使用 --primitives。")
        project = project_path(args.name)
        if args.command == "status":
            return run_status(project)
        if args.command == "authorize":
            return run_authorize(args, project)
        if args.command == "diagnose":
            return run_diagnose(args, project)
        if args.command == "improve-control":
            from control_loop import run_improve_control_cli
            return run_improve_control_cli(args, project)
        if args.command == "component-probe":
            if getattr(args, "multibody", False):
                from component_probe import ensure_multibody_probe
                info = ensure_multibody_probe(project)
                print(f"V13MultiBody 多体组件库预验证 PASS（{info['checks_passed']} 项解析校核，{'复用缓存' if info['reused'] else '本次新跑'}）：{info['probe_dir']}")
                return 0
            if (project / "执行授权" / "组件装配.json").is_file():
                from component_probe import run_probe
                return run_probe(project)
            from component_probe import ensure_shared_probe
            info = ensure_shared_probe(project)
            print(f"V13Planar 组件库预验证 PASS（{info['checks_passed']} 项手算校核，{'复用缓存' if info['reused'] else '本次新跑'}）：{info['probe_dir']}")
            return 0
        if args.command == "assemble":
            from component_assembly import assemble
            design_id = resolve_design_id(project, args.design)
            return assemble(project, design_id, saved_only=args.saved_only)
        if args.command == "check-sources":
            from design_tools import bound_sources
            design_id = resolve_design_id(project, args.design)
            sources = resolve_sources_dir(project, args.sources)
            args.design, args.sources = design_id, sources
            manifest, _, contents = bound_sources(project, sources)
            if "component_manifest" in manifest:
                from design_review import load_confirmed_design
                if manifest["design_sha256"] != design_id:
                    raise ValueError("待检查源码与确认设计不符。")
                candidate = load_confirmed_design(project, design_id)["设计版本"]["整车候选"]
                comp = manifest["component_manifest"]
                if isinstance(comp, dict) and comp.get("library_kind") == "v13_multibody":
                    if __package__:
                        from . import design_tool_server
                    else:
                        if str(ROOT.parent) not in sys.path:
                            sys.path.insert(0, str(ROOT.parent))
                        from week14 import design_tool_server
                    _, mapped_candidate = design_tool_server.confirmed_mapping(
                        project, manifest, check_current=True
                    )
                    from multibody_assembly import verified_multibody_bundle
                    verified_multibody_bundle(
                        project, sources, manifest, mapped_candidate or candidate, contents=contents
                    )
                    print(f"通用多体装配源码 PASS　{sources}")
                else:
                    from component_assembly import verified_bundle
                    verified_bundle(project, sources, manifest, contents, candidate)
                    print(f"组件装配源码 PASS　{sources}")
                return 0
        if args.command in {"check-sources", "correct-source"}:
            args.design = resolve_design_id(project, args.design)
            if args.command == "check-sources":
                args.sources = resolve_sources_dir(project, args.sources)
            elif args.sources is not None:
                args.sources = resolve_sources_dir(project, args.sources)
            from source_repair import run_source_command
            return run_source_command(args, project)
        if args.command in {"review", "revise", "confirm", "inspect-design", "amend-design", "review-correction"}:
            if args.command in {"review", "revise", "review-correction", "amend-design"}:
                return run_review_cli(args, project)
            rc = run_review_command(args, project)
            if args.command == "confirm" and rc == 0:
                print(f'下一步：{cli_cmd()} generate "{project.name}"')
            return rc
        if args.command in {"parse", "compile", "simulate", "readback"}:
            return run_tool_command(args, project)
        if args.command in TRAJECTORY_COMMANDS:
            return run_trajectory_command(args, project)
        if args.command == "generate":
            design_id = resolve_design_id(project, args.design)
            if not args.standalone and (project / "执行授权" / "组件装配.json").is_file():
                from component_budget import grant
                if grant(project)["设计SHA256"] == design_id:
                    from component_assembly import assemble
                    return assemble(project, design_id)
            from design_generation import generate
            return generate(
                project,
                design_id,
                allow_component=not args.standalone,
                use_control_primitives=not getattr(args, "no_primitives", False),
            )
        if args.command == "new":
            need_text = args.need
            if args.need_file is not None:
                if not args.need_file.is_file():
                    raise ValueError(f"找不到任务需求文件：{args.need_file}")
                need_text = args.need_file.read_text(encoding="utf-8-sig")
            source_path = args.source if args.source is not None else TEMPLATE_V2
            new_project(project, source_path, need_text)
        elif args.command == "read":
            prepare_input(project)
        elif args.command == "preview":
            record = saved_record(project, args.record) if args.record else prepare_input(
                project, show_next=False, show_notices=False,
            )
            rc = prepare_preview(record, TEMPLATE, FORM, model=args.model)
            if rc == 0:
                print(f'下一步：{cli_cmd()} design "{project.name}" --live')
            elif rc == 2:
                print("下一步：请核对上述锁定值冲突并更新规格填写.xlsx 或任务需求.txt 后再重新预览")
            return rc
        elif args.command == "design":
            record = resolve_record_dir(project, args.record)
            _, req_sha = resolve_preview_id(record, args.request)
            preview_dir, payload, entries = bound_request(record, req_sha, TEMPLATE, FORM)
            if args.fixture is not None:
                rc = save_completion(preview_dir, args.fixture.read_bytes(), entries, fixture=True)
            else:
                from design_http import real_completion
                rc = save_completion(preview_dir, real_completion(project, record.name, payload), entries, fixture=False)
            if rc == 1:
                print(f'下一步：{cli_cmd()} correct-design "{project.name}" --issue "请按严格合法JSON重新输出"')
            return rc
        elif args.command == "correct-design":
            from design_followup import repair_design
            record = resolve_record_dir(project, args.record)
            _, req_sha = resolve_preview_id(record, args.request)
            rc = repair_design(project, record, req_sha, TEMPLATE, FORM, args.issue)
            if rc == 1:
                print(f'下一步：{cli_cmd()} correct-design "{project.name}" --issue "请按严格合法JSON重新输出"')
            return rc
    except (ValueError, OSError, BadZipFile) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(
            f"错误：本地项目数据库（SQLite）操作失败：{error}。请检查文件是否被其他进程占用、权限不足或已损坏，可先运行 {cli_cmd()} status 核对项目状态。",
            file=sys.stderr,
        )
        return 1
    except KeyError as error:
        print(
            f"错误：读取项目配置或历史记录时缺少必需字段 {error}。请核对对应 JSON 文件是否完整，或运行 {cli_cmd()} status 核对项目状态。",
            file=sys.stderr,
        )
        return 1
    except OverflowError as error:
        print(
            f"错误：输入或计算数值超出允许范围（溢出）：{error}。请检查时长、次数、费用或模型参数是否为合理有限数值。",
            file=sys.stderr,
        )
        return 1
    except BaseException as error:
        if isinstance(error, (SystemExit, KeyboardInterrupt)):
            raise
        if _is_exception_group(error):
            leaves = _flatten_exception_group(error)
            sys_exit = next((leaf for leaf in leaves if isinstance(leaf, SystemExit)), None)
            if sys_exit is not None:
                raise sys_exit
            if leaves and all(isinstance(leaf, KeyboardInterrupt) for leaf in leaves):
                print("错误：操作已被用户中断。", file=sys.stderr)
                return 130
            print(f"错误：{_format_exception_group(error, leaves)}", file=sys.stderr)
            return 1
        if _is_mcp_error(error):
            print(f"错误：{_format_mcp_error(error)}", file=sys.stderr)
            return 1
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
