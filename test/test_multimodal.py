"""多模态入参组装测试：纯图片消息不能被丢成空回合。"""

from types import SimpleNamespace

from core.media.media_fetch import InboundMedia
from core.media.multimodal import build_attachment_messages, build_user_input


def _runner(supports_image=True):
    return SimpleNamespace(model=SimpleNamespace(
        input=["text", "image"] if supports_image else ["text"]
    ))


def _image(tmp_path):
    path = tmp_path / "a.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n fake")
    return InboundMedia(kind="image", path=str(path), rel_path="a.png",
                        filename="a.png", content_type="image/png")


def _voice():
    return InboundMedia(kind="voice", path="", rel_path="v.ogg",
                        filename="v.ogg", transcript="你好")


def test_pure_image_returns_empty_text_and_attachment_message(tmp_path):
    items = [_image(tmp_path)]
    assert build_user_input("", items, _runner()) == ""
    msgs = build_attachment_messages(items)
    assert len(msgs) == 1
    assert msgs[0]["content"][0]["text"] == "<ide_opened_file>a.png</ide_opened_file>"


def test_image_plus_voice_keeps_voice_text_and_image_attachment(tmp_path):
    items = [_image(tmp_path), _voice()]
    result = build_user_input("", items, _runner())
    assert isinstance(result, str)
    assert "你好" in result
    msgs = build_attachment_messages(items)
    assert len(msgs) == 1
    assert "<ide_opened_file>a.png</ide_opened_file>" in msgs[0]["content"][0]["text"]


def test_text_and_image_keeps_text_and_attachment_separate(tmp_path):
    items = [_image(tmp_path)]
    result = build_user_input("看图", items, _runner())
    assert result == "看图"
    msgs = build_attachment_messages(items)
    assert len(msgs) == 1
    assert "<ide_opened_file>a.png</ide_opened_file>" in msgs[0]["content"][0]["text"]


def test_no_image_falls_back_to_text():
    result = build_user_input("", [_voice()], _runner())
    assert isinstance(result, str)
    assert "[语音转写] 你好" in result


def test_untranscribed_voice_keeps_file_reference():
    """语音没转写出文本时不能整轮为空：正文保留文件引用。"""
    voice = InboundMedia(kind="voice", path="", rel_path="v.ogg",
                         filename="v.ogg", transcript="")
    assert build_user_input("", [voice], _runner()) == "[附件] v.ogg"


def test_model_without_image_capability_falls_back_to_path(tmp_path):
    items = [_image(tmp_path)]
    assert build_user_input("", items, _runner(supports_image=False)) == ""
    msgs = build_attachment_messages(items)
    assert len(msgs) == 1
    assert msgs[0]["content"][0]["text"] == "<ide_opened_file>a.png</ide_opened_file>"


def test_svg_inbound_falls_back_to_path(tmp_path):
    """SVG 不内联为图片，按附件消息交给模型用 read 读源码。"""
    path = tmp_path / "chart.svg"
    path.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
    item = InboundMedia(kind="image", path=str(path), rel_path="chart.svg",
                        filename="chart.svg", content_type="image/svg+xml")
    assert build_user_input("", [item], _runner()) == ""
    msgs = build_attachment_messages([item])
    assert len(msgs) == 1
    assert msgs[0]["content"][0]["text"] == "<ide_opened_file>chart.svg</ide_opened_file>"
    assert msgs[0]["_meta"]["attachment"]["media_type"] == "image/svg+xml"


def test_voice_is_not_an_attachment_message():
    assert build_attachment_messages([_voice()]) == []
