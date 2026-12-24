//! 任意周期精确三次以上连续重复检测核（Rust + 静态链接 `libsais`）。
//!
//! 完整替代原 `tools/native/repeat/repeat.cpp` 与 `_repeat_speedups.pyx`：
//! - `<= 96` 码点栈缓冲有界周期扫描（免堆分配与 GIL 切换开销）
//! - 整串 KMP 最短周期线性快速路径
//! - `97..=512` 码点定长栈 Lyndon 根直接延伸
//! - 变动字节基数排序字符表压缩 + 低频（`< 3` 次）精确分隔符单层分段
//! - `libsais` SA-IS 后缀数组与 PLCP/LCP + 位掩码/稀疏表 $O(1)$ RMQ + Bannai et al. Runs 算法

use crate::text_match::{decode_surrogatepass_codepoints, pystring_utf8_bytes};
use pyo3::exceptions::{PyMemoryError, PyOverflowError, PyRuntimeError, PyTypeError};
use pyo3::prelude::*;
use pyo3::types::PyString;
use std::ffi::c_void;
use std::ptr::NonNull;

const MAX_REPEAT_CODEPOINTS: usize = (i32::MAX as usize) - 1;

unsafe extern "C" {
    fn libsais_create_ctx() -> *mut c_void;
    fn libsais_free_ctx(ctx: *mut c_void);
    fn libsais_ctx(
        ctx: *const c_void,
        t: *const u8,
        sa: *mut i32,
        n: i32,
        fs: i32,
        freq: *mut i32,
    ) -> i32;
    fn libsais_int(t: *mut i32, sa: *mut i32, n: i32, k: i32, fs: i32) -> i32;
    fn libsais_plcp(t: *const u8, sa: *const i32, plcp: *mut i32, n: i32) -> i32;
    fn libsais_plcp_int(t: *const i32, sa: *const i32, plcp: *mut i32, n: i32) -> i32;
    fn libsais_lcp(plcp: *const i32, sa: *const i32, lcp: *mut i32, n: i32) -> i32;
}

struct Context(NonNull<c_void>);

impl Drop for Context {
    fn drop(&mut self) {
        // SAFETY: 创建成功后由单次检测独占，一次释放覆盖正反向和提前返回。
        unsafe { libsais_free_ctx(self.0.as_ptr()) }
    }
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
struct RepeatResult {
    start: i32,
    unit: i32,
    repeats: i32,
}

#[inline]
fn highest_bit(value: u32) -> u32 {
    debug_assert!(value != 0);
    31 - value.leading_zeros()
}

#[inline]
fn lowest_bit(value: u32) -> u32 {
    debug_assert!(value != 0);
    value.trailing_zeros()
}

#[inline]
fn consider(best: &mut RepeatResult, start: i32, period: i32, length: i32) {
    if length / 3 < period {
        return;
    }
    let repeats = length / period;
    let coverage = repeats * period;
    let previous = best.repeats * best.unit;
    if coverage > previous
        || (coverage == previous
            && (period < best.unit || (period == best.unit && start < best.start)))
    {
        *best = RepeatResult {
            start,
            unit: period,
            repeats,
        };
    }
}

fn small_repeat(text: &[u32], limit: i32) -> RepeatResult {
    let n = text.len() as i32;
    let mut best = RepeatResult::default();
    for period in 1..=limit {
        let p = period as usize;
        let mut start = 0i32;
        let minimum = 3 * period;
        for end in p..text.len() {
            if text[end] != text[end - p] {
                let span = (end as i32) - start;
                if span >= minimum {
                    consider(&mut best, start, period, span);
                }
                start = (end as i32) - period + 1;
            }
        }
        if n - start >= minimum {
            consider(&mut best, start, period, n - start);
        }
        if best.unit * best.repeats == n {
            break;
        }
    }
    best
}

#[inline]
fn suffix_less(text: &[u32], mut left: usize, mut right: usize) -> bool {
    let n = text.len();
    while left < n && right < n && text[left] == text[right] {
        left += 1;
        right += 1;
    }
    right < n && (left == n || text[left] < text[right])
}

fn short_lyndon(text: &[u32]) -> RepeatResult {
    let n = text.len();
    let n_i32 = n as i32;
    let mut best = RepeatResult::default();
    let mut stack = [0usize; 512];
    for inverse in [false, true] {
        let mut count = 0usize;
        for i in (0..n).rev() {
            while count > 0
                && (if inverse {
                    suffix_less(text, stack[count - 1], i)
                } else {
                    suffix_less(text, i, stack[count - 1])
                })
            {
                count -= 1;
            }
            let next = if count > 0 { stack[count - 1] } else { n };
            let period = next - i;
            stack[count] = i;
            count += 1;
            if period > n / 3 {
                continue;
            }
            let mut left = 0usize;
            let mut right = 0usize;
            while left < i && text[i - left - 1] == text[next - left - 1] {
                left += 1;
            }
            while right < n - next && text[i + right] == text[next + right] {
                right += 1;
            }
            consider(
                &mut best,
                (i - left) as i32,
                period as i32,
                (left + period + right).min(n) as i32,
            );
            if best.unit * best.repeats == n_i32 && best.unit == 1 {
                return best;
            }
        }
    }
    best
}

enum Symbols {
    Bytes(Vec<u8>),
    Integers(Vec<i32>),
}

impl Symbols {
    fn at(&self, i: usize) -> usize {
        match self {
            Self::Bytes(v) => v[i] as usize,
            Self::Integers(v) => v[i] as usize,
        }
    }

