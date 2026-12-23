"""Lightweight eIDS provenance, hash integrity, port/traceability, and domain-hook checker.

Rules:
- ``EIDS-01`` (ERROR):
  1. Optional stale-projection sync check against ``expected_source_sha256``;
  2. Every scalar value must carry a controlled ``value_origin`` (``L0|L1|L2|user|derived``)
     and a valid 16-hex SHA-256 ``value_hash`` matching its payload.
- ``EIDS-02`` (ERROR & WARN):
  1. ERROR for dangling referenced ports in ``interfaces`` / ``flows``;
  2. WARN for orphan (unconnected) ports and multi-source fan-in onto the same ``in`` port;
  3. WARN for missing requirement ``satisfy`` or ``verify`` traceability coverage.
- ``EIDS-03`` (Hookable): Extensible domain physics/interface rule hooks.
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
    expected_source_sha256: str | None = None,
) -> EidsCheckSummary:
    """Validate an ``EidsView`` for source sync, provenance, value hashes, ports, traceability, and hooks."""
    findings: list[EidsValidationFinding] = []

    # --- EIDS-01a: Stale projection source_sha256 check ---
    if expected_source_sha256 is not None and str(expected_source_sha256).strip():
        expected_sha = str(expected_source_sha256).strip()
        recorded_sha = str(view.meta.get("source_sha256") or "").strip()
        if not recorded_sha or recorded_sha != expected_sha:
            findings.append(
                EidsValidationFinding(
                    rule_id="EIDS-01",
                    severity="ERROR",
                    target="meta.source_sha256",
                    message=(
                        f"eIDS 投影陈旧：记录的 source_sha256（{recorded_sha[:12] or '缺失'}）与当前 "
                        f"model.sysml 摘要（{expected_sha[:12]}）不一致，请重新投影。"
                    ),
                    detail=f"recorded={recorded_sha}, expected={expected_sha}",
                )
            )

    # --- EIDS-01b: Controlled value_origin + SHA-256 value_hash integrity ---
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

    # --- EIDS-02a: Port referential integrity (dangling ERROR, orphan WARN, multi-source in-port WARN) ---
    port_by_id = {p.port_id: p for p in view.ports}
    connected_ports: set[str] = set()
    sources_by_target_port: dict[str, set[str]] = {}

    def _record_directed_fanin(ep_a: str, ep_b: str) -> None:
        if ep_a not in port_by_id or ep_b not in port_by_id:
            return
        dir_a = port_by_id[ep_a].direction.strip().lower()
        dir_b = port_by_id[ep_b].direction.strip().lower()
        if dir_b == "in" and dir_a != "in":
            sources_by_target_port.setdefault(ep_b, set()).add(ep_a)
        elif dir_a == "in" and dir_b != "in":
            # Symmetric SysML interface `connect inPort to outPort`: ep_a is the actual receiving `in` port
            sources_by_target_port.setdefault(ep_a, set()).add(ep_b)
        else:
            if dir_b == "in":
                sources_by_target_port.setdefault(ep_b, set()).add(ep_a)
            if dir_a == "in":
                sources_by_target_port.setdefault(ep_a, set()).add(ep_b)

    for iface in view.interfaces:
        src_pid = f"{iface.source_unit}.{iface.source_port}" if (iface.source_unit and iface.source_port) else ""
        tgt_pid = f"{iface.target_unit}.{iface.target_port}" if (iface.target_unit and iface.target_port) else ""
        if src_pid:
            if src_pid not in port_by_id:
                findings.append(
                    EidsValidationFinding(
                        rule_id="EIDS-02",
                        severity="ERROR",
                        target=iface.interface_id,
                        message=f"接口 {iface.interface_id} 引用了不存在的源端口 {src_pid}。",
                    )
                )
            else:
                connected_ports.add(src_pid)
        if tgt_pid:
            if tgt_pid not in port_by_id:
                findings.append(
                    EidsValidationFinding(
                        rule_id="EIDS-02",
                        severity="ERROR",
                        target=iface.interface_id,
                        message=f"接口 {iface.interface_id} 引用了不存在的目标端口 {tgt_pid}。",
                    )
                )
            else:
                connected_ports.add(tgt_pid)
        _record_directed_fanin(src_pid, tgt_pid)

    for fl in view.flows:
        src_pid = f"{fl.source_unit}.{fl.source_port}" if (fl.source_unit and fl.source_port) else ""
        tgt_pid = f"{fl.target_unit}.{fl.target_port}" if (fl.target_unit and fl.target_port) else ""
        if src_pid:
            if src_pid not in port_by_id:
                findings.append(
                    EidsValidationFinding(
                        rule_id="EIDS-02",
                        severity="ERROR",
                        target=fl.flow_id,
                        message=f"流 {fl.flow_id} 引用了不存在的源端口 {src_pid}。",
                    )
                )
            else:
                connected_ports.add(src_pid)
        if tgt_pid:
            if tgt_pid not in port_by_id:
                findings.append(
                    EidsValidationFinding(
                        rule_id="EIDS-02",
                        severity="ERROR",
                        target=fl.flow_id,
                        message=f"流 {fl.flow_id} 引用了不存在的目标端口 {tgt_pid}。",
                    )
                )
            else:
                connected_ports.add(tgt_pid)
        _record_directed_fanin(src_pid, tgt_pid)

    if view.ports and (view.interfaces or view.flows):
        for p in view.ports:
            if p.port_id not in connected_ports:
                findings.append(
                    EidsValidationFinding(
                        rule_id="EIDS-02",
                        severity="WARN",
                        target=p.port_id,
                        message=f"孤立端口 {p.port_id} 未被任何接口或流连接。",
                    )
                )

    for tgt_pid, srcs in sorted(sources_by_target_port.items()):
        pt = port_by_id.get(tgt_pid)
        if pt is not None and pt.direction.lower() == "in" and len(srcs) > 1:
            findings.append(
                EidsValidationFinding(
                    rule_id="EIDS-02",
                    severity="WARN",
                    target=tgt_pid,
                    message=f"输入端口 {tgt_pid} 存在多源并接（{', '.join(sorted(srcs))}）。",
                    detail=f"source_count={len(srcs)}",
                )
            )

    # --- EIDS-02b: Requirement traceability coverage (satisfy + verify) ---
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
