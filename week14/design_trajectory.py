"""Evidence-based interpretation of a bound V13 X/Z rigid-wheel trajectory."""

from bisect import bisect_left, bisect_right
from contextlib import closing
import csv
from datetime import datetime, timezone
from hashlib import sha256
from io import TextIOWrapper
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory

if __package__:
    from . import design_tools as tools
    from . import multibody_trajectory as mb_traj
else:
    import design_tools as tools
    import multibody_trajectory as mb_traj


TRAJECTORY_COMMANDS = {"judge", "follow-up", "reopen", "readback-drill"}
TOPICS = ("全程", "上楼", "下楼", "可信度", "高度差", "活动机构", "轮组")
WHEELS = ("Nose", "Front", "Rear")
MAINS = ("Front", "Rear")
SCOPE = ("二维刚性车架的鼻轮、前主轮、后主轮组。"
         "沿 +x 连续通过由常规阶和两个尾阶组成的上楼、平台及镜像下楼并驶出。")
GENERIC_SCOPE = "通用独立生成模型物理轨迹摘要（未执行 V13Planar 固定轴六轮逐级上下楼专判）。"
GENERIC_CONCLUSION = "通用独立模型仅提供物理轨迹摘要（未执行固定轴专判）"
PLANAR_REQUIRED_PARAMETERS = frozenset((
    "radiusMain", "radiusNose", "stepCount", "stepRise", "stepRun", "lastRise19", "lastRise20",
    "gap19", "gap20", "firstRiserX", "lastRiserX", "downEntryX", "upExitX", "downExitX",
    "torqueLimitMain", "torqueLimitNose",
))
PLANAR_REQUIRED_COLUMNS = frozenset({"xBody", "zBody", "pitch", "noseFrontHeight"} | {
    signal + wheel for signal in ("x", "z", "torque") for wheel in WHEELS
})
GENERIC_EXTRA_COLUMNS = (
    "xBody", "zBody", "pitch",
    "mechanicalEnergy", "driveWork", "dissipatedEnergy", "energyResidualRatio",
)
GENERIC_MIN_Z_LIMIT_M = -10.0
GENERIC_MAX_ABS_Z_LIMIT_M = 500.0
GENERIC_MAX_ABS_VZ_LIMIT_M_S = 50.0
GENERIC_MAX_PLANAR_SPEED_LIMIT_M_S = 50.0


def add_trajectory_commands(commands):
    descriptions = {
        "judge": "从已有仿真轨迹计算并保存任务判读",
        "follow-up": "只读追问同一次仿真",
        "reopen": "只读复开同一次仿真和证据链",
        "readback-drill": "在临时副本上演练一次读回故障及复验",
    }
    for command, description in descriptions.items():
        parser = commands.add_parser(command, help=description)
        parser.add_argument("name", metavar="项目名")
        parser.add_argument("--sources", type=Path, default=None, metavar="源码目录（省略自动取最新）")
        parser.add_argument("--attempt", type=int, default=None, metavar="仿真序号（省略自动取最新）")
        parser.add_argument("--readback", type=Path, metavar="指定同一仿真的读回记录")
        if command == "follow-up":
            parser.add_argument("--topic", choices=TOPICS, default="全程")
            parser.add_argument("--step", type=int, metavar="台阶级号")
        if command in {"judge", "follow-up"}:
            parser.add_argument("--brief", action="store_true", help="终端输出中文可读判读摘要（默认输出 JSON）")
        if command == "reopen":
            parser.add_argument("--best", action="store_true", help="优先复开最新控制闭环总结中的最佳轮次（best_round）")
            reopen_fmt = parser.add_mutually_exclusive_group()
            reopen_fmt.add_argument("--brief", action="store_true", help="终端输出中文可读复开与证据链验真摘要（默认）")
            reopen_fmt.add_argument("--json", dest="as_json", action="store_true", help="输出完整原始 JSON（供脚本/机器消费）")


def read_rows(path, expected_digest, manifest):
    """Read verified bytes independently from the tool's CSV summaries."""
    names = tools.result_names(manifest)
    extra_candidates = GENERIC_EXTRA_COLUMNS if "component_manifest" not in manifest else ()
    rows, fault = [], None
    with path.open("rb") as raw:
        if tools.sha256_file(raw) != expected_digest:
            raise ValueError("轨迹字节摘要与所选仿真不同。")
        raw.seek(0)
        with TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
            data = csv.reader(stream, strict=True)
            header = [name.strip() for name in next(data, [])]
            if len(header) != len(set(header)) or set(names) - set(header):
                raise ValueError("轨迹缺少已绑定的观测列，或存在重复表头。")
            indices = {name: header.index(name) for name in names}
            extra_indices = {name: header.index(name) for name in extra_candidates
                             if name in header and name not in indices}
            bad_extra = set()
            try:
                for line, row in enumerate(data, 2):
                    if len(row) != len(header):
                        raise ValueError("列数与表头不同")
                    values = {}
                    for name, index in indices.items():
                        cell = row[index].strip()
                        values[name] = tools.observed_value(name, cell)
                    for name, index in extra_indices.items():
                        if name in bad_extra:
                            continue
                        cell = row[index].strip()
                        try:
                            values[name] = tools.observed_value(name, cell)
                        except ValueError:
                            bad_extra.add(name)
                    if rows and values["time"] < rows[-1]["time"]:
                        raise ValueError("时间倒退")
                    rows.append(values)
            except (ValueError, csv.Error) as exc:
                fault = f"CSV 从第 {len(rows) + 2} 行起无法判读。{exc}"
            if bad_extra:
                for entry in rows:
                    for name in bad_extra:
                        entry.pop(name, None)
    if not rows:
        raise ValueError(fault or "轨迹没有有效数据行。")
    return rows, fault


def sample(rows, index, *names):
    row = rows[index]
    previous_distinct = index - 1
    while previous_distinct >= 0 and rows[previous_distinct]["time"] == row["time"]:
        previous_distinct -= 1
    return {
        "csv_row": index + 2,
        "time_s": row["time"],
        "previous_time_s": rows[index - 1]["time"] if index else None,
        "previous_distinct_time_s": rows[previous_distinct]["time"] if previous_distinct >= 0 else None,
        "values": {name: row[name] for name in names},
    }


def first_sample(rows, predicate, start=0):
    return next((index for index in range(start, len(rows)) if predicate(rows[index])), None)


def peak(rows, value, *names):
    index = max(range(len(rows)), key=lambda position: value(rows[position]))
    return sample(rows, index, *names) | {"value": value(rows[index])}


def geometry_from(parameters):
    """Expand literal stair parameters checked against both sources and the run."""
    names = ("radiusMain", "radiusNose", "stepCount", "stepRise", "stepRun", "lastRise19", "lastRise20",
             "gap19", "gap20", "firstRiserX", "lastRiserX", "downEntryX", "upExitX", "downExitX",
             "torqueLimitMain", "torqueLimitNose")
    missing = set(names) - parameters.keys()
    if missing:
        raise ValueError("当前轨迹判读所需映射缺少 " + "、".join(sorted(missing)))
    if any(not tools.finite(parameters[name]) for name in names):
        raise ValueError("轨迹几何与限扭映射须使用有限数值。")
    p = parameters
    count = int(p["stepCount"])
    positive = set(names) - {"firstRiserX", "lastRiserX", "downEntryX", "upExitX", "downExitX"}
    if p["stepCount"] != count or not 3 <= count <= 10000 or any(p[name] <= 0 for name in positive):
        raise ValueError("本轨迹判读支持正尺度的常规上行阶加两个尾阶。")
    rises = [p["stepRise"]] * (count - 2) + [p["lastRise19"], p["lastRise20"]]
    gaps = [p["stepRun"]] * (count - 3) + [p["gap19"], p["gap20"]]
    faces = [p["firstRiserX"]]
    tops = [rises[0]]
    for gap, rise in zip(gaps, rises[1:]):
        faces.append(faces[-1] + gap)
        tops.append(tops[-1] + rise)
    if (not math.isclose(faces[-1], p["lastRiserX"], abs_tol=1e-9, rel_tol=0)
            or not faces[-1] < p["upExitX"] < p["downEntryX"] < p["downExitX"]):
        raise ValueError("从确认映射展开的立面、平台和出口顺序不一致。")
    down_faces = [p["downEntryX"] + faces[-1] - face for face in reversed(faces)]
    if down_faces[-1] >= p["downExitX"]:
        raise ValueError("整路退出线须位于最后一个下行立面之后。")
    levels = [0.0, *tops]
    return {
        "ascent_steps": list(zip(range(1, count + 1), faces, tops, faces[1:] + [p["downEntryX"]])),
        "terrain_faces_m": faces + down_faces,
        "terrain_levels_m": levels + levels[-2::-1],
        "radii_m": {"Nose": p["radiusNose"], "Front": p["radiusMain"], "Rear": p["radiusMain"]},
        "torque_limits_Nm": {"Nose": p["torqueLimitNose"], "Front": p["torqueLimitMain"],
                             "Rear": p["torqueLimitMain"]},
        "up_exit_x_m": p["upExitX"],
        "down_entry_x_m": p["downEntryX"],
        "route_exit_x_m": p["downExitX"],
    }


