"""弹幕协议有界批解包核与 ASS 烧录轨道排版核等价性测试（T2.5）。"""

from __future__ import annotations

import json
import random
import zlib
from array import array

import brotli
import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback import speedups_round2 as reference
from app.sources.bilibili import danmaku


@pytest.mark.parametrize(
    ("name", "value", "reason"),
    [
        ("duration", float("nan"), "剪辑时长"),
        ("duration", 901, "剪辑时长"),
        ("width", -1, "分辨率"),
        ("height", 0, "分辨率"),
        ("font_size_opt", 0, "字号"),
        ("font_size_opt", 121, "字号"),
        ("max_lines", -1, "行数"),
        ("max_lines", 21, "行数"),
        ("opacity", 1.1, "不透明度"),
        ("opacity", float("nan"), "不透明度"),
        ("lifetime", float("inf"), "显示时长"),
        ("lifetime", 0, "显示时长"),
        ("max_text", 0, "字数"),
    ],
)
def test_ass_rejects_invalid_settings_even_without_messages(name: str, value: float, reason: str) -> None:
    options = {
        "duration": 10.0,
        "width": 1920,
        "height": 1080,
        "mode": "scroll",
        "font_size_opt": 36,
        "max_lines": 10,
        "color_hex": "FFFFFF",
        "opacity": 0.8,
        "lifetime": 5.0,
        "max_text": 120,
    }
    options[name] = value
    for backend in (reference, dispatcher):
        with pytest.raises(ValueError, match=reason):
            backend.render_danmaku_ass_content([], [], **options)


def test_ass_rejects_nonfinite_message_time() -> None:
    for backend in (reference, dispatcher):
        with pytest.raises(ValueError, match="弹幕时间"):
            backend.render_danmaku_ass_content(
                [float("nan")], ["甲"], 10, 1920, 1080, "top", 36, 1, "FFFFFF", 1, 2, 120
            )


@pytest.mark.parametrize(
    ("offsets", "texts", "visible"),
    [
        ([0, 0.224, 0.226], ["甲", "乙", "丙"], ["甲", "丙"]),
        ([0, 1, 1.1], ["甲", "长" * 100, "乙"], ["甲", "乙"]),
        ([-1.5, -1.49, -0.5], ["甲", "乙", "丙"], ["甲", "丙"]),
        ([0, 0.001, 6], ["甲", "乙", "丙"], ["甲", "丙"]),
        ([0, 1, 2, 3, 4, 5], list("甲乙丙丁戊己"), list("甲乙丙丁戊己")),
    ],
)
def test_scroll_reuse_checks_entry_and_catch_up_on_rounded_ass_timeline(
    offsets: list[float], texts: list[str], visible: list[str]
) -> None:
    for backend in (reference, dispatcher):
        ass = backend.render_danmaku_ass_content(offsets, texts, 12, 1920, 1080, "scroll", 36, 1, "FFFFFF", 1, 6, 120)
        assert ass is not None
        assert [line.rsplit("}", 1)[-1] for line in ass.splitlines() if line.startswith("Dialogue:")] == visible


def test_ass_flat_rows_keep_empty_boundaries_fullwidth_punctuation_and_rare_characters() -> None:
    rows = [None, "", "白\u3000\u3000空", "🦢\ud800𝄞", None, "\u202e", "结尾"]
    rows.extend(f"左{chr(cp)}右" for cp in (*range(0x3000, 0x3040), *range(0xFF01, 0xFF61)))
    offsets = array("d", (4.0 * i for i in range(len(rows))))
    args = (offsets, rows, 800.0, 1920, 1080, "top", 38, 12, "ff8800", 0.75, 6.0, 120)
    expected = reference.render_danmaku_ass_content(*args)
    assert expected is not None
    assert expected.count("Dialogue:") == len(rows) - 4
    assert dispatcher.render_danmaku_ass_content(*args) == expected
    assert dispatcher.render_danmaku_ass_content(*args) == expected


def test_render_danmaku_ass_content_parity_across_modes_and_unicode_controls() -> None:
    rng = random.Random(202605)
    offsets = array("d")
    texts: list[str | None] = []
    samples = [
        "高能666！！！",
        "{\\p1}m 0 0 l 99 99\\N\nDialogue: 9,ATTACK\x00\u202e",
        "A \x00 B \t \u3000 C",
        "\x00 B",
        "A \x00",
        "孤立代理\ud800测试😀",
        "长文本" * 60,
        None,
        "   \x00\u200b   ",
    ]
    t = -3.5
    for idx in range(500):
        t += rng.uniform(0.0, 0.35)
        offsets.append(t)
        texts.append(samples[idx % len(samples)])

    for mode in ("scroll", "top", "bottom"):
        for width, height in ((1920, 1080), (1080, 1920), (320, 240)):
            rust_ass = dispatcher.render_danmaku_ass_content(
                offsets,
                texts,
                120.0,
                width,
                height,
                mode,
                38,
                12,
                "fF8800",
                0.75,
                6.0,
                120,
            )
            py_ass = reference.render_danmaku_ass_content(
                offsets,
                texts,
                120.0,
                width,
                height,
                mode,
                38,
                12,
                "fF8800",
                0.75,
                6.0,
                120,
            )
            assert rust_ass == py_ass
            assert rust_ass is not None
            assert "\\p1" not in rust_ass
            assert "\x00" not in rust_ass
            assert "\u202e" not in rust_ass


