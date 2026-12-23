"""Independent SysML v2 reserved keyword list and identifier validators for ``mbse_core``.

Zero dependency on ``v14_*``. Explicitly guards empirically observed parser pitfall keywords
such as ``ref`` and ``frame``.
"""

from __future__ import annotations

import re

IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SHORT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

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


def is_sysml_reserved(name: str) -> bool:
    return name in SYSML_RESERVED_WORDS


def check_sysml_identifier(name: str, *, role: str = "identifier") -> list[str]:
    errors: list[str] = []
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{role} 标识符为空。")
        return errors
    if not IDENTIFIER_RE.fullmatch(name):
        errors.append(f"{role} 标识符 {name!r} 不符合 ^[A-Za-z_][A-Za-z0-9_]*$ 规范。")
    if name in SYSML_RESERVED_WORDS:
        errors.append(f"{role} 标识符 {name!r} 命中 SysML v2 保留字（含 ref/frame 等高危保留字），禁止使用。")
    return errors


def check_sysml_short_name(short_name: str, *, role: str = "element") -> list[str]:
    errors: list[str] = []
    if not isinstance(short_name, str) or not short_name.strip():
        errors.append(f"{role} 短名不能为空。")
        return errors
    if not SHORT_NAME_RE.fullmatch(short_name):
        errors.append(f"{role} 短名 {short_name!r} 不符合 ^[A-Za-z][A-Za-z0-9_]*$ 规范。")
    if short_name in SYSML_RESERVED_WORDS:
        errors.append(f"{role} 短名 {short_name!r} 命中 SysML v2 保留字。")
    return errors


__all__ = [
    "IDENTIFIER_RE",
    "SHORT_NAME_RE",
    "SYSML_RESERVED_WORDS",
    "check_sysml_identifier",
    "check_sysml_short_name",
    "is_sysml_reserved",
]
