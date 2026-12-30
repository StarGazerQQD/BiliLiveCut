//! 面向过程 2D 灰度帧亮度与 3×3 离散拉普拉斯清晰度方差单遍评分内核。
//!
//! 直接消费 FFmpeg `-pix_fmt gray -f rawvideo pipe:1` 裸帧字节流：
//! - 单遍缓存友好行扫描同时计算平均亮度（0~255）与 3×3 拉普拉斯方差（`[0,1,0; 1,-4,1; 0,1,0]`，
//!   边界采用与 OpenCV `BORDER_DEFAULT` 一致的 Reflect-101 镜像规则）。
//! - 内部行主循环完全无分支、无浮点中间矩阵分配，便于编译器生成 AVX2/NEON 整数向量指令。
//! - 批量帧评分仅在资源预算允许时使用私有线程池。

use crate::native_pool;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

#[inline]
fn reflect_101(index: isize, len: usize) -> usize {
    if len <= 1 {
        return 0;
    }
    if index < 0 {
        1
    } else if (index as usize) >= len {
        len - 2
    } else {
        index as usize
    }
}

/// 纯整数单遍计算单帧灰度图的 `(mean_brightness, laplacian_variance)`。
pub(crate) fn compute_grayscale_metrics(pixels: &[u8], width: usize, height: usize) -> (f64, f64) {
    let total = width * height;
    if total == 0 {
        return (128.0, 0.0);
    }

    let mut brightness_sum: u64 = 0;
    let mut lap_sum: i64 = 0;
    let mut lap_sq_sum: u128 = 0;

    for y in 0..height {
        let row = &pixels[y * width..(y + 1) * width];
        let y_top = reflect_101((y as isize) - 1, height);
        let y_bot = reflect_101((y as isize) + 1, height);
        let top = &pixels[y_top * width..(y_top + 1) * width];
        let bot = &pixels[y_bot * width..(y_bot + 1) * width];

        if width >= 3 {
            // 左边界像素 x = 0（x_left = 1）
            {
                let c = row[0] as i64;
                let lap =
                    (top[0] as i64) + (bot[0] as i64) + (row[1] as i64) + (row[1] as i64) - 4 * c;
                brightness_sum += c as u64;
                lap_sum += lap;
                lap_sq_sum += (lap * lap) as u128;
            }

            // 单点绝对值不超过 1020，4096 × 1020² < 2³²。块尾再拓宽累加。
            const BLOCK: usize = 4096;
            for first in (1..width - 1).step_by(BLOCK) {
                let mut bright = 0u32;
                let mut sum = 0i32;
                let mut squares = 0u32;
                for x in first..(first + BLOCK).min(width - 1) {
                    let c = i16::from(row[x]);
                    let lap = i16::from(top[x])
                        + i16::from(bot[x])
                        + i16::from(row[x - 1])
                        + i16::from(row[x + 1])
                        - 4 * c;
                    let lap = i32::from(lap);
                    bright += c as u32;
                    sum += lap;
                    squares += (lap * lap) as u32;
                }
                brightness_sum += u64::from(bright);
                lap_sum += i64::from(sum);
                lap_sq_sum += u128::from(squares);
            }

            // 右边界像素 x = width - 1（x_right = width - 2）
            {
                let last = width - 1;
                let c = row[last] as i64;
                let lap = (top[last] as i64)
                    + (bot[last] as i64)
                    + (row[last - 1] as i64)
                    + (row[last - 1] as i64)
                    - 4 * c;
                brightness_sum += c as u64;
                lap_sum += lap;
                lap_sq_sum += (lap * lap) as u128;
            }
        } else {
            for x in 0..width {
                let xl = reflect_101((x as isize) - 1, width);
                let xr = reflect_101((x as isize) + 1, width);
                let c = row[x] as i64;
                let lap =
                    (top[x] as i64) + (bot[x] as i64) + (row[xl] as i64) + (row[xr] as i64) - 4 * c;
                brightness_sum += c as u64;
                lap_sum += lap;
                lap_sq_sum += (lap * lap) as u128;
            }
        }
    }

    let n = total as f64;
    let brightness = (brightness_sum as f64) / n;
    let mean_lap = (lap_sum as f64) / n;
    let variance = ((lap_sq_sum as f64) / n - mean_lap * mean_lap).max(0.0);
    (brightness, variance)
}

