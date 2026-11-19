"""Exact B560 package adapter and mechanical edits of a confirmed product plan.

The original is read only. Recognition grants no execution authority. SysML is
a declared, finite parameter mirror of the locked package, not an equation proof.
"""
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import math
import re

from .case_paths import ROOT, sha_file, sha_value

FAMILY = 'b560_stair_car_v1'
MODEL_NAME = 'B560StairCar'
ENTRYPOINTS = ('B560StairCar.Up', 'B560StairCar.Down')
SOURCE_PATH = ROOT/'6轮上下楼仿真/运动/manual-omedit-20261117/B560StairCar.mo'
SOURCE_SHA = 'd0a576178e1996b01a4624d92df106f35617149b3cb5429e64d66d4d2a65396d'
# SHA256 of the approved source after LF normalization and masking exactly the
# four literals in _slots. Recognition never reopens mutable user originals.
PINNED_SHAPE_SHA = '38e89178060ede926baa9d968a60a55217aff10a798f818fc9bd30edcb0382a7'
PLAN_PARAMETERS = VARIABLE_PARAMETERS = ('m', 'stepH', 'stepD')
OUTPUT_NAMES = ('allExited', 'stopReason')
NUMBER = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'
SYSML_ORIGIN = 'TOOL_MAPPED_FROM_LOCKED_B560_SOURCE'
ORIGIN = 'TOOL_APPLIED_CONFIRMED_PRODUCT_PLAN'


def effective_source():
    raw = SOURCE_PATH.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SOURCE_SHA:
        raise ValueError('pinned B560 original source drift')
    return raw.decode('utf-8-sig').replace('\r\n', '\n')


def _slots(source):
    """Only the two shared stair literals and symmetric body-mass literals."""
    patterns = {
        'stepH': r'(constant Real height\(unit="m"\) = )(' + NUMBER + r')',
        'stepD': r'(constant Real depth\(unit="m"\) = )(' + NUMBER + r')',
        'm_body': r'(parameter Real m_body=)(' + NUMBER + r')',
    }
    result = {}
    for name, pattern in patterns.items():
        matches = list(re.finditer(pattern, source))
        if len(matches) != (2 if name == 'm_body' else 1):
            raise ValueError('B560 mutable declaration count differs: ' + name)
        values = [float(match[2]) for match in matches]
        if any(not math.isfinite(value) or value <= 0 for value in values):
            raise ValueError('B560 mutable values must be positive and finite')
        if name == 'm_body' and values[0] != values[1]:
            raise ValueError('B560 Up/Down body masses must remain symmetric')
        result[name] = (pattern, matches, values[0])
    return result


def _shape(source):
    source = source.replace('\r\n', '\n')
    for pattern, _, _ in _slots(source).values():
        source = re.sub(pattern, lambda match: match[1] + 'APPROVED_LITERAL', source)
    return hashlib.sha256(source.encode('utf8')).hexdigest()


def is_b560_source(source):
    if not isinstance(source, str) or len(source)>524288 or not source.startswith('within;'):
        return False
    try:
        return _shape(source) == PINNED_SHAPE_SHA
    except (ValueError, OSError, UnicodeError):
        return False


def _require(source):
    if not is_b560_source(source):
        raise ValueError('source is outside the exact locked B560 package family')


def modelica_parameters(source):
    """Finite controlled mirrors; all omitted equations are exact-source locked.

    Boolean guards map explicitly to Integer 0/1. The only derived mirrors are
    the original mass sum and shared four-step peak-height expression.
    """
    _require(source)
    slots = _slots(source)
    values = dict(m_body=slots['m_body'][2], m_outer=2., m_slider=2., m_drive=2., m_nose=9.,
        stepH=slots['stepH'][2], stepD=slots['stepD'][2], n_steps=4.,
        body_com_x=.030, body_com_z=.004628493158043160, I_body=3.692843159554194,
        I_outer=.0032666666666666664, I_slider=.0032666666666666664, I_drive=.004593333333333333,
        core_x=.06612040133779265, core_z=.010201260839968036, core_half_x=.280, core_half_z=.04,
        clearance=.015, R_main=.18, R_nose=.07, a=.280, b=.280, pivot_x=.400, pivot_z=0.,
        enforceGuards=1., massResolved=1.,
        Up_scene=1., Down_scene=2., Up_StopTime=300., Down_StopTime=100.,
        Up_maxStepSize=.002, Down_maxStepSize=.0005, Tolerance=1e-6, Interval=.005)
    expressions = {name: str(value) for name, value in values.items()}
    # Decimal arithmetic keeps a requested decimal total exactly represented in
    # the emitted m_body literal rather than accumulating binary subtraction.
    values['m'] = float(Decimal(str(values['m_body'])) + Decimal('15'))
    expressions['m'] = 'm_body+m_outer+m_slider+m_drive+m_nose'
    values['H_peak'] = values['n_steps'] * values['stepH']
    expressions['H_peak'] = 'n_steps*stepH'
    kinds = {name: ('Integer' if name in ('n_steps','enforceGuards','massResolved','Up_scene','Down_scene') else 'Real')
             for name in values}
    for name, kind in kinds.items():
        if kind == 'Integer':
            expressions[name] = str(int(values[name]))
    return values, expressions, kinds


