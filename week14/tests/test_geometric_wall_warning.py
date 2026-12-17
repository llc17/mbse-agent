"""定向单测：确认前纯几何硬伤提醒（无活动机构且最大阶高 >= 最小主轮半径）。"""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from week14 import design_review as review_mod
from week14 import v13_project_cli as project_cli


def _params(*, radius: float, rise: float, with_mech: bool = False, flat: bool = False) -> dict:
    wheels = [
        {"id": "frontMain", "名称": "前主轮", "挂载点": "chassis", "dx": 0.25, "dz": 0.0, "radius": radius, "角色": "主轮"},
        {"id": "rearMain", "名称": "后主轮", "挂载点": "chassis", "dx": -0.25, "dz": 0.0, "radius": radius, "角色": "主轮"},
    ]
    mechs = []
    if with_mech:
        mechs.append({"id": "arm1", "名称": "前摆臂", "类型": "转动摆臂", "挂载点": "chassis", "dx": 0.35, "dz": 0.0})
    terrain = {"类型": "平地", "z": 0.0} if flat else {
        "类型": "纯上", "firstRiserX": 2.0, "stepCount": 4, "stepRise": rise, "stepRun": 0.28,
    }
    return {"轮组": wheels, "机构": mechs, "地形": terrain}


class TestGeometricWallWarning(unittest.TestCase):
    def test_triggers_when_step_reaches_or_exceeds_main_radius_without_mechanism(self) -> None:
        warn = review_mod.geometric_wall_block_warning(_params(radius=0.10, rise=0.16))
        self.assertIsNotNone(warn)
        self.assertIn("160.0 mm", warn)
        self.assertIn("100.0 mm", warn)
        self.assertIn("必撞立面", warn)

        # 旧平面参数同样识别
        legacy_warn = review_mod.geometric_wall_block_warning({"radiusMain": 0.12, "stepCount": 5, "stepRise": 0.12, "stepRun": 0.28})
        self.assertIsNotNone(legacy_warn)

    def test_silent_when_active_mechanism_present(self) -> None:
        self.assertIsNone(review_mod.geometric_wall_block_warning(_params(radius=0.10, rise=0.16, with_mech=True)))

    def test_silent_when_normal_climb_or_flat_ground(self) -> None:
        self.assertIsNone(review_mod.geometric_wall_block_warning(_params(radius=0.18, rise=0.155)))
        self.assertIsNone(review_mod.geometric_wall_block_warning(_params(radius=0.10, rise=0.16, flat=True)))

    def test_summary_card_shows_warning_only_when_blocked(self) -> None:
        blocked_card = review_mod.render_design_summary_card(
            "撞墙车", {"任务摘要": "纯上", "入模数值参数": _params(radius=0.10, rise=0.16)}, {"状态": "设计待澄清", "缺项": []}
        )
        self.assertIn("几何硬伤提醒", blocked_card)
        self.assertIn("必撞立面", blocked_card)

        ok_card = review_mod.render_design_summary_card(
            "正常车", {"任务摘要": "纯上", "入模数值参数": _params(radius=0.18, rise=0.155)}, {"状态": "设计待澄清", "缺项": []}
        )
        self.assertNotIn("几何硬伤提醒", ok_card)

    def test_brief_review_shows_warning_without_mutating_files(self) -> None:
        with TemporaryDirectory() as tmp:
            proj = Path(tmp) / "审阅撞墙项目"
            design_id = "b" * 64
            plan_dir = proj / "设计审阅" / f"方案-{design_id}"
            plan_dir.mkdir(parents=True)
            version = {
                "项目": proj.name,
                "来源": "离线人工样本",
                "输入记录": "c" * 64,
                "请求SHA256": "d" * 64,
                "原始回复SHA256": "e" * 64,
                "上一版": None,
                "修改": None,
                "原字段口径": [],
                "整车候选": {
                    "任务摘要": "纯上",
                    "业务时限": "200 s",
                    "最低速度": "0.1 m/s",
                    "整车设计": {grp: [] for grp in review_mod.DESIGN_GROUPS},
                    "字段清单": [],
                    "需澄清事项": [],
                    "适用条件与未知": [],
                    "完成判据": [],
                    "所需观测": [],
                    "入模数值参数": _params(radius=0.10, rise=0.16),
                },
            }
            (plan_dir / review_mod.VERSION).write_text(json.dumps(version, ensure_ascii=False), encoding="utf-8")
            before_files = sorted(str(p.relative_to(proj)) for p in proj.rglob("*"))

            buf = StringIO()
            with redirect_stdout(buf):
                project_cli._print_brief_review(proj, design_id)
            out = buf.getvalue()
            self.assertIn("几何硬伤提醒", out)
            self.assertIn("必撞立面", out)
            self.assertEqual(before_files, sorted(str(p.relative_to(proj)) for p in proj.rglob("*")))


if __name__ == "__main__":
    unittest.main()
