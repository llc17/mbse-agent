"""首次规格补全和整车设计的出站约定与离线读回检查。"""

from decimal import Decimal, InvalidOperation
import math
import re

if __package__:
    from .design_feedback import wheel_feedback
    from .multibody_schema import (
        STRUCTURED_KEYS,
        SYSML_AUTHORITATIVE_TAG,
        is_explicit_flat_terrain,
        is_sysml_authoritative_row,
        table_step_count,
        terrain_variable_step_range,
        total_structured_wheel_inertia,
        validate_structured_model_params,
    )
else:
    from design_feedback import wheel_feedback
    from multibody_schema import (
        STRUCTURED_KEYS,
        SYSML_AUTHORITATIVE_TAG,
        is_explicit_flat_terrain,
        is_sysml_authoritative_row,
        table_step_count,
        terrain_variable_step_range,
        total_structured_wheel_inertia,
        validate_structured_model_params,
    )

FIELD_KEYS = {
    "sheet": "填写页", "row": "行", "field": "B 字段", "requirement": "适用条件",
    "unit": "模板单位或口径", "option": "C 所选口径", "value": "D 用户原值",
    "state": "G 用户状态", "source": "I 本次依据", "usage": "J 用途",
}

REPLY_FORMAT = """
根据本次任务和规格表，先核对规格，再形成供用户审阅的整车设计候选。表格与任务原文是用户数据。
已有设计照录，只对用户已委派且有依据的部分提出候选。若约束相冲突，在需澄清事项中列出两处原文、
位置及影响。只使用本次消息中的材料，不把待核实物量、示例或假设写成用户事实。以紧凑 JSON
对象返回下列内容，不输出 Markdown 或正式模型源码。各字段和设计条目使用简明、可定位的依据。
请精简内部推理，完成关键物理与口径核算后直接输出，避免冗长重复验算导致思考过长或截断；严格遵守 JSON 语法与转义规范，禁止在 JSON 字符串值内出现未转义英文双引号 `"`（中文引号请使用「」或“”）。

顶层键及填写方式
- 任务摘要：非空文字，概括要完成的任务、已知初态和工况。
- 业务时限：独立的顶层字符串键，据任务原文填写；未给则严格填 "未指定"（仿真观察窗不能替代业务时限）。
- 最低速度：独立的顶层字符串键，据任务原文填写；未给则严格填 "未指定"（控制目标速度不能替代最低速度）。
- 字段清单（或推荐使用的紧凑替代键 逐行引用）：对应规格填写.xlsx 的各行。每项给出填写页、行、字段名、
  用户原值、候选值、单位、来源类别、依据与假设、用途、待核影响。页、行、字段名按出站表定位，用户原值
  保持原始 JSON 类型和值，保留零值，原为空写 null。已有值按原口径保留，单位或文字口径写清楚，复合项按
  分量注明单位和依据。
  为避免长文本手抄偏差，**推荐**改用顶层键 `逐行引用`（数组，不可与 `字段清单` 同时出现），每项为 7 元数组
  `[行序, 来源类别, 候选值, 单位, 依据与假设, 用途, 待核影响]`（行序从 1 起按出站表顺序对应）；对所有
  「用户已给」「用户锁定」行，候选值优先使用 `"@D"`（原样引用用户原值），单位**必须**填 `"@U"` 原样保留原单位/口径
  （口径补充写进同行 `依据与假设`，勿将模板单位改写为 `级/每程` 等新斜杠单位）；若出站行已有非空依据/用途则可用
  `"@I"`（或 `"@I；补充说明"`）与 `"@J"`。
  特别注意：当「控制与验证!D7」已有用户原值（如纯文字控制策略描述）时，该行 `候选值` 必须填 `"@D"` 原样保留
  （不要改写原值文本），可复算控制律表达式（如 `τ=τ额定×clamp((目标−v_rim)/尺度,−1,+1)`）写在同行的
  `依据与假设` 中（以及整车设计.驱动与工作方式中）。
  来源类别严格使用“用户给定”“用户约束”“AI 选值”“AI 推算”“待核”“不适用”或“未指定”（注意“AI 选值”
  “AI 推算”中间带半角空格）。严格按原表 G 列状态映射：原表状态为「用户已给」或「用户锁定」时，来源类别均严格填
  `"用户给定"`（不得将「用户锁定」填为 `"用户约束"`）；仅「仅有尺寸限制」填 `"用户约束"`；「已有待核」填 `"待核"`；
  「不适用」填 `"不适用"`；「委派 AI」填 `"AI 选值"` 或 `"AI 推算"`。对显式「委派 AI」或非红线留空的动力学、布置、驱动、接触或仿真设置项，允许按
  标准工程近似给出可进入第一版仿真的初设候选（AI 选值/AI 推算），写清原始量、方法与假设，并在依据与适用
  条件与未知中醒目标注「初设近似，待实物核实」；待核实物量保留原值，候选值写 null 并说明待核影响。无关的
  空栏可写“未指定”或“不适用”，候选值及无内容的说明写 null。用途按当前任务说明，输入已注明用途时予以保留。
- 需澄清事项：数组，每项给出事项、影响。仅列出真正阻断本次建模、受力计算或任务判定的缺口、冲突
  或待定假设，并写明需要用户给出的信息或决定；无阻断项时必须写 []（非空会阻断进入审阅）。
  纯平地工况（原表 `连续台阶数=0`）豁免台阶高度与踏步深度必澄清，不得因无级高/踏深阻断审阅。
  若有阻断，保留已有的设计草案和缺口，勿编造内容。
- 适用条件与未知：数组，每项给出事项、影响、适用条件。不阻断当前工况建模与仿真的实物待核量，
  或仅限制结果外推范围的未知项，只放在本表，不要放入需澄清事项。有任一待核字段时须在上述两表
  之一说明其影响，无事项用 []。
- 整车设计：对象，包含下列六个数组。编号为唯一文字标识，部件、连接的编号不重复；引用编号时
  依照下列关系。按本车构型和任务填写，只给本次仿真所需的详细程度。
  - 部件：每项给出编号、名称、数量（正整数 JSON 数值，如 1 或 2，不要写成带单位字符串）、
    安装位置、依据。明确载荷的位置及哪些部件可合并等效。
  - 连接：每项给出编号（建议 ASCII 标识如 J1/J2/J3）、端点（两个不同的部件编号数组，如 ["P1","P2"]）、
    端点端口（长度恰为 2 的 ASCII 端口名数组，依次对应两端部件的连接端口，如 ["noseMount","hub"]，
    仅含字母数字下划线且以字母开头）、关节类型（如转动副/摆臂转动副/伸缩移动副/刚性连接）、
    转轴与自由度（如绕横向 y 轴 1 个转动自由度）、驱动与反作用（说明是否驱动及反作用力矩落点）、
    连接与运动、安装与限位、依据。写清固定或可动关系；可动时交代转轴或自由度和必要的行程、限位。
  - 空间布置：每项给出涉及部件（部件编号数组）、基准、位置与范围、依据。给出必要的相对位置、
    尺寸与单位、相关姿态下的运动范围和已知外廓约束；无关的尺寸无需估算。
  - 质量与惯量：每项给出涉及部件（部件编号数组）、计重口径、质量与质心惯量、依据。说清整车
    与载荷的计重口径，解释本次所需的质心基准、关键惯量的部件及转轴、估算方法和有效工况。
  - 驱动与工作方式：每项给出任务阶段、作用对象（非空数组，仅填写已在 `部件`（如 `P1`）或 `连接`（如 `J1`）中定义的编号，禁止填写“地形”“仿真”“整车”等非编号泛称）、动作与条件、依据。
    说明从规定初态起步并通过各段的工作方式、制动和主动机构在适用时的动作条件与能力；若任务
    给定正向绝对轮缘速度比例限幅反馈，请写出可复算表达式
    τ=τ额定×clamp((目标数值−v_rim)/误差尺度数值,−1,+1)（欠速正扭矩、超速负扭矩，勿将欠速一律写成满额）。
  - 仿真表达：每项给出对象（非空数组，仅填写已在 `部件`（如 `P1`）或 `连接`（如 `J1`）中定义的编号，禁止填写“地形”“仿真”“整车”等非编号泛称）、模型表达、设计或近似、依据。说清设计决定
    和采用的接触、等效、控制近似，说明建模选择及适用条件。
- 入模数值参数（可选顶层对象，推荐在可定量建模时填写）：以 SI 有限 JSON 数值给出直接用于仿真映射的
  关键标量，便于审阅核对且与字段清单一致。可含：
  `俯仰惯量口径`（枚举，仅允许 `"轮组锁定"` 或 `"不含轮组自转"`；当表内 D23「整车俯仰转动惯量」已按 `轮组锁定` 给出时，优先直接填 `"俯仰惯量口径": "轮组锁定"` 且 `pitchInertia` 填原值 D23）、`bodyMass`(kg)、
  `pitchInertia`(kg·m²，与字段清单同口径或按口径折算等价；或直接给 `lockedPitchInertia`)、`radiusMain`(m)、`radiusNose`(m)、
  `axleXNose`/`axleZNose`/`axleXFront`/`axleZFront`/`axleXRear`/`axleZRear`（**相对整车质心坐标**，单位 m，向前 +x、向上 +z，绝非离地绝对高度；主轴与质心同高时写 0，离地高度单独写入 `initialBodyZ`）、
  `wheelInertiaNose`/`wheelInertiaMain`(kg·m²，每组含左右轮；前后主轮惯量对称时共用 `wheelInertiaMain`，仅在不对称时再另列 `wheelInertiaRear`)、
  `torqueLimitMain`/`torqueLimitNose`(N·m/组；若辅助轮/鼻轮为纯从动轮，`torqueLimitNose` 可填 `0` 或省略，以结构化 `轮组[].driven` 为准)、`speedTarget`/`speedScale`(m/s)、
  `contactK`(N/m)、`contactC`(N·s/m)、`frictionMu`(无量纲)、`slipScale`(m/s，未指定可填 0.01)、
  `gravity`(m/s²)、`bodyDamping`(N·s/m，无附加阻尼填 0)、`pitchDamping`(N·m·s/rad，无附加阻尼填 0)、
  `initialBodyX`/`initialBodyZ`(m，可选 `initialPitch`/`initialPitchDeg`)、`stepCount`(整数)、`stepRise`/`stepRun`(m)、
  `stop_time_s`/`output_interval_s`/`max_step_s`(s)、`tolerance`(无量纲)、`求解器`(如 `"DASSL"`)。
  对于非三轮固定轴构型、带伸缩/摆臂等活动机构，或单向/非对称/变阶楼梯，推荐在 `入模数值参数` 内新增三个可选中文结构化栏目
  （与上述旧平铺标量 100% 兼容）：
  - `轮组`（非空数组，至少 1 组同轴轮组）：每项含 `id`（必填合法 Modelica 标识符，匹配 `^[A-Za-z_][A-Za-z0-9_]*$`，全局唯一且禁用 `world`/`chassis`/`ledger`/`time`/`model`/`parameter`/`Real`/`Integer`/`Boolean` 等保留字；中文名写 `名称`）、`部件编号`（V14 必填，对应 `整车设计.部件` 中唯一编号）、`每轮额定扭矩`（V14 必填，单轮额定扭矩 N·m/轮，从动轮填 `0`；主动轮须与 `torqueLimit = 每轮额定扭矩 × 部件数量` 一致）、`挂载点`（`"车架"`/`"chassis"` 或机构 `id`）、`dx`/`dz`（m，车架挂载必填，机构末端可省默认 0）、`radius`(m)、`wheelInertia`(kg·m²)、可选 `driven`(默认 true)/`torqueLimit`(主动轮推荐填正值 N·m/组；主动辅助轮/鼻轮须显式提供局部 `torqueLimit` 或顶层正数 `torqueLimitNose`/`torqueLimitAux`，绝不静默继承 `torqueLimitMain`)/`wheelMass`(默认 1.0 kg)/`bearingDamping`/`initialRelOmega` 及局部接触覆盖。
  - `机构`（可选数组，固定轮构型可省或 `[]`）：每项含合法英文 `id`、可选中文 `名称`、`类型`（`"直线伸缩"` 或 `"转动摆臂"`）、`挂载点`（`"车架"`/`"chassis"` 或另一机构 `id`，支持串联且严禁环路）、`dx`/`dz`（车架挂载必填，串联可省默认 0）、可选 `控制模式`（`"位置伺服"` 默认或 `"直驱"`）与可选一句话 `动作策略`（直接展示于审阅）；`直线伸缩` 必填 `sMin`/`sMax`/`maxForce`/`maxSpeed`，可选 `axisX=0`/`axisZ=-1`/`sInit=0`/`sliderMass=1.5` 等；`转动摆臂` 必填 `armDx`/`phiMinDeg`/`phiMaxDeg`/`maxTorque`/`maxOmega`，可选 `armDz=0`/`phiInitDeg=0`/`armMass=2.0` 等（`armDx` 与 `armDz` 不能同时为 0）；底层伺服/限位/阻尼小参均可省略以沿用元件库安全默认值。
  - `地形`（可选对象，按 `类型` 严格填写下列精确键名；等阶工况若与顶层旧标量 `stepCount`/`stepRise`/`stepRun` 同写须保持一致；不等阶/变阶工况推荐省略顶层 `stepRise`/`stepRun`、仅在 `地形` 填写 `rises`/`drops`/`gaps`，若同时给出顶层标称 `stepRise`/`stepRun` 须落在对应变阶数组 `[min, max]` 区间内或与表内标称值一致）：
    · `"纯上"`：必填 `firstRiserX` + (`stepCount`, `stepRise`, `stepRun`) 或 (`rises`, `gaps`，其中 `len(rises)>=1`, `len(gaps)==len(rises)-1`)；
    · `"纯下"`：必填 `firstDropX` + (`stepCount`, `stepDrop`, `stepRun`) 或 (`drops`, `gaps`)（起点高台高 `sum(drops)`，终点沿 `+x` 无限平地 `z=0`）；
    · `"双向对称"`：必填 `firstRiserX`, `landingRun`(>0) + (`stepCount`, `stepRise`, `stepRun`) 或 (`rises`, `gaps`)；
    · `"双向非对称"`：必填 `firstRiserX`, `landingRun`(>0), `upRises`, `upGaps`, `downDrops`, `downGaps`；
    · `"自定义折线"`：必填 `faces`（严格递增有限数组）, `levels`（`len==len(faces)+1`）；
    · `"平地"`：可选 `z`（默认 `0.0` m），与 `{"类型": "自定义折线", "faces": [], "levels": [0.0]}` 等价；纯平地工况（`连续台阶数=0`）应输出 `地形: {"类型": "自定义折线", "faces": [], "levels": [0.0]}`（或 `{"类型": "平地"}`）并省略顶层 `stepCount`/`stepRise`/`stepRun`。
  - 质量、惯量、键名与初态红线：`bodyMass` 始终代表**整车总质量（含载荷与全部轮组、机构；当表内「已知车辆质量」单位为「空车」口径时，须叠加「任务载荷质量」）**，须严格大于子体质量之和（自动扣减得车架净重并反算车架质心偏置补偿 `cmX`/`cmZ`）；整车俯仰惯量扣除轮自转、子体平行轴 m·r²、机构自惯量及车架质心补偿项后须严格为正；`轮组`/`机构`/`地形` 严格校验冻结键名，严禁使用未定义别名（如 `wheel_mass`/`phiInit`/`startX`）；初始姿态下任一轮底不得深埋地下超过 20% 半径，且全车最低轮离地悬高不得超过 0.20 m。
- 完成判据：数组，每项给出任务阶段、判据、观测编号（所需观测的编号数组）、依据。按用户的
  完成条件写成能用仿真变量判读的要求，保留原阈值和单位，勿自行补设业务条件。
- 所需观测：数组，每项给出唯一编号、变量、对象（非空字符串，不是数组，可指部件、连接或任务环境）、
  单位或口径。写清变量代表的量，能据此核对完成判据。
"""

