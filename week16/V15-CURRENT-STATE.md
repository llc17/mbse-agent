# V15 当前热状态（单屏覆写）

更新时间：2026-12-23（修复阶段 R1：M2 启动前 10 项止血修复全部落地，OMC 26 工况重跑 + 全量 130/130 离线单测 PASS，已完成本地提交，待开启 M2）

## 1. 当前目标与阶段
- **阶段**：**修复阶段 R1（M2 启动前止血修复）** 已全部验收通过并完成本地提交；**M2 尚未启动**。
- **目标**：待用户指示后开启 Phase M2（2 号多旋翼无人机领域包 `packs/multirotor_uav/`、物理模型与全链路闭环）。

## 2. 已完成里程碑与单测基线
- [x] **M0 双探针基线**（commit `8b33779`）+ **M1a-0 纯复制基线**（commit `4fed257`）+ **M1a 路由回归**（commit `29e4f14`）+ **M1b 通用底座与轻量 eIDS**。
- [x] **R1 阶段 10 项止血修复（P0-1..P0-5 + 4 项 P1 + 全量复测）**：
  - **P0-1 M0 物理红线与 NNLS 拟合**：`MultirotorMissionProbe.mo` 改用 `initial equation` 锁存 t=0 红线与截止时间（OMC 零警告编译）；`run_m0a_physics_probe.py` 改为物理非负约束 NNLS（$c_0\ge 0,c_1\ge 0,c_2>0$）、补齐时序极值独立兜底核判、批前清理旧 CSV/EXE 与全工况 `rc==0` 校验、新增 mode=1（`case_b_upper_r100`）双求解器交叉核对；实测重跑 26 工况刷新 `m0_probe/out/m0a_report.json` 与 `week16/M0验收报告.md`（`frozen_l0_sha256` 原值 `fe0c6b6d...` 未动，`collapse_probe` 实测 `voltage_collapsed=True` / `undervoltage=True` / `voltage_extrapolation_warn=True`）。
  - **P0-2 无人机样板质量双计修正**：`sample_uav_full.sysml` 拆分纯空机架 `dryMassKg=0.390`（`0.782-0.392`，BOM 按 `equivalent_count` 精确等于 `1.395 kg`）并补齐 `battery.vCutoffCellV=3.50` 与关键 `@Origin`；`sample_uav_full_3x_stress.sysml` 将 `Mission.payloadMassKg` 归零消除与 `gimbal.massKg=1.200` 的 `+1.20 kg` 双计；M0-b 复测全部 `SLL`（`113/113`、`225/225`、`98/98`）。
  - **P0-3 通用提取器解除 2 层与单复合限制**：`generic_ir.py` / `generic_extractor.py` 保留全部 composite `PartDef` 到 `ir.part_defs`，落地确定性根系统判定（`@BackendHint` > `Requirements subject` > 顶层无父引用），支持 3+ 层嵌套 `package`/`part`（`UnitNode.parent_unit`/`children` 向后兼容），补齐 `_extract_body_metadata` 的 `nested_stop`、`ConnectionUsageContext` 端口类别回退与 `unitScale` 容错。
  - **P0-4 双轨 ANTLR 竞态与预热超时修复**：`parser.py` 修复 `wait_timeout` 超时落入二次预热（改抛 `TimeoutError`）并新增 `wait_for_warmup_if_running()`；`v15_chat.py` 转交前等待后台预热同步屏障（零改动 `v14_sysml/`）。
  - **P0-5 CLI 动态路由、退出码与误路由修复**：`project_store.py` 移除通用文件标记（`model.sysml` 须显式含 `V13Planar`/`V13MultiBody`/`Chassis` 才回退爬楼车）；`v15.py` 动态汇总领域包命令并清除不存在目录静默回落爬楼车；抽离 `mbse_core/eids/cli.py` 消除 `packs/stair_climber/pack.py` 反向 `import v15`；`v15 export-eids-db` 遇 eIDS ERROR 默认返回非零码（支持 `--allow-errors`）。
  - **P1 三项引擎加固**：`generic_patcher.py` 改为 `:.12g` 科学计数兼容格式（修复 `1e-7` 归零）、原地降级非 `user` `@Origin` 与解锁 `@Locked` 为 `user/patched`、强制 SLL 与 `validate_generic_ir` 门禁；`generic_validator.py` 堵住 2 段流 `SYSML-04` 绕过、强制未定义类型/自环/重号报错与孤立端口 WARN；`generic_ir.py` 优先 `@PortDomain` 并改用词边界正则修复 `CanBusPort`/`PowerBus25VPort`/未知接口分类。
- [x] **全量离线单测与边界核验（0 API）**：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`130 / 130 PASS`（0 跳过，249.13 s）** = V14 `101/101` + M0 `11/11` + M1a `10/10` + M1b `8/8`（预览测试已改落临时目录不污染 `results/`）。
  - 只读基线核验：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/`、`m0_probe/bench_data.json` 零改动。

## 3. 阻塞与待确认
- **无阻塞**：R1 已完整收口并提交，等待用户下达开启 **Phase M2** 的指令（按规范不擅自跨阶段启动 M2）。

## 4. 预算与已用额度
- **R1 阶段预算**：US\$0.00（全程 0 API 费用；仅 `omc.exe` 在 `results/omc-work/` 走单步沙箱外执行，其余全在标准沙箱）。
- **累计已用额度**：US\$0.00（M0 + M1a + M1b + R1 全程 0 费用）。

## 5. 下一步唯一动作
- 等待用户指令正式启动 **Phase M2**（2 号多旋翼无人机卡带与闭环验证）。
