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

use crate::masking::{for_each_pg_csv_row, write_pg_csv_row};
use crate::pg_wire::parse_host_port_candidates;
use crate::protocol::{CancelCoordinator, EndpointConfig, TargetColumnSpec};
use socket2::{SockRef, TcpKeepalive};
use std::collections::{HashMap, HashSet};
use std::io::{self, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpStream, ToSocketAddrs};
use std::time::Duration;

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
const MAX_INSERT_SQL_BYTES: usize = 384 * 1024;
const MAX_INSERT_ROWS_PER_STMT: usize = 100;
const MAX_OPEN_PART_BUFFERS: usize = 64;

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

        let framing_candidates: [FramingMode; 3] = if auth_mode == "NOSASL" {
            [FramingMode::Unframed, FramingMode::Framed, FramingMode::Sasl]
        } else {
            [FramingMode::Sasl, FramingMode::Unframed, FramingMode::Framed]
        };
        let proto_candidates: [i32; 7] = [4, 5, 3, 2, 0, 6, 7];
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
                Ok(0) => return Err("星环 Inceptor 读取断开: unexpected eof".to_string()),
                Ok(k) => pos += k,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(format!("星环 Inceptor 读取断开: {}", e)),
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
                    .map_err(|e| format!("发送星环 Inceptor RPC ({}) 失败: {}", method_name, e))?;
                let len_b = self.recv_exact(4)?;
                let frame_len = u32::from_be_bytes([len_b[0], len_b[1], len_b[2], len_b[3]]) as usize;
                if frame_len == 0 || frame_len > 256 * 1024 * 1024 {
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
                    .map_err(|e| format!("发送星环 Inceptor RPC ({}) 失败: {}", method_name, e))?;
                let mut buf = Vec::with_capacity(64 * 1024);
                let mut tmp = [0u8; 65536];
                loop {
                    match self.sock.read(&mut tmp) {
                        Ok(0) => {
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
                        Err(e) => return Err(format!("读取星环 Inceptor {} 响应失败: {}", method_name, e)),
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

    pub fn ensure_dynamic_partition_enabled(&mut self) {
        if self.dynamic_partition_enabled {
            return;
        }
        let _ = self.execute_statement_no_result("SET hive.exec.dynamic.partition=true");
        let _ = self.execute_statement_no_result("SET hive.exec.dynamic.partition.mode=nonstrict");
        self.dynamic_partition_enabled = true;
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

    /// True paginated streaming query -> PG-compatible CSV chunks with warmup pacing and zero truncation.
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
        let (op_bytes, has_rs) = self.execute_statement_raw(clean_sql)?;
        if !has_rs {
            self.close_operation(&op_bytes);
            return Ok(());
        }

        let fetch_limit = (batch_size.clamp(2_000, 50_000)) as i64;
        let target_bytes = chunk_bytes.max(256 * 1024);
        let warmup_bytes = (target_bytes / 8).clamp(128 * 1024, 1024 * 1024);
        let mut warmup_left = if fanout_writers > 1 {
            (fanout_writers * 2).min(24)
        } else {
            2
        };

        let mut buf: Vec<u8> = Vec::with_capacity(target_bytes + 64 * 1024);
        let mut rows_in_buf: u64 = 0;

        let loop_res: Result<(), String> = (|| {
            loop {
                if cancel.is_aborted() {
                    return Err("任务已强行中止".to_string());
                }
                let page = self.fetch_one_page(&op_bytes, fetch_limit)?;
                if page.is_empty() {
                    break;
                }
                for row in &page {
                    write_pg_csv_row(&mut buf, row);
                    rows_in_buf += 1;
                    let threshold = if warmup_left > 0 { warmup_bytes } else { target_bytes };
                    if buf.len() >= threshold {
                        let out = std::mem::replace(&mut buf, Vec::with_capacity(target_bytes + 64 * 1024));
                        let rcnt = rows_in_buf;
                        rows_in_buf = 0;
                        warmup_left = warmup_left.saturating_sub(1);
                        on_chunk(out, rcnt)?;
                    }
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
        if !self.session_guid.is_empty() {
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

fn normalize_date_prefix(s: &str) -> &str {
    let b = s.as_bytes();
    if b.len() >= 19
        && b[0..4].iter().all(|c| c.is_ascii_digit())
        && b[4] == b'-'
        && b[5..7].iter().all(|c| c.is_ascii_digit())
        && b[7] == b'-'
        && b[8..10].iter().all(|c| c.is_ascii_digit())
        && (b[10] == b' ' || b[10] == b'T')
        && b[11..13].iter().all(|c| c.is_ascii_digit())
        && b[13] == b':'
    {
        &s[..10]
    } else {
        s
    }
}

fn normalize_iso_timestamp(s: &str) -> String {
    let b = s.as_bytes();
    if b.len() >= 19
        && b[0..4].iter().all(|c| c.is_ascii_digit())
        && b[4] == b'-'
        && b[5..7].iter().all(|c| c.is_ascii_digit())
        && b[7] == b'-'
        && b[8..10].iter().all(|c| c.is_ascii_digit())
        && b[10] == b'T'
        && b[11..13].iter().all(|c| c.is_ascii_digit())
        && b[13] == b':'
    {
        format!("{} {}", &s[..10], &s[11..])
    } else {
        s.to_string()
    }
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
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return format!("CAST(NULL AS {})", cast_t);
            }
            if is_plain_decimal_num(trimmed) {
                format!("CAST({} AS {})", trimmed, cast_t)
            } else {
                format!("CAST({} AS {})", escape_inceptor_sql_literal(trimmed), cast_t)
            }
        }
        InceptorColKind::Float | InceptorColKind::Double => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return format!("CAST(NULL AS {})", cast_t);
            }
            if is_plain_float_num(trimmed) {
                format!("CAST({} AS {})", trimmed, cast_t)
            } else {
                format!("CAST({} AS {})", escape_inceptor_sql_literal(trimmed), cast_t)
            }
        }
        InceptorColKind::Decimal(_) => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return format!("CAST(NULL AS {})", cast_t);
            }
            format!("CAST({} AS {})", escape_inceptor_sql_literal(trimmed), cast_t)
        }
        InceptorColKind::Date => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return "CAST(NULL AS DATE)".to_string();
            }
            let norm = normalize_date_prefix(trimmed);
            format!("CAST({} AS DATE)", escape_inceptor_sql_literal(norm))
        }
        InceptorColKind::Timestamp => {
            let trimmed = cell.trim();
            if trimmed.is_empty() {
                return "CAST(NULL AS TIMESTAMP)".to_string();
            }
            let norm = normalize_iso_timestamp(trimmed);
            format!("CAST({} AS TIMESTAMP)", escape_inceptor_sql_literal(&norm))
        }
        InceptorColKind::Binary => {
            format!("CAST({} AS BINARY)", escape_inceptor_sql_literal(cell))
        }
    }
}

fn format_inceptor_partition_literal(cell_opt: Option<&str>, kind: &InceptorColKind) -> Option<String> {
    let trimmed = cell_opt?.trim();
    if trimmed.is_empty() {
        return None;
    }
    if kind.is_integer() && is_plain_int(trimmed) {
        return Some(trimmed.to_string());
    }
    if matches!(kind, InceptorColKind::Date) {
        return Some(escape_inceptor_sql_literal(normalize_date_prefix(trimmed)));
    }
    Some(escape_inceptor_sql_literal(trimmed))
}

fn parse_exact_partition_equality_where(
    where_sql: &str,
    partition_keys: &[String],
) -> Option<Vec<(String, String)>> {
    let raw = where_sql.trim();
    let pks: Vec<String> = partition_keys
        .iter()
        .map(|k| clean_ident_name(k))
        .filter(|k| !k.is_empty())
        .collect();
    if raw.is_empty() || pks.is_empty() {
        return None;
    }
    if raw.contains('(') || raw.contains(')') {
        return None;
    }
    let up = raw.to_uppercase();
    if up.contains(" OR ") || up.starts_with("OR ") || up.ends_with(" OR") {
        return None;
    }

    // Split by top-level case-insensitive AND (outside single quotes)
    let mut parts: Vec<String> = Vec::new();
    let mut cur = String::new();
    let bytes = raw.as_bytes();
    let mut i = 0usize;
    let mut in_sq = false;
    while i < bytes.len() {
        let ch = bytes[i];
        if ch == b'\'' {
            in_sq = !in_sq;
            cur.push('\'');
            i += 1;
            continue;
        }
        if !in_sq && i + 3 <= bytes.len() && raw[i..i + 3].eq_ignore_ascii_case("AND") {
            let prev_ws = i == 0 || bytes[i - 1].is_ascii_whitespace();
            let next_ws = i + 3 == bytes.len() || bytes[i + 3].is_ascii_whitespace();
            if prev_ws && next_ws {
                parts.push(cur.trim().to_string());
                cur.clear();
                i += 3;
                continue;
            }
        }
        if let Some(c) = raw[i..].chars().next() {
            cur.push(c);
            i += c.len_utf8();
        } else {
            break;
        }
    }
    if !cur.trim().is_empty() {
        parts.push(cur.trim().to_string());
    }
    if parts.len() != pks.len() {
        return None;
    }

    let pk_lookup: HashMap<String, String> = pks.iter().map(|k| (k.to_lowercase(), k.clone())).collect();
    let mut found: HashMap<String, String> = HashMap::new();
    for seg in &parts {
        let eq_pos = seg.find('=')?;
        let lhs = clean_ident_name(&seg[..eq_pos]);
        let rhs = seg[eq_pos + 1..].trim();
        if lhs.is_empty() || rhs.is_empty() || rhs.starts_with('=') {
            return None;
        }
        let lhs_low = lhs.to_lowercase();
        if !pk_lookup.contains_key(&lhs_low) || found.contains_key(&lhs_low) {
            return None;
        }
        let lit = if rhs.len() >= 2 && rhs.starts_with('\'') && rhs.ends_with('\'') {
            let inner = &rhs[1..rhs.len() - 1];
            // Reject unescaped embedded single quotes
            let unescaped = inner.replace("''", "'").replace("\\'", "'");
            if inner.contains('\'') && !inner.contains("''") && !inner.contains("\\'") {
                return None;
            }
            escape_inceptor_sql_literal(&unescaped)
        } else if is_plain_int(rhs) {
            rhs.to_string()
        } else {
            return None;
        };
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
                let low = e.to_lowercase();
                if !low.contains("already exists") && !low.contains("已存在") {
                    return Err(e);
                }
            }
        }
    }

    if !is_resume {
        if mode == "truncate" {
            let sql = format!("TRUNCATE TABLE {}", fq);
            conn.execute_statement_no_result(&sql)?;
            proofs.push(sql);
        } else if mode == "delete_insert" {
            let clean_where = delete_where_sql.trim();
            let sql = if clean_where.is_empty() {
                format!("DELETE FROM {}", fq)
            } else {
                format!("DELETE FROM {} WHERE {}", fq, clean_where)
            };
            match conn.execute_statement_no_result(&sql) {
                Ok(()) => proofs.push(sql),
                Err(del_err) => {
                    // For non-transactional partitioned Inceptor tables where DELETE FROM is unsupported,
                    // safely fall back to DROP PARTITION ONLY when WHERE strictly equals all partition keys.
                    if let Some(exact_parts) = parse_exact_partition_equality_where(clean_where, target_partition_keys) {
                        let spec = exact_parts
                            .iter()
                            .map(|(pk, lit)| format!("{} = {}", quote_inceptor_ident(pk), lit))
                            .collect::<Vec<_>>()
                            .join(", ");
                        let drop_part_sql = format!("ALTER TABLE {} DROP IF EXISTS PARTITION ({})", fq, spec);
                        conn.execute_statement_no_result(&drop_part_sql)?;
                        proofs.push(drop_part_sql);
                    } else {
                        return Err(del_err);
                    }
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

fn is_system_dual_missing_error(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("dual")
        && (low.contains("table not found")
            || low.contains("does not exist")
            || low.contains("invalid table")
            || low.contains("semanticexception")
            || low.contains("10001"))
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

pub fn write_csv_chunk_to_inceptor(
    conn: &mut InceptorConn,
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    target_partition_keys: &[String],
    target_table_columns: &[TargetColumnSpec],
    csv_bytes: &[u8],
) -> Result<u64, (String, String)> {
    if csv_bytes.is_empty() || target_cols.is_empty() {
        return Ok(0);
    }
    let fq = qualify_inceptor_table(schema_name, table_name);
    let plan = build_inceptor_write_plan(target_cols, target_partition_keys, target_table_columns)
        .map_err(|e| (String::new(), e))?;

    // Map key: Some(part_literals) for static PARTITION (...), None for non-partitioned or NULL/empty dynamic partition
    let mut buffers: HashMap<Option<Vec<String>>, (Vec<String>, usize)> = HashMap::new();
    let mut total_written = 0u64;

    let flush_group = |conn: &mut InceptorConn,
                       group_key: &Option<Vec<String>>,
                       select_rows: &[String]|
     -> Result<(), (String, String)> {
        if select_rows.is_empty() {
            return Ok(());
        }
        let part_clause = if !plan.part_slots.is_empty() {
            if let Some(lits) = group_key {
                let pairs = plan
                    .part_slots
                    .iter()
                    .zip(lits.iter())
                    .map(|((pk, _, _), lit)| format!("{} = {}", quote_inceptor_ident(pk), lit))
                    .collect::<Vec<_>>()
                    .join(", ");
                format!(" PARTITION ({})", pairs)
            } else {
                conn.ensure_dynamic_partition_enabled();
                let pcols = plan
                    .part_slots
                    .iter()
                    .map(|(pk, _, _)| quote_inceptor_ident(pk))
                    .collect::<Vec<_>>()
                    .join(", ");
                format!(" PARTITION ({})", pcols)
            }
        } else {
            String::new()
        };

        let sql = build_inceptor_select_insert_sql(&fq, &part_clause, select_rows, conn.use_system_dual);
        match conn.execute_statement_no_result(&sql) {
            Ok(()) => Ok(()),
            Err(err) => {
                if conn.use_system_dual && is_system_dual_missing_error(&err) {
                    conn.use_system_dual = false;
                    let fb_sql = build_inceptor_select_insert_sql(&fq, &part_clause, select_rows, false);
                    return conn
                        .execute_statement_no_result(&fb_sql)
                        .map_err(|fb_err| (truncate_sql_for_diag(&fb_sql), fb_err));
                }
                Err((truncate_sql_for_diag(&sql), err))
            }
        }
    };

    let mut row_err: Option<(String, String)> = None;
    let parse_res = for_each_pg_csv_row(csv_bytes, |row| {
        let mut is_dynamic_row = false;
        let group_key: Option<Vec<String>> = if !plan.part_slots.is_empty() {
            let mut lits = Vec::with_capacity(plan.part_slots.len());
            for (_pk, src_idx, kind) in &plan.part_slots {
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

        let mut exprs: Vec<String> = Vec::with_capacity(
            plan.non_part_slots.len() + if is_dynamic_row { plan.part_slots.len() } else { 0 },
        );
        let mut col_out_idx = 0usize;
        for (src_idx_opt, kind) in &plan.non_part_slots {
            let cell = src_idx_opt.and_then(|idx| row.get(idx).and_then(|c| c.as_deref()));
            exprs.push(format!("{} AS `c{}`", format_inceptor_typed_expr(cell, kind), col_out_idx));
            col_out_idx += 1;
        }
        if !plan.part_slots.is_empty() && is_dynamic_row {
            for (_pk, src_idx, kind) in &plan.part_slots {
                let cell = row.get(*src_idx).and_then(|c| c.as_deref());
                exprs.push(format!("{} AS `c{}`", format_inceptor_typed_expr(cell, kind), col_out_idx));
                col_out_idx += 1;
            }
        }
        let row_sql = exprs.join(", ");
        let row_bytes = row_sql.len() + 32;

        if !buffers.contains_key(&group_key) && buffers.len() >= MAX_OPEN_PART_BUFFERS {
            if let Some(largest_k) = buffers
                .iter()
                .max_by_key(|(_, (_, bytes))| *bytes)
                .map(|(k, _)| k.clone())
            {
                if let Some((old_rows, _)) = buffers.remove(&largest_k) {
                    if let Err(e) = flush_group(conn, &largest_k, &old_rows) {
                        row_err = Some(e);
                        return Err("inceptor_write_err".to_string());
                    }
                }
            }
        }

        let should_flush = {
            let entry = buffers.entry(group_key.clone()).or_insert_with(|| (Vec::new(), 0));
            entry.0.push(row_sql);
            entry.1 += row_bytes;
            entry.0.len() >= MAX_INSERT_ROWS_PER_STMT || entry.1 >= MAX_INSERT_SQL_BYTES
        };
        total_written += 1;

        if should_flush {
            if let Some((ready_rows, _)) = buffers.remove(&group_key) {
                if let Err(e) = flush_group(conn, &group_key, &ready_rows) {
                    row_err = Some(e);
                    return Err("inceptor_write_err".to_string());
                }
            }
        }
        Ok(())
    });

    if let Some(e) = row_err {
        return Err(e);
    }
    if let Err(e) = parse_res {
        return Err((String::new(), e));
    }

    let remaining: Vec<(Option<Vec<String>>, Vec<String>)> = buffers
        .into_iter()
        .map(|(k, (rows, _))| (k, rows))
        .collect();
    for (gk, ready_rows) in remaining {
        flush_group(conn, &gk, &ready_rows)?;
    }

    Ok(total_written)
}

pub fn merge_inceptor_staging_to_target(
    conn: &mut InceptorConn,
    schema_name: &str,
    staging_table: &str,
    target_table: &str,
    target_cols: &[String],
    key_cols: &[String],
) -> Result<String, String> {
    let fq_stg = qualify_inceptor_table(schema_name, staging_table);
    let fq_tgt = qualify_inceptor_table(schema_name, target_table);
    let keys: Vec<&String> = key_cols.iter().filter(|k| target_cols.contains(k)).collect();
    if keys.is_empty() {
        return Err("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列".to_string());
    }
    let non_keys: Vec<&String> = target_cols.iter().filter(|c| !keys.contains(c)).collect();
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
    conn.execute_statement_no_result(&sql)?;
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
}
