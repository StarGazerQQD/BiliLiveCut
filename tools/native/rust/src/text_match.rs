//! 面向过程 Aho-Corasick 多模式匹配（紧凑平铺 DFA）、字符 Bigram、余弦相似度与弹幕情绪统计核。
//!
//! 完整替代原 `tools/native/c/_c_speedups.c`，保留内嵌 NUL、孤立代理码点（surrogatepass）、
//! 重复模式输出顺序、字典快照防并发改动与极值缩放余弦精度。

use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFloat, PyInt, PyList, PyString};
use std::borrow::Cow;
use std::collections::{HashMap, VecDeque};

/// 超过该状态数时自动回退为紧凑排序边二分转移，避免极端大词表预展开 256 宽表占用过多内存。
const DENSE_DFA_MAX_STATES: usize = 2048;

struct PatternPayload {
    bytes: Vec<u8>,
    valid_utf8: bool,
}

impl PatternPayload {
    fn to_pystring<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyString>> {
        if self.valid_utf8 {
            // SAFETY-FREE: valid_utf8 仅在 std::str::from_utf8 校验通过时置为 true。
            let s = std::str::from_utf8(&self.bytes)
                .map_err(|err| PyValueError::new_err(err.to_string()))?;
            Ok(PyString::new(py, s))
        } else {
            let raw = PyBytes::new(py, &self.bytes);
            Ok(raw
                .call_method1("decode", ("utf-8", "surrogatepass"))?
                .extract::<Bound<'py, PyString>>()?)
        }
    }
}

struct TrieBuildNode {
    edges: Vec<(u8, u32)>,
    fail: u32,
    outputs: Vec<u32>,
}

impl TrieBuildNode {
    fn new() -> Self {
        Self {
            edges: Vec::new(),
            fail: 0,
            outputs: Vec::new(),
        }
    }

    #[inline]
    fn find_child(&self, byte: u8) -> Option<u32> {
        self.edges
            .binary_search_by_key(&byte, |&(b, _)| b)
            .ok()
            .map(|idx| self.edges[idx].1)
    }

    #[inline]
    fn get_or_insert_child(&mut self, byte: u8, next_id: u32) -> (u32, bool) {
        match self.edges.binary_search_by_key(&byte, |&(b, _)| b) {
            Ok(idx) => (self.edges[idx].1, false),
            Err(idx) => {
                self.edges.insert(idx, (byte, next_id));
                (next_id, true)
            }
        }
    }
}

/// 平铺 SoA Aho-Corasick 自动机，内部不持有任何 PyObject 引用（天然无 GC 循环引用）。
#[pyclass(module = "app.accelerators._rust_speedups")]
pub struct ACAutomaton {
    patterns: Vec<PatternPayload>,
    root_next: [u32; 256],
    /// 小中型词表（<= 2048 状态）直接查平铺 `state * 256 + byte` 无分支转移表。
    dense_goto: Vec<u32>,
    /// 超大词表回退使用的紧凑边表与失败指针。
    sparse_edges: Vec<(u8, u32)>,
    sparse_edge_ranges: Vec<(u32, u32)>,
    fail: Vec<u32>,
    flat_outputs: Vec<u32>,
    output_ranges: Vec<(u32, u32)>,
}

impl ACAutomaton {
    pub(crate) fn for_emotions(tokens: &[String], rows: usize) -> Option<Self> {
        // 空模式在 contains 中恒匹配，不能按自动机的空模式忽略规则处理。
        if rows < 128 || tokens.len() < 4 || tokens.iter().any(String::is_empty) {
            return None;
        }
        Some(Self::from_raw_patterns(
            tokens
                .iter()
                .map(|s| (s.as_bytes().to_vec(), true))
                .collect(),
        ))
    }

