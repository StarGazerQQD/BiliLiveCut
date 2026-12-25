# ruff: noqa: D100
from __future__ import annotations

import builtins
import importlib.util
import stat
import sys
from collections.abc import Mapping, Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from pathlib import Path
from types import CodeType, ModuleType


def redirected(path: Path) -> bool:
    """识别符号链接和 Windows 目录联接等重解析点。"""
    metadata = path.lstat()
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class _PluginLoader(SourceFileLoader):
    def __init__(self, name: str, path: Path, owner: PluginImports) -> None:
        super().__init__(name, str(path))
        self.owner = owner

    def get_code(self, fullname: str) -> CodeType:
        """直接读取本地源码，避免复用旧字节码和访问重定向的缓存目录。"""
        path = self.get_filename(fullname)
        self.owner.check(Path(path))
        return self.source_to_code(self.get_data(path), path)

    def exec_module(self, module: ModuleType) -> None:
        """仅为本插件代码提供本地包的旧式绝对导入语义。"""
        module.__dict__["__builtins__"] = {**vars(builtins), "__import__": self.owner.import_local}
        super().exec_module(module)


class PluginImports(MetaPathFinder):
    """为一个已启用的插件维护独立包，延迟导入沿用相同的路径限制。"""

    def __init__(self, name: str, root: Path) -> None:
        self.name = name
        self.root = root
        self._entries: dict[str, Path] = {}

    def check(self, path: Path) -> None:
        """拒绝任一层重定向，包括指向插件内部的链接。"""
        if not path.is_relative_to(self.root) or not path.resolve(strict=True).is_relative_to(self.root):
            raise ImportError("插件模块越出插件目录")
        current = self.root
        if redirected(current):
            raise ImportError("插件目录已重定向")
        for part in path.relative_to(self.root).parts:
            current /= part
            if part == ".." or redirected(current):
                raise ImportError("插件模块不能使用符号链接或目录联接")

    def load(self, entry: Path) -> ModuleType:
        """将入口作为包加载，不改动全局搜索目录。"""
        if self.name in sys.modules:
            raise ImportError("插件命名空间已被占用")
        self.check(entry)
        if entry.parent != self.root:
            # 子目录入口保留实际包层级，旧式绝对导入仍以插件根目录为准。
            root_spec = ModuleSpec(self.name, loader=None, is_package=True)
            root_spec.submodule_search_locations = [str(self.root)]
            sys.meta_path.insert(0, self)
            sys.modules[self.name] = importlib.util.module_from_spec(root_spec)
            package = self.name
            directory = self.root
            for part in entry.parent.relative_to(self.root).parts:
                directory /= part
                package += "." + part.replace("%", "%25").replace(".", "%2E")
                self._entries[package] = directory
            name = package
            if entry.name != "__init__.py":
                name += "." + entry.stem.replace("%", "%25").replace(".", "%2E")
                self._entries[name] = entry
            # 父包可能已重新导出入口，复用导入缓存，避免重复执行初始化。
            nested = importlib.import_module(name)
            if getattr(nested, "__file__", None) != str(entry):
                raise ImportError("插件入口与包来源不一致")
            return nested
        spec = importlib.util.spec_from_file_location(
            self.name, entry, loader=_PluginLoader(self.name, entry, self), submodule_search_locations=[str(self.root)]
        )
        if spec is None or spec.loader is None:
            raise ImportError("无法创建插件模块加载器")
        module = importlib.util.module_from_spec(spec)
        sys.meta_path.insert(0, self)
        sys.modules[self.name] = module
        spec.loader.exec_module(module)
        return module

    def close(self) -> None:
        """即使目录在运行期间被移走，也按包名卸载入口和延迟导入的子模块。"""
        if self not in sys.meta_path:
            return
        sys.meta_path.remove(self)
        for name in tuple(sys.modules):
            if name == self.name or name.startswith(self.name + "."):
                sys.modules.pop(name, None)
        importlib.invalidate_caches()

    def find_spec(
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        """只处理本插件包下的模块，逐层验证子包及其入口。"""
        if not fullname.startswith(self.name + "."):
            return None
        if not path:
            raise ImportError("插件缺少子模块搜索目录")
        for directory in path:
            self.check(Path(directory))
        entry = self._entries.get(fullname)
        if entry is not None:
            self.check(entry)
            if entry.is_dir():
                init = entry / "__init__.py"
                if not init.is_file():
                    namespace = ModuleSpec(fullname, loader=None, is_package=True)
                    namespace.submodule_search_locations = [str(entry)]
                    return namespace
                entry = init
                self.check(entry)
            return importlib.util.spec_from_file_location(fullname, entry, loader=_PluginLoader(fullname, entry, self))
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is None:
            raise ModuleNotFoundError(fullname, name=fullname)
        for directory in spec.submodule_search_locations or ():
            self.check(Path(directory))
        if spec.origin is None and spec.loader is None and spec.submodule_search_locations:
            return spec
        if not isinstance(spec.loader, SourceFileLoader) or spec.origin is None:
            raise ImportError("插件本地模块仅支持 Python 源码")
        origin = Path(spec.origin)
        self.check(origin)
        spec.loader = _PluginLoader(fullname, origin, self)
        return spec

    def import_local(
        self,
        name: str,
        globals: dict[str, object] | None = None,
        locals: Mapping[str, object] | None = None,
        fromlist: Sequence[str] = (),
        level: int = 0,
    ) -> ModuleType:
        """兼容 import utils、import utils.child 和 from utils import child。"""
        first = name.partition(".")[0]
        if not level and first and first not in sys.builtin_module_names and first not in sys.stdlib_module_names:
            if PathFinder.find_spec(first, [str(self.root)]) is not None:
                module = builtins.__import__(f"{self.name}.{name}", globals, locals, fromlist, 0)
                return module if fromlist else sys.modules[f"{self.name}.{first}"]
        return builtins.__import__(name, globals, locals, fromlist, level)
