# V15 当前热状态（单屏覆写）

更新时间：2026-12-23（修复阶段 R2-fix：清零终审 7 项 P0 + 6 项 P1，152/152 离线单测 PASS，已完成本地提交）

## 1. 当前目标与阶段
- **阶段**：**修复阶段 R2-fix（R2b 基线 `28ca5aa` 终审收口补丁）** 已完成全部 7 项 P0 + 6 项 P1 修复并通过全量离线回归（`152 / 152 PASS`），已完成本地提交；**Phase M2（2 号多旋翼无人机领域包）尚未启动**。
- **目标**：等待用户指令启动 **Phase M2（2 号多旋翼无人机领域包）**。

## 2. 已完成里程碑与单测基线
- [x] **M0 双探针基线**（`8b33779`）+ **M1a-0 纯复制基线**（`4fed257`）+ **M1a 路由回归**（`29e4f14`）+ **M1b 通用底座** + **R1 止血修复**（`6579848`）+ **R2a 核心平台底座**（`9c00c66`，138/138）+ **R2b 多领域 Studio 闭环**（`28ca5aa`，146/146）。
- [x] **R2-fix 终审收口（7 P0 + 6 P1 清零）**：
  - **Studio 前端与服务端安全/一致性（P0-1..P0-4, P1-2, P1-3）**：修复拖拽双减 SVG `offset` 瞬移与 Grid 过滤重复追加 `.grid-panel`；`_HistoryEntry` 增 `after_sha256` 校验且外部重载自动清空 Undo/Redo 栈；`/api/export` 强约束 `allowed_root`（`project_dir` / `_cache_root`），`do_POST` 增非回环 `Origin` 403 与非 JSON `Content-Type` 415 CSRF 防护；`run_simulation` 改用独立 `_sim_lock` 锁外执行防全站假死，`can_simulate` 收紧为钩子与能力双条件且仿真 payload 白名单过滤；SSE 增 `: keepalive` 心跳 + EOF 探活防断连泄漏；Windows 64 位 `_is_pid_alive` 改用 `WinDLL(..., use_last_error=True)` + `c_void_p`。
  - **Judge / CLI / eIDS / Budget / Render / Views（P0-5..P0-7, P1-1, P1-2, P1-4..P1-6）**：`v15 diagram` 与 `StairClimberPack.dispatch_cli("diagram")` 全量遍历拦截所有 `--out`/`--out=` 指向 `week14/week15`；`judge_eval` 改为 `*` 通配符逐项求值 + 木桶最差汇总、非有限浮点（`NaN`/`Inf`/`-Inf`）直判 `FAIL`、list 通配符键防碰撞，并抽出统一 `load_judge_input()` 修复 `v15 diagram render --judge` 退化 `NOT_RUN` 与 `metrics == {}` 误回退；新增可选 `@runtime_checkable` `EidsPolicyAwarePack` 且 `diagram_cli` 自动发现项目内 `judge.json`/`layout.json`；`stair_climber/eids_adapter.py` 改 `read_bytes()` 统一 Windows CRLF `source_sha256`；`budget.py` 拒绝未登记 `record_subdir` 并校准默认费率（`0.30/1.20`）；`checker.py` 补全反向对称接口多源并接 WARN，`svg_render.py` 纳管窄画布底部中文图例宽度，`exporter.py` 临时文件加 UUID 防并发冲突，`style.css` 收窄选中高亮选择器；`generic_views.py` 将 `pkg:Mission` 及全部参数包挂入左栏模型树。
- [x] **全量离线验证（0 API）**：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`152 / 152 PASS`（0 跳过，292.034 s）**；
  - `node --check studio_assets/v15/app.js`：**OK**；
  - 只读红线：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/`、`studio_assets/studio.html`、`studio_assets/studio.js` 零改动；隐私/密钥扫描 0 命中。

## 3. 阻塞与待确认
- **无阻塞**：R2-fix 已收口并完成本地提交，等待用户下达 **Phase M2（2 号多旋翼无人机领域包）** 启动指令。

## 4. 预算与已用额度
- **R2-fix 阶段预算**：US\$0.00（全程 0 API 费用，全部在标准沙箱内完成）。
- **累计已用额度**：US\$0.00（M0 + M1a + M1b + R1 + R2a + R2b + R2-fix 全程 0 费用）。

## 5. 下一步唯一动作
- 等待用户指令启动 **Phase M2（2 号多旋翼无人机领域包）**。
