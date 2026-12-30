//! Bilibili 直播弹幕协议有界批解包核与 ASS 弹幕烧录轨道排版面向过程核（T2.5）。
//!
//! 1. `unpack_bilibili_danmaku_frames`：在原生层按 16 字节大端帧头单遍拆解复合协议流，
//!    严格执行 `max_depth`、`max_decode_bytes`、`max_decode_packets` 防炸弹预算控制；
//!    在无归档采样场景下可开启 `filter_persistable` 字节级预筛，跳过直播间无关广播帧的
//!    Python 字符串构造、JSON 反序列化与 Pydantic 校验。
//! 2. `render_danmaku_ass_content`：单遍完成最多 20,000 条弹幕的空白折叠、Unicode 控制字符剥离、
//!    防注入全角转义、轨道碰撞分配与 ASS `Dialogue:` 连续文本缓冲生成。

use crate::numeric_audio::extract_f64_vec;
use crate::text_match::{decode_surrogatepass_codepoints, pystring_utf8_bytes};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PySequence, PyString, PyTuple};
use std::collections::HashMap;
use std::fmt::Write;
use std::sync::{OnceLock, RwLock};

const HEADER_LEN: usize = 16;
const OP_HEARTBEAT_REPLY: u32 = 3;
const OP_MESSAGE: u32 = 5;
const OP_AUTH_REPLY: u32 = 8;

const PERSISTABLE_MARKERS: [&[u8]; 4] = [
    b"DANMU_MSG",
    b"SEND_GIFT",
    b"SUPER_CHAT_MESSAGE",
    b"INTERACT_WORD",
];

const PROP_IS_SPACE: u8 = 1 << 0;
const PROP_IS_CAT_C: u8 = 1 << 1;

static UNICODE_ASS_CACHE: OnceLock<RwLock<HashMap<u32, u8>>> = OnceLock::new();

#[inline]
fn contains_subslice(haystack: &[u8], needle: &[u8]) -> bool {
    if needle.is_empty() {
        return true;
    }
    if haystack.len() < needle.len() {
        return false;
    }
    let first = needle[0];
    let end = haystack.len() - needle.len();
    let mut pos = 0usize;
    while pos <= end {
        if haystack[pos] == first && &haystack[pos..pos + needle.len()] == needle {
            return true;
        }
        pos += 1;
    }
    false
}

#[inline]
fn may_contain_persistable_cmd(body: &[u8]) -> bool {
    PERSISTABLE_MARKERS
        .iter()
        .any(|marker| contains_subslice(body, marker))
}

struct DecodeState {
    remaining_bytes: usize,
    packets: usize,
    max_depth: usize,
    max_packets: usize,
    filter_persistable: bool,
    live_events_only: bool,
    chat_bytes: bool,
    archive_bytes: bool,
}

