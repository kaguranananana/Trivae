"""日报主链路回归：真实导入、增量覆盖、原文引用和邮件交付水位。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

import trivae.bootstrap.digest as bootstrap
from tests.test_ingestion import make_message, write_export
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_digest import SQLiteDigestState, read_digest_snapshot
from trivae.digest.contracts import TIMEZONE
from trivae.digest.generator import DigestGenerator, make_batches, make_excerpts, parse_items, parse_synthesis
from trivae.digest.mail import MailSettings, send_digest_mail
from trivae.digest.render import render_digest
from trivae.interfaces.cli import main
from trivae.query.completion import CompletionObservation, CompletionProviderError, CompletionResult


def _import(database: Path, directory: Path, messages: list[dict], *, group: str = "12345", name: str = "技术群") -> None:
    """始终走真实 QQ Parser 和 SharedImporter，使修订及回复身份与产品一致。"""

    path = write_export(directory, f"群聊({group}).json", messages, chat_name=name, peer_uid=group, version="0.1.0")
    with SQLiteCanonicalStore(database) as store:
        summary = SharedImporter(store).import_paths((path,))
        assert not summary.has_errors


def _item(handle: str, quote: str) -> dict:
    """表达编辑层必要字段，不预设分数或每种方向的固定条数。"""

    return {"category": "practice", "title": "具体的实战经验", "summary": "部署方式有适用条件。",
            "why_it_matters": "可以结合实际项目判断。", "action": "阅读原始讨论。",
            "sources": [{"id": handle, "quote": quote}]}


def test_incremental_snapshot_keeps_late_messages_and_old_reply_parent(tmp_path: Path) -> None:
    """发言时间早于昨日截止的迟到消息也进入新一期，旧父消息只标作上下文。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("old", 1, 1000, "原来的部署方案")])
    previous = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    _import(database, tmp_path, [make_message("late", 2, 500, "迟到但有价值的经验"),
                                 make_message("reply", 3, 3000, "这个方案有条件", reply_to="old")])
    snapshot = read_digest_snapshot(database, start_timestamp=2000, end_timestamp=4000,
                                    after_revision=previous.revision)
    assert snapshot.root_count == 2
    assert {message.source_message_id for message in snapshot.messages} == {"old", "late", "reply"}
    excerpts = make_excerpts(snapshot)
    assert [item.message.source_message_id for item in excerpts if item.context_only] == ["old"]
    assert "这个方案有条件" in "\n".join(item.text for item in excerpts)


def test_forward_enrichment_enters_next_digest_without_new_canonical_root(tmp_path: Path) -> None:
    """原来未展开的转发补齐时，沿现有修订日志重新读到完整内部正文。"""

    database = tmp_path / "chat.sqlite3"
    root = make_message("forward", 1, 1000, "预览不能当正文", message_type="forward")
    root["content"]["elements"] = [{"type": "forward", "data": {"messages": []}}]
    _import(database, tmp_path, [root])
    old = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    assert old.missing_forward_paths
    root["content"]["elements"][0]["data"]["messages"] = [make_message("inside", 2, 900, "补齐的实战说明")]
    _import(database, tmp_path, [root])
    snapshot = read_digest_snapshot(database, start_timestamp=2000, end_timestamp=3000, after_revision=old.revision)
    assert snapshot.root_count == 1
    assert not snapshot.missing_forward_paths
    assert [item.text for item in make_excerpts(snapshot)] == ["补齐的实战说明"]


def test_long_text_is_fully_partitioned_and_batches_preserve_all_excerpts(tmp_path: Path) -> None:
    """长消息尾部及高消息量必须实际进入输入，不能只统计为已读取。"""

    database = tmp_path / "chat.sqlite3"
    text = "技术细节" * 8000 + "最后才提到关键限制"
    _import(database, tmp_path, [make_message("long", 1, 1000, text)])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    excerpts = make_excerpts(snapshot)
    assert "".join(item.text for item in excerpts) == text
    batches = make_batches(excerpts, batch_chars=16000)
    assert len(batches) >= 3
    assert [item.handle for batch in batches for item in batch] == [item.handle for item in excerpts]
    assert "最后才提到关键限制" in batches[-1][-1].text


@pytest.mark.parametrize("kind", ["unknown_source", "invented_quote", "bad_json"])
def test_generator_exposes_invalid_model_output_and_keeps_raw_trace(tmp_path: Path, kind: str) -> None:
    """错误先落真实响应，再显式失败，不修JSON、不编来源、不生成假空日报。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "真实原文")])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    response = "not json" if kind == "bad_json" else json.dumps({"items": [
        _item("missing" if kind == "unknown_source" else "m1", "不存在的摘录" if kind == "invented_quote" else "真实原文")
    ]}, ensure_ascii=False)
    directory = tmp_path / "report"
    with pytest.raises(ValueError):
        asyncio.run(DigestGenerator(lambda prompt: response).generate(snapshot, directory, run_id="test"))
    assert json.loads((directory / "trace.jsonl").read_text().splitlines()[-1])["content"] == response
    assert not (directory / "report.json").exists()


def test_grouped_digest_preserves_discussion_and_prioritizes_related_links(tmp_path: Path) -> None:
    """分群阅读和综合保留具体原文；群名和相关链接靠前，引用默认收起且不夹带无关网址。"""

    from html.parser import HTMLParser

    class DigestMarkup(HTMLParser):
        """检查原始发言确实位于默认关闭的展开区域，而非仅换了一个标题。"""

        def __init__(self) -> None:
            super().__init__()
            self.details_count = 0
            self.in_details = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "details":
                assert "open" not in dict(attrs)
                self.details_count += 1
                self.in_details = True
            if tag == "blockquote":
                assert self.in_details

        def handle_endtag(self, tag: str) -> None:
            if tag == "details":
                self.in_details = False

    database = tmp_path / "chat.sqlite3"
    link_quote = "支持使用 https://example.com/project?a=1&b=2"
    original = link_quote + "\n实际参数是单进程，每次处理两百条。\n其他话题 https://example.com/unrelated"
    _import(database, tmp_path, [make_message("one", 1, 1000, original),
                                 make_message("reply", 2, 1200, "暂时不推荐 <script>bad()</script>", reply_to="one")])
    _import(database, tmp_path, [make_message("two", 1, 1500, "另一群讨论了面试复盘")],
            group="67890", name="另一个群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    responses = iter([
        {"items": [{**_item("m1", link_quote), "sources": [
            {"id": "m1", "quote": link_quote}, {"id": "m2", "quote": "暂时不推荐"}]}]},
        {"items": [{**_item("m3", "面试复盘"), "title": "面试复盘的讨论"}]},
        {"items": [{**_item("m1", link_quote),
                    "summary": "项目用来处理消息。支持使用，但也有暂时不推荐的不同意见 <script>bad()</script>。"
                               "\n\n实际参数是单进程，每次处理两百条。仍需按具体条件判断。",
                    "sources": ["r1", "r2"]},
                   {**_item("m3", "面试复盘"), "title": "面试复盘的讨论", "sources": ["r3"]}]},
    ])
    calls: list[str] = []

    def complete(prompt: str) -> str:
        """只替代模型边界，其余读取、引用校验及渲染均使用产品实现。"""

        calls.append(prompt)
        if len(calls) == 3:
            # 关键参数不在候选摘要或摘录里，最终综合必须真的收到对应原文及群身份。
            material = json.loads(prompt.rsplit("\n", 1)[-1])
            assert material["source_excerpts"][0]["text"] == original
            assert material["items"][0]["group"] == "技术群"
            assert material["items"][0]["session_id"] != material["items"][1]["session_id"]
        return json.dumps(next(responses), ensure_ascii=False)

    report = asyncio.run(DigestGenerator(complete).generate(snapshot, tmp_path / "report", run_id="test"))
    assert len(calls) == 3 and report["group_count"] == 2 and report["batch_count"] == 2
    assert "暂时不推荐" in calls[0]
    subject, text, document = render_digest(report)
    assert "2 个话题" in subject
    assert "支持使用" in text and "暂时不推荐" in text
    assert "每次处理两百条" in text
    assert "<script>" not in document and "&lt;script&gt;" in document
    assert "href='https://example.com/project?a=1&amp;b=2'" in document
    assert "href='https://example.com/unrelated'" not in document
    assert document.index("群聊：技术群") < document.index("具体的实战经验")
    assert document.index("相关资源链接") < document.index("项目用来处理消息") < document.index("展开原始发言")
    assert document.index("群聊：另一个群") < document.index("面试复盘的讨论")
    assert "来源：" not in text
    markup = DigestMarkup()
    markup.feed(document)
    assert markup.details_count == 2
    for item in report["items"]:
        for reference in item["sources"]:
            assert reference["quote"] in report["sources"][reference["id"]]["text"]


def test_synthesis_rejects_mixing_sources_from_different_groups(tmp_path: Path) -> None:
    """一个群的标题不能笼罩另一群的观点；同题跨群材料也必须分别整理。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "支持这个方案")])
    _import(database, tmp_path, [make_message("two", 2, 1500, "反对这个方案")], group="67890", name="另一个群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}
    references = {"r1": {"id": "m1", "quote": "支持这个方案"}, "r2": {"id": "m2", "quote": "反对这个方案"}}
    response = json.dumps({"items": [{**_item("m1", "支持这个方案"), "sources": ["r1", "r2"]}]})
    with pytest.raises(ValueError, match="混合了不同群"):
        parse_synthesis(response, sources, references)


def test_resource_url_stops_before_chinese_text_following_domain(tmp_path: Path) -> None:
    """真实样稿里‘网址这是我的’被识别成中文域名；资源链接应保留网址本身。"""

    database = tmp_path / "chat.sqlite3"
    original = "https://vreport.tri4t.xyz这是我的"
    _import(database, tmp_path, [make_message("one", 1, 1000, original)])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    report = asyncio.run(DigestGenerator(lambda prompt: json.dumps({"items": [_item("m1", original)]})).generate(
        snapshot, tmp_path / "report", run_id="url"))
    _, text, document = render_digest(report)
    assert "href='https://vreport.tri4t.xyz'" in document
    assert "href='https://vreport.tri4t.xyz这是我的'" not in document
    assert "- https://vreport.tri4t.xyz\n" in text
    assert report["items"][0]["sources"][0]["quote"] == original


def test_empty_digest_makes_no_model_request(tmp_path: Path) -> None:
    """空的真实时间窗有明确结果，不消耗模型也不声称全群没有有用内容。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    complete = Mock(side_effect=AssertionError("empty window must not call model"))
    report = asyncio.run(DigestGenerator(complete).generate(snapshot, tmp_path / "report", run_id="test"))
    assert report["items"] == [] and report["batch_count"] == 0
    assert "没有新增" in render_digest(report)[1]


def test_old_context_cannot_be_the_only_source_for_a_new_item(tmp_path: Path) -> None:
    """前情用于理解回复，不能单独把旧内容重新包装为今日发现。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("old", 1, 1000, "旧方案"),
                                 make_message("new", 2, 3000, "有新进展", reply_to="old")])
    snapshot = read_digest_snapshot(database, start_timestamp=2000, end_timestamp=4000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}
    old = next(item for item in sources.values() if item.context_only)
    with pytest.raises(ValueError, match="只有旧上下文"):
        parse_items(json.dumps({"items": [_item(old.handle, "旧方案")]}, ensure_ascii=False), sources)


