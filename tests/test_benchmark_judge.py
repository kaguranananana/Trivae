"""Judge 失败透明性：输入读取失败不得变成低分，原始错误必须可定位。"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope, ToolError
from trivae.config.settings import ModelSettings
from trivae.evaluation.benchmark.judge import LLMClaimJudge
from trivae.evaluation.benchmark.orchestrator import judge_records
from trivae.evaluation.contracts import EvaluationContractError


@pytest.fixture
def settings():
    """隔离真实 provider，所有测试不发起网络请求。"""
    return ModelSettings(api_key="test", base_url="http://localhost", provider="deepseek", model_name="test", max_turns=8)


def _application():
    """提供最小已有 Run 投影，检验 judge 入口的错误处理。"""
    app = MagicMock()
    app.read_evaluation_run.return_value = SimpleNamespace(query_result={
        "content_blocks": [{"block_id": "b1", "text": "事实"}],
        "citation_bindings": [],
        "evidence_sources": {"sources": [{"message_ids": ["m1"]}]},
    })
    app.invoke_tool.return_value = ToolEnvelope(
        status="error", data=None, meta={}, error=ToolError(code="SOURCE_MISSING", message="source m1 was removed"),
    )
    return app


def _run(app, settings, output: Path):
    case = SimpleNamespace(data_access_scope=ExecutionScope())
    with patch("trivae.evaluation.benchmark.orchestrator.load_cases_dir", return_value={"c1": case}):
        return judge_records(
            application=app, settings=settings, output_path=output, cases_dir=output.parent,
            records=[{"run_id": "r1", "case_id": "c1", "variant_id": "D"}],
        )


def test_provider_error_is_recorded_in_failed_item(tmp_path, settings):
    """单条 provider 错误落盘，完整原因不被异常类名覆盖。"""
    app = _application()
    app.invoke_tool.return_value = SimpleNamespace(
        error=None, data=SimpleNamespace(messages=[SimpleNamespace(timestamp=1784798723000, normalized_content="原始证据")]),
    )
    output = tmp_path / "judgments.json"
    with patch.object(LLMClaimJudge, "judge", new_callable=AsyncMock, side_effect=EvaluationContractError("provider timeout after 20s")):
        result = _run(app, settings, output)
    assert result["failed"] == 1
    assert json.loads(output.read_text())[0]["error"] == "provider timeout after 20s"


def test_corrupt_results_are_not_overwritten(tmp_path, settings):
    """已有结果损坏时显式拒绝，确保人工检查材料原封保留。"""
    output = tmp_path / "judgments.json"
    output.write_text("[{broken")
    app = _application()
    with pytest.raises(EvaluationContractError, match="cannot read existing judge results"):
        _run(app, settings, output)
    assert output.read_text() == "[{broken"
    app.read_evaluation_run.assert_not_called()


def test_judge_provider_wrapper_keeps_root_message(settings):
    """A sanitized common completion error remains the explicit failure cause; success passes stable run identity."""
    from trivae.query.runtime.model_completion import ModelCompletion, ModelCompletionError

    with patch(
        "trivae.evaluation.benchmark.judge.complete_json",
        new_callable=AsyncMock,
        return_value=ModelCompletion(
            content="{}", provider="deepseek", model="deepseek-flash",
            request={}, finish_reason="stop", usage=None, latency_ms=1.0,
        ),
    ) as complete:
        assert asyncio.run(LLMClaimJudge(settings)._complete({}, session_id="run:stable")) == "{}"
    assert complete.call_args.kwargs["session_id"] == "run:stable"
    assert complete.call_args.kwargs["system_prompt"]

    with patch(
        "trivae.evaluation.benchmark.judge.complete_json",
        new_callable=AsyncMock,
        side_effect=ModelCompletionError(
            "deepseek Judge request failed: APIConnectionError",
            {"error_type": "APIConnectionError", "error_message": "upstream service unavailable"},
        ),
    ):
        with pytest.raises(EvaluationContractError, match="upstream service unavailable") as error:
            asyncio.run(LLMClaimJudge(settings)._complete({}, session_id="r1"))
    assert isinstance(error.value.__cause__, ModelCompletionError)


def test_failed_item_does_not_enter_quality_denominator(tmp_path, settings):
    """恢复已有成功判定时，新增证据读取故障不调用模型、保留原错误且不混入质量分母。"""
    output = tmp_path / "judgments.json"
    output.write_text(json.dumps([{
        "run_id": "previous", "grounded_claim_rate": 0.75, "citation_correctness": 0.5,
        "verification_status": "llm_assisted_provisional",
    }]))
    with patch.object(LLMClaimJudge, "judge", new_callable=AsyncMock) as judge:
        result = _run(_application(), settings, output)
    judge.assert_not_awaited()
    assert result["status"] == "partial"
    assert result["judged"] == 1
    assert result["failed"] == 1
    assert result["grounded_claim_rate_macro"] == 0.75
    assert result["citation_correctness_macro"] == 0.5
    assert "SOURCE_MISSING: source m1 was removed" in json.loads(output.read_text())[1]["error"]


def test_judge_cli_returns_nonzero_for_partial_batch(tmp_path, settings):
    """调用方可通过退出码识别部分判定失败，不会误报整批成功。"""
    from trivae.interfaces import cli

    records = tmp_path / "records.json"
    records.write_text("[]")
    args = SimpleNamespace(
        benchmark_command="judge", records=records, database=tmp_path / "canonical.sqlite3",
        evaluation_database=tmp_path / "evaluation.sqlite3", cases_dir=tmp_path, output=tmp_path / "judgments.json",
    )
    with (
        patch.object(cli, "create_application"),
        patch.object(cli, "load_settings", return_value=settings),
        patch("trivae.evaluation.benchmark.orchestrator.judge_records", return_value={"status": "partial", "failed": 1}),
    ):
        assert cli._run_benchmark_command(args) == 1


def test_existing_judge_entrypoint_preserves_canonical_time_in_evidence(tmp_path, settings):
    """真实 judge_records 投影为多条来源分别保留各自 UTC 日期、400 字截断边界与 citation verdict。"""
    app = _application()
    app.read_evaluation_run.return_value.query_result["evidence_sources"] = {
        "sources": [{"evidence_id": "e1", "message_ids": ["m1", "m2"], "structured_locator_kinds": []}],
        "total": 1,
        "omitted": 0,
    }
    app.read_evaluation_run.return_value.query_result["citation_bindings"] = [
        {"content_block_id": "b1", "evidence_ids": ["e1"]}
    ]
    app.invoke_tool.side_effect = [
        SimpleNamespace(
            error=None,
            data=SimpleNamespace(
                messages=[SimpleNamespace(timestamp=1784798723000, normalized_content="已经7k了" + "长正文" * 300)]
            ),
        ),
        SimpleNamespace(
            error=None,
            data=SimpleNamespace(
                messages=[SimpleNamespace(timestamp=1785499200000, normalized_content="两天后仍在发版")]
            ),
        ),
    ]
    response = json.dumps(
        {
            "claims": [{"block_id": "b1", "text": "错误同日关系", "is_factual": True, "supported": False}],
            "citations": [{"content_block_id": "b1", "evidence_ids": ["e1"], "verdict": "partially_supported"}],
        }
    )
    with patch.object(LLMClaimJudge, "_complete", new_callable=AsyncMock, return_value=response) as complete:
        result = _run(app, settings, tmp_path / "judgments.json")
    assert result["failed"] == 0
    excerpts = complete.call_args.args[0]["evidence_excerpts"]
    assert "2026-07-23T09:25:23Z" in excerpts["m1"]
    assert "message_content: 已经7k了" in excerpts["m1"]
    assert len(excerpts["m1"]) <= 400
    assert "2026-07-31T12:00:00Z" in excerpts["m2"]
    assert "message_content: 两天后仍在发版" in excerpts["m2"]
    assert "2026-07-23T09:25:23Z" not in excerpts["m2"]
    saved = json.loads((tmp_path / "judgments.json").read_text())
    item = saved[0]
    assert item["claims"][0]["supported"] is False
    assert item["citations"][0]["verdict"] == "partially_supported"
    assert item["verification_status"] == "llm_assisted_provisional"
