"""Lightweight eIDS provenance, hash integrity, traceability, and domain-hook checker.

Single responsibility (never duplicates ``generic_validator.py`` SysML topology checks):
- ``EIDS-01`` (ERROR): Every scalar value must carry a controlled ``value_origin``
  (``L0 | L1 | L2 | user | derived``) and a valid 16-hex SHA-256 ``value_hash`` matching its payload.
- ``EIDS-02`` (WARN): Requirement traceability coverage (missing ``satisfy`` or ``verify``).
- ``EIDS-03`` (Hookable): Extensible domain physics/interface rule hooks (M1b framework, M2 UAV rules).
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any, Callable, Sequence

from .model import (
    VALID_VALUE_ORIGINS,
    EidsValidationFinding,
    EidsView,
    compute_value_hash,
)

DomainPhysicsHook = Callable[[EidsView], list[EidsValidationFinding]]

_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")


@dataclass
class EidsCheckSummary:
    status: str  # "PASS" | "WARN" | "FAIL"
    error_count: int = 0
    warn_count: int = 0
    findings: list[EidsValidationFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error_count": self.error_count,
            "warn_count": self.warn_count,
            "findings": [asdict(f) for f in self.findings],
        }


def check_eids_view(
    view: EidsView,
    *,
    domain_hooks: Sequence[DomainPhysicsHook] = (),
    attach: bool = True,
) -> EidsCheckSummary:
    """Validate an ``EidsView`` for origin provenance, value hashes, traceability, and domain hooks."""
    findings: list[EidsValidationFinding] = []

    # --- EIDS-01: Controlled value_origin + SHA-256 value_hash integrity ---
    for val in view.values:
        target = f"{val.unit_id}.{val.field_key}"
        if not val.value_origin or val.value_origin not in VALID_VALUE_ORIGINS:
            findings.append(
                EidsValidationFinding(
                    rule_id="EIDS-01",
                    severity="ERROR",
                    target=target,
                    message=(
                        f"标量 {target} 缺少或使用了未受控的来源等级 value_origin={val.value_origin!r} "
                        f"（允许：{sorted(VALID_VALUE_ORIGINS)}）。"
                    ),
                    detail=f"value={val.value_text}",
                )
            )
        if not val.value_hash or not _HEX16_RE.fullmatch(val.value_hash):
            findings.append(
                EidsValidationFinding(
                    rule_id="EIDS-01",
                    severity="ERROR",
                    target=target,
                    message=f"标量 {target} 缺少有效的 16 位十六进制 SHA-256 value_hash（当前：{val.value_hash!r}）。",
                    detail=f"origin={val.value_origin}",
                )
            )
        else:
            expected_hash = compute_value_hash(val.unit_id, val.field_key, val.value_text, val.value_origin)
            if val.value_hash != expected_hash:
                findings.append(
                    EidsValidationFinding(
                        rule_id="EIDS-01",
                        severity="ERROR",
                        target=target,
                        message=(
                            f"标量 {target} 的 value_hash 校验失配（记录={val.value_hash}，期望={expected_hash}），"
                            "可能存在篡改或投影陈旧。"
                        ),
                        detail=f"value={val.value_text}, origin={val.value_origin}",
                    )
                )

    # --- EIDS-02: Requirement traceability coverage (satisfy + verify) ---
    satisfied_reqs = {
        tl.source_id for tl in view.trace_links if tl.link_type == "satisfy"
    }
    verified_reqs = {
        tl.source_id for tl in view.trace_links if tl.link_type == "verify"
    }
    for vc in view.verification_cases:
        for vr in vc.verified_reqs:
            verified_reqs.add(vr)

    for req in view.requirements:
        keys = {req.req_id, req.short_name, req.usage_name, req.def_name} - {""}
        has_sat = bool(keys & satisfied_reqs)
        has_ver = bool(keys & verified_reqs)
        if not has_sat:
            findings.append(
                EidsValidationFinding(
                    rule_id="EIDS-02",
                    severity="WARN",
                    target=req.req_id,
                    message=f"需求 {req.req_id}（{req.def_name}）缺少 satisfy 追溯链。",
                )
            )
        if not has_ver:
            findings.append(
                EidsValidationFinding(
                    rule_id="EIDS-02",
                    severity="WARN",
                    target=req.req_id,
                    message=f"需求 {req.req_id}（{req.def_name}）缺少 verification_case 验证追溯链。",
                )
            )

    # --- EIDS-03: Extensible domain physics / interface rule hooks ---
    for hook in domain_hooks:
        hook_findings = hook(view) or []
        for hf in hook_findings:
            rule_id = hf.rule_id or "EIDS-03"
            findings.append(
                EidsValidationFinding(
                    rule_id=rule_id,
                    severity=hf.severity,
                    target=hf.target,
                    message=hf.message,
                    detail=hf.detail,
                )
            )

    if attach:
        view.validations = list(findings)

    error_count = sum(1 for f in findings if f.severity.upper() == "ERROR")
    warn_count = sum(1 for f in findings if f.severity.upper() == "WARN")
    status = "FAIL" if error_count > 0 else ("WARN" if warn_count > 0 else "PASS")
    return EidsCheckSummary(
        status=status,
        error_count=error_count,
        warn_count=warn_count,
        findings=findings,
    )


__all__ = ["DomainPhysicsHook", "EidsCheckSummary", "check_eids_view"]
