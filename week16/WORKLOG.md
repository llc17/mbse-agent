# V15 (`week16`) 工作日志（WORKLOG）

## 2026-12-23 — M0（物理 + SysML 双探针）完整落地与实测验收

### 1. 环境实测确认与 Day-1 标配
- **OpenModelica**：`OpenModelica v1.25.7 (64-bit)`（命令：`& "D:\openmodelica\bin\omc.exe" --version`）
- **Python / Node / sysmlpy**：`Python 3.13.3`（`-X utf8 -B`）、`Node v24.13.0`、`sysmlpy 0.34.1`
- 新建 `week16/.gitignore`（屏蔽 `ids/`、`projects/`、`results/`、`m0_probe/out/`、`*.sqlite*`、`*.db`、`*.csv`、`*.log`、`.env*`、`__pycache__/`、`*.pyc`）、`week16/AGENTS.md`、`week16/V15-CURRENT-STATE.md`、`week16/WORKLOG.md`。
- 复制隔离 `week15/v14_sysml/parser.py`（commit `f3bab07`）→ `week16/m0_probe/_vendor_v14/parser.py`，零直接 `import week15`。

### 2. 一手公开数据源逐项核对（核对日期：2026-12-23）与 L0 全量前置冻结
所有数字均通过浏览器打开原始官方/分销商页面逐字核对，严禁照抄搜索摘要：
1. **单件 1（4S 10 寸）**：`T-Motor / Ligpower AIR2216II-KV920 + T1045 @ 16.0 V`（15 点实测表，30%–100%）
   - URL：`https://cdn.robotshop.com/media/T/Tmo/RB-Tmo-266/pdf/ligpower_airgear_450ii_combo_set_multi_rotor_uav_p_datasheet.pdf`
   - 说明：Holybro 官网（含商品页、ARF 页、备件页与站内检索）均未公布 2216-920KV 拉力表，标注为“同规格替代公开实测数据”。
2. **单件 2（6S 15 寸）**：`T-Motor MN4014 KV330 (Report NO. MN.00026) + T-MOTOR 15*5CF @ 22.2 V`（5 点实测表）
   - URL：`https://store.tmotor.com/cn/product/mn4014-kv330-motor-navigator-type.html`（交叉核对 `https://www.dronivo.de/T-Motor-MN4014-Brushless-Electric-Motor`、`https://www.heliengadin.com/products/tmotor-mn4010-multirotor-fixed-wing-uav-motor-kv370-kv475-kv580-copia-1`）
   - 说明：全网官方与授权分销商均为 5 点表，仅验证单件层（无整机对标）；官网中文页最大持续功率误印 `104W`，授权分销商核实为 `750W`。
3. **整机基准**：`Holybro S500 V2 Development Kit`（SKU `30184`）
   - URL：`https://holybro.com/products/s500-v2-development-kit`、`https://holybro.com/products/s500-v2-kit`
   - 核实：整机不含电池 `915 g`（ARF `782 g`，轴距 `480 mm`），4×`2216 KV920`、4×`BLHeli S 20A`、4×`1045` 桨、板载 PDB `60A` 持续 / `100A` 峰值；推荐 `4S 3000–5000mAh 20C+ XT60`；无载荷标称悬停 `~18 min`（5000mAh 测试）；最大载重 `1500 g`（不含电池，70% 油门）。
4. **电池参考**：`Gens ace 5000mAh 4S 45C 14.8V Air Classic`
   - URL：`https://genstattu.com/gens-ace-5000mah-4s-45c-14-8v-lipo-battery-pack-with-dean-plug/`、`https://genstattu.com/gens-ace-5000mah-4s-45c-14-8v-g-tech-lipo-battery-pack-with-ec5-plug/`
   - 核实：Deans 版 `480 g ±20 g`、EC5 版 `468 g ±20 g`；官网均未标内阻。
5. **前置冻结 L0 参数（跑前锁定、跑后零调参）**：
   - 文件：`week16/m0_probe/bench_data.json`
   - **`frozen_l0_sha256`**：`fe0c6b6d7d5e980f52d67b9d335e4836b047ad4f8c7fb143a30381d89ab71007`
   - 核心冻结项：电池质量 `0.480 kg`（区间 `[0.430, 0.530]`）、可用容量比 `0.95`（区间 `[0.90, 1.00]`）、14 点 1S LiPo OCV 曲线、整包等效内阻 `50 mΩ`（扫频 `0.5x–2.0x`）、航电稳态功耗 `8 W`（区间 `[5, 12]`）、$C_D A = 0.060\text{ m}^2$（`±20%`）、下降功耗下限 `0.85 * P_hover`、上界增量效率 `0.65`。

### 3. M0-a 物理探针实测结果与排错记录
- **单件拟合与 LOOCV**：
  - 单件 1（15 点）：$P(T) = 11.091 - 1.553T + 5.697T^{1.5}$，内 13 点 LOOCV 最大误差 `2.812%`（全 15 点最大 `12.319%`），≤ 5% **PASS**；L0 动量兜底严格单调（均值误差 `7.9%`）。
  - 单件 2（5 点，仅单件层）：内 3 点 LOOCV 最大误差 `3.095%`（两端点外推最大 `6.005%` 仅披露），≤ 5% **PASS**。
- **Modelica 边界缺陷闭环（零 L0 调参）**：
  - 现象：首轮 `collapse_probe` 在 `t=0` 即 $\Delta < 0$，由于 Modelica `when` 仅对上升沿触发且 $\frac{d\sqrt{\Delta}}{d\Delta}$ 在 $\Delta\to 0^+$ 奇异，导致未置位 `voltage_collapsed` 且积分器退出 `-11`。
  - 修复：为 6 个安全事件补齐 `initial() and ...` 初始触发条件，并将崩溃终止触发设在分岔前沿 $\Delta \le 10^{-3}$（绝不截断掩盖续算），`collapse_probe` 设为从 $\Delta > 0$ 起飞并于爬升中触发崩溃。
  - 验证：重跑单次编译 + 26 工况 `-override` 全部 0 警告、0 退出码；`collapse_probe` 于 `t = 1.163 s` 干净置位 `voltage_collapsed = True` 并终止；26 工况数值积分自检最大残差降至 `6.49e-14`。
- **核心对标与对照结论（均 PASS）**：
  - 纯 Python RK4 双求解器核对：`SOC=20%` 时间差 `0.0004%`、`V=3.5V` 时间差 `0.0006%`、`600 s` 电流/电压差 `0.0000%`（< 0.5%）。
  - 整机悬停对标（仅验证稳态功率链路）：口径 A（`SOC=20%`）`19.62 min` `[16.65, 22.35]`（误差 **`9.00%`**，18.0 min 落入区间）；口径 B（`V_cell=3.5V`）`21.26 min` `[11.03, 25.25]`（误差 `18.09%`，18.0 min 落入区间）。
  - 三组对照（静动态同功耗模型 × 前飞上下界）：Case A 下/上界静动态均 `PASS`（$C_D A \pm 20\%$ 落地 SOC 变动 `0.83%`）；Case B 下/上界静态均 `PASS`（SOC `27.7% / 22.2%`），动态均因欠压 `FAIL`（最低端压 `13.50 V / 13.38 V`）；Case C 静动态均 `FAIL`。
  - Case B 内阻扫频（基准 `50 mΩ`）：`0.5x (25 mΩ)` 上下界均 `PASS`（`14.36 / 14.26 V`），自 `0.75x (37.5 mΩ)` 起至 `2.0x (100 mΩ)` 上下界均因欠压 `FAIL`。

### 4. M0-b SysML 探针实测结果与 M1 发现
- 语法踩坑修复：`ref` 与 `frame` 为 SysML v2 保留字，改为 `refId` 与 `mount` 后全部 3 份样板 0 语法错误。
- AST 重要实测发现：`sysmlpy 0.34.1` 将 `flow` 解析为 **`FlowUsageContext`**（配 `FlowDeclarationContext` / `FlowEndContext`），而非 V14 `NON_SUBSET_CONTEXTS` 中旧名 `FlowConnectionUsageContext`。
- 测速与 `value_span`（预热后 3 次取中位数）：
  - `sample_uav_full.sysml`（10754 chars / 274 lines）：**`120.96 ms`**、`SLL (3/3)`、`value_span` `94/94`、原地改数复解析 `PASS`。
  - `sample_uav_full_3x_stress.sysml`（24980 chars / 542 lines，单机/接口/流均 3.6x–5.6x）：**`204.78 ms`**、`SLL (3/3)`、`value_span` `225/225`、改数复解析 `PASS`；字符 `2.323x` → 耗时 `1.693x` 线性可控。
  - `sample_uav_fast_fallback.sysml`（8699 chars / 203 lines）：**`57.61 ms`**、`SLL (3/3)`、`value_span` `98/98`。
- 锁定 M1 采用标准 SysML v2 `port def / item def / interface def / flow` 语法，并输出 5 项 M1 改造清单。

### 5. 离线单测与产物检查
- `python -X utf8 -B -m unittest discover -s tests -v`：**`9 / 9 PASS`**（0 API 费用）。
- 产物：`m0_probe/out/M0验收报告.md`、`m0_probe/out/m0a_flight_profiles.svg`、`m0_probe/out/m0a_report.json`、`m0_probe/out/m0b_report.json`。
- Git 边界核查：`week16/ids/`、`results/`、`m0_probe/out/` 均被 `.gitignore` 屏蔽；`week15/` 零修改；源码与文档无个人绝对路径或密钥泄露。

### 6. 跨模型复核收尾修订（2026-12-23，0 费用、零 L0 调参、零 OMC 重跑）
响应独立跨模型评审的 7 条指正，完成 1 轮轻量文字、口径与归档修订（`bench_data.json` 与 `frozen_l0_sha256` 100% 未动）：
- **悬停双口径透明归因 + 单因子灵敏度**：明示蓝图未预先锁定主过关口径——口径 A `9.00%`（≤15% 档）、口径 B `18.09%`（15–25% 归因档）；补充四因子单变量灵敏度拆解，量化证明口径 B 宽区间主要由内阻单一因子导致（`[25, 100] mΩ` 单独导致 `Δ9.00 min` 跨度）。
- **Case B 结论补全前提**：报告与 SVG 标题统一明示“仅当整包含线损等效内阻 `R_pack ≥ 37.5 mΩ` 时，Case B 出现静态 PASS / 动态欠压 FAIL（`25 mΩ` 时上下界均 PASS）”。
- **数值检查定性收紧**：纯 Python 核对明确标注为“跨求解器实现一致性检查（共享同一方程，非独立物理验证）”，能量/库仑计残差标注为“电路恒等式数值积分自检”。
- **M0-b 扩展倍率、冷启动风险与证据分层**：并列披露结构倍率（单机 `3.25x` / 接口 `5.57x` / 流 `5.33x`）与文本倍率（字符 `2.323x` / 行数 `1.978x` → 耗时 `1.706x`）；将新进程 **`21.13 s` ANTLR 冷启动预热**立项为 M1/M2 显式架构风险；M1 改造清单拆分为【M0-b 实测】与【M1 推断】两层。
- **报告归档与复测**：受 Git 跟踪定稿报告同步落盘至 `week16/M0验收报告.md`；沙箱内复跑 `run_m0b_sysml_probe.py`、`run_m0a_physics_probe.py --stage analyze` 与 `tests/test_m0_probe.py` 全部退出码 `0`（**`9 / 9 PASS`**）。


