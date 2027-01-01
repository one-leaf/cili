"""Tests for 编辑器上下文 / 附件：格式化、_build_user_input、排队合并。"""

from core.editor_context import (
    MAX_SELECTION_CHARS,
    expand_file_mentions,
    format_attachment,
)
from core.turn.turn_queue import QueuedTurn, merge_queued_turns


class TestFormatAttachment:
    def test_file_only(self):
        block = format_attachment({"path": "src/a.py"})
        assert block["type"] == "text"
        assert block["text"] == "<ide_opened_file>src/a.py</ide_opened_file>"
        assert "selected lines" not in block["text"]
        assert block["_meta"]["attachment"]["path"] == "src/a.py"

    def test_path_is_xml_escaped(self):
        block = format_attachment({"path": "a&b/</ide_opened_file>.py"})
        assert block["text"] == (
            "<ide_opened_file>a&amp;b/&lt;/ide_opened_file&gt;.py</ide_opened_file>"
        )
        assert block["_meta"]["attachment"]["path"] == "a&b/</ide_opened_file>.py"

    def test_selection(self):
        block = format_attachment({
            "path": "src/a.py",
            "selection": {"startLine": 12, "endLine": 20, "text": "def f():\n    pass"},
        })
        assert "lines 12-20" in block["text"]
        assert "def f():" in block["text"]

    def test_selection_truncated(self):
        long_text = "x" * (MAX_SELECTION_CHARS + 100)
        block = format_attachment({
            "path": "a.txt",
            "selection": {"startLine": 1, "endLine": 2, "text": long_text},
        })
        assert "(selection truncated)" in block["text"]

    def test_image_uses_opened_file_tag(self):
        block = format_attachment({"path": "uploads/a.png", "media_type": "image/png"})
        assert block["text"] == "<ide_opened_file>uploads/a.png</ide_opened_file>"
        assert block["_meta"]["attachment"]["media_type"] == "image/png"

    def test_svg_is_not_treated_as_image(self):
        block = format_attachment({"path": "uploads/chart.svg", "media_type": "image/svg+xml"})
        assert "read_image" not in block["text"]

    def test_block_meta_persists_via_commit(self):
        from core.session.session import _commit_for_message, _merge_block_meta
        block = format_attachment({"path": "uploads/a.png", "media_type": "image/png"})
        msg = {"role": "user", "content": [block], "_meta": {"id": "m1"}}
        commit = _commit_for_message(msg, 1)
        assert block["id"] in commit["blocks"]
        restored = [dict(block)]
        restored[0].pop("_meta", None)  # 模拟 jsonl 剥离 block meta
        _merge_block_meta(restored, commit["blocks"])
        assert restored[0]["_meta"]["attachment"]["path"] == "uploads/a.png"

    def test_invalid(self):
        assert format_attachment(None) is None
        assert format_attachment({}) is None
        assert format_attachment({"path": "  "}) is None


class TestBuildUserInput:
    def test_no_attachments_no_images(self):
        from web.routes_chat import _build_user_input
        assert _build_user_input("hi", None) == "hi"

    def test_attachments_are_separate_messages(self):
        from web.routes_chat import _build_attachment_messages
        out = _build_attachment_messages([
            {"path": "src/a.py", "selection": {"startLine": 2, "endLine": 3, "text": "x"}},
            {"path": "uploads/a.png", "media_type": "image/png"},
        ])
        assert len(out) == 2
        assert all(m["role"] == "user" for m in out)
        assert all(m["_meta"]["separate"] is True for m in out)
        assert [m["_meta"]["attachment"]["path"] for m in out] == [
            "src/a.py", "uploads/a.png",
        ]
        assert out[0]["_meta"]["attachment"]["selection"] == {"startLine": 2, "endLine": 3}
        assert out[1]["_meta"]["attachment"]["source"] == "upload"

    def test_attachments_dedup_by_path(self):
        from web.routes_chat import _build_attachment_messages
        out = _build_attachment_messages([{"path": "a.py"}, {"path": "a.py"}])
        assert len(out) == 1

    def test_skill_attachment_is_separate_message(self):
        from web.routes_chat import _build_attachment_messages
        out = _build_attachment_messages([
            {"skill": "academic-writing", "name": "论文写作", "source": "skill"},
            {"skill": "academic-writing", "name": "论文写作", "source": "skill"},
        ])
        assert len(out) == 1
        msg = out[0]
        assert msg["role"] == "user"
        assert msg["_meta"]["separate"] is True
        assert msg["_meta"]["attachment"]["skill"] == "academic-writing"
        assert msg["_meta"]["attachment"]["name"] == "论文写作"
        block = msg["content"][0]
        assert block["_meta"]["attachment"] == {"skill": "academic-writing", "name": "论文写作"}
        assert "academic-writing" in block["text"]
        assert "论文写作" in block["text"]
        assert "skill tool" in block["text"]

    def test_user_input_ignores_images_and_keeps_text(self):
        from web.routes_chat import _build_user_input
        out = _build_user_input(
            "hi",
            [{"media_type": "image/png", "data": "abc"}],
        )
        assert out == "hi"

    def test_request_images_become_uploads_attachment_messages(self, tmp_path):
        import base64
        import io

        from PIL import Image

        from web.routes_chat import _build_combined_attachment_messages

        buf = io.BytesIO()
        Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, format="PNG")
        data = base64.b64encode(buf.getvalue()).decode()
        uploads = tmp_path / "uploads"
        msgs = _build_combined_attachment_messages(
            [], [{"media_type": "image/png", "data": data}],
            uploads_dir=uploads,
        )
        assert len(msgs) == 1
        msg = msgs[0]
        assert msg["_meta"]["separate"] is True
        att = msg["_meta"]["attachment"]
        assert att["path"].startswith("uploads/")
        assert att["media_type"] == "image/png"
        assert (tmp_path / att["path"]).exists()
        assert "<ide_opened_file>" in msg["content"][0]["text"]
        assert not any(b.get("type") == "image" for b in msg["content"])


