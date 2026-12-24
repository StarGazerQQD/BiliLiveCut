# 便携版依赖精简与恢复

适用于 v0.2.0.1-Alpha 的 Windows x64 Lite 和 Full。表中版本用于追溯，重新引入时应按当时的兼容性和安全审计选择版本。升级不会主动卸载用户旧虚拟环境中的额外包。

## 哪些运行依赖已移除

| 发行包名 | 移除前的版本 | 移除依据 | 何时值得重新引入 |
| --- | --- | --- | --- |
| `orjson` | 3.13.0 | 此前已从两份运行锁移除。现有 JSON 响应路径无需该包，旧版本有安全风险 | 有明确的序列化瓶颈，候选版本通过安全检查、接口兼容测试和同输入性能对比 |
| `aiofiles` | 25.1.0 | 项目未引用，两套 Windows 运行依赖均无其他包要求它 | 业务新增明确的异步文件读写调用，或受支持的插件声明需要 |

安装包中的 Python 3.11 锁有 119 项，3.12 锁有 118 项。两份 CPU 锁按文件名与 SHA-256 合并后有 146 个 wheel。直接声明、间接依赖和不同 Python 版本专用的二进制文件均计入。维护时以当次生成的锁为准。

原 `requirements-core-py312-win-x64.lock` 仅列举版本范围，当前启动器读取两份完整运行锁。原清单中除 `aiofiles` 外的 FastAPI、Uvicorn、SQLModel、Pydantic、python-multipart、websockets、python-dotenv 和 HTTPX 仍在运行依赖中。重新加入包时只维护有效输入文件，无需重建这份旧清单。

## 哪些文件仍有其他来源

| 范围 | 本次处理 | 恢复或扩展方法 |
| --- | --- | --- |
| Full 离线依赖 | `jieba 0.42.1`、`oss2 2.19.1`、`crcmod 1.7`、`antlr4-python3-runtime 4.9.3` 各保留一份，放在启动器内。其余 142 个 wheel 放在 `vendor/wheels/` | 使用同一 Full ZIP 中的 EXE 和目录。单独部署完整 wheel 目录时，从两份锁和已校验的 `dist/bootstrap-wheels/` 准备 146 个文件 |
| Lite 冻结解释器 | FastAPI、Uvicorn、SQLModel、Starlette、Pydantic、pydantic-core、NumPy 和 tqdm 由应用或模型准备进程的 `.venv` 提供。启动器仍直接使用 SQLAlchemy | 若启动器自身新增直接调用，检查 `builders/__init__.py` 中的 `FROZEN_EXCLUDES` 和 `specs/portable_launcher.spec`，在干净环境重新构建并执行该调用 |
| Lite 构建工具和可选模块 | 排除 PIL（Pillow）、Cython、pytest 和 `_pytest`。保留编译后的加速扩展 | 开发和测试按项目依赖安装。若新增业务需要 Pillow 等，按下节维护运行锁，先明确调用发生在哪个解释器 |
| 模型准备源码 | 按 `PROVISIONER_SOURCES` 复制 18 个模块和必要配置，省去构建器等无关源码 | 在 `packaging/portable/src/blc_portable/builders/__init__.py` 补齐新模块及其导入，执行迁移目录下的真实子进程测试 |
| Full 的 Python | 暂存副本排除 CPython 安装程序、Doc、include、libs、Lib/test、Lib/turtledemo、字节码缓存以及构建机的 pipx 等额外包和命令。保留解释器、许可、venv、ensurepip 和 pip | 从相同版本的干净 CPython 准备构建输入，按需要修改 `builders/full.py` 中的 `_copy_python`，验证新建虚拟环境和离线修复。构建工具单独安装在开发环境 |
| 前端样式 | Tailwind 只扫描 `frontend/src/` 和 `frontend/index.html` | 新增外部模板时在 `frontend/src/index.css` 增加对应的 `@source`，验证生产构建 |

保留第三方 wheel 原始内容及其许可、包内测试和数据文件。直接改写会改变分发哈希。两套 Python ABI、FFmpeg 与 FFprobe、CPU 与可选 CUDA 锁分别承担不同功能。Full 默认提供 CPU 安装，完全离线使用模型仍需本地模型或独立 Engine Pack。

