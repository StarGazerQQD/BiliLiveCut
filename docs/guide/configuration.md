# 配置参考

在 Web 左侧“设置中心”搜索中文名称或配置键，可以查看当前有效值、来源和生效时间。通过 `.env` 修改配置时，使用 `.env.example` 中对应的变量名。运行中的字段以设置中心显示为准。

设置首页按「采集与运行」「分析与成片」「账号与外部服务」「提醒与维护」组织入口，可以搜索功能名称并直接进入对应分类。全部参数按用途分组展示；跨分类搜索时可展开高级设置查找完整参数。

## 模型连接与业务路由

如果希望本机模型直连、远程模型使用系统代理，在「大模型与预算 → 模型网络设置」选择 `auto`。服务商地址仍填模型服务的基础地址。回环 IP、`localhost` 及其子域始终直连。模型运行在局域网另一台机器时，把该连接使用的确切 IP 或主机名填入「本地模型直连主机」，不要带协议、端口或路径。

其他目标依次检查对应协议的代理环境变量、`ALL_PROXY` 和系统静态代理。全部未配置时直连。程序不解析 PAC，模型请求也不继承 `NO_PROXY` 的额外例外。希望固定出口时选择 `custom` 并填写代理地址，代理失效会报告错误。选择 `direct` 可让所有模型直连。修改从下次任务起生效，覆盖文字分析、结构化输出、联网搜索、连接测试和远程转写。录制、弹幕和模型下载使用各自的网络设置。

新旧模型接口仅接受不超过 2,048 个字符的 HTTP(S) 基础地址，地址中不能带凭据、查询参数或片段。密钥请填入独立字段。旧配置地址无效时，读取接口返回 400。尚未切换至业务路由时，可以通过 `PUT /api/llm-providers` 重新提交修正后的完整服务列表，修改地址时需重新填写密钥或明确清空。

进入「设置中心 → 大模型服务」，在「服务商预设」中选择平台，再点击「添加服务」。连接管理服务名称、OpenAI 兼容 API 地址与密钥；接着选择业务能力和连接，点击「添加路由」，填写该业务的模型。已有预设的文字模型示例会填入新文字路由，远程 ASR 模型由用户填写。初次使用引导提供相同功能。

高光分析、转写整理、热点采集、整场总结、投稿文案和远程转写分别选择模型，可共用一个连接与密钥。文字业务支持多个路由按优先级回退；远程转写只使用在 ASR 设置中明确选择的路由。本地 CUDA 与模型加载设置继续独立生效。

填写自己账号的 API 密钥，并确认模型已开通。模型或推理接入点由账号决定的平台，需要从控制台复制完整 ID。点击「测试此路由」只测试该条文字路由的当前草稿；点击「保存连接与路由」才会保存整个目录。选择预设或添加连接、路由不会自动访问平台。密钥留空保留原值，清空需明确勾选；修改地址时必须重新填写密钥或清空。「自定义 OpenAI 兼容服务」可用于其他平台或自建服务。

保存采用配置版本检查，失败保留内存草稿。出现版本冲突后读取最新配置，放弃旧草稿，再在最新目录上修改，避免覆盖他人新增的连接和路由。运行中任务保留模型与业务参数，新任务使用新值。每次新的模型请求（包括文字生成重试和远程 ASR 的下一块上传）都会核对最新连接授权；停用或删除连接、停用路由、清空或轮换密钥、修改服务地址后，旧任务不能继续用旧授权发起请求，需要使用当前配置重新发起操作。已发送到服务商的请求无法撤回，其已产生的用量仍按实际响应记录。已有通用模型和热点专用配置可在页面预览转换结果；保存后使用独立路由，旧整表写入入口不再允许覆盖新目录。

测试路由会实际调用所填服务并按账号规则计费：每次测试最多两次请求，每次生成预算最多 4096 token（包括思考），同时受该路由输出上限限制。仅有推理内容时不会显示成功。预算耗尽且没有可用的参数调整时直接报告原因。远程 ASR 需要保存并选择后用短录播验证，文本连通测试不会自动上传音频。

命令行 `llm-list` 和 `llm-test` 默认操作高光分析路由；使用 `--capability analysis|transcript|trends|summary|copywriting` 指定文字业务。列表不输出密钥，测试使用与网页相同的有限调用和预算检查。远程 ASR 通过实际转写入口验证。

文字业务共用 `storage/llm_budget.json` 的每日估算账本，跨线程和进程累计时使用文件锁及原子替换。账本损坏或无法读写会报告错误并停止继续尝试模型，不将未知花费当作零；需核查服务商实际用量并恢复有效账本。预算按返回的 token 与配置价格估算，已开始的并发请求可能使当天总额超过限额，不能替代服务商账户的硬限额。

