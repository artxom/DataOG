//! Real-time atomic telemetry counters, 2-second rolling throughput calculator,
//! real OS RSS memory sampling, and 200ms background progress ticker.

use crate::protocol::Emitter;
use serde_json::json;
use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

#[derive(Clone)]
pub struct Telemetry {
    started: Instant,
    rows_read: Arc<AtomicU64>,
    rows_written: Arc<AtomicU64>,
    bytes_read: Arc<AtomicU64>,
    bytes_written: Arc<AtomicU64>,
    in_flight_bytes: Arc<AtomicI64>,
    spilled_bytes: Arc<AtomicI64>,
    active_readers: Arc<AtomicUsize>,
    active_writers: Arc<AtomicUsize>,
    queue_depth: Arc<AtomicUsize>,
    files_written: Arc<AtomicU64>,
    route_mode: Arc<Mutex<String>>,
    phase: Arc<Mutex<String>>,
    phase_detail: Arc<Mutex<String>>,
    peak_rss_x10: Arc<AtomicU64>,
    peak_buffer_x10: Arc<AtomicU64>,
    peak_spill_x10: Arc<AtomicU64>,
    stopped: Arc<AtomicBool>,
    stop_signal: Arc<(Mutex<bool>, Condvar)>,
}

impl Telemetry {
    pub fn new() -> Self {
        Self {
            started: Instant::now(),
            rows_read: Arc::new(AtomicU64::new(0)),
            rows_written: Arc::new(AtomicU64::new(0)),
            bytes_read: Arc::new(AtomicU64::new(0)),
            bytes_written: Arc::new(AtomicU64::new(0)),
            in_flight_bytes: Arc::new(AtomicI64::new(0)),
            spilled_bytes: Arc::new(AtomicI64::new(0)),
            active_readers: Arc::new(AtomicUsize::new(0)),
            active_writers: Arc::new(AtomicUsize::new(0)),
            queue_depth: Arc::new(AtomicUsize::new(0)),
            files_written: Arc::new(AtomicU64::new(0)),
            route_mode: Arc::new(Mutex::new(String::new())),
            phase: Arc::new(Mutex::new("preparing".to_string())),
            phase_detail: Arc::new(Mutex::new("正在初始化 Rust 极速引擎...".to_string())),
            peak_rss_x10: Arc::new(AtomicU64::new(0)),
            peak_buffer_x10: Arc::new(AtomicU64::new(0)),
            peak_spill_x10: Arc::new(AtomicU64::new(0)),
            stopped: Arc::new(AtomicBool::new(false)),
            stop_signal: Arc::new((Mutex::new(false), Condvar::new())),
        }
    }

    pub fn peak_rss_mb(&self) -> f64 {
        self.peak_rss_x10.load(Ordering::Relaxed) as f64 / 10.0
    }

    pub fn peak_buffer_mb(&self) -> f64 {
        self.peak_buffer_x10.load(Ordering::Relaxed) as f64 / 10.0
    }

    pub fn peak_spill_mb(&self) -> f64 {
        self.peak_spill_x10.load(Ordering::Relaxed) as f64 / 10.0
    }

    fn update_peak(slot: &AtomicU64, mb: f64) {
        let val = (mb.max(0.0) * 10.0).round() as u64;
        let mut cur = slot.load(Ordering::Relaxed);
        while val > cur {
            match slot.compare_exchange_weak(cur, val, Ordering::Relaxed, Ordering::Relaxed) {
                Ok(_) => break,
                Err(v) => cur = v,
            }
        }
    }

    pub fn set_phase(&self, phase: &str, detail: &str) {
        if let Ok(mut p) = self.phase.lock() {
            *p = phase.to_string();
        }
        if let Ok(mut d) = self.phase_detail.lock() {
            *d = detail.to_string();
        }
    }

    #[inline]
    pub fn add_read(&self, rows: u64, bytes: u64) {
        self.rows_read.fetch_add(rows, Ordering::Relaxed);
        self.bytes_read.fetch_add(bytes, Ordering::Relaxed);
    }

    #[inline]
    pub fn add_read_bytes(&self, bytes: u64) {
        self.bytes_read.fetch_add(bytes, Ordering::Relaxed);
    }

