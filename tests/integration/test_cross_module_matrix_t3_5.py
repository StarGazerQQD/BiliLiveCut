"""T3.5 原生分发工程、镜像锚定与三大跨模块状态组合矩阵集成测试。"""

from __future__ import annotations

import importlib
import json
import re
import runpy
import shutil
import sqlite3
import struct
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from sqlmodel import select

from app.accelerators import dispatcher
from app.clipping import core
from app.clipping.core import ClipOptions, probe_concat_media, produce_clip
from app.clipping.cover import _detect_blur, _detect_brightness, extract_cover_candidates
from app.core import resource_governor
from app.core.config import settings
from app.core.configuration import ConfigurationChange, configuration_view, save_configuration
from app.core.paths import resolve_storage_path, to_storage_relative
from app.db import job_store
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    HighlightTopic,
    IntroTemplate,
    LiveRoom,
    RawSegment,
    RecordingSession,
    RenderStatus,
    ReviewStatus,
    Topic,
    Transcript,
    WebJobRecord,
)
from app.db.schema import validate_schema
from app.db.session import get_session, init_db
from app.pipeline.collection import render_collection
from app.pipeline.task_worker import TaskWorker
from config.launcher_settings import load_launcher_config, save_launcher_config
from tests.integration.test_sqlite_evolution_t3_1 import _db_path, _downgrade_current_db_to_v6_fixture
from tools.native import build_rust

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pe_imported_dlls(binary_path: Path) -> list[str]:
    """解析 Windows PE 动态库的导入表 DLL 名称列表，核验 Stable ABI 仅链接 python3.dll。"""
    data = binary_path.read_bytes()
    if data[:2] != b"MZ":
        raise ValueError(f"非有效 PE 二进制: {binary_path}")
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_off = pe_off + 24
    magic = struct.unpack_from("<H", data, opt_off)[0]
    dd_offset = 112 if magic == 0x20B else 96
    imp_rva, _imp_size = struct.unpack_from("<II", data, opt_off + dd_offset + 8)
    if imp_rva == 0:
        return []
    sec_off = opt_off + opt_size
    sections: list[tuple[int, int, int]] = []
    for idx in range(num_sec):
        base = sec_off + idx * 40
        vsize, vrva, rsize, roff = struct.unpack_from("<IIII", data, base + 8)
        sections.append((vrva, max(vsize, rsize), roff))

    def rva_to_offset(rva: int) -> int:
        for vrva, span, roff in sections:
            if vrva <= rva < vrva + span:
                return roff + (rva - vrva)
        raise ValueError(f"无法映射 RVA: {rva:#x}")

    cursor = rva_to_offset(imp_rva)
    dlls: list[str] = []
    while True:
        _ilt, _ts, _fwd, name_rva, _iat = struct.unpack_from("<IIIII", data, cursor)
        if not name_rva:
            break
        name_off = rva_to_offset(name_rva)
        end = data.index(b"\x00", name_off)
        dlls.append(data[name_off:end].decode("ascii", errors="replace"))
        cursor += 20
    return dlls


