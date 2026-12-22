"""Lossless ANTLR parse-tree extractor (ParseResult -> VehicleModelIR + full SourceSpan/value_span).

Also provides a restricted AST evaluator for derived expressions (e.g. ``0.5 * wheelMass * radius ** 2``)
and detects non-subset SysML v2 constructs to flag ``readonly_non_subset`` mode cleanly.
"""

from __future__ import annotations

import ast
import math
from typing import Any

from .ir import (
    CHASSIS_DEFAULTS,
    DEFAULT_WHEEL_INERTIA_EXPR,
    SLIDER_DEFAULTS,
    SWING_ARM_DEFAULTS,
    WHEEL_DEFAULTS,
    ChassisIR,
    ConnectionIR,
    CustomPartIR,
    MechanismIR,
    PayloadIR,
    RequirementIR,
    ScalarAttrSpan,
    SolverIR,
    TerrainIR,
    VehicleModelIR,
    VerificationIR,
    WheelGroupIR,
)
from .parser import ParseResult, SourceSpan, extract_value_span, parse_sysml, span_from_node

# Supported V14 library types
SUPPORTED_PART_DEFS = frozenset({"Chassis", "Payload", "Wheel", "SwingArm", "Slider", "ClimbingVehicle"})
SUPPORTED_CONN_DEFS = frozenset({"RevoluteJoint", "PrismaticJoint", "FixedJoint"})

# ANTLR context names that represent valid SysML v2 outside the V14 writable subset.
NON_SUBSET_CONTEXTS = frozenset({
    "StateDefinitionContext",
    "StateUsageContext",
    "TransitionUsageContext",
    "ActionDefinitionContext",
    "ActionUsageContext",
    "AllocationDefinitionContext",
    "AllocationUsageContext",
    "InterfaceDefinitionContext",
    "InterfaceUsageContext",
    "FlowConnectionUsageContext",
    "SuccessionFlowConnectionUsageContext",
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
    "ItemDefinitionContext",
})


class ExpressionEvalError(ValueError):
    """Raised when a derived SysML expression is unsafe or cannot be evaluated."""


def safe_eval_expr(expr: str, env: dict[str, float]) -> float:
    """Safely evaluate a restricted arithmetic expression using Python's AST.

    Allowed nodes: numeric literals, variable lookups in *env*, unary +/-, binary +, -, *, /, ** (^).
    """
    if not isinstance(expr, str) or not expr.strip():
        raise ExpressionEvalError("表达式为空。")
    # Map SysML '^' exponentiation operator to Python '**'
    normalized = expr.replace("^", "**")
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError as exc:
        raise ExpressionEvalError(f"派生表达式语法无效：{expr!r} ({exc})") from exc

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if type(node.value) in (int, float):
                val = float(node.value)
                if not math.isfinite(val):
                    raise ExpressionEvalError(f"非有限常数：{node.value!r}")
                return val
            raise ExpressionEvalError(f"不允许非数值常量：{node.value!r}")
        if isinstance(node, ast.Name):
            if node.id not in env:
                raise ExpressionEvalError(f"派生表达式引用了未知变量：{node.id!r}")
            val = float(env[node.id])
            if not math.isfinite(val):
                raise ExpressionEvalError(f"变量 {node.id!r} 非有限数值。")
            return val
        if isinstance(node, ast.UnaryOp):
            operand = _eval(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +operand
            if isinstance(node.op, ast.USub):
                return -operand
            raise ExpressionEvalError(f"不允许的一元运算符：{type(node.op).__name__}")
        if isinstance(node, ast.BinOp):
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Add):
                out = left + right
            elif isinstance(node.op, ast.Sub):
                out = left - right
            elif isinstance(node.op, ast.Mult):
                out = left * right
            elif isinstance(node.op, ast.Div):
                if right == 0.0:
                    raise ExpressionEvalError("派生表达式发生除零。")
                out = left / right
            elif isinstance(node.op, ast.Pow):
                if abs(right) > 100.0:
                    raise ExpressionEvalError(f"派生表达式指数过大：{right}")
                out = left ** right
            else:
                raise ExpressionEvalError(f"不允许的二元运算符：{type(node.op).__name__}")
            if not math.isfinite(out):
                raise ExpressionEvalError(f"派生表达式结果非有限：{expr!r}")
            return out
        raise ExpressionEvalError(f"派生表达式包含受禁语法节点：{type(node).__name__}")

    return _eval(tree)


def _children(node: Any) -> list[Any]:
    if not hasattr(node, "getChildCount"):
        return []
    return [node.getChild(i) for i in range(node.getChildCount())]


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


_DECL_STOP = frozenset({"UsageBodyContext", "DefinitionBodyContext", "MetadataBodyContext"})


def _extract_identification(node: Any) -> tuple[str | None, str | None]:
    """Return ``(short_name, name)`` from a declaration context containing ``IdentificationContext``."""
    ident = _find_first(node, "IdentificationContext", stop_at=_DECL_STOP)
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


def _extract_typing(decl_node: Any) -> str | None:
    """Return the type name from a ``FeatureSpecializationPartContext`` / ``TypingsContext``."""
    ft = _find_first(decl_node, "FeatureTypingContext", stop_at=_DECL_STOP) or _find_first(decl_node, "OwnedFeatureTypingContext", stop_at=_DECL_STOP)
    if ft is None:
        tb = _find_first(decl_node, "TypedByContext", stop_at=_DECL_STOP)
        if tb is None:
            return None
        qn = _find_first(tb, "QualifiedNameContext")
    else:
        qn = _find_first(ft, "QualifiedNameContext")
    if qn is None:
        return None
    raw = qn.getText()
    return _unquote_name(raw.split("::")[-1])