## 2026-12-23｜Phase M1a：无损迁移、项目身份证路由与 0 API 真实端到端回归

### 1. M1a-0 纯复制基线（commit `4fed257`）
- 从只读基线 `week15@f3bab07` 完整无损复制 156 个受 Git 跟踪的运行/模板/黄金样例/测试文件至 `week16/`（逐文件 SHA-256 校验一致），显式建好本地 `week16/projects/`，并在 `week16/.gitignore` 补齐 4 个只读 `outputs/` 白名单（覆盖仓库根 `.gitignore` 的 `outputs/` 屏蔽）及 `.studio.lock`、`api.txt` 屏蔽。
- 全量静态安全扫描确认：AST 零 `import week15/week14`、零个人用户名绝对路径、零 `sk-` 密钥、零硬编码 `week15` 写路径；`week15/` 与 M0 产物零变更。经用户确认后执行首次本地提交（commit `4fed257`）。

### 2. M1a 增量改造（`v14_sysml/` 零改动）
- **OMC 隔离与只读保护**：
  - `v14_core/v14_workflow.py` 将 `V14_OMC_WORK_ROOT` 隔离至 `results/omc-work/v15-runs/`（纯 ASCII，彻底隔离 M0 根产物），并在 `confirm`/`generate`/`omc-run`/`compile`/`simulate` 写入口增加 `assert_writable_project_dir` 硬校验；
  - `v14_core/v14_project_base.py` 新增 `is_readonly_legacy_path` 与 `assert_writable_project_dir`，阻止向 `week14` 与 `week15` 写入；
  - `v14_studio.py` 将只读保护由 `week14` 扩展至 `week14` + `week15`（缓存严格落盘在 `week16/results/studio-cache/`）。
- **强类型契约、项目身份证与多领域注册表**：
  - 新增 `packs/protocol.py`：定义 `PackDescriptor`、`DomainPack` 协议与 9 项强类型返回 Dataclass（`SpecReadResult`、`PreflightResult`、`DesignPromptResult`、`DerivationResult`、`SysmlBuildResult`、`EidsResult`、`ModelicaAssembleResult`、`JudgeResult`、`DiagnoseResult`）；
  - 新增 `mbse_core/runtime/project_store.py`：原子读写 `project.json`（`schema_version`/`domain`/`pack_version`/`created_at`），拒绝路径穿越、盘符相对路径、符号链接与写入 `week14`/`week15`，对无 `project.json` 的历史 V14 爬楼车目录提供零写入只读回退 `domain="stair_climber"`；
  - 新增 `mbse_core/registry.py`：`DomainRegistry` 管理领域注册、列举与按项目目录自动路由（`mbse_core/` 零 `import v14_`）。
- **1 号卡带与 `v15` 统一转交外壳**：
  - 新增 `packs/stair_climber/pack.py` 与 `packs/bootstrap.py`：薄适配实现 9 项强类型方法，老爬楼车全部生命周期命令原样委托 `week16` 内 `v14.py` / `v14_core` / `v14_sysml`，`new_project` 自动写入 `project.json`；
  - 新增 `v15.py`、`v15.ps1`、`v15_chat.py`：提供 `domains`、`doctor`、`new <项目名> --domain <id>`、全部按 `project.json` 路由的生命周期转发与轻量选领域转交对话外壳；
  - 新增 `tests/test_m1a_routing.py`（8 项离线单测，覆盖强类型契约、路径/符号链接/只读边界、多领域路由、未知领域报错、`StairClimberPack` 离线链、`v15.py`/`v15.ps1`/`v15_chat.py` 与导入隔离断言）。

### 3. 0 API 真实 OpenModelica 端到端回归与全量门禁
- **`Asym2_S2A0中文回归`（`V13Planar`，0 API，仅 `omc-run` 单步走沙箱外授权）**：基于仓内 `tests/fixtures/golden_designs/asym2_planar/` 经 `v15.py` 走通 `build-sysml`（四视图 ELK `0.12.2` 全检通过）→ `confirm` → `generate` → `check-sources` → `parse` → `omc-run`；实测 `OpenModelica v1.25.7 (64-bit)` 上楼 **`44.04 s`**、下楼 **`66.27 s`**、`analysis_status=PASS`、任务结论 `完成`、可信度 `通过`（能量残差 `4.92e-05`），工作目录严格位于 `results/omc-work/v15-runs/`。
- **`四轮极简_S2A实机验收`（`V13MultiBody`，0 API，仅 `omc-run` 单步走沙箱外授权）**：基于仓内 `tests/fixtures/golden_designs/four_wheel/` 经 `v15.py` 走通 `v1`（`--free-generic-control`）→ `patch`（`stepCount=8, stopTime=90.0`）→ `sync`（派生 `v2`）→ `omc-run`，实测 `PASS` / `完成`，使原 V14 多体 `v2` 诊断/追问/复开用例零跳过执行。
- **全量离线单测（标准沙箱内，0 API 费用）**：`python -X utf8 -B -m unittest discover -s tests -v` 实测 **`118 / 118 PASS`（0 跳过，耗时 227.45 s）**（V14 `101/101` 0 跳过 + M0 `9/9` + M1a `8/8`）；`v15.py domains`、`v15.py doctor`、`.\v15.ps1 domains` 冒烟全过。

### 4. M1a 深层自查与终审加固（4 项 P1 + 2 项 P2，0 API）
- **全链路只读写保护封口**：将 `readback` 归入 `v15.py` 写命令集并增加 `diagnose --save`、`judge --recompute` 条件写拦截；同步在 `v14_workflow.py`（`run_v14_readback`、`run_v14_judge` 写分支）、`v14_post_sim.py`（`run_v14_diagnose(save=True)`、`run_v14_readback_drill`）、`v14_improve_control.py` 及 `v14.py`（`build-sysml`/`sync`/`patch`）全量补齐 `assert_writable_project_dir`，同时保持 `v14_sysml/` 零改动。
- **多体诊断契约归一化**：`StairClimberPack.diagnose()` 补齐 `V13MultiBody` 的 `root_cause_code` 归一化逻辑（`PASS_COMPLETE` / 硬件瓶颈码 / 可信度与时窗码），实测平面车与多体车均返回完整非空字段。
- **边界与参数对齐加固**：`v15._FLAGS_WITH_VALUE` 补齐 `--simulate-timeout` 并加单测自动校验与 `v14.build_parser()` 零遗漏；`project_store.py` 补齐 Windows NTFS Junction（`Path.is_junction()`）与尾随点号项目名拦截；`v15_chat.py` 对 `new <项目名> --domain` 漏写参数显式报错。
- **终审全量复测（标准沙箱内，0 API）**：`tests/test_m1a_routing.py` 扩至 10 项（新增实机 `pack.judge()`/`pack.diagnose()`、全量带值参数一致性、跨工作目录调用及 `week15` 写保护防回归）；全量 `python -X utf8 -B -m unittest discover -s tests -v` 实测 **`120 / 120 PASS`（0 跳过）**（V14 `101/101` + M0 `9/9` + M1a `10/10`）。


## 2026-12-23｜Phase M1b：独立通用渲染链、SysML 多端口引擎、无人机 ELK 硬检与轻量 eIDS

### 1. 独立领域无关渲染链（`mbse_core/render/`，零 `import v14_`）
- 新增 `view_types.py`、`layout_engine.py`、`svg_render.py`、`drawio_export.py`、`html_preview.py` 及 `__init__.py`，完全解耦 `v14_sysml/`（`week16/v14_sysml/` 保持零改动）。
- `layout_engine.find_node_executable()` 改为 `shutil.which("node")` 优先（`D:\node.js\node.exe` 兜底），新增 `layout_view_graphs()` 原生支持 BDD + IBD 子集布局与 ELK `0.12.2` 全部 5 项几何硬检；`view_types.size_view_node()` 为 4 个方向（`WEST/EAST/NORTH/SOUTH`）多端口与外置标签预留边长余量。
- 严格锁定 `studio_assets/studio.js` DOM/JSON 契约（`v14-clickable`、`v14-node`、`data-sysml-id`、`data-node-id`、`data-view`、`data-start-line`、`data-end-line` 与 `elements_index`），并补齐多领域节点/连线色板（`power_bus` 红实线、`logic_power` 橙实线、`control_signal` 蓝虚线、`data_link` 紫虚线、`mech_load` 灰实线、`flow_isolated` 青虚线）。

### 2. 通用多端口 SysML 引擎（`mbse_core/sysml/`）
- 新增 `parser.py`（混合小车+无人机 DFA 预热样板 + 线程安全锁 + 非阻塞守护线程 `start_async_warmup()` 与 `ensure_parser_warmed()`）、`reserved.py`、`generic_ir.py`、`generic_extractor.py`、`generic_validator.py`、`generic_views.py` 与 `generic_patcher.py`。
- **实测 AST 修复闭环**：实测核验 `sysmlpy 0.34.1` 将 `~PortDef` 解析为 `ConjugatedPortTypingContext`、将 `flow` 解析为 `FlowUsageContext`（配 `FlowDeclarationContext`/`FlowEndContext`）、将 `@Locked`/`@Origin`/`@Equivalent`/`@BackendHint`/`@JudgeBinding` 解析为 `MetadataFeatureContext`（配 `MetadataBodyFeatureContext`）。修复并补齐全部 5 类元数据提取与双向正反断言，实测 `@Locked` 拦截与二次确认解锁、`~` 共轭端口方向自动翻转（`in ↔ out`）均精准生效。
- **IBD 确定性视觉聚合与四边分区摆位**：底层 IR 完整保留全部 `interface` 与 `flow`；出图时将同端口对 `flow` 介质与方向折叠至接口标签（仅孤立流另画青虚线），端口按类别自动分区（电源左入右出、控制/数据上入下出、机械底入顶出）。

