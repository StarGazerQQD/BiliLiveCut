"""CLI 子命令 — 录制命令。"""

from __future__ import annotations

import asyncio
import signal
import threading
from functools import partial
from types import FrameType

import click
from loguru import logger
from rich.console import Console
from rich.table import Table

from app.core.config import settings
from app.core.execution import run_sync
from app.db.entities import LiveRoom
from app.db.session import get_session
from app.db.session import init_db as _init_db
from app.recording.recorder import Recorder

console = Console()


async def _record_until_stopped(recorder: Recorder) -> None:
    if threading.current_thread() is not threading.main_thread():
        await recorder.run()
        return
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGINT)

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(recorder.request_stop)

    try:
        loop.add_signal_handler(signal.SIGINT, recorder.request_stop)
    except NotImplementedError:
        signal.signal(signal.SIGINT, request_stop)
        registered = False
    else:
        registered = True
    try:
        await recorder.run()
    finally:
        if registered:
            loop.remove_signal_handler(signal.SIGINT)
        if previous is not None:
            signal.signal(signal.SIGINT, previous)


def _settle_batch(session_id: int) -> bool:
    from app.recording import intents
    from app.recording.settlement import settle_exited_recording
    from app.web.services.rooms import finalize_recording_requests

    with get_session() as db:
        execution = intents.load_execution(db, session_id)
    if execution is None or execution.session_id != session_id:
        raise click.ClickException("录制执行记录缺失或身份不符，无法确认收尾状态")
    return execution.settled or settle_exited_recording(execution, finalize_recording_requests)


