# Week15 爬楼小车 MBSE 建模与仿真 Agent（V14）

> **定位**：以 **SysML v2（`model.sysml`）作为唯一数值与架构正本** 的爬楼小车自动建模、出图、交互审阅与仿真验证 Agent。
> 详细演进与验收记录见 [V14结项总结.md](V14结项总结.md) 与 [WORKLOG.md](WORKLOG.md)，架构设计见 [V14-SysML出图与工作台设计方案.md](V14-SysML出图与工作台设计方案.md) 与 [V14-第二阶段实现计划.md](V14-第二阶段实现计划.md)。

---

## 一、核心特性

1. **SysML v2 唯一正本与零重叠审计**：
   - `model.sysml`（五包分层：`Library` / `Environment` / `Solver` / `Vehicle` / `Requirements`）承载全部架构、拓扑、物理与求解数值，`doc` 注释严禁写数值；
   - `spec_audit.json` 以短名（`P1`/`J1` 等）关联来源类别、`@Locked` 锁定键与长文本，零数值重复；
   - 两段式 `SLL → LL` ANTLR 解析器将解析耗时由约 25–30 s 降至约 0.08 s，并精确提取每个标量属性的 `SourceSpan` / `value_span`。
2. **离线四视图与统一 ELK 自动布局**：
   - 生成 `GeneralView`、`InterconnectionView`、`BrowserView`、`GridView` 及需求验证视图，支持导出 `.drawio`（3 标签页）、带行号标注的 `.svg` 与离线单页 `preview.html`；
   - CLI 与浏览器工作台共用本地打包的 `studio_assets/vendor/elk.bundled.js`（0.12.2）与 `layout_config.json`，内置 5 项几何硬检（零重叠、端口贴边、正交走线、不穿非端点节点、文字不溢出）。
3. **常驻本地工作台（`v14 studio`）与受控同步**：
   - 100% 离线本地 HTTP + SSE 服务（零 CDN），支持源码与图形双向联动高亮、外部修改实时刷图、单写者锁与乐观版本校验、撤销/重做与一键还原；
   - 支持基于 `value_span` 的数值/说明精准原地编辑（修改 `@Locked` 项须二次确认），以及限定库类型（`Wheel` / `SwingArm` / `Slider`）的受控结构增删；
   - 显式 `sync` 经物理校验器与预验证组件库确定性重新装配 `model.mo`（绝不直接文本替换），派生 `versions/vN` 不可变版本并回显仿真验证结果（`judge-overlay`）。
4. **中文分阶段交互入口（`v14 chat`）与零退化后处理闭环**：
   - 默认分阶段精简菜单 + 动态提示符（免费推荐步回车直达，收费调用须显式确认，输入 `all` 可展开全部命令），覆盖建项、授权、读表、体检、AI 设计、自动出图、工作台审阅、确认、生成、本地 OMC 仿真、定量力学诊断、确定性追问、只读复开与有限轮控制调参闭环。

---

## 二、目录结构

```text
week15/
├── v14.ps1 / v14.py            # PowerShell 包装与统一 CLI 入口
├── v14_chat.py                 # 中文分阶段交互式对话菜单入口
├── v14_diagram.py              # 离线四视图出图与黄金样例导出 CLI
├── v14_studio.py               # 常驻本地工作台服务（100% 离线 HTTP + SSE）
├── v14_sysml/                  # SysML v2 正本核心包（解析/IR/校验/格式化/回写/布局/出图/同步）
├── v14_core/                   # 项目流水线、共享预算、三档装配、OMC 仿真、诊断/追问/控制闭环
├── modules/                    # 预验证 Modelica 物理与控制原语组件库（V13Planar / V13MultiBody 等）
├── studio_assets/              # 工作台离线前端资源与打包版 elk.bundled.js
├── prompts/                    # 结构化规格补全规则提示词
├── outputs/                    # 仅保留只读 V2 空白模板、演示样例表与 M1 黄金基准（m1-golden/）
├── tests/                      # 101 项离线自动化单测与只读黄金样例夹具
├── requirements.txt            # Python 依赖清单
├── WORKLOG.md                  # 开发与体验修复日志
└── V14结项总结.md               # V14 正式结项报告
```

> 运行时生成的 `projects/`、`results/`、`*.sqlite*`、`*.csv`、`*.log` 及 `.env*` 已通过 `.gitignore` 屏蔽，不会进入版本库。

---

## 三、环境依赖与准备

1. **Python 3.13+**（建议独立环境）：安装 [requirements.txt](requirements.txt) 中的依赖：
   ```powershell
   pip install -r requirements.txt
   ```
2. **Node.js**（用于 CLI 离线执行 `studio_assets/run_elk.js` 计算 ELK 布局，验证版本 `v24.13.0`）。
3. **OpenModelica 1.25+**（本地真实编译与动力学仿真；`omc-run` 自动隔离至纯 ASCII 工作目录以兼容中文项目名）。
4. **在线 API 凭据（仅联网设计/控制重写步骤需要）**：在环境变量或仓库上级 `.env` 中配置 `DEEPSEEK_API_KEY`（当前统一使用 `deepseek-flash` / `DeepSeek-V4.1-Flash-1214`）。所有离线出图、审阅、工作台编辑、同步、本地 OMC 仿真、诊断与单测均 **0 API 费用**。
5. **环境自检**：
   ```powershell
   .\v14.ps1 doctor
   ```

