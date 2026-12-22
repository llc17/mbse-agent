"""Offline content screening for confirmed vehicle source drafts."""

from collections import Counter
import math
import re


_NAME = r"[A-Za-z_]\w*"
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_MASK = re.compile(r'"(?:\\.|[^"\\])*"|/\*[\s\S]*?\*/|//[^\r\n]*')
_SYSML_MASK = re.compile(_MASK.pattern + r"|'(?:\\.|[^'\\])*'")
_SYSML_IMPORT = re.compile(r"\b(?:(?:private|protected|public)\s+)?(?P<keyword>import)\b")
_SCALAR_IMPORT = re.compile(r"[ \t]*import ScalarValues::\*;[ \t]*")
_EQ = r"(?<![<>=:])=(?!=)|:="
_DER = re.compile(rf"\bder\s*\(\s*({_NAME})(?:\s*\[([^\]]+)\])?\s*\)")
_COMMENTS_ONLY = re.compile(r"/\*[\s\S]*?\*/|//[^\r\n]*")
_TYPE_PREFIXES = frozenset({
    "redeclare", "final", "inner", "outer", "replaceable", "flow", "stream",
    "discrete", "parameter", "constant", "input", "output", "public", "protected",
    "encapsulated", "partial",
})
_NON_DECL_START = frozenset({
    "import", "extends", "annotation", "assert", "model", "class", "block", "record",
    "connector", "package", "function", "type", "operator", "end", "if", "for",
    "when", "while", "return", "break", "else", "elseif", "elsewhen", "then",
    "loop", "equation", "algorithm", "initial", "external", "within", "connect", "reinit",
})
_MOD_PREFIXES = frozenset({
    "each", "final", "replaceable", "redeclare", "inner", "outer",
    "discrete", "parameter", "constant", "input", "output", "flow", "stream",
})
_CLASS_HEADER = re.compile(
    rf"(?:(?:encapsulated|partial|replaceable|redeclare|inner|outer|final|pure|impure|expandable)\s+)*"
    rf"(?:operator\s+record|operator\s+function|model|class|block|record|connector|package|function|type|operator)"
    rf"\s+({_NAME})\b"
)
_SECTION_BODY = re.compile(r"(?:initial\s+)?(?:equation|algorithm)\b|external\b")
_SECTION_DECL = re.compile(r"(?:public|protected)\b")
_END_BLOCK = re.compile(rf"end\s+({_NAME})\s*;")
_CONTROL_END = frozenset({"if", "for", "while", "when"})
_STRING_LITERAL = re.compile(r'"(?:\\.|[^"\\])*"')
_STATE_SELECT = re.compile(rf"StateSelect\.{_NAME}")
_ARRAY_VALUE_ATTRS = frozenset({"start", "min", "max", "nominal"})


def _mask(source):
    return _MASK.sub(lambda match: re.sub(r"[^\r\n]", " ", match[0]), source)


def _bare_sysml_imports(code):
    return [match.start() for match in _SYSML_IMPORT.finditer(code) if match.start() == match.start("keyword")]


def _sysml_import_code(source):
    return _SYSML_MASK.sub(lambda match: re.sub(r"[^\r\n]", " ", match[0]), source)


def _line_number(code, offset):
    return len(re.findall(r"\r\n?|\n", code[:offset])) + 1


def scalar_import_revision(source):
    """Locate the exact bare ScalarValues directive at the outer package's member level."""
    code = _sysml_import_code(source)
    bare = _bare_sysml_imports(code)
    package = re.match(rf"\s*package\s+{_NAME}\s*\{{", code)
    if len(bare) != 1 or package is None or bare[0] < package.end():
        return None
    offset = bare[0]
    prefix = code[package.end() - 1:offset].rstrip()
    if not prefix.endswith(("{", "}", ";")) or prefix.count("{") - prefix.count("}") != 1:
        return None
    line = _line_number(code, offset)
    if not _SCALAR_IMPORT.fullmatch(re.split(r"\r\n?|\n", source)[line - 1]):
        return None
    return line, source[:offset] + "private " + source[offset:]


def _identifiers(expression):
    return set(re.findall(rf"(?<![\w.]){_NAME}\b", expression))


def _number_matches(values, expected):
    return len(values) == 1 and math.isclose(float(values[0]), expected, rel_tol=1e-10, abs_tol=1e-12)


def _body_after(code, start):
    depth = 1
    for match in re.finditer(r"[{}]", code[start:]):
        depth += 1 if match[0] == "{" else -1
        if not depth:
            return code[start:start + match.start()]
    return ""


def _check_sysml(code, manifest, candidate, issues):
    design = candidate.get("整车设计", candidate)
    definitions = list(re.finditer(r"\bpart\s+def\s+System\s*\{", code))
    use = list(re.finditer(r"\bpart\s+system\s*:\s*System\b[^;{}]*([;{])", code))
    system = _body_after(code, definitions[0].end()) if len(definitions) == 1 else ""
    if len(definitions) != 1 or len(use) != 1 or not re.search(r"\bpackage\s+", code):
        issues.append("SysML 缺少唯一的 System 部件定义、system 用法或包。")
    if code.count("{") != code.count("}"):
        issues.append("SysML 花括号未闭合，源码可能截断。")
    attrs = re.findall(rf"\battribute\s+({_NAME})\s*:\s*(Real|Integer)\s*=\s*({_NUMBER})\s*;", system)
    params = manifest["parameters"]
    mismatch = [name for name, expected in params.items() if not _number_matches(
        [value for key, kind, value in attrs if key == name and (kind != "Integer" or float(value).is_integer())],
        expected)]
    if mismatch:
        issues.append("SysML 的 System 数值映射缺失、重复或不符：" + "、".join(mismatch))
    if "identifier" not in params and any(key == "identifier" for key, _, _ in attrs):
        issues.append("SysML 仍含未映射的示例属性 identifier。")

    if len(use) == 1 and use[0][1] == "{":
        system += "\n" + _body_after(code, use[0].end())
    # Short identifiers such as `part <P1> chassis` can be referenced by either name.
    part_pattern = rf"\bpart\s+(?!def\b)(?:<\s*({_NAME})\s*>\s*)?'?({_NAME})?'?\s*(?=[:;{{\[=])"
    aliases = {}
    for short, name in re.findall(part_pattern, system):
        if name:
            aliases[name] = short or name
        if short:
            aliases[short] = short
    expected_parts = [row["编号"] for row in design.get("部件", [])]
    missing_parts = [name for name in expected_parts if name not in aliases.values()]
    if missing_parts:
        issues.append("SysML 缺少已确认的部件用法：" + "、".join(missing_parts))

    reference = rf"'?{_NAME}'?(?:\s*(?:\.|::)\s*'?{_NAME}'?)*"
    connect = rf"\bconnect\s+({reference})\s+to\s+({reference})"
    relations = []
    for match in re.finditer(r"\b(?:connection|connect)\b[^;{}]+", system):
        relation = match[0]
        ends = re.search(connect, relation)
        if not ends:
            continue
        name = re.match(rf"connection\s+(?!def\b)(?:<\s*)?'?({_NAME})", relation)
        pair = set()
        for path in ends.groups():
            tokens = re.findall(_NAME, path)
            pair.add(next((aliases[token] for token in tokens if token in aliases), tokens[0]))
        relations.append((name[1] if name else None, pair))
    missing_connections = []
    expected_connections = design.get("连接", [])
    connection_names = {row["编号"] for row in expected_connections}
    for row in expected_connections:
        name, expected = row["编号"], set(row["端点"])
        declared = [pair for relation, pair in relations if relation == name]
        if (declared and declared != [expected]) or (not declared and not any(
            relation not in connection_names and pair == expected for relation, pair in relations
        )):
            missing_connections.append(name)
    if missing_connections:
        issues.append("SysML 缺少连接用法或端点与确认版不符：" + "、".join(missing_connections))
    try:
        from .sysml_connections import check_connection_ports
    except ImportError:
        from .sysml_connections import check_connection_ports
    port_issues = check_connection_ports(code, candidate)
    issues.extend(port_issues)
    return {"missing_parts": missing_parts, "missing_connections": missing_connections,
            "missing_ports": port_issues, "parameter_mismatches": mismatch}


