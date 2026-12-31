from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.db.entities import AppSetting, Danmaku, RawSegment, RecordingSession, SegmentTask
from app.db.session import get_session
from app.jobs.context import JobContext
from app.recording.import_comments import preprocess_comments
from app.recording.imports import get_import, prepare_import, upload_path
from app.recording.registered_media import registered_media
from tests.integration.test_recording_imports import _claim_import, _video

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Literal

    from pytest import MonkeyPatch


def _client() -> TestClient:
    from app.web.main import app

    return TestClient(app)


ROOT = "/api/recording-imports"


def _archive() -> list[dict[str, object]]:
    identity = {"version": 1, "session_id": 5, "platform": "bilibili", "source_id": "9"}
    return [
        {**identity, "received_at": f"2026-01-01T00:00:0{i}+00:00", "kind": kind, "payload": payload}
        for i, (kind, payload) in enumerate(
            [
                ("session", {}),
                (
                    "raw",
                    {
                        "cmd": "SUPER_CHAT_MESSAGE",
                        "data": {"price": 60, "message": "留言", "user_info": {"uname": "甲"}},
                    },
                ),
                ("session", {}),
                ("raw", {"cmd": "GUARD_BUY", "data": {"price": 198000, "num": 1, "username": "乙"}}),
                ("raw", {"data": {"cmd": "SEND_GIFT", "data": {"total_coin": 55000, "giftName": "花", "num": 5}}}),
                ("normalized", {"occurred_at": "2026-01-01T00:00:05Z", "content": "普通"}),
            ]
        )
    ]