FIELD_SOURCES = ("用户给定", "用户约束", "AI 选值", "AI 推算", "待核", "不适用", "未指定")
_FIELD_SOURCES = set(FIELD_SOURCES)
_SOURCE_ALIASES = {
    "AI选值": "AI 选值",
    "AI推算": "AI 推算",
}

INERTIA_BASES = ("轮组锁定", "不含轮组自转")

STEP_COUNT_UNITS = (
    "级", "级/方向", "级/向", "级/每程", "级/单程", "级/程", "级/单向", "级/每方向", "级/段",
)

MODEL_PARAM_SPEC = {
    "bodyMass": ("positive", "kg"),
    "pitchInertia": ("positive", "kg·m²"),
    "lockedPitchInertia": ("positive", "kg·m²"),
    "radiusMain": ("positive", "m"),
    "radiusNose": ("positive", "m"),
    "axleXNose": ("finite", "m"),
    "axleZNose": ("finite", "m"),
    "axleXFront": ("finite", "m"),
    "axleZFront": ("finite", "m"),
    "axleXRear": ("finite", "m"),
    "axleZRear": ("finite", "m"),
    "wheelInertiaNose": ("positive", "kg·m²"),
    "wheelInertiaMain": ("positive", "kg·m²"),
    "wheelInertiaRear": ("positive", "kg·m²"),
    "torqueLimitMain": ("positive", "N·m/组"),
    "torqueLimitNose": ("nonnegative", "N·m/组"),
    "torqueLimitAux": ("nonnegative", "N·m/组"),
    "speedTarget": ("positive", "m/s"),
    "speedScale": ("positive", "m/s"),
    "contactK": ("positive", "N/m"),
    "contactC": ("nonnegative", "N·s/m"),
    "frictionMu": ("nonnegative", "1"),
    "slipScale": ("positive", "m/s"),
    "gravity": ("positive", "m/s²"),
    "bodyDamping": ("nonnegative", "N·s/m"),
    "pitchDamping": ("nonnegative", "N·m·s/rad"),
    "initialBodyX": ("finite", "m"),
    "initialBodyZ": ("nonnegative", "m"),
    "initialPitch": ("finite", "rad"),
    "initialPitchDeg": ("finite", "°"),
    "stepCount": ("int_nonnegative", "级"),
    "stepRise": ("positive", "m"),
    "stepRun": ("positive", "m"),
    "lastRise19": ("positive", "m"),
    "lastRise20": ("positive", "m"),
    "gap19": ("positive", "m"),
    "gap20": ("positive", "m"),
    "firstRiserX": ("finite", "m"),
    "lastRiserX": ("finite", "m"),
    "topLanding": ("positive", "m"),
    "downEntryX": ("finite", "m"),
    "upExitX": ("finite", "m"),
    "downExitX": ("finite", "m"),
    "stop_time_s": ("positive", "s"),
    "output_interval_s": ("positive", "s"),
    "max_step_s": ("positive", "s"),
    "tolerance": ("positive", "1"),
}

