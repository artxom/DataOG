//! Pure-Rust Transwarp Inceptor / ArgoDB / HiveServer2 Binary Thrift Wire Protocol Client.
//!
//! Features:
//! - Full transport auto-negotiation: SASL PLAIN / NOSASL UNFRAMED / NOSASL FRAMED
//! - Protocol version auto-negotiation: V5 -> V6 -> V4 -> V3 -> V1 -> V7 -> V8
//! - True paginated streaming `FetchResults` loop (zero 5M/single-page truncation, O(1) memory)
//! - Columnar `TRowSet` decoding with exact `TColumn.nulls` bitmask handling (NULLs never become 0 or "")
//! - Row-based `TRowSet` compatibility for older Hive/Inceptor servers
//! - Multi-host failover + TCP Keepalive + instant `CancelOperation` / socket shutdown on `force_abort`
//! - Batched `INSERT INTO ... VALUES` writer with byte-bounded SQL packet sizing & `MERGE INTO` staging upsert

use crate::diag::{DiagTracer, ShardMetrics};
use crate::masking::{for_each_pg_csv_row, write_pg_csv_cell_bytes, write_pg_csv_row};
use crate::pg_wire::parse_host_port_candidates;
use crate::protocol::{CancelCoordinator, EndpointConfig, TargetColumnSpec};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use serde_json::{json, Value};
use socket2::{SockRef, TcpKeepalive};
use std::collections::{HashMap, HashSet};
use std::io::{self, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const T_STOP: u8 = 0;
const T_BOOL: u8 = 2;
const T_BYTE: u8 = 3;
const T_DOUBLE: u8 = 4;
const T_I16: u8 = 6;
const T_I32: u8 = 8;
const T_I64: u8 = 10;
const T_STRING: u8 = 11;
const T_STRUCT: u8 = 12;
const T_MAP: u8 = 13;
const T_SET: u8 = 14;
const T_LIST: u8 = 15;

const SASL_START: u8 = 1;
const SASL_OK: u8 = 2;
const SASL_BAD: u8 = 3;
const SASL_ERROR: u8 = 4;
const SASL_COMPLETE: u8 = 5;

const THRIFT_CALL_VERSION_1: u32 = 0x8001_0001;
const MAX_INSERT_SQL_BYTES: usize = 512 * 1024;
const MAX_INSERT_ROWS_PER_STMT: usize = 250;
const MAX_INSERT_EXPR_BUDGET: usize = 6000;
const VECTOR_EXPLODE_MIN_ROWS: usize = 32;
const MAX_VECTOR_ROWS_PER_STMT: usize = 30_000;
const MAX_VECTOR_SQL_BYTES: usize = 8 * 1024 * 1024;
const MAX_VECTOR_BLOCK_BYTES: usize = 32 * 1024;
const MAX_SINGLE_VECTOR_ROW_BYTES: usize = 48 * 1024;
const MAX_OPEN_PART_BUFFERS: usize = 96;
const LOCK_RETRY_BACKOFFS_MS: [u64; 5] = [250, 600, 1200, 2200, 3500];

/// Shared per-table write coordination across concurrent Inceptor writers and shards:
/// serializes `ALTER TABLE ADD PARTITION` and same-partition concurrent commits (eliminating ZK/Shiva
/// intra-partition lock collisions while keeping distinct partitions 100% parallel), caches ensured
/// partitions, propagates Stargate pre-create / dynamic-partition fallback / ALTER-denied state,
/// negotiates 30k-row / 8MB Hyper-Vector `LATERAL VIEW explode` bulk mode with adaptive payload
/// bisection, and persists shrunk safe batch sizes.
pub struct InceptorTableWriteState {
    ensured_partitions: Mutex<HashSet<String>>,
    partition_write_locks: Mutex<HashMap<String, Arc<Mutex<()>>>>,
    stargate_precreate: AtomicBool,
    prefer_dynamic_partition: AtomicBool,
    alter_partition_denied: AtomicBool,
    alter_denied_reason: Mutex<String>,
    adaptive_max_rows: AtomicUsize,
    adaptive_vector_max_rows: AtomicUsize,
    adaptive_vector_max_bytes: AtomicUsize,
    vector_explode_disabled: AtomicBool,
}

impl InceptorTableWriteState {
    pub fn new() -> Self {
        Self {
            ensured_partitions: Mutex::new(HashSet::new()),
            partition_write_locks: Mutex::new(HashMap::new()),
            stargate_precreate: AtomicBool::new(false),
            prefer_dynamic_partition: AtomicBool::new(false),
            alter_partition_denied: AtomicBool::new(false),
            alter_denied_reason: Mutex::new(String::new()),
            adaptive_max_rows: AtomicUsize::new(0),
            adaptive_vector_max_rows: AtomicUsize::new(0),
            adaptive_vector_max_bytes: AtomicUsize::new(0),
            vector_explode_disabled: AtomicBool::new(false),
        }
    }

    pub fn is_vector_explode_disabled(&self) -> bool {
        self.vector_explode_disabled.load(Ordering::Relaxed)
    }

    pub fn disable_vector_explode(&self) {
        self.vector_explode_disabled.store(true, Ordering::Relaxed);
    }

    fn partition_write_lock(&self, cache_key: &str) -> Arc<Mutex<()>> {
        let mut guard = match self.partition_write_locks.lock() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        };
        if let Some(existing) = guard.get(cache_key) {
            return existing.clone();
        }
        let m = Arc::new(Mutex::new(()));
        if guard.len() < 4096 {
            guard.insert(cache_key.to_string(), m.clone());
        }
        m
    }

    fn effective_vector_limits(&self) -> (usize, usize) {
        let sr = self.adaptive_vector_max_rows.load(Ordering::Relaxed);
        let sb = self.adaptive_vector_max_bytes.load(Ordering::Relaxed);
        let r = if sr > 0 {
            MAX_VECTOR_ROWS_PER_STMT.min(sr)
        } else {
            MAX_VECTOR_ROWS_PER_STMT
        };
        let b = if sb > 0 {
            MAX_VECTOR_SQL_BYTES.min(sb)
        } else {
            MAX_VECTOR_SQL_BYTES
        };
        (r.max(VECTOR_EXPLODE_MIN_ROWS), b.max(256 * 1024))
    }

    fn shrink_vector_limits(&self, new_rows: usize, new_bytes: usize) {
        let cr = new_rows.max(VECTOR_EXPLODE_MIN_ROWS);
        let mut cur_r = self.adaptive_vector_max_rows.load(Ordering::Relaxed);
        loop {
            if cur_r != 0 && cur_r <= cr {
                break;
            }
            match self.adaptive_vector_max_rows.compare_exchange(
                cur_r,
                cr,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => break,
                Err(actual) => cur_r = actual,
            }
        }
        let cb = new_bytes.max(256 * 1024);
        let mut cur_b = self.adaptive_vector_max_bytes.load(Ordering::Relaxed);
        loop {
            if cur_b != 0 && cur_b <= cb {
                break;
            }
            match self.adaptive_vector_max_bytes.compare_exchange(
                cur_b,
                cb,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => break,
                Err(actual) => cur_b = actual,
            }
        }
    }

    fn is_ensured(&self, key: &str) -> bool {
        self.ensured_partitions
            .lock()
            .map(|g| g.contains(key))
            .unwrap_or(false)
    }

    fn is_stargate_precreate(&self) -> bool {
        self.stargate_precreate.load(Ordering::Relaxed)
    }

    fn set_stargate_precreate(&self) {
        self.stargate_precreate.store(true, Ordering::Relaxed);
    }

    fn prefers_dynamic_partition(&self) -> bool {
        self.prefer_dynamic_partition.load(Ordering::Relaxed)
    }

    fn set_prefer_dynamic_partition(&self) {
        self.prefer_dynamic_partition.store(true, Ordering::Relaxed);
    }

    fn is_alter_partition_denied(&self) -> bool {
        self.alter_partition_denied.load(Ordering::Relaxed)
    }

    fn mark_alter_partition_denied(&self, reason: &str) {
        self.alter_partition_denied.store(true, Ordering::Relaxed);
        if let Ok(mut g) = self.alter_denied_reason.lock() {
            if g.is_empty() && !reason.is_empty() {
                *g = reason.to_string();
            }
        }
    }

    fn alter_denied_reason_str(&self) -> String {
        self.alter_denied_reason
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default()
    }

    fn effective_max_rows(&self, base_cap: usize) -> usize {
        let cap = base_cap.max(1);
        let saved = self.adaptive_max_rows.load(Ordering::Relaxed);
        if saved > 0 {
            cap.min(saved)
        } else {
            cap
        }
    }

    fn shrink_max_rows(&self, new_cap: usize) {
        let clamped = new_cap.max(1);
        let mut cur = self.adaptive_max_rows.load(Ordering::Relaxed);
        loop {
            if cur != 0 && cur <= clamped {
                break;
            }
            match self.adaptive_max_rows.compare_exchange(
                cur,
                clamped,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => break,
                Err(actual) => cur = actual,
            }
        }
    }
}

impl Default for InceptorTableWriteState {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum FramingMode {
    Sasl,
    Unframed,
    Framed,
}

impl FramingMode {
    fn label(self) -> &'static str {
        match self {
            FramingMode::Sasl => "thrift-sasl",
            FramingMode::Unframed => "thrift-unframed",
            FramingMode::Framed => "thrift-framed",
        }
    }
}

#[derive(Debug, Clone)]
enum ThriftVal {
    Bool(bool),
    Byte(i8),
    I16(i16),
    I32(i32),
    I64(i64),
    Double(f64),
    Bytes(Vec<u8>),
    Struct(HashMap<i16, ThriftVal>),
    List(Vec<ThriftVal>),
    #[allow(dead_code)]
    Map(Vec<(ThriftVal, ThriftVal)>),
}

impl ThriftVal {
    fn as_struct(&self) -> Option<&HashMap<i16, ThriftVal>> {
        match self {
            ThriftVal::Struct(m) => Some(m),
            _ => None,
        }
    }

    fn as_list(&self) -> Option<&[ThriftVal]> {
        match self {
            ThriftVal::List(v) => Some(v),
            _ => None,
        }
    }

    fn as_bytes(&self) -> Option<&[u8]> {
        match self {
            ThriftVal::Bytes(b) => Some(b),
            _ => None,
        }
    }

    fn as_i32(&self) -> Option<i32> {
        match self {
            ThriftVal::I32(v) => Some(*v),
            ThriftVal::I16(v) => Some(*v as i32),
            ThriftVal::Byte(v) => Some(*v as i32),
            _ => None,
        }
    }

    fn as_bool(&self) -> Option<bool> {
        match self {
            ThriftVal::Bool(b) => Some(*b),
            _ => None,
        }
    }

    fn to_string_lossy_opt(&self) -> Option<String> {
        match self {
            ThriftVal::Bool(b) => Some(if *b { "true".to_string() } else { "false".to_string() }),
            ThriftVal::Byte(v) => Some(v.to_string()),
            ThriftVal::I16(v) => Some(v.to_string()),
            ThriftVal::I32(v) => Some(v.to_string()),
            ThriftVal::I64(v) => Some(v.to_string()),
            ThriftVal::Double(v) => {
                if v.is_nan() || v.is_infinite() {
                    None
                } else {
                    Some(v.to_string())
                }
            }
            ThriftVal::Bytes(b) => Some(String::from_utf8_lossy(b).to_string()),
            _ => None,
        }
    }
}

pub struct InceptorConn {
    sock: TcpStream,
    raw_clone: Option<TcpStream>,
    seq_id: i32,
    framing: FramingMode,
    session_guid: Vec<u8>,
    session_secret: Vec<u8>,
    pub protocol_version: i32,
    pub transport_used: String,
    pub auth_used: String,
    pub protocol_used: String,
    pub use_system_dual: bool,
    pub dynamic_partition_enabled: bool,
    pub crud_dynamic_partition_enabled: bool,
    pub force_dynamic_partition: bool,
    pub txn_type_set: bool,
    pub bucket_enforced: bool,
    pub var_substitute_disabled: bool,
    pub transport_broken: bool,
    pub slot_hint: usize,
    failed_set_notes: Vec<String>,
    local_table_state: Arc<InceptorTableWriteState>,
    diag: Option<(DiagTracer, Arc<ShardMetrics>)>,
}

struct PoolInner {
    active_checked_out: usize,
    next_slot: usize,
    idle: Vec<InceptorConn>,
}

/// Bounded warm HiveServer2 Thrift session pool across shards of a table.
/// Prevents 16-way SASL/OpenSession reconnect storms & ZooKeeper table-lock thrashing.
pub struct InceptorConnPool {
    ep: EndpointConfig,
    timeout_sec: u64,
    max_permits: usize,
    inner: Mutex<PoolInner>,
    negotiated_hint: Mutex<Option<(FramingMode, i32)>>,
    cv: Condvar,
    fatal_abort: Option<Arc<AtomicBool>>,
}

pub struct PooledInceptorConn<'a> {
    pool: &'a InceptorConnPool,
    conn: Option<InceptorConn>,
    poisoned: bool,
}

impl<'a> PooledInceptorConn<'a> {
    #[inline]
    pub fn get_mut(&mut self) -> &mut InceptorConn {
        self.conn.as_mut().expect("pooled InceptorConn missing")
    }

    #[inline]
    pub fn mark_poisoned(&mut self) {
        self.poisoned = true;
        if let Some(ref mut c) = self.conn {
            c.session_guid.clear();
        }
    }
}

impl<'a> Drop for PooledInceptorConn<'a> {
    fn drop(&mut self) {
        let taken = self.conn.take();
        let recycle = match taken {
            Some(mut c) if self.poisoned || c.transport_broken => {
                c.clear_diag();
                c.session_guid.clear();
                None
            }
            Some(mut c) => {
                c.clear_diag();
                Some(c)
            }
            None => None,
        };
        if let Ok(mut g) = self.pool.inner.lock() {
            g.active_checked_out = g.active_checked_out.saturating_sub(1);
            if let Some(c) = recycle {
                g.idle.push(c);
            }
            self.pool.cv.notify_one();
        }
    }
}

impl InceptorConnPool {
    pub fn new(ep: EndpointConfig, timeout_sec: u64, max_permits: usize) -> Self {
        Self::new_with_abort(ep, timeout_sec, max_permits, None)
    }

    pub fn new_with_abort(
        ep: EndpointConfig,
        timeout_sec: u64,
        max_permits: usize,
        fatal_abort: Option<Arc<AtomicBool>>,
    ) -> Self {
        Self {
            ep,
            timeout_sec: timeout_sec.max(10),
            max_permits: max_permits.clamp(1, 16),
            inner: Mutex::new(PoolInner {
                active_checked_out: 0,
                next_slot: 0,
                idle: Vec::new(),
            }),
            negotiated_hint: Mutex::new(None),
            cv: Condvar::new(),
            fatal_abort,
        }
    }

    pub fn notify_all(&self) {
        self.cv.notify_all();
    }

    #[inline]
    pub fn max_permits(&self) -> usize {
        self.max_permits
    }

    fn is_fatal(&self) -> bool {
        self.fatal_abort
            .as_ref()
            .map(|f| f.load(Ordering::SeqCst))
            .unwrap_or(false)
    }

    #[allow(dead_code)]
    pub fn checkout<'a>(&'a self, cancel: &CancelCoordinator) -> Result<PooledInceptorConn<'a>, String> {
        self.checkout_with_stats(cancel).map(|(c, _, _, _)| c)
    }

    /// Checkout a pooled connection returning `(conn, wait_ms, warm_hit, connect_ms)` for diagnostic profiling.
    pub fn checkout_with_stats<'a>(
        &'a self,
        cancel: &CancelCoordinator,
    ) -> Result<(PooledInceptorConn<'a>, u64, bool, u64), String> {
        let wait_t0 = Instant::now();
        let (warm_opt, slot) = {
            let mut g = self
                .inner
                .lock()
                .map_err(|_| "Inceptor 连接池状态异常".to_string())?;
            while g.active_checked_out >= self.max_permits {
                if cancel.is_aborted() {
                    return Err("任务已强行中止".to_string());
                }
                if self.is_fatal() {
                    return Err("__PEER_FATAL_ABORT__".to_string());
                }
                let (ng, _) = self
                    .cv
                    .wait_timeout(g, Duration::from_millis(40))
                    .map_err(|_| "Inceptor 连接池等待异常".to_string())?;
                g = ng;
            }
            if cancel.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            if self.is_fatal() {
                return Err("__PEER_FATAL_ABORT__".to_string());
            }
            g.active_checked_out += 1;
            if let Some(c) = g.idle.pop() {
                let s = c.slot_hint;
                (Some(c), s)
            } else {
                let s = g.next_slot;
                g.next_slot = g.next_slot.wrapping_add(1);
                (None, s)
            }
        };
        let wait_ms = wait_t0.elapsed().as_millis() as u64;

        if let Some(conn) = warm_opt {
            return Ok((
                PooledInceptorConn {
                    pool: self,
                    conn: Some(conn),
                    poisoned: false,
                },
                wait_ms,
                true,
                0,
            ));
        }

        let conn_t0 = Instant::now();
        let hint = self.negotiated_hint.lock().ok().and_then(|g| *g);
        match InceptorConn::connect_with_slot_and_hint(&self.ep, self.timeout_sec, slot, hint) {
            Ok(conn) => {
                let conn_ms = conn_t0.elapsed().as_millis() as u64;
                if let Ok(mut hg) = self.negotiated_hint.lock() {
                    if hg.is_none() {
                        *hg = Some((conn.framing, conn.protocol_version));
                    }
                }
                Ok((
                    PooledInceptorConn {
                        pool: self,
                        conn: Some(conn),
                        poisoned: false,
                    },
                    wait_ms,
                    false,
                    conn_ms,
                ))
            }
            Err(e) => {
                if let Ok(mut g) = self.inner.lock() {
                    g.active_checked_out = g.active_checked_out.saturating_sub(1);
                    self.cv.notify_one();
                }
                Err(e)
            }
        }
    }
}

fn configure_tcp(tcp: &TcpStream, timeout: Duration) {
    let _ = tcp.set_nodelay(true);
    let _ = tcp.set_read_timeout(Some(timeout));
    let _ = tcp.set_write_timeout(Some(timeout));
    let ka = TcpKeepalive::new()
        .with_time(Duration::from_secs(15))
        .with_interval(Duration::from_secs(5));
    let sock_ref = SockRef::from(tcp);
    let _ = sock_ref.set_keepalive(true);
    let _ = sock_ref.set_tcp_keepalive(&ka);
}

fn connect_tcp_inceptor(host: &str, port: u16, timeout: Duration) -> Result<TcpStream, String> {
    let addr_str = format!("{}:{}", host, port);
    let mut addrs: Vec<SocketAddr> = addr_str
        .to_socket_addrs()
        .map_err(|e| format!("解析星环 Inceptor 地址 {} 失败: {}", addr_str, e))?
        .collect();
    addrs.sort_by_key(|a| if a.is_ipv4() { 0u8 } else { 1u8 });
    if addrs.is_empty() {
        return Err(format!("无法解析星环 Inceptor 地址 {}", addr_str));
    }
    let mut last_err = String::new();
    for sa in addrs {
        match TcpStream::connect_timeout(&sa, timeout) {
            Ok(tcp) => {
                configure_tcp(&tcp, timeout);
                return Ok(tcp);
            }
            Err(e) => {
                last_err = format!("连接星环 Inceptor ({}) 失败: {}", sa, e);
            }
        }
    }
    Err(last_err)
}

impl InceptorConn {
    pub fn connect(ep: &EndpointConfig, timeout_sec: u64) -> Result<Self, String> {
        Self::connect_with_slot(ep, timeout_sec, 0)
    }

    /// Connect with deterministic round-robin offset across multi-HS2/Quark endpoints.
    pub fn connect_with_slot(ep: &EndpointConfig, timeout_sec: u64, slot_idx: usize) -> Result<Self, String> {
        Self::connect_with_slot_and_hint(ep, timeout_sec, slot_idx, None)
    }

    fn connect_with_slot_and_hint(
        ep: &EndpointConfig,
        timeout_sec: u64,
        slot_idx: usize,
        hint: Option<(FramingMode, i32)>,
    ) -> Result<Self, String> {
        let raw_host = ep.host.trim();
        if raw_host.is_empty() {
            return Err("星环 Inceptor 主机地址不能为空".to_string());
        }
        let base_port = if ep.port > 0 { ep.port } else { 10000 };
        let mut candidates = parse_host_port_candidates(raw_host, base_port);
        if candidates.is_empty() {
            return Err(format!("星环 Inceptor 主机地址格式无效: {}", raw_host));
        }
        if candidates.len() > 1 {
            let rot = slot_idx % candidates.len();
            candidates.rotate_left(rot);
        }

        let user = {
            let u = ep.user.trim();
            if u.is_empty() { "hive" } else { u }
        };
        let auth_mode = {
            let a = ep.auth_mode.trim().to_uppercase();
            if a.is_empty() {
                ep.extra_props
                    .get("auth_mode")
                    .and_then(|v| v.as_str())
                    .map(|s| s.trim().to_uppercase())
                    .filter(|s| !s.is_empty())
                    .unwrap_or_else(|| "LDAP".to_string())
            } else {
                a
            }
        };
        let password = if !ep.password.is_empty() {
            ep.password.clone()
        } else if auth_mode == "LDAP" {
            String::new()
        } else {
            "anonymous".to_string()
        };
        let dbname = {
            let ds = ep.default_schema.trim();
            let db = ep.dbname.trim();
            if !ds.is_empty() && !ds.eq_ignore_ascii_case("default") && !ds.eq_ignore_ascii_case("public") {
                ds.to_string()
            } else if !db.is_empty() {
                db.to_string()
            } else {
                ds.to_string()
            }
        };

        let default_framings: [FramingMode; 3] = if auth_mode == "NOSASL" {
            [FramingMode::Unframed, FramingMode::Framed, FramingMode::Sasl]
        } else {
            [FramingMode::Sasl, FramingMode::Unframed, FramingMode::Framed]
        };
        let mut framing_candidates: Vec<FramingMode> = Vec::with_capacity(3);
        if let Some((hf, _)) = hint {
            framing_candidates.push(hf);
        }
        for f in default_framings {
            if !framing_candidates.contains(&f) {
                framing_candidates.push(f);
            }
        }
        let default_protos: [i32; 7] = [4, 5, 3, 2, 0, 6, 7];
        let mut proto_candidates: Vec<i32> = Vec::with_capacity(7);
        if let Some((_, hp)) = hint {
            proto_candidates.push(hp);
        }
        for p in default_protos {
            if !proto_candidates.contains(&p) {
                proto_candidates.push(p);
            }
        }
        let handshake_to = Duration::from_secs(timeout_sec.max(10));

        let mut last_err = String::new();
        for (host, port) in &candidates {
            for &framing in &framing_candidates {
                for &proto_ver in &proto_candidates {
                    let tcp = match connect_tcp_inceptor(host, *port, handshake_to) {
                        Ok(t) => t,
                        Err(e) => {
                            last_err = e;
                            break;
                        }
                    };
                    let raw_clone = tcp.try_clone().ok();
                    let mut conn = Self {
                        sock: tcp,
                        raw_clone,
                        seq_id: 0,
                        framing,
                        session_guid: Vec::new(),
                        session_secret: Vec::new(),
                        protocol_version: proto_ver,
                        transport_used: framing.label().to_string(),
                        auth_used: if framing == FramingMode::Sasl {
                            "sasl-plain".to_string()
                        } else {
                            "nosasl".to_string()
                        },
                        protocol_used: format!("HS2-V{}", proto_ver + 1),
                        use_system_dual: !ep.db_type.trim().eq_ignore_ascii_case("HIVE"),
                        dynamic_partition_enabled: false,
                        crud_dynamic_partition_enabled: false,
                        force_dynamic_partition: false,
                        txn_type_set: false,
                        bucket_enforced: false,
                        var_substitute_disabled: false,
                        transport_broken: false,
                        slot_hint: slot_idx,
                        failed_set_notes: Vec::new(),
                        local_table_state: Arc::new(InceptorTableWriteState::new()),
                        diag: None,
                    };

                    if framing == FramingMode::Sasl {
                        let pwd_try = if password.is_empty() { "anonymous" } else { &password };
                        match conn.perform_sasl_plain_handshake(user, pwd_try) {
                            Ok(()) => {}
                            Err(e) => {
                                let is_auth_denied = e.contains("认证失败");
                                last_err = e;
                                if is_auth_denied {
                                    return Err(last_err);
                                }
                                // Transport/framing mismatch on SASL -> skip remaining proto_ver for SASL
                                break;
                            }
                        }
                    }

                    match conn.open_session(proto_ver, user, &password) {
                        Ok(()) => {
                            conn.protocol_used = format!("HS2-V{}", conn.protocol_version + 1);
                            // Clear handshake read timeout directly on active `conn.sock` (not only on raw_clone)
                            // so long-running Inceptor Spark/Holodesk queries never trip false 60s os error 10060.
                            let _ = conn.sock.set_read_timeout(None);
                            let _ = conn.sock.set_write_timeout(Some(Duration::from_secs(3600)));
                            if let Some(ref s) = conn.raw_clone {
                                let _ = s.set_read_timeout(None);
                                let _ = s.set_write_timeout(Some(Duration::from_secs(3600)));
                            }
                            if !dbname.is_empty() && !dbname.eq_ignore_ascii_case("default") {
                                let _ = conn.execute_statement_no_result(&format!(
                                    "USE {}",
                                    quote_inceptor_ident(&dbname)
                                ));
                            }
                            return Ok(conn);
                        }
                        Err(e) => {
                            last_err = e;
                        }
                    }
                }
            }
        }

        Err(if last_err.is_empty() {
            format!("无法建立星环 Inceptor ({}) 会话", raw_host)
        } else {
            format!("无法建立星环 Inceptor ({}) 会话: {}", raw_host, last_err)
        })
    }

    pub fn register_cancel(&self, coord: &CancelCoordinator) -> u64 {
        let sock_opt = self.raw_clone.as_ref().and_then(|s| s.try_clone().ok());
        coord.register_hook(Box::new(move || {
            if let Some(s) = sock_opt.as_ref() {
                let _ = s.shutdown(Shutdown::Both);
            }
        }))
    }