def _without_functions(code):
    return re.sub(rf"\bfunction\s+({_NAME})\b[\s\S]*?\bend\s+\1\s*;", " ", code)


def _assignments(code):
    """Collect local value bindings and equations for scalar and indexed names."""
    target = rf"({_NAME})(?:\s*\[[^\]]+\])?(?:\s*\([^;]*?\))?"
    pattern = rf"(?<![.\w]){target}\s*(?:{_EQ})\s*([^;]+);"
    bindings = [(match[1], match[2].strip()) for match in re.finditer(pattern, code)
                if match[1] not in {"der", "if", "while", "when", "for"}]
    for match in re.finditer(rf"\(([^();]+,[^();]+)\)\s*(?:{_EQ})\s*([^;]+);", code):
        for target in match[1].split(","):
            variable = re.match(rf"\s*({_NAME})", target)
            if variable:
                bindings.append((variable[1], match[2].strip()))
    return bindings


def _dependencies(name, bindings):
    seen = set()
    pending = [name]
    while pending:
        item = pending.pop()
        if item not in seen:
            seen.add(item)
            pending.extend(bindings.get(item, ()))
    return seen


def _match_balanced(text, start):
    pairs = {"(": ")", "[": "]", "{": "}"}
    if start >= len(text) or text[start] not in pairs:
        return None
    stack = [pairs[text[start]]]
    idx = start + 1
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in (")", "]", "}"):
            if not stack or ch != stack[-1]:
                return None
            stack.pop()
            if not stack:
                return idx + 1
        idx += 1
    return None


def _split_top_level(text, base_offset, sep=","):
    parts = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append((text[start:idx], base_offset + start, base_offset + idx))
            start = idx + 1
    parts.append((text[start:], base_offset + start, base_offset + len(text)))
    return parts


def _find_top_level_equals(text, start):
    depth = 0
    idx = start
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif ch == "=" and depth == 0:
            prev = text[idx - 1] if idx > 0 else ""
            nxt = text[idx + 1] if idx + 1 < length else ""
            if prev not in "<>!:=" and nxt != "=":
                return idx
        idx += 1
    return None


def _skip_ws(text, pos):
    length = len(text)
    while pos < length and text[pos].isspace():
        pos += 1
    return pos


def _scan_to_semicolon(text, pos):
    depth = 0
    length = len(text)
    while pos < length:
        ch = text[pos]
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif ch == ";" and depth == 0:
            return pos
        pos += 1
    return None


def _declaration_statements(code):
    """Yield (start, end) spans of statements inside Modelica declaration sections."""
    class_decl = []
    pos = 0
    length = len(code)
    while pos < length:
        pos = _skip_ws(code, pos)
        if pos >= length:
            break
        end_m = _END_BLOCK.match(code, pos)
        if end_m:
            if end_m.group(1) not in _CONTROL_END and class_decl:
                class_decl.pop()
            pos = end_m.end()
            continue
        body_m = _SECTION_BODY.match(code, pos)
        if body_m:
            if class_decl:
                class_decl[-1] = False
            pos = body_m.end()
            continue
        decl_m = _SECTION_DECL.match(code, pos)
        if decl_m:
            if class_decl:
                class_decl[-1] = True
            pos = decl_m.end()
            continue
        cls_m = _CLASS_HEADER.match(code, pos)
        if cls_m:
            after = _skip_ws(code, cls_m.end())
            if after < length and code[after] == "=":
                semi = _scan_to_semicolon(code, after)
                pos = semi + 1 if semi is not None else length
            else:
                class_decl.append(True)
                pos = cls_m.end()
            continue
        if not class_decl or class_decl[-1]:
            semi = _scan_to_semicolon(code, pos)
            if semi is None:
                break
            yield pos, semi
            pos = semi + 1
        else:
            if code[pos] in "([{":
                end_grp = _match_balanced(code, pos)
                pos = end_grp if end_grp is not None else pos + 1
            elif code[pos].isalpha() or code[pos] == "_":
                word_m = re.match(_NAME, code[pos:])
                pos += word_m.end() if word_m else 1
            else:
                pos += 1


def _is_pure_number_expr(text):
    if not text or not re.search(r"\d", text):
        return False
    stripped = re.sub(_NUMBER, "", text)
    return bool(re.fullmatch(r"[\s+\-*/^()]*", stripped))


def _is_scalar_array_modifier_rhs(rhs_code, rhs_raw, scalar_names, array_names):
    if rhs_code in {"true", "false"}:
        return True, rhs_code
    if _STRING_LITERAL.fullmatch(rhs_raw):
        return True, rhs_raw
    if _STATE_SELECT.fullmatch(rhs_code):
        return True, rhs_code
    if _is_pure_number_expr(rhs_code):
        return True, rhs_code
    if re.fullmatch(_NAME, rhs_code) and rhs_code in scalar_names and rhs_code not in array_names:
        return True, rhs_code
    return False, ""


def find_missing_each_modifiers(source: str) -> list[dict]:
    """Detect scalar attribute modifications on Modelica array declarations missing 'each'."""
    return _find_missing_each_modifiers(_mask(source), source)


def _find_missing_each_modifiers(code, source):
    array_names = set()
    scalar_names = set()
    candidates = []
    type_pattern = re.compile(rf"(?:{_NAME}\.)*{_NAME}\b")
    word_pattern = re.compile(rf"({_NAME})\b")

    for stmt_start, stmt_end in _declaration_statements(code):
        stmt = code[stmt_start:stmt_end]
        pos = _skip_ws(stmt, 0)
        while True:
            w = word_pattern.match(stmt, pos)
            if w and w.group(1) in _TYPE_PREFIXES:
                pos = _skip_ws(stmt, w.end())
            else:
                break
        t_match = type_pattern.match(stmt, pos)
        if not t_match or t_match.group(0) in _NON_DECL_START:
            continue
        pos = t_match.end()
        after_type = _skip_ws(stmt, pos)
        type_is_array = False
        while after_type < len(stmt) and stmt[after_type] == "[":
            end_br = _match_balanced(stmt, after_type)
            if end_br is None:
                break
            type_is_array = True
            pos = end_br
            after_type = _skip_ws(stmt, pos)
        if not type_is_array and after_type == pos:
            continue
        if after_type >= len(stmt) or not (stmt[after_type].isalpha() or stmt[after_type] == "_"):
            continue
        for decl_text, decl_start, _ in _split_top_level(stmt[after_type:], stmt_start + after_type, ","):
            dpos = _skip_ws(decl_text, 0)
            var_m = word_pattern.match(decl_text, dpos)
            if not var_m:
                continue
            var_name = var_m.group(1)
            if var_name in _NON_DECL_START:
                continue
            dpos = _skip_ws(decl_text, var_m.end())
            var_is_array = False
            while dpos < len(decl_text) and decl_text[dpos] == "[":
                end_br = _match_balanced(decl_text, dpos)
                if end_br is None:
                    break
                var_is_array = True
                dpos = _skip_ws(decl_text, end_br)
            is_array = type_is_array or var_is_array
            if is_array:
                array_names.add(var_name)
            else:
                scalar_names.add(var_name)
            if is_array and dpos < len(decl_text) and decl_text[dpos] == "(":
                end_par = _match_balanced(decl_text, dpos)
                if end_par is not None:
                    candidates.append((var_name, decl_start + dpos + 1, decl_start + end_par - 1))

    violations = []
    for var_name, mod_start, mod_end in candidates:
        for item_code, item_start, item_end in _split_top_level(code[mod_start:mod_end], mod_start, ","):
            ipos = _skip_ws(item_code, 0)
            if ipos >= len(item_code):
                continue
            mod_offset = item_start + ipos
            prefixes = set()
            while True:
                w = word_pattern.match(item_code, ipos)
                if w and w.group(1) in _MOD_PREFIXES:
                    prefixes.add(w.group(1))
                    ipos = _skip_ws(item_code, w.end())
                else:
                    break
            if "each" in prefixes or "redeclare" in prefixes:
                continue
            attr_m = type_pattern.match(item_code, ipos)
            if not attr_m:
                continue
            attr_name = attr_m.group(0)
            eq_pos = _find_top_level_equals(item_code, attr_m.end())
            if eq_pos is None:
                continue
            rhs_start = item_start + eq_pos + 1
            rhs_code = code[rhs_start:item_end].strip()
            rhs_raw = _COMMENTS_ONLY.sub("", source[rhs_start:item_end]).strip()
            is_scalar, display = _is_scalar_array_modifier_rhs(rhs_code, rhs_raw, scalar_names, array_names)
            if is_scalar:
                violations.append({
                    "line": _line_number(code, mod_offset),
                    "variable": var_name,
                    "attribute": attr_name,
                    "value": display,
                })
    return violations


