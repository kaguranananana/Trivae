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
    path = write_export(directory, f"群聊({group}).json", messages, chat_name=name, peer_uid=group, version="0.1.0")
    with SQLiteCanonicalStore(database) as store:
        summary = SharedImporter(store).import_paths((path,))
        assert not summary.has_errors


def _item(*handles: str) -> dict:
    return {"category": "practice", "title": "具体的实战经验", "summary": "部署方式有适用条件。",
            "why_it_matters": "可以结合实际项目判断。", "action": "阅读原始讨论。",
            "sources": list(handles)}


def test_incremental_snapshot_keeps_late_messages_and_old_reply_parent(tmp_path: Path) -> None:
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


@pytest.mark.parametrize("kind", ["unknown_source", "rewritten_dict_source", "bad_json"])
def test_generator_exposes_invalid_model_output_and_keeps_raw_trace(tmp_path: Path, kind: str) -> None:
    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "真实原文")])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    if kind == "bad_json":
        response = "not json"
    elif kind == "unknown_source":
        response = json.dumps({"items": [_item("missing")]}, ensure_ascii=False)
    else:
        response = json.dumps(
            {"items": [{**_item("m1"), "sources": [{"id": "m1", "quote": "改写后的摘录"}]}]},
            ensure_ascii=False,
        )
    directory = tmp_path / "report"
    with pytest.raises(ValueError):
        asyncio.run(DigestGenerator(lambda prompt: response).generate(snapshot, directory, run_id="test"))
    assert json.loads((directory / "trace.jsonl").read_text().splitlines()[-1])["content"] == response
    assert not (directory / "report.json").exists()


def test_grouped_digest_preserves_discussion_and_prioritizes_related_links(tmp_path: Path) -> None:
    from html.parser import HTMLParser

    class DigestMarkup(HTMLParser):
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
    original = "支持使用 https://example.com/project?a=1&b=2\n实际参数是单进程，每次处理两百条。"
    _import(database, tmp_path, [make_message("one", 1, 1000, original),
                                 make_message("reply", 2, 1200, "暂时不推荐 <script>bad()</script>", reply_to="one"),
                                 make_message("other", 3, 1300, "其他无关话题 https://example.com/unrelated")])
    _import(database, tmp_path, [make_message("two", 1, 1500, "另一群讨论了面试复盘")],
            group="67890", name="另一个群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    responses = iter([
        {"items": [_item("m1", "m2")]},
        {"items": [{**_item("m4"), "title": "面试复盘的讨论"}]},
        {"items": [{**_item("m1", "m2"),
                    "summary": "项目用来处理消息。支持使用，但也有暂时不推荐的不同意见 <script>bad()</script>。"
                               "\n\n实际参数是单进程，每次处理两百条。仍需按具体条件判断。"},
                   {**_item("m4"), "title": "面试复盘的讨论"}]},
    ])
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        if len(calls) == 3:
            material = json.loads(prompt.rsplit("\n", 1)[-1])
            assert material["source_excerpts"][0]["text"] == original
            assert material["items"][0]["group"] == "技术群"
            assert material["items"][0]["sources"] == ["m1", "m2"]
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
            assert reference["quote"] == report["sources"][reference["id"]]["text"]


