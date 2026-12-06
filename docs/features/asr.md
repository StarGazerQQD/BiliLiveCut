# 语音转写与模型

“实时转写”先按场次展示，每页 12 场；进入后每页展示 30 条转写。搜索覆盖完整历史的有效正文（已成功整理时使用整理正文），筛选后再分页。没有完整场次关联的历史条目保留在“未关联场次”。

转写卡片编号使用原始分段的场次内序号加一，每场从 1 开始；保留历史空号，分页和搜索不会重新编号。校正、重新转写、播放和下载继续使用稳定的数据库 ID。下载文件名包含场次、分段序号和原始分段 ID。

## ASR 流水线

在完整转写卡片展开「来源与版本」，可以核对原片、主播、转写修订和分段摘要引用的原文。选择「按当时信息回放」并指定时间，只显示当时已有的记录。「用后来纠正的原文复盘」保留当时保存的摘要，可与后来修订的字幕逐段比较。旧转写缺少可靠的修改时间时，历史视图保留未知状态。

人工校正时可填写同场醒目留言的编号。启用房间词典学习后，后续转写使用该热词时也会记录原始留言来源。同一条留言被字幕、历史原文和摘要记忆多次引用时，在同一视图只计一次。已知原件缺失时仍可查看保存的字幕，原片归属冲突时可在卡片上看到提示。

默认本地转写使用 Fun-ASR-Nano-2512 和独立的 Silero VAD。源码安装执行 `uv sync --extra asr-funasr`；选择 Qwen3-ASR-0.6B 时使用 `--extra asr-qwen`，同时需要两种主引擎时使用 `--extra asr-all`。SenseVoiceSmall 与 Nano 共用 FunASR，权重单独选装。

```powershell
# 对已录制的片段
blc process <segment_id>
blc list-candidates       # 查看高光候选

# 边录边分析（显式覆盖全局默认值）
blc record <db_id> --pipeline
```

`RECORDING_PIPELINE_ENABLED=true` 时，Web 手动开始/恢复、预约、崩溃恢复以及未显式传参的 CLI 录制都会启用实时转写与高光分析。可在控制台“设置中心 → 全部参数 → 录制与自动化”覆盖该默认值；CLI 可用 `--pipeline` 或 `--no-pipeline` 对单次录制覆盖。`TRANSCRIPT_LLM_REFINE_ENABLED=true` 时，每个切片完成 ASR 后还会调用已配置的大模型补全标点、整理正文并生成片段概括；调用失败时保留原始 ASR，不阻断流水线。录制流水线开关从下一次开始或恢复录制生效，转写整理开关从下一次转写任务生效。

在设置中心选择主引擎。Nano 可提供与识别正文对应的词级时间戳；Qwen 返回语言和片段区间。选择 `openai_compatible` 会把音频发往配置的服务。识别失败保留实际错误，热点窗口与完整分段分别记录结果。

```env
ASR_PRIMARY=funasr_nano
ASR_VAD_ENABLED=true
ASR_VAD_MAX_SEGMENT_S=30
ASR_SENSEVOICE=false
ASR_TASK_MAX_CONCURRENCY=1
```

### 录制期间的后台资源

Web 设置中心的全部参数和环境变量均可调整以下配额。调度器在领取分段任务之前检查配额，正在录制的场次优先于历史场次。同一组同一阶段内，优先级相同时先处理创建时间较早的任务。录制期间为录制预留一个 CPU 槽位。只配置一个 CPU 槽位时，后台转写、分析和渲染等待录制结束。正在录制的场次所用原片或弹幕磁盘空间偏低、目录无法访问时，这三类任务也会等到磁盘恢复后继续。

| 设置 | 默认值 | 用途 |
| --- | ---: | --- |
| `WORKER_CPU_SLOTS` | 2 | 分段转写、分析与渲染共享的 CPU 任务槽位 |
| `WORKER_GPU_SLOTS` | 1 | CUDA 转写和硬件视频编码共享的 GPU 任务槽位 |
| `WORKER_MEMORY_BUDGET_MB` | 12288 | 同时运行的后台分段任务的估算内存总额，单位 MiB |
| `WORKER_VRAM_BUDGET_MB` | 4096 | 同时运行的后台分段任务的估算显存总额，单位 MiB |

