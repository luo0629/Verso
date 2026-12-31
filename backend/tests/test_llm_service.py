"""Exercise signed Pi synthetic turns and isolated real HTTP protocol routes."""

import base64
import gzip
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from pydantic import SecretStr
from test_agent_model import FinalResult, final_response, model_request
from test_agent_model import model_service as model_service
from test_asset_versions import image_bytes
from text_service_support import synthetic_turn

from app.application.harness_client import HarnessClient
from app.core.errors import DomainError
from app.domain.agent_model import AgentModelCapabilities
from app.domain.agent_runtime import AgentDecision
from app.domain.screenwriter_planning import ScreenwriterPlan
from app.providers.text import OpenAICompatibleTextProvider

PROTOCOLS = ["openai_chat", "gemini", "qwen_chat"]
KEY = "synthetic-frozen-credential"


def response(protocol, content='{"summary":"fixture","requires_human_review":false}'):
    if protocol == "gemini":
        return {
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": content}]}}],
            "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 5},
        }
    choices = [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}]
    if protocol == "qwen_chat":
        return {"output": {"choices": choices}, "usage": {"input_tokens": 11, "output_tokens": 5}}
    return {"choices": choices, "usage": {"prompt_tokens": 11, "completion_tokens": 5}}


def turn(settings, **kwargs):
    return synthetic_turn(settings, schema=FinalResult.model_json_schema(), **kwargs)


def test_no_live_inference_without_gateway_admission(settings, stub_llm):
    stub_llm(lambda _: pytest.fail("unadmitted request reached provider"))
    with pytest.raises(DomainError) as error:
        OpenAICompatibleTextProvider(settings).analyze("unadmitted material")
    assert error.value.code == "GATEWAY_ADMISSION_REQUIRED"
    with pytest.raises(DomainError) as denied:
        HarnessClient(settings).execute(
            {
                "runId": "r",
                "loopId": "l",
                "stepKey": "x",
                "stage": "script",
                "phase": "script",
                "agent": "screenwriter",
                "delivery": "submit_result",
                "schema": FinalResult.model_json_schema(),
                "seed": "synthetic",
                "domainTools": [],
            },
            "untrusted",
        )
    assert denied.value.status_code in {401, 403}


@pytest.mark.parametrize("model", ["ordinary-model", "o1-exact-model", "o3-exact-model"])
def test_compatible_models_preserve_roles_and_tool_history_without_name_exceptions(
    settings, stub_llm, model
):
    settings.llm_model = model
    settings.llm_supplier = "custom"
    settings.llm_response_format = "json_schema"
    messages = [
        {"role": "user", "content": "input", "timestamp": 0},
        {
            "role": "assistant",
            "api": "openai-completions",
            "provider": "verso",
            "model": "route",
            "timestamp": 1,
            "stopReason": "toolUse",
            "content": [
                {
                    "type": "toolCall",
                    "id": "call_1",
                    "name": "probe_receipt",
                    "arguments": {"colors": ["中文"]},
                    "thoughtSignature": "native-only",
                }
            ],
        },
        {
            "role": "toolResult",
            "toolCallId": "call_1",
            "toolName": "probe_receipt",
            "isError": False,
            "timestamp": 2,
            "content": [{"type": "text", "text": '{"result":"ok"}'}],
        },
    ]
    sent = []
    before = json.dumps(messages)
    stub_llm(
        lambda request: (
            sent.append(json.loads(request.content)) or httpx.Response(200, json=final_response())
        )
    )
    reply = turn(settings, messages=messages, tools=True, instruction="instruction")
    assert reply["stopReason"] == "stop" and len(sent) == 1
    body = sent[0]
    system, user, assistant, tool = body["messages"]
    assert system == {"role": "system", "content": "instruction"}
    assert user == {"role": "user", "content": "input"}
    assert assistant["role"] == "assistant" and assistant.get("content") is None
    (call,) = assistant["tool_calls"]
    assert call["type"] == "function" and call["function"]["name"] == "probe_receipt"
    assert json.loads(call["function"]["arguments"]) == {"colors": ["中文"]}
    assert call["id"] == "call_1" and "native-only" not in str(body)
    assert tool == {"role": "tool", "content": '{"result":"ok"}', "tool_call_id": "call_1"}
    assert [t["function"]["name"] for t in body["tools"]] == ["probe_receipt"]
    assert not {"max_tokens", "max_completion_tokens"} & body.keys()
    assert json.dumps(messages) == before


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_structured_response_name_changes_only_on_openai_chat_wire(settings, protocol, stub_llm):
    settings.llm_protocol = protocol
    settings.llm_response_format = "json_schema"
    schema = AgentDecision[ScreenwriterPlan].model_json_schema()
    sent = []
    stub_llm(
        lambda req: (
            sent.append(json.loads(req.content)) or httpx.Response(200, json=response(protocol))
        )
    )
    for _ in range(2):
        assert synthetic_turn(settings, schema=schema)["stopReason"] == "stop"
    assert schema["title"] == "AgentDecision[ScreenwriterPlan]" and sent[0] == sent[1]
    if protocol == "openai_chat":
        spec = sent[0]["response_format"]["json_schema"]
        assert spec["schema"] == schema and spec["name"] == "AgentDecision_ScreenwriterPlan_"
    elif protocol == "gemini":
        assert sent[0]["generationConfig"]["responseJsonSchema"] == schema
    else:
        assert sent[0]["parameters"]["response_format"] == {"type": "json_object"}


