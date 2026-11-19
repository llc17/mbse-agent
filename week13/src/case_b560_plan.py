"""Parameter orders on a frozen B560 package, proposed for normal CLI confirmation."""
from copy import deepcopy
from decimal import Decimal
import math
import re

from .case_scope import MASS_SCOPE_PACKET, STAIR_SCOPE_PACKET, UnsupportedRequestDesign

MASS_SCOPE = dict(MASS_SCOPE_PACKET, mass_location='original_body_center_of_mass')
PARAMETERS = ('m', 'stepH', 'stepD')
RULE_VERSION = 'b560-separate-up-down-v1'
COMPLETE = 'B560_BOTH_DIRECTIONS_COMPLETE'
PROMPT = """你处理B560六轮小车的有限参数指令。用户要验证上下楼时运行两个独立场景。
仅支持单独改楼梯高和/或深，或在车身原质心增加理想点载，或按原参数复算。
采用冻结基线；明确增加N千克要在当前总质量上加N，不把N当总质量。
可执行计划提交 m（整车总质量kg）、stepH（米）、stepD（米）共三项，包括继承值；
阶深的模型接触范围为0.24..0.32米。阶数、驱动、车辆几何均继承。
质量用center_of_mass_point_load，位置original_body_center_of_mass；楼梯和原参数复算用stair_dimensions。
需要同时改载荷与楼梯、改变模型结构或另选载荷位置属于超域；不明确的数字/单位/位置需澄清。
只引用本次用户来源原文。列出默认集中质量近似和上下楼独立初始化，结果待仿真。"""


def plan_tool(original):
    tool = deepcopy(original)
    fields = tool['function']['parameters']['properties']['packet']['properties']
    def exact(properties):
        return dict(type='object', properties=properties, required=list(properties), additionalProperties=False)
    empty = dict(type='object', maxProperties=0)
    fields['proposed_parameters'] = dict(oneOf=[exact({n:dict(type='number') for n in PARAMETERS}), empty])
    fields['scope'] = dict(oneOf=[exact({n:dict(type='string',enum=[v]) for n,v in scope.items()})
                                  for scope in (MASS_SCOPE, STAIR_SCOPE_PACKET)] + [empty])
    return tool


def exact_order(raw, before, source_id):
    """Recognize complete literal parameter orders only. Other wording goes to the planner."""
    text = re.sub(r'\s+', '', raw).strip('。')
    text = re.sub(r'[，,、；;]?(?:做|运行|重新做)?(?:一次)?(?:全流程)?(?:上下楼仿真(?:验证)?|验证上下楼|上下楼验证)$', '', text)
    target = {n:before[n] for n in PARAMETERS}
    scope = STAIR_SCOPE_PACKET
    if text in ('按原参数', '按原模型参数', '保持原参数', '按基线参数'):
        summary = '使用所选基线参数分别验证上楼和正向下楼。'
    else:
        number = r'(\d+(?:\.\d+)?|\.\d+)'
        mass = re.fullmatch(r'(?:在车身原(?:质心|重心)(?:处)?)?(?:增加载荷|新增载荷|增载|增加负载)' + number + r'(?:kg|千克|公斤)', text, re.I)
        if mass:
            scope = MASS_SCOPE
            target['m'] = float(Decimal(str(before['m'])) + Decimal(mass[1]))
            summary = '在车身原质心增加集中载荷，分别验证上楼和正向下楼。'
        else:
            terms = re.split(r'[，,、；;]|和', text)
            seen = set()
            for term in terms:
                match = re.fullmatch(r'(?:修改|调整)?(?:楼梯|台阶|踏步)?(高度|深度|阶高|阶深)(?:改为|为|至|=)?' + number + r'(mm|毫米|m|米)', term, re.I)
                if not match:
                    return None
                name = 'stepH' if match[1] in ('高度', '阶高') else 'stepD'
                if name in seen:
                    return None
                seen.add(name)
                target[name] = float(Decimal(match[2]) / (1000 if match[3].lower() in ('mm','毫米') else 1))
            summary = '按指定楼梯尺寸分别验证上楼和正向下楼。'
    defaults = ['上楼和正向下楼分别初始化，各自运行至模型设定的观察终点。']
    if scope == MASS_SCOPE:
        defaults.append('新增质量为车身原质心处的理想点载，沿用车身质心坐标及绕该点的车身惯量。')
    return dict(intent='CHANGE', support='SUPPORTED', missing=[], unsupported=[],
                requirements=[dict(text=summary,source_id=source_id,source_text=raw)],
                design=dict(summary=summary,assumptions=[dict(text=d,origin='model') for d in defaults],
                            parameters=[dict(name=n,value=v,unit='kg' if n=='m' else 'm',origin='model',
                                             basis='用户明确指令及所选基线的参数映射') for n,v in target.items()]),
                proposed_parameters=target, defaults=defaults, unknowns=['本次双向任务结果待实际仿真。'],
                rationale='精确参数指令，由B560工具映射单位和基线值，等待用户确认。', scope=dict(scope))


def validate_target(packet, before):
    target = packet['proposed_parameters']
    if (not isinstance(target, dict) or set(target) != set(PARAMETERS) or
            any(type(v) not in (int,float) or not math.isfinite(v) or v <= 0 for v in target.values())):
        raise UnsupportedRequestDesign('B560 需要正有限的总质量、阶高及阶深。')
    if not .24 <= target['stepD'] <= .32:
        raise UnsupportedRequestDesign('B560 源码的踏步深度接触范围是 240 至 320 mm。')
    if packet['scope'] == MASS_SCOPE:
        if target['m'] < before['m'] or any(target[n] != before[n] for n in ('stepH','stepD')):
            raise UnsupportedRequestDesign('B560 点载只允许相对该基线增加质量，并继承楼梯。')
        direct = ['m_body']
    elif packet['scope'] == STAIR_SCOPE_PACKET and target['m'] == before['m']:
        direct = ['stepH','stepD']
    else:
        raise UnsupportedRequestDesign('B560 仅支持独立增载、楼梯尺寸或原参数复算。')
    return dict(executable=True, before={n:before[n] for n in PARAMETERS}, after=target,
                direct_parameters=direct, scope=packet['scope'])
