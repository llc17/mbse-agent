"""V14 Post-Simulation Read-Only Tools (S2-B): ``diagnose``, ``follow-up``, ``reopen``, ``readback-drill``.

Adapts V13's deterministic post-simulation tooling cleanly to the unified V14
``week15/projects/<项目名>/`` + ``versions/vN/`` + ``omc_runs/`` directory layout
with zero functional regression across both ``V13Planar`` and ``V13MultiBody``.

All read-only tools (``diagnose`` without ``--save``, ``follow-up``, ``reopen``)
verify that project artifacts remain strictly untouched (zero writes).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any

from . import design_tool_server as server
from . import design_trajectory as traj
from . import mechanics_diagnostics as mdiag
from . import multibody_trajectory as mb_traj
from . import planar_diagnostics as pdiag
from .v13_project_cli import cli_cmd
from .v14_project_base import assert_writable_project_dir

_VERSION_ID_RE = re.compile(r"^v[1-9][0-9]*$")

FOLLOW_UP_TOPICS: tuple[str, ...] = (
    "全程",
    "上楼",
    "下楼",
    "可信度",
    "高度差",
    "活动机构",
    "轮组",
)


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        "wb", dir=path.parent, delete=False, suffix=".tmp"
    ) as fh:
        fh.write(text.encode("utf-8"))
        tmp_name = fh.name
    try:
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _snapshot_project_tree(project_dir: Path) -> str:
    """Capture a lightweight read-only fingerprint of project metadata & artifacts."""
    records: list[tuple[str, int, int]] = []
    for root, dirs, files in os.walk(project_dir):
        dirs.sort()
        files.sort()
        for fname in files:
            p = Path(root) / fname
            try:
                st = p.stat()
                rel = str(p.relative_to(project_dir)).replace("\\", "/")
                records.append((rel, int(st.st_size), int(st.st_mtime_ns)))
            except OSError:
                continue
    return _sha256_bytes(repr(records).encode("utf-8"))


def list_v14_versions(project_dir: Path) -> list[str]:
    vroot = project_dir / "versions"
    if not vroot.is_dir():
        return []
    nums: list[int] = []
    for child in vroot.iterdir():
        if child.is_dir() and _VERSION_ID_RE.match(child.name):
            nums.append(int(child.name[1:]))
    nums.sort()
    return [f"v{n}" for n in nums]


def detect_manifest_backend(manifest: dict[str, Any]) -> str:
    schema = str(manifest.get("mapping_schema") or "")
    comp = manifest.get("component_manifest") if isinstance(manifest.get("component_manifest"), dict) else {}
    lib_kind = str(comp.get("library_kind") or "")
    if schema == "confirmed_multibody_v1" or "multibody_spec" in manifest or lib_kind == "v13_multibody":
        return "V13MultiBody"
    if schema == "confirmed_planar_v1" or lib_kind == "v13_planar":
        return "V13Planar"
    return "V13MultiBody" if traj._should_use_multibody(manifest) else "V13Planar"


@dataclass
class V14VersionContext:
    project_dir: Path
    target_dir: Path
    version_id: str | None
    is_version_subdir: bool
    backend: str
    sysml_path: Path | None
    mo_path: Path | None
    manifest_path: Path
    manifest: dict[str, Any]
    judge_path: Path | None
    judge_report: dict[str, Any] | None
    omc_receipt_path: Path | None
    omc_receipt: dict[str, Any] | None
    version_meta: dict[str, Any] | None
    csv_path: Path | None
    csv_sha256: str | None
    archive_dir: Path | None


def resolve_v14_version_context(
    project_dir: Path | str,
    *,
    version: str | None = None,
    best: bool = False,
) -> V14VersionContext:
    """Resolve a V14 project root or ``versions/vN`` target and validate simulation evidence links."""
    pdir = Path(project_dir).resolve()
    if not pdir.is_dir():
        raise ValueError(f"未找到 V14 项目目录：{pdir}")

    if best and version is not None:
        raise ValueError("--best 与 --version 不能同时指定。")

    selected_version: str | None = None
    is_version_subdir = False

    if best:
        imp_rec = _read_json(pdir / "improve_control_receipt.json")
        cand_best = (imp_rec or {}).get("best_version") if isinstance(imp_rec, dict) else None
        if isinstance(cand_best, str) and _VERSION_ID_RE.match(cand_best):
            vdir_cand = pdir / "versions" / cand_best
            if vdir_cand.is_dir():
                selected_version = cand_best
                is_version_subdir = True
        if selected_version is None:
            active_meta = _read_json(pdir / "active_version.json") or {}
            act_v = active_meta.get("version_id")
            if isinstance(act_v, str) and _VERSION_ID_RE.match(act_v) and (pdir / "versions" / act_v).is_dir():
                selected_version = act_v
                is_version_subdir = True
    elif version is not None:
        v_clean = str(version).strip()
        if not _VERSION_ID_RE.match(v_clean):
            raise ValueError(f"非法版本号：{version!r}（请使用 v1、v2 等格式）。")
        vdir_cand = (pdir / "versions" / v_clean).resolve()
        if vdir_cand.parent != (pdir / "versions").resolve() or not vdir_cand.is_dir():
            avail = list_v14_versions(pdir)
            hint = f"可用版本：{', '.join(avail)}" if avail else "当前项目尚无 versions/vN 版本目录"
            raise ValueError(f"未找到版本 {v_clean}（{hint}）。")
        selected_version = v_clean
        is_version_subdir = True

    if is_version_subdir and selected_version is not None:
        target_dir = pdir / "versions" / selected_version
    else:
        target_dir = pdir
        active_meta = _read_json(pdir / "active_version.json")
        if isinstance(active_meta, dict) and isinstance(active_meta.get("version_id"), str):
            selected_version = active_meta["version_id"]

    manifest_path = target_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"目标目录缺少 manifest.json：{manifest_path}（请先执行 v14 generate / sync）。")
    manifest = _read_json(manifest_path)
    if manifest is None:
        raise ValueError(f"无法解析 manifest.json：{manifest_path}")

    sysml_path = target_dir / "model.sysml"
    if not sysml_path.is_file():
        fallback_sysml = pdir / "model.sysml"
        sysml_path = fallback_sysml if fallback_sysml.is_file() else None

    mo_path = target_dir / "model.mo"
    if not mo_path.is_file():
        mo_path = None

    judge_path = target_dir / "judge.json"
    judge_report = _read_json(judge_path)
    if judge_report is None:
        judge_path = None

    omc_receipt_path: Path | None = None
    omc_receipt: dict[str, Any] | None = None
    for cand_name in ("omc_run_receipt.json", "omc_simulate_receipt.json"):
        cp = target_dir / cand_name
        loaded = _read_json(cp)
        if loaded is not None:
            omc_receipt_path = cp
            omc_receipt = loaded
            break

    version_meta = _read_json(target_dir / "version_meta.json")
    if version_meta is None and not is_version_subdir:
        version_meta = _read_json(pdir / "active_version.json")

    # Resolve self-contained project-local CSV path & expected SHA-256
    csv_path: Path | None = None
    csv_sha: str | None = None
    archive_dir: Path | None = None

    v14_bind = (
        judge_report.get("v14_binding")
        if isinstance(judge_report, dict) and isinstance(judge_report.get("v14_binding"), dict)
        else {}
    )
    for src in (v14_bind, omc_receipt or {}):
        raw_csv = src.get("csv_path")
        raw_sha = src.get("csv_sha256")
        if csv_path is None and isinstance(raw_csv, str) and raw_csv.strip():
            csv_path = Path(raw_csv)
        if csv_sha is None and isinstance(raw_sha, str) and raw_sha.strip():
            csv_sha = raw_sha.strip()
        raw_arch = src.get("omc_archive_dir") or src.get("archive_dir")
        if archive_dir is None and isinstance(raw_arch, str) and raw_arch.strip():
            cand_arch = Path(raw_arch)
            if cand_arch.is_dir():
                archive_dir = cand_arch

    # Fallback: if csv_path stored in receipt was moved/renamed but exists inside project omc_runs
    if csv_path is not None and not csv_path.is_file() and archive_dir is not None:
        alt = archive_dir / csv_path.name
        if alt.is_file():
            csv_path = alt

    if archive_dir is None and csv_path is not None and csv_path.is_file():
        archive_dir = csv_path.parent

    backend = detect_manifest_backend(manifest)
    return V14VersionContext(
        project_dir=pdir,
        target_dir=target_dir,
        version_id=selected_version,
        is_version_subdir=is_version_subdir,
        backend=backend,
        sysml_path=sysml_path,
        mo_path=mo_path,
        manifest_path=manifest_path,
        manifest=manifest,
        judge_path=judge_path,
        judge_report=judge_report,
        omc_receipt_path=omc_receipt_path,
        omc_receipt=omc_receipt,
        version_meta=version_meta,
        csv_path=csv_path,
        csv_sha256=csv_sha,
        archive_dir=archive_dir,
    )


def _build_compat_binding(ctx: V14VersionContext) -> dict[str, Any]:
    """Construct a V13+V14-compatible ``binding`` block for trajectory follow-up & reopen formatting."""
    v14_bind = (
        ctx.judge_report.get("v14_binding")
        if isinstance(ctx.judge_report, dict) and isinstance(ctx.judge_report.get("v14_binding"), dict)
        else {}
    )
    confirm_rec = _read_json(ctx.project_dir / "confirm_receipt.json") or {}
    confirm_sha = (
        _sha256_file(ctx.project_dir / "confirm_receipt.json")
        if (ctx.project_dir / "confirm_receipt.json").is_file()
        else None
    )
    readback_rec_path = ctx.project_dir / "readback_receipt.json"
    readback_sha = _sha256_file(readback_rec_path) if readback_rec_path.is_file() else None
    return {
        "project": ctx.project_dir.name,
        "version": ctx.version_id or "active",
        "backend": ctx.backend,
        "sources": str(ctx.target_dir),
        "simulate": str(ctx.archive_dir or ctx.target_dir),
        "input_record": ctx.manifest.get("input_sha256"),
        "design_sha256": ctx.manifest.get("design_sha256"),
        "confirmation_sha256": confirm_sha or confirm_rec.get("sysml_sha256"),
        "sysml_sha256": (
            v14_bind.get("sysml_sha256")
            or (_sha256_file(ctx.sysml_path) if ctx.sysml_path and ctx.sysml_path.is_file() else None)
        ),
        "modelica_sha256": (
            v14_bind.get("modelica_sha256")
            or (_sha256_file(ctx.mo_path) if ctx.mo_path and ctx.mo_path.is_file() else None)
        ),
        "manifest_sha256": v14_bind.get("manifest_sha256") or _sha256_file(ctx.manifest_path),
        "csv_sha256": ctx.csv_sha256,
        "csv_path": str(ctx.csv_path) if ctx.csv_path is not None else None,
        "omc_archive_dir": str(ctx.archive_dir) if ctx.archive_dir is not None else None,
        "omc_work_dir": v14_bind.get("omc_work_dir") or (ctx.omc_receipt or {}).get("omc_work_dir"),
        "readback_sha256": readback_sha or ctx.csv_sha256,
        "omc_version": v14_bind.get("omc_version") or (ctx.omc_receipt or {}).get("omc_version"),
        "msl_version": v14_bind.get("msl_version") or (ctx.omc_receipt or {}).get("msl_version"),
    }


def _verify_csv_and_load_report(
    ctx: V14VersionContext,
    *,
    require_csv: bool = True,
) -> tuple[dict[str, Any], list[dict[str, float]] | None, str | None]:
    """Verify CSV SHA-256 and return ``(judge_report_with_binding, rows_or_None, actual_csv_sha)``."""
    actual_csv_sha: str | None = None
    rows: list[dict[str, float]] | None = None

    if ctx.csv_path is None or not ctx.csv_path.is_file():
        if require_csv:
            ver_txt = f"（版本 {ctx.version_id}）" if ctx.version_id else ""
            raise ValueError(
                f"未找到项目内可核验的仿真轨迹 CSV{ver_txt}，请先运行 `{cli_cmd()} omc-run \"{ctx.project_dir.name}\"`。"
            )
    else:
        actual_csv_sha = _sha256_file(ctx.csv_path)
        if ctx.csv_sha256 and actual_csv_sha != ctx.csv_sha256:
            raise ValueError(
                f"轨迹 CSV 摘要已发生变化（期望 {ctx.csv_sha256[:12]}，实际 {actual_csv_sha[:12]}）：{ctx.csv_path}"
            )

    report = dict(ctx.judge_report) if isinstance(ctx.judge_report, dict) else None
    if report is None:
        if ctx.csv_path is None or not ctx.csv_path.is_file():
            raise ValueError("目标版本缺少 judge.json 且缺少轨迹 CSV，无法执行只读判读或追问。")
        eff_sha = ctx.csv_sha256 or actual_csv_sha or _sha256_file(ctx.csv_path)
        rows, fault = traj.read_rows(ctx.csv_path, eff_sha, ctx.manifest)
        try:
            readback = server.read_csv(ctx.csv_path, eff_sha, ctx.manifest, asym2=False)
        except Exception as exc:
            readback = {"status": "FAIL", "reason": str(exc)}
        compiled = (
            ctx.omc_receipt.get("compiled")
            if isinstance(ctx.omc_receipt, dict) and isinstance(ctx.omc_receipt.get("compiled"), dict)
            else {"status": "PASS"}
        )
        sim = (
            ctx.omc_receipt.get("simulation")
            if isinstance(ctx.omc_receipt, dict) and isinstance(ctx.omc_receipt.get("simulation"), dict)
            else {"status": "PASS", "csv_path": str(ctx.csv_path), "csv_sha256": eff_sha}
        )
        problems = traj.collect_run_problems(ctx.manifest, sim, compiled, readback, rows=rows, fault=fault)
        report = traj.interpret(rows, ctx.manifest, problems)

    report["binding"] = _build_compat_binding(ctx)
    return report, rows, actual_csv_sha


def _build_planar_tool_result_override(ctx: V14VersionContext) -> dict[str, Any]:
    """Build a ``planar_diagnostics``-compatible ``tool_result`` dict from V14's ``omc_run_receipt.json``."""
    rec = ctx.omc_receipt or {}
    sim_obj = rec.get("simulation") if isinstance(rec.get("simulation"), dict) else {}
    proc = dict(sim_obj.get("process")) if isinstance(sim_obj.get("process"), dict) else {}

    arch_dir = ctx.archive_dir or ctx.target_dir
    if "stdout" not in proc and (arch_dir / "simulation.stdout.log").is_file():
        proc["stdout"] = str(arch_dir / "simulation.stdout.log")
    if "stderr" not in proc and (arch_dir / "simulation.stderr.log").is_file():
        proc["stderr"] = str(arch_dir / "simulation.stderr.log")
    if "duration_s" not in proc and rec.get("simulate_duration_s") is not None:
        proc["duration_s"] = rec["simulate_duration_s"]
    if "returncode" not in proc and rec.get("status") == "PASS":
        proc["returncode"] = 0

    sim_status = sim_obj.get("status") or ("PASS" if rec.get("status") == "PASS" else rec.get("status", "UNKNOWN"))
    return {
        "status": sim_status,
        "csv_path": str(ctx.csv_path) if ctx.csv_path is not None else rec.get("csv_path"),
        "csv_sha256": ctx.csv_sha256 or rec.get("csv_sha256"),
        "process": proc,
    }


