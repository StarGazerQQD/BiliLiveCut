from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from sqlmodel import Session

from app.db.entities import AppSetting

# 进程中断遗留的占位独立过期，不使用投递成功后的业务冷却时间。
_SENDING_TIMEOUT_S = 120


@dataclass(frozen=True)
class AlertDelivery:
    """同渠道、同房间和同原因的发送占位。进程中断后允许接管。"""

    key: str
    owner: str

    def finish(self, db: Session, *, delivered: bool, now: float) -> bool:
        """在短写事务内仅结算本次发送，旧请求不得覆盖后来者。"""
        pending = db.get(AppSetting, self.key + ":sending")
        if pending is None or pending.value != self.owner:
            return False
        db.delete(pending)
        if delivered:
            recent = db.get(AppSetting, self.key) or AppSetting(key=self.key)
            recent.value = str(now)
            recent.updated_at = datetime.fromtimestamp(now, UTC)
            db.add(recent)
        return True


def reserve_alert(
    db: Session, channel: Literal["mail", "lark"], alert_key: str, *, cooldown_s: int, now: float
) -> AlertDelivery | None:
    """调用方持有短写事务，网络投递须在事务提交后进行。"""
    key = f"{channel}:alert:" + hashlib.sha256(alert_key.encode()).hexdigest()
    recent = db.get(AppSetting, key)
    if recent and now - float(recent.value) < cooldown_s:
        return None
    pending = db.get(AppSetting, key + ":sending")
    if pending and now - pending.updated_at.replace(tzinfo=UTC).timestamp() < _SENDING_TIMEOUT_S:
        return None
    pending = pending or AppSetting(key=key + ":sending")
    pending.value = uuid4().hex
    pending.updated_at = datetime.fromtimestamp(now, UTC)
    db.add(pending)
    return AlertDelivery(key, pending.value)
