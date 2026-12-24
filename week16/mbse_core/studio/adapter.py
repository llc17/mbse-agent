"""Domain-agnostic Studio adapter protocol and out-of-the-box ``GenericSysmlStudioAdapter``.

Design invariants:
- ZERO imports from ``v14_*`` or any concrete domain pack.
- Loads ``GenericSystemIR`` from canonical ``model.sysml``, computes Judge Overlay via
  ``mbse_core.eids.judge_eval``, renders multi-view BDD/IBD/Requirement/Grid + inline SVGs
  via ``mbse_core.sysml.generic_views`` & ``mbse_core.render``, and performs eIDS checks
  via ``mbse_core.eids``.
- Scalar edits delegate strictly to ``patch_generic_scalars(..., validate=True)``, preserving
  ``@Locked`` secondary confirmation, R1 provenance downgrade (``@Origin -> user/patched``),
  SLL re-parse invariance, and ``validate_generic_ir`` write gating.
- Offline export supports SVG, Draw.io, offline HTML, and 12-table/3-view SQLite, always
  guarding target directories with ``assert_writable_project_dir``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import inspect
import json
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from mbse_core.eids.checker import check_eids_view
from mbse_core.eids.exporter import export_eids_sqlite
from mbse_core.eids.judge_eval import (
    RequirementEvalOutcome,
    evaluate_requirements,
    load_judge_input,
)
from mbse_core.eids.model import EidsView
from mbse_core.eids.projector import EidsProjectionPolicy, project_generic_ir_to_eids
from mbse_core.render.drawio_export import export_drawio
from mbse_core.render.html_preview import render_html_preview
from mbse_core.render.layout_engine import (
    PositionedView,
    build_layout_report,
    layout_views,
)
from mbse_core.render.svg_render import render_view_svg, verify_svg_bounds
from mbse_core.render.view_types import ViewSubsetBundle, load_typography
from mbse_core.runtime.project_store import assert_writable_project_dir
from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.generic_ir import GenericScalarAttr, GenericSystemIR
from mbse_core.sysml.generic_patcher import (
    GenericPatchEdit,
    GenericPatchResult,
    patch_generic_scalars,
)
from mbse_core.sysml.generic_validator import validate_generic_ir
from mbse_core.sysml.generic_views import build_generic_views
from mbse_core.sysml.parser import ensure_parser_warmed, parse_sysml
from packs.protocol import (
    DomainPack,
    EidsPolicyAwarePack,
    PackCapabilities,
    SimulatablePack,
    StudioExtensionPack,
)

SUPPORTED_EXPORT_FORMATS: frozenset[str] = frozenset({"svg", "drawio", "html", "sqlite"})
ALLOWED_SIMULATION_PAYLOAD_KEYS: frozenset[str] = frozenset({
    "scenario",
    "scenarios",
    "timeout_s",
    "compile_timeout_s",
    "sim_timeout_s",
    "recompile",
    "version",
})
_SAFE_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lookup_field_meta(
    field_catalog: Mapping[str, Any] | None,
    field_key: str,
) -> tuple[str, str]:
    if not field_catalog or field_key not in field_catalog:
        return field_key, ""
    entry = field_catalog[field_key]
    if isinstance(entry, dict):
        return str(entry.get("display_name") or field_key), str(entry.get("unit") or "")
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return str(entry[0] or field_key), str(entry[1] or "")
    return str(getattr(entry, "display_name", "") or field_key), str(getattr(entry, "unit", "") or "")


def resolve_pack_eids_policy(pack: Any) -> EidsProjectionPolicy | None:
    """Resolve optional ``EidsProjectionPolicy`` from a pack via ``get_eids_policy()`` or ``eids_policy``."""
    if pack is None:
        return None
    candidate: Any = None
    if isinstance(pack, EidsPolicyAwarePack) or callable(getattr(pack, "get_eids_policy", None)):
        candidate = pack.get_eids_policy()
    if not isinstance(candidate, EidsProjectionPolicy):
        candidate = getattr(pack, "eids_policy", None)
    return candidate if isinstance(candidate, EidsProjectionPolicy) else None


def _filter_simulation_payload(
    fn: Callable[..., Any],
    payload: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Safely whitelist HTTP simulation payload keys before forwarding to ``pack.run_simulation``."""
    if not isinstance(payload, Mapping):
        return {}
    sig = inspect.signature(fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    explicit_kw_names = {
        name
        for name, p in params.items()
        if name != "project_dir"
        and not name.startswith("_")
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }

    safe: dict[str, Any] = {}
    for k, v in payload.items():
        if not isinstance(k, str) or k.startswith("_") or k == "project_dir":
            continue
        if k not in ALLOWED_SIMULATION_PAYLOAD_KEYS:
            continue
        if not has_var_kw and k not in explicit_kw_names:
            continue
        safe[k] = v
    return safe


def load_judge_input_from_project(project_dir: Path) -> tuple[Any, Path | None]:
    """Read optional ``judge.json`` from *project_dir* in read-only mode via shared ``load_judge_input``."""
    judge_path = project_dir / "judge.json"
    if not judge_path.is_file():
        return None, None
    try:
        return load_judge_input(judge_path), judge_path
    except (OSError, ValueError):
        return None, judge_path


def _read_judge_model_sha256(judge_path: Path | None) -> str:
    if judge_path is None or not judge_path.is_file():
        return ""
    try:
        raw = json.loads(judge_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, Mapping):
        return ""
    top = raw.get("model_sha256")
    if isinstance(top, str) and top.strip():
        return top.strip()
    details = raw.get("details")
    if isinstance(details, Mapping):
        nested = details.get("model_sha256")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return ""


def _build_judge_overlay(
    outcomes: dict[str, RequirementEvalOutcome],
    *,
    judge_available: bool,
    judge_path: Path | None,
    judge_stale: bool = False,
    judge_model_sha256: str = "",
) -> dict[str, Any]:
    counts = {"total": len(outcomes), "PASS": 0, "FAIL": 0, "NOT_RUN": 0, "UNVERIFIED": 0}
    req_map: dict[str, dict[str, Any]] = {}
    for rid, out in outcomes.items():
        st = out.status if out.status in counts else "NOT_RUN"
        counts[st] += 1
        req_map[rid] = out.to_dict()

    if counts["FAIL"] > 0:
        overall = "FAIL"
    elif counts["PASS"] > 0 and counts["NOT_RUN"] == 0:
        overall = "PASS"
    elif counts["PASS"] > 0:
        overall = "PARTIAL"
    elif counts["total"] > 0 and counts["UNVERIFIED"] == counts["total"]:
        overall = "UNVERIFIED"
    else:
        overall = "NOT_RUN"

    return {
        "available": judge_available,
        "source_file": judge_path.name if judge_path is not None else None,
        "overall_status": overall,
        "stale": bool(judge_stale),
        "model_sha256": judge_model_sha256 or None,
        "counts": counts,
        "requirements": req_map,
    }


def _serialize_scalar_entry(
    attr: GenericScalarAttr,
    *,
    group: str,
    field_catalog: Mapping[str, Any] | None,
    model_readonly_non_subset: bool,
) -> dict[str, Any]:
    zh_label, unit = _lookup_field_meta(field_catalog, attr.name)
    editable = bool(
        not model_readonly_non_subset
        and not attr.is_default
        and attr.value_span is not None
    )
    readonly_reason = ""
    if model_readonly_non_subset:
        readonly_reason = "模型处于只读非子集模式"
    elif attr.is_default:
        readonly_reason = "继承自 PartDef 默认值（未在单机内重定义），禁止跨定义改数"
    elif attr.value_span is None:
        readonly_reason = "缺少源码 value_span，无法原地改数"

    return {
        "path": attr.path,
        "sysml_id": f"attr:{attr.path}",
        "owner_id": attr.owner_id,
        "group": group,
        "name": attr.name,
        "zh_label": zh_label,
        "unit": unit,
        "type_name": attr.type_name or type(attr.value).__name__,
        "value": attr.value,
        "raw_expr": attr.raw_expr,
        "locked": bool(attr.locked),
        "lock_source": attr.lock_source or "",
        "origin_level": attr.origin_level or "",
        "origin_ref": attr.origin_ref or "",
        "is_default": bool(attr.is_default),
        "editable": editable,
        "readonly_reason": readonly_reason,
        "start_line": int(attr.attr_span.start_line) if attr.attr_span else 1,
        "end_line": int(attr.attr_span.end_line) if attr.attr_span else 1,
    }


def _collect_editable_scalars(
    ir: GenericSystemIR,
    *,
    field_catalog: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for attr in ir.mission_attrs.values():
        items.append(
            _serialize_scalar_entry(
                attr,
                group=attr.owner_id or "Mission",
                field_catalog=field_catalog,
                model_readonly_non_subset=ir.readonly_non_subset,
            )
        )
    for unit in ir.iter_all_units():
        grp = f"<{unit.short_name}> {unit.usage_name}" if unit.short_name else unit.usage_name
        for attr in unit.attrs.values():
            items.append(
                _serialize_scalar_entry(
                    attr,
                    group=grp,
                    field_catalog=field_catalog,
                    model_readonly_non_subset=ir.readonly_non_subset,
                )
            )
    return items


@dataclass
class StudioModelSnapshot:
    """Complete immutable snapshot of a loaded model ready for Studio API responses and export."""

    domain: str
    pack_version: str
    project_dir: Path
    sysml_path: Path
    source_bytes: bytes
    source_text: str
    source_sha256: str
    parse_mode: str
    package_name: str
    doc: str
    backend_hint: str
    mode: str
    readonly_non_subset: bool
    non_subset_reasons: list[str]
    ir: GenericSystemIR
    validation_ok: bool
    validation_errors: list[dict[str, Any]]
    validation_warnings: list[dict[str, Any]]
    bundle: ViewSubsetBundle
    positioned: dict[str, PositionedView]
    svg_by_view: dict[str, str]
    svg_bounds: dict[str, dict[str, Any]]
    layout_report: dict[str, Any]
    judge_overlay: dict[str, Any]
    eids_summary: dict[str, Any]
    eids_view: EidsView | None
    editable_scalars: list[dict[str, Any]]
    capabilities: dict[str, Any] = field(default_factory=dict)
    studio_actions: list[dict[str, Any]] = field(default_factory=list)
    studio_artifacts: list[dict[str, Any]] = field(default_factory=list)
    judge_stale: bool = False


@runtime_checkable
class StudioDomainAdapter(Protocol):
    """Domain-agnostic adapter contract consumed by ``GenericStudioSession`` & ``GenericStudioServer``."""

    @property
    def domain_id(self) -> str:
        ...

    @property
    def pack_version(self) -> str:
        ...

    @property
    def capabilities(self) -> PackCapabilities:
        ...

    def resolve_sysml_path(self, project_dir: Path) -> Path:
        ...

    def load_snapshot(
        self,
        project_dir: Path,
        *,
        layout_overrides: dict[str, Any] | None = None,
        include_eids: bool = True,
    ) -> StudioModelSnapshot:
        ...

    def patch_scalars(
        self,
        source: str,
        edits: list[GenericPatchEdit] | dict[str, Any],
        *,
        unlock_confirmed: bool = False,
    ) -> GenericPatchResult:
        ...

    def run_eids_check(
        self,
        project_dir: Path,
        *,
        source_text: str | None = None,
        source_sha256: str | None = None,
    ) -> tuple[EidsView, dict[str, Any]]:
        ...

    def run_simulation(
        self,
        project_dir: Path,
        *,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    def export_artifacts(
        self,
        project_dir: Path,
        snapshot: StudioModelSnapshot,
        out_dir: Path,
        *,
        formats: Sequence[str] = ("svg", "drawio", "html", "sqlite"),
        strict_eids: bool = False,
    ) -> dict[str, Any]:
        ...

    def execute_action(
        self,
        project_dir: Path,
        action_id: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    def read_artifact(
        self,
        project_dir: Path,
        artifact_id: str,
    ) -> tuple[bytes, str] | None:
        ...


class GenericSysmlStudioAdapter:
    """Out-of-the-box ``StudioDomainAdapter`` for any ``GenericSystemIR`` SysML v2 domain."""

    def __init__(
        self,
        *,
        domain_id: str = "generic",
        pack_version: str = "1.0.0",
        pack: DomainPack | None = None,
        capabilities: PackCapabilities | None = None,
        eids_policy: EidsProjectionPolicy | None = None,
        simulate_hook: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
        judge_loader: Callable[[Path], tuple[Any, Path | None]] | None = None,
        sysml_filename: str = "model.sysml",
    ) -> None:
        self._pack = pack
        self._domain_id = pack.domain_id if pack is not None else domain_id
        self._pack_version = pack.pack_version if pack is not None else pack_version
        self._sysml_filename = sysml_filename

        if capabilities is not None:
            self._capabilities = capabilities
        elif pack is not None:
            self._capabilities = pack.descriptor.capabilities
        else:
            self._capabilities = PackCapabilities(
                studio_backend="mbse_core",
                studio_views=("GeneralView", "InterconnectionView", "RequirementView", "GridView"),
                can_patch_scalars=True,
                can_edit_struct=False,
                can_simulate=simulate_hook is not None,
                has_grid=True,
                has_judge_overlay=True,
                has_eids=True,
            )

        if eids_policy is not None:
            self._eids_policy: EidsProjectionPolicy | None = eids_policy
        else:
            self._eids_policy = resolve_pack_eids_policy(pack)

        if simulate_hook is not None:
            self._simulate_hook = simulate_hook
        elif pack is not None and isinstance(pack, SimulatablePack):
            def _pack_sim(pdir: Path, payload: dict[str, Any]) -> dict[str, Any]:
                safe_kwargs = _filter_simulation_payload(pack.run_simulation, payload)
                res = pack.run_simulation(pdir, **safe_kwargs)
                return res.to_dict() if hasattr(res, "to_dict") else {"status": "ok", "result": res}

            self._simulate_hook = _pack_sim
        else:
            self._simulate_hook = None

        self._judge_loader = judge_loader or load_judge_input_from_project

    @property
    def domain_id(self) -> str:
        return self._domain_id

    @property
    def pack_version(self) -> str:
        return self._pack_version

    @property
    def capabilities(self) -> PackCapabilities:
        return self._capabilities

    def resolve_sysml_path(self, project_dir: Path) -> Path:
        pdir = Path(project_dir)
        candidate = pdir / self._sysml_filename
        if candidate.is_file():
            return candidate
        # Fallback: if project_dir itself has exactly one *.sysml file, pick it cleanly
        if pdir.is_dir():
            sysml_files = sorted(pdir.glob("*.sysml"))
            if len(sysml_files) == 1:
                return sysml_files[0]
        raise FileNotFoundError(f"项目目录缺少 {self._sysml_filename}：{pdir}")

    def _project_and_check_eids(
        self,
        ir: GenericSystemIR,
        *,
        source_sha256: str,
        judge_input: Any,
    ) -> tuple[EidsView, dict[str, Any]]:
        eids_view = project_generic_ir_to_eids(
            ir,
            domain=self._domain_id,
            judge_metrics=judge_input,
            source_sha256=source_sha256,
            policy=self._eids_policy,
        )
        domain_hooks = self._eids_policy.domain_hooks if self._eids_policy is not None else ()
        summary = check_eids_view(
            eids_view,
            domain_hooks=domain_hooks,
            attach=True,
            expected_source_sha256=source_sha256,
        )
        summary_dict: dict[str, Any] = {
            "status": summary.status,
            "error_count": summary.error_count,
            "warn_count": summary.warn_count,
            "findings": [asdict(f) for f in summary.findings],
            "counts": {
                "units": len(eids_view.units),
                "fields": len(eids_view.fields),
                "values": len(eids_view.values),
                "ports": len(eids_view.ports),
                "items": len(eids_view.items),
                "interfaces": len(eids_view.interfaces),
                "flows": len(eids_view.flows),
                "requirements": len(eids_view.requirements),
                "verification_cases": len(eids_view.verification_cases),
                "trace_links": len(eids_view.trace_links),
                "validations": len(eids_view.validations),
            },
            "source_sha256": source_sha256,
            "schema_version": eids_view.schema_version,
        }
        return eids_view, summary_dict

    def load_snapshot(
        self,
        project_dir: Path,
        *,
        layout_overrides: dict[str, Any] | None = None,
        include_eids: bool = True,
    ) -> StudioModelSnapshot:
        pdir = Path(project_dir)
        sysml_path = self.resolve_sysml_path(pdir)
        raw_bytes = sysml_path.read_bytes()
        source_sha256 = _sha256_bytes(raw_bytes)
        source_text = raw_bytes.decode("utf-8-sig")

        ensure_parser_warmed(announce=False)
        parsed = parse_sysml(source_text)
        ir = extract_generic_ir(parsed)
        validation = validate_generic_ir(ir)

        judge_input, judge_path = self._judge_loader(pdir)
        judge_model_sha = _read_judge_model_sha256(judge_path)
        judge_stale = bool(judge_input is not None and judge_model_sha and judge_model_sha != source_sha256)
        metric_aliases = (
            self._eids_policy.metric_aliases
            if self._eids_policy is not None and self._eids_policy.metric_aliases
            else None
        )
        judge_outcomes = evaluate_requirements(
            ir.requirements,
            judge_input,
            metric_aliases=metric_aliases,
        )
        judge_overlay = _build_judge_overlay(
            judge_outcomes,
            judge_available=judge_input is not None,
            judge_path=judge_path,
            judge_stale=judge_stale,
            judge_model_sha256=judge_model_sha,
        )

        typography = load_typography()
        field_catalog = self._eids_policy.field_catalog if self._eids_policy is not None else None
        bundle = build_generic_views(
            ir,
            typography=typography,
            include_requirements=True,
            include_grid=bool(self._capabilities.has_grid),
            judge_outcomes=judge_outcomes,
            field_catalog=field_catalog,
        )
        positioned = layout_views(bundle, overrides=layout_overrides)
        layout_report = build_layout_report(ir.package_name, positioned)

        svg_by_view: dict[str, str] = {}
        svg_bounds: dict[str, dict[str, Any]] = {}
        all_bounds_ok = True
        for idx, (view_name, pv) in enumerate(positioned.items(), start=1):
            svg_by_view[view_name] = render_view_svg(
                pv,
                inline_html=True,
                typography=typography,
                id_salt=f"v15_{idx}",
            )
            bcheck = verify_svg_bounds(pv, typography=typography)
            svg_bounds[view_name] = bcheck
            if not bcheck["all_in_bounds"]:
                all_bounds_ok = False
        layout_report["svg_bounds"] = svg_bounds
        layout_report["all_svg_in_bounds"] = all_bounds_ok

        eids_view: EidsView | None = None
        eids_summary: dict[str, Any] = {
            "status": "SKIPPED",
            "error_count": 0,
            "warn_count": 0,
            "findings": [],
            "counts": {},
            "source_sha256": source_sha256,
        }
        if include_eids and self._capabilities.has_eids:
            eids_view, eids_summary = self._project_and_check_eids(
                ir,
                source_sha256=source_sha256,
                judge_input=judge_input,
            )

        editable_scalars = _collect_editable_scalars(ir, field_catalog=field_catalog)

        # Build effective dynamic studio_views list matching rendered diagram tabs + GridView
        effective_views = list(positioned.keys())
        if bundle.grid_view is not None and self._capabilities.has_grid:
            effective_views.append("GridView")

        studio_actions: list[dict[str, Any]] = []
        studio_artifacts: list[dict[str, Any]] = []
        if self._pack is not None and isinstance(self._pack, StudioExtensionPack):
            raw_actions = self._pack.list_studio_actions(pdir) or []
            studio_actions = [dict(a) for a in raw_actions if isinstance(a, Mapping)]
            raw_artifacts = self._pack.list_studio_artifacts(pdir) or []
            for item in raw_artifacts:
                if not isinstance(item, Mapping):
                    continue
                aid = str(item.get("id") or "").strip()
                if aid and _SAFE_ARTIFACT_ID_RE.fullmatch(aid):
                    studio_artifacts.append(dict(item))

        effective_caps: dict[str, Any] = {
            "studio_backend": self._capabilities.studio_backend,
            "studio_views": effective_views,
            "can_patch_scalars": bool(self._capabilities.can_patch_scalars and not ir.readonly_non_subset),
            "can_edit_struct": bool(self._capabilities.can_edit_struct and not ir.readonly_non_subset),
            "can_simulate": bool(self._simulate_hook is not None and self._capabilities.can_simulate),
            "has_grid": bool(bundle.grid_view is not None and self._capabilities.has_grid),
            "has_judge_overlay": bool(self._capabilities.has_judge_overlay),
            "has_eids": bool(self._capabilities.has_eids),
            "has_actions": bool(studio_actions),
            "has_artifacts": bool(studio_artifacts),
            "can_export": True,
        }

        return StudioModelSnapshot(
            domain=self._domain_id,
            pack_version=self._pack_version,
            project_dir=pdir,
            sysml_path=sysml_path,
            source_bytes=raw_bytes,
            source_text=source_text,
            source_sha256=source_sha256,
            parse_mode=parsed.mode,
            package_name=ir.package_name,
            doc=ir.doc,
            backend_hint=ir.backend_hint,
            mode=ir.mode,
            readonly_non_subset=ir.readonly_non_subset,
            non_subset_reasons=list(ir.non_subset_reasons),
            ir=ir,
            validation_ok=validation.ok,
            validation_errors=[asdict(e) for e in validation.errors],
            validation_warnings=[asdict(w) for w in validation.warnings],
            bundle=bundle,
            positioned=positioned,
            svg_by_view=svg_by_view,
            svg_bounds=svg_bounds,
            layout_report=layout_report,
            judge_overlay=judge_overlay,
            eids_summary=eids_summary,
            eids_view=eids_view,
            editable_scalars=editable_scalars,
            capabilities=effective_caps,
            studio_actions=studio_actions,
            studio_artifacts=studio_artifacts,
            judge_stale=judge_stale,
        )

    def patch_scalars(
        self,
        source: str,
        edits: list[GenericPatchEdit] | dict[str, Any],
        *,
        unlock_confirmed: bool = False,
    ) -> GenericPatchResult:
        """Apply controlled scalar edits preserving R1 provenance downgrade and ``validate_generic_ir`` gate."""
        ensure_parser_warmed(announce=False)
        return patch_generic_scalars(
            source,
            edits,
            unlock_confirmed=unlock_confirmed,
            validate=True,
        )

    def run_eids_check(
        self,
        project_dir: Path,
        *,
        source_text: str | None = None,
        source_sha256: str | None = None,
    ) -> tuple[EidsView, dict[str, Any]]:
        pdir = Path(project_dir)
        if source_text is None:
            sysml_path = self.resolve_sysml_path(pdir)
            raw_bytes = sysml_path.read_bytes()
            sha = source_sha256 or _sha256_bytes(raw_bytes)
            src = raw_bytes.decode("utf-8-sig")
        else:
            src = source_text
            sha = source_sha256 or _sha256_bytes(src.encode("utf-8"))

        ensure_parser_warmed(announce=False)
        parsed = parse_sysml(src)
        ir = extract_generic_ir(parsed)
        judge_input, _ = self._judge_loader(pdir)
        return self._project_and_check_eids(ir, source_sha256=sha, judge_input=judge_input)

    def run_simulation(
        self,
        project_dir: Path,
        *,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._simulate_hook is None:
            return {
                "status": "unsupported",
                "message": f"领域 {self._domain_id} 未注册仿真执行钩子（can_simulate=false）。",
            }
        return dict(self._simulate_hook(Path(project_dir), dict(payload or {})))

    def execute_action(
        self,
        project_dir: Path,
        action_id: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._pack is None or not isinstance(self._pack, StudioExtensionPack):
            return {
                "status": "unsupported",
                "message": f"领域 {self._domain_id} 未注册 Studio 声明式受控操作（StudioExtensionPack）。",
            }
        clean_id = str(action_id or "").strip()
        if not clean_id:
            raise ValueError("action_id 不能为空。")
        allowed_ids = {
            str(item.get("id") or "").strip()
            for item in (self._pack.list_studio_actions(Path(project_dir)) or [])
            if isinstance(item, Mapping)
        }
        if clean_id not in allowed_ids:
            raise ValueError(f"未注册的受控操作 ID：{clean_id!r}（白名单：{sorted(allowed_ids)}）。")
        return dict(self._pack.run_studio_action(Path(project_dir), clean_id, dict(params or {})))

    def read_artifact(
        self,
        project_dir: Path,
        artifact_id: str,
    ) -> tuple[bytes, str] | None:
        clean_id = str(artifact_id or "").strip()
        if not clean_id or not _SAFE_ARTIFACT_ID_RE.fullmatch(clean_id):
            raise ValueError(f"非法的只读产物 ID：{artifact_id!r}")
        if self._pack is None or not isinstance(self._pack, StudioExtensionPack):
            return None
        allowed_ids = {
            str(item.get("id") or "").strip()
            for item in (self._pack.list_studio_artifacts(Path(project_dir)) or [])
            if isinstance(item, Mapping)
        }
        if clean_id not in allowed_ids:
            return None
        return self._pack.read_studio_artifact(Path(project_dir), clean_id)

    def export_artifacts(
        self,
        project_dir: Path,
        snapshot: StudioModelSnapshot,
        out_dir: Path,
        *,
        formats: Sequence[str] = ("svg", "drawio", "html", "sqlite"),
        strict_eids: bool = False,
    ) -> dict[str, Any]:
        safe_out = assert_writable_project_dir(out_dir)
        req_formats = [str(f).strip().lower() for f in formats if str(f).strip()]
        invalid = [f for f in req_formats if f not in SUPPORTED_EXPORT_FORMATS]
        if invalid:
            raise ValueError(f"不支持的导出格式：{invalid}（支持：{sorted(SUPPORTED_EXPORT_FORMATS)}）")
        if not req_formats:
            req_formats = ["svg", "drawio", "html", "sqlite"]

        safe_out.mkdir(parents=True, exist_ok=True)
        typography = load_typography()
        exported_files: dict[str, Any] = {}
        sqlite_report_dict: dict[str, Any] | None = None

        if "svg" in req_formats:
            views_dir = safe_out / "views"
            views_dir.mkdir(parents=True, exist_ok=True)
            svg_paths: dict[str, str] = {}
            for view_name, pv in snapshot.positioned.items():
                svg_str = render_view_svg(pv, inline_html=False, typography=typography)
                svg_file = views_dir / f"{view_name}.svg"
                svg_file.write_text(svg_str, encoding="utf-8")
                svg_paths[view_name] = str(svg_file.resolve())
            report_path = safe_out / "layout_report.json"
            report_path.write_text(
                json.dumps(snapshot.layout_report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            exported_files["svg"] = svg_paths
            exported_files["layout_report"] = str(report_path.resolve())

        if "drawio" in req_formats:
            drawio_path = safe_out / "diagram.drawio"
            drawio_path.write_text(export_drawio(snapshot.positioned), encoding="utf-8")
            exported_files["drawio"] = str(drawio_path.resolve())

        if "html" in req_formats:
            html_path = safe_out / "preview.html"
            html_path.write_text(
                render_html_preview(
                    snapshot.bundle,
                    snapshot.positioned,
                    snapshot.source_text,
                    layout_report=snapshot.layout_report,
                ),
                encoding="utf-8",
            )
            exported_files["html"] = str(html_path.resolve())

        eids_status = snapshot.eids_summary.get("status", "SKIPPED")
        eids_error_count = int(snapshot.eids_summary.get("error_count", 0))
        if "sqlite" in req_formats:
            eids_view = snapshot.eids_view
            eids_summary = snapshot.eids_summary
            if eids_view is None:
                eids_view, eids_summary = self.run_eids_check(
                    project_dir,
                    source_text=snapshot.source_text,
                    source_sha256=snapshot.source_sha256,
                )
                eids_status = eids_summary.get("status", "PASS")
                eids_error_count = int(eids_summary.get("error_count", 0))
            if strict_eids and eids_error_count > 0:
                return {
                    "status": "eids_blocked",
                    "out_dir": str(safe_out),
                    "formats": req_formats,
                    "files": exported_files,
                    "eids_status": eids_status,
                    "eids_error_count": eids_error_count,
                    "message": f"strict_eids 已启用且存在 {eids_error_count} 项 eIDS ERROR，已阻断 SQLite 导出。",
                }
            db_path = safe_out / "eids_export.sqlite"
            db_report = export_eids_sqlite(eids_view, db_path)
            sqlite_report_dict = db_report.to_dict()
            exported_files["sqlite"] = str(db_report.db_path.resolve())

        return {
            "status": "ok",
            "out_dir": str(safe_out),
            "formats": req_formats,
            "files": exported_files,
            "eids_status": eids_status,
            "eids_error_count": eids_error_count,
            "sqlite_report": sqlite_report_dict,
            "layout_passed": bool(
                snapshot.layout_report.get("all_views_passed", False)
                and snapshot.layout_report.get("all_svg_in_bounds", False)
            ),
        }


__all__ = [
    "ALLOWED_SIMULATION_PAYLOAD_KEYS",
    "GenericSysmlStudioAdapter",
    "SUPPORTED_EXPORT_FORMATS",
    "StudioDomainAdapter",
    "StudioModelSnapshot",
    "load_judge_input_from_project",
    "resolve_pack_eids_policy",
]