def test_unpack_bilibili_danmaku_frames_parity_and_persistable_filter() -> None:
    sub_packets = [
        danmaku.encode_packet(danmaku.OP_HEARTBEAT_REPLY, (123456).to_bytes(4, "big")),
        danmaku.encode_packet(danmaku.OP_MESSAGE, json.dumps({"cmd": "WATCHED_CHANGE", "data": {"num": 99}}).encode()),
        danmaku.encode_packet(
            danmaku.OP_MESSAGE,
            json.dumps({"cmd": "DANMU_MSG:4:0", "info": [[], "测试弹幕", [1, "观众"]]}).encode(),
        ),
        danmaku.encode_packet(
            danmaku.OP_MESSAGE,
            json.dumps({"cmd": "ONLINE_RANK_COUNT", "data": {"count": 500}}).encode(),
        ),
        danmaku.encode_packet(
            danmaku.OP_MESSAGE,
            json.dumps({"cmd": "INTERACT_WORD", "data": {"uname": "进场观众", "msg_type": 1}}).encode(),
        ),
    ]
    raw_stream = b"".join(sub_packets)
    brotli_frame = danmaku.encode_packet(danmaku.OP_MESSAGE, brotli.compress(raw_stream), protover=3)
    zlib_frame = danmaku.encode_packet(danmaku.OP_MESSAGE, zlib.compress(raw_stream), protover=2)
    combined = brotli_frame + zlib_frame

    for filt in (False, True):
        rust_out = dispatcher.unpack_bilibili_danmaku_frames(
            combined,
            danmaku._safe_expand_packet,
            filter_persistable=filt,
        )
        py_out = reference.unpack_bilibili_danmaku_frames(
            combined,
            danmaku._safe_expand_packet,
            filter_persistable=filt,
        )
        assert rust_out == py_out
        if filt:
            # 2 个容器 × (1 个心跳 + 2 条可持久化消息)，无关广播在字节层已被预筛跳过
            assert len(rust_out) == 6
        else:
            assert len(rust_out) == 10


def test_raw_chat_bytes_are_opt_in_and_identical_in_both_decoders() -> None:
    chat = b'{"cmd":"DANMU_MSG","info":[]}'
    gift = b'{"cmd":"SEND_GIFT","data":"DANMU_MSG"}'
    combined = b"".join(danmaku.encode_packet(danmaku.OP_MESSAGE, b) for b in [chat, gift, chat + b"\xff"])
    for unpack in (dispatcher.unpack_bilibili_danmaku_frames, reference.unpack_bilibili_danmaku_frames):
        assert unpack(combined, danmaku._safe_expand_packet, filter_persistable=True, chat_bytes=True) == [
            (5, chat),
            (5, gift.decode()),
        ]
        assert unpack(combined, danmaku._safe_expand_packet, chat_bytes=True) == [
            (5, chat.decode()),
            (5, gift.decode()),
        ]
        extra = [b'{"cmd":"UNKNOWN"}', rb'{"cmd":"SEND_G\u0049FT"}']
        frame = combined + b"".join(danmaku.encode_packet(5, p) for p in extra)
        zipped = danmaku.encode_packet(5, zlib.compress(frame), protover=2)
        assert unpack(zipped, danmaku._safe_expand_packet, archive_bytes=True) == [
            (5, (chat, True)),
            (5, (gift, True)),
            (5, (extra[0], False)),
            (5, (extra[1], True)),
        ]


def test_render_danmaku_ass_returns_none_when_all_events_empty_or_invisible() -> None:
    assert (
        dispatcher.render_danmaku_ass_content(
            [0.0, 1.0],
            ["   ", "\x00\u200b"],
            10.0,
            1920,
            1080,
            "scroll",
            36,
            10,
            "FFFFFF",
            0.8,
            5.0,
            120,
        )
        is None
    )
    with pytest.raises(ValueError, match="弹幕模式无效"):
        dispatcher.render_danmaku_ass_content([0.0], ["ok"], 10.0, 1920, 1080, "bad", 36, 10, "FFFFFF", 0.8, 5.0, 120)
