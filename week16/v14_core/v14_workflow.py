"""V14 Section 8 Engineering Workflow Lifecycle & Local OpenModelica Pipeline.

Implements all V14 Section 8 contract transformations cleanly inside ``week15``:
1. ``confirm_v14_project``: Locks ONLY ``model.sysml`` + ``spec_audit.json`` SHA-256
   in ``confirm_receipt.json`` (and immutable ``.v14_confirmed/`` snapshot). NEVER
   generates or modifies Modelica code.
2. ``generate_v14_modelica``: Generates/assembles ``model.mo`` strictly from already-
   confirmed ``model.sysml`` + ``spec_audit.json``. NEVER rewrites ``model.sysml``.
3. ``check_v14_sources`` / ``parse_v14_project``: Validates confirmed ``model.sysml``
   via ``v14_sysml`` (syntax + semantic + orphan audit check), checks confirmation
   hash binding, and runs the upgraded 3-way **evaluated** consistency check +
   Modelica control gate.
4. ``run_v14_omc_pipeline``: Compiles and simulates ``model.mo`` using local
   OpenModelica (loading frozen ``week15/modules/*.mo``), verifies ``model_init.xml``
   parameter/settings/terrain readback and CSV integrity, runs deterministic
   trajectory judge, and persists ``judge.json`` + ``omc_run_receipt.json``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
import time
from typing import Any
from uuid import uuid4

from . import V14_MODULES_DIR, V14_ROOT
from . import design_tool_server as server
from . import design_tools as tools
from . import design_trajectory as traj
from .component_assembly import check_wrapper
from .multibody_assembly import check_multibody_modelica
from .source_gate import check_three_way_evaluated_consistency, check_v14_sysml
from .v14_project_base import assert_writable_project_dir

V14_OMC_WORK_ROOT = V14_ROOT / "results" / "omc-work" / "v15-runs"


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_ascii_path(path: Path) -> bool:
    try:
        text = str(path.resolve())
    except OSError:
        text = str(path)
    return text.isascii()


def _prepare_ascii_omc_work_dir(
    project_dir: Path,
    work_dir: Path | str | None,
) -> tuple[Path, str, bool]:
    """Allocate a guaranteed pure-ASCII OpenModelica compile/sim scratch directory (G11)."""
    proj_hash = sha256(str(project_dir.resolve()).encode("utf-8")).hexdigest()[:12]
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    nonce = uuid4().hex[:6]
    run_tag = f"run-{run_stamp}-{nonce}"
    ascii_id = f"{proj_hash}-{run_stamp}-{nonce}"

    redirected = False
    if work_dir is not None:
        cand = Path(work_dir)
        if _is_ascii_path(cand):
            build_dir = cand
        else:
            build_dir = V14_OMC_WORK_ROOT / ascii_id
            redirected = True
    else:
        build_dir = V14_OMC_WORK_ROOT / ascii_id

    if not _is_ascii_path(build_dir):
        raise RuntimeError(f"OpenModelica 工作目录必须为纯 ASCII 路径：{build_dir}")
    return build_dir, run_tag, redirected


def _copy_verified(
    src: Path,
    dst: Path,
    *,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Copy *src* -> *dst* and verify SHA-256 integrity of the destination copy."""
    src_sha = _sha256_file(src)
    if expected_sha256 is not None and src_sha != expected_sha256:
        raise RuntimeError(
            f"源文件 SHA-256 与预期不符（{src.name}：实际={src_sha[:12]}，预期={expected_sha256[:12]}）。"
        )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=dst.parent, delete=False, suffix=".copytmp") as tmp:
        tmp_path = Path(tmp.name)
    try:
        shutil.copy2(src, tmp_path)
        dst_sha = _sha256_file(tmp_path)
        if dst_sha != src_sha:
            raise RuntimeError(
                f"复制回项目目录后 SHA-256 校验失败（{dst.name}：源={src_sha[:12]}，副本={dst_sha[:12]}）。"
            )
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return {
        "filename": dst.name,
        "path": str(dst),
        "sha256": dst_sha,
        "size_bytes": dst.stat().st_size,
        "verified": True,
    }


def _read_log_tail_lines(path: Path, *, max_lines: int = 40, max_bytes: int = 32768) -> list[str]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read(max_bytes)
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        return lines[-max_lines:]
    except OSError:
        return []


def _archive_omc_artifacts(
    *,
    project_dir: Path,
    build_dir: Path,
    run_tag: str,
    stage: str,
    compiled: dict[str, Any] | None = None,
    sim: dict[str, Any] | None = None,
    compile_elapsed: float | None = None,
    sim_elapsed: float | None = None,
    work_dir_redirected: bool = False,
) -> tuple[Path, Path | None, Path, dict[str, dict[str, Any]]]:
    """Copy CSV & compile/sim logs from ASCII *build_dir* into ``<project>/omc_runs/<run_tag>/`` with SHA-256 verification."""
    archive_dir = project_dir / "omc_runs" / run_tag
    archive_dir.mkdir(parents=True, exist_ok=True)

    copied: dict[str, dict[str, Any]] = {}
    local_csv_path: Path | None = None

    if isinstance(sim, dict) and sim.get("csv_path"):
        src_csv = Path(sim["csv_path"])
        if src_csv.is_file():
            expected_csv_sha = sim.get("csv_sha256")
            info = _copy_verified(
                src_csv,
                archive_dir / src_csv.name,
                expected_sha256=expected_csv_sha if isinstance(expected_csv_sha, str) else None,
            )
            copied[src_csv.name] = info
            local_csv_path = archive_dir / src_csv.name

    for fname in (
        "compile.stdout.log",
        "compile.stderr.log",
        "simulation.stdout.log",
        "simulation.stderr.log",
        "build.mos",
        "model_init.xml",
    ):
        src_f = build_dir / fname
        if src_f.is_file():
            copied[fname] = _copy_verified(src_f, archive_dir / fname)

    comp_proc = (compiled or {}).get("process") if isinstance(compiled, dict) else {}
    sim_proc = (sim or {}).get("process") if isinstance(sim, dict) else {}
    logs_summary = {
        "schema": "v14_omc_logs_summary_v1",
        "archived_utc": datetime.now(timezone.utc).isoformat(),
        "stage": stage,
        "project_dir": str(project_dir),
        "omc_work_dir": str(build_dir),
        "omc_work_dir_is_ascii": _is_ascii_path(build_dir),
        "work_dir_ascii_redirected": work_dir_redirected,
        "archive_dir": str(archive_dir),
        "omc_version": (compiled or {}).get("omc_version") if isinstance(compiled, dict) else None,
        "msl_version": (compiled or {}).get("msl_version") if isinstance(compiled, dict) else None,
        "compile": {
            "status": (compiled or {}).get("status") if isinstance(compiled, dict) else None,
            "duration_s": compile_elapsed,
            "returncode": comp_proc.get("returncode") if isinstance(comp_proc, dict) else None,
            "omc_error_lines": (compiled or {}).get("omc_error_lines", []) if isinstance(compiled, dict) else [],
            "stdout_tail": _read_log_tail_lines(build_dir / "compile.stdout.log"),
            "stderr_tail": _read_log_tail_lines(build_dir / "compile.stderr.log"),
        },
        "simulation": {
            "status": (sim or {}).get("status") if isinstance(sim, dict) else None,
            "duration_s": sim_elapsed,
            "returncode": sim_proc.get("returncode") if isinstance(sim_proc, dict) else None,
            "csv_filename": local_csv_path.name if local_csv_path is not None else None,
            "csv_sha256": copied[local_csv_path.name]["sha256"] if local_csv_path is not None and local_csv_path.name in copied else None,
            "stdout_tail": _read_log_tail_lines(build_dir / "simulation.stdout.log"),
            "stderr_tail": _read_log_tail_lines(build_dir / "simulation.stderr.log"),
        },
        "copied_artifacts": copied,
    }
    logs_summary_path = archive_dir / "omc_logs_summary.json"
    _atomic_write_text(logs_summary_path, _json_dumps(logs_summary))
    return archive_dir, local_csv_path, logs_summary_path, copied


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


