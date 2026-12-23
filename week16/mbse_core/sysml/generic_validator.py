"""Centralized SysML v2 structural & interface semantic validator for ``GenericSystemIR``.

Single responsibility (never duplicates eIDS origin/hash checks):
- ``SYSML-01``: Non-writable subset & reserved-word / identifier syntax checks (including ``ref``, ``frame``).
- ``SYSML-02``: Dangling unit / port / port-feature references across ``interface`` and ``flow`` edges.
- ``SYSML-03``: Port direction compatibility (handles both independent directional ports and ``~`` conjugation;
                blocks ``out -> out``, ``in -> in``, and reversed ``in -> out`` flows).
- ``SYSML-04``: Flow payload item type & 3-segment port feature type consistency.
- ``SYSML-05``: Requirement ``satisfy`` / ``verify`` target integrity.

Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .generic_ir import GenericSystemIR, InterfaceEndDefIR, PortUsageIR
from .parser import SourceSpan
from .reserved import check_sysml_identifier, check_sysml_short_name


@dataclass(frozen=True)
class ValidationIssue:
    code: str  # "SYSML-01" .. "SYSML-05"
    severity: str  # "ERROR" | "WARN"
    message: str
    target: str = ""
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationReport:
    ok: bool
    errors: list[ValidationIssue] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "errors": [e.to_dict() for e in self.errors],
            "warnings": [w.to_dict() for w in self.warnings],
        }


def _line_of(span: SourceSpan | None) -> int | None:
    return span.start_line if span is not None else None


def _port_matches_interface_end(
    port: PortUsageIR,
    end: InterfaceEndDefIR,
    ir: GenericSystemIR,
) -> bool:
    """Return True if *port* is type/direction/item compatible with interface *end*."""
    if port.port_def_name == end.port_def_name and port.conjugated == end.conjugated:
        return True
    # Allow cross-conjugation equivalence when effective direction & item types match identically
    # (e.g., PowerInPort { in item pwr : DCBusPower } matches ~PowerOutPort).
    end_def = ir.port_defs.get(end.port_def_name)
    if end_def is None:
        return False
    end_dir = end_def.primary_direction(conjugated=end.conjugated)
    end_items = {f.item_type for f in end_def.features if f.item_type}
    port_items = {f.item_type for f in port.effective_features if f.item_type}
    if end_dir and port.effective_direction and end_dir != port.effective_direction:
        return False
    if end_items and port_items:
        return end_items == port_items
    return not end_items and not port_items and (port.port_def_name == end.port_def_name)


def validate_generic_ir(ir: GenericSystemIR) -> ValidationReport:
    """Run centralized SysML structural and multi-port interface/flow semantic checks."""
    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []

    # --- SYSML-01: Non-subset & reserved-word / identifier checks ---
    if ir.readonly_non_subset:
        for reason in ir.non_subset_reasons:
            errors.append(
                ValidationIssue(
                    code="SYSML-01",
                    severity="ERROR",
                    message=f"模型包含非可写子集语法：{reason}",
                    target=ir.package_name,
                )
            )

    for role, ident, sp in ir.raw_identifiers:
        for msg in check_sysml_identifier(ident, role=role):
            errors.append(
                ValidationIssue(
                    code="SYSML-01",
                    severity="ERROR",
                    message=msg,
                    target=ident,
                    line=_line_of(sp),
                )
            )
    for role, sname, sp in ir.raw_short_names:
        for msg in check_sysml_short_name(sname, role=role):
            errors.append(
                ValidationIssue(
                    code="SYSML-01",
                    severity="ERROR",
                    message=msg,
                    target=sname,
                    line=_line_of(sp),
                )
            )

    # Duplicate checks (preventing downstream IR/SQLite primary key collisions)
    seen_unit_names: set[tuple[str, str]] = set()
    seen_unit_shorts: set[tuple[str, str]] = set()
    for u in ir.iter_all_units():
        scope = u.parent_unit or ""
        if (scope, u.usage_name) in seen_unit_names:
            errors.append(
                ValidationIssue(
                    code="SYSML-01",
                    severity="ERROR",
                    message=f"存在重复的单机实例名：{u.usage_name!r}",
                    target=u.usage_name,
                    line=_line_of(u.span),
                )
            )
        seen_unit_names.add((scope, u.usage_name))
        if u.short_name:
            if (scope, u.short_name) in seen_unit_shorts:
                errors.append(
                    ValidationIssue(
                        code="SYSML-01",
                        severity="ERROR",
                        message=f"存在重复的单机短名：<{u.short_name}>",
                        target=u.short_name,
                        line=_line_of(u.span),
                    )
                )
            seen_unit_shorts.add((scope, u.short_name))

    seen_req_ids: set[str] = set()
    seen_req_defs: set[str] = set()
    for r in ir.requirements:
        rid = r.short_name or r.def_name
        if rid in seen_req_ids:
            errors.append(
                ValidationIssue(
                    code="SYSML-01",
                    severity="ERROR",
                    message=f"存在重复的需求编号 req_id：{rid!r}",
                    target=rid,
                    line=_line_of(r.span),
                )
            )
        seen_req_ids.add(rid)
        if r.def_name in seen_req_defs:
            errors.append(
                ValidationIssue(
                    code="SYSML-01",
                    severity="ERROR",
                    message=f"存在重复的需求定义名：{r.def_name!r}",
                    target=r.def_name,
                    line=_line_of(r.span),
                )
            )
        seen_req_defs.add(r.def_name)

    seen_ver_ids: set[str] = set()
    for v in ir.verifications:
        if v.def_name in seen_ver_ids:
            errors.append(
                ValidationIssue(
                    code="SYSML-01",
                    severity="ERROR",
                    message=f"存在重复的验证用例编号 case_id：{v.def_name!r}",
                    target=v.def_name,
                    line=_line_of(v.span),
                )
            )
        seen_ver_ids.add(v.def_name)

    # Undefined type checks for PartDef / PortDef / InterfaceDef references
    reported_undef_ports: set[tuple[str, str, str]] = set()
    for pd in ir.part_defs.values():
        for p in pd.ports:
            if p.port_def_name and p.port_def_name not in ir.port_defs:
                key = (pd.name, p.name, p.port_def_name)
                if key not in reported_undef_ports:
                    reported_undef_ports.add(key)
                    errors.append(
                        ValidationIssue(
                            code="SYSML-02",
                            severity="ERROR",
                            message=f"部件定义 {pd.name} 的端口 {p.name!r} 引用了未定义的端口类型 {p.port_def_name!r}",
                            target=f"{pd.name}.{p.name}",
                            line=_line_of(p.span),
                        )
                    )

    for idef in ir.interface_defs.values():
        for end in idef.ends:
            if end.port_def_name and end.port_def_name not in ir.port_defs:
                errors.append(
                    ValidationIssue(
                        code="SYSML-02",
                        severity="ERROR",
                        message=f"接口定义 {idef.name} 的端点 {end.name!r} 引用了未定义的端口类型 {end.port_def_name!r}",
                        target=f"{idef.name}.{end.name}",
                        line=_line_of(end.span),
                    )
                )

    for u in ir.iter_all_units():
        if u.def_name and u.def_name not in ir.part_defs:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"单机 {u.usage_name!r} 引用了未定义的部件类型 {u.def_name!r}",
                    target=u.usage_name,
                    line=_line_of(u.span),
                )
            )
        for p in u.ports:
            if p.port_def_name and p.port_def_name not in ir.port_defs:
                # Avoid repeating identical error already reported on the unit's PartDef
                if (u.def_name, p.name, p.port_def_name) not in reported_undef_ports:
                    key = (u.usage_name, p.name, p.port_def_name)
                    if key not in reported_undef_ports:
                        reported_undef_ports.add(key)
                        errors.append(
                            ValidationIssue(
                                code="SYSML-02",
                                severity="ERROR",
                                message=f"单机 {u.usage_name} 的端口 {p.name!r} 引用了未定义的端口类型 {p.port_def_name!r}",
                                target=f"{u.usage_name}.{p.name}",
                                line=_line_of(p.span),
                            )
                        )

    for owner, pname, psp in ir.raw_duplicate_ports:
        errors.append(
            ValidationIssue(
                code="SYSML-01",
                severity="ERROR",
                message=f"部件/定义 {owner!r} 内存在重复端口声明：{pname!r}",
                target=f"{owner}.{pname}",
                line=_line_of(psp),
            )
        )

    seen_iface_shorts: set[str] = set()
    seen_iface_names: set[str] = set()
    for iface in ir.interfaces:
        if iface.short_name:
            if iface.short_name in seen_iface_shorts:
                errors.append(
                    ValidationIssue(
                        code="SYSML-01",
                        severity="ERROR",
                        message=f"存在重复的接口短名：<{iface.short_name}>",
                        target=iface.short_name,
                        line=_line_of(iface.span),
                    )
                )
            seen_iface_shorts.add(iface.short_name)
        if iface.usage_name and iface.usage_name != iface.short_name:
            if iface.usage_name in seen_iface_names:
                errors.append(
                    ValidationIssue(
                        code="SYSML-01",
                        severity="ERROR",
                        message=f"存在重复的接口名称：{iface.usage_name!r}",
                        target=iface.usage_name,
                        line=_line_of(iface.span),
                    )
                )
            seen_iface_names.add(iface.usage_name)

    seen_flow_shorts: set[str] = set()
    for fl in ir.flows:
        if fl.short_name:
            if fl.short_name in seen_flow_shorts:
                errors.append(
                    ValidationIssue(
                        code="SYSML-01",
                        severity="ERROR",
                        message=f"存在重复的流短名：<{fl.short_name}>",
                        target=fl.short_name,
                        line=_line_of(fl.span),
                    )
                )
            seen_flow_shorts.add(fl.short_name)

    unit_map = ir.unit_map()

    # --- SYSML-02 & SYSML-03: Interface endpoints & direction pairing ---
    for iface in ir.interfaces:
        edge_label = iface.short_name or iface.usage_name or f"{iface.source_unit}.{iface.source_port}->{iface.target_unit}.{iface.target_port}"
        line = _line_of(iface.span)
        if iface.source_unit and iface.source_unit == iface.target_unit:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=(
                        f"接口 {edge_label} 存在单机自环连接："
                        f"{iface.source_unit}.{iface.source_port} -> {iface.target_unit}.{iface.target_port}"
                    ),
                    target=edge_label,
                    line=line,
                )
            )

        if iface.interface_def_name and iface.interface_def_name not in ir.interface_defs:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"接口 {edge_label} 引用了未定义的接口/连接类型 {iface.interface_def_name!r}",
                    target=edge_label,
                    line=line,
                )
            )

        src_u = unit_map.get(iface.source_unit)
        tgt_u = unit_map.get(iface.target_unit)
        if src_u is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"接口 {edge_label} 源端引用了不存在的单机：{iface.source_unit!r}",
                    target=edge_label,
                    line=line,
                )
            )
        if tgt_u is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"接口 {edge_label} 目标端引用了不存在的单机：{iface.target_unit!r}",
                    target=edge_label,
                    line=line,
                )
            )
        if src_u is None or tgt_u is None:
            continue

        src_p = src_u.port_by_name(iface.source_port)
        tgt_p = tgt_u.port_by_name(iface.target_port)
        if src_p is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"接口 {edge_label} 源端单机 {src_u.usage_name} 不存在端口 {iface.source_port!r}",
                    target=edge_label,
                    line=line,
                )
            )
        if tgt_p is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"接口 {edge_label} 目标端单机 {tgt_u.usage_name} 不存在端口 {iface.target_port!r}",
                    target=edge_label,
                    line=line,
                )
            )
        if src_p is None or tgt_p is None:
            continue

        # Direction compatibility (respecting ~ conjugation via effective_direction)
        sd = src_p.effective_direction
        td = tgt_p.effective_direction
        if sd == "out" and td == "out":
            errors.append(
                ValidationIssue(
                    code="SYSML-03",
                    severity="ERROR",
                    message=(
                        f"接口 {edge_label} 端口方向冲突（out -> out 对顶）："
                        f"{src_u.usage_name}.{src_p.name} ({'~' if src_p.conjugated else ''}{src_p.port_def_name} -> out) "
                        f"连接 {tgt_u.usage_name}.{tgt_p.name} ({'~' if tgt_p.conjugated else ''}{tgt_p.port_def_name} -> out)"
                    ),
                    target=edge_label,
                    line=line,
                )
            )
        elif sd == "in" and td == "in":
            errors.append(
                ValidationIssue(
                    code="SYSML-03",
                    severity="ERROR",
                    message=(
                        f"接口 {edge_label} 端口方向冲突（in -> in 对顶）："
                        f"{src_u.usage_name}.{src_p.name} ({'~' if src_p.conjugated else ''}{src_p.port_def_name} -> in) "
                        f"连接 {tgt_u.usage_name}.{tgt_p.name} ({'~' if tgt_p.conjugated else ''}{tgt_p.port_def_name} -> in)"
                    ),
                    target=edge_label,
                    line=line,
                )
            )

        # Port medium / item_type compatibility across interface ends (blocks e.g. PowerOut -> SignalIn)
        src_items = {f.item_type for f in src_p.effective_features if f.item_type}
        tgt_items = {f.item_type for f in tgt_p.effective_features if f.item_type}
        if src_items and tgt_items and not (src_items & tgt_items):
            errors.append(
                ValidationIssue(
                    code="SYSML-04",
                    severity="ERROR",
                    message=(
                        f"接口 {edge_label} 两端端口介质类型不兼容："
                        f"{src_u.usage_name}.{src_p.name} ({sorted(src_items)}) "
                        f"无法连接 {tgt_u.usage_name}.{tgt_p.name} ({sorted(tgt_items)})"
                    ),
                    target=edge_label,
                    line=line,
                )
            )

        # InterfaceDef end-port typing compatibility
        if iface.interface_def_name and iface.interface_def_name in ir.interface_defs:
            idef = ir.interface_defs[iface.interface_def_name]
            if len(idef.ends) == 2:
                e0, e1 = idef.ends[0], idef.ends[1]
                fwd_ok = _port_matches_interface_end(src_p, e0, ir) and _port_matches_interface_end(tgt_p, e1, ir)
                rev_ok = _port_matches_interface_end(src_p, e1, ir) and _port_matches_interface_end(tgt_p, e0, ir)
                if not (fwd_ok or rev_ok):
                    errors.append(
                        ValidationIssue(
                            code="SYSML-04",
                            severity="ERROR",
                            message=(
                                f"接口 {edge_label} 声明类型 {iface.interface_def_name} "
                                f"（要求 {'~' if e0.conjugated else ''}{e0.port_def_name} <-> "
                                f"{'~' if e1.conjugated else ''}{e1.port_def_name}）与实际端点 "
                                f"{'~' if src_p.conjugated else ''}{src_p.port_def_name} / "
                                f"{'~' if tgt_p.conjugated else ''}{tgt_p.port_def_name} 不匹配。"
                            ),
                            target=edge_label,
                            line=line,
                        )
                    )

    # --- SYSML-02, SYSML-03 & SYSML-04: Flow endpoints, direction, and payload item type ---
    for fl in ir.flows:
        fl_label = fl.short_name or fl.usage_name or f"flow({fl.item_name})"
        line = _line_of(fl.span)
        if fl.source_unit and fl.source_unit == fl.target_unit:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=(
                        f"流 {fl_label} 存在单机自环："
                        f"{fl.source_unit}.{fl.source_port} -> {fl.target_unit}.{fl.target_port}"
                    ),
                    target=fl_label,
                    line=line,
                )
            )

        src_u = unit_map.get(fl.source_unit)
        tgt_u = unit_map.get(fl.target_unit)
        if src_u is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"流 {fl_label} 源端引用了不存在的单机：{fl.source_unit!r}",
                    target=fl_label,
                    line=line,
                )
            )
        if tgt_u is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"流 {fl_label} 目标端引用了不存在的单机：{fl.target_unit!r}",
                    target=fl_label,
                    line=line,
                )
            )
        if src_u is None or tgt_u is None:
            continue

        src_p = src_u.port_by_name(fl.source_port)
        tgt_p = tgt_u.port_by_name(fl.target_port)
        if src_p is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"流 {fl_label} 源端单机 {src_u.usage_name} 不存在端口 {fl.source_port!r}",
                    target=fl_label,
                    line=line,
                )
            )
        if tgt_p is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"流 {fl_label} 目标端单机 {tgt_u.usage_name} 不存在端口 {fl.target_port!r}",
                    target=fl_label,
                    line=line,
                )
            )
        if src_p is None or tgt_p is None:
            continue

        # Flow item existence check (unconditional: never skip when item_defs is empty)
        if fl.item_name and fl.item_name not in ir.item_defs:
            errors.append(
                ValidationIssue(
                    code="SYSML-04",
                    severity="ERROR",
                    message=f"流 {fl_label} 声明的流动项类型 {fl.item_name!r} 未在 Library item def 中定义。",
                    target=fl_label,
                    line=line,
                )
            )

        # Flow direction check on port or 3rd-segment feature
        src_feat = src_p.feature_by_name(fl.source_feature) if fl.source_feature else None
        tgt_feat = tgt_p.feature_by_name(fl.target_feature) if fl.target_feature else None

        if fl.source_feature and src_p.effective_features and src_feat is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"流 {fl_label} 源端端口 {src_u.usage_name}.{src_p.name} 不存在特征 {fl.source_feature!r}",
                    target=fl_label,
                    line=line,
                )
            )
        if fl.target_feature and tgt_p.effective_features and tgt_feat is None:
            errors.append(
                ValidationIssue(
                    code="SYSML-02",
                    severity="ERROR",
                    message=f"流 {fl_label} 目标端端口 {tgt_u.usage_name}.{tgt_p.name} 不存在特征 {fl.target_feature!r}",
                    target=fl_label,
                    line=line,
                )
            )

        src_dir = src_feat.direction if src_feat is not None else src_p.effective_direction
        tgt_dir = tgt_feat.direction if tgt_feat is not None else tgt_p.effective_direction

        if src_dir == "in":
            errors.append(
                ValidationIssue(
                    code="SYSML-03",
                    severity="ERROR",
                    message=f"流 {fl_label} 源端 {src_u.usage_name}.{src_p.name} 有效方向为 in，不能作为流起点。",
                    target=fl_label,
                    line=line,
                )
            )
        if tgt_dir == "out":
            errors.append(
                ValidationIssue(
                    code="SYSML-03",
                    severity="ERROR",
                    message=f"流 {fl_label} 目标端 {tgt_u.usage_name}.{tgt_p.name} 有效方向为 out，不能作为流终点。",
                    target=fl_label,
                    line=line,
                )
            )

        # Flow item type consistency (both 3-segment feature AND 2-segment port fallback)
        if fl.item_name:
            if src_feat is not None:
                if src_feat.item_type and src_feat.item_type != fl.item_name:
                    errors.append(
                        ValidationIssue(
                            code="SYSML-04",
                            severity="ERROR",
                            message=(
                                f"流 {fl_label} 项类型失配：流声明为 {fl.item_name}，"
                                f"但源端 {src_u.usage_name}.{src_p.name}.{src_feat.name} 声明为 {src_feat.item_type}"
                            ),
                            target=fl_label,
                            line=line,
                        )
                    )
            elif not fl.source_feature:
                src_items = {f.item_type for f in src_p.effective_features if f.item_type}
                if src_items and fl.item_name not in src_items:
                    errors.append(
                        ValidationIssue(
                            code="SYSML-04",
                            severity="ERROR",
                            message=(
                                f"2 段流 {fl_label} 项类型失配：流声明为 {fl.item_name}，"
                                f"但源端端口 {src_u.usage_name}.{src_p.name} 仅承载 {sorted(src_items)}"
                            ),
                            target=fl_label,
                            line=line,
                        )
                    )

            if tgt_feat is not None:
                if tgt_feat.item_type and tgt_feat.item_type != fl.item_name:
                    errors.append(
                        ValidationIssue(
                            code="SYSML-04",
                            severity="ERROR",
                            message=(
                                f"流 {fl_label} 项类型失配：流声明为 {fl.item_name}，"
                                f"但目标端 {tgt_u.usage_name}.{tgt_p.name}.{tgt_feat.name} 声明为 {tgt_feat.item_type}"
                            ),
                            target=fl_label,
                            line=line,
                        )
                    )
            elif not fl.target_feature:
                tgt_items = {f.item_type for f in tgt_p.effective_features if f.item_type}
                if tgt_items and fl.item_name not in tgt_items:
                    errors.append(
                        ValidationIssue(
                            code="SYSML-04",
                            severity="ERROR",
                            message=(
                                f"2 段流 {fl_label} 项类型失配：流声明为 {fl.item_name}，"
                                f"但目标端端口 {tgt_u.usage_name}.{tgt_p.name} 仅承载 {sorted(tgt_items)}"
                            ),
                            target=fl_label,
                            line=line,
                        )
                    )

    # --- Orphan / unconnected port WARN ---
    connected_ports: set[tuple[str, str]] = set()
    for iface in ir.interfaces:
        if iface.source_unit and iface.source_port:
            connected_ports.add((iface.source_unit, iface.source_port))
        if iface.target_unit and iface.target_port:
            connected_ports.add((iface.target_unit, iface.target_port))
    for fl in ir.flows:
        if fl.source_unit and fl.source_port:
            connected_ports.add((fl.source_unit, fl.source_port))
        if fl.target_unit and fl.target_port:
            connected_ports.add((fl.target_unit, fl.target_port))

    def _check_orphan_ports(nodes: list[Any], prefix: str) -> None:
        for u in nodes:
            full = f"{prefix}.{u.usage_name}" if prefix else u.usage_name
            for p in u.ports:
                if (full, p.name) not in connected_ports and (u.usage_name, p.name) not in connected_ports:
                    warnings.append(
                        ValidationIssue(
                            code="SYSML-02",
                            severity="WARN",
                            message=f"端口 {full}.{p.name} 未连接任何接口或流（孤立端口）。",
                            target=f"{full}.{p.name}",
                            line=_line_of(p.span),
                        )
                    )
            if u.children:
                _check_orphan_ports(u.children, full)

    _check_orphan_ports(ir.units, "")

    # --- SYSML-05: Requirement satisfy / verify reference integrity ---
    known_req_refs: set[str] = set()
    for r in ir.requirements:
        if r.usage_name:
            known_req_refs.add(r.usage_name)
        if r.short_name:
            known_req_refs.add(r.short_name)
        if r.def_name:
            known_req_refs.add(r.def_name)

    known_subjects: set[str] = set(ir.system_usages.keys()) | set(unit_map.keys())
    if ir.system_def_name:
        known_subjects.add(ir.system_def_name)

    for req_ref, subj_ref, sp in ir.raw_satisfy_refs:
        if req_ref not in known_req_refs:
            errors.append(
                ValidationIssue(
                    code="SYSML-05",
                    severity="ERROR",
                    message=f"satisfy 引用了不存在的需求：{req_ref!r}",
                    target=req_ref,
                    line=_line_of(sp),
                )
            )
        if subj_ref not in known_subjects:
            errors.append(
                ValidationIssue(
                    code="SYSML-05",
                    severity="ERROR",
                    message=f"satisfy {req_ref} 引用了不存在的主体对象：{subj_ref!r}",
                    target=subj_ref,
                    line=_line_of(sp),
                )
            )

    for vname, req_ref, sp in ir.raw_verify_refs:
        if req_ref not in known_req_refs:
            errors.append(
                ValidationIssue(
                    code="SYSML-05",
                    severity="ERROR",
                    message=f"验证用例 {vname} 中的 verify 引用了不存在的需求：{req_ref!r}",
                    target=req_ref,
                    line=_line_of(sp),
                )
            )

    return ValidationReport(ok=(len(errors) == 0), errors=errors, warnings=warnings)


__all__ = ["ValidationIssue", "ValidationReport", "validate_generic_ir"]
