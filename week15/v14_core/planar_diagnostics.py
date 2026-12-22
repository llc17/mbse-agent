"""V13.3 经典平面（V13Planar）仿真轨迹纯只读定量力学诊断模块。

职责：
1. 容错流式解析 V13Planar 仿真 CSV（遇到超时强杀导致的尾部截断行时记录截断行号并平滑停止，基于此前全部完整有效行定量分析）；
2. 汇总求解时间进度（sim_time_reached_s / stop_time_s / wall_duration_s / timed_out / truncated_at_line）；
3. 定位爬阶进度与停滞区段（supportStepFront/Rear、最大 xBody、stall_start_s / stall_duration_s 与停滞位姿/立面上下文）；
4. 计算双主支撑接触动力学指标（等效质量 m_eff、静压入量 delta_eq、等效阻尼比 zeta）、主轮离地弹跳频次与法向峰值冲击倍数、驱动扭矩饱和与离地空转掉零；
5. 输出确定性主病因分类（STIFF_CONTACT_CHATTER_TIMEOUT / STIFF_CONTACT_CHATTER / SIMULATION_TIMEOUT / STAIR_CLIMB_STALL / PASS_COMPLETE / SIMULATION_ERROR）及可直接执行的 PowerShell correct-design 修订命令。

说明：本模块严格只读，不向项目目录、双源码目录或仿真证据目录写入任何文件。
"""

from __future__ import annotations

from bisect import bisect_right
import csv
import json
import math
from pathlib import Path
import re
from typing import Any

if __package__:
    from . import design_tools as tools
else:
    import design_tools as tools


DIAGNOSTIC_SCHEMA_VERSION = "v13.3_planar_diag_v1"

# 确定性诊断阈值
STALL_MIN_DURATION_S = 5.0
STALL_OSCILLATORY_RANGE_M = 0.02
AIRBORNE_NORMAL_THRESHOLD_N = 1e-3
STIFF_CONTACT_K_THRESHOLD_N_M = 3.0e5
UNDERDAMPED_ZETA_THRESHOLD = 0.15
CHATTER_MIN_FLIPS = 20
CHATTER_SHORT_WINDOW_MIN_FLIPS = 10
CHATTER_MIN_FLIP_FREQ_HZ = 1.0
CHATTER_MIN_AIRBORNE_RATIO = 0.05
IMPACT_WEIGHT_MULTIPLE_THRESHOLD = 2.5
TORQUE_SAT_FRACTION = 0.98
TORQUE_DROP_FRACTION = 0.05
TORQUE_DROP_FLOOR_NM = 1.0
TORQUE_ACTIVE_FRACTION = 0.50
RECOMMENDED_CONTACT_K_RANGE_N_M = (3.0e4, 1.0e5)
RECOMMENDED_ZETA_RANGE = (0.3, 0.7)

TARGET_PARAMETERS = (
    "bodyMass",
    "lockedPitchInertia",
    "contactK",
    "contactC",
    "frictionMu",
    "slipScale",
    "torqueLimitMain",
    "torqueLimitNose",
    "speedTarget",
    "speedScale",
    "wheelInertiaMain",
    "wheelInertiaNose",
    "radiusMain",
    "radiusNose",
    "axleXNose",
    "axleZNose",
    "axleXFront",
    "axleXRear",
    "stepCount",
    "stepRise",
    "stepRun",
    "lastRise19",
    "lastRise20",
    "gap19",
    "gap20",
    "firstRiserX",
    "lastRiserX",
    "topLanding",
    "downEntryX",
    "upExitX",
    "downExitX",
    "gravity",
    "bodyDamping",
    "pitchDamping",
)

CSV_COLUMNS = (
    "time",
    "xBody",
    "zBody",
    "pitch",
    "xNose",
    "zNose",
    "xFront",
    "zFront",
    "xRear",
    "zRear",
    "noseFrontHeight",
    "normalFront",
    "normalRear",
    "topSupportFront",
    "topSupportRear",
    "supportStepFront",
    "supportStepRear",
    "torqueNose",
    "torqueFront",
    "torqueRear",
    "contactXFront",
    "contactZFront",
    "contactUpFront",
    "contactXRear",
    "contactZRear",
    "contactUpRear",
    "penetrationNose",
    "penetrationFront",
    "penetrationRear",
    "centerIntrusionNose",
    "centerIntrusionFront",
    "centerIntrusionRear",
    "maxPenetrationRatio",
    "maxCenterIntrusion",
    "energyResidualRatio",
    "mechanicalEnergy",
    "driveWork",
    "dissipatedEnergy",
)

_NUMBER_RE = tools.NUMBER
_SIM_LOG_SIGNAL_RE = re.compile(
    r"Chattering detected|LOG_ASSERT|LOG_SOLVER.*(?:error|fail)|"
    r"\b(?:Error|ERROR|Fatal|FATAL|Assertion|Abort|Division by zero|integrator failed|Simulation execution failed)\b|"
    r"\|\s*error\s*\|",
    re.IGNORECASE,
)


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _round_opt(val: float | None, digits: int = 4) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


def _ps_quote(text: str) -> str:
    return str(text).replace("`", "``").replace('"', '`"').replace("$", "`$")


def _fmt_sec(val: float | None) -> str:
    if val is None or not math.isfinite(val):
        return "未知"
    rounded = round(float(val), 2)
    if abs(rounded - round(rounded)) <= 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:g}"


def _fmt_num(val: float | None, digits: int = 3, *, signed: bool = False) -> str:
    if val is None or not math.isfinite(val):
        return "未知"
    return f"{val:+.{digits}f}" if signed else f"{val:.{digits}f}"


def _fmt_sci_or_fixed(val: float | None) -> str:
    if val is None or not math.isfinite(val):
        return "未知"
    av = abs(val)
    if av >= 1e5 or (0 < av < 1e-3):
        return f"{val:.3g}"
    if abs(val - round(val)) <= 1e-6:
        return str(int(round(val)))
    return f"{val:.4g}"


def _read_json_if_valid(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _find_latest_json(directory: Path, pattern: str) -> tuple[Path | None, dict[str, Any] | None]:
    if not directory.is_dir():
        return None, None
    files = sorted(directory.glob(pattern), key=lambda p: (p.stat().st_mtime, p.name))
    for path in reversed(files):
        data = _read_json_if_valid(path)
        if data is not None:
            return path, data
    return None, None


def _read_log_tail(path: Path, max_bytes: int = 65536) -> str:
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                raw = handle.read(max_bytes)
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1:]
            else:
                raw = handle.read()
        return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    except OSError:
        return ""


def _scan_sim_logs(sim_dir: Path, process: dict[str, Any]) -> tuple[bool, list[str]]:
    candidates: list[Path] = [
        sim_dir / "simulation.stdout.log",
        sim_dir / "simulation.stderr.log",
    ]
    for key in ("stdout", "stderr"):
        raw = process.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(Path(raw))

    seen_paths: set[str] = set()
    signals: list[str] = []
    seen_lines: set[str] = set()
    has_chattering = False
    for path in candidates:
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen_paths or not path.is_file():
            continue
        seen_paths.add(key)
        text = _read_log_tail(path)
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if "chattering detected" in line.lower():
                has_chattering = True
            if _SIM_LOG_SIGNAL_RE.search(line) and line not in seen_lines:
                seen_lines.add(line)
                signals.append(line[:220])
    return has_chattering, signals[-3:]


def _extract_mo_parameters(mo_text: str, names: tuple[str, ...]) -> tuple[dict[str, float], float | None]:
    code = re.sub(r'"(?:\\.|[^"\\])*"|/\*[\s\S]*?\*/|//[^\r\n]*', lambda m: " " * len(m[0]), mo_text)
    extracted: dict[str, float] = {}
    for name in names:
        token = re.escape(name)
        pattern = (
            rf"\bparameter\s+(?:Modelica\.Units\.SI\.)?(?:Real|Integer)\s+{token}\b"
            rf"\s*(?:\([^;]*?\)\s*)?=\s*({_NUMBER_RE})\s*;"
        )
        matches = re.findall(pattern, code)
        if len(matches) == 1:
            val = _finite_float(matches[0])
            if val is not None:
                extracted[name] = val
    stop_match = re.search(rf"\bStopTime\s*=\s*({_NUMBER_RE})", code)
    stop_time = _finite_float(stop_match.group(1)) if stop_match else None
    return extracted, stop_time


