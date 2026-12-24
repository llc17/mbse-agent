# V15 当前热状态（单屏覆写）

更新时间：2026-12-24（**窗口 2 · M3b 8 题真 OMC 标定 + 4 组评测引擎 + 全栈冻结 + 全量离线回归已完成全绿**，停在 **硬停点 ①：M3c 首次付费前审批**）
总纲锚点：规划或启动任一阶段前先只读 [V15-总体规划.md](V15-总体规划.md) 与 [V15-M3-实施方案.md](V15-M3-实施方案.md)。

## 1. 当前目标与阶段
- **阶段**：**Phase M3b 已完成全绿（工作区未提交，0 API 费用）**；停在 **【硬停点 ①：M3c 首次付费前审批】**，获批后开新窗口执行 **窗口 3 · M3c（受控联网评测与成绩单）**：
  - [x] **M2.2-fix 本地基线锁定**：commit `acf558c`（未推送）。
  - [x] **M3a（已完成）**：底座 `budget.py` 保守结算解锁阀 + `llm_client.py` + 无人机闭环与防剧透引擎（`US\$0.00`）。
  - [x] **M3b（已完成）**：`packs/multirotor_uav/eval/{__init__.py, frozen_benchmark_v1.json, scorer.py, runner.py, benchmark_freeze_manifest.json}` + `tests/test_m3_eval.py` + 8 题与 `T00_smoke` 真 OMC 标定 + 全栈 SHA-256 冻结 + 全量离线回归全绿（`US\$0.00`）。
  - [ ] **M3c（下一窗唯一目标）**：核对 DeepSeek 官方定价 → 写入 `results/m3_eval/budget_policy.json` → 独立 `T00_smoke` 烟雾测试（硬停点 ②）→ 8 题 × 4 组 `--mode live` 正式评测 → `--mode replay` 离线复核并产出 `week16/M3评测报告.md`（硬上限 `US\$10.00`）。
  - [ ] **M3d**：脱敏归档 `outputs/v15_demo_archive/` + `README.md` / `V15结项总结.md` + 终审收口（`US\$0.00`）。

## 2. 已完成里程碑与单测基线
- [x] **真 OMC 物理标定（`US\$0.00`，无外网）**：本地 `omc.exe` 对 `T00_smoke` + `T01`–`T08` 全量标定完成，`9 / 9 PASS`，`UNCERTAIN_MARGIN = 0`，OMC vs RK4 最大相对偏差 `0.2622%`（`< 0.5%`），完整证据留存 `results/m3_omc_calibration_report.json`。
- [x] **全栈冻结 SHA-256 锁定**：`packs/multirotor_uav/eval/benchmark_freeze_manifest.json` 锁定 `5` 份核心文件 + `6` 项运行时产物（Prompt、防剧透清洗器、模型参数、速度网格、NL 硬约束、`kits` L0），总摘要 `bundle_sha256 = 146048ff3fa74f6281732069c8697e297eea568516aa682a57d9cbd5458b11fd`（开跑后绝不改题改 Prompt）。
- [x] **全量离线回归全绿**：`python -X utf8 -B -m unittest discover -s tests -p "test_*.py"` → **`187 / 187 PASS`**（`Ran 194 tests in 1388.7s, OK (skipped=7)`，仅 `test_m2_multirotor_uav_omc.py` 7 项按 `V15_RUN_OMC=1` 设计跳过；含 `test_m3_eval.py` `5 / 5 PASS`、`test_m3_llm_loop.py` `9 / 9 PASS`）；`node --check` 全部通过；隐私/密钥扫描 `0` 命中。
- [x] **底座与红线量化**：`M3b` 对 `mbse_core/` 新增改动 **0 行**（维持 M3a 通用增量 `+175 / -2` + `llm_client.py` `980` 行，无人机专属逻辑 **0 行**）；`v15.py`、`v14_sysml/`、`week15/`、`week14/`、`studio_assets/studio.{html,js}` 全程 **0 改动**。

## 3. 阻塞与待确认（硬停点 ①）
- **硬停点 ①（M3c 首次付费前审批）**：M3b 未发起任何联网/付费 API 请求；启动 M3c 前需用户确认：① 授权在 `results/m3_eval/budget_policy.json` 启用评测总预算硬上限 `US\$10.00`（`max_requests = 60`，`max_output_tokens_per_req = 393216`）；② 核对官网最新 `deepseek-flash` 定价后先单跑独立 `T00_smoke` 并在 **硬停点 ②** 汇报实测单次耗时与费用再放行 8 题全量；③ 确认本地 `.env` 或环境变量已配置 `DEEPSEEK_API_KEY`。

## 4. 预算与已用额度
- **M3a / M3b / M3d 阶段预算**：`US\$0.00`。
- **M3c 拟申请评测总预算硬上限**：`US\$10.00`（`max_requests = 60`，`max_output_tokens_per_req = 393216`，尚未动用）。
- **累计已用额度**：`US\$0.00`（M0 → M3b 全程 0 API 费用）。

## 5. 下一步唯一动作
- 等待用户批准 **硬停点 ①** 后，开新窗口执行 **窗口 3：M3c（受控联网评测与成绩单）**：核对 DeepSeek 官网定价 → 授权单总账本 → 跑独立 `T00_smoke` 停在硬停点 ② 汇报费用估算 → 获批后跑 8 题 × 4 组 `--mode live` → 跑 `--mode replay` 离线复核并产出 `week16/M3评测报告.md`。
