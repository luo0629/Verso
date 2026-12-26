"""Actual native wire adapters exercised with HTTP transports and private objects."""

import base64
import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from email import policy as email_policy
from email.parser import BytesParser
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr
from test_agent_model import FinalResult, model_request
from test_agent_model import model_service as model_service
from test_asset_versions import image_bytes

from app.core.errors import DomainError
from app.domain.agent_model import (
    AgentModelCapabilities,
)
from app.domain.generation_requests import GenerationSpec
from app.domain.model_gateway import GatewayFailure
from app.domain.service_models import ImagePromptPolicy, ServiceModelPolicy
from app.domain.versions import digest
from app.providers import native_media, native_media_protocols
from app.providers.image_capability_probe import probe_image_reference_capability
from app.providers.media_query import ProviderLookup
from app.providers.media_submission import MediaImageInput, MediaSubmission
from app.providers.native_media import MediaConnection, NativeMediaProvider
from app.providers.native_media_protocols import ASYNC, KINDS
from app.providers.native_media_protocols import submission as media_submission

CANARY = "native-http-private-key"


@pytest.mark.parametrize(
    "protocol,model,duration,height,valid",
    [
        ("cogvideo", "cogvideox-3", 6, 720, False),
        ("cogvideo", "cogvideox-3", 5, 720, True),
        ("cogvideo", "cogvideox-flash", 5, 720, False),
        ("cogvideo", "cogvideox-flash", 5, 1080, True),
        ("seedance", "doubao-seedance-1-0-pro", 13, 720, False),
        ("seedance", "doubao-seedance-1-0-pro", 2, 720, True),
        ("seedance", "doubao-seedance-2-0", 2, 720, False),
        ("seedance", "doubao-seedance-2-0", 4, 720, True),
        ("seedance", "doubao-seedance-2-0-fast", 6, 1080, False),
        ("seedance", "doubao-seedance-2-0-fast", 6, 720, True),
        ("wan", "wan2.1-t2v-turbo", 10, 720, False),
        ("wan", "wan2.1-t2v-turbo", 5, 720, True),
        ("wan", "wan2.5-t2v-preview", 15, 720, False),
        ("wan", "wan2.5-t2v-preview", 10, 720, True),
        ("wan", "wan2.6-t2v", 15, 720, True),
        ("wan", "wan2.7-t2v", 2, 720, True),
        ("wan", "wan2.7-t2v", 1, 720, False),
        ("veo", "veo-3.1-generate-preview", 6, 1080, False),
        ("veo", "veo-3.1-generate-preview", 8, 1080, True),
        ("kling", "kling-4.0", 30, 720, True),
        ("kling", "kling-4.0", 31, 720, False),
        ("kling", "kling-4.0", 2, 720, False),
        ("kling", "kling-3.0", 3, 720, True),
        ("kling", "kling-3.0", 16, 720, False),
        ("kling", "kling-2.6", 10, 720, True),
        ("kling", "kling-2.6", 6, 720, False),
        ("vidu", "viduq3-pro", 16, 720, True),
        ("vidu", "viduq3-pro", 17, 720, False),
        ("vidu", "viduq2", 1, 720, True),
        ("vidu", "viduq2", 11, 720, False),
        ("vidu", "viduq1", 4, 720, False),
        ("vidu", "viduq1", 5, 720, True),
        ("vidu", "vidu2.0", 4, 720, True),
        ("vidu", "vidu2.0", 6, 720, False),
        ("vidu", "vidu2.0", 8, 720, True),
        ("minimax_video", "MiniMax-Hailuo-2.3", 10, 720, True),
        ("minimax_video", "MiniMax-Hailuo-02", 10, 720, True),
        ("minimax_video", "MiniMax-Hailuo-02", 8, 720, False),
        ("minimax_video", "T2V-01", 6, 720, True),
        ("minimax_video", "T2V-01", 10, 720, False),
    ],
)
def test_native_video_rejects_known_model_parameter_mismatches_before_io(
    protocol, model, duration, height, valid
):
    spec = GenerationSpec(
        provider=protocol,
        model=model,
        model_config_version="test-config:1",
        prompt="synthetic video",
        prompt_version="test:1",
        output_spec={
            "width": 1920 if height == 1080 else 1280,
            "height": height,
            "duration_seconds": duration,
            "format": "mp4",
        },
    )
    if not valid:
        with pytest.raises(DomainError) as error:
            media_submission(spec)
        assert error.value.code in {"PROVIDER_DURATION_UNSUPPORTED", "PROVIDER_SIZE_UNSUPPORTED"}
    else:
        _, body, _ = media_submission(spec)
        if model == "cogvideox-flash":
            assert "duration" not in body


def native_request(settings, tmp_path, protocol):
    settings.asset_storage_path = tmp_path / "native-objects"
    settings.asset_storage_path.mkdir(exist_ok=True)
    task = KINDS[protocol]
    configuration = {
        "provider": protocol,
        "protocol": protocol,
        "model": "@cf/black-forest-labs/flux-2-klein-4b"
        if protocol == "cloudflare_image"
        else "native-model",
        "base_url": "https://api.example/v1",
    }
    configuration["configuration_version"] = digest(configuration)
    output = (
        {"width": 1024, "height": 1024, "format": "png"}
        if task == "IMAGE"
        else (
            {
                "width": 1280,
                "height": 720,
                "duration_seconds": 5 if protocol in {"wan", "cogvideo", "kling"} else 6,
                "format": "mp4",
            }
            if task == "VIDEO"
            else {"format": "wav"}
        )
    )
    spec = GenerationSpec(
        provider=protocol,
        model=configuration["model"],
        model_config_version=configuration["configuration_version"],
        prompt="synthetic prompt",
        prompt_version="test:1",
        output_spec=output,
        parameters={"voice": "test-voice"} if task == "AUDIO" else {},
    )
    request = MediaSubmission(
        uuid4(),
        uuid4(),
        uuid4(),
        {
            "context": {
                "generation": spec.model_dump(mode="json"),
                "provider_configuration": configuration,
            }
        },
        None,
    )
    return MediaConnection(configuration, CANARY), request


