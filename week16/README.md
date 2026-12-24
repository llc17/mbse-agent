# V15（`week16`）多领域可插拔 MBSE 建模与仿真 Agent

> **定位**：基于可插拔领域包（Domain Pack）架构的多领域 MBSE 建模与仿真平台。同一套通用平台底座（`mbse_core/` + `packs/protocol.py` + `studio_assets/v15/`）同时承载两类物理特性迥异的领域卡带：  
> - **1 号卡带（`stair_climber`）**：爬楼小车（机械多体接触域，无损薄适配 V14 基线，零退化）；  
> - **2 号卡带（`multirotor_uav`）**：多旋翼任务无人机（机电气能耦合域，12 格简表、只读 L1/L0 动力套件菜单、动态压降/推力饱和闭环仿真、单机 IDS 接口体检与有限轮 LLM 自主修复）。
>
> **核心文档导航**：[V15-总体规划.md](V15-总体规划.md) ｜ [M0验收报告.md](M0验收报告.md) ｜ [M3评测报告.md](M3评测报告.md) ｜ [V15结项总结.md](V15结项总结.md) ｜ [离线演示归档索引](outputs/v15_demo_archive/README.md)

---

## 一、核心架构与目录总览

### 1. 架构铁律
- **单一权威正本**：`model.sysml` 是唯一数值与架构正本；`eids_view.json`、5-Sheet 单机 IDS Excel 与 `export-eids-db` 导出的 12 表 + 3 视图 SQLite 仅为单向投影与审计留痕，绝不构成运行时第二正本。
- **严格依赖隔离**：`mbse_core/`、`packs/protocol.py`、`studio_assets/v15/` 与 `packs/multirotor_uav/` **零 `import v14_*`**，全仓 **零 `import week14/week15`**；`week16/v14_sysml/`、`studio_assets/studio.html`、`studio_assets/studio.js` 与 `v15.py` 保持只读零改动基线；所有写命令均强制拦截历史只读目录 `week14/` 与 `week15/`。
- **防幻觉菜单机制**：无人机配件额定参数冻结于只读 `packs/multirotor_uav/kits.json`（3 档动力套件 + 5 款 LiPo 电池），LLM 仅输出离散构型/套件/电池/巡航速度决策，由 Python 确定性推导质量闭环、安全轴距与 `model.sysml`，再由真实 OpenModelica + 纯 Python RK4 双求解器交叉核验。

### 2. 核心目录结构

```text
week16/
├── v15.py / v15.ps1 / v15_chat.py     # 统一多领域 CLI 与选领域转交交互壳（按 project.json 路由）
├── mbse_core/                         # 领域无关通用平台底座（0 行无人机专属代码）
│   ├── registry.py                    # DomainRegistry 领域注册与项目身份解析
│   ├── sysml/                         # 通用 SysML v2 (SLL->LL) 解析、多端口 IR 提取、校验、原地改数、视图构建
│   ├── render/                        # 独立于 v14_sysml 的 ELK 0.12.2 布局、SVG/Draw.io/HTML 离线渲染
│   ├── eids/                          # 轻量 eIDS 投影、EIDS-01/02/03 体检、@JudgeBinding 多工况判读、SQLite 单向导出
│   ├── runtime/                       # project.json 路径守卫、OMC 模板缓存批跑、预算总账本与通用 SSE LLM 客户端
│   └── studio/                        # 能力驱动型 V15 多领域离线 Studio 服务端（含受控动作与白名单产物插槽）
├── packs/
│   ├── protocol.py                    # 强类型 9 阶段 DomainPack + 5 项可选能力子协议（Confirm/Render/Sim/eIDS/StudioExt）
│   ├── bootstrap.py                   # 默认注册 stair_climber 与 multirotor_uav
│   ├── stair_climber/                 # 1 号卡带：V14 爬楼小车薄适配层
│   └── multirotor_uav/                # 2 号卡带：多旋翼无人机完整闭环、kits.json、Modelica 模板与 M3 冻结评测套件
├── studio_assets/v15/                 # V15 离线 Studio 前端（零外部 CDN 依赖，内置 ELK 0.12.2）
├── outputs/
│   ├── m1-golden/                     # 爬楼小车回归与离线展示基线（含 m5_arm_slider / asym2_planar 等）
│   └── v15_demo_archive/              # M3c 实机脱敏离线演示归档（T02 / T03 v1->v2 / T06 v1->v2，零写入回放）
├── v14_sysml/ / v14_core/ / v14*.py   # 爬楼小车 V14 只读迁移运行件（v14_sysml 保持与复制基线 0 diff）
└── tests/                             # 离线回归、9 项强类型领域包合规测试、Studio/M3 评测与真 OMC 门禁测试
```

