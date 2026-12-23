"""Lossless domain-independent ANTLR parse-tree extractor (``ParseResult -> GenericSystemIR``).

Officially supports M0-b validated SysML v2 constructs:
- ``ItemDefinitionContext``, ``PortDefinitionContext`` (with ``in``/``out``/``inout`` items)
- ``PortUsageContext`` including BOTH independent directional port defs AND conjugated ``~PortDef``
  (via ``ConjugatedPortTypingContext``)
- ``InterfaceDefinitionContext`` & ``InterfaceUsageContext`` (2-segment ``unit.port`` ends)
- ``FlowUsageContext`` / ``FlowDeclarationContext`` / ``FlowEndContext`` (3-segment ``unit.port.feature``
  and 2-segment ``unit.port`` ends)
- Full ``FeatureValueContext`` ``value_span`` extraction and ``@Locked`` / ``@Origin`` / ``@Equivalent`` /
  ``@BackendHint`` / ``@JudgeBinding`` metadata annotations.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

import math
from typing import Any

from .generic_ir import (
    FlowEdge,
    GenericScalarAttr,
    GenericSystemIR,
    InterfaceDefIR,
    InterfaceEdge,
    InterfaceEndDefIR,
    ItemDefIR,
    PartDefIR,
    PortDefIR,
    PortFeatureIR,
    PortUsageIR,
    RequirementNode,
    UnitNode,
    VerificationNode,
    infer_interface_category,
    infer_port_category,
)
from .parser import ParseResult, SourceSpan, extract_value_span, parse_sysml, span_from_node

# ANTLR context names outside the V15 writable generic subset
V15_NON_SUBSET_CONTEXTS: frozenset[str] = frozenset({
    "StateDefinitionContext",
    "StateUsageContext",
    "TransitionUsageContext",
    "ActionDefinitionContext",
    "ActionUsageContext",
    "AllocationDefinitionContext",
    "AllocationUsageContext",
    "UseCaseDefinitionContext",
    "UseCaseUsageContext",
    "AnalysisCaseDefinitionContext",
    "ViewDefinitionContext",
    "ViewUsageContext",
    "ViewpointDefinitionContext",
    "RenderingDefinitionContext",
    "EnumerationDefinitionContext",
    "CalculationDefinitionContext",
    "ConstraintDefinitionContext",
})

_DECL_STOP = frozenset({
    "UsageBodyContext",
    "DefinitionBodyContext",
    "MetadataBodyContext",
    "InterfaceBodyContext",
})


def _children(node: Any) -> list[Any]:
    if not hasattr(node, "getChildCount"):
        return []
    return [node.getChild(i) for i in range(node.getChildCount())]


def _walk_tree(node: Any):
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        if hasattr(cur, "getChildCount"):
            for i in range(cur.getChildCount() - 1, -1, -1):
                stack.append(cur.getChild(i))


def _find_first(node: Any, kind: str, *, stop_at: frozenset[str] = frozenset()) -> Any:
    for ch in _children(node):
        cname = type(ch).__name__
        if cname == kind:
            return ch
        if cname not in stop_at:
            found = _find_first(ch, kind, stop_at=stop_at)
            if found is not None:
                return found
    return None


def _find_all(node: Any, kind: str, *, stop_at: frozenset[str] = frozenset()) -> list[Any]:
    out: list[Any] = []
    for ch in _children(node):
        cname = type(ch).__name__
        if cname == kind:
            out.append(ch)
        if cname not in stop_at:
            out.extend(_find_all(ch, kind, stop_at=stop_at))
    return out


def _unquote_name(text: str) -> str:
    t = text.strip()
    if len(t) >= 2 and t[0] == "'" and t[-1] == "'":
        return t[1:-1]
    return t


def _unquote_string(text: str) -> str:
    t = text.strip()
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        inner = t[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return t


def _extract_identification(node: Any) -> tuple[str | None, str | None]:
    ident = (
        _find_first(node, "IdentificationContext", stop_at=_DECL_STOP)
        or _find_first(node, "FeatureIdentificationContext", stop_at=_DECL_STOP)
    )
    if ident is None:
        return None, None
    kids = _children(ident)
    short_name: str | None = None
    name: str | None = None
    i = 0
    while i < len(kids):
        txt = kids[i].getText()
        if txt == "<" and i + 2 < len(kids):
            short_name = _unquote_name(kids[i + 1].getText())
            i += 3
            continue
        if type(kids[i]).__name__ == "NameContext":
            name = _unquote_name(kids[i].getText())
        i += 1
    return short_name, name


def _extract_typing_and_conjugation(decl_node: Any) -> tuple[str | None, bool]:
    """Return ``(type_name, is_conjugated)`` from a declaration's typing specialization.

    Handles both ``OwnedFeatureTypingContext`` (normal) and ``ConjugatedPortTypingContext``
    (``~PortDef``) as observed in ``sysmlpy 0.34.1``.
    """
    ft = _find_first(decl_node, "FeatureTypingContext", stop_at=_DECL_STOP)
    if ft is not None:
        conj = _find_first(ft, "ConjugatedPortTypingContext")
        if conj is not None:
            qn = _find_first(conj, "QualifiedNameContext")
            if qn is not None:
                return _unquote_name(qn.getText().split("::")[-1]), True
        qn = _find_first(ft, "QualifiedNameContext")
        if qn is not None:
            return _unquote_name(qn.getText().split("::")[-1]), False

    oft = _find_first(decl_node, "OwnedFeatureTypingContext", stop_at=_DECL_STOP)
    if oft is not None:
        qn = _find_first(oft, "QualifiedNameContext")
        if qn is not None:
            return _unquote_name(qn.getText().split("::")[-1]), False

    tb = _find_first(decl_node, "TypedByContext", stop_at=_DECL_STOP)
    if tb is not None:
        conj = _find_first(tb, "ConjugatedPortTypingContext")
        if conj is not None:
            qn = _find_first(conj, "QualifiedNameContext")
            if qn is not None:
                return _unquote_name(qn.getText().split("::")[-1]), True
        qn = _find_first(tb, "QualifiedNameContext")
        if qn is not None:
            return _unquote_name(qn.getText().split("::")[-1]), False

    return None, False


def _extract_redefines_target(node: Any) -> str | None:
    redef = _find_first(node, "OwnedRedefinitionContext", stop_at=_DECL_STOP)
    if redef is None:
        return None
    qn = _find_first(redef, "QualifiedNameContext")
    if qn is None:
        return None
    return _unquote_name(qn.getText().split("::")[-1])


def _extract_doc_text(doc_ctx: Any, source: str) -> str:
    sp = span_from_node(doc_ctx)
    if sp is None:
        return ""
    raw = sp.slice_text(source)
    i = raw.find("/*")
    j = raw.rfind("*/")
    if i != -1 and j != -1 and j > i:
        return raw[i + 2 : j].strip()
    return raw.strip()


def _parse_literal_value(expr_text: str) -> Any:
    t = expr_text.strip()
    if t == "true":
        return True
    if t == "false":
        return False
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        return _unquote_string(t)
    if t == "()":
        return []
    if t.startswith("(") and t.endswith(")"):
        inner = t[1:-1].strip()
        if not inner:
            return []
        parts = [p.strip() for p in inner.split(",") if p.strip()]
        vals: list[float] = []
        for p in parts:
            try:
                vals.append(float(p))
            except ValueError:
                return t
        return vals
    try:
        if any(ch in t for ch in (".", "e", "E")):
            return float(t)
        return int(t)
    except ValueError:
        return t


def _safe_float(val: Any, default: float = 1.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _safe_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return default


def _extract_body_metadata_with_spans(
    body_node: Any,
    source: str,
) -> dict[str, tuple[dict[str, Any], SourceSpan | None]]:
    """Extract direct ``@Metadata { k = v; }`` annotations and their spans inside *body_node*.

    Handles both ``MetadataFeatureContext`` (primary ``@Meta { ... }`` form in ``sysmlpy 0.34.1``)
    and ``MetadataUsageContext``. Stops at all nested definitions/usages (including ports, items,
    interfaces, and requirements) so child annotations never leak to enclosing owners.
    """
    result: dict[str, tuple[dict[str, Any], SourceSpan | None]] = {}
    if body_node is None:
        return result
    nested_stop = frozenset({
        "PartUsageContext",
        "PartDefinitionContext",
        "AttributeUsageContext",
        "DefaultReferenceUsageContext",
        "PortUsageContext",
        "PortDefinitionContext",
        "ItemDefinitionContext",
        "ItemUsageContext",
        "ConnectionDefinitionContext",
        "ConnectionUsageContext",
        "InterfaceDefinitionContext",
        "InterfaceUsageContext",
        "FlowUsageContext",
        "RequirementDefinitionContext",
        "RequirementUsageContext",
        "VerificationCaseDefinitionContext",
        "PackageContext",
    })

    # 1. Standard `@Meta { attr = val; }` -> MetadataFeatureContext in sysmlpy 0.34.1
    for mf in _find_all(body_node, "MetadataFeatureContext", stop_at=nested_stop):
        decl = _find_first(mf, "MetadataFeatureDeclarationContext", stop_at=frozenset({"MetadataBodyContext"}))
        if decl is None:
            continue
        qn = _find_first(decl, "QualifiedNameContext")
        if qn is None:
            continue
        mtype = _unquote_name(qn.getText().split("::")[-1])
        mbody = _find_first(mf, "MetadataBodyContext")
        attrs: dict[str, Any] = {}
        if mbody is not None:
            for feat in _find_all(mbody, "MetadataBodyFeatureContext"):
                redef = _find_first(feat, "OwnedRedefinitionContext")
                fqn = _find_first(redef, "QualifiedNameContext") if redef is not None else _find_first(feat, "QualifiedNameContext")
                if fqn is None:
                    continue
                fname = _unquote_name(fqn.getText().split("::")[-1])
                fv = _find_first(feat, "FeatureValueContext")
                vsp = extract_value_span(fv) if fv is not None else None
                if vsp is not None:
                    attrs[fname] = _parse_literal_value(vsp.slice_text(source))
        result[mtype] = (attrs, span_from_node(mf))

    # 2. Fallback: explicit `metadata Meta { ... }` -> MetadataUsageContext
    for mu in _find_all(body_node, "MetadataUsageContext", stop_at=nested_stop):
        mtype, _ = _extract_typing_and_conjugation(mu)
        if not mtype:
            mt = _find_first(mu, "MetadataTypingContext", stop_at=frozenset({"MetadataBodyContext"}))
            if mt is not None:
                qn = _find_first(mt, "QualifiedNameContext")
                if qn is not None:
                    mtype = _unquote_name(qn.getText().split("::")[-1])
        if not mtype or mtype in result:
            continue
        mbody = _find_first(mu, "MetadataBodyContext")
        attrs = {}
        if mbody is not None:
            for item in (
                _find_all(mbody, "MetadataBodyFeatureContext")
                + _find_all(mbody, "MetadataBodyUsageContext")
                + _find_all(mbody, "DefaultReferenceUsageContext")
            ):
                redef = _extract_redefines_target(item)
                _, iname = _extract_identification(item)
                key = redef or iname
                fv = _find_first(item, "FeatureValueContext")
                if key and fv is not None:
                    vsp = extract_value_span(fv)
                    if vsp is not None:
                        attrs[key] = _parse_literal_value(vsp.slice_text(source))
        result[mtype] = (attrs, span_from_node(mu))
    return result


def _extract_body_metadata(body_node: Any, source: str) -> dict[str, dict[str, Any]]:
    """Extract direct ``@Metadata { k = v; }`` annotations inside *body_node*."""
    return {k: v[0] for k, v in _extract_body_metadata_with_spans(body_node, source).items()}


def _extract_explicit_port_domain(body_node: Any, source: str) -> str:
    metas = _extract_body_metadata(body_node, source)
    pd = metas.get("PortDomain")
    if not pd:
        return ""
    raw = pd.get("domain") or pd.get("category") or ""
    return str(raw).strip() if raw is not None else ""


def _extract_direct_doc(body_node: Any, source: str) -> str:
    if body_node is None:
        return ""
    stop = frozenset({
        "PartUsageContext",
        "PartDefinitionContext",
        "PortDefinitionContext",
        "ItemDefinitionContext",
        "InterfaceDefinitionContext",
        "RequirementDefinitionContext",
        "PackageContext",
    })
    doc_ctx = _find_first(body_node, "DocumentationContext", stop_at=stop)
    if doc_ctx is None:
        return ""
    return _extract_doc_text(doc_ctx, source)


def _extract_scalar_attr(
    node: Any,
    source: str,
    *,
    owner_id: str,
    is_redef: bool,
    is_default: bool = False,
) -> GenericScalarAttr | None:
    redef_name = _extract_redefines_target(node)
    _, decl_name = _extract_identification(node)
    name = redef_name or decl_name
    if not name:
        return None
    type_name, _ = _extract_typing_and_conjugation(node)
    fv = _find_first(node, "FeatureValueContext", stop_at=frozenset({"MetadataUsageContext", "MetadataFeatureContext"}))
    vsp = extract_value_span(fv) if fv is not None else None
    raw_expr = vsp.slice_text(source).strip() if vsp is not None else ""
    val = _parse_literal_value(raw_expr) if raw_expr else None

    body = _find_first(node, "UsageBodyContext") or _find_first(node, "DefinitionBodyContext")
    metas_sp = _extract_body_metadata_with_spans(body, source)
    locked_entry = metas_sp.get("Locked")
    origin_entry = metas_sp.get("Origin")
    locked_meta = locked_entry[0] if locked_entry is not None else None
    locked_span = locked_entry[1] if locked_entry is not None else None
    origin_meta = origin_entry[0] if origin_entry is not None else None
    origin_span = origin_entry[1] if origin_entry is not None else None

    return GenericScalarAttr(
        name=name,
        path=f"{owner_id}.{name}",
        owner_id=owner_id,
        type_name=type_name or "",
        value=val,
        raw_expr=raw_expr,
        is_redef=is_redef or (redef_name is not None),
        is_default=is_default,
        locked=locked_meta is not None,
        lock_source=str(locked_meta.get("source")) if (locked_meta and "source" in locked_meta) else None,
        origin_level=str(origin_meta.get("level")) if (origin_meta and "level" in origin_meta) else None,
        origin_ref=str(origin_meta.get("refId")) if (origin_meta and "refId" in origin_meta) else None,
        attr_span=span_from_node(node),
        value_span=vsp,
        origin_meta_span=origin_span,
        origin_has_ref_id=bool(origin_meta is not None and "refId" in origin_meta),
        locked_meta_span=locked_span,
        body_span=span_from_node(body) if body is not None else None,
    )


def _extract_port_usage(node: Any, port_defs: dict[str, PortDefIR], source: str = "") -> PortUsageIR | None:
    _, pname = _extract_identification(node)
    ptype, conjugated = _extract_typing_and_conjugation(node)
    if not pname or not ptype:
        return None
    pbody = _find_first(node, "UsageBodyContext")
    usage_domain = _extract_explicit_port_domain(pbody, source) if (pbody is not None and source) else ""
    pdef = port_defs.get(ptype)
    eff_domain = usage_domain or (pdef.explicit_domain if pdef is not None else "")
    eff_dir = pdef.primary_direction(conjugated=conjugated) if pdef is not None else ""
    eff_feats = (
        [f.conjugated_copy() if conjugated else f for f in pdef.features]
        if pdef is not None
        else []
    )
    item_types = [f.item_type for f in eff_feats if f.item_type]
    return PortUsageIR(
        name=pname,
        port_def_name=ptype,
        conjugated=conjugated,
        effective_direction=eff_dir,
        effective_features=eff_feats,
        category=infer_port_category(ptype, item_types, explicit_domain=eff_domain),
        explicit_domain=usage_domain,
        span=span_from_node(node),
    )


def _resolve_port_usage(port: PortUsageIR, port_defs: dict[str, PortDefIR]) -> PortUsageIR:
    """Resolve effective direction/features/category after all PortDefIRs have been collected."""
    pdef = port_defs.get(port.port_def_name)
    if pdef is None:
        return PortUsageIR(
            name=port.name,
            port_def_name=port.port_def_name,
            conjugated=port.conjugated,
            effective_direction=port.effective_direction,
            effective_features=list(port.effective_features),
            category=infer_port_category(port.port_def_name, explicit_domain=port.explicit_domain),
            explicit_domain=port.explicit_domain,
            span=port.span,
        )
    eff_domain = port.explicit_domain or pdef.explicit_domain
    eff_dir = pdef.primary_direction(conjugated=port.conjugated)
    eff_feats = [f.conjugated_copy() if port.conjugated else f for f in pdef.features]
    item_types = [f.item_type for f in eff_feats if f.item_type]
    return PortUsageIR(
        name=port.name,
        port_def_name=port.port_def_name,
        conjugated=port.conjugated,
        effective_direction=eff_dir,
        effective_features=eff_feats,
        category=infer_port_category(port.port_def_name, item_types, explicit_domain=eff_domain),
        explicit_domain=port.explicit_domain,
        span=port.span,
    )


def _extract_dotted_segments(ctx: Any) -> list[str]:
    qns = _find_all(ctx, "QualifiedNameContext")
    if qns:
        return [_unquote_name(q.getText()) for q in qns]
    raw = ctx.getText().strip()
    return [_unquote_name(s) for s in raw.split(".") if s]


def extract_generic_ir(parsed_or_source: ParseResult | str) -> GenericSystemIR:
    """Extract a lossless, domain-independent ``GenericSystemIR`` from SysML v2 source or ``ParseResult``."""
    parsed = parse_sysml(parsed_or_source) if isinstance(parsed_or_source, str) else parsed_or_source
    source = parsed.source
    tree = parsed.tree

    # 1. Whole-tree scan for non-subset constructs, FeatureValueContext spans, and AST counts
    non_subset_hits: dict[str, int] = {}
    fv_total = 0
    fv_extracted = 0
    part_usage_count = 0
    port_decl_count = 0
    for node in _walk_tree(tree):
        cname = type(node).__name__
        if cname in V15_NON_SUBSET_CONTEXTS:
            non_subset_hits[cname] = non_subset_hits.get(cname, 0) + 1
        elif cname == "FeatureValueContext":
            fv_total += 1
            vsp = extract_value_span(node)
            if vsp is not None and vsp.slice_text(source).strip():
                fv_extracted += 1
        elif cname == "PartUsageContext":
            part_usage_count += 1
        elif cname == "PortUsageContext":
            port_decl_count += 1

    # Locate top-level PackageContext
    top_pkgs = _find_all(tree, "PackageContext", stop_at=frozenset({"PackageBodyContext"}))
    root_pkg = top_pkgs[0] if top_pkgs else None
    _, root_name = _extract_identification(root_pkg) if root_pkg is not None else (None, "UnnamedModel")
    root_name = root_name or "UnnamedModel"
    root_body = _find_first(root_pkg, "PackageBodyContext") if root_pkg is not None else tree
    root_doc = _extract_direct_doc(root_body, source)

    ir = GenericSystemIR(
        package_name=root_name,
        doc=root_doc,
        mode="readonly_non_subset" if non_subset_hits else "v15_generic_subset",
        readonly_non_subset=bool(non_subset_hits),
        non_subset_reasons=[f"包含暂不支持的 SysML v2 语法节点：{k} (x{v})" for k, v in sorted(non_subset_hits.items())],
        part_usage_count=part_usage_count,
        port_decl_count=port_decl_count,
        feature_value_total=fv_total,
        feature_value_extracted=fv_extracted,
    )
    if root_pkg is not None:
        sp = span_from_node(root_pkg)
        if sp is not None:
            ir.package_spans[root_name] = sp
        ir.raw_identifiers.append(("package", root_name, sp))

    # Recursively collect all nested packages (supports 2, 3, 4+ package levels without losing root contents)
    containers_to_scan: list[tuple[str, Any]] = []
    seen_pkg_names: set[str] = set()

    def _collect_pkg_containers(owner_name: str, body_node: Any, prefix: str) -> None:
        if body_node is None:
            return
        containers_to_scan.append((owner_name, body_node))
        child_pkgs = _find_all(body_node, "PackageContext", stop_at=frozenset({"PackageBodyContext"}))
        for cpkg in child_pkgs:
            _, cname = _extract_identification(cpkg)
            cname = cname or "SubPackage"
            qualified = f"{prefix}::{cname}" if prefix else cname
            cp_span = span_from_node(cpkg)
            if cp_span is not None:
                if cname not in ir.package_spans:
                    ir.package_spans[cname] = cp_span
                ir.package_spans[qualified] = cp_span
            ir.raw_identifiers.append(("package", cname, cp_span))
            cbody = _find_first(cpkg, "PackageBodyContext")
            label = cname if cname not in seen_pkg_names else qualified
            seen_pkg_names.add(cname)
            _collect_pkg_containers(label, cbody, qualified)

    _collect_pkg_containers(root_name, root_body, "")

    # Pass A: Extract all ItemDef, PortDef, InterfaceDef, ConnectionDef, and ALL PartDef (leaf + composite)
    composite_part_defs: list[tuple[str, str, Any, Any, list[Any]]] = []  # (pkg_name, pdname, def_node, body_node, inner_parts)
    composite_defs_by_name: dict[str, tuple[str, Any, Any, list[Any]]] = {}
    for pkg_name, pbody in containers_to_scan:
        # Item definitions
        for item_ctx in _find_all(pbody, "ItemDefinitionContext", stop_at=frozenset({"PackageContext"})):
            _, iname = _extract_identification(item_ctx)
            if not iname:
                continue
            ibody = _find_first(item_ctx, "DefinitionBodyContext")
            iattrs: dict[str, str] = {}
            if ibody is not None:
                for au in _find_all(ibody, "AttributeUsageContext", stop_at=frozenset({"UsageBodyContext"})):
                    _, aname = _extract_identification(au)
                    atype, _ = _extract_typing_and_conjugation(au)
                    if aname:
                        iattrs[aname] = atype or ""
                        ir.raw_identifiers.append(("item_attr", aname, span_from_node(au)))
            sp = span_from_node(item_ctx)
            ir.item_defs[iname] = ItemDefIR(
                name=iname,
                attributes=iattrs,
                doc=_extract_direct_doc(ibody, source),
                span=sp,
            )
            ir.raw_identifiers.append(("item_def", iname, sp))

        # Port definitions
        for port_ctx in _find_all(pbody, "PortDefinitionContext", stop_at=frozenset({"PackageContext"})):
            _, pname = _extract_identification(port_ctx)
            if not pname:
                continue
            def_body = _find_first(port_ctx, "DefinitionBodyContext")
            features: list[PortFeatureIR] = []
            if def_body is not None:
                for fnode in _find_all(def_body, "ItemUsageContext", stop_at=frozenset({"UsageBodyContext"})) + _find_all(
                    def_body, "AttributeUsageContext", stop_at=frozenset({"UsageBodyContext"})
                ):
                    dir_ctx = _find_first(fnode, "FeatureDirectionContext", stop_at=_DECL_STOP)
                    fdir = dir_ctx.getText().strip().lower() if dir_ctx is not None else ""
                    _, fname = _extract_identification(fnode)
                    ftype, _ = _extract_typing_and_conjugation(fnode)
                    if fname:
                        fsp = span_from_node(fnode)
                        features.append(
                            PortFeatureIR(
                                name=fname,
                                direction=fdir,
                                item_type=ftype or "",
                                span=fsp,
                            )
                        )
                        ir.raw_identifiers.append(("port_feature", fname, fsp))
            sp = span_from_node(port_ctx)
            ir.port_defs[pname] = PortDefIR(
                name=pname,
                features=features,
                doc=_extract_direct_doc(def_body, source),
                explicit_domain=_extract_explicit_port_domain(def_body, source),
                span=sp,
            )
            ir.raw_identifiers.append(("port_def", pname, sp))

        # Interface definitions & Connection definitions
        for idef_ctx in _find_all(pbody, "InterfaceDefinitionContext", stop_at=frozenset({"PackageContext"})) + _find_all(
            pbody, "ConnectionDefinitionContext", stop_at=frozenset({"PackageContext"})
        ):
            _, idname = _extract_identification(idef_ctx)
            if not idname:
                continue
            ibody = _find_first(idef_ctx, "InterfaceBodyContext") or _find_first(idef_ctx, "DefinitionBodyContext")
            ends: list[InterfaceEndDefIR] = []
            if ibody is not None:
                end_nodes = (
                    _find_all(ibody, "DefaultInterfaceEndContext")
                    + _find_all(ibody, "PortUsageContext")
                )
                seen_end_names: set[str] = set()
                for en in end_nodes:
                    _, ename = _extract_identification(en)
                    etype, conj = _extract_typing_and_conjugation(en)
                    if ename and etype and ename not in seen_end_names:
                        seen_end_names.add(ename)
                        ends.append(
                            InterfaceEndDefIR(
                                name=ename,
                                port_def_name=etype,
                                conjugated=conj,
                                span=span_from_node(en),
                            )
                        )
            sp = span_from_node(idef_ctx)
            ir.interface_defs[idname] = InterfaceDefIR(
                name=idname,
                ends=ends,
                doc=_extract_direct_doc(ibody, source),
                explicit_domain=_extract_explicit_port_domain(ibody, source),
                span=sp,
            )
            ir.raw_identifiers.append(("interface_def", idname, sp))

        # Part definitions: retain ALL PartDefs (leaf AND composite) in ir.part_defs
        for pdef_ctx in _find_all(pbody, "PartDefinitionContext", stop_at=frozenset({"PackageContext"})):
            _, pdname = _extract_identification(pdef_ctx)
            if not pdname:
                continue
            pdbody = _find_first(pdef_ctx, "DefinitionBodyContext")
            inner_parts = _find_all(pdbody, "PartUsageContext", stop_at=frozenset({"UsageBodyContext"})) if pdbody else []

            default_attrs: dict[str, GenericScalarAttr] = {}
            ports: list[PortUsageIR] = []
            if pdbody is not None:
                pd_attr_stop = frozenset({
                    "UsageBodyContext",
                    "PartUsageContext",
                    "MetadataUsageContext",
                    "MetadataFeatureContext",
                })
                for au in _find_all(pdbody, "AttributeUsageContext", stop_at=pd_attr_stop):
                    sa = _extract_scalar_attr(au, source, owner_id=pdname, is_redef=False, is_default=True)
                    if sa is not None:
                        default_attrs[sa.name] = sa
                        ir.raw_identifiers.append(("part_def_attr", sa.name, sa.attr_span))
                seen_pd_ports: set[str] = set()
                for pu in _find_all(pdbody, "PortUsageContext", stop_at=frozenset({"UsageBodyContext", "PartUsageContext"})):
                    p_ir = _extract_port_usage(pu, ir.port_defs, source)
                    if p_ir is not None:
                        if p_ir.name in seen_pd_ports:
                            ir.raw_duplicate_ports.append((pdname, p_ir.name, p_ir.span))
                        else:
                            seen_pd_ports.add(p_ir.name)
                            ports.append(p_ir)
                        ir.raw_identifiers.append(("port", p_ir.name, p_ir.span))
            sp = span_from_node(pdef_ctx)
            ir.part_defs[pdname] = PartDefIR(
                name=pdname,
                doc=_extract_direct_doc(pdbody, source),
                default_attrs=default_attrs,
                ports=ports,
                is_composite=bool(inner_parts),
                span=sp,
            )
            ir.raw_identifiers.append(("part_def", pdname, sp))
            if inner_parts:
                composite_part_defs.append((pkg_name, pdname, pdef_ctx, pdbody, inner_parts))
                composite_defs_by_name[pdname] = (pkg_name, pdef_ctx, pdbody, inner_parts)

    # Re-resolve PartDef ports now that all PortDefs are known
    for pd in ir.part_defs.values():
        pd.ports = [_resolve_port_usage(p, ir.port_defs) for p in pd.ports]

    # Pass B: Extract parameter packages (Mission, Environment, Solver, etc.)
    for pkg_name, pbody in containers_to_scan:
        stop_nested = frozenset({
            "PartDefinitionContext",
            "ItemDefinitionContext",
            "PortDefinitionContext",
            "InterfaceDefinitionContext",
            "ConnectionDefinitionContext",
            "RequirementDefinitionContext",
            "VerificationCaseDefinitionContext",
            "MetadataDefinitionContext",
            "PackageContext",
        })
        for au in _find_all(pbody, "AttributeUsageContext", stop_at=stop_nested):
            sa = _extract_scalar_attr(au, source, owner_id=pkg_name, is_redef=False, is_default=False)
            if sa is not None:
                ir.mission_attrs[sa.path] = sa
                ir.raw_identifiers.append(("attribute", sa.name, sa.attr_span))

    # Pre-scan requirement/verification subject types for deterministic root composite system selection
    req_subject_types: set[str] = set()
    for _pkg_name, pbody in containers_to_scan:
        for rdef in _find_all(pbody, "RequirementDefinitionContext", stop_at=frozenset({"PackageContext"})):
            rbody = _find_first(rdef, "RequirementBodyContext") or _find_first(rdef, "DefinitionBodyContext")
            subj_ctx = _find_first(rbody, "SubjectUsageContext") if rbody is not None else None
            if subj_ctx is not None:
                st, _ = _extract_typing_and_conjugation(subj_ctx)
                if st:
                    req_subject_types.add(st)
        for vdef in _find_all(pbody, "VerificationCaseDefinitionContext", stop_at=frozenset({"PackageContext"})):
            vbody = _find_first(vdef, "CaseBodyContext") or _find_first(vdef, "DefinitionBodyContext")
            subj_ctx = _find_first(vbody, "SubjectUsageContext") if vbody is not None else None
            if subj_ctx is not None:
                st, _ = _extract_typing_and_conjugation(subj_ctx)
                if st:
                    req_subject_types.add(st)

    # Pass C: Deterministically select root composite system & recursively extract nested part subtree
    if composite_part_defs:
        child_referenced_part_types: set[str] = set()
        for _pkg, _pdname, _pctx, _pbody, inners in composite_part_defs:
            for ipu in inners:
                dt, _ = _extract_typing_and_conjugation(ipu)
                if dt:
                    child_referenced_part_types.add(dt)

        def _root_score(item: tuple[int, tuple[str, str, Any, Any, list[Any]]]) -> tuple[int, int, int, int]:
            order_idx, (_pkg, pdname, _pctx, pdbody, _inners) = item
            metas = _extract_body_metadata(pdbody, source)
            has_backend = 1 if ("BackendHint" in metas and "backend" in metas["BackendHint"]) else 0
            is_req_subj = 1 if pdname in req_subject_types else 0
            is_top_level = 1 if pdname not in child_referenced_part_types else 0
            return (has_backend, is_req_subj, is_top_level, -order_idx)

        _best_idx, (_pkg_name, sys_name, sys_ctx, sys_body, _sys_inners) = max(
            enumerate(composite_part_defs), key=_root_score
        )
        ir.system_def_name = sys_name or "System"
        ir.system_def_span = span_from_node(sys_ctx)
        # system_def_name was already recorded as part_def; avoid duplicate identifier entries

        sys_metas = _extract_body_metadata(sys_body, source)
        if "BackendHint" in sys_metas and "backend" in sys_metas["BackendHint"]:
            ir.backend_hint = str(sys_metas["BackendHint"]["backend"])

        seen_ast_nodes: set[int] = set()

        def _extract_unit_node(
            pu: Any,
            *,
            parent_unit: str | None,
            parent_path: str,
            visited_defs: frozenset[str],
        ) -> UnitNode | None:
            short_name, usage_name = _extract_identification(pu)
            def_name, _ = _extract_typing_and_conjugation(pu)
            if not usage_name:
                return None
            full_path = f"{parent_path}.{usage_name}" if parent_path else usage_name
            ubody = _find_first(pu, "UsageBodyContext")
            doc_txt = _extract_direct_doc(ubody, source)
            metas = _extract_body_metadata(ubody, source)
            eq_meta = metas.get("Equivalent")
            eq_count = 1
            eq_members: list[str] = []
            eq_note = ""
            if eq_meta is not None:
                try:
                    eq_count = int(eq_meta.get("count", 1))
                except (TypeError, ValueError):
                    eq_count = 1
                raw_mem = str(eq_meta.get("members", "")).strip()
                if raw_mem:
                    eq_members = [m.strip() for m in raw_mem.split(",") if m.strip()]
                eq_note = str(eq_meta.get("note", ""))

            node_key = id(pu)
            first_visit = node_key not in seen_ast_nodes
            seen_ast_nodes.add(node_key)

            attrs: dict[str, GenericScalarAttr] = {}
            pdef = ir.part_defs.get(def_name or "")
            if pdef is not None:
                for dk, dv in pdef.default_attrs.items():
                    attrs[dk] = GenericScalarAttr(
                        name=dv.name,
                        path=f"{full_path}.{dv.name}",
                        owner_id=full_path,
                        type_name=dv.type_name,
                        value=dv.value,
                        raw_expr=dv.raw_expr,
                        is_redef=False,
                        is_default=True,
                        locked=dv.locked,
                        lock_source=dv.lock_source,
                        origin_level=dv.origin_level,
                        origin_ref=dv.origin_ref,
                        attr_span=dv.attr_span,
                        value_span=dv.value_span,
                        origin_meta_span=dv.origin_meta_span,
                        origin_has_ref_id=dv.origin_has_ref_id,
                        locked_meta_span=dv.locked_meta_span,
                        body_span=dv.body_span,
                    )

            if ubody is not None:
                inner_stop = frozenset({"MetadataUsageContext", "MetadataFeatureContext", "PartUsageContext"})
                redef_nodes = (
                    _find_all(ubody, "DefaultReferenceUsageContext", stop_at=inner_stop)
                    + _find_all(ubody, "AttributeUsageContext", stop_at=inner_stop)
                )
                for rn in redef_nodes:
                    is_redef = type(rn).__name__ == "DefaultReferenceUsageContext"
                    sa = _extract_scalar_attr(rn, source, owner_id=full_path, is_redef=is_redef, is_default=False)
                    if sa is None:
                        continue
                    if not sa.type_name and sa.name in attrs:
                        sa.type_name = attrs[sa.name].type_name
                    attrs[sa.name] = sa
                    if first_visit:
                        ir.raw_identifiers.append(("unit_attr", sa.name, sa.attr_span))

            unit_ports: list[PortUsageIR] = []
            seen_ports: set[str] = set()
            if pdef is not None:
                for dp in pdef.ports:
                    unit_ports.append(_resolve_port_usage(dp, ir.port_defs))
                    seen_ports.add(dp.name)
            if ubody is not None:
                for pnode in _find_all(ubody, "PortUsageContext", stop_at=frozenset({"PartUsageContext"})):
                    up = _extract_port_usage(pnode, ir.port_defs, source)
                    if up is not None:
                        if up.name in seen_ports:
                            if first_visit:
                                ir.raw_duplicate_ports.append((full_path, up.name, up.span))
                        else:
                            unit_ports.append(up)
                            seen_ports.add(up.name)
                        if first_visit:
                            ir.raw_identifiers.append(("port", up.name, up.span))

            # Recursively extract inline nested parts AND composite PartDef sub-parts (with cycle guard)
            child_units: list[UnitNode] = []
            seen_child_names: set[str] = set()
            if ubody is not None:
                for child_pu in _find_all(ubody, "PartUsageContext", stop_at=frozenset({"UsageBodyContext"})):
                    child_node = _extract_unit_node(
                        child_pu,
                        parent_unit=usage_name,
                        parent_path=full_path,
                        visited_defs=visited_defs,
                    )
                    if child_node is not None:
                        child_units.append(child_node)
                        seen_child_names.add(child_node.usage_name)
            if def_name and def_name in composite_defs_by_name and def_name not in visited_defs:
                _cpkg, _cpctx, _cpbody, def_inners = composite_defs_by_name[def_name]
                for def_pu in def_inners:
                    _, cname = _extract_identification(def_pu)
                    if cname and cname in seen_child_names:
                        continue
                    child_node = _extract_unit_node(
                        def_pu,
                        parent_unit=usage_name,
                        parent_path=full_path,
                        visited_defs=visited_defs | {def_name},
                    )
                    if child_node is not None:
                        child_units.append(child_node)
                        seen_child_names.add(child_node.usage_name)

            usp = span_from_node(pu)
            if first_visit:
                ir.raw_identifiers.append(("unit", usage_name, usp))
                if short_name:
                    ir.raw_short_names.append(("unit", short_name, usp))

            return UnitNode(
                short_name=short_name or "",
                usage_name=usage_name,
                def_name=def_name or "",
                doc=doc_txt,
                attrs=attrs,
                ports=unit_ports,
                equivalent_count=eq_count,
                equivalent_members=eq_members,
                equivalent_note=eq_note,
                parent_unit=parent_unit,
                children=child_units,
                span=usp,
            )

        for pu in _find_all(sys_body, "PartUsageContext", stop_at=frozenset({"UsageBodyContext"})):
            unode = _extract_unit_node(
                pu,
                parent_unit=None,
                parent_path="",
                visited_defs=frozenset({ir.system_def_name}),
            )
            if unode is not None:
                ir.units.append(unode)

        unit_lookup = ir.unit_map()

        def _split_port_endpoint(segs: list[str]) -> tuple[str, str]:
            if len(segs) >= 3:
                return (".".join(segs[:-1]), segs[-1])
            return (segs[0] if len(segs) >= 1 else "", segs[1] if len(segs) >= 2 else "")

        def _split_flow_endpoint(segs: list[str]) -> tuple[str, str, str]:
            if len(segs) >= 4:
                return (".".join(segs[:-2]), segs[-2], segs[-1])
            if len(segs) == 3:
                # If segs[0].segs[1] is a nested unit path with port segs[2], treat as 2-segment flow on nested unit
                nested_u = f"{segs[0]}.{segs[1]}"
                if nested_u in unit_lookup and unit_lookup[nested_u].port_by_name(segs[2]) is not None:
                    return (nested_u, segs[2], "")
                return (segs[0], segs[1], segs[2])
            return (segs[0] if len(segs) >= 1 else "", segs[1] if len(segs) >= 2 else "", "")

        def _port_cat(u_name: str, p_name: str) -> str:
            u_obj = unit_lookup.get(u_name)
            if u_obj is None:
                return ""
            p_obj = u_obj.port_by_name(p_name)
            return p_obj.category if p_obj is not None else ""

        # Interfaces (and Connections)
        for iface_ctx in _find_all(sys_body, "InterfaceUsageContext", stop_at=frozenset({"UsageBodyContext"})):
            short_name, usage_name = _extract_identification(iface_ctx)
            idef_name, _ = _extract_typing_and_conjugation(iface_ctx)
            ibody = _find_first(iface_ctx, "InterfaceBodyContext") or _find_first(iface_ctx, "UsageBodyContext")
            usage_domain = _extract_explicit_port_domain(ibody, source)
            idef_obj = ir.interface_defs.get(idef_name or "")
            eff_domain = usage_domain or (idef_obj.explicit_domain if idef_obj is not None else "")
            end_members = _find_all(iface_ctx, "InterfaceEndContext")
            if len(end_members) >= 2:
                src_u, src_p = _split_port_endpoint(_extract_dotted_segments(end_members[0]))
                tgt_u, tgt_p = _split_port_endpoint(_extract_dotted_segments(end_members[1]))
                sp_cat = _port_cat(src_u, src_p)
                tp_cat = _port_cat(tgt_u, tgt_p)
                isp = span_from_node(iface_ctx)
                ir.interfaces.append(
                    InterfaceEdge(
                        short_name=short_name or "",
                        usage_name=usage_name or short_name or "",
                        interface_def_name=idef_name or "",
                        source_unit=src_u,
                        source_port=src_p,
                        target_unit=tgt_u,
                        target_port=tgt_p,
                        kind="interface",
                        category=infer_interface_category(
                            idef_name or "",
                            sp_cat,
                            tp_cat,
                            explicit_domain=eff_domain,
                        ),
                        span=isp,
                    )
                )
                if usage_name:
                    ir.raw_identifiers.append(("interface", usage_name, isp))
                if short_name:
                    ir.raw_short_names.append(("interface", short_name, isp))

        for conn_ctx in _find_all(sys_body, "ConnectionUsageContext", stop_at=frozenset({"UsageBodyContext"})):
            short_name, usage_name = _extract_identification(conn_ctx)
            cdef_name, _ = _extract_typing_and_conjugation(conn_ctx)
            cbody = _find_first(conn_ctx, "UsageBodyContext")
            usage_domain = _extract_explicit_port_domain(cbody, source)
            cdef_obj = ir.interface_defs.get(cdef_name or "")
            eff_domain = usage_domain or (cdef_obj.explicit_domain if cdef_obj is not None else "")
            end_members = _find_all(conn_ctx, "ConnectorEndContext")
            if len(end_members) >= 2:
                src_u, src_p = _split_port_endpoint(_extract_dotted_segments(end_members[0]))
                tgt_u, tgt_p = _split_port_endpoint(_extract_dotted_segments(end_members[1]))
                sp_cat = _port_cat(src_u, src_p)
                tp_cat = _port_cat(tgt_u, tgt_p)
                csp = span_from_node(conn_ctx)
                ir.interfaces.append(
                    InterfaceEdge(
                        short_name=short_name or "",
                        usage_name=usage_name or short_name or "",
                        interface_def_name=cdef_name or "",
                        source_unit=src_u,
                        source_port=src_p,
                        target_unit=tgt_u,
                        target_port=tgt_p,
                        kind="connection",
                        category=infer_interface_category(
                            cdef_name or "",
                            sp_cat,
                            tp_cat,
                            explicit_domain=eff_domain,
                        ),
                        span=csp,
                    )
                )
                if usage_name:
                    ir.raw_identifiers.append(("connection", usage_name, csp))
                if short_name:
                    ir.raw_short_names.append(("connection", short_name, csp))

        # Flows (FlowUsageContext with FlowDeclarationContext / FlowEndContext)
        for flow_ctx in _find_all(sys_body, "FlowUsageContext", stop_at=frozenset({"UsageBodyContext"})):
            fdecl = _find_first(flow_ctx, "FlowDeclarationContext") or flow_ctx
            short_name, usage_name = _extract_identification(fdecl)
            payload_ctx = _find_first(fdecl, "PayloadFeatureContext")
            item_name = ""
            if payload_ctx is not None:
                qn = _find_first(payload_ctx, "QualifiedNameContext")
                if qn is not None:
                    item_name = _unquote_name(qn.getText().split("::")[-1])
            fends = _find_all(fdecl, "FlowEndContext")
            if len(fends) >= 2:
                s_u, s_p, s_f = _split_flow_endpoint(_extract_dotted_segments(fends[0]))
                t_u, t_p, t_f = _split_flow_endpoint(_extract_dotted_segments(fends[1]))
                fsp = span_from_node(flow_ctx)
                ir.flows.append(
                    FlowEdge(
                        short_name=short_name or "",
                        usage_name=usage_name or short_name or "",
                        item_name=item_name,
                        source_unit=s_u,
                        source_port=s_p,
                        source_feature=s_f,
                        target_unit=t_u,
                        target_port=t_p,
                        target_feature=t_f,
                        span=fsp,
                    )
                )
                if short_name:
                    ir.raw_short_names.append(("flow", short_name, fsp))

    # Pass D: Requirements, satisfy, verifications, and non-system part usages (e.g., `part uav : QuadrotorS500;`)
    req_by_def: dict[str, RequirementNode] = {}
    req_by_usage: dict[str, RequirementNode] = {}
    for _pkg_name, pbody in containers_to_scan:
        # Top-level part usages outside PartDefinitionContext (e.g. `part uav : QuadrotorS500;` in Requirements)
        for pu in _find_all(pbody, "PartUsageContext", stop_at=frozenset({"PartDefinitionContext", "PackageContext"})):
            _, uname = _extract_identification(pu)
            utype, _ = _extract_typing_and_conjugation(pu)
            if uname and utype:
                ir.system_usages[uname] = utype

        for rdef in _find_all(pbody, "RequirementDefinitionContext", stop_at=frozenset({"PackageContext"})):
            rshort, rname = _extract_identification(rdef)
            if not rname:
                continue
            rbody = _find_first(rdef, "RequirementBodyContext") or _find_first(rdef, "DefinitionBodyContext")
            rdoc = _extract_direct_doc(rbody, source)
            rmetas = _extract_body_metadata(rbody, source)
            jb = rmetas.get("JudgeBinding") or {}

            subj_name = ""
            subj_type = ""
            subj_ctx = _find_first(rbody, "SubjectUsageContext") if rbody is not None else None
            if subj_ctx is not None:
                _, sn = _extract_identification(subj_ctx)
                st, _ = _extract_typing_and_conjugation(subj_ctx)
                subj_name = sn or ""
                subj_type = st or ""

            metric_attr_name: str | None = None
            metric_attr_type = "Real"
            if rbody is not None:
                for au in _find_all(rbody, "AttributeUsageContext", stop_at=frozenset({"MetadataUsageContext", "MetadataFeatureContext"})):
                    _, aname = _extract_identification(au)
                    atype, _ = _extract_typing_and_conjugation(au)
                    if aname:
                        metric_attr_name = aname
                        metric_attr_type = atype or "Real"
                        break

            constraint_expr: str | None = None
            rc = _find_first(rbody, "RequirementConstraintMemberContext") if rbody is not None else None
            if rc is not None:
                expr_node = _find_first(rc, "OwnedExpressionContext")
                esp = span_from_node(expr_node) if expr_node is not None else None
                if esp is not None:
                    constraint_expr = esp.slice_text(source).strip()

            rsp = span_from_node(rdef)
            rnode = RequirementNode(
                short_name=rshort or rname,
                def_name=rname,
                doc=rdoc,
                subject_name=subj_name,
                subject_type=subj_type,
                metric_attr_name=metric_attr_name,
                metric_attr_type=metric_attr_type,
                constraint_expr=constraint_expr,
                judge_metric_key=str(jb.get("metricKey", "")),
                judge_unit_scale=_safe_float(jb.get("unitScale", 1.0), default=1.0) if "unitScale" in jb else 1.0,
                auto_verifiable=_safe_bool(jb.get("autoVerifiable", True), default=True) if "autoVerifiable" in jb else True,
                span=rsp,
            )
            ir.requirements.append(rnode)
            req_by_def[rname] = rnode
            if rshort:
                ir.raw_short_names.append(("requirement", rshort, rsp))
            ir.raw_identifiers.append(("requirement_def", rname, rsp))

        for ruse in _find_all(pbody, "RequirementUsageContext", stop_at=frozenset({"PackageContext", "RequirementDefinitionContext"})):
            _, runame = _extract_identification(ruse)
            rdef_name, _ = _extract_typing_and_conjugation(ruse)
            if runame and rdef_name and rdef_name in req_by_def:
                rn = req_by_def[rdef_name]
                rn.usage_name = runame
                rn.usage_span = span_from_node(ruse)
                req_by_usage[runame] = rn

        for sat in _find_all(pbody, "SatisfyRequirementUsageContext", stop_at=frozenset({"PackageContext"})):
            qns = _find_all(sat, "QualifiedNameContext")
            if len(qns) >= 2:
                req_ref = _unquote_name(qns[0].getText().split("::")[-1])
                subj_ref = _unquote_name(qns[1].getText().split("::")[-1])
                ssp = span_from_node(sat)
                ir.raw_satisfy_refs.append((req_ref, subj_ref, ssp))
                if req_ref in req_by_usage and subj_ref not in req_by_usage[req_ref].satisfied_by:
                    req_by_usage[req_ref].satisfied_by.append(subj_ref)

        for vdef in _find_all(pbody, "VerificationCaseDefinitionContext", stop_at=frozenset({"PackageContext"})):
            _, vname = _extract_identification(vdef)
            if not vname:
                continue
            vbody = _find_first(vdef, "CaseBodyContext") or _find_first(vdef, "DefinitionBodyContext")
            v_subj_name = ""
            v_subj_type = ""
            subj_ctx = _find_first(vbody, "SubjectUsageContext") if vbody is not None else None
            if subj_ctx is not None:
                _, sn = _extract_identification(subj_ctx)
                st, _ = _extract_typing_and_conjugation(subj_ctx)
                v_subj_name = sn or ""
                v_subj_type = st or ""

            v_reqs: list[str] = []
            if vbody is not None:
                for rv in _find_all(vbody, "RequirementVerificationUsageContext"):
                    qn = _find_first(rv, "QualifiedNameContext")
                    if qn is not None:
                        rref = _unquote_name(qn.getText().split("::")[-1])
                        v_reqs.append(rref)
                        ir.raw_verify_refs.append((vname, rref, span_from_node(rv)))
                        if rref in req_by_usage and vname not in req_by_usage[rref].verified_by:
                            req_by_usage[rref].verified_by.append(vname)

            ir.verifications.append(
                VerificationNode(
                    def_name=vname,
                    subject_name=v_subj_name,
                    subject_type=v_subj_type,
                    verified_reqs=v_reqs,
                    span=span_from_node(vdef),
                )
            )
            ir.raw_identifiers.append(("verification_def", vname, span_from_node(vdef)))

    return ir


__all__ = ["V15_NON_SUBSET_CONTEXTS", "extract_generic_ir"]
