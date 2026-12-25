"""验证真实 SDK 工具参数边界、Typed Input 契约与 Host 上界拒绝（零 Provider 成本）。"""

from __future__ import annotations

import asyncio
import json

import pytest
from agents.exceptions import ModelBehaviorError
from agents.tool_context import ToolContext

from trivae.capabilities import CapabilityRegistry, ExecutionScope
from trivae.capabilities.contracts import (
    CapabilityContractError,
    ExecuteSQLInput,
    FindMembersInput,
    GetRecentMessagesInput,
    SemanticSearchInput,
    ToolEnvelope,
)
from trivae.query.runtime.contracts import RuntimeContext
from trivae.query.runtime.openai_tools import (
    ExecuteSQLSDKToolAdapter,
    FindMembersSDKToolAdapter,
    GetMessageContextSDKToolAdapter,
    GetRecentMessagesSDKToolAdapter,
    GetSchemaSDKToolAdapter,
    LexicalSearchSDKToolAdapter,
    SearchMessagesSDKToolAdapter,
    SemanticSearchSDKToolAdapter,
)
from trivae.retrieval.context import MAX_CONTEXT_EXPANSION_MESSAGES

LEXICAL_ADAPTERS = [(LexicalSearchSDKToolAdapter, "lexical_search"), (SearchMessagesSDKToolAdapter, "search_messages")]
INVALID_POSITIVE_INTS = (True, "2", 2.0, 0, -1)
INVALID_NON_NEGATIVE_INTS = (True, "2", 2.0, -1)