    fn from_raw_patterns(raw_patterns: Vec<(Vec<u8>, bool)>) -> Self {
        let mut nodes = vec![TrieBuildNode::new()];
        let mut patterns = Vec::with_capacity(raw_patterns.len());

        for (bytes, valid_utf8) in raw_patterns {
            if bytes.is_empty() {
                continue;
            }
            let pat_id = patterns.len() as u32;
            patterns.push(PatternPayload { bytes, valid_utf8 });
            let mut state = 0usize;
            for &b in &patterns[pat_id as usize].bytes {
                let candidate_id = nodes.len() as u32;
                let (next_state, inserted) = nodes[state].get_or_insert_child(b, candidate_id);
                if inserted {
                    nodes.push(TrieBuildNode::new());
                }
                state = next_state as usize;
            }
            nodes[state].outputs.push(pat_id);
        }

        let num_states = nodes.len();
        let mut root_next = [0u32; 256];
        let mut queue = VecDeque::new();
        for &(b, child) in &nodes[0].edges {
            root_next[b as usize] = child;
            queue.push_back(child);
        }

        let use_dense = num_states <= DENSE_DFA_MAX_STATES;
        let mut dense_goto = if use_dense {
            let mut table = vec![0u32; num_states * 256];
            table[..256].copy_from_slice(&root_next);
            table
        } else {
            Vec::new()
        };

        while let Some(r) = queue.pop_front() {
            let r_idx = r as usize;
            let r_fail = nodes[r_idx].fail as usize;
            if use_dense {
                let (src_start, dst_start) = (r_fail * 256, r_idx * 256);
                dense_goto.copy_within(src_start..src_start + 256, dst_start);
            }
            let edges_snapshot = nodes[r_idx].edges.clone();
            for (b, child) in edges_snapshot {
                queue.push_back(child);
                let target = if use_dense {
                    dense_goto[r_fail * 256 + (b as usize)]
                } else {
                    let mut f = r_fail;
                    loop {
                        if f == 0 {
                            break root_next[b as usize];
                        }
                        if let Some(found) = nodes[f].find_child(b) {
                            break found;
                        }
                        f = nodes[f].fail as usize;
                    }
                };
                let child_idx = child as usize;
                nodes[child_idx].fail = target;
                if use_dense {
                    dense_goto[r_idx * 256 + (b as usize)] = child;
                }
                if !nodes[target as usize].outputs.is_empty() {
                    let inherited = nodes[target as usize].outputs.clone();
                    nodes[child_idx].outputs.extend_from_slice(&inherited);
                }
            }
        }

        let mut flat_outputs = Vec::new();
        let mut output_ranges = Vec::with_capacity(num_states);
        for node in &nodes {
            let start = flat_outputs.len() as u32;
            flat_outputs.extend_from_slice(&node.outputs);
            let end = flat_outputs.len() as u32;
            output_ranges.push((start, end));
        }

        let (sparse_edges, sparse_edge_ranges, fail) = if use_dense {
            (Vec::new(), Vec::new(), Vec::new())
        } else {
            let mut flat_edges = Vec::new();
            let mut edge_ranges = Vec::with_capacity(num_states);
            let mut fails = Vec::with_capacity(num_states);
            for node in &nodes {
                let start = flat_edges.len() as u32;
                flat_edges.extend_from_slice(&node.edges);
                let end = flat_edges.len() as u32;
                edge_ranges.push((start, end));
                fails.push(node.fail);
            }
            (flat_edges, edge_ranges, fails)
        };

        Self {
            patterns,
            root_next,
            dense_goto,
            sparse_edges,
            sparse_edge_ranges,
            fail,
            flat_outputs,
            output_ranges,
        }
    }

    #[inline]
    fn sparse_step(&self, mut state: usize, byte: u8) -> usize {
        loop {
            if state == 0 {
                return self.root_next[byte as usize] as usize;
            }
            let (start, end) = self.sparse_edge_ranges[state];
            let slice = &self.sparse_edges[start as usize..end as usize];
            if let Ok(idx) = slice.binary_search_by_key(&byte, |&(b, _)| b) {
                return slice[idx].1 as usize;
            }
            state = self.fail[state] as usize;
        }
    }

