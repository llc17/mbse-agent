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
