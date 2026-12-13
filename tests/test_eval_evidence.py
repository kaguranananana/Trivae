"""Regression checks for evidence inventories and replay dates."""
from dataclasses import replace
from itertools import chain

from tests.test_evidence import _artifact, _message, _message_source, _record
from trivae.evaluation.checks import query_result_snapshot
from trivae.query.contracts import QueryResult
from trivae.query.runtime.contracts import RuntimeResult


def test_inventory_keeps_ids_beyond_summary_caps_and_distinguishes_unknown_projection():
    record = _record()
    items = tuple(
        replace(record.message_items[0], result_item_id=str(i),
                message=_message(internal_message_id=f"qq:100:m{i}"), is_hit=i < 100)
        for i in range(1, 402)
    )
    projected = replace(record, message_items=items, projected_message_handles=frozenset({"m1-1", "m1-401"}))
    unknown = replace(record, tool_call_id="run-current/tool-call/2", message_items=items[1:2])
    rt = RuntimeResult("answer", "fake", "fake", "completed", (), tool_results=(projected, unknown))
    result = QueryResult(rt, answer_artifact=_artifact(_message_source(record)))
    snapshot = query_result_snapshot(result)
    assert snapshot["retrieval_calls"]["calls"][0]["omitted_direct_ids"] > 0
    inv = snapshot["message_inventory"]
    assert len(set(chain.from_iterable(inv["returned"]))) == 401
    assert set(chain.from_iterable(inv["visible"])) == {"qq:100:m1", "qq:100:m401"}
    assert inv["unknown_visibility"] == [["qq:100:m2"]]
    assert inv["cited"] == [["qq:100:m1"]]
    assert "qq:100:m401" not in set(chain.from_iterable(inv["direct"]))