def test_synthesis_rejects_mixing_sources_from_different_groups(tmp_path: Path) -> None:
    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "支持这个方案")])
    _import(database, tmp_path, [make_message("two", 2, 1500, "反对这个方案")], group="67890", name="另一个群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}
    response = json.dumps({"items": [_item("m1", "m2")]})
    with pytest.raises(ValueError, match="混合了不同群"):
        parse_synthesis(response, sources, ("m1", "m2"))


def test_resource_url_stops_before_chinese_text_following_domain(tmp_path: Path) -> None:
    database = tmp_path / "chat.sqlite3"
    original = "https://vreport.tri4t.xyz这是我的"
    _import(database, tmp_path, [make_message("one", 1, 1000, original)])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    report = asyncio.run(DigestGenerator(lambda prompt: json.dumps({"items": [_item("m1")]})).generate(
        snapshot, tmp_path / "report", run_id="url"))
    _, text, document = render_digest(report)
    assert "href='https://vreport.tri4t.xyz'" in document
    assert "href='https://vreport.tri4t.xyz这是我的'" not in document
    assert "- https://vreport.tri4t.xyz\n" in text
    assert report["items"][0]["sources"][0]["quote"] == original


def test_empty_digest_makes_no_model_request(tmp_path: Path) -> None:
    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    complete = Mock(side_effect=AssertionError("empty window must not call model"))
    report = asyncio.run(DigestGenerator(complete).generate(snapshot, tmp_path / "report", run_id="test"))
    assert report["items"] == [] and report["batch_count"] == 0
    assert "没有新增" in render_digest(report)[1]


def test_old_context_only_items_are_filtered_deterministically_without_failing_valid_siblings(tmp_path: Path) -> None:
    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("old", 1, 1000, "旧方案"),
                                 make_message("new", 2, 3000, "有新进展", reply_to="old"),
                                 make_message("fresh", 3, 3500, "本期独立干货")])
    snapshot = read_digest_snapshot(database, start_timestamp=2000, end_timestamp=4000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}
    old = next(item for item in sources.values() if item.context_only)
    new = next(item for item in sources.values() if item.message.source_message_id == "new")
    fresh = next(item for item in sources.values() if item.message.source_message_id == "fresh")

    assert parse_items(json.dumps({"items": [_item(old.handle)]}, ensure_ascii=False), sources) == []

    mixed = parse_items(
        json.dumps({"items": [
            {**_item(old.handle), "title": "旧上下文条目"},
            {**_item(old.handle, new.handle, new.handle), "title": "含旧上下文的新进展"},
            {**_item(fresh.handle), "title": "本期独立条目"},
        ]}, ensure_ascii=False),
        sources,
    )
    assert [item["title"] for item in mixed] == ["含旧上下文的新进展", "本期独立条目"]
    assert [src["id"] for src in mixed[0]["sources"]] == [old.handle, new.handle]

    with pytest.raises(ValueError, match="本批输入之外的来源"):
        parse_items(json.dumps({"items": [_item(old.handle, "m999")]}, ensure_ascii=False), sources)


def test_failed_mail_keeps_checkpoint_and_explicit_resend_reuses_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "真实原文")])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    directory = tmp_path / "report"
    report = asyncio.run(DigestGenerator(lambda prompt: json.dumps({"items": [_item("m1")]})).generate(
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
    import socket

    import trivae.digest.mail as mail

    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 27, 22, 30, tzinfo=TIMEZONE)
    _import(database, tmp_path, [make_message("one", 1, int(now.timestamp() * 1000) - 1000, "真实经验")])
    generated = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
        generated.append(run_id)
        snapshot = read_digest_snapshot(database, start_timestamp=start, end_timestamp=end, after_revision=after_revision)
        return await DigestGenerator(lambda prompt: json.dumps({"items": [_item("m1")]})).generate(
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
        return json.dumps({"items": [{**_item("m1", "m2"),
                                     "summary": "@张三&A 推荐了部署教程，@Bob 按教程完成了部署（联系 mail@Bob.com 不应高亮）。"}]}, ensure_ascii=False)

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
    from trivae.digest.render import _format_text_with_speakers, _paragraphs

    formatted = _format_text_with_speakers(
        "@Alice_dev 和 @张三丰 和 `@Alice` 和 ```\n@张三\n``` 与 @Alice.com，真实：@Alice、@张三 分享。",
        ["Alice", "张三"],
    )
    assert formatted.count("<span ") == 2
    assert "@Alice</span>、@张三" not in formatted
    assert "@Alice</span>" in formatted and "@张三</span>" in formatted
    assert "@Alice_dev" in formatted and "@张三丰" in formatted and "`@Alice`" in formatted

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
            **_item("m2", "m3"),
            "summary": "@明哥 分享了工具，并有补充步骤。",
        }]}, ensure_ascii=False)

    report = asyncio.run(DigestGenerator(complete).generate(snapshot, tmp_path / "out", run_id="rename"))
    assert "明哥" in prompts[0]
    assert "u-noname" not in prompts[0]
    assert "未知发言人" in prompts[0]
    assert report["sources"]["m2"]["sender"] == "明哥"
    assert report["sources"]["m3"]["sender"] == "未知发言人"
    _, _, html_doc = render_digest(report)
    assert "@明哥</span>" in html_doc
    assert "u-noname" not in html_doc