@pytest.mark.parametrize(
    "protocol", ["openai_image", "cogview", "seedream", "siliconflow_image", "gemini_image"]
)
def test_native_images_wire_private_download_and_durable_handle(settings, tmp_path, protocol):
    connection, request = native_request(settings, tmp_path, protocol)
    data = image_bytes("PNG", (1024, 1024))
    calls = []

    def handler(req):
        calls.append(req)
        if req.method == "GET":
            assert str(req.url) == "https://cdn.example/image?signature=ephemeral-secret"
            assert "authorization" not in req.headers and "x-goog-api-key" not in req.headers
            return httpx.Response(200, content=data)
        body = json.loads(req.content)
        if protocol == "gemini_image":
            assert req.url.path == "/v1/models/native-model:generateContent"
            assert req.headers["x-goog-api-key"] == CANARY
            assert body["generationConfig"]["imageConfig"]["aspectRatio"] == "1:1"
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "data": base64.b64encode(data).decode(),
                                            "mimeType": "image/png",
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        assert req.url.path == "/v1/images/generations"
        assert req.headers["authorization"] == "Bearer " + CANARY
        assert body["model"] == "native-model"
        assert body.get("image_size" if protocol == "siliconflow_image" else "size") == "1024x1024"
        if protocol == "openai_image":
            assert body["n"] == 1 and body["output_format"] == "png"
        if protocol == "seedream":
            assert body["response_format"] == "b64_json"
        field = "images" if protocol == "siliconflow_image" else "data"
        return httpx.Response(
            200, json={field: [{"url": "https://cdn.example/image?signature=ephemeral-secret"}]}
        )

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    receipt = provider.submit(request)
    assert receipt.status == "SUCCEEDED" and receipt.result is not None
    serialized = receipt.model_dump_json()
    assert CANARY not in serialized and "ephemeral-secret" not in serialized
    handle = receipt.result.output_handles[0]
    assert provider.download(request, handle, 1024**2).data == data
    other = MediaSubmission(
        uuid4(), request.attempt_id, request.input_manifest_id, request.snapshot, None
    )
    with pytest.raises(DomainError):
        provider.download(other, handle, 1024**2)
    assert len(calls) in {1, 2}


@pytest.mark.parametrize(
    "protocol", [protocol for protocol, task in KINDS.items() if task == "IMAGE"]
)
@pytest.mark.parametrize("declared", [False, True])
def test_native_image_submission_respects_negative_field_support(
    settings, tmp_path, protocol, declared
):
    _, request = native_request(settings, tmp_path, protocol)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    with_negative = spec.model_copy(update={"negative_prompt": "写实摄影，多格分镜，空白画面"})

    policy = ImagePromptPolicy(supports_negative_prompt=declared)
    submission = media_submission(with_negative, image_prompt=policy)
    _, body, _ = submission
    assert media_submission(spec, image_prompt=policy) == media_submission(spec)
    if not declared:
        assert submission == media_submission(with_negative)
    if declared and protocol == "dashscope_image":
        assert body["parameters"]["negative_prompt"] == with_negative.negative_prompt
    elif declared and protocol == "siliconflow_image":
        assert body["negative_prompt"] == with_negative.negative_prompt
    else:
        assert submission != media_submission(spec)
        assert "negative_prompt" not in body and "negative_prompt" not in body.get("parameters", {})
    if protocol == "dashscope_image":
        prompt = body["input"]["messages"][0]["content"][0]["text"]
    elif protocol == "gemini_image":
        prompt = body["contents"][0]["parts"][0]["text"]
    elif protocol == "cloudflare_image":
        prompt = body["prompt"][1]
    else:
        prompt = body["prompt"]
    if declared and protocol in {"dashscope_image", "siliconflow_image"}:
        assert prompt == spec.prompt
    else:
        assert prompt.startswith(spec.prompt + "\n【画面要求】")
        assert "单幅画面铺满画布" in prompt
        assert prompt.endswith("\n【禁止事项】\n" + with_negative.negative_prompt)
        assert prompt.count(with_negative.negative_prompt) == 1


def test_workers_ai_multipart_generation_and_reference_probe(settings, tmp_path):
    connection, request = native_request(settings, tmp_path, "cloudflare_image")
    data = image_bytes("JPEG", (1024, 1024))
    calls = []

    def handler(req):
        assert req.method == "POST"
        assert req.url.path == "/v1/ai/run/@cf/black-forest-labs/flux-2-klein-4b"
        assert req.headers["Authorization"] == f"Bearer {CANARY}"
        content_type = req.headers["Content-Type"]
        assert content_type.startswith("multipart/form-data; boundary=")
        message = BytesParser(policy=email_policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + req.content
        )
        fields = {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in message.iter_parts()
        }
        assert fields["width"] == fields["height"] == b"1024"
        calls.append(fields)
        return httpx.Response(
            200, json={"success": True, "result": {"image": base64.b64encode(data).decode()}}
        )

    transport = httpx.MockTransport(handler)
    provider = NativeMediaProvider(settings, connection, transport=transport)
    receipt = provider.submit(request)
    assert receipt.status == "SUCCEEDED"
    assert provider.download(request, receipt.result.output_handles[0], 1024**2).data == data
    assert list(calls[0]) == ["prompt", "width", "height"]
    assert probe_image_reference_capability(settings, connection, transport=transport) == 3
    assert list(calls[1]) == [
        "prompt",
        "width",
        "height",
        "input_image_0",
        "input_image_1",
        "input_image_2",
    ]
    for i, color in enumerate([(232, 168, 103), (120, 198, 132), (207, 113, 155)]):
        with Image.open(BytesIO(calls[1][f"input_image_{i}"])) as image:
            assert image.format == "PNG" and max(image.size) < 512
            assert image.getpixel((200, 200)) == color
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    ref = MediaImageInput("reference_image", "image/jpeg", data)
    with pytest.raises(DomainError) as rejected:
        media_submission(spec, (ref,))
    assert rejected.value.code == "PROVIDER_REFERENCES_UNSUPPORTED"
    assert provider.capabilities.fit_size(2160, 3840) == (1080, 1920)


@pytest.mark.parametrize(
    "response",
    [
        {"success": False, "errors": [{"code": 1000}]},
        {"success": True, "result": {}},
        {"success": True, "result": {"image": "https://unexpected.example/"}},
        {"success": True, "result": {"image": "not base64"}},
    ],
)
def test_workers_ai_rejects_invalid_results(settings, tmp_path, response):
    connection, request = native_request(settings, tmp_path, "cloudflare_image")

    def handler(req):
        assert req.method == "POST"
        return httpx.Response(200, json=response)

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    with pytest.raises(GatewayFailure) as error:
        provider.submit(request)
    assert error.value.code == ("INPUT_INVALID" if not response["success"] else "INVALID_RESPONSE")


@pytest.mark.parametrize("limit", [16, 64, 256])
def test_image_prompt_budget_keeps_authored_text_and_constraints(settings, tmp_path, limit):
    _, request = native_request(settings, tmp_path, "dashscope_image")
    original = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    prompt = "首" + "人物" * 300 + "尾"
    negative = "禁" + "水印" * 300 + "字"
    spec = original.model_copy(update={"prompt": prompt, "negative_prompt": negative})
    policy = ImagePromptPolicy(max_prompt_length=limit)
    _, body, _ = media_submission(spec, image_prompt=policy)
    text = body["input"]["messages"][0]["content"][0]["text"]
    assert len(text) <= limit
    positive, constraints = text.split("\n【禁止事项】\n")
    assert positive.startswith("首") and positive.endswith("尾")
    assert constraints.startswith("禁") and constraints.endswith("字")
    assert "negative_prompt" not in body["parameters"]
    assert (spec.prompt, spec.negative_prompt) == (prompt, negative)

    separate = ImagePromptPolicy(
        supports_negative_prompt=True, max_prompt_length=limit, max_negative_prompt_length=24
    )
    _, body, _ = media_submission(spec, image_prompt=separate)
    assert len(body["input"]["messages"][0]["content"][0]["text"]) == limit
    assert len(body["parameters"]["negative_prompt"]) == 24
    blank = spec.model_copy(update={"negative_prompt": "   "})
    _, body, _ = media_submission(blank, image_prompt=policy)
    assert "negative_prompt" not in body["parameters"]
    assert len(body["input"]["messages"][0]["content"][0]["text"]) == limit