async def _settle_session(session_id: int, timeout_s: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not await run_sync(partial(_settle_batch, session_id)):
        if loop.time() >= deadline:
            raise click.ClickException(f"场次 {session_id} 收尾超时，尚未完成的记录已保留，将在下次启动时继续")
        await asyncio.sleep(0.05)


async def _drain_pipeline(session_id: int, timeout_s: float) -> bool:
    from app.analysis.reanalysis import session_pipeline_pending
    from app.pipeline.storage_lifecycle import is_safe_for_new_tasks, recording_pressure

    loop = asyncio.get_running_loop()
    start = next_update = loop.time()
    while await run_sync(partial(session_pipeline_pending, session_id)):
        elapsed = loop.time() - start
        if elapsed >= timeout_s:
            console.print("本场处理等待超时，待办任务已保留。")
            return False
        if (await run_sync(recording_pressure)).disk_state != "ok" or not await run_sync(is_safe_for_new_tasks):
            console.print("磁盘保护已暂停处理，待办任务已保留。")
            return False
        if loop.time() >= next_update:
            console.print(f"正在处理场次 {session_id} 的尾段，已等待 {elapsed:.0f} 秒。按 Ctrl+C 可结束等待。")
            next_update = loop.time() + 10
        await asyncio.sleep(0.5)
    return True


def cmd_init() -> None:
    """初始化数据库(创建所有表,幂等)。"""
    _init_db()
    console.print(f"[green]数据库已初始化:[/green] {settings.database_url}")


@click.argument("url", type=str)
@click.option("--authorize", default=False, is_flag=True, help="确认拥有录制授权", show_default=True)
@click.option("--platform", default=None, type=str, help="显式来源平台；纯数字默认 Bilibili", show_default=True)
def cmd_add_room(
    url: str,
    authorize: bool = False,
    platform: str | None = None,
) -> None:
    """使用已启用的直播源插件解析并登记房间。"""
    from app.plugins.live_source import SourceError
    from app.plugins.manager import PluginError
    from app.plugins.runtime import plugin_runtime
    from app.sources.rooms import register_room, room_source

    async def resolve() -> LiveRoom:
        async with plugin_runtime():
            return await register_room(url, authorize, platform)

    try:
        room = asyncio.run(resolve())
        source = room_source(room)
    except (SourceError, PluginError, ValueError) as exc:
        console.print(str(exc), markup=False)
        raise click.exceptions.Exit(code=1) from exc
    console.print(
        f"已登记直播间 db_id={room.id} platform={source.platform} source_id={source.source_id} authorized={authorize}",
        markup=False,
    )


def cmd_list_rooms() -> None:
    """列出所有已登记的直播间。"""
    from app.sources.rooms import registered_rooms

    with get_session() as db:
        rooms = registered_rooms(db)

    if not rooms:
        console.print("[yellow]暂无已登记的直播间。[/yellow]")
        return

    table = Table(title="已登记直播间")
    for col in ("db_id", "platform", "source_id", "enabled", "authorized", "input_url"):
        table.add_column(col)
    from app.plugins.live_source import SourceError
    from app.sources.rooms import room_source

    for r in rooms:
        try:
            identity = room_source(r).source_id if r.platform != "local" else None
        except SourceError:
            identity = None
        table.add_row(
            str(r.id),
            r.platform,
            identity or "未知",
            str(r.enabled),
            str(r.authorized),
            r.input_url,
        )
    console.print(table)


@click.argument("url", type=str)
@click.option("--platform", default=None, type=str, help="显式来源平台", show_default=True)
def cmd_check(
    url: str,
    platform: str | None = None,
) -> None:
    """通过同一来源契约检查直播状态和播放规格，不输出临时播放凭据。"""
    from app.plugins.live_source import LiveStatus, SourceError, StreamPreference
    from app.plugins.manager import PluginError
    from app.plugins.runtime import plugin_runtime
    from app.sources.registry import source_registry

    async def check() -> None:
        async with plugin_runtime():
            room = await source_registry.resolve_room(url, platform)
            info = await source_registry.get_room_info(room)
            console.print(
                f"platform={room.platform} source_id={room.source_id} live_status={info.status}", markup=False
            )
            if info.status != LiveStatus.LIVE:
                return
            streams = await source_registry.get_streams(
                room, StreamPreference(preferred_transport=settings.preferred_stream_protocol)
            )
            console.print(f"可用流数量: {len(streams)}")
            if streams:
                best = streams[0]
                console.print(
                    f"最佳流 协议={best.transport} 格式={best.container} 编码={best.codec} 清晰度={best.quality_id}",
                    markup=False,
                )

    try:
        asyncio.run(check())
    except (SourceError, PluginError, ValueError) as exc:
        console.print(str(exc), markup=False)
        raise click.exceptions.Exit(code=1) from exc


@click.argument("db_id", type=int)
@click.option(
    "--pipeline/--no-pipeline",
    default=None,
    help="启用时启动共享任务队列，处理录制分析和已有待办任务。默认读取运行时开关或 RECORDING_PIPELINE_ENABLED",
    show_default=True,
)
@click.option(
    "--produce",
    default=False,
    is_flag=True,
    help="产生高光候选后自动切片+生成文案(阶段3);需配合 --pipeline",
    show_default=True,
)
def cmd_record(
    db_id: int,
    pipeline: bool | None = None,
    produce: bool = False,
) -> None:
    """对指定直播间开始录制,直到 Ctrl+C 停止。

    :param db_id: ``live_rooms`` 主键。
    :param pipeline: 是否在录制同时启用转写+高光分析流水线；``None`` 使用全局默认值。
    :param produce: 是否在产生候选后自动切片与生成文案。
    """
    from app.core import settings_store
    from app.core.supervisor import Service, Supervisor
    from app.db.service_ownership import ServiceOwnership
    from app.db.session import engine
    from app.pipeline.lifecycle import shutdown_event
    from app.plugins.live_source import SourceError, SourceRoom, SourceUnavailable
    from app.plugins.runtime import plugin_manager
    from app.recording.settlement import RecordingSettlement
    from app.sources.registry import source_registry
    from app.sources.rooms import room_is_removed, room_source
    from app.web.services.rooms import finalize_recording_requests
    from config.launcher_settings import runtime_app_root

    def authorized_source() -> SourceRoom:
        with get_session() as db:
            room = db.get(LiveRoom, db_id)
            if room is None or room_is_removed(db, db_id):
                raise click.ClickException(f"未找到 db_id={db_id} 的直播间。")
            if settings.require_authorization and not room.authorized:
                raise click.ClickException("该直播间未确认授权，拒绝录制。")
            return room_source(room, db)

    async def execute(ownership: ServiceOwnership) -> None:
        pipeline_enabled = await run_sync(settings_store.recording_pipeline_enabled) if pipeline is None else pipeline
        if produce and not pipeline_enabled:
            console.print("[red]--produce 必须与 --pipeline 一起使用。[/red]")
            raise click.exceptions.Exit(code=1)
        identity = await run_sync(authorized_source)
        settlement = RecordingSettlement(finalize_recording_requests)

        def prepare_room() -> None:
            if not source_registry.available(identity.platform):
                raise SourceUnavailable("来源不可用，请安装并启用对应直播源插件")
            with get_session() as db:
                room = db.get(LiveRoom, db_id)
                if room is None or room_is_removed(db, db_id):
                    raise SourceUnavailable("直播间已移除，未开始新的录制")
                if settings.require_authorization and not room.authorized:
                    raise SourceUnavailable("直播间授权已撤回，未开始新的录制")
                if room_source(room, db) != identity:
                    raise SourceUnavailable("直播来源已改变，未开始新的录制")

        shutdown_event.clear()
        services = [
            Service("plugins", plugin_manager.start, plugin_manager.stop),
            Service("recording_settlement", settlement.start, settlement.stop, settlement.request_stop),
            Service("recording_configuration", partial(run_sync, prepare_room)),
        ]
        if pipeline_enabled:
            from app.analysis.llm import close_clients
            from app.pipeline.task_worker import get_worker

            worker = get_worker()
            services.insert(0, Service("model_connections", stop=partial(run_sync, close_clients)))
            services.append(Service("worker", worker.start, worker.stop, worker.request_stop))
        supervisor = Supervisor(
            services, shutdown_event.set, shutdown_timeout_s=lambda: settings.worker_shutdown_timeout_seconds
        )
        ownership.supervisor = supervisor
        async with supervisor.running():
            on_segment = None
            if pipeline_enabled:
                from app.pipeline.orchestrator import make_pipeline_callback

                on_segment = make_pipeline_callback(produce=produce, room_id=db_id)
                extra = " + 自动切片/文案" if produce else ""
                console.print(f"[cyan]已启用实时分析流水线(转写 + 高光评分{extra})。[/cyan]")

            async def _on_end(session_id: int) -> None:
                """仅登记收尾请求，等待队列结束后再展示目录。"""
                from app.web.services.rooms import queue_recording_end

                await run_sync(partial(queue_recording_end, session_id))

            recorder = Recorder(
                source_room=identity,
                db_room_id=db_id,
                on_segment=on_segment,
                on_end=_on_end,
                final_analysis=pipeline_enabled,
                cli_produce=produce if pipeline_enabled else None,
            )
            console.print(f"开始录制 {identity.platform}:{identity.source_id}（按 Ctrl+C 停止）", markup=False)
            try:
                await _record_until_stopped(recorder)
            finally:
                await settlement.stop()
                if recorder.session_id is not None:
                    await _settle_session(recorder.session_id, settings.worker_shutdown_timeout_seconds)
            if recorder.session_id is None:
                return
            if pipeline_enabled and not await _drain_pipeline(
                recorder.session_id, settings.asr_inference_max_timeout_s
            ):
                return
            if not await run_sync(settings_store.upload_active):
                from app.core.osutil import open_path
                from app.core.paths import clips_dir

                path = str(await run_sync(clips_dir))
                console.print(f"[green]本场录制已结束。切片处理结果可在此目录查看:[/green] {path}")
                await run_sync(partial(open_path, path))

    try:
        try:
            ownership = ServiceOwnership(runtime_app_root(), engine)
        except TimeoutError as exc:
            raise click.ClickException("已有实例占用应用目录或数据库，请先关闭该实例。") from exc
        try:
            _init_db()
            asyncio.run(execute(ownership))
        finally:
            ownership.release()
    except KeyboardInterrupt:
        logger.info("已中断等待，未完成的工作保留供下次启动恢复")
    except (click.ClickException, click.exceptions.Exit):
        raise
    except Exception as exc:
        # CLI 最外层录制边界：禁止 traceback locals 回显 FFmpeg 播放凭据。
        code = exc.code if isinstance(exc, SourceError) else type(exc).__name__
        console.print(f"录制失败：{code}，请检查来源设置与 FFmpeg 配置", markup=False)
        raise click.exceptions.Exit(code=1) from None
    console.print("[green]录制已结束。[/green]")


# 注册列表
RECORD_COMMANDS = [
    ("init", cmd_init, None),
    ("add-room", cmd_add_room, None),
    ("list-rooms", cmd_list_rooms, None),
    ("check", cmd_check, None),
    ("record", cmd_record, None),
]
