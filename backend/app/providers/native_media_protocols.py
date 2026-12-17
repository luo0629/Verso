"""Native media request shapes and conservative installed adapter capabilities."""

import base64
import json
import re
from io import BytesIO
from math import floor, gcd
from typing import Literal, cast
from urllib.parse import quote

from PIL import Image, ImageOps
from pydantic import JsonValue

from app.core.errors import DomainError
from app.domain.generation_prompts import fit_prompt_lines, inline_image_guidance
from app.domain.generation_requests import GenerationSpec
from app.domain.media_capabilities import (
    MediaCapabilities,
    NumericParameterRange,
    validate_capabilities,
)
from app.domain.service_models import DEFAULT_IMAGE_PROMPT, ImagePromptPolicy
from app.media.probe import inspect_image
from app.providers.media_submission import MediaImageInput

KINDS: dict[str, Literal["IMAGE", "VIDEO", "AUDIO"]] = {
    "openai_image": "IMAGE",
    "dashscope_image": "IMAGE",
    "cogview": "IMAGE",
    "seedream": "IMAGE",
    "siliconflow_image": "IMAGE",
    "gemini_image": "IMAGE",
    "cloudflare_image": "IMAGE",
    "seedance": "VIDEO",
    "cogvideo": "VIDEO",
    "wan": "VIDEO",
    "veo": "VIDEO",
    "kling": "VIDEO",
    "vidu": "VIDEO",
    "minimax_video": "VIDEO",
    "gemini_video": "VIDEO",
    "xai_video": "VIDEO",
    "qwen_tts": "AUDIO",
    "qwen_audio_tts": "AUDIO",
    "siliconflow_tts": "AUDIO",
    "openai_tts": "AUDIO",
}
ASYNC = frozenset(
    {"seedance", "cogvideo", "wan", "veo", "kling", "vidu", "minimax_video", "xai_video"}
)
PARAMETERS = {
    "openai_image": frozenset({"quality"}),
    "dashscope_image": frozenset(),
    "cogview": frozenset({"quality", "watermark_enabled"}),
    "seedream": frozenset({"watermark"}),
    "siliconflow_image": frozenset({"num_inference_steps", "guidance_scale"}),
    "gemini_image": frozenset(),
    "cloudflare_image": frozenset(),
    "seedance": frozenset({"generate_audio", "watermark"}),
    "cogvideo": frozenset({"quality", "with_audio"}),
    "wan": frozenset({"prompt_extend", "watermark", "audio"}),
    "veo": frozenset(),
    "kling": frozenset(),
    "vidu": frozenset(),
    "minimax_video": frozenset(),
    "gemini_video": frozenset(),
    "xai_video": frozenset(),
    "qwen_tts": frozenset({"voice", "language_type"}),
    "qwen_audio_tts": frozenset({"voice", "speed", "instructions"}),
    "siliconflow_tts": frozenset({"voice", "speed"}),
    "openai_tts": frozenset({"voice", "speed", "instructions"}),
}


NUMERIC_PARAMETER_RANGES: dict[str, dict[str, NumericParameterRange]] = {
    "qwen_audio_tts": {"speed": {"minimum": 0.5, "maximum": 2}},
    "openai_tts": {"speed": {"minimum": 0.25, "maximum": 4}},
    "siliconflow_tts": {"speed": {"minimum": 0.25, "maximum": 4}},
}


FIRST_FRAME_PROTOCOLS = frozenset(
    {"seedance", "cogvideo", "wan", "veo", "kling", "vidu", "minimax_video"}
)
IMAGE_REFERENCE_PROTOCOLS = frozenset(
    {"gemini_image", "dashscope_image", "seedream", "openai_image", "cloudflare_image"}
)
IMAGE_PROBE_COUNTS = {"cloudflare_image": 3}
CAPABILITY_REVISIONS = {"seedance": 3, "cogvideo": 2, "wan": 2, "veo": 2}
FIRST_FRAME_MAX_IMAGE_BYTES = 30 * 1024 * 1024
SEEDANCE_MAX_REQUEST_BYTES = 64 * 1024 * 1024
VIDEO_SIZES = {(1280, 720), (720, 1280), (1920, 1080), (1080, 1920)}
_INLINE_PROMPT_LIMITS = {"cogvideo": 512, "minimax_video": 2000}
_IMAGE_NEGATIVE_LIMITS: dict[str, int | None] = {"dashscope_image": 500, "siliconflow_image": None}


