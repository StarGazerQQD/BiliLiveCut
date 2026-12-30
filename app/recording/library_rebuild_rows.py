# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from app.analysis.chapter_contracts import CHAPTERS, ChapterEdition
from app.analysis.model_outputs import ModelOutput, output_prefix
from app.clipping.narrative import NarrativeDraft, narrative_key
from app.core.recording_storage import RecordingStorage
from app.db.candidate_origin import is_chronicle_key
from app.db.import_records import STAGED_SESSIONS
from app.db.library_identity import LIBRARY_ID_KEY
from app.db.schema import CURRENT_SCHEMA_VERSION
from app.jobs._songs import SONG_ARCHIVE, ArchivedSongExport, SongExport
from app.jobs.contracts import JobData, decode_job
from app.recording.danmaku_journal import _MAX_LINE_BYTES, _Cursor, _Message, _record_adapter
from app.recording.intents import SESSION_PREFIX, RecordingExecution
from app.recording.session_storage import (
    CURSOR_PREFIX,
    LEGACY_FILE_PREFIX,
    LOCATION_PREFIX,
    OWNER_PREFIX,
    check_archive_header,
    check_journal_header,
    session_identity,
)
from app.recording.source_clocks import CLOCK_PREFIX, IDENTITY_PREFIX, SourceIdentity
from app.recording.source_clocks import session_identity as evidence_identity
from app.sources.rooms import SourceBinding, _identity_key

# SQLite 中部分历史关联没有声明外键，复制前按来源逐项验证。
RELATIONS = {
    "live_rooms": {},
    "recording_sessions": {"room_id": "live_rooms"},
    "raw_segments": {"session_id": "recording_sessions"},
    "danmaku": {"session_id": "recording_sessions"},
    "transcripts": {"segment_id": "raw_segments"},
    "highlight_candidates": {"session_id": "recording_sessions"},
    "topics": {"session_id": "recording_sessions"},
    "highlight_events": {
        "session_id": "recording_sessions",
        "segment_id": "raw_segments",
        "topic_id": "topics",
        "candidate_id": "highlight_candidates",
    },
    "hotspot_events": {
        "session_id": "recording_sessions",
        "candidate_id": "highlight_candidates",
        "merged_into_id": "hotspot_events",
    },
    "highlight_topics": {"event_id": "highlight_events", "topic_id": "topics"},
    "final_clips": {"candidate_id": "highlight_candidates"},
    "clip_variants": {"event_id": "highlight_events"},
    "segment_tasks": {
        "session_id": "recording_sessions",
        "segment_id": "raw_segments",
        "event_id": "highlight_events",
        "candidate_id": "highlight_candidates",
        "clip_id": "final_clips",
    },
    "threshold_feedback": {"room_id": "live_rooms", "candidate_id": "highlight_candidates"},
    "upload_tasks": {"clip_id": "final_clips"},
    "upload_attempts": {"clip_id": "final_clips", "upload_task_id": "upload_tasks"},
}


def put_setting(db: sqlite3.Connection, key: str, value: str) -> None:
    """写入新库专用的来源索引和已验证的历史元数据。"""
    db.execute(
        "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?)",
        (key, value, datetime.now(UTC).replace(tzinfo=None).isoformat(" ")),
    )


def _setting(db: sqlite3.Connection, key: str) -> str | None:
    item = db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return item[0] if item else None


def _verify_input(db: sqlite3.Connection, target: sqlite3.Connection) -> int:
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables.issuperset({*RELATIONS, "schema_meta", "app_settings"}):
        raise ValueError("来源库缺少历史媒体库所需的数据表")
    row = db.execute("SELECT schema_version FROM schema_meta WHERE id=1").fetchone()
    if row is None or row[0] not in {CURRENT_SCHEMA_VERSION, CURRENT_SCHEMA_VERSION - 1, 5}:
        raise ValueError("只支持当前及受支持的历史 Schema 版本")
    for table, relations in RELATIONS.items():
        cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        expected = {r[1] for r in target.execute(f"PRAGMA table_info({table})")}
        if row[0] == 5:
            expected.update(
                {"recording_sessions": {"quality", "stream_url"}, "clip_variants": {"backup_path"}}.get(table, set())
            )
        if cols != expected:
            raise ValueError(f"Schema {row[0]} 的表 {table} 与预期结构不符")
        if db.execute(f"SELECT 1 FROM {table} WHERE id <= 0 LIMIT 1").fetchone():
            raise ValueError(f"{table} 含无效主键")
        for field, parent in relations.items():
            published = f"AND c.session_id NOT IN ({STAGED_SESSIONS})" if table == "danmaku" else ""
            if db.execute(
                f"SELECT 1 FROM {table} c LEFT JOIN {parent} p ON c.{field}=p.id "
                f"WHERE c.{field} IS NOT NULL AND p.id IS NULL {published} LIMIT 1"
            ).fetchone():
                raise ValueError(f"来源库关联缺失：{table}.{field} → {parent}")
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("来源数据库完整性检查失败")
    return row[0]


def _mapped_file(value: str, root: Path, mappings: dict[Path, Path]) -> Path:
    source = Path(value)
    if not value.strip() or ".." in source.parts:
        raise ValueError("历史媒体路径无效")
    path = root / source
    for old, new in sorted(mappings.items(), key=lambda pair: len(pair[0].parts), reverse=True):
        if path.is_relative_to(old):
            path = new / path.relative_to(old)
            break
    if path.resolve() != path or not any(path.is_relative_to(base) for base in (root, *mappings.values())):
        raise ValueError("媒体路径超出指定目录，请指定其实际原片或弹幕根目录")
    return path


