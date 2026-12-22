# V14 开发与体验问题记录（WORKLOG）

## 2026-12-18｜体验前零费用排雷（已完成并回归 95/95 PASS）
- 修复 [v14.ps1](v14.ps1) PowerShell 5.1 默认 GBK 下管道/捕获中文乱码及 `param($ArgsList)` 误拦截 `-a` 等参数。
- 修复 [v14.py](v14.py) 中 `v14 chat --help` / `v14 diagram --help` 未透传子入口帮助的问题。
- 修复 [v14_chat.py](v14_chat.py) 中 Windows 路径反斜杠被 `shlex.split` 吞掉、启动选编号重复打印菜单、未就绪菜单项/端口冲突抛未捕获 Traceback 退出会话等问题。
- 优化 [v14_core/v14_pipeline.py](v14_core/v14_pipeline.py) 菜单标题（复用既有控制不再误标 `AI 写控制`）与已派生版本状态文案（`确认=已派生(vN)`）。
- 更新 [studio_assets/studio.js](studio_assets/studio.js) 预算未授权提示为 `执行授权/共享预算.json`。
- 新增离线回归单测 [tests/test_preflight_entry_and_chat.py](tests/test_preflight_entry_and_chat.py)。

## 2026-12-21｜用户真人全流程体验（`test-v14`）问题记录

### 体验问题 #1（已修复，回归 100/100 PASS）
- **现象**：`v14 chat` 每次刷新默认铺出完整 20 项菜单（含十多项 `（当前未就绪）`），视觉干扰大，不易一眼看出下一步要输入什么；`离线预览与锁定值冲突检查` 等文案偏内部术语，底部输入提示未直接说明当前推荐步的按键动作。
- **处理**：
  1. 在 [v14_chat.py](v14_chat.py) 中实现默认分阶段精简菜单（`_STAGE_CORE_KEYS` + `_visible_menu_actions()`），仅展示当前阶段真正可操作的核心项并隐藏 `（当前未就绪）` 后续步骤，底部显示折叠计数并支持输入 `all` / `a` 随时展开/收起完整菜单，编号输入精准映射当前可见项；
  2. 在 [v14_core/v14_pipeline.py](v14_core/v14_pipeline.py) 中将菜单文案改为通俗中文并保留括号内命令名（如 `发给 AI 前本地打包与冲突体检（preview）`），同时收紧未就绪动作的可用性判断；
  3. 在 [v14_chat.py](v14_chat.py) 中新增动态底部输入提示符 `render_prompt()`：免费推荐步直接提示 `直接按 [回车] 执行「<动作名>（免费）」`，收费推荐步提示 `输入 1 并输入 yes 确认执行「<动作名>（收费）」（直接回车不会扣费）`。

### 体验问题 #2（已即时修复，回归 33/33 PASS；已纳入 100/100 全库回归）
- **现象**：`test-v14` 完成 AI 设计后执行 `build-sysml` 报 `needs_confirmation`（`信号2不足：安装位置中缺少可解析的 x 坐标`），原因是 AI 输出了括号坐标元组 `相对整车质心(+220,0) mm` / `(−230,0) mm` / `(+540,+70.5) mm`，而 [v14_sysml/builder.py](v14_sysml/builder.py) 原正则仅匹配 `x=+...` 与 `相对质心+a/+b`；同时 `_PAIR_EQUIV_TEXT_RE` 未匹配阿拉伯数字 `左右各1`。
- **处理**：已即时扩展 `_parse_xy_from_location()` 与 `_PAIR_EQUIV_TEXT_RE` 并补齐单测，实测 `test-v14` 真实草案 `build_from_design` + 四视图五项几何硬检查一次全绿（零额外 API 费用）。

### 体验问题 #3（已修复，回归 100/100 PASS）
- **现象**：`build-sysml`（以及 `design` 自动出图）完成后在 `v14 chat` / CLI 中只吐出原始 JSON 并立刻被 20 行菜单顶走，既没有醒目提示“出图已完成”，也没有给出看图命令说明，导致用户不知道图已经出完、也不知道在哪看图。
- **处理**：
  1. 在 [v14_core/v14_review_sync.py](v14_core/v14_review_sync.py) 新增共享提示函数 `format_diagram_ready_notice()`，统一接入 [v14_chat.py](v14_chat.py)（`build-sysml` 与 `design` 自动出图）、[v14.py](v14.py)（`cmd_build_sysml`，并保留 `--json` 选项）、[v14_core/v14_project_base.py](v14_core/v14_project_base.py)（`run_design_cli`）和 [v14_core/design_followup.py](v14_core/design_followup.py)（`repair_design`），出图成功时输出醒目中文提示 **「出图已完成（四视图几何检查通过）」** 并完整列出三种看图方式（chat 内 `studio` / `http://127.0.0.1:8765` / `studio --open`、命令行 `.\v14.ps1 studio "<项目名>" --open`、静态离线图纸 `preview.html` / `diagram.drawio` / `views/*.svg`）；
  2. 在 [v14_chat.py](v14_chat.py) 中新增 `studio --open` 参数解析（`_parse_studio_chat_args()`）与 `webbrowser.open()` 浏览器自动打开支持；
  3. 在 [v14_core/v14_pipeline.py](v14_core/v14_pipeline.py) 与 [v14_chat.py](v14_chat.py) 中于审阅/确认前阶段将「打开工作台看图与受控改数（studio · 建议确认前先看图）」固定排在 `#2` 显眼位置，并附加看图提醒，避免未看图直接跳过确认。