def test_failed_mail_keeps_checkpoint_and_explicit_resend_reuses_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实生成产物经历拒收、显式再发、重复调用，水位只随成功邮件推进。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "真实原文")])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    directory = tmp_path / "report"
    report = asyncio.run(DigestGenerator(lambda prompt: json.dumps({"items": [_item("m1", "真实原文")]})).generate(
        snapshot, directory, run_id="one"))
    state = SQLiteDigestState(tmp_path / "digest.sqlite3")
    state.create("one", "2026-10-24", 0, 2000, directory, "2026-10-24T22:33:00+08:00")
    state.update("one", "ready", revision=report["revision"])
    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    sender = Mock(side_effect=RuntimeError("server refused"))
    monkeypatch.setattr(bootstrap, "send_digest_mail", sender)
    try:
        with pytest.raises(RuntimeError, match="server refused"):
            bootstrap.deliver_report(state, "one", settings)
        assert state.last_sent() is None and state.get("one")["status"] == "send_failed"
        assert (directory / "mail-error.log").exists()
        sender.side_effect, sender.return_value = None, "<accepted@example.com>"
        assert bootstrap.deliver_report(state, "one", settings)["status"] == "sent"
        assert state.last_sent()["through_revision"] == snapshot.revision
        assert bootstrap.deliver_report(state, "one", settings)["status"] == "already_sent"
        assert sender.call_count == 2
    finally:
        state.close()


def test_smtp_sends_alternative_bodies_and_does_not_expose_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """校验 MIME 与 SMTP 实际调用，发送必须使用明确的收发件人和 TLS。"""

    import trivae.digest.mail as mail

    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    connection.send_message.return_value = {}
    smtp = Mock(return_value=connection)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", smtp)
    result = send_digest_mail(settings, subject="晚报", text="完整正文", document="<p>完整正文</p>")
    assert result.startswith("<") and "private" not in repr(settings)
    connection.login.assert_called_once_with("user", "private")
    message = connection.send_message.call_args.args[0]
    assert message["To"] == "to@example.com" and message.is_multipart()
    assert {part.get_content_type() for part in message.iter_parts()} == {"text/plain", "text/html"}
    assert connection.send_message.call_args.kwargs["to_addrs"] == ["to@example.com"]
    assert smtp.call_args.args == ("smtp.example.com", 465)


@pytest.mark.parametrize("stage", ["connect", "data"])
def test_daily_run_recovers_dns_failure_without_regenerating_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    """复现10月25日SMTP连接前DNS失败：下一次触发应复用产物投递，不永久阻塞。"""

    import socket

    import trivae.digest.mail as mail

    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 27, 22, 30, tzinfo=TIMEZONE)
    _import(database, tmp_path, [make_message("one", 1, int(now.timestamp() * 1000) - 1000, "真实经验")])
    generated = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
        """实际生成和落盘，只替代模型响应。"""

        generated.append(run_id)
        snapshot = read_digest_snapshot(database, start_timestamp=start, end_timestamp=end, after_revision=after_revision)
        return await DigestGenerator(lambda prompt: json.dumps({"items": [_item("m1", "真实经验")]})).generate(
            snapshot, directory, run_id=run_id)

    monkeypatch.setattr(bootstrap, "generate_report", generate)
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    connection.send_message.side_effect = ConnectionResetError("connection reset during DATA")
    smtp = (Mock(side_effect=socket.gaierror(8, "nodename nor servname provided")) if stage == "connect"
            else Mock(return_value=connection))
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", smtp)
    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    state_path = tmp_path / "digest.sqlite3"
    with pytest.raises((OSError, RuntimeError)):
        asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now))
    state = SQLiteDigestState(state_path)
    try:
        assert state.latest()["status"] == ("send_not_submitted" if stage == "connect" else "send_failed")
        assert state.last_sent() is None
    finally:
        state.close()
    if stage == "data":
        # DATA期间中断无法判断服务端是否已接受；后续触发必须停在待确认状态。
        with pytest.raises(RuntimeError, match="待确认"):
            asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now))
        assert len(generated) == 1 and connection.send_message.call_count == 1
        return
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    connection.send_message.return_value = {}
    smtp.side_effect, smtp.return_value = None, connection
    result = asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now))
    assert result["status"] == "sent" and len(generated) == 1
    connection.send_message.assert_called_once()


def test_model_and_render_preserve_real_speakers_with_mention_pills(tmp_path: Path) -> None:
    """编辑输入与展示保留真实发言人昵称并高亮已核验 `@昵称`，同时不误伤普通邮箱。"""

    database = tmp_path / "chat.sqlite3"
    first = make_message("one", 1, 1000, "教程入口 https://example.com/guide")
    second = make_message("two", 2, 1500, "用教程完成了部署", sender_uid="another")
    first["sender"].update(name="张三&A", nickname="张三&A")
    second["sender"].update(name="Bob", nickname="Bob", uin="10002")
    _import(database, tmp_path, [first, second])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    calls = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return json.dumps({"items": [{**_item("m1", "https://example.com/guide"),
                                     "summary": "@张三&A 推荐了部署教程，@Bob 按教程完成了部署（联系 mail@Bob.com 不应高亮）。",
                                     "sources": [{"id": "m1", "quote": "https://example.com/guide"},
                                                 {"id": "m2", "quote": "用教程完成了部署"}]}]}, ensure_ascii=False)

    report = asyncio.run(DigestGenerator(complete).generate(snapshot, tmp_path / "report", run_id="speakers"))
    assert "张三&A" in calls[0] and "Bob" in calls[0]
    assert report["sources"]["m1"]["sender"] == "张三&A"
    assert report["sources"]["m2"]["sender"] == "Bob"
    _, text, document = render_digest(report)
    assert "@张三&A" in text and "@Bob" in text
    assert "@张三&amp;A</span>" in document
    assert "@Bob</span>" in document
    assert "mail@Bob.com" in document and "mail<span" not in document


def test_digest_speaker_boundaries_code_exclusion_rename_and_missing_name(tmp_path: Path) -> None:
    """右边界拦截前缀撞名、跳过代码片段，且同用户改名与缺昵称在输入与渲染间保持一致。"""

    from trivae.digest.render import _format_text_with_speakers, _paragraphs

    formatted = _format_text_with_speakers(
        "@Alice_dev 和 @张三丰 和 `@Alice` 和 ```\n@张三\n``` 与 @Alice.com，真实：@Alice、@张三 分享。",
        ["Alice", "张三"],
    )
    assert formatted.count("<span ") == 2
    assert "@Alice</span>、@张三" not in formatted  # both are wrapped separately
    assert "@Alice</span>" in formatted and "@张三</span>" in formatted
    assert "@Alice_dev" in formatted and "@张三丰" in formatted and "`@Alice`" in formatted

    # Fenced code block containing blank lines (\n\n) must NOT highlight @Alice inside code
    fenced_summary = "```python\nimport functools\n\n@Alice\ndef example(): pass\n```\n\n@Alice 分享"
    rendered_paragraphs = _paragraphs(fenced_summary, ["Alice"])
    assert rendered_paragraphs.count("<span ") == 1
    assert "@Alice</span> 分享" in rendered_paragraphs

    database = tmp_path / "rename.sqlite3"
    m1 = make_message("r1", 1, 1000, "早上的话题", sender_uid="u-same")
    m2 = make_message("r2", 2, 2000, "改名后分享 https://example.com/tool", sender_uid="u-same")
    m3 = make_message("r3", 3, 3000, "匿名用户补充步骤", sender_uid="u-noname")
    m1["sender"].update(name="小明", nickname="小明", uin="20001")
    m2["sender"].update(name="明哥", nickname="明哥", uin="20001")
    m3["sender"].update(name="", nickname="", uin="20002")
    _import(database, tmp_path, [m1, m2, m3])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=4000)
    prompts: list[str] = []

    def complete(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps({"items": [{
            **_item("m2", "https://example.com/tool"),
            "summary": "@明哥 分享了工具，并有补充步骤。",
            "sources": [
                {"id": "m2", "quote": "https://example.com/tool"},
                {"id": "m3", "quote": "匿名用户补充步骤"},
            ],
        }]}, ensure_ascii=False)

    report = asyncio.run(DigestGenerator(complete).generate(snapshot, tmp_path / "out", run_id="rename"))
    # m2 uses renamed name "明哥" (not stale "小明"), and m3 never leaks internal sender_user_id
    assert "明哥" in prompts[0]
    assert "u-noname" not in prompts[0]
    assert "未知发言人" in prompts[0]
    assert report["sources"]["m2"]["sender"] == "明哥"
    assert report["sources"]["m3"]["sender"] == "未知发言人"
    _, _, html_doc = render_digest(report)
    assert "@明哥</span>" in html_doc
    assert "u-noname" not in html_doc


def test_catch_up_preserves_real_cutoff_and_leaves_today_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """补发昨天的日报按真实当前数据生成，不占今天晚间的发送名额。"""

    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 27, 12, tzinfo=TIMEZONE)
    _import(database, tmp_path, [make_message("one", 1, int(now.timestamp()*1000)-1000, "可复用经验")])
    snapshots = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
        snapshot = read_digest_snapshot(database, start_timestamp=start, end_timestamp=end, after_revision=after_revision)
        snapshots.append(snapshot)
        excerpt = make_excerpts(snapshot)[0]
        return await DigestGenerator(lambda prompt: json.dumps({"items": [_item(excerpt.handle, excerpt.text)]})).generate(
            snapshot, directory, run_id=run_id)

    monkeypatch.setattr(bootstrap, "generate_report", generate)
    sender = Mock(return_value="<accepted@example.com>")
    monkeypatch.setattr(bootstrap, "send_digest_mail", sender)
    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    state_path = tmp_path / "digest.sqlite3"
    yesterday = (now - timedelta(days=1)).date()
    result = asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings,
                                                    now=now, delivery_day=yesterday))
    saved = json.loads((Path(result["report_directory"]) / "report.json").read_text())
    assert saved["delivery_day"] == "2026-10-26" and saved["window_end"] == now.isoformat()
    assert sender.call_args.kwargs["subject"].startswith("【补发】")
    _import(database, tmp_path, [make_message("late", 2, int(now.timestamp()*1000), "后续新经验")])
    result = asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings,
                                                    now=now+timedelta(hours=10)))
    assert result["status"] == "sent" and sender.call_count == 2
    assert [item.source_message_id for item in snapshots[-1].messages] == ["late"]