class TestMergeQueuedTurns:
    @staticmethod
    def _item(content, **kw):
        return QueuedTurn(item_id="q", content=content, user_input=content, **kw)

    def test_text_only(self):
        ui, _, _ = merge_queued_turns([self._item("a"), self._item("b")])
        assert ui == "a\n\nb"

    def test_extra_messages_preserved_and_deduped(self):
        att = {"role": "user", "content": [{"type": "text", "text": "x"}],
               "_meta": {"attachment": {"path": "a.py"}, "separate": True}}
        att2 = {"role": "user", "content": [{"type": "text", "text": "y"}],
                "_meta": {"attachment": {"path": "b.py"}, "separate": True}}
        items = [
            QueuedTurn(item_id="q1", content="a", user_input="a", extra_messages=[att, att2]),
            QueuedTurn(item_id="q2", content="b", user_input="b", extra_messages=[att]),
        ]
        ui, _, extra = merge_queued_turns(items)
        assert ui == "a\n\nb"
        assert [m["_meta"]["attachment"]["path"] for m in extra] == ["a.py", "b.py"]

    def test_images_preserved(self):
        img = {"type": "image", "source": {"type": "base64", "data": "abc"}}
        item = QueuedTurn(item_id="q", content="a", user_input=[img], has_images=True)
        ui, _, _ = merge_queued_turns([item])
        assert isinstance(ui, list)
        assert any(b.get("type") == "image" for b in ui)


class TestFileMentions:
    @staticmethod
    def _workspace(tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "a.py").write_text("line1\nline2\nline3\nline4\nline5\n", encoding="utf-8")
        return ws

    def test_expand_ranged_mention(self, tmp_path):
        ws = self._workspace(tmp_path)
        blocks = expand_file_mentions("see @a.py#L2-3", ws)
        assert len(blocks) == 1
        assert "lines 2-3" in blocks[0]["text"]
        assert "line2" in blocks[0]["text"]
        assert blocks[0]["_meta"]["file_mention"] is True

    def test_mention_without_range_ignored(self, tmp_path):
        ws = self._workspace(tmp_path)
        assert expand_file_mentions("see @a.py", ws) == []

    def test_outside_workspace_ignored(self, tmp_path):
        ws = self._workspace(tmp_path)
        (tmp_path / "secret.txt").write_text("x\n", encoding="utf-8")
        assert expand_file_mentions("see @../secret.txt#L1-1", ws) == []

    def test_build_user_input_with_mention(self, tmp_path):
        from web.routes_chat import _build_user_input
        ws = self._workspace(tmp_path)
        out = _build_user_input("see @a.py#L2-3", None, uploads_dir=ws / "uploads")
        assert isinstance(out, list)
        assert any(b.get("_meta", {}).get("file_mention") for b in out)


class TestMergeQueuedTurnsMentions:
    def test_mention_blocks_preserved(self):
        mention = {"type": "text", "text": "x", "_meta": {"file_mention": True}}
        item = QueuedTurn(
            item_id="q",
            content="see @a.py#L2-3",
            user_input=[mention, {"type": "text", "text": "see @a.py#L2-3"}],
        )
        ui, _, _ = merge_queued_turns([item])
        assert isinstance(ui, list)
        assert any(b.get("_meta", {}).get("file_mention") for b in ui)
