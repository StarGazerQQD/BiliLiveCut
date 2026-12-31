"""Bilibili 直播弹幕采集(WebSocket)。

基于 B 站直播网页实际使用的公开链路:

1. 读取 WBI 图片键并以网页参数签名 ``getDanmuInfo``;
2. 有 Cookie 时优先登录访问，业务错误后立即回退无 Cookie 的匿名请求;
3. 连接 ``wss://{host}:{wss_port}/sub``,发送鉴权包(op=7,protover=3);
4. 匿名采集期间按配置间隔重试登录访问，达到单场失败上限后熔断;
5. 每 30s 发送心跳(op=2),服务器以 op=3 回复在线人气;
6. 接收 op=5 消息包(brotli/zlib 压缩,内含多条 JSON),解析弹幕/礼物/SC/互动并入库。

协议的编解码是纯函数(便于单测);网络与持久化在 :class:`DanmakuClient` 中。
登录 Cookie 仅发送给 HTTPS 网页接口，不写入日志或持久化短期 token；匿名兜底不发送 Cookie。
"""

from __future__ import annotations

import asyncio
import errno
import json
import math
import struct
import time
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

import brotli
from loguru import logger
from pydantic import ConfigDict, TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from websockets.exceptions import WebSocketException

from app.accelerators.dispatcher import get_backend, unpack_bilibili_danmaku_frames
from app.core.async_cleanup import complete_cleanup
from app.core.config import settings
from app.core.execution import run_sync
from app.core.sanitize import safe_exception_summary
from app.db.entities import Danmaku, DanmakuType
from app.db.errors import temporary_database_error
from app.plugins.live_source import DanmakuStateSink, DanmakuStatus
from app.recording.danmaku_journal import DanmakuJournal, JournalWriteError
from app.recording.source_clocks import bilibili_clock
from app.sources.bilibili.client import (
    BilibiliAuthenticationError,
    BilibiliError,
    BilibiliLiveClient,
    BilibiliRateLimitError,
    BilibiliTransportError,
    DanmakuServer,
    HttpErrorType,
    parse_uid_from_cookie,
)
from app.sources.bilibili.messages import (
    DanmakuMessage,
    GiftMessage,
    InteractionMessage,
    SuperChatMessage,
    parse_stream_message,
)

if TYPE_CHECKING:
    from app.analysis.danmaku_sampling import DanmakuSamplingPolicy

# 操作码(operation)
OP_HEARTBEAT = 2
OP_HEARTBEAT_REPLY = 3  # 回复:在线人气值
OP_MESSAGE = 5  # 普通消息(弹幕/礼物等),可能压缩
OP_AUTH = 7
OP_AUTH_REPLY = 8

_HEADER = struct.Struct(">IHHII")  # 包长(4) 头长(2) 协议版本(2) 操作码(4) 序列(4)
_HEADER_LEN = 16
_HEARTBEAT_INTERVAL_S = 30
_AUTH_TIMEOUT_S = 10
_ENDPOINT_COOLDOWN_S = 60
_MAX_DECODE_DEPTH = 8
_decode_chat_json = TypeAdapter(object, config=ConfigDict(cache_strings="keys")).validator.validate_json
_MAX_FRAME_BYTES = 8 * 1024 * 1024
_MAX_DECODE_BYTES = 16 * 1024 * 1024
_MAX_DECODE_PACKETS = 10_000
_DEFAULT_HOST = "broadcastlv.chat.bilibili.com"
_DEFAULT_WSS_PORT = 2245
_LIVE_ORIGIN = "https://live.bilibili.com"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class DanmakuProtocolError(BilibiliError):
    """弹幕 WebSocket 鉴权或协议响应无效。"""


class DanmakuAuthenticationError(DanmakuProtocolError):
    """服务端明确返回非零鉴权结果，允许计入登录失败次数。"""


def _local_resource_error(error: BaseException) -> bool:
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, JournalWriteError):
            return True
        if isinstance(error, OSError) and error.errno in {
            errno.EACCES,
            errno.EPERM,
            errno.ENOSPC,
            errno.EROFS,
            errno.EMFILE,
            errno.ENFILE,
            errno.ENOMEM,
            errno.ENOBUFS,
        }:
            return True
        cause = error.__cause__ or error.__context__
        if cause is None:
            return False
        error = cause
    return False


def _failure_kind(error: BaseException) -> str:
    kinds: list[str] = []
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        kinds.append(f"{type(error).__name__}:{getattr(error, 'error_type', '')}:{getattr(error, 'errno', '')}")
        cause = error.__cause__ or error.__context__
        if cause is None:
            break
        error = cause
    return "/".join(kinds)


@dataclass(frozen=True, slots=True)
class _EndpointFailure:
    retry_at: float
    kind: str


class _ArchiveSink(Protocol):
    """对象归档接收器只需支持按原顺序追加消息。"""

    def append(self, payloads: list[dict[str, object]], *, event_format: Literal["raw"]) -> None:
        """追加未采样的原始消息。"""


