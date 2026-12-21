"""Real SDK metadata, synthetic responses only; never call a model or replay a request."""

from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncio
import json
import pytest
from google.genai import types

from src.llm_models.exceptions import ContentBlockedError, EmptyResponseException, ReqAbortException
from src.llm_models.gemini_failure_diagnostics import gemini_failure_diagnostic


@pytest.mark.parametrize("alternative", ["甲句，乙句", "另一份完整答案"])
def test_normal_gemini_selects_one_candidate_without_mixing_text_reasoning_or_tools(alternative):
    from src.llm_models.model_client.gemini_client import _default_normal_response_parser

    raw = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                finish_reason="STOP",
                content=types.Content(
                    parts=[
                        types.Part(text="first reasoning", thought=True),
                        types.Part(text="甲句，"),
                        types.Part(text="乙句"),
                        types.Part(function_call=types.FunctionCall(name="first_tool", args={"n": 1})),
                    ]
                ),
            ),
            types.Candidate(
                content=types.Content(
                    parts=[
                        types.Part(text="other reasoning", thought=True),
                        types.Part(text=alternative),
                        types.Part(function_call=types.FunctionCall(name="other_tool", args={"n": 2})),
                    ]
                )
            ),
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=10, candidates_token_count=8),
    )
    before = raw.model_dump()
    parsed, usage = _default_normal_response_parser(raw, logical_turn_id="synthetic")
    assert parsed.content == raw.text == "甲句，乙句"
    assert parsed.reasoning_content == "first reasoning"
    assert [call.func_name for call in parsed.tool_calls] == ["first_tool"]
    assert parsed.raw_data is raw and raw.model_dump() == before
    assert usage is not None


def test_normal_gemini_preserves_deliberate_repetition_inside_first_candidate():
    from src.llm_models.model_client.gemini_client import _default_normal_response_parser

    part = types.Part(text="请重复这句话。请重复这句话。")
    raw = types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(parts=[part]))])
    parsed, _ = _default_normal_response_parser(raw, logical_turn_id="synthetic")
    assert parsed.content == raw.text == "请重复这句话。请重复这句话。"


def test_normal_gemini_does_not_replace_empty_primary_with_an_alternative():
    from src.llm_models.model_client.gemini_client import _default_normal_response_parser

    raw = types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(parts=[])),
            types.Candidate(content=types.Content(parts=[types.Part(text="alternative")])),
        ]
    )
    with pytest.raises(EmptyResponseException):
        _default_normal_response_parser(raw, logical_turn_id="synthetic")


def test_reply_shape_distinguishes_candidate_merge_from_repeated_raw_text_without_content():
    from src.llm_models.model_client.gemini_client import _default_normal_response_parser, _normal_reply_shape

    secret = "private original reply"
    raw = types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(parts=[types.Part(text=secret)])),
            types.Candidate(content=types.Content(parts=[types.Part(text=secret)])),
        ]
    )
    parsed, _ = _default_normal_response_parser(raw, logical_turn_id="synthetic")
    shape = _normal_reply_shape(raw, parsed)
    assert shape["candidate_count"] == 2 and shape["parsed_matches_first"]
    assert not shape["parsed_exact_double"] and not shape["first_text_exact_double"]
    assert secret not in json.dumps(shape)
    part = types.Part(text=secret * 2)
    raw = types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(parts=[part]))])
    parsed, _ = _default_normal_response_parser(raw, logical_turn_id="synthetic")
    shape = _normal_reply_shape(raw, parsed)
    assert shape["candidate_count"] == 1 and shape["first_text_exact_double"] and shape["parsed_exact_double"]
    assert parsed.content == secret * 2
    assert secret not in json.dumps(shape)
    raw.candidates[0].content.parts = [types.Part(text=secret)] * 20
    parsed, _ = _default_normal_response_parser(raw, logical_turn_id="synthetic")
    shape = _normal_reply_shape(raw, parsed)
    assert len(shape["first_visible_part_lengths"]) == 16 and shape["part_lengths_truncated"]
    raw.candidates[0].content.parts = [types.Part(text=secret)]
    parsed, _ = _default_normal_response_parser(raw, logical_turn_id="synthetic")
    assert _normal_reply_shape(raw, parsed) is None


def request():
    return {
        "request_kind": "response",
        "context_items": [
            {
                "item_type": "UserMessageItem",
                "parts": [
                    {"type": "text", "text": "private input"},
                    {"type": "image", "image_base64": "private image"},
                ],
            },
            {"item_type": "FunctionCallItem", "tool_call": {"args": {"secret": "private argument"}}},
            {"item_type": "FunctionCallOutputItem", "output": "private output"},
        ],
        "model_info": {"force_stream_mode": False},
        "tool_options": [{"name": "synthetic"}],
    }


@pytest.fixture
def snapshot_store(monkeypatch, tmp_path):
    # Match production import order: client package registration precedes snapshots.
    from src.llm_models.model_client.base_client import RequestTraceContext
    from src.llm_models import request_snapshot as snapshots
    from src.maisaka.display.prompt_preview_logger import PromptPreviewLogger

    assert RequestTraceContext is not None
    monkeypatch.setattr(PromptPreviewLogger, "_BASE_DIR", tmp_path)
    monkeypatch.setattr(PromptPreviewLogger, "_image_index_ready", False)
    for name in ("_images_by_preview", "_previews_by_image", "_record_signatures"):
        monkeypatch.setattr(PromptPreviewLogger, name, {})
    monkeypatch.setattr(PromptPreviewLogger, "_index_pending", set())
    monkeypatch.setattr(snapshots, "LLM_REQUEST_LOG_DIR", tmp_path / "errors")
    monkeypatch.setattr(snapshots, "_trim_llm_request_snapshots", lambda: None)


