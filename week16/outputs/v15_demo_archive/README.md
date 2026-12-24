# V15 离线断网演示归档（M3c 实机脱敏项目）

本目录收录 3 个来自 M3c 受控联网 + 真实 OpenModelica 评测（冻结基线 `104f484`）的真实脱敏项目，支持**零联网、零 API 费用、零磁盘写入**离线回放：

| 归档项目目录 | 题号 / 模式 | 演示亮点 | 版本与结果 | LLM 调用 / 费用 |
| :--- | :--- | :--- | :--- | :--- |
| `T02_nl_constraint_x6` | `T02` / `free_selection` | 自然语言硬约束（X6 六旋翼冗余 + 起飞总重 <= 3.5 kg）：Round 0 一次 PASS（2.3059 kg，等于网格最优 0.00%），对比 0 费用规则基线 FAIL（NL_CONSTRAINT_FAIL） | `v1` (**PASS**) | 1 次 / `US\$0.0273051` |
| `T03_free_selection_repair_v1_to_v2` | `T03` / `free_selection` | 自由选型动态压降陷阱：v1（4S 10寸 X4 @ 13 m/s）静态达标但触发动态欠压 R3 FAIL（v_cell_min=3.2958V < 3.50V）→ 修复第 1 轮跨档升级 v2（6S 18寸 X4 @ 10.5 m/s，5.0390 kg，等于网格最优 0.00%）全绿 PASS；对比纯 LLM 对照组 0/3 误判 | `v1 -> v2` (**PASS**) | 2 次 / `US\$0.0581712` |
| `T06_pure_repair_thrust_sat_v1_to_v2` | `T06` / `repair_only` | 预填 B 区纯修复（锁定巡航速 11.0 m/s）：v1（6S 18寸 X4 + 10Ah）触发纯 R7 动态推力饱和 FAIL（0.9603 < 1.0）→ 修复第 1 轮切 X6 + 换装 6S 22Ah 满足跨单机母线电流接口 v2（11.2328 kg，等于网格最优 0.00%）全绿 PASS；对比纯 LLM 对照组 0/3（2 次 ILLEGAL_INTERFACE） | `v1 -> v2` (**PASS**) | 1 次 / `US\$0.0157071` |

## 一键只读离线回放（零写入）

在 `week16/` 目录下执行（支持断网演示）：

```powershell
# 1. 自由选型动态压降陷阱自主修复翻绿（v1 FAIL -> v2 PASS）
python -X utf8 -B v15.py studio outputs/v15_demo_archive/T03_free_selection_repair_v1_to_v2 --readonly --open

# 2. 预填 B 区纯修复动态推力饱和 + 跨单机接口守护（v1 FAIL -> v2 PASS）
python -X utf8 -B v15.py studio outputs/v15_demo_archive/T06_pure_repair_thrust_sat_v1_to_v2 --readonly --open

# 3. 自然语言硬约束（六旋翼 X6 冗余 + 起飞总重 <= 3.5 kg）
python -X utf8 -B v15.py studio outputs/v15_demo_archive/T02_nl_constraint_x6 --readonly --open
```

> **说明**：各项目下 `versions/v1/` 与 `versions/v2/` 完整留存修复前后快照（含 `model.sysml`、`judge.json`、`flight_profile.svg`、`version_meta.json`），`llm_audit/` 留存脱敏请求/响应正文/Token 用量与预算回执；目录中不包含 `*.sqlite*`、原始仿真 `*.csv`、密钥或个人绝对路径。
