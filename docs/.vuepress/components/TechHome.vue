<script setup>
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'

const props = defineProps({
  repository: {
    type: String,
    default: 'StarGazerQQD/BiliLiveCut',
  },
})

const repoUrl = computed(() => `https://github.com/${props.repository}`)

const telemetryStages = [
  {
    id: 'ingest',
    num: '01',
    short: '录流切片',
    title: '直播流监听、故障转移与时间轴锚定',
    tag: 'REC / IMPORT',
    summary:
      '自动监测开播并按分段录制视频与实时弹幕，断流自动切换画质与线路；历史录播视频与弹幕文件也可直接导入同一场次时间轴。',
    metrics: [
      { label: 'INGEST MODE', value: 'FLV / HLS + 导入' },
      { label: 'SYNC ANCHOR', value: '毫秒级场次时钟' },
      { label: 'FAILOVER', value: '自动重连 / 降级' },
    ],
    markerX: 78,
  },
  {
    id: 'asr',
    num: '02',
    short: '语音转写',
    title: '多引擎本地与远程语音识别流水线',
    tag: 'FUN-ASR / QWEN3',
    summary:
      '默认搭载 Fun-ASR-Nano，按需切换 Qwen3-ASR 或远程转写服务；结合 VAD 语音活动检测与词级时间戳生成可回溯字幕证据。',
    metrics: [
      { label: 'PRIMARY ENGINE', value: 'Fun-ASR-Nano' },
      { label: 'ALTERNATIVES', value: 'Qwen3 / Remote' },
      { label: 'TIMESTAMPS', value: '句/词级精确对齐' },
    ],
    markerX: 172,
  },
  {
    id: 'radar',
    num: '03',
    short: '高光雷达',
    title: '弹幕密度 × 音频能量 × 语义多模态检测',
    tag: 'NATIVE SIMD',
    summary:
      '多路原生加速核与重复检测内核协同计算弹幕爆发、情绪梗词与音频起伏，融合 LLM 语义分析自动生成排序高光候选与场次摘要。',
    metrics: [
      { label: 'SIGNALS', value: '弹幕 + 音频 + 语义' },
      { label: 'KERNEL', value: 'Rust 扩展 · 静态链接 libsais' },
      { label: 'PEAK SCORE', value: '0.94 · 高能锁定' },
    ],
    markerX: 274,
  },
  {
    id: 'review',
    num: '04',
    short: '审片精剪',
    title: '独立 Web 工作台、波形微调与盲审协作',
    tag: 'EDITORIAL UI',
    summary:
      '在独立前端工作台回看原片上下文、弹幕证据与音频波形，支持多人领取、起止边界秒级微调、撤销与后台作业恢复。',
    metrics: [
      { label: 'BOUNDARY', value: '波形与字幕联动' },
      { label: 'WORKFLOW', value: '领取 / 盲审 / 撤销' },
      { label: 'PERSISTENCE', value: '持久化后台作业' },
    ],
    markerX: 356,
  },
  {
    id: 'publish',
    num: '05',
    short: '出片投稿',
    title: '字幕烧录、封面择优、多变体渲染与投稿清单',
    tag: 'FFMPEG / UPLOAD',
    summary:
      '自动烧录 ASS/SRT 字幕与弹幕、抽取高清晰度封面、按需拼接合集章节卡，导出完整投稿清单并支持接入自动上传模块。',
    metrics: [
      { label: 'PIPELINE', value: '字幕 + 封面 + 合集' },
      { label: 'HARDWARE', value: 'CPU / 硬编可选' },
      { label: 'DELIVERY', value: '清单导出 / 自动投稿' },
    ],
    markerX: 422,
  },
]

const activeStageIndex = ref(2)
const activeStage = computed(() => telemetryStages[activeStageIndex.value])

// Deterministic waveform & danmaku density bars for SSR parity
const waveformBars = [
  14, 18, 22, 16, 26, 34, 24, 19, 28, 42, 31, 22, 18, 25, 36, 48, 38, 24, 29,
  54, 72, 86, 68, 44, 32, 26, 38, 52, 64, 46, 28, 22, 30, 44, 58, 76, 62, 39,
  26, 21, 33, 47, 36, 24, 18, 22,
]

