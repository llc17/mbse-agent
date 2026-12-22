"""按确认设计分别取得两种产品源码，保存服务回执与独立的内容检查。"""
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3

from .design_followup import SOURCE_REPAIRS, object_at, read_response, request, usage
from .design_generation import _local_sysml_syntax_issues, mapping
from .design_request import effective_max_output, estimate_prompt_tokens, json_bytes, project_model, save_files
from .design_review import load_confirmed_design
from .design_runtime import strict_json
from .design_tools import bound_sources, inside
from .model_settings import model_settings, streaming_settings
from .source_gate import check_source
from .sysml_connections import build_sysml_skeleton
from .v13_project_cli import cli_cmd, extract_compile_error_lines, extract_simulate_failure_summary, resolve_sources_dir


FILES = {"sysml": "model.sysml", "modelica": "model.mo"}
SYSML = """交付一个完整的 SysML v2 文本包。仅输出该源文件，从 package 至最后的右花括号，无代码围栏或说明。
包内使用 private import ScalarValues::*;，每条 import 均须显式声明可见性。
若用户消息中给出了「SysML结构骨架」，必须原样保留其中的 part def、port、映射 attribute（原名与精确十进制字面量）、
所有已确认部件用法（part）及所有连接用法（connection <编号> connect <端点A.端口A> to <端点B.端口B>）。
禁止删减连接、修改端口或将连接降级为布尔属性；在包内保留 part system : System;，逐项修复上次失败原因。"""
MODELICA = """交付一个可由 OpenModelica 1.25+ 编译的完整独立 Modelica 模型。纯源码，从 model 加给定名称
开始，到同名 end 和分号结束。无代码围栏、解释、推导或草稿。使用 SI 单位。
将映射内每个量以单独的 parameter Real 或 Integer 原名 = 数值; 声明；输出按清单命名为顶层标量并绑定实际计算值，
并保持标准核心物理标量契约（xBody、zBody、pitch、mechanicalEnergy、driveWork、dissipatedEnergy、energyResidualRatio）。
严格遵守 Modelica 语法：区分 equation 的 = 和 algorithm 的 :=，所有辅助函数定义在 model 内并显式传参，
对数组组件设置标量属性修饰时必须使用 each 修饰符（如 each start=0.0, each fixed=true）或等长数组字面量，
确保所有输出分支已赋值，不写未声明局部变量或外部文件调用。
严格按照本次「确认整车设计」的部件、连接、自由度、驱动/制动策略、接触与地形几何建立自由运动方程，
不得预先指定车体轨迹、写死通过时刻或用常数替代观测与能量可信度计算。
若涉及离散多段地形与车轮接触，相邻面共享的凸角只代表一个物理接触点，须按物理接触点去重后再累计力、功与弹性能。
若用户消息提供了「当前失败源码」，请在其基础上逐项精准修复「上次本语言失败」中列出的全部静态、解析与编译报错。"""


def digest(data):
    return sha256(data).hexdigest()


def check_pair(project, sources, candidate):
    manifest, key, files = bound_sources(project, sources)
    results = {lang: check_source(lang, files[lang].decode(), manifest, candidate) for lang in FILES}
    report = {"status": "PASS" if all(r["status"] == "PASS" for r in results.values()) else "FAIL",
              "design_sha256": manifest["design_sha256"], "manifest_sha256": key,
              "source_sha256": {lang: digest(files[lang]) for lang in FILES}, "languages": results}
    data = json_bytes(report)
    root = project / "源码检查"
    root.mkdir(exist_ok=True)
    folder = save_files(root, "检查", {"检查.json": data}, digest(data))
    return report, folder / "检查.json"


def extract_source(raw, language):
    message = strict_json(raw)["choices"][0]
    if message.get("finish_reason") != "stop":
        raise ValueError("本次源码回复未完整结束，已保留实际服务回执。")
    source = message.get("message", {}).get("content")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("本次源码回复缺少源文件内容。")
    fence = re.fullmatch(r"\s*```(?:sysml(?:v2)?|modelica)?[ \t]*\r?\n(.*?)\r?\n```\s*", source, re.S | re.I)
    if fence and "```" not in fence[1]:
        source = fence[1]
    return source.encode("utf-8")


def recorded_language(project, language, design_id, failed_key):
    matches = []
    for slot in sorted((project / "执行记录").glob("后续-[0-9][0-9]")):
        launch = object_at(slot / "启动.json")
        if SOURCE_REPAIRS.get(launch["动作"]) != language:
            continue
        payload = (slot / "出站请求.json").read_bytes()
        if digest(payload) != launch["请求SHA256"]:
            raise ValueError("源码动作的出站文件与记录不符。")
        binding = strict_json(strict_json(payload)["messages"][-1]["content"])
        if (binding.get("design_sha256"), binding.get("failed_manifest_sha256")) == (design_id, failed_key):
            matches.append((read_response(slot, digest(payload)), slot))
    if len(matches) > 1:
        raise ValueError("同一源码存在多份动作记录。")
    return matches[0] if matches else None


