"""V14 Bounded Control-Improvement Loop (S2-B: fixes G7, G9, G10 without touching ``control_loop.py``).

Architecture:
- Does NOT modify or invoke the 3,561-line legacy ``v14_core/control_loop.py`` (G7).
- Combines ``mechanics_diagnostics`` + ``v14_control_rewrite.rewrite_control_sections`` (G9)
  + ``run_v14_omc_pipeline`` + ``v14_diagram.render_diagram_artifacts`` into a strictly bounded
  finite-round loop (default max 3 rounds, bounded by ``执行授权/共享预算.json``).
- Enforces G10 Hard-Bottleneck Early Stop: before round 1 (0 API calls), if mechanics
  diagnostics identifies a geometric wall block or quasi-static torque/friction hard bottleneck
  (without active mechanism mitigation), immediately stops at 0 rounds and recommends geometry/
  hardware edits in Studio instead of burning LLM budget.
- Enforces G10 Anti-Regression ``best_round`` Selection:
    1. Credible (``analysis_status == "PASS"``) AND task completed (``完成`` / ``平地运行完成``)
    2. Credible AND more confirmed steps passed (ascent + descent)
    3. No tip-over AND larger net displacement ``net_x_m`` AND smaller energy residual ratio
    4. NEVER overwrites the baseline with an uncredible (non-PASS) or worse round.
- When a strictly better credible round is found, atomically derives a new immutable version
  ``versions/v{N+1}`` (never overwriting ``versions/v1``), updates the active project artifacts,
  and refreshes the offline 4-view diagrams & Studio requirement verification badges.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from typing import Any, Callable
from uuid import uuid4

from . import V14_MODULES_DIR
from . import design_trajectory as traj
from . import mechanics_diagnostics as mdiag
from .multibody_assembly import (
    CONTROL_GATE_VERSION,
    MULTIBODY_LIBRARIES,
    MULTIBODY_LIBRARIES_WITH_PRIMITIVES,
    MULTIBODY_MODEL_NAME,
    build_multibody_skeleton,
    check_multibody_modelica,
    extract_control_sections,
)
from .multibody_mapping import extract_multibody_mapping
from .source_gate import check_three_way_evaluated_consistency
from .v13_project_cli import cli_cmd
from .v14_budget import inspect_shared_budget
from .v14_control_rewrite import (
    extract_user_control_spec,
    rewrite_control_sections,
)
from .v14_post_sim import detect_manifest_backend, list_v14_versions, run_v14_diagnose
from .v14_project_base import assert_writable_project_dir
from .v14_workflow import check_v14_sources, run_v14_omc_pipeline

IMPROVE_RECORDS_REL_DIR = Path("执行记录") / "控制调参"
IMPROVE_RECEIPT_FILE = "improve_control_receipt.json"
DEFAULT_MAX_ROUNDS = 3
_VERSION_ID_RE = re.compile(r"^v([1-9][0-9]*)$")

OmcRunner = Callable[[Path, int, int], dict[str, Any]]
ViewRefresher = Callable[[Path, dict[str, Any]], dict[str, Any]]


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        "wb", dir=path.parent, delete=False, suffix=".tmp"
    ) as fh:
        fh.write(data)
        tmp_name = fh.name
    try:
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _extract_energy_residual(judge_report: dict[str, Any]) -> float | None:
    cred = judge_report.get("credibility")
    if isinstance(cred, dict):
        er = cred.get("integrated_energy_residual_ratio")
        if isinstance(er, dict):
            v = _finite_float(er.get("value"))
            if v is not None:
                return abs(v)
        v = _finite_float(er)
        if v is not None:
            return abs(v)
    return None


def _extract_net_x(judge_report: dict[str, Any], diag_report: dict[str, Any] | None = None) -> float:
    task = judge_report.get("task") if isinstance(judge_report.get("task"), dict) else {}
    pose = task.get("body_pose") if isinstance(task.get("body_pose"), dict) else {}
    net_x = _finite_float(pose.get("net_x_m"))
    if net_x is not None:
        return net_x
    x_start = _finite_float(pose.get("x_start_m"))
    x_end = _finite_float(pose.get("x_end_m"))
    if x_start is not None and x_end is not None:
        return x_end - x_start
    if isinstance(diag_report, dict):
        sl = diag_report.get("stall_localization") or {}
        p_end = (sl.get("pose_at_end") or {}) if isinstance(sl, dict) else {}
        xe = _finite_float(p_end.get("x_m"))
        if xe is not None:
            return xe
    return 0.0


def _extract_passed_steps(judge_report: dict[str, Any]) -> tuple[int, int, int]:
    task = judge_report.get("task") if isinstance(judge_report.get("task"), dict) else {}
    events = judge_report.get("events") if isinstance(judge_report.get("events"), dict) else {}
    asc = events.get("ascent") if isinstance(events.get("ascent"), dict) else {}
    des = events.get("descent") if isinstance(events.get("descent"), dict) else {}

    asc_passed = task.get("ascent_passed_steps")
    if not isinstance(asc_passed, int):
        asc_passed = asc.get("passed_count") if isinstance(asc.get("passed_count"), int) else int(asc.get("last_confirmed_step") or 0)
    des_passed = task.get("descent_passed_steps")
    if not isinstance(des_passed, int):
        des_passed = des.get("passed_count") if isinstance(des.get("passed_count"), int) else int(des.get("last_confirmed_step") or 0)

    asc_passed = max(0, int(asc_passed))
    des_passed = max(0, int(des_passed))
    return asc_passed, des_passed, asc_passed + des_passed


def _extract_tip_over(judge_report: dict[str, Any]) -> bool:
    task = judge_report.get("task") if isinstance(judge_report.get("task"), dict) else {}
    if isinstance(task.get("tip_over_occurred"), bool):
        return bool(task["tip_over_occurred"])
    events = judge_report.get("events") if isinstance(judge_report.get("events"), dict) else {}
    tip = events.get("tip_over") if isinstance(events.get("tip_over"), dict) else {}
    return bool(tip.get("occurred", False))


def score_simulation_outcome(
    judge_report: dict[str, Any] | None,
    diag_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute the G10 strict anti-regression score for a simulation round.

    Lexicographic ranking priority (highest to lowest):
      1. ``credible``: 1 if ``analysis_status == "PASS"`` else 0
      2. ``completed``: 1 if credible AND ``task.conclusion in ("完成", "平地运行完成")`` else 0
      3. ``passed_steps``: ``ascent_passed + descent_passed`` (only counted when credible; else -1)
      4. ``no_tip_over``: 1 if not tip-over else 0
      5. ``net_x_m``: larger net forward displacement (rounded to 0.1 mm)
      6. ``neg_energy_residual``: smaller energy residual ratio (negated, rounded to 1e-8)
    """
    if not isinstance(judge_report, dict):
        return {
            "credible": 0,
            "completed": 0,
            "analysis_status": "FAIL",
            "task_conclusion": "无判读",
            "ascent_passed": 0,
            "descent_passed": 0,
            "passed_steps": 0,
            "tip_over": True,
            "no_tip_over": 0,
            "net_x_m": 0.0,
            "energy_residual_ratio": None,
            "rank_key": (0, 0, -1, 0, -1e9, -1e9),
        }

    analysis_status = str(judge_report.get("analysis_status") or "FAIL")
    task = judge_report.get("task") if isinstance(judge_report.get("task"), dict) else {}
    conclusion = str(task.get("conclusion") or "")

    credible = 1 if analysis_status == "PASS" else 0
    completed = 1 if (credible == 1 and conclusion in ("完成", "平地运行完成")) else 0
    asc_p, des_p, total_p = _extract_passed_steps(judge_report)
    tip_over = _extract_tip_over(judge_report)
    no_tip_over = 0 if tip_over else 1
    net_x = round(_extract_net_x(judge_report, diag_report), 4)
    energy_res = _extract_energy_residual(judge_report)
    neg_energy = -round(energy_res, 8) if energy_res is not None else -1e9

    rank_key = (
        credible,
        completed,
        total_p if credible == 1 else -1,
        no_tip_over,
        net_x,
        neg_energy,
    )
    return {
        "credible": credible,
        "completed": completed,
        "analysis_status": analysis_status,
        "task_conclusion": conclusion,
        "ascent_passed": asc_p,
        "descent_passed": des_p,
        "passed_steps": total_p,
        "tip_over": tip_over,
        "no_tip_over": no_tip_over,
        "net_x_m": net_x,
        "energy_residual_ratio": energy_res,
        "rank_key": rank_key,
    }


