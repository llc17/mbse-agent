"""V14 前半段项目调度底座：建项、读表、预览、授权、整车设计、状态与环境自检。

来源记录：参考只读基线 ``D:\\mbse\\week14\\v13.py`` 迁入 ``week15/v14_core/`` 并完成 V14 路径与
相对导入改造；全程局限于 ``D:\\mbse\\week15``，绝不导入或修改 ``D:\\mbse\\week14``。
"""

from __future__ import annotations

import argparse
import builtins
import hashlib
import json
import ntpath
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from .design_request import prepare_preview
from .design_runtime import bound_request, save_completion
from .model_settings import MODEL, MODEL_VERSION, SUPPORTED_MODELS
from .spec_reader import format_blank_state_notices, not_applicable_with_value, read_spec
from .v13_project_cli import (
    add_project_cli_commands,
    cli_cmd,
    resolve_design_id,
    resolve_preview_id,
    resolve_record_dir,
    resolve_sources_dir,
    run_authorize,
    run_diagnose,
    run_doctor,
    run_review_cli,
    run_status,
)


ROOT = Path(__file__).resolve().parent.parent
PROJECTS = ROOT / "projects"
TEMPLATE_V2 = ROOT / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"
TEMPLATE = TEMPLATE_V2
RULES = ROOT / "prompts" / "规格补全规则.txt"
FORM = "规格填写.xlsx"
TASK = "任务需求.txt"
READONLY_LEGACY_DIRS = frozenset({"week14", "week15"})


def is_readonly_legacy_path(path: Path | str) -> bool:
    """判断路径（原始或解析后）是否位于只读历史基线目录 ``week14`` 或 ``week15``。"""
    raw = Path(path)
    if any(part.lower() in READONLY_LEGACY_DIRS for part in raw.parts):
        return True
    try:
        resolved = raw.resolve()
    except OSError:
        return False
    return any(part.lower() in READONLY_LEGACY_DIRS for part in resolved.parts)


def assert_writable_project_dir(path: Path | str) -> Path:
    """写前硬校验：严禁向只读历史目录（``week14`` / ``week15``）或符号链接路径写入。"""
    raw = Path(path)
    if is_readonly_legacy_path(raw):
        raise PermissionError(f"禁止向只读历史基线目录（week14/week15）写入：{raw}")
    if raw.is_symlink():
        raise ValueError(f"拒绝写入符号链接项目路径：{raw}")
    resolved = raw.resolve()
    if is_readonly_legacy_path(resolved):
        raise PermissionError(f"解析后的项目目录位于只读历史基线（week14/week15），禁止写入：{resolved}")
    return resolved


def project_path(name: str) -> Path:
    """将纯项目名解析为 ``week16/projects/<name>``，拒绝路径穿越、符号链接与保留名。"""
    if (
        not name
        or name != name.strip()
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or ":" in name
        or ntpath.isreserved(name)
    ):
        raise ValueError("项目名称请用普通文件夹名，例如 Asym2_S2A0中文回归。")
    path = PROJECTS / name
    if path.resolve().parent != PROJECTS.resolve() or path.is_symlink():
        raise ValueError("项目必须位于本版本（week16）的 projects 目录。")
    return path


def resolve_project_dir(name_or_path: str | Path) -> Path:
    """解析项目目录：支持直接传目录路径，也支持传 ``week15/projects/<项目名>`` 下的项目名。"""
    if isinstance(name_or_path, Path):
        raw = str(name_or_path)
    else:
        raw = str(name_or_path).strip()
    if not raw:
        raise ValueError("项目名称或目录路径不能为空。")
    # 明确含路径分隔符、盘符或相对点号时按目录路径处理
    if "/" in raw or "\\" in raw or ":" in raw or raw in {".", ".."}:
        return Path(raw)
    candidate_in_projects = PROJECTS / raw
    if candidate_in_projects.is_dir():
        return candidate_in_projects
    direct = Path(raw)
    if direct.is_dir():
        return direct
    return project_path(raw)


def new_project(project: Path, source: Path, need: str) -> None:
    assert_writable_project_dir(project)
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
    assert_writable_project_dir(project)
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
            if (
                destination.resolve().parent != records.resolve()
                or not destination.is_dir()
                or (destination / "设计输入.json").read_bytes() != encoded
            ):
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


def saved_record(project: Path, digest: str | None) -> Path:
    return resolve_record_dir(project, digest)