    pub(crate) fn has_match_bytes(&self, haystack: &[u8]) -> bool {
        if self.patterns.is_empty() || haystack.is_empty() {
            return false;
        }
        let mut state = 0usize;
        if !self.dense_goto.is_empty() {
            let mut i = 0usize;
            let len = haystack.len();
            while i < len {
                if state == 0 {
                    while i < len && self.root_next[haystack[i] as usize] == 0 {
                        i += 1;
                    }
                    if i >= len {
                        break;
                    }
                }
                state = self.dense_goto[(state << 8) | (haystack[i] as usize)] as usize;
                let (start, end) = self.output_ranges[state];
                if start < end {
                    return true;
                }
                i += 1;
            }
        } else {
            for &b in haystack {
                state = self.sparse_step(state, b);
                let (start, end) = self.output_ranges[state];
                if start < end {
                    return true;
                }
            }
        }
        false
    }

    pub(crate) fn matches<'a>(&'a self, haystack: &'a [u8]) -> impl Iterator<Item = usize> + 'a {
        let mut state = 0;
        haystack.iter().flat_map(move |&byte| {
            state = if self.dense_goto.is_empty() {
                self.sparse_step(state, byte)
            } else {
                self.dense_goto[(state << 8) | byte as usize] as usize
            };
            let (first, last) = self.output_ranges[state];
            self.flat_outputs[first as usize..last as usize]
                .iter()
                .map(|&id| id as usize)
        })
    }

    fn search_into_pylist<'py>(&self, py: Python<'py>, haystack: &[u8]) -> PyResult<Py<PyList>> {
        let out = PyList::empty(py);
        if self.patterns.is_empty() || haystack.is_empty() {
            return Ok(out.unbind());
        }
        if haystack.len() >= 4096 {
            // 迭代器保留自动机状态和当前后缀位置，避免额外保存全部命中编号。
            const BATCH: usize = 8192;
            let mut matches = self.matches(haystack);
            let mut ids = Vec::new();
            loop {
                ids.clear();
                crate::profile::detach(py, || ids.extend(matches.by_ref().take(BATCH)));
                for &id in &ids {
                    out.append(self.patterns[id].to_pystring(py)?)?;
                }
                if ids.len() < BATCH {
                    break;
                }
            }
            return Ok(out.unbind());
        }
        let mut state = 0usize;
        if !self.dense_goto.is_empty() {
            let mut i = 0usize;
            let len = haystack.len();
            while i < len {
                if state == 0 {
                    while i < len && self.root_next[haystack[i] as usize] == 0 {
                        i += 1;
                    }
                    if i >= len {
                        break;
                    }
                }
                state = self.dense_goto[(state << 8) | (haystack[i] as usize)] as usize;
                let (start, end) = self.output_ranges[state];
                for &pat_id in &self.flat_outputs[start as usize..end as usize] {
                    out.append(self.patterns[pat_id as usize].to_pystring(py)?)?;
                }
                i += 1;
            }
        } else {
            for &b in haystack {
                state = self.sparse_step(state, b);
                let (start, end) = self.output_ranges[state];
                for &pat_id in &self.flat_outputs[start as usize..end as usize] {
                    out.append(self.patterns[pat_id as usize].to_pystring(py)?)?;
                }
            }
        }
        Ok(out.unbind())
    }
}

/// 提取 Python `str` 的 UTF-8 字节；孤立代理码点使用 `surrogatepass` 编码无损保留。
pub(crate) fn pystring_utf8_bytes<'a>(
    s: &'a Bound<'a, PyString>,
) -> PyResult<(Cow<'a, [u8]>, bool)> {
    match s.to_str() {
        Ok(valid) => Ok((Cow::Borrowed(valid.as_bytes()), true)),
        Err(_) => {
            let encoded = s
                .call_method1("encode", ("utf-8", "surrogatepass"))?
                .extract::<Bound<'a, PyBytes>>()?;
            Ok((Cow::Owned(encoded.as_bytes().to_vec()), false))
        }
    }
}

fn as_text<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyString>> {
    if let Ok(s) = value.extract::<Bound<'py, PyString>>() {
        return Ok(s);
    }
    let bytes = value
        .extract::<Bound<'py, PyBytes>>()
        .map_err(|_| PyTypeError::new_err("expected str or bytes"))?;
    Ok(bytes
        .call_method1("decode", ("utf-8", "strict"))?
        .extract()?)
}