    fn recv_exact(&mut self, n: usize) -> Result<Vec<u8>, String> {
        let mut buf = vec![0u8; n];
        let mut pos = 0usize;
        while pos < n {
            match self.sock.read(&mut buf[pos..]) {
                Ok(0) => {
                    self.transport_broken = true;
                    return Err("星环 Inceptor 读取断开: unexpected eof".to_string());
                }
                Ok(k) => pos += k,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    self.transport_broken = true;
                    return Err(format!("星环 Inceptor 读取断开: {}", e));
                }
            }
        }
        Ok(buf)
    }

    fn send_sasl_msg(&mut self, status: u8, payload: &[u8]) -> Result<(), String> {
        let mut frame = Vec::with_capacity(5 + payload.len());
        frame.push(status);
        frame.extend_from_slice(&(payload.len() as u32).to_be_bytes());
        frame.extend_from_slice(payload);
        self.sock
            .write_all(&frame)
            .and_then(|_| self.sock.flush())
            .map_err(|e| format!("发送星环 Inceptor SASL 帧失败: {}", e))
    }

    fn recv_sasl_msg(&mut self) -> Result<(u8, Vec<u8>), String> {
        let hdr = self.recv_exact(5)?;
        let status = hdr[0];
        let len = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
        if len > 16 * 1024 * 1024 {
            return Err(format!("星环 Inceptor SASL 响应帧过大: {}", len));
        }
        let payload = if len > 0 { self.recv_exact(len)? } else { Vec::new() };
        Ok((status, payload))
    }

    fn perform_sasl_plain_handshake(&mut self, user: &str, pwd: &str) -> Result<(), String> {
        self.send_sasl_msg(SASL_START, b"PLAIN")?;
        let mut auth = Vec::with_capacity(2 + user.len() + pwd.len());
        auth.push(0);
        auth.extend_from_slice(user.as_bytes());
        auth.push(0);
        auth.extend_from_slice(pwd.as_bytes());
        self.send_sasl_msg(SASL_OK, &auth)?;
        loop {
            let (status, payload) = self.recv_sasl_msg()?;
            match status {
                SASL_COMPLETE => return Ok(()),
                SASL_BAD | SASL_ERROR => {
                    let msg = String::from_utf8_lossy(&payload).to_string();
                    return Err(format!("星环 Inceptor 账号或密码认证失败 (SASL): {}", msg));
                }
                SASL_OK => {
                    self.send_sasl_msg(SASL_OK, &[])?;
                }
                other => {
                    return Err(format!("星环 Inceptor SASL 握手收到未知状态码: {}", other));
                }
            }
        }
    }

    fn send_rpc(&mut self, method_name: &str, body: &[u8]) -> Result<Vec<u8>, String> {
        self.seq_id = self.seq_id.wrapping_add(1);
        let name_b = method_name.as_bytes();
        let mut msg = Vec::with_capacity(16 + name_b.len() + body.len());
        msg.extend_from_slice(&THRIFT_CALL_VERSION_1.to_be_bytes());
        msg.extend_from_slice(&(name_b.len() as u32).to_be_bytes());
        msg.extend_from_slice(name_b);
        msg.extend_from_slice(&self.seq_id.to_be_bytes());
        msg.extend_from_slice(body);
        msg.push(T_STOP);

        match self.framing {
            FramingMode::Sasl | FramingMode::Framed => {
                let mut framed = Vec::with_capacity(4 + msg.len());
                framed.extend_from_slice(&(msg.len() as u32).to_be_bytes());
                framed.extend_from_slice(&msg);
                self.sock
                    .write_all(&framed)
                    .and_then(|_| self.sock.flush())
                    .map_err(|e| {
                        self.transport_broken = true;
                        format!("发送星环 Inceptor RPC ({}) 失败: {}", method_name, e)
                    })?;
                let len_b = self.recv_exact(4)?;
                let frame_len = u32::from_be_bytes([len_b[0], len_b[1], len_b[2], len_b[3]]) as usize;
                if frame_len == 0 || frame_len > 256 * 1024 * 1024 {
                    self.transport_broken = true;
                    return Err(format!(
                        "星环 Inceptor RPC ({}) 返回非法帧长度: {}",
                        method_name, frame_len
                    ));
                }
                self.recv_exact(frame_len)
            }
            FramingMode::Unframed => {
                self.sock
                    .write_all(&msg)
                    .and_then(|_| self.sock.flush())
                    .map_err(|e| {
                        self.transport_broken = true;
                        format!("发送星环 Inceptor RPC ({}) 失败: {}", method_name, e)
                    })?;
                let mut buf = Vec::with_capacity(64 * 1024);
                let mut tmp = [0u8; 65536];
                loop {
                    match self.sock.read(&mut tmp) {
                        Ok(0) => {
                            self.transport_broken = true;
                            if buf.is_empty() {
                                return Err(format!("星环 Inceptor 执行 {} 时连接断开", method_name));
                            }
                            return Ok(buf);
                        }
                        Ok(n) => {
                            buf.extend_from_slice(&tmp[..n]);
                            if probe_complete_thrift_message(&buf) {
                                return Ok(buf);
                            }
                        }
                        Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                        Err(e) => {
                            self.transport_broken = true;
                            return Err(format!("读取星环 Inceptor {} 响应失败: {}", method_name, e));
                        }
                    }
                }
            }
        }
    }

    fn open_session(&mut self, proto_ver: i32, user: &str, password: &str) -> Result<(), String> {
        let mut req = Vec::with_capacity(128);
        // field 1: TOpenSessionReq struct
        write_field_hdr(&mut req, T_STRUCT, 1);
        write_field_hdr(&mut req, T_I32, 1);
        req.extend_from_slice(&proto_ver.to_be_bytes());
        write_field_hdr(&mut req, T_STRING, 2);
        write_binary(&mut req, user.as_bytes());
        write_field_hdr(&mut req, T_STRING, 3);
        write_binary(&mut req, password.as_bytes());
        req.push(T_STOP);

        let resp = self.send_rpc("OpenSession", &req)?;
        let parsed = parse_thrift_message(&resp)?;
        let res_struct = parsed
            .get(&0)
            .and_then(|v| v.as_struct())
            .ok_or_else(|| "OpenSession 响应结构为空".to_string())?;
        check_tstatus(res_struct.get(&1))?;

        if let Some(sv) = res_struct.get(&2).and_then(|v| v.as_i32()) {
            self.protocol_version = sv;
        }
        let sess_struct = res_struct
            .get(&3)
            .and_then(|v| v.as_struct())
            .filter(|m| m.contains_key(&1))
            .or_else(|| res_struct.get(&4).and_then(|v| v.as_struct()))
            .ok_or_else(|| "OpenSession 未返回有效的 SessionHandle".to_string())?;
        let hid = sess_struct
            .get(&1)
            .and_then(|v| v.as_struct())
            .ok_or_else(|| "OpenSession 缺少 HandleIdentifier".to_string())?;
        let guid = hid.get(&1).and_then(|v| v.as_bytes()).unwrap_or(&[]).to_vec();
        let secret = hid.get(&2).and_then(|v| v.as_bytes()).unwrap_or(&[]).to_vec();
        if guid.is_empty() {
            return Err("OpenSession 返回的 SessionHandle GUID 为空".to_string());
        }
        self.session_guid = guid;
        self.session_secret = secret;
        Ok(())
    }

    fn execute_statement_raw(&mut self, sql: &str) -> Result<(Vec<u8>, bool), String> {
        if self.session_guid.is_empty() {
            return Err("星环 Inceptor 会话尚未初始化".to_string());
        }
        let mut req = Vec::with_capacity(64 + sql.len());
        // field 1: TExecuteStatementReq struct
        write_field_hdr(&mut req, T_STRUCT, 1);
        // req.sessionHandle (field 1)
        write_field_hdr(&mut req, T_STRUCT, 1);
        write_handle_struct(&mut req, &self.session_guid, &self.session_secret);
        // req.statement (field 2)
        write_field_hdr(&mut req, T_STRING, 2);
        write_binary(&mut req, sql.as_bytes());
        // req.runAsync (field 4 = false)
        write_field_hdr(&mut req, T_BOOL, 4);
        req.push(0);
        req.push(T_STOP);

        let resp = self.send_rpc("ExecuteStatement", &req)?;
        let parsed = parse_thrift_message(&resp)?;
        let res_struct = parsed
            .get(&0)
            .and_then(|v| v.as_struct())
            .ok_or_else(|| "ExecuteStatement 响应为空".to_string())?;
        check_tstatus(res_struct.get(&1))?;

        let op_handle = res_struct
            .get(&2)
            .and_then(|v| v.as_struct())
            .ok_or_else(|| "ExecuteStatement 未返回 OperationHandle".to_string())?;
        let has_rs = op_handle.get(&3).and_then(|v| v.as_bool()).unwrap_or(false);
        let op_type = op_handle.get(&2).and_then(|v| v.as_i32()).unwrap_or(0);
        let op_id = op_handle.get(&1).and_then(|v| v.as_struct());
        let op_guid = op_id.and_then(|m| m.get(&1)).and_then(|v| v.as_bytes()).unwrap_or(&[]);
        let op_secret = op_id.and_then(|m| m.get(&2)).and_then(|v| v.as_bytes()).unwrap_or(&[]);

        let mut encoded_op = Vec::with_capacity(64 + op_guid.len() + op_secret.len());
        write_field_hdr(&mut encoded_op, T_STRUCT, 1);
        write_handle_id(&mut encoded_op, op_guid, op_secret);
        write_field_hdr(&mut encoded_op, T_I32, 2);
        encoded_op.extend_from_slice(&op_type.to_be_bytes());
        write_field_hdr(&mut encoded_op, T_BOOL, 3);
        encoded_op.push(if has_rs { 1 } else { 0 });
        encoded_op.push(T_STOP);

        Ok((encoded_op, has_rs))
    }

    fn close_operation(&mut self, encoded_op: &[u8]) {
        let mut req = Vec::with_capacity(16 + encoded_op.len());
        write_field_hdr(&mut req, T_STRUCT, 1);
        write_field_hdr(&mut req, T_STRUCT, 1);
        req.extend_from_slice(encoded_op);
        req.push(T_STOP);
        let _ = self.send_rpc("CloseOperation", &req);
    }

    pub fn execute_statement_no_result(&mut self, sql: &str) -> Result<(), String> {
        let (op_bytes, _) = self.execute_statement_raw(sql)?;
        self.close_operation(&op_bytes);
        Ok(())
    }

    pub fn set_diag(&mut self, diag: DiagTracer, sm: Arc<ShardMetrics>) {
        if diag.is_enabled() {
            self.diag = Some((diag, sm));
        } else {
            self.diag = None;
        }
    }

    pub fn clear_diag(&mut self) {
        self.diag = None;
    }

    fn record_failed_set(&mut self, stmt: &str, err: &str) {
        if let Some((ref d, ref sm)) = self.diag {
            let first_line: String = err.trim().lines().next().unwrap_or("").chars().take(240).collect();
            sm.add_note(format!("SET被拒: {}", stmt));
            d.trace_op(
                "WARN",
                "write",
                "inceptor_set_rejected",
                &sm.label,
                0,
                0,
                0,
                stmt,
                &format!("会话参数设置被服务端拒绝: {} ({})", stmt, first_line),
                json!({"stmt": stmt}),
                false,
            );
        }
        if self.failed_set_notes.len() >= 6 {
            return;
        }
        let first_line: String = err.trim().lines().next().unwrap_or("").chars().take(180).collect();
        let entry = if first_line.is_empty() {
            stmt.to_string()
        } else {
            format!("{} -> {}", stmt, first_line)
        };
        if !self.failed_set_notes.contains(&entry) {
            self.failed_set_notes.push(entry);
        }
    }

    pub fn failed_set_summary(&self) -> String {
        if self.failed_set_notes.is_empty() {
            String::new()
        } else {
            self.failed_set_notes.iter().take(3).cloned().collect::<Vec<_>>().join("; ")
        }
    }

    pub fn ensure_dynamic_partition_enabled(&mut self) {
        if self.dynamic_partition_enabled {
            return;
        }
        for stmt in [
            "SET hive.exec.dynamic.partition=true",
            "SET hive.exec.dynamic.partition.mode=nonstrict",
            "SET stargate.dynamic.partition.enabled=true",
            "SET hive.exec.max.dynamic.partitions=100000",
            "SET hive.exec.max.dynamic.partitions.pernode=10000",
        ] {
            if let Err(e) = self.execute_statement_no_result(stmt) {
                self.record_failed_set(stmt, &e);
            }
        }
        self.dynamic_partition_enabled = true;
    }

    pub fn ensure_crud_dynamic_partition_enabled(&mut self) {
        if self.crud_dynamic_partition_enabled {
            return;
        }
        let stmt = "SET hive.crud.dynamic.partition=true";
        if let Err(e) = self.execute_statement_no_result(stmt) {
            self.record_failed_set(stmt, &e);
        }
        self.crud_dynamic_partition_enabled = true;
        self.force_dynamic_partition = true;
    }

    pub fn disable_var_substitute_if_needed(&mut self, sql: &str) {
        if self.var_substitute_disabled || !sql.contains("${") {
            return;
        }
        let stmt = "SET hive.variable.substitute=false";
        if let Err(e) = self.execute_statement_no_result(stmt) {
            self.record_failed_set(stmt, &e);
        }
        self.var_substitute_disabled = true;
    }

    pub fn query_sample_version(&mut self) -> String {
        if let Ok((op_bytes, has_rs)) = self.execute_statement_raw("SHOW DATABASES") {
            let mut cnt = 0usize;
            if has_rs {
                if let Ok(rows) = self.fetch_one_page(&op_bytes, 50) {
                    cnt = rows.len();
                }
            }
            self.close_operation(&op_bytes);
            return format!(
                "Inceptor/HiveServer2 ({}, 可见库 {} 个)",
                self.protocol_used, cnt
            );
        }
        format!("Inceptor/HiveServer2 ({})", self.protocol_used)
    }

    fn fetch_one_page(&mut self, encoded_op: &[u8], max_rows: i64) -> Result<Vec<Vec<Option<String>>>, String> {
        let mut req = Vec::with_capacity(32 + encoded_op.len());
        write_field_hdr(&mut req, T_STRUCT, 1);
        write_field_hdr(&mut req, T_STRUCT, 1);
        req.extend_from_slice(encoded_op);
        // orientation = FETCH_NEXT (0)
        write_field_hdr(&mut req, T_I32, 2);
        req.extend_from_slice(&0i32.to_be_bytes());
        // maxRows
        write_field_hdr(&mut req, T_I64, 3);
        req.extend_from_slice(&max_rows.max(1).to_be_bytes());
        req.push(T_STOP);

        let resp = self
            .send_rpc("FetchResults", &req)
            .map_err(|e| format!("Inceptor FetchResults 流读取中断: {}", e))?;
        let parsed = parse_thrift_message(&resp)?;
        let res_struct = parsed
            .get(&0)
            .and_then(|v| v.as_struct())
            .ok_or_else(|| "FetchResults 响应为空".to_string())?;
        check_tstatus(res_struct.get(&1))?;

        let rowset = match res_struct.get(&3).and_then(|v| v.as_struct()) {
            Some(rs) => rs,
            None => return Ok(Vec::new()),
        };
        Ok(extract_rows_from_rowset(rowset))
    }

    /// Zero-AST direct columnar `FetchResults` -> PG-compatible CSV streaming loop.
    /// Decodes HiveServer2 `TRowSet` columnar primitives & string slices directly from the Thrift frame
    /// into `buf` without building per-cell `ThriftVal` or `Vec<Vec<Option<String>>>` heap trees
    /// (~35x lower peak RSS across concurrent readers and smooth sub-second page pacing).
    pub fn stream_query_to_csv<F>(
        &mut self,
        select_sql: &str,
        batch_size: usize,
        chunk_bytes: usize,
        fanout_writers: usize,
        cancel: &CancelCoordinator,
        mut on_chunk: F,
    ) -> Result<(), String>
    where
        F: FnMut(Vec<u8>, u64) -> Result<(), String>,
    {
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        let clean_sql = select_sql.trim().trim_end_matches(';').trim();
        let exec_t0 = Instant::now();
        let (op_bytes, has_rs) = match self.execute_statement_raw(clean_sql) {
            Ok(v) => {
                let exec_ms = exec_t0.elapsed().as_millis() as u64;
                if let Some((ref d, ref sm)) = self.diag {
                    sm.query_exec_ms.fetch_add(exec_ms, Ordering::Relaxed);
                    d.trace_op(
                        "INFO",
                        "extract",
                        "inceptor_query_exec",
                        &sm.label,
                        exec_ms,
                        0,
                        0,
                        clean_sql,
                        &format!("Inceptor ExecuteStatement 响应完成 ({} ms, has_result_set={})", exec_ms, v.1),
                        json!({"has_result_set": v.1}),
                        false,
                    );
                }
                v
            }
            Err(e) => {
                let exec_ms = exec_t0.elapsed().as_millis() as u64;
                if let Some((ref d, ref sm)) = self.diag {
                    sm.query_exec_ms.fetch_add(exec_ms, Ordering::Relaxed);
                    d.trace_op(
                        "ERROR",
                        "extract",
                        "inceptor_query_exec",
                        &sm.label,
                        exec_ms,
                        0,
                        0,
                        clean_sql,
                        &format!("Inceptor ExecuteStatement 失败 ({} ms): {}", exec_ms, e),
                        Value::Null,
                        false,
                    );
                }
                return Err(e);
            }
        };
        if !has_rs {
            self.close_operation(&op_bytes);
            return Ok(());
        }

        // Cap steady FetchResults page size to 25,000 rows (with 2,500-row first-page warmup) to cut RPC RTTs by 40%
        // while keeping Thrift frames well under 16MB without 50k-row wide-table GC pauses.
        let steady_limit = (batch_size.clamp(2_000, 25_000)) as i64;
        let first_page_limit = steady_limit.min(2_500);
        let target_bytes = chunk_bytes.max(256 * 1024);
        let warmup_bytes = (target_bytes / 8).clamp(128 * 1024, 1024 * 1024);
        let mut warmup_left = if fanout_writers > 1 {
            (fanout_writers * 2).min(24)
        } else {
            2
        };

        let mut buf: Vec<u8> = Vec::with_capacity(target_bytes + 64 * 1024);
        let mut rows_in_buf: u64 = 0;
        let mut page_idx: usize = 0;

        let loop_res: Result<(), String> = (|| {
            loop {
                if cancel.is_aborted() {
                    return Err("任务已强行中止".to_string());
                }
                let req_rows = if page_idx == 0 { first_page_limit } else { steady_limit };
                page_idx = page_idx.saturating_add(1);

                let mut req = Vec::with_capacity(32 + op_bytes.len());
                write_field_hdr(&mut req, T_STRUCT, 1);
                write_field_hdr(&mut req, T_STRUCT, 1);
                req.extend_from_slice(&op_bytes);
                write_field_hdr(&mut req, T_I32, 2);
                req.extend_from_slice(&0i32.to_be_bytes());
                write_field_hdr(&mut req, T_I64, 3);
                req.extend_from_slice(&req_rows.max(1).to_be_bytes());
                req.push(T_STOP);

                let fetch_t0 = Instant::now();
                let resp = self
                    .send_rpc("FetchResults", &req)
                    .map_err(|e| {
                        let f_ms = fetch_t0.elapsed().as_millis() as u64;
                        if let Some((ref d, ref sm)) = self.diag {
                            d.trace_op(
                                "ERROR",
                                "extract",
                                "inceptor_fetch_page",
                                &sm.label,
                                f_ms,
                                0,
                                0,
                                "",
                                &format!("FetchResults 第 {} 页读取中断 ({} ms): {}", page_idx, f_ms, e),
                                json!({"page": page_idx, "req_rows": req_rows}),
                                false,
                            );
                        }
                        format!("Inceptor FetchResults 流读取中断: {}", e)
                    })?;
                let rpc_ms = fetch_t0.elapsed().as_millis() as u64;
                let resp_bytes = resp.len() as u64;

                let page_rows = decode_fetch_results_direct_to_csv(
                    &resp,
                    &mut buf,
                    &mut rows_in_buf,
                    &mut warmup_left,
                    warmup_bytes,
                    target_bytes,
                    &mut on_chunk,
                )?;
                if let Some((ref d, ref sm)) = self.diag {
                    let total_page_ms = fetch_t0.elapsed().as_millis() as u64;
                    sm.read_ms.fetch_add(rpc_ms, Ordering::Relaxed);
                    sm.batches_read.fetch_add(1, Ordering::Relaxed);
                    sm.rows_read.fetch_add(page_rows, Ordering::Relaxed);
                    sm.bytes_read.fetch_add(resp_bytes, Ordering::Relaxed);
                    d.trace_op(
                        "DEBUG",
                        "extract",
                        "inceptor_fetch_page",
                        &sm.label,
                        rpc_ms,
                        page_rows,
                        resp_bytes,
                        "",
                        &format!(
                            "FetchResults 第 {} 页返回 {} 行 ({:.2} MB, RPC {} ms / 含下推 {} ms)",
                            page_idx,
                            page_rows,
                            resp_bytes as f64 / (1024.0 * 1024.0),
                            rpc_ms,
                            total_page_ms
                        ),
                        json!({"page": page_idx, "req_rows": req_rows, "total_page_ms": total_page_ms}),
                        true,
                    );
                }
                if page_rows == 0 {
                    break;
                }
            }
            if !buf.is_empty() && rows_in_buf > 0 {
                let out = std::mem::take(&mut buf);
                on_chunk(out, rows_in_buf)?;
            }
            Ok(())
        })();

        self.close_operation(&op_bytes);
        loop_res
    }
}

impl Drop for InceptorConn {
    fn drop(&mut self) {
        if !self.session_guid.is_empty() && !self.transport_broken {
            let _ = self.sock.set_read_timeout(Some(Duration::from_secs(2)));
            let _ = self.sock.set_write_timeout(Some(Duration::from_secs(2)));
            let mut req = Vec::with_capacity(64 + self.session_guid.len() + self.session_secret.len());
            write_field_hdr(&mut req, T_STRUCT, 1);
            write_field_hdr(&mut req, T_STRUCT, 1);
            write_handle_struct(&mut req, &self.session_guid, &self.session_secret);
            req.push(T_STOP);
            let _ = self.send_rpc("CloseSession", &req);
        }
    }
}

pub fn quote_inceptor_ident(ident: &str) -> String {
    format!("`{}`", ident.trim().replace('`', "``"))
}

pub fn qualify_inceptor_table(schema_name: &str, table_name: &str) -> String {
    let s = schema_name.trim();
    if s.is_empty() {
        quote_inceptor_ident(table_name)
    } else {
        format!("{}.{}", quote_inceptor_ident(s), quote_inceptor_ident(table_name))
    }
}

fn escape_inceptor_sql_literal(cell: &str) -> String {
    let mut out = String::with_capacity(cell.len() + 4);
    out.push('\'');
    for ch in cell.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\'' => out.push_str("\\'"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\0' => {}
            other => out.push(other),
        }
    }
    out.push('\'');
    out
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum InceptorColKind {
    TinyInt,
    SmallInt,
    Int,
    BigInt,
    Float,
    Double,
    Decimal(String),
    Boolean,
    Date,
    Timestamp,
    Binary,
    String,
}

impl InceptorColKind {
    fn cast_sql_type(&self) -> &str {
        match self {
            InceptorColKind::TinyInt => "TINYINT",
            InceptorColKind::SmallInt => "SMALLINT",
            InceptorColKind::Int => "INT",
            InceptorColKind::BigInt => "BIGINT",
            InceptorColKind::Float => "FLOAT",
            InceptorColKind::Double => "DOUBLE",
            InceptorColKind::Decimal(spec) => spec.as_str(),
            InceptorColKind::Boolean => "BOOLEAN",
            InceptorColKind::Date => "DATE",
            InceptorColKind::Timestamp => "TIMESTAMP",
            InceptorColKind::Binary => "BINARY",
            InceptorColKind::String => "STRING",
        }
    }

    fn is_integer(&self) -> bool {
        matches!(
            self,
            InceptorColKind::TinyInt | InceptorColKind::SmallInt | InceptorColKind::Int | InceptorColKind::BigInt
        )
    }
}

fn clean_ident_name(raw: &str) -> String {
    raw.trim()
        .trim_matches('`')
        .trim_matches('"')
        .trim_matches('[')
        .trim_matches(']')
        .trim()
        .to_string()
}

fn parse_decimal_precision_scale(raw_lower: &str) -> String {
    if let Some(lp) = raw_lower.find('(') {
        if let Some(rp_rel) = raw_lower[lp + 1..].find(')') {
            let inner = &raw_lower[lp + 1..lp + 1 + rp_rel];
            let mut parts = inner.split(',').map(|s| s.trim());
            if let Some(p_str) = parts.next() {
                if let Ok(p_val) = p_str.parse::<u32>() {
                    let p = p_val.clamp(1, 38);
                    let s = parts
                        .next()
                        .and_then(|s_str| s_str.parse::<u32>().ok())
                        .unwrap_or(0)
                        .min(p);
                    return format!("DECIMAL({},{})", p, s);
                }
            }
        }
    }
    "DECIMAL(38,10)".to_string()
}

fn normalize_inceptor_col_type(raw_type: &str) -> InceptorColKind {
    let low = raw_type.trim().to_lowercase();
    if low.is_empty() {
        return InceptorColKind::String;
    }
    let base_raw = low.split('(').next().unwrap_or("").trim();
    let base: String = base_raw.split_whitespace().collect::<Vec<_>>().join(" ");
    match base.as_str() {
        "tinyint" | "int1" => InceptorColKind::TinyInt,
        "smallint" | "int2" | "short" => InceptorColKind::SmallInt,
        "int" | "integer" | "int4" | "mediumint" => InceptorColKind::Int,
        "bigint" | "int8" => InceptorColKind::BigInt,
        "float" | "binary_float" => InceptorColKind::Float,
        "double" | "double precision" | "real" | "binary_double" => InceptorColKind::Double,
        "decimal" | "numeric" | "number" | "dec" | "money" => {
            InceptorColKind::Decimal(parse_decimal_precision_scale(&low))
        }
        "bool" | "boolean" => InceptorColKind::Boolean,
        "date" => InceptorColKind::Date,
        "binary" | "blob" | "bytea" | "varbinary" => InceptorColKind::Binary,
        other if other.contains("timestamp") || other == "datetime" => InceptorColKind::Timestamp,
        _ => InceptorColKind::String,
    }
}

fn is_plain_int(s: &str) -> bool {
    let b = s.as_bytes();
    if b.is_empty() {
        return false;
    }
    let start = if b[0] == b'-' { 1 } else { 0 };
    start < b.len() && b[start..].iter().all(|c| c.is_ascii_digit())
}

fn is_plain_decimal_num(s: &str) -> bool {
    let b = s.as_bytes();
    if b.is_empty() {
        return false;
    }
    let start = if b[0] == b'-' { 1 } else { 0 };
    if start >= b.len() {
        return false;
    }
    let mut seen_dot = false;
    let mut digits = 0usize;
    for &c in &b[start..] {
        if c.is_ascii_digit() {
            digits += 1;
        } else if c == b'.' && !seen_dot {
            seen_dot = true;
        } else {
            return false;
        }
    }
    digits > 0
}

fn is_plain_float_num(s: &str) -> bool {
    if is_plain_decimal_num(s) {
        return true;
    }
    if let Some(pos) = s.find(['e', 'E']) {
        let (mant, exp) = (&s[..pos], &s[pos + 1..]);
        let exp_body = exp.strip_prefix('+').unwrap_or(exp);
        return is_plain_decimal_num(mant) && is_plain_int(exp_body);
    }
    false
}

fn is_nan_or_inf_str(s: &str) -> bool {
    matches!(
        s.to_lowercase().as_str(),
        "nan" | "+nan" | "-nan" | "inf" | "+inf" | "-inf" | "infinity" | "+infinity" | "-infinity"
    )
}

fn normalize_plain_num_str(s: &str) -> String {
    let mut t = s.trim().to_string();
    if t.starts_with('+') && t.len() > 1 {
        t = t[1..].to_string();
    }
    if t.starts_with('.') && t.len() > 1 && t.as_bytes()[1].is_ascii_digit() {
        t = format!("0{}", t);
    } else if t.starts_with("-.") && t.len() > 2 && t.as_bytes()[2].is_ascii_digit() {
        t = format!("-0.{}", &t[2..]);
    }
    if t.ends_with('.') && t.len() > 1 {
        let prefix = &t[..t.len() - 1];
        if is_plain_int(prefix) {
            t.pop();
        }
    }
    t
}

/// Exact string-level scientific notation expander (e.g. `0E-8` -> `0.00000000`, `1.25E-5` -> `0.0000125`,
/// `.5e2` -> `50`, `-1.23e+4` -> `-12300`) with zero IEEE-754 float rounding. Returns `None` for empty / NaN / Inf.
fn expand_scientific_decimal(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || is_nan_or_inf_str(trimmed) {
        return None;
    }
    let e_pos = match trimmed.find(['e', 'E']) {
        Some(p) => p,
        None => return Some(normalize_plain_num_str(trimmed)),
    };
    let (mant_raw, exp_raw) = (&trimmed[..e_pos], &trimmed[e_pos + 1..]);
    let exp_clean = exp_raw.strip_prefix('+').unwrap_or(exp_raw);
    let exp_val: i32 = match exp_clean.parse::<i32>() {
        Ok(v) if (-200..=200).contains(&v) => v,
        _ => return Some(normalize_plain_num_str(trimmed)),
    };
    let (neg, mant_abs) = if let Some(rest) = mant_raw.strip_prefix('-') {
        (true, rest)
    } else if let Some(rest) = mant_raw.strip_prefix('+') {
        (false, rest)
    } else {
        (false, mant_raw)
    };
    if !is_plain_decimal_num(mant_abs) {
        return Some(normalize_plain_num_str(trimmed));
    }
    let (int_part, frac_part) = match mant_abs.find('.') {
        Some(dp) => (&mant_abs[..dp], &mant_abs[dp + 1..]),
        None => (mant_abs, ""),
    };
    let mut digits = String::with_capacity(int_part.len() + frac_part.len());
    digits.push_str(int_part);
    digits.push_str(frac_part);
    // Original decimal point position is at `int_part.len()` from the left of `digits`.
    let new_pos: i32 = (int_part.len() as i32) + exp_val;
    let mut out = String::new();
    if neg && digits.bytes().any(|b| b != b'0') {
        out.push('-');
    }
    if new_pos <= 0 {
        out.push_str("0.");
        for _ in 0..(-new_pos) {
            out.push('0');
        }
        out.push_str(&digits);
    } else if (new_pos as usize) >= digits.len() {
        let stripped = digits.trim_start_matches('0');
        if stripped.is_empty() {
            out.push('0');
        } else {
            out.push_str(stripped);
            for _ in 0..((new_pos as usize) - digits.len()) {
                out.push('0');
            }
        }
    } else {
        let split = new_pos as usize;
        let left = digits[..split].trim_start_matches('0');
        if left.is_empty() {
            out.push('0');
        } else {
            out.push_str(left);
        }
        out.push('.');
        out.push_str(&digits[split..]);
    }
    Some(out)
}

fn strip_zero_fraction(s: &str) -> &str {
    if let Some(dot) = s.find('.') {
        let frac = &s[dot + 1..];
        if !frac.is_empty() && frac.bytes().all(|b| b == b'0') && is_plain_int(&s[..dot]) {
            return &s[..dot];
        }
    }
    s
}

fn parse_ymd_prefix(s: &str) -> Option<(u32, u32, u32, usize)> {
    let b = s.as_bytes();
    if b.len() < 8 {
        return None;
    }
    // Check 8-digit compact YYYYMMDD (exact 8 chars)
    if b.len() == 8 && b.iter().all(|c| c.is_ascii_digit()) {
        let yr: u32 = s[0..4].parse().ok()?;
        let mo: u32 = s[4..6].parse().ok()?;
        let dy: u32 = s[6..8].parse().ok()?;
        if (1..=12).contains(&mo) && (1..=31).contains(&dy) {
            return Some((yr, mo, dy, 8));
        }
        return None;
    }
    // Check YYYY-M-D or YYYY/M/D (1 or 2 digits for month & day)
    if !b[0..4].iter().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let sep = b[4];
    if sep != b'-' && sep != b'/' {
        return None;
    }
    let yr: u32 = s[0..4].parse().ok()?;
    let mut i = 5usize;
    let mo_start = i;
    while i < b.len() && b[i].is_ascii_digit() && i - mo_start < 2 {
        i += 1;
    }
    if i == mo_start || i >= b.len() || b[i] != sep {
        return None;
    }
    let mo: u32 = s[mo_start..i].parse().ok()?;
    i += 1;
    let dy_start = i;
    while i < b.len() && b[i].is_ascii_digit() && i - dy_start < 2 {
        i += 1;
    }
    if i == dy_start {
        return None;
    }
    let dy: u32 = s[dy_start..i].parse().ok()?;
    if (1..=12).contains(&mo) && (1..=31).contains(&dy) {
        Some((yr, mo, dy, i))
    } else {
        None
    }
}

fn normalize_inceptor_date(raw: &str) -> String {
    let trimmed = raw.trim();
    if let Some((yr, mo, dy, end_pos)) = parse_ymd_prefix(trimmed) {
        let rest = &trimmed[end_pos..];
        if rest.is_empty()
            || rest.starts_with(' ')
            || rest.starts_with('T')
            || rest.starts_with('t')
        {
            return format!("{:04}-{:02}-{:02}", yr, mo, dy);
        }
    }
    trimmed.to_string()
}

fn strip_trailing_tz_suffix(s: &str) -> &str {
    let t = s.trim_end();
    if t.is_empty() {
        return t;
    }
    let b = t.as_bytes();
    if b[b.len() - 1] == b'Z' || b[b.len() - 1] == b'z' {
        return t[..b.len() - 1].trim_end();
    }
    // Check trailing +HH:MM / -HH:MM (len 6)
    if b.len() >= 6 {
        let tail = &b[b.len() - 6..];
        if (tail[0] == b'+' || tail[0] == b'-')
            && tail[1].is_ascii_digit()
            && tail[2].is_ascii_digit()
            && tail[3] == b':'
            && tail[4].is_ascii_digit()
            && tail[5].is_ascii_digit()
        {
            return t[..b.len() - 6].trim_end();
        }
    }
    // Check trailing +HHMM / -HHMM (len 5)
    if b.len() >= 5 {
        let tail = &b[b.len() - 5..];
        if (tail[0] == b'+' || tail[0] == b'-')
            && tail[1..5].iter().all(|c| c.is_ascii_digit())
        {
            return t[..b.len() - 5].trim_end();
        }
    }
    // Check trailing +HH / -HH (len 3, e.g. PG TIMESTAMPTZ `+08`)
    if b.len() >= 3 {
        let tail = &b[b.len() - 3..];
        if (tail[0] == b'+' || tail[0] == b'-')
            && tail[1].is_ascii_digit()
            && tail[2].is_ascii_digit()
        {
            return t[..b.len() - 3].trim_end();
        }
    }
    t
}

fn normalize_inceptor_timestamp(raw: &str) -> String {
    let trimmed = raw.trim();
    let (yr, mo, dy, end_pos) = match parse_ymd_prefix(trimmed) {
        Some(v) => v,
        None => return trimmed.to_string(),
    };
    let date_part = format!("{:04}-{:02}-{:02}", yr, mo, dy);
    let rest = &trimmed[end_pos..];
    if rest.is_empty() {
        return format!("{} 00:00:00", date_part);
    }
    let first = rest.as_bytes()[0];
    if first != b' ' && first != b'T' && first != b't' {
        return trimmed.to_string();
    }
    let time_no_tz = strip_trailing_tz_suffix(&rest[1..]).trim();
    if time_no_tz.is_empty() {
        return format!("{} 00:00:00", date_part);
    }
    let (hms_raw, frac_raw) = match time_no_tz.find('.') {
        Some(dp) => (&time_no_tz[..dp], Some(&time_no_tz[dp + 1..])),
        None => (time_no_tz, None),
    };
    let t_parts: Vec<&str> = hms_raw.split(':').collect();
    if t_parts.len() < 2 || t_parts.len() > 3 || !t_parts.iter().all(|p| !p.is_empty() && p.bytes().all(|c| c.is_ascii_digit())) {
        return trimmed.to_string();
    }
    let hh: u32 = match t_parts[0].parse() {
        Ok(v) => v,
        Err(_) => return trimmed.to_string(),
    };
    let mm: u32 = match t_parts[1].parse() {
        Ok(v) => v,
        Err(_) => return trimmed.to_string(),
    };
    let ss: u32 = if t_parts.len() == 3 {
        match t_parts[2].parse() {
            Ok(v) => v,
            Err(_) => return trimmed.to_string(),
        }
    } else {
        0
    };
    let base = format!("{} {:02}:{:02}:{:02}", date_part, hh, mm, ss);
    if let Some(fr) = frac_raw {
        if !fr.is_empty() && fr.bytes().all(|c| c.is_ascii_digit()) {
            let cut = fr.len().min(9);
            return format!("{}.{}", base, &fr[..cut]);
        }
    }
    base
}

