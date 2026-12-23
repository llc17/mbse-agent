"""V15 lightweight eIDS engine (``eids_view.json`` projection, checks, and clean-room SQLite export)."""

from .checker import DomainPhysicsHook, EidsCheckSummary, check_eids_view
from .cli import run_eids_check_cli, run_export_eids_db_cli
from .exporter import (
    STANDARD_TABLES,
    STANDARD_VIEWS,
    EidsExportReport,
    export_eids_sqlite,
)
from .model import (
    EIDS_AUTHORITY,
    EIDS_SCHEMA_VERSION,
    VALID_VALUE_ORIGINS,
    EidsField,
    EidsFlow,
    EidsInterface,
    EidsItem,
    EidsPort,
    EidsRequirement,
    EidsTraceLink,
    EidsUnit,
    EidsValidationFinding,
    EidsValue,
    EidsVerificationCase,
    EidsView,
    compute_value_hash,
)
from .projector import DEFAULT_CORE_FIELD_KEYS, project_generic_ir_to_eids

__all__ = [
    "DEFAULT_CORE_FIELD_KEYS",
    "DomainPhysicsHook",
    "EIDS_AUTHORITY",
    "EIDS_SCHEMA_VERSION",
    "EidsCheckSummary",
    "EidsExportReport",
    "EidsField",
    "EidsFlow",
    "EidsInterface",
    "EidsItem",
    "EidsPort",
    "EidsRequirement",
    "EidsTraceLink",
    "EidsUnit",
    "EidsValidationFinding",
    "EidsValue",
    "EidsVerificationCase",
    "EidsView",
    "STANDARD_TABLES",
    "STANDARD_VIEWS",
    "VALID_VALUE_ORIGINS",
    "check_eids_view",
    "compute_value_hash",
    "export_eids_sqlite",
    "project_generic_ir_to_eids",
    "run_eids_check_cli",
    "run_export_eids_db_cli",
]
