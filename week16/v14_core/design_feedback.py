"""从用户给定的正向轮缘比例控制规格，用安全 AST 与 Decimal 5 点采样复算候选中的限幅反馈。"""

import ast
from decimal import Decimal, InvalidOperation
import re


NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
POS_NUMBER = r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
RIM = r"(?:v_rim(?:__[A-Za-z0-9_\u0370-\u03ff\u4e00-\u9fff]+|_[A-Za-z0-9_\u0370-\u03ff\u4e00-\u9fff]+)?|实际轮缘速度)"
TEMPLATE = "τ=τ额定×clamp((目标−v_rim)/尺度,−1,+1)"

NORMALIZE = str.maketrans({
    "−": "-", "－": "-", "–": "-", "—": "-",
    "，": ",", "（": "(", "）": ")", "［": "[", "］": "]",
    "×": "*", "÷": "/", "·": "*", "⋅": "*",
    "＝": "=", "＋": "+",
})

_SUBSCRIPT_ASCII = re.compile(
    r"(?P<base>(?:[A-Za-z\u0370-\u03ff][A-Za-z0-9\u0370-\u03ff]*(?:_[A-Za-z0-9\u0370-\u03ff\u4e00-\u9fff]+)+|"
    r"[τT]额定|tau额定|τ_?[A-Za-z0-9\u4e00-\u9fff]+))"
    r",(?P<sub>(?:max|min|rated|group|lim|limit|nose|front|rear|main|[a-z0-9])(?![A-Za-z0-9_]))"
)
_SUBSCRIPT_CJK = re.compile(
    r"(?P<base>(?:(?:[τT]|tau|扭矩|力矩|v_rim)[A-Za-z0-9_\u0370-\u03ff\u4e00-\u9fff]*))"
    r",(?P<sub>(?:前主|后主|额定|最大|组|轮|鼻|前|后)(?![A-Za-z0-9_\u0370-\u03ff]))"
)

_SINGLE_GAIN = re.compile(
    rf"^(?P<sign>[+-]?)(?P<gain>{POS_NUMBER}|[A-Za-z\u0370-\u03ff\u4e00-\u9fff][A-Za-z0-9_\u0370-\u03ff\u4e00-\u9fff]*)\*$"
)
_VALID_SUFFIX = re.compile(
    r"^(?:$|[；;。,、:：)\]】]|(?!乘|除|加|减|倍|平方|次方)[\u4e00-\u9fff]|\((?=[\u4e00-\u9fff]))"
)
_TORQUE_UNIT_SUFFIX = re.compile(
    r"^(?:N\*m(?:/(?:轮组|单轮|组|轮))?|Nm(?:/(?:轮组|单轮|组|轮))?|牛\*?米(?:/(?:轮组|单轮|组|轮))?)"
)
_CLAMP_START = re.compile(r"(?<![A-Za-z0-9_])clamp\(")
_BARE_DIFF = re.compile(rf"\((?P<left>{RIM}|{NUMBER})-(?P<right>{RIM}|{NUMBER})\)/(?P<scale>{NUMBER})")

_SOURCE_REVERSED_PATTERNS = (
    re.compile(r"\((?:实际(?:轮缘)?速度|实际|v_rim(?:__[A-Za-z0-9_\u4e00-\u9fff]+|_[A-Za-z0-9_\u4e00-\u9fff]+)?)"
               rf"-(?:目标(?:轮缘)?(?:速度)?|{NUMBER})\)"),
    re.compile(r"实际(?:轮缘)?速度减目标(?:速度)?"),
    re.compile(r"实际(?:轮缘)?速度(?:超过|高于|大于)[^。；;，,]*?(?:输出|给|施加|产生|取)(?:正向|正)(?:扭矩|力矩|驱动)"),
    re.compile(r"超速[^。；;，,]*?(?:输出|给|施加|产生|取)(?:正向|正)(?:扭矩|力矩|驱动)"),
    re.compile(r"(?:欠速|实际(?:轮缘)?速度(?:低于|小于)目标)[^。；;，,]*?(?:输出|给|施加|产生|取)(?:反向|负)(?:扭矩|力矩|制动)"),
    re.compile(r"(?<!非)(?<!不是)(?<!不采用)(?<!禁止)(?<!无)(?<!原)正反馈"),
)

_TOL = Decimal("1e-12")


def _protect_subscripts(compact: str) -> str:
    """将标识符内部下标逗号（如 v_rim,i / T_i,max / τ_rated,i / τ额定,组）转为双下划线。"""
    text = compact
    for _ in range(3):
        updated = _SUBSCRIPT_ASCII.sub(r"\g<base>__\g<sub>", text)
        updated = _SUBSCRIPT_CJK.sub(r"\g<base>__\g<sub>", updated)
        if updated == text:
            break
        text = updated
    return text


