"""Strongly-typed 9-stage DomainPack protocol, incremental capability sub-protocols, and Dataclasses.

Design constraints:
- Pure standard-library types only; ZERO dependency on ``v14_*`` or any concrete domain pack.
- ``DomainPack`` retains its original 9 stages + 3 entrypoints signature 100% unchanged so
  minimal packs and existing test doubles pass ``isinstance(..., DomainPack)`` without breakage.
- Extended capabilities are modeled as optional ``@runtime_checkable`` sub-protocols
  (``ConfirmablePack``, ``RenderablePack``, ``SimulatablePack``) plus declarative
  ``CommandSpec`` and ``PackCapabilities`` metadata mounted on ``PackDescriptor``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

# Standardized Literal status type aliases
StageStatus = Literal["ok", "conflict", "error", "geometry_failed"]
PreflightStatus = Literal["PASS", "WARN", "BLOCKED", "ERROR"]
EidsStatus = Literal["PASS", "WARN", "FAIL", "ERROR"]
AssembleStatus = Literal["PASS", "FAIL", "CONFIRMATION_REQUIRED", "BUDGET_BLOCKED"]
JudgeStatus = Literal["PASS", "FAIL", "WARN", "NOT_RUN", "UNVERIFIED", "ERROR"]
ConfirmStatus = Literal["CONFIRMED", "FAIL", "BLOCKED"]
RenderStatus = Literal["ok", "geometry_failed", "error"]
SimulationStatus = Literal["PASS", "FAIL", "COMPILE_FAILED", "TIMEOUT", "ERROR", "NOT_RUN"]
StudioBackendKind = Literal["mbse_core", "v14_legacy"]

VALID_STAGE_STATUSES: frozenset[str] = frozenset({"ok", "conflict", "error", "geometry_failed"})
VALID_PREFLIGHT_STATUSES: frozenset[str] = frozenset({"PASS", "WARN", "BLOCKED", "ERROR"})
VALID_EIDS_STATUSES: frozenset[str] = frozenset({"PASS", "WARN", "FAIL", "ERROR"})
VALID_ASSEMBLE_STATUSES: frozenset[str] = frozenset({"PASS", "FAIL", "CONFIRMATION_REQUIRED", "BUDGET_BLOCKED"})
VALID_JUDGE_STATUSES: frozenset[str] = frozenset({"PASS", "FAIL", "WARN", "NOT_RUN", "UNVERIFIED", "ERROR"})
VALID_CONFIRM_STATUSES: frozenset[str] = frozenset({"CONFIRMED", "FAIL", "BLOCKED"})
VALID_RENDER_STATUSES: frozenset[str] = frozenset({"ok", "geometry_failed", "error"})
VALID_SIMULATION_STATUSES: frozenset[str] = frozenset({"PASS", "FAIL", "COMPILE_FAILED", "TIMEOUT", "ERROR", "NOT_RUN"})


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
class CommandSpec(_ResultMixin):
    """Declarative CLI routing & read/write metadata for a domain pack command."""

    name: str
    readonly: bool = False
    value_flags: tuple[str, ...] = ()
    write_trigger_flags: tuple[str, ...] = ()
    readonly_trigger_flags: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class PackCapabilities(_ResultMixin):
    """Declarative capability flags for Studio frontend/backend & workflow orchestration."""

    studio_backend: StudioBackendKind = "mbse_core"
    studio_views: tuple[str, ...] = ("GeneralView", "InterconnectionView")
    can_patch_scalars: bool = True
    can_edit_struct: bool = False
    can_simulate: bool = False
    has_grid: bool = True
    has_judge_overlay: bool = True
    has_eids: bool = True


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
    command_specs: tuple[CommandSpec, ...] = ()
    capabilities: PackCapabilities = field(default_factory=PackCapabilities)

    def command_spec_map(self) -> dict[str, CommandSpec]:
        return {spec.name: spec for spec in self.command_specs if spec.name}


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


@dataclass
class ConfirmResult(_ResultMixin):
    """Incremental capability result: freezing/confirming canonical ``model.sysml``."""

    status: str
    project_dir: Path
    receipt_path: Path | None = None
    sysml_sha256: str = ""
    actor: str = ""
    issues: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class RenderViewsResult(_ResultMixin):
    """Incremental capability result: rendering offline SVG / Draw.io / HTML views."""

    status: str
    out_dir: Path
    views: tuple[str, ...] = ()
    all_views_passed: bool = True
    svg_paths: dict[str, Path] = field(default_factory=dict)
    drawio_path: Path | None = None
    preview_html_path: Path | None = None
    layout_report_path: Path | None = None
    errors: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class SimulationResult(_ResultMixin):
    """Incremental capability result: executing OMC compilation & simulation scenarios."""

    status: str
    project_dir: Path
    work_dir: Path | None = None
    csv_paths: dict[str, Path] = field(default_factory=dict)
    scenario_count: int = 0
    passed_count: int = 0
    elapsed_s: float = 0.0
    issues: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class DomainPack(Protocol):
    """Core contract implemented by every V15 domain cartridge (original 9 stages + 3 entrypoints)."""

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


@runtime_checkable
class ConfirmablePack(Protocol):
    """Optional capability sub-protocol for packs supporting explicit design confirmation."""

    def confirm_design(
        self,
        project_dir: Path,
        *,
        actor: str = "user",
        note: str = "",
        **kwargs: Any,
    ) -> ConfirmResult:
        ...


@runtime_checkable
class RenderablePack(Protocol):
    """Optional capability sub-protocol for packs supporting offline multi-view rendering."""

    def render_views(
        self,
        project_dir: Path,
        *,
        out_dir: Path | None = None,
        **kwargs: Any,
    ) -> RenderViewsResult:
        ...


@runtime_checkable
class SimulatablePack(Protocol):
    """Optional capability sub-protocol for packs supporting programmatic simulation execution."""

    def run_simulation(
        self,
        project_dir: Path,
        **kwargs: Any,
    ) -> SimulationResult:
        ...


@runtime_checkable
class EidsPolicyAwarePack(Protocol):
    """Optional capability sub-protocol for packs exposing an ``EidsProjectionPolicy``."""

    def get_eids_policy(self) -> Any:
        ...


@runtime_checkable
class StudioExtensionPack(Protocol):
    """Optional capability sub-protocol for declarative Studio actions & whitelisted read-only artifacts."""

    def list_studio_actions(self, project_dir: Path) -> list[dict[str, Any]]:
        ...

    def run_studio_action(
        self,
        project_dir: Path,
        action_id: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    def list_studio_artifacts(self, project_dir: Path) -> list[dict[str, Any]]:
        ...

    def read_studio_artifact(
        self,
        project_dir: Path,
        artifact_id: str,
    ) -> tuple[bytes, str] | None:
        ...


__all__ = [
    "AssembleStatus",
    "CommandSpec",
    "ConfirmResult",
    "ConfirmStatus",
    "ConfirmablePack",
    "DerivationResult",
    "DesignPromptResult",
    "DiagnoseResult",
    "DomainPack",
    "EidsPolicyAwarePack",
    "EidsResult",
    "EidsStatus",
    "JudgeResult",
    "JudgeStatus",
    "ModelicaAssembleResult",
    "PackCapabilities",
    "PackDescriptor",
    "PreflightResult",
    "PreflightStatus",
    "RenderStatus",
    "RenderViewsResult",
    "RenderablePack",
    "SimulatablePack",
    "SimulationResult",
    "SimulationStatus",
    "SpecReadResult",
    "StageStatus",
    "StudioBackendKind",
    "StudioExtensionPack",
    "SysmlBuildResult",
    "VALID_ASSEMBLE_STATUSES",
    "VALID_CONFIRM_STATUSES",
    "VALID_EIDS_STATUSES",
    "VALID_JUDGE_STATUSES",
    "VALID_PREFLIGHT_STATUSES",
    "VALID_RENDER_STATUSES",
    "VALID_SIMULATION_STATUSES",
    "VALID_STAGE_STATUSES",
]
