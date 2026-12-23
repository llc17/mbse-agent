"""V14 G12 Review-Phase Auto SysML Build, Export Guardrails & Bidirectional Revision Protection.

Implements:
1. ``auto_build_sysml_from_draft``: Automatically builds ``model.sysml``, ``spec_audit.json``,
   ``derived_design.json``, 4 offline views, and ``.v14_design_baseline/`` after ``design`` or
   successful ``correct-design``.
2. ``compute_studio_modifications``: Diffs current ``model.sysml`` against the design baseline
   to build the exact Chinese "工作台修改清单" (param: old_value -> new_value + structural diff).
3. ``export_design_from_sysml``: Exports a contract-compliant design JSON from current
   ``model.sysml`` + ``spec_audit.json`` (with G5 equivalent-group connection rebuild and
   "以 model.sysml 为准" tagging without overwriting combined text).
4. ``run_v14_review_guardrails``: Re-runs all 4 review guardrails (contract check, clarification
   block, friction coefficient check, geometric wall-block warning + stiffness warning) on the
   design exported from ``model.sysml``.
5. ``collect_user_locked_values`` & ``check_locked_values_preserved``: Compares AI revision
   output against every active ``@Locked`` / user-locked value and intercepts immediately if AI
   alters any user-locked value (leaving ``model.sysml`` untouched).
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .design_contract import assess_design, summarize_passed_checks
from .design_review import (
    contact_stiffness_warning_lines,
    friction_coefficient_highlight,
    geometric_wall_block_warning,
)
from .design_runtime import strict_json
from .v13_project_cli import cli_cmd, resolve_preview_id, resolve_record_dir

BASELINE_DIR_NAME = ".v14_design_baseline"
GUARDRAILS_FILE_NAME = "review_guardrails.json"
_EMPTY_CLARIFICATION_TOKENS = frozenset({
    "",
    "无",
    "暂无",
    "无待澄清",
    "无澄清事项",
    "无需澄清",
    "none",
    "n/a",
})


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False, suffix=".tmp") as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def entries_to_orig_fields(entries: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Convert ``bound_request`` Chinese ``entries`` rows into ``builder.py``'s ``原字段口径`` format."""
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        if "sheet" in item and "row" in item and "state" in item:
            out.append(dict(item))
            continue
        sheet = item.get("填写页") or item.get("sheet")
        row_no = item.get("行") if item.get("行") is not None else item.get("row")
        state = item.get("G 用户状态") or item.get("state")
        field_name = item.get("B 字段") or item.get("字段名") or item.get("字段") or item.get("field")
        raw_val = item.get("D 用户原值") if "D 用户原值" in item else (item.get("D 原值") if "D 原值" in item else item.get("value"))
        raw_unit = item.get("模板单位或口径") if "模板单位或口径" in item else (item.get("单位") if "单位" in item else item.get("unit"))
        out.append({
            "sheet": str(sheet or ""),
            "row": int(row_no) if row_no is not None else 0,
            "field": str(field_name or ""),
            "state": state,
            "value": raw_val,
            "unit": raw_unit,
            "basis": item.get("I 本次依据") if "I 本次依据" in item else item.get("basis"),
            "purpose": item.get("J 用途") if "J 用途" in item else item.get("purpose"),
        })
    return out


def load_project_entries(project_dir: Path | str) -> list[dict[str, Any]]:
    """Best-effort read of the latest spec ``entries`` from ``读表记录`` or ``规格填写.xlsx``."""
    pdir = Path(project_dir)
    # 1. Latest preview request's embedded 规格填写.xlsx (preserves exact G column defaults)
    try:
        record = resolve_record_dir(pdir, None)
        preview, _ = resolve_preview_id(record, None)
        req_file = preview / "待发请求.json"
        if req_file.is_file():
            req_obj = json.loads(req_file.read_bytes())
            user_content = json.loads(req_obj["messages"][1]["content"])
            entries = user_content.get("规格填写.xlsx")
            if isinstance(entries, list) and entries:
                return entries
    except Exception:
        pass

    # 2. Fallback: read directly from 规格填写.xlsx using V2 template
    form_path = pdir / "规格填写.xlsx"
    if form_path.is_file():
        try:
            from .design_contract import FIELD_KEYS
            from .spec_reader import read_spec
            from .v14_project_base import TEMPLATE

            fields = read_spec(form_path, TEMPLATE, with_rows=True)
            return [{label: f[key] for key, label in FIELD_KEYS.items() if key in f} for f in fields]
        except Exception:
            pass
    return []


