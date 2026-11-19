"""Offline B560 input, immutable family and mechanical parameter-tool checks.

No online call, compiler or simulation is dispatched by these tests.
"""
from contextlib import ExitStack
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from week13.src import case_b560_family as family
from week13.src import case_projects
from week13.src.case_paths import sha_value


class B560FamilyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = family.effective_source()

    def test_exact_parameter_order_uses_selected_version_and_preserves_other_scope(self):
        from week13.src.case_b560_plan import exact_order, validate_target
        from week13.src.case_scope import UnsupportedRequestDesign
        before=dict(m=85.9,stepH=.155,stepD=.29)
        plus=exact_order('增加载荷5kg，验证上下楼',before,'requirement')
        self.assertEqual(validate_target(plus,before)['after'],dict(before,m=90.9))
        dim=exact_order('楼梯高度170mm，验证上下楼',before,'requirement')
        self.assertEqual(validate_target(dim,before)['after'],dict(before,stepH=.17))
        combined='增加载荷5kg，同时改为170mm台阶，验证上下楼'
        self.assertIsNone(exact_order(combined,before,'requirement'))
        outside=exact_order('深度200mm，验证上下楼',before,'requirement')
        with self.assertRaises(UnsupportedRequestDesign):validate_target(outside,before)

    def test_original_sha_and_only_finite_symmetric_literal_slots(self):
        self.assertEqual(hashlib.sha256(family.SOURCE_PATH.read_bytes()).hexdigest(),family.SOURCE_SHA)
        self.assertEqual(family._shape(self.source),family.PINNED_SHAPE_SHA)
        self.assertTrue(family.is_b560_source(self.source))
        with patch.object(Path,'read_bytes',side_effect=AssertionError('recognition must use the stored package only')):
            self.assertTrue(family.is_b560_source(self.source))
        changed = family.apply_parameters(self.source,dict(m=85.9,stepH=.17,stepD=.28))
        self.assertTrue(family.is_b560_source(changed))
        self.assertEqual(changed.count('parameter Real m_body=70.9,'),2)
        self.assertEqual(family.modelica_parameters(changed)[0]['m'],85.9)
        for source in (
            self.source.replace('m_body=65.9','m_body=70.9',1),
            self.source.replace('scene=2','scene=1',1),
            self.source.replace('I_body=3.692843159554194','I_body=4',1),
            self.source.replace('StopTime=100','StopTime=300',1),
            self.source.replace('maxStepSize="0.002"','maxStepSize="0.005"',1),
            self.source.replace('count = 4','count = 6',1),
            self.source.replace('height(unit="m") = .170','height(unit="m") = .170+0'),
            self.source.replace('m_body=65.9','m_body=1e309'),
            self.source+'\n// equations unchanged but package is not exact\n',
        ):
            with self.subTest(mutation=source!=self.source):
                self.assertFalse(family.is_b560_source(source))

    def test_independent_stairs_mass_and_controlled_dependency_mirrors(self):
        changed = family.apply_parameters(self.source,dict(m=80.9,stepH=.155,stepD=.290))
        values,expressions,kinds=family.modelica_parameters(changed)
        self.assertEqual(values['m_body'],65.9)
        self.assertEqual(values['stepH'],.155);self.assertEqual(values['stepD'],.290)
        self.assertEqual(expressions['m'],'m_body+m_outer+m_slider+m_drive+m_nose')
        self.assertEqual(expressions['H_peak'],'n_steps*stepH')
        self.assertEqual(values['H_peak'],.62)
        self.assertEqual(kinds['enforceGuards'],'Integer');self.assertEqual(values['enforceGuards'],1)
        from week13.src.case_scope import expression_value
        for name,value in values.items():
            self.assertTrue(math.isclose(expression_value(expressions[name],values),value,abs_tol=1e-12))
        # The lock permits concise mirrors; their fixed numeric values are
        # independently tied back to both original entrypoint declarations.
        for name in ('body_com_x','body_com_z','I_body','core_z','clearance','R_main'):
            matches=re.findall(r'\b'+name+r'=('+family.NUMBER+')',self.source)
            self.assertEqual(len(matches),2)
            self.assertTrue(all(float(item)==values[name] for item in matches))
        for proposed in (dict(m=85.9,stepH=.16,stepD=.28),dict(m=15,stepH=.17,stepD=.28),
                         dict(m=float('nan'),stepH=.17,stepD=.28),dict(m=80.9,stepH=.17,stepD=.28,I_body=4)):
            with self.assertRaises(ValueError):family.apply_parameters(self.source,proposed)

    def test_sysml_is_tool_origin_and_fails_changed_mapping_or_trace(self):
        from week13.src.inherited.artifact_sysml import inspect_dual_source
        requirements=[dict(text='TEST_ONLY 固定四阶双向诊断',source_id='src_test',source_text='TEST_ONLY')]
        spec=dict(artifact=dict(model_name=family.MODEL_NAME,modelica_source=self.source,
                               sysml_source=family.render_sysml(self.source,requirements)),requirements=requirements)
        syntax,dual=inspect_dual_source(spec)
        self.assertEqual(syntax['status'],'PASS');self.assertEqual(dual['status'],'PASS',dual)
        self.assertIn(family.SYSML_ORIGIN,spec['artifact']['sysml_source'])
        for source in (spec['artifact']['sysml_source'].replace('m_body+m_outer+m_slider+m_drive+m_nose','80.9'),
                       spec['artifact']['sysml_source'].replace('attribute stepH : Real = 0.17','attribute stepH : Real = 0.16'),
                       spec['artifact']['sysml_source'].replace('src_test','wrong_source')):
            bad=deepcopy(spec);bad['artifact']['sysml_source']=source
            self.assertEqual(inspect_dual_source(bad)[1]['status'],'FAIL')

    def test_original_directory_package_is_one_candidate_other_large_sources_are_reference_only(self):
        with tempfile.TemporaryDirectory(prefix='b560-input-',dir=family.ROOT/'runs') as directory:
            root=Path(directory);inputs=root/'inputs';inputs.mkdir()
            (inputs/'B560StairCar.mo').write_bytes(family.SOURCE_PATH.read_bytes())
            (inputs/'Up-independent.mo').write_bytes(b'// reference\n'+b'x'*140000)
            (inputs/'Down-independent.mo').write_bytes(b'\xff'*150000)
            with ExitStack() as stack:
                stack.enter_context(patch.object(case_projects,'ROOT',root))
                stack.enter_context(patch.object(case_projects,'LEGACY_ROOT',root/'no-legacy'))
                inspected=case_projects.inspect_case(inputs)
                self.assertEqual(inspected['selected_model']['path'],'B560StairCar.mo')
                self.assertEqual(inspected['selected_model']['model_name'],family.MODEL_NAME)
                self.assertEqual(inspected['selected_model']['entrypoints'],list(family.ENTRYPOINTS))
                self.assertEqual(len(inspected['model_candidates']),3)
                self.assertEqual(sum(bool(item.get('reference_only')) for item in inspected['model_candidates']),2)
                self.assertFalse(inspected['missing']);self.assertFalse(inspected['support']['execution_authorized'])
                imported=case_projects.import_case(inputs,'TEST_ONLY B560 explicit import')
                case=imported['case'];record=imported['imported_reference'];spec=record['frozen_spec']
                self.assertEqual(record['task_status'],'NOT_RUN');self.assertEqual(record['sysml_origin'],family.SYSML_ORIGIN)
                self.assertEqual(spec['outputs'],dict(allExited='allExited',stopReason='stopReason'))
                self.assertNotIn('原样Modelica',spec['sources'][0]['text'])
                self.assertLess(len(spec['sources'][0]['text']),20000)
                self.assertFalse(imported['execution_authorized']);self.assertFalse(imported['old_budget_inherited'])
                self.assertEqual((Path(case['project_root'])/'original/B560StairCar.mo').read_bytes(),family.SOURCE_PATH.read_bytes())
                case_projects.verify_case(case)
                mapping=json.loads((Path(case['project_root'])/'baseline-sysml-mapping.json').read_text(encoding='utf8'))
                self.assertFalse(mapping['user_original']);self.assertEqual(mapping['execution_status'],'NOT_RUN')
                self.assertEqual(mapping['syntax']['status'],'PASS');self.assertEqual(mapping['dual_source_check']['status'],'PASS')
                sidecar=Path(record['source_files']['SysML']);sidecar.write_text('changed',encoding='utf8')
                with self.assertRaisesRegex(ValueError,'SysML source drift'):case_projects.verify_case(case)

    def test_arbitrary_large_package_gets_no_b560_execution_scope(self):
        from week13.src.inherited.model_artifact import validate_artifact
        source=self.source.replace('I_body=3.692843159554194','I_body=4',1)
        self.assertFalse(family.is_b560_source(source))
        with tempfile.TemporaryDirectory(prefix='b560-unrelated-',dir=family.ROOT/'runs') as directory:
            root=Path(directory);inputs=root/'inputs';inputs.mkdir();(inputs/'Arbitrary.mo').write_text(source,encoding='utf8')
            with patch.object(case_projects,'ROOT',root/'catalog'),patch.object(case_projects,'LEGACY_ROOT',root/'no-legacy'):
                inspected=case_projects.inspect_case(inputs)
            self.assertEqual(inspected['support']['status'],'UNSUPPORTED')
            self.assertTrue(inspected['selected_model']['reference_only'])
        spec=dict(schema_version='v11-model-artifact-1',backend='model-artifact',artifact=dict(model_name=family.MODEL_NAME,
            modelica_source=source,sysml_source='package Invalid {}'),sources=[],requirements=[],design=dict(summary='TEST_ONLY',assumptions=[],parameters=[]),
            settings=dict(stop_time=300,intervals=60000),outputs={},checks=[],libraries=[])
        result=validate_artifact(spec,require_sysml=True)
        self.assertFalse(result['ready'])

    def test_candidate_tool_rechecks_baseline_and_binds_actual_plan_sources(self):
        from week13.src.case_b560_plan import exact_order
        from week13.src.inherited.model_artifact import validate_artifact
        for order in ('按原参数','阶高155毫米，阶深290毫米','在车身原质心增加载荷2千克'):
            with self.subTest(order=order):
                sources=[dict(id='src_test',text=order)]
                requirements=[dict(text='TEST_ONLY 原始参考',source_id='src_test',source_text=order)]
                base=dict(schema_version='v11-model-artifact-1',backend='model-artifact',
                    artifact=dict(model_name=family.MODEL_NAME,modelica_source=self.source,
                                  sysml_source=family.render_sysml(self.source,requirements)),
                    sources=sources,requirements=requirements,design=dict(summary='TEST_ONLY reference',assumptions=[],parameters=[]),
                    libraries=[],settings=dict(stop_time=300,intervals=60000),outputs={k:k for k in family.OUTPUT_NAMES},checks=[])
                checked=validate_artifact(base,require_sysml=True)
                self.assertTrue(checked['ready'],checked)
                ref=dict(project_id='prj_test',task_id='task_ref',version_id='v000000',
                         spec_digest=checked['spec_digest'],source_sha256=checked['source_sha256'],manifest_sha256='1'*64)
                snapshot=dict(frozen_spec=base,spec_digest=checked['spec_digest'],source_sha256=checked['source_sha256'])
                plan=exact_order(order,family.modelica_parameters(self.source)[0],'src_test')
                self.assertIsNotNone(plan)
                ctx=dict(baseline_snapshot=snapshot,baseline_ref=ref,plan=plan,sources=sources,
                         request_id='TEST_ONLY',request_digest='2'*64,displayed_digest='3'*64)
                spec,audit=family.build_candidate(ctx)
                self.assertTrue(validate_artifact(spec,require_sysml=True)['ready'])
                self.assertEqual(spec['design'],plan['design']);self.assertEqual(spec['requirements'],plan['requirements'])
                self.assertEqual(spec['sources'],sources);self.assertEqual(spec['baseline_ref'],ref)
                self.assertEqual(audit['candidate_spec_digest'],sha_value(spec))
                self.assertEqual(audit['plan_origin'],'EXPLICIT_PARAMETER_INSTRUCTION')
                self.assertFalse(audit['product_generated_source']);self.assertEqual(audit['execution_added'],0)
                self.assertEqual(audit['product_http_added'],0)
                bad=deepcopy(ctx);bad['baseline_snapshot']['source_sha256']='0'*64
                with self.assertRaisesRegex(ValueError,'baseline dual-source/digest'):family.build_candidate(bad)


if __name__=='__main__':unittest.main()