def _load_model_parameters(sources_dir: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    manifest = _read_json_if_valid(sources_dir / "manifest.json") or {}
    params: dict[str, Any] = {}
    param_sources: dict[str, str] = {}

    raw_params = manifest.get("parameters")
    if isinstance(raw_params, dict):
        for key, value in raw_params.items():
            fval = _finite_float(value)
            if fval is not None:
                params[key] = fval
                param_sources[key] = "manifest.json"

    for setting_key in ("stop_time_s", "output_interval_s", "max_step_s"):
        fval = _finite_float(manifest.get(setting_key))
        if fval is not None:
            params[setting_key] = fval
            param_sources[setting_key] = "manifest.json"

    missing_names = tuple(name for name in TARGET_PARAMETERS if name not in params)
    need_stop = "stop_time_s" not in params
    if missing_names or need_stop:
        for mo_name in ("产品装配原文.mo", "model.mo"):
            mo_path = sources_dir / mo_name
            if not mo_path.is_file():
                continue
            try:
                mo_text = mo_path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            mo_vals, mo_stop = _extract_mo_parameters(mo_text, missing_names)
            for key, fval in mo_vals.items():
                if key not in params:
                    params[key] = fval
                    param_sources[key] = mo_name
            if need_stop and mo_stop is not None and "stop_time_s" not in params:
                params["stop_time_s"] = mo_stop
                param_sources["stop_time_s"] = mo_name
            missing_names = tuple(name for name in TARGET_PARAMETERS if name not in params)
            need_stop = "stop_time_s" not in params
            if not missing_names and not need_stop:
                break

    if "gravity" not in params:
        params["gravity"] = 9.81
        param_sources["gravity"] = "default"
    return manifest, params, param_sources


def _resolve_csv_path(sim_dir: Path, tool_result: dict[str, Any]) -> Path | None:
    raw = tool_result.get("csv_path")
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw)
        if candidate.is_file():
            return candidate
        fallback = sim_dir / candidate.name
        if fallback.is_file():
            return fallback
    csvs = sorted(sim_dir.glob("*_res.csv")) or sorted(sim_dir.glob("*.csv"))
    return csvs[-1] if csvs else None


def _stream_parse_csv_tolerant(csv_path: Path) -> dict[str, Any]:
    """容错流式解析仿真 CSV：尾部被强杀截断时记录截断行号并平滑停止，返回前面所有完整有效行。"""
    rows: list[dict[str, float]] = []
    header: list[str] = []
    truncated_at_line: int | None = None
    truncation_reason: str | None = None
    available_columns: list[str] = []

    if not csv_path.is_file():
        return {
            "rows": rows,
            "available_columns": available_columns,
            "truncated_at_line": 1,
            "truncation_reason": f"轨迹 CSV 文件不存在：{csv_path}",
        }

    try:
        with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            reader = csv.reader(handle)
            try:
                raw_header = next(reader, [])
            except csv.Error as exc:
                return {
                    "rows": rows,
                    "available_columns": available_columns,
                    "truncated_at_line": 1,
                    "truncation_reason": f"CSV 表头解析失败：{exc}",
                }
            header = [name.strip() for name in raw_header]
            if not header or "time" not in header:
                return {
                    "rows": rows,
                    "available_columns": available_columns,
                    "truncated_at_line": 1,
                    "truncation_reason": "CSV 缺少表头或 time 列。",
                }
            expected_cols = len(header)
            col_indices: dict[str, int] = {}
            for col in CSV_COLUMNS:
                if col in header and col not in col_indices:
                    col_indices[col] = header.index(col)
            available_columns = sorted(col_indices.keys())
            index_items = tuple(col_indices.items())
            time_idx = col_indices["time"]

            prev_time: float | None = None
            line_no = 1
            while True:
                line_no += 1
                try:
                    raw_row = next(reader)
                except StopIteration:
                    break
                except csv.Error as exc:
                    truncated_at_line = line_no
                    truncation_reason = f"CSV 第 {line_no} 行解析异常（疑似超时强杀写入截断）：{exc}"
                    break
                if len(raw_row) != expected_cols:
                    truncated_at_line = line_no
                    truncation_reason = (
                        f"CSV 第 {line_no} 行列数与表头不同（实得 {len(raw_row)} 列，期望 {expected_cols} 列）"
                    )
                    break
                try:
                    t_val = float(raw_row[time_idx].strip())
                    if not math.isfinite(t_val):
                        raise ValueError("time 非有限数值")
                    if prev_time is not None and t_val < prev_time - 1e-12:
                        truncated_at_line = line_no
                        truncation_reason = f"CSV 第 {line_no} 行时间倒退（{t_val} < {prev_time}）"
                        break
                    parsed: dict[str, float] = {}
                    for col_name, idx in index_items:
                        val = float(raw_row[idx].strip())
                        if not math.isfinite(val):
                            raise ValueError(f"{col_name} 非有限数值")
                        parsed[col_name] = val
                except ValueError as exc:
                    truncated_at_line = line_no
                    truncation_reason = f"CSV 第 {line_no} 行数值解析失败（疑似写入截断）：{exc}"
                    break
                rows.append(parsed)
                prev_time = t_val
    except OSError as exc:
        truncated_at_line = len(rows) + 2
        truncation_reason = f"读取轨迹 CSV 发生 I/O 异常：{exc}"

    return {
        "rows": rows,
        "available_columns": available_columns,
        "truncated_at_line": truncated_at_line,
        "truncation_reason": truncation_reason,
    }


def _expand_ascent_faces(params: dict[str, Any]) -> list[float]:
    count_f = _finite_float(params.get("stepCount"))
    first_x = _finite_float(params.get("firstRiserX"))
    step_run = _finite_float(params.get("stepRun"))
    if count_f is None or first_x is None or step_run is None or count_f < 1 or not float(count_f).is_integer():
        return []
    count = int(count_f)
    if count == 1:
        return [first_x]
    gap19 = _finite_float(params.get("gap19"))
    gap20 = _finite_float(params.get("gap20"))
    if count >= 3 and gap19 is not None and gap20 is not None and gap19 > 0 and gap20 > 0:
        gaps = [step_run] * (count - 3) + [gap19, gap20]
    else:
        gaps = [step_run] * (count - 1)
    faces = [first_x]
    for g in gaps:
        faces.append(faces[-1] + g)
    return faces


def _detect_terminal_stall(
    rows: list[dict[str, float]],
    *,
    min_duration_s: float,
    span_threshold_m: float = STALL_OSCILLATORY_RANGE_M,
) -> dict[str, Any]:
    if len(rows) < 2 or "xBody" not in rows[0]:
        return {
            "detected": False,
            "start_index": 0,
            "end_index": max(0, len(rows) - 1),
            "start_s": None,
            "end_s": None,
            "duration_s": 0.0,
            "x_range_m": None,
        }
    n = len(rows)
    t_end = rows[-1]["time"]
    x_min = rows[-1]["xBody"]
    x_max = x_min
    start_idx = n - 1
    for i in range(n - 2, -1, -1):
        xv = rows[i]["xBody"]
        cmin = xv if xv < x_min else x_min
        cmax = xv if xv > x_max else x_max
        if cmax - cmin > span_threshold_m:
            break
        x_min, x_max = cmin, cmax
        start_idx = i
    duration = max(0.0, t_end - rows[start_idx]["time"])
    detected = duration >= min_duration_s
    return {
        "detected": detected,
        "start_index": start_idx,
        "end_index": n - 1,
        "start_s": rows[start_idx]["time"] if detected else None,
        "end_s": t_end if detected else None,
        "duration_s": duration if detected else 0.0,
        "x_range_m": x_max - x_min,
    }


def _describe_wheel_riser_position(x_val: float | None, radius: float | None, faces: list[float]) -> str | None:
    if x_val is None or not faces:
        return None
    r = radius if radius is not None and radius > 0 else 0.0
    front_edge = x_val + r
    rear_edge = x_val - r
    passed_count = bisect_right(faces, rear_edge)
    if passed_count >= len(faces):
        return f"已越过全部 {len(faces)} 级上行立面"
    next_step = passed_count + 1
    next_face = faces[passed_count]
    delta_front_mm = (next_face - front_edge) * 1000.0
    if abs(delta_front_mm) <= 25.0:
        return f"轮缘紧贴第 {next_step} 级立面（x={next_face:.3f} m，距立面 {delta_front_mm:+.1f} mm）"
    if front_edge > next_face:
        return f"正骑跨/挤压第 {next_step} 级立面（x={next_face:.3f} m，轮心距立面 {(next_face - x_val)*1000:+.1f} mm）"
    return f"位于第 {passed_count} 级后、第 {next_step} 级立面前（轮缘距下立面 {delta_front_mm:.1f} mm）"


def _analyze_normal_wheel(
    rows: list[dict[str, float]],
    col: str,
    start_idx: int,
    end_idx: int,
    weight_total_N: float | None,
) -> dict[str, Any] | None:
    if not rows or col not in rows[0] or start_idx > end_idx:
        return None
    window = rows[start_idx : end_idx + 1]
    n_win = len(window)
    t_span = max(0.0, window[-1]["time"] - window[0]["time"])
    airborne_samples = 0
    liftoff_count = 0
    flip_count = 0
    prev_airborne: bool | None = None
    focus_peak = 0.0
    focus_sum = 0.0
    for row in window:
        val = row[col]
        if val > focus_peak:
            focus_peak = val
        focus_sum += val
        is_airborne = val <= AIRBORNE_NORMAL_THRESHOLD_N
        if is_airborne:
            airborne_samples += 1
        if prev_airborne is not None and is_airborne != prev_airborne:
            flip_count += 1
            if is_airborne:
                liftoff_count += 1
        prev_airborne = is_airborne

    full_peak = max((row[col] for row in rows), default=0.0)
    full_airborne = sum(1 for row in rows if row[col] <= AIRBORNE_NORMAL_THRESHOLD_N)
    airborne_ratio = airborne_samples / n_win if n_win > 0 else 0.0
    flip_freq_hz = (flip_count / t_span) if t_span > 1e-9 else 0.0
    peak_mult = (full_peak / weight_total_N) if (weight_total_N and weight_total_N > 0) else None
    focus_peak_mult = (focus_peak / weight_total_N) if (weight_total_N and weight_total_N > 0) else None
    return {
        "column": col,
        "airborne_samples": airborne_samples,
        "airborne_ratio": airborne_ratio,
        "full_run_airborne_ratio": full_airborne / len(rows),
        "airborne_liftoff_count": liftoff_count,
        "contact_flip_count": flip_count,
        "flip_freq_hz": flip_freq_hz,
        "mean_normal_N": focus_sum / n_win if n_win > 0 else 0.0,
        "focus_peak_normal_N": focus_peak,
        "peak_normal_N": full_peak,
        "focus_peak_normal_weight_multiple": focus_peak_mult,
        "peak_normal_weight_multiple": peak_mult,
    }


