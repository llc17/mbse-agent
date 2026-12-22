"""DeepSeek settings for new V13 product requests (latest DeepSeek-V4.1-Flash-1214 only)."""

MODEL = "deepseek-flash"
MODEL_VERSION = "DeepSeek-V4.1-Flash-1214"
MAX_OUTPUT_TOKENS = 393216
MIN_OUTPUT_TOKENS = 32768
CONTEXT_LENGTH = 1_000_000

# Verified against official DeepSeek API docs & pricing (2026-12-16, Peak Cache-Miss USD / 1M tokens).
# Official API model ID "deepseek-flash" is served by DeepSeek-V4.1-Flash-1214 (1M context, 384K max output).
SUPPORTED_MODELS = {
    MODEL: {
        "version": MODEL_VERSION,
        "context_length": CONTEXT_LENGTH,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "peak_input_usd_per_m": "0.30",
        "peak_output_usd_per_m": "1.20",
    },
}

STREAM_OPTIONS = {"stream": True, "stream_options": {"include_usage": True}}


def model_info(model=None):
    name = MODEL if model is None else model
    if name not in SUPPORTED_MODELS:
        raise ValueError(
            f"不支持的模型：{name}。V13 全程仅支持最新模型：{MODEL}（{MODEL_VERSION}）"
        )
    return name, SUPPORTED_MODELS[name]


def model_settings(model=None, *, max_tokens=None):
    name, info = model_info(model)
    limit = info["max_output_tokens"] if max_tokens is None else max_tokens
    if type(limit) is not int or not (MIN_OUTPUT_TOKENS <= limit <= info["max_output_tokens"]):
        raise ValueError(
            f"新的产品请求输出上限须为 {MIN_OUTPUT_TOKENS}..{info['max_output_tokens']} 的整数（收到 {limit!r}）。"
        )
    return {
        "model": name,
        "thinking": {"type": "enabled"},
        "reasoning_effort": "max",
        "max_tokens": limit,
    }


def streaming_settings(model=None, *, max_tokens=None):
    return {**model_settings(model, max_tokens=max_tokens), **STREAM_OPTIONS}


def require_current_model(body, *, allowed_model=None, max_output_tokens=None):
    expected_model = MODEL if allowed_model is None else allowed_model
    if expected_model not in SUPPORTED_MODELS:
        raise ValueError(f"新的产品请求不支持模型 {expected_model}，仅允许最新模型 {MODEL}（{MODEL_VERSION}）。")
    _, info = model_info(expected_model)
    allowed_max = info["max_output_tokens"]
    if max_output_tokens is not None:
        if type(max_output_tokens) is not int:
            raise ValueError("新的产品请求输出上限配置须为整数。")
        allowed_max = min(allowed_max, max_output_tokens)
    if allowed_max < MIN_OUTPUT_TOKENS:
        raise ValueError(
            f"新的产品请求输出上限 {allowed_max} 低于最低安全输出 {MIN_OUTPUT_TOKENS}，请提高预算或单次输出上限。"
        )
    expected = model_settings(expected_model)
    got_max = body.get("max_tokens") if isinstance(body, dict) else None
    if (not isinstance(body, dict) or type(got_max) is not int
            or not (MIN_OUTPUT_TOKENS <= got_max <= allowed_max)
            or any(body.get(key) != value for key, value in expected.items() if key != "max_tokens")):
        raise ValueError(
            f"新的产品请求须使用 {MODEL}（{MODEL_VERSION}）、最高档思考和 {MIN_OUTPUT_TOKENS}..{allowed_max} 输出 token。请按新请求复核预览及预算。"
        )
