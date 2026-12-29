//! 面向过程 SoA（Struct-of-Arrays）列式热点检测核与高光窗口中心加权弹幕速率核。
//!
//! - `detect_hotspot_ticks_soa`：将长直播数千个 `SignalBucket` 表示为连续 `f64` 列与 `u16` 有效位掩码，
//!   ASR 词项与实体映射为紧凑整数 `u32` Token ID 并通过 O(1) 时间戳计数表（Stamp Table）完成滑窗去重与交集，
//!   在一次 GIL 释放内完成多模态滚动基线、动态权重重归一化与阈值筛选，仅向 Python 返回触发 tick。
//! - `danmaku_center_weighted_rate`：零拷贝计算高光候选窗口中心分段线性加权弹幕速率。

use crate::numeric_audio::{extract_f64_vec, finite_median_in_place, uplift_from_stats};
use crate::text_stats::NoveltyInput;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PySequence, PyString};
use std::collections::HashMap;

pub const BIT_DM_COUNT: u16 = 1 << 0;
pub const BIT_DM_USERS: u16 = 1 << 1;
pub const BIT_DM_REP: u16 = 1 << 2;
pub const BIT_DM_INT: u16 = 1 << 3;
pub const BIT_DM_EMO: u16 = 1 << 4;
pub const BIT_AUD_MEAN: u16 = 1 << 5;
pub const BIT_AUD_PEAK: u16 = 1 << 6;
pub const BIT_AUD_CHG: u16 = 1 << 7;
pub const BIT_AUD_SIL: u16 = 1 << 8;
pub const BIT_AUD_LOC: u16 = 1 << 9;
pub const BIT_SV_INT: u16 = 1 << 10;
pub const BIT_ASR_TEXT: u16 = 1 << 11;
pub const BIT_ASR_KW: u16 = 1 << 12;
pub const BIT_ASR_RATE: u16 = 1 << 13;
pub const BIT_TREND: u16 = 1 << 14;

const HEAT_WEIGHTS: [f64; 5] = [0.38, 0.32, 0.15, 0.10, 0.05];
const CLIP_WEIGHTS: [f64; 5] = [0.25, 0.20, 0.15, 0.30, 0.10];
const SEMANTIC_WEIGHTS: [f64; 3] = [0.70, 0.15, 0.15];

#[inline]
fn clamp01(v: f64) -> f64 {
    if v < 0.0 {
        0.0
    } else if v > 1.0 {
        1.0
    } else {
        v
    }
}

fn robust_uplift_buf(current: f64, values: &[f64], scratch: &mut Vec<f64>) -> PyResult<f64> {
    if !current.is_finite() || values.is_empty() {
        return Ok(0.0);
    }
    scratch.clear();
    scratch.extend(values.iter().copied().filter(|v| v.is_finite()));
    if scratch.is_empty() {
        return Ok(0.0);
    }
    let baseline = finite_median_in_place(scratch);
    if current <= baseline {
        return Ok(0.0);
    }
    for v in scratch.iter_mut() {
        *v = (*v - baseline).abs();
    }
    let mad = finite_median_in_place(scratch);
    uplift_from_stats(current, baseline, mad)
}

#[inline]
fn dynamic_weighted(scores: &[Option<f64>], weights: &[f64]) -> (f64, f64) {
    let mut total_weight = 0.0;
    let mut avail_weight = 0.0;
    let mut weighted_sum = 0.0;
    for (&opt_s, &w_raw) in scores.iter().zip(weights.iter()) {
        let w = w_raw.max(0.0);
        total_weight += w;
        if let Some(s) = opt_s {
            if s.is_finite() && w > 0.0 {
                let cs = clamp01(s);
                avail_weight += w;
                weighted_sum += cs * w;
            }
        }
    }
    if total_weight <= 0.0 || avail_weight <= 0.0 {
        return (0.0, 0.0);
    }
    (
        clamp01(weighted_sum / avail_weight),
        clamp01(avail_weight / total_weight),
    )
}