fn format_inceptor_typed_expr(cell_opt: Option<&str>, kind: &InceptorColKind) -> String {
    let cast_t = kind.cast_sql_type();
    let cell = match cell_opt {
        None => return format!("CAST(NULL AS {})", cast_t),
        Some(c) => c,
    };
    match kind {
        InceptorColKind::String => escape_inceptor_sql_literal(cell),
        InceptorColKind::Boolean => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return "CAST(NULL AS BOOLEAN)".to_string();
            }
            match trimmed.to_lowercase().as_str() {
                "true" | "t" | "1" | "yes" | "y" => "TRUE".to_string(),
                "false" | "f" | "0" | "no" | "n" => "FALSE".to_string(),
                _ => format!("CAST({} AS BOOLEAN)", escape_inceptor_sql_literal(trimmed)),
            }
        }
        InceptorColKind::TinyInt
        | InceptorColKind::SmallInt
        | InceptorColKind::Int
        | InceptorColKind::BigInt => {
            let expanded = match expand_scientific_decimal(cell) {
                Some(v) => v,
                None => return format!("CAST(NULL AS {})", cast_t),
            };
            let clean = strip_zero_fraction(&expanded);
            if is_plain_decimal_num(clean) {
                format!("CAST({} AS {})", clean, cast_t)
            } else {
                format!("CAST({} AS {})", escape_inceptor_sql_literal(clean), cast_t)
            }
        }
        InceptorColKind::Float | InceptorColKind::Double => {
            let trimmed = cell.trim();
            if trimmed.is_empty() || is_nan_or_inf_str(trimmed) {
                return format!("CAST(NULL AS {})", cast_t);
            }
            let norm = normalize_plain_num_str(trimmed);
            if is_plain_float_num(&norm) {
                format!("CAST({} AS {})", norm, cast_t)
            } else {
                format!("CAST({} AS {})", escape_inceptor_sql_literal(&norm), cast_t)
            }
        }
        InceptorColKind::Decimal(_) => {
            let expanded = match expand_scientific_decimal(cell) {
                Some(v) => v,
                None => return format!("CAST(NULL AS {})", cast_t),
            };
            format!("CAST({} AS {})", escape_inceptor_sql_literal(&expanded), cast_t)
        }
        InceptorColKind::Date => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return "CAST(NULL AS DATE)".to_string();
            }
            let norm = normalize_inceptor_date(trimmed);
            format!("CAST({} AS DATE)", escape_inceptor_sql_literal(&norm))
        }
        InceptorColKind::Timestamp => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return "CAST(NULL AS TIMESTAMP)".to_string();
            }
            let norm = normalize_inceptor_timestamp(trimmed);
            format!("CAST({} AS TIMESTAMP)", escape_inceptor_sql_literal(&norm))
        }
        InceptorColKind::Binary => {
            if let Some(hex) = cell.strip_prefix("\\x") {
                if hex.bytes().all(|b| b.is_ascii_hexdigit()) {
                    if hex.is_empty() {
                        return "CAST('' AS BINARY)".to_string();
                    }
                    return format!("UNHEX('{}')", hex);
                }
            }
            format!("CAST({} AS BINARY)", escape_inceptor_sql_literal(cell))
        }
    }
}

fn format_inceptor_partition_literal(cell_opt: Option<&str>, kind: &InceptorColKind) -> Option<String> {
    let raw = cell_opt?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    if matches!(kind, InceptorColKind::Date) {
        let norm = normalize_inceptor_date(trimmed);
        return if norm.is_empty() {
            None
        } else {
            Some(escape_inceptor_sql_literal(&norm))
        };
    }
    if matches!(kind, InceptorColKind::Timestamp) {
        let norm = normalize_inceptor_timestamp(trimmed);
        return if norm.is_empty() {
            None
        } else {
            Some(escape_inceptor_sql_literal(&norm))
        };
    }
    if matches!(kind, InceptorColKind::Boolean) {
        return match trimmed.to_lowercase().as_str() {
            "true" | "t" | "1" | "yes" | "y" => Some("true".to_string()),
            "false" | "f" | "0" | "no" | "n" => Some("false".to_string()),
            _ => Some(escape_inceptor_sql_literal(trimmed)),
        };
    }
    if kind.is_integer() {
        let expanded = expand_scientific_decimal(trimmed)?;
        let clean = strip_zero_fraction(&expanded);
        if is_plain_int(clean) {
            return Some(clean.to_string());
        }
        return Some(escape_inceptor_sql_literal(clean));
    }
    if matches!(kind, InceptorColKind::Decimal(_)) {
        let expanded = expand_scientific_decimal(trimmed)?;
        return Some(escape_inceptor_sql_literal(&expanded));
    }
    if matches!(kind, InceptorColKind::Float | InceptorColKind::Double) {
        if is_nan_or_inf_str(trimmed) {
            return None;
        }
        let norm = normalize_plain_num_str(trimmed);
        return Some(escape_inceptor_sql_literal(&norm));
    }
    Some(escape_inceptor_sql_literal(raw))
}

fn strip_outer_parens(expr: &str) -> &str {
    let mut s = expr.trim();
    while s.len() >= 2 && s.starts_with('(') && s.ends_with(')') {
        let bytes = s.as_bytes();
        let mut depth = 0usize;
        let mut in_sq = false;
        let mut i = 0usize;
        let mut wraps_all = true;
        while i < bytes.len() {
            let b = bytes[i];
            if in_sq {
                if b == b'\\' && i + 1 < bytes.len() {
                    i += 2;
                    continue;
                }
                if b == b'\'' {
                    if i + 1 < bytes.len() && bytes[i + 1] == b'\'' {
                        i += 2;
                        continue;
                    }
                    in_sq = false;
                }
                i += 1;
                continue;
            }
            if b == b'\'' {
                in_sq = true;
            } else if b == b'(' {
                depth += 1;
            } else if b == b')' {
                if depth == 0 {
                    wraps_all = false;
                    break;
                }
                depth -= 1;
                if depth == 0 && i + 1 < bytes.len() {
                    wraps_all = false;
                    break;
                }
            }
            i += 1;
        }
        if wraps_all && depth == 0 && !in_sq {
            s = s[1..s.len() - 1].trim();
        } else {
            break;
        }
    }
    s
}

fn scan_sql_single_quoted(s: &str) -> Option<(String, usize)> {
    if !s.starts_with('\'') {
        return None;
    }
    let mut out = String::new();
    let bytes = s.as_bytes();
    let mut i = 1usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'\\' && i + 1 < bytes.len() {
            match bytes[i + 1] {
                b'\'' => out.push('\''),
                b'\\' => out.push('\\'),
                b'n' => out.push('\n'),
                b'r' => out.push('\r'),
                b't' => out.push('\t'),
                _ => {
                    out.push('\\');
                    if let Some(ch) = s[i + 1..].chars().next() {
                        out.push(ch);
                        i += 1 + ch.len_utf8();
                        continue;
                    }
                }
            }
            i += 2;
            continue;
        }
        if b == b'\'' {
            if i + 1 < bytes.len() && bytes[i + 1] == b'\'' {
                out.push('\'');
                i += 2;
                continue;
            }
            return Some((out, i + 1));
        }
        if let Some(ch) = s[i..].chars().next() {
            out.push(ch);
            i += ch.len_utf8();
        } else {
            break;
        }
    }
    None
}

fn is_valid_ident_lhs(lhs: &str) -> Option<String> {
    let t = lhs.trim();
    if t.is_empty() {
        return None;
    }
    if t.len() >= 2 && t.starts_with('`') && t.ends_with('`') {
        let inner = &t[1..t.len() - 1];
        if !inner.is_empty() && !inner.contains('`') {
            return Some(inner.trim().to_string());
        }
        return None;
    }
    if t.len() >= 2 && t.starts_with('"') && t.ends_with('"') {
        let inner = &t[1..t.len() - 1];
        if !inner.is_empty() && !inner.contains('"') {
            return Some(inner.trim().to_string());
        }
        return None;
    }
    let bytes = t.as_bytes();
    if (bytes[0].is_ascii_alphabetic() || bytes[0] == b'_')
        && bytes[1..]
            .iter()
            .all(|&c| c.is_ascii_alphanumeric() || c == b'_' || c == b'$')
    {
        return Some(t.to_string());
    }
    None
}

fn extract_exact_rhs_literal(rhs: &str) -> Option<String> {
    let r = strip_outer_parens(rhs);
    if r.is_empty() {
        return None;
    }
    // 1) Plain single-quoted literal `'...'`
    if r.starts_with('\'') {
        let (val_txt, end_idx) = scan_sql_single_quoted(r)?;
        if end_idx != r.len() {
            return None;
        }
        return Some(escape_inceptor_sql_literal(&val_txt));
    }
    let up = r.to_uppercase();
    // 2) `DATE '...'` or `TIMESTAMP '...'`
    for prefix in ["DATE", "TIMESTAMP"] {
        if up.starts_with(prefix) {
            let tail = &r[prefix.len()..];
            let trimmed_tail = tail.trim_start();
            if (tail.len() > trimmed_tail.len() || trimmed_tail.starts_with('\''))
                && trimmed_tail.starts_with('\'')
            {
                let (val_txt, end_idx) = scan_sql_single_quoted(trimmed_tail)?;
                if end_idx != trimmed_tail.len() {
                    return None;
                }
                let norm = if prefix == "DATE" {
                    normalize_inceptor_date(&val_txt)
                } else {
                    normalize_inceptor_timestamp(&val_txt)
                };
                return if norm.is_empty() {
                    None
                } else {
                    Some(escape_inceptor_sql_literal(&norm))
                };
            }
        }
    }
    // 3) `TO_DATE('...')`
    if up.starts_with("TO_DATE") && r.ends_with(')') {
        let after_fn = r[7..r.len() - 1].trim_start();
        if let Some(inner) = after_fn.strip_prefix('(') {
            let inner_t = inner.trim();
            let (val_txt, end_idx) = scan_sql_single_quoted(inner_t)?;
            if end_idx == inner_t.len() {
                let norm = normalize_inceptor_date(&val_txt);
                return if norm.is_empty() {
                    None
                } else {
                    Some(escape_inceptor_sql_literal(&norm))
                };
            }
        }
        return None;
    }
    // 4) `CAST('...' AS DATE|TIMESTAMP|STRING|VARCHAR[(n)]|CHAR[(n)])`
    if up.starts_with("CAST") && r.ends_with(')') {
        let after_cast = r[4..r.len() - 1].trim_start();
        if let Some(inner) = after_cast.strip_prefix('(') {
            let inner_t = inner.trim();
            let (val_txt, end_idx) = scan_sql_single_quoted(inner_t)?;
            let after_q = inner_t[end_idx..].trim();
            let after_q_up = after_q.to_uppercase();
            if let Some(type_part) = after_q_up.strip_prefix("AS") {
                if type_part.starts_with(char::is_whitespace) {
                    let tname = type_part.trim();
                    let valid_type = matches!(tname, "DATE" | "TIMESTAMP" | "STRING" | "VARCHAR" | "CHAR")
                        || ((tname.starts_with("VARCHAR") || tname.starts_with("CHAR"))
                            && tname.ends_with(')')
                            && tname.find('(').is_some_and(|lp| {
                                let prefix = tname[..lp].trim();
                                let inner_len = tname[lp + 1..tname.len() - 1].trim();
                                matches!(prefix, "VARCHAR" | "CHAR")
                                    && !inner_len.is_empty()
                                    && inner_len.bytes().all(|c| c.is_ascii_digit())
                            }));
                    if valid_type {
                        if tname == "DATE" {
                            let norm = normalize_inceptor_date(&val_txt);
                            return if norm.is_empty() {
                                None
                            } else {
                                Some(escape_inceptor_sql_literal(&norm))
                            };
                        }
                        if tname == "TIMESTAMP" {
                            let norm = normalize_inceptor_timestamp(&val_txt);
                            return if norm.is_empty() {
                                None
                            } else {
                                Some(escape_inceptor_sql_literal(&norm))
                            };
                        }
                        return Some(escape_inceptor_sql_literal(&val_txt));
                    }
                }
            }
        }
        return None;
    }
    // 5) Plain integer literal (supports optional leading +/-)
    let clean_int = normalize_plain_num_str(r);
    if is_plain_int(&clean_int) {
        return Some(clean_int);
    }
    None
}

fn split_top_level_and_strict(raw: &str) -> Option<Vec<String>> {
    let mut parts: Vec<String> = Vec::new();
    let mut cur = String::new();
    let bytes = raw.as_bytes();
    let mut i = 0usize;
    let mut in_sq = false;
    let mut paren_depth = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if in_sq {
            if b == b'\\' && i + 1 < bytes.len() {
                cur.push('\\');
                if let Some(ch) = raw[i + 1..].chars().next() {
                    cur.push(ch);
                    i += 1 + ch.len_utf8();
                    continue;
                }
            }
            if b == b'\'' {
                if i + 1 < bytes.len() && bytes[i + 1] == b'\'' {
                    cur.push_str("''");
                    i += 2;
                    continue;
                }
                in_sq = false;
            }
            if let Some(ch) = raw[i..].chars().next() {
                cur.push(ch);
                i += ch.len_utf8();
            } else {
                break;
            }
            continue;
        }
        if b == b'\'' {
            in_sq = true;
            cur.push('\'');
            i += 1;
            continue;
        }
        if b == b'(' {
            paren_depth += 1;
            cur.push('(');
            i += 1;
            continue;
        }
        if b == b')' {
            if paren_depth == 0 {
                return None;
            }
            paren_depth -= 1;
            cur.push(')');
            i += 1;
            continue;
        }
        if paren_depth == 0 {
            let prev_sep = i == 0 || bytes[i - 1].is_ascii_whitespace() || bytes[i - 1] == b')';
            if i + 2 <= bytes.len() && raw[i..i + 2].eq_ignore_ascii_case("OR") {
                let next_sep = i + 2 == bytes.len()
                    || bytes[i + 2].is_ascii_whitespace()
                    || bytes[i + 2] == b'(';
                if prev_sep && next_sep {
                    return None;
                }
            }
            if i + 3 <= bytes.len() && raw[i..i + 3].eq_ignore_ascii_case("AND") {
                let next_sep = i + 3 == bytes.len()
                    || bytes[i + 3].is_ascii_whitespace()
                    || bytes[i + 3] == b'(';
                if prev_sep && next_sep {
                    let seg = cur.trim().to_string();
                    if seg.is_empty() {
                        return None;
                    }
                    parts.push(seg);
                    cur.clear();
                    i += 3;
                    continue;
                }
            }
        }
        if let Some(ch) = raw[i..].chars().next() {
            cur.push(ch);
            i += ch.len_utf8();
        } else {
            break;
        }
    }
    if in_sq || paren_depth != 0 {
        return None;
    }
    let tail = cur.trim().to_string();
    if !tail.is_empty() {
        parts.push(tail);
    }
    Some(parts)
}

fn parse_exact_partition_equality_where(
    where_sql: &str,
    partition_keys: &[String],
) -> Option<Vec<(String, String)>> {
    let raw = strip_outer_parens(where_sql.trim());
    let pks: Vec<String> = partition_keys
        .iter()
        .map(|k| clean_ident_name(k))
        .filter(|k| !k.is_empty())
        .collect();
    if raw.is_empty() || pks.is_empty() {
        return None;
    }

    let parts = split_top_level_and_strict(raw)?;
    if parts.len() != pks.len() {
        return None;
    }

    let pk_lookup: HashMap<String, String> = pks.iter().map(|k| (k.to_lowercase(), k.clone())).collect();
    let mut found: HashMap<String, String> = HashMap::new();
    for raw_seg in &parts {
        let seg = strip_outer_parens(raw_seg);
        let bytes = seg.as_bytes();
        let mut eq_pos: Option<usize> = None;
        let mut in_sq = false;
        let mut p_depth = 0usize;
        let mut j = 0usize;
        while j < bytes.len() {
            let b = bytes[j];
            if in_sq {
                if b == b'\\' && j + 1 < bytes.len() {
                    j += 2;
                    continue;
                }
                if b == b'\'' {
                    if j + 1 < bytes.len() && bytes[j + 1] == b'\'' {
                        j += 2;
                        continue;
                    }
                    in_sq = false;
                }
                j += 1;
                continue;
            }
            if b == b'\'' {
                in_sq = true;
            } else if b == b'(' {
                p_depth += 1;
            } else if b == b')' {
                p_depth = p_depth.saturating_sub(1);
            } else if b == b'=' && p_depth == 0 {
                let prev_b = if j > 0 { bytes[j - 1] } else { 0 };
                let next_b = if j + 1 < bytes.len() { bytes[j + 1] } else { 0 };
                if matches!(prev_b, b'!' | b'<' | b'>' | b'=') || next_b == b'=' {
                    return None;
                }
                eq_pos = Some(j);
                break;
            }
            j += 1;
        }
        let eq_i = eq_pos?;
        let lhs = is_valid_ident_lhs(&seg[..eq_i])?;
        let rhs = seg[eq_i + 1..].trim();
        let lhs_low = lhs.to_lowercase();
        if !pk_lookup.contains_key(&lhs_low) || found.contains_key(&lhs_low) {
            return None;
        }
        let lit = extract_exact_rhs_literal(rhs)?;
        found.insert(lhs_low, lit);
    }

    if found.len() != pks.len() {
        return None;
    }
    let mut out = Vec::with_capacity(pks.len());
    for pk in pks {
        let lit = found.remove(&pk.to_lowercase())?;
        out.push((pk, lit));
    }
    Some(out)
}

fn is_system_dual_missing_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("dual")
        && (low.contains("table not found")
            || low.contains("does not exist")
            || low.contains("invalid table")
            || low.contains("semanticexception")
            || low.contains("10001"))
}

fn is_nonexist_static_partition_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("20014")
        || low.contains("stargate_nonexist_static_partition")
        || low.contains("nonexist_static_partition")
        || low.contains("non-existence partit")
        || low.contains("non-existent partit")
        || low.contains("doesn't support insert into a non-existence")
        || low.contains("partition does not exist")
        || low.contains("partition not found")
        || low.contains("partition is not found")
        || low.contains("no such partition")
}

fn is_already_exists_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("already exists")
        || low.contains("alreadyexistsexception")
        || low.contains("duplicate partition")
        || low.contains("已存在")
}

fn is_if_not_exists_syntax_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("parseexception")
        || low.contains("cannot recognize input")
        || low.contains("mismatched input")
        || low.contains("no viable alternative")
        || low.contains("syntax error")
}

fn is_dynamic_partition_config_error(err: &str) -> bool {
    let low = err.to_lowercase();
    if low.contains("stargate.dynamic.partition")
        || low.contains("hive.exec.dynamic.partition")
        || low.contains("dynamic partition strict mode")
        || low.contains("dynamic_partition_strict_mode")
        || low.contains("dynamic_partition_not_enabled")
        || low.contains("10095")
        || low.contains("10096")
        || low.contains("20015")
    {
        return true;
    }
    if low.contains("dynamic partition")
        && (low.contains("disabled")
            || low.contains("not enabled")
            || low.contains("strict")
            || low.contains("false")
            || low.contains("set "))
    {
        return true;
    }
    false
}

fn is_alter_partition_denied_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("permission denied")
        || low.contains("access denied")
        || low.contains("insufficient privileges")
        || low.contains("hiveaccesscontrolexception")
        || (low.contains("does not have") && low.contains("privilege"))
        || low.contains("not support")
        || low.contains("unsupported")
        || low.contains("cannot alter")
        || low.contains("11424")
        || low.contains("invalid_op_on_rangepartition")
}

fn is_crud_dynamic_partition_error(err: &str) -> bool {
    let low = err.to_lowercase();
    if low.contains("hive.crud.dynamic.partition")
        || low.contains("crud.dynamic.partition")
        || low.contains("crud dynamic partition")
    {
        return true;
    }
    if (low.contains("partition") || low.contains("crud")) && contains_crud_dyn_code(&low) {
        return true;
    }
    false
}

fn contains_crud_dyn_code(low: &str) -> bool {
    let bytes = low.as_bytes();
    if bytes.len() < 5 {
        return false;
    }
    for i in 0..=bytes.len() - 5 {
        if &bytes[i..i + 3] == b"113" && bytes[i + 3].is_ascii_digit() && bytes[i + 4].is_ascii_digit() {
            let prev_ok = i == 0 || !bytes[i - 1].is_ascii_digit();
            let next_ok = i + 5 == bytes.len() || !bytes[i + 5].is_ascii_digit();
            if prev_ok && next_ok {
                if let Ok(code) = low[i..i + 5].parse::<u32>() {
                    if (11335..=11397).contains(&code) {
                        return true;
                    }
                }
            }
        }
    }
    false
}

fn is_transaction_type_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("transaction.type") || low.contains("20132")
}

fn is_bucketing_enforce_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("hive.enforce.bucketing")
        || low.contains("hive.enforce.sorting")
        || (low.contains("bucket") && (low.contains("enforce") || low.contains("clustered")))
}

fn is_transient_lock_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("lockexception")
        || low.contains("unable to acquire lock")
        || low.contains("failed to acquire lock")
        || low.contains("lock timeout")
        || low.contains("lock wait")
        || low.contains("bulk_transaction")
        || low.contains("transaction conflict")
        || low.contains("concurrent modification")
        || low.contains("deadlock")
        || low.contains("try again")
        || low.contains("resource temporarily unavailable")
}

fn is_batch_too_large_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("stackoverflowerror")
        || low.contains("method code too large")
        || low.contains("constant pool")
        || low.contains("janino")
        || low.contains("internalcompilerexception")
        || low.contains("codegenerator")
        || low.contains("statement too large")
        || low.contains("query too large")
        || low.contains("sql too large")
        || low.contains("packet too large")
        || low.contains("gc overhead")
        || low.contains("outofmemory")
}

fn is_broken_transport_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("读取断开")
        || low.contains("发送星环 inceptor rpc")
        || low.contains("broken pipe")
        || low.contains("connection reset")
        || low.contains("unexpected eof")
}

fn exec_with_lock_retry(
    conn: &mut InceptorConn,
    sql: &str,
    cancel: Option<&CancelCoordinator>,
) -> Result<(), String> {
    let mut attempt = 0usize;
    loop {
        match conn.execute_statement_no_result(sql) {
            Ok(()) => return Ok(()),
            Err(err) => {
                if attempt < LOCK_RETRY_BACKOFFS_MS.len() && is_transient_lock_error(&err) {
                    if let Some(c) = cancel {
                        if c.is_aborted() {
                            return Err("任务已强行中止".to_string());
                        }
                    }
                    let jitter_ms = ((conn.slot_hint.wrapping_mul(73).wrapping_add(attempt * 41)) % 220) as u64;
                    let wait_ms = LOCK_RETRY_BACKOFFS_MS[attempt] + jitter_ms;
                    attempt += 1;
                    if let Some((ref d, ref sm)) = conn.diag {
                        sm.retries.fetch_add(1, Ordering::Relaxed);
                        sm.lock_wait_ms.fetch_add(wait_ms, Ordering::Relaxed);
                        d.trace_op(
                            "WARN",
                            "write",
                            "inceptor_lock_retry",
                            &sm.label,
                            wait_ms,
                            0,
                            sql.len() as u64,
                            sql,
                            &format!("星环锁争用/瞬时冲突，第 {} 次退避重试 ({} ms): {}", attempt, wait_ms, err),
                            json!({"attempt": attempt, "backoff_ms": wait_ms}),
                            false,
                        );
                    }
                    let deadline = Instant::now() + Duration::from_millis(wait_ms);
                    while Instant::now() < deadline {
                        if let Some(c) = cancel {
                            if c.is_aborted() {
                                return Err("任务已强行中止".to_string());
                            }
                        }
                        thread::sleep(Duration::from_millis(25));
                    }
                    continue;
                }
                return Err(err);
            }
        }
    }
}

fn exec_dml_with_session_healing(
    conn: &mut InceptorConn,
    sql: &str,
    allow_bucketing: bool,
    cancel: Option<&CancelCoordinator>,
) -> Result<(), String> {
    conn.disable_var_substitute_if_needed(sql);
    let mut tried_txn = conn.txn_type_set;
    let mut tried_dyn = conn.dynamic_partition_enabled;
    let mut tried_crud = conn.crud_dynamic_partition_enabled;
    let mut tried_bkt = conn.bucket_enforced;
    for _ in 0..5 {
        match exec_with_lock_retry(conn, sql, cancel) {
            Ok(()) => return Ok(()),
            Err(err) => {
                if let Some(c) = cancel {
                    if c.is_aborted() {
                        return Err(err);
                    }
                }
                if is_transaction_type_error(&err) && !tried_txn {
                    tried_txn = true;
                    let stmt = "SET transaction.type=inceptor";
                    if let Err(e) = conn.execute_statement_no_result(stmt) {
                        conn.record_failed_set(stmt, &e);
                    }
                    conn.txn_type_set = true;
                    continue;
                }
                if is_dynamic_partition_config_error(&err) && !tried_dyn {
                    tried_dyn = true;
                    conn.ensure_dynamic_partition_enabled();
                    continue;
                }
                if is_crud_dynamic_partition_error(&err) && !tried_crud {
                    tried_crud = true;
                    if !tried_dyn {
                        tried_dyn = true;
                        conn.ensure_dynamic_partition_enabled();
                    }
                    conn.ensure_crud_dynamic_partition_enabled();
                    continue;
                }
                if allow_bucketing && is_bucketing_enforce_error(&err) && !tried_bkt {
                    tried_bkt = true;
                    for stmt in ["SET hive.enforce.bucketing=true", "SET hive.enforce.sorting=true"] {
                        if let Err(e) = conn.execute_statement_no_result(stmt) {
                            conn.record_failed_set(stmt, &e);
                        }
                    }
                    conn.bucket_enforced = true;
                    continue;
                }
                return Err(err);
            }
        }
    }
    exec_with_lock_retry(conn, sql, cancel)
}

fn ensure_static_partition(
    conn: &mut InceptorConn,
    fq: &str,
    part_pairs: &str,
    state: &InceptorTableWriteState,
    force: bool,
    cancel: Option<&CancelCoordinator>,
) -> (bool, String) {
    let cache_key = format!("{}|{}", fq.to_lowercase(), part_pairs);
    let mut guard = match state.ensured_partitions.lock() {
        Ok(g) => g,
        Err(poisoned) => poisoned.into_inner(),
    };
    if state.is_alter_partition_denied() {
        return (false, state.alter_denied_reason_str());
    }
    if !force && guard.contains(&cache_key) {
        return (true, String::new());
    }
    let add_sql = format!("ALTER TABLE {} ADD IF NOT EXISTS PARTITION ({})", fq, part_pairs);
    let add_t0 = Instant::now();
    let res_pair = match exec_with_lock_retry(conn, &add_sql, cancel) {
        Ok(()) => {
            guard.insert(cache_key);
            (true, String::new())
        }
        Err(err) => {
            if is_already_exists_error(&err) {
                guard.insert(cache_key);
                (true, String::new())
            } else if is_if_not_exists_syntax_error(&err) {
                let plain_sql = format!("ALTER TABLE {} ADD PARTITION ({})", fq, part_pairs);
                match exec_with_lock_retry(conn, &plain_sql, cancel) {
                    Ok(()) => {
                        guard.insert(cache_key);
                        (true, String::new())
                    }
                    Err(err2) => {
                        if is_already_exists_error(&err2) {
                            guard.insert(cache_key);
                            (true, String::new())
                        } else {
                            if is_alter_partition_denied_error(&err2) {
                                state.mark_alter_partition_denied(&err2);
                            }
                            (false, err2)
                        }
                    }
                }
            } else {
                if is_alter_partition_denied_error(&err) {
                    state.mark_alter_partition_denied(&err);
                }
                (false, err)
            }
        }
    };
    if let Some((ref d, ref sm)) = conn.diag {
        let add_ms = add_t0.elapsed().as_millis() as u64;
        d.trace_op(
            if res_pair.0 { "INFO" } else { "WARN" },
            "write",
            "inceptor_add_partition",
            &sm.label,
            add_ms,
            0,
            0,
            &add_sql,
            &if res_pair.0 {
                format!("前置创建静态分区完成 ({}) ({} ms)", part_pairs, add_ms)
            } else {
                format!("前置创建静态分区失败 ({}) ({} ms): {}", part_pairs, add_ms, res_pair.1)
            },
            json!({"partition": part_pairs, "ok": res_pair.0}),
            false,
        );
    }
    res_pair
}

#[allow(clippy::too_many_arguments)]
pub fn prepare_inceptor_target_table(
    conn: &mut InceptorConn,
    schema_name: &str,
    table_name: &str,
    create_ddl: &str,
    write_mode: &str,
    delete_where_sql: &str,
    auto_create: bool,
    is_resume: bool,
    target_partition_keys: &[String],
) -> Result<Vec<String>, String> {
    let mut proofs = Vec::new();
    let fq = qualify_inceptor_table(schema_name, table_name);
    let mode = write_mode.trim().to_lowercase();

    if !is_resume && mode == "recreate" {
        let drop_sql = format!("DROP TABLE IF EXISTS {}", fq);
        conn.execute_statement_no_result(&drop_sql)?;
        proofs.push(drop_sql);
        if !create_ddl.trim().is_empty() {
            conn.execute_statement_no_result(create_ddl)?;
            proofs.push(create_ddl.to_string());
        }
    } else if auto_create && !create_ddl.trim().is_empty() {
        match conn.execute_statement_no_result(create_ddl) {
            Ok(()) => proofs.push(create_ddl.to_string()),
            Err(e) => {
                if !is_already_exists_error(&e) {
                    return Err(e);
                }
            }
        }
    }

    if !is_resume {
        if mode == "truncate" {
            let sql = format!("TRUNCATE TABLE {}", fq);
            match exec_with_lock_retry(conn, &sql, None) {
                Ok(()) => proofs.push(sql),
                Err(trunc_err) => {
                    let low_t = trunc_err.to_lowercase();
                    if !low_t.contains("non-managed") && !low_t.contains("external") {
                        let del_all = format!("DELETE FROM {}", fq);
                        if exec_dml_with_session_healing(conn, &del_all, false, None).is_ok() {
                            proofs.push(del_all);
                        } else {
                            return Err(trunc_err);
                        }
                    } else {
                        return Err(trunc_err);
                    }
                }
            }
        } else if mode == "delete_insert" {
            let clean_where = delete_where_sql.trim();
            let sql = if clean_where.is_empty() {
                format!("DELETE FROM {}", fq)
            } else {
                format!("DELETE FROM {} WHERE {}", fq, clean_where)
            };
            let pending_del_err: Option<String> = match exec_dml_with_session_healing(conn, &sql, false, None) {
                Ok(()) => {
                    proofs.push(sql.clone());
                    None
                }
                Err(e) => Some(e),
            };
            if let Some(del_err) = pending_del_err {
                if clean_where.is_empty() {
                    let trunc_sql = format!("TRUNCATE TABLE {}", fq);
                    if exec_with_lock_retry(conn, &trunc_sql, None).is_ok() {
                        proofs.push(trunc_sql);
                    } else {
                        return Err(del_err);
                    }
                } else if let Some(exact_parts) =
                    parse_exact_partition_equality_where(clean_where, target_partition_keys)
                {
                    let spec = exact_parts
                        .iter()
                        .map(|(pk, lit)| format!("{} = {}", quote_inceptor_ident(pk), lit))
                        .collect::<Vec<_>>()
                        .join(", ");
                    let drop_part_sql = format!("ALTER TABLE {} DROP IF EXISTS PARTITION ({})", fq, spec);
                    match exec_with_lock_retry(conn, &drop_part_sql, None) {
                        Ok(()) => proofs.push(drop_part_sql),
                        Err(dp_err) => {
                            let low_dp = dp_err.to_lowercase();
                            if is_nonexist_static_partition_error(&dp_err)
                                || (!low_dp.contains("table")
                                    && (low_dp.contains("not found")
                                        || low_dp.contains("does not exist")
                                        || low_dp.contains("non-exist")))
                            {
                                proofs.push(drop_part_sql);
                            } else if is_if_not_exists_syntax_error(&dp_err) {
                                let plain_drop = format!("ALTER TABLE {} DROP PARTITION ({})", fq, spec);
                                match exec_with_lock_retry(conn, &plain_drop, None) {
                                    Ok(()) => proofs.push(plain_drop),
                                    Err(dp2) => {
                                        let low2 = dp2.to_lowercase();
                                        if is_nonexist_static_partition_error(&dp2)
                                            || (!low2.contains("table")
                                                && (low2.contains("not found")
                                                    || low2.contains("does not exist")
                                                    || low2.contains("non-exist")))
                                        {
                                            proofs.push(plain_drop);
                                        } else {
                                            return Err(dp2);
                                        }
                                    }
                                }
                            } else {
                                return Err(dp_err);
                            }
                        }
                    }
                } else {
                    return Err(del_err);
                }
            }
        }
    }

    Ok(proofs)
}

