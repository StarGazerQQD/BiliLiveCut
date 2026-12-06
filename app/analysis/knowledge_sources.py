# ruff: noqa: D100
from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from app.analysis.knowledge import LOCATOR, Evidence, Scope, Statement, automatic_enabled, create_entry, stable_id
from app.analysis.source_history import ensure_history, journal, source_address
from app.db.entities import AppSetting, Danmaku, RawSegment, Transcript
from app.db.library_identity import media_library_id
from app.recording.source_location import SourceLocation, message_clocks, session_maps

if TYPE_CHECKING:
    from app.analysis.summary_history import FrozenSummary


class LocalSource(BaseModel):
    """本库内的素材编号，重建时只改写这组定位信息。"""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["audio", "chat"]
    session_id: int = Field(gt=0)
    row_id: int = Field(gt=0)

    def locator_key(self, root_hash: str) -> str:
        """同一原片的不同库快照分别登记，便于找回各自的转写版本。"""
        return f"{LOCATOR}{root_hash}:{self.session_id}:{self.kind}:{self.row_id}"


class EvidenceView(BaseModel):
    """保存的历史版本及当前可定位的位置。"""

    evidence: Evidence
    local: LocalSource | None = None
    location: SourceLocation | None = None
    excerpt: str | None = None
    state: Literal["located", "missing", "ambiguous", "revision_missing"] = "missing"


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC) if value else None


def _register(db: Session, source: LocalSource, evidence: Evidence) -> Evidence:
    key = source.locator_key(stable_id(evidence.root))
    saved = db.get(AppSetting, key)
    if saved is None:
        db.add(AppSetting(key=key, value=source.model_dump_json()))
    elif LocalSource.model_validate_json(saved.value) != source:
        raise ValueError("同一来源指向多个本机素材，需核对归属")
    return evidence


def audio_reference(db: Session, segment: RawSegment, revision: str | None) -> Evidence:
    """对原片使用来源库和原始分段身份，另行固定已消费的转写版本。"""
    address = source_address(db, segment, initialize=True)
    if not address.library or not address.session_key or segment.id is None:
        raise ValueError("分段缺少可核对的来源身份")
    evidence = Evidence(
        kind="audio",
        root=f"{address.library}/{address.session_key}:raw_segments:{address.segment}",
        revision=revision,
        observed_at=_utc(address.start),
    )
    return _register(db, LocalSource(kind="audio", session_id=segment.session_id, row_id=segment.id), evidence)


def capture(db: Session, source: LocalSource) -> Evidence:
    """只接受场次实际登记的素材，由服务端生成证据引用。"""
    if source.kind == "audio":
        seg = db.get(RawSegment, source.row_id)
        if seg is None or seg.session_id != source.session_id:
            raise ValueError("原片不属于所选场次")
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == seg.id)).first()
        history = ensure_history(db, transcript) if transcript else []
        return audio_reference(db, seg, history[-1].id if history else None)
    chat = db.get(Danmaku, source.row_id)
    media = session_maps(db, [source.session_id]).get(source.session_id)
    if chat is None or media is None or chat.session_id != source.session_id:
        raise ValueError("弹幕不属于所选场次")
    position = media.comment(chat, message_clocks(db, [source.row_id]).get(source.row_id))
    library = media.identity.library_id or media_library_id(db, create=True)
    return _register(
        db,
        source,
        Evidence(
            kind="chat",
            root=f"{library}/{position.evidence_id}",
            observed_at=_utc(position.occurred_at or chat.ts),
            chat_text=chat.content,
        ),
    )


def candidates(db: Session, evidence: Evidence) -> Iterator[EvidenceView]:
    """可能有多份同源副本，各自校验原始身份和固定修订。"""
    prefix = LOCATOR + stable_id(evidence.root) + ":"
    rows = db.exec(
        select(AppSetting.value).where(AppSetting.key.between(prefix, prefix + "~")).order_by(AppSetting.key)
    )
    for value in rows:
        yield _candidate(db, evidence, LocalSource.model_validate_json(value))


def _candidate(db: Session, evidence: Evidence, local: LocalSource) -> EvidenceView:
    view = EvidenceView(evidence=evidence, local=local, excerpt=evidence.chat_text)
    media = session_maps(db, [local.session_id]).get(local.session_id)
    if local.kind != evidence.kind:
        view.state = "ambiguous"
        return view
    if local.kind == "chat":
        chat = db.get(Danmaku, local.row_id)
        if chat is None or media is None:
            return view
        position = media.comment(chat, message_clocks(db, [local.row_id]).get(local.row_id))
        library = media.identity.library_id or media_library_id(db)
        if (
            chat.session_id != local.session_id
            or evidence.root != f"{library}/{position.evidence_id}"
            or (evidence.chat_text is not None and chat.content != evidence.chat_text)
        ):
            view.state = "ambiguous"
            return view
        view.excerpt, view.location = chat.content, position
    else:
        seg = db.get(RawSegment, local.row_id)
        history = journal(db, local.session_id, local.row_id)
        pinned = next((v for v in history if v.id == evidence.revision), None)
        if pinned:
            addr = pinned.address
            if evidence.root != f"{addr.library}/{addr.session_key}:raw_segments:{addr.segment}":
                view.state = "ambiguous"
                return view
            view.excerpt = pinned.text
        if seg is None or media is None:
            return view
        address = source_address(db, seg)
        if (
            seg.session_id != local.session_id
            or evidence.root != f"{address.library}/{address.session_key}:raw_segments:{address.segment}"
        ):
            view.state = "ambiguous"
            return view
        if evidence.revision and pinned is None:
            view.state = "revision_missing"
            return view
        view.location = media.transcript(seg)
    view.state = "located"
    return view


def accumulate_summary(db: Session, sid: int, frozen: FrozenSummary) -> None:
    """随已成功的摘要事务记录有出处的待审判断；关闭期间不产生知识条目。"""
    if frozen.stage != "summary" or not frozen.summary or not automatic_enabled(db):
        return
    target = next((item for item in frozen.sources if item.role == "target"), None)
    if target is None or target.revision is None:
        return
    sources: list[Evidence] = []
    for item in [target, *(s for s in frozen.sources if s != target)]:
        segment = db.get(RawSegment, item.segment_id)
        if segment is not None and segment.session_id == sid and item.revision is not None:
            ref = audio_reference(db, segment, item.revision)
            if ref not in sources:
                sources.append(ref)
    if sources and sources[0].revision == target.revision:
        address = source_address(db, db.get_one(RawSegment, target.segment_id))
        if not address.library or not address.session_key:
            raise ValueError("摘要来源缺少原库或场次身份")
        scope = Scope(
            kind="session",
            key=stable_id(address.library, address.session_key),
            label=f"{address.library[:8]} · {address.session or sid}",
        )
        create_entry(
            db,
            scope,
            Statement(topic=f"分段摘要 · {address.segment}", body=frozen.summary),
            sources,
            actor=None,
            operation=frozen.operation,
        )
