# 原生加速模块

适用版本为 `0.2.1-alpha`。

本版原生扩展业务接口为第 3 版，升级后请重新构建。叙事预览、SRT 和样式字幕共用断句规则，ASS 事件按百分之一秒取整，保留转义和控制字符过滤。孤立代理码点、负时间或超大时间交由 Python 参考实现处理。关键词、梗词和弹幕统计支持一次性迭代器。传入字节时按 UTF-8 严格解码，非法字节会触发解码错误。小数时间分桶遵循 Python 浮点整除，非正波形分辨率返回空列表，字幕显示时长不能为负数。

在 Web 控制台打开「运行状态 → 原生加速与模型下载」，可查看匹配、字幕、重复检测、聚类和弹幕各自使用的后端。若日志报告业务接口版本不匹配，请停止使用该源码目录的进程，备份原有扩展后，在项目根目录执行 `uv run --no-sync python tools/native/build_rust.py --prune-stale`。此命令需要 Rust 工具链，会清理该目录内过时的扩展。重新启动后再确认实际后端。

可编辑安装会把原生扩展写入源码目录的 `app/accelerators`，普通 wheel 只写入构建目录。构建成功后，工具会移除目标目录中已淘汰的 C、Cython 和无 ABI 后缀的 Rust 扩展。默认保留其他解释器的 Rust 扩展，只有显式使用 `--prune-stale` 才会一并清理。带当前 ABI 后缀的文件加载失败时仍会报错。

源码默认构建读取当前 Python 的 `EXT_SUFFIX` 和 Cargo 的目标目录，按解释器分别命名。原生验证任务设置 `BLC_REQUIRE_NATIVE=1`，检查统一 Rust 扩展（`app.accelerators._rust_speedups`）的实际后端与文件名。当前解释器的扩展可加载但业务接口过期时，程序还会检查同目录的 `.abi3.pyd` 或 `.abi3.so`。没有可用扩展时使用 Python 参考实现，二进制加载失败会报告错误。运行时不会删除任何扩展文件。

Rust 构建通过 `CARGO_ENCODED_RUSTFLAGS` 传递路径映射，保留显式编译选项，避免用户目录或 Cargo 缓存路径嵌入原生模块；含空格的路径保持完整。Payload 在收录原生模块前检查 UTF-8/UTF-16 本机构建路径，发现残留则拒绝构建。

自定义编译选项请通过 `RUSTFLAGS` 或 `CARGO_ENCODED_RUSTFLAGS` 显式提供。若仅在 Cargo 的 `build` / `target` 配置（包括对应环境变量）设置 `rustflags`，或配置使用 `include`，构建会明确报错并要求将完整选项传入上述变量，以免路径映射覆盖原有链接或目标平台参数。相对 `CARGO_HOME` 按 Rust 源码目录解析。

当前业务架构与安装入口见[项目 README](../../README.md)和 [Portable 说明](../../packaging/portable/README.md)；版本变更见 [Changelog 归档索引](../changelog/CHANGELOG_INDEX.md)。

BiliLiveCut 只保留当前 `app.accelerators` 原生接口。业务代码统一调用
`app.accelerators.dispatcher`，不直接依赖编译扩展；旧的 `app.analysis` 原生
模块路径和函数别名均不再提供。

## 当前已接入的原生化清单