def _check_modelica(code, source, manifest, issues):
    model = manifest.get("model_name", "")
    if not model or not re.search(rf"\bmodel\s+{re.escape(model)}\b", code) or not re.search(
        rf"\bend\s+{re.escape(model)}\s*;\s*\Z", code
    ):
        issues.append("Modelica 缺少顶层模型声明或结束标记，源码可能截断。")
    if re.search(r"\?|(?<!\.)\.{3}(?!\.)|```", code) or re.search(
        r"\b(?:TODO|FIXME|placeholder|pseudocode|omitted for brevity)\b|(?:其余略|待补全|此处省略)", source, re.I
    ):
        issues.append("Modelica 含占位符、省略标记或代码围栏。")

    model_code = _without_functions(code)
    parameter = re.compile(rf"\bparameter\s+((?:{_NAME}\.)*{_NAME})\s+({_NAME})"
                           rf"\s*(?:\([^;]*?\)\s*)?=\s*({_NUMBER})\s*;")
    params = manifest["parameters"]
    literals = parameter.findall(model_code)
    mismatch = [name for name, expected in params.items() if not _number_matches(
        [value for kind, key, value in literals if name == key and (kind != "Integer" or float(value).is_integer())],
        expected)]
    if mismatch:
        issues.append("Modelica 数值映射缺失、重复或不符：" + "、".join(mismatch))

    parameter_free = parameter.sub(" ", model_code)
    references = _identifiers(parameter_free)
    # Exits are postprocessing thresholds. Redundant stair anchors may be derived from other mapped dimensions.
    postprocessing = {"upExitX", "downExitX"}
    geometry = {"lastRiserX", "topLanding", "downEntryX"}
    missing_references = set(params) - references - postprocessing - geometry
    functions = re.findall(rf"\bfunction\s+({_NAME})\b([\s\S]*?)\bend\s+\1\s*;", code)
    function_names = {name for _, body in functions for name in _identifiers(body)}
    function_only = sorted(missing_references & function_names)
    unused = sorted(missing_references - function_names)
    if unused:
        issues.append("Modelica 的下列映射参数只声明，未接入方程、初始化或几何：" + "、".join(unused))
    if function_only:
        issues.append("下列参数名在局部函数中出现，但在模型侧未检出传参或其他有效引用，须核对作用域：" + "、".join(function_only))

    model_sections = re.split(r"\b((?:initial\s+)?(?:equation|algorithm))\b", parameter_free)
    equations = [section for kind, section in zip(model_sections[1::2], model_sections[2::2])
                 if not kind.startswith("initial")]
    assignments = _assignments(parameter_free)
    bound = {name for name, _ in assignments}
    bindings = {}
    for name, value in assignments:
        bindings.setdefault(name, set()).update(_identifiers(value) - {name})
    # Follow a derivative through intermediate velocities and forces, and allow coefficients on either side.
    rate_dependencies = {}
    rate_count = Counter()
    for section in equations:
        for statement in section.split(";"):
            if not re.search(_EQ, statement):
                continue
            derivatives = list(_DER.finditer(statement))
            for derivative in derivatives:
                name, index = derivative.groups()
                rate_dependencies.setdefault(name, set()).update(_identifiers(statement) - {name, "der"})
                rate_count[name] += len(re.findall(r"\d+", index)) if index and ":" not in index else 1
    bound.update(rate_dependencies)
    outputs = manifest.get("outputs", [])
    live_bindings = set().union(*(_dependencies(name, bindings) for name in outputs))
    for dependencies in rate_dependencies.values():
        live_bindings.update(*(_dependencies(name, bindings) for name in dependencies))
    force_parameters = {
        "bodyMass", "lockedPitchInertia", "wheelInertiaMain", "wheelInertiaNose", "gravity",
        "bodyDamping", "pitchDamping", "torqueLimitMain", "torqueLimitNose", "speedTarget", "speedScale",
        "contactK", "contactC", "frictionMu", "slipScale",
    }
    unconnected = sorted((force_parameters & params.keys() & references) - live_bindings)
    if unconnected:
        issues.append("Modelica 的下列物理参数未追踪到运动方程或所需观测：" + "、".join(unconnected))
    missing_outputs = sorted(set(outputs) - bound)
    if missing_outputs:
        issues.append("Modelica 缺少必需观测的实际绑定或方程：" + "、".join(missing_outputs))
    constant_outputs = []
    for name in outputs:
        if name.startswith(("normal", "topSupport", "supportStep", "torque", "energyResidual", "maxPenetration", "maxCenterIntrusion")):
            values = [value for key, value in assignments if key == name]
            if values and all(re.fullmatch(_NUMBER, value) for value in values) and name not in rate_dependencies:
                constant_outputs.append(name)
    if constant_outputs:
        issues.append("Modelica 将必需的接触、驱动或可信度观测固定为字面量：" + "、".join(constant_outputs))

    dynamics = {name: values for name, values in rate_dependencies.items() if values - {"time"}}
    motion = [name for name in ("xBody", "zBody", "pitch") if name in outputs]
    body_rates = {}
    for name in motion:
        body_rates[name] = _dependencies(name, bindings) & dynamics.keys()
    translational_rates = set().union(*body_rates.values())
    acceleration_rates = set()
    motion_missing = []
    for name, positions in body_rates.items():
        accelerations = {rate for position in positions for dependency in dynamics[position]
                         for rate in _dependencies(dependency, bindings) & dynamics.keys()}
        if not accelerations:
            motion_missing.append(name)
        acceleration_rates.update(accelerations)
    if motion_missing:
        issues.append("Modelica 缺少车体平动或俯仰的运动方程：" + "、".join(motion_missing))
    torques = [name for name in outputs if name.startswith("torque")]
    wheel_targets = set(torques).union({"wheelInertiaMain", "wheelInertiaNose"} & params.keys())
    body_only = {name for name in translational_rates | acceleration_rates if not re.search(
        rf"\b{re.escape(name)}\s*\[", parameter_free
    )}
    wheel_rates = {name for name, dependencies in dynamics.items() if name not in body_only and wheel_targets.intersection(
        token for dependency in dependencies for token in _dependencies(dependency, bindings)
    )}
    # An array derivative or indexed loop can express several independent wheel states in one equation.
    wheel_dof = sum(max(rate_count[name], len(torques) if re.search(
        rf"\b{re.escape(name)}\s*\[", parameter_free
    ) else 1) for name in wheel_rates)
    if torques and (not wheel_rates or wheel_dof < len(torques)):
        issues.append("Modelica 缺少与轮组惯量或驱动扭矩相连的独立自转动力学。")

    height_difference = None
    if "noseFrontHeight" in outputs:
        for name, value in assignments:
            if name == "noseFrontHeight":
                height_difference = value
                break
        height_names = _dependencies("noseFrontHeight", bindings)
        compact_height = re.sub(r"\s+", "", height_difference or "")
        wrong_order_or_sum = compact_height.strip("()") in {"zFront-zNose", "zNose+zFront", "zFront+zNose"}
        absolute_difference = re.fullmatch(r"\(*abs\((?:zNose-zFront|zFront-zNose)\)\)*", compact_height)
        if (not height_difference or re.fullmatch(_NUMBER, compact_height.strip("()"))
                or wrong_order_or_sum or absolute_difference):
            issues.append("Modelica 鼻轮相对前主轮的高度差须使用同一时刻的 zNose − zFront。")
        elif {"zNose", "zFront"} & height_names and not {"zNose", "zFront"} <= height_names:
            issues.append("Modelica 高度差方程只引用了一组轮心高度。")

    missing_each = _find_missing_each_modifiers(code, source)
    for item in missing_each:
        hint = f"each {item['attribute']}={item['value']}"
        if item["attribute"] in _ARRAY_VALUE_ATTRS:
            hint += f" 或数组写法 {item['attribute']}={{...}}"
        issues.append(
            f"Modelica 第 {item['line']} 行数组变量 {item['variable']} 的属性修饰 "
            f"{item['attribute']}={item['value']} 缺少 each（非数组标量赋值），请改为 {hint}。"
        )

    return {"parameter_mismatches": mismatch, "unused_parameters": unused, "unconnected_parameters": unconnected,
            "function_only_parameters": function_only,
            "unreferenced_geometry_anchors": sorted(geometry & params.keys() - references - function_names),
            "postprocessing_parameters": sorted(postprocessing & params.keys()),
            "missing_outputs": missing_outputs, "constant_outputs": constant_outputs, "missing_body_motion": motion_missing,
            "rate_variables": sorted(rate_dependencies), "wheel_rate_variables": sorted(wheel_rates),
            "height_difference_expression": height_difference,
            "missing_each_modifiers": missing_each}