fn decode_packet_buffer<'py>(
    py: Python<'py>,
    data: &[u8],
    depth: usize,
    state: &mut DecodeState,
    expand_fn: &Bound<'py, PyAny>,
    out: &mut Vec<Bound<'py, PyTuple>>,
) -> PyResult<()> {
    if depth > state.max_depth {
        return Ok(());
    }
    if data.len() > state.remaining_bytes {
        return Err(PyValueError::new_err("弹幕解码数据超过累计大小限制"));
    }
    state.remaining_bytes -= data.len();

    let mut offset = 0usize;
    let n = data.len();
    while offset + HEADER_LEN <= n {
        let plen = u32::from_be_bytes([
            data[offset],
            data[offset + 1],
            data[offset + 2],
            data[offset + 3],
        ]) as usize;
        let hlen = u16::from_be_bytes([data[offset + 4], data[offset + 5]]) as usize;
        let ver = u16::from_be_bytes([data[offset + 6], data[offset + 7]]);
        let op = u32::from_be_bytes([
            data[offset + 8],
            data[offset + 9],
            data[offset + 10],
            data[offset + 11],
        ]);
        if plen < HEADER_LEN || hlen < HEADER_LEN || hlen > plen || offset + plen > n {
            break;
        }
        state.packets += 1;
        if state.packets > state.max_packets {
            return Err(PyValueError::new_err("弹幕帧包含过多协议消息"));
        }
        let body = &data[offset + hlen..offset + plen];
        offset += plen;

        if op == OP_HEARTBEAT_REPLY {
            let popularity = if body.len() >= 4 {
                u32::from_be_bytes([body[0], body[1], body[2], body[3]])
            } else {
                0
            };
            out.push((op, popularity).into_pyobject(py)?);
        } else if op == OP_AUTH_REPLY {
            let text_obj = match std::str::from_utf8(body) {
                Ok(s) => Some(PyString::new(py, s)),
                Err(_) => None,
            };
            out.push((op, text_obj).into_pyobject(py)?);
        } else if op == OP_MESSAGE {
            if ver == 2 || ver == 3 {
                if depth >= state.max_depth {
                    continue;
                }
                let py_body = PyBytes::new(py, body);
                let expanded_any = expand_fn.call1((py_body, ver, state.remaining_bytes))?;
                if expanded_any.is_none() {
                    continue;
                }
                let expanded_bytes = expanded_any.extract::<Bound<'py, PyBytes>>()?;
                decode_packet_buffer(
                    py,
                    expanded_bytes.as_bytes(),
                    depth + 1,
                    state,
                    expand_fn,
                    out,
                )?;
            } else {
                if state.archive_bytes {
                    if std::str::from_utf8(body).is_ok() {
                        // 归档保留未知广播。标志仅决定是否还要展开消息供入库评估。
                        let candidate =
                            may_contain_persistable_cmd(body) || contains_subslice(body, b"\\u");
                        out.push((op, (PyBytes::new(py, body), candidate)).into_pyobject(py)?);
                    }
                    continue;
                }
                // JSON 允许将命令本身写成 Unicode 转义。可能命中时交给标准解析器判定。
                if state.live_events_only
                    && !contains_subslice(body, b"LIVE")
                    && !contains_subslice(body, b"PREPARING")
                    && !contains_subslice(body, b"\\u")
                {
                    continue;
                }
                if state.filter_persistable
                    && !may_contain_persistable_cmd(body)
                    && !contains_subslice(body, b"\\u")
                {
                    continue;
                }
                if state.chat_bytes
                    && state.filter_persistable
                    && !state.live_events_only
                    && (body.starts_with(b"{\"cmd\":\"DANMU_MSG")
                        || body.starts_with(b"{\"cmd\": \"DANMU_MSG"))
                {
                    if std::str::from_utf8(body).is_ok() {
                        out.push((op, PyBytes::new(py, body)).into_pyobject(py)?);
                    }
                } else if let Ok(s) = std::str::from_utf8(body) {
                    out.push((op, PyString::new(py, s)).into_pyobject(py)?);
                }
            }
        }
    }
    Ok(())
}

/// 按 B 站 WebSocket 协议头有界拆解复合帧，返回 `(op, payload)` 列表：
/// - `op == 3`: `(3, popularity_u32)`
/// - `op == 8`: `(8, utf8_str | None)`
/// - `op == 5`: 默认返回 UTF-8 文本，无归档采样可对弹幕传递已验证的字节。
#[pyfunction]
#[pyo3(signature = (data, expand_fn, *, depth=0, max_frame_bytes=8388608, max_decode_bytes=16777216, max_decode_packets=10000, max_decode_depth=8, filter_persistable=false, live_events_only=false, chat_bytes=false, archive_bytes=false))]
#[allow(clippy::too_many_arguments)]
pub fn unpack_bilibili_danmaku_frames<'py>(
    py: Python<'py>,
    data: &[u8],
    expand_fn: &Bound<'py, PyAny>,
    depth: usize,
    max_frame_bytes: usize,
    max_decode_bytes: usize,
    max_decode_packets: usize,
    max_decode_depth: usize,
    filter_persistable: bool,
    live_events_only: bool,
    chat_bytes: bool,
    archive_bytes: bool,
) -> PyResult<Bound<'py, PyList>> {
    if data.len() > max_frame_bytes {
        return Err(PyValueError::new_err("弹幕帧超过大小限制"));
    }
    let mut state = DecodeState {
        remaining_bytes: max_decode_bytes,
        packets: 0,
        max_depth: max_decode_depth,
        max_packets: max_decode_packets,
        filter_persistable,
        live_events_only,
        chat_bytes,
        archive_bytes: archive_bytes && !filter_persistable && !live_events_only,
    };
    let mut out: Vec<Bound<'py, PyTuple>> = Vec::new();
    decode_packet_buffer(py, data, depth, &mut state, expand_fn, &mut out)?;
    PyList::new(py, out)
}