def test_catch_up_preserves_real_cutoff_and_leaves_today_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 27, 12, tzinfo=TIMEZONE)
    _import(database, tmp_path, [make_message("one", 1, int(now.timestamp()*1000)-1000, "可复用经验")])
    snapshots = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
        snapshot = read_digest_snapshot(database, start_timestamp=start, end_timestamp=end, after_revision=after_revision)
        snapshots.append(snapshot)
        excerpt = make_excerpts(snapshot)[0]
        return await DigestGenerator(lambda prompt: json.dumps({"items": [_item(excerpt.handle)]})).generate(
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
            completion = Mock(return_value=json.dumps({"items": [_item(excerpt.handle)]}))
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
    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 24, 22, 33, tzinfo=TIMEZONE)
    stamp = int((now - timedelta(hours=2)).timestamp() * 1000)
    _import(database, tmp_path, [make_message("one", 1, stamp, "真实原文")])
    snapshots = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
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
    database = tmp_path / "missing.sqlite3"
    assert main(["digest", "status", "--database", str(database)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "not_initialized"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("hour,exit_code,expected", [(22, 0, 1), (10, 0, 0), (22, 75, 0), (22, 1, 0)])
def test_only_successful_evening_import_dispatches_independent_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hour: int, exit_code: int, expected: int,
) -> None:
    import trivae.interfaces.import_once_cli as command

    class Clock(datetime):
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
    for key in ("TRIVAE_SMTP_HOST", "TRIVAE_SMTP_USERNAME", "TRIVAE_SMTP_PASSWORD", "TRIVAE_MAIL_FROM", "TRIVAE_MAIL_TO"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="邮件配置缺失"):
        main(["digest", "run"])
    assert not list(tmp_path.iterdir())


def test_initial_generation_failure_does_not_lose_previous_window_on_next_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "chat.sqlite3"
    now = datetime(2026, 10, 24, 22, 33, tzinfo=TIMEZONE)
    stamp = int((now - timedelta(hours=12)).timestamp() * 1000)
    _import(database, tmp_path, [make_message("missed", 1, stamp, "失败后仍需覆盖的正文")])
    snapshots = []

    async def generate(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                       after_revision: int | None = None) -> dict:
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
    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "实际使用体验")])
    _import(database, tmp_path, [make_message("two", 2, 1500, "另一种体验")], group="67890")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    responses = iter([{"items": [_item("m1")]}, {"items": [_item("m2")]}])

    def complete(prompt: str) -> str:
        if "以下是完整分批阅读" in prompt:
            raise CompletionProviderError("HTTP_520", CompletionObservation(transport={"status_code": 520}))
        return json.dumps(next(responses), ensure_ascii=False)

    directory = tmp_path / "report"
    with pytest.raises(CompletionProviderError):
        asyncio.run(DigestGenerator(complete, retry_delays=()).generate(snapshot, directory, run_id="one"))
    resumed = Mock(return_value=json.dumps({"items": [_item("m1")]}))
    report = asyncio.run(DigestGenerator(resumed).generate(snapshot, directory, run_id="one", resume=True))
    assert resumed.call_count == 1 and report["batch_count"] == 2
    events = [json.loads(line) for line in (directory / "trace.jsonl").read_text().splitlines()]
    assert sum(event["event"] == "request" for event in events) == 4
    assert sum(event["event"] == "response" for event in events) == 3
    assert sum(event["event"] == "reused_completed_stage" for event in events) == 2
    assert next(event for event in events if event["event"] == "provider_error")["observation"]["transport"]["status_code"] == 520


def test_resume_does_not_mix_saved_batches_with_a_changed_snapshot(tmp_path: Path) -> None:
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
    database = tmp_path / "chat.sqlite3"
    text = "默认不应该是存浏览器缓存里吗。"
    _import(database, tmp_path, [make_message("one", 1, 1000, text), make_message("two", 2, 1500, "未被召回的消息")])
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}
    content = json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
    items = parse_synthesis(content, sources, ("m1",))
    assert items[0]["sources"] == [{"id": "m1", "quote": text}]
    old_output = json.dumps(
        {"items": [{**_item("m1"), "sources": [{"id": "m1", "quote": text.replace("里", "")}]}]},
        ensure_ascii=False,
    )
    with pytest.raises(ValueError, match="候选之外的编号"):
        parse_synthesis(old_output, sources, ("m1",))
    with pytest.raises(ValueError, match="候选之外的编号"):
        parse_synthesis(json.dumps({"items": [_item("m2")]}, ensure_ascii=False), sources, ("m1",))