/// 按首次命中顺序返回不同词项的编号，避免为高频重复命中创建 Python 字符串。
#[pyfunction]
pub fn unique_keyword_ids(
    py: Python<'_>,
    matcher: &ACAutomaton,
    text: &Bound<'_, PyString>,
) -> PyResult<Vec<usize>> {
    let (bytes, _) = pystring_utf8_bytes(text)?;
    Ok(crate::profile::detach(py, || {
        let mut seen = vec![false; matcher.patterns.len()];
        let mut ids = Vec::new();
        for id in matcher.matches(&bytes) {
            if !seen[id] {
                ids.push(id);
                seen[id] = true;
                if ids.len() == seen.len() {
                    break;
                }
            }
        }
        ids
    }))
}

/// 每轮只执行当前能命中的最优先规则，随后只在后续规则中重新匹配，保留级联语义。
#[pyfunction]
pub fn apply_ordered_aliases(
    py: Python<'_>,
    matcher: &ACAutomaton,
    source: &str,
    replacements: Vec<String>,
) -> Option<(String, Vec<usize>)> {
    // 大幅扩写时由原正则从头处理，避免将中间结果逐轮复制和扩容。
    const MAX_BYTES: usize = 4 * 1024 * 1024;
    if source.len() > MAX_BYTES || replacements.len() != matcher.patterns.len() {
        return None;
    }
    crate::profile::detach(py, move || {
        let mut text = String::new();
        text.try_reserve_exact(source.len()).ok()?;
        text.push_str(source);
        let mut folded = String::new();
        let mut applied = Vec::new();
        let mut cursor = 0;
        while cursor < matcher.patterns.len() {
            // 这四个码点在 Python IGNORECASE 中可匹配 ASCII，但 UTF-8 字节长度不同。
            if text.contains(['İ', 'ı', 'ſ', 'K']) {
                return None;
            }
            folded.clear();
            folded.try_reserve_exact(text.len()).ok()?;
            folded.push_str(&text);
            folded.make_ascii_lowercase();
            let Some(id) = matcher
                .matches(folded.as_bytes())
                .filter(|&id| id >= cursor)
                .min()
            else {
                break;
            };
            cursor = id + 1;
            let pattern = std::str::from_utf8(&matcher.patterns[id].bytes).ok()?;
            let mut size = text.len();
            if replacements[id].len() > pattern.len() {
                let growth = replacements[id].len() - pattern.len();
                size = size.checked_add(growth.checked_mul(folded.matches(pattern).count())?)?;
                if size > MAX_BYTES {
                    return None;
                }
            }
            let mut rewritten = String::new();
            rewritten.try_reserve_exact(size).ok()?;
            let mut start = 0;
            for (index, _) in folded.match_indices(pattern) {
                rewritten.push_str(&text[start..index]);
                rewritten.push_str(&replacements[id]);
                start = index + pattern.len();
            }
            rewritten.push_str(&text[start..]);
            if rewritten != text {
                applied.push(id);
                text = rewritten;
            }
        }
        Some((text, applied))
    })
}

#[pyfunction]
pub fn fast_ahocorasick_build(patterns: &Bound<'_, PyAny>) -> PyResult<ACAutomaton> {
    let mut raw = Vec::new();
    for item in patterns.try_iter()? {
        let s = as_text(&item?)?;
        let (bytes, valid) = pystring_utf8_bytes(&s)?;
        if !bytes.is_empty() {
            raw.push((bytes.into_owned(), valid));
        }
    }
    Ok(crate::profile::detach(patterns.py(), move || {
        ACAutomaton::from_raw_patterns(raw)
    }))
}

#[pyfunction]
pub fn fast_ahocorasick_search(
    py: Python<'_>,
    automaton: &Bound<'_, PyAny>,
    text: &Bound<'_, PyAny>,
) -> PyResult<Py<PyList>> {
    let am_cell = automaton
        .extract::<Bound<'_, ACAutomaton>>()
        .map_err(|_| PyTypeError::new_err("first arg must be an ACAutomaton"))?;
    let am = am_cell.borrow();
    let s = as_text(text)?;
    let (bytes, _) = pystring_utf8_bytes(&s)?;
    am.search_into_pylist(py, &bytes)
}