@pytest.mark.parametrize(
    "protocol", ["gemini_image", "dashscope_image", "seedream", "openai_image"]
)
def test_native_image_reference_wire_and_limits(settings, tmp_path, protocol):
    _, request = native_request(settings, tmp_path, protocol)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    data = image_bytes("PNG", (600, 400))
    image = MediaImageInput("reference_image", "image/png", data)
    encoded = base64.b64encode(data).decode()
    data_url = f"data:image/png;base64,{encoded}"

    path, body, _ = media_submission(spec, (image,), max_reference_images=1)
    if protocol == "openai_image":
        assert path == "/images/edits"
        assert body["image"] == ("reference-1.png", data, "image/png")
    elif protocol == "gemini_image":
        assert body["contents"][0]["parts"] == [
            {"inlineData": {"mimeType": "image/png", "data": encoded}},
            {"text": spec.prompt},
        ]
    elif protocol == "dashscope_image":
        assert body["input"]["messages"][0]["content"] == [
            {"image": data_url},
            {"text": spec.prompt},
        ]
    else:
        assert body["image"] == data_url
        assert body["prompt"] == spec.prompt

    assert native_media_protocols.capabilities(protocol).max_reference_images == 0
    assert (
        native_media_protocols.capabilities(protocol, max_reference_images=9).max_reference_images
        == 3
    )
    _, multiple, _ = media_submission(spec, (image, image), max_reference_images=2)
    if protocol == "openai_image":
        assert multiple["image"] == [body["image"], ("reference-2.png", data, "image/png")]
    elif protocol == "gemini_image":
        assert multiple["contents"][0]["parts"][:-1] == body["contents"][0]["parts"][:1] * 2
    elif protocol == "dashscope_image":
        assert multiple["input"]["messages"][0]["content"][:-1] == [{"image": data_url}] * 2
    else:
        assert multiple["image"] == [data_url, data_url]
    for limit in (None, 0, -1):
        with pytest.raises(DomainError) as rejected:
            media_submission(spec, (image,), max_reference_images=limit)
        assert rejected.value.code == "PROVIDER_REFERENCES_UNSUPPORTED"
    for invalid in (
        (image, image, image, image),
        (replace(image, role="first_frame"),),
        (replace(image, data=image_bytes("PNG", (299, 400))),),
    ):
        with pytest.raises(DomainError) as rejected:
            media_submission(spec, invalid, max_reference_images=3)
        assert rejected.value.code == "PROVIDER_REFERENCES_UNSUPPORTED"


@pytest.mark.parametrize("protocol", ["cogview", "siliconflow_image"])
def test_native_text_only_image_protocol_rejects_reference_override(settings, tmp_path, protocol):
    _, request = native_request(settings, tmp_path, protocol)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    image = MediaImageInput("reference_image", "image/png", image_bytes("PNG", (600, 400)))

    assert (
        native_media_protocols.capabilities(protocol, max_reference_images=1).max_reference_images
        == 0
    )
    with pytest.raises(DomainError) as rejected:
        media_submission(spec, (image,), max_reference_images=1)
    assert rejected.value.code == "PROVIDER_REFERENCES_UNSUPPORTED"


@pytest.mark.parametrize("verified", [False, True])
def test_native_image_provider_checks_frozen_reference(settings, tmp_path, verified):
    connection, request = native_request(settings, tmp_path, "seedream")
    configuration = connection.configuration
    context = request.snapshot["context"]
    if verified:
        configuration["verified_max_reference_images"] = 1
        configuration.pop("configuration_version")
        configuration["configuration_version"] = digest(configuration)
        context["generation"]["model_config_version"] = configuration["configuration_version"]
    data = image_bytes("PNG", (600, 400))
    byte_checksum = hashlib.sha256(data).hexdigest()
    version_id = str(uuid4())
    request.snapshot["inputs"] = [
        {
            "asset_type": "SHOT_IMAGE",
            "source_asset_version_id": version_id,
            "checksum": byte_checksum,
        }
    ]
    context["video_images"] = [
        {
            "kind": "CONTROLLED_IMAGE",
            "asset_version_id": version_id,
            "checksum": byte_checksum,
            "byte_size": len(data),
            "media_type": "image/png",
            "role": "reference_image",
        }
    ]
    request = replace(
        request, image_inputs=(MediaImageInput("reference_image", "image/png", data),)
    )
    encoded = base64.b64encode(data).decode()
    calls = []

    def handler(req):
        calls.append(req)
        assert json.loads(req.content)["image"] == f"data:image/png;base64,{encoded}"
        return httpx.Response(200, json={"data": [{"b64_json": encoded}]})

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    assert provider.capabilities.max_reference_images == int(verified)
    edited_input = replace(request.image_inputs[0], role="first_frame")
    with pytest.raises(GatewayFailure) as rejected:
        provider.submit(replace(request, image_inputs=(edited_input,)))
    assert rejected.value.code == "INPUT_INVALID"
    assert not calls
    if verified:
        assert provider.submit(request).status == "SUCCEEDED"
        assert len(calls) == 1
    else:
        with pytest.raises(GatewayFailure) as rejected:
            provider.submit(request)
        assert rejected.value.code == "INPUT_INVALID"
        assert not calls


@pytest.mark.parametrize(
    "download_result", ["jpeg", "invalid", "truncated", "network_error", "rate_limit"]
)
def test_image_reference_probe_downloads_native_output(settings, tmp_path, download_result):
    connection, _ = native_request(settings, tmp_path, "dashscope_image")
    url = "https://cdn.example/result?signature=synthetic"
    calls = []

    def handler(req):
        calls.append(req.method)
        if req.method == "POST":
            assert req.url.path == "/v1/services/aigc/multimodal-generation/generation"
            body = json.loads(req.content)
            assert body["parameters"] == {"size": "1024*1024"}
            content = body["input"]["messages"][0]["content"]
            assert content[0]["image"].startswith("data:image/png;base64,")
            assert "color palette of the reference image" in content[1]["text"]
            assert "【禁止事项】\n多格分镜，字幕，水印" in content[1]["text"]
            return httpx.Response(
                200,
                json={"output": {"choices": [{"message": {"content": [{"image": url}]}}]}},
            )
        assert str(req.url) == url
        assert "authorization" not in req.headers
        if download_result == "network_error":
            raise httpx.ReadError("download interrupted", request=req)
        if download_result == "rate_limit":
            return httpx.Response(429)
        if download_result == "truncated":
            return httpx.Response(200, content=image_bytes("PNG")[:-12])
        data = image_bytes("JPEG") if download_result == "jpeg" else b"not an image"
        return httpx.Response(200, content=data)

    transport = httpx.MockTransport(handler)
    if download_result in {"network_error", "rate_limit"}:
        with pytest.raises(GatewayFailure) as failed:
            probe_image_reference_capability(settings, connection, transport=transport)
        assert (
            failed.value.code
            == {
                "network_error": "PROVIDER_UNAVAILABLE",
                "rate_limit": "PROVIDER_RATE_LIMITED",
            }[download_result]
        )
    else:
        assert probe_image_reference_capability(settings, connection, transport=transport) == int(
            download_result == "jpeg"
        )
    assert calls == ["POST", "GET"]