@pytest.mark.parametrize("resume_failure", [False, True])
def test_cli_resume_preserves_failed_catch_up_delivery_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume_failure: bool,
) -> None:
    """真实补发被模型中断后，显式续跑仍按原日报日期寄送。"""

    import trivae.interfaces.digest_cli as command

    database = tmp_path / "chat.sqlite3"
    state_path = tmp_path / "digest.sqlite3"
    now = datetime(2026, 10, 27, 12, tzinfo=TIMEZONE)
    _import(database, tmp_path, [make_message("one", 1, int(now.timestamp()*1000)-1000, "具体项目经验")])
    resumed_flags = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None, resume: bool = False) -> dict:
        snapshot = read_digest_snapshot(database, start_timestamp=start, end_timestamp=end, after_revision=after_revision)
        resumed_flags.append(resume)
        excerpt = make_excerpts(snapshot)[0]
        if not resume:
            completion = Mock(side_effect=RuntimeError("observed model quota exhausted"))
        elif resume_failure:
            completion = Mock(side_effect=ConnectionError("observed TLS connection interrupted"))
        else:
            completion = Mock(return_value=json.dumps({"items": [_item(excerpt.handle, excerpt.text)]}))
        return await DigestGenerator(completion).generate(snapshot, directory, run_id=run_id, resume=resume)

    monkeypatch.setattr(bootstrap, "generate_report", generate)
    monkeypatch.setattr(command, "generate_report", generate)
    sender = Mock(return_value="<accepted@example.com>")
    monkeypatch.setattr(bootstrap, "send_digest_mail", sender)
    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    monkeypatch.setattr(command.MailSettings, "from_environment", staticmethod(lambda: settings))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="observed model quota exhausted"):
        asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings,
                                                now=now, delivery_day=(now-timedelta(days=1)).date()))
    state = SQLiteDigestState(state_path)
    failed = state.latest()
    assert failed is not None and failed["status"] == "generation_failed"
    state.close()
    arguments = ["digest", "resume", "--database", str(database), "--state-database", str(state_path),
                 "--run-id", failed["run_id"]]
    if resume_failure:
        with pytest.raises(ConnectionError, match="observed TLS connection interrupted"):
            main(arguments)
        state = SQLiteDigestState(state_path)
        saved_run = state.get(failed["run_id"])
        assert saved_run["status"] == "generation_failed"
        assert saved_run["last_error"] == "ConnectionError: observed TLS connection interrupted"
        assert state.last_sent() is None and sender.call_count == 0
        state.close()
        return
    assert main(arguments) == 0
    saved = json.loads((Path(failed["report_directory"]) / "report.json").read_text())
    assert saved["delivery_day"] == "2026-10-26" and saved["window_end"] == now.isoformat()
    assert sender.call_count == 1 and sender.call_args.kwargs["subject"].startswith("【补发】")
    assert "2026-10-26" in sender.call_args.kwargs["subject"] and resumed_flags == [False, True]
    state = SQLiteDigestState(state_path)
    assert state.get(failed["run_id"])["status"] == "sent"
    assert state.latest(now.date().isoformat()) is None
    state.close()
    assert main(arguments) == 0 and sender.call_count == 1 and resumed_flags == [False, True]


def test_daily_run_sends_once_and_next_day_picks_up_late_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """串起正式生成与交付，每日重复触发不发第二封，下一天读取未交付变更。"""

    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 24, 22, 33, tzinfo=TIMEZONE)
    stamp = int((now - timedelta(hours=2)).timestamp() * 1000)
    _import(database, tmp_path, [make_message("one", 1, stamp, "真实原文")])
    snapshots = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
        """只把模型换成可重复返回值，增量读取与落盘均走正式实现。"""

        snapshot = read_digest_snapshot(database, start_timestamp=start, end_timestamp=end, after_revision=after_revision)
        snapshots.append(snapshot)
        return await DigestGenerator(lambda prompt: '{"items":[]}').generate(snapshot, directory, run_id=run_id)

    monkeypatch.setattr(bootstrap, "generate_report", generate)
    sender = Mock(return_value="<accepted@example.com>")
    monkeypatch.setattr(bootstrap, "send_digest_mail", sender)
    state_path = tmp_path / "digest.sqlite3"
    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    assert asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now))["status"] == "sent"
    _import(database, tmp_path, [make_message("late", 2, stamp - 100000, "迟到新消息")])
    assert asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now))["status"] == "already_sent"
    assert sender.call_count == 1
    asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now + timedelta(days=1)))
    assert sender.call_count == 2
    assert [message.source_message_id for message in snapshots[-1].messages] == ["late"]


def test_cli_status_is_readonly_before_first_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """状态检查不能创建数据库、生成报告或调用模型。"""

    database = tmp_path / "missing.sqlite3"
    assert main(["digest", "status", "--database", str(database)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "not_initialized"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("hour,exit_code,expected", [(22, 0, 1), (10, 0, 0), (22, 75, 0), (22, 1, 0)])
def test_only_successful_evening_import_dispatches_independent_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hour: int, exit_code: int, expected: int,
) -> None:
    """上午、失败或尚在写入时不发日报，晚间成功才启动独立服务。"""

    import trivae.interfaces.import_once_cli as command

    class Clock(datetime):
        """固定北京时间，不依赖测试机器的当前时刻。"""

        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2026, 10, 24, hour, 33, tzinfo=TIMEZONE)

    report = Mock(exit_code=exit_code)
    report.to_dict.return_value = {"status": "completed" if exit_code == 0 else "failed"}
    monkeypatch.setattr(command, "run_import_once", Mock(return_value=report))
    monkeypatch.setattr(command, "datetime", Clock)
    dispatcher = Mock()
    monkeypatch.setattr(command.subprocess, "run", dispatcher)
    assert main(["import-once", "--database", str(tmp_path / "chat.sqlite3"),
                 "--digest-label", "com.trivae.test-digest"]) == exit_code
    assert dispatcher.call_count == expected
    if expected:
        assert dispatcher.call_args.args[0][:2] == ["/bin/launchctl", "kickstart"]


def test_missing_mail_configuration_fails_before_generation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """缺授权码时可先看样稿；正式运行不能先花费模型调用再发现无法发件。"""

    for key in ("TRIVAE_SMTP_HOST", "TRIVAE_SMTP_USERNAME", "TRIVAE_SMTP_PASSWORD", "TRIVAE_MAIL_FROM", "TRIVAE_MAIL_TO"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="邮件配置缺失"):
        main(["digest", "run"])
    assert not list(tmp_path.iterdir())


def test_initial_generation_failure_does_not_lose_previous_window_on_next_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首期尚未发送时跨日运行，仍须覆盖失败当天的输入，不能重新缩成最近24小时。"""

    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 24, 22, 33, tzinfo=TIMEZONE)
    stamp = int((now - timedelta(hours=12)).timestamp() * 1000)
    _import(database, tmp_path, [make_message("missed", 1, stamp, "失败后仍需覆盖的正文")])
    snapshots = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
        """第一次模拟已观察到的模型服务失败，第二天按真实选择器读取。"""

        snapshot = read_digest_snapshot(database, start_timestamp=start, end_timestamp=end, after_revision=after_revision)
        snapshots.append(snapshot)
        if len(snapshots) == 1:
            raise RuntimeError("provider interrupted")
        return await DigestGenerator(lambda prompt: '{"items":[]}').generate(snapshot, directory, run_id=run_id)

    monkeypatch.setattr(bootstrap, "generate_report", generate)
    monkeypatch.setattr(bootstrap, "send_digest_mail", Mock(return_value="<accepted@example.com>"))
    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    state_path = tmp_path / "digest.sqlite3"
    with pytest.raises(RuntimeError, match="provider interrupted"):
        asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now))
    asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "reports", settings, now=now + timedelta(days=1)))
    assert [message.source_message_id for message in snapshots[-1].messages] == ["missed"]


def test_explicit_resume_reuses_successful_batches_and_only_calls_failed_synthesis(tmp_path: Path) -> None:
    """复现已观察到的综合HTTP520，续跑只发一次请求，旧成功批次和失败记录均保留。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "实际使用体验")])
    _import(database, tmp_path, [make_message("two", 2, 1500, "另一种体验")], group="67890")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    responses = iter([{"items": [_item("m1", "实际使用体验")]}, {"items": [_item("m2", "另一种体验")]}])

    def complete(prompt: str) -> str:
        """前两批成功，最后综合返回与实际运行同类的Provider错误。"""

        if "以下是完整分批阅读" in prompt:
            raise CompletionProviderError("HTTP_520", CompletionObservation(transport={"status_code": 520}))
        return json.dumps(next(responses), ensure_ascii=False)

    directory = tmp_path / "report"
    with pytest.raises(CompletionProviderError):
        asyncio.run(DigestGenerator(complete, retry_delays=()).generate(snapshot, directory, run_id="one"))
    resumed = Mock(return_value=json.dumps({"items": [{**_item("m1", "实际使用体验"), "sources": ["r1"]}]}))
    report = asyncio.run(DigestGenerator(resumed).generate(snapshot, directory, run_id="one", resume=True))
    assert resumed.call_count == 1 and report["batch_count"] == 2
    events = [json.loads(line) for line in (directory / "trace.jsonl").read_text().splitlines()]
    assert sum(event["event"] == "request" for event in events) == 4
    assert sum(event["event"] == "response" for event in events) == 3
    assert sum(event["event"] == "reused_completed_stage" for event in events) == 2
    assert next(event for event in events if event["event"] == "provider_error")["observation"]["transport"]["status_code"] == 520


