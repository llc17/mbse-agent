"""Confirmed part connections in the supported SysML vehicle package layout."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import re


_ID = r"[A-Za-z_][A-Za-z0-9_]*"
_NAME = rf"(?:{_ID}|'{_ID}')"
_VISIBILITY = r"(?:(?:private|protected|public)\s+)?"
_IDENTIFICATION = rf"(?:<\s*(?P<short>{_NAME})\s*>\s*)?(?P<name>{_NAME})?"
_NONCODE = re.compile(
    rf'''//[^\r\n]*|(?:\bdoc(?:\s+{_NAME})?\s+)?/\*[\s\S]*?(?:\*/|\Z)'''
    r'''|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\ufeff'''
)
_DELIMITER = re.compile(r"[;{}]")
_PACKAGE = re.compile(rf"{_VISIBILITY}package\s+{_NAME}")
_SYSTEM = re.compile(rf"{_VISIBILITY}part\s+def\s+System")
_INSTANCE = re.compile(rf"{_VISIBILITY}part\s+system\s*:\s*System")
_PART = re.compile(rf"{_VISIBILITY}part\s+(?!def\b){_IDENTIFICATION}(?=\s*(?:[:\[=]|$))")
_CONNECTION = re.compile(rf"{_VISIBILITY}connection\s+(?!def\b)")
_PATH = rf"{_NAME}(?:\s*\.\s*{_NAME})*"
_CONNECT = re.compile(rf"connect\s+(?P<left>{_PATH})\s+to\s+(?P<right>{_PATH})")
_CONNECTION_DECLARATION = re.compile(
    rf"{_IDENTIFICATION}(?:\s*:\s*{_NAME}(?:\s*::\s*{_NAME})*)?\s+(?=connect\b)"
)


@dataclass(frozen=True)
class Member:
    header: str
    offset: int
    body: tuple | None
    end: int


@dataclass(frozen=True)
class Connector:
    names: tuple
    name_insertion: int | None
    anonymous: bool
    pair: tuple


@dataclass
class Connections:
    system: Member | None
    code: str
    missing_parts: list
    missing_connections: list
    conflicting_connections: list
    references: dict
    missing_rows: list
    legacy: list


def _mask(match):
    token = match[0]
    if re.fullmatch(rf"'{_ID}'", token):
        return token
    return re.sub(r"[^\r\n]", " ", token)


def _members(code):
    """Read immediate members by brace level and retain source offsets for insertion."""
    frames = [[]]
    openers = []
    start = 0
    for delimiter in _DELIMITER.finditer(code):
        pos = delimiter.start()
        prefix = code[start:pos]
        header = prefix.strip()
        offset = start + len(prefix) - len(prefix.lstrip())
        if delimiter[0] == "{":
            openers.append((header, offset))
            frames.append([])
        elif delimiter[0] == ";":
            if header:
                frames[-1].append(Member(header, offset, None, pos))
        else:
            if len(frames) == 1 or header:
                return None
            body = tuple(frames.pop())
            parent_header, parent_offset = openers.pop()
            if parent_header:
                frames[-1].append(Member(parent_header, parent_offset, body, pos))
        start = pos + 1
    if len(frames) != 1 or code[start:].strip():
        return None
    return frames[0]


def _aliases(match):
    return tuple(value for value in (match["short"], match["name"]) if value)


def _plain(name):
    return name.strip("'")


def _connector(member, aliases):
    header = member.header
    prefix = _CONNECTION.match(header)
    if prefix:
        link = _CONNECT.fullmatch(header, prefix.end())
        if link:
            return _edge((), None, False, link, aliases)
        ident = _CONNECTION_DECLARATION.match(header, prefix.end())
        link = _CONNECT.fullmatch(header, ident.end()) if ident else None
        if link:
            name_at = member.offset + ident.start("name") if ident["name"] and not ident["short"] else None
            return _edge(_aliases(ident), name_at, False, link, aliases)
        return None
    start = re.match(_VISIBILITY, header).end()
    link = _CONNECT.fullmatch(header, start)
    return _edge((), member.offset + start, True, link, aliases) if link else None


def _edge(names, name_insertion, anonymous, link, aliases):
    roots = tuple(_plain(re.match(_NAME, link[key])[0]) for key in ("left", "right"))
    pair = tuple(sorted(aliases[root] for root in roots)) if all(root in aliases for root in roots) else ()
    return Connector(names, name_insertion, anonymous, pair)


def _match_connectors(rows, connectors):
    expected = {row["编号"]: tuple(sorted(row["端点"])) for row in rows}
    explicit = defaultdict(list)
    other = defaultdict(list)
    for connector in connectors:
        claims = set(map(_plain, connector.names)) & expected.keys()
        if claims:
            for claim in claims:
                explicit[claim].append(connector.pair if len(claims) == 1 else ())
        else:
            other[connector.pair].append(connector)

    missing = defaultdict(list)
    conflicts = []
    for name, pair in expected.items():
        if name not in explicit:
            missing[pair].append(name)
        elif explicit[name] != [pair]:
            conflicts.append(name)

    repair = set()
    legacy = []
    for pair in missing.keys() | (other.keys() - {()}):
        slots, supplied = missing[pair], other[pair]
        if not supplied:
            repair.update(slots)
        elif len(supplied) == len(slots) == 1:
            legacy.append((slots[0], supplied[0]))
        else:
            conflicts.extend(slots or ["/".join(pair)])
    need = [row for row in rows if row["编号"] in repair]
    return need, sorted(set(conflicts)), sorted(legacy, key=lambda item: item[0])


def inspect_connections(source, candidate):
    design = candidate.get("整车设计", candidate)
    parts = [row["编号"] for row in design.get("部件", [])]
    rows = design.get("连接", [])
    code = _NONCODE.sub(_mask, source)
    root = _members(code)
    packages = [m for m in root or () if m.body is not None and _PACKAGE.fullmatch(m.header)]
    systems = [m for p in packages for m in p.body if m.body is not None and _SYSTEM.fullmatch(m.header)]
    if len(systems) != 1:
        return Connections(None, code, parts, [row["编号"] for row in rows], [], {}, [], [])
    system = systems[0]
    scope = next(p for p in packages if system in p.body)
    instances = [m for m in scope.body if _INSTANCE.fullmatch(m.header)]
    if len(instances) != 1:
        return Connections(None, code, parts, [row["编号"] for row in rows], [], {}, [], [])

    members = system.body + (instances[0].body or ())
    parts_members = [(member, decl) for member in members if (decl := _PART.match(member.header))]
    used = Counter(label for _, decl in parts_members for label in set(map(_plain, _aliases(decl))))
    expected_parts = set(parts)
    references = {}
    aliases = {}
    system_aliases = {}
    for member, decl in parts_members:
        names = _aliases(decl)
        plain = set(map(_plain, names))
        identified = plain & expected_parts
        if len(identified) == 1 and all(used[name] == 1 for name in plain):
            part = identified.pop()
            aliases.update({name: part for name in plain})
            if member in system.body:
                references[part] = names[-1]
                system_aliases.update({name: part for name in plain})

    missing_parts = [part for part in parts if part not in aliases.values()]
    connectors = []
    unsupported = []
    for member in members:
        if not re.match(rf"{_VISIBILITY}(?:connection|connect)\b", member.header):
            continue
        if re.match(rf"{_VISIBILITY}connection\s+def\b", member.header):
            continue
        connector = _connector(member, system_aliases if member in system.body else aliases)
        if connector:
            connectors.append(connector)
        else:
            unsupported.append(member.header)
    repaired, conflicts, legacy = _match_connectors(rows, connectors)
    missing = {row["编号"] for row in repaired} | set(conflicts)
    if rows:
        conflicts += unsupported
    return Connections(system, code, missing_parts, [row["编号"] for row in rows if row["编号"] in missing],
                       conflicts, references, repaired, legacy)


def _description(row, space, newline):
    fields = ("连接与运动", "安装与限位")
    lines = [f"{label}：{row[label]}" for label in fields if row.get(label)]
    if not lines:
        return ";"
    body = (newline + space + "     ").join(lines)
    return f" {{{newline}{space}    doc /* {body} */{newline}{space}}}"


def complete_confirmed_connections(source: str, candidate: dict) -> tuple[str, dict | None]:
    """Insert confirmed relationships where the source has unambiguous existing endpoints."""
    view = inspect_connections(source, candidate)
    if view.system is None or view.missing_parts or view.conflicting_connections:
        return source, None
    if not view.missing_rows and not view.legacy:
        return source, None
    edits = []
    rows = []
    identified = []
    for name, connector in view.legacy:
        if not re.fullmatch(_ID, name) or connector.name_insertion is None:
            return source, None
        value = f"connection {name} " if connector.anonymous else f"<{name}> "
        edits.append((connector.name_insertion, value))
        identified.append(name)

    if view.missing_rows:
        closing = view.system.end
        last_line = source.rfind("\n", 0, closing) + 1
        gap = source[last_line:closing]
        multiline_close = not gap.strip()
        insert_at = last_line if multiline_close else closing
        closing_indent = gap if multiline_close else ""
        space = closing_indent + "    "
        newline = "\r\n" if "\r\n" in source else "\n"
        block = []
        for row in view.missing_rows:
            name = row["编号"]
            data = (row.get("连接与运动", ""), row.get("安装与限位", ""))
            if (not re.fullmatch(_ID, name) or any(not isinstance(x, str) or "*/" in x for x in data)
                    or any(part not in view.references for part in row["端点"])):
                return source, None
            left, right = (view.references[part] for part in row["端点"])
            block.append(f"{space}connection {name} connect {left} to {right}{_description(row, space, newline)}")
            rows.append(name)
        prefix = "" if multiline_close else newline
        edits.append((insert_at, prefix + newline.join(block) + newline))

    effective = source
    for offset, value in sorted(edits, reverse=True):
        effective = effective[:offset] + value + effective[offset:]
    updated = inspect_connections(effective, candidate)
    if updated.missing_connections or updated.conflicting_connections or updated.legacy:
        return source, None
    return effective, {"kind": "confirmed_sysml_connections_v1", "inserted_connections": rows,
                       "identified_connections": identified}


def _safe_ascii_id(raw: str, fallback: str) -> str:
    text = str(raw).strip() if raw is not None else ""
    return text if re.fullmatch(_ID, text) else fallback


def _doc_clean(text: str) -> str:
    return str(text).replace("*/", "* /").replace("\r\n", " ").replace("\n", " ").strip()


def _format_attr_value(name: str, value) -> tuple[str, str]:
    if type(value) is int or (name == "stepCount" and float(value).is_integer()):
        return "Integer", str(int(value))
    return "Real", repr(float(value))


def build_sysml_skeleton(candidate: dict, parameters: dict, *, package_name: str = "VehicleDesign") -> str:
    """Deterministically generate a valid SysML v2 structural skeleton from confirmed design."""
    design = candidate.get("整车设计", candidate)
    parts = design.get("部件", [])
    connections = design.get("连接", [])

    part_ids = {}
    for idx, row in enumerate(parts, 1):
        raw_id = str(row["编号"]).strip()
        part_ids[raw_id] = _safe_ascii_id(raw_id, f"P{idx}")

    # Collect port names per part from confirmed connections.
    ports_by_part = {pid: [] for pid in part_ids.values()}
    conn_specs = []
    for idx, row in enumerate(connections, 1):
        cid = _safe_ascii_id(row["编号"], f"J{idx}")
        end_a_raw, end_b_raw = row["端点"]
        end_a = part_ids.get(str(end_a_raw).strip(), _safe_ascii_id(end_a_raw, f"PA{idx}"))
        end_b = part_ids.get(str(end_b_raw).strip(), _safe_ascii_id(end_b_raw, f"PB{idx}"))
        raw_ports = row.get("端点端口")
        if isinstance(raw_ports, list) and len(raw_ports) == 2 and all(
            isinstance(p, str) and re.fullmatch(_ID, p.strip()) for p in raw_ports
        ):
            port_a, port_b = raw_ports[0].strip(), raw_ports[1].strip()
        else:
            port_a, port_b = f"port_{cid}_a", f"port_{cid}_b"
        ports_by_part.setdefault(end_a, [])
        ports_by_part.setdefault(end_b, [])
        if port_a not in ports_by_part[end_a]:
            ports_by_part[end_a].append(port_a)
        if port_b not in ports_by_part[end_b]:
            ports_by_part[end_b].append(port_b)
        conn_specs.append((cid, end_a, port_a, end_b, port_b, row))

    lines = [
        f"package {_safe_ascii_id(package_name, 'VehicleDesign')} {{",
        "    private import ScalarValues::*;",
        "",
    ]

    for idx, row in enumerate(parts, 1):
        raw_id = str(row["编号"]).strip()
        pid = part_ids[raw_id]
        def_name = f"Part_{pid}"
        name_text = _doc_clean(row.get("名称", raw_id))
        qty = row.get("数量", 1)
        loc = _doc_clean(row.get("安装位置", ""))
        lines.append(f"    part def {def_name} {{")
        lines.append(f"        doc /* {raw_id}：{name_text}；数量 {qty}；安装位置：{loc} */")
        lines.append(f"        attribute quantity : Integer = {int(qty) if isinstance(qty, int) else 1};")
        for port_name in ports_by_part.get(pid, ()):
            lines.append(f"        port {port_name};")
        lines.append("    }")
        lines.append("")

    lines.append("    part def System {")
    for name, value in parameters.items():
        if re.fullmatch(_ID, str(name)):
            kind, literal = _format_attr_value(name, value)
            lines.append(f"        attribute {name} : {kind} = {literal};")
    if parameters:
        lines.append("")
    for row in parts:
        pid = part_ids[str(row["编号"]).strip()]
        lines.append(f"        part {pid} : Part_{pid};")
    if parts and conn_specs:
        lines.append("")
    for cid, end_a, port_a, end_b, port_b, row in conn_specs:
        notes = []
        for label in ("关节类型", "转轴与自由度", "驱动与反作用", "连接与运动", "安装与限位"):
            val = row.get(label)
            if isinstance(val, str) and val.strip():
                notes.append(f"{label}：{_doc_clean(val)}")
        if notes:
            lines.append(f"        connection {cid} connect {end_a}.{port_a} to {end_b}.{port_b} {{")
            lines.append(f"            doc /* {'；'.join(notes)} */")
            lines.append("        }")
        else:
            lines.append(f"        connection {cid} connect {end_a}.{port_a} to {end_b}.{port_b};")
    lines.append("    }")
    lines.append("    part system : System;")
    lines.append("}")
    return "\n".join(lines) + "\n"


def check_connection_ports(source: str, candidate: dict) -> list[str]:
    """Verify that connections with confirmed 端点端口 actually connect the confirmed part.port paths."""
    design = candidate.get("整车设计", candidate)
    connections = design.get("连接", [])
    code = _NONCODE.sub(_mask, source)
    issues = []
    for row in connections:
        raw_ports = row.get("端点端口")
        if not (isinstance(raw_ports, list) and len(raw_ports) == 2 and all(
            isinstance(p, str) and re.fullmatch(_ID, p.strip()) for p in raw_ports
        )):
            continue
        cid = str(row["编号"]).strip()
        end_a, end_b = (str(x).strip() for x in row["端点"])
        port_a, port_b = raw_ports[0].strip(), raw_ports[1].strip()
        pat_fwd = re.compile(
            rf"\bconnection\s+(?:<\s*{re.escape(cid)}\s*>\s*|{re.escape(cid)}\s+)"
            rf"[^;{{}}]*\bconnect\s+{re.escape(end_a)}\s*\.\s*{re.escape(port_a)}\s+to\s+{re.escape(end_b)}\s*\.\s*{re.escape(port_b)}\b"
        )
        pat_rev = re.compile(
            rf"\bconnection\s+(?:<\s*{re.escape(cid)}\s*>\s*|{re.escape(cid)}\s+)"
            rf"[^;{{}}]*\bconnect\s+{re.escape(end_b)}\s*\.\s*{re.escape(port_b)}\s+to\s+{re.escape(end_a)}\s*\.\s*{re.escape(port_a)}\b"
        )
        if not (pat_fwd.search(code) or pat_rev.search(code)):
            issues.append(f"SysML 连接 {cid} 缺少已确认的端口端点：{end_a}.{port_a} <-> {end_b}.{port_b}")
    return issues
