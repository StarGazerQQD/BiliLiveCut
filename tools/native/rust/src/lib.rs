//! BiliLiveCut Rust 并行聚类与弹幕文本特征加速模块。
//!
//! - O(N**2) 聚类相似度矩阵并行计算 (PyO3 + rayon)
//! - 弹幕复读率、情绪强度和代表消息单遍汇总
//!
//! 设计:
//! - Python 端一次性提取 texts/keywords/timestamps → 传入 Rust
//! - Rust 端完成 bigram 提取、IDF 加权、余弦相似度、Jaccard、时间衰减
//! - rayon 并行处理所有 N*(N-1)/2 对
//! - 返回 N×N f64 矩阵
//!
//! 编译:
//!     cd tools/native/rust && cargo build --release
//!     或 python tools/native/build_rust.py
//!
//! 回退:
//!     无 Rust 编译环境时由 app.accelerators.dispatcher 使用 Python 参考实现

use pyo3::prelude::*;
use rayon::prelude::*;
use std::collections::HashMap;
use std::num::NonZeroUsize;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

mod audio_stream;
mod buckets;
mod ctc;
mod danmaku_ass;
mod embedding;
mod fbank;
mod hotspot_soa;
mod image_metrics;
mod intervals;
mod numeric_audio;
mod profile;
mod repeat;
mod text_match;
mod text_stats;
mod words;

// ── 有界并行线程池控制 (主机资源避让与动态节流接口) ──────────────────

/// 0 表示跟随宿主可用逻辑核数；>=1 表示显式限制并行工作线程上限。
static MAX_NATIVE_THREADS: AtomicUsize = AtomicUsize::new(0);
static ENV_THREADS_INIT: OnceLock<()> = OnceLock::new();
static BOUNDED_POOL: Mutex<Option<(usize, Arc<rayon::ThreadPool>)>> = Mutex::new(None);

fn host_parallelism() -> usize {
    std::thread::available_parallelism()
        .map(NonZeroUsize::get)
        .unwrap_or(1)
        .max(1)
}

fn ensure_env_threads_loaded() {
    ENV_THREADS_INIT.get_or_init(|| {
        if let Ok(raw) = std::env::var("BLC_NATIVE_THREADS") {
            if let Ok(parsed) = raw.trim().parse::<usize>() {
                let capped = if parsed == 0 {
                    0
                } else {
                    parsed.min(host_parallelism()).max(1)
                };
                MAX_NATIVE_THREADS.store(capped, Ordering::Release);
            }
        }
    });
}

pub(crate) fn effective_native_threads() -> usize {
    ensure_env_threads_loaded();
    let configured = MAX_NATIVE_THREADS.load(Ordering::Acquire);
    let host = host_parallelism();
    if configured == 0 {
        host
    } else {
        configured.min(host).max(1)
    }
}

/// 在同一把锁下确定本次调用的预算和私有池，计算期间不持锁。
fn native_pool(parallel: bool) -> PyResult<Option<Arc<rayon::ThreadPool>>> {
    if !parallel {
        return Ok(None);
    }
    let mut guard = BOUNDED_POOL.lock().map_err(|_| {
        pyo3::exceptions::PyRuntimeError::new_err("native thread pool lock poisoned")
    })?;
    let threads = effective_native_threads();
    if threads == 1 {
        *guard = None;
        return Ok(None);
    }
    if let Some((cached_threads, ref pool)) = *guard {
        if cached_threads == threads {
            return Ok(Some(Arc::clone(pool)));
        }
    }
    let pool = Arc::new(
        rayon::ThreadPoolBuilder::new()
            .num_threads(threads)
            .thread_name(|index| format!("blc-native-{index}"))
            .build()
            .map_err(|err| pyo3::exceptions::PyRuntimeError::new_err(err.to_string()))?,
    );
    *guard = Some((threads, Arc::clone(&pool)));
    Ok(Some(pool))
}

/// 动态调节 Rust 原生并行核的最大工作线程数（0 恢复跟随宿主并发，>=1 按宿主核数封顶）。
#[pyfunction]
fn set_native_max_threads(threads: usize) -> PyResult<usize> {
    ensure_env_threads_loaded();
    let host = host_parallelism();
    let mut guard = BOUNDED_POOL.lock().map_err(|_| {
        pyo3::exceptions::PyRuntimeError::new_err("native thread pool lock poisoned")
    })?;
    let configured = threads.min(host);
    let effective = if configured == 0 { host } else { configured };
    if guard.as_ref().is_some_and(|(size, _)| *size != effective) {
        *guard = None;
    }
    MAX_NATIVE_THREADS.store(configured, Ordering::Release);
    Ok(effective)
}

