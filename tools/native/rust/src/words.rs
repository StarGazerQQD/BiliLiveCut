use crate::text_stats::is_python_whitespace;
use pyo3::exceptions::{PyUnicodeEncodeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyString;

/// 词位置使用原始序号，另存按起点排序的索引和前缀最远终点。
#[pyclass(frozen)]
pub struct WordTimelineIndex {
    spans: Vec<(f64, f64)>,
    order: Vec<usize>,
    ends: Vec<f64>,
    compact: String,
    offsets: Vec<usize>,
}

impl WordTimelineIndex {
    fn contained(&self, left: f64, right: f64, include_right: bool) -> Vec<usize> {
        let lo = self.order.partition_point(|&i| self.spans[i].0 < left);
        let hi = self.order.partition_point(|&i| {
            self.spans[i].0 < right || (include_right && self.spans[i].0 == right)
        });
        let mut found: Vec<_> = self.order[lo.min(hi)..hi]
            .iter()
            .copied()
            .filter(|&i| self.spans[i].1 <= right)
            .collect();
        found.sort_unstable();
        found
    }

    fn overlapping(&self, left: f64, right: f64) -> Vec<usize> {
        let lo = self.ends.partition_point(|&end| end < left);
        let hi = self.order.partition_point(|&i| self.spans[i].0 < right);
        let mut found: Vec<_> = self.order[lo.min(hi)..hi]
            .iter()
            .copied()
            .filter(|&i| {
                let (start, end) = self.spans[i];
                end > left || (start == end && start >= left)
            })
            .collect();
        found.sort_unstable();
        found
    }
}

#[pymethods]
impl WordTimelineIndex {
    #[new]
    fn new(py: Python<'_>, entries: Vec<(String, f64, f64)>) -> PyResult<Self> {
        crate::profile::detach(py, move || {
            let mut spans = Vec::with_capacity(entries.len());
            let mut offsets = Vec::with_capacity(entries.len() + 1);
            let mut compact = String::new();
            offsets.push(0);
            for (text, start, end) in entries {
                if !start.is_finite() || !end.is_finite() || end < start {
                    return Err(PyValueError::new_err("词时间范围无效"));
                }
                spans.push((start, end));
                compact.extend(text.chars().filter(|&c| !is_python_whitespace(c)));
                offsets.push(compact.len());
            }
            let mut order: Vec<usize> = (0..spans.len()).collect();
            order.sort_by(|&a, &b| spans[a].0.total_cmp(&spans[b].0));
            let mut furthest = f64::NEG_INFINITY;
            let ends = order
                .iter()
                .map(|&i| {
                    furthest = furthest.max(spans[i].1);
                    furthest
                })
                .collect();
            Ok(Self {
                spans,
                order,
                ends,
                compact,
                offsets,
            })
        })
    }

    fn overlap(&self, py: Python<'_>, left: f64, right: f64) -> Vec<usize> {
        crate::profile::detach(py, || self.overlapping(left, right))
    }

    /// 完整句已由词证据覆盖时，无须跨语言重新创建整句词对象。
    fn uncovered(
        &self,
        py: Python<'_>,
        left: f64,
        right: f64,
        text: &Bound<'_, PyString>,
    ) -> PyResult<Option<Vec<usize>>> {
        let text = match text.to_str() {
            Ok(value) => value,
            // 原生索引中的词都能编码为 UTF-8，孤立代理码点不可能被它们覆盖。
            Err(err) if err.is_instance_of::<PyUnicodeEncodeError>(py) => {
                return Ok(Some(self.overlap(py, left, right)))
            }
            Err(err) => return Err(err),
        };
        Ok(crate::profile::detach(py, || {
            let found = self.overlapping(left, right);
            let chars = found
                .iter()
                .flat_map(|&i| self.compact[self.offsets[i]..self.offsets[i + 1]].chars());
            (!chars.eq(text.chars().filter(|&c| !is_python_whitespace(c)))).then_some(found)
        }))
    }

    fn whole_words(&self, py: Python<'_>, left: f64, right: f64) -> Vec<usize> {
        crate::profile::detach(py, || self.contained(left, right, false))
    }

    fn contained_many(&self, py: Python<'_>, ranges: Vec<(f64, f64)>) -> Vec<Vec<usize>> {
        crate::profile::detach(py, move || {
            ranges
                .into_iter()
                .map(|(left, right)| self.contained(left, right, true))
                .collect()
        })
    }
}

/// 比较忽略空白后的字符流，仅传回各句末尾的词下标，不重建时间戳对象。
#[pyfunction]
pub fn nano_word_ends(
    py: Python<'_>,
    phrases: Vec<String>,
    words: Vec<String>,
) -> Option<Vec<usize>> {
    crate::profile::detach(py, move || {
        if phrases.is_empty() {
            return None;
        }
        let mut text = phrases
            .iter()
            .flat_map(|s| s.chars())
            .filter(|&c| !is_python_whitespace(c));
        let mut ends = Vec::with_capacity(phrases.len());
        let mut boundaries = phrases
            .iter()
            .map(|s| s.chars().filter(|&c| !is_python_whitespace(c)).count());
        let mut boundary = boundaries.next()?;
        let mut offset = 0;
        for (i, word) in words.iter().enumerate() {
            while offset >= boundary && ends.len() + 1 < phrases.len() {
                ends.push(i);
                boundary += boundaries.next()?;
            }
            for c in word.chars().filter(|&c| !is_python_whitespace(c)) {
                if text.next() != Some(c) {
                    return None;
                }
                offset += 1;
            }
        }
        if text.next().is_some() {
            return None;
        }
        ends.resize(phrases.len(), words.len());
        Some(ends)
    })
}

#[pyfunction]
pub fn join_word_tokens(py: Python<'_>, tokens: Vec<String>) -> String {
    crate::profile::detach(py, move || {
        let mut result = String::new();
        let mut collapsing = false;
        for token in tokens.iter().filter(|t| !t.is_empty()) {
            if result
                .as_bytes()
                .last()
                .is_some_and(u8::is_ascii_alphanumeric)
                && token.as_bytes()[0].is_ascii_alphanumeric()
            {
                result.push(' ');
            }
            for c in token.chars() {
                if matches!(c, '\t' | '\r' | '\x0c' | '\x0b') {
                    if !collapsing {
                        result.push(' ');
                    }
                    collapsing = true;
                } else {
                    result.push(c);
                    collapsing = false;
                }
            }
        }
        result.trim_matches(is_python_whitespace).to_owned()
    })
}
