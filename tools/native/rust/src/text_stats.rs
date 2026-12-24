//! 面向过程 Unicode ASR 文本规范化、词项新颖度、代表弹幕统计与复核文本统计核。
//!
//! 完整替代原 Cython 加速模块的剩余文本热点：
//! - ASCII + CJK 热路径纯 Rust 零开销扫描
//! - 生僻 Unicode 码点惰性对齐 CPython `isalnum()` / `casefold()` / `lower()` 精确语义
//! - 孤立代理码点（surrogatepass）无损码点级扫描

use crate::text_match::{decode_surrogatepass_codepoints, pystring_utf8_bytes};
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyList, PySet, PyString};
use std::collections::{HashMap, HashSet};
use std::sync::{OnceLock, RwLock};

static RARE_CASEFOLD_CACHE: OnceLock<RwLock<HashMap<u32, Option<String>>>> = OnceLock::new();

fn rare_cache() -> &'static RwLock<HashMap<u32, Option<String>>> {
    RARE_CASEFOLD_CACHE.get_or_init(|| RwLock::new(HashMap::new()))
}

#[inline]
fn is_cjk_ideograph(cp: u32) -> bool {
    (0x4E00..=0x9FFF).contains(&cp)
}

/// 查询非 ASCII / 非 CJK 生僻码点的 CPython `isalnum()` 与 `casefold()` 结果并缓存。
fn rare_alnum_casefold(py: Python<'_>, ch: char) -> PyResult<Option<String>> {
    let key = ch as u32;
    if let Ok(guard) = rare_cache().read() {
        if let Some(cached) = guard.get(&key) {
            return Ok(cached.clone());
        }
    }
    let mut buf = [0u8; 4];
    let s = PyString::new(py, ch.encode_utf8(&mut buf));
    let is_alnum = s.call_method0("isalnum")?.extract::<bool>()?;
    let value = if is_alnum {
        Some(s.call_method0("casefold")?.extract::<String>()?)
    } else {
        None
    };
    if let Ok(mut guard) = rare_cache().write() {
        guard.insert(key, value.clone());
    }
    Ok(value)
}

#[inline]
fn is_py_alnum_char(py: Python<'_>, ch: char) -> PyResult<bool> {
    let cp = ch as u32;
    if cp < 0x80 {
        return Ok(ch.is_ascii_alphanumeric());
    }
    if is_cjk_ideograph(cp) {
        return Ok(true);
    }
    Ok(rare_alnum_casefold(py, ch)?.is_some())
}

// 预取本次出现的少见码点，纯数值扫描期间不持有缓存锁，也不调用 Python。
fn normalize_long(py: Python<'_>, valid: &str, indexed: bool) -> PyResult<(String, Vec<usize>)> {
    let mut folded = HashMap::new();
    for ch in valid
        .chars()
        .filter(|ch| !ch.is_ascii() && !is_cjk_ideograph(*ch as u32))
    {
        if let std::collections::hash_map::Entry::Vacant(entry) = folded.entry(ch) {
            entry.insert(rare_alnum_casefold(py, ch)?);
        }
    }
    Ok(crate::profile::detach(py, move || {
        let mut out = String::with_capacity(valid.len());
        let mut indices = Vec::new();
        for (i, ch) in valid.chars().enumerate() {
            if ch.is_ascii_alphanumeric() || is_cjk_ideograph(ch as u32) {
                out.push(ch.to_ascii_lowercase());
                if indexed {
                    indices.push(i);
                }
            } else if let Some(Some(s)) = folded.get(&ch) {
                out.push_str(s);
                if indexed {
                    indices.resize(indices.len() + s.chars().count(), i);
                }
            }
        }
        (out, indices)
    }))
}