#[test]
fn parallel_calls_share_a_private_pool_until_budget_changes() -> PyResult<()> {
    let host = set_native_max_threads(0)?;
    assert!(native_pool(false)?.is_none());
    if host > 1 {
        let first = std::thread::spawn(|| native_pool(true));
        let second = native_pool(true)?.unwrap();
        assert!(Arc::ptr_eq(&first.join().unwrap()?.unwrap(), &second));
        second.install(|| {
            assert_eq!(rayon::current_num_threads(), host);
            assert!(std::thread::current()
                .name()
                .unwrap()
                .starts_with("blc-native-"));
        });
    }
    set_native_max_threads(1)?;
    assert!(native_pool(true)?.is_none());
    set_native_max_threads(0)?;
    Ok(())
}

/// 查询当前生效的 Rust 原生并行线程数上限。
#[pyfunction]
fn get_native_max_threads() -> usize {
    effective_native_threads()
}

// ── 字符 bigram 提取 ────────────────────────────────────────────

/// 提取中文字符级 bigram (与 Python `fast_char_bigrams` 等价的 Rust 实现)。
fn char_bigrams(text: &str) -> Vec<(u64, f64)> {
    // Python 对单个 ASCII 字符保留空白，多字符输入才过滤空白。
    let mut chars = text
        .chars()
        .filter(|&ch| text.len() == 1 || ch > ' ')
        .map(|ch| u64::from(ch) + 1);
    let Some(mut previous) = chars.next() else {
        return Vec::new();
    };
    let mut keys = Vec::with_capacity(chars.size_hint().1.unwrap_or(0).min(4096));
    for current in chars {
        keys.push((previous << 21) | current);
        previous = current;
    }
    if keys.is_empty() {
        return vec![(previous << 21, 1.0)];
    }
    keys.sort_unstable();
    keys.chunk_by(|a, b| a == b)
        .map(|run| (run[0], run.len() as f64))
        .collect()
}

/// 两个有序频率表只扫描一次，各自的独有项也计入范数。
fn weighted_cosine(mut a: &[(u64, f64)], mut b: &[(u64, f64)]) -> f64 {
    if a.is_empty() || b.is_empty() {
        return 0.0;
    }
    let total_docs = a.len().max(b.len()).max(2) as f64;
    let shared = (1.0 + total_docs / 2.0).ln();
    let unique = (1.0 + total_docs / 1.5).ln();
    let (mut dot, mut na, mut nb) = (0.0, 0.0, 0.0);
    while let (Some(&(ka, ca)), Some(&(kb, cb))) = (a.first(), b.first()) {
        match ka.cmp(&kb) {
            std::cmp::Ordering::Equal => {
                let (va, vb) = (ca * shared, cb * shared);
                dot += va * vb;
                na += va * va;
                nb += vb * vb;
                a = &a[1..];
                b = &b[1..];
            }
            std::cmp::Ordering::Less => {
                na += (ca * unique).powi(2);
                a = &a[1..];
            }
            std::cmp::Ordering::Greater => {
                nb += (cb * unique).powi(2);
                b = &b[1..];
            }
        }
    }
    for &(_, count) in a {
        na += (count * unique).powi(2);
    }
    for &(_, count) in b {
        nb += (count * unique).powi(2);
    }
    (dot / (na.sqrt() * nb.sqrt())).min(1.0)
}

/// 在同一批候选中复用源文本频率表，每次只保留一个目标的频率表。
#[pyfunction]
fn text_similarity_many(py: Python<'_>, source: String, targets: Vec<String>) -> Vec<f64> {
    crate::profile::detach(py, move || {
        let source = char_bigrams(&source);
        targets
            .into_iter()
            .map(|target| weighted_cosine(&source, &char_bigrams(&target)))
            .collect()
    })
}

/// 使用每个候选预先构建的关键词集合。
fn keyword_jaccard(a: &[usize], b: &[usize]) -> f64 {
    if a.is_empty() || b.is_empty() {
        return 0.0;
    }
    let (mut i, mut j, mut inter) = (0, 0, 0);
    while i < a.len() && j < b.len() {
        let (left, right) = (a[i], b[j]);
        inter += usize::from(left == right);
        i += usize::from(left <= right);
        j += usize::from(left >= right);
    }
    inter as f64 / (a.len() + b.len() - inter) as f64
}

