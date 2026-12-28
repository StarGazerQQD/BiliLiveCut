"""本地插件发现、启停、设置与生命周期管理。"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import math
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from threading import Lock
from types import ModuleType
from typing import TYPE_CHECKING, cast

from loguru import logger
from pydantic import ValidationError

from app.core import config
from app.core.execution import run_sync
from app.core.sanitize import safe_exception_summary, safe_exception_trace
from app.core.settings_store import get_bool, get_setting, set_bool, set_setting
from app.core.supervisor import remaining_shutdown
from app.plugins.contracts import (
    PLUGIN_API_VERSION,
    BiliLiveCutPlugin,
    PluginCapability,
    PluginContext,
    PluginManifest,
    PluginSetting,
    PluginSettingValue,
)
from app.plugins.highlight import (
    HighlightDispatch,
    HighlightFeedback,
    HighlightFeedbackDispatch,
    HighlightScoringPlugin,
    HighlightScoringRequest,
    HighlightScoringResult,
)
from app.plugins.imports import PluginImports, redirected
from app.plugins.live_source import LiveSource, SourceError
from app.sources.registry import SourceRegistry, source_registry

if TYPE_CHECKING:
    from app.publishing.uploader import Uploader

_MAX_MANIFEST_BYTES = 64 * 1024
_SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


class PluginError(RuntimeError):
    """插件操作失败的基类。"""


class PluginNotFoundError(PluginError):
    """请求的插件不存在。"""


class PluginStateError(PluginError):
    """插件当前状态不允许执行操作。"""


class PluginValidationError(PluginError):
    """插件清单或设置值无效。"""


@dataclass(slots=True)
class _PluginRecord:
    manifest: PluginManifest
    directory: Path
    enabled: bool = False
    instance: BiliLiveCutPlugin | None = None
    schema: tuple[PluginSetting, ...] = ()
    imports: PluginImports | None = None
    error: str | None = None
    hook_lock: Lock = field(default_factory=Lock)
    running_hooks: int = 0
    notify_drained: Callable[[], None] | None = None
    stopping: bool = False

    @contextmanager
    def synchronous_hook(self, instance: BiliLiveCutPlugin) -> Iterator[None]:
        """对同一实例登记同步调用，第三方代码运行期间不持锁。"""
        with self.hook_lock:
            if self.stopping or self.instance is not instance:
                raise PluginStateError("插件已停用或正在停用")
            self.running_hooks += 1
        try:
            yield
        finally:
            with self.hook_lock:
                self.running_hooks -= 1
                if not self.running_hooks and self.notify_drained is not None:
                    self.notify_drained()

    @property
    def module_name(self) -> str | None:
        return self.imports.name if self.imports is not None else None

    @property
    def loaded(self) -> bool:
        return self.instance is not None


@dataclass(slots=True)
class _Discovery:
    records: dict[str, _PluginRecord] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)


class PluginManager:
    """管理一个插件目录中的清单、实例和设置。"""

    def __init__(self, root: Path | None = None, *, registry: SourceRegistry | None = None) -> None:
        """创建管理器；省略 ``root`` 时使用运行时配置。"""
        self.sources = registry if registry is not None else SourceRegistry()
        self._configured_root = root
        self._records: dict[str, _PluginRecord] = {}
        self._scan_errors: list[dict[str, str]] = []
        self._started = False
        self._lock = asyncio.Lock()

    @property
    def root(self) -> Path:
        """返回当前插件目录的绝对路径。"""
        configured = self._configured_root if self._configured_root is not None else Path(config.settings.plugin_dir)
        return configured.expanduser().resolve()

    async def start(self) -> None:
        """创建目录、发现插件并恢复持久化启用状态。"""
        await run_sync(lambda: self.root.mkdir(parents=True, exist_ok=True))
        self._started = True
        await self.refresh()

    async def stop(self) -> None:
        """按当前加载状态停用所有插件但保留持久化开关。"""
        async with self._lock:
            self._started = False
            failures: dict[str, PluginError] = {}
            for record in list(self._records.values()):
                if record.loaded:
                    try:
                        await self._deactivate(record)
                    except PluginError as exc:
                        failures[record.manifest.id] = exc
            if failures:
                raise PluginStateError(f"以下插件尚未完成收尾，请重试停用：{', '.join(failures)}") from next(
                    iter(failures.values())
                )

    async def refresh(self, *, activate: bool = True) -> list[dict[str, object]]:
        """重新扫描目录，并按已保存状态装载新出现的插件。"""
        async with self._lock:
            discovery = await run_sync(self._discover)
            previous = self._records
            merged: dict[str, _PluginRecord] = {}

            for plugin_id, record in previous.items():
                replacement = discovery.records.get(plugin_id)
                unchanged = (
                    replacement is not None
                    and replacement.manifest == record.manifest
                    and replacement.directory == record.directory
                )
                if record.loaded and not unchanged:
                    try:
                        await self._deactivate(record)
                    except PluginError as exc:
                        merged[plugin_id] = record
                        discovery.errors.append(
                            {"directory": plugin_id, "error": "插件尚未完成停用，已保留原实例，请稍后重试"}
                        )
                        logger.warning(
                            "刷新时插件未完成停用 plugin={} {}",
                            plugin_id,
                            safe_exception_trace(exc, trusted_message=False),
                        )

            for plugin_id, record in discovery.records.items():
                if plugin_id in merged:
                    continue
                old = previous.get(plugin_id)
                if old is not None and old.manifest == record.manifest and old.directory == record.directory:
                    old.enabled = record.enabled
                    merged[plugin_id] = old
                else:
                    merged[plugin_id] = record

            self._records = merged
            self._scan_errors = discovery.errors
            if self._started and activate:
                for record in self._records.values():
                    if record.enabled and not record.loaded:
                        try:
                            await self._activate(record)
                        except PluginError:
                            # _activate 已在服务端记录定位信息，继续启用其他插件。
                            logger.error("插件 {} 自动启用失败", record.manifest.id)
            return self._serialize_plugins()

    async def set_enabled(self, plugin_id: str, enabled: bool) -> dict[str, object]:
        """显式启用或停用插件，并持久化用户选择。"""
        # 停用已登记的实例时立即阻止新钩子进入，不等待磁盘扫描和配置读取。
        if enabled or plugin_id not in self._records:
            await self.refresh(activate=False)
        async with self._lock:
            record = self._require_record(plugin_id)
            if enabled:
                if not record.loaded:
                    try:
                        await self._activate(record)
                    except PluginError:
                        await run_sync(partial(self._persist_enabled, record, False))
                        raise
            elif record.loaded:
                await self._deactivate(record)
            await run_sync(partial(self._persist_enabled, record, enabled))
            return self._serialize_record(record)

    def _persist_enabled(self, record: _PluginRecord, enabled: bool) -> None:
        # 请求取消时 run_sync 仍等待这两步一起完成，避免内存开关与持久化结果分离。
        set_bool(self._enabled_key(record.manifest.id), enabled)
        record.enabled = enabled

    async def read_settings(self, plugin_id: str) -> dict[str, object]:
        """读取设置期间保持插件实例与字段定义稳定。"""
        async with self._lock:
            return await run_sync(partial(self.settings_payload, plugin_id))

    async def save_settings(self, plugin_id: str, values: dict[str, object]) -> dict[str, object]:
        """串行执行设置校验、持久化和回读，避免与启停交错。"""
        async with self._lock:
            return await run_sync(partial(self.update_settings, plugin_id, values))

    def list_payload(self) -> dict[str, object]:
        """返回 UI 可消费的插件与扫描错误。"""
        return {
            "plugins": self._serialize_plugins(),
            "scan_errors": list(self._scan_errors),
        }

    def descriptor(self, plugin_id: str) -> dict[str, object]:
        """返回单个插件的公开描述。"""
        return self._serialize_record(self._require_record(plugin_id))

    def settings_payload(self, plugin_id: str) -> dict[str, object]:
        """返回已启用插件的设置字段与当前值。"""
        record = self._require_loaded(plugin_id)
        if not record.manifest.settings_page:
            raise PluginStateError("该插件未声明设置页面")
        fields: list[dict[str, object]] = []
        for setting_field in record.schema:
            stored = self._read_setting(plugin_id, setting_field.key, setting_field.default)
            item = setting_field.model_dump(mode="json")
            item["configured"] = stored not in (None, "")
            item["value"] = "" if setting_field.kind == "password" else stored
            if setting_field.kind == "password":
                item["default"] = ""
            fields.append(item)
        return {"plugin": self._serialize_record(record), "fields": fields}

    def update_settings(self, plugin_id: str, values: dict[str, object]) -> dict[str, object]:
        """校验并持久化已启用插件的设置。"""
        record = self._require_loaded(plugin_id)
        if not record.manifest.settings_page:
            raise PluginStateError("该插件未声明设置页面")
        schema = {item.key: item for item in record.schema}
        unknown = sorted(set(values) - set(schema))
        if unknown:
            raise PluginValidationError(f"未知设置项: {', '.join(unknown)}")
        validated: dict[str, str] = {}
        for key, raw_value in values.items():
            setting_field = schema[key]
            if setting_field.kind == "password" and raw_value is None:
                self._validate_setting_value(setting_field, raw_value)
                validated[self._setting_key(plugin_id, key)] = json.dumps("")
                continue
            if setting_field.kind == "password" and raw_value == "":
                continue
            value = self._validate_setting_value(setting_field, raw_value)
            validated[self._setting_key(plugin_id, key)] = json.dumps(value, ensure_ascii=False)
        from app.core.settings_store import set_settings

        set_settings(validated)
        return self.settings_payload(plugin_id)

    def score_highlight(self, request: HighlightScoringRequest) -> HighlightDispatch | None:
        """调用唯一已启用的高光评分插件，并隔离第三方异常。"""
        providers = [
            record
            for record in self._records.values()
            if record.loaded and "highlight_scorer" in record.manifest.capabilities
        ]
        if not providers:
            return None
        record = providers[0]
        instance = record.instance
        if instance is None or not isinstance(instance, HighlightScoringPlugin):
            return HighlightDispatch(plugin_id=record.manifest.id, error="已启用插件不满足高光评分契约")
        try:
            with record.synchronous_hook(instance):
                prediction = instance.score_highlight(request)
            if not isinstance(prediction, HighlightScoringResult):
                raise TypeError("score_highlight 必须返回 HighlightScoringResult")
            return HighlightDispatch(plugin_id=record.manifest.id, prediction=prediction)
        except Exception as exc:
            error = safe_exception_summary(exc)
            logger.opt(exception=exc).warning(
                "高光评分插件失败，已回退规则评分: plugin={} segment={}",
                record.manifest.id,
                request.segment_id,
            )
            return HighlightDispatch(plugin_id=record.manifest.id, error=error)

    def record_highlight_feedback(self, feedback: HighlightFeedback) -> HighlightFeedbackDispatch:
        """把人工审核反馈投递给产生该预测的已启用插件，并隔离异常。"""
        record = self._records.get(feedback.plugin_id)
        if record is None or not record.loaded or "highlight_scorer" not in record.manifest.capabilities:
            return HighlightFeedbackDispatch(
                plugin_id=feedback.plugin_id,
                error="产生该预测的高光评分插件当前未启用",
            )
        instance = record.instance
        if instance is None or not isinstance(instance, HighlightScoringPlugin):
            return HighlightFeedbackDispatch(
                plugin_id=feedback.plugin_id,
                error="已启用插件不满足高光评分反馈契约",
            )
        try:
            with record.synchronous_hook(instance):
                instance.record_highlight_feedback(feedback)
            return HighlightFeedbackDispatch(plugin_id=feedback.plugin_id, delivered=True)
        except Exception as exc:
            error = safe_exception_summary(exc)
            logger.opt(exception=exc).warning(
                "高光评分插件反馈写入失败: plugin={} candidate={}",
                feedback.plugin_id,
                feedback.candidate_id,
            )
            return HighlightFeedbackDispatch(plugin_id=feedback.plugin_id, error=error)

    def has_capability(self, capability: PluginCapability) -> bool:
        """返回当前是否有已加载的指定能力提供者。"""
        return any(record.loaded and capability in record.manifest.capabilities for record in self._records.values())

    def _discover(self) -> _Discovery:
        result = _Discovery()
        root = self.root
        if not root.exists():
            return result
        for directory in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
            if not directory.is_dir() or directory.name.startswith("."):
                continue
            manifest = self._read_manifest(directory, root)
            if isinstance(manifest, str):
                result.errors.append({"directory": directory.name, "error": manifest})
            elif manifest is not None:
                result.records[manifest.id] = _PluginRecord(
                    manifest=manifest, directory=directory, enabled=self._enabled_setting(manifest.id)
                )
        return result

    @staticmethod
    def _read_manifest(directory: Path, root: Path) -> PluginManifest | str | None:
        """返回清单或可公开的检查提示，跳过没有常规清单文件的目录。"""
        try:
            if redirected(directory) or directory.resolve(strict=True).parent != root:
                return "插件目录不能使用符号链接或目录联接"
            manifest_path = directory / "plugin.json"
            if not manifest_path.is_file() or redirected(manifest_path):
                return None
            if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
                return "plugin.json 超过 64 KiB"
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest = PluginManifest.model_validate(raw)
        except OSError as exc:
            logger.warning(
                "插件清单读取失败 plugin={} {}", directory.name, safe_exception_trace(exc, trusted_message=False)
            )
            return "无法读取 plugin.json，请检查文件和目录权限"
        except UnicodeDecodeError:
            return "plugin.json 必须使用 UTF-8 编码"
        except json.JSONDecodeError:
            return "plugin.json 的 JSON 格式无效"
        except ValidationError as exc:
            # 只展示宿主声明的字段名，未知键和校验器输入可能含有私有内容。
            errors = exc.errors(include_url=False, include_context=False, include_input=False)
            invalid = {error["loc"][0] for error in errors if error["loc"]}
            fields = [name for name in PluginManifest.model_fields if name in invalid]
            if fields:
                return "plugin.json 字段缺失或无效，请检查 " + "、".join(fields)
            if any(error["type"] == "extra_forbidden" for error in errors):
                return "plugin.json 包含未声明的字段"
            if not isinstance(raw, dict):
                return "plugin.json 顶层必须是 JSON 对象"
            return "plugin.json 校验失败，请检查 entrypoint、capabilities 和 live_source_api_version"
        if manifest.id != directory.name:
            return "清单 id 必须与插件目录名一致"
        if manifest.api_version != PLUGIN_API_VERSION:
            return f"不兼容的 api_version，宿主仅支持 {PLUGIN_API_VERSION}"
        return manifest

    async def _activate(self, record: _PluginRecord) -> None:
        instance: BiliLiveCutPlugin | None = None
        pending_sources: list[LiveSource] = []
        accepting_sources = True

        def register_source(source: LiveSource) -> None:
            if not accepting_sources or "live_source" not in record.manifest.capabilities:
                raise PluginStateError("直播源只能由声明 live_source 的插件在 on_enable 内注册")
            pending_sources.append(source)

        try:
            instance = self._load_instance(record)
            self._validate_capabilities(record, instance)
            schema = self._validate_schema(instance.settings_schema)
            outcome = instance.on_enable(self._context(record, register_source))
            if inspect.isawaitable(outcome):
                await asyncio.wait_for(outcome, timeout=30)
            accepting_sources = False
            if "live_source" in record.manifest.capabilities:
                self.sources.register_many(record.manifest.id, pending_sources)
            with record.hook_lock:
                record.stopping = False
                record.instance = instance
            record.schema = schema
            record.error = None
            logger.info("插件已启用: {} {}", record.manifest.id, record.manifest.version)
        except (Exception, asyncio.CancelledError) as exc:
            accepting_sources = False
            # 尚未发布的来源也必须关闭；去重防止同一个对象被重复关闭。
            seen: set[int] = set()
            for source in pending_sources:
                if id(source) in seen:
                    continue
                seen.add(id(source))
                try:
                    await asyncio.wait_for(source.aclose(), timeout=10)
                except Exception as cleanup_error:
                    logger.error(
                        "插件 {} 来源启用回滚关闭失败: {}",
                        record.manifest.id,
                        safe_exception_trace(cleanup_error, trusted_message=False),
                    )
            if instance is not None:
                try:
                    cleanup = instance.on_disable()
                    if inspect.isawaitable(cleanup):
                        await asyncio.wait_for(cleanup, timeout=30)
                except Exception as cleanup_error:
                    logger.error(
                        "插件 {} 启用回滚失败: {}",
                        record.manifest.id,
                        safe_exception_trace(cleanup_error, trusted_message=False),
                    )
            record.instance = None
            record.schema = ()
            record.error = "插件初始化失败，请检查插件配置或查看服务端日志"
            logger.error(
                "插件初始化失败 plugin={} version={}: {}",
                record.manifest.id,
                record.manifest.version,
                safe_exception_trace(exc, trusted_message=False),
            )
            self._unload_record(record)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, PluginError):
                raise
            detail = safe_exception_summary(exc) if isinstance(exc, SourceError) else record.error
            raise PluginStateError(f"插件 {record.manifest.id} 启用失败: {detail}") from exc

    async def _deactivate(self, record: _PluginRecord) -> None:
        loop = asyncio.get_running_loop()
        drained = asyncio.Event()
        with record.hook_lock:
            record.stopping = True
            instance = record.instance
            if record.running_hooks:
                record.notify_drained = lambda: loop.call_soon_threadsafe(drained.set)
            else:
                drained.set()
        try:
            if not drained.is_set():
                budget = remaining_shutdown(config.settings.worker_shutdown_timeout_seconds)
                await asyncio.wait_for(drained.wait(), timeout=budget)
            await self.sources.unregister_owner(record.manifest.id)
        except (SourceError, TimeoutError) as exc:
            with record.hook_lock:
                record.stopping = False
            subject = "直播源" if drained.is_set() else "同步钩子"
            record.error = f"{subject}尚未完成收尾，插件模块保留，请重试停用"
            raise PluginStateError(record.error) from exc
        except asyncio.CancelledError:
            with record.hook_lock:
                record.stopping = False
            raise
        finally:
            with record.hook_lock:
                record.notify_drained = None
        with record.hook_lock:
            record.instance = None
            record.error = None
        record.schema = ()
        try:
            if instance is not None:
                outcome = instance.on_disable()
                if inspect.isawaitable(outcome):
                    await asyncio.wait_for(outcome, timeout=30)
        except Exception as exc:
            record.error = "停用钩子失败，请检查插件资源清理实现"
            logger.error(
                "插件 {} 停用钩子失败: {}", record.manifest.id, safe_exception_trace(exc, trusted_message=False)
            )
        finally:
            self._unload_record(record)

    def _unload_record(self, record: _PluginRecord) -> None:
        if record.imports is not None:
            registered = record.imports in sys.meta_path
            record.imports.close()
            record.imports = None
            # 兼容插件通过自有搜索路径加载的旧式共享命名空间。
            if registered:
                self._unload_modules(record.directory)

    def _load_instance(self, record: _PluginRecord) -> BiliLiveCutPlugin:
        relative_path, _, symbol = record.manifest.entrypoint.partition(":")
        root = record.directory
        if redirected(root) or root.resolve(strict=True).parent != self.root:
            raise PluginValidationError("插件目录已重定向")
        candidate = root
        for part in Path(relative_path).parts:
            candidate = candidate / part
            if redirected(candidate):
                raise PluginValidationError("插件入口不能使用符号链接或目录联接")
        module_path = candidate.resolve(strict=True)
        try:
            module_path.relative_to(root)
        except ValueError as exc:
            raise PluginValidationError("插件入口越出插件目录") from exc
        if not module_path.is_file() or module_path.is_symlink():
            raise PluginValidationError(f"插件入口不存在或为符号链接: {relative_path}")

        plugin_id = record.manifest.id
        # 标识必须以字母开头，额外的前导下划线将两种命名空间分开。
        suffix = "_" + plugin_id.encode("ascii").hex() if "_" in plugin_id else plugin_id.replace("-", "_")
        module_name = f"_bililivecut_plugin_{suffix}"
        record.imports = PluginImports(module_name, root)
        module = record.imports.load(module_path)
        factory = getattr(module, symbol)
        instance = factory()
        if not isinstance(instance, BiliLiveCutPlugin):
            raise PluginValidationError("入口对象不满足 BiliLiveCutPlugin 契约")
        return cast(BiliLiveCutPlugin, instance)

    @staticmethod
    def _module_names_from_root(root: Path, previous_modules: set[str]) -> tuple[str, ...]:
        """返回本次入口加载中新导入且来源位于插件目录的模块名。"""
        names: list[str] = []
        for name in set(sys.modules).difference(previous_modules):
            module = sys.modules.get(name)
            # 模块级 __getattr__ 可能触发 transformers 等依赖的惰性导入；
            # 生命周期扫描只读取已存在的元数据，不执行无关模块代码。
            metadata = vars(module) if isinstance(module, ModuleType) else {}
            raw_path = metadata.get("__file__")
            paths = [raw_path] if isinstance(raw_path, str) else list(metadata.get("__path__", ()))
            for location in paths:
                try:
                    Path(location).resolve().relative_to(root)
                except (OSError, ValueError, TypeError):
                    continue
                names.append(name)
                break
        owned = set(names)
        for name in names:
            module = sys.modules.get(name)
            metadata = vars(module) if isinstance(module, ModuleType) else {}
            if metadata.get("__file__") is not None:
                continue
            paths = list(metadata.get("__path__", ()))
            shared_path = any(not Path(location).resolve().is_relative_to(root) for location in paths)
            shared_child = any(child.startswith(name + ".") and child not in owned for child in tuple(sys.modules))
            if shared_path or shared_child:
                owned.discard(name)
        return tuple(sorted(owned))

    @classmethod
    def _unload_modules(cls, root: Path) -> None:
        """清除插件生命周期内加载的全部本地模块及其字节码缓存。"""
        if root.exists() and (redirected(root) or root.resolve() != root.absolute()):
            logger.warning("插件目录已重定向，跳过模块及缓存清理 {}", root.name)
            return
        root = root.resolve()
        names = cls._module_names_from_root(root, set())
        for name in sorted(names, key=lambda value: value.count("."), reverse=True):
            module = sys.modules.get(name)
            cached = vars(module).get("__cached__") if isinstance(module, ModuleType) else None
            if isinstance(cached, str):
                cache_path = Path(cached).resolve()
                if cache_path.is_relative_to(root) and cache_path.suffix == ".pyc":
                    try:
                        cache_path.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning("插件字节码缓存清理失败: {} {}", name, exc)
            parent_name, _, child = name.rpartition(".")
            parent = sys.modules.get(parent_name)
            if isinstance(parent, ModuleType) and vars(parent).get(child) is module:
                delattr(parent, child)
            sys.modules.pop(name, None)
        importlib.invalidate_caches()

    def uploaders(self) -> dict[str, str]:
        """仅列出已启用且能接收投稿的插件及其版本。"""
        return {
            r.manifest.id: r.manifest.version
            for r in tuple(self._records.values())
            if r.enabled and r.loaded and not r.stopping and "uploader" in r.manifest.capabilities
        }

    @contextmanager
    def use_uploader(self, name: str, version: str) -> Iterator[Uploader]:
        """停用时等待当前投稿结束，不把旧预约交给新版本。"""
        from app.publishing.uploader import Uploader

        record = self._records.get(name)
        if record is None or self.uploaders().get(name) != version:
            raise PluginStateError("预约的投稿插件已变更或停用")
        instance = record.instance
        if not isinstance(instance, Uploader) or instance.name != name:
            raise PluginStateError("投稿插件身份不匹配")
        with record.synchronous_hook(instance):
            yield instance

    def _validate_capabilities(self, record: _PluginRecord, instance: BiliLiveCutPlugin) -> None:
        """校验声明能力的接口形状及单提供者约束。"""
        if "uploader" in record.manifest.capabilities:
            from app.publishing.uploader import Uploader

            if (
                not isinstance(instance, Uploader)
                or instance.name != record.manifest.id
                or instance.name in {"manual", "biliup"}
                or inspect.iscoroutinefunction(instance.upload)
            ):
                raise PluginValidationError("投稿插件必须实现同步 Uploader，名称与插件 ID 相同且不能占用内置名称")
        if "highlight_scorer" not in record.manifest.capabilities:
            return
        if not isinstance(instance, HighlightScoringPlugin):
            raise PluginValidationError(
                "声明 highlight_scorer 的插件必须实现 score_highlight(request) 和 record_highlight_feedback(feedback)"
            )
        conflict = next(
            (
                other.manifest.id
                for other in self._records.values()
                if other is not record and other.loaded and "highlight_scorer" in other.manifest.capabilities
            ),
            None,
        )
        if conflict is not None:
            raise PluginStateError(f"高光评分提供者已启用: {conflict}")

    @staticmethod
    def _validate_schema(raw_schema: object) -> tuple[PluginSetting, ...]:
        try:
            schema = tuple(raw_schema)  # type: ignore[arg-type]
        except TypeError as exc:
            raise PluginValidationError("settings_schema 必须是 PluginSetting 序列") from exc
        if not all(isinstance(item, PluginSetting) for item in schema):
            raise PluginValidationError("settings_schema 只能包含 PluginSetting")
        keys = [item.key for item in schema]
        if len(keys) != len(set(keys)):
            raise PluginValidationError("settings_schema 中存在重复 key")
        return schema

    def _context(
        self, record: _PluginRecord, register_source: Callable[[LiveSource], None] | None = None
    ) -> PluginContext:
        return PluginContext(
            plugin_id=record.manifest.id,
            plugin_dir=record.directory,
            _get_setting=lambda key, default: self._read_setting(record.manifest.id, key, default),
            _set_setting=lambda key, value: self._write_setting(record.manifest.id, key, value),
            _register_live_source=register_source,
        )

    @staticmethod
    def _validate_setting_value(setting_field: PluginSetting, raw_value: object) -> PluginSettingValue:
        if raw_value is None:
            if setting_field.required:
                raise PluginValidationError(f"{setting_field.key} 不能为空")
            return None
        kind = setting_field.kind
        if kind == "boolean":
            if not isinstance(raw_value, bool):
                raise PluginValidationError(f"{setting_field.key} 必须是布尔值")
            value: PluginSettingValue = raw_value
        elif kind == "number":
            if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
                raise PluginValidationError(f"{setting_field.key} 必须是数值")
            numeric = float(raw_value)
            if not math.isfinite(numeric):
                raise PluginValidationError(f"{setting_field.key} 必须是有限数字")
            if setting_field.minimum is not None and numeric < setting_field.minimum:
                raise PluginValidationError(f"{setting_field.key} 不能小于 {setting_field.minimum}")
            if setting_field.maximum is not None and numeric > setting_field.maximum:
                raise PluginValidationError(f"{setting_field.key} 不能大于 {setting_field.maximum}")
            value = numeric
        else:
            if not isinstance(raw_value, str):
                raise PluginValidationError(f"{setting_field.key} 必须是字符串")
            if setting_field.required and not raw_value.strip():
                raise PluginValidationError(f"{setting_field.key} 不能为空")
            if kind == "select" and raw_value not in setting_field.choices:
                raise PluginValidationError(f"{setting_field.key} 不在允许选项中")
            value = raw_value
        return value

    @staticmethod
    def _enabled_key(plugin_id: str) -> str:
        return f"plugin.{plugin_id}.enabled"

    @staticmethod
    def _setting_key(plugin_id: str, key: str) -> str:
        if not _SETTING_KEY_RE.fullmatch(key):
            raise PluginValidationError("插件设置 key 格式无效")
        return f"plugin.{plugin_id}.setting.{key}"

    def _enabled_setting(self, plugin_id: str) -> bool:
        return get_bool(self._enabled_key(plugin_id))

    def _read_setting(
        self,
        plugin_id: str,
        key: str,
        default: PluginSettingValue,
    ) -> PluginSettingValue:
        raw = get_setting(self._setting_key(plugin_id, key), "")
        if raw == "":
            return default
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return default
        return value if isinstance(value, (str, int, float, bool)) or value is None else default

    def _write_setting(self, plugin_id: str, key: str, value: PluginSettingValue) -> None:
        set_setting(self._setting_key(plugin_id, key), json.dumps(value, ensure_ascii=False))

    def _require_record(self, plugin_id: str) -> _PluginRecord:
        record = self._records.get(plugin_id)
        if record is None:
            raise PluginNotFoundError(f"插件不存在: {plugin_id}")
        return record

    def _require_loaded(self, plugin_id: str) -> _PluginRecord:
        record = self._require_record(plugin_id)
        if not record.enabled or not record.loaded:
            raise PluginStateError("请先启用插件")
        return record

    def _serialize_plugins(self) -> list[dict[str, object]]:
        return [self._serialize_record(record) for record in self._records.values()]

    @staticmethod
    def _serialize_record(record: _PluginRecord) -> dict[str, object]:
        manifest = record.manifest
        return {
            "id": manifest.id,
            "name": manifest.name,
            "version": manifest.version,
            "api_version": manifest.api_version,
            "capabilities": list(manifest.capabilities),
            "description": manifest.description,
            "enabled": record.enabled,
            "loaded": record.loaded,
            "error": record.error,
            "has_settings": manifest.settings_page,
            "settings_page": manifest.settings_page,
            "settings_url": f"/plugins/{manifest.id}/settings" if manifest.settings_page else None,
        }


plugin_manager = PluginManager(registry=source_registry)
"""Web 应用使用的进程级插件管理器。"""
