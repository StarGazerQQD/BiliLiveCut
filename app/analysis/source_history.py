# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field
from sqlmodel import Session, select

from app.analysis.transcription.content import auxiliary_fields
from app.db.entities import AppSetting, Danmaku, DanmakuType, LiveRoom, RawSegment, RecordingSession, Transcript
from app.db.library_identity import media_library_id
from app.recording.session_storage import OWNER_PREFIX
from app.recording.source_clocks import IDENTITY_PREFIX, SourceIdentity, session_identity

REVISION_PREFIX = "evidence_transcript:v1:"
SUMMARY_PREFIX = "evidence_summary:v1:"
HINT_PREFIX = "evidence_hotwords:v1:"


class SourceAddress(BaseModel):
    """原始库与媒体编号在重建后仍保留，播放时另行解析当前库的位置。"""

    library: str | None
    session_key: str | None
    session: int | None
    segment: int
    uploader: str | None
    start: datetime | None
    end: datetime | None
    duration_s: float | None


class SourceRevision(BaseModel):
    """一次可回放的原文状态；重写回相同正文仍是新的修订。"""

    id: str
    sequence: int
    previous: str | None
    available_at: AwareDatetime | None
    kind: Literal["asr", "manual", "withdrawn", "legacy"]
    address: SourceAddress
    text: str | None
    base_text: str | None = None
    words_json: str | None = None
    engine: str | None = None
    model_id: str | None = None
    model_revision: str | None = None
    actor: str | None = None
    prompt: str | None = None
    aliases: dict[str, str] | None = None
    vocabulary: dict[str, object] | None = None
    sentence_timing: dict[str, object] | None = None
    hint_sources: dict[str, list[str]] = Field(default_factory=dict)
    correction_sources: list[str] = Field(default_factory=list)

    def chains(self) -> set[str]:
        """按直接素材身份合并重复引用，热词提示与录音分别保留。"""
        roots = {root for values in self.hint_sources.values() for root in values} | set(self.correction_sources)
        if self.address.library and self.address.session_key:
            roots.add(f"{self.address.library}/{self.address.session_key}:raw_segments:{self.address.segment}")
        return roots


def correction_sources(db: Session, segment: RawSegment, message_ids: list[int]) -> list[str]:
    """人工明确选择同场 SC 时保存原始证据身份，避免根据词面推断来源。"""
    if not message_ids:
        return []
    from app.recording.source_location import message_clocks, session_maps

    media = session_maps(db, [segment.session_id]).get(segment.session_id)
    if media is None:
        raise ValueError("校正引用的直播场次不存在")
    library = media.identity.library_id or media_library_id(db, create=True)
    clocks = message_clocks(db, message_ids)
    roots = []
    for mid in dict.fromkeys(message_ids):
        msg = db.get(Danmaku, mid)
        if msg is None or msg.session_id != segment.session_id or msg.msg_type != DanmakuType.SUPERCHAT:
            raise ValueError("校正引用必须是当前场次已登记的 SC")
        roots.append(f"{library}/{media.comment(msg, clocks.get(mid)).evidence_id}")
    return roots


def remember_hint_sources(db: Session, room_id: int, terms: list[str], roots: list[str]) -> None:
    """保留人工选用的来源，供同一房间后续使用这些词时引用。"""
    key = f"{HINT_PREFIX}{room_id}"
    row = db.get(AppSetting, key) or AppSetting(key=key, value="{}")
    bindings = json.loads(row.value)
    for term in terms:
        if roots:
            bindings[term] = sorted(set(bindings.get(term, [])) | set(roots))
    row.value = json.dumps(bindings, ensure_ascii=False)
    db.add(row)