一次本地转写预留 1 个 CPU 槽位和 5632 MiB 内存。主模型或已启用的辅助模型使用 CUDA 时，还要预留 1 个 GPU 槽位和 4096 MiB 显存。远程转写只为本地处理预留 1 个 CPU 槽位和 200 MiB 内存。任一项配额不足，分段都会留在队列，等到额度充足后再启动。

配额按服务进程核算。降低上限后，正在运行的任务按原配置收尾，模型池在后续空闲检查中卸载超出新上限的空闲实例。配额余量表示还可接纳多少估算负载，进程内存和整卡显存峰值需要分别采样。场次的存储位置记录损坏时，监控数据给出对应的场次编号，分段处理等待位置恢复。云端语义调用沿用独立的 `LLM_DAILY_BUDGET`。

分段领取日志中的 `queue_wait_s` 记录本次进入队列至领取的秒数，旧任务缺少起点时显示未知。监控页的 ASR 指标按秒分别统计进程池等待、本地模型生成和远程音频请求。读取已保存的转写断点不会增加模型生成次数。

### 转写结果与热点分析

Silero 随基础依赖提供。它在 CPU 上检测人声区间；关闭检测会识别完整音频，模型空输出将记为识别失败。SenseVoice 启用后会单独记录辅助事件或辅助模型缺失的原因。升级前已选择 Whisper 或 Paraformer 的用户，请在设置页重新选择主引擎。历史转写保留原引擎、回退原因及时间信息。

`ASR_TASK_MAX_CONCURRENCY` 控制任务级并行，`ASR_PRIMARY_MAX_CONCURRENCY` 等变量控制对应模型角色的同时推理数。模型池按实际模型身份复用空闲实例，同一实例的推理互斥；提高并发可能加载更多模型并增加显存占用。设备和模型选择在下一任务生效，活动任务保留原快照；并发与常驻策略在后续检查生效，空闲卸载不会中断推理。

转写整理和高光复核默认业务预算均为 `1048576` token，可分别在 `128-2097152` 和 `512-2097152` 范围内设置。实际请求取业务预算、路由手动限制、已核实型号输出上限与剩余上下文的较小值；不会给小容量型号发送统一的大额度。未知输出能力的路由留空沿用 `65536`，可按实际服务文档手动提高。已保存的设置不自动覆盖，实际用量以服务返回值为准。详见[模型容量目录](../reference/llm-capacity.md)。

实时转写页先选择分页场次卡片，再分页查看该场转写；旧场次不会因为新增记录超过固定条数而消失。“重新识别”会删除当前场次可重建的自动分析结果后重新排队；若存在正在运行的任务，服务端会拒绝并说明原因。每条转写还会显示源 TS 文件名；需要直接进入 NLE 剪辑时使用“无损导出 MP4”，应用会保留原始编码并把首个有效视频帧校准到 `0s`，避免普通 TS→MP4 重封装因 AAC 预滚产生首帧黑画面。

**工作原理与成本控制**：先用零成本规则特征（音量峰值、关键词、语速突增、音频特征、弹幕热度）算出 `rule_score`；只有超过初筛阈值才调用大模型复核。新直播间默认初筛/候选/人工审核阈值为 `0.28/0.38/0.32`，自动批准/发布阈值为 `0.72/0.80`，也可通过设置中心的全局阈值调整新房间默认，`.env` 同名参数仍提供部署默认；房间级值可在“直播间”及“房间自动化与端口”中调整。Web「设置中心 → 大模型服务商」没有启用服务商时自动走**纯规则模式**，完全可用、零费用。

Event-first 热点层会先按 10 秒信号桶、90 秒直播自身滚动基线和 20 秒检测 tick 生成 `provisional HotspotEvent`。弹幕、音频、SenseVoice、可选 ASR 与缓存趋势按可用证据动态归一化，因此尚无 ASR 不会把热点分数拉成零。热点峰值会反向生成默认前 35 秒、后 55 秒的高优先级局部 ASR；完成后仍保留后台完整 ASR，用于历史、搜索、字幕与整场总结。相邻检测结果会在录制连续且语义或信号连续时跨原始分段归并，稳定结束后进入 `confirmed`；代表弹幕会同时保留高频反应和信息量较高的上下文，不再让多条 `???/666` 挤掉事件内容。EventEnricher 仅根据带 ID 的事件证据束生成结构化标题、摘要和类别；未知引用、证据外实体/数字、无归因的弹幕猜测及陈旧结果都会被拒绝并降级为保守说明。随后 ClipScorer 按完整事件的多信号、证据质量和录制连续性计算成片价值；只有达到房间阈值才关联既有候选审核链，动态边界也始终限制在同一连续录像块内，不会跨断流缺口。详细参数、生命周期、评分和证据字段见 [热点检测器说明](../reference/hotspot-detector.md)。