def save_language(project, language, raw, slot, manifest, candidate, failed_key):
    data = extract_source(raw, language)
    report = check_source(language, data.decode(), manifest, candidate)
    record = {"language": language, "design_sha256": manifest["design_sha256"],
              "failed_manifest_sha256": failed_key, "source_sha256": digest(data),
              "action": slot.name, "raw_sha256": digest(raw), "check": report}
    root = project / "分项源码" / failed_key
    root.mkdir(parents=True, exist_ok=True)
    metadata = json_bytes(record)
    path = save_files(root, language, {FILES[language]: data, "核查.json": metadata}, digest(metadata))
    print(f"{language} {report['status']}　{path}")
    for issue in report["issues"]:
        print(issue)
    return data, record


def _append_unique(items: list[str], value: str | None) -> None:
    if isinstance(value, str):
        text = value.strip()
        if text and text not in items:
            items.append(text)


def _adaptive_max_output(project: Path, model: str, messages: list[dict]) -> int | None:
    if not (project / "执行授权" / "共享预算.json").is_file():
        return None
    prompt_bound = estimate_prompt_tokens(messages)
    spent_fee = Decimal(0)
    spent_output = 0
    if (project / "执行记录").is_dir():
        try:
            spent = usage(project)
            spent_fee = spent["估算费用USD上界"]
            spent_output = spent["输出"]
        except (OSError, ValueError, KeyError):
            pass
    return effective_max_output(
        project,
        model=model,
        prompt_bound=prompt_bound,
        spent_fee=spent_fee,
        spent_output=spent_output,
    )


