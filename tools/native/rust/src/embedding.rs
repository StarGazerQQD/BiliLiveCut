//! 对本地已归一化的小端 float32 向量进行批量点积和前 K 名筛选。

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

const ROW: usize = 512 * 4;

fn decode(bytes: &[u8]) -> [f32; 512] {
    let mut row = [0.0; 512];
    for (v, data) in row.iter_mut().zip(bytes.chunks_exact(4)) {
        *v = f32::from_le_bytes([data[0], data[1], data[2], data[3]]);
    }
    row
}

#[pyfunction]
pub fn embedding_topk(
    py: Python<'_>,
    query: &[u8],
    data: &[u8],
    limit: usize,
) -> PyResult<Vec<(usize, f32)>> {
    if query.len() != ROW || data.len() % ROW != 0 {
        return Err(PyValueError::new_err("向量长度不符合 512 维 float32 格式"));
    }
    crate::profile::detach(py, || {
        let q = decode(query);
        let mut results = Vec::with_capacity(data.len() / ROW);
        for (index, bytes) in data.chunks_exact(ROW).enumerate() {
            let r = decode(bytes);
            // 独立累加通道允许编译器使用目标平台的 SIMD 指令，无需特定 CPU 扩展。
            let mut lanes = [0f32; 8];
            for j in (0..512).step_by(8) {
                for k in 0..8 {
                    lanes[k] += q[j + k] * r[j + k];
                }
            }
            let score: f32 = lanes.iter().sum();
            if !score.is_finite() {
                return Err(PyValueError::new_err("向量包含非有限值"));
            }
            results.push((index, score.clamp(-1.0, 1.0)));
        }
        let order = |a: &(usize, f32), b: &(usize, f32)| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0));
        if results.len() > limit {
            results.select_nth_unstable_by(limit, order);
            results.truncate(limit);
        }
        results.sort_unstable_by(order);
        Ok(results)
    })
}
