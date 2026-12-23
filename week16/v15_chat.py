"""V15 Lightweight Domain-Selection & Handoff Chat Wrapper (``v15 chat``).

Design invariants:
- Thin routing wrapper only: when a project is selected or created, inspects its
  ``project.json`` (or read-only V14 fallback) via ``DomainRegistry`` and hands off
  directly to the domain pack's interactive shell (for ``stair_climber``, ``V14ChatShell``).
- NEVER duplicates or rewrites V14 numbered-menu internals.
"""

from __future__ import annotations

import argparse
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
from packs.protocol import DomainPack  # noqa: E402


def _split_tokens(line: str) -> list[str]:
    try:
        return shlex.split(line, posix=False)
    except ValueError:
        return line.strip().split()


class V15ChatShell:
    """Lightweight V15 domain-selection shell that hands off to domain-specific chat shells."""

    def __init__(
        self,
        *,
        registry: DomainRegistry | None = None,
        projects_root: Path | None = None,
        input_fn: Callable[[str], str] = input,
        handoff_fn: Callable[[DomainPack, Path], int] | None = None,
        auto_warmup: bool = False,
    ) -> None:
        self.registry = registry if registry is not None else create_default_registry()
        self.projects_root = (projects_root or PROJECTS_ROOT).resolve()
        self.input_fn = input_fn
        self._handoff_fn = handoff_fn
        self.warmup_thread = start_async_warmup() if auto_warmup else None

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
            print(banner, flush=True)
            rc = int(pack.launch_chat(project_dir=pdir))
        return rc, banner

    def render_menu(self) -> str:
        domains = self.registry.list_domains()
        projects = list_projects_with_identity(self.projects_root)
        lines = [
            "================ V15 多领域 MBSE 转交入口 ================",
            "已注册领域：",
        ]
        for desc in domains:
            lines.append(f"  · {desc.domain_id}（{desc.display_name} · v{desc.pack_version}）")
        lines.append("")
        if projects:
            lines.append(f"已有项目（{self.projects_root}）：")
            for idx, item in enumerate(projects, 1):
                dom = item["domain"] or "未识别"
                suffix = "（历史回退）" if item.get("inferred") else ""
                lines.append(f"  [{idx}] {item['name']}  [{dom}{suffix}]")
        else:
            lines.append(f"当前尚无已有项目（{self.projects_root} 为空）。")
        lines.extend([
            "",
            "快捷命令：",
            "  输入编号 或 use <项目名/路径>        按 project.json 自动路由并转交对应领域对话壳",
            "  new <项目名> [--domain <id>]        新建项目（写入 project.json）并立即转交",
            "  domains                              列出全部已注册领域",
            "  q / quit                             退出",
        ])
        return "\n".join(lines)

    def handle_line(self, line: str) -> tuple[bool, str]:
        raw = line.strip()
        if not raw:
            return True, self.render_menu()
        low = raw.lower()
        if low in ("q", "quit", "exit", "退出"):
            return False, "已退出 V15 对话入口。"
        if low in ("menu", "m", "菜单", "help", "h", "帮助"):
            return True, self.render_menu()
        if low == "domains":
            descs = self.registry.list_domains()
            body = "\n".join(f"  - {d.domain_id} (v{d.pack_version}): {d.display_name}" for d in descs)
            return True, f"已注册领域（{len(descs)}）：\n{body}"

        projects = list_projects_with_identity(self.projects_root)
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(projects):
                target = Path(projects[idx - 1]["path"])
                try:
                    rc, banner = self.handoff_project(target)
                    return True, f"{banner}（会话返回码={rc}）"
                except (UnknownDomainError, ProjectIdentityError, ProjectPathError, OSError) as exc:
                    return True, f"路由失败：{exc}"
            return True, f"编号超出范围（1..{len(projects)}）。"

        tokens = [t.strip('"') for t in _split_tokens(raw)]
        cmd = tokens[0].lower()
        rest = tokens[1:]

        if cmd == "use" and rest:
            try:
                rc, banner = self.handoff_project(rest[0])
                return True, f"{banner}（会话返回码={rc}）"
            except (UnknownDomainError, ProjectIdentityError, ProjectPathError, OSError) as exc:
                return True, f"路由失败：{exc}"

        if cmd == "new":
            if not rest or rest[0].startswith("-"):
                return True, "用法：new <项目名> [--domain <domain_id>]"
            proj_name = rest[0]
            domain_id = self.registry.default_domain_id()
            if "--domain" in rest:
                di = rest.index("--domain")
                if di + 1 >= len(rest) or rest[di + 1].startswith("-"):
                    return True, "错误：--domain 后缺少领域 ID（可用 domains 查看已注册领域）。"
                domain_id = rest[di + 1]
            try:
                pack = self.registry.get(domain_id)
                pdir = resolve_project_path(
                    proj_name,
                    projects_root=self.projects_root,
                    must_be_writable=True,
                    allow_explicit_path=False,
                )
                created = pack.new_project(pdir)
                rc, banner = self.handoff_project(created)
                return True, f"已新建项目 {created.name}（domain={pack.domain_id}）。\n{banner}（会话返回码={rc}）"
            except (UnknownDomainError, ProjectPathError, ReadonlyLegacyPathError, ValueError, OSError) as exc:
                return True, f"新建失败：{exc}"

        return True, f"未识别输入：{raw!r}（输入编号、use <项目>、new <项目名>、domains 或 q）"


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
            line = shell.input_fn("v15> ")
        except (EOFError, KeyboardInterrupt):
            break
        keep, out = shell.handle_line(line)
        if out:
            print(out, flush=True)
        if not keep:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