### 3. 轻量 eIDS 引擎、1 号卡带接线与 CLI/Chat 增量接入
- 新增 `mbse_core/eids/`（`model.py` / `projector.py` / `checker.py` / `exporter.py`）：
  - `eids_view.json`（`v15_eids_v1`，`authority="model.sysml"`）附 `EXT` 标记与 16 位 SHA-256 `value_hash`；
  - `checker.py` 聚焦 `EIDS-01`（受控来源 `L0|L1|L2|user|derived` 与哈希防篡改）、`EIDS-02`（需求 `satisfy/verify` 覆盖度告警）与 `EIDS-03`（可扩展领域物理规则钩子）；
  - `exporter.py` 零泄密独立手写通用 SQLite DDL（不复制 `week16/ids/` 任何内容），启用 `PRAGMA foreign_keys = ON`，单向原子导出 12 标准表 + 3 只读汇总视图（`v_unit_dictionary` / `v_requirement_coverage` / `v_validation_findings`）并自检查询通过。
- 新增 `packs/stair_climber/eids_adapter.py` 并将 `StairClimberPack.build_eids()` 从 M1a 占位切换为真实薄投影；`v15.py` 新增 `eids-check` 与 `export-eids-db`（严格执行 `week14`/`week15` 只读保护）；`v15_chat.py` 接入非阻塞后台异步预热（冷启首屏实测 `2.374 s` 秒出菜单）。

### 4. 强类型合规套件与 M1b 全量门禁实测（标准沙箱，0 API 费用）
- 新增可复用 9 项强类型合规套件 `tests/pack_compliance.py`（严格对齐 `packs/protocol.py`）与 M1b 专项单测 `tests/test_m1b_core_and_uav_sysml.py`（7 项）。
- **无人机 ELK `0.12.2` 五项几何硬检实测（`all_views_passed=True`，0 违例）**：
  - `sample_uav_full.sysml`（7 单机/8 部件用法/14 端口/7 接口/6 流/94 标量，`SLL` `64.2 ms`）：BDD `18 节点 / 8 边`（`2702.86×1090.0`，`158 ms`）+ IBD `7 节点 / 14 端口 / 7 聚合边`（`3364.0×757.0`，`45 ms`）均 **5/5 PASS**；
  - `sample_uav_full_3x_stress.sysml`（25 单机/26 部件用法/43 端口声明/39 接口/32 流/225 标量，`SLL`）：BDD `40 节点 / 26 边`（`8819.0×1242.0`，`226 ms`）+ IBD `25 节点 / 78 端口 / 39 聚合边`（`4741.62×2771.5`，`174 ms`）均 **5/5 PASS**。
- **CLI 与离线预览产物（位于 `.gitignore` 屏蔽目录 `results/m1b-preview/`）**：
  - `v15.py eids-check "Asym2_S2A0中文回归" --json`：`PASS`（6 部件 / 71 标量 / 3 接口 / 4 需求，ERROR=0，WARN=0）；
  - `v15.py export-eids-db "Asym2_S2A0中文回归" --out "results/m1b-preview/asym2_eids.sqlite" --json`：12 表 / 3 视图 / `foreign_keys_ok=true`；
  - 离线目视预览：`results/m1b-preview/uav_full_preview.html`、`uav_3x_preview.html`、`uav_full_bdd.svg`、`uav_full_ibd.svg`、`uav_full.drawio`（零 `http://`/`https://` 外链）。
- **全量离线单测**：`python -X utf8 -B -m unittest discover -s tests -v` 实测 **`127 / 127 PASS`（0 跳过，244.23 s）** = V14 `101/101` + M0 `9/9` + M1a `10/10` + M1b `7/7`；隔离扫描确认 `week16/v14_sysml/` 与 `week15/` 零修改、零违规导入、零密钥与个人路径泄露。

### 5. M1b 终审自查与 6 项加固闭环（4 项 P1 + 2 组 P2，0 API）
- **爬楼车 eIDS 适配器修复**：修正 `eids_adapter.py` 中 `evaluate_judge_overlay` / `by_short_name` / `measured_display` 与 `spec_audit.json` `field_name` 键名错配（移除静默吞异常），并补齐地形数组字段与 `custom_parts` 投影；重导 `results/m1b-preview/asym2_eids.sqlite` 实测 `v_requirement_coverage` 4 条需求全部为 `PASS` + 真实实测值（`0.172756` / `4.921e-05` / `0` / `完成`），`v_unit_dictionary` 正确归类为 `user`（48 项）与 `L0`（23 项）。
- **SysML 语义校验与原地改数防注入加固**：`generic_extractor.py` 补全单机/定义/项/端口特征标识收集与重复端口记录；`generic_validator.py` 补齐重复单机/短名/端口/接口/流拦截（`SYSML-01`）以及跨物理介质错接与 `InterfaceDef` 端类型失配拦截（`SYSML-04`，兼容 `~` 共轭）；`generic_patcher.py` 补齐单标量类型严格校验（禁分号/换行/非有限数注入）与复解析 AST 计数不变性门禁。
- **CLI/HTML 一致性收口**：`StairClimberPack.dispatch_cli()` 补接 `eids-check`/`export-eids-db` 与 `STAIR_CLIMBER_COMMANDS` 对齐；`html_preview.py` 补齐 `renderGridView()` JS 消除 `FourViewsBundle` 空白页签风险；`v15.py` 在 `eids-check`/`export-eids-db` 接入 `ensure_parser_warmed(announce=not args.as_json)`。
- **全量复测**：`tests/test_m1b_core_and_uav_sysml.py` 同步补齐全部 6 项防回归断言，全量 `python -X utf8 -B -m unittest discover -s tests -v` 实测 **`127 / 127 PASS`（0 跳过，245.94 s）**。


---

## 2026-12-23 · 修复阶段 R1（M2 启动前 10 项止血修复与实测回归，0 API）

### 1. M0 物理探针 t=0 红线锁存、非负 NNLS 与双求解器补齐（P0-1）
- **`m0_probe/MultirotorMissionProbe.mo`**：移除离散红线与截止时间上的 `fixed=true` 冲突，改用 `initial equation` 在 `t=0` 精确锁存 6 项红线及 `t_soc_cutoff`/`t_v_cutoff`，并用 `when voltage_collapsed and time > 0.0` 处理 `t=0` 崩溃终止；OpenModelica v1.25.7 编译 `getErrorString()` 为空（0 警告、0 错误）。
- **`m0_probe/run_m0a_physics_probe.py`**：
  - `fit_propulsion_curve()` 改为 3 变量主动集物理非负约束最小二乘（$c_0\ge 0, c_1\ge 0, c_2>0$）：单件 1 得 $P(T)=7.969 + 0.000T + 5.316T^{1.5}$（内 13 点 LOOCV 最大 `3.14%`，全 15 点 `3.57%`）；单件 2 得 $P(T)=0.000 + 2.198T + 2.745T^{1.5}$（内 3 点 LOOCV 最大 `2.60%`，彻底消除低推力负功率外推）。
  - `stage_prepare()` 批前清理旧 `*.csv`、`run_rc.txt` 与旧 `MultirotorMissionProbe.exe`，`.mos` 校核 `buildModel` 成功并逐工况记录 `rc`；`stage_analyze()` 强制核验 26 工况全部 `rc==0`。
  - `summarize_omc_run()` 增设基于 `min(v_bus)` / `max(i_pack)` / `max(i_esc)` / `max(t_motor - t_max_avail)` / `min(delta)` 的独立时序极值兜底核判并校验与 OMC 离散事件 100% 一致。
  - 新增 `mode=1` 五段任务（`case_b_upper_r100`）Python RK4 vs OMC 双求解器交叉核对：落地 SOC 差 `0.0135%`、最低端压差 `0.0153%`、峰值电流差 `0.2560%`、`flags_match=True`。
  - 未改动 `m0_probe/bench_data.json` 任何已冻结 L0 参数（`frozen_l0_sha256` 保持 `fe0c6b6d7d5e980f52d67b9d335e4836b047ad4f8c7fb143a30381d89ab71007`）；重跑 OMC 26 工况并刷新 `m0_probe/out/m0a_report.json` 与 `week16/M0验收报告.md`：`collapse_probe` 实测 `voltage_collapsed=True`、`undervoltage=True`、`voltage_extrapolation_warn=True`（`t=1.12 s`）；整机悬停口径 A `19.72 min`（误差 `9.57%`，≤15% PASS）、口径 B `21.38 min`（误差 `18.77%`，15–25% 归因档），26 工况最大积分自检残差 `7.89e-14`。

### 2. 无人机 SysML 样板质量双计修正（P0-2）
- **`m0_probe/sample_uav_full.sysml`**：`Airframe.dryMassKg` 拆分为纯空机架结构重 `0.390 kg`（由 L1 ARF `0.782 kg` 扣除 `4*(0.021+0.064+0.013)=0.392 kg` 推导，`@Origin(level="derived")`），BOM 按 `equivalent_count` 求和精确等于 `1.395 kg`；补齐 `battery` 的 `:>> vCutoffCellV = 3.50 { @Origin { level = "L0"; refId = "frozen_m0"; } }` 及各单机关键 `@Origin` 注解。
- **`m0_probe/sample_uav_full_3x_stress.sysml`**：统一载荷计量口径至 `<U7> gimbal.massKg = 1.200`，将 `Mission.payloadMassKg` 设为 `0.0`（仅计 BOM 外附加任务载荷），消除 `+1.20 kg` 双计（整机总重 `5.565 kg <= 6.50 kg`）。
- 重跑 `m0_probe/run_m0b_sysml_probe.py` 刷新 `m0b_report.json`：三份样板均 `SLL (3/3)`，`value_span` 分别 `113/113`、`225/225`、`98/98` 全命中且改数回环 PASS。

