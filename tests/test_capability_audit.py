from __future__ import annotations

import sqlite3
from dataclasses import replace
from unittest.mock import patch

import pytest

from tests.test_evaluation import _case
from tests.test_evaluation_platform import _suite
from trivae.evaluation.capability_audit import audit_evidence, reference_confirmed
from trivae.evaluation.contracts import EvaluationContractError


def _message_case():
    case = _case()
    finding = case.reference_findings[0]
    evidence = replace(finding.reference_evidence[0], locator={"internal_message_id": "message:test"})
    return replace(case, reference_findings=(replace(finding, reference_evidence=(evidence,)),))


def _confirmed(case):
    finding = case.reference_findings[0]
    evidence = finding.reference_evidence[0]
    finding = replace(finding, provenance=replace(finding.provenance, adjudicated=True),
                      reference_evidence=(replace(evidence, provenance=replace(evidence.provenance, adjudicated=True)),))
    return replace(case, suite_tags=(*case.suite_tags, "review:confirmed"), reference_findings=(finding,))


def test_evidence_rechecks_source_and_does_not_promote_semantic_review(tmp_path):
    case = _message_case()
    database = tmp_path / "canonical.sqlite3"
    with sqlite3.connect(database) as con:
        con.executescript("CREATE TABLE messages(internal_message_id TEXT, session_id TEXT, timestamp INTEGER, "
                          "sender_user_id TEXT, content_text TEXT); "
                          "CREATE TABLE forwarded_messages(internal_message_id TEXT, session_id TEXT, timestamp INTEGER, "
                          "sender_user_id TEXT, content_text TEXT);")
        con.execute("INSERT INTO messages VALUES ('message:test','session:test',200,'person','original source')")
    freeze = {"freeze_id": "freeze:test", "snapshot": case.dataset_snapshot.to_dict(), "index_state": {"revision": 1}}
    packet = {"freeze_id": "freeze:test", "snapshot_id": case.dataset_snapshot.snapshot_id,
              "cases": [{"case_id": case.case_id, "case_version": case.version,
              "evidence": [{"internal_message_id": "message:test", "session_id": "session:test", "timestamp": 200,
                            "sender_user_id": "person", "content_text": "original source", "quotes": ["original"]}]}]}
    with (patch("trivae.evaluation.capability_audit.DatasetSnapshot.from_database", return_value=case.dataset_snapshot),
          patch("trivae.evaluation.capability_audit._metadata", return_value={"revision": 1})):
        report = audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet, freeze=freeze, database=database)
        assert report["sources_checked"] == 1
        assert report["human_pending"] == 1
        packet["cases"][0]["evidence"][0]["quotes"] = ["different"]
        with pytest.raises(EvaluationContractError, match="quote does not match"):
            audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet, freeze=freeze, database=database)
        packet["cases"][0]["evidence"][0]["quotes"] = []
        packet["cases"][0]["evidence"][0]["timestamp"] = 201
        with pytest.raises(EvaluationContractError, match="metadata or text differs"):
            audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet, freeze=freeze, database=database)
        packet["cases"][0]["evidence"][0]["timestamp"] = 200
        packet["cases"][0]["case_version"] = 2
        with pytest.raises(EvaluationContractError, match="evidence packet is missing"):
            audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet, freeze=freeze, database=database)


def test_forwarded_message_keeps_parent_and_original_time(tmp_path):
    case = _message_case()
    database = tmp_path / "canonical.sqlite3"
    with sqlite3.connect(database) as con:
        con.executescript("CREATE TABLE messages(internal_message_id TEXT, session_id TEXT, timestamp INTEGER, "
                          "sender_user_id TEXT, content_text TEXT); "
                          "CREATE TABLE forwarded_messages(internal_message_id TEXT, session_id TEXT, timestamp INTEGER, "
                          "sender_user_id TEXT, content_text TEXT, root_message_id TEXT, parent_message_id TEXT, "
                          "path TEXT, original_timestamp INTEGER);")
        con.execute("INSERT INTO forwarded_messages VALUES "
                    "('message:test','session:test',200,'person','forwarded text','root','parent','0.1',120)")
    freeze = {"freeze_id": "freeze:test", "snapshot": case.dataset_snapshot.to_dict(), "index_state": {"revision": 1}}
    entry = {"internal_message_id": "message:test", "session_id": "session:test", "timestamp": 200,
             "sender_user_id": "person", "content_text": "forwarded text", "root_message_id": "root",
             "parent_message_id": "parent", "path": "0.1", "original_timestamp": 120}
    packet = {"freeze_id": "freeze:test", "snapshot_id": case.dataset_snapshot.snapshot_id,
              "cases": [{"case_id": case.case_id, "case_version": 1, "evidence": [entry]}]}
    with (patch("trivae.evaluation.capability_audit.DatasetSnapshot.from_database", return_value=case.dataset_snapshot),
          patch("trivae.evaluation.capability_audit._metadata", return_value={"revision": 1})):
        assert audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet,
                              freeze=freeze, database=database)["sources_checked"] == 1
        entry["original_timestamp"] = 121
        with pytest.raises(EvaluationContractError, match="forwarded source metadata differs"):
            audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet,
                           freeze=freeze, database=database)