@pytest.mark.parametrize("reason", ["SAFETY", "MAX_TOKENS", "MALFORMED_FUNCTION_CALL", "STOP"])
def test_real_sdk_finish_reason_and_zero_tokens_survive_without_raw_text(reason):
    response = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(parts=[]),
                finish_reason=reason,
                finish_message="private provider message with api_key=secret",
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=90,
            candidates_token_count=0,
            thoughts_token_count=0,
            total_token_count=90,
        ),
    )
    diagnostic = gemini_failure_diagnostic(EmptyResponseException(response), request())
    assert diagnostic["response"]["candidates"][0]["finish_reason"] == reason
    assert diagnostic["response"]["usage"]["candidates_token_count"] == 0
    assert diagnostic["response"]["usage"]["cached_content_token_count"] is None
    assert diagnostic["input"] == {"items": 3, "images": 1, "text_chars": 27, "tool_calls": 1, "tool_results": 1}
    serialized = json.dumps(diagnostic)
    assert all(word not in serialized for word in ("private", "secret", "api_key", "image_base64", "finish_message"))


def test_real_sdk_prompt_block_with_no_candidates():
    response = types.GenerateContentResponse(
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason="SAFETY"),
    )
    diagnostic = gemini_failure_diagnostic(EmptyResponseException(response), request())
    assert diagnostic["response_metadata_available"] is True
    assert diagnostic["response"]["candidate_count"] == 0
    assert diagnostic["response"]["prompt_block_reason"] == "SAFETY"


def test_timeout_does_not_invent_a_response_or_a_network_cause():
    diagnostic = gemini_failure_diagnostic(TimeoutError(), request())
    assert diagnostic["response_metadata_available"] is False
    assert "response" not in diagnostic
    assert diagnostic["http_status"] is None
    assert diagnostic["input"]["images"] == 1


def test_camel_case_metadata_and_unknown_values_are_allowlisted_and_bounded():
    response = {
        "candidates": [
            {
                "finishReason": "secret-value",
                "finishMessage": "private text",
                "content": {
                    "parts": [{"text": "private text", "thought": True, "functionCall": {"name": "private tool"}}]
                    * 300,
                },
            }
        ]
        * 12,
        "promptFeedback": {"blockReason": "private content"},
        "usageMetadata": {"totalTokenCount": -1, "thoughtsTokenCount": 42, "promptTokenCount": True},
        "headers": {"authorization": "secret"},
    }
    data = gemini_failure_diagnostic(EmptyResponseException(response), request())
    assert data["response"]["candidate_count"] == 12
    assert data["response"]["candidate_count_limited"] is True
    assert len(data["response"]["candidates"]) == 8
    candidate = data["response"]["candidates"][0]
    assert candidate["finish_reason"] == "UNRECOGNIZED"
    assert candidate["part_count_limited"] is True
    assert candidate["function_calls"] == candidate["thought_parts"] == 256
    assert data["response"]["usage"]["thoughts_token_count"] == 42
    assert data["response"]["usage"]["total_token_count"] is None
    assert data["response"]["usage"]["prompt_token_count"] is None
    assert "secret" not in json.dumps(data) and "private" not in json.dumps(data)


def test_existing_snapshot_and_retry_events_carry_diagnostics_without_extra_storage(snapshot_store, tmp_path):
    from src.config.model_configs import APIProvider, ModelInfo
    from src.llm_models.model_client.base_client import RequestTraceContext
    from src.llm_models import request_snapshot as snapshots

    provider = APIProvider(
        name="synthetic", base_url="https://example.invalid/v1beta", api_key="never-print-me", client_type="gemini"
    )
    model = ModelInfo(name="synthetic", model_identifier="synthetic", api_provider="synthetic", model_type="llm")
    trace = RequestTraceContext(task_name="planner", request_type="maisaka.planner")
    error = EmptyResponseException(
        types.GenerateContentResponse(
            candidates=[types.Candidate(finish_reason="MALFORMED_FUNCTION_CALL")],
        )
    )
    path = snapshots.save_failed_request_snapshot(
        api_provider=provider,
        client_type="gemini",
        error=error,
        internal_request=request(),
        model_info=model,
        operation="models.generate_content",
        trace_context=trace,
    )
    assert path is not None and path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    diagnostic = data["generation_attempts"][0]["error"]["gemini_diagnostic"]
    assert diagnostic["response"]["candidates"][0]["finish_reason"] == "MALFORMED_FUNCTION_CALL"
    snapshots.attach_request_snapshot(error, path)
    snapshots.update_failed_request_attempt(error, status="retrying", retry_interval=4)
    assert trace.generation_attempts[0].status == "retrying"
    assert trace.generation_attempts[0].error["gemini_diagnostic"] == diagnostic
    assert list(tmp_path.rglob("*.json")) == [path]


def test_diagnostic_failure_cannot_hide_or_replace_the_original_snapshot(snapshot_store, monkeypatch):
    from src.config.model_configs import APIProvider, ModelInfo
    from src.llm_models import request_snapshot as snapshots

    def fail(*args):
        raise ValueError("private provider metadata")

    monkeypatch.setattr(snapshots, "gemini_failure_diagnostic", fail)
    provider = APIProvider(name="synthetic", api_key="not-a-real-key", client_type="gemini")
    error = TimeoutError()
    path = snapshots.save_failed_request_snapshot(
        api_provider=provider,
        client_type="gemini",
        error=error,
        internal_request=request(),
        model_info=ModelInfo(
            name="synthetic", model_identifier="synthetic", api_provider="synthetic", model_type="llm"
        ),
        operation="models.generate_content",
    )
    assert path is not None and path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["generation_attempts"][0]["error"]["type"] == "TimeoutError"
    assert "gemini_diagnostic" not in data["generation_attempts"][0]["error"]