def _archive_songs(
    db: sqlite3.Connection,
    target: sqlite3.Connection,
    root: Path,
    mappings: dict[Path, Path],
    sessions: dict[int, int],
    offset: int,
) -> None:
    """按新场次保存可下载的歌单，不恢复旧任务或复制成品。"""
    latest: dict[int, tuple[bool, str, str]] = {}

    def save(entry: ArchivedSongExport, *, local: bool) -> None:
        old = entry.export.session_id
        if old not in sessions:
            return
        entry.clips = _mapped_file(str(entry.clips), root, mappings)
        entry.export.session_id = old + offset
        put_setting(target, entry.key, entry.model_dump_json())
        rank = (local, entry.updated_at, entry.key)
        sid = entry.export.session_id
        if sid not in latest or rank > latest[sid]:
            latest[sid] = rank

    def save_job(job: JobData, job_id: str, attempt: int, dedup: str) -> None:
        result = SongExport.from_job(job, job_id, attempt, dedup)
        save(
            ArchivedSongExport(
                export=result, clips=root / "clips", physical_session=result.session_id, updated_at=job["updated_at"]
            ),
            local=True,
        )

    for key, raw in db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (SONG_ARCHIVE + "*",)):
        archived = ArchivedSongExport.model_validate_json(raw)
        if archived.key != key:
            raise ValueError("歌回归档与来源场次或作业不一致")
        save(archived, local=False)
    legacy = "SELECT key,value FROM app_settings WHERE key GLOB 'web_job:*'"
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_jobs'").fetchone():
        legacy += " AND NOT EXISTS (SELECT 1 FROM web_jobs WHERE job_id=substr(key,length('web_job:')+1))"
        for job_id, attempt, dedup, raw in db.execute(
            "SELECT job_id,attempt,dedup_key,payload_json FROM web_jobs "
            "WHERE job_type='singing_stream' AND status='succeeded'"
        ):
            save_job(decode_job(raw), job_id, attempt, dedup)
    for key, raw in db.execute(legacy):
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("type") != "singing_stream" or data.get("status") != "succeeded":
            continue
        job = decode_job(raw)
        save_job(job, key.removeprefix("web_job:"), job["attempt"], job["dedup_key"] or "")
    for sid, (_, _, key) in latest.items():
        put_setting(target, f"library_rebuild:latest_singing:{sid}", key)


def _archive_model_outputs(
    db: sqlite3.Connection, target: sqlite3.Connection, old: int, new: int, offsets: dict[str, int]
) -> None:
    prefix = output_prefix(old)
    rows = db.execute("SELECT key,value,updated_at FROM app_settings WHERE key GLOB ?", (prefix + "*",))
    for key, value, updated_at in rows:
        output = ModelOutput.model_validate_json(value)
        if output.storage_key(old) != key:
            raise ValueError("模型输出与来源场次或目标不一致")
        if output.kind == "session-summary":
            if output.target_id != old:
                raise ValueError("总结输出与来源场次不一致")
            output.target_id = new
        else:
            table = "hotspot_events" if output.kind == "hotspot" else "raw_segments"
            output.target_id += offsets[table]
        target.execute(
            "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?)",
            (output.storage_key(new), output.model_dump_json(), updated_at),
        )


def _archive_summaries(db: sqlite3.Connection, target: sqlite3.Connection, old: int, new: int, offset: int) -> None:
    """按新编号保留来源中已生成的正文，恢复后的界面可读取历史结果。"""
    from app.analysis.segment_summary import _STEP, ARCHIVED_SEGMENTS_PREFIX, SummaryStep
    from app.analysis.session_summary import _RESULT_PREFIX, ARCHIVED_SUMMARY_PREFIX, _decode_result

    whole = _decode_result(_setting(db, f"{_RESULT_PREFIX}{old}")) or _decode_result(
        _setting(db, f"{ARCHIVED_SUMMARY_PREFIX}{old}")
    )
    snapshots: dict[str, dict[str, object]] = json.loads(_setting(db, f"{ARCHIVED_SEGMENTS_PREFIX}{old}") or "{}")
    for key, raw_value in db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (f"{_STEP}{old}:*",)):
        step = SummaryStep.model_validate_json(raw_value)
        if step.session_id != old or key != f"{_STEP}{old}:{step.segment_id}":
            raise ValueError(f"场次 {old} 的分段总结身份不一致")
        if step.status in {"pending", "running"} and step.previous:
            previous = SummaryStep.model_validate(step.previous)
            if (previous.session_id, previous.segment_id, previous.signature) == (old, step.segment_id, step.signature):
                step = previous
        if step.status == "ready" and step.summary:
            snapshots[str(step.segment_id)] = {
                "summary_status": "archived",
                "context_summary": step.summary,
                "summary_needs_context": step.needs_context,
            }
    if not whole and not snapshots:
        return
    ids = {r[0] for r in db.execute("SELECT id FROM raw_segments WHERE session_id=?", (old,))}
    if whole:
        if whole["session_id"] != old:
            raise ValueError(f"场次 {old} 的整场总结身份不一致")
        whole["session_id"] = new
        for gap in whole["coverage"].get("missing", []):
            segment = gap.get("segment_id")
            if segment in ids:
                gap["segment_id"] = segment + offset
            elif segment is not None:
                gap["source_segment_id"] = segment
                gap["segment_id"] = None
        put_setting(target, f"{ARCHIVED_SUMMARY_PREFIX}{new}", json.dumps(whole, ensure_ascii=False))
    mapped = {str(int(key) + offset): value for key, value in snapshots.items() if int(key) in ids}
    if mapped:
        put_setting(target, f"{ARCHIVED_SEGMENTS_PREFIX}{new}", json.dumps(mapped, ensure_ascii=False))


