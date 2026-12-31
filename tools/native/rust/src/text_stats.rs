//! 面向过程 Unicode ASR 文本规范化、词项新颖度、代表弹幕统计与复核文本统计核。
//!
//! 完整替代原 Cython 加速模块的剩余文本热点：
//! - ASCII + CJK 热路径纯 Rust 零开销扫描
//! - 生僻 Unicode 码点惰性对齐 CPython `isalnum()` / `casefold()` / `lower()` 精确语义
//! - 孤立代理码点（surrogatepass）无损码点级扫描

use crate::text_match::{decode_surrogatepass_codepoints, pystring_utf8_bytes, ACAutomaton};
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyList, PySet, PyString};
use std::borrow::Cow;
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

/// 分词前只保留本批字符串。实体在原文上匹配，词项在小写文本上匹配。
#[derive(Default)]
pub(crate) struct NoveltyInput {
    raw: String,
    lowered: Option<String>,
}

fn novelty_string(text: &Bound<'_, PyString>) -> PyResult<String> {
    if let Ok(raw) = text.to_str() {
        return Ok(raw.to_owned());
    }
    // 孤立代理码点是分词边界，不能丢弃后把两侧词项合并。
    let (bytes, _) = pystring_utf8_bytes(text)?;
    Ok(decode_surrogatepass_codepoints(&bytes)
        .into_iter()
        .map(|cp| char::from_u32(cp).unwrap_or(char::REPLACEMENT_CHARACTER))
        .collect())
}

impl NoveltyInput {
    pub(crate) fn from_python(text: &Bound<'_, PyString>) -> PyResult<Self> {
        let mut raw = novelty_string(text)?;
        let lowered = if raw
            .chars()
            .any(|c| !c.is_ascii() && !is_cjk_ideograph(c as u32))
        {
            let lower = text
                .call_method0("lower")?
                .extract::<Bound<'_, PyString>>()?;
            Some(novelty_string(&lower)?)
        } else {
            None
        };
        // ASCII 大小写不改变原文实体边界。非 ASCII 的展开只能影响词项。
        raw.make_ascii_lowercase();
        Ok(Self { raw, lowered })
    }

    pub(crate) fn nonempty(&self) -> bool {
        !self.raw.trim_matches(is_python_whitespace).is_empty()
    }

