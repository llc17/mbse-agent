"""External real-component single-unit IDS override importer (JSON + ``.xlsx``).

Invariants (V15-M2-实施方案):
- Supports both JSON and Excel (``data_only=True``) override payloads;
- Never creates a second runtime source of truth: confirmed overrides are written directly
  into canonical ``model.sysml`` with ``@Origin { level = "L1"|"L2"; refId = "..."; }``,
  an immutable audit receipt is saved at ``eids_overrides/receipt_<vN>.json`` (with SHA-256),
  and a new version snapshot ``versions/vN/`` is derived;
- Requires explicit secondary confirmation (``confirm=True``); unconfirmed calls return
  ``CONFIRMATION_REQUIRED`` with a full diff preview and write ZERO bytes;
- Blocks overriding read-only redlines (``vCutoffCellV``), library identifiers, or non-LiPo chemistry;
- Test fixtures explicitly mark ``fixture_kind = "synthetic_fixture"``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from mbse_core.eids.projector import project_generic_ir_to_eids
from mbse_core.runtime.project_store import assert_writable_project_dir

from .catalog import LoadedCatalog, load_catalog
from .interface_rules import evaluate_eids_view_interface_rules
from .spec_io import unescape_excel_string
from .sysml_builder import (
    UNIT_INSTANCE_SCALARS,
    build_and_validate_sysml,
    read_back_canonical_state_from_sysml,
)
from .versions import _ensure_baseline_v1_archived, snapshot_version

OVERRIDES_AUDIT_DIRNAME = "eids_overrides"
ALLOWED_OVERRIDE_ORIGINS = frozenset({"L1", "L2"})
FORBIDDEN_OVERRIDE_FIELDS = frozenset({
    "vCutoffCellV",
    "kitId",
    "batteryId",
    "chemistry",
    "c0W",
    "c1WPerN",
    "c2WPerN15",
    "tMaxRefN",
    "vRefV",
    "iMaxRefA",
    "minTwr",
    "minSocEnd",
})


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_override_file(override_path: Path) -> dict[str, Any]:
    """Parse JSON or Excel real-component override file into normalized structure."""
    p = Path(override_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"找不到单机 IDS 覆写文件：{p}")

    suf = p.suffix.lower()
    if suf == ".json":
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("JSON 覆写文件顶层必须为对象。")
        fixture_kind = str(raw.get("fixture_kind") or "real_component").strip()
        source_url = str(raw.get("source_url") or "").strip()
        default_origin = str(raw.get("origin_level") or "L2").strip()
        default_ref = str(raw.get("origin_ref") or f"ids_import:{p.stem}").strip()
        chemistry = raw.get("chemistry")
        entries: list[dict[str, Any]] = []

        if isinstance(raw.get("overrides"), list):
            for item in raw["overrides"]:
                if isinstance(item, dict):
                    entries.append({
                        "unit_id": str(item.get("unit_id") or "").strip(),
                        "field_key": str(item.get("field_key") or "").strip(),
                        "value": item.get("value"),
                        "origin_level": str(item.get("origin_level") or default_origin).strip(),
                        "origin_ref": str(item.get("origin_ref") or default_ref).strip(),
                    })
        elif isinstance(raw.get("units"), dict):
            for uid, fields in raw["units"].items():
                if not isinstance(fields, dict):
                    continue
                for fk, val in fields.items():
                    if isinstance(val, dict) and "value" in val:
                        entries.append({
                            "unit_id": str(uid).strip(),
                            "field_key": str(fk).strip(),
                            "value": val["value"],
                            "origin_level": str(val.get("origin_level") or default_origin).strip(),
                            "origin_ref": str(val.get("origin_ref") or default_ref).strip(),
                        })
                    else:
                        entries.append({
                            "unit_id": str(uid).strip(),
                            "field_key": str(fk).strip(),
                            "value": val,
                            "origin_level": default_origin,
                            "origin_ref": default_ref,
                        })
        else:
            raise ValueError("JSON 覆写文件须包含 overrides 列表或 units 对象。")

        return {
            "source_file": str(p),
            "source_sha256": _sha256_file(p),
            "fixture_kind": fixture_kind,
            "source_url": source_url,
            "chemistry": chemistry,
            "entries": entries,
        }

    if suf in (".xlsx", ".xlsm"):
        wb = load_workbook(p, data_only=True, read_only=True)
        try:
            ws = wb.active
            entries = []
            fixture_kind = "real_component"
            source_url = ""
            chemistry = None
            for row in ws.iter_rows(min_row=2, values_only=True):
                if not row or len(row) < 3:
                    continue
                uid = str(unescape_excel_string(row[0]) or "").strip()
                fk = str(unescape_excel_string(row[1]) or "").strip()
                val = unescape_excel_string(row[2])
                if not uid or not fk:
                    continue
                if uid.upper() == "META":
                    if fk == "fixture_kind":
                        fixture_kind = str(val or "real_component").strip()
                    elif fk == "source_url":
                        source_url = str(val or "").strip()
                    elif fk == "chemistry":
                        chemistry = str(val or "").strip()
                    continue
                lvl = str(unescape_excel_string(row[3]) if len(row) > 3 and row[3] is not None else "L2").strip()
                ref = str(
                    unescape_excel_string(row[4]) if len(row) > 4 and row[4] is not None else f"ids_xlsx:{p.stem}"
                ).strip()
                entries.append({
                    "unit_id": uid,
                    "field_key": fk,
                    "value": val,
                    "origin_level": lvl,
                    "origin_ref": ref,
                })
        finally:
            wb.close()
        return {
            "source_file": str(p),
            "source_sha256": _sha256_file(p),
            "fixture_kind": fixture_kind,
            "source_url": source_url,
            "chemistry": chemistry,
            "entries": entries,
        }

    raise ValueError(f"不支持的单机 IDS 覆写格式 {suf!r}（仅支持 .json 与 .xlsx）。")


def preview_ids_override(
    project_dir: Path,
    override_path: Path,
    *,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Read-only validation & diff preview of an external single-unit IDS override file."""
    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少规范源模型：{sysml_path}")

    cat = catalog or load_catalog()
    parsed_ov = _parse_override_file(override_path)
    state = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=cat)
    ir = state["ir"]
    umap = ir.unit_map()

    errors: list[str] = []
    diffs: list[dict[str, Any]] = []
    validated_entries: list[dict[str, Any]] = []

    if parsed_ov.get("chemistry") is not None and str(parsed_ov["chemistry"]).strip() != "LiPo":
        errors.append(f"电池化学体系 {parsed_ov['chemistry']!r} 非 LiPo，已拦截。")

    if not parsed_ov["entries"]:
        errors.append("覆写文件中未包含任何单机参数条目。")

    for entry in parsed_ov["entries"]:
        uid = entry["unit_id"]
        fk = entry["field_key"]
        lvl = entry["origin_level"]
        ref = entry["origin_ref"]
        val = entry["value"]

        if fk in FORBIDDEN_OVERRIDE_FIELDS:
            errors.append(f"字段 {uid}.{fk} 属于只读红线或库标定参数，禁止通过真件覆写修改。")
            continue
        if uid not in UNIT_INSTANCE_SCALARS or fk not in UNIT_INSTANCE_SCALARS[uid]:
            errors.append(f"不支持覆写的单机参数路径：{uid}.{fk}")
            continue
        if lvl not in ALLOWED_OVERRIDE_ORIGINS:
            errors.append(f"真件覆写来源等级必须为 L1 或 L2（收到 {uid}.{fk}: {lvl!r}）。")
            continue
        if isinstance(val, bool):
            errors.append(f"参数 {uid}.{fk} 数值非法（禁止布尔值）。")
            continue
        try:
            num_val = int(val) if fk == "cells" else float(val)
        except (TypeError, ValueError):
            errors.append(f"参数 {uid}.{fk} 无法解析为数值：{val!r}")
            continue
        if isinstance(num_val, float) and (not math.isfinite(num_val) or num_val <= 0.0):
            errors.append(f"参数 {uid}.{fk} 必须为正有限数值：{val!r}")
            continue
        if isinstance(num_val, int) and num_val <= 0:
            errors.append(f"参数 {uid}.{fk} 必须为正整数：{val!r}")
            continue

        existing = umap[uid].attrs.get(fk) if uid in umap else None
        old_val = existing.value if existing is not None else None
        old_lvl = existing.origin_level if existing is not None else ""
        diffs.append({
            "path": f"{uid}.{fk}",
            "old_value": old_val,
            "new_value": num_val,
            "old_origin": old_lvl,
            "new_origin": lvl,
            "new_origin_ref": ref,
        })
        validated_entries.append({
            "unit_id": uid,
            "field_key": fk,
            "value": num_val,
            "origin_level": lvl,
            "origin_ref": ref,
        })

    # Post-override cross-field bounds & ESC/PDB/airframe consistency check in memory (zero disk writes)
    if not errors and validated_entries:
        merged_preview: dict[str, dict[str, dict[str, Any]]] = {
            uid: dict(attrs) for uid, attrs in state["unit_overrides"].items()
        }
        overridden_pairs = {(e["unit_id"], e["field_key"]) for e in validated_entries}
        # If wheelbaseM is overridden without explicit dryMassKg/cdAreaM2, drop stale airframe mass/CdA overrides
        # so L0 airframe family recalculates cleanly for the new wheelbase.
        if ("airframe", "wheelbaseM") in overridden_pairs and "airframe" in merged_preview:
            for stale_k in ("dryMassKg", "cdAreaM2"):
                if ("airframe", stale_k) not in overridden_pairs:
                    merged_preview["airframe"].pop(stale_k, None)

        for item in validated_entries:
            merged_preview.setdefault(item["unit_id"], {})[item["field_key"]] = {
                "value": item["value"],
                "origin_level": item["origin_level"],
                "origin_ref": item["origin_ref"],
            }

        # Validate escGroup.contCurrentMaxA against escGroup.burstCurrentMaxA and full-throttle motor current
        _sysml_cand, _pm, cand_ir, sem_errs = build_and_validate_sysml(
            state["spec"],
            catalog=cat,
            package_name=state["package_name"],
            unit_overrides=merged_preview,
        )
        if sem_errs:
            errors.extend(sem_errs)
        else:
            cand_view = project_generic_ir_to_eids(cand_ir, domain="multirotor_uav")
            cand_findings = evaluate_eids_view_interface_rules(cand_view)
            for f in cand_findings:
                if f.severity == "ERROR" and f.rule_id in (
                    "EIDS-03-BOUNDS",
                    "EIDS-03-CURR",
                    "EIDS-03-VOLT",
                    "EIDS-03-CONSIST",
                ):
                    errors.append(f"[{f.rule_id}] {f.message}")

    return {
        "status": "ok" if not errors else "error",
        "errors": errors,
        "source_file": parsed_ov["source_file"],
        "source_sha256": parsed_ov["source_sha256"],
        "fixture_kind": parsed_ov["fixture_kind"],
        "source_url": parsed_ov["source_url"],
        "before_sysml_sha256": _sha256_file(sysml_path),
        "diffs": diffs,
        "validated_entries": validated_entries,
    }


