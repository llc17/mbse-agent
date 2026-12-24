"""Multirotor UAV dynamic simulator (RK4 fast offline + OMC cached compile & 4-scenario override batch).

Design invariants:
- Enforces explicit confirmation gate against canonical ``model.sysml`` SHA-256 before running;
  if unconfirmed or stale, returns ``CONFIRMATION_REQUIRED`` without auto-confirming.
- Runs 4 scenarios: ``mission_lower``, ``mission_upper``, ``cda_minus20`` (upper), ``cda_plus20`` (upper),
  all with dynamic ``stopTime = max(60.0, 1.15 * t_mission_end + 30.0)``.
- Main verdict uses conservative worst-case bucket aggregation across nominal ``mission_lower`` +
  ``mission_upper`` via ``mbse_core.eids.judge_eval.evaluate_requirements`` on R1..R6.
- Binds ``model_sha256`` into ``judge.json`` so Studio automatically flags stale results.
- Writes downsampled ``trajectory.json`` and pure-Python offline ``flight_profile.svg`` (4 panels).
- Real OMC mode compiles the template ONCE per template SHA-256 into a pure-ASCII cache directory
  under ``week16/results/omc-work/`` with a lock file, then runs ``-overrideFile`` in an isolated
  ASCII run directory.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any
import uuid

from mbse_core.eids.judge_eval import ScenarioJudgeInput, evaluate_requirements
from mbse_core.runtime.omc_runner import (
    OMC_WORK_ROOT,
    OmcScenarioSpec,
    compile_modelica_once,
    run_override_batch,
)
from mbse_core.runtime.project_store import assert_writable_project_dir

from .catalog import LoadedCatalog, load_catalog
from .modelica_gen import (
    MODELICA_CLASS_NAME,
    TEMPLATE_MO_PATH,
    assemble_uav_modelica,
    get_template_mo_text_and_sha256,
)
from .reference_solver import downsample_series, mission_duration, simulate_mission_rk4
from .versions import (
    ensure_current_version_matches_sysml,
    sync_sim_artifacts_to_current_version,
)

FLIGHT_SVG_FILENAME = "flight_profile.svg"
TRAJECTORY_JSON_FILENAME = "trajectory.json"
JUDGE_JSON_FILENAME = "judge.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_omc_csv(csv_path: Path) -> dict[str, list[float]]:
    cols: dict[str, list[float]] = {}
    with csv_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ValueError(f"OMC 输出 CSV 为空：{csv_path}")
        clean = [name.strip().strip('"') for name in reader.fieldnames]
        for cname in clean:
            cols[cname] = []
        for row in reader:
            for rk, cname in zip(reader.fieldnames, clean):
                val = row[rk]
                cols[cname].append(float(val) if val not in (None, "") else 0.0)
    return cols


def _summarize_omc_csv(
    scenario_id: str,
    params: dict[str, Any],
    cols: dict[str, list[float]],
    *,
    tip_clearance_m: float,
    max_traj_points: int = 240,
) -> dict[str, Any]:
    t = cols["time"]
    soc = cols["soc"]
    v_bus = cols["v_bus"]
    v_oc = cols["v_oc"]
    i_pack = cols["i_pack"]
    i_esc = cols["i_esc"]
    p_load = cols["p_load"]
    t_motor = cols["t_motor"]
    t_avail = cols["t_max_avail"]
    x_ref = cols.get("x_ref", [0.0] * len(t))
    z_ref = cols.get("z_ref", [0.0] * len(t))

    n_cells = int(params["n_cells"])
    n_rotors = int(params["n_rotors"])
    m_total = float(params["m_total"])
    g = float(params["g"])
    c_eff = float(params["c_eff_ah"])
    v_cut = n_cells * float(params["v_cutoff_cell"])
    v_extrap_lim = float(params["v_extrap_ratio"]) * float(params["v_ref"])
    t_mission_end = mission_duration(params)

    omc_collapsed = any(v > 0.5 for v in cols["voltage_collapsed"])
    delta_col = cols.get("delta")
    ts_collapsed = (min(delta_col) <= 1.0e-3) if delta_col else False
    voltage_collapsed = bool(omc_collapsed or ts_collapsed)

    v_bus_min = min(v_bus)
    v_cell_min = v_bus_min / n_cells
    i_pack_max = max(i_pack)
    i_esc_max = max(i_esc)
    soc_end = soc[-1]
    t_end = t[-1]
    mission_completed = bool((t_end >= t_mission_end - 1e-3) and (not voltage_collapsed))

    twr_static = (n_rotors * float(params["t_max_ref_n"])) / max(m_total * g, 1e-9)
    twr_min_dyn = min((n_rotors * ta) / max(m_total * g, 1e-9) for ta in t_avail)
    thrust_margin_min = min(ta / max(tm, 1e-9) for tm, ta in zip(t_motor, t_avail))
    thrust_sat_flag = bool(
        any(v > 0.5 for v in cols["thrust_saturated"])
        or max(tm - ta for tm, ta in zip(t_motor, t_avail)) > 0.0
    )
    dyn_thrust_ratio = min(twr_min_dyn, thrust_margin_min)
    if thrust_sat_flag and dyn_thrust_ratio >= 1.0:
        dyn_thrust_ratio = 0.9999

    e_ocv = cols["e_ocv_j"][-1]
    e_load = cols["e_load_j"][-1]
    e_int = cols["e_int_j"][-1]
    e_pload = cols["e_pload_j"][-1]
    q_as = cols["q_discharged_as"][-1]
    e_bal_rel = abs(e_ocv - (e_load + e_int)) / max(abs(e_ocv), 1.0)
    e_pl_rel = abs(e_load - e_pload) / max(abs(e_load), 1.0)
    q_rel = abs((float(params["soc_init"]) - soc_end) * 3600.0 * c_eff - q_as) / max(abs(q_as), 1.0)

    traj_raw = [
        {
            "t": round(t[i], 3),
            "x": round(x_ref[i], 3),
            "z": round(z_ref[i], 3),
            "soc": round(soc[i], 5),
            "v_bus": round(v_bus[i], 4),
            "v_cell": round(v_bus[i] / n_cells, 4),
            "i_pack": round(i_pack[i], 4),
            "i_esc": round(i_esc[i], 4),
            "p_load": round(p_load[i], 3),
        }
        for i in range(len(t))
    ]

    return {
        "scenario_id": scenario_id,
        "solver": "omc",
        "t_mission_end_s": round(t_mission_end, 4),
        "t_end_s": round(t_end, 4),
        "mission_completed": mission_completed,
        "soc_end": round(soc_end, 6),
        "v_bus_min_v": round(v_bus_min, 5),
        "v_cell_min_v": round(v_cell_min, 5),
        "v_oc_min_v": round(min(v_oc), 5),
        "i_pack_max_a": round(i_pack_max, 5),
        "i_esc_max_a": round(i_esc_max, 5),
        "p_load_max_w": round(max(p_load), 3),
        "t_motor_max_n": round(max(t_motor), 4),
        "t_max_avail_min_n": round(min(t_avail), 4),
        "twr_static": round(twr_static, 4),
        "twr_min_dynamic": round(twr_min_dyn, 4),
        "thrust_margin_min": round(thrust_margin_min, 4),
        "dynamic_thrust_ratio": round(dyn_thrust_ratio, 4),
        "tip_clearance_m": round(tip_clearance_m, 5),
        "e_ocv_wh": round(e_ocv / 3600.0, 4),
        "e_load_wh": round(e_load / 3600.0, 4),
        "e_int_wh": round(e_int / 3600.0, 4),
        "flags": {
            "voltage_collapsed": voltage_collapsed,
            "thrust_saturated": thrust_sat_flag,
            "esc_overcurrent": bool(any(v > 0.5 for v in cols["esc_overcurrent"]) or i_esc_max > float(params["i_esc_max"])),
            "undervoltage": bool(any(v > 0.5 for v in cols["undervoltage"]) or v_bus_min < v_cut),
            "c_rate_exceeded": bool(any(v > 0.5 for v in cols["c_rate_exceeded"]) or i_pack_max > float(params["i_bat_max"])),
            "soc_low": bool(soc_end < float(params["soc_cutoff"])),
            "mission_incomplete": not mission_completed,
        },
        "voltage_extrapolation_warn": bool(any(v > 0.5 for v in cols["voltage_extrapolation_warn"]) or v_bus_min < v_extrap_lim),
        "integration_self_check": {
            "energy_balance_rel_err": e_bal_rel,
            "pload_energy_rel_err": e_pl_rel,
            "coulomb_rel_err": q_rel,
            "ok": max(e_bal_rel, e_pl_rel, q_rel) < 1e-4,
        },
        "trajectory": downsample_series(traj_raw, max_points=max_traj_points),
    }


def _is_pid_alive(pid: int) -> bool:
    """Cross-platform (Windows + POSIX) PID liveness probe for stale compile-lock detection."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return err == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_compile_lock_record(
    lock_path: Path,
) -> tuple[int | None, float, str, str, tuple[int, int, int] | None]:
    """Read ``(pid, age_s, token, raw_text, stat_sig)`` from ``.compile.lock``."""
    now = time.time()
    try:
        st = lock_path.stat()
        stat_sig = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
        mtime_age = max(0.0, now - st.st_mtime)
        raw = lock_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None, 0.0, "", "", None
    if not raw:
        return None, mtime_age, "", "", stat_sig
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            pid = int(data.get("pid")) if data.get("pid") is not None else None
            created = float(data.get("created_at", st.st_mtime))
            token = str(data.get("token") or "")
            return pid, max(0.0, now - created), token, raw, stat_sig
        except (ValueError, TypeError):
            return None, mtime_age, "", raw, stat_sig
    first_line = raw.splitlines()[0].strip()
    try:
        return int(first_line), mtime_age, "", raw, stat_sig
    except ValueError:
        return None, mtime_age, "", raw, stat_sig