def wheels_at_exit(row, radii, line, floor=None):
    return all(row["x" + wheel] - radius > line
               and (floor is None or row["z" + wheel] - radius >= floor - 0.20 * radius)
               for wheel, radius in radii.items())


def step_witness(rows, wheel, radius, step, start, force_floor, contact_names):
    number, face, height, tread_end = step
    near = first_sample(rows, lambda row: row["x" + wheel] + radius >= face, start)
    if near is None:
        return {"status": "未到达"}, None
    edge = first_sample(rows, lambda row: row["x" + wheel] - radius > face, near)
    clear = first_sample(rows, lambda row: row["x" + wheel] - radius > face
                         and row["z" + wheel] - radius >= height - 0.20 * radius, near)
    stop = edge + 1 if edge is not None else len(rows)
    names = ("x" + wheel, "z" + wheel)
    result = {"approach": sample(rows, near, *names)}
    if edge is not None:
        result["rear_edge_first_crossing"] = sample(rows, edge, *names)
    if clear is not None:
        result["clearance"] = sample(rows, clear, *names)
    if {"supportStep" + wheel, "topSupport" + wheel} <= rows[0].keys():
        reported = next((index for index in range(near, stop)
                         if rows[index]["supportStep" + wheel] == number
                         and rows[index]["topSupport" + wheel] > 0), None)
        if reported is not None:
            result["model_support_marker"] = sample(rows, reported, "supportStep" + wheel, "topSupport" + wheel)
    px, pz, fz, normal = contact_names
    if not all(name in rows[0] for name in contact_names):
        result["status"] = "缺独立支撑信号"
        return result, near
    support = next((index for index in range(near, stop)
                    if face - 1e-6 <= rows[index][px] <= tread_end + 1e-6
                    and abs(rows[index][pz] - height) <= 1e-6
                    and rows[index][normal] > force_floor and rows[index][fz] > force_floor
                    and rows[index][fz] <= rows[index][normal] + force_floor
                    and math.hypot(rows[index]["x" + wheel] - rows[index][px],
                                   rows[index]["z" + wheel] - rows[index][pz]) <= radius + 1e-6), None)
    if support is not None:
        result["support"] = sample(rows, support, *contact_names)
    if clear is None:
        result["status"] = "轮后缘或轮底尚未满足通过条件"
    elif support is None:
        result["status"] = "通过窗口无实证竖向支撑"
    else:
        result["status"] = "通过"
    return result, near


def ascent_steps(rows, geometry):
    radii = geometry["radii_m"]
    force_columns = [column + wheel for column in ("normal", "contactTangent") for wheel in WHEELS
                     if column + wheel in rows[0]]
    force_floor = 1e-5 + 1e-8 * max(1.0, max((abs(row[name]) for row in rows for name in force_columns), default=0))
    starts = dict.fromkeys(MAINS, 0)
    results = []
    for step in geometry["ascent_steps"]:
        number, face, height, last_x = step
        result = {"step": number, "face_x_m": face, "top_z_m": height, "tread_end_x_m": last_x}
        for wheel in MAINS:
            contact = tuple(name + wheel for name in ("contactX", "contactZ", "contactUp", "normal"))
            result[wheel], approach = step_witness(rows, wheel, radii[wheel], step, starts[wheel],
                                                  force_floor, contact)
            # Adjacent approach windows may overlap when a tread is shorter than the wheel.
            starts[wheel] = approach if approach is not None else len(rows)
        front = result["Front"].get("clearance")
        rear = result["Rear"].get("clearance")
        result["front_first"] = front["time_s"] < rear["time_s"] if front and rear else None
        result["passed"] = bool(result["front_first"]) and all(result[wheel]["status"] == "通过" for wheel in MAINS)
        results.append(result)
    return {"steps": results, "force_floor_N": force_floor, "force_floor_input_columns": force_columns,
            "last_confirmed_step": next((index for index, result in enumerate(results) if not result["passed"]), len(results))}


def trajectory_events(rows, geometry):
    radii = geometry["radii_m"]
    ascent = ascent_steps(rows, geometry)
    top = geometry["ascent_steps"][-1][2]
    up_exit = first_sample(rows, lambda row: wheels_at_exit(row, radii, geometry["up_exit_x_m"], top))
    last_support = max((entry[wheel]["clearance"]["csv_row"] - 2 for entry in ascent["steps"] for wheel in MAINS
                        if "clearance" in entry[wheel]), default=-1)
    up_completed = up_exit is not None and up_exit >= last_support and all(step["passed"] for step in ascent["steps"])
    down_x = geometry["down_entry_x_m"]
    down = {wheel: first_sample(rows, lambda row: row["x" + wheel] > down_x) for wheel in WHEELS}
    front, rear = down["Front"], down["Rear"]
    facing = front is not None and rear is not None and front <= rear and all(
        math.cos(row["pitch"]) > 0 and row["xFront"] > row["xRear"] for row in rows[front:rear + 1]
    )
    confirmed_down = facing and front > 0 and up_exit is not None and up_exit < front
    final = first_sample(rows, lambda row: wheels_at_exit(row, radii, geometry["route_exit_x_m"]))
    confirmed_exit = final is not None and rear is not None and final > rear
    x_names = tuple("x" + wheel for wheel in WHEELS)
    z_names = tuple("z" + wheel for wheel in WHEELS)
    ascent.update(exit_line_m=geometry["up_exit_x_m"], exit_geometry=None if up_exit is None else
                  sample(rows, up_exit, *x_names, *z_names), completed=up_completed)
    return {
        "ascent": ascent,
        "descent": {"entry_line_m": down_x, "wheel_entries": {wheel: None if index is None
                    else sample(rows, index, "x" + wheel, "z" + wheel, "pitch") for wheel, index in down.items()},
                    "facing_and_in_order": facing, "entered_after_up_exit": confirmed_down,
                    "exit_line_m": geometry["route_exit_x_m"], "whole_vehicle_exit": None if final is None
                    else sample(rows, final, *x_names, *z_names), "departed_after_entry": confirmed_exit},
        "task_events_met": up_completed and confirmed_down and confirmed_exit,
    }


def sampled_geometry(rows, geometry):
    faces = geometry["terrain_faces_m"]
    levels = geometry["terrain_levels_m"]
    bounds = [-math.inf, *faces, math.inf]

    def distance(x, z, radius):
        inside = z < levels[bisect_right(faces, x)]
        # Outside the polygon, surfaces farther than one radius cannot contribute to penetration.
        left = 0 if inside else bisect_left(faces, x - radius)
        right = len(faces) if inside else bisect_right(faces, x + radius)
        nearest = min(math.hypot(max(bounds[i] - x, x - bounds[i + 1], 0), z - levels[i])
                      for i in range(left, right + 1))
        for i in range(left, right):
            low, high = sorted(levels[i:i + 2])
            nearest = min(nearest, math.hypot(x - faces[i], max(low - z, z - high, 0)))
        if inside:
            return nearest, 1.0 + nearest / radius
        return 0.0, max(0.0, 1.0 - nearest / radius)

    result = {}
    for wheel, radius in geometry["radii_m"].items():
        x, z = "x" + wheel, "z" + wheel
        deepest = greatest = (0.0, 0)
        for index, row in enumerate(rows):
            depth, ratio = distance(row[x], row[z], radius)
            if depth > deepest[0]:
                deepest = depth, index
            if ratio > greatest[0]:
                greatest = ratio, index
        result[wheel] = {
            "center_intrusion_m": sample(rows, deepest[1], x, z) | {"value": deepest[0]},
            "penetration_ratio": sample(rows, greatest[1], x, z) | {"value": greatest[0]},
        }
    return result


