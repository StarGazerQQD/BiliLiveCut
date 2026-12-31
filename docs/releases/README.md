# 版本与许可

使用方式和参数以当前指南为准；历史更新描述当时行为，不作为旧配置或数据库可迁移的承诺。

- [v0.2.1.1-Alpha 当前版本更新](../../CHANGELOG.md#v0211-alpha)
- [v0.2.1-Alpha 更新回顾](../../CHANGELOG.md#v021-alpha)
- [v0.2.0.4-Alpha 更新回顾](../changelog/CHANGELOG_PRE_0.2.0.md#v0204-alpha)
- [v0.2.0.3-Alpha 更新回顾](../changelog/CHANGELOG_PRE_0.2.0.md#v0203-alpha)
- [v0.2.0.2-Alpha 更新及安全修复](../changelog/CHANGELOG_PRE_0.2.0.md#v0202-alpha)
- [历史版本索引](../changelog/CHANGELOG_INDEX.md)按系列列出每个版本，点击文件名可阅读该系列的完整记录。
- [第三方模型声明](../../packaging/portable/licenses/THIRD_PARTY_NOTICES.md)：模型与依赖的许可边界。

项目采用 MIT License，第三方组件和模型分别适用自己的许可证。原生内核的第三方来源见[重复检测参考](../reference/repeat-cpu-kernel.md#第三方来源)。

## v0.2.1.1-Alpha

纯录制场次重启后仍保留选择。自动批准所依据的素材变更时，请在审片台重新复核。模型响应中途断流时会按已有预算尝试恢复。

- [导入录播](../features/recording-import.md)支持多 P 自然排序和合场、付费事件、分片续传和同盘硬链接。歌回可分曲导出 FLAC 和歌单，跨场次编年史可导出剪映草稿、FCPXML 或 EDL。
- [选装转写组件](../features/asr.md)可用中文 CTC 补齐字时间、用 CAM++ 匹配房间参考声纹。本地视觉信号和云端四帧故事板分别授权。整场总结默认单次生成，可选逐小时分章核验与章节时间轴导出。
- [工作台](../features/workspace.md)支持本地混合检索、免模型的热门与 RSS 网感采集、评测实验室和房间审片调参建议。
- [审片与渲染](../features/review-render.md)可选 9:16 双区或动态模糊背景、卡拉 OK 逐词高亮和峰值封面。直播高能快报支持管理员确认闪切投稿，[预约投稿](../features/publishing.md)按平台核对回执。
- [模型连接欠费](../features/troubleshooting.md)时按连接暂停。充值后可手动恢复，已用预算和原任务截止时间保持不变。

本版扩展使用第 5 版业务接口。源码安装请重新构建扩展，旧扩展缺少所需接口时程序会提示并使用 Python 路径。[原生加速的适用范围和复测方法](../reference/native-acceleration.md)

升级前请停机并备份数据。便携版会显示依赖安装耗时，并在数据库迁移有进展时延长等待。本版还修复断流后尾片时间重叠、录播导入长时间占用写锁和投稿状态冲突。需要通过系统代理访问远程模型时，参阅[模型连接与业务路由](../guide/configuration.md#模型连接与业务路由)。[查看本版完整更新](../../CHANGELOG.md#v0211-alpha)

## v0.2.1-Alpha

这次更新覆盖多房间词表、语音分段、热点分析、字幕和 Shotcut 工程导出。源码用户升级后请重新构建 Rust 扩展并在「运行状态」核对计算后端。[查看构建说明](../reference/native-acceleration.md#构建与诊断) · [查看性能复测](../reference/native-acceleration.md#性能复测)

## v0.2.0.1-Alpha

[阅读完整更新日志](../changelog/CHANGELOG_PRE_0.2.0.md#v0201-alpha) · [查看发布附件](https://github.com/StarGazerQQD/BiliLiveCut/releases/tag/v0.2.0.1-Alpha)

这一版修复了审片队列点击“下一页”仍停在第一页的问题。模型输出未通过校验时，可以分别查看采用版本和本次草稿，并在“校验问题”中查看重试结果。Windows Lite 和 Full 的新安装移除了 `orjson` 和 `aiofiles`，复用旧环境时请参阅[便携版依赖变更说明](../development/portable-dependencies.md)。