def _settle(table: str, row: dict[str, Any], number: int) -> None:
    if table == "live_rooms":
        for key in (
            "enabled",
            "authorized",
            "schedule_enabled",
            "auto_record",
            "auto_analyze",
            "auto_approve",
            "auto_render",
            "auto_upload",
            "auto_threshold_enabled",
        ):
            row[key] = 0
    elif table == "recording_sessions":
        row["status"] = "archived"
    elif table == "raw_segments" and row["status"] == "recorded":
        row["status"] = "archived"
    elif table == "highlight_candidates":
        row["dedup_hash"] = f"library:{number}:{row['dedup_hash']}"
    elif table == "hotspot_events":
        row["event_key"] = f"library:{number}:{row['event_key']}"
    elif table == "segment_tasks":
        if row["stage"] not in {"completed", "failed", "cancelled"}:
            row["stage"] = "cancelled"
        row.update(
            pipeline_key=f"pipeline:{row['segment_id']}",
            stage_key=None,
            lease_token=None,
            claimed_at=None,
            claimed_by=None,
            heartbeat_at=None,
            next_retry_at=None,
        )
    elif table == "clip_variants" and row["render_status"] in {"queued", "rendering"}:
        row["render_status"] = "failed"
    elif table == "upload_tasks":
        if row["status"] in {"queued", "uploading", "preparing", "failed_retryable"}:
            row["status"] = "reconciliation_required"
        row.update(claimed_by=None, scheduled_at=None)
    elif table == "upload_attempts":
        if row["status"] in {"prepared", "in_progress"}:
            row["status"] = "reconciliation_required"
        row.update(lease_token=None, created_by_worker=None)


def _map_hotspot_segments(raw: str, ids: set[int], offset: int) -> str:
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return raw
    changed = False
    for item in payload["items"]:
        detail = item.get("detail") if isinstance(item, dict) else None
        if not isinstance(detail, dict) or type(detail.get("segment_id")) is not int:
            continue
        original = detail["segment_id"]
        if original in ids:
            detail["segment_id"] = original + offset
        else:
            # 旧引用缺失或指向其他场次，保留原值供追溯，禁止解析为新库中的同号文件。
            detail["source_segment_id"] = original
            detail["segment_id"] = None
        changed = True
    return json.dumps(payload, ensure_ascii=False) if changed else raw


def _pending(
    db: sqlite3.Connection,
    target: sqlite3.Connection,
    old: int,
    new: int,
    room: int,
    physical: int,
    journal: Path,
    owner: str | None,
    check_cancelled: Callable[[], None] | None,
) -> None:
    value = _setting(db, f"{CURSOR_PREFIX}{old}")
    if not value and not journal.exists():
        return
    if journal.resolve() != journal or not journal.is_file():
        raise ValueError(f"场次 {old} 的补做记录缺失或重定向")
    platform, public_id = target.execute("SELECT platform,room_id FROM live_rooms WHERE id=?", (room,)).fetchone()
    old_room, started = db.execute("SELECT room_id,started_at FROM recording_sessions WHERE id=?", (old,)).fetchone()
    cursor = _Cursor.model_validate_json(value) if value else None
    with journal.open("rb") as stream:
        header = check_journal_header(stream, physical, owner)
        first, end = stream.tell(), stream.seek(0, 2)
        if cursor:
            if cursor.identity != header.identity or not first <= cursor.offset <= end:
                raise ValueError(f"场次 {old} 的补做游标无效")
            stream.seek(cursor.offset - 1)
            if stream.read(1) != b"\n":
                raise ValueError("弹幕补做游标未指向完整行边界")
            if cursor.unconfirmed_tail_bytes:
                if (
                    end - cursor.offset != cursor.unconfirmed_tail_bytes
                    or cursor.unconfirmed_tail_bytes > _MAX_LINE_BYTES
                ):
                    raise ValueError("弹幕补做尾行长度不符")
                if hashlib.sha256(stream.read()).hexdigest() != cursor.unconfirmed_tail_sha256:
                    raise ValueError("弹幕补做尾行身份不符")
                return
            if cursor.closed and cursor.offset != end:
                raise ValueError("已结束的补做记录有未登记数据")
        else:
            if db.execute("SELECT 1 FROM danmaku WHERE session_id=? LIMIT 1", (old,)).fetchone():
                raise ValueError(f"场次 {old} 同时有库内弹幕和无游标的补做记录，无法核实是否重复")
            stream.seek(first)
        index = 0
        while line := stream.readline(_MAX_LINE_BYTES + 1):
            if check_cancelled and index % 1024 == 0:
                check_cancelled()
            index += 1
            if len(line) > _MAX_LINE_BYTES or not line.endswith(b"\n"):
                raise ValueError(f"场次 {old} 的补做记录包含未确认的尾行")
            item = _record_adapter.validate_json(line)
            if isinstance(item, _Message):
                expected = public_id if platform == "bilibili" else old_room
                if item.room_id != expected or (
                    owner is None
                    and platform == "bilibili"
                    and item.ts.replace(tzinfo=item.ts.tzinfo or UTC)
                    < datetime.fromisoformat(started).replace(tzinfo=UTC)
                ):
                    raise ValueError(f"场次 {old} 的补做消息与历史房间或时间不符")
                stamp = (
                    item.ts.replace(tzinfo=item.ts.tzinfo or UTC).astimezone(UTC).replace(tzinfo=None).isoformat(" ")
                )
                inserted = target.execute(
                    "INSERT INTO danmaku(session_id,room_id,ts,msg_type,user,content,value) VALUES(?,?,?,?,?,?,?)",
                    (
                        new,
                        public_id if platform == "bilibili" else room,
                        stamp,
                        item.msg_type,
                        item.user,
                        item.content,
                        item.value,
                    ),
                )
                if item.clock:
                    put_setting(target, f"{CLOCK_PREFIX}{inserted.lastrowid}", item.clock.model_dump_json())
            else:
                key = f"session_danmaku:{new}"
                target.execute("DELETE FROM app_settings WHERE key=?", (key,))
                put_setting(target, key, item.evidence.model_dump_json())