#[inline]
fn weighted_dm_avg(
    indices: &[usize],
    valid_mask: &[u16],
    bit: u16,
    values: &[f64],
    counts: &[f64],
) -> f64 {
    let mut weighted = 0.0;
    let mut total = 0.0;
    for &idx in indices {
        if valid_mask[idx] & bit == 0 {
            continue;
        }
        let w = counts[idx].max(1.0);
        weighted += values[idx] * w;
        total += w;
    }
    if total > 0.0 {
        weighted / total
    } else {
        0.0
    }
}

struct TokenStampTable {
    cur_stamp: Vec<u32>,
    base_stamp: Vec<u32>,
    generation: u32,
}

impl TokenStampTable {
    fn new(vocab_size: usize) -> Self {
        Self {
            cur_stamp: vec![0; vocab_size],
            base_stamp: vec![0; vocab_size],
            generation: 0,
        }
    }

    fn count_window_overlap(
        &mut self,
        buckets: &[Vec<u32>],
        cur_range: std::ops::Range<usize>,
        base_range: std::ops::Range<usize>,
    ) -> (usize, usize, usize) {
        if self.cur_stamp.is_empty() {
            return (0, 0, 0);
        }
        self.generation = self.generation.wrapping_add(1);
        if self.generation == 0 {
            self.cur_stamp.fill(0);
            self.base_stamp.fill(0);
            self.generation = 1;
        }
        let g = self.generation;
        let mut cur_len = 0usize;
        for idx in cur_range {
            for &tok in &buckets[idx] {
                let slot = &mut self.cur_stamp[tok as usize];
                if *slot != g {
                    *slot = g;
                    cur_len += 1;
                }
            }
        }
        let mut base_len = 0usize;
        let mut common = 0usize;
        for idx in base_range {
            for &tok in &buckets[idx] {
                let t = tok as usize;
                if self.base_stamp[t] != g {
                    self.base_stamp[t] = g;
                    base_len += 1;
                    if self.cur_stamp[t] == g {
                        common += 1;
                    }
                }
            }
        }
        (cur_len, base_len, common)
    }
}

pub type TriggeredTickRow = (
    (usize, usize),
    (
        Option<f64>,
        Option<f64>,
        Option<f64>,
        Option<f64>,
        Option<f64>,
    ),
    (f64, f64, f64, f64, f64),
    (f64, f64, f64),
);

