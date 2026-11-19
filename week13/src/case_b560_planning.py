"""Online B560 proposal contract; never supplies a product design or executes it."""
from copy import deepcopy

from . import case_b560_plan as planner
from .case_strict_tools import FLAT_PLAN_PROFILE, plan_transport_guide, validate_value


BUSINESS_GUIDE = '''本工具提出本次待用户确认的参数变更方案，不要求用户先提供design。
intent=CHANGE且support=SUPPORTED时，必须返回完整非空的本次方案：requirements至少一项，逐项给出text/source_id/source_text并引用request_source原文；design必须有非空summary、assumptions列表和parameters列表。parameters恰含m/stepH/stepD三行，每行有name/value/unit/origin="model"/basis，value与proposed_parameters对应值完全一致，m单位kg、楼梯单位m；继承值也要列出。不能因为未提供旧design或只改一个参数而返回空设计，不能只在rationale里写方案。missing和unsupported均为[]。
QUESTION只读问题，以及NEEDS_INPUT或UNSUPPORTED的非执行答复，requirements/design/proposed_parameters/scope均为空；NEEDS_INPUT必须在missing列缺项，UNSUPPORTED必须在unsupported列超域理由。其他字符串列表用[]表示空列表，rationale为非空字符串。缺关键事实时澄清，超域时拒绝，不为满足schema编造方案、授权或仿真结果。'''


def plan_tool(original):
    """Describe business conditions in the existing provider schema subset.

    State-dependent relationships stay in validate_request_plan; this keeps
    the already supported strict object/flat transport unchanged.
    """
    tool = planner.plan_tool(original)
    packet = tool['function']['parameters']['properties']['packet']
    fields = packet['properties']
    fields['rationale']['pattern'] = r'\S'
    for name in ('missing', 'unsupported', 'defaults', 'unknowns'):
        fields[name]['items']['pattern'] = r'\S'
    design, _ = fields['design']['oneOf']
    design['properties']['summary']['description'] = 'CHANGE+SUPPORTED时本次待确认方案的非空摘要；不是输入旧设计。'
    rows = design['properties']['parameters']
    # The shared flat fields also represent EMPTY using []; the state-specific
    # minimum and value commitments are enforced by the business validator.
    rows['maxItems'] = len(planner.PARAMETERS)
    rows['items']['properties']['name']['enum'] = list(planner.PARAMETERS)
    rows['description'] = 'CHANGE+SUPPORTED时恰含m/stepH/stepD各一行，与proposed_parameters逐值一致；继承值也必须列出。'
    design['description'] = '本次待确认的完整方案，由产品提出；不是要求输入已存在的旧设计。'
    fields['design']['description'] = 'CHANGE+SUPPORTED必须用完整方案；QUESTION/NEEDS_INPUT/UNSUPPORTED才用空对象。'

    fields['requirements']['description'] = 'CHANGE+SUPPORTED至少一项且引用request_source精确原文；其余情况为空列表。'
    fields['proposed_parameters']['description'] = 'CHANGE+SUPPORTED恰为m/stepH/stepD三项，其他情况为空对象。'
    return tool


def prompt(tool, profile):
    text = planner.PROMPT + '\n' + BUSINESS_GUIDE
    if profile == FLAT_PLAN_PROFILE:
        text += '\n' + plan_transport_guide(tool)
    else:
        text += '\n工具arguments顶层仅有packet，完整返回其全部字段。'
    return text


def validate_packet(packet, tool):
    """Enforce full row fields locally too, including on the legacy profile."""
    validate_value(dict(packet=packet), tool['function']['parameters'])


def repair_feedback(feedback, tool, profile):
    """Keep the charged failure and explain the actual proposal contract."""
    value = deepcopy(feedback)
    guide = plan_transport_guide(tool) if profile == FLAT_PLAN_PROFILE else 'arguments顶层仅有packet。'
    value['required_action'] = ('仅修正known_failure.error指出的完整回复问题。保持前次完整的数值参数、来源、scope与冻结任务承诺；'
        '不能改变物理方案或编造运行结果。complete product design required表示本次可执行方案缺少完整设计，'
        '不是要求补交旧车辆设计；由产品按已有需求和基线提出本次参数方案。\n' + BUSINESS_GUIDE + '\n' + guide)
    return value
