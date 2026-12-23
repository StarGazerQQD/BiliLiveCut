"""运行时设置存储(可在 Web 后台动态切换、跨重启持久化)。

配置覆盖、服务商及插件设置持久化在 ``app_settings`` 表；业务任务优先读取
启动快照。统一配置入口负责整体验证和原子提交，biliup 上传默认关闭。
"""

from __future__ import annotations

from sqlmodel import Session, select

from app.db.entities import AppSetting
from app.db.session import get_session

# 运行时开关默认值(全部保守:不自动、不启用 biliup)。
_DEFAULTS: dict[str, str] = {
    "biliup_enabled": "false",  # 是否启用 biliup 上传(你要求的开关,默认关闭)
    "auto_upload": "false",  # 成品 ready 后是否自动入队上传
    # 网感资料库定时采集(默认关闭;录制/分析进行时自动暂停)。
    "trend_schedule_enabled": "false",  # 是否启用每日定时采集
    "trend_schedule_start": "03:00",  # 每日采集窗口起(HH:MM,本地时间)
    "trend_schedule_end": "05:00",  # 每日采集窗口止(HH:MM,本地时间)
    "trend_schedule_interval_min": "30",  # 窗口内每隔多少分钟迭代采集一次
    # V0.1.2 新增:全局功能开关
    "threshold_learning_enabled": "true",  # 阈值自学习全局总开关
    "danmaku_sentiment_enabled": "true",  # 弹幕情绪分析全局总开关
    "storage_cleanup_enabled": "false",  # 自动删除须由用户在设置中心显式启用。
}

_TRUE = {"1", "true", "yes", "on"}


def get_setting(key: str, default: str | None = None) -> str:
    """读取一个运行时设置值。

    :param key: 设置键。
    :param default: 缺省值;为 ``None`` 时回退到内置默认。
    :returns: 字符串值。
    """
    from app.core.runtime_settings import snapshot_extra

    frozen = snapshot_extra(key)
    if frozen is not None:
        return frozen
    with get_session() as db:
        row = db.get(AppSetting, key)
        if row is not None:
            return row.value
    if default is not None:
        return default
    return _DEFAULTS.get(key, "")


def saved_keys(keys: set[str]) -> set[str]:
    """查询实际持久化的键，不把环境默认值或运行快照误判为数据库覆盖。"""
    with get_session() as db:
        return set(db.exec(select(AppSetting.key).where(AppSetting.key.in_(keys))).all())


def set_setting(key: str, value: str) -> None:
    """写入(或更新)一个运行时设置值。

    :param key: 设置键。
    :param value: 设置值(字符串)。
    """
    set_settings({key: value})


def set_settings(values: dict[str, str]) -> None:
    """把已由对应业务 schema 验证的键值作为同一事务写入。"""
    from app.core.configuration import reload_configuration, save_registered_settings
    from app.db.entities import utcnow

    if save_registered_settings(values):
        return
    with get_session() as db:
        for key, value in values.items():
            row = db.get(AppSetting, key)
            if row is None:
                row = AppSetting(key=key, value=value)
            else:
                row.value = value
                row.updated_at = utcnow()
            db.add(row)
    if any(key.startswith("plugin.") for key in values):
        # 提交后一次性发布整批设置，不改变已开始任务持有的快照。
        reload_configuration()


def get_bool(key: str) -> bool:
    """以布尔语义读取设置。

    :param key: 设置键。
    :returns: 布尔值。
    """
    return get_setting(key).strip().lower() in _TRUE


def set_bool(key: str, value: bool) -> None:
    """以布尔语义写入设置。

    :param key: 设置键。
    :param value: 布尔值。
    """
    set_setting(key, "true" if value else "false")


def current_bool(db: Session, key: str) -> bool:
    """在授权检查的当前事务读取开关，不继承任务开始时的旧快照。"""
    row = db.get(AppSetting, key)
    return (row.value if row is not None else _DEFAULTS.get(key, "false")).strip().lower() in _TRUE


def biliup_enabled() -> bool:
    """biliup 上传开关是否开启(默认关闭)。

    :returns: 开启返回 ``True``。
    """
    return get_bool("biliup_enabled")


def auto_upload_enabled() -> bool:
    """是否在成品 ready 后自动入队上传。

    :returns: 开启返回 ``True``。
    """
    return get_bool("auto_upload")


def upload_active() -> bool:
    """上传模块"是否处于启用状态。

    定义:启用了 biliup 开关即视为上传模块开启;否则为关闭(走人工/弹目录)。

    :returns: 上传模块启用返回 ``True``。
    """
    return biliup_enabled()


def recording_pipeline_enabled() -> bool:
    """返回录制实时转写/分析流水线的全局默认开关。

    Web 控制台保存的运行时值优先；尚未保存时回退到
    ``RECORDING_PIPELINE_ENABLED`` 环境配置。

    :returns: 新录制默认是否安装 Pipeline 回调。
    """
    stored = get_setting("recording_pipeline_enabled", "").strip()
    if stored:
        return stored.lower() in _TRUE

    from app.core.config import settings

    return settings.recording_pipeline_enabled


def transcript_llm_refine_enabled() -> bool:
    """返回单切片转写 LLM 整理与摘要的运行时开关。

    Web 控制台保存的运行时值优先；尚未保存时回退到
    ``TRANSCRIPT_LLM_REFINE_ENABLED`` 环境配置。

    :returns: 是否在 ASR 后调用 LLM 整理正文并生成摘要。
    """
    stored = get_setting("transcript_llm_refine_enabled", "").strip()
    if stored:
        return stored.lower() in _TRUE

    from app.core.config import settings

    return settings.transcript_llm_refine_enabled


def asr_task_max_concurrency() -> int:
    """返回可同时执行的分段 ASR 任务数。"""
    stored = get_setting("asr_task_max_concurrency", "").strip()
    if stored:
        try:
            return max(1, min(int(stored), 8))
        except ValueError:
            pass

    from app.core.config import settings

    return settings.asr_task_max_concurrency


def all_settings() -> dict[str, str]:
    """返回所有运行时设置(含未覆盖项的默认值)。

    :returns: 键值字典。
    """
    result = dict(_DEFAULTS)
    with get_session() as db:
        for row in db.exec(select(AppSetting)).all():
            result[row.key] = row.value
    return result
