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
        from sysml_connections import check_connection_ports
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
