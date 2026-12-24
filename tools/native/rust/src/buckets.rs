use crate::numeric_audio::{bucket_index, extract_f64_vec, finite_median_in_place};
use pyo3::prelude::*;
use std::collections::HashSet;

type AudioRow = (f64, f64, f64, f64, f64);
type MessageRow = (usize, usize, f64, f64, f64, Vec<String>);

// 按连续 float64 数组的八路归约顺序求和，避免均值的末位差异改变触发结果。
fn pairwise_sum(values: &[f64]) -> f64 {
    let n = values.len();
    if n < 8 {
        return values.iter().fold(-0.0, |sum, v| sum + v);
    }
    if n > 128 {
        let mid = n / 2 / 8 * 8;
        return pairwise_sum(&values[..mid]) + pairwise_sum(&values[mid..]);
    }
    let mut sums = [0.0; 8];
    sums.copy_from_slice(&values[..8]);
    let mut chunks = values[8..].chunks_exact(8);
    for group in chunks.by_ref() {
        for (sum, v) in sums.iter_mut().zip(group) {
            *sum += v;
        }
    }
    let [a, b, c, d, e, f, g, h] = sums;
    let total = ((a + b) + (c + d)) + ((e + f) + (g + h));
    chunks.remainder().iter().fold(total, |sum, v| sum + v)
}

#[pyfunction]
pub fn bucket_audio_features(
    py: Python<'_>,
    times: &Bound<'_, PyAny>,
    rms: &Bound<'_, PyAny>,
    duration: f64,
    width: f64,
    count: usize,
) -> PyResult<Option<Vec<Option<AudioRow>>>> {
    let times = extract_f64_vec(py, times)?;
    let rms = extract_f64_vec(py, rms)?;
    crate::profile::detach(py, move || {
        let mut groups = vec![(Vec::new(), 0.0, f64::NEG_INFINITY, 0usize); count];
        for (t, v) in times.into_iter().zip(rms) {
            if count == 0 || t < 0.0 || t >= duration {
                continue;
            }
            let (values, offset, peak, quiet) = &mut groups[bucket_index(t, width, count)?];
            // 非有限数与超过 NumPy 归约分块大小的桶交回原有统计路径。
            if !v.is_finite() || values.len() >= 8192 {
                return Ok(None);
            }
            if v > *peak {
                *peak = v;
                *offset = t;
            }
            *quiet += usize::from(v < 0.15);
            values.push(v);
        }
        Ok(Some(
            groups
                .into_iter()
                .map(|(mut values, offset, peak, quiet)| {
                    if values.is_empty() {
                        return None;
                    }
                    let len = values.len() as f64;
                    let mean = pairwise_sum(&values) / len;
                    let local = (peak - finite_median_in_place(&mut values)).max(0.0);
                    Some((mean, peak, offset, quiet as f64 / len, local))
                })
                .collect(),
        ))
    })
}

#[derive(Default)]
struct Messages {
    total: usize,
    users: HashSet<String>,
    texts: Vec<String>,
}

#[pyfunction]
pub fn bucket_danmaku_features(
    py: Python<'_>,
    rows: Vec<(f64, String, String)>,
    tokens: Vec<String>,
    duration: f64,
    width: f64,
    count: usize,
) -> PyResult<Vec<MessageRow>> {
    crate::profile::detach(py, move || {
        let matcher = crate::text_match::ACAutomaton::for_emotions(&tokens, rows.len());
        let mut groups: Vec<Messages> = (0..count).map(|_| Messages::default()).collect();
        for (t, user, text) in rows {
            if count == 0 || t < 0.0 || t >= duration {
                continue;
            }
            let group = &mut groups[bucket_index(t, width, count)?];
            group.total += 1;
            if !user.is_empty() {
                group.users.insert(user);
            }
            let clean = crate::text_stats::collapse_python_whitespace(&text);
            if !clean.is_empty() {
                group.texts.push(clean);
            }
        }
        Ok(groups
            .into_iter()
            .map(|group| {
                let (repeat, intensity, emotion, messages) =
                    crate::summarize_messages(&group.texts, &tokens, matcher.as_ref());
                (
                    group.total,
                    group.users.len(),
                    repeat,
                    intensity,
                    emotion,
                    messages,
                )
            })
            .collect())
    })
}
