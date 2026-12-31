//! 对本地已归一化的小端 float32 向量进行批量点积和前 K 名筛选。

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;

const ROW: usize = 512 * 4;

fn decode(bytes: &[u8]) -> [f32; 512] {
    let mut row = [0.0; 512];
    for (v, data) in row.iter_mut().zip(bytes.chunks_exact(4)) {
        *v = f32::from_le_bytes([data[0], data[1], data[2], data[3]]);
    }
    row
}

#[pyfunction(signature = (query, data, limit, min_score=None, slots=None))]
pub fn embedding_topk(
    py: Python<'_>,
    query: &[u8],
    data: &[u8],
    limit: usize,
    min_score: Option<f64>,
    slots: Option<Vec<usize>>,
) -> PyResult<Vec<(usize, f32)>> {
    let size = data.len() / ROW;
    if data.len() % ROW != 0 || slots.as_ref().is_some_and(|s| s.iter().any(|&i| i >= size)) {
        return Err(PyValueError::new_err("向量长度或槽位无效"));
    }
    rank(
        py,
        query,
        slots.as_ref().map_or(size, Vec::len),
        limit,
        min_score,
        |i| {
            let start = slots.as_ref().map_or(i, |s| s[i]) * ROW;
            &data[start..start + ROW]
        },
    )
}

#[pyfunction(signature = (query, rows, limit, min_score=None))]
pub fn embedding_rows(
    py: Python<'_>,
    query: &[u8],
    rows: Vec<Bound<'_, PyBytes>>,
    limit: usize,
    min_score: Option<f64>,
) -> PyResult<Vec<(usize, f32)>> {
    let slices: Vec<_> = rows.iter().map(|r| r.as_bytes()).collect();
    if slices.iter().any(|r| r.len() != ROW) {
        return Err(PyValueError::new_err("向量长度不符合 512 维 float32 格式"));
    }
    rank(py, query, slices.len(), limit, min_score, |i| slices[i])
}

fn rank<'a>(
    py: Python<'_>,
    query: &[u8],
    size: usize,
    limit: usize,
    min_score: Option<f64>,
    row: impl Fn(usize) -> &'a [u8] + Sync,
) -> PyResult<Vec<(usize, f32)>> {
    if query.len() != ROW || min_score.is_some_and(|v| !v.is_finite()) {
        return Err(PyValueError::new_err("向量长度不符合 512 维 float32 格式"));
    }
    crate::profile::detach(py, || {
        let q = decode(query);
        let score_row = |index| {
            let bytes = row(index);
            // 独立累加通道允许编译器使用目标平台的 SIMD 指令，无需特定 CPU 扩展。
            let mut lanes = [0f32; 8];
            for j in (0..512).step_by(8) {
                for k in 0..8 {
                    let p = (j + k) * 4;
                    let v =
                        f32::from_le_bytes([bytes[p], bytes[p + 1], bytes[p + 2], bytes[p + 3]]);
                    lanes[k] += q[j + k] * v;
                }
            }
            let score: f32 = lanes.iter().sum();
            if !score.is_finite() {
                return Err(PyValueError::new_err("向量包含非有限值"));
            }
            Ok(score.clamp(-1.0, 1.0))
        };
        let scores: Vec<f32> = if let Some(pool) = crate::native_pool(size >= 1024)? {
            pool.install(|| {
                (0..size)
                    .into_par_iter()
                    .map(score_row)
                    .collect::<PyResult<_>>()
            })?
        } else {
            (0..size).map(score_row).collect::<PyResult<_>>()?
        };
        let mut results: Vec<_> = scores
            .into_iter()
            .enumerate()
            .filter(|(_, s)| min_score.is_none_or(|v| f64::from(*s) >= v))
            .collect();
        let order = |a: &(usize, f32), b: &(usize, f32)| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0));
        if results.len() > limit {
            results.select_nth_unstable_by(limit, order);
            results.truncate(limit);
        }
        results.sort_unstable_by(order);
        Ok(results)
    })
}