_SCALAR_CROSS_CHECKS = (
    ("bodyMass", "已知车辆质量", {"kg": Decimal("1"), "g": Decimal("0.001")}),
    ("radiusMain", "主轮外径", {"m": Decimal("0.5"), "cm": Decimal("0.005"), "mm": Decimal("0.0005")}),
    ("radiusNose", "辅助轮外径", {"m": Decimal("0.5"), "cm": Decimal("0.005"), "mm": Decimal("0.0005")}),
    ("torqueLimitMain", "主驱动额定扭矩", {"N·m/轮": Decimal("2"), "N·m/组": Decimal("1")}),
    ("frictionMu", "轮地摩擦系数", {"1": Decimal("1"), "无量纲": Decimal("1"), "": Decimal("1")}),
    ("stepCount", "连续台阶数", dict.fromkeys(STEP_COUNT_UNITS, Decimal("1"))),
    ("stepRise", "台阶高度", {"m": Decimal("1"), "cm": Decimal("0.01"), "mm": Decimal("0.001")}),
    ("stepRun", "踏步深度", {"m": Decimal("1"), "cm": Decimal("0.01"), "mm": Decimal("0.001")}),
)

_EMPTY_TEXT = {
    "未知", "不详", "待定", "待核", "待补", "待确认", "未给", "未提供", "未指定",
    "不适用", "无", "同上", "见上", "-", "—", "n/a", "null",
}

_NA_EXPLANATORY_TOKENS = frozenset({
    "不适用", "无", "无限制", "无要求", "无需", "不涉及", "不考虑", "略",
    "-", "—", "--", "n/a", "na", "none", "null", "未指定",
})
_NA_EXPLANATORY_KEYWORDS = (
    "不适用", "未指定", "未给定", "未设置", "不考虑", "不涉及", "无需", "无要求", "无限制", "无额外",
    "仅考虑", "不建", "无此", "除外", "忽略", "暂不", "不评估", "未启用", "不计", "跳过",
)

_DESIGN = {
    "部件": "编号 名称 安装位置 依据",
    "连接": "编号 连接与运动 安装与限位 依据",
    "空间布置": "基准 位置与范围 依据",
    "质量与惯量": "计重口径 质量与质心惯量 依据",
    "驱动与工作方式": "任务阶段 动作与条件 依据",
    "仿真表达": "模型表达 设计或近似 依据",
}

_UNIT_SCALES = {
    "m": ("长度", Decimal("1")),
    "cm": ("长度", Decimal("0.01")),
    "mm": ("长度", Decimal("0.001")),
    "kg": ("质量", Decimal("1")),
    "g": ("质量", Decimal("0.001")),
}
_COMPATIBLE_UNITS = {
    **{unit: set(STEP_COUNT_UNITS) for unit in STEP_COUNT_UNITS},
    "无量纲": {"无量纲", "1"},
    "1": {"无量纲", "1"},
}

_TEXT_LOSSLESS_MAP = str.maketrans({
    "−": "-", "－": "-", "–": "-", "—": "-",
    "：": ":", "；": ";", "，": ",",
    "（": "(", "）": ")", "［": "[", "］": "]",
    "＝": "=", "＋": "+", "⋅": "·",
})


def normalize_source(value):
    """归一化来源类别的空白写法（如 'AI选值' -> 'AI 选值'），保留其余值以便精确报错。"""
    if not isinstance(value, str):
        return value
    cleaned = re.sub(r"\s+", " ", value.strip())
    if cleaned in _FIELD_SOURCES:
        return cleaned
    compact = re.sub(r"\s+", "", cleaned)
    if compact in _SOURCE_ALIASES:
        return _SOURCE_ALIASES[compact]
    return cleaned


_normalize_source = normalize_source


_UNIT_DOT_MAP = str.maketrans({
    "⋅": "·",
    "∙": "·",
    "•": "·",
    "・": "·",
    "‧": "·",
})


def _split_top_level_note_dot(text: str) -> tuple[str, str] | None:
    """在括号外顶层拆分单位与口径说明分隔中点（允许两侧 0 个或多个空白），保留 N·m/轮、kg·m² 等复合 SI 单位内部乘号。"""
    depth = 0
    for idx, ch in enumerate(text):
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        elif ch == "·" and depth == 0:
            left = text[:idx]
            right = text[idx + 1:]
            right_stripped = right.lstrip()
            has_space = bool((left and left[-1].isspace()) or (right and right[0].isspace()))
            starts_note = bool(right_stripped) and not (
                right_stripped[0].isascii() and right_stripped[0].isalpha()
            )
            if left.strip() and right_stripped and (has_space or starts_note):
                return left, right
    return None


def _split_top_level_semicolon(text: str) -> tuple[str, str] | None:
    depth = 0
    for idx, ch in enumerate(text):
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        elif ch in "；;" and depth == 0:
            return text[:idx], text[idx + 1:]
    return None


def parse_unit_base_and_note(unit: str) -> tuple[str, str]:
    """剥离单位尾部中点说明（允许两侧 0 个或多个空白）、分号补充说明或括号补充说明，返回 (基础单位, 补充说明)。"""
    text = unit.strip().translate(_UNIT_DOT_MAP)
    notes = []
    split_dot = _split_top_level_note_dot(text)
    if split_dot is not None:
        text = split_dot[0].strip()
        if split_dot[1].strip():
            notes.append(split_dot[1].strip())
    # 剥离顶层首个中英文分号后的补充说明，如 `kg；口径为含本次载荷`、`N·m/轮；前/后主组各40 N·m/组`
    split_semi = _split_top_level_semicolon(text)
    if split_semi is not None and split_semi[0].strip():
        text = split_semi[0].strip()
        if split_semi[1].strip():
            notes.append(split_semi[1].strip())
    # 剥离尾部的成对中英文括号说明，如 `kg（含本次载荷）`、`N·m/轮（二维前/后主组各40 N·m/组）`
    while True:
        matched = re.match(r"^(?P<head>.+?)\s*[（(](?P<note>[^（）()]*)[）)]\s*$", text)
        if not matched:
            break
        text = matched["head"].strip()
        if matched["note"].strip():
            notes.append(matched["note"].strip())
    base = text.removesuffix(" 或文字").strip()
    return base, "；".join(notes)


def _normalize_text_lossless(text: str) -> str:
    """仅做无损标点全半角、连字符与空白归一化；严禁任何语义改写。"""
    norm = text.strip().translate(_TEXT_LOSSLESS_MAP)
    norm = re.sub(r"\s+", " ", norm)
    # 去除标点/运算符两侧与中文字符相邻处的纯排版空格
    norm = re.sub(r"\s*([:;,()\[\]+=。、])\s*", r"\1", norm)
    norm = re.sub(r"(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])", "", norm)
    norm = re.sub(r"\s*-\s*", "-", norm)
    return norm


def _unit_scope_conflict(exp_base: str, exp_note: str, got_base: str, got_note: str) -> bool:
    """拦截危险的物理口径冲突（如含本次载荷 vs 空车、N·m/轮 vs N·m/组）。"""
    def _is_loaded(note: str) -> bool:
        return bool(re.search(r"(?<!不)含(?:本次)?载荷|总(?:动态)?质量", note))

    def _is_empty(note: str) -> bool:
        return bool(re.search(r"(?<!非)(?<!不是)(?:空车|净重)|不含(?:本次)?载荷", note))

    if _is_loaded(exp_note) and _is_empty(got_note):
        return True
    if _is_empty(exp_note) and _is_loaded(got_note):
        return True
    if exp_base in ("N·m/轮", "N·m/组") and got_base in ("N·m/轮", "N·m/组") and exp_base != got_base:
        return True
    return False


def _is_finite_number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _concrete(value):
    return _text(value) and value.strip().lower() not in _EMPTY_TEXT


def _check_text(row, keys, path, missing):
    for key in keys.split():
        if not _concrete(row.get(key)):
            missing.append(f"{path}.{key}缺少具体内容")


def _rows(record, key, path, missing, *, optional=False):
    rows = record.get(key)
    if not isinstance(rows, list) or (not rows and not optional):
        missing.append(f"{path}缺少条目" if not optional else f"{path}须为数组")
        return
    for index, row in enumerate(rows, 1):
        item = f"{path}[{index}]"
        if not isinstance(row, dict):
            missing.append(f"{item}须为对象")
        else:
            yield row, item