def test_resume_does_not_mix_saved_batches_with_a_changed_snapshot(tmp_path: Path) -> None:
    """数据库正常增量更新后，不允许把上一快照的正文与当前输入拼成一份日报。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "实际原文")])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    directory = tmp_path / "report"
    asyncio.run(DigestGenerator(lambda prompt: '{"items":[]}').generate(snapshot, directory, run_id="one"))
    _import(database, tmp_path, [make_message("two", 2, 1500, "新入库正文")])
    changed = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    complete = Mock(side_effect=AssertionError("changed snapshot must not reuse or call model"))
    with pytest.raises(ValueError, match="数据快照已经变化"):
        asyncio.run(DigestGenerator(complete).generate(changed, directory, run_id="one", resume=True))
    assert complete.call_count == 0


def test_synthesis_binds_original_quote_and_rejects_model_rewritten_excerpt(tmp_path: Path) -> None:
    """实际失败是综合丢了原文中的‘里’字；新契约只选编号，摘录由程序原样绑定。"""

    database = tmp_path / "chat.sqlite3"
    text = "默认不应该是存浏览器缓存里吗。"
    _import(database, tmp_path, [make_message("one", 1, 1000, text)])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}
    references = {"r1": {"id": "m1", "quote": text}}
    content = json.dumps({"items": [{**_item("m1", text), "sources": ["r1"]}]}, ensure_ascii=False)
    items = parse_synthesis(content, sources, references)
    assert items[0]["sources"] == [{"id": "m1", "quote": text}]
    old_output = json.dumps({"items": [_item("m1", text.replace("里", ""))]}, ensure_ascii=False)
    with pytest.raises(ValueError, match="候选之外的编号"):
        parse_synthesis(old_output, sources, references)


@pytest.mark.parametrize("proxy_status", [200, 503])
def test_explicit_mail_proxy_avoids_failed_local_dns_and_preserves_tls(
    monkeypatch: pytest.MonkeyPatch, proxy_status: int,
) -> None:
    """使用真实本机隧道和SMTP对话，只替换TLS握手，失败不切回直连。"""

    import socket
    import socketserver
    import ssl
    import threading

    from trivae.digest.mail import MailNotSubmittedError, MailSettings, send_digest_mail

    commands: list[bytes] = []
    bodies: list[bytes] = []
    tls_contexts: list[ssl.SSLContext] = []

    class Proxy(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            commands.append(self.rfile.readline().strip())
            while self.rfile.readline() != b"\r\n":
                pass
            if proxy_status != 200:
                self.wfile.write(b"HTTP/1.1 503 Unavailable\r\n\r\n")
                return
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            assert self.rfile.readline() == b"TEST_TLS_HANDSHAKE\r\n"
            self.wfile.write(b"220 loopback SMTP ready\r\n")
            while line := self.rfile.readline():
                verb = line.split(maxsplit=1)[0].upper()
                commands.append(verb)
                if verb == b"EHLO":
                    self.wfile.write(b"250-loopback\r\n250 AUTH PLAIN\r\n")
                elif verb == b"AUTH":
                    self.wfile.write(b"235 authenticated\r\n")
                elif verb == b"DATA":
                    self.wfile.write(b"354 send message\r\n")
                    body = []
                    while (part := self.rfile.readline()) != b".\r\n":
                        body.append(part)
                    bodies.append(b"".join(body))
                    self.wfile.write(b"250 accepted\r\n")
                elif verb == b"QUIT":
                    self.wfile.write(b"221 bye\r\n")
                    return
                else:
                    self.wfile.write(b"250 ok\r\n")

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

    real_resolver = socket.getaddrinfo

    def resolver(host: str, *args: object, **kwargs: object) -> list:
        if host == "smtp.qq.com":
            raise socket.gaierror(8, "observed system DNS failure")
        return real_resolver(host, *args, **kwargs)

    def tls_handshake(context: ssl.SSLContext, sock: socket.socket, *, server_hostname: str) -> socket.socket:
        assert server_hostname == "smtp.qq.com"
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        tls_contexts.append(context)
        sock.sendall(b"TEST_TLS_HANDSHAKE\r\n")
        return sock

    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", tls_handshake)
    with Server(("127.0.0.1", 0), Proxy) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            settings = MailSettings.from_environment({
                "TRIVAE_SMTP_HOST": "smtp.qq.com", "TRIVAE_SMTP_USERNAME": "test-user",
                "TRIVAE_SMTP_PASSWORD": "test-password", "TRIVAE_MAIL_FROM": "from@example.com",
                "TRIVAE_MAIL_TO": "to@example.com",
                "TRIVAE_SMTP_HTTP_PROXY": f"http://127.0.0.1:{server.server_address[1]}",
            })
            if proxy_status == 200:
                result = send_digest_mail(settings, subject="digest", text="body", document="<p>body</p>")
                assert result.startswith("<") and len(bodies) == 1
                assert b"AUTH" in commands and b"DATA" in commands and len(tls_contexts) == 1
            else:
                with pytest.raises(MailNotSubmittedError, match="503"):
                    send_digest_mail(settings, subject="digest", text="body", document="<p>body</p>")
                assert not bodies and not tls_contexts and b"AUTH" not in commands
            assert commands[0].startswith(b"CONNECT smtp.qq.com:465 HTTP/")
        finally:
            server.shutdown()
            thread.join()


def test_generate_report_omits_max_tokens_for_provider_native_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """日报调用模型时省略人为 max_tokens 上限，避免思考模型在 2k/16k 被吃光截断。"""

    database = tmp_path / "canonical.sqlite3"
    stamp = int(datetime(2026, 12, 21, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000)
    _import(database, tmp_path, [make_message("m1", 1, stamp, "实操经验：升级后需重建索引")])
    observed_calls: list[dict[str, object]] = []
    closed: list[bool] = []

    class StubRuntime:
        def __init__(self, *, settings: object) -> None:
            self.settings = settings
            self.max_output_tokens = 12_345

        def fast_completion_reasoning_effort(self) -> str:
            return "none"

        async def complete_text_with_observation(
            self,
            prompt: str,
            *,
            reasoning_effort_override: str | None = None,
            max_tokens_override: int | str | None = None,
        ) -> CompletionResult:
            observed_calls.append({
                "prompt_len": len(prompt),
                "reasoning_effort_override": reasoning_effort_override,
                "max_tokens_override": max_tokens_override,
            })
            return CompletionResult(content='{"items":[]}', observation=None)

        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(bootstrap, "_resolve_digest_settings", lambda _cfg, *, model_id=None, **_kwargs: {"model_id": model_id})
    monkeypatch.setattr(bootstrap, "OpenAIAgentsRuntimeAdapter", StubRuntime)
    report = asyncio.run(
        bootstrap.generate_report(
            database,
            tmp_path / "run-1",
            run_id="run-1",
            start=stamp - 60_000,
            end=stamp + 60_000,
            model_id="deepseek-flash",
        )
    )
    assert report["items"] == []
    assert len(observed_calls) == 1
    assert observed_calls[0]["max_tokens_override"] == "omit"
    assert observed_calls[0]["reasoning_effort_override"] is None
    assert closed == [True]


def test_parse_items_and_synthesis_repair_unescaped_quotes_but_reject_truncated_json(tmp_path: Path) -> None:
    """复现真实 batch-9 字符串值内未转义引号，复用到期修复器；截断坏 JSON 仍明确报错。"""

    database = tmp_path / "canonical.sqlite3"
    stamp = int(datetime(2026, 12, 21, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000)
    _import(database, tmp_path, [make_message("m1", 1, stamp, "实测报告：算力对比数据参考")])
    snapshot = read_digest_snapshot(database, start_timestamp=stamp - 60_000, end_timestamp=stamp + 60_000)
    excerpts = make_excerpts(snapshot)
    sources = {item.handle: item for item in excerpts}

    broken_batch = (
        '{"items":[{"category":"practice","title":"算力数据","summary":"正文说明。",'
        '"why_it_matters":"可作为了解算力分布的数据参考"。","action":"",'
        '"sources":[{"id":"m1","quote":"算力对比数据参考"}]}]}'
    )
    items = parse_items(broken_batch, sources)
    assert len(items) == 1
    assert items[0]["why_it_matters"] == '可作为了解算力分布的数据参考"。'

    broken_synthesis = (
        '{"items":[{"category":"practice","title":"算力数据","summary":"综合"要点"说明。",'
        '"why_it_matters":"有参考价值","action":"","sources":["r1"]}]}'
    )
    synthesized = parse_synthesis(broken_synthesis, sources, {"r1": {"id": "m1", "quote": "算力对比数据参考"}})
    assert len(synthesized) == 1
    assert synthesized[0]["summary"] == '综合"要点"说明。'

    with pytest.raises(json.JSONDecodeError):
        parse_items('{"items":[{"category":"practice","title":"截断', sources)


def test_generator_retries_once_on_validation_error_and_preserves_resume(tmp_path: Path) -> None:
    """单批引用编号错位时带错误原因重试一次即可恢复，且续跑仍按首轮输入复用该批。"""

    database = tmp_path / "canonical.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "实际经验一")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "实际经验二")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)
    directory = tmp_path / "report"
    prompts: list[str] = []

    def first_run(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            return json.dumps({"items": [_item("m1", "错位摘录")]}, ensure_ascii=False)
        if len(prompts) == 2:
            assert "日报引用摘录与原文不符：m1" in prompt
            return json.dumps({"items": [_item("m1", "实际经验一")]}, ensure_ascii=False)
        if len(prompts) == 3:
            return json.dumps({"items": [_item("m2", "实际经验二")]}, ensure_ascii=False)
        raise CompletionProviderError("HTTP 520 during synthesis")

    with pytest.raises(CompletionProviderError, match="520"):
        asyncio.run(DigestGenerator(first_run).generate(snapshot, directory, run_id="retry-run"))
    assert len(prompts) == 4

    resumed = Mock(return_value=json.dumps({"items": [{**_item("m1", "实际经验一"), "sources": ["r1"]}]}, ensure_ascii=False))
    report = asyncio.run(DigestGenerator(resumed).generate(snapshot, directory, run_id="retry-run", resume=True))
    assert resumed.call_count == 1
    assert len(report["items"]) == 1


@pytest.mark.parametrize("second_failure", ["validation", "provider"])
def test_resume_re_requests_batch_whose_retry_also_failed_while_reusing_earlier_batches(
    tmp_path: Path, second_failure: str
) -> None:
    """重试仍校验失败或遇 Provider 异常时，该批不记为可复用，续跑仅重跑该批与综合、仍复用先前成功批。"""

    database = tmp_path / "canonical.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "实际经验一")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "实际经验二")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)
    directory = tmp_path / f"report-{second_failure}"
    calls = 0

    def failing_run(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps({"items": [_item("m1", "实际经验一")]}, ensure_ascii=False)
        if calls == 2:
            return json.dumps({"items": [_item("m2", "错位摘录一")]}, ensure_ascii=False)
        if second_failure == "provider":
            raise CompletionProviderError("HTTP 520 on retry")
        return json.dumps({"items": [_item("m2", "错位摘录二")]}, ensure_ascii=False)

    expected_exc = CompletionProviderError if second_failure == "provider" else ValueError
    with pytest.raises(expected_exc):
        asyncio.run(DigestGenerator(failing_run).generate(snapshot, directory, run_id="retry-fail"))
    assert calls == 3

    resumed_calls: list[str] = []

    def resumed_run(prompt: str) -> str:
        resumed_calls.append(prompt)
        if len(resumed_calls) == 1:
            return json.dumps({"items": [_item("m2", "实际经验二")]}, ensure_ascii=False)
        return json.dumps({"items": [{**_item("m1", "实际经验一"), "sources": ["r1"]}]}, ensure_ascii=False)

    report = asyncio.run(DigestGenerator(resumed_run).generate(snapshot, directory, run_id="retry-fail", resume=True))
    assert len(resumed_calls) == 2 and len(report["items"]) == 1
    events = [json.loads(line) for line in (directory / "trace.jsonl").read_text().splitlines()]
    reused = [event["stage"] for event in events if event["event"] == "reused_completed_stage"]
    assert reused == ["batch-1"]


def test_resume_reuses_legacy_trace_without_validated_events(tmp_path: Path) -> None:
    """不含新增标记的旧版 Trace 续跑时仍可直接复用已通过校验的批次。"""

    database = tmp_path / "canonical.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "旧版记录经验")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "第二群经验")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)
    directory = tmp_path / "legacy"
    calls = 0

    def first_run(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps({"items": [_item("m1", "旧版记录经验")]}, ensure_ascii=False)
        raise CompletionProviderError("HTTP 520 on batch-2")

    with pytest.raises(CompletionProviderError):
        asyncio.run(DigestGenerator(first_run).generate(snapshot, directory, run_id="legacy"))
    # 模拟旧版 Trace：只保留 request/response/provider_error 事件。
    legacy_lines = [
        line for line in (directory / "trace.jsonl").read_text().splitlines()
        if json.loads(line)["event"] in ("request", "response", "provider_error")
    ]
    (directory / "trace.jsonl").write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")

    resumed_calls = 0

    def resumed_run(prompt: str) -> str:
        nonlocal resumed_calls
        resumed_calls += 1
        if resumed_calls == 1:
            return json.dumps({"items": [_item("m2", "第二群经验")]}, ensure_ascii=False)
        return json.dumps({"items": [{**_item("m1", "旧版记录经验"), "sources": ["r1"]}]}, ensure_ascii=False)

    report = asyncio.run(DigestGenerator(resumed_run).generate(snapshot, directory, run_id="legacy", resume=True))
    assert resumed_calls == 2 and len(report["items"]) == 1


def test_make_excerpts_skips_unreplied_media_placeholders_but_keeps_replied_and_text(tmp_path: Path) -> None:
    """无人回复的纯媒体占位不送模型；被有效文字回复的占位父消息及含文字/文件名消息完整保留。"""

    database = tmp_path / "placeholders.sqlite3"
    _import(database, tmp_path, [
        make_message("img_only", 1, 1000, "[图片]"),
        make_message("face_combo", 2, 2000, "[表情] [动画表情]"),
        make_message("img_replied_by_face", 3, 3000, "[图片]"),
        make_message("face_reply", 4, 4000, "[表情]", reply_to="img_replied_by_face"),
        make_message("img_replied_by_text", 5, 5000, "[图片]"),
        make_message("text_reply", 6, 6000, "这个报错把超时改大即可", reply_to="img_replied_by_text"),
        make_message("img_with_text", 7, 7000, "[图片] 架构图见上"),
        make_message("named_file", 8, 8000, "[文件:设计方案.pdf]"),
    ])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=9000)
    excerpts = make_excerpts(snapshot)
    assert [item.message.source_message_id for item in excerpts] == [
        "img_replied_by_text",
        "text_reply",
        "img_with_text",
        "named_file",
    ]
    assert [item.handle for item in excerpts] == ["m1", "m2", "m3", "m4"]

    # 纯媒体占位窗口不发起模型调用。
    only_media_db = tmp_path / "only_media.sqlite3"
    _import(only_media_db, tmp_path, [make_message("p1", 1, 1000, "[图片]"), make_message("p2", 2, 2000, "[语音]")])
    only_media_snapshot = read_digest_snapshot(only_media_db, start_timestamp=0, end_timestamp=3000)
    complete = Mock(side_effect=AssertionError("placeholder-only window must not call model"))
    report = asyncio.run(DigestGenerator(complete).generate(only_media_snapshot, tmp_path / "empty_out", run_id="ph"))
    assert report["items"] == [] and report["batch_count"] == 0


def test_compact_batch_format_elides_redundant_metadata_and_links_in_batch_replies(tmp_path: Path) -> None:
    """紧凑格式按日分组、同分钟省略时间、去掉冗余 msg=/offset=0，并仅对同批父消息标注 ->mN。"""

    from trivae.digest.generator import _render_batch_text

    database = tmp_path / "compact.sqlite3"
    t1 = int(datetime(2026, 12, 21, 15, 23, 5, tzinfo=TIMEZONE).timestamp() * 1000)
    t2 = int(datetime(2026, 12, 21, 15, 23, 42, tzinfo=TIMEZONE).timestamp() * 1000)
    t3 = int(datetime(2026, 12, 21, 15, 24, 10, tzinfo=TIMEZONE).timestamp() * 1000)
    t4 = int(datetime(2026, 12, 22, 9, 5, 0, tzinfo=TIMEZONE).timestamp() * 1000)
    _import(database, tmp_path, [
        make_message("orig_1", 1, t1, "工具入口 https://example.com/a"),
        make_message("orig_2", 2, t2, "同分钟回复实测可用", reply_to="orig_1"),
        make_message("orig_3", 3, t3, "第一行说明\n第二行细节"),
        make_message("orig_4", 4, t4, "跨天补充说明", reply_to="orig_1"),
    ])
    snapshot = read_digest_snapshot(database, start_timestamp=t1 - 1000, end_timestamp=t4 + 1000)
    excerpts = make_excerpts(snapshot)
    rendered = _render_batch_text(list(excerpts))
    assert "=== 2026-12-21 ===" in rendered
    assert "=== 2026-12-22 ===" in rendered
    assert "msg=" not in rendered and "offset=0" not in rendered
    assert "m1 15:23 " in rendered
    # 同分钟第二条省略时间并直连回复句柄 m1。
    assert "m2 15:23" not in rendered
    assert "->m1: 同分钟回复实测可用" in rendered
    # 多行消息正文换行输出。
    assert ":\n第一行说明\n第二行细节\n" in rendered

    # 强制跨批时，后一批不得泄露前批句柄 ->m1，避免模型误引用批外来源。
    small_batches = make_batches(excerpts, batch_chars=120)
    assert len(small_batches) >= 2
    for batch in small_batches:
        text = _render_batch_text(batch)
        assert len(text) <= 120
    last_batch_text = _render_batch_text(small_batches[-1])
    if all(item.handle != "m1" for item in small_batches[-1]):
        assert "->m1" not in last_batch_text


def test_generate_report_disables_thinking_for_multi_batch_reads_and_keeps_it_for_synthesis_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多批首轮阅读关闭长链思考省 Token，校验重试与最终综合保留默认思考档位保质量。"""

    database = tmp_path / "staged.sqlite3"
    stamp = int(datetime(2026, 12, 21, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000)
    _import(database, tmp_path, [make_message("g1", 1, stamp, "实操经验甲")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("g2", 2, stamp + 1000, "实操经验乙")], group="222", name="乙群")
    observed: list[dict[str, object]] = []

    class StubRuntime:
        def __init__(self, *, settings: object) -> None:
            self.settings = settings
            self.max_output_tokens = 8192

        def fast_completion_reasoning_effort(self) -> str:
            return "none"

        async def complete_text_with_observation(
            self,
            prompt: str,
            *,
            reasoning_effort_override: str | None = None,
            max_tokens_override: int | str | None = None,
        ) -> CompletionResult:
            call_idx = len(observed)
            observed.append({
                "reasoning_effort_override": reasoning_effort_override,
                "max_tokens_override": max_tokens_override,
                "is_synthesis": "以下是完整分批阅读" in prompt,
            })
            if call_idx == 0:
                # batch-1 首轮故意返回错位摘录，验证第 2 次纠错重试恢复默认思考。
                return CompletionResult(content=json.dumps({"items": [_item("m1", "不存在的摘录")]}, ensure_ascii=False))
            if call_idx == 1:
                return CompletionResult(content=json.dumps({"items": [_item("m1", "实操经验甲")]}, ensure_ascii=False))
            if call_idx == 2:
                return CompletionResult(content=json.dumps({"items": [_item("m2", "实操经验乙")]}, ensure_ascii=False))
            return CompletionResult(
                content=json.dumps({"items": [{**_item("m1", "实操经验甲"), "sources": ["r1"]}]}, ensure_ascii=False)
            )

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(bootstrap, "_resolve_digest_settings", lambda _cfg, *, model_id=None, **_kwargs: {"model_id": model_id})
    monkeypatch.setattr(bootstrap, "OpenAIAgentsRuntimeAdapter", StubRuntime)
    report = asyncio.run(
        bootstrap.generate_report(
            database,
            tmp_path / "staged-run",
            run_id="staged-run",
            start=stamp - 60_000,
            end=stamp + 60_000,
            model_id="deepseek-flash",
        )
    )
    assert len(report["items"]) == 1
    assert [entry["reasoning_effort_override"] for entry in observed] == ["none", None, "none", None]
    assert [entry["is_synthesis"] for entry in observed] == [False, False, False, True]
    assert all(entry["max_tokens_override"] == "omit" for entry in observed)


def test_forward_container_reply_keys_do_not_collide_across_forwards(tmp_path: Path) -> None:
    """两份合并转发各自包含相同来源 ID 时，第二份转发内的回复必须绑定到自身容器的父消息。"""

    from trivae.digest.generator import _render_batch_text

    database = tmp_path / "fwd_reply.sqlite3"
    fwd1 = make_message("fwd1", 1, 1000, "", message_type="forward")
    fwd1["content"]["elements"] = [{"type": "forward", "data": {"messages": [
        make_message("1", 1, 900, "甲方案"),
    ]}}]
    fwd2 = make_message("fwd2", 2, 2000, "", message_type="forward")
    fwd2["content"]["elements"] = [{"type": "forward", "data": {"messages": [
        make_message("1", 1, 1800, "乙方案"),
        make_message("2", 2, 1900, "实测有效", reply_to="1"),
    ]}}]
    _import(database, tmp_path, [fwd1, fwd2])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)
    excerpts = make_excerpts(snapshot)
    assert [item.text for item in excerpts] == ["甲方案", "乙方案", "实测有效"]
    rendered = _render_batch_text(list(excerpts))
    assert "m3 " in rendered
    assert "->m2 fwd: 实测有效" in rendered
    assert "->m1 fwd: 实测有效" not in rendered


