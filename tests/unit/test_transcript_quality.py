"""长音频标准化、热点窗口与转写质量分类回归测试。"""

from __future__ import annotations

import subprocess
import wave
from pathlib import Path
from typing import TYPE_CHECKING

from app.accelerators.dispatcher import pcm16_statistics
from app.analysis.transcription.audio_normalization import normalized_asr_audio, normalized_asr_audio_window
from app.analysis.transcription.quality import assess_transcript_quality, repair_local_decode_loop, repair_with_quality
from app.core.config import settings

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def test_repair_quality_belongs_to_selected_text_even_after_exhaustion() -> None:
    prefix = "".join(chr(0x5100 + i) for i in range(780))
    loops = ["ßab!" * 4, "中文复读" * 5, "大家晚上好，" * 6, "另外一个循环" * 6]
    for size in range(5):
        text = prefix + "".join(loops[:size])
        result, quality = repair_with_quality(text)
        assert result.changed == (0 < size <= 3)
        assert quality == assess_transcript_quality(result.text)
        assert result.original_ratio == assess_transcript_quality(text).repetition_ratio
        if size == 4:
            assert result.text == text and not quality.usable
    assert assess_transcript_quality(prefix + "哈哈哈").repetition_ratio == 3 / (len(prefix) + 3)
    assert repair_with_quality("哈" * 20, max_ratio=1.0)[0].text == "哈哈"


def test_quality_accepts_normal_transcript() -> None:
    """正常口语即使包含自然复述也不应被误判。"""
    quality = assess_transcript_quality("我刚才说了一次，现在再说一次，但接下来内容完全不同。")

    assert quality.usable is True
    assert quality.reason is None


def test_quality_rejects_empty_and_degenerate_repetition() -> None:
    """空输出和生成式解码循环应分类为 degraded 语义证据。"""
    empty = assess_transcript_quality("  ，。！")
    repeated = assess_transcript_quality("等一下我们先看看" * 20)

    assert empty.usable is False
    assert empty.reason == "empty_output"
    assert repeated.usable is False
    assert repeated.reason == "degenerate_repetition"
    assert repeated.repetition_ratio >= 0.9


def test_quality_rejects_local_decode_loop_inside_long_transcript() -> None:
    """局部解码循环即使只占五分钟正文的一小部分，也必须触发备用 ASR。"""
    normal_prefix = "".join(f"主播先介绍第{index}项游戏安排和准备尝试的玩法。" for index in range(12))
    local_loop = "等一下我们先看看" * 4
    normal_suffix = "".join(f"随后主播说明第{index}组队伍配置并回答观众问题。" for index in range(12))

    quality = assess_transcript_quality(normal_prefix + local_loop + normal_suffix)

    assert quality.usable is False
    assert quality.reason == "degenerate_repetition"
    assert 0 < quality.repetition_ratio < 0.45


def test_quality_keeps_short_natural_emphasis() -> None:
    """短促口语强调不应被局部循环门禁误判。"""
    quality = assess_transcript_quality("真的真的真的，我只是强调这件事情很重要，后面还有完全不同的说明。")

    assert quality.usable is True
    assert quality.reason is None


def test_repair_local_decode_loop_only_collapses_small_exact_loop() -> None:
    """局部解码循环保留两次强调，整段退化仍交给备用引擎。"""
    prefix = "".join(f"主播正在解释第{index}段不同的正常内容。" for index in range(20))
    suffix = "".join(f"随后继续介绍第{index}种不同玩法。" for index in range(20))
    local = repair_local_decode_loop(prefix + "等一下我们先看看" * 4 + suffix)
    dominant = repair_local_decode_loop("等一下我们先看看" * 20)

    assert local.changed is True
    assert local.text.count("等一下我们先看看") == 2
    assert assess_transcript_quality(local.text).usable is True
    assert dominant.changed is False


def test_non_wav_input_is_normalized_to_16k_mono_pcm(
    tmp_path: Path,
) -> None:
    """TS 输入应经 FFmpeg 生成临时 16kHz 单声道 PCM WAV，并在用后清理。"""
    source = _transport_audio(tmp_path, 2)

    with normalized_asr_audio(str(source)) as normalized:
        normalized_path = Path(normalized)
        assert normalized_path.is_file()
        assert normalized_path.suffix == ".wav"
        with wave.open(normalized, "rb") as audio:
            assert (audio.getnchannels(), audio.getframerate(), audio.getsampwidth()) == (1, 16000, 2)
            assert 1.9 < audio.getnframes() / audio.getframerate() < 2.1

    assert normalized_path.exists() is False


def test_wav_input_bypasses_ffmpeg(monkeypatch: MonkeyPatch, pcm_wav: Path) -> None:
    """已标准化或测试用 WAV 不应重复转码。"""

    def fail_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("WAV 不应调用 FFmpeg")

    monkeypatch.setattr(subprocess, "Popen", fail_run)
    with normalized_asr_audio(str(pcm_wav)) as normalized:
        assert normalized == str(pcm_wav)


def _transport_audio(tmp_path: Path, duration_s: int) -> Path:
    source = tmp_path / "segment.ts"
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            str(duration_s),
            "-af",
            "volume='if(between(t,25,115),1,0)':eval=frame" if duration_s >= 120 else "anull",
            "-ac",
            "2",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return source


def test_hotspot_window_is_cut_before_priority_asr(tmp_path: Path) -> None:
    """热点 ASR 必须只向 production pipeline 提交指定局部窗口。"""
    source = _transport_audio(tmp_path, 120)

    with normalized_asr_audio_window(str(source), 25.0, 115.0) as normalized:
        assert Path(normalized).is_file()
        with wave.open(normalized, "rb") as audio:
            assert (audio.getnchannels(), audio.getframerate(), audio.getsampwidth()) == (1, 16000, 2)
            assert audio.getnframes() == 90 * 16000
            # 开头和结尾均有声音，能识别漏掉起点截取或起点错误导致的静音。
            for position in (0, 89 * 16000):
                audio.setpos(position)
                _, squares, _ = pcm16_statistics(audio.readframes(16000))
                assert squares / 16000 > 100_000
    assert not Path(normalized).exists()
