"""Offline Chinese-order recognition and ordinary entrypoint routing checks.

All taskflow authorities, storage and product calls are synthetic mocks. These
checks never import a user case or dispatch HTTP, confirmation or simulation.
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from week13.src.b560_chinese_orders import exact_order
from week13.src.case_b560_plan import MASS_SCOPE, validate_target
from week13.src.case_console import Console
from week13.src.case_scope import STAIR_SCOPE_PACKET, UnsupportedRequestDesign
from week13.src.case_taskflow import TaskFlow


RAW = '修改楼梯高度为160mm。其他的都不改变，重新仿真'


class B560ChineseOrdersTests(unittest.TestCase):
    def setUp(self):
        # Deliberately use a selected successor's mass/depth, not the original
        # reference values, so accidental baseline reset cannot pass.
        self.before = dict(m=85.9, stepH=.155, stepD=.29)

    def test_local_recovery_retains_original_constraints_and_settled_calls(self):
        now=datetime.now(timezone.utc)
        window=dict(started_at_utc=(now-timedelta(hours=1)).isoformat(),hard_deadline_utc=(now+timedelta(hours=1)).isoformat())
        packet=exact_order(RAW,self.before,'user_source')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'failures').mkdir()
            turn=root/'turns/plan'
            turn.mkdir(parents=True)
            rejected=dict(packet,design={})
            reply=dict(finish_reason='tool_calls',tool_calls=[dict(function=dict(name='case_request_plan',arguments={'packet':rejected}))])
            (turn/'response.json').write_text(json.dumps(reply),encoding='utf8')
            (root/'failures/plan-0.json').write_text(json.dumps(dict(stage='plan',attempt=0,repairable=True,response=reply)),encoding='utf8')
            flow=SimpleNamespace(ctx={'stage':'DRAFT'},root=root,http_state=Mock(return_value={'unknown_requests':[]}))
            check=TaskFlow._b560_order_history
            self.assertEqual([r['attempt'] for r in check(flow,window,packet)],[0])
            with self.assertRaises(ValueError):
                check(flow,window,dict(packet,proposed_parameters=dict(self.before,stepH=.17)))
            with self.assertRaises(PermissionError):
                check(flow,dict(window,hard_deadline_utc=now.isoformat()),packet)
            flow.http_state.return_value={'unknown_requests':['in_flight']}
            with self.assertRaises(PermissionError):check(flow,window,packet)

    def test_reported_sentence_preserves_source_units_and_selected_baseline(self):
        before = deepcopy(self.before)
        packet = exact_order(RAW, self.before, 'user_source')
        self.assertIsNotNone(packet)
        self.assertEqual(packet['proposed_parameters'], dict(before, stepH=.16))
        self.assertEqual(packet['scope'], STAIR_SCOPE_PACKET)
        self.assertEqual(packet['requirements'][0]['source_text'], RAW)
        self.assertEqual(packet['requirements'][0]['source_id'], 'user_source')
        self.assertEqual(validate_target(packet, before)['after'], dict(before, stepH=.16))
        self.assertEqual(self.before, before)

    def test_punctuation_units_and_explicit_inheritance_forms(self):
        for raw, changes in (
            ('修改楼梯高度为 160 mm，其他参数保持不变；重新仿真。', dict(stepH=.16)),
            ('调整台阶高度至0.160米。其余均不变。再次进行上下楼仿真', dict(stepH=.16)),
            ('阶高160毫米，阶深280毫米。其它的都不改变，重新运行仿真', dict(stepH=.16, stepD=.28)),
            ('深度.280m\n其他设置不改动\n重新仿真', dict(stepD=.28)),
            ('楼梯高度170mm，验证上下楼', dict(stepH=.17)),
            ('阶高155毫米，阶深290毫米', dict(stepH=.155, stepD=.29)),
            ('按原参数。其他条件都不变，重新仿真', {}),
        ):
            with self.subTest(raw=raw):
                packet = exact_order(raw, self.before, 'source')
                self.assertIsNotNone(packet)
                self.assertEqual(packet['proposed_parameters'], dict(self.before, **changes))
                self.assertEqual(packet['requirements'][0]['source_text'], raw)

    def test_mass_order_still_adds_to_selected_total_in_separate_scope(self):
        raw = '在车身原质心增加载荷5千克。其他的都不改变，重新仿真'
        packet = exact_order(raw, self.before, 'source')
        self.assertIsNotNone(packet)
        self.assertEqual(packet['scope'], MASS_SCOPE)
        self.assertEqual(validate_target(packet, self.before)['after'], dict(self.before, m=90.9))
        self.assertEqual(packet['requirements'][0]['source_text'], raw)

    def test_questions_negations_unknown_or_mixed_changes_are_not_erased(self):
        for raw in (
            '修改楼梯高度为160mm可以吗？其他的都不改变，重新仿真',
            '修改楼梯高度为160mm。其他的都不改变，重新仿真？',
            '不要修改楼梯高度为160mm。其他的都不改变，重新仿真',
            '修改楼梯高度为160mm。先不要重新仿真',
            '修改楼梯高度为160mm。其他都不变，但不要仿真',
            '如果修改楼梯高度为160mm。其他的都不改变，重新仿真',
            '楼梯高度160mm还是170mm。其他的都不改变，重新仿真',
            '楼梯高度大约160mm。其他的都不改变，重新仿真',
            '楼梯高度155到160mm。其他的都不改变，重新仿真',
            '修改楼梯高度为160。其他的都不改变，重新仿真',
            '楼梯高度160mm。阶高170mm。其他的都不改变，重新仿真',
            '增加载荷5kg。楼梯高度160mm。其他的都不改变，重新仿真',
            '楼梯高度160mm。修改轮径为200mm。其他的都不改变，重新仿真',
            '楼梯高度160mm。车身质量改为90kg。重新仿真',
            '楼梯高度160mm。只上楼。其他的都不改变，重新仿真',
            '楼梯高度1 60mm。其他的都不改变，重新仿真',
            '楼梯高度160m m。其他的都不改变，重新仿真',
            '其他的都不改变，重新仿真',
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(exact_order(raw, self.before, 'source'))

    def test_existing_scope_validation_still_rejects_outside_depth(self):
        packet = exact_order('修改楼梯深度为200mm。其他的都不改变，重新仿真', self.before, 'source')
        self.assertIsNotNone(packet)
        with self.assertRaises(UnsupportedRequestDesign):
            validate_target(packet, self.before)

    def test_console_budget_recognizes_same_sentence_only_for_b560(self):
        ui = Console.__new__(Console)
        ui.catalog = dict(support=dict(family='b560_stair_car_v1'))
        ui.ctx = dict(raw_request=RAW, baseline_parameters=self.before)
        self.assertTrue(ui.b560_exact_order())
        ui.ctx['raw_request'] = RAW + '，但只做两阶'
        self.assertFalse(ui.b560_exact_order())
        ui.ctx['raw_request'] = RAW
        ui.catalog['support']['family'] = 'different_family'
        self.assertFalse(ui.b560_exact_order())

    def test_normal_taskflow_uses_local_packet_with_original_source_and_no_http(self):
        ctx = dict(raw_request=RAW, sources=[dict(id='user_source', text=RAW)],
                   request_id='TEST_ONLY', request_digest='test_request_digest',
                   displayed_digest='test_display_digest')
        flow = SimpleNamespace(
            ctx=ctx, root=Path('TEST_ONLY_NEVER_WRITTEN'),
            _b560_order_history=Mock(return_value=[]),
            _validate_plan_packet=Mock(return_value=dict(executable=True)),
            _save_plan_validation=Mock(return_value='TEST_ONLY_validation'),
            call=AsyncMock(side_effect=AssertionError('local order must not dispatch HTTP')),
        )
        with patch('week13.src.case_requests.authority_for', return_value={}), \
             patch('week13.src.case_b560_family.modelica_parameters', return_value=(self.before, {}, {})), \
             patch('week13.src.case_requests.save_plan', return_value=ctx) as save, \
             patch('week13.src.case_taskflow.save_json') as receipt:
            result = asyncio.run(TaskFlow._b560_plan(flow, dict(artifact=dict(modelica_source='TEST_ONLY')), 0))
        self.assertTrue(result['requires_local_confirmation'])
        self.assertEqual(result['plan']['proposed_parameters'], dict(self.before, stepH=.16))
        self.assertEqual(result['plan']['requirements'][0]['source_text'], RAW)
        self.assertEqual(save.call_args.args, ('TEST_ONLY', result['plan']))
        self.assertEqual(receipt.call_args.args[1]['product_http_added'], 0)
        flow.call.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
