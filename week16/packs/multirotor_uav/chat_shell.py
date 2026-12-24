"""Offline 1-9 numbered interactive shell for ``multirotor_uav`` (thin CLI wrapper, testable via ``input_fn``)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .pack import MultirotorUavPack


class MultirotorChatShell:
    """Thin 1-9 numbered interactive shell forwarding every operation to ``MultirotorUavPack``."""

    def __init__(
        self,
        pack: MultirotorUavPack,
        project_dir: Path,
        *,
        input_fn: Callable[[str], str] = input,
    ) -> None:
        self.pack = pack
        self.project_dir = Path(project_dir).resolve()
        self.input_fn = input_fn

    def render_menu(self) -> str:
        return "\n".join([
            f"================ V15 多旋翼无人机交互工作台 ({self.project_dir.name}) ================",
            "  [1] 查看项目状态与当前配置 (status)",
            "  [2] 读取 12 格任务简表 (read)",
            "  [3] 0 费用前置快筛与接口体检 (preflight)",
            "  [4] 生成/重建规范正本 model.sysml (build-sysml)",
            "  [5] 切换动力套件/电池或四/六旋翼 (switch-kit / switch-rotor)",
            "  [6] 导入外部真件单机 IDS 覆写 (import-ids)",
            "  [7] 人工确认并运行动态仿真 (confirm + simulate)",
            "  [8] 查看定量判读与只读诊断 (judge + diagnose)",
            "  [9] 导出交付件（5-Sheet Excel / SQLite / 离线四视图）",
            "  [10] 预算授权与状态查看 (authorize / budget-status)",
            "  [11] LLM 选型设计与有限轮自主修复闭环 (design / auto-design)",
            "  [12] 人工保守结算未明预算槽位 (settle-budget-slot)",
            "  [0 / q] 退出",
        ])

    def handle_choice(self, raw: str) -> tuple[bool, str]:
        choice = raw.strip().lower()
        if choice in ("0", "q", "quit", "exit"):
            return False, "已退出多旋翼无人机交互工作台。"
        if choice in ("", "m", "menu", "h", "help"):
            return True, self.render_menu()

        try:
            return self._dispatch_choice(choice)
        except SystemExit as exc:
            return True, f"[错误] 选项 {choice!r} 命令参数异常（code={exc.code}，工作台保持运行）。"
        except Exception as exc:
            return True, f"[错误] 执行选项 {choice!r} 失败（已拦截，工作台保持运行）：{exc}"

    def _dispatch_choice(self, choice: str) -> tuple[bool, str]:
        if choice == "1":
            rc = self.pack.dispatch_cli("status", [str(self.project_dir)], project_dir=self.project_dir)
            return True, f"[1] status 完成（rc={rc}）"
        if choice == "2":
            sr = self.pack.read_spec(self.project_dir)
            return True, f"[2] read_spec -> {sr.status}（已填 {sr.filled_fields}/{sr.total_fields} 格）"
        if choice == "3":
            pf = self.pack.preflight(self.project_dir)
            return True, f"[3] preflight -> {pf.status}（阻塞 {pf.blocking_count}，警告 {pf.warning_count}）"
        if choice == "4":
            sb = self.pack.build_sysml(self.project_dir)
            if sb.status == "overwrite_blocked":
                return True, f"[4] build_sysml -> overwrite_blocked（检测到 model.sysml 已有手工/版本变更，已拦截静默覆盖）"
            return True, f"[4] build_sysml -> {sb.status}（parse={sb.parse_mode}, pkg={sb.package_name}）"
        if choice == "5":
            mode = self.input_fn("输入切换类型 [kit / rotor]：").strip().lower()
            if mode == "rotor":
                rcfg = self.input_fn("目标构型 [X4 / X6]：").strip().upper()
                res = self.pack.run_studio_action(self.project_dir, "switch_rotor_config", {"rotor_config": rcfg})
                return True, f"[5] {res.get('message', res.get('status'))}"
            kid = self.input_fn("目标套件 ID（留空保持不变）：").strip()
            bid = self.input_fn("目标电池 ID（留空自动匹配）：").strip()
            params = {}
            if kid:
                params["kit_id"] = kid
            if bid:
                params["battery_id"] = bid
            res = self.pack.run_studio_action(self.project_dir, "switch_kit", params)
            return True, f"[5] {res.get('message', res.get('status'))}"
        if choice == "6":
            ov_path = self.input_fn("外部真件单机 IDS 覆写文件路径（.json / .xlsx）：").strip()
            if not ov_path:
                return True, "[6] 已取消导入。"
            from .ids_override import apply_ids_override

            prev = apply_ids_override(self.project_dir, Path(ov_path), confirm=False)
            if prev["status"] != "CONFIRMATION_REQUIRED":
                return True, f"[6] 校验失败：{prev.get('errors')}"
            ans = self.input_fn(f"检测到 {len(prev['preview']['diffs'])} 项变更，是否确认应用并派生新版本？[y/N]：").strip().lower()
            if ans not in ("y", "yes"):
                return True, "[6] 未确认，已取消写入。"
            applied = apply_ids_override(self.project_dir, Path(ov_path), confirm=True, actor="chat_user")
            return True, f"[6] {applied.get('message', applied.get('status'))}"
        if choice == "7":
            conf = self.pack.confirm_design(self.project_dir, actor="chat_user", note="interactive_confirm")
            if conf.status != "CONFIRMED":
                return True, f"[7] 确认失败：{conf.issues}"
            sim = self.pack.run_simulation(self.project_dir)
            return True, f"[7] 仿真完成 -> {sim.status}（通过工况 {sim.passed_count}/{sim.scenario_count}）"
        if choice == "8":
            jr = self.pack.judge(self.project_dir, recompute=False)
            dg = self.pack.diagnose(self.project_dir, save=False)
            return True, f"[8] judge={jr.status} | diagnose={dg.root_cause_code}\n{dg.brief_text}"
        if choice == "9":
            rc1 = self.pack.dispatch_cli("eids-xlsx", [str(self.project_dir)], project_dir=self.project_dir)
            rc2 = self.pack.dispatch_cli("export-eids-db", [str(self.project_dir)], project_dir=self.project_dir)
            rv = self.pack.render_views(self.project_dir)
            return True, (
                f"[9] 导出完成：eids-xlsx rc={rc1}，export-eids-db rc={rc2}，"
                f"render_views={rv.status}（{len(rv.svg_paths)} 视图）"
            )
        if choice == "10":
            sub = self.input_fn("输入预算操作 [status / authorize]（默认 status）：").strip().lower() or "status"
            if sub == "authorize":
                max_cost = self.input_fn("最大预算金额 USD（默认 2.00）：").strip() or "2.00"
                note = self.input_fn("批准说明（默认 chat_user_authorized）：").strip() or "chat_user_authorized"
                rc = self.pack.dispatch_cli(
                    "authorize",
                    [str(self.project_dir), "--max-cost", max_cost, "--approval-note", note],
                    project_dir=self.project_dir,
                )
                return True, f"[10] authorize 完成（rc={rc}）"
            rc = self.pack.dispatch_cli("budget-status", [str(self.project_dir)], project_dir=self.project_dir)
            return True, f"[10] budget-status 完成（rc={rc}）"
        if choice == "11":
            sub = self.input_fn("输入模式 [auto-design / design]（默认 auto-design）：").strip().lower() or "auto-design"
            cmd = "design" if sub == "design" else "auto-design"
            backend = self.input_fn("仿真后端 [rk4 / omc]（默认 rk4）：").strip().lower() or "rk4"
            rc = self.pack.dispatch_cli(
                cmd,
                [str(self.project_dir), "--backend", backend],
                project_dir=self.project_dir,
            )
            return True, f"[11] {cmd} 完成（rc={rc}）"
        if choice == "12":
            slot = self.input_fn("待保守结算的槽位路径（相对项目目录或绝对路径）：").strip()
            if not slot:
                return True, "[12] 已取消保守结算。"
            actor = self.input_fn("操作人 actor（默认 chat_operator）：").strip() or "chat_operator"
            note = self.input_fn("结算原因说明：").strip()
            rc = self.pack.dispatch_cli(
                "settle-budget-slot",
                [str(self.project_dir), "--slot", slot, "--actor", actor, "--note", note],
                project_dir=self.project_dir,
            )
            return True, f"[12] settle-budget-slot 完成（rc={rc}）"

        return True, f"未识别选项：{choice!r}（请输入 1-12 或 q）"

    def run(self) -> int:
        print(self.render_menu(), flush=True)
        while True:
            try:
                raw = self.input_fn("uav> ")
            except (EOFError, KeyboardInterrupt):
                break
            keep, out = self.handle_choice(raw)
            if out:
                print(out, flush=True)
            if not keep:
                break
        return 0


__all__ = ["MultirotorChatShell"]