def prompt_sources(db: Session, segment: RawSegment, terms: list[str]) -> dict[str, list[str]]:
    """按送入识别器的完整词条找回登记的来源。"""
    if not terms:
        return {}
    session = db.get(RecordingSession, segment.session_id)
    row = db.get(AppSetting, f"{HINT_PREFIX}{session.room_id}") if session else None
    bindings = json.loads(row.value) if row else {}
    return {term: bindings[term] for term in terms if term in bindings}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def original_session(db: Session, session: RecordingSession, room: LiveRoom | None) -> SourceIdentity:
    """读取重建前的场次归属，沿用旧库已有的身份算法。"""
    assert session.id is not None
    saved = db.get(AppSetting, f"{IDENTITY_PREFIX}{session.id}")
    if saved:
        return SourceIdentity.model_validate_json(saved.value)
    owner = db.get(AppSetting, f"{OWNER_PREFIX}{session.id}")
    return session_identity(
        owner.value if owner else None,
        room.platform if room else "unknown",
        room.input_url if room else "",
        session.started_at,
        session.id,
    )


def source_address(db: Session, segment: RawSegment, *, initialize: bool = False) -> SourceAddress:
    """读取场次最初的库、编号和主播归属，孤立的历史分段保留未知状态。"""
    session = db.get(RecordingSession, segment.session_id)
    room = db.get(LiveRoom, session.room_id) if session is not None else None
    identity = original_session(db, session, room) if session else None
    if session is None:
        saved = db.get(AppSetting, f"{IDENTITY_PREFIX}{segment.session_id}")
        identity = SourceIdentity.model_validate_json(saved.value) if saved else None
    assert segment.id is not None
    return SourceAddress(
        library=(identity.library_id if identity else None) or media_library_id(db, create=initialize),
        session_key=identity.namespace if identity else None,
        session=(
            identity.original_session_id
            if identity.origin == "archive"
            else identity.original_session_id or segment.session_id
        )
        if identity
        else None,
        segment=segment.seq
        if identity and identity.origin == "archive"
        else segment.id - (identity.offsets.get("raw_segments", 0) if identity else 0),
        uploader=room.uploader_name if room else None,
        start=segment.start_ts,
        end=segment.end_ts,
        duration_s=segment.duration_s,
    )


def journal(db: Session, session_id: int, segment_id: int) -> list[SourceRevision]:
    """按已提交的修订顺序返回分段状态，包括已撤回的版本。"""
    prefix = f"{REVISION_PREFIX}{session_id}:{segment_id}:"
    rows = db.exec(
        select(AppSetting.value).where(AppSetting.key.between(prefix, prefix + "~")).order_by(AppSetting.key)
    )
    return [SourceRevision.model_validate_json(value) for value in rows]


def revision_marker(transcript: Transcript | None) -> str | None:
    """旧转写没有版本标记时沿用原签名。"""
    if transcript and transcript.auxiliary_json and '"source_revision_id"' in transcript.auxiliary_json:
        return auxiliary_fields(transcript.auxiliary_json).get("source_revision_id")
    return None


def observed_revisions(transcript: Transcript, address: SourceAddress) -> list[SourceRevision]:
    """从旧人工校正记录重建已知顺序；缺日期的校正保留未知时间。"""
    aux = auxiliary_fields(transcript.auxiliary_json)
    edits = aux.get("corrections") or ([aux["manual_correction"]] if aux.get("manual_correction") else [])
    if not isinstance(edits, list) or any(not isinstance(edit, dict) for edit in edits):
        raise ValueError("人工校正历史格式无效，无法还原修订")
    seed = f"{address.library}:{address.session_key}:{address.segment}:{transcript.created_at}"
    initial = edits[0].get("original_text") if edits else transcript.final_text
    unknown_manual = transcript.final_text_source == "manual" and not edits
    # 旧版每次纠错只保存最后一笔，无法确定该笔前文何时产生。
    last_edit_only = bool(aux.get("manual_correction") and not aux.get("corrections"))
    first = SourceRevision(
        id=hashlib.sha256(f"{seed}:0".encode()).hexdigest(),
        sequence=1,
        previous=None,
        available_at=None if unknown_manual or last_edit_only else _utc(transcript.created_at),
        kind="manual" if unknown_manual else "legacy",
        address=address,
        text=initial,
        base_text=transcript.base_text,
        words_json=edits[0].get("previous_words_json") if edits else transcript.words_json,
        sentence_timing=edits[0].get("previous_timing") if edits else aux.get("asr_timing"),
        engine=transcript.primary_backend,
        model_id=transcript.primary_model_id,
        model_revision=transcript.primary_model_revision,
        prompt=aux.get("asr_prompt"),
        aliases=aux.get("asr_aliases"),
        vocabulary=aux.get("asr_vocabulary"),
        hint_sources=aux.get("asr_hint_sources", {}),
    )
    states = [first]
    for index, edit in enumerate(edits, 1):
        next_edit = edits[index] if index < len(edits) else {}
        stamp = edit.get("corrected_at")
        states.append(
            first.model_copy(
                update={
                    "id": hashlib.sha256(f"{seed}:{index}".encode()).hexdigest(),
                    "sequence": index + 1,
                    "previous": states[-1].id,
                    "kind": "manual",
                    "text": edit.get("corrected_text", next_edit.get("original_text", transcript.final_text)),
                    "words_json": next_edit.get("previous_words_json"),
                    "sentence_timing": next_edit.get("previous_timing"),
                    "available_at": _utc(datetime.fromisoformat(stamp)) if stamp else None,
                    "actor": edit.get("actor"),
                    "correction_sources": edit.get("source_refs", []),
                }
            )
        )
    return states