def _extract_redefines_target(node: Any) -> str | None:
    redef = _find_first(node, "OwnedRedefinitionContext", stop_at=_DECL_STOP)
    if redef is None:
        return None
    qn = _find_first(redef, "QualifiedNameContext")
    if qn is None:
        return None
    return _unquote_name(qn.getText().split("::")[-1])


def _extract_doc_text(doc_ctx: Any, source: str) -> str:
    """Extract clean comment body from ``DocumentationContext`` (``doc /* ... */``)."""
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
    """Parse a SysML literal / sequence / expression RHS string into a Python value (or expression string)."""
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
    # Integer literal (exact int without '.', 'e', 'E')
    try:
        if "." not in t and "e" not in t and "E" not in t:
            return int(t)
    except ValueError:
        pass
    # Real literal
    try:
        val = float(t)
        if math.isfinite(val):
            return val
    except ValueError:
        pass
    # Keep symbolic expression string (e.g. "0.5 * wheelMass * radius ** 2")
    return t


def _extract_metadata_features(body_ctx: Any, source: str) -> list[tuple[str, dict[str, Any], SourceSpan | None]]:
    """Return ``[(meta_type, {attr: val}, span), ...]`` for direct metadata features in *body_ctx*."""
    if body_ctx is None:
        return []
    stop = frozenset({
        "PartUsageContext", "PartDefinitionContext", "AttributeUsageContext",
        "DefaultReferenceUsageContext", "ConnectionUsageContext",
        "RequirementDefinitionContext", "PackageContext",
    })
    metas = _find_all(body_ctx, "MetadataFeatureContext", stop_at=stop)
    result: list[tuple[str, dict[str, Any], SourceSpan | None]] = []
    for mf in metas:
        decl = _find_first(mf, "MetadataFeatureDeclarationContext")
        if decl is None:
            continue
        qn = _find_first(decl, "QualifiedNameContext")
        meta_type = _unquote_name(qn.getText().split("::")[-1]) if qn is not None else ""
        attrs: dict[str, Any] = {}
        body = _find_first(mf, "MetadataBodyContext")
        if body is not None:
            for feat in _find_all(body, "MetadataBodyFeatureContext"):
                # Feature name is the first OwnedRedefinitionContext / QualifiedNameContext
                redef = _find_first(feat, "OwnedRedefinitionContext")
                fqn = _find_first(redef, "QualifiedNameContext") if redef is not None else _find_first(feat, "QualifiedNameContext")
                if fqn is None:
                    continue
                fname = _unquote_name(fqn.getText().split("::")[-1])
                fv = _find_first(feat, "FeatureValueContext")
                vsp = extract_value_span(fv)
                if vsp is not None:
                    attrs[fname] = _parse_literal_value(vsp.slice_text(source))
        result.append((meta_type, attrs, span_from_node(mf)))
    return result


def _extract_direct_docs(body_ctx: Any, source: str) -> list[tuple[str, SourceSpan | None]]:
    if body_ctx is None:
        return []
    stop = frozenset({
        "PackageContext", "PartDefinitionContext", "PartUsageContext",
        "ConnectionDefinitionContext", "ConnectionUsageContext",
        "AttributeUsageContext", "DefaultReferenceUsageContext",
        "RequirementDefinitionContext", "RequirementUsageContext",
        "VerificationCaseDefinitionContext", "MetadataDefinitionContext",
    })
    docs = _find_all(body_ctx, "DocumentationContext", stop_at=stop)
    return [(_extract_doc_text(d, source), span_from_node(d)) for d in docs]


def _extract_attr_assignments(
    body_ctx: Any,
    source: str,
) -> tuple[dict[str, Any], dict[str, ScalarAttrSpan], dict[str, str], dict[str, str]]:
    """Extract attribute/redefinition assignments directly inside *body_ctx*.

    Returns ``(values, spans, locked_attrs, raw_exprs)``.
    """
    values: dict[str, Any] = {}
    spans: dict[str, ScalarAttrSpan] = {}
    locked_attrs: dict[str, str] = {}
    raw_exprs: dict[str, str] = {}
    if body_ctx is None:
        return values, spans, locked_attrs, raw_exprs

    stop = frozenset({
        "PartUsageContext", "PartDefinitionContext", "ConnectionUsageContext",
        "MetadataFeatureContext", "RequirementDefinitionContext", "PackageContext",
    })
    attr_nodes = (
        _find_all(body_ctx, "AttributeUsageContext", stop_at=stop)
        + _find_all(body_ctx, "DefaultReferenceUsageContext", stop_at=stop)
    )
    # Sort by source offset so parsing order matches source order
    attr_nodes.sort(key=lambda n: n.start.start if getattr(n, "start", None) else 0)

    for node in attr_nodes:
        # Determine attribute name (either `:>> name` redefinition or `attribute name`)
        name = _extract_redefines_target(node)
        if not name:
            _, ident_name = _extract_identification(node)
            name = ident_name
        if not name:
            continue

        fv = _find_first(node, "FeatureValueContext", stop_at=_DECL_STOP)
        vsp = extract_value_span(fv)
        val_text = vsp.slice_text(source).strip() if vsp is not None else None
        if val_text is not None:
            parsed = _parse_literal_value(val_text)
            values[name] = parsed
            if isinstance(parsed, str) and not (val_text.startswith('"') and val_text.endswith('"')):
                raw_exprs[name] = val_text

        # Check inline metadata (e.g. `{ @Locked { source = "user"; } }`)
        ubody = _find_first(node, "UsageBodyContext")
        lock_src: str | None = None
        for mtype, mattrs, _ in _extract_metadata_features(ubody, source):
            if mtype == "Locked":
                lock_src = str(mattrs.get("source", "user"))
                locked_attrs[name] = lock_src

        spans[name] = ScalarAttrSpan(
            attr_span=span_from_node(node),
            value_span=vsp,
            locked=lock_src is not None,
            lock_source=lock_src,
        )
    return values, spans, locked_attrs, raw_exprs


