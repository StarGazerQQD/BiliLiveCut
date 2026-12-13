"""CLI 子命令 — 日程管理。"""

from __future__ import annotations

import click
from rich.console import Console

console = Console()


@click.argument("room_id", type=int)
@click.option(
    "--at",
    "at_time",
    required=True,
    type=str,
    help="计划启动时间，支持带时区的 ISO 时间。无时区 ISO 和 HH:MM 使用本地时间，HH:MM 已过则预约明天",
    show_default=True,
)
@click.option("--daily", default=False, is_flag=True, help="设为每日重复", show_default=True)
def cmd_schedule(
    room_id: int,
    at_time: str,
    daily: bool = False,
) -> None:
    """为直播间创建一个录制预约(V0.1.2 新增)。

    到达预定时间后 Web 控制台会自动启动录制(需在后台运行中)。

    :param room_id: ``live_rooms`` 主键。
    :param at_time: 计划时间。
    :param daily: 是否为每日重复。
    """
    from datetime import UTC, datetime

    from app.core.config import settings as s
    from app.recording.schedules import create_schedule

    # 解析时间:ISO 格式直接解析;HH:MM 则补齐到本地今天的完整时间。
    try:
        ts = datetime.fromisoformat(at_time)
    except ValueError:
        try:
            local_now = datetime.now()
            h, m = map(int, at_time.split(":"))
            ts = local_now.replace(hour=h, minute=m, second=0, microsecond=0)
            # 如果今天的时间已过,推至明天。
            if ts <= local_now:
                from datetime import timedelta

                ts += timedelta(days=1)
        except (ValueError, AttributeError) as err:
            console.print(f"[red]时间格式无效: {at_time}(支持 ISO 或 HH:MM)[/red]")
            raise click.exceptions.Exit(code=1) from err

    recurrent = "daily" if daily else ""
    try:
        sched = create_schedule(room_id, ts.astimezone(UTC).isoformat(), recurrent)
    except (ValueError, OverflowError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    label = "每日" if daily else "单次"
    console.print(f"[green]预约已创建[/green] id={sched['id']} 房间=#{room_id} {label} @ {ts.isoformat()}")
    console.print(f"[dim]提示:预约在 Web 控制台运行时生效(后台每 {s.schedule_check_interval_s}s 检查一次)。[/dim]")


# 注册列表
ROOM_COMMANDS = [
    ("schedule", cmd_schedule, None),
]