### 3. 通用 SysML 引擎、并发预热、路由与防污染加固（P0-3 / P0-4 / P0-5 / 3 项 P1）
- **通用 IR 与提取器（`generic_ir.py` / `generic_extractor.py`）**：保留全部 composite `PartDef` 到 `ir.part_defs`（标记 `is_composite`）；按 `@BackendHint > Requirements subject > 顶层无父引用` 确定性选取根系统；支持 3+ 层嵌套 `package` 与嵌套 `part` 子树（`UnitNode.parent_unit`/`children` 向后兼容）；补齐 `_extract_body_metadata` 的 `nested_stop`（加入 `PortUsageContext`/`PortDefinitionContext`/`ItemDefinitionContext`/`InterfaceDefinitionContext`/`RequirementUsageContext` 等）；修复 `ConnectionUsageContext` 端口类别回退与 `unitScale` 容错；端口/接口分类优先读取 `@PortDomain`，改用 CamelCase 分词 + 词边界正则（`can/uart/i2c/spi/data` 先于 `bus`，`\b5v\b` 替代 `"5v"`，未知接口回退 `generic` 并同步 `svg_render.py`/`generic_views.py`）。
- **双轨解析并发竞态与预热超时（`parser.py` / `v15_chat.py`）**：`ensure_parser_warmed(wait_timeout=...)` 超时改为抛 `TimeoutError` 不再落入二次预热；新增 `wait_for_warmup_if_running()` 并在 `V15ChatShell.handoff_project()` 转交任何领域包前等待预热屏障，零改动 `week16/v14_sysml/`。
- **路由、项目存储与 eIDS CLI（`project_store.py` / `v15.py` / `mbse_core/eids/cli.py` / `packs/stair_climber/pack.py`）**：`project_store.py` 从历史爬楼车标记移除通用 `model.sysml`/`manifest.json`/`judge.json`（仅当 `model.sysml` 显式含 `V13Planar`/`V13MultiBody`/`Chassis` 或存在强爬楼车特征时才回退）；`v15.py` 动态汇总已注册领域包命令、消除不存在项目目录静默回落爬楼车；抽离 `mbse_core/eids/cli.py` 消除 `packs/stair_climber/pack.py` 反向 `import v15`；`v15 export-eids-db` 在 eIDS 存在 ERROR 时返回退出码 `1`（仅显式 `--allow-errors` 放行导出）。
- **原地改数与语义校验（`generic_patcher.py` / `generic_validator.py`）**：数值改用 `:.12g` 科学计数兼容格式修复 `1e-7` 归零；修改非 `user` `@Origin` 或解锁 `@Locked` 时原地降级为 `@Origin { level = "user"; refId = "patched"; }` 并返回 `provenance_changes`；复解析强制核验 `SLL` 并默认校核 `validate_generic_ir(new_ir)`；`generic_validator.py` 补齐 2 段流 `SYSML-04` 端口特征集回退校核、未定义 `PartDef`/`PortDef`/`InterfaceDef`/`ItemDef` 强校验、自环连接/流报错、重复 `req_id`/`case_id` 查重及孤立端口 WARN。

### 4. 全量离线单测与边界核验（标准沙箱，0 API）
- 补齐 `tests/test_m0_probe.py`、`tests/test_m1a_routing.py`、`tests/test_m1b_core_and_uav_sysml.py` 全部防回归单测（预览输出改落临时目录不再污染 `results/m1b-preview/`）。
- 全量离线单测 `python -X utf8 -B -m unittest discover -s tests -v`：**`130 / 130 PASS`（0 跳过，249.13 s）** = V14 `101/101` + M0 `11/11` + M1a `10/10` + M1b `8/8`。
- 只读基线核验：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/` 与 `m0_probe/bench_data.json` 零改动；未执行 `git commit` / `git push`，待用户验收确认。


---

## 2026-12-23 修复阶段 R2a：核心平台底座下沉与合规加固（基线 `6579848`）

严格按修订计划 `r2_implementation_plan.md`（Part A — R2a）及 6 项排雷约束，完成进入 Phase M2 前的核心领域无关平台底座下沉与合规套件加固（全程 0 API 费用、标准沙箱运行）：

### 1. 领域无关运行件（`mbse_core/runtime/`）与 `v15.py` 零 `v14_*` 耦合
- **`mbse_core/runtime/omc_runner.py`**（新增）：零 `v14_*` 依赖实现 `find_omc_executable`（`explicit > OMC_PATH > PATH > 默认安装路径`）、`assert_ascii_work_dir`（强校纯 ASCII 与 `week14/week15` 只读拒写）、`compile_modelica_once`（清理旧编译产物、生成纯 ASCII `.mos`、`encoding="utf-8", errors="replace"` 防 GBK 解码崩溃、封装 `TimeoutExpired`/`OSError`）及 `run_override_batch`（跑前清旧 CSV、参数 `>12` 自动落 ASCII `-overrideFile`、强制校验 `returncode == 0` 且产出非空 CSV）。
- **`mbse_core/runtime/budget.py`**（新增）：领域无关共享预算账本，实现 `BudgetPolicy`/`SlotUsageRecord`/`BudgetInspectResult`、`inspect_budget`、基于 `O_CREAT | O_EXCL` 跨进程锁与原子 `mkdir` 的 `claim_slot`、`finalize_slot`、`record_slot_transport_error` 与 `release_confirmed_unsent_slot`，支持 `Decimal` 多目录合并计费、SysML SHA-256 绑定核验、单动作纠错上限与未明回执硬阻断。
- **`v15.py`**：彻底移除对 `v14_core` 与 `v14_diagram` 的直接导入；`doctor` 切换为 `mbse_core.runtime.omc_runner`（`OMC_WORK_ROOT = week16/results/omc-work`）与 `mbse_core.render.layout_engine.find_node_executable`；`v15 diagram` 统一路由至 `mbse_core/render/diagram_cli.py`。

### 2. 协议子契约扩展与向后兼容动态路由（`packs/protocol.py`、`packs/stair_climber/pack.py`、`v15.py`）
- **`packs/protocol.py`**：保持 `DomainPack` 原 9 阶段 + 3 入口签名 100% 不变（零破坏 `_DummySecondPack` 的 `isinstance` 校验）；新增标准化 `Literal` 状态别名与校验常量、`CommandSpec`、`PackCapabilities`（带默认值挂载到 `PackDescriptor`）、`ConfirmResult` / `RenderViewsResult` / `SimulationResult` 以及 `@runtime_checkable` 增量能力子协议 `ConfirmablePack` / `RenderablePack` / `SimulatablePack`。
- **`packs/stair_climber/pack.py`**：补齐 `STAIR_CLIMBER_COMMAND_SPECS` 与 `capabilities`（`studio_backend="v14_legacy"`），落地 `confirm_design()` 与 `render_views()` 薄适配（实现 `ConfirmablePack` / `RenderablePack`），并在全部写入型方法入口补齐 `assert_writable_project_dir` 写守卫及解析前预热屏障。
- **`v15.py`**：保留 `_FLAGS_WITH_VALUE` 与 `_extract_positional_project_arg(rest, *, value_flags=None)` 单参兼容签名，动态合并已注册领域包 `CommandSpec.value_flags` 与读写触发标志；修复 `v15 <cmd> <project> --help` 优先按有效项目身份证路由。

### 3. 通用 eIDS 扩展点、Judge 求值与严格 SQLite（`mbse_core/eids/`、`packs/stair_climber/eids_adapter.py`）
- **`mbse_core/eids/judge_eval.py`**（新增）：领域无关 `@JudgeBinding` 安全 AST 求值器（支持 `bool`、链式不等式、`and/&&`、`or/||`、`not`、`abs/min/max`、点分与 `*` 通配符路径、外部注入 `metric_aliases`、单/多工况木桶汇总与数值单边不等式带符号裕度，布尔/复合约束严格返回 `None`）。
- **`model.py` / `projector.py`**：引入 `FieldCatalogEntry` 与 `EidsProjectionPolicy`，接入 `judge_eval` 产出真实 `PASS/FAIL/NOT_RUN/UNVERIFIED`、裕度与 `VerificationCase` 真实汇总（`PASS/FAIL/PARTIAL/NOT_RUN`）；收敛跨领域 `DEFAULT_CORE_FIELD_KEYS`。
- **`checker.py`**：新增 `expected_source_sha256` 陈旧投影检查（`EIDS-01 ERROR`）、悬空引用端口 `ERROR`、孤立端口与多源并接同 `in` 端口 `WARN`（`EIDS-02`）。
- **`exporter.py`**：保持 12 表 + 3 视图名称不变；`unit_values` 改严格 `INSERT`；`interfaces`/`flows` 增加可空外键 `source_port_id`/`target_port_id REFERENCES ports(port_id)` 与 `flows.item_ref REFERENCES items(name)`（空字符串一律转 `NULL`）；`requirements` 与 `v_requirement_coverage` 增补 `margin`。
- **`packs/stair_climber/eids_adapter.py`**：解析前调用 `wait_for_warmup_if_running()`，并补齐 `custom_parts` 与全部连接引用端点的 `EidsPort` 导出。

### 4. 渲染链补盲、完整通用视图与 `v15 diagram` 统一路由
- **`studio_assets/run_elk.js` & `layout_config.json`**：移除冗余深拷贝并加单图 `try/catch`，默认任一图失败维持顶层 `ok:false`（100% 兼容冻结 `v14_sysml/layout_engine.py`），仅显式传 `partial_ok:true` 时逐图隔离返回；`layout_config.json` 增补 `default_view` 兜底配置。
- **`view_types.py` & `layout_engine.py`**：容器分支支持序列化与尺寸计算 `node.ports`；`find_node_executable` 支持 `MBSE_NODE_EXE`；`run_elk_batch` 包裹 `TimeoutExpired`/`OSError` 为 `LayoutEngineError`；`layout_view_graphs` 按 `views` key 索引批跑；修复 `view_graph_to_elk` 中 `default_view` 的 `elk.direction` 误覆盖自定义 `RIGHT` 视图方向导致的 ELK 0.12.2 容器最小尺寸宽高互换问题；`check_view_geometry` 保留 5 项原硬检键名 + 新增 2 项硬检（`port_exit_direction`、`no_edge_label_node_overlap`）+ 可读性 `advisories`（`label_label_overlap`、异源 `collinear_edge_overlap`）。
- **`svg_render.py` / `drawio_export.py` / `html_preview.py`**：动态计算包含节点+端口标签+边标签真实包围盒的 SVG `viewBox` 并提供 `verify_svg_bounds()` 零裁切核验；中文 `frame_label` 框宽改用 `estimate_text_width`；清洗 `<marker>` ID 并支持 `id_salt`，补齐 `RequirementView` 图例；修复 `drawio_export` 容器 `stereotype` 漏转义并补容器端口导出；修复 `html_preview` 树搜索 CSS 注入（改纯 JS 子串匹配）、动态 Tab 编号并补齐需求/验证详情卡与 Grid 筛选统计条。
- **`generic_views.py` & `diagram_cli.py`**：`elements_index` 与 `browser_view` 补齐 `req:*`/`ver:*`；新增 `_build_requirement_view`、`build_generic_grid_view` 与 `build_generic_views`（保留 `build_generic_bdd_ibd_views` 兼容）并加多流标签截断保护；新增 `mbse_core/render/diagram_cli.py` 承载 `v15 diagram` 统一路由（零 `import v14_*`）。

### 5. 合规套件加固、专项单测与全量验收（0 API）
- 升级 `tests/pack_compliance.py`（自动调 `ConfirmablePack.confirm_design()`、实测 `assemble_modelica` 前后 `model.sysml` 磁盘 SHA-256、实测 `diagnose(save=False)` 前后整目录文件快照、新增 `week14/week15` 写拒测、双包共存防串台、eIDS 篡改/陈旧检及可选渲染硬检）与 `tests/test_m1a_routing.py`（零 `v14_*` 门禁扩展覆盖 `v15.py` 与 `v15_chat.py`，补测动态 `CommandSpec.value_flags`、`<project> --help` 身份证路由与 `v15 diagram`）。
- 新增 `tests/test_r2a_platform.py`（8 组综合单测，全在 `TemporaryDirectory` 内）。
- 全量实测：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`138 / 138 PASS`（0 跳过，259.64 s）**；
  - `python -X utf8 -B v15.py doctor --json`：**PASS**；
  - `python -X utf8 -B v15.py diagram render m0_probe/sample_uav_full.sysml --out results/r2a-smoke-uav --json`：**PASS**（BDD/IBD/Req 3 视图 7/7 硬检 + 0 advisories + SVG 零裁切 + GridView）；
  - 只读红线核验：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/`、`studio_assets/studio.html` 与 `studio_assets/studio.js` 零改动；已完成本地 `git commit`。