// ── 时间接近度 ──────────────────────────────────────────────────

/// 时间接近度 (1 小时内线性衰减,与 Python 端 3600s 一致)。
fn time_proximity(ta: Option<i64>, tb: Option<i64>) -> f64 {
    match (ta, tb) {
        (Some(a), Some(b)) => {
            let micros = a.abs_diff(b);
            if micros < 3_600_000_000 {
                let diff = micros as f64 / 1_000_000.0;
                (1.0 - diff / 3600.0).max(0.0)
            } else {
                0.0
            }
        }
        _ => 0.0,
    }
}

/// 将非负相似度精确舍入到四位小数，与 Python round 的二进制输入、偶数舍入一致。
/// 使用 u128 保留乘 10000 后的全部位，避免浮点乘法先舍入改变半值判断。
pub(crate) fn round_similarity(score: f64) -> f64 {
    f64::from(similarity_units(score)) / 10000.0
}

/// 相似度和波形幅度均在 0 到 1 之间，万分位值可无损存入 u16。
fn similarity_units(score: f64) -> u16 {
    let bits = score.to_bits();
    let exponent = ((bits >> 52) & 0x7ff) as i32;
    let shift = 1075 - exponent;
    if shift >= 128 {
        return 0;
    }
    let mantissa = (bits & ((1u64 << 52) - 1)) | (1u64 << 52);
    let scaled = u128::from(mantissa) * 10000;
    let mut rounded = scaled >> shift;
    let remainder = scaled & ((1u128 << shift) - 1);
    let halfway = 1u128 << (shift - 1);
    if remainder > halfway || (remainder == halfway && rounded & 1 != 0) {
        rounded += 1;
    }
    rounded as u16
}

// ── 单对相似度 ──────────────────────────────────────────────────

struct Candidate {
    bigrams: Vec<(u64, f64)>,
    keywords: Vec<usize>,
    timestamp: Option<i64>,
}

fn prepare_candidates(
    texts: &[String],
    keywords: Vec<Vec<String>>,
    timestamps: &[Option<i64>],
) -> Vec<Candidate> {
    let mut ids = HashMap::new();
    texts
        .iter()
        .zip(keywords)
        .zip(timestamps)
        .map(|((text, words), &timestamp)| {
            let mut keywords: Vec<_> = words
                .into_iter()
                .map(|word| {
                    let next = ids.len();
                    *ids.entry(word).or_insert(next)
                })
                .collect();
            keywords.sort_unstable();
            keywords.dedup();
            Candidate {
                bigrams: char_bigrams(text),
                keywords,
                timestamp,
            }
        })
        .collect()
}

fn pairwise_sim(a: &Candidate, b: &Candidate) -> u16 {
    let text = weighted_cosine(&a.bigrams, &b.bigrams);
    let keywords = keyword_jaccard(&a.keywords, &b.keywords);
    let time = time_proximity(a.timestamp, b.timestamp);
    similarity_units(text * 0.55 + keywords * 0.25 + time * 0.20)
}

// ── PyO3 入口 ────────────────────────────────────────────────────

/// 并行计算 N×N 聚类相似度矩阵 (对称,对角 = 1.0)。
///
/// :param texts: 每个候选的 ASR 文本列表。
/// :param keywords: 每个候选的关键词列表 (list[list[str]])。
/// :param timestamps: 每个候选的 相对于同一基点的整数微秒 (list[Optional[int]])。
/// :returns: N×N 矩阵 list[list[float]]。
#[pyfunction]
fn cluster_similarity_matrix(
    py: Python<'_>,
    texts: Vec<String>,
    keywords: Vec<Vec<String>>,
    timestamps: Vec<Option<i64>>,
) -> PyResult<Vec<Vec<f64>>> {
    let n = texts.len();
    if keywords.len() != n || timestamps.len() != n {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "texts, keywords and timestamps must have equal lengths",
        ));
    }

    profile::detach(py, move || similarity_matrix(&texts, keywords, &timestamps))
}