def confirm_v14_project(
    project_dir: Path | str,
    *,
    actor: str = "user",
    note: str = "",
) -> dict[str, Any]:
    """Section 8 ``confirm``: lock ``model.sysml`` + ``spec_audit.json`` SHA-256 ONLY.

    Does NOT generate or touch ``model.mo``.
    """
    pdir = assert_writable_project_dir(Path(project_dir))
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少待确认的唯一物理正本：{sysml_path}")

    sysml_bytes = sysml_path.read_bytes()
    sysml_text = sysml_bytes.decode("utf-8")
    audit_bytes = audit_path.read_bytes() if audit_path.is_file() else None
    audit_dict = json.loads(audit_bytes.decode("utf-8")) if audit_bytes is not None else None

    sysml_check = check_v14_sysml(sysml_text, audit=audit_dict)
    if sysml_check["status"] != "PASS" or sysml_check["ir"] is None:
        return {
            "status": "FAIL",
            "action": "confirm",
            "issues": sysml_check["issues"],
            "errors": sysml_check["errors"],
        }

    # G12: 若 spec_audit.json 中仍有具体待澄清事项，阻断确认进入建模/仿真
    if isinstance(audit_dict, dict):
        raw_clars = (audit_dict.get("narrative") or {}).get("clarifications")
        if isinstance(raw_clars, list):
            concrete_clars = [
                str(x).strip()
                for x in raw_clars
                if x is not None and str(x).strip().lower() not in {"", "无", "暂无", "无待澄清", "无澄清事项", "无需澄清", "none", "n/a"}
            ]
            if concrete_clars:
                return {
                    "status": "FAIL",
                    "action": "confirm",
                    "issues": [f"存在 {len(concrete_clars)} 条未解决的待澄清事项，禁止确认：{'; '.join(concrete_clars[:5])}"],
                    "clarifications": concrete_clars,
                }

    ir = sysml_check["ir"]
    sysml_sha = _sha256_bytes(sysml_bytes)
    audit_sha = _sha256_bytes(audit_bytes) if audit_bytes is not None else None

    receipt = {
        "schema": "v14_confirm_receipt_v1",
        "status": "CONFIRMED",
        "actor": actor,
        "note": note,
        "confirmed_utc": datetime.now(timezone.utc).isoformat(),
        "package_name": ir.package_name,
        "backend_hint": ir.backend_hint,
        "sysml_sha256": sysml_sha,
        "spec_audit_sha256": audit_sha,
        "code_generated": False,
    }

    # Save confirmation receipt & immutable confirmed snapshot for studio restore
    _atomic_write_text(pdir / "confirm_receipt.json", _json_dumps(receipt))
    conf_snap = pdir / ".v14_confirmed"
    conf_snap.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(conf_snap / "model.sysml", sysml_text)
    if audit_bytes is not None:
        _atomic_write_text(conf_snap / "spec_audit.json", audit_bytes.decode("utf-8"))
    _atomic_write_text(conf_snap / "confirm_receipt.json", _json_dumps(receipt))

    # Also initialize versions/v1/ snapshot if not already present (without creating model.mo)
    v1_dir = pdir / "versions" / "v1"
    if not (v1_dir / "model.sysml").is_file():
        v1_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(v1_dir / "model.sysml", sysml_text)
        if audit_bytes is not None:
            _atomic_write_text(v1_dir / "spec_audit.json", audit_bytes.decode("utf-8"))
        _atomic_write_text(v1_dir / "confirm_receipt.json", _json_dumps(receipt))
        _atomic_write_text(
            v1_dir / "version_meta.json",
            _json_dumps({
                "version_id": "v1",
                "parent_version": None,
                "backend": ir.backend_hint,
                "created_utc": receipt["confirmed_utc"],
                "hashes": {
                    "sysml_sha256": sysml_sha,
                    "spec_audit_sha256": audit_sha,
                },
                "immutable": True,
            }),
        )

    return receipt