@runtime_checkable
class _PacketArchive(_ArchiveSink, Protocol):
    """支持字节归档的接收器同时管理采集期间的资源。"""

    def begin_stream(self) -> None:
        """开启采集窗口。"""

    def end_stream(self) -> None:
        """释放当前采集窗口的资源。"""

    def append_packets(self, packets: list[tuple[bytes, bool]]) -> list[dict[str, object]]:
        """保存全部有效消息并返回入库候选。"""


class _WebSocketConnection(Protocol):
    """弹幕客户端使用的最小 WebSocket 接口。"""

    async def send(self, message: bytes) -> None:
        """发送二进制协议包。"""

    async def recv(self) -> str | bytes:
        """接收一个 WebSocket 帧。"""


@dataclass(frozen=True, slots=True)
class DanmakuAccess:
    """一次弹幕连接使用的 token、UID 与访问模式。

    :param server: ``getDanmuInfo`` 返回的 token 与候选节点。
    :param uid: WebSocket 鉴权 UID；匿名模式固定为 0。
    :param uses_cookie: token 请求是否携带登录 Cookie。
    """

    server: DanmakuServer
    uid: int
    uses_cookie: bool


# --------------------------------------------------------------------------- #
# 协议编解码(纯函数)
# --------------------------------------------------------------------------- #
def encode_packet(operation: int, payload: bytes = b"", protover: int = 1) -> bytes:
    """编码一个弹幕协议数据包。

    :param operation: 操作码(如 :data:`OP_AUTH` / :data:`OP_HEARTBEAT`)。
    :param payload: 包体字节。
    :param protover: 协议版本。
    :returns: 完整数据包字节(头 + 体)。
    """
    header = _HEADER.pack(_HEADER_LEN + len(payload), _HEADER_LEN, protover, operation, 1)
    return header + payload