    fn reverse(&mut self) {
        match self {
            Self::Bytes(v) => v.reverse(),
            Self::Integers(v) => v.reverse(),
        }
    }
}

fn compress_alphabet(text: &[u32]) -> (Symbols, i32) {
    let n = text.len();
    let mut low = text[0];
    let mut high = low;
    let mut used_bits = 0u32;
    for &ch in text {
        low = low.min(ch);
        high = high.max(ch);
        used_bits |= ch ^ text[0];
    }
    if high - low < 256 {
        return (
            Symbols::Bytes(text.iter().map(|&cp| (cp - low) as u8).collect()),
            (high - low + 1) as i32,
        );
    }
    let mut order: Vec<u32> = (0..n as u32).collect();
    let mut buffer = vec![0u32; n];
    let mut shift = 0u32;
    while shift < 32 && (used_bits >> shift) != 0 {
        if (used_bits >> shift) & 0xff == 0 {
            shift += 8;
            continue;
        }
        let mut counts = [0usize; 256];
        for &index in &order {
            counts[((text[index as usize] >> shift) & 0xFF) as usize] += 1;
        }
        let mut total = 0usize;
        for count in &mut counts {
            let size = *count;
            *count = total;
            total += size;
        }
        for &index in &order {
            let bucket = ((text[index as usize] >> shift) & 0xFF) as usize;
            buffer[counts[bucket]] = index;
            counts[bucket] += 1;
        }
        std::mem::swap(&mut order, &mut buffer);
        shift += 8;
    }
    drop(buffer);
    let mut alphabet = 1i32;
    let mut symbols = vec![0i32; n];
    for i in 1..n {
        if text[order[i] as usize] != text[order[i - 1] as usize] {
            alphabet += 1;
        }
        symbols[order[i] as usize] = alphabet - 1;
    }
    if alphabet <= 256 {
        (
            Symbols::Bytes(symbols.into_iter().map(|v| v as u8).collect()),
            alphabet,
        )
    } else {
        (Symbols::Integers(symbols), alphabet)
    }
}

struct Minima {
    values: Vec<i32>,
    masks: Vec<u32>,
    levels: Vec<Vec<i32>>,
    width: usize,
}

impl Minima {
    fn new(values: Vec<i32>) -> Self {
        let n = values.len();
        let width = (highest_bit(n as u32) as usize).max(1);
        let mut masks = vec![0u32; n];
        let mut blocks = Vec::with_capacity(n / width + 1);
        let mut mask = 0u32;

        for i in 0..n {
            let offset = i % width;
            if offset == 0 {
                mask = 0;
            }
            while mask != 0 && values[i - offset + (highest_bit(mask) as usize)] >= values[i] {
                mask &= !(1u32 << highest_bit(mask));
            }
            mask |= 1u32 << offset;
            masks[i] = mask;
            if offset == width - 1 || i == n - 1 {
                blocks.push(values[i - offset + (lowest_bit(mask) as usize)]);
            }
        }

        let count = blocks.len();
        let mut levels = vec![blocks];
        let mut half = 1usize;
        while half <= count / 2 {
            let prev = levels.last().unwrap();
            let mut next_level = Vec::with_capacity(count - 2 * half + 1);
            for i in 0..(count - 2 * half + 1) {
                next_level.push(prev[i].min(prev[i + half]));
            }
            levels.push(next_level);
            half *= 2;
        }

        Self {
            values,
            masks,
            levels,
            width,
        }
    }

    #[inline]
    fn within(&self, left: usize, right: usize) -> i32 {
        let base = (right / self.width) * self.width;
        let candidates = self.masks[right] & (!0u32 << (left - base));
        self.values[base + (lowest_bit(candidates) as usize)]
    }