@pytest.mark.parametrize("proxy_status", [200, 503])
def test_explicit_mail_proxy_avoids_failed_local_dns_and_preserves_tls(
    monkeypatch: pytest.MonkeyPatch, proxy_status: int,
) -> None:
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
    database = tmp_path / "canonical.sqlite3"
    stamp = int(datetime(2026, 12, 21, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000)
    _import(database, tmp_path, [make_message("m1", 1, stamp, "实测报告：算力对比数据参考")])
    snapshot = read_digest_snapshot(database, start_timestamp=stamp - 60_000, end_timestamp=stamp + 60_000)
    excerpts = make_excerpts(snapshot)
    sources = {item.handle: item for item in excerpts}

    broken_batch = (
        '{"items":[{"category":"practice","title":"算力数据","summary":"正文说明。",'
        '"why_it_matters":"可作为了解算力分布的数据参考"。","action":"",'
        '"sources":["m1"]}]}'
    )
    items = parse_items(broken_batch, sources)
    assert len(items) == 1
    assert items[0]["why_it_matters"] == '可作为了解算力分布的数据参考"。'
    assert items[0]["sources"] == [{"id": "m1", "quote": "实测报告：算力对比数据参考"}]

    broken_synthesis = (
        '{"items":[{"category":"practice","title":"算力数据","summary":"综合"要点"说明。",'
        '"why_it_matters":"有参考价值","action":"","sources":["m1"]}]}'
    )
    synthesized = parse_synthesis(broken_synthesis, sources, ("m1",))
    assert len(synthesized) == 1
    assert synthesized[0]["summary"] == '综合"要点"说明。'

    with pytest.raises(json.JSONDecodeError):
        parse_items('{"items":[{"category":"practice","title":"截断', sources)


def test_generator_retries_once_on_validation_error_and_preserves_resume(tmp_path: Path) -> None:
    database = tmp_path / "canonical.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "实际经验一")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "实际经验二")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)
    directory = tmp_path / "report"
    prompts: list[str] = []

    def first_run(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            return json.dumps({"items": [_item("m999")]}, ensure_ascii=False)
        if len(prompts) == 2:
            assert "本批输入之外的来源" in prompt and "m999" in prompt
            return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
        if len(prompts) == 3:
            return json.dumps({"items": [_item("m2")]}, ensure_ascii=False)
        raise CompletionProviderError("HTTP 520 during synthesis")

    with pytest.raises(CompletionProviderError, match="520"):
        asyncio.run(DigestGenerator(first_run).generate(snapshot, directory, run_id="retry-run"))
    assert len(prompts) == 4

    resumed = Mock(return_value=json.dumps({"items": [_item("m1")]}, ensure_ascii=False))
    report = asyncio.run(DigestGenerator(resumed).generate(snapshot, directory, run_id="retry-run", resume=True))
    assert resumed.call_count == 1
    assert len(report["items"]) == 1


@pytest.mark.parametrize("second_failure", ["validation", "provider"])
def test_resume_re_requests_batch_whose_retry_also_failed_while_reusing_earlier_batches(
    tmp_path: Path, second_failure: str
) -> None:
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
            return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
        if calls == 2:
            return json.dumps({"items": [_item("m998")]}, ensure_ascii=False)
        if second_failure == "provider":
            raise CompletionProviderError("HTTP 520 on retry")
        return json.dumps({"items": [_item("m999")]}, ensure_ascii=False)

    expected_exc = CompletionProviderError if second_failure == "provider" else ValueError
    with pytest.raises(expected_exc):
        asyncio.run(DigestGenerator(failing_run).generate(snapshot, directory, run_id="retry-fail"))
    assert calls == 3

    resumed_calls: list[str] = []

    def resumed_run(prompt: str) -> str:
        resumed_calls.append(prompt)
        if len(resumed_calls) == 1:
            return json.dumps({"items": [_item("m2")]}, ensure_ascii=False)
        return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)

    report = asyncio.run(DigestGenerator(resumed_run).generate(snapshot, directory, run_id="retry-fail", resume=True))
    assert len(resumed_calls) == 2 and len(report["items"]) == 1
    events = [json.loads(line) for line in (directory / "trace.jsonl").read_text().splitlines()]
    reused = [event["stage"] for event in events if event["event"] == "reused_completed_stage"]
    assert reused == ["batch-1"]


def test_resume_reuses_legacy_trace_without_validated_events(tmp_path: Path) -> None:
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
            return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
        raise CompletionProviderError("HTTP 520 on batch-2")

    with pytest.raises(CompletionProviderError):
        asyncio.run(DigestGenerator(first_run).generate(snapshot, directory, run_id="legacy"))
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
            return json.dumps({"items": [_item("m2")]}, ensure_ascii=False)
        return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)

    report = asyncio.run(DigestGenerator(resumed_run).generate(snapshot, directory, run_id="legacy", resume=True))
    assert resumed_calls == 2 and len(report["items"]) == 1