def test_declared_three_reference_probe_is_one_request(settings, tmp_path):
    connection, _ = native_request(settings, tmp_path, "seedream")
    connection.configuration.update(kind="image", supplier="custom")
    settings.service_model_policies = [
        ServiceModelPolicy(
            kind="image",
            supplier="custom",
            model="native-model",
            protocol="seedream",
            base_url="https://api.example/v1",
            image_probe_references=3,
        )
    ]
    calls = []

    def handler(req):
        calls.append(req.method)
        images = json.loads(req.content)["image"]
        assert len(set(images)) == 3
        return httpx.Response(200, json={"data": [{"b64_json": images[0].split(",")[1]}]})

    assert (
        probe_image_reference_capability(
            settings, connection, transport=httpx.MockTransport(handler)
        )
        == 3
    )
    assert calls == ["POST"]


@pytest.mark.parametrize("protocol", sorted(ASYNC))
def test_async_submit_query_and_cancel_are_authoritative(settings, tmp_path, protocol):
    connection, request = native_request(settings, tmp_path, protocol)
    calls = []

    def handler(req):
        calls.append(req)
        if req.method == "POST":
            body = json.loads(req.content)
            assert body.get("model", "native-model") == "native-model"
            if protocol == "wan":
                assert req.headers["x-dashscope-async"] == "enable"
                assert body["parameters"]["size"] == "1280*720"
                return httpx.Response(200, json={"output": {"task_id": "task_1"}})
            if protocol == "veo":
                assert body["parameters"]["durationSeconds"] == 6
                return httpx.Response(200, json={"name": "models/native-model/operations/op_1"})
            if protocol == "kling":
                return httpx.Response(200, json={"code": 0, "data": {"id": "task_1"}})
            if protocol in {"vidu", "minimax_video"}:
                return httpx.Response(200, json={"task_id": "task_1"})
            return httpx.Response(
                200, json={"request_id" if protocol == "xai_video" else "id": "task_1"}
            )
        assert req.method == "GET"
        if protocol == "veo":
            assert req.url.path.endswith("/models/native-model/operations/op_1")
            return httpx.Response(200, json={"done": True, "error": {"message": CANARY}})
        if protocol == "kling":
            return httpx.Response(200, json={"code": 0, "data": [{"status": "failed"}]})
        if protocol == "vidu":
            return httpx.Response(200, json={"state": "failed"})
        return httpx.Response(
            200,
            json={"output": {"task_status": "FAILED"}}
            if protocol == "wan"
            else {"task_status" if protocol == "cogvideo" else "status": "failed"},
        )

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    submitted = provider.submit(request)
    assert submitted.status == "SUBMITTED" and submitted.request_id
    lookup = ProviderLookup(protocol, "native-model", submitted.request_id, request)
    assert provider.query(lookup).status == "FAILED"
    assert provider.cancel(lookup).status == "UNSUPPORTED"
    assert provider.capabilities.supports_query and not provider.capabilities.supports_cancel
    assert len(calls) == 2


@pytest.mark.parametrize("protocol", ["openai_tts", "siliconflow_tts", "qwen_tts"])
def test_native_speech_request_and_private_audio(settings, tmp_path, protocol):
    connection, request = native_request(settings, tmp_path, protocol)
    audio = b"RIFF" + bytes(4) + b"WAVE" + b"synthetic protocol bytes"

    def handler(req):
        if req.method == "GET":
            assert "authorization" not in req.headers
            return httpx.Response(200, content=audio)
        body = json.loads(req.content)
        assert body["model"] == "native-model"
        if protocol == "qwen_tts":
            assert req.url.path.endswith("/services/aigc/multimodal-generation/generation")
            assert body["input"] == {"text": "synthetic prompt", "voice": "test-voice"}
            return httpx.Response(
                200,
                json={
                    "output": {"audio": {"url": "https://cdn.example/speech"}},
                    "usage": {"characters": 16},
                },
            )
        assert body["voice"] == "test-voice" and body["response_format"] == "wav"
        return httpx.Response(
            200, content=audio, headers={"Content-Type": "application/octet-stream"}
        )

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    receipt = provider.submit(request)
    assert receipt.status == "SUCCEEDED" and receipt.result
    assert provider.download(request, receipt.result.output_handles[0], 1024).data == audio


@pytest.mark.parametrize(
    "model,parameters,accepted",
    [
        ("tts-1", {"voice": "alloy", "instructions": "Speak calmly."}, False),
        ("tts-1-hd", {"voice": "alloy", "instructions": "Speak calmly."}, False),
        ("tts-1", {"voice": "alloy", "speed": 0.8}, True),
        ("tts-1-hd", {"voice": "alloy", "speed": 1.2}, True),
        ("gpt-4o-mini-tts", {"voice": "alloy", "instructions": "Speak calmly."}, True),
        ("tts-1-compatible", {"voice": "alloy", "instructions": "Speak calmly."}, True),
    ],
)
def test_native_tts_model_parameters_are_validated_before_wire_submission(
    model, parameters, accepted
):
    spec = GenerationSpec(
        provider="openai_tts",
        model=model,
        model_config_version="test-config:1",
        prompt="Original test dialogue.",
        prompt_version="test:1",
        parameters=parameters,
        output_spec={"format": "wav"},
    )
    if not accepted:
        with pytest.raises(DomainError) as error:
            media_submission(spec)
        assert error.value.code == "PROVIDER_PARAMETERS_UNSUPPORTED"
        return
    path, body, _ = media_submission(spec)
    assert path == "/audio/speech"
    assert body == {
        "model": model,
        "input": spec.prompt,
        "response_format": "wav",
        **parameters,
    }


