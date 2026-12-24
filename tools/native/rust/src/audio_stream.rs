//! 面向过程流式单遍 PCM16 音频能量累加器与审片波形峰值分桶 SIMD 内核（零临时文件）。
//!
//! - `PcmStreamAccumulator`：直接消费 FFmpeg `s16le` 管道的任意大小字节块（自动跨块拼接奇数字节），
//!   在 `u64` 整数域单遍累加每帧平方和并输出紧凑小端 `f32` 帧 RMS 字节流，消除整段临时文件读写与全量浮点数组展开。
//! - `pcm16_waveform_peaks`：单遍扫描内存 `s16le` 缓冲区并按指定分辨率提取归一化波形峰值（精确对齐 Python 4 位偶数舍入）。

use crate::round_similarity;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

const FRAME: usize = 512;
const CONTEXT: usize = 64;

/// 只接收当前块及其前缀上下文，直接写入 ONNX 输入的连续内存。
#[pyfunction]
pub fn silero_block<'py>(
    py: Python<'py>,
    raw: &[u8],
    first: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    let prefix = if first { 0 } else { CONTEXT };
    if raw.len() % 4 != 0 || raw.len() / 4 <= prefix || raw.len() / 4 - prefix > FRAME * 512 {
        return Err(PyValueError::new_err("无效的 Silero 帧块长度"));
    }
    let frames = (raw.len() / 4 - prefix).div_ceil(FRAME);
    let width = (FRAME + CONTEXT) * 4;
    PyBytes::new_with(py, frames * width, |output| {
        crate::profile::detach(py, || {
            for (i, dst) in output.chunks_exact_mut(width).enumerate() {
                let offset = i * FRAME + prefix;
                let start = offset.saturating_sub(CONTEXT) * 4;
                let target = CONTEXT.saturating_sub(offset) * 4;
                let count = (raw.len() - start).min(width - target);
                dst[target..target + count].copy_from_slice(&raw[start..start + count]);
            }
        });
        Ok(())
    })
}

/// Silero 6.3 的 16 kHz 区间规则。最长停顿并列时取最早一次。
#[pyfunction]
pub fn silero_spans(
    py: Python<'_>,
    raw: &[u8],
    samples: usize,
    max_seconds: f64,
    min_ms: f64,
    silence_threshold: f64,
) -> PyResult<Vec<(usize, usize)>> {
    if raw.len() % 4 != 0 || raw.len() / 4 != samples.div_ceil(FRAME) {
        return Err(PyValueError::new_err("Silero 概率数与帧数不符"));
    }
    Ok(crate::profile::detach(py, || {
        const PAD: usize = 6400;
        let limit = max_seconds * 16000.0 - FRAME as f64 - (2 * PAD) as f64;
        let minimum = min_ms * 16.0;
        let mut spans = Vec::new();
        let mut begin = None;
        let mut pause = None;
        let mut longest = (0, 0);
        for (i, bytes) in raw.chunks_exact(4).enumerate() {
            let p = f32::from_ne_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]);
            let now = i * FRAME;
            if p >= 0.5 {
                if let Some(end) = pause.take() {
                    let gap = now - end;
                    if gap > 1568 && gap > longest.1 {
                        longest = (end, gap);
                    }
                }
                if begin.is_none() {
                    begin = Some(now);
                    continue;
                }
            }
            let Some(start) = begin else {
                continue;
            };
            if (now - start) as f64 > limit {
                if longest.1 == 0 {
                    spans.push((start, now));
                    begin = if pause.is_some() || f64::from(p) < silence_threshold {
                        None
                    } else {
                        Some(now)
                    };
                    pause = None;
                    continue;
                }
                spans.push((start, longest.0));
                begin = Some(longest.0 + longest.1);
                longest = (0, 0);
                pause = None;
            }
            if f64::from(p) < silence_threshold {
                let end = *pause.get_or_insert(now);
                if now - end >= 32000 {
                    if (end - start) as f64 > minimum {
                        spans.push((start, end));
                    }
                    begin = None;
                    pause = None;
                    longest = (0, 0);
                }
            }
        }
        if let Some(start) = begin {
            if (samples - start) as f64 > minimum {
                spans.push((start, samples));
            }
        }
        // 相邻区间各分一半可用间隙，奇数间隙保留一个样本。
        let mut previous = 0;
        for i in 0..spans.len() {
            let next = spans
                .get(i + 1)
                .map_or(PAD, |s| ((s.0 - spans[i].1) / 2).min(PAD));
            let (left, right) = &mut spans[i];
            *left = left.saturating_sub(if i == 0 { PAD } else { previous });
            *right = right.saturating_add(next).min(samples);
            previous = next;
        }
        spans
    }))
}

