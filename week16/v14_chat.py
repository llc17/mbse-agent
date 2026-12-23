"""V14 Interactive Chinese Numbered-Menu Shell (``v14 chat``) powered by ``v14_pipeline.py``.

Design invariants (Section 2 & Section 4 S2-A):
1. All project-stage, recommendation, free/paid, version-lineage, and cross-directory budget
   decisions come from ``v14_core.v14_pipeline.inspect_project_state`` — chat only displays
   and dispatches.
2. Pressing Enter executes the recommended next step ONLY when it is FREE (``is_paid == False``).
   Any paid DeepSeek API call ALWAYS requires explicit user confirmation before executing.
3. Menu covers the complete lifecycle: 建项 / 授权 / 读表 / 预览 / 设计 / 出图 / 工作台 /
   审阅 / 修订 / 确认 / 三档生成 / 同步 / 仿真 / 查看结果 / 状态 / 切换项目 / 退出.
4. Preserves 100% backward compatibility with ``V14ChatShell`` direct commands (``studio 0``,
   ``studio-stop``, ``use``, ``confirm``, ``generate``, ``sync``, ``budget-status``,
   ``check-sources``, ``status``, ``help``, ``quit``).
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shlex
import sys
from typing import Any, Callable
import webbrowser

WEEK15_DIR = Path(__file__).resolve().parent
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

from v14_core.design_request import prepare_preview  # noqa: E402
from v14_core.v13_project_cli import run_authorize  # noqa: E402
from v14_core.v14_budget import (  # noqa: E402
    DEFAULT_V14_FEE_USD,
    DEFAULT_V14_HOURS,
    DEFAULT_V14_REPAIRS_PER_ACTION,
    DEFAULT_V14_REQUESTS,
    inspect_shared_budget,
)
from v14_core.v14_improve_control import (  # noqa: E402
    DEFAULT_MAX_ROUNDS,
    format_improve_control_brief,
    run_v14_improve_control,
)
from v14_core.v14_pipeline import (  # noqa: E402
    PRESET_TEMPLATES,
    PipelineAction,
    ProjectPipelineState,
    format_project_status_text,
    inspect_project_state,
    list_projects,
)
from v14_core.v14_post_sim import (  # noqa: E402
    FOLLOW_UP_TOPICS,
    run_v14_diagnose,
    run_v14_follow_up,
    run_v14_readback_drill,
    run_v14_reopen,
)
from v14_core.v14_project_base import (  # noqa: E402
    FORM,
    PROJECTS,
    TEMPLATE,
    new_project,
    prepare_input,
    project_path,
    resolve_project_dir,
    run_correct_design_cli,
    run_design_cli,
    run_inspect_design_v14_cli,
    run_review_v14_cli,
)
from v14_core.v14_review_sync import (  # noqa: E402
    auto_build_sysml_from_draft,
    find_latest_design_draft,
    format_diagram_ready_notice,
    load_project_entries,
)
from v14_core.v14_workflow import (  # noqa: E402
    check_v14_sources,
    confirm_v14_project,
    format_judge_brief,
    generate_v14_modelica,
    run_v14_compile,
    run_v14_judge,
    run_v14_omc_pipeline,
    run_v14_readback,
    run_v14_simulate,
)
from v14_studio import StudioServer  # noqa: E402
from v14_sysml.extractor import extract_ir  # noqa: E402
from v14_sysml.judge_overlay import evaluate_judge_overlay  # noqa: E402
from v14_sysml.parser import parse_sysml  # noqa: E402
from v14_sysml.sync_engine import sync_project  # noqa: E402

_CONFIRM_YES = frozenset({"yes", "y", "确认", "批准"})
_MENU_HEADER = "================ V14 MBSE 中文编号菜单 ================"
_PRE_CONFIRM_STAGES = frozenset({"needs_review", "review_blocked", "ready_to_confirm", "confirm_stale"})
_ACTION_RUNNING_HINTS: dict[str, str] = {
    "read": "读取本地规格表与任务需求（read）...",
    "preview": "发给 AI 前本地打包与锁定值冲突体检（preview）...",
    "authorize": "写入本项目共享预算授权（authorize）...",
    "design": "调用 DeepSeek AI 生成首次整车设计并自动出图（design，通常需 30–120 秒，请稍候）...",
    "build-sysml": "本地生成系统模型 model.sysml 与四视图图纸（build-sysml，请稍候）...",
    "review": "基于 model.sysml 执行四项设计审阅与安全体检（review）...",
    "inspect-design": "只读检查设计缺项与审阅护栏（inspect-design）...",
    "correct-design": "调用 DeepSeek AI 按意见修订设计并重出图（correct-design，通常需 30–120 秒，请稍候）...",
    "confirm": "锁定确认当前方案并生成 v1 基线（confirm）...",
    "generate": "生成 Modelica 仿真代码 model.mo（generate，请稍候）...",
    "generate-free": "使用免费通用控制生成 Modelica 仿真代码 model.mo（generate --free-generic-control）...",
    "sync": "同步工作台/模型改动并派生新版本（sync，请稍候）...",
    "omc-run": "运行本地 OpenModelica 编译、仿真、读回与轨迹判读（omc-run，通常需 20–90 秒，请稍候）...",
    "judge-overlay": "核算各需求项实测值与 PASS/FAIL 达标状态（judge-overlay）...",
    "diagnose": "执行只读定量力学诊断（diagnose）...",
    "follow-up": "检索仿真轨迹细节（follow-up）...",
    "reopen": "复开历史版本并逐项校验 SHA-256 证据链（reopen）...",
    "improve-control": "运行受控有限轮控制闭环优化（improve-control，请稍候）...",
    "readback-drill": "执行可逆轨迹读回防篡改演练（readback-drill）...",
}


def _format_judge_timing_brief(js: dict[str, Any]) -> str:
    asc = f"{js['ascent_s']:.2f}s" if isinstance(js.get("ascent_s"), (int, float)) else "-"
    desc = f"{js['descent_s']:.2f}s" if isinstance(js.get("descent_s"), (int, float)) else "-"
    return f"上楼 {asc} / 下楼 {desc}"


def _format_standalone_highlight(title_line: str, sub_line: str = "") -> list[str]:
    """Build a standalone, visually separated highlight block with blank lines above and below."""
    bar = "*" * 58
    block = ["", bar, f"★ {title_line}"]
    if sub_line:
        block.append(f"  {sub_line}")
    block.extend([bar, ""])
    return block


def _format_confirm_done_banner(pdir: Path, res: dict[str, Any]) -> str:
    sha_short = str(res.get("sysml_sha256") or "")[:16]
    return "\n".join([
        "",
        "**********************************************************",
        "★ 【方案锁定确认已完成】已生成 v1 基线",
        f"  项目：{pdir.name} | 后端：{res.get('backend_hint') or '-'} | 包名：{res.get('package_name') or '-'}",
        f"  唯一物理正本 SHA-256：{sha_short}...（下一步可执行 generate 生成 Modelica 仿真代码）",
        "**********************************************************",
        "",
    ])


def _format_generate_done_banner(pdir: Path, res: dict[str, Any]) -> str:
    ver = res.get("version_id") or "v1"
    backend = res.get("backend") or "-"
    mode = res.get("control_generation_mode") or "-"
    return "\n".join([
        "",
        "**********************************************************",
        f"★ 【仿真代码生成已完成】{ver} · {backend}",
        f"  状态：PASS | 控制方式：{mode} | 产物：{pdir / 'model.mo'}",
        "  下一步：直接按 [回车] 运行本地 OpenModelica 编译、仿真与判读（omc-run，免费）。",
        "**********************************************************",
        "",
    ])


def _format_sync_done_banner(pdir: Path, res_dict: dict[str, Any]) -> str:
    ver = res_dict.get("version_id") or "当前版"
    backend = res_dict.get("backend") or "-"
    mode = res_dict.get("sync_mode") or "numeric"
    derived_note = f"已派生新版本 {ver}" if res_dict.get("derived_new_version") else f"当前版本 {ver}"
    return "\n".join([
        "",
        "**********************************************************",
        f"★ 【模型同步已完成】{derived_note} · {backend}",
        f"  同步模式：{mode} | 产物：{pdir / 'model.mo'}",
        "  下一步：直接按 [回车] 运行本地 OpenModelica 仿真与判读（omc-run，免费）。",
        "**********************************************************",
        "",
    ])


def _format_omc_done_banner(pdir: Path, res: dict[str, Any]) -> str:
    state = inspect_project_state(pdir)
    ver = state.active_version or "当前版"
    a_stat = str(res.get("analysis_status") or state.judge_summary.get("analysis_status") or "UNKNOWN")
    conc = str(res.get("task_conclusion") or state.judge_summary.get("task_conclusion") or "")
    timing = _format_judge_timing_brief(state.judge_summary)
    if state.stage == "verified_pass":
        return "\n".join([
            "",
            "**********************************************************",
            f"★ 【本地仿真与全部验证已完成】{ver} · {a_stat} · {conc}",
            f"  实测用时：{timing} | 证据文件：judge.json / omc_run_receipt.json",
            "  当前主流程已全部通过！可自由选择：2 工作台看图与验证回显 / 3 力学诊断 / 4 追问轨迹 / 5 复开校验 / n 新建 / q 退出",
            "**********************************************************",
            "",
        ])
    return "\n".join([
        "",
        "**********************************************************",
        f"★ 【本地仿真已完成（待诊断）】{ver} · {a_stat}{' · ' + conc if conc else ''}",
        f"  实测用时：{timing} | 证据文件：judge.json / omc_run_receipt.json",
        "  提示：任务尚未达到全部完成条件，建议直接按 [回车] 执行只读力学诊断（diagnose）定位原因，或输入 2 打开工作台调参。",
        "**********************************************************",
        "",
    ])
_STAGE_CORE_KEYS: dict[str, tuple[str, ...]] = {
    "needs_spec_form": ("status", "authorize"),
    "needs_read": ("read", "preview", "authorize", "status"),
    "needs_preview": ("preview", "read", "authorize", "status"),
    "needs_authorization": ("authorize", "preview", "design", "status"),
    "needs_design": ("design", "preview", "authorize", "status"),
    "needs_clarification": ("inspect-design", "correct-design", "review", "status"),
    "needs_build_sysml": ("build-sysml", "review", "correct-design", "status"),
    "needs_review": ("review", "studio", "confirm", "correct-design", "build-sysml", "status"),
    "review_blocked": ("studio", "review", "correct-design", "status"),
    "ready_to_confirm": ("confirm", "studio", "review", "correct-design", "status"),
    "confirm_stale": ("review", "studio", "confirm", "correct-design", "status"),
    "needs_generate": ("generate", "generate-free", "studio", "status"),
    "needs_numeric_sync": ("sync", "studio", "status"),
    "needs_structural_sync": ("sync", "studio", "status"),
    "needs_backend_switch_sync": ("sync", "studio", "status"),
    "needs_omc_run": ("omc-run", "studio", "sync", "status"),
    "verified_pass": ("judge-overlay", "studio", "diagnose", "follow-up", "reopen", "status"),
    "verified_needs_review": ("diagnose", "follow-up", "studio", "improve-control", "reopen", "status"),
}


def _parse_studio_chat_args(rest: list[str]) -> tuple[int, bool]:
    """Parse ``studio [port] [--open|-o] [--port|-p N]`` tokens inside ``v14 chat``."""
    port = 8765
    open_browser = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        low = tok.lower()
        if low in ("--open", "-o"):
            open_browser = True
            i += 1
        elif low in ("--port", "-p") and i + 1 < len(rest) and rest[i + 1].isdigit():
            port = int(rest[i + 1])
            i += 2
        elif low.startswith("--port=") and tok.split("=", 1)[1].isdigit():
            port = int(tok.split("=", 1)[1])
            i += 1
        elif tok.isdigit():
            port = int(tok)
            i += 1
        else:
            i += 1
    return port, open_browser


def _split_chat_tokens(text: str) -> list[str]:
    """Split interactive chat command line while preserving Windows backslashes and quoted spaces."""
    try:
        raw = shlex.split(text, posix=False)
    except ValueError:
        raw = text.split()
    tokens: list[str] = []
    for tok in raw:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            tokens.append(tok[1:-1])
        else:
            tokens.append(tok)
    return tokens


def _recovery_hint_block(key: str) -> str:
    """Return concrete local recovery guidance tailored to a failed chat action."""
    if key in ("omc-run", "compile", "simulate", "readback", "judge", "generate", "generate-free", "sync"):
        return (
            "建议修复入口（本地零费用，无需重调 AI 设计）：\n"
            "  1. 若提示缺少参数/路线映射（如 upExitX、firstRiserX 等）：输入 build-sysml 重新提取模型与出图，再按推荐执行 sync（或 confirm → generate）后重跑 omc-run；\n"
            "  2. 若需手动查看或修改参数：输入 studio --open 在工作台修改保存，再输入 sync 派生新版本；\n"
            "  3. 若需执行其他前置步骤或核查详情：输入 all 展开完整菜单，或输入 check-sources / status 查看定位信息。"
        )
    if key in ("build-sysml", "confirm", "review"):
        return (
            "建议修复入口：\n"
            "  - 输入 studio --open 检查或调整模型，或输入 inspect-design / status 查看详细缺项；\n"
            "  - 如确需让 AI 修订原草案，可输入 correct-design <修改意见>（收费，须确认）；输入 all 可展开完整菜单。"
        )
    return "提示：可输入 all 展开完整菜单，或输入 status 查看当前项目详情。"


def _format_action_error_with_recovery(key: str, title: str, exc: Exception) -> str:
    """Attach clear local zero-cost recovery entry points whenever a chat action raises."""
    return f"操作未能执行（{title}）：{exc}\n{_recovery_hint_block(key)}"


def _append_recovery_if_failed(key: str, text: str, status: str | None, *, ok_statuses: tuple[str, ...]) -> str:
    """Append recovery entry points when a chat action returns a structured non-PASS status."""
    if status in ok_statuses:
        return text
    return f"{text}\n\n{_recovery_hint_block(key)}"


def _capture_call(fn: Callable[[], Any]) -> tuple[Any, str]:
    buf = StringIO()
    with redirect_stdout(buf):
        res = fn()
    return res, buf.getvalue().strip()


class V14ChatShell:
    """V14 interactive Chinese numbered-menu shell integrating resident ``v14 studio`` control."""

    def __init__(
        self,
        project_dir: Path | str | None = None,
        *,
        input_fn: Callable[[str], str] | None = None,
        llm_caller: Any = None,
        projects_root: Path | None = None,
    ) -> None:
        if project_dir is not None:
            resolved = resolve_project_dir(project_dir)
            self.project_dir: Path | None = resolved.resolve() if resolved.exists() else Path(project_dir).resolve()
        else:
            self.project_dir = None
        self.studio_server: StudioServer | None = None
        self.input_fn = input_fn
        self.llm_caller = llm_caller
        self.projects_root = projects_root or PROJECTS
        self.show_all_menu: bool = False
        self._pending_paid_action: PipelineAction | None = None
        self._pending_paid_args: dict[str, Any] = {}

    def _ask(self, prompt: str) -> str | None:
        if self.input_fn is None:
            return None
        try:
            return self.input_fn(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            return None

    def _visible_menu_actions(self, state: ProjectPipelineState) -> tuple[list[PipelineAction], int]:
        """Return currently visible actions (compact stage-core by default; full list when ``show_all_menu``)."""
        all_actions = list(state.menu_actions)
        if self.show_all_menu or not all_actions:
            return all_actions, 0

        by_key = {a.key: a for a in all_actions}
        visible: list[PipelineAction] = []
        seen: set[str] = set()

        # Always keep [1] recommended_next at index 0
        first = all_actions[0]
        visible.append(first)
        seen.add(first.key)

        core_keys = _STAGE_CORE_KEYS.get(state.stage)
        if core_keys:
            for k in core_keys:
                act = by_key.get(k)
                if act is not None and act.available and k not in seen:
                    visible.append(act)
                    seen.add(k)
        else:
            for act in all_actions[1:]:
                if act.available and act.key not in seen:
                    visible.append(act)
                    seen.add(act.key)

        if "status" in by_key and "status" not in seen and by_key["status"].available:
            visible.append(by_key["status"])
            seen.add("status")

        hidden_count = max(0, len(all_actions) - len(visible))
        return visible, hidden_count

    def render_prompt(self, state: ProjectPipelineState | None = None) -> str:
        """Render a dynamic bottom input prompt telling the user the exact next keypress."""
        if self._pending_paid_action is not None:
            return f"\n请确认是否执行付费操作「{self._pending_paid_action.title}」[输入 yes 确认 / 其他取消]> "

        if self.project_dir is None or not self.project_dir.is_dir():
            projs = list_projects(self.projects_root)
            if projs:
                return "\nv14 [输入项目编号切换 / n 新建项目 / q 退出]> "
            return "\nv14 [输入 n 新建项目 / u <目录> 切换 / q 退出]> "

        eff_state = state if state is not None else inspect_project_state(self.project_dir)
        rec = eff_state.recommended_next
        if rec is None:
            return "\nv14 [输入编号 / all 展开全部 / m 刷新 / q 退出]> "
        if eff_state.stage == "verified_pass":
            ver = eff_state.active_version or "当前版"
            conc = str(eff_state.judge_summary.get("task_conclusion") or "完成")
            return (
                f"\n★ 【主流程已全部通过】当前项目已完成全部验证（{ver} · PASS · {conc}），无须继续推进！\n"
                "  可选操作：直接按 [回车] 查看详细报告 | 2 看图改数 | 3 诊断 | 4 追问 | 5 复开 | n 新建 | q 退出\n"
                "v14 [已全部通过 · 选编号 / all / n / q]> "
            )
        if eff_state.stage == "verified_needs_review":
            return (
                f"\n当前状态：本地仿真已完成但未达全部通过条件；直接按 [回车] 执行「{rec.title}（免费）」定位原因\n"
                "v14 [回车诊断 / 编号 / all / q]> "
            )
        if rec.is_paid:
            return (
                f"\n下一步：输入 1 并输入 yes 确认执行「{rec.title}（收费）」（直接回车不会扣费）\n"
                "v14 [输入 1 并确认 / 编号 / all / q]> "
            )
        return (
            f"\n下一步：直接按 [回车] 执行「{rec.title}（免费）」\n"
            "v14 [回车执行 / 编号 / all / q]> "
        )

    def render_menu(self) -> str:
        """Render the Chinese numbered menu strictly driven by ``v14_pipeline.inspect_project_state``."""
        lines: list[str] = ["", _MENU_HEADER]
        if self.studio_server is not None:
            st_proj = self.studio_server.session.project_dir.name
            if self.project_dir is not None and self.studio_server.session.project_dir != self.project_dir:
                studio_info = f"{self.studio_server.url}（服务项目：{st_proj}）"
            else:
                studio_info = self.studio_server.url
        else:
            studio_info = "未启动"

        if self.project_dir is None or not self.project_dir.is_dir():
            projs = list_projects(self.projects_root)
            lines.append(f"当前项目：未选择 | 常驻工作台：{studio_info}")
            if projs:
                lines.append("已有项目（输入编号直接切换，或输入 n 新建项目）：")
                for idx, p in enumerate(projs, 1):
                    lines.append(f"  [{idx}] 切换至项目：{p.name}")
            else:
                lines.append("当前 projects/ 目录尚无项目。")
            lines.append("快捷操作：[n] 新建项目 | [u <项目>] 切换项目 | [h] 命令帮助 | [q] 退出")
            return "\n".join(lines)

        state = inspect_project_state(self.project_dir)
        lines.append(f"当前项目：{state.project_name} | 阶段：{state.stage_label}")
        if state.backend_hint:
            lines.append(f"物理后端：{state.backend_hint} | 常驻工作台：{studio_info}")
        else:
            lines.append(f"常驻工作台：{studio_info}")

        if state.versions:
            vlist = " -> ".join(
                f"{v['version_id']}{'*' if v['version_id'] == state.active_version else ''}"
                for v in state.versions
            )
            dirty = "（已改图未 sync）" if state.dirty_unsynced else ""
            lines.append(f"版本列表：{vlist}{dirty}")

        b = state.budget or {}
        u = state.usage or {}
        if b.get("budget_source") == "missing":
            lines.append("共享预算：未授权（建议先执行授权，默认 US$2.00 / 40 次 / 72h）")
        else:
            lines.append(
                f"共享预算：状态={b.get('status')} | 请求 {u.get('requests_used', 0)}/{b.get('max_requests', '-')} | "
                f"估算费用 US${u.get('estimated_cost_usd', '0')} / US${b.get('max_cost_usd', '-')}"
            )
        if state.unresolved_slots:
            names = "、".join(s.get("rel_path") or s.get("name", "") for s in state.unresolved_slots)
            lines.append(f"【警告】未明回执阻断中：{names}（请先选 status 查看人工核对步骤）")
        visible, hidden_count = self._visible_menu_actions(state)
        if state.stage == "verified_pass":
            ver = state.active_version or "当前版"
            conc = str(state.judge_summary.get("task_conclusion") or "完成")
            timing = _format_judge_timing_brief(state.judge_summary)
            lines.extend(
                _format_standalone_highlight(
                    f"【全部验证已完成】{state.project_name}（{ver} · PASS · {conc} | {timing}）",
                    "主流程已全部通过，以下均为可选看图、复盘或调参操作。",
                )
            )
        elif state.stage == "verified_needs_review":
            ver = state.active_version or "当前版"
            lines.extend(
                _format_standalone_highlight(
                    f"【本地仿真已完成 · 待诊断】{state.project_name}（{ver}）",
                    "未达全部通过条件；建议先按回车运行 [1] 力学诊断定位原因。",
                )
            )
        elif state.stage == "needs_omc_run":
            ver = state.active_version or "model.mo"
            lines.extend(
                _format_standalone_highlight(
                    f"【仿真代码已生成】{ver} / model.mo 已就绪",
                    "直接按 [回车] 运行本地 OpenModelica 编译、仿真与判读（免费）。",
                )
            )
        elif state.stage == "needs_generate":
            lines.extend(
                _format_standalone_highlight(
                    "【方案锁定确认已完成】v1 基线已就绪",
                    "下一步生成 Modelica 仿真代码（generate）。",
                )
            )
        elif state.stage in _PRE_CONFIRM_STAGES and self.studio_server is None:
            studio_idx = next((i for i, act in enumerate(visible, 1) if act.key == "studio"), None)
            pick_hint = f"输入 {studio_idx} 或 studio --open" if studio_idx is not None else "输入 studio --open"
            if state.stage == "ready_to_confirm":
                hl_title = "【设计审阅已通过 · 待确认】四项安全体检全部通过"
            elif state.stage == "review_blocked":
                hl_title = "【审阅体检存在阻断项】请先处理后再确认"
            else:
                hl_title = "【出图已完成 · 待审阅看图】model.sysml 与四视图已就绪"
            lines.extend(
                _format_standalone_highlight(
                    hl_title,
                    f"看图提示：确认前建议{pick_hint} 打开工作台查看四视图，也可直接打开 preview.html。",
                )
            )
        lines.append("-------------------------------------------------------")
        for idx, act in enumerate(visible, 1):
            if idx == 1:
                badge = "★推荐 · 收费 · 须输入1并确认" if act.is_paid else "★推荐 · 免费 · 直接回车执行"
            else:
                badge = "收费" if act.is_paid else "免费"
            avail = "" if act.available else "（当前未就绪）"
            lines.append(f"  [{idx:>2}] [{badge}] {act.title}{avail}")
        if self.studio_server is not None:
            lines.append("  [ 0] [免费] 停止常驻本地工作台（studio-stop）")
        lines.append("-------------------------------------------------------")
        if self.show_all_menu:
            lines.append(f"当前已展开完整菜单（共 {len(visible)} 项；输入 all / a 可收起为当前阶段精简菜单）")
        elif hidden_count > 0:
            lines.append(f"已折叠 {hidden_count} 项非当前阶段/未就绪步骤（输入 all / a 可随时切换展开完整菜单）")
        toggle_hint = "[all/a] 收起菜单" if self.show_all_menu else "[all/a] 展开全部"
        lines.append(f"快捷操作：[回车] 执行推荐免费步 | {toggle_hint} | [n] 新建 | [u <项目>] 切换 | [m] 刷新 | [h] 帮助 | [q] 退出")
        return "\n".join(lines)

    def _confirm_paid_action(self, action: PipelineAction, extra_args: dict[str, Any] | None = None) -> tuple[bool, str]:
        """Enforce explicit confirmation before any paid DeepSeek API call."""
        prompt_text = (
            f"【付费操作确认】即将执行「{action.title}」（{action.cost_note}）。\n"
            f"  对应命令：{action.cli_command}\n"
            "  输入 yes / 确认 继续执行，输入其他任意内容取消（零调用）："
        )
        if self.input_fn is not None:
            ans = self._ask(prompt_text)
            if ans is not None and ans.lower() in _CONFIRM_YES:
                return True, ""
            return False, "已取消本次付费操作（未发起任何 API 调用）。"
        self._pending_paid_action = action
        self._pending_paid_args = dict(extra_args or {})
        return False, prompt_text

    def _execute_action(
        self,
        action: PipelineAction,
        *,
        skip_confirm: bool = False,
        extra_args: dict[str, Any] | None = None,
    ) -> str:
        if action.is_paid and not skip_confirm:
            ok, msg = self._confirm_paid_action(action, extra_args=extra_args)
            if not ok:
                return msg

        assert self.project_dir is not None
        pdir = self.project_dir
        key = action.key
        args_map = dict(extra_args or {})

        if self.input_fn is not None and key in _ACTION_RUNNING_HINTS:
            print(f"\n>>> 正在执行：{_ACTION_RUNNING_HINTS[key]}", flush=True)

        try:
            return self._dispatch_action(pdir, action, key, args_map)
        except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
            return _format_action_error_with_recovery(key, action.title, exc)

    def _dispatch_action(
        self,
        pdir: Path,
        action: PipelineAction,
        key: str,
        args_map: dict[str, Any],
    ) -> str:

        if key == "status":
            state = inspect_project_state(pdir)
            studio_info = self.studio_server.url if self.studio_server is not None else "未启动"
            return format_project_status_text(state) + f"\n常驻工作台：{studio_info}"

        if key == "read":
            _, out = _capture_call(lambda: prepare_input(pdir))
            body = out or "本地读表完成。"
            return f"{body}\n\n★ 【本地读表已完成】下一步：直接按 [回车] 执行打包与冲突体检（preview）\n"

        if key == "preview":
            def _do_prev():
                rec = prepare_input(pdir, show_next=False, show_notices=False)
                return prepare_preview(rec, TEMPLATE, FORM)

            rc, out = _capture_call(_do_prev)
            body = out or f"预览完成（返回码={rc}）。"
            banner = (
                "★ 【本地打包与冲突体检已完成】无冲突，可进入授权/设计"
                if rc == 0
                else "★ 【本地体检发现锁定值冲突】请核对规格表后重跑 preview"
            )
            return f"{body}\n\n{banner}\n"

        if key == "authorize":
            force_flag = bool(args_map.get("force", False))
            auth_ns = argparse.Namespace(
                model=None,
                requests=int(args_map.get("requests", DEFAULT_V14_REQUESTS)),
                repairs=int(args_map.get("repairs", DEFAULT_V14_REPAIRS_PER_ACTION)),
                single_input=600000,
                max_output=None,
                timeout=1800,
                fee=str(args_map.get("fee", DEFAULT_V14_FEE_USD)),
                hours=float(args_map.get("hours", DEFAULT_V14_HOURS)),
                parse_limit=6,
                compile_limit=6,
                simulate_limit=6,
                parse_timeout=180,
                compile_timeout=600,
                simulate_timeout=900,
                proposal=None,
                reason="通过 v14 chat 中文菜单由用户确认写入共享预算",
                approval_note="批准",
                yes=True,
                force=force_flag,
            )
            try:
                _, out = _capture_call(lambda: run_authorize(auth_ns, pdir))
                return f"{out}\n\n★ 【项目共享预算授权已完成】接下来可发起 AI 整车设计（design）\n"
            except ValueError as exc:
                return f"授权失败：{exc}"

        if key == "design":
            fixture_p = args_map.get("fixture")
            des_ns = argparse.Namespace(
                name=str(pdir),
                record=None,
                request=None,
                fixture=Path(fixture_p) if fixture_p else None,
                live=fixture_p is None,
                no_build_sysml=bool(args_map.get("no_build_sysml", False)),
                no_render=bool(args_map.get("no_render", False)),
            )
            rc, out = _capture_call(lambda: run_design_cli(des_ns))
            return out or f"design 执行完成（返回码={rc}）。"

        if key == "build-sysml":
            cand, _, _ = find_latest_design_draft(pdir)
            if cand is None:
                return f"未在 {pdir} 找到设计草案或确认设计 JSON，无法生成 model.sysml。"
            entries = load_project_entries(pdir)
            render_views = not bool(args_map.get("no_render", False))
            res = auto_build_sysml_from_draft(pdir, cand, entries, render_views=render_views)
            if args_map.get("as_json"):
                return json.dumps(res, ensure_ascii=False, indent=2)
            if res.get("built"):
                return format_diagram_ready_notice(
                    pdir,
                    rendered=bool(res.get("rendered", render_views)),
                    all_views_passed=res.get("all_views_passed"),
                    backend_hint=res.get("backend_hint"),
                    package_name=res.get("package_name"),
                )
            reasons = res.get("confirmation_reasons") or res.get("validation_errors") or [res.get("status", "unknown")]
            detail = "\n".join(f"  - {item}" for item in reasons)
            return f"未能生成 model.sysml 与四视图（状态={res.get('status')}）：\n{detail}\n\n{_recovery_hint_block('build-sysml')}"

        if key == "studio":
            port = int(args_map.get("port", 8765))
            open_browser = bool(args_map.get("open_browser", False))
            reused = (
                self.studio_server is not None
                and port != 0
                and self.studio_server.port == port
                and self.studio_server.session.project_dir == pdir
            )
            if not reused:
                if self.studio_server is not None:
                    self.studio_server.close()
                    self.studio_server = None
                if self.input_fn is not None:
                    print(f"正在启动常驻本地工作台（端口 {port}，首次启动需预热解析器，请稍候）...", flush=True)
                try:
                    self.studio_server = StudioServer(pdir, port=port)
                    self.studio_server.start_background()
                except OSError as exc:
                    self.studio_server = None
                    return f"启动常驻本地工作台失败（端口 {port} 可能已被占用，可输入 studio {port + 1} 换端口）：{exc}"
            msg = (
                f"常驻本地工作台已就绪：{self.studio_server.url}（项目：{pdir.name}）"
                if reused
                else (
                    f"常驻本地工作台已启动：{self.studio_server.url}"
                    f"（项目：{pdir.name}，解析器预热 {self.studio_server.session.parser_warmup_s:.2f}s）"
                )
            )
            if open_browser:
                try:
                    webbrowser.open(self.studio_server.url)
                    msg += f"\n已尝试在系统默认浏览器打开：{self.studio_server.url}（若未弹出请手动复制地址访问；输入 studio-stop 或 0 可停止）"
                except Exception as exc:
                    msg += f"\n自动打开浏览器失败（请手动访问 {self.studio_server.url}）：{exc}"
            else:
                msg += f"\n请在浏览器访问：{self.studio_server.url}（或输入 studio --open 自动打开浏览器；输入 studio-stop 或 0 可停止）"
            return msg

        if key == "review":
            rev_ns = argparse.Namespace(
                name=str(pdir),
                record=None,
                request=None,
                result=None,
                brief=True,
                as_json=False,
                studio=False,
                port=8765,
                open_browser=False,
            )
            rc, out = _capture_call(lambda: run_review_v14_cli(rev_ns))
            banner = (
                "★ 【设计审阅与四项安全体检已完成】全部阻断项通过，建议看图后确认 v1"
                if rc == 0
                else "★ 【设计审阅已完成】存在阻断项，请先打开工作台看图改数或发起 AI 修订"
            )
            return f"{out}\n\n{banner}\n"

        if key == "inspect-design":
            insp_ns = argparse.Namespace(
                name=str(pdir),
                record=None,
                request=None,
                result=None,
                summary=True,
                as_json=False,
                studio=False,
                port=8765,
                open_browser=False,
            )
            _, out = _capture_call(lambda: run_inspect_design_v14_cli(insp_ns))
            return out

        if key == "correct-design":
            issue_text = str(args_map.get("issue") or "").strip()
            if not issue_text and self.input_fn is not None:
                entered = self._ask("请输入本次修订/纠错意见 [留空默认「按缺项修正」]：")
                issue_text = entered if entered else "按缺项修正"
            if not issue_text:
                issue_text = "按缺项修正"
            cor_ns = argparse.Namespace(
                name=str(pdir),
                record=None,
                request=None,
                issue=issue_text,
                live=True,
                no_build_sysml=bool(args_map.get("no_build_sysml", False)),
                no_render=bool(args_map.get("no_render", False)),
            )
            rc, out = _capture_call(lambda: run_correct_design_cli(cor_ns))
            return out or f"correct-design 执行完成（返回码={rc}）。"

        if key == "confirm":
            res = confirm_v14_project(pdir)
            if res.get("status") == "CONFIRMED":
                return _format_confirm_done_banner(pdir, res)
            return _append_recovery_if_failed(
                "confirm",
                json.dumps(res, ensure_ascii=False, indent=2),
                res.get("status"),
                ok_statuses=("CONFIRMED",),
            )

        if key in ("generate", "generate-free"):
            free_generic = (key == "generate-free") or bool(args_map.get("free_generic_control", False))
            rw_ctrl = args_map.get("rewrite_control")
            res = generate_v14_modelica(
                pdir,
                rewrite_control=rw_ctrl,
                allow_wheel_only_fallback=free_generic,
                llm_caller=self.llm_caller,
            )
            raw_json = json.dumps(res, ensure_ascii=False, indent=2)
            if res.get("status") == "PASS":
                return f"{raw_json}\n\n{_format_generate_done_banner(pdir, res)}"
            return _append_recovery_if_failed(key, raw_json, res.get("status"), ok_statuses=("PASS",))

        if key == "sync":
            state = inspect_project_state(pdir)
            confirm_sw = bool(args_map.get("confirm_backend_switch", state.dirty_backend_switch_needed))
            rewrite_ctrl = bool(args_map.get("rewrite_control", state.dirty_requires_control_rewrite or state.dirty_backend_switch_needed))
            free_generic = bool(args_map.get("free_generic_control", False))
            res = sync_project(
                pdir,
                confirm_backend_switch=confirm_sw,
                rewrite_control=rewrite_ctrl,
                allow_wheel_only_fallback=free_generic,
                llm_caller=self.llm_caller,
            )
            res_dict = res.to_dict()
            raw_json = json.dumps(res_dict, ensure_ascii=False, indent=2)
            if res.status == "ok":
                return f"{raw_json}\n\n{_format_sync_done_banner(pdir, res_dict)}"
            return _append_recovery_if_failed("sync", raw_json, res.status, ok_statuses=("ok",))

        if key == "omc-run":
            res = run_v14_omc_pipeline(pdir)
            raw_json = json.dumps(res, ensure_ascii=False, indent=2)
            if res.get("status") == "PASS":
                return f"{raw_json}\n\n{_format_omc_done_banner(pdir, res)}"
            return _append_recovery_if_failed("omc-run", raw_json, res.get("status"), ok_statuses=("PASS",))

        if key == "judge-overlay":
            if not (pdir / "model.sysml").is_file():
                return "当前项目缺少 model.sysml。"
            ir = extract_ir(parse_sysml((pdir / "model.sysml").read_text(encoding="utf-8-sig")))
            jpath = pdir / "judge.json"
            overlay = evaluate_judge_overlay(ir, jpath if jpath.is_file() else None)
            parts: list[str] = []
            if jpath.is_file():
                parts.append(format_judge_brief(json.loads(jpath.read_text(encoding="utf-8")), project_name=pdir.name))
            parts.append(json.dumps(overlay.to_dict(), ensure_ascii=False, indent=2))
            parts.append(
                f"★ 【需求验证核对已完成】通过 {overlay.pass_count} 项 / 失败 {overlay.fail_count} 项 / 未测 {overlay.not_run_count} 项"
            )
            return "\n\n".join(parts)

        if key == "diagnose":
            try:
                res = run_v14_diagnose(
                    pdir,
                    version=args_map.get("version"),
                    best=bool(args_map.get("best", False)),
                    save=bool(args_map.get("save", False)),
                )
                return f"{res['brief_text']}\n\n★ 【定量力学诊断已完成】\n"
            except Exception as exc:
                return f"诊断失败：{exc}"

        if key == "follow-up":
            topic = str(args_map.get("topic") or "").strip()
            step = args_map.get("step")
            if not topic and self.input_fn is not None:
                entered = self._ask(f"请输入追问主题（{' / '.join(FOLLOW_UP_TOPICS)}）[默认 全程]：")
                topic = entered or "全程"
            if not topic:
                topic = "全程"
            try:
                res = run_v14_follow_up(
                    pdir,
                    topic=topic,
                    step=int(step) if step is not None else None,
                    version=args_map.get("version"),
                    best=bool(args_map.get("best", False)),
                )
                return f"{res['brief_text']}\n\n★ 【仿真轨迹追问已完成】主题：{topic}\n"
            except Exception as exc:
                return f"追问失败：{exc}"

        if key == "reopen":
            try:
                res = run_v14_reopen(
                    pdir,
                    version=args_map.get("version"),
                    best=bool(args_map.get("best", False)),
                )
                return f"{res['brief_text']}\n\n★ 【历史版本复开与证据链校验已完成】\n"
            except Exception as exc:
                return f"复开失败：{exc}"

        if key == "improve-control":
            try:
                res = run_v14_improve_control(
                    pdir,
                    max_rounds=int(args_map.get("max_rounds", DEFAULT_MAX_ROUNDS)),
                    no_primitives=bool(args_map.get("no_primitives", False)),
                    run_initial=bool(args_map.get("run_initial", False)),
                    refresh_views=not bool(args_map.get("no_render", False)),
                    llm_caller=self.llm_caller,
                )
                return f"{format_improve_control_brief(res)}\n\n★ 【受控控制闭环执行已完成】状态：{res.get('status')}\n"
            except Exception as exc:
                return f"控制闭环失败：{exc}"

        if key == "readback-drill":
            try:
                res = run_v14_readback_drill(pdir, version=args_map.get("version"))
                return json.dumps(res, ensure_ascii=False, indent=2)
            except Exception as exc:
                return f"读回故障演练失败：{exc}"

        return f"未实现的菜单动作：{key}"

    def _handle_new_project(self, rest: list[str]) -> str:
        name = rest[0] if rest else (self._ask("请输入新项目名称（普通文件夹名，如 四轮巡检_演示）：") or "")
        if not name:
            return "已取消建项（未提供项目名）。"
        preset_idx = 0
        if len(rest) >= 2 and rest[1].isdigit():
            preset_idx = max(0, min(len(PRESET_TEMPLATES) - 1, int(rest[1]) - 1))
        elif self.input_fn is not None:
            preset_lines = ["请选择初始规格表模板："]
            for i, p in enumerate(PRESET_TEMPLATES, 1):
                preset_lines.append(f"  [{i}] {p['label']}")
            ans = self._ask("\n".join(preset_lines) + "\n请输入模板编号 [默认 1]：")
            if ans and ans.isdigit():
                preset_idx = max(0, min(len(PRESET_TEMPLATES) - 1, int(ans) - 1))
        preset = PRESET_TEMPLATES[preset_idx]
        src_xlsx = Path(preset["xlsx"])
        need_text = ""
        if preset["need"] and Path(preset["need"]).is_file():
            need_text = Path(preset["need"]).read_text(encoding="utf-8-sig")
        try:
            target = (self.projects_root / name).resolve()
            if self.projects_root == PROJECTS:
                target = project_path(name)
            _, out = _capture_call(lambda: new_project(target, src_xlsx, need_text))
            self.project_dir = target.resolve()
            self.show_all_menu = False
            return out + f"\n已自动切换当前项目为：{self.project_dir.name}"
        except Exception as exc:
            return f"建项失败：{exc}"

    def handle_command(self, line: str) -> tuple[bool, str]:
        """Process one chat input (Enter, menu number, confirmation, or text command).

        Returns ``(keep_running, response_text)``.
        """
        text = line.strip()

        # 1. Resolve pending paid-action confirmation first
        if self._pending_paid_action is not None:
            act = self._pending_paid_action
            extra = dict(self._pending_paid_args)
            self._pending_paid_action = None
            self._pending_paid_args = {}
            if text.lower() in _CONFIRM_YES:
                return True, self._execute_action(act, skip_confirm=True, extra_args=extra)
            return True, "已取消本次付费操作（未发起任何 API 调用）。"

        # 2. Enter key: execute recommended next step ONLY if FREE; refuse if PAID!
        if not text:
            if self.project_dir is None or not self.project_dir.is_dir():
                return True, self.render_menu()
            state = inspect_project_state(self.project_dir)
            rec = state.recommended_next
            if rec is None:
                return True, self.render_menu()
            if rec.is_paid:
                return True, (
                    f"当前推荐步骤「{rec.title}」涉及付费 DeepSeek API 调用（{rec.cost_note}），"
                    "直接回车不会自动执行；请输入编号 1 并明确确认后再运行。"
                )
            return True, self._execute_action(rec, skip_confirm=True)

        # 3. Exit / help / menu refresh
        low = text.lower()
        if low in ("quit", "exit", "q", "退出"):
            self.close()
            return False, "已退出 V14 对话工作台。"
        if low in ("menu", "m", "菜单"):
            return True, self.render_menu()
        if low in ("all", "a", "全部", "完整菜单"):
            self.show_all_menu = not self.show_all_menu
            return True, self.render_menu()
        if low in ("help", "h", "帮助", "?"):
            return True, (
                "V14 中文编号菜单与快捷命令：\n"
                "  直接回车                执行 [1] 推荐步骤（仅限免费步骤；付费步骤不会自动执行）\n"
                "  1..N                    选择对应编号的菜单动作（付费动作须二次确认）\n"
                "  menu / m                显示当前项目中文编号菜单\n"
                "  all / a                 切换展开/收起完整菜单（显示或折叠未就绪后续步骤）\n"
                "  new [项目名] [模板号]   新建项目到 projects/<项目名>/\n"
                "  use <项目名或目录>      切换当前项目\n"
                "  authorize [--force]     写入共享预算（默认 US$2.00 / 40 次 / 每动作纠错 3 次 / 72h）\n"
                "  read / preview          本地读表 / 发给 AI 前本地打包与冲突体检\n"
                "  design / build-sysml    AI 整车设计(+自动出图) / 本地生成系统模型与四视图\n"
                "  studio [端口] [--open]  启动常驻本地工作台（加 --open 自动弹浏览器，如 studio --open）\n"
                "  studio-stop             停止当前后台工作台\n"
                "  review / inspect-design 在 model.sysml 导出设计上重跑全部四项审阅护栏\n"
                "  correct-design [意见]   以当前 SysML 为基准发起 AI 修订（含工作台修改清单与锁定值拦截）\n"
                "  confirm                 锁定 model.sysml + spec_audit.json 生成 versions/v1\n"
                "  generate [--free-generic-control | --rewrite-control]\n"
                "                          三档生成 model.mo（平面免费 / 纯轮子 AI 默认或免费通用 / 机构 AI）\n"
                "  sync [--confirm-backend-switch] [--rewrite-control] [--free-generic-control]\n"
                "                          数值级或结构级同步并派生 vN\n"
                "  omc-run / compile / simulate / readback / judge / judge-overlay\n"
                "                          本地 OpenModelica 编译仿真判读与需求验证回显\n"
                "  diagnose [--version vN] 只读定量力学诊断（平面 + 多体）\n"
                "  follow-up [主题] [级号] 只读轨迹追问（全程/上楼/下楼/可信度/高度差/活动机构/轮组）\n"
                "  reopen [--version vN]   只读复开并校验 SHA-256 证据链\n"
                "  improve-control [轮数]  有限轮控制闭环（最多 3 轮 · 硬瓶颈早停 · 防退步保留最佳轮）\n"
                "  readback-drill          可逆轨迹读回故障演练\n"
                "  check-sources / budget-status / status / quit"
            )

        # 4. Numbered menu selection
        if text.isdigit():
            idx = int(text)
            if idx == 0 and self.studio_server is not None:
                self.studio_server.close()
                self.studio_server = None
                return True, "已停止常驻本地工作台。"
            if self.project_dir is None or not self.project_dir.is_dir():
                projs = list_projects(self.projects_root)
                if 1 <= idx <= len(projs):
                    self.project_dir = projs[idx - 1].resolve()
                    self.show_all_menu = False
                    return True, f"已切换当前项目为：{self.project_dir.name}\n" + self.render_menu()
                return True, f"无效项目编号：{idx}（输入 menu 查看项目列表，或输入 new <项目名> 新建项目）"
            state = inspect_project_state(self.project_dir)
            visible, hidden_count = self._visible_menu_actions(state)
            if 1 <= idx <= len(visible):
                act = visible[idx - 1]
                return True, self._execute_action(act)
            if hidden_count > 0:
                return True, f"无效菜单编号：{idx}（当前精简菜单范围 1..{len(visible)}，输入 all 可展开全部 {len(state.menu_actions)} 项）"
            return True, f"无效菜单编号：{idx}（有效范围 1..{len(visible)}，输入 menu 刷新菜单）"

        # 5. Text command dispatch (100% compatible with existing direct commands)
        parts = _split_chat_tokens(text)
        if not parts:
            return True, self.render_menu()
        cmd = parts[0].lower()
        rest = parts[1:]

        if cmd in ("new", "n"):
            return True, self._handle_new_project(rest)

        if cmd in ("use", "u"):
            target_raw = rest[0] if rest else (self._ask("请输入项目名或目录路径：") or "")
            if not target_raw:
                return True, "用法：use <项目名或目录>"
            cand = self.projects_root / target_raw
            if cand.is_dir():
                p = cand.resolve()
            else:
                p = resolve_project_dir(target_raw).resolve()
            if not p.is_dir():
                return True, f"未找到目录：{p}"
            self.project_dir = p
            self.show_all_menu = False
            return True, f"已切换当前项目为：{self.project_dir}"

        if cmd == "studio-stop":
            if self.studio_server is None:
                return True, "当前没有运行中的工作台。"
            self.studio_server.close()
            self.studio_server = None
            return True, "已停止常驻本地工作台。"

        if cmd == "status":
            studio_info = self.studio_server.url if self.studio_server is not None else "未启动"
            if self.project_dir is None:
                return True, f"当前项目：未选择 | 常驻工作台：{studio_info}"
            state = inspect_project_state(self.project_dir)
            return True, format_project_status_text(state) + f"\n常驻工作台：{studio_info}"

        if self.project_dir is None:
            if rest and cmd == "studio":
                proj_idx = None
                i = 0
                while i < len(rest):
                    if rest[i].lower() in ("--port", "-p"):
                        i += 2
                        continue
                    if rest[i].startswith("-"):
                        i += 1
                        continue
                    proj_idx = i
                    break
                if proj_idx is None:
                    return True, "尚未选择项目目录，请先输入：use <项目名或目录> 或 new <项目名>"
                self.project_dir = resolve_project_dir(rest[proj_idx]).resolve()
                rest = rest[:proj_idx] + rest[proj_idx + 1:]
            else:
                return True, "尚未选择项目目录，请先输入：use <项目名或目录> 或 new <项目名>"

        if cmd == "studio":
            port, open_browser = _parse_studio_chat_args(rest)
            return True, self._execute_action(
                PipelineAction(key="studio", title="打开工作台看图与受控改数（studio）", cli_command="studio", is_paid=False),
                skip_confirm=True,
                extra_args={"port": port, "open_browser": open_browser},
            )

        if cmd in ("read", "preview", "build-sysml", "review", "inspect-design", "confirm", "omc-run", "judge-overlay"):
            extra: dict[str, Any] = {}
            if "--no-render" in rest:
                extra["no_render"] = True
            if "--json" in rest:
                extra["as_json"] = True
            return True, self._execute_action(
                PipelineAction(key=cmd, title=cmd, cli_command=cmd, is_paid=False),
                skip_confirm=True,
                extra_args=extra,
            )

        if cmd == "authorize":
            return True, self._execute_action(
                PipelineAction(key="authorize", title="设置共享预算授权", cli_command="authorize", is_paid=False),
                skip_confirm=True,
                extra_args={"force": "--force" in rest},
            )

        if cmd == "design":
            return True, self._execute_action(
                PipelineAction(
                    key="design",
                    title="AI 首次整车设计 + 自动出图",
                    cli_command=f'design "{self.project_dir.name}" --live',
                    is_paid=True,
                    cost_note="收费（DeepSeek API）",
                ),
            )

        if cmd == "correct-design":
            issue_str = " ".join(rest).strip()
            return True, self._execute_action(
                PipelineAction(
                    key="correct-design",
                    title="AI 修订整车设计",
                    cli_command=f'correct-design "{self.project_dir.name}"',
                    is_paid=True,
                    cost_note="收费（DeepSeek API）",
                ),
                extra_args={"issue": issue_str} if issue_str else None,
            )

        if cmd == "generate":
            free_gen = ("--free-generic-control" in rest) or ("--allow-wheel-only-fallback" in rest)
            force_ai = ("--rewrite-control" in rest) or ("--ai-control" in rest)
            no_rw = "--no-rewrite-control" in rest
            rw_val: bool | None = True if force_ai else (False if no_rw else None)
            state = inspect_project_state(self.project_dir)
            tier_paid = bool(state.generate_tier.get("default_paid", False))
            will_pay = (not free_gen) and (force_ai or (rw_val is None and tier_paid))
            if will_pay:
                return True, self._execute_action(
                    PipelineAction(
                        key="generate",
                        title="由 AI 按用户控制策略生成 Modelica",
                        cli_command=f'generate "{self.project_dir.name}"',
                        is_paid=True,
                        cost_note="收费（DeepSeek API）",
                    ),
                    extra_args={"rewrite_control": rw_val, "free_generic_control": free_gen},
                )
            if self.input_fn is not None:
                hint_key = "generate-free" if free_gen else "generate"
                print(f"\n>>> 正在执行：{_ACTION_RUNNING_HINTS[hint_key]}", flush=True)
            res = generate_v14_modelica(
                self.project_dir,
                rewrite_control=rw_val,
                allow_wheel_only_fallback=free_gen,
                llm_caller=self.llm_caller,
            )
            raw_json = json.dumps(res, ensure_ascii=False, indent=2)
            if res.get("status") == "PASS":
                return True, f"{raw_json}\n\n{_format_generate_done_banner(self.project_dir, res)}"
            return True, _append_recovery_if_failed("generate", raw_json, res.get("status"), ok_statuses=("PASS",))

        if cmd == "sync":
            confirm_sw = "--confirm-backend-switch" in rest
            rewrite_ctrl = "--rewrite-control" in rest
            free_gen = ("--free-generic-control" in rest) or ("--allow-wheel-only-fallback" in rest)
            if rewrite_ctrl:
                return True, self._execute_action(
                    PipelineAction(
                        key="sync",
                        title="结构级同步并由 AI 重写控制区段",
                        cli_command=f'sync "{self.project_dir.name}" --rewrite-control',
                        is_paid=True,
                        cost_note="收费（DeepSeek API）",
                    ),
                    extra_args={
                        "confirm_backend_switch": confirm_sw,
                        "rewrite_control": True,
                        "free_generic_control": free_gen,
                    },
                )
            if self.input_fn is not None:
                print(f"\n>>> 正在执行：{_ACTION_RUNNING_HINTS['sync']}", flush=True)
            res = sync_project(
                self.project_dir,
                confirm_backend_switch=confirm_sw,
                rewrite_control=False,
                allow_wheel_only_fallback=free_gen,
                llm_caller=self.llm_caller,
            )
            res_dict = res.to_dict()
            raw_json = json.dumps(res_dict, ensure_ascii=False, indent=2)
            if res.status == "ok":
                return True, f"{raw_json}\n\n{_format_sync_done_banner(self.project_dir, res_dict)}"
            return True, _append_recovery_if_failed("sync", raw_json, res.status, ok_statuses=("ok",))

        if cmd == "compile":
            try:
                res = run_v14_compile(self.project_dir)
                return True, _append_recovery_if_failed(
                    "compile",
                    json.dumps(res, ensure_ascii=False, indent=2),
                    res.get("status"),
                    ok_statuses=("PASS",),
                )
            except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
                return True, _format_action_error_with_recovery("compile", "compile", exc)

        if cmd == "simulate":
            try:
                res = run_v14_simulate(self.project_dir)
                return True, _append_recovery_if_failed(
                    "simulate",
                    json.dumps(res, ensure_ascii=False, indent=2),
                    res.get("status"),
                    ok_statuses=("PASS",),
                )
            except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
                return True, _format_action_error_with_recovery("simulate", "simulate", exc)

        if cmd == "readback":
            try:
                res = run_v14_readback(self.project_dir)
                return True, _append_recovery_if_failed(
                    "readback",
                    json.dumps(res, ensure_ascii=False, indent=2),
                    res.get("status"),
                    ok_statuses=("PASS",),
                )
            except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
                return True, _format_action_error_with_recovery("readback", "readback", exc)

        if cmd == "judge":
            try:
                rep = run_v14_judge(self.project_dir)
                out_txt = format_judge_brief(rep, project_name=self.project_dir.name) if "--brief" in rest else json.dumps(rep, ensure_ascii=False, indent=2)
                return True, _append_recovery_if_failed(
                    "judge",
                    out_txt,
                    rep.get("analysis_status"),
                    ok_statuses=("PASS",),
                )
            except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
                return True, _format_action_error_with_recovery("judge", "judge", exc)

        if cmd == "budget-status":
            sysml_sha = None
            if (self.project_dir / "model.sysml").is_file():
                from hashlib import sha256

                sysml_sha = sha256((self.project_dir / "model.sysml").read_bytes()).hexdigest()
            res = inspect_shared_budget(self.project_dir, current_sysml_sha256=sysml_sha)
            out = {k: v for k, v in res.items() if k != "budget"}
            return True, json.dumps(out, ensure_ascii=False, indent=2)

        if cmd == "check-sources":
            res = check_v14_sources(self.project_dir)
            return True, json.dumps(res, ensure_ascii=False, indent=2)

        if cmd == "diagnose":
            extra_d: dict[str, Any] = {"best": "--best" in rest, "save": "--save" in rest}
            if "--version" in rest:
                vi = rest.index("--version")
                if vi + 1 < len(rest):
                    extra_d["version"] = rest[vi + 1]
            return True, self._execute_action(
                PipelineAction(key="diagnose", title="只读定量力学诊断", cli_command="diagnose", is_paid=False),
                skip_confirm=True,
                extra_args=extra_d,
            )

        if cmd == "follow-up":
            extra_f: dict[str, Any] = {"best": "--best" in rest}
            pos_tokens: list[str] = []
            i = 0
            while i < len(rest):
                tok = rest[i]
                if tok == "--topic" and i + 1 < len(rest):
                    extra_f["topic"] = rest[i + 1]
                    i += 2
                elif tok == "--step" and i + 1 < len(rest) and rest[i + 1].isdigit():
                    extra_f["step"] = int(rest[i + 1])
                    i += 2
                elif tok == "--version" and i + 1 < len(rest):
                    extra_f["version"] = rest[i + 1]
                    i += 2
                elif tok in ("--brief", "--best"):
                    i += 1
                else:
                    pos_tokens.append(tok)
                    i += 1
            if "topic" not in extra_f and pos_tokens:
                extra_f["topic"] = pos_tokens[0]
            if "step" not in extra_f and len(pos_tokens) >= 2 and pos_tokens[1].isdigit():
                extra_f["step"] = int(pos_tokens[1])
            return True, self._execute_action(
                PipelineAction(key="follow-up", title="只读轨迹追问", cli_command="follow-up", is_paid=False),
                skip_confirm=True,
                extra_args=extra_f,
            )

        if cmd == "reopen":
            extra_r: dict[str, Any] = {"best": "--best" in rest}
            if "--version" in rest:
                vi = rest.index("--version")
                if vi + 1 < len(rest):
                    extra_r["version"] = rest[vi + 1]
            return True, self._execute_action(
                PipelineAction(key="reopen", title="只读复开版本", cli_command="reopen", is_paid=False),
                skip_confirm=True,
                extra_args=extra_r,
            )

        if cmd == "improve-control":
            extra_ic: dict[str, Any] = {
                "no_primitives": "--no-primitives" in rest,
                "run_initial": "--run-initial" in rest,
                "no_render": "--no-render" in rest,
            }
            if "--max-rounds" in rest:
                mi = rest.index("--max-rounds")
                if mi + 1 < len(rest) and rest[mi + 1].isdigit():
                    extra_ic["max_rounds"] = int(rest[mi + 1])
            elif rest and rest[0].isdigit():
                extra_ic["max_rounds"] = int(rest[0])
            return True, self._execute_action(
                PipelineAction(
                    key="improve-control",
                    title="受控有限轮控制闭环优化（最多 3 轮）",
                    cli_command=f'improve-control "{self.project_dir.name}"',
                    is_paid=True,
                    cost_note="收费（DeepSeek API · 硬瓶颈 0 轮早停 · 防退步）",
                ),
                extra_args=extra_ic,
            )

        if cmd == "readback-drill":
            extra_rd: dict[str, Any] = {}
            if "--version" in rest:
                vi = rest.index("--version")
                if vi + 1 < len(rest):
                    extra_rd["version"] = rest[vi + 1]
            return True, self._execute_action(
                PipelineAction(key="readback-drill", title="可逆轨迹读回故障演练", cli_command="readback-drill", is_paid=False),
                skip_confirm=True,
                extra_args=extra_rd,
            )

        return True, f"未识别命令：{cmd}（输入 menu 查看中文编号菜单，输入 help 查看命令）"

    def close(self) -> None:
        if self.studio_server is not None:
            self.studio_server.close()
            self.studio_server = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="v14 chat", description="V14 中文编号菜单交互工作台（集成常驻工作台 studio）。")
    parser.add_argument("project_dir", nargs="?", default=None, help="可选初始项目名或目录路径")
    args = parser.parse_args(argv)

    shell = V14ChatShell(args.project_dir, input_fn=input)
    print(shell.render_menu(), flush=True)
    try:
        while True:
            try:
                line = input(shell.render_prompt())
            except (EOFError, KeyboardInterrupt):
                break
            keep, out = shell.handle_command(line)
            if out:
                print(out, flush=True)
            if not keep:
                break
            if (
                line.strip().lower() not in ("menu", "m", "菜单", "all", "a", "全部", "完整菜单", "help", "h", "帮助", "?")
                and _MENU_HEADER not in (out or "")
            ):
                print(shell.render_menu(), flush=True)
    finally:
        shell.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