def classify_generate_tier(
    ir: Any,
    *,
    has_reusable_control: bool = False,
) -> dict[str, Any]:
    """G6 三档首次 Modelica 生成路由判定。

    1. 平面车（V13Planar）：程序固定装配，永远免费；
    2. 纯轮子多体车（V13MultiBody 且无摆臂/伸缩机构）：默认由 AI 按用户控制策略写控制（收费），
       仅在用户显式选择时启用免费通用控制（--free-generic-control）；
    3. 含摆臂/伸缩机构的多体车（V13MultiBody 且含机构）：由 AI 按用户策略与机构时序写控制（收费）。
    """
    backend = str(getattr(ir, "backend_hint", "") or "V13MultiBody")
    mechanisms = list(getattr(ir, "mechanisms", []) or [])
    if backend == "V13Planar":
        return {
            "tier": "planar_free",
            "backend": backend,
            "has_mechanisms": False,
            "has_reusable_control": False,
            "default_paid": False,
            "allows_free_generic_control": False,
            "default_mode": "planar_deterministic",
            "label": "平面车程序固定装配（免费）",
        }
    if not mechanisms:
        return {
            "tier": "multibody_wheel_only",
            "backend": backend,
            "has_mechanisms": False,
            "has_reusable_control": bool(has_reusable_control),
            "default_paid": not bool(has_reusable_control),
            "allows_free_generic_control": True,
            "default_mode": "reuse_vetted_control" if has_reusable_control else "ai_control_rewrite",
            "label": (
                "纯轮子多体车（已有已过门禁控制可免费复用）"
                if has_reusable_control
                else "纯轮子多体车（默认由 AI 按用户控制策略写控制，收费；可选 --free-generic-control 免费通用控制）"
            ),
        }
    return {
        "tier": "multibody_with_mechanisms",
        "backend": backend,
        "has_mechanisms": True,
        "has_reusable_control": bool(has_reusable_control),
        "default_paid": not bool(has_reusable_control),
        "allows_free_generic_control": False,
        "default_mode": "reuse_vetted_control" if has_reusable_control else "ai_control_rewrite",
        "label": (
            "含活动机构多体车（已有已过门禁控制可免费复用）"
            if has_reusable_control
            else "含活动机构多体车（由 AI 按用户控制策略与机构时序写控制，收费）"
        ),
    }


def _has_reusable_multibody_control(
    project_dir: Path,
    control_source_mo: Path | str | None = None,
) -> bool:
    candidates: list[Path] = []
    if control_source_mo is not None:
        candidates.append(Path(control_source_mo))
    candidates.append(project_dir / "model.mo")
    candidates.append(project_dir / "versions" / "v1" / "model.mo")
    for cand in candidates:
        if cand.is_file():
            try:
                text = cand.read_text(encoding="utf-8")
            except OSError:
                continue
            if "V13_AI_CONTROL_VARS_BEGIN" in text and "V13_AI_CONTROL_EQUATIONS_BEGIN" in text:
                return True
    return False


def generate_v14_modelica(
    project_dir: Path | str,
    *,
    control_source_mo: Path | str | None = None,
    model_name: str | None = None,
    servo_gain_policy: str | None = None,
    rewrite_control: bool | None = None,
    allow_wheel_only_fallback: bool = False,
    llm_caller: Any = None,
    user_control_spec: dict[str, Any] | str | None = None,
    diagnostics_feedback: Any = None,
) -> dict[str, Any]:
    """Section 8 + G6 ``generate``: assemble ``model.mo`` strictly from confirmed ``model.sysml`` + ``spec_audit.json``.

    Three-tier control generation routing (G6):
    - Tier 1 (``V13Planar``): always free deterministic wrapper;
    - Tier 2 (wheel-only ``V13MultiBody``): defaults to AI control rewrite following user
      control strategy (paid) unless vetted control is provided or ``allow_wheel_only_fallback=True``;
    - Tier 3 (``V13MultiBody`` with mechanisms): AI control rewrite (paid) unless vetted control is provided;
      rejects ``allow_wheel_only_fallback=True``.

    NEVER rewrites ``model.sysml``.
    """
    from v14_sysml.extractor import extract_ir
    from v14_sysml.parser import SysMLSyntaxError, parse_sysml
    from v14_sysml.sync_engine import sync_project

    pdir = assert_writable_project_dir(Path(project_dir))
    receipt_path = pdir / "confirm_receipt.json"
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"

    if rewrite_control is True and allow_wheel_only_fallback:
        return {
            "status": "FAIL",
            "action": "generate",
            "issues": ["不能同时启用 AI 写控制（--rewrite-control）与免费通用控制（--free-generic-control）。"],
        }

    if not receipt_path.is_file():
        return {
            "status": "FAIL",
            "action": "generate",
            "issues": ["尚未确认 model.sysml 与 spec_audit.json，请先执行 v14 confirm。"],
        }
    if not sysml_path.is_file():
        return {"status": "FAIL", "action": "generate", "issues": [f"缺少 {sysml_path}"]}

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    before_sysml_bytes = sysml_path.read_bytes()
    cur_sysml_sha = _sha256_bytes(before_sysml_bytes)
    cur_audit_sha = _sha256_bytes(audit_path.read_bytes()) if audit_path.is_file() else None

    if cur_sysml_sha != receipt.get("sysml_sha256"):
        return {
            "status": "FAIL",
            "action": "generate",
            "issues": [
                f"model.sysml 摘要已偏离确认回执（确认={str(receipt.get('sysml_sha256'))[:12]}，当前={cur_sysml_sha[:12]}），"
                "请先重新 confirm 或改用 sync。"
            ],
        }
    if receipt.get("spec_audit_sha256") is not None and cur_audit_sha != receipt.get("spec_audit_sha256"):
        return {
            "status": "FAIL",
            "action": "generate",
            "issues": ["spec_audit.json 摘要已偏离确认回执，请先重新 confirm。"],
        }

    try:
        ir = extract_ir(parse_sysml(before_sysml_bytes.decode("utf-8-sig")))
    except SysMLSyntaxError as exc:
        return {
            "status": "FAIL",
            "action": "generate",
            "issues": [f"已确认的 model.sysml 语法解析失败：{exc}"],
        }

    has_reusable = _has_reusable_multibody_control(pdir, control_source_mo=control_source_mo)
    tier_info = classify_generate_tier(ir, has_reusable_control=has_reusable)
    tier = tier_info["tier"]

    if tier == "planar_free":
        eff_rewrite = False
        eff_fallback = False
        control_mode = "planar_deterministic"
    elif tier == "multibody_wheel_only":
        if allow_wheel_only_fallback:
            eff_rewrite = False
            eff_fallback = True
            control_mode = "wheel_only_free_generic"
        elif rewrite_control is True:
            eff_rewrite = True
            eff_fallback = False
            control_mode = "ai_control_rewrite"
        elif rewrite_control is False:
            eff_rewrite = False
            eff_fallback = False
            control_mode = "reuse_vetted_control" if has_reusable else "confirmation_required"
        else:
            # Default for pure wheel-only multibody without vetted control: AI writes control (paid)
            if has_reusable:
                eff_rewrite = False
                eff_fallback = False
                control_mode = "reuse_vetted_control"
            else:
                eff_rewrite = True
                eff_fallback = False
                control_mode = "ai_control_rewrite"
    else:
        # multibody_with_mechanisms
        if allow_wheel_only_fallback:
            return {
                "status": "FAIL",
                "action": "generate",
                "generate_tier": tier,
                "control_generation_mode": "unsupported_free_generic",
                "issues": [
                    "含摆臂/伸缩机构的多体车不支持免费通用控制（--free-generic-control），"
                    "须由 AI 按用户控制策略与机构动作时序编写控制区段。"
                ],
            }
        if rewrite_control is True:
            eff_rewrite = True
            eff_fallback = False
            control_mode = "ai_control_rewrite"
        elif rewrite_control is False:
            eff_rewrite = False
            eff_fallback = False
            control_mode = "reuse_vetted_control" if has_reusable else "confirmation_required"
        else:
            if has_reusable:
                eff_rewrite = False
                eff_fallback = False
                control_mode = "reuse_vetted_control"
            else:
                eff_rewrite = True
                eff_fallback = False
                control_mode = "ai_control_rewrite"

    sync_res = sync_project(
        pdir,
        confirm_backend_switch=False,
        rewrite_control=eff_rewrite,
        allow_wheel_only_fallback=eff_fallback,
        control_source_mo=control_source_mo,
        model_name=model_name,
        servo_gain_policy=servo_gain_policy,
        force_derive_version=False,
        user_control_spec=user_control_spec,
        diagnostics_feedback=diagnostics_feedback,
        llm_caller=llm_caller,
    )

    # Hard assertion: generate MUST NEVER rewrite model.sysml
    after_sysml_bytes = sysml_path.read_bytes()
    if after_sysml_bytes != before_sysml_bytes:
        raise RuntimeError("内部违规：generate 修改了已确认的 model.sysml！")

    if sync_res.status != "ok":
        return {
            "status": "FAIL",
            "action": "generate",
            "generate_tier": tier,
            "control_generation_mode": control_mode,
            "sync_status": sync_res.status,
            "budget_status": sync_res.budget_status,
            "control_rewrite": sync_res.control_rewrite,
            "issues": sync_res.issues,
            "message": sync_res.message,
        }

    gen_receipt = {
        "schema": "v14_generate_receipt_v1",
        "status": "PASS",
        "action": "generate",
        "generate_tier": tier,
        "control_generation_mode": control_mode,
        "control_rewritten": sync_res.control_rewritten,
        "control_rewrite": sync_res.control_rewrite or None,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "confirm_receipt_sha256": _sha256_bytes(receipt_path.read_bytes()),
        "version_id": sync_res.version_id,
        "version_dir": sync_res.version_dir,
        "backend": sync_res.backend,
        "sysml_untouched": True,
        "hashes": sync_res.hashes,
        "gates": sync_res.gates,
    }
    _atomic_write_text(pdir / "generate_receipt.json", _json_dumps(gen_receipt))
    return gen_receipt


