"""High-readability, V14-aligned 7-step PowerShell interactive shell for ``multirotor_uav``.

UX invariants (ZERO ``import v14_*`` isolation preserved):
- Aligned 7-step main pipeline mirroring V14's proven engineering rhythm:
  ``1.读表 -> 2.快筛 -> 3.正本SysML -> 4.确认&装配.mo -> 5.OMC真仿真 -> 6.判读诊断 -> 7.导出``;
- Real OpenModelica (``omc``) is the default authoritative simulation backend whenever
  ``omc.exe`` is executable on the host; fast Python ``rk4`` preview remains explicitly
  available (``7 rk4`` / ``run rk4``) without falsely marking Step 5 complete when OMC
  is available;
- Compact Result-Card-first interaction: after each action prints a 1-line horizontal
  stepper + Chinese engineering result card + 2-line next-step footer instead of
  re-flooding a 25-line menu wall;
- Native Windows PowerShell ANSI color hierarchy (auto-disabled off-TTY / ``NO_COLOR``);
- Numbered interactive file opener ``[o]`` (including ``model.mo`` for OMEdit independent
  verification), quick command cheat sheet ``[h]``, clean finish-line screen (hiding
  redundant ``[run]``), safe cross-step auto-prerequisite fulfillment, in-process Studio
  ``[s]``, numbered kit/battery picker ``[5]``, diff preview ``[6]``, and paid gate ``[11]``;
- Preserves all canonical numeric shortcuts ``1..12``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, Callable
import webbrowser

from mbse_core.runtime.budget import DEFAULT_MAX_INPUT_TOKENS_PER_REQ, inspect_budget
from mbse_core.runtime.llm_client import DEFAULT_MAX_TOKENS, OpenAICompatibleLlmClient
from mbse_core.runtime.omc_runner import find_omc_executable
from mbse_core.studio.adapter import GenericSysmlStudioAdapter
from mbse_core.studio.server import GenericStudioServer, StudioLockError
from mbse_core.sysml.parser import is_parser_warmed

from .catalog import load_catalog
from .derivation import derive_from_spec
from .interactive_propose import PROPOSE_TRACE_FILENAME

if TYPE_CHECKING:
    from .pack import MultirotorUavPack

_HEADER_BAR = "━" * 68
_DIVIDER_BAR = "─" * 68
_HIGHLIGHT_BAR = "*" * 62


@lru_cache(maxsize=1)
def _detect_omc_executable_ready() -> bool:
    """Return True iff local OpenModelica ``omc`` exists and can actually be executed."""
    exe = find_omc_executable()
    if exe is None or not exe.is_file():
        return False
    try:
        proc = subprocess.run(
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False
    except subprocess.TimeoutExpired:
        return False


def _enable_windows_ansi() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if not (mode.value & 0x0004):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        return True
    except Exception:
        return False


class _TermStyle:
    """Lightweight ANSI styling that degrades cleanly to plain UTF-8 text off-TTY."""

    def __init__(self, enabled: bool | None = None) -> None:
        self._explicit = enabled
        if enabled is True or (enabled is None and self._is_tty()):
            _enable_windows_ansi()

    @staticmethod
    def _is_tty() -> bool:
        if os.environ.get("NO_COLOR"):
            return False
        try:
            return bool(sys.stdout.isatty())
        except Exception:
            return False

    @property
    def active(self) -> bool:
        if self._explicit is not None:
            return self._explicit
        return self._is_tty()

    def _wrap(self, code: str, text: str) -> str:
        if not self.active or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def title(self, text: str) -> str:
        return self._wrap("1;96", text)

    def accent(self, text: str) -> str:
        return self._wrap("1;36", text)

    def ok(self, text: str) -> str:
        return self._wrap("1;32", text)

    def warn(self, text: str) -> str:
        return self._wrap("1;33", text)

    def err(self, text: str) -> str:
        return self._wrap("1;31", text)

    def dim(self, text: str) -> str:
        return self._wrap("90", text)

    def bold(self, text: str) -> str:
        return self._wrap("1", text)


def _clear_terminal_screen() -> None:
    try:
        if sys.stdout.isatty():
            if os.name == "nt":
                os.system("cls")
            else:
                print("\x1b[2J\x1b[H", end="", flush=True)
    except Exception:
        pass


def _default_open_path(path: Path) -> None:
    if hasattr(os, "startfile"):
        os.startfile(str(path))  # type: ignore[attr-defined]
        return
    raise OSError(f"当前系统不支持默认程序打开：{path}")


@dataclass(frozen=True)
class _MenuAction:
    key: str
    title: str
    group: str
    is_paid: bool = False


_ALL_ACTIONS: tuple[_MenuAction, ...] = (
    _MenuAction("1", "查看项目状态与当前配置", "需求与模型正本"),
    _MenuAction("2", "读取 12 格任务简表", "需求与模型正本"),
    _MenuAction("3", "0 费用前置快筛与接口体检", "需求与模型正本"),
    _MenuAction("4", "生成/重建规范正本 model.sysml", "需求与模型正本"),
    _MenuAction("s", "启动/停止浏览器 Studio 工作台（四视图与交互调参）", "工作台与受控演进"),
    _MenuAction("5", "切换动力套件/电池或四/六旋翼（编号选配）", "工作台与受控演进"),
    _MenuAction("6", "导入外部真件单机 IDS 覆写（先看 diff 再确认）", "工作台与受控演进"),
    _MenuAction("c", "方案锁定确认并装配生成 model.mo", "仿真验证与交付"),
    _MenuAction("7", "运行 4 工况动态仿真（本机 OMC 就绪时默认真 OpenModelica）", "仿真验证与交付"),
    _MenuAction("8", "查看 R1–R8 定量判读与物理诊断", "仿真验证与交付"),
    _MenuAction("9", "导出交付件（5-Sheet Excel / SQLite / 离线四视图）", "仿真验证与交付"),
    _MenuAction("10", "自定义预算授权与余额查看", "在线 LLM 与预算"),
    _MenuAction("11", "一键召唤 LLM 自由选型提案（先出图待确认）/ 自主修复闭环", "在线 LLM 与预算", is_paid=True),
    _MenuAction("12", "人工保守结算未明预算槽位", "在线 LLM 与预算"),
)
_ACTION_BY_KEY: dict[str, _MenuAction] = {a.key: a for a in _ALL_ACTIONS}
_GROUP_ORDER: tuple[str, ...] = (
    "需求与模型正本",
    "工作台与受控演进",
    "仿真验证与交付",
    "在线 LLM 与预算",
)


@dataclass
class _UavShellState:
    stage: str
    stage_label: str
    highlight_title: str
    highlight_sub: str
    recommended_key: str | None
    visible_keys: list[str]
    current_version: str
    versions: list[str]
    config_summary: str
    budget_line: str
    unresolved_slots: list[str] = field(default_factory=list)
    has_spec: bool = False
    preflight_done: bool = False
    has_sysml: bool = False
    assembled_current: bool = False
    judge_current: bool = False
    sim_verified: bool = False
    rk4_preview_only: bool = False
    judge_verdict: str | None = None
    judge_backend: str = ""
    judge_reviewed: bool = False
    has_exports: bool = False


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _sha256_file_safe(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _pin_recommended_first(keys: list[str], rec: str | None) -> list[str]:
    ordered: list[str] = []
    if rec and rec in _ACTION_BY_KEY:
        ordered.append(rec)
    for k in keys:
        if k in _ACTION_BY_KEY and k not in ordered:
            ordered.append(k)
    return ordered


def _format_preflight_issues(pf: Any) -> list[str]:
    out: list[str] = []
    for issue in getattr(pf, "issues", ()) or ():
        if isinstance(issue, str):
            text = issue.strip()
            if text:
                out.append(f"  - {text}")
        elif isinstance(issue, dict):
            code = str(issue.get("code") or issue.get("severity") or "").strip()
            msg = str(issue.get("message") or "").strip()
            if msg:
                out.append(f"  - [{code}] {msg}" if code else f"  - {msg}")
        else:
            code = str(getattr(issue, "code", "") or getattr(issue, "severity", "") or "").strip()
            msg = str(getattr(issue, "message", "") or "").strip()
            if msg:
                out.append(f"  - [{code}] {msg}" if code else f"  - {msg}")
    return out


class MultirotorChatShell:
    """V14-aligned 7-step PowerShell interactive shell forwarding all operations to ``MultirotorUavPack``."""

    def __init__(
        self,
        pack: MultirotorUavPack,
        project_dir: Path,
        *,
        input_fn: Callable[[str], str] = input,
        show_all_menu: bool = False,
        color: bool | None = None,
        open_fn: Callable[[Path], None] | None = None,
        default_backend: str | None = None,
        llm_client: OpenAICompatibleLlmClient | None = None,
        browser_open_fn: Callable[[str], Any] | None = None,
        auto_open_browser: bool | None = None,
    ) -> None:
        self.pack = pack
        self.project_dir = Path(project_dir).resolve()
        self.input_fn = input_fn
        self.show_all_menu = bool(show_all_menu)
        self.style = _TermStyle(enabled=color)
        self._open_fn = open_fn if open_fn is not None else _default_open_path
        if default_backend is not None:
            self.default_backend = "omc" if str(default_backend).strip().lower() == "omc" else "rk4"
        else:
            self.default_backend = "omc" if _detect_omc_executable_ready() else "rk4"
        self._llm_client = llm_client
        self._browser_open_fn = browser_open_fn
        self._auto_open_browser = auto_open_browser
        self.studio_server: GenericStudioServer | None = None
        self._preflight_passed_in_session: bool = False
        self._preflight_blocked_in_session: bool = False
        self._reviewed_judge_sha: str = ""

    @property
    def prompt_text(self) -> str:
        raw = f"uav[{self.project_dir.name}]> "
        return self.style.accent(raw) if self.style.active else raw

    @property
    def _sim_engine_label(self) -> str:
        return "OpenModelica" if self.default_backend == "omc" else "RK4"

    def _inspect_state(self) -> _UavShellState:
        pdir = self.project_dir
        proj_json = _read_json_safe(pdir / "project.json") or {}
        meta = proj_json.get("metadata") if isinstance(proj_json.get("metadata"), dict) else {}
        current_version = str(meta.get("current_version") or "").strip()

        versions_dir = pdir / "versions"
        versions: list[str] = []
        if versions_dir.is_dir():
            raw_vs = [d.name for d in versions_dir.iterdir() if d.is_dir() and d.name.startswith("v")]
            versions = sorted(
                raw_vs,
                key=lambda s: (0, int(s[1:])) if s[1:].isdigit() else (1, s),
            )
        if not current_version and versions:
            current_version = versions[-1]

        spec_rec = _read_json_safe(pdir / "spec_record.json")
        has_spec = spec_rec is not None
        spec_dict = spec_rec.get("spec") if isinstance(spec_rec, dict) and isinstance(spec_rec.get("spec"), dict) else {}
        b_unspecified = bool(spec_rec.get("b_section_unspecified")) if isinstance(spec_rec, dict) else False

        sysml_path = pdir / "model.sysml"
        has_sysml = sysml_path.is_file()
        sysml_sha = _sha256_file_safe(sysml_path) if has_sysml else ""

        confirm_data = _read_json_safe(pdir / "confirm_receipt.json")
        confirm_current = (
            confirm_data is not None
            and has_sysml
            and (not sysml_sha or str(confirm_data.get("sysml_sha256") or "") == sysml_sha)
        )
        manifest_data = _read_json_safe(pdir / "manifest.json")
        manifest_current = (
            (pdir / "model.mo").is_file()
            and manifest_data is not None
            and has_sysml
            and (not sysml_sha or str(manifest_data.get("sysml_sha256") or "") == sysml_sha)
        )
        assembled_current = confirm_current and manifest_current

        judge_data = _read_json_safe(pdir / "judge.json")
        judge_current = (
            judge_data is not None
            and has_sysml
            and (not sysml_sha or str(judge_data.get("model_sha256") or "") == sysml_sha)
        )
        judge_verdict = str(judge_data.get("verdict") or "").upper() if judge_current else None
        judge_backend = str(judge_data.get("backend") or "rk4").lower() if judge_current else ""

        # Authoritative simulation check: when host OMC is available, rk4 alone is preview-only
        rk4_preview_only = bool(judge_current and self.default_backend == "omc" and judge_backend != "omc")
        sim_verified = bool(judge_current and not rk4_preview_only)

        # Config summary (zero SysML re-parse cost)
        config_summary = "待读取 12 格简表"
        if judge_current and isinstance(judge_data, dict):
            ds = (judge_data.get("details") or {}).get("derived_summary") or {}
            if ds.get("kit_id") and ds.get("battery_id"):
                rcfg = ds.get("rotor_config") or "X4"
                mass = ds.get("m_total_kg")
                twr = ds.get("twr_static")
                mass_s = f"，总重 {float(mass):.3f} kg" if isinstance(mass, (int, float)) else ""
                twr_s = f"，推重比 {float(twr):.2f}" if isinstance(twr, (int, float)) else ""
                config_summary = f"{rcfg} / {ds['kit_id']} / {ds['battery_id']}{mass_s}{twr_s}"
        elif has_sysml and versions:
            vmeta = _read_json_safe(versions_dir / (current_version or versions[-1]) / "version_meta.json") or {}
            cur = vmeta.get("current") if isinstance(vmeta.get("current"), dict) else {}
            if cur.get("kit_id") and cur.get("battery_id"):
                config_summary = f"{cur.get('rotor_config', 'X4')} / {cur['kit_id']} / {cur['battery_id']}"
            elif spec_dict.get("kit_id") and spec_dict.get("battery_id"):
                config_summary = f"{spec_dict.get('rotor_config', 'X4')} / {spec_dict['kit_id']} / {spec_dict['battery_id']}"
            else:
                config_summary = "已生成 model.sysml（输 1 查看精确推导）"
        elif has_spec:
            if b_unspecified:
                config_summary = "B 区留空（等待 LLM 自由选型或手动补充配件）"
            else:
                config_summary = (
                    f"{spec_dict.get('rotor_config') or 'X4'} / "
                    f"{spec_dict.get('kit_id') or '-'} / {spec_dict.get('battery_id') or '-'}"
                )

        # Shared budget summary
        budget_res = inspect_budget(pdir, auto_release_unsent=False)
        unresolved = [str(s.get("rel_path") or s.get("name") or "") for s in budget_res.unresolved_slots]
        if budget_res.status == "budget_authorization_required" and budget_res.max_requests == 0:
            budget_line = (
                f"未授权（离线步骤全程 US$0.00；输 [11] 单次确认自动补齐 US$5.00/20次 安全上限，"
                f"输出 Token 按官方最大 {DEFAULT_MAX_TOKENS} 放开，仅以金额与次数为护栏）"
            )
        else:
            max_out_tok = int(budget_res.max_output_tokens_per_req or DEFAULT_MAX_TOKENS)
            if max_out_tok < DEFAULT_MAX_TOKENS:
                tok_note = f"⚠ 当前输出上限 {max_out_tok} < 官方最大 {DEFAULT_MAX_TOKENS}（建议选 [10] 重授权放开）"
            else:
                tok_note = f"输出 Token 按官方最大 {max_out_tok} 放开，仅以金额与次数为护栏"
            budget_line = (
                f"状态={budget_res.status} | 请求 {budget_res.requests_used}/{budget_res.max_requests} | "
                f"已用 US${budget_res.spent_cost_usd} / US${budget_res.max_cost_usd} | {tok_note}"
            )

        has_exports = (pdir / "单机IDS交付表.xlsx").is_file() and (pdir / "eids_export.sqlite").is_file()
        preflight_done = bool(self._preflight_passed_in_session or has_sysml)
        judge_reviewed = bool(
            sim_verified and (
                (sysml_sha and self._reviewed_judge_sha == sysml_sha)
                or (judge_verdict == "PASS" and has_exports)
            )
        )
        eng = self._sim_engine_label

        # Determine 7-step V14-aligned stage, highlight box, recommended free step & compact visible menu
        if not has_spec and not has_sysml:
            stage = "needs_read"
            stage_label = "刚新建 · 待读取 12 格任务简表"
            highlight_title = "【项目已就绪 · 下一步：读取 12 格任务简表】"
            highlight_sub = (
                f"可先输 o 4 打开填写/编辑 {pdir.name}/无人机任务简表.xlsx 并保存，然后按 [回车] 执行 [2]（已有完整草图也可输 run 一键跑完全程）。"
            )
            rec: str | None = "2"
            visible = _pin_recommended_first(["2", "1", "10", "11"], rec)
        elif not has_sysml:
            if b_unspecified:
                if not self._preflight_passed_in_session:
                    stage = "needs_llm_selection"
                    stage_label = "已读简表（B 区留空 · 待快筛确认可行）"
                    highlight_title = "【简表已读取 · B 区留空（交由 LLM 从零自由选型配机）】"
                    highlight_sub = (
                        "按 [回车] 执行 [3] 0 费用全菜单可行域快筛（免费），随后输 [11] 由 LLM 完善方案、建正本并自动打开可修改网页 Studio 出图待确认。"
                    )
                    rec = "3"
                    visible = _pin_recommended_first(["3", "11", "2", "10", "1"], rec)
                else:
                    stage = "ready_for_llm_selection"
                    stage_label = "快筛通过（B 区留空 · 就绪待 LLM 从零选型）"
                    highlight_title = "【全菜单可行域快筛 PASS · B 区留空，可直接召唤 LLM 从零选型出图】"
                    highlight_sub = (
                        "★ 推荐：输 11 单次确认即可让 LLM 完善方案、写回简表、建正本 model.sysml 并自动打开可修改网页 Studio 出图"
                        "（不自动确认/装配/仿真；高级用户输 11 auto 可一步全自动跑完）；\n"
                        "  或输 o 4 在简表 B 区填写初始草图后再输 2 重读。"
                    )
                    rec = None
                    visible = _pin_recommended_first(["11", "10", "2", "3", "1"], None)
            elif not self._preflight_passed_in_session:
                stage = "needs_preflight"
                stage_label = "已读简表 · 待 0 费用接口快筛"
                highlight_title = "【12 格简表已读取 · 下一步：0 费用接口快筛】"
                highlight_sub = "直接按 [回车] 执行 [3] 检查跨单机接口冲突（免费）；也可输 run 一键跑完全程。"
                rec = "3"
                visible = _pin_recommended_first(["3", "4", "2", "1"], rec)
            else:
                stage = "needs_build"
                stage_label = "快筛已通过 · 待生成 model.sysml"
                highlight_title = "【接口快筛已通过 · 下一步：生成规范正本 model.sysml】"
                highlight_sub = (
                    "按 [回车] 执行 [4] 建好正本 model.sysml 即可输 s 打开可修改网页 Studio 看四视图与改参"
                    "（也可直接输 s 自动建正本并启动 Studio，或输 c / 7 跨步）。"
                )
                rec = "4"
                visible = _pin_recommended_first(["4", "s", "3", "2", "1"], rec)
        elif not assembled_current:
            ver_tag = current_version or "v1"
            stage = "needs_confirm_assemble"
            stage_label = f"正本已就绪（{ver_tag}）· 待确认并装配 model.mo"
            highlight_title = f"【规范正本已就绪（{ver_tag}）· 下一步：方案锁定确认并装配 model.mo】"
            highlight_sub = (
                "正本 model.sysml 已建好，现在即可输 s 打开可修改网页 Studio 看四视图与改参；"
                "确认无误后直接按 [回车] 执行 [c] 锁存并生成 model.mo（免费）。"
            )
            rec = "c"
            visible = _pin_recommended_first(["c", "s", "7", "5", "6", "1"], rec)
        elif not sim_verified:
            ver_tag = current_version or "v1"
            stage = "needs_sim"
            if rk4_preview_only:
                stage_label = f"已完成 RK4 预演（{ver_tag} · {judge_verdict}）· 待真 OpenModelica 终验"
                highlight_title = f"【已完成 RK4 快速预演（{ver_tag} · {judge_verdict}）· 下一步：真 OpenModelica 终验】"
                highlight_sub = (
                    "当前数据来自内置 Python RK4 预演；直接按 [回车] 执行 [7] 调用本机 OpenModelica 真实求解 model.mo！"
                )
            else:
                stage_label = f"model.mo 已装配（{ver_tag}）· 待运行 {eng} 仿真"
                highlight_title = f"【仿真代码已生成】{ver_tag} / model.mo 已就绪"
                highlight_sub = (
                    f"直接按 [回车] 执行 [7] 运行本机 {eng} 4 工况动态仿真（免费；输 o 可用 OMEdit 打开 model.mo）。"
                )
            rec = "7"
            visible = _pin_recommended_first(["7", "s", "5", "6", "1"], rec)
        elif judge_verdict != "PASS":
            ver_tag = current_version or "当前版"
            reqs = judge_data.get("requirements") if isinstance(judge_data, dict) else {}
            failed = [
                rid
                for rid, rinfo in (reqs.items() if isinstance(reqs, dict) else [])
                if isinstance(rinfo, dict) and str(rinfo.get("status") or "").upper() != "PASS"
            ]
            fail_s = "、".join(failed) if failed else "存在未达标项"
            stage = "verified_fail"
            stage_label = f"{eng} 仿真未通过（{ver_tag} · FAIL：{fail_s}）· 待诊断修复"
            highlight_title = f"【动态仿真未通过（{ver_tag} · 未通过：{fail_s}）】"
            if not judge_reviewed:
                rec = "8"
                highlight_sub = (
                    f"★ 推荐路径 1：输 11 一键让 LLM 自主修复（默认 auto-design + {eng}，单次确认即启动，以完成任务为目标）\n"
                    "  路径 2（免费）：输 5 手动换套件 / 输 s 网页调参（或按 [回车] 先看 [8] 定量物理诊断）"
                )
                visible = _pin_recommended_first(["8", "11", "5", "s", "7", "10", "1"], rec)
            else:
                rec = "5"
                highlight_sub = (
                    f"★ 推荐路径 1：输 11 一键让 LLM 自主修复（默认 auto-design + {eng}，单次确认即启动，以完成任务为目标）\n"
                    "  路径 2（免费）：按 [回车] 执行 [5] 手动换套件 / 输 s 网页调参"
                )
                visible = _pin_recommended_first(["5", "11", "s", "8", "7", "10", "1"], rec)
        elif not has_exports and not judge_reviewed:
            ver_tag = current_version or "当前版"
            stage = "needs_judge_review"
            stage_label = f"{eng} 仿真全绿 PASS（{ver_tag}）· 待查验 R1–R8 判读"
            highlight_title = f"【{eng} 仿真全绿 PASS】{pdir.name}（{ver_tag} · 求解器={judge_backend}）"
            highlight_sub = "直接按 [回车] 执行 [8] 查验 R1–R8 指标与裕度（或直接输 9 跨步导出交付件，输 o 打开曲线图）。"
            rec = "8"
            visible = _pin_recommended_first(["8", "9", "s", "5", "6", "1"], rec)
        elif not has_exports:
            ver_tag = current_version or "当前版"
            stage = "needs_export"
            stage_label = f"判读已确认 PASS（{ver_tag}）· 待导出正式交付件"
            highlight_title = f"【R1–R8 判读已确认 PASS】{pdir.name}（{ver_tag} · 求解器={judge_backend}）"
            highlight_sub = "直接按 [回车] 执行 [9] 导出 5-Sheet Excel / 12 表 SQLite / 离线四视图（免费）。"
            rec = "9"
            visible = _pin_recommended_first(["9", "s", "8", "5", "6", "1"], rec)
        else:
            ver_tag = current_version or "当前版"
            stage = "all_done"
            stage_label = f"7 步闭环已全部完成（{ver_tag} · PASS · 求解器={judge_backend}）"
            highlight_title = f"【全部验证与交付已完成】{pdir.name}（{ver_tag} · PASS · 求解器={judge_backend}）"
            highlight_sub = (
                "接下来可做：① 输 o 打开曲线/交付表/model.mo(OMEdit验真)；② 输 s 进网页调参或 5/6 改型导真件；③ 输 q 返回新建下个项目。"
            )
            rec = None
            visible = _pin_recommended_first(["s", "8", "5", "6", "9", "1"], None)

        if unresolved and "12" not in visible:
            visible.append("12")

        return _UavShellState(
            stage=stage,
            stage_label=stage_label,
            highlight_title=highlight_title,
            highlight_sub=highlight_sub,
            recommended_key=rec,
            visible_keys=visible,
            current_version=current_version or "尚未生成",
            versions=versions,
            config_summary=config_summary,
            budget_line=budget_line,
            unresolved_slots=unresolved,
            has_spec=has_spec,
            preflight_done=preflight_done,
            has_sysml=has_sysml,
            assembled_current=assembled_current,
            judge_current=judge_current,
            sim_verified=sim_verified,
            rk4_preview_only=rk4_preview_only,
            judge_verdict=judge_verdict,
            judge_backend=judge_backend,
            judge_reviewed=judge_reviewed,
            has_exports=has_exports,
        )

    def _render_stepper(self, state: _UavShellState) -> str:
        st = self.style
        ver_suffix = f" {state.current_version}" if state.has_sysml and state.current_version != "尚未生成" else ""

        def _node(label: str, status: str) -> str:
            if status == "done":
                return st.ok(f"[✓ {label}]")
            if status == "fail":
                return st.err(f"[✗ {label}]")
            if status == "active":
                return st.accent(f"[● {label}]")
            return st.dim(f"[  {label}]")

        s1 = "done" if state.has_spec else "active"
        if state.preflight_done:
            s2 = "done"
        elif self._preflight_blocked_in_session:
            s2 = "fail"
        elif state.stage in ("needs_preflight", "needs_llm_selection"):
            s2 = "active"
        else:
            s2 = "pending"
        s3 = "done" if state.has_sysml else ("active" if state.stage in ("needs_build", "ready_for_llm_selection") else "pending")
        s4 = "done" if state.assembled_current else ("active" if state.stage == "needs_confirm_assemble" else "pending")

        sim_prefix = "5.OMC仿真" if self.default_backend == "omc" else "5.仿真"
        if state.sim_verified:
            s5 = "done" if state.judge_verdict == "PASS" else "fail"
            sim_label = f"{sim_prefix}PASS" if state.judge_verdict == "PASS" else f"{sim_prefix}FAIL"
        elif state.rk4_preview_only:
            s5 = "active"
            sim_label = "5.待OMC终验"
        else:
            s5 = "active" if state.stage == "needs_sim" else "pending"
            sim_label = sim_prefix

        if state.judge_reviewed:
            s6 = "done" if state.judge_verdict == "PASS" else "fail"
        elif state.stage in ("needs_judge_review", "verified_fail"):
            s6 = "active"
        else:
            s6 = "pending"

        if state.has_exports and state.sim_verified and state.judge_verdict == "PASS":
            s7 = "done"
        elif state.stage == "needs_export":
            s7 = "active"
        else:
            s7 = "pending"

        arrow = st.dim(" ─▶ ")
        nodes = [
            _node("1.读表", s1),
            _node("2.快筛", s2),
            _node(f"3.正本{ver_suffix}", s3),
            _node("4.确认&.mo", s4),
            _node(sim_label, s5),
            _node("6.判读", s6),
            _node("7.导出", s7),
        ]
        return f"{st.bold('进度：')}{arrow.join(nodes)}"

    def _format_standalone_highlight(self, title_line: str, sub_line: str = "", *, kind: str = "accent") -> list[str]:
        st = self.style
        bar = st.dim(_HIGHLIGHT_BAR)
        if kind == "ok":
            styled_title = st.ok(f"★ {title_line}")
        elif kind == "fail":
            styled_title = st.err(f"★ {title_line}")
        else:
            styled_title = st.accent(f"★ {title_line}")
        block = ["", bar, styled_title]
        if sub_line:
            for sline in sub_line.splitlines():
                block.append(sline if sline.startswith("  ") else f"  {sline}")
        block.extend([bar, ""])
        return block

    def _format_action_line(self, key: str, *, is_recommended: bool) -> str:
        st = self.style
        act = _ACTION_BY_KEY[key]
        title = act.title
        if key == "s" and self.studio_server is not None:
            title = f"停止常驻浏览器 Studio 工作台（当前运行于 {self.studio_server.base_url}）"
        elif key == "7":
            if self.default_backend == "omc":
                title = "运行本机 OpenModelica 4 工况真仿真（输 7 rk4 可快速预演）"
            else:
                title = "运行 4 工况动态仿真（RK4；输 7 omc 强制真 OpenModelica）"
        if is_recommended:
            raw_badge = "[★推荐 · 收费 · 须输入确认]" if act.is_paid else "[★推荐 · 免费 · 直接回车]"
            badge = st.warn(raw_badge) if act.is_paid else st.accent(raw_badge)
            key_s = st.accent(f"[{key:>2}]")
            title_s = st.bold(title)
        elif act.is_paid:
            badge = st.warn("[收费]")
            key_s = st.warn(f"[{key:>2}]")
            title_s = title
        else:
            badge = st.ok("[免费]")
            key_s = st.bold(f"[{key:>2}]")
            title_s = title
        return f"  {key_s} {badge} {title_s}"

    def _shortcut_bar_text(self, state: _UavShellState, *, expanded: bool = False, include_full_panel: bool = False) -> str:
        parts: list[str] = []
        if state.recommended_key:
            parts.append("[回车] 下一步")
        if state.stage not in ("all_done", "needs_llm_selection", "ready_for_llm_selection"):
            parts.append(f"[run] 一键闭环({self._sim_engine_label})")
        parts.append("[s] 停止 Studio" if self.studio_server is not None else "[s] 网页 Studio")
        parts.append("[o] 打开文件菜单")
        if include_full_panel:
            parts.append("[m] 完整面板")
        parts.append("[a] 收起" if expanded else "[a] 全部菜单")
        parts.append("[h] 命令速查")
        parts.append("[cls] 清屏")
        parts.append("[q] 退出")
        return " ｜ ".join(parts)

    def render_menu(self, *, show_all: bool | None = None) -> str:
        st = self.style
        state = self._inspect_state()
        expanded = self.show_all_menu if show_all is None else bool(show_all)

        studio_info = (
            st.ok(f"运行中（{self.studio_server.base_url}）")
            if self.studio_server is not None
            else st.dim("未启动（输 s 可打开）")
        )
        backend_info = (
            st.ok("OpenModelica (omc)")
            if self.default_backend == "omc"
            else st.warn("RK4 离线模式（本机 OMC 未就绪或受限）")
        )

        lines: list[str] = [
            "",
            st.dim(_HEADER_BAR),
            st.title(f"  V15 多旋翼无人机交互工作台（{self.project_dir.name}）"),
            st.dim(_HEADER_BAR),
            "",
            self._render_stepper(state),
            "",
            f"当前项目：{st.bold(self.project_dir.name)}  |  阶段：{st.bold(state.stage_label)}",
            f"当前配置：{state.config_summary}",
        ]
        if state.versions:
            vchain = " -> ".join(
                f"{v}*" if v == state.current_version else v
                for v in state.versions
            )
            lines.append(f"版本记录：{vchain}  |  默认仿真器：{backend_info}  |  工作台：{studio_info}")
        else:
            lines.append(f"版本记录：{st.dim('尚未生成 model.sysml')}  |  默认仿真器：{backend_info}  |  工作台：{studio_info}")
        lines.append(f"共享预算：{state.budget_line}")

        if state.unresolved_slots:
            names = "、".join(state.unresolved_slots)
            lines.append(st.warn(f"【警告】存在未明预算回执槽位：{names}（请先选 [12] 保守结算）"))

        hl_kind = (
            "ok"
            if state.stage in ("needs_judge_review", "needs_export", "all_done")
            else ("fail" if state.stage == "verified_fail" else "accent")
        )
        lines.extend(self._format_standalone_highlight(state.highlight_title, state.highlight_sub, kind=hl_kind))
        lines.append(st.dim(_DIVIDER_BAR))

        if expanded:
            lines.append(st.bold("完整功能菜单（已按 V14 对齐阶段分组；输入 a / all 可收起为精简菜单）："))
            for grp in _GROUP_ORDER:
                lines.append("")
                lines.append(st.accent(f"  【{grp}】"))
                for act in _ALL_ACTIONS:
                    if act.group != grp:
                        continue
                    lines.append(
                        self._format_action_line(
                            act.key,
                            is_recommended=(act.key == state.recommended_key),
                        )
                    )
        else:
            lines.append(st.bold("当前阶段常用操作（推荐项已置顶，输入 a / all 可展开全部菜单）："))
            lines.append("")
            for key in state.visible_keys:
                if key not in _ACTION_BY_KEY:
                    continue
                lines.append(
                    self._format_action_line(
                        key,
                        is_recommended=(key == state.recommended_key),
                    )
                )
            hidden_count = len(_ALL_ACTIONS) - len([k for k in state.visible_keys if k in _ACTION_BY_KEY])
            lines.append("")
            if hidden_count > 0:
                lines.append(st.dim(f"已折叠 {hidden_count} 项非当前阶段步骤（输 a 展开全部；随时可直接输编号跨步，输 h 看命令速查）"))

        lines.append(st.dim(_DIVIDER_BAR))
        lines.append(st.dim(f"快捷：{self._shortcut_bar_text(state, expanded=expanded, include_full_panel=False)}"))
        lines.append("")
        return "\n".join(lines)

    def render_step_footer(self) -> str:
        """Compact post-action navigation footer (never floods the terminal)."""
        st = self.style
        state = self._inspect_state()
        next_lines: list[str]
        if state.stage == "verified_fail":
            rec_key = state.recommended_key or "5"
            rec_act = _ACTION_BY_KEY.get(rec_key, _ACTION_BY_KEY["5"])
            next_lines = [
                st.warn(
                    f"★ 推荐路径 1：输 [11] 一键让 LLM 自主修复（默认 auto-design + {self._sim_engine_label}，单次确认即启动）"
                ),
                st.accent(
                    f"  路径 2（免费）：输 [5] 手动换套件 / 输 [s] 网页调参 ｜ 按 [回车] 执行 [{rec_act.key}] {rec_act.title}"
                ),
            ]
        elif state.stage == "ready_for_llm_selection":
            next_lines = [
                st.warn(
                    "★ 推荐下一步（收费 · 须输入确认）：输 [11] 让 LLM 完善方案、建正本并自动打开网页 Studio 出图待确认（空回车不扣费；输 11 auto 可一步跑完）"
                ),
            ]
        elif state.recommended_key and state.recommended_key in _ACTION_BY_KEY:
            rec_act = _ACTION_BY_KEY[state.recommended_key]
            rec_title = rec_act.title
            if rec_act.key == "7":
                rec_title = (
                    "运行本机 OpenModelica 4 工况真仿真"
                    if self.default_backend == "omc"
                    else "运行 4 工况动态仿真 (RK4)"
                )
            next_lines = [
                st.accent(
                    f"★ 下一步推荐：[回车] 直接执行 [{rec_act.key}] {rec_title}（免费）"
                ),
            ]
        else:
            next_lines = [
                st.ok(
                    "🎉 7 步主流程已全部完成！可选：① 输 [o] 打开曲线/交付表/model.mo  ② 输 [s] 开网页调参  ③ 输 [q] 返回新建下个项目"
                ),
            ]
        shortcuts = st.dim(
            f"  常用快捷：{self._shortcut_bar_text(state, expanded=self.show_all_menu, include_full_panel=True)}"
        )
        return "\n".join([
            "",
            self._render_stepper(state),
            *next_lines,
            shortcuts,
            st.dim(_DIVIDER_BAR),
        ])

    def render_help_cheatsheet(self) -> str:
        st = self.style
        return "\n".join([
            "",
            st.dim(_DIVIDER_BAR),
            st.title("  V15 多旋翼无人机工作台 · 快捷命令速查表"),
            st.dim(_DIVIDER_BAR),
            f"  {st.accent('[回车]')}        自动执行当前推荐的免费下一步（7 步全完成后不循环）",
            f"  {st.accent('2 / 3 / 4')}    读 12 格简表 / 0 费用接口快筛 / 生成 model.sysml 正本",
            f"  {st.accent('c')}            方案锁定确认并装配生成 model.mo（V14 同款独立步）",
            f"  {st.accent('7')}            运行默认 4 工况仿真（当前默认：{self._sim_engine_label}）",
            f"  {st.accent('7 omc / 7 rk4')} 显式指定用真 OpenModelica 或内置 Python RK4 仿真",
            f"  {st.accent('8 / 9')}        查看 R1–R8 判读诊断 / 导出 5-Sheet Excel + SQLite + 四视图",
            f"  {st.accent('5 / 6')}        编号切换套件·电池·X4/X6 / 导入外部真件单机 IDS 覆写",
            f"  {st.accent('s')}            一键启动或停止浏览器 V15 Studio 可修改工作台",
            f"  {st.accent('o')}            打开交互式文件编号菜单（曲线图 / 四视图 / Excel / model.mo / 目录）",
            f"  {st.accent('run / run rk4')} 一键跑完剩余免费主流程（run 默认 {self._sim_engine_label}，run rk4 快速预演）",
            f"  {st.accent('10 / 11 / 12')} 预算授权 / LLM 选型提案（B区留空先出图待确认）或 FAIL 自动修复（11 auto 一步跑完）/ 槽位结算",
            f"  {st.accent('m / a / cls / q')} 完整面板 / 展开收起全部菜单 / 清屏 / 退出并返回",
            st.dim(_DIVIDER_BAR),
            "",
        ])

    def _announce_wait(self, action_label: str, *, needs_sysml: bool = False, is_omc: bool = False) -> None:
        if is_omc:
            hint = "调用本机 OpenModelica (omc.exe) 4 工况批跑，约需 20–30 秒"
        elif needs_sysml and not is_parser_warmed():
            hint = "首次需预热 SysML 解析器约 20 秒，同进程后续 <1 秒"
        elif needs_sysml:
            hint = "解析器已预热，预计 1–3 秒"
        else:
            hint = "预计数秒"
        print(self.style.dim(f"⏳ 正在执行 {action_label}（{hint}）..."), flush=True)

    def _ensure_model_ready(self, *, target_label: str) -> tuple[bool, list[str]]:
        """Auto-fulfill missing free prerequisites (read -> preflight -> build-sysml)."""
        if (self.project_dir / "model.sysml").is_file():
            return True, []

        notes: list[str] = []
        print(
            self.style.accent(f"↪ 跨步直达 {target_label}：检测到尚未生成 model.sysml，自动补齐前置免费步骤..."),
            flush=True,
        )

        if not (self.project_dir / "spec_record.json").is_file():
            sr = self.pack.read_spec(self.project_dir)
            if sr.status != "ok":
                return False, [self.style.err(f"✗ 自动补齐 [2] 读表失败：{sr.warnings or sr.status}")]
            notes.append(f"自动补齐 [2] 读表（{sr.filled_fields}/{sr.total_fields} 格）")

        pf = self.pack.preflight(self.project_dir)
        if pf.status != "PASS" or pf.blocking_count > 0:
            self._preflight_passed_in_session = False
            self._preflight_blocked_in_session = True
            err_lines = [self.style.err(f"✗ 自动补齐 [3] 0 费用快筛被拦截（阻塞 {pf.blocking_count} 项）：")]
            err_lines.extend(_format_preflight_issues(pf))
            return False, err_lines
        self._preflight_passed_in_session = True
        self._preflight_blocked_in_session = False
        notes.append("自动补齐 [3] 快筛 PASS")

        self._announce_wait("[4] 生成规范正本 model.sysml", needs_sysml=True)
        t0 = time.perf_counter()
        sb = self.pack.build_sysml(self.project_dir)
        dt = time.perf_counter() - t0
        if sb.status != "ok":
            return False, [self.style.err(f"✗ 自动补齐 [4] 生成 model.sysml 失败：{sb.status}")]
        notes.append(f"自动补齐 [4] 正本 {sb.package_name}（{dt:.1f}s）")
        return True, notes

    def _ensure_assembled_ready(self, *, target_label: str) -> tuple[bool, list[str]]:
        ok_m, notes = self._ensure_model_ready(target_label=target_label)
        if not ok_m:
            return False, notes
        state = self._inspect_state()
        if state.assembled_current:
            return True, notes

        self._announce_wait("[c] 方案锁定确认并装配 model.mo", needs_sysml=True)
        t0 = time.perf_counter()
        conf = self.pack.confirm_design(self.project_dir, actor="chat_user", note="interactive_confirm")
        if conf.status != "CONFIRMED":
            return False, notes + [self.style.err(f"✗ 自动补齐 [c] 确认失败：{conf.issues}")]
        asm = self.pack.assemble_modelica(self.project_dir, require_confirmed=True)
        dt = time.perf_counter() - t0
        if str(asm.status).lower() not in ("ok", "pass"):
            return False, notes + [self.style.err(f"✗ 自动补齐 [c] 装配 model.mo 失败：{asm.issues or asm.status}")]
        notes.append(f"自动补齐 [c] 确认并装配 model.mo（{dt:.1f}s）")
        return True, notes

    def _ensure_sim_ready(self, *, target_label: str, backend: str | None = None) -> tuple[bool, list[str]]:
        eff_backend = backend or self.default_backend
        ok_a, notes = self._ensure_assembled_ready(target_label=target_label)
        if not ok_a:
            return False, notes
        state = self._inspect_state()
        if state.judge_current and (eff_backend != "omc" or state.judge_backend == "omc"):
            return True, notes

        self._announce_wait(
            f"[7] 运行 4 工况动态仿真 ({eff_backend})",
            needs_sysml=True,
            is_omc=(eff_backend == "omc"),
        )
        t0 = time.perf_counter()
        sim = self.pack.run_simulation(self.project_dir, backend=eff_backend)
        dt = time.perf_counter() - t0
        notes.append(f"自动补齐 [7] 仿真({eff_backend}) -> {sim.status}（{dt:.1f}s）")
        return True, notes

    def _format_read_card(self, sr: Any, elapsed_s: float) -> str:
        st = self.style
        if sr.status != "ok":
            lines = [
                st.err(
                    f"✗ [2] read_spec -> {sr.status}（已填 {sr.filled_fields}/{sr.total_fields} 格 · 耗时 {elapsed_s:.2f}s）"
                )
            ]
            for warn in (sr.warnings or ()):
                lines.append(st.err(f"  - {warn}"))
            lines.append(
                st.accent(
                    "  指引：请输 o 4 打开「无人机任务简表.xlsx」填好 A 区必填任务参数（巡航速度与 B 区可留空）并保存，再按 [回车] 重新执行 [2] 读表。"
                )
            )
            return "\n".join(lines)

        rec = _read_json_safe(self.project_dir / "spec_record.json") or {}
        sp = rec.get("spec") if isinstance(rec.get("spec"), dict) else {}
        b_blank = bool(rec.get("b_section_unspecified"))

        header = st.ok(f"✓ [2] read_spec -> {sr.status}（已填 {sr.filled_fields}/{sr.total_fields} 格 · 耗时 {elapsed_s:.2f}s）")
        lines = [header]
        if sp:
            spd_txt = "留空（由 LLM 自主调速）" if rec.get("cruise_speed_unspecified") else f"{sp.get('cruise_speed_mps')} m/s"
            lines.append(
                f"  任务参数：载荷 {sp.get('payload_mass_kg')} kg ｜ 单程 {sp.get('range_oneway_m')} m ｜ "
                f"高度 {sp.get('cruise_alt_m')} m ｜ 悬停 {sp.get('target_hover_s')} s ｜ 巡航 {spd_txt}"
            )
            lines.append(
                f"  安全红线：R1 推重比 >= {sp.get('min_twr')} ｜ R2 落地 SOC >= {sp.get('min_soc_end')} ｜ R3 单节端压 >= {sp.get('v_cutoff_cell_v')} V"
            )
            if b_blank:
                lines.append(
                    st.warn(
                        "  构型配件：B 区留空（交由 LLM 从零自由选型配机；按 [回车] 先做 [3] 0 费用可行域快筛，再输 [11] 完善方案并自动打开网页 Studio 出图待确认）"
                    )
                )
            else:
                lines.append(
                    f"  构型配件：{sp.get('rotor_config')} / {sp.get('kit_id')} / {sp.get('battery_id')}（轴距 {sp.get('wheelbase_m')} m）"
                )
        return "\n".join(lines)

    def _format_build_card(self, sb: Any, elapsed_s: float) -> str:
        st = self.style
        if sb.status == "overwrite_blocked":
            return st.warn("[4] build_sysml -> overwrite_blocked（检测到 model.sysml 已有手工/版本变更，已拦截静默覆盖）")
        header = st.ok(
            f"✓ [4] build_sysml -> {sb.status}（parse={sb.parse_mode}, pkg={sb.package_name} · 耗时 {elapsed_s:.1f}s）"
        )
        lines = [header]
        rec = _read_json_safe(self.project_dir / "spec_record.json") or {}
        sp = rec.get("spec") if isinstance(rec.get("spec"), dict) else {}
        if sp and not rec.get("b_section_unspecified"):
            try:
                drv = derive_from_spec(sp, catalog=load_catalog())
                m_tot = float((drv.get("mass_breakdown_kg") or {}).get("total_takeoff", 0.0))
                lines.append(
                    f"  当前配置：{drv.get('rotor_config')} / {drv.get('kit_id')} / {drv.get('battery_id')}"
                )
                lines.append(
                    f"  确定性推导：起飞总重 {m_tot:.3f} kg ｜ "
                    f"静态推重比 {float(drv['twr_static']):.2f} ｜ "
                    f"桨尖间隙 {float(drv['tip_clearance_m']) * 1000.0:.1f} mm"
                )
            except Exception:
                pass
        lines.append(
            st.accent(
                "  网页 Studio 衔接：正本 model.sysml 已建好！现在即可输 [s] 打开可修改网页 Studio 看四视图与改参"
                "（满意后按 [回车] 执行 [c] 锁存并装配 model.mo）。"
            )
        )
        return "\n".join(lines)

    def _format_sim_card(self, sim: Any, backend: str, elapsed_s: float, prereq_notes: list[str]) -> str:
        st = self.style
        lines: list[str] = []
        if prereq_notes:
            lines.append(st.dim("  已自动补齐：" + " → ".join(prereq_notes)))
        ok_pass = str(sim.status).upper() == "PASS"
        title = f"[7] 仿真完成（backend={backend}）-> {sim.status}（通过工况 {sim.passed_count}/{sim.scenario_count} · 耗时 {elapsed_s:.1f}s）"
        lines.append(st.ok(f"✓ {title}") if ok_pass else st.err(f"✗ {title}"))

        jdata = _read_json_safe(self.project_dir / "judge.json") or {}
        m = jdata.get("metrics_by_key") if isinstance(jdata.get("metrics_by_key"), dict) else {}
        ds = (jdata.get("details") or {}).get("derived_summary") or {}
        if m:
            mass = ds.get("m_total_kg")
            mass_s = f"总重 {float(mass):.3f} kg ｜ " if isinstance(mass, (int, float)) else ""
            soc_pct = float(m.get("battery.soc_end", 0.0)) * 100.0
            lines.append(
                f"  核心指标：{mass_s}静态推重比 {float(m.get('propulsion.twr', 0.0)):.2f} ｜ "
                f"动态推力裕度 {float(m.get('propulsion.dynamic_thrust_ratio', 0.0)):.2f} ｜ "
                f"落地 SOC {soc_pct:.1f}%"
            )
            lines.append(
                f"  电气负载：最低单节端压 {float(m.get('battery.v_cell_min', 0.0)):.3f} V ｜ "
                f"电调峰值 {float(m.get('esc.i_max_a', 0.0)):.2f} A ｜ "
                f"整包峰值 {float(m.get('battery.i_pack_max_a', 0.0)):.2f} A"
            )
        reqs = jdata.get("requirements") if isinstance(jdata.get("requirements"), dict) else {}
        failed = [
            f"{rid}({r.get('measured_display')} vs {r.get('constraint_expr')})"
            for rid, r in reqs.items()
            if isinstance(r, dict) and str(r.get("status") or "").upper() != "PASS"
        ]
        if failed:
            lines.append(st.err("  未通过项：" + "；".join(failed)))
        if not ok_pass:
            lines.append(
                st.warn(
                    f"  ★ 推荐路径 1：输 [11] 一键让 LLM 自主修复（默认 auto-design + {self._sim_engine_label}，单次确认即启动，以完成任务为目标）"
                )
            )
            lines.append(
                st.accent(
                    "    路径 2（免费）：输 [5] 手动换套件 / 输 [s] 网页调参（也可按 [回车] 执行 [8] 先看定量物理诊断）"
                )
            )
        if backend == "rk4" and self.default_backend == "omc":
            lines.append(st.warn("  注：本次为内置 Python RK4 快速预演，下一步建议按回车跑本机真 OpenModelica 终验！"))
        if (self.project_dir / "flight_profile.svg").is_file():
            lines.append(st.dim("  飞行曲线已更新：flight_profile.svg（输 o 打开文件编号菜单即可查看，或打开 model.mo 进 OMEdit 验真）"))
        return "\n".join(lines)

    @staticmethod
    def _is_interactive_browser_env() -> bool:
        if os.environ.get("V15_NO_BROWSER"):
            return False
        try:
            return bool(sys.stdout.isatty())
        except Exception:
            return False

    def _try_open_studio_browser(self, url: str) -> tuple[bool, str]:
        if self._browser_open_fn is not None:
            try:
                self._browser_open_fn(url)
                return True, "已调用浏览器自动打开 Studio"
            except Exception as exc:
                return False, f"自动打开浏览器失败（已忽略，可手动访问 URL）：{exc}"
        if self._auto_open_browser is False:
            return False, "已按配置跳过自动打开浏览器（本地服务已就绪）"
        if self._auto_open_browser is True or (
            self._auto_open_browser is None and self._is_interactive_browser_env()
        ):
            try:
                opened = webbrowser.open(url, new=2)
                return bool(opened), ("已在默认浏览器自动打开 Studio" if opened else "请手动在浏览器打开上述地址")
            except Exception as exc:
                return False, f"自动打开浏览器失败（已忽略，可手动访问 URL）：{exc}"
        return False, "当前为非交互终端/无头环境，已跳过自动弹浏览器（本地服务已就绪，可手动打开 URL）"

    def start_studio(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8766,
        open_browser: bool = False,
    ) -> str:
        if self.studio_server is not None:
            url = self.studio_server.base_url
            extra = ""
            if open_browser:
                _ok_b, b_note = self._try_open_studio_browser(url)
                extra = f"\n  {self.style.dim(b_note)}"
            return self.style.ok(f"[Studio] 本地工作台已在运行：{url}（输 s 或 studio-stop 停止）") + extra
        ok_m, notes = self._ensure_model_ready(target_label="[s] 打开浏览器 Studio")
        if not ok_m:
            return "\n".join(notes)
        self._announce_wait("[s] 启动本地 V15 Studio", needs_sysml=True)
        t0 = time.perf_counter()
        adapter = GenericSysmlStudioAdapter(pack=self.pack)
        try:
            srv = GenericStudioServer(
                self.project_dir,
                adapter=adapter,
                host=host,
                port=port,
                readonly=False,
            )
        except OSError:
            srv = GenericStudioServer(
                self.project_dir,
                adapter=adapter,
                host=host,
                port=0,
                readonly=False,
            )
        except StudioLockError as exc:
            return self.style.err(f"[Studio] 启动失败（项目已被其他 Studio 锁定）：{exc}")
        srv.start(background=True)
        self.studio_server = srv
        dt = time.perf_counter() - t0
        prefix = (self.style.dim("  已自动补齐：" + " → ".join(notes)) + "\n") if notes else ""
        browser_line = ""
        if open_browser:
            _ok_b, b_note = self._try_open_studio_browser(srv.base_url)
            browser_line = f"\n  {self.style.dim(b_note)}"
        return (
            f"{prefix}{self.style.ok(f'✓ [Studio] V15 本地浏览器工作台已启动：{srv.base_url}（耗时 {dt:.1f}s）')}{browser_line}\n"
            f"  请直接在桌面浏览器打开上述地址；交互完成后输 s 停止并释放锁（退出工作台也会自动停止）。"
        )

    def stop_studio(self) -> str:
        if self.studio_server is None:
            return self.style.dim("[Studio] 当前没有运行中的常驻工作台。")
        url = self.studio_server.base_url
        try:
            self.studio_server.stop()
        finally:
            self.studio_server = None
        return self.style.ok(f"✓ [Studio] 已停止常驻工作台（{url}）并释放会话锁。")

    def _open_menu_items(self) -> list[tuple[str, str, Path]]:
        pdir = self.project_dir
        return [
            ("chart", "离线飞行折线图（flight_profile.svg）", pdir / "flight_profile.svg"),
            ("html", "离线四视图总览（preview.html）", pdir / "preview.html"),
            ("xlsx", "5-Sheet 单机 IDS 交付表（单机IDS交付表.xlsx）", pdir / "单机IDS交付表.xlsx"),
            ("spec", "12 格任务简表（无人机任务简表.xlsx）", pdir / "无人机任务简表.xlsx"),
            ("mo", "Modelica 源码（model.mo，可用 OMEdit 独立仿真验真）", pdir / "model.mo"),
            ("sysml", "SysML v2 唯一正本（model.sysml）", pdir / "model.sysml"),
            ("dir", f"打开项目文件夹（{pdir.name}/）", pdir),
        ]

    def _handle_open_file(self, arg: str = "") -> tuple[bool, str]:
        st = self.style
        items = self._open_menu_items()
        key = arg.strip().lower()

        if not key:
            print(f"\n{st.bold('可打开的项目文件与目录（直接输入编号回车，留空取消）：')}", flush=True)
            for idx, (_alias, lbl, path) in enumerate(items, 1):
                tag = st.ok("[✓ 已生成]") if path.exists() else st.dim("[未生成]")
                print(f"  {st.accent(f'[{idx}]')} {lbl}  {tag}", flush=True)
            pick = self.input_fn(f"输入编号 [1..{len(items)}]（留空取消）：").strip().lower()
            if not pick:
                return True, st.dim("[o] 已取消打开。")
            key = pick

        target: Path | None = None
        label = ""

        if key.isdigit():
            idx = int(key)
            if 1 <= idx <= len(items):
                _alias, label, target = items[idx - 1]
            else:
                return True, st.warn(f"[o] 编号超出范围（请输入 1..{len(items)}）。")
        else:
            alias_map: dict[str, tuple[str, Path]] = {
                "chart": items[0][1:],
                "svg": items[0][1:],
                "曲线": items[0][1:],
                "html": items[1][1:],
                "preview": items[1][1:],
                "四视图": items[1][1:],
                "xlsx": items[2][1:],
                "ids": items[2][1:],
                "交付表": items[2][1:],
                "spec": items[3][1:],
                "brief": items[3][1:],
                "简表": items[3][1:],
                "mo": items[4][1:],
                "modelica": items[4][1:],
                "omedit": items[4][1:],
                "sysml": items[5][1:],
                "model": items[5][1:],
                "正本": items[5][1:],
                "dir": items[6][1:],
                "folder": items[6][1:],
                "目录": items[6][1:],
                "文件夹": items[6][1:],
                "db": ("12 表 SQLite 归档库（eids_export.sqlite）", self.project_dir / "eids_export.sqlite"),
                "sqlite": ("12 表 SQLite 归档库（eids_export.sqlite）", self.project_dir / "eids_export.sqlite"),
            }
            hit = alias_map.get(key)
            if hit is None:
                return True, st.warn(
                    f"[o] 未识别打开目标：{key!r}（直接输 o 可弹出编号菜单，或输 o 1..{len(items)} / o dir / o chart / o mo）"
                )
            label, target = hit

        assert target is not None
        if not target.exists():
            return True, st.warn(f"[o] 尚未生成 {label}，请先完成对应步骤，或输 o dir 打开项目目录。")

        try:
            self._open_fn(target)
        except Exception as exc:
            return True, st.err(f"[o] 打开失败：{exc}\n  路径：{target}")
        return True, st.ok(f"✓ [o] 已调用系统默认程序打开：{label}") + f"\n  {st.dim(str(target))}"

    def _handle_confirm_and_assemble(self) -> tuple[bool, str]:
        st = self.style
        ok_m, notes = self._ensure_model_ready(target_label="[c] 方案锁定确认并装配 model.mo")
        if not ok_m:
            return True, "\n".join(notes)
        self._announce_wait("[c] 方案锁定确认并装配 model.mo", needs_sysml=True)
        t0 = time.perf_counter()
        conf = self.pack.confirm_design(self.project_dir, actor="chat_user", note="interactive_confirm")
        if conf.status != "CONFIRMED":
            return True, st.err(f"✗ [c] 方案确认失败：{conf.issues}")
        asm = self.pack.assemble_modelica(self.project_dir, require_confirmed=True)
        dt = time.perf_counter() - t0
        if str(asm.status).lower() not in ("ok", "pass"):
            return True, st.err(f"✗ [c] 装配 model.mo 失败：{asm.issues or asm.status}")
        sha_short = str(getattr(conf, "sysml_sha256", "") or _sha256_file_safe(self.project_dir / "model.sysml"))[:12]
        prefix = (st.dim("  已自动补齐：" + " → ".join(notes)) + "\n") if notes else ""
        return True, (
            f"{prefix}{st.ok(f'✓ [c] 方案已锁定确认并装配 model.mo（版本={asm.version_id} · sha={sha_short} · 耗时 {dt:.1f}s）')}\n"
            f"  已生成文件：confirm_receipt.json ｜ model.mo ｜ manifest.json（4 工况批跑清单）\n"
            f"  {st.dim('提示：下一步按回车运行 [7] 4 工况仿真；也可输 o 选 [5] 用 OMEdit 直接查看 model.mo。')}"
        )

    def _handle_run_all_free(self, *, backend: str | None = None) -> tuple[bool, str]:
        st = self.style
        eff_backend = backend or self.default_backend
        t_start = time.perf_counter()
        ok_sim, notes = self._ensure_sim_ready(
            target_label=f"[run] 一键离线闭环 ({eff_backend})",
            backend=eff_backend,
        )
        if not ok_sim:
            return True, "\n".join(notes)

        sysml_sha = _sha256_file_safe(self.project_dir / "model.sysml")
        state = self._inspect_state()
        if state.judge_verdict == "PASS":
            self._reviewed_judge_sha = sysml_sha
            if not state.has_exports:
                self._announce_wait("[9] 导出 5-Sheet Excel / SQLite / 四视图", needs_sysml=True)
                rc1 = self.pack.dispatch_cli("eids-xlsx", [str(self.project_dir)], project_dir=self.project_dir)
                rc2 = self.pack.dispatch_cli("export-eids-db", [str(self.project_dir)], project_dir=self.project_dir)
                rv = self.pack.render_views(self.project_dir)
                notes.append(f"导出交付件（Excel rc={rc1} / SQLite rc={rc2} / {len(rv.svg_paths)} 视图）")
            dt = time.perf_counter() - t_start
            jdata = _read_json_safe(self.project_dir / "judge.json") or {}
            m = jdata.get("metrics_by_key") or {}
            soc_pct = float(m.get("battery.soc_end", 0.0)) * 100.0
            lines = [
                st.ok(f"✓ [run] 一键离线闭环全部通过 PASS！（求解器={eff_backend} · 总耗时 {dt:.1f}s）"),
                f"  执行链条：{' → '.join(notes) if notes else '当前已全部完成（无需重跑）'}",
                f"  核心实测：TWR {float(m.get('propulsion.twr', 0.0)):.2f} ｜ 动态推力裕度 {float(m.get('propulsion.dynamic_thrust_ratio', 0.0)):.2f} ｜ "
                f"落地 SOC {soc_pct:.1f}% ｜ 最低单节端压 {float(m.get('battery.v_cell_min', 0.0)):.3f} V",
                st.dim("  已生成交付件：单机IDS交付表.xlsx ｜ eids_export.sqlite ｜ preview.html ｜ flight_profile.svg ｜ model.mo"),
            ]
            return True, "\n".join(lines)

        dg = self.pack.diagnose(self.project_dir, save=False)
        self._reviewed_judge_sha = sysml_sha
        dt = time.perf_counter() - t_start
        lines = [
            st.err(f"✗ [run] 离线闭环在仿真阶段未通过 FAIL（主因={dg.root_cause_code} · 求解器={eff_backend} · 总耗时 {dt:.1f}s）"),
            f"  执行链条：{' → '.join(notes)}",
            dg.brief_text,
            st.warn(
                f"  ★ 推荐路径 1：输 [11] 一键让 LLM 自主修复（默认 auto-design + {self._sim_engine_label}，单次确认即启动，以完成任务为目标）"
            ),
            st.accent("    路径 2（免费）：输 [5] 手动换套件 / 输 [s] 网页调参"),
        ]
        return True, "\n".join(lines)

    def _handle_switch_kit_or_rotor(self) -> tuple[bool, str]:
        ok_m, notes = self._ensure_model_ready(target_label="[5] 切换套件/构型")
        if not ok_m:
            return True, "\n".join(notes)

        print("\n请选择切换类型：", flush=True)
        print(f"  {self.style.accent('[1]')} 换动力套件 / 电池（kit）", flush=True)
        print(f"  {self.style.accent('[2]')} 切换对称旋翼构型 X4 / X6（rotor）", flush=True)
        mode = self.input_fn("输入编号 [1 / 2] 或 [kit / rotor]（留空取消）：").strip().lower()
        if not mode:
            return True, self.style.dim("[5] 已取消切换。")

        if mode in ("2", "rotor", "构型"):
            print(f"  {self.style.accent('[1]')} X4（对称四旋翼）", flush=True)
            print(f"  {self.style.accent('[2]')} X6（对称六旋翼）", flush=True)
            raw_cfg = self.input_fn("目标构型 [1=X4 / 2=X6]（留空取消）：").strip().upper()
            if not raw_cfg:
                return True, self.style.dim("[5] 已取消构型切换。")
            rcfg = {"1": "X4", "4": "X4", "2": "X6", "6": "X6"}.get(raw_cfg, raw_cfg)
            res = self.pack.run_studio_action(self.project_dir, "switch_rotor_config", {"rotor_config": rcfg})
            return True, self.style.ok(f"✓ [5] {res.get('message', res.get('status'))}")

        if mode not in ("1", "kit", "套件"):
            return True, self.style.warn(f"[5] 未识别切换类型：{mode!r}（请输入 1/kit 或 2/rotor）。")

        cat = load_catalog()
        kits = list(cat.kits_by_id.values())
        batteries = list(cat.batteries_by_id.values())

        print("\n可选标准动力套件（只读 kits.json 菜单）：", flush=True)
        for idx, k in enumerate(kits, 1):
            p = k.get("propeller") or {}
            esc = k.get("esc") or {}
            print(
                f"  [{idx}] {k['kit_id']}  |  {k.get('label', '')} "
                f"({k.get('rated_cells', '?')}S, 桨径 {p.get('diameter_m', '?')}m, 电调 {esc.get('cont_current_max_a', '?')}A)",
                flush=True,
            )
        kid_raw = self.input_fn(f"输入套件编号 [1..{len(kits)}] 或套件 ID（留空保持不变）：").strip()
        kid = ""
        if kid_raw:
            if kid_raw.isdigit() and 1 <= int(kid_raw) <= len(kits):
                kid = str(kits[int(kid_raw) - 1]["kit_id"])
            else:
                kid = kid_raw

        print("\n可选标准 LiPo 电池：", flush=True)
        for idx, b in enumerate(batteries, 1):
            print(
                f"  [{idx}] {b['battery_id']}  |  {b.get('label', '')} "
                f"({b.get('cells', '?')}S {b.get('capacity_ah', '?')}Ah {b.get('cont_c_rate', '?')}C, {b.get('mass_kg', '?')}kg)",
                flush=True,
            )
        bid_raw = self.input_fn(f"输入电池编号 [1..{len(batteries)}] 或电池 ID（留空自动匹配）：").strip()
        bid = ""
        if bid_raw:
            if bid_raw.isdigit() and 1 <= int(bid_raw) <= len(batteries):
                bid = str(batteries[int(bid_raw) - 1]["battery_id"])
            else:
                bid = bid_raw

        params: dict[str, Any] = {}
        if kid:
            params["kit_id"] = kid
        if bid:
            params["battery_id"] = bid
        res = self.pack.run_studio_action(self.project_dir, "switch_kit", params)
        return True, self.style.ok(f"✓ [5] {res.get('message', res.get('status'))}")

    def _handle_import_ids(self) -> tuple[bool, str]:
        ok_m, notes = self._ensure_model_ready(target_label="[6] 导入外部真件单机 IDS 覆写")
        if not ok_m:
            return True, "\n".join(notes)

        ov_path = self.input_fn("外部真件单机 IDS 覆写文件路径（.json / .xlsx，留空取消）：").strip()
        if not ov_path:
            return True, self.style.dim("[6] 已取消导入。")
        from .ids_override import apply_ids_override

        self._announce_wait("[6] 计算真件覆写差异预览", needs_sysml=True)
        prev = apply_ids_override(self.project_dir, Path(ov_path), confirm=False)
        if prev["status"] != "CONFIRMATION_REQUIRED":
            return True, self.style.err(f"[6] 校验失败：{prev.get('errors')}")

        diffs = prev.get("preview", {}).get("diffs") or []
        print(f"\n{self.style.bold('外部真件单机 IDS 变更预览（尚未写入）：')}", flush=True)
        for d in diffs:
            print(
                f"  - {d.get('path')}: {d.get('old_value')} ({d.get('old_origin')}) -> "
                f"{self.style.ok(str(d.get('new_value')))} ({d.get('new_origin')}, ref={d.get('new_origin_ref')})",
                flush=True,
            )
        print("", flush=True)
        ans = self.input_fn(f"共检测到 {len(diffs)} 项变更，是否确认应用并派生新版本？[y/N]：").strip().lower()
        if ans not in ("y", "yes", "确认"):
            return True, self.style.dim("[6] 未确认，已取消写入。")
        applied = apply_ids_override(self.project_dir, Path(ov_path), confirm=True, actor="chat_user")
        return True, self.style.ok(f"✓ [6] {applied.get('message', applied.get('status'))}")

    def _format_llm_card(
        self,
        *,
        cmd: str,
        backend: str,
        rc: int,
        elapsed_s: float,
        auto_authorized: bool,
        auto_cap_label: str,
        prev_trace_sha: str,
    ) -> str:
        st = self.style
        lines: list[str] = []
        if auto_authorized:
            lines.append(
                st.dim(f"  预算护栏：已自动补齐任务级安全上限（{auto_cap_label}，保留有限轮护栏；可用 [10] 随时自定义）")
            )

        trace_path = self.project_dir / "m3_design_trace.json"
        trace_sha_now = _sha256_file_safe(trace_path)
        trace: dict[str, Any] | None = None
        if trace_path.is_file() and (not prev_trace_sha or trace_sha_now != prev_trace_sha):
            trace = _read_json_safe(trace_path)

        jdata = _read_json_safe(self.project_dir / "judge.json") or {}
        budget_after = inspect_budget(self.project_dir, auto_release_unsent=False)
        eng_label = "OpenModelica (omc)" if backend == "omc" else "RK4 (rk4)"

        if trace is not None:
            status = str(trace.get("status") or ("PASS" if rc == 0 else "FAIL"))
            ver = str(trace.get("version_id") or "-")
            mode_zh = "从零自由选型" if trace.get("mode") == "free_selection" else "自主修复闭环"
            hdr_txt = f"[11] LLM {mode_zh} ({cmd}) -> {status}（版本={ver} · 后端={backend} · 耗时 {elapsed_s:.1f}s）"
            if status == "PASS":
                lines.append(st.ok(f"✓ {hdr_txt}"))
            elif status == "EARLY_STOP_INFEASIBLE":
                lines.append(st.warn(f"⚠ {hdr_txt}"))
            else:
                lines.append(st.err(f"✗ {hdr_txt}"))

            cfg = trace.get("final_config") if isinstance(trace.get("final_config"), dict) else {}
            ds = (jdata.get("details") or {}).get("derived_summary") if isinstance(jdata.get("details"), dict) else {}
            rcfg = cfg.get("rotor_config") or (ds.get("rotor_config") if isinstance(ds, dict) else None)
            kid = cfg.get("kit_id") or (ds.get("kit_id") if isinstance(ds, dict) else None)
            bid = cfg.get("battery_id") or (ds.get("battery_id") if isinstance(ds, dict) else None)
            spd = cfg.get("cruise_speed_mps")
            mass = cfg.get("m_total_kg")
            if mass is None and isinstance(ds, dict):
                mass = ds.get("m_total_kg")
            if rcfg and kid and bid:
                spd_s = f" ｜ 巡航 {float(spd):.1f} m/s" if isinstance(spd, (int, float)) else ""
                mass_s = f" ｜ 起飞总重 {float(mass):.3f} kg" if isinstance(mass, (int, float)) else ""
                lines.append(f"  最终选型：{rcfg} / {kid} / {bid}{spd_s}{mass_s}")

            llm_calls = int(trace.get("llm_calls") or 0)
            repairs = int(trace.get("repair_rounds_used") or 0)
            sim_runs = int(trace.get("sim_runs") or 0)
            lines.append(f"  执行轮数：LLM 调用 {llm_calls} 次 ｜ 修复轮数 {repairs} 轮 ｜ 仿真 {sim_runs} 次")

            reqs = jdata.get("requirements") if isinstance(jdata.get("requirements"), dict) else {}
            m = jdata.get("metrics_by_key") if isinstance(jdata.get("metrics_by_key"), dict) else {}
            if reqs or m:
                passed_n = sum(
                    1 for r in reqs.values() if isinstance(r, dict) and str(r.get("status") or "").upper() == "PASS"
                )
                j_verdict = str(jdata.get("verdict") or status).upper()
                j_backend = str(jdata.get("backend") or backend).lower()
                j_eng = "真 OpenModelica" if j_backend == "omc" else "RK4"
                xc = trace.get("last_crosscheck") if isinstance(trace.get("last_crosscheck"), dict) else None
                xc_s = f" ｜ OMC+RK4 核验={xc.get('crosscheck_status')}" if xc and xc.get("crosscheck_status") else ""
                metric_parts: list[str] = []
                if "propulsion.twr" in m:
                    metric_parts.append(f"TWR {float(m['propulsion.twr']):.2f}")
                if "battery.soc_end" in m:
                    metric_parts.append(f"SOC {float(m['battery.soc_end']) * 100.0:.1f}%")
                if "battery.v_cell_min" in m:
                    metric_parts.append(f"最低单节 {float(m['battery.v_cell_min']):.3f} V")
                metric_s = ("（" + " · ".join(metric_parts) + "）") if metric_parts else ""
                req_s = f" {passed_n}/{len(reqs)} 项 PASS" if reqs else ""
                lines.append(f"  仿真结论：{j_eng} {j_verdict}{req_s}{metric_s}{xc_s}")

            run_cost = str(trace.get("total_cost_usd") or "0")
            lines.append(
                f"  实际花费：本次 US${run_cost} ｜ 项目累计 US${budget_after.spent_cost_usd} / 上限 US${budget_after.max_cost_usd}"
                f"（请求 {budget_after.requests_used}/{budget_after.max_requests}）"
            )
            if trace.get("message"):
                lines.append(st.dim(f"  摘要：{trace['message']}"))
            if status == "PASS":
                lines.append(
                    st.accent(
                        "  下一步：可输 [s] 打开网页 Studio 核对四视图与曲线，按 [回车] 执行 [8] 查验判读，或输 [9] 导出交付件。"
                    )
                )
            return "\n".join(lines)

        # Fallback when dispatch_cli did not produce a fresh trace file (e.g. error or mocked CLI)
        base_line = f"[11] {cmd} 完成（backend={backend}, rc={rc} · 耗时 {elapsed_s:.1f}s）"
        lines.append(st.ok(f"✓ {base_line}") if rc == 0 else st.err(f"✗ {base_line}"))
        lines.append(
            f"  当前预算（{eng_label}）：已用 US${budget_after.spent_cost_usd} / 上限 US${budget_after.max_cost_usd}"
            f"（请求 {budget_after.requests_used}/{budget_after.max_requests}）"
        )
        return "\n".join(lines)

    def _format_propose_card(
        self,
        *,
        res: dict[str, Any] | None,
        rc: int,
        elapsed_s: float,
        auto_authorized: bool,
        auto_cap_label: str,
        studio_msg: str = "",
        studio_url: str = "",
    ) -> str:
        st = self.style
        lines: list[str] = []
        if auto_authorized:
            lines.append(
                st.dim(
                    f"  预算护栏：已自动补齐任务级安全上限（{auto_cap_label}；输出 Token 按官方最大 {DEFAULT_MAX_TOKENS} 放开，仅以金额与次数为护栏）"
                )
            )
        budget_after = inspect_budget(self.project_dir, auto_release_unsent=False)

        if res is None:
            base = f"[11] LLM 阶段 1 选型提案结束（rc={rc} · 耗时 {elapsed_s:.1f}s）"
            lines.append(st.ok(f"✓ {base}") if rc == 0 else st.err(f"✗ {base}"))
            lines.append(
                f"  当前预算：已用 US${budget_after.spent_cost_usd} / 上限 US${budget_after.max_cost_usd}"
                f"（请求 {budget_after.requests_used}/{budget_after.max_requests}）"
            )
            return "\n".join(lines)

        status = str(res.get("status") or ("PROPOSED" if rc == 0 else "ERROR"))
        ver = str(res.get("version_id") or "-")
        if status == "PROPOSED":
            lines.append(
                st.ok(
                    f"✓ [11] LLM 阶段 1 选型提案完成（版本={ver} · 仅建正本与完善简表，未自动确认/装配/仿真 · 耗时 {elapsed_s:.1f}s）"
                )
            )
            cfg = res.get("proposed_config") if isinstance(res.get("proposed_config"), dict) else {}
            if cfg:
                kit_lbl = cfg.get("kit_label") or cfg.get("kit_id")
                bat_lbl = cfg.get("battery_label") or cfg.get("battery_id")
                lines.append(f"  LLM 补齐 B 区配置：构型 {cfg.get('rotor_config')} ｜ 动力套件 {cfg.get('kit_id')}（{kit_lbl}）")
                lines.append(
                    f"  电池与几何：电池 {cfg.get('battery_id')}（{bat_lbl}） ｜ "
                    f"自动推导轴距 {float(cfg.get('wheelbase_m', 0.0)):.2f} m ｜ "
                    f"巡航速度 {float(cfg.get('cruise_speed_mps', 0.0)):.1f} m/s"
                )
                tip_mm = float(cfg.get("tip_clearance_m", 0.0)) * 1000.0
                lines.append(
                    f"  确定性预估：起飞总重 {float(cfg.get('m_total_kg', 0.0)):.3f} kg ｜ "
                    f"静态推重比 {float(cfg.get('twr_static', 0.0)):.2f} ｜ 桨尖间隙 {tip_mm:.1f} mm"
                )
            rationale = str(res.get("rationale") or "").strip()
            if rationale:
                lines.append(f"  LLM 选型理由：{rationale}")
            backup_name = str(res.get("spec_backup_file") or "").strip()
            backup_txt = f"（原留空简表已备份为 {backup_name}）" if backup_name else ""
            lines.append(
                st.dim(
                    f"  表/正本同步：已将完整 12 格方案写回 无人机任务简表.xlsx{backup_txt}，并生成唯一正本 model.sysml（{ver}）。"
                )
            )
            run_cost = str(res.get("total_cost_usd") or "0")
            lines.append(
                f"  实际花费：本次 US${run_cost}（输入 {int(res.get('input_tokens') or 0)} / 输出 {int(res.get('output_tokens') or 0)} tok） ｜ "
                f"项目累计 US${budget_after.spent_cost_usd} / 上限 US${budget_after.max_cost_usd}"
                f"（请求 {budget_after.requests_used}/{budget_after.max_requests}；输出 Token 按官方最大 {DEFAULT_MAX_TOKENS} 放开）"
            )
            if studio_msg:
                lines.append(studio_msg)
            url_hint = f"（{studio_url}）" if studio_url else ""
            lines.append(
                st.accent(
                    f"  ★ LLM 已完善方案并生成正本 model.sysml，可修改网页图已就绪{url_hint}——请先看图核对"
                    "（支持在网页里直接微调参数/看底部双向源码）；确认满意后，回终端按 [回车] 执行 [c] 锁定确认并装配 model.mo，"
                    f"再按 [回车] 运行 [7] 真 {self._sim_engine_label} 仿真！"
                )
            )
            return "\n".join(lines)

        if status == "EARLY_STOP_INFEASIBLE":
            lines.append(st.warn(f"⚠ [11] LLM 阶段 1 选型提案 -> EARLY_STOP_INFEASIBLE（0 API 费用 · 耗时 {elapsed_s:.1f}s）"))
        else:
            lines.append(st.err(f"✗ [11] LLM 阶段 1 选型提案 -> {status}（耗时 {elapsed_s:.1f}s）"))
        if res.get("message"):
            lines.append(f"  摘要：{res['message']}")
        run_cost = str(res.get("total_cost_usd") or "0")
        lines.append(
            f"  实际花费：本次 US${run_cost} ｜ 项目累计 US${budget_after.spent_cost_usd} / 上限 US${budget_after.max_cost_usd}"
            f"（请求 {budget_after.requests_used}/{budget_after.max_requests}）"
        )
        return "\n".join(lines)

    def _handle_paid_llm(self, *, extra_arg: str = "") -> tuple[bool, str]:
        st = self.style
        arg_tokens = [tok for tok in extra_arg.strip().lower().split() if tok]
        if "omc" in arg_tokens:
            backend = "omc"
        elif "rk4" in arg_tokens:
            backend = "rk4"
        else:
            backend = self.default_backend
        backend_label = "本机真 OpenModelica (omc)" if backend == "omc" else "纯 Python RK4 (rk4)"

        # If neither model.sysml nor spec_record.json exists yet, read spec first (0 API cost)
        # so an all-blank Section A Excel is intercepted before any paid prompt!
        if not (self.project_dir / "model.sysml").is_file() and not (self.project_dir / "spec_record.json").is_file():
            t_r = time.perf_counter()
            sr = self.pack.read_spec(self.project_dir)
            dt_r = time.perf_counter() - t_r
            if sr.status != "ok":
                return True, self._format_read_card(sr, dt_r)

        spec_rec = _read_json_safe(self.project_dir / "spec_record.json") or {}
        has_sysml = (self.project_dir / "model.sysml").is_file()
        b_blank = bool(spec_rec.get("b_section_unspecified")) and not has_sysml

        force_auto = any(t in ("auto", "auto-design") for t in arg_tokens)
        force_design = "design" in arg_tokens
        force_propose = "propose" in arg_tokens

        if force_auto:
            cmd = "auto-design"
        elif force_design:
            cmd = "design"
        elif force_propose:
            if has_sysml:
                return True, st.warn(
                    "[11] 当前项目已存在正本 model.sysml（无需再执行阶段 1 propose）；"
                    "若仿真未通过请直接输 11 运行自主修复闭环，或输 s 在网页微调参数。"
                )
            cmd = "propose"
        else:
            cmd = "propose" if b_blank else "auto-design"

        budget_res = inspect_budget(self.project_dir, auto_release_unsent=False)
        if budget_res.status == "unresolved_slots_blocked":
            names = "、".join(
                str(s.get("rel_path") or s.get("name") or "") for s in budget_res.unresolved_slots
            )
            return True, st.err(
                f"✗ [11] 存在未明预算回执槽位（{names}），已拦截在线调用；请先选 [12] 保守结算后再试。"
            )
        if budget_res.status == "budget_exhausted":
            return True, st.err(
                f"✗ [11] 当前预算额度已耗尽（已用 US${budget_res.spent_cost_usd} / 上限 US${budget_res.max_cost_usd}，"
                f"请求 {budget_res.requests_used}/{budget_res.max_requests}）；请先选 [10] 自定义提升预算上限。"
            )
        if budget_res.status == "budget_binding_mismatch":
            return True, st.err(
                f"✗ [11] 当前预算策略绑定了旧版 model.sysml 哈希（{budget_res.message}）；请先选 [10] 重新授权。"
            )
        if (
            budget_res.status == "ok"
            and budget_res.max_output_tokens_per_req > 0
            and budget_res.max_output_tokens_per_req < DEFAULT_MAX_TOKENS
        ):
            return True, st.err(
                f"✗ [11] 当前预算策略的单次输出 Token 上限为 {budget_res.max_output_tokens_per_req}，"
                f"低于官方最大 {DEFAULT_MAX_TOKENS}（会导致出站被截断拦截）；请先选 [10] authorize 重新授权放开官方上限。"
            )

        auto_max_cost = "5.00"
        auto_max_requests = "20"
        needs_auto_auth = budget_res.status == "budget_authorization_required"
        if needs_auto_auth:
            budget_note = (
                f"尚未授权 → 确认后自动写入任务级安全上限（US${auto_max_cost} / {auto_max_requests} 次请求，"
                "完整记录实际花费并保留有限轮防无限重试护栏；随时可用 [10] 自定义）"
            )
        else:
            budget_note = (
                f"已用 US${budget_res.spent_cost_usd} / 上限 US${budget_res.max_cost_usd}，"
                f"请求 {budget_res.requests_used}/{budget_res.max_requests}"
            )

        token_note = f"输出 Token 按官方最大 {DEFAULT_MAX_TOKENS} 放开，仅以金额与次数为护栏（绝不人为压低 Token）"
        if cmd == "propose":
            print(
                f"\n{st.warn('【付费操作确认】即将召唤在线 DeepSeek API 执行阶段 1「LLM 自由选型提案 + 完善简表 + 生成规范正本 model.sysml（v1）」。')}\n"
                "  执行策略：propose（仅选型出图，绝不自动确认/装配/仿真；完成后自动启动可修改网页 V15 Studio 供你审阅微调）\n"
                f"  提示：如后续仿真 FAIL，输 11 会走自主修复闭环；高级用户输 11 auto 可一步全自动跑完。\n"
                f"  预算护栏：{budget_note}\n"
                f"  Token 策略：{token_note}",
                flush=True,
            )
        else:
            goal_label = "全自动从零选型 + 仿真闭环" if b_blank else "自主修复闭环（读物理诊断自动修绿）"
            print(
                f"\n{st.warn(f'【付费操作确认】即将一键召唤在线 DeepSeek API 执行无人机{goal_label}。')}\n"
                f"  执行策略：{cmd} ｜ 仿真后端：{backend_label}\n"
                f"  预算护栏：{budget_note}\n"
                f"  Token 策略：{token_note}",
                flush=True,
            )

        confirm = self.input_fn("  输入 y / yes / 确认 立即启动，输入其他或直接回车取消（零调用）：").strip().lower()
        if confirm not in ("yes", "y", "确认"):
            return True, st.dim("[11] 已取消付费调用（US$0.00）。")

        auto_authorized = False
        if needs_auto_auth:
            auth_rc = self.pack.dispatch_cli(
                "authorize",
                [
                    str(self.project_dir),
                    "--max-cost",
                    auto_max_cost,
                    "--max-requests",
                    auto_max_requests,
                    "--max-output-tokens",
                    str(DEFAULT_MAX_TOKENS),
                    "--max-input-tokens",
                    str(DEFAULT_MAX_INPUT_TOKENS_PER_REQ),
                    "--approval-note",
                    "chat_one_click_auto_authorize",
                ],
                project_dir=self.project_dir,
            )
            if auth_rc != 0:
                return True, st.err(f"✗ [11] 自动补齐任务级预算授权失败（rc={auth_rc}），已取消在线调用。")
            auto_authorized = True

        if cmd == "propose":
            self._announce_wait("[11] LLM 阶段 1 自由选型提案（生成正本 model.sysml + 完善简表）", needs_sysml=True)
            propose_trace_path = self.project_dir / PROPOSE_TRACE_FILENAME
            prev_propose_sha = _sha256_file_safe(propose_trace_path)
            t0 = time.perf_counter()
            res_dict: dict[str, Any] | None = None
            if self._llm_client is not None:
                res_dict = self.pack.propose_design(
                    self.project_dir,
                    llm_client=self._llm_client,
                    budget_project_dir=self.project_dir,
                )
                rc = 0 if res_dict.get("status") in ("PROPOSED", "EARLY_STOP_INFEASIBLE") else 1
            else:
                rc = self.pack.dispatch_cli(
                    "propose",
                    [str(self.project_dir)],
                    project_dir=self.project_dir,
                )
                new_sha = _sha256_file_safe(propose_trace_path)
                if propose_trace_path.is_file() and (not prev_propose_sha or new_sha != prev_propose_sha):
                    res_dict = _read_json_safe(propose_trace_path)
            dt = time.perf_counter() - t0

            studio_msg = ""
            studio_url = ""
            if res_dict is not None and res_dict.get("status") == "PROPOSED" and (self.project_dir / "model.sysml").is_file():
                try:
                    studio_msg = self.start_studio(open_browser=True)
                    if self.studio_server is not None:
                        studio_url = self.studio_server.base_url
                except Exception as exc:
                    studio_msg = st.warn(f"[Studio] 自动启动降级（可稍后手动输 s 打开）：{exc}")

            return True, self._format_propose_card(
                res=res_dict,
                rc=rc,
                elapsed_s=dt,
                auto_authorized=auto_authorized,
                auto_cap_label=f"US${auto_max_cost} / {auto_max_requests} 次",
                studio_msg=studio_msg,
                studio_url=studio_url,
            )

        self._announce_wait(
            f"[11] LLM {cmd} ({backend})",
            needs_sysml=True,
            is_omc=(backend == "omc"),
        )
        trace_path = self.project_dir / "m3_design_trace.json"
        prev_trace_sha = _sha256_file_safe(trace_path)
        t0 = time.perf_counter()
        rc = self.pack.dispatch_cli(
            cmd,
            [str(self.project_dir), "--backend", backend],
            project_dir=self.project_dir,
        )
        dt = time.perf_counter() - t0
        return True, self._format_llm_card(
            cmd=cmd,
            backend=backend,
            rc=rc,
            elapsed_s=dt,
            auto_authorized=auto_authorized,
            auto_cap_label=f"US${auto_max_cost} / {auto_max_requests} 次",
            prev_trace_sha=prev_trace_sha,
        )

    def handle_choice(self, raw: str) -> tuple[bool, str]:
        choice = raw.strip().lower()
        if choice in ("0", "q", "quit", "exit", "退出"):
            stop_msg = ""
            if self.studio_server is not None:
                stop_msg = f"\n{self.stop_studio()}"
            return False, f"已退出多旋翼无人机交互工作台。{stop_msg}"
        if choice in ("cls", "clear", "清屏"):
            _clear_terminal_screen()
            return True, self.render_menu()
        if choice in ("h", "help", "帮助"):
            return True, self.render_help_cheatsheet()
        if choice in ("m", "menu", "菜单"):
            return True, self.render_menu()
        if choice in ("a", "all", "展开", "收起"):
            self.show_all_menu = not self.show_all_menu
            return True, self.render_menu()
        if choice == "":
            state = self._inspect_state()
            rec = state.recommended_key
            if rec and rec in _ACTION_BY_KEY and not _ACTION_BY_KEY[rec].is_paid:
                choice = rec
            elif state.stage == "ready_for_llm_selection":
                return True, self.style.warn(
                    "当前为 B 区留空模式，下一步为付费操作 [11] LLM 从零选型（空回车绝不会静默触发付费调用）；"
                    "请输入 11 并单次确认启动，或输 o 4 在简表 B 区补填初始草图。"
                )
            else:
                return True, self.style.ok(
                    "✓ 7 步主流程已全部完成，无需重复执行；可选：① 输 o 打开文件编号菜单  ② 输 s 开网页 Studio  ③ 输 q 返回新建下个项目。"
                )

        try:
            return self._dispatch_choice(choice)
        except SystemExit as exc:
            return True, self.style.err(f"[错误] 选项 {choice!r} 命令参数异常（code={exc.code}，工作台保持运行）。")
        except Exception as exc:
            return True, self.style.err(f"[错误] 执行选项 {choice!r} 失败（已拦截，工作台保持运行）：{exc}")

    def _dispatch_choice(self, choice: str) -> tuple[bool, str]:
        if choice in ("run", "auto", "go", "一键"):
            return self._handle_run_all_free(backend=self.default_backend)
        if choice in ("run omc", "auto omc", "go omc"):
            return self._handle_run_all_free(backend="omc")
        if choice in ("run rk4", "auto rk4", "go rk4"):
            return self._handle_run_all_free(backend="rk4")
        if choice == "o" or choice == "open" or choice.startswith("o ") or choice.startswith("open "):
            arg = choice.split(" ", 1)[1] if " " in choice else ""
            return self._handle_open_file(arg)
        if choice in ("s", "studio"):
            if self.studio_server is not None:
                return True, self.stop_studio()
            return True, self.start_studio()
        if choice == "studio-stop":
            return True, self.stop_studio()
        if choice in ("c", "confirm", "assemble", "generate"):
            return self._handle_confirm_and_assemble()
        if choice == "1":
            t0 = time.perf_counter()
            rc = self.pack.dispatch_cli("status", [str(self.project_dir)], project_dir=self.project_dir)
            dt = time.perf_counter() - t0
            return True, self.style.ok(f"✓ [1] status 完成（rc={rc} · 耗时 {dt:.2f}s）")
        if choice == "2":
            t0 = time.perf_counter()
            sr = self.pack.read_spec(self.project_dir)
            dt = time.perf_counter() - t0
            self._preflight_passed_in_session = False
            self._preflight_blocked_in_session = False
            return True, self._format_read_card(sr, dt)
        if choice == "3":
            t0 = time.perf_counter()
            pf = self.pack.preflight(self.project_dir)
            dt = time.perf_counter() - t0
            passed = (pf.status == "PASS" and pf.blocking_count == 0)
            self._preflight_passed_in_session = passed
            self._preflight_blocked_in_session = not passed
            title = f"[3] preflight -> {pf.status}（阻塞 {pf.blocking_count}，警告 {pf.warning_count} · 耗时 {dt:.2f}s）"
            lines = [self.style.ok(f"✓ {title}") if passed else self.style.err(f"✗ {title}")]
            lines.extend(_format_preflight_issues(pf))
            if passed:
                if (pf.details or {}).get("b_section_unspecified"):
                    lines.append(
                        self.style.accent(
                            "  全菜单可行域快筛通过：当前任务在只读套件库中存在可行解；B 区留空，可直接输 [11] 由 LLM 完善方案、"
                            "生成正本 model.sysml 并自动打开可修改网页 Studio 出图待确认（高级用户输 11 auto 可一步全自动跑完）。"
                        )
                    )
                else:
                    lines.append(self.style.dim("  跨单机电压窗 / 电流余量 / 桨尖间隙全部合规。"))
                    lines.append(
                        self.style.accent(
                            "  网页 Studio 衔接：按 [回车] 执行 [4] 建好正本 model.sysml 即可输 [s] 打开可修改网页 Studio 看四视图与改参"
                            "（也可现在直接输 [s] 自动建正本并启动 Studio）。"
                        )
                    )
            return True, "\n".join(lines)
        if choice == "4":
            self._announce_wait("[4] 生成规范正本 model.sysml", needs_sysml=True)
            t0 = time.perf_counter()
            sb = self.pack.build_sysml(self.project_dir)
            dt = time.perf_counter() - t0
            return True, self._format_build_card(sb, dt)
        if choice == "5":
            return self._handle_switch_kit_or_rotor()
        if choice == "6":
            return self._handle_import_ids()
        if choice in ("7", "7 omc", "omc", "7 rk4", "rk4"):
            if "omc" in choice:
                backend = "omc"
            elif "rk4" in choice:
                backend = "rk4"
            else:
                backend = self.default_backend
            ok_a, notes = self._ensure_assembled_ready(target_label=f"[7] 运行 4 工况动态仿真 ({backend})")
            if not ok_a:
                return True, "\n".join(notes)
            self._announce_wait(
                f"[7] 运行 4 工况动态仿真 ({backend})",
                needs_sysml=True,
                is_omc=(backend == "omc"),
            )
            t0 = time.perf_counter()
            sim = self.pack.run_simulation(self.project_dir, backend=backend)
            dt = time.perf_counter() - t0
            return True, self._format_sim_card(sim, backend, dt, notes)
        if choice == "8":
            ok_sim, notes = self._ensure_sim_ready(target_label="[8] 定量判读与物理诊断")
            if not ok_sim:
                return True, "\n".join(notes)
            jr = self.pack.judge(self.project_dir, recompute=False)
            dg = self.pack.diagnose(self.project_dir, save=False)
            self._reviewed_judge_sha = _sha256_file_safe(self.project_dir / "model.sysml")
            prefix = (self.style.dim("  已自动补齐：" + " → ".join(notes)) + "\n") if notes else ""
            hdr = f"[8] judge={jr.status} | diagnose={dg.root_cause_code}"
            styled_hdr = self.style.ok(f"✓ {hdr}") if str(jr.status).upper() == "PASS" else self.style.err(f"✗ {hdr}")
            extra_fail = ""
            if str(jr.status).upper() != "PASS":
                extra_fail = (
                    "\n"
                    + self.style.warn(
                        f"  ★ 推荐路径 1：输 [11] 一键让 LLM 自主修复（默认 auto-design + {self._sim_engine_label}，单次确认即启动，以完成任务为目标）"
                    )
                    + "\n"
                    + self.style.accent("    路径 2（免费）：按 [回车] 输 [5] 手动换套件 / 输 [s] 网页调参")
                )
            return True, f"{prefix}{styled_hdr}\n{dg.brief_text}{extra_fail}"
        if choice == "9":
            ok_m, notes = self._ensure_model_ready(target_label="[9] 导出交付件")
            if not ok_m:
                return True, "\n".join(notes)
            self._announce_wait("[9] 导出 5-Sheet Excel / SQLite / 离线四视图", needs_sysml=True)
            t0 = time.perf_counter()
            rc1 = self.pack.dispatch_cli("eids-xlsx", [str(self.project_dir)], project_dir=self.project_dir)
            rc2 = self.pack.dispatch_cli("export-eids-db", [str(self.project_dir)], project_dir=self.project_dir)
            rv = self.pack.render_views(self.project_dir)
            dt = time.perf_counter() - t0
            prefix = (self.style.dim("  已自动补齐：" + " → ".join(notes)) + "\n") if notes else ""
            summary = (
                f"{prefix}{self.style.ok(f'✓ [9] 导出完成（耗时 {dt:.1f}s）：eids-xlsx rc={rc1}，export-eids-db rc={rc2}，render_views={rv.status}（{len(rv.svg_paths)} 视图）')}\n"
                f"  交付文件：单机IDS交付表.xlsx ｜ eids_export.sqlite ｜ preview.html（输 o 弹出编号菜单直接打开）"
            )
            return True, summary
        if choice == "10":
            sub = self.input_fn("输入预算操作 [status / authorize]（默认 status）：").strip().lower() or "status"
            if sub in ("authorize", "auth", "授权"):
                print(
                    self.style.dim(
                        f"  Token 策略：输出 Token 按官方最大 {DEFAULT_MAX_TOKENS} 放开，仅以最大金额（USD）与请求次数为护栏。"
                    ),
                    flush=True,
                )
                max_cost = self.input_fn("最大预算金额 USD（默认 2.00）：").strip() or "2.00"
                max_req = self.input_fn("最大请求次数（默认 10）：").strip() or "10"
                note = self.input_fn("批准说明（默认 chat_user_authorized）：").strip() or "chat_user_authorized"
                rc = self.pack.dispatch_cli(
                    "authorize",
                    [
                        str(self.project_dir),
                        "--max-cost",
                        max_cost,
                        "--max-requests",
                        max_req,
                        "--max-output-tokens",
                        str(DEFAULT_MAX_TOKENS),
                        "--max-input-tokens",
                        str(DEFAULT_MAX_INPUT_TOKENS_PER_REQ),
                        "--approval-note",
                        note,
                    ],
                    project_dir=self.project_dir,
                )
                return True, self.style.ok(
                    f"✓ [10] authorize 完成（rc={rc}；输出 Token 按官方最大 {DEFAULT_MAX_TOKENS} 放开，仅以金额与次数为护栏）"
                )
            rc = self.pack.dispatch_cli("budget-status", [str(self.project_dir)], project_dir=self.project_dir)
            return True, self.style.ok(f"✓ [10] budget-status 完成（rc={rc}）")
        if choice == "11" or choice.startswith("11 "):
            arg = choice.split(" ", 1)[1] if " " in choice else ""
            return self._handle_paid_llm(extra_arg=arg)
        if choice == "12":
            slot = self.input_fn("待保守结算的槽位路径（相对项目目录或绝对路径，留空取消）：").strip()
            if not slot:
                return True, self.style.dim("[12] 已取消保守结算。")
            actor = self.input_fn("操作人 actor（默认 chat_operator）：").strip() or "chat_operator"
            note = self.input_fn("结算原因说明：").strip()
            rc = self.pack.dispatch_cli(
                "settle-budget-slot",
                [str(self.project_dir), "--slot", slot, "--actor", actor, "--note", note],
                project_dir=self.project_dir,
            )
            return True, f"[12] settle-budget-slot 完成（rc={rc}）"

        return True, self.style.warn(f"未识别选项：{choice!r}（回车执行推荐步，输 h 看命令速查，或输 1-12 / c / s / o / run / q）")

    def run(self) -> int:
        print(self.render_menu(), flush=True)
        try:
            while True:
                try:
                    raw = self.input_fn(self.prompt_text)
                except (EOFError, KeyboardInterrupt):
                    break
                keep, out = self.handle_choice(raw)
                if out:
                    low = raw.strip().lower()
                    if low in ("m", "menu", "h", "help", "菜单", "帮助", "a", "all", "展开", "收起", "cls", "clear", "清屏"):
                        print(out, flush=True)
                    else:
                        print(f"\n{self.style.dim(_DIVIDER_BAR)}\n{out}", flush=True)
                        if keep:
                            print(self.render_step_footer(), flush=True)
                if not keep:
                    break
        finally:
            if self.studio_server is not None:
                self.stop_studio()
        return 0


__all__ = ["MultirotorChatShell"]