const architectureNodes = [
  {
    step: 'STAGE 01',
    title: '直播源与导入',
    sub: 'Bilibili / 插件源 / 本地录播',
    detail:
      '通过标准化 LiveSource 插件契约与录播导入管线统一采集视频、弹幕档案和元数据，天然支持多源扩展与断流自动恢复。',
    link: '/features/recording.html',
    linkText: '查看录制与弹幕机制',
  },
  {
    step: 'STAGE 02',
    title: '语音转写与整理',
    sub: 'VAD / Fun-ASR / Qwen3 / LLM',
    detail:
      '在独立任务队列中完成音频提取、静音切分、本地或远程语音识别与可选 LLM 语义整理，保留完整证据链供后续核验。',
    link: '/features/asr.html',
    linkText: '查看转写与模型配置',
  },
  {
    step: 'STAGE 03',
    title: '原生核高光分析',
    sub: 'Rust / libsais / 热点检测器',
    detail:
      '将热点窗口统计、Aho-Corasick 梗词匹配、周期重复检测与聚类相似度下沉至原生加速边界，无扩展时自动无缝回退纯 Python 实现。',
    link: '/reference/native-acceleration.html',
    linkText: '查看原生加速边界',
  },
  {
    step: 'STAGE 04',
    title: '时间线与知识库',
    sub: '整场总结 / 互动检索 / 主题合集',
    detail:
      '围绕场次时间轴沉淀整场总结、弹幕互动关系与跨场次知识词条，让剪辑决策有据可查并支持按主题编排合集。',
    link: '/development/architecture.html',
    linkText: '查看任务执行与发布架构',
  },
  {
    step: 'STAGE 05',
    title: 'Web 审片工作台',
    sub: 'React SPA / 波形微调 / 角色鉴权',
    detail:
      '前后端分离的独立控制台，内置管理员与审核员权限隔离、表单草稿保护、SSE 状态推送与长耗时后台作业状态追踪。',
    link: '/features/workspace.html',
    linkText: '查看 Web 工作台指南',
  },
  {
    step: 'STAGE 06',
    title: '渲染出片与发布',
    sub: 'FFmpeg / 字幕封面 / 投稿状态机',
    detail:
      '支持片头片尾标题卡、字幕与弹幕烧录、多规格变体与合集渲染，配合显式发布状态机与人工核对兜底保障投稿可靠。',
    link: '/features/review-render.html',
    linkText: '查看审核、字幕与剪辑',
  },
]

const selectedNodeIndex = ref(2)
const selectedNode = computed(() => architectureNodes[selectedNodeIndex.value])

const deployTargets = [
  {
    id: 'source',
    label: 'Python 源码',
    badge: '跨平台',
    title: 'Windows / macOS / Linux 源码快速启动',
    desc: '准备 uv、Python 3.12、Node.js 24、FFmpeg / FFprobe 和 Rust、C 编译工具。在项目根目录执行以下命令。',
    bullets: [
      '仅在缺少 .env 时，从 .env.example 复制一份。远程访问前先设置 ADMIN_PASSWORD',
      '示例安装 Web 控制台和录制依赖，转写与大模型分析依赖按需另装',
      '启动后访问 http://127.0.0.1:8000 添加直播间或导入录播',
    ],
    shellLabel: 'bash · uv + frontend',
    code: `uv sync --locked --no-dev --extra web
npm --prefix frontend ci
npm --prefix frontend run build
uv run --no-sync blc init
uv run --no-sync blc start --host 127.0.0.1 --port 8000`,
    notePrefix: '需要本地转写与 LLM 分析时，请按',
    noteLinkText: '完整安装说明',
    noteLink: '/guide/source.html#按需安装转写与分析依赖',
    noteSuffix: '补充可选依赖与模型配置；管理员登录与 Bilibili 扫码登录相互独立。',
    guideLink: '/guide/source.html',
    guideText: '阅读源码部署指南',
  },
  {
    id: 'portable',
    label: 'Windows Portable',
    badge: 'Full / Lite',
    title: 'Windows 桌面便携版',
    desc: '从 Release 选择一种安装包。Full 下载 ZIP 并完整解压，Lite 下载单个 EXE。启动后按窗口提示访问控制台。',
    bullets: [
      'Full 自带 Python、FFmpeg 和运行依赖，在解压目录运行 BiliLiveCut-Portable.exe',
      'Lite 需自备 Python 3.11 或 3.12、FFmpeg 和 FFprobe，双击 BiliLiveCut-Portable-Lite-*.exe 联网安装依赖',
      '本地转写模型需另行准备，可导入离线引擎包或按向导下载',
    ],
    shellLabel: 'PowerShell · Full 解压目录',
    code: '.\\BiliLiveCut-Portable.exe',
    notePrefix: '升级旧版便携包前请先停止服务并备份整个运行目录，详见',
    noteLinkText: 'Windows Portable 使用指南',
    noteLink: '/guide/portable.html',
    noteSuffix: '。',
    guideLink: '/guide/portable.html',
    guideText: '查看 Windows Portable 文档',
  },
  {
    id: 'docker',
    label: 'Docker 容器',
    badge: '持久化隔离',
    title: '使用 Docker Compose 部署',
    desc: '在项目根目录使用支持 --wait 的 Docker Compose v2。示例保留已有 .env，使用仓库提供的 Compose 文件。',
    bullets: [
      '宿主机的 storage 目录挂载到 /data，需允许容器用户（UID/GID 1000）读写',
      '启动后访问 http://localhost:8000，端口和目录映射在 compose.yaml 中设置',
      '首次未设置 ADMIN_PASSWORD 时，从 app 日志获取一次性初始化码。已设密码时直接登录',
    ],
    shellLabel: 'bash · docker compose',
    code: `test -f .env || cp .env.example .env
mkdir -p storage
docker compose -f packaging/docker/compose.yaml up --build -d --wait --wait-timeout 180
docker compose -f packaging/docker/compose.yaml logs --tail=100 app`,
    notePrefix: '详细卷映射、首次管理员初始化与安全策略见',
    noteLinkText: 'Docker 容器部署说明',
    noteLink: '/guide/docker.html',
    noteSuffix: '。',
    guideLink: '/guide/docker.html',
    guideText: '查看 Docker 部署指南',
  },
  {
    id: 'linux',
    label: 'Linux 无头服务器',
    badge: 'SSH 隧道',
    title: '在无桌面 Linux 服务器上启动',
    desc: '按指南准备 uv、Python 3.12、Node.js 24、FFmpeg / FFprobe 和 Rust、C 编译工具。在项目根目录准备好 .env 后再执行命令。',
    bullets: [
      '仅在缺少 .env 时，从 .env.example 复制一份。启动前设置非空 ADMIN_PASSWORD',
      '只需录制和管理时，可省略 --extra asr-all --extra llm',
      '服务在前台运行。保持终端打开，在自己的电脑上建立 SSH 隧道，再访问 http://127.0.0.1:8000',
    ],
    shellLabel: 'bash · headless linux',
    code: `uv sync --locked --no-dev --extra web --extra asr-all --extra llm
npm --prefix frontend ci
npm --prefix frontend run build
uv run --no-sync blc init
uv run --no-sync blc start --host 127.0.0.1 --port 8000`,
    notePrefix: '系统依赖、模型准备与 SSH 隧道命令见',
    noteLinkText: 'Linux 无头服务器部署指南',
    noteLink: '/guide/linux.html',
    noteSuffix: '。',
    guideLink: '/guide/linux.html',
    guideText: '查看 Linux 服务器指南',
  },
]