def _iter_raw(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """按包长切分原始字节流,逐个产出 ``(protover, operation, body)``。

    :param data: 原始字节流(可能含多个相邻数据包)。
    :yields: ``(protover, operation, body)`` 三元组。
    """
    offset = 0
    n = len(data)
    while offset + _HEADER_LEN <= n:
        plen, hlen, ver, op, _seq = _HEADER.unpack(data[offset : offset + _HEADER_LEN])
        if plen < _HEADER_LEN or hlen < _HEADER_LEN or hlen > plen or offset + plen > n:
            break
        body = data[offset + hlen : offset + plen]
        yield ver, op, body
        offset += plen


@dataclass(slots=True)
class _DecodeBudget:
    remaining_bytes: int
    packets: int = 0


def _expand_packet(body: bytes, version: int, limit: int) -> bytes:
    if version == 2:
        decoder = zlib.decompressobj()
        result = decoder.decompress(body, limit + 1)
        if len(result) > limit or decoder.unconsumed_tail:
            raise DanmakuProtocolError("弹幕解压数据超过累计大小限制")
        if not decoder.eof:
            raise zlib.error("incomplete compressed packet")
        return result
    decoder = brotli.Decompressor()
    chunks: list[bytes] = []
    size = 0
    chunk = decoder.process(body, output_buffer_limit=limit + 1)
    while True:
        size += len(chunk)
        if size > limit:
            raise DanmakuProtocolError("弹幕解压数据超过累计大小限制")
        chunks.append(chunk)
        if decoder.is_finished():
            return b"".join(chunks)
        if decoder.can_accept_more_data():
            raise brotli.error("incomplete compressed packet")
        chunk = decoder.process(b"", output_buffer_limit=limit - size + 1)


def _safe_expand_packet(body: bytes, version: int, limit: int) -> bytes | None:
    try:
        return _expand_packet(body, version, limit)
    except (zlib.error, brotli.error):
        return None


def _decode_frame(
    data: bytes,
    *,
    depth: int = 0,
    filter_persistable: bool = False,
    live_events_only: bool = False,
    archive: _PacketArchive | None = None,
) -> list[tuple[int, object]]:
    try:
        unpacked = unpack_bilibili_danmaku_frames(
            data,
            _safe_expand_packet,
            depth=depth,
            max_frame_bytes=_MAX_FRAME_BYTES,
            max_decode_bytes=_MAX_DECODE_BYTES,
            max_decode_packets=_MAX_DECODE_PACKETS,
            max_decode_depth=_MAX_DECODE_DEPTH,
            filter_persistable=filter_persistable,
            live_events_only=live_events_only,
            chat_bytes=filter_persistable and not live_events_only and get_backend() == "Rust",
            archive_bytes=archive is not None,
        )
    except ValueError as exc:
        raise DanmakuProtocolError(str(exc)) from exc

    results: list[tuple[int, object]] = []
    packets: list[tuple[bytes, bool]] = []
    for op, payload in unpacked:
        if op == OP_HEARTBEAT_REPLY:
            results.append((op, int(payload)))
        elif op == OP_AUTH_REPLY:
            if not isinstance(payload, str):
                results.append((op, None))
                continue
            try:
                auth_reply = json.loads(payload)
            except (ValueError, RecursionError):
                auth_reply = None
            results.append((op, auth_reply if isinstance(auth_reply, dict) else None))
        elif op == OP_MESSAGE and archive is not None and isinstance(payload, tuple):
            packets.append(payload)
        elif op == OP_MESSAGE and isinstance(payload, (str, bytes)):
            try:
                if isinstance(payload, bytes):
                    try:
                        parsed = _decode_chat_json(payload)
                    except ValidationError:
                        # 保留旧解析器对孤立代理码点等特殊输入的处理。
                        parsed = json.loads(payload.decode("utf-8"))
                else:
                    parsed = json.loads(payload)
            except (ValueError, RecursionError):
                continue
            if isinstance(parsed, dict):
                results.append((op, parsed))
    if archive is not None and packets:
        results.extend((OP_MESSAGE, message) for message in archive.append_packets(packets))
    return results


def decode(data: bytes, *, _depth: int = 0) -> list[tuple[int, object]]:
    """解码一个(可能压缩、可能聚合)的弹幕数据帧。

    压缩包(protover==2 zlib / ==3 brotli)会被解压后递归解析,
    最终展开为若干 ``(operation, parsed)``:

    * op=3:``parsed`` 为在线人气整数;
    * op=5:``parsed`` 为消息 JSON(dict);
    * op=8:``parsed`` 为鉴权 JSON 字典;无法解析时为 ``None``。

    :param data: 收到的二进制帧。
    :returns: ``(operation, parsed)`` 列表。
    """
    return _decode_frame(data, depth=_depth, filter_persistable=False)


def server_endpoints(hosts: list[dict]) -> list[tuple[str, int]]:
    """清洗并去重弹幕候选 WSS 节点。

    :param hosts: ``getDanmuInfo.host_list``。
    :returns: 按服务端顺序排列的 ``(host, wss_port)``；空列表会回退到公开广播节点。
    """
    endpoints: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in hosts:
        host = str(item.get("host", "")).strip()
        try:
            port = int(item.get("wss_port", 0))
        except (TypeError, ValueError):
            continue
        endpoint = (host, port)
        if not host or not 1 <= port <= 65535 or endpoint in seen:
            continue
        seen.add(endpoint)
        endpoints.append(endpoint)
    return endpoints or [(_DEFAULT_HOST, _DEFAULT_WSS_PORT)]


def parse_message(msg: dict) -> tuple[str, str | None, str | None, float] | None:
    """结构化解析后映射到原有入库类型和权重，不扩展保留范围。"""
    if not isinstance(msg, dict):
        return None
    target = msg["data"] if ("cmd" not in msg and isinstance(msg.get("data"), dict)) else msg
    raw_cmd = target.get("cmd")
    if isinstance(raw_cmd, str) and raw_cmd.split(":", 1)[0] == "DANMU_MSG":
        info = target.get("info")
        if not isinstance(info, (list, tuple)) or len(info) <= 1 or type(info[1]) is not str:
            return None
        if len(info) > 9 and isinstance(info[9], dict):
            sent_ts = info[9].get("ts")
            if isinstance(sent_ts, float) and not math.isfinite(sent_ts):
                return None
        user_entry = info[2] if len(info) > 2 else None
        user_name = (
            user_entry[1]
            if isinstance(user_entry, (list, tuple)) and len(user_entry) > 1 and isinstance(user_entry[1], str)
            else None
        )
        return DanmakuType.DANMAKU, user_name, info[1], 1.0
    parsed = parse_stream_message(msg)
    if isinstance(parsed, DanmakuMessage):
        return DanmakuType.DANMAKU, parsed.user.name, parsed.content, 1.0
    if isinstance(parsed, GiftMessage):
        return DanmakuType.GIFT, parsed.user_name, parsed.gift_name, parsed.total_coin / 1000.0 or 1.0
    if isinstance(parsed, SuperChatMessage):
        return DanmakuType.SUPERCHAT, parsed.user_info.name, parsed.message, parsed.price
    if isinstance(parsed, InteractionMessage):
        return DanmakuType.INTERACT, parsed.user_name, None, 0.2
    return None


# --------------------------------------------------------------------------- #
# 采集客户端
# --------------------------------------------------------------------------- #
class DanmakuConnection:
    """单个直播间的登录优先、匿名兜底消息传输，不执行持久化。

    :param room_id: 真实房间号。
    :param cookie: 可选登录 Cookie；仅用于 HTTPS token 请求，不写入日志。
    :param login_retry_max_attempts: 单场登录失败上限(首次计入)；``None`` 使用全局配置。
    :param login_retry_interval_s: 登录失败后的重试间隔；``None`` 使用全局配置。
    """

    def __init__(
        self,
        room_id: int,
        cookie: str = "",
        *,
        on_state: DanmakuStateSink | None = None,
        login_retry_max_attempts: int | None = None,
        login_retry_interval_s: float | None = None,
    ) -> None:
        max_attempts = (
            settings.danmaku_login_retry_max_attempts if login_retry_max_attempts is None else login_retry_max_attempts
        )
        retry_interval = (
            settings.danmaku_login_retry_interval_s if login_retry_interval_s is None else login_retry_interval_s
        )
        if max_attempts < 0:
            raise ValueError("login_retry_max_attempts 必须 >= 0")
        if retry_interval <= 0:
            raise ValueError("login_retry_interval_s 必须 > 0")

        self._on_state = on_state
        self.room_id = room_id
        self.session_id: int | None = None
        self.popularity = 0
        self._stop = asyncio.Event()
        self._cookie = cookie.strip()
        self._login_uid = parse_uid_from_cookie(self._cookie)
        self._login_retry_max_attempts = max_attempts
        self._login_retry_interval_s = retry_interval
        self._login_failures = 0
        self._login_blocked_reason: str | None = None
        self._connection_failures = 0
        self._next_login_retry_at = 0.0
        self._endpoint_failures: dict[tuple[str, int], _EndpointFailure] = {}
        self._connection_failure_kind: str | None = None
        self._login_failure_kind: str | None = None
        self._login_alerts: set[str] = set()
        self._using_cookie = False
        self._anonymous_task: asyncio.Task[None] | None = None
        self._retire_anonymous: asyncio.Future[None] | None = None

    def stop(self) -> None:
        """请求停止采集。"""
        self._stop.set()

    async def run(self) -> None:
        """启动采集主循环，登录失败时匿名兜底并定时恢复登录。"""
        backoff = 1
        while not self._stop.is_set():
            self._using_cookie = False
            try:
                await self._report_state(DanmakuStatus.CONNECTING)
                access = await self._select_access()
                self._using_cookie = access.uses_cookie
                await self._consume_access(access)
                backoff = 1
            except asyncio.CancelledError:
                raise
            except DanmakuProtocolError as exc:
                await self._report_state(DanmakuStatus.FAILED)
                if self._using_cookie:
                    if isinstance(exc, DanmakuAuthenticationError):
                        self._record_login_failure(exc)
                    else:
                        self._schedule_login_recovery(exc)
                    continue
                self._log_connection_failure(exc, self._login_retry_interval_s)
                await self._sleep_or_stop(self._login_retry_interval_s)
                continue
            except BilibiliRateLimitError as exc:
                await self._report_state(DanmakuStatus.FAILED)
                server_delay = exc.retry_after_seconds
                if exc.error_type in {HttpErrorType.COOKIE_EXPIRED, HttpErrorType.RISK_CONTROL}:
                    self._log_connection_failure(exc, max(self._login_retry_interval_s, server_delay))
                    await self._sleep_or_stop(max(self._login_retry_interval_s, server_delay))
                    continue
                backoff = max(backoff, server_delay)
                self._log_connection_failure(exc, backoff)
            except (BilibiliError, OSError, TimeoutError, WebSocketException) as exc:
                if isinstance(exc, BilibiliAuthenticationError) or (
                    isinstance(exc, BilibiliTransportError) and not exc.retryable
                ):
                    logger.error(
                        "匿名弹幕接口永久失败，停止采集 room={} session={}；录制继续: {}",
                        self.room_id,
                        self.session_id,
                        safe_exception_summary(exc),
                    )
                    await self._report_state(DanmakuStatus.FAILED)
                    return
                if _local_resource_error(exc):
                    logger.opt(exception=exc).error(
                        "弹幕本地资源故障，停止采集 room={} session={}", self.room_id, self.session_id
                    )
                    await self._report_state(DanmakuStatus.FAILED)
                    return
                await self._report_state(DanmakuStatus.FAILED)
                if self._using_cookie:
                    self._schedule_login_recovery(exc)
                self._log_connection_failure(exc, backoff)
            except Exception as exc:  # noqa: BLE001 — 本地持久化/实现错误不能无限重连
                logger.opt(exception=exc).error("弹幕采集停止 room={} session={}", self.room_id, self.session_id)
                await self._report_state(DanmakuStatus.FAILED)
                return
            if self._stop.is_set():
                break
            await self._sleep_or_stop(backoff)
            backoff = min(backoff * 2, settings.reconnect_max_backoff_s)
        logger.info("弹幕采集已停止 room={} session={}", self.room_id, self.session_id)

    def _log_connection_failure(self, exc: Exception, delay: float) -> None:
        kind = _failure_kind(exc)
        level = "WARNING" if kind != self._connection_failure_kind else "DEBUG"
        self._connection_failure_kind = kind
        logger.log(
            level,
            "弹幕连接异常 room={} session={} failures={} retry_s={}: {}",
            self.room_id,
            self.session_id,
            self._connection_failures,
            delay,
            safe_exception_summary(exc),
        )

    @property
    def login_disabled(self) -> bool:
        """本场录制是否已禁用登录 Cookie 弹幕访问。"""
        return (
            not self._cookie
            or self._login_failures >= self._login_retry_max_attempts
            or self._login_blocked_reason is not None
        )

    async def _select_access(self) -> DanmakuAccess:
        """选择当前应使用的登录或匿名访问模式。"""
        logged = await self._try_logged_access()
        if logged is not None:
            return logged
        return await self._fetch_anonymous_access()

    async def _try_logged_access(self) -> DanmakuAccess | None:
        """在重试窗口允许时尝试登录访问；失败时记录单场熔断状态。"""
        if self.login_disabled or time.monotonic() < self._next_login_retry_at:
            return None
        try:
            server = await self._fetch_server(self._cookie)
        except BilibiliError as exc:
            if _local_resource_error(exc):
                raise
            if isinstance(exc, BilibiliAuthenticationError):
                if exc.cookie_login_request:
                    self._record_login_failure(exc)
                else:
                    self._block_logged_access(exc)
            elif isinstance(exc, BilibiliTransportError) and not exc.retryable:
                self._block_logged_access(exc)
            elif isinstance(exc, BilibiliRateLimitError) and exc.error_type in {
                HttpErrorType.COOKIE_EXPIRED,
                HttpErrorType.ACCOUNT_BANNED,
            }:
                self._record_login_failure(exc)
            else:
                self._schedule_login_recovery(exc)
            return None
        self._next_login_retry_at = 0.0
        logger.debug(
            "登录 Cookie 弹幕访问成功 room={} uid={} prior_failures={}",
            self.room_id,
            self._login_uid,
            self._login_failures,
        )
        return DanmakuAccess(server=server, uid=self._login_uid, uses_cookie=True)

    async def _fetch_anonymous_access(self) -> DanmakuAccess:
        """获取不携带 Cookie 的匿名 token 与候选节点。"""
        server = await self._fetch_server("")
        return DanmakuAccess(server=server, uid=0, uses_cookie=False)

    async def _fetch_server(self, cookie: str) -> DanmakuServer:
        """按指定 Cookie 获取弹幕服务器地址与短期 token。

        :param cookie: 登录 Cookie；空字符串表示匿名请求。
        :returns: 包含候选节点与 token 的 :class:`DanmakuServer`。
        """
        async with BilibiliLiveClient(cookie=cookie) as client:
            return await client.get_danmaku_server(self.room_id)

    def _schedule_login_recovery(self, exc: Exception) -> None:
        """独立安排登录探测，不把网络及协议故障计入 Cookie 拒绝次数。"""
        delay = self._login_retry_interval_s
        if isinstance(exc, (BilibiliRateLimitError, BilibiliTransportError)):
            delay = max(delay, exc.retry_after_seconds)
        self._next_login_retry_at = time.monotonic() + delay
        kind = _failure_kind(exc)
        level = "WARNING" if kind != self._login_failure_kind else "DEBUG"
        self._login_failure_kind = kind
        logger.log(
            level,
            "弹幕登录链路暂不可用 room={} retry_s={}；保留 Cookie 失败次数并尝试匿名: {}",
            self.room_id,
            delay,
            safe_exception_summary(exc),
        )

    def _block_logged_access(self, exc: BilibiliError) -> None:
        """永久请求失败只停用本场登录探测，保留可用匿名连接与原始诊断。"""
        self._login_blocked_reason = safe_exception_summary(exc)
        self._next_login_retry_at = 0.0
        logger.warning(
            "弹幕登录请求永久失败 room={}；本场停止登录探测并尝试匿名，Cookie 拒绝次数不变: {}",
            self.room_id,
            self._login_blocked_reason,
        )

    def _record_login_failure(self, exc: Exception) -> None:
        """记录一次登录链路失败并安排重试或熔断本场登录访问。"""
        self._login_failures += 1
        from app.notify.delivery import publish_connection_alert

        expired = isinstance(exc, BilibiliRateLimitError) and exc.error_type == HttpErrorType.COOKIE_EXPIRED
        reason = "cookie_expired" if expired else "login_rejected"
        if (expired or self._login_failures >= 3) and reason not in self._login_alerts:
            publish_connection_alert(self.room_id, reason)
            self._login_alerts.add(reason)
        kind = _failure_kind(exc)
        level = "WARNING" if kind != self._login_failure_kind else "DEBUG"
        self._login_failure_kind = kind
        if self.login_disabled:
            logger.warning(
                "登录 Cookie 弹幕访问失败 room={} attempt={}/{}；已达到单场上限，后续固定匿名访问: {}",
                self.room_id,
                self._login_failures,
                self._login_retry_max_attempts,
                safe_exception_summary(exc),
            )
            return
        self._next_login_retry_at = time.monotonic() + self._login_retry_interval_s
        logger.log(
            level,
            "登录 Cookie 弹幕访问失败 room={} attempt={}/{}；已立即回退匿名，{}s 后重试: {}",
            self.room_id,
            self._login_failures,
            self._login_retry_max_attempts,
            self._login_retry_interval_s,
            safe_exception_summary(exc),
        )

    async def _consume_access(self, access: DanmakuAccess) -> None:
        """登录探测期间匿名连接继续消费，鉴权成功后由同一条新连接接管。"""
        if access.uses_cookie or self.login_disabled or self._next_login_retry_at == 0:
            await self._connect_and_consume(access)
            return
        anonymous = self._anonymous_task = asyncio.create_task(self._connect_and_consume(access))
        login = asyncio.create_task(self._retry_logged_socket())
        stopped = asyncio.create_task(self._stop.wait())
        tasks = {anonymous, login, stopped}
        try:
            pending = tasks.copy()
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if anonymous in done and not self._using_cookie:
                    await anonymous
                    return
                if login in done:
                    await login
                    if self._using_cookie:
                        return
                if stopped in done:
                    return
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._anonymous_task = None

    async def _retry_logged_socket(self) -> None:
        """登录候选失败只更新登录预算，不打断正在工作的匿名连接。"""
        while not self.login_disabled and not self._stop.is_set():
            await self._sleep_or_stop(max(0.0, self._next_login_retry_at - time.monotonic()))
            if self._stop.is_set():
                return
            logged = await self._try_logged_access()
            if logged is None:
                continue
            try:
                await self._connect_and_consume(logged)
                return
            except (BilibiliError, OSError, TimeoutError, WebSocketException) as exc:
                if self._using_cookie or _local_resource_error(exc):
                    raise
                if isinstance(exc, DanmakuAuthenticationError):
                    self._record_login_failure(exc)
                elif isinstance(exc, BilibiliTransportError) and not exc.retryable:
                    self._block_logged_access(exc)
                else:
                    self._schedule_login_recovery(exc)

    async def _connect_and_consume(self, access: DanmakuAccess) -> None:
        """按顺序尝试候选节点并消费弹幕。

        :param access: 候选节点、短期 token、UID 与访问模式。
        :raises BilibiliError: 所有候选节点均不可用时。
        :raises DanmakuProtocolError: 服务端拒绝鉴权或返回无效鉴权包时。
        """
        last_error: Exception | None = None
        endpoints = server_endpoints(access.server.hosts)
        self._endpoint_failures = {key: value for key, value in self._endpoint_failures.items() if key in endpoints}
        now = time.monotonic()
        # 冷却节点后置但仍参与本轮；到期后恢复服务端顺序，不永久排除。
        endpoints.sort(
            key=lambda endpoint: bool(
                endpoint in self._endpoint_failures and self._endpoint_failures[endpoint].retry_at > now
            )
        )
        for index, (host, port) in enumerate(endpoints, start=1):
            if self._stop.is_set() or (not access.uses_cookie and self._using_cookie):
                return
            try:
                await self._consume_endpoint(host, port, access)
                return
            except asyncio.CancelledError:
                raise
            except DanmakuProtocolError:
                raise
            except (BilibiliTransportError, OSError, TimeoutError, WebSocketException) as exc:
                if _local_resource_error(exc) or isinstance(exc, BilibiliTransportError) and not exc.retryable:
                    raise
                last_error = exc
                self._endpoint_failures[(host, port)] = _EndpointFailure(
                    time.monotonic() + _ENDPOINT_COOLDOWN_S, type(exc).__name__
                )
                logger.debug(
                    "弹幕节点不可用 room={} host={} port={} ({}/{}): {}",
                    self.room_id,
                    host,
                    port,
                    index,
                    len(endpoints),
                    safe_exception_summary(exc),
                )
        raise BilibiliTransportError(f"全部 {len(endpoints)} 个弹幕节点均不可用") from last_error

    async def _consume_endpoint(self, host: str, port: int, access: DanmakuAccess) -> None:
        """连接单个节点，完成鉴权后持续消费消息。

        :param host: WSS 主机名。
        :param port: WSS 端口。
        :param access: 当前 token、UID 与访问模式。
        """
        import websockets

        uri = f"wss://{host}:{port}/sub"
        async with websockets.connect(
            uri,
            origin=_LIVE_ORIGIN,
            user_agent_header=_USER_AGENT,
            max_size=_MAX_FRAME_BYTES,
            open_timeout=_AUTH_TIMEOUT_S,
            close_timeout=5,
            ping_interval=None,
        ) as ws:
            first_frame = await self._authenticate(ws, access.server.token, uid=access.uid)
            retire: asyncio.Future[None] | None = None
            if access.uses_cookie and not self._using_cookie and self._anonymous_task is not None:
                # 先等匿名连接完成在途帧，再处理登录连接的鉴权首帧及其合并消息。
                self._using_cookie = True
                if self._retire_anonymous is None:
                    # 匿名连接还在建连或鉴权，没有进入消费循环。
                    self._anonymous_task.cancel()
                    await asyncio.gather(self._anonymous_task, return_exceptions=True)
                else:
                    self._retire_anonymous.set_result(None)
                    await self._anonymous_task
            elif not access.uses_cookie and self._anonymous_task is not None:
                retire = self._retire_anonymous = asyncio.get_running_loop().create_future()
            self._endpoint_failures.pop((host, port), None)
            if access.uses_cookie:
                if self._login_failure_kind is not None:
                    logger.info("弹幕登录链路恢复 room={} prior_rejections={}", self.room_id, self._login_failures)
                self._login_failure_kind = None
                self._login_alerts.clear()
            mode = "登录" if access.uses_cookie else "匿名"
            logger.info("{}弹幕已连接 room={} host={} uid={}", mode, self.room_id, host, access.uid)

            heartbeat = asyncio.create_task(self._heartbeat(ws))
            try:
                await self._report_state(DanmakuStatus.AVAILABLE)
                if first_frame is not None:
                    await self._process_frame(first_frame)
                while not self._stop.is_set() and (retire is None or not retire.done()):
                    receive = asyncio.create_task(ws.recv())
                    try:
                        done, _ = await asyncio.wait(
                            {receive, heartbeat} if retire is None else {receive, heartbeat, retire},
                            timeout=35,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        # 同轮就绪时优先消费已收到的帧，再退出匿名连接。
                        if retire is not None and retire.done() and not receive.done():
                            break
                        if heartbeat in done and not receive.done():
                            await heartbeat
                            raise ConnectionError("弹幕心跳任务提前结束")
                        if not receive.done():
                            raise TimeoutError("等待弹幕消息超时")
                        frame = await receive
                    finally:
                        receive.cancel()
                        await asyncio.gather(receive, return_exceptions=True)
                    if isinstance(frame, str):
                        frame = frame.encode("utf-8")
                    await self._process_frame(frame)
                    if heartbeat.done():
                        await heartbeat
                        raise ConnectionError("弹幕心跳任务提前结束")
            finally:
                if retire is not None:
                    self._retire_anonymous = None
                    retire.cancel()
                try:
                    if access.uses_cookie or not self._using_cookie:
                        await self._report_state(DanmakuStatus.CONNECTING)
                finally:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)

    async def _authenticate(self, ws: _WebSocketConnection, token: str, *, uid: int = 0) -> bytes:
        """发送鉴权包并确认服务端 ``op=8/code=0``。

        :param ws: WebSocket 连接。
        :param token: ``getDanmuInfo`` 返回的短期 token。
        :param uid: 登录用户 UID；匿名模式为 0。
        :returns: 完整首帧，保留与鉴权回复聚合发送的业务消息。
        :raises BilibiliTransportError: 等待鉴权回复超时时。
        :raises DanmakuProtocolError: 缺少有效鉴权回复或服务端明确拒绝时。
        """
        auth = {
            "uid": uid,
            "roomid": self.room_id,
            "protover": 3,
            "platform": "web",
            "type": 2,
            "key": token,
        }
        await ws.send(encode_packet(OP_AUTH, json.dumps(auth, separators=(",", ":")).encode("utf-8")))
        try:
            frame = await asyncio.wait_for(ws.recv(), timeout=_AUTH_TIMEOUT_S)
        except TimeoutError as exc:
            raise BilibiliTransportError("等待弹幕鉴权回复超时") from exc
        if isinstance(frame, str):
            frame = frame.encode("utf-8")
        for operation, parsed in decode(frame):
            if operation != OP_AUTH_REPLY:
                continue
            if not isinstance(parsed, dict):
                raise DanmakuProtocolError("弹幕鉴权回复不是有效 JSON")
            code = parsed.get("code")
            if type(code) is not int:
                raise DanmakuProtocolError("弹幕鉴权回复缺少有效结果码")
            if code != 0:
                raise DanmakuAuthenticationError(f"弹幕鉴权被拒绝 code={code!r}")
            return frame
        raise DanmakuProtocolError("服务端首帧缺少弹幕鉴权回复")

    async def _heartbeat(self, ws: _WebSocketConnection) -> None:
        """周期性发送心跳包以维持连接。

        :param ws: WebSocket 连接。
        """
        try:
            while not self._stop.is_set():
                await ws.send(encode_packet(OP_HEARTBEAT))
                await asyncio.sleep(_HEARTBEAT_INTERVAL_S)
        except asyncio.CancelledError:
            pass

    async def _process_frame(self, frame: bytes) -> None:
        """交由连接使用方处理帧，传输层不执行归档、采样或数据库写入。"""
        raise NotImplementedError

    async def _report_state(self, state: DanmakuStatus) -> None:
        if state == DanmakuStatus.AVAILABLE:
            if self._connection_failures:
                logger.info("弹幕连接恢复 room={} prior_failures={}", self.room_id, self._connection_failures)
            self._connection_failures = 0
            self._connection_failure_kind = None
        elif state == DanmakuStatus.FAILED:
            self._connection_failures += 1
            if self._connection_failures == 3:
                from app.notify.delivery import publish_connection_alert

                publish_connection_alert(self.room_id, "ws_failed")
        if self._on_state is not None:
            await self._on_state(state)

    async def _sleep_or_stop(self, seconds: float) -> None:
        """休眠指定秒数,期间收到停止信号则提前返回。

        :param seconds: 休眠时长(秒)。
        """
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            pass


class DanmakuClient(DanmakuConnection):
    """录制会话的弹幕采集器，沿用既有采样和持久化流程。"""

    def __init__(
        self,
        room_id: int,
        session_id: int,
        cookie: str = "",
        *,
        on_state: DanmakuStateSink | None = None,
        archive: _ArchiveSink | None = None,
        journal: DanmakuJournal | None = None,
        frame_gate: asyncio.Lock | None = None,
        sampling_policy: Callable[[], DanmakuSamplingPolicy] | None = None,
        login_retry_max_attempts: int | None = None,
        login_retry_interval_s: float | None = None,
    ) -> None:
        super().__init__(
            room_id,
            cookie,
            on_state=on_state,
            login_retry_max_attempts=login_retry_max_attempts,
            login_retry_interval_s=login_retry_interval_s,
        )
        self.session_id = session_id
        self._archive = archive
        self._packet_archive = archive if isinstance(archive, _PacketArchive) else None
        self._journal = journal if journal is not None else DanmakuJournal(session_id)
        self._frame_gate = frame_gate if frame_gate is not None else asyncio.Lock()
        self._sampler = None
        self._sampling_policy = sampling_policy
        self._sampling_policy_updated_at = float("-inf")
        self._policy_loop_active = False
        self._policy_failed = False

    def _load_policy(self) -> DanmakuSamplingPolicy | None:
        return self._sampling_policy() if self._sampling_policy is not None else None

    async def _refresh_policy(self) -> bool:
        try:
            policy = await run_sync(self._load_policy)
        except SQLAlchemyError as exc:
            if not temporary_database_error(exc):
                raise
            if not self._policy_failed:
                logger.warning(
                    "弹幕采样配置暂时不可读，等待恢复 session={} error={}", self.session_id, safe_exception_summary(exc)
                )
            self._policy_failed = True
            return False
        from app.analysis.danmaku_sampling import get_sampler

        async with self._frame_gate:
            if self._sampler is None:
                self._sampler = get_sampler(self.room_id)
            if policy is not None:
                self._sampler.policy = policy
            self._sampling_policy_updated_at = time.monotonic()
        if self._policy_failed:
            logger.info("弹幕采样配置读取恢复 session={}", self.session_id)
        self._policy_failed = False
        return True

    async def _poll_policy(self) -> None:
        while not self._stop.is_set():
            try:
                async with asyncio.timeout(5):
                    await self._stop.wait()
            except TimeoutError:
                await self._refresh_policy()

    async def run(self) -> None:
        """先取得明确采样策略；后续刷新在接收临界区外查询数据库。"""
        delay = 1.0
        while not self._stop.is_set() and not await self._refresh_policy():
            try:
                async with asyncio.timeout(delay):
                    await self._stop.wait()
            except TimeoutError:
                delay = min(delay * 2, 30)
        if self._stop.is_set():
            return
        self._policy_loop_active = True
        try:
            if self._packet_archive is not None:
                self._packet_archive.begin_stream()
            async with asyncio.TaskGroup() as group:
                refresh = group.create_task(self._poll_policy())
                try:
                    await super().run()
                finally:
                    refresh.cancel()
        finally:
            self._policy_loop_active = False
            if self._packet_archive is not None:
                await complete_cleanup(asyncio.to_thread(self._packet_archive.end_stream))

    async def _process_frame(self, frame: bytes) -> None:
        """工作线程不能被取消，收尾仍需等待当前批次完成持久化。"""
        async with self._frame_gate:
            await complete_cleanup(asyncio.to_thread(self._handle_frame, frame))

    def _handle_frame(self, frame: bytes) -> None:
        """解码一帧并把其中的弹幕消息批量入库。

        :param frame: 收到的二进制帧。
        """
        # V0.1.13: Lazy-init per-room DanmakuSampler
        if self._sampler is None:
            from app.analysis.danmaku_sampling import get_sampler

            self._sampler = get_sampler(self.room_id)

        if (
            not self._policy_loop_active
            and self._sampling_policy is not None
            and time.monotonic() - self._sampling_policy_updated_at >= 5
        ):
            self._sampler.policy = self._sampling_policy()
            self._sampling_policy_updated_at = time.monotonic()
        decoded = _decode_frame(frame, filter_persistable=self._archive is None, archive=self._packet_archive)
        if self._archive is not None and self._packet_archive is None:
            self._archive.append(
                [payload for op, payload in decoded if op == OP_MESSAGE and isinstance(payload, dict)],
                event_format="raw",
            )
        rows: list[Danmaku] = []
        for op, parsed in decoded:
            if op == OP_HEARTBEAT_REPLY and isinstance(parsed, int):
                self.popularity = parsed
            elif op == OP_MESSAGE and isinstance(parsed, dict):
                result = parse_message(parsed)
                if result is None:
                    continue
                msg_type, user, content, value = result

                if not self._sampler.sample(msg_type):
                    continue

                row = Danmaku(
                    session_id=self.session_id,
                    room_id=self.room_id,
                    msg_type=msg_type,
                    user=user,
                    content=content,
                    value=value,
                )
                row._source_clock = bilibili_clock(parsed)
                rows.append(row)
        if rows:
            self._journal.append_messages(rows)