文字路由的「DeepSeek 真实搜索」默认为关闭，仅支持 `https://api.deepseek.com` 或其 `/v1` 基础地址。开启后，正式业务先调用官方[Search 接口](https://api-docs.deepseek.com/api/search/)，再将来源摘要交给该路由模型生成。每次搜索和生成分别占用同一操作的请求预算，失败也计数。搜索没有 token 输出额度，费用未返回时保留未知。

真实搜索连接已因余额暂停，或搜索、生成收到 HTTP 402 时，只能切换到同样开启真实搜索的可用连接。备用连接重新检索并使用自己的来源，沿用剩余请求预算。没有合适的备用连接时，自动分析保留队列进度。其他搜索失败或没有有效来源时停止该次生成。来源资料不能补写为直播原文或原始审核证据。

热点的默认采集来源 `model` 受 `trend_web_search` 开关控制。开启真实搜索时，只有引用本次检索 URL 的条目可以入库，保留来源标题、URL、实际检索时间和可空发布时间。页面分别显示采集时间与来源发布时间。来源链接仅接受不带内嵌凭据的 HTTP(S) 绝对地址。关闭搜索时，无效链接会被忽略，仍可保存话题正文。旧记录展示时也会过滤无效链接。

若希望采集时不消耗模型 Token，开启网感资料库，在全部参数中将 `trend_source` 设为 `popular`（B 站热门首屏，最多 50 条）、`ranking`（B 站排行榜）或 `rss`（第三方 RSSHub 分区榜）。后两者使用 `trend_region_id` 选择分区，0 表示全站。定时和手动采集使用相同设置。公开源不携带登录信息，主题仅在本地筛选标题与标签，热度按本页相对名次换算。公开接口可能限流或拒绝访问，失败时不切换到模型。RSSHub 需要能直接访问 rsshub.app。

普通「联网搜索参数」仍按兼容服务协议发送布尔参数，不能据此确认已联网。「测试此路由」只验证文本和结构化样本，不调用真实搜索。切换真实搜索开关后，旧模型诊断及相关业务分析指纹失效，原文、历史结果和人工审核记录保留。

思考控制按已核实的官方端点与模型匹配：[DeepSeek](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/) 的 `deepseek-flash` / `deepseek-v4-pro` 可关闭思考；[MiniMax](https://platform.minimax.cn/docs/api-reference/text-openai-api) 的 `MiniMax-M3.1-Flash` 强制思考，使用 `reasoning_effort=low` 进行连通测试或空正文重试。自定义地址及未核实的模型保持原参数，不因返回推理内容就发送禁用思考指令。业务请求仍遵守原有输出预算，同一操作的空正文重试最多一次，并计入总请求预算；推理过程不作为最终正文保存。

以下预设按官方公开接入信息核对。地址填写基础路径，不要再追加 `/chat/completions`。模型可用性、额度、价格以对应平台控制台为准；预设不自动填写价格或开通模型。

| 平台与官方接入说明 | 预填 API 地址 | 使用说明 |
| --- | --- | --- |
| [DeepSeek](https://api-docs.deepseek.com/zh-cn/) | `https://api.deepseek.com` | 使用开放平台 API Key。 |
| [阿里云百炼（Qwen）](https://help.aliyun.com/zh/model-studio/compatibility-of-openai-with-dashscope) | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 北京地域通用地址；可以替换为控制台提供的业务空间专属地址。地域与 API Key 必须匹配。 |
| [火山方舟（豆包）](https://docs.volcengine.com/docs/ark/compatible-with-openai-sdk?lang=zh) | `https://ark.cn-beijing.volces.com/api/v3` | 使用已开通的 Model ID；自定义推理接入点填写自己的 `ep-…` ID。 |
| [Kimi（Moonshot）](https://platform.kimi.com/docs/get-api-key) | `https://api.moonshot.cn/v1` | 使用 API 开放平台密钥。 |
| [智谱 GLM](https://docs.bigmodel.cn/cn/guide/develop/openai/introduction) | `https://open.bigmodel.cn/api/paas/v4` | 通用按量 API 地址。 |
| [小米 MiMo](https://mimo.mi.com/docs/zh-CN/quick-start/summary/first-api-call) | `https://api.xiaomimimo.com/v1` | 实时按量 API 地址。 |
| [硅基流动](https://docs.siliconflow.cn/docs/userguide/capabilities/text-generation) | `https://api.siliconflow.cn/v1` | 国内平台；模型填写含组织名及可能存在的 `Pro/` 前缀的完整 ID。 |
| [MiniMax](https://platform.minimax.cn/docs/api-reference/text-openai-api) | `https://api.minimax.cn/v1` | 国内平台 OpenAI 兼容地址。 |
| [百度千帆](https://cloud.baidu.com/doc/qianfan-docs/s/Fm9l6ocai) | `https://qianfan.baidubce.com/v2` | 使用千帆通用 API Key，并复制已开通的模型或推理接入点 ID。 |
| [腾讯云 TokenHub（混元等）](https://cloud.tencent.com/document/product/1823/132252) | `https://tokenhub.tencentmaas.com/v1` | 使用 TokenHub API Key；新账号优先使用此入口。 |
| [讯飞星火](https://www.xfyun.cn/doc/spark/HTTP调用文档.html) | `https://spark-api-open.xf-yun.com/v1` | 密钥填写对应版本的 **APIPassword**，不是 WebSocket 的 APIKey 或 APISecret。 |
| [魔搭 ModelScope](https://www.modelscope.cn/docs/model-service/API-Inference/intro) | `https://api-inference.modelscope.cn/v1` | 使用 ModelScope Token，复制支持 API 推理的完整 Model ID。 |
| [阶跃星辰 StepFun](https://platform.stepfun.com/) | `https://api.stepfun.com/v1` | 国内平台；从模型列表选择可用的文本模型 ID。 |
| [无问芯穹](https://docs.infini-ai.com/support/faq.html) | `https://cloud.infini-ai.com/maas/v1` | 使用 GenStudio API Key 与服务列表中的模型 ID。 |
| [腾讯混元旧平台](https://cloud.tencent.com/document/product/1729/111007) | `https://api.hunyuan.cloud.tencent.com/v1` | 供仍有旧平台服务的账号使用；新购模型已迁移至 TokenHub。 |
| [腾讯云 LKEAP 旧平台](https://cloud.tencent.com/document/product/1772/130549) | `https://api.lkeap.cloud.tencent.com/v1` | 原 DeepSeek 接口已迁移至 TokenHub，旧平台凭据不与 TokenHub 混用。 |

上述常用预设面向通用模型 API。Coding Plan、Token Plan、批量推理和国际区域可能有不同地址、凭据及适用范围，请按对应平台说明修改，不要将套餐密钥直接用于通用按量地址。

## 运行通知投递

业务通知通过现有 32 项有界后台队列投递，钉钉、企微、飞书和邮件网络请求不占用业务提交路径。消息执行前重新确认总开关、事件规则和当前配置；退出时取消尚未开始的消息。队列满时保留日志并报告，通知不作为业务成功的依据。钉钉和企微 Webhook 仅接受对应平台的 HTTPS 地址、标准端口和无 userinfo 的 URL。邮件正文中的标题和文本经过 HTML 转义，收件人验证继续生效。

开启成片通知后，后台渲染在首次登记成片并提交成功后发送提醒。断点恢复首次登记也会通知。事务回滚、复用已登记成片不会重复发送。

开启投稿通知后，当前上传任务首次成功保存远程回执时发送提醒，从本地日志恢复的成功回执也适用。手动导出、上传失败、结果待核对、旧代次和重复回执均不发送投稿完成通知。

## 飞书 / Lark 运行提醒

进入「设置中心 → 提醒与通知 → 飞书 / Lark 应用机器人」，配置 App ID、App Secret、服务区域和接收对象。通知直接调用 OpenAPI，不建立 WebSocket 连接，也不需要事件订阅。

1. 在飞书开放平台创建企业自建应用，开启机器人能力。
2. 添加 `im:message:send_as_bot`（以应用身份发消息）权限，按租户要求完成审批，并发布应用版本；目标用户需在应用可用范围内。
3. 向群聊发送时，将机器人加入群聊，选择 `chat_id` 并填写对应的 `oc_…` ID。向个人发送时，选择与实际 ID 对应的 `open_id`、`union_id`、`user_id` 或 `email`。这些 ID 不能混用。
4. 国内飞书选择 `feishu`，国际版选择 `lark`；应用凭据与接收对象应属于同一服务区域。
5. 保存后点击「测试发送飞书消息」，确认目标用户或群聊收到消息，再开启「启用运行提醒」并选择提醒内容。

保存配置不会自动发送消息。测试发送由管理员显式触发，不依赖运行提醒总开关；飞书通道不需要邮件验证码。App Secret 不会在页面回显，留空保留已有密钥。访问令牌仅在内存中缓存，临近过期重新获取；配置变更后使用新凭据。

支持成片完成、投稿完成、磁盘告警、任务失败及登录态/WS 异常提醒。飞书和邮件按渠道、房间和原因分别合并正在发送的连接提醒。服务端接受消息后开始计算 `notify_connection_cooldown_s` 冷却间隔。发送失败后，下次触发可再次发送。进程中断遗留的发送占位在 120 秒后允许接管。飞书发送失败不会阻止录制。若测试失败，检查应用发布、权限审批、机器人群成员身份及接收 ID 类型。

环境变量对应 `LARK_APP_ID`、`LARK_APP_SECRET`、`LARK_DOMAIN`、`LARK_RECEIVE_ID_TYPE`、`LARK_RECEIVE_ID`。只发送通知无需安装飞书 SDK。

接口参考：[获取应用 tenant access token](https://open.feishu.cn/document/server-docs/authentication-management/access-token/tenant_access_token_internal)、[发送消息与接收对象限制](https://open.feishu.cn/document/server-docs/im-v1/message/create)。

## 直播高能快报与闪切投稿

在「设置中心 → 提醒与通知」同时开启运行提醒和直播高能快报，填写审片站点根地址及接收渠道。跨设备访问使用已配置身份验证的 HTTPS 控制台。不要填写带登录参数的地址。仅限本机时可以填写 `http://127.0.0.1:8000`。

| 渠道 | 配置 |
| --- | --- |
| QQ 群 | 本机 NapCat 或 Lagrange 的 OneBot v11 HTTP 端口、群号及访问令牌。仅连接本机 IPv4 回环地址。 |
| Telegram | 机器人令牌和会话 ID。群组 ID 保留负号。 |
| Discord | 对应频道的 discord.com Webhook 完整地址，禁用群体提及。 |
| Bark | 官方服务的设备密钥。 |

仅处理已授权直播间中综合分达到 0.90 的新候选。重分析、历史导入、保留评测样本和回滚的候选不推送。后台在候选提交后生成峰值前后各 8 秒的预览，以当前审核边界为限。快报只发送标题建议和受权限保护的审片链接。三分钟内可补办尚未发送的通知，实际耗时受分析、编码和网络影响。目标发生变化时不转发旧消息，投递结果不明时请查日志及接收端。

进入快报可单独播放峰值。管理员开启上传后可在直播期间确认闪切投稿，系统会批准该候选、按预览区间生成成片和文案、执行查重与限频预检并提交到 B 站。需要先核对文案或完整片段时，请使用常规审片流程。已由他人领取、存在草稿、版本变化或授权撤销时不能继续闪切。作业受理后在后台作业和投稿记录中核对回执，结果不明时先核查平台。

启用自动批准的直播间也可以使用快报。候选仍待审或自动批准后尚未排队渲染时，管理员可确认闪切。系统会在裁剪前复核自动批准依据，失效时需要先人工审核。已排队渲染或已有成片时，快报保留预览。

闪切作业进行期间，同一候选不能同时出片、重剪、预约投稿或手工确认投稿。闪切完成后请查看已有成片，如需其他版本，请从审片页明确选择重新剪辑。峰值前后各 8 秒的自动裁剪不参与直播间留白建议。

## 邮件提醒与邮箱验证

进入「设置中心 → 提醒与通知」，配置 SMTP 服务、端口、连接方式、账号/授权码、发件邮箱和一个目标邮箱。支持 SSL/TLS、STARTTLS 和明文 SMTP；明文用于可信内网中继，无认证中继可留空用户名。

保存配置不会发送邮件。点击「发送验证码」，到目标邮箱读取六位验证码并提交验证；验证码十分钟内有效，最多尝试五次，重发间隔一分钟，每小时最多发送五次。验证成功后开启「启用运行提醒」并选择提醒内容。只填写环境变量或直接开启通知，也不能绕过收件验证。

修改目标邮箱、发件人或 SMTP 配置会撤销验证，需重新验证。凭据留空保留原值；提醒开关变化不会撤销验证。运行邮件后台发送，失败信息可在该页面查看；「已交给邮件服务器」不代表邮件一定到达收件箱，请同时检查垃圾邮件。

连接提醒包含平台明确拒绝 Cookie、连续登录失败以及 WS 连续三次连接失败；普通网络异常不会被直接标记成 Cookie 过期。同房间同类连接提醒默认间隔 1800 秒，防止重试期间反复发送。通知不替代网页中的运行状态或连接日志；服务退出时尚未开始的运行邮件会被取消。

## 参数参考

下表列出配置的默认值、取值范围和生效时间，敏感字段不显示实际内容。当前配置可能受到 `.env` 或 Web 设置覆盖，因此不一定等于表中默认值。

ASR 设备值只选择推理设备，不安装 GPU 依赖；CPU 版 Torch 无法因填写 `cuda` 而使用 GPU。Portable 的 `--torch-runtime` 为独立安装操作，选择保存在 `config/torch-runtime.json`，不增加业务注册表字段。安装、离线 wheel 和实际设备诊断见[CUDA 使用说明](../features/asr.md#cuda-安装与实际设备确认)。

Web 中保存的业务设置优先于环境或项目默认值。保存前会校验整份表单；其他窗口已经修改配置时，需要先读取最新值再核对保存。“重置”恢复环境或项目默认值。凭据留空表示保留，显式清空后不再回退到环境中的旧值。

“新建房间”仅影响之后创建的房间；“下次录制”从下一场开始；“下次任务”指下一次操作或处理阶段；“下次调度检查”指下一次轮询或保护检查；“立即”指下一次读取配置；“重启后”需要重新启动服务。部署配置在界面只读，需修改 `.env` 或部署环境后重启。正在执行的任务使用开始时的配置，不随保存操作改变。

| 配置键 | 名称 | 分类 / 作用范围 | 默认值 | 类型 / 取值范围 | 生效时间 |
| --- | --- | --- | --- | --- | --- |
| `app_env` | 运行环境 | 系统 / 全局 | dev | 文本；['dev', 'prod'] | 部署配置，重启后 |
| `log_level` | 日志级别 | 系统 / 全局 | INFO | 文本 | 部署配置，重启后 |
| `admin_password` | 管理员密码 | 系统 / 全局 | 不回显 | 文本 | 部署配置，重启后 |
| `reviewer_accounts_json` | 审核员账号 | 审核 / 全局 | 不回显 | 文本 | 部署配置，重启后 |
| `review_claim_ttl_s` | 审核领取有效期 | 审核 / 全局 | 900 | 整数；60～86400 | 立即 |
| `review_blind_mode` | 盲审 | 审核 / 全局 | True | 开关 | 立即 |
| `storage_root` | 存储根目录 | 存储 / 全局 | ./storage | 文本 | 部署配置，重启后 |
| `storage_raw_dir` | 原始录制文件目录 | 存储与清理 | 留空使用存储根下的 raw | 路径 | 下一场录制或新建导入 |
| `storage_danmaku_dir` | 弹幕数据目录 | 存储与清理 | 留空使用存储根下的 raw | 路径 | 下一场录制或新建导入 |
| `database_url` | 数据库连接 | 存储 / 全局 | 不回显 | 文本 | 部署配置，重启后 |
| `plugin_dir` | 插件目录 | 系统 / 全局 | ./storage/plugins | 文本 | 部署配置，重启后 |
| `ffmpeg_path` | FFmpeg 程序路径 | 系统 / 全局 | ffmpeg | 文本 | 立即 |
| `ffprobe_path` | FFprobe 程序路径 | 系统 / 全局 | ffprobe | 文本 | 立即 |
| `segment_duration_s` | 录制分段目标时长 | 录制 / 全局 | 300 | 整数；5～600 | 下次录制 |
| `preferred_stream_protocol` | 同画质首选直播流协议 | 录制 / 全局 | hls | 文本；['hls', 'flv'] | 下次录制 |
| `stream_quality` | 直播流画质上限编号 | 录制 / 全局 | 10000 | 整数；1～不限 | 下次录制 |
| `reconnect_max_backoff_s` | 重连最长退避 | 录制 / 全局 | 30 | 整数；1～不限 | 下次录制 |
| `live_poll_interval_s` | 守候刷新与兼容轮询间隔 | 录制 / 全局 | 15 | 整数；5～不限 | 下次调度检查 |
| `room_metadata_refresh_interval_s` | 直播标题刷新间隔 | 录制 / 全局 | 30 | 整数；5～3600 | 下次录制 |
| `room_metadata_refresh_timeout_s` | 标题查询超时 | 录制 / 全局 | 8.0 | 数值；0.1～30.0 | 下次录制 |
| `recording_reconnect_max_attempts` | 断流最大重试次数（0 不限制） | 录制 / 全局 | 20 | 整数；0～10000 | 下次录制 |
| `recording_reconnect_max_elapsed_s` | 断流重试最长时间（0 不限制） | 录制 / 全局 | 180 | 整数；0～86400 | 下次录制 |
| `live_offline_confirm_count` | 下播连续确认次数（查询型来源） | 录制 / 全局 | 3 | 整数；1～100 | 下次调度检查 |
| `live_session_end_delay_s` | 下播收尾延迟 | 录制 / 全局 | 60 | 整数；0～3600 | 下次调度检查 |
| `recording_max_duration_s` | 单场录制时长上限 | 录制 / 全局 | 43200 | 整数；300～604800 | 下次调度检查 |
| `collect_danmaku` | 采集弹幕 | 录制 / 全局 | True | 开关 | 下次录制 |
| `danmaku_login_retry_max_attempts` | 弹幕登录最多尝试次数 | 录制 / 全局 | 5 | 整数；0～100 | 下次录制 |
| `danmaku_login_retry_interval_s` | 弹幕登录重试间隔 | 录制 / 全局 | 60.0 | 数值；1.0～3600.0 | 下次录制 |
| `recording_pipeline_enabled` | 录制后自动转写与分析 | 录制 / 全局 | True | 开关 | 下次录制 |
| `require_authorization` | 要求直播间授权 | 系统 / 全局 | True | 开关 | 立即 |
| `bilibili_cookie` | Bilibili Cookie | 系统 / 全局 | 不回显 | 文本 | 立即 |
| `asr_primary` | ASR 主引擎 | 语音转写 / 全局 | funasr_nano | 文本；['funasr_nano', 'qwen3_asr', 'openai_compatible'] | 下次任务 |
| `asr_remote_route_id` | 远程转写路由 | 语音转写 / 全局 | 空 | 已保存且启用的 ASR 路由 ID；空为独立 API 配置 | 下次任务 |
| `asr_remote_base_url` | 远程转写基础地址 | 语音转写 / 全局 | 空 | HTTP(S)，无查询参数、凭据和片段 | 下次任务 |
| `asr_remote_api_key` | 远程转写密钥 | 语音转写 / 全局 | 空 | 敏感字段，不回显 | 下次任务 |
| `asr_remote_model` | 远程模型 ID | 语音转写 / 全局 | 空 | 未选择路由且启用远程时必填 | 下次任务 |
| `asr_remote_language` | 远程语言 | 语音转写 / 全局 | 空 | ISO 639 语言码；空为自动 | 下次任务 |
| `asr_remote_response_format` | 远程响应格式 | 语音转写 / 全局 | json | json/verbose_json | 下次任务 |
| `asr_remote_timeout_s` | 远程请求超时 | 语音转写 / 全局 | 120.0 | 数值；1～600 | 下次任务 |
| `asr_remote_chunk_s` | 远程分块秒数 | 语音转写 / 全局 | 300 | 整数；1～600 | 下次任务 |
| `asr_sensevoice` | 加载 SenseVoice 辅助模型 | 语音转写 / 全局 | False | 开关 | 下次任务 |
| `asr_sensevoice_enabled` | 使用 SenseVoice 辅助特征 | 语音转写 / 全局 | True | 开关 | 下次任务 |
| `asr_vad_enabled` | 使用 Silero 检测人声 | 语音转写 / 全局 | True | 开关 | 下次任务 |
| `asr_vad_max_segment_s` | 语音活动切句上限 | 语音转写 / 全局 | 30 | 整数；5～120 | 下次任务 |
| `asr_task_max_concurrency` | 同时转写任务数 | 语音转写 / 全局 | 1 | 整数；1～8 | 下次调度检查 |
| `asr_primary_device` | 主引擎设备 | 语音转写 / 全局 | cpu | 文本 | 下次任务 |
| `asr_auxiliary_device` | 辅助引擎设备 | 语音转写 / 全局 | cpu | 文本 | 下次任务 |
| `asr_primary_max_concurrency` | 主引擎最大并发 | 语音转写 / 全局 | 1 | 整数；1～8 | 下次调度检查 |
| `asr_auxiliary_max_concurrency` | 辅助引擎最大并发 | 语音转写 / 全局 | 1 | 整数；1～8 | 下次调度检查 |
| `asr_primary_keep_loaded` | 主引擎模型常驻 | 语音转写 / 全局 | True | 开关 | 下次调度检查 |
| `asr_auxiliary_keep_loaded` | 辅助引擎模型常驻 | 语音转写 / 全局 | False | 开关 | 下次调度检查 |
| `asr_model_idle_unload_seconds` | 非驻留模型空闲卸载时间（0 关闭） | 语音转写 / 全局 | 900 | 整数；0～86400 | 下次调度检查 |
| `asr_preload_on_start` | 启动预加载模型 | 语音转写 / 全局 | False | 开关 | 重启后 |
| `asr_inference_base_timeout_s` | ASR 加载及推理基础超时（秒） | 语音转写 / 全局 | 600 | 整数；30～7200 | 下次任务 |
| `asr_inference_timeout_rtf` | 每秒音频追加预算（秒） | 语音转写 / 全局 | 10 | 数值；1～100 | 下次任务 |
| `asr_inference_max_timeout_s` | 单次 ASR 总预算上限（秒） | 语音转写 / 全局 | 7200 | 整数；60～43200 | 下次任务 |
| `llm_proxy_mode` | 模型代理模式 | 大模型 / 全局 | auto | auto、custom、direct | 下次任务 |
| `llm_proxy_url` | 自定义模型代理地址 | 大模型 / 全局 | 空 | HTTP(S) 地址，含端口且不含凭据，最长 2,048 字符 | 下次任务 |
| `llm_proxy_bypass_hosts` | 本地模型直连主机 | 大模型 / 全局 | 空 | 主机名或 IP，用英文逗号分隔，最长 2,048 字符 | 下次任务 |
| `llm_request_timeout_s` | LLM 单次请求超时（秒） | 大模型 / 全局 | 600 | 数值；1～3600 | 下次任务 |
| `editorial_model_max_attempts` | 编辑分析总请求次数上限 | 高光分析 / 全局 | 8 | 整数；1～32 | 下次任务 |
| `summary_chapters_enabled` | 长场次按小时分章生成并核验后综合（增加模型请求） | 高光分析 / 全局 | False | 开关 | 下次任务 |
| `summary_model_max_attempts` | 整场总结总请求次数上限 | 高光分析 / 全局 | 32 | 整数；1～64 | 下次任务 |
| `editorial_model_deadline_s` | 编辑分析总时间预算（秒） | 高光分析 / 全局 | 1800 | 数值；1～14400 | 下次任务 |
| `llm_daily_budget` | LLM 每日预算（美元，0 不限） | 大模型 / 全局 | 0.0 | 数值；0.0～不限 | 下次任务 |
| `transcript_llm_refine_enabled` | LLM 整理转写与摘要 | 大模型 / 全局 | True | 开关 | 下次任务 |
| `transcript_llm_refine_max_tokens` | 转写整理输出 Token 上限 | 大模型 / 全局 | 1048576 | 整数；128～2097152 | 下次任务 |
| `highlight_llm_max_tokens` | 高光复核输出 Token 上限 | 高光分析 / 全局 | 1048576 | 整数；512～2097152 | 下次任务 |
| `hotspot_enrichment_llm_max_tokens` | 热点解释输出 Token 上限 | 高光分析 / 全局 | 1048576 | 整数；512～2097152 | 下次任务 |
| `trend_enabled` | 启用网感资料库 | 热点趋势 / 全局 | False | 开关 | 下次任务 |
| `trend_source` | 采集来源（模型、B 站热门、排行榜、RSSHub 分区榜） | 热点趋势 / 全局 | model | model、popular、ranking、rss | 下次任务 |
| `trend_region_id` | 排行榜或 RSS 分区编号（0 为全站） | 热点趋势 / 全局 | 0 | 整数；0～999999 | 下次任务 |
| `trend_api_key` | 网感专用 API 密钥 | 热点趋势 / 全局 | 不回显 | 文本 | 下次任务 |
| `trend_base_url` | 网感专用服务地址 | 热点趋势 / 全局 |  | 文本 | 下次任务 |
| `trend_model` | 网感专用模型 | 热点趋势 / 全局 |  | 文本 | 下次任务 |
| `trend_web_search_param` | 联网搜索参数名 | 热点趋势 / 全局 | enable_search | 文本 | 下次任务 |
| `trend_web_search` | 启用联网搜索 | 热点趋势 / 全局 | True | 开关 | 下次任务 |
| `trend_max_items` | 每次网感条目上限 | 热点趋势 / 全局 | 12 | 整数；1～200 | 下次任务 |
| `trend_retention_days` | 网感资料保留天数 | 热点趋势 / 全局 | 14 | 整数；1～不限 | 下次任务 |
| `trend_match_days` | 近期网感匹配天数 | 热点趋势 / 全局 | 7 | 整数；1～不限 | 下次任务 |
| `highlight_init_threshold` | 高光初筛阈值 | 高光分析 / 全局 | 0.28 | 数值；0.0～1.0 | 下次任务 |
| `highlight_threshold` | 高光入选阈值 | 高光分析 / 新建房间默认 | 0.38 | 数值；0.0～1.0 | 新建房间 |
| `highlight_review_threshold` | 进入人工审核阈值 | 高光分析 / 新建房间默认 | 0.32 | 数值；0.0～1.0 | 新建房间 |
| `highlight_auto_approve_threshold` | 高光自动通过阈值 | 高光分析 / 新建房间默认 | 0.72 | 数值；0.0～1.0 | 新建房间 |
| `highlight_max_candidates_per_segment` | 每分段候选上限 | 高光分析 / 全局 | 4 | 整数；1～12 | 下次任务 |
| `highlight_peak_min_distance_s` | 高光峰值最小间距 | 高光分析 / 全局 | 25.0 | 数值；5.0～300.0 | 下次任务 |
| `highlight_min_pre_roll_s` | 成片最短前置留白 | 高光分析 / 全局 | 20.0 | 数值；0.0～180.0 | 下次任务 |
| `highlight_min_post_roll_s` | 成片最短后置留白 | 高光分析 / 全局 | 30.0 | 数值；0.0～180.0 | 下次任务 |
| `danmaku_event_lag_s` | 弹幕事件延迟补偿 | 录制 / 全局 | 7.5 | 数值；0.0～60.0 | 下次录制 |
| `hotspot_bucket_s` | 热点统计桶时长 | 高光分析 / 全局 | 10.0 | 数值；5.0～10.0 | 下次任务 |
| `hotspot_baseline_window_s` | 热点滚动基线窗口 | 高光分析 / 全局 | 90.0 | 数值；60.0～120.0 | 下次任务 |
| `hotspot_detector_tick_s` | 热点检测间隔 | 高光分析 / 全局 | 20.0 | 数值；15.0～30.0 | 下次任务 |
| `hotspot_min_baseline_buckets` | 热点最少基线桶数 | 高光分析 / 全局 | 3 | 整数；2～12 | 下次任务 |
| `hotspot_detection_threshold` | 热点检测阈值 | 高光分析 / 全局 | 0.55 | 数值；0.0～1.0 | 下次任务 |
| `hotspot_event_merge_gap_s` | 热点合并间隔 | 高光分析 / 全局 | 30.0 | 数值；0.0～120.0 | 下次任务 |
| `hotspot_event_confirm_delay_s` | 热点稳定确认延迟 | 高光分析 / 全局 | 60.0 | 数值；0.0～600.0 | 下次任务 |
| `hotspot_event_semantic_overlap_threshold` | 热点语义重叠阈值 | 高光分析 / 全局 | 0.2 | 数值；0.0～1.0 | 下次任务 |
| `hotspot_recording_gap_tolerance_s` | 录制连续性容差 | 高光分析 / 全局 | 1.0 | 数值；0.0～10.0 | 下次任务 |
| `hotspot_asr_enabled` | 热点优先局部转写 | 高光分析 / 全局 | True | 开关 | 下次任务 |
| `hotspot_asr_pre_roll_s` | 热点转写前置窗口 | 高光分析 / 全局 | 35.0 | 数值；0.0～180.0 | 下次任务 |
| `hotspot_asr_post_roll_s` | 热点转写后置窗口 | 高光分析 / 全局 | 55.0 | 数值；0.0～180.0 | 下次任务 |
| `hotspot_asr_priority` | 热点转写优先级 | 高光分析 / 全局 | 10 | 整数；0～1000 | 下次任务 |
| `near_live_asr_priority` | 实时转写优先级 | 高光分析 / 全局 | 50 | 整数；0～1000 | 下次任务 |
| `background_asr_priority` | 历史转写优先级 | 高光分析 / 全局 | 100 | 整数；0～1000 | 下次任务 |
| `auto_publish_threshold` | 自动发布分数阈值 | 上传发布 / 新建房间默认 | 0.8 | 数值；0.0～1.0 | 新建房间 |
| `clip_loudnorm` | 响度标准化 | 剪辑输出 / 全局 | True | 开关 | 下次任务 |
| `clip_remove_silence` | 去除首尾静音 | 剪辑输出 / 全局 | False | 开关 | 下次任务 |
| `clip_vertical` | 竖屏输出 | 剪辑输出 / 全局 | False | 开关 | 下次任务 |
| `clip_subtitle` | 烧录字幕 | 剪辑输出 / 全局 | False | 开关 | 下次任务 |
| `clip_danmaku` | 烧录弹幕 | 剪辑输出 / 全局 | False | 开关 | 下次任务 |
| `clip_danmaku_mode` | 弹幕显示模式 | 剪辑输出 / 全局 | scroll | scroll/top/bottom | 下次任务 |
| `clip_danmaku_font_size` | 弹幕字号（1080 高画面） | 剪辑输出 / 全局 | 36 | 整数；12～120 | 下次任务 |
| `clip_danmaku_color` | 弹幕颜色 | 剪辑输出 / 全局 | FFFFFF | 六位 RGB 十六进制 | 下次任务 |
| `clip_danmaku_opacity` | 弹幕不透明度 | 剪辑输出 / 全局 | 0.85 | 数值；0～1 | 下次任务 |
| `clip_danmaku_duration_s` | 弹幕显示秒数 | 剪辑输出 / 全局 | 6.0 | 数值；2～20 | 下次任务 |
| `clip_danmaku_max_lines` | 弹幕最大行数 | 剪辑输出 / 全局 | 8 | 整数；1～20 | 下次任务 |
| `clip_max_duration_s` | 成片时长上限 | 剪辑输出 / 全局 | 180 | 整数；5～900 | 下次任务 |
| `clip_video_crf` | 视频 CRF 质量（越小越清晰） | 剪辑输出 / 全局 | 20 | 整数；0～51 | 下次任务 |
| `clip_preset` | 视频编码速度档 | 剪辑输出 / 全局 | veryfast | 文本；['ultrafast', 'superfast', 'veryfast', 'faster', 'fast', 'medium', 'slow', 'slower', 'veryslow'] | 下次任务 |
| `clip_video_encoder` | 视频编码设备（CPU 关闭硬件加速） | 剪辑输出 / 全局 | cpu | cpu/nvidia/intel/amd | 下次任务 |
| `clip_hardware_quality` | 硬件编码质量值 | 剪辑输出 / 全局 | 23 | 整数；1～51 | 下次任务 |
| `clip_hardware_preset` | 硬件编码速度档 | 剪辑输出 / 全局 | balanced | speed/balanced/quality | 下次任务 |
| `threshold_learning_min_samples` | 阈值学习最少反馈 | 高光分析 / 全局 | 10 | 整数；3～不限 | 下次任务 |
| `threshold_learning_max_delta` | 阈值学习单次调整上限 | 高光分析 / 全局 | 0.1 | 数值；0.01～0.3 | 下次任务 |
| `schedule_check_interval_s` | 预约检查间隔 | 录制 / 全局 | 30 | 整数；10～300 | 下次调度检查 |
| `auto_recover_max_age_hours` | 启动恢复回溯小时数 | 录制 / 全局 | 24 | 整数；1～72 | 下次录制 |
| `min_free_disk_gb` | 高风险任务最低空闲空间 | 存储 / 全局 | 10.0 | 数值；1.0～不限 | 下次任务 |
| `raw_retention_days` | 原始录像保留天数 | 存储 / 全局 | 7 | 整数；1～90 | 下次任务 |
| `clip_cleanup_delay_hours` | 生成成片后的原始分段清理延迟 | 剪辑输出 / 全局 | 24 | 整数；1～720 | 下次任务 |
| `max_analyzing` | 同时分析任务数 | 系统 / 全局 | 2 | 整数；1～16 | 下次调度检查 |
| `max_rendering` | 同时渲染任务数 | 系统 / 全局 | 2 | 整数；1～16 | 下次调度检查 |
| `max_publishing` | 同时投稿任务数 | 系统 / 全局 | 1 | 整数；1～8 | 下次调度检查 |
| `worker_shutdown_timeout_seconds` | 后台任务关闭等待时间 | 系统 / 全局 | 30 | 整数；1～3600 | 立即 |
| `stale_timeout_s` | 失联任务回收时间 | 系统 / 全局 | 120 | 整数；60～86400 | 立即 |
| `upload_attempt_stale_s` | 未返回上传结果确认时间 | 上传发布 / 全局 | 600 | 整数；60～86400 | 下次任务 |
| `low_disk_threshold_gb` | 暂停新任务的磁盘阈值 | 存储 / 全局 | 20.0 | 数值；1～不限 | 下次调度检查 |
| `critical_disk_threshold_gb` | 停止录制的紧急磁盘阈值 | 存储 / 全局 | 5.0 | 数值；0.1～不限 | 下次调度检查 |
| `upload_max_retries` | 上传最大重试次数 | 上传发布 / 全局 | 3 | 整数；0～10 | 下次任务 |
| `upload_max_per_hour` | 每小时上传上限 | 上传发布 / 全局 | 5 | 整数；1～不限 | 下次任务 |
| `title_max_len` | 投稿标题字数上限 | 上传发布 / 全局 | 80 | 整数；10～200 | 下次任务 |
| `desc_max_len` | 投稿简介字数上限 | 上传发布 / 全局 | 2000 | 整数；10～不限 | 下次任务 |
| `biliup_config` | biliup 配置文件路径 | 上传发布 / 全局 |  | 文本 | 下次任务 |
| `biliup_upload_cmd` | biliup 上传命令模板 | 上传发布 / 全局 | 不回显 | 文本 | 下次任务 |
| `notify_enabled` | 启用通知 | 通知 / 全局 | False | 开关 | 下次任务 |
| `dingtalk_webhook` | 钉钉 Webhook | 通知 / 全局 | 不回显 | 文本 | 下次任务 |
| `dingtalk_secret` | 钉钉签名密钥 | 通知 / 全局 | 不回显 | 文本 | 下次任务 |
| `wecom_webhook` | 企业微信 Webhook | 通知 / 全局 | 不回显 | 文本 | 下次任务 |
| `lark_app_id` | 飞书应用 App ID | 通知 / 全局 |  | 文本 | 下次发送 |
| `lark_app_secret` | 飞书应用 App Secret | 通知 / 全局 | 不回显 | 文本 | 下次发送 |
| `lark_domain` | 飞书服务区域 | 通知 / 全局 | feishu | feishu / lark | 下次发送 |
| `lark_receive_id` | 飞书接收对象 ID | 通知 / 全局 |  | 文本 | 下次发送 |
| `lark_receive_id_type` | 飞书接收对象类型 | 通知 / 全局 | chat_id | chat_id / open_id / union_id / user_id / email | 下次发送 |
| `smtp_host` | SMTP 服务器 | 通知 / 全局 |  | 文本 | 下次任务 |
| `smtp_port` | SMTP 端口 | 通知 / 全局 | 465 | 整数；1～65535 | 下次任务 |
| `smtp_user` | SMTP 用户名 | 通知 / 全局 |  | 文本 | 下次任务 |
| `smtp_password` | SMTP 密码 | 通知 / 全局 | 不回显 | 文本 | 下次任务 |
| `smtp_from` | 邮件发件人 | 通知 / 全局 |  | 文本 | 下次任务 |
| `smtp_to` | 提醒目标邮箱（需验证） | 通知 / 全局 |  | 单个邮箱 | 验证后发送 |
| `smtp_security` | SMTP 连接方式 | 通知 / 全局 | ssl | ssl / starttls / plain | 下次发送 |
| `notify_on_connection` | 登录态与 WS 连接异常提醒 | 通知 / 全局 | True | 开关 | 下次提醒 |
| `notify_connection_cooldown_s` | 同类连接提醒间隔 | 通知 / 全局 | 1800 | 秒；60～86400 | 下次提醒 |
| `notify_on_clip` | 成片完成通知 | 通知 / 全局 | True | 开关 | 下次任务 |
| `notify_on_upload` | 投稿完成通知 | 通知 / 全局 | False | 开关 | 下次任务 |
| `notify_on_disk_alert` | 磁盘不足通知 | 通知 / 全局 | True | 开关 | 下次任务 |
| `notify_on_error` | 任务失败通知 | 通知 / 全局 | True | 开关 | 下次任务 |
| `disk_alert_threshold_gb` | 磁盘通知阈值 | 通知 / 全局 | 10 | 整数 | 下次调度检查 |
| `biliup_enabled` | 启用 biliup 投稿 | 上传发布 / 全局 | False | 开关 | 下次任务 |
| `auto_upload` | 成片自动加入投稿队列 | 上传发布 / 全局 | False | 开关 | 下次任务 |
| `trend_schedule_enabled` | 启用网感定时采集 | 热点趋势 / 全局 | False | 开关 | 下次任务 |
| `trend_schedule_start` | 网感采集开始时间 | 热点趋势 / 全局 | 03:00 | 文本 | 下次任务 |
| `trend_schedule_end` | 网感采集结束时间 | 热点趋势 / 全局 | 05:00 | 文本 | 下次任务 |
| `trend_schedule_interval_min` | 网感采集间隔（分钟） | 热点趋势 / 全局 | 30 | 整数；1～1440 | 下次任务 |
| `threshold_learning_enabled` | 全局阈值学习 | 高光分析 / 全局 | True | 开关 | 下次任务 |
| `danmaku_sentiment_enabled` | 全局弹幕情绪分析 | 录制 / 全局 | True | 开关 | 下次录制 |
| `storage_cleanup_enabled` | 按保留策略自动清理原片（默认关闭） | 存储 / 全局 | False | 开关 | 下次任务 |
| `scoring_configuration` | 评分权重、融合、窗口与去重 | 高光分析 / 全局 | 项目 scoring.yaml 与内置 audio_events 默认 | 对象 | 下次任务 |

## 独立配置范围

- 房间配置：LiveRoom 的授权、自动录制/分析/剪辑/投稿/审核、预约、阈值、弹幕情绪，以及 room_config_json 的热词、别名、插件模式和评分参数，保留房间接口；具体房间值不被无声改成全局继承。
- 模型目录：`model_configuration` 保存服务连接与业务路由；尚未转换时兼容 `llm_providers`。按连接 ID 保留空白密钥，`clear_api_key` 明确清除，重复 ID、孤立引用和非有限价格拒绝保存。连接缓存按连接 ID 与地址索引，通过常量时间比较 SDK 已持有的完整凭据值判断能否复用；凭据及其摘要不进入缓存键，旧连接在活动调用结束后退役。
- Cookie：登录接口和统一配置读取相同键；清空不会重新启用环境 Cookie。
- 插件设置 `plugin.<id>.setting.<key>` 按插件 Schema 验证后在同一事务中保存。密码在本地数据库中未加密，设置接口返回的 `value` 和 `default` 均为空字符串。提交空字符串保留原值，仅可选密码允许传入 `null` 清空。
- Web 设置页通过 `PATCH /api/settings/port` 独立保存 `web_port`，原子替换 `config/launcher.json`。console 和 Portable 下次启动时将它用作前端端口。源码 CLI 显式指定的 `--port` 优先。业务配置通过 `PATCH /api/settings/configuration` 保存。两次保存独立生效，请分别确认结果。

## 部署和算法边界

启动前通过 `DATABASE_URL` 指定数据库，通过 `STORAGE_ROOT` 和 `PLUGIN_DIR` 指定存储根目录和插件目录。调整路径不会自动搬迁已有数据。日志级别、运行环境和管理员、审核员身份在启动时初始化。

在「设置中心 → 存储与清理」可以单独设置原片与弹幕位置。例如在 Windows 上将原片放在 `F:\BiliLiveCut\raw`，弹幕放在 `D:\BiliLiveCut\danmaku`。请输入运行服务的机器能访问并写入的目录。相对路径从 `STORAGE_ROOT` 解析，两项也可以选同一目录。保存后新录制、新导入使用新位置。正在录制的场次、已开始上传的导入及历史数据仍使用创建时的位置。查看历史记录、恢复补做或导出原片时，需要接回保存这些文件的磁盘。数据库中的采样弹幕仍保存在原数据库。

新录制和新成片的受管媒体引用相对 `storage_root` 保存，读取时按当前根目录解析。跨工作目录启动时，应配置同一绝对存储根目录；默认的 `./storage` 仍相对启动工作目录。停机后完整搬迁存储目录及数据库，并正确设置新根目录后，这些新引用可以继续使用。旧绝对引用保持原位置，不自动改写或猜测旧根；显式导出到根外的文件仍使用绝对位置。存储子目录和场次目录不能通过符号链接或 Windows junction 指向根外。

BLC_APP_ROOT、BLC_SOURCE_DIR、BLC_PORTABLE、BLC_MODELS_DIR、BLC_MODEL_CONFIG_DIR、BLC_OFFLINE、BLC_JOURNAL_DIR、代理及安装器下载配置属于部署/安装诊断；不保存到被它们定位的数据库。PIP_* 仅作为安装命令的环境变量。ASR 任务并发只接受 ASR_TASK_MAX_CONCURRENCY，不再接受旧环境变量别名。

全局高光关键词通过 `highlight_keywords` 配置。新提交的列表最多 1,024 条，去除首尾空白后每条最多 128 个字符，不能包含换行。系统去除空项并按首次出现顺序去重。提交空列表会清空全局词表，重置该项可恢复默认值。

固定模型 ID 和 revision 来自后端目录。复核阈值使用 `asr_review_risk_threshold`，上传方式使用 Web 开关 `biliup_enabled`。`topic_cluster` 的内部聚类常量和 `danmaku_sampling` 的算法常量由代码维护。

磁盘参数满足 critical <= min_free <= low 且告警阈值 >= min_free。自动清理默认关闭，开启后每小时检查。手动磁盘维护也可以执行清理。清理会保护活动录制、任务、媒体操作、审核草稿、重分析和未知文件。叙事剪辑草稿跨场次引用的原片、人工保留或待修正的区段、调整边界后尚无主片完整覆盖的区段，即使超过保留期也会保留。草稿无法解析时暂停本次原片清理。

运维面板实时查询切片卷余量，原片和切片目录占用由后台每分钟采样，尚无数据时显示「待统计」。刷新面板不会遍历目录或发送通知。后台采样和磁盘维护共用告警规则，同一进程和存储根下，通知成功入队后冷却 30 分钟。从普通告警升级为紧急告警时可以立即再次提醒。

人工淘汰候选后，维护任务会检查同一事件已完成的主片、封面及已登记的字幕、无字幕、归档和压缩版本。仍被其他成片、合集、审核或任务引用，以及投稿结果待核实的文件会保留。清理成功后保留版本记录，显示「已清理」。清理中断或失败时可在后续维护中重试。

异常中断的场次从登记结束时间起计算完整的原片保留期。未结束、仍在结算或存在受保护引用时保留原片，中断场次不提前清理。

审片预览从最后一次使用起，按 `raw_retention_days` 保留。磁盘维护每轮最多清理 100 个过期缓存文件，包括中断渲染留下的临时预览和临时封面。播放、波形读取和渲染期间暂缓清理，仍有正式媒体引用的文件会保留。

磁盘维护按原片保留期清理本库场次下中断的歌回和编年史临时导出，每轮最多清理 100 个文件。目录结构与文件名须符合导出规则，文件修改时间也须全部落在本场同一次同类导出作业的执行时间内。缺少作业证据、有活动作业、媒体正在使用，或目录内存在未知文件、硬链接、新文件、正式媒体引用时保留。编年史正式成片和重建来源目录不参与此项清理。即使多个库共用存储根且场次编号发生变化，维护也会按来源的原始目录编号排除这些目录。

手动重试或服务重启恢复时，系统会分别保存每次导出的执行时间，按各次执行结束时间计算保留期。新临时目录带有作业编号和执行代次，必须与记录相符。旧目录没有这些编号时，只认最后一次已确认的进度或终态时间。无法核实的历史目录继续保留。

后台渲染的旧代视频和封面需要同时满足以下条件才会回收。新一代已经登记，旧断点和文件均超过原片保留期，文件路径、大小与 SHA-256 和断点一致，且没有正式媒体引用。已经登记为独立成片的旧版本会保留。

歌回旧版本从同一场次下一次导出成功起再保留 `raw_retention_days` 天。维护会核对最新成功版本的歌单、总集和每首曲目的 MP4 与 FLAC。最新版本缺件、作业编号或代次不符、文件仍被引用时暂缓清理。仅回收旧版本清单范围内的过期文件，与临时导出共用每轮 100 个文件的上限。保留全部作业记录，不通过此项清理删除原片。

场次结束并完成结算后，录制锁文件至少再保留一个原片保留期。磁盘维护只清理能通过系统独占锁和原始文件身份核验的空锁文件。未结算、仍被录制进程占用或已经被替换的文件会保留，录制执行记录不受影响。

[录播导入](../features/recording-import.md)的暂存文件同样使用 `raw_retention_days`。磁盘维护每轮最多回收 100 个过期的上传副本、中断上传文件和未发布的分段文件。上传或预处理期间暂缓清理。已登记的导入分段及其清单长期保留，数据库记录与用户原文件不受影响。

其他场次只有单独引用的原片才允许提前清理，且已完成主片的实际剪辑范围必须覆盖最新剪辑边界和整个分段，文件可读、时长足够并与登记摘要一致。缺少这些证据且没有其他保护条件的历史记录沿用正常保留期。

biliup_config 通过上传命令模板中的 {config} 占位符使用；不猜测第三方工具的参数形式。自动入队投稿同时要求全局 auto_upload、biliup_enabled 与房间 auto_upload 开启，且候选分数达到房间 auto_publish_threshold；缺少候选或未达阈值转人工确认。

自动批准及其后续渲染、自动投稿会重新核对编辑判断的完整证据、当前模型策略和媒体范围；证据缺失、来源变化或原片不可读时转人工处理。人工批准保留独立审核语义，其后续渲染不要求自动编辑证据通过。自动上传在实际发送前再次读取全局和房间授权，关闭开关会阻止尚未发送的旧任务。显式人工上传允许关闭自动上传开关，但仍须开启当前 `biliup_enabled`。

## API

`GET /api/settings/configuration` 返回脱敏字段清单；`PATCH` 同地址接受 `values`、`reset`、`clear`、`revision`。`GET /api/settings` 读取启动状态；`PATCH /api/settings/port` 保存下次启动使用的 `web_port`。参数错误返回 HTTP 422，包含字段位置、错误类别和提示，不回显密钥等敏感输入。

## 录制重试保护

`recording_reconnect_max_attempts` 与 `recording_reconnect_max_elapsed_s` 分别限制连续失败次数和重试时长；默认 20 次 / 180 秒。单项为 0 时关闭该项，两项同时为 0 仍保留 20 次安全上限。只有实际媒体达到目标分段时长才视为恢复，短末片不会重置预算。永久录制错误暂停自动重新启动，需处理后手动恢复。诊断与最小日志采集见 [Portable 排错](../../packaging/portable/USER_GUIDE_ZH.md#反复显示录制异常)。

## ASR 与 LLM 有限等待

ASR 预算为 `min(asr_inference_max_timeout_s, asr_inference_base_timeout_s + 实测音频秒数 × asr_inference_timeout_rtf)`，覆盖资源等待、模型加载、调用、结果迭代与 IPC；音频标准化另有 300 秒上限且可取消。父进程一次预约可能用到的全部角色，避免跨进程资源死锁，因此兜底角色并发为 1 时也会限制整条管线并发。提高并发前需考虑每个模型槽独立占用的内存/显存。

LLM 每次 SDK 请求受 `llm_request_timeout_s` 限制，不再执行 SDK 隐式重试；业务空响应重试和服务商故障切换仍有明确次数。停机时同步 HTTP 可能在期限内继续收尾，任务/总结代数使其迟到结果不可写回。

默认单次生成整场总结，请求上限最多 32 次。主动启用分章后，录制原文跨度超过 6 小时或完整输入无法容纳时，系统先按小时生成并核验章节，再生成并核验总纲。此模式允许将请求上限手动提高至 64。无缓存的 24 个章节加总纲最低需要 50 次请求，另需预留修订和重试费用。时间线页面可展开已采用的章节并导出时间轴。切换开关不会重算已有有效结果。

开启分章后，如果已有总结未分章且原文跨度超过 6 小时，时间线会提示手动重新生成。关闭分章后，已有章节仍可查看和导出，页面也会提示。只有主动重新生成才会为这次设置变更发起模型请求，可能产生额外费用。

整场总结的请求次数和总期限在首次执行时固定，并跨分批、重启和自动重排保留。正常分批继续生成，不计为失败。额度耗尽后需要人工重新生成，单独调高全局参数不会自动追加旧操作的额度。已有成功节点可复用，已完成总结不因更换模型 Key 重新请求。更正连接 Key 后，尚未成功的鉴权失败解释可通过普通重试恢复。显示名称或无关设置的更改不会触发重新计费。

大模型路由可分别设置共享上下文、最大输入和最大输出，允许上限为 2097152 token。留空时，已核实的原厂端点与精确型号使用[模型容量目录](../reference/llm-capacity.md)。输出上限未核实时，本地默认使用 4096 token，可依据实际模型卡手动调整。已有数据库与环境变量中的显式设置保留。界面展示的容量还会受业务预算和完整请求剩余窗口约束。扩大输出额度可能增加思考时间、费用与内存。实际用量以服务返回值为准，超时仍独立生效。