#[pyfunction]
pub fn fast_aho_has_match(automaton: &Bound<'_, PyAny>, text: &Bound<'_, PyAny>) -> PyResult<bool> {
    let am_cell = automaton
        .extract::<Bound<'_, ACAutomaton>>()
        .map_err(|_| PyTypeError::new_err("first arg must be ACAutomaton"))?;
    let am = am_cell.borrow();
    let s = as_text(text)?;
    let (bytes, _) = pystring_utf8_bytes(&s)?;
    let matcher: &ACAutomaton = &am;
    Ok(if bytes.len() >= 4096 {
        crate::profile::detach(text.py(), || matcher.has_match_bytes(&bytes))
    } else {
        matcher.has_match_bytes(&bytes)
    })
}

#[pyfunction]
pub fn fast_match_keywords(
    py: Python<'_>,
    text: &Bound<'_, PyAny>,
    patterns: &Bound<'_, PyAny>,
) -> PyResult<Py<PyList>> {
    let s = as_text(text)?;
    let (haystack, _) = pystring_utf8_bytes(&s)?;
    if haystack.is_empty() {
        return Ok(PyList::empty(py).unbind());
    }
    fast_ahocorasick_build(patterns)?.search_into_pylist(py, &haystack)
}

#[pyfunction]
pub fn fast_meme_count(texts: &Bound<'_, PyAny>, memes: &Bound<'_, PyAny>) -> PyResult<usize> {
    let am = fast_ahocorasick_build(memes)?;
    if am.patterns.is_empty() {
        return Ok(0);
    }
    let mut count = 0usize;
    let mut batch = Vec::with_capacity(512);
    for item in texts.try_iter()? {
        let s = as_text(&item?)?;
        let (bytes, _) = pystring_utf8_bytes(&s)?;
        batch.push(bytes.into_owned());
        if batch.len() == 512 {
            count += crate::profile::detach(texts.py(), || {
                batch.drain(..).filter(|b| am.has_match_bytes(b)).count()
            });
        }
    }
    Ok(count + batch.iter().filter(|b| am.has_match_bytes(b)).count())
}

#[pyfunction]
pub fn danmaku_sentiment_statistics(
    py: Python<'_>,
    texts: &Bound<'_, PyAny>,
    automaton: &Bound<'_, PyAny>,
) -> PyResult<(usize, usize, usize)> {
    let am_cell = automaton
        .extract::<Bound<'_, ACAutomaton>>()
        .map_err(|_| PyTypeError::new_err("expected an ACAutomaton"))?;
    let am = am_cell.borrow();

    // 快照所有元素引用，防止字符串子类 __hash__/__eq__ 回调期间篡改原列表。
    let snapshot = texts.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    // 不可变内置字符串可直接借用缓冲区。子类仍需尊重 Python 的哈希与比较回调。
    let plain: Option<Vec<&str>> = snapshot
        .iter()
        .map(|s| s.cast_exact::<PyString>().ok()?.to_str().ok())
        .collect();
    if let Some(plain) = plain {
        let matcher: &ACAutomaton = &am;
        return Ok(crate::profile::detach(py, move || {
            let mut counts = HashMap::<&str, usize>::new();
            for text in plain {
                *counts.entry(text).or_default() += 1;
            }
            let (mut peak, mut exclamations, mut hits) = (0, 0, 0);
            for (text, count) in counts {
                peak = peak.max(count);
                if text.contains('!') || text.contains('！') {
                    exclamations += count;
                }
                if matcher.has_match_bytes(text.as_bytes()) {
                    hits += count;
                }
            }
            (peak, exclamations, hits)
        }));
    }
    let counts = PyDict::new(py);
    let mut max_dup = 0usize;
    let mut exclamations = 0usize;
    let mut hits = 0usize;
    const FULLWIDTH_BANG_UTF8: &[u8] = "！".as_bytes();

    for item in &snapshot {
        let s = as_text(item)?;
        let next_count = match counts.get_item(&s)? {
            Some(prev) => prev.extract::<usize>()? + 1,
            None => 1,
        };
        if next_count > max_dup {
            max_dup = next_count;
        }
        counts.set_item(&s, next_count)?;

        let (bytes, _) = pystring_utf8_bytes(&s)?;
        if bytes.contains(&b'!')
            || bytes
                .windows(FULLWIDTH_BANG_UTF8.len())
                .any(|w| w == FULLWIDTH_BANG_UTF8)
        {
            exclamations += 1;
        }
        if am.has_match_bytes(&bytes) {
            hits += 1;
        }
    }

    Ok((max_dup, exclamations, hits))
}