const activeDeployId = ref('source')
const activeDeploy = computed(
  () =>
    deployTargets.find((item) => item.id === activeDeployId.value) ??
    deployTargets[0],
)

const copiedId = ref('')
async function copyCommand(item) {
  try {
    await navigator.clipboard.writeText(item.code)
    copiedId.value = item.id
    window.setTimeout(() => {
      if (copiedId.value === item.id) copiedId.value = ''
    }, 1800)
  } catch {
    copiedId.value = ''
  }
}

const plugins = [
  {
    name: 'BiliLiveCut_Highlight',
    kind: 'SCORING PLUGIN',
    capability: 'highlight_scorer',
    desc: '结合转写、弹幕与音频特征评估候选片段，支持使用人工审核反馈持续训练模型，让评分模型贴近你的专属选片偏好。',
    href: 'https://github.com/StarGazerQQD/BiliLiveCut_Highlight',
  },
  {
    name: 'BiliLiveCut_DouyinCompatibility',
    kind: 'LIVE SOURCE PLUGIN',
    capability: 'live_source',
    desc: '提供抖音直播间解析、开播检测与取流接入，无缝复用主程序的录制、转写、高光分析与切片流水线（当前不采集抖音弹幕）。',
    href: 'https://github.com/StarGazerQQD/BiliLiveCut_DouyinCompatibility',
  },
  {
    name: 'BiliLiveCut_inaSpeech',
    kind: 'AUDIO CLASSIFIER',
    capability: 'highlight_scorer',
    desc: '转写后通过高光评分接口调用独立推理服务，识别语音、音乐、噪声和静音区间。使用 shadow 模式保留宿主评分。',
    href: 'https://github.com/StarGazerQQD/BiliLiveCut_inaSpeech',
  },
]

const openSlotTags = [
  'live_source 新直播平台',
  'highlight_scorer 自定义评分',
  '独立 AI 推理桥接',
  '自动 Web 配置页',
  '& more...',
]

const sdkSnippets = [
  {
    id: 'manifest',
    label: 'plugin.json',
    code: `{
  "id": "my-plugin",
  "name": "我的扩展模块",
  "version": "1.0.0",
  "api_version": "1",
  "entrypoint": "main.py:Plugin",
  "settings_page": true,
  "capabilities": []
}`,
  },
  {
    id: 'entry',
    label: 'main.py',
    code: `from app.plugins import BasePlugin, PluginContext, PluginSetting

class Plugin(BasePlugin):
    settings_schema = (
        PluginSetting(
            key="endpoint",
            label="服务地址",
            default="http://127.0.0.1:9000",
        ),
    )

    def on_enable(self, context: PluginContext) -> None:
        self.context = context`,
  },
]

const activeSdkSnippetId = ref('manifest')
const activeSdkSnippet = computed(
  () =>
    sdkSnippets.find((item) => item.id === activeSdkSnippetId.value) ??
    sdkSnippets[0],
)

const quickLinks = [
  {
    title: '安装方式导览',
    desc: '对比 Windows Portable、Docker、Linux 服务器与源码四种运行方案。',
    to: '/guide/installation.html',
  },
  {
    title: '录播导入与恢复',
    desc: '直接导入本地录播视频与弹幕文件，支持大文件分片续传与分析。',
    to: '/features/imports.html',
  },
  {
    title: '全量配置参考',
    desc: '查看环境变量、配置中心热更新策略、录制与模型路由高级参数。',
    to: '/guide/configuration.html',
  },
  {
    title: 'Web 页面开发与验证',
    desc: '基于 React 19 + OpenAPI 强类型契约修改与测试独立控制台。',
    to: '/development/frontend.html',
  },
  {
    title: '故障排查与排错指南',
    desc: '快速定位录制断流、转写异常、高光未命中与导出报错等常见问题。',
    to: '/features/troubleshooting.html',
  },
  {
    title: '当前更新与历史归档',
    desc: '查阅当前版本变更记录、Schema 约束与完整历史版本索引。',
    to: '/releases/current.html',
  },
]
</script>