/// 单遍完成小端 PCM16 到本机字节序 float32 的转换和缩放。
#[pyfunction]
pub fn pcm16_float32<'py>(py: Python<'py>, raw: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
    if raw.len() % 2 != 0 || raw.len() > isize::MAX as usize / 2 {
        return Err(PyValueError::new_err("无效的 PCM16 帧长度"));
    }
    PyBytes::new_with(py, raw.len() * 2, |output| {
        crate::profile::detach(py, || {
            for (src, dst) in raw.chunks_exact(2).zip(output.chunks_exact_mut(4)) {
                let value = f32::from(i16::from_le_bytes([src[0], src[1]])) * (1.0 / 32768.0);
                dst.copy_from_slice(&value.to_ne_bytes());
            }
        });
        Ok(())
    })
}

/// 审片波形单遍峰值分桶核：替代 Python `struct.unpack_from("<h", ...)` 双层循环。
#[pyfunction]
pub fn pcm16_waveform_peaks(py: Python<'_>, raw: &[u8], resolution: isize) -> PyResult<Vec<f64>> {
    if resolution <= 0 {
        return Ok(Vec::new());
    }
    let resolution = resolution as usize;
    let sample_count = raw.len() / 2;
    if sample_count < resolution {
        return Ok(vec![0.0; resolution]);
    }
    let valid = &raw[..sample_count * 2];
    let peaks = crate::profile::detach(py, || {
        let mut out = Vec::with_capacity(resolution);
        for i in 0..resolution {
            let start = (i * sample_count) / resolution;
            let end = ((i + 1) * sample_count) / resolution;
            let slice = &valid[start * 2..end * 2];
            let mut max_val: u32 = 0;

            // 16 样本（32 字节）展开循环，便于编译器自动生成 AVX2/NEON `pabsw` + `pmaxuw` 向量指令。
            let mut chunks32 = slice.chunks_exact(32);
            for block in &mut chunks32 {
                let mut block_max: u32 = 0;
                for pair in block.chunks_exact(2) {
                    let v = i16::from_le_bytes([pair[0], pair[1]]) as i32;
                    let mag = v.unsigned_abs();
                    if mag > block_max {
                        block_max = mag;
                    }
                }
                if block_max > max_val {
                    max_val = block_max;
                }
            }
            for pair in chunks32.remainder().chunks_exact(2) {
                let v = i16::from_le_bytes([pair[0], pair[1]]) as i32;
                let mag = v.unsigned_abs();
                if mag > max_val {
                    max_val = mag;
                }
            }
            let normalized = (max_val as f64) / 32768.0;
            out.push(round_similarity(normalized));
        }
        out
    });
    Ok(peaks)
}

#[inline]
fn frame_rms_from_sq_sum(sq_sum: u64, width: usize) -> f32 {
    let denom = (width as f64) * 1_073_741_824.0; // width * 32768^2
    let mean_sq = ((sq_sum as f64) / denom) as f32;
    (mean_sq + 1e-12_f32).sqrt()
}

#[inline]
fn sum_squares_i16_le(bytes: &[u8]) -> u64 {
    let mut total: u64 = 0;
    let mut chunks32 = bytes.chunks_exact(32);
    for block in &mut chunks32 {
        let mut s0: u64 = 0;
        let mut s1: u64 = 0;
        let mut s2: u64 = 0;
        let mut s3: u64 = 0;
        for q in block.chunks_exact(8) {
            let v0 = i16::from_le_bytes([q[0], q[1]]) as i64;
            let v1 = i16::from_le_bytes([q[2], q[3]]) as i64;
            let v2 = i16::from_le_bytes([q[4], q[5]]) as i64;
            let v3 = i16::from_le_bytes([q[6], q[7]]) as i64;
            s0 += (v0 * v0) as u64;
            s1 += (v1 * v1) as u64;
            s2 += (v2 * v2) as u64;
            s3 += (v3 * v3) as u64;
        }
        total += (s0 + s1) + (s2 + s3);
    }
    for pair in chunks32.remainder().chunks_exact(2) {
        let v = i16::from_le_bytes([pair[0], pair[1]]) as i64;
        total += (v * v) as u64;
    }
    total
}