// ── 字符级 Bigram 提取（兼容孤立代理码点与严格 UTF-8 bytes 校验） ──

pub(crate) fn decode_surrogatepass_codepoints(bytes: &[u8]) -> Vec<u32> {
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let b0 = bytes[i];
        if b0 < 0x80 {
            out.push(b0 as u32);
            i += 1;
        } else if b0 < 0xE0 {
            let cp = (((b0 & 0x1F) as u32) << 6) | ((bytes[i + 1] & 0x3F) as u32);
            out.push(cp);
            i += 2;
        } else if b0 < 0xF0 {
            let cp = (((b0 & 0x0F) as u32) << 12)
                | (((bytes[i + 1] & 0x3F) as u32) << 6)
                | ((bytes[i + 2] & 0x3F) as u32);
            out.push(cp);
            i += 3;
        } else {
            let cp = (((b0 & 0x07) as u32) << 18)
                | (((bytes[i + 1] & 0x3F) as u32) << 12)
                | (((bytes[i + 2] & 0x3F) as u32) << 6)
                | ((bytes[i + 3] & 0x3F) as u32);
            out.push(cp);
            i += 4;
        }
    }
    out
}

fn push_surrogatepass_codepoint(cp: u32, buf: &mut Vec<u8>) {
    if let Some(ch) = char::from_u32(cp) {
        let mut tmp = [0u8; 4];
        buf.extend_from_slice(ch.encode_utf8(&mut tmp).as_bytes());
    } else {
        buf.push(0xE0 | ((cp >> 12) as u8 & 0x0F));
        buf.push(0x80 | ((cp >> 6) as u8 & 0x3F));
        buf.push(0x80 | (cp as u8 & 0x3F));
    }
}

fn codepoints_to_pystring<'py>(py: Python<'py>, cps: &[u32]) -> PyResult<Bound<'py, PyString>> {
    if cps.iter().all(|&cp| char::from_u32(cp).is_some()) {
        let mut buf = [0u8; 8];
        let mut len = 0usize;
        for &cp in cps {
            let ch = char::from_u32(cp).unwrap();
            len += ch.encode_utf8(&mut buf[len..]).len();
        }
        let s = std::str::from_utf8(&buf[..len]).unwrap();
        Ok(PyString::new(py, s))
    } else {
        let mut raw = Vec::with_capacity(cps.len() * 3);
        for &cp in cps {
            push_surrogatepass_codepoint(cp, &mut raw);
        }
        Ok(PyBytes::new(py, &raw)
            .call_method1("decode", ("utf-8", "surrogatepass"))?
            .extract::<Bound<'py, PyString>>()?)
    }
}