---

## 二、环境依赖与快速自检

实测验证环境：
- **Python**：`3.13.3`（Windows 下统一加 `-X utf8 -B`）
- **SysML 解析**：`sysmlpy 0.34.1` + `antlr4-python3-runtime`（仅调用底层 ANTLR `SysMLv2Lexer`/`SysMLv2Parser` 两段式 `SLL -> LL`）
- **Node.js**：`v24.13.0`（驱动离线 `studio_assets/vendor/elk.bundled.js` 布局引擎）
- **OpenModelica**：`v1.25.7 (64-bit)`（编译与仿真统一隔离在纯 ASCII 目录 `week16/results/omc-work/`）

在 `week16/` 目录运行平台自检与领域列表（也可使用 `.\v15.ps1` 包装脚本）：

```powershell
python -X utf8 -B v15.py doctor
python -X utf8 -B v15.py domains
```

> **关于首次冷启动**：每个新启动的 Python 进程首次解析 SysML v2 时需约 `20 s` 完成 ANTLR DFA/ATN 预热，预热后同进程单次解析稳定在 `SLL < 0.2 s`。V15 Studio 常驻服务与 `v15 chat` 均支持后台异步预热，常驻打开后交互零冷启动等待。

---

## 三、评审 4 大展示画面：全离线断网回放指引（0 API 费用 / 0 写入）

所有展示画面均已准备完备的脱敏离线归档件（位于 [outputs/v15_demo_archive/](outputs/v15_demo_archive/README.md) 与 [outputs/m1-golden/](outputs/m1-golden/)），**断网环境下可直接回放，严禁也无需向归档目录写入任何字节**。

### 画面 ①：统一 `v15` 入口切换爬楼车 / 无人机 + 合规与底座复用量化指标

```powershell
# 1. 列出已注册的双物理域领域包与环境就绪状态
python -X utf8 -B v15.py domains
python -X utf8 -B v15.py doctor

# 2. 同一命令按项目身份自动分流至不同领域包（只读查看，零写入）
python -X utf8 -B v15.py eids-check outputs/m1-golden/m5_arm_slider --no-write
python -X utf8 -B v15.py status outputs/v15_demo_archive/T03_free_selection_repair_v1_to_v2

# 3. 现场复现 9 项强类型领域包合规与跨物理域底座隔离测试（0 API 费用）
python -X utf8 -B -m unittest tests.test_m1b_core_and_uav_sysml tests.test_r2a_platform -v
```

- **展示要点**：同一套 `v15` CLI 与 `mbse_core/` 底座无缝切换爬楼车与多旋翼无人机；新增 2 号无人机领域包时 `mbse_core/` 中无人机专属代码 **`0` 行**，`v15.py` **`0` 行改动**，`v14_sysml/` **`0` 行改动**。

### 画面 ②：V15 Studio 查看 SysML 多视图 + 单机 IDS 接口体检表 + 导出交付单

```powershell
# 只读离线打开 T03 实机归档项目（自动禁写、不生成 .studio.lock）
python -X utf8 -B v15.py studio outputs/v15_demo_archive/T03_free_selection_repair_v1_to_v2 --readonly --open
```

- **Studio 浏览器中依次演示**：
  1. 切换顶部 **GeneralView (BDD)** / **InterconnectionView (IBD 多端口电气/控制/机械流)** / **RequirementView** / **GridView (单机参数表)**；
  2. 打开右侧 **eIDS 体检** 面板，展示 `8 单机 / 46 参数 / 7 接口 / 8 需求`（`0 ERROR`），并查看透出的 `EIDS-03-CONFIRM (WARN)` 透明提醒（提示自动修复暂态确认待人工复核升级）；
  3. 如需现场演示 **5-Sheet 单机 IDS Excel 交付表** 与 **12 表 + 3 视图 SQLite** 导出，请先复制归档项目到 `projects/` 下临时可写目录再执行（保持归档目录 100% 只读）：