def sysml_parameters(source):
    return modelica_parameters(source)


def support_for_source(source):
    if not is_b560_source(source):
        return None
    return dict(status='SUPPORTED', family=FAMILY, parameters=modelica_parameters(source)[0],
        checker='case_b560_execution', model_name=MODEL_NAME, entrypoints=list(ENTRYPOINTS),
        scope='精确锁定B560四阶双方向包；只允许共享阶高/阶深或原车身质心理想点载，其他车辆、控制、保护与观察设置冻结。',
        execution_authorized=False, physical_acceptance='NOT_VERIFIED',
        execution_scope='SOURCE_BOUND_B560_BIDIRECTIONAL_DIAGNOSTIC_ONLY',
        physical_model_status='LOCKED_REFERENCE_MODEL_NOT_INDEPENDENTLY_CERTIFIED')


def render_sysml(source, requirements):
    """Tool-derived baseline/candidate sidecar, visibly distinct from originals."""
    values, expressions, kinds = sysml_parameters(source)
    lines = ['// ' + SYSML_ORIGIN,
             '// Finite controlled numeric mirrors only; locked equations are not mirrored.',
             '// enforceGuards and massResolved are explicit Integer mirrors of true=1.',
             'package B560Parameters {', '  part def System {']
    lines.extend('    attribute ' + name + ' : ' + kinds[name] + ' = ' + expressions[name] + ';'
                 for name in values)
    lines.extend(['  }', '  part system : System;'])
    for index, item in enumerate(requirements, 1):
        lines.append('  requirement req_' + str(index) + ' {')
        fields = dict(item, model_name=MODEL_NAME)
        lines.extend('    attribute ' + key + ' : String = ' + json.dumps(fields[key], ensure_ascii=False) + ';'
                     for key in ('text', 'source_id', 'source_text', 'model_name'))
        lines.append('  }')
    lines.append('}')
    return '\n'.join(lines) + '\n'


def context_contract(source, proposed=None):
    values, expressions, kinds = modelica_parameters(source)
    result = dict(family=FAMILY, model_name=MODEL_NAME, entrypoints=list(ENTRYPOINTS),
        original_source_sha256=SOURCE_SHA, selected_source_sha256=hashlib.sha256(source.encode()).hexdigest(),
        allowed_direct_parameters=list(VARIABLE_PARAMETERS), frozen_numeric_parameters={k:v for k,v in values.items() if k not in ('m','m_body','stepH','stepD','H_peak')},
        point_load_location='ORIGINAL_BODY_CENTER_OF_MASS', mass_formula='m=m_body+m_outer+m_slider+m_drive+m_nose',
        derived_body_mass='m_body=m-15', parameter_mapping_scope='FINITE_CONTROLLED_NUMERIC_MIRRORS_WITH_EXACT_PACKAGE_LOCK',
        sysml_origin=SYSML_ORIGIN, sysml_scalar_mirrors=[dict(name=k,value=values[k],expression=expressions[k],kind=kinds[k]) for k in values],
        observation=dict(Up=dict(stop_time=300,interval=.005,max_step_s=.002), Down=dict(stop_time=100,interval=.005,max_step_s=.0005), solver='dassl', tolerance=1e-6))
    if proposed is not None:
        result['proposed_parameters'] = deepcopy(proposed)
    return result