    #[inline]
    pub fn add_read_rows(&self, rows: u64) {
        self.rows_read.fetch_add(rows, Ordering::Relaxed);
    }

    #[inline]
    pub fn add_written(&self, rows: u64, bytes: u64) {
        self.rows_written.fetch_add(rows, Ordering::Relaxed);
        self.bytes_written.fetch_add(bytes, Ordering::Relaxed);
    }

    #[inline]
    pub fn add_written_bytes(&self, bytes: u64) {
        self.bytes_written.fetch_add(bytes, Ordering::Relaxed);
    }

    #[inline]
    pub fn add_written_rows(&self, rows: u64) {
        self.rows_written.fetch_add(rows, Ordering::Relaxed);
    }

    #[inline]
    pub fn add_in_flight(&self, delta: i64) -> i64 {
        let prev = self.in_flight_bytes.fetch_add(delta, Ordering::Relaxed);
        let next = prev + delta;
        if next < 0 {
            self.in_flight_bytes.store(0, Ordering::Relaxed);
            0
        } else {
            next
        }
    }

    #[inline]
    pub fn in_flight(&self) -> u64 {
        self.in_flight_bytes.load(Ordering::Relaxed).max(0) as u64
    }

    #[inline]
    pub fn add_spilled(&self, delta: i64) -> i64 {
        let prev = self.spilled_bytes.fetch_add(delta, Ordering::Relaxed);
        let next = prev + delta;
        if next < 0 {
            self.spilled_bytes.store(0, Ordering::Relaxed);
            0
        } else {
            next
        }
    }

    #[inline]
    pub fn spilled(&self) -> u64 {
        self.spilled_bytes.load(Ordering::Relaxed).max(0) as u64
    }

    #[inline]
    pub fn inc_readers(&self) {
        self.active_readers.fetch_add(1, Ordering::Relaxed);
    }

    #[inline]
    pub fn dec_readers(&self) {
        let mut cur = self.active_readers.load(Ordering::Relaxed);
        while cur > 0 {
            match self.active_readers.compare_exchange_weak(
                cur,
                cur - 1,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => break,
                Err(v) => cur = v,
            }
        }
    }

    #[inline]
    pub fn inc_writers(&self) {
        self.active_writers.fetch_add(1, Ordering::Relaxed);
    }

    #[inline]
    pub fn dec_writers(&self) {
        let mut cur = self.active_writers.load(Ordering::Relaxed);
        while cur > 0 {
            match self.active_writers.compare_exchange_weak(
                cur,
                cur - 1,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => break,
                Err(v) => cur = v,
            }
        }
    }

    #[inline]
    pub fn set_queue_depth(&self, depth: usize) {
        self.queue_depth.store(depth, Ordering::Relaxed);
    }

    #[inline]
    pub fn inc_files_written(&self) -> u64 {
        self.files_written.fetch_add(1, Ordering::Relaxed) + 1
    }

    #[inline]
    pub fn files_written(&self) -> u64 {
        self.files_written.load(Ordering::Relaxed)
    }

    pub fn set_route_mode(&self, mode: &str) {
        if let Ok(mut r) = self.route_mode.lock() {
            *r = mode.to_string();
        }
    }

    pub fn route_mode(&self) -> String {
        self.route_mode
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default()
    }

    pub fn elapsed_ms(&self) -> u64 {
        self.started.elapsed().as_millis() as u64
    }

    #[allow(dead_code)]
    pub fn rows_written(&self) -> u64 {
        self.rows_written.load(Ordering::Relaxed)
    }

    #[allow(dead_code)]
    pub fn bytes_written(&self) -> u64 {
        self.bytes_written.load(Ordering::Relaxed)
    }

    pub fn rows_read(&self) -> u64 {
        self.rows_read.load(Ordering::Relaxed)
    }

    pub fn bytes_read(&self) -> u64 {
        self.bytes_read.load(Ordering::Relaxed)
    }

    pub fn stop(&self) {
        self.stopped.store(true, Ordering::SeqCst);
        let (mtx, cv) = &*self.stop_signal;
        if let Ok(mut flag) = mtx.lock() {
            *flag = true;
            cv.notify_all();
        }
    }