def import_library(
    db: sqlite3.Connection,
    target: sqlite3.Connection,
    number: int,
    root: Path,
    raw: Path | None,
    danmaku: Path | None,
    directory_maps: dict[Path, Path],
    check_cancelled: Callable[[], None] | None,
) -> dict[str, Any]:
    """复制历史业务行，分别映射来源库内部主键和原文件编号。"""
    version = _verify_input(db, target)
    library_id = _setting(db, LIBRARY_ID_KEY)
    if library_id is None:
        # 只读旧库没有持久 UUID；标注本次输入快照，随后嵌套重建时沿用原值。
        path = Path(db.execute("PRAGMA database_list").fetchone()[2]).resolve(strict=True)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        library_id = "snapshot-" + digest
    else:
        library_id = UUID(library_id).hex
    offsets = {table: target.execute(f"SELECT coalesce(max(id),0) FROM {table}").fetchone()[0] for table in RELATIONS}
    rooms: dict[int, int] = {}
    platforms: dict[int, str] = {}
    session_rooms: dict[int, int] = {}
    session_segments: dict[int, set[int]] = {}
    paths: dict[int, dict[Path, Path]] = {}
    journals = []
    media_roots: dict[int, tuple[Path, Path]] = {}
    missing = 0
    for table, relations in RELATIONS.items():
        columns = [r[1] for r in target.execute(f"PRAGMA table_info({table})")]
        names = ",".join(columns)
        sql = f"INSERT INTO {table}({names}) VALUES({','.join('?' for _ in columns)})"
        published = f"WHERE session_id NOT IN ({STAGED_SESSIONS})" if table == "danmaku" else ""
        for index, original in enumerate(db.execute(f"SELECT {names} FROM {table} {published} ORDER BY id")):
            if check_cancelled and index % 1024 == 0:
                check_cancelled()
            row = dict(original)
            old_id = row["id"]
            row["id"] += offsets[table]
            for field, parent in relations.items():
                old_parent = row[field]
                if old_parent is not None:
                    row[field] = rooms[old_parent] if parent == "live_rooms" else old_parent + offsets[parent]
            if table == "live_rooms":
                platforms[old_id] = row["platform"]
                binding_json = _setting(db, f"source_room:{old_id}")
                if binding_json:
                    binding = SourceBinding.model_validate_json(binding_json)
                    key = _identity_key(binding.room)
                    if (
                        binding.room_db_id != old_id
                        or binding.room.platform != row["platform"]
                        or (row["platform"] == "bilibili" and binding.room.source_id != str(row["room_id"]))
                        or _setting(db, key) != binding_json
                    ):
                        raise ValueError(f"房间 {old_id} 的双向来源登记不一致")
                    previous = _setting(target, key)
                    if previous:
                        rooms[old_id] = SourceBinding.model_validate_json(previous).room_db_id
                        continue
                    updated = binding.model_copy(update={"room_db_id": row["id"]}).model_dump_json()
                    put_setting(target, key, updated)
                    put_setting(target, f"source_room:{row['id']}", updated)
                rooms[old_id] = row["id"]
            elif table == "recording_sessions":
                sid = row["id"]
                session_rooms[old_id] = original["room_id"]
                location_json = _setting(db, f"{LOCATION_PREFIX}{old_id}")
                layout = RecordingStorage.model_validate_json(location_json or "{}")
                local = _setting(db, f"local_source:{old_id}")
                if not location_json and local and platforms[original["room_id"]] == "local":
                    import_id = json.loads(local).get("import_id")
                    if import_id:
                        layout = RecordingStorage(import_id=import_id, detached_import=True)
                physical = layout.source_session_id or old_id
                original_raw, original_chat = root / layout.raw, root / layout.danmaku
                raw_root = raw or _mapped_file(str(original_raw), root, directory_maps)
                chat_root = danmaku or _mapped_file(str(original_chat), root, directory_maps)
                paths[old_id] = {**directory_maps, original_raw: raw_root}
                for old_base, copy_base in directory_maps.items():
                    if original_raw.is_relative_to(copy_base):
                        paths[old_id][old_base / original_raw.relative_to(copy_base)] = raw_root
                clips_original = Path(layout.source_clips) if layout.source_clips else root / "clips"
                clips = _mapped_file(str(clips_original), root, directory_maps)
                location = RecordingStorage(
                    raw=str(raw_root),
                    danmaku=str(chat_root),
                    import_id=layout.import_id,
                    source_session_id=physical,
                    source_clips=str(clips),
                    detached_import=layout.detached_import,
                )
                media_roots[old_id] = location.media_root(sid, root), raw_root
                owner = _setting(db, f"{OWNER_PREFIX}{old_id}")
                evidence = _setting(db, f"{IDENTITY_PREFIX}{old_id}")
                if evidence:
                    identity = SourceIdentity.model_validate_json(evidence)
                else:
                    platform, source = db.execute(
                        "SELECT platform,input_url FROM live_rooms WHERE id=?", (original["room_id"],)
                    ).fetchone()
                    identity = evidence_identity(
                        owner, platform, source, datetime.fromisoformat(row["started_at"]), old_id
                    )
                    execution = _setting(db, f"{SESSION_PREFIX}{old_id}")
                    if execution:
                        identity.attempts = [
                            attempt.prefix for attempt in RecordingExecution.model_validate_json(execution).attempts
                        ]
                for kind in ("raw_segments", "danmaku", "transcripts", "highlight_candidates", "hotspot_events"):
                    identity.offsets[kind] = identity.offsets.get(kind, 0) + offsets[kind]
                if identity.library_id is None:
                    previous_import = _setting(db, f"library_rebuild:session:{old_id}")
                    if previous_import and (previous_source := json.loads(previous_import).get("source")) is not None:
                        identity.library_id = f"{library_id}-source-{previous_source}"
                    else:
                        identity.library_id = library_id
                if identity.original_session_id is None and identity.origin != "archive":
                    identity.original_session_id = physical
                put_setting(target, f"{IDENTITY_PREFIX}{sid}", identity.model_dump_json())
                for folder in {location.session_dir(sid, root), location.session_dir(sid, root, danmaku=True)}:
                    if folder.exists() and session_identity(folder) != owner:
                        raise ValueError(f"场次 {old_id} 与所选原件目录身份不一致")
                archive = location.session_dir(sid, root, danmaku=True) / "danmaku.jsonl"
                if archive.is_file():
                    if archive.resolve() != archive:
                        raise ValueError("弹幕档案路径不能重定向")
                    with archive.open("rb") as stream:
                        header = check_archive_header(
                            stream, physical, owner, datetime.fromisoformat(row["started_at"])
                        )
                    room = db.execute(
                        "SELECT platform,room_id FROM live_rooms WHERE id=?", (original["room_id"],)
                    ).fetchone()
                    binding_json = _setting(db, f"source_room:{original['room_id']}")
                    source_id = SourceBinding.model_validate_json(binding_json).room.source_id if binding_json else None
                    if room["platform"] == "bilibili":
                        source_id = str(room["room_id"])
                    if header.platform != room["platform"] or (source_id is not None and header.source_id != source_id):
                        raise ValueError(f"场次 {old_id} 的弹幕原档与来源房间不符")
                put_setting(target, f"{LOCATION_PREFIX}{sid}", location.model_dump_json())
                if owner:
                    put_setting(target, f"{OWNER_PREFIX}{sid}", owner)
                if layout.source_session_id is None:
                    journals.append(
                        (old_id, sid, row["room_id"], physical, archive.with_name("danmaku-pending.jsonl"), owner)
                    )
                put_setting(
                    target,
                    f"library_rebuild:session:{sid}",
                    json.dumps({"source": number, "session_id": old_id, "status": row["status"]}),
                )
                for prefix in ("session_metadata:", "session_danmaku:", "local_source:"):
                    value = _setting(db, f"{prefix}{old_id}")
                    if value:
                        put_setting(target, f"{prefix}{sid}", value)
                _archive_summaries(db, target, old_id, sid, offsets["raw_segments"])
                _archive_model_outputs(db, target, old_id, sid, offsets)
                _copy_evidence(db, target, old_id, sid, offsets["raw_segments"])
                from app.analysis.reanalysis_versions import PREFIX, Edition

                for key, raw_version in db.execute(
                    "SELECT key,value FROM app_settings WHERE key GLOB ?", (f"{PREFIX}{old_id}:*",)
                ):
                    edition = Edition.model_validate_json(raw_version)
                    suffix = f"{edition.group}:{edition.revision:016d}"
                    if key != f"{PREFIX}{old_id}:{suffix}" or edition.target.session_id != old_id:
                        raise ValueError("重评版本与来源场次不一致")
                    put_setting(target, f"{PREFIX}{sid}:{suffix}", edition.remap(sid, offsets).model_dump_json())
                chapters_prefix = f"{CHAPTERS}{old_id}:"
                stored_cut = _setting(db, narrative_key(old_id))
                if stored_cut is not None:
                    cut = NarrativeDraft.model_validate_json(stored_cut)
                    put_setting(target, narrative_key(sid), cut.remap(offsets).model_dump_json())
                for key, saved_edition in db.execute(
                    "SELECT key,value FROM app_settings WHERE key GLOB ?", (chapters_prefix + "*",)
                ):
                    edition = ChapterEdition.model_validate_json(saved_edition)
                    if key[len(chapters_prefix) :] != f"{edition.revision:016d}":
                        raise ValueError("章节序号与保存的修订不符")
                    put_setting(target, f"{CHAPTERS}{sid}:{edition.revision:016d}", saved_edition)
                prefix = f"session_title_change:{old_id}:"
                for key, value in db.execute(
                    "SELECT key,value FROM app_settings WHERE substr(key,1,?)=?", (len(prefix), prefix)
                ):
                    put_setting(target, f"session_title_change:{sid}:{key[len(prefix) :]}", value)
            elif table == "raw_segments":
                session_segments.setdefault(original["session_id"], set()).add(old_id)
                saved = _setting(db, f"editorial_segment:{old_id}")
                if saved:
                    snapshot = json.loads(saved)
                    if snapshot.get("schema_version") != "segment-editorial-v1" or snapshot.get("segment_id") != old_id:
                        raise ValueError(f"分段 {old_id} 的编辑窗口身份不一致")
                    snapshot["segment_id"] = row["id"]
                    for window in snapshot.get("windows", []):
                        if window.get("candidate_id") is not None:
                            window["candidate_id"] += offsets["highlight_candidates"]
                    put_setting(target, f"editorial_segment:{row['id']}", json.dumps(snapshot, ensure_ascii=False))
            elif table == "danmaku":
                room = session_rooms[original["session_id"]]
                if platforms[room] != "bilibili":
                    row["room_id"] = rooms[room]
            elif table == "hotspot_events" and row["evidence_json"]:
                row["evidence_json"] = _map_hotspot_segments(
                    row["evidence_json"], session_segments.get(original["session_id"], set()), offsets["raw_segments"]
                )
            elif table == "highlight_events":
                features = json.loads(row["features_json"] or "{}")
                workflow = features.pop("_review_workflow", None)
                previous = _setting(db, f"library_rebuild:review:{old_id}")
                history = json.loads(previous) if previous else []
                if workflow is not None:
                    # 来源库的撤销快照含旧编号和运行状态，只保留历史动作，不接管领取或撤销权。
                    history.extend(
                        {k: v for k, v in item.items() if k not in {"task_states", "clip_statuses"}}
                        for item in workflow.get("history", [])
                    )
                    if workflow.get("draft") is not None:
                        features["_review_workflow"] = {
                            **workflow,
                            "claimed_by": None,
                            "claimed_at": None,
                            "claim_expires_at": None,
                            "history": [],
                        }
                    row["features_json"] = json.dumps(features, ensure_ascii=False)
                if previous is not None or workflow is not None:
                    put_setting(target, f"library_rebuild:review:{row['id']}", json.dumps(history, ensure_ascii=False))
            if table in {"raw_segments", "clip_variants", "final_clips"}:
                mapping = paths[original["session_id"]] if table == "raw_segments" else directory_maps
                for field in ("file_path", "cover_path"):
                    if row.get(field):
                        path = _mapped_file(row[field], root, mapping)
                        if table == "raw_segments":
                            allowed, legacy_raw = media_roots[original["session_id"]]
                            if not path.is_relative_to(allowed) and path.parent != legacy_raw:
                                raise ValueError(f"分段 {old_id} 的文件不属于登记的场次目录")
                            if path.parent == legacy_raw:
                                put_setting(target, f"{LEGACY_FILE_PREFIX}{row['session_id']}:{row['id']}", str(path))
                        row[field] = str(path)
                        missing += int(not path.is_file())
            _settle(table, row, number)
            if table == "highlight_candidates":
                from app.clipping.approved_sources import ApprovalHistory, approval_key

                if is_chronicle_key(original["dedup_hash"]) and row["features_json"]:
                    features = json.loads(row["features_json"])
                    chronicle = features.get("chronicle")
                    # 旧版未保存来源编号，不能推测为发起场次。
                    if chronicle and any("session_id" in item for item in chronicle["ranges"]):
                        mapped = NarrativeDraft.model_validate(chronicle).remap(offsets)
                        features["chronicle"] = mapped.model_dump(exclude_none=True)
                        row["features_json"] = json.dumps(features, ensure_ascii=False)
                saved = _setting(db, approval_key(old_id, original["dedup_hash"]))
                if saved is not None:
                    ApprovalHistory.model_validate_json(saved)
                    put_setting(target, approval_key(row["id"], row["dedup_hash"]), saved)
                cut_key = narrative_key(original["session_id"], old_id, original["dedup_hash"])
                stored_cut = _setting(db, cut_key)
                if stored_cut is not None:
                    cut = NarrativeDraft.model_validate_json(stored_cut)
                    new_cut_key = narrative_key(row["session_id"], row["id"], row["dedup_hash"])
                    put_setting(target, new_cut_key, cut.remap(offsets).model_dump_json())
            target.execute(sql, tuple(row[column] for column in columns))
    _archive_songs(db, target, root, directory_maps, session_rooms, offsets["recording_sessions"])
    _copy_hint_sources(db, target, rooms)
    _copy_knowledge(db, target, offsets, check_cancelled)
    _copy_interactions(db, target, offsets["recording_sessions"], check_cancelled)
    from app.analysis.editorial_samples import PREFIX as sample_prefix
    from app.analysis.knowledge import stable_id
    from app.analysis.transcription.vocabulary import WINDOW_USE

    for key, value in db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (WINDOW_USE + "*",)):
        if key != WINDOW_USE + stable_id(value):
            raise ValueError("窗口词表收据与保存时的摘要不同")
        saved = _setting(target, key)
        if saved is None:
            put_setting(target, key, value)
        elif saved != value:
            raise ValueError("同一窗口的词表收据内容冲突")

    for key, value in db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (sample_prefix + "*",)):
        saved = _setting(target, key)
        if value not in {"tuning", "holdout"} or (saved is not None and saved != value):
            raise ValueError("编辑样本分组无效或与同源场次冲突")
        if saved is None:
            put_setting(target, key, value)
    for key, value in db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (f"{CLOCK_PREFIX}[0-9]*",)):
        old_id = int(key.removeprefix(CLOCK_PREFIX))
        if db.execute("SELECT 1 FROM danmaku WHERE id=?", (old_id,)).fetchone():
            put_setting(target, f"{CLOCK_PREFIX}{old_id + offsets['danmaku']}", value)
    for original_id, sid, room_id, physical, journal, owner in journals:
        _pending(db, target, original_id, sid, room_id, physical, journal, owner, check_cancelled)
    return {"schema": version, "id_offsets": offsets, "rooms": rooms, "missing_files": missing}