---

## 2026-12-23 · 修复阶段 R2b：能力驱动型多领域 Studio 最小闭环（146/146 离线单测 PASS，0 API）

### 1. 领域无关 Studio 服务端（`mbse_core/studio/`）
- **`mbse_core/studio/adapter.py`**（新增，零 `v14_*` 依赖）：定义 `@runtime_checkable` 协议 `StudioDomainAdapter` 与开箱即用的 `GenericSysmlStudioAdapter`，完整接通 `GenericSystemIR` 加载、多视图（BDD / IBD / RequirementView / GridView）+ 内联 SVG 与 `verify_svg_bounds()` 零裁切核验、eIDS 投影体检（含 `expected_source_sha256` 同步校验）、`judge.json` + `judge_eval` Judge Overlay 叠加计算、标量改数（直调 `patch_generic_scalars(..., validate=True)` 保留 `@Locked` 二次确认与 R1 provenance 自动降级）、可选仿真触发钩子与受 `assert_writable_project_dir` 护栏保护的四件套离线导出（SVG / Draw.io / 离线 HTML / 12 表 + 3 视图 SQLite）。
- **`mbse_core/studio/server.py`** 与 **`__init__.py`**（新增）：实现 `GenericStudioSession` 与 `GenericStudioServer`（默认 `127.0.0.1`、`port=0` 测试模式、请求体上限 HTTP 413 与 JSON 严格校验 HTTP 400、原子 `O_CREAT|O_EXCL` `.studio.lock` 单写者锁、SHA-256 HTTP 409 乐观锁与外部磁盘漂移检测、精确字节/SHA 恢复的 Undo/Redo 栈、`layout.json` 持久化与重置、`week14/week15` 自动强制只读并将缓存/布局/导出重定向至 `week16/results/studio-cache/` 做到原目录零字节写入）；完整提供 `/api/state`、`/api/events` (SSE)、`/api/patch`、`/api/simulate`、`/api/eids/check`、`/api/export`、`/api/layout`、`/api/layout/reset`、`/api/undo`、`/api/redo` 及 `run_generic_studio_cli`。

### 2. 能力驱动型离线前端（`studio_assets/v15/`）与 `v15 studio` 分流
- **`studio_assets/v15/{index.html, style.css, app.js}`**（新增，100% 离线零 CDN，零改动 V14 冻结前端 `studio.html`/`studio.js`）：完全按 `/api/state.capabilities` 动态渲染视图 Tabs（1..N 编号）与工具栏按钮；提供无 CSS 选择器注入的模型树安全搜索、SVG 滚轮缩放/平移/节点拖拽写回 `layout.json`、树/图/表/源码四向高亮定位、受控标量编辑器与 `@Locked` 二次确认弹窗、Judge/eIDS/ELK 体检面板及离线导出弹窗；通过 `EventSource("/api/events")` 实时同步状态。
- **`v15.py`**：新增 `_resolve_studio_target` 与 `_cmd_studio`，接通 `v15 studio` 按领域包 `capabilities.studio_backend` 分流（`stair_climber` 维持 `v14_legacy` 路由，其他领域包及独立通用 SysML 目录路由至 `mbse_core.studio.server`）；打开 `week14/week15` 历史只读项目时自动强制只读模式（`v14_legacy` 自动追加 `--readonly`、`mbse_core` 自动强制只读并缓存至 `results/studio-cache/`），不再直接报错拒开。

### 3. R2b 端到端离线回归测试与边界核验（0 API）
- 新增 **`tests/test_r2b_studio.py`**（8 组端到端测试）：实启 `GenericStudioServer(port=0)` 挂载临时无人机项目，验证多视图与 capabilities、静态资源零 CDN、SSE `connected` + `state_changed` 推送、正常改数 + R1 provenance 降级 + `@Locked` 拦截与解锁 + 409 乐观锁/外部漂移冲突 + 400 注入/库默认拦截 + 501 无仿真钩子、Undo/Redo 与 `layout.json` 持久化/重置、`.studio.lock` 单写者锁 + 413 请求体上限 + 400 畸形 JSON、eIDS 体检 + 仿真钩子刷新 Judge Overlay + SVG/Draw.io/HTML/12 表 SQLite 导出（FK 校验通过）、`week15` 目录自动只读零字节写入，以及 `v15 studio` CLI 分流。
- 全量实测：
  - `python -X utf8 -B -m unittest tests.test_r2b_studio -v`：**`8 / 8 PASS`**；
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`146 / 146 PASS`（0 跳过，290.025 s）**；
  - `node --check studio_assets/v15/app.js`：**OK**；`python -X utf8 -B v15.py studio --help` & `v15.py doctor --json`：**PASS**；
  - 只读红线核验：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/`、`studio_assets/studio.html`、`studio_assets/studio.js` 零改动；隐私/密钥扫描 0 命中；已完成本地 `git commit`。


---

## 2026-12-23 · 修复阶段 R2-fix：终审 7 项 P0 + 6 项 P1 全面清零（152/152 离线单测 PASS，0 API）

### 1. Studio 前端与服务端安全/并发/一致性收口（P0-1..P0-4, P1-2, P1-3）
- **`studio_assets/v15/app.js` & `style.css`**：
  - `[P0-1]` 移除拖拽释放时对 SVG `boundsInfo.offset` 的重复扣减，直接读取 `<rect>` 未偏移坐标作为 `baseX`/`baseY`，消除节点拖拽瞬移漂移；
  - `[P0-2]` 拆分 `renderParamRows()`，Grid 过滤输入仅局部更新 `<tbody>` 与计数标题，消除 `.grid-panel` / `#grid-filter-input` 重复追加与焦点丢失；
  - `[P1-5]` 将 `.v14-selected` 高亮限定到 `.v14-box-outline` / `.v14-port-box` / `.v14-edge-line`，避免徽章与透明命中线误高亮。
- **`mbse_core/studio/server.py` & `adapter.py` & `packs/protocol.py`**：
  - `[P0-3]` `_HistoryEntry` 增加 `after_sha256` 字段；`get_state_dict(reload_if_changed=True)` 检测到外部改写重载时立即清空 Undo/Redo 栈；`undo()`/`redo()` 校验磁盘 SHA 与栈顶 `after_sha256` 一致，失配返回 HTTP 409 拒绝覆写外部内容；
  - `[P0-4]` `/api/export` 通过 `assert_writable_project_dir(target_out, allowed_root=...)` 强约束导出目录在 `project_dir`（可写）或 `_cache_root`（只读）子目录内；`do_POST` 增加非空 `Origin` 本地回环校验（拒绝返回 403）与带 body POST 必须 `Content-Type: application/json` 校验（拒绝返回 415，阻断 `no-cors` 跨站请求）；
  - `[P1-2]` `packs/protocol.py` 新增可选 `@runtime_checkable` `EidsPolicyAwarePack` 协议；`GenericSysmlStudioAdapter` 统一读取 `get_eids_policy()`/`eids_policy`，修正 `can_simulate = bool(self._simulate_hook is not None and self._capabilities.can_simulate)`，并对转发至 `pack.run_simulation` 的 HTTP payload 实施 `ALLOWED_SIMULATION_PAYLOAD_KEYS` 白名单过滤；`GenericStudioSession.run_simulation()` 改用独立 `_sim_lock`（防并发双仿真返回 409）并在全局 `_lock` 外运行仿真，确保仿真期间 `/api/health`、`/api/state` 与 SSE 不阻塞；
  - `[P1-3]` `_handle_sse` 增加 `: keepalive\n\n` 心跳 + 套接字 EOF 探测并在退出前设置 `self.close_connection = True`，消除断连线程与订阅者泄漏；Windows 64 位 `_is_pid_alive` 改用 `ctypes.WinDLL("kernel32", use_last_error=True)`、`ctypes.get_last_error()` 与 `OpenProcess.restype = ctypes.c_void_p`。

### 2. Judge、CLI 护栏、eIDS、预算、渲染与模型树收口（P0-5..P0-7, P1-1, P1-4..P1-6）
- **`mbse_core/eids/judge_eval.py` & `mbse_core/render/diagram_cli.py` & `packs/stair_climber/pack.py`**：
  - `[P0-5]` `diagram_cli.py` 与 `StairClimberPack.dispatch_cli("diagram", ...)` 均遍历全部 `--out <val>` / `--out=<val>`（含 `-o` / `--ou`）出现位置逐一执行 `assert_writable_project_dir`，堵住历史子命令 `week14/week15` 只读绕过；
  - `[P0-6]` `*` 通配符需求改为逐项求值 + 木桶最差汇总（全面支持 `>=`、`<=`、链式不等式与 `== true/false`）；非有限浮点（`NaN`/`Inf`/`-Inf`）一律直判 `FAIL` 并输出非有限诊断；修复 list 通配符 `breakdown` 键生成逻辑避免多元素键碰撞；
  - `[P0-7]` 抽取公共 `load_judge_input(path_or_data)` 统一兼容顶层指标 dict、`metrics_by_key`、`metrics`、顶层 `scenarios` 及 `details.scenarios`（且修复 `metrics == {}` 误回退外层 dict），由 `diagram_cli.py` 与 `studio/adapter.py` 复用；`diagram_cli` 对非爬楼车项目自动读取 `EidsPolicyAwarePack` 策略并自动发现项目目录内 `judge.json` 与 `layout.json`。