    pub(crate) fn tokens(&self, entities: bool) -> HashSet<&str> {
        let text = if entities {
            self.raw.as_str()
        } else {
            self.lowered.as_deref().unwrap_or(&self.raw)
        };
        let mut tokens = HashSet::new();
        let mut chars = text.char_indices().peekable();
        while let Some((start, first)) = chars.next() {
            let kind = novelty_word_kind(first as u32);
            if kind == 0 {
                continue;
            }
            let mut length = 1;
            let mut has_alnum = first.is_ascii_alphanumeric();
            while let Some((_, ch)) = chars.next_if(|&(_, ch)| novelty_word_kind(ch as u32) == kind)
            {
                length += 1;
                has_alnum |= ch.is_ascii_alphanumeric();
            }
            let end = chars.peek().map_or(text.len(), |&(i, _)| i);
            if !entities && kind == 2 {
                // 这里只含 U+4E00 到 U+9FFF，所有字符均占三个 UTF-8 字节。
                for i in 1..length {
                    let pos = start + (i - 1) * 3;
                    tokens.insert(&text[pos..pos + 6]);
                }
            } else if !entities || has_alnum || (2..=8).contains(&length) {
                tokens.insert(&text[start..end]);
            }
        }
        tokens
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
    let input = NoveltyInput::from_python(&py_str)?;
    let (lex, ent) = crate::profile::detach(py, || (input.tokens(false), input.tokens(true)));
    let lex_set = PySet::new(py, lex)?;
    let ent_set = PySet::new(py, ent)?;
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

#[pyfunction]
#[pyo3(signature = (current, baseline, *, include_entities=true))]
pub fn text_novelty(
    py: Python<'_>,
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

    let cur = NoveltyInput::from_python(&cur_str)?;
    let base = NoveltyInput::from_python(&base_str)?;
    Ok(crate::profile::detach(py, move || {
        let cur_lex = cur.tokens(false);
        let base_lex = base.tokens(false);
        let common = cur_lex.intersection(&base_lex).count();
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
            let ce = cur.tokens(true);
            let be = base.tokens(true);
            if ce.is_empty() {
                Some(0.0)
            } else {
                let ec = ce.intersection(&be).count();
                Some(((ce.len() - ec) as f64) / (ce.len() as f64))
            }
        } else {
            None
        };
        (novelty, change, entity_change)
    }))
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

/// 只归并有可靠单笔编号的重复收件，保留原始位置。
#[pyfunction]
pub fn archive_receipts(
    py: Python<'_>,
    rows: Vec<(String, String, String, String, String)>,
) -> Vec<(usize, usize)> {
    crate::profile::detach(py, move || {
        let mut positions: HashMap<_, usize> = HashMap::new();
        let mut counts: Vec<(usize, usize)> = Vec::with_capacity(rows.len());
        for (index, row) in rows.iter().enumerate() {
            if !row.1.is_empty() {
                let position = *positions.entry(row).or_insert(counts.len());
                if position < counts.len() {
                    counts[position].1 += 1;
                    continue;
                }
            }
            counts.push((index, 1));
        }
        counts
    })
}

type Comment = (f64, String, Option<String>);

enum CommentTime {
    Number(f64),
    Text(String),
}

impl CommentTime {
    fn seconds(&self) -> Option<f64> {
        match self {
            Self::Number(value) => Some(*value),
            Self::Text(value) => clock_seconds(value),
        }
        .filter(|value| value.is_finite())
    }
}

// 仅换算格式解析器交付的常规时间值。非 ASCII、超大时数和特殊写法留给原校验器。
fn comment_time(value: &Bound<'_, PyAny>) -> PyResult<Option<CommentTime>> {
    use pyo3::types::{PyBool, PyFloat, PyInt};
    if value.is_instance_of::<PyFloat>()
        || (value.is_instance_of::<PyInt>() && !value.is_instance_of::<PyBool>())
    {
        return Ok(Some(CommentTime::Number(value.extract()?)));
    }
    if !value.is_instance_of::<PyString>() {
        return Ok(None);
    }
    Ok(Some(CommentTime::Text(value.extract()?)))
}

fn clock_seconds(text: &str) -> Option<f64> {
    if !text.contains(':') {
        return text.parse().ok();
    }
    let (hours, rest) = text.split_once(':')?;
    let (minutes, tail) = rest.split_once(':')?;
    let (seconds, fraction) = tail.split_once(['.', ',']).unwrap_or((tail, "0"));
    if hours.len() > 9
        || minutes.len() != 2
        || seconds.len() != 2
        || !(1..=3).contains(&fraction.len())
        || ![hours, minutes, seconds, fraction]
            .iter()
            .all(|s| s.bytes().all(|c| c.is_ascii_digit()))
    {
        return None;
    }
    let hours = hours.parse::<u64>().ok()?;
    let minutes = minutes.parse::<u64>().ok()?;
    let seconds = seconds.parse::<u64>().ok()?;
    if minutes > 59 || seconds > 59 {
        return None;
    }
    let part = fraction.parse::<u32>().ok()? as f64 / 10u32.pow(fraction.len() as u32) as f64;
    Some((hours * 3600 + minutes * 60 + seconds) as f64 + part)
}

/// 兼容只接受整批结果的调用者。
#[pyfunction]
pub fn normalize_comment_batch(
    py: Python<'_>,
    rows: &Bound<'_, PyList>,
    duration: f64,
    offset: f64,
) -> PyResult<Option<(Vec<Comment>, usize, usize)>> {
    let (events, empty, outside, pending) = normalize_comment_rows(py, rows, duration, offset)?;
    Ok(pending.is_empty().then_some((events, empty, outside)))
}

/// 记录待复核行的输入位置和此前已接受条数，确保回填时同秒顺序不变。
#[pyfunction]
pub fn normalize_comment_rows(
    py: Python<'_>,
    rows: &Bound<'_, PyList>,
    duration: f64,
    offset: f64,
) -> PyResult<(Vec<Comment>, usize, usize, Vec<(usize, usize)>)> {
    let (events, empty, outside, pending, _) =
        normalize_comment_indexed(py, rows, duration, offset)?;
    Ok((events, empty, outside, pending))
}

/// 返回过滤前行号，付费数据可以与普通弹幕在同一批次内处理。
#[pyfunction]
pub fn normalize_comment_indexed(
    py: Python<'_>,
    rows: &Bound<'_, PyList>,
    duration: f64,
    offset: f64,
) -> PyResult<(Vec<Comment>, usize, usize, Vec<(usize, usize)>, Vec<usize>)> {
    let mut inputs = Vec::with_capacity(rows.len());
    for row in rows.iter() {
        let Some(point) = comment_time(&row.get_item(0)?)? else {
            inputs.push(None);
            continue;
        };
        let end = row.get_item(1)?;
        let end_time = comment_time(&end)?;
        let text = row.get_item(2)?;
        let user = row.get_item(3)?;
        if (!end.is_none() && end_time.is_none())
            || !text.is_instance_of::<PyString>()
            || (!user.is_none() && !user.is_instance_of::<PyString>())
        {
            inputs.push(None);
            continue;
        }
        inputs.push(Some((
            point,
            end_time,
            text.extract::<String>()?,
            user.extract::<Option<String>>()?,
        )));
    }
    Ok(crate::profile::detach(py, move || {
        let mut events = Vec::with_capacity(inputs.len());
        let (mut empty, mut outside) = (0, 0);
        let mut pending = Vec::new();
        let mut indices = Vec::with_capacity(inputs.len());
        for (index, row) in inputs.into_iter().enumerate() {
            let Some((start, end, raw, user)) = row else {
                pending.push((index, events.len()));
                continue;
            };
            let Some(point) = start.seconds() else {
                pending.push((index, events.len()));
                continue;
            };
            if end.is_some_and(|v| v.seconds().is_none_or(|time| time < point))
                || raw.contains(['<', '&'])
                || user.as_deref().is_some_and(|s| s.chars().count() > 200)
            {
                pending.push((index, events.len()));
                continue;
            }
            let text = collapse_python_whitespace(&raw);
            if text.chars().count() > 4000 {
                pending.push((index, events.len()));
                continue;
            }
            let point = point + offset;
            if text.is_empty() {
                empty += 1;
            } else if point < 0.0 || point >= duration {
                outside += 1;
            } else {
                let user = user
                    .as_deref()
                    .map(|s| s.trim_matches(is_python_whitespace))
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned);
                events.push((point, text, user));
                indices.push(index);
            }
        }
        (events, empty, outside, pending, indices)
    }))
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

#[pyfunction]
pub fn representative_danmaku_statistics<'py>(
    py: Python<'py>,
    messages: &Bound<'py, PyAny>,
    reaction_words: &Bound<'py, PyAny>,
    humor_words: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    representative_rows(py, messages, reaction_words, humor_words, None)
}

#[pyfunction]
pub fn representative_danmaku_choices<'py>(
    py: Python<'py>,
    messages: &Bound<'py, PyAny>,
    reaction_words: &Bound<'py, PyAny>,
    humor_words: &Bound<'py, PyAny>,
    limit: usize,
) -> PyResult<Bound<'py, PyAny>> {
    representative_rows(py, messages, reaction_words, humor_words, Some(limit))
}