def _read_compile_lock_info(lock_path: Path) -> tuple[int | None, float]:
    """Read ``(owner_pid_or_none, age_seconds)`` from ``.compile.lock``."""
    pid, age_s, _tok, _raw, _sig = _read_compile_lock_record(lock_path)
    return pid, age_s


def _is_lock_record_stale(
    pid: int | None,
    age_s: float,
    *,
    stale_timeout_s: float,
    min_empty_grace_s: float,
) -> bool:
    if pid is not None:
        return (not _is_pid_alive(pid)) or (age_s > stale_timeout_s)
    return age_s >= min_empty_grace_s


def _release_compile_lock(lock_path: Path, owner_token: str) -> None:
    """Unlink ``lock_path`` ONLY if its stored token still matches *owner_token*."""
    if not owner_token:
        return
    try:
        if not lock_path.is_file():
            return
        _pid, _age, tok, _raw, _sig = _read_compile_lock_record(lock_path)
        if tok == owner_token:
            lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _try_reclaim_stale_compile_lock(
    lock_path: Path,
    *,
    stale_timeout_s: float = 600.0,
    min_empty_grace_s: float = 2.0,
) -> bool:
    """Race-safe stale ``.compile.lock`` reclamation via serialized ``.reclaim`` guard + re-read verification."""
    if not lock_path.exists():
        return False
    pid, age_s, _tok, orig_raw, orig_sig = _read_compile_lock_record(lock_path)
    if orig_sig is None or not _is_lock_record_stale(
        pid, age_s, stale_timeout_s=stale_timeout_s, min_empty_grace_s=min_empty_grace_s
    ):
        return False

    reclaim_guard = lock_path.with_name(f"{lock_path.name}.reclaim")
    guard_token = uuid.uuid4().hex
    guard_acquired = False
    for attempt in range(2):
        try:
            fd = os.open(str(reclaim_guard), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(
                    fd,
                    (json.dumps({"pid": os.getpid(), "created_at": time.time(), "token": guard_token}) + "\n").encode("utf-8"),
                )
            finally:
                os.close(fd)
            guard_acquired = True
            break
        except FileExistsError:
            g_pid, g_age, _gt, _gr, _gs = _read_compile_lock_record(reclaim_guard)
            if attempt == 0 and _is_lock_record_stale(g_pid, g_age, stale_timeout_s=10.0, min_empty_grace_s=2.0):
                try:
                    reclaim_guard.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            return False
        except OSError:
            return False

    if not guard_acquired:
        return False

    try:
        if not lock_path.exists():
            return True
        # Re-read under exclusive reclaim guard: refuse to touch if replaced by a new live owner
        pid2, age2, _tok2, raw2, sig2 = _read_compile_lock_record(lock_path)
        if sig2 is None:
            return True
        if raw2 != orig_raw or sig2 != orig_sig:
            return False
        if not _is_lock_record_stale(
            pid2, age2, stale_timeout_s=stale_timeout_s, min_empty_grace_s=min_empty_grace_s
        ):
            return False

        tmp_stale = lock_path.with_name(f".compile.lock.stale.{os.getpid()}.{time.time_ns()}")
        try:
            os.replace(str(lock_path), str(tmp_stale))
        except FileNotFoundError:
            return True
        except OSError:
            try:
                lock_path.unlink(missing_ok=True)
                return True
            except OSError:
                return False
        try:
            tmp_stale.unlink(missing_ok=True)
        except OSError:
            pass
        return True
    finally:
        _release_compile_lock(reclaim_guard, guard_token)


def _acquire_compile_lock(
    lock_path: Path,
    *,
    timeout_s: float = 180.0,
    stale_timeout_s: float = 600.0,
    poll_interval_s: float = 0.2,
    on_wait_check: Any = None,
    owner_token: str | None = None,
) -> tuple[bool, Any]:
    """Acquire exclusive ``.compile.lock`` with dead-PID & stale-lock recovery.

    Returns ``(acquired, early_result)``. If *on_wait_check* returns a non-None value while
    waiting, returns ``(False, early_result)``.
    """
    tok = owner_token or uuid.uuid4().hex
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            payload = json.dumps({"pid": os.getpid(), "created_at": time.time(), "token": tok}) + "\n"
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            return True, None
        except FileExistsError:
            if _try_reclaim_stale_compile_lock(lock_path, stale_timeout_s=stale_timeout_s):
                continue
            if on_wait_check is not None:
                ready = on_wait_check()
                if ready is not None:
                    return False, ready
            if time.monotonic() >= deadline:
                return False, None
            time.sleep(poll_interval_s)


def _ensure_cached_omc_template_exe(
    *,
    recompile: bool = False,
    compile_timeout_s: float = 180.0,
) -> tuple[Path | None, dict[str, Any]]:
    """Compile ``MultirotorMissionProbe.mo`` once per template SHA-256 with cross-process lock."""
    _, tpl_sha = get_template_mo_text_and_sha256()
    cache_dir = (OMC_WORK_ROOT / f"uav_tpl_{tpl_sha[:12]}").resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    meta_file = cache_dir / "cache_meta.json"

    def _resolve_cached_exe(meta: dict[str, Any]) -> Path | None:
        candidates: list[Path] = []
        ename = str(meta.get("exe_name") or "").strip()
        if ename and "/" not in ename and "\\" not in ename and ".." not in ename:
            candidates.append(cache_dir / ename)
        candidates.append(cache_dir / f"{MODELICA_CLASS_NAME}.exe")
        candidates.append(cache_dir / MODELICA_CLASS_NAME)
        for cand in candidates:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand.resolve()
        return None

    def _check_ready() -> tuple[Path, dict[str, Any]] | None:
        if recompile or not meta_file.is_file():
            return None
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or meta.get("template_sha256") != tpl_sha:
            return None
        exe_found = _resolve_cached_exe(meta)
        if exe_found is None:
            return None
        return exe_found, {
            "cache_hit": True,
            "cache_dir": str(cache_dir),
            "template_sha256": tpl_sha,
            "exe_path": str(exe_found),
        }

    ready_now = _check_ready()
    if ready_now is not None:
        return ready_now

    lock_path = cache_dir / ".compile.lock"
    owner_token = uuid.uuid4().hex
    acquired, early_ready = _acquire_compile_lock(
        lock_path,
        timeout_s=compile_timeout_s,
        stale_timeout_s=max(compile_timeout_s * 2.0, 600.0),
        on_wait_check=_check_ready,
        owner_token=owner_token,
    )
    if early_ready is not None:
        return early_ready

    if not acquired:
        return None, {
            "cache_hit": False,
            "error": f"等待 OMC 模板编译锁超时：{lock_path}",
            "template_sha256": tpl_sha,
        }

    try:
        # Double-check after acquiring lock in case another process finished just before us
        ready_after_lock = _check_ready()
        if ready_after_lock is not None:
            return ready_after_lock

        comp = compile_modelica_once(
            TEMPLATE_MO_PATH,
            MODELICA_CLASS_NAME,
            cache_dir,
            output_format="csv",
            stop_time=1800.0,
            tolerance=1.0e-6,
            clean_stale=True,
            timeout_s=compile_timeout_s,
        )
        if not comp.ok or comp.exe_path is None:
            return None, {
                "cache_hit": False,
                "compile_result": comp.to_dict(),
                "error": comp.message,
                "template_sha256": tpl_sha,
            }
        meta_tmp = cache_dir / f".cache_meta.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        meta_tmp.write_text(
            json.dumps(
                {
                    "template_sha256": tpl_sha,
                    "compiled_at": _utc_now(),
                    "exe_name": comp.exe_path.name,
                },
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        os.replace(str(meta_tmp), str(meta_file))
        return comp.exe_path.resolve(), {
            "cache_hit": False,
            "cache_dir": str(cache_dir),
            "template_sha256": tpl_sha,
            "exe_path": str(comp.exe_path.resolve()),
            "compile_elapsed_s": comp.elapsed_s,
        }
    finally:
        _release_compile_lock(lock_path, owner_token)


def _scenario_to_metrics(res: dict[str, Any], tip_clearance_m: float) -> dict[str, Any]:
    return {
        "propulsion": {
            "twr": float(res["twr_static"]),
            "twr_min_dynamic": float(res["twr_min_dynamic"]),
            "dynamic_thrust_ratio": float(res.get("dynamic_thrust_ratio", res["twr_min_dynamic"])),
        },
        "battery": {
            "soc_end": float(res["soc_end"]),
            "v_cell_min": float(res["v_cell_min_v"]),
            "v_bus_min": float(res["v_bus_min_v"]),
            "i_pack_max_a": float(res["i_pack_max_a"]),
        },
        "esc": {
            "i_max_a": float(res["i_esc_max_a"]),
        },
        "geometry": {
            "tip_clearance_m": float(tip_clearance_m),
        },
        "mission": {
            "completed": bool(res["mission_completed"]),
            "t_end_s": float(res["t_end_s"]),
            "t_mission_end_s": float(res["t_mission_end_s"]),
            "voltage_collapsed": bool(res["flags"]["voltage_collapsed"]),
        },
    }


def render_flight_profile_svg(
    scenario_results: dict[str, dict[str, Any]],
    *,
    title_meta: dict[str, Any],
    redlines: dict[str, float],
    out_path: Path,
) -> Path:
    """Render zero-dependency 4-panel offline flight profile SVG (Altitude, V_cell, SOC, I_esc & I_pack + R7/R8 summary)."""
    width, height = 1240, 846
    i_bat_max_redline = redlines.get("i_bat_max_a")
    panel4_title = (
        f"4. 电流剖面 I_esc(t) / I_pack(t) [A]（R4={redlines['i_esc_max_a']:.1f} A, R8={float(i_bat_max_redline):.1f} A）"
        if i_bat_max_redline is not None and float(i_bat_max_redline) > 0.0
        else f"4. 单路电调电流 I_esc(t) [A]（红线 = {redlines['i_esc_max_a']:.1f} A）"
    )
    panels = [
        (72, 100, 520, 295, "1. 五段任务高度剖面 z(t) [m]"),
        (670, 100, 520, 295, f"2. 单节动态端电压 V_cell(t) [V]（红线 = {redlines['v_cutoff_cell_v']:.2f} V）"),
        (72, 474, 520, 295, f"3. 电池剩余电量 SOC(t) [%]（红线 = {redlines['min_soc_end']*100:.0f}%）"),
        (670, 474, 520, 295, panel4_title),
    ]

    def _esc(s: str) -> str:
        return (
            str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    verdict = str(title_meta.get("verdict") or "UNKNOWN")
    v_color = "#15803d" if verdict == "PASS" else "#b91c1c"
    header_line = (
        f"V15 无人机任务动态仿真剖面 [{verdict}] · "
        f"{title_meta.get('rotor_config', '')} / {title_meta.get('kit_id', '')} / {title_meta.get('battery_id', '')}"
    )
    sub_line = (
        f"求解器：{title_meta.get('backend', '')} | 起飞总重 {title_meta.get('m_total_kg', 0):.3f} kg | "
        f"静态推重比 {title_meta.get('twr_static', 0):.2f} | 版本 {title_meta.get('version_id', 'v1')} | "
        f"主裁口径：标称前飞下界 + 上界保守汇总（含 CdA ±20% 敏感性包络）"
    )
    dyn_ratio = title_meta.get("dynamic_thrust_ratio")
    if dyn_ratio is None:
        dyn_ratio = min(
            float(scenario_results["mission_lower"].get("dynamic_thrust_ratio", 1.0)),
            float(scenario_results["mission_upper"].get("dynamic_thrust_ratio", 1.0)),
        )
    i_pack_peak = title_meta.get("i_pack_max_a")
    if i_pack_peak is None:
        i_pack_peak = max(
            float(scenario_results["mission_lower"].get("i_pack_max_a", 0.0)),
            float(scenario_results["mission_upper"].get("i_pack_max_a", 0.0)),
        )
    r7_st = str(title_meta.get("r7_status") or ("PASS" if float(dyn_ratio) >= 1.0 else "FAIL"))
    r8_st = str(
        title_meta.get("r8_status")
        or (
            "PASS"
            if (i_bat_max_redline is None or float(i_pack_peak) <= float(i_bat_max_redline) + 1e-9)
            else "FAIL"
        )
    )
    r7_r8_ok = (r7_st == "PASS" and r8_st == "PASS")
    r7_r8_color = "#15803d" if r7_r8_ok else "#b91c1c"
    r8_limit_txt = f"{float(i_bat_max_redline):.1f} A" if i_bat_max_redline is not None else "-"
    r7_r8_line = (
        f"R7 动态推力裕度 = {float(dyn_ratio):.3f}（红线 >= 1.00）[{r7_st}]  |  "
        f"R8 整包母线峰值电流 = {float(i_pack_peak):.2f} A（红线 <= {r8_limit_txt}）[{r8_st}]"
    )

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        "<style>",
        '  text { font-family: "Microsoft YaHei", "Segoe UI", Arial, sans-serif; fill: #0f172a; }',
        "  .title { font-size: 18px; font-weight: 700; }",
        "  .subtitle { font-size: 12px; fill: #475569; }",
        "  .r78bar { font-size: 12px; font-weight: 600; }",
        "  .ptitle { font-size: 13.5px; font-weight: 700; }",
        "  .tick { font-size: 11px; fill: #475569; }",
        "  .legend { font-size: 11px; }",
        "  .grid { stroke: #e2e8f0; stroke-width: 1; }",
        "  .axis { stroke: #334155; stroke-width: 1.2; fill: none; }",
        "  .redline { stroke: #dc2626; stroke-width: 1.5; stroke-dasharray: 6,4; }",
        "</style>",
        f'<text x="72" y="32" class="title" fill="{v_color}">{_esc(header_line)}</text>',
        f'<text x="72" y="52" class="subtitle">{_esc(sub_line)}</text>',
        f'<text x="72" y="72" class="r78bar" fill="{r7_r8_color}">{_esc(r7_r8_line)}</text>',
    ]

    low_tr = scenario_results["mission_lower"].get("trajectory") or []
    up_tr = scenario_results["mission_upper"].get("trajectory") or []
    cd_lo_tr = scenario_results.get("cda_minus20", {}).get("trajectory") or []
    cd_hi_tr = scenario_results.get("cda_plus20", {}).get("trajectory") or []

    all_t = [pt["t"] for tr in (low_tr, up_tr, cd_lo_tr, cd_hi_tr) for pt in tr] or [1.0]
    t_max = max(max(all_t), 1.0)

    def _draw_panel(
        px: int,
        py: int,
        pw: int,
        ph: int,
        title: str,
        y_min: float,
        y_max: float,
        y_label: str,
        series: list[tuple[str, str, str, list[float], list[float]]],
        hline: tuple[float, str] | None = None,
        extra_hlines: list[tuple[float, str, str]] | None = None,
    ) -> None:
        svg.append(f'<text x="{px}" y="{py - 10}" class="ptitle">{_esc(title)}</text>')
        svg.append(f'<rect x="{px}" y="{py}" width="{pw}" height="{ph}" fill="#f8fafc" class="axis"/>')

        def sx(x: float) -> float:
            return px + (x / max(t_max, 1e-9)) * pw

        def sy(y: float) -> float:
            yc = min(max(y, y_min), y_max)
            return py + ph - ((yc - y_min) / max(y_max - y_min, 1e-9)) * ph

        for i in range(6):
            yv = y_min + i * (y_max - y_min) / 5.0
            yy = sy(yv)
            svg.append(f'<line x1="{px}" y1="{yy:.1f}" x2="{px + pw}" y2="{yy:.1f}" class="grid"/>')
            svg.append(f'<text x="{px - 8}" y="{yy + 4:.1f}" text-anchor="end" class="tick">{yv:.2f}</text>')
        for i in range(6):
            xv = i * t_max / 5.0
            xx = sx(xv)
            svg.append(f'<line x1="{xx:.1f}" y1="{py}" x2="{xx:.1f}" y2="{py + ph}" class="grid"/>')
            svg.append(f'<text x="{xx:.1f}" y="{py + ph + 16}" text-anchor="middle" class="tick">{xv:.0f}</text>')

        svg.append(f'<text x="{px + pw / 2:.1f}" y="{py + ph + 33}" text-anchor="middle" class="tick">时间 t [s]</text>')
        svg.append(
            f'<text x="{px - 46}" y="{py + ph / 2:.1f}" text-anchor="middle" '
            f'transform="rotate(-90 {px - 46} {py + ph / 2:.1f})" class="tick">{_esc(y_label)}</text>'
        )

        all_hlines: list[tuple[float, str, str]] = []
        if hline is not None:
            all_hlines.append((hline[0], hline[1], "#dc2626"))
        if extra_hlines:
            all_hlines.extend(extra_hlines)
        for hy_val, h_lbl, h_col in all_hlines:
            if y_min <= hy_val <= y_max:
                yy = sy(hy_val)
                svg.append(
                    f'<line x1="{px}" y1="{yy:.1f}" x2="{px + pw}" y2="{yy:.1f}" '
                    f'stroke="{h_col}" stroke-width="1.5" stroke-dasharray="6,4"/>'
                )
                svg.append(
                    f'<text x="{px + pw - 6}" y="{yy - 4:.1f}" text-anchor="end" class="tick" fill="{h_col}">{_esc(h_lbl)}</text>'
                )

        for label, color, dash, xs, ys in series:
            if not xs:
                continue
            pts_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in zip(xs, ys))
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
            svg.append(f'<polyline fill="none" stroke="{color}" stroke-width="2.0"{dash_attr} points="{pts_str}"/>')

        lx = px + 10
        lh = 16 * len(series) + 8
        ly = py + ph - lh - 8
        svg.append(f'<rect x="{lx}" y="{ly}" width="230" height="{lh}" rx="4" fill="#ffffff" fill-opacity="0.90" stroke="#cbd5e1"/>')
        for idx, (label, color, dash, _, _) in enumerate(series):
            yy = ly + 15 + idx * 16
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
            svg.append(f'<line x1="{lx + 8}" y1="{yy - 4}" x2="{lx + 26}" y2="{yy - 4}" stroke="{color}" stroke-width="2.2"{dash_attr}/>')
            svg.append(f'<text x="{lx + 32}" y="{yy}" class="legend">{_esc(label)}</text>')

    def _xy(tr: list[dict[str, float]], key: str, scale: float = 1.0) -> tuple[list[float], list[float]]:
        return ([pt["t"] for pt in tr], [pt[key] * scale for pt in tr])

    # Panel 1: Altitude
    z_max = max([pt["z"] for pt in up_tr] + [10.0]) * 1.18
    _draw_panel(
        *panels[0],
        0.0,
        z_max,
        "高度 z [m]",
        [
            ("任务高度剖面 z(t)", "#2563eb", "", *_xy(up_tr, "z")),
        ],
    )

    # Panel 2: Per-cell Voltage
    v_vals = [pt["v_cell"] for tr in (low_tr, up_tr, cd_hi_tr) for pt in tr] or [3.0, 4.2]
    v_lo = min(min(v_vals) - 0.15, redlines["v_cutoff_cell_v"] - 0.20, 3.0)
    v_hi = max(max(v_vals) + 0.10, 4.25)
    _draw_panel(
        *panels[1],
        max(0.0, v_lo),
        v_hi,
        "单节端电压 V_cell [V]",
        [
            ("前飞下界 (mission_lower)", "#16a34a", "5,3", *_xy(low_tr, "v_cell")),
            ("前飞上界 (mission_upper)", "#ea580c", "", *_xy(up_tr, "v_cell")),
            ("CdA -20% (上界)", "#0284c7", "2,3", *_xy(cd_lo_tr, "v_cell")),
            ("CdA +20% (上界)", "#dc2626", "4,2", *_xy(cd_hi_tr, "v_cell")),
        ],
        hline=(redlines["v_cutoff_cell_v"], f"R3 欠压红线 {redlines['v_cutoff_cell_v']:.2f} V/cell"),
    )

    # Panel 3: SOC (%)
    _draw_panel(
        *panels[2],
        0.0,
        105.0,
        "剩余电量 SOC [%]",
        [
            ("前飞下界 (mission_lower)", "#16a34a", "5,3", *_xy(low_tr, "soc", 100.0)),
            ("前飞上界 (mission_upper)", "#ea580c", "", *_xy(up_tr, "soc", 100.0)),
            ("CdA -20% (上界)", "#0284c7", "2,3", *_xy(cd_lo_tr, "soc", 100.0)),
            ("CdA +20% (上界)", "#dc2626", "4,2", *_xy(cd_hi_tr, "soc", 100.0)),
        ],
        hline=(redlines["min_soc_end"] * 100.0, f"R2 落地电量红线 {redlines['min_soc_end']*100:.0f}%"),
    )

    # Panel 4: ESC Current (R4) & Pack Current (R8)
    i_vals = [pt["i_esc"] for tr in (low_tr, up_tr, cd_hi_tr) for pt in tr] or [1.0]
    i_pack_vals = [pt["i_pack"] for pt in up_tr if "i_pack" in pt]
    p4_series: list[tuple[str, str, str, list[float], list[float]]] = [
        ("I_esc 前飞下界 (mission_lower)", "#16a34a", "5,3", *_xy(low_tr, "i_esc")),
        ("I_esc 前飞上界 (mission_upper)", "#ea580c", "", *_xy(up_tr, "i_esc")),
        ("I_esc CdA +20% (上界)", "#dc2626", "4,2", *_xy(cd_hi_tr, "i_esc")),
    ]
    extra_p4_hlines: list[tuple[float, str, str]] = []
    i_peak_candidates = [max(i_vals) * 1.15, redlines["i_esc_max_a"] * 1.12, 5.0]
    if i_pack_vals:
        p4_series.append(("I_pack 整包母线 (mission_upper)", "#7c3aed", "", *_xy(up_tr, "i_pack")))
        i_peak_candidates.append(max(i_pack_vals) * 1.15)
    if i_bat_max_redline is not None and float(i_bat_max_redline) > 0.0:
        extra_p4_hlines.append(
            (float(i_bat_max_redline), f"R8 整包持续红线 {float(i_bat_max_redline):.1f} A", "#7c3aed")
        )
        i_peak_candidates.append(float(i_bat_max_redline) * 1.12)
    i_hi = max(i_peak_candidates)
    _draw_panel(
        *panels[3],
        0.0,
        i_hi,
        "电流 I_esc / I_pack [A]",
        p4_series,
        hline=(redlines["i_esc_max_a"], f"R4 电调持续额定 {redlines['i_esc_max_a']:.1f} A"),
        extra_hlines=extra_p4_hlines,
    )

    svg.append("</svg>")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(svg) + "\n", encoding="utf-8")
    return out_path