def check_source(language: str, source: str, manifest: dict, candidate: dict) -> dict:
    """Screen a draft without invoking tools. Physics and syntax receive separate review."""
    issues = []
    details = {}
    if language not in {"sysml", "modelica"}:
        raise ValueError(f"不支持的源码语言：{language}")
    if not isinstance(source, str) or not source.strip():
        issues.append("回复缺少完整的源码正文。")
    elif language == "sysml":
        code = _sysml_import_code(source)
        missing_visibility = [_line_number(code, offset) for offset in _bare_sysml_imports(code)]
        for line in missing_visibility:
            issues.append(f"SysML 第 {line} 行 import 缺少显式可见性，请在 import 前注明 private 或 public 等可见性。")
        details = _check_sysml(_mask(source), manifest, candidate, issues)
        if missing_visibility:
            details["missing_import_visibility"] = missing_visibility
    else:
        details = _check_modelica(_mask(source), source, manifest, issues)
    return {"status": "FAIL" if issues else "PASS", "issues": issues, "details": details}


# ---------------------------------------------------------------------------
# V14 Section 8: V14 SysML validation & 3-way EVALUATED consistency gate
# ---------------------------------------------------------------------------


def _eval_modelica_expr(expr: str, env: dict[str, float]) -> float | None:
    """Safely evaluate a Modelica scalar parameter expression (supporting `^` -> `**`)."""
    from v14_sysml.extractor import ExpressionEvalError, safe_eval_expr

    cleaned = re.sub(r"\s+", " ", expr.strip()).replace("^", "**")
    if not cleaned:
        return None
    try:
        return safe_eval_expr(cleaned, env)
    except (ExpressionEvalError, ValueError, TypeError):
        return None


def eval_modelica_parameters(modelica_source: str) -> tuple[dict[str, float], dict[str, list[float]]]:
    """Extract and evaluate scalar parameters and terrain arrays (`faces`/`levels`) from Modelica source."""
    code = _mask(modelica_source)
    scalars: dict[str, float] = {}
    arrays: dict[str, list[float]] = {}

    # 1. Scalar parameter declarations (supports `final parameter Real/Integer ... = <expr>;`)
    scalar_pat = re.compile(
        r"\b(?:final\s+)?parameter\s+(?:(?:Modelica\.Units\.SI\.)?(?:Real|Integer))\s+"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\([^;]*?\)\s*)?=\s*([^;]+);"
    )
    pending: list[tuple[str, str]] = []
    for match in scalar_pat.finditer(code):
        name, rhs = match.group(1), match.group(2).strip()
        if rhs.startswith("{"):
            continue
        val = _eval_modelica_expr(rhs, scalars)
        if val is not None:
            scalars[name] = val
        else:
            pending.append((name, rhs))
    # One second pass for out-of-order parameter dependencies
    for name, rhs in pending:
        val = _eval_modelica_expr(rhs, scalars)
        if val is not None:
            scalars[name] = val

    # 2. Array parameter declarations (e.g., `parameter Real faces[nFaces] = {0.0, ...};`)
    array_pat = re.compile(
        r"\b(?:final\s+)?parameter\s+(?:(?:Modelica\.Units\.SI\.)?(?:Real|Integer))\s+"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*\[[^\]]*\]\s*=\s*\{([^}]*)\}\s*;"
    )
    for match in array_pat.finditer(code):
        name, body = match.group(1), match.group(2).strip()
        if not body:
            arrays[name] = []
            continue
        vals: list[float] = []
        ok = True
        for token in body.split(","):
            v = _eval_modelica_expr(token.strip(), scalars)
            if v is None:
                ok = False
                break
            vals.append(v)
        if ok:
            arrays[name] = vals

    return scalars, arrays


def is_v14_sysml_source(source: str) -> bool:
    """Return True if *source* uses V14 structured SysML v2 (Library/Design/Requirements)."""
    return (
        isinstance(source, str)
        and "package Library" in source
        and "package Design" in source
        and "ClimbingVehicle" in source
    )


def check_v14_sysml(source: str, audit: dict | None = None) -> dict:
    """Validate V14 `model.sysml` via sysmlpy AST parser, IR extraction, and semantic/orphan validator."""
    from v14_sysml.extractor import extract_ir
    from v14_sysml.ir import SpecAudit
    from v14_sysml.parser import SysMLSyntaxError, parse_sysml
    from v14_sysml.validator import validate_ir

    try:
        parsed = parse_sysml(source)
    except SysMLSyntaxError as exc:
        return {
            "status": "FAIL",
            "issues": [f"SysML 语法解析失败：{exc}"],
            "errors": [{"code": "syntax_error", "message": str(exc)}],
            "warnings": [],
            "ir": None,
        }

    ir = extract_ir(parsed)
    audit_obj: SpecAudit | None = None
    if isinstance(audit, SpecAudit):
        audit_obj = audit
    elif isinstance(audit, dict):
        audit_obj = SpecAudit.from_dict(audit)
    report = validate_ir(ir, audit=audit_obj)
    issues = [e.message for e in report.errors]
    return {
        "status": "PASS" if report.ok else "FAIL",
        "issues": issues,
        "errors": [e.to_dict() for e in report.errors],
        "warnings": [w.to_dict() for w in report.warnings],
        "ir": ir,
        "validation_report": report.to_dict(),
    }