def _analyze_torque_wheel(
    rows: list[dict[str, float]],
    torque_col: str,
    normal_col: str | None,
    torque_limit: float | None,
    start_idx: int,
    end_idx: int,
) -> dict[str, Any] | None:
    if not rows or torque_col not in rows[0] or start_idx > end_idx:
        return None
    window = rows[start_idx : end_idx + 1]
    n_win = len(window)
    has_normal = bool(normal_col and normal_col in rows[0])
    sat_threshold = (torque_limit * TORQUE_SAT_FRACTION) if (torque_limit and torque_limit > 0) else None
    drop_threshold = (
        max(TORQUE_DROP_FLOOR_NM, torque_limit * TORQUE_DROP_FRACTION)
        if (torque_limit and torque_limit > 0)
        else TORQUE_DROP_FLOOR_NM
    )
    active_threshold = (
        torque_limit * TORQUE_ACTIVE_FRACTION
        if (torque_limit and torque_limit > 0)
        else 5.0
    )

    sat_count = 0
    drop_zero_count = 0
    airborne_drop_count = 0
    drop_events = 0
    was_active = False
    abs_sum = 0.0
    peak_abs = 0.0
    for row in window:
        av = abs(row[torque_col])
        abs_sum += av
        if av > peak_abs:
            peak_abs = av
        if sat_threshold is not None and av >= sat_threshold:
            sat_count += 1
        is_drop = av <= drop_threshold
        if is_drop:
            drop_zero_count += 1
            if has_normal and row[normal_col] <= AIRBORNE_NORMAL_THRESHOLD_N:
                airborne_drop_count += 1
            if was_active:
                drop_events += 1
                was_active = False
        elif av >= active_threshold:
            was_active = True

    return {
        "column": torque_col,
        "torque_limit_Nm": torque_limit,
        "saturated_ratio": (sat_count / n_win) if (sat_threshold is not None and n_win > 0) else None,
        "drop_to_zero_ratio": (drop_zero_count / n_win) if n_win > 0 else 0.0,
        "airborne_torque_drop_ratio": (airborne_drop_count / n_win) if (has_normal and n_win > 0) else None,
        "torque_drop_events": drop_events,
        "mean_abs_torque_Nm": (abs_sum / n_win) if n_win > 0 else 0.0,
        "peak_abs_torque_Nm": peak_abs,
    }


def _recompute_health_metrics(rows: list[dict[str, float]], params: dict[str, Any]) -> dict[str, Any]:
    if not rows:
        return {
            "max_penetration_ratio": None,
            "max_center_intrusion_m": None,
            "max_energy_residual_ratio": None,
        }
    max_pen: float | None = None
    if "maxPenetrationRatio" in rows[0]:
        max_pen = max(abs(r["maxPenetrationRatio"]) for r in rows)
    else:
        ratios: list[float] = []
        for col, rkey in (
            ("penetrationFront", "radiusMain"),
            ("penetrationRear", "radiusMain"),
            ("penetrationNose", "radiusNose"),
        ):
            rad = _finite_float(params.get(rkey))
            if col in rows[0] and rad and rad > 0:
                ratios.append(max(r[col] / rad for r in rows))
        if ratios:
            max_pen = max(ratios)

    max_intr: float | None = None
    if "maxCenterIntrusion" in rows[0]:
        max_intr = max(abs(r["maxCenterIntrusion"]) for r in rows)
    else:
        intrs = [
            max(r[col] for r in rows)
            for col in ("centerIntrusionFront", "centerIntrusionRear", "centerIntrusionNose")
            if col in rows[0]
        ]
        if intrs:
            max_intr = max(intrs)

    max_eres: float | None = None
    if {"mechanicalEnergy", "driveWork", "dissipatedEnergy"}.issubset(rows[0].keys()):
        r0 = rows[0]
        e0, w0, d0 = r0["mechanicalEnergy"], r0["driveWork"], r0["dissipatedEnergy"]
        worst = 0.0
        for row in rows:
            de = row["mechanicalEnergy"] - e0
            dw = row["driveWork"] - w0
            dd = row["dissipatedEnergy"] - d0
            denom = max(1.0, abs(de) + abs(dw) + dd)
            ratio = abs(de - dw + dd) / denom
            if math.isfinite(ratio) and ratio > worst:
                worst = ratio
        max_eres = worst
    elif "energyResidualRatio" in rows[0]:
        max_eres = max(abs(r["energyResidualRatio"]) for r in rows)

    return {
        "max_penetration_ratio": _round_opt(max_pen, 6),
        "max_center_intrusion_m": _round_opt(max_intr, 9),
        "max_energy_residual_ratio": _round_opt(max_eres, 6),
    }


def _build_correct_design_command(project_name: str, feedback: str) -> str:
    try:
        if __package__:
            from .v13_project_cli import cli_cmd
        else:
            from v13_project_cli import cli_cmd
        cmd = cli_cmd()
    except Exception:
        cmd = ".\\v14.ps1"
    return (
        f'{cmd} correct-design "{_ps_quote(project_name)}" '
        f'--feedback "{_ps_quote(feedback)}" --live'
    )


