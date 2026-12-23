"""V15 Multi-Domain MBSE Unified CLI Shell (``v15 domains``, ``v15 doctor``, ``v15 new``, ``v15 diagram``, ``v15 chat``, ...).

Architecture:
- ZERO direct imports of ``v14_*`` modules anywhere in ``v15.py``!
- Domain registry & ``project.json`` routing live in ``mbse_core/``.
- Domain cartridges live in ``packs/<domain_id>/`` implementing ``packs.protocol.DomainPack``.
- Dynamic CLI routing aggregates ``CommandSpec`` value flags and read/write markers across
  all registered domain packs while keeping backward-compatible helpers.
- Strictly protects read-only historical baseline directories ``week14`` and ``week15``.
"""

from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, version as pkg_version
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Iterable

WEEK16_DIR = Path(__file__).resolve().parent
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

from mbse_core.eids.cli import run_eids_check_cli, run_export_eids_db_cli  # noqa: E402
from mbse_core.registry import DomainRegistry, UnknownDomainError  # noqa: E402
from mbse_core.render.layout_engine import LayoutEngineError, find_node_executable  # noqa: E402
from mbse_core.runtime.omc_runner import OMC_WORK_ROOT, find_omc_executable  # noqa: E402
from mbse_core.runtime.project_store import (  # noqa: E402
    PROJECT_MANIFEST_FILENAME,
    PROJECTS_ROOT,
    ProjectIdentityError,
    ProjectPathError,
    ReadonlyLegacyPathError,
    is_readonly_legacy_path,
    resolve_project_path,
)
from packs.bootstrap import create_default_registry  # noqa: E402
from packs.protocol import CommandSpec, DomainPack  # noqa: E402

_PLATFORM_COMMANDS: frozenset[str] = frozenset({
    "domains",
    "doctor",
    "new",
    "eids-check",
    "export-eids-db",
    "chat",
    "diagram",
    "help",
})

PROJECT_READONLY_COMMANDS: frozenset[str] = frozenset({
    "status",
    "studio",
    "inspect-design",
    "budget-status",
    "check-sources",
    "parse",
    "judge",
    "judge-overlay",
    "diagnose",
    "follow-up",
    "reopen",
})

PROJECT_WRITE_COMMANDS: frozenset[str] = frozenset({
    "authorize",
    "read",
    "preview",
    "design",
    "correct-design",
    "review",
    "build-sysml",
    "confirm",
    "generate",
    "assemble",
    "sync",
    "patch",
    "omc-run",
    "compile",
    "simulate",
    "readback",
    "improve-control",
    "readback-drill",
})

PROJECT_ROUTED_COMMANDS: frozenset[str] = PROJECT_READONLY_COMMANDS | PROJECT_WRITE_COMMANDS

# Baseline value-taking flags (preserved for V14 flag parity contract; dynamically merged with pack CommandSpecs)
_FLAGS_WITH_VALUE: frozenset[str] = frozenset({
    "--record",
    "--request",
    "--result",
    "--model",
    "--fixture",
    "--issue",
    "--feedback",
    "--port",
    "--host",
    "--design",
    "--manifest",
    "--package-name",
    "--actor",
    "--note",
    "--control-source",
    "--model-name",
    "--servo-gain-policy",
    "--set",
    "--doc",
    "--expected-sha256",
    "--compile-timeout",
    "--sim-timeout",
    "--judge",
    "--version",
    "--topic",
    "--step",
    "--max-rounds",
    "--requests",
    "--repairs",
    "--single-input",
    "--max-output",
    "--timeout",
    "--fee",
    "--hours",
    "--parse-limit",
    "--compile-limit",
    "--simulate-limit",
    "--parse-timeout",
    "--simulate-timeout",
    "--proposal",
    "--reason",
    "--approval-note",
})


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _extract_positional_project_arg(
    rest: list[str],
    *,
    value_flags: Iterable[str] | None = None,
) -> str | None:
    """Locate the first positional project argument in *rest*, skipping value-taking flags.

    Preserves single-positional-argument compatibility (``_extract_positional_project_arg(rest)``)
    while allowing callers to merge dynamic ``CommandSpec.value_flags``.
    """
    effective_flags = (
        _FLAGS_WITH_VALUE | frozenset(value_flags)
        if value_flags is not None
        else _FLAGS_WITH_VALUE
    )
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            return rest[i + 1] if i + 1 < len(rest) else None
        if tok.startswith("-"):
            flag_name = tok.split("=", 1)[0]
            if "=" not in tok and flag_name in effective_flags:
                i += 2
            else:
                i += 1
            continue
        return tok
    return None