---

## 四、快速上手

### 方式一：中文交互式菜单（推荐）

```powershell
.\v14.ps1 chat
```

- 按阶段仅展示当前可操作的核心步骤，底部提示符直接区分免费推荐步（回车执行）与收费步（需确认）；
- 随时输入 `all` / `a` 展开或收起全部命令，输入 `studio --open` 一键打开本地工作台看图与受控改数。

### 方式二：单步 CLI 标准全流程

```powershell
# 1) 建项、共享预算授权、读表与冲突体检（支持项目名直接定位 projects/<项目名>）
.\v14.ps1 new "我的爬楼车"
.\v14.ps1 authorize "我的爬楼车"
.\v14.ps1 read "我的爬楼车"
.\v14.ps1 preview "我的爬楼车"

# 2) 在线整车设计（自动触发 build-sysml 出图）与工作台审阅
.\v14.ps1 design "我的爬楼车" --live
.\v14.ps1 review "我的爬楼车" --brief
.\v14.ps1 studio "我的爬楼车" --open      # 本地浏览器看图、双向高亮与受控改数
# 若需由 AI 按工作台修改清单修正方案：
.\v14.ps1 correct-design "我的爬楼车" --issue "修改意见" --live

# 3) 唯一确认（仅锁定 model.sysml + spec_audit.json，生成 versions/v1）
.\v14.ps1 confirm "我的爬楼车" --actor "user" --approve

# 4) 生成 Modelica、静态/解析核查与本地 OpenModelica 真实仿真判读
.\v14.ps1 generate "我的爬楼车"
.\v14.ps1 check-sources "我的爬楼车"
.\v14.ps1 parse "我的爬楼车"
.\v14.ps1 omc-run "我的爬楼车"            # 自动完成 compile → simulate → readback → judge
.\v14.ps1 judge "我的爬楼车" --brief
.\v14.ps1 judge-overlay "我的爬楼车"      # 按 @JudgeBinding 回显各需求 PASS/FAIL

# 5) 改图同步派生 v2 与仿真后只读工具/有限轮控制闭环
.\v14.ps1 patch "我的爬楼车" --set frontPair.wheelMass=4.2
.\v14.ps1 sync "我的爬楼车"               # 派生 versions/v2 并通过 4 项门禁
.\v14.ps1 diagnose "我的爬楼车"           # 只读定量力学诊断（平面 + 多体）
.\v14.ps1 follow-up "我的爬楼车" --topic 全程 --brief
.\v14.ps1 reopen "我的爬楼车" --version v1
.\v14.ps1 improve-control "我的爬楼车"    # 有限轮控制闭环（最多 3 轮，硬瓶颈早停）
.\v14.ps1 status "我的爬楼车"
```

---

## 五、三档 Modelica 生成与安全护栏

### 1. 三档 Modelica 控制代码生成策略
| 构型档位 | 物理组件库 | 控制区段策略 | API 费用 |
|---|---|---|---|
| **固定高置鼻轮三组平面车** | `V13Planar` | 程序确定性固定生成 | 免费（0 API） |
| **纯轮子多体车** | `V13MultiBody` + `V13ControlPrimitives` | 默认由 AI 按用户控制策略生成；支持显式传入 `--free-generic-control` 选用免费通用牵引控制 | 默认收费 / 可选免费 |
| **带摆臂 / 伸缩机构多体车** | `V13MultiBody` + `V13ControlPrimitives` | 物理骨架确定性锁定，仅控制区段由 AI 生成并通过反开环与原语门禁 | 收费 |

### 2. 关键安全护栏
- **统一共享预算**：项目级 `执行授权/共享预算.json` 合并统计设计、纠错、控制生成/重写与自动调参全部开销（默认上限 `US$2.00` / `40` 次请求 / `72` 小时窗口），防止超额与静默扣费；
- **锁定项与后端切换保护**：修改 `@Locked` 项须显式 `--unlock` 或工作台弹窗二次确认；打破 `V13Planar` 对称性时绝不自动切换后端，须显式 `--confirm-backend-switch` 确认；
- **独立数值可信红线**：每轮仿真独立复算轮心穿入（`≤ 1e-7 m`）、轮压入比（`≤ 0.20`）、积分能量残差（`≤ 0.01`）及机构限位穿入（`≤ 2.0 mm`）；
- **控制闭环止损防退步**：`improve-control` 先行力学诊断，遇几何必撞或准静态扭矩硬瓶颈时 **0 轮直接早停**；迭代中按“可信完成 > 可信过阶更多 > 净位移更大且残差更小”保留 `best_round`，绝不退步覆盖基线。

---

## 六、离线自动化单测

全程 **0 API 调用、0 费用**，运行完整 101 项离线单测：

```powershell
python -X utf8 -B -m unittest discover -s tests -v
```

当前结项基线：**`101 / 101 PASS`（0 失败 / 0 错误 / 0 跳过）**。
