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

/// 原地计算全有限 `f64` 缓冲区的中位数（小输入走插入排序，长输入走 `sort_unstable_by`）。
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
        values.sort_unstable_by(f64::total_cmp);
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
        let owned = slice.to_vec();
        Ok(crate::profile::detach(py, move || {
            compute_pcm16_stats(&owned)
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
    peak: f64,
    start: f64,
    end: f64,
    selected: Vec<(f64, f64, f64)>,
    cooldown_s: f64,
    iou_threshold: f64,
) -> bool {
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
    for (position, &offset) in offsets.iter().enumerate() {
        if offset < 0.0 || offset >= duration_s {
            continue;
        }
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
        groups[idx].push(position);
    }
    Ok(groups)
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
    if r_vec[..size].iter().any(|v| !v.is_finite()) {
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
        candidates.sort_by(|&a, &b| (-r_vec[a]).total_cmp(&(-r_vec[b])).then_with(|| a.cmp(&b)));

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
    let mut clean: Vec<f64> = raw.into_iter().filter(|v| v.is_finite()).collect();
    if clean.is_empty() {
        return Ok(0.0);
    }
    let baseline = finite_median_in_place(&mut clean);
    if !baseline.is_finite() {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        return fb
            .call_method1("robust_relative_uplift", (current, history))?
            .extract::<f64>();
    }
    if current <= baseline {
        return Ok(0.0);
    }
    for v in &mut clean {
        *v = (*v - baseline).abs();
    }
    let mad = finite_median_in_place(&mut clean);
    let scale = py_max(1e-3, baseline.abs() * 0.10);
    let denom = baseline + scale;
    if denom == 0.0 {
        return Err(PyZeroDivisionError::new_err("float division by zero"));
    }
    let argument = (current + scale) / denom;
    if !(argument > 0.0) {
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

    let mut buckets: HashMap<i64, usize> = HashMap::new();
    let mut prev_idx: Option<i64> = None;
    let mut run = 0usize;
    for &t in &ts {
        let q = (t - t0) / bucket_s;
        if !q.is_finite() || q.abs() >= (i64::MAX as f64) {
            let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
            return fb
                .call_method1("danmaku_baseline_rate", (timestamps_seconds, bucket_s))?
                .extract::<(f64, usize)>();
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
    Ok((med, n))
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

/// 把词级条目聚合成 SRT 字幕块文本。
#[pyfunction]
#[pyo3(signature = (words, max_chars=14, min_display_ms=800, max_display_ms=5000, line_gap_ms=200, *, duration_s=None))]
pub fn group_srt_blocks(
    py: Python<'_>,
    words: &Bound<'_, PyAny>,
    max_chars: isize,
    min_display_ms: i64,
    max_display_ms: i64,
    line_gap_ms: i64,
    duration_s: Option<f64>,
) -> PyResult<String> {
    if min_display_ms < 0 || max_display_ms < 0 {
        return Err(PyValueError::new_err("字幕显示时长不能为负数"));
    }
    let seq = words.extract::<Bound<'_, PySequence>>()?;
    let n = seq.len()?;
    if n == 0 {
        return Ok(String::new());
    }
    if let Some(d) = duration_s {
        if !d.is_finite() {
            return Err(PyValueError::new_err("字幕时长必须为有限值"));
        }
    }

    let mut parsed: Vec<(f64, f64, String, usize)> = Vec::with_capacity(n);
    let mut needs_reference_time = duration_s.is_some_and(|d| !srt_time_in_fast_range(d));

    for i in 0..n {
        let item = seq.get_item(i)?;
        let item_seq = item.extract::<Bound<'_, PySequence>>()?;
        let start = item_seq.get_item(0)?.extract::<f64>()?;
        let end = item_seq.get_item(1)?.extract::<f64>()?;
        if !start.is_finite() || !end.is_finite() {
            return Err(PyValueError::new_err("字幕时间必须为有限值"));
        }
        let text_obj = item_seq.get_item(2)?;
        let py_str = text_obj
            .extract::<Bound<'_, PyString>>()
            .map_err(|_| PyTypeError::new_err("SRT 词条文本必须为字符串"))?;
        let char_len = py_str.len()?;
        let Ok(utf8) = py_str.to_str() else {
            // 含孤立代理码点时直接交由 Python 参考实现保持无损文本。
            let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
            let kwargs = pyo3::types::PyDict::new(py);
            kwargs.set_item("duration_s", duration_s)?;
            return fb
                .call_method(
                    "group_srt_blocks",
                    (
                        words,
                        max_chars,
                        min_display_ms,
                        max_display_ms,
                        line_gap_ms,
                    ),
                    Some(&kwargs),
                )?
                .extract::<String>();
        };
        if !srt_time_in_fast_range(start) || !srt_time_in_fast_range(end) {
            needs_reference_time = true;
        }
        parsed.push((start, end, utf8.to_owned(), char_len));
    }

    if needs_reference_time {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        let kwargs = pyo3::types::PyDict::new(py);
        kwargs.set_item("duration_s", duration_s)?;
        return fb
            .call_method(
                "group_srt_blocks",
                (
                    words,
                    max_chars,
                    min_display_ms,
                    max_display_ms,
                    line_gap_ms,
                ),
                Some(&kwargs),
            )?
            .extract::<String>();
    }

    let max_chars_cap = max_chars;
    Ok(crate::profile::detach(py, move || {
        let line_gap_s = (line_gap_ms as f64) / 1000.0;
        let mut blocks_start = Vec::new();
        let mut blocks_end = Vec::new();
        let mut blocks_text = Vec::new();

        let mut cur_start = parsed[0].0;
        let mut cur_end = parsed[0].1;
        let mut cur_text = String::new();
        let mut cur_chars: isize = 0;

        for (start, end, word_text, word_chars) in parsed {
            let wc = word_chars as isize;
            if !cur_text.is_empty()
                && (cur_chars + wc > max_chars_cap || start - cur_end >= line_gap_s)
            {
                blocks_start.push(cur_start);
                blocks_end.push(cur_end);
                blocks_text.push(std::mem::take(&mut cur_text));
                cur_chars = 0;
                cur_start = start;
            }
            cur_text.push_str(&word_text);
            cur_chars += wc;
            cur_end = end;
        }
        if !cur_text.is_empty() {
            blocks_start.push(cur_start);
            blocks_end.push(cur_end);
            blocks_text.push(cur_text);
        }

        let block_count = blocks_start.len();
        let limit_ms = duration_s.map(|d| (d * 1000.0).round_ties_even() as i64);
        let mut out = String::with_capacity(block_count * 48);
        let mut emitted = 0usize;

        for i in 0..block_count {
            let fstart = blocks_start[i];
            let mut fend = blocks_end[i];
            let dur_ms = (fend - fstart) * 1000.0;
            if dur_ms < (min_display_ms as f64) {
                fend = fstart + (min_display_ms as f64) / 1000.0;
            } else if dur_ms > (max_display_ms as f64) {
                fend = fstart + (max_display_ms as f64) / 1000.0;
            }

            if let Some(limit) = limit_ms {
                let start_ms = fast_time_milliseconds(fstart);
                let next_cap = if i + 1 < block_count {
                    fast_time_milliseconds(blocks_start[i + 1])
                } else {
                    limit
                };
                let end_ms = fast_time_milliseconds(fend).min(limit).min(next_cap);
                if start_ms < end_ms {
                    if emitted > 0 {
                        out.push('\n');
                    }
                    emitted += 1;
                    let content = if i + 1 == block_count {
                        blocks_text[i].trim_end()
                    } else {
                        blocks_text[i].as_str()
                    };
                    let _ = writeln!(out, "{emitted}");
                    write_fast_milliseconds(&mut out, start_ms);
                    out.push_str(" --> ");
                    write_fast_milliseconds(&mut out, end_ms);
                    out.push('\n');
                    out.push_str(content);
                    out.push('\n');
                }
            } else {
                if emitted > 0 {
                    out.push('\n');
                }
                emitted += 1;
                let _ = writeln!(out, "{emitted}");
                write_fast_fmt_time(&mut out, fstart);
                out.push_str(" --> ");
                write_fast_fmt_time(&mut out, fend);
                out.push('\n');
                out.push_str(&blocks_text[i]);
                out.push('\n');
            }
        }
        out
    }))
}