def _copy_hint_sources(db: sqlite3.Connection, target: sqlite3.Connection, rooms: dict[int, int]) -> None:
    from app.analysis.room_config import effective_hotwords, load_room_config
    from app.analysis.source_history import HINT_PREFIX
    from app.db.entities import LiveRoom

    for old, new in rooms.items():
        bindings = _setting(db, f"{HINT_PREFIX}{old}")
        if not bindings:
            continue
        key = f"{HINT_PREFIX}{new}"
        config = target.execute("SELECT room_config_json FROM live_rooms WHERE id=?", (new,)).fetchone()[0]
        terms = set(effective_hotwords(load_room_config(LiveRoom(room_config_json=config))))
        existing = _setting(target, key)
        retained = json.loads(existing or "{}")
        for term, roots in json.loads(bindings).items():
            if term in terms:
                retained[term] = sorted(set(retained.get(term, [])) | set(roots))
        if retained:
            value = json.dumps(retained, ensure_ascii=False)
            if existing is None:
                put_setting(target, key, value)
            else:
                target.execute("UPDATE app_settings SET value=? WHERE key=?", (value, key))


def _upsert_target_edge(target: sqlite3.Connection, edge: Any, raw_json: str) -> None:
    from app.analysis.interaction_graph import Edge

    existing = target.execute(
        "SELECT edge_json FROM interaction_edges WHERE edge_id=? AND version=?",
        (edge.id, edge.version),
    ).fetchone()
    if existing is not None:
        previous = Edge.model_validate_json(existing[0])
        if previous != edge:
            if (
                edge.version != 1
                or edge.state != "pending"
                or edge.actor is not None
                or previous.model_dump(exclude={"at"}) != edge.model_dump(exclude={"at"})
            ):
                raise ValueError("所选媒体库包含同一互动关系修订的不同内容")
            if edge.at < previous.at:
                target.execute(
                    "UPDATE interaction_edges SET at_iso=?, edge_json=? WHERE edge_id=? AND version=?",
                    (edge.at.isoformat(), raw_json, edge.id, edge.version),
                )
        return
    target.execute(
        """INSERT INTO interaction_edges(
               edge_id, version, source_event_id, target_event_id,
               relation, state, at_iso, is_latest, edge_json
           ) VALUES(?,?,?,?,?,?,?,0,?)""",
        (
            edge.id,
            edge.version,
            edge.source,
            edge.target,
            edge.relation,
            edge.state,
            edge.at.isoformat(),
            raw_json,
        ),
    )