def check_v14_sources(project_dir: Path | str) -> dict[str, Any]:
    """Section 8 ``check-sources``: validate confirmed ``model.sysml`` + 3-way evaluated consistency + control gate."""
    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"
    mo_path = pdir / "model.mo"
    manifest_path = pdir / "manifest.json"
    design_path = pdir / "derived_design.json"
    receipt_path = pdir / "confirm_receipt.json"

    if not sysml_path.is_file():
        return {"status": "FAIL", "issues": [f"缺少 {sysml_path}"]}

    sysml_bytes = sysml_path.read_bytes()
    sysml_text = sysml_bytes.decode("utf-8")
    sysml_sha = _sha256_bytes(sysml_bytes)
    audit_dict = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path.is_file() else None

    sysml_check = check_v14_sysml(sysml_text, audit=audit_dict)
    issues = list(sysml_check["issues"])

    confirm_binding: dict[str, Any] = {"present": False, "matched": None}
    if receipt_path.is_file():
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        matched = rec.get("sysml_sha256") == sysml_sha
        confirm_binding = {
            "present": True,
            "matched": matched,
            "confirmed_sysml_sha256": rec.get("sysml_sha256"),
            "current_sysml_sha256": sysml_sha,
        }

    three_way: dict[str, Any] | None = None
    control_gate: dict[str, Any] | None = None
    if sysml_check["status"] == "PASS" and mo_path.is_file():
        mo_text = mo_path.read_text(encoding="utf-8")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else None
        derived_design = json.loads(design_path.read_text(encoding="utf-8")) if design_path.is_file() else None
        three_way = check_three_way_evaluated_consistency(
            sysml_text,
            derived_design,
            mo_text,
            requirements=manifest,
            audit=audit_dict,
        )
        if three_way["status"] != "PASS":
            issues.extend(three_way.get("issues") or [])
        if manifest is not None:
            ir = sysml_check["ir"]
            if ir.backend_hint == "V13MultiBody":
                control_gate = check_multibody_modelica(
                    mo_text,
                    manifest,
                    model_name=manifest.get("model_name", "V13MultiBodyVehicle"),
                    allow_primitives="V13ControlPrimitives." in mo_text,
                )
            else:
                control_gate = check_wrapper(mo_text, manifest)
            if control_gate.get("status") != "PASS":
                issues.extend(control_gate.get("issues") or [])

    return {
        "status": "PASS" if not issues else "FAIL",
        "sysml_sha256": sysml_sha,
        "sysml": {
            "status": sysml_check["status"],
            "errors": sysml_check["errors"],
            "warnings": sysml_check["warnings"],
        },
        "confirm_binding": confirm_binding,
        "three_way_consistency": three_way,
        "control_gate": control_gate,
        "issues": issues,
    }


def parse_v14_project(project_dir: Path | str) -> dict[str, Any]:
    """Section 8 ``parse``: validate ``model.sysml`` AST/IR and evaluated parameter mapping."""
    return check_v14_sources(project_dir)