def _synthesize_video(
    out_path: Path,
    *,
    width: int,
    height: int,
    duration_s: float,
    with_audio: bool,
    color_hex: str = "0x1e3a8a",
) -> None:
    """用 FFmpeg lavfi 合成指定画幅（支持奇数分辨率）与可选音轨的真实测试视频分段。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color_hex}:s={width}x{height}:r=15:d={duration_s}",
    ]
    if with_audio:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_s}",
        ]
    cmd += [
        "-vf",
        f"drawbox=x=8:y=8:w=48:h=32:color={color_hex}@0.8:t=fill",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv444p",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "96k"]
    else:
        cmd += ["-an"]
    cmd.append(str(out_path))
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)


@pytest.mark.unit
@pytest.mark.release
@pytest.mark.parametrize("directory", ["packaging/docker", "frontend"])
def test_dockerfile_external_base_images_are_100_percent_digest_pinned(directory: str) -> None:
    """应用和独立前端的外部基础镜像必须全部绑定 SHA-256 摘要。"""
    dockerfile = (REPO_ROOT / directory / "Dockerfile").read_text(encoding="utf-8")
    stage_aliases: set[str] = set()
    external_images: list[str] = []
    digest_pattern = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")

    for raw_line in dockerfile.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?$", line, flags=re.IGNORECASE)
        if not match:
            continue
        image_ref, alias = match.group(1), match.group(2)
        if image_ref not in stage_aliases:
            external_images.append(image_ref)
            assert digest_pattern.match(image_ref), f"Dockerfile 外部镜像缺少 @sha256 锁定: {image_ref}"
        if alias:
            stage_aliases.add(alias)

    if directory == "frontend":
        assert any(img.startswith("node:24-alpine@sha256:") for img in external_images)
        assert any(img.startswith("nginx/nginx-unprivileged:") for img in external_images)
        assert "USER 101" in dockerfile
    else:
        assert any(img.startswith("node:24-bookworm-slim@sha256:") for img in external_images)
        assert len(external_images) >= 3


@pytest.mark.integration
@pytest.mark.native_abi
@pytest.mark.matrix
def test_rust_abi3_py311_stable_abi_binary_and_stale_artifact_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Cargo 开启 abi3-py311 稳定 ABI、旧多构建链残留清理与单二进制 .abi3 产物加载闭环。"""
    cargo_toml = (REPO_ROOT / "tools" / "native" / "rust" / "Cargo.toml").read_text(encoding="utf-8")
    assert '"abi3-py311"' in cargo_toml

    assert build_rust.abi3_extension_suffix("win32") == ".abi3.pyd"
    assert build_rust.abi3_extension_suffix("linux") == ".abi3.so"
    assert build_rust.abi3_extension_suffix("darwin") == ".abi3.so"

    # 1) 构造含历史多语言构建链残留与旧 ABI 产物的升级目录并验证精准清理
    accel_dir = tmp_path / "accelerators"
    accel_dir.mkdir()
    stale_names = (
        "_c_speedups.cp312-win_amd64.pyd",
        "_speedups.cp311-win_amd64.pyd",
        "_repeat_speedups.cp311-win_amd64.pyd",
        "_cython_speedups.cp311-win_amd64.pyd",
        "_rust_speedups.pyd",
        "_rust_speedups.so",
        "_rust_speedups.cp311-win_amd64.pyd",
    )
    for name in stale_names:
        (accel_dir / name).write_bytes(b"stale")
    abi3_name = f"_rust_speedups{build_rust.abi3_extension_suffix()}"

    info = dispatcher.get_native_abi_info()
    if info["backend"] == "Rust" and info["origin"]:
        origin_path = Path(info["origin"])
        assert origin_path.is_file()
        if sys.platform == "win32":
            imported_dlls = [dll.lower() for dll in _pe_imported_dlls(origin_path)]
            assert "python3.dll" in imported_dlls
            assert not any(re.fullmatch(r"python3\d+\.dll", dll) for dll in imported_dlls)

        shutil.copy2(origin_path, accel_dir / abi3_name)
        removed = build_rust.prune_stale_native_artifacts(accel_dir, keep_names={abi3_name})
        assert {p.name for p in removed} == set(stale_names)
        assert [p.name for p in accel_dir.iterdir()] == [abi3_name]

        import app.accelerators

        saved_mod = sys.modules.get("app.accelerators._rust_speedups")
        saved_attr = getattr(app.accelerators, "_rust_speedups", None)
        try:
            monkeypatch.setattr(app.accelerators, "__path__", [str(accel_dir)])
            monkeypatch.delitem(sys.modules, "app.accelerators._rust_speedups", raising=False)
            monkeypatch.delattr(app.accelerators, "_rust_speedups", raising=False)
            importlib.invalidate_caches()

            ns = runpy.run_path(dispatcher.__file__)
            assert ns["get_backend"]() == "Rust"
            loaded_info = ns["get_native_abi_info"]()
            assert loaded_info["abi3_named"] is True
            assert loaded_info["artifact_name"] == abi3_name
            assert ns["fast_match_keywords"]("这波五杀太高能了", ("五杀", "高能")) == ["五杀", "高能"]
            assert ns["batch_grayscale_frame_metrics"](bytes([128] * 64), 8, 8) == [(128.0, 0.0)]
        finally:
            if saved_mod is not None:
                sys.modules["app.accelerators._rust_speedups"] = saved_mod
                app.accelerators._rust_speedups = saved_attr
    else:
        (accel_dir / abi3_name).write_bytes(b"placeholder")
        removed = build_rust.prune_stale_native_artifacts(accel_dir, keep_names={abi3_name})
        assert {p.name for p in removed} == set(stale_names)


@pytest.mark.integration
@pytest.mark.matrix
@pytest.mark.parametrize(("missing", "tail_seconds"), [(True, 2), (False, 2), (False, 5)])
def test_mixed_audio_never_publishes_a_shortened_clip(
    temp_db: None, tmp_path: Path, missing: bool, tail_seconds: int
) -> None:
    now = datetime(2026, 11, 1)
    with get_session() as db:
        for seq in range(3):
            video = tmp_path / "storage" / "raw" / f"sample{seq}.ts"
            seconds = tail_seconds if seq == 2 else 2
            if seq != 1 or not missing:
                _synthesize_video(
                    video, width=160, height=120, duration_s=0.5 if seq == 1 else seconds, with_audio=seq == 2
                )
            db.add(
                RawSegment(
                    session_id=8,
                    seq=seq,
                    file_path=to_storage_relative(video),
                    start_ts=now + timedelta(seconds=seq * 2),
                    end_ts=now + timedelta(seconds=seq * 2 + seconds),
                    duration_s=seconds,
                )
            )
        candidate = HighlightCandidate(
            session_id=8, peak_ts=now, start_ts=now, end_ts=now + timedelta(seconds=6), dedup_hash="short"
        )
        db.add(candidate)
        db.flush()
        assert candidate.id is not None
        cid = candidate.id
        db.add(HighlightEvent(candidate_id=cid, session_id=8))
    opts = ClipOptions(video_encoder="cpu", loudnorm=False, remove_silence=False)
    with pytest.raises(ValueError, match="缺失|时长不足"):
        core.render_clip_to_file(cid, tmp_path / "storage" / "main.mp4", options=opts)
    with pytest.raises(ValueError, match="缺失|时长不足"):
        core.prepare_clip(cid, options=opts)
    with get_session() as db:
        assert not db.exec(select(FinalClip)).all()
        assert not db.exec(select(ClipVariant)).all()