/// 按帧计算颜色直方图距离、像素运动能量和白光或金色像素占比的突变。
#[pyfunction]
pub fn visual_deltas(py: Python<'_>, raw: &[u8]) -> PyResult<Vec<(f64, f64, f64)>> {
    const N: usize = 160 * 90;
    if raw.len() % (3 * N) != 0 {
        return Err(PyValueError::new_err("RGB 帧流不完整"));
    }
    crate::profile::detach(py, || {
        const STRIDE: usize = 3 * N;
        let measure = |i: usize| {
            let frame = &raw[i * STRIDE..(i + 1) * STRIDE];
            let mut bins = [0i32; 64];
            let mut light = 0i32;
            for px in frame.chunks_exact(3) {
                let (r, g, b) = (px[0], px[1], px[2]);
                bins[((r >> 6) * 16 + (g >> 6) * 4 + (b >> 6)) as usize] += 1;
                light +=
                    i32::from((r >= 215) & (g >= 155) & ((b <= 105) | ((b >= 210) & (g >= 210))));
            }
            // 在独立的连续字节循环中计算运动量，分块边界仍读取原序列的前一帧。
            let movement = if i == 0 {
                0
            } else {
                frame
                    .iter()
                    .zip(&raw[(i - 1) * STRIDE..i * STRIDE])
                    .map(|(a, b)| u64::from(a.abs_diff(*b)))
                    .sum::<u64>()
            };
            (bins, light, movement)
        };
        let frames = raw.len() / STRIDE;
        let stats: Vec<_> = if let Some(pool) = native_pool(raw.len() >= 256 * 1024)? {
            pool.install(|| (0..frames).into_par_iter().map(measure).collect())
        } else {
            (0..frames).map(measure).collect()
        };
        Ok(stats
            .windows(2)
            .map(|pair| {
                let distance: u32 = pair[0]
                    .0
                    .iter()
                    .zip(&pair[1].0)
                    .map(|(x, y)| x.abs_diff(*y))
                    .sum();
                (
                    distance as f64 / (2 * N) as f64,
                    pair[1].2 as f64 / (255 * STRIDE) as f64,
                    pair[1].1.abs_diff(pair[0].1) as f64 / N as f64,
                )
            })
            .collect())
    })
}

/// 单帧 8-bit 灰度裸图评分：返回 `(mean_brightness, laplacian_variance)`。
#[pyfunction]
pub fn grayscale_frame_metrics(
    py: Python<'_>,
    pixels: &[u8],
    width: usize,
    height: usize,
) -> PyResult<(f64, f64)> {
    if width == 0 || height == 0 {
        return Err(PyValueError::new_err("width 与 height 必须大于 0"));
    }
    let expected = width
        .checked_mul(height)
        .ok_or_else(|| PyValueError::new_err("图像尺寸溢出"))?;
    if pixels.len() != expected {
        return Err(PyValueError::new_err(format!(
            "灰度帧字节长度不匹配：期望 {expected}，实际 {}",
            pixels.len()
        )));
    }
    Ok(crate::profile::detach(py, || {
        compute_grayscale_metrics(pixels, width, height)
    }))
}

/// 批量连续 8-bit 灰度裸帧流评分：一次释放 GIL 产出全部帧的 `(mean_brightness, laplacian_variance)`。
#[pyfunction]
pub fn batch_grayscale_frame_metrics(
    py: Python<'_>,
    raw_stream: &[u8],
    width: usize,
    height: usize,
) -> PyResult<Vec<(f64, f64)>> {
    if width == 0 || height == 0 {
        return Err(PyValueError::new_err("width 与 height 必须大于 0"));
    }
    let frame_bytes = width
        .checked_mul(height)
        .ok_or_else(|| PyValueError::new_err("图像尺寸溢出"))?;
    if raw_stream.len() % frame_bytes != 0 {
        return Err(PyValueError::new_err(format!(
            "裸帧流总字节 {} 不是单帧大小 {} 的整数倍",
            raw_stream.len(),
            frame_bytes
        )));
    }
    if raw_stream.is_empty() {
        return Ok(Vec::new());
    }
    let frame_count = raw_stream.len() / frame_bytes;
    crate::profile::detach(py, || {
        let results =
            if let Some(pool) = native_pool(frame_count > 1 && raw_stream.len() >= 256 * 1024)? {
                pool.install(|| {
                    raw_stream
                        .par_chunks_exact(frame_bytes)
                        .map(|frame| compute_grayscale_metrics(frame, width, height))
                        .collect()
                })
            } else {
                raw_stream
                    .chunks_exact(frame_bytes)
                    .map(|frame| compute_grayscale_metrics(frame, width, height))
                    .collect()
            };
        Ok(results)
    })
}