def run_v14_omc_pipeline(
    project_dir: Path | str,
    *,
    work_dir: Path | str | None = None,
    timeout_compile_s: int = 300,
    timeout_sim_s: int = 300,
) -> dict[str, Any]:
    """Compile, simulate, readback, and judge a V14 project using local OpenModelica.

    Loads frozen Modelica libraries strictly from ``week16/modules/`` and preserves
    complete logs & receipts without blind infinite retries.
    """
    pdir = assert_writable_project_dir(Path(project_dir))
    mo_path = pdir / "model.mo"
    manifest_path = pdir / "manifest.json"
    sysml_path = pdir / "model.sysml"

    if not mo_path.is_file() or not manifest_path.is_file():
        return {"status": "FAIL", "stage": "precheck", "issues": ["缺少 model.mo 或 manifest.json，请先执行 sync/generate。"]}

    # Precheck 3-way evaluated consistency & SysML before invoking OMC
    src_check = check_v14_sources(pdir)
    if src_check["status"] != "PASS":
        return {"status": "FAIL", "stage": "check_sources", "issues": src_check["issues"], "source_check": src_check}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mo_bytes = mo_path.read_bytes()
    sysml_bytes = sysml_path.read_bytes() if sysml_path.is_file() else b""

    # Verify OMC binary exists
    omc_path = tools.find_omc()
    if omc_path is None or not Path(omc_path).is_file():
        return {
            "status": "FAIL",
            "stage": "omc_env",
            "issues": ["未找到本地 OpenModelica 编译器 omc.exe（请检查 OMC_PATH 或 D:\\openmodelica\\bin\\omc.exe）。"],
        }
    tools.OMC = Path(omc_path)

    # Prepare pure-ASCII OMC compile/sim scratch directory (G11: safe for Chinese project names)
    build_dir, run_tag, work_dir_redirected = _prepare_ascii_omc_work_dir(pdir, work_dir)
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    # Stage library bytes from week15/modules/
    lib_contents: dict[str, bytes] = {}
    comp = manifest.get("component_manifest") or {}
    for lib_item in comp.get("libraries") or []:
        fname = lib_item["filename"]
        lib_p = V14_MODULES_DIR / fname
        if not lib_p.is_file():
            return {"status": "FAIL", "stage": "precheck", "issues": [f"缺少冻结元件库：{lib_p}"]}
        lib_bytes = lib_p.read_bytes()
        lib_contents[fname] = lib_bytes

    contents = {
        "modelica": mo_bytes,
        "sysml": sysml_bytes,
        "libraries": lib_contents,
    }
    if "V13Planar.mo" in lib_contents:
        contents["library"] = lib_contents["V13Planar.mo"]

    # 1. Compile with OpenModelica in pure-ASCII build_dir
    t_comp_start = time.monotonic()
    compile_deadline = datetime.now(timezone.utc) + timedelta(seconds=float(timeout_compile_s) + 30.0)
    compiled = server.compile_model(build_dir, contents, manifest, float(timeout_compile_s), compile_deadline)
    compile_elapsed = round(time.monotonic() - t_comp_start, 3)

    if compiled.get("status") != "PASS":
        archive_dir, _, logs_summary_path, copied = _archive_omc_artifacts(
            project_dir=pdir,
            build_dir=build_dir,
            run_tag=run_tag,
            stage="compile",
            compiled=compiled,
            compile_elapsed=compile_elapsed,
            work_dir_redirected=work_dir_redirected,
        )
        receipt = {
            "schema": "v14_omc_run_receipt_v1",
            "status": "FAIL",
            "stage": "compile",
            "compile_duration_s": compile_elapsed,
            "build_dir": str(build_dir),
            "omc_work_dir": str(build_dir),
            "omc_work_dir_is_ascii": _is_ascii_path(build_dir),
            "work_dir_ascii_redirected": work_dir_redirected,
            "archive_dir": str(archive_dir),
            "logs_summary_path": str(logs_summary_path),
            "copied_artifacts": copied,
            "compiled": compiled,
            "issues": [compiled.get("reason") or compiled.get("omc_errors") or "OpenModelica 编译失败。"],
        }
        _atomic_write_text(archive_dir / "omc_run_receipt.json", _json_dumps(receipt))
        _atomic_write_text(pdir / "omc_run_receipt.json", _json_dumps(receipt))
        return receipt

    # 2. Simulate compiled executable in pure-ASCII build_dir
    t_sim_start = time.monotonic()
    sim_deadline = datetime.now(timezone.utc) + timedelta(seconds=float(timeout_sim_s) + 30.0)
    exe_path = Path(compiled["executable"])
    sim = server.simulate_model(build_dir, build_dir, exe_path, 1, manifest, float(timeout_sim_s), sim_deadline)
    sim_elapsed = round(time.monotonic() - t_sim_start, 3)

    if sim.get("status") != "PASS":
        archive_dir, local_csv_path, logs_summary_path, copied = _archive_omc_artifacts(
            project_dir=pdir,
            build_dir=build_dir,
            run_tag=run_tag,
            stage="simulate",
            compiled=compiled,
            sim=sim,
            compile_elapsed=compile_elapsed,
            sim_elapsed=sim_elapsed,
            work_dir_redirected=work_dir_redirected,
        )
        receipt = {
            "schema": "v14_omc_run_receipt_v1",
            "status": "FAIL",
            "stage": "simulate",
            "compile_duration_s": compile_elapsed,
            "simulate_duration_s": sim_elapsed,
            "build_dir": str(build_dir),
            "omc_work_dir": str(build_dir),
            "omc_work_dir_is_ascii": _is_ascii_path(build_dir),
            "work_dir_ascii_redirected": work_dir_redirected,
            "archive_dir": str(archive_dir),
            "csv_path": str(local_csv_path) if local_csv_path is not None else None,
            "logs_summary_path": str(logs_summary_path),
            "copied_artifacts": copied,
            "compiled": compiled,
            "simulation": sim,
            "issues": [sim.get("reason") or "仿真运行未取得正常终态。"],
        }
        _atomic_write_text(archive_dir / "omc_run_receipt.json", _json_dumps(receipt))
        _atomic_write_text(pdir / "omc_run_receipt.json", _json_dumps(receipt))
        return receipt

    # 3. Copy CSV & compile/sim logs back to project-local omc_runs/ and verify SHA-256 (G11)
    archive_dir, local_csv_path, logs_summary_path, copied = _archive_omc_artifacts(
        project_dir=pdir,
        build_dir=build_dir,
        run_tag=run_tag,
        stage="completed",
        compiled=compiled,
        sim=sim,
        compile_elapsed=compile_elapsed,
        sim_elapsed=sim_elapsed,
        work_dir_redirected=work_dir_redirected,
    )
    if local_csv_path is None or not local_csv_path.is_file():
        return {
            "status": "FAIL",
            "stage": "archive",
            "omc_work_dir": str(build_dir),
            "archive_dir": str(archive_dir),
            "issues": ["仿真完成但未能将轨迹 CSV 复制回项目 omc_runs/ 目录。"],
        }
    csv_sha = sim["csv_sha256"]

    # 4. CSV readback integrity check strictly against project-local self-contained copy
    try:
        readback = server.read_csv(local_csv_path, csv_sha, manifest, asym2=False)
    except Exception as exc:
        readback = {"status": "FAIL", "reason": str(exc)}

    # 5. Deterministic trajectory judge on project-local CSV copy
    rows, fault = traj.read_rows(local_csv_path, csv_sha, manifest)
    run_problems = traj.collect_run_problems(
        manifest, sim, compiled, readback, rows=rows, fault=fault
    )
    judge_report = traj.interpret(rows, manifest, run_problems)
    judge_report["v14_binding"] = {
        "sysml_sha256": _sha256_bytes(sysml_bytes),
        "modelica_sha256": _sha256_bytes(mo_bytes),
        "manifest_sha256": _sha256_bytes(manifest_path.read_bytes()),
        "csv_sha256": csv_sha,
        "csv_path": str(local_csv_path),
        "csv_copy_verified": True,
        "omc_work_dir": str(build_dir),
        "omc_work_dir_is_ascii": _is_ascii_path(build_dir),
        "omc_archive_dir": str(archive_dir),
        "logs_summary_path": str(logs_summary_path),
        "omc_version": compiled.get("omc_version"),
        "msl_version": compiled.get("msl_version"),
        "compile_duration_s": compile_elapsed,
        "simulate_duration_s": sim_elapsed,
        "judged_utc": datetime.now(timezone.utc).isoformat(),
    }

    # Save judge.json & omc_run_receipt.json in project root, run archive dir, AND active version dir if matched
    _atomic_write_text(pdir / "judge.json", _json_dumps(judge_report))
    _atomic_write_text(archive_dir / "judge.json", _json_dumps(judge_report))
    receipt = {
        "schema": "v14_omc_run_receipt_v1",
        "status": "PASS",
        "stage": "completed",
        "analysis_status": judge_report.get("analysis_status"),
        "task_conclusion": (judge_report.get("task") or {}).get("conclusion"),
        "compile_duration_s": compile_elapsed,
        "simulate_duration_s": sim_elapsed,
        "build_dir": str(build_dir),
        "omc_work_dir": str(build_dir),
        "omc_work_dir_is_ascii": _is_ascii_path(build_dir),
        "work_dir_ascii_redirected": work_dir_redirected,
        "archive_dir": str(archive_dir),
        "csv_path": str(local_csv_path),
        "csv_sha256": csv_sha,
        "csv_copy_verified": True,
        "logs_summary_path": str(logs_summary_path),
        "copied_artifacts": copied,
        "judge_path": str(pdir / "judge.json"),
        "omc_version": compiled.get("omc_version"),
        "msl_version": compiled.get("msl_version"),
        "compiled_parameter_readback": compiled.get("compiled_parameter_readback", {}).get("status"),
        "compiled_settings_readback": compiled.get("compiled_settings_readback", {}).get("status"),
        "compiled_terrain_readback": compiled.get("compiled_terrain_readback", {}).get("status"),
        "readback_status": readback.get("status"),
        "run_problems": run_problems,
    }
    _atomic_write_text(archive_dir / "omc_run_receipt.json", _json_dumps(receipt))
    _atomic_write_text(pdir / "omc_run_receipt.json", _json_dumps(receipt))

    # Mirror judge.json into active version directory if hashes match (never overwrite immutable v1 with v2 results!)
    active_meta_path = pdir / "active_version.json"
    if active_meta_path.is_file():
        active_meta = json.loads(active_meta_path.read_text(encoding="utf-8"))
        vid = active_meta.get("version_id")
        if vid and (active_meta.get("hashes") or {}).get("modelica_sha256") == _sha256_bytes(mo_bytes):
            vdir = pdir / "versions" / vid
            if vdir.is_dir():
                _atomic_write_text(vdir / "judge.json", _json_dumps(judge_report))
                _atomic_write_text(vdir / "omc_run_receipt.json", _json_dumps(receipt))

    return receipt