def _ir_expected_evaluated_values(
    ir,
    *,
    audit=None,
    servo_gain_policy: str = "rated_v1",
) -> tuple[dict[str, float], dict[str, dict], dict[str, float], dict[str, list[float]]]:
    """Compute evaluated SysML parameters, evaluated formula records, derived chassis params, and terrain arrays.

    Returns ``(sysml_eval_map, evaluated_expressions, derived_chassis, terrain_arrays)``.
    """
    from .multibody_schema import (
        SERVO_GAIN_POLICY_RATED,
        compute_chassis_mass_inertia,
        default_prismatic_kv,
        default_revolute_kw,
        evaluate_terrain_profile,
    )

    evaluated_expressions: dict[str, dict] = {}
    derived_chassis: dict[str, float] = {}
    terrain_arrays: dict[str, list[float]] = {}

    if ir.backend_hint == "V13Planar":
        first_w = ir.wheels[0] if ir.wheels else None
        vals: dict[str, float] = {
            "bodyMass": float(ir.chassis.body_mass),
            "lockedPitchInertia": float(ir.chassis.pitch_inertia),
            "initialBodyZ": float(ir.chassis.initial_body_z),
            "gravity": float(ir.terrain.gravity),
            "bodyDamping": float(ir.chassis.body_damping),
            "pitchDamping": float(ir.chassis.pitch_damping),
        }
        if ir.chassis.speed_target is not None:
            vals["speedTarget"] = float(ir.chassis.speed_target)
        if ir.chassis.speed_scale is not None:
            vals["speedScale"] = float(ir.chassis.speed_scale)
        if first_w is not None:
            vals["contactK"] = float(first_w.contact_k)
            vals["contactC"] = float(first_w.contact_c)
            vals["frictionMu"] = float(first_w.friction_mu)
            vals["slipScale"] = float(first_w.slip_scale)
        nose_w = next((w for w in ir.wheels if w.role == "auxiliary"), None)
        main_ws = sorted([w for w in ir.wheels if w.role == "main"], key=lambda w: w.dx, reverse=True)
        if nose_w is not None:
            vals["radiusNose"] = float(nose_w.radius)
            vals["axleXNose"] = float(nose_w.dx)
            vals["axleZNose"] = float(nose_w.dz)
            vals["wheelInertiaNose"] = float(nose_w.wheel_inertia)
            vals["torqueLimitNose"] = float(nose_w.torque_limit)
            if not nose_w.wheel_inertia_overridden:
                evaluated_expressions["wheelInertiaNose"] = {
                    "expr": nose_w.wheel_inertia_expr,
                    "evaluated": float(nose_w.wheel_inertia),
                    "inputs": {"wheelMass": float(nose_w.wheel_mass), "radius": float(nose_w.radius)},
                }
        if len(main_ws) >= 2:
            fw, rw = main_ws[0], main_ws[-1]
            vals["radiusMain"] = float(fw.radius)
            vals["axleXFront"] = float(fw.dx)
            vals["axleXRear"] = float(rw.dx)
            vals["wheelInertiaMain"] = float(fw.wheel_inertia)
            vals["torqueLimitMain"] = float(fw.torque_limit)
            if not fw.wheel_inertia_overridden:
                evaluated_expressions["wheelInertiaMain"] = {
                    "expr": fw.wheel_inertia_expr,
                    "evaluated": float(fw.wheel_inertia),
                    "inputs": {"wheelMass": float(fw.wheel_mass), "radius": float(fw.radius)},
                }
        t = ir.terrain
        for attr_k, param_k in (
            ("step_count", "stepCount"),
            ("step_rise", "stepRise"),
            ("step_run", "stepRun"),
            ("first_riser_x", "firstRiserX"),
            ("landing_run", "topLanding"),
            ("last_rise_19", "lastRise19"),
            ("last_rise_20", "lastRise20"),
            ("gap_19", "gap19"),
            ("gap_20", "gap20"),
            ("down_entry_x", "downEntryX"),
        ):
            v = getattr(t, attr_k, None)
            if v is not None:
                vals[param_k] = float(v)
        if (
            t.first_riser_x is not None
            and t.step_count is not None
            and t.step_run is not None
            and t.gap_19 is not None
            and t.gap_20 is not None
        ):
            vals["lastRiserX"] = float(t.first_riser_x + (t.step_count - 3) * t.step_run + t.gap_19 + t.gap_20)
        mission_req = next((r for r in ir.requirements if r.short_name == "R_MISSION"), None)
        if mission_req is not None:
            for rk in ("upExitX", "downExitX"):
                if rk in mission_req.extra_params:
                    vals[rk] = float(mission_req.extra_params[rk])
        return vals, evaluated_expressions, derived_chassis, terrain_arrays

    # V13MultiBody: dynamically compute net chassis mass / CoM / Steiner pitch inertia from SysML IR
    pseudo_params = ir_to_pseudo_model_params(ir, audit=audit)
    comp = compute_chassis_mass_inertia(pseudo_params)
    if comp["chassis_net_mass"] is None or comp["chassis_net_pitch_inertia"] is None:
        raise ValueError("无法从 SysML IR 动态计算车架净重与 Steiner 净惯量。")
    derived_chassis = {
        "chassisMass": float(comp["chassis_net_mass"]),
        "chassisPitchInertia": float(comp["chassis_net_pitch_inertia"]),
        "chassisCmX": float(comp["chassis_cm_x"] or 0.0),
        "chassisCmZ": float(comp["chassis_cm_z"] or 0.0),
        "totalVehicleMass": float(ir.chassis.body_mass),
    }

    vals = {
        "chassisMass": derived_chassis["chassisMass"],
        "chassisPitchInertia": derived_chassis["chassisPitchInertia"],
        "chassisCmX": derived_chassis["chassisCmX"],
        "chassisCmZ": derived_chassis["chassisCmZ"],
        "chassisBodyDamping": float(ir.chassis.body_damping),
        "chassisPitchDamping": float(ir.chassis.pitch_damping),
        "initialBodyX": float(ir.chassis.initial_body_x),
        "initialBodyZ": float(ir.chassis.initial_body_z),
        "initialPitch": float(ir.chassis.initial_pitch),
        "initialVx": float(ir.chassis.initial_vx),
        "initialVz": float(ir.chassis.initial_vz),
        "initialPitchRate": float(ir.chassis.initial_pitch_rate),
        "gravity": float(ir.terrain.gravity),
    }
    if ir.chassis.speed_target is not None:
        vals["speedTarget"] = float(ir.chassis.speed_target)
    if ir.chassis.speed_scale is not None:
        vals["speedScale"] = float(ir.chassis.speed_scale)

    for w in ir.wheels:
        wid = w.id
        vals[f"{wid}_dx"] = float(w.dx)
        vals[f"{wid}_dz"] = float(w.dz)
        vals[f"{wid}_radius"] = float(w.radius)
        vals[f"{wid}_wheelMass"] = float(w.wheel_mass)
        vals[f"{wid}_wheelInertia"] = float(w.wheel_inertia)
        vals[f"{wid}_contactK"] = float(w.contact_k)
        vals[f"{wid}_contactC"] = float(w.contact_c)
        vals[f"{wid}_frictionMu"] = float(w.friction_mu)
        vals[f"{wid}_slipScale"] = float(w.slip_scale)
        vals[f"{wid}_bearingDamping"] = float(w.bearing_damping)
        vals[f"{wid}_initialRelOmega"] = float(w.initial_rel_omega)
        if w.driven:
            vals[f"{wid}_torqueLimit"] = float(w.torque_limit)
        if not w.wheel_inertia_overridden:
            evaluated_expressions[f"{wid}_wheelInertia"] = {
                "expr": w.wheel_inertia_expr,
                "evaluated": float(w.wheel_inertia),
                "inputs": {"wheelMass": float(w.wheel_mass), "radius": float(w.radius)},
            }

    for m in ir.mechanisms:
        mid = m.id
        vals[f"{mid}_dx"] = float(m.dx)
        vals[f"{mid}_dz"] = float(m.dz)
        if m.kind == "SwingArm":
            vals[f"{mid}_armDx"] = float(m.arm_dx)
            vals[f"{mid}_armDz"] = float(m.arm_dz)
            vals[f"{mid}_phiMinDeg"] = float(m.phi_min_deg)
            vals[f"{mid}_phiMaxDeg"] = float(m.phi_max_deg)
            vals[f"{mid}_phiInitDeg"] = float(m.phi_init_deg)
            vals[f"{mid}_wInit"] = float(m.w_init)
            vals[f"{mid}_armMass"] = float(m.arm_mass)
            vals[f"{mid}_armInertia"] = float(m.arm_inertia)
            vals[f"{mid}_armCmDx"] = float(m.arm_cm_dx)
            vals[f"{mid}_armCmDz"] = float(m.arm_cm_dz)
            vals[f"{mid}_maxTorque"] = float(m.max_torque)
            vals[f"{mid}_maxOmega"] = float(m.max_omega)
            kp_val, kw_val = float(m.kp), float(m.kw)
            if servo_gain_policy == SERVO_GAIN_POLICY_RATED and "kw" not in m.attr_spans:
                kw_val = float(default_revolute_kw(m.max_torque, m.max_omega, policy=servo_gain_policy))
            vals[f"{mid}_kp"] = kp_val
            vals[f"{mid}_kw"] = kw_val
            vals[f"{mid}_jointDamping"] = float(m.joint_damping)
            vals[f"{mid}_stopStiffness"] = float(m.stop_stiffness)
            vals[f"{mid}_stopDamping"] = float(m.stop_damping)
            if not m.arm_cm_dx_overridden:
                evaluated_expressions[f"{mid}_armCmDx"] = {
                    "expr": "0.5 * armDx",
                    "evaluated": float(m.arm_cm_dx),
                    "inputs": {"armDx": float(m.arm_dx)},
                }
            if not m.arm_cm_dz_overridden:
                evaluated_expressions[f"{mid}_armCmDz"] = {
                    "expr": "0.5 * armDz",
                    "evaluated": float(m.arm_cm_dz),
                    "inputs": {"armDz": float(m.arm_dz)},
                }
        else:
            vals[f"{mid}_axisX"] = float(m.axis_x)
            vals[f"{mid}_axisZ"] = float(m.axis_z)
            vals[f"{mid}_sMin"] = float(m.s_min)
            vals[f"{mid}_sMax"] = float(m.s_max)
            vals[f"{mid}_sInit"] = float(m.s_init)
            vals[f"{mid}_vInit"] = float(m.v_init)
            vals[f"{mid}_sliderMass"] = float(m.slider_mass)
            vals[f"{mid}_sliderInertia"] = float(m.slider_inertia)
            vals[f"{mid}_sliderCmX"] = float(m.slider_cm_x)
            vals[f"{mid}_sliderCmZ"] = float(m.slider_cm_z)
            vals[f"{mid}_maxForce"] = float(m.max_force)
            vals[f"{mid}_maxSpeed"] = float(m.max_speed)
            kp_val, kv_val = float(m.kp), float(m.kv)
            if servo_gain_policy == SERVO_GAIN_POLICY_RATED and "kv" not in m.attr_spans:
                kv_val = float(default_prismatic_kv(m.max_force, m.max_speed, policy=servo_gain_policy))
            vals[f"{mid}_kp"] = kp_val
            vals[f"{mid}_kv"] = kv_val
            vals[f"{mid}_jointDamping"] = float(m.joint_damping)
            vals[f"{mid}_stopStiffness"] = float(m.stop_stiffness)
            vals[f"{mid}_stopDamping"] = float(m.stop_damping)

    terrain_mapped = evaluate_terrain_profile(pseudo_params["地形"])
    vals["nFaces"] = float(len(terrain_mapped["faces"]))
    vals["terrainStartZ"] = float(terrain_mapped["start_z"])
    vals["terrainEndZ"] = float(terrain_mapped["end_z"])
    vals["terrainPeakZ"] = float(terrain_mapped["peak_z"])
    terrain_arrays["faces"] = [float(x) for x in terrain_mapped["faces"]]
    terrain_arrays["levels"] = [float(x) for x in terrain_mapped["levels"]]

    return vals, evaluated_expressions, derived_chassis, terrain_arrays


