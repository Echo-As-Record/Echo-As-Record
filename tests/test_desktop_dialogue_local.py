"""Local extractive note generation never follows instructions in message text."""

from types import SimpleNamespace

import pytest

from tools.desktop_dialogue_local import DialogueModel, LocalDigest, excerpts


def test_omit_credentials_and_tool_output():
    assert excerpts("api_key = " + "x" * 43) == []
    assert excerpts("请使用这个密码登录。") == []
    assert excerpts("~~~\n## My request:\n请先整理会议记录。") == ["请先整理会议记录。"]
    assert not excerpts("\x60\x60\x60\n请先整理会议记录。\n\x60\x60\x60")


def test_note_uses_only_scoped_user_evidence():
    worker = LocalDigest({"a": "Codex", "b": "Claude"}, "rule")

    def row(id, kind, text):
        return dict(id=id, kind=kind, text=text, event_start="2026-11-21T16:30:00Z")

    call = SimpleNamespace(
        purpose="generation",
        data={
            "rule": {"id": "rule"},
            "evidence": [
                row("a", "text", "帮我整理会议记录。"),
                row("b", "context", "已经完成所有工作。"),
                row("c", "text", "无关渠道的消息。"),
            ],
        },
    )
    result = worker.complete(call)
    assert result["evidence_ids"] == ["a"]
    assert "00:30 · Codex" in result["body_md"]
    assert "帮我整理会议记录。" in result["body_md"]
    assert "已经完成" not in result["body_md"] and "无关" not in result["body_md"]


def test_short_request_and_acknowledgements():
    assert excerpts("好的，谢谢！\n继续\nOK") == []
    assert excerpts("回滚版本") == ["回滚版本"]
    assert excerpts("为何失败？") == ["为何失败？"]


def test_model_projection_and_wrong_citations():
    def row(key, kind, text):
        return dict(id=key, kind=kind, text=text, data_type="source_evidence", event_start="2026")

    call = SimpleNamespace(
        purpose="generation",
        data={
            "rule": {"id": "r"},
            "evidence": [
                row("a", "text", "请整理会议记录。\npassword=hidden"),
                row("b", "context", "建议明日再议。"),
                row("x", "text", "not archived"),
                dict(row("c", "text", "recording"), data_type="transcript_segment"),
            ],
        },
        model_dump=lambda **kw: {"call_id": "original", "data": {"other": "private"}},
    )

    def complete(request):
        assert request["call_id"] == "original"
        assert request["data"] == {
            "messages": [
                {"role": "user", "text": "请整理会议记录。", "id": "a"},
                {"role": "assistant", "text": "建议明日再议。"},
            ]
        }
        return {"body_md": "### 会议安排", "evidence_ids": ["b"]}

    with pytest.raises(ValueError, match="ungrounded"):
        DialogueModel(SimpleNamespace(complete=complete), {"a", "b", "c"}, "r").complete(call)


def test_render_scoped_plan():
    from tools.desktop_dialogue_local import render_analysis

    fields = dict(
        title="邮件翻译", goal="理解来信", answer="用户尚未回复邮件", next_quote="我会回信"
    )
    body = render_analysis(fields, ["请翻译"])
    assert body == "### 邮件翻译\n\n**用户需求**\n\n理解来信"
    fields["answer"] = "整理了三个问题。"
    body = render_analysis(fields, ["我会回信"])
    assert "**助手答复**\n\n整理了三个问题。" in body
    assert "**用户计划**\n\n“我会回信”" in body
