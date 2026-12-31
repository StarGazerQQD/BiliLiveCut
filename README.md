# BiliLiveCut — AI 直播实时切片系统

[![CI](https://github.com/StarGazerQQD/BiliLiveCut/actions/workflows/ci.yml/badge.svg)](https://github.com/StarGazerQQD/BiliLiveCut/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/StarGazerQQD/BiliLiveCut?include_prereleases&sort=semver)](https://github.com/StarGazerQQD/BiliLiveCut/releases)
[![License](https://img.shields.io/github/license/StarGazerQQD/BiliLiveCut)](LICENSE)
[![Docs](https://img.shields.io/badge/docs-online-00AEEC?logo=readthedocs&logoColor=white)](https://stargazerqqd.github.io/BiliLiveCut/)

**源码版本 `v0.2.1.1-Alpha`** · [更新记录](CHANGELOG.md) · [已发布安装包](https://github.com/StarGazerQQD/BiliLiveCut/releases)

面向 Bilibili 直播的自动切片工具：**录制 → 转写 → 识别高光 → 人工审核 → 生成切片与文案 → 可选上传**。通过 Web 控制台管理直播间、录制场次、转写、候选和成品。

## v0.2.1.1-Alpha 更新要点

本分支的包版本为 `0.2.1.1-alpha`，详见[本版完整更新记录](CHANGELOG.md#v0211-alpha)。未打标签的构建显示 `dev` 和提交号。可下载的安装包以 Releases 页面为准。

- **便携版启动**显示依赖安装耗时和超时上限。数据库升级持续推进时，启动器会继续等待。升级前请先停机并备份。
- **本地与远程模型**可分别使用直连和代理。默认 `auto` 让本机回环地址直连，远程请求优先使用代理环境变量，再读取系统静态代理。局域网主机见[模型网络设置](docs/guide/configuration.md#模型连接与业务路由)。
- **录制与导入**修正重连尾片时间重叠。命令行停止后会处理尾片及待写弹幕，录播导入分批写入弹幕。
- **审片与投稿**修复队列未刷新、跨分辨率剪辑和竖屏字幕问题。上传结果不明确时请先[核对平台收稿状态](docs/features/publishing.md)，避免重复投稿。
- **单场录制**使用 `--no-pipeline` 后，即使服务重启也不会自动补做分析。启用流水线时，命令行会等待本场自动投稿，遇到需要人工确认的步骤即可退出。
- **原生加速**使用第 5 版业务接口，覆盖弹幕解码、字幕导入、完整词筛选、Nano 分句、语音分桶和离线区间匹配。从源码更新时请重新构建扩展，详见[原生加速与复测](docs/reference/native-acceleration.md)。
- **[录播导入](docs/features/recording-import.md)** 支持多 P 自然排序、按需合场、付费事件、视频续传和本机同盘 `import-inbox` 硬链接。
- **[歌回与跨场次剪辑](docs/features/review-render.md)** 支持按曲导出 MP4、FLAC 和歌单。同一房间可整理跨场次编年史，导出剪映草稿、FCPXML 或 EDL。
- **[转写与画面](docs/features/asr.md)** 可选装中文 CTC 补齐字时间，使用 CAM++ 匹配房间参考声纹。本地视觉信号和发送四帧故事板分别授权。
- **整场总结**默认一次提交完整转写原文，初稿按原文核验。开启长场次分章后，原文跨度超过六小时或容量不足时，先逐小时核验再生成总纲。时间线支持导出章节时间轴。分章会增加模型请求，请先核对[请求预算](docs/development/model-execution.md)。
- **[工作台](docs/features/workspace.md)** 可从公开热门和 RSS 采集网感素材，无需调用模型。在评测实验室比较规则或模型，审片偏好只生成调参建议。
- **[快报与投稿](docs/features/publishing.md)** 支持直播高能快报、管理员确认闪切投稿和按平台核验预约回执。竖屏可选 9:16 双区布局或动态模糊背景，支持逐词高亮和峰值封面。
- **[模型欠费处理](docs/features/troubleshooting.md)** 收到 HTTP 402 后暂停对应连接，独立备用连接仍可用。充值后在模型设置中恢复，原任务的期限和已用次数保持不变。
- **知识库与跨场次检索**默认使用原词和别名。选装本地中文 BGE 后，后台建立向量索引，翻页可复用排序。撤回和权限变更会使旧结果失效。详见[使用与停用](docs/features/workspace.md#知识库)和[百万条合成库评测](docs/features/hybrid-benchmark.md)。

### [v0.2.1-Alpha 更新回顾](CHANGELOG.md#v021-alpha)

- **多房间录制**复用各房间的关键词和梗词表。监听开播、下播时先筛选相关消息，互动索引保留跨批次的重复收件次数和内容冲突。
- **转写与高光分析**按块处理 PCM 和 Silero VAD，复用词级时间索引。热点分桶、主题聚类、弹幕统计和 ASS 字幕增加原生计算路径。
- **导入、审片与导出**分批处理本地弹幕及审片密度。Shotcut 工程分批写入标记，随工程提供两条可编辑的 SRT 和时间线 JSON。

从源码升级时，请按[原生加速说明](docs/reference/native-acceleration.md)重新构建第 3 版业务接口，在「运行状态」确认实际后端。查看[复测方法和性能边界](docs/reference/native-acceleration.md#性能复测)。

### [v0.2.0.4-Alpha 更新回顾](docs/changelog/CHANGELOG_PRE_0.2.0.md#v0204-alpha)

- 在控制台搜索录制预约和设置子页，从首页直接进入对应作业。插件扫描失败会显示目录和原因。
- 通知设置冲突时保留草稿。可逐项清空可选密钥、管理全局高光词和房间学习的别名。
- 场次页新增成片版本，知识库可重建全文索引。运行状态页展示耗时历史和原生加速状态。详见[控制台常用入口](#web-控制台常用入口)。
- 录制和中断恢复共用分段清单的时间偏移，连续分段可以跨段剪辑。裁掉首尾静音时，画面、声音和字幕使用相同边界。
- 清理原片时保护叙事草稿、人工保留和待重新渲染的素材。录播导入的残留上传副本按[原片保留期及任务状态](docs/features/recording-import.md#上传恢复与存储)回收，保留正式分段、数据库记录和用户原文件。
- 投稿结果未知时，请先在平台查证。确定未收稿后，管理员可在「上传与发布」选择「确认平台未收稿」，再决定是否重试。详见[投稿核对说明](docs/features/publishing.md)。
- 数据库仍使用 Schema 7，模型包格式仍为 Schema 5。升级前请[停机备份](#使用与升级注意事项)。原生扩展业务接口已升至第 2 版，旧源码环境请[重新构建原生扩展](docs/reference/native-acceleration.md)。

### [v0.2.0.3-Alpha 更新回顾](docs/changelog/CHANGELOG_PRE_0.2.0.md#v0203-alpha)

- **升级前请停止服务并独立备份运行目录。** 数据库格式已升至 Schema 7。符合条件的 Schema 6 本地库首次启动时会自动生成快照并就地升级，请先在副本上验证。
- 升级前会核对旧库的表结构、约束和外键引用。修复转写全文检索的场次归属和知识库正文索引，保留缺少房间关联的场次。
- 性能设置只保存改动的字段。配置发生冲突时，页面会保留草稿并重新读取最新设置。请先核对草稿，再点“放弃未保存修改”，按最新设置重新编辑。
- 本地转写通过内存传递音频，每次接收任务时读取当前性能配额与录制状态。
- 整场总结一次提交完整转写原文，初稿仍按原文核验。容量不足时会在发送前提示并保留原文。请选用能容纳整场原文的模型或路由，详见[模型执行说明](docs/development/model-execution.md)。
- 后台作业区分已受理和执行结果。状态查询失败时，可点击“重新读取状态”查看原作业。重复渲染相同边界会返回正在处理的版本。若候选已变更，请刷新并重新审核。
- 跨段剪辑保留有声片段，只为缺少音轨的片段补静音。剪辑时自动评分选取封面，多版本导出按输出路数使用硬件编码配额。
- Windows x64 便携版的 Python 3.11 和 3.12 共用一份 Rust 扩展。源码升级后请按[原生加速说明](docs/reference/native-acceleration.md)重新构建扩展。
- 投稿转入后台处理。修正配置后可以手动重试已明确失败的上传。若平台未返回明确结果，请先在投稿平台核实，确认已投稿后使用“已手动投稿”，避免重复上传。
- 远程转写配置失效时，其他任务仍可继续调度。请检查转写路由，修正配置后再重试受影响的转写任务。
- 清理候选时可以一并移除关联的审核事件。正在审片、处理中或已有成品的候选仍会受到保护。
- 标题卡支持无音轨和奇数画幅素材。合集可自动填入章节标题。审片波形跟随当前播放文件，点击跳转时会计入片头和片尾的时长。
- 数字设置会检查空值和整数，插件可选数值可以清空。便携版从启动命令所在目录解析相对模型包路径。
- 提前清理原片前会核对成片摘要、视频时长和实际选用的原片。断流重连造成多份录像时间重叠时，未用于剪辑的原片仍按保留期限管理。
- 校正转写时，正文和重分析登记一起保存。网感采集会区分模型请求失败与成功返回空列表。手动投稿确认后，可在上传列表核对填写的稿件号。

### [v0.2.0.2-Alpha 更新回顾](docs/changelog/CHANGELOG_PRE_0.2.0.md#v0202-alpha)

- 录制页按数据库中的房间编号停止录制。房间页可继续录制，预约页可切换启用状态，录播导入页可重试失败或取消的预处理。知识库支持直接访问和刷新。
- 批量发布按候选关联查找唯一成品。删除仍被引用的候选时会说明原因，批次中的其他候选可继续处理。正在渲染、发布或已经发布的内容受到撤销保护。
- 弹幕收尾失败时保留视频录制结果。长音频和弹幕按批次读取，整场高光总结默认使用整场原文单次生成。
- 取消模型任务时，已收到完整响应的请求仍记录服务商返回的用量。已取消的正文不会被采用。
- 审片预览和波形生成失败时仅提示出错环节。插件扫描和启停错误不再向页面返回内部异常详情，见[安全修复记录](docs/changelog/CHANGELOG_PRE_0.2.0.md#安全修复)。
- 合集插入章节卡时保留正片声音。片头和片尾可单独使用，标题卡按各成片的实际分辨率绘制。每次最多导入 256 条 ASS 样式，超过时请拆分导入。
- 片头日期取自候选片段的录制时刻，取消默认片头模板后新剪辑不再添加标题卡。启用字幕时，默认字幕模板的字体、颜色、位置等样式会烧录到画面。叙事剪辑的预览和 Shotcut 导出按同一套字数和停顿规则合并词级字幕，每个选区独立断句。
- Windows 便携版构建会校验指定版本的 FFmpeg。安装模型或运行时遇到文件占用时保留可恢复的旧文件。开发用 `blc db-reset` 会备份并重建数据库，执行前须停止服务并独立备份数据。正常升级无需执行此命令。

审片分页、模型草稿和便携版依赖变化见 [v0.2.0.1-Alpha 更新日志](docs/changelog/CHANGELOG_PRE_0.2.0.md#v0201-alpha)。其他版本可在[历史版本索引](docs/changelog/CHANGELOG_INDEX.md)中查找。

## 核心功能

- **开播自动录制与分析**：按直播间开启自动化或预约录制，运行期间同步直播间标题。
  - 预约遵守人工暂停和错误保护，确认开播后才启动，服务关闭时保留尚未触发的预约。
  - 手动、预约和自动录制都遵守单场时长上限，重连不会重新计时。达到上限后，开启自动录制的房间会等到确认下播再监听下一场。
- **语音处理**：默认使用 Fun-ASR-Nano 与独立 Silero VAD。可选 Qwen3-ASR-0.6B 作为主引擎，或添加 SenseVoice 辅助事件。另可显式选择 OpenAI 兼容远程转写。
  - [选装中文音字对齐](docs/features/asr.md#可选中文音字对齐)可为缺少词时间的转写和人工校正补齐字幕位置。默认关闭，已有 Engine Pack 无需更换。
- **已有录播分析**支持分片续传和本机同盘硬链接。可将多段视频按文件名自然排序合为一场，配对录播姬 XML、自有 JSONL、普通 JSON、SRT 或 ASS，并在转写后按配置提交 LLM 分析。详见[录播导入](docs/features/recording-import.md)。
- **弹幕烧录**：独立于 ASR 字幕，支持滚动、顶部与下方样式及字号、颜色、不透明度和密度设置，按场次时间轴用于主片和派生版本。
- **场次高光时间线**：融合弹幕、音频、语音与趋势信号识别事件，支持跨连续分段的动态剪辑边界。
- **证据与编辑判断**：分别展示内容解释、推荐/拒绝/待复核和技术分数；管理员可预览并重评已有对象，保留人工操作。支持只读导出与独立标注评估，详见[评估流程](docs/development/editorial-evaluation.md)。
- **模型输出复核**。在事件解释、事实核验、编辑复核、分段或整场总结中展开“校验问题”，可查看受影响的引文、段落和重试状态。重新生成后可以分别打开采用版本和本次草稿，未生成正文时会显示原因。
- **审核与出片**：支持人工修订、多人审核、字幕、封面和后台渲染，并保存任务状态。
- **统一设置与扩展**：Web 设置中心管理业务配置，支持房间级开关、模型共享连接、独立业务路由和插件；配置按即时读取、安全边界或重启生效。
- **直播源插件**支持接入其他平台，共用监控、录制和分析流程。平台取流由插件提供，弹幕能力可选。安装 wheel 后，可在 Python 环境的 `share/bili-live-cut/plugin/README.md` 查看示例和本地文档链接。

### Web 控制台常用入口

- 用 `Ctrl+K` 或 `⌘K` 搜索录制预约、设置子页和媒体库重建。直播间与录制状态页也能进入录制预约。概览和重新分析中的后台作业链接直接打开任务队列的「后台作业」页签。
- 在直播间设置中编辑标题和主播名称，平台资料刷新后可能更新这两项。房间词典可查看从字幕学习的别名，纠正误学时也请核对别名映射及热词。在「房间自动化与启动」中选择直播间查看阈值学习记录。
- 「设置中心 → 高光识别」可以逐行编辑全局关键词和调整八项评分权重。全局词表默认来自 `config/keywords.zh.txt`，环境变量 `HIGHLIGHT_KEYWORDS` 可用 JSON 数组指定部署默认值。网页保存后对新任务生效，清空不会影响房间附加词。选择「恢复部署默认」并保存即可取消覆盖。
- 通知凭据和插件密码留空保留原值。清空需点击「清空密钥」并保存，必填插件密码不能清空。通知配置发生冲突时，先读取最新配置并核对保留的草稿，再决定是否保存。
- 展开场次时间线里的「成片版本」查看每个高光事件的渲染记录。管理员可在审片详情确认删除未被占用的候选。知识库可从现有修订重建全文索引。
- 「运行状态」展示最近 60 次定时采样和实际加速后端。平均耗时按本进程各项最近 100 个样本分别计算，涵盖成功返回的转写执行（包括窗口）、成片渲染、成功上传和显式获取数据库写锁的等待。累计录制小时按新登记的录制分段计算，包含恢复时补登的尾片。便携版下载镜像须在运行启动器前设置 `HF_ENDPOINT`，网页仅显示当前服务进程是否收到该变量。

## 快速开始

### Windows Portable

需要 NVIDIA GPU 转写时，先按 [CUDA 安装与实际设备确认](https://stargazerqqd.github.io/BiliLiveCut/features/asr.html#cuda-安装与实际设备确认)安装匹配的运行时，再选择 ASR 设备；只修改 `.env` 为 `cuda` 不会安装 CUDA 版 PyTorch。

1. 从 [Releases](https://github.com/StarGazerQQD/BiliLiveCut/releases) 下载 Portable **Full** 或 **Lite**。Full 自带 Python、依赖和 FFmpeg；Lite 需要准备 Python 3.11/3.12、FFmpeg，并在首次安装时下载依赖。
2. 按 [Portable 小白使用说明](https://stargazerqqd.github.io/BiliLiveCut/guide/portable.html) 完成启动和模型准备。两种发行包均不含 ASR 模型，可在线下载，或使用单独的 Engine Pack。
3. 在 Web 控制台添加已获授权的直播间，开始录制；需要无人值守时开启“开播后自动录制并分析”。

首次安装默认准备 Fun-ASR-Nano-2512 和 Silero VAD。Qwen3-ASR-0.6B 与 SenseVoice-Small 按需补装。离线部署可自行构建完整 Engine Pack，文件大小和校验值以该次构建的清单为准。[Portable 构建与导入说明](packaging/portable/README.md)

### 源码运行

准备 FFmpeg 和 Node.js 24，在已下载的项目根目录选择一种 Python 安装方式。统一 Rust 原生加速扩展需要 Rust 工具链与 C 编译器（无编译环境时可回退纯 Python 实现），准备方法见[开发说明](https://stargazerqqd.github.io/BiliLiveCut/development/environment.html#原生扩展构建与安装排错)。

使用 [uv](https://docs.astral.sh/uv/getting-started/installation/)（默认 Python 3.12），以下 PowerShell 命令安装运行依赖和全部 ASR、LLM 后端：

```powershell
uv sync --locked --no-dev --extra web --extra asr-all --extra llm
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
uv run --locked --no-dev --extra web --extra asr-all --extra llm blc init
npm --prefix frontend ci
npm --prefix frontend run build
uv run --no-sync blc start
```

仅录制和使用 Web 后台时可以省略 `--extra asr-all --extra llm`，后续 `uv run` 也使用同样的 extras。

开发环境使用 `uv sync --locked`，详见[开发说明](https://stargazerqqd.github.io/BiliLiveCut/development/environment.html)。修改 Rust 源码后，可在项目根目录运行 `cargo fmt --manifest-path tools/native/rust/Cargo.toml --check` 检查格式，再按[原生加速说明](docs/reference/native-acceleration.md)重新构建和验证扩展。

使用传统 venv + pip（Python 3.11/3.12），安装方式继续保留：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[web,asr-all,llm]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
blc init
npm --prefix frontend ci
npm --prefix frontend run build
blc start
```

默认访问 `http://127.0.0.1:8000`。Click 命令入口为 `blc`；`start` 启动独立静态前端与 FastAPI API 两个进程，只运行后端 API 使用 `blc backend`，只运行已构建的前端使用 `blc frontend --backend http://127.0.0.1:8000`（默认前端端口 8080）。前端开发和热更新见 [Web 页面开发](https://stargazerqqd.github.io/BiliLiveCut/development/frontend.html)。直播间、录制与大部分业务配置都可在 Web 页面管理；安装镜像、CLI 录制和排错见[使用指南](https://stargazerqqd.github.io/BiliLiveCut/features/)。Docker 部署见 [Docker 说明](https://stargazerqqd.github.io/BiliLiveCut/guide/docker.html)。

## 使用与升级注意事项

- **升级前停止服务，独立备份数据库和媒体目录，先在副本上验证。** 符合条件的 Schema 6 本地库会先生成快照，再就地升级。复用 Schema 7 时检查模型指纹、实际结构、约束和完整性，保留创建来源。
- 旧库首次补建全文索引映射表或合并重复网感条目前会自动备份。相同 `content_hash` 的条目保留最小编号和最新非空正文，累计出现次数，保留最高热度、全部标签及关键词。快照包含原文和配置，请妥善保管。降级请使用升级前备份，详见[数据库格式及回退说明](docs/development/architecture.md#数据库格式与应用版本)。
- 配置按当前 `.env.example` 核查，运行时由新版本重新准备。模型内容可独立复用，支持 schema 5 Engine Pack 及 schema 7 安装清单。发行版本或源码提交不同仅提示来源差异，仍须通过当前模型仓库、revision、格式和文件完整性检查。不支持的模型清单格式不会自动升级。
- 自动开播检测需要服务持续运行；程序退出或系统休眠期间不会检测。
- 本地模型处理需要相应计算资源；录直播、采集弹幕、远程转写及调用远程大模型需要联网。大模型与自动上传均可按需启用。
- Web 业务设置持久化保存，具体生效时间可在设置中心查看。数据库、存储路径和登录身份等启动配置仍通过环境配置管理；源码/Portable 远程部署必须设置 `ADMIN_PASSWORD`；Docker 可通过一次性初始化码在网页设置管理员密码。
- 仅录制你拥有授权的内容，遵守平台条款。默认手动上传模式只生成待上传材料；启用自动投稿前需配置上传工具和对应开关。

## 文档

按任务浏览[文档导览](https://stargazerqqd.github.io/BiliLiveCut/guide/)；新用户先看[安装方式](https://stargazerqqd.github.io/BiliLiveCut/guide/installation.html)。文档站的本地预览与 GitHub Pages 配置见[维护说明](https://stargazerqqd.github.io/BiliLiveCut/development/documentation.html)。

| 需要了解 | 入口 |
| --- | --- |
| 下载、首次启动与第一次录制 | [Portable 小白使用说明](https://stargazerqqd.github.io/BiliLiveCut/guide/portable.html) |
| CLI、转写、审核、上传与排错 | [使用指南](https://stargazerqqd.github.io/BiliLiveCut/features/) |
| 已有视频、弹幕导入与智能分析 | [录播导入](https://stargazerqqd.github.io/BiliLiveCut/features/imports.html) |
| Web 设置、环境变量与生效边界 | [配置参考](https://stargazerqqd.github.io/BiliLiveCut/guide/configuration.html) |
| 高光事件、评分与剪辑边界 | [热点检测器](https://stargazerqqd.github.io/BiliLiveCut/reference/hotspot-detector.html) |
| 开发、测试与发行维护 | [开发环境、CI 验收与发布检查](https://stargazerqqd.github.io/BiliLiveCut/development/environment.html) |
| 插件接口与示例 | [插件开发](https://stargazerqqd.github.io/BiliLiveCut/development/plugins.html) |
| 直播源契约、平台身份及房间登记 | [直播源插件](https://stargazerqqd.github.io/BiliLiveCut/development/live-sources.html) |
| 全部指南与版本历史 | [文档索引](https://stargazerqqd.github.io/BiliLiveCut/guide/) · [CHANGELOG](https://stargazerqqd.github.io/BiliLiveCut/releases/current.html) |

## 鸣谢

感谢每一位提供反馈、报告问题及支持本项目的朋友。

- GitHub：[shuangyiliu211126com](https://github.com/shuangyiliu211126com)（[#61](https://github.com/StarGazerQQD/BiliLiveCut/issues/61)、[#62](https://github.com/StarGazerQQD/BiliLiveCut/issues/62)）
- GitHub：[xiu1zi3](https://github.com/xiu1zi3)（[#60](https://github.com/StarGazerQQD/BiliLiveCut/issues/60)）
- GitHub：[BEIJUUUUU](https://github.com/BEIJUUUUU)（[#68 定位反馈](https://github.com/StarGazerQQD/BiliLiveCut/issues/68#issuecomment-6108960218)，提供镜像重定向和 SDK 兼容性复现）
- GitHub：[GEYUANwuqi](https://github.com/GEYUANwuqi)（[PR #73](https://github.com/StarGazerQQD/BiliLiveCut/pull/73)，贡献 uv 支持、pre-commit 钩子及 [Docker 部署修复](https://github.com/StarGazerQQD/BiliLiveCut/pull/78)）
- GitHub：[Aethey](https://github.com/Aethey)（[#85](https://github.com/StarGazerQQD/BiliLiveCut/issues/85)，反馈直播线路连接及重连问题）

- GitHub：[qiu9011](https://github.com/qiu9011)（[#88](https://github.com/StarGazerQQD/BiliLiveCut/issues/88)，反馈直播间删除入口）

- Bilibili：[大口径喷子](https://space.bilibili.com/13886027)
- Bilibili：[口米_K-Mi](https://space.bilibili.com/493488643)
- Bilibili：[_铃子](https://space.bilibili.com/95763745)
- Bilibili：[爱莉希雅office](https://space.bilibili.com/11241685)
- Bilibili：[七圣小伞](https://space.bilibili.com/330443150)
- Bilibili：[溯园](https://space.bilibili.com/22335588)
- Bilibili：[桜墨Moku](https://space.bilibili.com/6432607)
- Bilibili：[TDD-怡汁汽水糖](https://space.bilibili.com/1137908003)
- Bilibili：[伯丶牙](https://space.bilibili.com/21959755)
- Bilibili：[白露秋禾](https://space.bilibili.com/1545202254)

## 许可证

BiliLiveCut 项目代码采用 [MIT License](LICENSE)，Copyright (c) 2026 StarGazerQQD。第三方模型及组件适用各自的许可证；项目的 MIT License 不改变任何第三方条款。详见[第三方模型声明](https://stargazerqqd.github.io/BiliLiveCut/releases/licenses.html)。
