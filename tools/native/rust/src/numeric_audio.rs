//! 面向过程音频特征、PCM16 精确能量、滚动稳健基线、弹幕基线与 SRT 字幕块聚合核。
//!
//! 迁移自 `tools/native/cython/_cython_speedups.pyx` 的全部数值/音频/字幕热点：
//! - 按缓冲区声明的字节序读取一维 NumPy 数组与 memoryview
//! - 严格对齐非有限值异常、偶数舍入、大数/负值时间轴回退及 Unicode 码点计数

use pyo3::buffer::PyUntypedBuffer;
use pyo3::exceptions::{PyOverflowError, PyTypeError, PyValueError, PyZeroDivisionError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PyMemoryView, PySequence, PyString, PyTuple};
use std::collections::HashMap;
use std::fmt::Write as _;

const SRT_FAST_UPPER_BOUND_S: f64 = 2_000_000_000.0 * 3600.0;

type ShotcutAssets = (String, String, Vec<(String, String, bool)>);

fn valid_xml_scalar(c: char) -> bool {
    matches!(c, '\t' | '\n' | '\r' | ' '..='\u{d7ff}' | '\u{e000}'..='\u{fffd}' | '\u{10000}'..='\u{10ffff}')
}

fn frame_clock(frame: u64, fps: u64, sep: char) -> String {
    let ms = (u128::from(frame) * 1000 + u128::from(fps / 2)) / u128::from(fps);
    format!(
        "{:02}:{:02}:{:02}{sep}{:03}",
        ms / 3600000,
        ms / 60000 % 60,
        ms / 1000 % 60,
        ms % 1000
    )
}

/// 两个轨道独立编号。仅 XML 标记剔除 XML 1.0 非法字符，转义仍由标准库负责。
#[pyfunction]
pub fn render_shotcut_project_assets(
    py: Python<'_>,
    rows: Vec<(String, u64, u64, String)>,
    frames: u64,
    fps: u64,
) -> PyResult<ShotcutAssets> {
    if fps == 0 {
        return Err(PyValueError::new_err("工程帧率必须为正数"));
    }
    crate::profile::detach(py, move || {
        let mut tracks = [String::new(), String::new()];
        let mut next = [1usize, 1usize];
        let mut marks = Vec::new();
        for (kind, start, end, text) in rows {
            let track = match kind.as_str() {
                "cut" | "interaction" => {
                    let clean = text.chars().filter(|&c| valid_xml_scalar(c)).collect();
                    marks.push((clean, frame_clock(start, fps, '.'), kind == "cut"));
                    if kind == "cut" {
                        continue;
                    }
                    1
                }
                "subtitle" => 0,
                _ => return Err(PyValueError::new_err("未知的工程提示类型")),
            };
            let stop = if track == 1 {
                frames.min(start.saturating_add(fps))
            } else {
                end
            };
            if stop <= start {
                continue;
            }
            let mut lines = text
                .split([
                    '\n', '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}',
                    '\u{2028}', '\u{2029}',
                ])
                .map(|line| line.trim_matches(crate::text_stats::is_python_whitespace))
                .filter(|line| !line.is_empty())
                .peekable();
            if lines.peek().is_none() {
                continue;
            }
            let out = &mut tracks[track];
            if !out.is_empty() {
                out.push('\n');
            }
            writeln!(
                out,
                "{}\n{} --> {}",
                next[track],
                frame_clock(start, fps, ','),
                frame_clock(stop, fps, ',')
            )
            .expect("写入字符串");
            next[track] += 1;
            for line in lines {
                out.push_str(line);
                out.push('\n');
            }
        }
        let [subtitles, danmaku] = tracks;
        Ok((subtitles, danmaku, marks))
    })
}

