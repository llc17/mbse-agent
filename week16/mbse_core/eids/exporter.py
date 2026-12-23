"""Independent, zero-leakage unidirectional SQLite exporter for ``EidsView``.

Clean-room generic relational schema:
- 12 normalized tables (``meta``, ``units``, ``fields``, ``unit_values``, ``ports``, ``items``,
  ``interfaces``, ``flows``, ``requirements``, ``verification_cases``, ``trace_links``,
  ``validation_results``) with ``PRAGMA foreign_keys = ON``:
  - Strict ``INSERT`` on ``unit_values`` (no silent overwrite of duplicate keys);
  - Nullable foreign keys ``source_port_id`` / ``target_port_id`` on ``interfaces`` & ``flows``
    referencing ``ports(port_id)`` (empty strings mapped to SQL ``NULL``);
  - Nullable foreign key ``flows.item_ref`` referencing ``items(name)`` (empty string -> ``NULL``);
  - ``requirements.margin`` exposed in both ``requirements`` and ``v_requirement_coverage``.
- 3 read-only summary views (``v_unit_dictionary``, ``v_requirement_coverage``,
  ``v_validation_findings``) verified via SQL queries before atomic swap into place.
Zero dependency on ``v14_*`` and zero content copied from ``week16/ids/``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from .model import EidsView

STANDARD_TABLES: tuple[str, ...] = (
    "meta",
    "units",
    "fields",
    "unit_values",
    "ports",
    "items",
    "interfaces",
    "flows",
    "requirements",
    "verification_cases",
    "trace_links",
    "validation_results",
)

STANDARD_VIEWS: tuple[str, ...] = (
    "v_unit_dictionary",
    "v_requirement_coverage",
    "v_validation_findings",
)

_DDL_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE units (
    unit_id TEXT PRIMARY KEY,
    short_name TEXT NOT NULL DEFAULT '',
    def_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'unit',
    equivalent_count INTEGER NOT NULL DEFAULT 1,
    equivalent_members_json TEXT NOT NULL DEFAULT '[]',
    equivalent_note TEXT NOT NULL DEFAULT '',
    doc TEXT NOT NULL DEFAULT ''
);

CREATE TABLE fields (
    field_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    data_type TEXT NOT NULL DEFAULT 'Real',
    unit TEXT NOT NULL DEFAULT '',
    is_ext INTEGER NOT NULL DEFAULT 0 CHECK (is_ext IN (0, 1)),
    scope TEXT NOT NULL DEFAULT 'unit',
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE unit_values (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id TEXT NOT NULL REFERENCES units(unit_id) ON DELETE CASCADE,
    field_key TEXT NOT NULL REFERENCES fields(field_key) ON DELETE CASCADE,
    value_text TEXT NOT NULL DEFAULT '',
    value_type TEXT NOT NULL DEFAULT 'Real',
    value_origin TEXT NOT NULL DEFAULT '',
    origin_ref TEXT NOT NULL DEFAULT '',
    locked INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
    lock_source TEXT NOT NULL DEFAULT '',
    value_hash TEXT NOT NULL DEFAULT '',
    source_line INTEGER NOT NULL DEFAULT 0,
    UNIQUE(unit_id, field_key)
);

CREATE TABLE ports (
    port_id TEXT PRIMARY KEY,
    unit_id TEXT NOT NULL REFERENCES units(unit_id) ON DELETE CASCADE,
    port_name TEXT NOT NULL,
    port_def TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT '',
    conjugated INTEGER NOT NULL DEFAULT 0 CHECK (conjugated IN (0, 1)),
    category TEXT NOT NULL DEFAULT 'generic',
    item_types_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE items (
    item_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    attributes_json TEXT NOT NULL DEFAULT '{}',
    doc TEXT NOT NULL DEFAULT ''
);

CREATE TABLE interfaces (
    interface_id TEXT PRIMARY KEY,
    short_name TEXT NOT NULL DEFAULT '',
    usage_name TEXT NOT NULL DEFAULT '',
    interface_def TEXT NOT NULL DEFAULT '',
    source_unit TEXT NOT NULL REFERENCES units(unit_id) ON DELETE CASCADE,
    source_port TEXT NOT NULL,
    source_port_id TEXT REFERENCES ports(port_id) ON DELETE CASCADE,
    target_unit TEXT NOT NULL REFERENCES units(unit_id) ON DELETE CASCADE,
    target_port TEXT NOT NULL,
    target_port_id TEXT REFERENCES ports(port_id) ON DELETE CASCADE,
    category TEXT NOT NULL DEFAULT 'mech_load'
);

CREATE TABLE flows (
    flow_id TEXT PRIMARY KEY,
    short_name TEXT NOT NULL DEFAULT '',
    item_name TEXT NOT NULL DEFAULT '',
    item_ref TEXT REFERENCES items(name) ON DELETE RESTRICT,
    source_unit TEXT NOT NULL REFERENCES units(unit_id) ON DELETE CASCADE,
    source_port TEXT NOT NULL,
    source_port_id TEXT REFERENCES ports(port_id) ON DELETE CASCADE,
    source_feature TEXT NOT NULL DEFAULT '',
    target_unit TEXT NOT NULL REFERENCES units(unit_id) ON DELETE CASCADE,
    target_port TEXT NOT NULL,
    target_port_id TEXT REFERENCES ports(port_id) ON DELETE CASCADE,
    target_feature TEXT NOT NULL DEFAULT ''
);

CREATE TABLE requirements (
    req_id TEXT PRIMARY KEY,
    short_name TEXT NOT NULL DEFAULT '',
    def_name TEXT NOT NULL DEFAULT '',
    usage_name TEXT NOT NULL DEFAULT '',
    doc TEXT NOT NULL DEFAULT '',
    constraint_expr TEXT NOT NULL DEFAULT '',
    judge_metric_key TEXT NOT NULL DEFAULT '',
    judge_unit_scale REAL NOT NULL DEFAULT 1.0,
    auto_verifiable INTEGER NOT NULL DEFAULT 1 CHECK (auto_verifiable IN (0, 1)),
    verify_status TEXT NOT NULL DEFAULT 'NOT_RUN',
    measured_value TEXT NOT NULL DEFAULT '',
    margin REAL,
    eval_detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE verification_cases (
    case_id TEXT PRIMARY KEY,
    def_name TEXT NOT NULL DEFAULT '',
    subject_name TEXT NOT NULL DEFAULT '',
    subject_type TEXT NOT NULL DEFAULT '',
    verified_reqs_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'NOT_RUN',
    scenario_count INTEGER NOT NULL DEFAULT 0,
    pass_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE trace_links (
    link_id TEXT PRIMARY KEY,
    link_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE validation_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id TEXT NOT NULL,
    severity TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE VIEW v_unit_dictionary AS
SELECT
    u.unit_id,
    u.short_name,
    u.def_name,
    u.display_name AS unit_display_name,
    u.category AS unit_category,
    u.equivalent_count,
    v.field_key,
    f.display_name AS field_display_name,
    f.data_type,
    f.unit AS physical_unit,
    f.is_ext,
    v.value_text,
    v.value_origin,
    v.origin_ref,
    v.locked,
    v.value_hash,
    v.source_line
FROM unit_values v
JOIN units u ON u.unit_id = v.unit_id
JOIN fields f ON f.field_key = v.field_key
ORDER BY u.unit_id, v.field_key;

CREATE VIEW v_requirement_coverage AS
SELECT
    r.req_id,
    r.short_name,
    r.def_name,
    r.usage_name,
    r.doc,
    r.constraint_expr,
    r.judge_metric_key,
    r.auto_verifiable,
    r.verify_status,
    r.measured_value,
    r.margin,
    (SELECT COUNT(*) FROM trace_links tl
     WHERE tl.link_type = 'satisfy'
       AND tl.source_id IN (r.req_id, r.short_name, r.usage_name, r.def_name)) AS satisfy_count,
    (SELECT COUNT(*) FROM trace_links tl
     WHERE tl.link_type = 'verify'
       AND tl.source_id IN (r.req_id, r.short_name, r.usage_name, r.def_name)) AS verify_count,
    CASE
        WHEN (SELECT COUNT(*) FROM trace_links tl
              WHERE tl.link_type = 'satisfy'
                AND tl.source_id IN (r.req_id, r.short_name, r.usage_name, r.def_name)) > 0
         AND (SELECT COUNT(*) FROM trace_links tl
              WHERE tl.link_type = 'verify'
                AND tl.source_id IN (r.req_id, r.short_name, r.usage_name, r.def_name)) > 0
        THEN 'COVERED'
        WHEN (SELECT COUNT(*) FROM trace_links tl
              WHERE tl.link_type IN ('satisfy', 'verify')
                AND tl.source_id IN (r.req_id, r.short_name, r.usage_name, r.def_name)) > 0
        THEN 'PARTIAL'
        ELSE 'UNCOVERED'
    END AS coverage_status
FROM requirements r
ORDER BY r.req_id;

CREATE VIEW v_validation_findings AS
SELECT
    id,
    rule_id,
    severity,
    target,
    message,
    detail
FROM validation_results
ORDER BY
    CASE severity WHEN 'ERROR' THEN 0 WHEN 'WARN' THEN 1 ELSE 2 END,
    rule_id,
    target;
"""