def _source_control_reversed(compact: str) -> bool:
    protected = _protect_subscripts(compact)
    return any(pattern.search(protected) for pattern in _SOURCE_REVERSED_PATTERNS)


def _given_control(entries):
    rows = [row for row in entries if row.get("B 字段") == "驱动与控制策略"
            and row.get("G 用户状态") in {"用户已给", "用户锁定"}]
    if len(rows) != 1:
        return
    row = rows[0]
    value = row.get("D 用户原值")
    if not isinstance(value, str):
        return
    compact = re.sub(r"\s+", "", value.translate(NORMALIZE))
    has_clamp = "限幅[-1,+1]" in compact or "限幅[-1,1]" in compact
    if not (has_clamp and all(term in compact for term in ("绝对轮缘速度", "额定扭矩", "无反向命令"))):
        return
    target = re.findall(rf"目标(?:速度)?({NUMBER})m/s", compact)
    scale = re.findall(rf"误差尺度({NUMBER})m/s", compact)
    if len(target) == len(scale) == 1 and Decimal(target[0]) > 0 and Decimal(scale[0]) > 0:
        return row, Decimal(target[0]), Decimal(scale[0]), _source_control_reversed(compact)


def _num(value):
    return format(value.normalize(), "f")


def _clip(value):
    return max(Decimal(-1), min(Decimal(1), value))


def _close(left: Decimal, right: Decimal) -> bool:
    return abs(left - right) <= _TOL


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _split_top_level_args(inner: str) -> list[str]:
    parts = []
    depth = 0
    start = 0
    for idx, ch in enumerate(inner):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(inner[start:idx])
            start = idx + 1
    parts.append(inner[start:])
    return parts