class RecordingHandler:
    """仅记录到达 registry 的 typed request，不创建网络或检索。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[object] = []

    def invoke(self, request: object, scope: ExecutionScope) -> ToolEnvelope:
        self.calls.append(request)
        return ToolEnvelope(status="ok", data=None, meta={"truncated": False}, error=None)


def sdk_boundary(adapter, name: str, arguments: dict[str, object], *, max_results: int = 10):
    registry = CapabilityRegistry()
    handler = RecordingHandler(name)
    registry.register(handler)
    context = RuntimeContext(
        scope=ExecutionScope(max_results=max_results),
        capability_registry=registry,
        available_capabilities=(name,),
        run_id="parameter-contract",
    )
    context.allocate_tool_call_id("parameter")
    wrapper = ToolContext(
        context=context, tool_name=name, tool_call_id="parameter", tool_arguments=json.dumps(arguments)
    )
    tool = (
        adapter(registry).as_sdk_tool()
        if name in {"get_schema", "get_message_context"}
        else adapter(registry).as_sdk_tool(trusted_max_results=max_results)
    )
    return tool, wrapper, handler


_INVALID_SDK_ARG_CASES = [
    *[
        (adapter, name, {"keyword": "anchor", "limit": value})
        for adapter, name in LEXICAL_ADAPTERS
        for value in (*INVALID_POSITIVE_INTS, 1.5)
    ],
    *[
        (adapter, name, {"keyword": "anchor", "limit": 5, field: value})
        for adapter, name in LEXICAL_ADAPTERS
        for field in ("context_before", "context_after")
        for value in INVALID_NON_NEGATIVE_INTS
    ],
    *[
        (adapter, name, {"keyword": value, "limit": 5})
        for adapter, name in LEXICAL_ADAPTERS
        for value in (True, 2, ["anchor"], {"keyword": "anchor"})
    ],
    *[
        (adapter, name, {"keyword": "anchor", "limit": 5, field: []})
        for adapter, name in LEXICAL_ADAPTERS
        for field in ("session_ids", "sender_user_ids", "message_types")
    ],
    *[
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "Agent后训练", "dense_top_k": value})
        for value in INVALID_POSITIVE_INTS
    ],
    *[
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": value})
        for value in ("", True, 2, ["Agent后训练"])
    ],
    *[
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning", "limit": value})
        for value in INVALID_POSITIVE_INTS
    ],
    *[
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning", field: value})
        for field in ("context_before", "context_after")
        for value in INVALID_NON_NEGATIVE_INTS
    ],
    *[
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning", field: []})
        for field in ("session_ids", "sender_user_ids", "message_types")
    ],
    *[(FindMembersSDKToolAdapter, "find_members", {"query": value}) for value in ("", True, 2, ["用户A"])],
    (FindMembersSDKToolAdapter, "find_members", {"query": "用户A", "session_ids": []}),
    *[
        (FindMembersSDKToolAdapter, "find_members", {"query": "Alice", "limit": value})
        for value in INVALID_POSITIVE_INTS
    ],
    *[(GetRecentMessagesSDKToolAdapter, "get_recent_messages", {"limit": value}) for value in INVALID_POSITIVE_INTS],
    *[
        (GetRecentMessagesSDKToolAdapter, "get_recent_messages", {field: []})
        for field in ("session_ids", "sender_user_ids")
    ],
    *[
        (GetMessageContextSDKToolAdapter, "get_message_context", {"message_id": "qq:100:a2", field: value})
        for field in ("context_before", "context_after")
        for value in INVALID_NON_NEGATIVE_INTS
    ],
    *[
        (ExecuteSQLSDKToolAdapter, "execute_sql", {"sql": "SELECT COUNT(*) FROM messages", "max_rows": value})
        for value in INVALID_POSITIVE_INTS
    ],
    *[
        (ExecuteSQLSDKToolAdapter, "execute_sql", {"sql": sql})
        for sql in (True, 2, ["SELECT COUNT(*) FROM messages"])
    ],
]


@pytest.mark.parametrize("adapter,name,arguments", _INVALID_SDK_ARG_CASES)
def test_sdk_rejects_invalid_raw_arguments_before_registry(adapter, name, arguments):
    """SDK 必须先拒绝原始非法类型与空数组，避免转换后绕过 typed input 契约。"""
    tool, wrapper, handler = sdk_boundary(adapter, name, arguments)
    with pytest.raises(ModelBehaviorError):
        asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert handler.calls == []


def test_typed_inputs_reject_invalid_values():
    """直接业务输入类也执行相同正整数与非空数组契约，不只依赖 Schema。"""
    for value in INVALID_POSITIVE_INTS:
        with pytest.raises(CapabilityContractError):
            SemanticSearchInput(query="Agent后训练", dense_top_k=value)
        with pytest.raises(CapabilityContractError):
            GetRecentMessagesInput(limit=value)
        with pytest.raises(CapabilityContractError):
            ExecuteSQLInput(sql="SELECT COUNT(*) FROM messages", max_rows=value)
    with pytest.raises(CapabilityContractError):
        FindMembersInput(query="用户A", session_ids=())
    for field in ("session_ids", "sender_user_ids", "message_types"):
        with pytest.raises(CapabilityContractError):
            SemanticSearchInput(query="learning", **{field: ()})
    for field in ("session_ids", "sender_user_ids"):
        with pytest.raises(CapabilityContractError):
            GetRecentMessagesInput(**{field: ()})


@pytest.mark.parametrize(
    "adapter,name", [(FindMembersSDKToolAdapter, "find_members"), (SemanticSearchSDKToolAdapter, "semantic_search")]
)
def test_whitespace_only_query_remains_host_invalid_argument(adapter, name):
    """minLength 不证明非空白；Host typed input 继续拒绝纯空白 query。"""
    tool, wrapper, handler = sdk_boundary(adapter, name, {"query": "  "})
    response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert response["status"] == "error" and response["error"]["code"] == "INVALID_ARGUMENT"
    assert handler.calls == []


def test_get_schema_rejects_extra_arguments():
    tool, wrapper, handler = sdk_boundary(GetSchemaSDKToolAdapter, "get_schema", {"table": "messages"})
    with pytest.raises(ModelBehaviorError, match="get_schema accepts no arguments"):
        asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert handler.calls == []


@pytest.mark.parametrize("raw_arguments", ["{}", ""])
def test_get_schema_accepts_empty_wire_forms(raw_arguments):
    tool, wrapper, handler = sdk_boundary(GetSchemaSDKToolAdapter, "get_schema", {})
    schema = tool.params_json_schema
    assert schema["properties"] == {} and schema["additionalProperties"] is False
    response = asyncio.run(tool.on_invoke_tool(wrapper, raw_arguments))
    assert response["status"] == "ok" and len(handler.calls) == 1


def test_get_schema_invalid_json_preserves_decode_cause():
    tool, wrapper, handler = sdk_boundary(GetSchemaSDKToolAdapter, "get_schema", {})
    with pytest.raises(ModelBehaviorError, match="invalid JSON") as caught:
        asyncio.run(tool.on_invoke_tool(wrapper, "{"))
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)
    assert handler.calls == []


def test_scalar_schemas_and_legal_arguments_preserve_defaults():
    """各工具标量参数 Schema 默认值/上下界与合法值透传保持一致。"""
    for adapter, name in LEXICAL_ADAPTERS:
        tool, wrapper, handler = sdk_boundary(
            adapter, name, {"keyword": "anchor", "limit": 5, "context_before": 0, "context_after": 20}
        )
        assert tool.params_json_schema["properties"]["keyword"]["type"] == "string"
        for field in ("context_before", "context_after"):
            schema = tool.params_json_schema["properties"][field]
            assert schema["default"] is None
            int_branch = next(item for item in schema["anyOf"] if item.get("type") == "integer")
            assert int_branch["minimum"] == 0 and "maximum" not in int_branch
        response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
        assert response["status"] == "ok"
        assert (handler.calls[0].keyword, handler.calls[0].context_before, handler.calls[0].context_after) == (
            "anchor", 0, 20
        )

    for dense_args, expected_dense in (({}, 40), ({"dense_top_k": 1}, 1)):
        tool, wrapper, handler = sdk_boundary(
            SemanticSearchSDKToolAdapter, "semantic_search", {"query": " Agent后训练 ", **dense_args}
        )
        props = tool.params_json_schema["properties"]
        assert props["query"]["type"] == "string" and props["query"]["minLength"] == 1
        assert props["dense_top_k"]["minimum"] == 1 and props["dense_top_k"]["default"] == 40
        assert "maximum" not in props["dense_top_k"]
        assert props["limit"]["minimum"] == 1
        for field in ("context_before", "context_after"):
            assert props[field]["minimum"] == 0 and props[field]["default"] == 0
        response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
        request = handler.calls[0]
        assert response["status"] == "ok"
        assert (request.query, request.dense_top_k, request.limit, request.context_before, request.context_after) == (
            "Agent后训练", expected_dense, 10, 0, 0
        )

    for ctx_args, expected_ctx in (({}, (0, 0)), ({"context_before": 0, "context_after": 40}, (0, 40))):
        tool, wrapper, handler = sdk_boundary(
            SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning", **ctx_args}
        )
        assert asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))["status"] == "ok"
        assert (handler.calls[0].context_before, handler.calls[0].context_after) == expected_ctx

    for lim_args, expected_lim in (({}, 10), ({"limit": 1}, 1), ({"limit": 10}, 10)):
        tool, wrapper, handler = sdk_boundary(
            FindMembersSDKToolAdapter, "find_members", {"query": " 用户A ", **lim_args}
        )
        props = tool.params_json_schema["properties"]
        assert props["query"]["type"] == "string" and props["query"]["minLength"] == 1
        assert props["limit"]["minimum"] == 1 and props["limit"]["maximum"] == 10
        assert asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))["status"] == "ok"
        assert (handler.calls[0].query, handler.calls[0].limit) == ("用户A", expected_lim)

        tool, wrapper, handler = sdk_boundary(GetRecentMessagesSDKToolAdapter, "get_recent_messages", lim_args)
        lim_schema = tool.params_json_schema["properties"]["limit"]
        assert lim_schema["minimum"] == 1 and lim_schema["maximum"] == 10 and lim_schema["default"] == 10
        assert asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))["status"] == "ok"
        assert handler.calls[0].limit == expected_lim
        assert (handler.calls[0].time_range.amount, handler.calls[0].time_range.anchor) == (2, "archive_latest")

    for windows, expected_win in (({}, (8, 8)), ({"context_before": 0, "context_after": 40}, (0, 40))):
        tool, wrapper, handler = sdk_boundary(
            GetMessageContextSDKToolAdapter, "get_message_context", {"message_id": "qq:100:a2", **windows}
        )
        for field in ("context_before", "context_after"):
            schema = tool.params_json_schema["properties"][field]
            assert schema["minimum"] == 0 and schema["default"] == 8 and "maximum" not in schema
        assert asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))["status"] == "ok"
        assert (handler.calls[0].context_before, handler.calls[0].context_after) == expected_win

    for sql_args, expected_rows in (({}, None), ({"max_rows": None}, None), ({"max_rows": 1}, 1), ({"max_rows": 10}, 10)):
        tool, wrapper, handler = sdk_boundary(
            ExecuteSQLSDKToolAdapter, "execute_sql", {"sql": "SELECT COUNT(*) FROM messages", **sql_args}
        )
        schema = tool.params_json_schema["properties"]["max_rows"]
        integer = next(branch for branch in schema["anyOf"] if branch["type"] == "integer")
        assert integer["minimum"] == 1 and schema["maximum"] == 10
        assert {"type": "null"} in schema["anyOf"] and schema["default"] is None
        assert asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))["status"] == "ok"
        assert handler.calls[0].max_rows == expected_rows


@pytest.mark.parametrize(
    "adapter,name,base_args,filter_values",
    [
        (
            LexicalSearchSDKToolAdapter,
            "lexical_search",
            {"keyword": "anchor", "limit": 5},
            {"session_ids": ["session:1"], "sender_user_ids": ["qq:user:A"], "message_types": ["text"]},
        ),
        (
            SearchMessagesSDKToolAdapter,
            "search_messages",
            {"keyword": "anchor", "limit": 5},
            {"session_ids": ["session:1"], "sender_user_ids": ["qq:user:A"], "message_types": ["text"]},
        ),
        (
            SemanticSearchSDKToolAdapter,
            "semantic_search",
            {"query": "learning"},
            {"session_ids": ["qq:100"], "sender_user_ids": ["user:alice"], "message_types": ["text"]},
        ),
        (FindMembersSDKToolAdapter, "find_members", {"query": "用户A"}, {"session_ids": ["session:1"]}),
        (
            GetRecentMessagesSDKToolAdapter,
            "get_recent_messages",
            {},
            {"session_ids": ["qq:100"], "sender_user_ids": ["user:alice"]},
        ),
    ],
)
@pytest.mark.parametrize("form", ["omitted", "null", "non_empty"])
def test_optional_non_empty_filter_schemas_and_legal_forms(adapter, name, base_args, filter_values, form):
    """可选过滤数组 Schema 公开 minItems=1 且支持省略/null/非空数组。"""
    extra = {} if form == "omitted" else {k: (None if form == "null" else v) for k, v in filter_values.items()}
    tool, wrapper, handler = sdk_boundary(adapter, name, {**base_args, **extra})
    response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert response["status"] == "ok"
    for field, value in filter_values.items():
        assert getattr(handler.calls[0], field) == (tuple(value) if form == "non_empty" else None)
        schema = tool.params_json_schema["properties"][field]
        array = next(branch for branch in schema["anyOf"] if branch["type"] == "array")
        assert array["minItems"] == 1
        assert {"type": "null"} in schema["anyOf"] and schema["default"] is None


@pytest.mark.parametrize(
    "adapter,name,arguments,target_attr,method_name,limit_field",
    [
        (LexicalSearchSDKToolAdapter, "lexical_search", {"keyword": "anchor", "limit": 6}, "lexical_retrieval", "search", "limit"),
        (SearchMessagesSDKToolAdapter, "search_messages", {"keyword": "anchor", "limit": 6}, "lexical_retrieval", "search", "limit"),
        (GetRecentMessagesSDKToolAdapter, "get_recent_messages", {"limit": 6}, "structured_retrieval", "retrieve_recent_messages", "limit"),
        (ExecuteSQLSDKToolAdapter, "execute_sql", {"sql": "SELECT COUNT(*) FROM messages", "max_rows": 6}, "read_repository", "execute_readonly_sql", "max_rows"),
        (FindMembersSDKToolAdapter, "find_members", {"query": "Alice", "limit": 6}, "read_repository", "read_member_candidates", "limit"),
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning", "limit": 6}, "semantic_retrieval", "search", "limit"),
    ],
)
def test_host_rejects_limit_above_trusted_maximum_before_backend(
    monkeypatch, adapter, name, arguments, target_attr, method_name, limit_field
):
    """Schema maximum 不是执行保障；Host Capability 必须在进入存储/检索前拒绝越界。"""
    from tests import test_stage_b_tools as fixtures

    fixture = fixtures.StageBToolsTests()
    fixture.setUp()
    try:
        app = fixture.application
        app.rebuild_lexical_index()
        called: list[object] = []
        target = getattr(app, target_attr)
        original = getattr(target, method_name)

        def track(*args, **kwargs):
            called.append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(target, method_name, track)
        context = RuntimeContext(
            scope=ExecutionScope(max_results=5),
            capability_registry=app.capability_registry,
            available_capabilities=(name,),
            run_id=f"max-bound-{name}",
        )
        context.allocate_tool_call_id("above")
        wrapper = ToolContext(context=context, tool_name=name, tool_call_id="above", tool_arguments="{}")
        tool = adapter(app.capability_registry).as_sdk_tool(trusted_max_results=5)
        prop = tool.params_json_schema["properties"][limit_field]
        assert prop["maximum"] == 5
        response = asyncio.run(tool.on_invoke_tool(wrapper, json.dumps(arguments)))
        assert response["status"] == "error" and response["error"]["code"] == "INVALID_ARGUMENT"
        assert called == []
    finally:
        fixture.tearDown()


@pytest.mark.parametrize(
    "before,after",
    [
        (MAX_CONTEXT_EXPANSION_MESSAGES, 0),
        (MAX_CONTEXT_EXPANSION_MESSAGES // 2, MAX_CONTEXT_EXPANSION_MESSAGES - MAX_CONTEXT_EXPANSION_MESSAGES // 2),
    ],
)
def test_context_host_rejects_total_above_transport_bound(before, after):
    tool, wrapper, handler = sdk_boundary(
        GetMessageContextSDKToolAdapter,
        "get_message_context",
        {"message_id": "qq:100:a2", "context_before": before, "context_after": after},
    )
    response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert response["status"] == "error" and response["error"]["code"] == "INVALID_ARGUMENT"
    assert str(MAX_CONTEXT_EXPANSION_MESSAGES) in response["error"]["message"]
    assert handler.calls == []


def test_context_total_at_transport_bound_remains_legal():
    tool, wrapper, handler = sdk_boundary(
        GetMessageContextSDKToolAdapter,
        "get_message_context",
        {"message_id": "qq:100:a2", "context_before": MAX_CONTEXT_EXPANSION_MESSAGES - 1, "context_after": 0},
    )
    response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert response["status"] == "ok" and len(handler.calls) == 1


@pytest.mark.parametrize(
    "arguments", [{}, {"source_id": None, "message_id": None}, {"source_id": "m1-1", "message_id": "qq:100:a2"}]
)
def test_context_identity_cardinality_rejects_zero_or_both(arguments):
    tool, wrapper, handler = sdk_boundary(GetMessageContextSDKToolAdapter, "get_message_context", arguments)
    assert "exactly one" in tool.description
    for field in ("source_id", "message_id"):
        assert "never both" in tool.params_json_schema["properties"][field]["description"]
    response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert response["status"] == "error" and response["error"]["code"] == "INVALID_ARGUMENT"
    assert handler.calls == []


def test_context_real_projection_supports_single_identity_forms_and_null():
    from tests import test_stage_b_tools as fixtures

    fixture = fixtures.StageBToolsTests()
    fixture.setUp()
    try:
        app = fixture.application
        app.rebuild_lexical_index()
        context = RuntimeContext(
            scope=ExecutionScope(max_results=10),
            capability_registry=app.capability_registry,
            available_capabilities=("lexical_search", "get_message_context"),
            run_id="identity-count",
        )
        wrapper = ToolContext(context=context, tool_name="lexical_search", tool_call_id="anchor", tool_arguments="{}")
        search = LexicalSearchSDKToolAdapter(app.capability_registry).as_sdk_tool(trusted_max_results=10)
        tool = GetMessageContextSDKToolAdapter(app.capability_registry).as_sdk_tool()

        async def check():
            context.allocate_tool_call_id("anchor")
            projection = await search.on_invoke_tool(
                wrapper, json.dumps({"keyword": "anchor context", "limit": 10, "context_before": 0, "context_after": 0})
            )
            source_id = "m1-1"
            assert "[m1-1*]" in projection["data"]["transcript"]
            canonical = context.resolve_message_source_handle(source_id)
            assert canonical == "qq:100:a2"
            for index, identity in enumerate(
                (
                    {"source_id": source_id},
                    {"source_id": source_id, "message_id": None},
                    {"message_id": canonical},
                    {"message_id": canonical, "source_id": None},
                )
            ):
                call_id = f"identity-{index}"
                context.allocate_tool_call_id(call_id)
                wrapper.tool_name = "get_message_context"
                wrapper.tool_call_id = call_id
                wrapper.tool_arguments = json.dumps(identity)
                response = await tool.on_invoke_tool(wrapper, wrapper.tool_arguments)
                assert response["status"] == "ok"
                assert context.resolve_message_source_handle(source_id) == canonical

        asyncio.run(check())
    finally:
        fixture.tearDown()


@pytest.mark.parametrize(
    "adapter,name,base_args,cap_default,trusted",
    [
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning"}, 10, 1),
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning"}, 10, 5),
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning"}, 10, 10),
        (SemanticSearchSDKToolAdapter, "semantic_search", {"query": "learning"}, 10, 20),
        (LexicalSearchSDKToolAdapter, "lexical_search", {"keyword": "first"}, 1_000, 1),
        (LexicalSearchSDKToolAdapter, "lexical_search", {"keyword": "first"}, 1_000, 10),
        (LexicalSearchSDKToolAdapter, "lexical_search", {"keyword": "first"}, 1_000, 1_000),
        (SearchMessagesSDKToolAdapter, "search_messages", {"keyword": "first"}, 1_000, 1),
        (SearchMessagesSDKToolAdapter, "search_messages", {"keyword": "first"}, 1_000, 10),
    ],
)
def test_omitted_limit_matches_published_scope_default(adapter, name, base_args, cap_default, trusted):
    tool, wrapper, handler = sdk_boundary(adapter, name, base_args, max_results=trusted)
    expected = min(cap_default, trusted)
    assert tool.params_json_schema["properties"]["limit"]["default"] == expected
    response = asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
    assert response["status"] == "ok" and handler.calls[0].limit == expected


@pytest.mark.parametrize("adapter,name", LEXICAL_ADAPTERS)
def test_real_scoped_lexical_omission_executes_without_contract_error(adapter, name):
    from tests import test_stage_c_tools as fixtures

    fixture = fixtures.StageCToolsTests()
    fixture.setUp()
    try:
        app = fixture.application
        app.rebuild_lexical_index()
        context = RuntimeContext(
            scope=ExecutionScope(allowed_session_ids=("qq:100",), max_results=5),
            capability_registry=app.capability_registry,
            available_capabilities=(name,),
            run_id="scoped-default",
        )
        context.allocate_tool_call_id("default")
        wrapper = ToolContext(context=context, tool_name=name, tool_call_id="default", tool_arguments="{}")
        tool = adapter(app.capability_registry).as_sdk_tool(trusted_max_results=5)
        response = asyncio.run(tool.on_invoke_tool(wrapper, json.dumps({"keyword": "first"})))
        expected_shown = 5 if name == "lexical_search" else 1
        assert response["status"] == "ok" and response["data"]["shown_messages"] == expected_shown
    finally:
        fixture.tearDown()