def _refresh_target_edge_latest_flags(target: sqlite3.Connection) -> None:
    target.execute("UPDATE interaction_edges SET is_latest = 0")
    target.execute(
        """UPDATE interaction_edges SET is_latest = 1
           WHERE (edge_id, version) IN (
               SELECT edge_id, max(version) FROM interaction_edges GROUP BY edge_id
           )"""
    )


def _copy_interactions(
    db: sqlite3.Connection, target: sqlite3.Connection, session_offset: int, check_cancelled: Callable[[], None] | None
) -> None:
    """重编号本机索引（同时兼容 v5/v6 app_settings 快照与 v7 独立关系表）；关系历史按内容合并。"""
    from app.analysis.interaction_graph import Edge
    from app.analysis.interaction_index import (
        EDGE,
        EVENT,
        INDEX,
        MEMBERS,
        EventRecord,
        IndexState,
        build_event_row_params,
        edge_id,
    )
    from app.analysis.knowledge import stable_id

    source_tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    now_str = datetime.now(UTC).replace(tzinfo=None).isoformat(" ")

    # 1) 兼容读取 v5/v6 旧库 app_settings 中的 interaction:v1:* 记录
    for prefix in (INDEX, MEMBERS, EDGE):
        for n, (key, value) in enumerate(
            db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (prefix + "*",))
        ):
            if check_cancelled and n % 1024 == 0:
                check_cancelled()
            suffix = key.removeprefix(prefix)
            if prefix == EDGE:
                edge = Edge.model_validate_json(value)
                if suffix != f"{edge.id}:{edge.version:016d}" or edge.id != edge_id(
                    edge.relation, edge.source, edge.target
                ):
                    raise ValueError("互动关系编号与来源不符")
                _upsert_target_edge(target, edge, value)
            else:
                sid, separator, _rest = suffix.partition(":")
                if (
                    separator
                    or not sid.isdecimal()
                    or not db.execute("SELECT 1 FROM recording_sessions WHERE id=?", (int(sid),)).fetchone()
                ):
                    raise ValueError("互动来源场次不存在")
                new_sid = int(sid) + session_offset
                if prefix == MEMBERS:
                    members = json.loads(value)
                    if not isinstance(members, dict):
                        raise ValueError("互动成员清单无效")
                    for i, (eid, raw_digest) in enumerate(members.items()):
                        if check_cancelled and i % 256 == 0:
                            check_cancelled()
                        is_active = not str(raw_digest).startswith("~")
                        digest = str(raw_digest).removeprefix("~")
                        record_raw = _setting(db, f"{EVENT}{sid}:{eid}:{digest}")
                        if record_raw is None or stable_id(record_raw) != digest:
                            raise ValueError("互动索引编号与来源不符")
                        parsed_rec = EventRecord.model_validate_json(record_raw)
                        if parsed_rec.event.id != eid:
                            raise ValueError("互动索引编号与来源不符")
                        target.execute(
                            """INSERT INTO interaction_events(
                                   session_id, event_id, digest, kind, source, actor, uid, upstream,
                                   revision, stamp, record_ord, offset_ord, body_text, record_json
                               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(session_id, event_id, digest) DO NOTHING""",
                            build_event_row_params(new_sid, parsed_rec, record_json=record_raw, digest=digest),
                        )
                        target.execute(
                            """INSERT INTO interaction_members(session_id, event_id, digest, active)
                               VALUES(?,?,?,?)""",
                            (new_sid, eid, digest, int(is_active)),
                        )
                else:
                    st = IndexState.model_validate_json(value)
                    target.execute(
                        """INSERT INTO interaction_index_states(session_id, origin, community, state_json, updated_at)
                           VALUES(?,?,?,?,?)""",
                        (new_sid, st.origin, st.community, value, now_str),
                    )

    # 2) 读取 v7+ 独立关系表中的互动索引、成员、事件与有向边
    if "interaction_index_states" in source_tables:
        for sid, origin, community, state_json in db.execute(
            "SELECT session_id, origin, community, state_json FROM interaction_index_states"
        ):
            if not db.execute("SELECT 1 FROM recording_sessions WHERE id=?", (int(sid),)).fetchone():
                raise ValueError("互动来源场次不存在")
            st = IndexState.model_validate_json(state_json)
            if (st.origin, st.community) != (origin, community):
                raise ValueError("互动索引状态元数据不一致")
            new_sid = int(sid) + session_offset
            target.execute(
                """INSERT INTO interaction_index_states(session_id, origin, community, state_json, updated_at)
                   VALUES(?,?,?,?,?)""",
                (new_sid, origin, community, state_json, now_str),
            )

    if "interaction_members" in source_tables and "interaction_events" in source_tables:
        for i, (sid, eid, digest, is_active) in enumerate(
            db.execute("SELECT session_id, event_id, digest, active FROM interaction_members")
        ):
            if check_cancelled and i % 256 == 0:
                check_cancelled()
            if not db.execute("SELECT 1 FROM recording_sessions WHERE id=?", (int(sid),)).fetchone():
                raise ValueError("互动来源场次不存在")
            ev_row = db.execute(
                "SELECT record_json FROM interaction_events WHERE session_id=? AND event_id=? AND digest=?",
                (sid, eid, digest),
            ).fetchone()
            if ev_row is None or stable_id(ev_row[0]) != digest:
                raise ValueError("互动索引编号与来源不符")
            parsed_rec = EventRecord.model_validate_json(ev_row[0])
            if parsed_rec.event.id != eid:
                raise ValueError("互动索引编号与来源不符")
            new_sid = int(sid) + session_offset
            target.execute(
                """INSERT INTO interaction_events(
                       session_id, event_id, digest, kind, source, actor, uid, upstream,
                       revision, stamp, record_ord, offset_ord, body_text, record_json
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(session_id, event_id, digest) DO NOTHING""",
                build_event_row_params(new_sid, parsed_rec, record_json=ev_row[0], digest=digest),
            )
            target.execute(
                """INSERT INTO interaction_members(session_id, event_id, digest, active)
                   VALUES(?,?,?,?)""",
                (new_sid, eid, digest, int(bool(is_active))),
            )

    if "interaction_edges" in source_tables:
        for n, (eid_col, ver_col, edge_json) in enumerate(
            db.execute("SELECT edge_id, version, edge_json FROM interaction_edges ORDER BY edge_id, version")
        ):
            if check_cancelled and n % 1024 == 0:
                check_cancelled()
            edge = Edge.model_validate_json(edge_json)
            if (edge.id, edge.version) != (eid_col, ver_col) or edge.id != edge_id(
                edge.relation, edge.source, edge.target
            ):
                raise ValueError("互动关系编号与来源不符")
            _upsert_target_edge(target, edge, edge_json)

    _refresh_target_edge_latest_flags(target)