def run_uav_simulation(
    project_dir: Path,
    *,
    backend: str | None = None,
    recompile: bool = False,
    compile_timeout_s: float = 180.0,
    sim_timeout_s: float = 120.0,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Assemble and run 4-scenario UAV dynamic simulation (RK4 default, OMC when requested/env)."""
    safe_dir = assert_writable_project_dir(project_dir)
    t0 = time.monotonic()

    # Step 1: Assemble & cache parsed sysml_bytes/sysml_text/ir once (eliminating post-sim TOCTOU re-read)
    asm = assemble_uav_modelica(
        safe_dir,
        require_confirmed=True,
        catalog=catalog,
        return_parsed_state=True,
    )
    if asm["status"] == "CONFIRMATION_REQUIRED":
        return {
            "status": "CONFIRMATION_REQUIRED",
            "issues": asm["issues"],
            "details": {
                "confirm_action_id": "confirm_design",
                "sysml_sha256": asm.get("sysml_sha256", ""),
                "reason": "; ".join(asm["issues"]),
                "message": "当前 model.sysml 尚未人工确认或确认收据已过期，请人工确认后再运行仿真。",
            },
        }
    if asm["status"] != "PASS":
        asm_clean = {k: v for k, v in asm.items() if not str(k).startswith("_")}
        return {
            "status": "ERROR",
            "issues": asm_clean.get("issues") or ["Modelica 装配失败。"],
            "details": asm_clean,
        }

    ir = asm.pop("_ir")
    sysml_bytes: bytes = asm.pop("_sysml_bytes")
    _sysml_text: str = asm.pop("_sysml_text")
    manifest = asm["manifest"]
    sysml_sha = asm["sysml_sha256"]
    scenarios_overrides: dict[str, dict[str, Any]] = manifest["scenarios"]
    derived_summary = manifest["derived_summary"]
    tip_clear = float(derived_summary["tip_clearance_m"])

    # Determine backend: explicit > env V15_RUN_OMC=1 > default "rk4"
    if backend is not None and str(backend).strip():
        eff_backend = str(backend).strip().lower()
    elif os.environ.get("V15_RUN_OMC", "").strip() == "1":
        eff_backend = "omc"
    else:
        eff_backend = "rk4"
    if eff_backend not in ("rk4", "omc"):
        return {
            "status": "ERROR",
            "issues": [f"不支持的仿真后端：{eff_backend!r}（仅支持 rk4 或 omc）。"],
        }

    scenario_results: dict[str, dict[str, Any]] = {}
    csv_paths: dict[str, Path] = {}
    work_dir_used: Path | None = None
    compile_info: dict[str, Any] = {}

    if eff_backend == "rk4":
        for sid, ov in scenarios_overrides.items():
            rk = simulate_mission_rk4(ov, dt=0.05, record_trajectory=True, max_traj_points=240)
            rk["scenario_id"] = sid
            rk["tip_clearance_m"] = tip_clear
            scenario_results[sid] = rk
    else:
        exe_path, compile_info = _ensure_cached_omc_template_exe(
            recompile=recompile,
            compile_timeout_s=compile_timeout_s,
        )
        if exe_path is None:
            return {
                "status": "COMPILE_FAILED",
                "issues": [str(compile_info.get("error") or "OMC 模板编译失败。")],
                "details": {"compile_info": compile_info},
            }

        proj_hash = hashlib.sha256(f"{safe_dir.as_posix()}::{sysml_sha}".encode("utf-8")).hexdigest()[:12]
        run_nonce = f"{os.getpid()}_{uuid.uuid4().hex[:8]}"
        run_dir = (OMC_WORK_ROOT / f"uav_run_{proj_hash}_{run_nonce}").resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        work_dir_used = run_dir

        specs = [
            OmcScenarioSpec(
                scenario_id=sid,
                overrides=ov,
                output_csv_name=f"{sid}.csv",
            )
            for sid, ov in scenarios_overrides.items()
        ]
        batch = run_override_batch(
            exe_path,
            specs,
            run_dir,
            clean_stale_csv=True,
            use_override_file_threshold=0,
            timeout_per_case_s=sim_timeout_s,
        )
        if not batch.ok:
            bad = [f"{r.scenario_id}:{r.status}({r.message})" for r in batch.results if not r.ok]
            return {
                "status": "TIMEOUT" if any(r.status == "timeout" for r in batch.results) else "ERROR",
                "work_dir": run_dir,
                "issues": bad,
                "details": {"compile_info": compile_info, "batch": batch.to_dict()},
            }
        for r in batch.results:
            assert r.csv_path is not None
            csv_paths[r.scenario_id] = r.csv_path
            cols = _parse_omc_csv(r.csv_path)
            scenario_results[r.scenario_id] = _summarize_omc_csv(
                r.scenario_id,
                scenarios_overrides[r.scenario_id],
                cols,
                tip_clearance_m=tip_clear,
            )

    # Evaluate R1..R8 via mbse_core.eids.judge_eval using Step-1 cached IR (zero second disk read)
    nominal_inputs = [
        ScenarioJudgeInput(
            scenario_id="mission_lower",
            label="标称任务（前飞功耗下界）",
            metrics=_scenario_to_metrics(scenario_results["mission_lower"], tip_clear),
        ),
        ScenarioJudgeInput(
            scenario_id="mission_upper",
            label="标称任务（前飞功耗上界）",
            metrics=_scenario_to_metrics(scenario_results["mission_upper"], tip_clear),
        ),
    ]
    nominal_outcomes = evaluate_requirements(ir.requirements, nominal_inputs)
    overall_pass = all(out.status == "PASS" for out in nominal_outcomes.values())
    overall_verdict = "PASS" if overall_pass else "FAIL"

    # Evaluate CdA +/-20% sensitivity scenarios independently for disclosure & EIDS-03-SENS
    cda_minus_outcomes = evaluate_requirements(
        ir.requirements,
        [ScenarioJudgeInput("cda_minus20", "CdA -20% (上界)", _scenario_to_metrics(scenario_results["cda_minus20"], tip_clear))],
    )
    cda_plus_outcomes = evaluate_requirements(
        ir.requirements,
        [ScenarioJudgeInput("cda_plus20", "CdA +20% (上界)", _scenario_to_metrics(scenario_results["cda_plus20"], tip_clear))],
    )
    cda_minus_pass = all(o.status == "PASS" for o in cda_minus_outcomes.values())
    cda_plus_pass = all(o.status == "PASS" for o in cda_plus_outcomes.values())
    cda_plus20_sensitive = bool(overall_pass and (not cda_plus_pass))

    # Build worst-case metrics_by_key summary across nominal bounds
    low_m = scenario_results["mission_lower"]
    up_m = scenario_results["mission_upper"]
    metrics_by_key = {
        "propulsion.twr": round(min(float(low_m["twr_static"]), float(up_m["twr_static"])), 4),
        "propulsion.twr_min_dynamic": round(min(float(low_m["twr_min_dynamic"]), float(up_m["twr_min_dynamic"])), 4),
        "propulsion.dynamic_thrust_ratio": round(
            min(
                float(low_m.get("dynamic_thrust_ratio", low_m["twr_min_dynamic"])),
                float(up_m.get("dynamic_thrust_ratio", up_m["twr_min_dynamic"])),
            ),
            4,
        ),
        "battery.soc_end": round(min(float(low_m["soc_end"]), float(up_m["soc_end"])), 5),
        "battery.v_cell_min": round(min(float(low_m["v_cell_min_v"]), float(up_m["v_cell_min_v"])), 5),
        "battery.v_bus_min": round(min(float(low_m["v_bus_min_v"]), float(up_m["v_bus_min_v"])), 5),
        "battery.i_pack_max_a": round(max(float(low_m["i_pack_max_a"]), float(up_m["i_pack_max_a"])), 4),
        "esc.i_max_a": round(max(float(low_m["i_esc_max_a"]), float(up_m["i_esc_max_a"])), 4),
        "geometry.tip_clearance_m": round(tip_clear, 5),
        "mission.completed": bool(low_m["mission_completed"] and up_m["mission_completed"]),
    }

    # Check integration self-check credibility across all 4 runs
    all_int_ok = all(bool(r["integration_self_check"]["ok"]) for r in scenario_results.values())
    max_int_err = max(
        max(
            float(r["integration_self_check"]["energy_balance_rel_err"]),
            float(r["integration_self_check"]["coulomb_rel_err"]),
        )
        for r in scenario_results.values()
    )
    extrap_warn = any(bool(r["voltage_extrapolation_warn"]) for r in (low_m, up_m))

    vid, _derived_ver = ensure_current_version_matches_sysml(
        safe_dir,
        reason="simulate_modified_sysml",
        sysml_bytes=sysml_bytes,
    )
    judge_payload: dict[str, Any] = {
        "schema_version": "v15-uav-judge-1.0",
        "generated_at": _utc_now(),
        "version_id": vid,
        "backend": eff_backend,
        "model_sha256": sysml_sha,
        "verdict": overall_verdict,
        "task_conclusion": (
            f"标称双口径（下界+上界）全部 {len(nominal_outcomes)} 项需求 PASS"
            + ("（注意：CdA +20% 敏感性踩线）" if cda_plus20_sensitive else "")
            if overall_pass
            else "标称仿真未通过："
            + ", ".join(rid for rid, out in nominal_outcomes.items() if out.status != "PASS")
        ),
        "credibility": {
            "status": "PASS" if all_int_ok else "WARN",
            "max_integration_rel_err": max_int_err,
            "voltage_extrapolation_warn": extrap_warn,
            "bounds_consistent": (
                all(o.status == "PASS" for o in evaluate_requirements(ir.requirements, [nominal_inputs[0]]).values())
                == all(o.status == "PASS" for o in evaluate_requirements(ir.requirements, [nominal_inputs[1]]).values())
            ),
        },
        # Nominal 2 scenarios read directly by mbse_core.eids.judge_eval.load_judge_input for R1-R6 main verdict
        "scenarios": [
            {"scenario_id": sc.scenario_id, "label": sc.label, "metrics": sc.metrics}
            for sc in nominal_inputs
        ],
        "metrics_by_key": metrics_by_key,
        "requirements": {rid: out.to_dict() for rid, out in nominal_outcomes.items()},
        "cda_sensitivity": {
            "cda_minus20_verdict": "PASS" if cda_minus_pass else "FAIL",
            "cda_plus20_verdict": "PASS" if cda_plus_pass else "FAIL",
            "cda_plus20_sensitive": cda_plus20_sensitive,
            "cda_minus20_soc_end": float(scenario_results["cda_minus20"]["soc_end"]),
            "cda_plus20_soc_end": float(scenario_results["cda_plus20"]["soc_end"]),
            "cda_minus20_v_cell_min": float(scenario_results["cda_minus20"]["v_cell_min_v"]),
            "cda_plus20_v_cell_min": float(scenario_results["cda_plus20"]["v_cell_min_v"]),
        },
        "details": {
            "model_sha256": sysml_sha,
            "backend": eff_backend,
            "compile_info": compile_info,
            "derived_summary": derived_summary,
            "all_scenarios": {
                sid: {k: v for k, v in r.items() if k != "trajectory"}
                for sid, r in scenario_results.items()
            },
        },
    }

    judge_path = safe_dir / JUDGE_JSON_FILENAME
    judge_path.write_text(json.dumps(judge_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    traj_payload = {
        "schema_version": "v15-uav-trajectory-1.0",
        "generated_at": _utc_now(),
        "version_id": vid,
        "backend": eff_backend,
        "model_sha256": sysml_sha,
        "scenarios": {sid: r.get("trajectory", []) for sid, r in scenario_results.items()},
    }
    traj_path = safe_dir / TRAJECTORY_JSON_FILENAME
    traj_path.write_text(json.dumps(traj_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    redlines_for_svg = {
        "min_soc_end": float(derived_summary["redlines"]["min_soc_end"]),
        "v_cutoff_cell_v": float(derived_summary["redlines"]["v_cutoff_cell_v"]),
        "i_esc_max_a": float(derived_summary["redlines"]["i_esc_max_a"]),
        "i_bat_max_a": float(
            derived_summary["redlines"].get("i_bat_max_a", manifest["base_params"]["i_bat_max"])
        ),
    }
    svg_path = render_flight_profile_svg(
        scenario_results,
        title_meta={
            "verdict": overall_verdict,
            "backend": eff_backend,
            "version_id": vid,
            "dynamic_thrust_ratio": metrics_by_key["propulsion.dynamic_thrust_ratio"],
            "i_pack_max_a": metrics_by_key["battery.i_pack_max_a"],
            "r7_status": nominal_outcomes["R7"].status if "R7" in nominal_outcomes else "N/A",
            "r8_status": nominal_outcomes["R8"].status if "R8" in nominal_outcomes else "N/A",
            **derived_summary,
        },
        redlines=redlines_for_svg,
        out_path=safe_dir / FLIGHT_SVG_FILENAME,
    )

    sync_sim_artifacts_to_current_version(safe_dir, version_id=vid, expected_sha=sysml_sha)

    passed_scenarios = sum(
        1
        for sid, ok in (
            ("mission_lower", all(o.status == "PASS" for o in evaluate_requirements(ir.requirements, [nominal_inputs[0]]).values())),
            ("mission_upper", all(o.status == "PASS" for o in evaluate_requirements(ir.requirements, [nominal_inputs[1]]).values())),
            ("cda_minus20", cda_minus_pass),
            ("cda_plus20", cda_plus_pass),
        )
        if ok
    )

    return {
        "status": overall_verdict,
        "backend": eff_backend,
        "work_dir": work_dir_used,
        "csv_paths": csv_paths,
        "scenario_count": 4,
        "passed_count": passed_scenarios,
        "elapsed_s": round(time.monotonic() - t0, 4),
        "judge_path": judge_path.resolve(),
        "trajectory_path": traj_path.resolve(),
        "svg_path": svg_path.resolve(),
        "judge": judge_payload,
        "issues": [] if overall_pass else [
            f"{rid}: {out.detail}" for rid, out in nominal_outcomes.items() if out.status != "PASS"
        ],
    }


__all__ = [
    "FLIGHT_SVG_FILENAME",
    "JUDGE_JSON_FILENAME",
    "TRAJECTORY_JSON_FILENAME",
    "render_flight_profile_svg",
    "run_uav_simulation",
]