def test_http_error_code_available_without_response_body():
    error = EmptyResponseException()
    error.code = 429
    assert gemini_failure_diagnostic(error, request())["http_status"] == 429
    assert gemini_failure_diagnostic(error, request())["response_metadata_available"] is False


def blocked_response(reason="PROHIBITED_CONTENT"):
    return types.GenerateContentResponse(
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason=reason),
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=42, total_token_count=42),
    )


def success_response():
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(parts=[types.Part(text="synthetic answer")]))]
    )


@pytest.fixture
def blocked_request_harness(snapshot_store, monkeypatch):
    """Run real client parsing and both orchestration layers; only the transport is fake."""
    from src.config.model_configs import APIProvider, ModelInfo, TaskConfig
    from src.llm_models import utils_model as llm
    from src.llm_models.model_client.gemini_client import GeminiClient
    from src.llm_models.payload_content.context_item import ContextItemBuilder

    task = TaskConfig(model_list=["primary", "backup"], selection_strategy="sequential", hard_timeout=240)
    monkeypatch.setattr(llm.LLMOrchestrator, "_get_task_config_or_raise", lambda self: task)
    orchestrator = llm.LLMOrchestrator("planner", request_type="maisaka.planner")
    provider = APIProvider(
        name="synthetic",
        base_url="https://example.invalid/v1beta",
        api_key="never-print-me",
        client_type="gemini",
        max_retry=4,
        retry_interval=1,
    )
    models = {
        name: ModelInfo(name=name, model_identifier="gemini-2.5-flash", api_provider=provider.name, model_type="llm")
        for name in task.model_list
    }
    monkeypatch.setattr(llm.TempMethodsLLMUtils, "get_model_info_by_name", models.__getitem__)
    monkeypatch.setattr(llm.TempMethodsLLMUtils, "get_provider_by_name", lambda name: provider)
    client = GeminiClient.__new__(GeminiClient)
    client.api_provider = provider
    transport = SimpleNamespace(generate_content=AsyncMock(), generate_content_stream=AsyncMock())
    client.client = SimpleNamespace(aio=SimpleNamespace(models=transport))
    registry = AsyncMock(return_value=client)
    monkeypatch.setattr(llm.client_registry, "get_client_class_instance_async", registry)

    @asynccontextmanager
    async def usage(*args):
        yield

    monkeypatch.setattr(llm, "track_model_task_usage", usage)
    retry = Mock()
    error = Mock()
    monkeypatch.setattr(orchestrator, "_schedule_llm_retry_event", retry)
    monkeypatch.setattr(orchestrator, "_schedule_llm_error_event", error)
    items = [ContextItemBuilder().add_text_part("synthetic input").build()]
    return SimpleNamespace(
        orchestrator=orchestrator,
        models=models,
        task=task,
        transport=transport,
        registry=registry,
        retry=retry,
        error=error,
        items=items,
        request_type=llm.RequestType.RESPONSE,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_gemini_cache_usage_keeps_missing_separate_from_zero(blocked_request_harness, monkeypatch, stream):
    from src.llm_models import utils

    h = blocked_request_harness
    database = Mock()
    monkeypatch.setattr(utils, "get_db_session", lambda: nullcontext(database))
    monkeypatch.setattr(utils, "_CACHE_REPORTING_MODELS", set())

    async def chunks(first):
        yield first
        yield types.GenerateContentResponse(
            usage_metadata=types.GenerateContentResponseUsageMetadata(candidates_token_count=5, total_token_count=8200)
        )

    cases = [(4096, (True, 4096, 4096)), (0, (True, 0, 8192)), (None, (False, 0, 0)), (8193, (False, 0, 0))]
    for cached_tokens, expected in cases:
        usage = {"prompt_token_count": 8192, "candidates_token_count": 2, "thoughts_token_count": 3}
        if cached_tokens is not None:
            usage["cached_content_token_count"] = cached_tokens
        if not stream:
            usage.update(candidates_token_count=5, total_token_count=8200)
        response = success_response().model_copy(
            update={"usage_metadata": types.GenerateContentResponseUsageMetadata(**usage)}
        )
        if stream:
            h.transport.generate_content_stream.return_value = chunks(response)
        else:
            h.transport.generate_content.return_value = response

        result = await h.orchestrator.generate_response_with_context_async(
            lambda client: h.items, model_name="primary", force_stream_mode=stream
        )
        assert result.response == "synthetic answer"
        assert (result.prompt_tokens, result.completion_tokens, result.total_tokens) == (8192, 8, 8200)
        assert (
            result.prompt_cache_reported,
            result.prompt_cache_hit_tokens,
            result.prompt_cache_miss_tokens,
        ) == expected
        row = database.add.call_args.args[0]
        assert (row.prompt_cache_enabled, row.prompt_cache_hit_tokens, row.prompt_cache_miss_tokens) == expected

    assert database.add.call_count == len(cases)


@pytest.mark.asyncio
@pytest.mark.parametrize("diagnostic_fails", [False, True])
async def test_reply_shape_logging_is_single_request_and_cannot_change_response(
    blocked_request_harness, monkeypatch, diagnostic_fails
):
    from src.llm_models.model_client import gemini_client

    h = blocked_request_harness
    h.orchestrator.request_type = "maisaka.replyer"
    secret = "synthetic private reply"
    h.transport.generate_content.return_value = types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(parts=[types.Part(text=secret)])) for _ in range(2)]
    )
    info = Mock()
    monkeypatch.setattr(gemini_client.logger, "info", info)
    if diagnostic_fails:
        monkeypatch.setattr(gemini_client, "_normal_reply_shape", Mock(side_effect=ValueError("private error")))
    result = await h.orchestrator._execute_request(
        h.request_type, context_factory=lambda client: h.items, force_stream_mode=False
    )
    assert result.api_response.content == secret
    h.transport.generate_content.assert_awaited_once()
    h.retry.assert_not_called()
    if diagnostic_fails:
        info.assert_not_called()
    else:
        info.assert_called_once()
        line = info.call_args.args[0]
        assert secret not in line and "never-print-me" not in line
        payload = json.loads(line.split(": ", 1)[1])
        assert payload["candidate_count"] == 2 and payload["parsed_matches_first"] and payload["request_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_prohibited_content_stops_retry_and_fallback_with_original_diagnostic(blocked_request_harness, stream):
    from src.llm_models import request_snapshot as snapshots

    h = blocked_request_harness
    before = deepcopy(h.items)
    raw = blocked_response()
    stream_state = {"closed": False, "continued": False}

    async def chunks():
        try:
            yield raw
            stream_state["continued"] = True
            yield types.GenerateContentResponse()
        finally:
            stream_state["closed"] = True

    h.transport.generate_content.return_value = raw
    h.transport.generate_content_stream.return_value = chunks() if stream else None
    with pytest.raises(ContentBlockedError, match="本轮已停止") as captured:
        await h.orchestrator._execute_request(
            h.request_type,
            context_factory=lambda client: h.items,
            force_stream_mode=stream,
        )
    assert captured.value.ext_info is raw
    assert h.items == before
    assert h.registry.await_count == 1  # No selection of the backup model.
    assert h.transport.generate_content.await_count == (0 if stream else 1)
    assert h.transport.generate_content_stream.await_count == (1 if stream else 0)
    h.retry.assert_not_called()
    h.error.assert_called_once_with(model_name="primary", message=str(captured.value))
    # 已上报的失败尝试也计费，内容拦截不增加可用性惩罚。
    assert h.orchestrator.model_usage == {"primary": (42, 0, 0), "backup": (0, 0, 0)}
    if stream:
        assert stream_state == {"closed": True, "continued": False}
    path = next(snapshots.LLM_REQUEST_LOG_DIR.rglob("*.json"))
    payload = snapshots.read_request_snapshot(path)
    assert payload["metadata"]["status"] == "final_failed"
    assert len(payload["generation_attempts"]) == 1
    attempt = payload["generation_attempts"][0]
    assert attempt["status"] == "final_failed"
    assert attempt["error"]["type"] == "ContentBlockedError"
    diagnostic = attempt["error"]["gemini_diagnostic"]
    assert diagnostic["response"]["prompt_block_reason"] == "PROHIBITED_CONTENT"
    assert diagnostic["response"]["candidate_count"] == 0
    assert diagnostic["response"]["usage"]["total_token_count"] == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "SAFETY", "OTHER", "BLOCK_REASON_UNSPECIFIED"])
