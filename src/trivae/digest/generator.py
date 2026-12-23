"""按群完整分批阅读文字，再综合为有原文依据的每日精选。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Collection
from dataclasses import asdict
from pathlib import Path
from typing import Any

from trivae.data.model import strip_media_placeholders
from trivae.digest.contracts import (
    TRANSIENT_RETRY_DELAYS,
    DigestExcerpt,
    DigestSnapshot,
    classify_digest_item,
    is_retryable_provider_error,
    local_time,
    retry_after_seconds,
)
from trivae.digest.prompts import build_batch_prompt, build_synthesis_prompt
from trivae.digest.validation import count_completed_batches, parse_items, parse_synthesis
from trivae.query.completion import CompletionCallback, CompletionProviderError, invoke_completion
from trivae.query.evidence.tool_records import ReplyKey, reply_key

DigestProgressCallback = Callable[[dict[str, object]], None]

__all__ = [
    "DigestGenerator",
    "count_completed_batches",
    "make_batches",
    "make_excerpts",
    "parse_items",
    "parse_synthesis",
]

logger = logging.getLogger(__name__)


def make_excerpts(snapshot: DigestSnapshot, *, excerpt_chars: int = 12000) -> tuple[DigestExcerpt, ...]:
    """保留有效文字正文与被其引用的上下文/转发树；跳过无人回复的纯媒体占位和孤立旧前情。"""

    if excerpt_chars <= 0:
        raise ValueError("excerpt_chars must be positive")
    substantive_current = [
        message for message in snapshot.messages
        if (message.internal_message_id not in snapshot.context_ids
            and not message.system and strip_media_placeholders(message.normalized_content))
    ]
    current_reply_targets: set[ReplyKey] = {
        reply_key(message, message.reply_to_source_message_id)
        for message in substantive_current if message.reply_to_source_message_id
    }
    # 仅保留确实被本期有效新增消息直接回复的旧前情根消息及其完整转发树。
    kept_context_root_ids: set[str] = {
        message.internal_message_id for message in snapshot.messages
        if (message.internal_message_id in snapshot.context_ids and message.forward is None
            and message.source_message_id is not None
            and reply_key(message, message.source_message_id) in current_reply_targets)
    }

    def _is_kept_context(message: Any) -> bool:
        return (
            message.internal_message_id in kept_context_root_ids
            or (message.forward is not None and message.forward.root_message_id in kept_context_root_ids)
        )

    reply_targets: set[ReplyKey] = set(current_reply_targets)
    for message in snapshot.messages:
        if (message.internal_message_id in snapshot.context_ids and _is_kept_context(message)
                and not message.system and strip_media_placeholders(message.normalized_content)
                and message.reply_to_source_message_id):
            reply_targets.add(reply_key(message, message.reply_to_source_message_id))

    excerpts: list[DigestExcerpt] = []
    for message in snapshot.messages:
        if message.system or not message.normalized_content.strip():
            continue
        if message.internal_message_id in snapshot.context_ids and not _is_kept_context(message):
            continue
        if not strip_media_placeholders(message.normalized_content) and (
            message.source_message_id is None or reply_key(message, message.source_message_id) not in reply_targets
        ):
            continue
        # 各片段共同覆盖全文，偏移供引用重新定位，不能用固定预览替代长正文。
        for offset in range(0, len(message.normalized_content), excerpt_chars):
            excerpts.append(DigestExcerpt(
                f"m{len(excerpts) + 1}", message, offset,
                message.normalized_content[offset:offset + excerpt_chars],
                message.internal_message_id in snapshot.context_ids,
            ))
    return tuple(excerpts)


def _build_batch_handles(batch: list[DigestExcerpt]) -> dict[ReplyKey, str]:
    """按完整回复容器身份构建批内句柄映射，隔离不同合并转发内的重复来源 ID。"""

    handles: dict[ReplyKey, str] = {}
    for excerpt in batch:
        source_id = excerpt.message.source_message_id
        if source_id:
            handles.setdefault(reply_key(excerpt.message, source_id), excerpt.handle)
    return handles


def _format_excerpt_line(
    excerpt: DigestExcerpt,
    *,
    batch_handles: dict[ReplyKey, str],
    prev_date: str | None,
    prev_hm: str | None,
) -> tuple[str, str, str]:
    """无损紧凑渲染单条片段：按日分组、同分钟省略时间、批内回复直连短句柄、零偏移省略。"""

    message = excerpt.message
    timestamp = local_time(message.timestamp)
    day, hm = timestamp[:10], timestamp[11:16]
    prefix = f"=== {day} ===\n" if day != prev_date else ""
    time_part = f" {hm}" if (day != prev_date or hm != prev_hm) else ""
    header = f"{excerpt.handle}{time_part} {excerpt.speaker_display}"
    if message.reply_to_source_message_id:
        reply_handle = batch_handles.get(reply_key(message, message.reply_to_source_message_id))
        if reply_handle and reply_handle != excerpt.handle:
            header += f" ->{reply_handle}"
    if message.forward is not None:
        header += " fwd"
    if excerpt.context_only:
        header += " ctx"
    if excerpt.offset > 0:
        header += f" off={excerpt.offset}"
    if "\n" in excerpt.text or excerpt.text[0].isspace():
        return f"{prefix}{header}:\n{excerpt.text}\n", day, hm
    return f"{prefix}{header}: {excerpt.text}\n", day, hm


def _render_batch_text(batch: list[DigestExcerpt]) -> str:
    """与 make_batches 共用同一批内身份映射与渲染规则，支持批内后置父消息回复。"""

    batch_handles = _build_batch_handles(batch)
    lines: list[str] = []
    prev_date: str | None = None
    prev_hm: str | None = None
    for excerpt in batch:
        rendered, prev_date, prev_hm = _format_excerpt_line(
            excerpt, batch_handles=batch_handles, prev_date=prev_date, prev_hm=prev_hm
        )
        lines.append(rendered)
    return "".join(lines)


def make_batches(excerpts: tuple[DigestExcerpt, ...], *, batch_chars: int = 60000) -> list[list[DigestExcerpt]]:
    """按群和实际紧凑渲染体量分页，消息顺序保持，与 _render_batch_text 逐字节一致。"""

    batches: list[list[DigestExcerpt]] = []
    batch: list[DigestExcerpt] = []
    batch_handles: dict[ReplyKey, str] = {}
    unresolved_replies: dict[ReplyKey, int] = {}
    size = 0
    prev_date: str | None = None
    prev_hm: str | None = None
    for excerpt in excerpts:
        rendered, next_date, next_hm = _format_excerpt_line(
            excerpt, batch_handles=batch_handles, prev_date=prev_date, prev_hm=prev_hm
        )
        source_id = excerpt.message.source_message_id
        self_key = reply_key(excerpt.message, source_id) if source_id else None
        backfill_chars = (
            unresolved_replies[self_key] * len(f" ->{excerpt.handle}")
            if self_key is not None and self_key not in batch_handles and self_key in unresolved_replies
            else 0
        )
        if batch and (
            size + len(rendered) + backfill_chars > batch_chars
            or batch[-1].message.session_id != excerpt.message.session_id
        ):
            batches.append(batch)
            batch, batch_handles, unresolved_replies, size, prev_date, prev_hm = [], {}, {}, 0, None, None
            rendered, next_date, next_hm = _format_excerpt_line(
                excerpt, batch_handles=batch_handles, prev_date=None, prev_hm=None
            )
            backfill_chars = 0
        if len(rendered) > batch_chars:
            raise ValueError("单个片段超过日报分批大小，请减小 excerpt_chars 或增大 batch_chars")
        batch.append(excerpt)
        if self_key is not None and self_key not in batch_handles:
            batch_handles[self_key] = excerpt.handle
            unresolved_replies.pop(self_key, None)
        if excerpt.message.reply_to_source_message_id:
            target_key = reply_key(excerpt.message, excerpt.message.reply_to_source_message_id)
            if target_key not in batch_handles:
                unresolved_replies[target_key] = unresolved_replies.get(target_key, 0) + 1
        size += len(rendered) + backfill_chars
        prev_date, prev_hm = next_date, next_hm
    if batch:
        batches.append(batch)
    return batches


def _sort_digest_items(
    items: list[dict[str, Any]],
    source_map: dict[str, DigestExcerpt],
    priority_sessions: frozenset[str],
) -> list[dict[str, Any]]:
    """确定性排序：重点关注群置顶，其次跨群汇总速递，最后普通群；同档内保持原序。"""

    def _rank(item: dict[str, Any]) -> int:
        sessions = [source_map[ref["id"]].message.session_id for ref in item["sources"]]
        return classify_digest_item(sessions, merged=bool(item.get("merged")), priority_session_ids=priority_sessions)[2]

    return sorted(items, key=_rank)


class DigestGenerator:
    """复用现有 provider completion；输入、结果、用量及失败均写入日报本地记录。"""

    def __init__(
        self,
        completion: CompletionCallback,
        *,
        batch_chars: int = 60000,
        synthesis_completion: CompletionCallback | None = None,
        retry_delays: tuple[float, ...] | None = None,
    ) -> None:
        self.completion = completion
        self.synthesis_completion = synthesis_completion or completion
        self.batch_chars = batch_chars
        self.retry_delays = TRANSIENT_RETRY_DELAYS if retry_delays is None else retry_delays
        self.completed: dict[str, tuple[str, str | None]] = {}
        self.reused_stages: set[str] = set()

    async def generate(
        self, snapshot: DigestSnapshot, directory: Path, *, run_id: str,
        resume: bool = False, priority_session_ids: Collection[str] = (), preferences: str = "",
        on_progress: DigestProgressCallback | None = None,
    ) -> dict[str, Any]:
        """先完整整理各批次，再按群综合；数据选择与群排序由主程序确定，不交给模型猜关键词。"""

        def _emit(payload: dict[str, object]) -> None:
            if on_progress is not None:
                on_progress(payload)

        if not resume and any((directory / name).exists() for name in ("inventory.json", "trace.jsonl", "report.json")):
            raise FileExistsError(f"日报目录已存在生成产物，不能直接覆盖：{directory}")
        directory.mkdir(parents=True, exist_ok=True)
        priority_sessions = frozenset(sid.strip() for sid in priority_session_ids if sid and sid.strip())
        cleaned_preferences = preferences.strip()
        excerpts = make_excerpts(snapshot)
        batches = make_batches(excerpts, batch_chars=self.batch_chars)
        if priority_sessions:
            batches.sort(key=lambda b: 0 if b[0].message.session_id in priority_sessions else 1)
        inventory = {
            "revision": snapshot.revision, "after_revision": snapshot.after_revision,
            "messages": [item.to_dict() for item in excerpts],
        }
        self.completed.clear()
        self.reused_stages.clear()
        if resume:
            # 真实HTTP520发生在最后综合阶段；显式续跑只重用同一快照、同一输入的成功批次。
            previous = json.loads((directory / "inventory.json").read_text(encoding="utf-8"))
            previous_normalized = (
                {"revision": previous.get("revision"), "after_revision": previous.get("after_revision"),
                 "messages": previous.get("messages")}
                if isinstance(previous, dict) else None
            )
            if previous_normalized != inventory:
                raise ValueError("日报数据快照已经变化，不能把旧批次混入新输入；请重新生成")
            requests: dict[str, str] = {}
            trace_path = directory / "trace.jsonl"
            if trace_path.is_file():
                for line in trace_path.read_text(encoding="utf-8").splitlines():
                    entry = json.loads(line)
                    if entry["event"] == "request" and entry.get("attempt", 1) == 1:
                        requests[entry["stage"]] = entry["prompt"]
                    elif entry["event"] == "response" and entry["stage"].startswith("batch-"):
                        observation = entry.get("observation")
                        if observation is not None and observation.get("finish_reason") == "length":
                            raise ValueError("旧阶段输出已达到长度上限，不能将截断响应作为成功批次重用")
                        self.completed[entry["stage"]] = (requests[entry["stage"]], entry["content"])
        else:
            (directory / "inventory.json").write_text(json.dumps(inventory, ensure_ascii=False), encoding="utf-8")
        candidates: list[dict[str, Any]] = []
        source_map = {item.handle: item for item in excerpts}
        single_batch = len(batches) == 1
        total_steps = len(batches) + (1 if len(batches) > 1 else 0)
        window_end = local_time(snapshot.end_timestamp)
        if batches:
            _emit({
                "phase": "batch", "completed": 0, "total": total_steps,
                "batch_index": 0, "batch_count": len(batches), "group": None,
                "reused_batches": 0, "message": f"已完成分批（共 {len(batches)} 批），准备开始阅读…",
            })
        for index, batch in enumerate(batches):
            session_id = batch[0].message.session_id
            group_name = batch[0].message.session_display
            logger.info("日报阅读 %s/%s：%s，%s 个正文片段", index + 1, len(batches), group_name, len(batch))
            _emit({
                "phase": "batch", "completed": index, "total": total_steps,
                "batch_index": index + 1, "batch_count": len(batches), "group": group_name,
                "reused_batches": len(self.reused_stages),
                "message": f"正在阅读第 {index + 1}/{len(batches)} 批：{group_name}",
            })
            prompt = build_batch_prompt(
                group_name=group_name, batch_index=index, single_batch=single_batch,
                window_end=window_end, batch_text=_render_batch_text(batch),
                is_priority=session_id in priority_sessions,
                preferences=cleaned_preferences,
            )
            def _on_batch_retry(
                retry_idx: int, total_retries: int, delay: float, reason: str,
                *, idx: int = index, grp: str = group_name,
            ) -> None:
                _emit({
                    "phase": "batch", "completed": idx, "total": total_steps,
                    "batch_index": idx + 1, "batch_count": len(batches), "group": grp,
                    "reused_batches": len(self.reused_stages),
                    "message": f"第 {idx + 1}/{len(batches)} 批上游临时波动（{reason}），{int(round(delay))} 秒后重试（{retry_idx}/{total_retries}）…",
                })

            candidates.extend(await self._complete(prompt, {item.handle: item for item in batch},
                                                   directory, stage=f"batch-{index + 1}",
                                                   use_reasoning=single_batch, on_retry=_on_batch_retry))
            _emit({
                "phase": "batch", "completed": index + 1, "total": total_steps,
                "batch_index": index + 1, "batch_count": len(batches), "group": group_name,
                "reused_batches": len(self.reused_stages),
                "message": f"已完成第 {index + 1}/{len(batches)} 批：{group_name}",
            })
        items = candidates
        if len(batches) > 1 and candidates:
            logger.info("日报综合：合并 %s 批的 %s 个候选主题", len(batches), len(candidates))
            _emit({
                "phase": "synthesis", "completed": len(batches), "total": total_steps,
                "batch_index": len(batches), "batch_count": len(batches), "group": None,
                "reused_batches": len(self.reused_stages), "candidate_count": len(candidates),
                "message": f"全部分批完成，正在综合整理 {len(candidates)} 个候选话题…",
            })

            def _on_synth_retry(retry_idx: int, total_retries: int, delay: float, reason: str) -> None:
                _emit({
                    "phase": "synthesis", "completed": len(batches), "total": total_steps,
                    "batch_index": len(batches), "batch_count": len(batches), "group": None,
                    "reused_batches": len(self.reused_stages), "candidate_count": len(candidates),
                    "message": f"综合整理上游临时波动（{reason}），{int(round(delay))} 秒后重试（{retry_idx}/{total_retries}）…",
                })

            items = await self.synthesize_candidates(
                candidates, source_map, directory,
                priority_sessions=priority_sessions, preferences=cleaned_preferences,
                on_retry=_on_synth_retry,
            )
        items = _sort_digest_items(items, source_map, priority_sessions)
        _emit({
            "phase": "finalizing", "completed": total_steps, "total": total_steps,
            "batch_index": len(batches), "batch_count": len(batches), "group": None,
            "reused_batches": len(self.reused_stages),
            "message": "正文已生成，正在排版落盘…",
        })
        referenced_handles = dict.fromkeys(source["id"] for item in items for source in item["sources"])
        referenced_sessions = {source_map[handle].message.session_id for handle in referenced_handles}
        report = {
            "run_id": run_id, "revision": snapshot.revision,
            "window_start": local_time(snapshot.start_timestamp), "window_end": window_end,
            "root_message_count": snapshot.root_count, "text_excerpt_count": len(excerpts),
            "group_count": len({item.message.session_id for item in excerpts if not item.context_only}),
            "batch_count": len(batches), "missing_forward_paths": list(snapshot.missing_forward_paths),
            "priority_session_ids": sorted(priority_sessions & referenced_sessions), "items": items,
            "sources": {handle: source_map[handle].to_dict() for handle in referenced_handles},
        }
        (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    async def synthesize_candidates(
        self, candidates: list[dict[str, Any]], source_map: dict[str, DigestExcerpt], directory: Path,
        *, priority_sessions: frozenset[str] = frozenset(), preferences: str = "",
        on_retry: Callable[[int, int, float, str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """综合已核验候选与对应原文；正式生成和人工改版使用相同的编辑契约。"""

        references: dict[str, dict[str, str]] = {}
        numbered_candidates = []
        for candidate in candidates:
            numbered_sources = []
            for reference in candidate["sources"]:
                reference_id = f"r{len(references) + 1}"
                references[reference_id] = reference
                numbered_sources.append({"ref": reference_id, **reference})
            origin = source_map[candidate["sources"][0]["id"]].message
            numbered_candidates.append({
                **candidate, "group": origin.session_display, "session_id": origin.session_id,
                "group_tier": "priority" if origin.session_id in priority_sessions else "normal",
                "sources": numbered_sources,
            })
        candidate_handles = dict.fromkeys(ref["id"] for cand in candidates for ref in cand["sources"])
        candidate_excerpts = []
        for handle in candidate_handles:
            excerpt = source_map[handle]
            compact_excerpt: dict[str, object] = {
                "id": excerpt.handle, "group": excerpt.message.session_display,
                "time": local_time(excerpt.message.timestamp)[:16], "sender": excerpt.speaker_display, "text": excerpt.text,
            }
            if excerpt.context_only:
                compact_excerpt["context_only"] = True
            candidate_excerpts.append(compact_excerpt)
        prompt = build_synthesis_prompt(
            numbered_candidates=numbered_candidates, candidate_excerpts=candidate_excerpts,
            preferences=preferences,
        )
        return await self._complete(prompt, source_map, directory, stage="synthesis",
                                    references=references, use_reasoning=True, on_retry=on_retry)

    async def _complete(self, prompt: str, sources: dict[str, DigestExcerpt],
                        directory: Path, *, stage: str,
                        references: dict[str, dict[str, str]] | None = None,
                        use_reasoning: bool = False,
                        on_retry: Callable[[int, int, float, str], None] | None = None) -> list[dict[str, Any]]:
        """请求前先落输入，响应先落原文再解析；仅在校验失败时带原因纠错重试一次。"""

        trace = directory / "trace.jsonl"
        if stage in self.completed:
            previous_prompt, content = self.completed[stage]
            if previous_prompt != prompt:
                raise ValueError(f"日报阶段输入已经变化，不能重用旧输出：{stage}")
            # 仅重用重新校验通过的历史响应（兼容旧版 Trace）；先前校验失败的批次落入下方重新请求。
            try:
                items = parse_items(content, sources)
            except ValueError:
                pass
            else:
                self.reused_stages.add(stage)
                with trace.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({"stage": stage, "event": "reused_completed_stage"}) + "\n")
                return items
        current_prompt = prompt
        for attempt in (1, 2):
            request_entry: dict[str, Any] = {"stage": stage, "event": "request", "prompt": current_prompt}
            if attempt > 1:
                request_entry["attempt"] = attempt
            with trace.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(request_entry, ensure_ascii=False) + "\n")
            callback = self.synthesis_completion if (use_reasoning or attempt > 1) else self.completion
            result = None
            for transient_try in range(len(self.retry_delays) + 1):
                try:
                    result = await invoke_completion(callback, current_prompt)
                    break
                except CompletionProviderError as exc:
                    can_retry = transient_try < len(self.retry_delays) and is_retryable_provider_error(exc)
                    delay = (retry_after_seconds(exc) or self.retry_delays[transient_try]) if can_retry else None
                    observation = exc.completion_observation
                    err_entry: dict[str, Any] = {
                        "stage": stage, "event": "provider_error", "error": str(exc),
                        "observation": None if observation is None else asdict(observation),
                    }
                    if can_retry and delay is not None:
                        err_entry["retry"] = transient_try + 1
                        err_entry["retry_delay_seconds"] = delay
                    with trace.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(err_entry, ensure_ascii=False) + "\n")
                    if not can_retry or delay is None:
                        raise
                    logger.warning(
                        "日报阶段 %s 上游临时错误（%s），%.1fs 后第 %s/%s 次重试",
                        stage, exc, delay, transient_try + 1, len(self.retry_delays),
                    )
                    if on_retry is not None:
                        on_retry(transient_try + 1, len(self.retry_delays), delay, str(exc))
                    if delay > 0:
                        await asyncio.sleep(delay)
            assert result is not None
            response_entry: dict[str, Any] = {
                "stage": stage, "event": "response", "content": result.content,
                "observation": None if result.observation is None else asdict(result.observation),
            }
            if attempt > 1:
                response_entry["attempt"] = attempt
            with trace.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(response_entry, ensure_ascii=False) + "\n")
            if result.observation is not None and result.observation.finish_reason == "length":
                raise ValueError(f"日报模型输出达到长度上限：{stage}")
            try:
                parsed = (parse_items(result.content, sources) if references is None
                          else parse_synthesis(result.content, sources, references))
            except ValueError as exc:
                if attempt == 2:
                    raise
                logger.warning("日报阶段 %s 首次校验失败（%s），带错误原因重试一次", stage, exc)
                # 复用原 prompt 前缀以保持 Provider Prompt Cache 命中，仅在尾部追加纠错提示。
                current_prompt = (
                    f"{prompt}\n\n[校验失败重试] 上一次输出未通过校验：{exc}。"
                    "请仅修正该问题并重新输出完整合法 JSON，确保所有引用编号有效、quote 为对应原文连续子串；"
                    "普通条目不跨群混用（跨群同类清单须显式设置 merged=true）。"
                )
            else:
                with trace.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({"stage": stage, "event": "stage_verified"}) + "\n")
                return parsed
        raise AssertionError("unreachable")
