# BiliLiveCut 插件接口

当前主程序仅支持插件 API 版本 `1`。Event-first 热点召回、跨分段事件生命周期、事件补全与成片评分由宿主管理。评分插件只作用于宿主生成的候选，不负责创建或持久化 `HotspotEvent`。

主程序当前架构见[项目 README](../README.md)和 [Event-first 热点检测器](../docs/reference/hotspot-detector.md)；版本变化见 [Changelog 归档索引](../docs/changelog/CHANGELOG_INDEX.md)。本文只描述当前宿主，不提供 V0.1.17.x 插件数据或私有接口迁移方案。

主程序从 `PLUGIN_DIR`（默认 `./storage/plugins`）的直属子目录读取插件。解析 `plugin.json` 时不会导入 Python 入口。新插件需要管理员首次启用。服务启动或重新扫描时，宿主会尝试加载已保存为启用状态、尚未加载的插件，这一步会执行插件代码。

> 插件与主程序运行在同一 Python 进程，拥有当前用户的文件、网络和进程权限。BiliLiveCut 不把插件当作安全沙箱，请只安装和启用已审查、可信来源的插件。密码类型设置会隐藏回显，但当前保存在本地数据库中，并非加密保险箱。

## 目录与清单

把插件放入以下结构，目录名必须与清单 `id` 完全一致：

```text
storage/plugins/
└─ my-plugin/
   ├─ plugin.json
   └─ main.py
```

`plugin.json`：

```json
{
  "id": "my-plugin",
  "name": "我的插件",
  "version": "1.0.0",
  "api_version": "1",
  "entrypoint": "main.py:Plugin",
  "description": "插件说明",
  "settings_page": true,
  "capabilities": []
}
```

- `id`：小写字母开头，只允许小写字母、数字、`_` 和 `-`，最长 64 个字符。
- `api_version`：必须与 `app.plugins.PLUGIN_API_VERSION` 一致；当前为 `1`。
- `entrypoint`：插件目录内的相对 Python 文件与零参数工厂/类，格式为 `file.py:Symbol`。绝对路径、`..`、符号链接入口会被拒绝。
- `settings_page`：设为 `true` 时，已启用并成功加载的插件显示“插件设置”按钮。宿主根据插件声明的 Schema 渲染表单。
- `capabilities`：插件提供的可选业务能力。支持 `highlight_scorer` 和 `live_source`；同一时间只允许启用一个高光评分提供者。直播源另需声明 `live_source_api_version: "1"`，契约见[直播源插件文档](../docs/development/live-source-plugins.md)。

完整 JSON Schema 见 [`manifest.schema.json`](manifest.schema.json)，可运行示例见 [`example/`](example)。
直播源独立示例见 [`live-source-example/`](live-source-example)，完整安装和 Portable 依赖说明见
[直播源插件文档](../docs/development/live-source-plugins.md)。

## Python 契约

入口工厂必须返回满足 `BiliLiveCutPlugin` 的对象。推荐继承 `BasePlugin`：

```python
from app.plugins import BasePlugin, PluginContext, PluginSetting


class Plugin(BasePlugin):
    settings_schema = (
        PluginSetting(
            key="endpoint",
            label="服务地址",
            kind="text",
            default="http://127.0.0.1:9000",
            required=True,
        ),
        PluginSetting(key="enabled_notice", label="发送通知", kind="boolean", default=True),
    )

    def on_enable(self, context: PluginContext) -> None:
        self.context = context

    def on_disable(self) -> None:
        pass
```

生命周期钩子可以是同步函数或 `async def`：

- `on_enable(context)`：手动启用或在服务启动、重新扫描时自动加载插件后调用。抛出异常会使本次启用失败并在插件中心显示错误。
- `on_disable()`：显式停用、插件清单变化/移除或服务关闭时调用。插件应在这里停止自建任务并释放资源。
- `settings_schema`：`PluginSetting` 序列。支持 `text`、`number`、`boolean`、`select`、`password`。

`PluginContext` 暴露当前插件目录、带命名空间的持久化设置，以及仅供启用钩子使用的 `register_live_source(source)`：

```python
value = context.get_setting("endpoint", "http://127.0.0.1:9000")
context.set_setting("last_cursor", "abc123")
```

设置保存后，新任务和新录制会使用已提交的设置。正在执行的任务仍使用开始时的快照。插件不得依赖 `app.plugins.manager` 的私有实现。跨 API 主版本不保证兼容。发布新主版本时插件应更新清单并重新验证。

入口按插件根目录作为独立的包加载。建议通过 `from .my_plugin import service` 导入本地模块，也兼容原有的 `from my_plugin import service`。宿主不会把插件目录加入全局搜索路径。插件子包、模块和入口路径均禁止使用符号链接或目录联接。停用时宿主会卸载该包及延迟导入的子模块。插件在宿主进程内执行，请仅安装可信代码。