### 体验问题 #4（已即时修复；已纳入 100/100 全库回归）
- **现象**：`test-v14`（首例由 AI 实时设计走全链路的 `V13Planar` 平面车）在 `generate` 阶段报 `无法核对组件装配：'firstRiserX'`。原因是 AI 把 20 级上下楼路线锚点写在 `字段清单`（`起点、平台与出口`、`特殊台阶说明`）与 `完成判据` 中，未在 `入模数值参数` 中重复，`builder.py` 未做回退提取导致 `model.sysml` 缺少 `firstRiserX / landingRun / lastRise19 / lastRise20 / gap19 / gap20 / downEntryX / upExitX / downExitX`。
- **处理**：在 [v14_sysml/builder.py](v14_sysml/builder.py) 中新增 `_extract_planar_route_anchors()`，当 `V13Planar` 缺失路线/出口锚点时确定性从 `字段清单`、`完成判据` 及可选 `manifest` 提取并写入 `Environment` 与 `R_MISSION`。

### 2026-12-21｜全库零费用离线回归验证
- 新增 3 项交互体验离线单测至 [tests/test_preflight_entry_and_chat.py](tests/test_preflight_entry_and_chat.py)（覆盖默认精简菜单、`all`/`a` 切换、通俗文案、动态提示符、审阅/确认前工作台置顶、出图完成中文提示与看图命令展示、`studio --open` 参数解析与浏览器调用）。
- 在沙箱内运行全库单测 `D:\tools\python\python.exe -X utf8 -B -m unittest discover -s d:\mbse\week15\tests -v`：**100/100 PASS（0 失败 / 0 错误 / 0 跳过，耗时 204.422s）**，全程 0 DeepSeek API 调用、0 费用，既有项目与 `week14` 零改动。

## 2026-12-22｜用户复测（`test-12-22`）暴露问题即时修复与全流程进度/完成提示补齐（回归 101/101 PASS）
- **体验问题 #5（`V13Planar` 出口锚点漏提与入口误占，已修复）**：
  - `test-12-22` 中 AI 在「上楼完成」写 `x>7.56 m`、在「整路离场完成」写 `x_w−r_g>15.18 m`，而「下楼入口确认」写 `x=9.34 m`，导致 [v14_sysml/builder.py](v14_sysml/builder.py) 原正则漏提 `upExitX` 且错将 `downEntryX=9.34` 赋给 `downExitX`；[v14_sysml/sync_engine.py](v14_sysml/sync_engine.py) 未前置拦截缺失锚点导致 `omc-run` 才报错。
  - 已扩展 `_extract_planar_route_anchors()` 支持 `x>`/`x>=`/`x_w-r_g>`、排除「入口/逐级」阶段、优先采信草案正文防旧 `manifest.json` 污染，并在 `sync_engine.py` 前置校验 `lastRiserX < upExitX < downEntryX < downExitX`。用户在 `test-12-22` 零额外 API 费用经 `build-sysml → sync(v2) → omc-run` 跑通 20 级上下楼（`v2* · PASS · 完成`，上楼 44.79 s / 下楼 66.28 s，仅 1 次 API 调用 US$0.0611）。
- **体验问题 #6（报错缺少修复入口 & 全流程缺“正在做什么/完成了什么”提示，已修复）**：
  - 在 [v14_chat.py](v14_chat.py) 中新增统一「建议修复入口」（覆盖异常与结构化 `FAIL`/`physics_validation_failed` 返回）；
  - 为 `v14 chat` 全部动作补齐执行前 `>>> 正在执行：...` 实时提示与完成后 `================ <步骤>已完成（...） ================` 横幅（覆盖读表、体检打包、授权、出图、审阅、确认、代码生成、同步、本地仿真与验证、诊断/追问/复开/闭环）；
  - 在 `verified_pass` 完成态菜单与提示符中明确标示 **「已完成全部主流程与仿真验证，无须继续推进」** 及后续可选编号，消除回车重复看报告被误解为卡住的困惑。
- **全库单测回归**：`D:\tools\python\python.exe -X utf8 -B -m unittest discover -s d:\mbse\week15\tests -v`：**101/101 PASS（0 失败 / 0 错误 / 0 跳过，耗时 217.029s）**。

## 2026-12-22｜V14 正式结项、隐私脱敏核查与安全发布准备
- 补齐结项与仓库必需文件：新增 [.gitignore](.gitignore)（屏蔽 `projects/`、`results/`、`m0-probe/`、`*.sqlite*`、`*.csv`、`*.log`、`.env*` 与临时运行目录，仅放行运行与单测必需的只读 V2 模板、样例表与 `outputs/m1-golden/`）、[requirements.txt](requirements.txt)、[README.md](README.md) 与 [V14结项总结.md](V14结项总结.md)。
- 确认全程 **0 DeepSeek API 调用、0 费用**，`week14` 及所有历史结项目录 100% 只读未改动，提交范围严格限定于 `week15/` 内文件。
- 完成全库离线单测终验：**101/101 PASS（0 失败 / 0 错误 / 0 跳过，耗时 204.442 s）**；全量拟提交文件（165 个文件，约 8.61 MB）完成密钥/隐私/个人路径/大文件扫描，命中数均为 0，准备提交推送至远端 `origin/master`。



