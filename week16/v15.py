"""V15 Multi-Domain MBSE Unified CLI Shell (``v15 domains``, ``v15 doctor``, ``v15 new``, ``v15 chat``, ...).

Architecture:
- Domain registry & ``project.json`` routing live in ``mbse_core/``.
- Domain cartridges live in ``packs/<domain_id>/`` implementing ``packs.protocol.DomainPack``.
- Existing stair-climber projects (with ``project.json`` or historical V14 read-only fallback)
  route automatically to ``packs/stair_climber`` without modifying V14 core internals.
- Strictly protects read-only historical baseline directories ``week14`` and ``week15``.
"""

from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, version as pkg_version
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

WEEK16_DIR = Path(__file__).resolve().parent
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

from mbse_core.eids import EidsView, export_eids_sqlite  # noqa: E402
from mbse_core.registry import DomainRegistry, UnknownDomainError  # noqa: E402
from mbse_core.sysml.parser import ensure_parser_warmed  # noqa: E402
from mbse_core.runtime.project_store import (  # noqa: E402
    PROJECTS_ROOT,
    ProjectIdentityError,
    ProjectPathError,
    ReadonlyLegacyPathError,
    assert_writable_project_dir,
    is_readonly_legacy_path,
    resolve_project_path,
)
from packs.bootstrap import create_default_registry  # noqa: E402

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

# Flags in V14 subcommands that consume a following value token (so we locate the positional project arg reliably)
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


def _extract_positional_project_arg(rest: list[str]) -> str | None:
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            return rest[i + 1] if i + 1 < len(rest) else None
        if tok.startswith("-"):
            flag_name = tok.split("=", 1)[0]
            if "=" not in tok and flag_name in _FLAGS_WITH_VALUE:
                i += 2
            else:
                i += 1
            continue
        return tok
    return None