struct Representative {
    key: String,
    text: String,
    count: usize,
    first_index: usize,
    reaction: f64,
    information: f64,
    humor: f64,
}

fn select_rows(mut rows: Vec<Representative>, limit: usize) -> Vec<(String, usize, &'static str)> {
    let limit = limit.min(rows.len());
    let mut chosen = Vec::with_capacity(limit);
    let stable = |a: &Representative, b: &Representative| {
        a.first_index
            .cmp(&b.first_index)
            .then_with(|| a.key.cmp(&b.key))
    };
    let information = |a: &Representative, b: &Representative| {
        b.information
            .total_cmp(&a.information)
            .then_with(|| b.count.cmp(&a.count))
            .then_with(|| stable(a, b))
    };
    for role in ["reaction", "information", "humorous"] {
        if chosen.len() == limit {
            return chosen;
        }
        let best = rows
            .iter()
            .enumerate()
            .filter(|(_, row)| match role {
                "reaction" => row.reaction > 0.0,
                "information" => row.information > 0.0,
                _ => row.humor > 0.0,
            })
            .min_by(|(_, a), (_, b)| match role {
                "reaction" => b
                    .count
                    .cmp(&a.count)
                    .then_with(|| b.reaction.total_cmp(&a.reaction))
                    .then_with(|| stable(a, b)),
                "information" => information(a, b),
                _ => b.humor.total_cmp(&a.humor).then_with(|| information(a, b)),
            });
        if let Some((index, _)) = best {
            let row = rows.swap_remove(index);
            chosen.push((row.text, row.count, role));
        }
    }
    let rest = limit - chosen.len();
    if rest > 0 {
        let by_count = |a: &Representative, b: &Representative| {
            b.count
                .cmp(&a.count)
                .then_with(|| b.information.total_cmp(&a.information))
                .then_with(|| stable(a, b))
        };
        if rest < rows.len() {
            rows.select_nth_unstable_by(rest, by_count);
            rows.truncate(rest);
        }
        rows.sort_unstable_by(by_count);
        for row in rows {
            chosen.push((
                row.text,
                row.count,
                if row.reaction > 0.0 {
                    "reaction"
                } else {
                    "information"
                },
            ));
        }
    }
    chosen
}

