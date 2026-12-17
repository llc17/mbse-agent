"""V13 standalone CLI helpers: doctor, authorize, status, and latest-artifact resolvers."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version as pkg_version
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

if __package__:
    from .design_request import REQUEST_FILE, io_path, json_bytes, locate_saved
    from .model_settings import MIN_OUTPUT_TOKENS, MODEL, MODEL_VERSION, SUPPORTED_MODELS, model_info
else:
    from design_request import REQUEST_FILE, io_path, json_bytes, locate_saved
    from model_settings import MIN_OUTPUT_TOKENS, MODEL, MODEL_VERSION, SUPPORTED_MODELS, model_info


ROOT = Path(__file__).resolve().parent
TEMPLATE_V2 = ROOT / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"
TEMPLATE = TEMPLATE_V2
PLANAR_LIB = ROOT / "modules" / "V13Planar.mo"
MULTIBODY_LIB = ROOT / "modules" / "V13MultiBody.mo"
MULTIBODY_PROBE = ROOT / "modules" / "V13MultiBodyProbe.mo"
PRIMITIVES_LIB = ROOT / "modules" / "V13ControlPrimitives.mo"
PRIMITIVES_PROBE = ROOT / "modules" / "V13ControlPrimitivesProbe.mo"
HEX_FULL = re.compile(r"[0-9a-f]{64}")
HEX_PREFIX = re.compile(r"[0-9a-f]{8,63}")
PREFERRED_SMALL_BUDGET_OUTPUT = 131072
_CANCEL_TOKENS = frozenset({"q", "quit", "exit", "取消"})
_CONFIRM_CANCEL_TOKENS = _CANCEL_TOKENS | frozenset({"n", "no", "否"})
_DEFAULT_LITERAL_TOKENS = frozenset({"默认", "default", "缺省"})


def cli_cmd() -> str:
    """返回当前平台/启动器适配的 CLI 命令前缀（Windows PowerShell 默认 .\\v13.ps1）。"""
    env_cmd = os.environ.get("V13_CLI_CMD", "").strip()
    if env_cmd:
        return env_cmd
    return r".\v13.ps1" if os.name == "nt" else "v13"


def ps_quote_arg(text: str) -> str:
    """将用户输入安全转义为 PowerShell 双引号参数内文本（不含外层双引号）。"""
    return str(text).replace("`", "``").replace('"', '`"').replace("$", "`$")


def format_brief_section(title: str, rows: list[tuple]) -> str:
    """将分块卡片渲染为带空行与层级缩进的统一终端文本（供 review --brief 与 inspect-design --summary 共用）。"""
    out_lines: list[str] = [f"\n[{title}]"]
    shown = 0
    for name, value in rows:
        name_text = str(name).replace("\n", " / ")
        if title == "版本与任务" and name_text == "设计SHA256":
            continue
        val_text = "" if value is None else str(value)
        if "\n" in val_text and shown > 0:
            out_lines.append("")
        if not val_text:
            out_lines.append(f"  {name_text}")
        elif "\n" in val_text:
            out_lines.append(f"  {name_text}：")
            for sub in val_text.splitlines():
                out_lines.append(f"    {sub}" if sub else "")
        else:
            out_lines.append(f"  {name_text}：{val_text}")
        shown += 1
    return "\n".join(out_lines)


def _latest_dir(parent: Path, pattern: str) -> Path | None:
    if not parent.is_dir():
        return None
    dirs = [p for p in parent.glob(pattern) if p.is_dir()]
    if not dirs:
        return None
    return max(dirs, key=lambda p: (p.stat().st_mtime, p.name))


def resolve_record_dir(project: Path, digest: str | None) -> Path:
    cmd = cli_cmd()
    records = project / "读表记录"
    if not records.is_dir():
        raise ValueError(f'项目 {project.name} 尚无读表记录，请先运行 `{cmd} read "{project.name}"`。')
    if digest is None:
        dirs = [p for p in records.iterdir() if p.is_dir() and HEX_FULL.fullmatch(p.name)]
        if not dirs:
            raise ValueError(f'项目 {project.name} 尚无有效读表记录，请先运行 `{cmd} read "{project.name}"`。')
        return max(dirs, key=lambda p: (p.stat().st_mtime, p.name))
    if HEX_FULL.fullmatch(digest):
        target = records / digest
        if target.resolve().parent != records.resolve() or not target.is_dir():
            raise ValueError("所选快照必须在当前项目的读表记录目录。")
        return target
    if HEX_PREFIX.fullmatch(digest):
        matches = [p for p in records.iterdir() if p.is_dir() and p.name.startswith(digest)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f"读表摘要前缀 {digest} 匹配多条记录，请提供更长前缀。")
    raise ValueError("请给出本项目的有效读表记录摘要（完整 64 位、唯一前缀，或省略自动取最新）。")


def resolve_preview_id(record: Path, request_id: str | None) -> tuple[Path, str]:
    if request_id is None:
        preview = _latest_dir(record, "预览-*")
        if preview is None:
            raise ValueError(f"所选读表记录尚无预览，请先运行 `{cli_cmd()} preview`。")
        req_file = preview / REQUEST_FILE
        if not io_path(req_file).is_file():
            raise ValueError("最新预览缺少待发请求文件。")
        return preview, sha256(io_path(req_file).read_bytes()).hexdigest()
    if HEX_FULL.fullmatch(request_id):
        preview = locate_saved(record, "预览", request_id)
        if not preview.is_dir():
            raise ValueError(f"未找到预览目录：{request_id[:16]}")
        return preview, request_id
    if HEX_PREFIX.fullmatch(request_id):
        matches = [p for p in record.glob("预览-*")
                   if p.is_dir() and p.name.removeprefix("预览-").startswith(request_id)]
        if len(matches) == 1 and io_path(matches[0] / REQUEST_FILE).is_file():
            full = sha256(io_path(matches[0] / REQUEST_FILE).read_bytes()).hexdigest()
            if full.startswith(request_id):
                return matches[0], full
    raise ValueError("请指定本次预览的有效请求摘要（完整 64 位、唯一前缀，或省略自动取最新）。")


def resolve_reply_binding(project: Path, record_id: str | None, request_id: str | None,
                          result_id: str | None, *, inspection: bool = False) -> tuple[str, str, str]:
    record = resolve_record_dir(project, record_id)
    preview, full_req = resolve_preview_id(record, request_id)
    if result_id is not None:
        if HEX_FULL.fullmatch(result_id):
            return record.name, full_req, result_id
        if HEX_PREFIX.fullmatch(result_id):
            matches = [p for p in preview.glob("核查-*")
                       if p.is_dir() and p.name.removeprefix("核查-").startswith(result_id)]
            if len(matches) == 1:
                rb = io_path(matches[0] / "读回结果.json")
                if rb.is_file():
                    full = sha256(rb.read_bytes()).hexdigest()
                    if full.startswith(result_id):
                        return record.name, full_req, full
        raise ValueError("请输入对应读回结果的有效 SHA-256 摘要或唯一前缀。")
    # 自动按最新核查目录选取匹配状态的结果
    candidates = []
    for folder in preview.glob("核查-*"):
        rb = io_path(folder / "读回结果.json")
        if not folder.is_dir() or not rb.is_file():
            continue
        raw = rb.read_bytes()
        try:
            report = json.loads(raw)
        except ValueError:
            continue
        state = report.get("状态")
        if inspection and state in {"设计待澄清", "只有参数"}:
            candidates.append((folder.stat().st_mtime, sha256(raw).hexdigest()))
        elif not inspection and state == "可供审阅":
            candidates.append((folder.stat().st_mtime, sha256(raw).hexdigest()))
    if not candidates:
        # 若找不到对应状态，则回退到最新的一份核查记录，让下游给出清晰报错
        latest = _latest_dir(preview, "核查-*")
        if latest is None or not io_path(latest / "读回结果.json").is_file():
            raise ValueError(f"本项目尚无设计读回记录，请先运行 `{cli_cmd()} design`。")
        return record.name, full_req, sha256(io_path(latest / "读回结果.json").read_bytes()).hexdigest()
    candidates.sort()
    return record.name, full_req, candidates[-1][1]


def resolve_design_id(project: Path, design_id: str | None) -> str:
    review_dir = project / "设计审阅"
    db = review_dir / "版本状态.sqlite3"
    if design_id is None:
        if db.is_file():
            conn = sqlite3.connect(db)
            try:
                try:
                    row = conn.execute("SELECT digest FROM current_version WHERE singleton = 1").fetchone()
                except sqlite3.OperationalError as exc:
                    if "no such table" in str(exc).lower():
                        row = None
                    else:
                        raise
            finally:
                conn.close()
            if row and HEX_FULL.fullmatch(row[0]):
                return row[0]
        raise ValueError(f'项目 {project.name} 尚无已发布的设计版本，请先运行 `{cli_cmd()} review "{project.name}" --brief`。')
    if HEX_FULL.fullmatch(design_id):
        return design_id
    if HEX_PREFIX.fullmatch(design_id) and review_dir.is_dir():
        matches = []
        for folder in review_dir.glob("方案-*"):
            vfile = io_path(folder / "设计版本.json")
            if folder.is_dir() and vfile.is_file():
                full = sha256(vfile.read_bytes()).hexdigest()
                if full.startswith(design_id):
                    matches.append(full)
        if len(matches) == 1:
            return matches[0]
    raise ValueError("请指定有效的设计 SHA-256 摘要（完整 64 位、唯一前缀，或省略自动取当前版本）。")


def _extract_omc_errors_from_logs(stdout_log: str, stderr_log: str = "") -> list[str]:
    """Extract multi-line OMC diagnostics from compile stdout/stderr logs."""
    stdout_text = (stdout_log or "").replace("\r\n", "\n").replace("\r", "\n")
    stderr_text = (stderr_log or "").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    marker = re.search(r"(?m)^__V13_ERRORS__=", stdout_text)
    if marker is not None:
        tail = stdout_text[marker.end():]
        end_marker = re.search(r"(?m)^__V13_ERRORS_END__[ \t]*$", tail)
        if end_marker is None:
            end_marker = re.search(r"(?m)^__V13_[A-Z0-9_]+__=", tail)
        block = tail[:end_marker.start()] if end_marker is not None else tail
        for raw_line in block.splitlines():
            stripped = raw_line.strip()
            if stripped and stripped != "__V13_ERRORS_END__":
                lines.append(stripped)
    else:
        for raw_line in stdout_text.splitlines():
            stripped = raw_line.strip()
            if stripped and re.search(r"\b(?:Error|Warning|Notification):", stripped):
                lines.append(stripped)
    seen = set(lines)
    for raw_line in stderr_text.splitlines():
        stripped = raw_line.strip()
        if stripped and stripped not in seen:
            lines.append(stripped)
            seen.add(stripped)
    return lines


def extract_compile_error_lines(compile_result: dict | None) -> list[str]:
    """Return OMC error lines from a compile ledger record, falling back to saved compile logs."""
    if not isinstance(compile_result, dict):
        return []
    raw_lines = compile_result.get("omc_error_lines")
    if isinstance(raw_lines, list):
        cleaned = [str(line).strip() for line in raw_lines if isinstance(line, str) and line.strip()]
        if cleaned:
            return cleaned
    omc_errors = compile_result.get("omc_errors")
    if isinstance(omc_errors, str) and omc_errors.strip():
        cleaned = [line.strip() for line in omc_errors.splitlines() if line.strip()]
        if cleaned:
            return cleaned
    for key in ("build_path", "evidence_dir"):
        raw_dir = compile_result.get(key)
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            continue
        build_dir = Path(raw_dir)
        if not build_dir.is_dir():
            continue
        stdout_path = build_dir / "compile.stdout.log"
        stderr_path = build_dir / "compile.stderr.log"
        stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
        extracted = _extract_omc_errors_from_logs(stdout_text, stderr_text)
        if extracted:
            return extracted
    return []


_SIM_LOG_SIGNAL_RE = re.compile(
    r"Chattering detected|LOG_ASSERT|LOG_SOLVER.*(?:error|fail)|"
    r"\b(?:Error|ERROR|Fatal|FATAL|Assertion|Abort|Division by zero|integrator failed|Simulation execution failed)\b|"
    r"\|\s*error\s*\|",
    re.IGNORECASE,
)


def _read_log_tail(path: Path, max_bytes: int = 65536) -> str:
    """Safely read at most the last max_bytes of a potentially huge simulation log."""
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


def _pick_sim_log_lines(stdout_text: str, stderr_text: str, *, max_lines: int = 2, max_line_chars: int = 220) -> list[str]:
    """Extract concise high-signal tail diagnostic lines (e.g. Chattering / LOG_ASSERT / Error)."""
    combined = [
        line.strip()
        for text in (stdout_text, stderr_text)
        for line in text.splitlines()
        if line.strip()
    ]
    signal_lines = [line for line in combined if _SIM_LOG_SIGNAL_RE.search(line)]
    selected_rev: list[str] = []
    seen: set[str] = set()
    has_chattering = False
    for line in reversed(signal_lines):
        if line in seen:
            continue
        is_chatter = "chattering detected" in line.lower()
        if is_chatter and has_chattering:
            continue
        if is_chatter:
            has_chattering = True
        seen.add(line)
        selected_rev.append(line)
        if len(selected_rev) >= max_lines:
            break
    selected = list(reversed(selected_rev))
    if not selected:
        for text in (stderr_text, stdout_text):
            non_empty = [line.strip() for line in text.splitlines() if line.strip()]
            if non_empty:
                selected = [non_empty[-1]]
                break
    return [
        (line[:max_line_chars - 3] + "...") if len(line) > max_line_chars else line
        for line in selected
    ]


def extract_simulate_failure_summary(sim_result: dict | None) -> str:
    """Summarize a failed simulate attempt from ledger record, tool-result.json, and tail simulation logs."""
    data = dict(sim_result) if isinstance(sim_result, dict) else {}
    ev_dir = None
    raw_dir = data.get("evidence_dir")
    if isinstance(raw_dir, str) and raw_dir.strip():
        candidate_dir = Path(raw_dir)
        if candidate_dir.is_dir():
            ev_dir = candidate_dir

    tool_result: dict = {}
    if ev_dir is not None:
        tr_path = ev_dir / "tool-result.json"
        if tr_path.is_file():
            try:
                loaded = json.loads(tr_path.read_bytes())
                if isinstance(loaded, dict):
                    tool_result = loaded
            except (OSError, ValueError):
                pass

    proc: dict = {}
    if isinstance(tool_result.get("process"), dict):
        proc.update(tool_result["process"])
    if isinstance(data.get("process"), dict):
        proc.update(data["process"])

    parts: list[str] = []
    reason = data.get("reason") or tool_result.get("reason")
    if isinstance(reason, str) and reason.strip():
        parts.append(reason.strip())

    err = proc.get("error")
    timed_out = proc.get("timed_out") is True
    timeout_s = proc.get("timeout_s")
    if timed_out:
        label = str(err).strip() if isinstance(err, str) and err.strip() else "TimeoutExpired"
        if isinstance(timeout_s, (int, float)) and math.isfinite(timeout_s) and timeout_s > 0:
            parts.append(f"{label}（超时 {int(round(timeout_s))}s）")
        else:
            parts.append(label)
    elif isinstance(err, str) and err.strip():
        parts.append(err.strip())
    elif proc.get("returncode") not in (None, 0):
        parts.append(f"退出码 {proc['returncode']}")

    stdout_candidates: list[Path] = []
    stderr_candidates: list[Path] = []
    if ev_dir is not None:
        stdout_candidates.append(ev_dir / "simulation.stdout.log")
        stderr_candidates.append(ev_dir / "simulation.stderr.log")
    for key, target in (("stdout", stdout_candidates), ("stderr", stderr_candidates)):
        raw_log = proc.get(key)
        if isinstance(raw_log, str) and raw_log.strip():
            target.append(Path(raw_log))

    def _first_existing_tail(paths: list[Path]) -> str:
        seen_paths: set[str] = set()
        for path in paths:
            try:
                key = str(path.resolve())
            except OSError:
                key = str(path)
            if key in seen_paths or not path.is_file():
                continue
            seen_paths.add(key)
            text = _read_log_tail(path)
            if text.strip():
                return text
        return ""

    stdout_tail = _first_existing_tail(stdout_candidates)
    stderr_tail = _first_existing_tail(stderr_candidates)
    log_lines = _pick_sim_log_lines(stdout_tail, stderr_tail)
    for line in log_lines:
        if not any(line in existing for existing in parts):
            parts.append(line)

    if not parts:
        return "仿真进程失败（请检查仿真证据目录日志）"
    summary = "；".join(parts)
    if len(summary) > 420:
        return summary[:417] + "..."
    return summary


def _detect_parse_fail_language(parsed_res: dict | None) -> str:
    """Infer whether a parse FAIL record failed in modelica or sysml (defaulting to sysml)."""
    if not isinstance(parsed_res, dict):
        return "sysml"
    explicit = parsed_res.get("failed_language") or parsed_res.get("language")
    if explicit in {"sysml", "modelica"}:
        return explicit
    sysml_info = parsed_res.get("sysml")
    if isinstance(sysml_info, dict) and sysml_info.get("status") not in (None, "PASS"):
        return "sysml"
    modelica_info = parsed_res.get("modelica")
    if isinstance(modelica_info, dict) and modelica_info.get("status") not in (None, "PASS"):
        return "modelica"
    pm = parsed_res.get("parameter_mapping")
    if isinstance(pm, dict) and pm.get("status") not in (None, "PASS"):
        pm_reason = str(pm.get("reason") or "")
        if "SysML" in pm_reason or "sysml" in pm_reason.lower():
            return "sysml"
        if "Modelica" in pm_reason or "modelica" in pm_reason.lower():
            return "modelica"
        missing = pm.get("missing_or_different")
        expected = pm.get("expected")
        sys_lits = pm.get("sysml_system_literals")
        mo_lits = pm.get("modelica_literals")
        if (isinstance(missing, list) and missing
                and isinstance(expected, dict) and isinstance(sys_lits, dict) and isinstance(mo_lits, dict)):
            sysml_missing = [
                name for name in missing
                if name not in sys_lits or (
                    isinstance(expected.get(name), (int, float))
                    and isinstance(sys_lits.get(name), (int, float))
                    and not math.isclose(sys_lits[name], expected[name], rel_tol=1e-12, abs_tol=1e-12)
                )
            ]
            mo_missing = [
                name for name in missing
                if name not in mo_lits or (
                    isinstance(expected.get(name), (int, float))
                    and isinstance(mo_lits.get(name), (int, float))
                    and not math.isclose(mo_lits[name], expected[name], rel_tol=1e-12, abs_tol=1e-12)
                )
            ]
            if mo_missing and not sysml_missing:
                return "modelica"
            if sysml_missing:
                return "sysml"
    reason = str(parsed_res.get("reason") or "")
    if "modelica" in reason.lower() and "sysml" not in reason.lower():
        return "modelica"
    return "sysml"


def resolve_sources_dir(project: Path, sources: Path | None) -> Path:
    if sources is not None:
        if not sources.is_absolute() and not sources.exists():
            candidate = project / sources
            if candidate.exists():
                return candidate
        return sources
    cmd = cli_cmd()
    root = project / "双源码"
    if not root.is_dir():
        raise ValueError(f'项目 {project.name} 尚无双源码目录，请先运行 `{cmd} generate "{project.name}"`。')
    bundles = [p for p in root.iterdir() if p.is_dir() and (p / "manifest.json").is_file()]
    if not bundles:
        raise ValueError(f'项目 {project.name} 尚无有效双源码，请先运行 `{cmd} generate "{project.name}"`。')
    # 排除明确装配核查 FAIL 的目录，避免旧装配-*遮蔽更新的生成-*目录
    eligible = []
    for bundle in bundles:
        check_file = bundle / "装配核查.json"
        if check_file.is_file():
            try:
                if json.loads(check_file.read_bytes()).get("status") == "FAIL":
                    continue
            except (OSError, ValueError):
                pass
        eligible.append(bundle)
    pool = eligible or bundles

    # 计算 manifest 摘要与血缘关系，防止 Windows 同毫秒写入导致父/子目录顺序颠倒
    sha_by_bundle: dict[Path, str] = {}
    parents_by_sha: dict[str, set[str]] = {}
    referenced_as_parent: set[str] = set()
    for bundle in pool:
        try:
            raw = (bundle / "manifest.json").read_bytes()
        except OSError:
            continue
        m_sha = sha256(raw).hexdigest()
        sha_by_bundle[bundle] = m_sha
        p_set: set[str] = set()
        try:
            manifest = json.loads(raw)
        except ValueError:
            manifest = None
        if isinstance(manifest, dict):
            for key in ("parent_manifest_sha256", "failed_manifest_sha256"):
                val = manifest.get(key)
                if isinstance(val, str) and HEX_FULL.fullmatch(val) and val != m_sha:
                    p_set.add(val)
        parents_by_sha[m_sha] = p_set
        referenced_as_parent.update(p_set)

    depth_cache: dict[str, int] = {}

    def _lineage_depth(m_sha: str, visiting: frozenset[str] = frozenset()) -> int:
        if m_sha in depth_cache:
            return depth_cache[m_sha]
        if m_sha in visiting:
            return 0
        p_set = parents_by_sha.get(m_sha, set())
        if not p_set:
            depth = 0
        else:
            next_visiting = visiting | {m_sha}
            depth = 1 + max((_lineage_depth(p, next_visiting) for p in p_set), default=0)
        depth_cache[m_sha] = depth
        return depth

    leaves = [b for b in pool if sha_by_bundle.get(b) not in referenced_as_parent]
    candidates = leaves or pool
    return max(
        candidates,
        key=lambda p: (p.stat().st_mtime_ns, _lineage_depth(sha_by_bundle.get(p, "")), p.name),
    )


def resolve_tool_attempts(project: Path, operation: str, sources: Path,
                          attempt: int | None, compile_attempt: int | None) -> tuple[int, int]:
    from design_tools import bound_sources, ledger
    manifest, manifest_sha, _ = bound_sources(project, sources)
    db = project / "执行记录" / "工具账本.sqlite"
    if not db.is_file():
        return (attempt or 1), (compile_attempt or 1)
    with ledger(project) as conn:
        if operation in {"parse", "compile", "simulate"}:
            if attempt is None:
                rows = conn.execute(
                    "SELECT number, result FROM attempts WHERE operation=? ORDER BY number",
                    (operation,),
                ).fetchall()
                # 如果当前源码已有通过或同源回执，直接复用最新同源序号；否则取下一个顺序号
                reused = None
                for number, raw in rows:
                    if raw:
                        rec = json.loads(raw)
                        if rec.get("manifest_sha256") == manifest_sha and rec.get("status") == "PASS":
                            reused = number
                attempt = reused if reused is not None else (len(rows) + 1)
            if operation == "simulate" and compile_attempt is None:
                c_rows = conn.execute(
                    "SELECT number, result FROM attempts WHERE operation='compile' ORDER BY number DESC"
                ).fetchall()
                found = None
                for number, raw in c_rows:
                    if raw:
                        rec = json.loads(raw)
                        if rec.get("manifest_sha256") == manifest_sha and rec.get("status") == "PASS":
                            found = number
                            break
                compile_attempt = found or 1
        else:
            # readback / judge / follow-up / reopen / readback-drill
            if attempt is None:
                s_rows = conn.execute(
                    "SELECT number, result FROM attempts WHERE operation='simulate' ORDER BY number DESC"
                ).fetchall()
                found = None
                for number, raw in s_rows:
                    if raw:
                        rec = json.loads(raw)
                        if rec.get("manifest_sha256") == manifest_sha:
                            found = number
                            break
                attempt = found or (s_rows[0][0] if s_rows else 1)
    return (attempt or 1), (compile_attempt or 1)


def run_doctor() -> int:
    from design_tools import find_omc
    ok = True
    print("=== V13 运行环境自检 ===")
    print(f"Python：{sys.version.split()[0]} ({sys.executable})")
    for pkg in ("openpyxl", "python-dotenv", "mcp", "sysmlpy"):
        try:
            ver = pkg_version(pkg)
            print(f"[OK] 依赖 {pkg}: {ver}")
        except PackageNotFoundError:
            print(f"[FAIL] 缺少依赖 {pkg}，请执行：pip install -r requirements.txt")
            ok = False
    try:
        from sysmlpy.antlr_parser import parse
        parse("package Smoke { private import ScalarValues::*; part def A { port p; } part def B { port q; } part def System { part a : A; part b : B; connection c connect a.p to b.q; } part system : System; }")
        print("[OK] SysML v2 解析器自检通过（含 port 与 connection 语法）")
    except Exception as exc:
        print(f"[FAIL] SysML v2 解析器自检失败：{exc}")
        ok = False
    omc = find_omc()
    if omc.is_file():
        try:
            out = subprocess.run([str(omc), "--version"], capture_output=True, text=True, timeout=15)
            ver_line = (out.stdout or out.stderr or "").strip().splitlines()[0] if (out.stdout or out.stderr) else "已找到"
            print(f"[OK] OpenModelica：{ver_line} ({omc})")
        except Exception as exc:
            print(f"[WARN] OpenModelica 可执行文件存在但版本探测失败：{omc} ({exc})")
    else:
        print(f"[FAIL] 未找到 OpenModelica（当前探测路径：{omc}）。请安装 OpenModelica 1.25+ 或设置环境变量 OMC_PATH。")
        ok = False
    has_key = bool(os.environ.get("DEEPSEEK_API_KEY"))
    if not has_key:
        env_path = ROOT.parent / ".env"
        if env_path.is_file():
            try:
                from dotenv import dotenv_values
                has_key = bool(dotenv_values(env_path, interpolate=False).get("DEEPSEEK_API_KEY"))
            except Exception:
                has_key = False
    if has_key:
        print("[OK] DEEPSEEK_API_KEY 已配置（已隐藏凭据值）")
    else:
        print("[WARN] 未检测到 DEEPSEEK_API_KEY（环境变量或上级 .env）。离线操作可用，联网调用前需配置。")
    for label, path in (
        ("正式空白规格表模板（V2 · 34格）", TEMPLATE_V2),
        ("V13Planar 预验证组件库", PLANAR_LIB),
        ("V13MultiBody 通用多体组件库", MULTIBODY_LIB),
        ("V13MultiBody 通用多体探针", MULTIBODY_PROBE),
        ("V13ControlPrimitives 通用控制原语库", PRIMITIVES_LIB),
        ("V13ControlPrimitives 控制原语探针", PRIMITIVES_PROBE),
    ):
        if path.is_file():
            print(f"[OK] {label}：{path}")
        else:
            print(f"[FAIL] 缺少 {label}：{path}")
            ok = False
    print(
        f"产品模型：{MODEL}（唯一支持最新模型：{MODEL_VERSION}，"
        f"thinking=enabled，reasoning_effort=max，max_tokens={SUPPORTED_MODELS[MODEL]['max_output_tokens']}）"
    )
    print("自检结论：" + ("通过（环境就绪）" if ok else "存在缺项，请按上方提示补齐"))
    return 0 if ok else 1


class _AuthorizeCancelled(Exception):
    def __init__(self, exit_code: int = 1):
        super().__init__("cancelled")
        self.exit_code = exit_code


def _prompt_value(label: str, default: str) -> str:
    raw = input(f"{label} [默认 {default}，留空回车采用]：").strip()
    if not raw:
        return default
    if raw.lower() in _DEFAULT_LITERAL_TOKENS:
        print(f"提示：已采用默认值 {default}（下次直接留空按回车即可）。")
        return default
    return raw


def _prompt_validated(label: str, default_display: str, validator):
    """交互向导原地校验重问辅助：留空回车采用默认；字面输入“默认/default/缺省”兜底采用默认；q/Ctrl+C/EOF 优雅取消。"""
    while True:
        try:
            raw = input(f"{label} [默认 {default_display}，留空回车采用]：").strip()
        except KeyboardInterrupt:
            print("\n已取消执行预算授权（未写入任何授权文件）。")
            raise _AuthorizeCancelled(130) from None
        except EOFError:
            print("\n输入流已结束，已取消执行预算授权（未写入任何授权文件）。")
            raise _AuthorizeCancelled(1) from None
        if raw.lower() in _CANCEL_TOKENS:
            print("已取消执行预算授权（未写入任何授权文件）。")
            raise _AuthorizeCancelled(1)
        if not raw:
            candidate = default_display
        elif raw.lower() in _DEFAULT_LITERAL_TOKENS:
            print(f"提示：已采用默认值 {default_display}（下次直接留空按回车即可）。")
            candidate = default_display
        else:
            candidate = raw
        try:
            return validator(candidate)
        except ValueError as exc:
            print(f"输入无效：{exc}")


def _parse_int_field(raw: str, label: str, *, min_value: int, example: str, check_timedelta: bool = False) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"{label}须为 >= {min_value} 的整数（例如 {example}），收到 {raw!r}。") from exc
    if val < min_value:
        raise ValueError(f"{label}须为 >= {min_value} 的整数（例如 {example}），收到 {val!r}。")
    if check_timedelta:
        try:
            timedelta(seconds=val + 60)
        except OverflowError as exc:
            raise ValueError(f"{label}（{val!r}）超出有效时间范围，请填写合理秒数（例如 {example}）。") from exc
    return val


def _parse_hours_field(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"执行窗口时长须为有限正数（例如 4 或 8），收到 {raw!r}。") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"执行窗口时长须为有限正数（例如 4 或 8），收到 {raw!r}。")
    now_preview = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    try:
        now_preview + timedelta(hours=val)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"执行窗口时长（{val!r}）超出有效日期范围，请填写合理正小时数（例如 4 或 8）。") from exc
    return val


def _resolve_fee_and_max_output(
    fee_str,
    info: dict,
    single_input: int,
    requested_max_out: int | None,
) -> tuple[Decimal, int, str | None]:
    """统一校验费用上限与单次输出上限，返回 (fee, max_out, optional_downgrade_notice)。"""
    model_max_out = int(info["max_output_tokens"])
    in_rate = Decimal(info["peak_input_usd_per_m"])
    out_rate = Decimal(info["peak_output_usd_per_m"])
    if isinstance(fee_str, bool):
        raise ValueError(f"费用上限无效：{fee_str!r}（请填写正数金额，例如 10.00）。")
    try:
        fee = Decimal(str(fee_str))
    except InvalidOperation as exc:
        raise ValueError(f"费用上限无效：{fee_str}（请填写正数金额，例如 10.00）。") from exc
    if not fee.is_finite() or fee <= 0:
        raise ValueError(f"费用上限无效：{fee_str}（请填写有限正数金额，例如 10.00）。")
    if fee > Decimal("1000000000"):
        raise ValueError(f"费用上限过大（US${fee_str}），请填写合理的有限正金额。")

    typical_in = min(single_input, 40000)
    typical_in_cost = (in_rate * Decimal(typical_in)) / Decimal(1_000_000)
    if requested_max_out is not None:
        if type(requested_max_out) is not int or not (MIN_OUTPUT_TOKENS <= requested_max_out <= model_max_out):
            raise ValueError(
                f"单次输出上限须为 {MIN_OUTPUT_TOKENS}..{model_max_out} 的整数（收到 {requested_max_out!r}）。"
            )
        max_out = requested_max_out
        min_single_reserve = (in_rate * Decimal(typical_in) + out_rate * Decimal(max_out)) / Decimal(1_000_000)
        if fee < min_single_reserve:
            raise ValueError(
                f"保守费用上限 US${fee} 小于指定输出上限的典型单次预留 US${min_single_reserve:.4f}"
                f"（典型输入 {typical_in} + 单次输出 {max_out}），请调高费用上限或调低 --max-output。"
            )
        return fee, max_out, None

    max_out = model_max_out
    min_full_reserve = (in_rate * Decimal(typical_in) + out_rate * Decimal(max_out)) / Decimal(1_000_000)
    max_in_full_reserve = (in_rate * Decimal(single_input) + out_rate * Decimal(max_out)) / Decimal(1_000_000)
    available_total = fee - typical_in_cost
    affordable_total = int((available_total * Decimal(1_000_000)) // out_rate) if available_total > 0 else 0
    if affordable_total < MIN_OUTPUT_TOKENS:
        min_floor_reserve = (
            in_rate * Decimal(typical_in) + out_rate * Decimal(MIN_OUTPUT_TOKENS)
        ) / Decimal(1_000_000)
        raise ValueError(
            f"保守费用上限 US${fee} 小于最低安全单次预留 US${min_floor_reserve:.4f}"
            f"（典型输入 {typical_in} + 最低安全输出 {MIN_OUTPUT_TOKENS}），"
            "请调高费用上限以防发送前被预扣校验拦截。"
        )
    half_fee = fee * Decimal("0.5")
    downgrade_notice = None
    if min_full_reserve > half_fee or max_in_full_reserve > fee:
        preferred = min(PREFERRED_SMALL_BUDGET_OUTPUT, model_max_out)
        preferred_reserve = (in_rate * Decimal(typical_in) + out_rate * Decimal(preferred)) / Decimal(1_000_000)
        if preferred_reserve <= half_fee and preferred <= affordable_total:
            max_out = preferred
        else:
            half_available = half_fee - typical_in_cost
            half_target = int((half_available * Decimal(1_000_000)) // out_rate) if half_available > 0 else 0
            max_out = max(MIN_OUTPUT_TOKENS, min(preferred, affordable_total, half_target))
        est_reserve = (in_rate * Decimal(typical_in) + out_rate * Decimal(max_out)) / Decimal(1_000_000)
        downgrade_notice = (
            f"提示：保守费用上限 US${fee} 下按满额输出（{model_max_out}）估算单次预留过高"
            f"（典型预留 US${min_full_reserve:.4f} / 满输入预留 US${max_in_full_reserve:.4f}），"
            f"已按预算安全档位自动将单次输出上限安全下调为 {max_out}"
            f"（典型单次预留约 US${est_reserve:.4f}，范围 {MIN_OUTPUT_TOKENS}..{model_max_out}）。"
        )
    return fee, max_out, downgrade_notice


def _prompt_confirm_authorization() -> str:
    while True:
        try:
            raw = input("输入 yes / 批准 确认并写入授权（输入 q / n / 取消 放弃）：").strip()
        except KeyboardInterrupt:
            print("\n已取消授权写入（未写入任何授权文件）。")
            raise _AuthorizeCancelled(130) from None
        except EOFError:
            print("\n输入流已结束，已取消授权写入（未写入任何授权文件）。")
            raise _AuthorizeCancelled(1) from None
        low = raw.lower()
        if low in {"yes", "y", "批准", "确认"}:
            return raw
        if low in _CONFIRM_CANCEL_TOKENS:
            print("已取消授权写入（未写入任何授权文件）。")
            raise _AuthorizeCancelled(1)
        print("输入无效：请明确输入 yes / 批准 以确认写入，或输入 q / n / 取消 放弃。")


def _launched_api_records(project: Path) -> list[str]:
    """检查项目执行记录中是否已存在已启动的 API 调用记录或非空请求台账。"""
    exec_root = project / "执行记录"
    if not exec_root.is_dir():
        return []
    records: list[str] = []
    first_slot = exec_root / "首次整车设计"
    if first_slot.is_dir() and any(
        (first_slot / name).exists() for name in ("启动.json", "响应", "出站领取")
    ):
        records.append("首次整车设计")
    for slot in sorted(exec_root.glob("后续-[0-9][0-9]")):
        if slot.is_dir() and any(
            (slot / name).exists() for name in ("启动.json", "响应", "出站领取")
        ):
            records.append(slot.name)
    claim_db = exec_root / "请求领取.sqlite"
    if claim_db.is_file():
        try:
            if claim_db.stat().st_size > 0:
                records.append("请求领取.sqlite")
        except OSError:
            records.append("请求领取.sqlite")
    return records


def _ensure_authorize_mutable(project: Path) -> None:
    launched = _launched_api_records(project)
    if launched:
        joined = "、".join(launched)
        cmd = cli_cmd()
        raise ValueError(
            f"项目「{project.name}」已存在已启动的调用记录（{joined}），"
            "禁止覆盖已生效的共享预算契约（即使传入 --force 也不允许）："
            "覆盖 `执行授权/共享预算.json` 会导致与首次请求绑定不一致而锁死后续调用。"
            f'请保留本项目记录，改用 `{cmd} new <新项目> --from "{project / "规格填写.xlsx"}"` 开立新项目并重新授权预算。'
        )


def run_authorize(args, project: Path) -> int:
    cmd = cli_cmd()
    if not project.is_dir():
        raise ValueError(f'没有找到项目：{project.name}。请先运行 `{cmd} new "{project.name}"`。')
    _ensure_authorize_mutable(project)
    auth_dir = project / "执行授权"
    shared_path = auth_dir / "共享预算.json"
    if shared_path.exists() and not args.force:
        raise ValueError(f"项目已有执行授权：{shared_path}。若需在首次调用前调整限额或模型请加 --force（已有调用后不可覆写）。")

    model_name = args.model or MODEL
    model_name, info = model_info(model_name)
    default_fee = "10.00"

    requests_cap = args.requests
    repairs_cap = args.repairs
    single_input = args.single_input
    timeout_s = args.timeout
    fee_str = args.fee if args.fee is not None else default_fee
    hours = args.hours
    parse_cap = args.parse_limit
    compile_cap = args.compile_limit
    simulate_cap = args.simulate_limit
    parse_timeout = args.parse_timeout
    compile_timeout = args.compile_timeout
    simulate_timeout = args.simulate_timeout
    approval_text = args.approval_note
    requested_max_out = getattr(args, "max_output", None)
    downgrade_notice: str | None = None

    if not args.yes:
        # 交互开始前先核对非交互 CLI 参数合法性（如 --parse-timeout / --compile-timeout / --proposal）
        for label, val in (
            ("单次解析超时秒数（--parse-timeout）", parse_timeout),
            ("单次编译超时秒数（--compile-timeout）", compile_timeout),
        ):
            if type(val) is not int or val < 1:
                raise ValueError(f"{label}须为 >= 1 的整数（收到 {val!r}）。")
            try:
                timedelta(seconds=val + 60)
            except OverflowError as exc:
                raise ValueError(f"{label}（{val!r}）超出有效时间范围。") from exc
        if args.proposal and not Path(args.proposal).is_file():
            raise ValueError(f"未找到指定的提案文件：{args.proposal}")

        try:
            print(f"=== 为项目「{project.name}」设置执行预算与授权 ===")
            print("说明：每个字段直接按回车（留空）即采用方括号中的默认值；输入 q 或按 Ctrl+C 可随时取消。")

            model_name, info = _prompt_validated(
                f"产品模型 ({MODEL} / {MODEL_VERSION})",
                model_name,
                lambda s: model_info(s),
            )
            if requested_max_out is not None:
                model_max_out = int(info["max_output_tokens"])
                if type(requested_max_out) is not int or not (MIN_OUTPUT_TOKENS <= requested_max_out <= model_max_out):
                    raise ValueError(
                        f"单次输出上限（--max-output）须为 {MIN_OUTPUT_TOKENS}..{model_max_out} 的整数（收到 {requested_max_out!r}）。"
                    )
            default_fee = "10.00"
            if args.fee is None:
                fee_str = default_fee

            requests_cap = _prompt_validated(
                "DeepSeek 最大请求次数",
                str(requests_cap),
                lambda s: _parse_int_field(s, "DeepSeek 最大请求次数", min_value=1, example="16"),
            )
            repairs_cap = _prompt_validated(
                "最大纠错次数",
                str(repairs_cap),
                lambda s: _parse_int_field(s, "最大纠错次数", min_value=0, example="6"),
            )
            single_input = _prompt_validated(
                "单次输入保守上限（字节/token）",
                str(single_input),
                lambda s: _parse_int_field(s, "单次输入保守上限", min_value=10000, example="600000"),
            )
            timeout_s = _prompt_validated(
                "单次 API 超时（秒）",
                str(timeout_s),
                lambda s: _parse_int_field(s, "单次 API 超时（秒）", min_value=60, example="1800", check_timedelta=True),
            )
            fee, max_out, downgrade_notice = _prompt_validated(
                "保守费用上限（USD，按实际回执扣费）",
                str(fee_str),
                lambda s: _resolve_fee_and_max_output(s, info, single_input, requested_max_out),
            )
            fee_str = str(fee)
            hours = _prompt_validated(
                "执行窗口时长（小时）",
                f"{hours:g}" if isinstance(hours, (int, float)) and math.isfinite(hours) else str(hours),
                _parse_hours_field,
            )
            parse_cap = _prompt_validated(
                "本地 SysML 解析最大次数",
                str(parse_cap),
                lambda s: _parse_int_field(s, "本地 SysML 解析最大次数", min_value=1, example="6"),
            )
            compile_cap = _prompt_validated(
                "本地 OpenModelica 编译最大次数",
                str(compile_cap),
                lambda s: _parse_int_field(s, "本地 OpenModelica 编译最大次数", min_value=1, example="6"),
            )
            simulate_cap = _prompt_validated(
                "本地仿真最大次数",
                str(simulate_cap),
                lambda s: _parse_int_field(s, "本地仿真最大次数", min_value=1, example="6"),
            )
            simulate_timeout = _prompt_validated(
                "单次仿真超时（秒）",
                str(simulate_timeout),
                lambda s: _parse_int_field(s, "单次仿真超时（秒）", min_value=1, example="900", check_timedelta=True),
            )
            if downgrade_notice:
                print(downgrade_notice, flush=True)
            print(
                f"\n即将写入项目授权：模型={model_name}（{info['version']}，max_tokens={max_out}，流式），"
                f"请求≤{requests_cap}次（纠错≤{repairs_cap}），费用上限 US${fee}，窗口 {hours:g} 小时，"
                f"工具次数 解析{parse_cap}/编译{compile_cap}/仿真{simulate_cap}。"
            )
            approval_text = _prompt_confirm_authorization()
        except _AuthorizeCancelled as cancelled:
            return cancelled.exit_code
    else:
        if type(requests_cap) is not int or requests_cap < 1:
            raise ValueError(f"最大请求次数（--requests）须为 >= 1 的整数（收到 {requests_cap!r}）。")
        if type(repairs_cap) is not int or repairs_cap < 0:
            raise ValueError(f"最大纠错次数（--repairs）须为 >= 0 的整数（收到 {repairs_cap!r}）。")
        if type(single_input) is not int or single_input < 10000:
            raise ValueError(f"单次输入上限（--single-input）须为 >= 10000 的整数（收到 {single_input!r}）。")
        if type(timeout_s) is not int or timeout_s < 60:
            raise ValueError(f"单次 API 超时秒数（--timeout）须为 >= 60 的整数（收到 {timeout_s!r}）。")
        try:
            timedelta(seconds=timeout_s + 60)
        except OverflowError as exc:
            raise ValueError(f"单次 API 超时秒数（--timeout={timeout_s!r}）超出有效时间范围。") from exc
        if type(hours) not in (int, float) or not math.isfinite(hours) or hours <= 0:
            raise ValueError(f"执行窗口时长（--hours）须为有限正数（收到 {hours!r}）。")
        for label, val in (
            ("本地解析最大次数（--parse-limit）", parse_cap),
            ("本地编译最大次数（--compile-limit）", compile_cap),
            ("本地仿真最大次数（--simulate-limit）", simulate_cap),
        ):
            if type(val) is not int or val < 1:
                raise ValueError(f"{label}须为 >= 1 的整数（收到 {val!r}）。")
        for label, val in (
            ("单次解析超时秒数（--parse-timeout）", parse_timeout),
            ("单次编译超时秒数（--compile-timeout）", compile_timeout),
            ("单次仿真超时秒数（--simulate-timeout）", simulate_timeout),
        ):
            if type(val) is not int or val < 1:
                raise ValueError(f"{label}须为 >= 1 的整数（收到 {val!r}）。")
            try:
                timedelta(seconds=val + 60)
            except OverflowError as exc:
                raise ValueError(f"{label}（{val!r}）超出有效时间范围。") from exc

        now_preview = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        try:
            now_preview + timedelta(hours=float(hours))
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                f"执行窗口时长（--hours={hours!r}）超出有效日期范围，请指定合理的有限正小时数。"
            ) from exc

        fee, max_out, downgrade_notice = _resolve_fee_and_max_output(
            fee_str, info, single_input, requested_max_out
        )
        if downgrade_notice:
            print(downgrade_notice, flush=True)

    in_rate = Decimal(info["peak_input_usd_per_m"])
    out_rate = Decimal(info["peak_output_usd_per_m"])

    _ensure_authorize_mutable(project)
    proposal_bytes: bytes | None = None
    if args.proposal:
        proposal_src = Path(args.proposal)
        if not proposal_src.is_file():
            raise ValueError(f"未找到指定的提案文件：{proposal_src}")
        proposal_bytes = proposal_src.read_bytes()

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    try:
        deadline = now + timedelta(hours=float(hours))
    except (OverflowError, ValueError) as exc:
        raise ValueError(
            f"执行窗口时长（--hours={hours!r}）超出有效日期范围，请指定合理的有限正小时数。"
        ) from exc

    if shared_path.exists() and not args.force:
        raise ValueError(f"项目已有执行授权：{shared_path}。若需在首次调用前调整限额或模型请加 --force（已有调用后不可覆写）。")
    auth_dir.mkdir(exist_ok=True)
    budget_id = f"v13-{sha256(project.name.encode('utf-8')).hexdigest()[:8]}-{now.strftime('%Y%m%d%H%M')}"

    if proposal_bytes is None:
        proposal_text = (
            f"# {project.name} 执行授权与预算说明\n\n"
            f"- 授权编号：{budget_id}\n"
            f"- 批准时间（UTC）：{now.isoformat()} 至 {deadline.isoformat()}（{hours:g} 小时）\n"
            f"- 产品模型：{model_name}（{info['version']}，thinking=enabled，reasoning_effort=max，max_tokens={max_out}，SSE 流式）\n"
            f"- API 限额：请求 ≤ {requests_cap} 次，纠错 ≤ {repairs_cap} 次，单次输入 ≤ {single_input}，单次超时 {timeout_s} s，保守费用上限 US${fee}\n"
            f"- 工具限额：解析 ≤ {parse_cap} 次（{parse_timeout} s），编译 ≤ {compile_cap} 次（{compile_timeout} s），仿真 ≤ {simulate_cap} 次（{simulate_timeout} s）\n"
            f"- 批准记录：{approval_text}\n"
        )
        proposal_bytes = proposal_text.encode("utf-8")

    proposal_rel = "执行授权/执行提案.md"
    proposal_path = project / proposal_rel
    proposal_path.write_bytes(proposal_bytes)

    shared = {
        "编号": budget_id,
        "状态": "已批准",
        "项目": project.name,
        "模型": model_name,
        "批准原文": approval_text,
        "依据说明": args.reason or f"通过 v13 authorize 由用户明确确认（{now.isoformat()}）",
        "开始UTC": now.isoformat(),
        "截止UTC": deadline.isoformat(),
        "提案相对路径": proposal_rel,
        "提案SHA256": sha256(proposal_bytes).hexdigest(),
        "请求次数": requests_cap,
        "纠错轮数": repairs_cap,
        "纠错请求次数": repairs_cap,
        "输入token": requests_cap * single_input,
        "输出token": requests_cap * max_out,
        "单次输入": single_input,
        "单次输出": max_out,
        "请求超时秒": timeout_s,
        "费用USD": str(fee),
        "解析次数": parse_cap,
        "编译次数": compile_cap,
        "仿真次数": simulate_cap,
        "解析超时秒": parse_timeout,
        "编译超时秒": compile_timeout,
        "仿真超时秒": simulate_timeout,
        "输入单价USD每百万": str(in_rate),
        "输出单价USD每百万": str(out_rate),
    }
    shared_path.write_bytes(json_bytes(shared))
    # 若之前有旧首次设计授权但尚未发出首次请求，清除以便重新绑定当前预览
    first_auth = auth_dir / "首次设计.json"
    if first_auth.exists() and not (project / "执行记录" / "首次整车设计").exists():
        first_auth.unlink()
    print(f"已写入项目执行授权：{shared_path}")
    print(f"授权编号：{budget_id} | 模型：{model_name} | 单次输出：{max_out} | 窗口至：{deadline.isoformat()}")
    print(f'下一步：{cmd} read "{project.name}" -> {cmd} preview "{project.name}" -> {cmd} design "{project.name}" --live')
    return 0


def _unresolved_api_slots(project: Path) -> list[dict]:
    """检查执行记录中已登记启动但尚无 HTTP 回执的未明调用（会锁定后续出站 API 请求）。"""
    exec_root = project / "执行记录"
    if not exec_root.is_dir():
        return []
    candidates = []
    first_slot = exec_root / "首次整车设计"
    if first_slot.is_dir():
        candidates.append(first_slot)
    candidates.extend(sorted(p for p in exec_root.glob("后续-[0-9][0-9]") if p.is_dir()))
    pending = []
    for slot in candidates:
        marker = slot / "启动.json"
        receipt = slot / "响应" / "HTTP.json"
        if not marker.is_file() or receipt.is_file():
            continue
        meta = {}
        try:
            loaded = json.loads(marker.read_bytes())
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, ValueError):
            pass
        err_summary = None
        err_file = slot / "传输错误.json"
        if err_file.is_file():
            try:
                err_obj = json.loads(err_file.read_bytes())
                if isinstance(err_obj, dict) and isinstance(err_obj.get("错误摘要"), str):
                    err_summary = err_obj["错误摘要"].strip() or None
            except (OSError, ValueError):
                pass
        pending.append({
            "slot": slot,
            "name": slot.name,
            "action": meta.get("动作") or ("首次整车设计" if slot.name == "首次整车设计" else "未知动作"),
            "started_utc": meta.get("启动UTC"),
            "reserved_usd": meta.get("费用保守预留USD"),
            "error_summary": err_summary,
        })
    return pending


def _followup_number(name: str | None) -> int:
    match = re.fullmatch(r"后续-(\d{2})", name or "")
    return int(match[1]) if match else 0


def _lookup_reply_registration(project: Path, record_id: str, req_sha: str, raw_id: str | None) -> str | None:
    """只读查找与指定原始回复匹配的回复登记名（如 '首次整车设计' 或 '后续-01'）。"""
    if not isinstance(raw_id, str) or not raw_id:
        return None
    executions = project / "执行记录"
    if not executions.is_dir():
        return None
    candidates = []
    if (executions / "首次整车设计").is_dir():
        candidates.append("首次整车设计")
    candidates.extend(sorted(
        p.name for p in executions.iterdir()
        if p.is_dir() and re.fullmatch(r"后续-\d{2}", p.name)
    ))
    matched = None
    for name in candidates:
        action = executions / name
        launch_p = action / "启动.json"
        http_p = action / "响应" / "HTTP.json"
        if not (launch_p.is_file() and http_p.is_file()):
            continue
        try:
            launch = json.loads(launch_p.read_bytes())
            http = json.loads(http_p.read_bytes())
        except (OSError, ValueError):
            continue
        if http.get("原始回复SHA256") != raw_id or launch.get("输入记录") != record_id:
            continue
        if name == "首次整车设计":
            if launch.get("请求SHA256") != req_sha:
                continue
        else:
            if launch.get("动作") != "整车设计纠错" or launch.get("原始请求SHA256") != req_sha:
                continue
        matched = name
    return matched


def _api_budget_exhaustion_reasons(
    project: Path,
    shared: dict | None,
    spent: dict | None,
    *,
    needs_repair: bool,
    is_source_repair: bool = False,
) -> list[str]:
    """检查共享预算是否已无法支撑下一次外部 API 调用（请求次数/纠错次数/输出 token/保守费用底线）。"""
    if not isinstance(shared, dict) or not isinstance(spent, dict):
        return []
    reasons: list[str] = []

    req_cap = shared.get("请求次数")
    if type(req_cap) is int and (req_cap - spent.get("请求", 0)) <= 0:
        reasons.append(f"API 请求次数已用尽（{spent.get('请求', 0)}/{req_cap}）")

    if needs_repair:
        supp_handled = False
        if is_source_repair:
            supp_path = project / "执行授权" / "双源码纠错.json"
            if supp_path.is_file():
                try:
                    supp = json.loads(supp_path.read_bytes())
                except (OSError, ValueError):
                    supp = None
                if isinstance(supp, dict) and type(supp.get("请求次数")) is int:
                    supp_handled = True
                    used_src = spent.get("源码纠错请求次数", 0)
                    if (supp["请求次数"] - used_src) <= 0:
                        reasons.append(f"双源码纠错补充次数已用尽（{used_src}/{supp['请求次数']}）")
        if not supp_handled:
            caps = [v for v in (shared.get("纠错轮数"), shared.get("纠错请求次数")) if type(v) is int]
            if caps:
                repair_cap = min(caps)
                used_repairs = spent.get("纠错请求次数", 0)
                if (repair_cap - used_repairs) <= 0:
                    reasons.append(f"纠错次数已用尽（{used_repairs}/{repair_cap}）")

    out_cap = shared.get("输出token")
    if type(out_cap) is int:
        rem_out = out_cap - spent.get("输出", 0)
        if rem_out < MIN_OUTPUT_TOKENS:
            reasons.append(f"剩余输出 token 不足安全底线（剩余 {max(0, rem_out)} < {MIN_OUTPUT_TOKENS}）")

    try:
        fee_cap = Decimal(str(shared["费用USD"]))
    except (KeyError, TypeError, InvalidOperation):
        fee_cap = None
    if fee_cap is not None and fee_cap.is_finite():
        spent_fee = spent.get("估算费用USD上界", Decimal(0))
        if not isinstance(spent_fee, Decimal):
            try:
                spent_fee = Decimal(str(spent_fee))
            except InvalidOperation:
                spent_fee = Decimal(0)
        rem_fee = fee_cap - spent_fee
        min_safe_fee = Decimal(0)
        try:
            model_name = shared.get("模型")
            info = SUPPORTED_MODELS.get(model_name) or SUPPORTED_MODELS[MODEL]
            in_rate = Decimal(str(shared.get("输入单价USD每百万", info["peak_input_usd_per_m"])))
            out_rate = Decimal(str(shared.get("输出单价USD每百万", info["peak_output_usd_per_m"])))
            if in_rate.is_finite() and out_rate.is_finite() and out_rate > 0:
                min_safe_fee = (
                    in_rate * Decimal(512) + out_rate * Decimal(MIN_OUTPUT_TOKENS)
                ) / Decimal(1_000_000)
        except (KeyError, TypeError, InvalidOperation):
            min_safe_fee = Decimal(0)
        if rem_fee <= Decimal(0) or (min_safe_fee > Decimal(0) and rem_fee < min_safe_fee):
            reasons.append(
                f"剩余保守费用不足安全底线（剩余 US${max(Decimal(0), rem_fee):.4f} < 最低预留 US${min_safe_fee:.4f}）"
            )

    return reasons


def run_status(project: Path) -> int:
    if not project.is_dir():
        raise ValueError(f"没有找到项目：{project.name}")
    cmd = cli_cmd()
    print(f"=== 项目状态：{project.name} ===")
    print(f"目录：{project}")

    shared = None
    spent = None
    shared_path = project / "执行授权" / "共享预算.json"
    if shared_path.is_file():
        shared = json.loads(shared_path.read_bytes())
        from design_followup import usage
        spent = usage(project)
        print(
            f"授权：{shared.get('状态')} | 编号={shared.get('编号')} | 模型={shared.get('模型')} "
            f"| 单次输出={shared.get('单次输出')} | 截止={shared.get('截止UTC')}"
        )
        print(f"API 用量：请求 {spent['请求']}/{shared.get('请求次数')} | 纠错 {spent['纠错请求次数']}/{shared.get('纠错请求次数')} | "
              f"估算费用上界 US${spent['估算费用USD上界']:.4f} / US${shared.get('费用USD')}")
    else:
        print(f'授权：未授权（运行 `{cmd} authorize "{project.name}"` 设置预算）')

    pending_slots = _unresolved_api_slots(project)
    if pending_slots:
        names = "、".join(item["name"] for item in pending_slots)
        print(
            f"未明回执锁定：检测到 {len(pending_slots)} 条未取得 HTTP 回执的 API 启动记录（{names}），"
            "项目出站守门已锁定后续外部 API 请求以防重复计费。"
        )
        for item in pending_slots:
            parts = [f"动作={item['action']}"]
            if item.get("started_utc"):
                parts.append(f"启动={item['started_utc']}")
            if item.get("reserved_usd") is not None:
                parts.append(f"预留=US${item['reserved_usd']}")
            if item.get("error_summary"):
                parts.append(f"错误={item['error_summary']}")
            print(f"  - {item['slot']}（{' | '.join(parts)}）")

    # 1. 读表与预览
    record = None
    preview = None
    next_cmd = f'{cmd} read "{project.name}"'
    try:
        record = resolve_record_dir(project, None)
        print(f"最新读表：{record.name[:16]}... ({record.name})")
        next_cmd = f'{cmd} preview "{project.name}"'
    except ValueError:
        print("读表记录：无")

    if record is not None:
        try:
            preview, req_sha = resolve_preview_id(record, None)
            print(f"最新预览：{req_sha[:16]}...")
            next_cmd = f'{cmd} design "{project.name}" --live'
        except ValueError:
            print("预览请求：无")

    # 2. 读回与审阅
    latest_rb = None
    if preview is not None:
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
            rb_reg = (
                _lookup_reply_registration(project, record.name, req_sha, rb_obj.get("原始回复SHA256"))
                if rb_obj.get("来源") == "DeepSeek 实际调用"
                else None
            )
            rb_fnum = _followup_number(rb_reg)
            chk_entries.append((
                (rb_fnum, folder.stat().st_mtime, folder.name),
                folder, rb_bytes, rb_obj, rb_reg, rb_fnum,
            ))
        if chk_entries:
            chk_entries.sort(key=lambda item: item[0])
            _, latest_chk, rb_bytes, rb, rb_reg, rb_fnum = chk_entries[-1]
            rb_sha = sha256(rb_bytes).hexdigest()
            rb_state = rb.get("状态")
            rb_issues = rb.get("缺项", [])
            if not isinstance(rb_issues, list):
                rb_issues = []
            latest_rb = {
                "record_id": record.name,
                "req_sha": req_sha,
                "rb_sha": rb_sha,
                "state": rb_state,
                "issues": rb_issues,
                "reg": rb_reg,
                "fnum": rb_fnum,
                "mtime": latest_chk.stat().st_mtime,
            }
            print(f"最新设计读回：{rb_state} ({rb_sha[:16]}...，缺项 {len(rb_issues)} 条)")
            if rb_state == "可供审阅":
                next_cmd = f'{cmd} review "{project.name}" --brief'
            elif rb_state == "回复读取失败":
                if rb_issues:
                    first_err = str(rb_issues[0]).strip()
                    if len(first_err) > 200:
                        first_err = first_err[:197] + "..."
                    if first_err:
                        print(f"  读取失败原因：{first_err}")
                next_cmd = f'{cmd} correct-design "{project.name}" --issue "请按严格合法JSON重新输出"'
            elif rb_state in {"设计待澄清", "只有参数"}:
                next_cmd = (
                    f'{cmd} inspect-design "{project.name}" --summary '
                    f'或 {cmd} correct-design "{project.name}" --issue "按缺项修正"'
                )
            else:
                next_cmd = f'{cmd} correct-design "{project.name}" --issue "请按严格合法JSON重新输出"'

    # 3. 已发布/已确认设计
    design_id = None
    confirmed = False
    try:
        design_id = resolve_design_id(project, None)
        conf_dir = locate_saved(project / "设计审阅", "确认", design_id)
        confirmed = conf_dir.is_dir()
        print(f"当前设计：{design_id[:16]}... | 确认状态：{'已确认' if confirmed else '待确认'}")
        if not confirmed:
            newer_rb = False
            if latest_rb is not None:
                plan_dir = locate_saved(project / "设计审阅", "方案", design_id)
                ver_file = io_path(plan_dir / "设计版本.json")
                design_ver = None
                if ver_file.is_file():
                    try:
                        design_ver = json.loads(ver_file.read_bytes())
                    except (OSError, ValueError):
                        design_ver = None
                if (isinstance(design_ver, dict)
                        and design_ver.get("输入记录") == latest_rb["record_id"]
                        and design_ver.get("请求SHA256") == latest_rb["req_sha"]
                        and latest_rb["rb_sha"] != design_ver.get("读回结果SHA256")):
                    design_reg = design_ver.get("回复登记")
                    design_fnum = _followup_number(design_reg)
                    if latest_rb["fnum"] > design_fnum:
                        newer_rb = True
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
                            newer_rb = True
            if newer_rb:
                rb_tag = (
                    f"{latest_rb['reg']}，{latest_rb['rb_sha'][:16]}..."
                    if latest_rb["reg"]
                    else f"{latest_rb['rb_sha'][:16]}..."
                )
                if latest_rb["state"] == "可供审阅":
                    print(
                        f"提示：存在更新一轮可供审阅回复（{rb_tag}），"
                        f"尚未更新当前待确认设计（旧版 {design_id[:16]}...）。"
                    )
                    next_cmd = f'{cmd} review "{project.name}" --brief'
                else:
                    print(
                        f"告警：最新修订（{rb_tag}）仍为 {latest_rb['state']}"
                        f"（缺项 {len(latest_rb['issues'])} 条），当前待确认设计仍为旧版 {design_id[:16]}...。"
                    )
            else:
                next_cmd = f'{cmd} confirm "{project.name}" --actor 你的名字 --approve'
        else:
            next_cmd = f'{cmd} generate "{project.name}"'
    except ValueError:
        pass

    # 4. 双源码
    sources = None
    current_manifest_sha = None
    assembly_failed = False
    is_component_assembly = False
    is_multibody_assembly = False
    try:
        sources = resolve_sources_dir(project, None)
        manifest_bytes = (sources / "manifest.json").read_bytes()
        current_manifest_sha = sha256(manifest_bytes).hexdigest()
        manifest = json.loads(manifest_bytes)
        comp_meta = manifest.get("component_manifest")
        is_component_assembly = "component_manifest" in manifest
        is_multibody_assembly = isinstance(comp_meta, dict) and comp_meta.get("library_kind") == "v13_multibody"
        if is_multibody_assembly:
            mode = "通用多体装配"
        elif is_component_assembly:
            mode = "组件装配"
        else:
            mode = "独立生成"
        print(f"最新双源码：{sources.name}（{mode}，模型名={manifest.get('model_name')}）")
        check_path = sources / "装配核查.json"
        if check_path.is_file():
            try:
                check_data = json.loads(check_path.read_bytes())
            except (OSError, ValueError):
                check_data = None
            if isinstance(check_data, dict) and check_data.get("status") != "PASS":
                assembly_failed = True
                raw_status = check_data.get("status")
                status_label = "FAIL" if raw_status in (None, "", "FAIL") else f"FAIL ({raw_status})"
                print(f"装配核查：{status_label}")
                langs = check_data.get("languages")
                if isinstance(langs, dict):
                    shown = 0
                    for lang, info in langs.items():
                        if not isinstance(info, dict):
                            continue
                        lang_issues = info.get("issues")
                        if isinstance(lang_issues, list):
                            for issue in lang_issues[:3]:
                                print(f"  [{lang}] {issue}")
                                shown += 1
                                if shown >= 6:
                                    break
                        if shown >= 6:
                            break
                if is_multibody_assembly:
                    fail_lang = "modelica"
                    if (
                        isinstance(langs, dict)
                        and isinstance(langs.get("modelica"), dict)
                        and langs["modelica"].get("status") == "PASS"
                        and isinstance(langs.get("sysml"), dict)
                        and langs["sysml"].get("status") not in (None, "PASS")
                    ):
                        fail_lang = "sysml"
                    next_cmd = f'{cmd} correct-source "{project.name}" --language {fail_lang}'
                else:
                    next_cmd = (
                        f'检查 {sources / "装配核查.json"} 缺项（已停止进入解析与仿真；'
                        f'请在预算内修正后重新生成，或在新建项目时预留更宽裕的 --repairs 额度）'
                    )
        if not assembly_failed:
            next_cmd = f'{cmd} parse "{project.name}"'
    except ValueError:
        pass

    # 5. 工具账本
    readback_fail_dir = None
    db = project / "执行记录" / "工具账本.sqlite"
    if db.is_file():
        conn = sqlite3.connect(db)
        try:
            rows = conn.execute("SELECT operation, number, result FROM attempts ORDER BY operation, number").fetchall()
        finally:
            conn.close()
        summary = {}
        active_records: dict[str, list[tuple[int, str, dict | None]]] = {
            "parse": [],
            "compile": [],
            "simulate": [],
        }
        for op, num, raw in rows:
            parsed_res = None
            if raw:
                try:
                    parsed_res = json.loads(raw)
                except ValueError:
                    parsed_res = None
            st = parsed_res.get("status") if isinstance(parsed_res, dict) else "RUNNING/UNKNOWN"
            summary.setdefault(op, []).append(f"#{num}:{st}")
            if op in active_records:
                if current_manifest_sha is None:
                    active_records[op].append((num, st, parsed_res))
                elif isinstance(parsed_res, dict) and parsed_res.get("manifest_sha256") == current_manifest_sha:
                    active_records[op].append((num, st, parsed_res))
        if summary:
            print("工具记录：" + " | ".join(f"{op}({','.join(vals)})" for op, vals in summary.items()))

        if not assembly_failed:
            sim_passes = [rec for rec in active_records["simulate"] if rec[1] == "PASS"]
            comp_passes = [rec for rec in active_records["compile"] if rec[1] == "PASS"]
            parse_passes = [rec for rec in active_records["parse"] if rec[1] == "PASS"]

            if sim_passes:
                latest_sim_res = sim_passes[-1][2]
                latest_sim_dir = (
                    Path(latest_sim_res["evidence_dir"])
                    if isinstance(latest_sim_res, dict) and latest_sim_res.get("evidence_dir")
                    else None
                )
                has_readback_pass = False
                has_readback_fail = False
                latest_readback_fail_reason = None
                judge_status = None
                judge_conclusion = None
                if latest_sim_dir is not None and latest_sim_dir.is_dir():
                    for rb_file in sorted(
                        latest_sim_dir.glob("readback-*.json"),
                        key=lambda p: (p.stat().st_mtime, p.name),
                    ):
                        try:
                            rb_data = json.loads(rb_file.read_bytes())
                            rb_status = rb_data.get("status")
                            if rb_status == "PASS":
                                has_readback_pass = True
                                break
                            if rb_status and rb_status != "PASS":
                                has_readback_fail = True
                                reason = rb_data.get("reason")
                                if isinstance(reason, str) and reason.strip():
                                    latest_readback_fail_reason = reason.strip()
                        except (OSError, ValueError):
                            pass
                    for tr_file in sorted(latest_sim_dir.glob("trajectory-*.json")):
                        try:
                            tr_data = json.loads(tr_file.read_bytes())
                            tr_status = tr_data.get("analysis_status")
                            if tr_status:
                                judge_status = tr_status
                                task_obj = tr_data.get("task")
                                conc = task_obj.get("conclusion") if isinstance(task_obj, dict) else None
                                judge_conclusion = conc.strip() if isinstance(conc, str) and conc.strip() else None
                                if tr_status == "PASS":
                                    break
                        except (OSError, ValueError):
                            pass
                judge_label = f"{judge_status} · {judge_conclusion}" if judge_conclusion else str(judge_status)
                if not has_readback_pass and has_readback_fail:
                    readback_fail_dir = latest_sim_dir
                    rb_label = f"FAIL · {latest_readback_fail_reason}" if latest_readback_fail_reason else "FAIL"
                    if judge_status is not None:
                        print(f"读回与判读：readback({rb_label}) | judge({judge_label})")
                    else:
                        print(f"读回与判读：readback({rb_label})")
                    next_cmd = (
                        f'检查读回失败与源码缺项（查看 {latest_sim_dir} 中的 readback-*.json，'
                        f'核查无误后可运行 `{cmd} correct-source "{project.name}" --language modelica`）'
                    )
                elif not has_readback_pass:
                    print("读回与判读：readback(未运行)")
                    next_cmd = f'{cmd} readback "{project.name}"'
                elif judge_status is None:
                    print("读回与判读：readback(PASS) | judge(未运行)")
                    next_cmd = f'{cmd} judge "{project.name}" --brief'
                elif judge_status == "PASS":
                    print(f"读回与判读：readback(PASS) | judge({judge_label})")
                    next_cmd = f'{cmd} follow-up "{project.name}" --topic 全程 --brief 或 {cmd} reopen "{project.name}"'
                else:
                    print(f"读回与判读：readback(PASS) | judge({judge_label})")
                    next_cmd = f'{cmd} judge "{project.name}" --brief（检查读回或判读证据）'
            elif active_records["simulate"] and active_records["simulate"][-1][1] == "FAIL":
                latest_sim_res = active_records["simulate"][-1][2]
                sim_summary = extract_simulate_failure_summary(latest_sim_res)
                print(f"仿真失败摘要：{sim_summary}")
                sim_comp_meta = (
                    latest_sim_res.get("component_manifest")
                    if isinstance(latest_sim_res, dict)
                    else None
                )
                sim_is_multibody = is_multibody_assembly or (
                    isinstance(sim_comp_meta, dict)
                    and sim_comp_meta.get("library_kind") == "v13_multibody"
                )
                sim_is_component = is_component_assembly or (
                    isinstance(latest_sim_res, dict) and "component_manifest" in latest_sim_res
                )
                if sim_is_multibody:
                    next_cmd = f'{cmd} correct-source "{project.name}" --language modelica'
                elif sim_is_component:
                    sim_ev_dir = (
                        latest_sim_res.get("evidence_dir")
                        if isinstance(latest_sim_res, dict) and latest_sim_res.get("evidence_dir")
                        else "仿真证据目录"
                    )
                    next_cmd = (
                        f"先查看 {sim_ev_dir} 中的失败日志（simulation.stdout.log / tool-result.json）"
                        "或调整设计参数后再决定是否重跑仿真"
                    )
                else:
                    next_cmd = (
                        f'{cmd} correct-source "{project.name}" --language modelica '
                        '--issue "按仿真失败/抖振日志修正"'
                    )
            elif comp_passes:
                next_cmd = f'{cmd} simulate "{project.name}"'
            elif active_records["compile"] and active_records["compile"][-1][1] == "FAIL":
                latest_compile_res = active_records["compile"][-1][2]
                err_lines = extract_compile_error_lines(latest_compile_res)
                core_errors = [line for line in err_lines if re.search(r"\berror:", line, re.I)]
                selected_errors = (core_errors or err_lines)[:5]
                if selected_errors:
                    print("编译报错摘要：")
                    for line in selected_errors:
                        print(f"  {line}")
                elif isinstance(latest_compile_res, dict) and latest_compile_res.get("reason"):
                    print(f"编译报错摘要：{latest_compile_res['reason']}")
                next_cmd = f'{cmd} correct-source "{project.name}" --language modelica'
            elif parse_passes:
                next_cmd = f'{cmd} compile "{project.name}"'
            elif active_records["parse"] and active_records["parse"][-1][1] == "FAIL":
                latest_parse_res = active_records["parse"][-1][2]
                fail_lang = _detect_parse_fail_language(latest_parse_res)
                if isinstance(latest_parse_res, dict):
                    parse_notes: list[str] = []
                    sysml_issues = (latest_parse_res.get("sysml") or {}).get("issues") if isinstance(latest_parse_res.get("sysml"), dict) else None
                    if isinstance(sysml_issues, list):
                        parse_notes.extend(str(x) for x in sysml_issues[:3] if x)
                    pm = latest_parse_res.get("parameter_mapping")
                    if isinstance(pm, dict) and pm.get("status") != "PASS":
                        if pm.get("reason"):
                            parse_notes.append(str(pm["reason"]))
                        elif pm.get("missing_or_different"):
                            parse_notes.append("参数映射不一致：" + ", ".join(str(x) for x in pm["missing_or_different"][:8]))
                    if not parse_notes and latest_parse_res.get("reason"):
                        parse_notes.append(str(latest_parse_res["reason"]))
                    if parse_notes:
                        print("解析报错摘要：" + " | ".join(parse_notes[:3]))
                next_cmd = f'{cmd} correct-source "{project.name}" --language {fail_lang}'

    paid_api_tokens = (f"{cmd} design ", f"{cmd} correct-design ", f"{cmd} generate ", f"{cmd} correct-source ")
    repair_api_tokens = (f"{cmd} correct-design ", f"{cmd} correct-source ")

    if pending_slots and any(token in next_cmd for token in paid_api_tokens):
        first_pending = pending_slots[0]["slot"]
        next_cmd = (
            f"请先核对 DeepSeek 控制台账单与未明记录目录 {first_pending}（启动.json / 传输错误.json）"
            "确认该次请求是否已实际计费，切勿盲目重跑出站命令；核实后再人工处理未明记录或新建项目重跑"
            "（离线只读命令如 status / reopen / follow-up 仍可用）"
        )
    elif any(token in next_cmd for token in paid_api_tokens):
        needs_repair = any(token in next_cmd for token in repair_api_tokens)
        is_source_repair = f"{cmd} correct-source " in next_cmd
        exhausted_reasons = _api_budget_exhaustion_reasons(
            project,
            shared,
            spent,
            needs_repair=needs_repair,
            is_source_repair=is_source_repair,
        )
        if exhausted_reasons:
            readonly_hints: list[str] = []
            if latest_rb is not None and latest_rb.get("state") in {"设计待澄清", "只有参数"}:
                readonly_hints.append(f'{cmd} inspect-design "{project.name}" --summary')
            if readback_fail_dir is not None:
                readonly_hints.append(f"查看 {readback_fail_dir} 中的 readback-*.json")
            if sources is not None:
                readonly_hints.append(f'{cmd} check-sources "{project.name}"')
            elif design_id is not None:
                readonly_hints.append(f'查看 {project / "设计审阅"} 中的设计方案与 Excel')
            readonly_suffix = (
                f"；只读查看仍可用：{' 或 '.join(readonly_hints)}"
                if readonly_hints
                else "；离线只读查看命令（如 inspect-design / check-sources / reopen / follow-up）仍可用"
            )
            next_cmd = (
                "本项目已达 API 请求/纠错/预算上限"
                f"（{'；'.join(exhausted_reasons)}），无法继续外部调用；"
                f'请新建项目（{cmd} new <新项目> --from "{project / "规格填写.xlsx"}"）并重新授权预算'
                f"{readonly_suffix}"
            )

    # 6. 自主控制闭环与最佳轮次（best_round，优先展示以防退步或编译失败叶节点遮蔽最佳成果）
    loop_summary_info = None
    if (project / "控制闭环").is_dir():
        try:
            if __package__:
                from .control_loop import latest_control_loop_summary
            else:
                from control_loop import latest_control_loop_summary
            loop_summary_info = latest_control_loop_summary(project)
        except Exception:
            loop_summary_info = None
    if loop_summary_info is not None:
        summary_path, loop_summary = loop_summary_info
        loop_status = str(loop_summary.get("status") or "UNKNOWN")
        rounds_list = loop_summary.get("rounds") if isinstance(loop_summary.get("rounds"), list) else []
        max_rounds_cfg = loop_summary.get("max_rounds")
        completed_iter = sum(
            1 for item in rounds_list
            if isinstance(item, dict) and isinstance(item.get("round"), int) and item.get("round", 0) > 0
        )
        print(
            f"控制闭环：状态={loop_status} | 已执行迭代={completed_iter}/{max_rounds_cfg} | "
            f"总结={summary_path}"
        )
        if loop_summary.get("stop_reason"):
            print(f"  闭环说明：{loop_summary['stop_reason']}")
        best_round_raw = loop_summary.get("best_round")
        best_metrics = loop_summary.get("best_metrics") if isinstance(loop_summary.get("best_metrics"), dict) else {}
        if isinstance(best_round_raw, dict):
            b_idx = best_round_raw.get("round", "?")
            best_metrics = {**best_round_raw, **best_metrics}
        else:
            b_idx = best_round_raw
        best_src_raw = loop_summary.get("best_sources_dir") or best_metrics.get("sources_dir")
        best_sim_att = loop_summary.get("best_simulation_attempt")
        if best_sim_att is None:
            best_sim_att = best_metrics.get("simulation_attempt")
        if b_idx is not None and isinstance(best_src_raw, str) and best_src_raw.strip():
            best_src_path = Path(best_src_raw)
            asc_p = best_metrics.get("ascent_passed_steps")
            asc_t = best_metrics.get("ascent_total_steps")
            desc_p = best_metrics.get("descent_passed_steps")
            desc_t = best_metrics.get("descent_total_steps")
            net_x = best_metrics.get("net_x_m")
            if net_x is None:
                net_x = best_metrics.get("net_displacement_m")
            conc = best_metrics.get("task_conclusion") or best_metrics.get("conclusion") or "未知"
            step_parts = []
            if asc_p is not None and asc_t is not None:
                step_parts.append(f"上楼 {asc_p}/{asc_t} 级")
            if desc_p is not None and desc_t is not None and desc_t > 0:
                step_parts.append(f"下楼 {desc_p}/{desc_t} 级")
            step_str = " / ".join(step_parts) if step_parts else "无阶梯统计"
            net_str = f"{float(net_x):.3f} m" if isinstance(net_x, (int, float)) else "N/A"
            att_str = f"仿真 #{best_sim_att}" if best_sim_att is not None else "仿真未知"
            print(
                f"最佳轮次（best_round）：第 {b_idx} 轮 | 源码={best_src_path.name} | {att_str} | "
                f"{step_str} | 净位移={net_str} | 结论={conc}"
            )
            leaf_masked = False
            if sources is not None:
                try:
                    leaf_masked = sources.resolve() != best_src_path.resolve()
                except OSError:
                    leaf_masked = str(sources) != str(best_src_path)
            if leaf_masked:
                print(
                    f"提示：最新源码（{sources.name}）为退步或失败叶节点，未优于历史最佳；"
                    f"已保留 best_round（第 {b_idx} 轮 / {best_src_path.name}）不被遮蔽。"
                )
            print(f'  复开最佳轮次：{cmd} reopen "{project.name}" --best')
            print(f'  诊断最佳轮次：{cmd} diagnose "{project.name}" --best')
            print(f'  指定源码复开：{cmd} reopen "{project.name}" --sources "{best_src_path}"')
            advice_raw = loop_summary.get("redesign_advice_path")
            if isinstance(advice_raw, str) and advice_raw.strip():
                print(f"  物理改型建议：{advice_raw}")
            if leaf_masked or assembly_failed or loop_status in {
                "COMPLETED",
                "STOPPED_HARD_BOTTLENECK",
                "STOPPED_NO_PROGRESS",
                "STOPPED_MAX_ROUNDS",
                "STOPPED_BUDGET_EXHAUSTED",
                "INTERRUPTED_BY_USER",
            }:
                next_cmd = (
                    f'{cmd} reopen "{project.name}" --best 或 {cmd} diagnose "{project.name}" --best'
                )

    print(f"推荐下一步：{next_cmd}")
    return 0


_BRIEF_REVIEW_SECTIONS = (
    ("整车设计", "版本与任务"),
    ("设计参数", "入模数值参数"),
    ("验证与修订", "轮缘速度与扭矩核对"),
    ("验证与修订", "需澄清事项"),
    ("验证与修订", "本版修改"),
)


def _review_next_step(project: Path, design_id: str) -> str:
    cmd = cli_cmd()
    if design_id and locate_saved(project / "设计审阅", "确认", design_id).is_dir():
        return f'下一步：当前版本已确认，可运行 {cmd} generate "{project.name}"'
    return (
        f'下一步：请审阅上述 Excel 与摘要；确认运行 {cmd} confirm "{project.name}" --actor 你的名字 --approve；'
        f'修订 AI 委派/估算项运行 {cmd} correct-design "{project.name}" --issue "..."；'
        f'若需修改原表「用户已给」锁定值，请改 Excel 后用 {cmd} new <新项目> --from <已改表.xlsx> 新建项目'
    )


def _print_brief_section(title: str, rows: list[tuple]) -> None:
    print(format_brief_section(title, rows))


def _print_brief_review(project: Path, design_id: str) -> None:
    import design_review as review_mod

    directory = project / "设计审阅"
    destination = locate_saved(directory, "方案", design_id)
    version = json.loads(io_path(destination / review_mod.VERSION).read_bytes())
    sections = review_mod._sections(version, design_id, brief=True)
    by_key = {(sheet, title): rows for sheet, title, rows in sections}

    print(f"=== 整车设计精简审阅（--brief）：{project.name} ===")
    for key in _BRIEF_REVIEW_SECTIONS:
        title = key[1]
        if key in by_key:
            _print_brief_section(title, by_key[key])
        elif title == "入模数值参数":
            print("\n[入模数值参数]")
            print("  （本版未单列结构化入模数值参数，详见审阅 Excel「设计参数」页）")
            print("  [提示] 缺少结构化「入模数值参数」时，后续 generate 将无法走 V13MultiBody 3 库多体装配与 improve-control 控制闭环；若属多体/主动机构构型，建议先 correct-design 补齐后再 confirm。")

    normalizations = version.get("自动归一化")
    if isinstance(normalizations, list) and normalizations:
        norm_rows = [
            (
                str(item.get("位置") or item.get("字段名") or f"项 {idx}"),
                f"{item.get('原候选值')!r} -> null（{item.get('说明', '')}）",
            )
            for idx, item in enumerate(normalizations, 1)
            if isinstance(item, dict)
        ]
        if norm_rows:
            _print_brief_section(f"自动归一化提醒（共 {len(norm_rows)} 条）", norm_rows)

    candidate = version.get("整车候选") if isinstance(version, dict) else {}
    mu_rows = review_mod.friction_coefficient_highlight(candidate, version=version)
    if mu_rows:
        _print_brief_section("轮地摩擦系数核对", mu_rows)

    wall_warn = review_mod.geometric_wall_block_warning(
        candidate.get("入模数值参数") if isinstance(candidate, dict) else None
    )
    if wall_warn:
        _print_brief_section("几何硬伤提醒", [("必撞立面", wall_warn)])

    stiff_warns = review_mod.contact_stiffness_warning_lines(version)
    if stiff_warns:
        stiff_rows = [
            (f"提醒 {idx}" if len(stiff_warns) > 1 else "核对提醒", line)
            for idx, line in enumerate(stiff_warns, 1)
        ]
        _print_brief_section("接触刚度与阻尼核对提醒", stiff_rows)

    design_obj = candidate.get("整车设计") if isinstance(candidate, dict) else {}
    n_parts = len(design_obj.get("部件", [])) if isinstance(design_obj, dict) else 0
    n_conns = len(design_obj.get("连接", [])) if isinstance(design_obj, dict) else 0
    n_fields = len(candidate.get("字段清单", [])) if isinstance(candidate, dict) else 0
    n_crit = len(candidate.get("完成判据", [])) if isinstance(candidate, dict) else 0
    n_obs = len(candidate.get("所需观测", [])) if isinstance(candidate, dict) else 0
    print(
        f"\n（精简模式：整车设计六组明细[部件 {n_parts} / 连接 {n_conns}]、规格字段 {n_fields} 项、"
        f"完成判据 {n_crit} 项与所需观测 {n_obs} 项均已完整落盘至下方 Excel 与完整终端摘录。）"
    )
    print(
        f"审阅 Excel：{destination / review_mod.WORKBOOK}\n"
        f"终端摘录：{destination / review_mod.TERMINAL}\n"
        f"设计SHA256：{design_id}"
    )


def run_review_cli(args, project: Path) -> int:
    from design_review import run_review_command

    if not getattr(args, "brief", False):
        rc = run_review_command(args, project)
        if rc == 0:
            try:
                design_id = resolve_design_id(project, None)
            except ValueError:
                design_id = ""
            if design_id:
                _print_review_wall_block_warning(project, design_id)
            print(_review_next_step(project, design_id))
        return rc

    buf = StringIO()
    with redirect_stdout(buf):
        rc = run_review_command(args, project)
    captured = buf.getvalue()
    if rc != 0:
        if captured:
            print(captured, end="")
        return rc

    design_id = None
    if "设计SHA256：" in captured:
        tail_lines = captured.rsplit("设计SHA256：", 1)[1].strip().splitlines()
        if tail_lines and HEX_FULL.fullmatch(tail_lines[0].strip()):
            design_id = tail_lines[0].strip()
    if design_id is None:
        design_id = resolve_design_id(project, None)
    _print_brief_review(project, design_id)
    print(_review_next_step(project, design_id))
    return 0


def _resolve_read_only_sim_attempt(project: Path, sources: Path, records: tuple) -> int:
    """从只读工具账本快照解析最新仿真序号，全程不以读写模式打开 SQLite。"""
    if __package__:
        from .design_tools import bound_sources
    else:
        from design_tools import bound_sources
    _, manifest_sha, _ = bound_sources(project, sources)
    sim_rows = [(num, raw) for op, num, *_rest, raw in records if op == "simulate"]
    if not sim_rows:
        raise ValueError("本项目尚无可用的仿真运行记录，请先完成 simulate 与 readback。")
    matched = None
    for num, raw in reversed(sim_rows):
        if raw:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if rec.get("manifest_sha256") == manifest_sha:
                matched = num
                break
    return int(matched if matched is not None else sim_rows[-1][0])


def _collect_run_problems(
    manifest: dict,
    simulation: dict,
    compiled: dict,
    readback: dict | None,
    *,
    is_multibody: bool,
    rows: list | None = None,
    fault: str | None = None,
) -> list[str]:
    if __package__:
        from . import design_trajectory as traj
    else:
        import design_trajectory as traj
    return traj.collect_run_problems(
        manifest,
        simulation,
        compiled,
        readback,
        is_multibody=is_multibody,
        rows=rows,
        fault=fault,
    )


def _is_planar_route(manifest: dict, sources: Path | None, traj_mod) -> bool:
    if not isinstance(manifest, dict) or traj_mod._should_use_multibody(manifest):
        return False
    schema = str(manifest.get("mapping_schema") or "").strip().lower()
    if schema in {"confirmed_planar_v1", "planar"}:
        return True
    terrain = manifest.get("terrain_mapping")
    if isinstance(terrain, dict) and "v13planar" in str(terrain.get("operation") or "").lower():
        return True
    comp = manifest.get("component_manifest")
    if isinstance(comp, dict) and comp.get("library_kind") != "v13_multibody":
        return True
    if sources is not None and (sources / "V13Planar.mo").is_file():
        return True
    if schema != "confirmed_generic_v1":
        params = manifest.get("parameters") or {}
        if isinstance(params, dict) and traj_mod.PLANAR_REQUIRED_PARAMETERS.issubset(params):
            return True
    return False


def run_diagnose(args, project: Path) -> int:
    """只读定量力学诊断已有通用多体或经典平面仿真轨迹（默认零写入；仅显式 --save 时保存诊断 JSON）。"""
    if __package__:
        from . import design_tools as tools, design_trajectory as traj, mechanics_diagnostics as mdiag
    else:
        import design_tools as tools
        import design_trajectory as traj
        import mechanics_diagnostics as mdiag

    project = tools.checked_project(project)
    attempt = getattr(args, "attempt", None)
    if getattr(args, "best", False):
        if getattr(args, "sources", None) is not None:
            raise ValueError("--best 与 --sources 不能同时指定。")
        if __package__:
            from .control_loop import resolve_best_sources_dir
        else:
            from control_loop import resolve_best_sources_dir
        best_sources, best_attempt, _ = resolve_best_sources_dir(project)
        sources = tools.inside(best_sources, project)
        if attempt is None and best_attempt is not None:
            attempt = best_attempt
    else:
        resolved_sources = resolve_sources_dir(project, getattr(args, "sources", None))
        sources = tools.inside(resolved_sources, project)
    before = traj.run_snapshot(project)
    if attempt is None:
        attempt = _resolve_read_only_sim_attempt(project, sources, before)
    ns = argparse.Namespace(
        sources=sources,
        attempt=attempt,
        readback=getattr(args, "readback", None),
    )
    try:
        manifest, simulation, compiled, readback, binding = traj.load_run(project, ns, before)
    except KeyError as exc:
        raise ValueError(f"所选运行的证据缺少绑定字段 {exc}。") from exc

    if not traj._should_use_multibody(manifest):
        if not _is_planar_route(manifest, sources, traj):
            raise ValueError(
                "diagnose 当前仅支持通用多体（confirmed_multibody_v1）与经典平面（V13Planar / confirmed_planar_v1）仿真轨迹。"
            )
        if __package__:
            from . import planar_diagnostics as pdiag
        else:
            import planar_diagnostics as pdiag

        run_directory = Path(binding["simulate"])
        report_id = binding["readback_sha256"] or "no-readback"
        trajectory_record = None
        if readback is not None:
            tr_path = tools.inside(run_directory / f"trajectory-{report_id}.json", run_directory)
            if tr_path.is_file():
                try:
                    loaded_tr = json.loads(tr_path.read_bytes())
                    if isinstance(loaded_tr, dict):
                        trajectory_record = loaded_tr
                except (OSError, ValueError):
                    trajectory_record = None

        diag = pdiag.diagnose_planar_simulation(
            project,
            sources,
            run_directory,
            readback_record=readback,
            trajectory_record=trajectory_record,
        )

        after = traj.run_snapshot(project)
        if before != after:
            raise ValueError("只读诊断期间项目工具账本发生变动，请重新核对指定运行。")

        output = dict(diag)
        output["binding"] = binding
        output["tool_ledger_unchanged"] = True
        output["tool_ledger_snapshot_sha256"] = sha256(repr(after).encode("utf-8")).hexdigest()

        saved_path: Path | None = None
        if getattr(args, "save", False):
            saved_path = tools.inside(run_directory / f"diagnosis-planar-{report_id}.json", run_directory)
            traj.save_report(run_directory, saved_path, output)
            output["evidence_path"] = str(saved_path)

        if getattr(args, "as_json", False):
            print(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False))
        else:
            print(pdiag.format_planar_diagnosis_brief(diag))
            if saved_path is not None:
                print(f"\n已保存诊断 JSON：{saved_path}")
        return 0

    if not simulation.get("csv_path") or not simulation.get("csv_sha256"):
        raise ValueError("所选仿真缺少可核验的轨迹 CSV 文件。")

    csv_path = tools.inside(simulation["csv_path"], tools.build_root(project))
    rows, fault = traj.read_rows(csv_path, simulation["csv_sha256"], manifest)
    problems = _collect_run_problems(
        manifest,
        simulation,
        compiled,
        readback,
        is_multibody=True,
        rows=rows,
        fault=fault,
    )
    report = traj.interpret(rows, manifest, problems) | {"binding": binding}

    run_directory = Path(binding["simulate"])
    report_id = binding["readback_sha256"] or "no-readback"
    report_path = tools.inside(run_directory / f"trajectory-{report_id}.json", run_directory)
    if readback is not None and report_path.is_file() and json.loads(report_path.read_bytes()) != report:
        raise ValueError("已保存的判读与当前复算不同，请先核对同版轨迹证据。")

    diag = mdiag.diagnose_multibody(rows, manifest, report)

    after = traj.run_snapshot(project)
    if before != after:
        raise ValueError("只读诊断期间项目工具账本发生变动，请重新核对指定运行。")

    output = dict(diag)
    output["binding"] = binding
    output["tool_ledger_unchanged"] = True
    output["tool_ledger_snapshot_sha256"] = sha256(repr(after).encode("utf-8")).hexdigest()

    saved_path: Path | None = None
    if getattr(args, "save", False):
        saved_path = tools.inside(run_directory / f"mechanics-diagnostics-{report_id}.json", run_directory)
        traj.save_report(run_directory, saved_path, output)
        output["evidence_path"] = str(saved_path)

    if getattr(args, "as_json", False):
        print(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(mdiag.format_diagnostics_brief(diag))
        if saved_path is not None:
            print(f"\n已保存诊断 JSON：{saved_path}")
    return 0


def _print_review_wall_block_warning(project: Path, design_id: str) -> None:
    """在完整 review 输出末尾按需附加纯几何 h>=R 提醒（正常情况完全静默，不改动已绑定哈希的文件）。"""
    try:
        if __package__:
            from . import design_review as review_mod
        else:
            import design_review as review_mod
        destination = locate_saved(project / "设计审阅", "方案", design_id)
        version = json.loads(io_path(destination / review_mod.VERSION).read_bytes())
        candidate = version.get("整车候选") if isinstance(version, dict) else {}
        wall_warn = review_mod.geometric_wall_block_warning(
            candidate.get("入模数值参数") if isinstance(candidate, dict) else None
        )
        if wall_warn:
            _print_brief_section("几何硬伤提醒", [("必撞立面", wall_warn)])
    except Exception:
        pass


def add_project_cli_commands(commands):
    commands.add_parser("doctor", help="检查 Python 依赖、SysML 解析器、OpenModelica 和密钥配置")
    status = commands.add_parser("status", help="查看当前项目进度、预算用量与下一步推荐命令")
    status.add_argument("name", metavar="项目名")

    auth = commands.add_parser("authorize", help="为项目设置宽裕的 DeepSeek 与本地工具执行预算（免手写内部 JSON）")
    auth.add_argument("name", metavar="项目名")
    auth.add_argument(
        "--model",
        choices=list(SUPPORTED_MODELS),
        default=None,
        help=f"产品模型（全程仅支持最新模型 {MODEL} / {MODEL_VERSION}）",
    )
    auth.add_argument("--requests", type=int, default=16, help="DeepSeek 最大请求次数（默认 16）")
    auth.add_argument("--repairs", type=int, default=6, help="最大纠错次数（默认 6）")
    auth.add_argument("--single-input", type=int, default=600000, help="单次输入保守上限（默认 600000）")
    auth.add_argument("--max-output", type=int, default=None,
                      help=f"单次输出 token 上限（{MIN_OUTPUT_TOKENS}..模型上限；省略默认满额，小费用自动安全下调）")
    auth.add_argument("--timeout", type=int, default=1800, help="单次 API 超时秒数（默认 1800）")
    auth.add_argument("--fee", default=None, help="保守费用上限 USD（默认 10.00）")
    auth.add_argument("--hours", type=float, default=4.0, help="执行窗口小时数（默认 4）")
    auth.add_argument("--parse-limit", type=int, default=6, help="本地解析最大次数（默认 6）")
    auth.add_argument("--compile-limit", type=int, default=6, help="本地编译最大次数（默认 6）")
    auth.add_argument("--simulate-limit", type=int, default=6, help="本地仿真最大次数（默认 6）")
    auth.add_argument("--parse-timeout", type=int, default=180, help="单次解析超时秒数（默认 180）")
    auth.add_argument("--compile-timeout", type=int, default=600, help="单次编译超时秒数（默认 600）")
    auth.add_argument("--simulate-timeout", type=int, default=900, help="单次仿真超时秒数（默认 900）")
    auth.add_argument("--proposal", default=None, help="已有提案文件路径（省略则自动生成）")
    auth.add_argument("--reason", default="", help="批准依据说明")
    auth.add_argument("--approval-note", default="批准", help="批准原文记录（--yes 时使用）")
    auth.add_argument("--yes", action="store_true", help="非交互直接按当前参数写入授权")
    auth.add_argument("--force", action="store_true", help="覆盖已有共享预算文件")
