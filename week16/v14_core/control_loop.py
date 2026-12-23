"""V13.2 自主控制闭环引擎：结构化记忆防退步、版本化静态门禁、真实工具链编排、中断保护与改型诊断。"""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

if __package__:
    from .component_budget import MODULES
    from . import design_followup
    from . import design_http
    from .design_request import (
        effective_max_output,
        estimate_prompt_tokens,
        io_path,
        json_bytes,
        locate_saved,
        project_model,
    )
    from .design_review import load_confirmed_design
    from .design_runtime import strict_json
    from . import design_tools as tools
    from . import design_trajectory as traj
    from . import mechanics_diagnostics as mdiag
    from .model_settings import model_info, streaming_settings
    from .multibody_assembly import (
        CONTROL_GATE_VERSION,
        MULTIBODY_MODELICA_REPAIR_SYSTEM,
        MULTIBODY_PROBE_FILE,
        PRIMITIVES_LIBRARY_FILE,
        PRIMITIVES_PROBE_FILE,
        build_multibody_skeleton,
        check_multibody_modelica,
        control_interface_summary,
        extract_control_reply,
        extract_control_sections,
        multibody_system_prompt,
        save_multibody_bundle,
        splice_control_sections,
    )
    from .multibody_mapping import MULTIBODY_SCHEMA
    from .source_gate import (
        _find_top_level_equals,
        _mask,
        _match_balanced,
        _scan_to_semicolon,
        _skip_ws,
        _split_top_level,
    )
    from .sysml_connections import build_sysml_skeleton
    from .v13_project_cli import (
        cli_cmd,
        extract_compile_error_lines,
        extract_simulate_failure_summary,
        ps_quote_arg,
        resolve_sources_dir,
    )
else:
    from .component_budget import MODULES
    from . import design_followup
    from . import design_http
    from .design_request import (
        effective_max_output,
        estimate_prompt_tokens,
        io_path,
        json_bytes,
        locate_saved,
        project_model,
    )
    from .design_review import load_confirmed_design
    from .design_runtime import strict_json
    from . import design_tools as tools
    from . import design_trajectory as traj
    from . import mechanics_diagnostics as mdiag
    from .model_settings import model_info, streaming_settings
    from .multibody_assembly import (
        CONTROL_GATE_VERSION,
        MULTIBODY_MODELICA_REPAIR_SYSTEM,
        MULTIBODY_PROBE_FILE,
        PRIMITIVES_LIBRARY_FILE,
        PRIMITIVES_PROBE_FILE,
        build_multibody_skeleton,
        check_multibody_modelica,
        control_interface_summary,
        extract_control_reply,
        extract_control_sections,
        multibody_system_prompt,
        save_multibody_bundle,
        splice_control_sections,
    )
    from .multibody_mapping import MULTIBODY_SCHEMA
    from .source_gate import (
        _find_top_level_equals,
        _mask,
        _match_balanced,
        _scan_to_semicolon,
        _skip_ws,
        _split_top_level,
    )
    from .sysml_connections import build_sysml_skeleton
    from .v13_project_cli import (
        cli_cmd,
        extract_compile_error_lines,
        extract_simulate_failure_summary,
        ps_quote_arg,
        resolve_sources_dir,
    )


# ---------------------------------------------------------------------------
# Public constants (exact contract for CLI & tests)
# ---------------------------------------------------------------------------
CONTROL_LOOP_ACTION = "Modelica控制闭环纠错"
CONTROL_LOOP_SCHEMA = "v13.2_control_loop_v1"
MIN_EFFECTIVE_OUTPUT_TOKENS = 65536
DEFAULT_MAX_ROUNDS = 3
DEFAULT_STALL_PATIENCE = 2
DEFAULT_MIN_X_PROGRESS_M = 0.10
LOOP_DIR_NAME = "控制闭环"
SUMMARY_FILENAME = "控制闭环总结.json"
REDESIGN_ADVICE_FILENAME = "物理改型诊断与参数建议.md"

STATUS_COMPLETED = "COMPLETED"
STATUS_CREDIBILITY_INVALID = "STOPPED_CREDIBILITY_INVALID"
STATUS_HARD_BOTTLENECK = "STOPPED_HARD_BOTTLENECK"
STATUS_NO_PROGRESS = "STOPPED_NO_PROGRESS"
STATUS_MAX_ROUNDS = "STOPPED_MAX_ROUNDS"
STATUS_BUDGET_EXHAUSTED = "STOPPED_BUDGET_EXHAUSTED"
STATUS_INTERRUPTED = "INTERRUPTED_BY_USER"

_COMPLETED_CONCLUSIONS = frozenset({"完成", "平地运行完成"})
_NON_TERMINAL_TOOL_STATUSES = frozenset({"", "RUNNING", "PENDING", "UNKNOWN", "IN_PROGRESS"})
_PRIM_DECL_RE = re.compile(r"^V13ControlPrimitives\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\b([\s\S]*)$")
_VAR_DECL_RE = re.compile(
    r"^(?:(?:final|discrete|constant)\s+)*"
    r"(Real|Integer|Boolean|Modelica\.Units\.SI\.[A-Za-z_][A-Za-z0-9_]*)\b(.*)$",
    re.S,
)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CMD_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*_(?:cmdTorque|cmdDeg|cmdS|cmdForce)$")

_CLOSED_LOOP_CONTRACT_ADDENDUM = """
【V13.2 自主控制闭环修订契约】
1. 物理骨架（参数、车轮、机构、地形与观测）永久锁定，你只能修订 `V13_AI_CONTROL_VARS` 与 `V13_AI_CONTROL_EQUATIONS` 控制区段。
2. 只返回严格 JSON 对象（禁止 Markdown 代码围栏或额外说明），必须包含字符串字段 `"control_vars"` 与 `"control_equations"`；推荐额外提供简洁中文字符串字段 `"strategy_summary"`（1–3 句概述本轮控制策略调整要点，供人工审阅）。
3. 俯仰保护下界硬提醒：若使用 `V13ControlPrimitives.PitchGuard`，其 `pitchSoftPos` 与 `pitchHardPos`（弧度制）必须不低于用户消息给出的 `PitchGuard安全仰角下界参考_deg` 对应弧度（`deg * pi / 180`），严禁在楼梯工况下盲用默认 20°(0.35 rad) / 31.5°(0.55 rad) 造成地形几何仰角误减速。
4. 紧扣定量力学体检单与历轮错题对照表，平衡“消除辅助轮立面水平倒推力”与“主动利用机构前伸配重/有效承托”：应按越阶相位在立面前避让防倒推，并在需要前移重心或辅助承托时主动伸出/下压发挥机构作用，严禁仅为凑 `倒推=0` 而把摆臂/伸缩机构全程高抬悬空弃用。
5. 异常标记与限位/震荡硬自查：若体检单、错题表或 `previous_round_alert` 出现 `hard_stop_hit`、`near_lower_limit`、`frozen_in_stall` 或 `chatter_bounce_detected`（及 `simulation_duration_s` 异常暴涨），必须先自查：① 机构指令方向与世界角关系（`世界角 = pitch + phi`，车体大仰角爬阶时相对角 `phi` 须扣减 `pitch` 才对应水平前伸或下探，切勿反向顶死限位）；② 限位余量与阶段触发条件是否卡死冻结；③ 驱动速度环是否因卡滞（`vActual ≈ 0`）且 `kpVel` 过高 / `kvSpin` 过低诱发失载飞车–砸地高频弹跳极限环（须降低 `kpVel`、提高 `kvSpin >= 25~50` 或改用轮缘速度反馈）。不得在原失败框架上重复微调无效常值。
6. 若存在 `previous_round_alert`，表示上一轮未超越历史最佳或失败且程序已自动回退至最佳轮次（best_round）为底稿，其中附带上一轮精简力学诊断、弹跳/飞车检测结果（`chatter_bounce_detected`）、各活动机构实测位姿/限位标记与仿真耗时 `simulation_duration_s`，请充分吸收实测教训、警惕求解耗时飙升或限位顶死，勿重复已失败写法。"""


# ---------------------------------------------------------------------------
# Internal low-level helpers
# ---------------------------------------------------------------------------
def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with tmp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    _atomic_write_bytes(path, encoded)


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _truncate_expr(text: str, max_len: int = 120) -> str:
    compact = _collapse_ws(text)
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3] + "..."


def _fmt_opt_float(value: float | int | None, digits: int = 2, suffix: str = "") -> str:
    if value is None or not tools.finite(value):
        return "—"
    return f"{float(value):.{digits}f}{suffix}"


def _fmt_opt_pct(ratio: float | None, digits: int = 1) -> str:
    if ratio is None or not tools.finite(ratio):
        return "—"
    return f"{float(ratio) * 100.0:.{digits}f}%"


def _read_ledger_rows_ro(project: Path) -> tuple[tuple[Any, ...], ...]:
    """严格只读（?mode=ro）读取项目工具账本；若账本尚不存在则返回空元组。"""
    db_path = Path(project) / "执行记录" / "工具账本.sqlite"
    if not db_path.is_file():
        return ()
    if db_path.is_symlink():
        raise ValueError(f"工具账本不能为符号链接：{db_path}")
    return traj.run_snapshot(Path(project))


def _default_tool_runner(
    operation: str,
    project: Path,
    sources: Path,
    attempt: int,
    compile_attempt: int = 1,
) -> dict[str, Any]:
    return asyncio.run(tools.call_tool(operation, project, sources, attempt, compile_attempt))