fn representative_rows<'py>(
    py: Python<'py>,
    messages: &Bound<'py, PyAny>,
    reaction_words: &Bound<'py, PyAny>,
    humor_words: &Bound<'py, PyAny>,
    limit: Option<usize>,
) -> PyResult<Bound<'py, PyAny>> {
    let collected_msgs: Vec<Bound<'py, PyAny>> = messages.try_iter()?.collect::<PyResult<_>>()?;
    let reactions = reaction_words.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    let humor = humor_words.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    // 任意一组输入都可能触发 Unicode 回退，不能把已经消费过的迭代器传回 Python。
    let fallback = || {
        let fb = py.import("app.accelerators.python_fallback.speedups_round2")?;
        if let Some(limit) = limit {
            return fb.call_method1(
                "representative_danmaku_choices",
                (
                    PyList::new(py, &collected_msgs)?,
                    PyList::new(py, &reactions)?,
                    PyList::new(py, &humor)?,
                    limit,
                ),
            );
        }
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

    let mut inputs = Vec::with_capacity(collected_msgs.len());
    for (index, item) in collected_msgs.iter().enumerate() {
        if item.is_none() {
            continue;
        }
        let raw = if let Ok(s) = item.cast_exact::<PyString>() {
            let Ok(raw) = s.to_str() else {
                return fallback();
            };
            Cow::Borrowed(raw)
        } else if !item.is_truthy()? {
            continue;
        } else {
            let s = item.str()?;
            let Ok(raw) = s.to_str() else {
                return fallback();
            };
            Cow::Owned(raw.to_owned())
        };
        inputs.push((index, raw));
    }
    let (clean, rare) = crate::profile::detach(py, move || {
        let mut rare = HashSet::new();
        let mut clean = Vec::with_capacity(inputs.len());
        for (index, raw) in inputs {
            let text = collapse_python_whitespace(&raw);
            if text.is_empty() || text.chars().count() > 120 {
                continue;
            }
            rare.extend(
                text.chars()
                    .filter(|c| !c.is_ascii() && !is_cjk_ideograph(*c as u32)),
            );
            clean.push((index, text));
        }
        (clean, rare)
    });
    // 非字母数字也可能折叠成字母（例如组合用希腊下标），不能直接丢弃。
    let mut properties = HashMap::with_capacity(rare.len());
    for ch in rare {
        let s = PyString::new(py, ch.encode_utf8(&mut [0; 4]));
        properties.insert(
            ch,
            (
                s.call_method0("isalnum")?.extract::<bool>()?,
                s.call_method0("casefold")?.extract::<String>()?,
            ),
        );
    }
    let result = crate::profile::detach(py, move || {
        score_rows(clean, properties, reaction_set, humor_vec)
    });
    if let Some(limit) = limit {
        let choices = crate::profile::detach(py, move || select_rows(result, limit));
        return Ok(PyList::new(py, choices)?.into_any());
    }
    Ok(PyList::new(
        py,
        result.into_iter().map(|r| {
            (
                r.key,
                r.text,
                r.count,
                r.first_index,
                r.reaction,
                r.information,
                r.humor,
            )
        }),
    )?
    .into_any())
}

fn score_rows(
    clean: Vec<(usize, String)>,
    properties: HashMap<char, (bool, String)>,
    reaction_set: HashSet<String>,
    humor_vec: Vec<String>,
) -> Vec<Representative> {
    let mut unique_index: HashMap<String, usize> = HashMap::new();
    let mut entries: Vec<(String, String, usize, usize)> = Vec::new();
    for (index, cleaned) in clean {
        let mut key = String::with_capacity(cleaned.len());
        for ch in cleaned.chars() {
            if ch.is_ascii() || is_cjk_ideograph(ch as u32) {
                key.push(ch.to_ascii_lowercase());
            } else {
                key.push_str(&properties[&ch].1);
            }
        }
        if let Some(&pos) = unique_index.get(&key) {
            entries[pos].2 += 1;
        } else {
            let pos = entries.len();
            unique_index.insert(key.clone(), pos);
            entries.push((key, cleaned, 1, index));
        }
    }

    let mut result = Vec::with_capacity(entries.len());
    let matcher = ACAutomaton::for_emotions(&humor_vec, entries.len());
    let mut seen = vec![usize::MAX; humor_vec.len()];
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
            if is_cjk_ideograph(ch as u32)
                || ch.is_ascii_alphanumeric()
                || properties.get(&ch).is_some_and(|v| v.0)
            {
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

        // 同一个模式在一行只计一次，词表中重复出现的模式仍分别计分。
        let hits = if let Some(ac) = &matcher {
            ac.matches(text.as_bytes())
                .filter(|&id| std::mem::replace(&mut seen[id], first_index) != first_index)
                .count()
        } else {
            humor_vec
                .iter()
                .filter(|tok| text.contains(tok.as_str()))
                .count()
        };
        let humor = if hits > 0 {
            (0.45 + (hits as f64) * 0.15 + information * 0.40).clamp(0.0, 1.0)
        } else {
            0.0
        };
        result.push(Representative {
            key,
            text,
            count,
            first_index,
            reaction,
            information,
            humor,
        });
    }
    result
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