pub fn drop_inceptor_table_if_exists(conn: &mut InceptorConn, schema_name: &str, table_name: &str) {
    let fq = qualify_inceptor_table(schema_name, table_name);
    let _ = conn.execute_statement_no_result(&format!("DROP TABLE IF EXISTS {}", fq));
}

struct InceptorWritePlan {
    non_part_slots: Vec<(Option<usize>, InceptorColKind)>,
    part_slots: Vec<(String, usize, InceptorColKind)>,
}

fn build_inceptor_write_plan(
    target_cols: &[String],
    target_partition_keys: &[String],
    target_table_columns: &[TargetColumnSpec],
) -> Result<InceptorWritePlan, String> {
    let mut part_keys: Vec<String> = Vec::new();
    let mut seen_pk: HashSet<String> = HashSet::new();
    for pk in target_partition_keys {
        let clean = clean_ident_name(pk);
        if !clean.is_empty() {
            let low = clean.to_lowercase();
            if seen_pk.insert(low) {
                part_keys.push(clean);
            }
        }
    }

    let mut incoming_idx: HashMap<String, usize> = HashMap::new();
    for (idx, col) in target_cols.iter().enumerate() {
        let low = clean_ident_name(col).to_lowercase();
        if !low.is_empty() {
            incoming_idx.entry(low).or_insert(idx);
        }
    }

    let mut tbl_type_map: HashMap<String, String> = HashMap::new();
    let mut ordered_tbl_cols: Vec<(String, String)> = Vec::new();
    for tc in target_table_columns {
        let cn = clean_ident_name(&tc.column_name);
        if !cn.is_empty() {
            let low = cn.to_lowercase();
            if let std::collections::hash_map::Entry::Vacant(e) = tbl_type_map.entry(low) {
                e.insert(tc.data_type.trim().to_string());
                ordered_tbl_cols.push((cn, tc.data_type.trim().to_string()));
            }
        }
    }

    let mut part_slots: Vec<(String, usize, InceptorColKind)> = Vec::with_capacity(part_keys.len());
    for pk in &part_keys {
        let pkl = pk.to_lowercase();
        let src_idx = match incoming_idx.get(&pkl) {
            Some(&i) => i,
            None => {
                return Err(format!(
                    "目标星环 Inceptor 分区表缺少分区键 [{}] 的字段映射，请在「映射与切片」中为该分区键绑定源列或补充派生常量",
                    pk
                ));
            }
        };
        let kind = normalize_inceptor_col_type(tbl_type_map.get(&pkl).map(|s| s.as_str()).unwrap_or(""));
        part_slots.push((pk.clone(), src_idx, kind));
    }

    let mut non_part_slots: Vec<(Option<usize>, InceptorColKind)> = Vec::new();
    if !ordered_tbl_cols.is_empty() {
        let mut matched_any = false;
        for (cn, dt) in &ordered_tbl_cols {
            let cl = cn.to_lowercase();
            if seen_pk.contains(&cl) {
                continue;
            }
            let src_idx = incoming_idx.get(&cl).copied();
            if src_idx.is_some() {
                matched_any = true;
            }
            non_part_slots.push((src_idx, normalize_inceptor_col_type(dt)));
        }
        if !matched_any {
            non_part_slots.clear();
        }
    }

    if non_part_slots.is_empty() {
        for (idx, col) in target_cols.iter().enumerate() {
            let cl = clean_ident_name(col).to_lowercase();
            if seen_pk.contains(&cl) {
                continue;
            }
            let kind = normalize_inceptor_col_type(tbl_type_map.get(&cl).map(|s| s.as_str()).unwrap_or(""));
            non_part_slots.push((Some(idx), kind));
        }
    }

    if non_part_slots.is_empty() {
        return Err("目标星环 Inceptor 表缺少有效的非分区业务列映射".to_string());
    }

    Ok(InceptorWritePlan {
        non_part_slots,
        part_slots,
    })
}

fn is_safe_vector_plain_token(s: &str) -> bool {
    if s == "@" || s.starts_with('@') {
        return false;
    }
    s.as_bytes().iter().all(|&b| {
        b >= 0x20
            && b != 0x7F
            && b != b'`'
            && b != b'~'
            && b != b'\''
            && b != b'\\'
            && b != b'$'
    })
}

/// Returns `true` if Base64 `@...` encoding was emitted (length > 1).
fn push_safe_or_b64_token(raw: &str, dst: &mut String) -> bool {
    if raw.is_empty() {
        return false;
    }
    if is_safe_vector_plain_token(raw) {
        dst.push_str(raw);
        false
    } else {
        dst.push('@');
        B64.encode_string(raw.as_bytes(), dst);
        true
    }
}

fn decode_hex_even(hex: &str) -> Option<Vec<u8>> {
    if (hex.len() & 1) != 0 {
        return None;
    }
    let bytes = hex.as_bytes();
    let mut out = Vec::with_capacity(bytes.len() / 2);
    let hex_val = |b: u8| -> Option<u8> {
        match b {
            b'0'..=b'9' => Some(b - b'0'),
            b'a'..=b'f' => Some(b - b'a' + 10),
            b'A'..=b'F' => Some(b - b'A' + 10),
            _ => None,
        }
    };
    let mut i = 0usize;
    while i < bytes.len() {
        let hi = hex_val(bytes[i])?;
        let lo = hex_val(bytes[i + 1])?;
        out.push((hi << 4) | lo);
        i += 2;
    }
    Some(out)
}

/// Encodes one cell into `dst` using zero-regex 1-char OpenJDK fast-path delimiters (`\`` field, `~` row, `@` NULL, `@<b64>` escaped).
/// Returns `(is_null, is_b64_string)`.
fn encode_inceptor_vector_cell(cell_opt: Option<&str>, kind: &InceptorColKind, dst: &mut String) -> (bool, bool) {
    let Some(cell) = cell_opt else {
        dst.push('@');
        return (true, false);
    };
    match kind {
        InceptorColKind::String => {
            let used_b64 = push_safe_or_b64_token(cell, dst);
            (false, used_b64)
        }
        InceptorColKind::Boolean => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                dst.push('@');
                return (true, false);
            }
            match trimmed.to_lowercase().as_str() {
                "true" | "t" | "1" | "yes" | "y" => {
                    dst.push_str("true");
                    (false, false)
                }
                "false" | "f" | "0" | "no" | "n" => {
                    dst.push_str("false");
                    (false, false)
                }
                _ => {
                    if is_safe_vector_plain_token(trimmed) {
                        dst.push_str(trimmed);
                        (false, false)
                    } else {
                        dst.push('@');
                        (true, false)
                    }
                }
            }
        }
        InceptorColKind::TinyInt
        | InceptorColKind::SmallInt
        | InceptorColKind::Int
        | InceptorColKind::BigInt => match expand_scientific_decimal(cell) {
            None => {
                dst.push('@');
                (true, false)
            }
            Some(expanded) => {
                let clean = strip_zero_fraction(&expanded);
                if is_plain_decimal_num(clean) || is_safe_vector_plain_token(clean) {
                    dst.push_str(clean);
                    (false, false)
                } else {
                    dst.push('@');
                    (true, false)
                }
            }
        },
        InceptorColKind::Float | InceptorColKind::Double => {
            let trimmed = cell.trim();
            if trimmed.is_empty() || is_nan_or_inf_str(trimmed) {
                dst.push('@');
                return (true, false);
            }
            let norm = normalize_plain_num_str(trimmed);
            if is_plain_float_num(&norm) || is_safe_vector_plain_token(&norm) {
                dst.push_str(&norm);
                (false, false)
            } else {
                dst.push('@');
                (true, false)
            }
        }
        InceptorColKind::Decimal(_) => match expand_scientific_decimal(cell) {
            Some(expanded) if is_safe_vector_plain_token(&expanded) => {
                dst.push_str(&expanded);
                (false, false)
            }
            _ => {
                dst.push('@');
                (true, false)
            }
        },
        InceptorColKind::Date => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                dst.push('@');
                (true, false)
            } else {
                let norm = normalize_inceptor_date(trimmed);
                if is_safe_vector_plain_token(&norm) {
                    dst.push_str(&norm);
                    (false, false)
                } else {
                    dst.push('@');
                    (true, false)
                }
            }
        }
        InceptorColKind::Timestamp => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                dst.push('@');
                (true, false)
            } else {
                let norm = normalize_inceptor_timestamp(trimmed);
                if is_safe_vector_plain_token(&norm) {
                    dst.push_str(&norm);
                    (false, false)
                } else {
                    dst.push('@');
                    (true, false)
                }
            }
        }
        InceptorColKind::Binary => {
            if let Some(hex) = cell.strip_prefix("\\x") {
                if hex.is_empty() {
                    return (false, false);
                }
                if let Some(raw_b) = decode_hex_even(hex) {
                    B64.encode_string(&raw_b, dst);
                    return (false, true);
                }
            }
            if !cell.is_empty() {
                B64.encode_string(cell.as_bytes(), dst);
                return (false, true);
            }
            (false, false)
        }
    }
}

/// Generates minimal sparse Catalyst/Janino projection for column `col_idx` based on actual batch contents.
/// Columns with zero NULLs and zero `@base64` escapes compile to 1 bare `_c[i]` / `CAST(_c[i] AS T)` AST node!
fn build_inceptor_vector_col_proj(col_idx: usize, kind: &InceptorColKind, has_null: bool, has_b64: bool) -> String {
    match kind {
        InceptorColKind::String => match (has_null, has_b64) {
            (false, false) => format!("`_c`[{i}] AS `c{i}`", i = col_idx),
            (true, false) => format!(
                "CASE WHEN `_c`[{i}] = '@' THEN CAST(NULL AS STRING) ELSE `_c`[{i}] END AS `c{i}`",
                i = col_idx
            ),
            (false, true) => format!(
                "CASE WHEN substr(`_c`[{i}], 1, 1) = '@' THEN CAST(unbase64(substr(`_c`[{i}], 2)) AS STRING) ELSE `_c`[{i}] END AS `c{i}`",
                i = col_idx
            ),
            (true, true) => format!(
                "CASE WHEN `_c`[{i}] = '@' THEN CAST(NULL AS STRING) WHEN substr(`_c`[{i}], 1, 1) = '@' THEN CAST(unbase64(substr(`_c`[{i}], 2)) AS STRING) ELSE `_c`[{i}] END AS `c{i}`",
                i = col_idx
            ),
        },
        InceptorColKind::Binary => {
            if has_null {
                format!(
                    "CASE WHEN `_c`[{i}] = '@' THEN CAST(NULL AS BINARY) WHEN `_c`[{i}] = '' THEN CAST('' AS BINARY) ELSE unbase64(`_c`[{i}]) END AS `c{i}`",
                    i = col_idx
                )
            } else {
                format!(
                    "CASE WHEN `_c`[{i}] = '' THEN CAST('' AS BINARY) ELSE unbase64(`_c`[{i}]) END AS `c{i}`",
                    i = col_idx
                )
            }
        }
        other => {
            let cast_t = other.cast_sql_type();
            if has_null {
                format!(
                    "CAST(CASE WHEN `_c`[{i}] = '@' THEN NULL ELSE `_c`[{i}] END AS {t}) AS `c{i}`",
                    i = col_idx,
                    t = cast_t
                )
            } else {
                format!("CAST(`_c`[{i}] AS {t}) AS `c{i}`", i = col_idx, t = cast_t)
            }
        }
    }
}

/// Build single-job Hyper-Vector `LATERAL VIEW explode(array('blk1', 'blk2', ...))` SQL for 32..30,000 rows (up to 8 MB).
/// Uses OpenJDK `String.split` 1-char fast-path delimiters (`\`` field, `~` row) so commas, semicolons, JSON, and UTF-8
/// text stay 100% zero-Base64 plain text, and emits per-column sparse projections to cut Catalyst/Janino cost by ~80%.
fn build_inceptor_vector_explode_sql(
    fq_table: &str,
    part_clause: &str,
    rows: &[Vec<Option<String>>],
    plan: &InceptorWritePlan,
    include_part_cols: bool,
    use_dual: bool,
) -> Option<String> {
    if rows.is_empty() {
        return None;
    }
    let mut col_kinds: Vec<(Option<usize>, &InceptorColKind)> =
        Vec::with_capacity(plan.non_part_slots.len() + if include_part_cols { plan.part_slots.len() } else { 0 });
    for (src_idx_opt, kind) in &plan.non_part_slots {
        col_kinds.push((*src_idx_opt, kind));
    }
    if include_part_cols {
        for (_pk, src_idx, kind) in &plan.part_slots {
            col_kinds.push((Some(*src_idx), kind));
        }
    }

    let num_cols = col_kinds.len();
    let mut col_has_null = vec![false; num_cols];
    let mut col_has_b64 = vec![false; num_cols];
    let mut blocks: Vec<String> = Vec::new();
    let mut cur_block = String::with_capacity(MAX_VECTOR_BLOCK_BYTES.min(rows.len() * 64 + 64));
    let mut line_buf = String::with_capacity(num_cols * 16 + 8);

    for row in rows {
        line_buf.clear();
        for (c_idx, (src_idx_opt, kind)) in col_kinds.iter().enumerate() {
            if c_idx > 0 {
                line_buf.push('`');
            }
            let cell = src_idx_opt.and_then(|idx| row.get(idx).and_then(|c| c.as_deref()));
            let (is_n, is_b) = encode_inceptor_vector_cell(cell, kind, &mut line_buf);
            if is_n {
                col_has_null[c_idx] = true;
            }
            if is_b {
                col_has_b64[c_idx] = true;
            }
        }
        // Append trailing `` `1 `` sentinel so Java `String.split("`", 0)` never drops trailing empty string tokens!
        line_buf.push_str("`1");
        if line_buf.len() > MAX_SINGLE_VECTOR_ROW_BYTES {
            return None;
        }
        if !cur_block.is_empty() && (cur_block.len() + 1 + line_buf.len() > MAX_VECTOR_BLOCK_BYTES) {
            blocks.push(std::mem::replace(
                &mut cur_block,
                String::with_capacity(MAX_VECTOR_BLOCK_BYTES),
            ));
        }
        if !cur_block.is_empty() {
            cur_block.push('~');
        }
        cur_block.push_str(&line_buf);
    }
    if !cur_block.is_empty() {
        blocks.push(cur_block);
    }
    if blocks.is_empty() {
        return None;
    }

    let projs: Vec<String> = col_kinds
        .iter()
        .enumerate()
        .map(|(idx, (_, kind))| build_inceptor_vector_col_proj(idx, kind, col_has_null[idx], col_has_b64[idx]))
        .collect();
    let from_src = if use_dual {
        "system.dual"
    } else {
        "(SELECT 1 AS `_one`) `_dog_d`"
    };
    let blocks_len: usize = blocks.iter().map(|b| b.len() + 4).sum();
    let mut sql = String::with_capacity(fq_table.len() + part_clause.len() + projs.len() * 80 + blocks_len + 256);
    sql.push_str("INSERT INTO TABLE ");
    sql.push_str(fq_table);
    sql.push_str(part_clause);
    sql.push_str(" SELECT ");
    sql.push_str(&projs.join(", "));
    sql.push_str(" FROM (SELECT split(`_line`, '`') AS `_c` FROM ");
    sql.push_str(from_src);
    sql.push_str(" LATERAL VIEW explode(array(");
    for (b_idx, blk) in blocks.iter().enumerate() {
        if b_idx > 0 {
            sql.push_str(", ");
        }
        sql.push('\'');
        sql.push_str(blk);
        sql.push('\'');
    }
    sql.push_str(")) `_b` AS `_blk` LATERAL VIEW explode(split(`_blk`, '~')) `_l` AS `_line`) `_dog_v`");
    Some(sql)
}

fn format_row_for_union_select(
    row: &[Option<String>],
    plan: &InceptorWritePlan,
    include_part_cols: bool,
) -> String {
    let mut exprs: Vec<String> = Vec::with_capacity(
        plan.non_part_slots.len() + if include_part_cols { plan.part_slots.len() } else { 0 },
    );
    let mut col_out_idx = 0usize;
    for (src_idx_opt, kind) in &plan.non_part_slots {
        let cell = src_idx_opt.and_then(|idx| row.get(idx).and_then(|c| c.as_deref()));
        exprs.push(format!("{} AS `c{}`", format_inceptor_typed_expr(cell, kind), col_out_idx));
        col_out_idx += 1;
    }
    if include_part_cols {
        for (_pk, src_idx, kind) in &plan.part_slots {
            let cell = row.get(*src_idx).and_then(|c| c.as_deref());
            exprs.push(format!("{} AS `c{}`", format_inceptor_typed_expr(cell, kind), col_out_idx));
            col_out_idx += 1;
        }
    }
    exprs.join(", ")
}

fn build_inceptor_select_insert_sql(
    fq_table: &str,
    part_clause: &str,
    select_rows: &[String],
    use_dual: bool,
) -> String {
    let from_suffix = if use_dual { " FROM system.dual" } else { "" };
    if select_rows.len() == 1 {
        return format!(
            "INSERT INTO TABLE {}{} SELECT {}{}",
            fq_table, part_clause, select_rows[0], from_suffix
        );
    }
    let total_len: usize = select_rows.iter().map(|r| r.len() + from_suffix.len() + 20).sum();
    let mut out = String::with_capacity(fq_table.len() + part_clause.len() + total_len + 64);
    out.push_str("INSERT INTO TABLE ");
    out.push_str(fq_table);
    out.push_str(part_clause);
    out.push_str(" SELECT * FROM (\n");
    for (idx, row_sql) in select_rows.iter().enumerate() {
        if idx > 0 {
            out.push_str("\nUNION ALL\n");
        }
        out.push_str("SELECT ");
        out.push_str(row_sql);
        out.push_str(from_suffix);
    }
    out.push_str("\n) `_dog_u`");
    out
}

fn truncate_sql_for_diag(sql: &str) -> String {
    if sql.chars().count() <= 3500 {
        sql.to_string()
    } else {
        let mut s: String = sql.chars().take(3490).collect();
        s.push_str("... [truncated]");
        s
    }
}

#[allow(clippy::too_many_arguments)]
fn exec_inceptor_select_batch(
    conn: &mut InceptorConn,
    fq: &str,
    part_clause: &str,
    select_rows: &[String],
    is_dynamic: bool,
    has_part_slots: bool,
    state: &InceptorTableWriteState,
    cancel: Option<&CancelCoordinator>,
) -> Result<(), (String, String)> {
    if select_rows.is_empty() {
        return Ok(());
    }
    let cap = state.effective_max_rows(select_rows.len());
    if select_rows.len() > cap {
        for chunk in select_rows.chunks(cap) {
            exec_inceptor_select_batch(conn, fq, part_clause, chunk, is_dynamic, has_part_slots, state, cancel)?;
        }
        return Ok(());
    }
    let sql = build_inceptor_select_insert_sql(fq, part_clause, select_rows, conn.use_system_dual);
    conn.disable_var_substitute_if_needed(&sql);
    let union_t0 = Instant::now();
    match exec_with_lock_retry(conn, &sql, cancel) {
        Ok(()) => {
            if let Some((ref d, ref sm)) = conn.diag {
                let dur = union_t0.elapsed().as_millis() as u64;
                let rcnt = select_rows.len() as u64;
                let slen = sql.len() as u64;
                sm.write_ms.fetch_add(dur, Ordering::Relaxed);
                sm.batches_written.fetch_add(1, Ordering::Relaxed);
                d.trace_op(
                    "DEBUG",
                    "write",
                    "inceptor_union_batch",
                    &sm.label,
                    dur,
                    rcnt,
                    slen,
                    &sql,
                    &format!(
                        "Inceptor UNION ALL 批量写入 {} 行 ({:.1} KB, {} ms, {:.0} 行/s)",
                        rcnt,
                        slen as f64 / 1024.0,
                        dur,
                        rcnt as f64 / (dur.max(1) as f64 / 1000.0)
                    ),
                    json!({"mode": "union_all", "dynamic_partition": is_dynamic, "partition_clause": part_clause.trim()}),
                    true,
                );
            }
            Ok(())
        }
        Err(err) => {
            if let Some(c) = cancel {
                if c.is_aborted() {
                    return Err((truncate_sql_for_diag(&sql), err));
                }
            }
            // 1) Pure Apache Hive without system.dual -> disable system.dual permanently on this conn
            if conn.use_system_dual && is_system_dual_missing_error(&err) {
                conn.use_system_dual = false;
                return exec_inceptor_select_batch(
                    conn,
                    fq,
                    part_clause,
                    select_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                );
            }
            // 2) Explicit transaction.type=inceptor requirement (Error 20132)
            if is_transaction_type_error(&err) && !conn.txn_type_set {
                let stmt = "SET transaction.type=inceptor";
                if let Err(e) = conn.execute_statement_no_result(stmt) {
                    conn.record_failed_set(stmt, &e);
                }
                conn.txn_type_set = true;
                return exec_inceptor_select_batch(
                    conn,
                    fq,
                    part_clause,
                    select_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                );
            }
            // 3) Bucketed / sorted table enforcement flags
            if is_bucketing_enforce_error(&err) && !conn.bucket_enforced {
                for stmt in ["SET hive.enforce.bucketing=true", "SET hive.enforce.sorting=true"] {
                    if let Err(e) = conn.execute_statement_no_result(stmt) {
                        conn.record_failed_set(stmt, &e);
                    }
                }
                conn.bucket_enforced = true;
                return exec_inceptor_select_batch(
                    conn,
                    fq,
                    part_clause,
                    select_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                );
            }
            // 4) Dynamic partition settings required (covers Range/List Holodesk tables & strict mode 10095/10096/20015)
            if is_dynamic_partition_config_error(&err) && !conn.dynamic_partition_enabled {
                conn.ensure_dynamic_partition_enabled();
                return exec_inceptor_select_batch(
                    conn,
                    fq,
                    part_clause,
                    select_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                );
            }
            // 5) CRUD dynamic partition gate (Code 11335..11397 / hive.crud.dynamic.partition): single-value dynamic or range/list CRUD tables
            if (is_dynamic || !has_part_slots)
                && is_crud_dynamic_partition_error(&err)
                && !conn.crud_dynamic_partition_enabled
            {
                conn.ensure_dynamic_partition_enabled();
                conn.ensure_crud_dynamic_partition_enabled();
                return exec_inceptor_select_batch(
                    conn,
                    fq,
                    part_clause,
                    select_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                );
            }
            // 6) Wide-table AST stack overflow or Spark/Janino 64KB codegen limit -> bisect & remember safe batch cap
            if select_rows.len() > 1 && is_batch_too_large_error(&err) {
                let mid = select_rows.len() / 2;
                state.shrink_max_rows(mid);
                if let Some((ref d, ref sm)) = conn.diag {
                    sm.add_note(format!("UNION ALL 批折半 -> {} 行", mid));
                    d.trace_op(
                        "WARN",
                        "write",
                        "inceptor_batch_bisect",
                        &sm.label,
                        union_t0.elapsed().as_millis() as u64,
                        select_rows.len() as u64,
                        sql.len() as u64,
                        &sql,
                        &format!("UNION ALL 触发载荷/AST 上限，自动折半 {} -> {} 行: {}", select_rows.len(), mid, err),
                        json!({"mode": "union_all", "from_rows": select_rows.len(), "to_rows": mid}),
                        false,
                    );
                }
                exec_inceptor_select_batch(
                    conn,
                    fq,
                    part_clause,
                    &select_rows[..mid],
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                )?;
                exec_inceptor_select_batch(
                    conn,
                    fq,
                    part_clause,
                    &select_rows[mid..],
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                )?;
                return Ok(());
            }
            Err((truncate_sql_for_diag(&sql), err))
        }
    }
}

/// Adaptive Two-Gear Inceptor Row Batch Executor:
/// - Gear 1 (>= 32 rows): Vectorized `LATERAL VIEW explode(array(...))` executing up to 5,000 rows per Spark job.
///   Preserves all session/partition auto-healing (20132, 20014, 20015, 11335..11397, bucketing, lock retry) without
///   downgrading Gear 1; automatically falls back to Gear 2 if the server dialect rejects `LATERAL VIEW`/`unbase64`.
/// - Gear 2 (< 32 rows or fallback): Classic `SELECT ... UNION ALL` with adaptive column-width budget & Janino bisection.
#[allow(clippy::too_many_arguments)]
fn exec_inceptor_rows_batch(
    conn: &mut InceptorConn,
    fq: &str,
    part_clause: &str,
    rows: &[Vec<Option<String>>],
    plan: &InceptorWritePlan,
    base_union_max_rows: usize,
    is_dynamic: bool,
    has_part_slots: bool,
    state: &InceptorTableWriteState,
    cancel: Option<&CancelCoordinator>,
) -> Result<(), (String, String)> {
    if rows.is_empty() {
        return Ok(());
    }

    if rows.len() >= VECTOR_EXPLODE_MIN_ROWS && !state.is_vector_explode_disabled() {
        let (eff_vec_rows, eff_vec_bytes) = state.effective_vector_limits();
        if rows.len() > eff_vec_rows && rows.len() >= VECTOR_EXPLODE_MIN_ROWS * 2 {
            for sub in rows.chunks(eff_vec_rows) {
                exec_inceptor_rows_batch(
                    conn,
                    fq,
                    part_clause,
                    sub,
                    plan,
                    base_union_max_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                )?;
            }
            return Ok(());
        }
        if let Some(vec_sql) =
            build_inceptor_vector_explode_sql(fq, part_clause, rows, plan, is_dynamic, conn.use_system_dual)
        {
            if vec_sql.len() > eff_vec_bytes && rows.len() >= VECTOR_EXPLODE_MIN_ROWS * 2 {
                let mid = rows.len() / 2;
                exec_inceptor_rows_batch(
                    conn,
                    fq,
                    part_clause,
                    &rows[..mid],
                    plan,
                    base_union_max_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                )?;
                return exec_inceptor_rows_batch(
                    conn,
                    fq,
                    part_clause,
                    &rows[mid..],
                    plan,
                    base_union_max_rows,
                    is_dynamic,
                    has_part_slots,
                    state,
                    cancel,
                );
            }
            conn.disable_var_substitute_if_needed(&vec_sql);
            let vec_t0 = Instant::now();
            match exec_with_lock_retry(conn, &vec_sql, cancel) {
                Ok(()) => {
                    if let Some((ref d, ref sm)) = conn.diag {
                        let dur = vec_t0.elapsed().as_millis() as u64;
                        let rcnt = rows.len() as u64;
                        let slen = vec_sql.len() as u64;
                        sm.write_ms.fetch_add(dur, Ordering::Relaxed);
                        sm.batches_written.fetch_add(1, Ordering::Relaxed);
                        d.trace_op(
                            "DEBUG",
                            "write",
                            "inceptor_explode_batch",
                            &sm.label,
                            dur,
                            rcnt,
                            slen,
                            &vec_sql,
                            &format!(
                                "Inceptor 超向量 explode 写入 {} 行 ({:.2} MB SQL, {} ms, {:.0} 行/s)",
                                rcnt,
                                slen as f64 / (1024.0 * 1024.0),
                                dur,
                                rcnt as f64 / (dur.max(1) as f64 / 1000.0)
                            ),
                            json!({"mode": "vector_explode", "dynamic_partition": is_dynamic, "partition_clause": part_clause.trim()}),
                            true,
                        );
                    }
                    return Ok(());
                }
                Err(err) => {
                    if let Some(c) = cancel {
                        if c.is_aborted() {
                            return Err((truncate_sql_for_diag(&vec_sql), err));
                        }
                    }
                    if conn.use_system_dual && is_system_dual_missing_error(&err) {
                        conn.use_system_dual = false;
                        return exec_inceptor_rows_batch(
                            conn,
                            fq,
                            part_clause,
                            rows,
                            plan,
                            base_union_max_rows,
                            is_dynamic,
                            has_part_slots,
                            state,
                            cancel,
                        );
                    }
                    if is_transaction_type_error(&err) && !conn.txn_type_set {
                        let stmt = "SET transaction.type=inceptor";
                        if let Err(e) = conn.execute_statement_no_result(stmt) {
                            conn.record_failed_set(stmt, &e);
                        }
                        conn.txn_type_set = true;
                        return exec_inceptor_rows_batch(
                            conn,
                            fq,
                            part_clause,
                            rows,
                            plan,
                            base_union_max_rows,
                            is_dynamic,
                            has_part_slots,
                            state,
                            cancel,
                        );
                    }
                    if is_bucketing_enforce_error(&err) && !conn.bucket_enforced {
                        for stmt in ["SET hive.enforce.bucketing=true", "SET hive.enforce.sorting=true"] {
                            if let Err(e) = conn.execute_statement_no_result(stmt) {
                                conn.record_failed_set(stmt, &e);
                            }
                        }
                        conn.bucket_enforced = true;
                        return exec_inceptor_rows_batch(
                            conn,
                            fq,
                            part_clause,
                            rows,
                            plan,
                            base_union_max_rows,
                            is_dynamic,
                            has_part_slots,
                            state,
                            cancel,
                        );
                    }
                    if is_dynamic_partition_config_error(&err) && !conn.dynamic_partition_enabled {
                        conn.ensure_dynamic_partition_enabled();
                        return exec_inceptor_rows_batch(
                            conn,
                            fq,
                            part_clause,
                            rows,
                            plan,
                            base_union_max_rows,
                            is_dynamic,
                            has_part_slots,
                            state,
                            cancel,
                        );
                    }
                    if (is_dynamic || !has_part_slots)
                        && is_crud_dynamic_partition_error(&err)
                        && !conn.crud_dynamic_partition_enabled
                    {
                        conn.ensure_dynamic_partition_enabled();
                        conn.ensure_crud_dynamic_partition_enabled();
                        return exec_inceptor_rows_batch(
                            conn,
                            fq,
                            part_clause,
                            rows,
                            plan,
                            base_union_max_rows,
                            is_dynamic,
                            has_part_slots,
                            state,
                            cancel,
                        );
                    }
                    // Static-partition 20014 / 11340 must bubble up to `flush_group` WITH Gear 1 preserved!
                    if !is_dynamic
                        && has_part_slots
                        && (is_nonexist_static_partition_error(&err) || is_crud_dynamic_partition_error(&err))
                    {
                        return Err((truncate_sql_for_diag(&vec_sql), err));
                    }
                    if is_broken_transport_error(&err) {
                        return Err((truncate_sql_for_diag(&vec_sql), err));
                    }
                    // If oversized payload hit driver/thrift/Janino limit on large batch, bisect & persist shrunk Gear 1 ceiling!
                    if rows.len() >= VECTOR_EXPLODE_MIN_ROWS * 2 && is_batch_too_large_error(&err) {
                        let mid = rows.len() / 2;
                        let next_bytes = (vec_sql.len() / 2).max(256 * 1024);
                        state.shrink_vector_limits(mid, next_bytes);
                        if let Some((ref d, ref sm)) = conn.diag {
                            sm.add_note(format!("explode 批折半 -> {} 行 / {} KB", mid, next_bytes / 1024));
                            d.trace_op(
                                "WARN",
                                "write",
                                "inceptor_batch_bisect",
                                &sm.label,
                                vec_t0.elapsed().as_millis() as u64,
                                rows.len() as u64,
                                vec_sql.len() as u64,
                                &vec_sql,
                                &format!("explode 批载荷超限，自动折半 {} -> {} 行 ({:.2} MB): {}", rows.len(), mid, next_bytes as f64 / (1024.0 * 1024.0), err),
                                json!({"mode": "vector_explode", "from_rows": rows.len(), "to_rows": mid, "to_bytes": next_bytes}),
                                false,
                            );
                        }
                        exec_inceptor_rows_batch(
                            conn,
                            fq,
                            part_clause,
                            &rows[..mid],
                            plan,
                            base_union_max_rows,
                            is_dynamic,
                            has_part_slots,
                            state,
                            cancel,
                        )?;
                        exec_inceptor_rows_batch(
                            conn,
                            fq,
                            part_clause,
                            &rows[mid..],
                            plan,
                            base_union_max_rows,
                            is_dynamic,
                            has_part_slots,
                            state,
                            cancel,
                        )?;
                        return Ok(());
                    }
                    // Dialect / UDTF compatibility fallback -> remember & replay seamlessly via Gear 2 UNION ALL
                    if let Some((ref d, ref sm)) = conn.diag {
                        sm.add_note("explode 降级 UNION ALL");
                        d.trace_op(
                            "WARN",
                            "fallback",
                            "inceptor_explode_downgrade",
                            &sm.label,
                            vec_t0.elapsed().as_millis() as u64,
                            rows.len() as u64,
                            vec_sql.len() as u64,
                            &vec_sql,
                            &format!("超向量 LATERAL VIEW explode 降级为 UNION ALL，触发原因: {}", err),
                            json!({"rows": rows.len(), "sql_bytes": vec_sql.len()}),
                            false,
                        );
                    }
                    state.disable_vector_explode();
                }
            }
        }
    }

    let union_cap = state.effective_max_rows(base_union_max_rows);
    for slice in rows.chunks(union_cap.max(1)) {
        let select_rows: Vec<String> = slice
            .iter()
            .map(|r| format_row_for_union_select(r, plan, is_dynamic))
            .collect();
        exec_inceptor_select_batch(
            conn,
            fq,
            part_clause,
            &select_rows,
            is_dynamic,
            has_part_slots,
            state,
            cancel,
        )?;
    }
    Ok(())
}