def is_better_round(candidate_score: dict[str, Any], best_score: dict[str, Any]) -> bool:
    """G10 anti-regression guard: an uncredible round can NEVER beat baseline or best_round."""
    if int(candidate_score.get("credible", 0)) != 1:
        return False
    return tuple(candidate_score["rank_key"]) > tuple(best_score["rank_key"])


def detect_hard_bottleneck_early_stop(diag: dict[str, Any] | None) -> tuple[bool, list[str], list[str]]:
    """G10 hard-bottleneck early-stop detector (0-round guard before burning any API call).

    Returns ``(should_early_stop, reasons, engineering_advice)``.
    """
    if not isinstance(diag, dict):
        return False, [], []

    hb = diag.get("hard_bottleneck_assessment") if isinstance(diag.get("hard_bottleneck_assessment"), dict) else {}
    qsc = diag.get("quasi_static_climbing_check") if isinstance(diag.get("quasi_static_climbing_check"), dict) else {}
    mech_diag = diag.get("mechanism_diagnostics") if isinstance(diag.get("mechanism_diagnostics"), dict) else {}
    has_mechs = int(mech_diag.get("count") or 0) > 0
    mech_protected = bool(qsc.get("mechanism_protection_applied"))

    reasons: list[str] = []
    advice: list[str] = []

    if hb.get("early_stop_recommended") is True:
        reasons.append(
            str(hb.get("summary") or "力学诊断判定存在高置信度机械/几何硬瓶颈，建议早停调参。")
        )
    if hb.get("classification") == "likely_mechanical_bottleneck" and not reasons:
        reasons.append(
            str(hb.get("summary") or "力学诊断分类为 likely_mechanical_bottleneck（机械硬瓶颈）。")
        )
    if qsc.get("hard_early_stop_eligible") is True:
        q_sum = str(qsc.get("summary") or "纯固定轮准静态越阶无解（扭矩/摩擦/几何裕量为负）。")
        if q_sum not in reasons:
            reasons.append(q_sum)

    # Explicit geometric wall-block check for fixed-wheel vehicles (h >= R without active mechanisms)
    if not has_mechs and not mech_protected:
        by_wheel = qsc.get("by_wheel") if isinstance(qsc.get("by_wheel"), dict) else {}
        blocked_wheels = [
            wid for wid, item in by_wheel.items()
            if isinstance(item, dict) and item.get("wall_blocked") is True
        ]
        if blocked_wheels:
            msg = f"纯固定轮组 {', '.join(blocked_wheels)} 触发几何必撞立面（stepRise >= radius），仅调控制无法越阶。"
            if msg not in reasons:
                reasons.append(msg)

    if not reasons:
        return False, [], []

    advice.append("请优先在工作台（v14 studio）或规格表中调整物理参数：如增大主轮半径、提高额定扭矩、前移质心或增设主动摆臂/伸缩机构。")
    if qsc.get("load_transfer_hint"):
        advice.append(str(qsc["load_transfer_hint"]))
    for ind in hb.get("indicators") or []:
        if isinstance(ind, dict) and ind.get("detail"):
            advice.append(f"[{ind.get('code', 'BOTTLENECK')}] {ind['detail']}")
    return True, reasons, advice