def _collect_ledger_failures(project: Path, manifest_sha: str, language: str) -> list[str]:
    """从工具账本收集目标 manifest_sha256 最新 parse / compile / simulate 失败证据。"""
    db = project / "执行记录" / "工具账本.sqlite"
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(db)
        try:
            rows = conn.execute(
                "SELECT operation, number, result FROM attempts "
                "WHERE operation IN ('parse', 'compile', 'simulate') ORDER BY number DESC"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    latest_by_op: dict[str, tuple[int, dict]] = {}
    for op, num, raw in rows:
        if op in latest_by_op or not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("manifest_sha256") == manifest_sha:
            latest_by_op[op] = (num, rec)

    issues: list[str] = []
    if language == "modelica":
        sim_entry = latest_by_op.get("simulate")
        if sim_entry is not None:
            sim_num, sim_rec = sim_entry
            if sim_rec.get("status") != "PASS":
                sim_summary = extract_simulate_failure_summary(sim_rec)
                if sim_summary:
                    _append_unique(issues, f"OpenModelica 仿真 #{sim_num} 失败：{sim_summary}")
                sim_reason = sim_rec.get("reason")
                if isinstance(sim_reason, str) and sim_reason.strip() and sim_reason.strip() not in sim_summary:
                    _append_unique(issues, f"OpenModelica 仿真 #{sim_num} 失败原因：{sim_reason.strip()}")
        comp_entry = latest_by_op.get("compile")
        if comp_entry is not None:
            comp_num, comp_rec = comp_entry
            if comp_rec.get("status") != "PASS":
                err_lines = extract_compile_error_lines(comp_rec)
                for line in err_lines:
                    _append_unique(issues, line)
                reason = comp_rec.get("reason")
                if isinstance(reason, str) and reason.strip() and (not err_lines or reason.strip() not in err_lines):
                    _append_unique(issues, f"OpenModelica 编译 #{comp_num} 失败：{reason.strip()}")
                for rb_key, label in (
                    ("compiled_parameter_readback", "编译参数读回"),
                    ("compiled_settings_readback", "编译设置读回"),
                    ("compiled_terrain_readback", "编译地形数组读回"),
                ):
                    rb = comp_rec.get(rb_key)
                    if isinstance(rb, dict) and rb.get("status") not in (None, "PASS"):
                        parts = []
                        if rb.get("different"):
                            parts.append("不一致=" + ",".join(str(x) for x in rb["different"]))
                        if rb.get("missing"):
                            parts.append("缺失=" + ",".join(str(x) for x in rb["missing"]))
                        if rb.get("extra"):
                            parts.append("多余=" + ",".join(str(x) for x in rb["extra"]))
                        if rb.get("reason"):
                            parts.append(str(rb["reason"]))
                        if parts:
                            _append_unique(issues, f"{label}未通过（{rb.get('status')}）：{'；'.join(parts)}")
        parse_entry = latest_by_op.get("parse")
        if parse_entry is not None:
            _, parse_rec = parse_entry
            if parse_rec.get("status") != "PASS":
                mo_info = parse_rec.get("modelica")
                if isinstance(mo_info, dict) and mo_info.get("status") not in (None, "PASS"):
                    for item in mo_info.get("issues", []):
                        _append_unique(issues, str(item))
                    _append_unique(issues, mo_info.get("reason"))
                pm = parse_rec.get("parameter_mapping")
                if isinstance(pm, dict) and pm.get("status") not in (None, "PASS"):
                    pm_reason = pm.get("reason")
                    if isinstance(pm_reason, str) and ("Modelica" in pm_reason or "modelica" in pm_reason.lower()):
                        _append_unique(issues, pm_reason)
                    missing = pm.get("missing_or_different")
                    expected = pm.get("expected")
                    mo_lits = pm.get("modelica_literals")
                    if isinstance(missing, list) and isinstance(expected, dict) and isinstance(mo_lits, dict):
                        mo_bad = [
                            name for name in missing
                            if name not in mo_lits or (
                                isinstance(expected.get(name), (int, float))
                                and isinstance(mo_lits.get(name), (int, float))
                                and not math.isclose(mo_lits[name], expected[name], rel_tol=1e-12, abs_tol=1e-12)
                            )
                        ]
                        if mo_bad:
                            _append_unique(issues, f"parse 阶段 Modelica 参数声明缺失或值不符：{', '.join(mo_bad)}")
                sysml_ok = isinstance(parse_rec.get("sysml"), dict) and parse_rec["sysml"].get("status") == "PASS"
                if not issues and sysml_ok:
                    _append_unique(issues, parse_rec.get("reason"))
    else:
        parse_entry = latest_by_op.get("parse")
        if parse_entry is not None:
            _, parse_rec = parse_entry
            if parse_rec.get("status") != "PASS":
                sysml_info = parse_rec.get("sysml")
                if isinstance(sysml_info, dict) and sysml_info.get("status") not in (None, "PASS"):
                    for item in sysml_info.get("issues", []):
                        _append_unique(issues, str(item))
                    if not sysml_info.get("issues") and sysml_info.get("failure_category"):
                        _append_unique(issues, f"SysML 解析失败：{sysml_info['failure_category']}")
                pm = parse_rec.get("parameter_mapping")
                if isinstance(pm, dict) and pm.get("status") not in (None, "PASS"):
                    pm_reason = pm.get("reason")
                    if isinstance(pm_reason, str) and ("SysML" in pm_reason or "sysml" in pm_reason.lower()):
                        _append_unique(issues, pm_reason)
                    missing = pm.get("missing_or_different")
                    expected = pm.get("expected")
                    sys_lits = pm.get("sysml_system_literals")
                    if isinstance(missing, list) and isinstance(expected, dict) and isinstance(sys_lits, dict):
                        sys_bad = [
                            name for name in missing
                            if name not in sys_lits or (
                                isinstance(expected.get(name), (int, float))
                                and isinstance(sys_lits.get(name), (int, float))
                                and not math.isclose(sys_lits[name], expected[name], rel_tol=1e-12, abs_tol=1e-12)
                            )
                        ]
                        if sys_bad:
                            _append_unique(issues, f"parse 阶段 SysML System 属性声明缺失或值不符：{', '.join(sys_bad)}")
                if not issues:
                    _append_unique(issues, parse_rec.get("reason"))
    return issues


def _correct_multibody_source(
    project,
    design_id,
    version,
    candidate,
    original,
    manifest,
    key,
    orig_files,
    language,
    *,
    issue=None,
):
    """共享预算下对 v13_multibody 多体装配包执行单语言纠错，保留 2/3 库、门禁版本、锁定骨架与血缘。"""
    if __package__:
        from .component_assembly import public_requirements
        from .multibody_assembly import (
            CONTROL_GATE_VERSION,
            MULTIBODY_MODELICA_REPAIR_SYSTEM,
            MULTIBODY_SYSML_REPAIR_SYSTEM,
            PRIMITIVES_LIBRARY_FILE,
            build_multibody_skeleton,
            check_multibody_sources,
            control_interface_summary,
            extract_control_reply,
            extract_control_sections,
            multibody_system_prompt,
            save_multibody_bundle,
        )
        from .source_gate import _mask
    else:
        from component_assembly import public_requirements
        from multibody_assembly import (
            CONTROL_GATE_VERSION,
            MULTIBODY_MODELICA_REPAIR_SYSTEM,
            MULTIBODY_SYSML_REPAIR_SYSTEM,
            PRIMITIVES_LIBRARY_FILE,
            build_multibody_skeleton,
            check_multibody_sources,
            control_interface_summary,
            extract_control_reply,
            extract_control_sections,
            multibody_system_prompt,
            save_multibody_bundle,
        )
        from source_gate import _mask

    comp = manifest["component_manifest"]
    libs_by_name = {
        entry["filename"]: entry["sha256"]
        for entry in comp.get("libraries", ())
        if isinstance(entry, dict) and "filename" in entry and "sha256" in entry
    }
    parent_has_primitives = PRIMITIVES_LIBRARY_FILE in libs_by_name
    parent_gate_version = comp.get("control_gate_version")

    orig_sysml_text = orig_files["sysml"].decode("utf-8-sig", errors="replace")
    orig_mo_text = orig_files["modelica"].decode("utf-8-sig", errors="replace")
    baseline = check_multibody_sources(orig_sysml_text, orig_mo_text, manifest, candidate)
    failure_items: list[str] = []
    for item in baseline["languages"].get(language, {}).get("issues", ()):
        _append_unique(failure_items, str(item))
    if language == "sysml":
        for item in _local_sysml_syntax_issues(orig_sysml_text):
            _append_unique(failure_items, item)
    for item in _collect_ledger_failures(project, key, language):
        _append_unique(failure_items, item)
    if isinstance(issue, str) and issue.strip():
        _append_unique(failure_items, f"用户补充纠错说明：{issue.strip()}")
    if not failure_items:
        raise ValueError(
            f"在多体源码 {original.name} 上未检出 {language} 的静态、解析、编译或仿真故障，且未提供 --issue 补充纠错说明。"
        )

    need, requirements = mapping(project, design_id, version)
    action = next(name for name, lang in SOURCE_REPAIRS.items() if lang == language)
    model_name = manifest["model_name"]
    mo_skeleton = build_multibody_skeleton(requirements, model_name)
    sysml_skeleton = build_sysml_skeleton(candidate, requirements["parameters"])
    try:
        cur_vars, cur_eqs = extract_control_sections(orig_mo_text)
    except ValueError:
        cur_vars, cur_eqs = "", ""

    selected = project_model(project)
    if language == "modelica":
        repair_system = multibody_system_prompt(
            MULTIBODY_MODELICA_REPAIR_SYSTEM,
            include_primitives=parent_has_primitives,
            gate_version=parent_gate_version,
        )
        user = {
            "design_sha256": design_id,
            "failed_manifest_sha256": key,
            "任务原文": need,
            "确认整车设计": candidate,
            "模型名": model_name,
            "数值与观测": public_requirements(requirements),
            "允许控制接口": control_interface_summary(requirements),
            "物理骨架": mo_skeleton,
            "上次失败control_vars": cur_vars,
            "上次失败control_equations": cur_eqs,
            "上次失败原因": failure_items,
        }
        messages = [
            {"role": "system", "content": repair_system},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))},
        ]
        max_out = _adaptive_max_output(project, selected, messages)
        body = {
            **streaming_settings(selected, max_tokens=max_out),
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        raw, slot = request(project, version["输入记录"], version["请求SHA256"], action, body)
        try:
            new_vars, new_eqs = extract_control_reply(raw)
        except ValueError as exc:
            err_msg = str(exc)
            if "正文为空" in err_msg or "回复为空" in err_msg:
                cmd = cli_cmd()
                raise ValueError(
                    f"模型本次回复正文为空（仅输出思考未输出 JSON 正文，finish=stop；原始回执见 {slot}）。"
                    f'请直接重试：{cmd} correct-source "{project.name}" --language modelica --issue "请直接输出严格合法非空JSON"'
                ) from exc
            raise
        new_sysml_bytes = orig_files["sysml"]
    else:
        user = {
            "design_sha256": design_id,
            "failed_manifest_sha256": key,
            "任务原文": need,
            "确认整车设计": candidate,
            "模型名": model_name,
            "数值与观测": public_requirements(requirements),
            "SysML结构骨架": sysml_skeleton,
            "上次失败SysML": orig_sysml_text,
            "上次失败原因": failure_items,
        }
        messages = [
            {"role": "system", "content": MULTIBODY_SYSML_REPAIR_SYSTEM},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))},
        ]
        max_out = _adaptive_max_output(project, selected, messages)
        body = {**streaming_settings(selected, max_tokens=max_out), "messages": messages}
        raw, slot = request(project, version["输入记录"], version["请求SHA256"], action, body)
        new_sysml_bytes = extract_source(raw, "sysml")
        new_vars, new_eqs = cur_vars, cur_eqs

    probe = {
        "planar_library_sha256": libs_by_name.get("V13Planar.mo", ""),
        "library_sha256": comp["library_sha256"],
        "probe_sha256": comp["probe_sha256"],
        "csv_sha256": comp.get("probe_csv_sha256", ""),
        "probe_dir": comp.get("probe_dir", ""),
    }

    def _load_primitives_probe():
        if __package__:
            from . import control_primitives_probe
        else:
            import control_primitives_probe
        return control_primitives_probe.ensure_primitives_probe(project)

    primitives_probe = None
    save_gate_version = parent_gate_version
    if parent_has_primitives:
        prim_meta = comp.get("primitives_probe") if isinstance(comp.get("primitives_probe"), dict) else {}
        if prim_meta.get("library_sha256") and prim_meta.get("probe_sha256"):
            primitives_probe = {
                "library_sha256": prim_meta["library_sha256"],
                "probe_sha256": prim_meta["probe_sha256"],
                "csv_sha256": prim_meta.get("csv_sha256", ""),
                "probe_dir": prim_meta.get("probe_dir", ""),
            }
        else:
            primitives_probe = _load_primitives_probe()
        save_gate_version = parent_gate_version or CONTROL_GATE_VERSION
    elif language == "modelica":
        uses_primitives = bool(
            re.search(r"\bV13ControlPrimitives\b", _mask(new_vars))
            or re.search(r"\bV13ControlPrimitives\b", _mask(new_eqs))
        )
        if uses_primitives:
            primitives_probe = _load_primitives_probe()
            save_gate_version = CONTROL_GATE_VERSION

    prior_actions = (
        dict(manifest["source_actions"])
        if isinstance(manifest.get("source_actions"), dict)
        else {}
    )
    prior_actions[language] = slot.name
    prior_repairs = list(comp.get("auto_repairs") or [])
    prior_repairs.append({
        "language": language,
        "slot": slot.name,
        "raw_sha256": digest(raw),
        "failed_manifest_sha256": key,
        "issues_before": failure_items,
    })

    folder, _, report = save_multibody_bundle(
        project,
        design_id,
        requirements,
        model_name=model_name,
        sysml_source=new_sysml_bytes,
        control_vars=new_vars,
        control_equations=new_eqs,
        probe=probe,
        candidate=candidate,
        request_action=comp.get("request_action") or slot.name,
        raw_sha256=comp.get("raw_sha256"),
        auto_repairs=prior_repairs,
        parent_manifest_sha256=key,
        extra_manifest={
            "failed_manifest_sha256": key,
            "repaired_language": language,
            "source_actions": prior_actions,
        },
        sysml_skeleton=sysml_skeleton,
        check_sysml_syntax=True,
        primitives_probe=primitives_probe,
        gate_version=save_gate_version,
    )
    print(f"通用多体双源码 {report['status']}　{folder}")
    if report["status"] == "PASS":
        print(f'下一步：{cli_cmd()} parse "{project.name}"')
    else:
        for lang, result in report["languages"].items():
            for item in result["issues"]:
                print(f"  {lang}: {item}")
    return int(report["status"] != "PASS")