## 高光评分能力

高光模型插件在清单中声明 `"capabilities": ["highlight_scorer"]`，并在入口对象上实现同步方法：

```python
from app.plugins import (
    BasePlugin,
    HighlightFeedback,
    HighlightScoringRequest,
    HighlightScoringResult,
)


class Plugin(BasePlugin):
    def score_highlight(self, request: HighlightScoringRequest) -> HighlightScoringResult:
        return HighlightScoringResult(
            requested_mode="shadow",
            effective_mode="shadow",
            shadow_version=1,
            shadow_probability=0.75,
        )

    def record_highlight_feedback(self, feedback: HighlightFeedback) -> None:
        # 此处省略存储实现：相同 sample_id 必须幂等覆盖，
        # label=None 表示删除旧训练标签。
        ...
```

`HighlightScoringRequest` 只包含无 ORM 的只读数据：片段/会话/房间标识、时间边界、转写、词时间戳、弹幕窗口、聚合音频特征、辅助 ASR 特征、规则分和房间级模式覆盖。插件不得自行读取主程序数据库。

其中 `file_path` 已由宿主解析为绝对物理路径，插件可直接读取，无需拼接存储根。

`HighlightScoringResult` 支持 `off`、`shadow` 和 `champion`：

- `off`：不执行模型；
- `shadow`：记录模型概率，但不改变主评分；
- `champion`：`champion_probability` 替换规则主评分，再进入原有 LLM 融合和审核阈值；
- 插件抛出异常、返回错误类型或无效概率时，宿主记录回退信息并继续使用规则分。

声明 `highlight_scorer` 的插件还必须实现 `record_highlight_feedback(feedback)`。宿主在人工审核事务提交后，把产生该预测的插件 ID、稳定 `sample_id`、标签、审核来源、Schema 身份和预测时保存的特征快照传回原插件：

- 明确批准返回 `label=1`；
- `rejected` 或 `not_exciting` 返回 `label=0`；
- 保留、素材/边界问题及撤销返回 `label=None`，插件必须删除相同 `sample_id` 的旧训练样本；
- 插件未启用、特征快照不可审计或反馈写入失败时，不回滚已提交的人工审核，宿主会记录隔离错误。

高光评分是同步 Worker 接口，不得在方法中启动未受控后台任务或执行无超时网络请求。训练、模型下载和大规模数据处理应在评分路径之外完成。

## 安装、启停与设置

1. 确认来源可信后，把完整插件目录复制到 `PLUGIN_DIR` 下，目录名须与清单中的 `id` 一致。
2. 在控制台打开“设置中心 → 插件中心”，点击“重新扫描”。检查扫描错误、插件名称和版本。
3. 首次安装时点击“启用”，确认插件加载成功。
4. 对于声明了设置页的插件，点击“插件设置 → 编辑设置”，填写参数并点击“保存修改”。
5. 更新前点击“停用”，确认停用成功后再替换文件、重新扫描并启用。清单和目录未变时，仅重新扫描可能继续使用原实例。

HTTP 管理接口沿用主程序管理员鉴权和 CSRF 规则：

- `GET /api/plugins` 读取最近一次扫描结果。查询列表或设置均不会触发加载。
- `POST /api/plugins/refresh` 重新扫描并重试尚未加载的已启用插件。
- `PATCH /api/plugins/{id}`，请求体 `{"enabled": true}`
- `GET /api/plugins/{id}/settings`
- `PATCH /api/plugins/{id}/settings`，请求体 `{"values": {...}}`

## 兼容性与故障边界

- 无效清单、目录名不匹配、API 版本不兼容不会被加载，并会作为扫描错误展示。
- `api_version=1` 只约束本文列出的公共接口；旧宿主的私有模块、数据库字段、候选构造方式和时间线结构都不是兼容入口。插件升级到当前主程序后必须重新验证清单、设置页和评分反馈链路。
- 停用时会拒绝新的评分和反馈，在关闭时限内等待执行中的同步钩子结束，再关闭直播源、调用清理钩子并卸载模块。等待超时会保留实例并提示重试。Python 无法撤销插件已经产生的外部副作用。
- 设置接口只接受已声明的字段和有效类型。`password` 的值和默认值在响应中均为空字符串。提交空字符串保留原值。对于已配置的可选密码，点击“清空密钥”并保存即可删除原值，对应 API 传入 `null`。必填密码拒绝 `null`。
- 插件内部后台任务必须自行实现取消、超时、幂等和异常日志，且不得阻塞事件循环。
