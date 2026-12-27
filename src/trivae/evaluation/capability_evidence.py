from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, tzinfo
from typing import Any, Mapping, Sequence

from .contracts import EvaluationCaseBundle, EvaluationContractError


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in con.execute(f"PRAGMA table_info({table})").fetchall()}


def _resolve_timezone(time_context: Mapping[str, object] | None) -> tzinfo:
    if isinstance(time_context, Mapping):
        for key in ("as_of", "data_cutoff"):
            raw = time_context.get(key)
            if isinstance(raw, str) and raw.strip():
                try:
                    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if parsed.tzinfo is not None:
                        return parsed.tzinfo
                except ValueError:
                    continue
    return UTC


def _format_timestamp_iso(timestamp_ms: object, tz: tzinfo) -> str | None:
    if isinstance(timestamp_ms, bool) or not isinstance(timestamp_ms, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(timestamp_ms) / 1000.0, tz=tz).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _select_message_columns(columns: set[str], *, forwarded: bool = False) -> list[str]:
    base = [
        "internal_message_id",
        "session_id",
        "timestamp",
        "sender_user_id",
        "content_text",
        "reply_to_source_message_id",
    ]
    optional = ["source_message_id", "sender_group_card", "sender_nickname", "sender_name"]
    if forwarded:
        optional.extend(["root_message_id", "parent_message_id", "path", "original_timestamp"])
    return [*base, *(col for col in optional if col in columns)]


def _enrich_message_row(
    row: Mapping[str, Any],
    *,
    tz: tzinfo,
    user_display_cache: Mapping[str, str],
    session_name_cache: Mapping[str, str] | None = None,
    strip_raw_sender_names: bool = True,
) -> dict[str, Any]:
    record = dict(row)
    if "sender_display" not in record:
        sender_display: str | None = None
        for key in ("sender_group_card", "sender_nickname", "sender_name"):
            val = record.get(key)
            if isinstance(val, str) and val.strip():
                sender_display = val.strip()
                break
        uid = record.get("sender_user_id")
        if sender_display is None and isinstance(uid, str):
            sender_display = user_display_cache.get(uid) or (uid.strip() or None)
        if sender_display is not None or strip_raw_sender_names:
            record["sender_display"] = sender_display
    if strip_raw_sender_names:
        for raw_name_key in ("sender_group_card", "sender_nickname", "sender_name"):
            record.pop(raw_name_key, None)

    if "timestamp_iso" not in record and record.get("timestamp") is not None:
        if (ts_iso := _format_timestamp_iso(record.get("timestamp"), tz)) is not None:
            record["timestamp_iso"] = ts_iso
    if "original_timestamp" in record and record["original_timestamp"] is not None:
        if (orig_iso := _format_timestamp_iso(record["original_timestamp"], tz)) is not None:
            record["original_timestamp_iso"] = orig_iso
    if session_name_cache is not None and "session_name" not in record:
        if isinstance(sid := record.get("session_id"), str) and sid in session_name_cache:
            record["session_name"] = session_name_cache[sid]
    return record