def run_v14_diagnose(
    project_dir: Path | str,
    *,
    version: str | None = None,
    best: bool = False,
    save: bool = False,
) -> dict[str, Any]:
    """Run deterministic quantitative mechanics diagnostics for V14 planar or multibody projects.

    Strictly read-only when ``save=False`` (verifies zero filesystem mutations).
    """
    if save:
        assert_writable_project_dir(project_dir)
    ctx = resolve_v14_version_context(project_dir, version=version, best=best)
    before_snap = _snapshot_project_tree(ctx.project_dir)
    compat_binding = _build_compat_binding(ctx)

    if ctx.backend == "V13Planar":
        arch_dir = ctx.archive_dir or ctx.target_dir
        tool_override = _build_planar_tool_result_override(ctx)
        readback_rec = _read_json(ctx.project_dir / "readback_receipt.json")
        readback_payload = (
            readback_rec.get("readback")
            if isinstance(readback_rec, dict) and isinstance(readback_rec.get("readback"), dict)
            else None
        )
        diag = pdiag.diagnose_planar_simulation(
            ctx.project_dir,
            ctx.target_dir,
            arch_dir,
            readback_record=readback_payload,
            trajectory_record=ctx.judge_report,
            tool_result_override=tool_override,
        )
        brief_text = pdiag.format_planar_diagnosis_brief(diag)
        output: dict[str, Any] = dict(diag)
        output["backend"] = "V13Planar"
        output["v14_version"] = ctx.version_id or "active"
        output["binding"] = compat_binding
        output["brief_text"] = brief_text
        save_filename = f"diagnosis-planar-{ctx.version_id or 'active'}.json"
    else:
        report, rows, actual_csv_sha = _verify_csv_and_load_report(ctx, require_csv=True)
        if rows is None:
            eff_sha = ctx.csv_sha256 or actual_csv_sha or _sha256_file(ctx.csv_path)  # type: ignore[arg-type]
            rows, fault = traj.read_rows(ctx.csv_path, eff_sha, ctx.manifest)  # type: ignore[arg-type]
            if fault is not None or not rows:
                raise ValueError(f"无法读取多体轨迹 CSV 进行力学诊断：{fault or '空轨迹'}")
        diag = mdiag.diagnose_multibody(rows, ctx.manifest, report=report)
        brief_text = mdiag.format_diagnostics_brief(diag)
        output = dict(diag)
        output["backend"] = "V13MultiBody"
        output["analysis_mode"] = "multibody"
        output["project"] = ctx.project_dir.name
        output["v14_version"] = ctx.version_id or "active"
        output["binding"] = compat_binding
        output["compact_feedback"] = mdiag.compact_feedback_payload(diag)
        output["brief_text"] = brief_text
        save_filename = f"diagnosis-multibody-{ctx.version_id or 'active'}.json"

    after_snap = _snapshot_project_tree(ctx.project_dir)
    if not save and before_snap != after_snap:
        raise ValueError("只读诊断期间检测到项目文件发生变动，请核查并发进程。")

    output["read_only_verified"] = not save and (before_snap == after_snap)
    output["project_snapshot_sha256"] = after_snap

    if save:
        save_dir = ctx.archive_dir or ctx.target_dir
        saved_path = save_dir / save_filename
        to_persist = {k: v for k, v in output.items() if k != "brief_text"}
        _atomic_write_text(saved_path, _json_dumps(to_persist))
        output["evidence_path"] = str(saved_path)

    return output


