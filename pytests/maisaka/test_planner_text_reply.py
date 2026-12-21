"""Fork-retained Planner/Focus contracts, adapted to 1.3.16 supplement orchestration.

Upstream removed this suite. Keep its reply, cancellation and extension coverage;
set_reply_options was removed from the product, so assert the new supplement path.
"""

from datetime import datetime
from types import SimpleNamespace
from typing import List, Optional
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import ImageComponent, MessageSequence, TextComponent
from src.common.data_models.reply_generation_data_models import LLMCompletionResult, ReplyGenerationResult
from src.common.i18n import use_locale
from src.config.config import global_config
from src.core.tooling import ToolExecutionResult, ToolInvocation, ToolRegistry
from src.llm_models.payload_content.tool_option import ToolCall
from src.maisaka import reasoning_engine as engine_module
from src.maisaka.builtin_tool import reply as reply_module
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext, PostProcessedReplyMessage
from src.maisaka.builtin_tool.provider import MaisakaBuiltinToolProvider
from src.maisaka.chat_loop_service import ChatResponse, MaisakaChatLoopService
from src.maisaka.context.messages import InternalContextMessage, SessionBackedMessage, ToolResultMessage
from src.maisaka.quote.counter import ReplyQuoteCounter
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine
from src.maisaka.reply_supplement import ReplySupplement, ReplySupplementPlan
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult


def _message(message_id: str) -> SessionMessage:
    message = SessionMessage(message_id, datetime.now(), "test", received_at=datetime.now())
    message.session_id = "chat"
    message.message_info = MessageInfo(UserInfo("user", "User"))
    message.raw_message = MessageSequence([TextComponent(message_id)])
    message.processed_plain_text = message_id
    return message


def _history(message: SessionMessage) -> SessionBackedMessage:
    return SessionBackedMessage.from_session_message(
        message, raw_message=message.raw_message, visible_text=message.processed_plain_text
    )


def _response(content: str = "安慰对方，简短回应。", calls: Optional[List[ToolCall]] = None) -> ChatResponse:
    result = LLMResponseResult.from_portable_output(
        response=content, reasoning="不能作为回复指导的原生推理", tool_calls=calls or []
    )
    return ChatResponse(
        output_items=result.output_items,
        request_messages=[],
        selected_history_count=1,
        tool_count=len(calls or []),
        prompt_tokens=0,
        built_message_count=0,
        completion_tokens=0,
        total_tokens=0,
    )


@pytest.fixture
def engine(monkeypatch) -> MaisakaReasoningEngine:
    monkeypatch.setattr(global_config.experimental, "passive_replyer", True)
    monkeypatch.setattr(reply_module, "get_bot_account", lambda *args: "bot")
    monkeypatch.setattr(reply_module, "get_reply_extensions", lambda context: {})
    runtime = SimpleNamespace(
        session_id="chat",
        log_prefix="[test]",
        _chat_history=[_history(_message("original"))],
        chat_stream=SimpleNamespace(platform="test", is_group_session=True, group_id="group", user_id="", account_id="bot"),
        _end_planner_continuation=Mock(),
        _reset_consecutive_wait_count=Mock(),
        # Match the real 1.3.15 runtime; both reply-target cases read this field.
        _consecutive_wait_count=0,
        _enter_stop_state=Mock(),
        _has_pending_messages=lambda: False,
        build_reply_history=AsyncMock(return_value=[]),
        _update_stage_status=Mock(),
        expand_message_id_aliases=lambda args: args,
        is_action_tool_currently_available=lambda name: name != "reply",
        _tool_registry=ToolRegistry(),
        update_deferred_tool_specs=Mock(),
        set_current_action_tool_names=Mock(),
        sync_discovered_deferred_tools_with_context=Mock(),
        get_discovered_deferred_tool_specs=lambda: [],
        build_deferred_tools_reminder=lambda: "",
        _max_context_size=100,
        _cycle_counter=1,
        _chat_loop_service=SimpleNamespace(
            select_llm_context_messages=lambda *a, **kw: ([], 0), planner_request_snapshot=None,
        ),
    )
    result = MaisakaReasoningEngine(runtime)
    runtime._reasoning_engine = result
    runtime._tool_registry.register_provider(MaisakaBuiltinToolProvider(result.build_builtin_tool_handlers()))
    result._emit_planner_progress = AsyncMock()
    result._record_tool_execution_effects = AsyncMock()
    result._append_tool_execution_result = Mock()
    return result