async def test_other_empty_responses_keep_retrying_without_rewriting_input(blocked_request_harness, reason):
    h = blocked_request_harness
    raw = types.GenerateContentResponse() if reason is None else blocked_response(reason)
    h.transport.generate_content.side_effect = [raw, success_response()]
    result = await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert result.api_response.content == "synthetic answer"
    assert h.transport.generate_content.await_count == 2
    assert h.registry.await_count == 1
    h.retry.assert_called_once()
    h.error.assert_not_called()


@pytest.mark.asyncio
async def test_all_plain_empty_responses_still_switch_to_backup(blocked_request_harness):
    h = blocked_request_harness
    h.transport.generate_content.side_effect = [types.GenerateContentResponse()] * 4 + [success_response()]
    result = await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert result.model_info.name == "backup"
    assert h.transport.generate_content.await_count == 5
    assert h.registry.await_count == 2
    assert h.retry.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionError("synthetic network failure")])
async def test_transport_failures_keep_the_existing_retry_policy(blocked_request_harness, failure):
    h = blocked_request_harness
    h.transport.generate_content.side_effect = [failure, success_response()]
    result = await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert result.api_response.content == "synthetic answer"
    assert h.transport.generate_content.await_count == 2
    h.retry.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_block_precedes_content_processing(blocked_request_harness, stream, monkeypatch):
    from src.llm_models.model_client import gemini_client

    h = blocked_request_harness
    raw = blocked_response()
    parser = Mock(side_effect=AssertionError("blocked response reached content processing"))
    monkeypatch.setattr(gemini_client, "_process_stream_chunk" if stream else "_collect_function_calls", parser)

    async def chunks():
        yield raw

    h.transport.generate_content.return_value = raw
    h.transport.generate_content_stream.return_value = chunks() if stream else None
    with pytest.raises(ContentBlockedError):
        await h.orchestrator._execute_request(
            h.request_type,
            context_factory=lambda client: h.items,
            force_stream_mode=stream,
        )
    parser.assert_not_called()
    h.retry.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_is_not_reported_as_content_block(blocked_request_harness):
    h = blocked_request_harness
    h.transport.generate_content.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    h.retry.assert_not_called()
    h.error.assert_not_called()
    assert h.orchestrator.model_usage["primary"] == (0, 0, 0)


