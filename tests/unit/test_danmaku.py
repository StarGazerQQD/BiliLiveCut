"""P0 测试: 弹幕基线计算 + 突增评分(V0.1.6)。"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.analysis.highlight import (
    danmaku_rate_score,
    fuse_scores,
    weighted_rule_score,
)
from app.sources.bilibili.client import BilibiliRateLimitError, DanmakuServer, HttpErrorType
from app.sources.bilibili.danmaku import (
    OP_AUTH,
    OP_AUTH_REPLY,
    DanmakuAccess,
    DanmakuAuthenticationError,
    DanmakuClient,
    DanmakuProtocolError,
    _iter_raw,
    encode_packet,
    server_endpoints,
)

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


async def test_danmaku_rate_limit_respects_server_delay(monkeypatch: MonkeyPatch) -> None:
    client = DanmakuClient(room_id=123, session_id=4)
    delays: list[float] = []

    async def limited() -> DanmakuAccess:
        raise BilibiliRateLimitError(HttpErrorType.RATE_LIMITED, "HTTP 429", 300)

    async def wait(delay: float) -> None:
        delays.append(delay)
        client.stop()

    monkeypatch.setattr(client, "_select_access", limited)
    monkeypatch.setattr(client, "_sleep_or_stop", wait)
    await client.run()
    assert delays == [300]


async def test_danmaku_local_permission_error_does_not_reconnect(monkeypatch: MonkeyPatch) -> None:
    import errno

    client = DanmakuClient(room_id=123, session_id=4)
    calls = 0

    async def broken() -> DanmakuAccess:
        nonlocal calls
        calls += 1
        raise PermissionError(errno.EACCES, "local access denied")

    monkeypatch.setattr(client, "_select_access", broken)
    await asyncio.wait_for(client.run(), 1)
    assert calls == 1


@pytest.mark.asyncio
async def test_logged_error_immediately_falls_back_to_anonymous(monkeypatch: MonkeyPatch) -> None:
    """登录 token 请求返回业务错误后，应立即用无 Cookie 请求匿名 token。"""
    client = DanmakuClient(
        room_id=23771139,
        session_id=4,
        cookie="SESSDATA=valid; bili_jct=csrf; DedeUserID=123",
        login_retry_max_attempts=5,
        login_retry_interval_s=30,
    )
    attempts: list[str] = []
    anonymous = DanmakuServer(token="anonymous-token", hosts=[])

    async def fetch_server(cookie: str) -> DanmakuServer:
        attempts.append(cookie)
        if cookie:
            raise BilibiliRateLimitError(
                HttpErrorType.RISK_CONTROL,
                "接口触发平台风控, code=-352 message='-352'",
            )
        return anonymous

    monkeypatch.setattr("app.sources.bilibili.danmaku.time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(client, "_fetch_server", fetch_server)

    access = await client._select_access()  # noqa: SLF001

    assert attempts == ["SESSDATA=valid; bili_jct=csrf; DedeUserID=123", ""]
    assert access == DanmakuAccess(server=anonymous, uid=0, uses_cookie=False)
    assert client._login_failures == 0  # noqa: SLF001
    assert client.login_disabled is False
    assert client._next_login_retry_at == 160.0  # noqa: SLF001


@pytest.mark.asyncio
async def test_logged_access_uses_cookie_and_cookie_uid(monkeypatch: MonkeyPatch) -> None:
    """登录请求成功时应保留 Cookie 模式并在鉴权中使用其 UID。"""
    client = DanmakuClient(
        room_id=23771139,
        session_id=4,
        cookie="SESSDATA=valid; DedeUserID=456",
    )
    attempts: list[str] = []
    logged = DanmakuServer(token="logged-token", hosts=[])

    async def fetch_server(cookie: str) -> DanmakuServer:
        attempts.append(cookie)
        return logged

    monkeypatch.setattr(client, "_fetch_server", fetch_server)

    access = await client._select_access()  # noqa: SLF001

    assert attempts == ["SESSDATA=valid; DedeUserID=456"]
    assert access == DanmakuAccess(server=logged, uid=456, uses_cookie=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("in_flight", [False, True])
async def test_anonymous_connection_stays_active_during_timed_login_retry(
    monkeypatch: MonkeyPatch, in_flight: bool
) -> None:
    """真实双连接在登录鉴权前仍收匿名事件，切换后只处理一次合并首帧。"""
    import websockets
    from websockets.asyncio.server import ServerConnection

    from app.plugins.live_source import DanmakuStatus, LiveStatus, RoomSnapshot
    from app.sources.bilibili.client import BilibiliLiveClient
    from app.sources.bilibili.danmaku import OP_MESSAGE
    from app.sources.bilibili.live_events import BilibiliLiveEvents

    states: list[DanmakuStatus] = []
    events: list[LiveStatus] = []
    uids: list[int] = []
    login_started = asyncio.Event()
    delivered = asyncio.Event()
    retired = asyncio.Event()

    async def emit(snapshot: RoomSnapshot) -> None:
        if snapshot.status == LiveStatus.LIVE:
            delivered.set()
            if in_flight:
                # 登录鉴权成功时，最后一条匿名事件仍在等待下游处理。
                async with asyncio.timeout(2):
                    while not client._using_cookie:
                        await asyncio.sleep(0.001)
        else:
            client.stop()
        events.append(snapshot.status)

    async def state(status: DanmakuStatus) -> None:
        states.append(status)

    async def server_info(self: BilibiliLiveClient, room_id: int) -> DanmakuServer:
        return DanmakuServer("logged", [])

    async def serve(ws: ServerConnection) -> None:
        _, _, body = next(_iter_raw(await ws.recv()))
        uid = json.loads(body)["uid"]
        uids.append(uid)
        accepted = encode_packet(OP_AUTH_REPLY, b'{"code":0}')
        if uid == 0:
            await ws.send(accepted)
            await asyncio.wait_for(login_started.wait(), 2)
            await ws.send(encode_packet(OP_MESSAGE, b'{"cmd":"LIVE","live_time":1700000000}'))
            await ws.wait_closed()
            retired.set()
        else:
            login_started.set()
            await asyncio.wait_for(delivered.wait(), 2)
            assert not retired.is_set()
            await ws.send(accepted + encode_packet(OP_MESSAGE, b'{"cmd":"PREPARING","roomid":123}'))
            await ws.wait_closed()

    client = BilibiliLiveEvents(123, "DedeUserID=456; SESSDATA=valid", emit, state)
    client._next_login_retry_at = time.monotonic() + 0.05
    monkeypatch.setattr(BilibiliLiveClient, "get_danmaku_server", server_info)
    real_connect = websockets.connect
    async with websockets.serve(serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(websockets, "connect", lambda uri, **kw: real_connect(f"ws://127.0.0.1:{port}", **kw))
        anonymous = DanmakuAccess(DanmakuServer("anonymous", []), uid=0, uses_cookie=False)
        await asyncio.wait_for(client._consume_access(anonymous), 5)
    assert sorted(uids) == [0, 456] and retired.is_set()
    assert events == [LiveStatus.LIVE, LiveStatus.OFFLINE]
    assert states == [DanmakuStatus.AVAILABLE, DanmakuStatus.AVAILABLE, DanmakuStatus.CONNECTING]


@pytest.mark.asyncio
async def test_login_failure_limit_disables_cookie_for_current_recording(monkeypatch: MonkeyPatch) -> None:
    """达到配置上限后，本场后续 token 请求只能匿名。"""
    client = DanmakuClient(
        room_id=23771139,
        session_id=4,
        cookie="SESSDATA=valid; DedeUserID=456",
        login_retry_max_attempts=5,
        login_retry_interval_s=1,
    )
    for _index in range(5):
        client._record_login_failure(RuntimeError("errcode"))  # noqa: SLF001
    attempts: list[str] = []
    anonymous = DanmakuServer(token="anonymous", hosts=[])

    async def fetch_server(cookie: str) -> DanmakuServer:
        attempts.append(cookie)
        return anonymous

    monkeypatch.setattr(client, "_fetch_server", fetch_server)

    access = await client._select_access()  # noqa: SLF001

    assert client.login_disabled is True
    assert attempts == [""]
    assert access.uses_cookie is False


@pytest.mark.asyncio
async def test_login_auth_errcode_switches_run_loop_to_anonymous(monkeypatch: MonkeyPatch) -> None:
    """登录 WebSocket 返回错误码后，主循环应立即改用匿名连接。"""
    client = DanmakuClient(
        room_id=23771139,
        session_id=4,
        cookie="SESSDATA=valid; DedeUserID=456",
        login_retry_max_attempts=5,
        login_retry_interval_s=30,
    )
    logged = DanmakuAccess(DanmakuServer("logged", []), uid=456, uses_cookie=True)
    anonymous = DanmakuAccess(DanmakuServer("anonymous", []), uid=0, uses_cookie=False)
    selections = [logged, anonymous]
    consumed: list[bool] = []

    async def select_access() -> DanmakuAccess:
        return selections.pop(0)

    async def consume_access(access: DanmakuAccess) -> DanmakuAccess | None:
        consumed.append(access.uses_cookie)
        if access.uses_cookie:
            raise DanmakuAuthenticationError("弹幕鉴权被拒绝 code=-101")
        client.stop()
        return None

    monkeypatch.setattr(client, "_select_access", select_access)
    monkeypatch.setattr(client, "_consume_access", consume_access)

    await client.run()

    assert consumed == [True, False]
    assert client._login_failures == 1  # noqa: SLF001


@pytest.mark.asyncio
async def test_disabled_login_does_not_schedule_more_retry_tasks(monkeypatch: MonkeyPatch) -> None:
    """达到失败上限后，匿名连接不应再启动登录重试定时器。"""
    client = DanmakuClient(
        room_id=23771139,
        session_id=4,
        cookie="SESSDATA=valid; DedeUserID=456",
        login_retry_max_attempts=1,
        login_retry_interval_s=1,
    )
    client._record_login_failure(RuntimeError("errcode"))  # noqa: SLF001
    anonymous = DanmakuAccess(DanmakuServer("anonymous", []), uid=0, uses_cookie=False)
    consumed: list[DanmakuAccess] = []

    async def consume(access: DanmakuAccess) -> None:
        consumed.append(access)

    async def unexpected_retry() -> DanmakuAccess | None:
        raise AssertionError("登录已熔断，不应继续安排重试")

    monkeypatch.setattr(client, "_connect_and_consume", consume)
    monkeypatch.setattr(client, "_try_logged_access", unexpected_retry)

    replacement = await client._consume_access(anonymous)  # noqa: SLF001

    assert replacement is None
    assert consumed == [anonymous]


class _FakeWebSocket:
    """鉴权单测使用的最小 WebSocket。"""

    def __init__(self, reply: bytes) -> None:
        self.reply = reply
        self.sent: list[bytes] = []

    async def send(self, message: bytes) -> None:
        self.sent.append(message)

    async def recv(self) -> bytes:
        return self.reply


@pytest.mark.asyncio
async def test_authentication_packet_is_anonymous_and_reply_is_verified() -> None:
    """鉴权包必须固定 uid=0，并等待服务端 code=0 后才算连接成功。"""
    client = DanmakuClient(room_id=856077, session_id=4)
    ws = _FakeWebSocket(encode_packet(OP_AUTH_REPLY, b'{"code":0}'))

    await client._authenticate(ws, "ephemeral-token")  # noqa: SLF001

    assert len(ws.sent) == 1
    packets = list(_iter_raw(ws.sent[0]))
    assert len(packets) == 1
    _version, operation, body = packets[0]
    assert operation == OP_AUTH
    assert json.loads(body) == {
        "uid": 0,
        "roomid": 856077,
        "protover": 3,
        "platform": "web",
        "type": 2,
        "key": "ephemeral-token",
    }


@pytest.mark.asyncio
async def test_authentication_packet_uses_logged_uid() -> None:
    """登录连接的鉴权包应使用 Cookie 中解析出的 UID。"""
    client = DanmakuClient(room_id=856077, session_id=4, cookie="SESSDATA=valid; DedeUserID=789")
    ws = _FakeWebSocket(encode_packet(OP_AUTH_REPLY, b'{"code":0}'))

    await client._authenticate(ws, "logged-token", uid=789)  # noqa: SLF001

    _version, operation, body = list(_iter_raw(ws.sent[0]))[0]
    assert operation == OP_AUTH
    assert json.loads(body)["uid"] == 789


@pytest.mark.asyncio
async def test_authentication_rejection_raises_protocol_error() -> None:
    """服务端非零鉴权码必须阻止进入消息消费循环。"""
    client = DanmakuClient(room_id=856077, session_id=4)
    ws = _FakeWebSocket(encode_packet(OP_AUTH_REPLY, b'{"code":-101}'))

    with pytest.raises(DanmakuProtocolError, match="code=-101"):
        await client._authenticate(ws, "ephemeral-token")  # noqa: SLF001


def test_server_endpoints_deduplicates_and_validates_candidates() -> None:
    """候选节点应保持顺序、去重并忽略无效端口。"""
    hosts = [
        {"host": "a.example", "wss_port": 2245},
        {"host": "a.example", "wss_port": 2245},
        {"host": "b.example", "wss_port": "443"},
        {"host": "", "wss_port": 2245},
        {"host": "bad.example", "wss_port": 70000},
    ]

    assert server_endpoints(hosts) == [("a.example", 2245), ("b.example", 443)]
    assert server_endpoints([]) == [("broadcastlv.chat.bilibili.com", 2245)]


@pytest.mark.asyncio
async def test_candidate_node_failure_falls_back_to_next(monkeypatch: MonkeyPatch) -> None:
    """首节点网络失败时应使用同一 token 尝试下一候选节点。"""
    client = DanmakuClient(room_id=856077, session_id=4)
    attempts: list[tuple[str, int, str]] = []

    async def consume(host: str, port: int, access: DanmakuAccess) -> None:
        attempts.append((host, port, access.server.token))
        if host == "first.example":
            raise OSError("unreachable")

    monkeypatch.setattr(client, "_consume_endpoint", consume)
    await client._connect_and_consume(  # noqa: SLF001
        DanmakuAccess(
            server=DanmakuServer(
                token="ephemeral-token",
                hosts=[
                    {"host": "first.example", "wss_port": 2245},
                    {"host": "second.example", "wss_port": 2245},
                ],
            ),
            uid=0,
            uses_cookie=False,
        )
    )

    assert attempts == [
        ("first.example", 2245, "ephemeral-token"),
        ("second.example", 2245, "ephemeral-token"),
    ]


class TestDanmakuRateScore:
    """Sigmoid 映射评分测试。"""

    def test_high_ratio_tends_to_one(self) -> None:
        """高倍数时趋于 1.0:sigmoid(x=3.2 → 1/(1+e^(-3.2*1.6))。"""
        s = danmaku_rate_score(window_rate=100.0, baseline_rate=2.0, window_count=50)
        # ratio=50, sigmoid=~1.0
        assert s >= 0.99

    def test_equal_rate_low_score(self) -> None:
        """无突增时分数较低。"""
        s = danmaku_rate_score(window_rate=2.0, baseline_rate=2.0, window_count=50)
        # ratio=1, sigmoid(1)=1/(1+e^(-(1-1.8)*1.6) ≈ 1/(1+e^(1.28)) ≈ 0.22
        assert 0.0 <= s <= 0.4

    def test_moderate_spike(self) -> None:
        """3 倍突增应得中等分数。"""
        s = danmaku_rate_score(window_rate=9.0, baseline_rate=3.0, window_count=50)
        # ratio=3, sigmoid(3)=1/(1+e^(-(3-1.8)*1.6)) ≈ 1/(1+e^(-1.92)) ≈ 0.87
        assert 0.6 <= s <= 1.0

    def test_zero_baseline_protection(self) -> None:
        """基线为 0 时使用保护值,不除零。"""
        s = danmaku_rate_score(window_rate=10.0, baseline_rate=0.0, window_count=50)
        assert s == 0.35

    def test_low_volume_returns_zero(self) -> None:
        """低于 min_samples 时返回 0,不放大噪声。"""
        s = danmaku_rate_score(window_rate=0.5, baseline_rate=0.1, window_count=3)
        assert s == 0.0

    def test_window_count_zero_returns_zero(self) -> None:
        """无弹幕时返回 0。"""
        s = danmaku_rate_score(window_rate=0.0, baseline_rate=1.0, window_count=0)
        assert s == 0.0


class TestFuseScores:
    """信任策略融合函数。"""

    def test_close_scores_trust_rule(self) -> None:
        """规则与 LLM 分数接近时偏规则(alpha > beta)。"""
        s = fuse_scores(rule=0.8, llm_score=0.78, alpha=0.6, beta=0.4)
        assert 0.75 <= s <= 0.85

    def test_llm_influence(self) -> None:
        """LLM 有非零 beta 时影响结果。"""
        s = fuse_scores(rule=0.3, llm_score=0.9, alpha=0.5, beta=0.5)
        # (0.5*0.3 + 0.5*0.9) / 1.0 = 0.6
        assert 0.5 <= s <= 0.7

    def test_none_llm(self) -> None:
        """无 LLM 时直接返回规则分。"""
        s = fuse_scores(rule=0.65, llm_score=None, alpha=0.6, beta=0.0)
        assert s == 0.65

    def test_beta_zero_ignores_llm(self) -> None:
        """beta=0 时 LLM 不参与融合。"""
        s = fuse_scores(rule=0.3, llm_score=0.9, alpha=0.6, beta=0.0)
        # (0.6*0.3 + 0*0.9) / 0.6 = 0.3
        assert s == 0.3


class TestWeightedRuleScore:
    """多维加权评分。"""

    def test_all_zero(self) -> None:
        """全部零特征→零评分。"""
        s = weighted_rule_score({"a": 0.0, "b": 0.0}, {"a": 0.5, "b": 0.5})
        assert s == 0.0

    def test_missing_weight_is_zero(self) -> None:
        """不在权重字典中的特征不计入。"""
        s = weighted_rule_score({"a": 0.8, "b": 0.5}, {"a": 0.6})
        # 0.6*0.8 = 0.48, sum_w=0.6 → 0.48/0.6=0.8 (b 不计入权重和)
        assert s == 0.8

    def test_normal_distribution(self) -> None:
        """正常权重分配。"""
        s = weighted_rule_score({"a": 0.9, "b": 0.3}, {"a": 0.7, "b": 0.3})
        assert 0.6 <= s <= 1.0