| 热点 | 实现 | 接入结果 | 原因 |
|---|---|---|---|
| ASR 复核编辑距离 | RapidFuzz C++ | 精确 Unicode 编辑距离 | 保留插入、删除、替换单位成本，不设置 cutoff、不预处理文本；20%/50% 决策和原因比率保持不变 |
| 关键词匹配自动机复用 | Rust / Python | 稠密或稀疏转移表与有界缓存 | 关键词和情绪梗词共用缓存，每份最多 1,524 词。不超过 8,192 字符的词表最多缓存 8 组。更长的词表共用 342,144 字符预算，最多保留最近使用的 16 组。字符预算不等于实际内存字节数。超限仍完整匹配。Rust 在不超过 2,048 个状态时使用稠密表，Python 使用稀疏表 |
| ASR 文本规范化与原文位置 | Rust | Unicode 字符扫描 | ASCII/CJK 快路径无分配扫描，生僻码点惰性对齐并缓存 CPython `isalnum` 与完整 `casefold`，保留 ß/İ 等展开字符到原文的位置 |
| 音频信号分桶 | Rust + NumPy | 通过缓冲区协议读取并按下标分组 | 保留 NumPy 均值、中位数及首个峰值 |
| 代表弹幕及情绪统计 | Rust | 单次清洗计数与评分 | 每条正文只计算一次评分，保留首次文本、稳定顺序、感叹号范围及梗词计数 |
| 多峰转写窗口 | Python + C bisect | 调用内区间索引 | 完整 JSON 内容区分更新，允许乱序/嵌套/零时长词，结果恢复原顺序且不暴露缓存对象 |
| 热点滚动文本特征 | Rust + 集合复用 | 每个桶提取一次词项 | 长文本多窗口复用集合，短场次复用单个 tick 的评分和证据统计，不保存全局转写缓存 |
| 词时间索引 | Rust + Python 参考实现 | 相交窗口二分查找、句子覆盖检查、Nano 批量选词 | 按原序返回新词对象，完整包含与相交使用各自的端点规则。局部识别和精度判定直接使用已解析数据，缓存只在当前任务中复用 |
| 热点分桶 | Rust + Python 参考实现 | 整段弹幕和音频各调用一次，14 个浮点列用连续缓冲传递 | 保留首个峰值、代表弹幕顺序和断连掩码。释放 GIL 前复制可变浮点列，特殊数值与超过 8192 个采样的单桶保留 NumPy 统计 |
| 字幕边界与候选区间 | Rust | 数值边界处理 | 在生成 SRT 时完成毫秒约束；候选 UTC 数值坐标只转换一次，保留贪心选择和 IoU 规则 |
| 并查集与簇内平均相似度 | Rust | 独立 CPU 内核 | 保留连接顺序、根编号、簇顺序与浮点累加顺序；计算期间释放 GIL |
| 文本词项、实体与新颖度 | Rust | 独立 CPU 码点内核 | 保留 Python Unicode 小写规则与原 ASCII/CJK 分词范围，避免创建临时差集/并集 |
| ASR 连续重复检测 | Rust + `libsais` / Python | 独立 CPU 字符内核 | Rust 静态链接 `libsais` 执行 O(N) 后缀数组与 Lyndon 候选、精确分段和位掩码 RMQ 剪枝；Python 参考路径 O(N log N)。不限周期，至少三次，平局取较短周期和较早起点；详见[内核说明](repeat-cpu-kernel.md) |
| ASR 复核风险统计 | Rust | 字符计数与首个热词冲突 | 保留 Python 风险权重、原因顺序及模型调用条件 |
| PCM16 采样计数、精确平方和与峰值 | Rust | 独立 CPU 字节向量化内核 | `u128` 分块无溢出整数计算并释放 GIL，保留取消与 WAV 完整性检查 |
| 候选聚类 N×N 相似度矩阵 | Rust + 有界 rayon | 归入 `_rust_speedups` | 预计算关键词并直接累计加权余弦；按行生成矩阵，支持 `set_native_max_threads` / `BLC_NATIVE_THREADS` 动态调节并行线程上限以避让主机前台任务 |
| 弹幕复读率、标点强度、高情绪命中率、代表消息 | Rust | 归入 `_rust_speedups` | 普通字符串在释放 GIL 后按内容计数，重复消息只匹配一次并按频次累加。大批量复用情绪词自动机，字符串子类保留 Python 哈希及比较语义 |
| ASR 质量与局部修复 | Rust + Python 参考实现 | 规范化、单字频次、循环位置一次返回 | 四元组全异时只需检查单字循环。阈值仍由 Python 管理，最多尝试三次修复，仅采用复核通过的正文 |
| 音频局部峰值筛选与间距去重 | Rust | 缓冲区协议 | 五分钟 RMS 包络上的排序与逐点筛选，独立数值缓冲区释放 GIL |
| RMS 连续静音区间提取 | Rust | 缓冲区协议 | 单遍阈值状态机，消除 Python 逐帧分支 |
| 热点滚动历史稳健增幅（中位数、MAD） | Rust | 零拷贝 / 序列直传 | 有界独立数值缓冲区，原地排序并释放 GIL；不修改输入，列表/元组避免 NumPy 往返 |

原有的 C、C++17 和 Cython 扩展已全部统一收敛至单一 `app.accelerators._rust_speedups` 模块。

## 当前模块边界

