from __future__ import annotations

import unittest

from trivae.capabilities import (
    CapabilityContractError,
    CapabilityRegistry,
    ExecutionScope,
    FindMembersCapability,
    FindMembersInput,
    SearchMessagesCapability,
    SearchMessagesInput,
    SemanticSearchCapability,
    SemanticSearchInput,
)
from trivae.config.limits import (
    DEFAULT_LEXICAL_RESULT_LIMIT,
    DEFAULT_SEMANTIC_RESULT_LIMIT,
    DEFAULT_TOOL_RESULT_TOKEN_BUDGET,
    MAX_AUTOMATIC_CONTEXT_SOURCE_HITS,
    MAX_LEXICAL_RESULT_LIMIT,
    MAX_SEMANTIC_RESULT_LIMIT,
    MAX_STRUCTURED_RESULT_ITEMS,
    MAX_TRUSTED_RESULT_LIMIT,
)
from trivae.query.runtime.openai_tools import (
    ExecuteSQLSDKToolAdapter,
    FindMembersSDKToolAdapter,
    LexicalSearchSDKToolAdapter,
    SemanticSearchSDKToolAdapter,
)
from trivae.retrieval.context import ContextExpander
from trivae.retrieval.semantic.contracts import SemanticQuery, SemanticQueryError
from trivae.retrieval.structured import (
    InvalidRetrievalQuery,
    LexicalQuery,
    MessageHit,
    MessageProjection,
)


def _message(index: int, content: str | None = None) -> MessageProjection:
    """构造可复用的 canonical message projection，避免测试直接依赖 SQLite row。"""

    return MessageProjection(
        internal_message_id=f"qq:budget:m{index}",
        session_id="qq:budget",
        source_message_id=f"source-{index}",
        sender_user_id="user-1",
        sender_platform_id=None,
        sender_uin=None,
        sender_name="Alice",
        timestamp=1_700_000_000_000 + index,
        seq=index,
        message_type="text",
        normalized_content=content or f"resource {index}",
        reply_to_source_message_id=None,
        recalled=False,
        system=False,
        session_display="Budget Fixture",
    )


class _LexicalStub:
    """只用于验证 Capability 在检索调用前拒绝越界 limit。"""

    def search(self, query):
        raise AssertionError("越界 lexical request must be rejected before retrieval")


class _SemanticStub:
    """只用于验证 semantic hard cap，不触碰 embedding 或 index。"""

    def search(self, query):
        raise AssertionError("越界 semantic request must be rejected before retrieval")


class _MemberStub:
    """只用于验证 member hard cap，不触碰身份存储。"""

    def read_member_candidates(self, query):
        raise AssertionError("越界 member request must be rejected before retrieval")


