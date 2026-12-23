"""Shared CLI handlers for ``v15 eids-check`` and ``v15 export-eids-db``.

Lives in ``mbse_core/eids/`` so both ``v15.py`` and domain packs (e.g., ``StairClimberPack``)
can invoke the exact same implementation without creating a circular ``import v15`` dependency.
Zero dependency on ``v14_*`` or any concrete domain pack.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from mbse_core.registry import DomainRegistry, UnknownDomainError
from mbse_core.runtime.project_store import (
    ProjectIdentityError,
    ProjectPathError,
    ReadonlyLegacyPathError,
    assert_writable_project_dir,
    is_readonly_legacy_path,
    resolve_project_path,
)
from mbse_core.sysml.parser import ensure_parser_warmed
from packs.protocol import DomainPack

from .exporter import export_eids_sqlite
from .model import EidsView


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _resolve_pack_and_domain(
    project_dir: Path,
    *,
    registry: DomainRegistry | None,
    pack: DomainPack | None,
) -> tuple[DomainPack, str]:
    if registry is not None:
        resolved_pack, manifest = registry.resolve_for_project(project_dir, allow_legacy_fallback=True)
        return resolved_pack, manifest.domain
    if pack is not None:
        if not project_dir.is_dir():
            raise FileNotFoundError(f"未找到项目目录：{project_dir}")
        return pack, pack.domain_id
    raise ValueError("必须提供 registry 或 pack 以解析 eIDS 目标项目。")


def run_eids_check_cli(
    argv: list[str],
    *,
    registry: DomainRegistry | None = None,
    pack: DomainPack | None = None,
) -> int:
    """Execute ``eids-check`` CLI command with optional ``--json`` and ``--no-write``."""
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
        target_pack, domain_id = _resolve_pack_and_domain(project_dir, registry=registry, pack=pack)
    except (
        ProjectPathError,
        ReadonlyLegacyPathError,
        ProjectIdentityError,
        UnknownDomainError,
        FileNotFoundError,
    ) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2 if isinstance(exc, (UnknownDomainError, ProjectIdentityError)) else 1

    ensure_parser_warmed(announce=not args.as_json)
    res = target_pack.build_eids(project_dir, write_json=write_json)
    payload = {
        "schema": "v15_eids_check_v1",
        "domain": domain_id,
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


def run_export_eids_db_cli(
    argv: list[str],
    *,
    registry: DomainRegistry | None = None,
    pack: DomainPack | None = None,
) -> int:
    """Execute ``export-eids-db`` CLI command.

    Returns non-zero exit code when eIDS check reports any ERROR (``res.error_count > 0``)
    unless ``--allow-errors`` is explicitly passed.
    """
    parser = argparse.ArgumentParser(
        prog="v15 export-eids-db",
        description="单向原子导出轻量 eIDS 通用 12 表 + 3 视图 SQLite 数据库。",
    )
    parser.add_argument("project", metavar="项目名或目录")
    parser.add_argument(
        "--out",
        dest="out_path",
        type=Path,
        default=None,
        metavar="输出.sqlite",
        help="可选输出路径（默认 <项目>/eids_export.sqlite）",
    )
    parser.add_argument(
        "--allow-errors",
        dest="allow_errors",
        action="store_true",
        help="显式允许在 eIDS 存在 ERROR 体检问题时仍导出 SQLite 并返回 0",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="输出结构化 JSON 结果")
    args = parser.parse_args(argv)

    try:
        project_dir = resolve_project_path(args.project, must_be_writable=(args.out_path is None))
        target_db = (args.out_path if args.out_path is not None else (project_dir / "eids_export.sqlite")).resolve()
        assert_writable_project_dir(target_db.parent)
        target_pack, domain_id = _resolve_pack_and_domain(project_dir, registry=registry, pack=pack)
    except (
        ProjectPathError,
        ReadonlyLegacyPathError,
        ProjectIdentityError,
        UnknownDomainError,
        FileNotFoundError,
    ) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2 if isinstance(exc, (UnknownDomainError, ProjectIdentityError)) else 1

    ensure_parser_warmed(announce=not args.as_json)
    write_project_json = not is_readonly_legacy_path(project_dir) and args.out_path is None
    res = target_pack.build_eids(project_dir, write_json=write_project_json)
    if res.status == "ERROR":
        if args.as_json:
            _print_json({"schema": "v15_eids_export_v1", "status": "ERROR", "summary": res.summary})
        else:
            print(f"错误：{res.summary}", file=sys.stderr)
        return 1

    if res.error_count > 0 and not args.allow_errors:
        payload_fail = {
            "schema": "v15_eids_export_v1",
            "status": "FAIL",
            "domain": domain_id,
            "project_dir": str(project_dir),
            "eids_status": res.status,
            "error_count": res.error_count,
            "warn_count": res.warn_count,
            "summary": res.summary,
            "hint": "存在 eIDS ERROR，默认阻断导出（如需强制导出请显式传 --allow-errors）。",
            "check": (res.details or {}).get("check", {}),
        }
        if args.as_json:
            _print_json(payload_fail)
        else:
            print(
                f"错误：eIDS 体检存在 {res.error_count} 项 ERROR，已阻断导出（如需强制导出请传 --allow-errors）：{res.summary}",
                file=sys.stderr,
            )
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
        "domain": domain_id,
        "project_dir": str(project_dir),
        "eids_status": res.status,
        "error_count": res.error_count,
        "warn_count": res.warn_count,
        "allow_errors": bool(args.allow_errors),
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


__all__ = ["run_eids_check_cli", "run_export_eids_db_cli"]