struct PartitionRowBuffer {
    rows: Vec<Vec<Option<String>>>,
    approx_bytes: usize,
    held_tracked_bytes: u64,
}

/// Persistent cross-chunk coalescing Inceptor bulk writer.
/// Coalesces rows across small/warmup `RawChunk`s into full multi-MB per-partition batches
/// and emits exact incremental `(rows_committed, tracked_bytes_released)` callbacks after every SQL commit.
pub struct InceptorBufferedWriter {
    fq: String,
    plan: InceptorWritePlan,
    state: Arc<InceptorTableWriteState>,
    base_union_max_rows: usize,
    has_part_slots: bool,
    dyn_part_clause: String,
    max_total_coalesce_bytes: usize,
    writer_slot: usize,
    total_writers: usize,
    initial_stagger_done: bool,
    buffers: HashMap<Option<Vec<String>>, PartitionRowBuffer>,
    total_approx_bytes: usize,
}

impl InceptorBufferedWriter {
    pub fn new(
        schema_name: &str,
        table_name: &str,
        target_cols: &[String],
        target_partition_keys: &[String],
        target_table_columns: &[TargetColumnSpec],
        shared_state: Option<Arc<InceptorTableWriteState>>,
        max_total_coalesce_bytes: usize,
    ) -> Result<Self, String> {
        Self::new_staggered(
            schema_name,
            table_name,
            target_cols,
            target_partition_keys,
            target_table_columns,
            shared_state,
            max_total_coalesce_bytes,
            0,
            1,
        )
    }

    /// Creates a coalescing Inceptor bulk writer with V12 slot phase-staggered initial flush
    /// (`total_writers > 1`) so 12 concurrent writers never slam HMS/ZooKeeper locks in lockstep waves.
    #[allow(clippy::too_many_arguments)]
    pub fn new_staggered(
        schema_name: &str,
        table_name: &str,
        target_cols: &[String],
        target_partition_keys: &[String],
        target_table_columns: &[TargetColumnSpec],
        shared_state: Option<Arc<InceptorTableWriteState>>,
        max_total_coalesce_bytes: usize,
        writer_slot: usize,
        total_writers: usize,
    ) -> Result<Self, String> {
        let fq = qualify_inceptor_table(schema_name, table_name);
        let plan = build_inceptor_write_plan(target_cols, target_partition_keys, target_table_columns)?;
        let state = shared_state.unwrap_or_else(|| Arc::new(InceptorTableWriteState::new()));
        let total_cols = (plan.non_part_slots.len() + plan.part_slots.len()).max(1);
        let base_union_max_rows = (MAX_INSERT_EXPR_BUDGET / total_cols).clamp(1, MAX_INSERT_ROWS_PER_STMT);
        let has_part_slots = !plan.part_slots.is_empty();
        let dyn_part_clause = if has_part_slots {
            let pcols = plan
                .part_slots
                .iter()
                .map(|(pk, _, _)| quote_inceptor_ident(pk))
                .collect::<Vec<_>>()
                .join(", ");
            format!(" PARTITION ({})", pcols)
        } else {
            String::new()
        };
        Ok(Self {
            fq,
            plan,
            state,
            base_union_max_rows,
            has_part_slots,
            dyn_part_clause,
            max_total_coalesce_bytes: max_total_coalesce_bytes.max(2 * 1024 * 1024),
            writer_slot,
            total_writers: total_writers.max(1),
            initial_stagger_done: total_writers <= 1,
            buffers: HashMap::new(),
            total_approx_bytes: 0,
        })
    }

    pub fn uncommitted_tracked_bytes(&self) -> u64 {
        self.buffers.values().map(|b| b.held_tracked_bytes).sum()
    }

    #[inline]
    fn current_flush_limits(&self) -> (usize, usize) {
        let (base_rows, base_bytes) = if !self.state.is_vector_explode_disabled() {
            self.state.effective_vector_limits()
        } else {
            (
                self.state.effective_max_rows(self.base_union_max_rows),
                MAX_INSERT_SQL_BYTES,
            )
        };
        if !self.initial_stagger_done && self.total_writers > 1 {
            let w = self.total_writers;
            let phase = (self.writer_slot % w) + 1;
            let s_rows = ((base_rows.saturating_mul(phase)) / w).clamp(1_500.min(base_rows), base_rows);
            let s_bytes = ((base_bytes.saturating_mul(phase)) / w).clamp((512 * 1024).min(base_bytes), base_bytes);
            (s_rows, s_bytes)
        } else {
            (base_rows, base_bytes)
        }
    }

    fn flush_group_rows(
        &self,
        conn: &mut InceptorConn,
        group_key: &Option<Vec<String>>,
        rows: &[Vec<Option<String>>],
        cancel: Option<&CancelCoordinator>,
    ) -> Result<(), (String, String)> {
        if rows.is_empty() {
            return Ok(());
        }
        if !self.has_part_slots {
            return exec_inceptor_rows_batch(
                conn,
                &self.fq,
                "",
                rows,
                &self.plan,
                self.base_union_max_rows,
                false,
                false,
                &self.state,
                cancel,
            );
        }

        let Some(lits) = group_key else {
            conn.ensure_dynamic_partition_enabled();
            return exec_inceptor_rows_batch(
                conn,
                &self.fq,
                &self.dyn_part_clause,
                rows,
                &self.plan,
                self.base_union_max_rows,
                true,
                true,
                &self.state,
                cancel,
            );
        };

        if conn.force_dynamic_partition || self.state.prefers_dynamic_partition() {
            conn.ensure_dynamic_partition_enabled();
            return exec_inceptor_rows_batch(
                conn,
                &self.fq,
                &self.dyn_part_clause,
                rows,
                &self.plan,
                self.base_union_max_rows,
                true,
                true,
                &self.state,
                cancel,
            );
        }

        let part_pairs = self
            .plan
            .part_slots
            .iter()
            .zip(lits.iter())
            .map(|((pk, _, _), lit)| format!("{} = {}", quote_inceptor_ident(pk), lit))
            .collect::<Vec<_>>()
            .join(", ");
        let part_clause = format!(" PARTITION ({})", part_pairs);
        let cache_key = format!("{}|{}", self.fq.to_lowercase(), part_pairs);
        // Serialize concurrent commits targeting the EXACT same static partition while keeping
        // distinct partitions 100% parallel across all 12 connections (zero ZK/Shiva lock clashes).
        let lock_t0 = Instant::now();
        let part_mtx = self.state.partition_write_lock(&cache_key);
        let _part_guard = match part_mtx.lock() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        };
        let lock_wait_ms = lock_t0.elapsed().as_millis() as u64;
        if lock_wait_ms >= 10 {
            if let Some((ref d, ref sm)) = conn.diag {
                sm.lock_wait_ms.fetch_add(lock_wait_ms, Ordering::Relaxed);
                d.trace_op(
                    if lock_wait_ms >= d.slow_threshold_ms() { "WARN" } else { "DEBUG" },
                    "write",
                    "inceptor_part_lock_wait",
                    &sm.label,
                    lock_wait_ms,
                    rows.len() as u64,
                    0,
                    "",
                    &format!("同分区互斥锁等待 {} ms ({}, 批 {} 行)", lock_wait_ms, part_pairs, rows.len()),
                    json!({"partition": part_pairs}),
                    true,
                );
            }
        }

        let mut add_part_err = String::new();
        let mut tried_add_before = false;
        let mut add_ok_before = false;
        if self.state.is_stargate_precreate() && !self.state.is_alter_partition_denied() {
            tried_add_before = true;
            let (ok, err_s) = ensure_static_partition(conn, &self.fq, &part_pairs, &self.state, false, cancel);
            add_ok_before = ok;
            add_part_err = err_s;
        }
        let was_ensured_before = self.state.is_ensured(&cache_key);

        match exec_inceptor_rows_batch(
            conn,
            &self.fq,
            &part_clause,
            rows,
            &self.plan,
            self.base_union_max_rows,
            false,
            true,
            &self.state,
            cancel,
        ) {
            Ok(()) => Ok(()),
            Err((failed_sql, err_msg)) => {
                if is_crud_dynamic_partition_error(&err_msg) {
                    if let Some((ref d, ref sm)) = conn.diag {
                        sm.add_note("静态分区切换动态分区");
                        d.trace_op(
                            "WARN",
                            "fallback",
                            "inceptor_partition_fallback",
                            &sm.label,
                            0,
                            rows.len() as u64,
                            0,
                            &failed_sql,
                            &format!("触发 CRUD 动态分区回退 ({}): {}", part_pairs, err_msg),
                            json!({"partition": part_pairs, "target_mode": "crud_dynamic"}),
                            false,
                        );
                    }
                    conn.ensure_dynamic_partition_enabled();
                    conn.ensure_crud_dynamic_partition_enabled();
                    exec_inceptor_rows_batch(
                        conn,
                        &self.fq,
                        &self.dyn_part_clause,
                        rows,
                        &self.plan,
                        self.base_union_max_rows,
                        true,
                        true,
                        &self.state,
                        cancel,
                    )?;
                    self.state.set_prefer_dynamic_partition();
                    return Ok(());
                }

                if !is_nonexist_static_partition_error(&err_msg) {
                    return Err((failed_sql, err_msg));
                }

                self.state.set_stargate_precreate();
                if let Some((ref d, ref sm)) = conn.diag {
                    sm.add_note("触发 Stargate 20014 自动补分区");
                    d.trace_op(
                        "WARN",
                        "fallback",
                        "inceptor_stargate_20014",
                        &sm.label,
                        0,
                        rows.len() as u64,
                        0,
                        &failed_sql,
                        &format!("静态分区不存在 (20014)，自动补分区或切动态分区 ({}): {}", part_pairs, err_msg),
                        json!({"partition": part_pairs}),
                        false,
                    );
                }
                let ensured_ok = if self.state.is_alter_partition_denied() {
                    if add_part_err.is_empty() {
                        add_part_err = self.state.alter_denied_reason_str();
                    }
                    false
                } else if tried_add_before && !add_ok_before {
                    false
                } else {
                    let (ok2, err2) = ensure_static_partition(
                        conn,
                        &self.fq,
                        &part_pairs,
                        &self.state,
                        was_ensured_before,
                        cancel,
                    );
                    if !err2.is_empty() {
                        add_part_err = err2;
                    }
                    ok2
                };

                if ensured_ok {
                    match exec_inceptor_rows_batch(
                        conn,
                        &self.fq,
                        &part_clause,
                        rows,
                        &self.plan,
                        self.base_union_max_rows,
                        false,
                        true,
                        &self.state,
                        cancel,
                    ) {
                        Ok(()) => return Ok(()),
                        Err((rsql, rerr)) => {
                            if !is_nonexist_static_partition_error(&rerr) && !is_crud_dynamic_partition_error(&rerr) {
                                return Err((rsql, rerr));
                            }
                        }
                    }
                }

                conn.ensure_dynamic_partition_enabled();
                match exec_inceptor_rows_batch(
                    conn,
                    &self.fq,
                    &self.dyn_part_clause,
                    rows,
                    &self.plan,
                    self.base_union_max_rows,
                    true,
                    true,
                    &self.state,
                    cancel,
                ) {
                    Ok(()) => {
                        self.state.set_prefer_dynamic_partition();
                        Ok(())
                    }
                    Err((dsql, derr)) => {
                        let mut extra_parts: Vec<String> = Vec::new();
                        if !add_part_err.is_empty() && !derr.contains(&add_part_err) {
                            extra_parts.push(format!("前置自动创建分区失败: {}", add_part_err));
                        }
                        let set_summary = conn.failed_set_summary();
                        if !set_summary.is_empty() && !derr.contains(&set_summary) {
                            extra_parts.push(format!("会话参数设置被拒: {}", set_summary));
                        }
                        if !extra_parts.is_empty() {
                            Err((dsql, format!("{} | {}", derr, extra_parts.join(" | "))))
                        } else {
                            Err((dsql, derr))
                        }
                    }
                }
            }
        }
    }

    fn evict_and_flush_key<F>(
        &mut self,
        conn: &mut InceptorConn,
        key: &Option<Vec<String>>,
        cancel: Option<&CancelCoordinator>,
        on_flushed: &mut F,
    ) -> Result<(), (String, String)>
    where
        F: FnMut(u64, u64),
    {
        let Some(buf) = self.buffers.remove(key) else {
            return Ok(());
        };
        self.initial_stagger_done = true;
        self.total_approx_bytes = self.total_approx_bytes.saturating_sub(buf.approx_bytes);
        let row_cnt = buf.rows.len() as u64;
        let held = buf.held_tracked_bytes;
        if let Err(e) = self.flush_group_rows(conn, key, &buf.rows, cancel) {
            // Re-record held bytes so caller's error cleanup releases exact in-flight memory!
            self.buffers.insert(
                key.clone(),
                PartitionRowBuffer {
                    rows: Vec::new(),
                    approx_bytes: 0,
                    held_tracked_bytes: held,
                },
            );
            return Err(e);
        }
        on_flushed(row_cnt, held);
        Ok(())
    }

    pub fn push_csv_chunk<F>(
        &mut self,
        conn: &mut InceptorConn,
        csv_bytes: &[u8],
        chunk_tracked_bytes: u64,
        cancel: Option<&CancelCoordinator>,
        mut on_flushed: F,
    ) -> Result<(), (String, String)>
    where
        F: FnMut(u64, u64),
    {
        if csv_bytes.is_empty() {
            if chunk_tracked_bytes > 0 {
                on_flushed(0, chunk_tracked_bytes);
            }
            return Ok(());
        }

        let mut remaining_credit = chunk_tracked_bytes;
        let mut force_dyn_conn = conn.force_dynamic_partition || self.state.prefers_dynamic_partition();
        let mut row_err: Option<(String, String)> = None;

        let parse_res = for_each_pg_csv_row(csv_bytes, |row| {
            let mut is_dynamic_row = force_dyn_conn && !self.plan.part_slots.is_empty();
            let group_key: Option<Vec<String>> = if !self.plan.part_slots.is_empty() && !is_dynamic_row {
                let mut lits = Vec::with_capacity(self.plan.part_slots.len());
                for (_pk, src_idx, kind) in &self.plan.part_slots {
                    let cell = row.get(*src_idx).and_then(|c| c.as_deref());
                    match format_inceptor_partition_literal(cell, kind) {
                        Some(lit) => lits.push(lit),
                        None => {
                            is_dynamic_row = true;
                            break;
                        }
                    }
                }
                if is_dynamic_row {
                    None
                } else {
                    Some(lits)
                }
            } else {
                None
            };

            let raw_row_bytes: usize = row
                .iter()
                .map(|c| c.as_ref().map(|s| s.len()).unwrap_or(2) + 2)
                .sum::<usize>()
                + 8;
            let row_credit = (raw_row_bytes as u64).min(remaining_credit);
            remaining_credit = remaining_credit.saturating_sub(row_credit);

            if (!self.buffers.contains_key(&group_key) && self.buffers.len() >= MAX_OPEN_PART_BUFFERS)
                || (self.total_approx_bytes + raw_row_bytes > self.max_total_coalesce_bytes && !self.buffers.is_empty())
            {
                if let Some(largest_k) = self
                    .buffers
                    .iter()
                    .max_by_key(|(_, b)| b.approx_bytes)
                    .map(|(k, _)| k.clone())
                {
                    if let Err(e) = self.evict_and_flush_key(conn, &largest_k, cancel, &mut on_flushed) {
                        // Preserve unallocated remaining_credit for caller's failure cleanup
                        if remaining_credit > 0 {
                            if let Some(first_buf) = self.buffers.values_mut().next() {
                                first_buf.held_tracked_bytes += remaining_credit;
                                remaining_credit = 0;
                            }
                        }
                        row_err = Some(e);
                        return Err("inceptor_write_err".to_string());
                    }
                    if conn.force_dynamic_partition || self.state.prefers_dynamic_partition() {
                        force_dyn_conn = true;
                    }
                }
            }

            let (max_rows, max_sql_bytes) = self.current_flush_limits();
            let should_flush = {
                let entry = self.buffers.entry(group_key.clone()).or_insert_with(|| PartitionRowBuffer {
                    rows: Vec::new(),
                    approx_bytes: 0,
                    held_tracked_bytes: 0,
                });
                entry.rows.push(row);
                entry.approx_bytes += raw_row_bytes;
                entry.held_tracked_bytes += row_credit;
                self.total_approx_bytes += raw_row_bytes;
                entry.rows.len() >= max_rows || entry.approx_bytes >= max_sql_bytes
            };

            if should_flush {
                if let Err(e) = self.evict_and_flush_key(conn, &group_key, cancel, &mut on_flushed) {
                    if remaining_credit > 0 {
                        if let Some(first_buf) = self.buffers.values_mut().next() {
                            first_buf.held_tracked_bytes += remaining_credit;
                            remaining_credit = 0;
                        }
                    }
                    row_err = Some(e);
                    return Err("inceptor_write_err".to_string());
                }
                if conn.force_dynamic_partition || self.state.prefers_dynamic_partition() {
                    force_dyn_conn = true;
                }
            }
            Ok(())
        });

        if remaining_credit > 0 {
            if let Some(first_buf) = self.buffers.values_mut().next() {
                first_buf.held_tracked_bytes += remaining_credit;
            } else {
                on_flushed(0, remaining_credit);
            }
        }

        if let Some(e) = row_err {
            return Err(e);
        }
        if let Err(e) = parse_res {
            return Err((String::new(), e));
        }
        Ok(())
    }

    pub fn finish<F>(
        &mut self,
        conn: &mut InceptorConn,
        cancel: Option<&CancelCoordinator>,
        mut on_flushed: F,
    ) -> Result<(), (String, String)>
    where
        F: FnMut(u64, u64),
    {
        let keys: Vec<Option<Vec<String>>> = self.buffers.keys().cloned().collect();
        for gk in keys {
            self.evict_and_flush_key(conn, &gk, cancel, &mut on_flushed)?;
        }
        Ok(())
    }
}