/// 仅合并 SQLite 常规 UTC 时间中微秒不同的同秒行，时间本身仍交给标准库解析。
#[pyfunction]
pub fn review_second_runs(py: Python<'_>, rows: Vec<String>) -> Vec<(usize, usize)> {
    crate::profile::detach(py, move || {
        let mut runs: Vec<(usize, usize)> = Vec::new();
        let mut previous = None;
        for (i, row) in rows.iter().enumerate() {
            let bytes = row.as_bytes();
            // 负时间取整方向不同，极远日期的微秒可能跨秒舍入。
            let regular = bytes.len() == 26
                && &bytes[..4] >= b"1970".as_slice()
                && &bytes[..4] < b"2100".as_slice()
                && bytes[4] == b'-'
                && bytes[7] == b'-'
                && bytes[10] == b' '
                && bytes[13] == b':'
                && bytes[16] == b':'
                && bytes[19] == b'.'
                && bytes[20..].iter().all(u8::is_ascii_digit);
            let key = regular.then(|| &bytes[..20]);
            if key.is_some() && key == previous {
                if let Some(last) = runs.last_mut() {
                    last.1 += 1;
                    continue;
                }
            }
            previous = key;
            runs.push((i, 1));
        }
        runs
    })
}

/// 每个 SQLite 分组独立持有累计值，严格按查询提供的记录顺序加法。
#[pyclass]
pub struct OrderedWeightSum {
    total: f64,
}

#[pymethods]
impl OrderedWeightSum {
    #[new]
    fn new() -> Self {
        Self { total: 0.0 }
    }

    fn step(&mut self, value: &Bound<'_, PyAny>) -> PyResult<()> {
        // 旧库可能以文本或字节保存数值，沿用 float 的转换与报错行为。
        self.total += if value.is_instance_of::<PyString>() || value.is_instance_of::<PyBytes>() {
            value
                .py()
                .get_type::<pyo3::types::PyFloat>()
                .call1((value,))?
                .extract::<f64>()?
        } else {
            value.extract::<f64>()?
        };
        Ok(())
    }

    fn finalize(&self) -> f64 {
        self.total
    }
}

#[inline]
fn py_min(a: f64, b: f64) -> f64 {
    if b < a {
        b
    } else {
        a
    }
}

#[inline]
fn py_max(a: f64, b: f64) -> f64 {
    if b > a {
        b
    } else {
        a
    }
}

fn decode_floats<const N: usize, T: Into<f64>>(
    view: &Bound<'_, PyMemoryView>,
    buffer: &PyUntypedBuffer,
    decode: fn([u8; N]) -> T,
) -> PyResult<Vec<f64>> {
    if buffer.item_size() != N {
        return Err(PyValueError::new_err(
            "invalid floating-point buffer item size",
        ));
    }
    // 使用同一视图按逻辑顺序复制，兼容负步长和未对齐的内存。
    let bytes = view.call_method0("tobytes")?.cast_into::<PyBytes>()?;
    bytes
        .as_bytes()
        .chunks(N)
        .map(|chunk| {
            chunk
                .try_into()
                .map(decode)
                .map(Into::into)
                .map_err(|_| PyValueError::new_err("incomplete floating-point buffer element"))
        })
        .collect()
}