```powershell
Copy-Item -Recurse outputs/v15_demo_archive/T03_free_selection_repair_v1_to_v2 projects/demo_t03_copy
python -X utf8 -B v15.py eids-xlsx demo_t03_copy
python -X utf8 -B v15.py export-eids-db demo_t03_copy
```

### 画面 ③：离线飞行折线图 + V 模型 `@JudgeBinding` 需求红绿回显

- 在已打开的 V15 Studio（`T03` 只读会话）中直接演示：
  1. 右侧 **Judge / 离线仿真曲线** 区域展示通过白名单产物端点 `GET /api/artifact/flight_profile` 加载的离线矢量飞行曲线（高度/速度、母线与单节端压、整包/电调电流、SOC 消耗及上下界对照，点击可放大）；
  2. 切换至 **RequirementView**，现场展示 R1–R8 需求节点通过 `@JudgeBinding` 注解自动回显绿色 `PASS` 与真实 OMC 实测数值；
  3. 配合 CLI 只读命令查看双求解器（OMC + RK4）判读与诊断摘要，并可在浏览器中并排打开修复前 `versions/v1/flight_profile.svg`（动态欠压 `FAIL`）与修复后 `versions/v2/flight_profile.svg`（翻绿 `PASS`）：

```powershell
python -X utf8 -B v15.py judge outputs/v15_demo_archive/T03_free_selection_repair_v1_to_v2
python -X utf8 -B v15.py diagnose outputs/v15_demo_archive/T03_free_selection_repair_v1_to_v2
```

### 画面 ④：动态陷阱抓包、有限轮自主修复翻绿闭环与冻结评测成绩单

- **实机翻绿项目对照（均位于 `outputs/v15_demo_archive/`，均含 `versions/v1/`、`versions/v2/` 与 `llm_audit/` 脱敏请求/正文/usage）**：
  1. **`T03_free_selection_repair_v1_to_v2`**（自由选型动态压降陷阱）：`v1`（4S 10 寸 X4 @ 13.0 m/s）静态 TWR 2.27 与 SOC 37.8% 看似充足，但动态仿真抓出 `R3 FAIL`（`v_cell_min = 3.2958 V < 3.50 V`）；Agent 读清洗后定量诊断（0 剧透）在第 1 轮跨档升级至 `v2`（6S 18 寸 X4 + 6S 10Ah @ 10.5 m/s，5.039 kg，与网格最优质量差 `0.00%`）一次翻绿 `PASS`（纯 LLM 对照组此题 `0/3` 全部误判）；
  2. **`T06_pure_repair_thrust_sat_v1_to_v2`**（预填 B 区锁定巡航速 `11.0 m/s` 纯修复）：`v1` 触发纯 `R7` 动态推力饱和（`0.9603 < 1.0`）；Agent 遵守锁定速度约束，第 1 轮原子切换 `X4 -> X6` 并匹配 `6S 22Ah` 电池满足跨单机母线电流红线 `v2` 翻绿 `PASS`（质量差 `0.00%`；纯 LLM 对照组 `0/3` 且 2 次触发 `ILLEGAL_INTERFACE`）；
  3. **`T02_nl_constraint_x6`**（自然语言硬约束）：正确理解 `X6` 冗余与起飞总重 `≤ 3.5 kg` 硬要求，首轮 `PASS`（`2.3059 kg`，质量差 `0.00%`；0 费用规则基线此题 `FAIL`）。
- **离线回放 T06 / T02 与查看成绩单**：

```powershell
# 只读回放 T06 纯修复翻绿项目或 T02 自然语言约束项目
python -X utf8 -B v15.py studio outputs/v15_demo_archive/T06_pure_repair_thrust_sat_v1_to_v2 --readonly --open
python -X utf8 -B v15.py studio outputs/v15_demo_archive/T02_nl_constraint_x6 --readonly --open

# 如本地保留有 M3c 缓存（results/m3_eval/llm_cache），可 0 联网 0 费用逐字段复现评测报告
python -X utf8 -B v15.py eval-m3 --mode replay --backend omc --out results/m3_eval
```

完整 4 组对照实测成绩见 [M3评测报告.md](M3评测报告.md)。

---

## 四、统一 `v15` CLI 命令手册