def test_no_evidence_is_valid_only_when_packet_and_case_both_empty(tmp_path):
    case = replace(_message_case(), reference_findings=())
    database = tmp_path / "canonical.sqlite3"
    with sqlite3.connect(database) as con:
        con.execute("CREATE TABLE messages(internal_message_id TEXT, session_id TEXT, timestamp INTEGER, "
                    "sender_user_id TEXT, content_text TEXT)")
    freeze = {"freeze_id": "freeze:test", "snapshot": case.dataset_snapshot.to_dict(), "index_state": {"revision": 1}}
    packet = {"freeze_id": "freeze:test", "snapshot_id": case.dataset_snapshot.snapshot_id,
              "cases": [{"case_id": case.case_id, "case_version": case.version, "evidence": []}]}
    with (patch("trivae.evaluation.capability_audit.DatasetSnapshot.from_database", return_value=case.dataset_snapshot),
          patch("trivae.evaluation.capability_audit._metadata", return_value={"revision": 1})):
        report = audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet,
                                freeze=freeze, database=database)
        assert report["sources_checked"] == 0
        packet["cases"][0]["evidence"].append({"internal_message_id": "invented"})
        with pytest.raises(EvaluationContractError, match="packet and reference IDs differ"):
            audit_evidence(suite=_suite(case), cases={case.identity: case}, packet=packet,
                           freeze=freeze, database=database)


def test_reference_confirmed_requires_confirmed_tag_and_adjudicated_critical_findings():
    case = _message_case()
    assert not reference_confirmed(case)
    confirmed = _confirmed(case)
    assert reference_confirmed(confirmed)
    optional = replace(case.reference_findings[0], finding_id="optional", critical=False)
    assert reference_confirmed(replace(confirmed, reference_findings=(*confirmed.reference_findings, optional)))


def test_bundle_detects_changed_context_and_requires_distinct_review_search(tmp_path):
    import json

    from trivae.evaluation.capability_audit import verify_capability_bundle as verify

    base = _message_case()
    finding = replace(base.reference_findings[0], criterion="capability.reference-example", expected_semantics="example")
    case = replace(base, time_context={"as_of": "2026-10-28T12:00:00+08:00"}, reference_findings=(finding,),
                   suite_tags=(*base.suite_tags, "gt:gt1"), critical_requirements=("core",),
                   uncertainty_constraints=("limited",))
    suite = _suite(case)
    case_dir = tmp_path / "cases"
    case_dir.mkdir()
    (case_dir / "case.json").write_text(json.dumps(case.to_dict()))
    database = tmp_path / "database.sqlite3"
    with sqlite3.connect(database) as con:
        con.executescript("CREATE TABLE messages(internal_message_id TEXT, session_id TEXT, timestamp INTEGER, "
                          "sender_user_id TEXT, content_text TEXT, reply_to_source_message_id TEXT); "
                          "CREATE TABLE chat_sessions(session_id TEXT, name TEXT);")
        con.execute("INSERT INTO messages VALUES ('message:test','session:test',200,'person','original',NULL)")
        con.execute("INSERT INTO chat_sessions VALUES ('session:test','group')")
    source = {"internal_message_id": "message:test", "session_id": "session:test", "timestamp": 200,
              "sender_user_id": "person", "content_text": "original", "reply_to_source_message_id": None}
    entry = {**source, "kind": "message", "session_name": "group", "context": [source.copy()]}
    files = {
        "suite.json": suite.to_dict(),
        "freeze.json": {},
        "questions-frozen.json": {"as_of": case.time_context["as_of"], "frozen_at": "2026-10-28T12:00:00+08:00",
                                  "cases": [{"case_id": case.case_id, "version": 1, "query": case.query}]},
        "ground-truth-v1.json": {"suite_id": suite.suite_id, "suite_version": suite.version, "gt_version": "gt1",
            "as_of": case.time_context["as_of"], "created_at": "2026-10-28T15:00:00+08:00", "cases": [{
                "case_id": case.case_id, "query": case.query, "user_need": "need", "must_answer": "core",
                "evidence_limitations": "limited", "reasonable_other_answers": "others", "evidence_status": "充分",
                "scoring_eligibility": "model_assisted", "review": {"revision_reason": "reviewed"},
                "candidate_facts": [{"claim": "example", "epistemic_type": "opinion", "message_ids": ["message:test"]}]}]},
        "evidence.json": {"gt_version": "gt1", "cases": [{"case_id": case.case_id, "evidence": [entry]}]},
        "search-initial.json": {"searched_at": "2026-10-28T13:00:00+08:00", "cases": [{"case_id": case.case_id,
                                 "searches": [{"fts_expression": "first"}]}]},
        "search-review.json": {"review_search_completed_at": "2026-10-28T14:00:00+08:00", "cases": [{
                                 "case_id": case.case_id, "searches": [{"fts_expression": "other"}]}]},
        "revision-log.json": {"revisions": [{"case_id": case.case_id}]},
    }
    for name, value in files.items():
        (tmp_path / name).write_text(json.dumps(value))
    with patch("trivae.evaluation.capability_audit.audit_evidence", return_value={}):
        result = verify(tmp_path, tmp_path / "suite.json", tmp_path / "freeze.json", database)
        assert result["context_rows_checked"] == 1
        assert "do not establish semantic" in result["limitations"]
        files["evidence.json"]["cases"][0]["evidence"][0]["context"][0]["content_text"] = "changed"
        (tmp_path / "evidence.json").write_text(json.dumps(files["evidence.json"]))
        with pytest.raises(EvaluationContractError, match="saved context differs"):
            verify(tmp_path, tmp_path / "suite.json", tmp_path / "freeze.json", database)
        files["evidence.json"]["cases"][0]["evidence"][0]["context"][0]["content_text"] = "original"
        (tmp_path / "evidence.json").write_text(json.dumps(files["evidence.json"]))
        files["search-review.json"]["cases"][0]["searches"][0]["fts_expression"] = "first"
        (tmp_path / "search-review.json").write_text(json.dumps(files["search-review.json"]))
        with pytest.raises(EvaluationContractError, match="review search expressions missing"):
            verify(tmp_path, tmp_path / "suite.json", tmp_path / "freeze.json", database)
