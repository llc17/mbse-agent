"""第六段组件测试、产品装配与整车工具共用的绑定和限额。"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import sqlite3

if __package__:
    from . import design_tools as tools
    from .model_settings import MODEL, MAX_OUTPUT_TOKENS
else:
    import design_tools as tools
    from model_settings import MODEL, MAX_OUTPUT_TOKENS

ACTION = "组件整车装配"
MODULES = tools.ROOT / "modules"


def grant(project):
    folder = tools.inside(project / "执行授权", project)
    record = json.loads(tools.inside(folder / "组件装配.json", folder).read_bytes())
    shared = json.loads(tools.inside(folder / "共享预算.json", folder).read_bytes())
    caps = {"请求次数": 1, "请求超时秒": 600,
            "组件编译次数": 1, "组件仿真次数": 1, "整车解析次数": 1, "整车编译次数": 1,
            "整车仿真次数": 1, "编译超时秒": 600, "仿真超时秒": 600}
    try:
        fee = Decimal(str(record.get("费用USD", 0)))
        shared_fee = Decimal(str(shared.get("费用USD", 0)))
    except InvalidOperation as exc:
        raise ValueError("组件装配授权的金额字段无效。") from exc
    if record.get("模型") == MODEL:
        budget_matches = ((shared.get("项目"), shared.get("模型")) == (project.name, MODEL)
                          and bool(record.get("用户批准记录")) and fee.is_finite() and shared_fee.is_finite()
                          and 0 < fee <= shared_fee
                          and type(record.get("输入token")) is int
                          and 0 < record["输入token"] <= min(shared["输入token"], shared["单次输入"])
                          and type(record.get("输出token")) is int
                          and MAX_OUTPUT_TOKENS <= record["输出token"] <= min(shared["输出token"], shared["单次输出"]))
    else:
        # Kept for reconstructing products already assembled under the previous approval.
        caps.update(输入token=60000, 输出token=12000)
        budget_matches = (record.get("模型") == "deepseek-v4-pro" and record.get("批准原文") == "调整"
                          and fee == Decimal("0.13"))
    if (record.get("项目") != project.name or record.get("状态") != "已批准"
            or not record.get("编号") or record.get("共享预算编号") != shared["编号"]
            or shared.get("状态") != "已批准" or not budget_matches
            or any(type(record.get(k)) is not int or record[k] != v for k, v in caps.items())
            or any(not isinstance(record.get(k), str) or not tools.DIGEST.fullmatch(record[k])
                   for k in ("设计SHA256", "SysMLSHA256", "失败ModelicaSHA256"))):
        raise ValueError("项目的组件装配授权与批准范围不符。")
    start, end, original_start, original_end = (
        datetime.fromisoformat(obj[key]) for obj, key in ((record, "开始UTC"), (record, "截止UTC"),
                                                          (shared, "开始UTC"), (shared, "截止UTC")))
    if (any(t.tzinfo is None for t in (start, end, original_start, original_end))
            or not original_start <= start < end <= original_end or (end-start).total_seconds() > 7200):
        raise ValueError("组件装配窗口超出原授权或两小时上限。")
    return record


def live_window(permission):
    start = datetime.fromisoformat(permission["开始UTC"])
    deadline = datetime.fromisoformat(permission["截止UTC"])
    if not start <= datetime.now(timezone.utc) < deadline:
        raise ValueError("组件装配执行窗口尚未开启或已经关闭。")
    return deadline


def scope_sha(project, phase):
    permission = grant(project)
    keys = ("编号", "共享预算编号", "项目", "设计SHA256", "失败ModelicaSHA256", "SysMLSHA256")
    return sha256(json.dumps([phase, *(permission[k] for k in keys)], ensure_ascii=False).encode()).hexdigest()


def probe_results(project):
    database = tools.inside(project / "执行记录" / "工具账本.sqlite", project)
    if not database.is_file():
        return {}
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT operation, number, result FROM attempts WHERE authority_sha256=?",
                                  (scope_sha(project, "component-probe"),)).fetchall()
    finally:
        connection.close()
    if len({name for name, _, _ in rows}) != len(rows) or any(raw is None for _, _, raw in rows):
        raise ValueError("组件测试已有未完成或重复登记，须先核对原进程。")
    return {name: (number, json.loads(raw)) for name, number, raw in rows}


def probe_pass(project):
    result = probe_results(project)
    if any(result.get(name, (None, {}))[1].get("status") != "PASS" for name in ("compile", "simulate")):
        raise ValueError("组件测试尚无编译、仿真均通过的实测回执。")
    compiled, simulation = result["compile"][1], result["simulate"][1]
    work = tools.inside(compiled["build_path"], tools.build_root(project))
    lib_hash = tools.digest_file(MODULES / "V13Planar.mo")
    probe_hash = tools.digest_file(MODULES / "V13ComponentProbe.mo")
    if (any(r.get("library_sha256") != lib_hash or r.get("probe_sha256") != probe_hash
            for r in (compiled, simulation)) or simulation.get("dependency_attempt") != result["compile"][0]
            or not simulation.get("checks") or not all(c.get("pass") for c in simulation["checks"].values())):
        raise ValueError("组件库或组件测试与通过的行为记录不符。")
    for path, digest in ((work / "V13Planar.mo", lib_hash), (work / "V13ComponentProbe.mo", probe_hash),
                         (compiled["executable"], compiled["executable_sha256"]),
                         (simulation["csv_path"], simulation["csv_sha256"])):
        if tools.digest_file(tools.inside(path, work)) != digest:
            raise ValueError("组件测试证据字节与登记摘要不符。")
    return simulation


def request_grant(project, body, estimate, records):
    permission = grant(project)
    live_window(permission)
    if any(meta["动作"] == ACTION for _, meta in records):
        raise ValueError("本次组件整车装配只批准一个产品请求。")
    if (permission["模型"] != MODEL or type(body.get("max_tokens")) is not int
            or body["max_tokens"] != MAX_OUTPUT_TOKENS or body["max_tokens"] > permission["输出token"]
            or estimate > permission["输入token"] or body.get("model") != permission["模型"]):
        raise ValueError("组件整车装配请求超过批准的模型或 token 限额。")
    probe = probe_pass(project)
    message = body["messages"][-1]
    binding = json.loads(message["content"])
    expected = {"design_sha256": permission["设计SHA256"], "failed_modelica_sha256": permission["失败ModelicaSHA256"],
                "sysml_sha256": permission["SysMLSHA256"], "library_sha256": probe["library_sha256"]}
    if message.get("role") != "user" or any(binding.get(k) != v for k, v in expected.items()):
        raise ValueError("出站请求未绑定已确认设计、既有源码或实测组件。")
    return permission