- `app.accelerators._rust_speedups`：全量原生加速底座，涵盖 Aho-Corasick 平铺 DFA 多模式匹配、字符 bigram、余弦相似度、任意周期连续重复检测（静态链接 `libsais`）、PCM16 统计、音频峰值/静音与信号分桶、稳健滚动基线、弹幕基线/情绪/代表统计、SRT 组装、Unicode ASR 规范化、词项新颖度、ASR 复核统计、有界 rayon 并行聚类矩阵及并查集/簇内统计。
- `app.accelerators.python_fallback`：与每个原生函数逐项等价的可测试纯 Python 参考实现。

FFmpeg 管道的 PCM16 数据由流式累加器逐块计算 RMS，长音频的统计直接借用不可变字节。ASR 子进程每次按协议请求最多 256 KiB，在 Rust 中逐帧转换为本机 float32。最多一小时的分段预分配一个输出数组，更长的分段按实收帧增长。输出只读，仍校验每帧长度、总采样数和采样率。内存数组路径保留 NumPy 向量化计算。
FFmpeg 解码和 Brotli 解压由各自的原生组件处理，数据库查询、LLM/ASR 调度和文件发布由 Python 负责协调。

## 构建与诊断

```powershell
python setup.py build_ext --inplace --force
python tools/native/build_rust.py
```

```python
from app.accelerators import dispatcher

print(dispatcher.get_backend())
print(dispatcher.get_cython_backend())
print(dispatcher.get_rust_backend())
print(dispatcher.get_cluster_backend())
```

Windows x64 便携包使用 `build_rust.py --abi3` 生成 `_rust_speedups.abi3.pyd`，并随包提供 `libsais` 许可证。发布流程在 Python 3.11 和 3.12 分别加载同一份 Payload 中的扩展并运行重复检测。清单的 `python_abi` 记录构建解释器，扩展使用 PyO3 的 `abi3-py311`。

Lite 打包前会核验已有的 ZIP 和清单。只有原生文件仅包含该稳定 ABI 扩展，且构建、激活和当前解释器都属于发行配置支持的 Windows x64 CPython 版本时，才允许跨版本复用。其他载荷要求三个 ABI 一致。各解释器仍使用各自的依赖锁文件。

Docker 同样构建 Rust 弹幕与矩阵内核，并在真实容器验收中确认加载成功。PCM 统计函数只读取主机内存中的小端 PCM16 字节，返回 Python 整数统计。归一化函数输出 float32 字节。两者均不接收 CUDA 张量，不修改样本、设备配置或模型加载路径。没有编译扩展时使用等价 Python 参考实现。

Rust Python 绑定固定为 PyO3 0.30.1，构建使用 Rust 1.85 或更新版本并遵守 Cargo.lock。扩展显式要求 GIL。

矩阵时间列使用相对整数微秒，避免 Unix 浮点秒丢失精度；四位小数遵守 Python 的偶数舍入规则。不同动态时区及 Rust UTF-8 无法表示的孤立代理码点由等价参考实现处理；不会截断、替换文本或忽略计算错误。Rust 构建按平台选择唯一动态库文件名，拒绝把 Cargo 的 `.d` 依赖清单或其他平台产物当作扩展。

Python 参考回退路径也按相同规则预处理时间：有效 ISO 字符串每项只解析一次，缺失或无效时间不贡献时间接近度；无时区与有时区 datetime 混用仍明确报错。后端回归同时覆盖统一 Rust 扩展与纯 Python 参考实现两种路径。

Rust 字符 bigram 按 Python Unicode 码点处理。单汉字、空白和孤立代理码点与参考实现一致，bytes 输入必须是合法 UTF-8。

主题聚类通过 `cluster_candidate_groups` 在一次 Rust 调用内完成相似度矩阵、并查集和簇内统计，避免 N² 个浮点对象在 Python/Rust 间往返；原矩阵与分组接口继续保留。字符 bigram 使用无歧义的 64 位码点组合键，减少逐词字符串分配；单字符与双字符保持独立。分组接口仍校验有限阈值，返回原根编号、成员顺序和簇内均值；主题、关联及事务由 Python 业务层维护。

Rust 关键词自动机保留全部后缀输出、重复词和文本中的 NUL。自动机缓存以完整词表为键，不保存用户转写文本和匹配结果。更换房间词表或词表顺序后使用相应独立自动机。

新颖度内核接收字符串，保留空文本、新颖度、主题变化及实体变化的评分公式。无需实体统计时返回 `None`。编辑距离直接使用 RapidFuzz，项目要求 `>=3.14.6,<4`，Portable 和 uv 均锁定 3.14.7。Windows wheel 随附其所需的 MSVCP140 运行库，Portable Python 提供 VCRUNTIME140。