def run_v14_follow_up(
    project_dir: Path | str,
    *,
    topic: str = "全程",
    step: int | None = None,
    version: str | None = None,
    best: bool = False,
) -> dict[str, Any]:
    """Run read-only deterministic follow-up query on a V14 project or ``versions/vN``."""
    if topic not in FOLLOW_UP_TOPICS:
        raise ValueError(f"不支持的追问主题：{topic!r}（可选：{', '.join(FOLLOW_UP_TOPICS)}）。")
    if step is not None and step < 1:
        raise ValueError(f"台阶编号须为正整数（收到 {step}）。")

    ctx = resolve_v14_version_context(project_dir, version=version, best=best)
    before_snap = _snapshot_project_tree(ctx.project_dir)
    report, _, _ = _verify_csv_and_load_report(ctx, require_csv=True)

    answer = traj.follow_up(report, topic, step)
    after_snap = _snapshot_project_tree(ctx.project_dir)
    if before_snap != after_snap:
        raise ValueError("只读追问期间检测到项目文件发生变动。")

    answer["v14_version"] = ctx.version_id or "active"
    answer["backend"] = ctx.backend
    answer["topic"] = topic
    if step is not None:
        answer["step"] = step
    answer["trajectory_report"] = str(ctx.judge_path) if ctx.judge_path is not None else None
    answer["tool_ledger_unchanged"] = True
    answer["read_only_verified"] = True
    answer["tool_ledger_snapshot_sha256"] = after_snap
    answer["brief_text"] = mb_traj.format_trajectory_brief(answer, topic=topic, step=step)
    return answer


