# V13 当前状态（单屏热状态）

更新：2026-12-16 · **V13.4 阶段收口（本地提交，未 push）：DeepSeek 调用锁定唯一最新 `DeepSeek-V4.1-Flash-1214`（`deepseek-flash`）、终端对话模式 `v13 chat` 落地、正式空白模板收口为唯一 V2（34 格）并内置 V1 只读兼容；`v13 doctor` 通过，模型/CLI/闭环 16 模块 `256 / 256 PASS` + 模板收口 11 模块 `166 / 166 PASS`**。

## 一、已提交里程碑与近期变更

1. **V13.2 历史封版（本地 tag `v13.2 @ 904072f`，未 push）**：V2 34 格精简模板 + V1/V2 双版本兼容，`434 / 434 PASS`，阶段 3 实测总耗 `US$0.3585 / US$0.50`。
2. **V13.3 实演缺陷收口（本地未 push）**：
   - **确认后验证失败原地派生 `v2` + 未失败前置拦截防扣费**：`design_review.py`、`design_followup.py`；
   - **橡胶轮胎接触刚度/阻尼工程量级提示与审阅预警**：`prompts/规格补全规则.txt`、`design_review.py`、`v13_project_cli.py`；
   - **审阅 Excel 醒目高亮 LLM 补全项与来源统计**：`design_review.py`；
   - **仿真超时强杀首因透传 + 菜单选 `[2]`/`[3]` 自动退出 + `V13Planar` 只读力学诊断**：`design_tool_server.py`、`design_trajectory.py`、`design_runtime.py`、`planar_diagnostics.py`（新增）、`v13_project_cli.py`；
   - **配套单测**：新增 `tests/test_v13_3_review_and_loop.py`（14 项）、`tests/test_v13_3_timeout_and_planar_diagnose.py`（7 项），更新 `tests/test_b560_ux_fixes.py`。
3. **2026-12-16 · DeepSeek 模型调用升级（本地提交 `bec38c1`，未 push）**：
   - 已核对官方 API 文档（`https://api-docs.deepseek.com/zh-cn/`）：`model` 参数仍为 `deepseek-flash`，后端已无缝升级为 **`DeepSeek-V4.1-Flash-1214`**（1M 上下文、384K/`393216` 最大输出、`thinking.type=enabled`、`reasoning_effort=max`，高峰未命中输入 `$0.30` / 输出 `$1.20` 每百万 token，价格不变）；
   - 更新 `model_settings.py`、`design_http.py`、`design_request.py`、`v13_project_cli.py`、`v13.py`、`v13_chat.py` 及测试/文档：`SUPPORTED_MODELS` 仅保留 `deepseek-flash`（`DeepSeek-V4.1-Flash-1214`），彻底移除 `deepseek-v4-pro` 选用与出站授权，仅保留历史已存档回执的只读复开兼容。
4. **2026-12-16 · 规格表清理与唯一 V2 空白模板收口（本地提交，未 push）**：
   - 按用户要求删除 `outputs/V2规格表草案/` 全部旧草案及旧版 V1 空白模板 `outputs/正式规格表/爬楼小车规格表.xlsx`，正式空白模板仅保留最新 V2 [爬楼小车规格表-V2.xlsx](outputs/正式规格表/爬楼小车规格表-V2.xlsx)；
   - 在 `spec_reader.py` 内置历史 V1（46 格）冻结字段口径以保持历史 V1 项目只读兼容，同步更新 `v13.py`（移除 `--v1`）、`design_review.py`、`v13_project_cli.py`、`.gitignore` 及相关单测（11 模块 `166 / 166 PASS` + `v13 doctor` 通过）。

## 二、近期实机验证记录（`deepseek-flash`）

| 项目（V2 34 格新表） | 路径与填表 | 关键验证结果 | API / 纠错 | 费用上界 |
|---|---|---|---:|---:|
| `Asym2_V2复验01`（V13.2） | 24 格填、`μ=0.85` 锁定 → `V13Planar` | 上楼 `44.04 s` + 下楼 `66.27 s`，残差 `1.27×10⁻⁵` | 4 / 2 | `$0.1644` |
| `常规四轮宽裕爬楼_V2极简02`（V13.2） | 12 必填格、0 点 G 列 → `V13MultiBody` | 0 纠错直通，5/5 级 `27.80 s`，残差 `6.58×10⁻⁶` | 2 / 0 | `$0.0599` |
| `导师演示_自演01`（V13.3 自演） | 19 格填、15 格留空（含 5 大物理量）、0 点 G 列 → `V13Planar` | v1 旧规则 `K=1e6/C=1000` 900.75 s 超时 → V13.3 原地派生 v2（`K=1.5e5/C=2200`）→ **`36.22 s` 通关**：上楼 20 级 `45.00 s`、正向镜像下楼 `65.70 s`，残差 `1.519×10⁻⁵`，只读 `diagnose` 精准定位 38.1 Hz 弹跳 | 5 / 2 | `$0.1510` |

## 三、红线与全库验真

- **离线全库回归**：`week11\.venv` 31 模块 **`455 / 455 PASS`**（`0 fail / 0 error / 0 skip`，含全部真实 OMC 探针，`337.42 s`）。
- **历史零回归与红线**：最新 V2 空白模板 SHA-256 `C92CF398F9D612526E9DD8B08282B3DD100843BF51BDCA18D9C53DFBED31AFDB` 1 字节未动（旧 V1 空白表已按用户要求删除，`spec_reader.py` 内置 V1 只读口径兼容历史 46 格项目）；6 份 `modules/*.mo` 与全部历史项目目录零变动。

## 四、下一步计划

- V13.4 当前暂告一段落并已本地封存基线；后续方向待与用户讨论确认。