def find_latest_design_draft(project_dir: Path | str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, Path | None]:
    """Locate the latest saved ``设计草案.json`` and its ``读回结果.json`` under ``读表记录``."""
    pdir = Path(project_dir)
    # 1. Check latest preview's 核查-* dirs
    try:
        record = resolve_record_dir(pdir, None)
        preview, _ = resolve_preview_id(record, None)
        chk_dirs = sorted(
            (p for p in preview.glob("核查-*") if p.is_dir() and (p / "设计草案.json").is_file()),
            key=lambda p: (p.stat().st_mtime, p.name),
        )
        if chk_dirs:
            latest = chk_dirs[-1]
            cand = strict_json((latest / "设计草案.json").read_bytes())
            rep_path = latest / "读回结果.json"
            rep = strict_json(rep_path.read_bytes()) if rep_path.is_file() else None
            if isinstance(cand, dict):
                return cand, (rep if isinstance(rep, dict) else None), latest
    except Exception:
        pass

    # 2. Fallback: .v14_design_baseline/design_draft.json
    base_draft = pdir / BASELINE_DIR_NAME / "design_draft.json"
    if base_draft.is_file():
        try:
            cand = strict_json(base_draft.read_bytes())
            if isinstance(cand, dict):
                return cand, None, base_draft.parent
        except Exception:
            pass

    # 3. Fallback: derived_design.json or 确认设计.json
    for fname in ("derived_design.json", "确认设计.json"):
        fp = pdir / fname
        if fp.is_file():
            try:
                raw = strict_json(fp.read_bytes())
                if isinstance(raw, dict):
                    if isinstance(raw.get("设计版本"), dict) and isinstance(raw["设计版本"].get("整车候选"), dict):
                        return raw["设计版本"]["整车候选"], None, fp.parent
                    if isinstance(raw.get("整车候选"), dict):
                        return raw["整车候选"], None, fp.parent
                    return raw, None, fp.parent
            except Exception:
                pass
    return None, None, None


def _read_current_unlocked_keys(project_dir: Path) -> tuple[set[str], list[dict[str, Any]]]:
    """Identify attribute paths previously unlocked by the user in studio/patch."""
    audit_path = project_dir / "spec_audit.json"
    unlocked: set[str] = set()
    unlock_history: list[dict[str, Any]] = []
    if not audit_path.is_file():
        return unlocked, unlock_history
    try:
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return unlocked, unlock_history
    if not isinstance(audit, dict):
        return unlocked, unlock_history
    uh = audit.get("unlock_history")
    if isinstance(uh, list):
        for item in uh:
            if isinstance(item, dict):
                unlock_history.append(dict(item))
                path = item.get("path") or item.get("attr_path")
                if isinstance(path, str) and path.strip():
                    unlocked.add(path.strip())
    return unlocked, unlock_history


def _strip_locked_annotations(sysml_text: str, unlocked_paths: set[str]) -> str:
    """Remove ``@Locked`` for attributes explicitly unlocked earlier by the user."""
    if not unlocked_paths:
        return sysml_text
    from v14_sysml.patcher import PatchEdit, apply_patch_batch
    from v14_sysml.extractor import extract_ir
    from v14_sysml.parser import parse_sysml

    try:
        ir = extract_ir(parse_sysml(sysml_text))
    except Exception:
        return sysml_text

    current_vals = _ir_attr_value_map(ir)
    edits: list[PatchEdit] = []
    for path in sorted(unlocked_paths):
        if path in current_vals:
            edits.append(PatchEdit.attribute(path, current_vals[path]))
    if not edits:
        return sysml_text
    pr = apply_patch_batch(
        sysml_text,
        edits,
        unlock_confirmed=True,
        allow_planar_symmetry_break=True,
    )
    if pr.status == "ok" and pr.sysml_text is not None:
        return pr.sysml_text
    return sysml_text