def _collect_pack_value_flags(registry: DomainRegistry, command: str | None = None) -> frozenset[str]:
    """Merge ``CommandSpec.value_flags`` declared across registered domain packs."""
    extra: set[str] = set()
    for desc in registry.list_domains():
        for spec in getattr(desc, "command_specs", ()) or ():
            if command is None or spec.name == command:
                extra.update(spec.value_flags)
    return _FLAGS_WITH_VALUE | frozenset(extra)


def _find_command_spec(
    command: str,
    registry: DomainRegistry,
    *,
    pack: DomainPack | None = None,
) -> CommandSpec | None:
    if pack is not None:
        spec = pack.descriptor.command_spec_map().get(command)
        if spec is not None:
            return spec
    for desc in registry.list_domains():
        spec = desc.command_spec_map().get(command)
        if spec is not None:
            return spec
    return None


def _has_flag(rest: list[str], flags: Iterable[str]) -> bool:
    flag_set = set(flags)
    if not flag_set:
        return False
    for tok in rest:
        if tok == "--":
            break
        if tok.split("=", 1)[0] in flag_set:
            return True
    return False


def _is_write_invocation(
    command: str,
    rest: list[str],
    registry: DomainRegistry,
    *,
    pack: DomainPack | None = None,
) -> bool:
    spec = _find_command_spec(command, registry, pack=pack)
    if spec is not None:
        if spec.readonly:
            return _has_flag(rest, spec.write_trigger_flags)
        return not _has_flag(rest, spec.readonly_trigger_flags)
    return (
        command not in PROJECT_READONLY_COMMANDS
        or (command == "diagnose" and _has_flag(rest, ("--save",)))
        or (command == "judge" and _has_flag(rest, ("--recompute",)))
    )


def _cmd_domains(argv: list[str], registry: DomainRegistry) -> int:
    parser = argparse.ArgumentParser(prog="v15 domains", description="列出当前已注册的 V15 领域包。")
    parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出领域包列表")
    args = parser.parse_args(argv)
    descriptors = registry.list_domains()
    if args.as_json:
        _print_json({
            "schema": "v15_domains_v1",
            "default_domain": registry.default_domain_id() if descriptors else None,
            "count": len(descriptors),
            "domains": [d.to_dict() for d in descriptors],
        })
        return 0
    print(f"V15 已注册领域包（共 {len(descriptors)} 个）：")
    for desc in descriptors:
        print(f"  - {desc.domain_id} (v{desc.pack_version}, {desc.status}) · {desc.display_name}")
        print(f"    {desc.description}")
        if desc.default_template:
            print(f"    默认模板：{desc.default_template}")
    return 0