<template>
  <div class="blc-home">
    <div class="blc-backdrop" aria-hidden="true">
      <div class="blc-backdrop-grid" />
      <div class="blc-aurora blc-aurora-cyan" />
      <div class="blc-aurora blc-aurora-violet" />
    </div>

    <!-- Section 1: Hero + Interactive Broadcast Telemetry Deck -->
    <section class="blc-hero">
      <div class="blc-shell blc-hero-grid">
        <div>
          <div class="blc-status-pill">
            <span class="blc-live-dot" aria-hidden="true" />
            <span>LIVE SIGNAL TO CLIP · AUTOMATED STUDIO ENGINE</span>
          </div>

          <h1 class="blc-hero-title">BiliLiveCut</h1>
          <p class="blc-hero-tagline">从直播录播到高光成片的智能剪辑引擎</p>
          <p class="blc-hero-lead">
            集成自动开播录制、多引擎语音转写、原生核多模态高光雷达、独立 Web
            审片工作台与 FFmpeg 字幕封面出片，将数小时直播内容高效转化为可发布切片。
          </p>

          <div class="blc-hero-actions">
            <RouterLink class="blc-btn blc-btn-primary" to="/guide/quick-start.html">
              <span>快速开始</span>
              <span aria-hidden="true">→</span>
            </RouterLink>
            <RouterLink class="blc-btn blc-btn-secondary" to="/guide/installation.html">
              <span>安装部署</span>
            </RouterLink>
            <a
              class="blc-btn blc-btn-secondary"
              :href="repoUrl"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span>GitHub</span>
              <span aria-hidden="true">↗</span>
            </a>
          </div>

          <div class="blc-hero-stack" aria-label="核心技术栈">
            <span class="blc-chip">Python 3.12</span>
            <span class="blc-chip">Rust 扩展 · 静态链接 libsais</span>
            <span class="blc-chip">Fun-ASR · Qwen3-ASR</span>
            <span class="blc-chip">FFmpeg · libass</span>
            <span class="blc-chip">React Web 控制台</span>
          </div>
        </div>

        <!-- Interactive Telemetry Console -->
        <div class="blc-console" role="region" aria-label="BiliLiveCut 流水线遥测演示">
          <div class="blc-console-bar">
            <div class="blc-console-dots" aria-hidden="true">
              <span />
              <span />
              <span />
            </div>
            <span class="blc-console-title">BLC://TELEMETRY.PIPELINE</span>
            <span class="blc-console-rec">
              <span class="blc-live-dot" aria-hidden="true" />
              <span>PIPELINE ONLINE</span>
            </span>
          </div>

          <div class="blc-console-body">
            <div class="blc-radar-frame">
              <div class="blc-radar-meta">
                <span>SESSION #2048 · MULTIMODAL SIGNAL BUS</span>
                <span class="blc-radar-badge">
                  STAGE {{ activeStage.num }} · {{ activeStage.tag }}
                </span>
              </div>

              <svg
                class="blc-radar-svg"
                viewBox="0 0 460 124"
                fill="none"
                xmlns="http://www.w3.org/2000/svg"
                role="img"
                aria-label="多模态高光波形与弹幕脉冲时间轴示意图"
              >
                <defs>
                  <linearGradient id="blcBarGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="#00e5ff" stop-opacity="0.95" />
                    <stop offset="100%" stop-color="#00aeec" stop-opacity="0.18" />
                  </linearGradient>
                  <linearGradient id="blcPeakGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="#10f5a8" stop-opacity="1" />
                    <stop offset="100%" stop-color="#00e5ff" stop-opacity="0.28" />
                  </linearGradient>
                  <linearGradient id="blcCurveGrad" x1="0" y1="0" x2="460" y2="0" gradientUnits="userSpaceOnUse">
                    <stop offset="0%" stop-color="#00e5ff" />
                    <stop offset="50%" stop-color="#10f5a8" />
                    <stop offset="100%" stop-color="#a78bfa" />
                  </linearGradient>
                  <linearGradient id="blcScanGrad" x1="0" y1="0" x2="46" y2="0" gradientUnits="userSpaceOnUse">
                    <stop offset="0%" stop-color="#00e5ff" stop-opacity="0" />
                    <stop offset="100%" stop-color="#00e5ff" stop-opacity="0.22" />
                  </linearGradient>
                </defs>

                <!-- Horizontal telemetry grid lines -->
                <line x1="0" y1="24" x2="460" y2="24" class="blc-radar-grid-line" stroke-dasharray="3 4" />
                <line x1="0" y1="58" x2="460" y2="58" class="blc-radar-grid-line" stroke-dasharray="3 4" />
                <line x1="0" y1="92" x2="460" y2="92" class="blc-radar-grid-line" />

                <!-- Highlight Candidate Window Band -->
                <rect x="188" y="10" width="52" height="82" rx="4" fill="#10f5a8" fill-opacity="0.09" stroke="#10f5a8" stroke-opacity="0.35" stroke-dasharray="3 3" />
                <rect x="334" y="14" width="44" height="78" rx="4" fill="#8b5cf6" fill-opacity="0.11" stroke="#a78bfa" stroke-opacity="0.35" stroke-dasharray="3 3" />

                <!-- Audio + Danmaku spectrum bars -->
                <g>
                  <rect
                    v-for="(h, idx) in waveformBars"
                    :key="idx"
                    :x="6 + idx * 9.8"
                    :y="92 - h * 0.84"
                    width="5.2"
                    :height="h * 0.84"
                    rx="2.6"
                    :fill="h >= 62 ? 'url(#blcPeakGrad)' : 'url(#blcBarGrad)'"
                    :opacity="h >= 62 ? 0.98 : 0.72"
                  />
                </g>

                <!-- Semantic fusion curve -->
                <path
                  d="M8 82 C 56 76, 84 66, 118 58 C 154 50, 186 24, 214 18 C 244 14, 266 54, 294 48 C 322 42, 342 26, 358 24 C 384 22, 412 64, 452 72"
                  stroke="url(#blcCurveGrad)"
                  stroke-width="2.2"
                  stroke-linecap="round"
                  fill="none"
                />

                <!-- Animated scan beam -->
                <g class="blc-scanline">
                  <rect x="-46" y="4" width="46" height="90" fill="url(#blcScanGrad)" />
                  <line x1="0" y1="4" x2="0" y2="94" stroke="#00e5ff" stroke-opacity="0.65" stroke-width="1.2" />
                </g>

                <!-- Active Stage Playhead -->
                <line
                  :x1="activeStage.markerX"
                  y1="6"
                  :x2="activeStage.markerX"
                  y2="98"
                  stroke="#10f5a8"
                  stroke-width="1.6"
                />
                <circle :cx="activeStage.markerX" cy="18" r="4.5" fill="#10f5a8" />
                <circle :cx="activeStage.markerX" cy="18" r="9" fill="#10f5a8" fill-opacity="0.22" />

                <!-- Timecode axis -->
                <text x="6" y="114" class="blc-radar-tc" font-size="9.5" font-family="monospace">00:00:00</text>
                <text x="114" y="114" class="blc-radar-tc" font-size="9.5" font-family="monospace">00:42:15</text>
                <text x="200" y="114" class="blc-radar-tc-peak" font-size="9.5" font-family="monospace">01:14:22 ★</text>
                <text x="332" y="114" class="blc-radar-tc-violet" font-size="9.5" font-family="monospace">02:08:40 ★</text>
                <text x="412" y="114" class="blc-radar-tc" font-size="9.5" font-family="monospace">03:00:00</text>
              </svg>
            </div>

            <!-- Interactive Stage Switcher -->
            <div class="blc-stage-tabs" role="tablist" aria-label="选择流水线阶段查看遥测详情">
              <button
                v-for="(stage, idx) in telemetryStages"
                :key="stage.id"
                type="button"
                role="tab"
                class="blc-stage-tab"
                :class="{ 'is-active': idx === activeStageIndex }"
                :aria-selected="idx === activeStageIndex"
                @click="activeStageIndex = idx"
              >
                <span class="blc-stage-num">{{ stage.num }}</span>
                <span class="blc-stage-name">{{ stage.short }}</span>
              </button>
            </div>

            <!-- Stage Readout -->
            <div class="blc-telemetry-readout">
              <div class="blc-telemetry-top">
                <span class="blc-telemetry-heading">{{ activeStage.title }}</span>
                <span class="blc-telemetry-tag">{{ activeStage.tag }}</span>
              </div>
              <p class="blc-telemetry-summary">{{ activeStage.summary }}</p>
              <div class="blc-telemetry-metrics">
                <div
                  v-for="metric in activeStage.metrics"
                  :key="metric.label"
                  class="blc-metric-cell"
                >
                  <span class="blc-metric-label">{{ metric.label }}</span>
                  <span class="blc-metric-value">{{ metric.value }}</span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Section 2: Core Capabilities Bento Grid -->
    <section class="blc-section">
      <div class="blc-shell">
        <div class="blc-section-head">
          <span class="blc-eyebrow">CORE SUBSYSTEMS</span>
          <h2 class="blc-section-title">面向长直播场景设计的四大核心能力</h2>
          <p class="blc-section-desc">
            从实时取流、语音识别、多模态高光定位到可控审片与出片，每个环节均提供清晰的模块边界、可观测状态与失败恢复机制。
          </p>
        </div>

        <div class="blc-bento">
          <article class="blc-card blc-bento-wide">
            <div>
              <div class="blc-card-top">
                <span class="blc-card-icon" aria-hidden="true">
                  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="12" cy="12" r="2.5" />
                    <path d="M16.24 7.76a6 6 0 0 1 0 8.48" />
                    <path d="M7.76 16.24a6 6 0 0 1 0-8.48" />
                    <path d="M19.07 4.93a10 10 0 0 1 0 14.14" />
                    <path d="M4.93 19.07a10 10 0 0 1 0-14.14" />
                  </svg>
                </span>
                <span class="blc-card-code">SYS.01 // INGEST</span>
              </div>
              <h3 class="blc-card-title">直播自动录制与本地录播导入</h3>
              <p class="blc-card-desc">
                自动检测直播间开播并分段录制高清流与实时弹幕，断流或线路异常时自动故障转移；已有本地视频与弹幕文件可直接导入同一工作台继续分析与出片。
              </p>
              <div class="blc-card-specs">
                <span class="blc-spec-pill">自动开播监测</span>
                <span class="blc-spec-pill">画质/线路容灾</span>
                <span class="blc-spec-pill">大文件续传导入</span>
              </div>
            </div>
            <RouterLink class="blc-card-link" to="/features/imports.html">
              <span>了解录制与导入管线</span>
              <span aria-hidden="true">→</span>
            </RouterLink>
          </article>

          <article class="blc-card blc-bento-narrow">
            <div>
              <div class="blc-card-top">
                <span class="blc-card-icon" aria-hidden="true">
                  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z" />
                    <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
                    <line x1="12" y1="19" x2="12" y2="22" />
                  </svg>
                </span>
                <span class="blc-card-code">SYS.02 // ASR</span>
              </div>
              <h3 class="blc-card-title">多引擎语音转写</h3>
              <p class="blc-card-desc">
                默认使用 Fun-ASR-Nano 本地转写，可按硬件条件自由切换 Qwen3-ASR 或远程转写服务，保留词级时间轴供字幕对齐与原文溯源。
              </p>
              <div class="blc-card-specs">
                <span class="blc-spec-pill">Fun-ASR-Nano</span>
                <span class="blc-spec-pill">Qwen3-ASR</span>
                <span class="blc-spec-pill">远程 API 路由</span>
              </div>
            </div>
            <RouterLink class="blc-card-link" to="/features/asr.html">
              <span>查看转写与模型说明</span>
              <span aria-hidden="true">→</span>
            </RouterLink>
          </article>

          <article class="blc-card blc-bento-narrow">
            <div>
              <div class="blc-card-top">
                <span class="blc-card-icon" aria-hidden="true">
                  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M2 12h3l2.5-7 4 14 3.5-10 2.5 5H22" />
                  </svg>
                </span>
                <span class="blc-card-code">SYS.03 // RADAR</span>
              </div>
              <h3 class="blc-card-title">多模态高光雷达与审片</h3>
              <p class="blc-card-desc">
                融合弹幕密度、情绪词匹配、音频能量起伏与语义线索生成候选片段，在时间线与审片工作台中完成核验与边界微调。
              </p>
              <div class="blc-card-specs">
                <span class="blc-spec-pill">热点检测器</span>
                <span class="blc-spec-pill">波形边界精调</span>
                <span class="blc-spec-pill">盲审与撤销</span>
              </div>
            </div>
            <RouterLink class="blc-card-link" to="/reference/hotspot-detector.html">
              <span>深入热点检测原理</span>
              <span aria-hidden="true">→</span>
            </RouterLink>
          </article>

          <article class="blc-card blc-bento-wide">
            <div>
              <div class="blc-card-top">
                <span class="blc-card-icon" aria-hidden="true">
                  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                    <rect x="4" y="4" width="16" height="16" rx="2" />
                    <rect x="9" y="9" width="6" height="6" />
                    <path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3" />
                  </svg>
                </span>
                <span class="blc-card-code">SYS.04 // NATIVE &amp; RENDER</span>
              </div>
              <h3 class="blc-card-title">原生加速核、剪辑出片与插件扩展</h3>
              <p class="blc-card-desc">
                热路径统计、Aho-Corasick 词匹配与任意周期重复检测运行于原生加速模块；支持字幕弹幕烧录、智能封面与合集输出，并可通过插件扩展新直播源与评分算法。
              </p>
              <div class="blc-card-specs">
                <span class="blc-spec-pill">原生 CPU 核</span>
                <span class="blc-spec-pill">字幕 / 封面 / 合集</span>
                <span class="blc-spec-pill">开放插件接口</span>
              </div>
            </div>
            <RouterLink class="blc-card-link" to="/development/plugins.html">
              <span>探索插件与扩展体系</span>
              <span aria-hidden="true">→</span>
            </RouterLink>
          </article>
        </div>
      </div>
    </section>

    <!-- Section 3: Interactive Pipeline Topology -->
    <section class="blc-section">
      <div class="blc-shell">
        <div class="blc-section-head">
          <span class="blc-eyebrow">SYSTEM TOPOLOGY</span>
          <h2 class="blc-section-title">端到端可观测数据处理总线</h2>
          <p class="blc-section-desc">
            点击任意处理节点查看对应的模块边界与技术参考文档，所有异步阶段均通过持久化状态机驱动，重启后可精确恢复。
          </p>
        </div>

        <div class="blc-arch-panel">
          <div class="blc-bus-track" role="tablist" aria-label="系统架构数据流节点">
            <button
              v-for="(node, idx) in architectureNodes"
              :key="node.step"
              type="button"
              role="tab"
              class="blc-bus-node"
              :class="{ 'is-selected': idx === selectedNodeIndex }"
              :aria-selected="idx === selectedNodeIndex"
              @click="selectedNodeIndex = idx"
            >
              <span class="blc-bus-step">{{ node.step }}</span>
              <span class="blc-bus-title">{{ node.title }}</span>
              <span class="blc-bus-sub">{{ node.sub }}</span>
            </button>
          </div>

          <div class="blc-bus-detail">
            <div class="blc-bus-detail-copy">
              <h3>{{ selectedNode.step }} · {{ selectedNode.title }}</h3>
              <p>{{ selectedNode.detail }}</p>
            </div>
            <RouterLink class="blc-btn blc-btn-secondary" :to="selectedNode.link">
              <span>{{ selectedNode.linkText }}</span>
              <span aria-hidden="true">→</span>
            </RouterLink>
          </div>
        </div>
      </div>
    </section>

    <!-- Section 4: Interactive Deployment Command Deck -->
    <section class="blc-section">
      <div class="blc-shell">
        <div class="blc-section-head">
          <span class="blc-eyebrow">DEPLOY MATRIX</span>
          <h2 class="blc-section-title">选择适合你的运行方式</h2>
          <p class="blc-section-desc">
            无论是在 Windows 个人主机、家庭 NAS / Docker 还是无头 Linux 服务器上运行，都提供一致的 Web 控制台与数据模型。
          </p>
        </div>

        <div class="blc-deploy-deck">
          <div class="blc-deploy-tabs" role="tablist" aria-label="切换部署方式">
            <button
              v-for="item in deployTargets"
              :key="item.id"
              type="button"
              role="tab"
              class="blc-deploy-tab"
              :class="{ 'is-active': item.id === activeDeployId }"
              :aria-selected="item.id === activeDeployId"
              @click="activeDeployId = item.id"
            >
              <span>{{ item.label }}</span>
              <span class="blc-deploy-badge">{{ item.badge }}</span>
            </button>
          </div>

          <div class="blc-deploy-body">
            <div class="blc-deploy-info">
              <h3>{{ activeDeploy.title }}</h3>
              <p>{{ activeDeploy.desc }}</p>
              <ul class="blc-deploy-list">
                <li v-for="bullet in activeDeploy.bullets" :key="bullet">{{ bullet }}</li>
              </ul>
              <RouterLink class="blc-btn blc-btn-primary" :to="activeDeploy.guideLink">
                <span>{{ activeDeploy.guideText }}</span>
                <span aria-hidden="true">→</span>
              </RouterLink>
            </div>

            <div class="blc-terminal">
              <div class="blc-terminal-head">
                <span>{{ activeDeploy.shellLabel }}</span>
                <button
                  type="button"
                  class="blc-copy-btn"
                  @click="copyCommand(activeDeploy)"
                >
                  {{ copiedId === activeDeploy.id ? '已复制 ✓' : '复制命令' }}
                </button>
              </div>
              <pre><code>{{ activeDeploy.code }}</code></pre>
              <div class="blc-terminal-note">
                {{ activeDeploy.notePrefix }}
                <RouterLink :to="activeDeploy.noteLink">{{ activeDeploy.noteLinkText }}</RouterLink>
                {{ activeDeploy.noteSuffix }}
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Section 5: Plugin Ecosystem -->
    <section class="blc-section">
      <div class="blc-shell">
        <div class="blc-section-head">
          <span class="blc-eyebrow">PLUGIN ECOSYSTEM</span>
          <h2 class="blc-section-title">模块化插件扩展生态</h2>
          <p class="blc-section-desc">
            按需安装独立扩展仓库，或在开放的 Plugin API v1 上开发属于你的专属模块——无需修改主程序，即可接入新直播平台、定制高光评分或桥接专业推理服务。
          </p>
        </div>

        <div class="blc-plugin-grid">
          <article v-for="plugin in plugins" :key="plugin.name" class="blc-card">
            <div>
              <div class="blc-plugin-top">
                <span class="blc-plugin-meta">{{ plugin.kind }}</span>
                <span class="blc-plugin-cap">{{ plugin.capability }}</span>
              </div>
              <h3 class="blc-card-title">{{ plugin.name }}</h3>
              <p class="blc-card-desc">{{ plugin.desc }}</p>
            </div>
            <a
              class="blc-card-link"
              :href="plugin.href"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span>访问插件仓库</span>
              <span aria-hidden="true">↗</span>
            </a>
          </article>

          <!-- Open Slot: And More / Build Your Own -->
          <article class="blc-card blc-card-slot">
            <div>
              <div class="blc-plugin-top">
                <span class="blc-slot-eyebrow">OPEN SLOT // &amp; MORE</span>
                <span class="blc-slot-plus" aria-hidden="true">+</span>
              </div>
              <h3 class="blc-card-title">And More · 构建你的专属模块</h3>
              <p class="blc-card-desc">
                开放扩展槽位面向所有使用者。无论是对接其他直播平台、训练个人高光评分模型，还是串联外部 AI 服务，都能像插拔积木一样接入主流水线。
              </p>
              <div class="blc-slot-tags">
                <span
                  v-for="tag in openSlotTags"
                  :key="tag"
                  class="blc-slot-tag"
                >
                  {{ tag }}
                </span>
              </div>
            </div>
            <div class="blc-slot-actions">
              <a
                class="blc-card-link"
                :href="`${repoUrl}/tree/main/plugin`"
                target="_blank"
                rel="noopener noreferrer"
              >
                <span>查看官方示例模板</span>
                <span aria-hidden="true">↗</span>
              </a>
              <a
                class="blc-slot-secondary-link"
                :href="`${repoUrl}/issues`"
                target="_blank"
                rel="noopener noreferrer"
              >
                <span>分享社区模块</span>
                <span aria-hidden="true">↗</span>
              </a>
            </div>
          </article>
        </div>

        <!-- Open Plugin SDK Quickstart Strip -->
        <div class="blc-sdk-panel">
          <div class="blc-sdk-copy">
            <span class="blc-eyebrow">OPEN PLUGIN SDK · API v1</span>
            <h3 class="blc-sdk-title">编写并加载你的第一个扩展</h3>
            <p class="blc-sdk-desc">
              插件与主程序在同一进程中运行。请先审查来源，重新扫描可能自动加载此前已启用的插件。
            </p>
            <ol class="blc-sdk-steps">
              <li>将示例的 <code>plugin.json</code> 和 <code>main.py</code> 放入默认目录 <code>storage/plugins/my-plugin/</code></li>
              <li>通过 <code>PluginSetting</code> 声明表单字段。密码在页面隐藏回显，在本地数据库中未加密</li>
              <li>进入「设置中心 → 插件中心」，点击「重新扫描」。首次点击「启用」并成功加载后，打开「插件设置 → 编辑设置」</li>
            </ol>
            <div class="blc-sdk-btns">
              <RouterLink class="blc-btn blc-btn-primary" to="/development/plugin-development.html">
                <span>阅读插件开发入门</span>
                <span aria-hidden="true">→</span>
              </RouterLink>
              <RouterLink class="blc-btn blc-btn-secondary" to="/development/plugins.html">
                <span>接口契约参考</span>
              </RouterLink>
              <RouterLink class="blc-btn blc-btn-secondary" to="/development/live-sources.html">
                <span>直播源契约</span>
              </RouterLink>
            </div>
          </div>

          <div class="blc-terminal blc-sdk-terminal">
            <div class="blc-terminal-head">
              <div class="blc-sdk-tabs" role="tablist" aria-label="插件最小模板示例">
                <button
                  v-for="snippet in sdkSnippets"
                  :key="snippet.id"
                  type="button"
                  role="tab"
                  class="blc-sdk-tab"
                  :class="{ 'is-active': activeSdkSnippetId === snippet.id }"
                  :aria-selected="activeSdkSnippetId === snippet.id"
                  @click="activeSdkSnippetId = snippet.id"
                >
                  {{ snippet.label }}
                </button>
              </div>
              <button
                type="button"
                class="blc-copy-btn"
                @click="copyCommand({ id: `sdk-${activeSdkSnippet.id}`, code: activeSdkSnippet.code })"
              >
                {{ copiedId === `sdk-${activeSdkSnippet.id}` ? '已复制 ✓' : '复制模板' }}
              </button>
            </div>
            <pre><code>{{ activeSdkSnippet.code }}</code></pre>
            <div class="blc-terminal-note">
              完整 JSON Schema 见
              <a
                :href="`${repoUrl}/blob/main/plugin/manifest.schema.json`"
                target="_blank"
                rel="noopener noreferrer"
              >manifest.schema.json ↗</a>，直播源独立示例见
              <a
                :href="`${repoUrl}/tree/main/plugin/live-source-example`"
                target="_blank"
                rel="noopener noreferrer"
              >live-source-example ↗</a>。
            </div>
          </div>
        </div>

        <p class="blc-plugin-footnote">
          安装步骤、依赖与兼容要求见各插件仓库；Highlight 与 inaSpeech 共享高光评分插件入口，需择一启用。
        </p>
      </div>
    </section>

    <!-- Section 6: Quick Navigation Matrix + Alpha Notice -->
    <section class="blc-section">
      <div class="blc-shell">
        <div class="blc-section-head">
          <span class="blc-eyebrow">DOCUMENTATION INDEX</span>
          <h2 class="blc-section-title">快速直达核心文档</h2>
        </div>

        <div class="blc-nav-grid">
          <RouterLink
            v-for="item in quickLinks"
            :key="item.to"
            class="blc-nav-tile"
            :to="item.to"
          >
            <span class="blc-nav-tile-title">
              <span>{{ item.title }}</span>
              <span aria-hidden="true">→</span>
            </span>
            <span class="blc-nav-tile-desc">{{ item.desc }}</span>
          </RouterLink>
        </div>

        <div class="blc-alpha-notice" role="note" aria-label="Alpha 版本升级提示">
          <div class="blc-alpha-copy">
            <div class="blc-alpha-badge">ALPHA UPGRADE PROTOCOL</div>
            <p>
              升级前请先停止服务并备份完整运行目录。数据库按格式版本、模型指纹、实际结构与约束严格校验，完整通过时可复用原数据；不兼容的数据库会原样保留并拒绝启动。
            </p>
          </div>
          <RouterLink
            class="blc-btn blc-btn-secondary"
            to="/guide/installation.html#升级前保留旧环境"
          >
            <span>查看升级保留指南</span>
            <span aria-hidden="true">→</span>
          </RouterLink>
        </div>
      </div>
    </section>
  </div>
</template>