def ir_to_pseudo_model_params(ir, *, audit=None) -> dict:
    """Convert a V14 ``VehicleModelIR`` to the ``入模数值参数`` dict shape consumed by V13 physics mappers."""
    inertia_basis = "轮组锁定"
    if audit is not None:
        mb = audit.modeling_basis if hasattr(audit, "modeling_basis") else (audit.get("modeling_basis") if isinstance(audit, dict) else {})
        if isinstance(mb, dict) and isinstance(mb.get("inertia_basis"), str) and mb["inertia_basis"].strip():
            inertia_basis = mb["inertia_basis"].strip()

    first_w = ir.wheels[0] if ir.wheels else None
    params: dict = {
        "俯仰惯量口径": inertia_basis,
        "bodyMass": float(ir.chassis.body_mass),
        "pitchInertia": float(ir.chassis.pitch_inertia),
        "contactK": float(first_w.contact_k) if first_w is not None else 60000.0,
        "contactC": float(first_w.contact_c) if first_w is not None else 1200.0,
        "frictionMu": float(first_w.friction_mu) if first_w is not None else 0.9,
        "slipScale": float(first_w.slip_scale) if first_w is not None else 0.02,
        "gravity": float(ir.terrain.gravity),
        "bodyDamping": float(ir.chassis.body_damping),
        "pitchDamping": float(ir.chassis.pitch_damping),
        "initialBodyX": float(ir.chassis.initial_body_x),
        "initialBodyZ": float(ir.chassis.initial_body_z),
        "initialPitch": float(ir.chassis.initial_pitch),
        "stop_time_s": float(ir.solver.stop_time),
        "output_interval_s": float(ir.solver.output_interval),
        "max_step_s": float(ir.solver.max_step),
        "tolerance": float(ir.solver.tolerance),
        "求解器": str(ir.solver.solver_name),
    }
    if ir.chassis.speed_target is not None:
        params["speedTarget"] = float(ir.chassis.speed_target)
    if ir.chassis.speed_scale is not None:
        params["speedScale"] = float(ir.chassis.speed_scale)

    if ir.backend_hint == "V13Planar":
        params["lockedPitchInertia"] = float(ir.chassis.pitch_inertia)
        nose_w = next((w for w in ir.wheels if w.role == "auxiliary"), None)
        main_ws = sorted([w for w in ir.wheels if w.role == "main"], key=lambda w: w.dx, reverse=True)
        if nose_w is not None:
            params["radiusNose"] = float(nose_w.radius)
            params["axleXNose"] = float(nose_w.dx)
            params["axleZNose"] = float(nose_w.dz)
            params["wheelInertiaNose"] = float(nose_w.wheel_inertia)
            params["torqueLimitNose"] = float(nose_w.torque_limit)
        if len(main_ws) >= 2:
            fw, rw = main_ws[0], main_ws[-1]
            params["radiusMain"] = float(fw.radius)
            params["axleXFront"] = float(fw.dx)
            params["axleZFront"] = float(fw.dz)
            params["axleXRear"] = float(rw.dx)
            params["axleZRear"] = float(rw.dz)
            params["wheelInertiaMain"] = float(fw.wheel_inertia)
            params["torqueLimitMain"] = float(fw.torque_limit)
        t = ir.terrain
        for attr_k, pk in (
            ("step_count", "stepCount"),
            ("step_rise", "stepRise"),
            ("step_run", "stepRun"),
            ("first_riser_x", "firstRiserX"),
            ("landing_run", "topLanding"),
            ("last_rise_19", "lastRise19"),
            ("last_rise_20", "lastRise20"),
            ("gap_19", "gap19"),
            ("gap_20", "gap20"),
            ("down_entry_x", "downEntryX"),
        ):
            v = getattr(t, attr_k, None)
            if v is not None:
                params[pk] = int(v) if pk == "stepCount" else float(v)
        if (
            t.first_riser_x is not None
            and t.step_count is not None
            and t.step_run is not None
            and t.gap_19 is not None
            and t.gap_20 is not None
        ):
            params["lastRiserX"] = float(t.first_riser_x + (t.step_count - 3) * t.step_run + t.gap_19 + t.gap_20)
        mission_req = next((r for r in ir.requirements if r.short_name == "R_MISSION"), None)
        if mission_req is not None:
            for rk in ("upExitX", "downExitX"):
                if rk in mission_req.extra_params:
                    params[rk] = float(mission_req.extra_params[rk])
        return params

    # V13MultiBody structured parameters
    wheels_out: list[dict] = []
    for w in ir.wheels:
        eq_cnt = max(1, int(w.equivalent_count))
        per_wheel_t = float(w.torque_limit) / float(eq_cnt) if w.driven else 0.0
        entry: dict = {
            "id": w.id,
            "名称": w.zh_name or w.id,
            "部件编号": w.short_name or w.id,
            "每轮额定扭矩": round(per_wheel_t, 9),
            "挂载点": "chassis" if w.mount == "chassis" else w.mount,
            "dx": float(w.dx),
            "dz": float(w.dz),
            "radius": float(w.radius),
            "wheelMass": float(w.wheel_mass),
            "wheelInertia": float(w.wheel_inertia),
            "driven": bool(w.driven),
            "role": w.role,
            "bearingDamping": float(w.bearing_damping),
            "initialRelOmega": float(w.initial_rel_omega),
            "contactK": float(w.contact_k),
            "contactC": float(w.contact_c),
            "frictionMu": float(w.friction_mu),
            "slipScale": float(w.slip_scale),
            "torqueLimit": float(w.torque_limit) if w.driven else 0.0,
        }
        wheels_out.append(entry)
    params["轮组"] = wheels_out

    if ir.mechanisms:
        mech_audit = {}
        if audit is not None:
            ma = audit.mechanism_audit if hasattr(audit, "mechanism_audit") else (audit.get("mechanism_audit") if isinstance(audit, dict) else {})
            if isinstance(ma, dict):
                mech_audit = ma
        mechs_out: list[dict] = []
        for m in ir.mechanisms:
            ma_item = mech_audit.get(m.short_name, {}) if isinstance(mech_audit, dict) else {}
            ctrl_mode = ma_item.get("control_mode", "位置伺服") if isinstance(ma_item, dict) else "位置伺服"
            strategy = ma_item.get("action_strategy") if isinstance(ma_item, dict) else None
            if m.kind == "SwingArm":
                me: dict = {
                    "id": m.id,
                    "名称": m.zh_name or m.id,
                    "类型": "转动摆臂",
                    "挂载点": "chassis" if m.mount == "chassis" else m.mount,
                    "控制模式": ctrl_mode,
                    "dx": float(m.dx),
                    "dz": float(m.dz),
                    "armDx": float(m.arm_dx),
                    "armDz": float(m.arm_dz),
                    "phiMinDeg": float(m.phi_min_deg),
                    "phiMaxDeg": float(m.phi_max_deg),
                    "phiInitDeg": float(m.phi_init_deg),
                    "wInit": float(m.w_init),
                    "armMass": float(m.arm_mass),
                    "armInertia": float(m.arm_inertia),
                    "armCmDx": float(m.arm_cm_dx),
                    "armCmDz": float(m.arm_cm_dz),
                    "maxTorque": float(m.max_torque),
                    "maxOmega": float(m.max_omega),
                    "jointDamping": float(m.joint_damping),
                    "stopStiffness": float(m.stop_stiffness),
                    "stopDamping": float(m.stop_damping),
                }
                if strategy:
                    me["动作策略"] = strategy
                if "kp" in m.attr_spans:
                    me["kp"] = float(m.kp)
                if "kw" in m.attr_spans:
                    me["kw"] = float(m.kw)
                mechs_out.append(me)
            else:
                me = {
                    "id": m.id,
                    "名称": m.zh_name or m.id,
                    "类型": "直线伸缩",
                    "挂载点": "chassis" if m.mount == "chassis" else m.mount,
                    "控制模式": ctrl_mode,
                    "dx": float(m.dx),
                    "dz": float(m.dz),
                    "axisX": float(m.axis_x),
                    "axisZ": float(m.axis_z),
                    "sMin": float(m.s_min),
                    "sMax": float(m.s_max),
                    "sInit": float(m.s_init),
                    "vInit": float(m.v_init),
                    "sliderMass": float(m.slider_mass),
                    "sliderInertia": float(m.slider_inertia),
                    "sliderCmX": float(m.slider_cm_x),
                    "sliderCmZ": float(m.slider_cm_z),
                    "maxForce": float(m.max_force),
                    "maxSpeed": float(m.max_speed),
                    "jointDamping": float(m.joint_damping),
                    "stopStiffness": float(m.stop_stiffness),
                    "stopDamping": float(m.stop_damping),
                }
                if strategy:
                    me["动作策略"] = strategy
                if "kp" in m.attr_spans:
                    me["kp"] = float(m.kp)
                if "kv" in m.attr_spans:
                    me["kv"] = float(m.kv)
                mechs_out.append(me)
        params["机构"] = mechs_out

    t = ir.terrain
    t_type = t.terrain_type
    if t_type == "平地":
        flat_z = float(t.flat_z) if t.flat_z is not None else (float(t.levels[0]) if t.levels else 0.0)
        params["地形"] = {"类型": "自定义折线", "faces": [], "levels": [flat_z]}
    elif t_type == "自定义折线":
        params["地形"] = {"类型": "自定义折线", "faces": [float(x) for x in (t.faces or [])], "levels": [float(x) for x in (t.levels or [0.0])]}
    elif t_type == "纯上":
        t_dict: dict = {"类型": "纯上", "firstRiserX": float(t.first_riser_x or 0.0)}
        if t.rises:
            t_dict["rises"] = [float(x) for x in t.rises]
            t_dict["gaps"] = [float(x) for x in (t.gaps or [])]
        else:
            t_dict["stepCount"] = int(t.step_count or 1)
            t_dict["stepRise"] = float(t.step_rise or 0.1)
            t_dict["stepRun"] = float(t.step_run or 0.3)
        params["地形"] = t_dict
    elif t_type == "纯下":
        t_dict = {"类型": "纯下", "firstDropX": float(t.first_drop_x if t.first_drop_x is not None else (t.first_riser_x or 0.0))}
        if t.drops:
            t_dict["drops"] = [float(x) for x in t.drops]
            t_dict["gaps"] = [float(x) for x in (t.gaps or [])]
        else:
            t_dict["stepCount"] = int(t.step_count or 1)
            t_dict["stepDrop"] = float(t.step_drop if t.step_drop is not None else (t.step_rise or 0.1))
            t_dict["stepRun"] = float(t.step_run or 0.3)
        params["地形"] = t_dict
    elif t_type == "双向对称":
        t_dict = {
            "类型": "双向对称",
            "firstRiserX": float(t.first_riser_x or 0.0),
            "landingRun": float(t.landing_run or 1.0),
        }
        if t.rises:
            t_dict["rises"] = [float(x) for x in t.rises]
            t_dict["gaps"] = [float(x) for x in (t.gaps or [])]
        elif (
            t.step_count is not None
            and t.step_count >= 3
            and t.step_rise is not None
            and t.step_run is not None
            and t.last_rise_19 is not None
            and t.last_rise_20 is not None
            and t.gap_19 is not None
            and t.gap_20 is not None
        ):
            # Preserve exact V13Planar mirrored special last-two-step geometry when migrated to V13MultiBody
            sc = int(t.step_count)
            rises_exp = [float(t.step_rise)] * (sc - 2) + [float(t.last_rise_19), float(t.last_rise_20)]
            gaps_exp = [float(t.step_run)] * (sc - 3) + [float(t.gap_19), float(t.gap_20)]
            t_dict["rises"] = rises_exp
            t_dict["gaps"] = gaps_exp
            if t.down_entry_x is not None:
                last_up_x = float(t.first_riser_x or 0.0) + sum(gaps_exp)
                eff_landing = float(t.down_entry_x) - last_up_x
                if eff_landing > 0.0:
                    t_dict["landingRun"] = eff_landing
        else:
            t_dict["stepCount"] = int(t.step_count or 1)
            t_dict["stepRise"] = float(t.step_rise or 0.1)
            t_dict["stepRun"] = float(t.step_run or 0.3)
        params["地形"] = t_dict
    elif t_type == "双向非对称":
        params["地形"] = {
            "类型": "双向非对称",
            "firstRiserX": float(t.first_riser_x or 0.0),
            "landingRun": float(t.landing_run or 1.0),
            "upRises": [float(x) for x in (t.up_rises or [])],
            "upGaps": [float(x) for x in (t.up_gaps or [])],
            "downDrops": [float(x) for x in (t.down_drops or [])],
            "downGaps": [float(x) for x in (t.down_gaps or [])],
        }
    else:
        params["地形"] = {"类型": "自定义折线", "faces": [float(x) for x in (t.faces or [])], "levels": [float(x) for x in (t.levels or [0.0])]}

    return params