def _collect_doctor_report(registry: DomainRegistry) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    ok = True

    checks.append({
        "name": "python",
        "ok": True,
        "detail": sys.version.splitlines()[0],
    })

    for pkg in ("sysmlpy", "antlr4-python3-runtime", "openpyxl"):
        try:
            ver = pkg_version(pkg)
            checks.append({"name": f"pkg:{pkg}", "ok": True, "detail": ver})
        except PackageNotFoundError:
            ok = False
            checks.append({"name": f"pkg:{pkg}", "ok": False, "detail": "未安装"})

    try:
        node_exe = Path(find_node_executable())
        try:
            proc = subprocess.run(
                [str(node_exe), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            node_ver = (proc.stdout or proc.stderr or "").strip()
            checks.append({"name": "node", "ok": proc.returncode == 0, "detail": f"{node_ver} ({node_exe})"})
            if proc.returncode != 0:
                ok = False
        except Exception as exc:
            ok = False
            checks.append({"name": "node", "ok": False, "detail": f"{node_exe}: {exc}"})
    except LayoutEngineError as exc:
        ok = False
        checks.append({"name": "node", "ok": False, "detail": str(exc)})

    omc_exe = find_omc_executable()
    if omc_exe.is_file():
        try:
            proc = subprocess.run(
                [str(omc_exe), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            omc_ver = (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr) else "已找到"
            checks.append({"name": "openmodelica", "ok": True, "detail": f"{omc_ver} ({omc_exe})"})
        except Exception as exc:
            checks.append({"name": "openmodelica", "ok": True, "detail": f"可执行文件存在但版本探测受限 ({omc_exe}: {exc})"})
    else:
        ok = False
        checks.append({"name": "openmodelica", "ok": False, "detail": f"未找到 omc.exe（探测路径：{omc_exe}）"})

    proj_ok = PROJECTS_ROOT.is_dir()
    if not proj_ok:
        ok = False
    checks.append({
        "name": "projects_dir",
        "ok": proj_ok,
        "detail": str(PROJECTS_ROOT),
    })

    expected_omc_root = (WEEK16_DIR / "results" / "omc-work").resolve()
    actual_omc_root = OMC_WORK_ROOT.resolve()
    omc_isolated = actual_omc_root == expected_omc_root and str(actual_omc_root).isascii()
    if not omc_isolated:
        ok = False
    checks.append({
        "name": "omc_work_isolation",
        "ok": omc_isolated,
        "detail": str(actual_omc_root),
    })

    domains = [d.domain_id for d in registry.list_domains()]
    dom_ok = len(domains) >= 1
    if not dom_ok:
        ok = False
    checks.append({
        "name": "registered_domains",
        "ok": dom_ok,
        "detail": ", ".join(domains) or "(空)",
    })

    return {
        "schema": "v15_doctor_v1",
        "status": "PASS" if ok else "FAIL",
        "week16_root": str(WEEK16_DIR),
        "domains": domains,
        "checks": checks,
    }


def _cmd_doctor(argv: list[str], registry: DomainRegistry) -> int:
    parser = argparse.ArgumentParser(prog="v15 doctor", description="V15 多领域 MBSE 平台环境与领域包自检。")
    parser.add_argument("--json", dest="as_json", action="store_true", help="输出结构化自检 JSON")
    parser.add_argument("--full-v14", dest="full_v14", action="store_true", help="额外运行爬楼车 V14 详细依赖检查")
    args = parser.parse_args(argv)
    report = _collect_doctor_report(registry)
    if args.as_json:
        _print_json(report)
        return 0 if report["status"] == "PASS" else 1
    print("================ V15 MBSE 平台环境自检 ================")
    for item in report["checks"]:
        tag = "[OK]" if item["ok"] else "[FAIL]"
        print(f"{tag} {item['name']}: {item['detail']}")
    print(f"自检结论：{'通过（环境就绪）' if report['status'] == 'PASS' else '存在缺项，请按上方提示修复'}")
    if args.full_v14 and registry.has("stair_climber"):
        print("\n--- 爬楼车领域包（V14 基线）附加检查 ---")
        rc_v14 = registry.get("stair_climber").dispatch_cli("doctor", [])
        if rc_v14 != 0:
            return rc_v14
    return 0 if report["status"] == "PASS" else 1


def _cmd_new(argv: list[str], registry: DomainRegistry) -> int:
    parser = argparse.ArgumentParser(
        prog="v15 new",
        description="按指定领域新建项目目录并写入 project.json 项目身份证。",
    )
    parser.add_argument("name", metavar="项目名")
    parser.add_argument(
        "--domain",
        default=None,
        help="目标领域 ID（默认 stair_climber；可用 v15 domains 查看）",
    )
    parser.add_argument(
        "--from",
        dest="source",
        type=Path,
        default=None,
        metavar="已填表.xlsx",
        help="可选：从指定模板或填写副本初始化项目",
    )
    need_group = parser.add_mutually_exclusive_group()
    need_group.add_argument("--need", default="", metavar="任务描述")
    need_group.add_argument(
        "--need-file",
        dest="need_file",
        type=Path,
        default=None,
        metavar="任务需求.txt",
        help="可选：从 UTF-8 文本文件导入任务需求",
    )
    args = parser.parse_args(argv)

    domain_id = args.domain or registry.default_domain_id()
    try:
        pack = registry.get(domain_id)
    except UnknownDomainError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    need_text = args.need
    if args.need_file is not None:
        if not args.need_file.is_file():
            print(f"错误：找不到任务需求文件：{args.need_file}", file=sys.stderr)
            return 1
        need_text = args.need_file.read_text(encoding="utf-8-sig")

    try:
        project_dir = resolve_project_path(args.name, must_be_writable=True, allow_explicit_path=False)
        created = pack.new_project(project_dir, source=args.source, need=need_text)
    except (ProjectPathError, ReadonlyLegacyPathError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    print(f"已写入项目身份证：{created / 'project.json'}（domain={pack.domain_id}，pack_version={pack.pack_version}）")
    return 0


def _collect_registered_pack_commands(registry: DomainRegistry) -> set[str]:
    """Dynamically aggregate all project-routed commands declared by registered domain packs."""
    cmds: set[str] = set(PROJECT_ROUTED_COMMANDS)
    for desc in registry.list_domains():
        for cmd in desc.supported_commands:
            if cmd and cmd not in _PLATFORM_COMMANDS:
                cmds.add(cmd)
        for spec in getattr(desc, "command_specs", ()) or ():
            if spec.name and spec.name not in _PLATFORM_COMMANDS:
                cmds.add(spec.name)
    return cmds


def _select_pack_for_command(command: str, registry: DomainRegistry) -> DomainPack:
    """Select the pack best matching *command* when no existing project manifest is available."""
    default_id = registry.default_domain_id()
    default_pack = registry.get(default_id)
    if (
        command in default_pack.descriptor.supported_commands
        or command in default_pack.descriptor.command_spec_map()
    ):
        return default_pack
    for desc in registry.list_domains():
        if command in desc.supported_commands or command in desc.command_spec_map():
            return registry.get(desc.domain_id)
    return default_pack


def _cmd_project_routed(command: str, rest: list[str], registry: DomainRegistry) -> int:
    dyn_value_flags = _collect_pack_value_flags(registry, command)
    proj_arg = _extract_positional_project_arg(rest, value_flags=dyn_value_flags)

    if any(tok in ("-h", "--help") for tok in rest):
        if proj_arg is not None:
            try:
                pdir_help = resolve_project_path(proj_arg, must_be_writable=False)
                if pdir_help.is_dir():
                    pack_help, _ = registry.resolve_for_project(pdir_help, allow_legacy_fallback=True)
                    return int(pack_help.dispatch_cli(command, rest, project_dir=pdir_help))
            except (ProjectPathError, ProjectIdentityError, UnknownDomainError, OSError):
                pass
        return int(_select_pack_for_command(command, registry).dispatch_cli(command, rest))

    if proj_arg is None:
        return int(_select_pack_for_command(command, registry).dispatch_cli(command, rest))

    # First resolve read-only to inspect manifest/pack-specific CommandSpec, then enforce write guard
    try:
        project_dir_ro = resolve_project_path(proj_arg, must_be_writable=False)
    except (ProjectPathError, ReadonlyLegacyPathError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    resolved_pack: DomainPack | None = None
    if project_dir_ro.is_dir():
        try:
            resolved_pack, _manifest = registry.resolve_for_project(project_dir_ro, allow_legacy_fallback=True)
        except UnknownDomainError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        except (ProjectIdentityError, ProjectPathError) as exc:
            if command == "build-sysml":
                resolved_pack = _select_pack_for_command(command, registry)
            else:
                print(f"错误：{exc}", file=sys.stderr)
                return 2
    elif command == "build-sysml":
        resolved_pack = _select_pack_for_command(command, registry)
    else:
        is_write_missing = _is_write_invocation(command, rest, registry, pack=None)
        if is_write_missing and is_readonly_legacy_path(project_dir_ro):
            print(
                f"错误：禁止对只读历史基线目录（week14/week15）执行写命令 {command}：{project_dir_ro}",
                file=sys.stderr,
            )
            return 1
        print(f"错误：未找到项目目录（请先使用 v15 new 创建项目或核对路径）：{project_dir_ro}", file=sys.stderr)
        return 1

    is_write = _is_write_invocation(command, rest, registry, pack=resolved_pack)
    try:
        project_dir = resolve_project_path(proj_arg, must_be_writable=is_write)
    except (ProjectPathError, ReadonlyLegacyPathError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if is_write and is_readonly_legacy_path(project_dir):
        print(
            f"错误：禁止对只读历史基线目录（week14/week15）执行写命令 {command}：{project_dir}",
            file=sys.stderr,
        )
        return 1

    return int(resolved_pack.dispatch_cli(command, rest, project_dir=project_dir))


def _cmd_eids_check(argv: list[str], registry: DomainRegistry) -> int:
    return run_eids_check_cli(argv, registry=registry)


def _cmd_export_eids_db(argv: list[str], registry: DomainRegistry) -> int:
    return run_export_eids_db_cli(argv, registry=registry)


def _cmd_diagram(argv: list[str], registry: DomainRegistry) -> int:
    from mbse_core.render.diagram_cli import run_diagram_cli

    return int(run_diagram_cli(argv, registry=registry))


def _resolve_studio_target(
    rest: list[str],
    registry: DomainRegistry,
) -> tuple[str, Path, DomainPack | None, bool]:
    """Resolve ``v15 studio`` backend routing target.

    Returns ``(backend, project_dir, pack_or_none, force_readonly)`` where *backend* is
    either ``"v14_legacy"`` or ``"mbse_core"``.
    """
    dyn_value_flags = _collect_pack_value_flags(registry, "studio")
    proj_arg = _extract_positional_project_arg(rest, value_flags=dyn_value_flags)
    if proj_arg is None:
        raise ProjectPathError("缺少项目名或项目目录参数（用法：v15 studio <项目名或目录> [--port 8766] [--readonly]）。")

    project_dir = resolve_project_path(proj_arg, must_be_writable=False)
    if not project_dir.is_dir():
        raise FileNotFoundError(f"未找到项目目录：{project_dir}")

    force_readonly = bool(is_readonly_legacy_path(project_dir) or _has_flag(rest, ("--readonly",)))

    manifest_file = project_dir / PROJECT_MANIFEST_FILENAME
    try:
        resolved_pack, _manifest = registry.resolve_for_project(project_dir, allow_legacy_fallback=True)
        backend = str(getattr(resolved_pack.descriptor.capabilities, "studio_backend", "mbse_core"))
        return backend, project_dir, resolved_pack, force_readonly
    except UnknownDomainError:
        raise
    except ProjectIdentityError:
        # Standalone generic SysML directory (no project.json, not stair_climber, has model.sysml)
        if not manifest_file.exists() and (project_dir / "model.sysml").is_file():
            return "mbse_core", project_dir, None, force_readonly
        raise


def _cmd_studio(
    rest: list[str],
    registry: DomainRegistry,
    *,
    generic_runner: Any | None = None,
) -> int:
    """Route ``v15 studio`` by ``capabilities.studio_backend`` with automatic ``week14/week15`` read-only protection."""
    if not rest or any(tok in ("-h", "--help") for tok in rest):
        dyn_value_flags = _collect_pack_value_flags(registry, "studio")
        proj_arg = _extract_positional_project_arg(rest, value_flags=dyn_value_flags)
        if proj_arg is not None:
            try:
                backend, pdir_help, pack_help, _ro = _resolve_studio_target(rest, registry)
                if backend == "v14_legacy" and pack_help is not None:
                    return int(pack_help.dispatch_cli("studio", rest, project_dir=pdir_help))
            except (ProjectPathError, ProjectIdentityError, UnknownDomainError, FileNotFoundError, OSError):
                pass
        print(
            "V15 多领域离线 Studio 启动入口（v15 studio）\n\n"
            "用法：\n"
            "  v15 studio <项目名或目录> [--host 127.0.0.1] [--port 8766] [--readonly] [--open]\n\n"
            "自动分流规则：\n"
            "  - stair_climber（studio_backend=v14_legacy）：转交爬楼车 V14 Studio 工作台；\n"
            "  - 其他领域包 / 通用 SysML 项目（studio_backend=mbse_core）：启动 V15 能力驱动多领域 Studio；\n"
            "  - 历史只读基线目录（week14/week15）：自动强制只读模式并缓存至 week16/results/studio-cache/，原目录零写入。\n"
        )
        return 0

    try:
        backend, project_dir, resolved_pack, force_readonly = _resolve_studio_target(rest, registry)
    except (UnknownDomainError, ProjectIdentityError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except (ProjectPathError, FileNotFoundError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if backend == "v14_legacy" and resolved_pack is not None:
        forward_rest = list(rest)
        if is_readonly_legacy_path(project_dir):
            print(
                f"[只读保护] 检测到历史只读目录（week14/week15），已自动强制只读打开：{project_dir}"
            )
            if not _has_flag(forward_rest, ("--readonly",)):
                forward_rest.append("--readonly")
        return int(resolved_pack.dispatch_cli("studio", forward_rest, project_dir=project_dir))

    if generic_runner is None:
        from mbse_core.studio.server import run_generic_studio_cli

        generic_runner = run_generic_studio_cli

    return int(
        generic_runner(
            rest,
            project_dir=project_dir,
            pack=resolved_pack,
            force_readonly=force_readonly,
        )
    )


def _print_help(registry: DomainRegistry) -> None:
    domains_str = ", ".join(registry.domain_ids()) or "(空)"
    extra_cmds = sorted(_collect_registered_pack_commands(registry) - set(PROJECT_ROUTED_COMMANDS))
    extra_line = f"\n已注册领域扩展命令：{', '.join(extra_cmds)}\n" if extra_cmds else ""
    print(
        "V15 多领域 MBSE 统一 CLI 入口（按 project.json 自动路由领域包）\n\n"
        f"当前已注册领域：{domains_str}\n\n"
        "平台级命令：\n"
        "  v15 domains [--json]                                        列出已注册领域包\n"
        "  v15 doctor [--json] [--full-v14]                            运行平台环境与领域包自检\n"
        "  v15 new <项目名> [--domain <id>] [...]                      新建项目并写入 project.json\n"
        "  v15 chat [项目名或目录]                                     进入 V15 选领域转交交互外壳\n"
        "  v15 eids-check <项目> [--json] [--no-write]                 轻量 eIDS 投影与来源/哈希体检\n"
        "  v15 export-eids-db <项目> [--out <db>] [--allow-errors] [--json] 单向导出通用 12 表 + 3 视图 SQLite\n"
        "  v15 diagram [...]                                           多领域离线出图路由（支持通用 SysML 与 V14 兼容）\n\n"
        "按项目身份证自动路由的生命周期命令（兼容历史 V14 爬楼车项目只读回退）：\n"
        "  status, authorize, read, preview, design, correct-design, review,\n"
        "  inspect-design, build-sysml, studio, confirm, generate (assemble),\n"
        "  sync, budget-status, patch, check-sources, parse, omc-run, compile,\n"
        "  simulate, readback, judge, judge-overlay, diagnose, follow-up,\n"
        "  reopen, improve-control, readback-drill"
        f"{extra_line}\n"
    )


def main(
    argv: list[str] | None = None,
    *,
    registry: DomainRegistry | None = None,
) -> int:
    reg = registry if registry is not None else create_default_registry()
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] in ("-h", "--help", "help"):
        _print_help(reg)
        return 0

    cmd, rest = raw[0], raw[1:]
    if cmd == "domains":
        return _cmd_domains(rest, reg)
    if cmd == "doctor":
        return _cmd_doctor(rest, reg)
    if cmd == "new":
        return _cmd_new(rest, reg)
    if cmd == "eids-check":
        return _cmd_eids_check(rest, reg)
    if cmd == "export-eids-db":
        return _cmd_export_eids_db(rest, reg)
    if cmd == "chat":
        import v15_chat

        return int(v15_chat.main(rest, registry=reg))
    if cmd == "diagram":
        return _cmd_diagram(rest, reg)
    if cmd == "studio":
        return _cmd_studio(rest, reg)
    if cmd in _collect_registered_pack_commands(reg):
        return _cmd_project_routed(cmd, rest, reg)

    print(f"错误：未识别的 v15 子命令：{cmd!r}（运行 v15 --help 查看支持命令）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
