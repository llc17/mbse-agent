# V15 当前热状态（单屏覆写）

更新时间：2026-12-24（Phase M2.1-fix 审计漏洞闭环加固与第 3 档真 OMC 实测全绿完成：168/168 离线 + 7/7 真实 OMC 全通过，红线/隐私扫描全绿，`WORKLOG.md` 已追加，暂停等待用户确认 `git commit`）
总纲锚点：规划或启动任一阶段前先只读 [V15-总体规划.md](V15-总体规划.md) 与 [V15-M2-实施方案.md](V15-M2-实施方案.md)。

## 1. 当前目标与阶段
- **当前阶段**：**Phase M2.1-fix（M2 审计漏洞闭环加固 + M3 原子决策接口 + 第 3 档真 OMC 实测）全部验收通过 → 待用户确认执行本地 `git commit`**（未进入 M3）。
- **下步目标**：获用户确认后执行 M2.1-fix 本地 `git commit`；是否开启 M3 由用户明确指令拍板。

## 2. 已完成里程碑与单测基线
- [x] **历史基线**：M0 (`8b33779`) → R2-fix (`e784f87`) → M2 (`c398bc6`，163 离线 + 5 真 OMC，冻结 L0 SHA-256 `94bd4e68ed36a61f9eaff6032d8bbc759e2cf412c32b826ccdf15178b097aed9` 零改动）。
- [x] **M2.1-fix P0-1 / P0-2 / P0-3 闭环**：
  - 新增 **R7（动态推力裕度 `>= 1.0`，同时拦截 `thrust_saturated` 与 `twr_min_dynamic < 1.0`）**与 **R8（整包母线峰值电流 `<= i_bat_max`）**纳入主裁及 `EIDS-03-REQSYNC`，同步补齐 `diagnoser.py`（`THRUST_SATURATED` / `PACK_OVERCURRENT`）与 `catalog.py` 扫描器；
  - `interface_rules.py` 与 `modelica_gen.py` 补齐共享物理正性与合法值域守卫（`EIDS-03-BOUNDS` 防除零/负值）、`wheelbaseM` 与 L0 机架质量脱节拦截（`EIDS-03-CONSIST`）及 `escGroup.contCurrentMaxA` 覆写越界校验；
  - 修复 `catalog.py` `"i_max_ref_n"` 拼写残留，扫描器升级为粗筛 + `dt=0.05 s` RK4 双界复算确认并透传未换单机覆写（如 `fc.avionicsPowerW`）。
- [x] **M2.1-fix P1 清零 + M3 原子决策执行器**：
  - `versions.py` 派生快照禁拷旧版过期仿真/确认产物；`eids_rules.py` 校验 `judge.model_sha256 == source_sha` 杜绝过期 `EIDS-03-SENS`；`simulator.py` `.compile.lock` 增 Windows/POSIX PID 存活探测与陈旧锁回收；`chat_shell.py` 选项 9 补齐 `export-eids-db` 且捕获异常不崩壳；`build-sysml` 防手工修改静默覆盖（支持 `--force`）；
  - `versions.py` / `pack.py` 落地原子复合决策执行器 `apply_design_decision`（一步调整套件/电池/构型/巡航速度仅派生 1 个新版本，对齐 `M3_DESIGN_DECISION_SCHEMA` 含 `adjust_cruise_speed` 与 `stop_infeasible`，严格排除红线）。
- [x] **M2.1-fix 终验实测结果**：
  - **默认离线全量测试**（`unittest discover -s tests -p "test_*.py"`）：**`168 / 168 PASS`（7 项 OMC 跳过，共 175 项，515.02 s，`exit 0`）**，R1–R8 ELK 5/5 硬检全绿；
  - **真实 OpenModelica 门控测试**（`V15_RUN_OMC=1`）：**`7 / 7 PASS`（165.30 s，`exit 0`）**，刷新 `results/m2_omc_verification_report.json`（11 组工况含第 3 档 `kit_6s_18in_heavy` + 22Ah/16Ah/3.7Ah 新电池 + R7/R8 实测，40 组非崩溃场景 × 11 指标全局最大偏差 **`0.165906%` < 0.5%**，R1–R8 100% 一致，热缓存 `exe_mtime_unchanged=true`）；
  - **前端/红线/隐私扫描**：`node --check studio_assets/v15/app.js` **PASS**；`kits.json` / `mbse_core/` / `studio_assets/` / `v14_sysml/` / `v15.py` / `week15/` / `week14/` **100% 零改动**；隐私/密钥/个人路径/敏感文件 **0 命中**。

## 3. 阻塞与待确认（硬停靠点）
- **无代码/验证阻塞**；待用户确认后执行 M2.1-fix 范围本地 `git commit`（共 18 个 `week16/` 已跟踪文件，不执行 `git push`，不进入 M3）。

## 4. 预算与已用额度
- **M2.1-fix 阶段预算**：US\$0.00 | **累计已用额度**：US\$0.00（全程 0 API 费用）。

## 5. 下一步唯一动作
- 等待用户明确确认后，执行 Phase M2.1-fix 本地 `git commit`（仅提交 `week16/` 范围 18 个已修改文件，不 `git push`、不开启 M3）。
