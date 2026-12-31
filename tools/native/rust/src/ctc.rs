use pyo3::buffer::PyUntypedBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

const MAX_FRAMES: usize = 45_000;
const MAX_WIDTH: usize = 4096;

/// 输入为连续的本机字节序 FP32 对数概率。仅访问可达状态，避免复制整段录音的发射矩阵。
#[pyfunction(signature = (raw, columns, tokens, view=None))]
pub fn ctc_path(
    py: Python<'_>,
    raw: &[u8],
    columns: usize,
    tokens: Vec<usize>,
    view: Option<&Bound<'_, PyAny>>,
) -> PyResult<Vec<usize>> {
    let raw = match view {
        Some(matrix) => matrix_bytes(raw, matrix, columns)?,
        None => raw,
    };
    if !(4..=4096).contains(&columns)
        || raw.len() % (columns * 4) != 0
        || raw.len() / (columns * 4) > MAX_FRAMES
        || tokens.iter().any(|&id| id < 3 || id >= columns)
    {
        return Err(PyValueError::new_err("CTC 矩阵或标签无效"));
    }
    crate::profile::detach(py, || decode(raw, columns, &tokens))
}

fn matrix_bytes<'a>(
    raw: &'a [u8],
    matrix: &Bound<'_, PyAny>,
    columns: usize,
) -> PyResult<&'a [u8]> {
    let buffer = PyUntypedBuffer::get(matrix)?;
    let invalid = || PyValueError::new_err("CTC 需要不可变字节块中的连续本机 FP32 矩阵");
    if !buffer.readonly()
        || !buffer.is_c_contiguous()
        || !matches!(buffer.format().to_bytes(), b"f" | b"@f" | b"=f")
        || buffer.item_size() != 4
        || buffer.dimensions() != 2
        || buffer.shape()[1] != columns
        || buffer.shape()[0]
            .checked_mul(columns)
            .and_then(|n| n.checked_mul(4))
            != Some(buffer.len_bytes())
    {
        return Err(invalid());
    }
    // 仅用视图指针核验偏移。实际借用原始 bytes 的切片，脱离 GIL 后不访问导出器内存。
    let offset = (buffer.buf_ptr() as usize)
        .checked_sub(raw.as_ptr() as usize)
        .ok_or_else(invalid)?;
    raw.get(offset..)
        .and_then(|tail| tail.get(..buffer.len_bytes()))
        .ok_or_else(invalid)
}

fn score(row: &[u8], col: usize) -> f32 {
    let i = col * 4;
    f32::from_ne_bytes([row[i], row[i + 1], row[i + 2], row[i + 3]])
}

fn decode(raw: &[u8], columns: usize, tokens: &[usize]) -> PyResult<Vec<usize>> {
    let stride = columns * 4;
    let frames = raw.len() / stride;
    if tokens.is_empty()
        || tokens.len() > frames
        || frames < tokens.len() + tokens.windows(2).filter(|p| p[0] == p[1]).count()
    {
        return Ok(Vec::new());
    }
    let count = tokens.len() * 2 + 1;
    let mut labels = vec![0; count];
    for (i, &token) in tokens.iter().enumerate() {
        labels[2 * i + 1] = token;
    }
    let mut scores = vec![f32::NEG_INFINITY; count + 2];
    scores[2] = 0.0;
    let mut moves = Vec::<u8>::with_capacity(16 * frames);
    let mut offsets = Vec::with_capacity(frames);
    let (mut left, mut right) = (0, 1);
    for row in raw.chunks_exact(stride) {
        right = count.min(right + 2);
        if right - left > MAX_WIDTH {
            return Ok(Vec::new());
        }
        let mut peak = f32::NEG_INFINITY;
        let begin = moves.len();
        offsets.push((begin, left));
        moves.resize(begin + right - left, 0);
        // 原地逆序递推，平局时按停留、前进一格、跨空白的顺序选取。
        for state in (left..right).rev() {
            let label = labels[state];
            let mut best = scores[state + 2];
            let mut step = 0;
            if scores[state + 1] > best {
                best = scores[state + 1];
                step = 1;
            }
            if state >= 2 && label != 0 && label != labels[state - 2] && scores[state] > best {
                best = scores[state];
                step = 2;
            }
            let emission = score(row, label);
            if !emission.is_finite() {
                return Err(PyValueError::new_err("CTC 对数概率非有限数"));
            }
            let value = best + emission;
            moves[begin + state - left] = step;
            scores[state + 2] = value;
            peak = peak.max(value);
        }
        if !peak.is_finite() {
            return Ok(Vec::new());
        }
        let (mut start, mut end) = (right, 0);
        for state in left..right {
            let entry = &mut scores[state + 2];
            *entry -= peak;
            if *entry < -40.0 {
                *entry = f32::NEG_INFINITY;
            } else {
                start = start.min(state);
                end = state + 1;
            }
        }
        (left, right) = (start, end);
    }
    let mut state = count - 2 + usize::from(scores[count + 1] > scores[count]);
    if !(left..right).contains(&state) || !scores[state + 2].is_finite() {
        return Ok(Vec::new());
    }
    let mut spans = vec![(frames, 0); tokens.len()];
    for (frame, (begin, first)) in offsets.into_iter().enumerate().rev() {
        if state % 2 == 1 {
            let span = &mut spans[state / 2];
            span.0 = frame;
            span.1 = span.1.max(frame + 1);
        }
        state -= usize::from(moves[begin + state - first]);
    }
    let mut total = 0.0;
    for (&(start, end), &label) in spans.iter().zip(tokens) {
        let best = (start..end)
            .map(|t| score(&raw[t * stride..], label))
            .fold(f32::NEG_INFINITY, f32::max);
        if f64::from(best) < 0.01_f64.ln() {
            return Ok(Vec::new());
        }
        total += f64::from(best);
    }
    if total / (tokens.len() as f64) < 0.15_f64.ln() {
        return Ok(Vec::new());
    }
    // 起止帧交错返回，长片无需跨语言创建数千个受垃圾回收跟踪的元组。
    Ok(spans.into_iter().flat_map(|(a, b)| [a, b]).collect())
}