def check_three_way_evaluated_consistency(
    sysml_source: str,
    derived_design: dict | None,
    modelica_source: str,
    *,
    requirements: dict | None = None,
    audit: dict | None = None,
    servo_gain_policy: str = "rated_v1",
) -> dict:
    """Section 8 upgraded 3-way parameter consistency check: SysML (evaluated) <-> Derived Design <-> Modelica (evaluated).

    Unlike V13 literal matching, this evaluates derived expressions such as
    ``wheelInertia = 0.5 * wheelMass * radius ** 2`` and ``armCmDx = 0.5 * armDx``,
    plus dynamically recomputed net chassis mass / CoM / Steiner pitch inertia.
    """
    sysml_res = check_v14_sysml(sysml_source, audit=audit)
    if sysml_res["status"] != "PASS" or sysml_res["ir"] is None:
        return {
            "status": "FAIL",
            "comparison_mode": "evaluated",
            "issues": sysml_res["issues"],
            "mismatches": [],
            "checked_count": 0,
            "evaluated_expressions": {},
            "derived_chassis_params": {},
        }

    ir = sysml_res["ir"]
    if isinstance(requirements, dict):
        eff_policy = requirements.get("servo_gain_policy") or "legacy_fixed"
    else:
        eff_policy = servo_gain_policy or "rated_v1"
    sysml_vals, eval_exprs, derived_chassis, expected_arrays = _ir_expected_evaluated_values(
        ir, audit=audit, servo_gain_policy=eff_policy
    )
    mo_scalars, mo_arrays = eval_modelica_parameters(modelica_source)

    # Extract derived design / requirements parameter map
    design_vals: dict[str, float] = {}
    if isinstance(requirements, dict) and isinstance(requirements.get("parameters"), dict):
        for k, v in requirements["parameters"].items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                design_vals[k] = float(v)
    elif isinstance(derived_design, dict):
        mp = derived_design.get("入模数值参数") if isinstance(derived_design.get("入模数值参数"), dict) else derived_design
        if ir.backend_hint == "V13MultiBody":
            from .multibody_mapping import extract_multibody_mapping

            tmp_req = extract_multibody_mapping(
                derived_design if "入模数值参数" in derived_design else {"入模数值参数": mp},
                servo_gain_policy=eff_policy,
            )
            for k, v in tmp_req.get("parameters", {}).items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                    design_vals[k] = float(v)
        else:
            for k, v in mp.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                    design_vals[k] = float(v)

    def _close(a: float | None, b: float | None) -> bool:
        if a is None or b is None:
            return False
        return math.isclose(float(a), float(b), rel_tol=1e-7, abs_tol=1e-9)

    mismatches: list[dict] = []
    issues: list[str] = []
    checked_keys = sorted(sysml_vals.keys())
    for key in checked_keys:
        s_val = sysml_vals[key]
        d_val = design_vals.get(key)
        m_val = mo_scalars.get(key)
        d_ok = True if not design_vals else _close(s_val, d_val)
        m_ok = _close(s_val, m_val)
        if not (d_ok and m_ok):
            entry = {
                "parameter": key,
                "sysml_evaluated": s_val,
                "design_value": d_val,
                "modelica_evaluated": m_val,
                "formula": eval_exprs.get(key, {}).get("expr"),
            }
            mismatches.append(entry)
            issues.append(
                f"三方参数求值不一致 [{key}]：SysML={s_val!r}, 派生设计={d_val!r}, Modelica={m_val!r}"
            )

    # Also check totalVehicleMass if present in Modelica
    if ir.backend_hint == "V13MultiBody" and "totalVehicleMass" in mo_scalars:
        if not _close(float(ir.chassis.body_mass), mo_scalars["totalVehicleMass"]):
            mismatches.append({
                "parameter": "totalVehicleMass",
                "sysml_evaluated": float(ir.chassis.body_mass),
                "design_value": float(ir.chassis.body_mass),
                "modelica_evaluated": mo_scalars["totalVehicleMass"],
                "formula": None,
            })
            issues.append(
                f"三方参数求值不一致 [totalVehicleMass]：SysML={ir.chassis.body_mass!r}, Modelica={mo_scalars['totalVehicleMass']!r}"
            )

    # Terrain array consistency for V13MultiBody
    for arr_key in ("faces", "levels"):
        if arr_key in expected_arrays:
            exp_arr = expected_arrays[arr_key]
            got_arr = mo_arrays.get(arr_key)
            if got_arr is None or len(got_arr) != len(exp_arr) or not all(
                _close(a, b) for a, b in zip(exp_arr, got_arr)
            ):
                mismatches.append({
                    "parameter": arr_key,
                    "sysml_evaluated": exp_arr,
                    "design_value": exp_arr,
                    "modelica_evaluated": got_arr,
                    "formula": None,
                })
                issues.append(f"地形数组不一致 [{arr_key}]：SysML 派生={exp_arr} vs Modelica={got_arr}")

    return {
        "status": "PASS" if not mismatches else "FAIL",
        "comparison_mode": "evaluated",
        "backend": ir.backend_hint,
        "checked_count": len(checked_keys) + len(expected_arrays),
        "evaluated_expressions": eval_exprs,
        "derived_chassis_params": derived_chassis,
        "mismatches": mismatches,
        "issues": issues,
        "sysml_values": sysml_vals,
        "design_values": design_vals,
        "modelica_values": mo_scalars,
    }
