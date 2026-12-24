use pyo3::marker::Ungil;
use pyo3::prelude::*;
use std::cell::Cell;
use std::time::Instant;

thread_local! {
    // 仅统计主动启用的调用线程，业务线程不读取时钟。
    static DETACHED_NS: Cell<Option<u128>> = const { Cell::new(None) };
}

/// 开始新一轮统计或停止计时，返回上一轮累计的无 GIL 计算时间。
#[pyfunction]
pub fn _profile_detach(enabled: bool) -> Option<u128> {
    DETACHED_NS.with(|total| total.replace(enabled.then_some(0)))
}

#[inline]
pub fn detach<T: Ungil, F: Send + FnOnce() -> T>(py: Python<'_>, work: F) -> T {
    py.detach(move || {
        DETACHED_NS.with(|total| {
            let Some(previous) = total.get() else {
                return work();
            };
            let started = Instant::now();
            let result = work();
            total.set(Some(previous + started.elapsed().as_nanos()));
            result
        })
    })
}