- **`packs/stair_climber/eids_adapter.py`、`mbse_core/runtime/budget.py`、`mbse_core/eids/{checker,exporter}.py`、`mbse_core/render/svg_render.py`、`mbse_core/sysml/generic_views.py`**：
  - `[P1-1]` `eids_adapter.py` 改用 `sysml_path.read_bytes()` 计算 `source_sha256`，统一 Windows CRLF 哈希口径；
  - `[P1-4]` `budget.py` 强校验 `claim_slot(record_subdir=...)` 必须位于已登记 `resolved_dirs` 或其子目录内（并同步支持嵌套子目录扫描），将默认费率校准至 `0.30 / 1.20` USD/1M tokens（与 `v14_core/model_settings.py` 对齐）；
  - `[P1-5]` `checker.py` 按端口实际 `direction` 识别源/目标补全反向对称接口多源并接 WARN；`svg_render.py` 将底部中文图例宽度纳入 `compute_svg_canvas_metrics` 与 `verify_svg_bounds()` 核验消除窄画布右溢；`exporter.py` 临时文件名追加 `uuid4().hex[:8]` 防多线程冲突；
  - `[P1-6]` `generic_views.py` 按实际参数包分组生成 `BrowserNode`（含 `pkg:Mission` 及属性子节点）并挂入根 `browser.children`。

