# 插件开发入门

BiliLiveCut 提供稳定的 **Plugin API v1**，允许任何使用者与开发者在不修改主程序源码的前提下，扩展新的直播平台、定制高光评分策略、桥接外部推理服务，或构建适合自己工作流的专属模块。

> **安全边界提示**：本地插件与主程序运行在同一 Python 进程中，BiliLiveCut 不提供沙箱隔离。分发或安装社区模块时，请确保代码来源可信并遵守只读契约，不要在插件中读取主程序数据库或 Bilibili Cookie。

## 你能扩展哪些能力

| 能力类型 | `capabilities` 声明 | 适用场景 | 参考实现与契约 |
| --- | --- | --- | --- |
| **直播源插件** | `["live_source"]`（另需 `live_source_api_version: "1"`） | 接入抖音、虎牙、斗鱼、Twitch、YouTube 等其他直播平台的房间解析、开播监测、取流与可选弹幕采集 | [直播源契约](live-source-plugins.md) · [live-source-example](../../plugin/live-source-example/) |
| **高光评分插件** | `["highlight_scorer"]` | 用自研规则、机器学习模型或音频分类结果评估候选片段，支持 `off / shadow / champion` 灰度与审核反馈闭环 | [高光评分插件](../features/highlight-plugins.md) · [BiliLiveCut_Highlight](https://github.com/StarGazerQQD/BiliLiveCut_Highlight) |
| **通用模块** | `[]` | 仅使用生命周期钩子和设置页，例如在启用时初始化外部服务客户端。宿主不会向此类插件发送高光评分请求 | [插件接口](../../plugin/README.md) · [example](../../plugin/example/) |

同一时间可启用多个直播源或通用插件；高光评分能力（`highlight_scorer`）同一时间仅允许启用一个提供者。

## 5 分钟创建你的第一个插件

### 1. 创建插件目录

主程序默认扫描 `PLUGIN_DIR`（默认 `./storage/plugins`）下的直属子目录，**目录名必须与清单中的 `id` 完全一致**：

```text
storage/plugins/
└─ my-first-plugin/
   ├─ plugin.json
   └─ main.py
```

### 2. 编写 `plugin.json` 清单

`plugin.json` 定义插件元信息、入口点与声明的能力（完整 JSON Schema 见 [manifest.schema.json](../../plugin/manifest.schema.json)）：

```json
{
  "id": "my-first-plugin",
  "name": "我的第一个扩展模块",
  "version": "1.0.0",
  "api_version": "1",
  "entrypoint": "main.py:Plugin",
  "description": "演示生命周期钩子与自动渲染的 Web 配置页",
  "settings_page": true,
  "capabilities": []
}
```

清单字段约束：

- `id`：小写字母开头，仅支持小写字母、数字、`_`、`-`，最长 64 字符；必须与所在目录名一致。
- `api_version`：当前固定为 `"1"`（对应 `app.plugins.PLUGIN_API_VERSION`）。
- `entrypoint`：插件目录内的相对文件路径与零参数工厂/类名，格式为 `file.py:Symbol`（拒绝绝对路径、`..` 与符号链接）。
- `settings_page`：设为 `true` 时，宿主会根据插件声明的 `settings_schema` 自动生成 Web 设置页，无需手写前端。

### 3. 编写 `main.py` 入口类

继承 `app.plugins.BasePlugin`，声明 `settings_schema`（支持 `text`、`number`、`boolean`、`select`、`password` 五种控件类型）并实现 `on_enable` / `on_disable`（支持同步函数或 `async def`）：

```python
from __future__ import annotations

from app.plugins import BasePlugin, PluginContext, PluginSetting


class Plugin(BasePlugin):
    """最小可运行插件骨架。"""

    settings_schema = (
        PluginSetting(
            key="service_url",
            label="外部服务地址",
            kind="text",
            default="http://127.0.0.1:9000",
            required=True,
        ),
        PluginSetting(
            key="threshold",
            label="触发阈值",
            kind="number",
            default=0.75,
            minimum=0.0,
            maximum=1.0,
        ),
        PluginSetting(
            key="api_token",
            label="访问令牌",
            kind="password",
            description="密码字段在页面隐藏回显，留空保存表示保留原值。",
        ),
    )

    def __init__(self) -> None:
        self.context: PluginContext | None = None

    def on_enable(self, context: PluginContext) -> None:
        self.context = context
        url = context.get_setting("service_url", "http://127.0.0.1:9000")
        # 在此初始化客户端、注册直播源或加载只读资源
        _ = url

    def on_disable(self) -> None:
        # 在此释放连接、停止自建任务并清理状态
        self.context = None
```

每个入口都是独立的包，包的搜索目录为插件根目录。推荐用 `from . import utils` 引用本地模块，原有的 `import utils` 也可使用。插件目录不会加入全局模块搜索路径。请勿在模块或子包路径使用符号链接和目录联接。停用时宿主会调用 `on_disable()` 并卸载插件包及其子模块。

## 按业务场景进阶接入

### 场景 A：接入新直播平台（`live_source`）

在 `plugin.json` 中声明 `"capabilities": ["live_source"]` 与 `"live_source_api_version": "1"`，在 `on_enable(context)` 内构造实现 `LiveSource` 协议的对象并调用 `context.register_live_source(source)`：

- 实现 4 个核心异步方法：`resolve_room`、`get_room_info`、`get_streams`、`aclose`。
- 如需实时推送开/下播事件或采集弹幕，可按需额外实现 `collect_live_events` 与 `collect_danmaku`，宿主自动识别。
- 详细字段约束、限流重试策略与完整可运行模板见 [直播源契约](live-source-plugins.md) 与 [live-source-example](../../plugin/live-source-example/)。

### 场景 B：定制高光评分模型（`highlight_scorer`）

在 `plugin.json` 中声明 `"capabilities": ["highlight_scorer"]`，并在 `Plugin` 上实现同步方法 `score_highlight(request)` 与 `record_highlight_feedback(feedback)`：

- 宿主通过无 ORM 的只读 `HighlightScoringRequest` 传入片段绝对路径 `file_path`、转写文本、词时间戳、弹幕窗口、聚合音频特征与规则分。
- 推荐先在 `shadow` 模式下验证概率分布，确认稳定后再在控制台切到 `champion` 接管主评分；一旦发生异常或非法概率，宿主自动回退规则评分。
- 人工审片结果会异步回传给 `record_highlight_feedback`，便于持续微调个人专属模型。详见 [高光评分插件](../features/highlight-plugins.md) 与 [插件接口](../../plugin/README.md#高光评分能力)。

### 场景 C：桥接重型 AI / 独立推理服务

可以把依赖 CUDA、Linux 或独立模型权重的推理服务部署在单独的进程中。清单仍按宿主调用插件的方式声明能力。

例如 [BiliLiveCut_inaSpeech](https://github.com/StarGazerQQD/BiliLiveCut_inaSpeech) 声明 `["highlight_scorer"]`，在转写后通过评分回调请求音频分类。使用 `shadow` 模式可保留宿主评分。它与 BiliLiveCut_Highlight 共用同一个评分接口，同一时间只能启用其中一个。

为外部请求设置超时并处理服务不可用的情况，避免阻塞主事件循环或长时间占用评分 Worker。

## 本地加载、调试与契约自测

### 在 Web 控制台加载插件

1. 审查插件来源和代码，将插件目录放入 `PLUGIN_DIR`。使用默认路径时，本例的清单位于 `./storage/plugins/my-first-plugin/plugin.json`。
2. 打开 **设置中心 → 插件中心**，点击 **重新扫描**。检查扫描错误和插件卡片上的加载状态。
3. 首次安装时点击 **启用**。插件成功加载且声明了 `settings_page: true` 后，打开 **插件设置 → 编辑设置**，填写参数并点击 **保存修改**。
4. 更新插件前点击 **停用**，确认停用成功后再替换文件、重新扫描并启用。只有代码变化时，重新扫描可能继续使用原先加载的实例。

解析 `plugin.json` 本身不会导入 Python 入口。服务启动或重新扫描时，宿主可能根据保存的启用状态自动加载尚未运行的插件并执行入口代码。

密码字段保存在本地数据库中，未加密。设置接口隐藏密码值和默认值，编辑时留空会保留原值。已配置的可选密码可以点击 **清空密钥**，再点击 **保存修改**。必填密码不能清空。

### 运行宿主契约测试

在已安装开发依赖的仓库环境中，可以直接运行宿主插件加载器与契约测试，确认接口与生命周期行为正常：

```bash
uv run --no-sync pytest tests/unit/test_plugins.py tests/unit/test_live_sources.py tests/unit/test_highlight_plugins.py
```

## 分享你的社区模块

非常欢迎你将自己编写的模块开源并分享给更多 BiliLiveCut 使用者：

1. **命名与仓库规范**：推荐使用 `BiliLiveCut_<ModuleName>` 命名独立仓库，在 README 中标明支持的 `api_version`、所需额外依赖及安装步骤。
2. **契约与边界自检**：
   - 不依赖 `app.plugins.manager` 等内部私有实现，不直接操作宿主 SQLite 数据库；
   - 不读取或记录用户的 Bilibili Cookie、签名流地址等敏感凭据；
   - 异常与超时具备安全降级，不拖垮宿主录制与转写主链路。
3. **加入生态展示**：在主仓库提交 Issue 或 PR 介绍你的模块名称、能力标签、适用场景与仓库地址，通过兼容性核验后即可收录至文档站生态列表。

## 延伸阅读

- [插件接口完整参考](../../plugin/README.md)：清单校验规则、HTTP 管理接口与故障边界。
- [直播源契约](live-source-plugins.md)：`LiveSource`、开下播事件与跨平台弹幕采集完整规范。
- [高光评分插件](../features/highlight-plugins.md)：Shadow / Champion 灰度机制与审片反馈闭环。
- [官方最小示例目录](../../plugin/example/) 与 [直播源示例目录](../../plugin/live-source-example/)。