/// 显式请求矩阵时仍填充上下三角，以兼容读取整行的调用方。
fn similarity_matrix(
    texts: &[String],
    keywords: Vec<Vec<String>>,
    timestamps: &[Option<i64>],
) -> PyResult<Vec<Vec<f64>>> {
    let n = texts.len();
    // 快速路径: 0 或 1 个元素
    if n < 2 {
        return Ok(vec![vec![0.0; n]; n]);
    }

    let candidates = prepare_candidates(texts, keywords, timestamps);
    let mut matrix = vec![vec![0.0; n]; n];
    let compute = |(i, row): (usize, &mut Vec<f64>)| {
        row[i] = 1.0;
        for (j, value) in row.iter_mut().enumerate().skip(i + 1) {
            *value = f64::from(pairwise_sim(&candidates[i], &candidates[j])) / 10000.0;
        }
    };
    // 更轻的成对运算提高并行分界，单线程限流或小矩阵直接串行执行避免线程唤醒开销。
    if let Some(pool) = native_pool(n >= 128)? {
        pool.install(|| {
            matrix.par_iter_mut().enumerate().for_each(compute);
        });
    } else {
        matrix.iter_mut().enumerate().for_each(compute);
    }
    for i in 0..n {
        for j in (i + 1)..n {
            matrix[j][i] = matrix[i][j];
        }
    }
    Ok(matrix)
}

/// 一次完成相似度、并查集和簇内统计，仅返回最终分组。
#[pyfunction]
fn cluster_candidate_groups(
    py: Python<'_>,
    texts: Vec<String>,
    keywords: Vec<Vec<String>>,
    timestamps: Vec<Option<i64>>,
    threshold: f64,
) -> PyResult<Vec<(usize, Vec<usize>, f64)>> {
    if keywords.len() != texts.len() || timestamps.len() != texts.len() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "texts, keywords and timestamps must have equal lengths",
        ));
    }
    if !threshold.is_finite() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "threshold must be finite",
        ));
    }
    profile::detach(py, move || {
        let n = texts.len();
        if n < 2 {
            return Ok(Vec::new());
        }
        let candidates = prepare_candidates(&texts, keywords, &timestamps);
        let mut offsets = Vec::with_capacity(n);
        let mut count = 0usize;
        for i in 0..n {
            offsets.push(count);
            count = count
                .checked_add(n - i - 1)
                .ok_or_else(|| pyo3::exceptions::PyMemoryError::new_err("cluster size overflow"))?;
        }
        let mut scores = Vec::new();
        scores
            .try_reserve_exact(count)
            .map_err(|e| pyo3::exceptions::PyMemoryError::new_err(e.to_string()))?;
        scores.resize(count, 0u16);
        // 按对数均分工作量。每块只定位一次起始行，遇到行尾再移到下一行。
        const BLOCK: usize = 2048;
        let fill = |(index, block): (usize, &mut [u16])| {
            let start = index * BLOCK;
            let mut i = offsets.partition_point(|&offset| offset <= start) - 1;
            let mut j = i + 1 + (start - offsets[i]);
            for score in block {
                *score = pairwise_sim(&candidates[i], &candidates[j]);
                j += 1;
                if j == n {
                    i += 1;
                    j = i + 1;
                }
            }
        };
        if let Some(pool) = native_pool(n >= 128)? {
            pool.install(|| scores.par_chunks_mut(BLOCK).enumerate().for_each(fill));
        } else {
            scores.chunks_mut(BLOCK).enumerate().for_each(fill);
        }
        Ok(group_by_score(n, threshold, |i, j| {
            f64::from(scores[offsets[i] + (j - i - 1)]) / 10000.0
        }))
    })
}

/// 单遍汇总弹幕文本特征。
///
/// :param texts: 当前时间桶内的弹幕正文。
/// :param high_emotion_tokens: 当前版本定义的高情绪词表。
/// :returns: (复读率, 情绪强度, 高情绪命中率, 高频代表消息)。
#[pyfunction]
fn danmaku_text_features(
    py: Python<'_>,
    texts: Vec<String>,
    high_emotion_tokens: Vec<String>,
) -> (f64, f64, f64, Vec<String>) {
    profile::detach(py, move || {
        let matcher = text_match::ACAutomaton::for_emotions(&high_emotion_tokens, texts.len());
        summarize_messages(&texts, &high_emotion_tokens, matcher.as_ref())
    })
}

