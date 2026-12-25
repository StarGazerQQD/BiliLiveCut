use pyo3::prelude::*;
use std::collections::VecDeque;

/// 按标注原序广度优先增广，保留多个最优解时的具体配对。
#[pyfunction]
pub fn match_intervals(
    py: Python<'_>,
    predictions: Vec<(f64, f64)>,
    truth: Vec<(f64, f64)>,
    threshold: f64,
) -> Vec<(usize, usize)> {
    crate::profile::detach(py, move || {
        let mut matched = vec![None; truth.len()];
        let mut seen = vec![None; predictions.len()];
        let mut parents = vec![None; predictions.len()];
        let mut edges: Vec<Vec<usize>> = Vec::with_capacity(predictions.len());
        let mut queue = VecDeque::new();
        for (start, &(left, right)) in predictions.iter().enumerate() {
            edges.push(
                truth
                    .iter()
                    .enumerate()
                    .filter_map(|(i, &(a, b))| {
                        let overlap = (right.min(b) - left.max(a)).max(0.0);
                        (overlap / (right.max(b) - left.min(a)) >= threshold).then_some(i)
                    })
                    .collect(),
            );
            queue.clear();
            queue.push_back(start);
            seen[start] = Some(start);
            'search: while let Some(p) = queue.pop_front() {
                for &r in &edges[p] {
                    if let Some(prev) = matched[r] {
                        if seen[prev] != Some(start) {
                            seen[prev] = Some(start);
                            parents[prev] = Some((p, r));
                            queue.push_back(prev);
                        }
                    } else {
                        let mut pair = Some((p, r));
                        while let Some((i, j)) = pair {
                            matched[j] = Some(i);
                            pair = parents[i];
                        }
                        break 'search;
                    }
                }
            }
        }
        let mut pairs: Vec<_> = matched
            .into_iter()
            .enumerate()
            .filter_map(|(j, p)| p.map(|i| (i, j)))
            .collect();
        pairs.sort_unstable();
        pairs
    })
}