@pytest.mark.parametrize(
    "model",
    [
        pytest.param("FunAudioLLM/CosyVoice2-0.5B", id="cosyvoice2"),
        pytest.param("fnlp/MOSS-TTSD-v0.5", id="moss-ttsd"),
    ],
)
@pytest.mark.parametrize(
    "output,accepted",
    [
        pytest.param({"format": "flac"}, False, id="flac"),
        pytest.param({"format": "wav", "sample_rate": 48000}, False, id="wav-48000"),
        pytest.param({"format": "mp3", "sample_rate": 24000}, False, id="mp3-24000"),
        pytest.param({"format": "opus", "sample_rate": 44100}, False, id="opus-44100"),
        pytest.param({"format": "wav", "sample_rate": 44100}, True, id="wav-44100"),
        pytest.param({"format": "mp3", "sample_rate": 32000}, True, id="mp3-32000"),
        pytest.param({"format": "opus", "sample_rate": 48000}, True, id="opus-48000"),
        pytest.param({"format": "wav"}, True, id="wav-native-rate"),
        pytest.param({"format": "mp3"}, True, id="mp3-native-rate"),
        pytest.param({"format": "opus"}, True, id="opus-native-rate"),
    ],
)
def test_siliconflow_known_speech_models_validate_format_and_rate_before_submission(
    model, output, accepted
):
    spec = GenerationSpec(
        provider="siliconflow_tts",
        model=model,
        model_config_version="test-config:1",
        prompt="Original test dialogue.",
        prompt_version="test:1",
        parameters={"voice": f"{model}:alex", "speed": 1.0},
        output_spec=output,
    )
    if not accepted:
        with pytest.raises(DomainError) as error:
            media_submission(spec)
        assert error.value.code == "PROVIDER_PARAMETERS_UNSUPPORTED"
        return
    path, body, _ = media_submission(spec)
    assert path == "/audio/speech"
    assert body == {
        "model": model,
        "input": spec.prompt,
        "voice": f"{model}:alex",
        "speed": 1.0,
        "response_format": output["format"],
        **({"sample_rate": output["sample_rate"]} if "sample_rate" in output else {}),
    }


def test_siliconflow_unknown_compatible_speech_model_keeps_protocol_output_contract():
    spec = GenerationSpec(
        provider="siliconflow_tts",
        model="FunAudioLLM/CosyVoice2-0.5B-compatible",
        model_config_version="test-config:1",
        prompt="Original test dialogue.",
        prompt_version="test:1",
        parameters={"voice": "custom-voice"},
        output_spec={"format": "flac", "sample_rate": 48000},
    )
    path, body, _ = media_submission(spec)
    assert path == "/audio/speech"
    assert body["response_format"] == "flac"
    assert body["sample_rate"] == 48000
    # Container safety is checked separately by the existing isolated parser before registration.


@pytest.mark.parametrize("protocol", ["gemini", "qwen_chat"])
def test_native_agent_structured_output_tools_and_usage(settings, stub_llm, protocol):
    from text_service_support import synthetic_turn

    settings.llm_protocol = protocol
    settings.llm_base_url = "https://api.example/v1"
    settings.llm_api_key = SecretStr(CANARY)
    settings.llm_model = "native-model"
    settings.llm_supplier = "google" if protocol == "gemini" else "qwen"
    settings.llm_agent_capabilities = AgentModelCapabilities(
        version="native:1",
        supplier=settings.llm_supplier,
        model=settings.llm_model,
        tools=True,
        response_formats=frozenset({"json_schema", "json_object"}),
        max_input_images=0,
    )
    count = 0

    def handler(req):
        nonlocal count
        count += 1
        body = json.loads(req.content)
        content = '{"summary":"complete","requires_human_review":false}'
        if protocol == "gemini":
            assert req.url.path.endswith("/models/native-model:streamGenerateContent")
            assert req.headers["x-goog-api-key"] == CANARY
            if count == 1:
                assert body["tools"][0]["functionDeclarations"][0]["name"] == "probe_receipt"
                parts = [
                    {
                        "functionCall": {
                            "id": "native-call-1",
                            "name": "probe_receipt",
                            "args": {"colors": []},
                        },
                        "thoughtSignature": "opaque-native-signature",
                    }
                ]
            else:
                assert body["generationConfig"]["responseMimeType"] == "application/json"
                parts = body["contents"][1]["parts"]
                assert parts[0]["thoughtSignature"] == "opaque-native-signature"
                assert parts[0]["functionCall"]["id"] == "native-call-1"
                feedback = body["contents"][2]["parts"][0]["functionResponse"]
                assert feedback["id"] == "native-call-1"
                assert feedback["name"] == "probe_receipt"
                parts = [{"text": content}]
            return httpx.Response(
                200,
                json={
                    "candidates": [{"finishReason": "STOP", "content": {"parts": parts}}],
                    "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 4},
                },
            )
        assert req.url.path.endswith("/services/aigc/text-generation/generation")
        assert req.headers["authorization"] == "Bearer " + CANARY
        parameters = body["parameters"]
        assert parameters["result_format"] == "message"
        if count == 2:
            assert body["input"]["messages"][-1]["tool_call_id"] == "call_qwen"
        message = (
            {
                "tool_calls": [
                    {
                        "id": "call_qwen",
                        "type": "function",
                        "function": {
                            "name": "probe_receipt",
                            "arguments": json.dumps({"colors": []}),
                        },
                    }
                ]
            }
            if count == 1
            else {"content": content}
        )
        return httpx.Response(
            200,
            json={
                "output": {
                    "choices": [
                        {
                            "finish_reason": "tool_calls" if count == 1 else "stop",
                            "message": message,
                        }
                    ]
                },
                "usage": {"input_tokens": 12, "output_tokens": 4},
            },
        )

    stub_llm(handler)
    user = {"role": "user", "timestamp": 0, "content": "synthetic"}
    kwargs = {"schema": FinalResult.model_json_schema(), "tools": True}
    first = synthetic_turn(settings, **kwargs, messages=[user])
    (call,) = first["content"]
    assert first["stopReason"] == "toolUse" and call["type"] == "toolCall"
    if protocol == "gemini":
        assert (
            call["thoughtSignature"] == "opaque-native-signature" and call["id"] == "native-call-1"
        )
    assistant = {
        "role": "assistant",
        "api": "google-generative-ai" if protocol == "gemini" else "openai-completions",
        "provider": "verso",
        "model": "route",
        "timestamp": 1,
        "stopReason": "toolUse",
        "content": [call],
    }
    tool = {
        "role": "toolResult",
        "toolName": "probe_receipt",
        "toolCallId": call["id"],
        "timestamp": 2,
        "isError": False,
        "content": [{"type": "text", "text": "{}"}],
    }
    result = synthetic_turn(settings, **kwargs, messages=[user, assistant, tool])
    assert (
        result["stopReason"] == "stop"
        and json.loads(result["content"][0]["text"])["summary"] == "complete"
    )
    assert result["usage"]["input"] == 12 and result["usage"]["output"] == 4


@pytest.mark.parametrize("protocol", ["gemini", "qwen_chat"])
@pytest.mark.parametrize(
    "status,code",
    [
        (401, "PROVIDER_AUTHENTICATION_FAILED"),
        (402, "PROVIDER_INSUFFICIENT_BALANCE"),
        (403, "PROVIDER_ACCESS_DENIED"),
        (429, "PROVIDER_RATE_LIMITED"),
    ],
)
def test_native_errors_are_sanitized(settings, stub_llm, protocol, status, code):
    settings.llm_protocol = protocol
    settings.llm_api_key = SecretStr(CANARY)
    from text_service_support import synthetic_turn

    stub_llm(lambda _req: httpx.Response(status, json={"error": {"message": CANARY}}))
    with pytest.raises(DomainError) as error:
        synthetic_turn(settings, schema=FinalResult.model_json_schema())
    assert error.value.code == code
    assert CANARY not in str(error.value)