#[inline]
fn fast_ascii_or_cjk_props(cp: u32) -> Option<u8> {
    if cp <= 0x7F {
        let is_space = matches!(cp, 0x09..=0x0D | 0x1C..=0x20);
        let is_cat_c = cp <= 0x1F || cp == 0x7F;
        let mut flags = 0u8;
        if is_space {
            flags |= PROP_IS_SPACE;
        }
        if is_cat_c {
            flags |= PROP_IS_CAT_C;
        }
        return Some(flags);
    }
    if cp == 0x3000 {
        return Some(PROP_IS_SPACE);
    }
    if matches!(cp, 0x3001..=0x303F | 0x4E00..=0x9FFF | 0xFF01..=0xFF60) {
        return Some(0);
    }
    if (0xD800..=0xDFFF).contains(&cp) {
        // UTF-16 孤立代理码点属于 Cs 类别（category.startswith("C") == True，isspace() == False）
        return Some(PROP_IS_CAT_C);
    }
    None
}

fn ensure_rare_ass_props_cached(
    py: Python<'_>,
    unicodedata_cat: &Bound<'_, PyAny>,
    cp: u32,
) -> PyResult<u8> {
    let cache_lock = UNICODE_ASS_CACHE.get_or_init(|| RwLock::new(HashMap::new()));
    if let Some(&flags) = cache_lock.read().unwrap().get(&cp) {
        return Ok(flags);
    }
    let ch = char::from_u32(cp).unwrap();
    let mut buf = [0u8; 4];
    let s = ch.encode_utf8(&mut buf);
    let py_s = PyString::new(py, s);
    let is_space = py_s.call_method0("isspace")?.extract::<bool>()?;
    let cat = unicodedata_cat.call1((&py_s,))?.extract::<String>()?;
    let mut flags = 0u8;
    if is_space {
        flags |= PROP_IS_SPACE;
    }
    if cat.starts_with('C') {
        flags |= PROP_IS_CAT_C;
    }
    cache_lock.write().unwrap().insert(cp, flags);
    Ok(flags)
}

#[inline]
fn lookup_ass_props(cp: u32, rare_map: &HashMap<u32, u8>) -> u8 {
    if let Some(flags) = fast_ascii_or_cjk_props(cp) {
        flags
    } else {
        *rare_map.get(&cp).unwrap_or(&0)
    }
}

#[inline]
fn sanitize_ass_plain_text(
    cps: &[u32],
    max_text: usize,
    rare_map: &HashMap<u32, u8>,
    out_chars: &mut Vec<char>,
) {
    out_chars.clear();
    let mut seen_token = false;
    let mut pending_space = false;

    for &cp in cps {
        let props = lookup_ass_props(cp, rare_map);
        if props & PROP_IS_SPACE != 0 {
            if seen_token {
                pending_space = true;
            }
            continue;
        }
        seen_token = true;
        if pending_space {
            out_chars.push(' ');
            pending_space = false;
        }
        if props & PROP_IS_CAT_C != 0 {
            continue;
        }
        let mapped = match cp {
            0x5C => '＼',
            0x7B => '｛',
            0x7D => '｝',
            _ => match char::from_u32(cp) {
                Some(c) => c,
                None => continue,
            },
        };
        out_chars.push(mapped);
    }

    if max_text > 0 && out_chars.len() > max_text {
        out_chars.truncate(max_text - 1);
        out_chars.push('…');
    }
}

pub(crate) fn subtitle_properties(
    py: Python<'_>,
    words: &[(f64, f64, String)],
) -> PyResult<HashMap<u32, u8>> {
    rare_properties(
        py,
        words.iter().flat_map(|(_, _, s)| s.chars().map(u32::from)),
    )
}

/// 只在首次遇到本批次的少见码点时查询共享缓存，渲染阶段不持有锁。
fn rare_properties(
    py: Python<'_>,
    codepoints: impl Iterator<Item = u32>,
) -> PyResult<HashMap<u32, u8>> {
    let mut flags = HashMap::new();
    let mut category = None;
    for cp in codepoints {
        if fast_ascii_or_cjk_props(cp).is_some() || flags.contains_key(&cp) {
            continue;
        }
        if category.is_none() {
            category = Some(py.import("unicodedata")?.getattr("category")?);
        }
        if let Some(ref lookup) = category {
            flags.insert(cp, ensure_rare_ass_props_cached(py, lookup, cp)?);
        }
    }
    Ok(flags)
}