    #[inline]
    fn query(&self, left: usize, right: usize) -> i32 {
        let first = left / self.width;
        let last = right / self.width;
        if first == last {
            return self.within(left, right);
        }
        let mut value = self
            .within(left, (first + 1) * self.width - 1)
            .min(self.within(last * self.width, right));
        let count = last - first - 1;
        if count > 0 {
            let level = highest_bit(count as u32) as usize;
            let span = 1usize << level;
            value = value.min(self.levels[level][first + 1].min(self.levels[level][last - span]));
        }
        value
    }
}

struct Lce {
    size: usize,
    maximum: i32,
    ranks: Vec<i32>,
    lcp: Vec<i32>,
    minima: Option<Minima>,
}

impl Lce {
    fn build(
        text: &mut Symbols,
        alphabet: i32,
        suffixes: &mut [i32],
        context: Option<&Context>,
    ) -> Result<Self, &'static str> {
        let size = match text {
            Symbols::Bytes(v) => v.len(),
            Symbols::Integers(v) => v.len(),
        };
        let n = size as i32;
        let fs = (suffixes.len() - size) as i32;
        let sa = suffixes.as_mut_ptr();
        // SAFETY: 两种输入均为本次调用私有，长度 n，SA 的实际元素数为 n + fs。
        // 整数均在 [0, alphabet)，成功时 libsais_int 恢复原值。
        let status = unsafe {
            match text {
                Symbols::Bytes(v) => libsais_ctx(
                    context.ok_or("missing suffix context")?.0.as_ptr(),
                    v.as_ptr(),
                    sa,
                    n,
                    fs,
                    std::ptr::null_mut(),
                ),
                Symbols::Integers(v) => libsais_int(v.as_mut_ptr(), sa, n, alphabet, fs),
            }
        };
        if status == -2 {
            return Err("oom");
        }
        if status != 0 {
            return Err("suffix array construction failed");
        }

        // PLCP 用完后原地写入逆排名。三个 C 数组各有独立存储，不引入别名。
        let mut ranks = vec![0i32; size];
        let mut lcp = vec![0i32; size];
        // SAFETY: SA 前 n 项已初始化，两个输出均长 n，输入及缓冲区保持存活。
        let code = unsafe {
            match text {
                Symbols::Bytes(v) => libsais_plcp(v.as_ptr(), sa, ranks.as_mut_ptr(), n),
                Symbols::Integers(v) => libsais_plcp_int(v.as_ptr(), sa, ranks.as_mut_ptr(), n),
            }
        };
        if code != 0 {
            return Err("PLCP construction failed");
        }
        // SAFETY: PLCP 和 SA 均已成功生成，LCP 仅写入自身的 n 项。
        if unsafe { libsais_lcp(ranks.as_ptr(), sa, lcp.as_mut_ptr(), n) } != 0 {
            return Err("LCP construction failed");
        }
        let mut maximum = 0i32;
        for (i, &pos) in suffixes[..size].iter().enumerate() {
            ranks[pos as usize] = i as i32;
            maximum = maximum.max(lcp[i]);
        }

        Ok(Self {
            size,
            maximum,
            ranks,
            lcp,
            minima: None,
        })
    }

    fn prepare_queries(&mut self) {
        let lcp = std::mem::take(&mut self.lcp);
        self.minima = Some(Minima::new(lcp));
    }

    #[inline]
    fn common(&self, left: usize, right: usize) -> i32 {
        if left == self.size || right == self.size {
            return 0;
        }
        if left == right {
            return (self.size - left) as i32;
        }
        let mut a = self.ranks[left] as usize;
        let mut b = self.ranks[right] as usize;
        if a > b {
            std::mem::swap(&mut a, &mut b);
        }
        self.minima.as_ref().unwrap().query(a + 1, b)
    }
}