/// 按 CPython Unicode 分类和完整 casefold 规范化 ASR 文本。
#[pyfunction]
pub fn normalize_asr_text(py: Python<'_>, text: &Bound<'_, PyAny>) -> PyResult<String> {
    let py_str = text
        .extract::<Bound<'_, PyString>>()
        .map_err(|_| PyTypeError::new_err("text must be str"))?;

    match py_str.to_str() {
        Ok(valid) if valid.len() >= 4096 => Ok(normalize_long(py, valid, false)?.0),
        Ok(valid) => {
            let mut out = String::with_capacity(valid.len());
            for ch in valid.chars() {
                let cp = ch as u32;
                if cp < 0x80 {
                    if ch.is_ascii_alphanumeric() {
                        out.push(ch.to_ascii_lowercase());
                    }
                } else if is_cjk_ideograph(cp) {
                    out.push(ch);
                } else if let Some(folded) = rare_alnum_casefold(py, ch)? {
                    out.push_str(&folded);
                }
            }
            Ok(out)
        }
        Err(_) => {
            // 孤立代理码点类别为 Cs（isalnum == False），直接按码点解码并跳过代理区。
            let (raw, _) = pystring_utf8_bytes(&py_str)?;
            let cps = decode_surrogatepass_codepoints(&raw);
            let mut out = String::with_capacity(cps.len());
            for cp in cps {
                let Some(ch) = char::from_u32(cp) else {
                    continue;
                };
                if cp < 0x80 {
                    if ch.is_ascii_alphanumeric() {
                        out.push(ch.to_ascii_lowercase());
                    }
                } else if is_cjk_ideograph(cp) {
                    out.push(ch);
                } else if let Some(folded) = rare_alnum_casefold(py, ch)? {
                    out.push_str(&folded);
                }
            }
            Ok(out)
        }
    }
}

/// casefold 扩展字符保持同一原文码点下标，供精确局部复读修复使用。
#[pyfunction]
pub fn normalize_asr_with_indexes(
    py: Python<'_>,
    text: &Bound<'_, PyAny>,
) -> PyResult<(String, Vec<usize>)> {
    let py_str = text
        .extract::<Bound<'_, PyString>>()
        .map_err(|_| PyTypeError::new_err("text must be str"))?;

    match py_str.to_str() {
        Ok(valid) if valid.len() >= 4096 => normalize_long(py, valid, true),
        Ok(valid) => {
            let mut out = String::with_capacity(valid.len());
            let mut indexes = Vec::with_capacity(valid.len());
            for (index, ch) in valid.chars().enumerate() {
                let cp = ch as u32;
                if cp < 0x80 {
                    if ch.is_ascii_alphanumeric() {
                        out.push(ch.to_ascii_lowercase());
                        indexes.push(index);
                    }
                } else if is_cjk_ideograph(cp) {
                    out.push(ch);
                    indexes.push(index);
                } else if let Some(folded) = rare_alnum_casefold(py, ch)? {
                    let expanded_count = folded.chars().count();
                    out.push_str(&folded);
                    indexes.resize(indexes.len() + expanded_count, index);
                }
            }
            Ok((out, indexes))
        }
        Err(_) => {
            let (raw, _) = pystring_utf8_bytes(&py_str)?;
            let cps = decode_surrogatepass_codepoints(&raw);
            let mut out = String::with_capacity(cps.len());
            let mut indexes = Vec::with_capacity(cps.len());
            for (index, cp) in cps.into_iter().enumerate() {
                let Some(ch) = char::from_u32(cp) else {
                    continue;
                };
                if cp < 0x80 {
                    if ch.is_ascii_alphanumeric() {
                        out.push(ch.to_ascii_lowercase());
                        indexes.push(index);
                    }
                } else if is_cjk_ideograph(cp) {
                    out.push(ch);
                    indexes.push(index);
                } else if let Some(folded) = rare_alnum_casefold(py, ch)? {
                    let expanded_count = folded.chars().count();
                    out.push_str(&folded);
                    indexes.resize(indexes.len() + expanded_count, index);
                }
            }
            Ok((out, indexes))
        }
    }
}

// ── 词项/实体新颖度扫描核 ──────────────────────────────────────────

#[inline]
fn novelty_word_kind(cp: u32) -> u8 {
    if matches!(cp, 48..=57 | 65..=90 | 95 | 97..=122) {
        1
    } else if is_cjk_ideograph(cp) {
        2
    } else {
        0
    }
}