## 性能复测

用同一解释器和机器分别执行 `python scripts/_native_benchmark.py pcm --rooms 4 --workers 4 --count 5000` 和 `python scripts/_native_benchmark.py keywords --rooms 8 --workers 1 --count 1000`。每次启动一个进程，使用固定种子，预热后逐次核对 Python 参考值。单线程轮询适合观察不同房间的词表相互淘汰，多线程可测并发调用。输出包含实际后端、单次调用耗时分位数、缓存命中与未命中次数。

峰值 RSS 是整个进程的历史峰值，包含加载、生成输入和计算参考值的内存。GIL 释放占比以各工作线程在 Rust `detach` 内部的累计墙钟时间除以各线程调用耗时之和，不包含重新获取 GIL 的等待。计时只在基准线程主动开启，Python 后端报告空值。事件循环延迟取主线程每次 1 毫秒定时唤醒的超时量，受操作系统调度影响。观察 P99 时应通过增大 `--count` 保证至少 100 次心跳。该指标不代表实际网络延迟。

## 数值语义与性能边界

多峰分析中的 `TranscriptWindowCache` 只存活于一次评分调用。索引先完整校验词 JSON，再按起点及前缀最远终点缩小候选范围；每次返回新的词对象。单峰仍使用直接提取，原 JSON 改变后重新建立索引，不复用旧正文。

热点检测在桶数足以形成多个滚动窗口且总正文至少 1024 字符时，复用各桶的词项与实体集合；以空格连接桶正文的分词边界保持不变。评分、证据和输出正文共用同一 tick 的结果。字幕保留原时分秒拆分和毫秒截断次序，再约束到下一块起点及剪辑结束，避免生成 SRT 后再次解析。

滚动中位数/MAD 使用独立缓冲区，排序不修改调用方历史。保留有限值过滤，不使用 `-ffast-math` 或 `/fp:fast`。常规列表和元组直接进入数值内核。一维 NumPy float32 和 float64 数组按原有字节序和步长传入，Rust 复制后以 float64 计算，避免在 Python 层额外生成双精度数组。Rust 矩阵预计算关键词集合、直接累计加权余弦，按行计算上三角后镜像填充。小矩阵串行，大矩阵按行并行，不改变 Torch/CTranslate2 或设备选择。

运行 `python scripts/benchmark_cpu_kernels.py --output benchmark.json` 测量包含参数转换和结果返回的完整调用。脚本先逐项校验等价，再交替测量前后路径并记录七轮中位数。编辑距离同时测量近似文本与无关文本，关键词比较 Rust 自动机的重复构建与缓存调用，聚类比较相同矩阵实现的两次调用和合并调用。合成 CPU 基准不能推断 ASR、CUDA 或数据库端到端吞吐。

Rust 依赖的完整许可证文本随源码、Docker 和 Windows Payload 分发；Payload 内路径为 `tools/native/rust/THIRD_PARTY_NOTICES.md`。发行验收逐字节核对该文件与源码一致。

## 查询与 CPU 内核的配合

单次热点分析从当前数据库会话加载弹幕延迟和覆盖快照，以起点及前缀最远终点索引查询每个时间桶。每个桶仍须由一个原始连接区间完整覆盖，相邻区间不会被拼接；本地导入继续依据 `has_comments`。快照不跨分析调用保存，后续分析重新读取采集状态。

互动回应先检查时间、消息编号、致谢和作品名等条件。每批最多读取 128 条发言，仅将剩余的文本候选送入一对多相似度计算，复用来源词频，按发言顺序写入。接近 0.55 的分数按 Python 参考顺序复核。

主题聚类优先使用事件留存正文；缺失时在候选查询内通过关联子查询读取首个完整覆盖片段的 `final_text`。不选择后续非空转写、不读取其他场次，不改变主题写入事务。弹幕概览在 SQL 中限制近期记录数量，历史数量和热度以流式方式按原顺序累计，保留浮点舍入结果。

作业列表只读取必要的 JSON 值，逐条完整校验，再按权限筛选并稳定选取最近记录；内存随返回上限及单批记录增长。其他用户或显示页之外的损坏记录仍明确报错。登记去重沿用同一写事务、权限主体、操作类型及请求校验，不增加数据库格式或索引迁移。