所有命令均在 `week16/` 目录下通过 `python -X utf8 -B v15.py <子命令> ...`（或 `.\v15.ps1 <子命令> ...`）调用；项目级命令依据项目目录中的 `project.json` 自动路由至对应领域包。

### 1. 平台级命令（跨领域通用）

| 命令 | 作用 | 常用参数 / 示例 |
| :--- | :--- | :--- |
| `v15 domains` | 列出已注册领域包与能力声明 | `--json` |
| `v15 doctor` | 检查 Python/sysmlpy/Node/OpenModelica 与工作区隔离 | `--json`、`--full-v14` |
| `v15 new <项目名>` | 在 `projects/` 下新建项目并写入 `project.json` | `--domain multirotor_uav\|stair_climber`、`--from <模板.xlsx>`、`--need "..."` / `--need-file <txt>` |
| `v15 chat [项目]` | 启动 V15 选领域转交交互壳（转交对应领域编号菜单） | `v15 chat` 或 `v15 chat my_uav` |
| `v15 studio <项目>` | 启动离线 Studio（`stair_climber` 转 V14；无人机/通用 SysML 启动 V15 Studio） | `--host 127.0.0.1`、`--port 8766`、`--readonly`、`--open`、`--no-browser` |
| `v15 diagram <项目>` | 离线多视图渲染（BDD/IBD/Requirement/Grid SVG + Draw.io + HTML + ELK 几何硬检） | `--out <目录>`、`--layout <layout.json>`、`--judge <judge.json>` |
| `v15 eids-check <项目>` | 轻量 eIDS 投影与 EIDS-01/02/03 跨单机接口体检 | `--json`、`--no-write` |
| `v15 export-eids-db <项目>` | 单向导出通用 12 表 + 3 视图 SQLite 归档库 | `--out <路径.sqlite>`、`--allow-errors`、`--json` |

### 2. 多旋翼任务无人机（`multirotor_uav`）全生命周期命令

| 阶段 | 命令 | 只读/写 | 说明与关键参数 |
| :--- | :--- | :---: | :--- |
| **状态与输入** | `status <项目>` | 只读 | 查看当前版本、构型/套件、确认与仿真状态 |
| | `read <项目> [--spec <xlsx\|json>]` | 写 | 读取 12 格任务简表并落盘 `spec_record.json`（含红线硬下限校验） |
| | `preflight <项目>` | 只读 | 0 费用前置快筛与跨单机接口校核（区分三类阻塞码） |
| | `preview <项目>` | 写 | 生成 0 API 离线选型预览包 |
| **正本与推导** | `build-sysml <项目> [--force]` | 写 | 确定性生成规范 `model.sysml`（内置防静默覆盖守卫） |
| | `derive <项目>` | 只读 | 从 `model.sysml` 推导质量闭环、轴距与推重比 |
| | `confirm <项目> [--actor ...] [--note ...]` | 写 | 执行 eIDS 体检并锁存 `model.sysml` SHA-256 确认收据 |
| **受控演进** | `patch <项目> --set <path=val> [--expected-sha256 ...]` | 写 | 外科手术式修改 SysML 标量参数（含物理值域守卫与 `@Origin` 降级） |
| | `switch-kit <项目> --kit <id> [--battery <id>]` | 写 | 仅从唯一正本读回并换档/换电池，派生 `versions/vN` |
| | `switch-rotor <项目> --config X4\|X6` | 写 | 修改 `@Equivalent` 旋翼数并重算 L0 机架，派生 `versions/vN` |
| | `apply-decision <项目> [--file <json> \| --kit ... --battery ... --config ... --speed ...]` | 写 | 原子执行复合设计决策，一步仅派生 1 个新版本 |
| | `import-ids <项目> --file <json\|xlsx> [--preview]` | 写（`--preview` 只读） | 导入外部单机 IDS 真件覆写（`L0 -> L1/L2`，强制二次确认与 SHA-256 存证） |
| **仿真与诊断** | `assemble <项目>`（别名 `generate`） | 写 | 只读 `model.sysml` 装配静态 `model.mo` 与 4 工况 `manifest.json` |
| | `simulate <项目> [--backend rk4\|omc]` | 写 | 运行 4 工况动态仿真（下界/上界/$C_D A \pm 20\%$）并输出 `judge.json` 与 `flight_profile.svg` |
| | `omc-run <项目>` | 写 | 使用真实 OpenModelica（模板单次编译缓存 + `-overrideFile` 批跑）执行 4 工况仿真 |
| | `judge <项目> [--recompute]` | 只读（`--recompute` 写） | 查看或重算 R1–R8 需求判读结论 |
| | `diagnose <项目> [--save]` | 只读（`--save` 写） | 100% 只读定量物理根因诊断与候选升级扫描 |
| **交付导出** | `eids-xlsx <项目> [--out <xlsx>]` | 写 | 一键导出 5-Sheet 单机 IDS Excel 交付表（带防公式注入转义） |
| **M3 预算与 LLM 闭环** | `authorize <项目> --max-cost <USD> --max-requests <N> ...` | 写 | 写入共享预算授权 `budget_policy.json`（默认 `max_output_tokens=393216`） |
| | `budget-status <项目> [--policy ...] [--record-dir ...]` | 只读 | 查看余额、已用 Token/费用与未明槽位状态 |
| | `settle-budget-slot <项目> --slot <dir> --actor <人> --note <原因>` | 写 | 人工显式保守结算未明回执预算槽位 |
| | `design <项目> [--backend omc\|rk4]` | 写 | 执行单轮（Round 0）LLM 选型设计与仿真 |
| | `auto-design <项目> [--mode free_selection\|repair_only] [--max-repairs 3]` | 写 | 执行有限轮 LLM 选型/自主修复闭环（含防剧透清洗、0 轮不可行早停与 OMC+RK4 交叉核验） |
| | `eval-m3 --mode mock\|smoke\|live\|replay [--backend omc\|rk4]` | 写（`--replay` 只读） | 运行事先冻结 8 题 × 4 组基准评测并生成 `M3评测报告.md` |

