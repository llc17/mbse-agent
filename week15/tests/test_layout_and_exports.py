"""M1b tests: ELK relative->absolute coordinate conversion, 5 geometric hard checks,
4 golden sample export & determinism, SVG data-* integrity, 3-tab .drawio with parent-bound ports,
100% offline preview.html, and standalone CLI render/build-from-design."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

WEEK15_DIR = Path(__file__).resolve().parents[1]
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

from v14_sysml import (  # noqa: E402
    AbsEdge,
    AbsEdgeSection,
    AbsNode,
    AbsPort,
    PositionedView,
    SpecAudit,
    ViewEdge,
    ViewNode,
    apply_layout_overrides,
    build_four_views,
    build_from_design,
    build_layout_report,
    check_view_geometry,
    export_drawio,
    extract_ir,
    layout_fingerprint,
    layout_views,
    parse_sysml,
    render_html_preview,
    render_view_svg,
    resolve_absolute_coordinates,
    warmup_parser,
)

FIXTURES_DIR = WEEK15_DIR / "tests" / "fixtures" / "golden_designs"
CLI_SCRIPT = WEEK15_DIR / "v14_diagram.py"
GOLDEN_CASES = (
    ("asym2_planar", "Asym2PlanarVehicle"),
    ("m5_arm_slider", "M5ArmSliderVehicle"),
    ("flat_cruise", "FlatCruiseVehicle"),
    ("four_wheel", "FourWheelVehicle"),
)


def setUpModule() -> None:
    warmup_parser()


class TestLayoutAndExports(unittest.TestCase):
    def _load_golden(self, slug: str, pkg_name: str):
        d = json.loads((FIXTURES_DIR / slug / "确认设计.json").read_text(encoding="utf-8-sig"))
        m = json.loads((FIXTURES_DIR / slug / "manifest.json").read_text(encoding="utf-8-sig"))
        res = build_from_design(d, m, package_name=pkg_name)
        self.assertEqual(res.status, "ok")
        assert res.ir is not None and res.sysml_text is not None and res.audit is not None
        return res

    def test_relative_to_absolute_coordinates_nested_containers_ports_bends(self) -> None:
        """Verify ELK multi-level nested containers, child ports, and multi-bend edges convert accurately."""
        synthetic_elk = {
            "id": "root",
            "x": 0,
            "y": 0,
            "width": 900,
            "height": 600,
            "children": [
                {
                    "id": "outer_pkg",
                    "x": 10,
                    "y": 20,
                    "width": 320,
                    "height": 280,
                    "children": [
                        {
                            "id": "inner_pkg",
                            "x": 30,
                            "y": 40,
                            "width": 260,
                            "height": 200,
                            "children": [
                                {
                                    "id": "leaf_a",
                                    "x": 50,
                                    "y": 60,
                                    "width": 120,
                                    "height": 50,
                                    "ports": [
                                        {
                                            "id": "leaf_a.out",
                                            "x": 120,
                                            "y": 20,
                                            "width": 10,
                                            "height": 10,
                                            "layoutOptions": {"elk.port.side": "EAST"},
                                        }
                                    ],
                                },
                                {
                                    "id": "leaf_c",
                                    "x": 50,
                                    "y": 130,
                                    "width": 120,
                                    "height": 50,
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e_inner",
                                    "container": "inner_pkg",
                                    "sources": ["leaf_a"],
                                    "targets": ["leaf_c"],
                                    "sections": [
                                        {
                                            "id": "e_inner_s0",
                                            "startPoint": {"x": 110, "y": 110},
                                            "bendPoints": [
                                                {"x": 110, "y": 120},
                                                {"x": 115, "y": 120},
                                                {"x": 115, "y": 125},
                                            ],
                                            "endPoint": {"x": 115, "y": 130},
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
                {
                    "id": "pkg_b",
                    "x": 400,
                    "y": 100,
                    "width": 220,
                    "height": 160,
                    "children": [
                        {
                            "id": "leaf_b",
                            "x": 40,
                            "y": 50,
                            "width": 140,
                            "height": 60,
                            "ports": [
                                {
                                    "id": "leaf_b.in",
                                    "x": -10,
                                    "y": 25,
                                    "width": 10,
                                    "height": 10,
                                    "layoutOptions": {"elk.port.side": "WEST"},
                                }
                            ],
                        }
                    ],
                },
            ],
            "edges": [
                {
                    "id": "e_cross",
                    "container": "root",
                    "sources": ["leaf_a.out"],
                    "targets": ["leaf_b.in"],
                    "sections": [
                        {
                            "id": "e_cross_s0",
                            "startPoint": {"x": 220, "y": 145},
                            "bendPoints": [
                                {"x": 350, "y": 145},
                                {"x": 350, "y": 180},
                            ],
                            "endPoint": {"x": 430, "y": 180},
                        }
                    ],
                    "labels": [{"text": "J1 · Revolute", "x": 310, "y": 130, "width": 90, "height": 16}],
                }
            ],
        }

        rw, rh, nodes, order, ports, edges = resolve_absolute_coordinates(synthetic_elk)
        self.assertEqual((rw, rh), (900.0, 600.0))
        # Nested node global coords: outer(10,20) + inner(30,40) + leaf_a(50,60) = (90,120)
        self.assertEqual((nodes["outer_pkg"].abs_x, nodes["outer_pkg"].abs_y), (10.0, 20.0))
        self.assertEqual((nodes["inner_pkg"].abs_x, nodes["inner_pkg"].abs_y), (40.0, 60.0))
        self.assertEqual((nodes["leaf_a"].abs_x, nodes["leaf_a"].abs_y), (90.0, 120.0))
        self.assertEqual((nodes["leaf_b"].abs_x, nodes["leaf_b"].abs_y), (440.0, 150.0))
        self.assertEqual(nodes["leaf_a"].depth, 2)
        self.assertEqual(nodes["leaf_a"].parent_id, "inner_pkg")
        self.assertTrue(order.index("outer_pkg") < order.index("inner_pkg") < order.index("leaf_a"))

        # Port global coords & preserved relative coords
        p_out = ports["leaf_a.out"]
        self.assertEqual((p_out.rel_x, p_out.rel_y), (120.0, 20.0))
        self.assertEqual((p_out.abs_x, p_out.abs_y), (210.0, 140.0))
        p_in = ports["leaf_b.in"]
        self.assertEqual((p_in.rel_x, p_in.rel_y), (-10.0, 25.0))
        self.assertEqual((p_in.abs_x, p_in.abs_y), (430.0, 175.0))

        # Intra-container edge shifted by inner_pkg origin (40, 60)
        edge_map = {e.id: e for e in edges}
        self.assertEqual(
            edge_map["e_inner"].sections[0].points,
            [(150.0, 170.0), (150.0, 180.0), (155.0, 180.0), (155.0, 185.0), (155.0, 190.0)],
        )
        # Root cross-container edge + label
        self.assertEqual(
            edge_map["e_cross"].sections[0].points,
            [(220.0, 145.0), (350.0, 145.0), (350.0, 180.0), (430.0, 180.0)],
        )
        self.assertEqual((edge_map["e_cross"].labels[0].abs_x, edge_map["e_cross"].labels[0].abs_y), (310.0, 130.0))

    def test_geometry_hard_checks_catch_all_five_violations(self) -> None:
        """Verify every single one of the 5 geometric hard checks genuinely fails when violated."""
        def _make_clean_view() -> PositionedView:
            sp1 = ViewNode(id="n1", sysml_id="n1", kind="part_usage", shape="round_rect", stereotype="«part»", title="A", width=160, height=70)
            sp2 = ViewNode(id="n2", sysml_id="n2", kind="part_usage", shape="round_rect", stereotype="«part»", title="B", width=160, height=70)
            sp3 = ViewNode(id="n3", sysml_id="n3", kind="part_usage", shape="round_rect", stereotype="«part»", title="C", width=160, height=70)
            p1 = AbsPort("n1.p", "n1.p", "n1", "p", "MountPort", "EAST", 160, 30, 170, 40, 10, 10)
            p2 = AbsPort("n2.p", "n2.p", "n2", "p", "MountPort", "WEST", -10, 30, 290, 40, 10, 10)
            n1 = AbsNode("n1", "n1", None, 10, 10, 10, 10, 160, 70, False, 0, [], [p1], sp1)
            n2 = AbsNode("n2", "n2", None, 300, 10, 300, 10, 160, 70, False, 0, [], [p2], sp2)
            n3 = AbsNode("n3", "n3", None, 150, 150, 150, 150, 160, 70, False, 0, [], [], sp3)
            e1 = AbsEdge("e1", "e1", "root", "n1.p", "n2.p", [AbsEdgeSection("s0", [(180, 45), (290, 45)])])
            return PositionedView("TestView", "T", "T", "RIGHT", 500, 260, 1, "0.12.2", "1", {"n1": n1, "n2": n2, "n3": n3}, ["n1", "n2", "n3"], {"n1.p": p1, "n2.p": p2}, [e1])

        base = _make_clean_view()
        self.assertTrue(check_view_geometry(base).all_passed)

        # 1. Node overlap
        v1 = _make_clean_view()
        v1.nodes["n2"].abs_x = 100.0
        r1 = check_view_geometry(v1)
        self.assertFalse(r1.checks["no_node_overlap"].passed)

        # 2. Detached port
        v2 = _make_clean_view()
        v2.ports["n1.p"].abs_x = 200.0
        r2 = check_view_geometry(v2)
        self.assertFalse(r2.checks["ports_on_border"].passed)

        # 3. Diagonal (non-orthogonal) edge
        v3 = _make_clean_view()
        v3.edges[0].sections[0].points = [(180, 45), (290, 60)]
        r3 = check_view_geometry(v3)
        self.assertFalse(r3.checks["edges_orthogonal"].passed)

        # 4. Edge crossing non-endpoint node interior
        v4 = _make_clean_view()
        v4.edges[0].sections[0].points = [(180, 45), (180, 180), (290, 180), (290, 45)]
        r4 = check_view_geometry(v4)
        self.assertFalse(r4.checks["edges_no_node_crossing"].passed)

        # 5. Text overflowing narrow box
        v5 = _make_clean_view()
        assert v5.nodes["n1"].spec is not None
        v5.nodes["n1"].spec.title = "这是一个非常非常长的中文标题一定会超出窄框宽度"
        r5 = check_view_geometry(v5)
        self.assertFalse(r5.checks["text_no_overflow"].passed)

    def test_layout_json_manual_override_hook(self) -> None:
        res = self._load_golden("four_wheel", "FourWheelVehicle")
        bundle = build_four_views(res.ir, res.audit)
        pos = layout_views(bundle)
        iv = pos["InterconnectionView"]
        orig_node = iv.nodes["part:frontPair"]
        orig_x, orig_y = orig_node.abs_x, orig_node.abs_y
        orig_port = orig_node.ports[0]
        orig_px, orig_py = orig_port.abs_x, orig_port.abs_y
        orig_rel = (orig_port.rel_x, orig_port.rel_y)

        overrides = {
            "schema": "v14_layout_overrides_v1",
            "views": {"InterconnectionView": {"nodes": {"part:frontPair": {"x": orig_x + 45.0, "y": orig_y + 20.0}}}},
        }
        applied = apply_layout_overrides(iv, overrides)
        self.assertEqual(applied, ["part:frontPair"])
        self.assertAlmostEqual(orig_node.abs_x, orig_x + 45.0)
        self.assertAlmostEqual(orig_node.abs_y, orig_y + 20.0)
        self.assertAlmostEqual(orig_port.abs_x, orig_px + 45.0)
        self.assertAlmostEqual(orig_port.abs_y, orig_py + 20.0)
        self.assertEqual((orig_port.rel_x, orig_port.rel_y), orig_rel)

    def test_four_golden_layout_five_hard_checks_and_determinism(self) -> None:
        for slug, pkg_name in GOLDEN_CASES:
            with self.subTest(slug=slug):
                res = self._load_golden(slug, pkg_name)
                bundle = build_four_views(res.ir, res.audit)
                pos1 = layout_views(bundle)
                pos2 = layout_views(bundle)

                # Deterministic across two independent batch runs
                self.assertEqual(layout_fingerprint(pos1), layout_fingerprint(pos2), f"{slug} layout not deterministic")

                report = build_layout_report(res.ir.package_name, pos1)
                self.assertTrue(report["all_views_passed"], f"{slug} failed geometry hard checks: {report}")
                self.assertEqual(set(report["views"].keys()), {"GeneralView", "InterconnectionView", "RequirementView"})
                for vname, vrep in report["views"].items():
                    self.assertTrue(vrep["all_passed"], f"{slug}/{vname} failed: {vrep['checks']}")
                    for chk_name in (
                        "no_node_overlap",
                        "ports_on_border",
                        "edges_orthogonal",
                        "edges_no_node_crossing",
                        "text_no_overflow",
                    ):
                        self.assertTrue(vrep["checks"][chk_name]["passed"], f"{slug}/{vname}/{chk_name} failed")

    def test_svg_data_attributes_and_sysml_v2_shapes(self) -> None:
        for slug, pkg_name in GOLDEN_CASES:
            with self.subTest(slug=slug):
                res = self._load_golden(slug, pkg_name)
                total_lines = len(res.sysml_text.splitlines())
                bundle = build_four_views(res.ir, res.audit)
                pos = layout_views(bundle)

                for vname, pv in pos.items():
                    svg_str = render_view_svg(pv, inline_html=False)
                    root = ET.fromstring(svg_str)
                    self.assertEqual(root.attrib.get("data-view"), vname)
                    clickable_groups = [
                        el for el in root.iter()
                        if "v14-clickable" in el.attrib.get("class", "").split()
                    ]
                    expected_min = len(pv.nodes) + len(pv.ports) + len(pv.edges)
                    self.assertEqual(len(clickable_groups), expected_min, f"{slug}/{vname} clickable count mismatch")

                    for g in clickable_groups:
                        sid = g.attrib.get("data-sysml-id", "")
                        self.assertTrue(sid, f"{slug}/{vname} missing data-sysml-id")
                        self.assertEqual(g.attrib.get("data-view"), vname)
                        sl = int(g.attrib["data-start-line"])
                        el_ = int(g.attrib["data-end-line"])
                        self.assertGreaterEqual(sl, 1)
                        self.assertLessEqual(sl, el_)
                        self.assertLessEqual(el_, total_lines)

                # InterconnectionView must carry all parts, ports, and connections
                iv_root = ET.fromstring(render_view_svg(pos["InterconnectionView"], inline_html=False))
                iv_ids = {el.attrib.get("data-sysml-id") for el in iv_root.iter() if "data-sysml-id" in el.attrib}
                self.assertIn(f"part:{res.ir.chassis.id}", iv_ids)
                for w in res.ir.wheels:
                    self.assertIn(f"part:{w.id}", iv_ids)
                    self.assertIn(f"port:{w.id}.hub", iv_ids)
                for c in res.ir.connections:
                    self.assertIn(f"conn:{c.short_name}", iv_ids)

    def test_drawio_three_tabs_xml_and_parent_bound_ports(self) -> None:
        expected_tabs = [
            "GeneralView-架构定义",
            "InterconnectionView-端口互联",
            "RequirementView-需求与验证",
        ]
        for slug, pkg_name in GOLDEN_CASES:
            with self.subTest(slug=slug):
                res = self._load_golden(slug, pkg_name)
                bundle = build_four_views(res.ir, res.audit)
                pos = layout_views(bundle)
                xml_str = export_drawio(pos)

                mxfile = ET.fromstring(xml_str)
                self.assertEqual(mxfile.tag, "mxfile")
                diagrams = mxfile.findall("diagram")
                self.assertEqual([d.attrib["name"] for d in diagrams], expected_tabs)
                self.assertNotIn("BrowserView", [d.attrib["name"] for d in diagrams])
                self.assertNotIn("GridView", [d.attrib["name"] for d in diagrams])

                # Check InterconnectionView tab: ports MUST be vertex="1" children of owning part cell
                iv_diag = diagrams[1]
                cells = {c.attrib["id"]: c for c in iv_diag.findall(".//mxCell")}
                iv_pv = pos["InterconnectionView"]
                port_cells = [c for c in cells.values() if c.attrib.get("vertex") == "1" and c.attrib.get("parent") not in (None, "0", "1")]
                self.assertEqual(len(port_cells), len(iv_pv.ports), f"{slug} port cell count mismatch")

                for pc in port_cells:
                    parent_id = pc.attrib["parent"]
                    self.assertIn(parent_id, cells)
                    parent_cell = cells[parent_id]
                    self.assertEqual(parent_cell.attrib.get("parent"), "1")
                    pgeom = parent_cell.find("mxGeometry")
                    cgeom = pc.find("mxGeometry")
                    assert pgeom is not None and cgeom is not None
                    pw = float(pgeom.attrib["width"])
                    ph = float(pgeom.attrib["height"])
                    rx = float(cgeom.attrib["x"])
                    ry = float(cgeom.attrib["y"])
                    cw = float(cgeom.attrib["width"])
                    ch = float(cgeom.attrib["height"])
                    # Port relative offset must touch or straddle parent border
                    on_border = (
                        (rx <= 1e-3 and rx + cw >= -1e-3)
                        or (rx <= pw + 1e-3 and rx + cw >= pw - 1e-3)
                        or (ry <= 1e-3 and ry + ch >= -1e-3)
                        or (ry <= ph + 1e-3 and ry + ch >= ph - 1e-3)
                    )
                    self.assertTrue(on_border, f"{slug} port {pc.attrib['id']} not flush on parent border")

                # Edges in InterconnectionView must reference port cells
                port_id_set = {pc.attrib["id"] for pc in port_cells}
                edge_cells = [c for c in cells.values() if c.attrib.get("edge") == "1"]
                self.assertEqual(len(edge_cells), len(iv_pv.edges))
                for ec in edge_cells:
                    self.assertIn(ec.attrib["source"], port_id_set)
                    self.assertIn(ec.attrib["target"], port_id_set)

    def test_html_preview_offline_self_contained_and_four_views(self) -> None:
        res = self._load_golden("m5_arm_slider", "M5ArmSliderVehicle")
        bundle = build_four_views(res.ir, res.audit)
        pos = layout_views(bundle)
        html = render_html_preview(bundle, pos, res.sysml_text)

        # Zero external links (strict offline self-contained check)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotRegex(html, r'<script[^>]+src=')
        self.assertNotRegex(html, r'<link[^>]+href=')

        # Contains all 4 views + BrowserView + bidirectional highlighting JS
        for marker in (
            "panel-GeneralView",
            "panel-InterconnectionView",
            "panel-RequirementView",
            "panel-GridView",
            "browser-tree",
            "detail-panel",
            "source-scroll",
            "findElementByLine",
            "highlightSourceLines",
            "highlightSvg",
            "selectElement",
            "0.5 * wheelMass * radius ** 2",
            "公式值",
            "unitScale",
            "R_STOP_PENETRATION",
        ):
            self.assertIn(marker, html, f"preview.html missing expected section/token: {marker}")

    def test_cli_render_standalone_and_golden_cli(self) -> None:
        import v14_diagram

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1. Run `golden` CLI entry point into temp directory (in-process with warmed parser)
            golden_out = tmp_path / "golden_out"
            buf_gold = io.StringIO()
            with contextlib.redirect_stdout(buf_gold):
                rc_gold = v14_diagram.main(["golden", "--out", str(golden_out)])
            self.assertEqual(rc_gold, 0, "golden CLI returned non-zero")
            self.assertEqual(json.loads(buf_gold.getvalue())["status"], "ok")
            for slug, _ in GOLDEN_CASES:
                cdir = golden_out / slug
                for rel in (
                    "model.sysml",
                    "spec_audit.json",
                    "ir.json",
                    "views/GeneralView.svg",
                    "views/InterconnectionView.svg",
                    "views/RequirementView.svg",
                    "diagram.drawio",
                    "preview.html",
                    "layout_report.json",
                ):
                    self.assertTrue((cdir / rel).is_file(), f"Missing golden output: {slug}/{rel}")
                rep = json.loads((cdir / "layout_report.json").read_text(encoding="utf-8"))
                self.assertTrue(rep["all_views_passed"], f"Golden CLI geometry check failed for {slug}")

            # 2. Run `render` CLI as a real external subprocess from existing model.sysml (without --audit)
            render_no_audit = tmp_path / "render_no_audit"
            p_ren1 = subprocess.run(
                [
                    sys.executable,
                    str(CLI_SCRIPT),
                    "render",
                    str(golden_out / "flat_cruise" / "model.sysml"),
                    "--out",
                    str(render_no_audit),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_ren1.returncode, 0, f"render subprocess (no audit) failed: {p_ren1.stderr}")
            self.assertTrue((render_no_audit / "diagram.drawio").is_file())
            self.assertTrue((render_no_audit / "preview.html").is_file())
            self.assertNotIn("http://", (render_no_audit / "preview.html").read_text(encoding="utf-8"))

            # 3. Run `render` CLI with --audit
            render_with_audit = tmp_path / "render_with_audit"
            buf_ren2 = io.StringIO()
            with contextlib.redirect_stdout(buf_ren2):
                rc_ren2 = v14_diagram.main([
                    "render",
                    str(golden_out / "asym2_planar" / "model.sysml"),
                    "--audit",
                    str(golden_out / "asym2_planar" / "spec_audit.json"),
                    "--out",
                    str(render_with_audit),
                ])
            self.assertEqual(rc_ren2, 0)
            self.assertEqual(json.loads(buf_ren2.getvalue())["status"], "ok")
            rep2 = json.loads((render_with_audit / "layout_report.json").read_text(encoding="utf-8"))
            self.assertTrue(rep2["all_views_passed"])

            # 4. Run `build-from-design` CLI
            build_out = tmp_path / "build_out"
            buf_bld = io.StringIO()
            with contextlib.redirect_stdout(buf_bld):
                rc_bld = v14_diagram.main([
                    "build-from-design",
                    str(FIXTURES_DIR / "four_wheel" / "确认设计.json"),
                    "--manifest",
                    str(FIXTURES_DIR / "four_wheel" / "manifest.json"),
                    "--package-name",
                    "FourWheelCliTest",
                    "--out",
                    str(build_out),
                ])
            self.assertEqual(rc_bld, 0)
            self.assertEqual(json.loads(buf_bld.getvalue())["status"], "ok")
            self.assertTrue((build_out / "model.sysml").is_file())
            self.assertTrue((build_out / "diagram.drawio").is_file())
            self.assertTrue((build_out / "preview.html").is_file())


if __name__ == "__main__":
    unittest.main()