@pytest.mark.parametrize("protocol", ["gemini", "qwen_chat"])
@pytest.mark.parametrize("malformed", [None, [None], {"content": None}])
def test_completed_malformed_native_text_retains_known_usage(
    client, episode, settings, model_service, protocol, malformed
):
    settings.llm_protocol = protocol
    body = (
        {
            "candidates": malformed,
            "usageMetadata": {"promptTokenCount": 19, "candidatesTokenCount": 7},
        }
        if protocol == "gemini"
        else {"output": malformed, "usage": {"input_tokens": 19, "output_tokens": 7}}
    )
    from test_agent_model import active_run, receipts

    from app.application.agent_runtime import run_agent_loop
    from app.application.agent_tools import AgentToolRegistry

    model_service(lambda req: httpx.Response(200, json=body))
    identity, _ = active_run(client, episode)
    result = run_agent_loop(
        client.app.state.session_factory,
        settings,
        model_request(identity),
        AgentToolRegistry(),
        FinalResult,
    )
    assert result.stop_code == "GATEWAY_INVALID_RESPONSE"
    (record,) = receipts(client, identity)
    assert (
        record[1] == "FAILED"
        and record[3]["input_tokens"] == 19
        and record[3]["output_tokens"] == 7
    )


@pytest.mark.parametrize("protocol", sorted(ASYNC))
def test_async_success_download_uses_original_request_and_sanitizes_urls(
    settings, tmp_path, protocol
):
    connection, request = native_request(settings, tmp_path, protocol)
    video = b"\x00\x00\x00\x14ftypisom" + bytes(8)

    def handler(req):
        if req.url.host == "cdn.example":
            assert not any(name in req.headers for name in ("authorization", "x-goog-api-key"))
            return httpx.Response(200, content=video)
        source = "https://cdn.example/video?signature=ephemeral"
        if req.url.path.endswith("/files/retrieve"):
            assert protocol == "minimax_video" and req.url.params["file_id"] == "video-file"
            return httpx.Response(200, json={"file": {"download_url": source}})
        body = {
            "seedance": {"status": "succeeded", "content": {"video_url": source}},
            "cogvideo": {"task_status": "SUCCESS", "video_result": [{"url": source}]},
            "wan": {"output": {"task_status": "SUCCEEDED", "video_url": source}},
            "kling": {"data": {"status": "succeeded", "outputs": [{"url": source}]}},
            "vidu": {"state": "success", "creations": [{"url": source}]},
            "minimax_video": {"status": "Success", "file_id": "video-file"},
            "xai_video": {"status": "done", "video": {"url": source}},
            "veo": {
                "done": True,
                "response": {
                    "generateVideoResponse": {"generatedSamples": [{"video": {"uri": source}}]}
                },
            },
        }[protocol]
        return httpx.Response(200, json=body)

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    identity = (
        "op_" + base64.urlsafe_b64encode(b"operations/example").decode().rstrip("=")
        if protocol == "veo"
        else "task_1"
    )
    result = provider.query(ProviderLookup(protocol, "native-model", identity, request))
    assert result.status == "SUCCEEDED" and result.result
    assert "ephemeral" not in result.model_dump_json()
    assert provider.download(request, result.result.output_handles[0], 1024).data == video


@pytest.mark.parametrize("download_succeeds", [False, True])
def test_synchronous_output_retries_only_the_original_download(
    settings, tmp_path, monkeypatch, download_succeeds
):
    connection, request = native_request(settings, tmp_path, "cogview")
    request = replace(request, wait_for_response=True)
    delays = []
    monkeypatch.setattr(native_media, "sleep", delays.append)
    calls = []
    source = "https://cdn.example/result?signature=synthetic"
    image = image_bytes()

    def handler(req):
        calls.append(req.method)
        if req.method == "POST":
            return httpx.Response(200, json={"data": [{"url": source}]})
        assert str(req.url) == source
        assert "authorization" not in req.headers
        attempt = calls.count("GET")
        if attempt == 1:
            raise httpx.ReadError("temporary result download interruption", request=req)
        if attempt < 4 or not download_succeeds:
            return httpx.Response(503)
        return httpx.Response(200, content=image)

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    if download_succeeds:
        receipt = provider.submit(request)
        assert receipt.status == "SUCCEEDED"
        assert provider.download(request, receipt.result.output_handles[0], None).data == image
    else:
        with pytest.raises(GatewayFailure) as error:
            provider.submit(request)
        assert error.value.code == "MEDIA_DOWNLOAD_FAILED"
        assert error.value.completed and not error.value.not_accepted
        assert error.value.usage.images == 1 and error.value.usage.actual_cost is None
    assert calls == ["POST", "GET", "GET", "GET", "GET"]
    assert delays == [5, 15, 30]


def test_download_rejection_cannot_mark_completed_generation_free(settings, tmp_path):
    connection, request = native_request(settings, tmp_path, "cogview")

    def handler(req):
        return (
            httpx.Response(401)
            if req.method == "GET"
            else httpx.Response(200, json={"data": [{"url": "https://cdn.example/result"}]})
        )

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    with pytest.raises(GatewayFailure) as error:
        provider.submit(request)
    assert error.value.completed and not error.value.not_accepted
    assert error.value.usage.images == 1 and error.value.usage.actual_cost is None


@pytest.mark.parametrize(
    "model,duration,image_field,text_size",
    [
        ("wan2.6-t2v", 5, "img_url", {"size": "1280*720"}),
        ("wan2.7-t2v", 6, "media", {"resolution": "720P", "ratio": "16:9"}),
    ],
)
def test_wan_adapts_first_frame_and_preserves_text_only_wire_shape(
    settings, tmp_path, model, duration, image_field, text_size
):
    _, request = first_frame_request(settings, tmp_path, protocol="wan", model=model)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    spec = spec.model_copy(
        update={
            "output_spec": spec.output_spec | {"duration_seconds": duration},
            "negative_prompt": "x" * 501,
            "parameters": {"prompt_extend": False},
        }
    )
    path = "/services/aigc/video-generation/video-synthesis"
    inputs = {"prompt": spec.prompt, "negative_prompt": "x" * 500}
    parameters = {"duration": duration, "prompt_extend": False}
    headers = {"X-DashScope-Async": "enable"}
    assert media_submission(spec) == (
        path,
        {"model": model, "input": inputs, "parameters": text_size | parameters},
        headers,
    )
    data_url = "data:image/png;base64," + base64.b64encode(request.image_inputs[0].data).decode()
    first_frame = [{"type": "first_frame", "url": data_url}] if image_field == "media" else data_url
    assert media_submission(spec, request.image_inputs) == (
        path,
        {
            "model": model.replace("-t2v", "-i2v"),
            "input": inputs | {image_field: first_frame},
            "parameters": {"resolution": "720P"} | parameters,
        },
        headers,
    )