/// 面向过程 SoA 列式热点 tick 扫描内核。
#[pyfunction]
#[pyo3(signature=(valid_mask,dm_count,dm_users,dm_rep,dm_int,dm_emo,rep_msg_ids,msg_vocab_size,aud_mean,aud_peak,aud_chg,aud_sil,aud_loc,sv_int,asr_texts,asr_kw,asr_rate,trend,baseline_count,tick_count,min_baseline_buckets,detection_threshold,visual=None))]
#[allow(clippy::too_many_arguments)]
pub fn detect_hotspot_ticks_soa(
    py: Python<'_>,
    valid_mask: Vec<u16>,
    dm_count: &Bound<'_, PyAny>,
    dm_users: &Bound<'_, PyAny>,
    dm_rep: &Bound<'_, PyAny>,
    dm_int: &Bound<'_, PyAny>,
    dm_emo: &Bound<'_, PyAny>,
    rep_msg_ids: Vec<Vec<u32>>,
    msg_vocab_size: usize,
    aud_mean: &Bound<'_, PyAny>,
    aud_peak: &Bound<'_, PyAny>,
    aud_chg: &Bound<'_, PyAny>,
    aud_sil: &Bound<'_, PyAny>,
    aud_loc: &Bound<'_, PyAny>,
    sv_int: &Bound<'_, PyAny>,
    asr_texts: &Bound<'_, PySequence>,
    asr_kw: &Bound<'_, PyAny>,
    asr_rate: &Bound<'_, PyAny>,
    trend: &Bound<'_, PyAny>,
    baseline_count: usize,
    tick_count: usize,
    min_baseline_buckets: usize,
    detection_threshold: f64,
    visual: Option<Vec<Option<f64>>>,
) -> PyResult<Vec<TriggeredTickRow>> {
    use crate::numeric_audio::extract_f64_vec;
    let dm_count = extract_f64_vec(py, dm_count)?;
    let dm_users = extract_f64_vec(py, dm_users)?;
    let dm_rep = extract_f64_vec(py, dm_rep)?;
    let dm_int = extract_f64_vec(py, dm_int)?;
    let dm_emo = extract_f64_vec(py, dm_emo)?;
    let aud_mean = extract_f64_vec(py, aud_mean)?;
    let aud_peak = extract_f64_vec(py, aud_peak)?;
    let aud_chg = extract_f64_vec(py, aud_chg)?;
    let aud_sil = extract_f64_vec(py, aud_sil)?;
    let aud_loc = extract_f64_vec(py, aud_loc)?;
    let sv_int = extract_f64_vec(py, sv_int)?;
    let asr_kw = extract_f64_vec(py, asr_kw)?;
    let asr_rate = extract_f64_vec(py, asr_rate)?;
    let trend = extract_f64_vec(py, trend)?;
    let n = valid_mask.len();
    if visual
        .as_ref()
        .is_some_and(|v| v.len() != n || v.iter().flatten().any(|s| !(0.0..=1.0).contains(s)))
    {
        return Err(PyValueError::new_err("视觉分数列长度或值无效"));
    }
    if tick_count == 0 {
        return Err(PyValueError::new_err("tick_count 必须大于 0"));
    }
    if dm_count.len() != n
        || dm_users.len() != n
        || dm_rep.len() != n
        || dm_int.len() != n
        || dm_emo.len() != n
        || rep_msg_ids.len() != n
        || aud_mean.len() != n
        || aud_peak.len() != n
        || aud_chg.len() != n
        || aud_sil.len() != n
        || aud_loc.len() != n
        || sv_int.len() != n
        || asr_texts.len()? != n
        || asr_kw.len() != n
        || asr_rate.len() != n
        || trend.len() != n
    {
        return Err(PyValueError::new_err("SoA 列长度不一致"));
    }
    if n <= min_baseline_buckets {
        return Ok(Vec::new());
    }
    // 对外保留词表长度参数，实际空间只取决于输入桶和出现过的消息。
    let _ = msg_vocab_size;
    let baseline_count = baseline_count.min(n);
    let tick_count = tick_count.min(n);

    let mut inputs = Vec::with_capacity(n);
    for &mask in &valid_mask[..n] {
        if mask & BIT_ASR_TEXT == 0 {
            inputs.push(NoveltyInput::default());
            continue;
        }
        let item = asr_texts.get_item(inputs.len())?;
        inputs.push(if item.is_none() {
            NoveltyInput::default()
        } else {
            NoveltyInput::from_python(&item.extract::<Bound<'_, PyString>>()?)?
        });
    }

    let triggered = crate::profile::detach(py, move || {
        // 缺失值必须在计算基线和加权前剔除，保留同一桶中其余可用的观测。
        let mut valid_mask = valid_mask;
        for (bit, column) in [
            (BIT_DM_COUNT, &dm_count),
            (BIT_DM_USERS, &dm_users),
            (BIT_DM_REP, &dm_rep),
            (BIT_DM_INT, &dm_int),
            (BIT_DM_EMO, &dm_emo),
            (BIT_AUD_MEAN, &aud_mean),
            (BIT_AUD_PEAK, &aud_peak),
            (BIT_AUD_CHG, &aud_chg),
            (BIT_AUD_SIL, &aud_sil),
            (BIT_AUD_LOC, &aud_loc),
            (BIT_ASR_KW, &asr_kw),
            (BIT_ASR_RATE, &asr_rate),
        ] {
            for (mask, value) in valid_mask.iter_mut().zip(column.iter()) {
                if !value.is_finite() {
                    *mask &= !bit;
                }
            }
        }
        let asr_nonempty: Vec<_> = inputs.iter().map(NoveltyInput::nonempty).collect();
        // 先在当前批次借用词项切片编号，再释放词表和文本，仅保留滑窗需要的编号。
        let encode = |entities| {
            let mut ids = HashMap::new();
            let mut buckets = Vec::with_capacity(n);
            for input in &inputs {
                let tokens = input.tokens(entities);
                let mut row = Vec::with_capacity(tokens.len());
                for token in tokens {
                    let next = ids.len() as u32;
                    row.push(*ids.entry(token).or_insert(next));
                }
                buckets.push(row);
            }
            (buckets, ids.len())
        };
        let (bucket_lex_ids, lex_vocab_len) = encode(false);
        let (bucket_ent_ids, ent_vocab_len) = encode(true);
        drop(inputs);
        let mut out: Vec<TriggeredTickRow> = Vec::new();
        let mut lex_stamps = TokenStampTable::new(lex_vocab_len);
        let mut ent_stamps = TokenStampTable::new(ent_vocab_len);
        let mut last_seen: HashMap<u32, usize> = HashMap::new();

        let mut observed_cur: Vec<usize> = Vec::with_capacity(tick_count);
        let mut history_base: Vec<usize> = Vec::with_capacity(baseline_count);
        let mut hist_buf_1: Vec<f64> = Vec::with_capacity(baseline_count);
        let mut hist_buf_2: Vec<f64> = Vec::with_capacity(baseline_count);
        let mut scratch: Vec<f64> = Vec::with_capacity(baseline_count);

        let mut index = min_baseline_buckets;
        while index < n {
            let cur_end = index.saturating_add(tick_count).min(n);
            let base_start = index.saturating_sub(baseline_count);
            let base_len = index - base_start;
            if base_len < min_baseline_buckets {
                index = cur_end;
                continue;
            }
            let cur_len = cur_end - index;

            // 1. Danmaku 模态分
            observed_cur.clear();
            for i in index..cur_end {
                if valid_mask[i] & BIT_DM_COUNT != 0 {
                    observed_cur.push(i);
                }
            }
            let dm_score = if observed_cur.is_empty() {
                None
            } else {
                let scale = observed_cur.len() as f64;
                history_base.clear();
                for j in base_start..index {
                    if valid_mask[j] & BIT_DM_COUNT != 0 {
                        history_base.push(j);
                    }
                }
                let mut user_cur_cnt = 0usize;
                let mut user_cur_sum = 0.0;
                for &i in &observed_cur {
                    if valid_mask[i] & BIT_DM_USERS != 0 {
                        user_cur_cnt += 1;
                        user_cur_sum += dm_users[i];
                    }
                }
                let mut burst = 0.0;
                if history_base.len() >= min_baseline_buckets {
                    let cur_dm_sum: f64 = observed_cur.iter().map(|&i| dm_count[i]).sum();
                    hist_buf_1.clear();
                    for &j in &history_base {
                        hist_buf_1.push(dm_count[j] * scale);
                    }
                    let c_uplift = robust_uplift_buf(cur_dm_sum, &hist_buf_1, &mut scratch)?;

                    let u_uplift = if user_cur_cnt > 0 {
                        hist_buf_2.clear();
                        let u_scale = user_cur_cnt as f64;
                        for &j in &history_base {
                            if valid_mask[j] & BIT_DM_USERS != 0 {
                                hist_buf_2.push(dm_users[j] * u_scale);
                            }
                        }
                        if hist_buf_2.len() >= min_baseline_buckets {
                            robust_uplift_buf(user_cur_sum, &hist_buf_2, &mut scratch)?
                        } else {
                            0.0
                        }
                    } else {
                        0.0
                    };

                    let vel_score = if base_len >= cur_len {
                        let prev_start = index - cur_len;
                        let all_dm_present =
                            (prev_start..cur_end).all(|k| valid_mask[k] & BIT_DM_COUNT != 0);
                        if all_dm_present {
                            let prior: f64 = (prev_start..index).map(|k| dm_count[k]).sum();
                            let delta = cur_dm_sum - prior;
                            clamp01((delta.max(0.0) / prior.max(1.0)) / 2.0)
                        } else {
                            0.0
                        }
                    } else {
                        0.0
                    };
                    burst = c_uplift.max(u_uplift).max(vel_score);
                }
                let rep =
                    weighted_dm_avg(&observed_cur, &valid_mask, BIT_DM_REP, &dm_rep, &dm_count);
                let inten =
                    weighted_dm_avg(&observed_cur, &valid_mask, BIT_DM_INT, &dm_int, &dm_count);
                let emo =
                    weighted_dm_avg(&observed_cur, &valid_mask, BIT_DM_EMO, &dm_emo, &dm_count);
                let intrinsic = (rep + inten + emo) / 3.0;
                Some(clamp01(burst * 0.70 + intrinsic * 0.30))
            };

            // 2. Audio 模态分
            let mut cur_aud_mean_sum = 0.0;
            let mut cur_aud_mean_cnt = 0usize;
            for i in index..cur_end {
                if valid_mask[i] & BIT_AUD_MEAN != 0 {
                    cur_aud_mean_sum += aud_mean[i];
                    cur_aud_mean_cnt += 1;
                }
            }
            let audio_score = if cur_aud_mean_cnt == 0 {
                None
            } else {
                hist_buf_1.clear();
                for j in base_start..index {
                    if valid_mask[j] & BIT_AUD_MEAN != 0 {
                        hist_buf_1.push(aud_mean[j]);
                    }
                }
                if hist_buf_1.is_empty() {
                    Some(0.0)
                } else {
                    let current_mean = cur_aud_mean_sum / (cur_aud_mean_cnt as f64);
                    let u_mean = robust_uplift_buf(current_mean, &hist_buf_1, &mut scratch)?;

                    let current_peak = (index..cur_end)
                        .map(|i| {
                            if valid_mask[i] & BIT_AUD_PEAK != 0 {
                                aud_peak[i]
                            } else {
                                0.0
                            }
                        })
                        .reduce(|a, b| if b > a { b } else { a })
                        .unwrap_or(0.0);
                    hist_buf_1.clear();
                    for j in base_start..index {
                        if valid_mask[j] & BIT_AUD_PEAK != 0 {
                            hist_buf_1.push(aud_peak[j]);
                        }
                    }
                    let u_peak = robust_uplift_buf(current_peak, &hist_buf_1, &mut scratch)?;

                    let current_chg = (index..cur_end)
                        .map(|i| {
                            if valid_mask[i] & BIT_AUD_CHG != 0 {
                                aud_chg[i]
                            } else {
                                0.0
                            }
                        })
                        .reduce(|a, b| if b > a { b } else { a })
                        .unwrap_or(0.0);
                    hist_buf_1.clear();
                    for j in base_start..index {
                        if valid_mask[j] & BIT_AUD_CHG != 0 {
                            hist_buf_1.push(aud_chg[j]);
                        }
                    }
                    let u_chg = robust_uplift_buf(current_chg, &hist_buf_1, &mut scratch)?;

                    let current_loc = (index..cur_end)
                        .map(|i| {
                            if valid_mask[i] & BIT_AUD_LOC != 0 {
                                aud_loc[i]
                            } else {
                                0.0
                            }
                        })
                        .reduce(|a, b| if b > a { b } else { a })
                        .unwrap_or(0.0);
                    hist_buf_1.clear();
                    for j in base_start..index {
                        if valid_mask[j] & BIT_AUD_LOC != 0 {
                            hist_buf_1.push(aud_loc[j]);
                        }
                    }
                    let u_loc = robust_uplift_buf(current_loc, &hist_buf_1, &mut scratch)?;

                    let mut sil_sum = 0.0;
                    let mut sil_cnt = 0usize;
                    for i in index..cur_end {
                        if valid_mask[i] & BIT_AUD_SIL != 0 {
                            sil_sum += aud_sil[i];
                            sil_cnt += 1;
                        }
                    }
                    hist_buf_1.clear();
                    for j in base_start..index {
                        if valid_mask[j] & BIT_AUD_SIL != 0 && aud_sil[j].is_finite() {
                            hist_buf_1.push(aud_sil[j]);
                        }
                    }
                    let sil_change = if sil_cnt > 0 && !hist_buf_1.is_empty() {
                        let base_med = finite_median_in_place(&mut hist_buf_1);
                        clamp01(((sil_sum / (sil_cnt as f64)) - base_med).abs() * 2.0)
                    } else {
                        0.0
                    };

                    Some(clamp01(
                        u_mean * 0.25
                            + u_peak * 0.30
                            + u_chg * 0.20
                            + u_loc * 0.15
                            + sil_change * 0.10,
                    ))
                }
            };

            // 3. SenseVoice 模态分
            let mut sv_score: Option<f64> = None;
            for i in index..cur_end {
                if valid_mask[i] & BIT_SV_INT != 0 && sv_int[i].is_finite() {
                    sv_score = Some(match sv_score {
                        Some(prev) if prev >= sv_int[i] => prev,
                        _ => sv_int[i],
                    });
                }
            }

            // 4. ASR 模态分 + O(1) Token-ID 滑窗新颖度
            let has_cur_asr = (index..cur_end).any(|i| valid_mask[i] & BIT_ASR_TEXT != 0);
            let mut sem_novelty = 0.0;
            let mut topic_chg = 0.0;
            let mut ent_chg = 0.0;
            let asr_score = if !has_cur_asr {
                None
            } else {
                let any_text = (index..cur_end).any(|i| asr_nonempty[i]);
                let (cur_l, base_l, com_l) = lex_stamps.count_window_overlap(
                    &bucket_lex_ids,
                    index..cur_end,
                    base_start..index,
                );
                let union_l = cur_l + base_l - com_l;
                sem_novelty = if cur_l > 0 {
                    ((cur_l - com_l) as f64) / (cur_l as f64)
                } else {
                    0.0
                };
                topic_chg = if union_l > 0 {
                    1.0 - (com_l as f64) / (union_l as f64)
                } else {
                    0.0
                };
                let (cur_e, _base_e, com_e) = ent_stamps.count_window_overlap(
                    &bucket_ent_ids,
                    index..cur_end,
                    base_start..index,
                );
                ent_chg = if cur_e > 0 {
                    ((cur_e - com_e) as f64) / (cur_e as f64)
                } else {
                    0.0
                };

                if !any_text {
                    Some(0.0)
                } else {
                    let kw_score = (index..cur_end)
                        .map(|i| {
                            if valid_mask[i] & BIT_ASR_KW != 0 {
                                asr_kw[i]
                            } else {
                                0.0
                            }
                        })
                        .reduce(|a, b| if b > a { b } else { a })
                        .unwrap_or(0.0);
                    let rate_sum: f64 = (index..cur_end)
                        .map(|i| {
                            if valid_mask[i] & BIT_ASR_RATE != 0 {
                                asr_rate[i]
                            } else {
                                0.0
                            }
                        })
                        .sum();
                    let cur_rate = rate_sum / (cur_len as f64);
                    hist_buf_1.clear();
                    for j in base_start..index {
                        if valid_mask[j] & BIT_ASR_RATE != 0 {
                            hist_buf_1.push(asr_rate[j]);
                        }
                    }
                    let rate_uplift = robust_uplift_buf(cur_rate, &hist_buf_1, &mut scratch)?;
                    Some(clamp01(
                        sem_novelty * 0.25
                            + kw_score * 0.25
                            + ent_chg * 0.15
                            + topic_chg * 0.20
                            + rate_uplift * 0.15,
                    ))
                }
            };

            // 5. Trend 模态分
            let mut tr_score: Option<f64> = None;
            for i in index..cur_end {
                if valid_mask[i] & BIT_TREND != 0 && trend[i].is_finite() {
                    tr_score = Some(match tr_score {
                        Some(prev) if prev >= trend[i] => prev,
                        _ => trend[i],
                    });
                }
            }

            // 6. 动态归一化综合评分与阈值判定
            let modalities = [dm_score, audio_score, sv_score, asr_score, tr_score]
                .map(|score| score.filter(|v| v.is_finite()));
            let [dm_score, audio_score, sv_score, asr_score, tr_score] = modalities;
            let vision = visual
                .as_ref()
                .and_then(|v| v[index..cur_end].iter().flatten().copied().reduce(f64::max))
                .filter(|score| *score > 0.0);
            let weighted = |weights: &[f64; 5], extra: f64| {
                if vision.is_none() {
                    return dynamic_weighted(&modalities, weights);
                }
                let [a, b, c, d, e] = *weights;
                dynamic_weighted(
                    &[dm_score, audio_score, sv_score, asr_score, tr_score, vision],
                    &[a, b, c, d, e, extra],
                )
            };
            let (heat_score, evidence_coverage) = weighted(&HEAT_WEIGHTS, 0.30);
            let (clip_score, _) = weighted(&CLIP_WEIGHTS, 0.20);

            let dm_sem_score = if observed_cur.is_empty() {
                None
            } else {
                let mut total_msgs = 0usize;
                let mut unique_msgs = 0usize;
                for &i in &observed_cur {
                    for &mid in &rep_msg_ids[i] {
                        total_msgs += 1;
                        if last_seen.insert(mid, index) != Some(index) {
                            unique_msgs += 1;
                        }
                    }
                }
                if total_msgs == 0 {
                    None
                } else {
                    let uniq_ratio = (unique_msgs as f64) / (total_msgs as f64);
                    let inten =
                        weighted_dm_avg(&observed_cur, &valid_mask, BIT_DM_INT, &dm_int, &dm_count);
                    Some(clamp01(uniq_ratio * 0.40 + inten * 0.60))
                }
            };

            let sem_modalities = [asr_score, tr_score, dm_sem_score];
            let (semantic_confidence, _) = dynamic_weighted(&sem_modalities, &SEMANTIC_WEIGHTS);

            let strongest =
                modalities
                    .iter()
                    .filter_map(|&s| s)
                    .fold(0.0_f64, |a, b| if b > a { b } else { a });
            let trigger_score = heat_score
                .max(clip_score)
                .max(strongest.max(vision.unwrap_or(0.0)) * 0.70);

            if trigger_score >= detection_threshold {
                out.push((
                    (index, cur_end),
                    (dm_score, audio_score, sv_score, asr_score, tr_score),
                    (
                        heat_score,
                        clip_score,
                        semantic_confidence,
                        evidence_coverage,
                        trigger_score,
                    ),
                    (sem_novelty, topic_chg, ent_chg),
                ));
            }

            index = cur_end;
        }
        Ok(out)
    });

    triggered
}

/// 计算高光候选窗口中心分段线性加权弹幕速率。
#[pyfunction]
#[pyo3(signature = (offsets_s, values, center_s, window_seconds, radius_s=30.0, peak_weight=3.0))]
pub fn danmaku_center_weighted_rate(
    py: Python<'_>,
    offsets_s: &Bound<'_, PyAny>,
    values: &Bound<'_, PyAny>,
    center_s: f64,
    window_seconds: f64,
    radius_s: f64,
    peak_weight: f64,
) -> PyResult<f64> {
    if window_seconds <= 0.0 || !window_seconds.is_finite() {
        return Ok(0.0);
    }
    let off_vec = extract_f64_vec(py, offsets_s)?;
    let val_vec = extract_f64_vec(py, values)?;
    let size = off_vec.len().min(val_vec.len());
    if size == 0 {
        return Ok(0.0);
    }
    let rate = crate::profile::detach(py, move || {
        let mut weighted_sum = 0.0;
        let span = peak_weight - 1.0;
        for i in 0..size {
            let dist = (off_vec[i] - center_s).abs();
            let w = if radius_s > 0.0 && dist <= radius_s {
                1.0 + span * (1.0 - dist / radius_s)
            } else {
                1.0
            };
            weighted_sum += val_vec[i] * w;
        }
        weighted_sum / window_seconds
    });
    Ok(rate)
}
