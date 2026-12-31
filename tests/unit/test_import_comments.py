"""本地弹幕和字幕预处理的格式、时间轴与资源边界。"""

from pathlib import Path

import pytest
from pytest import MonkeyPatch

from app.recording.import_comments import _normalize_batch, _normalize_rows, preprocess_comments


def test_mixed_subtitle_times_preserve_positions_and_first_error() -> None:
    rows: list[tuple[object, object, object, object]] = [
        ("00:00:01,250", "00:00:02,000", "甲", " 人 "),
        ("0:00:01.25", "0:00:01.26", "<b>乙</b>", ""),
        (" 1.25", None, "&amp;", None),
        ("0:00:01.250", "0:00:01.250", "丙", None),
        (3, 4, " ", None),
        (4.5, 6, "越界", None),
        ("０:00:02.5", None, "丁", None),
    ]
    assert _normalize_batch(rows, 1024, 4, 0.1) == _normalize_rows(rows, 1024, 4, 0.1)
    rows.extend([("0:00:03", "0:00:02", "", None), ("1:60:42", None, "错", None)])
    with pytest.raises(ValueError, match="第 1032 条事件无效：结束时间早于开始时间"):
        _normalize_batch(rows, 1024, 4, 0.1)


@pytest.mark.parametrize(
    "invalid", ["1:00:00.", "1:60:00", "1:00:60", "1:00:0", "1:00:00.0001", "+1:00:00", True, float("inf")]
)
def test_unsupported_time_is_still_validated(invalid: object) -> None:
    with pytest.raises(ValueError, match="第 2 条事件无效"):
        _normalize_batch([(1, None, "甲", None), (0, invalid, "乙", None)], 0, 10, 0)


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        ("xml", '<i><d p="1.25,1,25,16777215,0,0,u,1">你好 &amp; 世界</d></i>'),
        ("json", '[{"offset_s":1.25,"text":"你好 &amp; 世界"}]'),
        ("json", '{"body":[{"from":1.25,"to":2,"content":"你好 &amp; 世界"}]}'),
        ("srt", "1\r\n00:00:01,250 --> 00:00:02,000\r\n<b>你好</b> &amp; 世界\r\n"),
        (
            "ass",
            "[Events]\nFormat: Layer, Start, End, Style, Name, Text\n"
            "Dialogue: 0,0:00:01.25,0:00:02.00,Default,,{\\b1}你好 &amp; 世界",
        ),
    ],
)
def test_formats_share_media_relative_timeline(tmp_path: Path, suffix: str, text: str) -> None:
    path = tmp_path / f"comments.{suffix}"
    path.write_text(text, encoding="utf-8-sig", newline="")
    report = preprocess_comments(path, 20, offset_s=2)
    assert [(event.offset_s, event.text) for event in report.events] == [(3.25, "你好 & 世界")]
    assert report.empty_count == report.outside_count == 0