async def _act(engine: MaisakaReasoningEngine, response: ChatResponse, state: CycleRuntimeState) -> bool:
    return await engine._handle_planner_response_actions(
        response=response,
        cycle_detail=SimpleNamespace(time_records={}),
        state=state,
        planner_extra_lines=state.planner_extra_lines,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_text_executes_once_preserves_guidance_and_ends(engine, monkeypatch, success):
    response = _response()
    engine._last_reasoning_content = response.content
    target = engine._runtime._chat_history[0].original_message
    state = CycleRuntimeState(reply_target_message=target)
    execute = AsyncMock(
        return_value=ToolExecutionResult(
            tool_name="reply",
            success=success,
            content="已发送" if success else "",
            error_message="发送失败" if not success else "",
            metadata={"send_results": [{"success": True}]},
        )
    )
    monkeypatch.setattr(engine_module, "execute_reply", execute)
    snapshot = object()
    engine._runtime._chat_loop_service.planner_request_snapshot = snapshot
    supplement = AsyncMock(return_value=object())
    monkeypatch.setattr(engine_module, "generate_reply_supplement", supplement)

    assert await _act(engine, response, state)

    execute.assert_awaited_once()
    arguments = execute.call_args.args[1]
    assert arguments["reply_intent"] == response.content == "安慰对方，简短回应。"
    assert arguments == {"msg_id": target.message_id, "reply_intent": response.content}
    assert execute.call_args.kwargs["target_message"] is target
    await execute.call_args.kwargs["supplement_runner"]()
    supplement.assert_awaited_once_with(snapshot, response.content, "chat", True)
    assert state.cycle_end.reason == ("planner_reply_end" if success else "planner_reply_failed")
    assert state.tool_monitor_results[0]["tool_call_source"] == "planner_text"
    if not success:
        assert "部分消息已发送" in state.cycle_end.detail
    assert not any(isinstance(message, ToolResultMessage) for message in engine._runtime._chat_history)
    assert not response.tool_calls
    engine._runtime._enter_stop_state.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["query_memory", "wait"])
