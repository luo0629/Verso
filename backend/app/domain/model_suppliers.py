"""Versioned connection presets; selection never implies a successful paid integration."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.config import Settings
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.agent_model import AssistantContextField, ResponseFormat


class OpenAIChatOptions(BaseModel):
    model_config = ConfigDict(frozen=True)
    assistant_fields: tuple[AssistantContextField, ...] = ()
    disable_thinking: bool = False
    reasoning_split: bool = False
    require_parameters: bool = False


class Supplier(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    kind: Literal["text", "image", "video", "speech"]
    name: str
    group: Literal["domestic", "international"]
    description: str
    base_url: str
    requires_account_id: bool = False
    protocol: str = "openai_chat"
    response_format: ResponseFormat = "json_object"
    chat_options: OpenAIChatOptions | None = Field(default=None, exclude=True)


class SpeechModelPreset(BaseModel):
    """Optional model suggestions; never defaults, admission rules or price quotes."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    supplier: str
    model: str
    name: str
    description: str


class VisualModelPreset(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["image", "video"]
    supplier: str
    model: str
    name: str


VISUAL_MODEL_PRESETS = (
    VisualModelPreset(
        kind="image",
        supplier="cloudflare",
        model="@cf/black-forest-labs/flux-2-klein-4b",
        name="FLUX.2 Klein 4B",
    ),
    VisualModelPreset(
        kind="image", supplier="qwen", model="qwen-image-2.1-pro", name="千问图像 2.1 Pro"
    ),
    VisualModelPreset(
        kind="image",
        supplier="volcengine",
        model="doubao-seedream-4-0-20260415",
        name="Seedream 4.0",
    ),
    VisualModelPreset(
        kind="image", supplier="google", model="gemini-3.1-flash-image", name="Nano Banana 2"
    ),
    VisualModelPreset(
        kind="video",
        supplier="volcengine",
        model="doubao-seedance-2-0-260128",
        name="Seedance 2.0",
    ),
    VisualModelPreset(
        kind="video", supplier="zhipu", model="cogvideox-flash", name="CogVideoX Flash（免费）"
    ),
    VisualModelPreset(kind="video", supplier="zhipu", model="cogvideox-3", name="CogVideoX 3"),
    VisualModelPreset(kind="video", supplier="qwen", model="wan2.6-t2v", name="Wan 2.6 文生视频"),
    VisualModelPreset(kind="video", supplier="qwen", model="wan2.6-i2v", name="Wan 2.6 图生视频"),
    VisualModelPreset(kind="video", supplier="kling", model="kling-3.0", name="Kling 3.0"),
    VisualModelPreset(kind="video", supplier="vidu", model="viduq3-turbo", name="Vidu Q3 Turbo"),
    VisualModelPreset(
        kind="video", supplier="minimax", model="MiniMax-Hailuo-2.3", name="MiniMax 海螺 2.3"
    ),
    VisualModelPreset(
        kind="video", supplier="google", model="gemini-omni-1.2-flash", name="Gemini Omni 1.2 Flash"
    ),
    VisualModelPreset(
        kind="video", supplier="xai", model="grok-imagine-video-1.5", name="Grok Imagine Video 1.5"
    ),
)


# Verified against official API documentation on 2026-11-12.
# A suggestion does not expand the installed protocol's parameters or audio behavior.
SPEECH_MODEL_PRESETS = (
    SpeechModelPreset(
        supplier="qwen",
        model="qwen3-tts-flash",
        name="Qwen3 TTS Flash",
        description=(
            "千问非实时语音合成；当前官方预设使用中国内地接口与对应 API Key；"
            "使用 Qwen3 音色和原生 WAV，可设置 language_type。"
        ),
    ),
    SpeechModelPreset(
        supplier="siliconflow",
        model="FunAudioLLM/CosyVoice2-0.5B",
        name="CosyVoice2 0.5B",
        description=(
            "支持中文、英文及多语种；voice 需带模型前缀，如 FunAudioLLM/CosyVoice2-0.5B:alex。"
        ),
    ),
    SpeechModelPreset(
        supplier="siliconflow",
        model="fnlp/MOSS-TTSD-v0.5",
        name="MOSS TTSD v0.5",
        description=(
            "中英长文本语音；当前按单角色单音色使用，"
            "voice 如 fnlp/MOSS-TTSD-v0.5:alex；建议 WAV 或 MP3。"
        ),
    ),
)


# Connection defaults only: the user supplies the model ID and personal credential.
# Protocols are explicit: a vendor name is not evidence of model capabilities.
SUPPLIERS = (
    Supplier(
        id="openai",
        kind="text",
        name="OpenAI",
        group="international",
        description="OpenAI · 文字生成",
        base_url="https://api.openai.com/v1",
        response_format="json_schema",
    ),
    Supplier(
        id="deepseek",
        kind="text",
        name="DeepSeek",
        group="domestic",
        description="DeepSeek · 文字生成",
        base_url="https://api.deepseek.com",
        chat_options=OpenAIChatOptions(disable_thinking=True),
    ),
    Supplier(
        id="zhipu",
        kind="text",
        name="智谱 BigModel",
        group="domestic",
        description="GLM · 文字生成",
        base_url="https://open.bigmodel.cn/api/paas/v4",
    ),
    Supplier(
        id="qwen",
        kind="text",
        name="通义千问",
        group="domestic",
        description="阿里云百炼 · 文字生成",
        base_url="https://dashscope.aliyuncs.com/api/v1",
        protocol="qwen_chat",
    ),
    Supplier(
        id="siliconflow",
        kind="text",
        name="硅基流动 SiliconFlow",
        group="domestic",
        description="OpenAI 兼容 · 文字生成",
        base_url="https://api.siliconflow.cn/v1",
    ),
    Supplier(
        id="google",
        kind="text",
        name="Google Gemini",
        group="international",
        description="Gemini 原生 API · 文字生成",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        protocol="gemini",
    ),
    Supplier(
        id="kimi",
        kind="text",
        name="Kimi（月之暗面）",
        group="domestic",
        description="月之暗面 · OpenAI 兼容",
        base_url="https://api.moonshot.cn/v1",
        chat_options=OpenAIChatOptions(assistant_fields=("content", "reasoning_content")),
    ),
    Supplier(
        id="minimax",
        kind="text",
        name="MiniMax",
        group="domestic",
        description="MiniMax 开放平台 · OpenAI 兼容",
        base_url="https://api.minimax.cn/v1",
        response_format="prompt_json",
        chat_options=OpenAIChatOptions(
            assistant_fields=("content", "reasoning_content"), reasoning_split=True
        ),
    ),
    Supplier(
        id="volcengine",
        kind="text",
        name="火山方舟",
        group="domestic",
        description="豆包大模型 · 支持模型 ID 或接入点 ID",
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        chat_options=OpenAIChatOptions(
            assistant_fields=("content", "reasoning_content", "encrypted_content")
        ),
    ),
    Supplier(
        id="openrouter",
        kind="text",
        name="OpenRouter",
        group="international",
        description="多供应商模型聚合 · 使用明确的模型 ID",
        base_url="https://openrouter.ai/api/v1",
        response_format="json_schema",
        chat_options=OpenAIChatOptions(
            assistant_fields=("content", "reasoning_details"), require_parameters=True
        ),
    ),
    Supplier(
        id="mistral",
        kind="text",
        name="Mistral",
        group="international",
        description="Mistral · OpenAI 兼容",
        base_url="https://api.mistral.ai/openai/v1",
    ),
    Supplier(
        id="qwen",
        kind="image",
        name="阿里云百炼 DashScope 图片",
        group="domestic",
        description="百炼原生 API · 图像生成",
        base_url="https://dashscope.aliyuncs.com/api/v1",
        protocol="dashscope_image",
    ),
    Supplier(
        id="zhipu",
        kind="image",
        name="智谱 CogView",
        group="domestic",
        description="智谱原生 API · 图像生成",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        protocol="cogview",
    ),
    Supplier(
        id="volcengine",
        kind="image",
        name="火山方舟 Seedream",
        group="domestic",
        description="方舟原生 API · 图像生成",
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        protocol="seedream",
    ),
    Supplier(
        id="siliconflow",
        kind="image",
        name="硅基流动 SiliconFlow",
        group="domestic",
        description="硅基流动 API · 图像生成",
        base_url="https://api.siliconflow.cn/v1",
        protocol="siliconflow_image",
    ),
    Supplier(
        id="cloudflare",
        kind="image",
        name="Cloudflare Workers AI",
        group="international",
        description="FLUX.2 · 图片生成与编辑",
        base_url="https://api.cloudflare.com/client/v4/accounts",
        requires_account_id=True,
        protocol="cloudflare_image",
    ),
    Supplier(
        id="openai",
        kind="image",
        name="OpenAI Images",
        group="international",
        description="OpenAI 原生 API · 图像生成",
        base_url="https://api.openai.com/v1",
        protocol="openai_image",
    ),
    Supplier(
        id="google",
        kind="image",
        name="Google Gemini",
        group="international",
        description="Gemini 原生 API · 图像生成",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        protocol="gemini_image",
    ),
    Supplier(
        id="volcengine",
        kind="video",
        name="火山方舟 Seedance",
        group="domestic",
        description="豆包视频生成 · 方舟原生 API",
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        protocol="seedance",
    ),
    Supplier(
        id="zhipu",
        kind="video",
        name="智谱 CogVideoX",
        group="domestic",
        description="智谱原生 API · 视频生成",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        protocol="cogvideo",
    ),
    Supplier(
        id="qwen",
        kind="video",
        name="通义万相 Wan",
        group="domestic",
        description="阿里云百炼 · 万相视频",
        base_url="https://dashscope.aliyuncs.com/api/v1",
        protocol="wan",
    ),
    Supplier(
        id="kling",
        kind="video",
        name="可灵 Kling",
        group="domestic",
        description="可灵原生 API · 视频生成",
        base_url="https://api-beijing.klingai.com",
        protocol="kling",
    ),
    Supplier(
        id="vidu",
        kind="video",
        name="Vidu",
        group="domestic",
        description="生数科技 · 视频生成",
        base_url="https://api.vidu.cn",
        protocol="vidu",
    ),
    Supplier(
        id="minimax",
        kind="video",
        name="MiniMax 海螺",
        group="domestic",
        description="MiniMax 原生 API · 视频生成",
        base_url="https://api.minimaxi.com/v1",
        protocol="minimax_video",
    ),
    Supplier(
        id="google",
        kind="video",
        name="Google Gemini 视频",
        group="international",
        description="Gemini Omni 原生 API · 视频生成",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        protocol="gemini_video",
    ),
    Supplier(
        id="xai",
        kind="video",
        name="xAI Grok Imagine",
        group="international",
        description="xAI 原生 API · 视频生成",
        base_url="https://api.x.ai/v1",
        protocol="xai_video",
    ),
    Supplier(
        id="qwen",
        kind="speech",
        name="通义语音 Qwen TTS",
        group="domestic",
        description="阿里云百炼 · 语音合成",
        base_url="https://dashscope.aliyuncs.com/api/v1",
        protocol="qwen_tts",
    ),
    Supplier(
        id="siliconflow",
        kind="speech",
        name="硅基流动 SiliconFlow",
        group="domestic",
        description="硅基流动 API · 语音合成",
        base_url="https://api.siliconflow.cn/v1",
        protocol="siliconflow_tts",
    ),
    Supplier(
        id="openai",
        kind="speech",
        name="OpenAI Audio",
        group="international",
        description="OpenAI 原生 API · 语音合成",
        base_url="https://api.openai.com/v1",
        protocol="openai_tts",
    ),
)


def supplier_by_id(identifier: str, kind: str = "text") -> Supplier | None:
    return next((row for row in SUPPLIERS if row.id == identifier and row.kind == kind), None)


PROTOCOLS = {
    "text": ("openai_chat", "gemini", "qwen_chat"),
    "image": (
        "openai_image",
        "dashscope_image",
        "cogview",
        "seedream",
        "siliconflow_image",
        "gemini_image",
        "cloudflare_image",
    ),
    "video": (
        "seedance",
        "cogvideo",
        "wan",
        "gemini_video",
        "xai_video",
        "veo",
        "kling",
        "vidu",
        "minimax_video",
    ),
    "speech": ("openai_tts", "siliconflow_tts", "qwen_tts", "qwen_audio_tts"),
}


def chat_options(settings: "Settings") -> OpenAIChatOptions | None:
    preset = supplier_by_id(settings.llm_supplier)
    if (
        preset is not None
        and preset.protocol == settings.llm_protocol == "openai_chat"
        and preset.base_url == settings.llm_base_url
    ):
        return preset.chat_options
    return None