    /// Spawn a dedicated 200ms telemetry emitter thread that NEVER stalls even during commits/waits.
    #[allow(dead_code)]
    pub fn spawn_emitter(&self, emitter: Emitter) -> thread::JoinHandle<()> {
        self.spawn_emitter_with_diag(emitter, false, 1000, "")
    }

    /// Spawn 200ms progress emitter with optional periodic `diag_telemetry` time-series sampling.
    pub fn spawn_emitter_with_diag(
        &self,
        emitter: Emitter,
        diag_enabled: bool,
        diag_sample_interval_ms: u64,
        table_key: &str,
    ) -> thread::JoinHandle<()> {
        let t = self.clone();
        let table_key_owned = table_key.to_string();
        let sample_every = Duration::from_millis(diag_sample_interval_ms.clamp(250, 10_000));
        thread::spawn(move || {
            let mut write_window: VecDeque<(Instant, u64, u64)> = VecDeque::with_capacity(32);
            let mut read_window: VecDeque<(Instant, u64, u64)> = VecDeque::with_capacity(32);
            let t0 = Instant::now();
            let mut last_diag_sample = t0.checked_sub(sample_every).unwrap_or(t0);
            write_window.push_back((t0, 0, 0));
            read_window.push_back((t0, 0, 0));

            let sample_rate = |win: &mut VecDeque<(Instant, u64, u64)>,
                               now: Instant,
                               bytes: u64,
                               rows: u64,
                               is_active: bool|
             -> (f64, f64) {
                win.push_back((now, bytes, rows));
                while win.len() > 2 {
                    if let Some((front_ts, _, _)) = win.front() {
                        let age = now.duration_since(*front_ts);
                        if age > Duration::from_millis(5000) {
                            // Keep one pre-plateau anchor up to 45s while I/O is actively executing a multi-second
                            // batch (e.g. Spark/Inceptor 30,000-row / 8MB commit) so throughput decays smoothly instead of
                            // snapping falsely to 0.0 MB/s between commits; drops honestly to 0.0 after 45s stall.
                            let next_is_plateau = win.get(1).map(|(_, nb, _)| *nb == bytes).unwrap_or(false);
                            if is_active && next_is_plateau && age <= Duration::from_secs(45) {
                                break;
                            }
                            win.pop_front();
                            continue;
                        }
                    }
                    break;
                }
                if let Some((old_ts, old_b, old_r)) = win.front() {
                    let dt = now.duration_since(*old_ts).as_secs_f64();
                    if dt >= 0.15 {
                        let db = bytes.saturating_sub(*old_b) as f64;
                        let dr = rows.saturating_sub(*old_r) as f64;
                        return ((db / (1024.0 * 1024.0)) / dt, dr / dt);
                    }
                }
                (0.0, 0.0)
            };

            let mut emit_tick = |force_diag: bool| {
                let now = Instant::now();
                let r_written = t.rows_written.load(Ordering::Relaxed);
                let b_written = t.bytes_written.load(Ordering::Relaxed);
                let r_read = t.rows_read.load(Ordering::Relaxed);
                let b_read = t.bytes_read.load(Ordering::Relaxed);
                let in_flight = t.in_flight();
                let act_readers = t.active_readers.load(Ordering::Relaxed);
                let act_writers = t.active_writers.load(Ordering::Relaxed);

                // Maintain independent monotonic write & read rolling windows (never drops to 0 on transition!)
                let (w_mb_s, w_rows_s) = sample_rate(&mut write_window, now, b_written, r_written, act_writers > 0);
                let (r_mb_s, r_rows_s) = sample_rate(&mut read_window, now, b_read, r_read, act_readers > 0);
                let (mb_per_sec, rows_per_sec) = if b_written > 0 {
                    (w_mb_s, if w_rows_s > 0.0 { w_rows_s } else { r_rows_s })
                } else {
                    (r_mb_s, r_rows_s)
                };

                let eff_bytes = if b_written > 0 { b_written } else { b_read };
                let elapsed_ms = t.elapsed_ms();
                let avg_mb_s = (eff_bytes as f64 / (1024.0 * 1024.0)) / (elapsed_ms.max(50) as f64 / 1000.0);
                let rss_mb = current_process_rss_mb();
                let buf_mb = in_flight as f64 / (1024.0 * 1024.0);
                let spill_mb = t.spilled() as f64 / (1024.0 * 1024.0);
                Self::update_peak(&t.peak_rss_x10, rss_mb);
                Self::update_peak(&t.peak_buffer_x10, buf_mb);
                Self::update_peak(&t.peak_spill_x10, spill_mb);
                let mem_mb = rss_mb.max(buf_mb);

                let phase = t.phase.lock().map(|g| g.clone()).unwrap_or_default();
                let phase_detail = t.phase_detail.lock().map(|g| g.clone()).unwrap_or_default();
                let route_mode = t.route_mode();
                let files_written = t.files_written();
                let q_depth = t.queue_depth.load(Ordering::Relaxed);
                let mb_s_r = (mb_per_sec * 10000.0).round() / 10000.0;
                let rps_u = rows_per_sec.round() as u64;
                let avg_mb_r = (avg_mb_s * 10000.0).round() / 10000.0;
                let mem_r = (mem_mb * 10.0).round() / 10.0;
                let buf_r = (buf_mb * 10.0).round() / 10.0;
                let spill_r = (spill_mb * 10.0).round() / 10.0;
                let rss_r = (rss_mb * 10.0).round() / 10.0;

                emitter.emit(&json!({
                    "event": "progress",
                    "rows_done": r_written,
                    "rows_written": r_written,
                    "rows_read": r_read,
                    "bytes_done": b_written,
                    "bytes_written": b_written,
                    "bytes_read": b_read,
                    "files_written": files_written,
                    "route_mode": route_mode,
                    "mb_per_sec": mb_s_r,
                    "rows_per_sec": rps_u,
                    "avg_mb_per_sec": avg_mb_r,
                    "mem_mb": mem_r,
                    "buffer_mb": buf_r,
                    "spill_mb": spill_r,
                    "rss_mb": rss_r,
                    "active_readers": act_readers,
                    "active_writers": act_writers,
                    "queue_depth": q_depth,
                    "elapsed_ms": elapsed_ms,
                    "phase": phase,
                    "phase_detail": phase_detail,
                }));

                if diag_enabled && (force_diag || now.duration_since(last_diag_sample) >= sample_every) {
                    last_diag_sample = now;
                    emitter.emit(&json!({
                        "event": "diag_telemetry",
                        "t_ms": elapsed_ms,
                        "source": "rust",
                        "table_key": table_key_owned,
                        "phase": phase,
                        "rows_read": r_read,
                        "rows_done": r_written,
                        "bytes_read": b_read,
                        "bytes_done": b_written,
                        "mb_per_sec": mb_s_r,
                        "rows_per_sec": rps_u,
                        "active_readers": act_readers,
                        "active_writers": act_writers,
                        "queue_depth": q_depth,
                        "buffer_mb": buf_r,
                        "rss_mb": rss_r,
                        "spill_mb": spill_r,
                    }));
                }
            };

            let (mtx, cv) = &*t.stop_signal;
            while !t.stopped.load(Ordering::Relaxed) {
                let stop_now = match mtx.lock() {
                    Ok(guard) => {
                        if *guard {
                            true
                        } else {
                            let (ng, _) = cv
                                .wait_timeout(guard, Duration::from_millis(200))
                                .unwrap_or_else(|e| e.into_inner());
                            *ng
                        }
                    }
                    Err(_) => {
                        thread::sleep(Duration::from_millis(200));
                        t.stopped.load(Ordering::Relaxed)
                    }
                };
                if stop_now || t.stopped.load(Ordering::Relaxed) {
                    break;
                }
                emit_tick(false);
            }
            // Final accurate flush before ticker exits so UI/diagnostics see exact completed rows & R0/W0/buf=0.
            emit_tick(true);
        })
    }
}