class _ContextRepository:
    """记录自动 context 读取次数，验证 direct-hit 与 source-hit budget。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def read_message_context(self, session_id, internal_message_id, before, after):
        self.calls.append(internal_message_id)
        return (_message(int(internal_message_id.rsplit("m", 1)[1])),)


class RetrievalBudgetTests(unittest.TestCase):
    """覆盖候选、扩展、transport 和模型投影之间的独立预算 contract。"""

    def test_budget_defaults_are_independent(self) -> None:
        self.assertEqual(DEFAULT_LEXICAL_RESULT_LIMIT, 1000)
        self.assertEqual(MAX_LEXICAL_RESULT_LIMIT, 5000)
        self.assertEqual(DEFAULT_SEMANTIC_RESULT_LIMIT, 10)
        self.assertEqual(MAX_SEMANTIC_RESULT_LIMIT, 20)
        self.assertEqual(MAX_TRUSTED_RESULT_LIMIT, 5000)
        self.assertEqual(MAX_STRUCTURED_RESULT_ITEMS, 100)
        self.assertEqual(MAX_AUTOMATIC_CONTEXT_SOURCE_HITS, 20)
        self.assertEqual(DEFAULT_TOOL_RESULT_TOKEN_BUDGET, 16_000)
        self.assertEqual(ExecutionScope().max_results, MAX_TRUSTED_RESULT_LIMIT)
        with self.assertRaises(CapabilityContractError):
            ExecutionScope(max_results=MAX_TRUSTED_RESULT_LIMIT + 1)
        self.assertEqual(SearchMessagesInput(keyword="inventory").limit, DEFAULT_LEXICAL_RESULT_LIMIT)
        self.assertEqual(LexicalQuery(keyword="inventory").limit, DEFAULT_LEXICAL_RESULT_LIMIT)
        self.assertEqual(SemanticSearchInput(query="inventory").limit, DEFAULT_SEMANTIC_RESULT_LIMIT)
        self.assertEqual(SemanticSearchInput(query="inventory").dense_top_k, 40)
        with self.assertRaises(InvalidRetrievalQuery):
            LexicalQuery(keyword="inventory", limit=MAX_LEXICAL_RESULT_LIMIT + 1)
        with self.assertRaises(SemanticQueryError):
            SemanticQuery(query="inventory", limit=MAX_SEMANTIC_RESULT_LIMIT + 1)

    def test_capability_hard_caps_are_independent_of_trusted_umbrella(self) -> None:
        scope = ExecutionScope()
        with self.assertRaises(CapabilityContractError):
            SearchMessagesCapability(_LexicalStub()).execute(
                SearchMessagesInput(keyword="inventory", limit=MAX_LEXICAL_RESULT_LIMIT + 1), scope
            )
        with self.assertRaises(CapabilityContractError):
            SemanticSearchCapability(_SemanticStub()).execute(
                SemanticSearchInput(query="inventory", limit=MAX_SEMANTIC_RESULT_LIMIT + 1), scope
            )
        with self.assertRaises(CapabilityContractError):
            FindMembersCapability(_MemberStub()).execute(
                FindMembersInput(query="Alice", limit=MAX_STRUCTURED_RESULT_ITEMS + 1), scope
            )

    def test_provider_schemas_expose_tool_specific_maximums(self) -> None:
        registry = CapabilityRegistry()
        lexical = LexicalSearchSDKToolAdapter(registry).as_sdk_tool(trusted_max_results=MAX_TRUSTED_RESULT_LIMIT)
        semantic = SemanticSearchSDKToolAdapter(registry).as_sdk_tool(trusted_max_results=MAX_TRUSTED_RESULT_LIMIT)
        member = FindMembersSDKToolAdapter(registry).as_sdk_tool(trusted_max_results=MAX_TRUSTED_RESULT_LIMIT)
        sql = ExecuteSQLSDKToolAdapter(registry).as_sdk_tool(trusted_max_results=MAX_TRUSTED_RESULT_LIMIT)

        self.assertEqual(lexical.params_json_schema["properties"]["limit"]["maximum"], 5000)
        self.assertEqual(lexical.params_json_schema["properties"]["limit"]["default"], 1000)
        self.assertEqual(semantic.name, "semantic_search")
        self.assertIn("query", semantic.params_json_schema["properties"])
        self.assertNotIn("keyword", semantic.params_json_schema["properties"])
        self.assertEqual(semantic.params_json_schema["properties"]["limit"]["maximum"], 20)
        self.assertEqual(semantic.params_json_schema["properties"]["limit"]["default"], 10)
        self.assertEqual(member.params_json_schema["properties"]["limit"]["maximum"], 100)
        self.assertEqual(member.params_json_schema["properties"]["limit"]["default"], 20)
        self.assertEqual(sql.params_json_schema["properties"]["max_rows"]["maximum"], 100)

    def test_direct_hits_fill_capacity_without_neighbor_reads(self) -> None:
        repository = _ContextRepository()
        # 100 条 direct hit 是真实 inventory 边界；邻居不能把任何一条挤出最终容量。
        hits = tuple(MessageHit(_message(index), ("inventory",), 1.0, "test") for index in range(100))

        result = ContextExpander(repository).expand(hits, before=2, after=2, limit=100)

        self.assertEqual(repository.calls, [])
        self.assertEqual(
            [message.internal_message_id for message in result.messages],
            [message.message.internal_message_id for message in hits],
        )
        self.assertEqual(result.primary_message_ids, tuple(message.message.internal_message_id for message in hits))

    def test_automatic_context_reads_only_bounded_source_hits(self) -> None:
        repository = _ContextRepository()
        hits = tuple(MessageHit(_message(index), ("inventory",), 1.0, "test") for index in range(30))

        result = ContextExpander(repository).expand(hits, before=1, after=1, limit=100)

        self.assertEqual(len(repository.calls), MAX_AUTOMATIC_CONTEXT_SOURCE_HITS)
        self.assertEqual(len(result.messages), len(hits))
        self.assertEqual(result.candidate_count, len(hits))
        self.assertEqual(result.context_source_hits, 20)
        self.assertTrue(result.truncated)


if __name__ == "__main__":
    unittest.main()