def _load_display_caches(con: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    user_cache: dict[str, str] = {}
    session_cache: dict[str, str] = {}
    tables = {str(row[0]) for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "users" in tables:
        ucols = _table_columns(con, "users")
        if "user_id" in ucols:
            name_cols = [c for c in ("display_name", "nickname", "remark") if c in ucols]
            if name_cols:
                parts = [f"NULLIF(TRIM({c}), '')" for c in name_cols]
                expr = parts[0] if len(parts) == 1 else f"COALESCE({', '.join(parts)})"
                for row in con.execute(f"SELECT user_id, {expr} FROM users").fetchall():
                    if row[0] and row[1]:
                        user_cache[str(row[0])] = str(row[1])
    if "chat_sessions" in tables:
        scols = _table_columns(con, "chat_sessions")
        if "session_id" in scols:
            name_col = next((c for c in ("session_name", "name", "display_name") if c in scols), None)
            if name_col:
                for row in con.execute(f"SELECT session_id, {name_col} FROM chat_sessions").fetchall():
                    if row[0] and isinstance(row[1], str) and row[1].strip():
                        session_cache[str(row[0])] = row[1].strip()
    return user_cache, session_cache


def _enrich_reference_evidence(
    evidence_items: Sequence[Mapping[str, Any]],
    *,
    tz: tzinfo,
    user_display_cache: Mapping[str, str],
    session_name_cache: Mapping[str, str],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for item in evidence_items:
        copy = _enrich_message_row(
            item, tz=tz, user_display_cache=user_display_cache, session_name_cache=session_name_cache, strip_raw_sender_names=False
        )
        if isinstance(copy.get("context"), list):
            copy["context"] = [
                _enrich_message_row(ctx_msg, tz=tz, user_display_cache=user_display_cache, strip_raw_sender_names=False)
                for ctx_msg in copy["context"]
                if isinstance(ctx_msg, Mapping)
            ]
        enriched.append(copy)
    return enriched


def _compact_answer_for_judge(artifact: Mapping[str, Any], *, strip_run_id: bool = False) -> dict[str, Any]:
    evidence_links: list[dict[str, Any]] = []
    for item in artifact.get("evidence_items", ()):
        if not isinstance(item, Mapping):
            continue
        source_message_ids: list[str] = []
        structured_sources: list[dict[str, Any]] = []
        for source in item.get("sources", ()):
            if not isinstance(source, Mapping) or not isinstance(ref := source.get("reference"), Mapping):
                continue
            if ref.get("type") == "message":
                mid = ref.get("internal_message_id")
                if isinstance(mid, str) and mid and mid not in source_message_ids:
                    source_message_ids.append(mid)
            else:
                compact_ref = {k: v for k, v in ref.items() if not (strip_run_id and k == "run_id")}
                structured_sources.append({"relation": source.get("relation"), "reference": compact_ref})
        entry: dict[str, Any] = {
            "evidence_id": item.get("evidence_id"),
            "sufficiency": item.get("sufficiency"),
            "limitations": list(item.get("limitations", ())),
            "source_message_ids": source_message_ids,
        }
        if structured_sources:
            entry["structured_sources"] = structured_sources
        evidence_links.append(entry)

    return {
        "content_blocks": list(artifact.get("content_blocks", ())),
        "citation_bindings": list(artifact.get("citation_bindings", ())),
        "evidence_links": evidence_links,
        "limitations": list(artifact.get("limitations", ())),
        "resolved_time_range": artifact.get("resolved_time_range"),
        "retrieval_coverage": artifact.get("retrieval_coverage"),
        "retrieval_windows": list(artifact.get("retrieval_windows", ())),
    }


def _rehydrate_cited_messages(
    *,
    artifacts: Sequence[Mapping[str, Any]],
    case: EvaluationCaseBundle,
    con: sqlite3.Connection,
    check_scope: bool = True,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    tz = _resolve_timezone(case.time_context)
    user_cache, session_cache = _load_display_caches(con)
    msg_cols = _table_columns(con, "messages")
    tables = {str(row[0]) for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    fwd_cols = _table_columns(con, "forwarded_messages") if "forwarded_messages" in tables else set()
    msg_select = ", ".join(_select_message_columns(msg_cols, forwarded=False))
    fwd_select = ", ".join(_select_message_columns(fwd_cols, forwarded=True)) if fwd_cols else ""
    has_source_mid = "source_message_id" in msg_cols
    scope = case.data_access_scope

    def _in_scope(session_id: str, timestamp: int) -> bool:
        if scope.allowed_session_ids is not None and session_id not in scope.allowed_session_ids:
            return False
        if scope.start_timestamp is not None and timestamp < scope.start_timestamp:
            return False
        if scope.end_timestamp is not None and timestamp >= scope.end_timestamp:
            return False
        return True

    cited_records: dict[str, dict[str, Any]] = {}
    dedup_nodes: dict[str, dict[str, Any]] = {}
    cited_ids: set[str] = set()
    reply_target_ids: set[str] = set()
    source_id_to_internal: dict[tuple[str, str], str] = {}

    def _register_node(enriched: Mapping[str, Any], *, cited: bool = False, reply_target: bool = False) -> None:
        node_id = str(enriched["internal_message_id"])
        if cited:
            cited_ids.add(node_id)
        if reply_target:
            reply_target_ids.add(node_id)
        if node_id not in dedup_nodes:
            dedup_nodes[node_id] = {k: v for k, v in enriched.items() if k not in ("context", "reply_to_message")}
        sid, smid = enriched.get("session_id"), enriched.get("source_message_id")
        if isinstance(sid, str) and isinstance(smid, str) and smid:
            source_id_to_internal[(sid, smid)] = node_id

    for artifact in artifacts:
        for item in artifact.get("evidence_items", ()):
            for source in item.get("sources", ()):
                ref = source.get("reference", {})
                if not isinstance(ref, Mapping) or ref.get("type") != "message":
                    continue
                mid = ref["internal_message_id"]
                if mid in cited_records:
                    continue
                row = con.execute(f"SELECT {msg_select} FROM messages WHERE internal_message_id=?", (mid,)).fetchone()
                is_forwarded = False
                if row is None and fwd_select:
                    row = con.execute(f"SELECT {fwd_select} FROM forwarded_messages WHERE internal_message_id=?", (mid,)).fetchone()
                    is_forwarded = row is not None
                if row is None or row["session_id"] != ref["session_id"]:
                    raise EvaluationContractError("answer citation cannot be verified in the frozen database")
                if check_scope and not _in_scope(str(row["session_id"]), int(row["timestamp"])):
                    raise EvaluationContractError("answer citation is outside the case scope")

                record = _enrich_message_row(dict(row), tz=tz, user_display_cache=user_cache, session_name_cache=session_cache)
                if is_forwarded:
                    record["is_forwarded"] = True

                root_id = str(record.get("root_message_id", mid))
                root_row = con.execute(f"SELECT {msg_select} FROM messages WHERE internal_message_id=?", (root_id,)).fetchone()
                if root_row is None:
                    raise EvaluationContractError("answer citation root is missing")

                before_rows = con.execute(
                    f"SELECT {msg_select} FROM messages "
                    "WHERE session_id=? AND (timestamp < ? OR (timestamp = ? AND internal_message_id < ?)) "
                    "ORDER BY timestamp DESC, internal_message_id DESC LIMIT 3",
                    (root_row["session_id"], root_row["timestamp"], root_row["timestamp"], root_row["internal_message_id"]),
                ).fetchall()
                after_rows = con.execute(
                    f"SELECT {msg_select} FROM messages "
                    "WHERE session_id=? AND (timestamp > ? OR (timestamp = ? AND internal_message_id > ?)) "
                    "ORDER BY timestamp ASC, internal_message_id ASC LIMIT 3",
                    (root_row["session_id"], root_row["timestamp"], root_row["timestamp"], root_row["internal_message_id"]),
                ).fetchall()
                context_msgs = [
                    _enrich_message_row(dict(x), tz=tz, user_display_cache=user_cache, session_name_cache=session_cache)
                    for x in [*reversed(before_rows), root_row, *after_rows]
                ]
                record["context"] = context_msgs
                _register_node(record, cited=True)
                for ctx_msg in context_msgs:
                    _register_node(ctx_msg, cited=(ctx_msg["internal_message_id"] == mid))

                reply_source_id = record.get("reply_to_source_message_id")
                if isinstance(reply_source_id, str) and reply_source_id.strip() and has_source_mid:
                    target_msg = next((m for m in context_msgs if m.get("source_message_id") == reply_source_id), None)
                    if target_msg is None:
                        target_row = con.execute(
                            f"SELECT {msg_select} FROM messages WHERE session_id=? AND source_message_id=?",
                            (record["session_id"], reply_source_id),
                        ).fetchone()
                        if target_row is not None and (not check_scope or _in_scope(str(target_row["session_id"]), int(target_row["timestamp"]))):
                            target_msg = _enrich_message_row(dict(target_row), tz=tz, user_display_cache=user_cache, session_name_cache=session_cache)
                    if target_msg is not None:
                        record["reply_to_internal_message_id"] = target_msg["internal_message_id"]
                        record["reply_to_message"] = target_msg
                        _register_node(target_msg, reply_target=True)

                cited_records[mid] = record

    by_session: dict[str, list[dict[str, Any]]] = {}
    for node_id, node in dedup_nodes.items():
        enriched_node = dict(node)
        enriched_node["is_cited"] = node_id in cited_ids
        if node_id in reply_target_ids:
            enriched_node["is_reply_target"] = True
        rsid, sid = enriched_node.get("reply_to_source_message_id"), str(enriched_node["session_id"])
        if isinstance(rsid, str) and (sid, rsid) in source_id_to_internal:
            enriched_node["reply_to_internal_message_id"] = source_id_to_internal[(sid, rsid)]
        by_session.setdefault(sid, []).append(enriched_node)

    threads: list[dict[str, Any]] = []
    for sid in sorted(by_session):
        ordered = sorted(by_session[sid], key=lambda m: (int(m.get("timestamp") or 0), str(m.get("internal_message_id") or "")))
        thread: dict[str, Any] = {"session_id": sid, "messages": ordered}
        if session_name := session_cache.get(sid):
            thread["session_name"] = session_name
        threads.append(thread)

    return cited_records, threads


def build_judge_payload(
    *,
    case: EvaluationCaseBundle,
    truth: Mapping[str, Any],
    packet: Mapping[str, Any],
    artifacts: Mapping[str, Mapping[str, Any]],
    con: sqlite3.Connection,
    limitations: str,
    check_scope: bool = True,
) -> dict[str, Any]:
    tz = _resolve_timezone(case.time_context)
    user_cache, session_cache = _load_display_caches(con)
    _, threads = _rehydrate_cited_messages(artifacts=tuple(artifacts.values()), case=case, con=con, check_scope=check_scope)
    enriched_ref = _enrich_reference_evidence(
        packet.get("evidence", ()), tz=tz, user_display_cache=user_cache, session_name_cache=session_cache
    )
    return {
        "case_id": case.case_id,
        "case_version": case.version,
        "as_of": case.time_context,
        "query": case.query,
        "ground_truth": dict(truth),
        "reference_evidence": enriched_ref,
        **{key: _compact_answer_for_judge(artifact, strip_run_id=True) for key, artifact in artifacts.items()},
        "evidence_threads": threads,
        "limitations": limitations,
    }