def _find_node_exe() -> Path | None:
    which_node = shutil.which("node")
    if which_node:
        return Path(which_node)
    fallback = Path(r"D:\node.js\node.exe")
    if fallback.is_file():
        return fallback
    return None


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

    node_exe = _find_node_exe()
    if node_exe is not None:
        try:
            proc = subprocess.run([str(node_exe), "--version"], capture_output=True, text=True, timeout=10)
            node_ver = (proc.stdout or proc.stderr or "").strip()
            checks.append({"name": "node", "ok": proc.returncode == 0, "detail": f"{node_ver} ({node_exe})"})
            if proc.returncode != 0:
                ok = False
        except Exception as exc:
            ok = False
            checks.append({"name": "node", "ok": False, "detail": f"{node_exe}: {exc}"})
    else:
        ok = False
        checks.append({"name": "node", "ok": False, "detail": "未找到 node 可执行文件"})

    from v14_core.design_tools import find_omc
    from v14_core.v14_workflow import V14_OMC_WORK_ROOT

    omc_exe = find_omc()
    if omc_exe.is_file():
        try:
            proc = subprocess.run([str(omc_exe), "--version"], capture_output=True, text=True, timeout=15)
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

    omc_isolated = V14_OMC_WORK_ROOT.name == "v15-runs" and str(V14_OMC_WORK_ROOT).isascii()
    if not omc_isolated:
        ok = False
    checks.append({
        "name": "omc_work_isolation",
        "ok": omc_isolated,
        "detail": str(V14_OMC_WORK_ROOT),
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


def _cmd_project_routed(command: str, rest: list[str], registry: DomainRegistry) -> int:
    if any(tok in ("-h", "--help") for tok in rest):
        return registry.get(registry.default_domain_id()).dispatch_cli(command, rest)

    proj_arg = _extract_positional_project_arg(rest)
    if proj_arg is None:
        # Let downstream argparse emit its normal usage error
        return registry.get(registry.default_domain_id()).dispatch_cli(command, rest)

    is_write = (
        command in PROJECT_WRITE_COMMANDS
        or (command == "diagnose" and "--save" in rest)
        or (command == "judge" and "--recompute" in rest)
    )
    try:
        project_dir = resolve_project_path(proj_arg, must_be_writable=is_write)
    except (ProjectPathError, ReadonlyLegacyPathError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if is_write and is_readonly_legacy_path(project_dir):
        print(f"错误：禁止对只读历史基线目录（week14/week15）执行写命令 {command}：{project_dir}", file=sys.stderr)
        return 1

    if project_dir.is_dir():
        try:
            pack, _manifest = registry.resolve_for_project(project_dir, allow_legacy_fallback=True)
        except UnknownDomainError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        except (ProjectIdentityError, ProjectPathError) as exc:
            if command == "build-sysml":
                pack = registry.get(registry.default_domain_id())
            else:
                print(f"错误：{exc}", file=sys.stderr)
                return 2
    else:
        if command == "build-sysml":
            pack = registry.get(registry.default_domain_id())
        else:
            pack = registry.get(registry.default_domain_id())

    return int(pack.dispatch_cli(command, rest, project_dir=project_dir))


def _cmd_eids_check(argv: list[str], registry: DomainRegistry) -> int:
    parser = argparse.ArgumentParser(
        prog="v15 eids-check",
        description="从规范 model.sysml 单向投影轻量 eIDS 视图并执行来源/哈希/覆盖度体检。",
    )
    parser.add_argument("project", metavar="项目名或目录")
    parser.add_argument("--json", dest="as_json", action="store_true", help="输出结构化 JSON 结果")
    parser.add_argument("--no-write", dest="no_write", action="store_true", help="只读模式，不写回 eids_view.json")
    args = parser.parse_args(argv)

    write_json = not args.no_write
    try:
        project_dir = resolve_project_path(args.project, must_be_writable=write_json)
        if write_json and is_readonly_legacy_path(project_dir):
            raise ReadonlyLegacyPathError(
                f"禁止对只读历史基线目录（week14/week15）写入 eids_view.json（可加 --no-write 只读体检）：{project_dir}"
            )
        pack, manifest = registry.resolve_for_project(project_dir, allow_legacy_fallback=True)
    except (ProjectPathError, ReadonlyLegacyPathError, ProjectIdentityError, UnknownDomainError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2 if isinstance(exc, (UnknownDomainError, ProjectIdentityError)) else 1

    ensure_parser_warmed(announce=not args.as_json)
    res = pack.build_eids(project_dir, write_json=write_json)
    payload = {
        "schema": "v15_eids_check_v1",
        "domain": manifest.domain,
        "project_dir": str(project_dir),
        "status": res.status,
        "eids_json_path": str(res.eids_json_path) if res.eids_json_path else None,
        "error_count": res.error_count,
        "warn_count": res.warn_count,
        "summary": res.summary,
        "counts": (res.details or {}).get("counts", {}),
        "check": (res.details or {}).get("check", {}),
    }
    if args.as_json:
        _print_json(payload)
    else:
        print(f"[eIDS体检] {res.status} · {res.summary}")
        if res.eids_json_path:
            print(f"  已写入：{res.eids_json_path}")
        for f in ((res.details or {}).get("check") or {}).get("findings", [])[:15]:
            print(f"  [{f.get('severity')}] {f.get('rule_id')} {f.get('target')}: {f.get('message')}")
    return 0 if res.status in ("PASS", "WARN") else 1


def _cmd_export_eids_db(argv: list[str], registry: DomainRegistry) -> int:
    parser = argparse.ArgumentParser(
        prog="v15 export-eids-db",
        description="单向原子导出轻量 eIDS 通用 12 表 + 3 视图 SQLite 数据库。",
    )
    parser.add_argument("project", metavar="项目名或目录")
    parser.add_argument("--out", dest="out_path", type=Path, default=None, metavar="输出.sqlite", help="可选输出路径（默认 <项目>/eids_export.sqlite）")
    parser.add_argument("--json", dest="as_json", action="store_true", help="输出结构化 JSON 结果")
    args = parser.parse_args(argv)

    try:
        project_dir = resolve_project_path(args.project, must_be_writable=(args.out_path is None))
        target_db = (args.out_path if args.out_path is not None else (project_dir / "eids_export.sqlite")).resolve()
        assert_writable_project_dir(target_db.parent)
        pack, manifest = registry.resolve_for_project(project_dir, allow_legacy_fallback=True)
    except (ProjectPathError, ReadonlyLegacyPathError, ProjectIdentityError, UnknownDomainError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2 if isinstance(exc, (UnknownDomainError, ProjectIdentityError)) else 1

    ensure_parser_warmed(announce=not args.as_json)
    write_project_json = not is_readonly_legacy_path(project_dir) and args.out_path is None
    res = pack.build_eids(project_dir, write_json=write_project_json)
    if res.status == "ERROR":
        if args.as_json:
            _print_json({"schema": "v15_eids_export_v1", "status": "ERROR", "summary": res.summary})
        else:
            print(f"错误：{res.summary}", file=sys.stderr)
        return 1

    raw_view = (res.details or {}).get("eids_view")
    if isinstance(raw_view, dict):
        eids_view = EidsView.from_dict(raw_view)
    elif res.eids_json_path and res.eids_json_path.is_file():
        eids_view = EidsView.read_json(res.eids_json_path)
    else:
        print("错误：领域包未返回可导出的 eIDS 视图数据。", file=sys.stderr)
        return 1

    report = export_eids_sqlite(eids_view, target_db)
    payload = {
        "schema": "v15_eids_export_v1",
        "status": "PASS" if res.error_count == 0 else "WARN_WITH_ERRORS",
        "domain": manifest.domain,
        "project_dir": str(project_dir),
        "eids_status": res.status,
        "error_count": res.error_count,
        "warn_count": res.warn_count,
        "export": report.to_dict(),
    }
    if args.as_json:
        _print_json(payload)
    else:
        print(
            f"[eIDS导出] 已原子写出 SQLite：{report.db_path} "
            f"({report.table_count} 表 / {report.view_count} 视图 / FK={'OK' if report.foreign_keys_ok else 'FAIL'})"
        )
        print(f"  视图行数：{report.view_row_counts}")
    return 0


def _print_help(registry: DomainRegistry) -> None:
    domains_str = ", ".join(registry.domain_ids()) or "(空)"
    print(
        "V15 多领域 MBSE 统一 CLI 入口（按 project.json 自动路由领域包）\n\n"
        f"当前已注册领域：{domains_str}\n\n"
        "平台级命令：\n"
        "  v15 domains [--json]                           列出已注册领域包\n"
        "  v15 doctor [--json] [--full-v14]               运行平台环境与领域包自检\n"
        "  v15 new <项目名> [--domain <id>] [...]         新建项目并写入 project.json\n"
        "  v15 chat [项目名或目录]                        进入 V15 选领域转交交互外壳\n"
        "  v15 eids-check <项目> [--json] [--no-write]    轻量 eIDS 投影与来源/哈希体检\n"
        "  v15 export-eids-db <项目> [--out <db>] [--json] 单向导出通用 12 表 + 3 视图 SQLite\n"
        "  v15 diagram [...]                              离线四视图出图工具\n\n"
        "按项目身份证自动路由的生命周期命令（兼容无 project.json 的历史 V14 爬楼车项目只读回退）：\n"
        "  status, authorize, read, preview, design, correct-design, review,\n"
        "  inspect-design, build-sysml, studio, confirm, generate (assemble),\n"
        "  sync, budget-status, patch, check-sources, parse, omc-run, compile,\n"
        "  simulate, readback, judge, judge-overlay, diagnose, follow-up,\n"
        "  reopen, improve-control, readback-drill\n"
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
        import v14_diagram

        return int(v14_diagram.main(rest))
    if cmd in PROJECT_ROUTED_COMMANDS:
        return _cmd_project_routed(cmd, rest, reg)

    print(f"错误：未识别的 v15 子命令：{cmd!r}（运行 v15 --help 查看支持命令）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