def test_xml_skips_recorder_metadata_without_counting_nested_events(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from app.recording import import_comments

    path = tmp_path / "metadata.xml"
    xml = (
        '<i><d p="1.25,1" user="a">甲</d>'
        '<RecorderInfo><RoomId>123</RoomId><Extra><d p="invalid">忽略</d></Extra></RecorderInfo>'
        '<metadata><room><title>标题</title></room></metadata><d p="1.25,1" user="b">乙</d></i>'
    )
    path.write_text(xml, encoding="utf-8")
    monkeypatch.setattr(import_comments, "MAX_EVENTS", 2)
    report = preprocess_comments(path, 10)
    assert [(e.offset_s, e.text, e.user) for e in report.events] == [(1.25, "甲", "a"), (1.25, "乙", "b")]
    monkeypatch.setattr(import_comments, "MAX_EVENTS", 1)
    with pytest.raises(ValueError, match="事件"):
        preprocess_comments(path, 10)


@pytest.mark.parametrize("depth", [32, 33])
def test_xml_metadata_depth_is_bounded(tmp_path: Path, depth: int) -> None:
    path = tmp_path / "depth.xml"
    path.write_text("<i>" + "<a>" * (depth - 1) + "</a>" * (depth - 1) + "</i>", encoding="utf-8")
    if depth == 32:
        assert not preprocess_comments(path, 10).events
    else:
        with pytest.raises(ValueError, match="深度"):
            preprocess_comments(path, 10)


def test_sort_preserves_duplicates_and_reports_dropped_rows(tmp_path: Path) -> None:
    path = tmp_path / "comments.json"
    path.write_text(
        '[{"time":3,"text":"666","user":"a"},{"time":1,"text":"好"},'
        '{"time":3,"text":"666","user":"b"},{"time":-1,"text":"越界"},'
        '{"time":10,"text":"边界"},{"time":2,"text":"  "}]',
        encoding="utf-8",
    )
    report = preprocess_comments(path, 10)
    assert [event.offset_s for event in report.events] == [1, 3, 3]
    assert [event.user for event in report.events[1:]] == ["a", "b"]
    assert report.outside_count == 2
    assert report.empty_count == 1


def test_comment_batches_preserve_order_and_absolute_error_location(tmp_path: Path) -> None:
    path = tmp_path / "batch.xml"
    first = '<d p="1.5" user=" 用户 ">甲　 乙</d>' * 1024
    path.write_text(f'<i>{first}<d p="1.5">&amp;lt;文本&amp;gt;</d></i>', encoding="utf-8")
    result = preprocess_comments(path, 2, offset_s=-0.5)
    assert len(result.events) == 1025
    assert result.events[0].text == "甲 乙" and result.events[0].user == "用户"
    assert result.events[-1].text == "<文本>" and result.events[-1].offset_s == 1.0
    path.write_text(f'<i>{first}<d p="bad">无效</d></i>', encoding="utf-8")
    with pytest.raises(ValueError, match="第 1025 条"):
        preprocess_comments(path, 2)


def test_mixed_payments_keep_input_positions_after_filtering_and_html(tmp_path: Path) -> None:
    path = tmp_path / "mixed.xml"
    path.write_text(
        "<i>"
        + '<d p="1"> </d>' * 1022
        + '<gift ts="3" price="5000"/><sc ts="1" price="30">&lt;b&gt;留言&lt;/b&gt;</sc>'
        + '<guard ts="1" price="10000" count="2"/><d p="1">普通</d><gift ts="1" price="8000"/></i>',
        encoding="utf-8",
    )
    result = preprocess_comments(path, 2)
    assert (result.empty_count, result.outside_count) == (1022, 1)
    assert [(e.text, e.msg_type, e.value) for e in result.events] == [
        ("留言", "superchat", 30),
        ("上舰 × 2", "guard", 20),
        ("普通", "danmaku", 1),
        ("礼物 × 1", "gift", 8),
    ]
    rows = [("1", None, "", None), ("1", None, " 甲 ", "乙"), ("1", None, "&amp;", None)]
    weights = {10: ("gift", 7.0), 11: ("superchat", 5.0)}
    assert _normalize_batch(rows, 9, 3, 0, weights) == _normalize_rows(rows, 9, 3, 0, weights)


def test_ass_unicode_line_breaks_and_reordered_columns(tmp_path: Path) -> None:
    path = tmp_path / "order.ass"
    path.write_text("[Events]\u2028Format: End, Name, Start, Text\nDialogue: 2,乙,1,甲,丙", encoding="utf-8")
    (event,) = preprocess_comments(path, 3).events
    assert (event.user, event.offset_s, event.text) == ("乙", 1.0, "甲,丙")


def test_ass_text_commas_multiline_and_drawings(tmp_path: Path) -> None:
    path = tmp_path / "events.ass"
    path.write_text(
        "[Events]\nFormat: Start, End, Text\n"
        "Dialogue: 0:00:01.00,0:00:02.00,{\\pos(3,4)}甲,乙\\N丙\\h丁\n"
        "Comment: 0:00:01.00,0:00:02.00,不应读取\n"
        "Dialogue: 0:00:03.00,0:00:04.00,{\\p1}m 0 0 l 3 4",
        encoding="gb18030",
    )
    report = preprocess_comments(path, 10)
    assert report.events[0].text == "甲,乙 丙 丁"
    assert report.empty_count == 1


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        ("xml", '<!DOCTYPE i [<!ENTITY a "attack">]><i><d p="1">&a;</d></i>'),
        ("xml", "<i>"),
        ("xml", "<not_bilibili />"),
        ("xml", '<i><d p="1"><b>嵌套正文</b></d></i>'),
        ("json", '[{"time":NaN,"text":"x"}]'),
        ("json", '[{"time":true,"text":"x"}]'),
        ("json", '[{"time":1,"text":2}]'),
        ("json", '[{"time":1,"offset_s":2,"text":"x"}]'),
        ("json", '{"comments":{},"body":[]}'),
        ("json", '[{"time":100,"text":"x"}]'),
        ("srt", "1\n00:00:03,000 --> 00:00:02,000\nx"),
        ("srt", "1\n00:61:00,000 --> 00:61:01,000\nx"),
        ("ass", "[Events]\nDialogue: 0,1,2,x"),
        ("ass", "[Events]\nFormat: Start, Text, End\nDialogue: 1,x,2"),
    ],
)
def test_malformed_or_ambiguous_events_are_rejected(tmp_path: Path, suffix: str, text: str) -> None:
    path = tmp_path / f"comments.{suffix}"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        preprocess_comments(path, 10)


def test_size_and_event_limits_are_enforced(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    import app.recording.import_comments as module

    path = tmp_path / "events.json"
    path.write_text('[{"time":1,"text":"x"},{"time":2,"text":"y"}]', encoding="utf-8")
    monkeypatch.setattr(module, "MAX_EVENTS", 1)
    with pytest.raises(ValueError, match="事件"):
        preprocess_comments(path, 10)
    monkeypatch.setattr(module, "MAX_COMMENT_BYTES", 10)
    with pytest.raises(ValueError, match="32 MiB"):
        preprocess_comments(path, 10)


def test_empty_xml_is_valid_and_utf16_is_supported(tmp_path: Path) -> None:
    path = tmp_path / "events.xml"
    path.write_text("<i />", encoding="utf-16")
    assert not preprocess_comments(path, 10).events