def first_frame_request(
    settings,
    tmp_path,
    *,
    data=None,
    media_type="image/png",
    protocol="seedance",
    model="doubao-seedance-1-0-pro-250528",
):
    connection, request = native_request(settings, tmp_path, protocol)
    configuration = dict(connection.configuration)
    configuration.pop("configuration_version")
    configuration["model"] = model
    configuration["configuration_version"] = digest(configuration)
    snapshot = deepcopy(request.snapshot)
    snapshot["context"]["provider_configuration"] = configuration
    snapshot["context"]["generation"].update(
        model=model,
        model_config_version=configuration["configuration_version"],
        prompt="角色抬手并转身与另一角色交谈。",
    )
    if data is None:
        data = image_bytes("PNG", (600, 400))
    identity = str(uuid4())
    checksum = hashlib.sha256(data).hexdigest()
    snapshot["inputs"] = [
        {
            "asset_type": "SHOT_IMAGE",
            "source_asset_version_id": identity,
            "checksum": checksum,
            "dependency_type": "REFERENCE_DEPENDENCY",
        }
    ]
    snapshot["context"]["video_images"] = [
        {
            "kind": "CONTROLLED_IMAGE",
            "file_id": str(uuid4()),
            "asset_version_id": identity,
            "checksum": checksum,
            "byte_size": len(data),
            "media_type": media_type,
            "role": "first_frame",
            "metadata_sha256": "0" * 64,
            "scope_sha256": "0" * 64,
        }
    ]
    return MediaConnection(configuration, CANARY), replace(
        request,
        snapshot=snapshot,
        image_inputs=(MediaImageInput("first_frame", media_type, data),),
    )


@pytest.mark.parametrize(
    "model,dimensions,duration_parameters",
    [
        ("cogvideox-flash", (1920, 1080), {}),
        ("cogvideox-flash", (1080, 1920), {}),
        ("cogvideox-3", (1280, 720), {"duration": 5}),
    ],
)
def test_cogvideo_sends_explicit_size_with_first_frame(
    settings, tmp_path, model, dimensions, duration_parameters
):
    _, request = first_frame_request(settings, tmp_path, protocol="cogvideo", model=model)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    width, height = dimensions
    spec = spec.model_copy(
        update={
            "prompt": "字" * 513,
            "output_spec": spec.output_spec | {"width": width, "height": height},
        }
    )
    payload = {
        "model": model,
        "prompt": "字" * 512,
        "size": f"{width}x{height}",
        **duration_parameters,
    }
    path = "/videos/generations"
    assert media_submission(spec) == (path, payload, {})
    data_url = "data:image/png;base64," + base64.b64encode(request.image_inputs[0].data).decode()
    assert media_submission(spec, request.image_inputs) == (
        path,
        payload | {"image_url": data_url},
        {},
    )


def test_veo_serializes_first_frame_bytes_and_negative_prompt(settings, tmp_path):
    image = image_bytes("JPEG", (600, 400))
    _, request = first_frame_request(
        settings, tmp_path, protocol="veo", model="veo-test", media_type="image/jpeg", data=image
    )
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    spec = spec.model_copy(update={"negative_prompt": "blur"})
    instance = {"prompt": spec.prompt}
    parameters = {
        "aspectRatio": "16:9",
        "durationSeconds": 6,
        "resolution": "720p",
        "negativePrompt": "blur",
    }
    path = "/models/veo-test:predictLongRunning"
    assert media_submission(spec) == (path, {"instances": [instance], "parameters": parameters}, {})
    image_field = {
        "image": {"bytesBase64Encoded": base64.b64encode(image).decode(), "mimeType": "image/jpeg"}
    }
    assert media_submission(spec, request.image_inputs) == (
        path,
        {"instances": [instance | image_field], "parameters": parameters},
        {},
    )


@pytest.mark.parametrize(
    "protocol,model",
    [
        ("kling", "kling-4.0"),
        ("vidu", "viduq3-pro"),
        ("minimax_video", "MiniMax-Hailuo-2.3"),
    ],
)
def test_native_video_first_frame_encoding_and_text_only_payload(
    settings, tmp_path, protocol, model
):
    _, request = first_frame_request(settings, tmp_path, protocol=protocol, model=model)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    prompt = "a" * 2001 if protocol == "minimax_video" else spec.prompt
    spec = spec.model_copy(update={"prompt": prompt})
    raw = base64.b64encode(request.image_inputs[0].data).decode()
    data_url = "data:image/png;base64," + raw
    duration = spec.output_spec["duration_seconds"]
    if protocol == "kling":
        settings_body = {"resolution": "720p", "duration": duration}
        first_frame = (
            "/image-to-video/kling-4.0",
            {
                "contents": [
                    {"type": "prompt", "text": prompt},
                    {"type": "first_frame", "url": raw},
                ],
                "settings": settings_body,
            },
            {},
        )
        text_only = (
            "/text-to-video/kling-4.0",
            {"prompt": prompt, "settings": settings_body | {"aspect_ratio": "16:9"}},
            {},
        )
    else:
        payload = {"model": model, "prompt": prompt[:2000], "duration": duration}
        if protocol == "vidu":
            first_frame = ("/ent/v2/img2video", payload | {"images": [data_url]}, {})
            text_only = ("/ent/v2/text2video", payload | {"aspect_ratio": "16:9"}, {})
        else:
            first_frame = ("/video_generation", payload | {"first_frame_image": data_url}, {})
            text_only = ("/video_generation", payload, {})
    assert media_submission(spec) == text_only
    assert media_submission(spec, request.image_inputs) == first_frame


@pytest.mark.parametrize(
    "protocol,model,limit",
    [("cogvideo", "cogvideox-3", 512), ("minimax_video", "MiniMax-Hailuo-2.3", 2000)],
)
def test_bounded_video_prompt_preserves_inline_negative_suffix(
    settings, tmp_path, protocol, model, limit
):
    _, request = first_frame_request(settings, tmp_path, protocol=protocol, model=model)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    positive = "字" * (limit + 1)
    negative = "禁止对白气泡、字幕、水印、纯白空白画面"
    spec = spec.model_copy(update={"prompt": positive, "negative_prompt": negative})
    _, body, _ = media_submission(spec, request.image_inputs)
    suffix = f"\nAvoid:\n{negative}"
    assert body["prompt"] == positive[: limit - len(suffix)] + suffix


@pytest.mark.parametrize("kind,media_type", [("PNG", "image/png"), ("JPEG", "image/jpeg")])
def test_seedance_first_frame_wire_uses_exact_controlled_bytes(
    settings, tmp_path, kind, media_type
):
    data = image_bytes(kind, (600, 400))
    connection, request = first_frame_request(settings, tmp_path, data=data, media_type=media_type)
    calls = []

    def handler(req):
        calls.append(req)
        assert req.method == "POST"
        assert req.url.path == "/v1/contents/generations/tasks"
        assert req.headers["authorization"] == f"Bearer {CANARY}"
        assert json.loads(req.content) == {
            "model": "doubao-seedance-1-0-pro-250528",
            "content": [
                {"type": "text", "text": "角色抬手并转身与另一角色交谈。"},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{media_type};base64," + base64.b64encode(data).decode()
                    },
                    "role": "first_frame",
                },
            ],
            "ratio": "16:9",
            "resolution": "720p",
            "duration": 6,
        }
        return httpx.Response(200, json={"id": "task_1"})

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    assert provider.capabilities.max_reference_images == 1
    receipt = provider.submit(request)
    assert receipt.status == "SUBMITTED" and receipt.request_id == "task_1"
    assert len(calls) == 1
    assert base64.b64encode(data).decode() not in json.dumps(request.snapshot)
    assert "data=" not in repr(request.image_inputs[0])
    assert "data:image/" not in receipt.model_dump_json()