def test_make_excerpts_skips_unreplied_media_placeholders_but_keeps_replied_and_text(tmp_path: Path) -> None:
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

    only_media_db = tmp_path / "only_media.sqlite3"
    _import(only_media_db, tmp_path, [make_message("p1", 1, 1000, "[图片]"), make_message("p2", 2, 2000, "[语音]")])
    only_media_snapshot = read_digest_snapshot(only_media_db, start_timestamp=0, end_timestamp=3000)
    complete = Mock(side_effect=AssertionError("placeholder-only window must not call model"))
    report = asyncio.run(DigestGenerator(complete).generate(only_media_snapshot, tmp_path / "empty_out", run_id="ph"))
    assert report["items"] == [] and report["batch_count"] == 0


def test_compact_batch_format_elides_redundant_metadata_and_links_in_batch_replies(tmp_path: Path) -> None:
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
    assert "m2 15:23" not in rendered
    assert "->m1: 同分钟回复实测可用" in rendered
    assert ":\n第一行说明\n第二行细节\n" in rendered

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
                return CompletionResult(content=json.dumps({"items": [_item("m999")]}, ensure_ascii=False))
            if call_idx == 1:
                return CompletionResult(content=json.dumps({"items": [_item("m1")]}, ensure_ascii=False))
            if call_idx == 2:
                return CompletionResult(content=json.dumps({"items": [_item("m2")]}, ensure_ascii=False))
            return CompletionResult(
                content=json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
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
    from trivae.digest.generator import _render_batch_text

    database = tmp_path / "reverse_order.sqlite3"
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

    exact_len = len(rendered)
    assert len(make_batches(excerpts, batch_chars=exact_len)) == 1
    split_batches = make_batches(excerpts, batch_chars=exact_len - 1)
    assert len(split_batches) == 2
    for batch in split_batches:
        assert len(_render_batch_text(batch)) <= exact_len - 1


def test_digest_group_exclusion_from_control_store_and_incremental_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    from trivae.digest.prompts import _BATCH_RECALL_INSTRUCTIONS, _SINGLE_BATCH_INSTRUCTIONS

    multi_db = tmp_path / "multi.sqlite3"
    _import(multi_db, tmp_path, [make_message("a", 1, 1000, "甲群项目经验：参数 timeout=30s 实测稳定")], group="111", name="甲群")
    _import(multi_db, tmp_path, [make_message("b", 2, 2000, "乙群实操经验")], group="222", name="乙群")
    multi_snap = read_digest_snapshot(multi_db, start_timestamp=0, end_timestamp=3000)
    multi_prompts: list[str] = []

    def multi_complete(prompt: str) -> str:
        multi_prompts.append(prompt)
        if len(multi_prompts) == 1:
            return json.dumps({"items": [{**_item("m1"), "summary": "精炼候选摘要"}]}, ensure_ascii=False)
        if len(multi_prompts) == 2:
            return json.dumps({"items": [{**_item("m2"), "summary": "乙群候选摘要"}]}, ensure_ascii=False)
        return json.dumps({"items": [{
            **_item("m1"),
            "summary": "最终综合精修正文：完整说明参数 timeout=30s 的适用条件与实测结果。",
        }]}, ensure_ascii=False)

    multi_report = asyncio.run(DigestGenerator(multi_complete).generate(multi_snap, tmp_path / "multi-out", run_id="multi"))
    assert len(multi_prompts) == 3
    assert multi_prompts[0].startswith(_BATCH_RECALL_INSTRUCTIONS)
    assert multi_prompts[1].startswith(_BATCH_RECALL_INSTRUCTIONS)
    assert multi_report["items"][0]["summary"].startswith("最终综合精修正文")
    assert multi_report["items"][0]["sources"] == [{"id": "m1", "quote": "甲群项目经验：参数 timeout=30s 实测稳定"}]

    single_db = tmp_path / "single.sqlite3"
    _import(single_db, tmp_path, [make_message("a", 1, 1000, "单批实操经验")], group="111", name="甲群")
    single_snap = read_digest_snapshot(single_db, start_timestamp=0, end_timestamp=2000)
    single_prompts: list[str] = []

    def single_complete(prompt: str) -> str:
        single_prompts.append(prompt)
        return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)

    asyncio.run(DigestGenerator(single_complete).generate(single_snap, tmp_path / "single-out", run_id="single"))
    assert len(single_prompts) == 1
    assert single_prompts[0].startswith(_SINGLE_BATCH_INSTRUCTIONS)