@pytest.mark.asyncio
async def test_stream_interrupt_precedes_block_and_closes_generator():
    from src.llm_models.model_client.gemini_client import _default_stream_response_handler

    interrupt = asyncio.Event()
    interrupt.set()
    closed = []

    async def chunks():
        try:
            yield blocked_response()
        finally:
            closed.append(True)

    with pytest.raises(ReqAbortException):
        await _default_stream_response_handler(chunks(), interrupt, logical_turn_id="synthetic")
    assert closed == [True]


@pytest.mark.asyncio
async def test_snapshot_storage_failure_does_not_enable_retries(blocked_request_harness, monkeypatch):
    from src.llm_models import request_snapshot as snapshots

    h = blocked_request_harness
    monkeypatch.setattr(snapshots, "_write_snapshot", Mock(side_effect=OSError("synthetic storage failure")))
    h.transport.generate_content.return_value = blocked_response()
    with pytest.raises(ContentBlockedError):
        await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert h.transport.generate_content.await_count == h.registry.await_count == 1
    h.retry.assert_not_called()
    h.error.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["grok-4.5", "grok-4.6", "grok-4.7"])
@pytest.mark.parametrize("stream", [False, True])
async def test_prohibited_content_uses_only_configured_grok(blocked_request_harness, identifier, stream):
    h = blocked_request_harness
    h.models["backup"].model_identifier = identifier
    before = deepcopy(h.items)
    h.transport.generate_content.side_effect = [blocked_response(), success_response()]

    async def chunks(response):
        yield response

    h.transport.generate_content_stream.side_effect = (
        [chunks(blocked_response()), chunks(success_response())] if stream else None
    )
    result = await h.orchestrator._execute_request(
        h.request_type, context_factory=lambda client: h.items, force_stream_mode=stream
    )
    assert result.model_info.name == "backup"
    assert h.items == before
    assert h.registry.await_count == 2
    assert h.orchestrator.model_usage["primary"] == (42, 0, 0)
    h.retry.assert_not_called()
    h.error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["grok-4.70", "my-grok-4.7", "grok-4.7-preview", "gemini-2.5-flash"])
async def test_content_fallback_does_not_guess_model_identifiers(blocked_request_harness, identifier):
    h = blocked_request_harness
    h.models["backup"].model_identifier = identifier
    h.transport.generate_content.return_value = blocked_response()
    with pytest.raises(ContentBlockedError):
        await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert h.registry.await_count == 1
    h.retry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy_grok", "custom", "disabled"])
async def test_content_fallback_respects_explicit_model(blocked_request_harness, mode):
    h = blocked_request_harness
    h.task.gemini_fallback_mode = mode
    h.task.gemini_fallback_model = "backup"
    h.models["backup"].model_identifier = "grok-4.7"
    h.transport.generate_content.return_value = blocked_response()
    with pytest.raises(ContentBlockedError):
        await h.orchestrator._execute_request(
            h.request_type, context_factory=lambda client: h.items, model_name="primary"
        )
    assert h.registry.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["blocked", "empty", "cancel"])