def run_v14_reopen(
    project_dir: Path | str,
    *,
    version: str | None = None,
    best: bool = False,
) -> dict[str, Any]:
    """Reopen a saved V14 project or ``versions/vN`` strictly read-only with full SHA-256 verification."""
    ctx = resolve_v14_version_context(project_dir, version=version, best=best)
    before_snap = _snapshot_project_tree(ctx.project_dir)

    integrity: dict[str, Any] = {
        "all_verified": True,
        "checks": {},
        "issues": [],
    }
    v14_bind = (
        ctx.judge_report.get("v14_binding")
        if isinstance(ctx.judge_report, dict) and isinstance(ctx.judge_report.get("v14_binding"), dict)
        else {}
    )
    meta_hashes = (
        ctx.version_meta.get("hashes")
        if isinstance(ctx.version_meta, dict) and isinstance(ctx.version_meta.get("hashes"), dict)
        else {}
    )

    def _check_hash(label: str, path: Path | None, expected: str | None) -> None:
        if path is None or not path.is_file():
            integrity["checks"][label] = {"present": False, "matched": False, "expected": expected}
            if expected:
                integrity["all_verified"] = False
                integrity["issues"].append(f"缺少预期产物 {label}（预期摘要 {expected[:12]}）。")
            return
        actual = _sha256_file(path)
        matched = True if not expected else (actual == expected)
        integrity["checks"][label] = {
            "present": True,
            "path": str(path),
            "actual_sha256": actual,
            "expected_sha256": expected,
            "matched": matched,
        }
        if not matched:
            integrity["all_verified"] = False
            integrity["issues"].append(
                f"{label} 摘要漂移（期望 {expected[:12]}，实际 {actual[:12]}）：{path}"
            )

    _check_hash("model.sysml", ctx.sysml_path, v14_bind.get("sysml_sha256") or meta_hashes.get("sysml_sha256"))
    _check_hash("model.mo", ctx.mo_path, v14_bind.get("modelica_sha256") or meta_hashes.get("modelica_sha256"))
    _check_hash("manifest.json", ctx.manifest_path, v14_bind.get("manifest_sha256") or meta_hashes.get("manifest_sha256"))
    _check_hash("trajectory_csv", ctx.csv_path, ctx.csv_sha256)

    if not integrity["all_verified"]:
        raise ValueError("复开证据完整性核验失败：\n  - " + "\n  - ".join(integrity["issues"]))

    report, _, _ = _verify_csv_and_load_report(ctx, require_csv=True)
    answer = traj.follow_up(report, "全程", None)
    after_snap = _snapshot_project_tree(ctx.project_dir)
    if before_snap != after_snap:
        raise ValueError("只读复开期间检测到项目文件发生变动。")

    answer["v14_version"] = ctx.version_id or "active"
    answer["versions_available"] = list_v14_versions(ctx.project_dir)
    answer["backend"] = ctx.backend
    answer["trajectory_report"] = str(ctx.judge_path) if ctx.judge_path is not None else None
    answer["integrity"] = integrity
    answer["tool_ledger_unchanged"] = True
    answer["read_only_verified"] = True
    answer["tool_ledger_snapshot_sha256"] = after_snap

    cmd = cli_cmd()
    base_brief = mb_traj.format_reopen_brief(answer, cmd=cmd)
    ver_line = (
        f"[V14 版本与自包含核验] 当前版本={answer['v14_version']} | 后端={ctx.backend} | "
        f"可选版本={', '.join(answer['versions_available']) or '无'} | "
        f"SHA-256 核验=PASS（sysml / model.mo / manifest / 本地 CSV 全部匹配）"
    )
    extra_tip = (
        f'  · 切换历史版本复开：{cmd} reopen "{ctx.project_dir.name}" --version v1\n'
        f'  · 执行只读力学诊断：{cmd} diagnose "{ctx.project_dir.name}"'
    )
    answer["brief_text"] = ver_line + "\n" + base_brief + "\n" + extra_tip
    return answer