fn find_repeat_impl(text: &[u32], partition: bool) -> Result<RepeatResult, &'static str> {
    let n = text.len();
    if n < 3 {
        return Ok(RepeatResult::default());
    }
    let n_i32 = n as i32;
    if n <= 96 {
        return Ok(small_repeat(text, n_i32 / 3));
    }

    {
        let mut prefix = vec![0usize; n];
        for i in 1..n {
            let mut length = prefix[i - 1];
            while length > 0 && text[i] != text[length] {
                length = prefix[length - 1];
            }
            if text[i] == text[length] {
                length += 1;
            }
            prefix[i] = length;
        }
        let period = n - prefix[n - 1];
        if n % period == 0 && n / period >= 3 {
            return Ok(RepeatResult {
                start: 0,
                unit: period as i32,
                repeats: (n / period) as i32,
            });
        }
    }

    if n <= 512 {
        return Ok(short_lyndon(text));
    }

    let (mut symbols, alphabet) = compress_alphabet(text);
    if partition {
        let mut counts = vec![0i32; alphabet as usize];
        for i in 0..n {
            counts[symbols.at(i)] += 1;
        }
        if counts.iter().any(|&c| c == 1 || c == 2) {
            let mut best = RepeatResult::default();
            let mut start = 0usize;
            for end in 0..=n {
                if end == n || counts[symbols.at(end)] < 3 {
                    let length = end - start;
                    if length >= 3 && (length as i32) >= best.unit * best.repeats {
                        let part = find_repeat_impl(&text[start..end], false)?;
                        if part.unit > 0 {
                            consider(
                                &mut best,
                                (start as i32) + part.start,
                                part.unit,
                                part.unit * part.repeats,
                            );
                        }
                    }
                    start = end + 1;
                }
            }
            return Ok(best);
        }
    }

    let context = if matches!(symbols, Symbols::Bytes(_)) {
        // SAFETY: 无入参，返回的非空指针交由 Context 管理。
        Some(Context(
            NonNull::new(unsafe { libsais_create_ctx() }).ok_or("oom")?,
        ))
    } else {
        None
    };
    // 整数路径使用最多 n 个额外槽位，避免不同字符过多时放大内存。
    let extra = if alphabet > 333 {
        (alphabet as usize)
            .checked_mul(6)
            .filter(|&v| v <= n && v <= i32::MAX as usize - n)
            .unwrap_or(0)
    } else {
        0
    };
    let mut suffixes = vec![0; n + extra];
    let mut forward = Lce::build(&mut symbols, alphabet, &mut suffixes, context.as_ref())?;
    let limit = (n_i32 / 3).min(forward.maximum / 2);
    if limit <= 32 {
        return Ok(small_repeat(text, limit));
    }

    forward.prepare_queries();
    symbols.reverse();
    let mut backward = Lce::build(&mut symbols, alphabet, &mut suffixes, context.as_ref())?;
    drop(suffixes);
    drop(context);
    drop(symbols);
    backward.prepare_queries();

    let rank = &forward.ranks;
    let mut best = RepeatResult::default();
    let mut stack: Vec<usize> = Vec::with_capacity(n);

    for inverse in [false, true] {
        stack.clear();
        for i in (0..n).rev() {
            while let Some(&top) = stack.last() {
                let pop = if inverse {
                    rank[i] > rank[top]
                } else {
                    rank[i] < rank[top]
                };
                if pop {
                    stack.pop();
                } else {
                    break;
                }
            }
            let next = stack.last().copied().unwrap_or(n);
            let period = (next - i) as i32;
            stack.push(i);
            if period > limit {
                continue;
            }
            let left = if i > 0 && text[i - 1] == text[next - 1] {
                backward.common(n - i, n - next)
            } else {
                0
            };
            let right = if next < n && text[i] == text[next] {
                forward.common(i, next)
            } else {
                0
            };
            consider(&mut best, (i as i32) - left, period, left + period + right);
        }
    }

    Ok(best)
}

fn map_repeat_err(err: &'static str) -> PyErr {
    if err == "oom" {
        PyMemoryError::new_err("libsais suffix array out of memory")
    } else {
        PyRuntimeError::new_err(err)
    }
}

// 四元组全不相同时，任何长度至少为二的周期都无法连续出现三次。
// 仍需检测单字重复，确保短循环的覆盖率与完整算法相同。
fn quality_repeat(points: &[u32], dominant: usize) -> Result<RepeatResult, &'static str> {
    if dominant < 3 {
        return Ok(RepeatResult::default());
    }
    // 超长输入直接使用后缀数组，限制四元组集合的辅助空间。
    if (513..=16384).contains(&points.len()) {
        let mut seen = std::collections::HashSet::new();
        if points.windows(4).all(|group| seen.insert(group)) {
            return Ok(small_repeat(points, 1));
        }
    }
    find_repeat_impl(points, true)
}

