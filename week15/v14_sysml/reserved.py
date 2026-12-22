"""SysML v2 & V13 Modelica reserved word lists and identifier checks."""

from __future__ import annotations

import re

IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SHORT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

# SysML v2 / KerML reserved keywords (forbidden as user identifiers / port names / short names).
SYSML_RESERVED_WORDS: frozenset[str] = frozenset({
    "about", "abstract", "accept", "action", "actor", "after", "alias", "all",
    "allocate", "allocation", "analysis", "and", "as", "assert", "assign",
    "assume", "at", "attribute", "behavior", "bind", "binding", "bool", "by",
    "calc", "case", "chains", "class", "classifier", "comment", "composite",
    "concern", "conjugate", "conjugates", "conjugation", "connect", "connection",
    "connector", "const", "constraint", "crosses", "datatype", "decide", "def",
    "default", "dependency", "derived", "differences", "disjoining", "disjoint",
    "do", "doc", "else", "end", "entry", "enum", "event", "exhibit", "exit",
    "expose", "expr", "false", "feature", "featured", "featuring", "filter",
    "first", "flow", "for", "fork", "frame", "from", "function", "hastype",
    "if", "implies", "import", "in", "include", "individual", "inout",
    "interaction", "interface", "intersects", "inv", "inverse", "istype", "item",
    "join", "language", "library", "locale", "loop", "member", "merge",
    "message", "meta", "metaclass", "metadata", "multiplicity", "namespace",
    "new", "nonunique", "not", "null", "objective", "occurrence", "of", "or",
    "ordered", "out", "package", "parallel", "part", "perform", "port",
    "portion", "predicate", "private", "protected", "public", "redefines",
    "redefinition", "ref", "references", "render", "rendering", "rep",
    "require", "requirement", "return", "satisfy", "send", "snapshot",
    "specializes", "specialization", "stakeholder", "standard", "state", "step",
    "struct", "subclassification", "subject", "subsets", "subsetting",
    "succession", "terminate", "then", "timeslice", "to", "transition", "true",
    "type", "typed", "typing", "unions", "until", "use", "variant", "variation",
    "verification", "verify", "via", "view", "viewpoint", "when", "while", "xor",
})

# V13 Modelica keywords, built-in types, and V13MultiBody / V13Planar reserved top-level symbols
# (synchronized with week14/multibody_schema.py RESERVED_IDS and multibody_mapping.py _FORBIDDEN_NAMES).
MODELICA_RESERVED_WORDS: frozenset[str] = frozenset({
    "world", "chassis", "ledger", "time", "车架", "V13ControlPrimitives",
    "model", "parameter", "Real", "Integer", "Boolean", "String",
    "algorithm", "and", "annotation", "assert", "block", "break", "class",
    "connect", "connector", "constant", "constrainedby", "der", "discrete",
    "each", "else", "elseif", "elsewhen", "encapsulated", "end", "enumeration",
    "equation", "expandable", "extends", "external", "false", "final", "flow",
    "for", "function", "if", "import", "impure", "in", "initial", "inner",
    "input", "loop", "not", "operator", "or", "outer", "output", "package",
    "partial", "protected", "public", "pure", "record", "redeclare",
    "replaceable", "return", "stream", "then", "true", "type", "when", "while",
    "within",
    # V13 mapping forbidden names
    "quantity", "faces", "levels", "totalVehicleMass", "MB", "Modelica",
    "V13MultiBody", "V13Planar",
})

# Library-level built-in types that should not be shadowed by part/port instance names.
LIBRARY_RESERVED_TYPES: frozenset[str] = frozenset({
    "MountPort", "Chassis", "Payload", "Wheel", "SwingArm", "Slider",
    "RevoluteJoint", "PrismaticJoint", "FixedJoint", "Locked", "Equivalent",
    "BackendHint", "JudgeBinding", "ClimbingVehicle", "SimulationJudge",
})

ALL_RESERVED_WORDS: frozenset[str] = SYSML_RESERVED_WORDS | MODELICA_RESERVED_WORDS


def is_sysml_reserved(name: str) -> bool:
    """Return True if *name* is a SysML v2 / KerML reserved keyword."""
    return name in SYSML_RESERVED_WORDS


def is_modelica_reserved(name: str) -> bool:
    """Return True if *name* is a V13 Modelica reserved keyword or top-level symbol."""
    return name in MODELICA_RESERVED_WORDS


def is_valid_identifier(name: str, *, allow_chassis: bool = False, check_modelica: bool = True) -> bool:
    """Return True if *name* is a legal non-reserved identifier."""
    if not isinstance(name, str) or not IDENTIFIER_RE.fullmatch(name):
        return False
    if name in SYSML_RESERVED_WORDS:
        return False
    if check_modelica:
        if allow_chassis and name == "chassis":
            return True
        if name in MODELICA_RESERVED_WORDS:
            return False
    return True


def check_identifier(
    name: str,
    *,
    role: str = "component",
    allow_chassis: bool = False,
    check_modelica: bool = True,
) -> list[str]:
    """Return a list of human-readable errors if *name* violates identifier/reserved rules."""
    errors: list[str] = []
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{role} 标识符为空或非字符串。")
        return errors
    if not IDENTIFIER_RE.fullmatch(name):
        errors.append(f"{role} 标识符 {name!r} 不符合 ^[A-Za-z_][A-Za-z0-9_]*$ 规范。")
    if name in SYSML_RESERVED_WORDS:
        errors.append(f"{role} 标识符 {name!r} 命中 SysML v2 保留字黑名单，禁止使用。")
    if check_modelica and not (allow_chassis and name == "chassis"):
        if name in MODELICA_RESERVED_WORDS:
            errors.append(f"{role} 标识符 {name!r} 命中 V13 Modelica 保留字黑名单，禁止使用。")
    return errors


def check_short_name(short_name: str, *, role: str = "element") -> list[str]:
    """Validate a SysML short name like P1, J1, R_INTRUSION."""
    errors: list[str] = []
    if not isinstance(short_name, str) or not short_name.strip():
        errors.append(f"{role} 短名不能为空。")
        return errors
    if not SHORT_NAME_RE.fullmatch(short_name):
        errors.append(f"{role} 短名 {short_name!r} 不符合 ^[A-Za-z][A-Za-z0-9_]*$ 规范。")
    if short_name in SYSML_RESERVED_WORDS:
        errors.append(f"{role} 短名 {short_name!r} 命中 SysML v2 保留字黑名单。")
    return errors
