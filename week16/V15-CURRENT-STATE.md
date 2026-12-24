# V15 当前热状态（单屏覆写）

更新时间：2026-12-24（**窗口 4 · M3d 脱敏归档 + 结项文档 + 全量终审门禁已 100% 实测通过，`US\$0.00`**，停在最终 `git commit` 硬停点前等待用户确认）
总纲锚点：[V15-总体规划.md](V15-总体规划.md) ｜ [V15结项总结.md](V15结项总结.md) ｜ [README.md](README.md)

## 1. 当前目标与阶段
- **阶段**：**V15 全阶段（M0 → M1 → R1/R2 → M2 → M3a/b/c/d）开发、评测、归档与终审门禁全部完成**，代码严格锁定在 commit `104f484`（0 改动任何冻结源码/评测集/Prompt/评分器），待用户确认后执行最终 `git commit` 并同步更新 `D:\mbse\AGENTS.md` 基线一行：
  - [x] **M0 → M2.2-fix**：物理+SysML 双探针、无损迁移+路由、独立渲染/eIDS、V15 Studio、2 号无人机领域包与真 OMC 闭环（commit `acf558c`）。
  - [x] **M3a + M3b**：LLM 选型/自主修复引擎、8 题真 OMC 标定与全栈 SHA-256 冻结（commit `104f484`）。
  - [x] **M3c**：受控联网 8 题 × 4 组真 OMC + RK4 交叉核验评测 + `--mode replay` 离线复核 + [M3评测报告.md](M3评测报告.md)。
  - [x] **M3d（本窗已完成）**：① 精选 `T02`/`T03`/`T06` 实机项目脱敏归档至 [outputs/v15_demo_archive/](outputs/v15_demo_archive/README.md)（更新 `.gitignore` 放行规则）并实测 `v15 studio --readonly` 零写入回放；② 撰写 [README.md](README.md) 与 [V15结项总结.md](V15结项总结.md)；③ 全量离线单测 + `V15_RUN_OMC=1` 真 OMC 单测 + `node --check` + 只读红线 + 三口径底座统计 + 安全扫描全绿；④ 更新 `WORKLOG.md` 与本热状态，停在最终 `git commit` 前。

## 2. 已完成里程碑与单测基线
- [x] **终审全量回归（`194 / 194 PASS`，0 失败，本窗实跑）**：
  - 全量离线单测：`python -X utf8 -B -m unittest discover -s tests -p "test_*.py" -v` → **`187 / 187 PASS`**（`Ran 194 tests in 1391.27 s, OK (skipped=7)`）。
  - 真实 OpenModelica 门禁单测：`$env:V15_RUN_OMC="1"; python -X utf8 -B -m unittest tests.test_m2_multirotor_uav_omc -v` → **`7 / 7 PASS`**（`178.70 s`）。
  - 前端静态检查：`node --check` 对 `run_elk.js`、`studio.js`、`v15/app.js` 均 **PASS**。
- [x] **离线演示归档与零写入回放实测**：`outputs/v15_demo_archive/` 收录 `T02`、`T03 (v1->v2)`、`T06 (v1->v2)` 共 80 个脱敏文件（含 `ARCHIVE_MANIFEST.json`、`llm_audit/`）；实测 `v15 studio --readonly` CLI 与全端点 HTTP 探测均通过（4 视图、R1–R8 全绿、离线曲线安全响应头、`EIDS-03-CONFIRM WARN`、写接口 403），80 个文件字节与 `mtime_ns` 0 变化。
- [x] **只读红线、三口径底座统计与安全扫描**：`v14_sysml/`、`studio.{html,js}`、`v15.py`、`week14/`、`week15/`、冻结 M3 代码均 0 改动；冻结清单 `146048ff...` 校验 `verified=True`；底座三口径统计（`e784f87..104f484`）：① `mbse_core/` 无人机专属代码 `0` 行；② 通用增量 `mbse_core/` `+1465/-5`（含协议与前端 `+1879/-7`）；③ 底座缺陷修复 `+53/-0`；全仓拟提交范围 0 密钥、0 个人路径、0 `*.sqlite*`/`.csv`/`.env*`。

## 3. 阻塞与待确认
- **硬停靠点 ③（等待用户确认）**：请确认是否执行最终本地 `git commit`（范围严格限定 `week16/`，不执行 `git push`），并在提交后同步更新 `D:\mbse\AGENTS.md` 中的“最新已结项只读基线”为 `V15 → week16`（附新 commit hash）。

## 4. 预算与已用额度
- **累计已用 API 额度**：`29 / 60` 次请求，**`US\$0.7192164 / US\$10.00`**（占上限 `7.19%`，`0` 截断、`0` 未明槽位，全部发生于 M3c）；M0–M2 与本窗 M3d 均为 **`US\$0.00`**。

## 5. 下一步唯一动作
- 获用户确认后：对 `week16/` M3c/M3d 最终交付物执行本地 `git commit`（不 `git push`），随后按仓库全局约定同步更新 `D:\mbse\AGENTS.md` 最新已结项基线一行并收尾 V15。
