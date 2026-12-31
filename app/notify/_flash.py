from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from loguru import logger
from pydantic import BaseModel
from sqlmodel import select

from app.analysis.editorial_samples import split_for
from app.clipping._preview import ensure_preview, peak_window
from app.core.cancellation import OperationCancelledError, cancellation_scope, check_cancellation, shutdown_event
from app.core.configuration import read_notification_configuration
from app.core.process_control import ProcessCancelledError
from app.core.runtime_settings import process_settings, settings_scope
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RecordingSession,
    SessionStatus,
)
from app.db.notifications import log_after_commit
from app.db.session import get_session
from app.notify.delivery import _enqueue

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.core.config import Settings

_PREFIX = "flash:pending:v1:"


class _Notice(BaseModel):
    candidate: int
    identity: str
    targets: dict[str, str]
    expires: datetime
    retry_at: datetime
    attempts: int = 0


def _targets(config: Settings) -> dict[str, str]:
    if not (config.notify_enabled and config.notify_flash_enabled and config.notify_flash_origin):
        return {}
    receivers = {
        "qq": (config.notify_flash_qq_group, config.notify_flash_qq_token, str(config.notify_flash_qq_port)),
        "telegram": (config.notify_flash_telegram_chat, config.notify_flash_telegram_token),
        "discord": (config.notify_flash_discord_secret,),
        "bark": (config.notify_flash_bark_token,),
    }
    return {
        kind: hashlib.sha256(json.dumps([config.notify_flash_origin, *fields]).encode()).hexdigest()
        for kind, fields in receivers.items()
        if all(fields)
    }


def live_room(db: Session, candidate: HighlightCandidate) -> LiveRoom | None:
    """快报仅适用于已授权的在播房间，排除本地导入和保留评测素材。"""
    if not 0.90 <= candidate.highlight_score <= 1 or candidate.status in {
        CandidateStatus.REJECTED,
        CandidateStatus.MERGED,
        CandidateStatus.CLEANED,
    }:
        return None
    session = db.get(RecordingSession, candidate.session_id)
    if (
        session is None
        or session.ended_at is not None
        or session.status not in {SessionStatus.RECORDING, SessionStatus.RECONNECTED, SessionStatus.RECONNECTING}
    ):
        return None
    room = db.get(LiveRoom, session.room_id)
    if (
        room is None
        or not room.authorized
        or room.platform != "bilibili"
        or split_for(db, candidate.session_id) == "holdout"
    ):
        return None
    return room


def stage_notice(db: Session, candidate: HighlightCandidate) -> None:
    """仅随新候选保存目标指纹，外层提交前不渲染、不联网。"""
    targets = _targets(process_settings())
    if not targets or candidate.id is None or live_room(db, candidate) is None:
        return
    now = datetime.now(UTC)
    key = _PREFIX + str(candidate.id)
    notice = _Notice(
        candidate=candidate.id,
        identity=candidate.dedup_hash,
        targets=targets,
        expires=now + timedelta(minutes=3),
        retry_at=now,
    )
    # SQLite 可复用已删除的最大编号，旧记录不可阻塞新候选的提交。
    row = db.get(AppSetting, key) or AppSetting(key=key)
    row.value = notice.model_dump_json()
    row.updated_at = now
    db.add(row)
    log_after_commit(db, partial(_wake, key))


def _wake(key: str) -> None:
    _enqueue(key, partial(_deliver, key), preview=True)


def recover_pending() -> None:
    """队列背压及进程退出后，从未尝试的渠道继续。"""
    with get_session() as db:
        keys = db.exec(
            select(AppSetting.key).where(AppSetting.key_prefix(_PREFIX)).order_by(AppSetting.updated_at).limit(16)
        ).all()
    for key in keys:
        _wake(key)