### 3. 防回归单测与全量验收（0 API）
- 更新 **`tests/pack_compliance.py`**（新增正向 `expected_source_sha256` 校验及 `week14/week15` 下 `build_eids(write_json=True)` / `judge(recompute=True)` / `diagnose(save=True)` 写拒测）、**`tests/test_r2a_platform.py`**（新增 `test_02_budget_record_subdir_guard_and_calibrated_default_rates` 与 `TestR2FixRegressions` 4 组专项测试）与 **`tests/test_r2b_studio.py`**（新增 `test_09_r2fix_frontend_js_css_undo_reload_csrf_export_and_nonblocking_sim`）。
- 全量实测：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`152 / 152 PASS`（0 跳过，292.034 s）**；
  - `node --check studio_assets/v15/app.js`：**OK**；
  - 只读红线：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/`、`studio_assets/studio.html`、`studio_assets/studio.js` 零改动；隐私/密钥扫描 0 命中；已完成本地 `git commit`。

## 2026-12-24 · 阶段 M2（Step 1–5）：2 号多旋翼无人机领域包落地、真实 OMC 验收与 0 代码改动扩档（163 离线 + 5 真 OMC 全绿，0 API）

### 1. 通用底座极薄插槽（`mbse_core/` 与 `studio_assets/v15/`，无人机专属 0 行）
- **`packs/protocol.py`**（`+27/-0`）：保持 `DomainPack` 原签名不变，新增可选 `@runtime_checkable` 子协议 `StudioExtensionPack`（`list_studio_actions` / `run_studio_action` / `list_studio_artifacts` / `read_studio_artifact`）。
- **`mbse_core/` 三项口径精确量化（`git diff --numstat` 合计 `+310 / -3` 行）**：
  1. **无人机专属逻辑**：**`0` 行**（正则零泄漏扫描 + 非无人机替身包 `_ThermalChamberDummyPack` 验证）；
  2. **通用能力增量**：**`+235 / -1` 行**（`mbse_core/studio/adapter.py` `+111/-1` 增 `StudioExtensionPack` 检测与 `judge_stale` 过期态；`mbse_core/studio/server.py` `+124/-0` 增 `POST /api/action`、`GET /api/artifact/<id>` 强 CSP 响应头、`CONFIRMATION_REQUIRED` 人工确认事件与 `_sim_lock` 409 冲突保护）；
  3. **暴露的底座缺陷修复**：**`+75 / -2` 行**（`mbse_core/runtime/omc_runner.py` `+71/-1` 自动注入 Windows OMC 运行时 DLL `PATH` 与跨目录 `-inputPath`/`-outputPath`；`mbse_core/studio/server.py` `+4/-1` 显式拒收 `POST /api/simulate` 中的 `overrides` 参数）。
- **`studio_assets/v15/{index.html,app.js,style.css}`**（`+387/-2`）：纯数据驱动通用受控操作卡片、Judge 过期态提示条、`<img src="/api/artifact/<id>?sha=...">` 离线产物图预览与人工确认弹窗；`packs/bootstrap.py`（`+2/-0`）注册 `MultirotorUavPack()`，`v15.py` **0 行改动**。

### 2. 多旋翼无人机领域包 `packs/multirotor_uav/` 与 0 代码改动扩档（Step 1–4）
- **冻结基线与数据菜单（`kits.json` + `catalog.py`）**：Step 1 跑 OMC 前冻结 `frozen_m2_l0_bundle`（SHA-256 `94bd4e68ed36a61f9eaff6032d8bbc759e2cf412c32b826ccdf15178b097aed9`，全程零漂移）。Step 4 仅追加数据至 `kits.json`（`catalog_stage = M2_Step4_expanded_3kits_5lipo`），验证 **Python 业务代码 0 行改动**即在全链路自动生效：
  - **3 档动力套件**（全满足 NNLS `LOOCV ≤ 5%`）：`kit_4s_10in_light`（内点 LOOCV `3.137%`）、`kit_6s_15in_medium`（内点 `2.596%`）、新增 `kit_6s_18in_heavy`（T-Motor/Ligpower `U7 V2.0 KV280` 24V 7 点表 + `P18*6.1 CF` 单桨 31.5 g + `FLAME 70A LV` 官方表 60A/80A/55 g，`l1_coverage = motor_prop_esc_L1_pdb_airframe_L0`，内点 LOOCV **`2.587%`** / 全点 `3.722%`）；
  - **5 款独立 LiPo 电池**（均严格 `chemistry = "LiPo"`，2026-12-24 逐页核实 `genstattu.com`）：`tattu_4s_3700mah_45c`（4S 3.7Ah 361 g）、`gens_ace_4s_5000mah_45c`（4S 5Ah 480 g）、`tattu_plus_6s_10000mah_25c`（6S 10Ah 1517 g）、`tattu_6s_16000mah_30c`（6S 16Ah 1988 g，60A/90A，IR ≤6 mΩ）、`tattu_6s_22000mah_30c`（6S 22Ah 2460 g，100A/130A，IR ≤6 mΩ）。
- **全链路核心模块**：12 格安全任务表 `spec_io.py`（红线硬下限不可突破、防公式注入）、统一接口规则 `interface_rules.py` 与分层快筛 `preflight.py`（三类阻塞码）、自包含 SysML 生成与正本读回 `sysml_builder.py` / `derivation.py`（R1–R6 含 R6 任务完成防电压崩溃误判）、单机 eIDS 与 5-Sheet Excel 导出 `eids_rules.py`、确认门控真件覆写 `ids_override.py` 与不可变快照派生 `versions.py`（仅读唯一正本 `model.sysml`）、纯 Python RK4 求解器 `reference_solver.py` + 模板级缓存 OMC 批跑 `modelica_gen.py` / `simulator.py`（`sqrt(max(delta, 0.0))` + `0.05 s` 步长 + 动态 `stopTime`）、100% 只读定量诊断器 `diagnoser.py` 与离线 1–9 交互壳 `chat_shell.py`。

### 3. M2 终验实测结果（Step 5，全程 0 API 费用）
- **默认离线全量测试** `python -X utf8 -B -m unittest discover -s tests -p "test_*.py"`：**`163 / 163 PASS`（5 项 OMC 跳过，共 168 项，381.964 s，`exit 0`）**，覆盖 `tests/pack_compliance.py`（ELK 5/5 硬检）、非无人机替身包通用性测试、Step 4 扩档端到端单测及 152 项原有回归零退化；
- **真实 OpenModelica 门控测试** `$env:V15_RUN_OMC="1"; python -X utf8 -B -m unittest tests.test_m2_multirotor_uav_omc -v`：**`5 / 5 PASS`（99.411 s，`exit 0`）**，留档 `results/m2_omc_verification_report.json`（冷编译 `4.331 s`、热缓存命中 `warm_cache_hit=true` 且 `exe_mtime_unchanged=true`、6 组工况 R1–R6 与 RK4 100% 一致、20 组非崩溃场景 × 10 指标全局最大偏差 **`0.165906%` < 0.5%**、超 1800 s 动态 `stopTime` 与 R6 崩溃拦截均实测通过）；
- **前端与红线门禁**：`node --check studio_assets/v15/app.js` **PASS**；`week16/v14_sysml/`、`week16/v15.py`、`studio_assets/studio.{html,js}`、`week15/`、`week14/` 100% 零改动；隐私/密钥/个人路径/敏感文件（`.env*`/`*.sqlite*`/`ids/`/`results/`/`projects/`）扫描 **0 命中**；等待用户确认后执行本地 `git commit`。


---

## 2026-12-24 · Phase M2.1-fix：M2 审计漏洞闭环加固 + M3 原子决策前置接口 + 第 3 档真 OMC 实测（0 API 费用）

- **范围与红线**：严格仅修改 `packs/multirotor_uav/`（14 个 `.py` 文件）与 `tests/test_m2_multirotor_uav*.py`（2 个文件），并刷新 `results/m2_omc_verification_report.json`；`kits.json`（冻结 L0 SHA-256 `94bd4e68ed36a61f9eaff6032d8bbc759e2cf412c32b826ccdf15178b097aed9`）、`mbse_core/`、`studio_assets/v15/`、`studio_assets/studio.{html,js}`、`week16/v14_sysml/`、`week16/v15.py`、`week15/`、`week14/` **100% 零改动**。
- **P0-1 堵死伪 PASS（R7 / R8）**：
  - `reference_solver.py` 与 `simulator.py` 计算瞬时推力裕度 `dynamic_thrust_ratio = min(twr_min_dynamic, min_t(t_avail / t_motor))`（若锁存 `thrust_saturated` 强制 `< 1.0`）；`sysml_builder.py` 新增 **R7 (`DynamicThrustMarginReq`: `dynThrustRatio >= 1.0`)** 与 **R8 (`MaxPackCurrentReq`: `iPackMax <= i_bat_max`)** 纳入主裁并接入 `EIDS-03-REQSYNC`；
  - `diagnoser.py` 补齐 `THRUST_SATURATED` / `PACK_OVERCURRENT` 根因分类与定量缺口；`catalog.py` 扫描器同步强制 R7/R8 约束；核验全部既有演示与三档工况真实通过、零放宽阈值。
- **P0-2 物理值域守卫与联动一致性**：
  - `interface_rules.py` 新增共享 `validate_physical_bounds`（`EIDS-03-BOUNDS`：`rPackOhm > 0` 防除零、`capacityAh`/`contCRate`/各单机 `massKg`/`dryMassKg`/`cdAreaM2`/`wheelbaseM`/`diameterM` `> 0`、`payloadMassKg >= 0`、`cruiseAltM > 0`、`range/hover` 至少一项 `> 0`、`0.5 <= cruiseSpeedMps <= 25.0`、红线硬底线及 `escGroup`/`pdb` 持续 ≤ 峰值校验），供 `preflight` / `eids` / `confirm` / `modelica_gen` / CLI `patch` 共用；
  - `interface_rules.py` 增加 `EIDS-03-CONSIST` 阻断仅改 `wheelbaseM` 导致 `L0/airframe_l0_family` 机架质量/阻力面积脱节；`sysml_builder.py` 与 `ids_override.py` 在真件覆写 `wheelbaseM` 时自动联动重算 L0 机架，并拦截越界 `escGroup.contCurrentMaxA`（`> burstCurrentMaxA` 或 `< iMaxRefA`）。
- **P0-3 扫描器与诊断口径对齐**：修复 `catalog.py` `"i_max_ref_n"` 拼写残留；`scan_discrete_feasible_space` 改为粗筛（`dt=0.5 s`）+ 与正式仿真一致的 **`dt=0.05 s` RK4 双界复算确认**并统一峰值持续电流判据（R8）；`diagnoser.py` 与 `preflight.py` 从唯一正本透传未换单机覆写（如 `fc.avionicsPowerW`）。
- **P1 工程一致性清零**：
  - `versions.py` 派生新版本快照时禁止拷贝旧版遗留的 `judge.json` / `trajectory.json` / `flight_profile.svg` / `confirm_receipt.json`，仅在当前版本仿真且 SHA-256 严格匹配后写入；
  - `eids_rules.py` 加载 `judge.json` 与 `cda_plus20_sensitive` 前强制校验 `judge.model_sha256 == source_sha`，杜绝过期结果污染 `EIDS-03-SENS`；
  - `simulator.py` 为 `.compile.lock` 补齐 Windows（`ctypes kernel32 OpenProcess/GetExitCodeProcess`）/ POSIX 持锁 PID 存活探测与僵尸锁原子回收；
  - `chat_shell.py` 选项 9 补齐 `export-eids-db` SQLite 导出且 `handle_choice` 捕获异常不崩壳；`pack.py` `build-sysml` 检测相对 `spec_record` 的手工/派生修改拦截静默覆盖（支持 `--force` / `force=True`）。
- **M3 原子复合决策执行器**：`versions.py` 与 `pack.py` 落地 `apply_design_decision`（对齐 `M3_DESIGN_DECISION_SCHEMA`，支持一步原子调整 `kit_id`/`battery_id`/`rotor_config`/`cruise_speed_mps`/`wheelbase_m` 仅派生 1 个新版本，支持 `adjust_cruise_speed` 与 `stop_infeasible`，严格拒收红线与非法字段，同步接入 Studio Action 与 `v15 apply-decision`）。
- **全量实测验收（0 API 费用）**：
  - **默认离线全量测试** `python -X utf8 -B -m unittest discover -s tests -p "test_*.py"`：**`168 / 168 PASS`（7 项 OMC 跳过，共 175 项，515.015 s，`exit 0`）**，新增 `test_11`–`test_15` 全覆盖 P0/P1/M3 防回归，R1–R8 8 需求 ELK 5/5 几何硬检全绿；
  - **真实 OpenModelica 门控测试** `$env:V15_RUN_OMC="1"; python -X utf8 -B -m unittest tests.test_m2_multirotor_uav_omc -v`：**`7 / 7 PASS`（165.298 s，`exit 0`）**，刷新 `results/m2_omc_verification_report.json`（11 组工况含第 3 档 `kit_6s_18in_heavy` + 22Ah/16Ah/3.7Ah 新电池 + R7/R8 实测、40 组非崩溃场景 × 11 指标全局最大偏差 **`0.165906%` < 0.5%**、R1–R8 100% 一致、模板热缓存命中 `exe_mtime_unchanged=true`）；
  - **前端/红线/隐私扫描**：`node --check studio_assets/v15/app.js` **PASS**；受保护只读目录/文件 `0` 改动；隐私/密钥/个人路径/敏感文件 `0` 命中；暂停等待用户确认后执行本地 `git commit`。


---

## 2026-12-24 · Phase M2.2-fix：二审残余漏洞清零与并发/谱系加固（0 API 费用）

- **范围与红线**：仅修改 `packs/multirotor_uav/`（8 个 `.py` 文件）、`tests/test_m2_multirotor_uav.py`、`mbse_core/studio/server.py`（`+53 / -0` 行纯领域无关 `_sim_lock` 保护 `patch`/`undo`/`redo`，0 无人机逻辑）、`WORKLOG.md` 与 `V15-CURRENT-STATE.md`，并刷新 `results/m2_omc_verification_report.json`（已被 `.gitignore` 屏蔽）；`kits.json`（冻结 L0 SHA-256 `94bd4e68ed36a61f9eaff6032d8bbc759e2cf412c32b826ccdf15178b097aed9`）、`templates/MultirotorMissionProbe.mo`（SHA-256 `062ba0b0f7206b82ea964b689911d3673dc4f80e076edca366fe42390f1983e3`）、`week16/v14_sysml/`、`week16/v15.py`、`studio_assets/v15/`、`studio_assets/studio.{html,js}`、`week15/`、`week14/` **100% 零改动**。
- **P0-A 彻底堵死过期 `judge.json` 污染**：
  - `diagnoser.py`、`pack.py:judge(recompute=False)` 与 `pack.py:render_views()` 统一校验 `judge.json.model_sha256 == sha256(model.sysml)`；过期或缺失/损坏时 `diagnose()` 返回 `root_cause_code="STALE_JUDGE"`（绝不混用旧指标与新红线误报 `PASS_COMPLETE`），`judge()` 返回 `status="NOT_RUN"` + `credibility_status="STALE"` + 空指标，`render_views()` 忽略过期 `judge.json` 并标记 `judge_stale=True`，不再将旧版 PASS 徽章画到新版图上。
- **P0-B 统一写入口原子门禁**：
  - `interface_rules.py` 抽取共享 `ATOMIC_WRITE_GATE_RULES`（`EIDS-03-BOUNDS / VOLT / CURR / TIP / CONSIST`）与 `validate_ir_write_gate()`；
  - 接入 `versions.py`（`apply_design_decision` 补齐 `EIDS-03-CURR`；`switch_kit` 与 `switch_rotor_config` 补齐正有限 `wheelbase_m` 校验与全量接口守卫，且延后基线归档至校验通过后）、`ids_override.py`（`preview_ids_override` 与 `apply_ids_override` 补齐 `EIDS-03-TIP`）以及 `pack.py`（`build_sysml` 与 CLI `patch`），杜绝任意写入口落盘非法 `model.sysml` 或派生损坏 `versions/vN/`。
- **P0-C 堵死极小 `rPackOhm` 浮点相消伪 PASS**：
  - `interface_rules.py` 与 `modelica_gen.py` 新增 `battery.rPackOhm >= 1e-3 Ohm`（`MIN_R_PACK_OHM`）物理下限；
  - `reference_solver.py` 将闭式电流公式有理化为 `2.0 * p_load / (v_oc + math.sqrt(delta))`，彻底消除大数相减精度损失；`MultirotorMissionProbe.mo` 保持零改动以复用现有模板 SHA 与 OMC 编译缓存。
- **P1 一致性与并发清零**：
  - `simulator.py` + `modelica_gen.py`：Step 1 一次性缓存解析后的 `sysml_bytes`/`sysml_text`/`ir` 消除仿真后二次读盘 TOCTOU；OMC 运行目录升级为 `uav_run_<hash>_<pid>_<nonce>` 防并发互删 CSV；`.compile.lock` 补齐串行 `.reclaim` 互斥守卫 + 二次复读核验 + 持锁 token 校验释放，同时 `_check_ready()` 每次轮询动态探测 POSIX 无 `.exe` 可执行文件并原子写 `cache_meta.json`；
  - `versions.py` + `pack.py`：修复 Studio 表单提交未变更的合法 `cruiseSpeedMps`（`[0.5, 25.0]`）被 `[2.0, 18.0]` 误拒问题；新增 `ensure_current_version_matches_sysml`，在 `build-sysml` 覆盖已有版本、`patch`（CLI/Studio）改数后确认与仿真时正确派生新版本并归档产物，消除 `judge.json` 顶旧 `version_id` 与静默丢归档；
  - `interface_rules.py` / `ids_override.py` / `diagnoser.py`：`EIDS-03-REQSYNC` 通过 AST 校验比较运算符方向、防恒真/指标键篡改并强制校验 R1–R8 必需需求完整存在；`ids_override.py` 禁改与 NNLS 曲线绑定的 `propGroup.diameterM` / `pitchM` / `motorGroup.kv`；`diagnoser.py` 遇语法或物理边界非法正本前置返回结构化错误（`INVALID_MODEL` / `INVALID_MODEL_BOUNDS`）不崩异常；
  - `mbse_core/studio/server.py`：新增 `_run_while_not_simulating`（`+53 / -0` 行，0 无人机逻辑）为 `apply_patch`、`undo`、`redo` 统一加 `_sim_lock` 互斥保护（仿真运行期返回 HTTP 409）。
- **P2 轻量收口**：
  - `versions.py:apply_design_decision` 严格校验非空字符串 `rationale` 与 `action`/字段一致性（`stop_infeasible` 禁带变更字段、`adjust_cruise_speed`/`switch_rotor_config`/`switch_kit` 禁混带越界字段）；`pack.py` CLI（`apply-decision`/`patch`/`switch-kit`/`switch-rotor`/`import-ids`）捕获坏 JSON/文件缺失/参数错误返回清晰 `stderr + rc=1`；
  - `diagnoser.py` 新增轻量同硬件降巡航速度扫描提示（`cruise_speed_hint`，衔接 M3 `adjust_cruise_speed`）；`simulator.py` 离线 `flight_profile.svg` 补齐顶部 R7/R8 判定摘要条与面板 4 整包电流 `I_pack(t)` 曲线及 R8 红线展示。
- **全量实测验收（0 API 费用）**：
  - **默认离线全量测试** `python -X utf8 -B -m unittest discover -s tests -p "test_*.py" -v`：**`173 / 173 PASS`（7 项 OMC 跳过，共 180 项，579.18 s，`exit 0`）**，新增 `test_16`–`test_20` 全覆盖 P0/P1/P2 与 Studio `_sim_lock` 防回归；
  - **真实 OpenModelica 门控测试** `$env:V15_RUN_OMC="1"; python -X utf8 -B -m unittest tests.test_m2_multirotor_uav_omc -v`：**`7 / 7 PASS`（164.20 s，`exit 0`）**，刷新 `results/m2_omc_verification_report.json`（11 组工况 / 40 非崩溃场景 × 11 指标全局最大偏差 **`0.165906%` < 0.5%**、R1–R8 100% 一致、热缓存 `warm_cache_hit=true` & `exe_mtime_unchanged=true`）；
  - **前端/红线/隐私扫描**：`node --check studio_assets/v15/app.js` **PASS**；受保护只读目录/文件 `0` 改动；`mbse_core/` 无人机专属逻辑 `0` 行；隐私/密钥/个人路径/敏感文件 `0` 命中；暂停等待用户确认后执行本地 `git commit`。

---

## 2026-12-24 · Phase M3c + M3d：受控联网评测完成、脱敏归档、结项文档与终审收口（M3c `US$0.7192164` / M3d `US$0.00`）

- **M3c 评测定格（零改动 commit `104f484` 冻结代码）**：
  - 官方定价一手核对 `https://api-docs.deepseek.com/quick_start/pricing/`（HTTP 200：`deepseek-flash` Peak Miss `\$0.30/1M`、Hit `\$0.006/1M`、Output `\$1.20/1M`），授权单总账本 `results/m3_eval/budget_policy.json`（上限 `US\$10.00` / `60` 次请求，`max_output_tokens=393216`）。
  - 完成独立 `T00_smoke`（`1` 次，`US\$0.0289611`）与 8 题 × 4 组 `--mode live --backend omc` 正式评测 + `--mode replay --backend omc` 离线 100% 缓存命中逐字段复核，落盘 `week16/M3评测报告.md`：
    - **完整 V15 Agent**：**`8 / 8 PASS`**（可行 6/6、不可行 2/2 均 0 轮早停、自主修复翻绿 4 题 `T03/T04/T05/T06`、自然语言硬约束 `T02` `1/1`、误判 PASS `0 / 8`、`UNCERTAIN_MARGIN = 0`、`8` 次调用、`US\$0.1878972`，相对网格最优均值 `+0.4062 kg`，其中 `T02/T03/T04/T06` 四题 `0.00%` 最优，`T01` 质量差 `+1.9661 kg` 已在结项总结中如实剖析根因）；
    - **纯 LLM 无校验对照组（×3）**：重复 `9 / 24`、多数 `3 / 8`（Pass@3 `4/8`、All@3 `2/8`），误判重复 `15 / 24`（`T03/T04` 动态陷阱 `0/3`、`T06` 2 次 `ILLEGAL_INTERFACE` `0/3`、`T08` `3/3 HALLUCINATED_FEASIBLE`），新增 `20` 次调用、`US\$0.5023581`；
    - **0 费用规则基线（盲 NL）**：`7 / 8 PASS`（`T02` 触发 `NL_CONSTRAINT_FAIL`）；**0 费用网格最优**：`8 / 8 PASS`。
  - 累计 API 用量：`29 / 60` 次请求、`US\$0.7192164 / US\$10.00`（`7.19%`），总 `input=111,732`（`hit=59,008` / `miss=52,724`）、`output=571,414`（`reasoning=563,480`），`0` 截断、`0` 未明槽位。