def _parse_safe_ast(expr: str) -> tuple[ast.AST, set[str]]:
    """只允许纯算术白名单 AST 节点，严禁 eval 与函数调用/幂/位运算。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError("表达式存在语法错误") from exc
    names: set[str] = set()

    def walk(node: ast.AST) -> None:
        if isinstance(node, ast.Expression):
            walk(node.body)
        elif isinstance(node, ast.BinOp):
            if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
                raise ValueError("仅允许加减乘除线性算术运算")
            walk(node.left)
            walk(node.right)
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub)):
                raise ValueError("不支持的一元运算符")
            walk(node.operand)
        elif isinstance(node, ast.Constant):
            if type(node.value) not in (int, float):
                raise ValueError("仅允许数值常量")
        elif isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Load):
                raise ValueError("非法变量上下文")
            names.add(node.id)
        else:
            raise ValueError(f"不允许的语法节点：{type(node).__name__}")

    walk(tree)
    return tree, names


def _eval_decimal_ast(node: ast.AST, env: dict[str, Decimal]) -> Decimal:
    if isinstance(node, ast.Expression):
        return _eval_decimal_ast(node.body, env)
    if isinstance(node, ast.Constant):
        try:
            return Decimal(str(node.value))
        except InvalidOperation as exc:
            raise ValueError("非法数值常量") from exc
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        val = _eval_decimal_ast(node.operand, env)
        return val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, ast.BinOp):
        left = _eval_decimal_ast(node.left, env)
        right = _eval_decimal_ast(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            if right == 0:
                raise ValueError("表达式分母为零")
            return left / right
    raise ValueError("不允许的表达式节点")


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _parse_prefix(compact: str, clamp_start: int) -> tuple[bool, Decimal, str]:
    """解析 clamp( 紧邻左侧的 <lhs> = [+-]? <gain> *。"""
    clause_start = 0
    for sep in (",", ";", "；", "。", ":", "：", "(", "[", "【"):
        pos = compact.rfind(sep, 0, clamp_start)
        if pos >= 0:
            clause_start = max(clause_start, pos + 1)
    prefix = compact[clause_start:clamp_start]
    if "=" not in prefix:
        return False, Decimal(1), "缺少扭矩赋值与额定增益前缀"
    lhs, rhs = prefix.rsplit("=", 1)
    if not lhs or not re.search(r"[A-Za-z0-9_\u0370-\u03ff\u4e00-\u9fff]$", lhs):
        return False, Decimal(1), "赋值左侧缺少有效扭矩变量名"
    lhs_tail = re.search(r"([A-Za-z0-9_\u0370-\u03ff\u4e00-\u9fff]+)$", lhs)
    if lhs_tail and lhs_tail.start() > 0:
        idx = lhs_tail.start()
        while idx > 0 and lhs[idx - 1] == "/":
            if idx >= 2 and _is_cjk(lhs[idx - 2]) and _is_cjk(lhs[idx]):
                prev_seg = re.search(r"([A-Za-z0-9_\u0370-\u03ff\u4e00-\u9fff]+)$", lhs[:idx - 1])
                if prev_seg is None:
                    break
                idx = prev_seg.start()
            else:
                break
        if idx > 0 and lhs[idx - 1] in "*/^":
            return False, Decimal(1), "赋值左侧存在额外算术倍率"
    matched = _SINGLE_GAIN.fullmatch(rhs)
    if not matched:
        return False, Decimal(1), "clamp 前仅允许单个正额定扭矩标识或常数与乘号"
    gain = matched["gain"]
    if re.fullmatch(POS_NUMBER, gain):
        try:
            if Decimal(gain) <= 0:
                return False, Decimal(1), "额定扭矩常数须为正值"
        except InvalidOperation:
            return False, Decimal(1), "额定扭矩常数无效"
    sign_mul = Decimal(-1) if matched["sign"] == "-" else Decimal(1)
    return True, sign_mul, ""


def _evaluate_clamp(compact: str, match_obj: re.Match, target: Decimal, scale: Decimal,
                    speeds: tuple[Decimal, ...], expected_vals: list[Decimal], where: str) -> tuple[bool, str | None, int]:
    """核对单处 clamp(...) 调用；返回 (verified, issue_or_none, end_idx)。"""
    clamp_start = match_obj.start()
    open_idx = match_obj.end() - 1
    close_idx = _find_matching_paren(compact, open_idx)
    if close_idx < 0:
        return False, (f"{where}的轮缘扭矩表达式括号未闭合，无法核对。请写成 {TEMPLATE}。"), len(compact)

    inner = compact[open_idx + 1:close_idx]
    after = compact[close_idx + 1:]

    # 先判断该 clamp 是否属于本轮缘反馈表达式（无 = 且内部无算术/轮速的泛泛函数名跳过）
    clause_start = max((compact.rfind(sep, 0, clamp_start) + 1 for sep in (",", ";", "；", "。", ":", "：", "(", "[", "【")), default=0)
    has_eq = "=" in compact[clause_start:clamp_start]
    if not has_eq and not any(tok in inner for tok in ("v_rim", "实际轮缘速度", "/", "-")):
        return False, None, close_idx + 1

    ok_prefix, sign_mul, prefix_err = _parse_prefix(compact, clamp_start)
    if not ok_prefix:
        return False, (f"{where}的轮缘扭矩表达式前缀不符合正向比例律（{prefix_err}）。请写成 {TEMPLATE}。"), close_idx + 1

    suffix_to_check = after
    unit_match = _TORQUE_UNIT_SUFFIX.match(suffix_to_check)
    if unit_match:
        suffix_to_check = suffix_to_check[unit_match.end():]
    if not _VALID_SUFFIX.match(suffix_to_check):
        return False, (f"{where}的轮缘扭矩表达式在 clamp(...) 后附加了不允许的算术或修饰。请写成 {TEMPLATE}。"), close_idx + 1

    args = _split_top_level_args(inner)
    if len(args) != 3:
        return False, (f"{where}的 clamp(...) 参数数量不是 3 项，无法核对。请写成 {TEMPLATE}。"), close_idx + 1

    expr_str, low_str, high_str = args
    try:
        expr_ast, expr_names = _parse_safe_ast(expr_str)
        low_ast, low_names = _parse_safe_ast(low_str)
        high_ast, high_names = _parse_safe_ast(high_str)
        if low_names or high_names:
            raise ValueError("限幅上下界须为常数")
        low_val = _eval_decimal_ast(low_ast, {})
        high_val = _eval_decimal_ast(high_ast, {})
        if low_val >= high_val:
            raise ValueError("限幅下界须小于上界")
        if len(expr_names) != 1:
            raise ValueError("clamp 首参须仅含 1 个轮缘速度变量与明确数值目标/尺度")
        var_name = next(iter(expr_names))
        raw_vals = [_eval_decimal_ast(expr_ast, {var_name: v}) for v in speeds]
    except ValueError as exc:
        return False, (f"{where}的轮缘扭矩表达式无法与原表的正向比例律和双向额定限幅核对（{exc}）。请写成 {TEMPLATE}。"), close_idx + 1

    slopes = [(raw_vals[i + 1] - raw_vals[i]) / (speeds[i + 1] - speeds[i]) for i in range(len(speeds) - 1)]
    if any(not _close(s, slopes[0]) for s in slopes[1:]):
        return False, (f"{where}的轮缘扭矩表达式在 5 点采样下非匀速差线性关系，存在算术篡改。请写成 {TEMPLATE}。"), close_idx + 1

    eff_slope = sign_mul * slopes[0]
    expected_slope = Decimal(-1) / scale
    clipped_vals = [sign_mul * max(low_val, min(high_val, u)) for u in raw_vals]

    if eff_slope > _TOL:
        return False, f"{where}的速度差方向相反。正向速度为零时应给正扭矩，实际速度超过目标时应给负扭矩。", close_idx + 1

    if not (_close(low_val, Decimal(-1)) and _close(high_val, Decimal(1))):
        return False, (f"{where}的轮缘扭矩表达式限幅范围不是 [-1, +1]。请写成 {TEMPLATE}。"), close_idx + 1

    if all(_close(got, exp) for got, exp in zip(clipped_vals, expected_vals)) and _close(eff_slope, expected_slope):
        return True, None, close_idx + 1

    if eff_slope < -_TOL:
        return False, f"{where}使用的目标或误差尺度与原表不一致（{target}、{scale} m/s）。", close_idx + 1

    return False, (f"{where}的轮缘扭矩表达式无法与原表的正向比例律和双向额定限幅核对。请写成 {TEMPLATE}。"), close_idx + 1


def wheel_feedback(candidate, entries):
    settings = _given_control(entries)
    design = candidate.get("整车设计")
    if settings is None or not isinstance(design, dict):
        return
    row, target, scale, source_reversed = settings
    half = min(target, scale) / 2
    speeds = (Decimal(0), target - half, target, target + scale / 2, target + scale)
    expected_vals = [_clip((target - v) / scale) for v in speeds]
    samples = {_num(v): _num(val) for v, val in zip(speeds, expected_vals)}
    issues = []
    if source_reversed:
        issues.append(
            f"原表 {row['填写页']}!D{row['行']}「{row['B 字段']}」控制律本身存在方向相反（正反馈）语义，"
            "请先与用户澄清并修正原表后再确认设计。"
        )
    verified = False
    for group, keys in (("驱动与工作方式", ("动作与条件",)), ("仿真表达", ("模型表达", "设计或近似"))):
        items = design.get(group)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                continue
            for key in keys:
                value = item.get(key)
                if not isinstance(value, str):
                    continue
                compact = _protect_subscripts(re.sub(r"\s+", "", value.translate(NORMALIZE)))
                where = f"整车设计.{group}[{index}].{key}"
                clamp_spans: list[tuple[int, int]] = []
                for m in _CLAMP_START.finditer(compact):
                    ok, err, end_idx = _evaluate_clamp(compact, m, target, scale, speeds, expected_vals, where)
                    clamp_spans.append((m.start(), end_idx))
                    if err:
                        issues.append(err)
                    elif ok:
                        verified = True
                for m in _BARE_DIFF.finditer(compact):
                    if any(start <= m.start() and m.end() <= end for start, end in clamp_spans):
                        continue
                    if re.fullmatch(RIM, m["left"]):
                        issues.append(f"{where}的速度差方向相反。正向速度为零时应给正扭矩，实际速度超过目标时应给负扭矩。")
                    elif (not re.fullmatch(RIM, m["right"]) or Decimal(m["left"]) != target
                          or Decimal(m["scale"]) != scale):
                        issues.append(f"{where}使用的目标或误差尺度与原表不一致（{target}、{scale} m/s）。")
                for clause in re.split(r"[；;。]", compact):
                    if re.search(r"欠速(?:时|即|均|就|一律|总是|都|仍)*(?:给|施加|输出|取)(?:正向|正)?(?:满|额定|最大)", clause):
                        v = speeds[1]
                        issues.append(f"{where}将欠速一概写成满额。轮缘速度 {_num(v)} m/s 时应为额定扭矩的 {samples[_num(v)]} 倍。")
    if not verified and not issues:
        issues.append(f"本次正向轮缘比例反馈没有可复算的扭矩表达式。请在驱动或仿真表达中写出 {TEMPLATE}。")
    result = {
        "原表位置": f"{row['填写页']}!D{row['行']}", "目标速度m/s": _num(target),
        "误差尺度m/s": _num(scale), "轮缘速度m/s与应有额定扭矩倍数": samples,
        "问题": list(dict.fromkeys(issues)),
    }
    if source_reversed:
        result["原表控制律反号"] = True
    return result