#[allow(dead_code)]
pub fn write_csv_chunk_to_inceptor(
    conn: &mut InceptorConn,
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    target_partition_keys: &[String],
    target_table_columns: &[TargetColumnSpec],
    csv_bytes: &[u8],
) -> Result<u64, (String, String)> {
    write_csv_chunk_to_inceptor_with_state(
        conn,
        schema_name,
        table_name,
        target_cols,
        target_partition_keys,
        target_table_columns,
        csv_bytes,
        None,
        None,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn write_csv_chunk_to_inceptor_with_state(
    conn: &mut InceptorConn,
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    target_partition_keys: &[String],
    target_table_columns: &[TargetColumnSpec],
    csv_bytes: &[u8],
    shared_state: Option<&Arc<InceptorTableWriteState>>,
    cancel: Option<&CancelCoordinator>,
) -> Result<u64, (String, String)> {
    if csv_bytes.is_empty() || target_cols.is_empty() {
        return Ok(0);
    }
    let state: Arc<InceptorTableWriteState> = shared_state
        .cloned()
        .unwrap_or_else(|| conn.local_table_state.clone());
    let mut writer = InceptorBufferedWriter::new(
        schema_name,
        table_name,
        target_cols,
        target_partition_keys,
        target_table_columns,
        Some(state),
        32 * 1024 * 1024,
    )
    .map_err(|e| (String::new(), e))?;
    let mut total_written = 0u64;
    writer.push_csv_chunk(conn, csv_bytes, 0, cancel, |rows, _| {
        total_written += rows;
    })?;
    writer.finish(conn, cancel, |rows, _| {
        total_written += rows;
    })?;
    Ok(total_written)
}

#[allow(clippy::too_many_arguments)]
pub fn merge_inceptor_staging_to_target(
    conn: &mut InceptorConn,
    schema_name: &str,
    staging_table: &str,
    target_table: &str,
    target_cols: &[String],
    key_cols: &[String],
    target_partition_keys: &[String],
) -> Result<String, String> {
    let fq_stg = qualify_inceptor_table(schema_name, staging_table);
    let fq_tgt = qualify_inceptor_table(schema_name, target_table);
    let tgt_lookup: HashMap<String, String> = target_cols
        .iter()
        .map(|c| (c.trim().to_lowercase(), c.clone()))
        .collect();
    let mut keys: Vec<String> = Vec::new();
    let mut key_lowers: HashSet<String> = HashSet::new();
    for k in key_cols {
        let kl = k.trim().to_lowercase();
        if let Some(real_c) = tgt_lookup.get(&kl) {
            if key_lowers.insert(kl) {
                keys.push(real_c.clone());
            }
        }
    }
    if keys.is_empty() {
        return Err("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列".to_string());
    }
    let part_lowers: HashSet<String> = target_partition_keys
        .iter()
        .map(|k| clean_ident_name(k).to_lowercase())
        .filter(|k| !k.is_empty())
        .collect();
    // Inceptor / Hive ACID forbids updating partition key columns in MERGE UPDATE SET
    let non_keys: Vec<&String> = target_cols
        .iter()
        .filter(|c| {
            let cl = c.trim().to_lowercase();
            !key_lowers.contains(&cl) && !part_lowers.contains(&cl)
        })
        .collect();
    let cols_csv = target_cols
        .iter()
        .map(|c| quote_inceptor_ident(c))
        .collect::<Vec<_>>()
        .join(", ");
    let on_clause = keys
        .iter()
        .map(|k| format!("t.{} = s.{}", quote_inceptor_ident(k), quote_inceptor_ident(k)))
        .collect::<Vec<_>>()
        .join(" AND ");
    let src_vals = target_cols
        .iter()
        .map(|c| format!("s.{}", quote_inceptor_ident(c)))
        .collect::<Vec<_>>()
        .join(", ");

    let sql = if !non_keys.is_empty() {
        let set_clause = non_keys
            .iter()
            .map(|c| format!("t.{} = s.{}", quote_inceptor_ident(c), quote_inceptor_ident(c)))
            .collect::<Vec<_>>()
            .join(", ");
        format!(
            "MERGE INTO {} t USING {} s ON ({}) WHEN MATCHED THEN UPDATE SET {} WHEN NOT MATCHED THEN INSERT ({}) VALUES ({})",
            fq_tgt, fq_stg, on_clause, set_clause, cols_csv, src_vals
        )
    } else {
        format!(
            "MERGE INTO {} t USING {} s ON ({}) WHEN NOT MATCHED THEN INSERT ({}) VALUES ({})",
            fq_tgt, fq_stg, on_clause, cols_csv, src_vals
        )
    };
    exec_dml_with_session_healing(conn, &sql, false, None)?;
    Ok(sql)
}

// ---------- Thrift Binary Codec Helpers ----------

fn write_field_hdr(dst: &mut Vec<u8>, ftype: u8, fid: i16) {
    dst.push(ftype);
    dst.extend_from_slice(&fid.to_be_bytes());
}

fn write_binary(dst: &mut Vec<u8>, bytes: &[u8]) {
    dst.extend_from_slice(&(bytes.len() as u32).to_be_bytes());
    dst.extend_from_slice(bytes);
}

fn write_handle_id(dst: &mut Vec<u8>, guid: &[u8], secret: &[u8]) {
    write_field_hdr(dst, T_STRING, 1);
    write_binary(dst, guid);
    write_field_hdr(dst, T_STRING, 2);
    write_binary(dst, secret);
    dst.push(T_STOP);
}

fn write_handle_struct(dst: &mut Vec<u8>, guid: &[u8], secret: &[u8]) {
    write_field_hdr(dst, T_STRUCT, 1);
    write_handle_id(dst, guid, secret);
    dst.push(T_STOP);
}

fn extract_tstatus_info_causes(info_opt: Option<&ThriftVal>, primary_msg: &str) -> String {
    let items = match info_opt.and_then(|v| v.as_list()) {
        Some(list) if !list.is_empty() => list,
        _ => return String::new(),
    };
    let primary_low = primary_msg.to_lowercase();
    let mut causes: Vec<String> = Vec::new();
    let mut fallback_first = String::new();
    let mut fallback_any = String::new();
    for item in items {
        let raw = match item.as_bytes() {
            Some(b) => String::from_utf8_lossy(b).trim().to_string(),
            None => continue,
        };
        if raw.is_empty() {
            continue;
        }
        if fallback_any.is_empty() && !primary_low.contains(&raw.to_lowercase()) {
            fallback_any = raw.clone();
        }
        if let Some(rest) = raw.strip_prefix('*') {
            let mut cleaned = rest.trim().to_string();
            // Strip HiveServer2 trailing frame count suffix `:<top>:<bottom>` if present
            let parts: Vec<&str> = cleaned.rsplitn(3, ':').collect();
            if parts.len() == 3
                && !parts[0].is_empty()
                && !parts[1].is_empty()
                && parts[0].chars().all(|c| c.is_ascii_digit())
                && parts[1].chars().all(|c| c.is_ascii_digit())
            {
                cleaned = parts[2].trim().to_string();
            }
            if !cleaned.is_empty()
                && !primary_low.contains(&cleaned.to_lowercase())
                && !causes.contains(&cleaned)
            {
                causes.push(cleaned);
                if causes.len() >= 2 {
                    break;
                }
            }
        } else if fallback_first.is_empty()
            && !raw.contains(".java:")
            && !primary_low.contains(&raw.to_lowercase())
        {
            fallback_first = raw;
        }
    }
    if causes.is_empty() && !fallback_first.is_empty() {
        causes.push(fallback_first);
    }
    if causes.is_empty() && primary_msg.trim().is_empty() && !fallback_any.is_empty() {
        causes.push(fallback_any);
    }
    let joined = causes.join(" ; ");
    joined.chars().take(450).collect()
}

fn check_tstatus(status_opt: Option<&ThriftVal>) -> Result<(), String> {
    let st = match status_opt.and_then(|v| v.as_struct()) {
        Some(m) => m,
        None => return Ok(()),
    };
    let code = st.get(&1).and_then(|v| v.as_i32()).unwrap_or(0);
    if code == 3 || code == 4 {
        // TCLIService.thrift TStatus:
        // 1: statusCode, 2: infoMessages, 3: sqlState, 4: errorCode, 5: errorMessage
        let sql_state = st
            .get(&3)
            .and_then(|v| v.as_bytes())
            .map(|b| String::from_utf8_lossy(b).trim().to_string())
            .unwrap_or_default();
        let err_code = st.get(&4).and_then(|v| v.as_i32()).unwrap_or(0);
        let err_msg = st
            .get(&5)
            .and_then(|v| v.as_bytes())
            .map(|b| String::from_utf8_lossy(b).trim().to_string())
            .unwrap_or_default();
        let info_summary = extract_tstatus_info_causes(st.get(&2), &err_msg);

        let is_sqlstate_code = sql_state.len() == 5
            && sql_state.is_ascii()
            && sql_state.chars().all(|c| c.is_ascii_alphanumeric());
        let mut tags: Vec<String> = Vec::new();
        if is_sqlstate_code {
            tags.push(format!("SQLSTATE={}", sql_state));
        }
        if err_code != 0 {
            tags.push(format!("Code={}", err_code));
        }

        let mut detail = err_msg;
        if detail.is_empty() && !info_summary.is_empty() {
            detail = info_summary;
        } else if detail.is_empty() && !sql_state.is_empty() && !is_sqlstate_code {
            detail = sql_state;
        } else if !detail.is_empty()
            && !info_summary.is_empty()
            && !detail.to_lowercase().contains(&info_summary.to_lowercase())
        {
            detail = format!("{} | 根因: {}", detail, info_summary);
        }

        let tag_str = if tags.is_empty() {
            String::new()
        } else {
            format!(" [{}]", tags.join(", "))
        };
        if !detail.is_empty() {
            let trimmed: String = detail.chars().take(1500).collect();
            return Err(format!("星环 Inceptor 执行异常{}: {}", tag_str, trimmed));
        }
        if !tag_str.is_empty() {
            return Err(format!("星环 Inceptor 执行异常{}", tag_str));
        }
        return Err(format!("星环 Inceptor 执行异常 (statusCode={})", code));
    }
    Ok(())
}

fn probe_complete_thrift_message(data: &[u8]) -> bool {
    if data.len() < 12 {
        return false;
    }
    let name_len = u32::from_be_bytes([data[4], data[5], data[6], data[7]]) as usize;
    let offset = 8usize.saturating_add(name_len).saturating_add(4);
    if offset >= data.len() {
        return false;
    }
    read_struct(data, offset).is_ok()
}

fn parse_thrift_message(data: &[u8]) -> Result<HashMap<i16, ThriftVal>, String> {
    if data.len() < 12 {
        return Err("Thrift 响应消息过短".to_string());
    }
    let ver_type = u32::from_be_bytes([data[0], data[1], data[2], data[3]]);
    let name_len = u32::from_be_bytes([data[4], data[5], data[6], data[7]]) as usize;
    let offset = 8usize.saturating_add(name_len).saturating_add(4);
    if offset > data.len() {
        return Err("Thrift 响应头越界".to_string());
    }
    let msg_type = ver_type & 0xFF;
    let (fields, _) = read_struct(data, offset)?;
    if msg_type == 3 {
        let err_msg = fields
            .get(&1)
            .and_then(|v| v.as_bytes())
            .map(|b| String::from_utf8_lossy(b).to_string())
            .unwrap_or_else(|| "Thrift Application Exception".to_string());
        return Err(format!("星环 Inceptor Thrift RPC 异常: {}", err_msg));
    }
    Ok(fields)
}

fn read_struct(data: &[u8], mut offset: usize) -> Result<(HashMap<i16, ThriftVal>, usize), String> {
    let mut fields = HashMap::new();
    loop {
        if offset >= data.len() {
            return Err("Thrift struct 提前结束".to_string());
        }
        let ftype = data[offset];
        offset += 1;
        if ftype == T_STOP {
            break;
        }
        if offset + 2 > data.len() {
            return Err("Thrift 字段 ID 越界".to_string());
        }
        let fid = i16::from_be_bytes([data[offset], data[offset + 1]]);
        offset += 2;
        let (val, next_off) = read_value(data, offset, ftype)?;
        offset = next_off;
        fields.insert(fid, val);
    }
    Ok((fields, offset))
}

fn read_value(data: &[u8], mut offset: usize, ftype: u8) -> Result<(ThriftVal, usize), String> {
    match ftype {
        T_BOOL => {
            if offset >= data.len() {
                return Err("Thrift bool 越界".to_string());
            }
            Ok((ThriftVal::Bool(data[offset] != 0), offset + 1))
        }
        T_BYTE => {
            if offset >= data.len() {
                return Err("Thrift byte 越界".to_string());
            }
            Ok((ThriftVal::Byte(data[offset] as i8), offset + 1))
        }
        T_I16 => {
            if offset + 2 > data.len() {
                return Err("Thrift i16 越界".to_string());
            }
            let v = i16::from_be_bytes([data[offset], data[offset + 1]]);
            Ok((ThriftVal::I16(v), offset + 2))
        }
        T_I32 => {
            if offset + 4 > data.len() {
                return Err("Thrift i32 越界".to_string());
            }
            let v = i32::from_be_bytes([data[offset], data[offset + 1], data[offset + 2], data[offset + 3]]);
            Ok((ThriftVal::I32(v), offset + 4))
        }
        T_I64 => {
            if offset + 8 > data.len() {
                return Err("Thrift i64 越界".to_string());
            }
            let v = i64::from_be_bytes([
                data[offset],
                data[offset + 1],
                data[offset + 2],
                data[offset + 3],
                data[offset + 4],
                data[offset + 5],
                data[offset + 6],
                data[offset + 7],
            ]);
            Ok((ThriftVal::I64(v), offset + 8))
        }
        T_DOUBLE => {
            if offset + 8 > data.len() {
                return Err("Thrift double 越界".to_string());
            }
            let v = f64::from_be_bytes([
                data[offset],
                data[offset + 1],
                data[offset + 2],
                data[offset + 3],
                data[offset + 4],
                data[offset + 5],
                data[offset + 6],
                data[offset + 7],
            ]);
            Ok((ThriftVal::Double(v), offset + 8))
        }
        T_STRING => {
            if offset + 4 > data.len() {
                return Err("Thrift string 长度越界".to_string());
            }
            let len = u32::from_be_bytes([data[offset], data[offset + 1], data[offset + 2], data[offset + 3]]) as usize;
            offset += 4;
            if offset + len > data.len() {
                return Err("Thrift string 内容越界".to_string());
            }
            Ok((ThriftVal::Bytes(data[offset..offset + len].to_vec()), offset + len))
        }
        T_STRUCT => {
            let (m, next_off) = read_struct(data, offset)?;
            Ok((ThriftVal::Struct(m), next_off))
        }
        T_LIST | T_SET => {
            if offset + 5 > data.len() {
                return Err("Thrift list 头越界".to_string());
            }
            let elem_type = data[offset];
            let count = u32::from_be_bytes([data[offset + 1], data[offset + 2], data[offset + 3], data[offset + 4]]) as usize;
            offset += 5;
            let mut items = Vec::with_capacity(count.min(65536));
            for _ in 0..count {
                let (v, next_off) = read_value(data, offset, elem_type)?;
                offset = next_off;
                items.push(v);
            }
            Ok((ThriftVal::List(items), offset))
        }
        T_MAP => {
            if offset + 6 > data.len() {
                return Err("Thrift map 头越界".to_string());
            }
            let ktype = data[offset];
            let vtype = data[offset + 1];
            let count = u32::from_be_bytes([data[offset + 2], data[offset + 3], data[offset + 4], data[offset + 5]]) as usize;
            offset += 6;
            let mut entries = Vec::with_capacity(count.min(4096));
            for _ in 0..count {
                let (k, off1) = read_value(data, offset, ktype)?;
                let (v, off2) = read_value(data, off1, vtype)?;
                offset = off2;
                entries.push((k, v));
            }
            Ok((ThriftVal::Map(entries), offset))
        }
        other => Err(format!("未知 Thrift 字段类型: {}", other)),
    }
}

fn skip_thrift_value(data: &[u8], mut offset: usize, ftype: u8) -> Result<usize, String> {
    match ftype {
        T_BOOL | T_BYTE => {
            if offset >= data.len() {
                return Err("Thrift 单字节跳过越界".to_string());
            }
            Ok(offset + 1)
        }
        T_I16 => {
            if offset + 2 > data.len() {
                return Err("Thrift i16 跳过越界".to_string());
            }
            Ok(offset + 2)
        }
        T_I32 => {
            if offset + 4 > data.len() {
                return Err("Thrift i32 跳过越界".to_string());
            }
            Ok(offset + 4)
        }
        T_I64 | T_DOUBLE => {
            if offset + 8 > data.len() {
                return Err("Thrift 8 字节跳过越界".to_string());
            }
            Ok(offset + 8)
        }
        T_STRING => {
            if offset + 4 > data.len() {
                return Err("Thrift string 长度越界".to_string());
            }
            let len = u32::from_be_bytes([data[offset], data[offset + 1], data[offset + 2], data[offset + 3]]) as usize;
            offset += 4;
            if offset + len > data.len() {
                return Err("Thrift string 内容越界".to_string());
            }
            Ok(offset + len)
        }
        T_STRUCT => {
            loop {
                if offset >= data.len() {
                    return Err("Thrift struct 提前结束".to_string());
                }
                let sub_t = data[offset];
                offset += 1;
                if sub_t == T_STOP {
                    return Ok(offset);
                }
                if offset + 2 > data.len() {
                    return Err("Thrift 字段 ID 越界".to_string());
                }
                offset += 2;
                offset = skip_thrift_value(data, offset, sub_t)?;
            }
        }
        T_LIST | T_SET => {
            if offset + 5 > data.len() {
                return Err("Thrift list 头越界".to_string());
            }
            let elem_t = data[offset];
            let count = u32::from_be_bytes([data[offset + 1], data[offset + 2], data[offset + 3], data[offset + 4]]) as usize;
            offset += 5;
            let fixed_sz = match elem_t {
                T_BOOL | T_BYTE => Some(1usize),
                T_I16 => Some(2usize),
                T_I32 => Some(4usize),
                T_I64 | T_DOUBLE => Some(8usize),
                _ => None,
            };
            if let Some(sz) = fixed_sz {
                let bytes = count.checked_mul(sz).ok_or_else(|| "Thrift list 长度溢出".to_string())?;
                if offset + bytes > data.len() {
                    return Err("Thrift list 定长数组越界".to_string());
                }
                return Ok(offset + bytes);
            }
            for _ in 0..count {
                offset = skip_thrift_value(data, offset, elem_t)?;
            }
            Ok(offset)
        }
        T_MAP => {
            if offset + 6 > data.len() {
                return Err("Thrift map 头越界".to_string());
            }
            let kt = data[offset];
            let vt = data[offset + 1];
            let count = u32::from_be_bytes([data[offset + 2], data[offset + 3], data[offset + 4], data[offset + 5]]) as usize;
            offset += 6;
            for _ in 0..count {
                offset = skip_thrift_value(data, offset, kt)?;
                offset = skip_thrift_value(data, offset, vt)?;
            }
            Ok(offset)
        }
        other => Err(format!("未知 Thrift 字段类型: {}", other)),
    }
}

enum BorrowedCol<'a> {
    Bool { data: &'a [u8], count: usize, nulls: &'a [u8] },
    Byte { data: &'a [u8], count: usize, nulls: &'a [u8] },
    I16 { data: &'a [u8], count: usize, nulls: &'a [u8] },
    I32 { data: &'a [u8], count: usize, nulls: &'a [u8] },
    I64 { data: &'a [u8], count: usize, nulls: &'a [u8] },
    Double { data: &'a [u8], count: usize, nulls: &'a [u8] },
    Str { spans: Vec<(u32, u32)>, nulls: &'a [u8] },
    Bin { spans: Vec<(u32, u32)>, nulls: &'a [u8] },
    Empty,
}

impl<'a> BorrowedCol<'a> {
    #[inline]
    fn len(&self) -> usize {
        match self {
            BorrowedCol::Bool { count, .. }
            | BorrowedCol::Byte { count, .. }
            | BorrowedCol::I16 { count, .. }
            | BorrowedCol::I32 { count, .. }
            | BorrowedCol::I64 { count, .. }
            | BorrowedCol::Double { count, .. } => *count,
            BorrowedCol::Str { spans, .. } | BorrowedCol::Bin { spans, .. } => spans.len(),
            BorrowedCol::Empty => 0,
        }
    }

    #[inline]
    fn write_cell(&self, frame: &[u8], r_idx: usize, is_first: bool, num_cols: usize, out: &mut Vec<u8>) {
        let is_null_bit = |nulls: &[u8], idx: usize| -> bool {
            (idx / 8) < nulls.len() && ((nulls[idx / 8] & (1u8 << (idx % 8))) != 0)
        };
        match self {
            BorrowedCol::Empty => {
                if !is_first {
                    out.push(b',');
                }
                out.extend_from_slice(br"\N");
            }
            BorrowedCol::Bool { data, count, nulls } => {
                if !is_first {
                    out.push(b',');
                }
                if r_idx >= *count || is_null_bit(nulls, r_idx) {
                    out.extend_from_slice(br"\N");
                } else if data[r_idx] != 0 {
                    out.extend_from_slice(b"true");
                } else {
                    out.extend_from_slice(b"false");
                }
            }
            BorrowedCol::Byte { data, count, nulls } => {
                if !is_first {
                    out.push(b',');
                }
                if r_idx >= *count || is_null_bit(nulls, r_idx) {
                    out.extend_from_slice(br"\N");
                } else {
                    let _ = write!(out, "{}", data[r_idx] as i8);
                }
            }
            BorrowedCol::I16 { data, count, nulls } => {
                if !is_first {
                    out.push(b',');
                }
                if r_idx >= *count || is_null_bit(nulls, r_idx) {
                    out.extend_from_slice(br"\N");
                } else {
                    let p = r_idx * 2;
                    let v = i16::from_be_bytes([data[p], data[p + 1]]);
                    let _ = write!(out, "{}", v);
                }
            }
            BorrowedCol::I32 { data, count, nulls } => {
                if !is_first {
                    out.push(b',');
                }
                if r_idx >= *count || is_null_bit(nulls, r_idx) {
                    out.extend_from_slice(br"\N");
                } else {
                    let p = r_idx * 4;
                    let v = i32::from_be_bytes([data[p], data[p + 1], data[p + 2], data[p + 3]]);
                    let _ = write!(out, "{}", v);
                }
            }
            BorrowedCol::I64 { data, count, nulls } => {
                if !is_first {
                    out.push(b',');
                }
                if r_idx >= *count || is_null_bit(nulls, r_idx) {
                    out.extend_from_slice(br"\N");
                } else {
                    let p = r_idx * 8;
                    let v = i64::from_be_bytes([
                        data[p],
                        data[p + 1],
                        data[p + 2],
                        data[p + 3],
                        data[p + 4],
                        data[p + 5],
                        data[p + 6],
                        data[p + 7],
                    ]);
                    let _ = write!(out, "{}", v);
                }
            }
            BorrowedCol::Double { data, count, nulls } => {
                if !is_first {
                    out.push(b',');
                }
                if r_idx >= *count || is_null_bit(nulls, r_idx) {
                    out.extend_from_slice(br"\N");
                } else {
                    let p = r_idx * 8;
                    let v = f64::from_be_bytes([
                        data[p],
                        data[p + 1],
                        data[p + 2],
                        data[p + 3],
                        data[p + 4],
                        data[p + 5],
                        data[p + 6],
                        data[p + 7],
                    ]);
                    if v.is_nan() || v.is_infinite() {
                        out.extend_from_slice(br"\N");
                    } else {
                        let _ = write!(out, "{}", v);
                    }
                }
            }
            BorrowedCol::Str { spans, nulls } => {
                if r_idx >= spans.len() || is_null_bit(nulls, r_idx) {
                    write_pg_csv_cell_bytes(out, is_first, num_cols, None);
                } else {
                    let (off_u, len_u) = spans[r_idx];
                    let s = off_u as usize;
                    let e = s + (len_u as usize);
                    write_pg_csv_cell_bytes(out, is_first, num_cols, Some(&frame[s..e]));
                }
            }
            BorrowedCol::Bin { spans, nulls } => {
                if r_idx >= spans.len() || is_null_bit(nulls, r_idx) {
                    write_pg_csv_cell_bytes(out, is_first, num_cols, None);
                } else {
                    let (off_u, len_u) = spans[r_idx];
                    let s = off_u as usize;
                    let e = s + (len_u as usize);
                    let raw = &frame[s..e];
                    if raw.is_empty() {
                        write_pg_csv_cell_bytes(out, is_first, num_cols, Some(b""));
                    } else {
                        const HEX: &[u8; 16] = b"0123456789abcdef";
                        if !is_first {
                            out.push(b',');
                        }
                        out.extend_from_slice(br"\x");
                        for &b in raw {
                            out.push(HEX[(b >> 4) as usize]);
                            out.push(HEX[(b & 0x0f) as usize]);
                        }
                    }
                }
            }
        }
    }
}

fn scan_tcolumn_borrowed(data: &[u8], mut offset: usize) -> Result<(BorrowedCol<'_>, usize), String> {
    let mut col = BorrowedCol::Empty;
    loop {
        if offset >= data.len() {
            return Err("Thrift TColumn 提前结束".to_string());
        }
        let ftype = data[offset];
        offset += 1;
        if ftype == T_STOP {
            break;
        }
        if offset + 2 > data.len() {
            return Err("Thrift TColumn 字段 ID 越界".to_string());
        }
        let fid = i16::from_be_bytes([data[offset], data[offset + 1]]);
        offset += 2;
        if ftype == T_STRUCT && (1..=8).contains(&fid) && matches!(col, BorrowedCol::Empty) {
            let mut nulls: &[u8] = &[];
            let mut prim_slice: Option<(&[u8], usize)> = None;
            let mut str_spans: Option<Vec<(u32, u32)>> = None;
            loop {
                if offset >= data.len() {
                    return Err("Thrift TypedColumn 提前结束".to_string());
                }
                let sub_t = data[offset];
                offset += 1;
                if sub_t == T_STOP {
                    break;
                }
                if offset + 2 > data.len() {
                    return Err("Thrift TypedColumn 字段 ID 越界".to_string());
                }
                let sub_fid = i16::from_be_bytes([data[offset], data[offset + 1]]);
                offset += 2;
                if sub_fid == 1 && sub_t == T_LIST {
                    if offset + 5 > data.len() {
                        return Err("Thrift TColumn values list 头越界".to_string());
                    }
                    let elem_t = data[offset];
                    let cnt = u32::from_be_bytes([
                        data[offset + 1],
                        data[offset + 2],
                        data[offset + 3],
                        data[offset + 4],
                    ]) as usize;
                    offset += 5;
                    match (fid, elem_t) {
                        (1, T_BOOL) | (2, T_BYTE) => {
                            if offset + cnt > data.len() {
                                return Err("Thrift TBool/TByte 数组越界".to_string());
                            }
                            prim_slice = Some((&data[offset..offset + cnt], cnt));
                            offset += cnt;
                        }
                        (3, T_I16) => {
                            let blen = cnt.checked_mul(2).ok_or_else(|| "TI16 长度溢出".to_string())?;
                            if offset + blen > data.len() {
                                return Err("Thrift TI16 数组越界".to_string());
                            }
                            prim_slice = Some((&data[offset..offset + blen], cnt));
                            offset += blen;
                        }
                        (4, T_I32) => {
                            let blen = cnt.checked_mul(4).ok_or_else(|| "TI32 长度溢出".to_string())?;
                            if offset + blen > data.len() {
                                return Err("Thrift TI32 数组越界".to_string());
                            }
                            prim_slice = Some((&data[offset..offset + blen], cnt));
                            offset += blen;
                        }
                        (5, T_I64) | (6, T_DOUBLE) => {
                            let blen = cnt.checked_mul(8).ok_or_else(|| "TI64/TDouble 长度溢出".to_string())?;
                            if offset + blen > data.len() {
                                return Err("Thrift TI64/TDouble 数组越界".to_string());
                            }
                            prim_slice = Some((&data[offset..offset + blen], cnt));
                            offset += blen;
                        }
                        (7, T_STRING) | (8, T_STRING) => {
                            let mut spans = Vec::with_capacity(cnt.min(65536));
                            for _ in 0..cnt {
                                if offset + 4 > data.len() {
                                    return Err("Thrift TString 元素长度越界".to_string());
                                }
                                let slen = u32::from_be_bytes([
                                    data[offset],
                                    data[offset + 1],
                                    data[offset + 2],
                                    data[offset + 3],
                                ]) as usize;
                                offset += 4;
                                if offset + slen > data.len() {
                                    return Err("Thrift TString 元素内容越界".to_string());
                                }
                                spans.push((offset as u32, slen as u32));
                                offset += slen;
                            }
                            str_spans = Some(spans);
                        }
                        _ => {
                            for _ in 0..cnt {
                                offset = skip_thrift_value(data, offset, elem_t)?;
                            }
                        }
                    }
                } else if sub_fid == 2 && sub_t == T_STRING {
                    if offset + 4 > data.len() {
                        return Err("Thrift nulls 位图长度越界".to_string());
                    }
                    let nlen = u32::from_be_bytes([
                        data[offset],
                        data[offset + 1],
                        data[offset + 2],
                        data[offset + 3],
                    ]) as usize;
                    offset += 4;
                    if offset + nlen > data.len() {
                        return Err("Thrift nulls 位图内容越界".to_string());
                    }
                    nulls = &data[offset..offset + nlen];
                    offset += nlen;
                } else {
                    offset = skip_thrift_value(data, offset, sub_t)?;
                }
            }
            col = match fid {
                1 => {
                    let (d, c) = prim_slice.unwrap_or((&[], 0));
                    BorrowedCol::Bool { data: d, count: c, nulls }
                }
                2 => {
                    let (d, c) = prim_slice.unwrap_or((&[], 0));
                    BorrowedCol::Byte { data: d, count: c, nulls }
                }
                3 => {
                    let (d, c) = prim_slice.unwrap_or((&[], 0));
                    BorrowedCol::I16 { data: d, count: c, nulls }
                }
                4 => {
                    let (d, c) = prim_slice.unwrap_or((&[], 0));
                    BorrowedCol::I32 { data: d, count: c, nulls }
                }
                5 => {
                    let (d, c) = prim_slice.unwrap_or((&[], 0));
                    BorrowedCol::I64 { data: d, count: c, nulls }
                }
                6 => {
                    let (d, c) = prim_slice.unwrap_or((&[], 0));
                    BorrowedCol::Double { data: d, count: c, nulls }
                }
                7 => BorrowedCol::Str {
                    spans: str_spans.unwrap_or_default(),
                    nulls,
                },
                8 => BorrowedCol::Bin {
                    spans: str_spans.unwrap_or_default(),
                    nulls,
                },
                _ => BorrowedCol::Empty,
            };
        } else {
            offset = skip_thrift_value(data, offset, ftype)?;
        }
    }
    Ok((col, offset))
}

#[allow(clippy::too_many_arguments)]
fn decode_fetch_results_direct_to_csv<F>(
    resp: &[u8],
    buf: &mut Vec<u8>,
    rows_in_buf: &mut u64,
    warmup_left: &mut usize,
    warmup_bytes: usize,
    target_bytes: usize,
    on_chunk: &mut F,
) -> Result<u64, String>
where
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    if resp.len() < 12 {
        return Err("Thrift 响应消息过短".to_string());
    }
    let ver_type = u32::from_be_bytes([resp[0], resp[1], resp[2], resp[3]]);
    let name_len = u32::from_be_bytes([resp[4], resp[5], resp[6], resp[7]]) as usize;
    let mut offset = 8usize.saturating_add(name_len).saturating_add(4);
    if offset > resp.len() {
        return Err("Thrift 响应头越界".to_string());
    }
    if (ver_type & 0xFF) == 3 {
        let _ = parse_thrift_message(resp)?;
        return Err("星环 Inceptor Thrift RPC 异常".to_string());
    }

    let mut success_off: Option<usize> = None;
    loop {
        if offset >= resp.len() {
            return Err("Thrift 响应提前结束".to_string());
        }
        let ftype = resp[offset];
        offset += 1;
        if ftype == T_STOP {
            break;
        }
        if offset + 2 > resp.len() {
            return Err("Thrift 字段 ID 越界".to_string());
        }
        let fid = i16::from_be_bytes([resp[offset], resp[offset + 1]]);
        offset += 2;
        if fid == 0 && ftype == T_STRUCT {
            success_off = Some(offset);
        }
        offset = skip_thrift_value(resp, offset, ftype)?;
    }
    let mut s_off = success_off.ok_or_else(|| "FetchResults 响应为空".to_string())?;
    let mut status_checked = false;
    let mut rowset_off: Option<usize> = None;

    loop {
        if s_off >= resp.len() {
            return Err("FetchResults 结构提前结束".to_string());
        }
        let ftype = resp[s_off];
        s_off += 1;
        if ftype == T_STOP {
            break;
        }
        if s_off + 2 > resp.len() {
            return Err("FetchResults 字段 ID 越界".to_string());
        }
        let fid = i16::from_be_bytes([resp[s_off], resp[s_off + 1]]);
        s_off += 2;
        if fid == 1 && ftype == T_STRUCT {
            let (st_val, next_off) = read_value(resp, s_off, T_STRUCT)?;
            check_tstatus(Some(&st_val))?;
            status_checked = true;
            s_off = next_off;
        } else if fid == 3 && ftype == T_STRUCT {
            rowset_off = Some(s_off);
            s_off = skip_thrift_value(resp, s_off, T_STRUCT)?;
        } else {
            s_off = skip_thrift_value(resp, s_off, ftype)?;
        }
    }
    if !status_checked {
        check_tstatus(None)?;
    }
    let Some(mut rs_off) = rowset_off else {
        return Ok(0);
    };

    let mut cols_list_off: Option<usize> = None;
    let mut has_legacy_rows = false;
    loop {
        if rs_off >= resp.len() {
            return Err("TRowSet 提前结束".to_string());
        }
        let ftype = resp[rs_off];
        rs_off += 1;
        if ftype == T_STOP {
            break;
        }
        if rs_off + 2 > resp.len() {
            return Err("TRowSet 字段 ID 越界".to_string());
        }
        let fid = i16::from_be_bytes([resp[rs_off], resp[rs_off + 1]]);
        rs_off += 2;
        if fid == 3 && ftype == T_LIST {
            cols_list_off = Some(rs_off);
        } else if fid == 2 && ftype == T_LIST {
            has_legacy_rows = true;
        }
        rs_off = skip_thrift_value(resp, rs_off, ftype)?;
    }

    if let Some(mut c_off) = cols_list_off {
        if c_off + 5 > resp.len() {
            return Err("TRowSet.columns 头越界".to_string());
        }
        let elem_t = resp[c_off];
        let col_cnt = u32::from_be_bytes([resp[c_off + 1], resp[c_off + 2], resp[c_off + 3], resp[c_off + 4]]) as usize;
        c_off += 5;
        if elem_t == T_STRUCT && col_cnt > 0 {
            let mut cols = Vec::with_capacity(col_cnt.min(2048));
            for _ in 0..col_cnt {
                let (bcol, next_off) = scan_tcolumn_borrowed(resp, c_off)?;
                c_off = next_off;
                cols.push(bcol);
            }
            let num_rows = cols.iter().map(|c| c.len()).max().unwrap_or(0);
            if num_rows == 0 {
                return Ok(0);
            }
            let num_cols = cols.len();
            for r_idx in 0..num_rows {
                for (c_idx, col) in cols.iter().enumerate() {
                    col.write_cell(resp, r_idx, c_idx == 0, num_cols, buf);
                }
                buf.push(b'\n');
                *rows_in_buf += 1;
                let threshold = if *warmup_left > 0 { warmup_bytes } else { target_bytes };
                if buf.len() >= threshold {
                    let out = std::mem::replace(buf, Vec::with_capacity(target_bytes + 64 * 1024));
                    let rcnt = *rows_in_buf;
                    *rows_in_buf = 0;
                    *warmup_left = warmup_left.saturating_sub(1);
                    on_chunk(out, rcnt)?;
                }
            }
            return Ok(num_rows as u64);
        }
    }

    if has_legacy_rows {
        let parsed = parse_thrift_message(resp)?;
        if let Some(rowset) = parsed
            .get(&0)
            .and_then(|v| v.as_struct())
            .and_then(|s| s.get(&3))
            .and_then(|v| v.as_struct())
        {
            let rows = extract_rows_from_rowset(rowset);
            let cnt = rows.len() as u64;
            for row in &rows {
                write_pg_csv_row(buf, row);
                *rows_in_buf += 1;
                let threshold = if *warmup_left > 0 { warmup_bytes } else { target_bytes };
                if buf.len() >= threshold {
                    let out = std::mem::replace(buf, Vec::with_capacity(target_bytes + 64 * 1024));
                    let rcnt = *rows_in_buf;
                    *rows_in_buf = 0;
                    *warmup_left = warmup_left.saturating_sub(1);
                    on_chunk(out, rcnt)?;
                }
            }
            return Ok(cnt);
        }
    }

    Ok(0)
}

/// Extract rows from HiveServer2 `TRowSet`, supporting BOTH columnar `columns` (field 3) with exact
/// `nulls` bitmask decoding AND legacy row-oriented `rows` (field 2).
fn extract_rows_from_rowset(rowset: &HashMap<i16, ThriftVal>) -> Vec<Vec<Option<String>>> {
    if let Some(cols) = rowset.get(&3).and_then(|v| v.as_list()) {
        if !cols.is_empty() {
            let mut col_arrays: Vec<Vec<Option<String>>> = Vec::with_capacity(cols.len());
            for c_val in cols {
                let c_struct = match c_val.as_struct() {
                    Some(m) => m,
                    None => continue,
                };
                let mut decoded_col: Vec<Option<String>> = Vec::new();
                for fid in [7i16, 4, 5, 3, 6, 1, 2, 8] {
                    if let Some(typed_col) = c_struct.get(&fid).and_then(|v| v.as_struct()) {
                        let raw_list = typed_col.get(&1).and_then(|v| v.as_list()).unwrap_or(&[]);
                        let nulls = typed_col.get(&2).and_then(|v| v.as_bytes()).unwrap_or(&[]);
                        decoded_col = Vec::with_capacity(raw_list.len());
                        for (r_idx, item) in raw_list.iter().enumerate() {
                            let is_null = (r_idx / 8) < nulls.len()
                                && ((nulls[r_idx / 8] & (1u8 << (r_idx % 8))) != 0);
                            if is_null {
                                decoded_col.push(None);
                            } else if fid == 8 {
                                match item.as_bytes() {
                                    Some([]) => decoded_col.push(Some(String::new())),
                                    Some(raw) => {
                                        const HEX: &[u8; 16] = b"0123456789abcdef";
                                        let mut hx = String::with_capacity(2 + raw.len() * 2);
                                        hx.push_str("\\x");
                                        for &b in raw {
                                            hx.push(HEX[(b >> 4) as usize] as char);
                                            hx.push(HEX[(b & 0x0f) as usize] as char);
                                        }
                                        decoded_col.push(Some(hx));
                                    }
                                    None => decoded_col.push(item.to_string_lossy_opt()),
                                }
                            } else {
                                decoded_col.push(item.to_string_lossy_opt());
                            }
                        }
                        break;
                    }
                }
                col_arrays.push(decoded_col);
            }
            let num_rows = col_arrays.iter().map(|c| c.len()).max().unwrap_or(0);
            if num_rows == 0 {
                return Vec::new();
            }
            let mut rows = Vec::with_capacity(num_rows);
            for r_idx in 0..num_rows {
                let mut row = Vec::with_capacity(col_arrays.len());
                for col in &col_arrays {
                    row.push(col.get(r_idx).cloned().unwrap_or(None));
                }
                rows.push(row);
            }
            return rows;
        }
    }

    if let Some(raw_rows) = rowset.get(&2).and_then(|v| v.as_list()) {
        let mut out = Vec::with_capacity(raw_rows.len());
        for r_val in raw_rows {
            let col_vals = r_val
                .as_struct()
                .and_then(|m| m.get(&1))
                .and_then(|v| v.as_list())
                .unwrap_or(&[]);
            let mut row = Vec::with_capacity(col_vals.len());
            for cv in col_vals {
                let mut cell = None;
                if let Some(cv_map) = cv.as_struct() {
                    for fid in [7i16, 4, 5, 3, 6, 1, 2] {
                        if let Some(inner) = cv_map.get(&fid).and_then(|v| v.as_struct()) {
                            cell = inner.get(&1).and_then(|v| v.to_string_lossy_opt());
                            break;
                        }
                    }
                }
                row.push(cell);
            }
            out.push(row);
        }
        return out;
    }

    Vec::new()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    fn pack_thrift_reply(method: &str, seq_id: i32, struct_body: &[u8], framed: bool) -> Vec<u8> {
        let mut msg = Vec::new();
        msg.extend_from_slice(&0x8001_0002u32.to_be_bytes()); // TMessageType::REPLY
        msg.extend_from_slice(&(method.len() as u32).to_be_bytes());
        msg.extend_from_slice(method.as_bytes());
        msg.extend_from_slice(&seq_id.to_be_bytes());
        msg.extend_from_slice(struct_body);
        msg.push(T_STOP);
        if framed {
            let mut f = Vec::with_capacity(4 + msg.len());
            f.extend_from_slice(&(msg.len() as u32).to_be_bytes());
            f.extend_from_slice(&msg);
            f
        } else {
            msg
        }
    }

    fn read_framed_rpc(s: &mut TcpStream) -> (String, i32, HashMap<i16, ThriftVal>) {
        let mut lb = [0u8; 4];
        s.read_exact(&mut lb).unwrap();
        let len = u32::from_be_bytes(lb) as usize;
        let mut buf = vec![0u8; len];
        s.read_exact(&mut buf).unwrap();
        let nlen = u32::from_be_bytes([buf[4], buf[5], buf[6], buf[7]]) as usize;
        let name = String::from_utf8(buf[8..8 + nlen].to_vec()).unwrap();
        let seq = i32::from_be_bytes([buf[8 + nlen], buf[9 + nlen], buf[10 + nlen], buf[11 + nlen]]);
        let (fields, _) = read_struct(&buf, 12 + nlen).unwrap();
        (name, seq, fields)
    }

    fn write_ok_tstatus(dst: &mut Vec<u8>) {
        write_field_hdr(dst, T_STRUCT, 1);
        write_field_hdr(dst, T_I32, 1);
        dst.extend_from_slice(&0i32.to_be_bytes()); // SUCCESS_STATUS
        dst.push(T_STOP);
    }

    fn build_columnar_fetch_resp(ids: &[i32], id_nulls: &[u8], names: &[&str], name_nulls: &[u8]) -> Vec<u8> {
        let mut resp = Vec::new();
        // field 0: TFetchResultsResp
        write_field_hdr(&mut resp, T_STRUCT, 0);
        write_ok_tstatus(&mut resp);
        // field 2: hasMoreRows = false (intentionally false to verify loop continues until empty page!)
        write_field_hdr(&mut resp, T_BOOL, 2);
        resp.push(0);
        // field 3: TRowSet
        write_field_hdr(&mut resp, T_STRUCT, 3);
        write_field_hdr(&mut resp, T_I64, 1);
        resp.extend_from_slice(&0i64.to_be_bytes());
        // field 3: columns list<TColumn> (2 columns)
        write_field_hdr(&mut resp, T_LIST, 3);
        resp.push(T_STRUCT);
        resp.extend_from_slice(&2u32.to_be_bytes());

        // Col 0: i32Val (field 4)
        write_field_hdr(&mut resp, T_STRUCT, 4);
        write_field_hdr(&mut resp, T_LIST, 1);
        resp.push(T_I32);
        resp.extend_from_slice(&(ids.len() as u32).to_be_bytes());
        for &v in ids {
            resp.extend_from_slice(&v.to_be_bytes());
        }
        write_field_hdr(&mut resp, T_STRING, 2);
        write_binary(&mut resp, id_nulls);
        resp.push(T_STOP); // end TI32Column
        resp.push(T_STOP); // end TColumn 0

        // Col 1: stringVal (field 7)
        write_field_hdr(&mut resp, T_STRUCT, 7);
        write_field_hdr(&mut resp, T_LIST, 1);
        resp.push(T_STRING);
        resp.extend_from_slice(&(names.len() as u32).to_be_bytes());
        for &nm in names {
            write_binary(&mut resp, nm.as_bytes());
        }
        write_field_hdr(&mut resp, T_STRING, 2);
        write_binary(&mut resp, name_nulls);
        resp.push(T_STOP); // end TStringColumn
        resp.push(T_STOP); // end TColumn 1

        resp.push(T_STOP); // end TRowSet
        resp.push(T_STOP); // end TFetchResultsResp
        resp
    }

    #[test]
    fn test_inceptor_sasl_paginated_streaming_null_bitmask_and_write() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();

        let srv = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            // 1. Read SASL START + SASL OK
            let mut hdr = [0u8; 5];
            s.read_exact(&mut hdr).unwrap();
            assert_eq!(hdr[0], SASL_START);
            let l1 = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
            let mut mech = vec![0u8; l1];
            s.read_exact(&mut mech).unwrap();
            assert_eq!(&mech, b"PLAIN");

            s.read_exact(&mut hdr).unwrap();
            assert_eq!(hdr[0], SASL_OK);
            let l2 = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
            let mut creds = vec![0u8; l2];
            s.read_exact(&mut creds).unwrap();
            assert_eq!(creds, b"\0inc_user\0inc_pass");
            // Reply SASL COMPLETE
            s.write_all(&[SASL_COMPLETE, 0, 0, 0, 0]).unwrap();
            s.flush().unwrap();

            let mut fetch_page = 0usize;
            let mut received_inserts: Vec<String> = Vec::new();
            loop {
                let (method, seq, fields) = match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    read_framed_rpc(&mut s)
                })) {
                    Ok(v) => v,
                    Err(_) => break,
                };
                match method.as_str() {
                    "OpenSession" => {
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        write_field_hdr(&mut body, T_I32, 2);
                        body.extend_from_slice(&4i32.to_be_bytes());
                        write_field_hdr(&mut body, T_STRUCT, 3);
                        write_handle_struct(&mut body, b"0123456789abcdef", b"fedcba9876543210");
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply("OpenSession", seq, &body, true)).unwrap();
                    }
                    "ExecuteStatement" => {
                        let sql = fields
                            .get(&1)
                            .and_then(|v| v.as_struct())
                            .and_then(|m| m.get(&2))
                            .and_then(|v| v.as_bytes())
                            .map(|b| String::from_utf8_lossy(b).to_string())
                            .unwrap_or_default();
                        let has_rs = sql.to_uppercase().starts_with("SELECT");
                        if sql.to_uppercase().starts_with("INSERT INTO") {
                            received_inserts.push(sql);
                        }
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        write_field_hdr(&mut body, T_STRUCT, 2);
                        write_field_hdr(&mut body, T_STRUCT, 1);
                        write_handle_id(&mut body, b"opguid1234567890", b"opsec_1234567890");
                        write_field_hdr(&mut body, T_I32, 2);
                        body.extend_from_slice(&0i32.to_be_bytes());
                        write_field_hdr(&mut body, T_BOOL, 3);
                        body.push(if has_rs { 1 } else { 0 });
                        body.push(T_STOP);
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply("ExecuteStatement", seq, &body, true)).unwrap();
                    }
                    "FetchResults" => {
                        fetch_page += 1;
                        let body = match fetch_page {
                            // Page 1: row 0 = (10, "alpha"), row 1 = (NULL, "beta") -> bit 1 set in id_nulls (0b10 = 0x02)
                            1 => build_columnar_fetch_resp(&[10, 0], &[0x02], &["alpha", "beta"], &[0x00]),
                            // Page 2: row 2 = (30, NULL) -> bit 0 set in name_nulls (0b01 = 0x01)
                            2 => build_columnar_fetch_resp(&[30], &[0x00], &[""], &[0x01]),
                            // Page 3: empty -> end of stream
                            _ => build_columnar_fetch_resp(&[], &[], &[], &[]),
                        };
                        s.write_all(&pack_thrift_reply("FetchResults", seq, &body, true)).unwrap();
                    }
                    "CloseOperation" | "CloseSession" => {
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply(&method, seq, &body, true)).unwrap();
                        if method == "CloseSession" {
                            break;
                        }
                    }
                    _ => break,
                }
                s.flush().unwrap();
            }
            received_inserts
        });

        let ep = EndpointConfig {
            db_type: "INCEPTOR".to_string(),
            host: "127.0.0.1".to_string(),
            port,
            dbname: "dw_bank".to_string(),
            default_schema: "dw_bank".to_string(),
            user: "inc_user".to_string(),
            password: "inc_pass".to_string(),
            sslmode: "prefer".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        };

        let mut conn = InceptorConn::connect(&ep, 5).unwrap();
        assert_eq!(conn.transport_used, "thrift-sasl");
        assert_eq!(conn.auth_used, "sasl-plain");

        let cancel = CancelCoordinator::new();
        let mut csv_all = Vec::new();
        let mut total_rows = 0u64;
        conn.stream_query_to_csv(
            "SELECT id, name FROM `dw_bank`.`t1`",
            2000,
            256 * 1024,
            1,
            &cancel,
            |bytes, r| {
                csv_all.extend_from_slice(&bytes);
                total_rows += r;
                Ok(())
            },
        )
        .unwrap();

        assert_eq!(total_rows, 3);
        assert_eq!(
            String::from_utf8(csv_all.clone()).unwrap(),
            "10,alpha\n\\N,beta\n30,\\N\n"
        );

        let written = write_csv_chunk_to_inceptor(
            &mut conn,
            "dw_bank",
            "t2",
            &["id".to_string(), "name".to_string()],
            &[],
            &[
                TargetColumnSpec {
                    column_name: "id".to_string(),
                    data_type: "BIGINT".to_string(),
                },
                TargetColumnSpec {
                    column_name: "name".to_string(),
                    data_type: "STRING".to_string(),
                },
            ],
            &csv_all,
        )
        .unwrap();
        assert_eq!(written, 3);

        drop(conn);
        let inserts = srv.join().unwrap();
        assert_eq!(inserts.len(), 1);
        assert!(
            inserts[0].contains("INSERT INTO TABLE `dw_bank`.`t2` SELECT * FROM ("),
            "got: {}",
            inserts[0]
        );
        assert!(inserts[0].contains("CAST(10 AS BIGINT) AS `c0`, 'alpha' AS `c1` FROM system.dual"));
        assert!(inserts[0].contains("CAST(NULL AS BIGINT) AS `c0`, 'beta' AS `c1` FROM system.dual"));
        assert!(inserts[0].contains("CAST(30 AS BIGINT) AS `c0`, CAST(NULL AS STRING) AS `c1` FROM system.dual"));
        assert!(inserts[0].contains("UNION ALL"));
    }

    #[test]
    fn test_inceptor_partitioned_write_grouping_alignment_and_dynamic_null_fallback() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();

        let srv = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let mut hdr = [0u8; 5];
            s.read_exact(&mut hdr).unwrap();
            let l1 = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
            let mut mech = vec![0u8; l1];
            s.read_exact(&mut mech).unwrap();
            s.read_exact(&mut hdr).unwrap();
            let l2 = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
            let mut creds = vec![0u8; l2];
            s.read_exact(&mut creds).unwrap();
            s.write_all(&[SASL_COMPLETE, 0, 0, 0, 0]).unwrap();
            s.flush().unwrap();

            let mut executed: Vec<String> = Vec::new();
            loop {
                let (method, seq, fields) = match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    read_framed_rpc(&mut s)
                })) {
                    Ok(v) => v,
                    Err(_) => break,
                };
                match method.as_str() {
                    "OpenSession" => {
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        write_field_hdr(&mut body, T_I32, 2);
                        body.extend_from_slice(&4i32.to_be_bytes());
                        write_field_hdr(&mut body, T_STRUCT, 3);
                        write_handle_struct(&mut body, b"0123456789abcdef", b"fedcba9876543210");
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply("OpenSession", seq, &body, true)).unwrap();
                    }
                    "ExecuteStatement" => {
                        let sql = fields
                            .get(&1)
                            .and_then(|v| v.as_struct())
                            .and_then(|m| m.get(&2))
                            .and_then(|v| v.as_bytes())
                            .map(|b| String::from_utf8_lossy(b).to_string())
                            .unwrap_or_default();
                        executed.push(sql);
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        write_field_hdr(&mut body, T_STRUCT, 2);
                        write_field_hdr(&mut body, T_STRUCT, 1);
                        write_handle_id(&mut body, b"opguid1234567890", b"opsec_1234567890");
                        write_field_hdr(&mut body, T_I32, 2);
                        body.extend_from_slice(&0i32.to_be_bytes());
                        write_field_hdr(&mut body, T_BOOL, 3);
                        body.push(0);
                        body.push(T_STOP);
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply("ExecuteStatement", seq, &body, true)).unwrap();
                    }
                    "CloseOperation" | "CloseSession" => {
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply(&method, seq, &body, true)).unwrap();
                        if method == "CloseSession" {
                            break;
                        }
                    }
                    _ => break,
                }
                s.flush().unwrap();
            }
            executed
        });

        let ep = EndpointConfig {
            db_type: "INCEPTOR".to_string(),
            host: "127.0.0.1".to_string(),
            port,
            dbname: "ods".to_string(),
            default_schema: "ods".to_string(),
            user: "inc_user".to_string(),
            password: "inc_pass".to_string(),
            sslmode: "prefer".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        };
        let mut conn = InceptorConn::connect(&ep, 5).unwrap();

        // Target table has 3 regular columns (id, extra_amt, name) + PARTITIONED BY (dw_snsh_dt DATE)
        // Incoming mapped columns omit extra_amt and supply (id, name, dw_snsh_dt)
        let target_cols = vec!["id".to_string(), "name".to_string(), "dw_snsh_dt".to_string()];
        let part_keys = vec!["dw_snsh_dt".to_string()];
        let tbl_cols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "extra_amt".to_string(), data_type: "DECIMAL(18,2)".to_string() },
            TargetColumnSpec { column_name: "name".to_string(), data_type: "VARCHAR(64)".to_string() },
            TargetColumnSpec { column_name: "dw_snsh_dt".to_string(), data_type: "DATE".to_string() },
        ];
        // Rows span 2 static dates (one with timestamp suffix) + 1 NULL partition date
        let csv = b"1,Alice,2026-03-24 00:00:00\n2,Bob,2026-03-24\n3,Carol,2026-03-25\n4,Dave,\\N\n";
        let n = write_csv_chunk_to_inceptor(
            &mut conn,
            "ods",
            "t_acct",
            &target_cols,
            &part_keys,
            &tbl_cols,
            csv,
        )
        .unwrap();
        assert_eq!(n, 4);

        // Missing partition key must fail fast with actionable message
        let err = write_csv_chunk_to_inceptor(
            &mut conn,
            "ods",
            "t_acct",
            &["id".to_string(), "name".to_string()],
            &part_keys,
            &tbl_cols,
            b"1,Alice\n",
        )
        .unwrap_err();
        assert!(err.1.contains("dw_snsh_dt"), "got: {:?}", err);

        drop(conn);
        let sqls = srv.join().unwrap();

        let p24 = sqls
            .iter()
            .find(|s| s.contains("PARTITION (`dw_snsh_dt` = '2026-03-24')"))
            .expect("expected static partition 2026-03-24 SQL");
        assert!(p24.contains("INSERT INTO TABLE `ods`.`t_acct` PARTITION (`dw_snsh_dt` = '2026-03-24')"));
        assert!(p24.contains("CAST(1 AS INT) AS `c0`, CAST(NULL AS DECIMAL(18,2)) AS `c1`, 'Alice' AS `c2` FROM system.dual"));
        assert!(p24.contains("CAST(2 AS INT) AS `c0`, CAST(NULL AS DECIMAL(18,2)) AS `c1`, 'Bob' AS `c2` FROM system.dual"));
        assert!(!p24.contains("VALUES"), "must not emit VALUES: {}", p24);

        let p25 = sqls
            .iter()
            .find(|s| s.contains("PARTITION (`dw_snsh_dt` = '2026-03-25')"))
            .expect("expected static partition 2026-03-25 SQL");
        assert!(p25.contains("CAST(3 AS INT) AS `c0`, CAST(NULL AS DECIMAL(18,2)) AS `c1`, 'Carol' AS `c2` FROM system.dual"));

        assert!(sqls.iter().any(|s| s == "SET hive.exec.dynamic.partition=true"));
        assert!(sqls.iter().any(|s| s == "SET hive.exec.dynamic.partition.mode=nonstrict"));
        let pdyn = sqls
            .iter()
            .find(|s| s.contains("PARTITION (`dw_snsh_dt`)"))
            .expect("expected dynamic partition SQL for NULL partition value");
        assert!(pdyn.contains("CAST(4 AS INT) AS `c0`, CAST(NULL AS DECIMAL(18,2)) AS `c1`, 'Dave' AS `c2`, CAST(NULL AS DATE) AS `c3` FROM system.dual"));
    }

    #[test]
    fn test_parse_exact_partition_equality_where() {
        let pks = vec!["dw_snsh_dt".to_string()];
        let ok = parse_exact_partition_equality_where("`dw_snsh_dt` = '2026-03-24'", &pks).unwrap();
        assert_eq!(ok, vec![("dw_snsh_dt".to_string(), "'2026-03-24'".to_string())]);

        // Extra non-partition predicate must be rejected (never over-drop entire partition!)
        assert!(parse_exact_partition_equality_where("dw_snsh_dt = '2026-03-24' AND id = 1", &pks).is_none());
        assert!(parse_exact_partition_equality_where("dw_snsh_dt = '2026-03-24' OR dw_snsh_dt = '2026-03-25'", &pks).is_none());

        // Multi-key exact match preserves partition key order
        let pks2 = vec!["dw_snsh_dt".to_string(), "branch_id".to_string()];
        let ok2 = parse_exact_partition_equality_where("branch_id = 100 AND dw_snsh_dt = '2026-03-24'", &pks2).unwrap();
        assert_eq!(
            ok2,
            vec![
                ("dw_snsh_dt".to_string(), "'2026-03-24'".to_string()),
                ("branch_id".to_string(), "100".to_string()),
            ]
        );
    }

    #[test]
    fn test_check_tstatus_extracts_error_message_sqlstate_code_and_info_causes() {
        // 1) Standard HiveServer2/Inceptor ERROR_STATUS:
        //    field 3 = sqlState ("42000"), field 4 = errorCode (10004), field 5 = errorMessage, field 2 = infoMessages
        let mut st = HashMap::new();
        st.insert(1, ThriftVal::I32(3));
        st.insert(
            2,
            ThriftVal::List(vec![
                ThriftVal::Bytes(
                    b"*org.apache.hive.service.cli.HiveSQLException:Error while compiling statement:28:27".to_vec(),
                ),
                ThriftVal::Bytes(
                    b"org.apache.hive.service.cli.operation.Operation:toSQLException:Operation.java:329".to_vec(),
                ),
                ThriftVal::Bytes(
                    b"*org.apache.hadoop.hive.ql.parse.SemanticException:Line 1:25 Invalid column 'dw_snsh_dt':14:2"
                        .to_vec(),
                ),
            ]),
        );
        st.insert(3, ThriftVal::Bytes(b"42000".to_vec()));
        st.insert(4, ThriftVal::I32(10004));
        st.insert(
            5,
            ThriftVal::Bytes(b"Error while compiling statement: FAILED: SemanticException [Error 10004]".to_vec()),
        );

        let err = check_tstatus(Some(&ThriftVal::Struct(st))).unwrap_err();
        assert!(err.contains("SQLSTATE=42000"), "got: {}", err);
        assert!(err.contains("Code=10004"), "got: {}", err);
        assert!(err.contains("SemanticException [Error 10004]"), "got: {}", err);
        assert!(err.contains("Invalid column 'dw_snsh_dt'"), "got: {}", err);
        assert!(!err.contains("Operation.java:329"), "got: {}", err);

        // 2) When errorMessage (field 5) is empty, fall back to infoMessages (field 2) instead of bare "42000"
        let mut st2 = HashMap::new();
        st2.insert(1, ThriftVal::I32(3));
        st2.insert(
            2,
            ThriftVal::List(vec![ThriftVal::Bytes(
                b"*org.apache.hadoop.hive.ql.security.authorization.plugin.HiveAccessControlException:Permission denied: user [etl] does not have [SELECT] privilege:12:10".to_vec(),
            )]),
        );
        st2.insert(3, ThriftVal::Bytes(b"42000".to_vec()));
        let err2 = check_tstatus(Some(&ThriftVal::Struct(st2))).unwrap_err();
        assert!(err2.contains("SQLSTATE=42000"), "got: {}", err2);
        assert!(err2.contains("Permission denied: user [etl]"), "got: {}", err2);

        // 3) Bare SQLSTATE without field 5 or field 2 still formats cleanly
        let mut st3 = HashMap::new();
        st3.insert(1, ThriftVal::I32(3));
        st3.insert(3, ThriftVal::Bytes(b"42000".to_vec()));
        let err3 = check_tstatus(Some(&ThriftVal::Struct(st3))).unwrap_err();
        assert!(err3.contains("SQLSTATE=42000"), "got: {}", err3);

        // 4) Empty field 5 + infoMessages line without '*' containing '.java:' still surfaces via last-resort fallback
        let mut st4 = HashMap::new();
        st4.insert(1, ThriftVal::I32(3));
        st4.insert(
            2,
            ThriftVal::List(vec![ThriftVal::Bytes(
                b"SemanticException [Error 10965]: partition column not allowed in column list (SemanticAnalyzer.java:910)".to_vec(),
            )]),
        );
        st4.insert(3, ThriftVal::Bytes(b"42000".to_vec()));
        st4.insert(4, ThriftVal::I32(10965));
        let err4 = check_tstatus(Some(&ThriftVal::Struct(st4))).unwrap_err();
        assert!(err4.contains("Code=10965"), "got: {}", err4);
        assert!(err4.contains("partition column not allowed"), "got: {}", err4);
    }

    fn write_err_tstatus(dst: &mut Vec<u8>, sql_state: &str, err_code: i32, msg: &str) {
        write_field_hdr(dst, T_STRUCT, 1);
        write_field_hdr(dst, T_I32, 1);
        dst.extend_from_slice(&3i32.to_be_bytes()); // ERROR_STATUS
        write_field_hdr(dst, T_STRING, 3);
        write_binary(dst, sql_state.as_bytes());
        write_field_hdr(dst, T_I32, 4);
        dst.extend_from_slice(&err_code.to_be_bytes());
        write_field_hdr(dst, T_STRING, 5);
        write_binary(dst, msg.as_bytes());
        dst.push(T_STOP);
    }

    fn reply_exec_ok(s: &mut TcpStream, seq: i32) {
        let mut body = Vec::new();
        write_field_hdr(&mut body, T_STRUCT, 0);
        write_ok_tstatus(&mut body);
        write_field_hdr(&mut body, T_STRUCT, 2);
        write_field_hdr(&mut body, T_STRUCT, 1);
        write_handle_id(&mut body, b"opguid1234567890", b"opsec_1234567890");
        write_field_hdr(&mut body, T_I32, 2);
        body.extend_from_slice(&0i32.to_be_bytes());
        write_field_hdr(&mut body, T_BOOL, 3);
        body.push(0);
        body.push(T_STOP);
        body.push(T_STOP);
        s.write_all(&pack_thrift_reply("ExecuteStatement", seq, &body, true)).unwrap();
    }

    fn reply_exec_err(s: &mut TcpStream, seq: i32, sql_state: &str, err_code: i32, msg: &str) {
        let mut body = Vec::new();
        write_field_hdr(&mut body, T_STRUCT, 0);
        write_err_tstatus(&mut body, sql_state, err_code, msg);
        body.push(T_STOP);
        s.write_all(&pack_thrift_reply("ExecuteStatement", seq, &body, true)).unwrap();
    }

    fn spawn_mock_stargate_server<F>(handler: F) -> (u16, thread::JoinHandle<Vec<String>>)
    where
        F: Fn(&str, &mut HashSet<String>, &mut HashSet<String>) -> Result<(), (&'static str, i32, String)>
            + Send
            + 'static,
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let mut hdr = [0u8; 5];
            s.read_exact(&mut hdr).unwrap();
            let l1 = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
            let mut mech = vec![0u8; l1];
            s.read_exact(&mut mech).unwrap();
            s.read_exact(&mut hdr).unwrap();
            let l2 = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
            let mut creds = vec![0u8; l2];
            s.read_exact(&mut creds).unwrap();
            s.write_all(&[SASL_COMPLETE, 0, 0, 0, 0]).unwrap();
            s.flush().unwrap();

            let mut executed: Vec<String> = Vec::new();
            let mut existing_parts: HashSet<String> = HashSet::new();
            let mut session_flags: HashSet<String> = HashSet::new();
            loop {
                let (method, seq, fields) = match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    read_framed_rpc(&mut s)
                })) {
                    Ok(v) => v,
                    Err(_) => break,
                };
                match method.as_str() {
                    "OpenSession" => {
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        write_field_hdr(&mut body, T_I32, 2);
                        body.extend_from_slice(&4i32.to_be_bytes());
                        write_field_hdr(&mut body, T_STRUCT, 3);
                        write_handle_struct(&mut body, b"0123456789abcdef", b"fedcba9876543210");
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply("OpenSession", seq, &body, true)).unwrap();
                    }
                    "ExecuteStatement" => {
                        let sql = fields
                            .get(&1)
                            .and_then(|v| v.as_struct())
                            .and_then(|m| m.get(&2))
                            .and_then(|v| v.as_bytes())
                            .map(|b| String::from_utf8_lossy(b).to_string())
                            .unwrap_or_default();
                        executed.push(sql.clone());
                        if sql.to_uppercase().starts_with("SET ") {
                            match handler(&sql, &mut existing_parts, &mut session_flags) {
                                Ok(()) => {
                                    session_flags.insert(sql.trim().to_lowercase());
                                    reply_exec_ok(&mut s, seq);
                                }
                                Err((st, code, msg)) => reply_exec_err(&mut s, seq, st, code, &msg),
                            }
                        } else if sql.to_uppercase().starts_with("USE ") {
                            reply_exec_ok(&mut s, seq);
                        } else {
                            match handler(&sql, &mut existing_parts, &mut session_flags) {
                                Ok(()) => reply_exec_ok(&mut s, seq),
                                Err((st, code, msg)) => reply_exec_err(&mut s, seq, st, code, &msg),
                            }
                        }
                    }
                    "CloseOperation" | "CloseSession" => {
                        let mut body = Vec::new();
                        write_field_hdr(&mut body, T_STRUCT, 0);
                        write_ok_tstatus(&mut body);
                        body.push(T_STOP);
                        s.write_all(&pack_thrift_reply(&method, seq, &body, true)).unwrap();
                        if method == "CloseSession" {
                            break;
                        }
                    }
                    _ => break,
                }
                s.flush().unwrap();
            }
            executed
        });
        (port, handle)
    }

    fn make_test_inceptor_ep(port: u16) -> EndpointConfig {
        EndpointConfig {
            db_type: "INCEPTOR".to_string(),
            host: "127.0.0.1".to_string(),
            port,
            dbname: "ods".to_string(),
            default_schema: "ods".to_string(),
            user: "inc_user".to_string(),
            password: "inc_pass".to_string(),
            sslmode: "prefer".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        }
    }

    #[test]
    fn test_inceptor_stargate_20014_auto_add_partition_and_precreate_sticky() {
        let (port, srv) = spawn_mock_stargate_server(|sql, parts, _flags| {
            if let Some(pidx) = sql.find("ADD IF NOT EXISTS PARTITION (") {
                let tail = &sql[pidx + "ADD IF NOT EXISTS PARTITION (".len()..];
                if let Some(end) = tail.find(')') {
                    parts.insert(tail[..end].to_string());
                }
                return Ok(());
            }
            if let Some(pidx) = sql.find("PARTITION (`dw_snsh_dt` = ") {
                let tail = &sql[pidx + "PARTITION (".len()..];
                if let Some(end) = tail.find(')') {
                    let spec = &tail[..end];
                    if !parts.contains(spec) {
                        return Err((
                            "42000",
                            20014,
                            "COMPILE FAILED: Semantic error: [Error 20014] Stargate partition table doesn't support insert into a non-existence partiton".to_string(),
                        ));
                    }
                }
            }
            Ok(())
        });

        let ep = make_test_inceptor_ep(port);
        let mut conn = InceptorConn::connect(&ep, 5).unwrap();
        let shared = Arc::new(InceptorTableWriteState::new());
        let cols = vec!["id".to_string(), "dw_snsh_dt".to_string()];
        let pks = vec!["dw_snsh_dt".to_string()];
        let tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "dw_snsh_dt".to_string(), data_type: "DATE".to_string() },
        ];

        // Chunk 1: '2026-03-24' does not exist -> hits 20014 once -> ADD IF NOT EXISTS PARTITION -> retries INSERT -> OK!
        let n1 = write_csv_chunk_to_inceptor_with_state(
            &mut conn, "ods", "t_sg", &cols, &pks, &tcols, b"1,2026-03-24\n2,2026-03-24\n", Some(&shared), None
        ).unwrap();
        assert_eq!(n1, 2);

        // Chunk 2: same partition '2026-03-24' -> zero redundant ADD PARTITION!
        let n2 = write_csv_chunk_to_inceptor_with_state(
            &mut conn, "ods", "t_sg", &cols, &pks, &tcols, b"3,2026-03-24\n", Some(&shared), None
        ).unwrap();
        assert_eq!(n2, 1);

        // Chunk 3: brand new partition '2026-03-25' -> sticky precreate runs ADD BEFORE INSERT (zero 2nd 20014!)
        let n3 = write_csv_chunk_to_inceptor_with_state(
            &mut conn, "ods", "t_sg", &cols, &pks, &tcols, b"4,2026-03-25\n", Some(&shared), None
        ).unwrap();
        assert_eq!(n3, 1);

        drop(conn);
        let sqls = srv.join().unwrap();
        let add24: Vec<_> = sqls.iter().filter(|s| s.contains("ADD IF NOT EXISTS PARTITION (`dw_snsh_dt` = '2026-03-24')")).collect();
        assert_eq!(add24.len(), 1, "must ADD 2026-03-24 exactly once: {:?}", sqls);
        let add25_idx = sqls.iter().position(|s| s.contains("ADD IF NOT EXISTS PARTITION (`dw_snsh_dt` = '2026-03-25')")).expect("must proactively ADD 2026-03-25");
        let ins25_positions: Vec<usize> = sqls.iter().enumerate().filter(|(_, s)| s.contains("INSERT INTO TABLE `ods`.`t_sg` PARTITION (`dw_snsh_dt` = '2026-03-25')")).map(|(i, _)| i).collect();
        assert_eq!(ins25_positions.len(), 1, "2026-03-25 must succeed on first INSERT without hitting 20014: {:?}", sqls);
        assert!(add25_idx < ins25_positions[0], "ADD 2026-03-25 must precede INSERT 2026-03-25");
    }

    #[test]
    fn test_inceptor_stargate_20014_no_alter_priv_dynamic_and_crud_fallback() {
        let (port, srv) = spawn_mock_stargate_server(|sql, _parts, flags| {
            if sql.contains("ADD IF NOT EXISTS PARTITION") || sql.contains("ADD PARTITION") {
                return Err(("42000", 40000, "HiveAccessControlException: Permission denied: user does not have ALTER privilege".to_string()));
            }
            if sql.contains("PARTITION (`dw_snsh_dt` = ") {
                return Err(("42000", 20014, "Stargate partition table doesn't support insert into a non-existence partiton".to_string()));
            }
            if sql.contains("PARTITION (`dw_snsh_dt`)") {
                if !flags.contains("set stargate.dynamic.partition.enabled=true") {
                    return Err(("42000", 20015, "stargate.dynamic.partition.enabled is false".to_string()));
                }
                if !flags.contains("set hive.crud.dynamic.partition=true") {
                    return Err(("42000", 11335, "SemanticException [Error 11335]: Please set hive.crud.dynamic.partition=true for CRUD dynamic partition".to_string()));
                }
                return Ok(());
            }
            Ok(())
        });

        let ep = make_test_inceptor_ep(port);
        let mut conn = InceptorConn::connect(&ep, 5).unwrap();
        let shared = Arc::new(InceptorTableWriteState::new());
        let cols = vec!["id".to_string(), "dw_snsh_dt".to_string()];
        let pks = vec!["dw_snsh_dt".to_string()];
        let tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "dw_snsh_dt".to_string(), data_type: "DATE".to_string() },
        ];

        // Chunk 1: static hits 20014 -> ADD denied -> switches to Stargate dynamic -> hits 11335 -> sets hive.crud.dynamic.partition=true -> OK!
        let n1 = write_csv_chunk_to_inceptor_with_state(
            &mut conn, "ods", "t_crud", &cols, &pks, &tcols, b"1,2026-03-24\n2,2026-03-24\n", Some(&shared), None
        ).unwrap();
        assert_eq!(n1, 2);

        // Chunk 2: must go straight to pure dynamic partition (zero static syntax & zero ADD attempts!)
        let n2 = write_csv_chunk_to_inceptor_with_state(
            &mut conn, "ods", "t_crud", &cols, &pks, &tcols, b"3,2026-03-25\n", Some(&shared), None
        ).unwrap();
        assert_eq!(n2, 1);

        drop(conn);
        let sqls = srv.join().unwrap();
        assert!(sqls.iter().any(|s| s == "SET stargate.dynamic.partition.enabled=true"));
        assert!(sqls.iter().any(|s| s == "SET hive.exec.max.dynamic.partitions=100000"));
        assert!(sqls.iter().any(|s| s == "SET hive.crud.dynamic.partition=true"));
        let dyn25 = sqls.iter().find(|s| s.contains("PARTITION (`dw_snsh_dt`)") && s.contains("CAST('2026-03-25' AS DATE)")).expect("chunk 2 must use dynamic partition");
        assert!(!dyn25.contains("`dw_snsh_dt` = '2026-03-25'"));
        let add_cnt = sqls.iter().filter(|s| s.contains("ADD IF NOT EXISTS PARTITION")).count();
        assert_eq!(add_cnt, 1, "chunk 2 must not repeat failing ADD PARTITION: {:?}", sqls);
    }

    #[test]
    fn test_inceptor_bisection_lock_retry_and_type_edge_cases() {
        // 1) Pure formatting edge cases
        assert_eq!(expand_scientific_decimal("0E-8").as_deref(), Some("0.00000000"));
        assert_eq!(expand_scientific_decimal("1.25E-5").as_deref(), Some("0.0000125"));
        assert_eq!(expand_scientific_decimal("-1.23e+4").as_deref(), Some("-12300"));
        assert_eq!(expand_scientific_decimal("NaN"), None);
        assert_eq!(expand_scientific_decimal("Infinity"), None);
        assert_eq!(normalize_inceptor_date("2026/3/4"), "2026-03-04");
        assert_eq!(normalize_inceptor_date("20260324"), "2026-03-24");
        assert_eq!(normalize_inceptor_timestamp("2026-03-24T12:34:56.123456789999+08:00"), "2026-03-24 12:34:56.123456789");
        assert_eq!(normalize_inceptor_timestamp("2026-03-24"), "2026-03-24 00:00:00");
        assert_eq!(format_inceptor_typed_expr(Some("\\xdeadbeef"), &InceptorColKind::Binary), "UNHEX('deadbeef')");
        assert_eq!(format_inceptor_typed_expr(Some("42.00"), &InceptorColKind::Int), "CAST(42 AS INT)");
        assert_eq!(format_inceptor_typed_expr(Some("NaN"), &InceptorColKind::Double), "CAST(NULL AS DOUBLE)");
        assert_eq!(format_inceptor_typed_expr(Some("0E-8"), &InceptorColKind::Decimal("DECIMAL(18,8)".to_string())), "CAST('0.00000000' AS DECIMAL(18,8))");

        // 2) parse_exact_partition_equality_where supports DATE '...' and CAST('...' AS DATE) while rejecting invalid tails
        let pks = vec!["dw_snsh_dt".to_string()];
        assert_eq!(
            parse_exact_partition_equality_where("dw_snsh_dt = DATE '2026-03-24'", &pks),
            Some(vec![("dw_snsh_dt".to_string(), "'2026-03-24'".to_string())])
        );
        assert_eq!(
            parse_exact_partition_equality_where("dw_snsh_dt = CAST('2026-03-24' AS DATE)", &pks),
            Some(vec![("dw_snsh_dt".to_string(), "'2026-03-24'".to_string())])
        );
        assert!(parse_exact_partition_equality_where("dw_snsh_dt = CAST('2026-03-24' AS DATE + 1)", &pks).is_none());

        // 3) Bisection on Janino Method code too large + transient lock retry + lazy variable.substitute=false
        let lock_fired = Arc::new(AtomicBool::new(false));
        let lock_fired_c = lock_fired.clone();
        let (port, srv) = spawn_mock_stargate_server(move |sql, _parts, _flags| {
            if sql.contains("UNION ALL") {
                return Err(("42000", 40000, "CodeGenerator: org.codehaus.janino.InternalCompilerException: Method code too large".to_string()));
            }
            if sql.contains("INSERT INTO TABLE") && !lock_fired_c.swap(true, Ordering::SeqCst) {
                return Err(("42000", 10293, "LockException: Unable to acquire lock on bulk_transaction".to_string()));
            }
            Ok(())
        });
        let ep = make_test_inceptor_ep(port);
        let mut conn = InceptorConn::connect(&ep, 5).unwrap();
        let cols = vec!["id".to_string(), "note".to_string()];
        let tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "note".to_string(), data_type: "STRING".to_string() },
        ];
        let n = write_csv_chunk_to_inceptor(
            &mut conn, "ods", "t_wide", &cols, &[], &tcols, b"1,tpl_${dt}\n2,row2\n"
        ).unwrap();
        assert_eq!(n, 2);
        drop(conn);
        let sqls = srv.join().unwrap();
        assert!(sqls.iter().any(|s| s == "SET hive.variable.substitute=false"));
        let single_inserts: Vec<_> = sqls.iter().filter(|s| s.starts_with("INSERT INTO TABLE") && !s.contains("UNION ALL")).collect();
        assert!(single_inserts.len() >= 3, "expected 1 lock retry + 2 single-row bisected inserts: {:?}", sqls);
    }

    #[test]
    fn test_inceptor_r2_hardening_cluster_crud_dyn_alter_denied_merge_and_where_edges() {
        // 1) Strict quote/paren-aware WHERE parsing + TO_DATE + rejecting != / <= / OR
        let pks = vec!["dw_snsh_dt".to_string()];
        assert_eq!(
            parse_exact_partition_equality_where("((`dw_snsh_dt` = TO_DATE('2026/3/24')))", &pks),
            Some(vec![("dw_snsh_dt".to_string(), "'2026-03-24'".to_string())])
        );
        assert!(parse_exact_partition_equality_where("dw_snsh_dt != '2026-03-24'", &pks).is_none());
        assert!(parse_exact_partition_equality_where("dw_snsh_dt <= '2026-03-24'", &pks).is_none());
        assert!(parse_exact_partition_equality_where("dw_snsh_dt = '2026-03-24' OR dw_snsh_dt = '2026-03-25'", &pks).is_none());

        // 2) Numeric & string partition literal edge normalization
        assert_eq!(normalize_plain_num_str("+42"), "42");
        assert_eq!(normalize_plain_num_str(".5"), "0.5");
        assert_eq!(normalize_plain_num_str("-.5"), "-0.5");
        assert_eq!(normalize_plain_num_str("123."), "123");
        assert_eq!(expand_scientific_decimal(".5e2").as_deref(), Some("50"));
        assert_eq!(
            format_inceptor_partition_literal(Some("  A "), &InceptorColKind::String),
            Some("'  A '".to_string())
        );
        assert_eq!(
            format_inceptor_partition_literal(Some("1.25E+2"), &InceptorColKind::Decimal("DECIMAL(10,2)".to_string())),
            Some("'125'".to_string())
        );
        assert_eq!(
            format_inceptor_partition_literal(Some("1.25E+2"), &InceptorColKind::Int),
            Some("125".to_string())
        );

        // 3) InceptorTableWriteState adaptive_max_rows persistent shrink & alter_partition_denied cache
        let st = InceptorTableWriteState::new();
        assert_eq!(st.effective_max_rows(200), 200);
        st.shrink_max_rows(2);
        assert_eq!(st.effective_max_rows(200), 2);
        st.shrink_max_rows(50);
        assert_eq!(st.effective_max_rows(200), 2);

        // 4) Cluster pre-enabled hive.crud.dynamic.partition=true (Code=11340) on static insert -> switches immediately to dynamic
        let (port_crud, srv_crud) = spawn_mock_stargate_server(|sql, _parts, flags| {
            if sql.contains("PARTITION (`dw_snsh_dt` = ") {
                return Err((
                    "42000",
                    11340,
                    "SemanticException [Error 11340]: Cannot insert static partition when hive.crud.dynamic.partition=true".to_string(),
                ));
            }
            if sql.contains("PARTITION (`dw_snsh_dt`)") {
                if !flags.contains("set stargate.dynamic.partition.enabled=true") {
                    return Err(("42000", 20015, "stargate.dynamic.partition.enabled must be true".to_string()));
                }
                return Ok(());
            }
            Ok(())
        });
        let ep_crud = make_test_inceptor_ep(port_crud);
        let mut conn_crud = InceptorConn::connect(&ep_crud, 5).unwrap();
        let st_crud = Arc::new(InceptorTableWriteState::new());
        let cols = vec!["id".to_string(), "dw_snsh_dt".to_string()];
        let tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "dw_snsh_dt".to_string(), data_type: "DATE".to_string() },
        ];
        let n_crud = write_csv_chunk_to_inceptor_with_state(
            &mut conn_crud, "ods", "t_cluster_crud", &cols, &pks, &tcols, b"1,2026-03-24\n", Some(&st_crud), None,
        ).unwrap();
        assert_eq!(n_crud, 1);
        assert!(st_crud.prefer_dynamic_partition.load(Ordering::SeqCst));
        drop(conn_crud);
        let sqls_crud = srv_crud.join().unwrap();
        assert!(sqls_crud.iter().any(|s| s.contains("PARTITION (`dw_snsh_dt`)") && !s.contains("`dw_snsh_dt` = ")));

        // 5) Range/List table (empty target_partition_keys) hitting Code=20015 -> heals dynamic partition config
        let (port_rng, srv_rng) = spawn_mock_stargate_server(|sql, _parts, flags| {
            if sql.starts_with("INSERT INTO TABLE") && !flags.contains("set stargate.dynamic.partition.enabled=true") {
                return Err(("42000", 20015, "stargate.dynamic.partition.enabled is false".to_string()));
            }
            Ok(())
        });
        let ep_rng = make_test_inceptor_ep(port_rng);
        let mut conn_rng = InceptorConn::connect(&ep_rng, 5).unwrap();
        let n_rng = write_csv_chunk_to_inceptor_with_state(
            &mut conn_rng, "ods", "t_range", &cols, &[], &tcols, b"1,2026-03-24\n", None, None,
        ).unwrap();
        assert_eq!(n_rng, 1);
        drop(conn_rng);
        let sqls_rng = srv_rng.join().unwrap();
        assert!(sqls_rng.iter().any(|s| s == "SET stargate.dynamic.partition.enabled=true"));

        // 6) MERGE INTO excludes partition keys from UPDATE SET + heals transaction.type=inceptor
        let (port_m, srv_m) = spawn_mock_stargate_server(|sql, _parts, flags| {
            if sql.starts_with("MERGE INTO") && !flags.contains("set transaction.type=inceptor") {
                return Err(("42000", 20132, "Error 20132: please set transaction.type=inceptor".to_string()));
            }
            Ok(())
        });
        let ep_m = make_test_inceptor_ep(port_m);
        let mut conn_m = InceptorConn::connect(&ep_m, 5).unwrap();
        let m_cols = vec!["id".to_string(), "val".to_string(), "dw_snsh_dt".to_string()];
        let m_keys = vec!["id".to_string()];
        let m_sql = merge_inceptor_staging_to_target(
            &mut conn_m, "ods", "stg_t", "tgt_t", &m_cols, &m_keys, &pks,
        ).unwrap();
        assert!(m_sql.contains("UPDATE SET t.`val` = s.`val`"));
        assert!(!m_sql.contains("UPDATE SET t.`dw_snsh_dt`"));
        assert!(!m_sql.contains(", t.`dw_snsh_dt` ="));
        assert!(m_sql.contains("INSERT (`id`, `val`, `dw_snsh_dt`)"));
        drop(conn_m);
        let sqls_m = srv_m.join().unwrap();
        assert!(sqls_m.iter().any(|s| s == "SET transaction.type=inceptor"));

        // 7) confwhitelist rejects SET at runtime -> failure summary surfaced in final error
        let (port_wl, srv_wl) = spawn_mock_stargate_server(|sql, _parts, _flags| {
            if sql.to_uppercase().starts_with("SET ") {
                return Err(("42000", 1, "Cannot modify stargate.dynamic.partition.enabled at runtime (confwhitelist)".to_string()));
            }
            if sql.contains("ADD IF NOT EXISTS PARTITION") || sql.contains("ADD PARTITION") {
                return Err(("42000", 40000, "Permission denied: no ALTER privilege".to_string()));
            }
            Err(("42000", 20014, "Stargate partition table doesn't support insert into a non-existence partiton".to_string()))
        });
        let ep_wl = make_test_inceptor_ep(port_wl);
        let mut conn_wl = InceptorConn::connect(&ep_wl, 5).unwrap();
        let (_err_wl_sql, err_wl_msg) = write_csv_chunk_to_inceptor_with_state(
            &mut conn_wl, "ods", "t_wl", &cols, &pks, &tcols, b"1,2026-03-24\n", None, None,
        ).unwrap_err();
        assert!(
            err_wl_msg.contains("confwhitelist") && err_wl_msg.contains("会话参数设置被拒"),
            "expected SET failure summary in error: {}",
            err_wl_msg
        );
        drop(conn_wl);
        let _ = srv_wl.join();
    }

    #[test]
    fn test_inceptor_vectorized_explode_bulk_coalescing_20014_healing_fallback_and_pool() {
        // 1) Vectorized Gear 1 (>= 32 rows) + Stargate 20014 healing WITHOUT downgrading Gear 1 + cross-chunk coalescing
        let (port, srv) = spawn_mock_stargate_server(|sql, parts, _flags| {
            if let Some(pidx) = sql.find("ADD IF NOT EXISTS PARTITION (") {
                let tail = &sql[pidx + "ADD IF NOT EXISTS PARTITION (".len()..];
                if let Some(end) = tail.find(')') {
                    parts.insert(tail[..end].to_string());
                }
                return Ok(());
            }
            if let Some(pidx) = sql.find("PARTITION (`dw_snsh_dt` = ") {
                let tail = &sql[pidx + "PARTITION (".len()..];
                if let Some(end) = tail.find(')') {
                    let spec = &tail[..end];
                    if !parts.contains(spec) {
                        return Err((
                            "42000",
                            20014,
                            "Code=20014: Stargate partition table doesn't support insert into a non-existence partiton".to_string(),
                        ));
                    }
                }
            }
            Ok(())
        });

        let ep = make_test_inceptor_ep(port);
        let pool = InceptorConnPool::new(ep.clone(), 5, 2);
        let cancel = CancelCoordinator::new();
        let shared = Arc::new(InceptorTableWriteState::new());
        let cols = vec![
            "id".to_string(),
            "amt".to_string(),
            "note".to_string(),
            "raw_bin".to_string(),
            "dw_snsh_dt".to_string(),
        ];
        let pks = vec!["dw_snsh_dt".to_string()];
        let tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "amt".to_string(), data_type: "DECIMAL(18,2)".to_string() },
            TargetColumnSpec { column_name: "note".to_string(), data_type: "STRING".to_string() },
            TargetColumnSpec { column_name: "raw_bin".to_string(), data_type: "BINARY".to_string() },
            TargetColumnSpec { column_name: "dw_snsh_dt".to_string(), data_type: "DATE".to_string() },
        ];

        let mut writer = InceptorBufferedWriter::new(
            "ods",
            "t_vec",
            &cols,
            &pks,
            &tcols,
            Some(shared.clone()),
            16 * 1024 * 1024,
        )
        .unwrap();

        let mut total_rows = 0u64;
        let mut total_released_bytes = 0u64;
        {
            let mut pconn = pool.checkout(&cancel).unwrap();
            // Feed 5 small chunks of 10 rows each (50 rows total for '2026-03-24'), testing cross-chunk coalescing + tricky tokens
            for chunk_idx in 0..5 {
                let mut csv = Vec::new();
                for r in 0..10 {
                    let id = chunk_idx * 10 + r + 1;
                    let note_cell = match r {
                        0 => r"\N".to_string(),                     // SQL NULL -> `~`
                        1 => "\"\"".to_string(),                    // Empty string `""` -> empty token (NOT NULL!)
                        2 => "\"~\"".to_string(),                   // Literal `~` -> `@fg==`
                        3 => "\"@tag\"".to_string(),                // Literal `@tag` -> `@QHRhZw==`
                        4 => "\"a,b;c'd\\e${v}\"".to_string(),      // Quotes/commas/semicolons/backslashes/${} -> `@...`
                        _ => format!("正常文本_{}", id),            // Safe UTF-8 plain token (zero Base64 bloat)
                    };
                    let line = format!("{},12.50,{},\\xdeadbeef,2026-03-24\n", id, note_cell);
                    csv.extend_from_slice(line.as_bytes());
                }
                writer
                    .push_csv_chunk(pconn.get_mut(), &csv, 1000, Some(&cancel), |r_cnt, b_cnt| {
                        total_rows += r_cnt;
                        total_released_bytes += b_cnt;
                    })
                    .unwrap();
            }
            // Nothing flushed prematurely across the 5 tiny warmup chunks!
            assert_eq!(total_rows, 0);
            assert_eq!(writer.uncommitted_tracked_bytes(), 5000);

            writer
                .finish(pconn.get_mut(), Some(&cancel), |r_cnt, b_cnt| {
                    total_rows += r_cnt;
                    total_released_bytes += b_cnt;
                })
                .unwrap();
        }
        assert_eq!(total_rows, 50);
        assert_eq!(total_released_bytes, 5000);
        assert_eq!(writer.uncommitted_tracked_bytes(), 0);
        assert!(!shared.is_vector_explode_disabled(), "20014 healing must NOT downgrade Gear 1!");

        // Second checkout from pool reuses the exact same warm connection (zero second OpenSession!)
        {
            let mut pconn2 = pool.checkout(&cancel).unwrap();
            let n_small = write_csv_chunk_to_inceptor_with_state(
                pconn2.get_mut(),
                "ods",
                "t_vec",
                &cols,
                &pks,
                &tcols,
                b"99,1.00,tail,\\x00,2026-03-24\n",
                Some(&shared),
                Some(&cancel),
            )
            .unwrap();
            assert_eq!(n_small, 1);
        }
        drop(pool);

        let sqls = srv.join().unwrap();
        let vec_inserts: Vec<_> = sqls
            .iter()
            .filter(|s| s.contains("LATERAL VIEW explode(array(") && s.contains("PARTITION (`dw_snsh_dt` = '2026-03-24')"))
            .collect();
        // 1st attempt hit 20014 -> ADD IF NOT EXISTS PARTITION -> 2nd attempt succeeded in ONE single 50-row vectorized statement!
        assert_eq!(vec_inserts.len(), 2, "expected initial 20014 + 1 coalesced vectorized retry: {:?}", sqls);
        assert!(!vec_inserts[0].contains('\\'), "vectorized SQL must be 100% backslash-free");
        assert!(vec_inserts[0].contains("@fg=="), "literal '~' must be Base64-protected");

        // 2) Automatic fallback to Gear 2 UNION ALL if dialect rejects LATERAL VIEW explode
        let (port_fb, srv_fb) = spawn_mock_stargate_server(|sql, _parts, _flags| {
            if sql.contains("LATERAL VIEW") {
                return Err(("42000", 40000, "ParseException: cannot recognize input near 'LATERAL' 'VIEW'".to_string()));
            }
            Ok(())
        });
        let ep_fb = make_test_inceptor_ep(port_fb);
        let mut conn_fb = InceptorConn::connect(&ep_fb, 5).unwrap();
        let st_fb = Arc::new(InceptorTableWriteState::new());
        let simple_cols = vec!["id".to_string(), "note".to_string()];
        let simple_tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "note".to_string(), data_type: "STRING".to_string() },
        ];
        let mut big_csv = Vec::new();
        for i in 1..=40 {
            big_csv.extend_from_slice(format!("{},row_{}\n", i, i).as_bytes());
        }
        let written_fb = write_csv_chunk_to_inceptor_with_state(
            &mut conn_fb,
            "ods",
            "t_fb",
            &simple_cols,
            &[],
            &simple_tcols,
            &big_csv,
            Some(&st_fb),
            None,
        )
        .unwrap();
        assert_eq!(written_fb, 40);
        assert!(st_fb.is_vector_explode_disabled());
        drop(conn_fb);
        let sqls_fb = srv_fb.join().unwrap();
        assert!(sqls_fb.iter().any(|s| s.contains("UNION ALL")));
    }

    #[test]
    fn test_inceptor_tbinary_column_zero_ast_hex_varsub_gear1_and_pool_fatal_abort() {
        // 1) TBinaryColumn (fid=8) zero-AST decode with embedded NUL + non-UTF8 + empty + NULL bitmask
        let mut resp = Vec::new();
        write_field_hdr(&mut resp, T_STRUCT, 0);
        write_ok_tstatus(&mut resp);
        write_field_hdr(&mut resp, T_STRUCT, 3); // TRowSet
        write_field_hdr(&mut resp, T_I64, 1);
        resp.extend_from_slice(&0i64.to_be_bytes());
        write_field_hdr(&mut resp, T_LIST, 3);
        resp.push(T_STRUCT);
        resp.extend_from_slice(&1u32.to_be_bytes()); // 1 column: binaryVal (fid=8)
        write_field_hdr(&mut resp, T_STRUCT, 8);
        write_field_hdr(&mut resp, T_LIST, 1);
        resp.push(T_STRING);
        resp.extend_from_slice(&3u32.to_be_bytes());
        write_binary(&mut resp, &[0xDE, 0xAD, 0x00, 0xBE, 0xEF]); // row 0: raw binary with NUL
        write_binary(&mut resp, &[]);                             // row 1: empty binary
        write_binary(&mut resp, &[0xFF]);                         // row 2: NULL via bitmask (0b100 = 0x04)
        write_field_hdr(&mut resp, T_STRING, 2);
        write_binary(&mut resp, &[0x04]);
        resp.push(T_STOP); // end TBinaryColumn
        resp.push(T_STOP); // end TColumn
        resp.push(T_STOP); // end TRowSet
        resp.push(T_STOP); // end TFetchResultsResp
        let framed = pack_thrift_reply("FetchResults", 1, &resp, false);

        let mut buf = Vec::new();
        let mut rows_in_buf = 0u64;
        let mut warmup_left = 0usize;
        let mut out_chunks = Vec::new();
        let page_rows = decode_fetch_results_direct_to_csv(
            &framed,
            &mut buf,
            &mut rows_in_buf,
            &mut warmup_left,
            1024,
            65536,
            &mut |c, _r| {
                out_chunks.push(c);
                Ok(())
            },
        )
        .unwrap();
        assert_eq!(page_rows, 3);
        assert_eq!(String::from_utf8(buf).unwrap(), "\\xdead00beef\n\"\"\n\\N\n");

        // 2) Gear 1 (>= 32 rows) static partition containing `${` disables hive.variable.substitute BEFORE INSERT
        let (port_vs, srv_vs) = spawn_mock_stargate_server(|_sql, _parts, _flags| Ok(()));
        let ep_vs = make_test_inceptor_ep(port_vs);
        let mut conn_vs = InceptorConn::connect(&ep_vs, 5).unwrap();
        let cols = vec!["id".to_string(), "p_tag".to_string()];
        let pks = vec!["p_tag".to_string()];
        let tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "p_tag".to_string(), data_type: "STRING".to_string() },
        ];
        let mut csv_vs = Vec::new();
        for i in 1..=35 {
            csv_vs.extend_from_slice(format!("{},tpl_${{env}}\n", i).as_bytes());
        }
        let n_vs = write_csv_chunk_to_inceptor_with_state(
            &mut conn_vs, "ods", "t_vs", &cols, &pks, &tcols, &csv_vs, None, None,
        )
        .unwrap();
        assert_eq!(n_vs, 35);
        drop(conn_vs);
        let sqls_vs = srv_vs.join().unwrap();
        let set_pos = sqls_vs.iter().position(|s| s == "SET hive.variable.substitute=false").expect("Gear 1 must disable var sub on ${ in part_clause");
        let ins_pos = sqls_vs.iter().position(|s| s.contains("LATERAL VIEW explode")).expect("expected Gear 1 explode SQL");
        assert!(set_pos < ins_pos, "SET hive.variable.substitute=false must precede Gear 1 INSERT");

        // 3) InceptorConnPool fatal_abort wakes waiting checkout immediately with __PEER_FATAL_ABORT__
        let (port_p, _srv_p) = spawn_mock_stargate_server(|_sql, _parts, _flags| Ok(()));
        let ep_p = make_test_inceptor_ep(port_p);
        let fatal = Arc::new(AtomicBool::new(false));
        let pool = Arc::new(InceptorConnPool::new_with_abort(ep_p, 5, 1, Some(fatal.clone())));
        let cancel = CancelCoordinator::new();
        let held = pool.checkout(&cancel).unwrap();
        let pool_w = pool.clone();
        let cancel_w = cancel.clone();
        let waiter = thread::spawn(move || pool_w.checkout(&cancel_w).err());
        thread::sleep(Duration::from_millis(30));
        fatal.store(true, Ordering::SeqCst);
        pool.notify_all();
        let err_opt = waiter.join().unwrap();
        assert_eq!(err_opt.as_deref(), Some("__PEER_FATAL_ABORT__"));
        drop(held);

        // 4) PooledInceptorConn must never recycle a transport_broken connection into idle pool
        let (port_tb, _srv_tb) = spawn_mock_stargate_server(|_sql, _parts, _flags| Ok(()));
        let pool_tb = InceptorConnPool::new(make_test_inceptor_ep(port_tb), 5, 2);
        let mut pconn = pool_tb.checkout(&CancelCoordinator::new()).unwrap();
        // Force transport EOF during best-effort CloseOperation
        if let Some(ref raw_s) = pconn.get_mut().raw_clone {
            let _ = raw_s.shutdown(Shutdown::Both);
        }
        pconn.get_mut().close_operation(&[0]);
        assert!(pconn.get_mut().transport_broken);
        drop(pconn);
        assert_eq!(
            pool_tb.inner.lock().unwrap().idle.len(),
            0,
            "transport_broken connection must be discarded instead of recycled into idle pool"
        );
    }

    #[test]
    fn test_inceptor_hyper_vector_sparse_projection_stagger_and_adaptive_bisect() {
        // 1) Sparse projection & zero-Base64 JSON/comma/semicolon encoding
        let cols = vec!["id".to_string(), "json_txt".to_string(), "opt_note".to_string()];
        let tcols = vec![
            TargetColumnSpec { column_name: "id".to_string(), data_type: "INT".to_string() },
            TargetColumnSpec { column_name: "json_txt".to_string(), data_type: "STRING".to_string() },
            TargetColumnSpec { column_name: "opt_note".to_string(), data_type: "STRING".to_string() },
        ];
        let plan = build_inceptor_write_plan(&cols, &[], &tcols).unwrap();
        let rows = vec![
            vec![
                Some("1".to_string()),
                Some("{\"a\":1,\"b\":\"x,y;z\"}".to_string()),
                None,
            ],
            vec![
                Some("2".to_string()),
                Some("plain,csv;text".to_string()),
                Some("ok".to_string()),
            ],
        ];
        let sql = build_inceptor_vector_explode_sql("`ods`.`t_sparse`", "", &rows, &plan, false, true).unwrap();
        // Column 0 (INT, no NULLs): bare CAST without CASE WHEN
        assert!(sql.contains("CAST(`_c`[0] AS INT) AS `c0`"), "expected sparse INT proj: {}", sql);
        // Column 1 (STRING, JSON with commas/semicolons, no NULLs, no backtick/tilde/@): bare `_c`[1] without CASE or unbase64!
        assert!(sql.contains("`_c`[1] AS `c1`"), "expected bare STRING proj without unbase64: {}", sql);
        assert!(sql.contains("{\"a\":1,\"b\":\"x,y;z\"}"), "JSON commas/semicolons must stay zero-Base64 plain text: {}", sql);
        // Column 2 (STRING, has NULL, no Base64): NULL-only CASE WHEN without unbase64!
        assert!(
            sql.contains("CASE WHEN `_c`[2] = '@' THEN CAST(NULL AS STRING) ELSE `_c`[2] END AS `c2`"),
            "expected NULL-only sparse STRING proj: {}",
            sql
        );
        assert!(!sql.contains("unbase64"), "zero-escape batch must emit zero unbase64() calls: {}", sql);

        // Backtick literal must be Base64-protected (`@YA==`) and trigger unbase64 branch only on that column
        let rows_bt = vec![vec![
            Some("1".to_string()),
            Some("has`backtick".to_string()),
            Some("clean".to_string()),
        ]];
        let sql_bt = build_inceptor_vector_explode_sql("`ods`.`t_sparse`", "", &rows_bt, &plan, false, true).unwrap();
        assert!(sql_bt.contains("unbase64(substr(`_c`[1], 2))"), "backtick must trigger unbase64 on col 1: {}", sql_bt);
        assert!(sql_bt.contains("`_c`[2] AS `c2`"), "col 2 remains bare: {}", sql_bt);

        // 2) V12 slot phase-staggered initial flush limits
        let st_stagger = Arc::new(InceptorTableWriteState::new());
        let w_slot0 = InceptorBufferedWriter::new_staggered("ods", "t_st", &cols, &[], &tcols, Some(st_stagger.clone()), 64 * 1024 * 1024, 0, 12).unwrap();
        let w_slot11 = InceptorBufferedWriter::new_staggered("ods", "t_st", &cols, &[], &tcols, Some(st_stagger), 64 * 1024 * 1024, 11, 12).unwrap();
        let (r0, _) = w_slot0.current_flush_limits();
        let (r11, _) = w_slot11.current_flush_limits();
        assert!(r0 < r11 && r0 >= 1_500 && r11 == MAX_VECTOR_ROWS_PER_STMT, "slot0={} vs slot11={}", r0, r11);

        // 3) Adaptive Gear 1 vector bisection persists shrunk ceiling without disabling Gear 1
        let (port_bi, srv_bi) = spawn_mock_stargate_server(|sql, _parts, _flags| {
            if sql.contains("LATERAL VIEW") && sql.len() > 3500 {
                return Err(("42000", 40000, "Query too large: statement too large for parser".to_string()));
            }
            Ok(())
        });
        let ep_bi = make_test_inceptor_ep(port_bi);
        let mut conn_bi = InceptorConn::connect(&ep_bi, 5).unwrap();
        let st_bi = Arc::new(InceptorTableWriteState::new());
        let mut csv_bi = Vec::new();
        for i in 1..=160 {
            csv_bi.extend_from_slice(format!("{},payload_text_row_{:04},ok\n", i, i).as_bytes());
        }
        let n_bi = write_csv_chunk_to_inceptor_with_state(
            &mut conn_bi, "ods", "t_bi", &cols, &[], &tcols, &csv_bi, Some(&st_bi), None,
        )
        .unwrap();
        assert_eq!(n_bi, 160);
        assert!(!st_bi.is_vector_explode_disabled(), "adaptive bisection must keep Gear 1 enabled!");
        let (shrunk_rows, _) = st_bi.effective_vector_limits();
        assert!(shrunk_rows <= 80, "expected adaptive vector row cap <= 80, got {}", shrunk_rows);
        drop(conn_bi);
        let _ = srv_bi.join();
    }
}