def diagnose_planar_simulation(
    project: Path,
    sources_dir: Path,
    sim_dir: Path,
    readback_record: dict[str, Any] | None = None,
    trajectory_record: dict[str, Any] | None = None,
    *,
    tool_result_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对单次 V13Planar 仿真目录执行纯只读定量力学诊断并返回结构化报告字典。"""
    project_path = Path(project)
    sources_path = Path(sources_dir)
    sim_path = Path(sim_dir)

    if isinstance(tool_result_override, dict):
        tool_result = dict(tool_result_override)
    else:
        tool_result_path = sim_path / "tool-result.json"
        tool_result = _read_json_if_valid(tool_result_path)
        if tool_result is None:
            raise ValueError(f"仿真证据目录缺少有效的 tool-result.json：{tool_result_path}")

    readback_path: Path | None = None
    if readback_record is None:
        readback_path, readback_record = _find_latest_json(sim_path, "readback-*.json")
    trajectory_path: Path | None = None
    if trajectory_record is None:
        trajectory_path, trajectory_record = _find_latest_json(sim_path, "trajectory-*.json")

    manifest, params, param_sources = _load_model_parameters(sources_path)

    process = tool_result.get("process") if isinstance(tool_result.get("process"), dict) else {}
    sim_status = str(tool_result.get("status") or "UNKNOWN")
    sim_error = str(process.get("error") or "").strip() or None
    timed_out = (process.get("timed_out") is True) or (sim_error == "TimeoutExpired")
    timeout_s = _finite_float(process.get("timeout_s"))
    wall_duration_s = _finite_float(process.get("duration_s"))
    returncode = process.get("returncode")
    log_chattering, log_tail_lines = _scan_sim_logs(sim_path, process)

    csv_path = _resolve_csv_path(sim_path, tool_result)
    if csv_path is not None:
        parsed_csv = _stream_parse_csv_tolerant(csv_path)
    else:
        parsed_csv = {
            "rows": [],
            "available_columns": [],
            "truncated_at_line": None,
            "truncation_reason": "仿真回执未记录有效的轨迹 CSV 路径。",
        }
    rows: list[dict[str, float]] = parsed_csv["rows"]
    truncated_at_line: int | None = parsed_csv["truncated_at_line"]
    truncation_reason: str | None = parsed_csv["truncation_reason"]

    stop_time_s = _finite_float(params.get("stop_time_s"))
    sim_time_start_s = rows[0]["time"] if rows else None
    sim_time_reached_s = rows[-1]["time"] if rows else None
    progress_ratio = (
        min(1.0, max(0.0, sim_time_reached_s / stop_time_s))
        if (sim_time_reached_s is not None and stop_time_s and stop_time_s > 0)
        else None
    )
    window_covered = bool(
        len(rows) >= 2
        and sim_time_start_s is not None
        and abs(sim_time_start_s) <= 1e-9
        and (
            stop_time_s is None
            or (sim_time_reached_s is not None and abs(sim_time_reached_s - stop_time_s) <= 1e-7)
        )
        and truncated_at_line is None
    )
    realtime_factor = (
        (sim_time_reached_s / wall_duration_s)
        if (sim_time_reached_s is not None and wall_duration_s and wall_duration_s > 0)
        else None
    )

    solver_progress = {
        "sim_status": sim_status,
        "timed_out": timed_out,
        "timeout_s": timeout_s,
        "wall_duration_s": _round_opt(wall_duration_s, 3),
        "sim_error": sim_error,
        "returncode": returncode,
        "sim_time_start_s": _round_opt(sim_time_start_s, 4),
        "sim_time_reached_s": _round_opt(sim_time_reached_s, 4),
        "stop_time_s": stop_time_s,
        "progress_ratio": _round_opt(progress_ratio, 4),
        "window_covered": window_covered,
        "realtime_factor": _round_opt(realtime_factor, 4),
        "valid_rows": len(rows),
        "truncated_at_line": truncated_at_line,
        "truncation_reason": truncation_reason,
        "csv_path": str(csv_path) if csv_path is not None else None,
        "solver_log_chattering": log_chattering,
        "solver_log_tail_lines": log_tail_lines,
    }

    # 爬阶与停滞定位
    step_count_f = _finite_float(params.get("stepCount"))
    step_count = int(step_count_f) if (step_count_f is not None and float(step_count_f).is_integer()) else None
    max_step_front = int(round(max((r["supportStepFront"] for r in rows), default=0.0))) if (rows and "supportStepFront" in rows[0]) else 0
    max_step_rear = int(round(max((r["supportStepRear"] for r in rows), default=0.0))) if (rows and "supportStepRear" in rows[0]) else 0

    radius_main = _finite_float(params.get("radiusMain"))
    radius_nose = _finite_float(params.get("radiusNose"))
    up_exit_x = _finite_float(params.get("upExitX"))
    down_exit_x = _finite_float(params.get("downExitX"))
    ascent_faces = _expand_ascent_faces(params)

    traj_events = trajectory_record.get("events") if isinstance(trajectory_record, dict) else None
    traj_task = trajectory_record.get("task") if isinstance(trajectory_record, dict) else None
    traj_conclusion = traj_task.get("conclusion") if isinstance(traj_task, dict) else None
    traj_analysis_status = trajectory_record.get("analysis_status") if isinstance(trajectory_record, dict) else None

    ascent_confirmed_steps: int | None = None
    ascent_completed: bool | None = None
    descent_completed: bool | None = None
    if isinstance(traj_events, dict):
        asc_ev = traj_events.get("ascent")
        if isinstance(asc_ev, dict):
            if asc_ev.get("last_confirmed_step") is not None:
                ascent_confirmed_steps = int(asc_ev["last_confirmed_step"])
            if asc_ev.get("completed") is not None:
                ascent_completed = bool(asc_ev["completed"])
        des_ev = traj_events.get("descent")
        if isinstance(des_ev, dict):
            if des_ev.get("entered_after_up_exit") is not None and des_ev.get("departed_after_entry") is not None:
                descent_completed = bool(des_ev["entered_after_up_exit"] and des_ev["departed_after_entry"])
            elif des_ev.get("completed") is not None:
                descent_completed = bool(des_ev["completed"])

    if ascent_completed is None and rows and up_exit_x is not None and radius_main is not None and "xRear" in rows[0]:
        ascent_completed = any(r["xRear"] - radius_main > up_exit_x for r in rows)
    if descent_completed is None and rows and down_exit_x is not None and radius_main is not None and "xRear" in rows[0]:
        def _all_past_down(r: dict[str, float]) -> bool:
            ok = r["xRear"] - radius_main > down_exit_x
            if "xFront" in r:
                ok = ok and (r["xFront"] - radius_main > down_exit_x)
            if "xNose" in r and radius_nose is not None:
                ok = ok and (r["xNose"] - radius_nose > down_exit_x)
            return ok
        descent_completed = any(_all_past_down(r) for r in rows)

    if isinstance(traj_conclusion, str) and traj_conclusion.strip():
        task_completed = bool(traj_conclusion == "完成" and traj_analysis_status == "PASS" and not timed_out)
    else:
        task_completed = bool(
            sim_status == "PASS"
            and not timed_out
            and window_covered
            and ascent_completed is True
            and descent_completed is True
        )

    max_x_body: float | None = None
    max_x_time: float | None = None
    start_x_body: float | None = None
    end_x_body: float | None = None
    net_x: float | None = None
    if rows and "xBody" in rows[0]:
        start_x_body = rows[0]["xBody"]
        end_x_body = rows[-1]["xBody"]
        net_x = end_x_body - start_x_body
        best_x_idx = max(range(len(rows)), key=lambda i: rows[i]["xBody"])
        max_x_body = rows[best_x_idx]["xBody"]
        max_x_time = rows[best_x_idx]["time"]

    max_z_body = max((r["zBody"] for r in rows), default=None) if (rows and "zBody" in rows[0]) else None
    end_z_body = rows[-1]["zBody"] if (rows and "zBody" in rows[0]) else None
    max_abs_pitch_deg = (
        math.degrees(max(abs(r["pitch"]) for r in rows))
        if (rows and "pitch" in rows[0])
        else None
    )
    end_pitch_rad = rows[-1]["pitch"] if (rows and "pitch" in rows[0]) else None
    end_pitch_deg = math.degrees(end_pitch_rad) if end_pitch_rad is not None else None

    total_sim_span = (sim_time_reached_s - sim_time_start_s) if (sim_time_reached_s is not None and sim_time_start_s is not None) else 0.0
    min_stall_s = (
        min(STALL_MIN_DURATION_S, max(2.0, 0.5 * total_sim_span))
        if (timed_out and 0.0 < total_sim_span < 10.0)
        else STALL_MIN_DURATION_S
    )
    stall_raw = _detect_terminal_stall(rows, min_duration_s=min_stall_s)
    stall_detected = bool(stall_raw["detected"] and not task_completed)

    stall_pose: dict[str, Any] | None = None
    stall_riser_context: dict[str, str | None] = {"Front": None, "Rear": None}
    if rows:
        pose_row = rows[-1]
        stall_pose = {
            "xBody_m": _round_opt(pose_row.get("xBody"), 4),
            "zBody_m": _round_opt(pose_row.get("zBody"), 4),
            "xFront_m": _round_opt(pose_row.get("xFront"), 4),
            "zFront_m": _round_opt(pose_row.get("zFront"), 4),
            "xRear_m": _round_opt(pose_row.get("xRear"), 4),
            "zRear_m": _round_opt(pose_row.get("zRear"), 4),
            "xNose_m": _round_opt(pose_row.get("xNose"), 4),
            "zNose_m": _round_opt(pose_row.get("zNose"), 4),
            "pitch_rad": _round_opt(pose_row.get("pitch"), 4),
            "pitch_deg": _round_opt(math.degrees(pose_row["pitch"]), 2) if "pitch" in pose_row else None,
        }
        stall_riser_context = {
            "Front": _describe_wheel_riser_position(pose_row.get("xFront"), radius_main, ascent_faces),
            "Rear": _describe_wheel_riser_position(pose_row.get("xRear"), radius_main, ascent_faces),
        }

    climbing_and_stall = {
        "step_count": step_count,
        "max_support_step_front": max_step_front,
        "max_support_step_rear": max_step_rear,
        "ascent_confirmed_steps": ascent_confirmed_steps,
        "ascent_completed": ascent_completed,
        "descent_completed": descent_completed,
        "task_completed": task_completed,
        "start_x_body_m": _round_opt(start_x_body, 4),
        "end_x_body_m": _round_opt(end_x_body, 4),
        "net_x_m": _round_opt(net_x, 4),
        "max_x_body_m": _round_opt(max_x_body, 4),
        "max_x_body_time_s": _round_opt(max_x_time, 3),
        "max_z_body_m": _round_opt(max_z_body, 4),
        "end_z_body_m": _round_opt(end_z_body, 4),
        "max_abs_pitch_deg": _round_opt(max_abs_pitch_deg, 2),
        "end_pitch_deg": _round_opt(end_pitch_deg, 2),
        "stall_detected": stall_detected,
        "stall_start_s": _round_opt(stall_raw["start_s"], 3) if stall_detected else None,
        "stall_end_s": _round_opt(stall_raw["end_s"], 3) if stall_detected else None,
        "stall_duration_s": _round_opt(stall_raw["duration_s"], 3) if stall_detected else 0.0,
        "stall_x_range_m": _round_opt(stall_raw["x_range_m"], 5) if stall_detected else None,
        "stall_pose": stall_pose,
        "stall_riser_context": stall_riser_context,
    }

    # 接触刚度与高频弹跳诊断
    body_mass = _finite_float(params.get("bodyMass"))
    gravity = _finite_float(params.get("gravity")) or 9.81
    contact_k = _finite_float(params.get("contactK"))
    contact_c = _finite_float(params.get("contactC"))
    friction_mu = _finite_float(params.get("frictionMu"))
    torque_limit_main = _finite_float(params.get("torqueLimitMain"))
    torque_limit_nose = _finite_float(params.get("torqueLimitNose"))

    m_eff = (body_mass / 2.0) if (body_mass and body_mass > 0) else None
    weight_total_N = (body_mass * gravity) if (body_mass and body_mass > 0) else None
    static_load_per_main_N = (m_eff * gravity) if m_eff is not None else None
    static_penetration_mm = (
        (m_eff * gravity / contact_k) * 1000.0
        if (m_eff is not None and contact_k and contact_k > 0)
        else None
    )
    damping_ratio_zeta = (
        contact_c / (2.0 * math.sqrt(contact_k * m_eff))
        if (m_eff is not None and contact_k and contact_k > 0 and contact_c is not None and contact_c >= 0)
        else None
    )
    natural_freq_hz = (
        math.sqrt(contact_k / m_eff) / (2.0 * math.pi)
        if (m_eff is not None and contact_k and contact_k > 0)
        else None
    )
    stiffness_too_high = bool(contact_k is not None and contact_k > STIFF_CONTACT_K_THRESHOLD_N_M)
    underdamped = bool(damping_ratio_zeta is not None and damping_ratio_zeta < UNDERDAMPED_ZETA_THRESHOLD)

    rec_c_range_for_50k: list[float] | None = None
    if m_eff is not None:
        c_crit_50k = 2.0 * math.sqrt(5.0e4 * m_eff)
        rec_c_range_for_50k = [
            round(RECOMMENDED_ZETA_RANGE[0] * c_crit_50k, 1),
            round(RECOMMENDED_ZETA_RANGE[1] * c_crit_50k, 1),
        ]

    if stall_detected and (stall_raw["end_index"] - stall_raw["start_index"] + 1) >= 10:
        win_start = stall_raw["start_index"]
        win_end = stall_raw["end_index"]
        win_mode = "stall_window"
    else:
        win_start = 0
        win_end = max(0, len(rows) - 1)
        win_mode = "full_run"
    win_start_s = rows[win_start]["time"] if rows else None
    win_end_s = rows[win_end]["time"] if rows else None
    win_duration_s = (win_end_s - win_start_s) if (win_start_s is not None and win_end_s is not None) else 0.0
    win_samples = (win_end - win_start + 1) if rows else 0

    normal_stats: dict[str, Any] = {}
    for wname, col in (("Front", "normalFront"), ("Rear", "normalRear")):
        st = _analyze_normal_wheel(rows, col, win_start, win_end, weight_total_N)
        if st is not None:
            normal_stats[wname] = {
                **st,
                "airborne_ratio": round(st["airborne_ratio"], 4),
                "full_run_airborne_ratio": round(st["full_run_airborne_ratio"], 4),
                "flip_freq_hz": round(st["flip_freq_hz"], 2),
                "mean_normal_N": round(st["mean_normal_N"], 2),
                "focus_peak_normal_N": round(st["focus_peak_normal_N"], 2),
                "peak_normal_N": round(st["peak_normal_N"], 2),
                "focus_peak_normal_weight_multiple": _round_opt(st["focus_peak_normal_weight_multiple"], 3),
                "peak_normal_weight_multiple": _round_opt(st["peak_normal_weight_multiple"], 3),
            }

    torque_stats: dict[str, Any] = {}
    for wname, tcol, ncol, tlim in (
        ("Front", "torqueFront", "normalFront", torque_limit_main),
        ("Rear", "torqueRear", "normalRear", torque_limit_main),
        ("Nose", "torqueNose", None, torque_limit_nose),
    ):
        tst = _analyze_torque_wheel(rows, tcol, ncol, tlim, win_start, win_end)
        if tst is not None:
            torque_stats[wname] = {
                **tst,
                "saturated_ratio": _round_opt(tst["saturated_ratio"], 4),
                "drop_to_zero_ratio": round(tst["drop_to_zero_ratio"], 4),
                "airborne_torque_drop_ratio": _round_opt(tst["airborne_torque_drop_ratio"], 4),
                "mean_abs_torque_Nm": round(tst["mean_abs_torque_Nm"], 2),
                "peak_abs_torque_Nm": round(tst["peak_abs_torque_Nm"], 2),
            }

    max_flips = max((st["contact_flip_count"] for st in normal_stats.values()), default=0)
    max_liftoffs = max((st["airborne_liftoff_count"] for st in normal_stats.values()), default=0)
    max_flip_freq_hz = max((st["flip_freq_hz"] for st in normal_stats.values()), default=0.0)
    max_airborne_ratio = max((st["airborne_ratio"] for st in normal_stats.values()), default=0.0)
    peak_multiples = [
        st["peak_normal_weight_multiple"]
        for st in normal_stats.values()
        if st.get("peak_normal_weight_multiple") is not None
    ]
    max_peak_weight_mult = max(peak_multiples) if peak_multiples else None

    min_flips_needed = CHATTER_SHORT_WINDOW_MIN_FLIPS if win_duration_s < 10.0 else CHATTER_MIN_FLIPS
    chattering_detected = bool(
        (max_flips >= min_flips_needed and max_flip_freq_hz >= CHATTER_MIN_FLIP_FREQ_HZ and max_airborne_ratio >= CHATTER_MIN_AIRBORNE_RATIO)
        or (log_chattering and max_airborne_ratio >= CHATTER_MIN_AIRBORNE_RATIO)
    )
    airborne_freespin_detected = any(
        (
            (torque_stats.get(w) or {}).get("airborne_torque_drop_ratio") is not None
            and (torque_stats[w]["airborne_torque_drop_ratio"] >= 0.05)
            and (torque_stats[w]["torque_drop_events"] >= 5)
        )
        for w in ("Front", "Rear")
        if w in torque_stats
    )

    contact_and_chatter = {
        "analysis_window_mode": win_mode,
        "analysis_window_s": [_round_opt(win_start_s, 3), _round_opt(win_end_s, 3)],
        "analysis_window_duration_s": _round_opt(win_duration_s, 3),
        "analysis_window_samples": win_samples,
        "m_eff_kg": _round_opt(m_eff, 3),
        "weight_total_N": _round_opt(weight_total_N, 2),
        "static_load_per_main_N": _round_opt(static_load_per_main_N, 2),
        "contact_k_N_m": contact_k,
        "contact_c_N_s_m": contact_c,
        "static_penetration_mm": _round_opt(static_penetration_mm, 3),
        "damping_ratio_zeta": _round_opt(damping_ratio_zeta, 4),
        "natural_freq_hz": _round_opt(natural_freq_hz, 2),
        "stiffness_too_high": stiffness_too_high,
        "underdamped": underdamped,
        "recommended_contact_k_range_N_m": list(RECOMMENDED_CONTACT_K_RANGE_N_M),
        "recommended_damping_ratio_range": list(RECOMMENDED_ZETA_RANGE),
        "recommended_contact_c_at_50k_N_s_m": rec_c_range_for_50k,
        "chattering_detected": chattering_detected,
        "airborne_freespin_detected": airborne_freespin_detected,
        "max_contact_flip_count": max_flips,
        "max_airborne_liftoff_count": max_liftoffs,
        "max_flip_freq_hz": _round_opt(max_flip_freq_hz, 2),
        "max_airborne_ratio": _round_opt(max_airborne_ratio, 4),
        "max_peak_normal_weight_multiple": _round_opt(max_peak_weight_mult, 3),
        "normal_forces": normal_stats,
        "drive_torques": torque_stats,
    }

    health = _recompute_health_metrics(rows, params)
    health_summary = {
        **health,
        "readback_status": readback_record.get("status") if isinstance(readback_record, dict) else None,
        "readback_reason": readback_record.get("reason") if isinstance(readback_record, dict) else None,
        "readback_path": str(readback_path) if readback_path is not None else (
            readback_record.get("evidence_path") if isinstance(readback_record, dict) else None
        ),
        "trajectory_analysis_status": traj_analysis_status,
        "trajectory_conclusion": traj_conclusion,
        "trajectory_path": str(trajectory_path) if trajectory_path is not None else None,
    }

    # 主病因分类与可执行修订建议
    stiff_or_underdamped = bool(stiffness_too_high or underdamped)
    bounce_evident = bool(
        chattering_detected
        or (max_flips >= CHATTER_SHORT_WINDOW_MIN_FLIPS and max_airborne_ratio >= CHATTER_MIN_AIRBORNE_RATIO)
        or (
            max_peak_weight_mult is not None
            and max_peak_weight_mult >= IMPACT_WEIGHT_MULTIPLE_THRESHOLD
            and max_airborne_ratio >= CHATTER_MIN_AIRBORNE_RATIO
        )
    )
    credibility_ok = (
        (health["max_penetration_ratio"] is None or health["max_penetration_ratio"] <= 0.20 + 1e-9)
        and (health["max_center_intrusion_m"] is None or health["max_center_intrusion_m"] <= 1e-7)
        and (health["max_energy_residual_ratio"] is None or health["max_energy_residual_ratio"] <= 0.01)
    )

    project_name = project_path.name
    evidence_points: list[str] = []
    recommendations: list[str] = []
    recommended_command: str | None = None
    governance_note: str | None = (
        "注意：调整物理参数属于实质性设计修订，执行 correct-design 后须经 review 复核并由人工重新 confirm，再重新 generate/parse/compile/simulate。"
    )
    stall_subcause: str | None = None

    if timed_out and (chattering_detected or (stiff_or_underdamped and bounce_evident)):
        root_cause_code = "STIFF_CONTACT_CHATTER_TIMEOUT"
        root_cause_label = "高接触刚度/欠阻尼引发高频离地弹跳与仿真超时"
        stall_subcause = "stiff_contact_chatter"
        front_n = normal_stats.get("Front") or {}
        rear_n = normal_stats.get("Rear") or {}
        dom_wheel = "前主轮" if (front_n.get("airborne_ratio", 0.0) >= rear_n.get("airborne_ratio", 0.0)) else "后主轮"
        dom_st = front_n if dom_wheel == "前主轮" else rear_n

        evidence_points.append(
            f"仿真在墙钟 {_fmt_sec(wall_duration_s)} s（超时阈值 {_fmt_sec(timeout_s)} s）因 TimeoutExpired 被强杀，"
            f"仅推进至 t={_fmt_sec(sim_time_reached_s)} s / {_fmt_sec(stop_time_s)} s"
            + (f"（CSV 第 {truncated_at_line} 行截断）" if truncated_at_line else "")
            + "。"
        )
        if contact_k is not None and contact_c is not None and static_penetration_mm is not None and damping_ratio_zeta is not None:
            evidence_points.append(
                f"接触参数严重偏硬/欠阻尼：contactK={_fmt_sci_or_fixed(contact_k)} N/m"
                f"（双主支撑 m_eff={m_eff:.2f} kg，静压入仅 {static_penetration_mm:.2f} mm），"
                f"contactC={_fmt_sci_or_fixed(contact_c)} N·s/m（等效阻尼比 ζ={damping_ratio_zeta:.3f} < 0.15）。"
            )
        if stall_detected:
            evidence_points.append(
                f"车辆自 t={stall_raw['start_s']:.2f} s 起停滞长达 {stall_raw['duration_s']:.1f} s"
                f"（最高 xBody={_fmt_num(max_x_body, 3)} m，最高支撑级 前轮第 {max_step_front} 级 / 后轮第 {max_step_rear} 级）。"
            )
        if dom_st:
            evidence_points.append(
                f"停滞窗高频离地弹跳：{dom_wheel}离地占比 {dom_st['airborne_ratio']*100:.1f}%、"
                f"接触翻转 {dom_st['contact_flip_count']} 次（{dom_st['flip_freq_hz']:.1f} Hz），"
                f"法向力峰值达 {dom_st['peak_normal_N']:.1f} N"
                + (f"（整车重力的 {max_peak_weight_mult:.2f} 倍）" if max_peak_weight_mult is not None else "")
                + "。"
            )
        if airborne_freespin_detected:
            evidence_points.append(
                "主轮反复离地后因轮惯量小瞬间空转超速，导致驱动扭矩周期性掉零并重新饱和冲击，同时使 DASSL 求解器高频触发事件大幅降速直至超时。"
            )

        c_hint = (
            f"（以 K=5e4 N/m 计对应 contactC≈{rec_c_range_for_50k[0]:.0f}–{rec_c_range_for_50k[1]:.0f} N·s/m）"
            if rec_c_range_for_50k
            else ""
        )
        summary = (
            f"高接触刚度（contactK={_fmt_sci_or_fixed(contact_k)} N/m）与欠阻尼"
            f"（ζ={damping_ratio_zeta:.3f}）导致车辆在第 {max(max_step_front, max_step_rear)} 级台阶附近发生高频离地弹跳与空转冲击，"
            f"拖慢 DASSL 积分直至 {_fmt_sec(timeout_s)} s 超时强杀（仅达 {_fmt_sec(sim_time_reached_s)}/{_fmt_sec(stop_time_s)} s）。"
            if (damping_ratio_zeta is not None)
            else f"主轮在爬阶停滞区发生高频离地弹跳（最高 {max_flips} 次翻转），拖慢 DASSL 积分直至 {_fmt_sec(timeout_s)} s 超时强杀。"
        )
        recommendations = [
            f"将轮地接触刚度 contactK 降至橡胶胎柔性压入量级 3e4–1e5 N/m（例如 5e4 N/m，静压入约 4–14 mm），消除刚性碰撞尖峰。",
            f"按等效阻尼比 ζ=0.3–0.7 重新匹配接触阻尼 contactC{c_hint}，抑制离地弹跳与高频事件抖振。",
            "如需保留当前轮径/扭矩不变，先单独修正 contactK 与 contactC 并重新仿真，以区分弹跳数值失速与真实爬阶能力瓶颈。",
        ]
        fb_parts = [
            f"V13Planar 只读诊断确认高接触刚度（contactK={_fmt_sci_or_fixed(contact_k)} N/m",
        ]
        if static_penetration_mm is not None:
            fb_parts.append(f"，静压入 {static_penetration_mm:.2f} mm")
        fb_parts.append(f"）与欠阻尼（contactC={_fmt_sci_or_fixed(contact_c)} N·s/m")
        if damping_ratio_zeta is not None:
            fb_parts.append(f"，等效阻尼比 zeta={damping_ratio_zeta:.3f}")
        fb_parts.append(
            f"）在爬阶停滞期引发高频离地弹跳（{dom_wheel}离地占比 {dom_st.get('airborne_ratio', 0.0)*100:.1f}%、"
            f"翻转 {dom_st.get('contact_flip_count', max_flips)} 次"
        )
        if max_peak_weight_mult is not None:
            fb_parts.append(f"，法向峰值达 {max_peak_weight_mult:.2f} 倍车重")
        fb_parts.append(
            f"）并拖慢求解致 {_fmt_sec(timeout_s)} s 超时。请将 contactK 下调至橡胶胎柔性量级 3e4–1e5 N/m（建议 5e4 N/m），"
            f"并按等效阻尼比 0.3–0.7 匹配 contactC{c_hint}，消除高频弹跳后重新审阅确认并仿真。"
        )
        recommended_command = _build_correct_design_command(project_name, "".join(fb_parts))

    elif (not timed_out) and (not task_completed) and stiff_or_underdamped and bounce_evident:
        root_cause_code = "STIFF_CONTACT_CHATTER"
        root_cause_label = "高接触刚度/欠阻尼引发高频离地弹跳导致爬阶失败"
        stall_subcause = "stiff_contact_chatter"
        c_hint = (
            f"（以 K=5e4 N/m 计对应 contactC≈{rec_c_range_for_50k[0]:.0f}–{rec_c_range_for_50k[1]:.0f} N·s/m）"
            if rec_c_range_for_50k
            else ""
        )
        evidence_points.append(
            f"接触刚度 contactK={_fmt_sci_or_fixed(contact_k)} N/m、contactC={_fmt_sci_or_fixed(contact_c)} N·s/m"
            + (f"（静压入 {static_penetration_mm:.2f} mm，ζ={damping_ratio_zeta:.3f}）" if (static_penetration_mm is not None and damping_ratio_zeta is not None) else "")
            + "。"
        )
        evidence_points.append(
            f"分析窗内主轮离地占比最高 {max_airborne_ratio*100:.1f}%、接触翻转 {max_flips} 次（{max_flip_freq_hz:.1f} Hz）"
            + (f"，峰值冲击 {max_peak_weight_mult:.2f} 倍车重。" if max_peak_weight_mult is not None else "。")
        )
        summary = (
            f"仿真虽未超时，但过高的接触刚度与欠阻尼引发主轮高频离地弹跳（最高离地占比 {max_airborne_ratio*100:.1f}%、"
            f"翻转 {max_flips} 次），破坏爬阶牵引连续性并导致任务未完成。"
        )
        recommendations = [
            "将 contactK 降至 3e4–1e5 N/m（橡胶胎柔性压入量级），避免刚性冲击弹跳。",
            f"按等效阻尼比 ζ=0.3–0.7 调整 contactC{c_hint}。",
        ]
        feedback = (
            f"V13Planar 诊断发现高接触刚度（contactK={_fmt_sci_or_fixed(contact_k)} N/m）与欠阻尼"
            f"（contactC={_fmt_sci_or_fixed(contact_c)} N·s/m，zeta={damping_ratio_zeta:.3f}）引发主轮高频离地弹跳"
            f"（离地占比 {max_airborne_ratio*100:.1f}%、翻转 {max_flips} 次）导致爬阶失败；"
            f"请将 contactK 调整至 3e4–1e5 N/m（建议 5e4 N/m）并按阻尼比 0.3–0.7 匹配 contactC{c_hint}。"
            if damping_ratio_zeta is not None
            else f"V13Planar 诊断发现主轮高频离地弹跳（离地占比 {max_airborne_ratio*100:.1f}%、翻转 {max_flips} 次），"
                 f"请将 contactK 调整至 3e4–1e5 N/m 并按阻尼比 0.3–0.7 匹配 contactC{c_hint}。"
        )
        recommended_command = _build_correct_design_command(project_name, feedback)

    elif timed_out:
        root_cause_code = "SIMULATION_TIMEOUT"
        root_cause_label = "仿真运行超时被强制终止（非接触弹跳主导）"
        evidence_points.append(
            f"仿真在 {_fmt_sec(wall_duration_s)} s（超时上限 {_fmt_sec(timeout_s)} s）被强杀，"
            f"有效轨迹推进至 t={_fmt_sec(sim_time_reached_s)} s / {_fmt_sec(stop_time_s)} s"
            + (f"（CSV 第 {truncated_at_line} 行截断）" if truncated_at_line else "")
            + "。"
        )
        if realtime_factor is not None:
            evidence_points.append(f"仿真平均推进速率仅 {realtime_factor:.3f}× 实时，显著偏慢。")
        if stall_detected:
            evidence_points.append(
                f"截断前车辆自 t={stall_raw['start_s']:.2f} s 起停滞 {stall_raw['duration_s']:.1f} s（xBody={end_x_body:.3f} m）。"
            )
        summary = (
            f"仿真达到 {_fmt_sec(timeout_s)} s 超时上限被强杀，仅完成 {_fmt_sec(sim_time_reached_s)}/{_fmt_sec(stop_time_s)} s"
            + (f"且 CSV 在第 {truncated_at_line} 行写入截断" if truncated_at_line else "")
            + "；主轮未检出剧烈离地弹跳，需排查求解步长刚性、持续滑移抖振或适当调整参数/观察窗。"
        )
        recommendations = [
            "检查接触平滑参数（slipScale / contactK / contactC）与速度闭环平滑尺度（speedScale），降低 DASSL 事件切换频率。",
            "若车辆在停滞点持续高滑移摩擦，优先解决卡阶瓶颈而非盲目拉长仿真超时。",
        ]
        feedback = (
            f"V13Planar 仿真在 {_fmt_sec(timeout_s)} s 超时被强杀（仅推进至 {_fmt_sec(sim_time_reached_s)}/{_fmt_sec(stop_time_s)} s），"
            "请检查接触与滑移平滑参数（contactK/contactC/slipScale）以及爬阶推进能力，改善数值刚性与通过效率。"
        )
        recommended_command = _build_correct_design_command(project_name, feedback)

    elif task_completed and sim_status == "PASS" and credibility_ok:
        root_cause_code = "PASS_COMPLETE"
        root_cause_label = "仿真与爬阶任务正常完成"
        governance_note = None
        evidence_points.append(
            f"完整覆盖观察窗 0 -> {_fmt_sec(sim_time_reached_s)} s（有效样本 {len(rows)} 行"
            + (f"，墙钟耗时 {_fmt_sec(wall_duration_s)} s" if wall_duration_s is not None else "")
            + "）。"
        )
        if max_x_body is not None:
            evidence_points.append(
                f"车体沿 +x 推进至 xBody={end_x_body:.3f} m（最大 {max_x_body:.3f} m），"
                f"上行最高支撑 前轮第 {max_step_front} 级 / 后轮第 {max_step_rear} 级，上下楼任务已完成。"
            )
        health_parts = []
        if health["max_penetration_ratio"] is not None:
            health_parts.append(f"最大压入比={health['max_penetration_ratio']:.4f}<=0.20")
        if health["max_center_intrusion_m"] is not None:
            health_parts.append(f"最大轮心穿入={health['max_center_intrusion_m']:.3g}m<=1e-7m")
        if health["max_energy_residual_ratio"] is not None:
            health_parts.append(f"能量残差比={health['max_energy_residual_ratio']:.4g}<=0.01")
        if damping_ratio_zeta is not None:
            health_parts.append(f"等效阻尼比 ζ={damping_ratio_zeta:.3f}")
        if max_peak_weight_mult is not None:
            health_parts.append(f"法向峰值={max_peak_weight_mult:.2f}倍车重")
        if health_parts:
            evidence_points.append("数值与接触健康度：" + " | ".join(health_parts) + "。")
        summary = "仿真正常结束且上下楼全程任务已完成，数值守恒与几何接触指标均在允许范围内。"
        if stiffness_too_high or underdamped:
            zeta_note = f", ζ={damping_ratio_zeta:.3f}" if damping_ratio_zeta is not None else ""
            recommendations.append(
                f"提示：当前任务虽已通过，但接触参数偏硬/偏欠阻尼（K={_fmt_sci_or_fixed(contact_k)} N/m{zeta_note}），"
                "后续如扩大载荷或台阶高度可留意接触平滑性。"
            )
        else:
            recommendations.append("当前方案表现健康，无需因力学故障修订；可使用 follow-up / reopen 复核逐级明细。")

    elif sim_status == "PASS" or stall_detected:
        root_cause_code = "STAIR_CLIMB_STALL"
        step_rise = _finite_float(params.get("stepRise"))
        front_sat = (torque_stats.get("Front") or {}).get("saturated_ratio") or 0.0
        rear_sat = (torque_stats.get("Rear") or {}).get("saturated_ratio") or 0.0
        nose_peak = (torque_stats.get("Nose") or {}).get("peak_abs_torque_Nm") or 0.0
        wall_blocked = bool(step_rise is not None and radius_main is not None and step_rise >= radius_main - 1e-9)

        if wall_blocked:
            stall_subcause = "geometric_wall_block"
            root_cause_label = "爬阶停滞（几何硬阻挡：台阶高度 >= 主轮半径）"
            sub_desc = f"台阶高度 {step_rise*1000:.1f} mm >= 主轮半径 {radius_main*1000:.1f} mm，轮缘直接撞击立面无准静态翻越路径"
            sub_advice = f"增大主轮半径 radiusMain（须明显大于台阶高度 {step_rise*1000:.1f} mm，建议 >= {step_rise*1400:.0f} mm）或调整鼻轮抬升几何。"
        elif max(front_sat, rear_sat) >= 0.70:
            stall_subcause = "torque_saturation"
            root_cause_label = "爬阶停滞（主驱动扭矩饱和受限）"
            sub_desc = (
                f"停滞期间主轮驱动扭矩深度饱和（前主轮饱和占比 {front_sat*100:.1f}%，后主轮饱和占比 {rear_sat*100:.1f}%，"
                f"限扭 torqueLimitMain={_fmt_sci_or_fixed(torque_limit_main)} N·m）"
            )
            sub_advice = "提高主驱动额定扭矩 torqueLimitMain、适度减轻整车质量或增大主轮半径以降低爬阶所需力矩。"
        elif friction_mu is not None and friction_mu <= 0.65:
            stall_subcause = "friction_limited"
            root_cause_label = "爬阶停滞（轮地摩擦牵引受限）"
            sub_desc = (
                f"主驱动扭矩未达持续满载（前/后饱和占比 {front_sat*100:.1f}%/{rear_sat*100:.1f}%），"
                f"而摩擦系数 frictionMu={friction_mu:.2f} 偏低导致打滑无法抬升越阶"
            )
            sub_advice = "提高轮胎摩擦系数 frictionMu（如采用高附着橡胶胎 0.8–1.0）或优化前后轴距/质心分配以增强主轮附着。"
        else:
            stall_subcause = "geometry_or_nose_assist"
            root_cause_label = "爬阶停滞（几何姿态或鼻轮助力不足）"
            nose_note = f"（鼻轮峰值扭矩仅 {nose_peak:.2f} N·m / 限值 {_fmt_sci_or_fixed(torque_limit_nose)} N·m）" if torque_limit_nose else ""
            sub_desc = (
                f"正常完成数值观察窗但未通过全部台阶（最高支撑 前轮第 {max_step_front} 级 / 后轮第 {max_step_rear} 级），"
                f"主驱动扭矩饱和占比 前 {front_sat*100:.1f}% / 后 {rear_sat*100:.1f}%{nose_note}，疑似轴距/鼻轮高低差或质心姿态受阻"
            )
            sub_advice = "核查鼻轮安装位置（axleXNose / axleZNose）、主轮轴距与主/鼻轮扭矩匹配，增强越阶引导与防卡滞能力。"

        if stall_detected:
            evidence_points.append(
                f"自 t={stall_raw['start_s']:.2f} s 起停滞 {stall_raw['duration_s']:.1f} s，"
                f"末态 xBody={_fmt_num(end_x_body, 3)} m、pitch={_fmt_num(end_pitch_deg, 2, signed=True)}°。"
            )
        evidence_points.append(f"瓶颈判定：{sub_desc}。")
        if stall_riser_context.get("Front") or stall_riser_context.get("Rear"):
            evidence_points.append(
                f"停滞立面位置：前主轮 {stall_riser_context.get('Front') or '未知'}；"
                f"后主轮 {stall_riser_context.get('Rear') or '未知'}。"
            )
        summary = f"仿真正常结束（t={_fmt_sec(sim_time_reached_s)} s）但车辆未能完成爬阶：{sub_desc}。"
        recommendations = [sub_advice]
        feedback = (
            f"V13Planar 仿真诊断确认爬阶停滞（{root_cause_label}）：{sub_desc}。"
            f"请按以下方向修订整车参数：{sub_advice}"
        )
        recommended_command = _build_correct_design_command(project_name, feedback)

    else:
        root_cause_code = "SIMULATION_ERROR"
        root_cause_label = "仿真进程非超时异常终止"
        evidence_points.append(
            f"仿真终态 status={sim_status}，returncode={returncode}，error={sim_error or '无'}，"
            f"轨迹仅记录 {len(rows)} 行（到达 t={_fmt_sec(sim_time_reached_s)} s）。"
        )
        if log_tail_lines:
            evidence_points.append("仿真日志关键报错：" + " | ".join(log_tail_lines[-2:]))
        summary = (
            f"仿真进程非超时异常退出（status={sim_status}, returncode={returncode}），"
            f"请先核查 simulation.stdout.log / simulation.stderr.log 定位求解或初始化错误。"
        )
        recommendations = [
            f"查看 {sim_path} 下的 simulation.stdout.log 与 simulation.stderr.log，确认是否为除零、初始化失败或刚性积分发散。",
        ]
        feedback = (
            f"V13Planar 仿真异常退出（returncode={returncode}，到达 t={_fmt_sec(sim_time_reached_s)} s），"
            "请检查初始高度、接触刚度阻尼及驱动参数是否合理，避免求解器初始化或积分失败。"
        )
        recommended_command = _build_correct_design_command(project_name, feedback)

    return {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "analysis_mode": "planar",
        "project": project_name,
        "sources_dir": str(sources_path),
        "sim_dir": str(sim_path),
        "model_name": manifest.get("model_name"),
        "mapping_schema": manifest.get("mapping_schema") or "confirmed_planar_v1",
        "solver_progress": solver_progress,
        "model_parameters": {
            "values": {k: params[k] for k in sorted(params)},
            "sources": {k: param_sources[k] for k in sorted(param_sources)},
        },
        "climbing_and_stall": climbing_and_stall,
        "contact_and_chatter": contact_and_chatter,
        "health_summary": health_summary,
        "diagnosis": {
            "root_cause_code": root_cause_code,
            "root_cause_label": root_cause_label,
            "stall_subcause": stall_subcause,
            "summary": summary,
            "evidence_points": evidence_points,
            "recommendations": recommendations,
            "recommended_command": recommended_command,
            "governance_note": governance_note,
        },
    }


def format_planar_diagnosis_brief(report: dict[str, Any]) -> str:
    """将 diagnose_planar_simulation 的结构化诊断结果格式化为清晰易读的中文终端简报。"""
    sp = report.get("solver_progress") or {}
    cs = report.get("climbing_and_stall") or {}
    cc = report.get("contact_and_chatter") or {}
    hs = report.get("health_summary") or {}
    diag = report.get("diagnosis") or {}

    lines = [
        f"【V13.3 经典平面（V13Planar）只读力学诊断】项目={report.get('project', '未知')} | "
        f"主病因={diag.get('root_cause_code', 'UNKNOWN')}（{diag.get('root_cause_label', '未知')}）",
    ]

    # 1. 求解与时间进度
    t_reached = _fmt_sec(sp.get("sim_time_reached_s"))
    t_stop = _fmt_sec(sp.get("stop_time_s"))
    pct = f"{sp['progress_ratio']*100:.1f}%" if sp.get("progress_ratio") is not None else "未知"
    wall_txt = f"{_fmt_sec(sp.get('wall_duration_s'))} s" if sp.get("wall_duration_s") is not None else "未知"
    to_txt = (
        f"是（上限 {_fmt_sec(sp.get('timeout_s'))} s，TimeoutExpired 强杀）"
        if sp.get("timed_out")
        else "否"
    )
    trunc_txt = (
        f"第 {sp['truncated_at_line']} 行截断（已用前 {sp.get('valid_rows', 0)} 完整行分析）"
        if sp.get("truncated_at_line") is not None
        else f"完整（{sp.get('valid_rows', 0)} 行）"
    )
    lines.append(
        f"1. 求解与时间进度：状态={sp.get('sim_status', 'UNKNOWN')} | 超时={to_txt} | "
        f"推进={t_reached} / {t_stop} s（{pct}） | 墙钟={wall_txt} | CSV={trunc_txt}"
    )

    # 2. 爬阶与停滞定位
    step_tot = cs.get("step_count")
    step_tot_txt = f"/{step_tot}" if step_tot is not None else ""
    max_x_txt = f"{cs['max_x_body_m']:.3f} m" if cs.get("max_x_body_m") is not None else "未知"
    if cs.get("stall_detected"):
        stall_txt = (
            f"检出（自 t={cs['stall_start_s']:.2f} s 起停滞 {cs['stall_duration_s']:.1f} s，"
            f"x 波动 {(cs.get('stall_x_range_m') or 0.0)*1000:.1f} mm）"
        )
    else:
        stall_txt = "未检出持续停滞"
    lines.append(
        f"2. 爬阶与停滞定位：最高支撑 前轮第 {cs.get('max_support_step_front', 0)}{step_tot_txt} 级 / "
        f"后轮第 {cs.get('max_support_step_rear', 0)}{step_tot_txt} 级 | 最大 xBody={max_x_txt} | 停滞={stall_txt}"
    )
    pose = cs.get("stall_pose") or {}
    if pose.get("xBody_m") is not None:
        lines.append(
            f"   末态位姿：xBody={_fmt_num(pose.get('xBody_m'), 3)} m, zBody={_fmt_num(pose.get('zBody_m'), 3)} m, "
            f"xFront={_fmt_num(pose.get('xFront_m'), 3)} m, xRear={_fmt_num(pose.get('xRear_m'), 3)} m, "
            f"pitch={_fmt_num(pose.get('pitch_deg'), 2, signed=True)}°"
        )
    riser_ctx = cs.get("stall_riser_context") or {}
    if riser_ctx.get("Front") or riser_ctx.get("Rear"):
        lines.append(
            f"   立面相对位置：前主轮={riser_ctx.get('Front') or '未知'} | 后主轮={riser_ctx.get('Rear') or '未知'}"
        )

    # 3. 接触刚度与高频弹跳诊断
    k_txt = _fmt_sci_or_fixed(cc.get("contact_k_N_m"))
    c_txt = _fmt_sci_or_fixed(cc.get("contact_c_N_s_m"))
    pen_txt = f"{cc['static_penetration_mm']:.2f} mm" if cc.get("static_penetration_mm") is not None else "未知"
    zeta_txt = f"{cc['damping_ratio_zeta']:.4f}" if cc.get("damping_ratio_zeta") is not None else "未知"
    meff_txt = f"{cc['m_eff_kg']:.2f} kg" if cc.get("m_eff_kg") is not None else "未知"
    w_rng = cc.get("analysis_window_s") or [None, None]
    w_label = "停滞窗" if cc.get("analysis_window_mode") == "stall_window" else "全过程"
    lines.append(
        f"3. 接触动力学与高频弹跳（{w_label} [{_fmt_sec(w_rng[0])}s, {_fmt_sec(w_rng[1])}s]）："
    )
    lines.append(
        f"   理论接触指标：m_eff={meff_txt} | K={k_txt} N/m | C={c_txt} N·s/m | "
        f"静压入 δ_eq={pen_txt} | 等效阻尼比 ζ={zeta_txt}"
        + (" [偏硬]" if cc.get("stiffness_too_high") else "")
        + (" [欠阻尼]" if cc.get("underdamped") else "")
    )
    nf = cc.get("normal_forces") or {}
    for label, key in (("前主轮", "Front"), ("后主轮", "Rear")):
        st = nf.get(key)
        if not isinstance(st, dict):
            continue
        mult_txt = (
            f"{st['peak_normal_weight_multiple']:.2f}×车重"
            if st.get("peak_normal_weight_multiple") is not None
            else "未知"
        )
        lines.append(
            f"   - {label}法向力：离地占比 {st['airborne_ratio']*100:.1f}% | "
            f"离地次数 {st['airborne_liftoff_count']}（翻转 {st['contact_flip_count']} 次 / {st['flip_freq_hz']:.1f} Hz） | "
            f"峰值冲击 {st['peak_normal_N']:.1f} N（{mult_txt}）"
        )
    tq = cc.get("drive_torques") or {}
    for label, key in (("前主轮", "Front"), ("后主轮", "Rear"), ("鼻轮", "Nose")):
        tst = tq.get(key)
        if not isinstance(tst, dict):
            continue
        sat_txt = f"{tst['saturated_ratio']*100:.1f}%" if tst.get("saturated_ratio") is not None else "N/A"
        air_drop = (
            f" | 离地掉零占比 {tst['airborne_torque_drop_ratio']*100:.1f}%（骤降 {tst['torque_drop_events']} 次）"
            if tst.get("airborne_torque_drop_ratio") is not None
            else ""
        )
        lines.append(
            f"   - {label}驱动扭矩：饱和占比 {sat_txt} | 掉零占比 {tst['drop_to_zero_ratio']*100:.1f}%{air_drop} | "
            f"峰值 |T|={tst['peak_abs_torque_Nm']:.1f} N·m"
        )

    # 4. 数值健康度摘要
    h_parts = []
    if hs.get("max_penetration_ratio") is not None:
        h_parts.append(f"最大压入比={hs['max_penetration_ratio']:.4f}")
    if hs.get("max_center_intrusion_m") is not None:
        h_parts.append(f"最大轮心穿入={hs['max_center_intrusion_m']:.3g} m")
    if hs.get("max_energy_residual_ratio") is not None:
        h_parts.append(f"能量残差比={hs['max_energy_residual_ratio']:.4g}")
    if hs.get("trajectory_conclusion"):
        h_parts.append(f"已有判读结论={hs['trajectory_conclusion']}")
    if h_parts:
        lines.append("4. 数值与已有证据摘要：" + " | ".join(h_parts))

    # 5. 结论与可执行修订建议
    lines.append(f"5. 诊断结论：{diag.get('summary', '')}")
    for pt in diag.get("evidence_points") or []:
        lines.append(f"   · 证据：{pt}")
    for rec in diag.get("recommendations") or []:
        lines.append(f"   · 建议：{rec}")
    if diag.get("recommended_command"):
        lines.append("6. 可执行修订命令（复制至 PowerShell）：")
        lines.append(f"   {diag['recommended_command']}")
    if diag.get("governance_note"):
        lines.append(f"   {diag['governance_note']}")
    return "\n".join(lines)