def _video_durations(protocol: str, model: str) -> range | tuple[int, ...] | None:
    if protocol == "seedance":
        return range(2, 13) if "seedance-1-" in model else range(4, 16)
    if protocol == "kling":
        if model.startswith("kling-4"):
            return range(3, 31)
        if model.startswith("kling-3"):
            return range(3, 16)
        return (5, 10)
    if protocol == "vidu":
        if model.startswith("viduq3"):
            return range(1, 17)
        if model.startswith("viduq1"):
            return (5,)
        if model.startswith("vidu2"):
            return (4, 8)
        return range(1, 11)
    if protocol == "minimax_video":
        return (6, 10) if re.search(r"hailuo-(2\.3|02)", model, re.IGNORECASE) else (6,)
    return None


def capabilities(
    protocol: str, model: str | None = None, *, max_reference_images: int | None = None
) -> MediaCapabilities:
    task = KINDS[protocol]
    reference_limit = int(protocol in FIRST_FRAME_PROTOCOLS)
    if (
        task == "IMAGE"
        and protocol in IMAGE_REFERENCE_PROTOCOLS
        and max_reference_images is not None
    ):
        reference_limit = max(0, min(3, max_reference_images))
    durations = _video_durations(protocol, model or "")
    max_side = 1920 if protocol == "cloudflare_image" else 4096
    return MediaCapabilities(
        provider=protocol,
        version=f"{protocol}:{CAPABILITY_REVISIONS.get(protocol, 1)}",
        task_types=frozenset({task}),
        max_reference_images=reference_limit,
        supports_seed=False,
        min_width=256,
        min_height=256,
        max_width=max_side,
        max_height=max_side,
        max_pixels=2048**2 if protocol == "dashscope_image" else max_side**2,
        max_batch_size=1,
        supports_query=protocol in ASYNC,
        supports_cancel=False,
        supports_idempotency=False,
        execution_mode="ASYNC" if protocol in ASYNC else "SYNC",
        max_video_seconds=(max(durations) if durations else 15) if task == "VIDEO" else None,
    )


def validate_media_model(protocol: str, model: str) -> None:
    # This protocol uses the full model ID as three literal path segments.
    if protocol == "cloudflare_image" and not re.fullmatch(
        r"@[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", model
    ):
        raise DomainError("INVALID_SERVICE_MODEL", "模型 ID 应为 @命名空间/组织/模型", 422)