def test_resume_succeeds_after_live_messages_outside_window_and_preserves_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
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
                return CompletionResult(json.dumps({"items": [_item("m1")]}, ensure_ascii=False))
            if "乙群" in prompt:
                if fail_second:
                    raise CompletionProviderError("transient", CompletionObservation(transport={"status_code": 502}))
                return CompletionResult(json.dumps({"items": [_item("m2")]}, ensure_ascii=False))
            return CompletionResult(json.dumps({"items": [_item("m1")]}, ensure_ascii=False))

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

    _import(database, tmp_path, [make_message("after", 3, 3000, "窗口后的新消息")], group="111", name="甲群")
    fail_second = False
    report = asyncio.run(
        bootstrap.generate_report(database, directory, run_id="run-live", start=0, end=2000, resume=True)
    )
    assert len(calls) == 4
    assert report["revision"] == initial_rev
    next_snap = read_digest_snapshot(database, start_timestamp=2000, end_timestamp=5000, after_revision=report["revision"])
    assert [msg.source_message_id for msg in next_snap.messages] == ["after"]

    _import(database, tmp_path, [make_message("late-inside", 4, 1800, "窗口内迟到补录")], group="111", name="甲群")
    with pytest.raises(ValueError, match="日报数据快照已经变化"):
        asyncio.run(
            bootstrap.generate_report(database, directory, run_id="run-live", start=0, end=2000, resume=True)
        )


def test_incremental_resume_pins_saved_revision_and_keeps_newer_changes_for_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    res1 = asyncio.run(bootstrap.run_daily_digest(database, state_path, tmp_path / "out", settings, now=now))
    assert res1["status"] == "sent"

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

    _import(database, tmp_path, [make_message("day3-early", 4, t2 + 60_000, "续跑前实时入库消息")], group="111", name="甲群")
    fail_day2 = False
    calls_before_resume = calls
    res2 = asyncio.run(
        bootstrap.resume_and_deliver_report(database, state_path, failed_run["run_id"], settings)
    )
    assert res2["status"] == "sent"
    assert calls - calls_before_resume == 1

    state = SQLiteDigestState(state_path)
    sent_day2 = state.get(failed_run["run_id"])
    state.close()
    assert sent_day2["through_revision"] == saved_rev

    day3_snap = read_digest_snapshot(
        database, start_timestamp=0, end_timestamp=t2 + 120_000, after_revision=sent_day2["through_revision"]
    )
    assert [msg.source_message_id for msg in day3_snap.messages] == ["day3-early"]