fn scan_novelty_tokens_cps(cps: &[u32], entities: bool) -> HashSet<String> {
    let size = cps.len();
    let mut index = 0usize;
    let mut result = HashSet::new();

    while index < size {
        let kind = novelty_word_kind(cps[index]);
        if kind == 0 {
            index += 1;
            continue;
        }
        let start = index;
        let mut has_alnum = false;
        while index < size {
            let cp = cps[index];
            if novelty_word_kind(cp) != kind {
                break;
            }
            if kind == 1 && cp != 95 {
                has_alnum = true;
            }
            index += 1;
        }
        let length = index - start;
        if kind == 2 && length < 2 {
            continue;
        }
        if entities {
            if has_alnum || (2..=8).contains(&length) {
                let token: String = cps[start..index]
                    .iter()
                    .filter_map(|&cp| char::from_u32(cp))
                    .map(|c| c.to_ascii_lowercase())
                    .collect();
                result.insert(token);
            }
        } else if kind == 1 {
            let token: String = cps[start..index]
                .iter()
                .filter_map(|&cp| char::from_u32(cp))
                .map(|c| c.to_ascii_lowercase())
                .collect();
            result.insert(token);
        } else {
            let mut pair_buf = [0u8; 8];
            for pos in start..(index - 1) {
                let c1 = char::from_u32(cps[pos]).unwrap();
                let c2 = char::from_u32(cps[pos + 1]).unwrap();
                let n1 = c1.encode_utf8(&mut pair_buf).len();
                let n2 = c2.encode_utf8(&mut pair_buf[n1..]).len();
                let bg = std::str::from_utf8(&pair_buf[..n1 + n2]).unwrap();
                result.insert(bg.to_owned());
            }
        }
    }
    result
}

fn scan_novelty_tokens_utf8(source: &str, entities: bool) -> HashSet<String> {
    let cps: Vec<u32> = source.chars().map(|c| c as u32).collect();
    scan_novelty_tokens_cps(&cps, entities)
}

pub(crate) fn extract_novelty_sets(
    py_str: &Bound<'_, PyString>,
    include_entities: bool,
) -> PyResult<(HashSet<String>, Option<HashSet<String>>)> {
    match py_str.to_str() {
        Ok(raw) => {
            let has_non_ascii_non_cjk = raw
                .chars()
                .any(|c| !c.is_ascii() && !is_cjk_ideograph(c as u32));
            let lexical = if has_non_ascii_non_cjk {
                let lowered = py_str
                    .call_method0("lower")?
                    .extract::<Bound<'_, PyString>>()?;
                if let Ok(low_str) = lowered.to_str() {
                    scan_novelty_tokens_utf8(low_str, false)
                } else {
                    let (low_bytes, _) = pystring_utf8_bytes(&lowered)?;
                    let low_cps = decode_surrogatepass_codepoints(&low_bytes);
                    scan_novelty_tokens_cps(&low_cps, false)
                }
            } else {
                scan_novelty_tokens_utf8(raw, false)
            };
            let entities = if include_entities {
                Some(scan_novelty_tokens_utf8(raw, true))
            } else {
                None
            };
            Ok((lexical, entities))
        }
        Err(_) => {
            let (raw_bytes, _) = pystring_utf8_bytes(py_str)?;
            let cps = decode_surrogatepass_codepoints(&raw_bytes);
            let lowered = py_str
                .call_method0("lower")?
                .extract::<Bound<'_, PyString>>()?;
            let (low_bytes, _) = pystring_utf8_bytes(&lowered)?;
            let low_cps = decode_surrogatepass_codepoints(&low_bytes);
            let lexical = scan_novelty_tokens_cps(&low_cps, false);
            let entities = if include_entities {
                Some(scan_novelty_tokens_cps(&cps, true))
            } else {
                None
            };
            Ok((lexical, entities))
        }
    }
}