/// 显式检查格式，避免 PyO3 0.30.1 在小端平台把大端数值当成本机数值。
pub(crate) fn extract_f64_vec(py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<Vec<f64>> {
    if obj.is_exact_instance_of::<PyList>() || obj.is_exact_instance_of::<PyTuple>() {
        return obj.extract::<Vec<f64>>();
    }
    match PyMemoryView::from(obj) {
        Ok(view) => {
            let buffer = PyUntypedBuffer::get(&view)?;
            if buffer.dimensions() != 1 {
                return Err(PyValueError::new_err("expected a one-dimensional buffer"));
            }
            return match buffer.format().to_bytes() {
                b"d" | b"@d" | b"=d" => {
                    if let Ok(native) = buffer.as_typed::<f64>() {
                        return native.to_vec(py);
                    }
                    decode_floats(&view, &buffer, f64::from_ne_bytes)
                }
                b"f" | b"@f" | b"=f" => {
                    if let Ok(native) = buffer.as_typed::<f32>() {
                        return Ok(native.to_vec(py)?.into_iter().map(f64::from).collect());
                    }
                    decode_floats(&view, &buffer, f32::from_ne_bytes)
                }
                b"<d" => decode_floats(&view, &buffer, f64::from_le_bytes),
                b">d" | b"!d" => decode_floats(&view, &buffer, f64::from_be_bytes),
                b"<f" => decode_floats(&view, &buffer, f32::from_le_bytes),
                b">f" | b"!f" => decode_floats(&view, &buffer, f32::from_be_bytes),
                _ => obj.try_iter()?.map(|item| item?.extract::<f64>()).collect(),
            };
        }
        Err(err) if err.is_instance_of::<PyTypeError>(py) => {}
        Err(err) => return Err(err),
    }
    let seq = obj.extract::<Bound<'_, PySequence>>()?;
    let len = seq.len()?;
    let mut out = Vec::with_capacity(len);
    for i in 0..len {
        out.push(seq.get_item(i)?.extract::<f64>()?);
    }
    Ok(out)
}

/// 原地求中位数。长窗口只划分中点，偶数长度时左半区的最大值是另一个中间值。
pub(crate) fn finite_median_in_place(values: &mut [f64]) -> f64 {
    debug_assert!(!values.is_empty());
    let size = values.len();
    if size == 1 {
        return values[0];
    }
    if size == 2 {
        return (values[0] + values[1]) / 2.0;
    }
    if size <= 32 {
        for i in 1..size {
            let val = values[i];
            let mut j = i;
            while j > 0 && values[j - 1] > val {
                values[j] = values[j - 1];
                j -= 1;
            }
            values[j] = val;
        }
    } else {
        let (left, middle, _) = values.select_nth_unstable_by(size / 2, f64::total_cmp);
        if size % 2 == 1 {
            return *middle;
        }
        let lower = left.iter().copied().max_by(f64::total_cmp).unwrap();
        return (lower + *middle) / 2.0;
    }
    if size % 2 == 1 {
        values[size / 2]
    } else {
        (values[size / 2 - 1] + values[size / 2]) / 2.0
    }
}

/// 单遍汇总小端 PCM16：返回 `(样本数, 精确平方和, 绝对峰值)`，u128 自动转为任意精度 Python int。
#[pyfunction]
pub fn pcm16_statistics(py: Python<'_>, raw: &Bound<'_, PyAny>) -> PyResult<(usize, u128, i32)> {
    let py_bytes = raw
        .extract::<Bound<'_, PyBytes>>()
        .map_err(|_| PyTypeError::new_err("PCM16 输入必须是 bytes"))?;
    let slice = py_bytes.as_bytes();
    if slice.len() % 2 != 0 {
        return Err(PyValueError::new_err("ASR WAV 含不完整采样"));
    }
    if slice.len() <= 131_072 {
        Ok(compute_pcm16_stats(slice))
    } else {
        // PyBytes 在整个调用期间持有不可变数据，无须复制长录音。
        Ok(crate::profile::detach(py, move || {
            compute_pcm16_stats(slice)
        }))
    }
}

fn compute_pcm16_stats(raw: &[u8]) -> (usize, u128, i32) {
    let mut square_sum = 0u128;
    let mut peak = 0i32;
    // 分块在 u64 内累加让 LLVM 自动生成 AVX2 vpmaddwd / NEON 向量内积指令，再合入 u128。
    for block in raw.chunks(131_072) {
        let mut subtotal = 0u64;
        for pair in block.chunks_exact(2) {
            let val = i16::from_le_bytes([pair[0], pair[1]]) as i32;
            let mag = val.abs();
            if mag > peak {
                peak = mag;
            }
            subtotal += (val as i64 * val as i64) as u64;
        }
        square_sum += subtotal as u128;
    }
    (raw.len() / 2, square_sum, peak)
}

/// 以纯数值坐标检查候选区间与已选集合是否冲突（冷却距离或包含端点的 IoU 阈值）。
#[pyfunction]
pub fn interval_conflicts(
    py: Python<'_>,
    peak: f64,
    start: f64,
    end: f64,
    selected: Vec<(f64, f64, f64)>,
    cooldown_s: f64,
    iou_threshold: f64,
) -> bool {
    let large = selected.len() >= 256;
    let check = move || {
        for (other_peak, other_start, other_end) in selected {
            let intersection = py_max(0.0, py_min(end, other_end) - py_max(start, other_start));
            let union = py_max(0.0, py_max(end, other_end) - py_min(start, other_start));
            let overlap = if union != 0.0 {
                intersection / union
            } else {
                0.0
            };
            if (peak - other_peak).abs() < cooldown_s || overlap >= iou_threshold {
                return true;
            }
        }
        false
    };
    if large {
        crate::profile::detach(py, check)
    } else {
        check()
    }
}

/// 为主机端 RMS 时间轴构建稳定分桶下标列表，保留边界排除与非有限商异常语义。
#[pyfunction]
pub fn audio_bucket_indices(
    py: Python<'_>,
    times: &Bound<'_, PyAny>,
    duration_s: f64,
    bucket_s: f64,
    count: isize,
) -> PyResult<Vec<Vec<usize>>> {
    let group_count = count.max(0) as usize;
    let mut groups = vec![Vec::new(); group_count];
    if count <= 0 {
        return Ok(groups);
    }
    let offsets = extract_f64_vec(py, times)?;
    if offsets.is_empty() {
        return Ok(groups);
    }
    if bucket_s < 0.0 {
        // 负桶宽涉及列表反向索引和越界错误，交给参考实现。
        return py
            .import("app.accelerators.python_fallback.speedups_round2")?
            .call_method1(
                "audio_bucket_indices",
                (offsets, duration_s, bucket_s, count),
            )?
            .extract();
    }
    if bucket_s == 0.0 {
        // 仅当确实有落入 [0.0, duration_s) 的样本时触发除零，与 Python 循环短路语义一致。
        for &offset in &offsets {
            if !(offset < 0.0 || offset >= duration_s) {
                return Err(PyZeroDivisionError::new_err("float floor division by zero"));
            }
        }
        return Ok(groups);
    }
    crate::profile::detach(py, move || {
        for (position, &offset) in offsets.iter().enumerate() {
            if offset < 0.0 || offset >= duration_s {
                continue;
            }
            groups[bucket_index(offset, bucket_s, group_count)?].push(position);
        }
        Ok(groups)
    })
}

pub(crate) fn bucket_index(offset: f64, bucket_s: f64, group_count: usize) -> PyResult<usize> {
    // 与 Python 的浮点整除一致，先去掉余数，再修正商的舍入误差。
    let div = (offset - offset % bucket_s) / bucket_s;
    let mut quotient = div.floor();
    if div - quotient > 0.5 {
        quotient += 1.0;
    }
    if quotient.is_nan() {
        return Err(PyValueError::new_err("cannot convert float NaN to integer"));
    }
    if quotient.is_infinite() {
        return Err(PyOverflowError::new_err(
            "cannot convert float infinity to integer",
        ));
    }
    let idx = if quotient <= 0.0 {
        0usize
    } else if quotient >= (group_count - 1) as f64 {
        group_count - 1
    } else {
        quotient as usize
    };
    Ok(idx)
}

/// 选择按能量排序且彼此分离的局部峰值偏移。
#[pyfunction]
#[pyo3(signature = (times, rms, limit=4, min_distance_s=25.0, min_prominence=0.15))]
pub fn audio_peak_offsets(
    py: Python<'_>,
    times: &Bound<'_, PyAny>,
    rms: &Bound<'_, PyAny>,
    limit: isize,
    min_distance_s: f64,
    min_prominence: f64,
) -> PyResult<Vec<f64>> {
    let t_vec = extract_f64_vec(py, times)?;
    let r_vec = extract_f64_vec(py, rms)?;
    let size = t_vec.len().min(r_vec.len());
    if size == 0 || limit <= 0 {
        return Ok(Vec::new());
    }
    // NaN 时间不满足排序比较器的传递性，在释放 GIL 前交给参考实现。
    if r_vec[..size].iter().any(|v| !v.is_finite()) || t_vec[..size].iter().any(|v| v.is_nan()) {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        return fb
            .call_method1(
                "audio_peak_offsets",
                (times, rms, limit, min_distance_s, min_prominence),
            )?
            .extract::<Vec<f64>>();
    }
    let lim = limit as usize;
    Ok(crate::profile::detach(py, move || {
        let mut global_index = 0usize;
        let mut global_value = r_vec[0];
        for (idx, &val) in r_vec[..size].iter().enumerate().skip(1) {
            if val > global_value {
                global_value = val;
                global_index = idx;
            }
        }
        let mut scratch = r_vec[..size].to_vec();
        let baseline = finite_median_in_place(&mut scratch);
        let threshold = baseline + py_max(0.0, min_prominence) * py_max(1.0 - baseline, 0.0);

        let mut candidates = vec![global_index];
        if size > 2 {
            for idx in 1..(size - 1) {
                let val = r_vec[idx];
                if idx != global_index
                    && val >= threshold
                    && val >= r_vec[idx - 1]
                    && val > r_vec[idx + 1]
                {
                    candidates.push(idx);
                }
            }
        }
        // 非有限值已在入口分流，正负零并列时和 Python 一样按原始位置排序。
        candidates.sort_by(|&a, &b| {
            r_vec[b]
                .partial_cmp(&r_vec[a])
                .unwrap()
                .then_with(|| a.cmp(&b))
        });

        let minimum_distance = py_max(0.0, min_distance_s);
        let mut selected: Vec<usize> = Vec::with_capacity(lim.min(candidates.len()));
        for idx in candidates {
            let offset = t_vec[idx];
            if selected
                .iter()
                .any(|&chosen| (offset - t_vec[chosen]).abs() < minimum_distance)
            {
                continue;
            }
            selected.push(idx);
            if selected.len() >= lim {
                break;
            }
        }
        let mut result: Vec<f64> = selected.into_iter().map(|idx| t_vec[idx]).collect();
        result.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
        result
    }))
}

/// 从 RMS 包络中提取满足最短持续时间的连续静音区间。
#[pyfunction]
#[pyo3(signature = (times, rms, threshold_ratio=0.15, min_silence_s=0.3))]
pub fn find_silence_ranges(
    py: Python<'_>,
    times: &Bound<'_, PyAny>,
    rms: &Bound<'_, PyAny>,
    threshold_ratio: f64,
    min_silence_s: f64,
) -> PyResult<Vec<(f64, f64)>> {
    let t_vec = extract_f64_vec(py, times)?;
    let r_vec = extract_f64_vec(py, rms)?;
    let size = t_vec.len().min(r_vec.len());
    if size == 0 {
        return Ok(Vec::new());
    }
    Ok(crate::profile::detach(py, move || {
        let hop_s = if size > 1 { t_vec[1] - t_vec[0] } else { 0.1 };
        let mut silences = Vec::new();
        let mut start_index: Option<usize> = None;
        for idx in 0..size {
            if r_vec[idx] < threshold_ratio {
                if start_index.is_none() {
                    start_index = Some(idx);
                }
            } else if let Some(s_idx) = start_index {
                if ((idx - s_idx) as f64) * hop_s >= min_silence_s {
                    silences.push((t_vec[s_idx], t_vec[idx - 1]));
                }
                start_index = None;
            }
        }
        if let Some(s_idx) = start_index {
            if ((size - s_idx) as f64) * hop_s >= min_silence_s {
                silences.push((t_vec[s_idx], t_vec[size - 1]));
            }
        }
        silences
    }))
}

/// 按当前场次滚动历史计算稳健相对增幅（中位数 + MAD）。
#[pyfunction]
pub fn robust_relative_uplift(
    py: Python<'_>,
    current: f64,
    history: &Bound<'_, PyAny>,
) -> PyResult<f64> {
    let raw = extract_f64_vec(py, history)?;
    if !current.is_finite() || raw.is_empty() {
        return Ok(0.0);
    }
    let stats = crate::profile::detach(py, move || {
        let mut clean: Vec<f64> = raw.into_iter().filter(|v| v.is_finite()).collect();
        if clean.is_empty() {
            return None;
        }
        let baseline = finite_median_in_place(&mut clean);
        if !baseline.is_finite() || current <= baseline {
            return Some((baseline, 0.0));
        }
        for v in &mut clean {
            *v = (*v - baseline).abs();
        }
        Some((baseline, finite_median_in_place(&mut clean)))
    });
    let Some((baseline, mad)) = stats else {
        return Ok(0.0);
    };
    if !baseline.is_finite() {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        return fb
            .call_method1("robust_relative_uplift", (current, history))?
            .extract::<f64>();
    }
    if current <= baseline {
        return Ok(0.0);
    }
    uplift_from_stats(current, baseline, mad)
}

pub(crate) fn uplift_from_stats(current: f64, baseline: f64, mad: f64) -> PyResult<f64> {
    let scale = py_max(1e-3, baseline.abs() * 0.10);
    let denom = baseline + scale;
    if denom == 0.0 {
        return Err(PyZeroDivisionError::new_err("float division by zero"));
    }
    let argument = (current + scale) / denom;
    if argument.is_nan() {
        // 极大有限正值使分子分母同时溢出，参考实现的 min(1.0, NaN) 取上限。
        return Ok(1.0);
    }
    if argument <= 0.0 {
        return Err(PyValueError::new_err("math domain error"));
    }
    let ratio_score = argument.log2() / 3.0;
    let relative_score = ((current - baseline) / (baseline.abs() + scale)) / 2.0;
    let robust_score = if mad <= 1e-9 {
        0.0
    } else {
        ((current - baseline) / (1.4826 * mad)) / 6.0
    };
    Ok(py_max(ratio_score, py_max(relative_score, robust_score)).clamp(0.0, 1.0))
}

/// 按固定秒数分桶并返回弹幕速率中位数与样本总数。
#[pyfunction]
#[pyo3(signature = (timestamps_seconds, bucket_s=10.0))]
pub fn danmaku_baseline_rate(
    py: Python<'_>,
    timestamps_seconds: &Bound<'_, PyAny>,
    bucket_s: f64,
) -> PyResult<(f64, usize)> {
    let ts = extract_f64_vec(py, timestamps_seconds)?;
    let n = ts.len();
    if n < 10 {
        return Ok((0.0, 0));
    }
    if bucket_s == 0.0 {
        return Err(PyZeroDivisionError::new_err("float division by zero"));
    }
    let t0 = ts[0];
    if !t0.is_finite() || !bucket_s.is_finite() {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        return fb
            .call_method1("danmaku_baseline_rate", (timestamps_seconds, bucket_s))?
            .extract::<(f64, usize)>();
    }

    let result = crate::profile::detach(py, move || {
        let mut buckets: HashMap<i64, usize> = HashMap::new();
        let mut prev_idx: Option<i64> = None;
        let mut run = 0usize;
        for &t in &ts {
            let q = (t - t0) / bucket_s;
            if !q.is_finite() || q.abs() >= (i64::MAX as f64) {
                return None;
            }
            let idx = q.trunc() as i64;
            if Some(idx) == prev_idx {
                run += 1;
            } else {
                if let Some(p) = prev_idx {
                    *buckets.entry(p).or_insert(0) += run;
                }
                prev_idx = Some(idx);
                run = 1;
            }
        }
        if let Some(p) = prev_idx {
            *buckets.entry(p).or_insert(0) += run;
        }

        let mut rates: Vec<f64> = buckets
            .values()
            .map(|&count| (count as f64) / bucket_s)
            .collect();
        let med = finite_median_in_place(&mut rates);
        Some((med, n))
    });
    if let Some(rate) = result {
        return Ok(rate);
    }
    py.import("app.accelerators.python_fallback.speedups_round2")?
        .call_method1("danmaku_baseline_rate", (timestamps_seconds, bucket_s))?
        .extract()
}

#[inline]
fn srt_time_in_fast_range(t: f64) -> bool {
    (0.0..SRT_FAST_UPPER_BOUND_S).contains(&t)
}

#[inline]
fn fast_time_milliseconds(mut t: f64) -> i64 {
    let h = (t / 3600.0) as i64;
    t -= (h as f64) * 3600.0;
    let m = (t / 60.0) as i64;
    t -= (m as f64) * 60.0;
    let s = t as i64;
    let ms = ((t - (s as f64)) * 1000.0) as i64;
    ((h * 60 + m) * 60 + s) * 1000 + ms
}

#[inline]
fn write_fast_fmt_time(out: &mut String, mut t: f64) {
    let h = (t / 3600.0) as i64;
    t -= (h as f64) * 3600.0;
    let m = (t / 60.0) as i64;
    t -= (m as f64) * 60.0;
    let s = t as i64;
    let ms = ((t - (s as f64)) * 1000.0) as i64;
    let _ = write!(out, "{h:02}:{m:02}:{s:02},{ms:03}");
}

#[inline]
fn write_fast_milliseconds(out: &mut String, value: i64) {
    let seconds_total = value.div_euclid(1000);
    let fraction = value.rem_euclid(1000);
    let minutes_total = seconds_total.div_euclid(60);
    let seconds = seconds_total.rem_euclid(60);
    let hours = minutes_total.div_euclid(60);
    let minutes = minutes_total.rem_euclid(60);
    let _ = write!(out, "{hours:02}:{minutes:02}:{seconds:02},{fraction:03}");
}

type SubtitleRow = (f64, f64, String);

#[derive(Clone, Copy)]
struct SubtitleOptions {
    max_chars: isize,
    min_display_ms: i64,
    max_display_ms: i64,
    line_gap_ms: i64,
    duration_s: Option<f64>,
}

#[derive(Clone, Copy)]
enum SubtitleFormat {
    Rows,
    Srt,
    Ass,
}

fn compute_subtitle_rows(words: Vec<SubtitleRow>, options: SubtitleOptions) -> Vec<SubtitleRow> {
    let Some(first) = words.first() else {
        return Vec::new();
    };
    let mut current = (first.0, first.1, String::new());
    let mut count = 0;
    let gap = options.line_gap_ms as f64 / 1000.0;
    let limit = options
        .duration_s
        .map(|d| (d * 1000.0).round_ties_even() as i64);
    let mut rows = Vec::new();
    let mut emit = |(start, mut end, mut text): SubtitleRow, next: Option<f64>| {
        let duration = (end - start) * 1000.0;
        if duration < options.min_display_ms as f64 {
            end = start + options.min_display_ms as f64 / 1000.0;
        } else if duration > options.max_display_ms as f64 {
            end = start + options.max_display_ms as f64 / 1000.0;
        }
        if let Some(cap) = limit {
            let left = fast_time_milliseconds(start);
            let right = fast_time_milliseconds(end)
                .min(cap)
                .min(next.map_or(cap, fast_time_milliseconds));
            if left < right {
                if next.is_none() {
                    // Python rstrip 还会移除四个 ASCII 信息分隔符。
                    let len = text
                        .trim_end_matches(|c: char| {
                            c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)
                        })
                        .len();
                    text.truncate(len);
                }
                rows.push((left as f64 / 1000.0, right as f64 / 1000.0, text));
            }
        } else {
            rows.push((start, end, text));
        }
    };
    // 空词可能触发断句，但末尾整组为空时不产生下一行，也不应截断上一行。
    let last_text = words.iter().rposition(|row| !row.2.is_empty());
    for (index, (start, end, text)) in words.into_iter().enumerate() {
        let length = text.chars().count() as isize;
        let separate = current
            .2
            .as_bytes()
            .last()
            .is_some_and(u8::is_ascii_alphanumeric)
            && text
                .as_bytes()
                .first()
                .is_some_and(u8::is_ascii_alphanumeric);
        if !current.2.is_empty()
            && (count + length + separate as isize > options.max_chars || start - current.1 >= gap)
        {
            emit(
                current,
                last_text.is_some_and(|last| index <= last).then_some(start),
            );
            current = (start, end, text);
            count = length;
        } else {
            current.1 = end;
            if separate {
                current.2.push(' ');
                count += 1;
            }
            current.2.push_str(&text);
            count += length;
        }
    }
    if !current.2.is_empty() {
        emit(current, None);
    }
    rows
}