def apply_ids_override(
    project_dir: Path,
    override_path: Path,
    *,
    confirm: bool = False,
    actor: str = "user",
    note: str = "",
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Apply real-component single-unit IDS override to canonical ``model.sysml`` and derive ``versions/vN/``."""
    safe_dir = assert_writable_project_dir(project_dir)
    preview = preview_ids_override(safe_dir, override_path, catalog=catalog)
    if preview["status"] != "ok":
        return {
            "status": "error",
            "errors": preview["errors"],
            "preview": preview,
        }
    if not confirm:
        return {
            "status": "CONFIRMATION_REQUIRED",
            "message": "外部单机 IDS 真件覆写属于实质物理变更，请核对 diff 后传 confirm=True（--confirm）确认应用。",
            "preview": preview,
        }

    cat = catalog or load_catalog()
    sysml_path = safe_dir / "model.sysml"
    parent_vid = _ensure_baseline_v1_archived(safe_dir)
    state = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=cat)

    merged_overrides: dict[str, dict[str, dict[str, Any]]] = {
        uid: dict(attrs) for uid, attrs in state["unit_overrides"].items()
    }
    overridden_pairs = {(e["unit_id"], e["field_key"]) for e in preview["validated_entries"]}
    if ("airframe", "wheelbaseM") in overridden_pairs and "airframe" in merged_overrides:
        for stale_k in ("dryMassKg", "cdAreaM2"):
            if ("airframe", stale_k) not in overridden_pairs:
                merged_overrides["airframe"].pop(stale_k, None)
    for item in preview["validated_entries"]:
        merged_overrides.setdefault(item["unit_id"], {})[item["field_key"]] = {
            "value": item["value"],
            "origin_level": item["origin_level"],
            "origin_ref": item["origin_ref"],
        }

    sysml_text, parse_mode, _ir, errors = build_and_validate_sysml(
        state["spec"],
        catalog=cat,
        package_name=state["package_name"],
        unit_overrides=merged_overrides,
    )
    if errors:
        return {
            "status": "error",
            "errors": errors,
            "preview": preview,
        }

    before_sha = _sha256_file(sysml_path)
    sysml_path.write_text(sysml_text, encoding="utf-8", newline="\n")
    after_sha = _sha256_file(sysml_path)

    new_vid, vdir = snapshot_version(
        safe_dir,
        reason=f"ids_override:{Path(override_path).name}({preview['fixture_kind']})",
        parent_version=parent_vid,
        preserved_overrides=merged_overrides,
        include_matching_artifacts=False,
        extra_meta={
            "fixture_kind": preview["fixture_kind"],
            "override_source_sha256": preview["source_sha256"],
            "diffs": preview["diffs"],
        },
    )

    audit_dir = safe_dir / OVERRIDES_AUDIT_DIRNAME
    audit_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = audit_dir / f"receipt_{new_vid}.json"
    receipt = {
        "schema_version": "v15-uav-ids-override-receipt-1.0",
        "version_id": new_vid,
        "parent_version": parent_vid,
        "applied_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actor": actor,
        "note": note,
        "fixture_kind": preview["fixture_kind"],
        "source_file": Path(override_path).name,
        "source_sha256": preview["source_sha256"],
        "source_url": preview["source_url"],
        "before_sysml_sha256": before_sha,
        "after_sysml_sha256": after_sha,
        "parse_mode": parse_mode,
        "diffs": preview["diffs"],
    }
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "status": "ok",
        "version_id": new_vid,
        "parent_version": parent_vid,
        "version_dir": str(vdir),
        "receipt_path": str(receipt_path),
        "before_sysml_sha256": before_sha,
        "after_sysml_sha256": after_sha,
        "fixture_kind": preview["fixture_kind"],
        "diffs": preview["diffs"],
        "message": (
            f"已应用单机 IDS 覆写（{preview['fixture_kind']}）并派生 {new_vid}，"
            f"审计存证：{receipt_path.name}（需重新确认后仿真）。"
        ),
    }


__all__ = [
    "ALLOWED_OVERRIDE_ORIGINS",
    "FORBIDDEN_OVERRIDE_FIELDS",
    "OVERRIDES_AUDIT_DIRNAME",
    "apply_ids_override",
    "preview_ids_override",
]
