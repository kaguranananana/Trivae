"""长期记忆子系统行为测试：切段过滤、代码安检门、群隔离存储、回滚与过期。"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import ExecutionScope
from trivae.capabilities.search_memory import (
    SearchMemoryInput,
    default_memory_database_path,
    with_memory_capability,
)
from trivae.interfaces.cli import main as cli_main
from trivae.memory.contracts import DistillConfig, MemoryOperation
from trivae.memory.distiller import MemoryDistiller, validate_memory_proposal
from trivae.memory.episodes import cap_episodes, segment_episodes
from trivae.memory.readonly import ensure_separate_memory_database
from trivae.memory.store import SQLiteMemoryStore
from trivae.query.completion import CompletionObservation, CompletionResult
from trivae.query.contracts import QueryRequest
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter
from trivae.retrieval.hybrid import HybridQuery, HybridRetrieval, recency_multiplier
from trivae.retrieval.structured import InvalidRetrievalQuery, MessageProjection


def _msg(
    idx: int,
    text: str,
    *,
    session_id: str = "qq:100",
    sender: str = "u1",
    ts_ms: int = 1_796_900_000_000,
    reply_to: str | None = None,
    recalled: bool = False,
    system: bool = False,
) -> MessageProjection:
    return MessageProjection(
        internal_message_id=f"int_{idx}",
        session_id=session_id,
        source_message_id=f"src_{idx}",
        sender_user_id=sender,
        sender_platform_id=sender,
        sender_uin=None,
        sender_name=f"User {sender}",
        timestamp=ts_ms,
        seq=idx,
        message_type="text",
        normalized_content=text,
        reply_to_source_message_id=reply_to,
        recalled=recalled,
        system=system,
        session_display="测试技术群",
    )


def test_segment_episodes_filters_noise_and_respects_cost_cap() -> None:
    base = 1_796_900_000_000  # 2026-12-10 UTC+8
    # 第一段：纯表情和短闲聊，应被直接丢弃
    noise = [
        _msg(1, "[图片]", sender="u1", ts_ms=base),
        _msg(2, "哈哈哈", sender="u2", ts_ms=base + 10_000),
        _msg(3, "666", sender="u1", ts_ms=base + 20_000),
        _msg(4, "确实", sender="u2", ts_ms=base + 30_000),
        _msg(5, "[表情]", sender="u3", ts_ms=base + 40_000),
    ]
    # 第二段：有效技术排错讨论（间隔 30 分钟后开始）
    ep1_base = base + 30 * 60_000
    ep1 = [
        _msg(10, "最近在 4090 上部署 SGLang 0.4.2 跑长上下文老是爆显存，大家遇到过吗？", sender="u1", ts_ms=ep1_base),
        _msg(11, "遇到了，0.4.2 的 radix cache 在高并发下有显存泄露问题。", sender="u2", ts_ms=ep1_base + 60_000, reply_to="src_10"),
        _msg(12, "升级到 0.4.3 并且把 mem-fraction-static 降到 0.85 就稳了。", sender="u2", ts_ms=ep1_base + 120_000),
        _msg(13, "亲测升到 0.4.3 以后连续跑了两天没再 OOM，参考 https://github.com/sgl-project/sglang", sender="u3", ts_ms=ep1_base + 180_000),
        _msg(14, "感谢，刚按这个参数改完，显存占用立刻降下来了，记录一下。", sender="u1", ts_ms=ep1_base + 240_000),
    ]
    # 第三段：另一场较短的有效讨论（再隔 40 分钟）
    ep2_base = ep1_base + 40 * 60_000
    ep2 = [
        _msg(20, "SQLite 做单机 Agent 记忆存储够不够用，需要单独上向量数据库吗？", sender="u1", ts_ms=ep2_base),
        _msg(21, "几万条记忆卡片 SQLite 配合 FTS5 毫秒级，根本不需要额外维护图库。", sender="u2", ts_ms=ep2_base + 60_000),
        _msg(22, "同意，而且同库单事务可以保证记忆卡片和原始消息引用完全一致。", sender="u3", ts_ms=ep2_base + 120_000),
        _msg(23, "如果以后并发涨百倍再考虑迁 Postgres 和 pgvector，单机阶段别过度设计。", sender="u2", ts_ms=ep2_base + 180_000),
        _msg(24, "明白，那我们就先直接复用现有的 SQLite 底座来做记忆表和索引。", sender="u1", ts_ms=ep2_base + 240_000),
    ]

    candidates = segment_episodes("qq:100", "测试技术群", tuple(noise + ep1 + ep2))
    assert len(candidates) == 2
    assert candidates[0].messages[0].internal_message_id == "int_10"
    assert candidates[1].messages[0].internal_message_id == "int_20"

    # 成本保险丝只留 1 段时，挑出分数更高的那段（带回复链与 URL 的 ep1）
    capped = cap_episodes(candidates, max_episodes=1)
    assert len(capped) == 1
    assert capped[0].episode_id == candidates[0].episode_id


def test_validate_memory_proposal_enforces_grounding_scope_and_privacy() -> None:
    cfg = DistillConfig()
    m1 = _msg(1, "测试内容1", ts_ms=1_796_860_800_000)  # 2026-12-10 UTC+8
    m2 = _msg(2, "测试内容2", ts_ms=1_796_947_200_000)  # 2026-12-11 UTC+8
    handles = {"m1": m1, "m2": m2}

    # 1. 合法 create：as_of 必须按引用消息最新日期自动生成
    ok = validate_memory_proposal(
        {
            "action": "create",
            "kind": "dynamic",
            "source_ids": ["m1", "m2"],
            "title": "SGLang 0.4.2 显存泄露修复方案",
            "conclusion": "升级至 0.4.3 并调低静态显存占比可解决 4090 OOM。",
            "points": ["0.4.2 在高并发长上下文存在显存泄露", "升级到 0.4.3 后实测稳定"],
            "discussion": None,
            "may_expire": False,  # dynamic 强制覆盖为 True
            "change": "新增显存泄露修复经验",
        },
        session_id="qq:100",
        handle_to_message=handles,
        shown_entry_ids=set(),
        config=cfg,
    )
    assert ok.operation is not None
    assert ok.operation.as_of == "2026-12-11"
    assert ok.operation.may_expire is True
    assert ok.operation.ttl_days == 21
    assert ok.operation.source_message_ids == ("int_1", "int_2")

    # 2. 编造不存在的 source_ids 必须拒收
    bad_src = validate_memory_proposal(
        {
            "action": "create",
            "kind": "practice",
            "source_ids": ["m99"],
            "title": "测试标题",
            "conclusion": "测试结论",
            "points": ["要点1"],
            "change": "新增",
        },
        session_id="qq:100",
        handle_to_message=handles,
        shown_entry_ids=set(),
        config=cfg,
    )
    assert bad_src.operation is None
    assert bad_src.rejected_reason == "unknown_source_handle:m99"

    # 3. 跨群或未展示的 target_entry_id 必须拒收
    bad_target = validate_memory_proposal(
        {
            "action": "supersede",
            "target_entry_id": "mem_other_group",
            "kind": "practice",
            "source_ids": ["m1"],
            "title": "测试标题",
            "conclusion": "测试结论",
            "points": ["要点1"],
            "change": "替代",
        },
        session_id="qq:100",
        handle_to_message=handles,
        shown_entry_ids={"mem_allowed"},
        config=cfg,
    )
    assert bad_target.operation is None
    assert bad_target.rejected_reason == "unknown_target_entry:mem_other_group"

    # 4. 单条原消息不允许新建 practice/dynamic/discussion，但允许 glossary
    single_practice = validate_memory_proposal(
        {
            "action": "create",
            "kind": "practice",
            "source_ids": ["m1"],
            "title": "单条转发新闻",
            "conclusion": "单条消息不应沉淀为经验卡片。",
            "points": ["要点1"],
            "change": "新增",
        },
        session_id="qq:100",
        handle_to_message=handles,
        shown_entry_ids=set(),
        config=cfg,
    )
    assert single_practice.operation is None
    assert single_practice.rejected_reason == "insufficient_source_messages"

    single_glossary = validate_memory_proposal(
        {
            "action": "create",
            "kind": "glossary",
            "source_ids": ["m1"],
            "title": "哈基米指代 Gemini",
            "conclusion": "群内黑话哈基米通常指 Gemini 模型。",
            "points": ["常见于模型对比讨论"],
        },
        session_id="qq:100",
        handle_to_message=handles,
        shown_entry_ids=set(),
        config=cfg,
    )
    assert single_glossary.operation is not None
    assert single_glossary.operation.ttl_days is None
    assert single_glossary.operation.change_summary == "新增：哈基米指代 Gemini"

    # 5. 隐私与泄露拦截（含中文紧贴书写绕过回归：@小明、中文贴密钥、URL 后接中文标点与手机号）
    for bad_text, expected_err in [
        ("群友1 说这个方法很有效", "speaker_label_leak"),
        ("把 sk-1234567890abcdef1234 填进去", "secret_leak"),
        ("密钥为sk-1234567890abcdef1234请保密", "secret_leak"),
        ("联系手机号 13812345678 咨询", "phone_leak"),
        ("https://example.org，手机号13812345678", "phone_leak"),
        ("请联系@小明确认", "at_mention_leak"),
        ("加 QQ号 123456789 沟通", "qq_number_leak"),
        ("联系 test@example.com 获取", "email_leak"),
    ]:
        leaked = validate_memory_proposal(
            {
                "action": "create",
                "kind": "practice",
                "source_ids": ["m1", "m2"],
                "title": "隐私测试",
                "conclusion": bad_text,
                "points": ["要点1"],
                "change": "新增",
            },
            session_id="qq:100",
            handle_to_message=handles,
            shown_entry_ids=set(),
            config=cfg,
        )
        assert leaked.operation is None
        assert leaked.rejected_reason == expected_err

    # 6. 跨群来源消息必须被安检门拒收
    foreign_msg = _msg(3, "跨群消息", session_id="qq:999")
    cross = validate_memory_proposal(
        {
            "action": "create",
            "kind": "glossary",
            "source_ids": ["m3"],
            "title": "跨群注入",
            "conclusion": "不应写入 qq:100。",
            "points": ["要点1"],
        },
        session_id="qq:100",
        handle_to_message={"m3": foreign_msg},
        shown_entry_ids=set(),
        config=cfg,
    )
    assert cross.operation is None
    assert cross.rejected_reason == "cross_session_source_message"


def test_store_lifecycle_isolation_rollback_and_aggressive_expiry(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite3"
    with SQLiteMemoryStore(db) as store:
        # 群 A 创建一条 dynamic（21天）与一条 glossary（不过期）
        created_ids = store.apply_operations(
            (
                MemoryOperation(
                    action="create",
                    session_id="qq:A",
                    kind="dynamic",
                    title="DeepSeek 缓存前缀配置",
                    conclusion="静态系统提示词放前面可提升缓存命中率。",
                    points=("不要在系统提示词开头放动态时间戳",),
                    discussion=None,
                    as_of="2026-11-01",
                    may_expire=True,
                    ttl_days=21,
                    source_message_ids=("int_1",),
                    change_summary="初始创建",
                ),
                MemoryOperation(
                    action="create",
                    session_id="qq:A",
                    kind="glossary",
                    title="小奶龙群黑话",
                    conclusion="群里说副校长指开源群助教夹夹。",
                    points=("开源地址为 qqbot 仓库",),
                    discussion=None,
                    as_of="2026-11-01",
                    may_expire=False,
                    ttl_days=None,
                    source_message_ids=("int_2",),
                    change_summary="新增黑话",
                ),
            ),
            now_iso="2026-11-01T12:00:00+08:00",
        )
        dyn_id, gloss_id = created_ids

        # 严格群隔离：群 B 搜不到群 A 的卡片
        assert len(store.search_active("qq:A", "缓存前缀")) == 1
        assert len(store.search_active("qq:B", "缓存前缀")) == 0

        # update 合并来源并推进 as_of
        store.apply_operations(
            (
                MemoryOperation(
                    action="update",
                    target_entry_id=dyn_id,
                    session_id="qq:A",
                    kind="dynamic",
                    title="DeepSeek 缓存前缀配置",
                    conclusion="静态系统提示词放前面，动态预算放尾部可稳定缓存。",
                    points=("不要在系统提示词开头放动态时间戳", "收尾轮保留 tools 定义"),
                    discussion=None,
                    as_of="2026-11-10",
                    may_expire=True,
                    ttl_days=21,
                    source_message_ids=("int_3",),
                    change_summary="补充收尾轮缓存细节",
                ),
            ),
            now_iso="2026-11-10T12:00:00+08:00",
        )
        updated = store.get_entry(dyn_id)
        assert updated is not None
        assert updated.as_of == "2026-11-10"
        assert updated.source_message_ids == ("int_1", "int_3")

        # supersede：新卡片生效，旧卡片标记 superseded 并从 FTS 退场
        new_ids = store.apply_operations(
            (
                MemoryOperation(
                    action="supersede",
                    target_entry_id=dyn_id,
                    session_id="qq:A",
                    kind="dynamic",
                    title="新版缓存策略",
                    conclusion="新版 SDK 原生支持前缀标记，无需手工拼装。",
                    points=("2026-12 起生效",),
                    discussion=None,
                    as_of="2026-12-01",
                    may_expire=True,
                    ttl_days=21,
                    source_message_ids=("int_4",),
                    change_summary="新版推翻旧方案",
                ),
            ),
            now_iso="2026-12-01T12:00:00+08:00",
        )
        new_id = new_ids[0]
        old_entry = store.get_entry(dyn_id)
        assert old_entry is not None and old_entry.status == "superseded" and old_entry.superseded_by == new_id
        assert [e.entry_id for e in store.search_active("qq:A", "缓存")] == [new_id]

        # 回滚替代卡新建记录与跨越 supersede 回滚旧卡历史 update 修订均应被拒绝
        import pytest

        new_create_rev = next(r for r in store.list_revisions(entry_id=new_id) if r.action == "create")
        with pytest.raises(ValueError, match="roll back supersede"):
            store.rollback_revision(new_create_rev.revision_id)

        old_update_rev = next(r for r in store.list_revisions(entry_id=dyn_id) if r.action == "update")
        with pytest.raises(ValueError, match="superseded by"):
            store.rollback_revision(old_update_rev.revision_id)
        assert [e.entry_id for e in store.search_active("qq:A", "缓存")] == [new_id]

        # 回滚旧卡片的 supersede revision：原子恢复旧卡并归档替代卡，避免新旧双活
        revs = store.list_revisions(entry_id=dyn_id)
        supersede_rev = next(r for r in revs if r.action == "supersede")
        restored = store.rollback_revision(supersede_rev.revision_id)
        assert restored is not None and restored.status == "active" and restored.superseded_by is None
        assert store.get_entry(new_id).status == "archived"  # type: ignore[union-attr]
        assert [e.entry_id for e in store.search_active("qq:A", "缓存")] == [dyn_id]

        # 再次替代并对替代卡追加更新后，再回滚旧卡 supersede 必须报错阻断冲突
        rep2_id = store.apply_operations(
            (
                MemoryOperation(
                    action="supersede",
                    target_entry_id=dyn_id,
                    session_id="qq:A",
                    kind="dynamic",
                    title="第三版缓存策略",
                    conclusion="第三版结论。",
                    points=("要点",),
                    discussion=None,
                    as_of="2026-12-05",
                    may_expire=True,
                    ttl_days=21,
                    source_message_ids=("int_5",),
                    change_summary="再次替代",
                ),
            ),
            now_iso="2026-12-05T12:00:00+08:00",
        )[0]
        store.apply_operations(
            (
                MemoryOperation(
                    action="update",
                    target_entry_id=rep2_id,
                    session_id="qq:A",
                    kind="dynamic",
                    title="第三版缓存策略",
                    conclusion="第三版补充结论。",
                    points=("要点", "补充"),
                    discussion=None,
                    as_of="2026-12-06",
                    may_expire=True,
                    ttl_days=21,
                    source_message_ids=("int_6",),
                    change_summary="补充",
                ),
            ),
            now_iso="2026-12-06T12:00:00+08:00",
        )
        sup2_rev = next(r for r in store.list_revisions(entry_id=dyn_id) if r.action == "supersede")
        with pytest.raises(ValueError, match="subsequent revisions"):
            store.rollback_revision(sup2_rev.revision_id)

        # 草稿模式下的 create / update / supersede 均不得改写或下架现有 active 卡片
        before_active = [e.entry_id for e in store.list_entries(session_id="qq:A", status="active")]
        store.apply_operations(
            (
                MemoryOperation(
                    action="create",
                    session_id="qq:A",
                    kind="practice",
                    title="草稿新建",
                    conclusion="不应直接上线。",
                    points=("要点",),
                    discussion=None,
                    as_of="2026-12-10",
                    may_expire=False,
                    ttl_days=60,
                    source_message_ids=("int_7", "int_8"),
                    change_summary="草稿新建",
                ),
                MemoryOperation(
                    action="update",
                    target_entry_id=rep2_id,
                    session_id="qq:A",
                    kind="dynamic",
                    title="草稿修改标题",
                    conclusion="草稿修改不应覆盖线上。",
                    points=("草稿要点",),
                    discussion=None,
                    as_of="2026-12-10",
                    may_expire=True,
                    ttl_days=21,
                    source_message_ids=("int_9",),
                    change_summary="草稿更新",
                ),
                MemoryOperation(
                    action="supersede",
                    target_entry_id=rep2_id,
                    session_id="qq:A",
                    kind="dynamic",
                    title="草稿替代",
                    conclusion="草稿替代不应下架线上。",
                    points=("草稿替代要点",),
                    discussion=None,
                    as_of="2026-12-10",
                    may_expire=True,
                    ttl_days=21,
                    source_message_ids=("int_10",),
                    change_summary="草稿替代",
                ),
            ),
            initial_status="draft",
            now_iso="2026-12-10T12:00:00+08:00",
        )
        assert [e.entry_id for e in store.list_entries(session_id="qq:A", status="active")] == before_active
        assert store.get_entry(rep2_id).title == "第三版缓存策略"  # type: ignore[union-attr]
        assert len(store.search_active("qq:A", "草稿修改")) == 0

        # 激进按天过期：到 2026-12-30 时，as_of=2026-12-06 (24天>21天) 过期，glossary 永久存活
        expired_count = store.expire_stale_entries(today=date(2026, 12, 30))
        assert expired_count == 1
        assert store.get_entry(rep2_id).status == "expired"  # type: ignore[union-attr]
        assert store.get_entry(gloss_id).status == "active"  # type: ignore[union-attr]


def test_distiller_end_to_end_and_cli_commands(tmp_path: Path) -> None:
    import pytest

    db = tmp_path / "memory.sqlite3"
    canonical = tmp_path / "canonical.sqlite3"
    canonical.write_bytes(b"")
    symlink_mem = tmp_path / "link.sqlite3"
    symlink_mem.symlink_to(canonical)
    with pytest.raises(ValueError, match="separate path"):
        ensure_separate_memory_database(canonical, canonical)
    with pytest.raises(ValueError, match="separate path|same file"):
        ensure_separate_memory_database(canonical, symlink_mem)

    base = 1_796_900_000_000
    # 跨群消息传给 segment_episodes 必须立即报错
    with pytest.raises(ValueError, match="cross-session"):
        segment_episodes("qq:200", "开发群", (_msg(1, "错误群消息", session_id="qq:100"),))

    messages = tuple(
        _msg(
            i,
            f"讨论技术选型第 {i} 条：SQLite 和 Postgres 在单机部署下的对比经验说明。",
            session_id="qq:200",
            sender=f"u{i % 2}",
            ts_ms=base + i * 30_000,
        )
        for i in range(1, 7)
    )
    episodes = segment_episodes("qq:200", "开发群", messages)
    assert len(episodes) == 1

    async def fake_completion(_prompt: str) -> CompletionResult:
        payload = {
            "results": [
                {
                    "action": "create",
                    "kind": "discussion",
                    "source_ids": ["m1", "m2"],
                    "title": "单机阶段数据库选型对比",
                    "conclusion": "单机阶段优先 SQLite，多节点高并发再迁 Postgres。",
                    "points": ["SQLite 零运维且单事务一致", "Postgres 适合多机扩展"],
                    "discussion": {
                        "sides": [
                            {"label": "SQLite 派", "reasons": ["部署简单", "万级记忆毫秒查询"]},
                            {"label": "Postgres 派", "reasons": ["多节点写并发更强"]},
                        ],
                        "consensus": "单机先用 SQLite，并发上去再迁移。",
                    },
                    "may_expire": False,
                    "change": "沉淀选型共识",
                }
            ]
        }
        return CompletionResult(
            content=json.dumps(payload, ensure_ascii=False),
            observation=CompletionObservation(usage={"input_tokens": 500, "output_tokens": 120}),
        )

    # dry-run 不得创建记忆库文件
    dry_db = tmp_path / "never-created.memory.sqlite3"
    dry_summary = asyncio.run(
        MemoryDistiller(fake_completion).distill_episodes(
            None,
            session_id="qq:200",
            start_timestamp=base,
            end_timestamp=base + 600_000,
            scanned_messages=len(messages),
            episodes=episodes,
            dry_run=True,
            readonly_memory_db=dry_db,
        )
    )
    assert dry_summary.created == 1
    assert not dry_db.exists()

    with SQLiteMemoryStore(db) as store:
        # 蒸馏接口也必须在调用模型前拦截 session_id 不一致的 episode
        with pytest.raises(ValueError, match="episode session mismatch"):
            asyncio.run(
                MemoryDistiller(fake_completion).distill_episodes(
                    store,
                    session_id="qq:999",
                    start_timestamp=base,
                    end_timestamp=base + 600_000,
                    scanned_messages=len(messages),
                    episodes=episodes,
                )
            )
        summary = asyncio.run(
            MemoryDistiller(fake_completion).distill_episodes(
                store,
                session_id="qq:200",
                start_timestamp=base,
                end_timestamp=base + 600_000,
                scanned_messages=len(messages),
                episodes=episodes,
            )
        )
        assert summary.created == 1
        assert summary.rejected == 0
        assert summary.input_tokens == 500
        assert summary.output_tokens == 120

    # CLI list / expire 检查（--database 与 --memory-database 指向同文件时必须报错）
    with pytest.raises(ValueError, match="separate path"):
        cli_main(["memory", "list", "--database", str(canonical), "--memory-database", str(canonical)])
    assert cli_main(["memory", "list", "--database", str(canonical), "--memory-database", str(db), "--session-id", "qq:200"]) == 0
    assert cli_main(["memory", "expire", "--database", str(canonical), "--memory-database", str(db), "--today", "2026-12-15"]) == 0


def test_hybrid_recency_decay_prioritizes_fresh_and_disables_on_explicit_window(tmp_path: Path) -> None:
    import pytest

    from tests.test_ingestion import make_message, write_export

    # 校验数学衰减曲线与非法参数拒收
    assert recency_multiplier(0.0, half_life_days=14.0) == 1.0
    assert abs(recency_multiplier(14.0, half_life_days=14.0) - 0.625) < 1e-6
    assert recency_multiplier(90.0, half_life_days=14.0) < 0.27
    with pytest.raises(InvalidRetrievalQuery):
        HybridQuery(query="test", recency_half_life_days=0)

    raw = tmp_path / "raw"
    raw.mkdir()
    old_ts = 1_790_000_000_000
    fresh_ts = old_ts + 45 * 86_400_000  # 45 天后
    messages = [
        # 旧消息重复词更多，在纯 BM25 下可能略占优势
        make_message("old-hit", 1, old_ts, "sglang 部署 sglang 显存配置 sglang 方案"),
        make_message("fresh-hit", 2, fresh_ts, "最新实测 sglang 部署显存配置方案"),
    ]
    write_export(raw, "recency(300).json", messages, chat_name="时效测试群", peer_uid=None, version="5.5.64")
    with create_application(tmp_path / "messages.sqlite3") as app:
        app.import_directory(raw)
        app.rebuild_lexical_index()
        hybrid = HybridRetrieval(app.lexical_retrieval, app.semantic_retrieval)

        # 未指定时间窗：14 天按天衰减生效，45 天后的新消息排第 1
        fresh_first = hybrid.search(HybridQuery(query="sglang 显存配置", keyword="sglang", session_ids=("qq:300",), limit=5))
        assert fresh_first.hits[0].message.internal_message_id == "qq:300:fresh-hit"
        assert fresh_first.metadata.details.get("recency_half_life_days") == 14.0

        # 显式指定历史时间窗：自动关闭时间衰减，保持原始词法相关性排序
        explicit_window = hybrid.search(
            HybridQuery(
                query="sglang 显存配置",
                keyword="sglang",
                session_ids=("qq:300",),
                start_timestamp=old_ts - 1000,
                end_timestamp=fresh_ts + 1000,
                limit=5,
            )
        )
        assert "recency_half_life_days" not in explicit_window.metadata.details
        assert explicit_window.hits[0].message.internal_message_id == "qq:300:old-hit"


def test_search_memory_tool_integration_scope_isolation_and_citation_finalization(tmp_path: Path) -> None:
    from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

    from tests.test_ingestion import make_message, write_export

    raw = tmp_path / "raw"
    raw.mkdir()
    write_export(
        raw,
        "mem(100).json",
        [make_message("m1", 1, 1_796_900_000_000, "群里讨论哈基米指代 Gemini 模型")],
        chat_name="黑话群",
        peer_uid=None,
        version="5.5.64",
    )
    db_path = tmp_path / "messages.sqlite3"
    mem_path = default_memory_database_path(db_path)

    # 1. 无记忆库时：默认工具面不自动暴露 search_memory，保持既有契约
    scripted_no_mem = ScriptedModel([ModelStep(output=[assistant_message("无记忆库测试。")])])
    with create_application(db_path, agent_runtime=OpenAIAgentsRuntimeAdapter(model=scripted_no_mem)) as app:
        app.import_directory(raw)
        app.rebuild_lexical_index()
        env = app.invoke_tool("search_memory", SearchMemoryInput(query="哈基米"), ExecutionScope(allowed_session_ids=("qq:100",)))
        assert env.status == "ok"
        assert env.data is not None and env.data.memory_available is False  # type: ignore[union-attr]

    # 2. 写入两条不同群的记忆卡片后，Application 自动开放 search_memory 并严格群隔离
    with SQLiteMemoryStore(mem_path) as store:
        store.apply_operations(
            (
                MemoryOperation(
                    action="create",
                    session_id="qq:100",
                    kind="glossary",
                    title="哈基米指代 Gemini",
                    conclusion="群内黑话哈基米指 Gemini 模型。",
                    points=("常在模型对比时使用",),
                    discussion=None,
                    as_of="2026-12-10",
                    may_expire=False,
                    ttl_days=None,
                    source_message_ids=("qq:100:m1",),
                    change_summary="新增黑话",
                ),
                MemoryOperation(
                    action="create",
                    session_id="qq:999",
                    kind="glossary",
                    title="私有群秘密黑话",
                    conclusion="不能泄露给 qq:100 的私有内容。",
                    points=("跨群隔离测试",),
                    discussion=None,
                    as_of="2026-12-10",
                    may_expire=False,
                    ttl_days=None,
                    source_message_ids=("qq:999:m1",),
                    change_summary="隔离测试",
                ),
            )
        )

    scripted_with_mem = ScriptedModel(
        [
            ModelStep(output=[function_call("search_memory", {"query": "哈基米"}, call_id="mem_call_1")]),
            ModelStep(output=[assistant_message("群里的黑话「哈基米」通常指 Gemini 模型 [s1-1]。")]),
        ]
    )
    runtime = OpenAIAgentsRuntimeAdapter(model=scripted_with_mem)
    with create_application(db_path, agent_runtime=runtime) as app:
        runtime.capability_registry = app.capability_registry
        # 越权请求跨群 session_id 必须返回 SCOPE_VIOLATION 错误
        denied = app.invoke_tool(
            "search_memory",
            SearchMemoryInput(query="私有", session_ids=("qq:999",)),
            ExecutionScope(allowed_session_ids=("qq:100",)),
        )
        assert denied.status == "error"
        assert denied.error is not None and denied.error.code == "SCOPE_VIOLATION"

        # 受限时间范围下必须禁用 search_memory（避免绕过时间边界）
        bounded_scope = ExecutionScope(
            allowed_session_ids=("qq:100",),
            start_timestamp=1_796_000_000_000,
            end_timestamp=1_796_500_000_000,
        )
        bounded_req = with_memory_capability(QueryRequest("历史问题", bounded_scope), app.capability_registry)
        assert "search_memory" not in bounded_req.available_capabilities
        time_denied = app.invoke_tool("search_memory", SearchMemoryInput(query="哈基米"), bounded_scope)
        assert time_denied.status == "error"
        assert time_denied.error is not None and time_denied.error.code == "SCOPE_VIOLATION"

        result = asyncio.run(
            app.query(QueryRequest("群里说的哈基米是什么？", ExecutionScope(allowed_session_ids=("qq:100",))))
        )
        assert result.execution_status == "completed"
        assert result.finalization_status == "valid"
        assert result.answer_artifact is not None
        assert "Gemini" in result.answer_artifact.answer_text
        assert len(result.answer_artifact.citation_bindings) == 1


def test_admin_memory_routes_readonly_lifecycle_and_auth(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from tests.test_ingestion import make_message, write_export
    from trivae.interfaces.web.server import create_web_app

    raw = tmp_path / "raw"
    raw.mkdir()
    write_export(
        raw,
        "group(100).json",
        [make_message("m1", 1, 1_796_900_000_000, "测试原消息")],
        chat_name="研发测试群",
        peer_uid=None,
        version="5.5.64",
    )
    db_path = tmp_path / "messages.sqlite3"
    mem_path = default_memory_database_path(db_path)
    headers = {"Authorization": "Bearer secret-admin"}

    with create_application(db_path) as app, TestClient(create_web_app(app, admin_password="secret-admin")) as client:
        app.import_directory(raw)

        # 未鉴权必须返回 401
        assert client.get("/api/admin/memory/entries").status_code == 401

        # 未初始化时只读返回 initialized=False，且绝不创建记忆库文件
        uninit = client.get("/api/admin/memory/entries", headers=headers)
        assert uninit.status_code == 200
        assert uninit.json()["initialized"] is False
        assert not mem_path.exists()
        assert client.post("/api/admin/memory/expire", headers=headers).json() == {"initialized": False, "expired": 0}
        assert not mem_path.exists()

        # 初始化两条卡片（一条过期 dynamic、一条 draft）
        with SQLiteMemoryStore(mem_path) as store:
            stale_id, draft_id = store.apply_operations(
                (
                    MemoryOperation(
                        action="create",
                        session_id="qq:100",
                        kind="dynamic",
                        title="旧版本模型实测",
                        conclusion="较早前的实测结论。",
                        points=("要点1",),
                        discussion=None,
                        as_of="2026-01-01",
                        may_expire=True,
                        ttl_days=21,
                        source_message_ids=("qq:100:m1",),
                        change_summary="初始创建",
                    ),
                    MemoryOperation(
                        action="create",
                        session_id="qq:100",
                        kind="glossary",
                        title="草稿黑话",
                        conclusion="待审核发布的黑话。",
                        points=("要点1",),
                        discussion=None,
                        as_of="2026-12-10",
                        may_expire=False,
                        ttl_days=None,
                        source_message_ids=("qq:100:m1",),
                        change_summary="草稿创建",
                    ),
                ),
                initial_status="active",
            )
            store.set_entry_status(draft_id, "archived")

        listed = client.get("/api/admin/memory/entries?session_id=qq:100&query=模型", headers=headers).json()
        assert listed["initialized"] is True
        assert [i["entry_id"] for i in listed["items"]] == [stale_id]
        assert listed["items"][0]["session_name"] == "研发测试群"

        # 清理过期卡片：stale_id 应自动变为 expired
        expired_res = client.post("/api/admin/memory/expire", headers=headers).json()
        assert expired_res == {"initialized": True, "expired": 1}

        # 查看详情并回滚 expire 变更，卡片恢复 active
        detail = client.get(f"/api/admin/memory/entries/{stale_id}", headers=headers).json()
        assert detail["entry"]["status"] == "expired"
        expire_rev = next(r["revision_id"] for r in detail["revisions"] if r["action"] == "expire")
        rb = client.post(f"/api/admin/memory/revisions/{expire_rev}/rollback", headers=headers)
        assert rb.status_code == 200
        assert rb.json()["entry"]["status"] == "active"

        # 后台发布重新启用 archived 卡片
        pub = client.post(f"/api/admin/memory/entries/{draft_id}/status", headers=headers, json={"status": "active"})
        assert pub.status_code == 200
        assert pub.json()["entry"]["status"] == "active"

        # 真实 total 计数不因 limit 截断而失真
        limited = client.get("/api/admin/memory/entries?limit=1", headers=headers).json()
        assert len(limited["items"]) == 1
        assert limited["total"] == 2

        # 真正的 create 草稿允许直接发布；draft_update / draft_supersede 草稿与已被替代卡片严禁直接切换状态
        with SQLiteMemoryStore(mem_path) as store:
            true_draft_id = store.apply_operations(
                (
                    MemoryOperation(
                        action="create", session_id="qq:100", kind="glossary", title="独立草稿黑话",
                        conclusion="独立草稿可发布。", points=("要点",), discussion=None,
                        as_of="2026-12-11", may_expire=False, ttl_days=None,
                        source_message_ids=("qq:100:m1",), change_summary="独立草稿",
                    ),
                ),
                initial_status="draft",
            )[0]
            draft_sup_id = store.apply_operations(
                (
                    MemoryOperation(
                        action="supersede", target_entry_id=stale_id, session_id="qq:100", kind="dynamic",
                        title="草稿替代新版本", conclusion="不能作为独立新卡直接发布。", points=("要点",),
                        discussion=None, as_of="2026-12-12", may_expire=True, ttl_days=21,
                        source_message_ids=("qq:100:m1",), change_summary="草稿替代",
                    ),
                ),
                initial_status="draft",
            )[0]
            # 正式替代 stale_id，验证替代后的旧卡不能先归档再发布绕过保护
            store.apply_operations(
                (
                    MemoryOperation(
                        action="supersede", target_entry_id=stale_id, session_id="qq:100", kind="dynamic",
                        title="正式替代版本", conclusion="新版覆盖旧版。", points=("要点",),
                        discussion=None, as_of="2026-12-13", may_expire=True, ttl_days=21,
                        source_message_ids=("qq:100:m1",), change_summary="正式替代",
                    ),
                ),
                initial_status="active",
            )

        assert client.post(f"/api/admin/memory/entries/{true_draft_id}/status", headers=headers, json={"status": "active"}).status_code == 200
        assert client.post(f"/api/admin/memory/entries/{draft_sup_id}/status", headers=headers, json={"status": "active"}).status_code == 400
        # 即使先把带目标的草稿归档，再次发布也必须被拒绝（防止归档再发布绕过）
        assert client.post(f"/api/admin/memory/entries/{draft_sup_id}/status", headers=headers, json={"status": "archived"}).status_code == 200
        assert client.post(f"/api/admin/memory/entries/{draft_sup_id}/status", headers=headers, json={"status": "active"}).status_code == 400
        assert client.post(f"/api/admin/memory/entries/{stale_id}/status", headers=headers, json={"status": "archived"}).status_code == 400
        assert client.post(f"/api/admin/memory/entries/{stale_id}/status", headers=headers, json={"status": "active"}).status_code == 400


def test_distill_all_group_policy_private_exclusion_lock_and_dual_connection(tmp_path: Path, monkeypatch: object) -> None:
    import pytest

    from tests.test_ingestion import make_message, write_export
    from trivae.config.runtime_control import default_control_database_path
    from trivae.config.runtime_control_store import RuntimeControlStore
    from trivae.interfaces.memory_cli import _discover_active_sessions, _memory_lock

    raw = tmp_path / "raw"
    raw.mkdir()
    now_ts = 1_796_900_000_000
    write_export(raw, "g1(100).json", [make_message("m1", 1, now_ts, "群100消息")], chat_name="群100", peer_uid=None, version="5.5.64")
    write_export(raw, "g2(200).json", [make_message("m2", 1, now_ts, "群200消息")], chat_name="群200", peer_uid=None, version="5.5.64")
    write_export(raw, "dm(300).json", [make_message("m3", 1, now_ts, "私聊消息")], chat_name="私聊", peer_uid=None, version="5.5.64")

    db_path = tmp_path / "messages.sqlite3"
    with create_application(db_path) as app:
        app.import_directory(raw)
        app.store.connection.execute("UPDATE chat_sessions SET chat_type = 'private' WHERE session_id = 'qq:300'")
        app.store.connection.commit()

    # 1. 无显式控制策略时：只返回 group 会话，排除 private 私聊
    monkeypatch.delenv("TRIVAE_ONEBOT_GROUP_IDS", raising=False)  # type: ignore[attr-defined]
    sessions = _discover_active_sessions(db_path, start_ts=now_ts - 1000, end_ts=now_ts + 1000)
    assert set(sessions) == {"qq:100", "qq:200"}

    # 2. 后台明确关闭全部群采集后，必须返回空元组，绝不回退扫全部群
    control = RuntimeControlStore(default_control_database_path(db_path))
    try:
        control.update_config({"onebot": {"groups": {"100": {"ingest_enabled": False}, "200": {"ingest_enabled": False}}}}, validate_models=False)
    finally:
        control.close()
    assert _discover_active_sessions(db_path, start_ts=now_ts - 1000, end_ts=now_ts + 1000) == ()

    # 3. 启动名单 + 后台覆盖：启动含 100,200，后台关闭 100 → 只蒸馏 200
    monkeypatch.setenv("TRIVAE_ONEBOT_GROUP_IDS", "100,200")  # type: ignore[attr-defined]
    control2 = RuntimeControlStore(default_control_database_path(db_path))
    try:
        control2.update_config({"onebot": {"groups": {"100": {"ingest_enabled": False}, "200": {"ingest_enabled": None}}}}, validate_models=False)
    finally:
        control2.close()
    assert _discover_active_sessions(db_path, start_ts=now_ts - 1000, end_ts=now_ts + 1000) == ("qq:200",)

    # 4. 并发文件锁互斥与双连接 BEGIN IMMEDIATE 一致性
    mem_path = tmp_path / "messages.memory.sqlite3"
    with _memory_lock(mem_path):
        with pytest.raises(RuntimeError, match="正在运行"):
            with _memory_lock(mem_path):
                pass

    with SQLiteMemoryStore(mem_path) as store_a, SQLiteMemoryStore(mem_path) as store_b:
        import sqlite3

        a_id = store_a.apply_operations(
            (
                MemoryOperation(
                    action="create", session_id="qq:100", kind="dynamic", title="并发卡片",
                    conclusion="初版", points=("p1",), discussion=None, as_of="2026-12-10",
                    may_expire=True, ttl_days=21, source_message_ids=("qq:100:m1",), change_summary="初版",
                ),
            )
        )[0]
        # 验证真正重叠写事务互斥：连接 A 持有 BEGIN IMMEDIATE 写锁期间，连接 B 无法抢先写入
        store_b.connection.execute("PRAGMA busy_timeout = 50")
        with store_a._write_tx():
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                store_b.set_entry_status(a_id, "archived")
        store_b.connection.execute("PRAGMA busy_timeout = 5000")

        # 连接 A 替代卡片后，连接 B 的写事务内立即观测到 superseded 状态并拒绝归档覆盖
        store_a.apply_operations(
            (
                MemoryOperation(
                    action="supersede", target_entry_id=a_id, session_id="qq:100", kind="dynamic", title="并发替代版",
                    conclusion="新版", points=("p2",), discussion=None, as_of="2026-12-11",
                    may_expire=True, ttl_days=21, source_message_ids=("qq:100:m1",), change_summary="替代",
                ),
            )
        )
        with pytest.raises(ValueError, match="superseded"):
            store_b.set_entry_status(a_id, "archived")