def test_cross_window_placeholder_reply_drops_orphaned_context_and_keeps_substantive_reply_context(
    tmp_path: Path,
) -> None:
    """跨期仅含纯媒体回复时不残留孤立旧前情（0 模型调用）；有效文字回复仍保留旧父消息及转发树。"""

    # 1. 跨期纯表情回复旧教程 -> 0 有效片段、0 模型调用。
    db_only_ph = tmp_path / "cross_ph.sqlite3"
    _import(db_only_ph, tmp_path, [
        make_message("old_guide", 1, 1000, "昨日详细部署教程"),
        make_message("emoji_reply", 2, 3000, "[表情]", reply_to="old_guide"),
    ])
    snap_only_ph = read_digest_snapshot(db_only_ph, start_timestamp=2000, end_timestamp=4000)
    assert make_excerpts(snap_only_ph) == ()
    complete = Mock(side_effect=AssertionError("orphaned context must not call model"))
    report = asyncio.run(DigestGenerator(complete).generate(snap_only_ph, tmp_path / "ph_out", run_id="ctx-ph"))
    assert report["items"] == [] and report["batch_count"] == 0

    # 2. 跨期有效文字回复旧转发树，同时另一条纯表情回复另一条旧教程 -> 仅保留有效回复关联的前情树。
    db_mixed = tmp_path / "cross_mixed.sqlite3"
    old_fwd = make_message("old_fwd", 1, 1000, "", message_type="forward")
    old_fwd["content"]["elements"] = [{"type": "forward", "data": {"messages": [
        make_message("in1", 1, 900, "旧转发里的配置参数"),
    ]}}]
    _import(db_mixed, tmp_path, [
        old_fwd,
        make_message("old_orphan", 2, 1100, "不该被保留的孤立旧教程"),
        make_message("real_reply", 3, 3000, "按这个参数跑通了", reply_to="old_fwd"),
        make_message("ph_reply", 4, 3100, "[图片]", reply_to="old_orphan"),
    ])
    snap_mixed = read_digest_snapshot(db_mixed, start_timestamp=2000, end_timestamp=4000)
    excerpts = make_excerpts(snap_mixed)
    assert [item.text for item in excerpts] == ["旧转发里的配置参数", "按这个参数跑通了"]
    assert [item.context_only for item in excerpts] == [True, False]