def validate_spec(
    spec: GenerationSpec, reference_count: int = 0, *, max_reference_images: int | None = None
) -> None:
    from app.providers.media_capabilities import resolve_parameters

    task = KINDS[spec.provider]
    validate_media_model(spec.provider, spec.model)
    capability = capabilities(spec.provider, spec.model, max_reference_images=max_reference_images)
    validate_capabilities(capability, spec, task, reference_count)
    output = spec.output_spec
    allowed = {"format"} | (
        {"width", "height"}
        if task == "IMAGE"
        else {"width", "height", "duration_seconds"}
        if task == "VIDEO"
        else {"sample_rate", "channels"}
    )
    if (
        set(spec.parameters) - resolve_parameters(spec.provider, spec.model)
        or set(output) - allowed
    ):
        raise DomainError("PROVIDER_PARAMETERS_UNSUPPORTED", "当前协议不支持这些参数", 422)
    for key, value in spec.parameters.items():
        if key in {
            "watermark",
            "watermark_enabled",
            "with_audio",
            "generate_audio",
            "prompt_extend",
            "audio",
        }:
            valid = type(value) is bool
        elif key in {"voice", "language_type", "quality", "instructions"}:
            valid = isinstance(value, str) and 0 < len(value) <= (
                2000 if key == "instructions" else 160
            )
        elif key == "speed":
            limits = NUMERIC_PARAMETER_RANGES[spec.provider][key]
            valid = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and limits["minimum"] <= value <= limits["maximum"]
            )
        elif key == "num_inference_steps":
            valid = type(value) is int and 1 <= value <= 100
        else:
            valid = (
                isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 30
            )
        if not valid:
            raise DomainError("PROVIDER_PARAMETERS_UNSUPPORTED", "服务商参数值不受支持", 422)
    if task == "AUDIO":
        if not spec.parameters.get("voice"):
            raise DomainError("PROVIDER_VOICE_REQUIRED", "语音任务需要选择该模型支持的音色", 422)
        if (
            output.get("format", "wav") not in {"wav", "mp3", "opus", "flac"}
            or output.get("channels", 1) != 1
        ):
            raise DomainError("PROVIDER_PARAMETERS_UNSUPPORTED", "语音输出格式不受支持", 422)
        if spec.provider in {"qwen_tts", "qwen_audio_tts"} and (
            output.get("format", "wav") != "wav" or "sample_rate" in output
        ):
            raise DomainError(
                "PROVIDER_PARAMETERS_UNSUPPORTED", "通义语音使用模型原生 WAV 和采样率", 422
            )
        if "sample_rate" in output and (
            spec.provider != "siliconflow_tts"
            or output["sample_rate"] not in {8000, 16000, 24000, 32000, 44100, 48000}
        ):
            raise DomainError("PROVIDER_PARAMETERS_UNSUPPORTED", "当前协议不支持该采样率", 422)
        if spec.provider == "siliconflow_tts" and spec.model in {
            "FunAudioLLM/CosyVoice2-0.5B",
            "fnlp/MOSS-TTSD-v0.5",
        }:
            sample_rates = {
                "wav": {8000, 16000, 24000, 32000, 44100},
                "mp3": {32000, 44100},
                "opus": {48000},
            }
            kind = cast(str, output.get("format", "wav"))
            if kind not in sample_rates or (
                "sample_rate" in output and output["sample_rate"] not in sample_rates[kind]
            ):
                raise DomainError(
                    "PROVIDER_PARAMETERS_UNSUPPORTED",
                    "当前 SiliconFlow 模型不支持该音频格式或采样率",
                    422,
                )
    elif task == "VIDEO":
        duration = output.get("duration_seconds")
        if (
            type(duration) is not int
            or not 1 <= duration <= (capability.max_video_seconds or 0)
            or output.get("format", "mp4") != "mp4"
        ):
            raise DomainError(
                "PROVIDER_DURATION_UNSUPPORTED", "视频任务需要明确整数秒时长及 MP4 输出", 422
            )
        width, height = cast(int, output["width"]), cast(int, output["height"])
        if (width, height) not in VIDEO_SIZES:
            raise DomainError(
                "PROVIDER_SIZE_UNSUPPORTED", "当前视频适配支持 720p 或 1080p 横竖屏", 422
            )
        if spec.provider == "veo" and duration not in {4, 6, 8}:
            raise DomainError("PROVIDER_DURATION_UNSUPPORTED", "Veo 协议仅支持 4、6、8 秒", 422)
        if spec.provider == "veo" and min(width, height) == 1080 and duration != 8:
            raise DomainError("PROVIDER_DURATION_UNSUPPORTED", "Veo 1080p 输出需要 8 秒", 422)
        if spec.provider == "cogvideo":
            legacy = spec.model in {"cogvideox-2", "cogvideox-flash"}
            if duration not in ({5} if legacy else {5, 10}):
                raise DomainError(
                    "PROVIDER_DURATION_UNSUPPORTED", "当前 CogVideo 模型不支持该时长", 422
                )
            if legacy and min(width, height) != 1080:
                raise DomainError(
                    "PROVIDER_SIZE_UNSUPPORTED", "当前 CogVideo 模型需要 1080p 输出", 422
                )
        durations = _video_durations(spec.provider, spec.model)
        if durations is not None and duration not in durations:
            raise DomainError("PROVIDER_DURATION_UNSUPPORTED", "当前视频模型不支持该时长", 422)
        if spec.provider == "seedance" and (
            any(marker in spec.model for marker in ("seedance-2-0-fast", "seedance-2-0-mini"))
            and min(width, height) != 720
        ):
            raise DomainError("PROVIDER_SIZE_UNSUPPORTED", "当前 Seedance 模型需要 720p 输出", 422)
        if spec.provider == "gemini_video" and duration < 3:
            raise DomainError("PROVIDER_DURATION_UNSUPPORTED", "Gemini 视频最短 3 秒", 422)
        if spec.provider == "wan":
            if spec.model.startswith("wan2.7-"):
                valid_duration = duration >= 2
            elif spec.model.startswith(("wan2.1-", "wan2.2-")):
                valid_duration = duration == 5
            else:
                valid_duration = duration in (
                    {5, 10, 15} if spec.model.startswith("wan2.6-") else {5, 10}
                )
            if not valid_duration:
                raise DomainError("PROVIDER_DURATION_UNSUPPORTED", "当前万相模型不支持该时长", 422)
    elif output.get("format", "png") not in {"png", "jpeg", "jpg"}:
        raise DomainError("PROVIDER_PARAMETERS_UNSUPPORTED", "图像输出仅支持 PNG 或 JPEG", 422)
    elif spec.provider == "dashscope_image":
        if output.get("format", "png") != "png":
            raise DomainError("PROVIDER_PARAMETERS_UNSUPPORTED", "百炼生图使用 PNG 输出", 422)
        width, height = cast(int, output["width"]), cast(int, output["height"])
        if width * height < 512**2 or max(width, height) > 8 * min(width, height):
            raise DomainError(
                "PROVIDER_SIZE_UNSUPPORTED",
                "百炼生图至少需要 262144 像素且宽高比须在 1:8 至 8:1",
                422,
            )