fn srt(rows: Vec<SubtitleRow>, capped: bool) -> String {
    let mut out = String::with_capacity(rows.len() * 48);
    for (index, (start, end, text)) in rows.into_iter().enumerate() {
        if index > 0 {
            out.push('\n');
        }
        let _ = writeln!(out, "{}", index + 1);
        if capped {
            write_fast_milliseconds(&mut out, (start * 1000.0).round_ties_even() as i64);
            out.push_str(" --> ");
            write_fast_milliseconds(&mut out, (end * 1000.0).round_ties_even() as i64);
        } else {
            write_fast_fmt_time(&mut out, start);
            out.push_str(" --> ");
            write_fast_fmt_time(&mut out, end);
        }
        let _ = writeln!(out, "\n{text}");
    }
    out
}

fn subtitles<'py>(
    py: Python<'py>,
    words: &Bound<'py, PyAny>,
    options: SubtitleOptions,
    format: SubtitleFormat,
) -> PyResult<Bound<'py, PyAny>> {
    let SubtitleOptions {
        max_chars,
        min_display_ms,
        max_display_ms,
        line_gap_ms,
        duration_s,
    } = options;
    if min_display_ms < 0 || max_display_ms < 0 {
        return Err(PyValueError::new_err("字幕显示时长不能为负数"));
    }
    let seq = words.extract::<Bound<'_, PySequence>>()?;
    let n = seq.len()?;
    if n != 0 && duration_s.is_some_and(|d| !d.is_finite()) {
        return Err(PyValueError::new_err("字幕时长必须为有限值"));
    }
    let reference = || {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        let kwargs = pyo3::types::PyDict::new(py);
        kwargs.set_item("duration_s", duration_s)?;
        let method = match format {
            SubtitleFormat::Rows => "group_subtitle_rows",
            SubtitleFormat::Srt => "group_srt_blocks",
            SubtitleFormat::Ass => "render_styled_subtitle_events",
        };
        fb.call_method(
            method,
            (
                words,
                max_chars,
                min_display_ms,
                max_display_ms,
                line_gap_ms,
            ),
            Some(&kwargs),
        )
    };
    if duration_s.is_some_and(|d| !srt_time_in_fast_range(d)) || min_display_ms > 1_000_000_000_000
    {
        return reference();
    }
    let mut parsed = Vec::with_capacity(n);
    for i in 0..n {
        let item = seq.get_item(i)?;
        let row = item.extract::<Bound<'_, PySequence>>()?;
        if row.len()? != 3 {
            return reference();
        }
        let start = row.get_item(0)?.extract::<f64>()?;
        let end = row.get_item(1)?.extract::<f64>()?;
        if !start.is_finite() || !end.is_finite() {
            return Err(PyValueError::new_err("字幕时间必须为有限值"));
        }
        if !srt_time_in_fast_range(start) || !srt_time_in_fast_range(end) {
            return reference();
        }
        let text = row
            .get_item(2)?
            .extract::<Bound<'_, PyString>>()
            .map_err(|_| PyTypeError::new_err("SRT 词条文本必须为字符串"))?;
        let Ok(utf8) = text.to_str() else {
            return reference();
        };
        parsed.push((start, end, utf8.to_owned()));
    }
    match format {
        SubtitleFormat::Rows => {
            let rows = crate::profile::detach(py, move || compute_subtitle_rows(parsed, options));
            Ok(PyList::new(py, rows)?.into_any())
        }
        SubtitleFormat::Srt => {
            let result = crate::profile::detach(py, move || {
                srt(compute_subtitle_rows(parsed, options), duration_s.is_some())
            });
            Ok(PyString::new(py, &result).into_any())
        }
        SubtitleFormat::Ass => {
            let props = crate::danmaku_ass::subtitle_properties(py, &parsed)?;
            let result = crate::profile::detach(py, move || {
                crate::danmaku_ass::subtitle_events(compute_subtitle_rows(parsed, options), &props)
            });
            Ok(PyString::new(py, &result).into_any())
        }
    }
}

macro_rules! subtitle_entry {
    ($name:ident, $format:ident, $signature:tt) => {
        #[pyfunction]
        #[pyo3(signature = $signature)]
        pub fn $name<'py>(
            py: Python<'py>,
            words: &Bound<'py, PyAny>,
            max_chars: isize,
            min_display_ms: i64,
            max_display_ms: i64,
            line_gap_ms: i64,
            duration_s: Option<f64>,
        ) -> PyResult<Bound<'py, PyAny>> {
            subtitles(
                py,
                words,
                SubtitleOptions {
                    max_chars,
                    min_display_ms,
                    max_display_ms,
                    line_gap_ms,
                    duration_s,
                },
                SubtitleFormat::$format,
            )
        }
    };
}

subtitle_entry!(group_srt_blocks, Srt, (words, max_chars=14, min_display_ms=800, max_display_ms=5000, line_gap_ms=200, *, duration_s=None));
subtitle_entry!(group_subtitle_rows, Rows, (words, max_chars, min_display_ms, max_display_ms, line_gap_ms, *, duration_s));
subtitle_entry!(render_styled_subtitle_events, Ass, (words, max_chars, min_display_ms, max_display_ms, line_gap_ms, *, duration_s));