#[pyfunction]
pub fn novelty_features<'py>(
    py: Python<'py>,
    text: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PySet>, Bound<'py, PySet>)> {
    let py_str = text
        .extract::<Bound<'py, PyString>>()
        .map_err(|_| PyTypeError::new_err("text must be str"))?;
    let (lex, ent) = extract_novelty_sets(&py_str, true)?;
    let lex_set = PySet::new(py, lex.iter().map(String::as_str))?;
    let ent_set = PySet::new(py, ent.unwrap().iter().map(String::as_str))?;
    Ok((lex_set, ent_set))
}

fn pyset_intersection_count(left: &Bound<'_, PySet>, right: &Bound<'_, PySet>) -> PyResult<usize> {
    let (smaller, larger) = if left.len() <= right.len() {
        (left, right)
    } else {
        (right, left)
    };
    let mut count = 0usize;
    for item in smaller.iter() {
        if larger.contains(item)? {
            count += 1;
        }
    }
    Ok(count)
}

#[pyfunction]
pub fn novelty_from_features(
    left: &Bound<'_, PyAny>,
    right: &Bound<'_, PyAny>,
    entities: &Bound<'_, PyAny>,
    baseline_entities: &Bound<'_, PyAny>,
) -> PyResult<(f64, f64, f64)> {
    let l_set = left
        .extract::<Bound<'_, PySet>>()
        .map_err(|_| PyTypeError::new_err("expected set arguments"))?;
    let r_set = right
        .extract::<Bound<'_, PySet>>()
        .map_err(|_| PyTypeError::new_err("expected set arguments"))?;
    let e_set = entities
        .extract::<Bound<'_, PySet>>()
        .map_err(|_| PyTypeError::new_err("expected set arguments"))?;
    let be_set = baseline_entities
        .extract::<Bound<'_, PySet>>()
        .map_err(|_| PyTypeError::new_err("expected set arguments"))?;

    let l_len = l_set.len();
    let r_len = r_set.len();
    let common = pyset_intersection_count(&l_set, &r_set)?;
    let union_size = l_len + r_len - common;
    let e_len = e_set.len();
    let ent_common = if e_len > 0 {
        pyset_intersection_count(&e_set, &be_set)?
    } else {
        0
    };

    let novelty = if l_len > 0 {
        ((l_len - common) as f64) / (l_len as f64)
    } else {
        0.0
    };
    let change = if union_size > 0 {
        1.0 - (common as f64) / (union_size as f64)
    } else {
        0.0
    };
    let entity_change = if e_len > 0 {
        ((e_len - ent_common) as f64) / (e_len as f64)
    } else {
        0.0
    };
    Ok((novelty, change, entity_change))
}

fn hashset_intersection_count(left: &HashSet<String>, right: &HashSet<String>) -> usize {
    if left.len() <= right.len() {
        left.iter().filter(|k| right.contains(*k)).count()
    } else {
        right.iter().filter(|k| left.contains(*k)).count()
    }
}

#[pyfunction]
#[pyo3(signature = (current, baseline, *, include_entities=true))]
pub fn text_novelty(
    current: &Bound<'_, PyAny>,
    baseline: &Bound<'_, PyAny>,
    include_entities: bool,
) -> PyResult<(f64, f64, Option<f64>)> {
    let cur_str = current
        .extract::<Bound<'_, PyString>>()
        .map_err(|_| PyTypeError::new_err("current must be str"))?;
    let base_str = baseline
        .extract::<Bound<'_, PyString>>()
        .map_err(|_| PyTypeError::new_err("baseline must be str"))?;

    let (cur_lex, cur_ent) = extract_novelty_sets(&cur_str, include_entities)?;
    let (base_lex, base_ent) = extract_novelty_sets(&base_str, include_entities)?;

    let common = hashset_intersection_count(&cur_lex, &base_lex);
    let union_size = cur_lex.len() + base_lex.len() - common;
    let novelty = if !cur_lex.is_empty() {
        ((cur_lex.len() - common) as f64) / (cur_lex.len() as f64)
    } else {
        0.0
    };
    let change = if union_size > 0 {
        1.0 - (common as f64) / (union_size as f64)
    } else {
        0.0
    };
    let entity_change = if include_entities {
        let ce = cur_ent.unwrap();
        let be = base_ent.unwrap();
        if ce.is_empty() {
            Some(0.0)
        } else {
            let ec = hashset_intersection_count(&ce, &be);
            Some(((ce.len() - ec) as f64) / (ce.len() as f64))
        }
    } else {
        None
    };
    Ok((novelty, change, entity_change))
}