def test_priority_group_orders_batches_injects_preferences_and_sorts_output(tmp_path: Path) -> None:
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
            assert "当前群：奶龙群" in prompt
            assert "重点关注群（精读模式）" in prompt
            assert "关注资源链接，跳过游戏排障" in prompt
            return json.dumps({"items": [
                {**_item("m3"), "category": "tools", "title": "路由检测工具"},
                {**_item("m4"), "category": "career", "title": "B公司内推"},
            ]}, ensure_ascii=False)
        if len(prompts) == 2:
            assert "当前群：普通群" in prompt
            assert "普通群（严审模式）" in prompt
            assert "关注资源链接，跳过游戏排障" in prompt
            return json.dumps({"items": [
                {**_item("m1"), "category": "tools", "title": "普通群工具"},
                {**_item("m2"), "category": "career", "title": "A公司内推"},
            ]}, ensure_ascii=False)
        material = json.loads(prompt.rsplit("\n", 1)[-1])
        tiers = {cand["title"]: cand["group_tier"] for cand in material["items"]}
        assert tiers == {"路由检测工具": "priority", "B公司内推": "priority", "普通群工具": "normal", "A公司内推": "normal"}
        return json.dumps({"items": [
            {**_item("m1"), "category": "tools", "title": "普通群工具"},
            {
                "category": "career", "merged": True, "title": "秋招内推速递",
                "summary": "- A公司：https://example.com/a 内推码 AAA\n- B公司：https://example.com/b 内推码 BBB",
                "why_it_matters": "集中查看内推入口。", "action": "按需投递。",
                "sources": ["m4", "m2"],
            },
            {**_item("m3"), "category": "tools", "title": "路由检测工具"},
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
    database = tmp_path / "merged.sqlite3"
    _import(database, tmp_path, [make_message("one", 1, 1000, "A公司内推码 111")], group="111", name="群A")
    _import(database, tmp_path, [make_message("two", 2, 1500, "B公司内推码 222")], group="222", name="群B")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)
    sources = {item.handle: item for item in make_excerpts(snapshot)}

    merged_ok = parse_synthesis(
        json.dumps({"items": [{**_item("m1", "m2"), "merged": True}]}, ensure_ascii=False),
        sources,
        ("m1", "m2"),
    )
    assert len(merged_ok) == 1 and merged_ok[0]["merged"] is True
    assert merged_ok[0]["sources"] == [
        {"id": "m1", "quote": "A公司内推码 111"},
        {"id": "m2", "quote": "B公司内推码 222"},
    ]

    with pytest.raises(ValueError, match="merged 字段必须为布尔值"):
        parse_synthesis(
            json.dumps({"items": [{**_item("m1"), "merged": "yes"}]}, ensure_ascii=False),
            sources,
            ("m1", "m2"),
        )

    with pytest.raises(ValueError, match="候选编号不在快照中"):
        parse_synthesis(
            json.dumps({"items": [{**_item("m1"), "merged": True}]}, ensure_ascii=False),
            sources,
            ("m999",),
        )


def test_completed_batch_count_excludes_validation_failures_and_handles_legacy_trace(tmp_path: Path) -> None:
    from trivae.digest.generator import count_completed_batches

    database = tmp_path / "progress.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "有效经验一")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "有效经验二")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)

    calls = 0

    def fail_second_validation(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
        return json.dumps({"items": [_item("m999")]}, ensure_ascii=False)

    dir_two = tmp_path / "two-batches"
    with pytest.raises(ValueError, match="本批输入之外的来源"):
        asyncio.run(DigestGenerator(fail_second_validation).generate(snapshot, dir_two, run_id="r-two"))
    assert count_completed_batches(dir_two) == 1

    legacy_lines = [
        line for line in (dir_two / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") != "stage_verified"
    ]
    (dir_two / "trace.jsonl").write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")
    assert count_completed_batches(dir_two) == 1

    dir_first_fail = tmp_path / "first-fail"
    with pytest.raises(ValueError, match="本批输入之外的来源"):
        asyncio.run(
            DigestGenerator(lambda _p: json.dumps({"items": [_item("m2")]}, ensure_ascii=False)).generate(
                snapshot, dir_first_fail, run_id="r-first-fail"
            )
        )
    assert count_completed_batches(dir_first_fail) == 0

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
    stripped = [
        line for line in (dir_legacy_resume / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") != "stage_verified"
    ]
    (dir_legacy_resume / "trace.jsonl").write_text("\n".join(stripped) + "\n", encoding="utf-8")
    assert count_completed_batches(dir_legacy_resume) == 2

    with pytest.raises(FileExistsError):
        asyncio.run(DigestGenerator(lambda _p: '{"items":[]}').generate(snapshot, dir_two, run_id="r-overwrite"))


def test_normal_group_keeps_strict_tier_without_priority_groups_and_hides_unreferenced_priority(tmp_path: Path) -> None:
    database = tmp_path / "normal-only.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "普通群经验")], group="111", name="甲群")
    _import(database, tmp_path, [make_message("b", 2, 2000, "乙群经验")], group="222", name="乙群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=3000)

    seen_prompts: list[str] = []

    def complete(prompt: str) -> str:
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            assert "普通群（严审模式）" in prompt
            return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
        if len(seen_prompts) == 2:
            assert "普通群（严审模式）" in prompt
            return '{"items":[]}'
        assert "group_tier" in prompt
        return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)

    report = asyncio.run(
        DigestGenerator(complete).generate(
            snapshot, tmp_path / "out", run_id="normal-only", priority_session_ids={"qq:777"}
        )
    )
    assert len(seen_prompts) == 3
    assert report["priority_session_ids"] == []


def test_generator_emits_structured_progress_including_synthesis_and_reused_batches(tmp_path: Path) -> None:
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
            return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)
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
            return json.dumps({"items": [_item("m2")]}, ensure_ascii=False)
        return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)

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
    import httpx
    from openai import APIStatusError

    database = tmp_path / "chat.sqlite3"
    _import(database, tmp_path, [make_message("a", 1, 1000, "甲群有效经验")], group="111", name="甲群")
    snapshot = read_digest_snapshot(database, start_timestamp=0, end_timestamp=2000)

    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("trivae.digest.generator.asyncio.sleep", fake_sleep)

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
        return json.dumps({"items": [_item("m1")]}, ensure_ascii=False)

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

    db2 = tmp_path / "multi.sqlite3"
    _import(db2, tmp_path, [make_message("g1", 1, 1000, "甲群有效实践")], group="111", name="甲群")
    _import(db2, tmp_path, [make_message("g2", 2, 1500, "乙群有效实践")], group="222", name="乙群")
    snap2 = read_digest_snapshot(db2, start_timestamp=0, end_timestamp=2000)
    slept.clear()
    synth_calls = 0
    synth_progress: list[dict[str, object]] = []
    batch_responses = iter([{"items": [_item("m1")]}, {"items": [_item("m2")]}])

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
    resumed = Mock(return_value=json.dumps({"items": [_item("m1")]}, ensure_ascii=False))
    final_report = asyncio.run(DigestGenerator(resumed).generate(snap2, out_synth, run_id="synth-exhaust", resume=True))
    assert resumed.call_count == 1 and len(final_report["items"]) == 1


def test_fast_completion_reasoning_effort_uses_lowest_declared_capability() -> None:
    from trivae.config.settings import ModelSettings
    from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

    def _effort_for(
        *,
        provider: str = "openai-compatible",
        model_name: str = "custom-flash",
        supported: tuple[str, ...] = (),
        configured: str | None = None,
    ) -> str | None:
        settings = ModelSettings(
            api_key="test-key",
            base_url="https://example.com/v1",
            provider=provider,
            model_name=model_name,
            max_turns=4,
            model_context_window_tokens=128_000,
            reasoning_effort=configured,
            supported_reasoning_efforts=supported,
        )
        adapter = OpenAIAgentsRuntimeAdapter(settings=settings)
        return adapter.fast_completion_reasoning_effort()

    assert _effort_for(supported=("none", "low", "high")) == "none"
    assert _effort_for(supported=("none", "low", "high"), configured="high") == "none"
    assert _effort_for(supported=("minimal", "low", "high")) == "minimal"
    assert _effort_for(supported=("low", "high")) == "low"
    assert _effort_for(supported=("high", "max"), configured="high") == "high"
    assert _effort_for(supported=(), configured="low") == "low"
    assert _effort_for(supported=()) is None
    assert _effort_for(provider="deepseek", model_name="deepseek-flash", supported=("low", "high")) == "none"