@pytest.mark.parametrize("mode", ["legacy_grok", "custom"])
async def test_content_fallback_never_returns_to_other_models(blocked_request_harness, failure, mode):
    h = blocked_request_harness
    h.task.gemini_fallback_mode = mode
    h.task.gemini_fallback_model = "backup"
    h.models["backup"].model_identifier = "grok-4.7"
    h.models["other"] = h.models["primary"].model_copy(update={"name": "other"})
    h.task.model_list.insert(1, "other")
    tail = {
        "blocked": [blocked_response()],
        "empty": [types.GenerateContentResponse()] * 4,
        "cancel": [asyncio.CancelledError()],
    }[failure]
    h.transport.generate_content.side_effect = [blocked_response(), *tail]
    expected = {"blocked": ContentBlockedError, "empty": EmptyResponseException, "cancel": asyncio.CancelledError}[
        failure
    ]
    with pytest.raises(expected):
        await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert h.registry.await_count == 2
    assert h.orchestrator.model_usage["primary"] == (42, 0, 0)
    assert h.orchestrator.model_usage["backup"][2] == 0
    assert h.orchestrator.model_usage["other"] == (0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy_grok", "custom", "disabled"])
@pytest.mark.parametrize("metadata_only", [False, True])
async def test_late_stream_block_cannot_mix_model_outputs(blocked_request_harness, mode, metadata_only, monkeypatch):
    from src.llm_models.model_client import gemini_client

    h = blocked_request_harness
    h.task.gemini_fallback_mode = mode
    h.task.gemini_fallback_model = "backup"
    h.models["backup"].model_identifier = "grok-4.7"
    received = Mock(wraps=gemini_client._process_stream_chunk)
    monkeypatch.setattr(gemini_client, "_process_stream_chunk", received)
    first = types.GenerateContentResponse(model_version="synthetic") if metadata_only else success_response()

    async def chunks():
        yield first
        yield blocked_response()

    h.transport.generate_content_stream.return_value = chunks()
    with pytest.raises(ContentBlockedError) as captured:
        await h.orchestrator._execute_request(
            h.request_type,
            context_factory=lambda client: h.items,
            force_stream_mode=True,
        )
    assert captured.value.stream_started
    received.assert_called_once()
    assert received.call_args.args[0] is first
    assert h.registry.await_count == 1
    h.retry.assert_not_called()


@pytest.mark.asyncio
async def test_grok_outside_task_is_not_added_to_candidates(blocked_request_harness):
    h = blocked_request_harness
    h.models["unlisted"] = h.models["backup"].model_copy(update={"name": "unlisted", "model_identifier": "grok-4.7"})
    h.transport.generate_content.return_value = blocked_response()
    with pytest.raises(ContentBlockedError):
        await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert h.registry.await_count == 1


@pytest.mark.asyncio
async def test_previously_failed_grok_is_not_replayed_after_block(blocked_request_harness):
    h = blocked_request_harness
    h.models["primary"].model_identifier = "grok-4.7"
    h.transport.generate_content.side_effect = [types.GenerateContentResponse()] * 4 + [blocked_response()]
    with pytest.raises(ContentBlockedError):
        await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert h.registry.await_count == 2
    assert h.transport.generate_content.await_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy_grok", "custom"])
async def test_grok_switch_rebuilds_request_for_target_client(blocked_request_harness, mode):
    from src.llm_models.model_client.base_client import APIResponse

    h = blocked_request_harness
    h.task.gemini_fallback_mode = mode
    h.task.gemini_fallback_model = "backup"
    h.models["backup"].model_identifier = "grok-4.7" if mode == "legacy_grok" else "non-grok-generation"
    target = Mock()
    response = APIResponse()
    target.get_response = AsyncMock(return_value=response)
    primary = h.registry.return_value
    h.registry.side_effect = [primary, target]
    h.transport.generate_content.return_value = blocked_response()
    factories = []

    def context_factory(client, model):
        factories.append((client, model.name))
        return h.items

    result = await h.orchestrator._execute_request(h.request_type, context_factory=context_factory)
    assert result.api_response is response
    assert factories == [(primary, "primary"), (target, "backup")]
    target.get_response.assert_awaited_once()
    h.error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_custom_fallback_selects_non_grok_by_name_and_rebuilds_context(blocked_request_harness, stream):
    h = blocked_request_harness
    h.task.gemini_fallback_mode = "custom"
    h.task.gemini_fallback_model = "backup"
    h.models["grok"] = h.models["backup"].model_copy(update={"name": "grok", "model_identifier": "grok-4.7"})
    h.task.model_list.insert(1, "grok")
    h.transport.generate_content.side_effect = [blocked_response(), success_response()]

    async def chunks(response):
        yield response

    h.transport.generate_content_stream.side_effect = (
        [chunks(blocked_response()), chunks(success_response())] if stream else None
    )
    prepared = []

    def factory(client, model):
        prepared.append(model.name)
        return h.items

    result = await h.orchestrator._execute_request(h.request_type, context_factory=factory, force_stream_mode=stream)
    assert result.model_info.name == "backup"
    assert prepared == ["primary", "backup"]
    assert h.orchestrator.model_usage["grok"] == (0, 0, 0)
    h.retry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,target", [("disabled", "backup"), ("legacy_grok", "backup"), ("custom", "unlisted")])
async def test_disabled_stale_or_outside_target_never_implicitly_selects_custom(blocked_request_harness, mode, target):
    h = blocked_request_harness
    h.task.gemini_fallback_mode = mode
    h.task.gemini_fallback_model = target
    h.models["unlisted"] = h.models["backup"].model_copy(update={"name": "unlisted"})
    if mode == "disabled":
        h.models["backup"].model_identifier = "grok-4.7"
    h.transport.generate_content.return_value = blocked_response()
    with pytest.raises(ContentBlockedError):
        await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert h.registry.await_count == 1
    h.retry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["custom", "disabled"])
async def test_fallback_setting_does_not_change_normal_failure_candidates(blocked_request_harness, mode):
    h = blocked_request_harness
    h.task.gemini_fallback_mode = mode
    h.task.gemini_fallback_model = "primary"
    h.transport.generate_content.side_effect = [types.GenerateContentResponse()] * 4 + [success_response()]
    result = await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert result.model_info.name == "backup"
    assert h.transport.generate_content.await_count == 5
    assert h.retry.call_count == 3


@pytest.fixture
def fallback_config_workspace(tmp_path, monkeypatch):
    import tomlkit

    from src.config.shared_models import extract_bot_model_settings, extract_catalog
    from src.config.config import MODEL_CONFIG_VERSION
    from src.host.registry import Registry
    from src.webui.routers import config as routes

    data = {
        "inner": {"version": MODEL_CONFIG_VERSION},
        "api_providers": [{"name": "synthetic", "base_url": "https://example.invalid/v1", "api_key": "synthetic"}],
        "models": [
            {"name": name, "model_identifier": identifier, "api_provider": "synthetic", "model_type": "llm"}
            for name, identifier in [("primary", "gemini-synthetic"), ("backup", "non-grok-generation")]
        ],
        "model_task_config": {"planner": {"model_list": ["primary", "backup"], "hard_timeout": 83}},
    }
    registry = Registry(tmp_path)
    registry.create()
    paths = []
    for name in ["first", "second"]:
        directory = tmp_path / "bots" / name
        (directory / "config").mkdir(parents=True)
        registry.add_bot(name, directory, owned=True, initialization="initialized")
        path = directory / "config" / "model_config.toml"
        path.write_text(tomlkit.dumps(extract_bot_model_settings(data)), encoding="utf-8")
        paths.append(path)
    catalog = tmp_path / "host" / "model_catalog.toml"
    catalog.write_text(tomlkit.dumps(extract_catalog(data)), encoding="utf-8")
    monkeypatch.setenv("MAIBOT_SHARED_MODEL_CATALOG", str(catalog))
    monkeypatch.setattr(routes, "CONFIG_DIR", paths[0].parent)
    reload = AsyncMock()
    monkeypatch.setattr(routes, "_reload_model_config_after_save", reload)
    current = routes.get_model_config()["config"]
    data.update(_shared_catalog=current["_shared_catalog"], _task_revision=current["_task_revision"])
    return SimpleNamespace(data=data, paths=paths, catalog=catalog, routes=routes, reload=reload)


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_mode", ["legacy_grok", "disabled", None])
async def test_real_config_save_roundtrip_and_default_reset_clear_custom(fallback_config_workspace, reset_mode):
    import tomllib

    from src.config.config import MODEL_CONFIG_VERSION, ModelConfig, load_config_from_file

    h = fallback_config_workspace
    original_catalog = h.catalog.read_bytes()
    task = h.data["model_task_config"]["planner"]
    task.update(gemini_fallback_mode="custom", gemini_fallback_model="backup")
    assert (await h.routes.update_model_config(h.data))["success"]
    loaded, updated = load_config_from_file(ModelConfig, h.paths[0], MODEL_CONFIG_VERSION, True)
    assert not updated
    assert loaded.model_task_config.planner.gemini_fallback_model == "backup"
    assert loaded.model_task_config.planner.hard_timeout == 83
    saved = h.routes.get_model_config()["config"]
    h.data.update(_shared_catalog=saved["_shared_catalog"], _task_revision=saved["_task_revision"])
    assert saved["model_task_config"]["planner"]["gemini_fallback_mode"] == "custom"
    assert "models" not in tomllib.loads(h.paths[0].read_text(encoding="utf-8"))
    if reset_mode is None:
        task.pop("gemini_fallback_mode")
        task.pop("gemini_fallback_model")
    else:
        task["gemini_fallback_mode"] = reset_mode  # Deliberately retain stale custom target in the submitted form.
    await h.routes.update_model_config(h.data)
    persisted = tomllib.loads(h.paths[0].read_text(encoding="utf-8"))["model_task_config"]["planner"]
    assert persisted["gemini_fallback_mode"] == (reset_mode or "legacy_grok")
    assert persisted["gemini_fallback_model"] == ""
    loaded, _ = load_config_from_file(ModelConfig, h.paths[0], MODEL_CONFIG_VERSION, True)
    assert loaded.model_task_config.planner.gemini_fallback_model == ""
    assert h.catalog.read_bytes() == original_catalog
    assert h.reload.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["empty", "outside", "missing", "embedding", "provider", "mode"])