def credibility(rows, geometry):
    result = {}
    problems = []
    raw_columns = {
        "压入比": tuple("penetration" + wheel for wheel in WHEELS),
        "轮心侵入": tuple("centerIntrusion" + wheel for wheel in WHEELS),
        "能量残差": ("mechanicalEnergy", "driveWork", "dissipatedEnergy"),
    }
    for label, names in raw_columns.items():
        if missing := set(names) - rows[0].keys():
            problems.append("缺少" + label + "的复算列 " + "、".join(sorted(missing)))
    if set(raw_columns["压入比"]) <= rows[0].keys():
        radii = geometry["radii_m"]
        result["penetration_by_wheel"] = {}
        for wheel in WHEELS:
            name = "penetration" + wheel
            value = peak(rows, lambda row: row[name] / radii[wheel], name)
            result["penetration_by_wheel"][wheel] = value
            if value["value"] > 0.20 or any(row[name] < -1e-9 for row in rows):
                problems.append(wheel + " 轮组压入比超出 0–0.20。")
    if set(raw_columns["轮心侵入"]) <= rows[0].keys():
        result["intrusion_by_wheel"] = {}
        for wheel in WHEELS:
            name = "centerIntrusion" + wheel
            value = peak(rows, lambda row: row[name], name)
            result["intrusion_by_wheel"][wheel] = value
            if value["value"] > 1e-7 or any(row[name] < -1e-9 for row in rows):
                problems.append(wheel + " 轮心入实体距离超出允许范围。")
    energy = raw_columns["能量残差"]
    if set(energy) <= rows[0].keys():
        initial = rows[0]

        def energy_residual(row):
            change, work, dissipation = (row[name] - initial[name] for name in energy)
            return abs(change - work + dissipation) / max(1.0, abs(change) + abs(work) + dissipation)

        value = peak(rows, energy_residual, *energy)
        result["integrated_energy_residual_ratio"] = value
        if value["value"] > 0.01 or any(row[energy[2]] < initial[energy[2]] - 1e-7 for row in rows):
            problems.append("积分功能量残差超出 0.01，或累计耗散为负。")
    result["torque_by_wheel"] = {}
    for wheel, limit in geometry["torque_limits_Nm"].items():
        name = "torque" + wheel
        observed = peak(rows, lambda row: abs(row[name]), name)
        result["torque_by_wheel"][wheel] = observed | {"limit_Nm": limit}
        if observed["value"] > limit + 1e-7:
            problems.append(wheel + " 轮组绝对转矩超过确认限值。")
    difference = peak(rows, lambda row: abs(row["noseFrontHeight"] - (row["zNose"] - row["zFront"])),
                      "noseFrontHeight", "zNose", "zFront")
    result["max_height_difference_error_m"] = difference
    result["height_difference_m"] = {
        "minimum": sample(rows, min(range(len(rows)), key=lambda index: rows[index]["noseFrontHeight"]),
                          "noseFrontHeight", "zNose", "zFront"),
        "maximum": sample(rows, max(range(len(rows)), key=lambda index: rows[index]["noseFrontHeight"]),
                          "noseFrontHeight", "zNose", "zFront"),
    }
    if difference["value"] > 1e-9:
        problems.append("鼻轮相对前主轮的高度差与轮心坐标不一致。")
    result["terrain_geometry_by_wheel"] = sampled_geometry(rows, geometry)
    for wheel, observed in result["terrain_geometry_by_wheel"].items():
        if observed["center_intrusion_m"]["value"] > 1e-7:
            problems.append(wheel + " 轮心根据轮心坐标和阶形复算进入实体。")
        if observed["penetration_ratio"]["value"] > 0.20 + 1e-12:
            problems.append(wheel + " 轮组根据轮心坐标和阶形复算压入比超过 0.20。")
    result["reported_diagnostics"] = {name: peak(rows, lambda row: abs(row[name]), name)
                                      for name in ("maxPenetrationRatio", "maxCenterIntrusion", "energyResidualRatio")
                                      if name in rows[0]}
    return result | {"status": "证据不足" if problems else "通过", "problems": problems}


def trajectory_progress(rows, geometry, events, trusted):
    time = rows[-1]["time"]
    last = sample(rows, len(rows) - 1, "xBody", "zBody", "pitch",
                  *(signal + wheel for signal in ("x", "z") for wheel in WHEELS))
    report = {"last": last, "last_confirmed_ascent_step": events["ascent"]["last_confirmed_step"]}
    index = bisect_right([row["time"] for row in rows], time - 5.0) - 1
    if index >= 0:
        last_positions = [row["xBody"] for row in rows[index:]]
        report["terminal_window"] = {"start_s": rows[index]["time"], "end_s": time,
                                     "x_range_m": max(last_positions) - min(last_positions),
                                     "net_x_m": last_positions[-1] - last_positions[0]}
    if not trusted:
        report["conclusion"] = "证据不足"
    elif events["task_events_met"]:
        report["conclusion"] = "完成"
    elif (events["descent"]["whole_vehicle_exit"] is None
          and report.get("terminal_window", {}).get("net_x_m", 0) > 0.005):
        report["conclusion"] = "仍在推进"
    else:
        report["conclusion"] = "观察期内未完成"
    if index >= 0 and report["terminal_window"]["x_range_m"] <= 0.005:
        minimum, maximum = min(last_positions), max(last_positions)
        start = index
        for position in range(index - 1, -1, -1):
            x = rows[position]["xBody"]
            minimum, maximum = min(minimum, x), max(maximum, x)
            if maximum - minimum > 0.005:
                break
            start = position
        report["observed_terminal_stall_s"] = time - rows[start]["time"]
    faces = [step[1] for step in geometry["ascent_steps"]]
    report["last_ascent_faces_with_rear_edge_past"] = {
        wheel: bisect_left(faces, rows[-1]["x" + wheel] - radius)
        for wheel, radius in geometry["radii_m"].items()
    }
    return report


def run_snapshot(project):
    directory = tools.inside(project / "执行记录", project)
    path = tools.inside(directory / "工具账本.sqlite", directory)
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
            return tuple(connection.execute(
                "SELECT operation, number, source_sha256, authority_sha256, dependency, started_utc, result "
                "FROM attempts ORDER BY operation, number"
            ))
    except sqlite3.Error as exc:
        raise ValueError(f"本项目的只读工具账本不可用。{exc}") from exc


def tool_server_module():
    if __package__:
        from . import design_tool_server
    else:
        # The CLI starts v13.py by path, including from outside the repository.
        sys.path.insert(0, str(tools.ROOT.parent))
        try:
            from week14 import design_tool_server
        finally:
            sys.path.pop(0)
    return design_tool_server


def tool_result(records, operation, number, source_key, root):
    matches = [record for record in records if record[:3] == (operation, number, source_key)]
    if not matches:
        if operation == "simulate":
            raise ValueError(f"工具账本没有本版第 {number} 次仿真的启动记录。没有本次轨迹，无法判定上下楼或整车驶离。")
        raise ValueError(f"工具账本没有本版第 {number} 次 {operation} 的启动记录。")
    if matches[0][-1] is None:
        raise ValueError(f"本版第 {number} 次 {operation} 已登记，尚无终态回执。")
    record = matches[0]
    result = json.loads(record[-1])
    if (not isinstance(result, dict) or result.get("source_binding_sha256") != source_key or result.get("operation") != operation
            or result.get("attempt") != number or result.get("dependency_attempt") != record[4]
            or result.get("authority_sha256") != record[3] or result.get("transport") != "MCP_STDIO"):
        raise ValueError(f"{operation} 回执与本次工具账本绑定不一致。")
    directory = tools.inside(result["evidence_dir"], root)
    saved = tools.inside(directory / "tool-result.json", directory)
    if json.loads(saved.read_bytes()) != result:
        raise ValueError(f"{operation} 的本地证据与工具账本不一致。")
    return result


def find_readback(directory, requested, simulation, source_key):
    candidates = [requested] if requested is not None else sorted(directory.glob("readback-*.json"))
    records = []
    for candidate in candidates:
        path = tools.inside(candidate, directory)
        if path.parent != directory or not path.name.startswith("readback-") or path.suffix != ".json":
            raise ValueError("读回记录须位于所选仿真的证据目录。")
        raw = path.read_bytes()
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("operation") != "readback" or value.get("transport") != "MCP_STDIO"
                or value.get("source_binding_sha256") != source_key or value.get("evidence_path") != str(path)
                or value.get("simulation_attempt") != simulation["attempt"]
                or value.get("simulation_status") != simulation["status"]
                or value.get("csv_path") != simulation.get("csv_path")
                or value.get("csv_sha256", simulation.get("csv_sha256")) != simulation.get("csv_sha256")
                or value.get("status") == "PASS" and value.get("csv_sha256") is None):
            raise ValueError("读回记录的运行序号、路径或摘要与所选仿真不符。")
        records.append((value, sha256(raw).hexdigest()))
    if not records:
        return None, None
    return min(records, key=lambda record: (record[0]["status"] != "PASS", record[0]["finished_utc"], record[1]))