// ── 代表弹幕评分与统计核 ──────────────────────────────────────────

#[inline]
pub(crate) fn is_python_whitespace(ch: char) -> bool {
    ch.is_whitespace() || ('\x1c'..='\x1f').contains(&ch)
}

pub(crate) fn collapse_python_whitespace(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for part in raw.split(is_python_whitespace) {
        if part.is_empty() {
            continue;
        }
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(part);
    }
    out
}

fn count_danmaku_tokens(text: &str) -> usize {
    let chars: Vec<char> = text.chars().collect();
    let size = chars.len();
    let mut idx = 0usize;
    let mut tokens = 0usize;
    while idx < size {
        let kind = novelty_word_kind(chars[idx] as u32);
        if kind == 0 {
            idx += 1;
            continue;
        }
        let start = idx;
        while idx < size && novelty_word_kind(chars[idx] as u32) == kind {
            idx += 1;
        }
        if kind == 1 || (kind == 2 && idx - start >= 2) {
            tokens += 1;
        }
    }
    tokens
}

fn casefold_full_string(py: Python<'_>, text: &str) -> PyResult<String> {
    if text
        .chars()
        .all(|c| c.is_ascii() || is_cjk_ideograph(c as u32))
    {
        return Ok(text.to_ascii_lowercase());
    }
    PyString::new(py, text)
        .call_method0("casefold")?
        .extract::<String>()
}

#[pyfunction]
pub fn representative_danmaku_statistics<'py>(
    py: Python<'py>,
    messages: &Bound<'py, PyAny>,
    reaction_words: &Bound<'py, PyAny>,
    humor_words: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let collected_msgs: Vec<Bound<'py, PyAny>> = messages.try_iter()?.collect::<PyResult<_>>()?;
    let reactions = reaction_words.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    let humor = humor_words.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    // 任意一组输入都可能触发 Unicode 回退，不能把已经消费过的迭代器传回 Python。
    let fallback = || {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        fb.call_method1(
            "representative_danmaku_statistics",
            (
                PyList::new(py, &collected_msgs)?,
                PyList::new(py, &reactions)?,
                PyList::new(py, &humor)?,
            ),
        )
    };

    let mut reaction_set: HashSet<String> = HashSet::new();
    for item in &reactions {
        let s = item.extract::<Bound<'_, PyString>>()?;
        let Ok(valid) = s.to_str() else {
            return fallback();
        };
        reaction_set.insert(valid.to_owned());
    }

    let mut humor_vec: Vec<String> = Vec::new();
    for item in &humor {
        let s = item.extract::<Bound<'_, PyString>>()?;
        let Ok(valid) = s.to_str() else {
            return fallback();
        };
        humor_vec.push(valid.to_owned());
    }

    let mut unique_index: HashMap<String, usize> = HashMap::new();
    let mut entries: Vec<(String, String, usize, usize)> = Vec::new();

    for (index, item) in collected_msgs.iter().enumerate() {
        if item.is_none() {
            continue;
        }
        let py_s = if let Ok(s) = item.extract::<Bound<'py, PyString>>() {
            if s.len()? == 0 {
                continue;
            }
            s
        } else if !item.is_truthy()? {
            continue;
        } else {
            item.str()?
        };
        let Ok(raw) = py_s.to_str() else {
            return fallback();
        };
        let cleaned = collapse_python_whitespace(raw);
        if cleaned.is_empty() {
            continue;
        }
        let char_len = cleaned.chars().count();
        if char_len > 120 {
            continue;
        }
        let key = casefold_full_string(py, &cleaned)?;
        if let Some(&pos) = unique_index.get(&key) {
            entries[pos].2 += 1;
        } else {
            let pos = entries.len();
            unique_index.insert(key.clone(), pos);
            entries.push((key, cleaned, 1, index));
        }
    }

    let mut result = Vec::with_capacity(entries.len());
    for (key, text, count, first_index) in entries {
        let normalized = key.replace('？', "?").replace('！', "!");
        let norm_len = normalized.chars().count();
        let reaction = if reaction_set.contains(&normalized) {
            1.0
        } else if norm_len > 0
            && norm_len <= 12
            && normalized.chars().all(|c| {
                matches!(
                    c,
                    '?' | '？'
                        | '!'
                        | '！'
                        | '6'
                        | 'w'
                        | 'W'
                        | '哈'
                        | '啊'
                        | '哦'
                        | '草'
                        | '艹'
                        | '绷'
                )
            })
        {
            (0.55 + (norm_len as f64) / 24.0).min(1.0)
        } else {
            0.0
        };

        let mut char_counts: HashMap<char, usize> = HashMap::new();
        let mut size = 0usize;
        for ch in text.chars() {
            if is_cjk_ideograph(ch as u32) || is_py_alnum_char(py, ch)? {
                *char_counts.entry(ch).or_insert(0) += 1;
                size += 1;
            }
        }

        let mut information = 0.0;
        if size >= 4 && !(reaction > 0.0 && size <= 8) {
            let token_cnt = count_danmaku_tokens(&text);
            let max_freq = *char_counts.values().max().unwrap_or(&0);
            let size_f = size as f64;
            information = (((size_f / 24.0).min(1.0)) * 0.45
                + (char_counts.len() as f64 / size_f) * 0.35
                + ((token_cnt as f64 / 4.0).min(1.0)) * 0.20
                - (max_freq as f64 / size_f) * 0.15)
                .clamp(0.0, 1.0);
        }

        let hits = humor_vec
            .iter()
            .filter(|tok| text.contains(tok.as_str()))
            .count();
        let humor = if hits > 0 {
            (0.45 + (hits as f64) * 0.15 + information * 0.40).clamp(0.0, 1.0)
        } else {
            0.0
        };
        result.push((key, text, count, first_index, reaction, information, humor));
    }
    Ok(PyList::new(py, result)?.into_any())
}

