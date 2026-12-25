"""阶段2 分析逻辑的纯函数单元测试(不依赖模型与网络)。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import numpy as np

from app.analysis.audio import (
    AudioFeatures,
    analysis_probe_offsets,
    compute_rms_envelope,
    find_silences,
    snap_to_silence,
)
from app.analysis.highlight import (
    fuse_scores,
    laughter_score,
    speech_rate_score,
    temporal_iou,
    weighted_rule_score,
)
from app.analysis.keywords import match_keywords


# --------------------------- 关键词 --------------------------- #
def test_match_keywords_hits_and_score() -> None:
    """命中多个关键词时给出非零分并返回命中列表。"""
    score, hits = match_keywords("这波操作绝了,直接五杀,笑死我了")
    assert score > 0
    assert "绝了" in hits
    assert "五杀" in hits


def test_match_keywords_empty() -> None:
    """空文本得 0 分。"""
    assert match_keywords("") == (0.0, [])


# --------------------------- 规则打分 --------------------------- #
def test_weighted_rule_score_renormalizes() -> None:
    """仅对出现的维度归一化权重。"""
    feats = {"volume": 1.0, "keywords": 0.0}
    weights = {"volume": 0.25, "keywords": 0.25, "danmaku": 0.5}
    # 只用了 volume/keywords,权重各 0.5,结果应为 0.5。
    assert abs(weighted_rule_score(feats, weights) - 0.5) < 1e-6


def test_weighted_rule_score_zero_weights() -> None:
    """权重全 0 时返回 0,避免除零。"""
    assert weighted_rule_score({"x": 1.0}, {"x": 0.0}) == 0.0


def test_speech_rate_score_detects_burst() -> None:
    """局部密集说话应明显高于均匀分布(突发检测)。"""
    # 突发:前 1 秒密集 10 个词,其余稀疏。
    burst = [{"start": i * 0.1} for i in range(10)] + [{"start": 5 + i} for i in range(5)]
    # 均匀:15 个词在 10 秒内均匀分布。
    uniform = [{"start": i * (10 / 15)} for i in range(15)]
    burst_score = speech_rate_score(burst, duration_s=10.0)
    uniform_score = speech_rate_score(uniform, duration_s=10.0)
    assert burst_score > uniform_score
    assert burst_score > 0.2


def test_speech_rate_score_empty() -> None:
    """无词或零时长时得 0。"""
    assert speech_rate_score([], 10.0) == 0.0
    assert speech_rate_score([{"start": 0}], 0.0) == 0.0


def test_laughter_score() -> None:
    """笑声拟声字越多分越高,且封顶为 1。"""
    assert laughter_score("哈哈哈哈哈哈哈哈") == 1.0
    assert laughter_score("正常文本") == 0.0


def test_fuse_scores() -> None:
    """无 LLM 分时返回规则分;有则按系数融合。"""
    assert fuse_scores(0.8, None, 0.5, 0.5) == 0.8
    assert abs(fuse_scores(0.6, 1.0, 0.5, 0.5) - 0.8) < 1e-6


def test_temporal_iou() -> None:
    """IoU 计算正确:完全重叠=1,无重叠=0。"""
    assert temporal_iou((0, 10), (0, 10)) == 1.0
    assert temporal_iou((0, 10), (20, 30)) == 0.0
    assert abs(temporal_iou((0, 10), (5, 15)) - (5 / 15)) < 1e-6


# --------------------------- 音频包络/静音 --------------------------- #
def test_compute_rms_envelope_normalized() -> None:
    """RMS 包络归一化到峰值为 1。"""
    sr = 16000
    # 1 秒静音 + 1 秒正弦波。
    t = np.linspace(0, 1, sr, endpoint=False)
    tone = 0.5 * np.sin(2 * np.pi * 440 * t)
    pcm = np.concatenate([np.zeros(sr), tone]).astype(np.float32)
    times, rms = compute_rms_envelope(pcm, sr, hop_s=0.1)
    assert rms.size > 0
    assert abs(float(np.max(rms)) - 1.0) < 1e-6
    # 前半段应接近静音。
    assert float(np.mean(rms[:5])) < 0.1


def test_audio_features_returns_separated_local_peaks() -> None:
    """五分钟分段中的多个独立能量峰应全部进入候选集合。"""
    times = np.arange(0, 120, 1.0)
    rms = np.full(times.shape, 0.1)
    rms[10] = 1.0
    rms[50] = 0.9
    rms[90] = 0.8
    features = AudioFeatures(16000, 1.0, times, rms, 120.0, [])

    assert features.peak_offsets(limit=4, min_distance_s=20) == [10.0, 50.0, 90.0]


def test_audio_features_peak_distance_prevents_clustered_duplicates() -> None:
    """同一阵爆发内相邻局部峰只保留最强点。"""
    times = np.arange(0, 60, 1.0)
    rms = np.full(times.shape, 0.1)
    rms[20] = 0.8
    rms[25] = 1.0
    features = AudioFeatures(16000, 1.0, times, rms, 60.0, [])

    assert features.peak_offsets(limit=4, min_distance_s=10) == [25.0]


def test_analysis_probes_fill_quiet_five_minute_timeline() -> None:
    """只有一个音量峰时仍应覆盖五分钟时间轴的多个独立内容窗口。"""
    offsets = analysis_probe_offsets(
        [150.0],
        duration_s=300.0,
        limit=4,
        min_distance_s=25.0,
    )

    assert len(offsets) == 4
    assert 150.0 in offsets
    assert offsets == sorted(offsets)
    assert all(right - left >= 25.0 for left, right in zip(offsets, offsets[1:], strict=False))


def test_find_silences_detects_quiet_region() -> None:
    """能在包络中找到一段静音区间。"""
    times = np.arange(0, 5, 0.1)
    rms = np.ones_like(times)
    rms[10:30] = 0.0  # 1.0s~3.0s 静音
    silences = find_silences(times, rms, threshold_ratio=0.15, min_silence_s=0.3)
    assert len(silences) == 1
    start, end = silences[0]
    assert 0.9 <= start <= 1.1
    assert 2.8 <= end <= 3.1


def test_snap_to_silence() -> None:
    """目标点会吸附到最近静音中点;过远则保持原值。"""
    silences = [(9.0, 11.0)]  # 中点 10.0
    assert snap_to_silence(9.5, silences, max_shift_s=5.0) == 10.0
    # 距离过远(>5s)则不动。
    assert snap_to_silence(2.0, silences, max_shift_s=5.0) == 2.0
    # 无静音时原样返回。
    assert snap_to_silence(7.0, [], max_shift_s=5.0) == 7.0


def test_scoring_config_defaults(temp_db: None) -> None:
    """评分配置可加载,且含必要字段。"""
    from app.analysis.scoring_config import get_scoring_config

    cfg = get_scoring_config()
    assert "volume" in cfg.weights
    assert cfg.pre_roll_s > 0
    assert 0 <= cfg.iou_threshold <= 1


def test_danmaku_baseline_keeps_buckets_across_batches_and_excludes_window_edges(temp_db: None) -> None:
    from app.analysis.highlight import _danmaku_baseline
    from app.db.entities import Danmaku
    from app.db.session import get_session

    start = datetime.now(UTC)
    with get_session() as db:
        for offset in [0, 30] + [31] * 513 + [41] * 3 + [91] * 7:
            db.add(Danmaku(session_id=17, room_id=1, ts=start + timedelta(seconds=offset), content="样本"))
    assert _danmaku_baseline(17, start, start, start + timedelta(seconds=30)) == (0.7, 523)


def test_danmaku_window_and_baseline_are_invariant_under_timezone_changes(temp_db: None) -> None:
    from app.analysis.highlight import _danmaku_score, danmaku_score_explain, danmaku_sentiment_score
    from app.db.entities import Danmaku
    from app.db.session import get_session

    start = datetime(2026, 2, 1, 19, 0, tzinfo=UTC)
    end = start + timedelta(seconds=12)
    east = timezone(timedelta(hours=8))
    with get_session() as db:
        for offset in range(25):
            db.add(Danmaku(session_id=17, room_id=1, ts=start + timedelta(seconds=offset), content="666!!!"))
    expected = danmaku_score_explain(17, start, end)
    assert expected["window_danmaku_count"] == 13
    assert expected["baseline_count"] == 12
    assert danmaku_score_explain(17, start.astimezone(east), end.replace(tzinfo=None)) == expected
    for scorer in (_danmaku_score, danmaku_sentiment_score):
        assert scorer(17, start, end) == scorer(17, start.astimezone(east), end.astimezone(east)) > 0


def test_candidate_query_keeps_iou_and_cooldown_boundaries(temp_db: None) -> None:
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.pipeline.workers.analyze import _draft_clusters_existing

    start = datetime(2026, 2, 1, 23, 59, tzinfo=UTC)
    local = start.astimezone(timezone(timedelta(hours=8)))
    with get_session() as db:
        db.add(
            HighlightCandidate(
                session_id=7, start_ts=start, end_ts=start + timedelta(seconds=10), peak_ts=start, dedup_hash="existing"
            )
        )
        db.flush()

        def matches(offset: float, cooldown: float, iou: float, digest: str = "other") -> bool:
            at = local + timedelta(seconds=offset)
            return _draft_clusters_existing(
                db,
                dict(session_id=7, start_ts=at, end_ts=at + timedelta(seconds=10), peak_ts=at),
                dedup_hash=digest,
                cooldown_s=cooldown,
                iou_threshold=iou,
            )

        assert matches(0, 0, 1)
        assert not matches(0, 60, 0, "existing")
        assert matches(5, 0, 1 / 3)
        assert not matches(10, 10, 0.1)
        assert matches(10, 10.000001, 0.1)
        assert matches(600, 0, 0)
        assert not matches(600, 0, 0.01)


def test_candidate_interval_and_dedup_hash_treat_database_values_as_utc(temp_db: None) -> None:
    from app.analysis.highlight import _is_duplicate
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.pipeline.workers.analyze import _draft_dedup_hash

    start = datetime(2026, 2, 1, 23, 59, tzinfo=UTC)
    end = start + timedelta(seconds=100)
    with get_session() as db:
        db.add(HighlightCandidate(session_id=7, start_ts=start, end_ts=end, peak_ts=start, dedup_hash="utc"))
    assert _is_duplicate(7, (start.timestamp(), end.timestamp()), 0.9)
    assert not _is_duplicate(7, (start.timestamp() - 28800, end.timestamp() - 28800), 0.9)
    assert _draft_dedup_hash({"start_ts": start, "end_ts": end}) == _draft_dedup_hash(
        {"start_ts": start.replace(tzinfo=None), "end_ts": end.replace(tzinfo=None)}
    )


def test_danmaku_baseline_accepts_sqlmodel_scalar_rows(temp_db: None) -> None:
    """SQLModel 标量查询返回 datetime 时，弹幕基线不得按单元素元组解包。"""
    from app.analysis.highlight import _danmaku_baseline
    from app.db.entities import Danmaku
    from app.db.session import get_session

    window_start = datetime.now(UTC)
    with get_session() as db:
        for index in range(12):
            db.add(
                Danmaku(
                    session_id=7,
                    room_id=23771139,
                    ts=window_start - timedelta(seconds=120 - index * 5),
                    content=f"弹幕{index}",
                )
            )

    rate, count = _danmaku_baseline(
        session_id=7,
        before_end=window_start,
        window_start=window_start,
        window_end=window_start + timedelta(minutes=5),
    )

    assert rate > 0
    assert count == 12