def _build_diagnostics_feedback(
    *,
    round_index: int,
    max_rounds: int,
    baseline_score: dict[str, Any],
    best_score: dict[str, Any],
    best_round: int,
    latest_diag: dict[str, Any],
    round_history: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble compact, high-signal G9 diagnostics & multi-round memory payload for LLM control rewrite."""
    compact_diag = (
        latest_diag.get("compact_feedback")
        if isinstance(latest_diag.get("compact_feedback"), dict)
        else mdiag.compact_feedback_payload(latest_diag)
    )
    brief = (
        str(latest_diag.get("brief_text"))
        if latest_diag.get("brief_text")
        else mdiag.format_diagnostics_brief(latest_diag)
    )
    return {
        "schema": "v14_improve_control_feedback_v1",
        "current_round": round_index,
        "max_rounds": max_rounds,
        "baseline_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
        "best_so_far": {
            "round": best_round,
            "metrics": {k: v for k, v in best_score.items() if k != "rank_key"},
        },
        "latest_diagnostics_compact": compact_diag,
        "latest_diagnostics_brief": brief[:4000],
        "round_history": list(round_history),
        "tuning_rules": [
            "只能修改 V13_AI_CONTROL_VARS 与 V13_AI_CONTROL_EQUATIONS 两个控制区段，严禁改动物理骨架参数或方程。",
            "务必结合上方定量力学诊断（卡阶位置、轮组受力/打滑/扭矩饱和、离地弹跳、俯仰几何因果、活动机构行程与相位）做针对性改进。",
            "严禁重复 round_history 中已经证明失败或退步的控制策略。",
            "保证数值平滑与物理可信度（使用 noEvent/平滑限幅，避免高频 chattering、大压入比或能量残差超限）。",
        ],
    }


def _library_entries(*, uses_primitives: bool) -> list[dict[str, str]]:
    files = list(MULTIBODY_LIBRARIES_WITH_PRIMITIVES if uses_primitives else MULTIBODY_LIBRARIES)
    out: list[dict[str, str]] = []
    for fname in files:
        fpath = V14_MODULES_DIR / fname
        out.append({"filename": fname, "sha256": _sha256_bytes(fpath.read_bytes())})
    return out


def _default_view_refresher(project_dir: Path, judge_report: dict[str, Any]) -> dict[str, Any]:
    """Refresh all 4 SysML SVG views, ``preview.html``, and ``diagram.drawio`` with new judge badges."""
    import v14_diagram
    from v14_sysml import SpecAudit, extract_ir, parse_sysml

    sysml_text = (project_dir / "model.sysml").read_text(encoding="utf-8-sig")
    ir = extract_ir(parse_sysml(sysml_text))
    audit_dict = _read_json(project_dir / "spec_audit.json")
    audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
    overrides = project_dir / "layout_overrides.json"
    report = v14_diagram.render_diagram_artifacts(
        ir,
        sysml_text,
        project_dir,
        audit=audit_obj,
        layout_overrides_path=overrides if overrides.is_file() else None,
        judge_report=judge_report,
        write_model_files=False,
    )
    return {
        "refreshed": True,
        "all_views_passed": bool(report.get("all_views_passed")),
        "views_dir": str(project_dir / "views"),
        "preview_html": str(project_dir / "preview.html"),
    }


def _copy_verified_tree_file(src: Path, dst: Path) -> dict[str, Any]:
    src_sha = _sha256_file(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=dst.parent, delete=False, suffix=".copytmp") as fh:
        tmp_path = Path(fh.name)
    try:
        shutil.copy2(src, tmp_path)
        dst_sha = _sha256_file(tmp_path)
        if dst_sha != src_sha:
            raise RuntimeError(f"复制最佳轮产物后 SHA-256 校验失败：{dst.name}")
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


def _commit_best_round_version(
    *,
    pdir: Path,
    run_tag: str,
    best_round_idx: int,
    best_mo: str,
    best_manifest: dict[str, Any],
    best_judge: dict[str, Any],
    best_omc_receipt: dict[str, Any],
    best_rewrite_summary: dict[str, Any],
    best_score: dict[str, Any],
    baseline_score: dict[str, Any],
    round_records: list[dict[str, Any]],
    sysml_text: str,
    audit_dict: dict[str, Any] | None,
    derived_design: dict[str, Any],
    gate_3: dict[str, Any],
    gate_4: dict[str, Any],
    sysml_bytes: bytes | None = None,
    audit_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Derive a brand-new immutable ``versions/v{N+1}`` for the winning control round."""
    versions_root = pdir / "versions"
    versions_root.mkdir(parents=True, exist_ok=True)
    existing_vers = list_v14_versions(pdir)
    if existing_vers:
        latest_num = int(existing_vers[-1][1:])
        parent_version = f"v{latest_num}"
        next_num = latest_num + 1
    else:
        # Ensure baseline is preserved as v1 before deriving v2!
        v1_dir = versions_root / "v1"
        v1_dir.mkdir(parents=True, exist_ok=True)
        for fname in (
            "model.sysml",
            "spec_audit.json",
            "derived_design.json",
            "manifest.json",
            "model.mo",
            "judge.json",
            "omc_run_receipt.json",
            "confirm_receipt.json",
        ):
            src = pdir / fname
            if src.is_file() and not (v1_dir / fname).is_file():
                shutil.copy2(src, v1_dir / fname)
        parent_version = "v1"
        next_num = 2

    new_version_id = f"v{next_num}"
    target_vdir = versions_root / new_version_id
    target_vdir.mkdir(parents=True, exist_ok=True)

    # Copy best round's CSV & logs into project-local omc_runs/<improve-tag>/ so project stays 100% self-contained
    proj_archive_dir = pdir / "omc_runs" / f"improve-{run_tag}-r{best_round_idx:02d}"
    proj_archive_dir.mkdir(parents=True, exist_ok=True)

    committed_judge = deepcopy(best_judge)
    committed_receipt = deepcopy(best_omc_receipt)
    copied_map: dict[str, Any] = {}

    src_csv_raw = (
        (best_judge.get("v14_binding") or {}).get("csv_path")
        or best_omc_receipt.get("csv_path")
    )
    if isinstance(src_csv_raw, str) and Path(src_csv_raw).is_file():
        src_csv = Path(src_csv_raw)
        dst_csv = proj_archive_dir / src_csv.name
        info = _copy_verified_tree_file(src_csv, dst_csv)
        copied_map[dst_csv.name] = info
        if isinstance(committed_judge.get("v14_binding"), dict):
            committed_judge["v14_binding"]["csv_path"] = str(dst_csv)
            committed_judge["v14_binding"]["csv_sha256"] = info["sha256"]
            committed_judge["v14_binding"]["csv_copy_verified"] = True
            committed_judge["v14_binding"]["omc_archive_dir"] = str(proj_archive_dir)
        committed_receipt["csv_path"] = str(dst_csv)
        committed_receipt["csv_sha256"] = info["sha256"]
        committed_receipt["csv_copy_verified"] = True
        committed_receipt["archive_dir"] = str(proj_archive_dir)

    src_arch_raw = best_omc_receipt.get("archive_dir")
    if isinstance(src_arch_raw, str) and Path(src_arch_raw).is_dir():
        for aux_name in (
            "compile.stdout.log",
            "compile.stderr.log",
            "simulation.stdout.log",
            "simulation.stderr.log",
            "build.mos",
            "model_init.xml",
            "omc_logs_summary.json",
        ):
            src_aux = Path(src_arch_raw) / aux_name
            if src_aux.is_file():
                dst_aux = proj_archive_dir / aux_name
                copied_map[aux_name] = _copy_verified_tree_file(src_aux, dst_aux)
        if (proj_archive_dir / "omc_logs_summary.json").is_file():
            committed_receipt["logs_summary_path"] = str(proj_archive_dir / "omc_logs_summary.json")
            if isinstance(committed_judge.get("v14_binding"), dict):
                committed_judge["v14_binding"]["logs_summary_path"] = str(proj_archive_dir / "omc_logs_summary.json")

    if copied_map:
        committed_receipt["copied_artifacts"] = copied_map

    design_text = _json_dumps(derived_design)
    manifest_text = _json_dumps(best_manifest)
    eff_sysml_bytes = sysml_bytes if sysml_bytes is not None else sysml_text.encode("utf-8")
    eff_audit_bytes = (
        audit_bytes
        if audit_bytes is not None
        else (_json_dumps(audit_dict).encode("utf-8") if audit_dict is not None else None)
    )

    hashes = {
        "sysml_sha256": _sha256_bytes(eff_sysml_bytes),
        "modelica_sha256": _sha256_text(best_mo),
        "derived_design_sha256": _sha256_text(design_text),
        "manifest_sha256": _sha256_text(manifest_text),
    }
    if eff_audit_bytes is not None:
        hashes["spec_audit_sha256"] = _sha256_bytes(eff_audit_bytes)

    if isinstance(committed_judge.get("v14_binding"), dict):
        committed_judge["v14_binding"]["sysml_sha256"] = hashes["sysml_sha256"]
        committed_judge["v14_binding"]["modelica_sha256"] = hashes["modelica_sha256"]
        committed_judge["v14_binding"]["manifest_sha256"] = hashes["manifest_sha256"]

    committed_receipt["judge_path"] = str(pdir / "judge.json")

    version_meta = {
        "version_id": new_version_id,
        "parent_version": parent_version,
        "parent_sysml_sha256": hashes["sysml_sha256"],
        "backend": "V13MultiBody",
        "sync_mode": "improve_control",
        "control_rewritten": True,
        "control_rewrite": best_rewrite_summary,
        "improve_control": {
            "run_tag": run_tag,
            "best_round": best_round_idx,
            "baseline_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
            "best_metrics": {k: v for k, v in best_score.items() if k != "rank_key"},
            "rounds_evaluated": len(round_records),
        },
        "derived_new_version": True,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "hashes": hashes,
        "changes_from_parent": [],
        "deviations_from_v1": [],
        "gates": {
            "syntax": {"status": "PASS"},
            "semantic_and_orphan": {"status": "PASS"},
            "three_way_consistency": {
                "status": "PASS",
                "checked_count": gate_3.get("checked_count", 0),
            },
            "control_gate": {
                "status": "PASS",
                "gate_version": gate_4.get("gate_version", CONTROL_GATE_VERSION),
            },
        },
    }

    judge_text = _json_dumps(committed_judge)
    receipt_text = _json_dumps(committed_receipt)
    meta_text = _json_dumps(version_meta)

    # Write into immutable target version directory (preserve exact raw bytes for SysML/audit!)
    _atomic_write_bytes(target_vdir / "model.sysml", eff_sysml_bytes)
    if eff_audit_bytes is not None:
        _atomic_write_bytes(target_vdir / "spec_audit.json", eff_audit_bytes)
    _atomic_write_text(target_vdir / "derived_design.json", design_text)
    _atomic_write_text(target_vdir / "manifest.json", manifest_text)
    _atomic_write_text(target_vdir / "model.mo", best_mo)
    _atomic_write_text(target_vdir / "judge.json", judge_text)
    _atomic_write_text(target_vdir / "omc_run_receipt.json", receipt_text)
    _atomic_write_text(target_vdir / "version_meta.json", meta_text)

    # Write archive copies
    _atomic_write_text(proj_archive_dir / "judge.json", judge_text)
    _atomic_write_text(proj_archive_dir / "omc_run_receipt.json", receipt_text)

    # Atomically update active project root (NEVER touches versions/v1!)
    _atomic_write_text(pdir / "derived_design.json", design_text)
    _atomic_write_text(pdir / "manifest.json", manifest_text)
    _atomic_write_text(pdir / "model.mo", best_mo)
    _atomic_write_text(pdir / "judge.json", judge_text)
    _atomic_write_text(pdir / "omc_run_receipt.json", receipt_text)
    _atomic_write_text(pdir / "active_version.json", meta_text)

    last_synced = pdir / ".studio_last_synced"
    last_synced.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(last_synced / "model.sysml", eff_sysml_bytes)
    if eff_audit_bytes is not None:
        _atomic_write_bytes(last_synced / "spec_audit.json", eff_audit_bytes)
    _atomic_write_text(last_synced / "version_meta.json", meta_text)

    return {
        "version_id": new_version_id,
        "parent_version": parent_version,
        "version_dir": str(target_vdir),
        "archive_dir": str(proj_archive_dir),
        "hashes": hashes,
        "committed_judge": committed_judge,
        "committed_receipt": committed_receipt,
    }


def run_v14_improve_control(
    project_dir: Path | str,
    *,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    no_primitives: bool = False,
    run_initial: bool = False,
    refresh_views: bool = True,
    compile_timeout_s: int = 300,
    sim_timeout_s: int = 300,
    llm_caller: Callable[..., bytes] | None = None,
    omc_runner: OmcRunner | None = None,
    view_refresher: ViewRefresher | None = None,
) -> dict[str, Any]:
    """Run V14 bounded control-improvement loop (max 3 rounds, G7 + G9 + G10).

    - Uses ``mechanics_diagnostics`` + ``v14_control_rewrite.rewrite_control_sections`` (zero
      dependency on legacy ``control_loop.py``).
    - 0-round early stop on hard geometric/quasi-static mechanical bottlenecks (0 API calls).
    - Strict anti-regression ``best_round`` selection; never overwrites baseline with uncredible
      or worse rounds.
    - Derives ``versions/v{N+1}`` and refreshes 4-view Studio verification diagrams when improved.
    """
    from v14_sysml import SpecAudit, extract_ir, parse_sysml
    from v14_sysml.sync_engine import ir_to_derived_design

    pdir = assert_writable_project_dir(Path(project_dir))
    if not pdir.is_dir():
        return {"status": "FAIL", "issues": [f"未找到项目目录：{pdir}"]}

    if max_rounds < 1 or max_rounds > 10:
        return {"status": "FAIL", "issues": [f"max_rounds 须在 1..10 之间（收到 {max_rounds}）。"]}

    sysml_path = pdir / "model.sysml"
    mo_path = pdir / "model.mo"
    manifest_path = pdir / "manifest.json"
    audit_path = pdir / "spec_audit.json"

    if not sysml_path.is_file() or not mo_path.is_file() or not manifest_path.is_file():
        return {
            "status": "FAIL",
            "issues": ["缺少 model.sysml、model.mo 或 manifest.json，请先完成 confirm 与 generate/sync。"],
        }

    manifest = _read_json(manifest_path) or {}
    backend = detect_manifest_backend(manifest)
    if backend != "V13MultiBody":
        return {
            "status": "FAIL",
            "stage": "backend_check",
            "backend": backend,
            "issues": [
                f"improve-control 仅支持通用多体模型（V13MultiBody），当前项目为固定平面车（{backend}）。"
                f"如需改车请运行 `{cli_cmd()} studio \"{pdir.name}\"` 修改物理参数或切换至多体后端。"
            ],
        }

    src_check = check_v14_sources(pdir)
    if src_check.get("status") != "PASS":
        return {
            "status": "FAIL",
            "stage": "check_sources",
            "issues": list(src_check.get("issues") or ["前置源码一致性检查未通过。"]),
            "source_check": src_check,
        }

    eff_omc_runner: OmcRunner = omc_runner or (
        lambda target_dir, c_to, s_to: run_v14_omc_pipeline(
            target_dir, timeout_compile_s=c_to, timeout_sim_s=s_to
        )
    )
    eff_view_refresher: ViewRefresher = view_refresher or _default_view_refresher

    sysml_bytes = sysml_path.read_bytes()
    sysml_text = sysml_path.read_text(encoding="utf-8-sig")
    baseline_mo_bytes = mo_path.read_bytes()
    baseline_mo_text = mo_path.read_text(encoding="utf-8-sig")
    baseline_mo_sha = _sha256_bytes(baseline_mo_bytes)
    audit_bytes = audit_path.read_bytes() if audit_path.is_file() else None
    audit_dict = _read_json(audit_path)
    audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
    ir = extract_ir(parse_sysml(sysml_text))
    base_design = _read_json(pdir / "derived_design.json") or _read_json(pdir / "确认设计.json")
    derived_design = ir_to_derived_design(ir, audit_obj, base_design=base_design)

    active_meta = _read_json(pdir / "active_version.json") or {}
    baseline_version = str(active_meta.get("version_id") or (list_v14_versions(pdir)[-1] if list_v14_versions(pdir) else "v1"))

    # Step 1: Ensure baseline simulation & judge exist for current model.mo
    judge_path = pdir / "judge.json"
    baseline_judge = _read_json(judge_path)
    judge_matches = bool(
        isinstance(baseline_judge, dict)
        and isinstance(baseline_judge.get("v14_binding"), dict)
        and baseline_judge["v14_binding"].get("modelica_sha256") == baseline_mo_sha
    )
    if not judge_matches:
        if not run_initial:
            return {
                "status": "FAIL",
                "stage": "baseline_missing",
                "issues": [
                    f"当前 model.mo 尚无对应的基线仿真结果（judge.json）。"
                    f"请先运行 `{cli_cmd()} omc-run \"{pdir.name}\"`，或附加 `--run-initial` 自动先跑第 0 轮基线仿真。"
                ],
            }
        init_rec = eff_omc_runner(pdir, compile_timeout_s, sim_timeout_s)
        if init_rec.get("status") != "PASS":
            return {
                "status": "FAIL",
                "stage": "baseline_omc_run",
                "baseline_omc_receipt": init_rec,
                "issues": list(init_rec.get("issues") or ["第 0 轮基线仿真失败，无法启动控制闭环。"]),
            }
        baseline_judge = _read_json(judge_path)
        if baseline_judge is None:
            return {"status": "FAIL", "stage": "baseline_omc_run", "issues": ["第 0 轮基线仿真未产出 judge.json。"]}

    assert baseline_judge is not None

    # Step 2: Baseline mechanics diagnostics (pure read-only, 0 API calls)
    baseline_diag = run_v14_diagnose(pdir, save=False)
    baseline_score = score_simulation_outcome(baseline_judge, baseline_diag)

    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_tag = f"{run_stamp}-{uuid4().hex[:6]}"
    records_dir = pdir / IMPROVE_RECORDS_REL_DIR
    records_dir.mkdir(parents=True, exist_ok=True)

    def _persist_receipt(payload: dict[str, Any]) -> dict[str, Any]:
        ev_path = records_dir / f"调参汇总-{run_tag}.json"
        payload["evidence_path"] = str(ev_path)
        _atomic_write_text(ev_path, _json_dumps(payload))
        _atomic_write_text(pdir / IMPROVE_RECEIPT_FILE, _json_dumps(payload))
        return payload

    # Step 2a: If baseline already credible & task completed -> 0-round early stop!
    if baseline_score["credible"] == 1 and baseline_score["completed"] == 1:
        return _persist_receipt({
            "schema": "v14_improve_control_receipt_v1",
            "status": "already_completed",
            "stop_reason": "baseline_already_completed",
            "run_tag": run_tag,
            "project": pdir.name,
            "baseline_version": baseline_version,
            "best_version": baseline_version,
            "best_round": 0,
            "improved": False,
            "rounds_executed": 0,
            "max_rounds": max_rounds,
            "api_calls_used": 0,
            "baseline_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
            "best_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
            "hard_bottleneck_early_stop": False,
            "rounds": [],
            "views_refreshed": False,
            "message": f"当前基线 {baseline_version} 已经可信且完成任务（PASS · {baseline_score['task_conclusion']}），无需发起付费控制调参。",
            "created_utc": datetime.now(timezone.utc).isoformat(),
        })

    # Step 2b: G10 Hard-Bottleneck Early Stop (0 rounds, 0 API calls!)
    hard_stop, hard_reasons, hard_advice = detect_hard_bottleneck_early_stop(baseline_diag)
    if hard_stop:
        return _persist_receipt({
            "schema": "v14_improve_control_receipt_v1",
            "status": "hard_bottleneck_early_stop",
            "stop_reason": "hard_mechanical_bottleneck",
            "run_tag": run_tag,
            "project": pdir.name,
            "baseline_version": baseline_version,
            "best_version": baseline_version,
            "best_round": 0,
            "improved": False,
            "rounds_executed": 0,
            "max_rounds": max_rounds,
            "api_calls_used": 0,
            "baseline_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
            "best_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
            "hard_bottleneck_early_stop": True,
            "hard_bottleneck_reasons": hard_reasons,
            "engineering_advice": hard_advice,
            "baseline_diagnostics_summary": (baseline_diag.get("hard_bottleneck_assessment") or {}).get("summary"),
            "rounds": [],
            "views_refreshed": False,
            "message": "第 0 轮力学诊断判定为几何/准静态机械硬瓶颈，已直接早停（0 轮、0 API 费用），基线未被改动。",
            "created_utc": datetime.now(timezone.utc).isoformat(),
        })

    # Step 3: Shared budget precheck (G8 + G13)
    cur_sysml_sha = _sha256_bytes(sysml_bytes)
    budget_info = inspect_shared_budget(pdir, current_sysml_sha256=cur_sysml_sha, auto_release_unsent=True)
    if not budget_info.get("authorized"):
        return _persist_receipt({
            "schema": "v14_improve_control_receipt_v1",
            "status": "budget_blocked",
            "stop_reason": str(budget_info.get("status") or "budget_blocked"),
            "run_tag": run_tag,
            "project": pdir.name,
            "baseline_version": baseline_version,
            "best_version": baseline_version,
            "best_round": 0,
            "improved": False,
            "rounds_executed": 0,
            "max_rounds": max_rounds,
            "api_calls_used": 0,
            "baseline_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
            "best_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
            "budget_status": {k: v for k, v in budget_info.items() if k != "budget"},
            "hard_bottleneck_early_stop": False,
            "rounds": [],
            "views_refreshed": False,
            "issues": [str(budget_info.get("message") or "共享预算未就绪或存在未明槽位，已阻止出站 API 调用。")],
            "message": str(budget_info.get("message") or "共享预算阻断。"),
            "created_utc": datetime.now(timezone.utc).isoformat(),
        })

    budget_doc = budget_info["budget"]
    per_action_cap = int(budget_doc.get("每动作纠错次数", DEFAULT_MAX_ROUNDS))
    effective_max_rounds = max(1, min(int(max_rounds), max(1, per_action_cap)))

    # Prepare immutable physics skeleton & user control strategy once (physics NEVER changes!)
    eff_policy = manifest.get("servo_gain_policy") or "user_then_default"
    requirements = extract_multibody_mapping(derived_design, servo_gain_policy=eff_policy)
    eff_model_name = str(manifest.get("model_name") or MULTIBODY_MODEL_NAME)
    skeleton_mo = build_multibody_skeleton(requirements, model_name=eff_model_name)
    user_ctrl_spec = extract_user_control_spec(audit_dict, derived_design=derived_design)

    try:
        cur_prev_vars, cur_prev_eqs = extract_control_sections(baseline_mo_text)
    except ValueError:
        cur_prev_vars, cur_prev_eqs = "", ""

    # Track best round strictly against baseline (anti-regression!)
    best_round_idx = 0
    best_score = baseline_score
    best_mo: str | None = None
    best_manifest: dict[str, Any] | None = None
    best_judge: dict[str, Any] | None = None
    best_omc_receipt: dict[str, Any] | None = None
    best_rewrite_summary: dict[str, Any] | None = None
    best_gate_3: dict[str, Any] | None = None
    best_gate_4: dict[str, Any] | None = None

    latest_diag = baseline_diag
    round_records: list[dict[str, Any]] = []
    round_history_for_prompt: list[dict[str, Any]] = []
    total_api_calls = 0
    stop_reason = "max_rounds_reached"

    # Step 4: Bounded control-improvement rounds (Round 1 .. effective_max_rounds)
    for round_idx in range(1, effective_max_rounds + 1):
        # Re-check shared budget before every round
        pre_b = inspect_shared_budget(pdir, current_sysml_sha256=cur_sysml_sha, auto_release_unsent=True)
        if not pre_b.get("authorized"):
            stop_reason = str(pre_b.get("status") or "budget_exhausted")
            round_records.append({
                "round": round_idx,
                "status": "stopped_budget",
                "reason": str(pre_b.get("message") or "共享预算不足或存在未明槽位"),
            })
            break

        diag_feedback = _build_diagnostics_feedback(
            round_index=round_idx,
            max_rounds=effective_max_rounds,
            baseline_score=baseline_score,
            best_score=best_score,
            best_round=best_round_idx,
            latest_diag=latest_diag,
            round_history=round_history_for_prompt,
        )

        rw_res = rewrite_control_sections(
            pdir,
            sysml_text=sysml_text,
            audit=audit_dict,
            requirements=requirements,
            skeleton_mo=skeleton_mo,
            model_name=eff_model_name,
            structure_diff={
                "mode": "improve_control",
                "round": round_idx,
                "max_rounds": effective_max_rounds,
                "physics_skeleton_locked": True,
            },
            previous_control_vars=cur_prev_vars,
            previous_control_equations=cur_prev_eqs,
            user_control_spec=user_ctrl_spec,
            diagnostics_feedback=diag_feedback,
            llm_caller=llm_caller,
            use_primitives=not no_primitives,
        )
        total_api_calls += int(rw_res.attempts or 0)

        if rw_res.status != "ok" or rw_res.assembled_mo is None:
            rec_item = {
                "round": round_idx,
                "status": rw_res.status,
                "api_attempts": rw_res.attempts,
                "repairs_used": rw_res.repairs_used,
                "strategy_summary": rw_res.strategy_summary,
                "issues": list(rw_res.issues),
                "improved_over_best": False,
                "rewrite_evidence_path": rw_res.evidence_path,
            }
            round_records.append(rec_item)
            round_history_for_prompt.append({
                "round": round_idx,
                "status": rw_res.status,
                "strategy_summary": rw_res.strategy_summary,
                "failure_reason": "; ".join(rw_res.issues[:3]) if rw_res.issues else rw_res.message,
            })
            if rw_res.status in ("budget_exhausted", "budget_blocked", "unresolved_slot"):
                stop_reason = rw_res.status
                break
            continue

        cand_mo = rw_res.assembled_mo
        uses_primitives = "V13ControlPrimitives." in cand_mo
        gate_4 = dict(rw_res.control_gate)
        if gate_4.get("status") != "PASS":
            gate_4 = check_multibody_modelica(
                cand_mo,
                requirements,
                model_name=eff_model_name,
                allow_primitives=(uses_primitives and not no_primitives),
                gate_version=CONTROL_GATE_VERSION,
            )

        cand_rewrite_summary = {
            "round": round_idx,
            "model": rw_res.model,
            "attempts": rw_res.attempts,
            "repairs_used": rw_res.repairs_used,
            "max_repairs": rw_res.max_repairs,
            "strategy_summary": rw_res.strategy_summary,
            "evidence_path": rw_res.evidence_path,
            "usage": rw_res.usage,
        }
        cand_manifest = deepcopy(requirements)
        cand_manifest["model_name"] = eff_model_name
        cand_manifest["sysml_sha256"] = cur_sysml_sha
        cand_manifest["modelica_sha256"] = _sha256_text(cand_mo)
        cand_manifest["design_sha256"] = _sha256_text(_json_dumps(derived_design))
        cand_manifest["component_manifest"] = {
            "library_kind": "v13_multibody",
            "authority_mode": "v14_improve_control_loop",
            "libraries": _library_entries(uses_primitives=uses_primitives),
            "library_sha256": _sha256_bytes((V14_MODULES_DIR / "V13MultiBody.mo").read_bytes()),
            "modelica_skeleton_sha256": _sha256_text(skeleton_mo),
            "control_gate_version": gate_4.get("gate_version", CONTROL_GATE_VERSION),
            "control_rewrite": cand_rewrite_summary,
        }

        # Verify 3-way evaluated consistency on candidate model before launching OMC
        gate_3 = check_three_way_evaluated_consistency(
            sysml_text,
            derived_design,
            cand_mo,
            requirements=cand_manifest,
            audit=audit_dict,
        )
        if gate_3.get("status") != "PASS" or gate_4.get("status") != "PASS":
            g_issues = list(gate_3.get("issues") or []) + list(gate_4.get("issues") or [])
            round_records.append({
                "round": round_idx,
                "status": "gate_failed",
                "api_attempts": rw_res.attempts,
                "strategy_summary": rw_res.strategy_summary,
                "issues": g_issues,
                "improved_over_best": False,
            })
            round_history_for_prompt.append({
                "round": round_idx,
                "status": "gate_failed",
                "strategy_summary": rw_res.strategy_summary,
                "failure_reason": "; ".join(g_issues[:3]),
            })
            continue

        # Stage isolated trial directory (NEVER touches root model.mo / judge.json / versions/vN!)
        round_dir = records_dir / f"run-{run_tag}" / f"round-{round_idx:02d}"
        round_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(round_dir / "model.sysml", sysml_bytes)
        if audit_bytes is not None:
            _atomic_write_bytes(round_dir / "spec_audit.json", audit_bytes)
        elif audit_dict is not None:
            _atomic_write_text(round_dir / "spec_audit.json", _json_dumps(audit_dict))
        _atomic_write_text(round_dir / "derived_design.json", _json_dumps(derived_design))
        _atomic_write_text(round_dir / "manifest.json", _json_dumps(cand_manifest))
        _atomic_write_text(round_dir / "model.mo", cand_mo)

        # Compile + simulate + readback + judge candidate in isolated trial directory
        omc_rec = eff_omc_runner(round_dir, compile_timeout_s, sim_timeout_s)
        cand_judge = _read_json(round_dir / "judge.json")

        if omc_rec.get("status") != "PASS" or cand_judge is None:
            fail_issues = list(omc_rec.get("issues") or ["候选控制代码 OMC 编译或仿真失败。"])
            round_records.append({
                "round": round_idx,
                "status": "omc_failed",
                "omc_stage": omc_rec.get("stage"),
                "api_attempts": rw_res.attempts,
                "strategy_summary": rw_res.strategy_summary,
                "issues": fail_issues,
                "improved_over_best": False,
                "round_dir": str(round_dir),
            })
            round_history_for_prompt.append({
                "round": round_idx,
                "status": f"omc_failed({omc_rec.get('stage')})",
                "strategy_summary": rw_res.strategy_summary,
                "failure_reason": "; ".join(str(x) for x in fail_issues[:3]),
            })
            continue

        # Diagnose candidate run
        try:
            cand_diag = run_v14_diagnose(round_dir, save=True)
        except Exception as exc:
            cand_diag = None
            diag_err = str(exc)
        else:
            diag_err = None

        cand_score = score_simulation_outcome(cand_judge, cand_diag)
        improved_now = is_better_round(cand_score, best_score)

        # Always keep the latest control sections for prompt reference (prefer best if improved, else latest valid)
        try:
            cand_vars, cand_eqs = extract_control_sections(cand_mo)
        except ValueError:
            cand_vars, cand_eqs = cur_prev_vars, cur_prev_eqs

        if improved_now:
            best_round_idx = round_idx
            best_score = cand_score
            best_mo = cand_mo
            best_manifest = cand_manifest
            best_judge = cand_judge
            best_omc_receipt = omc_rec
            best_rewrite_summary = cand_rewrite_summary
            best_gate_3 = gate_3
            best_gate_4 = gate_4
            cur_prev_vars, cur_prev_eqs = cand_vars, cand_eqs
            if cand_diag is not None:
                latest_diag = cand_diag
        else:
            # Do NOT replace best_round; only feed latest diagnostics if credible so AI sees what happened
            if cand_diag is not None:
                latest_diag = cand_diag

        round_rec_summary = {
            "round": round_idx,
            "status": "evaluated",
            "api_attempts": rw_res.attempts,
            "repairs_used": rw_res.repairs_used,
            "strategy_summary": rw_res.strategy_summary,
            "metrics": {k: v for k, v in cand_score.items() if k != "rank_key"},
            "improved_over_best": improved_now,
            "round_dir": str(round_dir),
            "omc_compile_s": omc_rec.get("compile_duration_s"),
            "omc_simulate_s": omc_rec.get("simulate_duration_s"),
            "diagnosis_summary": (
                (cand_diag.get("hard_bottleneck_assessment") or {}).get("summary")
                if isinstance(cand_diag, dict)
                else diag_err
            ),
            "rewrite_evidence_path": rw_res.evidence_path,
        }
        round_records.append(round_rec_summary)
        round_history_for_prompt.append({
            "round": round_idx,
            "strategy_summary": rw_res.strategy_summary,
            "metrics": round_rec_summary["metrics"],
            "improved_over_best": improved_now,
            "diagnosis_summary": round_rec_summary["diagnosis_summary"],
        })

        # Early stop #1: achieved credible task completion!
        if cand_score["credible"] == 1 and cand_score["completed"] == 1:
            stop_reason = "task_completed"
            break

        # Early stop #2: mid-loop hard bottleneck discovered
        mid_hard, mid_reasons, _ = detect_hard_bottleneck_early_stop(cand_diag)
        if mid_hard:
            stop_reason = "hard_mechanical_bottleneck_mid_loop"
            round_records[-1]["hard_bottleneck_reasons"] = mid_reasons
            break

    # Step 5: Commit best round ONLY if strictly better than baseline (G10 anti-regression!)
    improved_overall = best_round_idx > 0 and best_mo is not None and best_manifest is not None and best_judge is not None and best_omc_receipt is not None
    committed_info: dict[str, Any] | None = None
    view_refresh_info: dict[str, Any] | None = None
    best_version = baseline_version

    if improved_overall:
        committed_info = _commit_best_round_version(
            pdir=pdir,
            run_tag=run_tag,
            best_round_idx=best_round_idx,
            best_mo=best_mo,  # type: ignore[arg-type]
            best_manifest=best_manifest,  # type: ignore[arg-type]
            best_judge=best_judge,  # type: ignore[arg-type]
            best_omc_receipt=best_omc_receipt,  # type: ignore[arg-type]
            best_rewrite_summary=best_rewrite_summary or {},
            best_score=best_score,
            baseline_score=baseline_score,
            round_records=round_records,
            sysml_text=sysml_text,
            audit_dict=audit_dict,
            derived_design=derived_design,
            gate_3=best_gate_3 or {},
            gate_4=best_gate_4 or {},
            sysml_bytes=sysml_bytes,
            audit_bytes=audit_bytes,
        )
        best_version = committed_info["version_id"]
        if refresh_views:
            try:
                view_refresh_info = eff_view_refresher(pdir, committed_info["committed_judge"])
            except Exception as exc:
                view_refresh_info = {"refreshed": False, "error": str(exc)}

    final_budget = inspect_shared_budget(pdir, current_sysml_sha256=cur_sysml_sha, auto_release_unsent=False)
    status_code = "PASS" if (best_score["credible"] == 1 and best_score["completed"] == 1) else (
        "IMPROVED" if improved_overall else "NO_IMPROVEMENT"
    )
    if improved_overall:
        msg = (
            f"控制闭环共执行 {len(round_records)} 轮（API {total_api_calls} 次），"
            f"保留最佳轮 Round #{best_round_idx} 并派生 {best_version}（"
            f"{best_score['analysis_status']} · {best_score['task_conclusion']}，"
            f"通过台阶 {best_score['passed_steps']}，净位移 {best_score['net_x_m']:.3f} m）。"
        )
    else:
        msg = (
            f"控制闭环共执行 {len(round_records)} 轮（API {total_api_calls} 次），"
            f"未找到严格优于基线 {baseline_version} 的可信控制方案；已按防退步规则原样保留基线未覆盖（stop_reason={stop_reason}）。"
        )

    return _persist_receipt({
        "schema": "v14_improve_control_receipt_v1",
        "status": status_code,
        "stop_reason": stop_reason,
        "run_tag": run_tag,
        "project": pdir.name,
        "baseline_version": baseline_version,
        "best_version": best_version,
        "best_round": best_round_idx,
        "improved": improved_overall,
        "baseline_preserved": not improved_overall,
        "rounds_executed": len(round_records),
        "max_rounds": effective_max_rounds,
        "api_calls_used": total_api_calls,
        "baseline_metrics": {k: v for k, v in baseline_score.items() if k != "rank_key"},
        "best_metrics": {k: v for k, v in best_score.items() if k != "rank_key"},
        "hard_bottleneck_early_stop": False,
        "rounds": round_records,
        "committed": (
            {
                "version_id": committed_info["version_id"],
                "parent_version": committed_info["parent_version"],
                "version_dir": committed_info["version_dir"],
                "archive_dir": committed_info["archive_dir"],
                "hashes": committed_info["hashes"],
            }
            if committed_info is not None
            else None
        ),
        "views_refreshed": bool(view_refresh_info and view_refresh_info.get("refreshed")),
        "view_refresh": view_refresh_info,
        "usage": final_budget.get("usage"),
        "message": msg,
        "created_utc": datetime.now(timezone.utc).isoformat(),
    })


def format_improve_control_brief(receipt: dict[str, Any]) -> str:
    """Format a concise Chinese terminal summary of ``v14 improve-control`` results."""
    lines = [
        f"=== V14 受控控制闭环汇总：{receipt.get('project', '')} ===",
        f"终态：{receipt.get('status')} | 停止原因：{receipt.get('stop_reason')} | "
        f"轮次：{receipt.get('rounds_executed', 0)}/{receipt.get('max_rounds', 3)} | "
        f"API 调用：{receipt.get('api_calls_used', 0)} 次",
        f"版本变化：{receipt.get('baseline_version')} -> {receipt.get('best_version')} "
        f"（最佳轮：Round #{receipt.get('best_round', 0)}，{'已派生新版本' if receipt.get('improved') else '原样保留基线未覆盖'}）",
    ]
    bm = receipt.get("baseline_metrics") or {}
    wm = receipt.get("best_metrics") or {}
    lines.append(
        f"基线指标：{bm.get('analysis_status')} · {bm.get('task_conclusion')} | "
        f"通过台阶={bm.get('passed_steps')} | 净位移={bm.get('net_x_m')} m | 翻车={bm.get('tip_over')}"
    )
    lines.append(
        f"最佳指标：{wm.get('analysis_status')} · {wm.get('task_conclusion')} | "
        f"通过台阶={wm.get('passed_steps')} | 净位移={wm.get('net_x_m')} m | 翻车={wm.get('tip_over')}"
    )
    if receipt.get("hard_bottleneck_early_stop"):
        lines.append("硬瓶颈早停原因：")
        for r in receipt.get("hard_bottleneck_reasons") or []:
            lines.append(f"  - {r}")
        for adv in receipt.get("engineering_advice") or []:
            lines.append(f"  * 建议：{adv}")
    for rd in receipt.get("rounds") or []:
        m = rd.get("metrics") or {}
        if m:
            lines.append(
                f"  Round #{rd.get('round')}: {rd.get('status')} | {m.get('analysis_status')} · {m.get('task_conclusion')} | "
                f"台阶={m.get('passed_steps')} | 净位移={m.get('net_x_m')} m | "
                f"优于当前最佳={'是' if rd.get('improved_over_best') else '否'}"
            )
        else:
            lines.append(f"  Round #{rd.get('round')}: {rd.get('status')} | {rd.get('issues') or rd.get('reason') or ''}")
    if receipt.get("views_refreshed"):
        lines.append("Studio 验证视图：已自动刷新（views/*.svg + preview.html + diagram.drawio）")
    if receipt.get("message"):
        lines.append(f"结论：{receipt['message']}")
    if receipt.get("evidence_path"):
        lines.append(f"证据文件：{receipt['evidence_path']}")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_MAX_ROUNDS",
    "IMPROVE_RECEIPT_FILE",
    "IMPROVE_RECORDS_REL_DIR",
    "detect_hard_bottleneck_early_stop",
    "format_improve_control_brief",
    "is_better_round",
    "run_v14_improve_control",
    "score_simulation_outcome",
]