def auto_build_sysml_from_draft(
    project_dir: Path | str,
    candidate: dict[str, Any],
    entries: list[dict[str, Any]] | None = None,
    *,
    render_views: bool = True,
    preserve_unlocked_from_current: bool = False,
    package_name: str | None = None,
) -> dict[str, Any]:
    """Deterministically build ``model.sysml`` + ``spec_audit.json`` + 4 views from an AI design draft.

    Also writes ``derived_design.json`` and saves an immutable review baseline snapshot under
    ``.v14_design_baseline/`` so subsequent ``studio``/``patch`` edits can be diffed precisely for
    ``correct-design``'s "工作台修改清单".
    """
    from v14_sysml.builder import build_from_design
    from v14_sysml.extractor import extract_ir
    from v14_sysml.parser import parse_sysml
    from v14_sysml.sync_engine import ir_to_derived_design

    pdir = Path(project_dir)
    pdir.mkdir(parents=True, exist_ok=True)
    eff_entries = entries if entries is not None else load_project_entries(pdir)
    prev_unlocked: set[str] = set()
    prev_unlock_history: list[dict[str, Any]] = []
    if preserve_unlocked_from_current:
        prev_unlocked, prev_unlock_history = _read_current_unlocked_keys(pdir)

    version_wrapper: dict[str, Any] = {
        "项目": pdir.name,
        "原字段口径": entries_to_orig_fields(eff_entries),
        "整车候选": candidate,
    }
    manifest_data = None
    if (pdir / "manifest.json").is_file():
        try:
            manifest_data = json.loads((pdir / "manifest.json").read_text(encoding="utf-8-sig"))
        except Exception:
            manifest_data = None

    res = build_from_design(version_wrapper, manifest_data, package_name=package_name)
    if res.status != "ok" or res.ir is None or res.sysml_text is None:
        return {
            "status": res.status,
            "built": False,
            "confirmation_reasons": list(res.confirmation_reasons or []),
            "validation_errors": [str(e) for e in (res.validation.errors if res.validation else [])],
        }

    sysml_text = res.sysml_text
    audit_obj = res.audit
    audit_dict = audit_obj.to_dict() if audit_obj is not None else {}

    if preserve_unlocked_from_current and prev_unlocked:
        sysml_text = _strip_locked_annotations(sysml_text, prev_unlocked)
        if isinstance(audit_dict.get("locked_keys"), dict):
            for path in prev_unlocked:
                audit_dict["locked_keys"].pop(path, None)
        if prev_unlock_history:
            audit_dict["unlock_history"] = prev_unlock_history
        from v14_sysml.ir import SpecAudit

        audit_obj = SpecAudit.from_dict(audit_dict)
        ir_final = extract_ir(parse_sysml(sysml_text))
    else:
        ir_final = res.ir

    layout_report = None
    if render_views:
        import v14_diagram

        layout_report = v14_diagram.render_diagram_artifacts(
            ir_final,
            sysml_text,
            pdir,
            audit=audit_obj,
            write_model_files=True,
        )
    else:
        _atomic_write_text(pdir / "model.sysml", sysml_text)
        if audit_dict:
            _atomic_write_text(pdir / "spec_audit.json", _json_dumps(audit_dict))

    derived = ir_to_derived_design(ir_final, audit=audit_obj, base_design=candidate)
    _atomic_write_text(pdir / "derived_design.json", _json_dumps(derived))

    # Persist review-phase baseline snapshot for computing "工作台修改清单"
    base_dir = pdir / BASELINE_DIR_NAME
    base_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(base_dir / "model.sysml", sysml_text)
    if audit_dict:
        _atomic_write_text(base_dir / "spec_audit.json", _json_dumps(audit_dict))
    _atomic_write_text(base_dir / "design_draft.json", _json_dumps(candidate))
    _atomic_write_text(
        base_dir / "baseline_meta.json",
        _json_dumps({
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "sysml_sha256": _sha256_bytes(sysml_text.encode("utf-8")),
            "package_name": ir_final.package_name,
            "backend_hint": ir_final.backend_hint,
        }),
    )

    return {
        "status": "ok",
        "built": True,
        "project_dir": str(pdir),
        "package_name": ir_final.package_name,
        "backend_hint": ir_final.backend_hint,
        "sysml_sha256": _sha256_bytes(sysml_text.encode("utf-8")),
        "rendered": bool(render_views),
        "all_views_passed": bool(layout_report.get("all_views_passed")) if isinstance(layout_report, dict) else None,
        "layout_report": layout_report,
    }


def _baseline_sysml_path(project_dir: Path) -> Path | None:
    for cand in (
        project_dir / BASELINE_DIR_NAME / "model.sysml",
        project_dir / ".v14_confirmed" / "model.sysml",
        project_dir / "versions" / "v1" / "model.sysml",
    ):
        if cand.is_file():
            return cand
    return None