/// 面向过程流式单遍 PCM16 帧 RMS 累加器。
///
/// 支持任意奇偶长度的管道分块输入，峰值内存仅保存每帧 4 字节 RMS 结果。
#[pyclass]
pub struct PcmStreamAccumulator {
    hop_samples: usize,
    pending_byte: Option<u8>,
    cur_frame_sq: u64,
    cur_frame_samples: usize,
    total_samples: usize,
    frame_rms_le_bytes: Vec<u8>,
    finished: bool,
}

#[pymethods]
impl PcmStreamAccumulator {
    #[new]
    #[pyo3(signature = (hop_samples))]
    pub fn new(hop_samples: usize) -> PyResult<Self> {
        if hop_samples == 0 {
            return Err(PyValueError::new_err("hop_samples 必须大于 0"));
        }
        Ok(Self {
            hop_samples,
            pending_byte: None,
            cur_frame_sq: 0,
            cur_frame_samples: 0,
            total_samples: 0,
            frame_rms_le_bytes: Vec::with_capacity(4096),
            finished: false,
        })
    }

    /// 喂入一段原始 `s16le` 字节流；在消费期间释放 GIL。
    pub fn feed(&mut self, py: Python<'_>, chunk: &[u8]) -> PyResult<()> {
        if self.finished {
            return Err(PyValueError::new_err(
                "PcmStreamAccumulator 已完成，不能继续写入",
            ));
        }
        if chunk.is_empty() {
            return Ok(());
        }

        let hop = self.hop_samples;
        let mut pending = self.pending_byte;
        let mut cur_sq = self.cur_frame_sq;
        let mut cur_cnt = self.cur_frame_samples;
        let mut total_cnt = self.total_samples;
        let mut out_bytes = std::mem::take(&mut self.frame_rms_le_bytes);

        crate::profile::detach(py, || {
            let mut slice = chunk;
            if let Some(lo) = pending.take() {
                let hi = slice[0];
                slice = &slice[1..];
                let v = i16::from_le_bytes([lo, hi]) as i64;
                cur_sq += (v * v) as u64;
                cur_cnt += 1;
                total_cnt += 1;
                if cur_cnt == hop {
                    let rms = frame_rms_from_sq_sum(cur_sq, hop);
                    out_bytes.extend_from_slice(&rms.to_le_bytes());
                    cur_sq = 0;
                    cur_cnt = 0;
                }
            }

            if slice.len() % 2 == 1 {
                pending = Some(slice[slice.len() - 1]);
                slice = &slice[..slice.len() - 1];
            }

            while !slice.is_empty() {
                let avail_samples = slice.len() / 2;
                let need_samples = hop - cur_cnt;
                let take_samples = avail_samples.min(need_samples);
                let take_bytes = take_samples * 2;
                cur_sq += sum_squares_i16_le(&slice[..take_bytes]);
                cur_cnt += take_samples;
                total_cnt += take_samples;
                slice = &slice[take_bytes..];

                if cur_cnt == hop {
                    let rms = frame_rms_from_sq_sum(cur_sq, hop);
                    out_bytes.extend_from_slice(&rms.to_le_bytes());
                    cur_sq = 0;
                    cur_cnt = 0;
                }
            }
        });

        self.pending_byte = pending;
        self.cur_frame_sq = cur_sq;
        self.cur_frame_samples = cur_cnt;
        self.total_samples = total_cnt;
        self.frame_rms_le_bytes = out_bytes;
        Ok(())
    }

    /// 结束流式输入，校验采样完整性并返回 `(total_samples, packed_float32_le_rms_bytes)`。
    pub fn finish<'py>(&mut self, py: Python<'py>) -> PyResult<(usize, Bound<'py, PyBytes>)> {
        if self.finished {
            return Err(PyValueError::new_err(
                "PcmStreamAccumulator.finish() 不可重复调用",
            ));
        }
        self.finished = true;
        if self.pending_byte.is_some() {
            return Err(PyValueError::new_err("解码得到不完整的 PCM16 采样"));
        }
        if self.total_samples > 0
            && self.total_samples < self.hop_samples
            && self.frame_rms_le_bytes.is_empty()
        {
            let rms = frame_rms_from_sq_sum(self.cur_frame_sq, self.cur_frame_samples);
            self.frame_rms_le_bytes
                .extend_from_slice(&rms.to_le_bytes());
        }
        let packed = PyBytes::new(py, &self.frame_rms_le_bytes);
        Ok((self.total_samples, packed))
    }
}