def test_in_batch_reply_to_later_sorted_parent_preserves_link_and_exact_batch_budget(tmp_path: Path) -> None:
    """同时间戳、缺失序号下父消息排在回复之后时，仍保留 ->m2 指向且分页预算与实际渲染逐字节一致。"""

    from trivae.digest.generator import _render_batch_text

    database = tmp_path / "reverse_order.sqlite3"
    # 故意让回复的 source_message_id 字典序小于父消息、同时间戳且无 seq，使回复排在父消息之前。
    reply_msg = make_message("a_reply", 0, 5000, "这个问题已修复", reply_to="z_parent")
    parent_msg = make_message("z_parent", 0, 5000, "[图片]")
    reply_msg["seq"] = None
    parent_msg["seq"] = None
    _import(database, tmp_path, [reply_msg, parent_msg])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=6000)
    excerpts = make_excerpts(snapshot)
    assert [item.message.source_message_id for item in excerpts] == ["a_reply", "z_parent"]
    rendered = _render_batch_text(list(excerpts))
    assert "m1 " in rendered and "->m2: 这个问题已修复" in rendered

    # 验证刚好卡在回填长度边界时，make_batches 会准确切批，确保每批渲染严格 <= batch_chars。
    exact_len = len(rendered)
    assert len(make_batches(excerpts, batch_chars=exact_len)) == 1
    split_batches = make_batches(excerpts, batch_chars=exact_len - 1)
    assert len(split_batches) == 2
    for batch in split_batches:
        assert len(_render_batch_text(batch)) <= exact_len - 1


def test_digest_group_exclusion_from_control_store_and_incremental_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制面关闭某群日报后，首期与增量快照均排除该群（含其回复父消息），且无控制库时不建空库。"""

    from trivae.config.runtime_control import default_control_database_path
    from trivae.config.runtime_control_store import RuntimeControlStore

    database = tmp_path / "groups_filter.sqlite3"
    control_db = default_control_database_path(database)
    _import(database, tmp_path, [
        make_message("k1", 1, 1000, "保留群的旧消息"),
        make_message("k2", 2, 3000, "保留群的新实操经验", reply_to="k1"),
    ], group="10001", name="技术群")
    _import(database, tmp_path, [
        make_message("m1", 1, 1000, "水群的旧消息"),
        make_message("m2", 2, 3000, "水群的新消息", reply_to="m1"),
    ], group="20002", name="水群")

    # 1. 无控制库时默认读取全部群，且不得创建空控制库。
    seen_prompts: list[str] = []

    class StubRuntime:
        def __init__(self, *, settings: object) -> None:
            self.max_output_tokens = 4096

        def fast_completion_reasoning_effort(self) -> str:
            return "none"

        async def complete_text_with_observation(
            self, prompt: str, *, reasoning_effort_override: str | None = None, max_tokens_override: int | None = None,
        ) -> CompletionResult:
            del reasoning_effort_override, max_tokens_override
            seen_prompts.append(prompt)
            return CompletionResult(content='{"items":[]}', observation=None)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(bootstrap, "_resolve_digest_settings", lambda _cfg, *, model_id=None, **_kwargs: {"model_id": model_id})
    monkeypatch.setattr(bootstrap, "OpenAIAgentsRuntimeAdapter", StubRuntime)
    asyncio.run(bootstrap.generate_report(database, tmp_path / "all-groups", run_id="all", start=2000, end=4000))
    assert not control_db.exists()
    assert len(seen_prompts) == 2

    # 2. 在控制库中关闭 20002 的日报：只读保留群，不读水群及其回复父消息。
    store = RuntimeControlStore(control_db)
    try:
        store.update_config({"onebot": {"groups": {"20002": {"digest_enabled": False}}}}, validate_models=False)
    finally:
        store.close()
    seen_prompts.clear()
    report = asyncio.run(bootstrap.generate_report(database, tmp_path / "filtered", run_id="flt", start=2000, end=4000))
    assert report["group_count"] == 1
    assert len(seen_prompts) == 1
    assert "保留群的新实操经验" in seen_prompts[0]
    assert "水群的新消息" not in seen_prompts[0] and "水群的旧消息" not in seen_prompts[0]

    # 3. 增量路径（after_revision）下水群有新消息但保留群无新消息 -> 0 消息、0 模型调用。
    baseline_rev = report["revision"]
    _import(database, tmp_path, [make_message("m3", 3, 5000, "水群后续刷屏")], group="20002", name="水群")
    seen_prompts.clear()
    inc_report = asyncio.run(
        bootstrap.generate_report(
            database, tmp_path / "inc-excluded", run_id="inc", start=4000, end=6000, after_revision=baseline_rev,
        )
    )
    assert inc_report["root_message_count"] == 0 and inc_report["batch_count"] == 0
    assert seen_prompts == []


def test_map_reduce_separates_batch_recall_from_synthesis_final_output(tmp_path: Path) -> None:
    """多批模式首轮返回精炼召回候选，最终报告采用综合阶段结合原文生成的详细正文并保留原来源绑定。"""

    from trivae.digest.prompts import _BATCH_RECALL_INSTRUCTIONS, _SINGLE_BATCH_INSTRUCTIONS

    # 多批（两群）
    multi_db = tmp_path / "multi.sqlite3"
    _import(multi_db, tmp_path, [make_message("a", 1, 1000, "甲群项目经验：参数 timeout=30s 实测稳定")], group="111", name="甲群")
    _import(multi_db, tmp_path, [make_message("b", 2, 2000, "乙群实操经验")], group="222", name="乙群")
    multi_snap = read_digest_snapshot(multi_db, start_timestamp=0, end_timestamp=3000)
    multi_prompts: list[str] = []

    def multi_complete(prompt: str) -> str:
        multi_prompts.append(prompt)
        if len(multi_prompts) == 1:
            return json.dumps({"items": [{**_item("m1", "甲群项目经验：参数 timeout=30s 实测稳定"), "summary": "精炼候选摘要"}]}, ensure_ascii=False)
        if len(multi_prompts) == 2:
            return json.dumps({"items": [{**_item("m2", "乙群实操经验"), "summary": "乙群候选摘要"}]}, ensure_ascii=False)
        return json.dumps({"items": [{
            **_item("m1", "甲群项目经验：参数 timeout=30s 实测稳定"),
            "summary": "最终综合精修正文：完整说明参数 timeout=30s 的适用条件与实测结果。",
            "sources": ["r1"],
        }]}, ensure_ascii=False)

    multi_report = asyncio.run(DigestGenerator(multi_complete).generate(multi_snap, tmp_path / "multi-out", run_id="multi"))
    assert len(multi_prompts) == 3
    assert multi_prompts[0].startswith(_BATCH_RECALL_INSTRUCTIONS)
    assert multi_prompts[1].startswith(_BATCH_RECALL_INSTRUCTIONS)
    assert multi_report["items"][0]["summary"].startswith("最终综合精修正文")
    assert multi_report["items"][0]["sources"] == [{"id": "m1", "quote": "甲群项目经验：参数 timeout=30s 实测稳定"}]

    # 单批直出直接走成稿指令，无需综合阶段。
    single_db = tmp_path / "single.sqlite3"
    _import(single_db, tmp_path, [make_message("a", 1, 1000, "单批实操经验")], group="111", name="甲群")
    single_snap = read_digest_snapshot(single_db, start_timestamp=0, end_timestamp=2000)
    single_prompts: list[str] = []

    def single_complete(prompt: str) -> str:
        single_prompts.append(prompt)
        return json.dumps({"items": [_item("m1", "单批实操经验")]}, ensure_ascii=False)

    asyncio.run(DigestGenerator(single_complete).generate(single_snap, tmp_path / "single-out", run_id="single"))
    assert len(single_prompts) == 1
    assert single_prompts[0].startswith(_SINGLE_BATCH_INSTRUCTIONS)


def test_resume_succeeds_after_live_messages_outside_window_and_preserves_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实时采集推高全局 revision 但原窗口消息未变时，断点续跑必须成功并保留原修订水位。"""

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("m1", 1, 1000, "甲群有效实操经验")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("m2", 2, 1500, "乙群有效工具推荐")], group="222", name="乙群")

    calls: list[str] = []
    fail_second = True

    class FakeRuntime:
        max_output_tokens = 4096

        def fast_completion_reasoning_effort(self) -> None:
            return None

        async def complete_text_with_observation(self, prompt: str, **_kwargs: object) -> CompletionResult:
            calls.append(prompt)
            if "以下是完整分批阅读" in prompt:
                return CompletionResult(json.dumps({"items": [{**_item("m1", "甲群有效实操经验"), "sources": ["r1"]}]}, ensure_ascii=False))
            if "乙群" in prompt:
                if fail_second:
                    raise CompletionProviderError("transient", CompletionObservation(transport={"status_code": 502}))
                return CompletionResult(json.dumps({"items": [_item("m2", "乙群有效工具推荐")]}, ensure_ascii=False))
            return CompletionResult(json.dumps({"items": [_item("m1", "甲群有效实操经验")]}, ensure_ascii=False))

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(bootstrap, "OpenAIAgentsRuntimeAdapter", lambda **_kwargs: FakeRuntime())
    monkeypatch.setattr(bootstrap, "_resolve_digest_settings", lambda *_args, **_kwargs: Mock())
    monkeypatch.setattr("trivae.digest.generator.TRANSIENT_RETRY_DELAYS", ())

    directory = tmp_path / "run-live"
    with pytest.raises(CompletionProviderError):
        asyncio.run(bootstrap.generate_report(database, directory, run_id="run-live", start=0, end=2000))
    initial_rev = json.loads((directory / "inventory.json").read_text(encoding="utf-8"))["revision"]
    assert len(calls) == 2

    # 模拟 OneBot 实时采集窗口之后的新消息，全局 canonical_revision 递增
    _import(database, tmp_path, [make_message("after", 3, 3000, "窗口后的新消息")], group="111", name="甲群")
    fail_second = False
    report = asyncio.run(
        bootstrap.generate_report(database, directory, run_id="run-live", start=0, end=2000, resume=True)
    )
    # 复用 batch-1，只补跑 batch-2 和 synthesis
    assert len(calls) == 4
    # 水位锁定在原快照 revision，保证后续增量日报不会跳过窗口后的新消息
    assert report["revision"] == initial_rev
    next_snap = read_digest_snapshot(database, start_timestamp=2000, end_timestamp=5000, after_revision=report["revision"])
    assert [msg.source_message_id for msg in next_snap.messages] == ["after"]

    # 若窗口内被补录了迟到消息，续跑仍必须显式拒绝混入旧批次
    _import(database, tmp_path, [make_message("late-inside", 4, 1800, "窗口内迟到补录")], group="111", name="甲群")
    with pytest.raises(ValueError, match="日报数据快照已经变化"):
        asyncio.run(
            bootstrap.generate_report(database, directory, run_id="run-live", start=0, end=2000, resume=True)
        )