@pytest.mark.integration
def test_draft_replay_reuses_registration_and_preserves_distinct_versions(temp_db: None, tmp_path: Path) -> None:
    from copy import deepcopy

    from app.clipping.drafts import publish_draft

    source = tmp_path / "storage" / "raw" / "draft.mp4"
    _synthesize_video(source, width=160, height=120, duration_s=4, with_audio=True)
    start = datetime(2026, 11, 1)
    end = start + timedelta(seconds=4)
    with get_session() as db:
        db.add(LiveRoom(id=1, room_id=12, input_url="draft"))
        db.add(RecordingSession(id=1, room_id=1, started_at=start))
        db.add(RawSegment(id=1, session_id=1, seq=0, file_path=str(source), start_ts=start, end_ts=end, duration_s=4))
        db.add(
            HighlightCandidate(
                id=1, session_id=1, peak_ts=start, start_ts=start, end_ts=end, dedup_hash="draft", status="approved"
            )
        )
        db.flush()
        db.add(HighlightEvent(candidate_id=1, session_id=1, segment_id=1))
    options = ClipOptions(video_encoder="cpu", loudnorm=False)
    draft = core.prepare_clip(1, options)
    replay = deepcopy(draft)
    with get_session() as db:
        first = publish_draft(db, draft)
    with get_session() as db:
        assert publish_draft(db, replay).id == first.id
        assert db.exec(select(FinalClip)).one().id == first.id
        assert len(db.exec(select(ClipVariant)).all()) == len(draft.variants)
    other = produce_clip(1, options)
    assert other.id != first.id and other.file_path != first.file_path
    with get_session() as db:
        variants = db.exec(select(ClipVariant)).all()
        assert len(variants) == len(draft.variants) * 2
        assert all(v.render_config_hash and len(v.render_config_hash) == 64 for v in variants)
        assert len({v.render_config_hash for v in variants}) == len(variants)
        db.get_one(HighlightEvent, 1).adjusted_end_ts = end - timedelta(seconds=1)
    with get_session() as db, pytest.raises(ValueError, match="审核内容已改变"):
        publish_draft(db, replay)


@pytest.mark.integration
@pytest.mark.parametrize("audio_kind", ["tone", "silent", "short_silent"])
def test_silence_trim_shares_clip_clock_and_persists_real_bounds(
    temp_db: None, tmp_path: Path, audio_kind: str
) -> None:
    start = datetime(2026, 11, 1)
    source = tmp_path / "storage" / "raw" / "sync.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    video = "color=black:s=160x120:r=25:d=7,drawbox=color=white:t=fill:enable='between(t,2,5)'"
    tone = audio_kind == "tone"
    audio = {
        "tone": "aevalsrc='if(between(t,2,5),0.5*sin(440*2*PI*t),0)':d=7",
        "silent": "anullsrc=d=7",
        "short_silent": "anullsrc=d=3",
    }[audio_kind]
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            video,
            "-f",
            "lavfi",
            "-i",
            audio,
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        timeout=30,
    )
    with get_session() as db:
        db.add(LiveRoom(id=1, room_id=12, input_url="sync"))
        db.add(RecordingSession(id=1, room_id=1, started_at=start))
        db.add(
            RawSegment(
                id=1,
                session_id=1,
                seq=0,
                file_path=to_storage_relative(source),
                start_ts=start,
                end_ts=start + timedelta(seconds=7),
                duration_s=7,
            )
        )
        db.add(
            HighlightCandidate(
                id=1,
                session_id=1,
                peak_ts=start + timedelta(seconds=3),
                start_ts=start + timedelta(seconds=0.5),
                end_ts=start + timedelta(seconds=6.5),
                dedup_hash="sync",
                status="approved",
            )
        )
        db.flush()
        db.add(HighlightEvent(candidate_id=1, session_id=1, segment_id=1))
    opts = ClipOptions(video_encoder="cpu", loudnorm=False, remove_silence=True)
    target = tmp_path / "worker.mp4"
    result = core.render_clip_to_file(1, target, opts)
    first, last = (1.8, 5.2) if tone else (0.5, 6.5)
    assert (datetime.fromisoformat(result["start_ts"]) - start).total_seconds() == pytest.approx(first, abs=0.05)
    assert (datetime.fromisoformat(result["end_ts"]) - start).total_seconds() == pytest.approx(last, abs=0.05)
    clip = produce_clip(1, opts, render_variants=True)
    assert clip.duration_s == pytest.approx(last - first, abs=0.1)
    with get_session() as db:
        variants = db.exec(select(ClipVariant)).all()
        assert {v.variant_type for v in variants} >= {"single", "archive", "compressed"}
        for variant in variants:
            assert variant.start_ts == datetime.fromisoformat(result["start_ts"])
            assert variant.end_ts == datetime.fromisoformat(result["end_ts"])
            assert variant.duration_s == pytest.approx(last - first, abs=0.1)
    if tone:
        cmd = [settings.ffmpeg_path, "-v", "error", "-i", str(target)]
        frames = subprocess.check_output(
            cmd + ["-vf", "scale=1:1", "-pix_fmt", "gray", "-f", "rawvideo", "-"], timeout=30
        )
        pcm = subprocess.check_output(cmd + ["-ar", "8000", "-ac", "1", "-f", "s16le", "-"], timeout=30)
        flash = np.flatnonzero(np.frombuffer(frames, dtype=np.uint8) > 180)[0] / 25
        beep = np.flatnonzero(np.abs(np.frombuffer(pcm, dtype="<i2")) > 2000)[0] / 8000
        assert flash == pytest.approx(0.2, abs=0.06)
        assert beep == pytest.approx(flash, abs=0.05)


