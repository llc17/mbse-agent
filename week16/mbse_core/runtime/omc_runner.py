"""Domain-agnostic OpenModelica (OMC) compiler & override-batch runner.

Design invariants:
- Pure standard-library implementation; ZERO imports from ``v14_*`` or any domain pack.
- All compile and simulation executions occur strictly inside a validated pure-ASCII
  working directory (default ``week16/results/omc-work/``) and NEVER inside read-only
  historical baselines (``week14`` / ``week15``).
- Prefers "compile once + ``-override`` / ``-overrideFile`` batch" execution:
  - Cleans stale CSV outputs before every scenario run so failed runs can never read stale data;
  - Switches automatically to ``-overrideFile=<ascii_file>`` when override count exceeds the
    threshold (default 12) to avoid Windows command-line length and quoting hazards;
  - Decodes subprocess stdout/stderr with ``encoding="utf-8", errors="replace"`` to avoid
    Windows GBK/UTF-8 decode crashes;
  - Enforces strict ``returncode == 0`` AND non-empty CSV verification per scenario;
  - Encapsulates ``subprocess.TimeoutExpired`` and ``OSError`` cleanly into typed results.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Literal, Sequence

from .project_store import (
    WEEK16_ROOT,
    ReadonlyLegacyPathError,
    is_readonly_legacy_path,
)

OMC_WORK_ROOT = WEEK16_ROOT / "results" / "omc-work"

DEFAULT_OMC_CANDIDATES: tuple[Path, ...] = (
    Path(r"D:\openmodelica\bin\omc.exe"),
    Path(r"C:\Program Files\OpenModelica1.25.7-64bit\bin\omc.exe"),
    Path(r"C:\Program Files\OpenModelica\bin\omc.exe"),
    Path(r"C:\OpenModelica\bin\omc.exe"),
    Path("/usr/bin/omc"),
)

_MODEL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_PARAM_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\[\]]*$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class OmcRunnerError(RuntimeError):
    """Raised on fatal OMC runner configuration or executable lookup errors."""


class OmcPathError(ValueError):
    """Raised when an OMC work directory or filename violates pure-ASCII / safety guards."""


def _serialize_value(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(v) for v in value]
    return value


@dataclass
class OmcCompileResult:
    """Typed result of a single OpenModelica ``buildModel`` invocation."""

    status: Literal["ok", "compile_failed", "timeout", "error"]
    model_name: str
    work_dir: Path
    exe_path: Path | None = None
    mos_path: Path | None = None
    omc_path: Path | None = None
    returncode: int | None = None
    elapsed_s: float = 0.0
    stdout: str = ""
    stderr: str = ""
    omc_error_lines: tuple[str, ...] = ()
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(frozen=True)
class OmcScenarioSpec:
    """Parameter-override specification for one simulation scenario in a batch."""

    scenario_id: str
    overrides: dict[str, Any] = field(default_factory=dict)
    output_csv_name: str = ""
    extra_flags: tuple[str, ...] = ()


@dataclass
class OmcScenarioResult:
    """Typed result of executing one simulation scenario from a compiled OMC executable."""

    scenario_id: str
    status: Literal["ok", "failed", "timeout", "error"]
    returncode: int | None = None
    csv_path: Path | None = None
    csv_size_bytes: int = 0
    csv_sha256: str = ""
    override_file_path: Path | None = None
    used_override_file: bool = False
    elapsed_s: float = 0.0
    stdout: str = ""
    stderr: str = ""
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class OmcBatchResult:
    """Aggregated result across all scenarios executed by ``run_override_batch``."""

    status: Literal["ok", "partial_failed", "failed"]
    exe_path: Path
    work_dir: Path
    total_count: int
    passed_count: int
    failed_count: int
    elapsed_s: float
    results: tuple[OmcScenarioResult, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


def assert_ascii_work_dir(
    path: Path | str,
    *,
    require_under_omc_work_root: bool = False,
) -> Path:
    """Validate that *path* is pure ASCII and not inside read-only ``week14``/``week15``."""
    raw = Path(path)
    if is_readonly_legacy_path(raw):
        raise ReadonlyLegacyPathError(
            f"禁止在只读历史基线目录（week14/week15）中执行 OMC 编译或仿真：{raw}"
        )
    if not str(raw).isascii():
        raise OmcPathError(f"OMC 工作目录路径必须为纯 ASCII 字符：{raw}")
    resolved = raw.resolve()
    if is_readonly_legacy_path(resolved):
        raise ReadonlyLegacyPathError(
            f"解析后的 OMC 工作目录位于只读历史基线目录（week14/week15）：{resolved}"
        )
    if not str(resolved).isascii():
        raise OmcPathError(f"解析后的 OMC 工作目录路径包含非 ASCII 字符：{resolved}")
    if require_under_omc_work_root:
        root_resolved = OMC_WORK_ROOT.resolve()
        if not resolved.is_relative_to(root_resolved):
            raise OmcPathError(
                f"OMC 工作目录必须位于 {root_resolved} 内：{resolved}"
            )
    return resolved


def find_omc_executable(
    explicit: Path | str | None = None,
    *,
    must_exist: bool = False,
) -> Path:
    """Locate ``omc`` with priority: ``explicit`` > ``OMC_PATH`` > ``PATH`` > default install paths."""
    if explicit is not None:
        p = Path(explicit)
        if p.is_file():
            return p.resolve()
        raise OmcRunnerError(f"指定的 OpenModelica 可执行文件不存在：{p}")

    env_omc = os.environ.get("OMC_PATH", "").strip()
    if env_omc:
        p = Path(env_omc)
        if p.is_file():
            return p.resolve()

    which_omc = shutil.which("omc")
    if which_omc:
        p = Path(which_omc)
        if p.is_file():
            return p.resolve()

    for cand in DEFAULT_OMC_CANDIDATES:
        if cand.is_file():
            return cand

    if must_exist:
        raise OmcRunnerError(
            "未找到 OpenModelica (omc) 可执行文件（已依次检查显式路径、OMC_PATH、PATH 与默认安装路径）。"
        )
    return DEFAULT_OMC_CANDIDATES[0]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _format_override_value(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"参数 {key!r} 的覆盖值必须为有限实数：{value!r}")
        return f"{value:.12g}"
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or not cleaned.isascii() or any(ch in cleaned for ch in ("\n", "\r", ",", ";")):
            raise ValueError(f"参数 {key!r} 的字符串覆盖值非法：{value!r}")
        return cleaned
    raise ValueError(f"参数 {key!r} 的覆盖值类型不受支持：{type(value).__name__}")


def _validate_override_pairs(overrides: dict[str, Any]) -> list[str]:
    pairs: list[str] = []
    for key, val in overrides.items():
        k = str(key).strip()
        if not _PARAM_KEY_RE.fullmatch(k):
            raise ValueError(f"非法 OMC 覆盖参数名：{key!r}")
        pairs.append(f"{k}={_format_override_value(k, val)}")
    return pairs


def _sanitize_ascii_token(raw: str, label: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or not _SAFE_FILENAME_RE.fullmatch(cleaned):
        raise OmcPathError(f"{label} 必须为非空纯 ASCII 安全标识符（仅限字母、数字、_、-、.）：{raw!r}")
    if ".." in cleaned:
        raise OmcPathError(f"{label} 禁止包含路径穿越符 '..'：{raw!r}")
    return cleaned


def _stage_ascii_mo_file(src: Path, work_dir: Path, fallback_stem: str) -> Path:
    src_path = Path(src).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Modelica 源文件不存在：{src_path}")
    fname = src_path.name
    if not fname.isascii() or not _SAFE_FILENAME_RE.fullmatch(fname):
        fname = f"{_sanitize_ascii_token(fallback_stem, 'model_name')}.mo"
    dst = work_dir / fname
    if dst.resolve() != src_path:
        shutil.copy2(src_path, dst)
    return dst


def _clean_stale_compile_artifacts(work_dir: Path, model_name: str) -> None:
    stem = model_name.replace(".", "_")
    candidates = {
        f"{model_name}.exe",
        model_name,
        f"{stem}.exe",
        stem,
        f"{model_name}_init.xml",
        f"{model_name}_res.csv",
        f"{model_name}_info.json",
        f"{model_name}_makefile",
        f"{stem}_init.xml",
        f"{stem}_res.csv",
        f"{stem}_info.json",
    }
    for name in candidates:
        p = work_dir / name
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
    for pattern in (f"{model_name}*.c", f"{model_name}*.h", f"{model_name}*.o"):
        for p in work_dir.glob(pattern):
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass


def _extract_omc_error_lines(stdout: str, stderr: str) -> tuple[str, ...]:
    lines: list[str] = []
    for text in (stdout, stderr):
        for raw_line in text.splitlines():
            s = raw_line.strip()
            if not s:
                continue
            low = s.lower()
            if "error:" in low or "failed" in low or s.startswith("[") and "error" in low:
                lines.append(s)
    return tuple(lines[:30])


def compile_modelica_once(
    mo_path: Path | str,
    model_name: str,
    work_dir: Path | str,
    *,
    extra_mo_files: Sequence[Path | str] = (),
    omc_exe: Path | str | None = None,
    output_format: str = "csv",
    stop_time: float | None = None,
    tolerance: float | None = None,
    number_of_intervals: int | None = None,
    solver: str | None = None,
    clean_stale: bool = True,
    timeout_s: float = 180.0,
) -> OmcCompileResult:
    """Compile a Modelica model once via ``buildModel`` inside a validated pure-ASCII work dir."""
    if not isinstance(model_name, str) or not _MODEL_NAME_RE.fullmatch(model_name.strip()):
        raise ValueError(f"Modelica 类名必须为合法 ASCII 标识符：{model_name!r}")
    clean_model = model_name.strip()
    wdir = assert_ascii_work_dir(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    omc = find_omc_executable(omc_exe, must_exist=True)
    if clean_stale:
        _clean_stale_compile_artifacts(wdir, clean_model)

    staged_files: list[Path] = []
    for idx, extra in enumerate(extra_mo_files):
        staged_files.append(_stage_ascii_mo_file(Path(extra), wdir, f"extra_{idx}"))
    staged_files.append(_stage_ascii_mo_file(Path(mo_path), wdir, clean_model.replace(".", "_")))

    build_args = [clean_model, f'outputFormat="{_sanitize_ascii_token(output_format, "output_format")}"']
    if stop_time is not None:
        build_args.append(f"stopTime={_format_override_value('stopTime', float(stop_time))}")
    if number_of_intervals is not None:
        build_args.append(f"numberOfIntervals={int(number_of_intervals)}")
    if tolerance is not None:
        build_args.append(f"tolerance={_format_override_value('tolerance', float(tolerance))}")
    if solver is not None:
        build_args.append(f'method="{_sanitize_ascii_token(solver, "solver")}"')

    mos_lines: list[str] = [f'cd("{wdir.as_posix()}");']
    for staged in staged_files:
        mos_lines.append(f'loadFile("{staged.name}");')
    mos_lines.append("getErrorString();")
    mos_lines.append(f"build_res := buildModel({', '.join(build_args)});")
    mos_lines.append("getErrorString();")
    mos_lines.append('if build_res[1] == "" then exit(1); end if;')

    mos_path = wdir / f"build_{clean_model.replace('.', '_')}.mos"
    mos_path.write_text("\n".join(mos_lines) + "\n", encoding="ascii")

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [str(omc), mos_path.name],
            cwd=str(wdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - t0
        out_txt = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
        err_txt = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", errors="replace") if exc.stderr else "")
        return OmcCompileResult(
            status="timeout",
            model_name=clean_model,
            work_dir=wdir,
            mos_path=mos_path,
            omc_path=omc,
            returncode=None,
            elapsed_s=round(elapsed, 4),
            stdout=out_txt,
            stderr=err_txt,
            omc_error_lines=_extract_omc_error_lines(out_txt, err_txt),
            message=f"OMC 编译超时（>{timeout_s}s）：{clean_model}",
        )
    except OSError as exc:
        elapsed = time.monotonic() - t0
        return OmcCompileResult(
            status="error",
            model_name=clean_model,
            work_dir=wdir,
            mos_path=mos_path,
            omc_path=omc,
            returncode=None,
            elapsed_s=round(elapsed, 4),
            message=f"启动 OMC 失败（OSError）：{exc}",
        )

    elapsed = time.monotonic() - t0
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    err_lines = _extract_omc_error_lines(stdout, stderr)

    exe_candidates = [
        wdir / f"{clean_model}.exe",
        wdir / clean_model,
        wdir / f"{clean_model.replace('.', '_')}.exe",
        wdir / clean_model.replace(".", "_"),
    ]
    found_exe = next((p for p in exe_candidates if p.is_file() and p.stat().st_size > 0), None)

    if proc.returncode != 0 or found_exe is None:
        return OmcCompileResult(
            status="compile_failed",
            model_name=clean_model,
            work_dir=wdir,
            exe_path=found_exe,
            mos_path=mos_path,
            omc_path=omc,
            returncode=proc.returncode,
            elapsed_s=round(elapsed, 4),
            stdout=stdout,
            stderr=stderr,
            omc_error_lines=err_lines,
            message=(
                f"OMC 编译失败（rc={proc.returncode}，可执行文件={'已生成' if found_exe else '缺失'}）：{clean_model}"
            ),
        )

    return OmcCompileResult(
        status="ok",
        model_name=clean_model,
        work_dir=wdir,
        exe_path=found_exe.resolve(),
        mos_path=mos_path.resolve(),
        omc_path=omc,
        returncode=0,
        elapsed_s=round(elapsed, 4),
        stdout=stdout,
        stderr=stderr,
        omc_error_lines=err_lines,
        message=f"OMC 单次编译成功：{found_exe.name}",
    )


def _extract_bat_path_dirs(exe: Path) -> list[Path]:
    """Extract existing OpenModelica runtime directories declared in sibling ``<Model>.bat``."""
    bat_path = exe.with_suffix(".bat")
    if not bat_path.is_file():
        return []
    dirs: list[Path] = []
    try:
        text = bat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        m = re.match(r"^\s*set\s+path\s*=\s*(.+)$", line.strip(), flags=re.IGNORECASE)
        if not m:
            continue
        for token in m.group(1).split(";"):
            cleaned = token.strip().strip('"')
            if not cleaned or "%" in cleaned:
                continue
            cand = Path(cleaned)
            if cand.is_dir():
                dirs.append(cand.resolve())
    return dirs


def _build_omc_runtime_env(
    exe: Path,
    *,
    omc_exe: Path | str | None = None,
) -> dict[str, str]:
    """Ensure compiled OMC executables can locate OpenModelica runtime DLLs on Windows/POSIX."""
    env = dict(os.environ)
    extra_dirs: list[Path] = []
    extra_dirs.extend(_extract_bat_path_dirs(exe))
    try:
        omc_bin = find_omc_executable(omc_exe, must_exist=False).parent
        if omc_bin.is_dir():
            extra_dirs.append(omc_bin.resolve())
    except OmcRunnerError:
        pass
    if exe.parent.is_dir():
        extra_dirs.append(exe.parent.resolve())

    path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    cur_entries = [p for p in env.get(path_key, "").split(os.pathsep) if p]
    seen_norm = {os.path.normcase(os.path.normpath(p)) for p in cur_entries}
    prefix: list[str] = []
    for d in extra_dirs:
        d_str = str(d)
        norm = os.path.normcase(os.path.normpath(d_str))
        if norm not in seen_norm:
            seen_norm.add(norm)
            prefix.append(d_str)
    if prefix:
        env[path_key] = os.pathsep.join(prefix + cur_entries)
    return env


def run_override_batch(
    exe_path: Path | str,
    scenarios: Sequence[OmcScenarioSpec],
    work_dir: Path | str,
    *,
    clean_stale_csv: bool = True,
    use_override_file_threshold: int = 12,
    timeout_per_case_s: float = 120.0,
    stop_on_error: bool = False,
    omc_exe: Path | str | None = None,
) -> OmcBatchResult:
    """Run a batch of override scenarios against a single compiled Modelica executable.

    Invariants:
    - Validates *work_dir* is pure ASCII and not inside read-only ``week14``/``week15``.
    - Deletes stale target CSV before each run when *clean_stale_csv* is True.
    - Uses ``-overrideFile=<ascii_file>`` whenever ``len(spec.overrides) > use_override_file_threshold``.
    - Automatically injects OpenModelica runtime DLL directory into child ``PATH`` and passes
      ``-f=<exe_dir>/<stem>_init.xml`` when running in a separate isolated *work_dir*.
    - Decodes stdout/stderr with ``encoding="utf-8", errors="replace"``.
    - Requires BOTH ``returncode == 0`` AND a non-empty CSV file to report ``status="ok"``.
    - Encapsulates ``subprocess.TimeoutExpired`` and ``OSError`` per scenario.
    """
    wdir = assert_ascii_work_dir(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    exe = Path(exe_path).resolve()
    if not exe.is_file():
        raise OmcRunnerError(f"编译后的仿真可执行文件不存在：{exe}")
    if not str(exe).isascii():
        raise OmcPathError(f"仿真可执行文件路径必须为纯 ASCII：{exe}")

    run_env = _build_omc_runtime_env(exe, omc_exe=omc_exe)
    use_cross_dir_paths = exe.parent != wdir

    batch_t0 = time.monotonic()
    results: list[OmcScenarioResult] = []

    for spec in scenarios:
        sid = _sanitize_ascii_token(spec.scenario_id, "scenario_id")
        csv_name = _sanitize_ascii_token(
            spec.output_csv_name or f"{sid}_res.csv",
            "output_csv_name",
        )
        csv_path = wdir / csv_name
        override_file_path: Path | None = None
        used_override_file = False

        if clean_stale_csv and csv_path.exists():
            try:
                csv_path.unlink()
            except OSError as exc:
                results.append(
                    OmcScenarioResult(
                        scenario_id=sid,
                        status="error",
                        message=f"清理旧 CSV 失败（{csv_path}）：{exc}",
                    )
                )
                if stop_on_error:
                    break
                continue

        try:
            pairs = _validate_override_pairs(spec.overrides)
        except ValueError as exc:
            results.append(
                OmcScenarioResult(
                    scenario_id=sid,
                    status="error",
                    message=str(exc),
                )
            )
            if stop_on_error:
                break
            continue

        cmd = [str(exe)]
        if use_cross_dir_paths:
            if not any(str(flag).startswith("-inputPath=") for flag in spec.extra_flags):
                cmd.append(f"-inputPath={exe.parent.as_posix()}")
            if not any(str(flag).startswith("-outputPath=") for flag in spec.extra_flags):
                cmd.append(f"-outputPath={wdir.as_posix()}")
        if pairs:
            if len(pairs) > int(use_override_file_threshold):
                override_file_path = wdir / f"override_{sid}.txt"
                override_file_path.write_text("\n".join(pairs) + "\n", encoding="ascii")
                used_override_file = True
                ov_arg = override_file_path.as_posix() if use_cross_dir_paths else override_file_path.name
                cmd.append(f"-overrideFile={ov_arg}")
            else:
                cmd.append(f"-override={','.join(pairs)}")
        cmd.append(f"-r={csv_name}")
        for extra_flag in spec.extra_flags:
            if not str(extra_flag).isascii():
                raise OmcPathError(f"extra_flags 必须为纯 ASCII：{extra_flag!r}")
            cmd.append(str(extra_flag))

        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(wdir),
                env=run_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_per_case_s,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - t0
            out_txt = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
            err_txt = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", errors="replace") if exc.stderr else "")
            results.append(
                OmcScenarioResult(
                    scenario_id=sid,
                    status="timeout",
                    returncode=None,
                    csv_path=None,
                    override_file_path=override_file_path,
                    used_override_file=used_override_file,
                    elapsed_s=round(elapsed, 4),
                    stdout=out_txt,
                    stderr=err_txt,
                    message=f"工况 {sid} 仿真超时（>{timeout_per_case_s}s）。",
                )
            )
            if stop_on_error:
                break
            continue
        except OSError as exc:
            elapsed = time.monotonic() - t0
            results.append(
                OmcScenarioResult(
                    scenario_id=sid,
                    status="error",
                    returncode=None,
                    csv_path=None,
                    override_file_path=override_file_path,
                    used_override_file=used_override_file,
                    elapsed_s=round(elapsed, 4),
                    message=f"工况 {sid} 启动仿真可执行文件失败（OSError）：{exc}",
                )
            )
            if stop_on_error:
                break
            continue

        elapsed = time.monotonic() - t0
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        csv_exists = csv_path.is_file()
        csv_size = csv_path.stat().st_size if csv_exists else 0

        if proc.returncode != 0:
            results.append(
                OmcScenarioResult(
                    scenario_id=sid,
                    status="failed",
                    returncode=proc.returncode,
                    csv_path=csv_path if csv_exists else None,
                    csv_size_bytes=csv_size,
                    override_file_path=override_file_path,
                    used_override_file=used_override_file,
                    elapsed_s=round(elapsed, 4),
                    stdout=stdout,
                    stderr=stderr,
                    message=f"工况 {sid} 仿真返回非零退出码 rc={proc.returncode}。",
                )
            )
            if stop_on_error:
                break
            continue

        if not csv_exists or csv_size <= 0:
            results.append(
                OmcScenarioResult(
                    scenario_id=sid,
                    status="failed",
                    returncode=0,
                    csv_path=None,
                    csv_size_bytes=0,
                    override_file_path=override_file_path,
                    used_override_file=used_override_file,
                    elapsed_s=round(elapsed, 4),
                    stdout=stdout,
                    stderr=stderr,
                    message=f"工况 {sid} 返回码为 0 但未生成非空 CSV 输出：{csv_name}。",
                )
            )
            if stop_on_error:
                break
            continue

        results.append(
            OmcScenarioResult(
                scenario_id=sid,
                status="ok",
                returncode=0,
                csv_path=csv_path.resolve(),
                csv_size_bytes=csv_size,
                csv_sha256=_sha256_file(csv_path),
                override_file_path=override_file_path.resolve() if override_file_path else None,
                used_override_file=used_override_file,
                elapsed_s=round(elapsed, 4),
                stdout=stdout,
                stderr=stderr,
                message="ok",
            )
        )

    passed_count = sum(1 for r in results if r.status == "ok")
    failed_count = len(results) - passed_count
    if failed_count == 0:
        batch_status: Literal["ok", "partial_failed", "failed"] = "ok"
    elif passed_count > 0:
        batch_status = "partial_failed"
    else:
        batch_status = "failed"

    return OmcBatchResult(
        status=batch_status,
        exe_path=exe,
        work_dir=wdir,
        total_count=len(results),
        passed_count=passed_count,
        failed_count=failed_count,
        elapsed_s=round(time.monotonic() - batch_t0, 4),
        results=tuple(results),
    )


__all__ = [
    "DEFAULT_OMC_CANDIDATES",
    "OMC_WORK_ROOT",
    "OmcBatchResult",
    "OmcCompileResult",
    "OmcPathError",
    "OmcRunnerError",
    "OmcScenarioResult",
    "OmcScenarioSpec",
    "assert_ascii_work_dir",
    "compile_modelica_once",
    "find_omc_executable",
    "run_override_batch",
]