async def test_real_config_save_rejects_invalid_custom_reference_atomically(fallback_config_workspace, case):
    h = fallback_config_workspace
    task = h.data["model_task_config"]["planner"]
    task.update(gemini_fallback_mode="custom", gemini_fallback_model="backup")
    if case == "empty":
        task["gemini_fallback_model"] = ""
    elif case == "outside":
        task["model_list"] = ["primary"]
    elif case == "missing":
        h.data["models"].pop()
    elif case == "embedding":
        h.data["models"][1]["model_type"] = "embedding"
    elif case == "provider":
        h.data["models"][1]["api_provider"] = "missing"
    else:
        task["gemini_fallback_mode"] = "unknown"
    before = [path.read_bytes() for path in [h.catalog, *h.paths]]
    with pytest.raises(h.routes.HTTPException) as exc:
        await h.routes.update_model_config(h.data)
    assert exc.value.status_code == 400
    assert "备用模型" in exc.value.detail or case == "mode"
    assert [path.read_bytes() for path in [h.catalog, *h.paths]] == before
    h.reload.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["delete", "embedding", "provider"])
async def test_shared_catalog_change_protects_other_bots_custom_reference(fallback_config_workspace, change):
    import tomlkit

    from src.config.shared_models import extract_bot_model_settings, missing_references

    h = fallback_config_workspace
    other = deepcopy(h.data)
    other["model_task_config"]["planner"].update(gemini_fallback_mode="custom", gemini_fallback_model="backup")
    h.paths[1].write_text(tomlkit.dumps(extract_bot_model_settings(other)), encoding="utf-8")
    h.data["model_task_config"]["planner"]["model_list"] = ["primary"]
    if change == "delete":
        h.data["models"].pop()
    elif change == "provider":
        h.data["api_providers"] = []
    else:
        h.data["models"][1]["model_type"] = "embedding"
    before = [path.read_bytes() for path in [h.catalog, *h.paths]]
    with pytest.raises(h.routes.HTTPException) as exc:
        await h.routes.update_model_config(h.data)
    assert exc.value.status_code == 400
    assert "second" in exc.value.detail and "Gemini备用模型" in exc.value.detail
    assert [path.read_bytes() for path in [h.catalog, *h.paths]] == before
    other["models"] = h.data["models"]
    other["api_providers"] = h.data["api_providers"]
    assert any("Gemini备用模型" in error for error in missing_references(other))