@dataclass
class EidsExportReport:
    db_path: Path
    table_count: int
    view_count: int
    table_row_counts: dict[str, int]
    view_row_counts: dict[str, int]
    foreign_keys_ok: bool
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["db_path"] = str(self.db_path)
        return d


def _nullable_port_id(unit_id: str, port_name: str) -> str | None:
    u = str(unit_id or "").strip()
    p = str(port_name or "").strip()
    if not u or not p:
        return None
    return f"{u}.{p}"


def _nullable_str(raw: str | None) -> str | None:
    s = str(raw or "").strip()
    return s if s else None


def export_eids_sqlite(view: EidsView, out_path: Path | str) -> EidsExportReport:
    """Unidirectionally export *view* into a fresh atomic 12-table + 3-view SQLite database."""
    target = Path(out_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.executescript(_DDL_SQL)
            conn.execute("PRAGMA foreign_keys = ON;")

            # 1. meta
            meta_rows = [
                ("schema_version", view.schema_version),
                ("authority", view.authority),
                ("domain", view.domain),
            ]
            for mk, mv in sorted(view.meta.items()):
                meta_rows.append((str(mk), json.dumps(mv, ensure_ascii=False) if isinstance(mv, (dict, list)) else str(mv)))
            conn.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", meta_rows)

            # 2. units
            for u in view.units:
                conn.execute(
                    "INSERT INTO units (unit_id, short_name, def_name, display_name, category, "
                    "equivalent_count, equivalent_members_json, equivalent_note, doc) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        u.unit_id,
                        u.short_name,
                        u.def_name,
                        u.display_name,
                        u.category,
                        int(u.equivalent_count),
                        json.dumps(u.equivalent_members, ensure_ascii=False),
                        u.equivalent_note,
                        u.doc,
                    ),
                )

            # 3. fields (auto-register any field referenced in values if omitted from fields list)
            known_fields: set[str] = set()
            for f in view.fields:
                known_fields.add(f.field_key)
                conn.execute(
                    "INSERT INTO fields (field_key, display_name, data_type, unit, is_ext, scope, description) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        f.field_key,
                        f.display_name or f.field_key,
                        f.data_type,
                        f.unit,
                        1 if f.is_ext else 0,
                        f.scope,
                        f.description,
                    ),
                )
            for v in view.values:
                if v.field_key not in known_fields:
                    known_fields.add(v.field_key)
                    conn.execute(
                        "INSERT INTO fields (field_key, display_name, data_type, unit, is_ext, scope, description) "
                        "VALUES (?, ?, ?, '', 1, 'unit', '')",
                        (v.field_key, v.field_key, v.value_type),
                    )

            # 4. unit_values (strict INSERT: duplicate (unit_id, field_key) fails loudly)
            for v in view.values:
                conn.execute(
                    "INSERT INTO unit_values (unit_id, field_key, value_text, value_type, "
                    "value_origin, origin_ref, locked, lock_source, value_hash, source_line) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        v.unit_id,
                        v.field_key,
                        v.value_text,
                        v.value_type,
                        v.value_origin,
                        v.origin_ref,
                        1 if v.locked else 0,
                        v.lock_source,
                        v.value_hash,
                        int(v.source_line),
                    ),
                )

            # 5. ports
            for p in view.ports:
                conn.execute(
                    "INSERT INTO ports (port_id, unit_id, port_name, port_def, direction, conjugated, category, item_types_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        p.port_id,
                        p.unit_id,
                        p.port_name,
                        p.port_def,
                        p.direction,
                        1 if p.conjugated else 0,
                        p.category,
                        json.dumps(p.item_types, ensure_ascii=False),
                    ),
                )

            # 6. items
            for it in view.items:
                conn.execute(
                    "INSERT INTO items (item_id, name, attributes_json, doc) VALUES (?, ?, ?, ?)",
                    (it.item_id, it.name, json.dumps(it.attributes, ensure_ascii=False), it.doc),
                )

            # 7. interfaces (strict nullable FK on source_port_id & target_port_id)
            for iface in view.interfaces:
                conn.execute(
                    "INSERT INTO interfaces (interface_id, short_name, usage_name, interface_def, "
                    "source_unit, source_port, source_port_id, target_unit, target_port, target_port_id, category) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        iface.interface_id,
                        iface.short_name,
                        iface.usage_name,
                        iface.interface_def,
                        iface.source_unit,
                        iface.source_port,
                        _nullable_port_id(iface.source_unit, iface.source_port),
                        iface.target_unit,
                        iface.target_port,
                        _nullable_port_id(iface.target_unit, iface.target_port),
                        iface.category,
                    ),
                )

            # 8. flows (strict nullable FKs on item_ref, source_port_id & target_port_id; "" -> NULL)
            for fl in view.flows:
                conn.execute(
                    "INSERT INTO flows (flow_id, short_name, item_name, item_ref, source_unit, source_port, "
                    "source_port_id, source_feature, target_unit, target_port, target_port_id, target_feature) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        fl.flow_id,
                        fl.short_name,
                        fl.item_name,
                        _nullable_str(fl.item_name),
                        fl.source_unit,
                        fl.source_port,
                        _nullable_port_id(fl.source_unit, fl.source_port),
                        fl.source_feature,
                        fl.target_unit,
                        fl.target_port,
                        _nullable_port_id(fl.target_unit, fl.target_port),
                        fl.target_feature,
                    ),
                )

            # 9. requirements
            for r in view.requirements:
                conn.execute(
                    "INSERT INTO requirements (req_id, short_name, def_name, usage_name, doc, constraint_expr, "
                    "judge_metric_key, judge_unit_scale, auto_verifiable, verify_status, measured_value, margin, eval_detail) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        r.req_id,
                        r.short_name,
                        r.def_name,
                        r.usage_name,
                        r.doc,
                        r.constraint_expr,
                        r.judge_metric_key,
                        float(r.judge_unit_scale),
                        1 if r.auto_verifiable else 0,
                        r.verify_status,
                        r.measured_value,
                        float(r.margin) if r.margin is not None else None,
                        r.eval_detail,
                    ),
                )

            # 10. verification_cases
            for vc in view.verification_cases:
                conn.execute(
                    "INSERT INTO verification_cases (case_id, def_name, subject_name, subject_type, "
                    "verified_reqs_json, status, scenario_count, pass_count, fail_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        vc.case_id,
                        vc.def_name,
                        vc.subject_name,
                        vc.subject_type,
                        json.dumps(vc.verified_reqs, ensure_ascii=False),
                        vc.status,
                        int(vc.scenario_count),
                        int(vc.pass_count),
                        int(vc.fail_count),
                    ),
                )

            # 11. trace_links
            for tl in view.trace_links:
                conn.execute(
                    "INSERT INTO trace_links (link_id, link_type, source_id, target_id, note) VALUES (?, ?, ?, ?, ?)",
                    (tl.link_id, tl.link_type, tl.source_id, tl.target_id, tl.note),
                )

            # 12. validation_results
            for vf in view.validations:
                conn.execute(
                    "INSERT INTO validation_results (rule_id, severity, target, message, detail) VALUES (?, ?, ?, ?, ?)",
                    (vf.rule_id, vf.severity, vf.target, vf.message, vf.detail),
                )

            conn.commit()

            # Self-check FK integrity + query all 12 tables and 3 views
            fk_issues = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_issues:
                raise RuntimeError(f"SQLite foreign_key_check failed: {fk_issues}")

            table_counts: dict[str, int] = {}
            for tbl in STANDARD_TABLES:
                row = conn.execute(f"SELECT COUNT(*) FROM {tbl};").fetchone()
                table_counts[tbl] = int(row[0]) if row else 0

            view_counts: dict[str, int] = {}
            for vw in STANDARD_VIEWS:
                rows = conn.execute(f"SELECT * FROM {vw};").fetchall()
                view_counts[vw] = len(rows)
        finally:
            conn.close()

        os.replace(str(tmp_path), str(target))
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        return EidsExportReport(
            db_path=target,
            table_count=len(STANDARD_TABLES),
            view_count=len(STANDARD_VIEWS),
            table_row_counts=table_counts,
            view_row_counts=view_counts,
            foreign_keys_ok=True,
            sha256=digest,
        )
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


__all__ = [
    "EidsExportReport",
    "STANDARD_TABLES",
    "STANDARD_VIEWS",
    "export_eids_sqlite",
]