def compute_studio_modifications(project_dir: Path | str) -> dict[str, Any]:
    """Compare current ``model.sysml`` vs review/design baseline and format "工作台修改清单"."""
    from v14_sysml.extractor import extract_ir
    from v14_sysml.parser import parse_sysml
    from v14_sysml.patcher import compute_deviations_from_v1
    from v14_sysml.sync_engine import attr_path_to_spec_fields, detect_structural_changes

    pdir = Path(project_dir)
    cur_sysml_path = pdir / "model.sysml"
    if not cur_sysml_path.is_file():
        return {
            "has_baseline": False,
            "has_changes": False,
            "modified_attr_paths": [],
            "scalar_changes": [],
            "structural_diff": {},
            "summary_text": "",
        }

    cur_ir = extract_ir(parse_sysml(cur_sysml_path.read_bytes().decode("utf-8-sig")))
    cur_audit = None
    if (pdir / "spec_audit.json").is_file():
        try:
            cur_audit = json.loads((pdir / "spec_audit.json").read_text(encoding="utf-8"))
        except Exception:
            cur_audit = None

    base_path = _baseline_sysml_path(pdir)
    if base_path is None:
        return {
            "has_baseline": False,
            "has_changes": False,
            "modified_attr_paths": [],
            "scalar_changes": [],
            "structural_diff": {},
            "summary_text": "",
        }

    base_ir = extract_ir(parse_sysml(base_path.read_bytes().decode("utf-8-sig")))
    deviations = compute_deviations_from_v1(cur_ir, base_ir)
    struct_diff = detect_structural_changes(cur_ir, baseline_ir=base_ir, audit=cur_audit)

    scalar_changes: list[dict[str, Any]] = []
    modified_attr_paths: list[str] = []
    for item in deviations:
        path = str(item.get("path") or "")
        if not path:
            continue
        modified_attr_paths.append(path)
        fields = sorted(attr_path_to_spec_fields(path, cur_ir))
        scalar_changes.append({
            "path": path,
            "old_value": item.get("v1_value"),
            "new_value": item.get("current_value"),
            "spec_fields": fields,
        })

    struct_reasons = [str(r) for r in (struct_diff.get("reasons") or []) if r]
    has_changes = bool(scalar_changes or struct_diff.get("structure_changed") or struct_diff.get("backend_changed"))

    lines: list[str] = []
    if has_changes:
        lines.append("【工作台修改清单（以当前 model.sysml 为准）】")
        lines.append("以下参数或拓扑已在工作台 / model.sysml 中由用户修改，请严格以当前 model.sysml 的新值为唯一物理正本，禁止改回旧值：")
        for sc in scalar_changes:
            field_hint = f"（对应规格字段：{' / '.join(sc['spec_fields'])}）" if sc["spec_fields"] else ""
            lines.append(f"- {sc['path']}{field_hint}：{sc['old_value']} -> {sc['new_value']}")
        for reason in struct_reasons:
            lines.append(f"- [结构变更] {reason}")

    return {
        "has_baseline": True,
        "baseline_path": str(base_path),
        "has_changes": has_changes,
        "modified_attr_paths": modified_attr_paths,
        "scalar_changes": scalar_changes,
        "structural_diff": struct_diff,
        "summary_text": "\n".join(lines),
    }