pub(crate) fn subtitle_events(rows: Vec<(f64, f64, String)>, props: &HashMap<u32, u8>) -> String {
    let mut out = String::with_capacity(rows.len() * 72);
    let mut points = Vec::new();
    let mut clean = Vec::new();
    for (start, end, text) in rows {
        if (end * 100.0).round_ties_even() <= (start * 100.0).round_ties_even() {
            continue;
        }
        points.clear();
        points.extend(text.chars().map(u32::from));
        sanitize_ass_plain_text(&points, 0, props, &mut clean);
        if clean.is_empty() {
            continue;
        }
        out.push_str("Dialogue: 0,");
        write_ass_timestamp(&mut out, start);
        out.push(',');
        write_ass_timestamp(&mut out, end);
        out.push_str(",Default,,0,0,0,,");
        out.extend(clean.iter());
        out.push('\n');
    }
    out
}

#[inline]
fn write_ass_timestamp(out: &mut String, seconds: f64) {
    let ticks = ((seconds * 100.0).round_ties_even() as i64).max(0);
    let hours = ticks / 360_000;
    let rem1 = ticks % 360_000;
    let minutes = rem1 / 6_000;
    let rem2 = rem1 % 6_000;
    let secs = rem2 / 100;
    let centis = rem2 % 100;
    let _ = write!(out, "{hours}:{minutes:02}:{secs:02}.{centis:02}");
}

#[derive(Clone, Copy)]
struct AssMotion {
    start: f64,
    end: f64,
    x1: f64,
    x2: f64,
    width: f64,
}

impl AssMotion {
    fn left(&self, tick: f64) -> f64 {
        self.x1 + (self.x2 - self.x1) * (tick - self.start) / (self.end - self.start)
    }

    fn follows(&self, previous: &Self) -> bool {
        if self.start < previous.start || self.end < previous.end {
            return false;
        }
        // ASS 时间量化到百分之一秒，按重叠区间两端检查入场间距与追尾风险。
        let gap = previous.width + 2.02;
        self.x1 >= previous.left(self.start) + gap && self.left(previous.end) >= previous.x2 + gap
    }
}