## Full 基础解释器中去掉的额外包

以下版本来自本次核查的 CPython 3.12.10 构建输入。它们随构建机环境进入旧包，具体版本可能随构建机变化。

| 从 `portable-python/Lib/site-packages` 排除的副本 | 处理方式 |
| --- | --- |
| `pipx 1.19.2`、`argcomplete 3.8.0`、`userpath 1.9.2` | 同时排除 `pipx.exe`、`userpath.exe`、`activate-global-python-argcomplete.exe`、`register-python-argcomplete.exe`。需要这些命令时，在独立开发环境安装对应工具 |
| `click 8.5.1`、`colorama 0.4.6`、`filelock 4.3.2`、`packaging 26.4`、`platformdirs 4.14.9` | 五个包仍由应用运行锁安装进 `.venv`，无需额外补装 |

## 重新加入运行依赖

当前开发环境已移除 Pillow 13.0.0。单张封面诊断和评测色卡使用项目已有的 FFmpeg 与 ffprobe。色卡仍为 128×128 RGB 图片，PNG 编码字节可能改变，重新进行云端对照时请使用新评测记录，保留旧记录。若后续需要 Pillow，请先核查安全公告和实际用途。

`python scripts/audit_portable_runtime_locks.py` 默认依次检查两份 Windows CPU 锁、四份 CUDA 锁及 Docker 的 CPU 和系统锁。公告查询仅对 torch 和 torchaudio 的 `+cpu`、`+cu126`、`+cu130` 使用公开版本号。安装仍校验原始 wheel 与摘要。未知后缀、同包多版本或报告缺项都会使检查失败。

1. 确认真实调用方和导入名。若源码、Docker 或插件也依赖该包，同步维护对应的 `pyproject.toml` 依赖组或插件声明。项目使用 uv 管理的依赖发生变化时执行 `uv lock`。
2. 在 `packaging/portable/locks/requirements-runtime.in` 添加经核查的精确版本。仅在缺少合适的官方 wheel 时，维护 `bootstrap-wheels.json` 中的源码和构建摘要。禁止直接改写生成锁或在用户的 `.venv` 中手工补装。
3. 在仓库根目录、按[Portable 构建](../../packaging/portable/README.md)准备的环境运行以下命令。新包尚未列入旧锁时，生成器的 `--upgrade-package` 不适用。

```powershell
python scripts/generate_portable_runtime_locks.py
python scripts/audit_portable_runtime_locks.py
python scripts/build_portable_runtime_wheels.py --output-dir packaging/portable/dist/bootstrap-wheels
```

4. 逐项审查 `requirements-runtime-py311-win-x64.lock` 和 `requirements-runtime-py312-win-x64.lock` 的版本、来源和哈希变化，核查是否多带入无关包。在 `packaging/portable/tests/test_runtime_locks.py` 按新依赖关系更新数量及移除项断言，补上新增依赖的版本与真实功能测试。安全审计通过后再用于发行。
5. 按发布工作流为 Python 3.11、3.12 分别执行带 `--require-hashes` 的下载，将两套完整输入放入构建机的 `vendor/wheels/`。重新生成 Payload、Lite 和 Full，核对 EXE、清单、两套锁和 ZIP。Full 构建会拒绝缺少、多余、摘要错误或与 Lite 不匹配的输入。引导 wheel 仅在写入最终 ZIP 时去重。
6. 在空目录分别验证 Lite 在线安装、Full 断网安装、旧版本升级及离线修复。检查 `pip check`、实际导入、启动器 `--verify-runtime`、模型准备和新功能。若恢复 JSON 加速，还需比较中文、时间、空值、非有限浮点、整数边界和错误响应，确认现有接口契约一致。

## 测试维护

打包验证覆盖两套 ABI、引导包复用、旧版完整 wheel 目录、构建输入损坏和可复现归档。重试测试会重新读取已保存的任务，数据库测试检查异常回滚。参数化用例仍逐条执行。CI 的 Windows、Linux、macOS 专项测试分别记录覆盖率，后续应用测试只复用同一作业中匹配的平台数据。直接执行 `python scripts/run_coverage.py` 默认运行全部应用测试。