def _insert(db: Session, segment: RawSegment, revision: SourceRevision) -> None:
    key = f"{REVISION_PREFIX}{segment.session_id}:{segment.id}:{revision.sequence:016d}"
    db.add(AppSetting(key=key, value=revision.model_dump_json()))
    db.flush()


def ensure_history(db: Session, transcript: Transcript) -> list[SourceRevision]:
    """首次修改或消费遗留转写时，在调用方事务中固化可核对的旧版本。"""
    segment = db.get(RawSegment, transcript.segment_id)
    if segment is None:
        return []
    states = journal(db, segment.session_id, transcript.segment_id)
    if states:
        return states
    states = observed_revisions(transcript, source_address(db, segment, initialize=True))
    for item in states:
        _insert(db, segment, item)
    return states


def append_revision(
    db: Session, transcript: Transcript, kind: Literal["asr", "manual", "withdrawn"], *, actor: str | None = None
) -> SourceRevision | None:
    """与原文写入或删除共同提交，保存确实消费的提示及可用时间。"""
    segment = db.get(RawSegment, transcript.segment_id)
    if segment is None:
        return None
    previous = journal(db, segment.session_id, transcript.segment_id)
    aux = auxiliary_fields(transcript.auxiliary_json)
    latest = SourceRevision(
        id=uuid4().hex,
        sequence=previous[-1].sequence + 1 if previous else 1,
        previous=previous[-1].id if previous else None,
        available_at=datetime.now(UTC),
        kind=kind,
        address=source_address(db, segment, initialize=True),
        text=None if kind == "withdrawn" else transcript.final_text,
        words_json=None if kind == "withdrawn" else transcript.words_json,
        sentence_timing=aux.get("asr_timing") if kind != "withdrawn" else None,
        base_text=transcript.base_text,
        engine=transcript.primary_backend,
        actor=actor,
        model_id=transcript.primary_model_id,
        model_revision=transcript.primary_model_revision,
        prompt=aux.get("asr_prompt"),
        aliases=aux.get("asr_aliases"),
        vocabulary=aux.get("asr_vocabulary"),
        hint_sources=aux.get("asr_hint_sources", {}),
        correction_sources=aux.get("manual_correction", {}).get("source_refs", []) if kind == "manual" else [],
    )
    _insert(db, segment, latest)
    if kind != "withdrawn":
        aux["source_revision_id"] = latest.id
        transcript.auxiliary_json = json.dumps(aux, ensure_ascii=False)
        db.add(transcript)
    return latest


def withdraw_transcript(db: Session, transcript: Transcript) -> None:
    """在替换可重算结果前保存撤回事件；失败回滚时两者均保留原状。"""
    ensure_history(db, transcript)
    append_revision(db, transcript, "withdrawn")
    db.delete(transcript)