def _send(config: Settings, channel: str, title: str, link: str) -> bool:
    # 使用固定主机，禁止重定向和环境代理。凭据路径不得写入 HTTP 访问日志。
    connection: HTTPConnection
    headers = {"Content-Type": "application/json"}
    message = f"{title}\n查看峰值预览与审核 {link}"
    body: dict[str, object]
    if channel == "qq":
        connection = HTTPConnection("127.0.0.1", config.notify_flash_qq_port, timeout=8)
        path = "/send_group_msg"
        headers["Authorization"] = f"Bearer {config.notify_flash_qq_token}"
        body = {"group_id": int(config.notify_flash_qq_group), "message": message, "auto_escape": True}
    elif channel == "telegram":
        connection = HTTPSConnection("api.telegram.org", timeout=8)
        path = f"/bot{config.notify_flash_telegram_token}/sendMessage"
        body = {
            "chat_id": config.notify_flash_telegram_chat,
            "text": message,
            "link_preview_options": {"is_disabled": True},
        }
    elif channel == "discord":
        connection = HTTPSConnection("discord.com", timeout=8)
        path = urlsplit(config.notify_flash_discord_secret).path + "?wait=true"
        body = {"content": f"{title}\n查看峰值预览与审核 <{link}>", "allowed_mentions": {"parse": []}}
    elif channel == "bark":
        connection = HTTPSConnection("api.day.app", timeout=8)
        path = "/push"
        body = {
            "device_key": config.notify_flash_bark_token,
            "title": title,
            "body": "点击查看峰值预览与审核",
            "url": link,
        }
    else:
        raise ValueError("不支持的快报渠道")
    try:
        connection.request("POST", path, json.dumps(body, ensure_ascii=False).encode(), headers)
        response = connection.getresponse()
        if response.status != 200:
            return False
        result = json.loads(response.read(65536))
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
    finally:
        connection.close()
    if not isinstance(result, dict):
        return False
    if channel == "qq":
        return result.get("status") == "ok" and result.get("retcode") == 0
    if channel == "telegram":
        return result.get("ok") is True
    if channel == "discord":
        return bool(result.get("id"))
    return result.get("code") == 200


def _window(db: Session, notice: _Notice) -> tuple[datetime, datetime, str] | None:
    candidate = db.get(HighlightCandidate, notice.candidate)
    if candidate is None or candidate.dedup_hash != notice.identity:
        return None
    room = live_room(db, candidate)
    event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == notice.candidate)).first()
    if room is None or event is None or event.session_id != candidate.session_id:
        return None
    try:
        start, end = peak_window(candidate, event)
    except ValueError:
        return None
    title = f"高能快报 · 直播间 {room.room_id or room.id} · {candidate.peak_ts:%H:%M:%S} UTC 精彩瞬间"
    return start, end, title


def _deliver(key: str) -> bool:
    with get_session() as db:
        row = db.get(AppSetting, key)
        if row is None:
            return False
        notice = _Notice.model_validate_json(row.value)
        now = datetime.now(UTC)
        if now < notice.retry_at and now < notice.expires:
            return False
        result = _window(db, notice) if now < notice.expires else None
    if result is not None:
        start, end, _ = result
        try:
            with cancellation_scope(lambda: datetime.now(UTC) >= notice.expires or shutdown_event.is_set()):
                check_cancellation()
                ensure_preview(notice.candidate, start, end)
                check_cancellation()
        except (OperationCancelledError, ProcessCancelledError):
            return False
        except (OSError, RuntimeError, ValueError):
            if shutdown_event.is_set():
                return False
            logger.warning("快报峰值预览暂不可用 candidate={}", notice.candidate)
            with get_session() as db:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                row = db.get(AppSetting, key)
                if row is not None and row.value == notice.model_dump_json():
                    notice.attempts += 1
                    notice.retry_at = now + timedelta(seconds=min(60, 5 * 2 ** min(notice.attempts, 4)))
                    row.value = notice.model_dump_json()
                    row.updated_at = now
                    db.add(row)
            return False
    delivered = False
    for channel in notice.targets:
        if shutdown_event.is_set():
            break
        with settings_scope(fresh=True):
            with get_session() as db:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                config = read_notification_configuration(db)
                row = db.get(AppSetting, key)
                if row is None:
                    break
                current = _Notice.model_validate_json(row.value)
                if current.identity != notice.identity or channel not in current.targets:
                    continue
                if result is None or datetime.now(UTC) >= current.expires or _window(db, current) != result:
                    db.delete(row)
                    break
                # 发送前消耗本渠道。未收到回执时禁止在重启后重复向群聊投递。
                target = current.targets.pop(channel)
                if current.targets:
                    row.value = current.model_dump_json()
                    db.add(row)
                else:
                    db.delete(row)
            if _targets(config).get(channel) != target:
                continue
            link = f"{config.notify_flash_origin}/review/{notice.candidate}?flash=1"
            if _send(config, channel, result[2], link):
                delivered = True
            else:
                logger.warning("快报未确认送达 candidate={} channel={}，请核对通知服务", notice.candidate, channel)
    return delivered