def _ids(rows, missing):
    identifiers = set()
    for row, path in rows:
        identifier = row.get("编号")
        if not _concrete(identifier):
            continue
        if identifier in identifiers:
            missing.append(f"{path}.编号重复（{identifier}）")
        identifiers.add(identifier)
    return identifiers


def _references(row, key, path, allowed, missing, *, pair=False):
    refs = row.get(key)
    if not isinstance(refs, list) or not refs or not all(_concrete(ref) for ref in refs):
        missing.append(f"{path}.{key}缺少有效编号")
        return set()
    identifiers = set(refs)
    if pair and (len(refs) != 2 or len(identifiers) != 2):
        missing.append(f"{path}.{key}须为两个不同的部件编号")
    for identifier in sorted(identifiers - allowed):
        missing.append(f"{path}.{key}引用了不存在的编号（{identifier}）")
    return identifiers & allowed


def _is_safe_na_candidate(candidate, original) -> bool:
    """判断「G=不适用」行上模型填入的候选值是否为可安全归一化为 null 的纯说明性文本。

    严格拒绝数字、布尔、容器或含非原表物理数值的矛盾内容，绝不吞掉真实物理冲突。
    """
    if not isinstance(candidate, str):
        return False
    text = candidate.strip()
    if not text:
        return True
    low = text.lower()
    if low in _NA_EXPLANATORY_TOKENS:
        return True
    if isinstance(original, str) and original.strip():
        norm_orig = _normalize_text_lossless(original)
        norm_cand = _normalize_text_lossless(text)
        if norm_cand == norm_orig or (len(norm_cand) >= 2 and norm_cand in norm_orig and not re.search(r"\d", text)):
            return True
    if not re.search(r"\d", text):
        if any(keyword in text for keyword in _NA_EXPLANATORY_KEYWORDS):
            return True
        if low.startswith(("n/a", "not applicable", "none")):
            return True
    return False


def _normalize_na_field(
    row: dict,
    entry: dict,
    path: str,
    normalizations: list[dict],
    *,
    source: str = "不适用",
    status: str | None = "不适用",
) -> bool:
    """对 G=不适用 或原表留空且模型标为「不适用/未指定」的纯占位/说明性候选值执行可审计宽容归一化（候选值 -> None，保留原说明）。"""
    orig_cand = row.get("候选值")
    original = entry.get(FIELD_KEYS["value"])
    if not _is_safe_na_candidate(orig_cand, original):
        return False
    orig_text = orig_cand.strip()
    row["候选值"] = None
    if orig_text and orig_text.lower() not in _NA_EXPLANATORY_TOKENS:
        existing_basis = row.get("依据与假设")
        existing_str = existing_basis.strip() if isinstance(existing_basis, str) else ""
        if _normalize_text_lossless(orig_text) not in _normalize_text_lossless(existing_str):
            row["依据与假设"] = (
                f"{existing_str}；原模型抄录说明：{orig_text}" if existing_str else f"原说明：{orig_text}"
            )
    note = (
        f"原表 G 列标为「不适用」，已将纯说明性候选值 {orig_cand!r} 自动归一化为 null（原说明已保留，未丢弃信息）。"
        if status == "不适用"
        else f"原表留空且模型标为「{source}」，已将纯占位/说明性候选值 {orig_cand!r} 自动归一化为 null（原说明已保留，未丢弃信息）。"
    )
    normalizations.append({
        "位置": path,
        "字段名": entry.get(FIELD_KEYS["field"]),
        "原候选值": orig_cand,
        "归一化后": None,
        "说明": note,
    })
    return True


def _check_fields(candidate, entries, missing, *, normalize_na=True, normalizations=None):
    sent = {
        (entry[FIELD_KEYS["sheet"]], entry[FIELD_KEYS["row"]], entry[FIELD_KEYS["field"]]): entry
        for entry in entries
    }
    replied = set()
    pending = False
    for row, path in _rows(candidate, "字段清单", "字段清单", missing, optional=not sent):
        page, number, name = row.get("填写页"), row.get("行"), row.get("字段名")
        if not (_text(page) and type(number) is int and _text(name)):
            missing.append(f"{path}缺少有效的填写页、行或字段名")
            continue
        key = (page, number, name)
        location = f"{page}!D{number}「{name}」"
        if key not in sent:
            missing.append(f"{location}与本次出站字段不匹配")
            continue
        if key in replied:
            missing.append(f"{location}在回复中重复")
            continue
        replied.add(key)
        _check_field(
            row, sent[key], location, missing,
            normalize_na=normalize_na, normalizations=normalizations,
        )
        pending = pending or _normalize_source(row.get("来源类别")) == "待核"
    for page, number, name in sent:
        if (page, number, name) not in replied:
            missing.append(f"{page}!D{number}「{name}」缺少字段记录")
    return pending


def _same_scalar(left, right):
    if type(left) in (int, float) and type(right) in (int, float):
        return left == right
    return type(left) is type(right) and left == right


def _check_preserved_value(original, candidate, entry, unit, path, missing):
    """拆清保留值校验中的「数值/文本不符」与「单位/口径不符」两类独立错误。"""
    if type(original) not in (int, float):
        if isinstance(original, str) and isinstance(candidate, str):
            if _normalize_text_lossless(original) != _normalize_text_lossless(candidate):
                missing.append(
                    f"{path}.候选值须保留用户已给或锁定值（文本与原值不一致；建议在逐行引用中使用 \"@D\" 原样引用）"
                )
        elif not _same_scalar(original, candidate):
            missing.append(
                f"{path}.候选值须保留用户已给或锁定值（原值 {original!r}，收到 {candidate!r}；建议使用 \"@D\"）"
            )
        return

    if not _is_finite_number(candidate):
        missing.append(f"{path}.候选值须保留用户已给或锁定值（数值不符：原值 {original!r}，收到 {candidate!r}）")
        return

    expected = entry.get(FIELD_KEYS["option"]) or entry.get(FIELD_KEYS["unit"])
    if not expected:
        if Decimal(str(original)) != Decimal(str(candidate)):
            missing.append(f"{path}.候选值数值与原表不符（原值 {original}，收到 {candidate}）")
        return

    if not isinstance(unit, str) or not unit.strip():
        missing.append(f"{path}.候选值单位缺失或与原表口径不符（期望 {expected!r}）")
        return

    exp_base, exp_note = parse_unit_base_and_note(expected)
    got_base, got_note = parse_unit_base_and_note(unit)

    if _unit_scope_conflict(exp_base, exp_note, got_base, got_note):
        missing.append(f"{path}.候选值单位与原表口径冲突（原口径 {expected!r}，收到 {unit!r}）")
        return

    if got_base == exp_base or got_base in _COMPATIBLE_UNITS.get(exp_base, ()):
        if Decimal(str(original)) != Decimal(str(candidate)):
            missing.append(f"{path}.候选值数值与原表不符（原值 {original} {exp_base}，收到 {candidate} {got_base}）")
        return

    if (exp_base in _UNIT_SCALES and got_base in _UNIT_SCALES
            and _UNIT_SCALES[exp_base][0] == _UNIT_SCALES[got_base][0]):
        orig_si = Decimal(str(original)) * _UNIT_SCALES[exp_base][1]
        cand_si = Decimal(str(candidate)) * _UNIT_SCALES[got_base][1]
        if orig_si != cand_si:
            missing.append(
                f"{path}.候选值数值换算与原表不符（原值 {original} {exp_base}，收到 {candidate} {got_base}）"
            )
        return

    missing.append(f"{path}.候选值单位与原表口径不符（期望 {expected!r}，收到 {unit!r}）")


def _check_field(row, entry, path, missing, *, normalize_na=True, normalizations=None):
    original, status = entry[FIELD_KEYS["value"]], entry.get(FIELD_KEYS["state"])
    raw_source, candidate = row.get("来源类别"), row.get("候选值")
    source = _normalize_source(raw_source)
    if "用户原值" not in row or not _same_scalar(row["用户原值"], original):
        missing.append(f"{path}.用户原值须与出站原值一致")
    if not _text(source) or source not in _FIELD_SOURCES:
        allowed = "、".join(FIELD_SOURCES)
        missing.append(f"{path}.来源类别无效（收到 {raw_source!r}，合法枚举：{allowed}）")
        return
    if "候选值" not in row:
        missing.append(f"{path}.候选值缺失（无值请填写 null）")
    given = status in {"用户已给", "用户锁定"} or (
        status is None
        and (
            type(original) in (int, float)
            or (isinstance(original, str) and bool(original.strip()))
        )
    )
    if given and original is not None:
        if source != "用户给定":
            missing.append(f"{path}.来源类别须为「用户给定」以保留用户已给或锁定值（当前为 {source!r}）")
        _check_preserved_value(original, candidate, entry, row.get("单位"), path, missing)
    if status == "仅有尺寸限制" and source != "用户约束":
        missing.append(f"{path}.来源类别须保留尺寸上限的约束口径")
    if status == "已有待核" and source != "待核":
        missing.append(f"{path}.来源类别须保留实物待核状态")
    if status == "委派 AI" and source == "用户给定":
        missing.append(
            f"{path}.来源类别须区分委派候选和用户给定值"
            "（原表标为「委派 AI」，即使后续经用户审阅调整数值仍须保持「AI 选值」或「AI 推算」，并在依据与假设中写明用户审阅意见）"
        )
    if status == "不适用" and source != "不适用":
        missing.append(f"{path}.来源类别须保留不适用状态")
    if source in {"待核", "未指定", "不适用"} and candidate is not None:
        normalized = False
        can_normalize_placeholder = (
            (status == "不适用" and source == "不适用")
            or (status in {None, ""} and original is None and source in {"不适用", "未指定"})
        )
        if normalize_na and can_normalize_placeholder and normalizations is not None:
            normalized = _normalize_na_field(
                row, entry, path, normalizations, source=source, status=status
            )
            if normalized:
                candidate = None
        if not normalized:
            missing.append(f"{path}.候选值须为 null（{source}）")
    if source == "待核":
        _check_text(row, "待核影响", path, missing)
    if source in {"用户给定", "用户约束", "AI 选值", "AI 推算"}:
        _check_text(row, "单位 依据与假设 用途", path, missing)
    if source in {"用户给定", "AI 选值", "AI 推算"} and (
        candidate is None or candidate == "" or candidate == [] or candidate == {}
    ):
        missing.append(
            f"{path}.候选值缺少内容（来源类别为「{source}」时须给出具体候选值，原值为文字时可用 \"@D\"；"
            "若因缺资料无法定量且原表非用户已给/锁定，须将来源类别标为「待核」、候选值填 null 并写明待核影响）"
        )


