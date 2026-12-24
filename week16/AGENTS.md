# V15 (`week16`) 局部工作约定

更新：2026-12-23。仅补充本版环境路径与局部红线；全局规则遵循上级 `D:\mbse\AGENTS.md`。

## 1. 本机验证工具链（实测）
- **Python**：`3.13.3`（运行统一加 `-X utf8 -B`）
- **Node.js**：`v24.13.0`
- **SysML 解析依赖**：`sysmlpy 0.34.1`（仅调用底层 ANTLR `SysMLv2Lexer`/`SysMLv2Parser` 两段式 `SLL -> LL` 解析，严禁调用 `sysmlpy.loads()` / `analyze()`）
- **OpenModelica**：`OpenModelica v1.25.7 (64-bit)`，路径 `D:\openmodelica\bin\omc.exe`
  - 所有 `.mo` 编译与仿真统一在纯 ASCII 目录 `week16/results/omc-work/` 执行；
  - 优先采用“单次编译 + `-override` 批跑”，仅 `omc.exe` 执行步走沙箱外授权。

## 2. 只读与隐私边界
- **`week15`（V14 基线 commit `f3bab07`）100% 只读禁写**；任何复用须复制到 `week16/` 并注明来源，严禁直接 `import week15`。
- **`week16/ids/` 原始参考件严禁入 Git**（已在 `.gitignore` 中屏蔽），仅作本地只读参考。
- 源码、配置与文档严禁硬编码个人用户名绝对路径。

## 3. M0 纪律
- 一手公开数据须逐项核对原始官方/分销商页面并记录精确 URL 与核对日期，禁止照抄搜索摘要数字。
- L0 假设参数须在运行仿真前冻结并记录 SHA-256，跑后严禁调参凑数。

## 4. 新窗口总纲锚点
- 任何新窗口在规划或推进 V15 各阶段前，须先只读 `week16/V15-总体规划.md` 与 `week16/V15-CURRENT-STATE.md`，以对齐核心定位、不做清单、架构红线与 M0–M3 门禁，禁止偏离总纲或重复造已有底座。