def _copy_knowledge(
    db: sqlite3.Connection,
    target: sqlite3.Connection,
    offsets: dict[str, int],
    check_cancelled: Callable[[], None] | None,
) -> None:
    """只搬运权威记录与本机索引；两个快照含同一版本时必须逐项相符。"""
    from app.analysis.knowledge import LOCATOR, REVISION, Version
    from app.analysis.knowledge_sources import LocalSource

    for prefix in (REVISION, LOCATOR):
        for index, (key, value) in enumerate(
            db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (prefix + "*",))
        ):
            if check_cancelled and index % 1024 == 0:
                check_cancelled()
            if prefix == REVISION:
                existing = _setting(target, key)
                entry = Version.model_validate_json(value)
                if key != f"{REVISION}{entry.entry}:{entry.sequence:016d}":
                    raise ValueError("知识修订编号与来源记录不一致")
                if existing is not None and Version.model_validate_json(existing) != entry:
                    raise ValueError("所选媒体库含有同一知识修订的不同内容")
            else:
                local = LocalSource.model_validate_json(value)
                root_hash = key.removeprefix(LOCATOR).partition(":")[0]
                if key != local.locator_key(root_hash) or len(root_hash) != 64:
                    raise ValueError("知识来源索引编号与本机位置不一致")
                local.session_id += offsets["recording_sessions"]
                local.row_id += offsets["raw_segments" if local.kind == "audio" else "danmaku"]
                key = local.locator_key(root_hash)
                value = local.model_dump_json()
                existing = _setting(target, key)
            if existing is None:
                put_setting(target, key, value)


def _copy_evidence(db: sqlite3.Connection, target: sqlite3.Connection, old: int, new: int, offset: int) -> None:
    """复制不可变来源修订和冻结输入，只有当前库的分段索引随导入重映射。"""
    from app.analysis.source_history import REVISION_PREFIX, SUMMARY_PREFIX, SourceRevision
    from app.analysis.summary_history import FrozenSummary

    for namespace in (REVISION_PREFIX, SUMMARY_PREFIX):
        prefix = f"{namespace}{old}:"
        for key, value in db.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (prefix + "*",)):
            segment, suffix = key[len(prefix) :].split(":", 1)
            if namespace == SUMMARY_PREFIX:
                frozen = FrozenSummary.model_validate_json(value)
                for source in frozen.sources:
                    source.segment_id += offset
                for item in frozen.input_memory + frozen.output_memory:
                    item["source_ids"] = [i + offset for i in item["source_ids"]]
                value = frozen.model_dump_json()
            else:
                SourceRevision.model_validate_json(value)
            put_setting(target, f"{namespace}{new}:{int(segment) + offset}:{suffix}", value)