def load_run(project, args, records):
    if args.attempt < 1:
        raise ValueError("仿真序号须为正整数。")
    manifest, manifest_digest, _ = tools.bound_sources(project, args.sources)
    design_id = manifest["design_sha256"]
    mapping_path = tools.inside(project / "生成条件" / design_id / "映射要求.json", project)
    mapping_digest = tools.digest_file(mapping_path)
    source_key = sha256((manifest_digest + mapping_digest).encode("ascii")).hexdigest()
    root = tools.inside(tools.build_root(project), tools.ROOT)
    simulation = tool_result(records, "simulate", args.attempt, source_key, root)
    compiled = tool_result(records, "compile", simulation["dependency_attempt"], source_key, root)
    parsed = tool_result(records, "parse", compiled["dependency_attempt"], source_key, root)
    supplement_binding = {}
    if simulation.get("compile_readback_sha256"):
        if (compiled["status"] != "UNKNOWN" or compiled.get("authority_sha256") != tools.VEHICLE_IMPORT_SHA
                or simulation.get("authority_sha256") != compiled["authority_sha256"]):
            raise ValueError("仿真引用的补充读回与原编译回执不符。")
        database = tools.inside(project / "执行记录" / "工具账本.sqlite", project)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            compiled, supplement = tool_server_module().vehicle_compile_result(
                project, connection, source_key, manifest, manifest_digest, compiled["attempt"], save=False)
        if not supplement or supplement.get("status") != "PASS":
            raise ValueError("本次仿真缺少已通过的同版编译补充读回。")
        path = tools.inside(supplement["evidence_path"], Path(compiled["evidence_dir"]))
        if tools.digest_file(path) != simulation["compile_readback_sha256"]:
            raise ValueError("编译补充读回与仿真使用的证据摘要不符。")
        supplement_binding = {"compile_original_status": "UNKNOWN", "compile_readback": str(path),
                              "compile_readback_sha256": simulation["compile_readback_sha256"]}
    if compiled["status"] != "PASS" or parsed["status"] != "PASS":
        raise ValueError("本次仿真缺少同源通过的解析或编译回执。")
    for stage in (parsed, compiled, simulation):
        if (stage.get("manifest_sha256"), stage.get("mapping_sha256"), stage.get("design_sha256")) != (
            manifest_digest, mapping_digest, design_id
        ):
            raise ValueError("工具动作与确认设计、源码清单和映射摘要不一致。")
    directory = tools.inside(simulation["evidence_dir"], root)
    readback, readback_digest = find_readback(directory, args.readback, simulation, source_key)
    confirmed = tools.inside(project / "设计审阅" / ("确认-" + design_id) / "确认回执.json", project)
    confirmation_raw = confirmed.read_bytes()
    confirmation = json.loads(confirmation_raw)
    if confirmation.get("设计SHA256") != design_id or confirmation.get("项目") != project.name:
        raise ValueError("整车设计确认回执与所选运行不一致。")
    binding = {
        "project": project.name, "design_sha256": design_id, "sources": str(args.sources.resolve()),
        "manifest_sha256": manifest_digest, "source_binding_sha256": source_key, "simulation_attempt": args.attempt,
        "csv_sha256": simulation.get("csv_sha256"), "readback_sha256": readback_digest,
        "input_record": confirmation["输入记录"], "request_sha256": confirmation["请求SHA256"],
        "reply_sha256": confirmation["原始回复SHA256"], "confirmation": str(confirmed),
        "confirmation_sha256": sha256(confirmation_raw).hexdigest(),
        "parse": parsed["evidence_dir"], "compile": compiled["evidence_dir"],
        "simulate": str(directory), "readback": readback["evidence_path"] if readback else None,
        **supplement_binding,
    }
    return manifest, simulation, compiled, readback, binding


def _should_use_multibody(manifest):
    if not isinstance(manifest, dict):
        return False
    if manifest.get("mapping_schema") == "confirmed_multibody_v1":
        return True
    component_meta = manifest.get("component_manifest")
    return isinstance(component_meta, dict) and component_meta.get("library_kind") == "v13_multibody"


def _should_use_generic(rows, manifest):
    if manifest.get("mapping_schema") in {"confirmed_generic_v1", "confirmed_multibody_v1"}:
        return True
    component_meta = manifest.get("component_manifest")
    if isinstance(component_meta, dict) and component_meta.get("library_kind") == "v13_multibody":
        return True
    if "component_manifest" in manifest:
        return False
    params = manifest.get("parameters") or {}
    if not PLANAR_REQUIRED_PARAMETERS.issubset(params):
        return True
    if rows and not PLANAR_REQUIRED_COLUMNS.issubset(rows[0].keys()):
        return True
    return False