def _default_llm_caller(
    project: Path,
    messages: list[dict[str, str]],
    max_tokens: int,
    meta: dict[str, Any],
) -> tuple[bytes, Path]:
    selected_model = meta["model"]
    body = {
        **streaming_settings(selected_model, max_tokens=max_tokens),
        "response_format": {"type": "json_object"},
        "messages": messages,
    }
    metadata = {
        "闭环编号": meta.get("run_id"),
        "闭环轮次": meta.get("round"),
        "子步骤": meta.get("sub_step"),
        "底稿清单SHA256": meta.get("base_manifest_sha256"),
    }
    return design_followup.request(
        project,
        meta["record_id"],
        meta["first_sha"],
        CONTROL_LOOP_ACTION,
        body,
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# Public Helper 1: latest_control_loop_summary
# ---------------------------------------------------------------------------
def latest_control_loop_summary(project: Path) -> tuple[Path, dict[str, Any]] | None:
    """纯只读扫描 project/控制闭环/闭环-*/控制闭环总结.json，按最新 (mtime, dir_name) 返回。"""
    proj = Path(project)
    loop_root = proj / LOOP_DIR_NAME
    if not loop_root.is_dir() or loop_root.is_symlink():
        return None
    candidates: list[tuple[int, str, Path, dict[str, Any]]] = []
    for entry in loop_root.glob("闭环-*"):
        if not entry.is_dir() or entry.is_symlink():
            continue
        summary_path = entry / SUMMARY_FILENAME
        if not summary_path.is_file() or summary_path.is_symlink():
            continue
        try:
            resolved = tools.inside(summary_path, proj)
            stat_info = resolved.stat()
            data = json.loads(resolved.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        candidates.append((stat_info.st_mtime_ns, entry.name, resolved, data))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, best_path, best_data = candidates[-1]
    return best_path, best_data


# ---------------------------------------------------------------------------
# Public Helper 2: resolve_best_sources_dir
# ---------------------------------------------------------------------------
def resolve_best_sources_dir(project: Path) -> tuple[Path, int | None, dict[str, Any]]:
    """从最新控制闭环总结解析并校验 best_sources_dir 与 best_simulation_attempt。"""
    proj = Path(project)
    latest = latest_control_loop_summary(proj)
    if latest is None:
        raise ValueError(
            f"项目「{proj.name}」尚无控制闭环记录（未找到 {LOOP_DIR_NAME}/闭环-*/{SUMMARY_FILENAME}）。"
        )
    summary_path, summary = latest
    best_round = summary.get("best_round")
    if best_round is None:
        status = summary.get("status") or "UNKNOWN"
        raise ValueError(
            f"最近一次控制闭环（{summary_path.parent.name}，状态 {status}）尚无通过仿真且数值可信的最佳轮次（best_round 为空）。"
        )

    best_sources_raw = summary.get("best_sources_dir")
    best_sim_attempt = summary.get("best_simulation_attempt")
    if isinstance(best_round, dict):
        if not best_sources_raw:
            best_sources_raw = best_round.get("sources_dir")
        if best_sim_attempt is None:
            best_sim_attempt = best_round.get("simulation_attempt")

    if not isinstance(best_sources_raw, str) or not best_sources_raw.strip():
        raise ValueError(f"控制闭环总结（{summary_path}）缺少有效的 best_sources_dir。")

    candidate_path = Path(best_sources_raw)
    if not candidate_path.is_absolute():
        candidate_path = proj / candidate_path
    try:
        resolved = tools.inside(candidate_path, proj)
    except ValueError as exc:
        raise ValueError(f"控制闭环最佳源码目录越界（须位于项目 {proj.name} 内）：{best_sources_raw}") from exc
    if not resolved.is_dir() or not (resolved / "manifest.json").is_file():
        raise ValueError(f"控制闭环最佳源码目录不存在或缺少 manifest.json：{resolved}")

    if best_sim_attempt is not None:
        if type(best_sim_attempt) is not int or best_sim_attempt < 1:
            raise ValueError(f"控制闭环总结中的 best_simulation_attempt 无效：{best_sim_attempt!r}")

    return resolved, best_sim_attempt, summary


# ---------------------------------------------------------------------------
# Public Helper 3: summarize_control_strategy_diff
# ---------------------------------------------------------------------------
def _parse_vars_snapshot(control_vars: str) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """轻量只读解析控制变量区中的原语实例与局部/状态变量，供策略差异对比使用。"""
    primitives: dict[str, dict[str, Any]] = {}
    local_vars: dict[str, dict[str, Any]] = {}
    if not isinstance(control_vars, str) or not control_vars.strip():
        return primitives, local_vars

    code = _mask(control_vars)
    pos = 0
    length = len(code)
    while pos < length:
        pos = _skip_ws(code, pos)
        if pos >= length:
            break
        semi = _scan_to_semicolon(code, pos)
        if semi is None:
            stmt = code[pos:].strip()
            pos = length
        else:
            stmt = code[pos:semi].strip()
            pos = semi + 1
        if not stmt:
            continue

        pm = _PRIM_DECL_RE.match(stmt)
        if pm:
            block_name = pm.group(1)
            rest = pm.group(2).strip()
            for item, _, _ in _split_top_level(rest, 0, ","):
                item_s = item.strip()
                nm = _IDENT_RE.match(item_s)
                if not nm:
                    continue
                inst = nm.group(0)
                params: dict[str, str] = {}
                dpos = _skip_ws(item_s, nm.end())
                if dpos < len(item_s) and item_s[dpos] == "(":
                    end_par = _match_balanced(item_s, dpos)
                    if end_par is not None:
                        mod_body = item_s[dpos + 1 : end_par - 1].strip()
                        if mod_body:
                            for m_item, _, _ in _split_top_level(mod_body, 0, ","):
                                ms = m_item.strip()
                                eq_i = _find_top_level_equals(ms, 0)
                                if eq_i is not None:
                                    k = ms[:eq_i].strip()
                                    v = _collapse_ws(ms[eq_i + 1 :])
                                    if k:
                                        params[k] = v
                primitives[inst] = {"block": block_name, "params": params}
            continue

        vm = _VAR_DECL_RE.match(stmt)
        if vm:
            vtype = vm.group(1)
            rest = vm.group(2).strip()
            rpos = 0
            while rpos < len(rest) and rest[rpos] == "[":
                end_br = _match_balanced(rest, rpos)
                if end_br is None:
                    break
                rpos = _skip_ws(rest, end_br)
            decl_list = rest[rpos:]
            for item, _, _ in _split_top_level(decl_list, 0, ","):
                item_s = item.strip()
                nm = _IDENT_RE.match(item_s)
                if not nm:
                    continue
                vname = nm.group(0)
                dpos = _skip_ws(item_s, nm.end())
                inline_rhs = None
                while dpos < len(item_s) and item_s[dpos] == "[":
                    end_br = _match_balanced(item_s, dpos)
                    if end_br is None:
                        break
                    dpos = _skip_ws(item_s, end_br)
                if dpos < len(item_s) and item_s[dpos] == "(":
                    end_par = _match_balanced(item_s, dpos)
                    if end_par is not None:
                        dpos = _skip_ws(item_s, end_par)
                if dpos < len(item_s) and item_s[dpos] == "=" and (dpos + 1 >= len(item_s) or item_s[dpos + 1] != "="):
                    inline_rhs = _collapse_ws(item_s[dpos + 1 :])
                local_vars[vname] = {"type": vtype, "inline_rhs": inline_rhs}
    return primitives, local_vars


def _find_depth0_word(text: str, target: str) -> tuple[int, int] | None:
    depth = 0
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "([{":
            depth += 1
            idx += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
            idx += 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            m = _IDENT_RE.match(text, idx)
            if m is None:
                idx += 1
                continue
            if m.group(0) == target:
                return idx, m.end()
            idx = m.end()
        else:
            idx += 1
    return None


def _parse_equations_snapshot(
    control_equations: str,
    primitive_names: set[str],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """轻量抽取控制指令赋值（*_cmd*）与控制原语输入端口赋值（<inst>.<port>）。"""
    commands: dict[str, list[str]] = {}
    prim_inputs: dict[str, list[str]] = {}
    if not isinstance(control_equations, str) or not control_equations.strip():
        return commands, prim_inputs

    code = _mask(control_equations)
    # 逐条按分号扫描，剥离前置 if/elseif/else/when/elsewhen/for/loop 关键字前缀以便抽取分支内赋值
    pos = 0
    length = len(code)
    while pos < length:
        pos = _skip_ws(code, pos)
        if pos >= length:
            break
        semi = _scan_to_semicolon(code, pos)
        if semi is None:
            raw_stmt = code[pos:].strip()
            pos = length
        else:
            raw_stmt = code[pos:semi].strip()
            pos = semi + 1
        if not raw_stmt:
            continue
        # 去除包裹当前语句的控制流头（如 "if cond then x = 1" -> "x = 1"）
        stmt = raw_stmt
        while True:
            head = re.match(r"^(?:end\s+(?:if|when|for)|else)\b(.*)$", stmt, re.S)
            if head:
                stmt = head.group(1).strip()
                continue
            cond_head = re.match(r"^(?:if|elseif|when|elsewhen)\b", stmt)
            if cond_head:
                then_span = _find_depth0_word(stmt[cond_head.end() :], "then")
                if then_span is not None:
                    stmt = stmt[cond_head.end() + then_span[1] :].strip()
                    continue
            for_head = re.match(r"^for\b", stmt)
            if for_head:
                loop_span = _find_depth0_word(stmt[for_head.end() :], "loop")
                if loop_span is not None:
                    stmt = stmt[for_head.end() + loop_span[1] :].strip()
                    continue
            break
        if not stmt:
            continue
        eq_idx = _find_top_level_equals(stmt, 0)
        if eq_idx is None:
            continue
        lhs = _collapse_ws(stmt[:eq_idx])
        rhs = _collapse_ws(stmt[eq_idx + 1 :])
        if not lhs or not rhs:
            continue
        if _CMD_VAR_RE.fullmatch(lhs):
            commands.setdefault(lhs, []).append(rhs)
        elif "." in lhs:
            base = lhs.split(".", 1)[0].strip()
            if base in primitive_names:
                key = re.sub(r"\s+", "", lhs)
                prim_inputs.setdefault(key, []).append(rhs)
    return commands, prim_inputs


def summarize_control_strategy_diff(
    prev_vars: str,
    prev_eqs: str,
    new_vars: str,
    new_eqs: str,
    *,
    model_summary: str | None = None,
) -> dict[str, Any]:
    """对比新旧控制区段的原语实例、参数修饰、局部变量与关键控制指令，输出结构化与人话中文摘要。"""
    prev_prims, prev_local = _parse_vars_snapshot(prev_vars or "")
    new_prims, new_local = _parse_vars_snapshot(new_vars or "")

    added_primitives: list[dict[str, Any]] = []
    removed_primitives: list[dict[str, Any]] = []
    modified_primitives: list[dict[str, Any]] = []

    for inst in sorted(set(new_prims) - set(prev_prims)):
        added_primitives.append({
            "instance": inst,
            "block": new_prims[inst]["block"],
            "params": dict(new_prims[inst]["params"]),
        })
    for inst in sorted(set(prev_prims) - set(new_prims)):
        removed_primitives.append({
            "instance": inst,
            "block": prev_prims[inst]["block"],
            "params": dict(prev_prims[inst]["params"]),
        })
    for inst in sorted(set(prev_prims) & set(new_prims)):
        old_info, new_info = prev_prims[inst], new_prims[inst]
        changed_params: dict[str, dict[str, str | None]] = {}
        all_pkeys = sorted(set(old_info["params"]) | set(new_info["params"]))
        for pk in all_pkeys:
            ov = old_info["params"].get(pk)
            nv = new_info["params"].get(pk)
            if ov != nv:
                changed_params[pk] = {"before": ov, "after": nv}
        if old_info["block"] != new_info["block"] or changed_params:
            modified_primitives.append({
                "instance": inst,
                "prev_block": old_info["block"],
                "new_block": new_info["block"],
                "changed_params": changed_params,
            })

    added_vars = sorted(set(new_local) - set(prev_local))
    removed_vars = sorted(set(prev_local) - set(new_local))

    prev_cmds, prev_pinputs = _parse_equations_snapshot(prev_eqs or "", set(prev_prims))
    new_cmds, new_pinputs = _parse_equations_snapshot(new_eqs or "", set(new_prims))

    changed_commands: list[dict[str, Any]] = []
    for target in sorted(set(prev_cmds) | set(new_cmds)):
        before_joined = " | ".join(prev_cmds.get(target, ()))
        after_joined = " | ".join(new_cmds.get(target, ()))
        if before_joined != after_joined:
            changed_commands.append({
                "target": target,
                "before": _truncate_expr(before_joined) if before_joined else None,
                "after": _truncate_expr(after_joined) if after_joined else None,
            })

    changed_prim_inputs: list[dict[str, Any]] = []
    for target in sorted(set(prev_pinputs) | set(new_pinputs)):
        before_joined = " | ".join(prev_pinputs.get(target, ()))
        after_joined = " | ".join(new_pinputs.get(target, ()))
        if before_joined != after_joined:
            changed_prim_inputs.append({
                "target": target,
                "before": _truncate_expr(before_joined) if before_joined else None,
                "after": _truncate_expr(after_joined) if after_joined else None,
            })

    clean_model_summary = (
        model_summary.strip() if isinstance(model_summary, str) and model_summary.strip() else None
    )

    human_summary: list[str] = []
    if clean_model_summary:
        human_summary.append(f"模型策略说明：{clean_model_summary}")
    for item in added_primitives:
        if item["params"]:
            ptxt = "，".join(f"{k}={v}" for k, v in item["params"].items())
            human_summary.append(f"新增控制原语 {item['instance']}（V13ControlPrimitives.{item['block']}：{ptxt}）")
        else:
            human_summary.append(f"新增控制原语 {item['instance']}（V13ControlPrimitives.{item['block']}，默认参数）")
    for item in removed_primitives:
        human_summary.append(f"移除控制原语 {item['instance']}（V13ControlPrimitives.{item['block']}）")
    for item in modified_primitives:
        parts = []
        if item["prev_block"] != item["new_block"]:
            parts.append(f"类型 {item['prev_block']} → {item['new_block']}")
        for pk, diff_pair in item["changed_params"].items():
            b_txt = diff_pair["before"] if diff_pair["before"] is not None else "默认"
            a_txt = diff_pair["after"] if diff_pair["after"] is not None else "默认"
            parts.append(f"{pk}: {b_txt} → {a_txt}")
        human_summary.append(f"调整原语 {item['instance']}（{item['new_block']}）：{'；'.join(parts)}")
    if added_vars:
        human_summary.append(f"新增控制辅助/状态变量：{', '.join(added_vars)}")
    if removed_vars:
        human_summary.append(f"移除控制辅助/状态变量：{', '.join(removed_vars)}")
    if changed_commands:
        names = ", ".join(c["target"] for c in changed_commands)
        human_summary.append(f"修订 {len(changed_commands)} 项执行指令方程：{names}")
    if changed_prim_inputs:
        names = ", ".join(c["target"] for c in changed_prim_inputs[:6])
        suffix = f" 等共 {len(changed_prim_inputs)} 项" if len(changed_prim_inputs) > 6 else ""
        human_summary.append(f"调整原语输入端口绑定：{names}{suffix}")

    raw_changed = (
        _collapse_ws(_mask(prev_vars or "")) != _collapse_ws(_mask(new_vars or ""))
        or _collapse_ws(_mask(prev_eqs or "")) != _collapse_ws(_mask(new_eqs or ""))
    )
    has_effective_change = bool(
        added_primitives
        or removed_primitives
        or modified_primitives
        or added_vars
        or removed_vars
        or changed_commands
        or changed_prim_inputs
        or raw_changed
    )
    if not human_summary:
        if raw_changed:
            human_summary.append("调整了局部辅助变量表达式或内部条件分支（顶层原语与指令签名未增删）。")
        else:
            human_summary.append("控制变量区与控制方程区与参考底稿一致（无有效变更）。")

    human_text = "\n".join(f"- {line}" for line in human_summary)
    return {
        "added_primitives": added_primitives,
        "removed_primitives": removed_primitives,
        "modified_primitives": modified_primitives,
        "added_vars": added_vars,
        "removed_vars": removed_vars,
        "changed_commands": changed_commands,
        "changed_primitive_inputs": changed_prim_inputs,
        "model_summary": clean_model_summary,
        "has_effective_change": has_effective_change,
        "human_summary": human_summary,
        "human_text": human_text,
    }


# ---------------------------------------------------------------------------
# Public Helper 4: render_physical_redesign_advice
# ---------------------------------------------------------------------------
def render_physical_redesign_advice(
    summary: dict[str, Any],
    best_diag: dict[str, Any] | None,
    requirements: dict[str, Any],
) -> str:
    """汇总跨轮次实测指标与最佳轮次定量力学证据，生成《物理改型诊断与参数建议.md》（绝不编造数据）。"""
    proj_name = summary.get("project") or "未知项目"
    run_id = summary.get("run_id") or "—"
    status = summary.get("status") or "UNKNOWN"
    stop_reason = summary.get("stop_reason") or "未达任务完成条件。"
    best_round = summary.get("best_round")
    best_sources_dir = summary.get("best_sources_dir") or "无"
    best_sim_attempt = summary.get("best_simulation_attempt")
    design_sha = summary.get("design_sha256") or "—"

    lines: list[str] = [
        f"# {proj_name} 物理改型诊断与参数建议",
        "",
        "> 本文档由 V13.2 自主控制闭环引擎基于已绑定、经哈希校验的真实仿真轨迹与锁定模型参数自动生成，所有数值均来自实测轨迹或锁定清单，无任何推测性编造。",
        "",
        "## 1. 闭环终止结论与最佳轮次",
        "",
        f"- **项目名称**：`{proj_name}`",
        f"- **闭环编号**：`{run_id}`",
        f"- **确认设计 SHA-256**：`{design_sha}`",
        f"- **退出状态**：`{status}`",
        f"- **终止原因**：{stop_reason}",
        f"- **最佳可信轮次**：`{f'Round {best_round}' if best_round is not None else '无（尚无通过仿真且数值可信的轮次）'}`",
        f"- **最佳源码目录**：`{best_sources_dir}`",
        f"- **最佳仿真序号**：`{best_sim_attempt if best_sim_attempt is not None else '—'}`",
        "",
        "## 2. 跨轮次实测指标对照表",
        "",
        "| 轮次 | 状态 | 结论 | 上楼/下楼过阶 | 净位移 Δx (m) | 末态/聚焦峰值仰角 (°) | 辅助轮倒推力 (N) | 仿真耗时 (s) | 瓶颈分类 / 说明 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    rounds = summary.get("rounds") or []
    if not rounds:
        lines.append("| — | — | 无轮次记录 | — | — | — | — | — | — |")
    else:
        for item in rounds:
            r_idx = item.get("round")
            star = " ★" if best_round is not None and r_idx == best_round else ""
            outcome = item.get("outcome") or "—"
            concl = item.get("task_conclusion") or "—"
            a_p, a_t = item.get("ascent_passed_steps"), item.get("ascent_total_steps")
            d_p, d_t = item.get("descent_passed_steps"), item.get("descent_total_steps")
            step_txt = (
                f"上 {a_p}/{a_t} · 下 {d_p}/{d_t}"
                if (a_p is not None and a_t is not None and d_p is not None and d_t is not None)
                else "—"
            )
            net_x_txt = _fmt_opt_float(item.get("net_x_m"), 3)
            end_p = _fmt_opt_float(item.get("end_pitch_deg"), 2)
            peak_p = _fmt_opt_float(item.get("peak_pitch_focus_deg"), 2)
            pitch_txt = f"{end_p} / {peak_p}" if (end_p != "—" or peak_p != "—") else "—"
            aux_txt = _fmt_opt_float(item.get("aux_backward_push_N"), 1)
            dur_txt = _fmt_opt_float(item.get("simulation_duration_s"), 1)
            note_parts: list[str] = []
            if item.get("bottleneck_classification"):
                note_parts.append(str(item["bottleneck_classification"]))
            if item.get("failure_detail"):
                note_parts.append(_truncate_expr(str(item["failure_detail"]), 70))
            elif item.get("comparison_vs_best"):
                note_parts.append(str(item["comparison_vs_best"]))
            note_txt = "；".join(note_parts) if note_parts else "—"
            lines.append(
                f"| R{r_idx}{star} | `{outcome}` | {concl} | {step_txt} | {net_x_txt} | {pitch_txt} | {aux_txt} | {dur_txt} | {note_txt} |"
            )

    lines.append("")
    lines.append("## 3. 最佳轮次定量力学证据")
    lines.append("")

    if best_diag is None:
        lines.append("当前尚无可供力学诊断的可信轨迹 CSV（请优先核查编译、仿真进程或数值可信度失败原因）。")
        # 列出最后一轮的数值可信度或工具报错
        if rounds:
            last_r = rounds[-1]
            c_probs = last_r.get("credibility_problems") or []
            r_probs = last_r.get("readback_problems") or []
            if c_probs or r_probs:
                lines.append("")
                lines.append("### 数值可信度 / 读回问题清单")
                for p in (*r_probs, *c_probs):
                    lines.append(f"- {p}")
    else:
        vs = best_diag.get("vehicle_summary") or {}
        sl = best_diag.get("stall_localization") or {}
        pg = best_diag.get("pitch_geometry") or {}
        abp = best_diag.get("aux_wheel_riser_backward_push") or {}
        qsc = best_diag.get("quasi_static_climbing_check") or {}
        wb_map = (best_diag.get("wheel_force_bottlenecks") or {}).get("by_id") or {}
        md_info = best_diag.get("mechanism_diagnostics") or {}
        gc = best_diag.get("geometry_clearance_check") or {}
        hb = best_diag.get("hard_bottleneck_assessment") or {}
        twt = sl.get("time_window_truncation") or {}

        lines.extend([
            f"- **整车汇总**：总质量 `{_fmt_opt_float(vs.get('total_mass_kg'), 2, ' kg')}`（重力 `{_fmt_opt_float(vs.get('weight_N'), 1, ' N')}`），"
            f"地形类型 `{best_diag.get('terrain_type', '—')}`，平均阶坡角 `{_fmt_opt_float(vs.get('stair_slope_deg'), 2, '°')}`，"
            f"主轮 `{', '.join(vs.get('main_wheel_ids') or []) or '—'}`，辅助轮 `{', '.join(vs.get('auxiliary_wheel_ids') or []) or '无'}`，"
            f"活动机构 `{', '.join(vs.get('mechanism_ids') or []) or '无（纯固定轮）'}`。",
            f"- **机械硬瓶颈综合判定**：`{hb.get('classification', '—')}`（`suspected_hard={hb.get('suspected_hard_bottleneck')}`，"
            f"`early_stop={hb.get('early_stop_recommended')}`，`confidence={hb.get('confidence')}`）——{hb.get('summary', '')}",
            "",
        ])

        lines.append("### 3.1 俯仰角几何因果（`pitch_geometry`）")
        if pg.get("applicable"):
            lines.extend([
                f"- 前/后主轮：`{pg.get('front_main_id')}` / `{pg.get('rear_main_id')}`（轴距 `{_fmt_opt_float(pg.get('wheelbase_m'), 3, ' m')}`）",
                f"- 地形锁死仰角：`{pg.get('terrain_locked_pitch')}` | 双主轮接地占比：`{_fmt_opt_pct(pg.get('both_grounded_ratio_focus'))}` | 实测最大双轮接地仰角：`{_fmt_opt_float(pg.get('observed_terrain_pitch_deg'), 2, '°')}`",
                f"- 离地过仰幅度：`{_fmt_opt_float(pg.get('excess_over_terrain_pitch_deg'), 2, '°')}`（离地侧：`{pg.get('lifted_side')}`，净距 `{_fmt_opt_float((pg.get('lift_clearance_m') or 0.0) * 1000.0, 1, ' mm')}`）",
                f"- `PitchGuard` 安全仰角下界参考：`>= {_fmt_opt_float(pg.get('recommended_pitch_guard_floor_deg'), 1, '°')}`",
                f"- 判读：{pg.get('summary', '')}",
            ])
        else:
            lines.append(f"- {pg.get('summary') or '主轮数量不足，俯仰几何因果不适用。'}")
        lines.append("")

        lines.append("### 3.2 辅助轮立面水平倒推力（`aux_wheel_riser_backward_push`）")
        if abp.get("applicable"):
            lines.append(
                f"- 检出状态：`{abp.get('detected')}` | 合计均值 `{_fmt_opt_float(abp.get('total_mean_backward_push_N'), 1, ' N')}`"
                f"（占车重 `{_fmt_opt_pct(abp.get('weight_ratio'))}`，峰值 `{_fmt_opt_float(abp.get('total_peak_backward_push_N'), 1, ' N')}`）"
            )
            for wid, item in (abp.get("by_id") or {}).items():
                lines.append(
                    f"  - `{wid}`：均值 `{_fmt_opt_float(item.get('mean_backward_push_N'), 1, ' N')}`，"
                    f"峰值 `{_fmt_opt_float(item.get('peak_backward_push_N'), 1, ' N')}`，"
                    f"激活占比 `{_fmt_opt_pct(item.get('active_ratio'))}`，占车重 `{_fmt_opt_pct(item.get('weight_ratio'))}`"
                )
            lines.append(f"- 判读：{abp.get('summary', '')}")
        else:
            lines.append(f"- {abp.get('summary') or '不适用（无辅助轮或非上升工况）。'}")
        lines.append("")

        lines.append("### 3.3 实测姿态准静态越阶可行性核算（`quasi_static_climbing_check`）")
        if qsc.get("applicable"):
            basis_label = qsc.get("load_basis_label") or qsc.get("wheel_load_method") or "—"
            lines.append(
                f"- 不可行标记：`{qsc.get('quasi_static_infeasible')}` | 严重度：`{qsc.get('severity')}` | "
                f"活动机构防误杀保护：`{qsc.get('mechanism_protection_applied')}` | 统计口径：`{basis_label}`（`{qsc.get('wheel_load_method')}`）"
            )
            for wid, item in (qsc.get("by_wheel") or {}).items():
                preq = _fmt_opt_float(item.get("required_push_N"), 1, " N") if item.get("required_push_N") is not None else "∞"
                margin = _fmt_opt_float(item.get("net_traction_margin_N"), 1, " N") if item.get("net_traction_margin_N") is not None else "无解"
                shift_extra = ""
                if tools.finite(item.get("required_com_forward_shift_mm")):
                    hshift_txt = (
                        f" / 水平前移约 `{float(item['required_com_horizontal_shift_mm']):.1f} mm`"
                        if tools.finite(item.get("required_com_horizontal_shift_mm"))
                        else ""
                    )
                    shift_extra = (
                        f"；整车质心纵向至少前移约 `{float(item['required_com_forward_shift_mm']):.1f} mm`{hshift_txt}"
                    )
                lines.append(
                    f"  - `{wid}`：`h={_fmt_opt_float((item.get('step_rise_m') or 0.0) * 1000.0, 1, ' mm')}` vs "
                    f"`h_max_self={_fmt_opt_float((item.get('h_max_self_m') or 0.0) * 1000.0, 1, ' mm')}`"
                    f"（`r={_fmt_opt_float((item.get('radius_m') or 0.0) * 1000.0, 1, ' mm')}`, `μ={_fmt_opt_float(item.get('friction_mu'), 2)}`, `α={_fmt_opt_float(item.get('contact_angle_used_deg'), 1, '°')}`）；"
                    f"承载 `{_fmt_opt_float(item.get('wheel_load_N'), 1, ' N')}`（`{_fmt_opt_pct(item.get('wheel_load_share'))}`，临界上限 `{_fmt_opt_pct(item.get('critical_load_share_max'))}`）；"
                    f"`P_req={preq}`，`F_avail={_fmt_opt_float(item.get('available_traction_N'), 1, ' N')}`，"
                    f"`F_aux={_fmt_opt_float(item.get('aux_backward_push_N'), 1, ' N')}`，净余量 `{margin}`{shift_extra}"
                )
            lever_info = qsc.get("aux_lever_analysis") or {}
            if lever_info.get("applicable"):
                dx_mm_val = (
                    float(lever_info["aux_minus_front_x_m"]) * 1000.0
                    if tools.finite(lever_info.get("aux_minus_front_x_m"))
                    else None
                )
                lines.append(
                    f"- 辅助机构静力学杠杆判据（`{lever_info.get('source_id')}`）："
                    f"`x_aux - x_front = {_fmt_opt_float(dx_mm_val, 1, ' mm')}`，"
                    f"`dFz_rear / dFn_aux = {_fmt_opt_float(lever_info.get('dFz_rear_per_dFn_aux'), 2)}`，"
                    f"效应分类 `{lever_info.get('lever_effect')}`"
                )
            if qsc.get("load_transfer_hint"):
                lines.append(f"- 载荷转移提示：{qsc['load_transfer_hint']}")
        else:
            lines.append(f"- {qsc.get('summary') or '不适用（聚焦窗内无卡在上升立面的主轮）。'}")
        lines.append("")

        lines.append("### 3.4 轮组受力瓶颈（`wheel_force_bottlenecks`）")
        lines.append("| 轮组 | 角色 | 驱动 | 瓶颈标签 | 接触模式 | 法向均值 (N) | 载荷占比 | 扭矩均利用 (饱和占比) | 切向滑移均 (m/s) | 悬空占比 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        wheels_stall = sl.get("wheels_at_stall") or {}
        for wid, wb in wb_map.items():
            wfw = wb.get("focus_window") or {}
            slip = wfw.get("slip") or {}
            ws = wheels_stall.get(wid) or {}
            u_txt = (
                f"{_fmt_opt_pct(wfw.get('mean_utilization_ratio'))} ({_fmt_opt_pct(wfw.get('saturation_ratio'))})"
                if wb.get("driven")
                else "被动"
            )
            lines.append(
                f"| `{wid}` | {wb.get('role')} | {'主动' if wb.get('driven') else '从动'} | "
                f"{wb.get('bottleneck_label')} | `{ws.get('contact_mode', '—')}` | "
                f"{_fmt_opt_float(wfw.get('mean_contact_normal_N'), 1)} | {_fmt_opt_pct(wfw.get('load_share_ratio'))} | "
                f"{u_txt} | {_fmt_opt_float(slip.get('mean_abs_tangential_slip_m_s'), 3)} | {_fmt_opt_pct(wfw.get('airborne_ratio'))} |"
            )
        lines.append("")

        lines.append("### 3.5 活动机构诊断（`mechanism_diagnostics`）")
        if (md_info.get("count") or 0) > 0:
            for mid, md in (md_info.get("by_id") or {}).items():
                pos = md.get("position") or {}
                eff = md.get("effort") or {}
                hs = md.get("hard_stop") or {}
                flags_txt = "、".join(md.get("diagnostic_flags") or []) or "无"
                lines.append(
                    f"- `{mid}`（{md.get('type')}，{md.get('control_mode')}）："
                    f"位置(卡前→末) `{_fmt_opt_float(pos.get('pre_stall'), 3)}` → `{_fmt_opt_float(pos.get('stall_end'), 3)} {md.get('unit_pos', '')}`"
                    f"（限位 `[{pos.get('min_limit')}, {pos.get('max_limit')}]`），"
                    f"出力峰利用 `{_fmt_opt_pct(eff.get('peak_utilization_run'))}`（窗饱和 `{_fmt_opt_pct(eff.get('saturation_ratio_focus'))}`），"
                    f"限位最大压入 `{_fmt_opt_float(hs.get('max_penetration_mm'), 3, ' mm')}`，标记：`{flags_txt}`"
                )
        else:
            lines.append("- 本车无活动机构（纯固定轮构型）。")
        lines.append("")

        lines.append("### 3.6 纯几何 2D 后验净距检查（`geometry_clearance_check`）")
        min_clr = gc.get("min_overall_clearance_m")
        lines.append(
            f"- 全局最小 2D 中心线净距：`{_fmt_opt_float(None if min_clr is None else min_clr * 1000.0, 1, ' mm')}` | "
            f"穿阶干涉告警：`{'是' if gc.get('any_intrusion_detected') else '否'}`"
        )
        chassis_c = gc.get("chassis_mount_chord") or {}
        if chassis_c.get("applicable"):
            lines.append(
                f"  - 车架安装连线（`{chassis_c.get('segment_label')}`）：最小净距 "
                f"`{_fmt_opt_float(None if chassis_c.get('min_clearance_m') is None else chassis_c['min_clearance_m'] * 1000.0, 1, ' mm')}`"
                f"（`t={_fmt_opt_float(chassis_c.get('worst_time_s'), 2, ' s')}`）"
            )
        for mid, lk in (gc.get("mechanism_links") or {}).items():
            lines.append(
                f"  - 连杆 `{mid}`（`{lk.get('segment_label')}`）：最小净距 "
                f"`{_fmt_opt_float(None if lk.get('min_clearance_m') is None else lk['min_clearance_m'] * 1000.0, 1, ' mm')}`"
                f"（`t={_fmt_opt_float(lk.get('worst_time_s'), 2, ' s')}`，告警 `{'是' if lk.get('intrusion_detected') else '否'}`）"
            )
        if twt.get("detected"):
            lines.append("")
            lines.append("### 3.7 观察窗减速截断（`time_window_truncation`）")
            lines.append(
                f"- 末段 `{_fmt_opt_float(twt.get('tail_window_duration_s'), 1, ' s')}` 平均前进速度 "
                f"`{_fmt_opt_float(twt.get('tail_mean_speed_mps'), 3, ' m/s')}`，"
                f"剩余距离 `{_fmt_opt_float(twt.get('remaining_distance_m'), 3, ' m')}`，"
                f"按当前速度预计还需 `{_fmt_opt_float(twt.get('estimated_remaining_time_s'), 1, ' s')}`。"
            )

    lines.append("")
    lines.append("## 4. 可操作的物理改型与参数调整建议")
    lines.append("")

    params = requirements.get("parameters") if isinstance(requirements, dict) else {}
    if not isinstance(params, dict):
        params = {}
    advice_items: list[str] = []

    if status == STATUS_CREDIBILITY_INVALID:
        advice_items.append(
            "**先修复数值可信度/求解稳定性**：当前存在能量残差、轮心穿入、压入比超限或读回不完整问题；"
            "请先核查接触刚度/阻尼（`contactK`/`contactC`）、控制指令平滑度（引入 `RateLimitedRamp` 消除阶跃冲击）与时间步长设置，确认可信度恢复「通过」后再评估任务成败。"
        )

    if best_diag is not None:
        hb = best_diag.get("hard_bottleneck_assessment") or {}
        qsc = best_diag.get("quasi_static_climbing_check") or {}
        abp = best_diag.get("aux_wheel_riser_backward_push") or {}
        gc = best_diag.get("geometry_clearance_check") or {}
        pg = best_diag.get("pitch_geometry") or {}
        twt = (best_diag.get("stall_localization") or {}).get("time_window_truncation") or {}
        wb_map = (best_diag.get("wheel_force_bottlenecks") or {}).get("by_id") or {}
        md_map = (best_diag.get("mechanism_diagnostics") or {}).get("by_id") or {}

        ind_codes = {ind.get("code") for ind in (hb.get("indicators") or []) if isinstance(ind, dict)}

        if qsc.get("applicable") and qsc.get("quasi_static_infeasible"):
            pwid = qsc.get("primary_blocked_wheel_id")
            pinfo = (qsc.get("by_wheel") or {}).get(pwid) or {}
            rad_mm = (pinfo.get("radius_m") or 0.0) * 1000.0
            h_mm = (pinfo.get("step_rise_m") or 0.0) * 1000.0
            hself_mm = (pinfo.get("h_max_self_m") or 0.0) * 1000.0
            deficit_n = None if pinfo.get("net_traction_margin_N") is None else max(0.0, -float(pinfo["net_traction_margin_N"]))
            if pinfo.get("wall_blocked"):
                advice_items.append(
                    f"**主轮半径几何不足（`{pwid}`）**：当前轮半径 `{rad_mm:.1f} mm <= 阶高 {h_mm:.1f} mm`，存在刚体立面死锁；"
                    f"建议增大主轮半径至明显大于阶高（例如 `r > {h_mm * 1.15:.0f} mm`），或增设主动抬升/支撑机构跨越该阶高。"
                )
            else:
                deficit_txt = f"当前准静态牵引缺口约 `{deficit_n:.1f} N`" if deficit_n is not None else "当前准静态余量无解"
                basis_label = pinfo.get("load_basis_label") or qsc.get("load_basis_label") or "当前实测口径"
                req_shift_mm = pinfo.get("required_com_forward_shift_mm")
                if req_shift_mm is None:
                    req_shift_mm = qsc.get("required_com_forward_shift_mm")
                req_hshift_mm = pinfo.get("required_com_horizontal_shift_mm")
                if req_hshift_mm is None:
                    req_hshift_mm = qsc.get("required_com_horizontal_shift_mm")
                if tools.finite(req_shift_mm) and float(req_shift_mm) > 0.0:
                    h_part = (
                        f"（对应当前仰角水平前移约 `{float(req_hshift_mm):.1f} mm`）"
                        if tools.finite(req_hshift_mm)
                        else ""
                    )
                    com_advice = (
                        f"① 前移整车质心（调整 `chassisCmX` 或前部质量布局）：按{basis_label}定量估算，"
                        f"至少需将整车质心沿车体纵向向前移动约 `{float(req_shift_mm):.1f} mm`{h_part}，"
                        f"以将 `{pwid}` 承载比降至临界上限 `{_fmt_opt_pct(pinfo.get('critical_load_share_max'))}` 以下"
                    )
                else:
                    com_advice = f"① 将整车质心 `chassisCmX` 朝协助牵引轮一侧移动以卸载 `{pwid}`"

                ref_r_mm = pinfo.get("reference_min_radius_mm")
                if tools.finite(ref_r_mm) and float(ref_r_mm) > rad_mm:
                    rad_advice = (
                        f"② 增大主轮半径以降低越阶接触角与推力系数（当前 `r={rad_mm:.1f} mm`，"
                        f"按当前承载比与摩擦系数粗估，增大至 `r > {float(ref_r_mm):.0f} mm` 可显著缓解准静态承载超限）"
                    )
                else:
                    rad_advice = f"② 增大主轮半径（当前 `{rad_mm:.1f} mm`）以降低越阶接触角与推力系数"

                lever_note = ""
                lever_info = qsc.get("aux_lever_analysis") or {}
                lever_positive = bool(
                    lever_info.get("applicable")
                    and (
                        lever_info.get("lever_sign") == 1
                        or lever_info.get("lever_effect") == "crowbar_increases_rear_load"
                    )
                )
                if lever_positive:
                    main_ids_list = list((best_diag.get("vehicle_summary") or {}).get("main_wheel_ids") or [])
                    front_mid = lever_info.get("front_main_id")
                    rear_mid = lever_info.get("rear_main_id")
                    if pwid is not None and front_mid is not None and pwid == front_mid:
                        is_front_blocked = True
                    elif pwid is not None and rear_mid is not None and pwid == rear_mid:
                        is_front_blocked = False
                    elif pwid in main_ids_list and len(main_ids_list) >= 2:
                        is_front_blocked = main_ids_list.index(pwid) < (len(main_ids_list) // 2)
                    else:
                        is_front_blocked = False

                    if is_front_blocked:
                        lever_note = (
                            f"；注意静力学杠杆判据显示前置辅助机构 `{lever_info.get('source_id')}` 位于前主轮前方"
                            f"（`dFz_rear/dFn_aux = {_fmt_opt_float(lever_info.get('dFz_rear_per_dFn_aux'), 2)} > 0`），"
                            "适度向下压地可产生抬车头力矩以卸载前主轮，但同时会将载荷向后主轮转移，须留意防止后主轮在随后登阶时超载"
                        )
                    else:
                        lever_note = (
                            f"；注意静力学杠杆判据显示 `{lever_info.get('source_id')}` 接触点位于前主轮支点前方"
                            f"（`dFz_rear/dFn_aux = {_fmt_opt_float(lever_info.get('dFz_rear_per_dFn_aux'), 2)} > 0`），"
                            "向下压地承托会因撬棍力矩加重后轮载荷，若需辅助支撑卸载后轮，应考虑悬空前伸配重或在前后主轮之间/后方增设支撑点"
                        )

                advice_items.append(
                    f"**改善准静态越阶牵引与质心分配（`{pwid}`）**：实测 `h={h_mm:.1f} mm > 单轮自爬极限 {hself_mm:.1f} mm`，{deficit_txt}，"
                    f"按{basis_label} `{pwid}` 承载比 `{_fmt_opt_pct(pinfo.get('wheel_load_share'))}` 高于临界上限 `{_fmt_opt_pct(pinfo.get('critical_load_share_max'))}`；"
                    f"可考虑：{com_advice}；{rad_advice}；"
                    f"③ 核实轮胎-台阶静摩擦系数 `frictionMu`（当前 `{_fmt_opt_float(pinfo.get('friction_mu'), 2)}`）是否偏保守{lever_note}。"
                )

        if abp.get("detected"):
            wids_txt = "、".join(abp.get("affected_wheel_ids") or [])
            advice_items.append(
                f"**消除辅助轮立面干涉（`{wids_txt}`）**：聚焦窗内辅助轮对上升立面产生均值 "
                f"`{_fmt_opt_float(abp.get('total_mean_backward_push_N'), 1, ' N')}`（占车重 `{_fmt_opt_pct(abp.get('weight_ratio'))}`）的水平向后阻滞力；"
                "若纯控制已接近行程极限仍无法避让立面，建议增大对应摆臂抬升角上限/伸缩行程，或提高辅助轮安装离地高度 `dz`。"
            )

        sat_mains = [
            wid for wid, wb in wb_map.items()
            if wb.get("role") == "main" and wb.get("bottleneck_tag") in ("torque_saturated_stall", "torque_and_friction_saturated")
        ]
        if sat_mains:
            lim_parts = []
            for wid in sat_mains:
                tlim = params.get(f"{wid}_torqueLimit")
                if tools.finite(tlim):
                    lim_parts.append(f"`{wid}_torqueLimit={float(tlim):.1f} N·m`")
            lim_txt = f"（当前锁定限扭：{', '.join(lim_parts)}）" if lim_parts else ""
            advice_items.append(
                f"**核查主驱动额定扭矩与整车质量**：主轮 `{', '.join(sat_mains)}` 在卡阶窗内持续满扭矩饱和{lim_txt}；"
                "建议提高驱动电机/减速箱额定输出扭矩，或在允许范围内降低整车总质量以增加爬阶推重比。"
            )

        for mid, md in md_map.items():
            flags = set(md.get("diagnostic_flags") or [])
            if "effort_saturated" in flags or "near_lower_limit" in flags or "near_upper_limit" in flags:
                pos = md.get("position") or {}
                eff = md.get("effort") or {}
                advice_items.append(
                    f"**复核活动机构 `{mid}` 行程与出力裕量**：当前标记 `{', '.join(sorted(flags))}`，"
                    f"行程限位 `[{pos.get('min_limit')}, {pos.get('max_limit')}] {md.get('unit_pos', '')}`，"
                    f"出力限值 `{_fmt_opt_float(eff.get('limit'), 1, ' ' + md.get('unit_effort', ''))}`；"
                    "若任务需要更大位姿调节能力，建议在设计修订中放宽行程或提升机构驱动额定力/扭矩。"
                )

        if gc.get("any_intrusion_detected"):
            advice_items.append(
                f"**消除底盘/连杆穿阶干涉风险**：2D 后验中心线最小净距为 "
                f"`{_fmt_opt_float((gc.get('min_overall_clearance_m') or 0.0) * 1000.0, 1, ' mm')}`（低于 `-5 mm` 告警线）；"
                "建议抬高车架底盘相对轮心的安装高度、缩短过长轴距或增加主轮外径以保证过折角净距。"
            )

        if twt.get("detected"):
            advice_items.append(
                f"**提速改善观察窗截断**：车辆未卡死且末段仍以 `{_fmt_opt_float(twt.get('tail_mean_speed_mps'), 3, ' m/s')}` 前进；"
                f"优先确认 `PitchGuard` 阈值不低于 `{_fmt_opt_float(pg.get('recommended_pitch_guard_floor_deg'), 1, '°')}` 并提高巡航目标速度；"
                "若业务任务允许，也可核实仿真观察窗时长是否足以覆盖目标低速巡航。"
            )

        if "tip_over_occurred" in ind_codes:
            advice_items.append(
                "**抑制整车倾覆**：仿真发生 `>= 90°` 倾覆，建议降低质心高度 `chassisCmZ`、加长前后主轮轴距，"
                "并在控制中配置合理的 `PitchGuard` 与减速保护。"
            )

        cb = best_diag.get("chatter_bounce_check") or {}
        if cb.get("chatter_bounce_detected") or "chatter_bounce_oscillation" in ind_codes:
            aff_txt = "、".join(cb.get("affected_wheel_ids") or []) or "主/辅轮"
            advice_items.append(
                f"**消除高频离地弹跳/失载飞车震荡（`{aff_txt}`）**：聚焦窗检出最高接触翻转 "
                f"`{cb.get('max_flips', 0)}` 次 / `{_fmt_opt_float(cb.get('max_flip_freq_hz'), 2, ' Hz')}`、"
                f"最高 p95 轮缘线速度 `{_fmt_opt_float(cb.get('max_rim_speed_p95_mps'), 3, ' m/s')}`；"
                "建议降低驱动速度环增益 `kpVel`、将 `kvSpin` 提高至 `>= 25~50` 或改用轮缘线速度反馈，避免在低速卡滞时诱发失载飞车–砸地极限环。"
            )

    if not advice_items:
        advice_items.append(
            "**继续排查控制策略或局部物理约束**：当前未检出单一极端硬件硬死锁，建议结合上方跨轮次指标表与 `diagnose --best` 输出，"
            "评估是否增加控制闭环迭代预算、调整阶段切换触发条件，或对整车质心/轮径/扭矩参数做有依据的设计修订。"
        )

    for idx, text in enumerate(advice_items, 1):
        lines.append(f"{idx}. {text}")

    cmd = cli_cmd()
    q_proj = ps_quote_arg(proj_name)
    lines.extend([
        "",
        "## 5. 底线约束与后续操作",
        "",
        "- **验收底线不可放宽**：不得为使失败工况通过而放宽楼梯高度/深度、连续级数、正向下楼或数值可信度红线（能量残差 ≤ 0.01、压入比 ≤ 0.20、轮心侵入 ≤ 1e-7 m）。",
        "- **变更设计须走正式版本流程**：如需修改用户锁定规格或整车物理参数，请通过 `correct-design` 或基于修改后的规格表运行 `new <新项目> --from <已改表.xlsx>` 建立新版本并经用户确认，不得原地篡改历史归档。",
        "- **推荐复查命令**：",
        f'  - 复开最佳轮次证据链：`{cmd} reopen "{q_proj}" --best`',
        f'  - 查看最佳轮次力学诊断：`{cmd} diagnose "{q_proj}" --best`',
        f'  - 查看项目状态与预算：`{cmd} status "{q_proj}"`',
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public Helper 5: check_pending_slots (strictly read-only!)
# ---------------------------------------------------------------------------
def check_pending_slots(project: Path) -> dict[str, Any]:
    """启动预检（纯只读、零修改）：检查工具账本与 API 执行记录是否存在未终结槽位。"""
    proj = Path(project)
    pending_tool_slots: list[dict[str, Any]] = []
    pending_api_slots: list[dict[str, Any]] = []

    db_path = proj / "执行记录" / "工具账本.sqlite"
    if db_path.is_file() and not db_path.is_symlink():
        try:
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
                try:
                    rows = conn.execute(
                        "SELECT operation, number, source_sha256, authority_sha256, dependency, started_utc, result "
                        "FROM attempts ORDER BY operation, number"
                    ).fetchall()
                except sqlite3.OperationalError as exc:
                    if "no such table" in str(exc).lower():
                        rows = []
                    else:
                        raise
            for op, num, src_sha, _auth_sha, _dep, started_utc, raw_result in rows:
                if raw_result is None or (isinstance(raw_result, str) and not raw_result.strip()):
                    pending_tool_slots.append({
                        "operation": op,
                        "attempt": num,
                        "source_sha256": src_sha,
                        "started_utc": started_utc,
                        "status": "PENDING_NULL_RESULT",
                        "reason": "工具账本已登记领取但尚无终态回执（result IS NULL）。",
                    })
                    continue
                try:
                    parsed = json.loads(raw_result)
                except (ValueError, TypeError):
                    pending_tool_slots.append({
                        "operation": op,
                        "attempt": num,
                        "source_sha256": src_sha,
                        "started_utc": started_utc,
                        "status": "CORRUPT_RESULT",
                        "reason": "工具账本终态 JSON 无法解析。",
                    })
                    continue
                if not isinstance(parsed, dict):
                    pending_tool_slots.append({
                        "operation": op,
                        "attempt": num,
                        "source_sha256": src_sha,
                        "started_utc": started_utc,
                        "status": "INVALID_RESULT",
                        "reason": "工具账本终态记录非 JSON 对象。",
                    })
                    continue
                st = str(parsed.get("status") or "").strip().upper()
                if st in _NON_TERMINAL_TOOL_STATUSES:
                    pending_tool_slots.append({
                        "operation": op,
                        "attempt": num,
                        "source_sha256": src_sha,
                        "started_utc": started_utc,
                        "status": st or "UNKNOWN",
                        "reason": f"工具动作终态未明或仍在运行（status={st or '空'}）。",
                    })
        except sqlite3.Error as exc:
            pending_tool_slots.append({
                "operation": "ledger",
                "attempt": None,
                "source_sha256": None,
                "started_utc": None,
                "status": "LEDGER_UNREADABLE",
                "reason": f"只读打开工具账本失败：{exc}",
            })

    exec_root = proj / "执行记录"
    if exec_root.is_dir() and not exec_root.is_symlink():
        candidates: list[Path] = []
        first_slot = exec_root / design_http.ACTION
        if first_slot.is_dir() and not first_slot.is_symlink():
            candidates.append(first_slot)
        for slot in sorted(exec_root.glob("后续-[0-9][0-9]")):
            if slot.is_dir() and not slot.is_symlink():
                candidates.append(slot)

        for slot in candidates:
            launch_path = slot / "启动.json"
            http_path = slot / "响应" / "HTTP.json"
            if not launch_path.is_file() or http_path.is_file():
                continue
            unsent, err_info = design_http.is_confirmed_unsent_failure(slot, design_http.PRE_CONNECT_EXIT_CODE)
            if unsent:
                continue
            meta: dict[str, Any] = {}
            try:
                loaded = json.loads(launch_path.read_bytes())
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                pass
            if err_info is None:
                err_info = design_http.read_transport_error(slot)
            err_summary = (
                err_info.get("错误摘要")
                if isinstance(err_info, dict) and isinstance(err_info.get("错误摘要"), str)
                else None
            )
            pending_api_slots.append({
                "slot": slot.name,
                "path": str(slot),
                "action": meta.get("动作") or (design_http.ACTION if slot.name == design_http.ACTION else "未知动作"),
                "started_utc": meta.get("启动UTC"),
                "reserved_usd": meta.get("费用保守预留USD"),
                "error_summary": err_summary,
                "reason": "已登记启动（启动.json），但缺少服务回执（响应/HTTP.json）且非已确认未外发失败。",
            })

    has_pending = bool(pending_tool_slots or pending_api_slots)
    guidance = (
        "检测到未完结的历史执行槽位，控制闭环引擎已按安全红线拒绝启动且未改动任何账本或记录文件。"
        "请人工排查：① 检查本机是否仍有残留的 omc / 仿真 / HTTP 进程；"
        "② 核查对应 `执行记录/工具账本.sqlite`、构建日志目录及 `执行记录/<槽位>` 下的响应与传输错误文件；"
        "③ 确认历史调用结果无误后再决定人工归档修复或基于原规格表开立新项目继续。"
        if has_pending
        else ""
    )
    return {
        "has_pending": has_pending,
        "pending_tool_slots": pending_tool_slots,
        "pending_api_slots": pending_api_slots,
        "guidance": guidance,
    }


def _format_pending_slots_error(project: Path, pending: dict[str, Any]) -> str:
    lines = [
        f"项目「{project.name}」存在未完结的历史工具或 API 槽位，拒绝启动控制闭环（未篡改任何历史账本）："
    ]
    for item in pending.get("pending_tool_slots") or []:
        att = f"#{item['attempt']}" if item.get("attempt") is not None else ""
        lines.append(
            f"  - [工具账本] {item.get('operation')}{att} status={item.get('status')} "
            f"(started={item.get('started_utc') or '未知'})：{item.get('reason')}"
        )
    for item in pending.get("pending_api_slots") or []:
        err = f"；传输错误：{item['error_summary']}" if item.get("error_summary") else ""
        lines.append(
            f"  - [API 槽位] {item.get('slot')} ({item.get('action')}, started={item.get('started_utc') or '未知'})："
            f"{item.get('reason')}{err}"
        )
    if pending.get("guidance"):
        lines.append(f"排查与恢复指引：{pending['guidance']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Internal helpers for run_control_loop
# ---------------------------------------------------------------------------
def _load_design_context(
    project: Path,
    design_id: str,
    *,
    allow_minimal_offline: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    """加载已确认设计版本、整车候选与任务原文。实网路径严格走 load_confirmed_design。"""
    confirmed = None
    if not allow_minimal_offline:
        confirmed = load_confirmed_design(project, design_id, allow_fixture=False)
    else:
        review_db = project / "设计审阅" / "版本状态.sqlite3"
        if review_db.is_file():
            try:
                confirmed = load_confirmed_design(project, design_id, allow_fixture=True)
            except (ValueError, OSError, sqlite3.Error):
                confirmed = None
        if confirmed is None:
            confirm_dir = locate_saved(project / "设计审阅", "确认", design_id)
            if not confirm_dir.is_dir():
                raise ValueError(f"所选设计 {design_id[:16]} 尚无本项目的确认目录。") from None
            conf_file = confirm_dir / "确认设计.json"
            receipt_file = confirm_dir / "确认回执.json"
            if io_path(conf_file).is_file():
                data = strict_json(io_path(conf_file).read_bytes())
                receipt = data.get("确认回执") if isinstance(data, dict) else None
                if (
                    not isinstance(receipt, dict)
                    or receipt.get("设计SHA256") != design_id
                    or receipt.get("项目") != project.name
                ):
                    raise ValueError("离线测试确认设计与项目或设计摘要不符。") from None
                confirmed = data
            elif io_path(receipt_file).is_file():
                receipt = strict_json(io_path(receipt_file).read_bytes())
                if (
                    not isinstance(receipt, dict)
                    or receipt.get("设计SHA256") != design_id
                    or receipt.get("项目") != project.name
                ):
                    raise ValueError("离线测试确认回执与项目或设计摘要不符。") from None
                confirmed = {"确认回执": receipt, "设计版本": dict(receipt, 整车候选=None)}
            else:
                raise ValueError("所选确认目录缺少确认设计或确认回执文件。") from None

    version = confirmed["设计版本"]
    candidate = version.get("整车候选") if isinstance(version, dict) else None
    need = ""
    rec_id = version.get("输入记录") if isinstance(version, dict) else None
    if isinstance(rec_id, str) and rec_id:
        snap = project / "读表记录" / rec_id / "设计输入.json"
        if snap.is_file():
            try:
                need = str(strict_json(snap.read_bytes()).get("任务原文") or "")
            except (OSError, ValueError):
                need = ""
    if not need:
        task_file = project / "任务需求.txt"
        if task_file.is_file():
            try:
                need = task_file.read_text(encoding="utf-8-sig")
            except OSError:
                need = ""
    if not need and isinstance(candidate, dict):
        need = str(candidate.get("任务摘要") or "")
    return version, candidate if isinstance(candidate, dict) else None, need


def _resolve_probes(
    project: Path,
    initial_manifest: dict[str, Any],
    *,
    use_control_primitives: bool,
    multibody_probe_info: dict[str, Any] | None,
    primitives_probe_info: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """解析并校验 2 库多体探针与可选第 3 库控制原语探针（优先复用父装配或注入探针，零多余 OMC 耗时）。"""
    planar_sha = _digest((MODULES / "V13Planar.mo").read_bytes())
    mb_sha = _digest((MODULES / "V13MultiBody.mo").read_bytes())
    mb_probe_sha = _digest((MODULES / MULTIBODY_PROBE_FILE).read_bytes())

    comp = initial_manifest.get("component_manifest") or {}
    libs_by_name = {
        entry["filename"]: entry["sha256"]
        for entry in (comp.get("libraries") or ())
        if isinstance(entry, dict) and "filename" in entry and "sha256" in entry
    }

    if multibody_probe_info is not None:
        mb_probe = dict(multibody_probe_info)
    elif (
        libs_by_name.get("V13Planar.mo") == planar_sha
        and comp.get("library_sha256") == mb_sha
        and comp.get("probe_sha256") == mb_probe_sha
    ):
        mb_probe = {
            "planar_library_sha256": planar_sha,
            "library_sha256": mb_sha,
            "probe_sha256": mb_probe_sha,
            "csv_sha256": comp.get("probe_csv_sha256", ""),
            "probe_dir": comp.get("probe_dir", ""),
        }
    else:
        if __package__:
            from .component_probe import ensure_multibody_probe
        else:
            from component_probe import ensure_multibody_probe
        mb_probe = ensure_multibody_probe(project)

    prim_probe: dict[str, Any] | None = None
    if use_control_primitives:
        prim_lib_sha = _digest((MODULES / PRIMITIVES_LIBRARY_FILE).read_bytes())
        prim_probe_sha = _digest((MODULES / PRIMITIVES_PROBE_FILE).read_bytes())
        parent_prim = comp.get("primitives_probe") if isinstance(comp.get("primitives_probe"), dict) else {}
        if primitives_probe_info is not None:
            prim_probe = dict(primitives_probe_info)
        elif (
            parent_prim.get("library_sha256") == prim_lib_sha
            and parent_prim.get("probe_sha256") == prim_probe_sha
        ):
            prim_probe = {
                "library_sha256": prim_lib_sha,
                "probe_sha256": prim_probe_sha,
                "csv_sha256": parent_prim.get("csv_sha256", ""),
                "probe_dir": parent_prim.get("probe_dir", ""),
            }
        else:
            if __package__:
                from . import control_primitives_probe
            else:
                import control_primitives_probe
            prim_probe = control_primitives_probe.ensure_primitives_probe(project)

    return mb_probe, prim_probe


def _source_binding_key(manifest_sha: str, mapping_sha: str) -> str:
    return sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()


def _find_passed_attempt(
    records: tuple[tuple[Any, ...], ...],
    operation: str,
    source_key: str,
    manifest_sha: str,
) -> tuple[int, dict[str, Any]] | None:
    matched: tuple[int, dict[str, Any]] | None = None
    for op, num, rec_source, _auth, _dep, _started, raw in records:
        if op != operation or rec_source != source_key or not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if (
            isinstance(rec, dict)
            and rec.get("status") == "PASS"
            and rec.get("manifest_sha256") == manifest_sha
        ):
            matched = (int(num), rec)
    return matched


def _find_latest_attempt(
    records: tuple[tuple[Any, ...], ...],
    operation: str,
    source_key: str,
    manifest_sha: str,
) -> tuple[int, dict[str, Any]] | None:
    passed = _find_passed_attempt(records, operation, source_key, manifest_sha)
    if passed is not None:
        return passed
    matched: tuple[int, dict[str, Any]] | None = None
    for op, num, rec_source, _auth, _dep, _started, raw in records:
        if op != operation or rec_source != source_key or not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("manifest_sha256") == manifest_sha:
            matched = (int(num), rec)
    return matched


def _next_attempt_number(records: tuple[tuple[Any, ...], ...], operation: str) -> int:
    nums = [int(num) for op, num, *_ in records if op == operation]
    return max(nums, default=0) + 1


def _check_budget_and_quotas(
    project: Path,
    *,
    messages: list[dict[str, str]] | None,
    selected_model: str,
    need_api: bool,
    need_parse: int,
    need_compile: int,
    need_simulate: int,
) -> tuple[bool, str | None, int | None]:
    """统一预算预检：共享预算窗口、API 次数/纠错/输入/余额与 >=65536 防截断门槛、以及只读工具账本额度。"""
    shared_path = project / "执行授权" / "共享预算.json"
    if not shared_path.is_file():
        return False, "项目缺少执行授权/共享预算.json，无法执行控制闭环。", None
    try:
        limits = strict_json(shared_path.read_bytes())
    except (OSError, ValueError) as exc:
        return False, f"读取共享预算失败：{exc}", None
    if not isinstance(limits, dict) or limits.get("状态") != "已批准":
        return False, "共享预算状态非「已批准」。", None

    try:
        start = datetime.fromisoformat(limits["开始UTC"])
        stop = datetime.fromisoformat(limits["截止UTC"])
    except (KeyError, ValueError, TypeError):
        return False, "共享预算缺少有效起止 UTC 时间。", None
    now = datetime.now(timezone.utc)
    if start.tzinfo is None or stop.tzinfo is None or not (start <= now < stop):
        return False, "共享预算执行窗口尚未开启或已关闭。", None

    max_out_allowed: int | None = None
    if need_api:
        if messages is None:
            return False, "API 预检缺少 messages 内容。", None
        try:
            spent = (
                design_followup.usage(project)
                if (project / "执行记录").is_dir()
                else {
                    "请求": 0, "纠错": 0, "纠错轮数": 0, "纠错请求次数": 0,
                    "源码纠错轮数": 0, "源码纠错请求次数": 0,
                    "输入": 0, "输出": 0, "估算费用USD上界": Decimal(0),
                }
            )
        except (OSError, ValueError, KeyError) as exc:
            return False, f"统计共享预算历史用量失败：{exc}", None

        req_cap = int(limits.get("请求次数", 0))
        if spent["请求"] >= req_cap:
            return False, f"API 请求次数已达共享预算上限（{spent['请求']}/{req_cap}），已安全止损并保留最佳轮次。", None

        repair_cap = min(int(limits.get("纠错轮数", 0)), int(limits.get("纠错请求次数", 0)))
        if spent["纠错请求次数"] >= repair_cap:
            return (
                False,
                f"共享预算纠错次数已用尽（{spent['纠错请求次数']}/{repair_cap}），已安全止损并保留最佳轮次。",
                None,
            )

        prompt_bound = estimate_prompt_tokens(messages)
        single_in = int(limits.get("单次输入", 0))
        remaining_in = int(limits.get("输入token", 0)) - int(spent["输入"])
        if prompt_bound > min(single_in, remaining_in):
            return (
                False,
                f"本轮工作记忆包预估输入（{prompt_bound}）超出允许输入预算上限（{min(single_in, remaining_in)}），已安全止损。",
                None,
            )

        # 结合 effective_max_output 与底层余额/剩余输出精算，防止 effective_max_output 的 MIN_OUTPUT_TOKENS 兜底掩盖真实不足
        eff_out = effective_max_output(
            project,
            model=selected_model,
            prompt_bound=prompt_bound,
            spent_fee=spent["估算费用USD上界"],
            spent_output=spent["输出"],
        )
        _, m_info = model_info(selected_model)
        true_cap = min(int(eff_out), int(m_info["max_output_tokens"]))

        single_out = limits.get("单次输出")
        if type(single_out) is int:
            true_cap = min(true_cap, single_out)

        total_out = limits.get("输出token")
        if type(total_out) is int:
            true_cap = min(true_cap, total_out - int(spent["输出"]))

        try:
            fee_limit = Decimal(str(limits["费用USD"]))
            in_rate = Decimal(str(limits.get("输入单价USD每百万", m_info["peak_input_usd_per_m"])))
            out_rate = Decimal(str(limits.get("输出单价USD每百万", m_info["peak_output_usd_per_m"])))
            spent_fee = Decimal(str(spent["估算费用USD上界"]))
            if fee_limit.is_finite() and in_rate.is_finite() and out_rate.is_finite() and out_rate > 0 and spent_fee.is_finite():
                balance = fee_limit - spent_fee
                in_cost = (in_rate * Decimal(max(0, int(prompt_bound)))) / Decimal(1_000_000)
                available = balance - in_cost
                affordable = int((available * Decimal(1_000_000)) // out_rate) if available > 0 else 0
                true_cap = min(true_cap, affordable)
        except (KeyError, TypeError, InvalidOperation):
            return False, "共享预算费用或单价字段无效。", None

        if true_cap < MIN_EFFECTIVE_OUTPUT_TOKENS:
            return (
                False,
                f"当前剩余预算对应的有效最大输出 token（{max(0, true_cap)}）低于防截断门槛 "
                f"{MIN_EFFECTIVE_OUTPUT_TOKENS}（65536），已安全止损避免思考过程被截断浪费并保留最佳轮次。",
                max(0, true_cap),
            )
        max_out_allowed = int(true_cap)

    # 只读核对工具账本额度
    if need_parse > 0 or need_compile > 0 or need_simulate > 0:
        try:
            authority, _, _ = tools.tool_authority(project)
        except ValueError as exc:
            return False, f"本地工具执行授权不可用：{exc}", max_out_allowed
        records = _read_ledger_rows_ro(project)
        for op, needed in (("parse", need_parse), ("compile", need_compile), ("simulate", need_simulate)):
            if needed <= 0:
                continue
            used = sum(1 for r in records if r[0] == op)
            cap = int(authority[tools.OPERATIONS[op]])
            if used + needed > cap:
                return (
                    False,
                    f"本地工具 {op} 剩余额度不足（已用 {used}/{cap}，本轮需 {needed} 次），已安全止损并保留最佳轮次。",
                    max_out_allowed,
                )

    return True, None, max_out_allowed


def _extract_simulation_duration_s(
    simulation: dict[str, Any] | None,
    *,
    sim_res: dict[str, Any] | None = None,
    wall_elapsed_s: float | None = None,
) -> float | None:
    """从仿真结果/账本记录提取真实仿真耗时（秒），缺省时回退到时间戳差或墙钟耗时。"""
    for src in (simulation, sim_res):
        if not isinstance(src, dict):
            continue
        proc = src.get("process")
        if isinstance(proc, dict):
            dur = proc.get("duration_s")
            if tools.finite(dur) and float(dur) >= 0.0:
                return float(dur)
        for key in ("simulation_duration_s", "duration_s", "elapsed_s"):
            dur = src.get(key)
            if tools.finite(dur) and float(dur) >= 0.0:
                return float(dur)
        launched = proc.get("launched_utc") if isinstance(proc, dict) else None
        finished = src.get("finished_utc")
        if isinstance(launched, str) and isinstance(finished, str):
            try:
                dt = (datetime.fromisoformat(finished) - datetime.fromisoformat(launched)).total_seconds()
                if math.isfinite(dt) and dt >= 0.0:
                    return float(dt)
            except ValueError:
                pass
    if tools.finite(wall_elapsed_s) and float(wall_elapsed_s) >= 0.0:
        return float(wall_elapsed_s)
    return None


def _build_compact_round_diagnostics_snapshot(diag: dict[str, Any] | None) -> dict[str, Any] | None:
    """抽取单轮精简力学诊断摘要与各活动机构实测位姿/限位标记，供回退 best_round 时消除信息断层。"""
    if not isinstance(diag, dict):
        return None
    sl = diag.get("stall_localization") or {}
    fw = sl.get("focus_window") or {}
    pose_end = sl.get("pose_at_end") or {}
    hb = diag.get("hard_bottleneck_assessment") or {}
    wb_all = diag.get("wheel_force_bottlenecks") or {}
    wb_map = wb_all.get("by_id") or {}
    wheels_stall = sl.get("wheels_at_stall") or {}
    abp = diag.get("aux_wheel_riser_backward_push") or {}
    qsc = diag.get("quasi_static_climbing_check") or {}
    md_map = (diag.get("mechanism_diagnostics") or {}).get("by_id") or {}
    cb = diag.get("chatter_bounce_check") or {}

    def _r(val: Any, digits: int) -> float | None:
        if val is None or not tools.finite(val):
            return None
        return round(float(val), digits)

    chatter_detected = bool(cb.get("chatter_bounce_detected", diag.get("chatter_bounce_detected", False)))
    chatter_brief = {
        "detected": chatter_detected,
        "affected_wheel_ids": list(cb.get("affected_wheel_ids") or []),
        "max_flip_freq_hz": _r(cb.get("max_flip_freq_hz"), 2),
        "max_flips": int(cb.get("max_flips") or 0),
        "max_rim_speed_p95_mps": _r(cb.get("max_rim_speed_p95_mps"), 3),
        "tuning_hint": cb.get("tuning_hint") or "",
    }

    wheels_brief: dict[str, Any] = {}
    for wid, wb in wb_map.items():
        wfw = wb.get("focus_window") or {}
        ws = wheels_stall.get(wid) or {}
        wheels_brief[wid] = {
            "role": wb.get("role"),
            "bottleneck": wb.get("bottleneck_tag"),
            "contact_mode": ws.get("contact_mode"),
            "mean_fn_N": _r(wfw.get("mean_contact_normal_N"), 1),
            "load_share_ratio": _r(wfw.get("load_share_ratio"), 3),
            "mean_torque_util": _r(wfw.get("mean_utilization_ratio"), 3),
            "torque_sat_ratio_focus": _r(wfw.get("saturation_ratio"), 3),
            "airborne_ratio": _r(wfw.get("airborne_ratio"), 3),
        }

    qs_brief: dict[str, Any]
    if qsc.get("applicable"):
        pwid = qsc.get("primary_blocked_wheel_id")
        prim = (qsc.get("by_wheel") or {}).get(pwid) or {}
        lever = qsc.get("aux_lever_analysis") or {}
        qs_brief = {
            "applicable": True,
            "quasi_static_infeasible": bool(qsc.get("quasi_static_infeasible")),
            "primary_blocked_wheel_id": pwid,
            "blocked_main_wheel_ids": list(qsc.get("blocked_main_wheel_ids") or []),
            "load_basis": qsc.get("load_basis"),
            "load_basis_label": qsc.get("load_basis_label"),
            "wheel_load_share": _r(prim.get("wheel_load_share"), 3),
            "critical_load_share_max": _r(prim.get("critical_load_share_max"), 3),
            "required_push_N": _r(prim.get("required_push_N"), 1),
            "available_traction_N": _r(prim.get("available_traction_N"), 1),
            "net_traction_margin_N": _r(prim.get("net_traction_margin_N"), 1),
            "required_com_forward_shift_mm": _r(qsc.get("required_com_forward_shift_mm"), 1),
            "aux_lever_sign": lever.get("lever_sign") if lever.get("applicable") else None,
            "aux_lever_effect": lever.get("lever_effect") if lever.get("applicable") else None,
            "load_transfer_hint": qsc.get("load_transfer_hint"),
        }
    else:
        qs_brief = {"applicable": False}

    mechanisms_brief: dict[str, Any] = {}
    for mid, m_info in md_map.items():
        pos = m_info.get("position") or {}
        hs = m_info.get("hard_stop") or {}
        eff = m_info.get("effort") or {}
        flags = list(m_info.get("diagnostic_flags") or [])
        mechanisms_brief[mid] = {
            "type": m_info.get("type"),
            "unit_pos": m_info.get("unit_pos"),
            "start": _r(pos.get("start"), 4),
            "end": _r(pos.get("end"), 4),
            "min": _r(pos.get("min"), 4),
            "max": _r(pos.get("max"), 4),
            "pre_stall": _r(pos.get("pre_stall"), 4),
            "stall_end": _r(pos.get("stall_end"), 4),
            "limits": [pos.get("min_limit"), pos.get("max_limit")],
            "near_limit": pos.get("near_which_limit"),
            "peak_effort_util_run": _r(eff.get("peak_utilization_run"), 3),
            "hard_stop_hit": "hard_stop_hit" in flags,
            "hard_stop_max_mm": _r(hs.get("max_penetration_mm"), 3),
            "frozen_in_stall": "frozen_in_stall" in flags,
            "diagnostic_flags": flags,
        }

    return {
        "focus_window": {
            "mode": fw.get("mode"),
            "start_s": _r(fw.get("start_s"), 2),
            "end_s": _r(fw.get("end_s"), 2),
            "duration_s": _r(fw.get("duration_s"), 2),
            "transient_stalls_skipped": int(sl.get("transient_stalls_skipped") or 0),
        },
        "stall_detected": bool(sl.get("stall_detected")),
        "time_window_truncated": bool(diag.get("time_window_truncated")),
        "chatter_bounce_detected": chatter_detected,
        "chatter_bounce": chatter_brief,
        "pose_at_end": {
            "x_m": _r(pose_end.get("x_m"), 4),
            "z_m": _r(pose_end.get("z_m"), 4),
            "pitch_deg": _r(pose_end.get("pitch_deg"), 2),
        },
        "bottleneck_classification": hb.get("classification"),
        "bottleneck_summary": hb.get("summary"),
        "indicator_codes": [
            ind.get("code") for ind in (hb.get("indicators") or []) if isinstance(ind, dict) and ind.get("code")
        ],
        "primary_bottleneck_wheels": list(wb_all.get("primary_bottleneck_wheels") or []),
        "aux_backward_push": {
            "detected": bool(abp.get("detected")),
            "total_mean_backward_push_N": _r(abp.get("total_mean_backward_push_N"), 1),
            "affected_wheel_ids": list(abp.get("affected_wheel_ids") or []),
        },
        "quasi_static": qs_brief,
        "wheels": wheels_brief,
        "mechanisms": mechanisms_brief,
    }


def _evaluate_simulation_run(
    project: Path,
    sources: Path,
    sim_attempt: int,
    *,
    save_trajectory: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, Any], str | None, float | None]:
    """只读读取账本与轨迹 CSV，执行 assess_run（可保存 trajectory-*.json）与 diagnose_multibody。"""
    records = _read_ledger_rows_ro(project)
    ns = SimpleNamespace(sources=sources, attempt=sim_attempt, readback=None)
    manifest, simulation, compiled, readback, binding = traj.load_run(project, ns, records)
    report = traj.assess_run(project, manifest, simulation, compiled, readback) | {"binding": binding}

    run_directory = Path(binding["simulate"])
    report_id = binding["readback_sha256"] or "no-readback"
    report_path = tools.inside(run_directory / f"trajectory-{report_id}.json", run_directory)
    if save_trajectory and readback is not None and not report_path.is_file():
        traj.save_report(run_directory, report_path, report)

    diag: dict[str, Any] | None = None
    if simulation.get("csv_path") and simulation.get("csv_sha256"):
        try:
            csv_path = tools.inside(simulation["csv_path"], tools.build_root(project))
            rows, _fault = traj.read_rows(csv_path, simulation["csv_sha256"], manifest)
            diag = mdiag.diagnose_multibody(rows, manifest, report)
        except (ValueError, OSError):
            diag = None

    saved_path_str = str(report_path) if report_path.is_file() else None
    sim_duration_s = _extract_simulation_duration_s(simulation)
    return manifest, report, diag, binding, saved_path_str, sim_duration_s


def _extract_round_metrics(
    report: dict[str, Any],
    diag: dict[str, Any] | None,
    *,
    simulation_duration_s: float | None = None,
) -> dict[str, Any]:
    task = report.get("task") or {}
    cred = report.get("credibility") or {}
    body_pose = task.get("body_pose") or {}
    conclusion = str(task.get("conclusion") or "")
    analysis_status = report.get("analysis_status")
    cred_status = cred.get("status")
    cred_passed = (analysis_status == "PASS") and (cred_status == "通过")
    task_completed = cred_passed and (conclusion in _COMPLETED_CONCLUSIONS)

    ascent_passed = int(task.get("ascent_passed_steps", 0)) if "ascent_passed_steps" in task else None
    ascent_total = int(task.get("ascent_total_steps", 0)) if "ascent_total_steps" in task else None
    descent_passed = int(task.get("descent_passed_steps", 0)) if "descent_passed_steps" in task else None
    descent_total = int(task.get("descent_total_steps", 0)) if "descent_total_steps" in task else None
    total_passed = (
        (ascent_passed or 0) + (descent_passed or 0)
        if (ascent_passed is not None or descent_passed is not None)
        else None
    )

    sl = (diag or {}).get("stall_localization") or {}
    pg = (diag or {}).get("pitch_geometry") or {}
    abp = (diag or {}).get("aux_wheel_riser_backward_push") or {}
    hb = (diag or {}).get("hard_bottleneck_assessment") or {}
    wb = (diag or {}).get("wheel_force_bottlenecks") or {}
    cb = (diag or {}).get("chatter_bounce_check") or {}

    return {
        "analysis_status": analysis_status,
        "credibility_status": cred_status,
        "credibility_passed": cred_passed,
        "credibility_problems": list(cred.get("problems") or []),
        "readback_problems": list(report.get("readback_problems") or []),
        "task_conclusion": conclusion or None,
        "task_completed": task_completed,
        "tip_over_occurred": bool(task.get("tip_over_occurred", False)),
        "ascent_passed_steps": ascent_passed,
        "ascent_total_steps": ascent_total,
        "descent_passed_steps": descent_passed,
        "descent_total_steps": descent_total,
        "total_passed_steps": total_passed,
        "net_x_m": float(body_pose["net_x_m"]) if tools.finite(body_pose.get("net_x_m")) else None,
        "end_x_m": float(body_pose["x_end_m"]) if tools.finite(body_pose.get("x_end_m")) else None,
        "end_pitch_deg": (
            float(sl["pose_at_end"]["pitch_deg"])
            if isinstance(sl.get("pose_at_end"), dict) and tools.finite(sl["pose_at_end"].get("pitch_deg"))
            else None
        ),
        "peak_pitch_focus_deg": (
            float(sl["peak_pitch_focus"]["pitch_deg"])
            if isinstance(sl.get("peak_pitch_focus"), dict) and tools.finite(sl["peak_pitch_focus"].get("pitch_deg"))
            else None
        ),
        "max_abs_pitch_deg": (
            float(body_pose["max_abs_pitch_deg"])
            if tools.finite(body_pose.get("max_abs_pitch_deg"))
            else None
        ),
        "terrain_locked_pitch": pg.get("terrain_locked_pitch") if pg else None,
        "excess_over_terrain_pitch_deg": (
            float(pg["excess_over_terrain_pitch_deg"])
            if pg and tools.finite(pg.get("excess_over_terrain_pitch_deg"))
            else None
        ),
        "recommended_pitch_guard_floor_deg": (
            float(pg["recommended_pitch_guard_floor_deg"])
            if pg and tools.finite(pg.get("recommended_pitch_guard_floor_deg"))
            else None
        ),
        "aux_backward_push_N": (
            float(abp["total_mean_backward_push_N"])
            if abp and tools.finite(abp.get("total_mean_backward_push_N"))
            else None
        ),
        "time_window_truncated": diag.get("time_window_truncated") if diag is not None else None,
        "chatter_bounce_detected": (
            bool(cb.get("chatter_bounce_detected", diag.get("chatter_bounce_detected", False)))
            if diag is not None
            else None
        ),
        "bottleneck_classification": hb.get("classification") if hb else None,
        "early_stop_recommended": hb.get("early_stop_recommended") if hb else None,
        "indicator_codes": [ind.get("code") for ind in (hb.get("indicators") or []) if isinstance(ind, dict) and ind.get("code")],
        "primary_bottleneck_wheels": list(wb.get("primary_bottleneck_wheels") or []),
        "simulation_duration_s": (
            round(float(simulation_duration_s), 3)
            if tools.finite(simulation_duration_s) and float(simulation_duration_s) >= 0.0
            else None
        ),
        "diagnostics_snapshot": _build_compact_round_diagnostics_snapshot(diag),
    }


def _compare_against_best(
    cand: dict[str, Any],
    prev_best: dict[str, Any],
    min_x_progress_m: float,
) -> tuple[bool, bool, str, str]:
    """比较新可信轮次与当前 best_round，返回 (is_better, substantive_progress, label, reason)。"""
    c_done = bool(cand.get("task_completed"))
    b_done = bool(prev_best.get("task_completed"))
    if c_done and not b_done:
        return True, True, "completed", "新完成全部任务目标且数值可信。"

    c_tip = bool(cand.get("tip_over_occurred"))
    b_tip = bool(prev_best.get("tip_over_occurred"))
    if b_tip and not c_tip:
        return True, True, "improved", "消除了先前轮次的整车翻车失稳。"
    if c_tip and not b_tip:
        return False, False, "regressed", "本轮新出现整车翻车（>=90°），判定退步并保留历史最佳。"

    c_steps = int(cand.get("total_passed_steps") or 0)
    b_steps = int(prev_best.get("total_passed_steps") or 0)
    c_dx = float(cand.get("net_x_m") or 0.0)
    b_dx = float(prev_best.get("net_x_m") or 0.0)
    delta_dx = c_dx - b_dx

    if c_steps > b_steps:
        return (
            True,
            True,
            "improved",
            f"通过台阶总数严格增加（{b_steps} → {c_steps} 级，Δx 变化 {delta_dx:+.3f} m）。",
        )
    if c_steps < b_steps:
        return (
            False,
            False,
            "regressed",
            f"通过台阶总数退步（{b_steps} → {c_steps} 级，Δx 变化 {delta_dx:+.3f} m），保留历史最佳。",
        )

    # 同阶数下按净位移阈值判定实质进展
    threshold = float(min_x_progress_m)
    if threshold > 0.0:
        progressed = delta_dx >= threshold - 1e-9
    else:
        progressed = delta_dx > 1e-9

    if progressed:
        return (
            True,
            True,
            "improved",
            f"同阶数（{c_steps} 级）下净位移取得实质进展（{b_dx:.3f} → {c_dx:.3f} m，Δ={delta_dx:+.3f} m >= {threshold:.3f} m）。",
        )
    if delta_dx < -0.02:
        return (
            False,
            False,
            "regressed",
            f"同阶数（{c_steps} 级）下净位移退步（{b_dx:.3f} → {c_dx:.3f} m，Δ={delta_dx:+.3f} m），保留历史最佳。",
        )
    return (
        False,
        False,
        "stalled",
        f"同阶数（{c_steps} 级）下净位移变化 {delta_dx:+.3f} m 未达到实质进展门槛 {threshold:.3f} m。",
    )


def _parse_llm_control_output(reply: Any) -> tuple[str, str, str | None, str | None, str | None]:
    """解析 LLM 调用返回，兼容 (raw_bytes, slot)、raw_bytes、dict 与元组形式。"""
    slot_name: str | None = None
    raw_obj = reply
    if isinstance(reply, tuple) and len(reply) == 2 and isinstance(reply[0], (bytes, bytearray, dict)):
        raw_obj, slot_ref = reply
        if isinstance(slot_ref, Path):
            slot_name = slot_ref.name
        elif isinstance(slot_ref, str) and slot_ref.strip():
            slot_name = slot_ref.strip()
    elif isinstance(reply, tuple) and len(reply) in (2, 3) and all(isinstance(x, str) or x is None for x in reply):
        ctrl_vars = reply[0] or ""
        ctrl_eqs = reply[1] or ""
        strat = reply[2] if len(reply) == 3 else None
        raw_sha = _digest(json_bytes({"control_vars": ctrl_vars, "control_equations": ctrl_eqs}))
        return ctrl_vars, ctrl_eqs, strat, raw_sha, None

    if isinstance(raw_obj, (bytes, bytearray)):
        raw_bytes = bytes(raw_obj)
        raw_sha = _digest(raw_bytes)
        ctrl_vars, ctrl_eqs = extract_control_reply(raw_bytes)
        strategy_summary: str | None = None
        try:
            content = strict_json(raw_bytes)["choices"][0]["message"]["content"].strip()
            fence = re.fullmatch(r"```(?:json|modelica)?[ \t]*\r?\n(.*?)\r?\n```", content, re.S | re.I)
            if fence and "```" not in fence[1]:
                content = fence[1].strip()
            if content.startswith("{"):
                parsed = strict_json(content)
                if isinstance(parsed, dict):
                    for key in ("strategy_summary", "策略摘要", "summary"):
                        val = parsed.get(key)
                        if isinstance(val, str) and val.strip():
                            strategy_summary = val.strip()
                            break
        except (ValueError, KeyError, IndexError, TypeError):
            strategy_summary = None
        return ctrl_vars, ctrl_eqs, strategy_summary, raw_sha, slot_name

    if isinstance(raw_obj, dict):
        if "choices" in raw_obj:
            raw_bytes = json_bytes(raw_obj)
            return _parse_llm_control_output((raw_bytes, slot_name))
        if isinstance(raw_obj.get("control_equations"), str):
            ctrl_vars = raw_obj.get("control_vars", "")
            if not isinstance(ctrl_vars, str):
                raise ValueError("LLM 返回的 control_vars 须为字符串。")
            strat = None
            for key in ("strategy_summary", "策略摘要", "summary"):
                val = raw_obj.get(key)
                if isinstance(val, str) and val.strip():
                    strat = val.strip()
                    break
            raw_sha = _digest(json_bytes(raw_obj))
            return ctrl_vars, raw_obj["control_equations"], strat, raw_sha, slot_name

    raise ValueError("无法从控制闭环模型回复中提取有效的 control_vars / control_equations。")


def _build_working_memory_messages(
    *,
    round_index: int,
    max_rounds: int,
    design_id: str,
    model_name: str,
    need: str,
    requirements: dict[str, Any],
    use_control_primitives: bool,
    base_state: dict[str, Any],
    rounds_history: list[dict[str, Any]],
    previous_round_alert: dict[str, Any] | None,
    retry_context: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """组装结构化工作记忆包（永远以 best_round 为修订底稿 + 历轮错题表 + 退步/报错警示）。"""
    sys_prompt = (
        multibody_system_prompt(
            MULTIBODY_MODELICA_REPAIR_SYSTEM,
            include_primitives=use_control_primitives,
            gate_version=CONTROL_GATE_VERSION,
        )
        + "\n"
        + _CLOSED_LOOP_CONTRACT_ADDENDUM
    )

    best_diag = base_state["diag"]
    pg = (best_diag or {}).get("pitch_geometry") or {}
    pg_floor_deg = pg.get("recommended_pitch_guard_floor_deg")
    pg_floor_rad = round(math.radians(float(pg_floor_deg)), 4) if tools.finite(pg_floor_deg) else None

    params = requirements.get("parameters") or {}
    ta = requirements.get("terrain_arrays") or {}
    terrain_overview = {
        "terrain_type": (best_diag or {}).get("terrain_type"),
        "nFaces": ta.get("nFaces"),
        "faces": ta.get("faces"),
        "levels": ta.get("levels"),
        "stair_slope_deg": ((best_diag or {}).get("vehicle_summary") or {}).get("stair_slope_deg"),
        "anchors": {
            k: params[k]
            for k in (
                "stepCount", "stepRise", "stepRun", "firstRiserX", "lastRiserX",
                "upExitX", "downEntryX", "downExitX", "terrainStartZ", "terrainEndZ", "terrainPeakZ",
            )
            if k in params
        },
    }

    error_table: list[dict[str, Any]] = []
    for item in rounds_history:
        sdiff = item.get("strategy_diff") or {}
        snap = item.get("diagnostics_snapshot") if isinstance(item.get("diagnostics_snapshot"), dict) else None
        snap_fw = (snap.get("focus_window") or {}) if snap else {}
        snap_qs = (snap.get("quasi_static") or {}) if snap else {}
        snap_mechs = (snap.get("mechanisms") or {}) if snap else {}
        snap_cb = (snap.get("chatter_bounce") or {}) if snap else {}
        chatter_flag = (
            bool(snap.get("chatter_bounce_detected"))
            if snap is not None
            else item.get("chatter_bounce_detected")
        )
        entry: dict[str, Any] = {
            "round": item.get("round"),
            "outcome": item.get("outcome"),
            "is_best_round": item.get("round") == base_state["round"],
            "comparison_vs_best": item.get("comparison_vs_best"),
            "strategy_summary": sdiff.get("human_summary") or (["初始基准（第 0 轮）"] if item.get("round") == 0 else []),
            "ascent_passed_steps": item.get("ascent_passed_steps"),
            "ascent_total_steps": item.get("ascent_total_steps"),
            "descent_passed_steps": item.get("descent_passed_steps"),
            "descent_total_steps": item.get("descent_total_steps"),
            "net_x_m": round(item["net_x_m"], 4) if tools.finite(item.get("net_x_m")) else None,
            "end_pitch_deg": round(item["end_pitch_deg"], 2) if tools.finite(item.get("end_pitch_deg")) else None,
            "terrain_locked_pitch": item.get("terrain_locked_pitch"),
            "excess_over_terrain_pitch_deg": (
                round(item["excess_over_terrain_pitch_deg"], 2)
                if tools.finite(item.get("excess_over_terrain_pitch_deg"))
                else None
            ),
            "aux_backward_push_N": (
                round(item["aux_backward_push_N"], 1)
                if tools.finite(item.get("aux_backward_push_N"))
                else None
            ),
            "simulation_duration_s": (
                round(float(item["simulation_duration_s"]), 2)
                if tools.finite(item.get("simulation_duration_s"))
                else None
            ),
            "chatter_bounce_detected": chatter_flag,
            "bottleneck_classification": item.get("bottleneck_classification"),
            "indicator_codes": item.get("indicator_codes") or [],
            "primary_bottleneck_wheels": item.get("primary_bottleneck_wheels") or [],
            "failure_detail": item.get("failure_detail"),
        }
        if snap is not None:
            if snap_cb:
                entry["chatter_bounce"] = {
                    "detected": bool(snap_cb.get("detected")),
                    "affected_wheel_ids": list(snap_cb.get("affected_wheel_ids") or []),
                    "max_flip_freq_hz": snap_cb.get("max_flip_freq_hz"),
                    "max_flips": snap_cb.get("max_flips"),
                    "max_rim_speed_p95_mps": snap_cb.get("max_rim_speed_p95_mps"),
                }
            if snap_fw.get("start_s") is not None and snap_fw.get("end_s") is not None:
                entry["focus_window_s"] = [snap_fw["start_s"], snap_fw["end_s"]]
            if snap_qs.get("applicable"):
                entry["primary_blocked_wheel_id"] = snap_qs.get("primary_blocked_wheel_id")
                entry["quasi_static_net_margin_N"] = snap_qs.get("net_traction_margin_N")
                entry["quasi_static_wheel_load_share"] = snap_qs.get("wheel_load_share")
            if snap_mechs:
                entry["mechanism_poses"] = {
                    mid: {
                        "start": m.get("start"),
                        "end": m.get("end"),
                        "min": m.get("min"),
                        "max": m.get("max"),
                        "unit": m.get("unit_pos"),
                        "flags": list(m.get("diagnostic_flags") or []),
                    }
                    for mid, m in snap_mechs.items()
                }
        error_table.append(entry)

    rolled_back = base_state["round"] != (round_index - 1)
    draft_note = (
        f"上一轮（Round {round_index - 1}）未超越历史最佳，已自动回退至最佳轮次 Round {base_state['round']} "
        "作为本轮修订底稿；请在下方底稿代码基础上定点改进，切勿重复上一轮的错误改动。"
        if rolled_back
        else f"以当前最佳轮次 Round {base_state['round']} 作为本轮修订底稿，请紧扣体检单瓶颈做最小必要且有针对性的控制改进。"
    )

    user_payload: dict[str, Any] = {
        "round": round_index,
        "max_rounds": max_rounds,
        "design_sha256": design_id,
        "model_name": model_name,
        "base_round_index": base_state["round"],
        "base_manifest_sha256": base_state["manifest_sha256"],
        "底稿说明": draft_note,
        "任务原文": need,
        "地形概览": terrain_overview,
        "允许控制接口": control_interface_summary(requirements),
        "锁定骨架参数": params,
        "PitchGuard安全仰角下界参考_deg": round(float(pg_floor_deg), 1) if tools.finite(pg_floor_deg) else None,
        "PitchGuard安全仰角下界参考_rad": pg_floor_rad,
        "底稿control_vars": base_state["control_vars"],
        "底稿control_equations": base_state["control_equations"],
        "底稿定量力学体检单": mdiag.compact_feedback_payload(best_diag) if best_diag is not None else None,
        "底稿诊断简报": mdiag.format_diagnostics_brief(best_diag) if best_diag is not None else None,
        "历轮错题对照表": error_table,
    }
    if previous_round_alert is not None:
        user_payload["previous_round_alert"] = previous_round_alert
    if retry_context is not None:
        user_payload["本轮定向修复上下文"] = retry_context

    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))},
    ]


def _check_candidate_static_gate(
    *,
    mo_skeleton: str,
    requirements: dict[str, Any],
    model_name: str,
    control_vars: str,
    control_equations: str,
    use_control_primitives: bool,
) -> tuple[bool, list[str]]:
    try:
        spliced = splice_control_sections(mo_skeleton, control_vars, control_equations)
    except ValueError as exc:
        return False, [f"控制区段拼接失败：{exc}"]
    mo_rep = check_multibody_modelica(
        spliced,
        requirements,
        model_name,
        allow_primitives=use_control_primitives,
        gate_version=CONTROL_GATE_VERSION,
    )
    return mo_rep["status"] == "PASS", list(mo_rep.get("issues") or [])


def _collect_compile_errors(compile_res: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    def _add(text: str | None) -> None:
        if isinstance(text, str):
            s = text.strip()
            if s and s not in errors:
                errors.append(s)

    for line in extract_compile_error_lines(compile_res):
        _add(line)
    _add(compile_res.get("reason"))
    for rb_key, label in (
        ("compiled_parameter_readback", "编译参数读回"),
        ("compiled_settings_readback", "编译设置读回"),
        ("compiled_terrain_readback", "编译地形数组读回"),
    ):
        rb = compile_res.get(rb_key)
        if isinstance(rb, dict) and rb.get("status") not in (None, "PASS"):
            parts = []
            if rb.get("different"):
                parts.append("不一致=" + ",".join(str(x) for x in rb["different"]))
            if rb.get("missing"):
                parts.append("缺失=" + ",".join(str(x) for x in rb["missing"]))
            if rb.get("extra"):
                parts.append("多余=" + ",".join(str(x) for x in rb["extra"]))
            if rb.get("reason"):
                parts.append(str(rb["reason"]))
            if parts:
                _add(f"{label}未通过（{rb.get('status')}）：{'；'.join(parts)}")
    if not errors:
        proc = compile_res.get("process")
        if isinstance(proc, dict) and isinstance(proc.get("error"), str) and proc["error"].strip():
            _add(f"编译进程错误：{proc['error'].strip()}")
    if not errors:
        _add("OpenModelica 编译未通过（未提取到详细报错行，请检查编译日志）。")
    return errors


def _make_empty_round_record(
    round_idx: int,
    *,
    base_round: int | None,
    base_manifest_sha: str | None,
    rolled_back: bool,
) -> dict[str, Any]:
    return {
        "round": round_idx,
        "base_round": base_round,
        "base_manifest_sha256": base_manifest_sha,
        "rolled_back_to_best": rolled_back,
        "sources_dir": None,
        "manifest_sha256": None,
        "parent_manifest_sha256": base_manifest_sha,
        "request_slots": [],
        "static_repair_count": 0,
        "compile_retry_count": 0,
        "parse_attempt": None,
        "compile_attempt": None,
        "simulation_attempt": None,
        "simulation_duration_s": None,
        "trajectory_report_path": None,
        "outcome": "RUNNING",
        "analysis_status": None,
        "credibility_status": None,
        "credibility_passed": False,
        "credibility_problems": [],
        "readback_problems": [],
        "task_conclusion": None,
        "task_completed": False,
        "tip_over_occurred": False,
        "ascent_passed_steps": None,
        "ascent_total_steps": None,
        "descent_passed_steps": None,
        "descent_total_steps": None,
        "total_passed_steps": None,
        "net_x_m": None,
        "end_x_m": None,
        "end_pitch_deg": None,
        "peak_pitch_focus_deg": None,
        "max_abs_pitch_deg": None,
        "terrain_locked_pitch": None,
        "excess_over_terrain_pitch_deg": None,
        "recommended_pitch_guard_floor_deg": None,
        "aux_backward_push_N": None,
        "time_window_truncated": None,
        "chatter_bounce_detected": None,
        "bottleneck_classification": None,
        "early_stop_recommended": None,
        "indicator_codes": [],
        "primary_bottleneck_wheels": [],
        "diagnostics_snapshot": None,
        "comparison_vs_best": "running",
        "substantive_progress": False,
        "promoted_to_best": False,
        "strategy_diff": None,
        "static_gate_issues": [],
        "compile_errors": [],
        "failure_detail": None,
        "compile_retries": [],
        "finished_utc": None,
    }


def _compact_best_metrics(round_record: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "round", "sources_dir", "manifest_sha256", "simulation_attempt", "simulation_duration_s",
        "task_conclusion", "task_completed", "tip_over_occurred",
        "ascent_passed_steps", "ascent_total_steps", "descent_passed_steps", "descent_total_steps",
        "total_passed_steps", "net_x_m", "end_x_m", "end_pitch_deg", "peak_pitch_focus_deg",
        "max_abs_pitch_deg", "terrain_locked_pitch", "excess_over_terrain_pitch_deg",
        "recommended_pitch_guard_floor_deg", "aux_backward_push_N",
        "bottleneck_classification", "credibility_status",
    )
    return {k: round_record.get(k) for k in keys}


def _build_previous_round_alert(
    prev_round: dict[str, Any],
    best_state: dict[str, Any],
) -> dict[str, Any] | None:
    if prev_round.get("promoted_to_best") or prev_round.get("round") == best_state["round"]:
        return None
    prev_dur = prev_round.get("simulation_duration_s")
    best_dur = best_state["metrics"].get("simulation_duration_s")
    prev_dur_r = round(float(prev_dur), 3) if tools.finite(prev_dur) else None
    best_dur_r = round(float(best_dur), 3) if tools.finite(best_dur) else None
    snap = prev_round.get("diagnostics_snapshot")
    snap_dict = snap if isinstance(snap, dict) else None
    snap_cb = (snap_dict.get("chatter_bounce") or {}) if snap_dict else {}
    chatter_detected = bool(
        snap_dict.get("chatter_bounce_detected")
        if snap_dict is not None
        else prev_round.get("chatter_bounce_detected")
    )

    dur_note = ""
    if prev_dur_r is not None:
        best_dur_part = (
            f"（历史最佳 Round {best_state['round']} 耗时 {best_dur_r:.1f} s）"
            if best_dur_r is not None
            else ""
        )
        dur_note = f"，仿真耗时 {prev_dur_r:.1f} s{best_dur_part}"

    chatter_note = ""
    if chatter_detected:
        aff_w = ", ".join(snap_cb.get("affected_wheel_ids") or []) or "未知轮组"
        max_flips = snap_cb.get("max_flips")
        max_freq = snap_cb.get("max_flip_freq_hz")
        max_rim = snap_cb.get("max_rim_speed_p95_mps")
        chatter_note = (
            f"；警告：上一轮检出高频离地弹跳/失载飞车（触发轮 {aff_w}，最高翻转 {max_flips} 次 / "
            f"{_fmt_opt_float(max_freq, 2, ' Hz')}，最高 p95 轮缘速度 {_fmt_opt_float(max_rim, 3, ' m/s')}），"
            "易诱发失载飞车–砸地极限环并导致求解耗时暴涨，请降低 kpVel、提高 kvSpin 至 >= 25~50 或改用轮缘线速度反馈"
        )

    alert: dict[str, Any] = {
        "failed_or_non_improving_round": prev_round.get("round"),
        "outcome": prev_round.get("outcome"),
        "comparison_vs_best": prev_round.get("comparison_vs_best"),
        "rolled_back_to_round": best_state["round"],
        "rolled_back_to_manifest_sha256": best_state["manifest_sha256"],
        "simulation_duration_s": prev_dur_r,
        "best_simulation_duration_s": best_dur_r,
        "chatter_bounce_detected": chatter_detected,
        "chatter_bounce": dict(snap_cb) if snap_cb else None,
        "summary": (
            f"上一轮（Round {prev_round.get('round')}）结果为 {prev_round.get('outcome')}（{prev_round.get('comparison_vs_best')}）"
            f"{dur_note}，未超越历史最佳 Round {best_state['round']}，已自动回退至 Round {best_state['round']} 为底稿{chatter_note}。"
        ),
        "failure_detail": prev_round.get("failure_detail"),
        "static_gate_issues": list(prev_round.get("static_gate_issues") or [])[:8],
        "compile_errors": list(prev_round.get("compile_errors") or [])[:8],
        "prev_metrics": {
            "ascent_passed_steps": prev_round.get("ascent_passed_steps"),
            "descent_passed_steps": prev_round.get("descent_passed_steps"),
            "net_x_m": prev_round.get("net_x_m"),
            "tip_over_occurred": prev_round.get("tip_over_occurred"),
            "simulation_duration_s": prev_dur_r,
            "chatter_bounce_detected": chatter_detected,
        },
        "best_metrics": {
            "ascent_passed_steps": best_state["metrics"].get("ascent_passed_steps"),
            "descent_passed_steps": best_state["metrics"].get("descent_passed_steps"),
            "net_x_m": best_state["metrics"].get("net_x_m"),
            "tip_over_occurred": best_state["metrics"].get("tip_over_occurred"),
            "simulation_duration_s": best_dur_r,
        },
        "prev_diagnostics_summary": None,
        "prev_mechanism_poses": {},
    }
    if snap_dict is not None:
        alert["prev_diagnostics_summary"] = {
            "focus_window": snap_dict.get("focus_window"),
            "stall_detected": snap_dict.get("stall_detected"),
            "time_window_truncated": snap_dict.get("time_window_truncated"),
            "chatter_bounce_detected": chatter_detected,
            "chatter_bounce": snap_dict.get("chatter_bounce"),
            "pose_at_end": snap_dict.get("pose_at_end"),
            "bottleneck_classification": snap_dict.get("bottleneck_classification"),
            "bottleneck_summary": snap_dict.get("bottleneck_summary"),
            "indicator_codes": snap_dict.get("indicator_codes"),
            "primary_bottleneck_wheels": snap_dict.get("primary_bottleneck_wheels"),
            "aux_backward_push": snap_dict.get("aux_backward_push"),
            "quasi_static": snap_dict.get("quasi_static"),
            "wheels": snap_dict.get("wheels"),
        }
        alert["prev_mechanism_poses"] = dict(snap_dict.get("mechanisms") or {})
    return alert


# ---------------------------------------------------------------------------
# Public Core Engine 6: run_control_loop
# ---------------------------------------------------------------------------
def run_control_loop(
    project: Path,
    *,
    sources: Path | None = None,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    use_control_primitives: bool = True,
    run_initial: bool = False,
    stall_patience: int = DEFAULT_STALL_PATIENCE,
    min_x_progress_m: float = DEFAULT_MIN_X_PROGRESS_M,
    max_static_repairs_per_round: int = 1,
    max_compile_retries_per_round: int = 1,
    llm_caller=None,
    tool_runner=None,
    primitives_probe_info: dict | None = None,
    multibody_probe_info: dict | None = None,
) -> dict[str, Any]:
    """V13.2 通用多体自主控制闭环引擎（仅改控制区段、锁定物理骨架、完整血缘、诚实早停与中断保存）。"""
    # 1. 参数校验与起始装配绑定
    if type(max_rounds) is not int or max_rounds < 0:
        raise ValueError(f"max_rounds 须为 >= 0 的整数（收到 {max_rounds!r}）。")
    if type(stall_patience) is not int or stall_patience < 1:
        raise ValueError(f"stall_patience 须为 >= 1 的整数（收到 {stall_patience!r}）。")
    if not tools.finite(min_x_progress_m) or min_x_progress_m < 0:
        raise ValueError(f"min_x_progress_m 须为 >= 0 的有限数值（收到 {min_x_progress_m!r}）。")
    if type(max_static_repairs_per_round) is not int or max_static_repairs_per_round < 0:
        raise ValueError(f"max_static_repairs_per_round 须为 >= 0 的整数（收到 {max_static_repairs_per_round!r}）。")
    if type(max_compile_retries_per_round) is not int or max_compile_retries_per_round < 0:
        raise ValueError(f"max_compile_retries_per_round 须为 >= 0 的整数（收到 {max_compile_retries_per_round!r}）。")

    proj = Path(project).resolve()
    if not proj.is_dir():
        raise ValueError(f"未找到有效项目目录：{proj}")

    resolved_sources = resolve_sources_dir(proj, sources)
    initial_sources = tools.inside(resolved_sources, proj)
    initial_manifest, initial_manifest_sha, initial_contents = tools.bound_sources(proj, initial_sources)
    if (
        not traj._should_use_multibody(initial_manifest)
        or initial_manifest.get("mapping_schema") != MULTIBODY_SCHEMA
    ):
        raise ValueError("控制闭环当前仅支持通用多体（confirmed_multibody_v1）装配源码。")

    design_id = initial_manifest["design_sha256"]
    model_name = initial_manifest["model_name"]
    mapping_path = tools.inside(proj / "生成条件" / design_id / "映射要求.json", proj)
    requirements = strict_json(mapping_path.read_bytes())
    mapping_sha = tools.digest_file(mapping_path)
    initial_source_key = _source_binding_key(initial_manifest_sha, mapping_sha)

    version, candidate, need = _load_design_context(
        proj,
        design_id,
        allow_minimal_offline=(llm_caller is not None),
    )

    init_mo_text = initial_contents["modelica"].decode("utf-8-sig")
    init_vars, init_eqs = extract_control_sections(init_mo_text)
    init_sysml_bytes = initial_contents["sysml"]
    sysml_skel_path = initial_sources / "SysML骨架.sysml"
    if sysml_skel_path.is_file():
        sysml_skeleton_bytes: bytes = sysml_skel_path.read_bytes()
    else:
        skel_cand = candidate if isinstance(candidate, dict) and isinstance(candidate.get("整车设计"), dict) else {}
        sysml_skeleton_bytes = build_sysml_skeleton(skel_cand, requirements["parameters"]).encode("utf-8")
    mo_skeleton = build_multibody_skeleton(requirements, model_name)

    # 2. 启动未完槽位保护（纯只读预检，绝不篡改任何历史账本）
    pending = check_pending_slots(proj)
    if pending["has_pending"]:
        raise ValueError(_format_pending_slots_error(proj, pending))

    # 在 run_initial=False 时，先只读核查第 0 轮是否已有 simulate + readback（缺少时在创建闭环目录前直接清晰报错！）
    records_pre = _read_ledger_rows_ro(proj)
    if not run_initial:
        init_sim_match = _find_latest_attempt(records_pre, "simulate", initial_source_key, initial_manifest_sha)
        if init_sim_match is None:
            cmd = cli_cmd()
            q_proj = ps_quote_arg(proj.name)
            raise ValueError(
                f"起始源码（{initial_sources.name}）尚无第 0 轮仿真记录（simulate）。"
                f'请先运行 `{cmd} parse "{q_proj}"` -> `compile` -> `simulate` -> `readback`，'
                "或加 `--run-initial` 显式允许按需执行第 0 轮工具链。"
            )
        init_sim_num, _ = init_sim_match
        _, _, _, init_rb_pre, _ = traj.load_run(
            proj,
            SimpleNamespace(sources=initial_sources, attempt=init_sim_num, readback=None),
            records_pre,
        )
        if init_rb_pre is None:
            cmd = cli_cmd()
            q_proj = ps_quote_arg(proj.name)
            raise ValueError(
                f"起始源码（{initial_sources.name}，simulate #{init_sim_num}）尚无 readback 读回记录。"
                f'请先运行 `{cmd} readback "{q_proj}"`，或加 `--run-initial` 自动补齐第 0 轮读回。'
            )

    # 3. 创建闭环运行目录与初始化控制闭环总结
    loop_root = proj / LOOP_DIR_NAME
    loop_root.mkdir(exist_ok=True)
    ts_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")[:-3] + "Z"
    short_hash = _digest(f"{ts_tag}-{initial_manifest_sha}-{uuid4().hex}".encode("utf-8"))[:8]
    run_id = f"{ts_tag}-{short_hash}"
    loop_dir = tools.inside(loop_root / f"闭环-{run_id}", proj)
    loop_dir.mkdir(parents=True, exist_ok=False)
    summary_path = loop_dir / SUMMARY_FILENAME

    selected_model = project_model(proj)
    runner = tool_runner if tool_runner is not None else _default_tool_runner
    caller = llm_caller if llm_caller is not None else _default_llm_caller

    summary: dict[str, Any] = {
        "schema_version": CONTROL_LOOP_SCHEMA,
        "run_id": run_id,
        "project": proj.name,
        "design_sha256": design_id,
        "initial_sources_dir": str(initial_sources),
        "initial_manifest_sha256": initial_manifest_sha,
        "model_name": model_name,
        "model": selected_model,
        "use_control_primitives": bool(use_control_primitives),
        "control_gate_version": CONTROL_GATE_VERSION,
        "max_rounds": max_rounds,
        "stall_patience": stall_patience,
        "min_x_progress_m": float(min_x_progress_m),
        "max_static_repairs_per_round": max_static_repairs_per_round,
        "max_compile_retries_per_round": max_compile_retries_per_round,
        "started_utc": _utc_now_iso(),
        "updated_utc": _utc_now_iso(),
        "finished_utc": None,
        "status": "RUNNING",
        "stop_reason": None,
        "interrupted_stage": None,
        "best_round": None,
        "best_sources_dir": None,
        "best_simulation_attempt": None,
        "best_manifest_sha256": None,
        "best_metrics": None,
        "no_progress_streak": 0,
        "rounds": [],
        "redesign_advice_path": None,
        "summary_path": str(summary_path),
    }

    def _persist_summary() -> None:
        summary["updated_utc"] = _utc_now_iso()
        _atomic_write_json(summary_path, summary)

    def _finalize_with_advice(
        final_status: str,
        reason: str,
        diag_for_advice: dict[str, Any] | None,
        *,
        write_advice: bool = True,
    ) -> dict[str, Any]:
        summary["status"] = final_status
        summary["stop_reason"] = reason
        summary["finished_utc"] = _utc_now_iso()
        if write_advice:
            advice_path = loop_dir / REDESIGN_ADVICE_FILENAME
            advice_md = render_physical_redesign_advice(summary, diag_for_advice, requirements)
            _atomic_write_bytes(advice_path, advice_md.encode("utf-8"))
            summary["redesign_advice_path"] = str(advice_path)
        _persist_summary()
        return summary

    _persist_summary()

    current_stage = "init"
    active_round_record: dict[str, Any] | None = None
    best_state: dict[str, Any] | None = None
    mb_probe: dict[str, Any] | None = None
    prim_probe: dict[str, Any] | None = None

    def _ensure_probes_loaded() -> tuple[dict[str, Any], dict[str, Any] | None]:
        nonlocal mb_probe, prim_probe
        if mb_probe is None:
            mb_probe, prim_probe = _resolve_probes(
                proj,
                initial_manifest,
                use_control_primitives=use_control_primitives,
                multibody_probe_info=multibody_probe_info,
                primitives_probe_info=primitives_probe_info,
            )
        return mb_probe, prim_probe

    def _promote_best(
        round_idx: int,
        sources_dir: Path,
        manifest_sha: str,
        sim_attempt: int,
        ctrl_vars: str,
        ctrl_eqs: str,
        diag: dict[str, Any] | None,
        round_rec: dict[str, Any],
    ) -> None:
        nonlocal best_state
        best_state = {
            "round": round_idx,
            "sources_dir": sources_dir,
            "manifest_sha256": manifest_sha,
            "simulation_attempt": sim_attempt,
            "control_vars": ctrl_vars,
            "control_equations": ctrl_eqs,
            "diag": diag,
            "metrics": round_rec,
        }
        round_rec["promoted_to_best"] = True
        summary["best_round"] = round_idx
        summary["best_sources_dir"] = str(sources_dir)
        summary["best_simulation_attempt"] = sim_attempt
        summary["best_manifest_sha256"] = manifest_sha
        summary["best_metrics"] = _compact_best_metrics(round_rec)

    try:
        # -------------------------------------------------------------------
        # 4. Round 0 处理（基线仿真评估 + 可信度/完成/纯固定轮硬瓶颈早停）
        # -------------------------------------------------------------------
        r0_rec = _make_empty_round_record(0, base_round=None, base_manifest_sha=None, rolled_back=False)
        r0_rec["sources_dir"] = str(initial_sources)
        r0_rec["manifest_sha256"] = initial_manifest_sha
        r0_rec["parent_manifest_sha256"] = initial_manifest.get("parent_manifest_sha256")
        active_round_record = r0_rec

        records_now = _read_ledger_rows_ro(proj)
        existing_parse = _find_passed_attempt(records_now, "parse", initial_source_key, initial_manifest_sha)
        existing_compile = _find_passed_attempt(records_now, "compile", initial_source_key, initial_manifest_sha)
        existing_sim = _find_latest_attempt(records_now, "simulate", initial_source_key, initial_manifest_sha)

        if run_initial:
            need_p = 0 if existing_parse is not None else 1
            need_c = 0 if existing_compile is not None else 1
            need_s = 0 if (existing_sim is not None and existing_sim[1].get("status") == "PASS") else 1
            if need_p or need_c or need_s:
                current_stage = "round_0_budget_check"
                ok, reason, _ = _check_budget_and_quotas(
                    proj,
                    messages=None,
                    selected_model=selected_model,
                    need_api=False,
                    need_parse=need_p,
                    need_compile=need_c,
                    need_simulate=need_s,
                )
                if not ok:
                    r0_rec["outcome"] = "BUDGET_EXHAUSTED"
                    r0_rec["comparison_vs_best"] = "failed"
                    r0_rec["failure_detail"] = reason
                    r0_rec["finished_utc"] = _utc_now_iso()
                    summary["rounds"].append(r0_rec)
                    active_round_record = None
                    return _finalize_with_advice(STATUS_BUDGET_EXHAUSTED, reason or "第 0 轮工具额度不足。", None)

            if existing_parse is None:
                current_stage = "round_0_parse"
                p_num = _next_attempt_number(_read_ledger_rows_ro(proj), "parse")
                p_res = runner("parse", proj, initial_sources, p_num, 1)
                r0_rec["parse_attempt"] = p_num
                if p_res.get("status") != "PASS":
                    r0_rec["outcome"] = "PARSE_FAIL"
                    r0_rec["comparison_vs_best"] = "failed"
                    r0_rec["failure_detail"] = str(p_res.get("reason") or "第 0 轮 parse 未通过。")
                    r0_rec["finished_utc"] = _utc_now_iso()
                    summary["rounds"].append(r0_rec)
                    active_round_record = None
                    return _finalize_with_advice(
                        STATUS_CREDIBILITY_INVALID,
                        f"第 0 轮 parse 未通过：{r0_rec['failure_detail']}",
                        None,
                    )
            else:
                r0_rec["parse_attempt"] = existing_parse[0]

            if existing_compile is None:
                current_stage = "round_0_compile"
                c_num = _next_attempt_number(_read_ledger_rows_ro(proj), "compile")
                c_res = runner("compile", proj, initial_sources, c_num, 1)
                r0_rec["compile_attempt"] = c_num
                if c_res.get("status") != "PASS":
                    c_errs = _collect_compile_errors(c_res)
                    r0_rec["outcome"] = "COMPILE_FAIL"
                    r0_rec["comparison_vs_best"] = "failed"
                    r0_rec["compile_errors"] = c_errs
                    r0_rec["failure_detail"] = " | ".join(c_errs[:3])
                    r0_rec["finished_utc"] = _utc_now_iso()
                    summary["rounds"].append(r0_rec)
                    active_round_record = None
                    return _finalize_with_advice(
                        STATUS_CREDIBILITY_INVALID,
                        f"第 0 轮 compile 未通过：{r0_rec['failure_detail']}",
                        None,
                    )
                compile_num_r0 = c_num
            else:
                compile_num_r0 = existing_compile[0]
                r0_rec["compile_attempt"] = compile_num_r0

            r0_sim_res: dict[str, Any] | None = None
            r0_sim_wall_s: float | None = None
            if existing_sim is None or existing_sim[1].get("status") != "PASS":
                current_stage = "round_0_simulate"
                s_num = _next_attempt_number(_read_ledger_rows_ro(proj), "simulate")
                t_sim0 = time.monotonic()
                s_res = runner("simulate", proj, initial_sources, s_num, compile_num_r0)
                r0_sim_wall_s = time.monotonic() - t_sim0
                r0_sim_res = s_res
                r0_rec["simulation_attempt"] = s_num
                if s_res.get("status") != "PASS":
                    dur_fail = _extract_simulation_duration_s(s_res, wall_elapsed_s=r0_sim_wall_s)
                    r0_rec["simulation_duration_s"] = round(dur_fail, 3) if dur_fail is not None else None
                    r0_rec["outcome"] = "SIMULATE_FAIL"
                    r0_rec["comparison_vs_best"] = "failed"
                    r0_rec["failure_detail"] = extract_simulate_failure_summary(s_res)
                    r0_rec["finished_utc"] = _utc_now_iso()
                    summary["rounds"].append(r0_rec)
                    active_round_record = None
                    return _finalize_with_advice(
                        STATUS_CREDIBILITY_INVALID,
                        f"第 0 轮 simulate 未通过：{r0_rec['failure_detail']}",
                        None,
                    )
                sim_num_r0 = s_num
            else:
                sim_num_r0 = existing_sim[0]
                r0_sim_res = existing_sim[1]
                r0_rec["simulation_attempt"] = sim_num_r0

            # 检查是否缺少 readback，若缺少则补齐
            records_after_sim = _read_ledger_rows_ro(proj)
            _, _, _, rb_check, _ = traj.load_run(
                proj,
                SimpleNamespace(sources=initial_sources, attempt=sim_num_r0, readback=None),
                records_after_sim,
            )
            if rb_check is None:
                current_stage = "round_0_readback"
                rb_res = runner("readback", proj, initial_sources, sim_num_r0, compile_num_r0)
                if rb_res.get("status") != "PASS":
                    r0_rec["outcome"] = "READBACK_FAIL"
                    r0_rec["comparison_vs_best"] = "failed"
                    r0_rec["failure_detail"] = str(rb_res.get("reason") or "第 0 轮 readback 未通过。")
                    r0_rec["finished_utc"] = _utc_now_iso()
                    summary["rounds"].append(r0_rec)
                    active_round_record = None
                    return _finalize_with_advice(
                        STATUS_CREDIBILITY_INVALID,
                        f"第 0 轮 readback 未通过：{r0_rec['failure_detail']}",
                        None,
                    )
        else:
            assert existing_sim is not None
            sim_num_r0 = existing_sim[0]
            r0_sim_res = existing_sim[1]
            r0_sim_wall_s = None
            r0_rec["simulation_attempt"] = sim_num_r0
            if existing_parse is not None:
                r0_rec["parse_attempt"] = existing_parse[0]
            if existing_compile is not None:
                r0_rec["compile_attempt"] = existing_compile[0]

        current_stage = "round_0_assess"
        _, r0_report, r0_diag, _, r0_traj_path, r0_sim_dur = _evaluate_simulation_run(
            proj,
            initial_sources,
            sim_num_r0,
            save_trajectory=run_initial,
        )
        if r0_sim_dur is None:
            r0_sim_dur = _extract_simulation_duration_s(r0_sim_res, wall_elapsed_s=r0_sim_wall_s)
        r0_metrics = _extract_round_metrics(r0_report, r0_diag, simulation_duration_s=r0_sim_dur)
        r0_rec.update(r0_metrics)
        r0_rec["trajectory_report_path"] = r0_traj_path
        r0_rec["finished_utc"] = _utc_now_iso()

        if not r0_metrics["credibility_passed"]:
            r0_rec["outcome"] = "CREDIBILITY_INVALID"
            r0_rec["comparison_vs_best"] = "failed"
            probs = [*r0_metrics["readback_problems"], *r0_metrics["credibility_problems"]]
            r0_rec["failure_detail"] = "；".join(probs) if probs else "第 0 轮数值可信度或轨迹读回未通过。"
            summary["rounds"].append(r0_rec)
            active_round_record = None
            return _finalize_with_advice(
                STATUS_CREDIBILITY_INVALID,
                f"第 0 轮数值可信度校验未通过：{r0_rec['failure_detail']}",
                r0_diag,
            )

        r0_rec["outcome"] = "COMPLETED" if r0_metrics["task_completed"] else "PASS"
        r0_rec["comparison_vs_best"] = "completed" if r0_metrics["task_completed"] else "baseline"
        _promote_best(0, initial_sources, initial_manifest_sha, sim_num_r0, init_vars, init_eqs, r0_diag, r0_rec)
        summary["rounds"].append(r0_rec)
        active_round_record = None
        _persist_summary()

        if r0_metrics["task_completed"]:
            return _finalize_with_advice(
                STATUS_COMPLETED,
                f"第 0 轮已满足任务完成条件（结论：{r0_metrics['task_conclusion']}）且数值可信，无需控制迭代。",
                r0_diag,
                write_advice=False,
            )

        hb0 = (r0_diag or {}).get("hard_bottleneck_assessment") or {}
        if hb0.get("early_stop_recommended") is True:
            return _finalize_with_advice(
                STATUS_HARD_BOTTLENECK,
                f"第 0 轮力学诊断检出高置信度物理/机械硬瓶颈，触发诚实早停：{hb0.get('summary', '')}",
                r0_diag,
            )

        if max_rounds == 0:
            return _finalize_with_advice(
                STATUS_MAX_ROUNDS,
                "已达到最大控制迭代轮数（max_rounds=0），保留第 0 轮最佳结果。",
                r0_diag,
            )

        # -------------------------------------------------------------------
        # 5. 第 1 .. max_rounds 轮控制闭环迭代
        # -------------------------------------------------------------------
        no_progress_streak = 0
        for r in range(1, max_rounds + 1):
            assert best_state is not None
            prev_round = summary["rounds"][-1]
            prev_alert = _build_previous_round_alert(prev_round, best_state)
            rolled_back = best_state["round"] != (r - 1)

            round_rec = _make_empty_round_record(
                r,
                base_round=best_state["round"],
                base_manifest_sha=best_state["manifest_sha256"],
                rolled_back=rolled_back,
            )
            active_round_record = round_rec

            messages = _build_working_memory_messages(
                round_index=r,
                max_rounds=max_rounds,
                design_id=design_id,
                model_name=model_name,
                need=need,
                requirements=requirements,
                use_control_primitives=use_control_primitives,
                base_state=best_state,
                rounds_history=summary["rounds"],
                previous_round_alert=prev_alert,
            )

            # 5a. 预算 + 防截断 (>= 65536) + 工具额度预检
            current_stage = f"round_{r}_budget_check"
            ok, budget_reason, max_tokens = _check_budget_and_quotas(
                proj,
                messages=messages,
                selected_model=selected_model,
                need_api=True,
                need_parse=1,
                need_compile=1,
                need_simulate=1,
            )
            if not ok or max_tokens is None:
                active_round_record = None
                return _finalize_with_advice(
                    STATUS_BUDGET_EXHAUSTED,
                    budget_reason or f"第 {r} 轮启动前预算或工具额度不足。",
                    best_state["diag"],
                )

            def _extract_reply_meta(reply: Any) -> tuple[str | None, str | None]:
                slot_name: str | None = None
                raw_obj = reply
                if isinstance(reply, tuple) and len(reply) == 2 and isinstance(reply[0], (bytes, bytearray, dict)):
                    raw_obj, slot_ref = reply
                    if isinstance(slot_ref, Path):
                        slot_name = slot_ref.name
                    elif isinstance(slot_ref, str) and slot_ref.strip():
                        slot_name = slot_ref.strip()
                raw_sha: str | None = None
                if isinstance(raw_obj, (bytes, bytearray)):
                    raw_sha = _digest(bytes(raw_obj))
                elif isinstance(raw_obj, dict):
                    try:
                        raw_sha = _digest(json_bytes(raw_obj))
                    except (TypeError, ValueError):
                        raw_sha = None
                return slot_name, raw_sha

            # 内部复用：LLM 生成 + 静态门禁 + 可选静态定向自纠
            def _propose_and_gate(
                initial_messages: list[dict[str, str]],
                initial_max_tokens: int,
                phase_tag: str,
                *,
                preserved_retry_fields: dict[str, Any] | None = None,
            ) -> tuple[bool, str, str, str | None, str | None, list[dict[str, Any]], list[str], str | None]:
                """返回 (passed, ctrl_vars, ctrl_eqs, strat_summary, raw_sha, repairs_log, gate_issues, budget_stop_reason)。"""
                nonlocal current_stage
                cur_msgs = initial_messages
                cur_max_tok = initial_max_tokens
                repairs_log: list[dict[str, Any]] = []
                last_vars = best_state["control_vars"]
                last_eqs = best_state["control_equations"]
                last_strat: str | None = None
                last_raw_sha: str | None = None
                last_issues: list[str] = []

                for s_attempt in range(max_static_repairs_per_round + 1):
                    if s_attempt > 0:
                        current_stage = f"round_{r}_{phase_tag}_static_repair_{s_attempt}_budget"
                        ok_r, r_reason, tok_r = _check_budget_and_quotas(
                            proj,
                            messages=cur_msgs,
                            selected_model=selected_model,
                            need_api=True,
                            need_parse=1,
                            need_compile=1,
                            need_simulate=1,
                        )
                        if not ok_r or tok_r is None:
                            return False, last_vars, last_eqs, last_strat, last_raw_sha, repairs_log, last_issues, r_reason
                        cur_max_tok = tok_r
                        round_rec["static_repair_count"] += 1

                    current_stage = f"round_{r}_{phase_tag}_llm_{s_attempt}"
                    call_meta = {
                        "run_id": run_id,
                        "round": r,
                        "sub_step": f"{phase_tag}_attempt_{s_attempt}",
                        "model": selected_model,
                        "record_id": version.get("输入记录"),
                        "first_sha": version.get("请求SHA256"),
                        "base_manifest_sha256": best_state["manifest_sha256"],
                    }
                    reply_obj = caller(proj, cur_msgs, cur_max_tok, call_meta)

                    try:
                        c_vars, c_eqs, c_strat, c_raw_sha, c_slot = _parse_llm_control_output(reply_obj)
                    except ValueError as exc:
                        fail_slot, fail_raw_sha = _extract_reply_meta(reply_obj)
                        if fail_slot:
                            round_rec["request_slots"].append(fail_slot)
                        if fail_raw_sha:
                            last_raw_sha = fail_raw_sha
                        last_issues = [
                            "上一条回复正文为空或非合法 JSON，请直接输出完整合法 JSON 对象"
                            f"（须包含字符串字段 \"control_vars\" 与 \"control_equations\"；具体解析原因：{exc}）。"
                        ]
                        repairs_log.append({
                            "phase": phase_tag,
                            "sub_attempt": s_attempt,
                            "slot": fail_slot,
                            "raw_sha256": fail_raw_sha,
                            "issues": list(last_issues),
                        })
                        if s_attempt < max_static_repairs_per_round:
                            retry_ctx: dict[str, Any] = {
                                "retry_kind": "static_gate_repair",
                                "attempt": s_attempt + 1,
                                "本次待修错误": last_issues,
                                "格式纠错要求": "上一条回复正文为空或非合法 JSON，请直接输出完整合法 JSON 对象（严禁仅输出思考过程而留空正文，禁止 Markdown 代码围栏）。",
                                "上次失败control_vars": last_vars,
                                "上次失败control_equations": last_eqs,
                            }
                            if preserved_retry_fields:
                                retry_ctx.update(preserved_retry_fields)
                            cur_msgs = _build_working_memory_messages(
                                round_index=r,
                                max_rounds=max_rounds,
                                design_id=design_id,
                                model_name=model_name,
                                need=need,
                                requirements=requirements,
                                use_control_primitives=use_control_primitives,
                                base_state=best_state,
                                rounds_history=summary["rounds"],
                                previous_round_alert=prev_alert,
                                retry_context=retry_ctx,
                            )
                            continue
                        return False, last_vars, last_eqs, last_strat, last_raw_sha, repairs_log, last_issues, None

                    if c_slot:
                        round_rec["request_slots"].append(c_slot)
                    last_vars, last_eqs, last_strat, last_raw_sha = c_vars, c_eqs, c_strat, c_raw_sha

                    current_stage = f"round_{r}_{phase_tag}_static_gate_{s_attempt}"
                    gate_ok, gate_issues = _check_candidate_static_gate(
                        mo_skeleton=mo_skeleton,
                        requirements=requirements,
                        model_name=model_name,
                        control_vars=c_vars,
                        control_equations=c_eqs,
                        use_control_primitives=use_control_primitives,
                    )
                    if gate_ok:
                        return True, c_vars, c_eqs, c_strat, c_raw_sha, repairs_log, [], None

                    last_issues = gate_issues
                    repairs_log.append({
                        "phase": phase_tag,
                        "sub_attempt": s_attempt,
                        "slot": c_slot,
                        "raw_sha256": c_raw_sha,
                        "issues": list(gate_issues),
                    })
                    if s_attempt < max_static_repairs_per_round:
                        gate_retry_ctx: dict[str, Any] = {
                            "retry_kind": "static_gate_repair",
                            "attempt": s_attempt + 1,
                            "本次待修错误": gate_issues,
                            "上次失败control_vars": c_vars,
                            "上次失败control_equations": c_eqs,
                        }
                        if preserved_retry_fields:
                            gate_retry_ctx.update(preserved_retry_fields)
                        cur_msgs = _build_working_memory_messages(
                            round_index=r,
                            max_rounds=max_rounds,
                            design_id=design_id,
                            model_name=model_name,
                            need=need,
                            requirements=requirements,
                            use_control_primitives=use_control_primitives,
                            base_state=best_state,
                            rounds_history=summary["rounds"],
                            previous_round_alert=prev_alert,
                            retry_context=gate_retry_ctx,
                        )

                return False, last_vars, last_eqs, last_strat, last_raw_sha, repairs_log, last_issues, None

            # 5b. 首次提案与静态门禁
            gate_ok, cand_vars, cand_eqs, cand_strat, cand_raw_sha, gate_repairs, gate_issues, gate_budget_stop = (
                _propose_and_gate(messages, max_tokens, "primary")
            )

            round_rec["strategy_diff"] = summarize_control_strategy_diff(
                best_state["control_vars"],
                best_state["control_equations"],
                cand_vars,
                cand_eqs,
                model_summary=cand_strat,
            )

            if not gate_ok:
                round_rec["outcome"] = "STATIC_GATE_FAIL"
                round_rec["comparison_vs_best"] = "failed"
                round_rec["static_gate_issues"] = list(gate_issues)
                round_rec["failure_detail"] = "；".join(gate_issues[:4]) if gate_issues else "静态门禁未通过。"
                round_rec["finished_utc"] = _utc_now_iso()
                # 存档失败草稿至闭环目录供事后复查，不污染双源码/
                _atomic_write_json(
                    loop_dir / f"round-{r:02d}-static-fail.json",
                    {
                        "round": r,
                        "base_manifest_sha256": best_state["manifest_sha256"],
                        "issues": gate_issues,
                        "control_vars": cand_vars,
                        "control_equations": cand_eqs,
                    },
                )
                no_progress_streak += 1
                summary["no_progress_streak"] = no_progress_streak
                summary["rounds"].append(round_rec)
                active_round_record = None
                _persist_summary()
                if gate_budget_stop:
                    return _finalize_with_advice(STATUS_BUDGET_EXHAUSTED, gate_budget_stop, best_state["diag"])
                if no_progress_streak >= stall_patience:
                    return _finalize_with_advice(
                        STATUS_NO_PROGRESS,
                        f"连续 {no_progress_streak} 轮无实质进展（达到耐心上限 stall_patience={stall_patience}），触发诚实早停并保留最佳轮次 Round {best_state['round']}。",
                        best_state["diag"],
                    )
                continue

            # 5c. 落盘独立新装配 + 本地真实工具链（含可选编译重试）
            probe_mb, probe_prim = _ensure_probes_loaded()

            def _save_candidate_bundle(
                c_vars: str,
                c_eqs: str,
                c_raw_sha: str | None,
                c_repairs: list[dict[str, Any]],
            ) -> tuple[Path, dict[str, Any], dict[str, Any], str, str]:
                req_slot = round_rec["request_slots"][-1] if round_rec["request_slots"] else CONTROL_LOOP_ACTION
                b_dir, b_manifest, b_report = save_multibody_bundle(
                    proj,
                    design_id,
                    requirements,
                    model_name=model_name,
                    sysml_source=init_sysml_bytes,
                    control_vars=c_vars,
                    control_equations=c_eqs,
                    probe=probe_mb,
                    candidate=candidate,
                    request_action=req_slot,
                    raw_sha256=c_raw_sha,
                    auto_repairs=c_repairs,
                    parent_manifest_sha256=best_state["manifest_sha256"],
                    extra_manifest=None,
                    sysml_skeleton=sysml_skeleton_bytes,
                    check_sysml_syntax=True,
                    primitives_probe=probe_prim if use_control_primitives else None,
                    gate_version=CONTROL_GATE_VERSION,
                )
                b_manifest_sha = tools.digest_file(b_dir / "manifest.json")
                b_source_key = _source_binding_key(b_manifest_sha, mapping_sha)
                return b_dir, b_manifest, b_report, b_manifest_sha, b_source_key

            compile_passed = False
            parse_failed_flag = False
            bundle_dir: Path | None = None
            bundle_manifest_sha: str | None = None
            bundle_source_key: str | None = None
            compile_attempt_num: int | None = None
            final_vars, final_eqs = cand_vars, cand_eqs
            final_raw_sha = cand_raw_sha
            final_repairs = list(gate_repairs)

            for c_retry in range(max_compile_retries_per_round + 1):
                current_stage = f"round_{r}_save_bundle_{c_retry}"
                bundle_dir, _, saved_report, bundle_manifest_sha, bundle_source_key = _save_candidate_bundle(
                    final_vars, final_eqs, final_raw_sha, final_repairs
                )
                round_rec["sources_dir"] = str(bundle_dir)
                round_rec["manifest_sha256"] = bundle_manifest_sha

                if saved_report["status"] != "PASS":
                    all_issues = [
                        issue
                        for lang in saved_report.get("languages", {}).values()
                        for issue in (lang.get("issues") or [])
                    ]
                    round_rec["outcome"] = "STATIC_GATE_FAIL"
                    round_rec["comparison_vs_best"] = "failed"
                    round_rec["static_gate_issues"] = all_issues
                    round_rec["failure_detail"] = "；".join(all_issues[:4]) or "落盘装配核查未通过。"
                    parse_failed_flag = True
                    break

                _persist_summary()

                # Parse
                current_stage = f"round_{r}_parse_{c_retry}"
                recs = _read_ledger_rows_ro(proj)
                reused_p = _find_passed_attempt(recs, "parse", bundle_source_key, bundle_manifest_sha)
                if reused_p is not None:
                    p_num, p_res = reused_p
                else:
                    p_num = _next_attempt_number(recs, "parse")
                    p_res = runner("parse", proj, bundle_dir, p_num, 1)
                round_rec["parse_attempt"] = p_num
                if p_res.get("status") != "PASS":
                    round_rec["outcome"] = "PARSE_FAIL"
                    round_rec["comparison_vs_best"] = "failed"
                    round_rec["failure_detail"] = str(p_res.get("reason") or "parse 未通过。")
                    parse_failed_flag = True
                    break

                # Compile
                current_stage = f"round_{r}_compile_{c_retry}"
                recs = _read_ledger_rows_ro(proj)
                reused_c = _find_passed_attempt(recs, "compile", bundle_source_key, bundle_manifest_sha)
                if reused_c is not None:
                    c_num, c_res = reused_c
                else:
                    c_num = _next_attempt_number(recs, "compile")
                    c_res = runner("compile", proj, bundle_dir, c_num, 1)
                round_rec["compile_attempt"] = c_num
                if c_res.get("status") == "PASS":
                    compile_passed = True
                    compile_attempt_num = c_num
                    break

                # Compile failed
                c_errs = _collect_compile_errors(c_res)
                round_rec["compile_errors"] = c_errs
                round_rec["compile_retries"].append({
                    "retry_index": c_retry,
                    "sources_dir": str(bundle_dir),
                    "manifest_sha256": bundle_manifest_sha,
                    "compile_attempt": c_num,
                    "errors": c_errs[:12],
                })
                round_rec["failure_detail"] = " | ".join(c_errs[:3])

                if c_retry >= max_compile_retries_per_round:
                    break

                # 尝试带 OMC 编译报错自动修订再编一次（须再次通过 API + 工具 + >=65536 预检）
                retry_msgs = _build_working_memory_messages(
                    round_index=r,
                    max_rounds=max_rounds,
                    design_id=design_id,
                    model_name=model_name,
                    need=need,
                    requirements=requirements,
                    use_control_primitives=use_control_primitives,
                    base_state=best_state,
                    rounds_history=summary["rounds"],
                    previous_round_alert=prev_alert,
                    retry_context={
                        "retry_kind": "omc_compile_retry",
                        "attempt": c_retry + 1,
                        "本次待修OMC编译报错": c_errs[:20],
                        "上次编译失败control_vars": final_vars,
                        "上次编译失败control_equations": final_eqs,
                    },
                )
                current_stage = f"round_{r}_compile_retry_{c_retry + 1}_budget"
                ok_cr, cr_reason, tok_cr = _check_budget_and_quotas(
                    proj,
                    messages=retry_msgs,
                    selected_model=selected_model,
                    need_api=True,
                    need_parse=1,
                    need_compile=1,
                    need_simulate=1,
                )
                if not ok_cr or tok_cr is None:
                    round_rec["compile_retries"][-1]["retry_skipped_reason"] = cr_reason
                    break

                round_rec["compile_retry_count"] += 1
                cr_ok, cr_vars, cr_eqs, cr_strat, cr_raw_sha, cr_repairs, cr_issues, _ = _propose_and_gate(
                    retry_msgs,
                    tok_cr,
                    f"compile_retry_{c_retry + 1}",
                    preserved_retry_fields={"原OMC编译报错": c_errs[:20]},
                )
                if not cr_ok:
                    round_rec["static_gate_issues"] = list(cr_issues)
                    round_rec["compile_retries"][-1]["retry_static_gate_issues"] = list(cr_issues)
                    break

                final_vars, final_eqs = cr_vars, cr_eqs
                final_raw_sha = cr_raw_sha
                final_repairs = [*final_repairs, *cr_repairs]
                round_rec["strategy_diff"] = summarize_control_strategy_diff(
                    best_state["control_vars"],
                    best_state["control_equations"],
                    final_vars,
                    final_eqs,
                    model_summary=cr_strat or cand_strat,
                )

            if parse_failed_flag or not compile_passed:
                if not parse_failed_flag:
                    round_rec["outcome"] = "COMPILE_FAIL"
                    round_rec["comparison_vs_best"] = "failed"
                round_rec["finished_utc"] = _utc_now_iso()
                no_progress_streak += 1
                summary["no_progress_streak"] = no_progress_streak
                summary["rounds"].append(round_rec)
                active_round_record = None
                _persist_summary()
                if no_progress_streak >= stall_patience:
                    return _finalize_with_advice(
                        STATUS_NO_PROGRESS,
                        f"连续 {no_progress_streak} 轮无实质进展（达到耐心上限 stall_patience={stall_patience}），触发诚实早停并保留最佳轮次 Round {best_state['round']}。",
                        best_state["diag"],
                    )
                continue

            assert bundle_dir is not None and bundle_manifest_sha is not None
            assert bundle_source_key is not None and compile_attempt_num is not None

            # Simulate
            current_stage = f"round_{r}_simulate"
            recs = _read_ledger_rows_ro(proj)
            reused_s = _find_passed_attempt(recs, "simulate", bundle_source_key, bundle_manifest_sha)
            sim_wall_s: float | None = None
            if reused_s is not None:
                s_num, s_res = reused_s
            else:
                s_num = _next_attempt_number(recs, "simulate")
                t_sim_r = time.monotonic()
                s_res = runner("simulate", proj, bundle_dir, s_num, compile_attempt_num)
                sim_wall_s = time.monotonic() - t_sim_r
            round_rec["simulation_attempt"] = s_num
            if s_res.get("status") != "PASS":
                dur_fail_r = _extract_simulation_duration_s(s_res, wall_elapsed_s=sim_wall_s)
                round_rec["simulation_duration_s"] = round(dur_fail_r, 3) if dur_fail_r is not None else None
                round_rec["outcome"] = "SIMULATE_FAIL"
                round_rec["comparison_vs_best"] = "failed"
                round_rec["failure_detail"] = extract_simulate_failure_summary(s_res)
                round_rec["finished_utc"] = _utc_now_iso()
                no_progress_streak += 1
                summary["no_progress_streak"] = no_progress_streak
                summary["rounds"].append(round_rec)
                active_round_record = None
                _persist_summary()
                if no_progress_streak >= stall_patience:
                    return _finalize_with_advice(
                        STATUS_NO_PROGRESS,
                        f"连续 {no_progress_streak} 轮无实质进展（达到耐心上限 stall_patience={stall_patience}），触发诚实早停并保留最佳轮次 Round {best_state['round']}。",
                        best_state["diag"],
                    )
                continue

            # Readback
            current_stage = f"round_{r}_readback"
            recs_after_s = _read_ledger_rows_ro(proj)
            _, _, _, existing_rb, _ = traj.load_run(
                proj,
                SimpleNamespace(sources=bundle_dir, attempt=s_num, readback=None),
                recs_after_s,
            )
            if existing_rb is None or existing_rb.get("status") != "PASS":
                rb_res = runner("readback", proj, bundle_dir, s_num, compile_attempt_num)
                if rb_res.get("status") != "PASS":
                    dur_rb_r = _extract_simulation_duration_s(s_res, wall_elapsed_s=sim_wall_s)
                    round_rec["simulation_duration_s"] = round(dur_rb_r, 3) if dur_rb_r is not None else None
                    round_rec["outcome"] = "READBACK_FAIL"
                    round_rec["comparison_vs_best"] = "failed"
                    round_rec["failure_detail"] = str(rb_res.get("reason") or "readback 未通过。")
                    round_rec["finished_utc"] = _utc_now_iso()
                    summary["rounds"].append(round_rec)
                    active_round_record = None
                    return _finalize_with_advice(
                        STATUS_CREDIBILITY_INVALID,
                        f"第 {r} 轮仿真 CSV 读回未通过（{round_rec['failure_detail']}），已早停并保留历史最佳 Round {best_state['round']}。",
                        best_state["diag"],
                    )

            # Judge + Diagnose
            current_stage = f"round_{r}_assess"
            _, r_report, r_diag, _, r_traj_path, r_sim_dur = _evaluate_simulation_run(
                proj,
                bundle_dir,
                s_num,
                save_trajectory=True,
            )
            if r_sim_dur is None:
                r_sim_dur = _extract_simulation_duration_s(s_res, wall_elapsed_s=sim_wall_s)
            r_metrics = _extract_round_metrics(r_report, r_diag, simulation_duration_s=r_sim_dur)
            round_rec.update(r_metrics)
            round_rec["trajectory_report_path"] = r_traj_path
            round_rec["finished_utc"] = _utc_now_iso()

            # 5d. 数值可信度校验：一旦不通过立即早停 STOPPED_CREDIBILITY_INVALID 且绝不覆盖 best_round！
            if not r_metrics["credibility_passed"]:
                round_rec["outcome"] = "CREDIBILITY_INVALID"
                round_rec["comparison_vs_best"] = "failed"
                probs = [*r_metrics["readback_problems"], *r_metrics["credibility_problems"]]
                round_rec["failure_detail"] = "；".join(probs) if probs else "本轮仿真数值可信度未通过。"
                summary["rounds"].append(round_rec)
                active_round_record = None
                return _finalize_with_advice(
                    STATUS_CREDIBILITY_INVALID,
                    f"第 {r} 轮数值可信度未通过（{round_rec['failure_detail']}），已诚实早停并完整保留历史最佳 Round {best_state['round']}。",
                    best_state["diag"],
                )

            # 5e. 进度比较与 best_round 更新
            is_better, substantive, cmp_label, cmp_reason = _compare_against_best(
                r_metrics, best_state["metrics"], min_x_progress_m
            )
            round_rec["outcome"] = "COMPLETED" if r_metrics["task_completed"] else "PASS"
            round_rec["comparison_vs_best"] = cmp_label
            round_rec["substantive_progress"] = substantive
            round_rec["failure_detail"] = None if is_better else cmp_reason

            if is_better:
                _promote_best(
                    r, bundle_dir, bundle_manifest_sha, s_num, final_vars, final_eqs, r_diag, round_rec
                )

            if r_metrics["task_completed"]:
                no_progress_streak = 0
                summary["no_progress_streak"] = 0
                summary["rounds"].append(round_rec)
                active_round_record = None
                return _finalize_with_advice(
                    STATUS_COMPLETED,
                    f"第 {r} 轮控制闭环收敛完成（结论：{r_metrics['task_conclusion']}）且数值可信。",
                    r_diag,
                    write_advice=False,
                )

            if substantive:
                no_progress_streak = 0
            else:
                no_progress_streak += 1
            summary["no_progress_streak"] = no_progress_streak
            summary["rounds"].append(round_rec)
            active_round_record = None
            _persist_summary()

            if no_progress_streak >= stall_patience:
                return _finalize_with_advice(
                    STATUS_NO_PROGRESS,
                    f"连续 {no_progress_streak} 轮无实质进展（达到耐心上限 stall_patience={stall_patience}），"
                    f"已诚实早停并保留历史最佳 Round {best_state['round']}。",
                    best_state["diag"],
                )

        # 6. 跑满 max_rounds 仍未完成
        assert best_state is not None
        return _finalize_with_advice(
            STATUS_MAX_ROUNDS,
            f"已完成全部 {max_rounds} 轮控制迭代但仍未达任务完成条件，保留历史最佳 Round {best_state['round']}。",
            best_state["diag"],
        )

    except KeyboardInterrupt:
        summary["status"] = STATUS_INTERRUPTED
        summary["interrupted_stage"] = current_stage
        summary["stop_reason"] = (
            f"用户中断控制闭环（Ctrl+C，中断阶段：{current_stage}）。"
            "已完整保存当前已完成轮次与历史最佳轮次，未改动任何工具账本或执行记录。"
        )
        summary["finished_utc"] = _utc_now_iso()
        if active_round_record is not None and active_round_record not in summary["rounds"]:
            active_round_record["outcome"] = "INTERRUPTED"
            active_round_record["comparison_vs_best"] = "interrupted"
            active_round_record["interrupted_stage"] = current_stage
            active_round_record["failure_detail"] = f"在阶段 {current_stage} 被用户中断。"
            active_round_record["finished_utc"] = _utc_now_iso()
            summary["rounds"].append(active_round_record)
        _persist_summary()
        return summary


# ---------------------------------------------------------------------------
# Public CLI Entry 7: run_improve_control_cli
# ---------------------------------------------------------------------------
def run_improve_control_cli(args, project: Path) -> int:
    """`v13 improve-control` CLI 入口：运行闭环、输出人类可读结论与下一步命令并返回准确退出码。"""
    summary = run_control_loop(
        project,
        sources=getattr(args, "sources", None),
        max_rounds=getattr(args, "max_rounds", DEFAULT_MAX_ROUNDS),
        use_control_primitives=not getattr(args, "no_primitives", False),
        run_initial=bool(getattr(args, "run_initial", False)),
        stall_patience=getattr(args, "stall_patience", DEFAULT_STALL_PATIENCE),
        min_x_progress_m=getattr(args, "min_x_progress_m", DEFAULT_MIN_X_PROGRESS_M),
    )

    status = summary.get("status")
    proj_name = summary.get("project") or Path(project).name
    cmd = cli_cmd()
    q_proj = ps_quote_arg(proj_name)

    print(f"=== V13.2 自主控制闭环结束：{proj_name} ===")
    print(f"闭环编号：{summary.get('run_id')}")
    print(f"最终状态：{status}")
    if summary.get("stop_reason"):
        print(f"结论说明：{summary['stop_reason']}")

    best_round = summary.get("best_round")
    best_metrics = summary.get("best_metrics") or {}
    if best_round is not None:
        a_p = best_metrics.get("ascent_passed_steps")
        a_t = best_metrics.get("ascent_total_steps")
        d_p = best_metrics.get("descent_passed_steps")
        d_t = best_metrics.get("descent_total_steps")
        step_str = f"上楼 {a_p}/{a_t}，下楼 {d_p}/{d_t}" if a_p is not None and a_t is not None else "—"
        print(
            f"最佳轮次：Round {best_round}（结论={best_metrics.get('task_conclusion') or '—'} | "
            f"{step_str} | Δx={_fmt_opt_float(best_metrics.get('net_x_m'), 3, ' m')} | "
            f"末态仰角={_fmt_opt_float(best_metrics.get('end_pitch_deg'), 2, '°')} | "
            f"辅助轮倒推={_fmt_opt_float(best_metrics.get('aux_backward_push_N'), 1, ' N')}）"
        )
        print(
            f"最佳源码：{summary.get('best_sources_dir')}（simulate #{summary.get('best_simulation_attempt')}）"
        )
    else:
        print("最佳轮次：无（尚无通过仿真且数值可信的轮次）")

    rounds = summary.get("rounds") or []
    if rounds:
        print("\n[各轮控制策略变化与指标演进]")
        for item in rounds:
            r_idx = item.get("round")
            tag = " ★最佳" if best_round is not None and r_idx == best_round else ""
            a_p, a_t = item.get("ascent_passed_steps"), item.get("ascent_total_steps")
            d_p, d_t = item.get("descent_passed_steps"), item.get("descent_total_steps")
            step_str = f"上{a_p}/{a_t} 下{d_p}/{d_t}" if a_p is not None and a_t is not None else "—"
            print(
                f"  · Round {r_idx}{tag} [{item.get('outcome')}] "
                f"结论={item.get('task_conclusion') or '—'} | {step_str} | "
                f"Δx={_fmt_opt_float(item.get('net_x_m'), 3, 'm')}"
            )
            sdiff = item.get("strategy_diff")
            if isinstance(sdiff, dict):
                for line in (sdiff.get("human_summary") or [])[:4]:
                    print(f"      - {line}")
            if item.get("failure_detail") and not item.get("promoted_to_best"):
                print(f"      ! 说明：{_truncate_expr(str(item['failure_detail']), 140)}")

    print(f"\n闭环总结：{summary.get('summary_path')}")
    if summary.get("redesign_advice_path"):
        print(f"改型建议：{summary['redesign_advice_path']}")

    if best_round is not None:
        print(f'下一步（复开最佳证据链）：{cmd} reopen "{q_proj}" --best')
        print(f'下一步（查看最佳力学诊断）：{cmd} diagnose "{q_proj}" --best')
    else:
        print(f'下一步（查看项目状态）：{cmd} status "{q_proj}"')

    if status == STATUS_COMPLETED:
        return 0
    if status == STATUS_INTERRUPTED:
        return 130
    if status == STATUS_CREDIBILITY_INVALID:
        return 1
    if status in {
        STATUS_HARD_BOTTLENECK,
        STATUS_NO_PROGRESS,
        STATUS_MAX_ROUNDS,
        STATUS_BUDGET_EXHAUSTED,
    }:
        return 0
    return 1
