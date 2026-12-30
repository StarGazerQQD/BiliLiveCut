use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;
use std::f64::consts::TAU;
use std::sync::OnceLock;

const FFT: usize = 512;
const WINDOW: usize = 400;
const STEP: usize = 160;
const BINS: usize = 80;

struct Plan {
    window: [f64; WINDOW],
    rotation: [(f64, f64); FFT / 2],
    filters: [Vec<(usize, f64)>; BINS],
}

impl Plan {
    fn new(high: f64) -> Self {
        let mel = |hz: f64| (hz / 700.0).ln_1p() * 1127.0;
        let low = mel(20.0);
        let gap = (mel(high) - low) / (BINS + 1) as f64;
        Self {
            window: std::array::from_fn(|i| {
                (0.5 - 0.5 * (TAU * i as f64 / (WINDOW - 1) as f64).cos()).powf(0.85)
            }),
            rotation: std::array::from_fn(|i| (-TAU * i as f64 / FFT as f64).sin_cos()),
            filters: std::array::from_fn(|i| {
                let center = low + gap * (i + 1) as f64;
                (0..FFT / 2)
                    .filter_map(|k| {
                        let weight =
                            1.0 - (mel(k as f64 * 16000.0 / FFT as f64) - center).abs() / gap;
                        (weight > 0.0).then_some((k, weight))
                    })
                    .collect()
            }),
        }
    }

    fn frame(&self, raw: &[u8], frame: usize, out: &mut [u8]) {
        let count = raw.len() / 4;
        let mut samples = [0.0; WINDOW];
        // snip_edges=false，首帧从 -120 开始，两端对称延拓并重复边界样本。
        for (j, value) in samples.iter_mut().enumerate() {
            let index = (frame * STEP + j) as isize - 120;
            let pos = if index < 0 {
                (-index - 1) as usize
            } else if index as usize >= count {
                2 * count - index as usize - 1
            } else {
                index as usize
            };
            *value = f64::from(read(raw, pos));
        }
        let mean = samples.iter().sum::<f64>() / WINDOW as f64;
        let mut re = [0.0; FFT];
        let mut im = [0.0; FFT];
        let mut previous = samples[0] - mean;
        for (i, value) in samples.into_iter().enumerate() {
            let sample = value - mean;
            let reversed = i.reverse_bits() >> (usize::BITS - FFT.ilog2());
            re[reversed] = (sample - 0.97 * previous) * self.window[i];
            previous = sample;
        }
        // 固定 512 点基二蝶形运算。补零部分已在栈上初始化，旋转因子由所有帧共用。
        for stage in 0..FFT.ilog2() {
            let half = 1 << stage;
            let step = FFT / (2 * half);
            for start in (0..FFT).step_by(2 * half) {
                for k in 0..half {
                    let a = start + k;
                    let b = a + half;
                    let (sin, cos) = self.rotation[k * step];
                    let r = cos * re[b] - sin * im[b];
                    let i = cos * im[b] + sin * re[b];
                    re[b] = re[a] - r;
                    im[b] = im[a] - i;
                    re[a] += r;
                    im[a] += i;
                }
            }
        }
        for k in 0..FFT / 2 {
            re[k] = re[k] * re[k] + im[k] * im[k];
        }
        for (filter, dst) in self.filters.iter().zip(out.chunks_exact_mut(4)) {
            let power: f64 = filter.iter().map(|&(k, w)| re[k] * w).sum();
            let value = power.max(f64::from(f32::EPSILON)).ln() as f32;
            dst.copy_from_slice(&value.to_ne_bytes());
        }
    }
}

fn read(bytes: &[u8], index: usize) -> f32 {
    let i = index * 4;
    f32::from_ne_bytes([bytes[i], bytes[i + 1], bytes[i + 2], bytes[i + 3]])
}

/// 仅支持本地两个 ONNX 模型固定的 16 kHz 单声道配置。
#[pyfunction(signature = (raw, *, high_freq=0, subtract_mean=false))]
pub fn kaldi_fbank_f32<'py>(
    py: Python<'py>,
    raw: &[u8],
    high_freq: i32,
    subtract_mean: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    static CTC: OnceLock<Plan> = OnceLock::new();
    static SPEAKER: OnceLock<Plan> = OnceLock::new();
    let plan = match high_freq {
        -400 => CTC.get_or_init(|| Plan::new(7600.0)),
        0 => SPEAKER.get_or_init(|| Plan::new(8000.0)),
        _ => return Err(PyValueError::new_err("不支持的声学频率上限")),
    };
    if raw.len() % 4 != 0 || raw.len() / 4 < WINDOW {
        return Err(PyValueError::new_err("声学输入需要至少 400 个单声道样本"));
    }
    let frames = (raw.len() / 4 + STEP / 2) / STEP;
    PyBytes::new_with(py, frames * BINS * 4, |output| {
        crate::profile::detach(py, || {
            if (0..raw.len() / 4).any(|k| !read(raw, k).is_finite()) {
                return Err(PyValueError::new_err("声学输入包含非有限值"));
            }
            if let Some(pool) = crate::native_pool(frames >= 128)? {
                pool.install(|| {
                    output
                        .par_chunks_exact_mut(BINS * 4)
                        .enumerate()
                        .for_each(|(i, dst)| plan.frame(raw, i, dst))
                });
            } else {
                for (i, dst) in output.chunks_exact_mut(BINS * 4).enumerate() {
                    plan.frame(raw, i, dst);
                }
            }
            if subtract_mean {
                let mut sums = [0.0f64; BINS];
                for row in output.chunks_exact(BINS * 4) {
                    for (i, sum) in sums.iter_mut().enumerate() {
                        *sum += f64::from(read(row, i));
                    }
                }
                for (i, dst) in output.chunks_exact_mut(4).enumerate() {
                    let mean = (sums[i % BINS] / frames as f64) as f32;
                    dst.copy_from_slice(&(read(dst, 0) - mean).to_ne_bytes());
                }
            }
            Ok(())
        })
    })
}
