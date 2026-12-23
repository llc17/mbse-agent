"""Strongly-typed 9-stage DomainPack protocol and return Dataclasses for V15 MBSE.

Design constraints:
- Pure standard-library types only; zero dependency on ``v14_*`` or any concrete domain pack.
- All 9 core engineering stages return dedicated Dataclasses so compliance tests verify
  substantive typed fields instead of opaque ``dict[str, Any]`` blobs.
- ``omc_runner`` and ``budget_facade`` are intentionally deferred to M2 (when a second
  domain pack exercises them).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


def _serialize_value(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    return value


class _ResultMixin:
    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))  # type: ignore[arg-type]


@dataclass(frozen=True)
class PackDescriptor(_ResultMixin):
    """Static metadata describing a registered V15 domain pack."""

    domain_id: str
    display_name: str
    pack_version: str
    description: str
    supported_commands: tuple[str, ...] = ()
    default_template: str | None = None
    status: str = "active"


@dataclass
class SpecReadResult(_ResultMixin):
    """Stage 1: Result of reading domain specification inputs."""

    status: str
    project_dir: Path
    record_dir: Path | None = None
    spec_path: Path | None = None
    total_fields: int = 0
    filled_fields: int = 0
    warnings: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class PreflightResult(_ResultMixin):
    """Stage 2: Offline preflight / static consistency gate result."""

    status: str
    issues: tuple[str, ...] = ()
    blocking_count: int = 0
    warning_count: int = 0
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class DesignPromptResult(_ResultMixin):
    """Stage 3: Result of preparing a domain design prompt / preview package."""

    status: str
    project_dir: Path
    preview_dir: Path | None = None
    request_sha256: str = ""
    model: str = ""
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class DerivationResult(_ResultMixin):
    """Stage 4: Result of deterministic parameter derivation from model/spec."""

    status: str
    derived_fields: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    summary: str = ""


@dataclass
class SysmlBuildResult(_ResultMixin):
    """Stage 5: Result of building and parsing the canonical ``model.sysml``."""

    status: str
    sysml_path: Path
    parse_mode: str
    ir_kind: str
    package_name: str = ""
    audit_path: Path | None = None
    rendered: bool = False
    errors: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class EidsResult(_ResultMixin):
    """Stage 6: Result of projecting/checking lightweight eIDS artifacts."""

    status: str
    eids_json_path: Path | None = None
    error_count: int = 0
    warn_count: int = 0
    summary: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelicaAssembleResult(_ResultMixin):
    """Stage 7: Result of assembling ``model.mo`` from confirmed SysML."""

    status: str
    modelica_path: Path | None = None
    manifest_path: Path | None = None
    backend: str = ""
    version_id: str = ""
    sysml_untouched: bool = True
    issues: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class JudgeResult(_ResultMixin):
    """Stage 8: Result of deterministic simulation trajectory/metric judgement."""

    status: str
    metrics_by_key: dict[str, Any] = field(default_factory=dict)
    task_conclusion: str = ""
    judge_json_path: Path | None = None
    credibility_status: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class DiagnoseResult(_ResultMixin):
    """Stage 9: Result of read-only quantitative physical diagnosis."""

    status: str
    root_cause_code: str = ""
    backend: str = ""
    read_only_verified: bool = True
    brief_text: str = ""
    evidence_path: Path | None = None
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class DomainPack(Protocol):
    """Contract implemented by every V15 domain cartridge."""

    @property
    def descriptor(self) -> PackDescriptor:
        ...

    @property
    def domain_id(self) -> str:
        ...

    @property
    def pack_version(self) -> str:
        ...

    def new_project(
        self,
        project_dir: Path,
        *,
        source: Path | None = None,
        need: str = "",
        **kwargs: Any,
    ) -> Path:
        ...

    def dispatch_cli(
        self,
        command: str,
        argv: list[str],
        *,
        project_dir: Path | None = None,
    ) -> int:
        ...

    def launch_chat(
        self,
        project_dir: Path | None = None,
        argv: list[str] | None = None,
    ) -> int:
        ...

    # 9 strongly-typed domain contract stages
    def read_spec(self, project_dir: Path, **kwargs: Any) -> SpecReadResult:
        ...

    def preflight(self, project_dir: Path, **kwargs: Any) -> PreflightResult:
        ...

    def build_design_prompt(self, project_dir: Path, **kwargs: Any) -> DesignPromptResult:
        ...

    def derive_parameters(self, project_dir: Path, **kwargs: Any) -> DerivationResult:
        ...

    def build_sysml(self, project_dir: Path, **kwargs: Any) -> SysmlBuildResult:
        ...

    def build_eids(self, project_dir: Path, **kwargs: Any) -> EidsResult:
        ...

    def assemble_modelica(self, project_dir: Path, **kwargs: Any) -> ModelicaAssembleResult:
        ...

    def judge(self, project_dir: Path, **kwargs: Any) -> JudgeResult:
        ...

    def diagnose(self, project_dir: Path, **kwargs: Any) -> DiagnoseResult:
        ...


__all__ = [
    "DerivationResult",
    "DesignPromptResult",
    "DiagnoseResult",
    "DomainPack",
    "EidsResult",
    "JudgeResult",
    "ModelicaAssembleResult",
    "PackDescriptor",
    "PreflightResult",
    "SpecReadResult",
    "SysmlBuildResult",
]