@pytest.mark.parametrize(
    "bad",
    [
        "missing_image",
        "missing_references",
        "missing_source",
        "wrong_version",
        "wrong_checksum",
        "wrong_byte_size",
        "wrong_media_type",
        "unsupported_role",
        "different_bytes",
        "duplicate_reference",
        "second_frame",
        "changed_model",
        "different_protocol",
    ],
)
def test_seedance_first_frame_mismatches_are_rejected_before_http(settings, tmp_path, bad):
    options = {}
    if bad == "different_protocol":
        options = {"protocol": "xai_video", "model": "grok-imagine-video"}
    connection, request = first_frame_request(settings, tmp_path, **options)
    references = request.snapshot["context"]["video_images"]
    if bad == "missing_image":
        request = replace(request, image_inputs=())
    elif bad == "missing_references":
        request.snapshot["context"].pop("video_images")
    elif bad == "missing_source":
        request.snapshot["inputs"] = []
    elif bad == "wrong_version":
        references[0]["asset_version_id"] = str(uuid4())
    elif bad == "wrong_checksum":
        references[0]["checksum"] = "f" * 64
    elif bad == "wrong_byte_size":
        references[0]["byte_size"] += 1
    elif bad == "wrong_media_type":
        references[0]["media_type"] = "image/jpeg"
    elif bad == "unsupported_role":
        references[0]["role"] = "last_frame"
        request = replace(
            request, image_inputs=(replace(request.image_inputs[0], role="last_frame"),)
        )
    elif bad == "different_bytes":
        request = replace(
            request,
            image_inputs=(
                replace(request.image_inputs[0], data=image_bytes("PNG", (600, 400), "red")),
            ),
        )
    elif bad == "duplicate_reference":
        references.append(deepcopy(references[0]))
    elif bad == "changed_model":
        request.snapshot["context"]["generation"]["model"] = "doubao-seedance-1-0-pro-unknown"
    elif bad == "second_frame":
        another = deepcopy(references[0])
        another["asset_version_id"] = str(uuid4())
        references.append(another)
        source = deepcopy(request.snapshot["inputs"][0])
        source["source_asset_version_id"] = another["asset_version_id"]
        request.snapshot["inputs"].append(source)
        request = replace(request, image_inputs=request.image_inputs * 2)

    def unexpected_http(_):
        pytest.fail("Invalid frozen first-frame input must not reach the provider")

    provider = NativeMediaProvider(
        settings, connection, transport=httpx.MockTransport(unexpected_http)
    )
    with pytest.raises(GatewayFailure) as error:
        provider.submit(request)
    assert error.value.code == "INPUT_INVALID" and error.value.not_accepted


@pytest.mark.parametrize(
    "size,valid",
    [
        ((300, 300), True),
        ((300, 750), True),
        ((750, 300), True),
        ((2000, 2000), True),
        ((299, 400), False),
        ((300, 751), False),
        ((751, 300), False),
        ((4097, 300), False),
        ((2001, 2000), False),
    ],
)
def test_seedance_first_frame_geometry_and_safe_image_boundaries(settings, tmp_path, size, valid):
    _, request = first_frame_request(settings, tmp_path, data=image_bytes("PNG", size))
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    if not valid:
        with pytest.raises(DomainError) as error:
            media_submission(spec, request.image_inputs)
        assert error.value.code == "PROVIDER_REFERENCES_UNSUPPORTED"
    else:
        _, body, _ = media_submission(spec, request.image_inputs)
        assert body["content"][1]["role"] == "first_frame"


@pytest.mark.parametrize("bad", ["truncated_png", "truncated_jpeg", "mime_mismatch", "empty"])
def test_seedance_first_frame_invalid_encoding_never_reaches_http(settings, tmp_path, bad):
    if bad == "truncated_jpeg":
        data = image_bytes("JPEG", (600, 400))[:-2]
    elif bad == "empty":
        data = b""
    elif bad == "truncated_png":
        data = image_bytes("PNG", (600, 400))[:-10]
    else:
        data = image_bytes("JPEG", (600, 400))
    connection, request = first_frame_request(settings, tmp_path, data=data)

    def unexpected_http(_):
        pytest.fail("Invalid image encoding must not reach the provider")

    provider = NativeMediaProvider(
        settings, connection, transport=httpx.MockTransport(unexpected_http)
    )
    with pytest.raises(GatewayFailure) as error:
        provider.submit(request)
    assert error.value.code == "INPUT_INVALID" and error.value.not_accepted


def test_seedance_first_frame_byte_and_request_limits_are_strict(settings, tmp_path, monkeypatch):
    _, request = first_frame_request(settings, tmp_path)
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    image = request.image_inputs[0]
    monkeypatch.setattr(native_media_protocols, "FIRST_FRAME_MAX_IMAGE_BYTES", len(image.data))
    with pytest.raises(DomainError, match="30 MiB"):
        media_submission(spec, request.image_inputs)
    monkeypatch.setattr(native_media_protocols, "FIRST_FRAME_MAX_IMAGE_BYTES", len(image.data) + 1)
    _, body, _ = media_submission(spec, request.image_inputs)
    wire_size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
    monkeypatch.setattr(native_media_protocols, "SEEDANCE_MAX_REQUEST_BYTES", wire_size)
    assert media_submission(spec, request.image_inputs)[1] == body
    monkeypatch.setattr(native_media_protocols, "SEEDANCE_MAX_REQUEST_BYTES", wire_size - 1)
    with pytest.raises(DomainError, match="64 MiB"):
        media_submission(spec, request.image_inputs)


def test_seedance_first_frame_declares_and_enforces_twelve_second_maximum(settings, tmp_path):
    connection, request = first_frame_request(settings, tmp_path)
    provider = NativeMediaProvider(settings, connection)
    assert provider.capabilities.max_video_seconds == 12
    spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
    spec = spec.model_copy(update={"output_spec": spec.output_spec | {"duration_seconds": 13}})
    with pytest.raises(DomainError) as error:
        media_submission(spec, request.image_inputs)
    assert error.value.code == "PROVIDER_DURATION_UNSUPPORTED"


def test_seedance_first_frame_query_does_not_require_image_bytes(settings, tmp_path):
    connection, request = first_frame_request(settings, tmp_path)
    query_request = replace(request, image_inputs=())
    calls = []

    def handler(req):
        calls.append(req)
        assert req.method == "GET"
        assert req.url.path.endswith("/contents/generations/tasks/task_1")
        assert not req.content
        return httpx.Response(200, json={"status": "running"})

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    receipt = provider.query(
        ProviderLookup("seedance", connection.configuration["model"], "task_1", query_request)
    )
    assert receipt.status == "RUNNING" and len(calls) == 1
    assert (
        provider.cancel(
            ProviderLookup("seedance", connection.configuration["model"], "task_1", query_request)
        ).status
        == "UNSUPPORTED"
    )