_EXCEPTION_GROUP_TYPES = tuple(
    cls
    for cls in (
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


def run_cli_safely(fn) -> int:
    """以统一友好的中文错误格式执行 CLI 调度函数。"""
    try:
        return int(fn())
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


def run_new_cli(args: argparse.Namespace) -> int:
    def _do() -> int:
        project = project_path(args.name)
        need_text = args.need
        if args.need_file is not None:
            if not args.need_file.is_file():
                raise ValueError(f"找不到任务需求文件：{args.need_file}")
            need_text = args.need_file.read_text(encoding="utf-8-sig")
        source_path = args.source if args.source is not None else TEMPLATE_V2
        new_project(project, source_path, need_text)
        return 0

    return run_cli_safely(_do)


def run_read_cli(args: argparse.Namespace) -> int:
    def _do() -> int:
        project = resolve_project_dir(args.name)
        prepare_input(project)
        return 0

    return run_cli_safely(_do)


def run_preview_cli(args: argparse.Namespace) -> int:
    def _do() -> int:
        project = assert_writable_project_dir(resolve_project_dir(args.name))
        record = (
            saved_record(project, args.record)
            if args.record
            else prepare_input(project, show_next=False, show_notices=False)
        )
        rc = prepare_preview(record, TEMPLATE, FORM, model=args.model)
        if rc == 0:
            print(f'下一步：{cli_cmd()} design "{project.name}" --live')
        elif rc == 2:
            print("下一步：请核对上述锁定值冲突并更新规格填写.xlsx 或任务需求.txt 后再重新预览")
        return rc

    return run_cli_safely(_do)


def run_design_cli(args: argparse.Namespace) -> int:
    def _do() -> int:
        from .v14_review_sync import auto_build_sysml_from_draft, format_diagram_ready_notice

        project = assert_writable_project_dir(resolve_project_dir(args.name))
        record = resolve_record_dir(project, args.record)
        _, req_sha = resolve_preview_id(record, args.request)
        preview_dir, payload, entries = bound_request(record, req_sha, TEMPLATE, FORM)
        holder: dict = {}
        if args.fixture is not None:
            rc = save_completion(
                preview_dir,
                args.fixture.read_bytes(),
                entries,
                fixture=True,
                result_holder=holder,
            )
        else:
            from .design_http import real_completion

            rc = save_completion(
                preview_dir,
                real_completion(project, record.name, payload),
                entries,
                fixture=False,
                result_holder=holder,
            )
        # G12: design 完成后自动执行 build-sysml（审阅期自动出图）
        if rc == 0 and not getattr(args, "no_build_sysml", False) and isinstance(holder.get("candidate"), dict):
            render_views = not getattr(args, "no_render", False)
            build_res = auto_build_sysml_from_draft(
                project,
                holder["candidate"],
                entries,
                render_views=render_views,
            )
            if build_res.get("built"):
                print(
                    format_diagram_ready_notice(
                        project,
                        rendered=render_views,
                        all_views_passed=build_res.get("all_views_passed"),
                        backend_hint=build_res.get("backend_hint"),
                        package_name=build_res.get("package_name"),
                    )
                )
                print(
                    f'下一步：建议先打开工作台看图核对，再运行 {cli_cmd()} review "{project.name}" --brief'
                )
            else:
                print(
                    f"[警告] 设计已保存，但自动 build-sysml 未通过："
                    f"{build_res.get('confirmation_reasons') or build_res.get('validation_errors')}",
                    file=sys.stderr,
                )
        elif rc == 1:
            print(f'下一步：{cli_cmd()} correct-design "{project.name}" --issue "请按严格合法JSON重新输出"')
        return rc

    return run_cli_safely(_do)


def run_correct_design_cli(args: argparse.Namespace) -> int:
    def _do() -> int:
        from .design_followup import repair_design

        project = assert_writable_project_dir(resolve_project_dir(args.name))
        record = resolve_record_dir(project, args.record)
        _, req_sha = resolve_preview_id(record, args.request)
        rc = repair_design(
            project,
            record,
            req_sha,
            TEMPLATE,
            FORM,
            args.issue,
            auto_build_sysml=not getattr(args, "no_build_sysml", False),
            render_views=not getattr(args, "no_render", False),
        )
        if rc == 1:
            print(f'下一步：{cli_cmd()} correct-design "{project.name}" --issue "请按严格合法JSON重新输出"')
        return rc

    return run_cli_safely(_do)


def _launch_studio_if_requested(args: argparse.Namespace, project: Path) -> int:
    if not getattr(args, "studio", False):
        return 0
    import v14_studio

    studio_argv = [str(project), "--port", str(getattr(args, "port", 8765))]
    if getattr(args, "open_browser", False):
        studio_argv.append("--open")
    return int(v14_studio.main(studio_argv))


def run_review_v14_cli(args: argparse.Namespace) -> int:
    """V14 G12 审阅入口：保留确认前 V13 证据留痕 + 在由 model.sysml 导出的设计上重跑全部四项审阅护栏。"""
    def _do() -> int:
        from .v14_review_sync import format_review_guardrails_text, run_v14_review_guardrails

        project = assert_writable_project_dir(resolve_project_dir(args.name))
        # 1. 若尚未 V14 确认且存在读表记录中的可读回方案，保留 V13 设计审阅/方案-<hash>/ 与 版本状态.sqlite3 留痕
        if (project / "读表记录").is_dir() and not (project / "confirm_receipt.json").is_file():
            try:
                rev_ns = argparse.Namespace(
                    command="review",
                    name=args.name,
                    record=getattr(args, "record", None),
                    request=getattr(args, "request", None),
                    result=getattr(args, "result", None),
                    brief=bool(getattr(args, "brief", False)),
                )
                run_review_cli(rev_ns, project)
                print()
            except ValueError as exc:
                if not (project / "model.sysml").is_file():
                    raise
                print(f"[提示] 跳过历史读表审阅表生成（直接基于 model.sysml 重跑 V14 护栏）：{exc}")

        # 2. 始终在由 model.sysml 导出的设计上重跑全部 4 项审阅护栏
        guardrails = run_v14_review_guardrails(project, write_outputs=True)
        if getattr(args, "as_json", False):
            print(json.dumps(guardrails, ensure_ascii=False, indent=2))
        else:
            print(format_review_guardrails_text(guardrails, project_name=project.name))

        if getattr(args, "studio", False):
            return _launch_studio_if_requested(args, project)
        return 2 if guardrails.get("blocked_for_confirm") else 0

    return run_cli_safely(_do)


def run_inspect_design_v14_cli(args: argparse.Namespace) -> int:
    """V14 G12 只读检查入口：在由 model.sysml 导出的设计（或最新待澄清草案）上重跑全部四项审阅护栏。"""
    def _do() -> int:
        from .v14_review_sync import format_review_guardrails_text, run_v14_review_guardrails

        project = resolve_project_dir(args.name)
        if not (project / "model.sysml").is_file() and (project / "读表记录").is_dir():
            from .design_review import run_review_command

            insp_ns = argparse.Namespace(
                command="inspect-design",
                name=args.name,
                record=getattr(args, "record", None),
                request=getattr(args, "request", None),
                result=getattr(args, "result", None),
                summary=bool(getattr(args, "summary", False) or getattr(args, "brief", False)),
            )
            run_review_command(insp_ns, project)
            print()

        guardrails = run_v14_review_guardrails(project, write_outputs=False)
        if getattr(args, "as_json", False):
            print(json.dumps(guardrails, ensure_ascii=False, indent=2))
        else:
            print(format_review_guardrails_text(guardrails, project_name=project.name))

        if getattr(args, "studio", False):
            return _launch_studio_if_requested(args, project)
        return 2 if guardrails.get("blocked_for_confirm") else 0

    return run_cli_safely(_do)


def run_doctor_cli(args: argparse.Namespace | None = None) -> int:
    return run_cli_safely(run_doctor)


def run_status_cli(args: argparse.Namespace) -> int:
    return run_cli_safely(lambda: run_status(resolve_project_dir(args.name)))


def run_authorize_cli(args: argparse.Namespace) -> int:
    return run_cli_safely(lambda: run_authorize(args, assert_writable_project_dir(resolve_project_dir(args.name))))


def add_front_half_commands(
    subparsers: argparse._SubParsersAction,
    *,
    include_v14_review: bool = True,
) -> None:
    """将 V14 前半段底座命令（doctor/status/authorize/new/read/preview/design/correct-design/review/inspect-design）注册到子命令集。"""
    add_project_cli_commands(subparsers)
    subparsers.choices["doctor"].set_defaults(func=run_doctor_cli)
    subparsers.choices["status"].set_defaults(func=run_status_cli)
    subparsers.choices["authorize"].set_defaults(func=run_authorize_cli)

    p_new = subparsers.add_parser("new", help="为新项目复制正式空白表（V2 · 34 格）或已填副本到 projects/<项目名>/")
    p_new.add_argument("name", metavar="项目名")
    p_new.add_argument(
        "--from",
        dest="source",
        type=Path,
        default=None,
        metavar="已填表.xlsx",
        help="从指定 .xlsx 副本建立项目（自动兼容 V2 34 格与历史 V1 46 格）",
    )
    need_group = p_new.add_mutually_exclusive_group()
    need_group.add_argument("--need", default="", metavar="任务描述")
    need_group.add_argument(
        "--need-file",
        dest="need_file",
        type=Path,
        default=None,
        metavar="任务需求.txt",
        help="从已有文本文件导入多行任务需求（UTF-8）",
    )
    p_new.set_defaults(func=run_new_cli)

    p_read = subparsers.add_parser("read", help="读取本项目保存的填写表，准备设计输入快照")
    p_read.add_argument("name", metavar="项目名或目录")
    p_read.set_defaults(func=run_read_cli)

    p_preview = subparsers.add_parser("preview", help="离线核对锁定值并保存 DeepSeek 待发请求")
    p_preview.add_argument("name", metavar="项目名或目录")
    p_preview.add_argument("--record", metavar="快照摘要", help="复查指定的读表记录，省略时采集当前填写副本")
    p_preview.add_argument(
        "--model",
        choices=list(SUPPORTED_MODELS),
        default=None,
        help=f"产品模型（全程仅支持最新模型 {MODEL} / {MODEL_VERSION}）",
    )
    p_preview.set_defaults(func=run_preview_cli)

    p_design = subparsers.add_parser("design", help="从已预览输入取得整车设计草案并检查缺项")
    p_design.add_argument("name", metavar="项目名或目录")
    p_design.add_argument("--record", default=None, metavar="快照摘要（省略自动取最新）")
    p_design.add_argument("--request", default=None, metavar="待发请求摘要（省略自动取最新）")
    mode = p_design.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path, metavar="人工回复.json", help="只读离线样本，保留测试标识")
    mode.add_argument("--live", action="store_true", help="用本项目已批准预算取得真实流式回复")
    p_design.add_argument("--no-build-sysml", action="store_true", help="跳过完成后自动 build-sysml 出图")
    p_design.add_argument("--no-render", action="store_true", help="自动 build-sysml 时跳过四视图渲染")
    p_design.set_defaults(func=run_design_cli)

    p_repair = subparsers.add_parser("correct-design", help="以当前 model.sysml 导出设计为基准接续修订（拦截 AI 改锁定值并自动重出图）")
    p_repair.add_argument("name", metavar="项目名或目录")
    p_repair.add_argument("--record", default=None, metavar="快照摘要（省略自动取最新）")
    p_repair.add_argument("--request", default=None, metavar="待发请求摘要（省略自动取最新）")
    p_repair.add_argument(
        "--issue",
        "--feedback",
        dest="issue",
        default="按缺项修正",
        metavar="纠错或修改意见",
        help="纠错或自定义修改意见（--feedback 为 --issue 的同义别名；省略默认「按缺项修正」）",
    )
    p_repair.add_argument("--live", action="store_true", help="显式标明发起真实 API 修正调用（默认即联网修正）")
    p_repair.add_argument("--no-build-sysml", action="store_true", help="修订通过后跳过自动重新 build-sysml")
    p_repair.add_argument("--no-render", action="store_true", help="自动重新 build-sysml 时跳过四视图渲染")
    p_repair.set_defaults(func=run_correct_design_cli)

    if include_v14_review:
        p_rev = subparsers.add_parser("review", help="在由 model.sysml 导出的设计上重跑全部四项审阅护栏（并保留审阅证据）")
        p_rev.add_argument("name", metavar="项目名或目录")
        p_rev.add_argument("--record", default=None, metavar="快照摘要（省略自动取最新）")
        p_rev.add_argument("--request", default=None, metavar="待发请求摘要（省略自动取最新）")
        p_rev.add_argument("--result", default=None, metavar="读回结果摘要（省略自动取最新）")
        p_rev.add_argument("--brief", action="store_true", help="终端输出精简审阅摘要")
        p_rev.add_argument("--json", dest="as_json", action="store_true", help="输出审阅护栏 JSON")
        p_rev.add_argument("--studio", action="store_true", help="审阅后直接拉起常驻本地工作台")
        p_rev.add_argument("--port", type=int, default=8765, help="配合 --studio 使用的工作台端口（默认 8765）")
        p_rev.add_argument("--open", dest="open_browser", action="store_true", help="配合 --studio 自动打开浏览器")
        p_rev.set_defaults(func=run_review_v14_cli)

        p_insp = subparsers.add_parser("inspect-design", help="只读检查当前由 model.sysml 导出的设计（重跑全部四项审阅护栏）")
        p_insp.add_argument("name", metavar="项目名或目录")
        p_insp.add_argument("--record", default=None, metavar="快照摘要（省略自动取最新）")
        p_insp.add_argument("--request", default=None, metavar="待发请求摘要（省略自动取最新）")
        p_insp.add_argument("--result", default=None, metavar="读回结果摘要（省略自动取最新）")
        p_insp.add_argument("--summary", "--brief", dest="summary", action="store_true", help="输出精简卡片摘要")
        p_insp.add_argument("--json", dest="as_json", action="store_true", help="输出审阅护栏 JSON")
        p_insp.add_argument("--studio", action="store_true", help="查看后直接拉起常驻本地工作台")
        p_insp.add_argument("--port", type=int, default=8765, help="配合 --studio 使用的工作台端口（默认 8765）")
        p_insp.add_argument("--open", dest="open_browser", action="store_true", help="配合 --studio 自动打开浏览器")
        p_insp.set_defaults(func=run_inspect_design_v14_cli)


def main(argv: list[str] | None = None) -> int:
    """兼容 V13 调度子命令表的本地独立入口（全部指向 week15）。"""
    parser = argparse.ArgumentParser(prog="v14", description="V14 爬楼小车前半段项目调度底座")
    commands = parser.add_subparsers(dest="command")
    add_front_half_commands(commands, include_v14_review=False)

    from .design_review import add_review_commands, run_review_command

    add_review_commands(commands)
    for brief_cmd in ("review", "revise", "review-correction", "amend-design"):
        sub_parser = commands.choices.get(brief_cmd)
        if sub_parser is not None:
            sub_parser.add_argument(
                "--brief",
                action="store_true",
                help="终端仅输出精简审阅摘要（仍完整生成审阅 Excel 与完整版终端审阅文本）",
            )
    from .design_tools import add_tool_commands, run_tool_command

    add_tool_commands(commands)
    from .design_trajectory import TRAJECTORY_COMMANDS, add_trajectory_commands, run_trajectory_command

    add_trajectory_commands(commands)

    diagnose_cmd = commands.add_parser("diagnose", help="只读定量力学诊断已有仿真轨迹（默认零写入）")
    diagnose_cmd.add_argument("name", metavar="项目名")
    diagnose_cmd.add_argument("--sources", type=Path, default=None, metavar="源码目录（省略自动取最新）")
    diagnose_cmd.add_argument("--best", action="store_true", help="优先诊断最新控制闭环总结中的最佳轮次")
    diagnose_cmd.add_argument("--attempt", type=int, default=None, metavar="仿真序号（省略自动取最新）")
    diagnose_cmd.add_argument("--readback", type=Path, default=None, metavar="指定同一仿真的读回记录")
    diagnose_cmd.add_argument("--json", dest="as_json", action="store_true", help="输出完整诊断 JSON")
    diagnose_cmd.add_argument("--save", action="store_true", help="可选：保存诊断 JSON")

    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if hasattr(args, "func") and callable(args.func):
        return int(args.func(args))

    def _dispatch_legacy() -> int:
        project = resolve_project_dir(args.name)
        if args.command == "diagnose":
            return run_diagnose(args, project)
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
        raise ValueError(f"不支持的子命令：{args.command}")

    return run_cli_safely(_dispatch_legacy)


__all__ = [
    "FORM",
    "PROJECTS",
    "READONLY_LEGACY_DIRS",
    "ROOT",
    "RULES",
    "TASK",
    "TEMPLATE",
    "TEMPLATE_V2",
    "add_front_half_commands",
    "assert_writable_project_dir",
    "is_readonly_legacy_path",
    "main",
    "new_project",
    "prepare_input",
    "project_path",
    "resolve_design_id",
    "resolve_preview_id",
    "resolve_project_dir",
    "resolve_record_dir",
    "resolve_sources_dir",
    "run_authorize_cli",
    "run_cli_safely",
    "run_correct_design_cli",
    "run_design_cli",
    "run_doctor_cli",
    "run_inspect_design_v14_cli",
    "run_new_cli",
    "run_preview_cli",
    "run_read_cli",
    "run_review_v14_cli",
    "run_status_cli",
    "saved_record",
]