def fitting_video_spec(spec: GenerationSpec, *, min_seconds: int, portrait: bool) -> GenerationSpec:
    """Choose the shortest accepted native clip that can cover a planned shot."""
    maximum = floor(capabilities(spec.provider, spec.model).max_video_seconds or 0)
    sizes = sorted(size for size in VIDEO_SIZES if (size[1] > size[0]) == portrait)
    for seconds in range(min_seconds, maximum + 1):
        for width, height in sizes:
            candidate = spec.model_copy(
                update={
                    "output_spec": {
                        "width": width,
                        "height": height,
                        "format": "mp4",
                        "duration_seconds": seconds,
                    }
                }
            )
            try:
                validate_spec(candidate, 1)
            except DomainError as error:
                if error.code not in {"PROVIDER_DURATION_UNSUPPORTED", "PROVIDER_SIZE_UNSUPPORTED"}:
                    raise
            else:
                return candidate
    raise DomainError(
        "SHORT_DRAMA_VIDEO_FORMAT_UNSUPPORTED", "当前视频服务无法覆盖镜头时长和画幅", 409
    )


def validate_reference_image(
    image: MediaImageInput, *, role: Literal["first_frame", "reference_image"]
) -> None:
    label = "首帧" if role == "first_frame" else "参考图"
    if (
        not isinstance(image, MediaImageInput)
        or image.role != role
        or image.media_type not in {"image/png", "image/jpeg"}
        or not isinstance(image.data, bytes)
        or not 0 < len(image.data) < FIRST_FRAME_MAX_IMAGE_BYTES
    ):
        raise DomainError(
            "PROVIDER_REFERENCES_UNSUPPORTED", f"{label}需要一张小于 30 MiB 的静态 PNG/JPEG", 422
        )
    try:
        details = inspect_image(image.data, image.media_type)
    except (ValueError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise DomainError(
            "PROVIDER_REFERENCES_UNSUPPORTED",
            f"{label}须完整、静态，最长边不超过 4096 且最多 400 万像素",
            422,
        ) from None
    width, height = details["width"], details["height"]
    if not (
        300 <= width <= 6000
        and 300 <= height <= 6000
        and 2 * height <= 5 * width
        and 2 * width <= 5 * height
    ):
        raise DomainError(
            "PROVIDER_REFERENCES_UNSUPPORTED",
            f"{label}宽高须至少 300 像素，比例介于 0.4 与 2.5",
            422,
        )


def _reference_thumbnail(image: MediaImageInput) -> bytes:
    validate_reference_image(image, role="reference_image")
    with Image.open(BytesIO(image.data)) as source, BytesIO() as buffer:
        with ImageOps.exif_transpose(source) as oriented:
            # Workers AI requires reference images smaller than 512 x 512.
            oriented.thumbnail((496, 496), Image.Resampling.LANCZOS)
            oriented.convert("RGB").save(buffer, format="PNG")
        return buffer.getvalue()


def reference_image_encoding(
    image: MediaImageInput, *, role: Literal["first_frame", "reference_image"]
) -> tuple[str, str, str]:
    validate_reference_image(image, role=role)
    raw_base64 = base64.b64encode(image.data).decode()
    return image.media_type, raw_base64, f"data:{image.media_type};base64,{raw_base64}"


def first_frame_image(image: MediaImageInput) -> tuple[str, str, str]:
    return reference_image_encoding(image, role="first_frame")


def _prompt_with_negatives(prompt: str, negative: str | None, limit: int | None) -> str:
    suffix = f"\nAvoid:\n{negative}" if negative else ""
    if limit is None:
        return prompt + suffix
    # Keep the negative suffix while reserving space for the positive prompt.
    suffix_budget = max(limit // 2, limit - len(prompt))
    if len(suffix) > suffix_budget:
        suffix = "\nAvoid:\n" + fit_prompt_lines(
            (negative or "").splitlines(), suffix_budget - len("\nAvoid:\n")
        )
    remaining = limit - len(suffix)
    if len(prompt) > remaining:
        # A single field uses the protocol's raw character budget. Structured beats share it.
        prompt = (
            fit_prompt_lines(prompt.splitlines(), remaining)
            if "\n" in prompt
            else prompt[:remaining]
        )
    return prompt + suffix


def _image_prompt_fields(spec: GenerationSpec, policy: ImagePromptPolicy) -> tuple[str, str]:
    """Render only the outgoing request, preserving both original prompts in the manifest."""
    prompt = spec.prompt
    negative = (spec.negative_prompt or "").strip()
    limit = policy.max_prompt_length
    separate = policy.supports_negative_prompt and spec.provider in _IMAGE_NEGATIVE_LIMITS
    if not negative or separate:
        if limit and len(prompt) > limit:
            prompt = fit_prompt_lines(prompt.splitlines(), limit)
        field_limit = policy.max_negative_prompt_length or _IMAGE_NEGATIVE_LIMITS.get(spec.provider)
        if field_limit and len(negative) > field_limit:
            negative = fit_prompt_lines(negative.splitlines(), field_limit)
        return prompt, negative

    marker = "\n【禁止事项】\n"
    guidance = inline_image_guidance(negative)
    if limit and len(prompt + guidance + marker + negative) > limit:
        # Keep authored instructions ahead of optional restatements. Budget for the label too.
        guidance = ""
        available = limit - len(marker)
        budget = max(available // 2, available - len(prompt))
        if len(negative) > budget:
            negative = fit_prompt_lines(negative.splitlines(), budget)
        if len(prompt) > available - len(negative):
            prompt = fit_prompt_lines(prompt.splitlines(), available - len(negative))
    return prompt + guidance + marker + negative, ""


def submission(
    spec: GenerationSpec,
    image_inputs: tuple[MediaImageInput, ...] = (),
    *,
    max_reference_images: int | None = None,
    image_prompt: ImagePromptPolicy = DEFAULT_IMAGE_PROMPT,
) -> tuple[str, dict, dict]:
    """Return a relative API path, ephemeral body and non-secret protocol headers."""
    validate_spec(spec, len(image_inputs), max_reference_images=max_reference_images)
    protocol, output = spec.provider, spec.output_spec
    task = KINDS[protocol]
    prompt = spec.prompt
    if task != "IMAGE" and protocol not in {"wan", "veo"}:
        prompt = _prompt_with_negatives(
            prompt, spec.negative_prompt, _INLINE_PROMPT_LIMITS.get(protocol)
        )
    model = quote(spec.model.removeprefix("models/"), safe="")
    params = dict(spec.parameters)
    if task == "IMAGE":
        prompt, negative = _image_prompt_fields(spec, image_prompt)
        if protocol == "cloudflare_image":
            fields: dict = {
                "prompt": (None, prompt),
                "width": (None, str(output["width"])),
                "height": (None, str(output["height"])),
            }
            for index, image in enumerate(image_inputs):
                fields[f"input_image_{index}"] = (
                    f"reference-{index}.png",
                    _reference_thumbnail(image),
                    "image/png",
                )
            return f"/ai/run/{spec.model}", fields, {}
        encoded = [
            reference_image_encoding(image, role="reference_image")
            for image in image_inputs
            if protocol != "openai_image"
        ]
        if protocol == "dashscope_image":
            message_content = [{"image": url} for _, _, url in encoded]
            message_content.append({"text": prompt})
            image_parameters: dict[str, JsonValue] = {
                "size": f"{output['width']}*{output['height']}"
            }
            if negative:
                image_parameters["negative_prompt"] = negative
            return (
                "/services/aigc/multimodal-generation/generation",
                {
                    "model": spec.model,
                    "input": {"messages": [{"role": "user", "content": message_content}]},
                    "parameters": image_parameters,
                },
                {},
            )
        size = f"{output['width']}x{output['height']}"
        body: dict = {"model": spec.model, "prompt": prompt, "size": size, **params}
        if protocol == "openai_image":
            body.update(
                n=1, output_format="jpeg" if output.get("format") in {"jpeg", "jpg"} else "png"
            )
            if image_inputs:
                for image in image_inputs:
                    validate_reference_image(image, role="reference_image")
                files = [
                    (
                        f"reference-{i}.{'png' if item.media_type == 'image/png' else 'jpg'}",
                        item.data,
                        item.media_type,
                    )
                    for i, item in enumerate(image_inputs, 1)
                ]
                body["image"] = files[0] if len(files) == 1 else files
                return "/images/edits", body, {}
        elif protocol == "seedream":
            body["response_format"] = "b64_json"
            if encoded:
                urls: list[JsonValue] = [url for _, _, url in encoded]
                body["image"] = urls[0] if len(urls) == 1 else urls
        elif protocol == "siliconflow_image":
            body.pop("size")
            body["image_size"] = size
            if negative:
                body["negative_prompt"] = negative
        elif protocol == "gemini_image":
            width, height = cast(int, output["width"]), cast(int, output["height"])
            divisor = gcd(width, height)
            parts: list[dict[str, JsonValue]] = [
                {"inlineData": {"mimeType": kind, "data": raw}} for kind, raw, _ in encoded
            ]
            parts.append({"text": prompt})
            return (
                f"/models/{model}:generateContent",
                {
                    "contents": [{"parts": parts}],
                    "generationConfig": {
                        "responseModalities": ["TEXT", "IMAGE"],
                        "imageConfig": {"aspectRatio": f"{width // divisor}:{height // divisor}"},
                    },
                },
                {},
            )
        return "/images/generations", body, {}
    if task == "AUDIO":
        kind = output.get("format", "wav")
        if protocol == "qwen_audio_tts":
            audio = {"text": prompt, "voice": params["voice"], "format": kind}
            if "speed" in params:
                audio["rate"] = params["speed"]
            if "instructions" in params:
                audio["instruction"] = params["instructions"]
            return (
                "/services/audio/tts/SpeechSynthesizer",
                {"model": spec.model, "input": audio},
                {},
            )
        if protocol == "qwen_tts":
            return (
                "/services/aigc/multimodal-generation/generation",
                {"model": spec.model, "input": {"text": prompt, **params}},
                {},
            )
        body = {"model": spec.model, "input": prompt, "response_format": kind, **params}
        if "sample_rate" in output:
            body["sample_rate"] = output["sample_rate"]
        return "/audio/speech", body, {}
    width, height = cast(int, output["width"]), cast(int, output["height"])
    ratio = "16:9" if width > height else "9:16"
    resolution = "1080p" if min(width, height) == 1080 else "720p"
    duration = output["duration_seconds"]
    media_type, raw_base64, data_url = (
        first_frame_image(image_inputs[0]) if image_inputs else ("", "", "")
    )
    if protocol == "seedance":
        content: list[JsonValue] = [{"type": "text", "text": prompt}]
        if data_url:
            content.append(
                {"type": "image_url", "image_url": {"url": data_url}, "role": "first_frame"}
            )
        body = {
            "model": spec.model,
            "content": content,
            "ratio": ratio,
            "resolution": resolution,
            "duration": duration,
            **params,
        }
        if len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) > (
            SEEDANCE_MAX_REQUEST_BYTES
        ):
            raise DomainError("PROVIDER_REFERENCES_UNSUPPORTED", "视频请求超出 64 MiB 上限", 422)
        return "/contents/generations/tasks", body, {}
    if protocol == "cogvideo":
        body = {"model": spec.model, "prompt": prompt, "size": f"{width}x{height}", **params}
        if data_url:
            body["image_url"] = data_url
        if spec.model not in {"cogvideox-2", "cogvideox-flash"}:
            body["duration"] = duration
        return "/videos/generations", body, {}
    if protocol == "wan":
        inputs: dict[str, JsonValue] = {"prompt": prompt}
        if spec.negative_prompt:
            inputs["negative_prompt"] = spec.negative_prompt[:500]
        model = spec.model
        modern = model.startswith("wan2.7-")
        if data_url:
            model = model.replace("-t2v", "-i2v", 1)
            size_parameters = {"resolution": resolution.upper()}
            if modern:
                inputs["media"] = [{"type": "first_frame", "url": data_url}]
            else:
                inputs["img_url"] = data_url
        elif modern:
            size_parameters = {"resolution": resolution.upper(), "ratio": ratio}
        else:
            size_parameters = {"size": f"{width}*{height}"}
        return (
            "/services/aigc/video-generation/video-synthesis",
            {
                "model": model,
                "input": inputs,
                "parameters": {**size_parameters, "duration": duration, **params},
            },
            {"X-DashScope-Async": "enable"},
        )
    if protocol == "veo":
        instance: dict[str, JsonValue] = {"prompt": prompt}
        if data_url:
            instance["image"] = {"bytesBase64Encoded": raw_base64, "mimeType": media_type}
        parameters = {"aspectRatio": ratio, "durationSeconds": duration, "resolution": resolution}
        if spec.negative_prompt:
            parameters["negativePrompt"] = spec.negative_prompt
        return (
            f"/models/{model}:predictLongRunning",
            {"instances": [instance], "parameters": parameters},
            {},
        )
    if protocol == "kling":
        model = quote(spec.model, safe="")
        if model in {".", ".."}:
            raise DomainError("INVALID_SERVICE_MODEL", "请填写有效的模型 ID", 422)
        settings = {"resolution": resolution, "duration": duration}
        if data_url:
            return (
                f"/image-to-video/{model}",
                {
                    "contents": [
                        {"type": "prompt", "text": prompt},
                        {"type": "first_frame", "url": raw_base64},
                    ],
                    "settings": settings,
                },
                {},
            )
        settings["aspect_ratio"] = ratio
        return f"/text-to-video/{model}", {"prompt": prompt, "settings": settings}, {}
    if protocol == "vidu":
        body = {"model": spec.model, "prompt": prompt, "duration": duration}
        if data_url:
            body["images"] = [data_url]
            return "/ent/v2/img2video", body, {}
        body["aspect_ratio"] = ratio
        return "/ent/v2/text2video", body, {}
    if protocol == "minimax_video":
        body = {"model": spec.model, "prompt": prompt, "duration": duration}
        if data_url:
            body["first_frame_image"] = data_url
        return "/video_generation", body, {}
    if protocol == "gemini_video":
        return (
            "/interactions",
            {
                "model": spec.model,
                "input": prompt,
                "background": False,
                "store": False,
                "response_format": {
                    "type": "video",
                    "delivery": "uri",
                    "duration": f"{duration}s",
                    "resolution": resolution,
                    "aspect_ratio": ratio,
                },
            },
            {},
        )
    return (
        "/videos/generations",
        {
            "model": spec.model,
            "prompt": prompt,
            "aspect_ratio": ratio,
            "resolution": resolution,
            "duration": duration,
        },
        {},
    )


def query_path(protocol: str, request_id: str) -> str:
    identity = quote(request_id, safe="")
    if protocol == "seedance":
        return "/contents/generations/tasks/" + identity
    if protocol == "cogvideo":
        return "/async-result/" + identity
    if protocol == "wan":
        return "/tasks/" + identity
    if protocol == "kling":
        return "/tasks?task_ids=" + identity
    if protocol == "vidu":
        if identity in {".", ".."}:
            raise ValueError("Invalid task identity")
        return "/ent/v2/tasks/" + identity + "/creations"
    if protocol == "minimax_video":
        return "/query/video_generation?task_id=" + identity
    if protocol == "veo":
        encoded = request_id.removeprefix("op_")
        name = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        if not re.fullmatch(r"(?:models/[A-Za-z0-9_-]+/)?operations/[A-Za-z0-9_-]+", name):
            raise ValueError("Invalid operation identity")
        return "/" + name
    return "/videos/" + identity