def test_long_chat_schema_names_stay_distinct_after_truncation(settings, stub_llm):
    settings.llm_response_format = "json_schema"
    names = []

    def respond(req):
        names.append(json.loads(req.content)["response_format"]["json_schema"]["name"])
        return httpx.Response(200, json=final_response())

    stub_llm(respond)
    for title in ("A" * 64 + "X", "A" * 64 + "Y", "Schema-A_" + "b" * 55):
        synthetic_turn(settings, schema={"title": title, "type": "object"})
    assert all(re.fullmatch("[A-Za-z0-9_-]{64}", name) for name in names)
    assert names[0] != names[1] and names[2] == "Schema-A_" + "b" * 55


def test_dialect_request_parameters_do_not_leak_between_calls(settings, stub_llm):
    settings.llm_supplier = "deepseek"
    settings.llm_base_url = "https://api.deepseek.com"
    sent = []
    stub_llm(
        lambda req: (
            sent.append(json.loads(req.content)) or httpx.Response(200, json=final_response())
        )
    )
    turn(settings, tools=True)
    turn(settings)
    settings.llm_supplier = "custom"
    turn(settings)
    assert sent[0]["thinking"] == sent[1]["thinking"] == {"type": "disabled"}
    assert "tools" not in sent[1] and "tool_choice" not in sent[1]
    assert not {"thinking", "enable_thinking"} & sent[2].keys()


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_arbitrary_image_urls_are_not_passed_to_sdks(settings, protocol, stub_llm):
    settings.llm_protocol = protocol
    stub_llm(lambda _: pytest.fail("uncontrolled image reached transport"))
    with pytest.raises(DomainError) as caught:
        turn(
            settings,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "https://untrusted.example/private.png"},
                        }
                    ],
                    "timestamp": 0,
                }
            ],
        )
    assert caught.value.code == "INVALID_PROBE"


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    "base",
    [
        "https://one.example/custom/v3",
        "http://127.0.0.1:3000/custom/v3",
        "http://one-api:3000/custom/v3",
    ],
)
def test_sdk_preserves_hosts_and_isolates_credentials(
    settings, protocol, monkeypatch, caplog, base, stub_llm
):
    sent = []
    stub_llm(
        lambda request: (
            sent.append(request)
            or httpx.Response(200, json=response(protocol), headers={"set-cookie": "private=1"})
        )
    )
    for name in (
        "OPENAI_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "GEMINI_API_KEY",
        "DASHSCOPE_API_KEY",
        "DASHSCOPE_WORKSPACE",
    ):
        monkeypatch.setenv(name, "ignored-environment-value")
    monkeypatch.setenv("OPENAI_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("OPENAI_LOG", "debug")
    caplog.set_level("DEBUG")
    settings.llm_protocol = protocol
    settings.llm_model = "models/exact/model" if protocol == "gemini" else "o1-exact-model"
    settings.llm_base_url = base
    settings.llm_api_key = SecretStr(KEY)
    settings.llm_response_format = "json_schema"
    for config in (
        settings,
        settings,
        settings.model_copy(
            update={
                "llm_base_url": "https://two.example/custom/v3",
            }
        ),
    ):
        result = turn(config)
        assert result["stopReason"] == "stop"
        assert result["usage"]["input"] == 11 and result["usage"]["output"] == 5
    assert len(sent) == 3
    path = {
        "openai_chat": b"/chat/completions",
        "gemini": b"/models/exact%2Fmodel:streamGenerateContent?alt=sse",
        "qwen_chat": b"/services/aigc/text-generation/generation",
    }[protocol]
    origins = [httpx.URL(base), httpx.URL(base), httpx.URL("https://two.example")]
    for origin, request in zip(origins, sent, strict=True):
        route = httpx.URL(request.extensions["frozen_endpoint"])
        assert route.host == origin.host and route.port == origin.port
        assert request.url.raw_path == b"/custom/v3" + path
        assert request.headers["host"] == request.url.netloc.decode()
        assert "sni_hostname" not in request.extensions
        assert request.headers["accept-encoding"] == "identity"
        assert "cookie" not in request.headers
        assert (
            "openai-organization" not in request.headers and "openai-project" not in request.headers
        )
        assert "x-dashscope-workspace" not in request.headers
        if protocol == "gemini":
            assert request.headers["x-goog-api-key"] == KEY
        else:
            assert request.headers["authorization"] == f"Bearer {KEY}"
            wire = json.loads(request.content)
            assert wire["model"] == settings.llm_model
            if protocol == "openai_chat":
                assert wire["messages"][0] == {
                    "role": "system",
                    "content": "private-instruction",
                }
    assert all(value not in caplog.text for value in (KEY, "private-input", "private-instruction"))


@pytest.mark.parametrize("protocol", ["gemini", "qwen_chat"])
def test_native_vision_preserves_inline_images(protocol, settings, stub_llm):
    settings.llm_protocol = protocol
    settings.llm_agent_capabilities = AgentModelCapabilities(
        version="test:1",
        model=settings.llm_model,
        supplier=settings.llm_supplier,
        max_input_images=2,
        response_formats=frozenset({"json_schema"}),
    )
    png = image_bytes()
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=response(protocol))

    stub_llm(handler)
    block = {"type": "image", "data": base64.b64encode(png).decode(), "mimeType": "image/png"}
    result = turn(settings, messages=[{"role": "user", "content": [block, block], "timestamp": 0}])
    assert result["stopReason"] == "stop" and len(sent) == 1
    request = sent[0]
    body = json.loads(request.content)
    encoded = base64.b64encode(png).decode()
    if protocol == "gemini":
        assert [
            part["inlineData"] for part in body["contents"][0]["parts"] if "inlineData" in part
        ] == [
            {"mimeType": "image/png", "data": encoded},
        ] * 2
    else:
        assert request.url.path.endswith("/services/aigc/multimodal-generation/generation")
        assert body["parameters"] == {
            "enable_thinking": False,
            "result_format": "message",
            "response_format": {"type": "json_object"},
        }
        assert [
            part["image"] for part in body["input"]["messages"][-1]["content"] if "image" in part
        ] == [
            f"data:image/png;base64,{encoded}",
        ] * 2