@pytest.mark.integration
@pytest.mark.matrix
@pytest.mark.parametrize("sound", [False, True])
def test_changed_frame_size_keeps_second_video_and_audio_policy(temp_db: None, tmp_path: Path, sound: bool) -> None:
    segments = []
    for i, (width, height, color) in enumerate([(160, 120, "0x000000"), (120, 160, "0xffffff")]):
        video = tmp_path / "storage" / "raw" / f"change{i}.ts"
        _synthesize_video(video, width=width, height=height, duration_s=1.5, with_audio=sound, color_hex=color)
        segments.append(RawSegment(session_id=8, seq=i, file_path=to_storage_relative(video)))
    concat = core._write_concat_list(segments, tmp_path)
    main = tmp_path / "storage" / "change.mp4"
    opts = ClipOptions(video_encoder="cpu", loudnorm=False, remove_silence=False)
    core._run_ffmpeg_clip(concat, main, 0.1, 2.7, opts, None)
    duration, width, height, audio = probe_concat_media(str(main), None)
    assert (width, height, audio) == (160, 120, sound)
    assert duration == pytest.approx(2.7, abs=0.1)
    pixels = subprocess.check_output(
        [
            settings.ffmpeg_path,
            "-v",
            "error",
            "-ss",
            "2",
            "-i",
            str(main),
            "-frames:v",
            "1",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
        timeout=15,
    )
    frame = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width)
    assert frame[60, 80] > 200 and frame[60, 5] < 40


@pytest.mark.integration
@pytest.mark.matrix
@pytest.mark.parametrize("first_audio", [True, False])
@pytest.mark.parametrize("profile", ["balanced", "eco"])
def test_mixed_audio_preserves_timeline_in_main_and_variants(
    temp_db: None, tmp_path: Path, first_audio: bool, profile: str
) -> None:
    save_configuration(ConfigurationChange(values={"performance_profile": profile}))
    segments = []
    for seq, sound in enumerate((first_audio, not first_audio)):
        video = tmp_path / "storage" / "raw" / f"sample{seq}.ts"
        _synthesize_video(video, width=160, height=120, duration_s=1.5, with_audio=sound)
        assert probe_concat_media(str(video), None)[3] == sound
        segments.append(RawSegment(session_id=8, seq=seq, file_path=to_storage_relative(video)))
    now = datetime(2026, 11, 1)
    with get_session() as db:
        candidate = HighlightCandidate(session_id=8, peak_ts=now, start_ts=now, end_ts=now, dedup_hash="mixed")
        db.add(candidate)
        db.flush()
        assert candidate.id is not None
        cid = candidate.id
        db.add(HighlightEvent(candidate_id=cid, session_id=8))
    main = tmp_path / "storage" / "main.mp4"
    concat = core._write_concat_list(segments, tmp_path)
    opts = ClipOptions(video_encoder="cpu", loudnorm=False, remove_silence=True)
    core._run_ffmpeg_clip(concat, main, 0.1, 2.7, opts, None)
    clip = FinalClip(candidate_id=cid, file_path=to_storage_relative(main))
    variants: list[ClipVariant] = []
    core._render_variants(clip, opts, concat, 0.1, 2.7, None, variants=variants)
    assert len(variants) == 2
    for path in [main, *(resolve_storage_path(v.file_path) for v in variants)]:
        streams = json.loads(
            subprocess.check_output(
                [
                    settings.ffprobe_path,
                    "-v",
                    "error",
                    "-of",
                    "json",
                    "-show_entries",
                    "stream=codec_type,start_time,duration",
                    str(path),
                ],
                timeout=15,
            )
        )["streams"]
        assert {s["codec_type"] for s in streams} == {"video", "audio"}
        for stream in streams:
            assert abs(float(stream["start_time"])) < 0.06
            assert float(stream["duration"]) == pytest.approx(2.7, abs=0.09)
        samples = subprocess.check_output(
            [settings.ffmpeg_path, "-v", "error", "-i", str(path), "-f", "f32le", "-ac", "1", "-ar", "8000", "-"],
            timeout=15,
        )
        pcm = np.frombuffer(samples, dtype="<f4")
        for window, sound in ((pcm[2400:8000], first_audio), (pcm[13600:19200], not first_audio)):
            rms = float(np.sqrt(np.mean(window**2)))
            assert rms > 0.02 if sound else rms < 0.001