def apply_parameters(source, proposed):
    _require(source)
    if not isinstance(proposed, dict) or set(proposed) != set(PLAN_PARAMETERS):
        raise ValueError('B560 confirmed parameters must be exactly m/stepH/stepD')
    if any(type(value) not in (int,float) or not math.isfinite(value) or value <= 0 for value in proposed.values()):
        raise ValueError('B560 confirmed parameters must be positive finite numbers')
    before = modelica_parameters(source)[0]
    changed = [name for name in VARIABLE_PARAMETERS if proposed[name] != before[name]]
    if 'm' in changed and any(name in changed for name in ('stepH','stepD')):
        raise ValueError('B560 mass and stair changes must remain independent')
    body_mass = Decimal(str(proposed['m'])) - Decimal('15')
    if body_mass <= 0:
        raise ValueError('B560 total mass must exceed frozen non-body mass 15 kg')
    replacements = dict(m_body=format(body_mass,'f'), stepH=str(proposed['stepH']), stepD=str(proposed['stepD']))
    for name, (pattern, _, _) in _slots(source).items():
        if (name == 'm_body' and 'm' not in changed) or (name != 'm_body' and name not in changed):
            continue
        source = re.sub(pattern, lambda match: match[1] + replacements[name], source)
    _require(source)
    after = modelica_parameters(source)[0]
    if any(not math.isclose(after[name],proposed[name],rel_tol=1e-12,abs_tol=1e-12) for name in PLAN_PARAMETERS):
        raise ValueError('B560 applied parameters differ from confirmed plan')
    return source


def build_candidate(ctx):
    """Mechanically apply one confirmed plan to a verified, frozen dual source."""
    from .case_scope import validate_request_plan
    from .inherited.model_artifact import validate_artifact
    snapshot = ctx['baseline_snapshot']; base = snapshot['frozen_spec']; plan = ctx['plan']
    _require(base['artifact']['modelica_source'])
    evidence = validate_request_plan(plan,base,ctx['sources'],task_context=ctx)
    checked = validate_artifact(base,require_sysml=True)
    if (not checked['ready'] or checked['spec_digest'] != snapshot.get('spec_digest')
            or checked['source_sha256'] != snapshot.get('source_sha256')):
        raise ValueError('B560 parameter tool baseline dual-source/digest validation failed')
    if not evidence['executable']:
        raise ValueError('B560 parameter tool requires an executable confirmed product plan')
    source = apply_parameters(base['artifact']['modelica_source'],plan['proposed_parameters'])
    before = modelica_parameters(base['artifact']['modelica_source'])[0]
    after = modelica_parameters(source)[0]
    spec = deepcopy(base)
    spec['artifact'].update(modelica_source=source,sysml_source=render_sysml(source,plan['requirements']))
    spec.update(baseline_ref=deepcopy(ctx['baseline_ref']),sources=deepcopy(ctx['sources']),
                requirements=deepcopy(plan['requirements']),design=deepcopy(plan['design']))
    changed = [name for name in VARIABLE_PARAMETERS if after[name] != before[name]]
    audit = dict(schema='v12-confirmed-parameter-tool-1',origin=ORIGIN,family=FAMILY,
        tool='case_b560_family.build_candidate',tool_source_sha256=sha_file(__file__),
        request_id=ctx['request_id'],request_digest=ctx['request_digest'],displayed_digest=ctx['displayed_digest'],
        baseline_ref=deepcopy(ctx['baseline_ref']),baseline_snapshot_sha256=sha_value(snapshot),
        baseline_spec_digest=checked['spec_digest'],baseline_source_sha256=checked['source_sha256'],
        confirmed_product_plan_sha256=sha_value(plan),plan_origin=('EXPLICIT_PARAMETER_INSTRUCTION' if plan.get('rationale','').startswith('精确参数指令') else 'PRODUCT_PLAN'),
        applied_direct_parameter=changed[0] if len(changed)==1 else changed,
        before={name:before[name] for name in changed},after={name:after[name] for name in changed},
        selected_baseline_mass=before['m'],total_mass=after['m'],added_point_load=after['m']-before['m'],
        candidate_spec_digest=sha_value(spec),candidate_source_sha256=hashlib.sha256(source.encode()).hexdigest(),
        candidate_sysml_sha256=hashlib.sha256(spec['artifact']['sysml_source'].encode()).hexdigest(),
        requirements_sha256=sha_value(plan['requirements']),sources_sha256=sha_value(ctx['sources']),
        other_modelica_text_unchanged=True,derived_expressions_unchanged=True,
        sysml_origin=SYSML_ORIGIN,product_generated_source=False,product_http_added=0,execution_added=0)
    return spec,audit
