# V15 当前热状态（单屏覆写）

更新时间：2026-12-23（M1a 终审加固 + 全量 120/120 零跳过收官，可随时启动 M1b）

## 1. 当前目标与阶段
- **阶段**：**M1a（无损迁移、项目身份证路由与 0 API 真实端到端回归）** 已全部验收通过、完成深层自查加固，并即将落盘第二次 M1a 本地提交；**M1b 尚未启动**。
- **目标**：待用户指示后开启 M1b（独立 `mbse_core/render/`、通用多端口 SysML/语义校验、无人机 ELK 五项硬检与轻量 eIDS 引擎）。

## 2. 已完成里程碑与单测基线
- [x] **M0 双探针基线**：commit `8b33779`；`m0_probe/`、`tests/test_m0_probe.py`、`M0验收报告.md` 与 M0 根产物全程零改动。
- [x] **M1a-0 纯复制基线**：commit `4fed257`（源自 `week15@f3bab07`，156 文件 SHA-256 无损复制 + `.gitignore` 白名单 + 本地空 `projects/`）。
- [x] **M1a 增量改造与深层自查加固（`v14_sysml/` 零改动）**：
  - OMC 工作目录隔离至 `results/omc-work/v15-runs/`；`v14_project_base`/`v14_workflow`/`v14_post_sim`/`v14_improve_control`/`v14.py`/`v14_studio.py`/`v15.py` 全路径封死 `week14` + `week15` 写入（含 `readback`、`diagnose --save`、`judge --recompute`、`readback-drill`、`improve-control`、`patch`/`sync`/`build-sysml`）；
  - 落地强类型 9 项 Dataclass 契约 `packs/protocol.py`、`project.json` 身份证底座 `mbse_core/runtime/project_store.py`（补齐 Windows NTFS Junction 与尾随点号拦截）、`DomainRegistry`（`mbse_core/registry.py`）、1 号卡带 `packs/stair_climber/pack.py`（平面/多体诊断 `root_cause_code` 统一归一化）与 `v15.py` / `v15.ps1` / `v15_chat.py`（全量带值参数对齐）；
  - 架构隔离实测：全仓零 `import week15/week14`，`mbse_core/` 与 `packs/protocol.py` 零 `import v14_`。
- [x] **0 API 真实 OpenModelica 回归**：
  - `projects/Asym2_S2A0中文回归`（`V13Planar`）：上楼 **`44.04 s`**、下楼 **`66.27 s`**、`PASS` / `完成`、能量残差 `4.92e-05`；
  - `projects/四轮极简_S2A实机验收`（`V13MultiBody` `v1→v2 stepCount=8`，`--free-generic-control`）：`PASS` / `完成`。
- [x] **全量离线单测（标准沙箱内，0 API）**：
  - `python -X utf8 -B -m unittest discover -s tests -v`：**`120 / 120 PASS`（0 跳过）** = V14 `101/101`（0 跳过）+ M0 `9/9` + M1a `10/10`（`tests/test_m1a_routing.py`）。

## 3. 阻塞与待确认
- **无阻塞**：M1a 已完整收口，等待用户下达开启 **M1b** 的指令（按规范不擅自跨阶段启动 M1b）。

## 4. 预算与已用额度
- **M1a 阶段预算**：US\$0.00（全程 0 API 费用）。
- **累计已用额度**：US\$0.00（M0 + M1a 全程 0 费用）。

## 5. 下一步唯一动作
- 等待用户指令正式启动 **Phase M1b**（独立 `mbse_core/render/` + 通用多端口 SysML/语义校验 + 无人机 BDD/IBD ELK 五项硬检 + 轻量 eIDS + `pack_compliance.py`）。
