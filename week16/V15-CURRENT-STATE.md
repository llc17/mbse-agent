# V15 当前热状态（单屏覆写）

更新时间：2026-12-23（M1b 全部交付 + 6 项自查加固 + 全量 127/127 零跳过验收通过，完成本地提交，待开启 M2）

## 1. 当前目标与阶段
- **阶段**：**M1b（独立通用渲染链、SysML 多端口引擎、无人机 ELK 硬检与轻量 eIDS）** 已全部验收通过并完成本地提交；**M2 尚未启动**。
- **目标**：待用户指示后开启 Phase M2（2 号多旋翼无人机领域包 `packs/multirotor_uav/`、物理模型与全链路闭环）。

## 2. 已完成里程碑与单测基线
- [x] **M0 双探针基线**（commit `8b33779`）+ **M1a-0 纯复制基线**（commit `4fed257`）+ **M1a 路由与 0 API 实测回归**（commit `29e4f14`）：`m0_probe/`、`week16/v14_sysml/` 与 `week15/` 全程零改动。
- [x] **M1b 独立通用渲染链（`mbse_core/render/`，零 `import v14_`）**：
  - 落地 `view_types.py` / `layout_engine.py`（`shutil.which("node")` 优先，支持子集视图与 5 项几何硬检）/ `svg_render.py` / `drawio_export.py` / `html_preview.py`，严格锁定 `studio_assets/studio.js` 的 `v14-clickable`、`data-sysml-id` 与 `elements_index` 契约。
- [x] **M1b 通用多端口 SysML 引擎（`mbse_core/sysml/`）**：
  - 落地 `parser.py`（小车+无人机混合预热 + 线程安全后台异步预热）、`generic_ir.py`、`generic_extractor.py`（支持 `item`/`port`/`interface`/`FlowUsageContext` 3 段路径、独立正反端口与 `~` 共轭翻转及 `MetadataFeatureContext` 5 类注解）、`generic_validator.py`（`SYSML-01..05`）、`generic_views.py`（BDD + IBD 同端口对 `interface+flow` 折叠聚合与四边分区摆位）、`generic_patcher.py`（`value_span` 原地改数 + `@Locked` 二次确认）。
  - 无人机实测：`sample_uav_full.sysml`（7 单机/8 部件用法/14 端口/7 接口/6 流/94 标量）与 `sample_uav_full_3x_stress.sysml`（25 单机/26 部件用法/43 端口声明/39 接口/32 流/225 标量）均 `SLL` 无损提取且 BDD + IBD 通过 ELK `0.12.2` **5/5 几何硬检**。
- [x] **M1b 轻量 eIDS、1 号卡带接线与合规套件**：
  - 落地 `mbse_core/eids/`（`model.py` / `projector.py` / `checker.py` `EIDS-01..03` / 零泄密独立手写 12 表 + 3 视图 SQLite `exporter.py`）；接入 `packs/stair_climber/eids_adapter.py`、`v15 eids-check` / `export-eids-db` 与 `v15_chat.py` 非阻塞后台预热（冷启首屏 `2.374 s`）。
  - 落地强类型 9 项合规套件 `tests/pack_compliance.py` 与 `tests/test_m1b_core_and_uav_sysml.py`（7 项专项测试全绿）。
- [x] **全量离线单测（标准沙箱内，0 API）**：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`127 / 127 PASS`（0 跳过，245.94 s）** = V14 `101/101` + M0 `9/9` + M1a `10/10` + M1b `7/7`（含 4 项 P1 + 2 组 P2 自查防回归断言）。

## 3. 阻塞与待确认
- **无阻塞**：M1b 已完整收口并提交，等待用户下达开启 **Phase M2** 的指令（按规范不擅自跨阶段启动 M2）。

## 4. 预算与已用额度
- **M1b 阶段预算**：US\$0.00（全程 0 API 费用，全部在标准沙箱内完成）。
- **累计已用额度**：US\$0.00（M0 + M1a + M1b 全程 0 费用）。

## 5. 下一步唯一动作
- 等待用户指令正式启动 **Phase M2**（2 号多旋翼无人机卡带与闭环验证）。