def interpret_generic(rows, manifest, tool_problems=()):
    """Honest physical summary for standalone / confirmed_generic_v1 trajectories without fixed-axle assumptions."""
    if not rows:
        raise ValueError("轨迹没有有效数据行。")
    problems = list(tool_problems)
    start_s = rows[0]["time"]
    stop_s = rows[-1]["time"]
    configured_stop_s = manifest.get("stop_time_s")
    configured_interval_s = manifest.get("output_interval_s")
    configured_intervals = manifest.get("intervals")

    window_covered = (
        len(rows) >= 2
        and math.isclose(start_s, 0.0, abs_tol=1e-9)
        and (configured_stop_s is None or math.isclose(stop_s, configured_stop_s, abs_tol=1e-7, rel_tol=0))
    )
    if not window_covered:
        problems.append("轨迹未覆盖完整数值观察窗。")

    same_time_rows = 0
    positive_dts = []
    for index in range(1, len(rows)):
        dt = rows[index]["time"] - rows[index - 1]["time"]
        if dt == 0:
            same_time_rows += 1
        elif dt > 0:
            positive_dts.append(dt)
    dt_summary = {
        "min": min(positive_dts) if positive_dts else None,
        "max": max(positive_dts) if positive_dts else None,
        "mean": (sum(positive_dts) / len(positive_dts)) if positive_dts else None,
    }
    grid_summary = None
    if configured_interval_s and configured_intervals:
        grid_points = set()
        for row in rows:
            grid_idx = round(row["time"] / configured_interval_s)
            if (0 <= grid_idx <= configured_intervals
                    and abs(row["time"] - grid_idx * configured_interval_s) <= configured_interval_s * 1e-6):
                grid_points.add(grid_idx)
        grid_summary = {
            "interval_s": configured_interval_s,
            "observed_points": len(grid_points),
            "expected_points": configured_intervals + 1,
            "complete": len(grid_points) == configured_intervals + 1,
        }

    available_columns = sorted(k for k in rows[0].keys() if k != "time")
    raw_energy_cols = ("mechanicalEnergy", "driveWork", "dissipatedEnergy")
    all_energy_cols = (*raw_energy_cols, "energyResidualRatio")
    present_energy = set(all_energy_cols) & rows[0].keys()
    credibility_problems = []
    reported_diagnostics = {}
    energy_checked = False
    integrated_residual = None

    if "energyResidualRatio" in rows[0]:
        reported_diagnostics["energyResidualRatio"] = peak(
            rows, lambda row: abs(row["energyResidualRatio"]), "energyResidualRatio"
        )
    if set(raw_energy_cols) <= rows[0].keys():
        energy_checked = True
        initial = rows[0]

        def energy_residual(row):
            change = row["mechanicalEnergy"] - initial["mechanicalEnergy"]
            work = row["driveWork"] - initial["driveWork"]
            dissipation = row["dissipatedEnergy"] - initial["dissipatedEnergy"]
            return abs(change - work + dissipation) / max(1.0, abs(change) + abs(work) + dissipation)

        integrated_residual = peak(rows, energy_residual, *raw_energy_cols)
        dissipation_negative = any(row["dissipatedEnergy"] < initial["dissipatedEnergy"] - 1e-7 for row in rows)
        energy_failed = integrated_residual["value"] > 0.01 or dissipation_negative
        if energy_failed:
            credibility_problems.append("积分功能量残差超出 0.01，或累计耗散为负。")
        energy_summary = {
            "status": "证据不足" if energy_failed else "通过",
            "integrated_energy_residual_ratio": integrated_residual,
            "final_delta_mechanical_energy_J": rows[-1]["mechanicalEnergy"] - initial["mechanicalEnergy"],
            "final_drive_work_J": rows[-1]["driveWork"] - initial["driveWork"],
            "final_dissipated_energy_J": rows[-1]["dissipatedEnergy"] - initial["dissipatedEnergy"],
            "dissipation_non_negative": not dissipation_negative,
        }
        if "energyResidualRatio" in reported_diagnostics:
            energy_summary["reported_energy_residual_ratio"] = reported_diagnostics["energyResidualRatio"]
    elif "energyResidualRatio" in reported_diagnostics:
        reported_peak = reported_diagnostics["energyResidualRatio"]
        if reported_peak["value"] > 0.01:
            credibility_problems.append("模型自报能量残差比超出 0.01。")
        energy_summary = {
            "status": "证据不足" if reported_peak["value"] > 0.01 else "仅模型自报（缺原始能量三列复算）",
            "reported_energy_residual_ratio": reported_peak,
            "present_columns": sorted(present_energy),
            "missing_columns": sorted(set(raw_energy_cols) - present_energy),
        }
    else:
        energy_summary = {
            "status": "未提供",
            "present_columns": sorted(present_energy),
            "missing_columns": sorted(set(all_energy_cols) - present_energy),
        }

    present_pose = [name for name in ("xBody", "zBody", "pitch") if name in rows[0]]
    terminal_window = None
    observed_terminal_stall_s = None
    if not present_pose:
        body_pose = {"status": "未提供", "present_columns": []}
    else:
        body_pose = {
            "status": "已汇总",
            "present_columns": present_pose,
            "start": sample(rows, 0, *present_pose),
            "end": sample(rows, len(rows) - 1, *present_pose),
        }
        if "xBody" in rows[0]:
            x0, x1 = rows[0]["xBody"], rows[-1]["xBody"]
            max_x = peak(rows, lambda row: row["xBody"], "xBody")
            min_x_idx = min(range(len(rows)), key=lambda i: rows[i]["xBody"])
            min_x = sample(rows, min_x_idx, "xBody") | {"value": rows[min_x_idx]["xBody"]}
            max_abs_dx = max(abs(row["xBody"] - x0) for row in rows)
            body_pose["x_m"] = {
                "start": x0, "end": x1,
                "net_displacement": x1 - x0,
                "max_forward_displacement": max_x["value"] - x0,
                "max_abs_displacement": max_abs_dx,
                "minimum": min_x, "maximum": max_x,
            }
            duration_s = stop_s - start_s
            mean_vx = (x1 - x0) / duration_s if duration_s > 0 else 0.0
            vx_samples = [
                (rows[i]["xBody"] - rows[i - 1]["xBody"]) / (rows[i]["time"] - rows[i - 1]["time"])
                for i in range(1, len(rows))
                if rows[i]["time"] - rows[i - 1]["time"] > 1e-12
            ]
            speed = {
                "mean_vx": mean_vx,
                "max_abs_vx": max((abs(v) for v in vx_samples), default=0.0),
                "max_forward_vx": max(vx_samples, default=0.0),
            }
            if "zBody" in rows[0]:
                z0 = rows[0]["zBody"]
                vz_samples = [
                    (rows[i]["zBody"] - rows[i - 1]["zBody"]) / (rows[i]["time"] - rows[i - 1]["time"])
                    for i in range(1, len(rows))
                    if rows[i]["time"] - rows[i - 1]["time"] > 1e-12
                ]
                planar_speeds = [
                    math.hypot(
                        (rows[i]["xBody"] - rows[i - 1]["xBody"]) / (rows[i]["time"] - rows[i - 1]["time"]),
                        (rows[i]["zBody"] - rows[i - 1]["zBody"]) / (rows[i]["time"] - rows[i - 1]["time"]),
                    )
                    for i in range(1, len(rows))
                    if rows[i]["time"] - rows[i - 1]["time"] > 1e-12
                ]
                speed.update(
                    max_abs_vz=max((abs(v) for v in vz_samples), default=0.0),
                    max_planar_speed=max(planar_speeds, default=0.0),
                )
                body_pose["max_planar_displacement_m"] = max(
                    math.hypot(row["xBody"] - x0, row["zBody"] - z0) for row in rows
                )
            body_pose["speed_m_s"] = speed

            idx = bisect_right([row["time"] for row in rows], stop_s - 5.0) - 1
            if idx >= 0:
                last_positions = [row["xBody"] for row in rows[idx:]]
                x_range = max(last_positions) - min(last_positions)
                terminal_window = {
                    "start_s": rows[idx]["time"], "end_s": stop_s,
                    "x_range_m": x_range, "net_x_m": last_positions[-1] - last_positions[0],
                }
                body_pose["terminal_window"] = terminal_window
                if x_range <= 0.005:
                    minimum, maximum = min(last_positions), max(last_positions)
                    stall_start = idx
                    for position in range(idx - 1, -1, -1):
                        x_val = rows[position]["xBody"]
                        minimum, maximum = min(minimum, x_val), max(maximum, x_val)
                        if maximum - minimum > 0.005:
                            break
                        stall_start = position
                    observed_terminal_stall_s = stop_s - rows[stall_start]["time"]
                    body_pose["terminal_stalled"] = True
                    body_pose["observed_terminal_stall_s"] = observed_terminal_stall_s
                else:
                    body_pose["terminal_stalled"] = False
            else:
                body_pose["terminal_stalled"] = None

        if "zBody" in rows[0]:
            z0, z1 = rows[0]["zBody"], rows[-1]["zBody"]
            max_z = peak(rows, lambda row: row["zBody"], "zBody")
            min_z_idx = min(range(len(rows)), key=lambda i: rows[i]["zBody"])
            min_z = sample(rows, min_z_idx, "zBody") | {"value": rows[min_z_idx]["zBody"]}
            body_pose["z_m"] = {
                "start": z0, "end": z1,
                "net_displacement": z1 - z0,
                "max_gain": max_z["value"] - z0,
                "minimum": min_z, "maximum": max_z,
            }
        if "pitch" in rows[0]:
            p0, p1 = rows[0]["pitch"], rows[-1]["pitch"]
            pitches = [row["pitch"] for row in rows]
            min_p, max_p = min(pitches), max(pitches)
            body_pose["pitch_rad"] = {
                "start": p0, "end": p1,
                "minimum": min_p, "maximum": max_p,
                "max_abs": max(abs(min_p), abs(max_p)),
            }

    known_special = set(all_energy_cols) | {"xBody", "zBody", "pitch"}
    other_signals = {}
    for name in available_columns:
        if name in known_special:
            continue
        vals = [row[name] for row in rows]
        other_signals[name] = {
            "start": vals[0], "end": vals[-1], "min": min(vals), "max": max(vals),
        }

    # Physical bounds sanity checks for generic trajectories (catch terrain drop-off / ground penetration / runaway speed
    # without penalizing normal 0-300 s flat-ground cruising such as x ~ 100-200 m).
    physical_bounds = {}
    if "zBody" in rows[0] and "z_m" in body_pose:
        z_min_val = body_pose["z_m"]["minimum"]["value"]
        z_max_val = body_pose["z_m"]["maximum"]["value"]
        max_abs_z_val = max(abs(z_min_val), abs(z_max_val))
        physical_bounds["z_min_m"] = z_min_val
        physical_bounds["z_max_m"] = z_max_val
        if z_min_val < GENERIC_MIN_Z_LIMIT_M:
            credibility_problems.append(
                f"车体竖向坐标 zBody 出现极端下坠/穿地（最小值 {z_min_val:.3g} m < {GENERIC_MIN_Z_LIMIT_M:g} m），"
                "疑似越过地形边界失控下落或接触失效。"
            )
        if z_max_val > GENERIC_MAX_ABS_Z_LIMIT_M or (z_min_val >= GENERIC_MIN_Z_LIMIT_M and max_abs_z_val > GENERIC_MAX_ABS_Z_LIMIT_M):
            credibility_problems.append(
                f"车体竖向坐标 zBody 出现极端发散（峰值 |z| = {max_abs_z_val:.3g} m > {GENERIC_MAX_ABS_Z_LIMIT_M:g} m），"
                "轨迹物理上不可信。"
            )
    speed_info = body_pose.get("speed_m_s") if isinstance(body_pose.get("speed_m_s"), dict) else {}
    max_abs_vz_val = speed_info.get("max_abs_vz")
    if max_abs_vz_val is None and "zBody" in rows[0]:
        vz_only = [
            abs((rows[i]["zBody"] - rows[i - 1]["zBody"]) / (rows[i]["time"] - rows[i - 1]["time"]))
            for i in range(1, len(rows))
            if rows[i]["time"] - rows[i - 1]["time"] > 1e-12
        ]
        max_abs_vz_val = max(vz_only, default=0.0)
    max_planar_speed_val = speed_info.get("max_planar_speed")
    if max_planar_speed_val is None:
        max_planar_speed_val = speed_info.get("max_abs_vx")
    if max_abs_vz_val is not None:
        physical_bounds["max_abs_vz_m_s"] = max_abs_vz_val
    if max_planar_speed_val is not None:
        physical_bounds["max_planar_speed_m_s"] = max_planar_speed_val
    if max_abs_vz_val is not None and max_abs_vz_val > GENERIC_MAX_ABS_VZ_LIMIT_M_S:
        credibility_problems.append(
            f"车体竖向速度出现极端非物理发散（峰值 |vz| = {max_abs_vz_val:.3g} m/s > {GENERIC_MAX_ABS_VZ_LIMIT_M_S:g} m/s），"
            "轨迹物理上不可信。"
        )
    elif max_planar_speed_val is not None and max_planar_speed_val > GENERIC_MAX_PLANAR_SPEED_LIMIT_M_S:
        credibility_problems.append(
            f"车体平面速度出现极端非物理发散（峰值速度 {max_planar_speed_val:.3g} m/s > {GENERIC_MAX_PLANAR_SPEED_LIMIT_M_S:g} m/s），"
            "轨迹物理上不可信。"
        )

    trusted = not problems and not credibility_problems
    credibility_report = {
        "status": "证据不足" if credibility_problems else ("通过" if energy_checked else "部分可核"),
        "problems": credibility_problems,
        "energy": energy_summary,
        "reported_diagnostics": reported_diagnostics,
    }
    if physical_bounds:
        credibility_report["physical_bounds"] = physical_bounds
    if integrated_residual is not None:
        credibility_report["integrated_energy_residual_ratio"] = integrated_residual

    last_cols = present_pose if present_pose else available_columns[:6]
    task_report = {
        "conclusion": GENERIC_CONCLUSION if trusted else "证据不足",
        "fixed_axle_judgement_executed": False,
        "last": sample(rows, len(rows) - 1, *last_cols),
    }
    if terminal_window is not None:
        task_report["terminal_window"] = terminal_window
    if observed_terminal_stall_s is not None:
        task_report["observed_terminal_stall_s"] = observed_terminal_stall_s

    return {
        "analysis_status": "PASS" if trusted else "EVIDENCE_INSUFFICIENT",
        "analysis_mode": "generic",
        "mapping_schema": manifest.get("mapping_schema", "confirmed_generic_v1"),
        "scope": GENERIC_SCOPE,
        "observation": {
            "start_s": start_s, "stop_s": stop_s, "sample_count": len(rows),
            "same_time_rows": same_time_rows,
            "configured_stop_s": configured_stop_s,
            "configured_interval_s": configured_interval_s,
            "window_covered": window_covered,
            "dt_s": dt_summary,
            "grid": grid_summary,
        },
        "readback_problems": problems,
        "criteria": {
            "energy_ratio_limit": 0.01,
            "terminal_stall_window_s": 5.0,
            "terminal_stall_position_range_m": 0.005,
            "min_z_limit_m": GENERIC_MIN_Z_LIMIT_M,
            "max_abs_z_limit_m": GENERIC_MAX_ABS_Z_LIMIT_M,
            "max_abs_vz_limit_m_s": GENERIC_MAX_ABS_VZ_LIMIT_M_S,
            "max_planar_speed_limit_m_s": GENERIC_MAX_PLANAR_SPEED_LIMIT_M_S,
        },
        "credibility": credibility_report,
        "generic_summary": {
            "available_columns": available_columns,
            "energy": energy_summary,
            "body_pose": body_pose,
            "other_signals": other_signals,
        },
        "task": task_report,
    }


