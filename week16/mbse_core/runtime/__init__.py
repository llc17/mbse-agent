"""V15 runtime infrastructure (project identity store & safety boundaries)."""

from __future__ import annotations

from .project_store import (
    LEGACY_STAIR_CLIMBER_DOMAIN,
    PROJECT_MANIFEST_FILENAME,
    PROJECT_SCHEMA_VERSION,
    PROJECTS_ROOT,
    READONLY_LEGACY_DIRS,
    WEEK16_ROOT,
    ProjectIdentityError,
    ProjectManifest,
    ProjectPathError,
    ReadonlyLegacyPathError,
    assert_writable_project_dir,
    is_readonly_legacy_path,
    list_projects_with_identity,
    read_project_manifest,
    resolve_project_path,
    validate_project_name,
    write_project_manifest,
)

__all__ = [
    "LEGACY_STAIR_CLIMBER_DOMAIN",
    "PROJECT_MANIFEST_FILENAME",
    "PROJECT_SCHEMA_VERSION",
    "PROJECTS_ROOT",
    "READONLY_LEGACY_DIRS",
    "WEEK16_ROOT",
    "ProjectIdentityError",
    "ProjectManifest",
    "ProjectPathError",
    "ReadonlyLegacyPathError",
    "assert_writable_project_dir",
    "is_readonly_legacy_path",
    "list_projects_with_identity",
    "read_project_manifest",
    "resolve_project_path",
    "validate_project_name",
    "write_project_manifest",
]