LLM 使用 OpenAI 兼容协议，在设置中心维护共享连接和按业务划分的有序路由；转写整理、高光分析、热点、总结和文案可以独立选择模型。具体模型和接口能力以所配置的服务为准。

## CUDA 安装与实际设备确认

`ASR_*_DEVICE=cuda` 只选择设备，不会把 CPU 版 PyTorch 变成 CUDA 版。Windows 默认依赖和 Portable Full 的随附 wheelhouse 使用 CPU 包；`torch.__version__` 带 `+cpu` 或 `torch.version.cuda is None` 表示当前 Torch 没有 CUDA 支持。NVIDIA 显卡和 `nvidia-smi` 可用也不能替代这项检查。

Portable 用户先停止服务，在程序目录执行以下命令之一。安装器只改变依赖运行时，成功后保存到 `config/torch-runtime.json` 并退出；再次启动会保留选择，不会被 CPU 基础锁覆盖。支持的配套 CUDA wheel 来自 [PyTorch 官方索引](https://download.pytorch.org/whl/torch/)，全部固定 URL、版本、Python ABI 和 SHA-256。

```powershell
# 按显卡和驱动对 PyTorch 官方发行的支持选择一种；不是本机 nvcc 的版本开关。
.\BiliLiveCut-Portable.exe --torch-runtime cu126
# RTX 50 系列等 Blackwell 显卡使用 cu130。
.\BiliLiveCut-Portable.exe --torch-runtime cu130
# 恢复默认 CPU 依赖使用 --torch-runtime cpu。
```

Lite EXE 使用其实际文件名替换示例。完全离线安装 CUDA 时，把当前 Python ABI 对应的 Torch 和 TorchAudio 两个 wheel 放入 `vendor/wheels/`，再加 `--offline`。文件名、来源及 SHA-256 取自 `packaging/portable/locks/requirements-torch-{cu126|cu130}-{py311|py312}-win-x64.lock`。升级或修复时安装器会保留已核实的运行时选择。

源码用户先按项目说明安装基础依赖，然后在已停止服务的目标虚拟环境中应用对应 ABI 的 CUDA 锁。Python 3.12 选择 cu126 时执行：

```powershell
uv pip install --python .venv/Scripts/python.exe --no-deps --require-hashes -r packaging/portable/locks/requirements-torch-cu126-py312-win-x64.lock
.venv/Scripts/python.exe -m pip check
.\.venv\Scripts\blc.exe doctor --yes
```

RTX 50 系列等需要 cu130 的环境改为执行这组完整命令：

```powershell
uv pip install --python .venv/Scripts/python.exe --no-deps --require-hashes -r packaging/portable/locks/requirements-torch-cu130-py312-win-x64.lock
.venv/Scripts/python.exe -m pip check
.\.venv\Scripts\blc.exe doctor --yes
```

源码默认 `uv.lock` 仍是基础依赖环境；重新执行 `uv sync` 后应重新应用 CUDA 锁。使用目标环境的 `blc` 启动服务；使用 uv 时执行 `uv run --no-sync blc start`，避免启动时再次自动同步回基础环境。程序不下载模型来检测 GPU，也不在安装依赖时自动改写业务设备配置。

在「设置中心 → ASR」选择主引擎设备和 SenseVoice 辅助设备。活动任务保留启动时的配置。安装器在每块可见显卡上执行并同步一次 Torch 运算，随后保存通过验证的运行时。实际识别可再使用本地媒体验证。

```powershell
python scripts/check_local_asr.py --audio <本地媒体> --models-dir <模型目录> --engine funasr_nano --device cuda --output .local/asr-check/report.json
```

选装 Qwen 后使用 `--engine qwen3_asr`，需要测量辅助模型时加 `--sensevoice`。脚本重新计算所选模型的哈希，在隔离目录运行生产子进程并记录实际引擎、设备及时间信息。用 `--expect no_speech` 测得的检测结果会标为 `target_engine_verified=false`。确认 CPU 构建或 CUDA 内核不支持所选显卡时，对应设备故障会在相同运行时下复用；变更可见设备或安装运行时后重新检查。

## OpenAI 兼容远程转写

在「模型连接与业务路由」保存远程语音转写路由，然后到「设置中心 → ASR」选择该路由，并将主引擎切换为 `openai_compatible` 后保存。也可将路由留空，继续填写独立的远程转写基础地址、模型 ID 和密钥。默认继续使用本地 Fun-ASR-Nano。基础地址包含服务需要的 `/v1` 等前缀，程序追加 `/audio/transcriptions`；不接受 URL 凭据、查询参数和重定向。本机 HTTP 服务可不填密钥，公网服务使用 HTTPS。模型 ID 由服务提供方确定，程序不替换或猜测模型名称。只添加远程路由不会自动上传音频。

远程转写独立于 LLM 服务商：选择它会将标准化音频上传到所配服务。默认 `json` 接收正文，字幕使用明确的估算时间；仅在服务支持时选择 `verbose_json`，同时请求词与句的时间戳。程序校验时间戳范围、顺序、句段不重叠、响应格式、单块 2 MiB 及整次任务累计 8 MiB 响应上限，不把服务未提供的置信度当作零或满分。接口格式参考 [OpenAI 官方转写接口](https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create)。

`ASR_REMOTE_CHUNK_S` 默认 300 秒、范围 1~600 秒，音频统一为 16kHz 单声道 PCM16，每块低于 20 MB，串行上传并恢复原窗口时间轴；长录音的分块边界可能截断词句，可按服务要求调整。每块上传前由父进程核对当前连接授权，撤销或变更凭据后不再许可后续上传；子进程不读取数据库。任一块失败则本次转写失败，不提交不完整的最终转写；具有正式任务租约的执行会持久保存已确认分块，相同输入与配置重试时复用成功断点。无租约调用不提供跨进程断点恢复。空文本需要独立 Silero VAD 提供无语音证据。源码远程部署可安装 `.[asr-vad]`；关闭 VAD 后空文本会保留为错误。

远程模式的并发上限由 `ASR_PRIMARY_MAX_CONCURRENCY` 控制。HTTP 错误和文本质量问题都保留在远程任务的诊断记录中。HTTP 客户端本身不自动重试；`ASR_REMOTE_TIMEOUT_S` 控制读写超时，ASR 总推理预算、取消和租约丢失继续由生产子进程监管。接口响应成功并不代表费用为零，远程 ASR 费用不计入 LLM 文本预算。

## ASR 取消、无语音与整场覆盖

分段任务取消分为请求与执行收尾：已领取的转写、分析、渲染显示“取消中”，禁止重试，原租约只用于确认收尾，不能提交结果；执行、模型进程及资源释放后才显示“已取消”。无法确认模型进程或 IPC 清理时保留取消中和错误诊断，不能被过期恢复提前结算。排队任务可立即取消。异常重启后过期的取消请求会结算为已取消，不会自动重新运行；手动重试仍回到原执行阶段。正在发布的任务不接受取消，须等待发布完成或核对平台结果，避免误报未投稿。

人工批准出片也使用同一套取消收尾：任务取消和后台作业取消都能中止媒体处理，不会将用户取消重新排队；每次执行使用独占成片与封面文件名，保留既有版本。成片及文案提交前在写事务内复验原租约，取消后的迟到结果不能写回。

所有生产 Worker 与默认 CLI 转写使用受监管 ASR 子进程。模型调用、结果迭代、管道背压和标准化都受取消及有限期限控制；取消旧租约后等待原进程退出再给新尝试分配资源，提交前在写事务内复验租约。`asr_progress` / `asr_diagnostic` 记录任务、场次、租约、PID、模型阶段、音频样本数与耗时，故障保留脱敏异常链。实际现场的 GPU 卡死仍需日志与设备证据，不能由“VAD removed all audio”一行推断。

有效音频经 Silero 确认没有人声后可保存为 `no_speech`。空文件、损坏 PCM、无依据的模型空输出和 SDK 异常均保留失败记录。模型池在各个 ASR 子进程内按角色和来源复用实例；加载失败归还名额，后续任务按既有重试预算运行。

整场总结等待活动任务收尾，终态缺口允许生成“部分完成”报告并列出缺失片段、时间和原因；后台扫描已结束场次，手动重试、补齐转写后重新生成并标明补齐完成，无需打开时间线触发。超时预算与角色并发详见[配置参考](../guide/configuration.md#asr-与-llm-有限等待)。