/// Sample actual current process Resident Set Size (RSS) in MB without heavy external crates.
pub fn current_process_rss_mb() -> f64 {
    #[cfg(target_os = "macos")]
    {
        // Use mach_task_info (MACH_TASK_BASIC_INFO) on macOS for exact current RSS (not peak!).
        #[repr(C)]
        struct MachTaskBasicInfo {
            virtual_size: u64,
            resident_size: u64,
            resident_size_max: u64,
            user_time: [i32; 2],
            system_time: [i32; 2],
            policy: i32,
            suspend_count: i32,
        }
        extern "C" {
            fn mach_task_self() -> u32;
            fn task_info(
                target_task: u32,
                flavor: u32,
                task_info_out: *mut MachTaskBasicInfo,
                task_info_out_cnt: *mut u32,
            ) -> i32;
        }
        const MACH_TASK_BASIC_INFO: u32 = 20;
        let mut info = MachTaskBasicInfo {
            virtual_size: 0,
            resident_size: 0,
            resident_size_max: 0,
            user_time: [0, 0],
            system_time: [0, 0],
            policy: 0,
            suspend_count: 0,
        };
        let mut count = (std::mem::size_of::<MachTaskBasicInfo>() / std::mem::size_of::<u32>()) as u32;
        let kr = unsafe { task_info(mach_task_self(), MACH_TASK_BASIC_INFO, &mut info, &mut count) };
        if kr == 0 && info.resident_size > 0 {
            return info.resident_size as f64 / (1024.0 * 1024.0);
        }
        0.0
    }
    #[cfg(target_os = "linux")]
    {
        if let Ok(s) = std::fs::read_to_string("/proc/self/statm") {
            let mut parts = s.split_whitespace();
            let _total = parts.next();
            if let Some(rss_pages) = parts.next().and_then(|v| v.parse::<u64>().ok()) {
                let page_size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) }.max(4096) as u64;
                return (rss_pages * page_size) as f64 / (1024.0 * 1024.0);
            }
        }
        0.0
    }
    #[cfg(target_os = "windows")]
    {
        #[repr(C)]
        struct ProcessMemoryCounters {
            cb: u32,
            page_fault_count: u32,
            peak_working_set_size: usize,
            working_set_size: usize,
            quota_peak_paged_pool_usage: usize,
            quota_paged_pool_usage: usize,
            quota_peak_non_paged_pool_usage: usize,
            quota_non_paged_pool_usage: usize,
            pagefile_usage: usize,
            peak_pagefile_usage: usize,
        }
        #[link(name = "kernel32")]
        extern "system" {
            fn GetCurrentProcess() -> isize;
            fn K32GetProcessMemoryInfo(
                process: isize,
                ppsmemcounters: *mut ProcessMemoryCounters,
                cb: u32,
            ) -> i32;
        }
        let mut pmc = ProcessMemoryCounters {
            cb: std::mem::size_of::<ProcessMemoryCounters>() as u32,
            page_fault_count: 0,
            peak_working_set_size: 0,
            working_set_size: 0,
            quota_peak_paged_pool_usage: 0,
            quota_paged_pool_usage: 0,
            quota_peak_non_paged_pool_usage: 0,
            quota_non_paged_pool_usage: 0,
            pagefile_usage: 0,
            peak_pagefile_usage: 0,
        };
        let ok = unsafe { K32GetProcessMemoryInfo(GetCurrentProcess(), &mut pmc, pmc.cb) };
        if ok != 0 && pmc.working_set_size > 0 {
            return pmc.working_set_size as f64 / (1024.0 * 1024.0);
        }
        0.0
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux", target_os = "windows")))]
    {
        0.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_telemetry_stop_wakes_immediately() {
        let tele = Telemetry::new();
        let emitter = Emitter::new(true);
        let handle = tele.spawn_emitter_with_diag(emitter, false, 1000, "t_wake");
        thread::sleep(Duration::from_millis(20));
        let t0 = Instant::now();
        tele.stop();
        handle.join().unwrap();
        let elapsed_ms = t0.elapsed().as_millis();
        assert!(
            elapsed_ms < 120,
            "telemetry stop() should wake condvar immediately (<120ms), took {}ms",
            elapsed_ms
        );
    }
}