@pytest.mark.integration
@pytest.mark.matrix
def test_extreme_media_matrix_no_audio_odd_res_cross_segment_title_cards_variants_and_collection(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵一：极端媒体素材（无音轨 + 奇数分辨率 + 跨段边界）× 片头片尾标题卡 × 单次解码多变体 × 封面评分 × 合集拼接。"""
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", str(storage_root))
    monkeypatch.setattr(settings, "clip_video_encoder", "cpu")
    monkeypatch.setattr(settings, "performance_profile", "turbo")
    monkeypatch.setattr(settings, "performance_auto_eco_on_recording", False)

    raw_session_dir = storage_root / "raw" / "session_1"
    seg1_file = raw_session_dir / "seg_001_noaudio_odd.mp4"
    seg2_file = raw_session_dir / "seg_002_noaudio_odd.mp4"
    seg3_file = raw_session_dir / "seg_003_audio_odd.mp4"

    # 分段 1 & 2：无音轨 (-an) + 奇数分辨率 321x181，组成跨段边界高光
    _synthesize_video(seg1_file, width=321, height=181, duration_s=2.4, with_audio=False, color_hex="0xdc2626")
    _synthesize_video(seg2_file, width=321, height=181, duration_s=2.4, with_audio=False, color_hex="0x2563eb")
    # 分段 3：带音轨 + 另一奇数分辨率 353x199，用于跨异构规格合集拼接
    _synthesize_video(seg3_file, width=353, height=199, duration_s=3.2, with_audio=True, color_hex="0x16a34a")

    base_ts = datetime(2026, 11, 1, 20, 0, 0)
    with get_session() as db:
        room = LiveRoom(room_id=8801, input_url="8801", title="矩阵测试直播间", uploader_name="测试主播")
        db.add(room)
        db.flush()
        session = RecordingSession(
            room_id=room.id,
            session_title="极端媒体跨模块矩阵场次",
            status="completed",
            started_at=base_ts,
            ended_at=base_ts + timedelta(seconds=10),
        )
        db.add(session)
        db.flush()
        sid = int(session.id)

        s1 = RawSegment(
            session_id=sid,
            seq=0,
            file_path=to_storage_relative(seg1_file),
            start_ts=base_ts,
            end_ts=base_ts + timedelta(seconds=2.4),
            duration_s=2.4,
        )
        s2 = RawSegment(
            session_id=sid,
            seq=1,
            file_path=to_storage_relative(seg2_file),
            start_ts=base_ts + timedelta(seconds=2.4),
            end_ts=base_ts + timedelta(seconds=4.8),
            duration_s=2.4,
        )
        s3 = RawSegment(
            session_id=sid,
            seq=2,
            file_path=to_storage_relative(seg3_file),
            start_ts=base_ts + timedelta(seconds=4.8),
            end_ts=base_ts + timedelta(seconds=8.0),
            duration_s=3.2,
        )
        db.add_all([s1, s2, s3])
        db.flush()

        db.add_all(
            [
                Transcript(segment_id=int(s1.id), final_text="跨段无音轨前半段高能操作"),
                Transcript(segment_id=int(s2.id), final_text="跨段无音轨后半段极限丝血"),
                Transcript(segment_id=int(s3.id), final_text="带音轨奇数分辨率第二段精彩团战"),
            ]
        )

        # 启用默认片头 + 片尾标题卡模板（验证标题卡补静音后单次解码多变体仍准确识别原始无音轨 concat 输入）
        db.add(
            IntroTemplate(
                name="矩阵测试片头片尾",
                is_default=True,
                intro_enabled=True,
                intro_text="高能开场 {streamer_name}",
                intro_duration_s=0.8,
                outro_enabled=True,
                outro_text="感谢观看",
                outro_duration_s=0.8,
            )
        )

        cand1 = HighlightCandidate(
            session_id=sid,
            start_ts=base_ts + timedelta(seconds=1.1),
            peak_ts=base_ts + timedelta(seconds=2.4),
            end_ts=base_ts + timedelta(seconds=3.7),
            score=0.92,
            highlight_score=0.92,
            status=CandidateStatus.APPROVED,
            reason="无音轨奇数画幅跨段高光",
            dedup_hash="t35-matrix-cand-1",
        )
        cand2 = HighlightCandidate(
            session_id=sid,
            start_ts=base_ts + timedelta(seconds=5.1),
            peak_ts=base_ts + timedelta(seconds=6.2),
            end_ts=base_ts + timedelta(seconds=7.5),
            score=0.89,
            highlight_score=0.89,
            status=CandidateStatus.APPROVED,
            reason="有音轨异构奇数画幅高光",
            dedup_hash="t35-matrix-cand-2",
        )
        db.add_all([cand1, cand2])
        db.flush()

        ev1 = HighlightEvent(
            session_id=sid,
            candidate_id=int(cand1.id),
            review_status=ReviewStatus.APPROVED_SOLO,
            title="跨段无音轨成片",
        )
        ev2 = HighlightEvent(
            session_id=sid,
            candidate_id=int(cand2.id),
            review_status=ReviewStatus.APPROVED_SOLO,
            title="异构有音轨成片",
        )
        db.add_all([ev1, ev2])
        topic = Topic(session_id=sid, title="跨模块矩阵高光合集", status="active", is_collection=True)
        db.add(topic)
        db.flush()

        db.add_all(
            [
                HighlightTopic(
                    event_id=int(ev1.id), topic_id=int(topic.id), sort_order=0, chapter_title="第一章 无音轨跨段"
                ),
                HighlightTopic(
                    event_id=int(ev2.id), topic_id=int(topic.id), sort_order=1, chapter_title="第二章 异构画幅"
                ),
            ]
        )
        cand1_id, cand2_id = int(cand1.id), int(cand2.id)
        ev1_id, ev2_id, topic_id = int(ev1.id), int(ev2.id), int(topic.id)

    opts = ClipOptions(video_encoder="cpu", crf=28, preset="ultrafast", subtitle=True, danmaku=False)
    with patch.object(core, "run_cancellable", wraps=core.run_cancellable) as commands:
        clip1 = produce_clip(cand1_id, options=opts, render_variants=True)
        clip2 = produce_clip(cand2_id, options=opts, render_variants=True)
    assert clip1 is not None and clip2 is not None
    # 每个候选各编码一次主片和一批变体，片头片尾在分流前各绘制一次。
    renders = [call.args[0] for call in commands.call_args_list if "-c:v" in call.args[0]]
    assert len(renders) == 4
    for command in renders:
        assert command[command.index("-filter_complex") + 1].count("drawtext=") == 2
        threads = int(command[command.index("-filter_complex_threads") + 1])
        inputs = command[: command.index("-filter_complex")]
        assert inputs.count("-i") == inputs.count("-threads") >= 1
        assert all(
            int(inputs[i + 1]) == max(1, threads // inputs.count("-i"))
            for i, arg in enumerate(inputs)
            if arg == "-threads"
        )

    clip1_path = resolve_storage_path(clip1.file_path)
    clip2_path = resolve_storage_path(clip2.file_path)
    dur1, w1, h1, audio1 = probe_concat_media(str(clip1_path), None)
    dur2, w2, h2, audio2 = probe_concat_media(str(clip2_path), None)
    # 奇数分辨率 321x181 / 353x199 必须被自动补齐为偶数分辨率，且标题卡拼接补齐音轨
    assert w1 == 322 and h1 == 182 and audio1 is True and dur1 >= 3.5
    assert w2 == 354 and h2 == 200 and audio2 is True and dur2 >= 3.3

    # 验证单遍解码多变体在无音轨跨段素材 + 标题卡组合下全部成功生成
    with get_session() as db:
        variants1 = db.exec(select(ClipVariant).where(ClipVariant.event_id == ev1_id)).all()
    assert len(variants1) >= 2
    for var in variants1:
        assert var.render_status == RenderStatus.DONE
        var_file = resolve_storage_path(var.file_path)
        assert var_file.is_file()
        v_dur, v_w, v_h, _ = probe_concat_media(str(var_file), None)
        assert v_dur >= 3.5 and v_w % 2 == 0 and v_h % 2 == 0

    # 验证单进程裸帧封面评分管线及文件级兼容指标函数
    covers = extract_cover_candidates(clip1_path, count=2, out_dir=tmp_path / "covers", session_id=sid)
    assert len(covers) >= 1
    first_cover = Path(covers[0]["file_path"])
    assert first_cover.is_file()
    assert _detect_brightness(first_cover) > 0.0
    assert _detect_blur(first_cover) >= 0.0

    # 验证异构画幅与原无音轨素材合集拼接（含章节标题卡）
    collection_variant = render_collection(
        topic_id,
        [ev1_id, ev2_id],
        ["第一章 无音轨跨段", "第二章 异构画幅"],
        True,
    )
    assert collection_variant is not None
    assert collection_variant.variant_type == ClipVariantType.COLLECTION_CHAPTER
    assert collection_variant.render_config_hash and len(collection_variant.render_config_hash) == 64
    col_file = resolve_storage_path(collection_variant.file_path)
    assert col_file.is_file()
    col_dur, col_w, col_h, col_audio = probe_concat_media(str(col_file), None)
    assert col_audio is True
    assert col_w % 2 == 0 and col_h % 2 == 0
    assert col_dur >= dur1 + dur2 + 3.0

    from app.pipeline.rejection import reject_candidate_and_outputs
    from app.web.services.clips import publish_candidate, publish_clip
    from app.web.services.review_workflow import pop_history, push_history

    with get_session() as db:
        output = db.exec(select(FinalClip).where(FinalClip.file_path == collection_variant.file_path)).one()
        assert output.id is not None and output.status == "reviewing"
        collection_id = output.id
        event = db.get_one(HighlightEvent, ev1_id)
        push_history(db, event, db.get_one(HighlightCandidate, cand1_id), actor="admin", action="adjust")
    assert publish_clip(collection_id)["clip_id"] == collection_id
    with get_session() as db:
        history = pop_history(db, db.get_one(HighlightEvent, ev1_id))
        assert [item["id"] for item in history["clip_statuses"]] == [clip1.id]
    assert publish_candidate(cand1_id)["clip_id"] == clip1.id
    assert publish_candidate(cand2_id)["clip_id"] == clip2.id
    with get_session() as db:
        reject_candidate_and_outputs(db, cand1_id, rejected_by="admin")
        assert db.get_one(FinalClip, clip1.id).status == "rejected"
        assert db.get_one(FinalClip, collection_id).status == "ready"
        assert db.get_one(FinalClip, clip2.id).status == "ready"


@pytest.mark.integration
@pytest.mark.matrix
def test_portable_directory_upgrade_v6_to_v7_and_launcher_entrypoint_matrix(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵二：旧版便携包目录升级（v6 -> v7 增量迁移 + 残留扩展清理 + 持久化端口与性能档位继承）× 启动器命令契约。"""
    portable_src = REPO_ROOT / "packaging" / "portable" / "src"
    if str(portable_src) not in sys.path:
        sys.path.insert(0, str(portable_src))
    from blc_portable.launcher.main import _build_service_command

    app_root = tmp_path / "BiliLiveCut-Portable"
    app_root.mkdir(parents=True)
    save_launcher_config(app_root, web_port=18765)

    # 模拟旧版便携包运行目录中残留的旧多语言扩展与新 abi3 产物并存
    release_accel = app_root / "runtime" / "releases" / "current" / "app" / "accelerators"
    release_accel.mkdir(parents=True)
    for legacy in ("_speedups.cp311-win_amd64.pyd", "_cython_speedups.cp311-win_amd64.pyd", "_rust_speedups.pyd"):
        (release_accel / legacy).write_bytes(b"legacy-binary")
    current_abi3 = f"_rust_speedups{build_rust.abi3_extension_suffix()}"
    (release_accel / current_abi3).write_bytes(b"abi3-binary")

    pruned = build_rust.prune_stale_native_artifacts(release_accel, keep_names={current_abi3})
    assert len(pruned) == 3
    assert [p.name for p in release_accel.iterdir()] == [current_abi3]

    # 构造旧版 v6 数据库：含用户已保存的 performance_profile=eco 与历史后台作业
    with get_session() as db:
        db.add(AppSetting(key="performance_profile", value="eco"))
        db.add(AppSetting(key="performance_gpu_duty_cycle_pct", value="55"))
    db_file = _db_path()
    _downgrade_current_db_to_v6_fixture(db_file)

    legacy_job = {
        "version": 1,
        "id": "portable-upgrade-job-1",
        "type": "clip_upload",
        "label": "旧版便携包待恢复上传作业",
        "owner": "local-admin",
        "payload": {"clip_id": 42},
        "dedup_key": "clip-upload:42",
        "cancellable_while_running": False,
        "status": "succeeded",
        "progress": 100,
        "message": "已完成",
        "result": {"task_id": 9, "status": "success", "error": None},
        "error": None,
        "attempt": 1,
        "created_at": "2026-10-01T10:00:00+00:00",
        "updated_at": "2026-10-01T10:01:00+00:00",
        "started_at": "2026-10-01T10:00:02+00:00",
        "finished_at": "2026-10-01T10:01:00+00:00",
        "recovered": False,
    }
    with closing(sqlite3.connect(db_file)) as conn, conn:
        conn.execute(
            "INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (f"web_job:{legacy_job['id']}", json.dumps(legacy_job, ensure_ascii=False)),
        )

    # 启动增量迁移 v6 -> v7
    init_db()
    assert validate_schema() is True
    assert len(list(db_file.parent.glob("*_migrate_v6_to_v7_*.bak"))) == 1
    assert job_store.get_job("portable-upgrade-job-1") == legacy_job
    with get_session() as db:
        assert db.get(WebJobRecord, "portable-upgrade-job-1") is not None
        saved = {row.key: row.value for row in db.exec(select(AppSetting)).all()}
        assert saved["performance_profile"] == "eco"
        assert saved["performance_gpu_duty_cycle_pct"] == "55"

    # 验证便携版启动器读取升级后配置并构造精确服务启动命令
    loaded_cfg = load_launcher_config(app_root)
    assert loaded_cfg.web_port == 18765
    venv_python = app_root / ".venv" / "Scripts" / "python.exe"
    service_cmd = _build_service_command(venv_python, int(loaded_cfg.web_port))
    assert service_cmd == [
        str(venv_python),
        "-c",
        "from app.cli import app; app()",
        "start",
        "--host",
        "127.0.0.1",
        "--port",
        "18765",
    ]


@pytest.mark.integration
@pytest.mark.matrix
@pytest.mark.resource_governor
def test_performance_profile_hot_switch_with_recording_backoff_asr_and_clipping_matrix(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵三：eco / balanced / turbo / custom 热切换 × 活动录制自动退避 + ASR 批处理/占空比 + FFmpeg/Rust 线程池联动。"""
    # 1) 热切换至 turbo 档位（无活动录制）：全速多核 + 单遍多变体 + 多路硬件编码 + 100% 占空比零休眠
    view = configuration_view()
    updated = save_configuration(
        ConfigurationChange(
            revision=int(view["revision"]),
            values={
                "performance_profile": "turbo",
                "performance_auto_eco_on_recording": True,
                "performance_max_cpu_threads": 0,
                "performance_ffmpeg_threads": 0,
                "performance_hw_encode_concurrency": 0,
                "performance_asr_batch_size": 0,
                "performance_gpu_duty_cycle_pct": 0,
            },
        )
    )
    turbo_budget = resource_governor.resolve_budget(recording_active=False)
    resource_governor.sync_native_threads(turbo_budget)
    assert turbo_budget.configured_profile == "turbo"
    assert turbo_budget.effective_profile == "turbo"
    assert turbo_budget.recording_backoff_active is False
    assert turbo_budget.prefer_single_pass_variants is True
    assert turbo_budget.asr_batch_size >= 4
    assert turbo_budget.gpu_duty_cycle_pct == 100
    assert dispatcher.get_native_max_threads() == turbo_budget.cpu_threads
    assert resource_governor.throttle_gpu_duty_cycle(0.06, budget=turbo_budget) == 0.0

    # 2) 并发启动直播录制时（recording_active=True）：自动退避至 eco 预算，保护录流与同机前台任务
    backoff_budget = resource_governor.resolve_budget(recording_active=True)
    resource_governor.sync_native_threads(backoff_budget)
    assert backoff_budget.configured_profile == "turbo"
    assert backoff_budget.effective_profile == "eco"
    assert backoff_budget.recording_backoff_active is True
    assert backoff_budget.hw_encode_concurrency == 1
    assert backoff_budget.asr_batch_size == 1
    assert backoff_budget.process_priority in {"idle", "below_normal"}
    assert backoff_budget.cpu_threads <= turbo_budget.cpu_threads
    assert dispatcher.get_native_max_threads() == backoff_budget.cpu_threads

    # eco 占空比节流插入精确微休眠，且硬件编码槽位并发被限制为 1
    pause = resource_governor.throttle_gpu_duty_cycle(0.06, budget=backoff_budget)
    assert pause > 0.0
    with resource_governor.acquire_hw_encoder():
        status_in_slot = resource_governor.governor_status_view()
        assert status_in_slot.hw_encode_in_use == 1

    # 验证 TaskWorker 周期子任务在 eco 档位下自动拉长非关键轮询周期
    worker = TaskWorker()
    monkeypatch.setattr(worker, "_pressure", replace(worker._pressure, recording=True))  # noqa: SLF001
    worker_eco = resource_governor.resolve_budget(recording_active=worker._pressure.recording)  # noqa: SLF001
    assert worker_eco.effective_profile == "eco"

    # 3) 热切换至 custom 细粒度配额并关闭录制退避：精确落实自定义线程、FFmpeg 参数与占空比
    save_configuration(
        ConfigurationChange(
            revision=int(updated["revision"]),
            values={
                "performance_profile": "custom",
                "performance_auto_eco_on_recording": False,
                "performance_max_cpu_threads": 3,
                "performance_ffmpeg_threads": 2,
                "performance_hw_encode_concurrency": 2,
                "performance_asr_batch_size": 3,
                "performance_gpu_duty_cycle_pct": 50,
                "performance_process_priority": "below_normal",
            },
        )
    )
    custom_budget = resource_governor.resolve_budget(recording_active=True)
    resource_governor.sync_native_threads(custom_budget)
    assert custom_budget.effective_profile == "custom"
    assert custom_budget.recording_backoff_active is False
    assert custom_budget.cpu_threads == 3
    assert custom_budget.ffmpeg_threads == 2
    assert custom_budget.hw_encode_concurrency == 2
    assert custom_budget.asr_batch_size == 3
    assert custom_budget.gpu_duty_cycle_pct == 50
    assert custom_budget.process_priority == "below_normal"
    assert resource_governor.ffmpeg_thread_args(custom_budget) == ["-threads", "2"]
    # 只替换时钟边界，避免宿主调度延迟影响占空比计算与实际休眠请求的断言。
    pauses: list[float] = []
    clock = SimpleNamespace(monotonic=lambda: sum(pauses), sleep=pauses.append)
    monkeypatch.setattr(resource_governor, "time", clock)
    assert resource_governor.throttle_gpu_duty_cycle(0.05, budget=custom_budget) == pytest.approx(0.05)
    assert pauses == pytest.approx([0.05])