def test_multipart_publish_preserves_purchases_and_part_clocks(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.clipping.core import probe_concat_media
    from app.core.config import settings
    from app.web.routers.recording_imports import _seal

    monkeypatch.setattr(settings, "segment_duration_s", 5)
    client = _client()
    data = client.post(
        ROOT,
        json={
            "title": "合场",
            "video_name": "2.mp4",
            "comments_name": "2.xml",
            "extra_parts": [{"video_name": "10.mp4", "comments_name": "10.jsonl"}],
        },
    ).json()
    base = f"{ROOT}/{data['id']}"
    path = tmp_path / "source.mp4"
    _video(path)
    assert client.put(base + "/files/video?index=2", content=b"x").status_code == 400
    assert not client.put(base + "/files/video", content=path.read_bytes()).json()["video_uploaded"]
    first = '<i><d p="99">越界</d><sc ts="1" price="30">留言</sc><gift ts="2" giftname="花" giftcount="3" price="10000"/><guard ts="3" price="198000" count="1" giftname="舰长"/><d p="3">弹幕</d></i>'
    assert not client.put(base + "/files/comments", content=first.encode()).json()["comments_uploaded"]
    assert client.put(base + "/files/video?index=1", content=path.read_bytes()).json()["video_uploaded"]
    assert client.post(base + "/start").status_code == 409
    payload = "\n".join(map(json.dumps, _archive())).encode()
    assert client.put(base + "/files/comments?index=1", content=payload).json()["comments_uploaded"]
    uid = _claim_import(_seal(data["id"]))
    result = prepare_import(JobContext(uid, Event()), uid)
    assert result == prepare_import(JobContext(uid, Event()), uid)
    with get_session() as db:
        session = db.exec(select(RecordingSession)).one()
        parts = db.exec(select(RawSegment).order_by(RawSegment.seq)).all()
        assert len({registered_media(db, part) for part in parts}) == len(db.exec(select(SegmentTask)).all()) == 6
        assert all(parts[i - 1].end_ts == parts[i].start_ts for i in range(1, len(parts)))
        for part in parts[:-1]:
            probe_concat_media(str(registered_media(db, part)), None, transition_s=part.duration_s)
        assert parts[-1].end_ts == session.ended_at == session.started_at + timedelta(seconds=24)
        events = db.exec(select(Danmaku).order_by(Danmaku.id)).all()
        assert [(event.msg_type, event.value) for event in events] == [
            ("superchat", 30),
            ("gift", 30),
            ("guard", 198),
            ("danmaku", 1),
            ("superchat", 60),
            ("guard", 198),
            ("gift", 55),
            ("danmaku", 1),
        ]
        assert [round((e.ts - session.started_at).total_seconds()) for e in events] == [1, 2, 3, 3, 13, 15, 16, 17]
        assert events[4].user == "甲" and events[4].content == "留言"
    assert not upload_path(get_import(uid), "video", 1).exists()
    assert get_import(uid).warnings == ["已忽略 1 条视频时间范围外的事件"]


def _upload_two_parts(tmp_path: Path, comments: tuple[str, str]) -> str:
    from app.web.routers.recording_imports import _seal

    client = _client()
    data = client.post(
        ROOT,
        json={
            "title": "重连",
            "video_name": "a.mp4",
            "comments_name": "a.xml",
            "extra_parts": [{"video_name": "b.mp4", "comments_name": "b.xml"}],
        },
    ).json()
    video = tmp_path / "source.mp4"
    _video(video)
    for index, xml in enumerate(comments):
        base = f"{ROOT}/{data['id']}/files"
        assert client.put(f"{base}/video?index={index}", content=video.read_bytes()).is_success
        assert client.put(f"{base}/comments?index={index}", content=xml.encode()).is_success
    return _claim_import(_seal(data["id"]))


@pytest.mark.parametrize("valid_index", [0, 1])
def test_outside_comments_in_one_part_keep_other_part_on_its_own_clock(
    temp_db: None, tmp_path: Path, valid_index: int
) -> None:
    comments = ['<i><d p="13">超出分段</d></i>'] * 2
    comments[valid_index] = '<i><d p="1">保留</d></i>'
    uid = _upload_two_parts(tmp_path, (comments[0], comments[1]))
    prepare_import(JobContext(uid, Event()), uid)
    with get_session() as db:
        session = db.exec(select(RecordingSession)).one()
        event = db.exec(select(Danmaku)).one()
        assert session.ended_at == session.started_at + timedelta(seconds=24)
        assert event.content == "保留"
        assert event.ts == session.started_at + timedelta(seconds=12 * valid_index + 1)
    assert get_import(uid).warnings == ["已忽略 1 条视频时间范围外的事件"]


@pytest.mark.parametrize(
    ("first", "last", "reason"),
    [
        ('<i><d p="13">越界</d></i>', '<i><d p="13">越界</d></i>', "所有非空事件均在视频时间范围外"),
        ('<i><d p="1">有效</d></i>', "<i>", "XML 格式无效"),
    ],
)
def test_invalid_multipart_comments_never_publish_a_partial_session(
    temp_db: None, tmp_path: Path, first: str, last: str, reason: str
) -> None:
    uid = _upload_two_parts(tmp_path, (first, last))
    with pytest.raises(ValueError, match=reason):
        prepare_import(JobContext(uid, Event()), uid)
    with get_session() as db:
        assert db.exec(select(RecordingSession)).first() is None
        assert db.exec(select(SegmentTask)).first() is None


def test_archive_keeps_physical_line_errors_across_projected_broadcasts(tmp_path: Path) -> None:
    path = tmp_path / "batch.jsonl"
    header, paid = _archive()[:2]
    broadcast = dict(paid, payload={"cmd": "ONLINE_RANK_COUNT", "data": [{"nested": [1, 2]}]})
    prefix = "\n".join(map(json.dumps, [header] + [broadcast] * 255)) + "\n"
    path.write_text(prefix + json.dumps(paid), encoding="utf-8")
    assert [(e.text, e.value) for e in preprocess_comments(path, 10).events] == [("留言", 60)]
    for invalid in [json.dumps(dict(broadcast, session_id=99)) + "\n{", json.dumps(paid).replace("{", "{\n", 1)]:
        path.write_text(prefix + invalid, encoding="utf-8")
        with pytest.raises(ValueError, match="第 257 行"):
            preprocess_comments(path, 10)


def test_archive_rejects_mixed_sources_and_bad_payment(tmp_path: Path) -> None:
    path = tmp_path / "danmaku.jsonl"
    rows = _archive()
    rows[2]["session_id"] = 6
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    with pytest.raises(ValueError, match="第 3 行"):
        preprocess_comments(path, 20)
    path = tmp_path / "x.xml"
    path.write_text('<i><gift ts="1" price="nan"/></i>', encoding="utf-8")
    with pytest.raises(ValueError, match="付费事件"):
        preprocess_comments(path, 20)


def _disk_free(monkeypatch: MonkeyPatch, directory: Path, available: Callable[[], int]) -> None:
    disk_usage = shutil.disk_usage

    def usage(path: Path) -> shutil._ntuple_diskusage:
        result = disk_usage(path)
        return result._replace(free=available()) if Path(path) == directory else result

    monkeypatch.setattr(shutil, "disk_usage", usage)


@pytest.mark.parametrize("kind", ["video", "comments"])
def test_whole_upload_preserves_recording_space_on_each_write(
    temp_db: None, monkeypatch: MonkeyPatch, kind: Literal["video", "comments"]
) -> None:
    from app.core.config import settings

    client = _client()
    uid = client.post(ROOT, json={"title": "整文件", "video_name": "a.mp4", "comments_name": "a.xml"}).json()["id"]
    target = upload_path(get_import(uid), kind)
    limit = 6 * 1024**3 + 64 * 1024**2
    monkeypatch.setattr(settings, "critical_disk_threshold_gb", 6.0)

    def available() -> int:
        written = target.with_suffix(target.suffix + ".part").stat().st_size
        return limit + 1024**2 - written

    _disk_free(monkeypatch, target.parent, available)
    url = f"{ROOT}/{uid}/files/{kind}"
    assert client.put(url, content=b"a" * (1024**2 + 1)).status_code == 507
    assert not target.exists() and not target.with_suffix(target.suffix + ".part").exists()
    assert kind not in get_import(uid).receipts
    assert client.put(url, content=b"a" * 1024**2).status_code == 200


def test_space_failure_keeps_confirmed_chunk_resumable(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.core.config import settings
    from app.recording.import_uploads import CHUNK_BYTES

    client = _client()
    uid = client.post(ROOT, json={"title": "续传", "video_name": "a.mp4"}).json()["id"]
    target = upload_path(get_import(uid), "video")
    data = b"x" * CHUNK_BYTES
    url = f"{ROOT}/{uid}/files/video?total={CHUNK_BYTES + 1}&modified=8&offset="
    assert client.put(url + "0", content=data).status_code == 200
    confirmed = get_import(uid).receipts["video"]
    free = 7 * 1024**3 + 64 * 1024**2
    monkeypatch.setattr(settings, "critical_disk_threshold_gb", 7.0)
    _disk_free(monkeypatch, target.parent, lambda: free)
    assert client.put(url + str(CHUNK_BYTES), content=b"z").status_code == 507
    assert get_import(uid).receipts["video"] == confirmed
    assert target.with_suffix(".mp4.part").read_bytes() == data
    free += 1
    assert client.put(url + str(CHUNK_BYTES), content=b"z").status_code == 200
    assert target.read_bytes() == data + b"z"


def test_split_checks_source_size_and_recording_reserve_before_publishing(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    from app.core.config import settings
    from tests.integration.test_recording_imports import _ready_import

    uid = _ready_import(monkeypatch, comments=False)
    target = upload_path(get_import(uid), "video")
    monkeypatch.setattr(settings, "critical_disk_threshold_gb", 6.5)
    free = int(6.5 * 1024**3) + target.stat().st_size + 256 * 1024**2 - 1
    directory = target.parent / "segments"
    pressure = False
    _disk_free(monkeypatch, target.parent, lambda: 0 if pressure and directory.exists() else free)
    with pytest.raises(OSError, match="空间"):
        prepare_import(JobContext(uid, Event()), uid)
    assert target.exists() and get_import(uid).session_id is None
    assert not directory.exists()
    free += 1
    pressure = True
    with pytest.raises(OSError, match="空间"):
        prepare_import(JobContext(uid, Event()), uid)
    assert target.exists() and get_import(uid).session_id is None
    assert not list(directory.iterdir())
    pressure = False
    assert prepare_import(JobContext(uid, Event()), uid)["session_id"]


def test_resumable_upload_recovers_durable_boundary_and_final_rename(temp_db: None) -> None:
    from app.recording.import_uploads import CHUNK_BYTES

    client = _client()
    uid = client.post(ROOT, json={"title": "续传", "video_name": "video.mp4"}).json()["id"]
    base = f"{ROOT}/{uid}/files/video"
    first = b"v" * CHUNK_BYTES
    query = f"?total={len(first) + 1}&modified=8&offset="
    assert client.put(base + query + "0", content=first).status_code == 200
    dest = upload_path(get_import(uid), "video")
    part = dest.with_suffix(".mp4.part")
    assert not dest.exists()
    assert _client().get(ROOT).json()["imports"][0]["receipts"]["video"]["chain"] == hashlib.sha256(first).hexdigest()
    assert client.put(base + query + "0", content=first).status_code == 409
    assert client.put(base + query + str(len(first) - 1), content=b"xx").status_code == 409
    assert (
        client.put(base + query.replace("modified=8", "modified=9") + str(len(first)), content=b"x").status_code == 409
    )
    assert client.put(base, content=b"reset").status_code == 409
    with part.open("ab") as stream:
        stream.write(b"previous")
    part.replace(dest)
    assert client.put(base + query + str(len(first)), content=b"z").json()["video_uploaded"]
    assert client.put(base + query + str(len(first)), content=b"z").status_code == 409
    assert dest.read_bytes() == first + b"z" and not part.exists()


def test_expired_chunk_reopens_only_missing_part(temp_db: None) -> None:
    from app.pipeline.managed_cleanup import cleanup_import_files
    from app.recording.import_uploads import CHUNK_BYTES
    from tests.integration.test_managed_cleanup import _expire

    client = _client()
    uid = client.post(
        ROOT, json={"title": "续传", "video_name": "a.mp4", "extra_parts": [{"video_name": "b.mp4"}]}
    ).json()["id"]
    base = f"{ROOT}/{uid}/files/video"
    assert client.put(base, content=b"done").status_code == 200
    assert (
        client.put(base + "?index=1&modified=1&offset=0&total=25000000000", content=b"v" * CHUNK_BYTES).status_code
        == 200
    )
    part = upload_path(get_import(uid), "video", 1).with_suffix(".mp4.part")
    _expire(part)
    with get_session() as db:
        db.get_one(AppSetting, f"recording_import:{uid}").updated_at = datetime.now(UTC) - timedelta(days=95)
    cleanup_import_files(None)
    assert not part.exists() and set(get_import(uid).receipts) == {"video"}
    assert client.put(base + "?index=1", content=b"again").json()["video_uploaded"]


def test_local_hardlink_registers_original_without_writing_or_deleting_it(temp_db: None, tmp_path: Path) -> None:
    from app.web.routers.recording_imports import _seal

    inbox = tmp_path / "storage" / "import-inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    source = inbox / "local.mp4"
    _video(source)
    original = source.read_bytes()
    client = _client()
    data = client.post(ROOT, json={"title": "关联", "video_name": source.name, "hardlink": True}).json()
    base = f"{ROOT}/{data['id']}"
    url = base + f"/files/video?total={len(original)}&modified={source.stat().st_mtime_ns // 1_000_000}"
    assert client.put(url, content=b"overwrite").status_code == 400
    assert client.put(url).status_code == 200
    assert client.put(url, content=b"overwrite").status_code == 409
    uid = _claim_import(_seal(data["id"]))
    prepare_import(JobContext(uid, Event()), uid)
    with get_session() as db:
        segment = db.exec(select(RawSegment)).one()
        assert registered_media(db, segment).samefile(source)
    assert source.read_bytes() == original and not upload_path(get_import(uid), "video").exists()
    assert client.delete(base).status_code == 409
    second = client.post(ROOT, json={"title": "放弃", "video_name": source.name, "hardlink": True}).json()
    assert client.put(url.replace(data["id"], second["id"])).status_code == 200
    assert client.delete(f"{ROOT}/{second['id']}").status_code == 200
    assert source.read_bytes() == original


def _request_link(client: TestClient, source: Path) -> tuple[str, str, Path]:
    response = client.post(ROOT, json={"title": "本机关联", "video_name": source.name, "hardlink": True})
    assert response.is_success
    uid = response.json()["id"]
    info = source.stat()
    url = f"{ROOT}/{uid}/files/video?total={info.st_size}&modified={info.st_mtime_ns // 1_000_000}"
    return uid, url, upload_path(get_import(uid), "video")


def test_link_uses_original_raw_location_and_rejects_ambiguous_inboxes(temp_db: None, tmp_path: Path) -> None:
    from app.core.configuration import ConfigurationChange, save_configuration

    raw = tmp_path / "external-raw"
    source = raw / "import-inbox" / "same.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"original")
    save_configuration(ConfigurationChange(values={"storage_raw_dir": str(raw)}))
    client = _client()
    uid, url, target = _request_link(client, source)
    assert target.is_relative_to(raw)
    save_configuration(ConfigurationChange(values={"storage_raw_dir": "another-raw"}))
    old = tmp_path / "storage" / "import-inbox" / source.name
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"conflict")
    shutil.copystat(source, old)
    assert client.put(url).status_code == 409
    assert not target.exists() and not get_import(uid).receipts
    old.rename(old.with_name("other.mp4"))
    assert client.put(url).status_code == 200
    assert target.samefile(source)


@pytest.mark.parametrize("existing", [True, False])
def test_link_receipt_failure_preserves_original_and_only_removes_new_link(
    temp_db: None, tmp_path: Path, existing: bool
) -> None:
    from sqlalchemy.exc import IntegrityError

    from app.db.import_records import IMPORT_PREFIX

    source = tmp_path / "storage" / "import-inbox" / "local.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"original")
    client = _client()
    uid, url, target = _request_link(client, source)
    if existing:
        target.hardlink_to(source)
    with get_session() as db:
        db.connection().exec_driver_sql(
            "CREATE TRIGGER reject_link BEFORE UPDATE ON app_settings "
            f"WHEN NEW.key = '{IMPORT_PREFIX}{uid}' BEGIN SELECT RAISE(ABORT, 'receipt rejected'); END"
        )
    with pytest.raises(IntegrityError, match="receipt rejected"):
        client.put(url)
    assert not get_import(uid).receipts
    assert target.exists() == existing
    assert source.read_bytes() == b"original"
    with get_session() as db:
        db.connection().exec_driver_sql("DROP TRIGGER reject_link")
    assert client.put(url).status_code == 200
    assert target.samefile(source) and get_import(uid).uploaded("video")


@pytest.mark.parametrize("replaced", [True, False])
def test_link_rechecks_identity_and_timestamp_before_receipt(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch, replaced: bool
) -> None:
    source = tmp_path / "storage" / "import-inbox" / "local.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"original")
    client = _client()
    uid, url, target = _request_link(client, source)
    real_link = os.link

    def link_during_change(src: Path, dst: Path, *, follow_symlinks: bool = True) -> None:
        real_link(src, dst, follow_symlinks=follow_symlinks)
        if replaced:
            other = tmp_path / "other.mp4"
            other.write_bytes(b"another")
            other.replace(target)
        else:
            os.utime(source, (1_600_000_000, 1_600_000_000))

    monkeypatch.setattr(os, "link", link_during_change)
    assert client.put(url).status_code == 409
    assert not get_import(uid).receipts
    assert source.read_bytes() == b"original"
    if replaced:
        assert target.read_bytes() == b"another"
        assert client.put(url).status_code == 409
        assert target.read_bytes() == b"another"
    else:
        assert not target.exists()


def test_missing_sidecar_does_not_supply_false_zero_coverage(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.source_policy import session_has_danmaku
    from app.web.routers.recording_imports import _seal

    client = _client()
    path = tmp_path / "source.mp4"
    _video(path)
    row = client.post(
        ROOT,
        json={
            "title": "部分弹幕",
            "video_name": "a.mp4",
            "extra_parts": [{"video_name": "b.mp4", "comments_name": "b.xml"}],
        },
    ).json()
    base = f"{ROOT}/{row['id']}/files"
    for index in range(2):
        assert client.put(base + f"/video?index={index}", content=path.read_bytes()).status_code == 200
    assert client.put(base + "/comments?index=1", content=b"<i/>").json()["comments_uploaded"]
    uid = _claim_import(_seal(row["id"]))
    prepare_import(JobContext(uid, Event()), uid)
    record = get_import(uid)
    start = record.created_at
    sid = record.session_id
    assert sid is not None and session_has_danmaku(sid)
    assert not session_has_danmaku(sid, start, start + timedelta(seconds=1))
    assert not session_has_danmaku(sid, start, start + timedelta(seconds=15))
    assert session_has_danmaku(sid, start + timedelta(seconds=13), start + timedelta(seconds=20))


def test_upload_detects_same_length_disk_damage_before_probe(temp_db: None) -> None:
    from app.web.routers.recording_imports import _seal

    client = _client()
    uid = client.post(ROOT, json={"title": "损坏", "video_name": "a.mp4"}).json()["id"]
    assert client.put(f"{ROOT}/{uid}/files/video?offset=0&total=4&modified=8", content=b"abcd").status_code == 200
    _claim_import(_seal(uid))
    upload_path(get_import(uid), "video").write_bytes(b"abce")
    with pytest.raises(ValueError, match="分片摘要"):
        prepare_import(JobContext(uid, Event()), uid)
    assert get_import(uid).session_id is None


def test_whole_upload_does_not_truncate_existing_link_and_accepts_many_parts(temp_db: None, tmp_path: Path) -> None:
    client = _client()
    uid = client.post(
        ROOT,
        json={"title": "多段", "video_name": "a.mp4", "extra_parts": [{"video_name": f"p{i}.mp4"} for i in range(31)]},
    ).json()["id"]
    path = tmp_path / "user.mp4"
    path.write_bytes(b"original")
    upload_path(get_import(uid), "video").with_suffix(".mp4.part").hardlink_to(path)
    for index in range(32):
        response = client.put(f"{ROOT}/{uid}/files/video?index={index}", content=b"replacement")
        assert response.status_code == 200
        assert response.json()["video_uploaded"] == (index == 31)
    assert path.read_bytes() == b"original"


def test_changed_hardlink_blocks_job_before_publication(temp_db: None, tmp_path: Path) -> None:
    from app.web.routers.recording_imports import _seal

    client = _client()
    path = tmp_path / "storage" / "import-inbox" / "a.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"before")
    uid = client.post(ROOT, json={"title": "本地", "video_name": path.name, "hardlink": True}).json()["id"]
    assert (
        client.put(f"{ROOT}/{uid}/files/video?total=6&modified={path.stat().st_mtime_ns // 1_000_000}").status_code
        == 200
    )
    _claim_import(_seal(uid))
    linked = upload_path(get_import(uid), "video")
    linked.unlink()
    linked.write_bytes(b"change")
    with pytest.raises(ValueError, match="硬链接视频已变化"):
        prepare_import(JobContext(uid, Event()), uid)
    assert path.read_bytes() == b"before" and get_import(uid).session_id is None