@pytest.mark.parametrize("old_version", ["1.17.25", "1.17.26", "1.17.27", "1.17.30"])
def test_old_config_upgrade_and_generated_template_preserve_legacy_defaults(tmp_path, monkeypatch, old_version):
    import tomlkit
    import tomllib

    from src.config.config import MODEL_CONFIG_VERSION, ModelConfig, generate_new_config_file, load_config_from_file
    from src.config.model_configs import TaskConfig

    monkeypatch.delenv("MAIBOT_SHARED_MODEL_CATALOG", raising=False)
    path = tmp_path / "model_config.toml"
    generate_new_config_file(ModelConfig, path, MODEL_CONFIG_VERSION, True)
    text = path.read_text(encoding="utf-8")
    assert "gemini_fallback_mode" in text and "Gemini明确内容拦截后的备用策略" in text
    data = tomllib.loads(text)
    for name, task in data["model_task_config"].items():
        if name != "web_search":
            assert task.pop("gemini_fallback_mode") == "legacy_grok"
            assert task.pop("gemini_fallback_model") == ""
    assert MODEL_CONFIG_VERSION == "1.17.32"
    if old_version == "1.17.30":
        # The official speech template has TTS assignments but no fork emoji task.
        del data["model_task_config"]["emoji"]
        data["models"].append(
            {
                **data["models"][0],
                "name": "narrator",
                "model_identifier": "synthetic-tts",
                "model_type": "tts",
                "extra_params": {"voice_id": "synthetic"},
            }
        )
        data["model_task_config"]["tts"]["model_list"] = ["narrator"]
    data["inner"]["version"] = old_version
    data["model_task_config"]["planner"]["hard_timeout"] = 83
    path.write_text(tomlkit.dumps(data), encoding="utf-8")
    loaded, updated = load_config_from_file(ModelConfig, path, MODEL_CONFIG_VERSION, True)
    assert updated
    assert loaded.model_task_config.planner.gemini_fallback_mode == "legacy_grok"
    migrated = tomllib.loads(path.read_text(encoding="utf-8"))
    for name, task in migrated["model_task_config"].items():
        if name != "web_search":
            assert task.pop("gemini_fallback_mode") == "legacy_grok"
            assert task.pop("gemini_fallback_model") == ""
    migrated["inner"]["version"] = old_version
    if old_version == "1.17.30":
        assert migrated["model_task_config"].pop("emoji")["model_list"] == []
    assert migrated == data
    schema = TaskConfig.model_json_schema()["properties"]
    assert schema["gemini_fallback_mode"]["enum"] == ["legacy_grok", "custom", "disabled"]
    assert schema["gemini_fallback_model"]["default"] == ""


@pytest.mark.parametrize("old_version", ["1.17.27", "1.17.28"])
def test_fork_schema_upgrade_preserves_custom_and_adds_opt_in_tts(fallback_config_workspace, old_version):
    import tomllib
    import tomlkit

    from src.config.config import MODEL_CONFIG_VERSION, ModelConfig, load_config_from_file
    from src.config.shared_models import extract_bot_model_settings

    h = fallback_config_workspace
    h.data["inner"]["version"] = old_version
    h.data["model_task_config"]["emoji"] = {
        "model_list": ["primary", "backup"],
        "gemini_fallback_mode": "custom",
        "gemini_fallback_model": "backup",
    }
    h.data["model_task_config"]["planner"].update(gemini_fallback_mode="custom", gemini_fallback_model="backup")
    h.paths[0].write_text(tomlkit.dumps(extract_bot_model_settings(h.data)), encoding="utf-8")
    original_catalog = h.catalog.read_bytes()
    loaded, updated = load_config_from_file(ModelConfig, h.paths[0], MODEL_CONFIG_VERSION, True)
    assert updated
    task = loaded.model_task_config.planner
    assert loaded.model_task_config.emoji.model_list == ["primary", "backup"]
    assert loaded.model_task_config.emoji.gemini_fallback_model == "backup"
    assert loaded.model_task_config.tts.model_list == []
    assert (task.gemini_fallback_mode, task.gemini_fallback_model, task.hard_timeout) == ("custom", "backup", 83)
    assert loaded.models[0].max_images == 0
    assert (loaded.models[0].image_min_side, loaded.models[0].image_max_side) == (1, 8000)
    persisted = tomllib.loads(h.paths[0].read_text(encoding="utf-8"))
    assert persisted["inner"]["version"] == MODEL_CONFIG_VERSION
    assert persisted["model_task_config"]["tts"]["model_list"] == []
    assert h.catalog.read_bytes() == original_catalog
    _, updated = load_config_from_file(ModelConfig, h.paths[0], MODEL_CONFIG_VERSION, True)
    assert not updated


async def test_shared_catalog_normal_deletion_keeps_upstream_cross_bot_cleanup(fallback_config_workspace):
    import tomllib

    h = fallback_config_workspace
    h.data["models"].pop()
    h.data["model_task_config"]["planner"]["model_list"] = ["primary"]
    assert (await h.routes.update_model_config(h.data))["success"]
    for path in h.paths:
        task = tomllib.loads(path.read_text(encoding="utf-8"))["model_task_config"]["planner"]
        assert task["model_list"] == ["primary"]
        assert task["gemini_fallback_mode"] == "legacy_grok"
        assert task["gemini_fallback_model"] == ""
        assert task["hard_timeout"] == 83


def test_empty_task_inherits_whole_fallback_config_and_refreshes(monkeypatch):
    from src.config.model_configs import ModelTaskConfig, TaskConfig
    from src.llm_models import utils_model as llm

    tasks = ModelTaskConfig(
        utils=TaskConfig(model_list=["synthetic"], gemini_fallback_mode="custom", gemini_fallback_model="synthetic")
    )
    monkeypatch.setattr(llm.config_manager, "get_model_config", lambda: SimpleNamespace(model_task_config=tasks))
    orchestrator = llm.LLMOrchestrator("fast_model")
    assert orchestrator.model_for_task is tasks.utils
    tasks.utils = TaskConfig(model_list=["synthetic"], gemini_fallback_mode="disabled")
    assert orchestrator._refresh_task_config() is tasks.utils
    assert orchestrator.model_for_task.gemini_fallback_mode == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy_grok", "custom", "disabled"])
async def test_rate_limit_keeps_original_retry_instead_of_content_fallback(blocked_request_harness, mode):
    from src.llm_models.exceptions import RespNotOkException

    h = blocked_request_harness
    h.task.gemini_fallback_mode = mode
    h.task.gemini_fallback_model = "backup"
    h.transport.generate_content.side_effect = [RespNotOkException(429), success_response()]
    result = await h.orchestrator._execute_request(h.request_type, context_factory=lambda client: h.items)
    assert result.model_info.name == "primary"
    assert h.registry.await_count == 1
    h.retry.assert_called_once()