_AXLE_NUM = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_AXLE_PAIR = rf"\(\s*(?:x\s*=\s*)?({_AXLE_NUM})\s*,\s*(?:z\s*=\s*)?({_AXLE_NUM})\s*\)"
_AXLE_UNIT = r"(?:mm|cm|m)(?![A-Za-z²·/])"
_AXLE_LEN_SCALES = {"m": Decimal("1"), "cm": Decimal("0.01"), "mm": Decimal("0.001")}
_AXLE_NOSE_RE = re.compile(rf"鼻(?:轮)?(?:组)?(?:轴(?:心)?)?\s*[:=]?\s*{_AXLE_PAIR}(?:\s*({_AXLE_UNIT}))?")
_AXLE_FRONT_RE = re.compile(rf"(?:前主(?:轮)?(?:组)?|前(?:轮|轴))(?:轴)?(?:心)?\s*[:=]?\s*{_AXLE_PAIR}(?:\s*({_AXLE_UNIT}))?")
_AXLE_REAR_RE = re.compile(rf"(?:后主(?:轮)?(?:组)?|后(?:轮|轴))(?:轴)?(?:心)?\s*[:=]?\s*{_AXLE_PAIR}(?:\s*({_AXLE_UNIT}))?")
_AXLE_TRIPLE_RE = re.compile(
    rf"{_AXLE_PAIR}\s*(?:[、,;/]\s*|\s+){_AXLE_PAIR}\s*(?:[、,;/]\s*|\s+){_AXLE_PAIR}(?:\s*({_AXLE_UNIT}))?"
)


