"""零 Provider 的筛选契约与真实 Application/SDK 首调用截停测试。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.usage import Usage
from openai.types.responses.response_usage import InputTokensDetails

from tests.test_evaluation import _case
from trivae.bootstrap.application import create_application
from trivae.evaluation.contracts import EvaluationContractError
from trivae.evaluation.prompt_screening import (
    ProviderCallBudget,
    ScreeningRuntime,
    candidate_repeat_count,
    read_artifact,
    screening_conditions,
    select_policy_cases,
    verify_frozen_baseline,
    write_artifact,
)
from trivae.query.contracts import ExecutionOverride, QueryRequest
from trivae.query.runtime.prompt import SYSTEM_PROMPT


def conditions():
    """用现有 versioned case contract 构造稳定实验条件。"""
    return screening_conditions(_case(), provider="injected", model="test", settings={},
                                tool_budget=3, tools=("lexical_search",))


def test_frozen_baseline_reuses_exact_conditions_and_rejects_drift_before_query(tmp_path):
    """完整原文相等，无需新摘要算法；错误 baseline 在执行前拒绝。"""
    base_conditions = {
        **conditions(),
        "tool_contract": [{"name": "execute_sql", "schema": {"minimum": 1}}],
        "provider_request": {"reasoning": {"effort": "high", "summary": "auto"}},
        "semantic_index": {"status": "completed", "chunker_version": "v1"},
    }
    frozen = {"kind": "frozen_baseline", "prompt": SYSTEM_PROMPT, "commit": "baseline",
              "conditions": base_conditions, "run": {"run_id": "frozen"}, "trace": {"trace_id": "trace"}}
    path = tmp_path / "baseline.json"
    write_artifact(path, frozen)
    verify_frozen_baseline(read_artifact(path), base_conditions, SYSTEM_PROMPT)
    for key, value in (
        ("query", "different"),
        ("scope", {}),
        ("model", "other"),
        ("snapshot", {}),
        ("tool_budget", 4),
        ("route", "planned"),
        ("provider_request", {"reasoning": {"effort": "medium"}}),
        ("semantic_index", {"status": "stale", "chunker_version": "v2"}),
    ):
        with pytest.raises(EvaluationContractError, match="drifted"):
            verify_frozen_baseline(frozen, {**base_conditions, key: value}, SYSTEM_PROMPT)
    # 差异诊断须列出变更键但不泄漏具体值。
    changed = {**base_conditions, "tool_contract": [{"name": "execute_sql", "schema": {"minimum": 0}}], "tool_budget": 4}
    with pytest.raises(EvaluationContractError) as error:
        verify_frozen_baseline(frozen, changed, SYSTEM_PROMPT)
    assert str(error.value) == "frozen execution conditions drifted (tool_budget, tool_contract); refusing provider call"
    assert "minimum" not in str(error.value)
    for override in (
        {"prompt": "old failed candidate"},
        {"kind": "candidate_screen"},
        {"trace": None},
        {"run": {"run_id": "failed", "query_result": {"is_successful": False}}},
    ):
        with pytest.raises(EvaluationContractError):
            verify_frozen_baseline({**frozen, **override}, base_conditions, SYSTEM_PROMPT)
    with pytest.raises(FileExistsError):
        write_artifact(path, frozen)


def test_policy_selection_has_no_implicit_full_suite():
    """复用 suite_tags，只选被修改的 policy，空选择显式失败。"""
    case = replace(_case(), suite_tags=("discussion", "negative"))
    unrelated = replace(_case(case_id="other"), suite_tags=("inventory",))
    assert select_policy_cases((case, unrelated), "discussion") == (case,)
    with pytest.raises(EvaluationContractError, match="no cases"):
        select_policy_cases((case,), "temporal")
    with pytest.raises(EvaluationContractError, match="duplicate"):
        select_policy_cases((case, case), "discussion")


def test_repeats_are_single_case_explicit_and_regression_stops():
    """明确质量退步不追加；borderline 才允许针对该 case 再跑两次。"""
    assert candidate_repeat_count("regression", 2, "provider_randomness") == 0
    assert candidate_repeat_count("borderline", 2, "provider_randomness") == 2
    assert candidate_repeat_count("pending", 0, None) == 0
    with pytest.raises(EvaluationContractError):
        candidate_repeat_count("pending", 2, None)


def test_provider_budget_blocks_before_send_and_keeps_only_request_body():
    """HTTP hook 覆盖每次真实 attempt；0 预算不允许发送任何请求，且脱敏隐藏推理重放。"""
    request = SimpleNamespace(content=b'{"model":"test","messages":[]}', headers={"Authorization": "secret"})

    async def check():
        budget = ProviderCallBudget(1)
        await budget.before_request(request)
        assert budget.requests == [{"model": "test", "messages": []}]
        with pytest.raises(EvaluationContractError, match="exhausted"):
            await budget.before_request(request)
        with pytest.raises(EvaluationContractError):
            await ProviderCallBudget(0).before_request(request)
        assert len(budget.requests) == 1
        # 隐藏推理 encrypted_content 不得进入实验请求记录。
        capture = ProviderCallBudget(1)
        replay_req = SimpleNamespace(
            content=json.dumps(
                {
                    "reasoning": {"effort": "high", "summary": "auto"},
                    "input": [
                        {"type": "reasoning", "encrypted_content": "private-replay", "summary": []},
                        {"type": "function_call_output", "output": "visible evidence", "call_id": "c"},
                    ],
                }
            ).encode()
        )
        await capture.before_request(replay_req)
        assert "private-replay" not in json.dumps(capture.requests)
        assert capture.requests[0]["input"] == [
            {"type": "function_call_output", "output": "visible evidence", "call_id": "c"}
        ]
    asyncio.run(check())


def test_first_tool_probe_uses_application_and_executes_no_tool_or_second_model_turn(tmp_path):
    """同一生产 query/SDK loop；多个首轮 tool call 均拦截，不跑后续模型或 Host。"""
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "Agent", "limit": 5}, call_id="one"),
                          function_call("get_message_context", {"source_id": "m1-1", "context_after": 20}, call_id="two")],
                  usage=Usage(requests=1, input_tokens=100, output_tokens=20, total_tokens=120,
                              input_tokens_details=InputTokensDetails(cached_tokens=17, cache_write_tokens=0))),
        ModelStep(output=[assistant_message("should never run")]),
    ])
    runtime = ScreeningRuntime(model=model, first_tool=True)
    application = create_application(tmp_path / "probe.sqlite3", agent_runtime=runtime)
    runtime.capability_registry = application.capability_registry

    async def check():
        try:
            result = await application.query(QueryRequest("请核对后续推荐", _case().data_access_scope,
                trace_profile="debug", available_capabilities=("lexical_search", "get_message_context"),
                execution_override=ExecutionOverride(forced_route="standard_execution")))
            assert result.runtime_result.termination == "failed"
            assert result.runtime_result.error.exception_type == "FirstToolProbeStop"
            assert result.runtime_result.tool_calls == ()
            assert result.runtime_result.tool_results == ()
            assert [call["name"] for call in runtime.probe_calls] == ["lexical_search", "get_message_context"]
            assert runtime.probe_calls[1]["arguments"]["context_after"] == 20
            # 工具前终止不能丢掉SDK已经记录的真实usage；两个并行call不得重复累加。
            assert runtime.probe_usage == {"requests": 1, "input_tokens": 100, "output_tokens": 20,
                                           "total_tokens": 120, "cached_input_tokens": 17}
            trace = application.read_trace(result.trace_id)
            assert sum(item.operation == "model.turn" and item.phase == "started" for item in trace.timeline) == 1
            assert not any(item.operation == "tool.call.started" for item in trace.timeline)
        finally:
            await application.aclose()
    asyncio.run(check())


def test_candidate_injection_preserves_dynamic_suffix_and_production_prompt(tmp_path):
    """候选只替换 Base，原始 production 常量和动态预算保持不变。"""
    model = ScriptedModel([ModelStep(output=[assistant_message(json.dumps({"claims": []}))])])
    # 固定本例原有三轮，检查候选注入不覆盖显式预算；不把Prompt替换测试耦合到默认策略。
    runtime = ScreeningRuntime(model=model, prompt="test candidate", max_tool_rounds=3)
    application = create_application(tmp_path / "injection.sqlite3", agent_runtime=runtime)
    runtime.capability_registry = application.capability_registry
    from trivae.query.runtime.openai_adapter import _RunState
    request = QueryRequest("test", _case().data_access_scope).to_runtime_request()
    try:
        agent = runtime._build_agent(request, runtime._build_context(request), _RunState("injected", "test"))
        assert agent.instructions(None, agent).startswith("test candidate\nTool-round budget: 0 consumed, 3 remaining")
        assert SYSTEM_PROMPT.startswith("You answer the user's question")
    finally:
        application.close()


def test_first_tool_observations_belong_to_current_application_run(tmp_path):
    """复用实验Runtime执行两次正式query时，choice/usage不能混入上一run。"""
    model = ScriptedModel([
        ModelStep(output=[function_call("get_schema", {}, call_id="first")],
                  usage=Usage(requests=1, input_tokens=100, output_tokens=10, total_tokens=110)),
        ModelStep(output=[function_call("find_members", {"query": "Alice"}, call_id="second")],
                  usage=Usage(requests=1, input_tokens=200, output_tokens=20, total_tokens=220)),
    ])
    runtime = ScreeningRuntime(model=model, first_tool=True)
    application = create_application(tmp_path / "runs.sqlite3", agent_runtime=runtime)
    runtime.capability_registry = application.capability_registry

    async def check():
        try:
            request = QueryRequest("test", _case().data_access_scope, trace_profile="debug",
                available_capabilities=("get_schema", "find_members"),
                execution_override=ExecutionOverride(forced_route="standard_execution"))
            first = await application.query(request)
            assert first.runtime_result.error.exception_type == "FirstToolProbeStop"
            previous = list(runtime.probe_calls)
            assert [call["name"] for call in previous] == ["get_schema"]
            assert runtime.probe_usage["total_tokens"] == 110
            second = await application.query(request)
            assert first.runtime_result.run_id != second.runtime_result.run_id
            assert second.runtime_result.error.exception_type == "FirstToolProbeStop"
            assert [call["name"] for call in runtime.probe_calls] == ["find_members"]
            assert [call["name"] for call in previous] == ["get_schema"]
            assert runtime.probe_usage["total_tokens"] == 220
            assert first.runtime_result.tool_calls == second.runtime_result.tool_calls == ()
            assert len(model.calls) == 2
        finally:
            await application.aclose()
    asyncio.run(check())


def test_shared_provider_budget_survives_rounds_and_blocks_before_send(tmp_path):
    """连续优化多次脚本共用硬预算，重建对象不能重置已经发生的请求。"""
    ledger = tmp_path / "total.json"
    request = SimpleNamespace(content=b'{"model":"test"}')

    async def check():
        first = ProviderCallBudget(2, total_ledger=ledger, total_maximum=3)
        await first.before_request(request)
        await first.before_request(request)
        second = ProviderCallBudget(2, total_ledger=ledger, total_maximum=3)
        await second.before_request(request)
        with pytest.raises(EvaluationContractError, match="total provider calls exhausted"):
            await second.before_request(request)
        assert read_artifact(ledger) == {"maximum": 3, "provider_calls": 3}
        assert len(first.requests) == 2 and len(second.requests) == 1
        with pytest.raises(EvaluationContractError, match="maximum changed"):
            ProviderCallBudget(2, total_ledger=ledger, total_maximum=4)
    asyncio.run(check())


def test_screening_runtime_install_provider_budget_blocks_second_turn_before_http_send(tmp_path):
    """ScreeningRuntime.install_provider_budget 必须挂载到真实 HTTP 客户端并在第二轮发送前拦截。"""
    import httpx
    from agents import Agent, RunConfig, Runner, function_tool, tool_namespace

    from tests.test_chatgpt_responses import FakeAuth, completed, function, message, settings, sse
    from trivae.query.runtime.chatgpt_responses import ChatGPTResponsesError, ChatGPTResponsesModel

    sent: list[dict[str, object]] = []

    @function_tool
    def read_evidence(query: str) -> str:
        """读取测试证据。"""
        return f"evidence:{query}"

    def handler(request):
        sent.append(json.loads(request.content))
        output = [function("read_evidence", {"query": "alpha"})] if len(sent) == 1 else [message('{"answer":"ok"}')]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse(completed(output)))

    async def check():
        runtime = ScreeningRuntime(
            settings=replace(settings(), model_name="gpt-6.1-sol", chatgpt_reasoning_effort="high"),
            chatgpt_auth=FakeAuth(models=[{"slug": "gpt-6.1-sol"}]),
        )
        await runtime._model._client.aclose()
        runtime._model._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        budget = ProviderCallBudget(2, total_ledger=tmp_path / "total.json", total_maximum=1)
        runtime.install_provider_budget(budget)
        assert isinstance(runtime._model, ChatGPTResponsesModel)
        agent = Agent(
            name="test",
            model=runtime._model,
            instructions="Return JSON.",
            tools=tool_namespace(name="trivae", description="test", tools=[read_evidence]),
        )
        try:
            with pytest.raises(ChatGPTResponsesError, match="EvaluationContractError: total provider calls exhausted"):
                await Runner.run(agent, "test", run_config=RunConfig(tracing_disabled=True))
            assert len(sent) == len(budget.requests) == 1
        finally:
            await runtime.aclose()

    asyncio.run(check())