def _correct_planar_component_source(
    project,
    design_id,
    version,
    candidate,
    original,
    manifest,
    key,
    orig_files,
    language,
    *,
    issue=None,
):
    """共享预算下对 V13Planar 组件装配包执行单语言纠错，保留 V13Planar.mo、component_manifest 与 terrain_mapping。"""
    if __package__:
        from .component_assembly import (
            LIBRARY as PLANAR_LIBRARY,
            MODEL as PLANAR_MODEL,
            ORIGINAL_SYSML,
            SYSML_IMPORT_DIFF,
            SYSML_SKELETON_REPAIR_SYSTEM,
            SYSTEM as PLANAR_SYSTEM,
            public_requirements,
            reports as planar_reports,
            sysml_import_artifacts,
            terrain_artifacts,
        )
    else:
        from component_assembly import (
            LIBRARY as PLANAR_LIBRARY,
            MODEL as PLANAR_MODEL,
            ORIGINAL_SYSML,
            SYSML_IMPORT_DIFF,
            SYSML_SKELETON_REPAIR_SYSTEM,
            SYSTEM as PLANAR_SYSTEM,
            public_requirements,
            reports as planar_reports,
            sysml_import_artifacts,
            terrain_artifacts,
        )

    comp = manifest.get("component_manifest")
    if (
        not isinstance(comp, dict)
        or comp.get("authority_mode") != "shared_budget"
        or comp.get("library_kind") not in (None, "", "v13_planar")
        or manifest.get("model_name") != PLANAR_MODEL
    ):
        cmd = cli_cmd()
        raise ValueError(
            f"源码 {original.name} 为不受支持的组件装配包，拒绝降级为独立自由源码纠错；"
            f"请改用 `{cmd} generate`、`{cmd} assemble` 或 `{cmd} generate --standalone`。"
        )

    lib_path = inside(original / PLANAR_LIBRARY, original)
    if not lib_path.is_file():
        cmd = cli_cmd()
        raise ValueError(
            f"V13Planar 组件装配目录 {original.name} 缺少 {PLANAR_LIBRARY}，拒绝降级为独立自由源码纠错；"
            f"请改用 `{cmd} generate` 或 `{cmd} generate --standalone`。"
        )
    library_bytes = lib_path.read_bytes()
    expected_lib_sha = comp.get("library_sha256")
    if expected_lib_sha and digest(library_bytes) != expected_lib_sha:
        raise ValueError(f"源码目录内的 {PLANAR_LIBRARY} 摘要与 component_manifest 不符，拒绝纠错。")

    product_mo_path = inside(original / "产品装配原文.mo", original)
    if not product_mo_path.is_file():
        cmd = cli_cmd()
        raise ValueError(
            f"V13Planar 组件装配目录 {original.name} 缺少 产品装配原文.mo，拒绝降级为独立自由源码纠错；"
            f"请改用 `{cmd} generate` 或 `{cmd} generate --standalone`。"
        )
    orig_product_mo = product_mo_path.read_bytes()

    orig_sysml_text = orig_files["sysml"].decode("utf-8-sig", errors="replace")
    baseline = planar_reports(manifest, orig_files["modelica"], orig_files["sysml"], candidate)
    failure_items: list[str] = []
    for item in baseline["languages"].get(language, {}).get("issues", ()):
        _append_unique(failure_items, str(item))
    if language == "sysml":
        for item in _local_sysml_syntax_issues(orig_sysml_text):
            _append_unique(failure_items, item)
    else:
        orig_terr = manifest.get("terrain_mapping")
        if isinstance(orig_terr, dict) and orig_terr.get("status") not in (None, "PASS"):
            terr_file = original / "地形映射.json"
            if terr_file.is_file():
                try:
                    _append_unique(failure_items, strict_json(terr_file.read_bytes()).get("reason"))
                except (OSError, ValueError):
                    pass
        _, cur_terr_prov, cur_terr_rep = terrain_artifacts(orig_product_mo, manifest["parameters"])
        if cur_terr_prov["status"] != "PASS":
            try:
                _append_unique(failure_items, strict_json(cur_terr_rep).get("reason"))
            except ValueError:
                _append_unique(failure_items, "地形映射重建未通过。")
    for item in _collect_ledger_failures(project, key, language):
        _append_unique(failure_items, item)
    if isinstance(issue, str) and issue.strip():
        _append_unique(failure_items, f"用户补充纠错说明：{issue.strip()}")
    if not failure_items:
        raise ValueError(
            f"在 V13Planar 组件装配源码 {original.name} 上未检出 {language} 的静态、解析、编译或仿真故障，且未提供 --issue 补充纠错说明。"
        )

    need, requirements = mapping(project, design_id, version)
    action = next(name for name, lang in SOURCE_REPAIRS.items() if lang == language)
    skeleton = build_sysml_skeleton(candidate, requirements["parameters"])
    skeleton_file = original / "SysML骨架.sysml"
    skeleton_bytes = skeleton_file.read_bytes() if skeleton_file.is_file() else skeleton.encode("utf-8")
    selected = project_model(project)

    if language == "modelica":
        user = {
            "design_sha256": design_id,
            "failed_manifest_sha256": key,
            "任务原文": need,
            "确认整车设计": candidate,
            "数值与观测": public_requirements(requirements),
            "library_sha256": comp.get("library_sha256") or digest(library_bytes),
            "上次失败Modelica": orig_product_mo.decode("utf-8-sig", errors="replace"),
            "上次失败原因": failure_items,
        }
        messages = [
            {"role": "system", "content": PLANAR_SYSTEM},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))},
        ]
        max_out = _adaptive_max_output(project, selected, messages)
        body = {**streaming_settings(selected, max_tokens=max_out), "messages": messages}
        raw, slot = request(project, version["输入记录"], version["请求SHA256"], action, body)
        new_product_mo = extract_source(raw, "modelica")
        eff_sysml = orig_files["sysml"]
        imp_map = manifest.get("sysml_import_mapping")
        raw_sysml_bytes = (
            (original / ORIGINAL_SYSML).read_bytes()
            if imp_map is not None and (original / ORIGINAL_SYSML).is_file()
            else None
        )
        imp_diff = (
            (original / SYSML_IMPORT_DIFF).read_bytes()
            if imp_map is not None and (original / SYSML_IMPORT_DIFF).is_file()
            else None
        )
    else:
        user = {
            "design_sha256": design_id,
            "failed_manifest_sha256": key,
            "任务原文": need,
            "确认整车设计": candidate,
            "数值与观测": public_requirements(requirements),
            "SysML结构骨架": skeleton,
            "上次失败SysML": orig_sysml_text,
            "上次失败原因": failure_items,
        }
        messages = [
            {"role": "system", "content": SYSML_SKELETON_REPAIR_SYSTEM},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))},
        ]
        max_out = _adaptive_max_output(project, selected, messages)
        body = {**streaming_settings(selected, max_tokens=max_out), "messages": messages}
        raw, slot = request(project, version["输入记录"], version["请求SHA256"], action, body)
        raw_sysml_bytes = extract_source(raw, "sysml")
        eff_sysml, imp_map, imp_diff = sysml_import_artifacts(raw_sysml_bytes)
        new_product_mo = orig_product_mo

    eff_mo, terr_prov, terr_report = terrain_artifacts(new_product_mo, requirements["parameters"])
    prior_actions = (
        dict(manifest["source_actions"])
        if isinstance(manifest.get("source_actions"), dict)
        else {}
    )
    prior_actions[language] = slot.name
    prior_repairs = list(comp.get("auto_repairs") or [])
    prior_repairs.append({
        "language": language,
        "slot": slot.name,
        "raw_sha256": digest(raw),
        "failed_manifest_sha256": key,
        "issues_before": failure_items,
    })
    new_comp = dict(comp)
    new_comp.update(
        authority_mode="shared_budget",
        design_sha256=design_id,
        library_sha256=comp.get("library_sha256") or digest(library_bytes),
        skeleton_sha256=digest(skeleton_bytes),
        auto_repairs=prior_repairs,
    )
    new_manifest = dict(
        requirements,
        model_name=PLANAR_MODEL,
        modelica_sha256=digest(eff_mo),
        sysml_sha256=digest(eff_sysml),
        component_manifest=new_comp,
        terrain_mapping=terr_prov,
        parent_manifest_sha256=key,
        failed_manifest_sha256=key,
        repaired_language=language,
        source_actions=prior_actions,
    )
    if imp_map is not None:
        new_manifest["sysml_import_mapping"] = imp_map

    report = planar_reports(new_manifest, eff_mo, eff_sysml, candidate)
    syntax_issues = _local_sysml_syntax_issues(eff_sysml.decode("utf-8", errors="replace"))
    if syntax_issues:
        report["languages"]["sysml"]["issues"].extend(syntax_issues)
        report["languages"]["sysml"]["status"] = "FAIL"
        report["status"] = "FAIL"
    if terr_prov["status"] != "PASS":
        report["languages"]["modelica"]["status"] = "FAIL"
        report["languages"]["modelica"]["issues"].append(strict_json(terr_report)["reason"])
        report["status"] = "FAIL"

    checks_bytes = json_bytes(report)
    new_manifest["checks_sha256"] = digest(checks_bytes)
    manifest_bytes = json_bytes(new_manifest)

    root = inside(project / "双源码", project)
    root.mkdir(exist_ok=True)
    files = {
        "manifest.json": manifest_bytes,
        "model.mo": eff_mo,
        "model.sysml": eff_sysml,
        PLANAR_LIBRARY: library_bytes,
        "SysML骨架.sysml": skeleton_bytes,
        "装配核查.json": checks_bytes,
        "产品装配原文.mo": new_product_mo,
        "地形映射.json": terr_report,
    }
    if imp_map is not None and raw_sysml_bytes is not None and imp_diff is not None:
        files.update({ORIGINAL_SYSML: raw_sysml_bytes, SYSML_IMPORT_DIFF: imp_diff})
    folder = save_files(root, "装配", files, digest(manifest_bytes))
    print(f"V13Planar 组件装配双源码 {report['status']}　{folder}")
    if report["status"] == "PASS":
        print(f'下一步：{cli_cmd()} parse "{project.name}"')
    else:
        for lang, result in report["languages"].items():
            for item in result["issues"]:
                print(f"  {lang}: {item}")
    return int(report["status"] != "PASS")


