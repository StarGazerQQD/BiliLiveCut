# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from sqlmodel import Session

from app.analysis.knowledge import MissingKnowledgeScope, ScopeKind, scope_for, stable_id
from app.analysis.knowledge_search import search
from app.analysis.room_config import effective_hotwords, load_room_config
from app.analysis.transcription.models import ASRTranscriptResult, prompt_evidence
from app.db.entities import AppSetting, LiveRoom, RawSegment, RecordingSession

WINDOW_USE = "asr_window_vocabulary:v1:"


def remember_window(
    db: Session, segment: RawSegment, event_key: str, start: float, end: float, receipt: dict[str, object]
) -> str:
    """按原片身份、窗口和实际词表保存收据，重算窗口仍可定位旧依据。"""
    from app.analysis.source_history import source_address

    address = source_address(db, segment, initialize=True)
    payload = json.dumps(
        {
            "library": address.library,
            "session": address.session_key,
            "segment": address.segment,
            "event": event_key,
            "start": start,
            "end": end,
            "receipt": receipt,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    ref = WINDOW_USE + stable_id(payload)
    if db.get(AppSetting, ref) is None:
        db.add(AppSetting(key=ref, value=payload))
    return ref


class TermRevision(BaseModel):
    """词条与原始知识版本的固定引用。"""

    entry: str
    sequence: int
    term: str
    variant: str | None
    scope: ScopeKind
    key: str


class Vocabulary(BaseModel):
    """在识别开始前一并读取提示、文本替换规则和证据来源。"""

    terms: list[str]
    aliases: dict[str, str]
    sources: dict[str, list[str]]
    revisions: list[TermRevision] = Field(default_factory=list)
    speaker_room: int | None = Field(default=None, exclude=True)

    @property
    def prompt(self) -> str | None:
        """后端协议使用的有序提示字符串。"""
        return ", ".join(self.terms) or None

    def fingerprint(self) -> str | None:
        """相同提示文本采用了新的知识版本时也应重新判断断点。"""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest() if self.revisions else None

    def evidence(self, result: ASRTranscriptResult, applied: set[str]) -> dict[str, object]:
        """记录实际发送的提示及完整词条；仅在文本发生变化时标记替换。"""
        receipt = prompt_evidence(result, self.terms, self.sources, self.aliases)
        supported = result.backend in {"openai_compatible", "funasr-nano", "qwen3_asr"}
        prompt = str(receipt["asr_prompt"] or "") if supported else ""
        statuses: dict[str, str] = {}
        offset = 0
        for term in self.terms:
            status: Literal["not_invoked", "unsupported", "truncated", "split", "supplied"]
            if result.metadata.get("primary_invoked") is False:
                status = "not_invoked"
            elif not supported:
                status = "unsupported"
            elif offset + len(term) > len(prompt):
                status = "truncated"
            elif result.backend == "funasr-nano" and "," in term:
                status = "split"
            else:
                status = "supplied"
            statuses[term] = status
            offset += len(term) + 2
        if not supported:
            receipt.update(asr_prompt=None, asr_hint_sources={})
        receipt["asr_vocabulary"] = {
            "engine": result.backend,
            "terms": statuses,
            "revisions": [
                {
                    **r.model_dump(),
                    "alias_key": r.variant.casefold()
                    if r.variant and self.aliases.get(r.variant.casefold()) == r.term
                    else None,
                }
                for r in self.revisions
            ],
            "applied_aliases": sorted(applied),
            "engine_terms": [s.strip() for s in prompt.split(",") if s.strip()]
            if result.backend == "funasr-nano"
            else None,
        }
        return receipt


def for_segment(db: Session, segment: RawSegment) -> Vocabulary:
    """仅消费当时有效、明确确认并归属于本场或同一平台主播的词条。"""
    from app.analysis.source_history import prompt_sources

    session = db.get(RecordingSession, segment.session_id)
    room = db.get(LiveRoom, session.room_id) if session else None
    config = load_room_config(room)
    terms = effective_hotwords(config)
    vocabulary = Vocabulary(terms=terms, aliases=config["aliases"], sources=prompt_sources(db, segment, terms))
    if room and room.platform == "bilibili" and room.room_id and room.room_id > 0:
        vocabulary.speaker_room = room.room_id
    _include_knowledge(db, segment.session_id, vocabulary)
    return vocabulary


def search_terms(db: Session, sid: int | None, query: str) -> tuple[str, ...]:
    """仅将完整词条扩展为本场有效的同义写法，保留原词的字面匹配。"""
    if sid is None or not query:
        return (query,)
    vocabulary = Vocabulary(terms=[], aliases={}, sources={})
    _include_knowledge(db, sid, vocabulary)
    literal = query.casefold()
    raw_canonical = vocabulary.aliases.get(literal, query)
    canonical = raw_canonical.casefold()
    # 全文索引保留原词和折叠词，并仅扩展在当前场次仍有效的别名。
    terms = [query, literal, raw_canonical, canonical]
    terms.extend(term for term in vocabulary.terms if term.casefold() == canonical)
    aliases = {alias for alias, term in vocabulary.aliases.items() if term.casefold() == canonical}
    terms.extend(sorted(aliases))
    terms.extend(
        rev.variant
        for rev in vocabulary.revisions
        if rev.variant and rev.variant.casefold() in aliases and rev.term.casefold() == canonical
    )
    return tuple(dict.fromkeys(terms))


def _include_knowledge(db: Session, sid: int, vocabulary: Vocabulary) -> None:
    now = datetime.now(UTC)
    seen = set(vocabulary.terms)
    for kind in ("creator", "session"):
        try:
            scope = scope_for(db, kind, sid, "")
        except MissingKnowledgeScope:
            continue
        items = search(db, "", scope=scope, decision="confirmed", effective_at=now, vocabulary_only=True, limit=-1)
        variants: dict[str, set[str]] = {}
        for version in items.items:
            word = version.statement.vocabulary
            assert word is not None
            vocabulary.revisions.append(
                TermRevision(
                    entry=version.entry,
                    sequence=version.sequence,
                    term=word.term,
                    variant=word.variant,
                    scope=scope.kind,
                    key=scope.key,
                )
            )
            if word.term not in seen:
                vocabulary.terms.append(word.term)
                seen.add(word.term)
            roots = {e.root for e in version.evidence}
            if roots:
                vocabulary.sources[word.term] = sorted(roots.union(vocabulary.sources.get(word.term, [])))
            if word.variant:
                variants.setdefault(word.variant.casefold(), set()).add(word.term)
        for variant, replacements in variants.items():
            vocabulary.aliases = {k: v for k, v in vocabulary.aliases.items() if k.casefold() != variant}
            if len(replacements) == 1:
                vocabulary.aliases[variant] = next(iter(replacements))