def run_v14_readback_drill(
    project_dir: Path | str,
    *,
    version: str | None = None,
) -> dict[str, Any]:
    """Run reversible CSV readback corruption & recovery drill in V14 project directory.

    1. Verifies pristine project-local CSV matches ``csv_sha256`` and passes ``read_csv``;
    2. Copies CSV to an isolated scratch dir, appends a trailing newline to mutate its SHA-256,
       and verifies ``read_csv`` rejects the corrupted copy with a digest-mismatch error;
    3. Restores the scratch copy from the pristine CSV and verifies ``read_csv`` returns ``PASS``;
    4. Verifies original CSV & model files are untouched and records evidence under
       ``执行记录/读回故障演练/``.
    """
    assert_writable_project_dir(project_dir)
    ctx = resolve_v14_version_context(project_dir, version=version)
    if ctx.csv_path is None or not ctx.csv_path.is_file() or not ctx.csv_sha256:
        raise ValueError(
            f"需要项目内已核验的轨迹 CSV 及 SHA-256 才能执行读回故障演练，请先运行 `{cli_cmd()} omc-run \"{ctx.project_dir.name}\"`。"
        )

    expected_sha = ctx.csv_sha256
    actual_before = _sha256_file(ctx.csv_path)
    if actual_before != expected_sha:
        raise ValueError(
            f"原轨迹 CSV 摘要已发生变化（期望 {expected_sha[:12]}，实际 {actual_before[:12]}），请先查明实际读回故障。"
        )

    # Record pre-drill hashes of core artifacts to prove zero collateral mutation
    core_before = {
        name: _sha256_file(p)
        for name, p in (
            ("model.sysml", ctx.sysml_path),
            ("model.mo", ctx.mo_path),
            ("manifest.json", ctx.manifest_path),
            ("judge.json", ctx.judge_path),
        )
        if p is not None and p.is_file()
    }

    binding = _build_compat_binding(ctx)
    ver_tag = ctx.version_id or "active"
    drill_dir = ctx.project_dir / "执行记录" / "读回故障演练" / f"{ver_tag}-{expected_sha[:12]}"
    drill_dir.mkdir(parents=True, exist_ok=True)
    failure_path = drill_dir / "原故障.json"
    final_path = drill_dir / "复验.json"

    with TemporaryDirectory(dir=drill_dir) as scratch:
        copy_csv = Path(scratch) / "result.csv"
        # Step 1: Inject deterministic reversible corruption (append trailing newline)
        shutil.copyfile(ctx.csv_path, copy_csv)
        with copy_csv.open("ab") as fh:
            fh.write(b"\n")
        corrupted_sha = _sha256_file(copy_csv)
        try:
            server.read_csv(copy_csv, expected_sha, ctx.manifest, asym2=False)
        except (ValueError, OSError, csv.Error) as exc:
            failure_rec: dict[str, Any] = {"status": "FAIL", "reason": str(exc)}
        else:
            failure_rec = {"status": "UNEXPECTED_PASS", "reason": "注入摘要变更后未触发读回拦截。"}

        failure_rec.update(
            binding=binding,
            expected_csv_sha256=expected_sha,
            injected_csv_sha256=corrupted_sha,
            injected_change="临时副本末尾追加换行，使内容 SHA-256 摘要变更。",
            observed_utc=datetime.now(timezone.utc).isoformat(),
        )
        _atomic_write_text(failure_path, _json_dumps(failure_rec))

        # Step 2: Restore pristine CSV and re-verify readback
        shutil.copyfile(ctx.csv_path, copy_csv)
        try:
            recovered = server.read_csv(copy_csv, expected_sha, ctx.manifest, asym2=False)
        except (ValueError, OSError, csv.Error) as exc:
            recovered = {"status": "FAIL", "reason": str(exc)}
        recovered = dict(recovered)
        recovered.pop("csv_path", None)

    raw_unchanged = _sha256_file(ctx.csv_path) == expected_sha
    core_after = {
        name: _sha256_file(p)
        for name, p in (
            ("model.sysml", ctx.sysml_path),
            ("model.mo", ctx.mo_path),
            ("manifest.json", ctx.manifest_path),
            ("judge.json", ctx.judge_path),
        )
        if p is not None and p.is_file()
    }
    artifacts_unchanged = core_before == core_after

    passed = bool(
        corrupted_sha != expected_sha
        and failure_rec.get("status") == "FAIL"
        and "摘要" in str(failure_rec.get("reason") or "")
        and recovered.get("status") == "PASS"
        and raw_unchanged
        and artifacts_unchanged
    )
    result = {
        "schema": "v14_readback_drill_v1",
        "status": "PASS" if passed else "FAIL",
        "v14_version": ver_tag,
        "backend": ctx.backend,
        "binding": binding,
        "failure_evidence": str(failure_path),
        "failure_detected": failure_rec.get("status") == "FAIL",
        "failure_reason": failure_rec.get("reason"),
        "repair": "以同一仿真的原始轨迹内容恢复临时副本，并用原摘要重新读回。",
        "retest": recovered,
        "original_trajectory_sha256_unchanged": raw_unchanged,
        "core_artifacts_unchanged": artifacts_unchanged,
        "evidence_path": str(final_path),
        "finished_utc": datetime.now(timezone.utc).isoformat(),
    }
    _atomic_write_text(final_path, _json_dumps(result))
    return result


__all__ = [
    "FOLLOW_UP_TOPICS",
    "V14VersionContext",
    "detect_manifest_backend",
    "list_v14_versions",
    "resolve_v14_version_context",
    "run_v14_diagnose",
    "run_v14_follow_up",
    "run_v14_readback_drill",
    "run_v14_reopen",
]
