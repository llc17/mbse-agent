"""V15 Lightweight Domain-Selection & Handoff Chat Wrapper (``v15 chat``).

Design invariants:
- Domain-first 2-step interactive entry:
  1) Screen 1 asks the user to pick a registered domain cartridge by number
     (NEVER leaks projects from unselected domains on the landing screen);
  2) Screen 2 lists ONLY projects belonging to the selected domain plus a
     guided zero-flag ``[n]`` new-project flow and ``[b]`` back to domain selection.
- Unified Windows PowerShell ANSI visual hierarchy (automatically disabled on
  non-TTY / redirected / ``NO_COLOR`` streams so tests & pipes stay pure UTF-8).
- Full backward compatibility for power-user commands (``use <project>``,
  ``new <name> --domain <id>``, ``domains``, ``cls``, and ``a`` / ``all``).
- Thin routing wrapper only: hands off directly to the domain pack's interactive shell.
- NEVER imports ``v14_*`` or duplicates V14 numbered-menu internals.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import sys
from typing import Callable

WEEK16_DIR = Path(__file__).resolve().parent
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

from mbse_core.registry import DomainRegistry, UnknownDomainError  # noqa: E402
from mbse_core.sysml.parser import start_async_warmup, wait_for_warmup_if_running  # noqa: E402
from mbse_core.runtime.project_store import (  # noqa: E402
    PROJECTS_ROOT,
    ProjectIdentityError,
    ProjectManifest,
    ProjectPathError,
    ReadonlyLegacyPathError,
    list_projects_with_identity,
    resolve_project_path,
)
from packs.bootstrap import create_default_registry  # noqa: E402
from packs.protocol import DomainPack, PackDescriptor  # noqa: E402

_HEADER_BAR = "━" * 64
_DIVIDER_BAR = "─" * 64
_UAV_SPEC_ALL_KEYS: tuple[str, ...] = (
    "payload_mass_kg",
    "range_oneway_m",
    "cruise_alt_m",
    "target_hover_s",
    "cruise_speed_mps",
    "min_twr",
    "min_soc_end",
    "v_cutoff_cell_v",
    "rotor_config",
    "kit_id",
    "battery_id",
    "wheelbase_m",
)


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
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        if not (mode.value & 0x0004):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        return True
    except Exception:
        return False


class _TermStyle:
    """Lightweight ANSI color helper that auto-degrades cleanly to plain text off-TTY."""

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


def _split_tokens(line: str) -> list[str]:
    try:
        return shlex.split(line, posix=False)
    except ValueError:
        return line.strip().split()


def _short_domain_title(desc: PackDescriptor) -> str:
    name = (desc.display_name or desc.domain_id).strip()
    for sep in ("（", "("):
        if sep in name:
            head = name.split(sep, 1)[0].strip()
            if head:
                return head
    return name


class V15ChatShell:
    """Domain-first V15 interactive launcher that hands off to domain-specific chat shells."""

    def __init__(
        self,
        *,
        registry: DomainRegistry | None = None,
        projects_root: Path | None = None,
        input_fn: Callable[[str], str] = input,
        handoff_fn: Callable[[DomainPack, Path], int] | None = None,
        auto_warmup: bool = False,
        color: bool | None = None,
    ) -> None:
        self.registry = registry if registry is not None else create_default_registry()
        self.projects_root = (projects_root or PROJECTS_ROOT).resolve()
        self.input_fn = input_fn
        self._handoff_fn = handoff_fn
        self.warmup_thread = start_async_warmup() if auto_warmup else None
        self.selected_domain_id: str | None = None
        self.show_all_projects: bool = False
        self.style = _TermStyle(enabled=color)

    @property
    def prompt_text(self) -> str:
        if self.selected_domain_id:
            try:
                desc = self.registry.get(self.selected_domain_id).descriptor
                return f"v15[{_short_domain_title(desc)}]> "
            except UnknownDomainError:
                return f"v15[{self.selected_domain_id}]> "
        if self.show_all_projects:
            return "v15[全部项目]> "
        return "v15> "

    def resolve_handoff(self, project_arg: str | Path) -> tuple[DomainPack, Path, ProjectManifest]:
        pdir = resolve_project_path(project_arg, projects_root=self.projects_root, must_be_writable=False)
        pack, manifest = self.registry.resolve_for_project(pdir, allow_legacy_fallback=True)
        return pack, pdir, manifest

    def _await_warmup_barrier(self) -> None:
        """Synchronize with any active background SysML warmup before handing off to a domain pack.

        Prevents concurrent mutations to ANTLR's class-level ``SysMLv2Parser._decisionToDFA``
        when a domain pack (such as ``stair_climber`` using lock-free ``v14_sysml/parser.py``)
        runs SysML parsing after handoff.
        """
        announce = self._handoff_fn is None
        try:
            wait_for_warmup_if_running(announce=announce)
        except RuntimeError as exc:
            print(f"[警告] SysML 后台预热异常（将继续转交领域包）：{exc}", file=sys.stderr, flush=True)
        if self.warmup_thread is not None and self.warmup_thread.is_alive():
            self.warmup_thread.join()

    def handoff_project(self, project_arg: str | Path) -> tuple[int, str]:
        pack, pdir, manifest = self.resolve_handoff(project_arg)
        self._await_warmup_barrier()
        tag = f"{manifest.domain}（历史 V14 只读推断）" if manifest.inferred else f"{manifest.domain} v{manifest.pack_version}"
        banner = f"已路由到领域 [{tag}] · {pack.descriptor.display_name} -> 转交项目：{pdir.name}"
        if self._handoff_fn is not None:
            rc = int(self._handoff_fn(pack, pdir))
        else:
            print(f"\n{self.style.ok(banner)}\n", flush=True)
            rc = int(pack.launch_chat(project_dir=pdir))
        return rc, banner

    def _match_domain_selector(self, token: str) -> PackDescriptor | None:
        raw = token.strip()
        if not raw:
            return None
        domains = self.registry.list_domains()
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(domains):
                return domains[idx - 1]
            return None
        low = raw.lower()
        for desc in domains:
            if low == desc.domain_id.lower():
                return desc
        for desc in domains:
            short = _short_domain_title(desc).lower()
            full = (desc.display_name or "").lower()
            if low in short or low in full:
                return desc
        return None

    def _domain_projects(self, domain_id: str) -> list[dict]:
        all_projects = list_projects_with_identity(self.projects_root)
        return [item for item in all_projects if item.get("domain") == domain_id]

    def _render_domain_picker(self) -> str:
        st = self.style
        domains = self.registry.list_domains()
        all_projects = list_projects_with_identity(self.projects_root)
        counts: dict[str, int] = {}
        for item in all_projects:
            dom = item.get("domain")
            if dom:
                counts[dom] = counts.get(dom, 0) + 1

        lines = [
            "",
            st.dim(_HEADER_BAR),
            st.title("  V15 多领域 MBSE 建模与仿真平台 · 请先选择领域"),
            st.dim(_HEADER_BAR),
            "",
            st.bold("请选择要进入的领域卡带（直接输入编号回车即可）："),
            "",
        ]
        for idx, desc in enumerate(domains, 1):
            cnt = counts.get(desc.domain_id, 0)
            idx_badge = st.accent(f"[{idx}]")
            tag = st.dim(f"[{desc.domain_id} · v{desc.pack_version}]")
            lines.append(f"  {idx_badge} {st.bold(desc.display_name)}  {tag}")
            if desc.description:
                lines.append(f"      {st.dim(desc.description)}")
            lines.append(f"      {st.ok(f'本领域已有 {cnt} 个项目') if cnt else st.dim('本领域暂无项目')}")
            lines.append("")

        num_hint = "/".join(str(i) for i in range(1, len(domains) + 1)) if domains else "1"
        lines.extend([
            st.dim(_DIVIDER_BAR),
            st.dim(f"快捷操作：[{num_hint}] 进入对应领域 ｜ [n] 向导新建 ｜ [a] 全部项目 ｜ [cls] 清屏 ｜ [q] 退出"),
            "",
        ])
        return "\n".join(lines)

    def _render_domain_projects(self, domain_id: str) -> str:
        st = self.style
        desc = self.registry.get(domain_id).descriptor
        short = _short_domain_title(desc)
        projects = self._domain_projects(domain_id)

        lines = [
            "",
            st.dim(_HEADER_BAR),
            st.title(f"  V15 · {desc.display_name}  [{desc.domain_id}]"),
            st.dim(_HEADER_BAR),
            "",
        ]
        if projects:
            lines.append(f"本领域已有项目（共 {len(projects)} 个）  {st.dim(str(self.projects_root))}")
            lines.append("")
            for idx, item in enumerate(projects, 1):
                suffix = st.warn("  （历史回退）") if item.get("inferred") else ""
                lines.append(f"  {st.accent(f'[{idx}]')} {st.bold(item['name'])}{suffix}")
        else:
            lines.append(st.dim(f"本领域当前尚无项目（目录：{self.projects_root}）。"))

        lines.extend([
            "",
            f"  {st.ok('[n]')} {st.bold(f'新建「{short}」项目')}  {st.dim('（只需输入项目名，无需记任何参数）')}",
            "",
            st.dim(_DIVIDER_BAR),
            st.dim("快捷操作：[编号] 打开项目 ｜ [n] 新建项目 ｜ [b] 返回重选领域 ｜ [a] 全部项目 ｜ [cls] 清屏 ｜ [q] 退出"),
            "",
        ])
        return "\n".join(lines)

    def _render_all_projects(self) -> str:
        st = self.style
        projects = list_projects_with_identity(self.projects_root)
        lines = [
            "",
            st.dim(_HEADER_BAR),
            st.title("  V15 多领域工作空间 · 全部已有项目总览"),
            st.dim(_HEADER_BAR),
            "",
        ]
        if projects:
            lines.append(f"全部已有项目（共 {len(projects)} 个）  {st.dim(str(self.projects_root))}")
            lines.append("")
            for idx, item in enumerate(projects, 1):
                dom = item["domain"] or "未识别"
                suffix = "（历史回退）" if item.get("inferred") else ""
                lines.append(f"  {st.accent(f'[{idx}]')} {st.bold(item['name'])}  {st.dim(f'[{dom}{suffix}]')}")
        else:
            lines.append(st.dim(f"当前尚无已有项目（{self.projects_root} 为空）。"))

        lines.extend([
            "",
            st.dim(_DIVIDER_BAR),
            st.dim("快捷操作：[编号] 打开项目 ｜ [n] 向导新建 ｜ [b] 返回领域选择 ｜ [cls] 清屏 ｜ [q] 退出"),
            "",
        ])
        return "\n".join(lines)

    def render_menu(self, *, show_all_projects: bool | None = None) -> str:
        if show_all_projects is True:
            return self._render_all_projects()
        if show_all_projects is False and self.selected_domain_id is None:
            return self._render_domain_picker()
        if self.selected_domain_id is not None:
            try:
                return self._render_domain_projects(self.selected_domain_id)
            except UnknownDomainError:
                self.selected_domain_id = None
        if self.show_all_projects:
            return self._render_all_projects()
        return self._render_domain_picker()

    def _create_and_handoff(
        self,
        proj_name: str,
        domain_id: str,
        *,
        spec_overrides: dict[str, object] | None = None,
        need: str = "",
        mode_label: str = "",
    ) -> tuple[bool, str]:
        try:
            pack = self.registry.get(domain_id)
            pdir = resolve_project_path(
                proj_name,
                projects_root=self.projects_root,
                must_be_writable=True,
                allow_explicit_path=False,
            )
            new_kwargs: dict[str, object] = {}
            if need:
                new_kwargs["need"] = need
            if spec_overrides is not None:
                new_kwargs["spec_overrides"] = spec_overrides
            created = pack.new_project(pdir, **new_kwargs)
            self.selected_domain_id = pack.domain_id
            self.show_all_projects = False
            rc, banner = self.handoff_project(created)
            mode_suffix = f" · {mode_label}" if mode_label else ""
            return True, f"已新建项目 {created.name}（domain={pack.domain_id}{mode_suffix}）。\n{banner}（会话返回码={rc}）"
        except (UnknownDomainError, ProjectPathError, ReadonlyLegacyPathError, ValueError, OSError) as exc:
            return True, self.style.err(f"新建失败：{exc}")

    def _guided_new_project(self, *, preset_name: str | None = None) -> tuple[bool, str]:
        domain_id = self.selected_domain_id
        if domain_id is None:
            domains = self.registry.list_domains()
            if not domains:
                return True, self.style.err("新建失败：当前未注册任何领域包。")
            if len(domains) == 1:
                domain_id = domains[0].domain_id
            else:
                prompt_lines = [self.style.bold("请选择新项目所属领域：")]
                for idx, desc in enumerate(domains, 1):
                    prompt_lines.append(f"  {self.style.accent(f'[{idx}]')} {desc.display_name} {self.style.dim(f'[{desc.domain_id}]')}")
                print("\n" + "\n".join(prompt_lines), flush=True)
                pick = self.input_fn(f"输入领域编号 [1..{len(domains)}]（留空取消）：").strip()
                if not pick:
                    return True, self.style.dim("已取消新建项目。")
                matched = self._match_domain_selector(pick)
                if matched is None:
                    return True, self.style.warn(f"未识别领域选择：{pick!r}，已取消新建。")
                domain_id = matched.domain_id

        short = _short_domain_title(self.registry.get(domain_id).descriptor)
        proj_name = (preset_name or "").strip()
        if not proj_name:
            proj_name = self.input_fn(f"请输入新「{short}」项目名称（留空取消）：").strip()
        if not proj_name:
            return True, self.style.dim("已取消新建项目。")

        spec_overrides: dict[str, object] | None = None
        need_text = ""
        mode_label = ""
        if domain_id == "multirotor_uav":
            print(
                "\n"
                + self.style.bold("请选择 12 格任务简表初始化方式：")
                + "\n"
                + f"  {self.style.accent('[1]')} 全新空白简表（A 区任务与 B 区配件全部留空，由你自己从零填写）\n"
                + f"  {self.style.accent('[2]')} 仅填默认 A 区任务示例（B 区留空，直接体验 LLM 从零配机）\n"
                + f"  {self.style.accent('[3]')} 预填完整初始草图（A+B 全填，先离线验证再按需修复）  {self.style.dim('[默认回车]')}",
                flush=True,
            )
            mode_pick = self.input_fn("输入编号 [1 / 2 / 3]（默认回车=3 预填完整初始草图）：").strip().lower()
            if mode_pick in ("1", "empty", "blank-all", "全空", "全新空白"):
                spec_overrides = {k: "" for k in _UAV_SPEC_ALL_KEYS}
                need_text = (
                    "# 【选填】在此自由编辑自然语言任务说明或硬约束（以 # 开头的提示行读表时自动忽略）。\n"
                    "# 请先打开同目录「无人机任务简表.xlsx」填写 A 区必填任务参数（巡航速度可留空；B 区留空则由 LLM 从零配机）。"
                )
                mode_label = "全新空白简表 · A+B 全留空"
            elif mode_pick in ("2", "llm", "blank-b", "blank", "留空"):
                spec_overrides = {
                    "rotor_config": "",
                    "kit_id": "",
                    "battery_id": "",
                    "wheelbase_m": "",
                }
                need_text = "多旋翼任务无人机自由选型任务（B 区留空，交由 LLM 从零选型配机）。"
                mode_label = "仅填默认 A 区 · B 区留空（LLM 从零配机）"
            elif mode_pick in ("", "3", "draft", "草图"):
                mode_label = "预填完整初始草图 · 先离线验证"
            else:
                return True, self.style.warn(
                    f"未识别初始化方式：{mode_pick!r}（请输入 1、2 或 3，留空默认 3），已取消新建。"
                )

        return self._create_and_handoff(
            proj_name,
            domain_id,
            spec_overrides=spec_overrides,
            need=need_text,
            mode_label=mode_label,
        )

    def handle_line(self, line: str) -> tuple[bool, str]:
        raw = line.strip()
        if not raw:
            return True, self.render_menu()
        low = raw.lower()
        if low in ("q", "quit", "exit", "退出"):
            return False, self.style.dim("已退出 V15 对话入口。")
        if low in ("cls", "clear", "清屏"):
            _clear_terminal_screen()
            return True, self.render_menu()
        if low in ("menu", "m", "菜单", "help", "h", "帮助"):
            return True, self.render_menu()
        if low in ("b", "back", "返回") or (raw == "0" and (self.selected_domain_id is not None or self.show_all_projects)):
            self.selected_domain_id = None
            self.show_all_projects = False
            return True, self.render_menu()
        if low in ("a", "all", "全部"):
            self.selected_domain_id = None
            self.show_all_projects = True
            return True, self.render_menu()
        if low == "domains":
            descs = self.registry.list_domains()
            body = "\n".join(f"  [{i}] {d.domain_id} (v{d.pack_version}): {d.display_name}" for i, d in enumerate(descs, 1))
            return True, f"已注册领域（{len(descs)}）：\n{body}"
        if low == "n":
            return self._guided_new_project()

        # Numeric selection depends cleanly on the current screen:
        # - Screen 1 (domain picker): number selects a domain cartridge
        # - Screen 2 (inside a selected domain): number opens that domain's project
        # - All-projects overview (`a`): number opens from the global list
        if raw.isdigit():
            idx = int(raw)
            if self.selected_domain_id is not None:
                projects = self._domain_projects(self.selected_domain_id)
                if 1 <= idx <= len(projects):
                    target = Path(projects[idx - 1]["path"])
                    try:
                        rc, banner = self.handoff_project(target)
                        return True, f"{banner}（会话返回码={rc}）"
                    except (UnknownDomainError, ProjectIdentityError, ProjectPathError, OSError) as exc:
                        return True, self.style.err(f"路由失败：{exc}")
                if not projects:
                    return True, self.style.warn("本领域当前尚无项目，请输入 n 新建项目，或输入 b 返回重选领域。")
                return True, self.style.warn(f"编号超出范围（请输入 1..{len(projects)}，或输入 n 新建 / b 返回）。")

            if self.show_all_projects:
                projects = list_projects_with_identity(self.projects_root)
                if 1 <= idx <= len(projects):
                    target = Path(projects[idx - 1]["path"])
                    try:
                        rc, banner = self.handoff_project(target)
                        return True, f"{banner}（会话返回码={rc}）"
                    except (UnknownDomainError, ProjectIdentityError, ProjectPathError, OSError) as exc:
                        return True, self.style.err(f"路由失败：{exc}")
                return True, self.style.warn(f"编号超出范围（1..{len(projects)}）。")

            domains = self.registry.list_domains()
            if 1 <= idx <= len(domains):
                self.selected_domain_id = domains[idx - 1].domain_id
                self.show_all_projects = False
                return True, self.render_menu()
            return True, self.style.warn(f"领域编号超出范围（请输入 1..{len(domains)}）。")

        tokens = [t.strip('"') for t in _split_tokens(raw)]
        cmd = tokens[0].lower()
        rest = tokens[1:]

        if cmd == "use" and rest:
            try:
                rc, banner = self.handoff_project(rest[0])
                return True, f"{banner}（会话返回码={rc}）"
            except (UnknownDomainError, ProjectIdentityError, ProjectPathError, OSError) as exc:
                return True, self.style.err(f"路由失败：{exc}")

        if cmd == "new":
            if not rest:
                return self._guided_new_project()
            if rest[0].startswith("-"):
                return True, "用法：直接输入 n 进入新建向导，或输入 new <项目名> [--domain <domain_id>]"
            proj_name = rest[0]
            if "--domain" in rest:
                di = rest.index("--domain")
                if di + 1 >= len(rest) or rest[di + 1].startswith("-"):
                    return True, self.style.err("错误：--domain 后缺少领域 ID（可用 domains 查看已注册领域）。")
                return self._create_and_handoff(proj_name, rest[di + 1])
            if self.selected_domain_id is not None:
                return self._create_and_handoff(proj_name, self.selected_domain_id)
            return self._guided_new_project(preset_name=proj_name)

        # Allow typing a domain ID or Chinese name directly on Screen 1 (e.g. "无人机" / "multirotor_uav")
        if self.selected_domain_id is None and not self.show_all_projects:
            matched = self._match_domain_selector(raw)
            if matched is not None:
                self.selected_domain_id = matched.domain_id
                self.show_all_projects = False
                return True, self.render_menu()

        if self.selected_domain_id is not None:
            return True, self.style.warn(f"未识别输入：{raw!r}（请输入项目编号、n 新建项目、b 返回重选领域或 q 退出）")
        return True, self.style.warn(f"未识别输入：{raw!r}（请输入领域编号 1/2、n 向导新建、a 查看全部项目或 q 退出）")


def main(
    argv: list[str] | None = None,
    *,
    registry: DomainRegistry | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="v15 chat", description="V15 多领域 MBSE 选领域转交交互外壳。")
    parser.add_argument("project_dir", nargs="?", default=None, help="可选初始项目名或目录路径（指定后按身份证直接转交）")
    parser.add_argument("--no-warmup", dest="no_warmup", action="store_true", help="跳过后台异步 SysML 解析器预热")
    args = parser.parse_args(argv)

    shell = V15ChatShell(registry=registry, input_fn=input, auto_warmup=not args.no_warmup)
    if args.project_dir:
        try:
            rc, _ = shell.handoff_project(args.project_dir)
            return rc
        except (UnknownDomainError, ProjectIdentityError, ProjectPathError, FileNotFoundError, OSError) as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1

    print(shell.render_menu(), flush=True)
    while True:
        try:
            line = shell.input_fn(shell.prompt_text)
        except (EOFError, KeyboardInterrupt):
            break
        keep, out = shell.handle_line(line)
        if out:
            print(out, flush=True)
        if not keep:
            break
        # When returning from a handed-off domain session, re-show the current menu cleanly
        if "（会话返回码=" in out:
            print(shell.render_menu(), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