def _stage_v14_omc_inputs(pdir: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Shared precheck for single-step ``compile`` / ``simulate`` / ``readback`` / ``judge``."""
    mo_path = pdir / "model.mo"
    manifest_path = pdir / "manifest.json"
    sysml_path = pdir / "model.sysml"
    if not mo_path.is_file() or not manifest_path.is_file():
        return None, None, {"status": "FAIL", "stage": "precheck", "issues": ["缺少 model.mo 或 manifest.json，请先执行 sync/generate。"]}
    src_check = check_v14_sources(pdir)
    if src_check["status"] != "PASS":
        return None, None, {"status": "FAIL", "stage": "check_sources", "issues": src_check["issues"], "source_check": src_check}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mo_bytes = mo_path.read_bytes()
    sysml_bytes = sysml_path.read_bytes() if sysml_path.is_file() else b""
    lib_contents: dict[str, bytes] = {}
    comp = manifest.get("component_manifest") or {}
    for lib_item in comp.get("libraries") or []:
        fname = lib_item["filename"]
        lib_p = V14_MODULES_DIR / fname
        if not lib_p.is_file():
            return None, None, {"status": "FAIL", "stage": "precheck", "issues": [f"缺少冻结元件库：{lib_p}"]}
        lib_contents[fname] = lib_p.read_bytes()
    contents: dict[str, Any] = {"modelica": mo_bytes, "sysml": sysml_bytes, "libraries": lib_contents}
    if "V13Planar.mo" in lib_contents:
        contents["library"] = lib_contents["V13Planar.mo"]
    return manifest, contents, None


def run_v14_compile(
    project_dir: Path | str,
    *,
    work_dir: Path | str | None = None,
    timeout_compile_s: int = 300,
) -> dict[str, Any]:
    """Single-step V14 ``compile`` in pure-ASCII work dir with G11 archive receipt."""
    pdir = assert_writable_project_dir(Path(project_dir))
    manifest, contents, err = _stage_v14_omc_inputs(pdir)
    if err is not None or manifest is None or contents is None:
        return err or {"status": "FAIL", "stage": "precheck", "issues": ["前置检查失败。"]}

    omc_path = tools.find_omc()
    if omc_path is None or not Path(omc_path).is_file():
        return {
            "status": "FAIL",
            "stage": "omc_env",
            "issues": ["未找到本地 OpenModelica 编译器 omc.exe（请检查 OMC_PATH 或 D:\\openmodelica\\bin\\omc.exe）。"],
        }
    tools.OMC = Path(omc_path)

    build_dir, run_tag, work_dir_redirected = _prepare_ascii_omc_work_dir(pdir, work_dir)
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    deadline = datetime.now(timezone.utc) + timedelta(seconds=float(timeout_compile_s) + 30.0)
    compiled = server.compile_model(build_dir, contents, manifest, float(timeout_compile_s), deadline)
    elapsed = round(time.monotonic() - t0, 3)

    archive_dir, _, logs_summary_path, copied = _archive_omc_artifacts(
        project_dir=pdir,
        build_dir=build_dir,
        run_tag=run_tag,
        stage="compile",
        compiled=compiled,
        compile_elapsed=elapsed,
        work_dir_redirected=work_dir_redirected,
    )
    receipt = {
        "schema": "v14_omc_compile_receipt_v1",
        "status": "PASS" if compiled.get("status") == "PASS" else "FAIL",
        "stage": "compile",
        "run_tag": run_tag,
        "modelica_sha256": _sha256_bytes(contents["modelica"]),
        "compile_duration_s": elapsed,
        "build_dir": str(build_dir),
        "omc_work_dir": str(build_dir),
        "omc_work_dir_is_ascii": _is_ascii_path(build_dir),
        "work_dir_ascii_redirected": work_dir_redirected,
        "archive_dir": str(archive_dir),
        "logs_summary_path": str(logs_summary_path),
        "copied_artifacts": copied,
        "executable": compiled.get("executable"),
        "omc_version": compiled.get("omc_version"),
        "msl_version": compiled.get("msl_version"),
        "compiled": compiled,
        "issues": [] if compiled.get("status") == "PASS" else [compiled.get("reason") or compiled.get("omc_errors") or "OpenModelica 编译失败。"],
    }
    _atomic_write_text(archive_dir / "omc_compile_receipt.json", _json_dumps(receipt))
    _atomic_write_text(pdir / "omc_compile_receipt.json", _json_dumps(receipt))
    return receipt


def run_v14_simulate(
    project_dir: Path | str,
    *,
    timeout_sim_s: int = 300,
) -> dict[str, Any]:
    """Single-step V14 ``simulate`` using the latest compiled executable in pure-ASCII work dir."""
    pdir = assert_writable_project_dir(Path(project_dir))
    comp_path = pdir / "omc_compile_receipt.json"
    if not comp_path.is_file():
        return {"status": "FAIL", "stage": "simulate", "issues": ["未找到 omc_compile_receipt.json，请先执行 v14 compile 或 v14 omc-run。"]}
    comp_rec = json.loads(comp_path.read_text(encoding="utf-8"))
    if comp_rec.get("status") != "PASS" or not comp_rec.get("executable"):
        return {"status": "FAIL", "stage": "simulate", "issues": ["最近一次编译未通过，无法执行仿真。"]}
    mo_path = pdir / "model.mo"
    manifest_path = pdir / "manifest.json"
    if not mo_path.is_file() or not manifest_path.is_file():
        return {"status": "FAIL", "stage": "simulate", "issues": ["缺少 model.mo 或 manifest.json。"]}
    cur_mo_sha = _sha256_bytes(mo_path.read_bytes())
    if comp_rec.get("modelica_sha256") and comp_rec["modelica_sha256"] != cur_mo_sha:
        return {"status": "FAIL", "stage": "simulate", "issues": ["当前 model.mo 与编译回执摘要不一致，请重新运行 v14 compile 或 v14 omc-run。"]}
    exe_path = Path(comp_rec["executable"])
    build_dir = Path(comp_rec["build_dir"])
    if not exe_path.is_file():
        return {"status": "FAIL", "stage": "simulate", "issues": [f"编译可执行文件已不存在：{exe_path}，请重新运行 v14 compile。"]}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    t0 = time.monotonic()
    deadline = datetime.now(timezone.utc) + timedelta(seconds=float(timeout_sim_s) + 30.0)
    sim = server.simulate_model(build_dir, build_dir, exe_path, 1, manifest, float(timeout_sim_s), deadline)
    elapsed = round(time.monotonic() - t0, 3)

    run_tag = str(comp_rec.get("run_tag") or f"sim-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    archive_dir, local_csv_path, logs_summary_path, copied = _archive_omc_artifacts(
        project_dir=pdir,
        build_dir=build_dir,
        run_tag=run_tag,
        stage="simulate" if sim.get("status") != "PASS" else "simulated",
        compiled=comp_rec.get("compiled"),
        sim=sim,
        compile_elapsed=comp_rec.get("compile_duration_s"),
        sim_elapsed=elapsed,
        work_dir_redirected=bool(comp_rec.get("work_dir_ascii_redirected")),
    )
    receipt = {
        "schema": "v14_omc_simulate_receipt_v1",
        "status": "PASS" if (sim.get("status") == "PASS" and local_csv_path is not None) else "FAIL",
        "stage": "simulate",
        "run_tag": run_tag,
        "modelica_sha256": cur_mo_sha,
        "compile_duration_s": comp_rec.get("compile_duration_s"),
        "simulate_duration_s": elapsed,
        "build_dir": str(build_dir),
        "omc_work_dir": str(build_dir),
        "archive_dir": str(archive_dir),
        "csv_path": str(local_csv_path) if local_csv_path is not None else None,
        "csv_sha256": sim.get("csv_sha256"),
        "csv_copy_verified": bool(local_csv_path is not None and local_csv_path.is_file()),
        "logs_summary_path": str(logs_summary_path),
        "copied_artifacts": copied,
        "compiled": comp_rec.get("compiled"),
        "simulation": sim,
        "issues": [] if sim.get("status") == "PASS" else [sim.get("reason") or "仿真运行未取得正常终态。"],
    }
    _atomic_write_text(archive_dir / "omc_simulate_receipt.json", _json_dumps(receipt))
    _atomic_write_text(pdir / "omc_simulate_receipt.json", _json_dumps(receipt))
    return receipt


def _locate_local_sim_evidence(pdir: Path) -> tuple[dict[str, Any] | None, Path | None, str | None, str | None]:
    """Locate project-local verified CSV & receipt from ``omc_run_receipt.json`` or ``omc_simulate_receipt.json``."""
    for fname in ("omc_run_receipt.json", "omc_simulate_receipt.json"):
        rp = pdir / fname
        if rp.is_file():
            try:
                rec = json.loads(rp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            csv_raw = rec.get("csv_path")
            csv_sha = rec.get("csv_sha256")
            if isinstance(csv_raw, str) and Path(csv_raw).is_file() and isinstance(csv_sha, str) and csv_sha:
                return rec, Path(csv_raw), csv_sha, fname
    return None, None, None, None


def run_v14_readback(project_dir: Path | str) -> dict[str, Any]:
    """Single-step V14 ``readback`` on the project-local verified CSV copy."""
    pdir = assert_writable_project_dir(Path(project_dir))
    manifest_path = pdir / "manifest.json"
    if not manifest_path.is_file():
        return {"status": "FAIL", "stage": "readback", "issues": ["缺少 manifest.json。"]}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    rec, csv_path, csv_sha, src_name = _locate_local_sim_evidence(pdir)
    if rec is None or csv_path is None or csv_sha is None:
        return {"status": "FAIL", "stage": "readback", "issues": ["未找到项目内已核验的轨迹 CSV，请先运行 v14 omc-run 或 v14 simulate。"]}
    try:
        readback = server.read_csv(csv_path, csv_sha, manifest, asym2=False)
    except Exception as exc:
        readback = {"status": "FAIL", "reason": str(exc)}
    out = {
        "schema": "v14_readback_receipt_v1",
        "status": readback.get("status", "FAIL"),
        "source_receipt": src_name,
        "csv_path": str(csv_path),
        "csv_sha256": csv_sha,
        "readback": readback,
    }
    _atomic_write_text(pdir / "readback_receipt.json", _json_dumps(out))
    return out


def format_judge_brief(judge_report: dict[str, Any], *, project_name: str = "") -> str:
    """Render concise Chinese summary for ``v14 judge --brief``."""
    task = judge_report.get("task") if isinstance(judge_report.get("task"), dict) else {}
    events = judge_report.get("events") if isinstance(judge_report.get("events"), dict) else {}
    binding = judge_report.get("v14_binding") if isinstance(judge_report.get("v14_binding"), dict) else {}
    lines = [
        f"=== V14 仿真判读摘要：{project_name} ===",
        f"分析状态：{judge_report.get('analysis_status')} | 任务结论：{task.get('conclusion')}",
    ]
    ev_asc = events.get("ascent") if isinstance(events.get("ascent"), dict) else {}
    ev_desc = events.get("descent") if isinstance(events.get("descent"), dict) else {}
    asc_exit = (ev_asc.get("exit_geometry") or {}).get("time_s") if isinstance(ev_asc.get("exit_geometry"), dict) else None
    desc_exit = (ev_desc.get("whole_vehicle_exit") or {}).get("time_s") if isinstance(ev_desc.get("whole_vehicle_exit"), dict) else None
    if ev_asc:
        steps = ev_asc.get("steps") if isinstance(ev_asc.get("steps"), list) else []
        lines.append(
            f"上楼：确认通过 {ev_asc.get('last_confirmed_step', '-')}/{len(steps) or '-'} 级 | 出口用时={asc_exit} s | 完成={ev_asc.get('completed')}"
        )
    if ev_desc and desc_exit is not None:
        lines.append(
            f"下楼：整车驶出用时={desc_exit} s | 正向有序={ev_desc.get('facing_and_in_order')} | 完整驶出={ev_desc.get('departed_after_entry')}"
        )
    plaus = judge_report.get("plausibility") if isinstance(judge_report.get("plausibility"), dict) else {}
    rep_diag = plaus.get("reported_diagnostics") if isinstance(plaus.get("reported_diagnostics"), dict) else {}
    en_res = (rep_diag.get("energyResidualRatio") or {}).get("value") if isinstance(rep_diag.get("energyResidualRatio"), dict) else None
    if en_res is not None:
        lines.append(f"物理可信与能量：状态={plaus.get('status')} | 能量相对残差={en_res:.3e}")
    if binding.get("csv_path"):
        lines.append(f"轨迹 CSV：{binding['csv_path']}")
    return "\n".join(lines)


def run_v14_judge(project_dir: Path | str, *, recompute: bool = False) -> dict[str, Any]:
    """Single-step V14 ``judge``: returns existing verified ``judge.json`` or recomputes from local CSV."""
    pdir = Path(project_dir)
    judge_path = pdir / "judge.json"
    mo_path = pdir / "model.mo"
    manifest_path = pdir / "manifest.json"
    sysml_path = pdir / "model.sysml"

    if not recompute and judge_path.is_file():
        existing = json.loads(judge_path.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            cur_mo_sha = _sha256_bytes(mo_path.read_bytes()) if mo_path.is_file() else None
            bind = existing.get("v14_binding") if isinstance(existing.get("v14_binding"), dict) else {}
            if cur_mo_sha is None or bind.get("modelica_sha256") == cur_mo_sha:
                return existing

    if not manifest_path.is_file():
        return {"status": "FAIL", "analysis_status": "FAIL", "issues": ["缺少 manifest.json，无法判读轨迹。"]}
    assert_writable_project_dir(pdir)
    rec, csv_path, csv_sha, _ = _locate_local_sim_evidence(pdir)
    if rec is None or csv_path is None or csv_sha is None:
        return {"status": "FAIL", "analysis_status": "FAIL", "issues": ["未找到项目内已核验的轨迹 CSV，请先运行 v14 omc-run 或 v14 simulate。"]}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    try:
        readback = server.read_csv(csv_path, csv_sha, manifest, asym2=False)
    except Exception as exc:
        readback = {"status": "FAIL", "reason": str(exc)}
    compiled = rec.get("compiled") if isinstance(rec.get("compiled"), dict) else {"status": "PASS"}
    sim = rec.get("simulation") if isinstance(rec.get("simulation"), dict) else {"status": "PASS", "csv_path": str(csv_path), "csv_sha256": csv_sha}
    rows, fault = traj.read_rows(csv_path, csv_sha, manifest)
    run_problems = traj.collect_run_problems(manifest, sim, compiled, readback, rows=rows, fault=fault)
    judge_report = traj.interpret(rows, manifest, run_problems)
    judge_report["v14_binding"] = {
        "sysml_sha256": _sha256_bytes(sysml_path.read_bytes()) if sysml_path.is_file() else None,
        "modelica_sha256": _sha256_bytes(mo_path.read_bytes()) if mo_path.is_file() else None,
        "manifest_sha256": _sha256_bytes(manifest_path.read_bytes()),
        "csv_sha256": csv_sha,
        "csv_path": str(csv_path),
        "csv_copy_verified": True,
        "omc_work_dir": rec.get("omc_work_dir"),
        "omc_archive_dir": rec.get("archive_dir"),
        "judged_utc": datetime.now(timezone.utc).isoformat(),
    }
    _atomic_write_text(judge_path, _json_dumps(judge_report))
    return judge_report


__all__ = [
    "V14_OMC_WORK_ROOT",
    "check_v14_sources",
    "classify_generate_tier",
    "confirm_v14_project",
    "format_judge_brief",
    "generate_v14_modelica",
    "parse_v14_project",
    "run_v14_compile",
    "run_v14_judge",
    "run_v14_omc_pipeline",
    "run_v14_readback",
    "run_v14_simulate",
]