fn summarize_messages(
    texts: &[String],
    high_emotion_tokens: &[String],
    matcher: Option<&text_match::ACAutomaton>,
) -> (f64, f64, f64, Vec<String>) {
    if texts.is_empty() {
        return (0.0, 0.0, 0.0, Vec::new());
    }

    let mut counts: HashMap<&str, (usize, usize)> = HashMap::with_capacity(texts.len());
    let mut punctuation_hits = 0usize;
    let mut emotion_hits = 0usize;
    for (index, text) in texts.iter().enumerate() {
        let entry = counts.entry(text.as_str()).or_insert((0, index));
        entry.0 += 1;
    }
    for (&text, &(count, _)) in &counts {
        if text.contains('!') || text.contains('！') || text.contains('?') || text.contains('？')
        {
            punctuation_hits += count;
        }
        if matcher.map_or_else(
            || high_emotion_tokens.iter().any(|token| text.contains(token)),
            |ac| ac.has_match_bytes(text.as_bytes()),
        ) {
            emotion_hits += count;
        }
    }

    let total = texts.len() as f64;
    let repetition = counts
        .values()
        .map(|(count, _first_index)| *count)
        .max()
        .unwrap_or(0) as f64
        / total;
    let punctuation_rate = punctuation_hits as f64 / total;
    let high_emotion = emotion_hits as f64 / total;
    let intensity = (punctuation_rate * 0.45 + high_emotion * 0.55).clamp(0.0, 1.0);

    let mut ranked: Vec<(&str, usize, usize)> = counts
        .into_iter()
        .map(|(text, (count, first_index))| (text, count, first_index))
        .collect();
    let order = |left: &(&str, usize, usize), right: &(&str, usize, usize)| {
        right.1.cmp(&left.1).then_with(|| left.2.cmp(&right.2))
    };
    if ranked.len() > 32 {
        ranked.select_nth_unstable_by(2, order);
        ranked.truncate(3);
    }
    ranked.sort_unstable_by(order);
    let representatives = ranked
        .into_iter()
        .take(3)
        .map(|(text, _count, _first_index)| text.to_owned())
        .collect();

    (
        repetition.clamp(0.0, 1.0),
        intensity,
        high_emotion.clamp(0.0, 1.0),
        representatives,
    )
}

/// 路径折半并保持原有“右根连接到左根”规则，根编号用于默认主题标题。
fn find_root(parent: &mut [usize], mut index: usize) -> usize {
    while parent[index] != index {
        parent[index] = parent[parent[index]];
        index = parent[index];
    }
    index
}

/// 不访问 Python/数据库：按原遍历顺序连接，保留簇顺序并统计全部簇内边。
#[pyfunction]
fn cluster_groups(
    py: Python<'_>,
    matrix: Vec<Vec<f64>>,
    threshold: f64,
) -> PyResult<Vec<(usize, Vec<usize>, f64)>> {
    let n = matrix.len();
    if !threshold.is_finite()
        || matrix
            .iter()
            .any(|row| row.len() != n || row.iter().any(|v| !v.is_finite()))
    {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "cluster matrix must be square and finite; threshold must be finite",
        ));
    }
    Ok(profile::detach(py, move || {
        group_by_score(n, threshold, |i, j| matrix[i][j])
    }))
}

fn group_by_score(
    n: usize,
    threshold: f64,
    score: impl Fn(usize, usize) -> f64,
) -> Vec<(usize, Vec<usize>, f64)> {
    let mut parent: Vec<usize> = (0..n).collect();
    for i in 0..n {
        for j in (i + 1)..n {
            if score(i, j) >= threshold {
                let a = find_root(&mut parent, i);
                let b = find_root(&mut parent, j);
                if a != b {
                    parent[b] = a;
                }
            }
        }
    }
    let mut positions = vec![usize::MAX; n];
    let mut groups: Vec<(usize, Vec<usize>, f64)> = Vec::new();
    for i in 0..n {
        let root = find_root(&mut parent, i);
        if positions[root] == usize::MAX {
            positions[root] = groups.len();
            groups.push((root, Vec::new(), 0.0));
        }
        groups[positions[root]].1.push(i);
    }
    groups.retain(|(_, members, _)| members.len() >= 2);
    for (_, members, average) in &mut groups {
        let mut total = 0.0;
        let mut count = 0usize;
        for (position, &a) in members.iter().enumerate() {
            for &b in &members[position + 1..] {
                total += score(a, b);
                count += 1;
            }
        }
        *average = total / count as f64;
    }
    groups
}

// ── 模块注册 ─────────────────────────────────────────────────────