def test_incremental_resume_pins_saved_revision_and_keeps_newer_changes_for_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """增量模式断点续跑按原 inventory.revision 锁定上界，新入库消息留给下一期增量。"""

    database = tmp_path / "chat.sqlite3"
    state_path = tmp_path / "digest.sqlite3"
    settings = MailSettings("smtp.example.com", 465, "user", "private", "from@example.com", "to@example.com")
    now = datetime(2026, 12, 22, 22, 0, tzinfo=TIMEZONE)
    t1 = int((now - timedelta(hours=2)).timestamp() * 1000)
    _import(database, tmp_path, [make_message("day1", 1, t1, "首期内容")], group="111", name="甲群")

    fail_day2 = True
    calls = 0

    class FakeRuntime:
        max_output_tokens = 4096

        def fast_completion_reasoning_effort(self) -> None:
            return None

        async def complete_text_with_observation(self, prompt: str, **_kwargs: object) -> CompletionResult:
            nonlocal calls
            calls += 1
            if "以下是完整分批阅读" in prompt:
                return CompletionResult('{"items":[]}')
            if fail_day2 and "乙群" in prompt:
                raise CompletionProviderError("transient", CompletionObservation(transport={"status_code": 502}))
            return CompletionResult('{"items":[]}')

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(bootstrap, "OpenAIAgentsRuntimeAdapter", lambda **_kwargs: FakeRuntime())
    monkeypatch.setattr(bootstrap, "_resolve_digest_settings", lambda *_args, **_kwargs: Mock())
    monkeypatch.setattr("trivae.digest.generator.TRANSIENT_RETRY_DELAYS", ())
    monkeypatch.setattr(bootstrap, "send_digest_mail", Mock(return_value="<msg@example.com>"))

    # Day 1 正常发送建立初始水位
    res1 = asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "out", settings, now=now))
    assert res1["status"] == "sent"

    # Day 2 新增两群消息并在第 2 批失败
    t2 = int((now + timedelta(hours=2)).timestamp() * 1000)
    _import(database, tmp_path, [make_message("d2-a", 2, t2, "次日甲群消息")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("d2-b", 3, t2 + 1000, "次日乙群消息")], group="222", name="乙群")
    day2_now = now + timedelta(days=1)
    with pytest.raises(CompletionProviderError):
        asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "out", settings, now=day2_now))

    state = SQLiteDigestState(state_path)
    failed_run = state.latest(day2_now.date().isoformat())
    state.close()
    assert failed_run is not None and failed_run["status"] == "generation_failed"
    saved_rev = json.loads((Path(failed_run["report_directory"]) / "inventory.json").read_text(encoding="utf-8"))["revision"]

    # 续跑前有新消息入库推高全局 revision
    _import(database, tmp_path, [make_message("day3-early", 4, t2 + 60_000, "续跑前实时入库消息")], group="111", name="甲群")
    fail_day2 = False
    calls_before_resume = calls
    res2 = asyncio.run(
        bootstrap.resume_and_deliver_report(database, state_path, failed_run["run_id"], settings)
    )
    assert res2["status"] == "sent"
    # 只补跑失败的第 2 批（batch-1 复用且候选为空无需综合）
    assert calls - calls_before_resume == 1

    state = SQLiteDigestState(state_path)
    sent_day2 = state.get(failed_run["run_id"])
    state.close()
    assert sent_day2["through_revision"] == saved_rev

    # 下一期增量读取仍能完整拿到续跑前实时入库的 day3-early
    day3_snap = read_digest_snapshot(
        database, start_timestamp=0, end_timestamp=t2 + 120_000, after_revision=sent_day2["through_revision"]
    )
    assert [msg.source_message_id for msg in day3_snap.messages] == ["day3-early"]