def interpret(rows, manifest, tool_problems):
    if _should_use_multibody(manifest):
        return mb_traj.interpret_multibody(rows, manifest, tool_problems)
    if _should_use_generic(rows, manifest):
        return interpret_generic(rows, manifest, tool_problems)
    missing = {"xBody", "zBody", "pitch", "noseFrontHeight"} | {
        signal + wheel for signal in ("x", "z", "torque") for wheel in WHEELS
    }
    if missing := missing - rows[0].keys():
        raise ValueError("当前构型的轨迹缺少判读所需列 " + "、".join(sorted(missing)))
    geometry = geometry_from(manifest["parameters"])
    events = trajectory_events(rows, geometry)
    numerical = credibility(rows, geometry)
    missing = {signal + wheel for signal in ("contactX", "contactZ", "contactUp", "normal") for wheel in MAINS}
    if missing := missing - rows[0].keys():
        tool_problems = [*tool_problems, "逐级支撑缺少独立复算列 " + "、".join(sorted(missing))]
    if not math.isclose(rows[0]["time"], 0, abs_tol=1e-9) or not math.isclose(
        rows[-1]["time"], manifest["stop_time_s"], abs_tol=1e-7, rel_tol=0
    ):
        tool_problems = [*tool_problems, "轨迹未覆盖完整数值观察窗。"]
    trusted = not tool_problems and numerical["status"] == "通过"
    report = {
        "analysis_status": "PASS" if trusted else "EVIDENCE_INSUFFICIENT",
        "scope": SCOPE,
        "observation": {"start_s": rows[0]["time"], "stop_s": rows[-1]["time"], "sample_count": len(rows),
                        "configured_stop_s": manifest["stop_time_s"], "configured_interval_s": manifest["output_interval_s"]},
        "readback_problems": tool_problems,
        "criteria": {"radii_m": geometry["radii_m"], "ascent_floor_tolerance_radius_fraction": 0.20,
                     "support_geometry_tolerance_m": 1e-6, "center_intrusion_limit_m": 1e-7,
                     "penetration_ratio_limit": 0.20, "energy_ratio_limit": 0.01,
                     "torque_tolerance_Nm": 1e-7, "terminal_stall_window_s": 5.0,
                     "terminal_stall_position_range_m": 0.005},
        "events": events, "credibility": numerical,
        "task": trajectory_progress(rows, geometry, events, trusted),
    }
    return report


def _format_timeout_seconds(value):
    if value is None or not tools.finite(value):
        return ""
    rounded = round(float(value), 2)
    if abs(rounded - round(rounded)) <= 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:g}"


def _simulation_timeout_info(simulation, readback=None):
    process = simulation.get("process") if isinstance(simulation, dict) else None
    if not isinstance(process, dict):
        process = {}
    rb = readback if isinstance(readback, dict) else {}
    err = process.get("error") or rb.get("simulation_error")
    err_text = str(err).strip() if isinstance(err, str) and err.strip() else None
    timed_out = (
        process.get("timed_out") is True
        or err_text == "TimeoutExpired"
        or rb.get("simulation_timed_out") is True
    )
    timeout_s = process.get("timeout_s")
    if not tools.finite(timeout_s):
        timeout_s = rb.get("simulation_timeout_s")
    if not tools.finite(timeout_s):
        timeout_s = None
    duration_s = process.get("duration_s")
    if not tools.finite(duration_s):
        duration_s = rb.get("simulation_duration_s")
    if not tools.finite(duration_s):
        duration_s = None
    return {
        "timed_out": timed_out,
        "timeout_s": timeout_s,
        "duration_s": duration_s,
        "error": err_text,
    }


def _is_redundant_timeout_readback_reason(reason_text):
    if not reason_text or "摘要" in reason_text:
        return False
    return any(
        token in reason_text
        for token in (
            "仿真运行超时",
            "列数与表头不同",
            "无法判读",
            "缺少覆盖整个观察窗",
            "仿真进程回执未通过",
        )
    )