def _format_decimal(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _parse_relative_axle_coords(row: dict) -> dict[str, Decimal] | None:
    """从「轮轴安装位置（可填轴距和高低差）」解析明确给出的相对质心 (x, z) 坐标（换算为 m）。"""
    raw_val = row.get("候选值")
    if not isinstance(raw_val, str) or not raw_val.strip():
        return None
    norm_val = raw_val.translate(_TEXT_LOSSLESS_MAP)
    raw_unit = row.get("单位") if isinstance(row.get("单位"), str) else ""
    unit_base, _ = parse_unit_base_and_note(raw_unit) if raw_unit else ("", "")
    fallback_unit = unit_base if unit_base in _AXLE_LEN_SCALES else None

    if "相对质心" in norm_val:
        sentences = [s for s in re.split(r"[。;\n]", norm_val) if "相对质心" in s]
        candidates_seg = []
        for sent in sentences:
            pos = sent.find("相对质心")
            after = re.split(r"世界坐标|绝对坐标|离地", sent[pos:], maxsplit=1)[0]
            candidates_seg.append(after)
            full_clean = re.split(r"世界坐标|绝对坐标|离地", sent, maxsplit=1)[0]
            if full_clean != after:
                candidates_seg.append(full_clean)
    elif "相对质心" in raw_unit:
        first_sent = re.split(r"[。;\n]", norm_val, maxsplit=1)[0]
        if re.search(r"世界坐标|绝对坐标|离地", first_sent):
            return None
        candidates_seg = [first_sent]
    else:
        return None

    for seg in candidates_seg:
        nose_m = _AXLE_NOSE_RE.search(seg)
        front_m = _AXLE_FRONT_RE.search(seg)
        rear_m = _AXLE_REAR_RE.search(seg)
        if nose_m and front_m and rear_m:
            ordered = sorted((nose_m, front_m, rear_m), key=lambda m: m.end())
            shared_unit = ordered[-1].group(3)
            if not shared_unit:
                trail = re.match(rf"\s*({_AXLE_UNIT})", seg[ordered[-1].end():])
                if trail:
                    shared_unit = trail.group(1)
            shared_unit = shared_unit or fallback_unit
            parsed: dict[str, Decimal] = {}
            try:
                for role, m in (("Nose", nose_m), ("Front", front_m), ("Rear", rear_m)):
                    u = m.group(3) or shared_unit
                    if u not in _AXLE_LEN_SCALES:
                        return None
                    scale = _AXLE_LEN_SCALES[u]
                    parsed[f"axleX{role}"] = Decimal(m.group(1)) * scale
                    parsed[f"axleZ{role}"] = Decimal(m.group(2)) * scale
                return parsed
            except InvalidOperation:
                return None

        triple_m = _AXLE_TRIPLE_RE.search(seg)
        if triple_m:
            prefix = seg[:triple_m.start()]
            p_nose, p_front, p_rear = prefix.find("鼻"), prefix.find("前"), prefix.find("后")
            if 0 <= p_nose < p_front < p_rear:
                u = triple_m.group(7) or fallback_unit
                if u in _AXLE_LEN_SCALES:
                    scale = _AXLE_LEN_SCALES[u]
                    try:
                        return {
                            "axleXNose": Decimal(triple_m.group(1)) * scale,
                            "axleZNose": Decimal(triple_m.group(2)) * scale,
                            "axleXFront": Decimal(triple_m.group(3)) * scale,
                            "axleZFront": Decimal(triple_m.group(4)) * scale,
                            "axleXRear": Decimal(triple_m.group(5)) * scale,
                            "axleZRear": Decimal(triple_m.group(6)) * scale,
                        }
                    except InvalidOperation:
                        return None
    return None


def _check_model_params(candidate, missing, *, require_v14_wheel_fields=None, has_spec_entries=False):
    """校验可选顶层对象 `入模数值参数` 的有限性、符号及与字段清单标量值的交叉一致性。"""
    if "入模数值参数" not in candidate:
        return
    params = candidate.get("入模数值参数")
    if not isinstance(params, dict):
        missing.append("入模数值参数须为对象")
        return

    basis = params.get("俯仰惯量口径")
    if "俯仰惯量口径" in params and basis not in INERTIA_BASES:
        missing.append(
            f"入模数值参数.俯仰惯量口径无效（收到 {basis!r}，须为「{'」或「'.join(INERTIA_BASES)}」）"
        )
    if "求解器" in params and not _concrete(params.get("求解器")):
        missing.append("入模数值参数.求解器须为非空字符串")

    fields = candidate.get("字段清单")
    field_map = (
        {
            row["字段名"]: row for row in fields
            if isinstance(row, dict) and isinstance(row.get("字段名"), str)
        }
        if isinstance(fields, list)
        else {}
    )
    tbl_sc = table_step_count(field_map)
    explicit_flat = is_explicit_flat_terrain(params)

    valid_nums: dict[str, Decimal] = {}
    for key, value in params.items():
        if key in ("俯仰惯量口径", "求解器", *STRUCTURED_KEYS):
            continue
        if not _is_finite_number(value):
            missing.append(f"入模数值参数.{key}须为有限数值（收到 {value!r}）")
            continue
        try:
            dec = Decimal(str(value))
        except InvalidOperation:
            missing.append(f"入模数值参数.{key}不是合法十进制数值（收到 {value!r}）")
            continue
        rule = MODEL_PARAM_SPEC.get(key)
        if rule is not None:
            kind, _ = rule
            if kind == "int_positive":
                if type(value) is not int or value < 1:
                    missing.append(f"入模数值参数.{key}须为正整数（收到 {value!r}）")
                    continue
            elif kind == "int_nonnegative":
                if type(value) is not int or value < 0:
                    missing.append(f"入模数值参数.{key}须为非负整数（爬楼工况须为正整数，收到 {value!r}）")
                    continue
                if key == "stepCount" and value == 0:
                    if tbl_sc is not None and tbl_sc >= 1:
                        missing.append(
                            f"入模数值参数.stepCount 为 0，但字段清单「连续台阶数」为 {tbl_sc.normalize()} 级（爬楼工况），"
                            "禁止接受 stepCount=0 或静默退化为平地"
                        )
                        continue
                    if not explicit_flat:
                        missing.append(
                            "入模数值参数.stepCount 仅在纯平地工况（地形显式为平地 nFaces=0）时允许为 0，"
                            "其余须为正整数（收到 0）"
                        )
                        continue
            elif kind == "positive" and dec <= 0:
                missing.append(f"入模数值参数.{key}须为正数（收到 {value!r}）")
                continue
            elif kind == "nonnegative" and dec < 0:
                missing.append(f"入模数值参数.{key}须为非负数（收到 {value!r}）")
                continue
        valid_nums[key] = dec

    if ("max_step_s" in valid_nums and "output_interval_s" in valid_nums
            and valid_nums["max_step_s"] > valid_nums["output_interval_s"]):
        missing.append("入模数值参数.max_step_s须不大于output_interval_s")
    if ("output_interval_s" in valid_nums and "stop_time_s" in valid_nums
            and valid_nums["output_interval_s"] > valid_nums["stop_time_s"]):
        missing.append("入模数值参数.output_interval_s须不大于stop_time_s")

    design_parts: dict[str, int] | None = None
    design_obj = candidate.get("整车设计")
    if isinstance(design_obj, dict) and isinstance(design_obj.get("部件"), list):
        parts_map: dict[str, int] = {}
        for row in design_obj["部件"]:
            if isinstance(row, dict) and isinstance(row.get("编号"), str) and row["编号"].strip():
                cnt = row.get("数量")
                parts_map[row["编号"].strip()] = cnt if type(cnt) is int and cnt >= 1 else 1
        if parts_map:
            design_parts = parts_map

    if require_v14_wheel_fields is None:
        raw_wheels = params.get("轮组")
        contract_ver = str(candidate.get("设计合同版本") or "").strip().lower()
        if contract_ver.startswith("v13") or contract_ver == "legacy":
            effective_require_v14 = False
        else:
            has_v14_marker = contract_ver.startswith("v14")
            has_any_v14_wheel_key = isinstance(raw_wheels, list) and any(
                isinstance(w, dict) and ("部件编号" in w or "每轮额定扭矩" in w)
                for w in raw_wheels
            )
            # G4: V14 新项目（带规格表 entries 的实时核查 / V14 标记 / 任一新字段）一律强制校验；
            # 无 entries 且无 V14 标记的历史 V13 黄金夹具保持只读兼容。
            effective_require_v14 = bool(has_v14_marker or has_any_v14_wheel_key or has_spec_entries)
    else:
        effective_require_v14 = bool(require_v14_wheel_fields)

    validate_structured_model_params(
        params,
        field_map,
        valid_nums,
        missing,
        require_v14_wheel_fields=effective_require_v14,
        design_parts=design_parts,
    )

    def close_si(left: Decimal, right: Decimal) -> bool:
        return math.isclose(float(left), float(right), rel_tol=1e-6, abs_tol=1e-9)

    structured_wheel_i = total_structured_wheel_inertia(params)
    if structured_wheel_i is not None:
        wheel_i_sum: Decimal | None = structured_wheel_i
        wheel_i_label = "各轮组自转惯量之和"
    elif "wheelInertiaNose" in valid_nums and "wheelInertiaMain" in valid_nums:
        rear_i = valid_nums.get("wheelInertiaRear", valid_nums["wheelInertiaMain"])
        wheel_i_sum = valid_nums["wheelInertiaNose"] + valid_nums["wheelInertiaMain"] + rear_i
        wheel_i_label = "三组轮组自转"
    else:
        wheel_i_sum = None
        wheel_i_label = ""

    if "pitchInertia" in valid_nums and "lockedPitchInertia" in valid_nums:
        if basis == "轮组锁定" and not close_si(valid_nums["pitchInertia"], valid_nums["lockedPitchInertia"]):
            missing.append("入模数值参数.pitchInertia与lockedPitchInertia在「轮组锁定」口径下须一致")
        elif basis == "不含轮组自转" and wheel_i_sum is not None:
            converted = valid_nums["pitchInertia"] + wheel_i_sum
            if not close_si(valid_nums["lockedPitchInertia"], converted):
                missing.append(
                    f"入模数值参数.lockedPitchInertia与pitchInertia叠加{wheel_i_label}惯量后的换算值不一致"
                )

    if not isinstance(fields, list):
        return

    for param_key, field_name, unit_scales in _SCALAR_CROSS_CHECKS:
        if param_key not in valid_nums:
            continue
        row = field_map.get(field_name)
        if not row or is_sysml_authoritative_row(row) or not _is_finite_number(row.get("候选值")) or not isinstance(row.get("单位"), str):
            continue
        base_unit, unit_note = parse_unit_base_and_note(row["单位"])
        if base_unit not in unit_scales:
            continue
        expected_si = Decimal(str(row["候选值"])) * unit_scales[base_unit]
        if param_key == "bodyMass":
            is_empty_mass = bool(re.search(r"(?<!非)(?<!不是)(?:空车|净重)|不含(?:本次)?载荷", unit_note))
            is_loaded_mass = bool(re.search(r"(?<!不)含(?:本次)?载荷|总(?:动态)?质量", unit_note))
            if is_empty_mass and not is_loaded_mass:
                payload_row = field_map.get("任务载荷质量")
                if is_sysml_authoritative_row(payload_row):
                    continue
                if (
                    payload_row
                    and _is_finite_number(payload_row.get("候选值"))
                    and isinstance(payload_row.get("单位"), str)
                ):
                    payload_base, _ = parse_unit_base_and_note(payload_row["单位"])
                    if payload_base in unit_scales:
                        payload_si = Decimal(str(payload_row["候选值"])) * unit_scales[payload_base]
                        if payload_si >= 0:
                            expected_total = expected_si + payload_si
                            if not close_si(valid_nums[param_key], expected_total):
                                missing.append(
                                    f"入模数值参数.{param_key}（{params[param_key]}）与字段清单「{field_name}」（空车 "
                                    f"{_format_decimal(expected_si)} kg）+「任务载荷质量」（{_format_decimal(payload_si)} kg）"
                                    f"换算总重（{_format_decimal(expected_total)} kg）不一致"
                                )
                            continue
        if not close_si(valid_nums[param_key], expected_si):
            if param_key in ("stepRise", "stepRun"):
                var_range = terrain_variable_step_range(params, param_key)
                if var_range is not None:
                    v_lo, v_hi = var_range
                    tol = 1e-6 * max(1.0, abs(v_lo), abs(v_hi)) + 1e-9
                    if (v_lo - tol) <= float(valid_nums[param_key]) <= (v_hi + tol):
                        continue
            missing.append(
                f"入模数值参数.{param_key}（{params[param_key]}）与字段清单「{field_name}」"
                f"换算值（{expected_si.normalize()}）不一致"
            )

    if "pitchInertia" in valid_nums:
        row = field_map.get("整车俯仰转动惯量")
        if row and not is_sysml_authoritative_row(row) and _is_finite_number(row.get("候选值")) and isinstance(row.get("单位"), str):
            base_unit, _ = parse_unit_base_and_note(row["单位"])
            if base_unit == "kg·m²":
                field_iy = Decimal(str(row["候选值"]))
                got_pitch = valid_nums["pitchInertia"]
                if not close_si(got_pitch, field_iy):
                    row_text = " ".join(
                        str(row.get(k) or "") for k in ("单位", "依据与假设", "用户原值")
                    )
                    field_is_locked = bool(re.search(r"(?<!非)(?<!不是)(?<!不属)(?<!不含)轮组锁定", row_text))
                    if basis == "不含轮组自转" and field_is_locked and wheel_i_sum is not None:
                        converted = got_pitch + wheel_i_sum
                        if not close_si(converted, field_iy):
                            expected_body = field_iy - wheel_i_sum
                            missing.append(
                                f"入模数值参数.pitchInertia（{params['pitchInertia']}）与字段清单"
                                f"「整车俯仰转动惯量」（直接值 {_format_decimal(field_iy)} / 扣除{wheel_i_label}折算值 "
                                f"{_format_decimal(expected_body)}，叠加轮组自转后为 {_format_decimal(converted)}）不一致"
                            )
                    else:
                        missing.append(
                            f"入模数值参数.pitchInertia（{params['pitchInertia']}）与字段清单"
                            f"「整车俯仰转动惯量」（直接值 {_format_decimal(field_iy)}；若按「不含轮组自转」折算，"
                            f"须在表内标明「轮组锁定」并提供轮组惯量）不一致"
                        )

    if "lockedPitchInertia" in valid_nums:
        row = field_map.get("整车俯仰转动惯量")
        if row and not is_sysml_authoritative_row(row) and _is_finite_number(row.get("候选值")) and isinstance(row.get("单位"), str):
            base_unit, _ = parse_unit_base_and_note(row["单位"])
            if base_unit == "kg·m²":
                field_iy = Decimal(str(row["候选值"]))
                got_locked = valid_nums["lockedPitchInertia"]
                if basis == "不含轮组自转":
                    if wheel_i_sum is not None:
                        converted = field_iy + wheel_i_sum
                        if not (close_si(got_locked, field_iy) or close_si(got_locked, converted)):
                            missing.append(
                                f"入模数值参数.lockedPitchInertia（{params['lockedPitchInertia']}）与字段清单"
                                f"「整车俯仰转动惯量」（{field_iy} / 叠加轮组自转后 {converted}）不一致"
                            )
                    elif not close_si(got_locked, field_iy):
                        missing.append(
                            f"入模数值参数.lockedPitchInertia（{params['lockedPitchInertia']}）与字段清单"
                            f"「整车俯仰转动惯量」（{field_iy}）不一致"
                        )
                elif not close_si(got_locked, field_iy):
                    missing.append(
                        f"入模数值参数.lockedPitchInertia（{params['lockedPitchInertia']}）与字段清单"
                        f"「整车俯仰转动惯量」（{field_iy}）不一致"
                    )

    for axle_field_name in ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"):
        axle_row = field_map.get(axle_field_name)
        if axle_row is None:
            continue
        if is_sysml_authoritative_row(axle_row):
            break
        expected_axles = _parse_relative_axle_coords(axle_row)
        if expected_axles:
            for param_key, expected_m in expected_axles.items():
                if param_key not in valid_nums:
                    continue
                if not close_si(valid_nums[param_key], expected_m):
                    hint = (
                        "（axleZ* 须为相对整车质心坐标，不是离地绝对高度）"
                        if "Z" in param_key
                        else "（axleX* 须为相对整车质心坐标）"
                    )
                    missing.append(
                        f"入模数值参数.{param_key}（{params[param_key]}）与字段清单「{axle_field_name}」"
                        f"相对质心换算值（{_format_decimal(expected_m)} m）不一致{hint}"
                    )
        break


def _check_decisions(candidate, pending, missing):
    for row, path in _rows(candidate, "需澄清事项", "需澄清事项", missing, optional=True):
        _check_text(row, "事项 影响", path, missing)
        if _concrete(row.get("事项")):
            missing.append(f"{path}待澄清：{row['事项']}")
    for row, path in _rows(candidate, "适用条件与未知", "适用条件与未知", missing, optional=True):
        _check_text(row, "事项 影响 适用条件", path, missing)
    if pending and not (candidate.get("需澄清事项") or candidate.get("适用条件与未知")):
        missing.append("待核字段缺少需澄清事项或适用条件说明")


_PORT_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STRUCTURED_CONNECTION_KEYS = ("端点端口", "关节类型", "转轴与自由度", "驱动与反作用")


def _check_connection_structure(row, path, missing, *, required):
    present = any(k in row for k in _STRUCTURED_CONNECTION_KEYS)
    if not required and not present:
        return
    ports = row.get("端点端口")
    if (not isinstance(ports, list) or len(ports) != 2
            or not all(isinstance(p, str) and _PORT_ID.fullmatch(p.strip()) for p in ports)):
        missing.append(f"{path}.端点端口须为两个合法 ASCII 端口标识（如 [\"frontMount\", \"hub\"]）")
    _check_text(row, "关节类型 转轴与自由度 驱动与反作用", path, missing)


def _check_design(design, missing, *, strict_connections=False):
    items = {}
    for key, text_keys in _DESIGN.items():
        items[key] = list(_rows(design, key, f"整车设计.{key}", missing))
        for row, path in items[key]:
            _check_text(row, text_keys, path, missing)

    parts = _ids(items["部件"], missing)
    links = _ids(items["连接"], missing)
    for identifier in sorted(parts & links):
        missing.append(f"整车设计的部件与连接编号重复（{identifier}）")
    for row, path in items["部件"]:
        count = row.get("数量")
        if type(count) is not int or count < 1:
            missing.append(f"{path}.数量须为正整数")

    connected = set()
    for row, path in items["连接"]:
        connected.update(_references(row, "端点", path, parts, missing, pair=True))
        _check_connection_structure(row, path, missing, required=strict_connections)
    for identifier in sorted(parts - connected):
        missing.append(f"整车设计.连接缺少部件「{identifier}」的连接关系")
    for key in ("空间布置", "质量与惯量"):
        for row, path in items[key]:
            _references(row, "涉及部件", path, parts, missing)
    for key, ref in (("驱动与工作方式", "作用对象"), ("仿真表达", "对象")):
        for row, path in items[key]:
            _references(row, ref, path, parts | links, missing)


def _check_criteria(candidate, missing):
    observations = list(_rows(candidate, "所需观测", "所需观测", missing))
    known = _ids(observations, missing)
    for row, path in observations:
        _check_text(row, "编号 变量 对象 单位或口径", path, missing)
    for row, path in _rows(candidate, "完成判据", "完成判据", missing):
        _check_text(row, "任务阶段 判据 依据", path, missing)
        _references(row, "观测编号", path, known, missing)


def assess_design(
    candidate: dict,
    entries: list[dict],
    *,
    verify_feedback=True,
    strict_connections=False,
    normalize_na=True,
    require_v14_wheel_fields=None,
) -> dict:
    """核对回复结构与出站规格；可供审阅仅表示具备结构化审阅材料。"""
    missing = []
    normalizations: list[dict] = []
    design = candidate.get("整车设计")
    has_spec_entries = bool(entries)
    if design is None or design == {}:
        missing.append("整车设计缺少结构化方案")
        has_fields = isinstance(candidate.get("字段清单"), list) and bool(candidate["字段清单"])
        _check_fields(candidate, entries, missing, normalize_na=normalize_na, normalizations=normalizations)
        _check_model_params(
            candidate,
            missing,
            require_v14_wheel_fields=require_v14_wheel_fields,
            has_spec_entries=has_spec_entries,
        )
        if "需澄清事项" in candidate:
            for row, path in _rows(candidate, "需澄清事项", "需澄清事项", missing, optional=True):
                if _concrete(row.get("事项")):
                    missing.append(f"{path}待澄清：{row['事项']}")
        result = {"状态": "只有参数" if has_fields else "设计待澄清", "缺项": missing}
        if normalizations:
            result["自动归一化"] = normalizations
        return result
    if isinstance(design, dict):
        _check_design(design, missing, strict_connections=strict_connections)
    else:
        missing.append("整车设计须为对象")
    if not _concrete(candidate.get("任务摘要")):
        missing.append("任务摘要缺少具体内容")
    for key in ("业务时限", "最低速度"):
        value = candidate.get(key)
        if value != "未指定" and not _concrete(value):
            missing.append(f"{key}缺少具体要求或“未指定”记录")
    pending = _check_fields(
        candidate, entries, missing, normalize_na=normalize_na, normalizations=normalizations,
    )
    _check_model_params(
        candidate,
        missing,
        require_v14_wheel_fields=require_v14_wheel_fields,
        has_spec_entries=has_spec_entries,
    )
    _check_decisions(candidate, pending, missing)
    _check_criteria(candidate, missing)
    if verify_feedback:
        fields_list = candidate.get("字段清单") if isinstance(candidate.get("字段清单"), list) else []
        ctrl_row = next(
            (r for r in fields_list if isinstance(r, dict) and r.get("字段名") == "驱动与控制策略"),
            None,
        )
        if not is_sysml_authoritative_row(ctrl_row):
            feedback = wheel_feedback(candidate, entries)
            if feedback:
                missing.extend(feedback["问题"])
    result = {"状态": "设计待澄清" if missing else "可供审阅", "缺项": missing}
    if normalizations:
        result["自动归一化"] = normalizations
    return result


def summarize_passed_checks(
    candidate: dict | None,
    entries: list[dict] | None,
    missing: list[str] | None,
    report: dict | None = None,
) -> list[str]:
    """严格基于本次真实校验结果归纳已通过的物理/拓扑/字段检查项（绝不编造未检查项）。"""
    if not isinstance(candidate, dict):
        return []
    issues = [str(item) for item in (missing or []) if item]
    passed: list[str] = []

    def _has_issue(pattern: str) -> bool:
        return any(re.search(pattern, item) for item in issues)

    # 1. 六组整车设计结构与连接拓扑
    design = candidate.get("整车设计")
    if isinstance(design, dict) and design:
        if not _has_issue(r"^整车设计"):
            n_parts = len(design.get("部件") or []) if isinstance(design.get("部件"), list) else 0
            n_conns = len(design.get("连接") or []) if isinstance(design.get("连接"), list) else 0
            passed.append(f"六组整车设计结构与连接拓扑（部件 {n_parts} 项、连接 {n_conns} 条、引用闭合）")
        else:
            ok_groups = []
            for grp in _DESIGN:
                rows = design.get(grp)
                if (
                    isinstance(rows, list)
                    and rows
                    and all(isinstance(r, dict) for r in rows)
                    and not _has_issue(rf"^整车设计\.{re.escape(grp)}")
                    and not (grp in {"部件", "连接"} and _has_issue(r"部件与连接编号重复"))
                ):
                    ok_groups.append(grp)
            if ok_groups:
                passed.append(f"整车设计已通过子块：{'、'.join(ok_groups)}")

    # 2. 规格字段逐行核对
    fields = candidate.get("字段清单")
    if isinstance(fields, list) and fields and isinstance(entries, list) and entries:
        replied_keys = {
            (r.get("填写页"), r.get("行"), r.get("字段名"))
            for r in fields
            if isinstance(r, dict)
        }
        ok_count = 0
        for entry in entries:
            page = entry.get(FIELD_KEYS["sheet"])
            row_no = entry.get(FIELD_KEYS["row"])
            name = entry.get(FIELD_KEYS["field"])
            if (page, row_no, name) not in replied_keys:
                continue
            loc = f"{page}!D{row_no}「{name}」"
            if not any(loc in item for item in issues):
                ok_count += 1
        if ok_count > 0:
            norm_cnt = len(report.get("自动归一化") or []) if isinstance(report, dict) else 0
            norm_note = f"（含 {norm_cnt} 项不适用说明自动归一化）" if norm_cnt else ""
            passed.append(f"规格字段口径与锁定值核对：{ok_count}/{len(entries)} 项通过{norm_note}")

    # 3. 入模数值参数与多体物理校核（仅当模型实际提供了入模数值参数时才归纳）
    params = candidate.get("入模数值参数")
    if isinstance(params, dict) and params and not _has_issue(r"^入模数值参数须为对象"):
        wheels = params.get("轮组")
        if (
            isinstance(wheels, list)
            and wheels
            and not _has_issue(r"入模数值参数\.轮组|轮组\[|初态|埋地|悬高|wheelInertia|radiusMain|radiusNose")
        ):
            passed.append(f"轮组拓扑与初态几何校验（{len(wheels)} 组轮组，无初态埋地/悬空异常）")

        mechs = params.get("机构")
        if (
            isinstance(mechs, list)
            and mechs
            and not _has_issue(r"入模数值参数\.机构|机构\[|环路|armDx|armDz|phiMin|phiMax|sMin|sMax")
        ):
            passed.append(f"活动机构连杆与无环路拓扑校验（{len(mechs)} 组机构）")

        has_mass = _is_finite_number(params.get("bodyMass"))
        has_iy = _is_finite_number(params.get("pitchInertia")) or _is_finite_number(params.get("lockedPitchInertia"))
        if (has_mass or has_iy) and not _has_issue(
            r"bodyMass|pitchInertia|lockedPitchInertia|车架净重|车架净惯量|质心|俯仰惯量口径"
        ):
            mi_parts = []
            if has_mass:
                mi_parts.append(f"整车 {params['bodyMass']:g} kg")
            iy_val = params.get("pitchInertia", params.get("lockedPitchInertia"))
            if _is_finite_number(iy_val):
                basis = params.get("俯仰惯量口径")
                basis_tag = f"/{basis}" if isinstance(basis, str) and basis else ""
                mi_parts.append(f"俯仰惯量 {iy_val:g} kg·m²{basis_tag}")
            passed.append(f"质量与俯仰惯量闭合校验（{'，'.join(mi_parts)}）")

        has_drive = (
            "torqueLimitMain" in params
            or "speedTarget" in params
            or (isinstance(wheels, list) and any(isinstance(w, dict) and "torqueLimit" in w for w in wheels))
        )
        if has_drive and not _has_issue(r"torqueLimit|speedTarget|speedScale"):
            passed.append("驱动额定扭矩与速度参数校验")

        terrain = params.get("地形")
        has_terrain = isinstance(terrain, dict) or "stepCount" in params
        if has_terrain and not _has_issue(r"入模数值参数\.地形|地形\.|stepCount|stepRise|stepRun"):
            t_tag = ""
            if isinstance(terrain, dict) and isinstance(terrain.get("类型"), str):
                t_type = terrain["类型"]
                sc = terrain.get("stepCount") or params.get("stepCount")
                t_tag = f"（{t_type} {sc} 级）" if isinstance(sc, int) and sc > 0 else f"（{t_type}）"
            elif isinstance(params.get("stepCount"), int):
                t_tag = f"（{params['stepCount']} 级）"
            passed.append(f"地形几何设置校验{t_tag}")

        has_solver_or_contact = any(
            k in params for k in ("contactK", "contactC", "frictionMu", "stop_time_s", "求解器")
        )
        if has_solver_or_contact and not _has_issue(
            r"contactK|contactC|frictionMu|slipScale|stop_time_s|output_interval_s|max_step_s|tolerance|求解器"
        ):
            passed.append("接触参数与数值求解设置校验")

    # 4. 完成判据与所需观测
    crits = candidate.get("完成判据")
    obs = candidate.get("所需观测")
    if (
        isinstance(crits, list)
        and crits
        and isinstance(obs, list)
        and obs
        and not _has_issue(r"^(?:完成判据|所需观测)")
    ):
        passed.append(f"完成判据与观测绑定（判据 {len(crits)} 条、观测 {len(obs)} 项）")

    # 5. 轮缘反馈核对
    if isinstance(report, dict) and isinstance(report.get("轮缘反馈核对"), dict):
        if not report["轮缘反馈核对"].get("问题"):
            passed.append("轮缘速度负反馈控制表达式核对")

    return passed


def explain_design_issue(issue: str) -> dict[str, str]:
    """将内部校验报错路径翻译为清晰的人话原因与修正方向。"""
    raw = str(issue).strip()
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.候选值须为 null（([^）]+)）", raw)
    if m:
        loc, src = m.group(1), m.group(2)
        return {
            "headline": f"{loc}：该项在原表/回复中标为「{src}」，候选值必须留空（null），不能填入文字或数值",
            "hint": "将该项候选值修正为 null，说明性文字仅保留在「依据与假设」或「待核影响」中",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.来源类别须为「([^」]+)」", raw)
    if m:
        loc, expected = m.group(1), m.group(2)
        return {
            "headline": f"{loc}：来源类别填写不符，应按原表状态标为「{expected}」",
            "hint": "在逐行引用中将来源类别改为对应枚举，并用 \"@D\" / \"@U\" 原样保留用户原值与单位",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.来源类别须保留(.+)", raw)
    if m:
        loc, rest = m.group(1), m.group(2)
        return {
            "headline": f"{loc}：来源类别未沿用原表 G 列状态（须保留{rest}）",
            "hint": "核对原表 G 列数据状态，让模型按原状态映射来源类别",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.来源类别须区分委派候选和用户给定值", raw)
    if m:
        loc = m.group(1)
        return {
            "headline": f"{loc}：原表标为「委派 AI」，模型却将其误标为了「用户给定」",
            "hint": "保持来源类别为「AI 选值」或「AI 推算」，把调整依据写入「依据与假设」",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.候选值数值(.+)", raw)
    if m:
        loc, rest = m.group(1), m.group(2)
        return {
            "headline": f"{loc}：候选数值与原表已给/锁定值不一致（{rest}）",
            "hint": "让模型用 \"@D\" 与 \"@U\" 原样保留原表数值，不要私自改动锁定值",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.候选值单位(.+)", raw)
    if m:
        loc, rest = m.group(1), m.group(2)
        return {
            "headline": f"{loc}：候选单位或计重/扭矩口径与原表不匹配（{rest}）",
            "hint": "让模型在逐行引用中将单位填为 \"@U\" 原样保留，口径补充写进「依据与假设」",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.候选值缺少内容", raw)
    if m:
        loc = m.group(1)
        return {
            "headline": f"{loc}：标为有效取值类别但未填写具体候选值",
            "hint": "补齐具体候选值；若确缺实物资料则改为「待核」、候选值填 null 并写明待核影响",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.待核影响缺少具体内容", raw)
    if m:
        loc = m.group(1)
        return {
            "headline": f"{loc}：标为「待核」但缺少对本次建模/结论的具体影响说明",
            "hint": "补写待核影响，并在「适用条件与未知」中同步记录",
            "raw": raw,
        }
    m = re.match(r"^([^!]+!D\d+「[^」]+」)\.(.+)", raw)
    if m:
        loc, rest = m.group(1), m.group(2)
        return {
            "headline": f"{loc}：{rest}",
            "hint": "对照原表该单元格原值与 G 列状态，通过 correct-design 定向修正",
            "raw": raw,
        }
    m = re.match(r"^需澄清事项\[(\d+)\]待澄清：(.+)", raw)
    if m:
        idx, detail = m.group(1), m.group(2)
        return {
            "headline": f"模型提出待澄清事项 #{idx}：{detail}",
            "hint": "若可由你直接拍板或授权 AI 初设，可用 correct-design --feedback 给出答复；若需改表内锁定值，请改表后新建项目",
            "raw": raw,
        }
    m = re.match(r"^入模数值参数\.(.+)", raw)
    if m:
        return {
            "headline": f"物理入模参数校验未通过：{m.group(1)}",
            "hint": "请让模型按该物理/几何约束修正入模数值参数（质量、惯量、轮组、机构或地形）",
            "raw": raw,
        }
    m = re.match(r"^整车设计\.(.+)", raw)
    if m:
        return {
            "headline": f"整车设计结构描述存在缺口：{m.group(1)}",
            "hint": "请让模型补齐对应的部件、连接端口、布置或有效引用编号",
            "raw": raw,
        }
    return {
        "headline": raw,
        "hint": "可先查看设计草案摘要确认全貌，再按缺项或自定义意见发起修正",
        "raw": raw,
    }