#[pyfunction]
pub fn fast_char_bigrams(py: Python<'_>, arg: &Bound<'_, PyAny>) -> PyResult<Py<PyList>> {
    let py_str = as_text(arg)?;

    let result = PyList::empty(py);
    match py_str.to_str() {
        Ok(valid) => {
            let mut chars = valid.chars();
            let Some(first) = chars.next() else {
                return Ok(result.unbind());
            };
            let Some(second) = chars.next() else {
                result.append(&py_str)?;
                return Ok(result.unbind());
            };
            let mut prev: Option<char> = None;
            let mut pair_buf = [0u8; 8];
            for ch in [first, second].into_iter().chain(chars) {
                if (ch as u32) <= 0x20 {
                    continue;
                }
                if let Some(p) = prev {
                    let n1 = p.encode_utf8(&mut pair_buf).len();
                    let n2 = ch.encode_utf8(&mut pair_buf[n1..]).len();
                    let pair_str = std::str::from_utf8(&pair_buf[..n1 + n2]).unwrap();
                    result.append(PyString::new(py, pair_str))?;
                }
                prev = Some(ch);
            }
            if result.is_empty() {
                if let Some(only) = prev {
                    let s = only.encode_utf8(&mut pair_buf);
                    result.append(PyString::new(py, s))?;
                }
            }
        }
        Err(_) => {
            let (raw, _) = pystring_utf8_bytes(&py_str)?;
            let cps = decode_surrogatepass_codepoints(&raw);
            if cps.is_empty() {
                return Ok(result.unbind());
            }
            if cps.len() == 1 {
                result.append(&py_str)?;
                return Ok(result.unbind());
            }
            let mut prev: Option<u32> = None;
            for cp in cps {
                if cp <= 0x20 {
                    continue;
                }
                if let Some(p) = prev {
                    result.append(codepoints_to_pystring(py, &[p, cp])?)?;
                }
                prev = Some(cp);
            }
            if result.is_empty() {
                if let Some(only) = prev {
                    result.append(codepoints_to_pystring(py, &[only])?)?;
                }
            }
        }
    }
    Ok(result.unbind())
}

// ── 基于字典快照与极值防溢出的余弦相似度 ───────────────────────────

fn cosine_snapshot_scale(py: Python<'_>, vec: &Bound<'_, PyDict>) -> PyResult<f64> {
    let mut peak = 0.0f64;
    let mut updates: Vec<(Py<PyAny>, f64)> = Vec::new();
    for (key, value) in vec.iter() {
        let x = value.extract::<f64>()?;
        if !x.is_finite() {
            return Err(PyValueError::new_err("cosine values must be finite"));
        }
        if !value.is_exact_instance_of::<PyFloat>() && !value.is_exact_instance_of::<PyInt>() {
            updates.push((key.unbind(), x));
        }
        let abs_x = x.abs();
        if abs_x > peak {
            peak = abs_x;
        }
    }
    for (key, x) in updates {
        vec.set_item(key.bind(py), x)?;
    }
    let scale = if peak > 1e140 || (peak > 0.0 && peak < 1e-140) {
        peak
    } else {
        1.0
    };
    Ok(scale)
}

#[pyfunction]
pub fn fast_cosine_similarity(
    py: Python<'_>,
    vec_a: &Bound<'_, PyAny>,
    vec_b: &Bound<'_, PyAny>,
) -> PyResult<f64> {
    let dict_a = vec_a
        .extract::<Bound<'_, PyDict>>()
        .map_err(|_| PyTypeError::new_err("vec_a and vec_b must be dict"))?;
    let dict_b = vec_b
        .extract::<Bound<'_, PyDict>>()
        .map_err(|_| PyTypeError::new_err("vec_a and vec_b must be dict"))?;

    let left = dict_a.copy()?;
    let right = dict_b.copy()?;
    let sa = cosine_snapshot_scale(py, &left)?;
    let sb = cosine_snapshot_scale(py, &right)?;

    let mut dot = 0.0f64;
    let mut na = 0.0f64;
    let mut nb = 0.0f64;

    for (key, value) in left.iter() {
        let va_val = value.extract::<f64>()? / sa;
        na += va_val * va_val;
        if let Some(vb_obj) = right.get_item(&key)? {
            let vb_val = vb_obj.extract::<f64>()? / sb;
            dot += va_val * vb_val;
        }
    }

    for (_key, value) in right.iter() {
        let vb_val = value.extract::<f64>()? / sb;
        nb += vb_val * vb_val;
    }

    if na == 0.0 || nb == 0.0 {
        return Ok(0.0);
    }
    let sim = dot / (na.sqrt() * nb.sqrt());
    Ok(sim.clamp(-1.0, 1.0))
}