- **M3d 脱敏归档与零写入回放（`US\$0.00`）**：
  - 更新 `week16/.gitignore` 新增 `!/outputs/v15_demo_archive/`（经 `git check-ignore -v` 实测放行归档正文且继续屏蔽 `*.sqlite*`/`*.csv`/`.env*`/`.studio.lock`）；
  - 从 `results/m3_eval/runs/` 精选 3 个实机代表项目归档至 `week16/outputs/v15_demo_archive/`：`T02_nl_constraint_x6`、`T03_free_selection_repair_v1_to_v2`、`T06_pure_repair_thrust_sat_v1_to_v2`（附 `ARCHIVE_MANIFEST.json`、`README.md` 与各项目 `llm_audit/*_sanitized.json` 脱敏请求/正文/usage，JSON 路径全部相对化、0 密钥、0 `*.sqlite*`、0 原始 CSV）；
  - 实测 `v15 studio --readonly` CLI 与全端点 HTTP 探测全部通过（4 视图、R1–R8 全绿、离线曲线安全响应头、`EIDS-03-CONFIRM WARN`、写接口 403），80 个归档文件字节与 `mtime_ns` 0 变化。
- **结项文档交付**：撰写 `week16/README.md`（含 4 大展示画面离线断网回放指引与统一 `v15` 命令手册）与 `week16/V15结项总结.md`（严格基于实测数据并如实披露物理边界、数据源边界与 `T01` 质量差）。
- **终审门禁全绿实测（`194 / 194 PASS`）**：
  - 全量离线单测：`python -X utf8 -B -m unittest discover -s tests -p "test_*.py" -v` → **`187 / 187 PASS`**（`Ran 194 tests in 1391.27 s, OK (skipped=7)`）；
  - 真实 OMC 门禁单测：`$env:V15_RUN_OMC="1"; python -X utf8 -B -m unittest tests.test_m2_multirotor_uav_omc -v` → **`7 / 7 PASS`**（`178.70 s`）；
  - 前端静态检查：`node --check` 对 `studio_assets/run_elk.js`、`studio_assets/studio.js`、`studio_assets/v15/app.js` 全 PASS；
  - 只读红线与冻结完整性：`v14_sysml/`、`studio.{html,js}`、`v15.py`、`week14/`、`week15/` 及冻结 M3 代码 0 改动；冻结清单 `bundle_sha256=146048ff...` 校验 `verified=True`；AST 隔离 0 泄露；
  - 底座三口径统计（`e784f87..104f484`）：① 无人机专属代码 `0` 行；② 通用增量 `mbse_core/` `+1465/-5`（含 `packs/protocol.py` 与 `studio_assets/v15/` 共 `+1879/-7`）；③ 底座缺陷修复 `+53/-0`（`studio/server.py` `_sim_lock`）；
  - 隐私安全扫描：全仓拟提交文件 `0` 违禁文件、`0` API 密钥、`0` 个人用户名绝对路径、`0` 归档盘符路径；停在最终 `git commit` 前等待用户确认。

---

## 2026-12-25 · 跨模型独立审查方案 A 零费用离线增补（`US$0.00`，0 源码改动）

- **范围**：严格零改动任何冻结源码/Prompt/评分器/模型文件，仅更新 `V15结项总结.md`、`outputs/v15_demo_archive/ARCHIVE_MANIFEST.json`、`V15-CURRENT-STATE.md` 与本日志（此前已于 commit `c9a1937` 完成 V15 M3c+M3d 结项提交并同步 `D:\mbse\AGENTS.md`）。
- **离线实测增补**：
  - **L0 内阻/容量敏感性分级**（冻结 RK4，上下界保守判读 R1–R8）：对 `T01–T06` 终版方案跑 `r_pack × 0.5/1.0/1.5`、`usable_capacity = 0.90/0.95/1.00` 及最坏联合（`1.5x + 0.90`）→ **`4/6 PASS_ROBUST`**（`T01`/`T03`/`T05`/`T06`），**`2/6 PASS_MARGINAL`**（`T02` 与 `T04` 在 `r×1.5` 下分别跌至 `3.351 V`/`3.386 V < 3.50 V` 触发 `R3`）；
  - **静态基准对照**（冻结 `evaluate_static_baseline` 恒定 `3.7 V/cell`、`R_pack=0` 同功耗模型）：`T03 v1`、`T05 v1`、`T06 v1` 静态基准均误判 `PASS`，动态 OMC 准确抓出 `R3`/`R2+R3`/`R7` 失败；
  - **归档溯源透明度**：升级 `ARCHIVE_MANIFEST.json`（v1.1），逐文件列明逐字节一致清单（`T02` 16、`T03` 22、`T06` 22，全部 `model.sysml` 100% 一致）与脱敏后处理清单（`T02` 5、`T03` 7、`T06` 6，附原件与归档件双 SHA-256）；
  - **表述口径精准化**：在 `V15结项总结.md` 明确“模型内流程完整性 0 误判”、Agent ×1 单次边界、确定性护栏 vs LLM 可归因贡献拆解、`T01` Prompt 峰值口径歧义归因、冻结范围（`bundle_sha256` + commit `104f484`）、`replay` 确定性流水线含义、`1 m/s` 离散网格边界及后续混合求解演进建议。

## 2026-12-29｜V15 交互体验封板与推送 GitHub 归档

- **结项后交互体验收尾内容**（0 改动既有仿真模板与只读基线）：
  - PowerShell 交互终端补齐领域筛选与向导新建流程；
  - 完善 A+B 全空白简表模板与必填字段拦截校验；
  - 支持 B 区留空时触发 Stage-1 LLM 提案建立正本，并自动出 Studio 等待人工确认；
  - 仿真 `FAIL` 后提供一键推荐 LLM 修复，并加入 `393216` 官方最大输出 Token 护栏；
  - 修复 V15 Studio 假只读横幅问题，补齐 V14 同款底部双向 SysML 源码抽屉。
- **收尾验收门禁**：
  - 23 个离线单测模块全绿：`192 / 192 PASS`（0 FAIL / 0 ERROR）；
  - `node --check` 检查 3 份前端 JS（`run_elk.js`、`studio.js`、`v15/app.js`）全为 `rc = 0`；
  - M3 冻结清单 5 份文件 SHA-256 `5/5 OK`；只读红线文件（`v15.py`、`v14_sysml/`、`studio.{html,js}`、`outputs/v15_demo_archive/`）`0` 改动；
  - 既有 7 项 OMC 自动化门禁本轮未重跑（底层仿真模板 `0` 改动），全链路已经实机 `my_uav_e2e` / `test-1` / `test-2` / `test-3` 端到端实测通过；
  - 隐私/密钥/个人路径自检无泄露，全周期累计 API 费用仍低于 `US$1.00 / US$10.00`。
- **归档动作**：按 16 文件严格白名单执行本地 `git commit`，同步更新上级 `AGENTS.md` 基线 commit hash，并将累计 15 个 V15 提交推送至 GitHub `origin/master`，V15（`week16`）正式封板归档。