def collect_run_problems(
    manifest,
    simulation,
    compiled,
    readback,
    *,
    is_multibody=None,
    rows=None,
    fault=None,
    read_error=None,
):
    use_mb = _should_use_multibody(manifest) if is_multibody is None else bool(is_multibody)
    sim_timeout = _simulation_timeout_info(simulation, readback)
    process = simulation.get("process") or {}
    max_step_flag = f"-maxStepSize={manifest['max_step_s']:.16g}"

    if not sim_timeout["timed_out"]:
        problems = []
        if compiled.get("compiled_parameter_readback", {}).get("status") != "PASS":
            problems.append("编译参数与确认值的完整读回待核。")
        if compiled.get("compiled_settings_readback", {}).get("status") != "PASS":
            problems.append("编译入口的求解设置读回待核。")
        if use_mb:
            terrain_rb = compiled.get("compiled_terrain_readback")
            if not isinstance(terrain_rb, dict) or terrain_rb.get("status") != "PASS":
                problems.append("编译入口的折线地形数组读回待核。")
        if simulation.get("status") != "PASS":
            problems.append("仿真进程未取得正常终态。")
        if (simulation.get("solver") != "dassl" or not process.get("launched") or not process.get("pid")
                or simulation.get("runtime_settings_pid") != process.get("pid")
                or simulation.get("max_step_runtime_argument") != max_step_flag
                or max_step_flag not in process.get("command", ())):
            problems.append("未找到同一次进程的求解器与最大内步长设置证据。")
        if not readback:
            problems.append("请先用同一源码和仿真序号执行 readback，保存可核工具回执。")
        elif readback["status"] != "PASS":
            problems.append(readback.get("reason", "同次仿真读回未通过。"))
        else:
            grid = readback.get("output_grid") or {}
            if grid.get("observed_points") != manifest["intervals"] + 1:
                problems.append("读回缺少约定的完整采样网格。")
        if fault:
            problems.append(fault)
        if read_error is not None:
            problems.append(str(read_error))
        return problems

    timeout_label = _format_timeout_seconds(sim_timeout["timeout_s"])
    prefix = (
        f"仿真运行超时（{timeout_label} s）被强制终止"
        if timeout_label
        else "仿真运行超时被强制终止"
    )
    cfg_stop = manifest.get("stop_time_s")
    window_incomplete = False
    if rows:
        window_incomplete = not (
            math.isclose(rows[0]["time"], 0.0, abs_tol=1e-9)
            and (cfg_stop is None or math.isclose(rows[-1]["time"], cfg_stop, abs_tol=1e-7, rel_tol=0))
        )
    elif read_error is not None:
        window_incomplete = True

    rb_reason = str(readback.get("reason") or "").strip() if isinstance(readback, dict) else ""
    read_err_text = str(read_error).strip() if read_error is not None else ""
    fault_text = str(fault or "").strip()

    trunc_line = None
    has_col_mismatch = False
    fault_absorbed = False
    read_error_absorbed = False
    for source_kind, text in (("fault", fault_text), ("read_error", read_err_text), ("readback", rb_reason)):
        if not text or "摘要" in text:
            continue
        match_line = re.search(r"第\s*(\d+)\s*行", text)
        if match_line and trunc_line is None:
            trunc_line = match_line.group(1)
        if "列数与表头不同" in text:
            has_col_mismatch = True
        if source_kind == "fault" and (match_line or "列数与表头不同" in text):
            fault_absorbed = True
        if source_kind == "read_error" and (match_line or "列数与表头不同" in text or "没有有效数据行" in text):
            read_error_absorbed = True

    if trunc_line is not None and has_col_mismatch:
        if window_incomplete:
            headline = f"{prefix}，导致轨迹未覆盖完整观察窗且 CSV 第 {trunc_line} 行写入截断（列数与表头不同）。"
        else:
            headline = f"{prefix}，导致 CSV 第 {trunc_line} 行写入截断（列数与表头不同）。"
    elif trunc_line is not None:
        if window_incomplete:
            headline = f"{prefix}，导致轨迹未覆盖完整观察窗且 CSV 第 {trunc_line} 行写入截断。"
        else:
            headline = f"{prefix}，导致 CSV 第 {trunc_line} 行写入截断。"
    elif rows and window_incomplete:
        stop_s = rows[-1]["time"]
        if tools.finite(cfg_stop):
            headline = f"{prefix}，导致轨迹仅推进至 {stop_s:g} s / {float(cfg_stop):g} s，未覆盖完整观察窗。"
        else:
            headline = f"{prefix}，导致轨迹未覆盖完整观察窗。"
    elif read_err_text and "摘要" not in read_err_text and "尚无可绑定的读回轨迹" not in read_err_text:
        headline = f"{prefix}，导致轨迹 CSV 写入不完整或无法读取（{read_err_text}）。"
        read_error_absorbed = True
    else:
        headline = f"{prefix}，仿真进程未取得正常终态。"

    problems = [headline]
    if compiled.get("compiled_parameter_readback", {}).get("status") != "PASS":
        problems.append("编译参数与确认值的完整读回待核。")
    if compiled.get("compiled_settings_readback", {}).get("status") != "PASS":
        problems.append("编译入口的求解设置读回待核。")
    if use_mb:
        terrain_rb = compiled.get("compiled_terrain_readback")
        if not isinstance(terrain_rb, dict) or terrain_rb.get("status") != "PASS":
            problems.append("编译入口的折线地形数组读回待核。")
    if (simulation.get("solver") != "dassl" or not process.get("launched") or not process.get("pid")
            or simulation.get("runtime_settings_pid") != process.get("pid")
            or simulation.get("max_step_runtime_argument") != max_step_flag
            or max_step_flag not in process.get("command", ())):
        problems.append("未找到同一次进程的求解器与最大内步长设置证据。")
    if not readback:
        problems.append("请先用同一源码和仿真序号执行 readback，保存可核工具回执。")
    elif readback["status"] != "PASS":
        if rb_reason and not _is_redundant_timeout_readback_reason(rb_reason):
            problems.append(rb_reason)
    else:
        grid = readback.get("output_grid") or {}
        if grid.get("observed_points") != manifest["intervals"] + 1:
            problems.append("读回缺少约定的完整采样网格。")
    if fault_text and not fault_absorbed:
        problems.append(fault_text)
    if read_err_text and not read_error_absorbed:
        problems.append(read_err_text)
    return problems


def assess_run(project, manifest, simulation, compiled, readback):
    rows, fault = None, None
    try:
        if not readback or not simulation.get("csv_sha256"):
            raise ValueError("尚无可绑定的读回轨迹。")
        path = tools.inside(simulation["csv_path"], tools.build_root(project))
        rows, fault = read_rows(path, simulation["csv_sha256"], manifest)
        problems = collect_run_problems(
            manifest,
            simulation,
            compiled,
            readback,
            rows=rows,
            fault=fault,
        )
        return interpret(rows, manifest, problems)
    except (ValueError, OSError, csv.Error) as exc:
        problems = collect_run_problems(
            manifest,
            simulation,
            compiled,
            readback,
            rows=rows,
            fault=fault,
            read_error=exc,
        )
        if _should_use_multibody(manifest):
            return {
                "analysis_status": "EVIDENCE_INSUFFICIENT",
                "analysis_mode": "multibody",
                "mapping_schema": manifest.get("mapping_schema", "confirmed_multibody_v1"),
                "scope": mb_traj.MULTIBODY_SCOPE,
                "readback_problems": problems,
                "task": {"conclusion": "证据不足"},
            }
        scope = GENERIC_SCOPE if manifest.get("mapping_schema") == "confirmed_generic_v1" else SCOPE
        return {"analysis_status": "EVIDENCE_INSUFFICIENT", "scope": scope,
                "readback_problems": problems, "task": {"conclusion": "证据不足"}}


def save_report(directory, path, value):
    encoded = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if path.is_file():
        if path.read_bytes() != encoded:
            raise ValueError(f"已保存的判读与当前复算不同，请核对改动。{path}")
        return
    with TemporaryDirectory(dir=directory) as scratch:
        staged = Path(scratch) / path.name
        staged.write_bytes(encoded)
        try:
            staged.rename(path)
        except FileExistsError:
            if path.read_bytes() != encoded:
                raise ValueError(f"已有并发判读且内容不同。{path}") from None