#[pymodule(gil_used = true)]
fn _rust_speedups(m: &Bound<'_, PyModule>) -> PyResult<()> {
    // Python ABI 与业务接口独立演进。修改不兼容的参数或返回值时同步递增。
    m.add("BLC_API_VERSION", 5)?;
    m.add("BLC_CHAT_BYTES", true)?;
    m.add("BLC_ARCHIVE_BYTES", true)?;
    m.add_function(wrap_pyfunction!(profile::_profile_detach, m)?)?;
    m.add_class::<text_match::ACAutomaton>()?;
    m.add_class::<audio_stream::PcmStreamAccumulator>()?;
    m.add_class::<words::WordTimelineIndex>()?;
    m.add_class::<numeric_audio::OrderedWeightSum>()?;
    m.add_function(wrap_pyfunction!(numeric_audio::review_second_runs, m)?)?;
    m.add_function(wrap_pyfunction!(words::join_word_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(words::nano_word_ends, m)?)?;
    m.add_function(wrap_pyfunction!(audio_stream::pcm16_waveform_peaks, m)?)?;
    m.add_function(wrap_pyfunction!(audio_stream::pcm16_float32, m)?)?;
    m.add_function(wrap_pyfunction!(audio_stream::silero_block, m)?)?;
    m.add_function(wrap_pyfunction!(audio_stream::silero_spans, m)?)?;
    m.add_function(wrap_pyfunction!(ctc::ctc_path, m)?)?;
    m.add_function(wrap_pyfunction!(fbank::kaldi_fbank_f32, m)?)?;
    m.add_function(wrap_pyfunction!(image_metrics::grayscale_frame_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(image_metrics::visual_deltas, m)?)?;
    m.add_function(wrap_pyfunction!(embedding::embedding_topk, m)?)?;
    m.add_function(wrap_pyfunction!(embedding::embedding_rows, m)?)?;
    m.add_function(wrap_pyfunction!(
        image_metrics::batch_grayscale_frame_metrics,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(hotspot_soa::detect_hotspot_ticks_soa, m)?)?;
    m.add_function(wrap_pyfunction!(
        hotspot_soa::danmaku_center_weighted_rate,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        danmaku_ass::unpack_bilibili_danmaku_frames,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        danmaku_ass::render_danmaku_ass_content,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(text_match::fast_ahocorasick_build, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::apply_ordered_aliases, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::unique_keyword_ids, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::fast_ahocorasick_search, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::fast_aho_has_match, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::fast_match_keywords, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::fast_meme_count, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::fast_char_bigrams, m)?)?;
    m.add_function(wrap_pyfunction!(text_match::fast_cosine_similarity, m)?)?;
    m.add_function(wrap_pyfunction!(
        text_match::danmaku_sentiment_statistics,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(repeat::consecutive_repeat_details, m)?)?;
    m.add_function(wrap_pyfunction!(repeat::asr_quality_statistics, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::pcm16_statistics, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::interval_conflicts, m)?)?;
    m.add_function(wrap_pyfunction!(intervals::match_intervals, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::audio_bucket_indices, m)?)?;
    m.add_function(wrap_pyfunction!(buckets::bucket_audio_features, m)?)?;
    m.add_function(wrap_pyfunction!(buckets::bucket_danmaku_features, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::audio_peak_offsets, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::find_silence_ranges, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::robust_relative_uplift, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::danmaku_baseline_rate, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::group_srt_blocks, m)?)?;
    m.add_function(wrap_pyfunction!(
        numeric_audio::render_shotcut_project_assets,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(numeric_audio::group_subtitle_rows, m)?)?;
    m.add_function(wrap_pyfunction!(
        numeric_audio::render_styled_subtitle_events,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(text_stats::normalize_asr_text, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::normalize_asr_with_indexes, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::novelty_features, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::normalize_comment_batch, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::normalize_comment_rows, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::normalize_comment_indexed, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::archive_receipts, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::novelty_from_features, m)?)?;
    m.add_function(wrap_pyfunction!(text_stats::text_novelty, m)?)?;
    m.add_function(wrap_pyfunction!(
        text_stats::representative_danmaku_statistics,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        text_stats::representative_danmaku_choices,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(text_stats::review_text_statistics, m)?)?;
    m.add_function(wrap_pyfunction!(cluster_similarity_matrix, m)?)?;
    m.add_function(wrap_pyfunction!(danmaku_text_features, m)?)?;
    m.add_function(wrap_pyfunction!(cluster_groups, m)?)?;
    m.add_function(wrap_pyfunction!(cluster_candidate_groups, m)?)?;
    m.add_function(wrap_pyfunction!(text_similarity_many, m)?)?;
    m.add_function(wrap_pyfunction!(set_native_max_threads, m)?)?;
    m.add_function(wrap_pyfunction!(get_native_max_threads, m)?)?;
    Ok(())
}
