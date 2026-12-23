# V15 当前热状态（单屏覆写）

更新时间：2026-12-23（修复阶段 R2a：核心平台底座下沉与合规加固全部完成，138/138 离线单测 PASS，已完成本地提交）

## 1. 当前目标与阶段
- **阶段**：**修复阶段 R2a（核心平台底座下沉与合规加固）** 已全部落地并通过全量回归，已完成本地提交；**R2b（多领域 Studio）与 Phase M2 尚未启动**。
- **目标**：等待用户后续指令决定先启动 **R2b（多领域 Studio）** 或 **Phase M2（2 号多旋翼无人机领域包）**。

## 2. 已完成里程碑与单测基线
- [x] **M0 双探针基线**（`8b33779`）+ **M1a-0 纯复制基线**（`4fed257`）+ **M1a 路由回归**（`29e4f14`）+ **M1b 通用底座** + **R1 止血修复**（`6579848`，130/130）。
- [x] **R2a 5 项核心平台底座下沉与合规加固**：
  - **领域无关运行件（`mbse_core/runtime/`）**：新增 `omc_runner.py`（`find_omc_executable` 优先级、`week16/results/omc-work/` 纯 ASCII 校验、`compile_modelica_once`、`run_override_batch` 清旧 CSV / `>12` 参数自动 `-overrideFile` / `errors="replace"` / 强校 `rc==0` 与非空 CSV / 超时与 OSError 封装）与 `budget.py`（`inspect_budget`、`O_CREAT|O_EXCL` 原子 `claim_slot`、`finalize_slot`、`release_confirmed_unsent_slot`、`Decimal` 多目录合并计费、SysML SHA-256 绑定与未明回执阻断）；`v15.py` 彻底清零 `v14_*` 导入（`doctor` 切换至 `omc_runner` + `layout_engine`）。
  - **协议子契约与动态路由**：`packs/protocol.py` 保持 `DomainPack` 原 9 阶段 + 3 入口签名不变，新增状态 `Literal`、`CommandSpec`、`PackCapabilities`、`ConfirmResult`/`RenderViewsResult`/`SimulationResult` 与 `@runtime_checkable` 子协议 `ConfirmablePack`/`RenderablePack`/`SimulatablePack`；`StairClimberPack` 补齐 `command_specs`/`capabilities`（`v14_legacy`）、`confirm_design()`/`render_views()` 与全写入入口 `assert_writable_project_dir`；`v15.py` 保留 `_FLAGS_WITH_VALUE` 与单参 `_extract_positional_project_arg`，动态融合包级 `value_flags` 与读写标记、修通 `v15 <cmd> <project> --help` 身份证路由并把 `v15 diagram` 路由至 `diagram_cli.py`。
  - **通用 eIDS / Judge 求值与严格 SQLite**：新增 `judge_eval.py`（`@JudgeBinding` 安全 AST 求值、通配符与别名、单/多工况木桶汇总、仅数值单边不等式算裕度）；升级 `model.py`/`projector.py`（`EidsProjectionPolicy`、`FieldCatalogEntry`、真实需求与验证用例汇总）、`checker.py`（`expected_source_sha256` 漂移 `EIDS-01 ERROR`、悬空端口 `ERROR`、孤立端口与多源并接同 `in` 端口 `WARN`）、`exporter.py`（保持 12 表 + 3 视图，严格 `INSERT unit_values`、可空外键 `source_port_id`/`target_port_id`/`item_ref` 空串转 `NULL`、补 `margin`）；`stair_climber/eids_adapter.py` 补齐 `custom_parts`/连接端口导出与解析前预热屏障。
  - **渲染链补盲、完整通用视图与 `v15 diagram`**：`run_elk.js` 去冗余深拷贝并支持单图 `try/catch`（默认维持 `ok:false` 兼容冻结 `v14_sysml`，`partial_ok:true` 逐图隔离）；`layout_config.json` 增 `default_view` 兜底；`view_types.py`/`layout_engine.py` 支持容器端口、`MBSE_NODE_EXE`、超时/OSError 包裹、按 key 索引批跑、保留 5 项硬检 + 新增 2 项硬检（`port_exit_direction`/`no_edge_label_node_overlap`）+ 可读性 `advisories`（修复 `default_view` 覆盖自定义 `RIGHT` 方向 Bug）；`svg_render.py` 动态 `viewBox` + `verify_svg_bounds()` 零裁切 + 中文标题宽 + 清洗 marker ID + Req 图例；`drawio_export.py` 修 `stereotype` 转义；`html_preview.py` 修树搜索 CSS 注入、动态 Tab 编号、补齐详情卡与 Grid 筛选；`generic_views.py` 补齐 `req:*`/`ver:*`、`RequirementView`、`GridView` 与多流截断保护；新增 `diagram_cli.py`。
  - **合规套件加固与专项单测**：升级 `pack_compliance.py`（自动 `confirm_design`、磁盘真实 `model.sysml` SHA-256 核对、`diagnose(save=False)` 整目录快照、`week14/week15` 写拒测、双包防串台、eIDS 篡改/陈旧检、可选渲染门禁）与 `test_m1a_routing.py`（零 `v14_*` 门禁覆盖 `v15.py`/`v15_chat.py`）；新增 `test_r2a_platform.py`。
- [x] **全量离线验证（0 API）**：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`138 / 138 PASS`（0 跳过，259.64 s）**；
  - `v15.py doctor --json`：**PASS**；`v15.py diagram render m0_probe/sample_uav_full.sysml --out results/r2a-smoke-uav --json`：**PASS**（BDD/IBD/Req 3 视图 7/7 硬检 + 0 advisories + SVG 零裁切 + GridView）；
  - 只读红线：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/`、`studio.html`/`studio.js` 零改动。

## 3. 阻塞与待确认
- **无阻塞**：R2a 已收口并完成本地提交，等待用户下达下一阶段指令（R2b 或 Phase M2）。

## 4. 预算与已用额度
- **R2a 阶段预算**：US\$0.00（全程 0 API 费用，全部在标准沙箱内完成）。
- **累计已用额度**：US\$0.00（M0 + M1a + M1b + R1 + R2a 全程 0 费用）。

## 5. 下一步唯一动作
- 等待用户指令开启 **R2b（多领域 Studio）** 或 **Phase M2（2 号多旋翼无人机领域包）**。