def export_design_from_sysml(
    project_dir: Path | str,
    *,
    base_design: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Export contract-ready design JSON from current ``model.sysml`` + ``spec_audit.json`` (G5)."""
    from v14_sysml.extractor import extract_ir
    from v14_sysml.ir import SpecAudit
    from v14_sysml.parser import parse_sysml
    from v14_sysml.sync_engine import ir_to_derived_design

    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少唯一物理正本：{sysml_path}")

    ir = extract_ir(parse_sysml(sysml_path.read_bytes().decode("utf-8-sig")))
    audit_obj = None
    audit_path = pdir / "spec_audit.json"
    if audit_path.is_file():
        audit_obj = SpecAudit.from_dict(json.loads(audit_path.read_text(encoding="utf-8")))

    eff_base = base_design
    if eff_base is None:
        base_draft_p = pdir / BASELINE_DIR_NAME / "design_draft.json"
        if base_draft_p.is_file():
            try:
                eff_base = strict_json(base_draft_p.read_bytes())
            except Exception:
                eff_base = None
    if eff_base is None:
        eff_base, _, _ = find_latest_design_draft(pdir)

    mods = compute_studio_modifications(pdir)
    derived = ir_to_derived_design(
        ir,
        audit=audit_obj,
        base_design=eff_base,
        modified_attr_paths=mods.get("modified_attr_paths") or None,
    )
    return derived, mods


def _concrete_clarifications(raw_items: Any) -> list[str]:
    if not isinstance(raw_items, list):
        return []
    out: list[str] = []
    for item in raw_items:
        text = str(item).strip() if item is not None else ""
        if text and text.lower() not in _EMPTY_CLARIFICATION_TOKENS:
            out.append(text)
    return out


def run_v14_review_guardrails(
    project_dir: Path | str,
    *,
    entries: list[dict[str, Any]] | None = None,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Re-run all 4 review guardrails on the design exported from ``model.sysml`` (G12).

    Guardrails:
    1. Design contract check (``assess_design``, V14 strict wheel fields + connections);
    2. Clarification blocking check (``需澄清事项`` & ``spec_audit.narrative.clarifications``);
    3. Friction coefficient check (``friction_coefficient_highlight``, studio-aware);
    4. Geometric wall-block warning (``geometric_wall_block_warning``) + contact stiffness warnings.
    """
    pdir = Path(project_dir)
    eff_entries = entries if entries is not None else load_project_entries(pdir)
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"

    if sysml_path.is_file():
        design_source = "model.sysml"
        sysml_sha = _sha256_bytes(sysml_path.read_bytes())
        candidate, mods = export_design_from_sysml(pdir)
        audit_dict = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path.is_file() else {}
    else:
        design_source = "latest_draft"
        sysml_sha = None
        cand_found, _, _ = find_latest_design_draft(pdir)
        if cand_found is None:
            return {
                "status": "FAIL",
                "design_source": "missing",
                "blocked_for_confirm": True,
                "issues": ["未找到 model.sysml 或设计草案，请先运行 design / build-sysml。"],
            }
        candidate = cand_found
        mods = {"has_baseline": False, "has_changes": False, "scalar_changes": [], "modified_attr_paths": [], "summary_text": ""}
        audit_dict = {}

    # 1. Design contract check
    require_v14_wheel = bool(eff_entries) or isinstance((candidate.get("入模数值参数") or {}).get("轮组"), list)
    assess_res = assess_design(
        candidate,
        eff_entries,
        strict_connections=True,
        require_v14_wheel_fields=require_v14_wheel,
    )
    contract_issues = list(assess_res.get("缺项") or []) if isinstance(assess_res, dict) else list(assess_res or [])
    passed_checks = summarize_passed_checks(candidate, eff_entries, contract_issues)

    # 2. Clarification blocking check
    clarifications = _concrete_clarifications(candidate.get("需澄清事项"))
    audit_clars = _concrete_clarifications(((audit_dict.get("narrative") or {}).get("clarifications")) if isinstance(audit_dict, dict) else [])
    for item in audit_clars:
        if item not in clarifications:
            clarifications.append(item)

    # 3. Friction coefficient check
    version_wrapper = {
        "项目": pdir.name,
        "原字段口径": entries_to_orig_fields(eff_entries),
        "整车候选": candidate,
    }
    mu_rows = friction_coefficient_highlight(candidate, version=version_wrapper)
    mu_conflict = any("冲突" in str(k) or "冲突" in str(v) for k, v in mu_rows)

    # 4. Geometric wall-block warning + contact stiffness warning
    wall_warn = geometric_wall_block_warning(
        candidate.get("入模数值参数") if isinstance(candidate, dict) else None
    )
    stiff_warns = contact_stiffness_warning_lines(version_wrapper)

    blocked_for_confirm = bool(contract_issues or clarifications)
    guardrails_report = {
        "schema": "v14_review_guardrails_v1",
        "status": "BLOCKED" if blocked_for_confirm else "PASS",
        "blocked_for_confirm": blocked_for_confirm,
        "checked_utc": datetime.now(timezone.utc).isoformat(),
        "project": pdir.name,
        "design_source": design_source,
        "sysml_sha256": sysml_sha,
        "contract_check": {
            "status": "FAIL" if contract_issues else "PASS",
            "issues": contract_issues,
            "passed_checks": passed_checks,
        },
        "clarification_check": {
            "status": "BLOCKED" if clarifications else "PASS",
            "items": clarifications,
        },
        "friction_check": {
            "status": "WARN" if mu_conflict else "PASS",
            "conflict": mu_conflict,
            "rows": [{"label": str(k), "detail": str(v)} for k, v in mu_rows],
        },
        "geometry_wall_block": {
            "status": "WARN" if wall_warn else "PASS",
            "warning": wall_warn,
        },
        "contact_stiffness_warnings": stiff_warns,
        "studio_modifications": {
            "has_changes": bool(mods.get("has_changes")),
            "scalar_changes": mods.get("scalar_changes") or [],
            "structural_diff": mods.get("structural_diff") or {},
            "summary_text": mods.get("summary_text") or "",
        },
    }

    if write_outputs:
        if sysml_path.is_file():
            _atomic_write_text(pdir / "derived_design.json", _json_dumps(candidate))
        _atomic_write_text(pdir / GUARDRAILS_FILE_NAME, _json_dumps(guardrails_report))

    return guardrails_report


def format_review_guardrails_text(report: dict[str, Any], *, project_name: str | None = None) -> str:
    """Render a concise Chinese terminal report for V14 SysML-exported review guardrails."""
    lines: list[str] = []
    pname = project_name or str(report.get("project") or "")
    lines.append(f"=== V14 审阅护栏检查（基于 {report.get('design_source', 'model.sysml')} 导出设计）：{pname} ===")

    cc = report.get("contract_check") or {}
    c_issues = cc.get("issues") or []
    lines.append(f"  [1. 设计合同检查] {cc.get('status', 'UNKNOWN')}（问题 {len(c_issues)} 条）")
    for item in c_issues[:10]:
        lines.append(f"      - {item}")

    cl = report.get("clarification_check") or {}
    cl_items = cl.get("items") or []
    lines.append(f"  [2. 待澄清阻断] {cl.get('status', 'UNKNOWN')}（待澄清 {len(cl_items)} 条）")
    for item in cl_items[:10]:
        lines.append(f"      - {item}")

    fc = report.get("friction_check") or {}
    lines.append(f"  [3. 摩擦系数核对] {fc.get('status', 'UNKNOWN')}")
    for row in (fc.get("rows") or [])[:6]:
        lines.append(f"      - {row.get('label')}：{row.get('detail')}")

    gw = report.get("geometry_wall_block") or {}
    lines.append(f"  [4. 几何必撞提醒] {gw.get('status', 'PASS')}")
    if gw.get("warning"):
        lines.append(f"      - {gw['warning']}")

    for idx, sw in enumerate(report.get("contact_stiffness_warnings") or [], 1):
        lines.append(f"  [接触参数提醒 {idx}] {sw}")

    mods = report.get("studio_modifications") or {}
    if mods.get("has_changes") and mods.get("summary_text"):
        lines.append("")
        lines.append(mods["summary_text"])

    cmd = cli_cmd()
    if pname:
        lines.append(f'\n便捷打开工作台：{cmd} studio "{pname}"（或加 --studio 直接拉起）')
        if report.get("blocked_for_confirm"):
            lines.append(f'当前存在阻断项，建议先在工作台改数或运行 {cmd} correct-design "{pname}" --issue "按缺项修正"')
        else:
            lines.append(f'全部阻断护栏通过，可运行 {cmd} confirm "{pname}" 锁定 versions/v1')
    return "\n".join(lines)


def _ir_attr_value_map(ir: Any) -> dict[str, Any]:
    """Flatten every scalar attribute of ``VehicleModelIR`` to ``{path: value}``."""
    vals: dict[str, Any] = {
        "chassis.bodyMass": ir.chassis.body_mass,
        "chassis.pitchInertia": ir.chassis.pitch_inertia,
        "chassis.initialBodyX": ir.chassis.initial_body_x,
        "chassis.initialBodyZ": ir.chassis.initial_body_z,
        "chassis.initialPitch": ir.chassis.initial_pitch,
    }
    if ir.chassis.speed_target is not None:
        vals["chassis.speedTarget"] = ir.chassis.speed_target
    if ir.chassis.speed_scale is not None:
        vals["chassis.speedScale"] = ir.chassis.speed_scale

    for w in ir.wheels:
        vals[f"{w.id}.dx"] = w.dx
        vals[f"{w.id}.dz"] = w.dz
        vals[f"{w.id}.radius"] = w.radius
        vals[f"{w.id}.wheelMass"] = w.wheel_mass
        vals[f"{w.id}.wheelInertia"] = w.wheel_inertia
        vals[f"{w.id}.driven"] = w.driven
        vals[f"{w.id}.torqueLimit"] = w.torque_limit
        vals[f"{w.id}.frictionMu"] = w.friction_mu
        vals[f"{w.id}.contactK"] = w.contact_k
        vals[f"{w.id}.contactC"] = w.contact_c
        vals[f"{w.id}.slipScale"] = w.slip_scale

    for m in ir.mechanisms:
        vals[f"{m.id}.dx"] = m.dx
        vals[f"{m.id}.dz"] = m.dz
        if m.kind == "SwingArm":
            for k, v in (
                ("armDx", m.arm_dx),
                ("armDz", m.arm_dz),
                ("armMass", m.arm_mass),
                ("armInertia", m.arm_inertia),
                ("phiMinDeg", m.phi_min_deg),
                ("phiMaxDeg", m.phi_max_deg),
                ("phiInitDeg", m.phi_init_deg),
                ("maxTorque", m.max_torque),
                ("maxOmega", m.max_omega),
            ):
                if v is not None:
                    vals[f"{m.id}.{k}"] = v
        else:
            for k, v in (
                ("axisX", m.axis_x),
                ("axisZ", m.axis_z),
                ("sliderMass", m.slider_mass),
                ("sliderInertia", m.slider_inertia),
                ("sMin", m.s_min),
                ("sMax", m.s_max),
                ("sInit", m.s_init),
                ("maxForce", m.max_force),
                ("maxSpeed", m.max_speed),
            ):
                if v is not None:
                    vals[f"{m.id}.{k}"] = v

    for k, v in (
        ("stepRise", ir.terrain.step_rise),
        ("stepRun", ir.terrain.step_run),
        ("stepCount", ir.terrain.step_count),
        ("stepDrop", ir.terrain.step_drop),
        ("firstRiserX", ir.terrain.first_riser_x),
        ("firstDropX", ir.terrain.first_drop_x),
        ("landingRun", ir.terrain.landing_run),
        ("downEntryX", getattr(ir.terrain, "down_entry_x", None)),
        ("lastRise19", getattr(ir.terrain, "last_rise_19", None)),
        ("lastRise20", getattr(ir.terrain, "last_rise_20", None)),
        ("gap19", getattr(ir.terrain, "gap_19", None)),
        ("gap20", getattr(ir.terrain, "gap_20", None)),
    ):
        if v is not None:
            vals[f"environment.{k}"] = v

    vals.update({
        "solver.stopTime": ir.solver.stop_time,
        "solver.outputInterval": ir.solver.output_interval,
        "solver.maxStep": ir.solver.max_step,
        "solver.tolerance": ir.solver.tolerance,
    })
    return vals


def collect_user_locked_values(
    project_dir: Path | str,
    entries: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect active user-locked scalar parameters from current ``model.sysml`` (respecting studio unlocks)."""
    from v14_sysml.extractor import extract_ir
    from v14_sysml.parser import parse_sysml

    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    if not sysml_path.is_file():
        return []

    ir = extract_ir(parse_sysml(sysml_path.read_bytes().decode("utf-8-sig")))
    val_map = _ir_attr_value_map(ir)
    locked_items: list[dict[str, Any]] = []

    def _add(part_kind: str, part_id: str, attr: str, *, role: str | None = None, dx: float | None = None) -> None:
        path = f"{part_id}.{attr}"
        if path not in val_map:
            return
        locked_items.append({
            "path": path,
            "part_kind": part_kind,
            "part_id": part_id,
            "attr": attr,
            "expected": val_map[path],
            "role": role,
            "dx": dx,
        })

    for attr, src in ir.chassis.locked_attrs.items():
        if src == "user":
            _add("chassis", "chassis", attr)
    for w in ir.wheels:
        for attr, src in w.locked_attrs.items():
            if src == "user":
                _add("wheel", w.id, attr, role=w.role, dx=w.dx)
    for m in ir.mechanisms:
        for attr, src in m.locked_attrs.items():
            if src == "user":
                _add("mechanism", m.id, attr)
    for attr, src in ir.terrain.locked_attrs.items():
        if src == "user":
            _add("environment", "environment", attr)
    for attr, src in ir.solver.locked_attrs.items():
        if src == "user":
            _add("solver", "solver", attr)

    return locked_items


def _lookup_candidate_attr_value(
    candidate: dict[str, Any],
    item: dict[str, Any],
) -> tuple[bool, Any]:
    """Lookup the numeric/bool value corresponding to a locked ``model.sysml`` attribute inside AI's candidate."""
    params = candidate.get("入模数值参数")
    if not isinstance(params, dict):
        return False, None

    part_kind = item["part_kind"]
    part_id = item["part_id"]
    attr = item["attr"]

    if part_kind == "chassis":
        if attr in params:
            return True, params[attr]
        if attr == "pitchInertia" and "lockedPitchInertia" in params:
            return True, params["lockedPitchInertia"]
        return False, None

    if part_kind == "environment":
        terrain = params.get("地形") if isinstance(params.get("地形"), dict) else {}
        if attr in terrain:
            return True, terrain[attr]
        if attr in params:
            return True, params[attr]
        if attr == "landingRun":
            for alias in ("topLanding", "landingRun"):
                if alias in terrain:
                    return True, terrain[alias]
                if alias in params:
                    return True, params[alias]
        return False, None

    if part_kind == "solver":
        aliases = {
            "stopTime": ("stopTime", "stop_time_s"),
            "outputInterval": ("outputInterval", "output_interval_s"),
            "maxStep": ("maxStep", "max_step_s"),
            "tolerance": ("tolerance",),
        }.get(attr, (attr,))
        for alias in aliases:
            if alias in params:
                return True, params[alias]
        return False, None

    if part_kind == "wheel":
        wheels = params.get("轮组")
        if isinstance(wheels, list):
            matched = None
            for w in wheels:
                if isinstance(w, dict) and str(w.get("id") or "") == part_id:
                    matched = w
                    break
            if matched is None:
                return False, None
            if attr in matched:
                return True, matched[attr]
            return False, None
        # V13Planar flat parameter mapping
        is_aux = item.get("role") == "auxiliary"
        dx_val = float(item.get("dx") or 0.0)
        flat_map = {
            "frictionMu": "frictionMu",
            "contactK": "contactK",
            "contactC": "contactC",
            "slipScale": "slipScale",
            "radius": "radiusNose" if is_aux else "radiusMain",
            "torqueLimit": "torqueLimitNose" if is_aux else "torqueLimitMain",
            "wheelInertia": "wheelInertiaNose" if is_aux else ("wheelInertiaFront" if dx_val >= 0 else "wheelInertiaRear"),
            "dx": "axleXNose" if is_aux else ("axleXFront" if dx_val >= 0 else "axleXRear"),
            "dz": "axleZNose" if is_aux else ("axleZFront" if dx_val >= 0 else "axleZRear"),
        }
        fk = flat_map.get(attr)
        if fk and fk in params:
            return True, params[fk]
        if attr == "wheelInertia" and not is_aux and "wheelInertiaMain" in params:
            return True, params["wheelInertiaMain"]
        return False, None

    if part_kind == "mechanism":
        mechs = params.get("机构")
        if isinstance(mechs, list):
            for m in mechs:
                if isinstance(m, dict) and str(m.get("id") or "") == part_id:
                    if attr in m:
                        return True, m[attr]
                    return False, None
        return False, None

    return False, None


def _values_match(expected: Any, actual: Any) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(expected) is bool(actual)
    try:
        ev = float(expected)
        av = float(actual)
        if not (math.isfinite(ev) and math.isfinite(av)):
            return False
        return math.isclose(ev, av, rel_tol=1e-4, abs_tol=1e-6)
    except (TypeError, ValueError):
        return expected == actual


def check_locked_values_preserved(
    new_candidate: dict[str, Any],
    locked_values: list[dict[str, Any]],
) -> list[str]:
    """Compare AI's revised candidate against every active user-locked value; return violations (G12)."""
    if not locked_values or not isinstance(new_candidate, dict):
        return []
    violations: list[str] = []
    for item in locked_values:
        path = item["path"]
        expected = item["expected"]
        found, actual = _lookup_candidate_attr_value(new_candidate, item)
        if not found:
            violations.append(
                f"拦截：AI 返回的修订草案缺失用户锁定参数 `{path}`（锁定值={expected}），已拒绝覆盖 model.sysml。"
            )
            continue
        if not _values_match(expected, actual):
            violations.append(
                f"拦截：AI 擅自改动了用户锁定值 `{path}`（锁定值={expected}，AI 返回={actual}），已拒绝覆盖 model.sysml。"
            )
    return violations


def format_diagram_ready_notice(
    project_dir: Path | str,
    *,
    rendered: bool = True,
    all_views_passed: bool | None = True,
    backend_hint: str | None = None,
    package_name: str | None = None,
    port: int = 8765,
) -> str:
    """Format a prominent Chinese banner when SysML + 4-view diagram generation completes."""
    pdir = Path(project_dir)
    pname = pdir.name
    cmd = cli_cmd()
    meta_parts: list[str] = []
    if backend_hint:
        meta_parts.append(f"后端：{backend_hint}")
    if package_name:
        meta_parts.append(f"包名：{package_name}")
    meta_suffix = f"（{' | '.join(meta_parts)}）" if meta_parts else ""

    if not rendered:
        return "\n".join([
            "================ 系统模型已生成（已跳过四视图渲染） ================",
            f"唯一物理正本：{pdir / 'model.sysml'}{meta_suffix}",
            "提示：如需渲染四视图并看图，可在 chat 内输入 build-sysml 或 studio --open，或在命令行运行：",
            f'  {cmd} studio "{pname}" --open',
            "====================================================================",
        ])

    if all_views_passed is False:
        header = "================ 出图已完成（存在几何检查提醒，请先看图核查） ================"
    else:
        header = "================ 出图已完成（四视图几何检查通过） ================"

    return "\n".join([
        header,
        f"唯一物理正本：{pdir / 'model.sysml'}{meta_suffix}",
        "看图方式（任选一种，均为本地离线零费用）：",
        f"  1. chat 内看图：输入 studio 启动工作台并访问 http://127.0.0.1:{port}（也支持 studio --open 自动打开浏览器）",
        f'  2. 独立命令行看图：{cmd} studio "{pname}" --open',
        "  3. 静态离线图纸路径：",
        f"     - preview.html  ：{pdir / 'preview.html'}",
        f"     - diagram.drawio：{pdir / 'diagram.drawio'}",
        f"     - views/*.svg   ：{pdir / 'views'}",
        "==================================================================",
    ])


__all__ = [
    "BASELINE_DIR_NAME",
    "GUARDRAILS_FILE_NAME",
    "auto_build_sysml_from_draft",
    "check_locked_values_preserved",
    "collect_user_locked_values",
    "compute_studio_modifications",
    "entries_to_orig_fields",
    "export_design_from_sysml",
    "find_latest_design_draft",
    "format_diagram_ready_notice",
    "format_review_guardrails_text",
    "load_project_entries",
    "run_v14_review_guardrails",
]