def correct_source(project, design_id, language, *, sources=None, issue=None):
    version = load_confirmed_design(project, design_id)["设计版本"]
    candidate = version["整车候选"]
    try:
        grant = object_at(project / "执行授权" / "双源码纠错.json")
    except FileNotFoundError:
        grant = None

    if grant is not None:
        failed_key = grant["失败清单SHA256"]
        if grant["设计SHA256"] != design_id or not re.fullmatch("[0-9a-f]{64}", failed_key):
            raise ValueError("设计与本轮纠错授权不符。")
        original = inside(project / "双源码" / ("生成-" + failed_key), project)
        manifest, key, _ = bound_sources(project, original)
        if (key, manifest["design_sha256"]) != (failed_key, design_id):
            raise ValueError("原失败源码与本轮绑定不符。")
        baseline, _ = check_pair(project, original, candidate)
        if baseline["languages"][language]["status"] != "FAIL":
            raise ValueError("在原件上没有检出本次要纠正的语言故障。")
        previous = {}
        if language == "modelica":
            prior = recorded_language(project, "sysml", design_id, key)
            if prior is None:
                raise ValueError("须先完成本轮 SysML 纠错。")
            previous["sysml"] = save_language(project, "sysml", *prior, manifest, candidate, key)
            if previous["sysml"][1]["check"]["status"] != "PASS":
                raise ValueError("首份源码内容验收失败，本轮停止。")
        need, requirements = mapping(project, design_id, version)
        action = next(name for name, lang in SOURCE_REPAIRS.items() if lang == language)
        receipt = recorded_language(project, language, design_id, key)
        if receipt is None:
            user = {"design_sha256": design_id, "failed_manifest_sha256": key, "任务原文": need,
                    "确认整车设计": candidate, "模型名": manifest["model_name"],
                    "数值与观测": {k: v for k, v in requirements.items() if k != "source"},
                    "上次本语言失败": baseline["languages"][language]["issues"]}
            if language == "sysml" and requirements.get("parameters"):
                user["SysML结构骨架"] = build_sysml_skeleton(candidate, requirements["parameters"])
            selected = project_model(project)
            body = {**streaming_settings(selected),
                    "messages": [{"role": "system", "content": SYSML if language == "sysml" else MODELICA},
                                 {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))}]}
            receipt = request(project, version["输入记录"], version["请求SHA256"], action, body)
        previous[language] = save_language(project, language, *receipt, manifest, candidate, key)
        if previous[language][1]["check"]["status"] != "PASS":
            return 1
        if language == "modelica":
            files = {FILES[lang]: previous[lang][0] for lang in FILES}
            combined = dict(requirements, model_name=manifest["model_name"], failed_manifest_sha256=key,
                            source_actions={lang: previous[lang][1]["action"] for lang in FILES})
            combined.update({lang + "_sha256": digest(previous[lang][0]) for lang in FILES})
            files["manifest.json"] = json_bytes(combined)
            folder = save_files(project / "双源码", "生成", files, digest(files["manifest.json"]))
            report, path = check_pair(project, folder, candidate)
            print(f"双源码 {report['status']}　{folder}\n核查　{path}")
            return int(report["status"] != "PASS")
        return 0

    # 现行共享预算闭环：按目标源码汇总静态门禁 + 工具账本（parse/compile 报错）+ 可选 --issue，支持单语言独立纠错
    original = inside(sources, project) if sources is not None else inside(resolve_sources_dir(project, None), project)
    manifest, key, orig_files = bound_sources(project, original)
    if manifest["design_sha256"] != design_id:
        raise ValueError("待纠错源码与确认设计不符。")

    comp_meta = manifest.get("component_manifest")
    if isinstance(comp_meta, dict) and comp_meta.get("library_kind") == "v13_multibody":
        return _correct_multibody_source(
            project, design_id, version, candidate, original, manifest, key, orig_files, language, issue=issue
        )
    if "component_manifest" in manifest:
        if (
            isinstance(comp_meta, dict)
            and comp_meta.get("authority_mode") == "shared_budget"
            and comp_meta.get("library_kind") in (None, "", "v13_planar")
        ):
            return _correct_planar_component_source(
                project, design_id, version, candidate, original, manifest, key, orig_files, language, issue=issue
            )
        cmd = cli_cmd()
        raise ValueError(
            f"源码 {original.name} 为组件装配包（含 component_manifest，非共享预算 V13Planar/V13MultiBody 装配），"
            f"不支持通过 `{cmd} correct-source` 走独立自由源码纠错（会破坏组件库与地形映射绑定）；"
            f"请改用 `{cmd} generate`、`{cmd} assemble` 或 `{cmd} generate --standalone`。"
        )

    baseline, _ = check_pair(project, original, candidate)
    failure_items: list[str] = []
    for item in baseline["languages"][language]["issues"]:
        _append_unique(failure_items, str(item))
    if language == "sysml":
        for item in _local_sysml_syntax_issues(orig_files["sysml"].decode("utf-8-sig", errors="replace")):
            _append_unique(failure_items, item)
    for item in _collect_ledger_failures(project, key, language):
        _append_unique(failure_items, item)
    if isinstance(issue, str) and issue.strip():
        _append_unique(failure_items, f"用户补充纠错说明：{issue.strip()}")
    if not failure_items:
        raise ValueError(
            f"在源码 {original.name} 上未检出 {language} 的静态、解析、编译或仿真故障，且未提供 --issue 补充纠错说明。"
        )

    need, requirements = mapping(project, design_id, version)
    action = next(name for name, lang in SOURCE_REPAIRS.items() if lang == language)
    failed_source_text = orig_files[language].decode("utf-8-sig")
    user = {
        "design_sha256": design_id,
        "failed_manifest_sha256": key,
        "任务原文": need,
        "确认整车设计": candidate,
        "模型名": manifest["model_name"],
        "数值与观测": {k: v for k, v in requirements.items() if k != "source"},
        "当前失败源码": failed_source_text,
        "上次本语言失败": failure_items,
    }
    if language == "sysml" and requirements.get("parameters"):
        user["SysML结构骨架"] = build_sysml_skeleton(candidate, requirements["parameters"])

    selected = project_model(project)
    messages = [
        {"role": "system", "content": SYSML if language == "sysml" else MODELICA},
        {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))},
    ]
    max_out = _adaptive_max_output(project, selected, messages)
    body = {**streaming_settings(selected, max_tokens=max_out), "messages": messages}
    receipt = request(project, version["输入记录"], version["请求SHA256"], action, body)
    repaired_bytes, record = save_language(project, language, *receipt, manifest, candidate, key)
    if record["check"]["status"] != "PASS":
        return 1
    if language == "sysml":
        syntax_issues = _local_sysml_syntax_issues(repaired_bytes.decode("utf-8-sig", errors="replace"))
        if syntax_issues:
            for syntax_err in syntax_issues:
                print(syntax_err)
            return 1

    other_lang = "modelica" if language == "sysml" else "sysml"
    updated_sources = {language: repaired_bytes, other_lang: orig_files[other_lang]}
    files = {FILES[lang]: updated_sources[lang] for lang in FILES}
    skeleton_file = original / "SysML骨架.sysml"
    if skeleton_file.is_file():
        files["SysML骨架.sysml"] = skeleton_file.read_bytes()

    prior_actions = (
        dict(manifest["source_actions"])
        if isinstance(manifest.get("source_actions"), dict)
        else {}
    )
    slot_name = record["action"]
    prior_actions[language] = slot_name
    combined = dict(
        requirements,
        model_name=manifest["model_name"],
        request_action=manifest.get("request_action") or slot_name,
        parent_manifest_sha256=key,
        failed_manifest_sha256=key,
        repaired_language=language,
        source_actions=prior_actions,
    )
    combined.update({lang + "_sha256": digest(updated_sources[lang]) for lang in FILES})
    files["manifest.json"] = json_bytes(combined)
    root = project / "双源码"
    root.mkdir(exist_ok=True)
    folder = save_files(root, "生成", files, digest(files["manifest.json"]))
    report, path = check_pair(project, folder, candidate)
    print(f"双源码 {report['status']}　{folder}\n核查　{path}")
    if report["status"] == "PASS":
        print(f'下一步：{cli_cmd()} parse "{project.name}"')
    else:
        for lang, result in report["languages"].items():
            for item in result["issues"]:
                print(f"  {lang}: {item}")
    return int(report["status"] != "PASS")


def run_source_command(args, project):
    if args.command == "correct-source":
        return correct_source(
            project,
            args.design,
            args.language,
            sources=getattr(args, "sources", None),
            issue=getattr(args, "issue", None),
        )
    candidate = load_confirmed_design(project, args.design)["设计版本"]["整车候选"]
    manifest, _, _ = bound_sources(project, args.sources)
    if manifest["design_sha256"] != args.design:
        raise ValueError("待检查源码与确认设计不符。")
    report, path = check_pair(project, args.sources, candidate)
    print(f"{report['status']}　{path}")
    for lang, result in report["languages"].items():
        print(lang, result["status"], *result["issues"], sep="\n")
    return int(report["status"] != "PASS")
