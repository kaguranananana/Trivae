"""Capability reference and reporting boundaries with small local fixtures."""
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