### 3. 爬楼小车（`stair_climber`）兼容命令

`stair_climber` 项目沿用 V14 完整命令集（`read` / `preview` / `design` / `correct-design` / `review` / `inspect-design` / `build-sysml` / `studio` / `diagram` / `confirm` / `generate` / `sync` / `patch` / `check-sources` / `parse` / `omc-run` / `compile` / `simulate` / `readback` / `judge` / `judge-overlay` / `diagnose` / `follow-up` / `reopen` / `improve-control` / `eids-check` / `export-eids-db`），均通过 `packs/stair_climber/` 薄适配转发，并对 `week14/`、`week15/` 历史基线自动强制只读保护（Studio 缓存自动重定向至 `results/studio-cache/`）。

---

## 五、本地验证与回归门禁

在 `week16/` 目录下执行：

```powershell
# 1. 全量离线单测回归（0 API 费用，使用纯 Python RK4 求解器与 mock 传输层）
python -X utf8 -B -m unittest discover -s tests -p "test_*.py" -v

# 2. 真实 OpenModelica 门禁单测（需本机安装 OpenModelica v1.25.7）
$env:V15_RUN_OMC="1"; python -X utf8 -B -m unittest tests.test_m2_multirotor_uav_omc -v; Remove-Item Env:V15_RUN_OMC

# 3. Studio 前端与布局脚本静态语法检查
node --check studio_assets/run_elk.js
node --check studio_assets/studio.js
node --check studio_assets/v15/app.js
```

---

## 六、安全边界与模型适用说明

- **凭据与运行产物隔离**：`DEEPSEEK_API_KEY` 仅由程序按需从环境变量或仓库根 `.env` 加载，全链路三重脱敏；`.gitignore` 已屏蔽 `ids/`、`projects/`、`results/`、`*.sqlite*`、`*.csv`、`.env*`、`api.txt`、`.studio.lock`；仅放行 `outputs/v15_demo_archive/` 中已相对化并脱敏的只读归档件。
- **物理模型适用边界**：多旋翼仿真基于海平面常温、二维五段任务剖面（起飞爬升→前飞巡航→目标悬停→返航巡航→下降着陆）、固定 7 单机电气主干与 `kits.json` 冻结 L0/L1 参数；不含风扰/阵风、低温电池衰减、6 自由度姿态飞控与真机试飞。详细误差标定与评测边界请参阅 [M0验收报告.md](M0验收报告.md) 与 [V15结项总结.md](V15结项总结.md)。