@pytest.mark.parametrize("problem", ["redirect", "timeout", "wire", "inflated", "within_limit"])
def test_sdk_does_not_resend_and_limits_encoded_and_decoded_bodies(settings, stub_llm, problem):
    sent = []

    def respond(request):
        sent.append(request)
        if problem == "timeout":
            raise httpx.ReadTimeout("private-timeout-detail")
        if problem == "redirect":
            return httpx.Response(307, headers={"Location": "https://redirect.example/"})
        content = (
            b"data: "
            + json.dumps(
                {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
            ).encode()
            + b"\n\ndata: [DONE]\n\n"
        )
        if problem != "within_limit":
            content = b" " * 1048577 + content
        headers = {"content-type": "text/event-stream"}
        if problem != "wire":
            content = gzip.compress(content)
            headers["content-encoding"] = "gzip"
        return httpx.Response(200, headers=headers, content=content)

    stub_llm(respond)
    if problem == "within_limit":
        assert turn(settings)["stopReason"] == "stop"
    else:
        with pytest.raises(DomainError) as error:
            turn(settings)
        assert error.value.code == "UNKNOWN_OUTCOME"
        assert "private-timeout-detail" not in str(error.value)
    assert len(sent) == 1


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_interrupted_http_has_no_implicit_retry(settings, stub_llm, protocol, failure):
    sent = []

    def respond(request):
        sent.append(request)
        raise failure("synthetic-connection-failure", request=request)

    settings.llm_protocol = protocol
    stub_llm(respond)
    with pytest.raises(DomainError) as caught:
        turn(settings)
    assert caught.value.code == "UNKNOWN_OUTCOME"
    assert len(sent) == 1 and "synthetic-connection-failure" not in str(caught.value)


@pytest.mark.parametrize("billed", [False, True])
def test_native_business_rejection_and_usage(client, episode, settings, model_service, billed):
    from test_agent_model import active_run, receipts

    from app.application.agent_runtime import run_agent_loop
    from app.application.agent_tools import AgentToolRegistry

    settings.llm_protocol = "qwen_chat"
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "code": "Arrearage",
                "message": "private-qwen-error",
                "usage": {"input_tokens": 9, "output_tokens": 1} if billed else {},
            },
        )

    model_service(respond)
    identity, _ = active_run(client, episode)
    outcome = run_agent_loop(
        client.app.state.session_factory,
        settings,
        model_request(identity),
        AgentToolRegistry(),
        FinalResult,
    )
    assert outcome.stop_code == "ACCOUNT_BALANCE_INSUFFICIENT" and len(calls) == 1
    (record,) = receipts(client, identity)
    assert record[1] == ("FAILED" if billed else "NOT_ACCEPTED")
    assert record[3]["input_tokens"] == (9 if billed else None)
    assert record[3]["actual_cost"] == (None if billed else "0")
    assert "private-qwen-error" not in str(record)


def test_rotating_credentials_keeps_inflight_request_isolated(settings, stub_llm):
    settings.llm_api_key = SecretStr(KEY)
    entered, release = threading.Event(), threading.Event()
    keys = []

    def respond(request):
        keys.append(request.headers["authorization"])
        if len(keys) == 1:
            entered.set()
            assert release.wait(15)
        assert "cookie" not in request.headers
        return httpx.Response(200, json=final_response(), headers={"set-cookie": "private=yes"})

    stub_llm(respond)
    with ThreadPoolExecutor(2) as executor:
        active = executor.submit(turn, settings)
        try:
            assert entered.wait(15)
            for key in [KEY, "synthetic-second", "synthetic-rotated"]:
                config = settings.model_copy(update={"llm_api_key": SecretStr(key)})
                assert executor.submit(turn, config).result(15)["stopReason"] == "stop"
        finally:
            release.set()
        assert active.result(15)["stopReason"] == "stop"
    assert keys == ["Bearer " + key for key in [KEY, KEY, "synthetic-second", "synthetic-rotated"]]
