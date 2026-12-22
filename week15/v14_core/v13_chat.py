"""V13.4 终端对话模式（`v13 chat`）：状态机驱动的编号菜单 + 6 个固定中文术语交互入口。

设计原则：
1. 付费联网调用必须显式触发，直接按回车仅在推荐第 1 项为「纯免费操作」时执行；
2. 严守 V13 既有契约与账本语义，所有业务动作均复用 v13 CLI / 只读辅助函数；
3. 严格区分只读查询与写操作，会话日志仅落盘于 results/chat-logs/，绝不写入 projects/。
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
from typing import Callable
import unicodedata

if __package__:
    from .design_request import io_path, locate_saved
    from .model_settings import MODEL, MODEL_VERSION
    from .v13_project_cli import (
        HEX_FULL,
        _api_budget_exhaustion_reasons,
        _detect_parse_fail_language,
        _followup_number,
        _lookup_reply_registration,
        _print_brief_review,
        _unresolved_api_slots,
        resolve_preview_id,
        resolve_record_dir,
        resolve_sources_dir,
    )
else:
    from design_request import io_path, locate_saved
    from model_settings import MODEL, MODEL_VERSION
    from v13_project_cli import (
        HEX_FULL,
        _api_budget_exhaustion_reasons,
        _detect_parse_fail_language,
        _followup_number,
        _lookup_reply_registration,
        _print_brief_review,
        _unresolved_api_slots,
        resolve_preview_id,
        resolve_record_dir,
        resolve_sources_dir,
    )


DEFAULT_MODEL = MODEL
DEFAULT_MODEL_VERSION = MODEL_VERSION
DEFAULT_FEE = "0.30"
DEFAULT_REQUESTS = 8
DEFAULT_REPAIRS = 3

PRESET_FORMS: dict[str, tuple[Path, Path]] = {
    "留空表": (
        Path("outputs") / "导师演示_Asym2留空V2" / "Asym2_留空发挥_V2.xlsx",
        Path("outputs") / "导师演示_Asym2留空V2" / "Asym2_留空发挥_任务需求.txt",
    ),
    "保底表": (
        Path("outputs") / "导师演示_Asym2留空V2" / "Asym2_精准对标_V2（保底备用）.xlsx",
        Path("outputs") / "导师演示_Asym2留空V2" / "Asym2_精准对标_任务需求.txt",
    ),
}

PIPELINE_STEPS: tuple[tuple[str, str, Callable[[str], list[str]]], ...] = (
    ("generate", "双源码生成 (generate)", lambda n: ["generate", n]),
    ("check-sources", "双源码静态核查 (check-sources)", lambda n: ["check-sources", n]),
    ("parse", "SysML 解析与参数核对 (parse)", lambda n: ["parse", n]),
    ("compile", "OpenModelica 编译 (compile)", lambda n: ["compile", n]),
    ("simulate", "物理仿真运行 (simulate)", lambda n: ["simulate", n]),
    ("readback", "轨迹 CSV 读回核验 (readback)", lambda n: ["readback", n]),
    ("judge", "独立任务判读 (judge)", lambda n: ["judge", n, "--brief"]),
)

FOLLOWUP_TOPICS = frozenset({"可信度", "全程", "上楼", "下楼", "轮组", "高度差", "活动机构"})
QUERY_SUBCOMMANDS = frozenset({"状态", "费用", "审阅", "诊断", "证据", "复开"}) | FOLLOWUP_TOPICS
JUDGE_FAILURE_CONCLUSIONS = frozenset({"未完成（发生翻车）", "观察期内未完成", "证据不足"})

_CANCEL_WORDS = frozenset({"q", "quit", "exit", "n", "no", "取消", "放弃", "否"})
_ACCEPT_WORDS = frozenset({"", "y", "yes", "是", "确认", "采用", "批准"})
_EXIT_WORDS = frozenset({"退出", "q", "quit", "exit"})
_HELP_WORDS = frozenset({"帮助", "help", "?", "？"})
_TEST_ACTOR_ALIASES = frozenset({"测试", "测试用户"})
_INTERRUPTED_RC = 130
_MAX_PICKER_DEFAULT = 15


def _v13_module():
    if __package__:
        from . import v14_project_base as base_mod
    else:
        import v14_project_base as base_mod
    return base_mod


def _projects_root() -> Path:
    return _v13_module().PROJECTS


def _app_root() -> Path:
    return _v13_module().ROOT


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    try:
        return sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return sqlite3.connect(db_path, timeout=5)


def _fmt_usd(val: Decimal | None) -> str:
    if val is None:
        return "$0.00"
    if Decimal(0) < val < Decimal("0.01"):
        return f"${val:.4f}"
    return f"${val:.2f}"


def _pad_cjk(text: str, width: int = 14) -> str:
    """按东亚显示宽度右补空格，确保中英文混排菜单列对齐。"""
    display_len = sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)
    return text + (" " * max(2, width - display_len))


def _split_args(text: str) -> list[str]:
    """保留 Windows 反斜杠路径的参数拆分，并剥离成对外层引号。"""
    stripped = text.strip()
    if not stripped:
        return []
    try:
        raw_tokens = shlex.split(stripped, posix=False)
    except ValueError:
        raw_tokens = stripped.split()
    tokens: list[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            tok = tok[1:-1]
        tokens.append(tok)
    return tokens


def _strip_outer_quotes(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1].strip()
    return s


def _parse_positive_fee(raw: str) -> str:
    try:
        val = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise ValueError(f"预算金额无效：{raw!r}（请输入正数，例如 0.30 或 0.50）") from exc
    if not val.is_finite() or val <= 0:
        raise ValueError(f"预算金额须为正数：{raw!r}")
    return f"{val:.2f}" if val == val.quantize(Decimal("0.01")) else str(val.normalize())


def _extract_ps_flag_value(cmd_text: str, flag: str = "--feedback") -> str | None:
    """从 PowerShell 命令串中还原 --feedback "..." 的原文（反转义反引号序列）。"""
    if not isinstance(cmd_text, str):
        return None
    idx = cmd_text.find(flag)
    if idx == -1:
        return None
    rest = cmd_text[idx + len(flag):].lstrip()
    if not rest.startswith('"'):
        return None
    out: list[str] = []
    i = 1
    n = len(rest)
    while i < n:
        ch = rest[i]
        if ch == "`" and i + 1 < n:
            out.append(rest[i + 1])
            i += 2
            continue
        if ch == '"':
            return "".join(out).strip() or None
        out.append(ch)
        i += 1
    return "".join(out).strip() or None


def extract_diagnose_feedback(payload: dict | None) -> str:
    """从 `diagnose --json` 的结果（兼容 V13Planar 与 V13MultiBody）提取建议的 --feedback 文案。"""
    if not isinstance(payload, dict):
        return ""

    # 1. V13Planar 诊断结构
    diag_block = payload.get("diagnosis")
    if isinstance(diag_block, dict):
        rec_cmd = diag_block.get("recommended_command")
        extracted = _extract_ps_flag_value(rec_cmd, "--feedback") if isinstance(rec_cmd, str) else None
        if extracted:
            return extracted
        parts: list[str] = []
        summary = diag_block.get("summary")
        if isinstance(summary, str) and summary.strip():
            parts.append(summary.strip())
        recs = diag_block.get("recommendations")
        if isinstance(recs, list):
            clean_recs = [str(r).strip() for r in recs if isinstance(r, str) and r.strip()]
            if clean_recs:
                parts.append("修订建议：" + " ".join(clean_recs[:2]))
        if parts:
            return " ".join(parts)

    # 2. V13MultiBody 力学诊断结构
    hb = payload.get("hard_bottleneck_assessment") or payload.get("bottleneck_assessment")
    if isinstance(hb, dict):
        parts = []
        conclusion = payload.get("task_conclusion") or "任务未完成"
        cls_name = hb.get("classification") or "UNKNOWN"
        hb_summary = str(hb.get("summary") or "").strip()
        if hb_summary:
            parts.append(f"V13MultiBody 仿真诊断（结论={conclusion}，瓶颈={cls_name}）：{hb_summary}")
        else:
            parts.append(f"V13MultiBody 仿真诊断（结论={conclusion}，瓶颈={cls_name}）。")

        qsc = payload.get("quasi_static_climbing_check")
        if isinstance(qsc, dict):
            hint = qsc.get("load_transfer_hint")
            if isinstance(hint, str) and hint.strip():
                parts.append(f"几何/载荷建议：{hint.strip()}")
            by_wheel = qsc.get("by_wheel")
            if isinstance(by_wheel, dict) and any(
                isinstance(w, dict) and w.get("wall_blocked") for w in by_wheel.values()
            ):
                parts.append("存在主轮半径小于等于台阶高度的几何硬阻挡，请增大主轮半径或增加活动越阶机构。")

        cb = payload.get("chatter_bounce_check")
        if isinstance(cb, dict) and (cb.get("chatter_bounce_detected") or cb.get("detected")):
            tuning = cb.get("tuning_hint")
            if isinstance(tuning, str) and tuning.strip():
                parts.append(f"接触/弹跳调参提示：{tuning.strip()}")

        ctrl_ops = hb.get("control_opportunities") or hb.get("recommended_primitives")
        if isinstance(ctrl_ops, list) and ctrl_ops:
            prim_names = [
                str(item.get("primitive") if isinstance(item, dict) else item).strip()
                for item in ctrl_ops
                if (isinstance(item, dict) and item.get("primitive")) or (isinstance(item, str) and item.strip())
            ]
            if prim_names:
                parts.append(f"可考虑控制改进方向：{'、'.join(prim_names[:3])}。")

        return " ".join(parts).strip()

    return ""


@dataclass
class ProjectState:
    project: Path
    name: str
    stage: str
    stage_label: str
    authorized: bool = False
    model: str | None = None
    spent_usd: Decimal | None = None
    fee_cap_usd: Decimal | None = None
    requests_used: int = 0
    requests_cap: int | None = None
    repairs_used: int = 0
    repairs_cap: int | None = None
    budget_exhausted_reasons: list[str] = field(default_factory=list)
    pending_api_slots: list[dict] = field(default_factory=list)
    has_record: bool = False
    has_preview: bool = False
    record_id: str | None = None
    request_id: str | None = None
    latest_rb: dict | None = None
    design_id: str | None = None
    confirmed: bool = False
    newer_rb_pending: bool = False
    sources_dir: Path | None = None
    manifest_sha: str | None = None
    is_component_assembly: bool = False
    is_multibody_assembly: bool = False
    assembly_failed: bool = False
    source_fail_lang: str | None = None
    parse_status: str | None = None
    compile_status: str | None = None
    simulate_status: str | None = None
    readback_status: str | None = None
    judge_status: str | None = None
    judge_conclusion: str | None = None
    downstream_failure: dict | None = None
    resume_step: str | None = None
    resume_is_paid: bool = False
    detail_hint: str = ""

    def fee_badge(self) -> str:
        if not self.authorized:
            return "未授权预算"
        return f"已花 {_fmt_usd(self.spent_usd)}/{_fmt_usd(self.fee_cap_usd)}"

    def status_bar(self) -> str:
        return f"[{self.name} · {self.stage_label} · {self.fee_badge()}]"


@dataclass(frozen=True)
class MenuItem:
    key: str
    label: str
    desc: str
    paid: bool
    action: str
    keyword: str
    arg: str = ""


def _read_current_design_id_ro(project: Path) -> str | None:
    review_dir = project / "设计审阅"
    for db_name in ("版本状态.sqlite3", "项目状态.sqlite3"):
        db = review_dir / db_name
        if not db.is_file():
            continue
        conn = None
        try:
            conn = _connect_ro(db)
            row = conn.execute("SELECT digest FROM current_version WHERE singleton = 1").fetchone()
            if row and isinstance(row[0], str) and HEX_FULL.fullmatch(row[0]):
                return row[0]
        except (sqlite3.Error, OSError):
            continue
        finally:
            if conn is not None:
                conn.close()
    return None


def _resolve_sources_for_design_ro(project: Path, design_id: str) -> tuple[Path | None, dict | None, str | None]:
    """只读查找属于当前已确认 design_id 的最新双源码目录。"""
    try:
        latest = resolve_sources_dir(project, None)
    except ValueError:
        return None, None, None
    try:
        raw = (latest / "manifest.json").read_bytes()
        manifest = json.loads(raw)
        if isinstance(manifest, dict) and manifest.get("design_sha256") == design_id:
            return latest, manifest, sha256(raw).hexdigest()
    except (OSError, ValueError):
        pass

    # 若 resolve_sources_dir 返回的目录属于旧版设计，回退按 design_sha256 过滤
    root = project / "双源码"
    if not root.is_dir():
        return None, None, None
    matched: list[tuple[int, str, Path, dict, str]] = []
    for bundle in root.iterdir():
        mfile = bundle / "manifest.json"
        if not bundle.is_dir() or not mfile.is_file():
            continue
        try:
            raw = mfile.read_bytes()
            manifest = json.loads(raw)
        except (OSError, ValueError):
            continue
        if isinstance(manifest, dict) and manifest.get("design_sha256") == design_id:
            matched.append((bundle.stat().st_mtime_ns, bundle.name, bundle, manifest, sha256(raw).hexdigest()))
    if not matched:
        return None, None, None
    matched.sort(key=lambda item: (item[0], item[1]))
    _, _, bundle, manifest, m_sha = matched[-1]
    return bundle, manifest, m_sha


def _infer_assembly_fail_lang(check_data: dict) -> str:
    langs = check_data.get("languages")
    if (
        isinstance(langs, dict)
        and isinstance(langs.get("modelica"), dict)
        and langs["modelica"].get("status") == "PASS"
        and isinstance(langs.get("sysml"), dict)
        and langs["sysml"].get("status") not in (None, "PASS")
    ):
        return "sysml"
    return "modelica"


def inspect_project_state(
    project: Path,
    *,
    fast: bool = False,
    session_source_failures: dict[tuple[str, str], str | None] | None = None,
) -> ProjectState:
    """严格只读探测项目当前所处阶段、费用用量与下一步续跑点（绝不写入项目目录）。"""
    state = ProjectState(project=project, name=project.name, stage="NO_AUTH_NO_RECORD", stage_label="新建待授权")

    # 1. 预算与费用（只读）
    shared: dict | None = None
    spent: dict | None = None
    shared_path = project / "执行授权" / "共享预算.json"
    if shared_path.is_file():
        try:
            loaded = json.loads(shared_path.read_bytes())
            if isinstance(loaded, dict):
                shared = loaded
        except (OSError, ValueError):
            shared = None
    if shared is not None:
        state.authorized = True
        state.model = shared.get("模型")
        state.requests_cap = shared.get("请求次数") if type(shared.get("请求次数")) is int else None
        rep_caps = [v for v in (shared.get("纠错轮数"), shared.get("纠错请求次数")) if type(v) is int]
        state.repairs_cap = min(rep_caps) if rep_caps else None
        try:
            fee_val = Decimal(str(shared.get("费用USD", "0")))
            if fee_val.is_finite():
                state.fee_cap_usd = fee_val
        except InvalidOperation:
            state.fee_cap_usd = None
        try:
            if __package__:
                from .design_followup import usage
            else:
                from design_followup import usage
            spent = usage(project)
            state.requests_used = int(spent.get("请求", 0))
            state.repairs_used = int(spent.get("纠错请求次数", 0))
            usd = spent.get("估算费用USD上界", Decimal(0))
            state.spent_usd = usd if isinstance(usd, Decimal) else Decimal(str(usd))
        except Exception:
            state.spent_usd = Decimal(0)

    try:
        state.pending_api_slots = _unresolved_api_slots(project)
    except Exception:
        state.pending_api_slots = []

    # 2. 读表与预览
    record: Path | None = None
    preview: Path | None = None
    req_sha: str | None = None
    try:
        record = resolve_record_dir(project, None)
        state.has_record = True
        state.record_id = record.name
    except ValueError:
        record = None

    if record is not None:
        try:
            preview, req_sha = resolve_preview_id(record, None)
            state.has_preview = True
            state.request_id = req_sha
        except ValueError:
            preview = None

    # 3. 设计读回记录
    latest_rb: dict | None = None
    if preview is not None and record is not None and req_sha is not None:
        chk_entries = []
        for folder in preview.glob("核查-*"):
            rb_file = io_path(folder / "读回结果.json")
            if not folder.is_dir() or not rb_file.is_file():
                continue
            try:
                rb_bytes = rb_file.read_bytes()
                rb_obj = json.loads(rb_bytes)
            except (OSError, ValueError):
                continue
            if not isinstance(rb_obj, dict):
                continue
            rb_reg = (
                _lookup_reply_registration(project, record.name, req_sha, rb_obj.get("原始回复SHA256"))
                if rb_obj.get("来源") == "DeepSeek 实际调用"
                else None
            )
            rb_fnum = _followup_number(rb_reg)
            chk_entries.append(((rb_fnum, folder.stat().st_mtime, folder.name), folder, rb_bytes, rb_obj, rb_reg, rb_fnum))
        if chk_entries:
            chk_entries.sort(key=lambda item: item[0])
            _, latest_chk, rb_bytes, rb_obj, rb_reg, rb_fnum = chk_entries[-1]
            rb_issues = rb_obj.get("缺项", [])
            if not isinstance(rb_issues, list):
                rb_issues = []
            latest_rb = {
                "record_id": record.name,
                "req_sha": req_sha,
                "rb_sha": sha256(rb_bytes).hexdigest(),
                "state": rb_obj.get("状态"),
                "issues": rb_issues,
                "reg": rb_reg,
                "fnum": rb_fnum,
                "mtime": latest_chk.stat().st_mtime,
            }
            state.latest_rb = latest_rb

    # 4. 已发布/已确认设计版本（只读）
    design_id = _read_current_design_id_ro(project)
    state.design_id = design_id
    if design_id is not None:
        state.confirmed = locate_saved(project / "设计审阅", "确认", design_id).is_dir()
        if latest_rb is not None:
            plan_dir = locate_saved(project / "设计审阅", "方案", design_id)
            ver_file = io_path(plan_dir / "设计版本.json")
            design_ver = None
            if ver_file.is_file():
                try:
                    loaded_ver = json.loads(ver_file.read_bytes())
                    if isinstance(loaded_ver, dict):
                        design_ver = loaded_ver
                except (OSError, ValueError):
                    design_ver = None
            if (
                isinstance(design_ver, dict)
                and design_ver.get("输入记录") == latest_rb["record_id"]
                and design_ver.get("请求SHA256") == latest_rb["req_sha"]
                and latest_rb["rb_sha"] != design_ver.get("读回结果SHA256")
            ):
                design_reg = design_ver.get("回复登记")
                design_fnum = _followup_number(design_reg)
                if latest_rb["fnum"] > design_fnum:
                    state.newer_rb_pending = True
                elif latest_rb["reg"] is None or design_reg is None:
                    design_rb_sha = design_ver.get("读回结果SHA256")
                    design_chk = (
                        locate_saved(preview, "核查", design_rb_sha)
                        if preview is not None and isinstance(design_rb_sha, str) and design_rb_sha
                        else None
                    )
                    ref_mtime = (
                        design_chk.stat().st_mtime
                        if design_chk is not None and design_chk.is_dir()
                        else plan_dir.stat().st_mtime
                    )
                    if latest_rb["mtime"] > ref_mtime:
                        state.newer_rb_pending = True

    # 5. 根据前置阶段先做分流：尚未形成当前确认版时直接定态
    if design_id is None or state.newer_rb_pending:
        if latest_rb is not None:
            rb_state = latest_rb.get("state")
            if rb_state == "可供审阅":
                state.stage = "READY_TO_REVIEW"
                state.stage_label = "新版待审阅" if state.newer_rb_pending else "待生成审阅"
            elif rb_state == "回复读取失败":
                state.stage = "DESIGN_PARSE_FAIL"
                state.stage_label = "回复读取失败"
            else:
                state.stage = "DESIGN_CLARIFY"
                state.stage_label = f"设计待澄清({len(latest_rb['issues'])}项)"
        elif state.has_preview:
            state.stage = "READY_TO_DESIGN"
            state.stage_label = "待在线设计"
        elif state.has_record:
            state.stage = "NO_PREVIEW"
            state.stage_label = "已读表待预览"
        elif state.authorized:
            state.stage = "AUTH_NO_RECORD"
            state.stage_label = "已授权待读表"
        else:
            state.stage = "NO_AUTH_NO_RECORD"
            state.stage_label = "新建待授权"
        _populate_budget_reasons(state, project, shared, spent)
        return state

    if not state.confirmed:
        state.stage = "AWAITING_CONFIRM"
        state.stage_label = "待人工确认"
        _populate_budget_reasons(state, project, shared, spent)
        return state

    # 6. 当前版本已确认：检查绑定到当前 design_id 的双源码与工具账本（严格只读）
    sources_dir, manifest, manifest_sha = _resolve_sources_for_design_ro(project, design_id)
    state.sources_dir = sources_dir
    state.manifest_sha = manifest_sha

    if not fast:
        try:
            if __package__:
                from .design_review import find_design_verification_failure
            else:
                from design_review import find_design_verification_failure
            state.downstream_failure = find_design_verification_failure(project, design_id)
        except Exception:
            state.downstream_failure = None

    if sources_dir is None or manifest is None or manifest_sha is None:
        state.stage = "CONFIRMED_PENDING_GENERATE"
        state.stage_label = "已确认待生成"
        state.resume_step = "generate"
        state.resume_is_paid = True
        _populate_budget_reasons(state, project, shared, spent)
        return state

    comp_meta = manifest.get("component_manifest")
    state.is_component_assembly = "component_manifest" in manifest
    state.is_multibody_assembly = isinstance(comp_meta, dict) and comp_meta.get("library_kind") == "v13_multibody"

    check_path = sources_dir / "装配核查.json"
    if check_path.is_file():
        try:
            check_data = json.loads(check_path.read_bytes())
        except (OSError, ValueError):
            check_data = None
        if isinstance(check_data, dict) and check_data.get("status") != "PASS":
            state.assembly_failed = True
            state.source_fail_lang = _infer_assembly_fail_lang(check_data)
            state.stage = "SOURCE_FAILED"
            state.stage_label = "源码核查失败"
            _populate_budget_reasons(state, project, shared, spent)
            return state

    # 会话内刚失败的 check-sources（独立生成不一定写装配核查.json）
    if session_source_failures and (project.name, manifest_sha) in session_source_failures:
        state.source_fail_lang = session_source_failures[(project.name, manifest_sha)]
        state.stage = "SOURCE_FAILED"
        state.stage_label = "源码核查失败"
        _populate_budget_reasons(state, project, shared, spent)
        return state

    # 只读读取工具账本
    active_records: dict[str, list[tuple[int, str, dict | None]]] = {
        "parse": [],
        "compile": [],
        "simulate": [],
    }
    db = project / "执行记录" / "工具账本.sqlite"
    if db.is_file():
        conn = None
        try:
            conn = _connect_ro(db)
            rows = conn.execute("SELECT operation, number, result FROM attempts ORDER BY operation, number").fetchall()
        except (sqlite3.Error, OSError):
            rows = []
        finally:
            if conn is not None:
                conn.close()
        for op, num, raw in rows:
            if op not in active_records:
                continue
            parsed_res = None
            if raw:
                try:
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict):
                        parsed_res = loaded
                except ValueError:
                    parsed_res = None
            st = parsed_res.get("status") if isinstance(parsed_res, dict) else "RUNNING/UNKNOWN"
            if isinstance(parsed_res, dict) and parsed_res.get("manifest_sha256") == manifest_sha:
                active_records[op].append((num, str(st), parsed_res))

    parse_passes = [rec for rec in active_records["parse"] if rec[1] == "PASS"]
    comp_passes = [rec for rec in active_records["compile"] if rec[1] == "PASS"]
    sim_passes = [rec for rec in active_records["simulate"] if rec[1] == "PASS"]

    if parse_passes:
        state.parse_status = "PASS"
    elif active_records["parse"] and active_records["parse"][-1][1] == "FAIL":
        state.parse_status = "FAIL"
        state.source_fail_lang = _detect_parse_fail_language(active_records["parse"][-1][2])
        state.stage = "SOURCE_FAILED"
        state.stage_label = "解析失败"
        _populate_budget_reasons(state, project, shared, spent)
        return state
    else:
        state.stage = "SOURCES_READY"
        state.stage_label = "已生成待编仿"
        state.resume_step = "check-sources"
        state.resume_is_paid = False
        _populate_budget_reasons(state, project, shared, spent)
        return state

    if comp_passes:
        state.compile_status = "PASS"
    elif active_records["compile"] and active_records["compile"][-1][1] == "FAIL":
        state.compile_status = "FAIL"
        state.source_fail_lang = "modelica"
        state.stage = "SOURCE_FAILED"
        state.stage_label = "编译失败"
        _populate_budget_reasons(state, project, shared, spent)
        return state
    else:
        state.stage = "IN_PIPELINE"
        state.stage_label = "已解析待编译"
        state.resume_step = "compile"
        state.resume_is_paid = False
        _populate_budget_reasons(state, project, shared, spent)
        return state

    if sim_passes:
        state.simulate_status = "PASS"
        latest_sim_res = sim_passes[-1][2]
        latest_sim_dir = (
            Path(latest_sim_res["evidence_dir"])
            if isinstance(latest_sim_res, dict) and latest_sim_res.get("evidence_dir")
            else None
        )
        has_rb_pass = False
        has_rb_fail = False
        judge_status: str | None = None
        judge_conclusion: str | None = None
        if latest_sim_dir is not None and latest_sim_dir.is_dir():
            for rb_file in sorted(latest_sim_dir.glob("readback-*.json"), key=lambda p: (p.stat().st_mtime, p.name)):
                try:
                    rb_data = json.loads(rb_file.read_bytes())
                    rb_st = rb_data.get("status")
                    if rb_st == "PASS":
                        has_rb_pass = True
                        break
                    if rb_st and rb_st != "PASS":
                        has_rb_fail = True
                except (OSError, ValueError):
                    pass
            for tr_file in sorted(latest_sim_dir.glob("trajectory-*.json"), key=lambda p: (p.stat().st_mtime, p.name)):
                try:
                    tr_data = json.loads(tr_file.read_bytes())
                    tr_st = tr_data.get("analysis_status")
                    if tr_st:
                        judge_status = str(tr_st)
                        task_obj = tr_data.get("task")
                        conc = task_obj.get("conclusion") if isinstance(task_obj, dict) else None
                        judge_conclusion = conc.strip() if isinstance(conc, str) and conc.strip() else None
                        if tr_st == "PASS":
                            break
                except (OSError, ValueError):
                    pass
        if has_rb_pass:
            state.readback_status = "PASS"
        elif has_rb_fail:
            state.readback_status = "FAIL"
            state.source_fail_lang = "modelica"
            state.stage = "READBACK_FAILED"
            state.stage_label = "读回失败"
            _populate_budget_reasons(state, project, shared, spent)
            return state
        else:
            state.stage = "IN_PIPELINE"
            state.stage_label = "已仿真待读回"
            state.resume_step = "readback"
            state.resume_is_paid = False
            _populate_budget_reasons(state, project, shared, spent)
            return state

        state.judge_status = judge_status
        state.judge_conclusion = judge_conclusion
        if judge_status is None:
            state.stage = "IN_PIPELINE"
            state.stage_label = "已读回待判读"
            state.resume_step = "judge"
            state.resume_is_paid = False
        elif judge_status in {"FAIL", "EVIDENCE_INSUFFICIENT"} or judge_conclusion in JUDGE_FAILURE_CONCLUSIONS:
            state.stage = "JUDGE_FAILED"
            state.stage_label = f"判读未通过·{judge_conclusion}" if judge_conclusion else f"判读未通过({judge_status})"
        else:
            state.stage = "JUDGED_PASS"
            state.stage_label = f"判读完成·{judge_conclusion}" if judge_conclusion else "判读完成"
    elif active_records["simulate"] and active_records["simulate"][-1][1] == "FAIL":
        state.simulate_status = "FAIL"
        state.stage = "SIM_FAILED"
        state.stage_label = "仿真失败"
    else:
        state.stage = "IN_PIPELINE"
        state.stage_label = "已编译待仿真"
        state.resume_step = "simulate"
        state.resume_is_paid = False

    _populate_budget_reasons(state, project, shared, spent)
    return state


def _populate_budget_reasons(state: ProjectState, project: Path, shared: dict | None, spent: dict | None) -> None:
    if shared is None or spent is None:
        return
    needs_repair = state.stage in {
        "DESIGN_PARSE_FAIL", "DESIGN_CLARIFY", "SOURCE_FAILED", "READBACK_FAILED", "SIM_FAILED", "JUDGE_FAILED"
    }
    is_source_repair = state.stage in {"SOURCE_FAILED", "READBACK_FAILED"}
    try:
        state.budget_exhausted_reasons = _api_budget_exhaustion_reasons(
            project, shared, spent, needs_repair=needs_repair, is_source_repair=is_source_repair
        )
    except Exception:
        state.budget_exhausted_reasons = []


def build_menu(state: ProjectState | None) -> list[MenuItem]:
    """根据当前项目状态生成简洁上下文编号菜单（最多 3–5 项），显式标注免费或联网。"""
    if state is None:
        return [
            MenuItem("1", "切换", "从已有项目列表中选择项目（免费）", False, "switch", "切换"),
            MenuItem("2", "新建", "新建爬楼小车项目（留空表/保底表/空白表/任意 xlsx）", False, "new", "新建"),
            MenuItem("3", "帮助", "查看 6 个核心术语与用法速查（免费）", False, "help", "帮助"),
        ]

    st = state.stage
    if st in {"NO_AUTH_NO_RECORD", "AUTH_NO_RECORD", "NO_PREVIEW", "READY_TO_DESIGN"}:
        if st == "READY_TO_DESIGN" and state.authorized:
            design_desc = "在线生成整车设计方案并自动审阅（联网，约 2–3 分钟）"
        else:
            design_desc = "自动补齐授权/读表预览并在线设计（含联网调用，约 2–3 分钟）"
        return [
            MenuItem("1", "设计", design_desc, True, "design", "设计"),
            MenuItem("2", "查 状态", "查看详细状态与读表信息（免费）", False, "query", "查 状态", "状态"),
            MenuItem("3", "查 费用", "查看当前项目预算与余额（免费）", False, "query", "查 费用", "费用"),
            MenuItem("4", "切换", "切换或新建其他项目（免费）", False, "switch", "切换"),
        ]

    if st == "DESIGN_PARSE_FAIL":
        return [
            MenuItem("1", "修正", "按严格合法JSON重新输出并自动审阅（联网，约 2–3 分钟）", True, "fix", "修正"),
            MenuItem("2", "查 状态", "查看详细失败原因与费用（免费）", False, "query", "查 状态", "状态"),
            MenuItem("3", "查 费用", "查看当前项目预算与余额（免费）", False, "query", "查 费用", "费用"),
        ]

    if st == "DESIGN_CLARIFY":
        return [
            MenuItem("1", "修正", "按缺项修正设计草案并自动审阅（联网，约 2–3 分钟）", True, "fix", "修正"),
            MenuItem("2", "查 审阅", "查看待澄清设计摘要与缺项（免费）", False, "query", "查 审阅", "审阅"),
            MenuItem("3", "查 状态", "查看详细状态与费用（免费）", False, "query", "查 状态", "状态"),
            MenuItem("4", "查 费用", "查看当前项目预算与余额（免费）", False, "query", "查 费用", "费用"),
        ]

    if st == "READY_TO_REVIEW":
        return [
            MenuItem("1", "审阅", "生成精简审阅摘要与 Excel（免费，直接回车可执行）", False, "review_publish", "审阅"),
            MenuItem("2", "查 状态", "查看详细状态与费用（免费）", False, "query", "查 状态", "状态"),
            MenuItem("3", "查 费用", "查看当前项目预算与余额（免费）", False, "query", "查 费用", "费用"),
        ]

    if st == "AWAITING_CONFIRM":
        return [
            MenuItem(
                "1",
                "确认 <姓名>",
                "人工签批并连跑生成→解析→编译→仿真→判读（含 1 次联网生成，约 2–3 分钟）",
                True,
                "confirm",
                "确认",
            ),
            MenuItem("2", "修正 <意见>", "在线改参并刷新审阅（联网，约 2–3 分钟）", True, "fix", "修正"),
            MenuItem("3", "查 审阅", "重新查看精简审阅摘要（免费）", False, "query", "查 审阅", "审阅"),
            MenuItem("4", "查 状态", "查看详细状态与费用（免费）", False, "query", "查 状态", "状态"),
        ]

    if st == "CONFIRMED_PENDING_GENERATE":
        return [
            MenuItem(
                "1",
                "续跑",
                "从 generate 续跑双源码生成与本地编仿判读（含 1 次联网生成，约 2–3 分钟）",
                True,
                "resume",
                "续跑",
            ),
            MenuItem("2", "查 审阅", "查看已确认设计精简摘要（免费）", False, "query", "查 审阅", "审阅"),
            MenuItem("3", "查 状态", "查看详细状态与费用（免费）", False, "query", "查 状态", "状态"),
        ]

    if st in {"SOURCES_READY", "IN_PIPELINE"}:
        step = state.resume_step or "parse"
        return [
            MenuItem("1", "续跑", f"从 {step} 续跑本地工具链至判读完成（免费，直接回车可执行）", False, "resume", "续跑"),
            MenuItem("2", "查 状态", "查看详细状态与费用（免费）", False, "query", "查 状态", "状态"),
            MenuItem("3", "查 审阅", "查看已确认设计精简摘要（免费）", False, "query", "查 审阅", "审阅"),
        ]

    if st in {"SOURCE_FAILED", "READBACK_FAILED"}:
        lang = state.source_fail_lang or "modelica"
        return [
            MenuItem("1", "修正", f"调用 correct-source 修正 {lang} 源码并续跑编仿（联网，约 1–2 分钟）", True, "fix", "修正"),
            MenuItem("2", "查 状态", "查看报错摘要与费用（免费）", False, "query", "查 状态", "状态"),
            MenuItem("3", "查 费用", "查看当前项目预算与余额（免费）", False, "query", "查 费用", "费用"),
        ]

    if st in {"SIM_FAILED", "JUDGE_FAILED"}:
        items = [
            MenuItem("1", "修正", "按只读诊断建议派生新版设计并自动审阅（联网，约 2–3 分钟）", True, "fix", "修正"),
            MenuItem("2", "查 诊断", "查看定量力学诊断简报（免费）", False, "query", "查 诊断", "诊断"),
        ]
        if st == "JUDGE_FAILED":
            items.append(MenuItem("3", "查 证据", "只读复开已有轨迹与证据链（免费）", False, "query", "查 证据", "证据"))
            items.append(MenuItem("4", "查 状态", "查看详细状态与费用（免费）", False, "query", "查 状态", "状态"))
        else:
            items.append(MenuItem("3", "查 状态", "查看详细状态与费用（免费）", False, "query", "查 状态", "状态"))
            items.append(MenuItem("4", "查 费用", "查看当前项目预算与余额（免费）", False, "query", "查 费用", "费用"))
        return items

    # JUDGED_PASS
    return [
        MenuItem("1", "查 证据", "只读复开与证据链验真（免费，直接回车可执行）", False, "query", "查 证据", "证据"),
        MenuItem("2", "查 可信度", "查看数值守恒与几何可信度（免费）", False, "query", "查 可信度", "可信度"),
        MenuItem("3", "查 全程", "查看上下楼全程轨迹摘要（免费）", False, "query", "查 全程", "全程"),
        MenuItem("4", "查 诊断", "查看定量力学诊断简报（免费）", False, "query", "查 诊断", "诊断"),
        MenuItem("5", "新建", "新建下一个项目", False, "new", "新建"),
    ]


class ChatLogger:
    """独立会话日志：仅写入 results/chat-logs/chat-<UTC>.log，绝不触碰 projects/。"""

    def __init__(self, *, enabled: bool = True, log_dir: Path | None = None) -> None:
        self.enabled = enabled
        self.path: Path | None = None
        if not enabled:
            return
        target_dir = log_dir if log_dir is not None else (_app_root() / "results" / "chat-logs")
        projects_resolved = _projects_root().resolve()
        if target_dir.resolve() == projects_resolved or target_dir.resolve().is_relative_to(projects_resolved):
            raise ValueError("聊天日志目录不得位于 projects/ 目录内。")
        target_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        candidate = target_dir / f"chat-{stamp}.log"
        if candidate.exists():
            candidate = target_dir / f"chat-{stamp}-{now.microsecond:06d}.log"
        self.path = candidate
        self.write("SESSION_START", f"pid={os.getpid()}")

    def write(self, kind: str, detail: str) -> None:
        if not self.enabled or self.path is None:
            return
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        clean = str(detail).replace("\r", " ").replace("\n", "\\n")
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(f"[{ts}] {kind}: {clean}\n")
        except OSError:
            pass


def list_projects_sorted() -> list[tuple[Path, ProjectState]]:
    root = _projects_root()
    if not root.is_dir():
        return []
    dirs = [p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")]
    dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return [(p, inspect_project_state(p, fast=True)) for p in dirs]


def _find_sibling_need_file(xlsx_path: Path) -> Path | None:
    stem = xlsx_path.stem
    candidates: list[Path] = [xlsx_path.with_name(f"{stem}_任务需求.txt")]
    stripped = re.sub(r"（[^）]*）$", "", stem).strip()
    stripped = re.sub(r"[_-][Vv]\d+$", "", stripped).strip()
    if stripped and stripped != stem:
        candidates.append(xlsx_path.with_name(f"{stripped}_任务需求.txt"))
    candidates.append(xlsx_path.parent / "任务需求.txt")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


class ChatSession:
    def __init__(
        self,
        project_name: str | None = None,
        *,
        actor: str | None = None,
        enable_log: bool = True,
        log_dir: Path | None = None,
        input_fn: Callable[[str], str] | None = None,
        dispatch_fn: Callable[[list[str]], int] | None = None,
    ) -> None:
        self.actor: str | None = actor.strip() if isinstance(actor, str) and actor.strip() else None
        self.current_project: Path | None = None
        self._input = input_fn if input_fn is not None else input
        self._dispatch_override = dispatch_fn
        self._logger = ChatLogger(enabled=enable_log, log_dir=log_dir)
        self._session_source_failures: dict[tuple[str, str], str | None] = {}
        self._initial_project_name = project_name.strip() if isinstance(project_name, str) and project_name.strip() else None
        self._should_exit = False

    def _prompt(self, text: str) -> str | None:
        """读取一行用户输入；Ctrl+C 返回 None（取消当前子操作），EOF 标记退出并返回 None。"""
        try:
            return self._input(text)
        except KeyboardInterrupt:
            print("\n已取消当前操作，返回对话主循环。")
            self._logger.write("INTERRUPTED", f"prompt={text}")
            return None
        except EOFError:
            self._should_exit = True
            return None

    def _dispatch(self, argv: list[str]) -> int:
        """调用底层 v13.main(argv)，安全隔离 KeyboardInterrupt 与 SystemExit。"""
        self._logger.write("DISPATCH_START", " ".join(argv))
        try:
            if self._dispatch_override is not None:
                rc = self._dispatch_override(list(argv))
            else:
                rc = _v13_module().main(list(argv))
        except KeyboardInterrupt:
            print("\n[已中断] 当前操作已被 Ctrl+C 中断，已返回对话主循环（项目已有文件保持安全）。")
            self._logger.write("DISPATCH_INTERRUPTED", f"argv={argv!r} rc={_INTERRUPTED_RC}")
            return _INTERRUPTED_RC
        except SystemExit as exc:
            code = exc.code
            rc = code if isinstance(code, int) else (0 if code is None else 1)
        rc_int = int(rc) if isinstance(rc, int) else 0
        self._logger.write("DISPATCH_END", f"argv={argv!r} rc={rc_int}")
        return rc_int

    def _dispatch_capture(self, argv: list[str]) -> tuple[int, str, str]:
        """捕获标准输出与标准错误执行只读 v13 子命令（如 diagnose --json）。"""
        out_buf = StringIO()
        err_buf = StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = self._dispatch(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _state(self, *, fast: bool = False) -> ProjectState | None:
        if self.current_project is None or not self.current_project.is_dir():
            return None
        return inspect_project_state(
            self.current_project,
            fast=fast,
            session_source_failures=self._session_source_failures,
        )

    def _print_help(self) -> None:
        print(
            "\n=== V13 终端对话模式速查 ===\n"
            "交互方式：直接输入菜单编号（如 1 / 2 / 3）或使用下方 6 个固定中文术语：\n"
            "  1) 新建 [项目名] [留空表|保底表|空白表|xlsx路径] [预算 0.50]\n"
            "       新建项目；留空表/保底表/已填表自动串跑 建项→授权→读表→预览\n"
            "  2) 切换 [项目名或编号]（别名：列表）\n"
            "       列出已有项目并按编号切换，或输入 N 新建\n"
            "  3) 设计\n"
            "       补齐免费前置步后发起在线设计（联网），可供审阅时自动刷新精简审阅\n"
            "  4) 修正 [意见]\n"
            "       智能分流：设计缺项/审阅改参→correct-design；解析/编译报错→correct-source；\n"
            "       仿真/判读未通过→自动只读 diagnose 提取建议并派生新版设计\n"
            "  5) 确认 [姓名] / 续跑\n"
            "       人工签批（输入「测试」标为测试用户）并连跑 7 步至判读；中断后可「续跑」断点继续\n"
            "  6) 查 [状态|费用|审阅|诊断|证据|可信度|全程|上楼 级号|下楼 级号|轮组|高度差|活动机构]\n"
            "       全部 0 费用只读，绝不改动项目文件或工具账本\n"
            "安全规则：\n"
            "  · 直接回车仅在推荐 [1] 为免费项时执行，绝不会自动触发联网扣费。\n"
            "  · 高级透传：以 ! 开头可执行任意底层命令（如 !doctor、!status \"项目名\"）。\n"
            "  · Ctrl+C 仅中断当前步骤并返回对话；输入「退出」或 q 结束会话。"
        )

    def _select_project_interactive(self, *, at_startup: bool = False) -> None:
        items = list_projects_sorted()
        if not items:
            print("\n当前 projects/ 目录下暂无已有项目。")
            ans = self._prompt("输入 N 立即新建项目，或留空进入主菜单：")
            if ans is None:
                return
            low = ans.strip().lower()
            if low in {"n", "新建"}:
                self._handle_new("")
            elif ans.strip().startswith("新建"):
                self._handle_new(ans.strip()[2:].strip())
            elif at_startup and low in _EXIT_WORDS:
                self._should_exit = True
            return

        show_all = len(items) <= _MAX_PICKER_DEFAULT
        while True:
            shown = items if show_all else items[:_MAX_PICKER_DEFAULT]
            print("\n已有项目（按最近修改排序）：")
            for idx, (proj_path, st) in enumerate(shown, 1):
                mark = " *" if self.current_project is not None and proj_path == self.current_project else ""
                print(f"  [{idx}] {proj_path.name}{mark}  （{st.stage_label} · {st.fee_badge()}）")
            if not show_all:
                print(f"  （当前显示最近 {len(shown)} 个，共 {len(items)} 个；输入「全部」展开全部）")
            print("  [N] 新建项目")

            raw = self._prompt("请选择项目编号或名称（输入 N 新建，留空返回）：")
            if raw is None:
                return
            choice = raw.strip()
            if not choice:
                return
            low = choice.lower()
            if at_startup and low in _EXIT_WORDS:
                self._should_exit = True
                return
            if not at_startup and low in _CANCEL_WORDS:
                return
            if choice == "全部" and not show_all:
                show_all = True
                continue
            if low in {"n", "新建"}:
                self._handle_new("")
                return
            if choice.startswith("新建 ") or choice.startswith("新建\t"):
                self._handle_new(choice[2:].strip())
                return
            if choice.startswith("切换 ") or choice.startswith("切换\t"):
                choice = choice[2:].strip()
                if not choice:
                    continue
            if choice.isdigit():
                num = int(choice)
                if 1 <= num <= len(items):
                    self.current_project = items[num - 1][0]
                    print(f"已切换到项目：{self.current_project.name}")
                    return
                print(f"编号超出范围（请输入 1..{len(items)}）。")
                continue
            # 按项目名匹配
            try:
                target = _v13_module().project_path(choice)
            except ValueError as exc:
                print(f"输入无效：{exc}")
                continue
            if target.is_dir():
                self.current_project = target
                print(f"已切换到项目：{self.current_project.name}")
                return
            print(f"未找到项目「{choice}」，请重新输入编号或名称（留空返回）。")

    def _handle_switch(self, rest: str) -> None:
        arg = _strip_outer_quotes(rest)
        if not arg:
            self._select_project_interactive(at_startup=False)
            return
        if arg.isdigit():
            items = list_projects_sorted()
            num = int(arg)
            if 1 <= num <= len(items):
                self.current_project = items[num - 1][0]
                print(f"已切换到项目：{self.current_project.name}")
                return
            print(f"编号 {num} 超出范围（当前共 {len(items)} 个项目）。")
            return
        try:
            target = _v13_module().project_path(arg)
        except ValueError as exc:
            print(f"错误：{exc}")
            return
        if not target.is_dir():
            print(f"未找到项目：{arg}（输入「切换」可查看已有项目列表）。")
            return
        self.current_project = target
        print(f"已切换到项目：{self.current_project.name}")

    def _handle_new(self, rest: str) -> None:
        tokens = _split_args(rest)
        fee_str = DEFAULT_FEE
        explicit_fee = False
        positional: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in {"预算", "--fee"}:
                if i + 1 >= len(tokens):
                    print("错误：「预算」后缺少金额数值（例如：预算 0.50）。")
                    return
                try:
                    fee_str = _parse_positive_fee(tokens[i + 1])
                except ValueError as exc:
                    print(f"错误：{exc}")
                    return
                explicit_fee = True
                i += 2
                continue
            if tok.startswith("预算=") or tok.startswith("预算：") or tok.startswith("预算:"):
                raw_fee = tok[3:]
                try:
                    fee_str = _parse_positive_fee(raw_fee)
                except ValueError as exc:
                    print(f"错误：{exc}")
                    return
                explicit_fee = True
                i += 1
                continue
            positional.append(tok)
            i += 1

        # 1. 项目名
        name = positional[0] if positional else ""
        if not name:
            ans = self._prompt("请输入新项目名（留空取消）：")
            if ans is None:
                return
            name = _strip_outer_quotes(ans)
            if not name or name.lower() in _CANCEL_WORDS:
                print("已取消新建项目。")
                return
        try:
            target = _v13_module().project_path(name)
        except ValueError as exc:
            print(f"错误：{exc}")
            return
        if target.exists():
            print(f"项目「{name}」已存在；如需操作它请使用「切换 {name}」。")
            return

        # 2. 规格表来源
        form_spec = positional[1] if len(positional) >= 2 else ""
        if not form_spec:
            print(
                "请选择规格表来源：\n"
                "  [1] 留空表（Asym2_留空发挥_V2，含任务需求）\n"
                "  [2] 保底表（Asym2_精准对标_V2，含任务需求）\n"
                "  [3] 空白表（正式 V2 34 格空白模板）"
            )
            ans = self._prompt("请输入编号 [1/2/3] 或任意 .xlsx 文件路径（留空取消）：")
            if ans is None:
                return
            picked = _strip_outer_quotes(ans)
            if not picked or picked.lower() in _CANCEL_WORDS:
                print("已取消新建项目。")
                return
            form_spec = {"1": "留空表", "2": "保底表", "3": "空白表"}.get(picked, picked)

        # 3. 执行建项
        if form_spec == "空白表":
            rc = self._dispatch(["new", name])
            if rc != 0:
                return
            self.current_project = target
            if explicit_fee:
                self._dispatch([
                    "authorize", name,
                    "--model", DEFAULT_MODEL,
                    "--fee", fee_str,
                    "--requests", str(DEFAULT_REQUESTS),
                    "--repairs", str(DEFAULT_REPAIRS),
                    "--yes",
                ])
            print(
                f"\n已创建空白项目「{name}」（正式 V2 模板）。\n"
                f"请先填写并保存：{target / '规格填写.xlsx'}\n"
                "填完后输入「查 状态」核对，或直接输入「设计」开始读表预览与在线设计。"
            )
            return

        xlsx_path: Path | None = None
        need_path: Path | None = None
        if form_spec in PRESET_FORMS:
            rel_xlsx, rel_need = PRESET_FORMS[form_spec]
            xlsx_path = _app_root() / rel_xlsx
            need_path = _app_root() / rel_need
            if not xlsx_path.is_file():
                print(f"错误：未找到内置快捷表文件：{xlsx_path}")
                return
            if not need_path.is_file():
                need_path = None
        else:
            cand = Path(form_spec)
            if not cand.is_file() and not cand.is_absolute():
                alt = _app_root() / cand
                if alt.is_file():
                    cand = alt
            if not cand.is_file() or cand.suffix.lower() != ".xlsx":
                print(f"错误：未找到有效的 .xlsx 规格表文件：{form_spec}")
                return
            xlsx_path = cand
            sibling_need = _find_sibling_need_file(xlsx_path)
            if sibling_need is not None:
                print(f"检测到同目录任务需求文件：{sibling_need.name}")
                ans = self._prompt("是否附带导入该任务需求？[Y/n，直接回车附带]：")
                if ans is None:
                    return
                if ans.strip().lower() not in {"n", "no", "否"}:
                    need_path = sibling_need

        new_argv = ["new", name, "--from", str(xlsx_path)]
        if need_path is not None:
            new_argv.extend(["--need-file", str(need_path)])

        print(f"\n>>> [1/4] 正在创建项目「{name}」...")
        rc = self._dispatch(new_argv)
        if rc != 0:
            return
        self.current_project = target

        print(
            f"\n>>> [2/4] 正在设置执行预算（{DEFAULT_MODEL} / {DEFAULT_MODEL_VERSION}，"
            f"上限 ${fee_str}，请求≤{DEFAULT_REQUESTS}，纠错≤{DEFAULT_REPAIRS}）..."
        )
        rc = self._dispatch([
            "authorize", name,
            "--model", DEFAULT_MODEL,
            "--fee", fee_str,
            "--requests", str(DEFAULT_REQUESTS),
            "--repairs", str(DEFAULT_REPAIRS),
            "--yes",
        ])
        if rc != 0:
            return

        print("\n>>> [3/4] 正在本地读表 (read)...")
        rc = self._dispatch(["read", name])
        if rc != 0:
            return

        print("\n>>> [4/4] 正在离线核对与预览 (preview)...")
        rc = self._dispatch(["preview", name])
        if rc != 0:
            print("提示：预览未通过（可能存在锁定值冲突），请核对提示信息。")
            return

        print(f"\n项目「{name}」已完成建项、授权、读表与预览！输入 1 或「设计」即可发起在线整车设计（联网，约 2–3 分钟）。")

    def _require_project(self) -> ProjectState | None:
        state = self._state()
        if state is None:
            print("尚未选定项目。请先输入「切换」选择已有项目，或输入「新建」创建新项目。")
            return None
        return state

    def _ensure_authorized_interactive(self, state: ProjectState) -> bool:
        if state.authorized:
            return True
        ans = self._prompt(
            f"项目「{state.name}」尚未设置执行预算。将按默认预算"
            f"（{DEFAULT_MODEL} / {DEFAULT_MODEL_VERSION}，上限 ${DEFAULT_FEE}，请求≤{DEFAULT_REQUESTS}，纠错≤{DEFAULT_REPAIRS}）授权。\n"
            "输入 y/确认 同意，或输入自定义费用上限（如 0.50），留空取消："
        )
        if ans is None:
            return False
        raw = ans.strip()
        if not raw or raw.lower() in _CANCEL_WORDS:
            print("已取消授权，未发起联网调用。")
            return False
        if raw.lower() in {"y", "yes", "确认", "批准", "是"}:
            fee_str = DEFAULT_FEE
        else:
            try:
                fee_str = _parse_positive_fee(raw)
            except ValueError as exc:
                print(f"错误：{exc}")
                return False
        rc = self._dispatch([
            "authorize", state.name,
            "--model", DEFAULT_MODEL,
            "--fee", fee_str,
            "--requests", str(DEFAULT_REQUESTS),
            "--repairs", str(DEFAULT_REPAIRS),
            "--yes",
        ])
        return rc == 0

    def _handle_design(self) -> None:
        state = self._require_project()
        if state is None:
            return
        if state.stage in {"DESIGN_PARSE_FAIL", "DESIGN_CLARIFY"}:
            print("当前项目已发起过首次设计，请直接输入「修正」按缺项/格式修正（无需重跑 design）。")
            return
        if state.stage == "READY_TO_REVIEW":
            print("当前项目已有可供审阅的设计回复，输入 1 或直接回车即可免费生成精简审阅。")
            return
        if state.stage not in {"NO_AUTH_NO_RECORD", "AUTH_NO_RECORD", "NO_PREVIEW", "READY_TO_DESIGN"}:
            print(f"当前项目已处于「{state.stage_label}」阶段，已有整车设计；如需改参请用「修正」或「新建」。")
            return

        if not state.authorized:
            if not self._ensure_authorized_interactive(state):
                return
            state = self._state() or state

        if not state.has_record:
            print("\n>>> 补齐免费前置步：本地读表 (read)...")
            if self._dispatch(["read", state.name]) != 0:
                return
            state = self._state() or state

        if not state.has_preview:
            print("\n>>> 补齐免费前置步：离线预览 (preview)...")
            if self._dispatch(["preview", state.name]) != 0:
                return

        print(f"\n>>> 正在执行在线整车设计 (design --live)（联网，约 2–3 分钟）...")
        rc = self._dispatch(["design", state.name, "--live"])
        if rc == _INTERRUPTED_RC:
            return
        if rc == 0:
            print("\n>>> 设计已满足审阅条件，自动执行免费精简审阅 (review --brief)...")
            self._dispatch(["review", state.name, "--brief"])
        else:
            print("\n设计尚未达到可审阅状态；下一轮菜单首项已推荐 [1] 修正。")

    def _handle_review_publish(self) -> None:
        state = self._require_project()
        if state is None:
            return
        if state.stage == "READY_TO_REVIEW":
            print("\n>>> 正在免费生成精简审阅摘要与 Excel (review --brief)...")
            self._dispatch(["review", state.name, "--brief"])
            return
        self._handle_query("审阅")

    def _run_pipeline(self, project_name: str, *, start_index: int = 0) -> None:
        total = len(PIPELINE_STEPS)
        for idx in range(start_index, total):
            step_key, step_label, build_argv = PIPELINE_STEPS[idx]
            print(f"\n>>> [{idx + 1}/{total}] 正在执行 {step_label}...")
            rc = self._dispatch(build_argv(project_name))
            if rc == _INTERRUPTED_RC:
                print(f"[断点已保留] 在第 {idx + 1}/{total} 步（{step_key}）中断，下次输入「续跑」可继续。")
                return
            if rc != 0:
                print(f"\n[停止] 第 {idx + 1}/{total} 步（{step_label}）失败（退出码 {rc}），已停止后续步骤。")
                if step_key == "check-sources":
                    st_now = self._state(fast=True)
                    if st_now is not None and st_now.manifest_sha:
                        self._session_source_failures[(project_name, st_now.manifest_sha)] = None
                    print("提示：下一轮可输入 1 或「修正」调用 correct-source 修正源码并续跑。")
                elif step_key in {"parse", "compile"}:
                    print("提示：下一轮可输入 1 或「修正」调用 correct-source 修正源码并续跑。")
                elif step_key in {"simulate", "readback", "judge"}:
                    print("\n>>> 自动执行 0 费用只读力学诊断 (diagnose)...")
                    diag_rc = self._dispatch(["diagnose", project_name])
                    if diag_rc != 0:
                        print("（提示：当前仿真未能产出可用诊断轨迹，可输入「查 状态」核对失败日志。）")
                    print("提示：下一轮可输入 1 或「修正」按诊断建议派生新版设计。")
                return
            if step_key == "check-sources":
                st_now = self._state(fast=True)
                if st_now is not None and st_now.manifest_sha:
                    self._session_source_failures.pop((project_name, st_now.manifest_sha), None)

        # 全部 7 步均返回 0 后，额外核查 judge 任务结论是否属于物理未完成/翻车
        final_state = self._state(fast=True)
        if final_state is not None and final_state.stage == "JUDGE_FAILED":
            conc = final_state.judge_conclusion or final_state.judge_status or "未通过"
            print(f"\n[判读未通过] 轨迹复算完成但任务结论为「{conc}」。")
            print(">>> 自动执行 0 费用只读力学诊断 (diagnose)...")
            diag_rc = self._dispatch(["diagnose", project_name])
            if diag_rc != 0:
                print("（提示：当前构型暂不支持自动诊断简报，可输入「查 状态」或「查 证据」核查。）")
            print("提示：下一轮可输入 1 或「修正」按诊断建议派生新版设计。")
        else:
            print("\n[全部完成] 7/7 步全流程执行完成！可输入「查 证据」「查 可信度」「查 全程」复核详情。")

    def _handle_confirm(self, rest: str) -> None:
        state = self._require_project()
        if state is None:
            return
        if state.stage == "READY_TO_REVIEW":
            print("请先生成并查看审阅摘要（输入 1 或直接回车免费审阅），审阅无误后再输入「确认 <姓名>」。")
            return
        if state.confirmed:
            if state.stage in {"CONFIRMED_PENDING_GENERATE", "SOURCES_READY", "IN_PIPELINE"}:
                print("当前设计已完成人工签批，无需重复确认；直接转入「续跑」继续下游步骤。")
                self._handle_resume()
            elif state.stage == "JUDGED_PASS":
                print("当前设计已确认且 7 步全部判读完成，可输入「查 证据」或「查 全程」查看结果。")
            else:
                print(f"当前设计已确认，但下游处于「{state.stage_label}」，请先输入「修正」处理。")
            return
        if state.stage != "AWAITING_CONFIRM":
            print(f"当前尚无待确认的设计版本（当前阶段：{state.stage_label}），请先完成设计与审阅。")
            return

        actor_input = _strip_outer_quotes(rest)
        if actor_input:
            actor_name = actor_input
            self.actor = actor_name
        elif self.actor:
            actor_name = self.actor
            print(f"使用本次会话已记住的签批人：{actor_name}")
        else:
            ans = self._prompt("请输入签批人姓名（输入「测试」标注为测试用户，留空取消）：")
            if ans is None:
                return
            actor_name = _strip_outer_quotes(ans)
            if not actor_name or actor_name.lower() in _CANCEL_WORDS:
                print("已取消确认签批。")
                return
            self.actor = actor_name

        if actor_name in _TEST_ACTOR_ALIASES:
            confirm_argv = ["confirm", state.name, "--actor", "测试用户", "--test-user", "--approve"]
        else:
            confirm_argv = ["confirm", state.name, "--actor", actor_name, "--approve"]

        print(f"\n>>> 正在写入人工签批回执 (confirm)...")
        rc = self._dispatch(confirm_argv)
        if rc != 0:
            return
        self._run_pipeline(state.name, start_index=0)

    def _handle_resume(self) -> None:
        state = self._require_project()
        if state is None:
            return
        if not state.confirmed:
            print(f"当前项目尚未人工确认（当前阶段：{state.stage_label}），无法续跑下游工具链。")
            return
        if state.stage == "JUDGED_PASS":
            print("当前项目下游 7 步已全部完成，无需续跑。")
            return
        if state.stage in {"SOURCE_FAILED", "READBACK_FAILED", "SIM_FAILED", "JUDGE_FAILED"}:
            print(f"当前阶段为「{state.stage_label}」，请先输入「修正」处理失败后再续跑。")
            return
        step_key = state.resume_step or "generate"
        step_index = next((i for i, item in enumerate(PIPELINE_STEPS) if item[0] == step_key), 0)
        print(f"\n>>> 从第 {step_index + 1}/{len(PIPELINE_STEPS)} 步（{step_key}）断点续跑（不重复签批）...")
        self._run_pipeline(state.name, start_index=step_index)

    def _handle_fix(self, rest: str) -> None:
        state = self._require_project()
        if state is None:
            return
        opinion = _strip_outer_quotes(rest)

        # 状态 ①：设计读取失败 / 设计待澄清
        if state.stage in {"DESIGN_PARSE_FAIL", "DESIGN_CLARIFY"}:
            default_issue = "请按严格合法JSON重新输出" if state.stage == "DESIGN_PARSE_FAIL" else "按缺项修正"
            issue = opinion or default_issue
            print(f"\n>>> 本次为【整车设计纠错 (correct-design)】，纠错说明：{issue}（联网，约 2–3 分钟）...")
            rc = self._dispatch(["correct-design", state.name, "--issue", issue, "--live"])
            if rc == 0:
                print("\n>>> 设计纠错已满足审阅条件，自动执行免费精简审阅 (review --brief)...")
                self._dispatch(["review", state.name, "--brief"])
            elif rc != _INTERRUPTED_RC:
                print("\n设计纠错尚未达到可审阅状态；下一轮可继续输入 1 或「修正」。")
            return

        # 状态 ②：设计可供审阅（待确认 / 待生成审阅）
        if state.stage in {"AWAITING_CONFIRM", "READY_TO_REVIEW"}:
            feedback = opinion
            if not feedback:
                ans = self._prompt("请输入对当前整车设计的修改意见（留空取消）：")
                if ans is None:
                    return
                feedback = _strip_outer_quotes(ans)
                if not feedback or feedback.lower() in _CANCEL_WORDS:
                    print("已取消在线改参。")
                    return
            print(f"\n>>> 本次为【整车设计在线改参 (correct-design)】，修改意见：{feedback}（联网，约 2–3 分钟）...")
            rc = self._dispatch(["correct-design", state.name, "--feedback", feedback, "--live"])
            if rc == 0:
                print("\n>>> 改参已完成，自动刷新免费精简审阅 (review --brief)...")
                self._dispatch(["review", state.name, "--brief"])
            return

        # 状态 ③：已确认且源码/解析/编译/读回阶段失败 → correct-source
        if state.stage in {"SOURCE_FAILED", "READBACK_FAILED"}:
            print("\n>>> 当前属于源码/解析/编译错误，不修改物理参数，将调用 correct-source 修正源码。")
            lang = state.source_fail_lang
            extra_issue = opinion
            low_op = opinion.lower()
            if low_op in {"sysml", "modelica"}:
                lang = low_op
                extra_issue = ""
            elif low_op.startswith("sysml "):
                lang = "sysml"
                extra_issue = opinion[6:].strip()
            elif low_op.startswith("modelica "):
                lang = "modelica"
                extra_issue = opinion[9:].strip()
            if lang not in {"sysml", "modelica"}:
                ans = self._prompt("请选择要修正的源码语言 [1] modelica / [2] sysml（留空默认 modelica，输入 q 取消）：")
                if ans is None:
                    return
                picked = ans.strip().lower()
                if picked in _CANCEL_WORDS:
                    print("已取消源码修正。")
                    return
                lang = "sysml" if picked in {"2", "sysml"} else "modelica"

            old_manifest_sha = state.manifest_sha
            fix_argv = ["correct-source", state.name, "--language", lang]
            if extra_issue:
                fix_argv.extend(["--issue", extra_issue])
            print(f">>> 正在执行源码纠错 (correct-source --language {lang})（联网，约 1–2 分钟）...")
            rc = self._dispatch(fix_argv)
            if rc != 0:
                return
            if old_manifest_sha:
                self._session_source_failures.pop((state.name, old_manifest_sha), None)
            print("\n>>> 源码修正完成，自动续跑免费本地静态核查与编仿工具链...")
            self._run_pipeline(state.name, start_index=1)
            return

        # 状态 ④：已确认且仿真/判读失败 → 自动只读 diagnose 提取建议 + correct-design 派生新版
        is_sim_or_judge_fail = state.stage in {"SIM_FAILED", "JUDGE_FAILED"} or (
            state.confirmed
            and isinstance(state.downstream_failure, dict)
            and state.downstream_failure.get("operation") in {"simulate", "judge"}
        )
        if is_sim_or_judge_fail:
            print("\n>>> 当前属于仿真/判读未通过，将派生新版整车设计（correct-design，随后须重新审阅与人工签批）。")
            feedback = opinion
            if not feedback:
                print(">>> 正在执行 0 费用只读诊断 (diagnose --json) 提取建议修改意见...")
                diag_rc, diag_out, _ = self._dispatch_capture(["diagnose", state.name, "--json"])
                extracted = ""
                if diag_rc == 0 and diag_out.strip():
                    try:
                        diag_payload = json.loads(diag_out)
                        extracted = extract_diagnose_feedback(diag_payload)
                    except ValueError:
                        extracted = ""
                if extracted:
                    print(f"\n[自动诊断提取的建议 --feedback]\n  {extracted}")
                    ans = self._prompt("直接回车采用上述建议发起联网修订，输入新文本可覆盖，输入 q/取消 放弃：")
                    if ans is None:
                        return
                    choice = ans.strip()
                    if choice.lower() in _CANCEL_WORDS:
                        print("已取消新版设计修订。")
                        return
                    feedback = extracted if choice.lower() in _ACCEPT_WORDS else _strip_outer_quotes(choice)
                else:
                    fallback_reason = (
                        str(state.downstream_failure.get("reason") or "").strip()
                        if isinstance(state.downstream_failure, dict)
                        else ""
                    )
                    if fallback_reason:
                        print(f"[提示] 自动诊断未提取到结构化建议（失败摘要：{fallback_reason}）。")
                    ans = self._prompt("请输入新版整车设计的修改意见（留空取消）：")
                    if ans is None:
                        return
                    feedback = _strip_outer_quotes(ans)
                    if not feedback or feedback.lower() in _CANCEL_WORDS:
                        print("已取消新版设计修订。")
                        return

            print(f"\n>>> 本次为【派生新版整车设计 (correct-design)】，修改意见：{feedback}（联网，约 2–3 分钟）...")
            rc = self._dispatch(["correct-design", state.name, "--feedback", feedback, "--live"])
            if rc == 0:
                print("\n>>> 新版设计已生成，自动刷新免费精简审阅 (review --brief) 供人工重新签批...")
                self._dispatch(["review", state.name, "--brief"])
            return

        # 状态 ⑤：已确认且无任何下游失败证据 → 0 API 本地拦截
        if state.confirmed:
            print("当前设计已确认且无下游验证失败，不能原地覆盖；如需重做请用「新建」，或先完成下游仿真验证。")
            return

        # 尚未生成初版设计
        print("当前项目尚未生成初版设计，请先输入「设计」发起首次整车设计。")

    def _print_fee_readonly(self, state: ProjectState) -> None:
        print(f"\n=== 预算与费用摘要（只读）：{state.name} ===")
        shared_path = state.project / "执行授权" / "共享预算.json"
        if not shared_path.is_file():
            print("授权状态：尚未设置执行预算（输入「设计」时将提示按默认预算授权）。")
            return
        try:
            shared = json.loads(shared_path.read_bytes())
        except (OSError, ValueError) as exc:
            print(f"错误：读取共享预算文件失败：{exc}")
            return
        spent_usd = state.spent_usd if state.spent_usd is not None else Decimal(0)
        cap_usd = state.fee_cap_usd if state.fee_cap_usd is not None else Decimal(0)
        rem_usd = max(Decimal(0), cap_usd - spent_usd)
        print(f"授权状态：{shared.get('状态')} | 编号={shared.get('编号')} | 模型={shared.get('模型')}")
        print(f"执行窗口：至 {shared.get('截止UTC')} | 单次输出上限={shared.get('单次输出')}")
        print(
            f"API 次数：请求 {state.requests_used}/{shared.get('请求次数')} | "
            f"纠错 {state.repairs_used}/{state.repairs_cap if state.repairs_cap is not None else shared.get('纠错请求次数')}"
        )
        print(
            f"估算费用上界：US${spent_usd:.4f} / 上限 US${cap_usd:.2f} | 剩余约 US${rem_usd:.4f}"
        )
        if state.pending_api_slots:
            names = "、".join(slot["name"] for slot in state.pending_api_slots)
            print(f"告警：存在未明 API 回执（{names}），后续出站已被锁定。")
        if state.budget_exhausted_reasons:
            print("预算提醒：" + "；".join(state.budget_exhausted_reasons))

    def _handle_query(self, rest: str) -> None:
        state = self._require_project()
        if state is None:
            return
        tokens = _split_args(rest)
        sub = tokens[0] if tokens else "状态"
        extra = tokens[1:]

        if sub == "状态":
            self._dispatch(["status", state.name])
            return

        if sub == "费用":
            self._print_fee_readonly(state)
            return

        if sub == "审阅":
            if state.design_id is not None and not state.newer_rb_pending:
                try:
                    _print_brief_review(state.project, state.design_id)
                    print(f"确认状态：{'已确认' if state.confirmed else '待人工确认'}")
                except Exception as exc:
                    print(f"只读展示审阅摘要失败：{exc}")
                return
            if state.latest_rb is not None:
                rb_state = state.latest_rb.get("state")
                if rb_state in {"可供审阅", "设计待澄清", "只有参数"}:
                    self._dispatch(["inspect-design", state.name, "--summary"])
                    return
                if rb_state == "回复读取失败":
                    issues = state.latest_rb.get("issues") or []
                    print("最新设计回复读取失败：" + ("；".join(str(x) for x in issues[:3]) or "JSON 解析失败"))
                    return
            print("当前项目尚无设计草案或审阅版本。")
            return

        if sub == "诊断":
            argv = ["diagnose", state.name]
            if extra and extra[0] in {"最佳", "--best"}:
                argv.append("--best")
            self._dispatch(argv)
            return

        if sub in {"证据", "复开"}:
            argv = ["reopen", state.name]
            if extra and extra[0] in {"最佳", "--best"}:
                argv.append("--best")
            self._dispatch(argv)
            return

        if sub in FOLLOWUP_TOPICS:
            argv = ["follow-up", state.name, "--topic", sub, "--brief"]
            if extra:
                raw_step = extra[0].lstrip("第").rstrip("级")
                if not raw_step.isdigit() or int(raw_step) < 1:
                    print(f"错误：台阶级号须为正整数（收到 {extra[0]!r}），例如「查 上楼 20」。")
                    return
                argv.extend(["--step", raw_step])
            self._dispatch(argv)
            return

        print(
            f"未知查询子项「{sub}」。支持（全部 0 费用只读）：\n"
            "  状态 / 费用 / 审阅 / 诊断 / 证据 / 可信度 / 全程 / 上楼 [级号] / 下楼 [级号] / 轮组 / 高度差 / 活动机构"
        )

    def _handle_passthrough(self, raw_cmd: str) -> None:
        tokens = _split_args(raw_cmd)
        if not tokens:
            print('请输入要透传的底层命令，例如 !doctor 或 !status "项目名"。')
            return
        if tokens[0] == "chat":
            print("已在对话模式中，不能嵌套启动 chat。")
            return
        self._dispatch(tokens)

    def _execute_menu_item(self, item: MenuItem, extra_arg: str = "") -> None:
        self._logger.write("MENU_ACTION", f"key={item.key} action={item.action} paid={item.paid} extra={extra_arg!r}")
        if item.action == "switch":
            self._handle_switch(extra_arg)
        elif item.action == "new":
            self._handle_new(extra_arg)
        elif item.action == "help":
            self._print_help()
        elif item.action == "design":
            self._handle_design()
        elif item.action == "review_publish":
            self._handle_review_publish()
        elif item.action == "confirm":
            self._handle_confirm(extra_arg)
        elif item.action == "resume":
            self._handle_resume()
        elif item.action == "fix":
            self._handle_fix(extra_arg)
        elif item.action == "query":
            target = f"{item.arg} {extra_arg}".strip() if extra_arg else item.arg
            self._handle_query(target)

    def _render_menu(self, state: ProjectState | None, menu: list[MenuItem]) -> None:
        print()
        if state is None:
            print("[未选项目 · 请先切换或新建]")
        else:
            print(state.status_bar())
            if state.pending_api_slots:
                names = "、".join(slot["name"] for slot in state.pending_api_slots)
                print(f"  [告警] 存在未明 API 回执（{names}），出站调用已锁定，只读「查」仍可用。")
            elif state.budget_exhausted_reasons and menu and menu[0].paid:
                print("  [预算提醒] " + "；".join(state.budget_exhausted_reasons))
        for item in menu:
            print(f"  [{item.key}] {_pad_cjk(item.label, 14)}{item.desc}")

    def _handle_line(self, raw_line: str, menu: list[MenuItem]) -> None:
        line = raw_line.strip()
        self._logger.write("INPUT", line or "<ENTER>")

        # 1. 空输入（直接回车）：仅当推荐第 1 项为纯免费操作时执行，绝不触发付费联网
        if not line:
            if not menu:
                print("请输入命令或输入「帮助」查看用法。")
                return
            first = menu[0]
            if first.paid:
                self._logger.write("SAFETY_BLOCK", f"empty_enter_blocked action={first.action}")
                print(
                    f"下一步「{first.label}」涉及联网调用，直接回车不会自动执行；"
                    f"请明确输入编号 1 或术语（如「{first.keyword}」）以继续。"
                )
                return
            print(f">>> 执行免费推荐项 [1] {first.label}...")
            self._execute_menu_item(first)
            return

        # 2. 高级透传 !原命令
        if line.startswith("!") or line.startswith("！"):
            self._handle_passthrough(line[1:])
            return

        # 3. 系统词
        low = line.lower()
        if low in _EXIT_WORDS:
            self._should_exit = True
            return
        if low in _HELP_WORDS:
            self._print_help()
            return

        # 4. 编号菜单选择（支持 "1" 或 "1 张三" / "2 摩擦系数改为0.85"）
        parts = line.split(None, 1)
        head = parts[0]
        tail = parts[1].strip() if len(parts) > 1 else ""
        if head.isdigit():
            idx = int(head)
            if 1 <= idx <= len(menu):
                self._execute_menu_item(menu[idx - 1], extra_arg=tail)
                return
            print(f"无效编号 {idx}（当前菜单为 1..{len(menu)}，输入「帮助」查看术语）。")
            return

        # 5. 6 个固定中文术语 + 别名/续跑
        if head == "新建":
            self._handle_new(tail)
            return
        if head in {"切换", "列表"}:
            self._handle_switch(tail)
            return
        if head == "设计":
            self._handle_design()
            return
        if head == "审阅":
            self._handle_review_publish()
            return
        if head == "修正":
            self._handle_fix(tail)
            return
        if head == "确认":
            self._handle_confirm(tail)
            return
        if head == "续跑":
            self._handle_resume()
            return
        if head == "查":
            self._handle_query(tail)
            return
        # 容错连写：如「查状态」「查审阅」「查上楼 20」
        if head.startswith("查") and len(head) > 1 and head[1:] in QUERY_SUBCOMMANDS:
            combined = f"{head[1:]} {tail}".strip()
            self._handle_query(combined)
            return

        print(
            f"未识别输入「{line}」。请输入菜单编号、6 个术语（新建 / 切换 / 设计 / 修正 / 确认 / 查）、"
            "「帮助」或以 ! 开头透传底层命令。"
        )

    def run(self) -> int:
        prev_chat_active = os.environ.get("V13_CHAT_ACTIVE")
        os.environ["V13_CHAT_ACTIVE"] = "1"
        try:
            print("=== V13 终端对话模式 ===")
            print("提示：输入菜单编号或 6 个术语（新建 / 切换 / 设计 / 修正 / 确认 / 查）；直接回车仅执行免费推荐项；「帮助」看速查，「退出」结束。")
            if self._logger.path is not None:
                print(f"会话日志（独立于项目目录）：{self._logger.path}")

            if self._initial_project_name:
                try:
                    target = _v13_module().project_path(self._initial_project_name)
                except ValueError as exc:
                    print(f"错误：{exc}")
                    self._select_project_interactive(at_startup=True)
                else:
                    if target.is_dir():
                        self.current_project = target
                    else:
                        print(f"未找到项目「{self._initial_project_name}」，请从以下已有项目中选择或新建：")
                        self._select_project_interactive(at_startup=True)
            else:
                self._select_project_interactive(at_startup=True)

            while not self._should_exit:
                state = self._state()
                menu = build_menu(state)
                self._render_menu(state, menu)
                try:
                    raw = self._input("> ")
                except KeyboardInterrupt:
                    print("\n（已取消当前输入；如需退出请输入「退出」或 q）")
                    self._logger.write("INTERRUPTED", "main_prompt")
                    continue
                except EOFError:
                    print("\n输入结束，已退出 V13 对话模式。")
                    break
                self._handle_line(raw, menu)

            if self._should_exit:
                print("已退出 V13 对话模式。")
            self._logger.write("SESSION_END", "rc=0")
            return 0
        finally:
            if prev_chat_active is None:
                os.environ.pop("V13_CHAT_ACTIVE", None)
            else:
                os.environ["V13_CHAT_ACTIVE"] = prev_chat_active


def run_chat(
    project_name: str | None = None,
    *,
    actor: str | None = None,
    enable_log: bool = True,
    log_dir: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    dispatch_fn: Callable[[list[str]], int] | None = None,
) -> int:
    session = ChatSession(
        project_name,
        actor=actor,
        enable_log=enable_log,
        log_dir=log_dir,
        input_fn=input_fn,
        dispatch_fn=dispatch_fn,
    )
    return session.run()