// ── ASR 复核文本字符与热词冲突统计核 ──────────────────────────────

fn extract_codepoints(s: &Bound<'_, PyString>) -> PyResult<Vec<u32>> {
    match s.to_str() {
        Ok(valid) => Ok(valid.chars().map(|c| c as u32).collect()),
        Err(_) => {
            let (raw, _) = pystring_utf8_bytes(s)?;
            Ok(decode_surrogatepass_codepoints(&raw))
        }
    }
}

fn subslice_contains(haystack: &[u32], needle: &[u32]) -> bool {
    if needle.is_empty() {
        return true;
    }
    if needle.len() > haystack.len() {
        return false;
    }
    haystack.windows(needle.len()).any(|w| w == needle)
}

#[pyfunction]
#[pyo3(signature = (text, hotwords=None))]
pub fn review_text_statistics<'py>(
    text: &Bound<'py, PyAny>,
    hotwords: Option<&Bound<'py, PyAny>>,
) -> PyResult<(usize, usize, Option<Bound<'py, PyString>>)> {
    let py_str = text
        .extract::<Bound<'py, PyString>>()
        .map_err(|_| PyTypeError::new_err("text must be str"))?;
    let cps = extract_codepoints(&py_str)?;
    let size = cps.len();
    let unique = if size >= 4 {
        cps.iter().copied().collect::<HashSet<u32>>().len()
    } else {
        0
    };
    let garbled = cps
        .iter()
        .filter(|&&code| code < 32 || (126 < code && code < 0x4E00))
        .count();

    if let Some(hw_any) = hotwords {
        if hw_any.is_truthy()? {
            for item_res in hw_any.try_iter()? {
                let item = item_res?;
                let hw_str = item.extract::<Bound<'py, PyString>>()?;
                let hw_cps = extract_codepoints(&hw_str)?;
                if !hw_cps.is_empty()
                    && cps.contains(&hw_cps[0])
                    && !subslice_contains(&cps, &hw_cps)
                {
                    return Ok((unique, garbled, Some(hw_str)));
                }
            }
        }
    }
    Ok((unique, garbled, None))
}
