"""Offline business/wire fixtures for B560's nonliteral online planning path."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from week13.src import case_b560_family as family, case_b560_planning as online
from week13.src import case_taskflow as taskflow
from week13.src.case_paths import ROOT, read_json
from week13.src.case_runtime import CaseRuntime
from week13.src.case_scope import validate_request_plan
from week13.src.case_strict_tools import (FLAT_PLAN_PROFILE, STRICT_PROFILE, LEGACY_PROFILE,
    EMPTY_MARKER, decode_calls, prepare_tools, validate_value)


SOURCE = dict(id='test_b560_request', text='TEST_ONLY 修改楼梯高度为160mm，其余不变，重新仿真')


def proposal():
    """Representative product output, not a design supplied by production code."""
    values = dict(m=80.9, stepH=.16, stepD=.28)
    return dict(intent='CHANGE', support='SUPPORTED', missing=[], unsupported=[],
        requirements=[dict(text='TEST_ONLY 修改阶高', source_id=SOURCE['id'], source_text=SOURCE['text'])],
        design=dict(summary='TEST_ONLY 本次参数变更方案', assumptions=[dict(text='TEST_ONLY 其他条件继承', origin='model')],
            parameters=[dict(name=n, value=v, unit='kg' if n=='m' else 'm', origin='model', basis='TEST_ONLY 请求与基线')
                        for n,v in values.items()]),
        proposed_parameters=values, defaults=['TEST_ONLY 双向分别初始化'],
        unknowns=['TEST_ONLY 结果待仿真'], rationale='TEST_ONLY 产品方案', scope=deepcopy(taskflow.STAIR_SCOPE_PACKET))


def nonexecutable(support='NEEDS_INPUT', intent='CHANGE'):
    packet = proposal()
    packet.update(intent=intent, support=support, requirements=[], design={}, proposed_parameters={}, scope={})
    packet['missing'] = ['TEST_ONLY 需要明确单位'] if support=='NEEDS_INPUT' else []
    packet['unsupported'] = ['TEST_ONLY 联合载荷和楼梯超域'] if support=='UNSUPPORTED' else []
    return packet


def flat(packet):
    value = deepcopy(packet)
    design = value.pop('design')
    value.update(design_state='OBJECT' if design else 'EMPTY', design_summary=design.get('summary',''),
                 design_assumptions=design.get('assumptions',[]), design_parameters=design.get('parameters',[]))
    for name in ('proposed_parameters','scope'):
        if not value[name]: value[name] = deepcopy(EMPTY_MARKER)
    return value


def response(packet, tool, profile=FLAT_PLAN_PROFILE):
    value = flat(packet) if profile==FLAT_PLAN_PROFILE else dict(packet=packet)
    if profile==STRICT_PROFILE:
        value=deepcopy(value)
        for name in ('design','proposed_parameters','scope'):
            if value['packet'][name]=={}: value['packet'][name] = deepcopy(EMPTY_MARKER)
    calls = [dict(id='TEST_ONLY_call', type='function', function=dict(name='case_request_plan', arguments=json.dumps(value, ensure_ascii=False)))]
    if profile!=LEGACY_PROFILE: calls,_ = decode_calls(calls,[tool],profile=profile)
    return dict(finish_reason='tool_calls', tool_calls=calls)


class B560OnlinePlanningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.baseline = dict(artifact=dict(modelica_source=family.effective_source()))

    def validate(self, packet):
        return validate_request_plan(packet, self.baseline, [SOURCE])

    def runtime(self, profile):
        config = read_json(ROOT/'configs/case_runtime.json')
        config.update(tool_output_profile=profile, api_base='https://api.deepseek.com' if profile==LEGACY_PROFILE else 'https://api.deepseek.com/beta')
        return SimpleNamespace(config=config, authorization={}, task_context=None)

    def test_representative_saved_replies_stay_rejected_without_invented_design(self):
        # Both actual failures had this exact structural defect: a complete
        # supported three-value commitment and source rows, with empty design.
        tool = online.plan_tool(taskflow.PLAN_TOOL)
        for attempt in (0,1):
            packet = proposal(); packet['design'] = {}
            decoded = taskflow.parse_tool(response(packet,tool),'case_request_plan','packet')
            self.assertEqual(decoded,packet)
            with self.assertRaisesRegex(ValueError,'complete product design required'): self.validate(decoded)
            with tempfile.TemporaryDirectory(dir=ROOT/'runs',prefix='test-b560-plan-') as directory:
                flow = object.__new__(taskflow.TaskFlow); flow.root=Path(directory); flow.ctx={}
                flow._validate_plan_packet=self.validate
                with patch('week13.src.case_requests.save_plan') as save:
                    with self.assertRaisesRegex(ValueError,'complete product design required'):
                        flow._accept_plan_response(response(packet,tool),attempt)
                    save.assert_not_called()
                failure=read_json(flow.root/'failures'/('plan-'+str(attempt)+'.json'))
                self.assertEqual(failure['confirmed_plan'],None)
                self.assertEqual(taskflow.parse_tool(failure['response'],'case_request_plan','packet')['design'],{})

    def test_wire_payload_keeps_current_flat_object_and_explains_current_design(self):
        original = deepcopy(taskflow.PLAN_TOOL)
        tool = online.plan_tool(original)
        for profile in (FLAT_PLAN_PROFILE, STRICT_PROFILE, LEGACY_PROFILE):
            prompt = online.prompt(tool,profile)
            messages = [dict(role='system',content=prompt),dict(role='user',content=json.dumps(dict(request_source=SOURCE),ensure_ascii=False))]
            rt = self.runtime(profile)
            payload,_ = CaseRuntime.build_payload(rt,messages,[tool])
            self.assertEqual(CaseRuntime.build_payload(rt,payload['messages'],[tool])[0],payload)
            params = payload['tools'][0]['function']['parameters']
            self.assertEqual(params['type'],'object'); self.assertNotIn('anyOf',params)
            self.assertNotIn('allOf',params); self.assertNotIn('if',params)
            self.assertIn('本次待用户确认',payload['messages'][0]['content'])
            self.assertIn('不能因为未提供旧design',payload['messages'][0]['content'])
            if profile==FLAT_PLAN_PROFILE:
                self.assertNotIn('packet',params['properties']); self.assertNotIn('design',params['properties'])
                self.assertIn('CHANGE+SUPPORTED必须为OBJECT',params['properties']['design_state']['description'])
                self.assertIn('m/stepH/stepD',params['properties']['design_parameters']['description'])
            else: self.assertIn('packet',params['properties'])
            decoded = taskflow.parse_tool(response(proposal(),tool,profile),'case_request_plan','packet')
            self.assertTrue(self.validate(decoded)['executable'])
        self.assertEqual(taskflow.PLAN_TOOL,original)

    def test_clarifications_refusals_and_questions_roundtrip_and_remain_nonexecutable(self):
        tool=online.plan_tool(taskflow.PLAN_TOOL)
        for profile in (FLAT_PLAN_PROFILE, STRICT_PROFILE, LEGACY_PROFILE):
            for support,intent in (('NEEDS_INPUT','CHANGE'),('UNSUPPORTED','CHANGE'),('SUPPORTED','QUESTION')):
                packet=nonexecutable(support,intent)
                decoded=taskflow.parse_tool(response(packet,tool,profile),'case_request_plan','packet')
                self.assertEqual(decoded,packet)
                self.assertFalse(self.validate(decoded)['executable'])
        for support,field in (('NEEDS_INPUT','missing'),('UNSUPPORTED','unsupported')):
            packet=nonexecutable(support); packet[field]=[]
            with self.assertRaises(ValueError): self.validate(packet)
        packet=nonexecutable();packet['design']=proposal()['design']
        with self.assertRaisesRegex(ValueError,'cannot contain an executable design'):self.validate(packet)

    def test_other_missing_or_inconsistent_executable_fields_are_rejected(self):
        mutations = [lambda p:p.update(requirements=[]),lambda p:p['design'].update(summary=' '),
            lambda p:p['design']['parameters'].pop(),lambda p:p['design']['parameters'][0].update(value=999),
            lambda p:p['requirements'][0].update(source_text='untrusted text'),lambda p:p.update(missing=['unit']),
            lambda p:p['proposed_parameters'].pop('stepD')]
        for mutate in mutations:
            packet=proposal();mutate(packet)
            with self.subTest(packet=packet),self.assertRaises(ValueError):self.validate(packet)
        tool=online.plan_tool(taskflow.PLAN_TOOL)
        incomplete=flat(proposal());del incomplete['design_parameters'][0]['basis']
        schema=prepare_tools([tool],profile=FLAT_PLAN_PROFILE)[0][0]['function']['parameters']
        with self.assertRaisesRegex(ValueError,'basis'):validate_value(incomplete,schema)
        packet=proposal();del packet['design']['parameters'][0]['basis']
        with self.assertRaisesRegex(ValueError,'basis'):online.validate_packet(packet,tool)

    def test_online_local_schema_failure_is_retained_before_any_save_or_accept(self):
        tool=online.plan_tool(taskflow.PLAN_TOOL)
        packet=proposal();del packet['design']['parameters'][0]['basis']
        # Legacy transports do not perform strict wire validation. The online
        # path must still check the same complete internal schema locally.
        with tempfile.TemporaryDirectory(dir=ROOT/'runs',prefix='test-b560-plan-') as directory:
            flow=object.__new__(taskflow.TaskFlow);flow.root=Path(directory)
            flow.ctx=dict(raw_request=SOURCE['text'],sources=[SOURCE],baseline_ref={'version_id':'TEST_ONLY'})
            flow.call=AsyncMock(return_value=response(packet,tool,LEGACY_PROFILE))
            flow._accept_plan_response=Mock()
            authority=dict(model_controls=self.runtime(LEGACY_PROFILE).config)
            with patch('week13.src.case_requests.authority_for',return_value=authority):
                with self.assertRaisesRegex(ValueError,'basis'):asyncio.run(flow._b560_plan(self.baseline,0))
            flow._accept_plan_response.assert_not_called()
            failure=read_json(flow.root/'failures/plan-0.json')
            self.assertTrue(failure['repairable']);self.assertIsNone(failure['confirmed_plan'])
            self.assertEqual(taskflow.parse_tool(failure['response'],'case_request_plan','packet'),packet)

    def test_online_branch_and_repair_use_the_same_specialized_contract(self):
        tool=online.plan_tool(taskflow.PLAN_TOOL)
        before=family.modelica_parameters(self.baseline['artifact']['modelica_source'])[0]
        for attempt in (0,1):
            flow=object.__new__(taskflow.TaskFlow)
            flow.ctx=dict(raw_request=SOURCE['text'],sources=[SOURCE],baseline_ref={'version_id':'TEST_ONLY'})
            flow.call=AsyncMock(return_value=response(proposal(),tool))
            failure=dict(error='ValueError: complete product design required',response={'test_only':True})
            flow.feedback=Mock(return_value=dict(known_failure=failure,required_action='old generic action'))
            flow._accept_plan_response=Mock(return_value={'test_only':'accepted_by_real_validator_elsewhere'})
            authority=dict(model_controls=self.runtime(FLAT_PLAN_PROFILE).config)
            with patch('week13.src.case_requests.authority_for',return_value=authority):
                asyncio.run(flow._b560_plan(self.baseline,attempt))
            stage,messages,tools=flow.call.call_args.args
            self.assertEqual(stage,'plan' if attempt==0 else 'plan_repair_1')
            self.assertEqual(tools,[tool]);self.assertEqual(messages[0]['content'],online.prompt(tool,FLAT_PLAN_PROFILE))
            payload,_=CaseRuntime.build_payload(self.runtime(FLAT_PLAN_PROFILE),messages,tools)
            self.assertIn('design_state',payload['tools'][0]['function']['parameters']['properties'])
            context=json.loads(messages[1]['content']);self.assertEqual(context['baseline_parameters'],before)
            if attempt:
                flow.feedback.assert_called_once_with('plan',attempt)
                feedback=context['bounded_protocol_repair'];self.assertEqual(feedback['known_failure'],failure)
                self.assertIn('complete product design required',feedback['required_action'])
                self.assertIn('m/stepH/stepD',feedback['required_action'])
                self.assertNotIn('old generic action',feedback['required_action'])
            else:flow.feedback.assert_not_called()


if __name__=='__main__':unittest.main()