async def test_text_with_tools_never_starts_reply(engine, monkeypatch, tool_name):
    execute = AsyncMock()
    monkeypatch.setattr(engine_module, "execute_reply", execute)
    pause = tool_name == "wait"
    engine._handle_tool_calls = AsyncMock(return_value=(pause, tool_name if pause else "", [], []))
    state = CycleRuntimeState()
    assert await _act(engine, _response(calls=[ToolCall("call", tool_name, {})]), state) is pause
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_reasoning_only_does_not_reply(engine, monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(engine_module, "execute_reply", execute)
    state = CycleRuntimeState()
    assert await _act(engine, _response(""), state)
    execute.assert_not_awaited()
    assert state.cycle_end.reason == "planner_no_tool_end"


@pytest.mark.asyncio
async def test_missing_real_target_is_an_explicit_failure(engine, monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(engine_module, "execute_reply", execute)
    state = CycleRuntimeState()
    assert await _act(engine, _response(), state)
    execute.assert_not_awaited()
    assert state.cycle_end.reason == "planner_reply_failed"
    assert "没有可回复的真实消息" in state.cycle_end.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_reply_exception_ends_without_retry_but_cancellation_propagates(engine, monkeypatch, cancelled):
    error = asyncio.CancelledError() if cancelled else ValueError("引用配置无效")
    execute = AsyncMock(side_effect=error)
    monkeypatch.setattr(engine_module, "execute_reply", execute)
    state = CycleRuntimeState(reply_target_message=engine._runtime._chat_history[0].original_message)
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await _act(engine, _response(), state)
    else:
        assert await _act(engine, _response(), state)
        assert state.cycle_end.reason == "planner_reply_failed"
        assert "ValueError: 引用配置无效" in state.cycle_end.detail
        engine._runtime._enter_stop_state.assert_called_once()
    execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_valid_target", [True, False])
async def test_reply_target_is_fixed_before_request_and_refreshed_next_round(engine, monkeypatch, has_valid_target):
    engine._build_action_tool_definitions = AsyncMock(return_value=([], ""))
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    engine._build_planner_injected_user_messages = AsyncMock(return_value=[])
    engine._emit_flow_step = AsyncMock()
    monkeypatch.setattr(engine_module, "resolve_enable_visual_planner", lambda: True)
    original = engine._runtime._chat_history[0].original_message
    later = _message("later")
    notification = _message("notification")
    notification.is_notify = True
    foreign_message = _message("foreign")
    foreign_message.session_id = "another-chat"
    notice = InternalContextMessage(
        raw_message=MessageSequence([TextComponent("内部通知")]), visible_text="内部通知", timestamp=datetime.now()
    )
    invalid_targets = [_history(notification), _history(foreign_message), notice]
    if not has_valid_target:
        engine._runtime._chat_history.clear()
    engine._runtime._chat_history.extend(invalid_targets)

    async def request(**kwargs):
        engine._runtime._chat_history.extend([_history(later), *invalid_targets])
        return _response()

    engine._run_interruptible_planner = request
    first, second = CycleRuntimeState(), CycleRuntimeState()
    for state in (first, second):
        await engine._run_planner_request(
            trigger_message=original, source_messages=[original], round_index=0, round_text="test", state=state
        )
    assert first.reply_target_message is (original if has_valid_target else None)
    assert second.reply_target_message is later
    # 使用真实引用快照和引用规则，不能 mock 掉此次报错所在的调用链。
    counter = ReplyQuoteCounter("chat")
    counter.record(original)
    counter.record(later)
    engine._runtime.get_reply_quote_context = counter.snapshot
    engine._runtime.chat_stream.account_id = "bot"
    monkeypatch.setattr(global_config.chat.reply_style, "group_quote_frequency", "occasionally")
    for state in (first, second):
        if state.reply_target_message is not None:
            _, probability = await reply_module._resolve_reply_quote(
                BuiltinToolRuntimeContext(engine, engine._runtime), "回复正文", state.reply_target_message, "bot"
            )
            assert 0 <= probability <= 1


@pytest.mark.asyncio
async def test_normal_tools_use_supplement_but_focus_provider_keeps_reply(engine):
    definitions, _ = await engine._build_action_tool_definitions(CycleRuntimeState(), engine._runtime._chat_history)
    by_name = {item["name"]: item for item in definitions}
    assert "reply" not in by_name
    assert "set_reply_options" not in by_name
    assert "stop" not in by_name
    assert "wait" in by_name
    # Focus 直接使用 Provider，不经过普通模式的定义转换。
    focus_spec = await engine._runtime._tool_registry.get_tool_spec("reply")
    assert focus_spec.parameters_schema["required"] == ["chat_anlyze"]
    assert not await engine._runtime._tool_registry.has_tool("set_reply_options")


@pytest.mark.asyncio
async def test_supplement_without_request_snapshot_fails_without_generation_or_sending(engine, monkeypatch):
    async def execute_with_supplement(*args, **kwargs):
        return await kwargs["supplement_runner"]()

    execute = AsyncMock(side_effect=execute_with_supplement)
    monkeypatch.setattr(engine_module, "execute_reply", execute)
    generation = AsyncMock()
    monkeypatch.setattr(engine_module, "generate_reply_supplement", generation)
    state = CycleRuntimeState(reply_target_message=engine._runtime._chat_history[0].original_message)
    assert await _act(engine, _response(), state)
    assert state.cycle_end.reason == "planner_reply_failed"
    assert "Planner 请求快照" in state.cycle_end.detail
    generation.assert_not_awaited()
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_old_reply_call_cannot_send_in_passive_mode(engine, monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(reply_module, "execute_reply", execute)
    _, _, _, results = await engine._handle_tool_calls(
        [ToolCall("old", "reply", {"msg_id": "original", "chat_anlyze": "旧指令"})],
        "",
        SimpleNamespace(),
        CycleRuntimeState(),
    )
    assert not results[0]["success"]
    assert "直接输出" in results[0]["summary"]
    execute.assert_not_awaited()


@pytest.mark.parametrize("locale", ["zh-CN", "en-US", "ja-JP"])
@pytest.mark.parametrize("enabled", [False, True])
def test_prompt_and_tail_reminder_follow_experimental_switch(monkeypatch, locale, enabled):
    monkeypatch.setattr(global_config.experimental, "passive_replyer", enabled)
    monkeypatch.setattr(engine_module.global_config.experimental, "focus_mode", False)
    service = MaisakaChatLoopService(is_group_chat=True)
    with use_locale(locale):
        prompt = service._build_chat_system_prompt()
        reminder = service._build_planner_final_user_reminder()
    assert service._get_chat_prompt_name() == ("planner_passive_group" if enabled else "planner_default_group")
    # 1.4.5 参数协议放在工具声明，动作选择放在加载的回合提醒中。
    assert prompt
    assert "set_reply_options" not in prompt
    assert "stop()" not in prompt
    assert "wait" in reminder
    if enabled:
        assert "wait" in reminder
    else:
        assert "reply" in reminder


@pytest.mark.asyncio
async def test_disabled_mode_restores_reply_tool_and_does_not_send_text(engine, monkeypatch):
    monkeypatch.setattr(global_config.experimental, "passive_replyer", False)
    state = CycleRuntimeState()
    definitions, _ = await engine._build_action_tool_definitions(state, engine._runtime._chat_history)
    names = {item["name"] for item in definitions}
    assert "reply" in names
    assert "set_reply_options" not in names
    execute = AsyncMock(return_value=ToolExecutionResult(tool_name="reply", success=True))
    monkeypatch.setattr(reply_module, "execute_reply", execute)
    passive_execute = AsyncMock()
    monkeypatch.setattr(engine_module, "execute_reply", passive_execute)
    assert await _act(engine, _response(), state)
    assert state.cycle_end.reason == "planner_no_tool_end"
    passive_execute.assert_not_awaited()
    _, _, _, results = await engine._handle_tool_calls(
        [ToolCall("normal", "reply", {"msg_id": "original", "chat_anlyze": "回复指导"})],
        "", SimpleNamespace(), state,
    )
    assert results[0]["success"]
    execute.assert_awaited_once()
    _, _, _, results = await engine._handle_tool_calls(
        [ToolCall("options", "set_reply_options", {})], "", SimpleNamespace(), CycleRuntimeState(),
    )
    assert not results[0]["success"]
    assert not hasattr(engine, "_reply_options")


@pytest.mark.parametrize("enabled", [False, True])
def test_focus_prompt_ignores_passive_replyer_switch(monkeypatch, enabled):
    from src.maisaka.focus.group_runtime import FocusChatLoopService

    monkeypatch.setattr(global_config.experimental, "passive_replyer", enabled)
    service = FocusChatLoopService(is_group_chat=True)
    service.passive_replyer_override = enabled
    assert service._get_chat_prompt_name() == "planner_focus"
    prompt = service._build_chat_system_prompt()
    assert "reply" in prompt and "session_id" in prompt
    assert "set_reply_options" not in prompt


@pytest.mark.parametrize("enabled", [False, True])
def test_running_turn_keeps_prompt_and_behavior_when_switch_changes(engine, monkeypatch, enabled):
    monkeypatch.setattr(global_config.experimental, "focus_mode", False)
    engine._turn_passive_replyer = enabled
    service = MaisakaChatLoopService(is_group_chat=True)
    service.passive_replyer_override = enabled
    monkeypatch.setattr(global_config.experimental, "passive_replyer", not enabled)
    assert engine.passive_replyer_enabled is enabled
    assert service._get_chat_prompt_name() == ("planner_passive_group" if enabled else "planner_default_group")
    engine._turn_passive_replyer = None
    service.passive_replyer_override = None
    assert engine.passive_replyer_enabled is (not enabled)
    assert service._get_chat_prompt_name() == ("planner_default_group" if enabled else "planner_passive_group")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["", "empty_receipt", "exception"])
@pytest.mark.parametrize("supplemented", [False, True])
async def test_shared_reply_service_preserves_extensions_attachments_and_send_count(
    engine, monkeypatch, failure, supplemented,
):
    monkeypatch.setattr(global_config.chat, "enable_reply_at", True)
    target = engine._runtime._chat_history[0].original_message
    generation = ReplyGenerationResult(success=True, completion=LLMCompletionResult(response_text="实际回复"))
    generator = SimpleNamespace(generate_reply_with_context=AsyncMock(return_value=(True, generation)))
    monkeypatch.setattr(reply_module.replyer_manager, "get_replyer", lambda **kwargs: generator)
    extension = SimpleNamespace(
        context=SimpleNamespace(),
        targets=["test.ext"],
        parameters={"test.ext": {"mode": "image"}},
        reply_id="reply-id",
        call_id="execution",
        extra_prompt="" if supplemented else "插件提示",
        prepare=AsyncMock(),
        transform=AsyncMock(side_effect=lambda text, items: items),
        ensure_active=Mock(),
    )
    monkeypatch.setattr(reply_module, "ReplyExtensionExecution", lambda **kwargs: extension)
    monkeypatch.setattr(reply_module, "_resolve_reply_quote", AsyncMock(return_value=(supplemented, None)))
    monkeypatch.setattr(reply_module, "is_bot_self", lambda *args: False)
    context = BuiltinToolRuntimeContext(engine, engine._runtime)
    invoke_hook = AsyncMock(side_effect=lambda name, **kwargs: HookDispatchResult(hook_name=name, kwargs=kwargs))
    attachments = AsyncMock(return_value=[])
    monkeypatch.setattr(context, "resolve_reply_attachments", attachments)
    monkeypatch.setattr(context, "get_runtime_manager", lambda: SimpleNamespace(invoke_hook=invoke_hook))
    process = AsyncMock(
        return_value=[
            PostProcessedReplyMessage(MessageSequence([TextComponent("第一段")])),
            PostProcessedReplyMessage(MessageSequence([TextComponent("第二段")])),
        ]
    )
    monkeypatch.setattr(context, "post_process_reply_message_items_async", process)
    second_result = {"": _message("sent-2"), "empty_receipt": None, "exception": RuntimeError("发送失败")}[failure]
    outcomes = [_message("sent-1"), second_result]
    if supplemented:
        outcomes.insert(0, _message("sent-picture"))
    send = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr(reply_module.send_service, "_send_to_target_with_message", send)
    guidance_key = "reply_intent" if supplemented else "chat_anlyze"
    arguments = {
        "msg_id": target.message_id,
        guidance_key: "指导正文",
        "attach_at": [target.message_id],
        "attach_pic": [{"msg_id": target.message_id, "index": 0}],
        "attach_emoji": 1,
        "plugin_options": {"test.ext": {"mode": "image"}},
    }

    supplement_runner = None
    if supplemented:
        supplement_runner = AsyncMock(return_value=ReplySupplement(
            plan=ReplySupplementPlan.model_validate({
                "plugin_options": arguments["plugin_options"],
                "msg_id": "original", "parts": [{"type": "pic", "source": "original", "index": 0},
                                                  {"type": "reply"}],
            }),
            target_message=target,
            attachments=asyncio.create_task(asyncio.sleep(0, result=[
                ImageComponent(binary_hash="synthetic", content="image", binary_data=b"synthetic"), None,
            ])),
            metadata={"synthetic": True},
            attachment_failures=[],
        ))
    result = await reply_module.execute_reply(
        context, arguments, call_id="execution", target_message=target, supplement_runner=supplement_runner,
    )

    # 首段正文已确认，后续空回执保留部分成功；发送异常仍走失败路径。
    assert result.success is (failure != "exception")
    generator.generate_reply_with_context.assert_awaited_once()
    request = generator.generate_reply_with_context.call_args.kwargs
    assert request["reply_message"] is (None if supplemented else target)
    for key in (guidance_key, "attach_at", "attach_pic", "attach_emoji", "plugin_options"):
        assert request["reply_tool_args"][key] == arguments[key]
    extension.prepare.assert_awaited_once_with(arguments["plugin_options"])
    extension.transform.assert_awaited_once()
    if supplemented:
        assert process.call_args.kwargs["resolved_attachments"] is None
        attachments.assert_not_called()
        supplement_runner.assert_awaited_once()
        assert send.await_args_list[0].kwargs["set_reply"] is False
        assert send.await_args_list[1].kwargs["set_reply"] is True
        assert send.await_args_list[1].kwargs["reply_message"] is target
    else:
        assert process.call_args.kwargs["resolved_attachments"].done()
        attachments.assert_awaited_once_with(arguments)
    assert send.await_count == 2 + int(supplemented)
    expected_ids = (["sent-picture"] if supplemented else []) + (["sent-1"] if failure else ["sent-1", "sent-2"])
    assert result.metadata["sent_message_ids"] == expected_ids
    assert result.metadata["send_results"][0]["success"]
    assert [call.args for call in invoke_hook.await_args_list] == [
        ("maisaka.reply.before_post_process",),
        ("maisaka.reply.after_send",),
    ]
    receipt = invoke_hook.await_args.kwargs
    assert receipt["session_id"] == "chat" and receipt["reply_id"] == "reply-id" and receipt["call_id"] == "execution"
    confirmed = [item for item in receipt["send_results"] if item["success"]]
    assert [item["message_id"] for item in confirmed] == expected_ids
    assert [item["text"] for item in confirmed] == expected_ids
    assert all(call.kwargs["sync_to_maisaka_history"] for call in send.await_args_list)
    assert [item["success"] for item in receipt["send_results"]] == (
        [True] * len(expected_ids) + ([False] if failure == "empty_receipt" else [])
    )
    if result.success:
        segments = result.structured_content["reply_segments"]
        assert segments == [item["segment"] for item in result.metadata["send_results"] if item["success"]]
        assert segments[int(supplemented):] == (["第一段"] if failure else ["第一段", "第二段"])
        assert result.structured_content["reply_text"] == "".join(segments)


@pytest.mark.asyncio
async def test_focus_reply_adapter_preserves_arguments_and_execution_id(engine, monkeypatch):
    execute = AsyncMock(return_value=ToolExecutionResult(tool_name="reply", success=True))
    monkeypatch.setattr(reply_module, "execute_reply", execute)
    arguments = {"msg_id": "original", "chat_anlyze": "Focus 指导", "attach_pic": []}
    await reply_module.handle_tool(
        BuiltinToolRuntimeContext(engine, engine._runtime),
        ToolInvocation(tool_name="reply", arguments=arguments, call_id="focus-call"),
    )
    assert execute.call_args.args[1] == arguments
    assert execute.call_args.kwargs == {"call_id": "focus-call"}
