# Changelog

历史版本归档见 [docs/changelog/CHANGELOG_INDEX.md](docs/changelog/CHANGELOG_INDEX.md)。

## V0.2.0.1 Alpha

- Windows 便携版 Lite 和 Full 的新安装已移除存在安全漏洞的 `orjson`。复用旧版虚拟环境时可能仍保留该包。
- 便携版新安装移除未使用的 `aiofiles`，精简启动器及 Full 随附的 Python。Full 复用启动器中的 4 个引导包，支持 Python 3.11 和 3.12 离线安装。依赖去向和重新引入步骤见[便携版依赖精简与恢复](docs/development/portable-dependencies.md)。
- 修复人工审片队列点击“下一页”仍显示第一页的问题。刷新后保留当前页，切换筛选时返回第一页。
- 事件解释、事实核验、编辑复核、分段和整场高光总结保留本次输出。打开结果中的“校验问题”可查看受影响的字段、引文或段落，以及重试后的状态。
- 同一素材重新生成后，可以分别查看当前采用的版本和本次待复核草稿。回复损坏时保留可读文本，模型没有返回正文时显示原因。依赖已核验内容的编辑流程继续使用通过校验的版本。

## V0.2.0 Alpha

- 本地转写默认使用 Fun-ASR-Nano-2512 和独立的 Silero VAD。可在设置中选择 Qwen3-ASR-0.6B 作为主引擎，或启用 SenseVoice-Small 辅助检测。首次便携安装只装基础模型，后续可以补装所选模型。
- Paraformer 与 Whisper 退出本地运行支持。历史转写和来源信息继续可读，使用旧引擎的配置会提示重新选择。Qwen 返回段级结果，Nano 的词级时间仅在模型提供且与正文匹配时使用。
- 场次时间线可把点歌、回应、履约等互动连回各自的原片。跨场次的建议可以确认或驳回。知识检索、字幕纠错和重评保留出处、修订历史及人工审核结果。
- 使用 DeepSeek 语义分析时，共用规则和原文排在各候选特有内容之前。可核对服务商返回的缓存命中、未命中和输出 token。画面核验由用户开启。缓存收益与输入、时序及服务商回包有关。
- 草稿可以编排多个场次和原片区间，预览后导出 Shotcut 工程、时间线及字幕。导出工程引用原片，换电脑编辑时需要保留可访问的媒体路径。[剪辑与导出说明](https://github.com/StarGazerQQD/BiliLiveCut/blob/v0.2.0-Alpha/docs/features/workspace.md)
- 从 0.1.20.6 升级前，先备份运行目录、数据库及外置素材位置，在副本上执行 `blc storage-check`。Web 设置中的媒体库重建和 `blc storage-rebuild` 可合并含相同场次编号的来源，保留各场次的原片位置与历史纠错。[升级与重建步骤](https://github.com/StarGazerQQD/BiliLiveCut/blob/v0.2.0-Alpha/docs/guide/getting-started.md)
- 本地引擎样例验证覆盖中日文转写和执行设备。真实直播的转写准确率、低声答谢召回率仍待有参考标注的素材验证。
