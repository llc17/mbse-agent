"""Recognize complete Chinese B560 orders without changing their source text.

Keep the frozen parameter mapper and scope rules in ``case_b560_plan``. Only
allow a few complete inheritance/action clauses around its literal orders;
unrecognized clauses remain part of the order and therefore fail closed.
"""
import re

from .case_b560_plan import exact_order as _parameter_order


_CLAUSES = re.compile(r'[，,、；;。\r\n]+')
_INHERIT = re.compile(
    r'(?:其他|其它|其余)(?:的)?(?:参数|设置|条件)?(?:都|全部|均)?'
    r'(?:保持不变|不改变|不变|不修改|不改动)'
)
_ACTION = re.compile(
    r'(?:(?:做|运行|重新做)?(?:一次)?(?:全流程)?'
    r'(?:上下楼仿真(?:验证)?|验证上下楼|上下楼验证)'
    r'|(?:重新|再次)(?:运行|进行)?(?:一次)?(?:上下楼)?仿真(?:验证)?)'
)


def exact_order(raw, before, source_id):
    """Map only explicit supported orders, preserving all original evidence.

    Questions, negations, mixed physical changes and unknown clauses are not
    shortened into executable commands. The caller may send those requests to
    the planner; recognition alone grants no execution or confirmation.
    """
    if not isinstance(raw, str):
        return None
    # The inherited mapper removes whitespace. Never let that turn two number
    # fragments (or two unit letters) into a different valid numeric/unit token.
    if re.search(r'(?<=[\d.])\s+(?=[\d.])|(?<=[A-Za-z])\s+(?=[A-Za-z])', raw):
        return None
    orders = []
    for clause in _CLAUSES.split(raw):
        compact = re.sub(r'\s+', '', clause)
        if not compact or _INHERIT.fullmatch(compact) or _ACTION.fullmatch(compact):
            continue
        orders.append(clause)
    if not orders:
        return None
    packet = _parameter_order('，'.join(orders), before, source_id)
    if packet is not None:
        for requirement in packet['requirements']:
            requirement['source_text'] = raw
    return packet