/// 面向过程单遍渲染弹幕 ASS 完整文件内容；无可见事件时返回 `None`。
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn render_danmaku_ass_content(
    py: Python<'_>,
    offsets_s: &Bound<'_, PyAny>,
    texts: &Bound<'_, PySequence>,
    duration: f64,
    width: isize,
    height: isize,
    mode: &str,
    font_size_opt: isize,
    max_lines: isize,
    color_hex: &str,
    opacity: f64,
    lifetime: f64,
    max_text: isize,
) -> PyResult<Option<String>> {
    if !(duration > 0.0 && duration <= 900.0) {
        return Err(PyValueError::new_err("弹幕剪辑时长必须在 0~900 秒内"));
    }
    if !(1..=16384).contains(&width) || !(1..=16384).contains(&height) {
        return Err(PyValueError::new_err("弹幕烧录需要有效的画面分辨率"));
    }
    let mode_code: u8 = match mode {
        "scroll" => 0,
        "top" => 1,
        "bottom" => 2,
        _ => return Err(PyValueError::new_err("弹幕模式无效")),
    };
    if !(12..=120).contains(&font_size_opt) || !(1..=20).contains(&max_lines) {
        return Err(PyValueError::new_err("弹幕字号或行数超出范围"));
    }
    if color_hex.len() != 6 || !color_hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(PyValueError::new_err("弹幕颜色必须是六位 RGB 十六进制值"));
    }
    if !(0.0..=1.0).contains(&opacity) {
        return Err(PyValueError::new_err("弹幕不透明度必须在 0~1 之间"));
    }
    if !(2.0..=20.0).contains(&lifetime) {
        return Err(PyValueError::new_err("弹幕显示时长必须在 2~20 秒之间"));
    }
    if max_text <= 0 {
        return Err(PyValueError::new_err("弹幕字数上限必须为正数"));
    }
    let max_text = max_text as usize;

    let off_vec = extract_f64_vec(py, offsets_s)?;
    let n = off_vec.len().min(texts.len()?);
    if !off_vec[..n].iter().all(|v| v.is_finite()) {
        return Err(PyValueError::new_err("弹幕时间必须为有限值"));
    }
    if n == 0 {
        return Ok(None);
    }

    let mut bounds = Vec::with_capacity(n + 1);
    let mut codepoints = Vec::new();
    bounds.push(0);
    for i in 0..n {
        let item = texts.get_item(i)?;
        if !item.is_none() {
            let py_s = item.extract::<Bound<'_, PyString>>()?;
            match py_s.to_str() {
                Ok(s) => codepoints.extend(s.chars().map(u32::from)),
                Err(_) => {
                    let (raw, _) = pystring_utf8_bytes(&py_s)?;
                    codepoints.extend(decode_surrogatepass_codepoints(&raw));
                }
            }
        }
        bounds.push(codepoints.len());
    }
    let rare_snapshot = rare_properties(py, codepoints.iter().copied())?;
    let color_upper = color_hex.to_ascii_uppercase();

    let rendered = crate::profile::detach(py, move || {
        let w_f = width as f64;
        let h_f = height as f64;
        let font_size = (font_size_opt as f64) * h_f / 1080.0;
        let line_height = font_size * 1.4;
        let margin = h_f * 0.03;
        let raw_lines = ((h_f * 0.8 - margin) / line_height).trunc() as isize;
        let lines = max_lines.min(raw_lines.max(1)) as usize;
        let mut lanes: Vec<Option<AssMotion>> = vec![None; lines];

        let alpha = ((1.0 - opacity) * 255.0).round_ties_even() as i64;
        let b_hex = &color_upper[4..6];
        let g_hex = &color_upper[2..4];
        let r_hex = &color_upper[0..2];

        let mut buf = String::with_capacity(512 + n.min(4096) * 96);
        let _ = write!(
            buf,
            "[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n\
             [V4+ Styles]\n\
             Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, \
             Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, \
             Alignment, MarginL, MarginR, MarginV, Encoding\n\
             Style: Danmaku,Microsoft YaHei,{font_size:.2},&H{alpha:02X}{b_hex}{g_hex}{r_hex},&H{alpha:02X}{b_hex}{g_hex}{r_hex},&H{alpha:02X}000000,&H{alpha:02X}000000,\
             0,0,0,0,100,100,0,0,1,1,0,7,0,0,0,1\n\n\
             [Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        );
        let header_end = buf.len();

        let fixed_capacity = ((w_f * 0.94 / font_size).trunc() as isize).max(1) as usize;
        let mut clean_chars: Vec<char> = Vec::with_capacity(128);

        for i in 0..n {
            let row = &codepoints[bounds[i]..bounds[i + 1]];
            if row.is_empty() {
                continue;
            }
            sanitize_ass_plain_text(row, max_text, &rare_snapshot, &mut clean_chars);
            if clean_chars.is_empty() {
                continue;
            }
            let at = off_vec[i];
            let end = duration.min(at + lifetime);
            let begin = at.max(0.0);
            let start_tick = (begin * 100.0).round_ties_even();
            let end_tick = (end * 100.0).round_ties_even();
            if start_tick >= end_tick {
                continue;
            }
            let text_width = font_size * ((clean_chars.len() + 1) as f64);
            let velocity = (w_f + text_width) / lifetime;
            let x1 = w_f - (begin - at) * velocity;
            let x2 = w_f - (end - at) * velocity;
            let motion = AssMotion {
                start: start_tick,
                end: end_tick,
                x1,
                x2,
                width: text_width,
            };
            let mut lane = lanes
                .iter()
                .position(|prev| prev.is_none_or(|p| p.end <= start_tick));
            if lane.is_none() && mode_code == 0 {
                lane = lanes
                    .iter()
                    .position(|prev| prev.as_ref().is_some_and(|p| motion.follows(p)));
            }
            let Some(lane) = lane else {
                continue;
            };
            lanes[lane] = Some(motion);

            buf.push_str("Dialogue: 0,");
            write_ass_timestamp(&mut buf, begin);
            buf.push(',');
            write_ass_timestamp(&mut buf, end);
            buf.push_str(",Danmaku,,0,0,0,,{");

            if mode_code == 0 {
                let y = margin + (lane as f64) * line_height;
                let _ = write!(buf, "\\an7\\move({x1:.2},{y:.2},{x2:.2},{y:.2})\\q2}}");
            } else {
                if clean_chars.len() > fixed_capacity {
                    clean_chars.truncate(fixed_capacity - 1);
                    clean_chars.push('…');
                }
                let y = if mode_code == 2 {
                    h_f * 0.8 - ((lane + 1) as f64) * line_height
                } else {
                    margin + (lane as f64) * line_height
                };
                let cx = w_f / 2.0;
                let _ = write!(buf, "\\an8\\pos({cx:.2},{y:.2})\\q2}}");
            }
            for &ch in &clean_chars {
                buf.push(ch);
            }
            buf.push('\n');
        }

        if buf.len() == header_end {
            None
        } else {
            Some(buf)
        }
    });

    Ok(rendered)
}
