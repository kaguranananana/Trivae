"""search_messages Capability：scope 校验后委托 Retrieval Core。"""

from __future__ import annotations

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    ExecutionScope,
    SearchMessagesInput,
)
from trivae.capabilities.scope import search_scope
from trivae.config.limits import MAX_LEXICAL_RESULT_LIMIT
from trivae.retrieval.lexical import LexicalRetrieval
from trivae.retrieval.structured import LexicalQuery, RetrievalResult, SenderFollowups


class SearchMessagesCapability:
    """把 trusted scope 继承和 lexical/context Retrieval 组合成业务能力。"""

    metadata = CapabilityMetadata(
        name="search_messages",
        description="Search canonical messages with bounded automatic local context.",
        bounded=True,
        input_fields=(
            "keyword",
            "session_ids",
            "start_timestamp",
            "end_timestamp",
            "sender_user_ids",
            "message_types",
            "limit",
            "context_before",
            "context_after",
            "time_range",
            "followups",
        ),
    )

    def __init__(self, retrieval: LexicalRetrieval) -> None:
        self.retrieval = retrieval

    def execute(self, request: SearchMessagesInput, scope: ExecutionScope) -> RetrievalResult:
        """继承 trusted scope；显式拒绝越权 filter，而不是静默取交集。"""

        filters, window = search_scope(request, scope, self.retrieval)
        effective_maximum = min(scope.max_results, MAX_LEXICAL_RESULT_LIMIT)
        if request.limit > effective_maximum:
            raise CapabilityContractError(
                f"requested lexical limit exceeds trusted maximum {effective_maximum}"
            )

        query = LexicalQuery(
            keyword=request.keyword,
            session_ids=filters.session_ids,
            start_timestamp=filters.start_timestamp,
            end_timestamp=filters.end_timestamp,
            sender_user_ids=request.sender_user_ids,
            message_types=request.message_types,
            limit=request.limit,
            context_before=request.context_before,
            context_after=request.context_after,
            resolved_time_range=window,
            followups=SenderFollowups(request.followups, scope.max_results) if request.followups else None,
        )
        return self.retrieval.search(query)


class LexicalSearchCapability(SearchMessagesCapability):
    """canonical lexical_search metadata；实现仍唯一复用 SearchMessagesCapability。"""

    metadata = CapabilityMetadata(
        name="lexical_search",
        description="Search canonical messages by exact words with bounded local context.",
        bounded=True,
        input_fields=SearchMessagesCapability.metadata.input_fields,
    )