def follow_up(report, topic, step):
    if report.get("analysis_mode") == "multibody":
        return mb_traj.follow_up_multibody(report, topic, step)
    answer = {key: report[key] for key in ("binding", "analysis_status", "scope", "readback_problems", "task")}
    if report.get("analysis_mode") == "generic":
        answer["analysis_mode"] = "generic"
    if step is not None:
        if topic == "下楼":
            steps = report.get("events", {}).get("descent", {}).get("steps", [])
            if not 1 <= step <= len(steps):
                raise ValueError("该运行缺少所选下楼级号的有效观测。")
            answer["descent_step"] = steps[step - 1]
            return answer
        steps = report.get("events", {}).get("ascent", {}).get("steps", [])
        if not 1 <= step <= len(steps):
            raise ValueError("该运行缺少所选上楼级号的有效观测。")
        answer["ascent_step"] = steps[step - 1]
    elif topic == "活动机构":
        answer["mechanisms"] = {
            "status": "未提供",
            "reason": (
                "通用独立模型未绑定 V13MultiBody 活动机构观测列。"
                if report.get("analysis_mode") == "generic"
                else "旧 V13Planar 固定轴构型不含活动机构。"
            ),
        }
    elif topic == "轮组":
        answer["wheels"] = {
            "status": "未提供",
            "reason": (
                "通用独立模型未绑定 V13MultiBody 逐轮标准化观测列。"
                if report.get("analysis_mode") == "generic"
                else "旧 V13Planar 固定轴判读未按多体逐轮结构汇总，请查阅上楼/下楼/可信度主题。"
            ),
        }
    elif topic in {"上楼", "下楼"}:
        if "events" in report:
            part = "ascent" if topic == "上楼" else "descent"
            answer[part] = report["events"][part]
        elif "generic_summary" in report:
            answer["generic_summary"] = report["generic_summary"]
            answer["note"] = "通用独立模型未执行固定轴逐级上下楼专判，以上为实际可用轨迹摘要。"
    elif topic in {"可信度", "高度差"} and "credibility" in report:
        if topic == "可信度":
            answer["credibility"] = report["credibility"]
        elif "height_difference_m" in report["credibility"]:
            answer["height_difference"] = report["credibility"]["height_difference_m"] | {
                "max_recomputation_error": report["credibility"]["max_height_difference_error_m"]
            }
        else:
            answer["height_difference"] = {
                "status": "未提供",
                "reason": "通用独立模型未绑定固定轴鼻轮/前主轮高度差专判信号。",
            }
    elif "events" in report:
        ascent = report["events"]["ascent"]
        answer["ascent"] = {key: ascent[key] for key in ("last_confirmed_step", "exit_line_m", "exit_geometry", "completed")}
        answer["descent"] = report["events"]["descent"]
    elif "generic_summary" in report:
        answer["observation"] = report.get("observation")
        answer["credibility"] = report.get("credibility")
        answer["generic_summary"] = report["generic_summary"]
    return answer


def readback_drill(project, manifest, simulation, readback, report, before):
    if not readback or readback["status"] != "PASS":
        raise ValueError("需要同次通过的 CSV 读回，才能演练可逆故障。")
    directory = tools.inside(project / "执行记录" / "读回故障演练", project)
    final = tools.inside(directory / "复验.json", directory)
    if final.is_file():
        result = json.loads(final.read_bytes())
        if result["binding"] != report["binding"]:
            raise ValueError("本项目的一次读回故障演练已绑定另一份运行证据。")
        return result
    path = tools.inside(simulation["csv_path"], tools.build_root(project))
    expected = simulation["csv_sha256"]
    if tools.digest_file(path) != expected:
        raise ValueError("原轨迹已发生摘要变化，请先查明实际读回故障。")
    read_csv = tool_server_module().read_csv
    failure_path = tools.inside(directory / "原故障.json", directory)
    try:
        directory.mkdir()
        inject = True
    except FileExistsError:
        if not failure_path.is_file():
            raise ValueError("本项目的读回故障演练已开始，故障回执尚待核。") from None
        failure = json.loads(failure_path.read_bytes())
        if failure.get("binding") != report["binding"]:
            raise ValueError("已保存的故障属于另一份运行证据。") from None
        inject = False
    with TemporaryDirectory(dir=directory) as scratch:
        copy = Path(scratch) / "result.csv"
        if inject:
            shutil.copyfile(path, copy)
            with copy.open("ab") as handle:
                handle.write(b"\n")
            modified = tools.digest_file(copy)
            try:
                read_csv(copy, expected, manifest, asym2=project == tools.PROJECT)
            except (ValueError, OSError, csv.Error) as exc:
                failure = {"status": "FAIL", "reason": str(exc)}
            else:
                failure = {"status": "UNEXPECTED_PASS"}
            failure.update(binding=report["binding"], expected_csv_sha256=expected, injected_csv_sha256=modified,
                           injected_change="临时副本末尾追加换行，使内容摘要变更。",
                           observed_utc=datetime.now(timezone.utc).isoformat())
            save_report(directory, failure_path, failure)
        shutil.copyfile(path, copy)
        try:
            recovered = read_csv(copy, expected, manifest, asym2=project == tools.PROJECT)
        except (ValueError, OSError, csv.Error) as exc:
            recovered = {"status": "FAIL", "reason": str(exc)}
        raw_unchanged = tools.digest_file(path) == expected
        recovered.pop("csv_path", None)
    ledger_unchanged = run_snapshot(project) == before
    result = {
        "status": "PASS" if (failure.get("injected_csv_sha256") != expected and "摘要" in failure.get("reason", "")
                             and recovered["status"] == "PASS" and raw_unchanged and ledger_unchanged) else "FAIL",
        "binding": report["binding"], "failure": str(failure_path),
        "repair": "以同一仿真的原始轨迹内容恢复临时副本，并用原摘要重新读回。",
        "retest": recovered,
        "original_trajectory_sha256_unchanged": raw_unchanged,
        "tool_ledger_unchanged": ledger_unchanged,
        "finished_utc": datetime.now(timezone.utc).isoformat(),
    }
    save_report(directory, final, result)
    return result


def run_trajectory_command(args, project):
    from v13_project_cli import resolve_sources_dir, resolve_tool_attempts
    project = tools.checked_project(project)
    if args.command == "reopen" and getattr(args, "best", False):
        if args.sources is not None:
            raise ValueError("--best 与 --sources 不能同时指定。")
        if __package__:
            from .control_loop import resolve_best_sources_dir
        else:
            from control_loop import resolve_best_sources_dir
        best_sources, best_attempt, _ = resolve_best_sources_dir(project)
        args.sources = tools.inside(best_sources, project)
        if args.attempt is None and best_attempt is not None:
            args.attempt = best_attempt
    else:
        resolved_sources = resolve_sources_dir(project, args.sources)
        args.sources = tools.inside(resolved_sources, project)
    if args.attempt is None:
        args.attempt, _ = resolve_tool_attempts(project, args.command, args.sources, None, None)
    before = run_snapshot(project)
    try:
        manifest, simulation, compiled, readback, binding = load_run(project, args, before)
    except KeyError as exc:
        raise ValueError(f"所选运行的证据缺少绑定字段 {exc}。") from exc
    report = assess_run(project, manifest, simulation, compiled, readback) | {"binding": binding}
    run_directory = Path(binding["simulate"])
    report_id = binding["readback_sha256"] or "no-readback"
    report_path = tools.inside(run_directory / f"trajectory-{report_id}.json", run_directory)
    if args.command == "judge":
        save_report(run_directory, report_path, report)
        output = follow_up(report, "全程", None) | {"evidence_path": str(report_path)}
    elif args.command == "readback-drill":
        output = readback_drill(project, manifest, simulation, readback, report, before)
    else:
        if report_path.is_file() and json.loads(report_path.read_bytes()) != report:
            raise ValueError("已保存的判读与当前复算不同，请先核对同版轨迹证据。")
        output = follow_up(report, getattr(args, "topic", "全程"), getattr(args, "step", None))
        after = run_snapshot(project)
        if before != after:
            raise ValueError("只读追问期间项目工具账本发生变动，请重新核对指定运行。")
        counts = {operation: sum(record[0] == operation for record in before) for operation in tools.OPERATIONS}
        output |= {"trajectory_report": str(report_path) if report_path.is_file() else None,
                   "tool_ledger_unchanged": True, "tool_attempt_counts": counts,
                   "tool_ledger_snapshot_sha256": sha256(repr(after).encode("utf-8")).hexdigest()}
    if args.command == "reopen":
        if getattr(args, "as_json", False):
            print(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False))
        else:
            if __package__:
                from .v13_project_cli import cli_cmd
            else:
                from v13_project_cli import cli_cmd
            print(mb_traj.format_reopen_brief(output, cmd=cli_cmd()))
    elif args.command in {"judge", "follow-up"} and getattr(args, "brief", False):
        brief_topic = "全程" if args.command == "judge" else getattr(args, "topic", "全程")
        brief_step = None if args.command == "judge" else getattr(args, "step", None)
        print(mb_traj.format_trajectory_brief(output, topic=brief_topic, step=brief_step))
    else:
        print(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False))
    if args.command == "readback-drill":
        return 0 if output["status"] == "PASS" else 1
    return 0 if args.command in {"follow-up", "reopen"} or report["analysis_status"] == "PASS" else 1