def _parse_members_list(raw: Any) -> list[str]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def extract_ir(parsed: ParseResult | str) -> VehicleModelIR:
    """Extract a lossless ``VehicleModelIR`` with full ``SourceSpan`` & ``value_span`` from parsed SysML."""
    if isinstance(parsed, str):
        parsed = parse_sysml(parsed)
    tree = parsed.tree
    source = parsed.source

    # 1. Detect non-subset constructs anywhere in the parse tree
    non_subset_reasons: list[str] = []
    seen_non_subset: set[str] = set()

    def _scan_non_subset(node: Any) -> None:
        cname = type(node).__name__
        if cname in NON_SUBSET_CONTEXTS and cname not in seen_non_subset:
            seen_non_subset.add(cname)
            sp = span_from_node(node)
            loc = f"L{sp.start_line}" if sp else "?"
            non_subset_reasons.append(f"包含超出 V14 可写子集的语法结构：{cname} ({loc})")
        for ch in _children(node):
            _scan_non_subset(ch)

    _scan_non_subset(tree)

    # 2. Locate root package
    top_packages = _find_all(tree, "PackageContext", stop_at=frozenset({"PackageContext"}))
    if not top_packages:
        return VehicleModelIR(
            package_name="Unnamed",
            doc="",
            mode="readonly_non_subset",
            non_subset_reasons=["未找到顶层 package 声明。"],
        )
    root_pkg = top_packages[0]
    _, root_name = _extract_identification(root_pkg)
    root_body = _find_first(root_pkg, "PackageBodyContext")
    root_docs = _extract_direct_docs(root_body, source)
    root_doc_text = root_docs[0][0] if root_docs else ""

    ir = VehicleModelIR(
        package_name=root_name or "Unnamed",
        doc=root_doc_text,
        mode="readonly_non_subset" if non_subset_reasons else "v14_subset",
        non_subset_reasons=non_subset_reasons,
    )
    root_span = span_from_node(root_pkg)
    if root_span:
        ir.package_spans["root"] = root_span
    for dtxt, dsp in root_docs:
        ir.raw_all_docs.append((f"package:{ir.package_name}", dtxt, dsp))

    # Map direct child packages by name
    sub_packages: dict[str, Any] = {}
    for pkg in _find_all(root_body, "PackageContext", stop_at=frozenset({"PackageContext"})):
        _, pname = _extract_identification(pkg)
        if pname:
            sub_packages[pname] = pkg
            sp = span_from_node(pkg)
            if sp:
                ir.package_spans[pname] = sp

    # 3. Parse Library (definitions, default formulas, declared ports)
    lib_attr_defaults: dict[str, dict[str, Any]] = {}
    lib_attr_exprs: dict[str, dict[str, str]] = {}

    def _index_definitions(container: Any) -> None:
        if container is None:
            return
        for pd in _find_all(container, "PortDefinitionContext"):
            _, name = _extract_identification(pd)
            if name:
                ir.raw_defined_types.add(name)
                sp = span_from_node(pd)
                if sp:
                    ir.definition_spans[name] = sp
        for md in _find_all(container, "MetadataDefinitionContext"):
            _, name = _extract_identification(md)
            if name:
                ir.raw_defined_types.add(name)
                sp = span_from_node(md)
                if sp:
                    ir.definition_spans[name] = sp
        for cd in _find_all(container, "ConnectionDefinitionContext"):
            _, name = _extract_identification(cd)
            if name:
                ir.raw_defined_types.add(name)
                sp = span_from_node(cd)
                if sp:
                    ir.definition_spans[name] = sp
                if name not in SUPPORTED_CONN_DEFS:
                    ir.non_subset_reasons.append(f"自定义连接定义 {name!r} 超出 V14 标准连接库。")
        for part_def in _find_all(container, "PartDefinitionContext"):
            _, name = _extract_identification(part_def)
            if not name:
                continue
            ir.raw_defined_types.add(name)
            sp = span_from_node(part_def)
            if sp:
                ir.definition_spans[name] = sp
            body = _find_first(part_def, "DefinitionBodyContext")
            ports: set[str] = set()
            port_order: list[str] = []
            for pu in _find_all(body, "PortUsageContext", stop_at=frozenset({"PartUsageContext", "PartDefinitionContext"})):
                _, pname = _extract_identification(pu)
                if pname:
                    ports.add(pname)
                    if pname not in port_order:
                        port_order.append(pname)
            ir.raw_type_ports[name] = ports
            if name == "Chassis":
                ir.chassis.ports = port_order
            vals, _, _, exprs = _extract_attr_assignments(body, source)
            lib_attr_defaults[name] = vals
            lib_attr_exprs[name] = exprs
            for aname, aexpr in exprs.items():
                ir.raw_expressions[f"Library.{name}.{aname}"] = aexpr
            if name not in SUPPORTED_PART_DEFS:
                ir.non_subset_reasons.append(f"自定义部件定义 {name!r} 超出 V14 标准零件库。")

    lib_pkg = sub_packages.get("Library")
    if lib_pkg is not None:
        _index_definitions(_find_first(lib_pkg, "PackageBodyContext"))
    # Also scan root body for flat/hand-written definitions outside Library
    _index_definitions(root_body)
    if ir.non_subset_reasons:
        ir.mode = "readonly_non_subset"

    # 4. Parse Environment package
    env_pkg = sub_packages.get("Environment")
    if env_pkg is not None:
        env_body = _find_first(env_pkg, "PackageBodyContext")
        ev, espans, elocked, eexprs = _extract_attr_assignments(env_body, source)
        for aname, aexpr in eexprs.items():
            ir.raw_expressions[f"Environment.{aname}"] = aexpr
        for dtxt, dsp in _extract_direct_docs(env_body, source):
            ir.raw_all_docs.append(("Environment", dtxt, dsp))

        def _opt_float(k: str) -> float | None:
            return float(ev[k]) if k in ev and isinstance(ev[k], (int, float)) and not isinstance(ev[k], bool) else None

        def _opt_int(k: str) -> int | None:
            return int(ev[k]) if k in ev and isinstance(ev[k], int) and not isinstance(ev[k], bool) else None

        def _opt_seq(k: str) -> list[float] | None:
            return [float(x) for x in ev[k]] if k in ev and isinstance(ev[k], list) else None

        ir.terrain = TerrainIR(
            gravity=float(ev["gravity"]) if "gravity" in ev and isinstance(ev["gravity"], (int, float)) else 9.81,
            terrain_type=str(ev["terrainType"]) if "terrainType" in ev else "平地",
            step_count=_opt_int("stepCount"),
            step_rise=_opt_float("stepRise"),
            step_run=_opt_float("stepRun"),
            step_drop=_opt_float("stepDrop"),
            first_riser_x=_opt_float("firstRiserX"),
            first_drop_x=_opt_float("firstDropX"),
            landing_run=_opt_float("landingRun"),
            rises=_opt_seq("rises"),
            drops=_opt_seq("drops"),
            gaps=_opt_seq("gaps"),
            up_rises=_opt_seq("upRises"),
            up_gaps=_opt_seq("upGaps"),
            down_drops=_opt_seq("downDrops"),
            down_gaps=_opt_seq("downGaps"),
            faces=_opt_seq("faces"),
            levels=_opt_seq("levels"),
            flat_z=_opt_float("flatZ"),
            last_rise_19=_opt_float("lastRise19"),
            last_rise_20=_opt_float("lastRise20"),
            gap_19=_opt_float("gap19"),
            gap_20=_opt_float("gap20"),
            down_entry_x=_opt_float("downEntryX"),
            locked_attrs=elocked,
            span=span_from_node(env_pkg),
            attr_spans=espans,
        )

    # 5. Parse Solver package
    solver_pkg = sub_packages.get("Solver")
    if solver_pkg is not None:
        s_body = _find_first(solver_pkg, "PackageBodyContext")
        sv, sspans, slocked, sexprs = _extract_attr_assignments(s_body, source)
        for aname, aexpr in sexprs.items():
            ir.raw_expressions[f"Solver.{aname}"] = aexpr
        for dtxt, dsp in _extract_direct_docs(s_body, source):
            ir.raw_all_docs.append(("Solver", dtxt, dsp))
        ir.solver = SolverIR(
            solver_name=str(sv.get("solverName", "DASSL")),
            stop_time=float(sv["stopTime"]) if "stopTime" in sv and isinstance(sv["stopTime"], (int, float)) else 60.0,
            output_interval=float(sv["outputInterval"]) if "outputInterval" in sv and isinstance(sv["outputInterval"], (int, float)) else 0.01,
            max_step=float(sv["maxStep"]) if "maxStep" in sv and isinstance(sv["maxStep"], (int, float)) else 0.001,
            tolerance=float(sv["tolerance"]) if "tolerance" in sv and isinstance(sv["tolerance"], (int, float)) else 1e-6,
            locked_attrs=slocked,
            span=span_from_node(solver_pkg),
            attr_spans=sspans,
        )

    # 6. Parse Vehicle package (ClimbingVehicle parts & connections)
    veh_pkg = sub_packages.get("Vehicle")
    veh_container = _find_first(veh_pkg, "PackageBodyContext") if veh_pkg is not None else root_body
    vehicle_def = None
    for pd in _find_all(veh_container, "PartDefinitionContext"):
        _, pname = _extract_identification(pd)
        if pname == "ClimbingVehicle":
            vehicle_def = pd
            break
    if vehicle_def is None:
        all_pds = _find_all(veh_container, "PartDefinitionContext")
        if all_pds:
            vehicle_def = all_pds[0]

    seen_part_ids: set[str] = set()
    seen_short_names: set[str] = set()
    conn_mount_map: dict[str, str] = {}  # child_part -> parent_part

    if vehicle_def is not None:
        vbody = _find_first(vehicle_def, "DefinitionBodyContext")
        for mtype, mattrs, _ in _extract_metadata_features(vbody, source):
            if mtype == "BackendHint" and "backend" in mattrs:
                ir.backend_hint = str(mattrs["backend"])

        # First parse connections so we know exact mount parent for every wheel/mechanism
        conns_raw = _find_all(vbody, "ConnectionUsageContext", stop_at=frozenset({"PartUsageContext"}))
        for cnode in conns_raw:
            cshort, cname = _extract_identification(cnode)
            ctype = _extract_typing(cnode) or ""
            ends: list[tuple[str, str]] = []
            for end_ctx in _find_all(cnode, "ConnectorEndContext"):
                ref = _find_first(end_ctx, "OwnedReferenceSubsettingContext")
                if ref is not None:
                    raw_ref = ref.getText().strip()
                    if "." in raw_ref:
                        p_part, p_port = raw_ref.split(".", 1)
                        ends.append((_unquote_name(p_part), _unquote_name(p_port)))
                    else:
                        ends.append((_unquote_name(raw_ref), ""))
            src_part, src_port = ends[0] if len(ends) >= 1 else ("", "")
            tgt_part, tgt_port = ends[1] if len(ends) >= 2 else ("", "")
            cbody = _find_first(cnode, "UsageBodyContext")
            merged_members: list[str] = []
            eq_note: str | None = None
            for mtype, mattrs, _ in _extract_metadata_features(cbody, source):
                if mtype == "Equivalent":
                    merged_members = _parse_members_list(mattrs.get("members"))
                    if "note" in mattrs:
                        eq_note = str(mattrs["note"])
            if not merged_members and cshort:
                merged_members = [cshort]
            if cshort:
                if cshort in seen_short_names:
                    ir.raw_duplicate_short_names.append(cshort)
                seen_short_names.add(cshort)
            if cname:
                if cname in seen_part_ids:
                    ir.raw_duplicate_ids.append(cname)
                seen_part_ids.add(cname)
            ir.connections.append(
                ConnectionIR(
                    short_name=cshort or "",
                    id=cname or "",
                    joint_type=ctype,
                    source_part=src_part,
                    source_port=src_port,
                    target_part=tgt_part,
                    target_port=tgt_port,
                    merged_members=merged_members,
                    equivalent_note=eq_note,
                    span=span_from_node(cnode),
                )
            )
            if tgt_part and src_part:
                conn_mount_map[tgt_part] = src_part

        # Next parse all direct part usages in ClimbingVehicle
        part_nodes = _find_all(vbody, "PartUsageContext", stop_at=frozenset({"PartUsageContext"}))
        for pnode in part_nodes:
            pshort, pid = _extract_identification(pnode)
            ptype = _extract_typing(pnode) or ""
            pspan = span_from_node(pnode)
            pbody = _find_first(pnode, "UsageBodyContext")
            pdocs = _extract_direct_docs(pbody, source)
            pdoc = pdocs[0][0] if pdocs else ""
            for dtxt, dsp in pdocs:
                ir.raw_all_docs.append((f"part:{pid or pshort}", dtxt, dsp))

            if pid:
                ir.raw_part_types[pid] = ptype
                if pid in seen_part_ids:
                    ir.raw_duplicate_ids.append(pid)
                seen_part_ids.add(pid)
            if pshort:
                if pshort in seen_short_names:
                    ir.raw_duplicate_short_names.append(pshort)
                seen_short_names.add(pshort)

            vals, aspans, locked, raw_exprs = _extract_attr_assignments(pbody, source)
            for aname, aexpr in raw_exprs.items():
                ir.raw_expressions[f"{pid}.{aname}"] = aexpr

            metas = _extract_metadata_features(pbody, source)
            eq_members: list[str] = [pshort] if pshort else []
            eq_count = 1
            eq_note = ""
            for mtype, mattrs, _ in metas:
                if mtype == "Equivalent":
                    parsed_m = _parse_members_list(mattrs.get("members"))
                    if parsed_m:
                        eq_members = parsed_m
                    if "count" in mattrs and isinstance(mattrs["count"], int):
                        eq_count = int(mattrs["count"])
                    if "note" in mattrs:
                        eq_note = str(mattrs["note"])

            if ptype == "Chassis":
                missing: list[str] = []
                for req_k in ("bodyMass", "pitchInertia", "initialBodyZ"):
                    if req_k not in vals:
                        missing.append(req_k)
                if missing:
                    ir.raw_missing_required[pid or "chassis"] = missing
                ir.chassis = ChassisIR(
                    short_name=pshort or "P1",
                    id=pid or "chassis",
                    zh_name=pdoc or "车架总成",
                    body_mass=float(vals.get("bodyMass", 0.0)),
                    pitch_inertia=float(vals.get("pitchInertia", 0.0)),
                    initial_body_x=float(vals.get("initialBodyX", CHASSIS_DEFAULTS["initialBodyX"])),
                    initial_body_z=float(vals.get("initialBodyZ", 0.0)),
                    initial_pitch=float(vals.get("initialPitch", CHASSIS_DEFAULTS["initialPitch"])),
                    initial_vx=float(vals.get("initialVx", CHASSIS_DEFAULTS["initialVx"])),
                    initial_vz=float(vals.get("initialVz", CHASSIS_DEFAULTS["initialVz"])),
                    initial_pitch_rate=float(vals.get("initialPitchRate", CHASSIS_DEFAULTS["initialPitchRate"])),
                    body_damping=float(vals.get("bodyDamping", CHASSIS_DEFAULTS["bodyDamping"])),
                    pitch_damping=float(vals.get("pitchDamping", CHASSIS_DEFAULTS["pitchDamping"])),
                    speed_target=float(vals["speedTarget"]) if "speedTarget" in vals and isinstance(vals["speedTarget"], (int, float)) else None,
                    speed_scale=float(vals["speedScale"]) if "speedScale" in vals and isinstance(vals["speedScale"], (int, float)) else None,
                    ports=list(ir.chassis.ports),
                    locked_attrs=locked,
                    span=pspan,
                    attr_spans=aspans,
                )
            elif ptype == "Payload":
                if (pid or "payload") not in conn_mount_map:
                    ir.raw_unconnected_parts.append(pid or "payload")
                ir.payload = PayloadIR(
                    short_name=pshort or "P2",
                    id=pid or "payload",
                    zh_name=pdoc or "任务载荷",
                    equivalent_note=eq_note or "已并入车身质量",
                    equivalent_members=eq_members,
                    equivalent_count=eq_count,
                    span=pspan,
                )
            elif ptype == "Wheel":
                if (pid or "") not in conn_mount_map:
                    ir.raw_unconnected_parts.append(pid or pshort or "wheel")
                missing = [k for k in ("radius",) if k not in vals]
                if missing:
                    ir.raw_missing_required[pid or pshort or "wheel"] = missing
                radius = float(vals.get("radius", 0.0))
                wheel_mass = float(vals.get("wheelMass", WHEEL_DEFAULTS["wheelMass"]))
                inertia_expr = lib_attr_exprs.get("Wheel", {}).get("wheelInertia", DEFAULT_WHEEL_INERTIA_EXPR)
                if "wheelInertia" in vals:
                    raw_wi = vals["wheelInertia"]
                    if isinstance(raw_wi, (int, float)) and not isinstance(raw_wi, bool):
                        wheel_inertia = float(raw_wi)
                        overridden = True
                    elif isinstance(raw_wi, str):
                        wheel_inertia = safe_eval_expr(raw_wi, {"wheelMass": wheel_mass, "radius": radius})
                        inertia_expr = raw_wi
                        overridden = False
                    else:
                        wheel_inertia = 0.0
                        overridden = True
                else:
                    overridden = False
                    try:
                        wheel_inertia = safe_eval_expr(inertia_expr, {"wheelMass": wheel_mass, "radius": radius})
                    except ExpressionEvalError:
                        wheel_inertia = 0.5 * wheel_mass * (radius ** 2)

                driven_val = vals.get("driven", WHEEL_DEFAULTS["driven"])
                driven = bool(driven_val) if isinstance(driven_val, bool) else True
                ir.wheels.append(
                    WheelGroupIR(
                        short_name=pshort or "",
                        id=pid or "",
                        zh_name=pdoc or (pid or ""),
                        mount=conn_mount_map.get(pid or "", "chassis"),
                        dx=float(vals.get("dx", WHEEL_DEFAULTS["dx"])),
                        dz=float(vals.get("dz", WHEEL_DEFAULTS["dz"])),
                        radius=radius,
                        wheel_mass=wheel_mass,
                        wheel_inertia=wheel_inertia,
                        wheel_inertia_expr=inertia_expr,
                        wheel_inertia_overridden=overridden,
                        driven=driven,
                        torque_limit=float(vals.get("torqueLimit", WHEEL_DEFAULTS["torqueLimit"])),
                        bearing_damping=float(vals.get("bearingDamping", WHEEL_DEFAULTS["bearingDamping"])),
                        initial_rel_omega=float(vals.get("initialRelOmega", WHEEL_DEFAULTS["initialRelOmega"])),
                        contact_k=float(vals.get("contactK", WHEEL_DEFAULTS["contactK"])),
                        contact_c=float(vals.get("contactC", WHEEL_DEFAULTS["contactC"])),
                        friction_mu=float(vals.get("frictionMu", WHEEL_DEFAULTS["frictionMu"])),
                        slip_scale=float(vals.get("slipScale", WHEEL_DEFAULTS["slipScale"])),
                        equivalent_count=eq_count,
                        equivalent_members=eq_members,
                        equivalent_note=eq_note,
                        role=str(vals.get("role", WHEEL_DEFAULTS["role"])),
                        locked_attrs=locked,
                        span=pspan,
                        attr_spans=aspans,
                    )
                )
            elif ptype == "SwingArm":
                if (pid or "") not in conn_mount_map:
                    ir.raw_unconnected_parts.append(pid or pshort or "swingarm")
                missing = [k for k in ("armDx", "phiMinDeg", "phiMaxDeg", "maxTorque", "maxOmega") if k not in vals]
                if missing:
                    ir.raw_missing_required[pid or pshort or "swingarm"] = missing
                arm_dx = float(vals.get("armDx", 0.0))
                arm_dz = float(vals.get("armDz", SWING_ARM_DEFAULTS["armDz"]))
                cm_dx_expr = lib_attr_exprs.get("SwingArm", {}).get("armCmDx", "0.5 * armDx")
                cm_dz_expr = lib_attr_exprs.get("SwingArm", {}).get("armCmDz", "0.5 * armDz")
                if "armCmDx" in vals and isinstance(vals["armCmDx"], (int, float)):
                    arm_cm_dx = float(vals["armCmDx"])
                    arm_cm_dx_overridden = True
                else:
                    arm_cm_dx_overridden = False
                    try:
                        arm_cm_dx = safe_eval_expr(cm_dx_expr, {"armDx": arm_dx, "armDz": arm_dz})
                    except ExpressionEvalError:
                        arm_cm_dx = 0.5 * arm_dx
                if "armCmDz" in vals and isinstance(vals["armCmDz"], (int, float)):
                    arm_cm_dz = float(vals["armCmDz"])
                    arm_cm_dz_overridden = True
                else:
                    arm_cm_dz_overridden = False
                    try:
                        arm_cm_dz = safe_eval_expr(cm_dz_expr, {"armDx": arm_dx, "armDz": arm_dz})
                    except ExpressionEvalError:
                        arm_cm_dz = 0.5 * arm_dz

                ir.mechanisms.append(
                    MechanismIR(
                        short_name=pshort or "",
                        id=pid or "",
                        zh_name=pdoc or (pid or ""),
                        kind="SwingArm",
                        mount=conn_mount_map.get(pid or "", "chassis"),
                        dx=float(vals.get("dx", SWING_ARM_DEFAULTS["dx"])),
                        dz=float(vals.get("dz", SWING_ARM_DEFAULTS["dz"])),
                        arm_dx=arm_dx,
                        arm_dz=arm_dz,
                        phi_min_deg=float(vals.get("phiMinDeg", 0.0)),
                        phi_max_deg=float(vals.get("phiMaxDeg", 0.0)),
                        phi_init_deg=float(vals.get("phiInitDeg", SWING_ARM_DEFAULTS["phiInitDeg"])),
                        w_init=float(vals.get("wInit", SWING_ARM_DEFAULTS["wInit"])),
                        arm_mass=float(vals.get("armMass", SWING_ARM_DEFAULTS["armMass"])),
                        arm_inertia=float(vals.get("armInertia", SWING_ARM_DEFAULTS["armInertia"])),
                        arm_cm_dx=arm_cm_dx,
                        arm_cm_dz=arm_cm_dz,
                        arm_cm_dx_overridden=arm_cm_dx_overridden,
                        arm_cm_dz_overridden=arm_cm_dz_overridden,
                        max_torque=float(vals.get("maxTorque", 0.0)),
                        max_omega=float(vals.get("maxOmega", 0.0)),
                        kp=float(vals.get("kp", SWING_ARM_DEFAULTS["kp"])),
                        kw=float(vals.get("kw", SWING_ARM_DEFAULTS["kw"])),
                        joint_damping=float(vals.get("jointDamping", SWING_ARM_DEFAULTS["jointDamping"])),
                        stop_stiffness=float(vals.get("stopStiffness", SWING_ARM_DEFAULTS["stopStiffness"])),
                        stop_damping=float(vals.get("stopDamping", SWING_ARM_DEFAULTS["stopDamping"])),
                        locked_attrs=locked,
                        span=pspan,
                        attr_spans=aspans,
                    )
                )
            elif ptype == "Slider":
                if (pid or "") not in conn_mount_map:
                    ir.raw_unconnected_parts.append(pid or pshort or "slider")
                missing = [k for k in ("sMin", "sMax", "maxForce", "maxSpeed") if k not in vals]
                if missing:
                    ir.raw_missing_required[pid or pshort or "slider"] = missing
                ir.mechanisms.append(
                    MechanismIR(
                        short_name=pshort or "",
                        id=pid or "",
                        zh_name=pdoc or (pid or ""),
                        kind="Slider",
                        mount=conn_mount_map.get(pid or "", "chassis"),
                        dx=float(vals.get("dx", SLIDER_DEFAULTS["dx"])),
                        dz=float(vals.get("dz", SLIDER_DEFAULTS["dz"])),
                        axis_x=float(vals.get("axisX", SLIDER_DEFAULTS["axisX"])),
                        axis_z=float(vals.get("axisZ", SLIDER_DEFAULTS["axisZ"])),
                        s_min=float(vals.get("sMin", 0.0)),
                        s_max=float(vals.get("sMax", 0.0)),
                        s_init=float(vals.get("sInit", SLIDER_DEFAULTS["sInit"])),
                        v_init=float(vals.get("vInit", SLIDER_DEFAULTS["vInit"])),
                        slider_mass=float(vals.get("sliderMass", SLIDER_DEFAULTS["sliderMass"])),
                        slider_inertia=float(vals.get("sliderInertia", SLIDER_DEFAULTS["sliderInertia"])),
                        slider_cm_x=float(vals.get("sliderCmX", SLIDER_DEFAULTS["sliderCmX"])),
                        slider_cm_z=float(vals.get("sliderCmZ", SLIDER_DEFAULTS["sliderCmZ"])),
                        max_force=float(vals.get("maxForce", 0.0)),
                        max_speed=float(vals.get("maxSpeed", 0.0)),
                        kp=float(vals.get("kp", SLIDER_DEFAULTS["kp"])),
                        kv=float(vals.get("kv", SLIDER_DEFAULTS["kv"])),
                        joint_damping=float(vals.get("jointDamping", SLIDER_DEFAULTS["jointDamping"])),
                        stop_stiffness=float(vals.get("stopStiffness", SLIDER_DEFAULTS["stopStiffness"])),
                        stop_damping=float(vals.get("stopDamping", SLIDER_DEFAULTS["stopDamping"])),
                        locked_attrs=locked,
                        span=pspan,
                        attr_spans=aspans,
                    )
                )
            elif ptype in ir.raw_defined_types and ptype not in SUPPORTED_PART_DEFS:
                # Valid custom part def outside V14 writable library -> readonly_non_subset
                # Explicitly tagged as "未进入物理模型" and stays in SysML layer only.
                ir.mode = "readonly_non_subset"
                reason = f"部件 {pid!r} 使用了非标准库类型 {ptype!r}（未进入物理模型），降级为只读模式。"
                if reason not in ir.non_subset_reasons:
                    ir.non_subset_reasons.append(reason)
                ir.custom_parts.append(
                    CustomPartIR(
                        short_name=pshort or "",
                        id=pid or "",
                        part_type=ptype,
                        zh_name=pdoc or (pid or ptype),
                        entered_physics=False,
                        note="未进入物理模型",
                        span=pspan,
                    )
                )

    # 7. Parse Requirements & Verifications
    req_pkg = sub_packages.get("Requirements")
    if req_pkg is not None:
        rbody = _find_first(req_pkg, "PackageBodyContext")
        # Map requirement def_name -> usage_name and satisfy span
        def_to_usage: dict[str, tuple[str, SourceSpan | None]] = {}
        for ru in _find_all(rbody, "RequirementUsageContext", stop_at=frozenset({"RequirementDefinitionContext", "VerificationCaseDefinitionContext"})):
            _, uname = _extract_identification(ru)
            utype = _extract_typing(ru)
            if uname and utype:
                def_to_usage[utype] = (uname, span_from_node(ru))
        for pu in _find_all(rbody, "PartUsageContext", stop_at=frozenset({"RequirementDefinitionContext", "VerificationCaseDefinitionContext"})):
            _, pname = _extract_identification(pu)
            if pname:
                ir.raw_req_subjects.add(pname)
        satisfy_spans: dict[str, SourceSpan | None] = {}
        for sat in _find_all(rbody, "SatisfyRequirementUsageContext"):
            ref = _find_first(sat, "OwnedReferenceSubsettingContext")
            sat_sp = span_from_node(sat)
            if ref is not None:
                req_ref = _unquote_name(ref.getText().split("::")[-1])
                satisfy_spans[req_ref] = sat_sp
                subj_ctx = _find_first(sat, "SatisfactionSubjectMemberContext")
                subj_ref = ""
                if subj_ctx is not None:
                    fcm = _find_first(subj_ctx, "FeatureChainMemberContext")
                    subj_ref = _unquote_name(fcm.getText().split(".")[-1]) if fcm is not None else ""
                ir.raw_satisfy_refs.append((req_ref, subj_ref, sat_sp))

        for rdef in _find_all(rbody, "RequirementDefinitionContext"):
            rshort, rname = _extract_identification(rdef)
            if rshort:
                if rshort in seen_short_names:
                    ir.raw_duplicate_short_names.append(rshort)
                seen_short_names.add(rshort)
            rb = _find_first(rdef, "RequirementBodyContext")
            rdocs = _extract_direct_docs(rb, source)
            rdoc = rdocs[0][0] if rdocs else ""
            for dtxt, dsp in rdocs:
                ir.raw_all_docs.append((f"requirement:{rshort or rname}", dtxt, dsp))

            metric_key = ""
            unit_scale = 1.0
            auto_verifiable = True
            for mtype, mattrs, _ in _extract_metadata_features(rb, source):
                if mtype == "JudgeBinding":
                    metric_key = str(mattrs.get("metricKey", ""))
                    if "unitScale" in mattrs and isinstance(mattrs["unitScale"], (int, float)) and not isinstance(mattrs["unitScale"], bool):
                        unit_scale = float(mattrs["unitScale"])
                    if "autoVerifiable" in mattrs:
                        auto_verifiable = bool(mattrs["autoVerifiable"])

            subj_name = "vehicle"
            subj_type = "ClimbingVehicle"
            subj = _find_first(rb, "SubjectUsageContext")
            if subj is not None:
                _, sn = _extract_identification(subj)
                st = _extract_typing(subj)
                if sn:
                    subj_name = sn
                if st:
                    subj_type = st

            # Requirement attributes: untyped/unvalued metric attr vs valued extra_params
            metric_attr_name: str | None = None
            metric_attr_type = "Real"
            extra_params: dict[str, float] = {}
            req_vals, req_spans, req_locked, _ = _extract_attr_assignments(rb, source)
            for anode in _find_all(rb, "AttributeUsageContext"):
                _, aname = _extract_identification(anode)
                atype = _extract_typing(anode) or "Real"
                fv = _find_first(anode, "FeatureValueContext")
                if aname:
                    if fv is None:
                        metric_attr_name = aname
                        metric_attr_type = atype
                    elif aname in req_vals and isinstance(req_vals[aname], (int, float)) and not isinstance(req_vals[aname], bool):
                        extra_params[aname] = float(req_vals[aname])

            # Constraint expression (from require constraint { ... })
            constraint_expr: str | None = None
            rcm = _find_first(rb, "RequirementConstraintMemberContext")
            if rcm is not None:
                rem = _find_first(rcm, "ResultExpressionMemberContext")
                if rem is not None:
                    oe = _find_first(rem, "OwnedExpressionContext")
                    osp = span_from_node(oe)
                    if osp is not None:
                        constraint_expr = osp.slice_text(source).strip()

            uname, uspan = def_to_usage.get(rname or "", (f"{(rname or 'req')[0].lower()}{(rname or 'req')[1:]}", None))
            ir.requirements.append(
                RequirementIR(
                    short_name=rshort or "",
                    def_name=rname or "",
                    usage_name=uname,
                    doc=rdoc,
                    subject_name=subj_name,
                    subject_type=subj_type,
                    judge_metric_key=metric_key,
                    judge_unit_scale=unit_scale,
                    auto_verifiable=auto_verifiable,
                    metric_attr_name=metric_attr_name,
                    metric_attr_type=metric_attr_type,
                    constraint_expr=constraint_expr,
                    extra_params=extra_params,
                    locked_attrs=req_locked,
                    span=span_from_node(rdef),
                    usage_span=uspan,
                    satisfy_span=satisfy_spans.get(uname),
                    attr_spans=req_spans,
                )
            )

        for vdef in _find_all(rbody, "VerificationCaseDefinitionContext"):
            _, vname = _extract_identification(vdef)
            vb = _find_first(vdef, "CaseBodyContext")
            subj_name = "vehicle"
            subj_type = "ClimbingVehicle"
            subj = _find_first(vb, "SubjectUsageContext")
            if subj is not None:
                _, sn = _extract_identification(subj)
                st = _extract_typing(subj)
                if sn:
                    subj_name = sn
                if st:
                    subj_type = st
            verified: list[str] = []
            for rvm in _find_all(vb, "RequirementVerificationMemberContext"):
                ref = _find_first(rvm, "OwnedReferenceSubsettingContext")
                if ref is not None:
                    verified.append(_unquote_name(ref.getText().split("::")[-1]))
            ir.verifications.append(
                VerificationIR(
                    def_name=vname or "SimulationJudge",
                    subject_name=subj_name,
                    subject_type=subj_type,
                    verified_reqs=verified,
                    span=span_from_node(vdef),
                )
            )

    return ir


__all__ = [
    "ExpressionEvalError",
    "extract_ir",
    "safe_eval_expr",
]
