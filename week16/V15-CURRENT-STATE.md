# V15 当前热状态（单屏覆写）

更新时间：2026-12-23（修复阶段 R2b：能力驱动型多领域 Studio 最小闭环完成，146/146 离线单测 PASS，已完成本地提交）

## 1. 当前目标与阶段
- **阶段**：**修复阶段 R2b（能力驱动型多领域 Studio 最小闭环）** 已全部落地并通过全量离线回归（`146 / 146 PASS`），已完成本地提交；**Phase M2（2 号多旋翼无人机领域包）尚未启动**。
- **目标**：等待用户指令启动 **Phase M2（2 号多旋翼无人机领域包）**。

## 2. 已完成里程碑与单测基线
- [x] **M0 双探针基线**（`8b33779`）+ **M1a-0 纯复制基线**（`4fed257`）+ **M1a 路由回归**（`29e4f14`）+ **M1b 通用底座** + **R1 止血修复**（`6579848`）+ **R2a 核心平台底座**（`9c00c66`，138/138）。
- [x] **R2b 能力驱动型多领域 Studio 最小闭环**：
  - **领域无关 Studio 服务端（`mbse_core/studio/`）**：新增 `adapter.py`（`StudioDomainAdapter` Protocol 与开箱即用 `GenericSysmlStudioAdapter`：加载 `GenericSystemIR`、多视图 BDD/IBD/Req/Grid + SVG 零裁切、eIDS 体检、Judge Overlay；标量编辑复用 `patch_generic_scalars(..., validate=True)` 保留 R1 provenance 降级与语义门禁；仿真钩子与离线导出 SVG/Draw.io/HTML/SQLite）、`server.py`（`GenericStudioSession` 与 `GenericStudioServer`：默认绑定 `127.0.0.1`、`port=0` 测试模式、请求体上限 413 与 JSON 400 校验、原子 `O_CREAT|O_EXCL` `.studio.lock` 单写者锁、SHA-256 409 乐观锁、Undo/Redo、`layout.json` 持久化与重置、`week14/week15` 自动强制只读并缓存至 `results/studio-cache/`；完整 10 个 HTTP/SSE 端点）及 `__init__.py`。
  - **能力驱动型离线前端（`studio_assets/v15/`）与 `v15 studio` 分流**：新增 `index.html` / `style.css` / `app.js`（100% 离线零 CDN，零改动 V14 `studio.html`/`studio.js`）：按 `/api/state.capabilities` 动态渲染视图 Tabs 与工具栏按钮，支持安全模型树搜索（无 CSS 选择器注入）、SVG 缩放/拖拽布局/双向定位、受控标量改数与 `@Locked` 二次确认弹窗、Judge/eIDS 摘要及离线导出弹窗；`v15.py` 接通 `v15 studio` 按 `studio_backend` 分流（`stair_climber` 走 `v14_legacy`，其他领域包与通用 SysML 走 `mbse_core.studio.server`，`week14/week15` 自动强制只读而非报错）。
  - **端到端离线回归测试（`tests/test_r2b_studio.py`）**：8 组端到端测试全覆盖多视图 capabilities、零 CDN 静态资源、SSE 实时广播、正常改数 + R1 provenance 降级 + `@Locked` 拦截/解锁 + 409 冲突/外部改写检测 + 400 注入/库默认拦截 + 501 无仿真钩子、Undo/Redo、`layout.json` 持久化与重置、`.studio.lock` 单写者锁、413 请求体上限、SVG/Draw.io/HTML/12 表 SQLite 导出、`week15` 自动只读零字节写入，以及 `v15 studio` 分流。
- [x] **全量离线验证（0 API）**：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`146 / 146 PASS`（0 跳过，290.025 s）**；
  - `node --check studio_assets/v15/app.js`：**OK**；`v15.py studio --help` & `v15.py doctor --json`：**PASS**；
  - 只读红线：`git diff --stat 4fed257 -- week16/v14_sysml` 为空，`week15/`、`studio_assets/studio.html`、`studio_assets/studio.js` 零改动；隐私/密钥扫描 0 命中。

## 3. 阻塞与待确认
- **无阻塞**：R2b 已收口并完成本地提交，等待用户下达 **Phase M2（2 号多旋翼无人机领域包）** 启动指令。

## 4. 预算与已用额度
- **R2b 阶段预算**：US\$0.00（全程 0 API 费用，全部在标准沙箱内完成）。
- **累计已用额度**：US\$0.00（M0 + M1a + M1b + R1 + R2a + R2b 全程 0 费用）。

## 5. 下一步唯一动作
- 等待用户指令启动 **Phase M2（2 号多旋翼无人机领域包）**。