def test_priority_group_orders_batches_injects_preferences_and_sorts_output(tmp_path: Path) -> None:
    """重点关注群优先分批并走精读提示，普通群走严审；输出与邮件按重点群 -> 跨群汇总速递 -> 普通群排序。"""

    database = tmp_path / "priority.sqlite3"
    _import(database, tmp_path, [make_message("n1", 1, 1000, "普通群干货工具 https://example.com/normal")], group="111", name="普通群")
    _import(database, tmp_path, [make_message("n2", 2, 1100, "A公司秋招内推 https://example.com/a 内推码 AAA")], group="111", name="普通群")
    _import(database, tmp_path, [make_message("p1", 1, 1200, "奶龙群核心路由检测 https://example.com/check")], group="999", name="奶龙群")
    _import(database, tmp_path, [make_message("p2", 2, 1300, "B公司秋招内推 https://example.com/b 内推码 BBB")], group="999", name="奶龙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)

    prompts: list[str] = []

    def complete(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            # 尽管 qq:999 字典序在 qq:111 之后，重点群必须排第一批
            assert "当前群：奶龙群" in prompt
            assert "重点关注群（精读模式）" in prompt
            assert "关注资源链接，跳过游戏排障" in prompt
            return json.dumps({"items": [
                {**_item("m3", "https://example.com/check"), "category": "tools", "title": "路由检测工具"},
                {**_item("m4", "B公司秋招内推 https://example.com/b 内推码 BBB"), "category": "career", "title": "B公司内推"},
            ]}, ensure_ascii=False)
        if len(prompts) == 2:
            assert "当前群：普通群" in prompt
            assert "普通群（严审模式）" in prompt
            assert "关注资源链接，跳过游戏排障" in prompt
            return json.dumps({"items": [
                {**_item("m1", "https://example.com/normal"), "category": "tools", "title": "普通群工具"},
                {**_item("m2", "A公司秋招内推 https://example.com/a 内推码 AAA"), "category": "career", "title": "A公司内推"},
            ]}, ensure_ascii=False)
        material = json.loads(prompt.rsplit("\n", 1)[-1])
        tiers = {cand["title"]: cand["group_tier"] for cand in material["items"]}
        assert tiers == {"路由检测工具": "priority", "B公司内推": "priority", "普通群工具": "normal", "A公司内推": "normal"}
        # 故意把普通群条目放最前、重点群放最后，验证程序确定性重排
        return json.dumps({"items": [
            {**_item("m1", "https://example.com/normal"), "category": "tools", "title": "普通群工具", "sources": ["r3"]},
            {
                "category": "career", "merged": True, "title": "秋招内推速递",
                "summary": "- A公司：https://example.com/a 内推码 AAA\n- B公司：https://example.com/b 内推码 BBB",
                "why_it_matters": "集中查看内推入口。", "action": "按需投递。",
                "sources": ["r2", "r4"],
            },
            {**_item("m3", "https://example.com/check"), "category": "tools", "title": "路由检测工具", "sources": ["r1"]},
        ]}, ensure_ascii=False)

    report = asyncio.run(
        DigestGenerator(complete).generate(
            snapshot,
            tmp_path / "out",
            run_id="prio-test",
            priority_session_ids={"qq:999"},
            preferences="关注资源链接，跳过游戏排障",
        )
    )
    assert [item["title"] for item in report["items"]] == ["路由检测工具", "秋招内推速递", "普通群工具"]
    assert report["items"][1]["merged"] is True
    assert report["priority_session_ids"] == ["qq:999"]
    _, text, document = render_digest(report)
    assert text.index("群聊：奶龙群 · 重点关注") < text.index("跨群汇总速递") < text.index("群聊：普通群")
    assert document.index("群聊：奶龙群 · 重点关注") < document.index("跨群汇总速递") < document.index("群聊：普通群")


def test_synthesis_allows_cross_group_only_for_merged_and_keeps_grounding(tmp_path: Path) -> None:
    """跨群汇总速递仅在显式 merged=True 时放行，且仍强制原文连续摘录与类型校验。"""

    database = tmp_path / "merged.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "A公司内推码 111")], group="111", name="群A")
    _import(database, tmp_path, [make_message("two", 2, 1500, "B公司内推码 222")], group="222", name="群B")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}
    references = {"r1": {"id": "m1", "quote": "A公司内推码 111"}, "r2": {"id": "m2", "quote": "B公司内推码 222"}}

    merged_ok = parse_synthesis(
        json.dumps({"items": [{**_item("m1", "A公司内推码 111"), "merged": True, "sources": ["r1", "r2"]}]}, ensure_ascii=False),
        sources,
        references,
    )
    assert len(merged_ok) == 1 and merged_ok[0]["merged"] is True

    with pytest.raises(ValueError, match="merged 字段必须为布尔值"):
        parse_synthesis(
            json.dumps({"items": [{**_item("m1", "A公司内推码 111"), "merged": "yes", "sources": ["r1"]}]}, ensure_ascii=False),
            sources,
            references,
        )

    bad_refs = {"r1": {"id": "m1", "quote": "编造的摘录"}, "r2": {"id": "m2", "quote": "B公司内推码 222"}}
    with pytest.raises(ValueError, match="摘录与原文不符"):
        parse_synthesis(
            json.dumps({"items": [{**_item("m1", "编造的摘录"), "merged": True, "sources": ["r1", "r2"]}]}, ensure_ascii=False),
            sources,
            bad_refs,
        )


def test_completed_batch_count_excludes_validation_failures_and_handles_legacy_trace(tmp_path: Path) -> None:
    """进度统计必须与续跑共用成功判定：校验失败批次不得计入已完成（含新版与旧版 Trace）。"""

    from trivae.digest.generator import count_completed_batches

    database = tmp_path / "progress.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "有效经验一")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "有效经验二")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)

    # 1. 第 1 批通过，第 2 批连续两次摘录校验失败 -> 仅计 1 批
    calls = 0

    def fail_second_validation(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps({"items": [_item("m1", "有效经验一")]}, ensure_ascii=False)
        return json.dumps({"items": [_item("m2", "编造的不存在摘录")]}, ensure_ascii=False)

    dir_two = tmp_path / "two-batches"
    with pytest.raises(ValueError, match="摘录与原文不符"):
        asyncio.run(DigestGenerator(fail_second_validation).generate(snapshot, dir_two, run_id="r-two"))
    assert count_completed_batches(dir_two) == 1

    # 模拟不含 stage_verified 的旧版 Trace，仍应精准剔除校验失败的 batch-2
    legacy_lines = [
        line for line in (dir_two / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") != "stage_verified"
    ]
    (dir_two / "trace.jsonl").write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")
    assert count_completed_batches(dir_two) == 1

    # 2. 第 1 批引用其他批次中真实存在的原文（连续两次被拒）-> 批内作用域校验必须拦截，计 0 批
    dir_first_fail = tmp_path / "first-fail"
    with pytest.raises(ValueError, match="本批输入之外的来源"):
        asyncio.run(
            DigestGenerator(lambda _p: json.dumps({"items": [_item("m2", "有效经验二")]}, ensure_ascii=False)).generate(
                snapshot, dir_first_fail, run_id="r-first-fail"
            )
        )
    assert count_completed_batches(dir_first_fail) == 0

    # 3. 旧版续跑（batch-1 复用、batch-2 成功且无 stage_verified、batch-3 中断）-> 必须准确计 2 批
    _import(database, tmp_path, [make_message("c", 3, 2500, "有效经验三")], group="333", name="丙群")
    snap3 = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)
    dir_legacy_resume = tmp_path / "legacy-resume"
    step = 0

    def legacy_run(prompt: str) -> str:
        nonlocal step
        step += 1
        if step == 1:
            return '{"items":[]}'
        raise CompletionProviderError("HTTP 520 on batch-2")

    with pytest.raises(CompletionProviderError):
        asyncio.run(DigestGenerator(legacy_run).generate(snap3, dir_legacy_resume, run_id="r-leg"))
    step = 0

    def legacy_run2(prompt: str) -> str:
        nonlocal step
        step += 1
        if step == 1:
            return '{"items":[]}'
        raise CompletionProviderError("HTTP 520 on batch-3")

    with pytest.raises(CompletionProviderError):
        asyncio.run(DigestGenerator(legacy_run2).generate(snap3, dir_legacy_resume, run_id="r-leg", resume=True))
    # 剥离全部 stage_verified 模拟旧版生成器续跑产出的 Trace（仅保留 reused_completed_stage + response）
    stripped = [
        line for line in (dir_legacy_resume / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") != "stage_verified"
    ]
    (dir_legacy_resume / "trace.jsonl").write_text("\n".join(stripped) + "\n", encoding="utf-8")
    assert count_completed_batches(dir_legacy_resume) == 2

    # 4. 禁止 resume=False 覆盖已存在生成产物的目录
    with pytest.raises(FileExistsError):
        asyncio.run(DigestGenerator(lambda _p: '{"items":[]}').generate(snapshot, dir_two, run_id="r-overwrite"))


def test_normal_group_keeps_strict_tier_without_priority_groups_and_hides_unreferenced_priority(tmp_path: Path) -> None:
    """无重点群时普通群仍保持严审模式；未出现在报告引用中的重点群 ID 不写入报告。"""

    database = tmp_path / "normal-only.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "普通群经验")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "乙群经验")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)

    seen_prompts: list[str] = []

    def complete(prompt: str) -> str:
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            assert "普通群（严审模式）" in prompt
            return json.dumps({"items": [_item("m1", "普通群经验")]}, ensure_ascii=False)
        if len(seen_prompts) == 2:
            assert "普通群（严审模式）" in prompt
            return '{"items":[]}'
        assert "group_tier" in prompt
        return json.dumps({"items": [{**_item("m1", "普通群经验"), "sources": ["r1"]}]}, ensure_ascii=False)

    report = asyncio.run(
        DigestGenerator(complete).generate(
            snapshot, tmp_path / "out", run_id="normal-only", priority_session_ids={"qq:777"}
        )
    )
    assert len(seen_prompts) == 3
    assert report["priority_session_ids"] == []


def test_generator_emits_structured_progress_including_synthesis_and_reused_batches(tmp_path: Path) -> None:
    """分批与综合阶段持续上报进度，续跑准确统计复用批次数。"""

    database = tmp_path / "progress-cb.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "甲群项目经验")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "乙群实操经验")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)

    first_events: list[dict[str, object]] = []
    calls = 0

    def fail_on_second(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps({"items": [_item("m1", "甲群项目经验")]}, ensure_ascii=False)
        raise CompletionProviderError("HTTP 520 on batch-2")

    out_dir = tmp_path / "prog-run"
    with pytest.raises(CompletionProviderError):
        asyncio.run(DigestGenerator(fail_on_second).generate(snapshot, out_dir, run_id="prog", on_progress=first_events.append))
    assert any(e["phase"] == "batch" and e["batch_index"] == 1 and e["group"] == "甲群" and e["total"] == 3 for e in first_events)
    assert any(e["phase"] == "batch" and e["completed"] == 1 and e["total"] == 3 for e in first_events)

    resume_events: list[dict[str, object]] = []
    resume_calls = 0

    def complete_resume(prompt: str) -> str:
        nonlocal resume_calls
        resume_calls += 1
        if resume_calls == 1:
            return json.dumps({"items": [_item("m2", "乙群实操经验")]}, ensure_ascii=False)
        return json.dumps({"items": [{**_item("m1", "甲群项目经验"), "sources": ["r1"]}]}, ensure_ascii=False)

    asyncio.run(
        DigestGenerator(complete_resume).generate(
            snapshot, out_dir, run_id="prog", resume=True, on_progress=resume_events.append
        )
    )
    assert any(e["phase"] == "synthesis" and e["completed"] == 2 and e["total"] == 3 and e["reused_batches"] == 1 for e in resume_events)
    assert resume_events[-1]["phase"] == "finalizing" and resume_events[-1]["completed"] == 3 and resume_events[-1]["total"] == 3


def test_digest_retries_transient_provider_errors_with_backoff_and_fails_fast_on_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 限流、5xx 与中途断流自动退避重试并上报进度；402/401/quota/stops_inference 立即失败。"""
    import httpx
    from openai import APIStatusError

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "甲群有效经验")], group="111", name="甲群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)

    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("trivae.digest.generator.asyncio.sleep", fake_sleep)

    # 1) 第 1 次 429（带 Retry-After: 7）、第 2 次中途断流（status=200, stream_completed=False）、第 3 次成功
    attempts = 0
    progress: list[dict[str, object]] = []

    def flaky(_prompt: str) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            err = CompletionProviderError(
                "provider completion failed (HTTP 429)",
                CompletionObservation(transport={"status_code": 429, "error_type": "api_error", "stream_completed": False}),
            )
            err.__cause__ = APIStatusError(
                "rate limit",
                response=httpx.Response(
                    429, headers={"retry-after": "7"},
                    request=httpx.Request("POST", "https://api.megaseek.dev/v1/chat/completions"),
                ),
                body={"error": {"message": "Too many requests"}},
            )
            raise err
        if attempts == 2:
            raise CompletionProviderError(
                "provider stream failed (APIError)",
                CompletionObservation(transport={"status_code": 200, "error_type": "api_error", "stream_completed": False}),
            )
        return json.dumps({"items": [_item("m1", "甲群有效经验")]}, ensure_ascii=False)

    out_ok = tmp_path / "retry-ok"
    report = asyncio.run(
        DigestGenerator(flaky, retry_delays=(5.0, 15.0, 30.0)).generate(
            snapshot, out_ok, run_id="retry-ok", on_progress=progress.append
        )
    )
    assert attempts == 3
    assert len(report["items"]) == 1
    assert slept == [7.0, 15.0]
    assert any("7 秒后重试（1/3）" in str(e.get("message", "")) for e in progress)
    assert any("15 秒后重试（2/3）" in str(e.get("message", "")) for e in progress)
    trace_events = [json.loads(line) for line in (out_ok / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    retry_errors = [e for e in trace_events if e["event"] == "provider_error"]
    assert len(retry_errors) == 2 and [e["retry"] for e in retry_errors] == [1, 2]

    # 2) 不可重试错误（HTTP 402 余额不足、429 insufficient_quota/usage_limit_reached、stops_inference=True）零等待直接抛出
    terminal_cases = [
        CompletionProviderError("HTTP 402", CompletionObservation(transport={"status_code": 402, "error_code": "insufficient_balance_error"})),
        CompletionProviderError("HTTP 429 quota", CompletionObservation(transport={"status_code": 429, "error_code": "insufficient_quota"})),
        CompletionProviderError("HTTP 429 usage limit", CompletionObservation(transport={"status_code": 429, "error_code": "usage_limit_reached"})),
        CompletionProviderError("auth", CompletionObservation(transport={"status_code": 503}), stops_inference=True),
    ]
    for idx, terminal_err in enumerate(terminal_cases):
        slept.clear()
        calls = 0

        def fail_terminal(_prompt: str, *, err: CompletionProviderError = terminal_err) -> str:
            nonlocal calls
            calls += 1
            raise err

        with pytest.raises(CompletionProviderError):
            asyncio.run(DigestGenerator(fail_terminal, retry_delays=(5.0, 15.0)).generate(
                snapshot, tmp_path / f"term-{idx}", run_id=f"term-{idx}"
            ))
        assert calls == 1 and slept == []

    # 3) 多批综合阶段连续 503 耗尽重试预算：共调用 4 次、退避 [5, 15, 30]、上报综合重试进度，且已完成批次可续跑复用
    db2 = tmp_path / "multi.sqlite3"
    _import(db2, tmp_path, [make_message("g1", 1, 1000, "甲群有效实践")], group="111", name="甲群")
    _import(db2, tmp_path, [make_message("g2", 2, 1500, "乙群有效实践")], group="222", name="乙群")
    snap2 = read_digest_snapshot(db2, start_timestamp=0, end_timestamp=2000)
    slept.clear()
    synth_calls = 0
    synth_progress: list[dict[str, object]] = []
    batch_responses = iter([{"items": [_item("m1", "甲群有效实践")]}, {"items": [_item("m2", "乙群有效实践")]}])

    def fail_synthesis(prompt: str) -> str:
        nonlocal synth_calls
        if "以下是完整分批阅读" in prompt:
            synth_calls += 1
            raise CompletionProviderError(
                "provider completion failed (HTTP 503)",
                CompletionObservation(transport={"status_code": 503, "stream_completed": False}),
            )
        return json.dumps(next(batch_responses), ensure_ascii=False)

    out_synth = tmp_path / "synth-exhaust"
    with pytest.raises(CompletionProviderError, match="HTTP 503"):
        asyncio.run(
            DigestGenerator(fail_synthesis, retry_delays=(5.0, 15.0, 30.0)).generate(
                snap2, out_synth, run_id="synth-exhaust", on_progress=synth_progress.append
            )
        )
    assert synth_calls == 4
    assert slept == [5.0, 15.0, 30.0]
    assert any(e.get("phase") == "synthesis" and "重试（3/3）" in str(e.get("message", "")) for e in synth_progress)
    # 续跑只执行综合阶段，复用前两批
    resumed = Mock(return_value=json.dumps({"items": [{**_item("m1", "甲群有效实践"), "sources": ["r1"]}]}, ensure_ascii=False))
    final_report = asyncio.run(DigestGenerator(resumed).generate(snap2, out_synth, run_id="synth-exhaust", resume=True))
    assert resumed.call_count == 1 and len(final_report["items"]) == 1