/// 仅返回长度、最高单字频次、连续覆盖长度、重复次数和可删除原文区间。
#[pyfunction]
pub fn asr_quality_statistics(
    py: Python<'_>,
    text: &Bound<'_, PyAny>,
    min_length: usize,
    dominance: f64,
    repair: bool,
) -> PyResult<(usize, usize, usize, usize, usize, usize)> {
    let (normalized, indexes) = if repair {
        crate::text_stats::normalize_asr_with_indexes(py, text)?
    } else {
        (crate::text_stats::normalize_asr_text(py, text)?, Vec::new())
    };
    crate::profile::detach(py, move || {
        let points: Vec<u32> = normalized.chars().map(u32::from).collect();
        let len = points.len();
        if len == 0 || len < min_length {
            return Ok((len, 0, 0, 0, 0, 0));
        }
        if len > MAX_REPEAT_CODEPOINTS {
            return Err(PyOverflowError::new_err(
                "repeat input exceeds signed 32-bit index limit",
            ));
        }
        let low = points.iter().copied().min().unwrap_or(0);
        let high = points.iter().copied().max().unwrap_or(0);
        // 码点密集时直接寻址，稀疏输入保留按不同字符数增长的计数表。
        let dominant = if (high - low) as usize <= len.saturating_mul(8).min(65535) {
            let mut counts = vec![0u32; (high - low) as usize + 1];
            for &cp in &points {
                counts[(cp - low) as usize] += 1;
            }
            counts.into_iter().max().unwrap_or(0) as usize
        } else {
            let mut counts = std::collections::HashMap::<u32, usize>::new();
            for &cp in &points {
                *counts.entry(cp).or_default() += 1;
            }
            counts.into_values().max().unwrap_or(0)
        };
        if !repair && dominant as f64 / len as f64 >= dominance {
            return Ok((len, dominant, 0, 0, 0, 0));
        }
        let result = quality_repeat(&points, dominant).map_err(map_repeat_err)?;
        let start = result.start as usize;
        let unit = result.unit as usize;
        let repeats = result.repeats as usize;
        let coverage = unit * repeats;
        let (keep, remove) = if repair && repeats >= 3 && unit > 0 {
            (
                indexes[start + 2 * unit - 1] + 1,
                indexes[start + coverage - 1] + 1,
            )
        } else {
            (0, 0)
        };
        Ok((len, dominant, coverage, repeats, keep, remove))
    })
}

/// 返回覆盖最长、周期最短、起点最早的三次以上连续重复 `(start, unit, repeats)`。
#[pyfunction]
pub fn consecutive_repeat_details(
    py: Python<'_>,
    text: &Bound<'_, PyAny>,
) -> PyResult<(i32, i32, i32)> {
    let py_str = text
        .extract::<Bound<'_, PyString>>()
        .map_err(|_| PyTypeError::new_err("text 必须是 str"))?;

    match py_str.to_str() {
        Ok(valid) => {
            if valid.len() < 3 {
                return Ok((0, 0, 0));
            }
            // 短字符串快速栈路径：UTF-8 字节数 <= 96 时码点数必然 <= 96，零堆分配。
            if valid.len() <= 96 {
                let mut small = [0u32; 96];
                let mut count = 0usize;
                for ch in valid.chars() {
                    small[count] = ch as u32;
                    count += 1;
                }
                if count < 3 {
                    return Ok((0, 0, 0));
                }
                let res = small_repeat(&small[..count], (count as i32) / 3);
                return Ok((res.start, res.unit, res.repeats));
            }
            let codepoints: Vec<u32> = valid.chars().map(|c| c as u32).collect();
            if codepoints.len() < 3 {
                return Ok((0, 0, 0));
            }
            if codepoints.len() > MAX_REPEAT_CODEPOINTS {
                return Err(PyOverflowError::new_err(
                    "repeat input exceeds signed 32-bit index limit",
                ));
            }
            if codepoints.len() <= 96 {
                let res = small_repeat(&codepoints, (codepoints.len() as i32) / 3);
                return Ok((res.start, res.unit, res.repeats));
            }
            let res = crate::profile::detach(py, move || find_repeat_impl(&codepoints, true))
                .map_err(map_repeat_err)?;
            Ok((res.start, res.unit, res.repeats))
        }
        Err(_) => {
            let (raw, _) = pystring_utf8_bytes(&py_str)?;
            let codepoints = decode_surrogatepass_codepoints(&raw);
            if codepoints.len() < 3 {
                return Ok((0, 0, 0));
            }
            if codepoints.len() > MAX_REPEAT_CODEPOINTS {
                return Err(PyOverflowError::new_err(
                    "repeat input exceeds signed 32-bit index limit",
                ));
            }
            if codepoints.len() <= 96 {
                let res = small_repeat(&codepoints, (codepoints.len() as i32) / 3);
                return Ok((res.start, res.unit, res.repeats));
            }
            let res = crate::profile::detach(py, move || find_repeat_impl(&codepoints, true))
                .map_err(map_repeat_err)?;
            Ok((res.start, res.unit, res.repeats))
        }
    }
}
